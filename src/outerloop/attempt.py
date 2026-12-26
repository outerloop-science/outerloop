"""One live climb, end to end: clone → attempt_once → commit/push/PR → report.

This is the glue `orchestrator.attempt_once` deliberately does not own: the git
side (bot-auth clone, veto-checked commit, push, PR) and the run's durable
record. One invocation = one run = at most one PR.

Credential separation holds throughout: the bot PAT is read orchestrator-side
and used only by Workspace network calls and the PR client, after the session
has ended; the session sees only its own capped API key inside its container.
"""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import logging
import math
import os
import re
import shutil
import tempfile
import time
import traceback
from collections.abc import Callable, Iterable, Mapping
from dataclasses import asdict, dataclass
from dataclasses import replace as dc_replace
from functools import partial
from pathlib import Path
from typing import Any, cast
from urllib.parse import quote

from outerloop.appauth import add_credential_args
from outerloop.brief import BudgetState, distill_lessons
from outerloop.compute import LocalCompute
from outerloop.containment import seatbelt_available
from outerloop.contract import (
    Benchmark,
    BenchmarkNotFoundError,
    Contract,
    load_contract,
)
from outerloop.dispatch import (
    Snapshot,
    afterany_ids,
    drop_snapshot,
    image_file_arg,
    should_dispatch,
    snapshot_tree,
)
from outerloop.endpoints import (
    EndpointUnavailable,
    author_model_setting,
    model_key,
    resolve_endpoint,
    split_endpoint,
)
from outerloop.evalcache import seed_dir
from outerloop.forge import Forge, forge_from_env, forge_identity
from outerloop.github import (
    GitError,
    TokenProvider,
    Workspace,
    context_feeds_at,
    contract_at,
    ensure_regular_git_dir,
    forget_filter_overrides,
    git_identity,
    guidance_at,
    handoff_git_dir,
)
from outerloop.harness import (
    ClaudeModelUnset,
    Harness,
    ResumeContextBlocked,
    author_effort,
    default_binary,
    default_claude_model,
    redact,
)
from outerloop.hypothesis import report_hypothesis
from outerloop.inbox import Message, append, panel_payload, sibling_note, thread_for
from outerloop.job_names import run_job_name
from outerloop.launchlog import append_ended, append_submitted, experiments_rows
from outerloop.ledger_branch import RESEARCH_LOG_BRANCH as RESEARCH_LOG_BRANCH
from outerloop.ledger_branch import LedgerWriteError, progress_link
from outerloop.ledger_events import (
    display_leader,
    measurement_pending,
    observe_target,
    queue_pending,
    ruler_identity,
)
from outerloop.limits import bound_limits, capped_limits, clamp_bound_limits, effective_limits
from outerloop.markers import has_marker, marker
from outerloop.measure import (
    DispatchedMeasurer,
    DispatchSettings,
    TargetImageError,
    measured_image,
    verify_target_image,
)
from outerloop.number_check import measured_values as measured_from_events
from outerloop.orchestrator import (
    MAX_REPORT_BODY,
    AttemptResult,
    EvalError,
    Measurer,
    RunConfig,
    RunParked,
    SubmitPreflight,
    attempt_once,
    benchmark_floor,
    clears_min_delta,
    experiments_section,
    out_of_scope,
    pr_body,
    resume_attempt,
    steward_out_of_scope,
)
from outerloop.panel import PanelLens, PanelVerdict, run_panel
from outerloop.paths import CONFIG_DIR
from outerloop.progress import fmt_metric
from outerloop.review import PullRequest
from outerloop.role_runner import build_harness, role_key
from outerloop.roles import author_spec
from outerloop.rolespec import RoleSpec
from outerloop.runstate import (
    ABORTED,
    BUDGET_EXHAUSTED,
    ENDED,
    LEDGER_RETRY,
    NEGATIVE_RESULT,
    PARKED,
    RUNNING,
    STUCK,
    RunRecord,
    list_runs,
    load_record,
    save_record,
    stamp_outage,
)
from outerloop.runstate import (
    run_dir as run_dir_of,
)
from outerloop.session_evidence import restore_session
from outerloop.syscall import (
    MAX_ARTIFACT_BYTES,
    MAX_REPLY_CHARS,
    SyscallRequest,
    channel_dir,
    launch_task_ids,
    shipped_channel,
    tool_digest,
    tool_update_note,
)
from outerloop.syscall import ensure_excluded as syscall_excluded
from outerloop.syscall import install_tool as syscall_install_tool
from outerloop.syscall import refresh_tool as syscall_refresh_tool
from outerloop.syscall import write_siblings as syscall_write_siblings
from outerloop.trajectory import attest, file_refs
from outerloop.trajectory import read as read_trajectory
from outerloop.trajectory import record as record_event
from outerloop.trajectory import summarize as summarize_trajectory
from outerloop.verifier import MAX_CLAIM_CHARS

REPLY_MARKER = marker("followup")


def tool_call_counts(run_dir: Path) -> dict[str, int]:
    """The run's recorded tool calls by tool; an unreadable chain reads as none."""
    try:
        return summarize_trajectory(read_trajectory(run_dir))["tool_calls_by_tool"]
    except OSError:
        return {}


def measure_values(run_dir: Path) -> list[tuple[float, ...]]:
    """The run's recorded measure values; an unreadable chain reads as none."""
    try:
        return measured_from_events(read_trajectory(run_dir))
    except OSError:
        return []


def _pr_number(pr_url: str) -> int:
    tail = pr_url.rstrip("/").rsplit("/", 1)[-1]
    if not tail.isdigit():
        raise ValueError(f"cannot parse PR number from {pr_url!r}")
    return int(tail)


log = logging.getLogger(__name__)


def _ruler_provenance(ws: Workspace, contract: Contract, bench: Benchmark, sha: str) -> str:
    """Best-effort ledger ruler digest; a git read must not fail a wake."""
    try:
        return ruler_identity(ws, contract, bench, sha)[0]
    except Exception as exc:
        log.warning("could not compute ruler identity: %s", exc)
        return ""


# Where a climb job reads its keys unless the CLI flags say otherwise. The
# tick preflights the panel key (and compares it against the author key —
# role separation) before claiming/submitting.
PANEL_KEY_DEFAULT = str(CONFIG_DIR / "verifier_key")
# Author keys live at ~/.config/outerloop/<backend>_key.
CLAUDE_KEY_DEFAULT = str(CONFIG_DIR / "claude_key")
CODEX_KEY_DEFAULT = str(CONFIG_DIR / "codex_key")


def resolve_author_key_file(backend: str, explicit: str = "") -> str:
    """The author key file for `backend`. Per-backend keys COEXIST (claude's and
    codex's both on disk), selected by backend — so the author backend is a
    config choice, not a key swap, and an in-flight run of either backend can
    still be woken/serviced after a fleet flip. An explicit path always wins;
    otherwise the per-backend env var, then the default path. The result is
    always ~-expanded, so every caller gets a real path (an env value like
    "~/.config/..." must not reach the token provider verbatim)."""
    if not explicit:
        defaults = {"claude": CLAUDE_KEY_DEFAULT, "codex": CODEX_KEY_DEFAULT}
        explicit = os.environ.get(f"OUTERLOOP_{backend.upper()}_KEY_FILE") or defaults.get(
            backend, str(CONFIG_DIR / f"{backend}_key")
        )
    return os.path.expanduser(explicit)


@dataclass(frozen=True)
class AuthorCredential:
    key_file: Path
    backend: str
    model: str

    def key(self) -> str:
        """Read after structural panel checks, preserving their diagnostics."""
        return model_key(self.key_file, self.backend, self.model)


def effective_author_credential(backend: str, model: str, explicit: str = "") -> AuthorCredential:
    """Resolve the actual author credential, including endpoint profiles."""
    _, profile = resolve_endpoint(model, backend)
    path = profile.key_file if profile else Path(resolve_author_key_file(backend, explicit))
    return AuthorCredential(path, backend, model)


def _clear_resume_block(run_root: Path, run_id: str, now: float) -> None:
    record = load_record(run_root, run_id)
    if "hermes_resume_required_chars" in record.stage:
        stage = dict(record.stage)
        stage.pop("hermes_resume_required_chars")
        save_record(run_root, dc_replace(record, stage=stage), now)


def author_config_error(
    backend: str,
    model: str,
    image: str,
    *,
    environ: Mapping[str, str] | None = None,
) -> str:
    """Validate the effective author configuration before claiming or waking a run."""
    env = os.environ if environ is None else environ
    if backend not in ("claude", "codex", "hermes"):
        return f"unknown author backend {backend!r} (expected 'claude', 'codex' or 'hermes')"
    try:
        author_effort(env)
    except ValueError as exc:
        return str(exc)
    if backend == "hermes":
        from outerloop.harness import hermes_resume_max_chars
        from outerloop.hermes_install import hermes_ready

        repo = env.get("REVIEW_HERMES_REPO", "")
        if not repo or not hermes_ready(Path(repo).expanduser()):
            return "hermes author needs REVIEW_HERMES_REPO with pinned source and runtime"
        if not image:
            return "author-backend hermes requires --image (it runs contained)"
        try:
            hermes_resume_max_chars(env)
        except ValueError as exc:
            return str(exc)
    try:
        _, profile = resolve_endpoint(model, backend, environ=env)
    except ValueError as exc:
        return str(exc)
    if profile:
        try:
            profile.validate_runtime(backend, env)
        except ValueError as exc:
            return str(exc)
        if backend != "claude" and not image:
            return f"author-backend {backend} requires --image (it runs contained)"
        return ""
    if backend == "hermes":
        from outerloop.role_runner import HERMES_PROVIDERS

        if not model:
            return "hermes author needs OUTERLOOP_AUTHOR_MODEL"
        provider = env.get("REVIEW_HERMES_PROVIDER", "")
        if provider not in HERMES_PROVIDERS:
            return (
                "hermes author needs REVIEW_HERMES_PROVIDER (openai or openrouter) "
                "or an endpoint profile"
            )
        return ""
    if backend == "claude":
        # symmetric to the codex check: a claude harness 404s on a non-claude
        # model (e.g. OUTERLOOP_AUTHOR_MODEL left on a codex id while the
        # backend is claude) — catch that misconfig before spend
        if model and not model.startswith("claude"):
            return f"author-backend claude needs a claude model (got {model!r})"
        return ""
    if not image:
        return "author-backend codex requires --image (it runs contained)"
    if not model or model.startswith("claude"):
        return (
            "author-backend codex needs a codex/openai model in OUTERLOOP_AUTHOR_MODEL "
            f"(e.g. gpt-x.y), not a claude model or none (got {model!r})"
        )
    return ""


def fleet_author_model(backend: str) -> str:
    """The fleet author's model from the environment: OUTERLOOP_AUTHOR_MODEL, else
    the deployment's Claude model for a claude author (ClaudeModelUnset when that
    is missing too). Another backend without OUTERLOOP_AUTHOR_MODEL gets "", and
    author_config_error names the fix."""
    model = author_model_setting(backend, os.environ.get("OUTERLOOP_AUTHOR_MODEL", ""))
    if not model and backend == "claude":
        return default_claude_model()
    return model


def defer_endpoint_wake(root: Path, record: RunRecord) -> bool:
    """Keep the existing park and refund this delivery when its server is down."""
    _, profile = resolve_endpoint(record.author_model, record.author_backend or "claude")
    try:
        if profile:
            _ = profile.url
    except EndpointUnavailable as exc:
        _defer_endpoint(root, record, exc)
        return True
    return False


def _defer_endpoint(root: Path, record: RunRecord, exc: EndpointUnavailable) -> None:
    save_record(
        root,
        dc_replace(record, state=PARKED, wake_attempts=max(0, record.wake_attempts - 1)),
        time.time(),
    )
    from outerloop.endpoint_wait import unavailable

    unavailable(root, record.run_id, exc, time.time())


def resume_author(
    record: object,
    fleet_model: str,
    fleet_backend: str = "",
    explicit_model: str = "",
) -> tuple[str, str, str]:
    """The (backend, model, key_file) a wake must reproduce for a parked
    run — all from the RECORD, not the current fleet.

    An empty backend is a legacy record (written before the field) and is
    therefore CLAUDE, never the fleet default. A record without a model takes
    a model the operator passed on the command line (`explicit_model`) first;
    else the fleet model when the fleet runs the same backend (so the
    configured author model applies to legacy claude records too); a claude
    record under a codex fleet falls back to the claude default, and a codex
    record to the native fleet model only as a last resort. Endpoint fleet
    selectors are never inherited by a record missing its route; a missing
    native Codex model fails preflight rather than changing providers.
    The key file is the exact resolved path the run used (so an explicit
    --key-file survives), falling back to the per-backend resolution for legacy
    records that never recorded it."""
    backend = getattr(record, "author_backend", "") or "claude"
    model = getattr(record, "author_model", "")
    if not model:
        # A missing route cannot opt into an endpoint via fleet defaults.
        if fleet_model and split_endpoint(fleet_model)[1]:
            fleet_model = ""
        if explicit_model:
            model = explicit_model
        elif backend == "claude":
            same_fleet = fleet_backend == "claude" and bool(fleet_model)
            model = fleet_model if same_fleet else default_claude_model()
        else:
            model = fleet_model
    default_key = (
        os.environ.get("OUTERLOOP_STEWARD_KEY_FILE", str(CONFIG_DIR / "steward_key"))
        if str(getattr(record, "agent_id", "")).startswith("steward")
        else resolve_author_key_file(backend)
    )
    key_file = getattr(record, "author_key_file", "") or default_key
    return backend, model, key_file


class WorkspaceDrift(RuntimeError):
    """The tree changed between measurement and commit."""


def _contains_tip(
    ws: Workspace,
    tip: str,
    head: str,
    github: Forge | None = None,
    target: str = "",
) -> bool:
    """Use local ancestry when both commits exist, otherwise ask GitHub."""
    if tip == head:
        return bool(tip)
    try:
        for sha in (tip, head):
            ws.git("cat-file", "-e", f"{sha}^{{commit}}")
    except Exception:
        if github is None:
            return False
        try:
            return github.head_contains(target, tip, head)
        except Exception:
            return False
    return _is_ancestor(ws, tip, head)


def _bless_decision(
    ws: Workspace,
    result: Any,
    contract: Any,
    base_branch: str,
    base_sha: str,
    secrets: tuple[str, ...] = (),
    *,
    panel_skip: str = "",
    github: Forge | None = None,
    target: str = "",
) -> tuple[str, str]:
    """Decide once; share the reason between the record, PR and log."""
    head, reason, revision = "", "", "not read"
    merge = getattr(contract, "merge", "manual")
    if getattr(result, "provenance", "measured") == "self_reported":
        reason = "self-reported claim"
    elif panel_skip or result.panel_rounds <= 0:
        reason = "panel did not run"
    elif result.panel_blocking_open or result.panel_degraded:
        reason = "panel blocking or degraded"
    elif merge != "auto":
        reason = "contract merge is manual"
    else:
        ref = f"origin/{base_branch}"
        try:
            revision = _rev(ws, ref, strict=True)
        except Exception as exc:
            revision = f"{type(exc).__name__}: {exc}"
            reason = f"{ref} unreadable: {revision}"
        else:
            if not revision:
                reason = f"{ref} absent"
            elif not _contains_tip(ws, revision, base_sha, github, target):
                reason = f"base moved: {ref} tip {revision} moved past measured base {base_sha}"
            else:
                try:
                    head = ws.git("rev-parse", "HEAD").strip()
                    if not head:
                        reason = "HEAD unreadable: empty revision"
                    elif not _contains_tip(ws, revision, head, github, target):
                        reason = f"HEAD {head} does not contain the base tip {revision}"
                        head = ""
                except Exception as exc:
                    reason = f"HEAD unreadable: {type(exc).__name__}: {exc}"
    reason = redact(" ".join(reason.split()), secrets)[:480]
    log.info(
        "self-merge decision: panel_rounds=%s panel_blocking_open=%s panel_degraded=%s "
        "contract.merge=%s base_branch=%s base_sha=%s rev=%s head=%s reason=%s",
        result.panel_rounds,
        result.panel_blocking_open,
        result.panel_degraded,
        merge,
        base_branch,
        base_sha,
        redact(" ".join(revision.split()), secrets),
        head,
        reason,
    )
    return head, reason


def _blessed_head(
    ws: Workspace, result: Any, contract: Any, base_branch: str, base_sha: str
) -> str:
    """The head eligible for self-merge, or an empty string."""
    return _bless_decision(ws, result, contract, base_branch, base_sha)[0]


def _self_merge_line(head: str, reason: str) -> str:
    return f"Self-merge: armed at {head}" if head else f"Self-merge: not armed ({reason})"


def _arm_unless_base_moved(
    github: Forge,
    ws: Workspace,
    target: str,
    pr_number: str,
    base_branch: str,
    measured_base_sha: str,
    secrets: tuple[str, ...],
    merge_mode: str = "manual",
) -> bool:
    """Manual arming requires the measured base to contain the current tip.
    Returns whether it armed, so the caller records who armed in the stage."""
    if merge_mode == "auto":
        return False
    armed: list[bool] = []

    def _check_and_arm() -> None:
        ws.git_network("fetch", str(ws.url or ws.remote_url()), base_branch)
        fresh = ws.git("rev-parse", "FETCH_HEAD").strip()
        if not _contains_tip(ws, fresh, measured_base_sha, github, target):
            log.info(
                "not arming auto-merge on %s#%s: %s tip %s moved past measured base %s; "
                "a human merges this one",
                target,
                pr_number,
                base_branch,
                fresh,
                measured_base_sha,
            )
            return
        if github.arm_auto_merge_when_review_required(target, int(pr_number)):
            armed.append(True)

    _best_effort("auto-merge arming", _check_and_arm, secrets)
    return bool(armed)


def _title_pair(a: float, b: float) -> str:
    """Compact but never ambiguous: widen precision until the two numbers
    render differently (a title reading '10.00 -> 10.00' looks like no
    change even when the improvement is real)."""
    for precision in range(4, 12):
        fa, fb = f"{a:.{precision}g}", f"{b:.{precision}g}"
        if fa != fb:
            return f"{fa} -> {fb}"
    return f"{a} -> {b}"


RULER = (
    "The metric is computed by the contract's eval command over a frozen "
    "instance pool. Your claim is verified by the orchestrator re-running "
    "that exact command on your tree — and again by CI after the PR opens. "
    "Only changes inside the contract's allowed paths are ever measured."
)

_ENDINGS_BY_OUTCOME = {
    "no-improvement": NEGATIVE_RESULT,
    "no-change": NEGATIVE_RESULT,
    # the improvement was real but bought by regressing a sibling benchmark —
    # an honest negative with a named cause, not a malfunction
    "suite-regression": NEGATIVE_RESULT,
    "session-error": ABORTED,
    "session-budget": BUDGET_EXHAUSTED,
    "session-outage": STUCK,  # infrastructure failure, nothing about the run
    "eval-error": ABORTED,
    "scope-violation": ABORTED,
    "study-gate-failed": ABORTED,
}


@dataclass(frozen=True)
class AttemptOutcome:
    run_id: str
    outcome: str
    pr_url: str = ""
    report_path: str = ""


def _attach_run_log(directory: Path) -> None:
    """Also write the kernel's log lines to `<run dir>/kernel.log`: the scheduler
    discards a wake job's own stderr, so this is the only trace a swallowed
    step leaves. Only for a run that exists — never a stray directory."""
    if not directory.is_dir():
        return
    try:
        handler = logging.FileHandler(directory / "kernel.log", encoding="utf-8")
    except OSError as exc:
        log.warning("run log unavailable: %s", exc)
        return
    handler.setFormatter(logging.Formatter("%(asctime)s %(message)s"))
    logging.getLogger().addHandler(handler)


def _best_effort(what: str, fn: Callable[[], object], secrets: tuple[str, ...] = ()) -> bool:
    """One ending step; a failure is logged with its traceback, never raised.

    The terminal sequence (record, report, issue post) must degrade
    independently: a full disk must not block the GitHub post, and a network
    failure must not block the record. The traceback is the only trace a
    swallowed step leaves, so it is logged whole (redacted).
    """
    try:
        fn()
        return True
    except Exception as exc:
        detail = "".join(traceback.format_exception(exc)).rstrip()
        log.warning("%s failed: %s", what, redact(detail, secrets))
        return False


STAGE_RETAINED_KEYS = (
    "role",
    "study_slug",
    "candidate_authors",
    "endpoint_wait",
    LEDGER_RETRY,
    "withdraw_reason",
    "ledger_digits",
    "launches_used",
    "sleeps_used",
    "gpu_hours_used",
    "base_sha",
    "base_branch",
    "publish",
    "review_topup",
    "auto_merge_armed",
    "hypothesis",
    "message_counter",
    "message_delivery",
    "tool_digest",
)


def _message_stage(run_root: Path, record: RunRecord) -> dict[str, object]:
    """Delivery owns these keys; captured leg records are never authoritative."""
    current = load_record(run_root, record.run_id)
    stage = dict(record.stage)
    for key in ("message_counter", "message_delivery", "endpoint_wait"):
        stage.pop(key, None)
        if key in current.stage:
            stage[key] = current.stage[key]
    # The tool digest is kernel bookkeeping written mid-leg by
    # `_ensure_author_tool`; a record captured before the leg cannot know it,
    # and losing it would re-announce the same tool at the next wake.
    if "tool_digest" in current.stage:
        stage["tool_digest"] = current.stage["tool_digest"]
    return stage


def _clear_stage(record: RunRecord, run_root: Path) -> RunRecord:
    """Clear completed park bookkeeping while retaining the run's meter."""
    # the run's spend survives the wipe: terminal reporting (the climb
    # board) reads it after the transition
    record = dc_replace(record, stage=_message_stage(run_root, record))
    kept: dict[str, object] = {
        k: record.stage[k]
        for k in STAGE_RETAINED_KEYS
        if record.stage
        and k in record.stage
        and (record.state != ENDED or k not in ("base_sha", "base_branch", "withdraw_reason"))
    }
    if record.state == ENDED and (jobs := stage_launch_job_ids(record)):
        kept["launch_afterany"] = "afterany:" + ":".join(jobs)
    return dc_replace(
        record,
        stage=kept,
        experiment_job_id="",
        deadline=0.0,
        terminal_seen=0.0,
        wake_attempts=0,
    )


def _post_issue_finished(
    github: Forge,
    target: str,
    issue_number: int,
    run_id: str,
    outcome_name: str,
    pr_url: str,
    summary: str,
    secrets: tuple[str, ...],
    *,
    outage_release: bool = False,
) -> None:
    """Post a run's terminal result back to the issue that requested it. When
    the run ends WITHOUT a PR (a negative or an error), include the
    `RELEASE_MARKER` so `intake.pick_issue` can re-select the issue — a comment
    alone does NOT un-claim it. An improved run KEEPS the claim: its PR
    (`Addresses #N`) is the ongoing work, and the terminal releases the claim if
    that PR later closes unmerged."""
    if not issue_number:
        return
    from outerloop.intake import OUTAGE_RELEASE_MARKER, RELEASE_MARKER

    link = f"\n\nPull request: {pr_url}" if pr_url else ""
    # no PR opened -> nothing will ever resolve this issue, so free the claim
    # (bounded by intake's per-issue attempt cap).
    if pr_url:
        release = ""
    elif outage_release:
        release = f"{RELEASE_MARKER}\n{OUTAGE_RELEASE_MARKER}\n"
    else:
        release = f"{RELEASE_MARKER}\n"
    _best_effort(
        "issue report",
        lambda: github.comment(
            target,
            issue_number,
            f"{release}Run `{run_id}` finished ({outcome_name}).{link}\n\n{summary}",
        ),
        secrets,
    )


# A parked run's deadline is the FLOOR beneath the afterany wake: submit +
# eval walltime + a generous queue/grace allowance. It must exceed the time a
# healthy eval can legitimately sit queued-then-running, or `tick._sweep_one`
# would cancel a still-queued job as "unschedulable".
PARK_QUEUE_SLACK_MIN = 12 * 60
# a jobless checkpoint sleep only needs to survive to the next sweep pass:
# one cadence + coalescing headroom, not queue slack
CHECKPOINT_SLEEP_SLACK_MIN = 45


def _park_run(
    run_root: Path,
    record: RunRecord,
    parked: RunParked,
    candidate_ref: str,
    eval_minutes: int | None,
    now: float,
    secrets: tuple[str, ...] = (),
    keep_wake_attempts: bool = False,
    base_branch: str = "main",
    panel_reads: int = 0,
    dispatch: DispatchSettings | None = None,
) -> None:
    """Persist a dispatched climb's re-entry point as a PARKED record: the
    committed shas, drawn seeds, candidate snapshot ref, and afterany set a
    fresh process reconstructs the measure-and-decide phase from. The caller
    passes the EXACT `candidate_ref` it will keep alive (never re-derive it from
    the commit — two snapshots can share a commit)."""
    from outerloop.dispatch import effective_eval_minutes

    try:
        latest = load_record(run_root, record.run_id)
    except FileNotFoundError:
        latest = record
    if latest.state == ENDED:
        if dispatch:
            for job_id in afterany_ids(parked.afterany):
                dispatch.compute.cancel(job_id)
        return
    from outerloop.provenance import candidate_authors

    authors = candidate_authors(latest)
    if parked.candidate_sha:
        authors.setdefault(
            parked.candidate_sha,
            {
                "backend": record.author_backend or "claude",
                "model": record.author_model,
            },
        )
    job_ids = afterany_ids(parked.afterany)
    stage: dict[str, object] = {
        **{k: latest.stage[k] for k in STAGE_RETAINED_KEYS if k in latest.stage},
        "phase": parked.phase,
        "capacity_wait": parked.capacity_wait,
        "wait_note": redact(parked.wait_note, secrets),
        "base_sha": parked.base_sha,
        "candidate_sha": parked.candidate_sha,
        "candidate_authors": authors,
        "candidate_author": authors.get(parked.candidate_sha, {}),
        "candidate_ref": candidate_ref,
        "seed": parked.seed,
        "suite_seed": parked.suite_seed,
        "afterany": parked.afterany,
        "launch_afterany": parked.launch_afterany,
        # the branch the run targets, so a wake opens its PR against the SAME
        # branch a non-default `--base-branch` selected — the wake CLI otherwise
        # defaults to main and would mis-target.
        "base_branch": base_branch,
        # verification-panel reads so far — persisted so the next wake
        # continues the count.
        "panel_reads": panel_reads,
        "panel_skip": record.stage.get("panel_skip", "") if parked.submitted else "",
        # the session's write-up + spend, saved so a candidate wake can build
        # the PR body / panel claim and report the real cost WITHOUT re-running
        # the session (its edits are already in candidate_sha). REDACTED before
        # it lands in the durable record, like every other persisted final_text
        # — a session that echoed a credential must not leave it in record.json.
        # Empty/zero for a baseline park (the session has not run yet).
        # the author's report at submit, else the session's last words (a park
        # with no submit); either way what the wake's panel and the PR body read
        "report": redact(
            parked.syscall.report
            if parked.syscall is not None and parked.syscall.submit
            else (parked.session.final_text if parked.session else ""),
            secrets,
        )[:MAX_CLAIM_CHARS],
        "session_cost_usd": parked.session.cost_usd if parked.session else 0.0,
        "session_turns": parked.session.num_turns if parked.session else 0,
        "session_tokens": parked.session.tokens if parked.session else {},
        "session_record_path": parked.session.session_record_path if parked.session else "",
    }
    if parked.submitted:
        # a SUBMITTED candidate park (buildout Phase B): the wake delivers the
        # gate + panel results back to the author instead of deciding by policy
        stage["submitted"] = True
    if parked.syscall is not None:
        # A syscall park — an author-directed sleep (research-loop-buildout.md
        # Phase A) or a submitted candidate carrying sibling launches: the wake
        # gathers each launch's results by NAME from the run dir, delivers the
        # declared artifacts, and resumes the SAME session — so the stage must
        # carry the launch names/artifacts and the budget
        # counts as of this park.
        stage["syscall_launches"] = [
            # minutes ride along so a RE-PARK's deadline floor still covers the
            # longest launch — without them a rebuilt descriptor would
            # undershoot the floor and the sweep could cancel a healthy
            # queued sibling as "pending past deadline"
            {
                "name": launch.name,
                "minutes": launch.minutes,
                "artifacts": list(launch.artifacts),
                **({"array": launch.array} if launch.array > 1 else {}),
                **({"why": redact(launch.why, secrets)} if launch.why else {}),
                **({"concurrency": launch.concurrency} if launch.concurrency else {}),
            }
            for launch in parked.syscall.launches
        ]
        if parked.syscall.launches:
            # the run's launch ledger (`history`, and the queue view's labels):
            # ids align with launch_jobs order, as stage_launch_job_ids reads them
            if parked.launch_afterany:
                launch_ids = afterany_ids(parked.launch_afterany)
            elif parked.phase == "author-sleep":
                launch_ids = list(job_ids)
            else:
                launch_ids = []
            # Capacity waits defer gate evals, not author launches: the launcher
            # returns job ids or refuses the batch. Checkpoints may carry
            # discarded descriptors; gate ids cannot stand in for launch ids.
            if launch_ids:
                ledger_launches = tuple(
                    dc_replace(launch, why=redact(launch.why, secrets))
                    for launch in parked.syscall.launches
                )
                _best_effort(
                    "launch ledger",
                    lambda: append_submitted(
                        run_dir_of(run_root, record.run_id),
                        sleep=parked.sleeps_used,
                        launches=ledger_launches,
                        job_ids=launch_ids,
                        at=now,
                        commit=parked.candidate_sha,
                    ),
                )
        # (the session id the wake resumes is the record's own
        # resume_session_id, set below for every park — no stage duplicate)
        stage["launches_used"] = parked.launches_used
        stage["sleeps_used"] = parked.sleeps_used
        stage["gpu_hours_used"] = parked.gpu_hours_used
        if parked.judged is not None:
            # the gate's last negative rides the park: a wake that ends on the
            # same base and tree reuses it instead of measuring again
            judged_base, judged_sha, verdict = parked.judged
            stage["judged"] = {
                "base_sha": judged_base,
                "sha": judged_sha,
                "outcome": verdict.outcome,
                "baseline": verdict.baseline,
                "candidate": verdict.candidate,
                "note": redact(verdict.note, secrets),
            }
        if parked.eval_minutes:
            # the author's declared eval walltime rides the park: the wake's
            # measurer and deadline floor must use it, not the contract's
            stage["eval_minutes"] = parked.eval_minutes
    # A single-job park records its one pollable id; a MULTI-job park records
    # none — the sweep falls back to polling every id in the stage's `afterany`
    # string and wakes only when ALL are done (tick._poll_targets).
    experiment_job_id = job_ids[0] if len(job_ids) == 1 else ""
    # The deadline is a FLOOR: park time (`now` here is the park moment, passed
    # by the caller) + the eval walltime + a generous queue/grace slack, so a
    # healthy queued-then-running eval never trips the sweep's cancel-on-pending.
    floor_minutes = effective_eval_minutes(parked.eval_minutes or eval_minutes)
    if parked.phase == "author-sleep" and parked.syscall is not None:
        # an author launch's walltime is the LAUNCH's ask, not the benchmark's
        # eval hint — the floor must sit past the LONGEST launch, or the sweep
        # cancels still-queued author jobs (a benchmark can be in-job cheap,
        # eval_minutes=None, while its author trains for hours). A checkpoint
        # sleep has no jobs: floor 0 wakes it at the first deadline pass.
        floor_minutes = max((la.minutes for la in parked.syscall.launches), default=0)
    elif parked.syscall is not None:
        # a submitted candidate with sibling launches waits on gate evals AND
        # launches — the floor must sit past the longest of either
        floor_minutes = max(floor_minutes, *(la.minutes for la in parked.syscall.launches), 0)
    checkpoint_sleep = (
        parked.phase == "author-sleep"
        and parked.syscall is not None
        and not parked.syscall.launches
    )
    if parked.capacity_wait and not job_ids:
        deadline = now + 60
    elif checkpoint_sleep:
        # a CHECKPOINT SLEEP has nothing in any queue, so the 12h queue slack
        # (sized to protect queued Slurm jobs from cancel-on-pending) does not
        # apply — the deadline needs only to reach the sweep's next pass.
        # Observed live (yolo heldout_probe, 2026-08-27): a jobless nap
        # inherited the queue slack and became a 12h coma.
        deadline = now + CHECKPOINT_SLEEP_SLACK_MIN * 60
    else:
        deadline = now + (floor_minutes + PARK_QUEUE_SLACK_MIN) * 60
    waiting = RunRecord(
        **{
            **record.__dict__,
            "state": PARKED,
            "experiment_job_id": experiment_job_id,
            "resume_session_id": parked.session.session_id if parked.session else "",
            "deadline": deadline,
            "stage": stage,
            # wake_attempts = "wakes since the run last made progress"; the
            # stuck cap ends a run that keeps waking without advancing. Reset on
            # a PRODUCTIVE park (the RUNNING->park entry ran a session; a
            # wake that resolved its measures and dispatched NEW ones). A
            # no-progress re-park — results still pending, or a blind re-park
            # (squeue unreachable, nothing new dispatched) — must KEEP the
            # counter (`keep_wake_attempts`), or the loop never reaches the cap.
            "wake_attempts": (
                record.wake_attempts if keep_wake_attempts and not parked.capacity_wait else 0
            ),
            "terminal_seen": 0.0,
        }
    )
    save_record(run_root, waiting, now)
    if dispatch is not None:
        _arm_park_wake(run_root, record.run_id, now, dispatch)


