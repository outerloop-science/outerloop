"""One tick of the loop: sentinel, heartbeat, and the fail-safe sweep.

The tick is stateless and bounded — everything durable lives in run-state
files (`runstate`) and Slurm. It implements the backup layers of the wake
design (docs/design/architecture.md, "Wake delivery and fail-safety"); the
primary layer (the afterany dependency job) is submitted by whoever launches
an experiment and needs no help from here.

Wake *delivery* is behind a seam (`WakeDispatcher`) so this module stays
testable and the actual session dispatch (harness + brief) can evolve
independently.
"""

from __future__ import annotations

import contextlib
import json
import logging
import math
import os
import re
import socket
import subprocess
import sys
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from typing import Any, Protocol
from uuid import uuid4

from outerloop.author_overrides import AuthorOverride
from outerloop.brief import code_fence
from outerloop.compute import (
    GONE,
    Compute,
    JobSpec,
    LocalCompute,
    SlurmQueryError,
    compute_from_env,
    is_pending,
    is_terminal,
    local_mode,
    quote_command,
)
from outerloop.container import runtime_from_env
from outerloop.containment import seatbelt_available
from outerloop.disk import DEFAULT_MIN_FREE_BYTES, check_disk
from outerloop.endpoint_wait import EndpointWaitReason
from outerloop.forge import (
    LOCAL,
    Forge,
    forge_from_env,
    forge_identity,
    forge_name,
    is_kernel_post,
)
from outerloop.gpu_lanes import GpuLane, gpu_lanes_from_env
from outerloop.harness import DEFAULT_MAX_TURNS, ClaudeModelUnset, default_claude_model, redact
from outerloop.housekeeping import shed_ended_workspaces
from outerloop.image import image_dir, image_name, uncontained_opt_in
from outerloop.job_names import run_job_name
from outerloop.ledger_branch import RESEARCH_LOG_BRANCH as RESEARCH_LOG_BRANCH
from outerloop.limits import EffectiveLimits, bound_limits, capped_limits, effective_limits
from outerloop.markers import has_marker, marker
from outerloop.operator_limits import (
    attempt_width,
    minimum,
    read_limits,
    submit,
)
from outerloop.runstate import (
    ABORTED,
    ENDED,
    MAX_WAKE_ATTEMPTS,
    PARKED,
    RUNNING,
    STUCK,
    Lease,
    RunRecord,
    acquire_lease,
    acquire_tick_lease,
    lease_is_stale,
    list_runs,
    load_record,
    outage_active,
    read_lease,
    reap_lease,
    release_lease,
    release_tick_lease,
    run_dir,
    save_record,
    update_lease_holder,
)
from outerloop.trajectory import record as record_event

log = logging.getLogger(__name__)

PAUSE_SENTINEL = "PAUSE"
HOLD_LAUNCHES_SENTINEL = "HOLD_LAUNCHES"
# Operator off-switch for dispatched wakes, mirroring PAUSE: touch
# <root>/DISARM_WAKE (or set OUTERLOOP_DISPATCH_WAKE=0) and the waiting-run
# sweep goes dry at the next tick; rm it and wakes resume, no chain restart.
# On by default: an unarmed loop strands every parked run, silently.
DISARM_WAKE_SENTINEL = "DISARM_WAKE"
_WAKE_OFF = frozenset({"0", "off", "false", "no"})
HEARTBEAT_NAME = "heartbeat.json"
# Written at a full tick's END (not its start) — the coalesce guard's signal, so
# a tick that crashes mid-work cannot suppress the next (recovery) tick.
WORK_MARKER_NAME = "last_worked.json"

# Grace between "experiment terminal" and the sweep stepping in: the afterany
# job gets this long to deliver before the backup assumes it lost.
DEFAULT_GRACE_S = 15 * 60
# a blind park (no job ids to poll) waits its eval walltime plus this queue
# slack before a follow-up is sent to look for the result
BLIND_PARK_SLACK_MIN = 12 * 60

# Slurm pending reasons that mean "the job will run when its turn comes": the
# queue is busy, a reservation or dependency is ahead of it, or the account's
# OWN jobs hold a per-user/per-account/group cap that clears as they finish. A
# job in this state keeps accruing priority age; cancelling and resubmitting
# would put it at the back of the queue behind itself. Per-job limits
# (`...PerJob...`), a dependency that can never be satisfied, an invalid
# account/QOS or a held job are NOT waits: those never clear on their own.
# JobHeldUser: an operator's hold is theirs to lift; the job is waiting, not stuck.
QUEUE_WAIT_REASONS = frozenset(
    {"Priority", "Resources", "Reservation", "Dependency", "ReqNodeNotAvail", "JobHeldUser"}
)


def is_queue_wait(reason: str) -> bool:
    """Whether a squeue pending reason describes a healthy wait (see
    QUEUE_WAIT_REASONS). Reasons arrive as `Name` or `Name, detail...`."""
    head = reason.strip().split(",")[0].split(" ")[0].strip()
    if not head:
        return False
    if head in QUEUE_WAIT_REASONS:
        return True
    if "PerJob" in head:
        return False
    return any(tag in head for tag in ("PerUser", "PerAccount", "Grp"))


# A held lease is stale after the session timeout plus slack.
DEFAULT_LEASE_TTL_S = 3600 + 15 * 60
# Coalesce guard: skip a tick's work if another ran within this window. Under
# partition congestion, queued ticks bunch up and become eligible together
# (serialized by the singleton dependency), so they would run back-to-back and
# redundantly re-sweep. The chain schedules ticks a full cadence apart by
# begin-time, so only late-bunched pile-ups fall inside this window; keep it
# well BELOW the cadence (default 30 min). 0 disables. Env: OUTERLOOP_MIN_TICK_MINUTES.
DEFAULT_MIN_TICK_S = 10 * 60
# Ceiling for the coalesce window: a value above this is almost certainly a typo
# (a window near/over the cadence would coalesce every on-cadence tick and stall
# the loop). Clamp + warn rather than silently freeze. The operator is still
# responsible for keeping it below their configured cadence.
MAX_MIN_TICK_S = 60 * 60


class WakeDispatcher(Protocol):
    """Delivers one wake, called with the lease already held.

    Returns "" when delivery completed synchronously (the caller releases the
    lease), or the Slurm job id of an asynchronous wake job that now owns the
    lease (released by that job on completion; reaped by TTL if it dies).

    Contract for real dispatchers: a wake that RESULTS IN PROGRESS
    must either move the run out of `parked` or reset `wake_attempts` —
    the counter means "wakes since the run last made progress", and layer 5
    ends the run as stuck when it reaches MAX_WAKE_ATTEMPTS."""

    def dispatch(self, record: RunRecord, reason: str) -> str: ...


@dataclass(frozen=True)
class TickReport:
    paused: bool = False
    coalesced: bool = False  # skipped as a redundant pile-up (a tick ran too recently)
    swept: int = 0
    woken: tuple[tuple[str, str], ...] = ()  # (run_id, reason)
    deferred: tuple[str, ...] = ()  # runs skipped on "Slurm unknown"
    reaped_leases: tuple[str, ...] = ()
    stuck: tuple[str, ...] = ()
    running_ended: tuple[str, ...] = ()  # killed climbs the sweep closed out
    review_ended: tuple[tuple[str, str], ...] = ()  # (run_id, ending)
    intake: tuple[str, str] = ("", "")  # (issue tag, job_id) when one was claimed
    self_initiated: tuple[str, str] = ("", "")  # (benchmark, job_id) when one launched
    steward: tuple[str, str] = ("", "")  # (issue tag, job_id) when a stewardship launched
    study: tuple[str, str] = ("", "")  # (issue tag, job_id) when a study launched
    disk: tuple[str, ...] = ()  # preflight warnings (home entries are warn-only)
    launch_blocked: bool = False  # disk preflight or operator hold turned launch lanes off
    shed: tuple[str, ...] = ()  # ended runs whose workspaces housekeeping removed


# The submitted walltime must never exceed the job partition's MaxTime —
# sbatch REJECTS a longer request outright, which would ground every climb.
# The DEFAULT matches the placement partition's 6 h MaxTime; an operator moving work jobs to a
# longer partition (OUTERLOOP_JOB_PARTITION=cpu-long) raises the cap with
# OUTERLOOP_MAX_JOB_MINUTES. Code-side ceiling: the cap must stay under
# STRANDED_RUNNING_S or the picker declares live runs stranded — jobs
# longer than 10 h need that window made spec-aware first (named gap). The
# self-deadline arms at the CLAMPED value, so a job that wanted more time
# fails safe mid-panel instead of never starting.
MAX_ATTEMPT_JOB_MINUTES = 6 * 60
MAX_JOB_MINUTES_CEILING = 10 * 60


def _bot_login_default() -> str:
    """ServiceSpec's login default, resolved at construction (the tick reads
    the chain's env, jobs inherit it); github is imported here on purpose —
    the tick module stays importable without it."""
    from outerloop.github import bot_login_from_env

    return bot_login_from_env()


@dataclass(frozen=True)
class ServiceSpec:
    """How the tick launches follow-up jobs for parked runs."""

    account: str
    partition: str
    run_root: Path
    image: str
    home: Path  # OUTERLOOP_HOME: cwd for the submitted job
    bot_login: str = field(default_factory=_bot_login_default)
    time_minutes: int = 90  # min()'d with the contract's followup_job_minutes
    max_turns: int = DEFAULT_MAX_TURNS  # session turn budget for follow-up jobs
    pat_file: str = ""  # forwarded to the job; "" = the attempt CLI default
    # GitHub App config path; jobs inherit OUTERLOOP_GITHUB_APP_FILE from
    # the tick environment, so it is never threaded through argv
    github_app_file: str = ""
    target: str = ""  # the repo the intake pass scans for requested-lane issues
    has_lanes: bool = True  # the compute backend's: False = every job on the default placement
    # the STEWARD'S OWN key (role separation): the steward lane stays off
    # until the operator provisions it
    steward_key_file: str = ""
    # Pre-PR verification panel for climb jobs (docs/design/orchestrator-verify.md).
    # DEFAULT ON — the flip is code, the off-switch is OUTERLOOP_PANEL="".
    # The climb CLI fails LOUDLY on a bad panel config (a configured gate must
    # never silently vanish); the tick preflights the same rules — lens
    # grammar AND key file — before claiming or submitting so nothing is
    # stranded. The panel's walltime is the orchestrator's own overhead: the
    # tick ADDS a panel allowance to the contract-clamped job budget
    # (_panel_job_minutes) rather than eating the author's time; a residual
    # overrun still fails safe through the self-deadline.
    panel: str = "verify,review"
    panel_key_file: str = ""  # "" = the climb CLI's default verifier-key path
    # The GPU lane for benchmarks whose contract sets `gpus > 0` (their evals
    # and author launches); empty = this deployment cannot place GPU jobs,
    # and the launch lanes refuse such benchmarks (a queue that can never
    # run is worse than a loud refusal). gpu_account "" = same as `account`.
    gpu_partition: str = ""
    gpu_account: str = ""
    # Where submitted WORK jobs (climb/steward/wake) run; empty = same as
    # `partition`. The tick chain itself always stays on `partition` — ticks
    # are minutes, work jobs can be hours, and Slurm prices walltime into
    # scheduling priority, so the two deserve independent placement.
    job_partition: str = ""
    # Partition MaxTime for work jobs — the panel-augmented walltime clamps
    # here (see MAX_ATTEMPT_JOB_MINUTES). Raise together with job_partition.
    max_job_minutes: int = MAX_ATTEMPT_JOB_MINUTES
    qos: str = ""
    # Preflight only; wake jobs inherit the environment and resolve their own target.
    gpu_lanes: dict[str, GpuLane] = field(default_factory=dict)


# Generous vs the ~2 h job walltimes plus queue wait, tight enough that
# full trees + per-flight venvs cannot pile up for days; same-day
# forensics is the norm, and the disk preflight is the backstop.
FLIGHT_TTL_S = 24 * 3600


def flight_checkout(home: Path, name: str, now: float) -> Path:
    """A detached git worktree of the checkout's HEAD commit, for one
    submitted job to run from. The shared checkout is reset --hard at
    every tick's deploy, so a queued job that cd's into it can have its
    code swapped mid-flight; a flight pins the deployed commit, and the
    tree survives for forensics after a crash. HEAD, deliberately:
    uncommitted hand-edits in the shared checkout do not fly — only
    deployed code does. Failures fall back to the shared checkout — a
    snapshot must never ground the fleet."""
    if not (home / ".git").exists():
        # not a checkout (the local loop on an installed package): nothing to
        # pin, the job runs from the home directory itself
        return home
    flights = home.parent / "flights"
    try:
        flights.mkdir(parents=True, exist_ok=True)
        # same name in the same tick (e.g. two orders on one benchmark, or
        # truncation collisions) must get its own tree, not a silent
        # fallback: suffix until free, with a unique tail as the backstop
        target = flights / f"{name}-{int(now)}"
        for attempt in range(2, 6):
            if not target.exists():
                break
            target = flights / f"{name}-{int(now)}-{attempt}"
        if target.exists():
            target = flights / f"{name}-{int(now)}-{uuid4().hex[:8]}"
        subprocess.run(
            ["git", "-C", str(home), "worktree", "add", "--detach", str(target)],
            check=True,
            capture_output=True,
            text=True,
            timeout=60,
        )
        return target
    except (OSError, subprocess.SubprocessError) as exc:
        log.warning("flight snapshot failed for %s (%s); using the shared checkout", name, exc)
        return home


def _benchmark_gpus(contract: Any, benchmark: str) -> int:
    bench = contract.benchmark(benchmark)
    return int(getattr(bench, "gpus", 0) or 0)


def _gpu_lane_error(contract: Any, benchmark: str, spec: ServiceSpec) -> str:
    """Why an attempt on `benchmark` cannot launch here, or "": a contract
    with GPU benchmarks needs this deployment to name a GPU lane — otherwise
    evals would queue into jobs that can never run (the climb would then
    park forever on a phantom eval). ANY GPU benchmark in the contract
    counts, not just the climbed one: the suite gate measures siblings.
    A backend without lanes (local compute) runs GPU jobs on the default
    placement, so the check does not apply. Multi-node benchmarks likewise
    need an uncontained Slurm deployment: local compute is one machine, and
    the jail has no cross-node launcher."""
    multi_node = [
        b.name for b in getattr(contract, "benchmarks", []) if int(getattr(b, "nodes", 1) or 1) > 1
    ]
    if multi_node and (spec.image or not spec.has_lanes):
        where = "contained (a container image is set)" if spec.has_lanes else "on local compute"
        return (
            f"contract has multi-node benchmarks ({', '.join(multi_node)}) but this deployment "
            f"runs {where}; multi-node jobs need an uncontained Slurm deployment "
            "(OUTERLOOP_UNCONTAINED=1)"
        )
    if spec.gpu_partition or spec.target in spec.gpu_lanes or not spec.has_lanes:
        return ""
    gpu_benches = [
        b.name for b in getattr(contract, "benchmarks", []) if int(getattr(b, "gpus", 0) or 0)
    ]
    if gpu_benches:
        return (
            f"contract has GPU benchmarks ({', '.join(gpu_benches)}) but no GPU lane is "
            "configured (set OUTERLOOP_GPU_PARTITION)"
        )
    return ""


_UNCONTAINED_WARNED = False  # the local-mode warning is said once per process
_GAP_WARNED = False  # so is a runtime's accepted gap


def _containment(image: str) -> list[str]:
    """The job's containment flags: the image when there is one, else the
    explicit uncontained flag every entry point requires in its absence."""
    return ["--image", image] if image else ["--uncontained"]


def _interpreter(home: Path) -> list[str]:
    """How a job runs Python. From a source checkout, `uv run python` resolves
    the project's own environment, as the cluster's flights do. From a plain
    home directory (the local loop on an installed package) the job runs the
    interpreter this tick runs under, which is where the package is."""
    if (home / "pyproject.toml").is_file():
        return ["uv", "run", "python"]
    return [sys.executable]


def _flight_command(home: Path, job_name: str, now: float, argv: list[str]) -> str:
    """The job's shell command, cd'ing into a fresh flight snapshot.

    The flight is named FROM the job name (one truncation rule, here) so
    the reaper's pending-job immunity — live job name prefixes flight
    name — holds by construction at every submit site. argv must contain
    absolute paths only; every spec path is absolute by construction, and
    a relative path would resolve inside a tree that is reaped later."""
    flight = flight_checkout(home, job_name[:40], now)
    return f"cd {quote_command([str(flight)])} && {quote_command(argv)}"


def reap_flights(
    home: Path,
    now: float,
    ttl_s: float = FLIGHT_TTL_S,
    live_job_names: Sequence[str] = (),
) -> int:
    """Remove flight worktrees older than the TTL — age by directory
    mtime, no name parsing — UNLESS a pending or running job's NAME
    prefixes the flight's (flights are named after their job). Queue wait
    is unbounded (GPU partitions can pend for days), so age alone must
    never delete a tree a job will cd into; the TTL is purely the
    forensics-retention window for flights whose job is gone. Name
    matching is conservative: one live job name protects every flight it
    prefixes. Best-effort: a stubborn flight is logged, not fatal."""
    flights = home.parent / "flights"
    if not flights.is_dir():
        return 0
    reaped = 0
    for entry in flights.iterdir():
        if any(name and entry.name.startswith(name[:40]) for name in live_job_names):
            continue  # a queued or running job still needs this tree
        try:
            age = now - entry.stat().st_mtime
        except OSError:
            continue
        if age < ttl_s:
            continue
        try:
            subprocess.run(
                ["git", "-C", str(home), "worktree", "remove", "--force", str(entry)],
                check=True,
                capture_output=True,
                text=True,
                timeout=60,
            )
            reaped += 1
        except (OSError, subprocess.SubprocessError):
            # not a registered worktree (a half-created flight, or debris):
            # remove the directory itself and prune the registry, or the
            # entry warns forever without ever going away
            import shutil

            shutil.rmtree(entry, ignore_errors=True)
            with contextlib.suppress(OSError, subprocess.SubprocessError):
                subprocess.run(
                    ["git", "-C", str(home), "worktree", "prune"],
                    check=True,
                    capture_output=True,
                    text=True,
                    timeout=60,
                )
            if not entry.exists():
                reaped += 1
            else:
                log.warning("could not reap flight %s", entry.name)
    return reaped


CONTRACT_ALARM_MARKER = marker("contract-alarm")
CONTRACT_ALARM_AFTER = 3  # consecutive failing ticks (~1.5 h) before alarming


def contract_alarm(
    root: Path,
    github: Any,
    target: str,
    error: str | None,
    now: float,
    bot_login: str = "",
) -> None:
    """Persistent contract failure must surface where humans look.

    A rejected or unfetchable contract silently idles every launch lane.
    After CONTRACT_ALARM_AFTER consecutive failing ticks this
    opens ONE issue on the target repo; the next successful load closes
    it and says so. Alarm plumbing is best-effort by construction: it
    must never break the tick it reports for."""
    bot_login = bot_login or _bot_login_default()
    state_path = root / "contract-alarm.json"
    try:
        state = json.loads(state_path.read_text())
    except (OSError, ValueError):
        state = {}
    if error is None:
        open_alarm = int(state.get("issue", 0))
        if not open_alarm and state:
            # creation may have landed without a recorded number (dry-run,
            # odd response, lost state file): search so recovery can still
            # close it. Only ticks that follow SOME failure signal pay the
            # search; total state loss + instant recovery leaves the issue
            # for the next alarm cycle's search to adopt and close.
            with contextlib.suppress(Exception):
                open_alarm = _find_alarm_issue(github, target, bot_login)
        if open_alarm:
            try:
                github.close_issue(target, open_alarm)
            except Exception as exc:
                # keep the state so the NEXT healthy tick retries the close;
                # unlinking here would orphan the open alarm forever — and
                # no comment yet, or every retry would repeat it
                log.warning("could not close contract alarm #%s: %s", open_alarm, exc)
                return
            with contextlib.suppress(Exception):
                github.comment(
                    target, open_alarm, "The tick loads again cleanly; launch lanes resume."
                )
        if state:
            with contextlib.suppress(OSError):
                state_path.unlink()
        return
    count = int(state.get("count", 0)) + 1
    state["count"] = count
    # redacted (the client's own token is the one secret this process
    # holds) and fenced with a run longer than any backtick run inside —
    # transport errors can echo request material, loader errors can echo
    # contract content, and both are untrusted for a public issue body
    safe_error = redact(error, _client_secrets(github)).replace(str(Path.home()), "~")[:600]
    # A recorded issue a human closed by hand stays closed: closing the
    # alarm is the maintainer's "I know" — re-opening or re-creating it
    # every threshold would be alarm spam, and recovery still clears state.
    if count >= CONTRACT_ALARM_AFTER and not state.get("issue"):
        # search open issues first: state loss must not spawn duplicates
        try:
            number = _find_alarm_issue(github, target, bot_login) or github.create_issue(
                target,
                "outerloop: launch lanes are paused",
                f"{CONTRACT_ALARM_MARKER}\nThe orchestrator's launch lanes "
                f"(intake, steward, self-initiated) have sat out {count} "
                f"consecutive ticks. The error below names the cause — a "
                f"contract that failed to load, or a panel config the climb "
                f"would reject.\n\n"
                f"{code_fence(safe_error)}\n{safe_error}\n{code_fence(safe_error)}\n\n"
                f"This issue closes itself when a tick passes cleanly.",
            )
            if number:
                state["issue"] = number
        except Exception as exc:
            log.warning("contract alarm could not post to %s: %s", target, exc)
    with contextlib.suppress(OSError):
        tmp = state_path.with_suffix(f".{os.getpid()}.tmp")
        tmp.write_text(json.dumps(state))
        os.replace(tmp, state_path)


