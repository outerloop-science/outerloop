"""Contract schema and loader for a target repo's contract file (`.outerloop.yaml`).

The contract is the opt-in declaration: benchmarks, budgets, scope. The loader
enforces invariants no YAML can override (see the threat model in
docs/design/architecture.md): outerloop is never a target of itself, and the
contract file, the target's roadmap, and `.github/` are always forbidden write
paths, regardless of what `scope.allowed` says.

Contracts live in target repos and are therefore untrusted input: parsing
rejects aliases, duplicate keys, and oversized documents.
"""

from __future__ import annotations

import math
import posixpath
import re
from collections.abc import Callable, Sequence
from pathlib import Path, PurePosixPath
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, PrivateAttr, field_validator, model_validator

from outerloop import guidance_pack

SELF_REPO = "outerloop-science/outerloop"
# The contract file in the target repo; never a writable path for the agent.
CONTRACT_NAME = ".outerloop.yaml"
ALWAYS_FORBIDDEN: tuple[str, ...] = (".github", CONTRACT_NAME)
MAX_CONTRACT_BYTES = 64 * 1024
_GLOB_CHARS = set("*?[]!")

# Guidance texts are advisory and base-reviewed (same trust as the contract),
# so they are not fenced — but they are capped like every brief input.
MAX_GUIDANCE_CHARS = 8_000
# The two files a directory-mode contract reads under its guidance directory.
GUIDANCE_FILES = ("author.md", "panel.md")

# Context feeds (e.g. merged study indices such as reports/README.md) are read
# from base-ref git objects only, symlink-refused, and bounded per file and in
# total — same trust boundary as guidance.
MAX_CONTEXT_FEED_CHARS = 8_000
MAX_CONTEXT_FEEDS_TOTAL_CHARS = 16_000


def find_contract(read: Callable[[str], str | None]) -> tuple[str, str] | None:
    """The contract name and text, or None when absent."""
    text = read(CONTRACT_NAME)
    return (CONTRACT_NAME, text) if text is not None else None


def contract_in_tree(tree: Path) -> tuple[str, str] | None:
    """The contract in a checked-out tree: (name, text), or None."""
    return find_contract(lambda n: (tree / n).read_text() if (tree / n).is_file() else None)


def contract_text_in_tree(tree: Path) -> str:
    """The contract's text in a checked-out tree; raises FileNotFoundError
    naming `.outerloop.yaml` when absent."""
    found = contract_in_tree(tree)
    if found is None:
        raise FileNotFoundError(f"no contract in {tree} ({CONTRACT_NAME})")
    return found[1]


def _guidance_dir(mode: str) -> PurePosixPath:
    """The repo-relative guidance directory a contract's `guidance` names —
    `default` and `none` never reach here (they need no files). The path
    normalizer rejects escapes, globs and the git dir; `.outerloop/` is
    refused on top because it is the workspace syscall channel, which
    nothing may ever read guidance from."""
    path = normalize_path(mode)
    if path.parts[0].casefold() == ".outerloop":
        raise ScopeError(
            f"guidance must not point into .outerloop/ (the workspace syscall channel): {mode!r}"
        )
    # a research line's memory is the agent's own writable notebook, exempt
    # from the forbidden-path check (attempt.LINE_MEMORY_PATHS)
    if path.parts[0].casefold() in ("agent_memory", "agent_memory.md"):
        raise ScopeError(f"guidance must not live in the agent's line memory: {mode!r}")
    return path


def _capped(text: str, limit: int = MAX_GUIDANCE_CHARS, label: str = "guidance") -> str:
    if len(text) <= limit:
        return text
    marker = f"\n[truncated to the {label} budget]"
    return text[: max(0, limit - len(marker))].rstrip() + marker


def _context_feed_path(entry: str) -> PurePosixPath:
    """A repo-relative read-only context feed path. Rejects escapes, globs,
    `.git/`, `.outerloop/` (the workspace syscall channel), and line memory."""
    path = normalize_path(entry)
    if path.parts[0].casefold() == ".outerloop":
        raise ScopeError(
            "context_feeds must not point into .outerloop/ "
            f"(the workspace syscall channel): {entry!r}"
        )
    if path.parts[0].casefold() in ("agent_memory", "agent_memory.md"):
        raise ScopeError(f"context_feeds must not live in the agent's line memory: {entry!r}")
    return path