def _arm_park_wake(run_root: Path, run_id: str, now: float, dispatch: DispatchSettings) -> str:
    """Submit the parked run's wake right away, depending on the jobs it
    waits on (tick.arm_wake), when the tick has published its wake recipe.
    Without the recipe — dispatched wakes not armed, or a local compute —
    the sweep delivers as before."""
    from outerloop.compute import SlurmCompute
    from outerloop.tick import JobWakeDispatcher, arm_wake, dispatch_wake_armed, load_wake_spec

    if not dispatch_wake_armed(run_root):
        return ""  # disarmed: a recipe the tick has not yet removed is not used
    spec = load_wake_spec(run_root)
    if spec is None or not isinstance(dispatch.compute, SlurmCompute):
        return ""
    try:
        record = load_record(run_root, run_id)
        dispatcher = JobWakeDispatcher(dispatch.compute, spec, now)
        return arm_wake(
            run_root, record, dispatcher, now, holder_job_id=os.environ.get("SLURM_JOB_ID", "")
        )
    except Exception as exc:
        log.warning("park-time wake not armed for %s: %s: %s", run_id, type(exc).__name__, exc)
        return ""


def _lease_held_by_another_job(run_root: Path, run_id: str) -> str:
    """The job id of a wake that holds this run's lease and is not us, or "".
    A resume with no job id of its own (a manual run) never counts as the
    holder of a job-held lease."""
    from outerloop.runstate import read_lease

    lease = read_lease(run_root, run_id)
    mine = os.environ.get("SLURM_JOB_ID", "")
    if lease is not None and lease.holder_job_id and lease.holder_job_id != mine:
        return lease.holder_job_id
    return ""


def _release_own_lease(run_root: Path, run_id: str) -> None:
    """Release the run's lease only while this job still holds it: a park
    hands the lease to the wake it arms, and that wake must keep it."""
    from outerloop.runstate import release_lease

    if _lease_held_by_another_job(run_root, run_id):
        return
    release_lease(run_root, run_id)


def _dispatch_settings(args: argparse.Namespace) -> DispatchSettings:
    """The cluster coordinates from the CLI, read in ONE place for both the
    fresh climb and the wake (a second constructor drifted once — terra
    #174: the wake dropped the GPU lane)."""
    from outerloop.compute import compute_from_env

    target = getattr(args, "target", "") or ""
    return DispatchSettings(
        compute=compute_from_env(),
        image=args.image,
        account=args.account,
        qos=os.environ.get("OUTERLOOP_QOS", ""),
        partition=args.partition,
        gpu_partition=getattr(args, "gpu_partition", ""),
        gpu_account=getattr(args, "gpu_account", ""),
        seed_cache=seed_dir(Path(args.run_root), target) if target else None,
        target=target,
        gpu_lanes=getattr(args, "gpu_lanes", {}),
    )


# Experiments yield to verification. Every kernel job is one Slurm user, so
# among the kernel's own pending jobs the priority order is ours: launches
# carry this nice so a gate eval or a follow-up re-measure (nice 0) starts
# first when the cap frees a slot. Sized above the factors that differ between
# our jobs on the cluster — age tops out at 1000 after a week, job size at 1000, the
# per-GPU TRES share stays in the hundreds — so the order holds however long a
# launch has waited. Other users' jobs and the group cap are untouched.
LAUNCH_NICE = 5000


def with_seed(dispatch: DispatchSettings, run_root: Path, target: str) -> DispatchSettings:
    """These settings with the target's seed cache filled in from the record's
    target when the CLI gave none (wake and follow-up jobs carry the run id,
    not the target)."""
    if isinstance(dispatch, DispatchSettings):
        dispatch = dc_replace(dispatch, target=target)
    # tolerant of any settings object: a backend that knows no seed (or a
    # test double) is left exactly as it is
    if not target or getattr(dispatch, "seed_cache", "unknown") is not None:
        return dispatch
    try:
        return dc_replace(dispatch, seed_cache=seed_dir(run_root, target))
    except TypeError:
        return dispatch


def _make_launcher(
    dispatch: DispatchSettings,
    run_dir: Path,
    workspace: Path,
    run_id: str,
    gpus: int = 0,
    nodes: int = 1,
):
    """The launch side of the author syscalls, shared by the first pass
    (live_attempt) and the author-sleep wake: each launch becomes a jailed job on
    the sealed snapshot (write_eval_job's copy-out handles artifacts), and a
    partially-submitted batch is reaped rather than orphaned. `gpus` (per node)
    and `nodes` are the benchmark's: an author's experiments run on the same
    lane, in the same shape, as its evals."""
    lane = dispatch.lane(gpus)
    account, partition = lane.account, lane.partition

    def launcher(sha: str, request: SyscallRequest) -> str:
        from outerloop.dispatch import eval_job_spec, write_eval_job
        from outerloop.operator_limits import run_target, state_root, submit_batch
        from outerloop.syscall import array_spec

        verify_target_image(dispatch.image, dispatch.image_sha256)
        specs = []
        for launch in request.launches:
            # a sweep is ONE Slurm job array (`--array=0-N%K`): the queue
            # holds one entry, Slurm runs at most K tasks at once, each task
            # derives its job dir and SWEEP_INDEX from its array index, and
            # one afterany on the array id covers every task
            script = write_eval_job(
                run_dir,
                f"launch-{launch.name}",
                repo_root=workspace,
                snapshot_sha=sha,
                command=launch.command,
                image=dispatch.image,
                image_sha256=dispatch.image_sha256,
                artifacts=launch.artifacts,
                artifact_max_bytes=MAX_ARTIFACT_BYTES,
                gpus=gpus,
                nodes=nodes,
                array=launch.array,
                seed_cache=dispatch.seed_cache,
            )
            spec = eval_job_spec(
                script,
                job_name=run_job_name(run_id, suffix=f"-launch-{launch.name}"),
                account=account,
                qos=dispatch.qos,
                partition=partition,
                eval_minutes=launch.minutes,
                gpus=gpus,
                nodes=nodes,
                gpu_type=lane.gpu_type,
                extra=lane.extra,
                nice=LAUNCH_NICE,
                array=array_spec(launch),
            )
            specs.append(spec)
        ids = submit_batch(
            state_root(run_dir),
            run_target(run_dir),
            dispatch.compute,
            specs,
        )
        # a checkpoint sleep (no launches) parks with no dependency and wakes
        # on the sweep's deadline floor — slow but correct; a fast requeue wake
        # is a follow-up.
        return "afterany:" + ":".join(ids) if ids else ""

    return launcher


def _make_watcher(
    dispatch: DispatchSettings, run_root: Path, run_id: str, workspace: Path, config: RunConfig
) -> Callable[[], Any]:
    """The session watcher for one run: a thread beside the harness that
    answers `queue` and `history` from the channel (docs/design/session-watcher.md).
    Shared by the first pass and every wake leg."""
    from outerloop.watcher import SessionWatcher, WatcherContext

    ctx = WatcherContext(
        workspace=workspace,
        run_root=run_root,
        run_id=run_id,
        target=config.target,
        agent_id=config.agent_id,
        compute=dispatch.compute,
        gpu_partition=dispatch.gpu_partition,
    )
    return lambda: SessionWatcher(ctx)


def reply_id_marker(rid: str) -> str:
    """The hidden line a posted reply carries so a retried flush can find it."""
    return f"<!-- outerloop:reply-id {rid} -->"


def reply_reference_marker(message_id: str) -> str:
    """The hidden line naming the message a public reply answers; the id is
    percent-encoded so no id can end the comment early."""
    return f"<!-- outerloop:in-reply-to {quote(message_id, safe='/:@+')} -->"


def acknowledge_messages(run_root: Path, run_id: str, seq: int) -> RunRecord:
    """Advance the cursor under the same lock as sibling backlog checks."""
    from outerloop.inbox import _inbox_handle, _lock_at

    with (
        _inbox_handle(run_root / "runs" / run_id) as inbox_fd,
        os.fdopen(_lock_at(inbox_fd, ".message-lock"), "w") as lock,
    ):
        fcntl.flock(lock, fcntl.LOCK_EX)
        latest = load_record(run_root, run_id)
        record = dc_replace(latest, inbox_seq=max(latest.inbox_seq, seq))
        save_record(run_root, record, time.time())
        return record


def deliver_messages(
    record: RunRecord,
    github: Forge,
    messages: tuple[dict, ...],
    secrets: tuple[str, ...],
    run_dir: Path,
) -> int:
    """Route author messages through the kernel and flush public posts."""
    from outerloop.inbox import flush_replies, stage_replies
    from outerloop.review import APPROVAL_PATTERN, REDACTED

    def post(reply: str, rid: str, thread: str, in_reply_to: str) -> None:
        target, number = thread.rsplit("#", 1)
        body = APPROVAL_PATTERN.sub(REDACTED, redact(reply, secrets))[:MAX_REPLY_CHARS]
        lines = [REPLY_MARKER, reply_id_marker(rid)]
        if in_reply_to:
            lines.append(reply_reference_marker(redact(in_reply_to, secrets)))
        github.comment(target, int(number), "\n".join([*lines, body]))

    def seen(rid: str, thread: str) -> bool:
        target, number = thread.rsplit("#", 1)
        # the thread is the record of what was posted: a crash between the
        # post and the outbox rename must not post the reply twice
        try:
            return any(
                reply_id_marker(rid) in str(c.get("body", ""))
                for c in github.list_comments(target, int(number))
            )
        except Exception as exc:
            log.warning("reply lookup failed for %s: %s", record.run_id, exc)
            return False  # posting twice beats never posting

    root = run_dir.parent.parent

    state = dict(load_record(root, record.run_id).stage)

    def persist() -> None:
        current = load_record(root, record.run_id)
        stage = dict(current.stage)
        for name in ("message_counter", "message_delivery"):
            stage.pop(name, None)
            if name in state:
                stage[name] = state[name]
        save_record(root, dc_replace(current, stage=stage), time.time())

    posted = 0
    try:
        from outerloop.inbox import _inbox_handle, _keys, _lock_at, decode

        journal = state.get("message_delivery", [])
        if isinstance(journal, dict):
            journal = [{**journal, "delivered": False}]
        assert isinstance(journal, list)
        for item in messages:
            counter = int(str(state.get("message_counter", 0))) + 1
            state["message_counter"] = counter
            journal.append({"item": item, "counter": counter, "delivered": False})
        state["message_delivery"] = journal
        persist()

        def refuse(index: int, reason: str) -> None:
            record_event(
                run_dir,
                "syscall.decision",
                {"verb": "message", "outcome": "refused", "reason": reason},
            )
            entry["recipient"] = record.run_id
            entry["message"] = asdict(
                Message(
                    0,
                    "note",
                    "kernel",
                    "",
                    time.time(),
                    f"message-refused:{record.run_id}:{entry['counter']}",
                    {
                        "text": (
                            f"Message #{index} was not delivered: {reason}. "
                            "Use this reason to revise your message or recipient."
                        ),
                        "quoted_text": f"Recipient: {item.get('to')!r}",
                        "context_only": True,
                    },
                )
            )
            persist()

        # Resolve and stage every entry before any inbox or network delivery.
        for index, entry in enumerate(journal, 1):
            if entry.get("delivered") or "message" in entry:
                continue
            item = entry["item"]
            destination, text = item.get("to"), item.get("text")
            if not isinstance(text, str) or not text.strip() or len(text) > MAX_REPLY_CHARS:
                refuse(index, "invalid message text")
                continue
            if destination not in ("thread", "self", record.agent_id) and not record.channels.get(
                "messages", True
            ):
                refuse(
                    index,
                    (
                        "inter-agent messages disabled by channels.messages; "
                        "use --to self or --to thread"
                    ),
                )
                continue
            reference = ""
            n = item.get("reply_to")
            if n is not None:
                try:
                    if type(n) is not int or n < 1:
                        raise ValueError("invalid number")
                    prior = decode(
                        json.loads((run_dir / "inbox" / f"{n:06d}.json").read_text()), record.run_id
                    )
                    if prior.seq != n:
                        raise ValueError("damaged sequence")
                    reference = prior.message_id
                except (OSError, ValueError, TypeError):
                    refuse(index, f"inbox message #{n} is missing or damaged")
                    continue
            if destination == "thread":
                entry["in_reply_to"] = reference
                continue
            recipient: RunRecord | None
            if destination == "self" or destination == record.agent_id:
                recipient = record
            else:
                matches = [
                    r
                    for r in list_runs(root)
                    if r.run_id != record.run_id
                    and r.target == record.target
                    and r.agent_id == destination
                    and r.state in (RUNNING, PARKED)
                ]
                if len(matches) > 1:
                    refuse(index, "ambiguous recipient")
                    continue
                recipient = matches[0] if matches else None
            if recipient is None:
                refuse(index, "no live run on this target (absent or ended)")
                continue
            if recipient.run_id != record.run_id and not recipient.channels.get("messages", True):
                refuse(
                    index,
                    (
                        "recipient has inter-agent messages disabled by channels.messages; "
                        "use another recipient"
                    ),
                )
                continue
            key = f"agent-msg:{record.run_id}:{entry['counter']}"
            entry["recipient"] = recipient.run_id
            entry["message"] = asdict(
                Message(
                    0,
                    "agent-message",
                    "agent",
                    "",
                    time.time(),
                    key,
                    {"text": redact(text, secrets)},
                    origin=record.run_id,
                    to=recipient.run_id,
                    in_reply_to=reference,
                )
            )
            persist()

        public = [e for e in journal if not e.get("delivered") and "message" not in e]
        stage_replies(
            run_dir,
            [e["item"]["text"] for e in public],
            thread_for(record),
            ids=[f"message-{e['counter']:020d}" for e in public],
            references=[str(e.get("in_reply_to", "")) for e in public],
        )
        for _entry in public:
            record_event(
                run_dir,
                "syscall.decision",
                {"verb": "message", "outcome": "accepted", "reason": ""},
            )
        for index, entry in enumerate(journal, 1):
            if entry.get("delivered"):
                continue
            if "message" not in entry:
                stem = f"message-{entry['counter']:020d}"
                posted += flush_replies(run_dir, post, seen, thread_for(record), through=stem)
                # Public retries belong to the durable outbox from here on.
                entry["delivered"] = True
                persist()
                continue
            message = Message(**entry["message"])
            recipient_dir = root / "runs" / str(entry["recipient"])
            with _inbox_handle(recipient_dir) as inbox_fd:
                handle = _lock_at(inbox_fd, ".message-lock")
                with os.fdopen(handle, "w") as lock:
                    fcntl.flock(lock, fcntl.LOCK_EX)
                    recipient = load_record(root, str(entry["recipient"]))
                    known = _keys(recipient_dir)
                    if message.kind == "agent-message" and recipient.state not in (RUNNING, PARKED):
                        item = entry["item"]
                        refuse(index, "no live run on this target (absent or ended)")
                        append(run_dir, Message(**entry["message"]))
                    elif (
                        message.kind == "agent-message"
                        and recipient.run_id != record.run_id
                        and (
                            not recipient.channels.get("messages", True)
                            or not load_record(root, record.run_id).channels.get("messages", True)
                        )
                    ):
                        item = entry["item"]
                        refuse(
                            index,
                            (
                                "inter-agent messages disabled by channels.messages; "
                                "use --to self or --to thread"
                            ),
                        )
                        append(run_dir, Message(**entry["message"]))
                    elif (
                        recipient.run_id != record.run_id
                        and message.key not in known
                        and sum(
                            m.kind == "agent-message"
                            and m.origin == record.run_id
                            and not m.payload.get("context_only")
                            for m in known.values()
                            if m.seq > recipient.inbox_seq
                        )
                        >= 4
                    ):
                        item = entry["item"]
                        refuse(
                            index,
                            (
                                "recipient already has 4 undelivered messages from you; "
                                "wait for delivery before retrying"
                            ),
                        )
                        message = Message(**entry["message"])
                        append(run_dir, message)
                    else:
                        append(recipient_dir, message)
                        if message.kind == "agent-message":
                            record_event(
                                run_dir,
                                "syscall.decision",
                                {"verb": "message", "outcome": "accepted", "reason": ""},
                            )
                        if recipient.run_id != record.run_id:
                            append(
                                run_dir,
                                dc_replace(
                                    message, payload={**message.payload, "context_only": True}
                                ),
                            )
                    entry["delivered"] = True
                    persist()
        state.pop("message_delivery", None)
        persist()
        return posted + flush_replies(run_dir, post, seen, thread_for(record))
    except Exception as exc:
        log.warning("message delivery failed for %s: %s", record.run_id, exc)
        return posted


def save_meter(run_root: Path, run_id: str, launches: int, sleeps: int, hours: float) -> None:
    record = load_record(run_root, run_id)
    if (
        record.stage.get("launches_used", 0),
        record.stage.get("sleeps_used", 0),
        record.stage.get("gpu_hours_used", 0.0),
    ) == (launches, sleeps, hours):
        return
    save_record(
        run_root,
        dc_replace(
            record,
            stage={
                **record.stage,
                "launches_used": launches,
                "sleeps_used": sleeps,
                "gpu_hours_used": hours,
            },
        ),
        time.time(),
    )


def _ensure_author_tool(
    run_root: Path,
    directory: Path,
    workspace: Path,
    record: RunRecord,
    *,
    messages: bool,
    siblings: bool,
    verification: str,
) -> RunRecord:
    """Install or refresh the author's tool and queue its update note once per
    tool version. A wake owes the note when the stage's recorded digest differs
    from this kernel's; a missing field means an older kernel installed the
    tool, so it is owed too. The note is appended BEFORE the new digest is
    saved: an interruption between the two leaves the key in the inbox, where
    `append`'s dedup suppresses the retry's duplicate."""
    syscall_excluded(workspace)
    if not (workspace / channel_dir(workspace)).exists():
        syscall_install_tool(workspace)
    else:
        syscall_refresh_tool(workspace)
    digest = tool_digest()
    if record.stage.get("tool_digest") == digest:
        return record
    append(
        directory,
        Message(
            0,
            "note",
            "kernel",
            thread_for(record),
            time.time(),
            f"tool:{digest}",
            {
                "text": tool_update_note(
                    channel_dir(workspace),
                    messages=messages,
                    siblings=siblings,
                    verification=verification,
                )
            },
            origin=record.run_id,
        ),
    )
    record = dc_replace(record, stage={**record.stage, "tool_digest": digest})
    save_record(run_root, record, time.time())
    return record


def run_author_leg(
    config: RunConfig,
    contract_text: str,
    workspace: Path,
    harness: Harness,
    measurer: Any,
    base_sha: str,
    snapshot: Callable[[], str],
    *,
    pinned_tip: str,
    run_root: Path,
    record: RunRecord,
    ws: Workspace,
    dispatch: DispatchSettings | None,
    github: Forge,
    secrets: tuple[str, ...],
    guidance: str = "",
    context_feeds: tuple[tuple[str, str], ...] = (),
    **kwargs: Any,
) -> AttemptResult:
    """Prepare the author channel and run a resumed leg through the orchestrator."""
    from outerloop.orchestrator import study_out_of_scope
    from outerloop.study import is_study_record, study_benchmark

    directory = run_root / "runs" / record.run_id
    contract = load_contract(contract_text, record.target)
    is_study = is_study_record(record)
    study_slug = str(record.stage.get("study_slug") or "study")
    bench = (
        study_benchmark(contract, study_slug) if is_study else contract.benchmark(record.benchmark)
    )
    record = dc_replace(
        record,
        verification=bench.verification,
        channels=contract.channels.model_dump(exclude_defaults=True),
    )
    save_record(run_root, record, time.time())
    ws.configure_channels(record.channels, record.agent_id)
    replies_posted = deliver_messages(record, github, (), secrets, directory)

    def outbox_ids() -> set[str]:
        return {
            p.stem for p in (directory / "outbox").glob("*") if p.suffix in (".json", ".posted")
        }

    initial_replies = outbox_ids()

    def post_leg_replies(messages: tuple[dict, ...]) -> None:
        nonlocal replies_posted
        replies_posted += deliver_messages(record, github, messages, secrets, directory)

    # the channel must be the kernel's: a path the target ships (a symlink, a
    # tracked directory) disables the syscalls for this leg, loudly, the same
    # rule as a fresh climb
    shipped = shipped_channel(workspace)
    owned = not shipped
    if shipped:
        log.warning("target ships a %s path; author syscalls disabled for this leg", shipped)
    if owned:
        record = _ensure_author_tool(
            run_root,
            directory,
            workspace,
            record,
            messages=contract.channels.messages,
            siblings=contract.channels.siblings,
            verification=bench.verification,
        )
    launches = int(str(record.stage.get("launches_used", 0)))
    sleeps = int(str(record.stage.get("sleeps_used", 0)))
    hours = float(str(record.stage.get("gpu_hours_used", 0)))
    review_topup = bool(record.stage.get("review_topup"))
    if owned:
        entries = _sibling_entries(ws, config.agent_id) if contract.channels.siblings else []
        _best_effort(
            "sibling refresh",
            lambda: syscall_write_siblings(workspace, entries),
            secrets,
        )
        if contract.channels.siblings:
            # appended BEFORE the session starts, so this wake's inbox carries
            # it (not the next one); best-effort like the refresh
            _best_effort(
                "sibling notice",
                lambda: _note_new_siblings(directory, record, entries),
                secrets,
            )
    if record.agent_id.startswith("steward"):
        kwargs.setdefault("scope_validator", steward_out_of_scope)
    elif is_study:
        kwargs.setdefault("scope_validator", study_out_of_scope)
        kwargs.setdefault("study_slug", study_slug)
    kwargs.setdefault("ruler", RULER)
    resume_session_id = record.resume_session_id
    if record.stage.get("capacity_wait") and not getattr(harness, "supports_resume", True):
        resume_session_id = ""
    if not resume_session_id:
        # Fresh wakes use the workspace, line memory and inbox for orientation.
        kwargs.setdefault("task_hypothesis", str(record.stage.get("hypothesis") or ""))
        line_ref = _line_ref_for(bench, config.agent_id)
        kwargs.setdefault("line_ref", line_ref)
        memory = workspace / "AGENT_MEMORY.md"
        if line_ref and memory.is_file() and not memory.is_symlink():
            with memory.open("rb") as stream:
                kwargs.setdefault("line_memory", stream.read(65_536).decode("utf-8", "replace"))
        # guidance and context_feeds reach only a fresh brief; a resume keeps its first pass's
        kwargs.setdefault("guidance", guidance)
        kwargs.setdefault("context_feeds", context_feeds)
    result = attempt_once(
        config,
        contract_text,
        workspace,
        harness,
        measurer,
        base_sha,
        snapshot,
        submit_preflight=lambda: _submit_preflight(
            ws, str(record.stage.get("base_branch") or "main"), pinned_tip
        ),
        resume_session_id=resume_session_id,
        redact_secrets=secrets,
        inbox_dir=directory,
        inbox_seq=record.inbox_seq,
        inbox_thread=thread_for(record),
        launcher=_make_launcher(
            dispatch, directory, workspace, record.run_id, gpus=bench.gpus, nodes=bench.nodes
        )
        if dispatch and owned
        else None,
        watcher=_make_watcher(dispatch, run_root, record.run_id, workspace, config)
        if dispatch and owned
        else None,
        launches_used=launches,
        sleeps_used=sleeps,
        gpu_hours_used=hours,
        review_topup=review_topup,
        on_replies=post_leg_replies if owned else None,
        on_withdraw=(lambda reason: withdraw_pr(run_root, record, github, reason, secrets))
        if owned
        and record.pr_url
        and github.get_pull_request(record.target, _pr_number(record.pr_url)).get("state") == "open"
        else None,
        on_meter=lambda launches, sleeps, hours: save_meter(
            run_root, record.run_id, launches, sleeps, hours
        ),
        **kwargs,
    )

    return dc_replace(
        result, replies_posted=replies_posted, replies_staged=bool(outbox_ids() - initial_replies)
    )