def _client_secrets(github: Any) -> tuple[str, ...]:
    try:
        return tuple(github.secrets())
    except Exception as exc:
        # degraded redaction must not be silent: the error text goes to a
        # public issue, and a renamed auth surface would no-op the redact
        log.warning("alarm redaction has no client token (%s)", exc)
    return ()


def _contract_text(github: Any, target: str, ref: str) -> str | None:
    """The target's contract at `ref` — `.outerloop.yaml`, or None when absent."""
    from outerloop.contract import find_contract

    found = find_contract(lambda name: github.get_file_content(target, name, ref))
    return found[1] if found else None


def _find_alarm_issue(github: Any, target: str, bot_login: str) -> int:
    """Only the BOT'S own marker'd issue counts: the marker is a public
    string, and adopting a stranger's issue would let anyone suppress the
    real alarm or get their issue closed by the bot."""
    return next(
        (
            int(issue.get("number", 0))
            for issue in github.list_open_issues(target, max_pages=10)
            if has_marker(str(issue.get("body", "")), "contract-alarm")
            and is_kernel_post(issue, bot_login)
        ),
        0,
    )


def shape_service_spec(spec: ServiceSpec, limits: EffectiveLimits, contract: Any) -> ServiceSpec:
    """Clamp the operator's follow-up spec by the contract's effective
    limits. Both knobs clamp only when the contract EXPLICITLY sets them:
    a contract shapes spend downward, but an operator's deliberate config
    is never silently reduced by defaults (raising budgets is operator
    territory)."""
    if contract is None:
        return spec
    # direct attribute access: Budgets is our typed model, and a rename
    # must fail loudly here, not silently stop shaping spend downward
    if contract.budgets.session_max_turns is not None:
        spec = replace(spec, max_turns=min(spec.max_turns, limits.session_max_turns))
    if contract.budgets.followup_job_minutes is not None:
        spec = replace(spec, time_minutes=min(spec.time_minutes, limits.followup_job_minutes))
    return spec


def _base_dial(
    github: Any, target: str, pr: dict, main_contract: Any, main_target: str = ""
) -> str:
    """The merge dial that governs THIS PR: its own target's base-branch
    contract. The tick's contract is read from ITS configured target's main;
    it applies only to a main-based PR of that same target — any other
    target or base is fetched from the PR's own coordinates, and unreadable
    or unparsable means "manual" (never arm on doubt)."""
    base_ref = str((pr.get("base") or {}).get("ref", ""))
    default = ""
    if not base_ref or target == main_target:  # only these need the default branch
        try:
            default = github.default_branch(target)
        except Exception as exc:
            log.warning("default-branch read failed for %s: %s", target, exc)
            if not base_ref:
                return "manual"
    base_ref = base_ref or default
    if default and base_ref == default and target == main_target:
        return str(getattr(main_contract, "merge", "manual"))
    try:
        from outerloop.contract import load_contract

        raw = _contract_text(github, target, base_ref)
        if raw is None:
            return "manual"
        return str(getattr(load_contract(raw, target), "merge", "manual"))
    except Exception as exc:
        log.warning("base-contract read failed for %s@%s: %s", target, base_ref, exc)
        return "manual"


def _kernel_armed_auto_merge(record: RunRecord, number: int) -> bool | None:
    """Whether the run's stage records the KERNEL arming auto-merge on this PR
    and not disarming it since. None means the stage has no record."""
    if "auto_merge_armed" not in record.stage:
        return None
    armed = record.stage.get("auto_merge_armed")
    if not isinstance(armed, dict):
        return False
    try:
        return int(armed.get("pr") or 0) == number
    except (TypeError, ValueError):
        return False


def _settle_auto_merge(
    root: Path,
    run_id: str,
    github: Any,
    number: int,
    auto: bool,
    bot_login: str,
    holder: str,
    now: float,
) -> None:
    """Under the lease, with the record and PR re-read: withdraw the kernel's
    own arm under the auto dial, and clear the stage record once the kernel
    holds no arm (withdrawn, off, or another PR's), so a later arm on this PR
    is a human's. A busy lease leaves it all for the next sweep."""
    from outerloop.github import is_own_login, personal_identity

    if not holder or not acquire_lease(root, run_id, holder, "", now):
        return
    try:
        record = load_record(root, run_id)
        pr = github.get_pull_request(record.target, number)
        armed = _kernel_armed_auto_merge(record, number)
        if armed is None and not personal_identity():
            # No stage record (armed before the field, or never armed): GitHub's
            # `enabled_by` still tells a dedicated identity's arm from a human's.
            # Personal mode shares the login, so there it is never read.
            armed = is_own_login(
                str(((pr.get("auto_merge") or {}).get("enabled_by") or {}).get("login") or ""),
                bot_login,
            )
        held = bool(armed and pr.get("auto_merge"))
        if held and auto:
            disarmed = github.disable_auto_merge(record.target, number)
            log.info("auto-merge withdrawal on %s#%s: %s", record.target, number, disarmed)
            held = not disarmed
        if record.stage.get("auto_merge_armed") and not held:
            stage = {**record.stage, "auto_merge_armed": {}}
            save_record(root, RunRecord(**{**record.__dict__, "stage": stage}), now)
    finally:
        release_lease(root, run_id)


def _observe_auto_pr(
    root: Path,
    record: RunRecord,
    github: Any,
    pr: dict,
    now: float,
    bot_login: str,
    holder: str = "",
) -> None:
    from outerloop.inbox import Message, append, thread_for

    auto = _base_dial(github, record.target, pr, None) == "auto"
    number = int(record.pr_url.rstrip("/").split("/")[-1])
    on = bool(pr.get("auto_merge"))
    if (auto and on) or (not on and record.stage.get("auto_merge_armed")):
        _settle_auto_merge(root, record.run_id, github, number, auto, bot_login, holder, now)
    if not auto:
        return
    head = str((pr.get("head") or {}).get("sha") or "")
    if record.state != PARKED:
        return
    if record.auto_blessed_head and head and head != record.auto_blessed_head:
        append(
            run_dir(root, record.run_id),
            Message(
                0,
                "head-moved",
                "git",
                thread_for(record),
                now,
                f"head:{head}",
                {
                    "head": head,
                    "text": f"The PR head moved to {head}; it is not the head "
                    "the kernel measured, so it will not merge itself. Fold it in and submit "
                    "again, or a human merges it.",
                },
            ),
        )


def _rebless_candidate(root: Path, record: RunRecord, github: Any, tip: str) -> RunRecord:
    """Recover only an ancestry refusal; all other merge guards still apply."""
    from outerloop.attempt import _contains_tip
    from outerloop.github import Workspace
    from outerloop.ledger_branch import read_ledger

    if record.auto_blessed_head:
        return record
    measured = record.auto_bless_base
    if record.auto_bless_reason_kind:
        if record.auto_bless_reason_kind != "base_moved":
            return record
    else:
        sha = r"[0-9a-fA-F]{7,40}"
        match = re.fullmatch(
            rf"base moved: \S+ (?:{sha} != measured |tip {sha} moved past measured base )({sha})",
            record.auto_bless_reason,
        )
        if not match:
            return record
        measured = match[1]
    if not measured:
        return record
    head = record.auto_publish_head
    if not head:
        number = int(record.pr_url.rstrip("/").split("/")[-1])
        _, _, pendings = read_ledger(github, record.target)
        heads = {
            p.published_head
            for p in pendings.values()
            if p.run_id == record.run_id and p.pr_number == number
        }
        if len(heads) != 1:
            return record
        head = heads.pop()
    ws = Workspace(root=run_dir(root, record.run_id) / "ws")
    if not head or not _contains_tip(ws, tip, measured, github, record.target):
        return record
    if not _contains_tip(ws, tip, head, github, record.target):
        return record
    return replace(
        record,
        auto_blessed_head=head,
        auto_bless_reason="",
        auto_bless_reason_kind="",
        auto_bless_base=measured,
        auto_publish_head=head,
    )


def _merge_blessed_pr(
    root: Path,
    record: RunRecord,
    github: Any,
    pr: dict,
    holder: str,
    now: float,
    bot_login: str = "",
) -> bool:
    from outerloop.github import GitHubError
    from outerloop.inbox import human_pending

    number = int(record.pr_url.rstrip("/").split("/")[-1])

    def why_not(record: RunRecord, pr: dict, dial: str, tip: str, contains_base: bool) -> str:
        """Return the first reason this PR cannot be merged now, or "" when it can."""
        from outerloop.study import is_study_record

        head = str((pr.get("head") or {}).get("sha", ""))
        checks = (
            (record.state != PARKED, "the run is not parked"),
            (record.agent_id.startswith("steward"), "a steward's PR is a human's to merge"),
            (is_study_record(record), "a study PR is a human's to merge"),
            (
                not record.auto_blessed_head,
                "no head was blessed at publish"
                + (f": {record.auto_bless_reason}" if record.auto_bless_reason else ""),
            ),
            # the author's jobs and the loop's own messages (verdicts, results, CI)
            # do not hold a cleared head, or an author that keeps revising never
            # lets it merge; a human's comment still waits for the author
            (human_pending(run_dir(root, record.run_id), record), "a comment waits for the author"),
            (pr.get("state") != "open" or bool(pr.get("merged")), "the PR is not open"),
            (bool(pr.get("draft")), "the PR is a draft"),
            (head != record.auto_blessed_head, f"the head {head[:8]} is not the blessed one"),
            (
                not contains_base,
                f"the head {head[:8]} does not contain the base tip {tip[:8]}",
            ),
            (
                pr.get("mergeable_state") != "clean",
                f"{getattr(github, 'name', '') or 'GitHub'} says {pr.get('mergeable_state')}",
            ),
            (dial != "auto", "the base contract is not auto"),
        )
        return next((reason for failed, reason in checks if failed), "")

    if not acquire_lease(root, record.run_id, holder, "", now):
        return False
    try:
        # re-read both under the lease: a wake may have moved the record, and
        # the base may have moved since the sweep read the PR (the merge API
        # guards only the head)
        record = load_record(root, record.run_id)
        pr = github.get_pull_request(record.target, number)
        dial = _base_dial(github, record.target, pr, None)
        base_ref = str((pr.get("base") or {}).get("ref") or "")
        if not base_ref:
            log.warning("cannot merge PR without a base branch ref")
            return False
        try:
            tip = github.branch_sha(record.target, base_ref)
        except GitHubError as exc:
            log.warning("cannot read PR base branch tip (GitHub status %s)", exc.status)
            return False
        if not tip:
            log.warning("cannot merge PR without a base branch tip")
            return False
        saved = record
        record = _rebless_candidate(root, record, github, tip)
        try:
            contains_base = bool(record.auto_blessed_head) and github.head_contains(
                record.target, tip, record.auto_blessed_head
            )
        except GitHubError as exc:
            log.warning("cannot compare PR head with base tip (GitHub status %s)", exc.status)
            return False
        reason = why_not(record, pr, dial, tip, contains_base)
        if reason:
            from outerloop.markers import has_marker, marker
            from outerloop.study import is_study_record

            reason = redact(reason, _client_secrets(github))
            log.info("merge of %s#%s waits: %s", record.target, number, reason)
            if dial != "auto" or is_study_record(record):
                # a manual-merge or study PR is a human's to merge; nothing to explain
                return False
            try:
                comments = github.list_comments(record.target, number)
                latest = next(
                    (
                        str(c.get("body") or "")
                        for c in reversed(comments)
                        if has_marker(str(c.get("body") or ""), "self-merge-status")
                        and is_kernel_post(c, bot_login or _bot_login_default())
                    ),
                    "",
                )
            except Exception as exc:
                log.warning(
                    "self-merge status lookup failed: %s", redact(str(exc), _client_secrets(github))
                )
                return False
            status = f"Self-merge waiting: {reason}."
            previous = latest.replace(marker("self-merge-status"), "").strip()
            if previous != status:
                github.comment(record.target, number, f"{marker('self-merge-status')}\n{status}")
            return False
        methods = github.allowed_merge_methods(record.target)
        if not methods:
            log.warning("no allowed merge methods for %s; skipping merge this sweep", record.target)
            return False
        if record != saved:
            from outerloop.attempt import _self_merge_line

            github.append_pull_body(
                record.target, number, _self_merge_line(record.auto_blessed_head, "")
            )
            save_record(root, record, now)
        return bool(
            github.merge_pull(
                record.target, number, methods[0].lower(), expected_head=record.auto_blessed_head
            )
        )
    finally:
        release_lease(root, record.run_id)


def _last_worked_ts(root: Path) -> float | None:
    """The `ts` of the last tick that COMPLETED its work, or None if there is no
    readable marker (first tick, or a corrupt/missing file). The coalesce guard
    keys on this, NOT the heartbeat: the heartbeat is stamped at tick START (for
    the watchdog), so a tick that crashes mid-work still leaves a fresh
    heartbeat — coalescing on that would suppress the very recovery tick. The
    work marker is written only at a full tick's END, so a failed tick never
    hides behind it."""
    # The marker is a best-effort optimization we write ourselves; ANY failure
    # reading/parsing/converting a corrupt file (OSError, ValueError,
    # OverflowError on a huge int, RecursionError on deep nesting, ...) must
    # degrade to "no marker" so coalesce simply proceeds — it can never crash the
    # tick before its heartbeat. bool is an int subclass, so exclude it; inf/nan
    # are not usable elapsed anchors.
    try:
        payload = json.loads((root / WORK_MARKER_NAME).read_text())
        ts = payload.get("ts") if isinstance(payload, dict) else None
        if not isinstance(ts, int | float) or isinstance(ts, bool):
            return None
        val = float(ts)
        return val if math.isfinite(val) else None
    except Exception as exc:
        log.debug("work marker unreadable, coalescing as if absent: %s", exc)
        return None


def _mark_worked(root: Path, now: float) -> None:
    """Record that a tick completed its work at `now` — the coalesce signal.
    Best-effort: a marker that cannot be written must not fail the tick."""
    try:
        tmp = root / f".{WORK_MARKER_NAME}.tmp"
        tmp.write_text(json.dumps({"ts": now}))
        os.replace(tmp, root / WORK_MARKER_NAME)
    except OSError as exc:
        log.warning("work-marker write failed: %s", exc)


def mark_tick_complete(root: Path, report: TickReport, now: float) -> None:
    """Stamp the coalesce marker iff the tick actually did work, at real
    COMPLETION time (the caller passes time.time() AFTER tick() returns). A
    paused/coalesced tick leaves it untouched; a tick that raised never reaches
    here — so only a genuinely completed tick can coalesce the next one, and a
    long tick's marker reflects when it finished, not when it started."""
    if not report.paused and not report.coalesced:
        _mark_worked(root, now)


def write_heartbeat(root: Path, now: float, disk: dict[str, object] | None = None) -> None:
    """Best-effort: a heartbeat that cannot be written (full disk) must not
    kill the tick — the tick can still end runs and post to GitHub."""
    payload: dict[str, object] = {"ts": now, "host": socket.gethostname(), "pid": os.getpid()}
    if disk is not None:
        payload["disk"] = disk
    try:
        tmp = root / f".{HEARTBEAT_NAME}.tmp"
        tmp.write_text(json.dumps(payload))
        os.replace(tmp, root / HEARTBEAT_NAME)
    except OSError as exc:
        log.warning("heartbeat write failed: %s", exc)


def _holder_alive(compute: Compute, lease_job_id: str) -> bool | None:
    """True/False when Slurm answered; None when it could not (an outage
    must not look like a dead holder)."""
    if not lease_job_id:
        return None
    try:
        state = compute.status(lease_job_id)
    except SlurmQueryError:
        return None
    return not (is_terminal(state) or state == GONE)


def _wake(
    root: Path,
    record: RunRecord,
    reason: str,
    dispatcher: WakeDispatcher,
    now: float,
    holder: str,
) -> bool:
    """Lease-guarded wake. True when this tick delivered (or handed off) it.

    The attempt counter is bumped BEFORE dispatch, so a dispatcher that dies
    mid-delivery still counts toward the stuck threshold.
    """
    if not acquire_lease(root, record.run_id, holder, holder_job_id="", now=now):
        return False
    try:  # re-read under the lease: the run may have ended since the listing
        record = load_record(root, record.run_id)
    except Exception:
        release_lease(root, record.run_id)
        raise
    if record.state == ENDED:
        release_lease(root, record.run_id)
        return False
    bumped = replace(
        record,
        wake_attempts=record.wake_attempts + 1,
        # repair legacy records as we touch them: save_record (rightly)
        # refuses to write a waiting run without a deadline
        deadline=record.deadline if record.deadline > 0 else now,
    )
    save_record(root, bumped, now)
    try:
        holder_job = dispatcher.dispatch(bumped, reason)
    except Exception as exc:
        log.warning("wake dispatch failed for %s: %s: %s", record.run_id, type(exc).__name__, exc)
        release_lease(root, record.run_id)
        return False
    if holder_job and not local_mode():
        # An async wake job now owns the lease; it releases on completion,
        # and the TTL/holder-dead check reaps it if it dies.
        update_lease_holder(root, record.run_id, f"wake-job:{holder_job}", holder_job, now)
    else:
        # No job to hand the lease to — or a LOCAL dispatch, which ran the
        # whole wake synchronously: the attempt already finished and released
        # its own lease, and recreating one under a terminal job id would
        # make the next sweep reap a corpse instead of delivering.
        release_lease(root, record.run_id)
    return True


WAKE_SPEC_NAME = "wake-spec.json"


def dispatch_wake_armed(root: Path) -> bool:
    """Dispatched wakes are on unless the operator turned them off:
    OUTERLOOP_DISPATCH_WAKE set to 0/off/false/no, or a `<root>/DISARM_WAKE`
    sentinel (touch/rm, no chain restart). Read by the tick and by every park,
    so a disarm takes effect at once."""
    if os.environ.get("OUTERLOOP_DISPATCH_WAKE", "").strip().casefold() in _WAKE_OFF:
        return False
    return not (root / DISARM_WAKE_SENTINEL).exists()


def write_wake_spec(root: Path, spec: ServiceSpec) -> None:
    """Publish the tick's wake recipe for the jobs that park runs: a park
    submits its own wake (`arm_wake`) with exactly the tick's settings, so
    dispatched wakes stay one recipe with one owner."""
    data = {
        k: (str(v) if isinstance(v, Path) else v)
        for k, v in asdict(spec).items()
        if k != "gpu_lanes"  # deployment config stays out of the persisted wake recipe
    }
    tmp = root / f".{WAKE_SPEC_NAME}.{os.getpid()}.tmp"
    tmp.write_text(json.dumps(data))
    os.replace(tmp, root / WAKE_SPEC_NAME)


def remove_wake_spec(root: Path) -> None:
    with contextlib.suppress(FileNotFoundError):
        (root / WAKE_SPEC_NAME).unlink()


def load_wake_spec(root: Path) -> ServiceSpec | None:
    """The published wake recipe, or None when dispatched wakes are not armed
    (or the file is unreadable — the sweep still delivers)."""
    try:
        data = json.loads((root / WAKE_SPEC_NAME).read_text())
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    names = {f.name for f in ServiceSpec.__dataclass_fields__.values()}
    kwargs: dict[str, Any] = {
        k: (Path(v) if k in ("run_root", "home") else v) for k, v in data.items() if k in names
    }
    try:
        return ServiceSpec(**kwargs)
    except TypeError:
        return None


def arm_wake(
    root: Path, record: RunRecord, dispatcher: WakeDispatcher, now: float, *, holder_job_id: str
) -> str:
    """Submit a parked run's wake NOW, depending on the jobs it waits on, so
    it fires the moment they finish instead of a sweep cadence (plus grace)
    later. The same job and lease as a sweep-delivered wake: a wake job that
    parks again hands its own lease to the wake it arms; any other holder (a
    tick mid-delivery) keeps it and the sweep delivers as before. Arming is
    not a redelivery, so it leaves `wake_attempts` — the sweep's stuck
    counter — alone: an eval requeued by preemption fires the afterany
    early, the wake re-parks, and that must not count toward STUCK. Returns
    the wake job id, or "" when nothing was armed. A park with nothing to
    depend on (a checkpoint sleep, a blind park) is not armed: it rides the
    deadline floor, as before."""
    if not _poll_targets(record):
        return ""
    lease = read_lease(root, record.run_id)
    if lease is not None:
        if not holder_job_id or lease.holder_job_id != holder_job_id:
            return ""
    elif not acquire_lease(
        root, record.run_id, f"park:{holder_job_id or os.getpid()}", holder_job_id="", now=now
    ):
        return ""
    if record.deadline <= 0:  # a waiting record always carries a deadline
        record = replace(record, deadline=now)
        save_record(root, record, now)
    try:
        job = dispatcher.dispatch(record, "parked")
    except Exception as exc:
        log.warning("arming the wake failed for %s: %s: %s", record.run_id, type(exc).__name__, exc)
        job = ""
    if job:
        update_lease_holder(root, record.run_id, f"wake-job:{job}", job, now)
    elif lease is None:
        release_lease(root, record.run_id)
    return job