def read_context_feeds(
    read: Callable[[str], str | None], paths: Sequence[str]
) -> tuple[tuple[str, str], ...]:
    """Read base-ref context feed blobs (e.g. merged study indices).

    `read` fetches a repo-relative file's blob from the SAME ref/sha the
    contract was read at (never the working tree, symlink-refused). Missing
    files are skipped cleanly so a repo can declare `reports/README.md` before
    its first study merges. Because feeds are read-only base-ref git objects,
    paths under `.github/` or the roadmap are permitted, while `.outerloop/`
    (syscall channel), `.git/`, and line memory are refused. Each file is
    capped at MAX_CONTEXT_FEED_CHARS and all feeds combined at
    MAX_CONTEXT_FEEDS_TOTAL_CHARS.
    """
    out: list[tuple[str, str]] = []
    remaining = MAX_CONTEXT_FEEDS_TOTAL_CHARS
    seen: set[str] = set()
    for entry in paths:
        norm = _context_feed_path(entry)
        key = str(norm)
        if key in seen or remaining <= 0:
            continue
        seen.add(key)
        raw = read(key)
        if raw is None:
            continue
        limit = min(MAX_CONTEXT_FEED_CHARS, remaining)
        capped = _capped(raw, limit=limit, label="context feed")
        out.append((key, capped))
        remaining -= len(capped)
    return tuple(out)


def read_guidance(read: Callable[[str], str | None], mode: str) -> tuple[str, str]:
    """The (author, panel) guidance texts for a contract's `guidance` mode.

    `read` fetches a repo-relative file's blob from the SAME ref/sha the
    contract was read at — guidance is base-reviewed text with the
    contract's trust, never workspace state, so an agent cannot influence
    it (the reader must go through git objects, never the working tree, and
    refuses a symlink blob, whose text is its target rather than file
    content). `default` is the in-kernel pack (guidance_pack); `none` is
    empty; a directory mode reads `<dir>/author.md` and `<dir>/panel.md`,
    where a missing file is empty guidance — advisory, never a contract
    error. Each text is capped at MAX_GUIDANCE_CHARS."""
    if mode == "none":
        return ("", "")
    if mode == "default":
        return (guidance_pack.AUTHOR, guidance_pack.PANEL)
    base = _guidance_dir(mode)
    texts = [
        raw if raw is None else _capped(raw)
        for raw in (read(f"{base}/{name}") for name in GUIDANCE_FILES)
    ]
    return (texts[0] or "", texts[1] or "")


class ContractError(ValueError):
    """Base class for contract rejections."""


class BenchmarkNotFoundError(ContractError):
    """The run's benchmark is not in the contract (renamed or removed)."""


class SelfTargetError(ContractError):
    """Raised when a contract names outerloop itself as the target."""


class ScopeError(ContractError):
    """Raised when an allowed path is unsafe or overlaps a forbidden path."""


class _SafeLoader(yaml.SafeLoader):
    """SafeLoader that refuses alias expansion and duplicate mapping keys."""

    def compose_node(self, parent: Any, index: Any) -> Any:
        if self.check_event(yaml.events.AliasEvent):
            raise ContractError("YAML aliases are not allowed in contracts")
        return super().compose_node(parent, index)

    def construct_mapping(self, node: Any, deep: bool = False) -> dict[Any, Any]:
        seen = set()
        for key_node, _ in node.value:
            key = self.construct_object(key_node, deep=deep)
            if key in seen:
                raise ContractError(f"duplicate key in contract: {key!r}")
            seen.add(key)
        return super().construct_mapping(node, deep=deep)


class _StrictModel(BaseModel):
    # Typos in a contract must fail loudly, never be silently ignored.
    model_config = ConfigDict(extra="forbid")


class Regression(_StrictModel):
    """Sibling regression allowance, in one unit family per block.

    free_rel: fraction of the sibling's absolute baseline always allowed;
    defaults to its min_delta_rel (or zero). max_rel: optional exclusive
    hard cap. requires_gain_rel: climbed benchmark's minimum relative gain
    to unlock the interval above free_rel; requires max_rel. The absolute
    twins free/max/requires_gain use sibling/climbed metric units respectively.
    Without a cap, free is the entire allowance. All values must be finite
    and nonnegative; fractions may exceed one for unbounded metrics.
    """

    free_rel: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    max_rel: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    requires_gain_rel: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    free: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    max: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    requires_gain: float | None = Field(default=None, ge=0, allow_inf_nan=False)

    @model_validator(mode="after")
    def _bounds(self) -> Regression:
        relative = any(v is not None for v in (self.free_rel, self.max_rel, self.requires_gain_rel))
        absolute = any(v is not None for v in (self.free, self.max, self.requires_gain))
        if relative and absolute:
            raise ValueError("regression must use either relative or absolute units, not both")
        for free, cap, gain in (
            (self.free_rel, self.max_rel, self.requires_gain_rel),
            (self.free, self.max, self.requires_gain),
        ):
            if gain is not None and cap is None:
                raise ValueError("regression requires_gain requires max in the same units")
            if free is not None and cap is not None and free > cap:
                raise ValueError("regression free must be <= max")
        return self