def _wake_author_sleep(
    *,
    run_root: Path,
    run_id: str,
    record: RunRecord,
    ws: Workspace,
    workspace: Path,
    run_dir: Path,
    dispatch: DispatchSettings,
    github: Forge,
    now: float,
    secrets: tuple[str, ...],
    base_branch: str,
    pinned_tip: str,
    base_sha: str,
    sleep_ref: str,
    contract_text: str,
    contract: Contract,
    bench: Benchmark,
    config: RunConfig,
    measurer: Measurer,
    harness: Harness | None,
    spec: RoleSpec | None,
    panel_lenses: tuple[PanelLens, ...],
    issue_number: int,
    eval_minutes: int | None,
    author_guidance: str = "",
    panel_guidance: str = "",
    context_feeds: tuple[tuple[str, str], ...] = (),
    judged: tuple[str, str, AttemptResult] | None = None,
    study_evaluator: Any = None,
) -> AttemptOutcome:
    """Wake a syscall park and resume the AUTHOR: deliver the launches' results
    into the sandbox, resume the SAME session through the climb's resume-entry
    with them (data-fenced), and let the climb run — it may sleep again
    (re-park), submit, finish into the gate (whose dispatched measures park it
    as a CANDIDATE), or end on a terminal. The session's workspace persisted on
    disk exactly as the author left it (the launches ran on node-local
    checkouts of the sealed sha), so the resumed session continues its own tree
    — cumulative depth. `sleep_ref` is whichever snapshot ref this park holds
    (the sleep seal, or the submitted candidate)."""
    from outerloop.syscall import (
        MAX_REPLY_CHARS,
        annotate_launch_states,
        gather_results,
    )
    from outerloop.syscall import Launch as SyscallLaunch

    eval_obj: Any = study_evaluator

    def _end(result: AttemptResult, drop_refs: list[str]) -> AttemptOutcome:
        if record.pr_url and result.outcome not in ("improved", "studied"):
            latest = load_record(run_root, run_id)
            if latest.state == ENDED:
                return AttemptOutcome(run_id=run_id, outcome=latest.ending, pr_url=latest.pr_url)
            report_path = run_dir / "report.md"
            report_path.write_text(result.report(config, redact_secrets=secrets))
            attempts = latest.wake_attempts
            if result.outcome == "session-outage":
                stamp_outage(
                    run_root,
                    redact(result.note, secrets),
                    now,
                    role="steward" if record.agent_id.startswith("steward") else "solver",
                )
                attempts = max(0, attempts - 1)
            note = f"Your attempt ended with {result.outcome}."
            if result.outcome == "scope-violation":
                note += (
                    " Only in-scope paths may differ from the bases; "
                    "restore the rest and submit again."
                )
            append(
                run_dir,
                Message(
                    0,
                    "note",
                    "kernel",
                    thread_for(record),
                    now,
                    f"terminal:{result.outcome}:{latest.stage.get('sleeps_used', 0)}",
                    {"text": redact(note, secrets), "quoted_text": redact(result.note, secrets)},
                ),
            )
            re_parked = (
                latest
                if result.outcome == "session-outage"
                else dc_replace(
                    _clear_stage(latest, run_root),
                    state=PARKED,
                    resume_session_id=(
                        (result.session.session_id if result.session else "")
                        or latest.resume_session_id
                    ),
                )
            )
            save_record(
                run_root,
                dc_replace(
                    re_parked,
                    wake_attempts=attempts,
                    deadline=now + CHECKPOINT_SLEEP_SLACK_MIN * 60,
                ),
                now,
            )
            if result.outcome != "session-outage":
                for ref in drop_refs:
                    if ref:
                        drop_snapshot(ws, Snapshot(commit="", tree="", ref=ref))
            return AttemptOutcome(
                run_id=run_id,
                outcome=result.outcome,
                pr_url=record.pr_url,
                report_path=str(report_path),
            )
        # the terminal every climb takes (report, notebook, PR or ending
        # record, issue note); then this park's snapshot is released
        if record.stage.get("submitted") and not result.submit_report:
            # the author's report at submit rides the stage: a session woken
            # with its gate result that ends without submitting again still
            # shows that report on the PR (same rule as the candidate wake)
            result = dc_replace(result, submit_report=str(record.stage.get("report") or ""))
        outcome = _finish_attempt(
            result=result,
            ws=ws,
            workspace=workspace,
            run_root=run_root,
            run_dir=run_dir,
            run_id=run_id,
            record=record,
            config=config,
            contract=contract,
            github=github,
            now=now,
            secrets=secrets,
            base_branch=base_branch,
            base_sha=base_sha,
            issue_number=issue_number,
            line_ref=_line_ref_for(bench, config.agent_id),
            date=_utc_date(now),
            study_evaluator=eval_obj,
        )
        # the park's snapshot is released only once the run has left PARKED:
        # a terminal whose record failed to save stays recoverable by a re-wake
        try:
            latest = load_record(run_root, run_id)
            still_waiting = latest.state == PARKED and bool(latest.stage.get("phase"))
        except Exception:
            still_waiting = True
        if still_waiting:
            log.warning("run %s: terminal record unsaved; the sleep snapshot is kept", run_id)
        else:
            for ref in filter(None, drop_refs):
                drop_snapshot(ws, Snapshot(commit="", tree="", ref=ref))
        return outcome

    # Old jobless checkpoints can predate capacity_wait and have no native
    # session. Their saved workspace/inbox is enough to start a fresh author.
    sessionless_checkpoint = (
        record.stage.get("phase") == "author-sleep"
        and not record.resume_session_id
        and not record.stage.get("afterany")
        and not record.stage.get("syscall_launches")
        and not stage_launch_job_ids(record)
        and not record.experiment_job_id
    )
    # A capacity park starts fresh before the first session or without resume support.
    # Other wakes NEED the author harness and saved session. Fail as a
    # named ending, not a crash: the run cannot proceed and re-waking will not
    # help without the harness, so leaving it PARKED would just hit the stuck
    # cap slowly.
    if (
        harness is None
        or spec is None
        or (
            not record.resume_session_id
            and not record.author_rebind_id
            and not record.stage.get("capacity_wait")
            and not sessionless_checkpoint
        )
        or (
            not getattr(harness, "supports_resume", True)
            and not record.stage.get("capacity_wait")
            and not sessionless_checkpoint
        )
    ):
        return _end(
            AttemptResult(
                outcome="session-error",
                note="author-sleep wake needs the author harness/spec and a resumable session",
            ),
            drop_refs=[sleep_ref],
        )

    from outerloop.orchestrator import SubprocessEvaluator
    from outerloop.study import is_study_record, run_study_gate

    is_study = is_study_record(record)
    study_slug = str(record.stage.get("study_slug") or "study")
    if (
        is_study
        and (not record.pr_url or bool(record.stage.get("syscall_launches")))
        and not record.stage.get("capacity_wait")
        and record.stage.get("candidate_sha")
    ):
        expected_sha = str(record.stage["candidate_sha"])
        expected_tree = ws.git("rev-parse", f"{expected_sha}^{{tree}}").strip()
        live_snap = snapshot_tree(ws, expected_sha, author=config.bot_login, run_id=run_id)
        try:
            live_tree = live_snap.tree
        finally:
            drop_snapshot(ws, live_snap)
        if live_tree != expected_tree:
            return _end_refused_wake(
                run_root,
                record,
                WorkspaceDrift(
                    f"study workspace drifted while parked (expected tree {expected_tree[:12]}, "
                    f"found {live_tree[:12]})"
                ),
                now,
                secrets,
                ws.auth,
                forge=github,
            )

    # Deliver: read each launch's job output, copy declared artifacts into the
    # excluded channel, and render the data-fenced wake text. The stage stores
    # only what the wake needs (names + artifacts); command/minutes placeholders
    # never reach the author.
    launches = tuple(
        SyscallLaunch(
            name=str(item.get("name", "")),
            command="(ran)",
            minutes=int(item.get("minutes") or 1),
            artifacts=tuple(str(a) for a in item.get("artifacts", [])),
            array=int(item.get("array") or 1),
            why=str(item.get("why") or ""),
            concurrency=int(item.get("concurrency") or 0),
        )
        for item in _stage_launches(record)
    )
    results = gather_results(run_dir, workspace, launches)
    # A launch that left no exit code was SIGKILL'd before its wrapper ran (the
    # cgroup OOM killer, a hard walltime kill, a node failure). The scheduler
    # still knows which; surface it so the author reads "OOM"/"timeout" instead
    # of a blank "job failure". The park's launch job ids align positionally
    # with the results (same launch/array order). Best-effort — the wake never
    # blocks on the scheduler query.
    task_ids = launch_task_ids(launches, stage_launch_job_ids(record))
    status_of = getattr(dispatch.compute, "status", None)
    if status_of is not None:
        results = annotate_launch_states(results, task_ids, status_of)
    sleeps_used = int(record.stage.get("sleeps_used", 0))  # type: ignore[call-overload]
    elapsed = _launch_elapsed(dispatch, task_ids) if task_ids else None
    _best_effort(
        "launch ledger",
        lambda: append_ended(
            run_dir, sleep=sleeps_used, results=results, at=time.time(), elapsed_seconds=elapsed
        ),
    )
    gpu_hours_used = _reconcile_launch_hours(record, dispatch, bench.total_gpus, launches, elapsed)
    thread = thread_for(record)
    for index, launch_result in enumerate(results):
        job_id = (
            task_ids[index]
            if index < len(task_ids)
            else f"{sleep_ref}:{sleeps_used}:{launch_result.name}"
        )
        append(
            run_dir,
            Message(
                0,
                "launch-result",
                "job",
                thread,
                now,
                f"job:{job_id}",
                {
                    **asdict(launch_result),
                    "elapsed": elapsed[index] if elapsed and index < len(elapsed) else None,
                },
                origin=launch_result.name,
            ),
        )
    pacing = [
        f"sweep `{la.name}`: {la.array} tasks, at most {la.concurrency or la.array} at a time"
        for la in launches
        if la.array > 1
    ]
    if pacing:
        append(
            run_dir,
            Message(
                0,
                "note",
                "kernel",
                thread,
                now,
                f"pacing:{sleep_ref}:{sleeps_used}",
                {
                    "text": "The contract's ceiling applies to these sweeps.",
                    "quoted_text": "\n".join(pacing),
                },
                origin=record.run_id,
            ),
        )
    # Re-pin the gate and scope base after a line's base advances.
    if _line_ref_for(bench, config.agent_id):
        fresh_base = _line_base_advanced(ws, base_branch, base_sha)
        if fresh_base:
            digest = _reintegration_digest(ws, base_sha, fresh_base)
            base_sha = fresh_base
            append(
                run_dir,
                Message(
                    0,
                    "base-moved",
                    "git",
                    thread,
                    now,
                    f"base-advanced:{fresh_base}",
                    {
                        "text": (
                            "The base moved while you were asleep. "
                            f"origin/{base_branch} advanced and has been fetched; your change "
                            "is measured and scope-checked against this base from now on. "
                            "What landed:"
                        ),
                        "quoted_text": digest,
                        "base_sha": fresh_base,
                    },
                ),
            )
    record = dc_replace(
        record,
        stage={
            **record.stage,
            "gpu_hours_used": gpu_hours_used,
            "base_sha": base_sha,
            "base_branch": base_branch,
        },
    )
    save_record(run_root, record, now)

    def acknowledge(seq: int) -> None:
        nonlocal record
        record = acknowledge_messages(run_root, run_id, seq)

    # The wake's climb IO: measures go through the DISPATCHED measurer (this is
    # a wake job with bounded walltime — the gate's evals run as their own jobs
    # and park the run as a CANDIDATE). Seals retain the session's HEAD ancestry.
    snapshots: list[Snapshot] = []
    wake_line = _line_ref_for(bench, config.agent_id)

    def snapshot() -> str:
        snap = snapshot_tree(
            ws,
            ws.git("rev-parse", "HEAD").strip(),
            exclude=LINE_MEMORY_PATHS if wake_line else (),
            author=config.bot_login,
            run_id=run_id,
        )
        snapshots.append(snap)
        return snap.commit

    def changed_paths() -> list[str]:
        return submission_paths(
            ws, f"refs/remotes/origin/{base_branch}", exclude_memory=bool(wake_line)
        )

    panel_runner = (
        build_panel_runner(
            ws,
            run_dir,
            base_sha,
            panel_lenses,
            contract_text,
            config.target,
            config.benchmark,
            config.bot_login,
            _utc_date(now),
            exclude=LINE_MEMORY_PATHS if wake_line else (),
            secrets=secrets,
            guidance=panel_guidance,
        )
        if panel_lenses and not is_study
        else None
    )
    eval_obj = (
        study_evaluator
        if study_evaluator is not None
        else (SubprocessEvaluator(container_image=dispatch.image) if is_study else None)
    )
    study_gate = (
        (
            lambda sha, paths: run_study_gate(
                ws, workspace, contract, study_slug, sha, paths, eval_obj
            )
        )
        if is_study
        else None
    )

    parked: RunParked | None = None
    kept_ref = ""
    try:
        # The line's base check can fetch again after resume_run captured its pin.
        pinned_tip = _rev(ws, f"refs/remotes/origin/{base_branch}") or pinned_tip
        result = run_author_leg(
            config,
            contract_text,
            workspace,
            harness,
            measurer,
            base_sha,
            snapshot,
            pinned_tip=pinned_tip,
            run_root=run_root,
            record=record,
            ws=ws,
            dispatch=dispatch,
            github=github,
            secrets=secrets,
            ruler=RULER,
            changed_paths=changed_paths,
            spec=spec,
            panel_runner=panel_runner,
            guidance=author_guidance,
            context_feeds=context_feeds,
            on_inbox_delivered=acknowledge,
            tree_of=lambda sha: ws.git("rev-parse", f"{sha}^{{tree}}").strip(),
            on_stop=(lambda session: AttemptResult(outcome="review", session=session))
            if record.pr_url
            else None,
            judged=judged or _stage_judged(record),
            study_gate=study_gate,
        )
        _clear_resume_block(run_root, run_id, now)
    except RunParked as p:
        _clear_resume_block(run_root, run_id, now)
        # slept again, or the gate dispatched its measures (a candidate park the
        # existing wake path decides). Keep the NEW park's snapshot ref; the OLD
        # sleep ref is superseded once the new park persists.
        kept_ref = next((s.ref for s in snapshots if s.commit == p.candidate_sha), "")
        try:
            _park_run(
                run_root,
                record,
                p,
                kept_ref,
                eval_minutes,
                time.time(),
                secrets,
                dispatch=dispatch,
                base_branch=base_branch,
            )
        except Exception:
            for job_id in afterany_ids(p.afterany):
                dispatch.compute.cancel(job_id)
            raise
        parked = p
        if sleep_ref:
            drop_snapshot(ws, Snapshot(commit="", tree="", ref=sleep_ref))
        return AttemptOutcome(run_id=run_id, outcome="parked")
    except EndpointUnavailable as exc:
        latest = load_record(run_root, run_id)
        _defer_endpoint(run_root, latest, exc)
        return AttemptOutcome(run_id=run_id, outcome="parked", pr_url=latest.pr_url)
    except ResumeContextBlocked as exc:
        latest = load_record(run_root, run_id)
        save_record(
            run_root,
            dc_replace(
                latest,
                state=PARKED,
                stage={**latest.stage, "hermes_resume_required_chars": exc.required_chars},
                wake_attempts=max(0, latest.wake_attempts - 1),
            ),
            now,
        )
        log.warning("run %s: %s", run_id, exc)
        return AttemptOutcome(run_id=run_id, outcome="parked", pr_url=latest.pr_url)
    except ScopeHistoryError as exc:
        return _end_refused_wake(run_root, record, exc, now, secrets, ws.auth, forge=github)
    finally:
        for snap in snapshots:
            if parked and kept_ref and snap.ref == kept_ref:
                continue
            drop_snapshot(ws, snap)

    latest = load_record(run_root, run_id)
    if latest.state == ENDED:
        return AttemptOutcome(run_id=run_id, outcome=latest.ending, pr_url=latest.pr_url)
    if record.pr_url and result.outcome == "review" and result.session is not None:
        from outerloop.review import APPROVAL_PATTERN, REDACTED

        (run_dir / "report.md").write_text(result.report(config, redact_secrets=secrets))
        deliver_messages(record, github, (), secrets, run_dir)
        reply = APPROVAL_PATTERN.sub(REDACTED, redact(result.session.final_text, secrets))[
            :MAX_REPLY_CHARS
        ]
        if reply and not result.replies_staged:
            github.comment(record.target, _pr_number(record.pr_url), f"{REPLY_MARKER}\n{reply}")
        latest = load_record(run_root, run_id)
        if latest.state == ENDED:
            return AttemptOutcome(run_id=run_id, outcome=latest.ending, pr_url=latest.pr_url)
        save_record(
            run_root,
            dc_replace(
                _clear_stage(latest, run_root),
                state=PARKED,
                resume_session_id=result.session.session_id or latest.resume_session_id,
            ),
            now,
        )
        if sleep_ref:
            drop_snapshot(ws, Snapshot(commit="", tree="", ref=sleep_ref))
        latest = load_record(run_root, run_id)
        return AttemptOutcome(
            run_id=run_id,
            outcome=latest.ending if latest.state == ENDED else "replied",
            pr_url=latest.pr_url,
        )

    # a terminal from the resumed session: a session ending, a negative
    # verdict, or an inline gate verdict on a synchronous backend (a
    # dispatched gate parks a candidate instead). Same terminal as a fresh
    # climb's; then the sleep snapshot is released.
    return _end(result, drop_refs=[sleep_ref])


def _stage_judged(record: RunRecord) -> tuple[str, str, AttemptResult] | None:
    """The gate verdict a park carried (written by `_park_run`), or None."""
    j = (record.stage or {}).get("judged")
    if not isinstance(j, dict) or not j.get("sha") or not j.get("base_sha"):
        return None

    def num(v: object) -> float | None:
        return float(v) if isinstance(v, int | float) and not isinstance(v, bool) else None

    return (
        str(j["base_sha"]),
        str(j["sha"]),
        AttemptResult(
            outcome=str(j.get("outcome") or "no-improvement"),
            baseline=num(j.get("baseline")),
            candidate=num(j.get("candidate")),
            note=str(j.get("note") or ""),
        ),
    )


def _ledger_ended(
    run_dir: Path,
    record: RunRecord,
    launches: tuple,
    task_ids: list[str],
    dispatch: DispatchSettings,
    elapsed: list[int | None] | None,
) -> None:
    """Record a park's finished launches in the ledger from the run dir alone
    (no delivery into a workspace), with the scheduler's state for jobs that
    left no exit code."""
    from outerloop.syscall import annotate_launch_states, read_results

    results = read_results(run_dir, launches)
    status_of = getattr(dispatch.compute, "status", None)
    if status_of is not None:
        results = annotate_launch_states(results, task_ids, status_of)
    append_ended(
        run_dir,
        sleep=int(record.stage.get("sleeps_used", 0)),  # type: ignore[call-overload]
        results=results,
        at=time.time(),
        elapsed_seconds=elapsed,
    )


def _stage_syscall_launches(record: RunRecord) -> tuple:
    """The park's launches as `Launch` values (command elided: they ran)."""
    from outerloop.syscall import Launch

    return tuple(
        Launch(
            name=str(item.get("name", "")),
            command="(ran)",
            minutes=int(item.get("minutes") or 1),
            artifacts=tuple(str(a) for a in item.get("artifacts", [])),
            array=int(item.get("array") or 1),
            why=str(item.get("why") or ""),
            concurrency=int(item.get("concurrency") or 0),
        )
        for item in _stage_launches(record)
    )


def stage_launch_job_ids(record: RunRecord) -> list[str]:
    """The park's launch jobs: `launch_afterany` when the park recorded it;
    for an older author-sleep park every waited job was a launch; for an
    older candidate park the gate's evals are mixed in, so none."""
    stage = record.stage or {}
    if "launch_afterany" in stage:
        return afterany_ids(str(stage.get("launch_afterany") or ""))
    if stage.get("phase") == "author-sleep":
        return afterany_ids(str(stage.get("afterany") or ""))
    return []


def _reconcile_launch_hours(
    record: RunRecord,
    dispatch: DispatchSettings,
    gpus: int,
    launches: tuple,
    elapsed: list[int | None] | None = None,
) -> float:
    """The run's GPU-hours after handing back the unused walltime of the
    park's launch jobs — once: the stage remembers the refund, so a wake
    that follows a gate decision on the same park does not refund twice.
    Returns the (possibly corrected) `gpu_hours_used`."""
    stage = record.stage or {}
    used = float(stage.get("gpu_hours_used", 0.0))  # type: ignore[arg-type]
    if not gpus or stage.get("launch_hours_refunded"):
        return used
    refund = _launch_refund(
        dispatch, launches, launch_task_ids(launches, stage_launch_job_ids(record)), gpus, elapsed
    )
    if refund > 0:
        log.info("%s: refunding %.2f GPU-hours of unused launch walltime", record.run_id, refund)
        used = max(0.0, used - refund)
        stage["gpu_hours_used"] = used
    stage["launch_hours_refunded"] = True
    return used


def _launch_elapsed(dispatch: DispatchSettings, job_ids: list[str]) -> list[int | None] | None:
    """How long each launch job ran, from the compute, aligned with `job_ids`;
    None when the compute cannot say (nothing is refunded or recorded on a
    guess)."""
    query = getattr(dispatch.compute, "elapsed_seconds", None)
    if query is None or not job_ids:
        return None
    try:
        return [query(jid) for jid in job_ids]
    except Exception as exc:
        log.warning("launch walltime unknown (%s: %s)", type(exc).__name__, exc)
        return None


def _launch_refund(
    dispatch: DispatchSettings,
    launches: tuple,
    job_ids: list[str],
    gpus: int,
    elapsed: list[int | None] | None = None,
) -> float:
    """The unused walltime of a park's launch jobs, in GPU-hours, or 0 when
    the compute cannot say how long they ran (nothing is refunded on a
    guess). `elapsed` may be handed in when the caller already asked."""
    from outerloop.syscall import launch_hours_refund

    if elapsed is None:
        elapsed = _launch_elapsed(dispatch, job_ids)
    if elapsed is None:
        return 0.0
    return launch_hours_refund(launches, elapsed, gpus=gpus)


MAX_ARCHIVED_REPORTS = 30  # materialized for the session to read; newest first
MAX_ARCHIVED_REPORT_CHARS = 100_000  # per report; branch content is remote-controlled


def _isolated_research_read(ws: Workspace, reader: Callable[[Workspace], Any]) -> Any:
    import subprocess
    import tempfile

    with tempfile.TemporaryDirectory(prefix="outerloop-research-") as directory:
        root = Path(directory)
        subprocess.run(["git", "init", "--quiet", str(root)], check=True, capture_output=True)
        isolated = Workspace(root=root, auth=ws.auth, url=ws.url or ws.remote_url())
        return reader(isolated)


def _fetch_research_reports(ws: Workspace, count: int) -> list[tuple[str, str]]:
    """The newest `count` reports from the target's research-log branch, as
    (name, text), newest first — the shared memory of every attempt on this
    target, wherever it ran. Fail-soft: a target with no research log yet
    (or an unreachable remote) is an empty memory, never a dead attempt."""
    try:
        if getattr(ws, "channels", None) and not ws._offered_branch(RESEARCH_LOG_BRANCH):
            return _isolated_research_read(
                ws, lambda reader: _fetch_research_reports(reader, count)
            )
        ws.fetch_branch(RESEARCH_LOG_BRANCH)
        listing = ws.git("ls-tree", "-r", "--name-only", "FETCH_HEAD", "reports/")
        # only direct children (the publisher's layout): a nested path would
        # flatten to a basename that overwrites another archived report
        names = [
            line.strip()
            for line in listing.splitlines()
            if line.strip().endswith(".md") and line.strip().count("/") == 1
        ]
        # report files are dated (reports/<YYYY-MM-DD>-<run_id>.md): the name
        # sorts by day; same-day order is arbitrary and does not matter
        out: list[tuple[str, str]] = []
        for name in sorted(names, reverse=True):
            if len(out) >= count:
                break
            # size BEFORE content: `git show` would load the whole blob, and
            # the branch's content is remote-controlled
            if int(ws.git("cat-file", "-s", f"FETCH_HEAD:{name}").strip()) > (
                MAX_ARCHIVED_REPORT_CHARS
            ):
                log.info("research report %s exceeds the size cap; skipped", name)
                continue
            out.append((Path(name).name, ws.git("show", f"FETCH_HEAD:{name}")))
        return out
    except Exception as exc:
        log.info("research log unavailable (%s: %s); starting without it", type(exc).__name__, exc)
        return []


def _exclude_merge_artifacts(workspace: Path) -> None:
    """Ignore *.orig and *.rej — git's merge/patch conflict backups, which
    should never be committed — via .git/info/exclude (repo-local, never a
    tracked edit). A line run merges main at start and the agent resolves
    conflicts as its first task; a leftover train.py.orig would otherwise
    read as an out-of-scope edit and abort the run at launch. Idempotent,
    and effective for the `git add -A` behind changed-paths and every seal."""
    exclude = workspace / ".git" / "info" / "exclude"
    wanted = ["*.orig", "*.rej"]
    try:
        existing = exclude.read_text()
    except OSError:
        existing = ""
    lines = existing.splitlines()
    missing = [p for p in wanted if p not in lines]
    if missing:
        exclude.parent.mkdir(parents=True, exist_ok=True)
        sep = "" if existing.endswith("\n") or not existing else "\n"
        exclude.write_text(existing + sep + "\n".join(missing) + "\n")


def _reset_instruction_files(ws: Workspace, workspace: Path, base_ref: str) -> None:
    """Make the checkout's instruction-bearing files EQUAL the base branch's
    reviewed versions (review_agent.INSTRUCTION_FILES owns the list): a line
    is an author-written tree, and must never instruct its own successor
    sessions — or a sibling's (docs/design/research-lines.md)."""
    from outerloop.review_agent import INSTRUCTION_FILES

    # bottom-up so a removed directory doesn't orphan paths found beneath it
    for path in sorted(workspace.rglob("*"), key=lambda p: len(p.parts), reverse=True):
        if ".git" in path.parts or path.name not in INSTRUCTION_FILES:
            continue
        if path.is_dir() and not path.is_symlink():
            shutil.rmtree(path, ignore_errors=True)
        else:
            path.unlink(missing_ok=True)
    base_paths = [
        p
        for p in ws.git("ls-tree", "-r", "--name-only", base_ref).splitlines()
        if any(part in INSTRUCTION_FILES for part in Path(p).parts)
    ]
    if base_paths:
        ws.git("checkout", base_ref, "--", *base_paths)


# The agent's memory on its line (docs/design/research-lines.md): the bounded
# index at the branch root plus the topic-file folder. They ride the NOTEBOOK
# seal (the line branch is exactly where they live) and are excluded from
# every MEASURABLE seal and from changed-path accounting — never a scope
# violation, never claimable work, never part of a main-PR candidate.
LINE_MEMORY_PATHS = ("AGENT_MEMORY.md", "agent_memory")
# The kernel's own record of the line head, kept in the workspace's refs: a
# session's `git reset`/`checkout` moves only the checked-out branch, never
# this ref, so a seal parents on the line the kernel last sealed (#368).
LINE_HEAD_REF = "refs/outerloop/line"


def _is_line_memory(path: str) -> bool:
    return path in LINE_MEMORY_PATHS or path.startswith("agent_memory/")


def _without_line_memory(paths: Iterable[str], line: str) -> list[str]:
    """The run's OWN changes: with a line active, its memory paths are dropped.
    Every sealed tree excludes them by construction, and the run's base is the
    line tip that carries them — so a base..candidate diff lists them as
    deletions that are not the run's change (live: a dispatched wake on
    gpt-speedrun read eight memory files as out of scope and aborted a run
    whose paired eval had already finished)."""
    return [p for p in paths if not (line and _is_line_memory(p))]


def _line_ref_for(bench: Benchmark | None, agent_id: str) -> str:
    """The agent's line branch when the benchmark opted in, or the empty
    string when the feature is off. Wake paths recompute this from the
    record — a malformed agent id could never have created a line at run
    start, so empty (not an error) is right there too."""
    if bench is None or not bench.lines or not agent_id:
        return ""
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", agent_id):
        return ""
    return f"agents/{agent_id}"


def _reintegration_digest(ws: Workspace, base_sha: str, fresh_head: str) -> str:
    """Recent merged commit subjects, bounded and kept as untrusted data."""
    try:
        out = ws.git("log", "--no-merges", "--format=%s", f"{base_sha}..{fresh_head}")
    except Exception:
        return "  (recent changes on the base; see `git log`)"
    subjects = [ln.strip() for ln in out.splitlines() if ln.strip()][:12]
    return "\n".join(f"  - {s}" for s in subjects) or "  (a merge on the base; see `git log`)"


def _line_base_advanced(ws: Workspace, base_branch: str, base_sha: str) -> str:
    """Fetch `origin/<base_branch>` and return its head when it has advanced
    past the line's pinned base, else "". The fetch doubles as making the
    fresh base available for the agent to merge and refreshes the origin refs
    the scope/measure path pairs against. Best-effort: any git failure returns
    "" and the wake proceeds exactly as today."""
    try:
        ws.fetch_origin()
        new = ws.git("rev-parse", f"refs/remotes/origin/{base_branch}").strip()
        merge_base = ws.git("merge-base", new, base_sha).strip()
        return new if new and merge_base != new else ""
    except Exception as exc:
        log.warning("base-moved check failed (%s); wake proceeds unchanged", type(exc).__name__)
        return ""


def _restore_line_memory(ws: Workspace, parent: str, seen: str) -> None:
    """Put back the line's memory files a session's reset to main took from
    the tree. File by file, judged against the commit the session's tree was
    checked out from (`seen`, its HEAD): a file the session wrote or deleted
    stands; any other memory file on the line comes back. So a topic file the
    session never saw (it reset onto main, or checked main out) returns
    beside whatever it wrote since, a file the session deleted on the line
    stays deleted, and main's stale copy of a memory path never replaces the
    line's."""

    def blob(rev: str, file: str) -> str:
        try:
            return ws.git("rev-parse", "--verify", "-q", f"{rev}:{file}").strip()
        except Exception:
            return ""  # absent

    for path in LINE_MEMORY_PATHS:
        files = ws.git("ls-tree", "-r", "-z", "--name-only", parent, "--", path).split("\0")
        for file in filter(None, files):
            in_seen = blob(seen, file)
            if (Path(ws.root) / file).exists():
                in_tree = ws.git("hash-object", "--", file).strip()
                if in_tree != in_seen:
                    continue  # the session wrote it
                if in_tree == blob(parent, file):
                    continue  # already the line's
            elif in_seen:
                continue  # the session deleted it
            ws.git("checkout", parent, "--", file)


def _rev(ws: Workspace, ref: str, *, strict: bool = False) -> str:
    """Resolve a commit; strict remote reads distinguish absent refs from git failures."""
    try:
        if strict and ref.startswith("origin/"):
            full_ref = f"refs/remotes/{ref}"
            refs = ws.git("for-each-ref", "--format=%(refname)", full_ref).splitlines()
            if full_ref not in refs:
                return ""
        return ws.git("rev-parse", "--verify", "-q", f"{ref}^{{commit}}").strip()
    except Exception:
        if strict:
            raise
        return ""


def _submit_preflight(ws: Workspace, base_branch: str, pinned_tip: str) -> SubmitPreflight:
    """Refresh submit ancestry; ordinary Git failures do not assert staleness."""
    ensure_regular_git_dir(ws.root)
    try:
        ws.fetch_origin()
        tip = ws.git(
            "rev-parse", "--verify", f"refs/remotes/origin/{base_branch}^{{commit}}"
        ).strip()
        head = ws.git("rev-parse", "--verify", "HEAD^{commit}").strip()
        if ws.git("merge-base", tip, head).strip() != tip:
            return SubmitPreflight("stale", tip, base_branch)
        if not pinned_tip:
            return SubmitPreflight("unknown", tip, base_branch)
        pin_current = pinned_tip == tip
        return SubmitPreflight("ready" if pin_current else "outdated-pin", tip, base_branch)
    except Exception as exc:
        if isinstance(exc, GitError) and _is_git_tamper(exc):
            raise
        # Exception strings may contain authenticated URLs or subprocess output.
        log.warning("submit preflight could not establish base freshness; proceeding")
        return SubmitPreflight("unknown")


def _is_ancestor(ws: Workspace, older: str, newer: str) -> bool:
    try:
        ws.git("merge-base", "--is-ancestor", older, newer)  # raises when not
        return True
    except Exception:
        return False


def _line_head(ws: Workspace, line_ref: str, branch: str, *, session_commits: bool = True) -> str:
    """The commit the seal parents on: the line's head as the kernel knows it,
    not wherever the session left the checked-out branch (#368). The kernel's
    record (`LINE_HEAD_REF`, written at checkout and after each push) is the
    head while it sits on the line, an ancestor or descendant of the remote
    line head; a record the session removed or moved off the line yields to
    the remote-tracking ref, which the session cannot move without push
    rights; the branch itself is the fallback for a line with no remote yet.
    A branch that DESCENDS from that head is the head (the session committed
    on the line); one that moved off it (a reset onto main) is not."""
    remote = _rev(ws, f"refs/remotes/origin/{line_ref}")
    record = _rev(ws, LINE_HEAD_REF)
    on_line = not record or not remote or record == remote
    on_line = on_line or _is_ancestor(ws, record, remote) or _is_ancestor(ws, remote, record)
    if not on_line:
        log.info("line %s: the kernel's record is off the line; using the remote head", line_ref)
        record = ""
    head = record or remote or branch
    if not session_commits:
        return head
    if head == branch:
        return branch
    if _is_ancestor(ws, head, branch):
        return branch  # the session's own commits on the line
    log.info("line %s: the session moved the branch off the line; sealing on the record", line_ref)
    return head


def _log_line_snapshot(
    operation: str,
    run_id: str,
    line_ref: str,
    transport: bool,
    sealed: str,
    detail: str,
    secrets: tuple[str, ...],
) -> None:
    message = (
        f"line snapshot {operation} run={run_id} line={line_ref} "
        f"transport={transport} sealed={sealed}: {detail}"
    )
    message = re.sub(r"(?i)([a-z][a-z0-9+.-]*://)[^/\s@]+@", r"\1[redacted]@", message)
    message = re.sub(r"(?i)authorization[^\r\n]*", "Authorization: [redacted]", message)
    routine = ("snapshot pushed", "re-sealing on the moved line", "snapshot skipped: dry run")
    level = logging.INFO if detail.startswith(routine) else logging.WARNING
    log.log(level, "%s", redact(message, secrets).replace("\n", " ").replace("\r", " "))


def _out_of_scope_working_tree(
    ws: Workspace, contract: Contract, revision: str, line_ref: str, *, is_study: bool = False
) -> list[str]:
    """Find changes against a trusted revision without resetting the index."""
    from outerloop.orchestrator import study_out_of_scope

    scope_validator = (
        study_out_of_scope
        if is_study
        else steward_out_of_scope
        if line_ref.startswith("agents/steward")
        else out_of_scope
    )
    ensure_regular_git_dir(ws.root)
    paths = set(ws.git("diff", "--no-renames", "--name-only", "-z", revision).split("\0"))
    paths.update(ws.git("ls-files", "--others", "--exclude-standard", "-z").split("\0"))
    return scope_validator(
        sorted(p for p in paths if p and not (line_ref and _is_line_memory(p))), contract
    )


def _admit_working_tree(
    ws: Workspace, contract: Contract, base_branch: str, line_ref: str, *, is_study: bool = False
) -> None:
    """Apply the orchestrator's scope admission before a capacity park."""
    common = _scope_revision(ws, f"refs/remotes/origin/{base_branch}", "HEAD")
    violations = _out_of_scope_working_tree(ws, contract, common, line_ref, is_study=is_study)
    if violations:
        raise ValueError(
            f"snapshot skipped: scope admission refused: {', '.join(violations)}; "
            "fix the out-of-scope changes before retrying"
        )