def _armed_wake_lost(
    root: Path,
    compute: Compute,
    record: RunRecord,
    lease: Lease,
    now: float,
    grace_s: float,
    dry_run: bool,
) -> bool:
    """An armed wake that is still PENDING on its dependency after every job
    it waits on has been terminal for a full grace window is not coming
    (Slurm reports the dependency as never satisfiable, or the afterany was
    lost). Cancel it so the sweep redelivers; the lease is then reaped.

    A wake the SITE moved off the partition it was submitted to may be
    starving there — on our cluster a pending job can be shifted to a
    lower-tier catch-all partition (2026-09-02, a wake sat on one for hours) —
    but relocation alone is routine (jobs move to a sibling partition while
    still waiting on their dependencies and start on time). So a relocated
    holder counts as
    lost only once every job it waited on is terminal AND the grace window
    has run out without it starting; then it is cancelled and redelivered
    onto the requested partition."""
    if not lease.holder_job_id:
        return False
    job_ids = _poll_targets(record)
    if not job_ids:
        return False
    try:
        holder_state = compute.status(lease.holder_job_id)
        if not is_pending(holder_state):
            return False
        reason = compute.pending_reason(lease.holder_job_id)
        states = [compute.status(jid) for jid in job_ids]
    except SlurmQueryError:
        return False
    moved = _moved_off_partition(root, compute, lease.holder_job_id)
    if reason == "DependencyNeverSatisfied":
        pass
    elif not all(is_terminal(s) for s in states):
        return False  # its dependencies are still running: nothing to redeliver yet
    elif reason != "Dependency" and not moved:
        return False
    else:
        # Dependency-pending past its dependencies, or RELOCATED and eligible:
        # both get the grace window. Relocation alone is normal (the site
        # moves pending jobs routinely); a relocated wake counts as lost only
        # when every job it waited on is terminal and it still has not
        # started once the grace has run out — cancelling earlier would only
        # reset its queue age and burn a wake attempt.
        if moved:
            log.info(
                "armed wake %s for %s sits on partition %s (asked for %s) past its dependencies",
                lease.holder_job_id,
                record.run_id,
                moved[0],
                moved[1],
            )
        if record.terminal_seen <= 0:
            if not dry_run:
                save_record(root, replace(record, terminal_seen=now), now)
            return False
        if now - record.terminal_seen < grace_s:
            return False
    if dry_run:
        return True
    try:
        compute.cancel(lease.holder_job_id)
        # only a cancellation Slurm confirms lets the sweep redeliver: a
        # still-pending wake would otherwise run beside its replacement
        return not is_pending(compute.status(lease.holder_job_id))
    except Exception:
        return False


def sweep(
    root: Path,
    compute: Compute,
    dispatcher: WakeDispatcher,
    now: float,
    grace_s: float = DEFAULT_GRACE_S,
    lease_ttl_s: float = DEFAULT_LEASE_TTL_S,
    dry_run: bool = False,
    github: Any = None,
    bot_login: str = "",
) -> TickReport:
    """The backup wake layers, applied to every waiting run.

    dry_run reports what WOULD happen with zero writes — no leases, no
    attempt counters, no dispatch.
    """
    woken: list[tuple[str, str]] = []
    woken_study_ids: set[str] = set()
    study_cap_cache: dict[str, int] = {}
    deferred: list[str] = []
    reaped: list[str] = []
    stuck: list[str] = []
    holder = f"tick:{socket.gethostname()}:{os.getpid()}"
    all_records = list_runs(root)
    records = [r for r in all_records if r.state in (PARKED, RUNNING)]
    ended: list[tuple[str, str]] = []

    def wake(record: RunRecord, reason: str, tag: str) -> None:
        if dry_run or _wake(root, record, reason, dispatcher, now, holder):
            woken.append((record.run_id, tag))
            if not dry_run:
                record_event(run_dir(root, record.run_id), "wake", {"reason": reason, "tag": tag})

    ledger_blocked: set[str] = set()
    if github is not None and not dry_run:
        from outerloop.ledger_events import retry_pending
        from outerloop.runstate import LEDGER_RETRY

        # Materialize every durable publish before any merge observation, so
        # a deferred ruler reset participates in this sweep's ancestry ordering.
        for record in all_records:
            if record.state not in (PARKED, RUNNING, ENDED) or not record.stage.get(LEDGER_RETRY):
                continue
            if acquire_lease(root, record.run_id, holder, "", now):
                try:
                    record = load_record(root, record.run_id)
                    record = retry_pending(root, record, github, now)
                finally:
                    release_lease(root, record.run_id)
            if record.stage.get(LEDGER_RETRY):
                ledger_blocked.add(record.target)
        records = [load_record(root, r.run_id) for r in records]

    for record in records:
        try:
            from outerloop.attempt import end_on_request, end_requested

            # An operator ending waits for the lease: a live session finishes its
            # leg (its publish is refused) and a queued wake exits without one.
            # A running record is a session in flight (a fresh climb holds no lease):
            # it finishes its leg; _sweep_running ends it if its job died.
            if (
                not dry_run
                and record.state != RUNNING
                and end_requested(root, record.run_id)
                and acquire_lease(root, record.run_id, holder, "", now)
            ):
                try:
                    ending = end_on_request(root, record, github, now)
                finally:
                    release_lease(root, record.run_id)
                if ending:
                    ended.append((record.run_id, ending))
                    continue
            merged = False
            blessed_before = record.auto_blessed_head
            try:
                if github is not None and record.pr_url and not dry_run:
                    from outerloop.attempt import close_if_done
                    from outerloop.inbox import gather_github_messages

                    ending = (
                        ""
                        if record.target in ledger_blocked
                        else close_if_done(root, record, github, now)
                    )
                    if ending:
                        ended.append((record.run_id, ending))
                        continue
                    record = load_record(root, record.run_id)
                    pr = github.get_pull_request(
                        record.target, int(record.pr_url.rstrip("/").split("/")[-1])
                    )
                    _observe_auto_pr(root, record, github, pr, now, bot_login, holder)
                    if record.state == PARKED:
                        gather_github_messages(
                            run_dir(root, record.run_id), record, github, bot_login, now, pr
                        )
                        # a held ledger defers close_if_done, which would leave a busy
                        # author's jobs running past the merge; merge once it clears.
                        # Study PRs are always manual-merge: skip the self-merge check.
                        from outerloop.study import is_study_record

                        merged = (
                            not is_study_record(record)
                            and record.target not in ledger_blocked
                            and _merge_blessed_pr(root, record, github, pr, holder, now, bot_login)
                        )
                        if merged:
                            ending = close_if_done(
                                root, load_record(root, record.run_id), github, now
                            )
                            if ending:
                                ended.append((record.run_id, ending))
                        if merged:
                            continue
            except Exception as exc:
                log.warning(
                    "GitHub polling failed on %s: %s: %s", record.run_id, type(exc).__name__, exc
                )
                if merged:
                    continue
            if github is not None and record.pr_url and not dry_run:
                # the merge pass may have saved a new blessing; never write back a stale copy
                record = load_record(root, record.run_id)
                if record.auto_blessed_head and not blessed_before:
                    continue  # just blessed: its next step is a merge, not a wake
            if record.state != PARKED:
                continue
            _sweep_one(
                root,
                compute,
                dispatcher,
                now,
                grace_s,
                lease_ttl_s,
                dry_run,
                record,
                holder,
                wake,
                deferred,
                reaped,
                stuck,
                github,
                bot_login,
                woken_study_ids=woken_study_ids,
                study_cap_cache=study_cap_cache,
            )
        except Exception as exc:
            log.warning("sweep failed on %s: %s: %s", record.run_id, type(exc).__name__, exc)

    try:
        cancel_ended_launches(root, compute, now, dry_run)
    except Exception as exc:
        log.warning("cancel-on-end failed: %s: %s", type(exc).__name__, exc)

    return TickReport(
        swept=sum(r.state == PARKED for r in records),
        review_ended=tuple(ended),
        woken=tuple(woken),
        deferred=tuple(deferred),
        reaped_leases=tuple(reaped),
        stuck=tuple(stuck),
        # NOT the global dry_run: that flag only dries WAKE delivery;
        # ending killed climbs' records dispatches nothing and must run
        # live even while wakes stay dry.
        running_ended=tuple(_sweep_running(root, compute, now, grace_s, github, bot_login)),
    )


CANCEL_ON_END_WINDOW_S = 7 * 86400


def cancel_ended_launches(
    root: Path, compute: Compute, now: float, dry_run: bool = False
) -> list[str]:
    """Cancel on end: a run that ended while its author's launches are still
    queued or running has nothing left to read their results, so the jobs are
    cancelled — a running one included, since that is the one holding GPUs for
    a result nobody will read. The stage is stamped once every cancel
    succeeded, so an ended run costs no query afterwards; a failed scancel
    leaves the run unstamped for the next tick, and runs ended longer ago than
    the window are stamped without a query (their jobs have long left the
    queue). Returns the cancelled ids."""
    from outerloop.attempt import stage_launch_job_ids

    cancelled: list[str] = []
    for record in list_runs(root):
        if record.state != ENDED:
            continue
        stage = dict(record.stage or {})
        if stage.get("launches_cancelled"):
            continue
        job_ids = stage_launch_job_ids(record)
        recent = now - float(getattr(record, "updated", 0.0) or 0.0) <= CANCEL_ON_END_WINDOW_S
        live: list[str] = []
        if job_ids and recent:
            try:
                for jid in job_ids:
                    state = compute.status(jid)
                    if state != GONE and not is_terminal(state):
                        live.append(jid)
            except SlurmQueryError as exc:
                log.warning("cancel-on-end: %s: query failed (%s); next tick", record.run_id, exc)
                continue
        if dry_run:
            cancelled.extend(live)
            continue
        failed = False
        for jid in live:
            try:
                ok = compute.cancel(jid)
            except Exception as exc:
                ok = False
                log.warning("cancel-on-end: %s: scancel %s failed: %s", record.run_id, jid, exc)
            if ok:
                cancelled.append(jid)
            else:
                failed = True
        if failed:
            continue  # unstamped: the next tick tries again, until the window closes
        from outerloop.runstate import mark_launches_cancelled

        mark_launches_cancelled(root, record.run_id, now)
    if cancelled:
        log.info("cancel-on-end: cancelled %d launch job(s) of ended runs", len(cancelled))
    return cancelled


RESEARCH_LOG_MARKER = marker("research-log")
RESEARCH_LOG_PER_TICK = 3


def _ledger_marker(root: Path, run_id: str) -> Path:
    return run_dir(root, run_id) / "ledger-published"


def _ledger_since(root: Path, target: str) -> Path:
    return root / ("research-log-since-" + target.replace("/", "__"))


def _ledger_issue_cache(root: Path, target: str) -> Path:
    return root / ("research-log-issue-" + target.replace("/", "__"))


def service_research_log(
    root: Path,
    github: Any,
    spec: ServiceSpec,
    now: float,
    records: list[RunRecord] | None = None,
) -> int:
    """STATE-driven ledger (terra #170 r1: wiring publisher calls at terminal
    sites missed four terminal paths — attempt error, zero-change resume,
    the direct live terminal, steward): any run of this target whose
    terminal report exists but carries no published marker gets archived on
    the `research-log` branch and a two-line pointer routed — to the run's
    claimed issue never (it already got the full finish post), else to an
    open order issue naming the benchmark, else to the rolling log issue
    whose number is CACHED in the state dir (no 300-issue pagination scan,
    no duplicate creation). Running in the single tick also removes the
    concurrent-first-archive races by construction. The pointer posts only
    AFTER a successful archive (no dead links); the marker is written only
    after full success, so a crashed publish retries next tick. Runs ended
    before the feature's first pass are marker-stamped silently (no
    backfill spam).
    """
    if records is None:
        records = list_runs(root)
    since_path = _ledger_since(root, spec.target)
    first_pass = not since_path.exists()
    if first_pass:
        with contextlib.suppress(OSError):
            since_path.write_text(str(now))
    published = 0
    for record in records:
        if record.target != spec.target or not (
            record.state == ENDED or (record.state == PARKED and record.pr_url)
        ):
            continue
        marker = _ledger_marker(root, record.run_id)
        report_path = run_dir(root, record.run_id) / "report.md"
        state = ""
        with contextlib.suppress(OSError):
            state = marker.read_text()
        if state.startswith(("done", "adopted")) or not report_path.exists():
            continue
        if first_pass and (record.updated or record.created) < now:
            # adopt pre-feature history silently: browsable going forward,
            # no retroactive issue spam. Only records OLDER than the since
            # marker — a run that goes terminal during this very pass is new
            # work and publishes normally (terra #170 r2).
            with contextlib.suppress(OSError):
                marker.write_text("adopted-unpublished")
            continue
        if published >= RESEARCH_LOG_PER_TICK:
            break
        try:
            report = report_path.read_text()
        except OSError:
            continue
        from outerloop.study import is_study_record

        outcome = record.ending or (
            "studied"
            if is_study_record(record) and record.state == PARKED
            else "improved"
            if record.state == PARKED
            else "ended"
        )
        if _publish_ledger_entry(github, spec.target, root, record, outcome, report, marker, state):
            published += 1
    return published


def _publish_ledger_entry(
    github: Any,
    target: str,
    root: Path,
    record: RunRecord,
    outcome: str,
    report: str,
    marker: Path,
    state: str,
) -> bool:
    """Staged publish whose marker doubles as a WRITABILITY PROBE: stages
    are "archived" -> "pointer-pending" -> "done", and no pointer is ever
    posted in a pass where a marker write is failing (terra #170 r4: a
    persistently unwritable marker must stall the publish, not stream a
    duplicate pointer every tick). A pointer failure retries pointer-only;
    a marker lost after full success re-posts at most once; the residual
    crash-between-probe-and-post window costs at most one duplicate per
    incident, never an unbounded stream."""
    from datetime import UTC, datetime

    date = datetime.fromtimestamp(record.updated or record.created, tz=UTC).strftime("%Y-%m-%d")
    path = f"reports/{date}-{record.run_id}.md"
    # an earlier pass may have archived under an earlier date (a parked
    # archive whose record re-stamped `updated` at ENDED): the marker's own
    # second line is the authoritative path for retries and pointers
    prior = state.splitlines()
    if len(prior) > 1 and prior[1].startswith("reports/") and prior[1].endswith(".md"):
        path = prior[1]

    def _mark(value: str) -> bool:
        try:
            # the path rides the marker so readers (the board) never have to
            # re-derive the date from a timestamp that may have moved on
            marker.write_text(value + "\n" + path)
            return True
        except OSError as exc:
            log.warning("ledger marker write failed for %s: %s", record.run_id, exc)
            return False

    try:
        if not state.startswith(("archived", "pointer-pending")):
            if not github.ensure_branch(target, RESEARCH_LOG_BRANCH):
                return False
            if not github.put_file(
                target,
                path,
                report,
                RESEARCH_LOG_BRANCH,
                f"research log: {record.run_id} ({outcome})",
            ):
                return False  # retry the whole publish next tick
            if not _mark("archived"):
                return False  # unwritable state: stall BEFORE any pointer
        # the probe: a fresh successful write is the license to post
        if not _mark("pointer-pending"):
            return False
        _, url = github.ref_for(target, "blob", f"{RESEARCH_LOG_BRANCH}/{path}")
        line = (
            f"**{outcome}** `{record.benchmark}` — [report]({url})"
            if url
            else f"**{outcome}** `{record.benchmark}` — report `{path}`"
        )
        if record.pr_url:
            line += f" · {record.pr_url}"
        if record.issue_number:
            _mark("done")  # the claimed issue already received the full finish
            return True
        bench = record.benchmark.casefold()
        posted = False
        if bench:
            for issue in github.list_open_issues(target):
                text = f"{issue.get('title', '')}\n{issue.get('body') or ''}"
                if has_marker(text, "research-log") or issue.get("pull_request"):
                    continue
                if bench in text.casefold():
                    github.comment(target, int(issue["number"]), line)
                    posted = True
                    break
        if not posted:
            cache = _ledger_issue_cache(root, target)
            log_issue = 0
            with contextlib.suppress(OSError, ValueError):
                log_issue = int(cache.read_text().strip())
            if not log_issue:
                # cache miss (first use, or a lost/failed cache write): find
                # the rolling issue by its marker BEFORE creating another —
                # the cache is a fast path, never the source of truth
                # (terra #170 r5: a failed cache write must not duplicate
                # the rolling issue)
                for issue in github.list_open_issues(target):
                    if has_marker(str(issue.get("body") or ""), "research-log"):
                        log_issue = int(issue.get("number", 0))
                        break
            if not log_issue:
                _, reports_link = github.ref_for(target, "tree", f"{RESEARCH_LOG_BRANCH}/reports")
                reports_ref = (
                    f"[`{RESEARCH_LOG_BRANCH}`]({reports_link})"
                    if reports_link
                    else f"`{RESEARCH_LOG_BRANCH}`"
                )
                log_issue = github.create_issue(
                    target,
                    "Research log",
                    f"{RESEARCH_LOG_MARKER}\nOne two-line comment per finished "
                    f"outerloop run — full reports live on the {reports_ref} "
                    "branch. Results relevant to an open order issue are posted "
                    "there instead.",
                )
            if log_issue:
                with contextlib.suppress(OSError):
                    cache.write_text(str(log_issue))
                try:
                    github.comment(target, log_issue, line)
                except Exception:
                    # a stale cached number (locked/deleted/transferred issue)
                    # must not stall delivery forever: drop the cache so the
                    # next pass re-discovers or re-creates (terra #170 r5)
                    with contextlib.suppress(OSError):
                        cache.unlink()
                    raise
        _mark("done")  # write just proved out via the probe; failure = freak
        return True
    except Exception as exc:  # advisory ledger: never fail the tick
        log.warning("research-log publish failed for %s: %s", record.run_id, exc)
        return False


def _kill_stamp(root: Path, run_id: str) -> Path:
    return run_dir(root, run_id) / "attempt-terminal-seen"