class Benchmark(_StrictModel):
    # Slug shape only: the name reaches branch names, ledger keys, and log
    # labels — contract text must not shape refs or paths beyond a slug.
    name: str = Field(min_length=1, pattern=r"^[A-Za-z0-9_.-]{1,64}$")
    command: str = Field(min_length=1)
    metric: str = Field(min_length=1)
    direction: Literal["min", "max"]
    # Significant digits for HUMAN surfaces (PR tables, BENCHMARKS.md,
    # replies) per the benchmark's community convention. Full precision
    # lives only in results/leader.json, the machine ledger (maintainer
    # decision 2026-08-09). Display-only: comparisons always use full
    # floats, so this can never hide or fake an improvement.
    display_digits: int | None = Field(default=None, ge=2, le=12)
    # Resampled-pool benchmarks: the env var the eval reads its run seed
    # from (e.g. PILOT_REACH_SEED). When set, the orchestrator draws ONE
    # fresh seed per measurement pass and pins BOTH sides of a comparison
    # to it (paired, common random numbers), then records it in the ledger
    # row — the number becomes re-derivable instead of pool luck. Strict
    # env-var shape: this string reaches a subprocess environment. RULER
    # INVARIANT the eval must uphold: emit the seed to stdout only, never
    # persist it into the tree — a seed artifact in the workspace would be
    # readable by the solver session that runs between the paired evals
    # (the verifier's ruler read covers this).
    seed_env: str | None = Field(default=None, pattern=r"^[A-Z][A-Z0-9_]{0,63}$")
    # Expected eval duration, minutes — a HINT that turns on dispatched
    # evals (docs/design/dispatcher.md): above the in-job threshold the
    # orchestrator runs this benchmark's evals as their own jobs. Clamped
    # by dispatch.EVAL_JOB_MINUTES_CEILING (our spend cap); it governs only
    # the first eval once measured durations exist. None = in-job (today's
    # behavior).
    eval_minutes: int | None = Field(default=None, ge=1)
    # GPUs for every dispatched job of this benchmark — gate measures and
    # author launches alike. 0 (default) = CPU. A GPU benchmark needs the
    # deployment to name a GPU lane (OUTERLOOP_GPU_PARTITION, optionally
    # OUTERLOOP_GPU_ACCOUNT); without one the tick refuses to launch
    # attempts on it rather than queue evals that can never run. Per node:
    # bounded at one node's worth.
    gpus: int = Field(default=0, ge=0, le=8)
    # Nodes for every dispatched job of this benchmark. Above 1 the job holds
    # `nodes` x `gpus` GPUs and its command runs once per node with NNODES,
    # NODE_RANK, MASTER_ADDR and MASTER_PORT set (and torchrun's PET_*
    # equivalents); node 0's output is the result, and budgets charge every
    # node. Uncontained Slurm deployments only: the jail has no cross-node
    # launcher, so the tick refuses to launch attempts on it elsewhere.
    nodes: int = Field(default=1, ge=1, le=64)
    # How the gate obtains the baseline number it compares a candidate to.
    #   paired (default): re-measure the base tree next to every candidate,
    #     both under one fresh seed (common random numbers) — the noise-
    #     minimal comparison, at two evals per attempt.
    #   cached: measure the base tree ONCE per (benchmark, base sha) into a
    #     cache shared by every attempt on that base, then run only the
    #     candidate at a fresh seed. Halves eval spend; the comparison is
    #     unpaired, so the contract's min_delta must cover cross-seed noise
    #     on its own (calibrate it). The ledger row says which baseline
    #     measurement (and seed) a credited delta was taken against.
    baseline: Literal["paired", "cached"] = "paired"
    # Depth budget (docs/design/research-loop.md, "one syscall, author-directed"):
    # how many external experiment jobs the author may LAUNCH within one attempt.
    # A generous meter on actions, not a loop the kernel drives — the author
    # decides what each launch is for. Per-benchmark so "does depth pay here?"
    # is answerable per benchmark. The syscalls are CONTRACT-DRIVEN and on by
    # default wherever the deployment can deliver them (dispatch coords + a
    # resumable backend); `depth_k: 0` is a benchmark's opt-out — the tool is
    # then not offered at all. Weekly spend stays bounded by `runs_per_week`.
    depth_k: int = Field(default=10, ge=0, le=16)
    # Sleep budget, the sibling knob: how many dispatch->sleep->wake cycles the
    # author may spend. Independent of depth_k — launches meter external compute,
    # sleeps meter wake cycles (without this an author could checkpoint-refresh
    # its session clock forever and never launch). Batching is rewarded: many
    # launches under one sleep burn one sleep; a `submit` also rides one sleep.
    sleep_k: int = Field(default=20, ge=1, le=32)
    # Research lines (docs/design/research-lines.md): each agent slot works on
    # its own persistent branch `agents/<agent-id>` — checked out at run start
    # with the base branch merged in and instruction-bearing files reset to the
    # base branch's reviewed versions. Off (default) = today's fork-main-only
    # behavior; the branch substrate is inert until a contract opts in.
    lines: bool = False
    verification: Literal["gate", "self_report"] = "gate"

    # Pure loop-steering dials: how often/deep the fleet iterates and how a
    # number renders. Everything else — the command, metric, seed, GPUs,
    # walltime (it selects the execution route), direction, floors, and
    # baseline protocol — defines the measurement or the claim's meaning.
    _WORKFLOW_DIALS = frozenset({"lines", "depth_k", "sleep_k", "display_digits"})
    # the contract's target image pin, set by Contract: a different image is a
    # different ruler, so it joins the signature (absent pins leave it as before)
    _image_pin: str = PrivateAttr(default="")

    def measurement_signature(self) -> tuple:
        """The fields that determine how this benchmark is measured and what
        a claim about it means — every field EXCEPT the pure workflow dials,
        so a future field joins the signature by default and the base-sync
        skip fails toward re-measuring."""
        data = self.model_dump()
        if self.regression is None:
            data.pop("regression")
        # Preserve existing gate ledger signatures across the schema addition.
        if self.verification == "gate":
            data.pop("verification")
        if self.nodes == 1:  # every benchmark measured on one node before `nodes`
            data.pop("nodes")
        signature = [(k, repr(v)) for k, v in data.items() if k not in self._WORKFLOW_DIALS]
        if self._image_pin:
            signature.append(("environment", repr(self._image_pin)))
        return tuple(sorted(signature))

    @property
    def total_gpus(self) -> int:
        """GPUs one dispatched job of this benchmark holds: per node x nodes.
        Budgets, sweep pacing and the operator ceiling count these."""
        return self.gpus * self.nodes

    @field_validator("seed_env")
    @classmethod
    def _seed_env_never_managed(cls, value: str | None) -> str | None:
        from outerloop.orchestrator import managed_eval_env

        if value is not None and managed_eval_env(value):
            raise ValueError(
                f"seed_env must not name or prefix the evaluator's managed environment ({value!r})"
            )
        return value

    @model_validator(mode="after")
    def _gpu_benchmarks_dispatch(self) -> Benchmark:
        # GPUs only exist on dispatched jobs: the in-job evaluator runs inside
        # the CPU climb job with no allocation and no --nv, so a GPU benchmark
        # under the in-job threshold would measure on a machine with no GPU
        # (terra #174 r2). Make the contract say so up front.
        from outerloop.dispatch import should_dispatch

        if self.gpus > 0 and not should_dispatch(self.eval_minutes):
            raise ValueError(
                f"benchmark {self.name!r} asks for {self.gpus} GPU(s) but its evals "
                "would run in-job: set eval_minutes above the in-job threshold so they dispatch"
            )
        if self.nodes > 1 and not should_dispatch(self.eval_minutes):
            raise ValueError(
                f"benchmark {self.name!r} asks for {self.nodes} nodes but its evals "
                "would run in-job: set eval_minutes above the in-job threshold so they dispatch"
            )
        floor_set = (self.min_delta or 0) > 0 or (self.min_delta_rel or 0) > 0
        if self.baseline == "cached" and not floor_set:
            # an unpaired comparison has no built-in noise cancellation: the
            # floor is the only thing standing between seed luck and a record
            # — and benchmark_floor treats 0 as "no floor", so it must be > 0
            raise ValueError(
                f"benchmark {self.name!r} uses a cached baseline (unpaired comparison) "
                "but declares no positive significance floor: set min_delta or "
                "min_delta_rel (> 0) from a seed-variance calibration"
            )
        return self

    @model_validator(mode="after")
    def _regression_defaults(self) -> Benchmark:
        r = self.regression
        if r is not None and r.free is None and r.free_rel is None:
            absolute = r.max is not None or r.requires_gain is not None
            relative = r.max_rel is not None or r.requires_gain_rel is not None
            if relative or (not absolute and self.min_delta_rel is not None):
                defaults = {"free_rel": self.min_delta_rel or 0.0}
            else:
                defaults = {"free": self.min_delta or 0.0}
            self.regression = Regression.model_validate(r.model_dump() | defaults)
        return self

    # Optional sibling-only policy; never changes this benchmark's win floor.
    # Omission preserves the legacy gate and measurement signature.
    regression: Regression | None = None

    # Cross-seed noise floor. A comparison against the RECORDED best was
    # measured under a different seed, so a delta inside the floor is noise,
    # not progress; same-seed paired comparisons are exempt by construction.
    # Two forms. min_delta is absolute metric units, right for a bounded
    # metric (a success rate). min_delta_rel is a fraction of the recorded
    # level, right for an unbounded metric (wall-clock timing) whose level
    # drifts with hardware, so an absolute number goes stale. Set either or
    # both; both means the more conservative of the two applies.
    min_delta: float | None = Field(default=None, ge=0)
    # capped at 1.0: a noise floor is a small fraction (e.g. 0.13), so a
    # value above the level itself is a typo (13 meaning 13%), and a floor
    # of 13x would freeze the benchmark. A relative floor assumes a
    # non-zero level; pair it with a small absolute min_delta as a backstop
    # for a metric that can reach 0.
    min_delta_rel: float | None = Field(default=None, ge=0, le=1.0)