def _push_line_snapshot(
    ws: Workspace,
    line_ref: str,
    run_id: str,
    outcome: str,
    secrets: tuple[str, ...] = (),
    bot_login: str = "",
    *,
    contract: Contract,
) -> None:
    """Publish the session's final tree to the agent's line as a sealed
    snapshot commit — every terminal path, any outcome
    (docs/design/research-lines.md). The seal parents on the remote head
    when the local line ref is an ancestor of it (a park frees the slot, so
    a newer run on the same line can push while this one is parked), else
    on the local ref. Pushes with the kernel's auth or not at all, and
    retries only a push the remote refused as a moved line. Best-effort
    throughout: the notebook never changes a run's outcome."""
    if not line_ref:
        return
    sealed = "-"
    operation = "prepare"
    # A transport is a credential (GitHub) or a local path URL (the local
    # forge): a local workspace has the latter and no credential, and must
    # still seal.
    has_transport = ws.has_transport()

    def report(detail: str) -> None:
        _log_line_snapshot(operation, run_id, line_ref, has_transport, sealed, detail, secrets)

    if not has_transport or ws.dry_run:
        operation = "skip"
        report(
            "snapshot skipped: no transport" if not has_transport else "snapshot skipped: dry run"
        )
        return
    dropped: set[str] = set()
    try:
        branch = ws.git("rev-parse", f"refs/heads/{line_ref}").strip()
        seen = ws.git("rev-parse", "HEAD").strip()
        # Track untouched files against each reconciled head across retries.
        fork = _line_head(ws, line_ref, branch)
        trusted = _line_head(ws, line_ref, branch, session_commits=False)
        if fork != trusted:
            # Do not publish forbidden changes through session commit ancestry,
            # even if a subsequent commit reverted them. Seal on the known line.
            committed = ws.git(
                "log", "-m", "--format=", "--name-only", "--no-renames", "-z", f"{trusted}..{fork}"
            ).split("\0")
            validator = (
                steward_out_of_scope if line_ref.startswith("agents/steward") else out_of_scope
            )
            if validator(sorted(p for p in committed if p and not _is_line_memory(p)), contract):
                fork = trusted
        for attempt in range(3):
            parent = fork
            operation = "fetch"
            ws.fetch_origin()
            operation = "reconcile"
            remote = ws.git(
                "for-each-ref", "--format=%(objectname)", f"refs/remotes/origin/{line_ref}"
            ).strip()
            if remote and remote != fork and not _is_ancestor(ws, remote, fork):
                ws.git("merge-base", "--is-ancestor", fork, remote)
                _reconcile_with_remote(ws, fork, remote)
                fork = parent = remote
            operation = "seal"
            _restore_line_memory(ws, parent, seen=seen)
            # Filter against the actual parent, including on a moved-line retry.
            # Only the snapshot's private index is sanitized: later measurement
            # and publication steps still see the session's original files/index.
            violations = _out_of_scope_working_tree(ws, contract, parent, line_ref)
            dropped.update(violations)
            memory = tuple(p for p in LINE_MEMORY_PATHS if (Path(ws.root) / p).exists())
            snap = snapshot_tree(
                ws, parent, force=memory, author=bot_login, restore_from_base=tuple(violations)
            )
            try:
                # seal only when the tree moved past the parent; the push runs
                # either way, since a session that committed its work advanced
                # the local ref without dirtying the tree
                sealed = parent
                if snap.tree != ws.git("rev-parse", f"{parent}^{{tree}}").strip():
                    sealed = ws.git(
                        *git_identity(bot_login),
                        "commit-tree",
                        snap.tree,
                        "-p",
                        parent,
                        "-m",
                        f"line snapshot: {run_id} ({outcome})",
                    ).strip()
                ws.git("update-ref", f"refs/heads/{line_ref}", sealed)
                operation = "push"
                try:
                    ws.push(line_ref)
                except GitError as exc:
                    moved = re.search(
                        r"\[rejected\].*\((?:non-fast-forward|fetch first)\)", str(exc)
                    )
                    if not moved or attempt == 2:
                        raise
                    report(f"re-sealing on the moved line: {type(exc).__name__}: {exc}")
                    continue
                operation = "record"
                ws.git("update-ref", LINE_HEAD_REF, sealed)
                report("snapshot pushed")
                return
            finally:
                try:
                    ws.git("update-ref", "-d", snap.ref)
                except Exception:
                    operation = "cleanup"
                    raise
    except Exception as exc:
        report(f"failed: {type(exc).__name__}: {exc}")
    finally:
        if dropped:
            paths = ", ".join(repr(p) for p in sorted(dropped)[:20])[:1000]
            report(f"snapshot dropped {len(dropped)} out-of-scope paths: {paths}")


def _reconcile_with_remote(ws: Workspace, old: str, new: str) -> None:
    """The seal is built from THIS workspace, which forked the line at `old`;
    another run has since moved the line to `new`. For every path that run
    changed, take its state when this workspace left the path untouched
    since `old` (added: materialize, modified: update, deleted: remove); a
    path this run touched keeps this run's version, as the line always did.
    Without this, a seal would silently undo the other run's work on files
    this run never looked at."""
    entries = [
        e for e in ws.git("diff", "--name-status", "--no-renames", "-z", old, new).split("\0") if e
    ]
    remote_changes = list(zip(entries[0::2], entries[1::2], strict=True))
    if not remote_changes:
        return
    touched = {
        p for p in ws.git("diff", "--name-only", "-z", old).split("\0") if p
    }  # tracked paths this run changed or deleted
    touched |= {
        p for p in ws.git("ls-files", "--others", "--exclude-standard", "-z").split("\0") if p
    }  # and the files it created
    for status, path in remote_changes:
        if path in touched:
            continue
        if status.startswith("D"):
            target = Path(ws.root) / path
            if target.is_file() or target.is_symlink():
                target.unlink()
        else:
            ws.git("checkout", new, "--", path)


def _checkout_line(
    ws: Workspace, workspace: Path, agent_id: str, base_branch: str, bot_login: str = ""
) -> str:
    """Check out the agent's research line: the persistent branch
    `agents/<agent-id>`, created from the base branch when absent, with the
    base branch merged in when it exists — a conflicted merge is left in the
    tree as the session's first task. Instruction-bearing files are reset to
    the base branch's reviewed versions and the hygiene is committed (never
    left to masquerade as agent edits). Returns the line ref name; raises on
    anything unrecoverable (the caller falls back to the base branch)."""
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", agent_id):
        raise ValueError(f"agent id {agent_id!r} cannot shape a line ref")
    line = f"agents/{agent_id}"
    base_ref = f"origin/{base_branch}"
    if not ws.git("branch", "--list", "-r", f"origin/{line}").strip():
        ws.git("checkout", "-q", "-B", line, base_ref)
        ws.push(line)  # the line is durable from its first run
        ws.git("update-ref", LINE_HEAD_REF, ws.git("rev-parse", f"refs/heads/{line}").strip())
        return line
    ws.git("checkout", "-q", "-B", line, f"origin/{line}")
    conflicted = False
    try:
        ws.git(
            *git_identity(bot_login),
            "merge",
            "--no-edit",
            base_ref,
        )
    except Exception:
        conflicted = True
        log.info(
            "line %s: merging %s conflicts; left as the session's first task", line, base_branch
        )
    _reset_instruction_files(ws, workspace, base_ref)
    if not conflicted:
        ws.git("add", "-A")
        if ws.git("status", "--porcelain").strip():
            ws.git(
                *git_identity(bot_login),
                "commit",
                "-q",
                "-m",
                f"line hygiene: instruction files reset to {base_branch}",
            )
        # Run-START persistence: the branch exists on the remote from its
        # first run, and the merge-main + hygiene state survives a crashed
        # run. One slot never runs twice concurrently, so this is a fast-
        # forward. The run-END push of the sealed session tree is the next
        # phase PR (it requires all-terminal sealing; the push must publish
        # a sealed sha, never invent a commit). A conflicted merge is not
        # pushed: the conflict is session work, not line state.
        ws.push(line)
    ws.git("update-ref", LINE_HEAD_REF, ws.git("rev-parse", f"refs/heads/{line}").strip())
    return line


class ScopeHistoryError(GitError):
    """Publishing requires shared history with the fetched base."""

    def __init__(self, base_ref: str) -> None:
        branch = base_ref.removeprefix("refs/remotes/origin/")
        super().__init__(
            f"Publish refused: cannot find shared history between the candidate and {branch}; "
            "fetch the base and fold it, then submit again."
        )


def _scope_revision(ws: Workspace, base_ref: str, candidate_ref: str = "") -> str:
    """Resolve scope ancestry, refusing only absent refs or unrelated history."""
    args = (
        ("merge-base", base_ref, candidate_ref)
        if candidate_ref
        else ("rev-parse", "--verify", "-q", f"{base_ref}^{{commit}}")
    )
    try:
        revision = ws.git(*args).strip()
    except GitError as exc:
        # Both merge-base and quiet rev-parse use silent status 1 for absence.
        absent = exc.returncode == 1 and not exc.stdout.strip() and not exc.stderr.strip()
        unknown = exc.returncode == 128 and exc.stderr.startswith(
            ("fatal: Not a valid object name ", "fatal: ambiguous argument ")
        )
        if unknown and exc.stderr.startswith("fatal: ambiguous argument "):
            unknown = ": unknown revision or path not in the working tree." in exc.stderr
        if absent or unknown:
            raise ScopeHistoryError(base_ref) from exc
        raise
    if not revision:
        raise GitError(f"git {args[0]} succeeded without a revision")
    return revision


def submission_paths(
    ws: Workspace,
    base_ref: str,
    candidate_ref: str = "",
    *,
    exclude_memory: bool = False,
) -> list[str]:
    """Diff the candidate tree against its merge-base with the fetched base.

    An empty candidate_ref uses the working tree, with HEAD as its ancestry.
    """
    ensure_regular_git_dir(ws.root)
    common = _scope_revision(ws, base_ref, candidate_ref or "HEAD")
    if not candidate_ref:
        ws.git("add", "-A")
    try:
        revisions = (common, candidate_ref) if candidate_ref else ("--cached", common)
        paths = ws.git("diff", "--no-renames", "--name-only", "-z", *revisions).split("\0")
        return sorted(p for p in paths if p and not (exclude_memory and _is_line_memory(p)))
    finally:
        if not candidate_ref:
            ws.git("reset")


MAX_SIBLING_LAUNCHES = 3  # mirrors climbboard.MAX_SIBLING_LAUNCHES
MAX_SIBLING_ENDED = 5  # mirrors climbboard.MAX_ENDED_ROWS


def _sibling_launches(raw: object) -> list[dict[str, str]]:
    """A sibling's launch digest, bounded: the status branch is bot-written
    but never trusted with unbounded memory."""
    if not isinstance(raw, list):
        return []
    out: list[dict[str, str]] = []
    for item in raw[:MAX_SIBLING_LAUNCHES]:
        if not isinstance(item, dict):
            continue
        out.append(
            {
                "why": str(item.get("why", ""))[:200],
                "state": str(item.get("state", ""))[:40],
                "result": str(item.get("result", ""))[:160],
            }
        )
    return out


def _sibling_score(raw: object) -> float | None:
    """A finite number or None — a hostile value is neither shown nor trusted."""
    if isinstance(raw, bool) or not isinstance(raw, int | float):
        return None
    try:
        value = float(raw)
    except OverflowError:  # a JSON integer too large for a float
        return None
    return value if math.isfinite(value) else None


def _sibling_entries(ws: Workspace, self_agent: str) -> list[dict]:
    """The other agents' research from the research-log's status.json,
    fetched here so every caller (the fresh climb and each wake) reads the
    branch and not whatever FETCH_HEAD last pointed at. Size-checked BEFORE
    show like the report blobs, entries and fields bounded — the branch is
    bot-written but never trusted with unbounded memory. Any failure means no
    siblings known, never a crash. Recent endings ride along so later agents
    can build on finished work; an old snapshot without the new fields still
    reads (they are simply empty)."""
    try:
        if getattr(ws, "channels", None) and not ws._offered_branch(RESEARCH_LOG_BRANCH):
            return _isolated_research_read(ws, lambda reader: _sibling_entries(reader, self_agent))
        ws.fetch_branch(RESEARCH_LOG_BRANCH)
        blob = "FETCH_HEAD:climb/status.json"
        if int(ws.git("cat-file", "-s", blob).strip()) > 1_000_000:
            raise ValueError("status snapshot oversized; skipped")
        fleet = json.loads(ws.git("show", blob))
        if not isinstance(fleet, dict):
            return []
        runs = fleet.get("runs")
        entries = [
            {
                "agent": str(r.get("agent", ""))[:64],
                "run_id": str(r.get("run_id", ""))[:128],
                "state": str(r.get("state", ""))[:32],
                "phase": str(r.get("phase", ""))[:32],
                "direction": str(r.get("direction", ""))[:160],
                "hypothesis": str(r.get("hypothesis", ""))[:400],
                "pr_url": str(r.get("pr_url", ""))[:1000],
                "best_result": _sibling_score(r.get("best_result")),
                "launches": _sibling_launches(r.get("launches")),
            }
            for r in (runs[:64] if isinstance(runs, list) else [])
            if isinstance(r, dict) and r.get("agent") != self_agent
        ]
        ended = fleet.get("ended")
        for r in ended[:MAX_SIBLING_ENDED] if isinstance(ended, list) else ():
            if not isinstance(r, dict) or r.get("agent") == self_agent:
                continue
            entries.append(
                {
                    "agent": str(r.get("agent", ""))[:64],
                    "state": "ended",
                    "outcome": str(r.get("outcome", ""))[:64],
                    "hypothesis": str(r.get("hypothesis", ""))[:400],
                    "direction": "",
                    "pr_url": str(r.get("pr_url", ""))[:1000],
                    "best_result": None,
                    "launches": [],
                }
            )
        return entries
    except Exception as exc:
        log.info("no sibling snapshot for this session (%s)", exc)
        return []


def _note_new_siblings(directory: Path, record: RunRecord, entries: list[dict]) -> None:
    """Append one kernel note per LIVE sibling whose stated hypothesis is new
    or has changed. The key carries the agent and a hash of the sibling's run
    and hypothesis, so `append`'s dedup keeps an unchanged hypothesis silent,
    makes a retry idempotent, and still announces a new run that reuses an
    agent slot. Ended siblings and empty hypotheses say nothing."""
    for entry in entries:
        agent = str(entry.get("agent", ""))
        hypothesis = str(entry.get("hypothesis", ""))
        if entry.get("state") == "ended" or not agent or not hypothesis:
            continue
        identity = f"{entry.get('run_id', '')}\0{hypothesis}"
        digest = hashlib.sha256(identity.encode("utf-8")).hexdigest()[:12]
        append(
            directory,
            Message(
                0,
                "note",
                "kernel",
                thread_for(record),
                time.time(),
                f"sibling:{agent}:{digest}",
                {"text": sibling_note(agent), "quoted_text": hypothesis},
                origin=record.run_id,
            ),
        )


def _install_report_archive(workspace: Path, reports: list[tuple[str, str]]) -> None:
    """Materialize the fetched reports under the kernel-owned channel
    (`.outerloop/reports/`) so the session can read and search the full
    texts with its own tools; the brief inlines only the newest few."""
    dest = workspace / channel_dir(workspace) / "reports"
    dest.mkdir(parents=True, exist_ok=True)
    for name, text in reports:
        if Path(name).name != name:  # branch content is remote-controlled
            continue
        (dest / name).write_text(text)


def _stage_launches(record: RunRecord) -> list[dict]:
    """The persisted launch descriptors of an author-sleep stage (name +
    artifacts), tolerating a malformed entry by skipping it (the job dirs are
    keyed by name; a nameless entry has nothing to gather)."""
    raw = record.stage.get("syscall_launches", [])
    if not isinstance(raw, list):
        return []
    return [item for item in raw if isinstance(item, dict) and item.get("name")]


def _utc_date(now: float) -> str:
    from datetime import UTC, datetime

    return datetime.fromtimestamp(now, UTC).strftime("%Y-%m-%d")


def _is_git_tamper(exc: GitError) -> bool:
    """True when a GitError means the workspace's object store or refs are
    damaged or session-altered — as opposed to an ordinary git failure (a push
    conflict, a fetch outage). The guard raises its own `_altered(...)` for the
    states it models; a raw object-store error ("could not parse object", "bad
    tree object", a corrupt or unreadable pack) is the same damage reaching a
    git command in the gap between the guard's check and the command. Either
    way the wake cannot be trusted and must END, not crash."""
    msg = str(exc).lower()
    return (
        "altered by the session" in msg  # the guard's own _altered signal
        or "could not parse object" in msg
        or "bad tree object" in msg
        or "bad object" in msg
        or "unable to read tree" in msg
        or "data stream error" in msg  # inflate: a corrupt pack
        or "is corrupt" in msg  # "packed object ... is corrupt", loose too
        or ("object file" in msg and "empty" in msg)
    )


def _end_refused_wake(
    run_root: Path,
    record: RunRecord,
    exc: Exception,
    now: float,
    secrets: tuple[str, ...],
    auth: TokenProvider | None = None,
    snapshot_attempted: bool = False,
    *,
    forge: Forge | None = None,
) -> AttemptOutcome:
    """End a refused run with the reason recorded as its note.

    For an altered .git, the candidate snapshot's
    retaining ref lives inside that same, now untrusted, repository and is
    deliberately not touched: deleting it would mean writing through the
    very structure the guard refused (a symlinked refs dir carries the write
    elsewhere), and an ENDED workspace is inert — the ref keeps a commit
    alive only within a repository nothing will read again."""
    note = redact(str(exc), secrets)[:480]
    log.warning("wake refused for %s: %s", record.run_id, note)
    _best_effort(
        "ending record",
        lambda: finish_run(
            run_root,
            record,
            ABORTED,
            note,
            now,
            auth=auth,
            forge=forge,
            secrets=secrets,
            snapshot_attempted=snapshot_attempted,
        ),
        secrets,
    )
    return AttemptOutcome(run_id=record.run_id, outcome="attempt-error")


def resume_run(
    run_root: Path,
    run_id: str,
    *,
    dispatch: DispatchSettings,
    github: Forge,
    bot_auth: TokenProvider | None,
    now: float,
    secrets: tuple[str, ...] = (),
    base_branch: str = "main",
    panel_lenses: tuple[PanelLens, ...] = (),
    panel_skip: str = "",
    harness: Harness | None = None,
    spec: RoleSpec | None = None,
    study_evaluator: Any = None,
) -> AttemptOutcome:
    try:
        return _resume_run(
            run_root,
            run_id,
            dispatch=dispatch,
            github=github,
            bot_auth=bot_auth,
            now=now,
            secrets=secrets,
            base_branch=base_branch,
            panel_lenses=panel_lenses,
            panel_skip=panel_skip,
            harness=harness,
            spec=spec,
            study_evaluator=study_evaluator,
        )
    except (BenchmarkNotFoundError, TargetImageError) as exc:
        return _end_refused_wake(
            run_root, load_record(run_root, run_id), exc, now, secrets, bot_auth, forge=github
        )


def _resume_run(
    run_root: Path,
    run_id: str,
    *,
    dispatch: DispatchSettings,
    github: Forge,
    bot_auth: TokenProvider | None,
    now: float,
    secrets: tuple[str, ...] = (),
    base_branch: str = "main",
    panel_lenses: tuple[PanelLens, ...] = (),
    panel_skip: str = "",
    harness: Harness | None = None,
    spec: RoleSpec | None = None,
    study_evaluator: Any = None,
) -> AttemptOutcome:
    """Wake a parked dispatched climb and re-enter its decision WITHOUT the
    session (`orchestrator.resume_attempt`), from the record `_park_run` wrote.
    The three exits:

    * **re-park** — the wake dispatched a measure that is not done yet (the
      suite pairs an improving candidate fans out, "another round of
      experiments"): `resume_attempt` raises `RunParked`, and this re-persists
      the PARKED stage on the new afterany, keeping the same candidate
      snapshot;
    * **a negative terminal** (no-improvement / suite-regression / eval-error):
      drop the candidate snapshot and end the record;
    * **improved** — branch the SEALED `candidate_sha` (never the live tree,
      which may have drifted since the park; the diff was scope-checked so it
      carries only in-scope changes), push the measured tree, and
      open the PR. A moved base is NOT merged and re-measured here
      (docs/design/research-loop.md): a stale PR is a re-wake, not an
      orchestrator auto-merge.
    """
    run_dir = run_root / "runs" / run_id
    workspace = run_dir / "ws"
    record = load_record(run_root, run_id)
    if record.state == ENDED:
        return AttemptOutcome(run_id=run_id, outcome=record.ending, pr_url=record.pr_url)
    if panel_skip:
        record = dc_replace(record, stage={**record.stage, "panel_skip": panel_skip})
        save_record(run_root, record, now)
        append(
            run_dir,
            Message(
                0,
                "note",
                "kernel",
                thread_for(record),
                now,
                f"panel-skip:{record.inbox_seq}:{panel_skip}",
                {"text": "Panel read skipped.", "quoted_text": panel_skip},
                origin=record.run_id,
            ),
        )
    dispatch = with_seed(dispatch, run_root, record.target)
    stage = record.stage
    # Push to the CANONICAL target URL, never the workspace's remote.origin.url:
    # the session could have rewritten that config to exfil the bot token / code
    # to another remote. Passing `url` here means `Workspace.push` uses it
    # instead of reading `remote.origin.url`.
    ws = Workspace(
        root=workspace,
        auth=bot_auth,
        url=github.clone_url(record.target),
        channels=record.channels,
        self_agent=record.agent_id,
    )
    # A session reshaped .git (symlinked object store, gitdir file, FIFO) is
    # refused BEFORE anything writes through it: the exclude below opens
    # .git/info/exclude, and this hand-off check covers every kernel git call
    # until the author session resumes. The refusal ENDS
    # the parked run with the tampering as its note — the tree cannot be
    # trusted, and a record left waiting would only be re-woken into the
    # same refusal.
    try:
        handoff_git_dir(workspace)
    except GitError as exc:
        return _end_refused_wake(run_root, record, exc, now, secrets, ws.auth, forge=github)
    # Discover CURRENT policy outside the author's object store before fetching
    # any refs into it. The saved contract and dirty working tree can both be
    # stale; only the canonical base branch can authorize sharing on this wake.
    from outerloop.study import is_study_record, study_benchmark

    is_study = is_study_record(record)
    study_slug = str(stage.get("study_slug") or "study")
    policy_branch = str(stage.get("base_branch") or base_branch)
    try:
        with tempfile.TemporaryDirectory(prefix=".wake-policy-", dir=run_dir) as directory:
            policy_ws = Workspace.clone(
                github.clone_url(record.target),
                Path(directory) / "ws",
                auth=bot_auth,
                single_branch=policy_branch,
            )
            current_contract = load_contract(contract_at(policy_ws, "HEAD"), record.target)
            if is_study:
                if current_contract.study is None:
                    raise BenchmarkNotFoundError("study role is disabled in the base contract")
            else:
                current_contract.benchmark(record.benchmark)
    except GitError:
        # A deleted base ends the wake as before; transport failures stay retryable.
        refs = ws.git_network(
            "ls-remote",
            "--heads",
            ws.url or github.clone_url(record.target),
            f"refs/heads/{policy_branch}",
        )
        if not refs.strip():
            return _end_refused_wake(
                run_root,
                record,
                ScopeHistoryError(policy_branch),
                now,
                secrets,
                ws.auth,
                forge=github,
            )
        raise
    # Channels follow the current contract at once (tightening isolation must
    # not wait for the next run); verification stays what the run started with,
    # so a parked gate candidate is never re-labelled mid-flight.
    channels = current_contract.channels.model_dump(exclude_defaults=True)
    if any(
        record.channels.get(name, True) != enabled
        for name, enabled in current_contract.channels.model_dump().items()
    ):
        record = dc_replace(record, channels=channels)
        save_record(run_root, record, now)
    ws.configure_channels(channels, record.agent_id)
    # Re-establish the merge-artifact exclude on the wake too: the workspace
    # persisted across the park, but a session could have removed the exclude,
    # and this wake's changed_paths / seal run `git add -A`. Idempotent.
    _exclude_merge_artifacts(workspace)
    # Refresh origin refs on EVERY wake: the clone's refs froze at run
    # start, and this is the one credential-free freshness point — the
    # kernel fetches (from the canonical URL, never the session-writable
    # remote config), the session only ever reads local refs. `sleep`
    # thereby doubles as the author's sync primitive. Best-effort: a fetch
    # outage must not cost the wake.
    try:
        ws.fetch_origin()
    except Exception as exc:
        log.warning("wake fetch failed for %s: %s", run_id, exc)
    scope_base = f"refs/remotes/origin/{stage.get('base_branch') or base_branch}"
    try:
        pinned_tip = _scope_revision(ws, scope_base)
    except ScopeHistoryError as exc:
        # An unresolvable base cannot be scope-checked: refuse, never guess.
        return _end_refused_wake(run_root, record, exc, now, secrets, ws.auth, forge=github)

    if record.pr_url and not stage.get("phase"):
        base_branch = str(stage.get("base_branch") or base_branch)
        stage = {
            **stage,
            "phase": "author-sleep",
            "base_sha": ws.git("rev-parse", f"origin/{base_branch}").strip(),
            "candidate_sha": ws.git("rev-parse", "HEAD").strip(),
            "candidate_ref": "",
            "seed": 0,
            "suite_seed": 0,
        }
        record = dc_replace(record, stage=stage)

    if record.pr_url and stage.get("phase") == "author-sleep":
        base_branch = str(stage.get("base_branch") or base_branch)
        # base_sha is the wake-time pin; merge and inbox checks use ancestry.
        stage = {**stage, "base_sha": ws.git("rev-parse", f"origin/{base_branch}").strip()}
        record = dc_replace(record, stage=stage)

    # Two park kinds reach the wake: a CANDIDATE park (the gate's measures were
    # dispatched) and an AUTHOR-SLEEP park (the author launched work and slept —
    # research-loop-buildout.md Phase A). Both carry a sealed sha. Anything else
    # is a stray record: guard rather than crash on `git diff base ""`.
    if stage.get("phase") not in ("candidate", "author-sleep") or not stage.get("candidate_sha"):
        raise EvalError(f"resume_run: run {run_id} is not a wakeable park (stage={stage!r})")

    base_sha = str(stage["base_sha"])
    candidate_sha = str(stage["candidate_sha"])
    # v0.2.1 author-sleep parks carry no candidate_ref; the current writer uses ""
    candidate_ref = str(stage.get("candidate_ref") or "")
    issue_number = record.issue_number
    # the run's target branch rides the stage, so a wake opens its PR against
    # the branch the ORIGINAL climb selected — not the CLI's default (the wake
    # job carries no --base-branch).
    base_branch = str(stage.get("base_branch") or base_branch)

    # The contract gates scope and names the eval command, so read it from the
    # BASE commit (the tree the run started on), NOT the working tree the
    # session left dirty — a session that widened its own scope in
    # its contract must not have the wake gate on the doctored rules.
    contract_text = contract_at(ws, base_sha)
    contract = load_contract(contract_text, record.target)
    dispatch = dispatch.for_contract(contract)
    if is_study:
        if contract.study is None:
            raise BenchmarkNotFoundError("study role is disabled in the pinned contract")
        bench = study_benchmark(contract, study_slug)
    else:
        bench = contract.benchmark(record.benchmark)
    if contract.channels != current_contract.channels:
        # Keep the sealed scope, evaluation and verification rules, applying only
        # the current channels. Leave default contract bytes untouched.
        import yaml

        data = yaml.safe_load(contract_text)
        data["channels"] = current_contract.channels.model_dump(exclude_defaults=True)
        contract_text = yaml.safe_dump(data)
        contract = load_contract(contract_text, record.target)
        bench = (
            study_benchmark(contract, study_slug)
            if is_study
            else contract.benchmark(record.benchmark)
        )
    # guidance and context_feeds ride the SAME pinned base sha the contract read above used —
    # never the session's working tree
    author_guidance, panel_guidance = guidance_at(ws, base_sha, contract.guidance)
    feeds = (
        context_feeds_at(ws, base_sha, contract.study.context_feeds)
        if contract.study is not None and contract.channels.shared_reports
        else ()
    )
    config = RunConfig(
        target=record.target,
        benchmark=record.benchmark,
        agent_id=record.agent_id,
        bot_login=forge_identity(github),
        author_history=record.author_history,
    )
    eval_minutes = None if is_study else contract.benchmark(record.benchmark).eval_minutes
    # a submitted park carries the author's declared eval walltime: the
    # wake's measurer (a re-dispatch) and deadline floor honor it
    declared = int(record.stage.get("eval_minutes", 0) or 0)  # type: ignore[call-overload]
    if declared:
        eval_minutes = declared
    measurer = dispatch.measurer(
        run_dir, repo_root=workspace, eval_minutes=int(eval_minutes or 0), run_tag=run_id
    )
    try:
        measured_paths = tuple(
            submission_paths(
                ws,
                f"refs/remotes/origin/{base_branch}",
                candidate_sha,
                exclude_memory=bool(_line_ref_for(bench, config.agent_id)),
            )
        )
    except ScopeHistoryError as exc:
        return _end_refused_wake(run_root, record, exc, now, secrets, ws.auth, forge=github)
    seed = int(stage["seed"])  # type: ignore[call-overload]
    suite_seed = int(stage["suite_seed"])  # type: ignore[call-overload]
    panel_reads = int(stage.get("panel_reads", 0))  # type: ignore[call-overload]

    if stage.get("phase") == "author-sleep":
        # The author slept on launches: deliver their results and RESUME the
        # same session through the climb's resume-entry. Every exit is a park
        # (slept again, or the gate dispatched its measures -> a candidate park
        # the NEXT wake decides through the path below) or a terminal ending —
        # never a publish, so the publish tail stays candidate-only.
        return _wake_author_sleep(
            run_root=run_root,
            run_id=run_id,
            record=record,
            ws=ws,
            workspace=workspace,
            run_dir=run_dir,
            dispatch=dispatch,
            github=github,
            now=now,
            secrets=secrets,
            base_branch=base_branch,
            base_sha=base_sha,
            pinned_tip=pinned_tip,
            sleep_ref=candidate_ref,
            contract_text=contract_text,
            contract=contract,
            bench=bench,
            config=config,
            measurer=measurer,
            harness=harness,
            spec=spec,
            panel_lenses=panel_lenses,
            issue_number=issue_number,
            eval_minutes=eval_minutes,
            author_guidance=author_guidance,
            panel_guidance=panel_guidance,
            context_feeds=feeds,
            study_evaluator=study_evaluator,
        )

    # rebuild the session from what the park saved: the (redacted) write-up and
    # its real spend, so the report shows true cost/turns. It is never re-run.
    session = restore_session(stage, record.resume_session_id)
    try:
        result = resume_attempt(
            contract,
            bench,
            base_sha=base_sha,
            candidate_sha=candidate_sha,
            seed=seed,
            suite_seed=suite_seed,
            measured_paths=measured_paths,
            session=session,
            measurer=measurer,
            min_relative_improvement=config.min_relative_improvement,
        )
    except RunParked as parked:
        # another measure this wake dispatched is not done — re-park on the new
        # afterany, keeping the SAME candidate snapshot the next wake reads.
        # PROGRESS only if this wake dispatched a NEW job set (e.g. the candidate
        # resolved and the suite pairs fanned out); a blind re-park (empty
        # afterany) or the same jobs still pending is NO progress, so the stuck
        # cap must keep counting.
        if stage.get("submitted"):
            # No author was woken yet, so a SUBMITTED park's re-park (the suite
            # fanned out) still owes the author the gate+panel results and its
            # sibling launches' results — carry the submit context forward, or
            # the next wake drafts instead of waking the author and the launch
            # descriptors are lost. Commands/minutes are spent
            # history; the wake needs only names + artifacts (as persisted).
            from outerloop.syscall import Launch as _Launch
            from outerloop.syscall import SyscallRequest as _SyscallRequest

            parked.submitted = True
            parked.launches_used = int(stage.get("launches_used", 0))  # type: ignore[call-overload]
            parked.sleeps_used = int(stage.get("sleeps_used", 0))  # type: ignore[call-overload]
            parked.gpu_hours_used = float(stage.get("gpu_hours_used", 0.0))  # type: ignore[arg-type]
            parked.eval_minutes = int(stage.get("eval_minutes", 0) or 0) or None  # type: ignore[call-overload]
            parked.judged = parked.judged or _stage_judged(record)
            parked.launch_afterany = parked.launch_afterany or str(stage.get("launch_afterany", ""))
            if parked.syscall is None:
                parked.syscall = _SyscallRequest(
                    launches=tuple(
                        _Launch(
                            name=str(item.get("name", "")),
                            command="(ran)",
                            # the persisted walltime, so the re-park's deadline
                            # floor still covers the longest launch
                            minutes=int(item.get("minutes") or 1),
                            artifacts=tuple(str(a) for a in item.get("artifacts", [])),
                            array=int(item.get("array") or 1),
                            why=str(item.get("why") or ""),
                            concurrency=int(item.get("concurrency") or 0),
                        )
                        for item in _stage_launches(record)
                    ),
                    submit=True,
                    # the author's report rides every re-park: a suite fan-out
                    # must not drop what the panel and the PR read
                    report=str(stage.get("report", "")),
                )
        old_afterany = str(record.stage.get("afterany", ""))
        made_progress = bool(parked.afterany) and parked.afterany != old_afterany
        _park_run(
            run_root,
            record,
            parked,
            candidate_ref,
            eval_minutes,
            now,
            secrets,
            dispatch=dispatch,
            keep_wake_attempts=not made_progress,
            base_branch=base_branch,
            panel_reads=panel_reads,
        )
        return AttemptOutcome(run_id=run_id, outcome="parked")

    # A SUBMITTED park (the author's `submit` syscall, buildout Phase B): gate
    # and panel results go back to the AUTHOR — it revises and resubmits, runs
    # more experiments, or concludes — instead of being decided by policy here.
    # Falls back to the plain-finish behavior (negative terminal / draft PR)
    # when the session cannot be resumed.
    measure_data = {
        "baseline": result.baseline,
        "candidate": result.candidate,
        "metric": bench.metric,
        "credited": result.outcome == "improved",
        "outcome": result.outcome,
        "head_sha": candidate_sha,
        "ruler": _ruler_provenance(ws, contract, bench, candidate_sha),
    }
    image_sha256 = measured_image(str(getattr(measurer, "image", "") or ""), result.eval_files)
    if image_sha256:
        measure_data["image_sha256"] = image_sha256
    if result.outcome == "improved" and result.note:
        # resume_attempt carries the cached-baseline note here on a credit
        measure_data["baseline_note"] = result.note
    record_event(
        run_dir,
        "measure",
        measure_data,
        refs=file_refs(run_dir, *result.eval_files),
    )
    submitted_park = bool(stage.get("submitted"))
    if stage.get("panel_skip"):
        panel_lenses = ()
    author_resumable = (
        harness is not None
        and spec is not None
        and bool(record.resume_session_id or record.author_rebind_id)
        and getattr(harness, "supports_resume", True)
    )

    # the park's sibling launches are done too: settle their charge before
    # any path — publish or hand back to the author — reads the budget
    if _stage_launches(record):
        sibling_launches = _stage_syscall_launches(record)
        sibling_ids = launch_task_ids(sibling_launches, stage_launch_job_ids(record))
        sibling_elapsed = _launch_elapsed(dispatch, sibling_ids) if sibling_ids else None
        _reconcile_launch_hours(
            record, dispatch, bench.total_gpus, sibling_launches, sibling_elapsed
        )
        # the ledger's ended records for the sibling launches, whether or not
        # the author is woken: the PR's experiments table reads them (an
        # author wake that follows records nothing twice)
        _best_effort(
            "launch ledger",
            lambda: _ledger_ended(
                run_dir, record, sibling_launches, sibling_ids, dispatch, sibling_elapsed
            ),
        )

    def _wake_author(
        message: Message, judged: tuple[str, str, AttemptResult] | None = None
    ) -> AttemptOutcome:
        # resume the submitted park's author with the gate/panel feedback
        # leading its wake text; the candidate ref is this park's held snapshot
        append(run_dir, message)
        return _wake_author_sleep(
            run_root=run_root,
            run_id=run_id,
            record=record,
            ws=ws,
            workspace=workspace,
            run_dir=run_dir,
            dispatch=dispatch,
            github=github,
            now=now,
            secrets=secrets,
            base_branch=base_branch,
            base_sha=base_sha,
            pinned_tip=pinned_tip,
            sleep_ref=candidate_ref,
            contract_text=contract_text,
            contract=contract,
            bench=bench,
            config=config,
            measurer=measurer,
            harness=harness,
            spec=spec,
            panel_lenses=panel_lenses,
            issue_number=issue_number,
            eval_minutes=eval_minutes,
            judged=judged,
        )

    snapshot_attempted = result.outcome == "improved" or (
        submitted_park and result.baseline is not None and result.candidate is not None
    )
    if snapshot_attempted:
        baseline, candidate = result.baseline, result.candidate
        assert baseline is not None and candidate is not None
        _push_line_snapshot(
            ws,
            _line_ref_for(bench, config.agent_id),
            run_id,
            result.outcome,
            secrets,
            bot_login=config.bot_login,
            contract=contract,
        )
        ws.git("checkout", "-f", "--detach", candidate_sha)
        ws.git("clean", "-fd")
        from datetime import UTC as _UTC
        from datetime import datetime as _dt

        if panel_lenses:
            # A panel ERROR (a git op in build_panel_runner, not a finding)
            # must NOT abort the publish and drop the candidate snapshot —
            # the improvement is real and measured. Fail closed to DEGRADED:
            # open a DRAFT for a human, keep the candidate. (run_panel itself
            # already fails closed per-lens; this catches the git setup.)
            try:
                verdict = build_panel_runner(
                    ws,
                    run_dir,
                    base_sha,
                    panel_lenses,
                    contract_text,
                    config.target,
                    config.benchmark,
                    config.bot_login,
                    _dt.fromtimestamp(now, _UTC).strftime("%Y-%m-%d"),
                    exclude=(LINE_MEMORY_PATHS if _line_ref_for(bench, config.agent_id) else ()),
                    secrets=secrets,
                    guidance=panel_guidance,
                )(baseline, candidate, str(stage.get("report", "")))
            except Exception as exc:
                if isinstance(exc, GitError) and _is_git_tamper(exc):
                    # tamper during the panel is not a panel error to draft
                    # around — end as a refused wake.
                    return _end_refused_wake(
                        run_root,
                        record,
                        exc,
                        now,
                        secrets,
                        ws.auth,
                        snapshot_attempted=True,
                        forge=github,
                    )
                log.warning(
                    "wake panel errored for %s (%s); opening a DRAFT",
                    run_id,
                    redact(f"{type(exc).__name__}: {exc}", secrets),
                )
                verdict = PanelVerdict(
                    blocking=(),
                    transcript="panel setup failed — NOT a clean read",
                    degraded=True,
                )
            reads = panel_reads + 1
            # DEPTH AXIS (docs/design/research-loop.md): blocking findings
            # on a SUBMITTED claim go back to the AUTHOR (buildout Phase B)
            # — it revises and resubmits (a fresh seal + gate + panel), or
            # concludes. A plain finish (or an unresumable session) DRAFTs
            # the PR with the findings open for a human to triage.
            panel_message = Message(
                0,
                "panel-verdict",
                "panel",
                thread_for(record),
                now,
                f"panel:{candidate_sha}:{stage.get('sleeps_used', 0)}:{reads}",
                panel_payload(verdict, candidate_sha),
                origin=record.run_id,
            )
            append(run_dir, panel_message)
            result = dc_replace(
                result,
                panel_transcript=verdict.transcript,
                panel_rounds=reads,
                panel_blocking_open=bool(verdict.blocking),
                panel_degraded=verdict.degraded,
            )

    if submitted_park and panel_lenses and (result.baseline is None or result.candidate is None):
        append(
            run_dir,
            Message(
                0,
                "panel-verdict",
                "panel",
                thread_for(record),
                now,
                f"panel:{candidate_sha}:{stage.get('sleeps_used', 0)}:unavailable",
                panel_payload(
                    PanelVerdict(
                        blocking=(),
                        transcript="Panel unavailable: gate produced no paired numbers.",
                        degraded=True,
                    ),
                    candidate_sha,
                ),
                origin=record.run_id,
            ),
        )

    if submitted_park and not author_resumable and result.outcome != "improved":
        append(
            run_dir,
            Message(
                0,
                "gate-verdict",
                "kernel",
                thread_for(record),
                now,
                f"gate:{candidate_sha}:{stage.get('sleeps_used', 0)}",
                {
                    "text": f"Gate: {result.outcome}.",
                    "quoted_text": result.note,
                    "sealed_sha": candidate_sha,
                    "base_sha": base_sha,
                    "measurement_signature": bench.measurement_signature(),
                    "baseline": result.baseline,
                    "candidate": result.candidate,
                    "suite": [asdict(row) for row in result.suite],
                },
                origin=record.run_id,
            ),
        )
        # Only a missing resumable author turns a submitted verdict into an ending.
        result = dc_replace(result, submit_report=str(stage.get("report") or "no report was given"))
        report_path = run_dir / "report.md"
        report_path.write_text(result.report(config, redact_secrets=secrets))
        if not snapshot_attempted and not result.tree_rejected:
            _push_line_snapshot(
                ws,
                _line_ref_for(bench, config.agent_id),
                run_id,
                NEGATIVE_RESULT,
                secrets,
                bot_login=config.bot_login,
                contract=contract,
            )
        finish_run(
            run_root,
            record,
            NEGATIVE_RESULT,
            redact(result.note or result.outcome, secrets),
            now,
            forge=github,
            snapshot_attempted=True,
            secrets=secrets,
        )
        _post_issue_finished(
            github,
            config.target,
            issue_number,
            run_id,
            NEGATIVE_RESULT,
            "",
            result.report(config, redact_secrets=secrets)[:8000],
            secrets,
        )
        drop_snapshot(ws, Snapshot(commit=candidate_sha, tree="", ref=candidate_ref))
        return AttemptOutcome(
            run_id=run_id,
            outcome=NEGATIVE_RESULT,
            pr_url=record.pr_url,
            report_path=str(report_path),
        )

    if (
        submitted_park
        and author_resumable
        and result.outcome in ("no-improvement", "suite-regression", "eval-error")
    ):
        # the submitted candidate failed the gate — including an eval that
        # errored: feedback, never a silent terminal — the author decides
        # what happens next (rounds stay bounded by sleep_k)
        return _wake_author(
            Message(
                0,
                "gate-verdict",
                "kernel",
                thread_for(record),
                now,
                f"gate:{candidate_sha}:{record.stage.get('sleeps_used', 0)}",
                {
                    "text": "Your `submit` did NOT clear the gate: "
                    f"{result.outcome} "
                    f"(baseline {result.baseline}, candidate {result.candidate}).",
                    "quoted_text": result.note,
                    "sealed_sha": candidate_sha,
                    "base_sha": base_sha,
                    "measurement_signature": bench.measurement_signature(),
                    "baseline": result.baseline,
                    "candidate": result.candidate,
                    "suite": [asdict(row) for row in result.suite],
                },
                origin=record.run_id,
            ),
            # Retain the measurement base along with the candidate verdict.
            judged=(base_sha, candidate_sha, result),
        )

    if submitted_park:
        result = dc_replace(result, submit_report=str(stage.get("report") or "no report was given"))
        append(
            run_dir,
            Message(
                0,
                "gate-verdict",
                "kernel",
                thread_for(record),
                now,
                f"gate:{candidate_sha}:{stage.get('sleeps_used', 0)}",
                {
                    "text": (
                        f"Gate: {result.outcome} "
                        f"(baseline {result.baseline}, candidate {result.candidate})."
                    ),
                    "quoted_text": "",
                    "sealed_sha": candidate_sha,
                    "base_sha": base_sha,
                    "measurement_signature": bench.measurement_signature(),
                    "baseline": result.baseline,
                    "candidate": result.candidate,
                    "suite": [asdict(row) for row in result.suite],
                },
                origin=record.run_id,
            ),
        )
    outcome = _finish_attempt(
        result=result,
        ws=ws,
        workspace=workspace,
        run_root=run_root,
        run_dir=run_dir,
        run_id=run_id,
        record=record,
        config=config,
        contract=contract,
        github=github,
        now=now,
        secrets=secrets,
        base_branch=base_branch,
        base_sha=base_sha,
        issue_number=issue_number,
        line_ref=_line_ref_for(bench, config.agent_id),
        date=_utc_date(now),
        snapshot_attempted=snapshot_attempted,
        study_evaluator=study_evaluator,
    )
    saved = load_record(run_root, run_id)
    if saved.state != PARKED or saved.stage.get("candidate_ref") != candidate_ref:
        drop_snapshot(ws, Snapshot(commit=candidate_sha, tree="", ref=candidate_ref))
    return outcome