def _sweep_running(
    root: Path,
    compute: Compute,
    now: float,
    grace_s: float,
    github: Any = None,
    bot_login: str = "",
) -> list[str]:
    """End `running` records whose climb job died without a verdict.

    A climb that CRASHES contains its own ending (attempt.py); a climb that is
    KILLED — walltime, preemption, scancel after the SIGTERM grace, node
    death — leaves no exception to contain, so this pass records the ending
    (the picker's stranded guard only frees the lane). Slurm truth decides:
    job terminal or GONE, plus a grace so a just-finished healthy climb can
    write its own final state first. Outage never reads as dead. Legacy
    records without a job id age out on the stranded window instead.
    """
    ended: list[str] = []
    for record in list_runs(root):
        if record.state != RUNNING:
            continue
        try:
            if record.run_job_id:
                try:
                    state = compute.status(record.run_job_id)
                except SlurmQueryError:
                    continue  # Slurm outage must not read as a dead job
                if not (is_terminal(state) or state == GONE):
                    continue  # alive; the climb owns its own record
                # Grace runs from FIRST OBSERVED terminal: during Slurm's
                # KillWait the job already reports terminal while the
                # SIGTERM containment is still writing its honest ending —
                # record age would be hours and protect nothing. The stamp
                # is a write-once SIDECAR file, never a record write: while
                # the climb may still be alive the sweep must not touch the
                # record at all (a load-modify-replace here could revert a
                # concurrently written ending), and the waiting sweep's
                # terminal_seen field stays reserved for the EXPERIMENT job.
                stamp = _kill_stamp(root, record.run_id)
                if not stamp.exists():
                    try:
                        fd = os.open(stamp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
                        try:
                            os.write(fd, f"{now}".encode())
                        finally:
                            os.close(fd)
                    except FileExistsError:
                        pass  # a concurrent tick stamped it; its clock stands
                    except OSError as exc:
                        log.warning("kill-stamp write failed for %s: %s", record.run_id, exc)
                    continue
                # An empty stamp (write failed after create — the disk-full
                # case — or a concurrent tick mid-write) must fall back to
                # mtime, NOT to epoch 0, which would skip the grace outright.
                try:
                    raw = stamp.read_text().strip()
                    seen = float(raw) if raw else stamp.stat().st_mtime
                except (OSError, ValueError):
                    try:
                        seen = stamp.stat().st_mtime
                    except OSError:
                        continue  # stamp vanished mid-read; next tick decides
                if now - seen < grace_s:
                    continue
                note = f"climb job {record.run_job_id} ended {state} without a verdict"
            else:
                # No Slurm evidence at all (legacy record, or a manual dev
                # invocation without SLURM_JOB_ID): only the run DEADLINE —
                # past which nothing legitimately lives — justifies a
                # terminal verdict; the shorter stranded window merely
                # frees the picker lane and must not author endings.
                deadline = record.deadline if record.deadline > 0 else (record.created + 24 * 3600)
                if now < deadline:
                    continue
                note = "running with no recorded climb job, past its run deadline"
            fresh = load_record(root, record.run_id)
            if fresh.state != RUNNING:
                continue  # the climb landed its own ending meanwhile
            for jid in _poll_targets(fresh):
                # defensive: no current path records an experiment while
                # still running, but an orphan GPU job burning budget
                # after its run is declared dead must never survive one
                with contextlib.suppress(Exception):
                    compute.cancel(jid)
            from outerloop.attempt import end_requested, finish_run, requested_note
            from outerloop.runstate import OPERATOR

            # A pending operator request names the ending: its session died first.
            requested = end_requested(root, fresh.run_id)
            if requested and fresh.issue_number and github is None:
                continue  # the operator ending must tell its issue; a later tick ends it
            if requested:
                ending, note = OPERATOR, requested_note(root, fresh.run_id)
            else:
                ending = ABORTED
                note += " — ended by the sweep (a killed climb leaves no exception to contain)"
            finish_run(
                root,
                fresh,
                ending,
                note,
                now,
                # an operator ending tells the requesting issue, like every other path
                github if requested else None,
                forge=github,
                auth=github.credential() if github is not None else None,
                bot_login=bot_login,
            )
            # every ending produces a report — but never clobber one the
            # climb already wrote before it was killed
            report_path = run_dir(root, record.run_id) / "report.md"
            if not report_path.exists():
                try:
                    report_path.write_text(
                        f"# Run report — {record.target} / {record.benchmark}\n"
                        f"Outcome: **{ending}** (climb job killed)\n"
                        f"Note: {note}\n"
                    )
                except OSError as exc:
                    log.warning("sweep report write failed for %s: %s", record.run_id, exc)
            log.warning("sweep ended running run %s: %s", record.run_id, note)
            ended.append(record.run_id)
        except Exception as exc:  # per-record isolation, like the waiting sweep
            log.warning("running-sweep failed on %s: %s", record.run_id, exc)
    return ended


def _moved_off_partition(root: Path, compute: Compute, job_id: str) -> tuple[str, str] | None:
    """(actual, wanted) when a queued kernel job no longer sits in the
    partition the wake recipe asks for, else None. Unknown either way —
    no recipe, a compute without partitions, a failed query — is None:
    never cancel on doubt."""
    spec = load_wake_spec(root)
    if spec is None:
        return None
    wanted = spec.job_partition or spec.partition
    if not wanted:
        return None
    try:
        actual = compute.job_partition(job_id)
    except (SlurmQueryError, ValueError, AttributeError):
        return None
    # both sides may be comma-separated lists: moved only when the job holds
    # NONE of the partitions the recipe asked for; empty is unknown, not moved
    have = {p.strip() for p in actual.split(",") if p.strip()}
    want = {p.strip() for p in wanted.split(",") if p.strip()}
    if not have or have & want:
        return None
    return actual, wanted


def _poll_targets(record: RunRecord) -> list[str]:
    """Every Slurm job this run waits on. The single `experiment_job_id` is
    the common case; a MULTI-job park (candidate + siblings, or several author
    launches) records no single id — its jobs live in the stage's `afterany`
    dependency string, the one source that always names them all. Without
    this fallback a multi-job park is blind and rides the deadline floor."""
    if record.experiment_job_id:
        return [record.experiment_job_id]
    afterany = str((record.stage or {}).get("afterany", ""))
    return [t for t in afterany.split(":")[1:] if t]


def _study_max_active(
    root: Path,
    record: RunRecord,
    github: Any,
    cache: dict[str, int],
) -> int:
    """Resolve `contract.study.budgets.max_active_studies` for `record.target`."""
    if record.target in cache:
        return cache[record.target]
    from outerloop.contract import StudyBudgets, load_contract

    raw: str | None = None
    if github is not None:
        try:
            branch = str((record.stage or {}).get("base_branch") or "")
            if not branch:
                branch = github.default_branch(record.target)
            raw = _contract_text(github, record.target, branch)
        except Exception:
            raw = None
    if raw is None:
        ws_path = run_dir(root, record.run_id) / "ws"
        if ws_path.is_dir():
            try:
                from outerloop.github import Workspace, contract_at

                base_sha = str((record.stage or {}).get("base_sha") or "HEAD")
                raw = contract_at(Workspace(root=ws_path), base_sha)
            except Exception:
                raw = None
    cap = StudyBudgets().max_active_studies
    if raw is not None:
        try:
            contract = load_contract(raw, record.target)
            if contract.study is not None:
                cap = int(contract.study.budgets.max_active_studies)
        except Exception:
            pass
    cache[record.target] = cap
    return cap


def _can_wake_parked_study_pr(
    root: Path,
    record: RunRecord,
    compute: Compute,
    now: float,
    lease_ttl_s: float,
    github: Any,
    woken_study_ids: set[str],
    study_cap_cache: dict[str, int],
) -> bool:
    """Reserve study and global capacity before waking a passively parked study PR."""
    from outerloop.study import STUDY_AGENT_PREFIX, is_study_record

    if not is_study_record(record) or not record.pr_url:
        return True
    if _study_holds_slot(record, root=root, compute=compute, now=now, lease_ttl_s=lease_ttl_s):
        return True

    fresh_records = list_runs(root)
    stranded_cutoff = now - STRANDED_RUNNING_S
    active_studies = 0
    for r in fresh_records:
        if r.target != record.target or r.state == ENDED or not is_study_record(r):
            continue
        if r.state == RUNNING and max(r.updated, r.created) <= stranded_cutoff:
            continue
        if r.run_id in woken_study_ids or _study_holds_slot(
            r, root=root, compute=compute, now=now, lease_ttl_s=lease_ttl_s
        ):
            active_studies += 1
    for agent, pending in list_pendings(root, record.target):
        marker_agent = str(pending.get("agent_id") or agent)
        if not (
            str(pending.get("benchmark", "")).startswith("study:")
            or (not pending.get("benchmark") and marker_agent.startswith(STUDY_AGENT_PREFIX))
        ):
            continue
        if _pending_landed(pending, fresh_records, record.target, agent_fallback=agent):
            continue
        alive = _holder_alive(compute, str(pending.get("job_id", "")))
        expired = now - float(pending.get("submitted_at", 0.0)) > PENDING_TTL_S
        if alive is True or (not expired and alive is not False):
            active_studies += 1

    max_studies = _study_max_active(root, record, github, study_cap_cache)
    if active_studies >= max_studies:
        log.info(
            "sweep: study PR %s waits for a study slot (%d/%d active)",
            record.run_id,
            active_studies,
            max_studies,
        )
        return False

    global_cap = read_limits(root).value(record.target, "max_active_attempts")
    if global_cap is not None:
        total_active, _ = _active_global_attempts(
            root, record.target, fresh_records, compute, now, lease_ttl_s=lease_ttl_s
        )
        extra_woken = sum(
            1
            for r in fresh_records
            if r.target == record.target
            and r.run_id in woken_study_ids
            and not _study_holds_slot(
                r, root=root, compute=compute, now=now, lease_ttl_s=lease_ttl_s
            )
        )
        if total_active + extra_woken >= global_cap:
            log.info(
                "sweep: study PR %s waits for global attempt capacity (%d/%d active)",
                record.run_id,
                total_active + extra_woken,
                global_cap,
            )
            return False
    return True


def _sweep_one(
    root: Path,
    compute: Compute,
    dispatcher: WakeDispatcher,
    now: float,
    grace_s: float,
    lease_ttl_s: float,
    dry_run: bool,
    record: RunRecord,
    holder: str,
    wake,
    deferred: list[str],
    reaped: list[str],
    stuck: list[str],
    github: Any = None,
    bot_login: str = "",
    *,
    woken_study_ids: set[str] | None = None,
    study_cap_cache: dict[str, int] | None = None,
) -> None:
    # Leases first: a LIVE wake in flight owns this run — even the stuck
    # verdict must wait for it (its session may be the one that succeeds).
    lease = read_lease(root, record.run_id)
    if lease is not None:
        alive = _holder_alive(compute, lease.holder_job_id)
        if not lease_is_stale(lease, now, lease_ttl_s, alive):
            if not _armed_wake_lost(root, compute, record, lease, now, grace_s, dry_run):
                return
            record = load_record(root, record.run_id)
        if dry_run:
            reaped.append(record.run_id)
            return
        if not reap_lease(root, record.run_id, reaper=f"{os.getpid()}-{now}", expected=lease):
            return  # a concurrent tick reaped it first; it owns redelivery
        reaped.append(record.run_id)

    from outerloop.attempt import end_requested

    if end_requested(root, record.run_id):
        return  # an operator ending is pending: never wake the run again

    from outerloop.rebind import requested

    if requested(root, record.run_id):
        wake(record, "operator rebind", "configuration")
        return

    from outerloop.inbox import wake_pending

    job_ids = _poll_targets(record)
    messages = wake_pending(run_dir(root, record.run_id), record)
    if not job_ids and not messages and record.deadline <= 0:
        return
    if outage_active(
        root, now, role="steward" if record.agent_id.startswith("steward") else "solver"
    ):
        return

    from outerloop.harness import resume_config_block

    blocked = resume_config_block(record.stage)
    if blocked:
        log.warning("run %s: %s", record.run_id, blocked)
        deferred.append(record.run_id)
        return

    from outerloop.endpoints import EndpointUnavailable, resolve_endpoint

    try:
        _, profile = resolve_endpoint(record.author_model, record.author_backend or "claude")
        if profile:
            _ = profile.url
    except EndpointUnavailable as exc:
        from outerloop.endpoint_wait import unavailable

        unavailable(None if dry_run else root, record.run_id, exc, now)
        deferred.append(record.run_id)
        return
    except ValueError:
        pass  # Existing configuration validation reports permanent errors.

    # Layer 5: too many failed attempts is a terminal, reported state.
    if record.wake_attempts >= MAX_WAKE_ATTEMPTS:
        if not dry_run:
            from outerloop.attempt import finish_run

            finish_run(
                root,
                record,
                STUCK,
                f"{record.wake_attempts} wake attempts without progress",
                now,
                forge=github,
                auth=github.credential() if github is not None else None,
                bot_login=bot_login,
            )
        stuck.append(record.run_id)
        return

    # Only a positive pending requirement represents a configuration wake.
    # A successful resume removes it before any subsequent normal sleep.
    if int(str(record.stage.get("hermes_resume_required_chars", 0))) > 0:
        wake(record, "resume configuration unblocked", "configuration")
        return

    job_ids = _poll_targets(record)
    if not job_ids:
        if messages:
            woken_ids = woken_study_ids if woken_study_ids is not None else set()
            cap_cache = study_cap_cache if study_cap_cache is not None else {}
            if not _can_wake_parked_study_pr(
                root, record, compute, now, lease_ttl_s, github, woken_ids, cap_cache
            ):
                deferred.append(record.run_id)
                return
            wake(record, "inbox messages", "inbox")
            from outerloop.study import is_study_record

            if is_study_record(record):
                woken_ids.add(record.run_id)
            return
        # No job ids to poll. A BLIND PARK (the measurer could not read Slurm,
        # so `MeasurementPending` carried no ids) still hibernated with a
        # deadline — the deadline floor is its ONLY wake, so fire on it. A
        # genuinely mid-write record has no deadline and is left alone.
        # (A jobless CHECKPOINT SLEEP arrives here too — its deadline is
        # near-term by construction, attempt.py sizes it to the next sweep
        # pass, not the 12h queue slack that protects queued jobs.)
        if record.deadline > 0 and now > record.deadline:
            wake(record, "blind park past deadline", "deadline")
        return

    try:
        states = [compute.status(jid) for jid in job_ids]
    except SlurmQueryError:
        # Layer 4's rule: query failure is "Slurm unknown", never "gone".
        deferred.append(record.run_id)
        return

    # deadline <= 0 cannot be written by save_record for waiting runs;
    # if one exists anyway (legacy/hand-edited), treat it as already past
    # for GONE — a vanished-experiment wake is safe — but never for
    # PENDING, where the consequence would be cancelling a healthy job.
    past_deadline = record.deadline <= 0 or now > record.deadline

    if all(is_terminal(s) for s in states):
        state = ",".join(sorted(set(states)))
        # Layer 3, with real grace: time runs from when the sweep FIRST
        # saw every job terminal, not from submission — the afterany
        # job gets the full window to deliver before the backup steps in.
        # Local compute has no afterany jobs to wait for (jobs are
        # terminal at submit): the sweep IS the delivery, so grace would
        # only cost a whole extra loop iteration.
        if local_mode():
            wake(record, f"experiment {state}", state)
            return
        if record.terminal_seen <= 0:
            if dry_run:
                # no writes in dry-run: report the would-wake now so the
                # terminal path is visible to live plumbing checks
                wake(record, f"experiment {state}", state)
            else:
                save_record(
                    root,
                    replace(
                        record,
                        terminal_seen=now,
                        # repair legacy records as we touch them (see _wake)
                        deadline=record.deadline if record.deadline > 0 else now,
                    ),
                    now,
                )
            return
        if now - record.terminal_seen >= grace_s:
            wake(record, f"experiment {state}", state)
    elif any(is_pending(s) for s in states) and record.deadline > 0 and now > record.deadline:
        # Past the deadline with a job still queued. Ask Slurm WHY before
        # calling it unschedulable: a busy queue or the account's own cap is
        # a wait a scientist would sit out, so the deadline moves out by one
        # slack window instead (observed 2026-09-06: four launches pending on
        # QOSMaxGRESPerUser were about to be cancelled and re-launched into
        # the same cap). Local compute has no queue and no reasons.
        pending = [j for j, s in zip(job_ids, states, strict=True) if is_pending(s)]
        reason_of = getattr(compute, "pending_reason", None)
        reasons: dict[str, str] = {}
        if reason_of is not None:
            try:
                reasons = {j: str(reason_of(j)) for j in pending}
            except SlurmQueryError:
                deferred.append(record.run_id)  # unknown is never "cancel"
                return
        if reasons and all(is_queue_wait(r) for r in reasons.values()):
            extended = now + BLIND_PARK_SLACK_MIN * 60
            if not dry_run:
                save_record(root, replace(record, deadline=extended), now)
            log.info(
                "sweep: %s waits in the queue (%s); deadline extended by %d min",
                record.run_id,
                ", ".join(f"{j}={r}" for j, r in reasons.items()),
                BLIND_PARK_SLACK_MIN,
            )
            return
        # Unschedulable in practice: cancel every non-terminal job
        # (best-effort — scancel trouble must not abort the sweep), then
        # wake with that fact.
        if not dry_run:
            for jid, s in zip(job_ids, states, strict=True):
                if is_terminal(s) or s == GONE:
                    continue
                try:
                    compute.cancel(jid)
                except Exception as exc:  # scancel trouble is never fatal here
                    log.warning("cancel %s failed: %s", jid, exc)
        wake(record, "experiment unschedulable (pending past deadline)", "unschedulable")
    elif past_deadline and all(is_terminal(s) or s == GONE for s in states):
        # done-or-vanished, at least one GONE (all-terminal handled above)
        wake(record, "experiment vanished from Slurm", "vanished")
    # something RUNNING, recently pending, or GONE before the deadline (sacct
    # lags right after submission): nothing to do yet.


def _launches_held(root: Path) -> bool:
    """True when the operator's HOLD_LAUNCHES file is present; says so once."""
    path = root / HOLD_LAUNCHES_SENTINEL
    if not path.exists():
        return False
    log.info("launches held: %s", path)
    return True


def tick(
    root: Path,
    compute: Compute,
    dispatcher: WakeDispatcher,
    now: float,
    grace_s: float = DEFAULT_GRACE_S,
    lease_ttl_s: float = DEFAULT_LEASE_TTL_S,
    dry_run: bool = False,
    github: Any = None,
    service_spec: ServiceSpec | None = None,
    service_dry_run: bool = False,
    min_free_bytes: int = DEFAULT_MIN_FREE_BYTES,
    min_tick_s: float = DEFAULT_MIN_TICK_S,
) -> TickReport:
    """One full tick. Pause sentinel wins over everything: a paused loop
    heartbeats (so the watchdog stays quiet) but touches nothing.

    Disk preflight and HOLD_LAUNCHES gate fresh intake, self-initiated and
    steward runs; existing runs still receive wakes. A session started on a full or
    nearly-full filesystem dies mid-flight in ways that lose data. The sweep
    still runs — its writes are small, per-record contained, and ending runs
    matters more when storage is failing, not less.
    """
    # Heartbeat FIRST, before any probe: check_disk touches $HOME (a
    # different filesystem), and a hung mount there must not starve the
    # watchdog signal. The disk-annotated heartbeat follows once known. The
    # coalesce guard reads the last COMPLETED tick's marker (not the heartbeat).
    prior_worked = _last_worked_ts(root)
    write_heartbeat(root, now)
    read_limits(root)
    disk_health = check_disk(root, min_free_bytes=min_free_bytes)
    write_heartbeat(root, now, disk=disk_health.as_dict())
    for warning in disk_health.warnings():
        log.warning("disk: %s", warning)
    if (root / PAUSE_SENTINEL).exists():
        log.info("pause sentinel present; tick is a no-op")
        return TickReport(paused=True)
    # Coalesce a congestion pile-up: if a tick COMPLETED its work within
    # min_tick_s, this one is redundant (that recent tick already swept and
    # launched). Keyed on the work marker (stamped by the CALLER at real
    # completion time), not the heartbeat, so a tick that crashed mid-work does
    # not suppress this recovery tick. Heartbeat still written above, so the
    # watchdog stays fed and the chain stays alive.
    if min_tick_s > 0 and prior_worked is not None:
        elapsed = now - prior_worked
        if elapsed < 0:
            # marker dated in the future -> the clock jumped back; never coalesce
            # on it (that could stall the loop), and surface it rather than fail
            # silently.
            log.warning(
                "work marker is %.0fs in the future (clock skew?); not coalescing", -elapsed
            )
        elif elapsed < min_tick_s:
            log.info(
                "coalescing: last completed tick %.0fs ago (< %.0fs); tick is a no-op",
                elapsed,
                min_tick_s,
            )
            return TickReport(coalesced=True, launch_blocked=_launches_held(root))
    author_errors: set[str] = set()
    if service_spec is not None:
        _preflight_claim_overrides(service_spec, author_errors)
    report = sweep(
        root,
        compute,
        dispatcher,
        now,
        grace_s,
        lease_ttl_s,
        dry_run=dry_run,
        github=github,
        bot_login=service_spec.bot_login if service_spec else "",
    )
    # Housekeeping: ended runs shed ws/ and ws-home/ after a grace period;
    # when the state filesystem's write probe failed, the grace is waived and
    # the sweep frees oldest-first until the probe passes, then the preflight
    # is taken again so launch lanes can come back this very tick.
    # Force-shed (waive the grace) only when the state root cannot be WRITTEN,
    # not merely when it is below the free-space threshold: a writable disk
    # that is just low keeps the 24 h grace so a post-mortem is not deleted
    # under someone. A dry-run tick sheds nothing (the destructive lane obeys
    # the zero-writes contract, like sweep()).
    shed: list[str] = []
    if not dry_run:
        cannot_write = not disk_health.state_root.writable
        # Bounded per tick so shedding (rm -rf of tens of thousands of files
        # per workspace on a networked FS) never blows the tick's own timeout:
        # a few runs on a healthy disk, more but still time-boxed when it is
        # failing. The backlog drains over several ticks.
        shed = shed_ended_workspaces(
            root,
            now,
            force=cannot_write,
            limit=25 if cannot_write else 3,
            time_budget_s=300.0 if cannot_write else 120.0,
            until_ok=(lambda: check_disk(root, min_free_bytes=min_free_bytes).state_root.writable)
            if cannot_write
            else None,
        )
        if shed and cannot_write:
            disk_health = check_disk(root, min_free_bytes=min_free_bytes)
            write_heartbeat(root, now, disk=disk_health.as_dict())
    if shed:
        from dataclasses import replace as _dc_replace

        report = _dc_replace(report, shed=tuple(shed))
    launch_ok = disk_health.launch_ok()
    if not launch_ok:
        log.warning("disk preflight failed; launch lanes are OFF this tick")
    if _launches_held(root):
        launch_ok = False
    report = replace(report, disk=tuple(disk_health.warnings()), launch_blocked=not launch_ok)
    # Mid-leg sync is serviced regardless of follow-up/board servicing: it
    # only needs the workspace and the PAT (a git fetch, no GitHub REST and
    # no contract), and a live session waiting on `sync` must not depend on
    # whether github/contract loaded this tick.
    if service_spec is not None:
        # Share one snapshot after the sweep's mutations. Services that publish
        # outcomes or act on a current record read it again before acting.
        tick_records = list_runs(root)
        service_syncs(root, service_spec, now, tick_records)
    # a dry run reports and writes nothing: no download, no seed
    if github is not None and service_spec is not None and service_spec.target and not dry_run:
        try:
            service_eval_cache(root, github, service_spec.target)
        except Exception as exc:  # advisory: a cold cache costs a download, never a tick
            log.warning("eval cache warm failed: %s: %s", type(exc).__name__, exc)
    if github is not None and service_spec is not None:
        # expired flight snapshots die with their TTL, not with a human.
        # One home suffices: every lane's spec derives from service_spec
        # via replace(), so all flights share this checkout's flights/ dir.
        # Blind means delete nothing — but only QUERY failures count as
        # blindness; a compute backend missing the method is a programming
        # error and propagates.
        try:
            live_names = compute.active_job_names()
        except SlurmQueryError as exc:
            log.warning("cannot list live jobs (%s); reaping no flights this tick", exc)
            live_names = None
        if live_names is not None:
            with contextlib.suppress(Exception):
                reaped = reap_flights(service_spec.home, now, live_job_names=live_names)
                if reaped:
                    log.info("reaped %d expired flight snapshot(s)", reaped)
        # ONE contract fetch per tick feeds every lane: the requested and
        # self-initiated lanes need its benchmarks, and all three lanes now
        # take their session/job limits from its budgets — clamped by our
        # ceilings (limits.py), so a target shapes spend, never raises it.
        # A failed fetch leaves parked servicing running on defaults;
        # the launch lanes need the contract and sit out this tick.
        contract = None
        if service_spec.target:
            contract_error: str | None = "contract file missing on main"
            try:
                from outerloop.contract import load_contract

                raw = _contract_text(
                    github, service_spec.target, github.default_branch(service_spec.target)
                )
                if raw is not None:
                    contract = load_contract(raw, service_spec.target)
                    contract_error = None
            except Exception as exc:
                log.warning("contract fetch failed for %s: %s", service_spec.target, exc)
                contract_error = f"{type(exc).__name__}: {exc}"
            if contract_error is None:
                # a bad panel config idles the same launch lanes a bad
                # contract does — same silent-idle class, so it rides the
                # same alarm
                panel_error = _panel_preflight_error(service_spec)
                if panel_error:
                    contract_error = f"panel preflight: {panel_error}"
            try:
                contract_alarm(
                    root,
                    github,
                    service_spec.target,
                    contract_error,
                    now,
                    bot_login=service_spec.bot_login,
                )
            except Exception as exc:
                log.warning("contract alarm failed: %s", exc)
        limits = effective_limits(contract.budgets if contract is not None else None)
        # The contract's followup walltime only overrides when EXPLICITLY
        # set — and only DOWNWARD from the operator's spec value: strictly-
        # downward shaping must hold against operator config too, not just
        # against the module defaults.
        spec = shape_service_spec(service_spec, limits, contract)
        try:
            # Outcome publication reads current records after the sweep.
            service_research_log(root, github, spec, now)
        except Exception as exc:  # the ledger is advisory; the tick continues
            log.warning("research-log service failed: %s", exc)
        intake_job = (
            service_intake(
                root,
                github,
                compute,
                spec,
                now,
                contract,
                limits,
                dry_run=service_dry_run,
                records=tick_records,
                author_errors=author_errors,
            )
            if launch_ok and contract is not None
            else None
        )
        steward_job = (
            service_steward(
                root,
                github,
                compute,
                spec,
                now,
                contract,
                limits,
                dry_run=service_dry_run,
                records=tick_records,
            )
            if launch_ok and intake_job is None and contract is not None
            else None
        )
        study_job = (
            service_study(
                root,
                github,
                compute,
                spec,
                now,
                contract,
                dry_run=service_dry_run,
                records=tick_records,
                author_errors=author_errors,
            )
            if launch_ok and intake_job is None and steward_job is None and contract is not None
            else None
        )
        self_job = None
        if (
            launch_ok
            and intake_job is None
            and steward_job is None
            and study_job is None
            and contract is not None
        ):
            try:
                self_job = service_self_initiated(
                    root,
                    compute,
                    spec,
                    contract,
                    now,
                    limits=limits,
                    dry_run=service_dry_run,
                    records=tick_records,
                    author_errors=author_errors,
                )
            except Exception as exc:
                log.warning("self-initiated selection failed: %s", exc)
        # AFTER the launch block: a run started this tick is on the strip
        # this tick, not the next one
        service_boards(root, github, spec.target, contract, now, compute)
        report = replace_report(
            report,
            intake_job,
            self_job,
            disk_health.warnings(),
            not launch_ok,
            steward_job,
            study_job,
        )
    # The coalesce marker is stamped by the CALLER at real completion time (see
    # main / mark_tick_complete) — not here with the start-of-tick `now`, which
    # a tick longer than the window would leave stale.
    return report


def service_eval_cache(root: Path, github: Any, target: str) -> str:
    """Warm the target's seed cache from its default branch's lockfile
    (docs/design/eval-cache.md). Cheap when nothing changed: two file reads
    and a hash. Returns the warmer's one-word status."""
    from outerloop.evalcache import warm

    status = warm(root, target, github, github.default_branch(target))
    if status != "unchanged":
        log.info("eval cache for %s: %s", target, status)
    return status


def service_syncs(
    root: Path, spec: Any, now: float, records: list[RunRecord] | None = None
) -> None:
    """Honor mid-leg sync requests: a LIVE session asked for fresh origin/*
    refs and is waiting inside its own clock. The fetch pins the canonical
    URL (never the workspace's mutable remote config) and only refs/remotes
    are written — safe next to the session's local git use. Best-effort per
    run; a failure leaves the request standing for the next cycle."""
    from outerloop.github import Workspace
    from outerloop.syscall import mark_synced, sync_requested

    if records is None:
        records = list_runs(root)
    for record in records:
        if record.state != RUNNING:
            continue
        workspace = run_dir(root, record.run_id) / "ws"
        if not workspace.is_dir():
            continue
        requested_at = sync_requested(workspace)
        if requested_at is None:
            continue
        try:
            forge = forge_from_env(spec.pat_file, spec.github_app_file)
            ws = Workspace(
                root=workspace,
                auth=(forge.credential() if (spec.pat_file or spec.github_app_file) else None),
                url=forge.clone_url(record.target),
            )
            ws.configure_channels(record.channels, record.agent_id)
            ws.fetch_origin()
            mark_synced(workspace, requested_at)
            log.info("synced origin refs for %s", record.run_id)
        except Exception as exc:
            log.warning("sync failed for %s: %s", record.run_id, exc)


def service_boards(
    root: Path, github: Any, target: str, contract: Any, now: float, compute: Any = None
) -> None:
    """The climb board and the live strip, together and advisory: the views
    publish from the first tick (before any run ends), and a failure never
    stops the tick. With a compute backend, the strip also carries the
    kernel's queue (its own Slurm jobs, attributed to agents)."""
    # ONE snapshot for the whole board pass: the climb rows, the live strip,
    # and the queue's owner maps all read the SAME records, so they share it
    # rather than each re-walking runs/. Taken here (end of tick) so a run
    # ended earlier this tick already shows.
    records = list_runs(root)
    try:
        from outerloop.climbboard import contract_directions, service_climb_board

        service_climb_board(root, github, target, contract_directions(contract), records)
    except Exception as exc:
        log.warning("climb board service failed: %s", exc)
    try:
        from outerloop.climbboard import service_status

        queue = None
        if compute is not None:
            try:
                queue = compute.queue_snapshot()
            except Exception as exc:  # blind this tick: the strip publishes without a queue
                log.warning("queue snapshot failed: %s", exc)
        service_status(root, github, target, now, contract, queue=queue, records=records)
    except Exception as exc:  # each is advisory ALONE: one failing never mutes the other
        log.warning("status strip service failed: %s", exc)


def replace_report(
    report: TickReport,
    intake_job: tuple[str, str] | None = None,
    self_job: tuple[str, str] | None = None,
    disk_warnings: list[str] | None = None,
    launch_blocked: bool = False,
    steward_job: tuple[str, str] | None = None,
    study_job: tuple[str, str] | None = None,
) -> TickReport:
    from dataclasses import replace as dc_replace

    return dc_replace(
        report,
        intake=intake_job or ("", ""),
        self_initiated=self_job or ("", ""),
        disk=tuple(disk_warnings or ()),
        launch_blocked=launch_blocked,
        steward=steward_job or ("", ""),
        study=study_job or ("", ""),
    )


MAX_ACTIVE_RUNS_PER_TARGET = 1
SELF_INITIATED_COOLDOWN_S = 6 * 3600
# the crash-loop floor: a launch that died pre-record backs off at least
# this long regardless of the contract's cooldown dial
DEAD_LAUNCH_BACKOFF_S = 30 * 60
# An running run untouched for this long is a crashed climb job; it must
# not block the lane forever, but the window must exceed the LONGEST honest
# job — the 120-min contract ceiling plus the panel allowance the tick adds
# (~4.5 h at the defaults) plus queue-start slack — or the picker declares a
# live run stranded and starts a second one on the same target, breaking the
# one-active-run serialization. Its cooldown entry still applies, so a
# crashed benchmark isn't immediately retried.
STRANDED_RUNNING_S = 12 * 3600
# A pending marker older than this is dead even if squeue can't be read.
PENDING_TTL_S = 4 * 3600


def pick_self_initiated(
    records: list[RunRecord],
    contract: Any,
    target: str,
    now: float,
    dead_attempts: dict[str, float] | None = None,
    live_pendings: list[tuple[str, float]] | None = None,
) -> str | None:
    """The benchmark to climb next on `target`, or None.

    Deliberately boring (the planning agent upgrades this later): serialize
    to one active run per target, respect the contract's weekly budget and a
    per-benchmark cooldown, then choose the benchmark least recently
    attempted — untouched ones first. Only this target's runs count toward
    any of it. `dead_attempts` maps benchmark -> submitted_at for launches
    that died BEFORE writing a run record (per-benchmark tombstones) — each
    counts toward cooldown with a crash-loop floor, so alternating
    pre-record failures can't ping-pong every tick (terra #172 r2/r3).
    """
    from outerloop.study import is_study_record

    mine = [r for r in records if r.target == target and not is_study_record(r)]

    def stranded(r: RunRecord) -> bool:
        return r.state == RUNNING and now - max(r.updated, r.created) > STRANDED_RUNNING_S

    active = [r for r in mine if r.state != ENDED and not stranded(r)]
    if len(active) >= _attempt_width(contract):
        return None
    week_ago = now - 7 * 24 * 3600
    # queued slots count toward the weekly budget BEFORE their records
    # exist, or a width-N target with one run left could submit N (terra
    # #173 r2); when a marker lands, the service clears it before calling
    # here, so a run is never counted twice
    queued = sum(1 for _, submitted_at in live_pendings or [] if submitted_at >= week_ago)
    if sum(1 for r in mine if r.created >= week_ago) + queued >= contract.budgets.runs_per_week:
        return None
    last_attempt: dict[str, float] = {}
    for r in mine:
        if r.benchmark:
            last_attempt[r.benchmark] = max(last_attempt.get(r.benchmark, 0.0), r.created)
    for bench_name, submitted_at in (dead_attempts or {}).items():
        last_attempt[bench_name] = max(last_attempt.get(bench_name, 0.0), submitted_at)
    for bench_name, submitted_at in live_pendings or []:
        # a queued sibling starts its benchmark's cooldown clock too:
        # width spreads across benchmarks first, and re-picking the same
        # one needs the contract to have set cooldown to 0 (portfolio)
        if bench_name:
            last_attempt[bench_name] = max(last_attempt.get(bench_name, 0.0), submitted_at)
    cooldown_min = getattr(contract.budgets, "attempt_cooldown_minutes", None)
    cooldown_s = SELF_INITIATED_COOLDOWN_S if cooldown_min is None else cooldown_min * 60
    # A launch that died BEFORE writing a run record is invisible to the
    # runs_per_week cap, so its cooldown attribution is the ONLY crash-loop
    # guard — it keeps a floor even when the contract dials cooldown to 0
    # (terra #172: zero cooldown otherwise resubmits a crashing launch
    # every tick, uncapped).
    dead_benches = set(dead_attempts or ())
    candidates = sorted(
        contract.benchmarks,
        key=lambda b: (last_attempt.get(b.name, 0.0), b.name),
    )
    for bench in candidates:
        floor_s = cooldown_s
        if bench.name in dead_benches:
            floor_s = max(cooldown_s, DEAD_LAUNCH_BACKOFF_S)
        if now - last_attempt.get(bench.name, 0.0) >= floor_s:
            return str(bench.name)
    return None


def _tombstone_path(root: Path, target: str, benchmark: str) -> Path:
    safe = f"{target.replace('/', '__')}__{benchmark}"
    return root / "pending-dead" / (safe + ".json")


def write_tombstone(root: Path, target: str, benchmark: str, submitted_at: float) -> None:
    """Per-benchmark crash memory: a launch died before writing a record, so
    nothing else (runs_per_week, cooldown-by-records) can see it. The
    tombstone persists independently of the live pending marker — a second
    benchmark's launch must not erase it (terra #172 r3)."""
    path = _tombstone_path(root, target, benchmark)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"submitted_at": submitted_at}))
    except OSError as exc:
        log.warning("tombstone write failed for %s/%s: %s", target, benchmark, exc)


