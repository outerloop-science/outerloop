"""The requested lane: maintainer issues become runs.

An open issue on the target repo qualifies when its author carries repo
standing (same association gate as review comments). The tick claims at most
one per cycle by commenting a claim marker, then submits a climb job whose
task carries the issue text data-fenced; the resulting PR references the
issue, and the run's report lands back on the issue thread — the loop closes
with whoever asked (docs/design/architecture.md, "The life of a run").
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from outerloop.brief import MAX_TASK_CHARS, cap, code_fence
from outerloop.contract import Contract
from outerloop.forge import is_kernel_post
from outerloop.inbox import QUALIFYING_ASSOCIATIONS
from outerloop.markers import has_label, has_marker, marker

log = logging.getLogger(__name__)

CLAIM_MARKER = marker("claimed")
# Posted (by the bot only) to undo a claim whose run never started — a failed
# submit must not strand the issue, since the claim scan skips claimed issues.
RELEASE_MARKER = marker("claim-released")
# Rides with RELEASE_MARKER when a run failed to an API outage so it does not
# consume the per-issue attempt cap (bounded by its own outage cap).
OUTAGE_RELEASE_MARKER = marker("outage-release")
# Claim attempts per issue before intake gives up on it: a durable submit
# failure must not claim/release (and comment) forever. Same idea as the
# steward lane's MAX_STEWARD_ATTEMPTS.
MAX_INTAKE_ATTEMPTS = 3


def lane_marker(lane: str) -> str:
    """Marker tagging which lane owns a claim (e.g. `<!-- outerloop:lane-study -->`)."""
    return marker(f"lane-{lane}")


@dataclass(frozen=True)
class ClaimState:
    """Folded kernel-only claim/release state for one issue thread."""

    claimed: bool = False
    owner_lane: str = ""
    claim_time: str = ""
    attempts: int = 0
    outage_releases: int = 0


def parse_iso_timestamp(iso_timestamp: str) -> float | None:
    """Parse an ISO-8601 GitHub timestamp to unix seconds, or None if unreadable."""
    try:
        return datetime.fromisoformat(iso_timestamp.replace("Z", "+00:00")).timestamp()
    except (ValueError, AttributeError):
        return None


def issue_claim_state(comments: Sequence[dict[str, Any]], bot_login: str) -> ClaimState:
    """Fold kernel-authored claim/release comments in creation order.

    Only comments authored by the kernel (`is_kernel_post`) affect state.
    Outage releases refund an attempt while tracking their own cap.
    """
    claimed = False
    owner_lane = ""
    claim_time = ""
    attempts = 0
    outage_releases = 0
    for c in comments:
        if not is_kernel_post(c, bot_login):
            continue
        body = str(c.get("body", ""))
        if has_marker(body, "claimed"):
            claimed = True
            claim_time = str(c.get("created_at", ""))
            attempts += 1
            if has_marker(body, "lane-steward"):
                owner_lane = "steward"
            elif has_marker(body, "lane-study"):
                owner_lane = "study"
            else:
                owner_lane = ""
        if has_marker(body, "claim-released"):
            claimed = False
            owner_lane = ""
            if has_marker(body, "outage-release"):
                attempts = max(0, attempts - 1)
                outage_releases += 1
    return ClaimState(
        claimed=claimed,
        owner_lane=owner_lane,
        claim_time=claim_time,
        attempts=attempts,
        outage_releases=outage_releases,
    )


def reconcile_lane_claims(
    github: Any,
    repo: str,
    records: Sequence[Any],
    now: float,
    *,
    lane: str,
    label_match: Any,
    agent_prefix: str,
    max_attempts: int,
    bot_login: str,
    stale_s: float = 4 * 3600,
    limit: int = 2,
    live_pending_issues: set[int] | None = None,
) -> int:
    """Release orphaned claims owned by `lane` whose runs ended unmerged or went stale.

    Guards against four real races:
    1. Filters records by `r.target == repo` (shared run root safety).
    2. Never releases a claim tagged for another lane (`owner_lane != lane`), and
       never releases an unmarked legacy claim while ANY non-ENDED run exists for
       `(repo, issue_number)`.
    3. Only considers records created *after* the current claim timestamp
       (`r.created >= claim_ts - 60`), so earlier ENDED retries never cause a
       newly queued retry to look dead.
    4. Skips stale release whenever `live_pending_issues` contains the issue
       number (a queued job waiting >4h is still alive).
    """
    from outerloop.runstate import ENDED

    if not bot_login.strip():
        log.warning("reconciliation (%s): empty bot_login; refusing to scan claims", lane)
        return 0
    pending_issues = live_pending_issues or set()
    released = 0
    for issue in github.list_open_issues(repo):
        if released >= limit:
            break
        if not label_match(issue_labels(issue)):
            continue
        number = int(issue.get("number", 0))
        state = issue_claim_state(github.list_comments(repo, number), bot_login)
        if not state.claimed:
            continue
        if state.owner_lane and state.owner_lane != lane:
            continue  # claimed by another lane on a dual-labeled issue
        if number in pending_issues:
            continue  # a queued job is still live for this issue
        target_records = [r for r in records if r.target == repo and r.issue_number == number]
        if any(r.state != ENDED and r.agent_id.startswith(agent_prefix) for r in target_records):
            continue  # active lane run exists regardless of clock/setup skew
        if not state.owner_lane and any(r.state != ENDED for r in target_records):
            continue  # unmarked legacy claim with an active run in any lane
        claim_ts = parse_iso_timestamp(state.claim_time)
        mine = [
            r
            for r in target_records
            if r.agent_id.startswith(agent_prefix)
            and (claim_ts is None or r.created == 0.0 or r.created >= claim_ts - 60)
        ]
        dead = (
            bool(mine)
            and all(r.state == ENDED for r in mine)
            and not any(r.ending == "merged" for r in mine)
        )
        stale_no_record = not mine and claim_ts is not None and (now - claim_ts) > stale_s
        if dead or stale_no_record:
            github.comment(
                repo,
                number,
                f"{RELEASE_MARKER}\nThe claiming {lane} run ended without a merged PR "
                f"(killed or crashed); claim released for retry "
                f"(up to {max_attempts} total attempts).",
            )
            released += 1
    return released


@dataclass(frozen=True)
class IssueTask:
    number: int
    title: str
    body: str
    author: str
    benchmark: str  # inferred from the issue text against the contract


def infer_benchmark(text: str, contract: Contract) -> str:
    """The single contract benchmark the issue names, or "" if not exactly
    one — ambiguity is a human problem, not a guess."""
    lowered = text.casefold()
    named = [b.name for b in contract.benchmarks if b.name.casefold() in lowered]
    return named[0] if len(named) == 1 else ""


def issue_labels(issue: dict) -> set[str]:
    """The issue's label names, casefolded."""
    return {
        str(label.get("name", "")).casefold()
        for label in issue.get("labels", [])
        if isinstance(label, dict)
    }