def _shelled_judge_key_path(
    *,
    backend: str,
    key_file_env: str,
    author_backend: str,
    claude_panel_path: Path,
) -> Path:
    """The ONE owner of the key-separation rules every shelled (codex, hermes)
    panel judge shares — the manual climb and the tick preflight both call it:
    the key is named explicitly, absolute (a climb runs from a flight directory,
    so a relative path can resolve to the wrong file), and neither an author
    key nor the claude panel key (a cross-provider send would leak an anthropic
    credential to another login). Returns the expanded (not resolved) path;
    callers resolve where they compare; raises ValueError on a violation."""
    raw = os.environ.get(key_file_env, "").strip()
    if not raw:
        raise ValueError(
            f"a {backend} panel lens needs {key_file_env} "
            "(role separation: the judge's own key, never the author's)"
        )
    path = Path(raw).expanduser()
    if not path.is_absolute():
        raise ValueError(f"{backend} panel key path {path} is relative; only absolute paths fly")
    for author in dict.fromkeys((author_backend, "claude", "codex", "hermes")):
        author_path = Path(resolve_author_key_file(author)).expanduser()
        if path.resolve() == author_path.resolve():
            raise ValueError(
                f"{backend} panel key file {path} is the {author} author key "
                "(role separation: the judge needs its own key)"
            )
    if path.resolve() == claude_panel_path.resolve():
        raise ValueError(
            f"{backend} panel key file {path} is the claude panel key file "
            "(an anthropic key must never reach another provider's login)"
        )
    return path


def _judge_lens_key(
    *,
    backend: str,
    key_file_env: str,
    author_backend: str,
    claude_panel_path: Path,
    image: str,
) -> str:
    """A non-claude judge lens's OWN key: the image requirement plus the
    shared separation rules above. Returns the redacted key (or "" under an
    ADC-covered deployment)."""
    if not image:
        raise ValueError(
            f"a {backend} panel lens requires --image (a shelled judge only "
            "ever runs inside the container)"
        )
    key_path = _shelled_judge_key_path(
        backend=backend,
        key_file_env=key_file_env,
        author_backend=author_backend,
        claude_panel_path=claude_panel_path,
    )
    return role_key(key_path, backend)


def _panel_lenses_from_args(
    args: Any, *, author_backend: str | None = None, author_model: str | None = None
) -> tuple[tuple[PanelLens, ...], tuple[str, ...]]:
    """Build the verification-panel lenses from the CLI args (empty `--panel`
    disables it), returning `(lenses, panel_secrets)` — the ONE owner of
    panel credentials: each backend's judge key is read only when a lens uses
    it, role separation is enforced HERE (a manual climb gets the same rule
    as the tick preflight), and every key a judge holds joins the caller's
    redaction set via `panel_secrets`. Shared by the fresh-climb and the
    `--resume` wake paths so a dispatched improvement runs the SAME panel as
    an inline one. Raises ValueError on a bad panel/backend config — a
    configured gate must never silently vanish."""
    import os

    if not args.panel.strip():
        return (), ()
    from outerloop.panel import resolve_lenses
    from outerloop.roles import reviewer_spec

    if author_backend is None:
        author_backend = getattr(args, "author_backend", "") or "claude"
    if author_model is None:
        author_model = getattr(args, "model", "") or ""
    panel_backend, panel_model = author_backend, author_model
    if getattr(args, "author_overridden", False):
        panel_backend = os.environ.get("OUTERLOOP_AUTHOR_BACKEND") or "claude"
        panel_model = fleet_author_model(panel_backend)
    parsed = resolve_lenses(args.panel, panel_backend, panel_model)
    author_credential = effective_author_credential(
        author_backend, author_model, getattr(args, "key_file", "")
    )
    author_path = author_credential.key_file
    prepared = []
    # the anthropic panel key is read only when a claude lens will use it —
    # a codex-only panel must not demand an unrelated credential
    panel_key = (
        role_key(args.panel_key_file)
        if any(b == "claude" and not split_endpoint(m)[1] for _, b, m in parsed)
        else ""
    )
    lenses = []
    secrets: list[str] = [panel_key] if panel_key else []
    hermes_repo_env = os.environ.get("REVIEW_HERMES_REPO", "").strip()
    for kind, backend, model in parsed:
        # per-backend judge keys coexist — a codex lens is never handed the
        # anthropic panel key, and role separation forbids defaulting to the
        # AUTHOR's codex key: the judge key is its own, named explicitly
        claude_panel_path = Path(args.panel_key_file or PANEL_KEY_DEFAULT).expanduser()
        _, endpoint = resolve_endpoint(model, backend)
        if endpoint:
            endpoint.validate_runtime(backend)
            if not args.image:
                raise ValueError(f"a {backend} endpoint panel lens requires --image")
            from outerloop.endpoints import validate_judge_key_file

            validate_judge_key_file(endpoint, author_path, claude_panel_path)
            lens_key = endpoint.key()
            secrets.append(lens_key)
        elif backend == "codex":
            lens_key = _judge_lens_key(
                backend="codex",
                key_file_env="OUTERLOOP_PANEL_CODEX_KEY_FILE",
                author_backend=author_backend,
                claude_panel_path=claude_panel_path,
                image=args.image,
            )
            if lens_key:
                secrets.append(lens_key)
        elif backend == "hermes":
            # hermes reads its key from its provider's env var, but the FILE
            # is resolved and separated exactly like codex's (the key still
            # lands next to the session). Separate against the active author.
            lens_key = _judge_lens_key(
                backend="hermes",
                key_file_env="OUTERLOOP_PANEL_HERMES_KEY_FILE",
                author_backend=author_backend,
                claude_panel_path=claude_panel_path,
                image=args.image,
            )
            if lens_key:
                secrets.append(lens_key)
        else:
            lens_key = panel_key
        lens_path = (
            endpoint.key_file
            if endpoint
            else Path(os.environ[f"OUTERLOOP_PANEL_{backend.upper()}_KEY_FILE"]).expanduser()
            if backend in ("codex", "hermes")
            else claude_panel_path
        )
        if lens_path.resolve() == author_path.expanduser().resolve() or (
            lens_key and lens_key == author_credential.key()
        ):
            raise ValueError(
                "a panel judge key is the effective author key "
                "(role separation: the judge needs its own key)"
            )
        prepared.append((kind, backend, model, lens_key))
    for kind, backend, model, lens_key in prepared:
        try:
            if not args.image and not seatbelt_available():
                log.warning(
                    "panel lens %s runs uncontained (no image): the judge shares "
                    "this account with the operator's keys",
                    backend,
                )
            judge = build_harness(
                lens_key,
                reviewer_spec(),
                backend=backend,
                binary=args.claude_bin if backend == "claude" else args.codex_bin,
                model=model or None,
                # ALWAYS contained: the panel runs on the climb host next to key
                # files, and a judge now holds a shell (codex `danger-full-access`),
                # so it must run inside the image. The shared resolver admits
                # only backends that can be contained here.
                container_image=args.image,
                hermes_repo=Path(hermes_repo_env) if hermes_repo_env else None,
                hermes_provider=os.environ.get("REVIEW_HERMES_PROVIDER", "openrouter"),
            )
        except (ValueError, ClaudeModelUnset) as exc:
            raise ValueError(f"panel entry {kind}:{backend}: {exc}") from exc
        lenses.append(PanelLens(kind=kind, harness=judge))
    return tuple(lenses), tuple(dict.fromkeys(secrets))


def _panel_claim_body(
    benchmark: str, baseline: float, candidate: float, report: str, experiments: str = ""
) -> str:
    """The synthetic claim the panel judges: the kernel's measured claim, the
    run's launches from the kernel's ledger, and the author's report — this
    repository's guidance travels in the judges' own prompt (run_panel's
    `guidance`), never inside this body, which every judge prompt fences as
    untrusted data. The report budget subtracts the header and the ledger
    table so the body never outgrows the cap the verify prompt fences it under."""
    header = (
        f"Automated improvement claim (pre-PR): {benchmark} "
        f"{baseline} -> {candidate}, measured by the orchestrator.\n"
        f"{experiments}\n\n"
        f"## Research report\n\n*Session prose, written before "
        f"the orchestrator measured.*\n\n"
    )
    return f"{header}{report[: max(0, MAX_CLAIM_CHARS - len(header))]}"


def build_panel_runner(
    ws: Workspace,
    run_dir: Path,
    base_sha: str,
    lenses: tuple[PanelLens, ...],
    contract_text: str,
    target: str,
    benchmark: str,
    bot_login: str,
    today: str,
    start_round: int = 0,
    exclude: tuple[str, ...] = (),
    claim_body: Callable[[float, float, str], str] | None = None,
    secrets: tuple[str, ...] = (),
    guidance: str = "",
) -> Callable[[float, float, str], PanelVerdict]:
    """The git half of the pre-PR panel: prepare the two read-only checkouts
    and the synthetic claim, then hand off to `run_panel` (which owns no git).

    Each call snapshots the CURRENT workspace tree as a detached commit and
    checks it out as `pr-head/` (sanitized — the candidate is an untrusted
    tree), next to `base/` (the trusted pre-session commit: contract and
    ruler). Worktrees are removed after the read; a fresh pair is built per
    round because the tree changes with every revision.

    `claim_body` renders the claim the panel judges from (baseline,
    candidate, report); the default is the credited improvement claim.
    `guidance` is this repository's panel guidance, read from the same ref
    as `contract_text` — carried in the judges' prompt as advisory text,
    never inside the claim body."""
    from outerloop.review_agent import sanitize_checkout

    reads = {"n": start_round}
    render_claim = claim_body or (
        lambda baseline, candidate, report: _panel_claim_body(
            benchmark,
            baseline,
            candidate,
            report,
            # the run's own launches, recorded by the kernel: the evidence a
            # composite change's component measurements must appear in
            "\n".join(experiments_section(experiments_rows(run_dir))),
        )
    )

    def runner(baseline: float, candidate: float, report: str) -> PanelVerdict:
        # a hand-off back into kernel git: the gate's dispatched jobs ran
        # since the author session ended
        handoff_git_dir(ws.root)
        # the claim is author text (the report at submit, or the session's
        # last words): redacted before any lens sees it, like the record and
        # the PR body
        report = redact(report, secrets)
        reads["n"] += 1
        panel_ws = run_dir / "panel"
        shutil.rmtree(panel_ws, ignore_errors=True)
        panel_ws.mkdir(parents=True, exist_ok=True)
        ws.git("add", "-A")
        if exclude:
            # the panel judges the CLAIM — the same tree the gate measured,
            # which excludes line memory (docs/design/research-lines.md)
            ws.git("rm", "--cached", "-r", "-q", "--ignore-unmatch", "--", *exclude)
        tree = ws.git("write-tree").strip()
        ws.git("reset")
        snapshot = ws.git(
            *git_identity(bot_login),
            "commit-tree",
            tree,
            "-p",
            base_sha,
            "-m",
            "panel snapshot (never pushed)",
        ).strip()
        try:
            ws.git("worktree", "add", "--detach", str(panel_ws / "base"), base_sha)
            ws.git("worktree", "add", "--detach", str(panel_ws / "pr-head"), snapshot)
            _renamed, failed = sanitize_checkout(panel_ws / "pr-head")
            if failed:
                # fail closed for the read, loudly in the transcript: an
                # unsanitizable tree is never judged, and never certified
                return PanelVerdict(
                    blocking=(),
                    transcript=(
                        f"**Verification round {reads['n']}**\n- panel skipped: "
                        f"the candidate tree could not be sanitized "
                        f"({failed} instruction file(s) left) — NOT a clean read"
                    ),
                    degraded=True,
                )
            claim = PullRequest(
                repo=target,
                number=0,
                title=f"[agent] {benchmark}: {_title_pair(baseline, candidate)}",
                body=render_claim(baseline, candidate, report),
                # base..snapshot, never base..worktree: the snapshot commit
                # includes newly ADDED files, which a working-tree diff omits.
                # Excluded (line-memory) paths are excluded from the diff too:
                # the snapshot dropped them, so against a line-tip base they
                # would read as deletions the author never made
                diff=ws.git(
                    "diff",
                    f"{base_sha}..{snapshot}",
                    *(["--", ".", *(f":(exclude){p}" for p in exclude)] if exclude else []),
                ),
                author=bot_login,
            )
            # judge sessions run in worktrees of this repo: the git calls
            # after them re-check
            forget_filter_overrides(ws.root)
            return run_panel(
                lenses, panel_ws, claim, contract_text, today, reads["n"], guidance=guidance
            )
        finally:
            for name in ("base", "pr-head"):
                _best_effort(
                    "panel worktree cleanup",
                    partial(ws.git, "worktree", "remove", "--force", str(panel_ws / name)),
                )
            _best_effort("panel dir removal", lambda: shutil.rmtree(panel_ws, ignore_errors=True))
            _best_effort("panel worktree prune", lambda: ws.git("worktree", "prune"))

    return runner


def _finish_attempt(
    *,
    result: AttemptResult,
    ws: Workspace,
    workspace: Path,
    run_root: Path,
    run_dir: Path,
    run_id: str,
    record: RunRecord,
    config: RunConfig,
    contract: Contract,
    github: Forge,
    now: float,
    secrets: tuple[str, ...],
    base_branch: str,
    base_sha: str,
    issue_number: int,
    line_ref: str,
    date: str,
    snapshot_attempted: bool = False,
    study_evaluator: Any = None,
) -> AttemptOutcome:
    """Finish an unsubmitted stop, or publish a credited sealed tree."""
    latest = load_record(run_root, run_id)
    meter = {
        k: v
        for k, v in latest.stage.items()
        if k in ("launches_used", "sleeps_used", "gpu_hours_used")
    }
    record = dc_replace(record, stage={**_message_stage(run_root, record), **meter})
    if result.outcome in ("improved", "studied"):
        return publish(
            result=result,
            ws=ws,
            workspace=workspace,
            run_root=run_root,
            run_dir=run_dir,
            run_id=run_id,
            record=record,
            config=config,
            contract=contract,
            github=github,
            now=now,
            secrets=secrets,
            base_branch=base_branch,
            base_sha=base_sha,
            issue_number=issue_number,
            line_ref=line_ref,
            date=date,
            snapshot_attempted=snapshot_attempted,
            study_evaluator=study_evaluator,
        )
    report_path = run_dir / "report.md"
    report_path.write_text(result.report(config, redact_secrets=secrets))
    if not snapshot_attempted and not result.tree_rejected:
        _push_line_snapshot(
            ws,
            line_ref,
            run_id,
            result.outcome,
            secrets,
            bot_login=config.bot_login,
            contract=contract,
        )
    if record.pr_url:
        final = dc_replace(_clear_stage(record, run_root), state=PARKED)
        _best_effort("final record", lambda: save_record(run_root, final, now), secrets)
    else:
        _best_effort(
            "final record",
            lambda: finish_run(
                run_root,
                record,
                _ENDINGS_BY_OUTCOME[result.outcome],
                redact(result.note, secrets),
                now,
                forge=github,
                snapshot_attempted=True,
                secrets=secrets,
            ),
            secrets,
        )
    if result.outcome == "session-outage":
        _best_effort(
            "outage stamp",
            lambda: stamp_outage(run_root, redact(result.note, secrets)[:300], now),
            secrets,
        )
    _post_issue_finished(
        github,
        config.target,
        issue_number,
        run_id,
        result.outcome,
        record.pr_url,
        result.report(config, redact_secrets=secrets)[:8000],
        secrets,
        outage_release=(result.outcome == "session-outage"),
    )
    return AttemptOutcome(
        run_id=run_id, outcome=result.outcome, pr_url=record.pr_url, report_path=str(report_path)
    )


def _ledger_comparison(
    github: Forge,
    bench: Any,
    candidate: float,
    target: str,
) -> tuple[Any, str]:
    """Explain the confirmed prior and its cross-seed floor without mutating it."""
    prior = display_leader(github, target).get(bench.name)
    floor_note = ""
    beats_prior = prior is not None and (
        candidate > prior.best if bench.direction == "max" else candidate < prior.best
    )
    if (
        prior is not None
        and beats_prior
        and not clears_min_delta(
            prior.best, candidate, bench.direction, bench.min_delta, bench.min_delta_rel
        )
    ):
        # named on the thread, like the climb's ending note — a silently
        # unchanged ledger row reads as a bug
        floor = benchmark_floor(prior.best, bench.min_delta, bench.min_delta_rel)
        where = (
            f"the cross-seed noise floor ({fmt_metric(floor, bench.display_digits)})"
            if floor > 0
            else f"a usable baseline (recorded best {prior.best})"
        )
        floor_note = (
            f" — within {where} of the recorded best {prior.best}, so the ledger row is unchanged"
        )
    return prior, floor_note


def _measured_note(
    bench: Any, candidate: float, candidate_sha: str, provenance: str = "measured"
) -> str:
    """The number, named by the sealed tree and its verification mode."""
    if provenance == "self_reported":
        return (
            f"**Self-reported (`self_reported`): `{bench.metric}` = "
            f"{fmt_metric(candidate, bench.display_digits)}** "
            f"(sealed `{candidate_sha[:12]}`; no evaluation or panel)."
        )
    return (
        f"**Re-measured after this change: `{bench.metric}` = "
        f"{fmt_metric(candidate, bench.display_digits)}** (sealed `{candidate_sha[:12]}`)."
    )


def _publish_signature(bench: Any) -> tuple:
    """A benchmark's measurement signature for the publish-time check. A run
    keeps the verification mode it started with, so a mode change alone is
    not a measurement change."""
    return bench.model_copy(update={"verification": "gate"}).measurement_signature()


def _measured_note_on_thread(github: Forge, target: str, number: int, sha: str) -> bool:
    """Whether this sealed tree's measured note is already on the PR thread —
    a retry after the record write that follows the comment failed."""
    try:
        comments = github.list_comments(target, number)
    except Exception as exc:
        log.warning("measured-note lookup failed for %s#%s: %s", target, number, exc)
        return False  # posting twice beats never posting
    # self-reported notes extend the parenthesis ("; no evaluation or panel")
    tag = f"(sealed `{sha[:12]}`"
    return any(
        str(c.get("body", "")).lstrip().startswith(REPLY_MARKER) and tag in str(c.get("body", ""))
        for c in comments
    )