def read_tombstones(root: Path, target: str, contract: Any, now: float) -> dict[str, float]:
    """benchmark -> submitted_at for unserved crash tombstones; entries past
    their window (the larger of the crash floor and the contract cooldown)
    are pruned on read."""
    cooldown_min = getattr(contract.budgets, "attempt_cooldown_minutes", None)
    cooldown_s = SELF_INITIATED_COOLDOWN_S if cooldown_min is None else cooldown_min * 60
    window = max(DEAD_LAUNCH_BACKOFF_S, cooldown_s)
    out: dict[str, float] = {}
    prefix = target.replace("/", "__") + "__"
    dead_dir = root / "pending-dead"
    if not dead_dir.is_dir():
        return out
    for path in dead_dir.glob(prefix + "*.json"):
        bench = path.stem[len(prefix) :]
        try:
            submitted_at = float(json.loads(path.read_text())["submitted_at"])
        except (OSError, ValueError, KeyError, TypeError):
            with contextlib.suppress(OSError):
                path.unlink()
            continue
        if now - submitted_at > window:
            with contextlib.suppress(OSError):
                path.unlink()  # backoff served
            continue
        out[bench] = submitted_at
    return out


# WIDTH slots and intake issue IDs use suffixed marker names; the pattern also fences
# list_pendings against a longer target that shares this one's file-name
# prefix (org/foo vs org/foobar — "/" encodes as "__", so glob alone is
# ambiguous)
_SLOT_AGENT_RE = re.compile(r"agent-\d+")


def _pending_path(root: Path, target: str, agent: str = "") -> Path:
    # agent "" is the legacy single-slot name, still read for back-compat
    # with a marker written before the width dial deployed. The slot
    # separator is "@" because it CANNOT appear in a GitHub owner/repo
    # name — any character legal in repo names ("_", ".", "-") would make
    # org/pilot's slot file collide with some other target's legacy file
    # (org/pilot__agent-01 is a valid repo).
    suffix = f"@{agent}" if agent else ""
    return root / "pending" / (target.replace("/", "__") + suffix + ".json")


def list_pendings(root: Path, target: str) -> list[tuple[str, dict[str, Any]]]:
    """(agent, marker) for every live pending marker of `target` — one per
    WIDTH slot or intake issue, plus the legacy un-suffixed marker from a pre-width deploy
    (attributed to agent-01)."""
    out: list[tuple[str, dict[str, Any]]] = []
    stem = target.replace("/", "__")
    pending_dir = root / "pending"
    if not pending_dir.is_dir():
        return out
    for path in sorted(pending_dir.glob(stem + "*.json")):
        name = path.stem
        if name == stem:
            agent = ""
        elif name.startswith(stem + "@") and re.fullmatch(
            r"(?:agent|intake|study)-\d+", name[len(stem) + 1 :]
        ):
            agent = name[len(stem) + 1 :]
        else:
            continue  # a longer target sharing this prefix (org/foo vs org/foobar)
        try:
            data = json.loads(path.read_text())
        except (OSError, ValueError):
            continue
        if isinstance(data, dict) and "submitted_at" in data:
            out.append((agent or str(data.get("agent_id") or "agent-01"), data))
    return out


def write_pending(
    root: Path,
    target: str,
    benchmark: str,
    job_id: str,
    now: float,
    agent: str = "",
    issue_number: int = 0,
) -> None:
    path = _pending_path(root, target, agent)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    payload: dict[str, object] = {
        "benchmark": benchmark,
        "job_id": job_id,
        "submitted_at": now,
        "agent_id": agent,
    }
    if issue_number:
        payload["issue_number"] = issue_number
    tmp.write_text(json.dumps(payload))
    os.replace(tmp, path)


def clear_pending(root: Path, target: str, agent: str = "") -> None:
    _pending_path(root, target, agent).unlink(missing_ok=True)


def _pending_landed(
    pending: dict[str, Any],
    records: list[RunRecord],
    target: str,
    *,
    agent_fallback: str = "",
) -> bool:
    agent = str(pending.get("agent_id") or agent_fallback)
    job_id = str(pending.get("job_id", ""))
    if agent.startswith("intake-"):
        return any(r.target == target and r.run_job_id == job_id for r in records)
    if str(pending.get("benchmark", "")).startswith("study:") or (
        not pending.get("benchmark") and agent.startswith("study-")
    ):
        submitted_at = float(pending["submitted_at"])
        issue_no = int(pending.get("issue_number") or 0)
        return any(
            r.target == target
            and (
                (bool(job_id) and r.run_job_id == job_id)
                or (
                    not r.run_job_id
                    and r.agent_id == agent
                    and r.created >= submitted_at
                    and (not issue_no or r.issue_number == issue_no)
                )
            )
            for r in records
        )
    return any(
        r.target == target
        and r.created >= float(pending["submitted_at"]) - 60
        and (not agent or r.agent_id == agent)
        for r in records
    )


def _study_holds_slot(
    record: RunRecord,
    *,
    root: Path | None = None,
    compute: Compute | None = None,
    now: float = 0.0,
    lease_ttl_s: float = DEFAULT_LEASE_TTL_S,
) -> bool:
    """True while a study occupies a concurrency slot (`max_active_studies` and
    global `max_active_attempts`). A parked open study PR waiting passively on
    human review holds no slot; a running study, a pre-PR study, or an open
    study PR woken under a live wake lease or sleeping on active follow-up jobs
    or capacity DOES."""
    if record.state == ENDED:
        return False
    if record.state != PARKED or not record.pr_url:
        return True
    stage = record.stage or {}
    if (
        record.experiment_job_id
        or stage.get("phase")
        or stage.get("afterany")
        or stage.get("capacity_wait")
    ):
        return True
    if root is not None:
        lease = read_lease(root, record.run_id)
        if lease is not None:
            alive = _holder_alive(compute, lease.holder_job_id) if compute is not None else None
            if not lease_is_stale(lease, now, lease_ttl_s, alive):
                return True
    return False


def _active_global_attempts(
    root: Path,
    target: str,
    records: list[RunRecord],
    compute: Compute,
    now: float,
    *,
    lease_ttl_s: float = DEFAULT_LEASE_TTL_S,
) -> tuple[int, int]:
    """Single source of truth for global and non-study active attempt counts.

    Returns `(total_active, non_study_active)` for `target`, filtering stranded
    `RUNNING` records identically across all lanes, counting studies iff
    `_study_holds_slot` is true (including live wake leases), and counting live
    unlanded pending markers.
    """
    from outerloop.study import STUDY_AGENT_PREFIX, is_study_record

    stranded_cutoff = now - STRANDED_RUNNING_S
    total = 0
    non_study = 0
    for r in records:
        if r.target != target or r.state == ENDED:
            continue
        if r.state == RUNNING and max(r.updated, r.created) <= stranded_cutoff:
            continue
        if is_study_record(r):
            if _study_holds_slot(r, root=root, compute=compute, now=now, lease_ttl_s=lease_ttl_s):
                total += 1
        else:
            total += 1
            non_study += 1
    for agent, pending in list_pendings(root, target):
        marker_agent = str(pending.get("agent_id") or agent)
        if _pending_landed(pending, records, target, agent_fallback=agent):
            continue
        alive = _holder_alive(compute, str(pending.get("job_id", "")))
        expired = now - float(pending.get("submitted_at", 0.0)) > PENDING_TTL_S
        if alive is True or (not expired and alive is not False):
            total += 1
            if not (
                marker_agent.startswith(STUDY_AGENT_PREFIX)
                or str(pending.get("benchmark", "")).startswith("study:")
            ):
                non_study += 1
    return total, non_study


def _attempt_width(contract: Any) -> int:
    width = getattr(getattr(contract, "budgets", None), "max_active_attempts", None)
    return int(width) if width else MAX_ACTIVE_RUNS_PER_TARGET


def _free_agent_slot(occupied: set[str], width: int, slots: Sequence[str] = ()) -> str | None:
    # Operator-chosen slots keep their listed order; the width still caps
    # how many of them may run at once, so slots never add capacity.
    if slots:
        return next((s for s in slots if s not in occupied), None)
    for i in range(1, width + 1):
        agent = f"agent-{i:02d}"
        if agent not in occupied:
            return agent
    return None


def _climb_panel_argv(spec: ServiceSpec) -> list[str]:
    """Panel args for a climb job; empty when the operator disabled the panel."""
    if not spec.panel.strip():
        return []
    argv = ["--panel", spec.panel]
    if spec.panel_key_file:
        argv += ["--panel-key-file", spec.panel_key_file]
    return argv