def disqualification(issue: dict, bot_login: str, *, vouching_label: str | None = None) -> str:
    """Why this issue is not a work order, or "" when it is. A maintainer
    vouches for an issue by writing it (an OWNER, MEMBER or COLLABORATOR
    author) or, on a lane that accepts one, by setting the lane's label (only
    triage rights can). The label matters because the kernel lists issues with
    the App's token, and an App without the members permission sees a private
    org member as CONTRIBUTOR. The reason is what the skip log says."""
    author = str((issue.get("user") or {}).get("login", ""))
    if is_kernel_post(issue, bot_login):
        return "the kernel's own issue"  # research log, alarms: never orders
    if not str(issue.get("title") or "").strip():
        return "no title"
    association = str(issue.get("author_association", ""))
    if association in QUALIFYING_ASSOCIATIONS:
        return ""
    if vouching_label and has_label(issue_labels(issue), vouching_label):
        return ""
    wanted = "/".join(QUALIFYING_ASSOCIATIONS)
    if vouching_label:
        wanted += f", or the {vouching_label} label"
    return f"by {author} as {association or 'unknown'} (needs {wanted})"


def qualifying_issue(issue: dict, bot_login: str, *, vouching_label: str | None = None) -> bool:
    return not disqualification(issue, bot_login, vouching_label=vouching_label)


def pick_issue(github, repo: str, contract: Contract, bot_login: str) -> IssueTask | None:
    """The oldest qualifying, unclaimed issue that names exactly one
    benchmark. At most one — intake is deliberately slow."""
    if not bot_login.strip():
        # fail closed like the steward picker: with no identity the claim
        # scan below would see NO claims and re-claim every tick — an
        # unbounded paid loop
        log.warning("pick_issue: bot_login is blank; intake lane sits out")
        return None
    issues = sorted(github.list_open_issues(repo), key=lambda i: i.get("number", 0))
    for issue in issues:
        number = int(issue["number"])
        # every skip says why: a silent one cost a day of "why is my issue
        # not picked up" on a private org member's issue
        labels = issue_labels(issue)
        if has_label(labels, "steward"):
            log.info("issue #%s skipped: a steward work order", number)
            continue
        if contract.study is not None:
            study_label = contract.study.trigger.issue_label.casefold()
            if study_label in labels:
                log.info("issue #%s skipped: a study work order", number)
                continue
        if reason := disqualification(issue, bot_login, vouching_label="task"):
            log.info("issue #%s skipped: %s", number, reason)
            continue
        claimed = False
        attempts = 0
        for c in github.list_comments(repo, number):
            if not is_kernel_post(c, bot_login):
                continue  # only the bot's own markers count — no forged releases
            body = str(c.get("body", ""))
            if has_marker(body, "claimed"):
                claimed = True
                attempts += 1
            if has_marker(body, "claim-released"):
                claimed = False
        if claimed:
            log.info("issue #%s skipped: claimed by a run", number)
            continue
        if attempts >= MAX_INTAKE_ATTEMPTS:
            log.info("issue #%s burned %d claim attempts; needs a human look", number, attempts)
            continue
        text = f"{issue.get('title', '')}\n{issue.get('body') or ''}"
        benchmark = infer_benchmark(text, contract)
        if not benchmark:
            log.info("issue #%s names zero or several benchmarks; skipping", number)
            continue
        return IssueTask(
            number=number,
            title=str(issue.get("title") or ""),
            body=str(issue.get("body") or ""),
            author=str((issue.get("user") or {}).get("login", "")),
            benchmark=benchmark,
        )
    return None


def issue_hypothesis(task: IssueTask) -> str:
    """The task text for the brief: the maintainer's ask, data-fenced.

    The author passed the standing gate, so the REQUEST is legitimate; the
    fence marks where quoted text ends and the harness's authority resumes.
    """
    quoted = cap(f"{task.title}\n\n{task.body}".strip(), MAX_TASK_CHARS - 400)
    fence = code_fence(quoted)
    return (
        f"A maintainer (@{task.author}) opened issue #{task.number} requesting "
        f"work on the `{task.benchmark}` benchmark. Their request:\n"
        f"{fence}\n{quoted}\n{fence}\n"
        "Address the request's substance within the contract's rules."
    )