def publish(
    *,
    result: AttemptResult,
    ws: Workspace,
    workspace: Path,
    run_root: Path,
    run_dir: Path,
    run_id: str,
    record: RunRecord,
    config: RunConfig,
    contract: Contract,
    github: Forge,
    now: float,
    secrets: tuple[str, ...],
    base_branch: str,
    base_sha: str,
    issue_number: int,
    line_ref: str,
    date: str,
    snapshot_attempted: bool = False,
    study_evaluator: Any = None,
) -> AttemptOutcome:
    """Publish a credited sealed tree: open a PR or fast-forward its head."""
    latest = load_record(run_root, run_id)
    if latest.state == ENDED or end_requested(run_root, run_id):
        return AttemptOutcome(run_id=run_id, outcome="publish-refused", pr_url=latest.pr_url)
    meter = {
        k: v
        for k, v in latest.stage.items()
        if k in ("launches_used", "sleeps_used", "gpu_hours_used")
    }
    record = dc_replace(record, stage={**_message_stage(run_root, record), **meter})
    if result.provenance == "self_reported":
        record = dc_replace(
            record, claimed_value=result.candidate, claimed_baseline=result.baseline
        )
        save_record(run_root, record, now)
    report = result.report(config, redact_secrets=secrets)
    record = dc_replace(
        record,
        stage={
            **record.stage,
            # a report without a Hypothesis section keeps the direction on record
            "hypothesis": report_hypothesis(redact(result.submit_report, secrets))
            or str(record.stage.get("hypothesis") or ""),
        },
    )
    report_path = run_dir / "report.md"
    wrote_report = _best_effort("run report", lambda: report_path.write_text(report), secrets)

    # Research lines: seal the notebook NOW, while the tree is still the
    # session's final tree — the publish below force-checkouts the sealed
    # candidate and cleans untracked files, which would drop the agent's
    # memory (it is excluded from measurable seals by design). The label is
    # the GATE outcome, correct at this moment; a publish failure appends a
    # publish-error snapshot at the tail.
    if not snapshot_attempted:
        _push_line_snapshot(
            ws,
            line_ref,
            run_id,
            result.outcome,
            secrets,
            bot_login=config.bot_login,
            contract=contract,
        )

    record = dc_replace(
        record, stage={**record.stage, "base_sha": base_sha, "base_branch": base_branch}
    )
    from outerloop.study import is_study_record

    if is_study_record(record):
        return _publish_study(
            result=result,
            ws=ws,
            workspace=workspace,
            run_root=run_root,
            run_dir=run_dir,
            run_id=run_id,
            record=record,
            config=config,
            contract=contract,
            github=github,
            now=now,
            secrets=secrets,
            base_branch=base_branch,
            base_sha=base_sha,
            issue_number=issue_number,
            date=date,
            report_path=report_path,
            wrote_report=wrote_report,
            study_evaluator=study_evaluator,
        )
    try:
        bench = contract.benchmark(config.benchmark)
    except BenchmarkNotFoundError as exc:
        return _end_refused_wake(
            run_root,
            record,
            exc,
            now,
            secrets,
            ws.auth,
            snapshot_attempted=True,
            forge=github,
        )

    def refuse(
        text: str, head: str = "", *, moved: bool = False, quoted_text: str = ""
    ) -> AttemptOutcome:
        record_event(
            run_dir,
            "syscall.decision",
            {"verb": "submit", "outcome": "refused", "reason": redact(text, secrets)},
        )
        append(
            run_dir,
            Message(
                0,
                "base-moved" if moved else "note",
                "git" if moved else "kernel",
                thread_for(record),
                now,
                f"publish-refused:{result.candidate_sha}:{head}:{text}",
                {
                    "text": text,
                    "quoted_text": quoted_text,
                    "pr_head": head,
                    "sealed_sha": result.candidate_sha,
                },
                origin="" if moved else record.run_id,
            ),
        )
        final = dc_replace(record, auto_blessed_head="")
        if record.pr_url:
            final = dc_replace(_clear_stage(final, run_root), state=PARKED)
        elif result.session is not None and result.session.session_id:
            ref = f"refs/dispatch/publish-{run_id}-{result.candidate_sha}"
            ws.git("update-ref", ref, result.candidate_sha)
            _park_run(
                run_root,
                final,
                RunParked(
                    phase="author-sleep",
                    afterany="",
                    base_sha=base_sha,
                    seed=result.run_seed,
                    suite_seed=result.suite_seed,
                    candidate_sha=result.candidate_sha,
                    session=result.session,
                    syscall=SyscallRequest(launches=()),
                    launches_used=int(str(record.stage.get("launches_used", 0))),
                    sleeps_used=int(str(record.stage.get("sleeps_used", 0))),
                    gpu_hours_used=float(str(record.stage.get("gpu_hours_used", 0))),
                ),
                ref,
                bench.eval_minutes,
                now,
                secrets,
                base_branch=base_branch,
            )
            return AttemptOutcome(run_id=run_id, outcome="publish-refused")
        save_record(run_root, final, now)
        return AttemptOutcome(run_id=run_id, outcome="publish-refused", pr_url=record.pr_url)

    if record.pr_url and result.candidate is not None:
        number = int(record.pr_url.rstrip("/").split("/")[-1])
        if not _measured_note_on_thread(github, record.target, number, result.candidate_sha):
            note = _measured_note(bench, result.candidate, result.candidate_sha, result.provenance)
            prior = display_leader(github, config.target).get(bench.name)
            if prior is not None and (
                result.candidate < prior.best
                if bench.direction == "max"
                else result.candidate > prior.best
            ):
                note += " Worse than the previous number; the ledger row is unchanged."
            github.comment(record.target, number, f"{REPLY_MARKER}\n{note}")

    if not result.measured_paths:
        return refuse(
            "Publish refused: no code change; metric noise. Submit a code change or use `stop`."
        )

    try:
        ws.fetch_origin()
        pinned = load_contract(contract_at(ws, base_sha), config.target)
        pinned_bench = pinned.benchmark(config.benchmark)
        current = load_contract(contract_at(ws, f"origin/{base_branch}"), config.target)
        if bench.name not in [b.name for b in current.benchmarks]:
            return refuse("Publish refused: the base contract's measurement signature changed.")
        current_bench = current.benchmark(bench.name)

        if (
            current.environment != pinned.environment
            or _publish_signature(current_bench) != _publish_signature(pinned_bench)
            or _publish_signature(pinned_bench) != _publish_signature(bench)
        ):
            return refuse("Publish refused: the base contract's measurement signature changed.")
    except BenchmarkNotFoundError as exc:
        return _end_refused_wake(
            run_root,
            record,
            exc,
            now,
            secrets,
            ws.auth,
            snapshot_attempted=True,
            forge=github,
        )
    except Exception as exc:
        return refuse(
            "Publish refused: cannot confirm the base contract.",
            quoted_text=redact(str(exc), secrets),
        )

    if record.pr_url:
        number = int(record.pr_url.rstrip("/").split("/")[-1])
        pr = github.get_pull_request(record.target, number)
        if pr.get("state") == "closed" or pr.get("merged"):
            return refuse("Publish refused: the PR is closed.")
        fresh_base = _rev(ws, f"origin/{base_branch}")
        if fresh_base != base_sha or not _is_ancestor(ws, base_sha, result.candidate_sha):
            return refuse(
                f"Publish refused: sealed commit {result.candidate_sha} must contain "
                f"pinned base {base_sha}, and current base is {fresh_base}.",
                moved=True,
            )
        try:
            disarmed = github.disable_auto_merge(record.target, number)
        except Exception:
            disarmed = False
        if not disarmed:
            return refuse("Publish refused: auto-merge could not be confirmed disarmed.")
        record = dc_replace(record, stage={**record.stage, "auto_merge_armed": {}})
        head = str((pr.get("head") or {}).get("sha", ""))
        branch = str((pr.get("head") or {}).get("ref", ""))
        journal = record.stage.get("publish", {})
        landed = (
            isinstance(journal, dict)
            and journal.get("sealed_sha") == result.candidate_sha
            and journal.get("head") == head
        )
        # Decided once and journaled: a retried code publish finds its own pushed
        # tree at the head and must not be mistaken for a report-only update.
        report_only = (
            bool(journal.get("report_only"))
            if landed and isinstance(journal, dict)
            else bool(
                head
                and not any(
                    p and not (line_ref and _is_line_memory(p))
                    for p in ws.git("diff", "--name-only", "-z", head, result.candidate_sha).split(
                        "\0"
                    )
                )
            )
        )
        assert result.candidate is not None
        if landed:
            assert isinstance(journal, dict)
            pushed_sha = str(journal.get("pushed_sha", result.candidate_sha))
            prior = display_leader(github, config.target).get(bench.name)
            floor_note = str(journal.get("floor_note", ""))
            # Bless the published commit even if a retry resumed on the candidate.
            ws.git("checkout", "-f", "-B", branch, pushed_sha)
            ws.git("clean", "-fd")
        else:
            if report_only:
                pushed_sha = head
            else:
                if not head or not _is_ancestor(ws, head, result.candidate_sha):
                    return refuse(
                        f"Publish refused: PR head {head} is not contained in "
                        f"sealed commit {result.candidate_sha}.",
                        head,
                        moved=True,
                    )
                assert result.candidate is not None
                title = (result.submit_report or "").splitlines()
                summary = redact(title[0].strip(), secrets) if title else ""
                try:
                    common = ws.git("merge-base", base_sha, head).strip()
                except Exception as exc:
                    return refuse(
                        "Publish refused: cannot confirm PR base ancestry.",
                        quoted_text=redact(str(exc), secrets),
                    )
                parents = ["-p", head]
                if common != base_sha:
                    parents += ["-p", base_sha]
                pushed_sha = ws.git(
                    *git_identity(config.bot_login),
                    "commit-tree",
                    ws.git("rev-parse", f"{result.candidate_sha}^{{tree}}").strip(),
                    *parents,
                    "-m",
                    f"agent: {summary or 'submitted change'} "
                    f"({bench.metric}={fmt_metric(result.candidate, bench.display_digits)})",
                ).strip()
            ws.git("checkout", "-f", "-B", branch, pushed_sha)
            ws.git("clean", "-fd")
            prior, floor_note = _ledger_comparison(github, bench, result.candidate, config.target)
            pushed_head = ws.git("rev-parse", "HEAD").strip()
            record = dc_replace(
                record,
                auto_blessed_head="",
                stage={
                    **record.stage,
                    "publish": {
                        "sealed_sha": result.candidate_sha,
                        "pushed_sha": pushed_sha,
                        "panel_skip": record.stage.get("panel_skip", ""),
                        "head": pushed_head,
                        "prior_best": prior.best if prior else None,
                        "floor_note": floor_note,
                        "report_only": report_only,
                    },
                },
            )
            save_record(run_root, record, now)
            if not report_only:
                try:
                    ws.push(branch)
                except GitError:
                    latest_pr = github.get_pull_request(record.target, number)
                    moved = str((latest_pr.get("head") or {}).get("sha", ""))
                    return refuse(
                        f"Publish refused: fast-forward push failed; PR head is {moved}.",
                        moved,
                        moved=True,
                    )
        # Same code, new report: if this kernel already recorded a measurement for
        # the head, it stands, so re-submitting cannot fish for a luckier number.
        # A head published before the ledger gets its one measurement here.
        measured_before = report_only and record.auto_publish_head == pushed_sha
        if not measured_before:
            record = queue_pending(
                run_root,
                record,
                github,
                measurement_pending(
                    ws,
                    contract,
                    bench,
                    record,
                    result.baseline if result.baseline is not None else result.candidate,
                    result.candidate,
                    result.run_seed,
                    result.candidate_sha,
                    number,
                    pushed_sha,
                    date,
                    kind="RESET" if record.agent_id.startswith("steward") else "SOLVER",
                    provenance=result.provenance,
                ),
                contract,
                now,
            )
        worse = prior is not None and (
            result.candidate < prior.best
            if bench.direction == "max"
            else result.candidate > prior.best
        )
        if measured_before:
            note = (
                f"Report updated; the code is unchanged at `{pushed_sha}`, "
                "so the recorded measurement stands."
            )
        else:
            note = _measured_note(bench, result.candidate, result.candidate_sha, result.provenance)
            note = note.removesuffix(".") + f", pushed as `{pushed_sha}`."
            note += (
                " Worse than the previous number; the ledger row is unchanged."
                if worse
                else floor_note
            )
        panel_skip = str(
            (
                journal.get("panel_skip")
                if landed and isinstance(journal, dict)
                else record.stage.get("panel_skip")
            )
            or ""
        )
        if result.provenance == "self_reported":
            note = (
                f"Self-reported candidate: {result.candidate}; "
                f"self-reported baseline: {result.baseline}. "
                "No evaluation or panel ran (self_reported)."
            )
        if panel_skip:
            note += f"\n\npanel read skipped: {panel_skip}"
        if not measured_before:
            github.update_candidate_row(
                record.target, number, result.candidate, digits=bench.display_digits
            )
        blessed_head, bless_reason = _bless_decision(
            ws,
            result,
            contract,
            base_branch,
            base_sha,
            secrets,
            panel_skip=panel_skip,
            github=github,
            target=config.target,
        )
        if (
            pr.get("draft")
            and result.panel_rounds > 0
            and not (panel_skip or result.panel_blocking_open or result.panel_degraded)
        ):
            _best_effort(
                "mark PR ready for review",
                lambda: github.mark_ready_for_review(record.target, number, pushed_sha),
                secrets,
            )
        panel_section = (
            "\n\n## Pre-PR verification\n\n"
            + redact(result.panel_transcript[:MAX_REPORT_BODY], secrets)
            if result.panel_transcript
            else ""
        )
        # a failed body edit is a log line; the record below holds the decision
        _best_effort(
            "submit addendum",
            lambda: github.append_pull_body(
                record.target,
                number,
                f"---\n**Edit ({date}, submit):** {note}\n\n"
                f"{progress_link(config.target, github)}\n\n"
                f"{redact(result.submit_report or 'no report was given', secrets)}"
                f"{panel_section}\n\n"
                f"{_self_merge_line(blessed_head, bless_reason)}",
            ),
            secrets,
        )
        save_record(
            run_root,
            dc_replace(
                _clear_stage(record, run_root),
                state=PARKED,
                auto_blessed_head=blessed_head,
                auto_bless_reason=bless_reason,
                auto_bless_reason_kind="base_moved"
                if bless_reason.startswith("base moved:")
                else "other",
                auto_bless_base=base_sha,
                auto_publish_head=pushed_sha,
                resume_session_id=result.session.session_id
                if result.session
                else record.resume_session_id,
            ),
            now,
        )
        return AttemptOutcome(
            run_id=run_id, outcome="improved", pr_url=record.pr_url, report_path=str(report_path)
        )

    pr_url = ""
    outcome_name = result.outcome
    branch = ""
    pushed = False
    try:
        # Publish the SEALED candidate sha — never the live tree, which
        # may have drifted since the snapshot (eval caches, stray writes);
        # the sha is exactly the measured, scope-checked content. A base
        # branch that moved during the climb is NOT merged and re-measured
        # here: a stale PR is review's to handle (research-loop.md).
        branch = f"{config.branch_prefix}/{run_id}"
        if result.baseline is None or result.candidate is None or not result.candidate_sha:
            raise EvalError("improved result missing measurements or the sealed sha")
        bench = contract.benchmark(config.benchmark)
        baseline, candidate = result.baseline, result.candidate
        # IDEMPOTENCY: a wake may have opened the PR and died before
        # recording it (the run stays PARKED and is woken again). If a PR
        # is already open for this head->base, reconcile to it — never
        # re-push (non-fast-forward) or open a duplicate; a lookup failure
        # just falls through to the normal publish.
        existing: dict[str, object] | None = None
        try:
            existing = github.find_open_pull_for_head(config.target, branch, base_branch)
        except Exception as exc:
            log.warning(
                "idempotency PR lookup failed for %s: %s",
                run_id,
                redact(f"{type(exc).__name__}: {exc}", secrets),
            )
        if existing:
            pr_url = str(existing.get("html_url", ""))
            draft = (
                bool(existing.get("draft")) or result.panel_blocking_open or result.panel_degraded
            )
            log.info("run %s: PR %s already open; reconciling the record", run_id, pr_url)
            # the workspace goes on the branch a later follow-up expects
            ws.git("checkout", "-f", "-B", branch, result.candidate_sha)
        else:
            # blocking findings open at the panel, or a degraded final
            # read: visible, plainly not merge-ready
            draft = result.panel_blocking_open or result.panel_degraded
            # FORCE-checkout: the workspace still holds the session's dirty
            # tree. The snapshot commit is anchored by the new branch (the
            # dropped dispatch ref left it unreferenced; nothing pruned it in
            # this process). clean -fd drops post-snapshot cruft so the
            # pushed tree is exactly candidate_sha.
            ws.git("checkout", "-f", "-B", branch, result.candidate_sha)
            ws.git("clean", "-fd")
            ws.push(branch)
            pushed = True
            body = pr_body(
                result,
                config,
                redact_secrets=secrets,
                display_digits=bench.display_digits,
                experiments=experiments_rows(run_dir),
                base_sha=base_sha,
                tool_calls=tool_call_counts(run_dir),
                metric=bench.metric,
                measured_values=measure_values(run_dir),
            )
            body += f"\n\n{progress_link(config.target, github)}\n"
            if issue_number:
                body = f"Addresses #{issue_number}.\n\n{body}"
            pr_url = github.create_pull(
                config.target,
                # short precision in the title; full precision lives in the
                # PR body table and the ledger
                title=f"[agent] {config.benchmark}: {_title_pair(baseline, candidate)}"
                + (" (self-reported)" if result.provenance == "self_reported" else ""),
                head=branch,
                base=base_branch,
                body=body,
                # blocking findings open at the panel, or a degraded final
                # read: visible, plainly not merge-ready
                draft=draft,
            )
        record_event(run_dir, "pr.open", {"url": pr_url, "head_sha": result.candidate_sha})
        # Arm auto-merge, best-effort, and ONLY when branch protection
        # requires a human review — the guard keeps bot-never-merges
        # enforced in code, not in per-repo config. Never arm a draft,
        # and never arm a claim whose base has moved (_arm_unless_base_moved).
        pr_number = pr_url.rstrip("/").rsplit("/", 1)[-1]
        if pr_number.isdigit():
            published_head = (
                str(
                    (github.get_pull_request(config.target, int(pr_number)).get("head") or {}).get(
                        "sha", ""
                    )
                )
                if existing
                else ""
            ) or ws.git("rev-parse", "HEAD").strip()
            record = queue_pending(
                run_root,
                dc_replace(record, pr_url=pr_url),
                github,
                measurement_pending(
                    ws,
                    contract,
                    bench,
                    record,
                    baseline,
                    candidate,
                    result.run_seed,
                    result.candidate_sha,
                    int(pr_number),
                    published_head,
                    date,
                    kind="RESET" if record.agent_id.startswith("steward") else "SOLVER",
                    provenance=result.provenance,
                ),
                contract,
                now,
            )
        armed = False
        if pr_number.isdigit() and not draft and result.provenance != "self_reported":
            armed = _arm_unless_base_moved(
                github,
                ws,
                config.target,
                pr_number,
                base_branch,
                base_sha,
                secrets,
                merge_mode=getattr(contract, "merge", "manual"),
            )
        blessed_head, bless_reason = _bless_decision(
            ws,
            result,
            contract,
            base_branch,
            base_sha,
            secrets,
            github=github,
            target=config.target,
        )
        if pr_number.isdigit():
            # the PR exists by now; a failed body edit is a log line, not an
            # aborted run
            _best_effort(
                "self-merge addendum",
                lambda: github.append_pull_body(
                    config.target,
                    int(pr_number),
                    f"---\n**Edit ({date}, publish):**\n\n"
                    f"{_self_merge_line(blessed_head, bless_reason)}",
                ),
                secrets,
            )
        stage = {**record.stage, "review_topup": True}
        if armed:
            # who armed auto-merge is read from the record, not GitHub's
            # `enabled_by` (personal mode shares the person's login)
            stage["auto_merge_armed"] = {"pr": int(pr_number)}
        final = RunRecord(
            **{
                **record.__dict__,
                "state": PARKED,
                "pr_url": pr_url,
                "stage": stage,
                "auto_blessed_head": blessed_head,
                "auto_bless_reason": bless_reason,
                "auto_bless_reason_kind": "base_moved"
                if bless_reason.startswith("base moved:")
                else "other",
                "auto_bless_base": base_sha,
                "auto_publish_head": published_head,
                "resume_session_id": result.session.session_id if result.session else "",
                "ending_note": pr_url,
            }
        )
    except Exception as exc:
        if isinstance(exc, GitError) and _is_git_tamper(exc):
            return _end_refused_wake(
                run_root,
                record,
                exc,
                now,
                secrets,
                ws.auth,
                snapshot_attempted=True,
                forge=github,
            )
        log.warning(
            "publish failed for %s: %s",
            run_id,
            redact(f"{type(exc).__name__}: {exc}", secrets),
        )
        # Never delete the remote branch: an exception from create_pull
        # does not prove no PR exists (a 422-already-exists or a timeout
        # after a successful POST both land here), and deleting the ref
        # would close such a PR and discard the only pushed copy. Leave
        # it and record it; a sweeper can reap confirmed orphans later.
        outcome_name = "publish-error"
        final = RunRecord(
            **{
                **record.__dict__,
                "state": ENDED,
                "ending": ABORTED,
                "ending_note": (
                    (f"branch left on remote: {branch}; " if pushed else "")
                    + redact(f"{type(exc).__name__}: {exc}", secrets)[:480]
                ),
            }
        )
    # a resumed run's park bookkeeping never rides into review or an ending
    final = _clear_stage(final, run_root)
    if not _best_effort(
        "final record",
        lambda: (
            finish_run(
                run_root,
                final,
                final.ending,
                final.ending_note,
                now,
                forge=github,
                snapshot_attempted=True,
                secrets=secrets,
            )
            if final.state == ENDED
            else save_record(run_root, final, now)
        ),
        secrets,
    ):
        # The on-disk record still says `running`, so automated
        # follow-up servicing will not track this run — and if a PR was
        # opened, its humans are the only ones who can act. Say so WHERE
        # they are looking: GitHub is the one store still writable when the
        # local disk is gone.
        pr_number = pr_url.rstrip("/").rsplit("/", 1)[-1] if pr_url else ""
        if pr_number.isdigit():
            _best_effort(
                "pr state warning",
                lambda: github.comment(
                    config.target,
                    int(pr_number),
                    f"State record for run `{run_id}` could not be saved; "
                    f"automated follow-up servicing is offline for this run. "
                    f"A maintainer owns any follow-ups on this PR.",
                ),
                secrets,
            )
    if issue_number:
        _post_issue_finished(
            github,
            config.target,
            issue_number,
            run_id,
            outcome_name,
            pr_url,
            redact(result.report(config, redact_secrets=secrets), secrets)[:8000],
            secrets,
        )
    if outcome_name != result.outcome:
        # the publish failed after the gate credited the tree: the improved
        # snapshot above stands (the measurement was real); a second seal
        # records how the run ended
        _push_line_snapshot(
            ws,
            line_ref,
            run_id,
            outcome_name,
            secrets,
            bot_login=config.bot_login,
            contract=contract,
        )
    log.info("run %s: %s %s", run_id, outcome_name, pr_url)
    return AttemptOutcome(
        run_id=run_id,
        outcome=outcome_name,
        pr_url=pr_url,
        report_path=str(report_path) if wrote_report else "",
    )


def _publish_study(
    *,
    result: AttemptResult,
    ws: Workspace,
    workspace: Path,
    run_root: Path,
    run_dir: Path,
    run_id: str,
    record: RunRecord,
    config: RunConfig,
    contract: Contract,
    github: Forge,
    now: float,
    secrets: tuple[str, ...],
    base_branch: str,
    base_sha: str,
    issue_number: int,
    date: str,
    report_path: Path,
    wrote_report: bool,
    study_evaluator: Any = None,
) -> AttemptOutcome:
    """Publish a report-gated study commit: open or update a manual-merge PR.

    HARD INVARIANT: never arms GitHub auto-merge and always leaves
    `auto_blessed_head=""`, even when `contract.merge == "auto"`.
    """
    from outerloop.orchestrator import study_out_of_scope
    from outerloop.study import (
        missing_required_files,
        resolve_required_files,
        run_study_gate,
        study_pr_body,
    )

    study_slug = str(record.stage.get("study_slug") or "study")

    def refuse(
        text: str, head: str = "", *, moved: bool = False, quoted_text: str = ""
    ) -> AttemptOutcome:
        safe_text = redact(text, secrets)
        safe_quoted = redact(quoted_text, secrets)
        record_event(
            run_dir,
            "syscall.decision",
            {"verb": "submit", "outcome": "refused", "reason": safe_text},
        )
        append(
            run_dir,
            Message(
                0,
                "base-moved" if moved else "note",
                "git" if moved else "kernel",
                thread_for(record),
                now,
                f"publish-refused:{result.candidate_sha}:{head}:{safe_text}",
                {
                    "text": safe_text,
                    "quoted_text": safe_quoted,
                    "pr_head": head,
                    "sealed_sha": result.candidate_sha,
                },
                origin="" if moved else record.run_id,
            ),
        )
        final = dc_replace(record, auto_blessed_head="")
        if record.pr_url:
            final = dc_replace(_clear_stage(final, run_root), state=PARKED)
        elif result.session is not None and result.session.session_id and result.candidate_sha:
            ref = f"refs/dispatch/publish-{run_id}-{result.candidate_sha}"
            ws.git("update-ref", ref, result.candidate_sha)
            _park_run(
                run_root,
                final,
                RunParked(
                    phase="author-sleep",
                    afterany="",
                    base_sha=base_sha,
                    seed=result.run_seed,
                    suite_seed=result.suite_seed,
                    candidate_sha=result.candidate_sha,
                    session=result.session,
                    syscall=SyscallRequest(launches=()),
                    launches_used=int(str(record.stage.get("launches_used", 0))),
                    sleeps_used=int(str(record.stage.get("sleeps_used", 0))),
                    gpu_hours_used=float(str(record.stage.get("gpu_hours_used", 0))),
                ),
                ref,
                None,
                now,
                secrets,
                base_branch=base_branch,
            )
            return AttemptOutcome(run_id=run_id, outcome="publish-refused")
        save_record(run_root, final, now)
        return AttemptOutcome(run_id=run_id, outcome="publish-refused", pr_url=record.pr_url)

    verify_note = result.note or "Report artifacts verified."
    try:
        ws.fetch_origin()
        current = load_contract(contract_at(ws, f"origin/{base_branch}"), config.target)
        if current.study is None:
            return _end_refused_wake(
                run_root,
                record,
                BenchmarkNotFoundError("study role is disabled in the base contract"),
                now,
                secrets,
                ws.auth,
                snapshot_attempted=True,
                forge=github,
            )
        if not result.candidate_sha:
            raise EvalError("study result missing sealed candidate sha")
        if current.environment != contract.environment:
            return _end_refused_wake(
                run_root,
                record,
                EvalError("the base contract's environment changed"),
                now,
                secrets,
                ws.auth,
                snapshot_attempted=True,
                forge=github,
            )
        live_paths = submission_paths(
            ws, f"refs/remotes/origin/{base_branch}", result.candidate_sha
        )
        if not live_paths:
            return refuse(
                "Publish refused: no files differ from the base branch; "
                "write your study changes and retry."
            )
        violations = study_out_of_scope(live_paths, current)
        if violations:
            return refuse(
                "Publish refused: the current base contract's study scope forbids "
                f"{', '.join(violations[:10])}; fix those paths and retry."
            )
        missing = missing_required_files(
            workspace,
            live_paths,
            resolve_required_files(current, study_slug),
            ws=ws,
            candidate_sha=result.candidate_sha,
        )
        if missing:
            return refuse(
                "Publish refused: the current base contract requires missing report file(s): "
                f"{', '.join(missing)}; write them and retry."
            )
        pinned_verify = contract.study.report.verify_command if contract.study else None
        current_verify = current.study.report.verify_command
        if current_verify and current_verify != pinned_verify:
            ok, reason = run_study_gate(
                ws,
                workspace,
                current,
                study_slug,
                result.candidate_sha,
                live_paths,
                study_evaluator,
            )
            if not ok:
                return refuse(
                    f"Publish refused: base contract verification failed ({reason}); "
                    "fix the report and retry."
                )
            verify_note = reason
    except Terminated:
        raise
    except Exception as exc:
        if isinstance(exc, GitError) and _is_git_tamper(exc):
            return _end_refused_wake(
                run_root,
                record,
                exc,
                now,
                secrets,
                ws.auth,
                snapshot_attempted=True,
                forge=github,
            )
        return refuse(
            "Publish refused: cannot confirm the base contract.",
            quoted_text=str(exc),
        )

    if record.pr_url:
        number = int(record.pr_url.rstrip("/").split("/")[-1])
        try:
            pr = github.get_pull_request(record.target, number)
            if pr.get("state") == "closed" or pr.get("merged"):
                return refuse("Publish refused: the PR is closed.")
            try:
                disarmed = github.disable_auto_merge(record.target, number)
            except Exception:
                disarmed = False
            if not disarmed:
                return refuse("Publish refused: auto-merge could not be confirmed disarmed.")
            head = str((pr.get("head") or {}).get("sha", ""))
            branch = str((pr.get("head") or {}).get("ref", ""))
            if not head or not _is_ancestor(ws, head, result.candidate_sha):
                return refuse(
                    f"Publish refused: PR head {head} is not contained in "
                    f"sealed commit {result.candidate_sha}.",
                    head,
                    moved=True,
                )
            common = ws.git("merge-base", base_sha, head).strip()
            parents = ["-p", head]
            if common != base_sha and _is_ancestor(ws, base_sha, result.candidate_sha):
                parents += ["-p", base_sha]
            pushed_sha = ws.git(
                *git_identity(config.bot_login),
                "commit-tree",
                ws.git("rev-parse", f"{result.candidate_sha}^{{tree}}").strip(),
                *parents,
                "-m",
                f"study: update {study_slug}\n\nAgent: {config.agent_id}",
            ).strip()
            ws.git("checkout", "-f", "-B", branch, pushed_sha)
            ws.git("clean", "-fd")
            try:
                ws.push(branch)
            except GitError as exc:
                if _is_git_tamper(exc):
                    raise
                latest_pr = github.get_pull_request(record.target, number)
                moved = str((latest_pr.get("head") or {}).get("sha", ""))
                return refuse(
                    f"Publish refused: fast-forward push failed; PR head is {moved}.",
                    moved,
                    moved=True,
                )
        except Terminated:
            raise
        except Exception as exc:
            if isinstance(exc, GitError) and _is_git_tamper(exc):
                return _end_refused_wake(
                    run_root,
                    record,
                    exc,
                    now,
                    secrets,
                    ws.auth,
                    snapshot_attempted=True,
                    forge=github,
                )
            return refuse(
                "Publish refused: could not update the pull request.",
                quoted_text=str(exc),
            )
        _best_effort(
            "study update addendum",
            lambda: github.append_pull_body(
                record.target,
                number,
                f"---\n**Edit ({date}, study update):** pushed `{pushed_sha[:12]}`.\n\n"
                f"{verify_note}\n\n"
                f"{redact(result.submit_report or 'study updated', secrets)[:20_000]}",
            ),
            secrets,
        )
        final = dc_replace(
            _clear_stage(record, run_root),
            state=PARKED,
            auto_blessed_head="",
            auto_bless_reason="study PRs are always manual-merge",
            resume_session_id=(
                result.session.session_id if result.session else record.resume_session_id
            ),
        )
        save_record(run_root, final, now)
        return AttemptOutcome(
            run_id=run_id,
            outcome="studied",
            pr_url=record.pr_url,
            report_path=str(report_path) if wrote_report else "",
        )

    pr_url = ""
    outcome_name = "studied"
    branch = f"{config.branch_prefix}/{run_id}"
    pushed = False
    try:
        if not result.candidate_sha:
            raise EvalError("study result missing sealed candidate sha")
        existing: dict[str, object] | None = None
        try:
            existing = github.find_open_pull_for_head(config.target, branch, base_branch)
        except Exception as exc:
            log.warning(
                "idempotency PR lookup failed for %s: %s",
                run_id,
                redact(f"{type(exc).__name__}: {exc}", secrets),
            )
        if existing:
            pr_url = str(existing.get("html_url", ""))
            ws.git("checkout", "-f", "-B", branch, result.candidate_sha)
        else:
            ws.git("checkout", "-f", "-B", branch, result.candidate_sha)
            ws.git("clean", "-fd")
            ws.push(branch)
            pushed = True
            body = study_pr_body(
                target=config.target,
                study_slug=study_slug,
                agent_id=config.agent_id,
                issue_number=issue_number,
                verify_note=verify_note,
                report_text=result.submit_report
                or (result.session.final_text if result.session else ""),
                experiments=experiments_rows(run_dir),
                github=github,
                secrets=secrets,
            )
            pr_url = github.create_pull(
                config.target,
                title=f"[study] {study_slug}",
                head=branch,
                base=base_branch,
                body=body,
                draft=False,
            )
        record_event(run_dir, "pr.open", {"url": pr_url, "head_sha": result.candidate_sha})
        stage = {**record.stage, "review_topup": True}
        final = dc_replace(
            record,
            state=PARKED,
            pr_url=pr_url,
            stage=stage,
            auto_blessed_head="",
            auto_bless_reason="study PRs are always manual-merge",
            auto_bless_reason_kind="other",
            resume_session_id=result.session.session_id if result.session else "",
            ending_note=pr_url,
        )
    except Exception as exc:
        if isinstance(exc, GitError) and _is_git_tamper(exc):
            return _end_refused_wake(
                run_root, record, exc, now, secrets, ws.auth, snapshot_attempted=True, forge=github
            )
        log.warning(
            "study publish failed for %s: %s",
            run_id,
            redact(f"{type(exc).__name__}: {exc}", secrets),
        )
        outcome_name = "publish-error"
        final = dc_replace(
            record,
            state=ENDED,
            ending=ABORTED,
            ending_note=(
                (f"branch left on remote: {branch}; " if pushed else "")
                + redact(f"{type(exc).__name__}: {exc}", secrets)[:480]
            ),
        )
    # _clear_stage zeroes deadline/experiment_job_id/terminal_seen/wake_attempts
    # while retaining role, study_slug, base_sha, base_branch, and spend meters.
    final = _clear_stage(final, run_root)
    _best_effort(
        "final record",
        lambda: (
            finish_run(
                run_root,
                final,
                final.ending,
                final.ending_note,
                now,
                forge=github,
                snapshot_attempted=True,
                secrets=secrets,
            )
            if final.state == ENDED
            else save_record(run_root, final, now)
        ),
        secrets,
    )
    if issue_number:
        _post_issue_finished(
            github,
            config.target,
            issue_number,
            run_id,
            outcome_name,
            pr_url,
            redact(result.report(config, redact_secrets=secrets), secrets)[:8000],
            secrets,
        )
    log.info("study run %s: %s %s", run_id, outcome_name, pr_url)
    return AttemptOutcome(
        run_id=run_id,
        outcome=outcome_name,
        pr_url=pr_url,
        report_path=str(report_path) if wrote_report else "",
    )