def _malformed_override_targets() -> tuple[str, ...] | None:
    """Recover target scope only from a readable JSON object; otherwise hold all."""
    from outerloop.author_overrides import SETTING

    try:
        data = json.loads(os.environ.get(SETTING, ""))
    except ValueError:
        return None
    return tuple(data) if isinstance(data, dict) and data else None


def _claim_overrides(target: str) -> Mapping[str, tuple[AuthorOverride, ...]]:
    from outerloop.author_overrides import overrides

    try:
        return overrides()
    except ValueError:
        targets = _malformed_override_targets()
        if targets is not None and target not in targets:
            return {}
        raise


def _claim_author_error(spec: ServiceSpec, agent_id: str, reported: set[str] | None = None) -> str:
    """Use the author preflight for claims, logging each affected entry once per tick."""
    error = _author_config_error(spec, agent_id)
    if not error or isinstance(error, EndpointWaitReason):
        return error
    from outerloop.author_overrides import overrides

    try:
        selected = next((o for o in overrides().get(spec.target, ()) if o.matches(agent_id)), None)
        slots = ", ".join(selected.slots) if selected and selected.slots else "all"
        scope = f"target {spec.target}, slots {slots}"
    except ValueError:
        targets = _malformed_override_targets()
        scope = f"targets {', '.join(targets)}, slots all" if targets else "all targets, slots all"
    message = f"fresh claims held: {scope}: author misconfigured — {error}"
    if reported is None or message not in reported:
        log.error("%s", message)
        if reported is not None:
            reported.add(message)
    return error


def _preflight_claim_overrides(spec: ServiceSpec, reported: set[str]) -> None:
    from outerloop.author_overrides import overrides

    try:
        entries = overrides()
    except ValueError:
        targets = _malformed_override_targets()
        _claim_author_error(
            replace(spec, target=targets[0] if targets else spec.target), "agent-01", reported
        )
        return
    for target, group in entries.items():
        for entry in group:
            _claim_author_error(
                replace(spec, target=target),
                entry.slots[0] if entry.slots else "agent-01",
                reported,
            )


def _selected_author(spec: ServiceSpec, agent_id: str = "agent-01") -> tuple[str, str]:
    from outerloop.attempt import fleet_author_model

    selected = next(
        (o for o in _claim_overrides(spec.target).get(spec.target, ()) if o.matches(agent_id)), None
    )
    if selected:
        return selected.backend, selected.resolved_model()
    backend = os.environ.get("OUTERLOOP_AUTHOR_BACKEND") or "claude"
    return backend, fleet_author_model(backend)


def _selected_author_limits(
    spec: ServiceSpec, agent_id: str = "agent-01", budgets: Any = None
) -> EffectiveLimits | None:
    selected = next(
        (o for o in _claim_overrides(spec.target).get(spec.target, ()) if o.matches(agent_id)), None
    )
    if selected is None or (
        selected.session_minutes is None and selected.session_max_turns is None
    ):
        return None
    return effective_limits(
        budgets,
        session_minutes=selected.session_minutes,
        session_max_turns=selected.session_max_turns,
    )


def _climb_author_argv(
    spec: ServiceSpec, agent_id: str = "agent-01", limits: EffectiveLimits | None = None
) -> list[str]:
    from outerloop.attempt import effective_author_credential
    from outerloop.author_overrides import overrides

    try:
        if not overrides():
            return []
    except ValueError:
        _claim_overrides(spec.target)  # Only unaffected targets may bind the fleet author.
    backend, model = _selected_author(spec, agent_id)
    credential = effective_author_credential(backend, model)
    selected_limits = _selected_author_limits(spec, agent_id)
    limit_argv = []
    if selected_limits is not None:
        from dataclasses import asdict

        bound = capped_limits(limits or selected_limits, spec.max_job_minutes)
        limit_argv = ["--author-limits", json.dumps(asdict(bound))]
    return [
        *limit_argv,
        "--author-bound",
        "--author-backend",
        backend,
        "--model",
        model,
        "--key-file",
        str(credential.key_file),
        *(
            ["--author-overridden"]
            if any(o.matches(agent_id) for o in _claim_overrides(spec.target).get(spec.target, ()))
            else []
        ),
    ]


def _author_config_error(spec: ServiceSpec, agent_id: str = "agent-01") -> str:
    from outerloop.attempt import author_config_error
    from outerloop.endpoints import EndpointUnavailable, resolve_endpoint

    try:
        backend, model = _selected_author(spec, agent_id)
        _, profile = resolve_endpoint(model, backend)
        if profile:
            _ = profile.url  # Readiness before claim: a missing address never spends an attempt.
        return author_config_error(backend, model, spec.image)
    except EndpointUnavailable as exc:
        from outerloop.endpoint_wait import unavailable

        unavailable(None, "", exc, 0)
        return EndpointWaitReason(str(exc))
    except (ClaudeModelUnset, ValueError) as exc:
        return str(exc)


def _panel_preflight_error(
    spec: ServiceSpec, agent_id: str = "agent-01", *, record: RunRecord | None = None
) -> str:
    """Why the climb would die at startup on this panel config ("" when it
    won't): the lens spec, then the key file — each checked with the climb's
    OWN rules (resolve_lenses for grammar and author/model inheritance;
    FileTokenProvider for exists/mode-600/non-empty), so preflight and climb
    cannot disagree.

    Preflighted BEFORE claiming or submitting: the climb CLI fails loudly,
    but by then an intake issue is already claimed — and pick_issue never
    reclaims — so the strand must be caught on the tick host, which shares
    the home filesystem the climb will read."""
    if not spec.panel.strip():
        return ""
    try:
        from outerloop.attempt import (
            PANEL_KEY_DEFAULT,
            _shelled_judge_key_path,
            effective_author_credential,
        )
        from outerloop.endpoints import author_model_setting
        from outerloop.github import FileTokenProvider
        from outerloop.panel import resolve_lenses

        try:
            lenses = resolve_lenses(
                spec.panel,
                os.environ.get("OUTERLOOP_AUTHOR_BACKEND", "").strip() or "claude",
                author_model_setting(
                    os.environ.get("OUTERLOOP_AUTHOR_BACKEND") or "claude",
                    os.environ.get("OUTERLOOP_AUTHOR_MODEL", "").strip(),
                ),
            )
        except ValueError as exc:
            return str(exc)
        from outerloop.endpoints import resolve_endpoint
        from outerloop.harness import hermes_resume_max_chars

        if any(backend == "hermes" for _, backend, _ in lenses):
            hermes_resume_max_chars()
        author_key_file = ""
        if record is None:
            author_backend, author_model = _selected_author(spec, agent_id)
        else:
            from outerloop.attempt import fleet_author_model, resume_author

            fleet_backend = os.environ.get("OUTERLOOP_AUTHOR_BACKEND") or "claude"
            author_backend, author_model, author_key_file = resume_author(
                record, fleet_author_model(fleet_backend), fleet_backend
            )
        author_credential = effective_author_credential(
            author_backend, author_model, author_key_file
        )
        author_path = author_credential.key_file
        traditional = []
        for kind, backend, model in lenses:
            _, profile = resolve_endpoint(model, backend)
            if profile is None:
                traditional.append((kind, backend, model))
                continue
            profile.validate_runtime(backend)
            if not spec.image or not Path(spec.image).is_file():
                return f"a {backend} endpoint panel lens requires a real container image"
            from outerloop.endpoints import validate_judge_key_file

            validate_judge_key_file(
                profile,
                author_path,
                spec.panel_key_file or PANEL_KEY_DEFAULT,
            )
            if profile.key() == author_credential.key():
                return "a panel judge key is the author key (role separation)"
            if backend == "hermes":
                from outerloop.hermes_install import hermes_ready

                repo = os.environ.get("REVIEW_HERMES_REPO", "")
                if not repo or not hermes_ready(Path(repo).expanduser()):
                    return "hermes panel needs REVIEW_HERMES_REPO with pinned source and runtime"
        lenses = tuple(traditional)
        # non-claude (shelled) lenses: mirror the climb's rules exactly, per
        # backend — image required, the judge's OWN key (set + absolute +
        # neither the author's nor the claude panel key + readable), and for
        # hermes its pinned clone.
        shelled = {
            "codex": "OUTERLOOP_PANEL_CODEX_KEY_FILE",
            "hermes": "OUTERLOOP_PANEL_HERMES_KEY_FILE",
        }
        for lens_backend, key_env in shelled.items():
            if not any(backend == lens_backend for _, backend, _ in lenses):
                continue
            if not spec.image or not Path(spec.image).is_file():
                return (
                    f"a {lens_backend} panel lens requires a real container image "
                    f"(OUTERLOOP_IMAGE={spec.image!r})"
                )
            # the key rules live with the climb's own builder, so the paths
            # cannot drift
            try:
                key_path = _shelled_judge_key_path(
                    backend=lens_backend,
                    key_file_env=key_env,
                    author_backend=author_backend,
                    claude_panel_path=Path(spec.panel_key_file or PANEL_KEY_DEFAULT).expanduser(),
                )
            except ValueError as exc:
                return str(exc)
            key = FileTokenProvider(key_path).token()
            if key_path.resolve() == author_path.resolve() or (
                key and key == author_credential.key()
            ):
                return "a panel judge key is the author key (role separation)"
            if lens_backend == "hermes":
                repo = os.environ.get("REVIEW_HERMES_REPO", "").strip()
                from outerloop.hermes_install import hermes_ready

                if not repo or not hermes_ready(Path(repo).expanduser()):
                    return (
                        "a hermes panel lens needs the pinned source and runtime; "
                        "run bash scripts/install_hermes.sh "
                        f"{repo or '$REVIEW_HERMES_REPO'}"
                    )
                from outerloop.role_runner import HERMES_PROVIDERS

                provider = os.environ.get("REVIEW_HERMES_PROVIDER", "").lower() or "openrouter"
                if provider not in HERMES_PROVIDERS:
                    return (
                        f"unknown REVIEW_HERMES_PROVIDER {provider!r} "
                        f"(have: {sorted(HERMES_PROVIDERS)})"
                    )
        if not any(backend == "claude" for _, backend, _ in lenses):
            return ""  # codex-only panel: the claude key checks below don't apply
        if any(not model for _, backend, model in lenses if backend == "claude"):
            # a claude lens without its own model runs the deployment's
            try:
                default_claude_model()
            except ClaudeModelUnset as exc:
                return str(exc)
        path = Path(spec.panel_key_file or PANEL_KEY_DEFAULT).expanduser()
        if not path.is_absolute():
            # the climb runs from a flight directory, not the tick's cwd — a
            # relative path that resolves here could still miss there
            return f"panel key path {path} is relative; only absolute paths fly"
        # the AUTHOR key the climb will actually use resolves per the fleet backend
        # (claude vs codex keys coexist), config-driven like the climb itself — so
        # the role-separation check compares the panel key against the RIGHT author
        # key, and a codex run is never judged by a stray Claude key.
        author = author_path
        if not author.is_absolute():
            # same rule as the panel key: the climb resolves paths from a
            # flight directory, so a relative author path both misconfigures
            # the author AND defeats the role-separation comparison below
            return f"author key path {author} is relative; only absolute paths fly"
        if path.resolve() == author.resolve():
            return (
                f"panel key file {path} is the author key file "
                "(role separation: the verifier needs its own key)"
            )
        # ADC-only deployments (Vertex covering the claude panel) hold no
        # Anthropic key at all — the same tolerance role_key applies at run
        # time, so the preflight and the climb agree.
        from outerloop.role_runner import role_key

        key = role_key(path)
        if key and key == author_credential.key():
            return "a panel judge key is the author key (role separation)"
        return ""
    except Exception as exc:
        # never raises: an unexpected failure (partial deploy, ELOOP, unset
        # HOME) must fail closed WITH the alarm, not abort the tick that
        # would have written it
        return f"{type(exc).__name__}: {exc}"


def _attempt_job_minutes(spec: ServiceSpec, limits: EffectiveLimits) -> int:
    """The submitted climb walltime: contract budget + panel allowance,
    clamped at the partition cap. Warns when the cap cuts below the session
    budget — the self-deadline would then fire before the author's own
    clock, and that must be a visible operator choice, never a silent
    surprise."""
    from outerloop.limits import ATTEMPT_OVERHEAD_MINUTES

    wanted = limits.attempt_job_minutes + _panel_job_minutes(spec, limits)
    job = min(wanted, spec.max_job_minutes)
    if job < wanted:
        log.info(
            "climb job clamped to %d min by the partition cap (worst case "
            "wanted %d); slow panel rounds fail safe via the self-deadline",
            job,
            wanted,
        )
    if job < limits.session_minutes + ATTEMPT_OVERHEAD_MINUTES:
        log.warning(
            "work-job cap %d min leaves no runway around the %d-min session "
            "(the orchestrator needs ~%d min); sessions or endings will be "
            "cut short by the self-deadline",
            job,
            limits.session_minutes,
            ATTEMPT_OVERHEAD_MINUTES,
        )
    return job


def _panel_job_minutes(spec: ServiceSpec, limits: EffectiveLimits) -> int:
    """Extra walltime the panel needs, ADDED to the contract-clamped job
    budget: the contract's knobs cap the AUTHOR's spend and their ceilings
    deliberately cannot raise ours (limits.py), so the panel — the
    orchestrator's own gate, flipped on by the tick — brings its own time.
    Worst case: three sequential reads of every lens (initial, post-revision,
    merged-tree) on the judge budget, plus one revision wake on the session
    budget. The revision's re-measure rides the margin the self-deadline
    already fails safe on."""
    lenses = [entry for entry in spec.panel.split(",") if entry.strip()]
    if not lenses:
        return 0
    from outerloop.roles import reviewer_spec, verifier_spec

    judge_minutes = max(reviewer_spec().budget.walltime_s, verifier_spec().budget.walltime_s) // 60
    return 3 * len(lenses) * judge_minutes + limits.session_minutes


def _climb_limit_argv(limits: EffectiveLimits, job_minutes: int) -> list[str]:
    """Climb-CLI flags carrying the tick-resolved limits: the job's ACTUAL
    walltime rides along (contract budget + any panel allowance, clamped at
    the partition cap — exactly what the JobSpec gets) so the climb arms its
    self-deadline against the real clock (Slurm delivers no signals to our
    processes on the cluster). The session shrinks to fit a
    CAPPED job with the same rule limits.effective_limits applies to
    contract values — better a short session that ends cleanly than a full
    one the self-deadline kills mid-flight."""
    session = capped_limits(limits, job_minutes).session_minutes
    return [
        "--max-turns",
        str(limits.session_max_turns),
        "--session-minutes",
        str(session),
        "--job-minutes",
        str(job_minutes),
    ]


def service_self_initiated(
    root: Path,
    compute: Compute,
    spec: ServiceSpec,
    contract: Any,
    now: float,
    limits: EffectiveLimits | None = None,
    dry_run: bool = False,
    records: list[RunRecord] | None = None,
    author_errors: set[str] | None = None,
) -> tuple[str, str] | None:
    """The default background mode: when nothing else needs doing, climb the
    least-recently-attempted benchmark.

    A pending marker written at submit time bridges the gap between
    `compute.submit` and the climb job writing its run record — without it,
    every tick during Slurm queue latency would launch a duplicate climb.
    """
    author_errors = author_errors if author_errors is not None else set()
    limits = limits if limits is not None else effective_limits(getattr(contract, "budgets", None))
    paused = outage_active(root, now, role="solver")
    if paused:
        log.info("self-initiated lane paused (api outage: %s)", paused)
        return None
    try:
        if records is None:
            records = list_runs(root)
        # one read, so width and slots come from the same file (an invalid one
        # sets every width to zero)
        operator = read_limits(root)
        operator_slots = operator.slot_list(spec.target)
        operator_cap = operator.value(spec.target, "max_active_attempts")
        width = minimum(_attempt_width(contract), operator_cap)
        assert width is not None
        # WIDTH: every live pending marker occupies a slot; landed ones
        # clear; dead ones become per-benchmark tombstones and free theirs.
        from outerloop.study import STUDY_AGENT_PREFIX, is_study_record

        occupied: set[str] = set()
        live_pendings: list[tuple[str, float]] = []
        nonslot_busy = False
        for agent, pending in list_pendings(root, spec.target):
            marker_agent = "" if not pending.get("agent_id") else agent
            submitted_at = float(pending["submitted_at"])
            landed = _pending_landed(pending, records, spec.target, agent_fallback=agent)
            expired = now - submitted_at > PENDING_TTL_S
            if marker_agent.startswith(STUDY_AGENT_PREFIX) or str(
                pending.get("benchmark", "")
            ).startswith("study:"):
                continue  # studies stay out of climb slots, nonslot_busy, and weekly cap
            # A slotted marker lands only when ITS OWN record appears —
            # matching on target+time alone would let a sibling slot's
            # record clear a still-live marker (terra #173). A legacy
            # marker names no slot, so it keeps the lax match.
            if landed:
                clear_pending(root, spec.target, marker_agent)
            elif (alive := _holder_alive(compute, str(pending.get("job_id", "")))) is True or (
                not expired and alive is not False
            ):
                # climb queued or starting; its record isn't written yet. A
                # provably-alive job holds its SLOT regardless of the
                # marker's TTL — queue wait can exceed it — the TTL only
                # breaks ties when Slurm can't say.
                occupied.add(agent)
                live_pendings.append((str(pending.get("benchmark", "")), submitted_at))
                if not _SLOT_AGENT_RE.fullmatch(marker_agent):
                    # a live un-slotted marker is another lane's submit
                    # (steward/intake, or a pre-width deploy): serial
                    nonslot_busy = True
            else:
                # Died before writing a record: persist the crash memory as a
                # PER-BENCHMARK tombstone (a sibling launch must not erase
                # this — terra #172 r3), then free the slot.
                write_tombstone(root, spec.target, str(pending.get("benchmark", "")), submitted_at)
                clear_pending(root, spec.target, marker_agent)
        stranded_cutoff = now - STRANDED_RUNNING_S
        for r in records:
            if r.target != spec.target or r.state == ENDED or is_study_record(r):
                continue
            if r.state == RUNNING and max(r.updated, r.created) <= stranded_cutoff:
                continue  # stranded: pick ignores it, so must occupancy
            occupied.add(r.agent_id)
            if not _SLOT_AGENT_RE.fullmatch(r.agent_id):
                nonslot_busy = True
        if nonslot_busy:
            # steward and intake keep their pre-width one-run-per-target
            # exclusivity: width applies AMONG self-initiated slots, it
            # does not license launching beside another lane (terra #173)
            return None
        if len(occupied) >= width:
            return None
        if operator_cap is not None:
            total_active, _ = _active_global_attempts(root, spec.target, records, compute, now)
            if total_active >= operator_cap:
                return None
        slot_agent = _free_agent_slot(occupied, width, operator_slots)
        while slot_agent is not None and _claim_author_error(spec, slot_agent, author_errors):
            occupied.add(slot_agent)
            slot_agent = _free_agent_slot(occupied, width, operator_slots)
        if slot_agent is None:
            return None
        dead_attempts = read_tombstones(root, spec.target, contract, now)
        benchmark = pick_self_initiated(
            records, contract, spec.target, now, dead_attempts, live_pendings
        )
        if benchmark is None:
            return None
        if getattr(contract, "merge", "manual") == "auto" and not spec.panel:
            # auto merge mode means gate+PANEL clean self-merges; a
            # deployment with no panel configured must not launch attempts
            # that would publish panel-less self-merging PRs (terra #171)
            log.error(
                "attempt on %s not launched: contract sets merge:auto but "
                "no panel is configured (set OUTERLOOP_PANEL, or the "
                "contract back to merge:manual)",
                benchmark,
            )
            return None
        if lane_error := _gpu_lane_error(contract, benchmark, spec):
            log.error("attempt on %s not launched: %s", benchmark, lane_error)
            return None
        panel_error = _panel_preflight_error(spec, slot_agent)
        if panel_error:
            log.error(
                "climb on %s not launched: panel misconfigured — %s "
                "(fix it, or set OUTERLOOP_PANEL='' to disable the panel)",
                benchmark,
                panel_error,
            )
            return None
        if dry_run:
            return (benchmark, "dry-run")
        limits = _selected_author_limits(spec, slot_agent, contract.budgets) or limits
        job_minutes = _attempt_job_minutes(spec, limits)
        argv = [
            *_interpreter(spec.home),
            "-m",
            "outerloop.attempt",
            "--target",
            spec.target,
            "--benchmark",
            benchmark,
            "--run-root",
            str(spec.run_root),
            *_containment(spec.image),
            "--agent-id",
            slot_agent,
            *_climb_limit_argv(limits, job_minutes),
            *_climb_panel_argv(spec),
            *_climb_author_argv(spec, slot_agent, limits),
        ]
        if spec.pat_file:
            argv += ["--pat-file", spec.pat_file]
        # With overrides configured the launch args bind the effective author;
        # otherwise preserve the existing fleet-driven job command.
        job_id = submit(
            root,
            spec.target,
            compute,
            JobSpec(
                job_name=f"climb-{benchmark}-{slot_agent}"[:60],
                account=spec.account,
                qos=spec.qos,
                partition=spec.job_partition or spec.partition,
                time_minutes=job_minutes,
                command=_flight_command(
                    spec.home, f"climb-{benchmark}-{slot_agent}"[:60], now, argv
                ),
                cpus=4,
                mem="8G",
            ),
        )
        write_pending(root, spec.target, benchmark, job_id, now, agent=slot_agent)
        log.info("self-initiated climb on %s: job %s", benchmark, job_id)
        return (benchmark, job_id)
    except Exception as exc:  # one bad pass must not break the tick
        log.warning("self-initiated pass failed: %s", exc)
        return None


