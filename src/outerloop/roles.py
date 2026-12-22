"""Concrete RoleSpecs — the per-role manifests the role-runner consumes.

Each is data: instructions, skills, tools, key, scope, execution, budget, and
(for judges) an output_schema. Adding a role is a new factory here plus a
result-policy — no kernel change (docs/design/consolidation.md).
"""

from __future__ import annotations

from outerloop.review import FINDINGS_SCHEMA, ReviewResult, result_from_data
from outerloop.role_runner import RoleResult
from outerloop.rolespec import Environment, Execution, RoleSpec, SessionBudget
from outerloop.verifier import VERIFY_SCHEMA, verify_result_from_data

# Investigation plus a shell: repo-read, Bash (a judge records its verdict by
# running the syscall tool, and may run code to check a claim), and the
# harness-provided pr-context and retriever. Judges run like every other role;
# the boundary is the deployment's (container or ephemeral runner) plus the
# write-token split — the judge's session job holds at most a read-scoped token
# (not worth lifting via /proc), and the write token lives in a separate post
# job with no session next to it. Roles differ by prompt, not by tool posture.
# Every role may read the web — literature, documentation, a paper's own
# numbers. Each backend maps these two names to its native form.
_WEB_TOOLS = ("WebSearch", "WebFetch")

_JUDGE_TOOLS = ("Read", "Grep", "Glob", "Bash", "pr-context-read", "retriever", *_WEB_TOOLS)

# The full editing set: the author implements, runs tests, and self-validates
# inside its container. Execution is the role's job, not a leak.
_AUTHOR_TOOLS = ("Read", "Grep", "Glob", "Write", "Edit", "Bash", *_WEB_TOOLS)


def author_spec(
    *,
    environment: Environment = "apptainer",
    max_turns: int = 60,
    walltime_s: int = 3600,
    scope: tuple[str, ...] = (),
) -> RoleSpec:
    """The climbing author as an editing agent session.

    No output_schema: the artifact is the workspace diff plus the free-text
    research report, judged by measurement (the kernel re-runs the eval), not
    by parsing. `scope` is the contract's allowed paths; an empty tuple means
    "filled from the contract by the kernel" (attempt_once), which owns scope
    enforcement either way. Budget defaults mirror the climb CLI's.
    """
    return RoleSpec(
        name="author",
        instructions=(
            "Improve the configured benchmark: one concrete hypothesis, "
            "implemented inside the contract's allowed paths, self-validated "
            "by running the eval. Write a research report — hypothesis, what "
            "moved, negatives, one next step."
        ),
        key="author",
        tools=_AUTHOR_TOOLS,
        execution=Execution(environment=environment, can_execute=True),
        budget=SessionBudget(max_turns=max_turns, walltime_s=walltime_s),
        skills=(
            "kernel-primer",
            "plain-style",
            "hypothesis-discipline",
            "honest-method",
            "experiment-lifecycle",
            "research-report",
        ),
        scope=tuple(scope),
    )


def reviewer_spec(
    *, environment: Environment = "gh-runner", max_turns: int = 40, walltime_s: int = 1800
) -> RoleSpec:
    """The advisory reviewer as an agent session.

    Investigates the PR head and records each finding through the installed
    syscall tool (`finding` / `conclude`); the kernel reads the committed
    verdict back authoritatively (`syscall.read_verdict`, which owns the one
    canonical verdict shape — `output_schema` marks the role as a judge and
    documents the downstream shape). It edits nothing (scope None) — the
    deployment's boundary contains the session.
    """
    return RoleSpec(
        name="reviewer",
        instructions=(
            "Review the pull request for correctness and clarity. Investigate "
            "beyond the diff with the read tools. Record each finding with the "
            "installed syscall tool, then commit your verdict with its "
            "`conclude` command and end your turn."
        ),
        key="reviewer",
        tools=_JUDGE_TOOLS,
        execution=Execution(environment=environment, can_execute=True),
        budget=SessionBudget(max_turns=max_turns, walltime_s=walltime_s),
        skills=("kernel-primer", "plain-style", "review-rubric", "investigation"),
        output_schema=FINDINGS_SCHEMA,
    )