def live_attempt(
    config: RunConfig,
    run_root: Path,
    run_id: str,
    harness: Harness,
    github: Forge,
    bot_auth: TokenProvider | None,
    now: float,
    created: str,
    secrets: tuple[str, ...] = (),
    base_branch: str = "main",
    issue_number: int = 0,
    author_backend: str = "claude",
    author_model: str = "",
    author_key_file: str = "",
    author_overridden: bool = False,
    author_limits: dict[str, int] | None = None,
    task_hypothesis: str = "",
    spec: RoleSpec | None = None,
    panel_lenses: tuple[PanelLens, ...] = (),
    dispatch: DispatchSettings | None = None,
    eval_image: str = "",
    study_slug: str = "",
    base_ref: str = "",
    study_evaluator: Any = None,
) -> AttemptOutcome:
    """Run one climb against the real target repo. With `panel_lenses`, the
    pre-PR verification panel gates the claim before any PR exists
    (docs/design/orchestrator-verify.md); blocking findings still open at
    the cap open a DRAFT PR carrying them."""
    run_dir = run_root / "runs" / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    workspace = run_dir / "ws"

    # The record exists before any network or clone work: every crash from
    # here on has a record to end.
    import os as _os

    from outerloop.intake import issue_claim_state, lane_marker
    from outerloop.orchestrator import SubprocessEvaluator, study_out_of_scope
    from outerloop.roles import study_spec as _study_spec
    from outerloop.study import (
        is_study_record,
        run_study_gate,
        study_benchmark,
        study_runs_per_week,
        validate_base_ref,
        validate_study_agent_id,
    )

    is_study = bool(study_slug)
    if is_study:
        validate_study_agent_id(config.agent_id)
    if base_ref:
        base_ref = validate_base_ref(base_ref)
    initial_stage: dict[str, object] = {}
    if task_hypothesis:
        initial_stage["hypothesis"] = redact(task_hypothesis, secrets)
    if is_study:
        initial_stage["role"] = "study"
        initial_stage["study_slug"] = study_slug
        initial_stage["base_branch"] = base_branch

    record = RunRecord(
        run_id=run_id,
        target=config.target,
        task_title=f"study: {study_slug}" if is_study else f"improve {config.benchmark}",
        benchmark="" if is_study else config.benchmark,
        state="running",
        agent_id=config.agent_id,
        deadline=now + 24 * 3600,
        issue_number=issue_number,
        author_backend=author_backend,
        author_model=author_model,
        author_overridden=author_overridden,
        author_limits=author_limits,
        author_key_file=author_key_file,
        run_job_id=_os.environ.get("SLURM_JOB_ID", ""),
        stage=initial_stage,
    )
    try:
        save_record(run_root, record, now)
    except Exception as exc:
        # No record could be written, so the run must not proceed invisibly:
        # nothing would ever end it. Submit-time evidence (the claim comment
        # or the pending marker) plus this post keep the failure visible.
        exc_name = type(exc).__name__
        log.warning(
            "could not create run record for %s: %s",
            run_id,
            redact(f"{exc_name}: {exc}", secrets),
        )
        if issue_number:
            _best_effort(
                "issue report",
                lambda: github.comment(
                    config.target,
                    issue_number,
                    f"Run `{run_id}` could not start ({exc_name} while writing its run record).",
                ),
                secrets,
            )
        return AttemptOutcome(run_id=run_id, outcome="attempt-error")

    # what the attempt-error handler needs to salvage the line notebook: the
    # exception path cannot rely on names bound inside the try
    salvage: dict[str, object] = {}
    try:
        # resolved here, after the record exists: a failed lookup ends the run
        # through the attempt-error path instead of stranding a claimed issue
        base_branch = base_branch or github.default_branch(config.target)
        ws = Workspace.clone_for_channels(
            github.clone_url(config.target),
            workspace,
            config.target,
            base_branch,
            config.agent_id,
            auth=bot_auth,
        )
        # the kernel→session hand-off: one check before the author runs, and
        # the pre-session git calls reuse its filter listing
        handoff_git_dir(workspace)
        # Build ON the requested PR base: the clone checks out the remote
        # DEFAULT branch, which need not be `base_branch` — the session must
        # edit, and the gate must measure, the tree the PR will land on.
        # A missing base branch fails loudly as attempt-error.
        ws.git("checkout", "-q", "-B", base_branch, f"origin/{base_branch}")
        _exclude_merge_artifacts(workspace)
        # Always load contract, guidance, and context_feeds from trusted
        # `origin/{base_branch}` BEFORE checking out any optional `--base-ref`.
        trusted_base_sha = ws.git("rev-parse", f"origin/{base_branch}").strip()
        contract_text = contract_at(ws, trusted_base_sha)
        contract = load_contract(contract_text, config.target)
        if is_study and contract.study is None:
            raise ValueError(
                "the contract declares no study configuration; study role is not enabled"
            )
        eval_image_sha256 = ""
        if contract.environment is not None:
            if dispatch is not None:
                dispatch = dispatch.for_contract(contract)
            else:
                # inline evals take the image too, without inventing dispatch
                # settings (which would enable launches and sleeps nothing wakes)
                verify_target_image(contract.environment.container, contract.environment.sha256)
                eval_image = contract.environment.container
                eval_image_sha256 = contract.environment.sha256
        # guidance and context_feeds are read from the SAME base-branch ref
        # the contract was read from, via git objects only (never the working
        # tree, where a symlink could read outside the repo) — before any
        # line or base-ref checkout
        author_guidance, panel_guidance = guidance_at(ws, trusted_base_sha, contract.guidance)
        feeds = (
            context_feeds_at(ws, trusted_base_sha, contract.study.context_feeds)
            if contract.study is not None and contract.channels.shared_reports
            else ()
        )
        if is_study and base_ref and base_ref != base_branch:
            # Treat `--base-ref` strictly as the starting code tree; its diff
            # against `origin/{base_branch}` is still scope-checked.
            ws.git_network("fetch", str(ws.url or ws.remote_url()), base_ref)
            ws.git("checkout", "-q", "-B", base_branch, "FETCH_HEAD")
            _exclude_merge_artifacts(workspace)
        _verification_bench = (
            study_benchmark(contract, study_slug)
            if is_study
            else contract.benchmark(config.benchmark)
        )
        record = dc_replace(
            record,
            verification=_verification_bench.verification,
            channels=contract.channels.model_dump(exclude_defaults=True),
            stage={**record.stage, "base_sha": trusted_base_sha, "base_branch": base_branch},
        )
        # Default policy retains the existing best-effort record-write behavior.
        # Nondefault trust/sharing must be durable before the author starts.
        if record.verification == "gate" and all(record.channels.values()) and not is_study:
            _best_effort("run policy record", lambda: save_record(run_root, record, now), secrets)
        else:
            save_record(run_root, record, now)
        if (stored := bound_limits(record.author_limits)) is not None:
            # Direct climbs learn the trusted contract only after cloning. Queued
            # climbs already carry its clamp; neither path rereads operator settings.
            budget_source = (
                contract.study.budgets
                if is_study and contract.study is not None
                else contract.budgets
            )
            bound = clamp_bound_limits(stored, budget_source)
            record = dc_replace(record, author_limits=asdict(bound))
            save_record(run_root, record, now)
            spec = (_study_spec if is_study else author_spec)(
                max_turns=bound.session_max_turns, walltime_s=bound.session_minutes * 60
            )
            from outerloop.harness import ClaudeCodeHarness, CodexHarness, HermesHarness

            if isinstance(harness, (ClaudeCodeHarness, HermesHarness)):
                harness = dc_replace(
                    harness, max_turns=spec.budget.max_turns, timeout_s=spec.budget.walltime_s
                )
            elif isinstance(harness, CodexHarness):
                harness = dc_replace(harness, timeout_s=spec.budget.walltime_s)
        # Load the brief budget from the contract and run state: callers do
        # not supply it (the dataclass default rendered "0.0 GPU-hours" and
        # honest agents refused to launch). Same weekly counting rule as the
        # tick's cap: records plus live pending markers, minus this run's own.
        from outerloop.tick import list_pendings

        week_ago = now - 7 * 24 * 3600
        recent = [
            r
            for r in list_runs(run_root)
            if r.target == config.target
            and r.created >= week_ago
            and is_study_record(r) == is_study
        ]
        # a marker whose job already has a record (this run's included) is
        # the same attempt, not a second one — count each job once
        recorded_jobs = {r.run_job_id for r in recent if r.run_job_id} | {record.run_job_id}
        # every unrecorded week-fresh marker counts: the tick reaps dead
        # markers on its own cadence (with the squeue liveness reads a brief
        # must not make), so an unreaped marker is either a live queued run
        # the weekly cap WILL count, or dead for at most a sweep — the brief
        # stays on the cap's conservative side either way
        used_week = len(recent) + sum(
            1
            for agent_name, marker in list_pendings(run_root, config.target)
            if float(marker.get("submitted_at", 0) or 0) >= week_ago
            and str(marker.get("job_id", "")) not in recorded_jobs
            and (
                str(marker.get("benchmark", "")).startswith("study:")
                or (
                    not marker.get("benchmark")
                    and str(marker.get("agent_id") or agent_name).startswith("study-")
                )
            )
            == is_study
        )
        _budget_bench = (
            study_benchmark(contract, study_slug)
            if is_study
            else contract.benchmark(config.benchmark)
        )
        weekly_cap = (
            study_runs_per_week(contract) if is_study else int(contract.budgets.runs_per_week)
        )
        gpu_cap = (
            float(contract.study.budgets.gpu_hours_per_run)
            if is_study and contract.study is not None
            else float(contract.budgets.gpu_hours_per_run or 0.0)
        )
        config = dc_replace(
            config,
            budget=BudgetState(
                gpu_hours_remaining=(gpu_cap if _budget_bench.gpus else 0.0),
                runs_remaining_this_week=max(0, weekly_cap - used_week),
            ),
        )
        _bench = (
            study_benchmark(contract, study_slug)
            if is_study
            else contract.benchmark(config.benchmark)
        )
        # Research lines: move HEAD to the agent's own branch BEFORE anything
        # reads the tree — the contract above came from the base branch (a
        # line must not shape its own budgets), and the syscall-channel check
        # below must see the line's tree. A failed checkout falls back to the
        # base branch: a run is never lost to its notebook.
        lines_active = _bench.lines and bool(config.agent_id)
        line_ref = ""
        if lines_active:
            try:
                line_ref = _checkout_line(
                    ws, workspace, config.agent_id, base_branch, config.bot_login
                )
            except Exception as exc:
                log.warning(
                    "line checkout failed (%s); running on %s",
                    redact(f"{type(exc).__name__}: {exc}", secrets),
                    base_branch,
                )
                _best_effort("line merge abort", lambda: ws.git("merge", "--abort"))
                ws.git("checkout", "-q", "-B", base_branch, f"origin/{base_branch}")
        line_memory = ""
        line_divergence = ""
        if line_ref:
            salvage.update(ws=ws, line_ref=line_ref, contract=contract)
            try:
                # the line's own memory index, rendered into the brief
                # (data-fenced there); topic files are read on demand from
                # the checkout, never rendered
                memory_path = workspace / "AGENT_MEMORY.md"
                if memory_path.is_file() and not memory_path.is_symlink():
                    # byte-mode bounded read: never load an oversized file
                    with memory_path.open("rb") as fh:
                        line_memory = fh.read(65_536).decode("utf-8", errors="replace")
            except OSError as exc:
                log.warning("could not read AGENT_MEMORY.md: %s", exc)
            try:
                # divergence debt, made visible each session (a conflicted
                # merge skips it — the diff is not meaningful mid-merge)
                if not ws.git("diff", "--name-only", "--diff-filter=U").strip():
                    line_divergence = ws.git(
                        "diff", "--shortstat", f"origin/{base_branch}", "HEAD"
                    ).strip()
            except Exception:
                line_divergence = ""
        author_syscalls = (
            dispatch is not None and getattr(harness, "supports_resume", True)
        ) or _bench.verification == "self_report"
        # The `.outerloop/` channel must be KERNEL-OWNED. In a fresh clone,
        # anything already at that path was committed by the TARGET — a symlink
        # (install would write through it to a host path with our permissions),
        # a tracked request (free cluster compute), or
        # any other booby trap. If the path pre-exists in ANY form, disable the
        # feature for the run, loudly; otherwise we create a dir we own.
        # A target must not ship EITHER channel name (both are booby-trap risks:
        # a symlink install writes through, a planted request steals compute).
        shipped = shipped_channel(workspace)
        if author_syscalls and shipped:
            log.warning(
                "target ships a %s path (symlink=%s); author syscalls disabled for this run",
                shipped,
                (workspace / shipped).is_symlink(),
            )
            author_syscalls = False
        reports = (
            _fetch_research_reports(ws, MAX_ARCHIVED_REPORTS)
            if contract.channels.shared_reports
            else []
        )
        if author_syscalls:
            syscall_excluded(workspace)
            # the author's interface is the TOOL (`python .outerloop/syscall
            # launch ... -- <cmd>`; `... sleep`), never the raw ABI file —
            # install it plus the informational budget its `status` shows.
            syscall_install_tool(workspace)
            # Record the version this run installed. A wake compares its own
            # tool digest against it, so a wake under the same kernel sends no
            # update note (a missing field belongs to an older kernel, so it
            # does). The fresh climb itself has no note to send.
            record = dc_replace(record, stage={**record.stage, "tool_digest": tool_digest()})
            save_record(run_root, record, now)
            # AFTER install_tool: installing the tool recreates the channel
            # dir it owns, which would delete an archive written earlier
            _install_report_archive(workspace, reports)
            # the fleet snapshot the `siblings` command shows — read from the
            # research-log's status.json (the SAME branch the reports came
            # from, so it works across clusters) and best-effort throughout:
            # a missing or malformed snapshot just means no siblings known
            entries = _sibling_entries(ws, config.agent_id) if contract.channels.siblings else []
            syscall_write_siblings(workspace, entries)
            if contract.channels.siblings:
                # the first session reads the inbox too, so this notice reaches
                # it in the same session; best-effort like the refresh
                _best_effort(
                    "sibling notice",
                    lambda: _note_new_siblings(run_dir, record, entries),
                    secrets,
                )

        def changed_paths() -> list[str]:
            return submission_paths(
                ws, f"refs/remotes/origin/{base_branch}", exclude_memory=lines_active
            )

        if issue_number:
            from outerloop.intake import CLAIM_MARKER

            comments = github.list_comments(config.target, issue_number)
            already_claimed = (
                issue_claim_state(comments, config.bot_login).claimed
                if config.bot_login.strip()
                else any(has_marker(str(c.get("body", "")), "claimed") for c in comments)
            )
            if not already_claimed:  # manual CLI runs claim here; tick runs claimed at submit
                tag = f"\n{lane_marker('study')}" if is_study else ""
                what = f"study `{study_slug}`" if is_study else f"benchmark `{config.benchmark}`"
                github.comment(
                    config.target,
                    issue_number,
                    f"{CLAIM_MARKER}{tag}\nPicked up as run `{run_id}` "
                    f"({what}). A report will follow here.",
                )

        # Expensive benchmarks measure as dispatched jobs; cheap ones measure
        # inline (so does a library caller that passes no dispatch). The choice
        # is the benchmark's eval-time hint against the in-job runway, decided
        # ONCE here so the baseline setup, the measurer, and the park deadline
        # all agree on it.
        eval_minutes = None if is_study else contract.benchmark(config.benchmark).eval_minutes
        wants_dispatch = should_dispatch(eval_minutes)
        dispatched = dispatch is not None and wants_dispatch
        if wants_dispatch and dispatch is None:
            # a benchmark asked to be dispatched but the caller passed no
            # dispatch settings — never silently: name it, then measure inline
            log.warning(
                "benchmark %s wants dispatched eval (eval_minutes=%s) but no dispatch "
                "settings were given; measuring inline",
                config.benchmark,
                eval_minutes,
            )

        # For studies, pin pre_session_sha to trusted_base_sha (`origin/{base_branch}`)
        # so wakes/publishes always load the contract from the trusted base branch.
        pre_session_sha = trusted_base_sha if is_study else ws.git("rev-parse", "HEAD").strip()
        # A line head may be the measurement base; freshness tracks the base branch tip.
        pinned_tip = _rev(ws, f"refs/remotes/origin/{base_branch}")
        panel_runner = (
            build_panel_runner(
                ws,
                run_dir,
                pre_session_sha,
                panel_lenses,
                contract_text,
                config.target,
                config.benchmark,
                config.bot_login,
                created[:10],
                exclude=LINE_MEMORY_PATHS if lines_active else (),
                secrets=secrets,
                guidance=panel_guidance,
            )
            if panel_lenses and not is_study
            else None
        )
        # ONE measurer either way: every measure is a job that checks its
        # tree sha out fresh from this workspace's `refs/dispatch/*` and
        # writes its result to the run dir. DISPATCHED: the jobs go to the
        # cluster and a not-yet-done measure PARKS the climb. LOCAL: the SAME
        # jobs run synchronously in this allocation (LocalCompute), so every
        # measure is done when checked and nothing parks. `snapshot` commits
        # the workspace's current content to a candidate sha and we own the
        # ref lifecycle, keeping the one candidate ref a park needs and
        # dropping the rest when the climb ends.
        measurer: Measurer
        if dispatched:
            assert dispatch is not None and eval_minutes is not None  # should_dispatch(None) False
            measurer = dispatch.measurer(
                run_dir, repo_root=workspace, eval_minutes=eval_minutes, run_tag=run_id
            )
        else:
            measurer = DispatchedMeasurer(
                compute=LocalCompute(),
                run_dir=run_dir,
                repo_root=workspace,
                # a configured image contains LOCAL evals too — the cluster
                # triple being incomplete must not silently drop the jail
                image=dispatch.image if dispatch is not None else eval_image,
                image_sha256=dispatch.image_sha256 if dispatch is not None else eval_image_sha256,
                account="",
                partition="",
                eval_minutes=int(eval_minutes or 0),
                run_tag=run_id,
                # an inline gate shares the same target-wide baseline cache
                baseline_cache=run_dir.parent / "baselines",
                seed_cache=dispatch.seed_cache if dispatch is not None else None,
            )
        snapshots: list[Snapshot] = []

        def snapshot() -> str:
            snap = snapshot_tree(
                ws,
                ws.git("rev-parse", "HEAD").strip(),
                exclude=LINE_MEMORY_PATHS if lines_active else (),
                author=config.bot_login,
                run_id=run_id,
            )
            snapshots.append(snap)
            return snap.commit

        # `author_syscalls` already folds every enablement condition — dispatch
        # coords, a resumable backend, the benchmark's opt-out, and the
        # channel-ownership guard above (a target-shipped `.outerloop` —
        # symlink, tracked request, or any other pre-existing form — has
        # disabled the feature for this run).
        launcher = None
        if author_syscalls and dispatch is not None:
            launcher = _make_launcher(
                dispatch,
                run_dir,
                workspace,
                run_id,
                gpus=_bench.gpus if _bench else 0,
                nodes=_bench.nodes if _bench else 1,
            )

        def acknowledge(seq: int) -> None:
            nonlocal record
            record = acknowledge_messages(run_root, run_id, seq)

        parked: RunParked | None = None
        kept_ref = ""  # the ONE candidate snapshot ref that must outlive a park

        def ruler_sha(sha: str) -> str:
            return _ruler_provenance(ws, contract, _bench, sha)

        study_eval_obj = (
            study_evaluator
            if study_evaluator is not None
            else (
                SubprocessEvaluator(
                    container_image=dispatch.image if dispatch is not None else eval_image
                )
                if is_study
                else None
            )
        )
        study_gate_fn = (
            (
                lambda sha, paths: run_study_gate(
                    ws, workspace, contract, study_slug, sha, paths, study_eval_obj
                )
            )
            if is_study
            else None
        )

        try:
            # the last-known score orients the brief only; the gate re-measures
            # both sides after the session, so None (a first run) is fine.
            prior_best = (
                None if is_study else display_leader(github, config.target).get(config.benchmark)
            )
            result = attempt_once(
                config,
                contract_text,
                workspace,
                harness,
                measurer,
                pre_session_sha,
                snapshot,
                submit_preflight=lambda: _submit_preflight(ws, base_branch, pinned_tip),
                redact_secrets=secrets,
                ruler=RULER,
                changed_paths=changed_paths,
                created=created,
                task_hypothesis=task_hypothesis,
                recent_reports=tuple(text for _name, text in reports),
                lessons=distill_lessons(reports),
                report_archive=author_syscalls and contract.channels.shared_reports,
                spec=spec,
                panel_runner=panel_runner,
                brief_baseline=(
                    prior_best.best if prior_best and prior_best.provenance == "measured" else None
                ),
                inbox_dir=run_dir,
                inbox_seq=record.inbox_seq,
                on_inbox_delivered=acknowledge,
                on_meter=lambda launches, sleeps, hours: save_meter(
                    run_root, record.run_id, launches, sleeps, hours
                ),
                on_replies=(
                    lambda replies: deliver_messages(record, github, replies, secrets, run_dir)
                )
                if author_syscalls
                else None,
                inbox_thread=thread_for(record),
                line_ref=line_ref,
                line_memory=line_memory,
                line_divergence=line_divergence,
                guidance=author_guidance,
                context_feeds=feeds,
                launcher=launcher,
                watcher=(
                    _make_watcher(dispatch, run_root, run_id, workspace, config)
                    if dispatch is not None
                    else None
                ),
                tree_of=lambda sha: ws.git("rev-parse", f"{sha}^{{tree}}").strip(),
                ruler_sha=ruler_sha,
                scope_validator=study_out_of_scope if is_study else out_of_scope,
                study_slug=study_slug,
                study_gate=study_gate_fn,
            )
        except EndpointUnavailable as exc:
            # Reuse a jobless capacity park; its first wake starts the author.
            _admit_working_tree(ws, contract, base_branch, line_ref, is_study=is_study)
            sha = snapshot()
            kept_ref = snapshots[-1].ref
            p = RunParked(
                phase="author-sleep",
                afterany="",
                base_sha=pre_session_sha,
                seed=0,
                suite_seed=0,
                candidate_sha=sha,
                capacity_wait=True,
            )
            _park_run(
                run_root,
                record,
                p,
                kept_ref,
                eval_minutes,
                time.time(),
                secrets,
                base_branch=base_branch,
            )
            parked = p
            from outerloop.endpoint_wait import unavailable

            unavailable(run_root, run_id, exc, time.time())
            return AttemptOutcome(run_id=run_id, outcome="parked")
        except RunParked as p:
            # The climb dispatched its measures and hibernated. Persist the
            # re-entry stage as a PARKED record (not an error), keep the
            # candidate snapshot alive for the wake, and end. The wake re-enters
            # from the record. `parked` is set only
            # AFTER a successful write: if _park_run raises, it stays None so the
            # finally drops every snapshot (no leak) and the outer handler ends
            # the run as an error rather than a half-written hibernation.
            if p.phase in ("candidate", "author-sleep"):
                # keep exactly ONE snapshot for that sha (two can share a
                # commit); record and keep that same ref, drop the rest. An
                # author-sleep's snapshot is the tree the wake re-delivers.
                kept_ref = next((s.ref for s in snapshots if s.commit == p.candidate_sha), "")
            # anchor the deadline to the PARK (when the evals were submitted),
            # not the run's start `now` — a session lasting hours would otherwise
            # eat the queue budget and let the sweep cancel a still-queued eval.
            try:
                _park_run(
                    run_root,
                    record,
                    p,
                    kept_ref,
                    eval_minutes,
                    time.time(),
                    secrets,
                    dispatch=dispatch,
                    base_branch=base_branch,
                )
            except Exception:
                # The PARKED record did not persist, so nothing will ever wake
                # the eval jobs this park already submitted. Cancel them so they
                # don't sit in the queue as orphans (best-effort, self-logging),
                # then fall through to the error handler — `parked` stays None,
                # so the finally still drops every snapshot. A park only happens
                # on the dispatched path, so `dispatch` is set here.
                assert dispatch is not None
                for job_id in afterany_ids(p.afterany):
                    dispatch.compute.cancel(job_id)
                raise
            parked = p
            return AttemptOutcome(run_id=run_id, outcome="parked")
        finally:
            for snap in snapshots:
                # a candidate park must OUTLIVE the wake — keep the ONE recorded
                # snapshot (matched by ref, not commit); drop every other one.
                if parked and kept_ref and snap.ref == kept_ref:
                    continue
                drop_snapshot(ws, snap)  # best-effort + self-logging; never raises
    except Exception as exc:
        exc_name = type(exc).__name__
        note = redact(f"{exc_name}: {exc}", secrets)[:500]
        log.warning("climb failed for %s: %s", run_id, note)
        if salvage:
            # a crashed attempt's tree is still notebook-worthy (best-effort)
            _push_line_snapshot(
                cast(Workspace, salvage["ws"]),
                str(salvage["line_ref"]),
                run_id,
                "attempt-error",
                secrets,
                bot_login=config.bot_login,
                contract=cast(Contract, salvage["contract"]),
            )
        failed = RunRecord(
            **{
                **record.__dict__,
                "state": ENDED,
                "ending": ABORTED,
                "ending_note": note,
            }
        )
        report_path = run_dir / "report.md"
        _best_effort(
            "ending record",
            lambda: finish_run(
                run_root,
                failed,
                failed.ending,
                failed.ending_note,
                now,
                auth=bot_auth,
                forge=github,
                snapshot_attempted=bool(salvage),
                secrets=secrets,
                bot_login=config.bot_login,
            ),
            secrets,
        )
        wrote = _best_effort(
            "error report",
            lambda: report_path.write_text(
                f"# Run report — {config.target} / {config.benchmark}\n"
                f"Outcome: **attempt-error**\n"
                f"Note: {note}\n"
            ),
            secrets,
        )
        if issue_number:
            # Exception detail stays in the local record and report: redact()
            # only knows the secrets it was handed, and raw messages can carry
            # paths or tokens the tuple does not cover. The issue gets the
            # exception TYPE only.
            _best_effort(
                "issue report",
                lambda: github.comment(
                    config.target,
                    issue_number,
                    f"Run `{run_id}` finished (attempt-error): {exc_name}. "
                    f"Details are in the run's record and report on the orchestrator.",
                ),
                secrets,
            )
        return AttemptOutcome(
            run_id=run_id,
            outcome="attempt-error",
            # an outcome must never point at a report that was not written
            report_path=str(report_path) if wrote else "",
        )

    return _finish_attempt(
        result=result,
        ws=ws,
        workspace=workspace,
        run_root=run_root,
        run_dir=run_dir,
        run_id=run_id,
        record=record,
        config=config,
        contract=contract,
        github=github,
        now=now,
        secrets=secrets,
        base_branch=base_branch,
        base_sha=pre_session_sha,
        issue_number=issue_number,
        line_ref=line_ref,
        date=created[:10],
        study_evaluator=study_eval_obj,
    )


class Terminated(Exception):
    """Slurm sent SIGTERM (walltime, preemption, scancel): raised into the
    main thread so the ordinary exception containment ends the run inside
    the KillWait grace window before SIGKILL arrives."""


# Below this, arming is pointless: the alarm would fire during setup,
# outside containment, and a job this short cannot finish a climb anyway.
MIN_ARM_S = 180


def arm_self_deadline(job_minutes: int, margin_s: float = 120.0) -> int:
    """Arm our own end-of-walltime alarm; returns the armed seconds (0 = off).

    Slurm delivers NO signal to our process on this cluster before SIGKILL
    (scancel and walltime timeout both signal the
    batch shell only) — so the only way to end a run richly before the
    wall is our own clock. SIGALRM fires `margin_s` before the job's
    walltime and raises Terminated into the ordinary containment; the
    margin floor covers the containment's own tail (GitHub calls are 30s
    timeout x retries). The walltime clock starts at JOB start, not
    process start — SLURM_JOB_START_TIME anchors the deadline when
    present so startup latency erodes the runway, never the margin.
    """
    if job_minutes <= 0:
        return 0
    import signal
    import time as _time

    margin = max(60.0, margin_s)
    now = _time.time()
    start_raw = os.environ.get("SLURM_JOB_START_TIME", "")
    # Sanity-bounded: the env can carry a STALE value inherited from the
    # submitting job (tick jobs sbatch climb jobs). A start time outside
    # [now - walltime, now] is not this job's — fall back to the process
    # clock rather than silently disarm (past) or overshoot the wall
    # (future).
    if start_raw.isdigit() and now - job_minutes * 60 <= int(start_raw) <= now:
        remaining = int(int(start_raw) + job_minutes * 60 - margin - now)
    else:
        remaining = int(job_minutes * 60 - margin)
    if remaining < MIN_ARM_S:
        log.warning(
            "self-deadline NOT armed: %ds runway is below the %ds floor", remaining, MIN_ARM_S
        )
        return 0

    def _on_alarm(signum: int, frame: object) -> None:
        raise Terminated(
            f"self-deadline: {margin:.0f}s before the job's {job_minutes}-minute walltime"
        )

    signal.signal(signal.SIGALRM, _on_alarm)
    signal.alarm(remaining)
    return remaining


def arm_sigterm_containment() -> None:
    """Convert the FIRST SIGTERM into a Terminated exception, one-shot.

    Repeats are absorbed by a flag rather than SIG_IGN: a second SIGTERM
    (repeated scancel, site KillWait re-sends) must not abort the very
    containment the first one enabled — and SIG_IGN would be inherited
    across exec by children spawned during containment, leaving them
    unkillable by TERM. A Python-level handler is reset on exec, so
    children keep default signal behavior.
    """
    import signal

    fired = {"done": False}

    def _on_sigterm(signum: int, frame: object) -> None:
        if fired["done"]:
            return  # containment already unwinding; absorb the repeat
        fired["done"] = True
        raise Terminated("SIGTERM from Slurm (walltime, preemption, or scancel)")

    signal.signal(signal.SIGTERM, _on_sigterm)


def _agent_id_arg(value: str) -> str:
    # the id shapes refs (feat/auto/<id>/<run>, agents/<id>): slug only —
    # same rule the line checkout enforces
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", value):
        raise argparse.ArgumentTypeError(
            f"agent id {value!r} cannot shape a git ref (want [A-Za-z0-9][A-Za-z0-9_-]*)"
        )
    return value


def _run_id_arg(value: str) -> str:
    # the id names the run directory under runs/: one path segment, so a
    # value cannot reach outside the run root before the record is read
    # ("" is the default: a fresh climb, not a resume)
    if value and not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.@-]{0,127}", value):
        raise argparse.ArgumentTypeError(
            f"run id {value!r} is not a run directory name (want [A-Za-z0-9][A-Za-z0-9_.@-]*)"
        )
    return value