class SuiteAggregate(_StrictModel):
    """Unified-benchmark targets: one change is evaluated on every benchmark
    and reported per-env plus this aggregate (no cherry-picking)."""

    metric: str = Field(min_length=1)
    direction: Literal["min", "max"]


class ReviewTopup(_StrictModel):
    launches: int = Field(default=2, ge=0, le=16)
    sleeps: int = Field(default=4, ge=1, le=32)
    gpu_hours: float = Field(default=0.5, ge=0)

    def note(self, added: bool) -> str:
        when = "added when the PR opened" if added else "added when the PR opens"
        return (
            f"Review top-up {when}: {self.launches} launches, "
            f"{self.sleeps} sleeps, {self.gpu_hours:g} GPU-hours."
        )


class Budgets(_StrictModel):
    review_topup: ReviewTopup = Field(default_factory=ReviewTopup)

    def ceilings(self, bench: Benchmark, review_topup: bool) -> tuple[int, int, float]:
        topup = self.review_topup
        return (
            bench.depth_k + (topup.launches if review_topup else 0),
            bench.sleep_k + (topup.sleeps if review_topup else 0),
            self.gpu_hours_per_run + (topup.gpu_hours if review_topup else 0),
        )

    # The attempt's compute allowance, METERED at the syscall for GPU
    # benchmarks: every author launch (minutes x gpus) and a submit's two
    # paired gate evals (2 x eval walltime x gpus) draw on it, and an
    # over-budget request is refused with the numbers. The author may
    # declare its own eval walltime at submit (`submit --minutes`), so a
    # candidate whose eval runs longer is paid for out of this budget rather
    # than killed by a fixed limit — walltime is never the metric; compute
    # is priced here. 0 for CPU benchmarks (nothing to meter).
    gpu_hours_per_run: float = Field(ge=0)
    runs_per_week: int = Field(gt=0)
    # Optional per-repo shaping of the orchestrator's session/job limits.
    # These are WISHES, not grants: limits.effective_limits clamps every
    # value into orchestrator-side [floor, ceiling] bounds, so a target can
    # spend less of us, never more. Absent = orchestrator defaults.
    session_max_turns: int | None = Field(default=None, gt=0)
    session_minutes: int | None = Field(default=None, gt=0)
    attempt_job_minutes: int | None = Field(default=None, gt=0)
    followup_job_minutes: int | None = Field(default=None, gt=0)
    # Per-benchmark self-initiated cooldown, in minutes. Default (unset) is
    # the orchestrator's 6h — right for a standard research repo. An RSI /
    # hot-loop target sets 0: the loop re-dispatches back-to-back and
    # `runs_per_week` becomes the spend guard (Mengye: "for the RSI
    # experiment — no cooldown; make sure the cluster is hot"). Still
    # SERIAL per target until the width dial lands.
    attempt_cooldown_minutes: int | None = Field(default=None, ge=0)
    # THE WIDTH DIAL: concurrent self-initiated attempts per target. Default
    # (unset) = 1, today's serial behavior. A hot-loop target raises it
    # to run N authors abreast — each slot gets its own agent identity
    # (agent-01..agent-0N), so branches, ledger rows, and reports stay
    # distinct. runs_per_week and gpu_hours_per_run remain the spend guards.
    max_active_attempts: int | None = Field(default=None, ge=1)
    # The pace ceiling for an author's sweeps, in GPUs: one launch may hold at
    # most this many at once, so a sweep of N tasks runs
    # max_concurrent_gpus // gpus of them at a time (`--array=0-N%K`). Lenient
    # by design — not the cap divided by the agent count (agents rarely launch
    # at the same moment, and an idle share is wasted GPU); on a 16-GPU cap 12
    # lets one sweep use most of the machine while a sibling's job still gets
    # in. Unset: the author's own pace, the whole array by default.
    max_concurrent_gpus: int | None = Field(default=None, ge=1)