def maintainer_spec(
    *, environment: Environment = "gh-runner", max_turns: int = 80, walltime_s: int = 3600
) -> RoleSpec:
    """The maintenance scan as an agent session (docs/design/reviewer-infra.md,
    "Maintenance scan"): reads a whole default-branch checkout on a schedule
    and records cleanup, upgrade, test-health and performance items through
    the syscall tool — the reviewer's verdict shape, so lenses, summarizer and
    poster are shared. It edits nothing; the digest is advisory and the
    maintainer decides. A tree is more to read than a diff, hence the larger
    budget."""
    return RoleSpec(
        name="maintainer",
        instructions=(
            "Scan the repository for cleanup, upgrade, test-health and "
            "performance items. Measure rather than guess and cite a file and "
            "line for each. Record every item with the installed syscall tool, "
            "then commit your verdict with its `conclude` command and end your turn."
        ),
        key="reviewer",
        tools=_JUDGE_TOOLS,
        execution=Execution(environment=environment, can_execute=True),
        budget=SessionBudget(max_turns=max_turns, walltime_s=walltime_s),
        skills=("plain-style", "investigation"),
        output_schema=FINDINGS_SCHEMA,
    )


def summarizer_spec(
    *, environment: Environment = "gh-runner", max_turns: int = 15, walltime_s: int = 900
) -> RoleSpec:
    """The review summarizer: merges k lens opinions into one verdict (the
    wide first round, docs/design/reviewer-infra.md). Its brief embeds the
    opinions as data, so it needs no read tools — only the shell that runs
    the syscall tool. Small budget: the work is judgment over a page of
    JSON, not investigation."""
    return RoleSpec(
        name="summarizer",
        instructions=(
            "Merge the review opinions in your brief into one verdict: "
            "deduplicate, order blocking first, attribute lenses, and list "
            "every rejected finding with its reason in your concluding "
            "notes — never drop one silently. Record each merged finding "
            "with the installed syscall tool, then commit your verdict with "
            "its `conclude` command and end your turn."
        ),
        key="reviewer",
        tools=("Bash", *_WEB_TOOLS),
        execution=Execution(environment=environment, can_execute=True),
        budget=SessionBudget(max_turns=max_turns, walltime_s=walltime_s),
        skills=("plain-style", "review-rubric"),
        output_schema=FINDINGS_SCHEMA,
    )


def verifier_spec(
    *, environment: Environment = "gh-runner", max_turns: int = 40, walltime_s: int = 1800
) -> RoleSpec:
    """The verifier as an agent session.

    Investigates a bot PR's improvement claim — the ruler from the base
    checkout, the change from the head — and records each finding through the
    installed syscall tool (`--category` carries the gaming taxonomy; the
    kernel reads the verdict back via `syscall.read_verdict`, which owns the
    one canonical verdict shape and clamps unknown categories). It edits
    nothing (scope None), same as the reviewer."""
    return RoleSpec(
        name="verifier",
        instructions=(
            "Verify the integrity of the benchmark improvement this bot PR "
            "claims. Read the ruler from the base checkout and follow the "
            "change through the tree. Record each finding with the installed "
            "syscall tool, then commit your verdict with its `conclude` "
            "command and end your turn."
        ),
        key="verifier",
        tools=_JUDGE_TOOLS,
        execution=Execution(environment=environment, can_execute=True),
        budget=SessionBudget(max_turns=max_turns, walltime_s=walltime_s),
        skills=("kernel-primer", "plain-style", "integrity-lens", "investigation"),
        output_schema=VERIFY_SCHEMA,
    )