def service_steward(
    root: Path,
    github: Any,
    compute: Compute,
    spec: ServiceSpec,
    now: float,
    contract: Any,
    limits: EffectiveLimits,
    dry_run: bool = False,
    records: list[RunRecord] | None = None,
) -> tuple[str, str] | None:
    """The steward lane: claim at most ONE labeled work-order issue per tick
    and submit a stewardship job. Off until the operator provisions the
    steward's own key (role separation) and the contract declares a steward
    scope."""
    from outerloop.steward import pick_steward_issue

    target = spec.target
    if not target or not spec.steward_key_file:
        return None
    if attempt_width(root, target, _attempt_width(contract)) == 0:
        return None
    if getattr(contract, "steward", None) is None:
        return None
    try:
        from outerloop.steward import release_orphaned_claims

        # ONE active run per target covers stewardships too: an env rewrite
        # must not fly alongside a solver climb or another stewardship.
        if records is None:
            records = list_runs(root)
        live_pending_issues: set[int] = set()
        for _, pending in list_pendings(root, target):
            submitted_at = float(pending.get("submitted_at", 0.0))
            landed = _pending_landed(pending, records, target)
            expired = now - submitted_at > PENDING_TTL_S
            alive = _holder_alive(compute, str(pending.get("job_id", "")))
            if not landed and (alive is True or (not expired and alive is not False)):
                issue_no = int(pending.get("issue_number") or 0)
                if issue_no:
                    live_pending_issues.add(issue_no)
        # reconcile first: killed jobs never post their own release — and
        # BEFORE the outage pause below, because a claim orphaned by the
        # very session the outage killed must not stay held all cooldown
        # (reconciliation is model-free bookkeeping; only spawning pauses)
        release_orphaned_claims(
            github,
            target,
            records,
            now,
            bot_login=spec.bot_login,
            live_pending_issues=live_pending_issues,
        )
        paused = outage_active(root, now, role="steward")
        if paused:
            log.info("steward lane paused (api outage: %s)", paused)
            return None
        if any(r.target == target and r.state != ENDED for r in records):
            return None
        # The queue window (submit -> job writes its record) is bridged by
        # the SAME per-target pending markers the self-initiated lane uses
        # — ALL of them, slotted included: a width slot queued without a
        # record yet must block a stewardship the same way an active run
        # does. Liveness first, TTL only breaks unknown ties (queue wait
        # can outlive the TTL).
        for _, pending in list_pendings(root, target):
            submitted_at = float(pending.get("submitted_at", 0.0))
            landed = _pending_landed(pending, records, target)
            expired = now - submitted_at > PENDING_TTL_S
            alive = _holder_alive(compute, str(pending.get("job_id", "")))
            if not landed and (alive is True or (not expired and alive is not False)):
                return None
        task = pick_steward_issue(github, target, contract, spec.bot_login)
        if task is None:
            return None
        if _benchmark_gpus(contract, task.benchmark) > 0:
            # the stewardship validates its rewrite IN-JOB (SubprocessEvaluator
            # inside the CPU work job — no GPUs, no --nv), so a GPU benchmark
            # cannot be stewarded yet; refuse rather than launch a validation
            # that can only fail (terra #174 r2)
            log.error(
                "stewardship on %s not launched: GPU benchmarks validate in-job "
                "and the steward job has no GPU allocation",
                task.benchmark,
            )
            return None
        try:
            default_claude_model()  # the steward runs the claude backend
        except ClaudeModelUnset as exc:
            log.error("stewardship on %s not launched: %s", task.benchmark, exc)
            return None
        if dry_run:
            return (f"steward-issue-{task.number}", "dry-run")
        from outerloop.intake import CLAIM_MARKER, issue_hypothesis, lane_marker

        github.comment(
            target,
            task.number,
            f"{CLAIM_MARKER}\n{lane_marker('steward')}\nClaimed by the steward for benchmark "
            f"`{task.benchmark}`; a run is queued and a report will follow here.",
        )
        import base64 as _b64

        work_order_b64 = _b64.b64encode(issue_hypothesis(task).encode()).decode()
        argv = [
            *_interpreter(spec.home),
            "-m",
            "outerloop.steward",
            "--target",
            target,
            "--benchmark",
            task.benchmark,
            "--run-root",
            str(spec.run_root),
            *_containment(spec.image),
            "--issue",
            str(task.number),
            "--work-order-b64",
            work_order_b64,
            "--key-file",
            spec.steward_key_file,
            # the SAME clamped walltime the JobSpec requests, so the
            # self-deadline arms against the real clock
            *_climb_limit_argv(limits, min(limits.attempt_job_minutes, spec.max_job_minutes)),
        ]
        if spec.pat_file:
            argv += ["--pat-file", spec.pat_file]
        try:
            job_id = submit(
                root,
                target,
                compute,
                JobSpec(
                    job_name=f"steward-issue-{task.number}",
                    account=spec.account,
                    qos=spec.qos,
                    partition=spec.job_partition or spec.partition,
                    time_minutes=min(limits.attempt_job_minutes, spec.max_job_minutes),
                    command=_flight_command(spec.home, f"steward-issue-{task.number}", now, argv),
                    cpus=4,
                    mem="8G",
                ),
            )
        except Exception:
            # release the claim: a claim with no job behind it would orphan
            # the work order forever (pick skips claimed issues)
            from outerloop.steward import RELEASE_MARKER

            with contextlib.suppress(Exception):
                github.comment(
                    target,
                    task.number,
                    f"{RELEASE_MARKER}\nSubmission failed; claim released — "
                    f"a later tick will retry this work order.",
                )
            raise
        write_pending(
            root, target, f"steward:{task.benchmark}", job_id, now, issue_number=task.number
        )
        log.info("steward issue #%s claimed for job %s", task.number, job_id)
        return (f"steward-issue-{task.number}", job_id)
    except Exception as exc:  # the steward lane must not break the tick
        log.warning("steward pass failed: %s", exc)
        return None


def service_study(
    root: Path,
    github: Any,
    compute: Compute,
    spec: ServiceSpec,
    now: float,
    contract: Any,
    dry_run: bool = False,
    records: list[RunRecord] | None = None,
    author_errors: set[str] | None = None,
) -> tuple[str, str] | None:
    """The study lane: claim at most ONE labeled study work-order issue per tick
    and submit a study job when `contract.study` is configured, respecting
    `contract.study.budgets.max_active_studies`, study's `runs_per_week`, and
    global operator limits."""
    from outerloop.study import (
        STUDY_AGENT_PREFIX,
        is_study_record,
        pick_study_issue,
        release_orphaned_study_claims,
        study_runs_per_week,
    )

    author_errors = author_errors if author_errors is not None else set()
    target = spec.target
    if not target or getattr(contract, "study", None) is None:
        return None
    study_cfg = contract.study
    operator = read_limits(root)
    global_cap = operator.value(target, "max_active_attempts")
    if global_cap == 0:
        return None
    try:
        if records is None:
            records = list_runs(root)

        occupied_study: set[str] = set()
        active_studies = 0
        live_pending_issues: set[int] = set()
        week_ago = now - 7 * 24 * 3600
        queued_study_week = 0
        for agent, pending in list_pendings(root, target):
            marker_agent = str(pending.get("agent_id") or agent)
            is_study_pending = str(pending.get("benchmark", "")).startswith("study:") or (
                not pending.get("benchmark") and marker_agent.startswith(STUDY_AGENT_PREFIX)
            )
            submitted_at = float(pending.get("submitted_at", 0.0))
            landed = _pending_landed(pending, records, target, agent_fallback=agent)
            expired = now - submitted_at > PENDING_TTL_S
            alive = _holder_alive(compute, str(pending.get("job_id", "")))
            if landed:
                if is_study_pending:
                    clear_pending(root, target, marker_agent)
                continue
            if alive is True or (not expired and alive is not False):
                issue_no = int(pending.get("issue_number") or 0)
                if issue_no:
                    live_pending_issues.add(issue_no)
                if is_study_pending:
                    active_studies += 1
                    occupied_study.add(marker_agent)
                    if submitted_at >= week_ago:
                        queued_study_week += 1
            elif is_study_pending:
                clear_pending(root, target, marker_agent)

        release_orphaned_study_claims(
            github,
            target,
            records,
            now,
            contract,
            bot_login=spec.bot_login,
            live_pending_issues=live_pending_issues,
        )
        paused = outage_active(root, now, role="solver")
        if paused:
            log.info("study lane paused (api outage: %s)", paused)
            return None

        stranded_cutoff = now - STRANDED_RUNNING_S
        study_week_used = queued_study_week
        for r in records:
            if r.target != target:
                continue
            if is_study_record(r) and r.created >= week_ago:
                study_week_used += 1
            if r.state == ENDED:
                continue
            if r.state == RUNNING and max(r.updated, r.created) <= stranded_cutoff:
                continue
            if is_study_record(r) and _study_holds_slot(r, root=root, compute=compute, now=now):
                active_studies += 1
                occupied_study.add(r.agent_id)

        if study_week_used >= study_runs_per_week(contract):
            return None
        max_studies = int(study_cfg.budgets.max_active_studies)
        if active_studies >= max_studies:
            return None
        if global_cap is not None:
            total_active, _ = _active_global_attempts(root, target, records, compute, now)
            if total_active >= global_cap:
                return None

        if int(getattr(study_cfg.budgets, "nodes", 1) or 1) > 1 and (
            spec.image or getattr(contract, "environment", None) is not None or not spec.has_lanes
        ):
            where = "contained (a container image is set)" if spec.has_lanes else "on local compute"
            log.error(
                "study not launched: contract.study asks for %d nodes but this deployment "
                "runs %s; multi-node jobs need an uncontained Slurm deployment "
                "(OUTERLOOP_UNCONTAINED=1)",
                study_cfg.budgets.nodes,
                where,
            )
            return None

        if (
            study_cfg.budgets.gpus > 0
            and spec.has_lanes
            and not spec.gpu_partition
            and target not in spec.gpu_lanes
        ):
            log.error(
                "study not launched: contract.study asks for %d GPU(s) but no GPU lane "
                "is configured (set OUTERLOOP_GPU_PARTITION)",
                study_cfg.budgets.gpus,
            )
            return None

        slot = next(
            (
                f"{STUDY_AGENT_PREFIX}{i:02d}"
                for i in range(1, max_studies + 1)
                if f"{STUDY_AGENT_PREFIX}{i:02d}" not in occupied_study
            ),
            None,
        )
        while slot is not None and _claim_author_error(spec, slot, author_errors):
            occupied_study.add(slot)
            slot = next(
                (
                    f"{STUDY_AGENT_PREFIX}{i:02d}"
                    for i in range(1, max_studies + 1)
                    if f"{STUDY_AGENT_PREFIX}{i:02d}" not in occupied_study
                ),
                None,
            )
        if slot is None:
            return None

        task = pick_study_issue(github, target, contract, spec.bot_login)
        if task is None:
            return None

        if dry_run:
            return (f"study-issue-{task.number}", "dry-run")

        from outerloop.intake import CLAIM_MARKER, lane_marker

        github.comment(
            target,
            task.number,
            f"{CLAIM_MARKER}\n{lane_marker('study')}\nClaimed by the study lane "
            f"(`{slot}`, slug `{task.study_slug}`); a run is queued and a report will follow here.",
        )
        import base64 as _b64

        order_text = f"{task.title}\n\n{task.body}".strip()
        work_order_b64 = _b64.b64encode(order_text.encode()).decode()
        study_limits = _selected_author_limits(spec, slot, study_cfg.budgets) or effective_limits(
            study_cfg.budgets
        )
        job_minutes = min(study_limits.attempt_job_minutes, spec.max_job_minutes)
        argv = [
            *_interpreter(spec.home),
            "-m",
            "outerloop.study",
            "--target",
            target,
            "--run-root",
            str(spec.run_root),
            "--agent-id",
            slot,
            "--study-slug",
            task.study_slug,
            *_containment(spec.image),
            "--issue",
            str(task.number),
            "--work-order-b64",
            work_order_b64,
            "--account",
            spec.account,
            "--partition",
            spec.partition,
            "--gpu-partition",
            spec.gpu_partition,
            "--gpu-account",
            spec.gpu_account,
            *_climb_limit_argv(study_limits, job_minutes),
            *_climb_author_argv(spec, slot, study_limits),
        ]
        if spec.pat_file:
            argv += ["--pat-file", spec.pat_file]
        try:
            job_id = submit(
                root,
                target,
                compute,
                JobSpec(
                    job_name=f"study-issue-{task.number}",
                    account=spec.account,
                    qos=spec.qos,
                    partition=spec.job_partition or spec.partition,
                    time_minutes=job_minutes,
                    command=_flight_command(spec.home, f"study-issue-{task.number}", now, argv),
                    cpus=4,
                    mem="8G",
                ),
            )
        except Exception:
            from outerloop.intake import RELEASE_MARKER

            with contextlib.suppress(Exception):
                github.comment(
                    target,
                    task.number,
                    f"{RELEASE_MARKER}\nSubmission failed; claim released — "
                    "a later tick will retry this study work order.",
                )
            raise
        write_pending(
            root,
            target,
            f"study:{task.study_slug}",
            job_id,
            now,
            agent=slot,
            issue_number=task.number,
        )
        log.info("study issue #%s claimed for job %s (%s)", task.number, job_id, slot)
        return (f"study-issue-{task.number}", job_id)
    except Exception as exc:
        log.warning("study pass failed: %s", exc)
        return None


def service_intake(
    root: Path,
    github: Any,
    compute: Compute,
    spec: ServiceSpec,
    now: float,
    contract: Any = None,
    limits: EffectiveLimits | None = None,
    dry_run: bool = False,
    records: list[RunRecord] | None = None,
    author_errors: set[str] | None = None,
) -> tuple[str, str] | None:
    """The requested lane: claim at most ONE qualifying issue per tick and
    submit a climb job for it. The claim comment (posted by the climb job
    before its session) marks an issue taken; one-per-tick keeps a burst of
    issues from bursting the budget. The contract arrives from the tick's
    single per-target fetch; None (fetch failed) sits the lane out."""
    from outerloop.contract import load_contract
    from outerloop.intake import issue_hypothesis, pick_issue

    target = spec.target
    if not target:
        return None
    paused = outage_active(root, now, role="solver")
    if paused:
        log.info("intake lane paused (api outage: %s)", paused)
        return None
    try:
        if contract is None:
            contract_raw = _contract_text(github, target, github.default_branch(target))
            if contract_raw is None:
                return None
            contract = load_contract(contract_raw, target)
        operator_width = read_limits(root).value(target, "max_active_attempts")
        if operator_width is not None:
            if records is None:
                records = list_runs(root)
            total_active, non_study_active = _active_global_attempts(
                root, target, records, compute, now
            )
            if total_active >= operator_width or non_study_active >= _attempt_width(contract):
                return None
        limits = limits if limits is not None else effective_limits(contract.budgets)
        task = pick_issue(github, target, contract, spec.bot_login)
        if task is None:
            return None
        if getattr(contract, "merge", "manual") == "auto" and not spec.panel:
            # auto merge mode means gate+PANEL clean self-merges; a
            # deployment with no panel configured must not launch attempts
            # that would publish panel-less self-merging PRs (terra #171)
            log.error(
                "attempt on %s not launched: contract sets merge:auto but "
                "no panel is configured (set OUTERLOOP_PANEL, or the "
                "contract back to merge:manual)",
                task.benchmark,
            )
            return None
        if lane_error := _gpu_lane_error(contract, task.benchmark, spec):
            log.error("attempt on %s not launched: %s", task.benchmark, lane_error)
            return None
        if _claim_author_error(spec, "agent-01", author_errors):
            return None
        panel_error = _panel_preflight_error(spec)
        if panel_error:
            log.error(
                "issue #%d not claimed: panel misconfigured — %s "
                "(fix it, or set OUTERLOOP_PANEL='' to disable the panel)",
                task.number,
                panel_error,
            )
            return None
        if dry_run:
            return (f"issue-{task.number}", "dry-run")
        limits = _selected_author_limits(spec, budgets=contract.budgets) or limits
        job_minutes = _attempt_job_minutes(spec, limits)
        author_argv = _climb_author_argv(spec, limits=limits)
        # claim BEFORE submit: Slurm queueing can take minutes, and the next
        # tick must not re-claim the same issue in that window
        from outerloop.intake import CLAIM_MARKER, MAX_INTAKE_ATTEMPTS, RELEASE_MARKER

        github.comment(
            target,
            task.number,
            f"{CLAIM_MARKER}\nClaimed for benchmark `{task.benchmark}`; a run "
            "is queued and a report will follow here.",
        )
        import base64 as _b64

        hypothesis_b64 = _b64.b64encode(issue_hypothesis(task).encode()).decode()
        argv = [
            *_interpreter(spec.home),
            "-m",
            "outerloop.attempt",
            "--target",
            target,
            "--benchmark",
            task.benchmark,
            "--run-root",
            str(spec.run_root),
            *_containment(spec.image),
            "--issue",
            str(task.number),
            "--hypothesis-b64",
            hypothesis_b64,
            *_climb_limit_argv(limits, job_minutes),
            *_climb_panel_argv(spec),
            *author_argv,
        ]
        if spec.pat_file:
            argv += ["--pat-file", spec.pat_file]
        # The selected author was bound before claiming the issue.
        try:
            job_id = submit(
                root,
                target,
                compute,
                JobSpec(
                    job_name=f"climb-issue-{task.number}",
                    account=spec.account,
                    qos=spec.qos,
                    partition=spec.job_partition or spec.partition,
                    time_minutes=job_minutes,
                    command=_flight_command(spec.home, f"climb-issue-{task.number}", now, argv),
                    cpus=4,
                    mem="8G",
                ),
            )
        except Exception:
            # the claim is already posted and pick_issue skips claimed
            # issues, so a failed submit must release it (same pattern as
            # the steward lane) or the issue is stranded forever
            with contextlib.suppress(Exception):
                github.comment(
                    target,
                    task.number,
                    f"{RELEASE_MARKER}\nSubmission failed; claim released — "
                    f"a later tick will retry this issue (intake gives up "
                    f"after {MAX_INTAKE_ATTEMPTS} claim attempts and leaves "
                    f"it for a human).",
                )
            raise
        write_pending(root, target, task.benchmark, job_id, now, agent=f"intake-{task.number}")
        log.info("issue #%s claimed for climb job %s", task.number, job_id)
        return (f"issue-{task.number}", job_id)
    except Exception as exc:  # intake must not break the tick
        log.warning("intake pass failed: %s", exc)
        return None


@dataclass
class LoggingDispatcher:
    """Never dispatched in production: main() runs the sweep dry unless
    dispatched wake is armed, so no lease is taken and no attempt is
    counted. This exists for the seam."""

    def dispatch(self, record: RunRecord, reason: str) -> str:
        log.info("WOULD WAKE %s (%s) — session dispatch lands in phase 5", record.run_id, reason)
        return ""