class Scope(_StrictModel):
    allowed: list[str] = Field(min_length=1)
    # Shared code paths (encoder / world model / training loop — code every
    # benchmark exercises, as opposed to env-specific solver code). A solver
    # diff touching any of these is suite-gated: the orchestrator re-measures
    # EVERY sibling benchmark on both sides and refuses credit if one
    # regresses beyond its own floor. Env-specific diffs stay cheap — only
    # their benchmark is measured.
    shared: list[str] = Field(default_factory=list)


# The ledger's old location on main. Neither role may edit these files.
RECORD_PATHS = ("BENCHMARKS.md", "results/leader.json")


class StewardScope(_StrictModel):
    """Paths the BENCHMARK STEWARD may edit: env generators, the eval
    harness, tests, and reference data — NEVER the record ledger
    (BENCHMARKS.md, results/leader.json; load_contract rejects a steward scope
    that includes them). The solver's `scope.allowed` is implicitly forbidden
    to the steward — the roles' territories must not overlap
    (collusion structure, design/meta.md) — and the always-forbidden set
    (this contract, `.github/`, the roadmap) binds the steward too."""

    allowed: list[str] = Field(min_length=1)


class StudyScope(_StrictModel):
    """Paths the STUDY role may edit (e.g. report paths plus solver/config
    paths so a study can revise model code behind new flags when a hypothesis
    weakens on wider runs). Rejects always-forbidden paths and RECORD_PATHS;
    unlike `steward`, may overlap solver `scope.allowed`."""

    allowed: list[str] = Field(min_length=1)