def _add_common_run_args(
    parser: argparse.ArgumentParser,
    *,
    default_agent_id: str = "agent-01",
    default_max_turns: int = 60,
    default_session_minutes: int = 60,
) -> None:
    """Register CLI flags shared by `outerloop.attempt` and `outerloop.study`."""
    parser.add_argument("--target", default="")
    parser.add_argument("--agent-id", default=default_agent_id, type=_agent_id_arg)
    parser.add_argument("--run-root", required=True, type=Path)
    parser.add_argument(
        "--resume",
        default="",
        type=_run_id_arg,
        metavar="RUN_ID",
        help="wake a parked dispatched run instead of starting a fresh run",
    )
    # empty: a fresh run targets the repository's default branch; a wake
    # reads the branch its original run recorded
    parser.add_argument("--base-branch", default="")
    parser.add_argument(
        "--image",
        default=os.environ.get("OUTERLOOP_IMAGE", ""),
        type=image_file_arg,
        help="container image for session+eval",
    )
    parser.add_argument("--account", default=os.environ.get("OUTERLOOP_ACCOUNT", ""))
    parser.add_argument("--partition", default=os.environ.get("OUTERLOOP_PARTITION", ""))
    parser.add_argument("--gpu-partition", default=os.environ.get("OUTERLOOP_GPU_PARTITION", ""))
    parser.add_argument("--gpu-account", default=os.environ.get("OUTERLOOP_GPU_ACCOUNT", ""))
    parser.add_argument(
        "--uncontained",
        action="store_true",
        help="run WITHOUT a container (dev only: sessions can then read "
        "same-user files, including credential files)",
    )
    parser.add_argument(
        "--claude-bin",
        default=default_binary("claude"),
        help="host claude binary for the claude author (OUTERLOOP_CLAUDE_BIN, which init records)",
    )
    parser.add_argument(
        "--codex-bin",
        default=default_binary("codex"),
        help="host codex binary for the codex author; bind-mounted into the jail "
        "(must be an absolute path).",
    )
    parser.add_argument(
        "--model",
        default=None,
        help="author model; default OUTERLOOP_AUTHOR_MODEL, else (claude author) the "
        "deployment's OUTERLOOP_CLAUDE_MODEL — resolved after parsing, so an explicit "
        "--model needs neither",
    )
    parser.add_argument(
        "--author-backend",
        "--backend",
        dest="author_backend",
        choices=("claude", "codex", "hermes"),
        default=os.environ.get("OUTERLOOP_AUTHOR_BACKEND") or "claude",
        help="agent backend for the author/editor role (config-driven: default "
        "from OUTERLOOP_AUTHOR_BACKEND). codex and hermes run contained (a container + "
        "--sandbox danger-full-access) and REQUIRES --image and a codex/openai "
        "--model (e.g. gpt-x.y).",
    )
    parser.add_argument(
        "--codex-config",
        action="append",
        default=[],
        metavar="KEY=VALUE",
        help="codex `-c KEY=VALUE` config for the codex author (repeatable), "
        "e.g. --codex-config use_legacy_landlock=true for a host that needs it.",
    )
    parser.add_argument("--max-turns", type=int, default=default_max_turns)
    parser.add_argument("--session-minutes", type=int, default=default_session_minutes)
    parser.add_argument(
        "--job-minutes",
        type=int,
        default=0,
        help="this job's Slurm walltime; arms the self-deadline (0 = off)",
    )
    parser.add_argument(
        "--deadline-margin-s",
        type=float,
        default=120.0,
        help="how long before the walltime the self-deadline fires (floor 60)",
    )
    add_credential_args(parser)
    parser.add_argument(
        "--key-file",
        default="",
        help="author key file; default resolves per backend (config-driven): "
        "OUTERLOOP_<BACKEND>_KEY_FILE for native backends",
    )
    parser.add_argument("--issue", type=int, default=0)
    parser.add_argument(
        "--min-free-gb",
        type=float,
        default=10.0,
        help="refuse to start when the run root has less free space",
    )
    parser.add_argument("--author-bound", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--author-overridden", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--author-limits", type=json.loads, default=None, help=argparse.SUPPRESS)


def _apply_author_override_and_limits(
    args: argparse.Namespace, parser: argparse.ArgumentParser
) -> None:
    """Load per-target GPU lanes, apply author overrides/limits, and fill fleet model."""
    from outerloop.author_overrides import select_override
    from outerloop.gpu_lanes import gpu_lanes_from_env

    try:
        args.gpu_lanes = gpu_lanes_from_env()
        if not args.resume and not args.author_bound:
            selected = select_override(args.target, args.agent_id)
            if selected:
                args.author_backend, args.model = selected.backend, selected.resolved_model()
                args.author_overridden = True
                if selected.session_minutes is not None or selected.session_max_turns is not None:
                    from outerloop.tick import _max_job_minutes_from_env

                    limits = effective_limits(
                        session_minutes=selected.session_minutes,
                        session_max_turns=selected.session_max_turns,
                    )
                    if args.job_minutes:  # 0 keeps the self-deadline off
                        args.job_minutes = min(args.job_minutes, _max_job_minutes_from_env())
                        limits = capped_limits(limits, args.job_minutes)
                    args.author_limits = asdict(limits)
        if args.author_limits is not None and not args.resume:
            passed = bound_limits(args.author_limits)
            if passed is None:
                raise ValueError("--author-limits must carry every session limit")
            args.max_turns = passed.session_max_turns
            args.session_minutes = passed.session_minutes
    except ValueError as exc:
        parser.error(str(exc))
    if not args.model and not args.resume:
        # resolved after parsing, never at parser build: a deployment without
        # OUTERLOOP_CLAUDE_MODEL fails here with the fix named, not with a traceback
        try:
            args.model = fleet_author_model(args.author_backend)
        except (ClaudeModelUnset, ValueError) as exc:
            parser.error(str(exc))


def _resolve_fresh_author(
    args: argparse.Namespace,
    parser: argparse.ArgumentParser,
    *,
    spec_fn: Callable[..., RoleSpec],
    extra_secrets: tuple[str, ...] = (),
) -> tuple[RoleSpec, Harness, str, tuple[str, ...]]:
    """Validate and construct a fresh author session's spec, harness, and redaction set."""
    try:
        if not args.author_overridden and not args.author_bound:
            args.model = author_model_setting(args.author_backend, args.model)
    except ValueError as exc:
        parser.error(str(exc))
    _err = author_config_error(args.author_backend, args.model, args.image)
    if _err:
        parser.error(_err)
    author_credential = effective_author_credential(args.author_backend, args.model, args.key_file)
    args.key_file = str(author_credential.key_file)
    api_key = author_credential.key()
    spec = spec_fn(max_turns=args.max_turns, walltime_s=args.session_minutes * 60)
    codex_extra = tuple(a for c in args.codex_config for a in ("-c", c))
    harness = build_harness(
        api_key,
        spec,
        backend=args.author_backend,
        binary=args.claude_bin if args.author_backend == "claude" else args.codex_bin,
        model=args.model,
        container_image=args.image,
        codex_extra_args=codex_extra,
        hermes_provider=os.environ.get("REVIEW_HERMES_PROVIDER", ""),
        hermes_repo=Path(os.environ["REVIEW_HERMES_REPO"])
        if args.author_backend == "hermes"
        else None,
        effort=author_effort(),
    )
    harness_key = str(getattr(harness, "api_key", "") or "")
    secrets = tuple(dict.fromkeys(k for k in (api_key, harness_key, *extra_secrets) if k))
    return spec, harness, api_key, secrets


def _disk_preflight(args: argparse.Namespace, forge: Forge) -> bool:
    """Check free space on `args.run_root` before creating run state."""
    from outerloop.disk import check_mount

    health = check_mount(args.run_root, min_free_bytes=int(args.min_free_gb * 1024**3))
    if not health.ok():
        log.error("disk preflight failed: %s — refusing to start a run", health.describe())
        if args.issue:
            _best_effort(
                "issue report",
                lambda: forge.comment(
                    args.target,
                    args.issue,
                    "A run for this issue could not start: the orchestrator's "
                    "storage failed its disk preflight. The claim on this issue "
                    "stays until a maintainer removes the claim comment "
                    "(automated claim release is on the roadmap).",
                ),
            )
        return False
    return True


def _run_resume_from_args(
    args: argparse.Namespace,
    parser: argparse.ArgumentParser,
    forge: Forge,
    bot_auth: TokenProvider | None,
) -> int:
    """Execute a `--resume` wake directly from parsed CLI args (shared by attempt & study)."""
    from outerloop.runstate import load_record

    _attach_run_log(run_dir_of(args.run_root, args.resume))
    codex_extra = tuple(a for c in args.codex_config for a in ("-c", c))
    panel_skip = str(getattr(args, "panel_skip", "") or "")
    # a wake that is not the lease holder is a straggler (a replacement was
    # dispatched after it was cancelled, or it was armed and then lost):
    # it must not touch the run beside the holder
    other = _lease_held_by_another_job(args.run_root, args.resume)
    if other:
        print(f"run {args.resume}: wake job {other} holds the lease; this one exits")
        return 0
    from outerloop.tick import dispatch_wake_armed

    if not dispatch_wake_armed(args.run_root):
        # the operator turned dispatched wakes off after this wake was armed:
        # leave the run parked; the sweep delivers it once wakes are back on
        print(f"run {args.resume}: dispatched wakes are OFF; leaving it parked")
        _release_own_lease(args.run_root, args.resume)
        return 0

    # Reproduce the PARKED run's author, not the current fleet default: the
    # (backend, model) PAIR is persisted on the record — a fleet flip must not
    # wake a codex run as claude (or with the new fleet's model). A legacy or
    # unreadable record is treated as claude (resume_author). The key then
    # resolves for THAT backend (keys coexist).
    try:
        _wake_record: object | None = load_record(args.run_root, args.resume)
    except Exception:
        # a wake must never crash on an unreadable/odd record — fall back to
        # the claude author (resume_author), same fail-safe as the sweep
        _wake_record = None
    if end_requested(Path(args.run_root), args.resume):
        # an operator ending is pending: no new leg; the tick ends the run
        # once this wake's lease is free
        _release_own_lease(args.run_root, args.resume)
        return 0

    from outerloop.rebind import apply as apply_rebind
    from outerloop.rebind import failed_application, request_status

    if isinstance(_wake_record, RunRecord):
        pending = request_status(args.run_root, args.resume)
        rebinding = pending is not None and pending.get("status", "pending") == "pending"
        apply_failed = False
        try:
            _wake_record = apply_rebind(args.run_root, _wake_record, args.image)
        except Exception as exc:
            log.exception("run %s: rebind application failed", args.resume)
            apply_failed = True
            if pending:
                try:
                    failed_application(args.run_root, args.resume, pending["id"], exc)
                except Exception:
                    log.exception("run %s: could not record rebind failure", args.resume)
        if apply_failed or (rebinding and request_status(args.run_root, args.resume)):
            # Failed rebind deliveries, including the third failure, are refunded.
            try:
                _wake_record = load_record(args.run_root, args.resume)
                save_record(
                    Path(args.run_root),
                    dc_replace(_wake_record, wake_attempts=max(0, _wake_record.wake_attempts - 1)),
                    time.time(),
                )
            finally:
                _release_own_lease(args.run_root, args.resume)
            return 0
        if rebinding and pending and _wake_record.author_rebind_id == pending["id"]:
            args.key_file = _wake_record.author_key_file
    wake_limits = bound_limits(getattr(_wake_record, "author_limits", None))
    if wake_limits is not None:
        if args.job_minutes:
            wake_limits = capped_limits(wake_limits, args.job_minutes)
        args.max_turns = wake_limits.session_max_turns
        args.session_minutes = wake_limits.session_minutes
    try:
        explicit_model = args.model  # what the operator typed, before any env fill-in
        if not getattr(_wake_record, "author_model", "") and not args.model:
            native_model = os.environ.get("OUTERLOOP_AUTHOR_MODEL", "")
            args.model = "" if split_endpoint(native_model)[1] else native_model
        wake_backend, wake_model, wake_key_file = resume_author(
            _wake_record, args.model, args.author_backend, explicit_model
        )
    except ClaudeModelUnset as exc:
        # a claude record without a model under a codex fleet needs the
        # deployment's Claude model; release the lease this wake holds first
        _release_own_lease(args.run_root, args.resume)
        parser.error(f"parked run {args.resume}: {exc}")
    # an explicit --key-file still overrides (a manual re-run pinning a key)
    if args.key_file:
        wake_key_file = os.path.expanduser(args.key_file)
    _err = author_config_error(wake_backend, wake_model, args.image)
    if _err:
        # this wake job HOLDS the run's lease (transferred on dispatch); release
        # it before exiting so a misconfig doesn't strand the run until the TTL
        # reap (the resume_run finally below only runs once we reach it)
        _release_own_lease(args.run_root, args.resume)
        parser.error(f"parked run {args.resume}: {_err}")
    try:
        deferred = isinstance(_wake_record, RunRecord) and defer_endpoint_wake(
            args.run_root, _wake_record
        )
    except ValueError as exc:
        _release_own_lease(args.run_root, args.resume)
        parser.error(f"parked run {args.resume}: {exc}")
    if deferred:
        _release_own_lease(args.run_root, args.resume)
        return 0
    args.author_overridden = bool(getattr(_wake_record, "author_overridden", False))
    args.key_file = wake_key_file
    # the wake runs the SAME verification panel as a fresh climb, so a
    # dispatched improvement is not published unverified.
    from outerloop.study import is_study_record

    _wake_is_study = isinstance(_wake_record, RunRecord) and is_study_record(_wake_record)
    try:
        wake_lenses, wake_panel_secrets = (
            ((), ())
            if (panel_skip or _wake_is_study or not hasattr(args, "panel"))
            else _panel_lenses_from_args(args, author_backend=wake_backend, author_model=wake_model)
        )
    except ValueError as exc:
        # this wake holds the run's lease; a panel misconfiguration must not
        # strand it until the TTL reap
        _release_own_lease(args.run_root, args.resume)
        parser.error(str(exc))
    wake_api_key = ""
    wake_harness = None
    wake_spec = None
    # The editor harness is built when the wake may RESUME the session: a
    # panel is configured (a blocking finding wakes the author to revise),
    # or the park is an AUTHOR-SLEEP (that wake always resumes the session
    # with its launches' results). A panel-less candidate wake stays a pure
    # read-decide-publish job and must not require the author key.
    _wake_stage = getattr(_wake_record, "stage", None) or {}
    if (
        wake_lenses
        or _wake_stage.get("phase") == "author-sleep"
        or _wake_stage.get("submitted")
        or getattr(_wake_record, "pr_url", "")
    ):
        wake_api_key = effective_author_credential(wake_backend, wake_model, wake_key_file).key()
        if wake_api_key and wake_api_key in wake_panel_secrets:
            panel_skip = "a panel judge key is this run's author key (role separation)"
            wake_lenses = ()
        from outerloop.roles import steward_spec, study_spec

        role_spec = (
            steward_spec
            if str(getattr(_wake_record, "agent_id", "")).startswith("steward")
            else study_spec
            if _wake_is_study
            else author_spec
        )
        wake_spec = role_spec(max_turns=args.max_turns, walltime_s=args.session_minutes * 60)
        wake_harness = build_harness(
            wake_api_key,
            wake_spec,
            backend=wake_backend,
            binary=args.claude_bin if wake_backend == "claude" else args.codex_bin,
            model=wake_model,
            container_image=args.image,
            codex_extra_args=codex_extra,
            hermes_provider=os.environ.get("REVIEW_HERMES_PROVIDER", ""),
            hermes_repo=Path(os.environ["REVIEW_HERMES_REPO"])
            if wake_backend == "hermes"
            else None,
            effort=author_effort() if role_spec in (author_spec, study_spec) else "",
        )
    wake_harness_key = str(getattr(wake_harness, "api_key", "") or "")
    wake_secrets = tuple(
        dict.fromkeys(
            k for k in (*forge.secrets(), *wake_panel_secrets, wake_api_key, wake_harness_key) if k
        )
    )
    if end_requested(Path(args.run_root), args.resume):
        # requested during setup: still no new leg
        _release_own_lease(args.run_root, args.resume)
        return 0
    try:
        resumed = resume_run(
            args.run_root,
            args.resume,
            dispatch=_dispatch_settings(args),
            github=forge,
            bot_auth=bot_auth,
            now=time.time(),
            secrets=wake_secrets,
            base_branch=args.base_branch or "main",
            panel_lenses=wake_lenses,
            panel_skip=panel_skip,
            harness=wake_harness,
            spec=wake_spec,
        )
    except GitError as exc:
        # A tamper-class GitError that escaped the wake body (a TOCTOU
        # object removal past the entry guard, or a git op that reached a
        # damaged object) ends the run cleanly as a refused wake — "a
        # refused wake ends the run" — instead of crashing the job into a
        # re-park that only wakes into the same failure. A non-tamper
        # GitError (push conflict, fetch outage) propagates unchanged.
        if not _is_git_tamper(exc):
            raise
        resumed = _end_refused_wake(
            args.run_root,
            load_record(args.run_root, args.resume),
            exc,
            time.time(),
            wake_secrets,
            bot_auth,
            forge=forge,
        )
    finally:
        # This wake job HOLDS the run's lease (the sweep transferred it on
        # dispatch); release it on every exit so a re-parked run is
        # immediately eligible for the next sweep instead of waiting out the
        # TTL reap. Idempotent (no-op if no lease file).
        _release_own_lease(args.run_root, args.resume)
    label = (
        " self-reported" if getattr(_wake_record, "verification", "gate") == "self_report" else ""
    )
    print(
        f"outcome={resumed.outcome}{label} pr={resumed.pr_url or '-'} report={resumed.report_path}"
    )
    return 0


def main() -> int:
    from datetime import UTC, datetime

    from outerloop.runstate import load_record

    arm_sigterm_containment()

    parser = argparse.ArgumentParser(description="One live attempt on one benchmark.")
    # --target/--benchmark drive a fresh climb; they are read from the record
    # on a --resume wake instead, so they are optional (validated below).
    _add_common_run_args(
        parser,
        default_agent_id="agent-01",
        default_max_turns=60,
        default_session_minutes=60,
    )
    parser.add_argument("--benchmark", default="")
    parser.add_argument("--panel-skip", default="")
    parser.add_argument(
        "--panel",
        default="",
        help=(
            "pre-PR verification lenses, comma-separated kind[:backend[:model]] "
            "entries (e.g. 'verify,review' or 'verify:claude:MODEL'); only the "
            "claude backend is contained on this host so far; empty disables "
            "the panel"
        ),
    )
    parser.add_argument(
        "--panel-key-file",
        default=PANEL_KEY_DEFAULT,
        help="key file for panel judge sessions (the verifier's own key, never the author's)",
    )
    parser.add_argument(
        "--hypothesis-b64", default="", help="base64 task hypothesis (issue text, fenced)"
    )
    args = parser.parse_args()
    _apply_author_override_and_limits(args, parser)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    if not args.image and not args.uncontained:
        parser.error("--image is required (or pass --uncontained explicitly, dev only)")

    forge = forge_from_env(args.pat_file, args.github_app_file)
    bot_auth = forge.credential()

    if args.resume:
        return _run_resume_from_args(args, parser, forge, bot_auth)

    if not (args.target and args.benchmark):
        parser.error("--target and --benchmark are required for a fresh climb")

    spec, harness, _api_key, base_secrets = _resolve_fresh_author(
        args, parser, spec_fn=author_spec, extra_secrets=forge.secrets()
    )
    stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
    # the agent id keeps concurrent same-benchmark slots (the width dial's
    # portfolio case) from minting one run directory in the same second
    run_id = f"{args.benchmark}-{stamp}-{args.agent_id}"

    if not _disk_preflight(args, forge):
        return 3

    # Armed LAST, immediately before the contained region — and DISARMED
    # right after it: a run finishing inside the margin must not have the
    # alarm fire during the uncontained epilogue (print/exit).
    import signal as _signal

    armed = arm_self_deadline(args.job_minutes, args.deadline_margin_s)
    if armed:
        log.info("self-deadline armed: Terminated in %ds", armed)

    # Pre-PR panel lenses: judge sessions on the verifier's own key (separate
    # identity from the author). kind[:backend[:model]]; claude by default.
    try:
        panel_lenses, panel_secrets = _panel_lenses_from_args(
            args, author_backend=args.author_backend, author_model=args.model
        )
    except ValueError as exc:
        parser.error(str(exc))

    # The compute backend always exists (Slurm, or local); containment was
    # settled by --image/--uncontained above. Account and partition are
    # optional: empty ones use the backend's defaults.
    dispatch = _dispatch_settings(args)
    try:
        try:
            outcome = live_attempt(
                config=RunConfig(
                    target=args.target,
                    benchmark=args.benchmark,
                    agent_id=args.agent_id,
                    bot_login=forge_identity(forge),
                ),
                base_branch=args.base_branch,  # empty: live_attempt asks the forge
                run_root=args.run_root,
                run_id=run_id,
                harness=harness,
                spec=spec,
                panel_lenses=panel_lenses,
                dispatch=dispatch,
                eval_image=args.image,
                github=forge,
                bot_auth=bot_auth,
                now=time.time(),
                created=datetime.now(UTC).isoformat(),
                # the panel key joins the redaction set: judge error text can
                # echo request material like any other model error
                secrets=tuple(dict.fromkeys(k for k in (*base_secrets, *panel_secrets) if k)),
                issue_number=args.issue,
                author_backend=args.author_backend,
                author_model=args.model,
                author_overridden=args.author_overridden,
                author_limits=args.author_limits,
                author_key_file=args.key_file,
                task_hypothesis=(
                    __import__("base64").b64decode(args.hypothesis_b64).decode()
                    if args.hypothesis_b64
                    else ""
                ),
            )
        except Terminated as exc:
            # Fired in live_attempt's microseconds-wide pre-containment window:
            # any record it saved strands and the sweep ends it from Slurm
            # truth; here we only avoid dying as an unexplained traceback.
            log.error("self-deadline fired before containment: %s", exc)
            return 3
    finally:
        _signal.alarm(0)
    label = ""
    try:
        if getattr(load_record(args.run_root, run_id), "verification", "gate") == "self_report":
            label = " self-reported"
    except FileNotFoundError:
        pass
    print(
        f"outcome={outcome.outcome}{label} pr={outcome.pr_url or '-'} report={outcome.report_path}"
    )
    return 0


def _ledger_digits(record: RunRecord) -> dict[str, int]:
    digits = record.stage.get("ledger_digits")
    return (
        {str(k): v for k, v in digits.items() if isinstance(v, int)}
        if isinstance(digits, dict)
        else {}
    )


def withdraw_pr(
    run_root: Path,
    record: RunRecord,
    github: Forge,
    reason: str,
    secrets: tuple[str, ...] = (),
) -> str:
    """Journal the redacted intent before any GitHub write."""
    record = load_record(run_root, record.run_id)
    if not record.pr_url or record.ended():
        return "Withdrawal requires an open PR."
    pr = github.get_pull_request(record.target, _pr_number(record.pr_url))
    if pr.get("state") != "open" or pr.get("merged") or pr.get("merged_at"):
        return "Withdrawal requires an open PR."
    from outerloop.review import APPROVAL_PATTERN, REDACTED

    reason = APPROVAL_PATTERN.sub(REDACTED, redact(reason, secrets))
    record = dc_replace(record, stage={**record.stage, "withdraw_reason": reason})
    save_record(run_root, record, time.time())
    return ""


def end_requested(run_root: Path, run_id: str) -> bool:
    from outerloop.runstate import END_REQUEST_NAME

    return (run_dir_of(run_root, run_id) / END_REQUEST_NAME).is_file()


def end_on_request(run_root: Path, record: RunRecord, github: Forge | None, now: float) -> str:
    """End a run an operator asked to end. The caller holds the run's lease, so
    no session leg (and no publish) is in flight."""
    from outerloop.runstate import OPERATOR

    record = load_record(run_root, record.run_id)
    if record.state == ENDED or not end_requested(run_root, record.run_id):
        return ""
    if record.issue_number and github is None:
        return ""  # the issue comment needs GitHub; a later tick ends it
    finish_run(run_root, record, OPERATOR, requested_note(run_root, record.run_id), now, github)
    return OPERATOR


def requested_note(run_root: Path, run_id: str) -> str:
    from outerloop.runstate import END_REQUEST_NAME

    try:
        request = run_dir_of(run_root, run_id) / END_REQUEST_NAME
        note = json.loads(request.read_text()).get("note", "")
        return note if isinstance(note, str) else ""
    except (OSError, ValueError, AttributeError):
        return ""  # the request still stands; a damaged note never blocks the ending


def close_if_done(run_root: Path, record: RunRecord, github: Forge, now: float) -> str:
    """Finish a withdrawal intent, then route the PR ending through the run terminal."""
    from outerloop.github import GitHubError
    from outerloop.runstate import MERGED, REJECTED

    if record.state == ENDED or not record.pr_url:
        return ""
    try:
        pr = github.get_pull_request(record.target, _pr_number(record.pr_url))
    except GitHubError as exc:
        if exc.status != 404:
            raise
        pr = {"state": "closed"}
    reason = str(record.stage.get("withdraw_reason") or "")
    if reason and pr.get("state") == "open" and not (pr.get("merged") or pr.get("merged_at")):
        number = _pr_number(record.pr_url)
        body = f"{marker('withdraw')}\nAuthor withdrew: {reason}"
        if not any(c.get("body") == body for c in github.list_comments(record.target, number)):
            github.comment(record.target, number, body)
        github.close_issue(record.target, number)
        pr = github.get_pull_request(record.target, number)
    ending = (
        MERGED
        if pr.get("merged") or pr.get("merged_at")
        else REJECTED
        if pr.get("state") == "closed"
        else ""
    )
    if not ending:
        return ""
    try:
        unmeasured = observe_target(github, record.target, _ledger_digits(record))
    except Exception as exc:
        raise LedgerWriteError("branch ledger observation deferred") from exc
    note = "PR merged" if ending == MERGED else "PR closed unmerged"
    if ending == REJECTED and reason:
        note = f"Author withdrew: {reason}"
    if _pr_number(record.pr_url) in unmeasured:
        note = "PR merged; merged tree was not measured, leaderboard unchanged"
        if not any(
            has_marker(str(c.get("body", "")), "unmeasured-merge")
            for c in github.list_comments(record.target, _pr_number(record.pr_url))
        ):
            github.comment(
                record.target, _pr_number(record.pr_url), f"{marker('unmeasured-merge')}\n{note}"
            )
    finish_run(run_root, record, ending, note, now, github)
    return ending


def finish_run(
    run_root: Path,
    record: RunRecord,
    ending: str,
    note: str,
    now: float,
    github: Forge | None = None,
    *,
    forge: Forge | None = None,
    auth: TokenProvider | None = None,
    snapshot_attempted: bool = False,
    secrets: tuple[str, ...] = (),
    bot_login: str = "",
) -> None:
    """Persist the terminal, retain its report, seal its notebook and cancel jobs.

    A caller that already captured the session tree owns its snapshot attempt.
    `github` is the client that comments on the requesting issue; `forge` is
    the transport the ending workspace uses (the same client when only one is
    given, so a caller that does not want an issue comment can still pass the
    forge). Auth is separate from the client so existing issue-comment
    ownership stays intact.
    """
    from outerloop.compute import compute_from_env
    from outerloop.tick import cancel_ended_launches

    directory = run_dir_of(run_root, record.run_id)
    report = directory / "report.md"
    if not report.exists():
        report.write_text(f"# {record.task_title}\n\n{ending}: {note}\n")
    final = _clear_stage(dc_replace(record, state=ENDED, ending=ending, ending_note=note), run_root)
    jobs = set(stage_launch_job_ids(record)) | set(
        afterany_ids(str(record.stage.get("afterany") or ""))
    )
    if record.experiment_job_id:
        jobs.add(record.experiment_job_id)
    if jobs:
        final = dc_replace(
            final, stage={**final.stage, "launch_afterany": "afterany:" + ":".join(sorted(jobs))}
        )
    save_record(run_root, final, now)
    record_event(
        directory,
        "ending",
        {"state": ending, "reason": note},
        refs=file_refs(directory, report),
    )
    attest(directory, record.run_id)
    ref = str(record.stage.get("candidate_ref") or "")
    if snapshot_attempted and not ref:
        ws = None
    else:
        transport = forge or github
        credential = auth
        if credential is None and transport is not None:
            credential = transport.credential()
        if not bot_login and transport is not None:
            # A local deployment has no exported bot login to fall back on;
            # the forge carries the identity every ending commit is authored as.
            bot_login = forge_identity(transport)
        ws = Workspace(
            root=directory / "ws",
            auth=credential,
            url=(
                transport.clone_url(record.target)
                if transport is not None
                else forge_from_env().clone_url(record.target)
            ),
            channels=record.channels,
            self_agent=record.agent_id,
        )
    if ref and ws is not None:
        _best_effort(
            f"release ending snapshot for {record.run_id}",
            lambda: drop_snapshot(ws, Snapshot(commit="", tree="", ref=ref)),
            secrets,
        )
    if record.benchmark and not snapshot_attempted and ws is not None and ws.root.is_dir():
        line_ref = f"agents/{record.agent_id}"
        try:
            base_branch = str(record.stage.get("base_branch") or "")
            if not base_branch and transport is not None:
                try:
                    base_branch = transport.default_branch(record.target)
                except Exception:
                    base_branch = ""
            base_branch = base_branch or "main"
            contract = load_contract(
                contract_at(ws, str(record.stage.get("base_sha") or f"origin/{base_branch}")),
                record.target,
            )
            bench = contract.benchmark(record.benchmark)
            line_ref = _line_ref_for(bench, record.agent_id)
            _push_line_snapshot(
                ws,
                line_ref,
                record.run_id,
                ending,
                secrets,
                bot_login=bot_login,
                contract=contract,
            )
        except Exception as exc:
            _log_line_snapshot(
                "prepare",
                record.run_id,
                line_ref,
                ws.has_transport(),
                "-",
                f"failed: {type(exc).__name__}: {exc}",
                secrets,
            )
    if jobs:
        _best_effort(
            "cancel ended launches",
            lambda: cancel_ended_launches(run_root, compute_from_env(), now),
            secrets,
        )
    if github and record.issue_number:
        _best_effort(
            "ending issue comment",
            lambda: github.comment(
                record.target, record.issue_number, _ending_comment(record, ending)
            ),
            secrets,
        )


def _ending_comment(record: RunRecord, ending: str) -> str:
    """What the requesting issue is told when its run's PR merges or closes.

    Claims are what make an open issue inert: intake never re-picks a
    claimed issue, and the steward lane re-claims only after a release
    marker. So a merge says "close when satisfied — fresh work needs a
    fresh issue", and a human-closed steward PR posts its OWN release
    (honest wording; otherwise reconciliation would release it later
    as "killed or crashed").
    """
    from outerloop.steward import MAX_STEWARD_ATTEMPTS, RELEASE_MARKER

    if ending == "operator":
        # As for any ending without a PR, nothing else will resolve the issue.
        release = "" if record.pr_url else f"{RELEASE_MARKER}\n"
        return f"{release}Run `{record.run_id}` was ended by an operator."
    if ending == "merged":
        return (
            f"Pull request {record.pr_url} was merged; run `{record.run_id}` is "
            "complete. Close this issue when the request is satisfied. Leaving "
            "it open queues nothing — a claimed issue is never picked up again, "
            "so further work needs a fresh issue."
        )
    if record.agent_id.startswith("steward"):
        return (
            f"{RELEASE_MARKER}\nPull request {record.pr_url} was closed without "
            f"merging; run `{record.run_id}` ended. Claim released — the lane "
            f"retries up to {MAX_STEWARD_ATTEMPTS} total attempts, then waits "
            "for a human."
        )
    from outerloop.study import MAX_STUDY_ATTEMPTS, is_study_record

    if is_study_record(record):
        return (
            f"{RELEASE_MARKER}\nPull request {record.pr_url} was closed without "
            f"merging; study run `{record.run_id}` ended. Claim released — the lane "
            f"retries up to {MAX_STUDY_ATTEMPTS} total attempts, then waits "
            "for a human."
        )
    return (
        f"Pull request {record.pr_url} was closed without merging; run "
        f"`{record.run_id}` ended. This issue stays claimed — file a fresh "
        "issue to request another attempt."
    )


if __name__ == "__main__":
    raise SystemExit(main())