@dataclass
class JobWakeDispatcher:
    """Delivers a wake by submitting a Slurm job that runs the wake CLI
    (`climb --resume <run_id>`), depending on the run's eval jobs (the record's
    `afterany`) so it fires when they finish — or immediately if they already
    have. CPU-only and short: a wake reads cached results and opens a PR, it
    never holds a GPU. Returns the wake job id (async: it owns the lease until
    it completes)."""

    compute: Compute
    spec: ServiceSpec
    now: float
    wake_minutes: int = 20

    def dispatch(self, record: RunRecord, reason: str) -> str:
        from outerloop.rebind import requested
        from outerloop.study import is_study_record

        is_study = is_study_record(record)
        rebinding = requested(self.spec.run_root, record.run_id)
        argv = [
            *_interpreter(self.spec.home),
            "-m",
            "outerloop.attempt",
            "--resume",
            record.run_id,
            "--run-root",
            str(self.spec.run_root),
            *_containment(self.spec.image),
            "--account",
            self.spec.account,
            "--partition",
            self.spec.partition,
            "--gpu-partition",
            self.spec.gpu_partition,
            "--gpu-account",
            self.spec.gpu_account,
            # the wake runs the SAME verification panel as the fresh climb, so a
            # dispatched improvement is verified before it is published.
            *([] if is_study else _climb_panel_argv(self.spec)),
            # session budget for the depth-axis REVISION (a blocking panel
            # finding wakes the author to revise).
            *(
                ["--max-turns", str(self.spec.max_turns)]
                if bound_limits(record.author_limits) is None
                else []
            ),
        ]
        panel_skip = (
            _panel_preflight_error(self.spec, record=record)
            if not is_study and self.spec.panel.strip() and not rebinding
            else ""
        )
        if panel_skip:
            argv += ["--panel-skip", panel_skip]
        # An AUTHOR-SLEEP wake resumes a FULL author session (not the short
        # read-decide a candidate wake runs), so the Slurm job must fit that
        # session or walltime kills the resumed session mid-run and the run just
        # waits for another wake. Size the job to the session
        # budget + overhead and pass --session-minutes so the in-job
        # self-deadline fires BEFORE Slurm's walltime. A candidate wake keeps
        # the short budget (read results + panel).
        from outerloop.limits import ATTEMPT_OVERHEAD_MINUTES
        from outerloop.roles import author_spec

        limits = bound_limits(record.author_limits)
        if rebinding:
            # The wake reports invalid selections and keeps their requests.
            with contextlib.suppress(ValueError):
                limits = _selected_author_limits(self.spec, record.agent_id) or effective_limits()
        if limits is not None:
            if record.pr_url or record.stage.get("phase") == "author-sleep":
                job_minutes = _attempt_job_minutes(self.spec, limits)
            else:
                from outerloop.panel import panel_read_minutes

                allowance = panel_read_minutes(self.spec.panel)
                job_minutes = min(
                    self.wake_minutes + allowance + limits.session_minutes,
                    self.spec.max_job_minutes,
                )
            argv += _climb_limit_argv(limits, job_minutes)
        elif record.pr_url:
            job_minutes = min(self.spec.time_minutes, self.spec.max_job_minutes)
            session_minutes = max(1, job_minutes - ATTEMPT_OVERHEAD_MINUTES)
            argv += ["--session-minutes", str(session_minutes)]
        elif record.stage.get("phase") == "author-sleep":
            session_minutes = author_spec().budget.walltime_s // 60
            argv += ["--session-minutes", str(session_minutes)]
            job_minutes = min(session_minutes + ATTEMPT_OVERHEAD_MINUTES, self.spec.max_job_minutes)
        else:
            job_minutes = self.wake_minutes + _wake_panel_minutes(self.spec)
        if self.spec.pat_file:
            argv += ["--pat-file", self.spec.pat_file]
        # config-driven author: `climb --resume` resolves the author key from the
        # PARKED RUN's backend (persisted on its record) inside climb.main — the
        # tick does not thread the key, so a fleet flip picks the right one.
        name = run_job_name(record.run_id, prefix="wake-")
        afterany = str(record.stage.get("afterany", ""))
        return submit(
            self.spec.run_root,
            record.target,
            self.compute,
            JobSpec(
                job_name=name,
                account=self.spec.account,
                qos=self.spec.qos,
                partition=self.spec.job_partition or self.spec.partition,
                time_minutes=job_minutes,
                command=_flight_command(self.spec.home, name, self.now, argv),
                dependency=afterany,
                cpus=2,
                mem="4G",
            ),
        )


def _wake_panel_minutes(spec: ServiceSpec) -> int:
    """Extra wake walltime for the verification panel it now runs — the base
    `wake_minutes` covers only reading results + opening the PR. Budgeted for
    the worst case a single wake reaches: one read per lens PLUS one revision
    author session (the depth-axis wake-to-revise). The revision's re-measure
    only DISPATCHES (then the job ends, parked), so it needs no extra time.
    Grounded in the same judge/author budgets the climb job uses."""
    from outerloop.panel import panel_read_minutes
    from outerloop.roles import author_spec

    read_minutes = panel_read_minutes(spec.panel)
    if not read_minutes:
        return 0
    return read_minutes + author_spec().budget.walltime_s // 60


def _wake_dispatcher_from_env(
    compute: Compute, service_spec: ServiceSpec | None, now: float, root: Path
) -> tuple[WakeDispatcher, bool]:
    """The wake delivery for this tick. Returns `(dispatcher, live)`:

    * armed (the default; the operator disarms with OUTERLOOP_DISPATCH_WAKE=0
      or a `<root>/DISARM_WAKE` sentinel) AND the chain env carries what a wake
      job needs -> the real `JobWakeDispatcher` and a LIVE sweep;
    * otherwise -> the `LoggingDispatcher` and a DRY sweep.

    A half-configured environment fails safe to dry rather than to a wake job
    that cannot run; the sentinel mirrors PAUSE (touch/rm, no chain restart)."""
    if not dispatch_wake_armed(root):
        log.info(
            "dispatched wakes are OFF (OUTERLOOP_DISPATCH_WAKE or <root>/DISARM_WAKE): "
            "the waiting-run sweep is dry, parked runs wait"
        )
        return LoggingDispatcher(), False
    if service_spec is None:
        log.warning("the chain env is incomplete; the waiting-run sweep stays dry")
        return LoggingDispatcher(), False
    log.info("dispatched wakes ON: the waiting-run sweep delivers real wakes this tick")
    return JobWakeDispatcher(compute, service_spec, now), True


def _max_job_minutes_from_env() -> int:
    """OUTERLOOP_MAX_JOB_MINUTES, clamped into what the code can honor:
    at least the climb-job floor (an operator on a short-MaxTime partition
    must be able to LOWER the cap below the partition's 6h default, or every submit is
    rejected), at most the ceiling the stranded window allows. A clamped
    value logs — a silently-changed cap would read as the partition
    rejecting jobs for no reason."""
    from outerloop.limits import ATTEMPT_JOB_MINUTES_FLOOR

    raw = os.environ.get("OUTERLOOP_MAX_JOB_MINUTES", "").strip()
    if not raw:
        return MAX_ATTEMPT_JOB_MINUTES
    try:
        value = int(raw)
    except ValueError:
        log.warning("OUTERLOOP_MAX_JOB_MINUTES=%r is not an integer; using default", raw)
        return MAX_ATTEMPT_JOB_MINUTES
    clamped = max(ATTEMPT_JOB_MINUTES_FLOOR, min(value, MAX_JOB_MINUTES_CEILING))
    if clamped != value:
        log.warning("OUTERLOOP_MAX_JOB_MINUTES=%d clamped to %d", value, clamped)
    return clamped


def _cadence_s() -> float:
    """The chain's tick cadence in seconds (OUTERLOOP_CADENCE_MIN, the same
    knob tick_chain.sbatch uses), defaulting to 30 min when unset/invalid."""
    raw = os.environ.get("OUTERLOOP_CADENCE_MIN", "").strip()
    try:
        cadence_s = float(raw) * 60 if raw else 30 * 60
    except ValueError:
        cadence_s = 30 * 60
    return cadence_s if (math.isfinite(cadence_s) and cadence_s > 0) else 30 * 60


def _coalesce_ceiling_s() -> float:
    """The largest SAFE coalesce window, bounding both the default and an
    explicit OUTERLOOP_MIN_TICK_MINUTES: half the cadence (so an on-cadence
    tick is never coalesced even when the previous one ran a little late), and
    never above the absolute MAX_MIN_TICK_S. A window at/above the cadence would
    swallow every normal tick and stall the loop — this is what forbids it."""
    return min(float(MAX_MIN_TICK_S), _cadence_s() / 2)


def _default_min_tick_s() -> float:
    """The coalesce window when none is set: the safe ceiling, further capped at
    the 10-min DEFAULT_MIN_TICK_S — small enough to only catch pile-ups, and
    cadence-aware so a short cadence scales it down instead of swallowing every
    tick."""
    return min(DEFAULT_MIN_TICK_S, _coalesce_ceiling_s())


def _min_tick_s_from_env() -> float:
    """OUTERLOOP_MIN_TICK_MINUTES -> the coalesce window in seconds. Unset
    derives a cadence-aware default; non-numeric/non-finite also fall back to it;
    negative clamps to 0 (coalesce disabled); a value at/above the safe ceiling
    (half the cadence, capped at MAX_MIN_TICK_S) clamps down so it cannot stall
    the loop."""
    raw = os.environ.get("OUTERLOOP_MIN_TICK_MINUTES", "").strip()
    if not raw:
        return _default_min_tick_s()
    try:
        minutes = float(raw)
    except ValueError:
        log.warning("OUTERLOOP_MIN_TICK_MINUTES=%r is not a number; using default", raw)
        return _default_min_tick_s()
    # reject inf/nan: an infinite window would coalesce every future tick and
    # freeze the loop (a finite elapsed time is always < inf)
    if not math.isfinite(minutes):
        log.warning("OUTERLOOP_MIN_TICK_MINUTES=%r is not finite; using default", raw)
        return _default_min_tick_s()
    seconds = max(0.0, minutes * 60)
    ceiling = _coalesce_ceiling_s()
    if seconds > ceiling:
        log.warning(
            "OUTERLOOP_MIN_TICK_MINUTES=%s exceeds the safe ceiling "
            "(%.0f min, ~half the cadence); clamping so normal ticks are not coalesced",
            raw,
            ceiling / 60,
        )
        return ceiling
    return seconds


def _default_image(environ: Mapping[str, str] | None = None) -> str:
    """The default agent image path, in the format of the deployment's runtime;
    `environ` stands in for the process environment."""
    return str(image_dir() / image_name(runtime_from_env(environ)))


def startup_image() -> str:
    """The image sessions run with: OUTERLOOP_IMAGE, else the default. Startup
    validation uses the same value, so it can never refuse what the tick would run."""
    return os.environ.get("OUTERLOOP_IMAGE", _default_image())


def _service_spec_from_env(
    root: Path, *, gpu_lanes: dict[str, GpuLane] | None = None
) -> tuple[Forge | None, ServiceSpec | None]:
    """The deployment's forge + ServiceSpec from the chain environment, or
    Nones when the environment is incomplete (the tick then runs without
    parked servicing, and logs what is absent).

    A home, a target and an image are required on every backend. The
    credential and bot-login gate is GitHub's: a local deployment reads its
    bare repository under the state root, and its kernel identity comes from
    the factory (`outerloop`, unless OUTERLOOP_BOT_LOGIN says otherwise)."""
    lanes = gpu_lanes_from_env() if gpu_lanes is None else gpu_lanes
    pat_file = os.environ.get("OUTERLOOP_PAT_FILE", "")
    app_file = os.environ.get("OUTERLOOP_GITHUB_APP_FILE", "")
    account = os.environ.get("OUTERLOOP_ACCOUNT", "")
    partition = os.environ.get("OUTERLOOP_PARTITION", "")
    qos = os.environ.get("OUTERLOOP_QOS", "")
    image = startup_image()
    home = os.environ.get("OUTERLOOP_HOME", "")
    # Account and partition are optional on Slurm: empty ones leave the billing
    # association and the partition to Slurm's defaults, as `start` already
    # does for the resident. Local compute has no placement at all.
    target = os.environ.get("OUTERLOOP_TARGET", "")
    # no default identity (#298): every own-comment and own-PR filter keys on
    # this login, and a wrong one is worse than none. GitHub requires it; the
    # local forge supplies its own when the variable is unset.
    bot_login = os.environ.get("OUTERLOOP_BOT_LOGIN", "").strip()
    local = forge_name() == LOCAL
    image_ok = Path(image).is_file()
    panel = os.environ.get("OUTERLOOP_PANEL", "verify,review")
    uncontained = uncontained_opt_in()
    if uncontained or (not image_ok and local_mode()):
        # No container: sessions run as the operator's account with a scrubbed
        # environment and a per-run home, and evaluations run bare. The
        # local loop falls back to this when it has no image; any other
        # deployment needs OUTERLOOP_UNCONTAINED=1, so a missing image on a
        # cluster never silently drops containment. The panel is off unless
        # the operator opts in, because an uncontained judge holds a shell
        # next to its own key file. Said once per process. Contained runs need
        # a container runtime and the image (docs/install.md).
        global _UNCONTAINED_WARNED
        if not _UNCONTAINED_WARNED:
            _UNCONTAINED_WARNED = True
            log.warning(
                "%s; sessions and evaluations %s; the panel is %s; "
                "a codex or hermes author needs the image "
                "(docs/install.md, running without a container)",
                "OUTERLOOP_UNCONTAINED=1: no container"
                if uncontained
                else f"local mode: no container image at {image}",
                "use macOS Seatbelt (workspace, scratch and runtime reads; HTTPS/DNS egress)"
                if seatbelt_available()
                else "run as this account and can read its files",
                "on by OUTERLOOP_PANEL_UNCONTAINED=1"
                if os.environ.get("OUTERLOOP_PANEL_UNCONTAINED") == "1"
                else "off (OUTERLOOP_PANEL_UNCONTAINED=1 turns it on)",
            )
        if os.environ.get("OUTERLOOP_PANEL_UNCONTAINED") != "1":
            panel = ""
        # the jobs must not inherit a path to an image that is not there
        os.environ.pop("OUTERLOOP_IMAGE", None)
        image, image_ok = "", True
    else:
        # a runtime whose jails may run without a wall Apptainer's keep, by the
        # operator's opt-in, says so once, as running uncontained does
        global _GAP_WARNED
        gap = runtime_from_env().accepted_gap()
        if gap and not _GAP_WARNED:
            _GAP_WARNED = True
            log.warning("%s (docs/install.md, running on enroot)", gap)
    credential_ok = local or bool((pat_file or app_file) and bot_login)
    if credential_ok and home and target and image_ok:
        try:
            github = forge_from_env(pat_file, app_file, root=root)
            service_spec = ServiceSpec(
                account=account,
                qos=qos,
                partition=partition,
                run_root=root,
                image=image,
                home=Path(home),
                bot_login=bot_login or forge_identity(github),
                pat_file=pat_file,
                github_app_file=app_file,
                target=target,
                steward_key_file=os.environ.get("OUTERLOOP_STEWARD_KEY_FILE", ""),
                panel=panel,
                panel_key_file=os.environ.get("OUTERLOOP_PANEL_KEY_FILE", ""),
                job_partition=os.environ.get("OUTERLOOP_JOB_PARTITION", ""),
                gpu_partition=os.environ.get("OUTERLOOP_GPU_PARTITION", ""),
                gpu_account=os.environ.get("OUTERLOOP_GPU_ACCOUNT", ""),
                gpu_lanes=lanes,
                max_job_minutes=_max_job_minutes_from_env(),
                has_lanes=compute_from_env().has_lanes,
            )
            return github, service_spec
        except Exception as exc:
            log.warning("parked servicing disabled: %s", exc)
            return None, None
    required = [
        ("OUTERLOOP_HOME", home),
        ("OUTERLOOP_TARGET", target),
    ]
    if not local:
        required[0:0] = [("OUTERLOOP_PAT_FILE or _GITHUB_APP_FILE", pat_file or app_file)]
        required.append(("OUTERLOOP_BOT_LOGIN", bot_login))
    absent = [name for name, value in required if not value]
    if not image_ok:
        absent.append(f"image:{image} (or OUTERLOOP_UNCONTAINED=1)")
    log.info("parked servicing disabled (missing: %s)", ", ".join(absent))
    return None, None


def _loop_cadence_s(cadence_min: float) -> float:
    """The --loop sleep, clamped to [60s, 24h]: argparse accepts inf (which
    would OverflowError out of time.sleep) and sub-minute values would spin.
    A non-positive argument defers to OUTERLOOP_CADENCE_MIN."""
    return min(24 * 3600.0, max(60.0, cadence_min * 60 if cadence_min > 0 else _cadence_s()))


def main() -> int:
    import argparse
    import signal
    import socket
    import time

    parser = argparse.ArgumentParser(
        prog="outerloop tick",
        description="One tick of the loop: service the open runs, launch new work, wake "
        "parked runs. The chain runs this every cadence; --loop does the same in the "
        "foreground.",
    )
    parser.add_argument("--root", required=True, type=Path, help="state root on the shared FS")
    parser.add_argument(
        "--grace-s",
        type=float,
        default=DEFAULT_GRACE_S,
        help="seconds a finished experiment's delivery job gets before the sweep steps in",
    )
    parser.add_argument(
        "--lease-ttl-s",
        type=float,
        default=DEFAULT_LEASE_TTL_S,
        help="seconds after which a held run lease counts as stale",
    )
    parser.add_argument(
        "--min-free-gb",
        type=float,
        default=DEFAULT_MIN_FREE_BYTES / 1024**3,
        help="skip launching new work when the state filesystem has less than this many GB free",
    )
    parser.add_argument(
        "--loop",
        action="store_true",
        help="run a tick every cadence in the foreground (local or login tick host)",
    )
    parser.add_argument(
        "--cadence-min",
        type=float,
        default=0.0,
        help="minutes between --loop ticks; unset defers to "
        "OUTERLOOP_CADENCE_MIN via the chain's own parser (default 30)",
    )
    args = parser.parse_args()
    try:
        gpu_lanes = gpu_lanes_from_env()
    except ValueError as exc:
        parser.error(str(exc))
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")

    args.root.mkdir(parents=True, exist_ok=True)
    # The tick's --root is the authority; children (and this process's own
    # LocalCompute) read OUTERLOOP_ROOT, so a bare `tick --loop --root X`
    # must not split-brain them: local job states would land nowhere and
    # every finished job would read GONE until the park deadline.
    # RESOLVED: local jobs cd into flight checkouts, so a relative root
    # would scatter their state dirs across working directories
    if os.environ.get("OUTERLOOP_ROOT", "") != str(args.root.resolve()):
        os.environ["OUTERLOOP_ROOT"] = str(args.root.resolve())
    # In-review servicing is LIVE when credentials + image are available in the
    # chain environment. The waiting-run sweep delivers real wakes whenever the
    # env is complete, unless the operator disarmed it (OUTERLOOP_DISPATCH_WAKE=0
    # or a <root>/DISARM_WAKE sentinel); then it stays dry with the LoggingDispatcher.
    # ONE compute for the process: LocalCompute remembers its jobs' states
    # in memory, so a --loop deployment must not discard them between ticks.
    compute = compute_from_env()

    def run_once() -> None:
        github, service_spec = _service_spec_from_env(args.root, gpu_lanes=gpu_lanes)
        now = time.time()
        dispatcher, wake_live = _wake_dispatcher_from_env(compute, service_spec, now, args.root)
        # parks arm their own wake from this recipe; without it the sweep delivers.
        # Local compute never arms: jobs are synchronous, so an afterany wake's
        # dependencies are terminal before submit returns — the next loop
        # iteration's sweep delivers every wake instead (wake latency = cadence).
        if wake_live and service_spec is not None and not isinstance(compute, LocalCompute):
            write_wake_spec(args.root, service_spec)
        else:
            remove_wake_spec(args.root)

        report = tick(
            args.root,
            compute,
            dispatcher,
            now=now,
            grace_s=args.grace_s,
            lease_ttl_s=args.lease_ttl_s,
            dry_run=not wake_live,
            github=github,
            service_spec=service_spec,
            service_dry_run=False,
            min_free_bytes=int(args.min_free_gb * 1024**3),
            min_tick_s=_min_tick_s_from_env(),
        )
        # Stamp the coalesce marker at REAL completion time (a fresh time.time(),
        # not the start-of-tick `now`), so a long tick does not leave a stale marker.
        mark_tick_complete(args.root, report, time.time())
        log.info(
            "tick done: paused=%s coalesced=%s swept=%d woken=%d deferred=%d reaped=%d stuck=%d "
            "impl_ended=%s review_ended=%s intake=%s self_initiated=%s steward=%s study=%s "
            "disk=%s launch_blocked=%s shed=%d",
            report.paused,
            report.coalesced,
            report.swept,
            len(report.woken),
            len(report.deferred),
            len(report.reaped_leases),
            len(report.stuck),
            report.running_ended or "-",
            report.review_ended,
            report.intake,
            report.self_initiated,
            report.steward,
            report.study,
            report.disk or "ok",
            report.launch_blocked,
            len(report.shed),
        )

    cadence_s = _loop_cadence_s(args.cadence_min)
    lease = None
    holder = f"{socket.gethostname()}:{os.getpid()}"
    previous_term = None

    def stop(signum: int, frame: Any) -> None:
        raise SystemExit(128 + signum)

    try:
        # every foreground loop holds the root's tick lease; a resident tick
        # runs once under the scheduler's singleton and takes none
        if args.loop:
            # the handler goes in first: a SIGTERM between taking the lease
            # and installing it would leave the lease to its TTL
            previous_term = signal.signal(signal.SIGTERM, stop)
            try:
                lease = acquire_tick_lease(args.root, holder, time.time(), 3 * cadence_s)
            except RuntimeError as exc:
                log.error("%s", exc)
                return 2
            if not local_mode():
                # a login loop against Slurm: a resident chain queued between
                # start's check and this lease owns the root (its own start
                # re-checks the lease after submitting, so one side always yields)
                from outerloop.cli import _resident_jobs

                resident = _resident_jobs()
                if resident is None or resident:
                    log.error(
                        "a resident tick is %s; this loop stops",
                        f"queued or running (job {resident[0]})"
                        if resident
                        else "unknown (squeue failed)",
                    )
                    return 2
        if not args.loop:
            run_once()
            return 0
        while True:
            started = time.time()
            if lease is not None:
                acquire_tick_lease(args.root, holder, started, 3 * cadence_s, lease)
            try:
                run_once()
            except Exception:
                log.exception("tick failed; the loop continues")
            if lease is not None:
                acquire_tick_lease(args.root, holder, time.time(), 3 * cadence_s, lease)
            time.sleep(max(0.0, cadence_s - (time.time() - started)))
    finally:
        if lease is not None:
            release_tick_lease(lease, holder)
        if previous_term is not None:
            signal.signal(signal.SIGTERM, previous_term)


if __name__ == "__main__":
    raise SystemExit(main())