class StudyBudgets(_StrictModel):
    """Compute and concurrency caps for study runs.

    `gpu_hours_per_run` is an independent owner-declared per-study cap bounded
    at 1,000 GPU-hours to catch typos while allowing multi-seed full-budget
    studies. `runs_per_week` defaults to `contract.budgets.runs_per_week` when
    omitted and is clamped at or below it.
    """

    gpu_hours_per_run: float = Field(default=0.0, ge=0, le=1000, allow_inf_nan=False)
    runs_per_week: int | None = Field(default=None, gt=0)
    review_topup: ReviewTopup | None = None
    max_concurrent_gpus: int | None = Field(default=None, ge=1)
    max_active_studies: int = Field(default=1, ge=1, le=8)
    gpus: int = Field(default=0, ge=0, le=8)
    nodes: int = Field(default=1, ge=1, le=64)
    depth_k: int = Field(default=10, ge=0, le=16)
    sleep_k: int = Field(default=20, ge=1, le=32)
    session_max_turns: int | None = Field(default=None, gt=0)
    session_minutes: int | None = Field(default=None, gt=0)
    attempt_job_minutes: int | None = Field(default=None, gt=0)

    @field_validator("review_topup")
    @classmethod
    def _bounded_review_topup(cls, value: ReviewTopup | None) -> ReviewTopup | None:
        if value is not None and (not math.isfinite(value.gpu_hours) or value.gpu_hours > 1000.0):
            raise ValueError("study.budgets.review_topup.gpu_hours must be finite and <= 1000")
        return value


class StudyReport(_StrictModel):
    """Report artifact requirements and optional orchestrator-side check."""

    required_files: list[str] = Field(default_factory=list)
    index_file: str | None = Field(default=None, min_length=1)
    verify_command: str | None = Field(default=None, min_length=1)


class StudyTrigger(_StrictModel):
    """How study runs are triggered on a target repository."""

    issue_label: str = Field(
        default="outerloop:study", min_length=1, pattern=r"^[A-Za-z0-9:._-]{1,64}$"
    )


class StudyConfig(_StrictModel):
    """Optional `study:` block enabling the scientific study role."""

    scope: StudyScope
    budgets: StudyBudgets = Field(default_factory=StudyBudgets)
    report: StudyReport = Field(default_factory=StudyReport)
    context_feeds: list[str] = Field(default_factory=list)
    trigger: StudyTrigger = Field(default_factory=StudyTrigger)


class Channels(_StrictModel):
    """Kernel-mediated context sharing; all channels default to enabled."""

    siblings: bool = True
    messages: bool = True
    shared_reports: bool = True
    branches: bool = True


class Environment(_StrictModel):
    """The target-maintained image for eval and launch jobs."""

    container: str
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")

    @field_validator("container")
    @classmethod
    def _absolute_container(cls, value: str) -> str:
        if not PurePosixPath(value).is_absolute():
            raise ValueError("environment.container must be an absolute path")
        if any(ord(c) < 0x20 or ord(c) == 0x7F for c in value):
            raise ValueError("environment.container must not contain control characters")
        return value


class Contract(_StrictModel):
    environment: Environment | None = None
    channels: Channels = Field(default_factory=Channels)
    benchmarks: list[Benchmark] = Field(min_length=1)
    budgets: Budgets
    scope: Scope
    roadmap: str = Field(min_length=1)
    suite: SuiteAggregate | None = None
    steward: StewardScope | None = None
    study: StudyConfig | None = None
    # MERGE POLICY — the autonomy mode dial (docs/design/headline.md), the
    # target owner's declaration like a harness permission mode:
    #   manual (default): the bot opens PRs and arms auto-merge only when a
    #     required human review stands between arming and merging.
    #   auto: the sweep merges a clean PR at the blessed head, never arming
    #     GitHub auto-merge. The owner sets branch protection whose required
    #     checks are the repo's own CI with
    #     STRICT up-to-date enforcement (the branch must match the base —
    #     this is what closes the race where the base moves between our
    #     freshness check and a direct merge: GitHub itself refuses a
    #     stale-base merge); NO required review. The gate is the whole
    #     conscience in auto mode — the floor (min_delta), the suite
    #     no-regression phase, and the panel's VALIDITY findings all bind
    #     BEFORE publish; the panel's taste findings are advisory guidance
    #     and never block.
    merge: Literal["manual", "auto"] = "manual"
    # GUIDANCE (docs/design/agent-environment.md): which research-taste pack
    # the author brief and the panel claim carry, as advisory text labelled
    # and placed last. `default` (the in-kernel pack), `none`, or a
    # repo-relative directory holding author.md and panel.md — recommended
    # location `.github/outerloop/guidance/`, which agents can never write.
    # Read via git objects from the same ref as the contract (a symlink
    # blob is refused); a missing file is empty guidance, never a contract
    # error. Never into `.outerloop/`.
    guidance: str = "default"

    @field_validator("guidance")
    @classmethod
    def _guidance_mode(cls, value: str) -> str:
        if value not in ("default", "none"):
            _guidance_dir(value)  # raises ScopeError on anything unsafe
        return value

    @model_validator(mode="after")
    def _pin_benchmark_images(self) -> Contract:
        if self.environment is not None:
            for bench in self.benchmarks:
                bench._image_pin = self.environment.sha256
        return self

    def benchmark(self, name: str) -> Benchmark:
        for bench in self.benchmarks:
            if bench.name == name:
                return bench
        names = [bench.name for bench in self.benchmarks]
        raise BenchmarkNotFoundError(f"benchmark {name!r} not in contract ({names})")

    @field_validator("benchmarks")
    @classmethod
    def _unique_names(cls, benchmarks: list[Benchmark]) -> list[Benchmark]:
        # Benchmark names are IDENTITIES: they key branch names, ledger rows,
        # and dispatched measure/job names. A duplicate silently collides all
        # three (two measures share an eval dir; one result is lost).
        names = [b.name for b in benchmarks]
        dupes = sorted({n for n in names if names.count(n) > 1})
        if dupes:
            raise ValueError(f"duplicate benchmark name(s): {', '.join(dupes)}")
        return benchmarks