def steward_spec(
    *,
    environment: Environment = "apptainer",
    max_turns: int = 60,
    walltime_s: int = 3600,
    scope: tuple[str, ...] = (),
) -> RoleSpec:
    """The benchmark steward as an editing agent session.

    Its territory is the contract's `steward.allowed` (env generators, eval
    harness, tests), with the solver's scope forbidden in code — the role
    separation that makes verifier-checked stewardship trustworthy. No
    output_schema: the artifact is the env-work diff plus the report, and the
    orchestrator runs the validation ruler. `scope=()` means "filled from the
    contract by the kernel". Budget defaults mirror the steward CLI's.
    """
    return RoleSpec(
        name="steward",
        instructions=(
            "Keep the benchmarks discriminating: restore headroom, harden "
            "metrics, add evaluations — env work inside your steward "
            "territory, never the solver's code. Propose; the orchestrator "
            "validates and a human merges."
        ),
        key="steward",
        tools=_AUTHOR_TOOLS,
        execution=Execution(environment=environment, can_execute=True),
        budget=SessionBudget(max_turns=max_turns, walltime_s=walltime_s),
        skills=("kernel-primer", "plain-style", "ruler-hardening", "benchmark-design"),
        scope=tuple(scope),
    )


def study_spec(
    *,
    environment: Environment = "apptainer",
    max_turns: int = 120,
    walltime_s: int = 5400,
    scope: tuple[str, ...] = (),
) -> RoleSpec:
    """The scientific study role as an editing agent session.

    Runs multi-task or full-budget paired evaluations, aggregates deterministic
    result tables, diagnoses failures, optionally revises model or config code
    behind new flags (leaving baselines untouched and runnable), re-evaluates,
    and writes an honest report covering positive, mixed, or negative findings.
    No output_schema: the artifact is the workspace diff (reports plus any
    gated model revisions), verified by scope checks, required report files,
    optional orchestrator-side verification command, and optional panel review.
    Study PRs are always manual-merge.
    """
    return RoleSpec(
        name="study",
        instructions=(
            "Conduct a focused, iterative scientific study on the pre-vetted "
            "idea in your work order within the contract's study scope: run "
            "paired multi-task, hyperparameter, ablation, or full-budget "
            "sweeps via the repository's benchmark commands, build "
            "deterministic summary tables, inspect diagnostics, and if claims "
            "weaken at scale revise model or config code behind new flags "
            "while keeping baselines bit-identical and runnable. Stay focused "
            "on the requested study rather than proposing unrelated new ideas, "
            "and report positive, mixed, and negative findings honestly."
        ),
        key="author",
        tools=_AUTHOR_TOOLS,
        execution=Execution(environment=environment, can_execute=True),
        budget=SessionBudget(max_turns=max_turns, walltime_s=walltime_s),
        skills=(
            "kernel-primer",
            "plain-style",
            "hypothesis-discipline",
            "honest-method",
            "experiment-lifecycle",
            "research-report",
        ),
        scope=tuple(scope),
    )


def verify_result_from_role(result: RoleResult) -> ReviewResult | None:
    """The verifier result-policy: turn a role run into a postable ReviewResult
    (categories included), or None when the session produced no verdict —
    the caller posts a skip stub, never a clean read (silence must not look
    like an endorsement)."""
    if not result.ok or result.data is None:
        return None
    return verify_result_from_data(result.data)


def review_result_from_role(result: RoleResult) -> ReviewResult | None:
    """The reviewer result-policy: turn a role run into a postable ReviewResult,
    or None when the session did not hand back a verdict (error/outage — the
    caller posts a skip stub, never a clean read). The agent hands back data;
    the kernel sanitizes it (`result_from_data`) and posts it. The findings
    carry line anchors, so `format_review` places inline comments — the agent
    directs the anchor, the kernel places it."""
    if not result.ok or result.data is None:
        return None
    return result_from_data(result.data)