_HOST_PREFIX = re.compile(r"^(?:[a-z+]+://)?(?:[^@/]*@)?(?:www\.)?github\.com[:/]+")


def normalize_repo(target_repo: str) -> str:
    """Reduce a repo reference to `owner/name`, casefolded.

    Accepts bare `owner/name`, trailing `/` or `.git`, and any scheme/userinfo
    URL spelling, so the self-target check can't be dodged by spelling.
    """
    ref = target_repo.strip().casefold()
    ref = _HOST_PREFIX.sub("", ref)
    ref = re.sub(r"/{2,}", "/", ref).strip("/")
    if ref.endswith(".git"):
        ref = ref[: -len(".git")]
    return ref


def normalize_path(entry: str) -> PurePosixPath:
    """Normalize a scope entry, rejecting anything that can escape the repo."""
    raw = entry.strip()
    if not raw or raw in {".", "./"}:
        raise ScopeError("allowing the repository root is never permitted")
    if raw.startswith("/") or ":" in raw or "\\" in raw:
        raise ScopeError(f"path must be repo-relative and POSIX: {entry!r}")
    if _GLOB_CHARS & set(raw):
        raise ScopeError(f"glob patterns are not allowed in scope: {entry!r}")
    normalized = posixpath.normpath(raw)
    path = PurePosixPath(normalized)
    if normalized in {".", ""} or any(part == ".." for part in path.parts):
        raise ScopeError(f"path escapes the repository: {entry!r}")
    if any(part.casefold() == ".git" for part in path.parts):
        raise ScopeError(f"the git directory is never writable: {entry!r}")
    return path


def forbidden_paths(contract: Contract) -> tuple[str, ...]:
    """Write paths forbidden for this contract: the hard-coded set, the
    target's roadmap, and a guidance directory — trusted text, so agents can
    never write it, wherever the repository keeps it (like the contract)."""
    guidance = (
        () if contract.guidance in ("default", "none") else (str(_guidance_dir(contract.guidance)),)
    )
    return (*ALWAYS_FORBIDDEN, str(normalize_path(contract.roadmap)), *guidance)


def _fold(path: PurePosixPath) -> PurePosixPath:
    """Casefold components: `.GITHUB/x` must be as forbidden as `.github/x`."""
    return PurePosixPath(*[part.casefold() for part in path.parts])


def path_is_forbidden(candidate: str, contract: Contract) -> bool:
    """True if `candidate` (a repo-relative file path) may not be written.

    Component-wise and case-insensitive, so `README.mdx` is not shadowed by
    roadmap `README.md` but `.GITHUB/` is still blocked. Anything
    unnormalizable counts as forbidden.
    """
    try:
        path = _fold(normalize_path(candidate))
    except ScopeError:
        return True
    if any(part == ".git" for part in path.parts):
        return True  # never write into the git directory itself
    for forbidden in forbidden_paths(contract):
        f = _fold(PurePosixPath(forbidden))
        if path == f or f in path.parents:
            return True
    return False


def _overlaps(allowed: PurePosixPath, forbidden: PurePosixPath) -> bool:
    a, f = _fold(allowed), _fold(forbidden)
    return a == f or f in a.parents or a in f.parents


def load_contract(text: str, target_repo: str) -> Contract:
    """Parse and validate a contract for `target_repo`."""
    if normalize_repo(target_repo) == SELF_REPO:
        raise SelfTargetError("outerloop is never a valid target of itself")
    if len(text.encode()) > MAX_CONTRACT_BYTES:
        raise ContractError(f"contract exceeds {MAX_CONTRACT_BYTES} bytes")
    try:
        data = yaml.load(text, Loader=_SafeLoader)
    except ContractError:
        raise
    except (yaml.YAMLError, TypeError, ValueError) as exc:
        raise ContractError(f"unparseable contract: {type(exc).__name__}") from None
    if not isinstance(data, dict):
        raise ContractError("contract must be a YAML mapping")
    contract = Contract.model_validate(data)
    forbidden = [PurePosixPath(p) for p in forbidden_paths(contract)]
    for entry in contract.scope.allowed:
        allowed = normalize_path(entry)
        for path in forbidden:
            if _overlaps(allowed, path):
                raise ScopeError(f"allowed path {entry!r} overlaps forbidden {str(path)!r}")
    # Shared paths route the suite gate off changed paths, which are already
    # scope-checked — but a malformed entry would silently never match, so
    # the same load-time rigor applies. A shared path the agent can never
    # touch (no overlap with any allowed path) is dead config that reads as
    # protection: refused loudly, like any contract typo.
    solver_allowed = [normalize_path(entry) for entry in contract.scope.allowed]
    for entry in contract.scope.shared:
        shared = normalize_path(entry)
        for path in forbidden:
            if _overlaps(shared, path):
                raise ScopeError(f"shared path {entry!r} overlaps forbidden {str(path)!r}")
        if not any(_overlaps(shared, a) for a in solver_allowed):
            raise ScopeError(
                f"shared path {entry!r} overlaps no allowed path — the suite "
                f"gate could never trigger on it"
            )
    if contract.steward is not None:
        # same rigor as the solver scope, plus the role-separation invariant:
        # steward and solver territories must not overlap AT LOAD TIME — a
        # malformed or colliding entry is a contract error, never a
        # mid-run surprise
        solver = [normalize_path(entry) for entry in contract.scope.allowed]
        records = [PurePosixPath(p) for p in RECORD_PATHS]
        for entry in contract.steward.allowed:
            allowed = normalize_path(entry)
            for path in forbidden:
                if _overlaps(allowed, path):
                    raise ScopeError(f"steward path {entry!r} overlaps forbidden {str(path)!r}")
            for sp in solver:
                if _overlaps(allowed, sp):
                    raise ScopeError(f"steward path {entry!r} overlaps solver scope {str(sp)!r}")
            for rp in records:
                if _overlaps(allowed, rp):
                    raise ScopeError(
                        f"steward path {entry!r} overlaps the record ledger "
                        f"{str(rp)!r} (orchestrator-owned)"
                    )
    if contract.study is not None:
        # Same path-normalization rigor as solver/steward scope, rejecting
        # always-forbidden paths and RECORD_PATHS; unlike steward, study scope
        # may overlap solver scope.allowed so studies can revise model code
        # behind new flags alongside reports.
        records = [PurePosixPath(p) for p in RECORD_PATHS]
        for entry in contract.study.scope.allowed:
            allowed = normalize_path(entry)
            if allowed.parts[0].casefold() == ".outerloop":
                raise ScopeError(f"study path {entry!r} must not point into .outerloop/")
            for path in forbidden:
                if _overlaps(allowed, path):
                    raise ScopeError(f"study path {entry!r} overlaps forbidden {str(path)!r}")
            for rp in records:
                if _overlaps(allowed, rp):
                    raise ScopeError(
                        f"study path {entry!r} overlaps the record ledger "
                        f"{str(rp)!r} (orchestrator-owned)"
                    )
        study_allowed_folded = [_fold(normalize_path(e)) for e in contract.study.scope.allowed]
        report_paths = list(contract.study.report.required_files)
        if contract.study.report.index_file is not None:
            report_paths.append(contract.study.report.index_file)
        for entry in report_paths:
            rp_norm = normalize_path(entry)
            if rp_norm.parts[0].casefold() == ".outerloop":
                raise ScopeError(f"study report path {entry!r} must not point into .outerloop/")
            for path in forbidden:
                if _overlaps(rp_norm, path):
                    raise ScopeError(
                        f"study report path {entry!r} overlaps forbidden {str(path)!r}"
                    )
            for rp in records:
                if _overlaps(rp_norm, rp):
                    raise ScopeError(
                        f"study report path {entry!r} overlaps the record ledger {str(rp)!r}"
                    )
            idx = next((i for i, part in enumerate(rp_norm.parts) if "<study>" in part), None)
            if idx is not None:
                if idx == 0:
                    raise ScopeError(
                        f"study report path {entry!r} is not covered by study.scope.allowed"
                    )
                prefix = _fold(PurePosixPath(*rp_norm.parts[:idx]))
                if not any(prefix == a or a in prefix.parents for a in study_allowed_folded):
                    raise ScopeError(
                        f"study report path {entry!r} is not covered by study.scope.allowed"
                    )
            else:
                sample = _fold(rp_norm)
                if not any(sample == a or a in sample.parents for a in study_allowed_folded):
                    raise ScopeError(
                        f"study report path {entry!r} is not covered by study.scope.allowed"
                    )
        for entry in contract.study.context_feeds:
            _context_feed_path(entry)
    return contract
