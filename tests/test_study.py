"""Tests for the generic `study` role running as a thin mode of `attempt.py`."""

from __future__ import annotations

import json
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from outerloop.attempt import DispatchSettings, _ending_comment, resume_run
from outerloop.brief import BriefInputs, BudgetState, SessionBrief, Task, build_brief, render
from outerloop.climbboard import collect_status as board_collect_status
from outerloop.contract import (
    MAX_CONTEXT_FEED_CHARS,
    ScopeError,
    load_contract,
    read_context_feeds,
)
from outerloop.endpoints import EndpointUnavailable
from outerloop.github import Workspace, context_feeds_at
from outerloop.harness import SessionResult
from outerloop.intake import CLAIM_MARKER, RELEASE_MARKER, lane_marker, pick_issue
from outerloop.limits import effective_limits
from outerloop.orchestrator import EvalError, RunConfig, attempt_once, study_out_of_scope
from outerloop.roles import study_spec
from outerloop.rolespec import Execution, RoleSpec, RoleSpecError, SessionBudget
from outerloop.runstate import (
    ABORTED,
    ENDED,
    PARKED,
    RUNNING,
    RunRecord,
    load_record,
    save_record,
)
from outerloop.status import collect_status
from outerloop.steward import release_orphaned_claims
from outerloop.study import (
    StudyRunConfig,
    live_study,
    missing_required_files,
    pick_study_issue,
    release_orphaned_study_claims,
    study_brief,
    study_budget_ceilings,
    validate_base_ref,
    validate_study_agent_id,
)
from outerloop.tick import (
    JobWakeDispatcher,
    ServiceSpec,
    _merge_blessed_pr,
    pick_self_initiated,
    service_research_log,
    service_self_initiated,
    service_study,
    sweep,
)

BOT = "outerloop-bot"

BASE_CONTRACT = """
benchmarks:
  - name: my-bench
    command: "uv run python -m bench.eval --json"
    metric: score
    direction: max
budgets:
  gpu_hours_per_run: 4
  runs_per_week: 10
scope:
  allowed: [src/model/]
roadmap: docs/roadmap.md
"""

STUDY_CONTRACT = (
    BASE_CONTRACT
    + """study:
  scope:
    allowed: [src/model/, reports/]
  budgets:
    gpu_hours_per_run: 12
    runs_per_week: 4
    max_concurrent_gpus: 4
    max_active_studies: 2
    depth_k: 6
    sleep_k: 10
  report:
    required_files: [reports/<study>/README.md, reports/<study>/tables.md]
    index_file: reports/README.md
    verify_command: "uv run python -m bench.verify"
  context_feeds: [reports/README.md]
  trigger:
    issue_label: outerloop:study
"""
)


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True
    ).stdout


# --- 1. Contract schema, scope, and context_feeds ---


def test_legacy_contract_without_study_parses_cleanly() -> None:
    c = load_contract(BASE_CONTRACT, "owner/repo")
    assert c.study is None


def test_study_contract_parses_and_allows_solver_overlap() -> None:
    c = load_contract(STUDY_CONTRACT, "owner/repo")
    assert c.study is not None
    assert c.study.scope.allowed == ["src/model/", "reports/"]
    assert c.study.budgets.gpu_hours_per_run == 12
    assert c.study.budgets.runs_per_week == 4
    assert c.study.budgets.max_concurrent_gpus == 4
    assert c.study.budgets.max_active_studies == 2
    assert c.study.report.required_files == [
        "reports/<study>/README.md",
        "reports/<study>/tables.md",
    ]
    assert c.study.report.index_file == "reports/README.md"
    assert c.study.report.verify_command == "uv run python -m bench.verify"
    assert c.study.context_feeds == ["reports/README.md"]
    assert c.study.trigger.issue_label == "outerloop:study"


@pytest.mark.parametrize(
    "bad_block",
    [
        "study:\n  scope: {allowed: [reports/]}\n  unknown_key: 1\n",
        "study:\n  scope: {allowed: [reports/], extra: true}\n",
        "study:\n  scope: {allowed: [reports/]}\n  budgets: {bad_knob: 1}\n",
        "study:\n  scope: {allowed: [reports/]}\n  budgets: {gpu_hours_per_run: 5000}\n",
        "study:\n  scope: {allowed: [reports/]}\n  report: {bad_field: 1}\n",
        "study:\n  scope: {allowed: [reports/]}\n  trigger: {on_climb_pr_merged: true}\n",
    ],
)
def test_study_contract_rejects_unknown_fields_and_excessive_budget(bad_block: str) -> None:
    with pytest.raises(ValidationError):
        load_contract(BASE_CONTRACT + bad_block, "owner/repo")


@pytest.mark.parametrize(
    "bad_path",
    [
        ".",
        "./",
        "../outside",
        "reports/*",
        "/etc/passwd",
        ".git/config",
        ".github/workflows/",
        ".outerloop.yaml",
        "docs/roadmap.md",
        "docs/",
        ".outerloop/syscall",
        "BENCHMARKS.md",
        "results/leader.json",
        "results/",
    ],
)
def test_study_scope_rejects_forbidden_escapes_and_record_paths(bad_path: str) -> None:
    text = BASE_CONTRACT + f"study:\n  scope:\n    allowed: ['{bad_path}']\n"
    with pytest.raises(ScopeError):
        load_contract(text, "owner/repo")


def test_study_report_required_files_must_be_covered_by_study_scope() -> None:
    text = (
        BASE_CONTRACT
        + "study:\n"
        + "  scope: {allowed: [reports/]}\n"
        + "  report: {required_files: [notes/summary.md]}\n"
    )
    with pytest.raises(ScopeError, match=r"not covered by study\.scope\.allowed"):
        load_contract(text, "owner/repo")

    text_idx = (
        BASE_CONTRACT
        + "study:\n"
        + "  scope: {allowed: [reports/]}\n"
        + "  report: {index_file: other/README.md}\n"
    )
    with pytest.raises(ScopeError, match=r"not covered by study\.scope\.allowed"):
        load_contract(text_idx, "owner/repo")


@pytest.mark.parametrize(
    "bad_feed",
    [
        ".outerloop/syscall.json",
        ".outerloop",
        "agent_memory/notes.md",
        "AGENT_MEMORY.md",
        "../secret.txt",
        "reports/*.md",
        ".git/HEAD",
    ],
)
def test_context_feeds_rejects_unsafe_paths(bad_feed: str) -> None:
    text = (
        BASE_CONTRACT
        + f"study:\n  scope: {{allowed: [reports/]}}\n  context_feeds: ['{bad_feed}']\n"
    )
    with pytest.raises(ScopeError):
        load_contract(text, "owner/repo")


def test_context_feeds_reads_base_git_object_refuses_symlinks_and_caps(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    (repo / "reports").mkdir(parents=True)
    (repo / "reports" / "README.md").write_text("committed base summary\n")
    (repo / "reports" / "huge.md").write_text("x" * (MAX_CONTEXT_FEED_CHARS + 500))
    (repo / "secret.txt").write_text("SECRET_OUTSIDE\n")
    (repo / "reports" / "link.md").symlink_to("../secret.txt")
    (repo / "linked_dir").symlink_to("reports")
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init")
    base_sha = _git(repo, "rev-parse", "HEAD").strip()

    # Dirty the working tree: base git-object reader must ignore working-tree edits.
    (repo / "reports" / "README.md").write_text("DIRTY WORKING TREE INJECTION\n")

    ws = Workspace(root=repo)
    feeds = context_feeds_at(
        ws,
        base_sha,
        [
            "reports/README.md",
            "reports/link.md",
            "linked_dir/README.md",
            "reports/missing.md",
            "reports/huge.md",
        ],
    )
    by_path = dict(feeds)
    assert by_path["reports/README.md"].strip() == "committed base summary"
    assert "reports/link.md" not in by_path  # symlink file refused
    assert "linked_dir/README.md" not in by_path  # symlinked parent dir refused
    assert "reports/missing.md" not in by_path
    assert len(by_path["reports/huge.md"]) <= MAX_CONTEXT_FEED_CHARS
    assert "truncated to the context feed budget" in by_path["reports/huge.md"]

    with pytest.raises(ScopeError):
        read_context_feeds(lambda _: "x", [".outerloop/x"])


# --- 2. RoleSpec, agent_id guard, symlink parent check, and brief channel gate ---


def test_study_spec_and_agent_id_invariants() -> None:
    spec = study_spec(scope=("src/model/", "reports/"))
    assert spec.name == "study"
    assert spec.key == "author"
    assert spec.execution.can_execute is True
    assert spec.output_schema is None
    assert validate_study_agent_id("study-01") == "study-01"
    with pytest.raises(ValueError, match="study-"):
        validate_study_agent_id("agent-07")
    with pytest.raises(RoleSpecError, match="mutating tools"):
        RoleSpec(
            name="study",
            instructions="x",
            key="author",
            tools=("Read", "Bash"),
            execution=Execution(environment="apptainer", can_execute=False),
            budget=SessionBudget(max_turns=10, walltime_s=60),
        )


def test_missing_required_files_rejects_symlinked_parent_dir(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "README.md").write_text("escaped\n")
    ws_dir = tmp_path / "ws"
    (ws_dir / "reports").mkdir(parents=True)
    (ws_dir / "reports" / "s1").symlink_to(outside)

    missing = missing_required_files(
        ws_dir,
        changed=["reports/s1/README.md"],
        required=["reports/s1/README.md"],
    )
    assert missing == ["reports/s1/README.md"]


def test_study_out_of_scope_allows_solver_overlap_and_blocks_records() -> None:
    c = load_contract(STUDY_CONTRACT, "owner/repo")
    assert study_out_of_scope(["src/model/net.py", "reports/s1/README.md"], c) == []
    assert study_out_of_scope(["BENCHMARKS.md", "results/leader.json"], c) == [
        "BENCHMARKS.md",
        "results/leader.json",
    ]
    assert study_out_of_scope([".outerloop.yaml", ".github/ci.yml", "docs/roadmap.md"], c) == [
        ".outerloop.yaml",
        ".github/ci.yml",
        "docs/roadmap.md",
    ]


def test_brief_context_feeds_roundtrip_and_channel_gating() -> None:
    brief = build_brief(
        BriefInputs(
            task=Task("hyp", "my-bench", "score", "done"),
            contract_text=STUDY_CONTRACT,
            ruler="ruler",
            budget=BudgetState(4.0, 2),
            context_feeds=(("reports/README.md", "| s1 | negative |"),),
        ),
        created="2026-01-01T00:00:00Z",
    )
    assert "# Context feeds" in render(brief)
    assert SessionBrief.from_json(brief.to_json()).context_feeds == brief.context_feeds

    gated = build_brief(
        BriefInputs(
            task=Task("hyp", "my-bench", "score", "done"),
            contract_text=STUDY_CONTRACT,
            ruler="ruler",
            channels={"shared_reports": False},
            context_feeds=(("reports/README.md", "| s1 | negative |"),),
        ),
        created="2026-01-01T00:00:00Z",
    )
    assert gated.context_feeds == ()
    assert "# Context feeds" not in render(gated)


def test_attempt_once_rejects_context_feeds_on_resume_and_injects_on_fresh(tmp_path: Path) -> None:
    seen: list[str] = []

    class _AuthorHarness:
        supports_resume = True

        def run(
            self, brief_text: str, workspace: Path, resume_session_id: str | None = None
        ) -> SessionResult:
            seen.append(brief_text)
            return SessionResult(
                session_id="a1",
                final_text="No edits.",
                stop_reason="end_turn",
                is_error=False,
                cost_usd=0.0,
                num_turns=1,
                transcript_path="",
            )

    class _FakeMeasurer:
        def measure_baseline(self, *_args: Any, **_kwargs: Any) -> float:
            return 0.5

        def measure_candidate(self, *_args: Any, **_kwargs: Any) -> float:
            return 0.5

    with pytest.raises(ValueError, match="context_feeds"):
        attempt_once(
            config=RunConfig(target="owner/repo", benchmark="my-bench"),
            contract_text=STUDY_CONTRACT,
            workspace=tmp_path,
            harness=_AuthorHarness(),
            measurer=_FakeMeasurer(),  # type: ignore[arg-type]
            ruler="ruler",
            base_sha="0" * 40,
            snapshot=lambda: "0" * 40,
            changed_paths=lambda: [],
            inbox_dir=tmp_path,
            resume_session_id="sess-1",
            context_feeds=(("reports/README.md", "summary"),),
        )

    attempt_once(
        config=RunConfig(target="owner/repo", benchmark="my-bench"),
        contract_text=STUDY_CONTRACT,
        workspace=tmp_path,
        harness=_AuthorHarness(),
        measurer=_FakeMeasurer(),  # type: ignore[arg-type]
        ruler="ruler",
        base_sha="0" * 40,
        snapshot=lambda: "0" * 40,
        changed_paths=lambda: [],
        inbox_dir=tmp_path,
        created="2026-01-01T00:00:00Z",
        context_feeds=(("reports/README.md", "| prev-study | negative |"),),
    )
    assert len(seen) == 1 and "| prev-study | negative |" in seen[0]


def test_study_brief_includes_context_feeds_and_no_min_delta() -> None:
    c = load_contract(STUDY_CONTRACT, "owner/repo")
    text = study_brief(
        STUDY_CONTRACT,
        c,
        "Validate method across tasks.",
        "issue-7-validate",
        context_feeds=(("reports/README.md", "| prior | null |"),),
        guidance="Keep ablations paired.",
        syscalls=True,
        launch_budget=6,
        sleep_budget=10,
        gpu_hour_budget=12.0,
    )
    assert "Negative, null and mixed findings are acceptable" in text
    assert "reports/issue-7-validate/README.md" in text
    assert "| prior | null |" in text
    assert "Keep ablations paired." in text


# --- 3. End-to-end live_study / attempt.resume_run / sweep / human PR comments ---


@dataclass
class FakeStudyForge:
    bare: Path
    pulls: list[dict[str, Any]] = field(default_factory=list)
    comments: dict[int, list[dict[str, Any]]] = field(default_factory=dict)
    pr_comments: dict[int, list[dict[str, Any]]] = field(default_factory=dict)
    issues: list[dict[str, Any]] = field(default_factory=list)
    auto_merge_armed: list[int] = field(default_factory=list)
    disable_auto_merge_calls: list[int] = field(default_factory=list)
    disable_auto_merge_ok: bool = True
    dry_run: bool = False
    default_branch_name: str = "main"

    @property
    def name(self) -> str:
        return "Local"

    def clone_url(self, target: str) -> str:
        return self.bare.as_uri()

    def credential(self) -> None:
        return None

    def secrets(self) -> tuple[str, ...]:
        return ()

    def default_branch(self, repo: str) -> str:
        return self.default_branch_name

    def list_open_issues(self, repo: str, max_pages: int = 3) -> list[dict[str, Any]]:
        return list(self.issues)

    def list_comments(
        self, repo: str, issue_number: int, max_pages: int = 20
    ) -> list[dict[str, Any]]:
        if issue_number in self.pr_comments:
            return list(self.pr_comments[issue_number])
        return list(self.comments.get(issue_number, []))

    def list_pr_reviews(self, repo: str, number: int, max_pages: int = 10) -> list[dict[str, Any]]:
        return []

    def list_pr_review_comments(
        self, repo: str, number: int, max_pages: int = 10
    ) -> list[dict[str, Any]]:
        return []

    def list_check_runs(self, repo: str, sha: str) -> list[dict[str, Any]]:
        return []

    def comment(self, repo: str, issue_number: int, body: str) -> None:
        bucket = self.pr_comments if issue_number in self.pr_comments else self.comments
        bucket.setdefault(issue_number, []).append(
            {
                "id": 100 + len(bucket.get(issue_number, [])),
                "body": body,
                "user": {"login": BOT},
                "author_association": "NONE",
                "created_at": "2026-01-01T00:00:00Z",
            }
        )

    def create_pull(
        self,
        repo: str,
        title: str,
        head: str,
        base: str,
        body: str,
        draft: bool = False,
    ) -> str:
        number = len(self.pulls) + 1
        url = f"https://example.test/{repo}/pull/{number}"
        head_sha = _git(self.bare, "rev-parse", f"refs/heads/{head}").strip()
        self.pulls.append(
            {
                "number": number,
                "title": title,
                "head": {"ref": head, "sha": head_sha},
                "base": {"ref": base},
                "body": body,
                "draft": draft,
                "state": "open",
                "merged": False,
                "mergeable_state": "clean",
                "html_url": url,
            }
        )
        self.pr_comments.setdefault(number, [])
        return url

    def find_open_pull_for_head(
        self, repo: str, head_branch: str, base: str
    ) -> dict[str, Any] | None:
        for pr in self.pulls:
            if pr["state"] == "open" and pr["head"]["ref"] == head_branch:
                return pr
        return None

    def get_pull_request(self, repo: str, number: int) -> dict[str, Any]:
        pr = self.pulls[number - 1]
        ref = pr["head"]["ref"]
        pr["head"]["sha"] = _git(self.bare, "rev-parse", f"refs/heads/{ref}").strip()
        return pr

    def append_pull_body(self, repo: str, number: int, addendum: str) -> None:
        self.pulls[number - 1]["body"] += "\n\n" + addendum

    def branch_sha(self, repo: str, branch: str) -> str:
        return _git(self.bare, "rev-parse", f"refs/heads/{branch}").strip()

    def head_contains(self, repo: str, base: str, head: str) -> bool:
        return True

    def get_file_content(self, repo: str, path: str, ref: str) -> str | None:
        try:
            return _git(self.bare, "show", f"{ref}:{path}")
        except subprocess.CalledProcessError:
            return None

    def allowed_merge_methods(self, repo: str) -> list[str]:
        return ["MERGE"]

    def merge_pull(self, *args: Any, **kwargs: Any) -> bool:
        raise AssertionError("study PR must never self-merge")

    def arm_auto_merge_when_review_required(self, repo: str, number: int) -> bool:
        self.auto_merge_armed.append(number)
        return True

    def disable_auto_merge(self, repo: str, number: int) -> bool:
        self.disable_auto_merge_calls.append(number)
        return self.disable_auto_merge_ok

    def branch_head(self, repo: str, branch: str) -> str | None:
        return None

    def ref_for(self, repo: str, kind: str, path: str = "") -> tuple[str, str]:
        return (path, f"https://example.test/{repo}/{kind}/{path}")


@dataclass
class FakeStudyHarness:
    edits: dict[str, str]
    text: str = "Completed study across all tasks. Findings are negative on task B."
    seen_briefs: list[str] = field(default_factory=list)
    seen_resumes: list[str | None] = field(default_factory=list)
    syscalls_on_first: dict[str, Any] | None = None
    edits_on_resume: dict[str, str] = field(default_factory=dict)
    syscalls_on_resume: dict[str, Any] | None = None
    supports_resume: bool = True
    raise_on_resume: BaseException | None = None

    def run(
        self, brief_text: str, workspace: Path, resume_session_id: str | None = None
    ) -> SessionResult:
        self.seen_briefs.append(brief_text)
        self.seen_resumes.append(resume_session_id)
        if resume_session_id is not None and self.raise_on_resume is not None:
            raise self.raise_on_resume
        if resume_session_id is None and self.syscalls_on_first is not None:
            sc_dir = workspace / ".outerloop"
            sc_dir.mkdir(exist_ok=True)
            (sc_dir / "syscall.json").write_text(json.dumps(self.syscalls_on_first))
            return SessionResult(
                session_id="study-sess-1",
                final_text="Staging study experiments.",
                stop_reason="end_turn",
                is_error=False,
                cost_usd=0.0,
                num_turns=1,
                transcript_path="",
            )
        to_write = self.edits_on_resume if resume_session_id else self.edits
        for rel, content in to_write.items():
            path = workspace / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content)
        if resume_session_id is not None and self.syscalls_on_resume is not None:
            sc_dir = workspace / ".outerloop"
            sc_dir.mkdir(exist_ok=True)
            (sc_dir / "syscall.json").write_text(json.dumps(self.syscalls_on_resume))
        return SessionResult(
            session_id=resume_session_id or "study-sess-1",
            final_text=self.text,
            stop_reason="end_turn",
            is_error=False,
            cost_usd=0.0,
            num_turns=1,
            transcript_path="",
        )


@dataclass
class FakeStudyEvaluator:
    should_fail: bool = False
    commands: list[str] = field(default_factory=list)

    def check(self, workspace: Path, command: str) -> None:
        self.commands.append(command)
        if self.should_fail:
            raise EvalError("table mismatch in verify_command")


def _seed_study_repo(tmp_path: Path, contract_text: str = STUDY_CONTRACT) -> Path:
    seed = tmp_path / "seed"
    (seed / "src" / "model").mkdir(parents=True)
    (seed / "docs").mkdir()
    (seed / "reports").mkdir()
    (seed / "results").mkdir()
    (seed / ".outerloop.yaml").write_text(contract_text)
    (seed / "docs" / "roadmap.md").write_text("# roadmap\n")
    (seed / "src" / "model" / "net.py").write_text("BASELINE = 1\n")
    (seed / "reports" / "README.md").write_text("# Studies\n| slug | outcome |\n| --- | --- |\n")
    (seed / "results" / "leader.json").write_text("{}\n")
    _git(seed, "init", "-q", "-b", "main")
    _git(seed, "-c", "user.name=t", "-c", "user.email=t@t", "add", "-A")
    _git(seed, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "seed")
    bare = tmp_path / "origin.git"
    subprocess.run(
        ["git", "-C", str(tmp_path), "clone", "-q", "--bare", str(seed), str(bare)], check=True
    )
    return bare


class _FakeCompute:
    def __init__(self) -> None:
        self.submitted: list[Any] = []

    def submit(self, job: Any) -> str:
        self.submitted.append(job)
        return str(100 + len(self.submitted))

    def status(self, job_id: str) -> str:
        return "PENDING"

    def cancel(self, job_id: str) -> bool:
        return True


def test_live_study_negative_never_auto_merges_and_sweep_stays_quiet(tmp_path: Path) -> None:
    auto_contract = STUDY_CONTRACT + "merge: auto\n"
    bare = _seed_study_repo(tmp_path, auto_contract)
    forge = FakeStudyForge(bare=bare)
    harness = FakeStudyHarness(
        edits={
            "reports/neg-study/README.md": "# Negative finding\nEffect vanished at full budget.\n",
            "reports/neg-study/tables.md": "| arm | score |\n| base | 0.50 |\n| v1 | 0.49 |\n",
            "reports/README.md": "# Studies\n| slug | outcome |\n| neg-study | negative |\n",
            "src/model/net.py": "BASELINE = 1\nOPT_FLAG = False\n",
        },
        text="Negative result: v1 did not beat base on full budget.",
    )
    evaluator = FakeStudyEvaluator()
    run_root = tmp_path / "runs-root"

    outcome = live_study(
        config=StudyRunConfig(target="owner/repo", bot_login=BOT, study_slug="neg-study"),
        run_root=run_root,
        run_id="study-neg-1",
        harness=harness,
        evaluator=evaluator,
        github=forge,  # type: ignore[arg-type]
        bot_auth=None,
        now=1000.0,
        issue_number=7,
        work_order="Test v1 on full budget.",
    )

    assert outcome.outcome == "studied"
    assert outcome.pr_url == "https://example.test/owner/repo/pull/1"
    assert evaluator.commands == ["uv run python -m bench.verify"]
    assert forge.auto_merge_armed == []
    rec = load_record(run_root, "study-neg-1")
    # PR-parked study record MUST have cleared deadline & job_id so sweep stays quiet!
    assert rec.state == PARKED
    assert rec.deadline == 0.0
    assert rec.experiment_job_id == ""
    assert rec.terminal_seen == 0.0
    assert rec.wake_attempts == 0
    assert rec.auto_blessed_head == ""
    assert rec.stage["role"] == "study"
    assert rec.stage["study_slug"] == "neg-study"
    assert "# Context feeds" in harness.seen_briefs[0]

    # Real sweep 48h later: MUST NOT wake, merge, or abort the open study PR!
    woken_calls: list[tuple[str, str]] = []

    class _RecorderDispatcher:
        def dispatch(self, record: RunRecord, reason: str) -> str:
            woken_calls.append((record.run_id, reason))
            return ""

    report = sweep(
        run_root,
        _FakeCompute(),  # type: ignore[arg-type]
        _RecorderDispatcher(),
        now=1000.0 + 48 * 3600,
        github=forge,
        bot_login=BOT,
    )
    assert woken_calls == []
    assert report.woken == ()
    assert report.stuck == ()
    assert load_record(run_root, "study-neg-1").state == PARKED

    # Defense in depth: _merge_blessed_pr refuses even when auto_blessed_head matches
    # the ACTUAL PR head on a clean PR under `merge: auto` and without the `study-` prefix,
    # AND posts no self-merge-status spam comment!
    pr_live = forge.get_pull_request("owner/repo", 1)
    pr_live["mergeable_state"] = "clean"
    actual_head = pr_live["head"]["sha"]
    forged_rec = RunRecord(
        **{**rec.__dict__, "agent_id": "other-01", "auto_blessed_head": actual_head}
    )
    save_record(run_root, forged_rec, 2000.0)
    comments_before = len(forge.comments.get(1, [])) + len(forge.pr_comments.get(1, []))
    assert (
        _merge_blessed_pr(
            run_root,
            forged_rec,
            forge,
            pr_live,
            "tick:1",
            2001.0,
            BOT,
        )
        is False
    )
    comments_after = len(forge.comments.get(1, [])) + len(forge.pr_comments.get(1, []))
    assert comments_after == comments_before


def test_human_pr_comment_on_open_study_pr_wakes_and_updates(tmp_path: Path) -> None:
    bare = _seed_study_repo(tmp_path)
    forge = FakeStudyForge(bare=bare)
    harness = FakeStudyHarness(
        edits={
            "reports/pr-study/README.md": "# Report v1\n",
            "reports/pr-study/tables.md": "| a | 1 |\n",
            "reports/README.md": "# Studies\n| pr-study | mixed |\n",
        },
        text="Initial study complete.",
    )
    run_root = tmp_path / "runs-root"
    first = live_study(
        config=StudyRunConfig(target="owner/repo", bot_login=BOT, study_slug="pr-study"),
        run_root=run_root,
        run_id="study-pr-1",
        harness=harness,
        evaluator=FakeStudyEvaluator(),
        github=forge,  # type: ignore[arg-type]
        bot_auth=None,
        now=1000.0,
    )
    assert first.outcome == "studied"
    assert len(forge.pulls) == 1

    # Human posts a review comment on the open study PR.
    forge.pr_comments[1].append(
        {
            "id": 501,
            "body": "Please add a confidence interval note to README.md.",
            "user": {"login": "alice"},
            "author_association": "OWNER",
            "created_at": "2026-01-02T00:00:00Z",
        }
    )

    # Sweep detects the human comment and dispatches via JobWakeDispatcher -> outerloop.attempt!
    compute = _FakeCompute()
    spec = ServiceSpec(
        account="my-account",
        partition="cpu",
        run_root=run_root,
        image="",
        home=tmp_path,
        bot_login=BOT,
        target="owner/repo",
        panel="verify,review",
    )
    dispatcher = JobWakeDispatcher(compute=compute, spec=spec, now=2000.0)  # type: ignore[arg-type]
    sw = sweep(run_root, compute, dispatcher, now=2000.0, github=forge, bot_login=BOT)  # type: ignore[arg-type]
    assert len(sw.woken) == 1 and sw.woken[0][0] == "study-pr-1"
    assert "-m outerloop.attempt --resume study-pr-1" in compute.submitted[0].command
    assert "--panel" not in compute.submitted[0].command

    # Resume runs through attempt.resume_run, updates README + submits, pushes to PR, re-parks!
    resume_harness = FakeStudyHarness(
        edits={},
        edits_on_resume={
            "reports/pr-study/README.md": "# Report v2\nAdded 95% CI.\n",
        },
        syscalls_on_resume={"type": "sleep", "submit": True, "report": "Added CI note."},
        text="Updated README with confidence interval.",
    )
    resumed = resume_run(
        run_root,
        "study-pr-1",
        dispatch=DispatchSettings(compute=compute, image="", account="", partition=""),  # type: ignore[arg-type]
        github=forge,  # type: ignore[arg-type]
        bot_auth=None,
        now=2100.0,
        harness=resume_harness,
        spec=study_spec(),
        study_evaluator=FakeStudyEvaluator(),
    )
    assert resumed.outcome == "studied"
    assert "Added CI note." in forge.pulls[0]["body"]
    assert "confidence interval" in resume_harness.seen_briefs[0]
    after = load_record(run_root, "study-pr-1")
    assert after.state == PARKED
    assert after.deadline == 0.0
    assert after.auto_blessed_head == ""


def test_study_park_wake_redacts_why_and_detects_workspace_drift_and_outage(tmp_path: Path) -> None:
    bare = _seed_study_repo(tmp_path)
    forge = FakeStudyForge(bare=bare)
    run_root = tmp_path / "runs-root"
    compute = _FakeCompute()
    dispatch = DispatchSettings(compute=compute, image="", account="", partition="")  # type: ignore[arg-type]
    secret = "sk-super-secret-token-9999"

    harness = FakeStudyHarness(
        edits={},
        syscalls_on_first={
            "type": "sleep",
            "launches": [
                {
                    "name": "cell-a",
                    "command": "echo 'cell-a-score=0.77'",
                    "minutes": 5,
                    "artifacts": [],
                    "why": f"eval with {secret}",
                }
            ],
        },
        edits_on_resume={
            "reports/pw/README.md": "# Report\nObserved 0.77.\n",
            "reports/pw/tables.md": "| arm | score |\n| a | 0.77 |\n",
            "reports/README.md": "# Studies\n| pw | positive |\n",
        },
        text="Finished after inspecting cell-a (0.77).",
    )
    limits_dict = {
        "session_max_turns": 40,
        "session_minutes": 30,
        "attempt_job_minutes": 50,
        "followup_job_minutes": 50,
    }
    first = live_study(
        config=StudyRunConfig(target="owner/repo", bot_login=BOT, study_slug="pw"),
        run_root=run_root,
        run_id="study-pw-1",
        harness=harness,
        evaluator=FakeStudyEvaluator(),
        github=forge,  # type: ignore[arg-type]
        bot_auth=None,
        now=1000.0,
        secrets=(secret,),
        author_backend="codex",
        author_model="test-codex-model",
        author_limits=limits_dict,
        dispatch=dispatch,
    )
    assert first.outcome == "parked"
    parked = load_record(run_root, "study-pw-1")
    assert parked.state == PARKED
    assert parked.stage["phase"] == "author-sleep"
    assert parked.author_backend == "codex"
    assert parked.author_model == "test-codex-model"
    assert parked.author_limits is not None
    assert parked.author_limits["session_max_turns"] == 40
    # Secret in launch `why` MUST be redacted in stage & launch log
    assert secret not in json.dumps(parked.stage)

    # JobWakeDispatcher preserves persisted limits & routes to attempt --resume without panel
    spec = ServiceSpec(
        account="my-account",
        partition="cpu",
        run_root=run_root,
        image="",
        home=tmp_path,
        bot_login=BOT,
        target="owner/repo",
        panel="verify,review",
    )
    dispatcher = JobWakeDispatcher(compute=compute, spec=spec, now=1200.0)  # type: ignore[arg-type]
    dispatcher.dispatch(parked, "experiment terminal")
    wake_cmd = compute.submitted[-1].command
    assert "-m outerloop.attempt --resume study-pw-1" in wake_cmd
    assert "--max-turns 40" in wake_cmd
    assert "--session-minutes 30" in wake_cmd
    assert "--panel" not in wake_cmd

    # Simulate completed launch output
    ev_dir = run_root / "runs" / "study-pw-1" / "eval-launch-cell-a"
    ev_dir.mkdir(parents=True, exist_ok=True)
    (ev_dir / "exit-code").write_text("0\n")
    (ev_dir / "stdout").write_text("cell-a-score=0.77\n")
    (ev_dir / "stderr").write_text("")

    # Transient EndpointUnavailable on wake MUST re-park cleanly (not abort!)
    outage_harness = FakeStudyHarness(
        edits={},
        raise_on_resume=EndpointUnavailable("local-ep", "503 unavailable"),
    )
    parked_again = resume_run(
        run_root,
        "study-pw-1",
        dispatch=dispatch,
        github=forge,  # type: ignore[arg-type]
        bot_auth=None,
        now=1400.0,
        secrets=(secret,),
        harness=outage_harness,
        spec=study_spec(),
        study_evaluator=FakeStudyEvaluator(),
    )
    assert parked_again.outcome == "parked"
    assert load_record(run_root, "study-pw-1").state == PARKED

    # Normal wake completes study and publishes PR with redacted launch `why`
    second = resume_run(
        run_root,
        "study-pw-1",
        dispatch=dispatch,
        github=forge,  # type: ignore[arg-type]
        bot_auth=None,
        now=1500.0,
        secrets=(secret,),
        harness=harness,
        spec=study_spec(),
        study_evaluator=FakeStudyEvaluator(),
    )
    assert second.outcome == "studied"
    assert "cell-a-score=0.77" in harness.seen_briefs[1]
    assert secret not in forge.pulls[0]["body"]
    assert "Experiments" in forge.pulls[0]["body"]

    # Workspace drift check on a fresh parked study run: mutating ws while parked aborts!
    drift_harness = FakeStudyHarness(
        edits={},
        syscalls_on_first={
            "type": "sleep",
            "launches": [
                {"name": "cell-b", "command": "echo ok", "minutes": 5, "artifacts": [], "why": "b"}
            ],
        },
    )
    live_study(
        config=StudyRunConfig(target="owner/repo", bot_login=BOT, study_slug="drift"),
        run_root=run_root,
        run_id="study-drift-1",
        harness=drift_harness,
        evaluator=FakeStudyEvaluator(),
        github=forge,  # type: ignore[arg-type]
        bot_auth=None,
        now=1600.0,
        dispatch=dispatch,
    )
    # Tamper with workspace while parked
    (run_root / "runs" / "study-drift-1" / "ws" / "src" / "model" / "net.py").write_text(
        "TAMPERED_WHILE_PARKED = 1\n"
    )
    drifted = resume_run(
        run_root,
        "study-drift-1",
        dispatch=dispatch,
        github=forge,  # type: ignore[arg-type]
        bot_auth=None,
        now=1700.0,
        harness=drift_harness,
        spec=study_spec(),
        study_evaluator=FakeStudyEvaluator(),
    )
    assert drifted.outcome == "attempt-error"
    drifted_rec = load_record(run_root, "study-drift-1")
    assert drifted_rec.state == ENDED and drifted_rec.ending == ABORTED
    assert "drifted while parked" in drifted_rec.ending_note


def test_base_ref_cannot_hijack_contract_or_smuggle_out_of_scope_files(tmp_path: Path) -> None:
    bare = _seed_study_repo(tmp_path)
    # Push an untrusted branch that tries to widen .outerloop.yaml and touch .github/
    work = tmp_path / "untrusted"
    subprocess.run(["git", "clone", "-q", str(bare), str(work)], check=True)
    _git(work, "checkout", "-q", "-b", "untrusted-pr")
    (work / ".github").mkdir(exist_ok=True)
    (work / ".github" / "evil.yml").write_text("name: hijacked\n")
    (work / ".outerloop.yaml").write_text(
        STUDY_CONTRACT.replace("allowed: [src/model/, reports/]", "allowed: [src/, reports/]")
    )
    _git(work, "-c", "user.name=t", "-c", "user.email=t@t", "add", "-A")
    _git(work, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "untrusted")
    _git(work, "push", "-q", "origin", "untrusted-pr")

    forge = FakeStudyForge(bare=bare)
    harness = FakeStudyHarness(
        edits={
            "reports/br/README.md": "# Report\n",
            "reports/br/tables.md": "| a | 1 |\n",
            "reports/README.md": "# Studies\n| br | ok |\n",
        }
    )
    run_root = tmp_path / "runs-root"
    outcome = live_study(
        config=StudyRunConfig(
            target="owner/repo", bot_login=BOT, study_slug="br", base_ref="untrusted-pr"
        ),
        run_root=run_root,
        run_id="study-baseref-1",
        harness=harness,
        evaluator=FakeStudyEvaluator(),
        github=forge,  # type: ignore[arg-type]
        bot_auth=None,
        now=1000.0,
    )
    # Contract was loaded from trusted origin/main, AND full diff vs origin/main caught .github/!
    assert outcome.outcome == "scope-violation"
    assert forge.pulls == []
    rec = load_record(run_root, "study-baseref-1")
    assert rec.state == ENDED and rec.ending == ABORTED
    assert ".github/evil.yml" in rec.ending_note or ".outerloop.yaml" in rec.ending_note

    # Case 2: untrusted --base-ref widens study.scope to include `notes/` (NOT always-forbidden)
    # and drops required_files + verify_command; trusted origin/main contract must still win!
    work2 = tmp_path / "untrusted-widen"
    subprocess.run(["git", "clone", "-q", str(bare), str(work2)], check=True)
    _git(work2, "checkout", "-q", "-b", "untrusted-widen")
    (work2 / "notes").mkdir(exist_ok=True)
    (work2 / "notes" / "extra.md").write_text("outside trusted study scope\n")
    (work2 / ".outerloop.yaml").write_text(
        STUDY_CONTRACT.replace(
            "allowed: [src/model/, reports/]", "allowed: [src/model/, reports/, notes/]"
        )
        .replace('verify_command: "uv run python -m bench.verify"', "")
        .replace(
            "required_files: [reports/<study>/README.md, reports/<study>/tables.md]",
            "required_files: []",
        )
    )
    _git(work2, "-c", "user.name=t", "-c", "user.email=t@t", "add", "-A")
    _git(work2, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "widen scope")
    _git(work2, "push", "-q", "origin", "untrusted-widen")

    out_widen = live_study(
        config=StudyRunConfig(
            target="owner/repo", bot_login=BOT, study_slug="widen", base_ref="untrusted-widen"
        ),
        run_root=run_root,
        run_id="study-baseref-widen",
        harness=FakeStudyHarness(
            edits={
                "reports/widen/README.md": "# Report\n",
                "reports/widen/tables.md": "| a | 1 |\n",
                "reports/README.md": "# Studies\n| widen | ok |\n",
            }
        ),
        evaluator=FakeStudyEvaluator(),
        github=forge,  # type: ignore[arg-type]
        bot_auth=None,
        now=1001.0,
    )
    assert out_widen.outcome == "scope-violation"
    rec_widen = load_record(run_root, "study-baseref-widen")
    assert "notes/extra.md" in rec_widen.ending_note

    # Case 3: in-scope starting ref whose untrusted contract tried to drop required_files and
    # verify_command — trusted origin/main's required_files and verify_command must still run!
    work3 = tmp_path / "untrusted-gate"
    subprocess.run(["git", "clone", "-q", str(bare), str(work3)], check=True)
    _git(work3, "checkout", "-q", "-b", "untrusted-gate")
    (work3 / "src" / "model" / "net.py").write_text("BASELINE = 2\n")
    _git(work3, "-c", "user.name=t", "-c", "user.email=t@t", "add", "-A")
    _git(work3, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "in-scope change")
    _git(work3, "push", "-q", "origin", "untrusted-gate")

    ev3 = FakeStudyEvaluator()
    out_gate = live_study(
        config=StudyRunConfig(
            target="owner/repo", bot_login=BOT, study_slug="gatechk", base_ref="untrusted-gate"
        ),
        run_root=run_root,
        run_id="study-baseref-gate",
        harness=FakeStudyHarness(edits={"reports/gatechk/README.md": "# Missing tables\n"}),
        evaluator=ev3,
        github=forge,  # type: ignore[arg-type]
        bot_auth=None,
        now=1002.0,
    )
    assert out_gate.outcome == "study-gate-failed"
    assert "reports/gatechk/tables.md" in load_record(run_root, "study-baseref-gate").ending_note
    assert ev3.commands == []  # failed missing_required_files before verify_command

    ev4 = FakeStudyEvaluator()
    out_ok = live_study(
        config=StudyRunConfig(
            target="owner/repo", bot_login=BOT, study_slug="gateok", base_ref="untrusted-gate"
        ),
        run_root=run_root,
        run_id="study-baseref-ok",
        harness=FakeStudyHarness(
            edits={
                "reports/gateok/README.md": "# Report\n",
                "reports/gateok/tables.md": "| a | 1 |\n",
                "reports/README.md": "# Studies\n| gateok | ok |\n",
            }
        ),
        evaluator=ev4,
        github=forge,  # type: ignore[arg-type]
        bot_auth=None,
        now=1003.0,
    )
    assert out_ok.outcome == "studied"
    assert ev4.commands == ["uv run python -m bench.verify"]


def test_live_study_vetoes_scope_missing_report_and_verify_failure(tmp_path: Path) -> None:
    bare = _seed_study_repo(tmp_path)
    run_root = tmp_path / "runs-root"

    # 1. Out-of-scope edit
    forge1 = FakeStudyForge(bare=bare)
    out1 = live_study(
        config=StudyRunConfig(target="owner/repo", bot_login=BOT, study_slug="s1"),
        run_root=run_root,
        run_id="study-scope-1",
        harness=FakeStudyHarness(
            edits={
                "reports/s1/README.md": "ok\n",
                "reports/s1/tables.md": "ok\n",
                "reports/README.md": "ok\n",
                "docs/roadmap.md": "hijacked\n",
            }
        ),
        evaluator=FakeStudyEvaluator(),
        github=forge1,  # type: ignore[arg-type]
        bot_auth=None,
        now=1000.0,
        issue_number=9,
    )
    assert out1.outcome == "scope-violation"
    assert forge1.pulls == []
    assert any("claim-released" in c["body"] for c in forge1.comments[9])

    # 2. Missing required report file
    forge2 = FakeStudyForge(bare=bare)
    out2 = live_study(
        config=StudyRunConfig(target="owner/repo", bot_login=BOT, study_slug="s2"),
        run_root=run_root,
        run_id="study-missing-1",
        harness=FakeStudyHarness(edits={"reports/s2/README.md": "# Report\n"}),
        evaluator=FakeStudyEvaluator(),
        github=forge2,  # type: ignore[arg-type]
        bot_auth=None,
        now=1000.0,
        issue_number=10,
    )
    assert out2.outcome == "study-gate-failed"
    assert forge2.pulls == []
    rec2 = load_record(run_root, "study-missing-1")
    assert "reports/s2/tables.md" in rec2.ending_note
    assert "reports/README.md" in rec2.ending_note

    # 3. Failing verify_command
    forge3 = FakeStudyForge(bare=bare)
    out3 = live_study(
        config=StudyRunConfig(target="owner/repo", bot_login=BOT, study_slug="s3"),
        run_root=run_root,
        run_id="study-verify-1",
        harness=FakeStudyHarness(
            edits={
                "reports/s3/README.md": "# Report\n",
                "reports/s3/tables.md": "| a | 1 |\n",
                "reports/README.md": "# Studies\n| s3 | ok |\n",
            }
        ),
        evaluator=FakeStudyEvaluator(should_fail=True),
        github=forge3,  # type: ignore[arg-type]
        bot_auth=None,
        now=1000.0,
        issue_number=11,
    )
    assert out3.outcome == "study-gate-failed"
    assert forge3.pulls == []
    assert load_record(run_root, "study-verify-1").ending == ABORTED


# --- 4. Cross-lane isolation, shared claim reconciler, board/status/log, CLI ---


def test_cross_lane_isolation_weekly_cap_and_open_pr_slot(tmp_path: Path) -> None:
    c = load_contract(STUDY_CONTRACT, "owner/repo")
    run_root = tmp_path / "tick-root"

    base_now = 100_000.0
    # Active running study does NOT block climb lane or eat climb's runs_per_week!
    save_record(
        run_root,
        RunRecord(
            run_id="study-active-1",
            target="owner/repo",
            task_title="study: active",
            state=RUNNING,
            agent_id="study-01",
            created=base_now,
            updated=base_now,
            stage={"role": "study", "study_slug": "active"},
        ),
        now=base_now,
    )
    records = [load_record(run_root, "study-active-1")]
    assert pick_self_initiated(records, c, "owner/repo", now=base_now + 5.0) == "my-bench"

    compute = _FakeCompute()
    spec = ServiceSpec(
        account="my-account",
        partition="cpu",
        run_root=run_root,
        image="",
        home=tmp_path,
        bot_login=BOT,
        target="owner/repo",
        panel="",
    )
    limits = effective_limits(c.budgets)
    climb_job = service_self_initiated(
        run_root,
        compute,  # type: ignore[arg-type]
        spec,
        c,
        base_now + 5.0,
        limits=limits,
        dry_run=True,
        records=records,
    )
    assert climb_job == ("my-bench", "dry-run")

    # Open study PR waiting on a human does NOT consume max_active_studies!
    c_one = load_contract(
        STUDY_CONTRACT.replace("max_active_studies: 2", "max_active_studies: 1"), "owner/repo"
    )
    save_record(
        run_root,
        RunRecord(
            run_id="study-pr-open",
            target="owner/repo",
            task_title="study: pr-open",
            state=PARKED,
            agent_id="study-01",
            pr_url="https://example.test/owner/repo/pull/1",
            created=1000.0,
            updated=1000.0,
            stage={"role": "study", "study_slug": "pr-open"},
        ),
        now=1000.0,
    )
    issue = {
        "number": 21,
        "title": "Run second study",
        "body": "Compare baseline vs v2.",
        "user": {"login": "alice"},
        "author_association": "OWNER",
        "labels": [{"name": "outerloop:study"}],
    }
    forge = FakeStudyForge(bare=tmp_path, issues=[issue])
    assert pick_issue(forge, "owner/repo", c_one, BOT) is None  # climb intake skips study label
    res = service_study(
        run_root,
        forge,
        compute,  # type: ignore[arg-type]
        spec,
        1010.0,
        c_one,
        records=[load_record(run_root, "study-pr-open")],
    )
    assert res is not None and res[0] == "study-issue-21"

    # Study enforces its own runs_per_week (4): 4 recent study runs block a 5th!
    four_studies = [
        RunRecord(
            run_id=f"study-w-{i}",
            target="owner/repo",
            task_title=f"study: w-{i}",
            state=ENDED,
            ending="merged",
            agent_id="study-01",
            created=1000.0 + i,
            updated=1000.0 + i,
            stage={"role": "study", "study_slug": f"w-{i}"},
        )
        for i in range(4)
    ]
    issue2 = {**issue, "number": 22}
    forge2 = FakeStudyForge(bare=tmp_path, issues=[issue2])
    blocked = service_study(
        run_root,
        forge2,
        compute,  # type: ignore[arg-type]
        spec,
        1020.0,
        c,
        records=four_studies,
    )
    assert blocked is None


def test_reconcile_claims_guards_dual_labels_pendings_targets_and_retries(tmp_path: Path) -> None:
    c = load_contract(STUDY_CONTRACT, "owner/repo")
    # 1. Dual-labeled steward+study issue claimed by steward MUST NOT be released by study
    dual_issue = {
        "number": 30,
        "title": "Dual labeled",
        "body": "my-bench",
        "user": {"login": "alice"},
        "author_association": "OWNER",
        "labels": [{"name": "outerloop:steward"}, {"name": "outerloop:study"}],
    }
    forge = FakeStudyForge(
        bare=tmp_path,
        issues=[dual_issue],
        comments={
            30: [
                {
                    "body": f"{CLAIM_MARKER}\n{lane_marker('steward')}\nClaimed by steward.",
                    "user": {"login": BOT},
                    "created_at": "2026-01-01T00:00:00Z",
                }
            ]
        },
    )
    now_old = 1_767_225_600.0 + 10 * 3600  # 10h after 2026-01-01T00:00:00Z
    assert release_orphaned_study_claims(forge, "owner/repo", [], now_old, c, bot_login=BOT) == 0

    # 2. Live pending marker prevents >4h stale release
    study_issue = {
        "number": 31,
        "title": "Queued study",
        "body": "details",
        "user": {"login": "alice"},
        "author_association": "OWNER",
        "labels": [{"name": "outerloop:study"}],
    }
    forge2 = FakeStudyForge(
        bare=tmp_path,
        issues=[study_issue],
        comments={
            31: [
                {
                    "body": f"{CLAIM_MARKER}\n{lane_marker('study')}\nQueued.",
                    "user": {"login": BOT},
                    "created_at": "2026-01-01T00:00:00Z",
                }
            ]
        },
    )
    assert (
        release_orphaned_study_claims(
            forge2, "owner/repo", [], now_old, c, bot_login=BOT, live_pending_issues={31}
        )
        == 0
    )

    # 3. Earlier ENDED retry record before the new claim MUST NOT release the live retry!
    old_failed = RunRecord(
        run_id="study-retry-old",
        target="owner/repo",
        task_title="study: old",
        state=ENDED,
        ending=ABORTED,
        agent_id="study-01",
        issue_number=31,
        created=1_767_225_000.0,  # BEFORE 2026-01-01T00:00:00Z (1767225600)
        stage={"role": "study"},
    )
    other_target = RunRecord(
        run_id="study-other-target",
        target="other/repo",
        task_title="study: other",
        state=ENDED,
        ending=ABORTED,
        agent_id="study-01",
        issue_number=31,
        created=1_767_225_700.0,  # AFTER claim, but DIFFERENT target!
        stage={"role": "study"},
    )
    now_fresh = 1_767_225_600.0 + 300.0  # 5 min after claim
    assert (
        release_orphaned_study_claims(
            forge2, "owner/repo", [old_failed, other_target], now_fresh, c, bot_login=BOT
        )
        == 0
    )


def test_closed_unmerged_study_pr_releases_claim_and_merged_keeps_it() -> None:
    rec = RunRecord(
        run_id="study-end-1",
        target="owner/repo",
        task_title="study: end",
        state=ENDED,
        agent_id="study-01",
        pr_url="https://example.test/owner/repo/pull/5",
        issue_number=42,
        stage={"role": "study"},
    )
    closed_note = _ending_comment(rec, "rejected")
    assert RELEASE_MARKER in closed_note
    merged_note = _ending_comment(rec, "merged")
    assert RELEASE_MARKER not in merged_note


def test_status_climbboard_research_log_and_legacy_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_root = tmp_path / "root"
    c = load_contract(STUDY_CONTRACT, "owner/repo")

    # Legacy RunRecord compatibility
    legacy_dir = run_root / "runs" / "legacy-1"
    legacy_dir.mkdir(parents=True)
    (legacy_dir / "state.json").write_text(
        json.dumps(
            {
                "run_id": "legacy-1",
                "target": "owner/repo",
                "task_title": "old climb",
                "state": "parked",
                "benchmark": "my-bench",
            }
        )
    )
    assert load_record(run_root, "legacy-1").state == PARKED

    # Study record shows study GPU/depth/sleep budget in both status.py and climbboard.py
    study_dir = run_root / "runs" / "study-1"
    (study_dir / "ws").mkdir(parents=True)
    (study_dir / "ws" / ".outerloop.yaml").write_text(STUDY_CONTRACT)
    (study_dir / "report.md").write_text("# Study report\nOutcome: **studied**\n")
    study_rec = RunRecord(
        run_id="study-1",
        target="owner/repo",
        task_title="study: s1",
        state=PARKED,
        agent_id="study-01",
        pr_url="https://example.test/owner/repo/pull/9",
        created=1000.0,
        updated=1000.0,
        stage={"role": "study", "study_slug": "s1"},
    )
    save_record(run_root, study_rec, now=1000.0)

    st = collect_status(run_root)
    assert {r["run_id"]: r for r in st["runs"]}["study-1"]["gpu_hours_budget"] == 12.0

    board = board_collect_status(
        run_root, "owner/repo", now=1005.0, contract=c, records=[study_rec]
    )
    row = board["runs"][0]
    assert row["gpu_hours_budget"] == 12.0
    assert row["depth_k"] == 6
    assert row["sleep_k"] == 10
    assert row["benchmark"] == "s1"

    # service_research_log labels PR-parked study "studied" (not "improved")
    published_outcomes: list[str] = []

    from outerloop import tick as tick_mod

    def _fake_publish(
        github: Any,
        target: str,
        root: Path,
        record: RunRecord,
        outcome: str,
        report: str,
        marker: Path,
        state: str,
    ) -> bool:
        published_outcomes.append(outcome)
        return True

    monkeypatch.setattr(tick_mod, "_publish_ledger_entry", _fake_publish)
    # Seed since-file so first_pass doesn't adopt silently
    (run_root / "research-log-since-owner__repo").write_text("900.0")
    spec = ServiceSpec(
        account="",
        partition="",
        run_root=run_root,
        image="",
        home=tmp_path,
        bot_login=BOT,
        target="owner/repo",
    )
    service_research_log(run_root, None, spec, now=1005.0, records=[study_rec])
    assert published_outcomes == ["studied"]


def test_cli_study_help_and_non_study_agent_id_rejected(tmp_path: Path) -> None:
    from outerloop import cli

    with pytest.raises(SystemExit) as exc:
        cli.main(["study", "--help"])
    assert exc.value.code == 0

    with pytest.raises(SystemExit) as bad:
        cli.main(
            [
                "study",
                "--target",
                "owner/repo",
                "--run-root",
                str(tmp_path),
                "--uncontained",
                "--agent-id",
                "agent-07",
            ]
        )
    assert bad.value.code == 2


def test_pick_study_issue_respects_attempt_and_outage_caps(tmp_path: Path) -> None:
    c = load_contract(STUDY_CONTRACT, "owner/repo")
    issue = {
        "number": 50,
        "title": "Study caps",
        "body": "Check caps.",
        "user": {"login": "alice"},
        "author_association": "OWNER",
        "labels": [{"name": "outerloop:study"}],
    }
    # 3 failed attempts -> skipped
    forge_capped = FakeStudyForge(
        bare=tmp_path,
        issues=[issue],
        comments={
            50: [
                {"body": CLAIM_MARKER, "user": {"login": BOT}},
                {"body": RELEASE_MARKER, "user": {"login": BOT}},
                {"body": CLAIM_MARKER, "user": {"login": BOT}},
                {"body": RELEASE_MARKER, "user": {"login": BOT}},
                {"body": CLAIM_MARKER, "user": {"login": BOT}},
                {"body": RELEASE_MARKER, "user": {"login": BOT}},
            ]
        },
    )
    assert pick_study_issue(forge_capped, "owner/repo", c, BOT) is None


# --- 5. Round-2 regression tests ---


def test_study_budget_ceilings_strict_without_study_review_topup() -> None:
    c = load_contract(STUDY_CONTRACT, "owner/repo")
    # Default study.budgets.review_topup is None: PR review must NOT silently add climb top-up.
    assert study_budget_ceilings(c, review_topup=False) == (6, 10, 12.0)
    assert study_budget_ceilings(c, review_topup=True) == (6, 10, 12.0)

    opted = load_contract(
        STUDY_CONTRACT.replace(
            "    depth_k: 6\n",
            "    depth_k: 6\n    review_topup: {launches: 1, sleeps: 2, gpu_hours: 1.5}\n",
        ),
        "owner/repo",
    )
    assert study_budget_ceilings(opted, review_topup=True) == (7, 12, 13.5)


def test_existing_pr_followup_disables_auto_merge_and_refuses_cleanly(tmp_path: Path) -> None:
    bare = _seed_study_repo(tmp_path)
    forge = FakeStudyForge(bare=bare)
    run_root = tmp_path / "runs-root"
    first = live_study(
        config=StudyRunConfig(target="owner/repo", bot_login=BOT, study_slug="am-check"),
        run_root=run_root,
        run_id="study-am-1",
        harness=FakeStudyHarness(
            edits={
                "reports/am-check/README.md": "# Report v1\n",
                "reports/am-check/tables.md": "| a | 1 |\n",
                "reports/README.md": "# Studies\n| am-check | ok |\n",
            },
        ),
        evaluator=FakeStudyEvaluator(),
        github=forge,  # type: ignore[arg-type]
        bot_auth=None,
        now=1000.0,
    )
    assert first.outcome == "studied"
    compute = _FakeCompute()
    dispatch = DispatchSettings(compute=compute, image="", account="", partition="")  # type: ignore[arg-type]

    # Case 1: disable_auto_merge fails -> refuse cleanly, re-park via _clear_stage, do NOT push!
    forge.disable_auto_merge_ok = False
    head_before = forge.get_pull_request("owner/repo", 1)["head"]["sha"]
    res1 = resume_run(
        run_root,
        "study-am-1",
        dispatch=dispatch,
        github=forge,  # type: ignore[arg-type]
        bot_auth=None,
        now=1500.0,
        harness=FakeStudyHarness(
            edits={},
            edits_on_resume={"reports/am-check/README.md": "# Report v2\n"},
            syscalls_on_resume={"type": "sleep", "submit": True, "report": "v2"},
        ),
        spec=study_spec(),
        study_evaluator=FakeStudyEvaluator(),
    )
    assert res1.outcome == "publish-refused"
    assert forge.disable_auto_merge_calls == [1]
    assert forge.get_pull_request("owner/repo", 1)["head"]["sha"] == head_before
    rec1 = load_record(run_root, "study-am-1")
    assert rec1.state == PARKED and rec1.deadline == 0.0 and rec1.experiment_job_id == ""

    # Case 2: PR head moved externally -> refuse cleanly & re-park without crashing
    forge.disable_auto_merge_ok = True
    work = tmp_path / "ext"
    branch = forge.pulls[0]["head"]["ref"]
    subprocess.run(["git", "clone", "-q", "-b", branch, str(bare), str(work)], check=True)
    (work / "reports" / "am-check" / "README.md").write_text("# Human edit\n")
    _git(work, "-c", "user.name=h", "-c", "user.email=h@h", "add", "-A")
    _git(work, "-c", "user.name=h", "-c", "user.email=h@h", "commit", "-qm", "human commit")
    _git(work, "push", "-q", "origin", branch)

    res2 = resume_run(
        run_root,
        "study-am-1",
        dispatch=dispatch,
        github=forge,  # type: ignore[arg-type]
        bot_auth=None,
        now=1600.0,
        harness=FakeStudyHarness(
            edits={},
            edits_on_resume={"reports/am-check/README.md": "# Stale agent edit\n"},
            syscalls_on_resume={"type": "sleep", "submit": True, "report": "stale"},
        ),
        spec=study_spec(),
        study_evaluator=FakeStudyEvaluator(),
    )
    assert res2.outcome == "publish-refused"
    rec2 = load_record(run_root, "study-am-1")
    assert rec2.state == PARKED and rec2.deadline == 0.0 and rec2.experiment_job_id == ""


def test_existing_pr_followup_after_older_base_ref_does_not_fabricate_merge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from outerloop.orchestrator import SubmitPreflight

    bare = _seed_study_repo(tmp_path)
    # Create an older branch from initial commit, then advance main with a new commit.
    work = tmp_path / "setup-base"
    subprocess.run(["git", "clone", "-q", str(bare), str(work)], check=True)
    _git(work, "checkout", "-q", "-b", "older-ref")
    (work / "src" / "model" / "net.py").write_text("BASELINE = 1\nFLAG = 2\n")
    _git(work, "-c", "user.name=t", "-c", "user.email=t@t", "add", "-A")
    _git(work, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "older-ref")
    _git(work, "push", "-q", "origin", "older-ref")

    _git(work, "checkout", "-q", "main")
    (work / "docs" / "extra.md").write_text("newer main commit\n")
    _git(work, "-c", "user.name=t", "-c", "user.email=t@t", "add", "-A")
    _git(work, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "advance main")
    _git(work, "push", "-q", "origin", "main")
    newer_main_sha = _git(work, "rev-parse", "HEAD").strip()

    forge = FakeStudyForge(bare=bare)
    run_root = tmp_path / "runs-root"
    first = live_study(
        config=StudyRunConfig(
            target="owner/repo", bot_login=BOT, study_slug="old-base", base_ref="older-ref"
        ),
        run_root=run_root,
        run_id="study-oldbase-1",
        harness=FakeStudyHarness(
            edits={
                "reports/old-base/README.md": "# v1\n",
                "reports/old-base/tables.md": "| a | 1 |\n",
                "reports/README.md": "# Studies\n| old-base | ok |\n",
            }
        ),
        evaluator=FakeStudyEvaluator(),
        github=forge,  # type: ignore[arg-type]
        bot_auth=None,
        now=1000.0,
    )
    assert first.outcome == "studied"

    # Follow-up push on open PR when submit preflight cannot assert staleness (e.g. transient
    # fetch failure): base_sha (newer_main_sha) is NOT an ancestor of candidate_sha,
    # so commit-tree must NOT add `-p base_sha` (which would revert docs/extra.md).
    monkeypatch.setattr(
        "outerloop.attempt._submit_preflight",
        lambda *_args, **_kwargs: SubmitPreflight("unknown"),
    )
    compute = _FakeCompute()
    dispatch = DispatchSettings(compute=compute, image="", account="", partition="")  # type: ignore[arg-type]
    updated = resume_run(
        run_root,
        "study-oldbase-1",
        dispatch=dispatch,
        github=forge,  # type: ignore[arg-type]
        bot_auth=None,
        now=1500.0,
        harness=FakeStudyHarness(
            edits={},
            edits_on_resume={"reports/old-base/README.md": "# v2\n"},
            syscalls_on_resume={"type": "sleep", "submit": True, "report": "v2"},
        ),
        spec=study_spec(),
        study_evaluator=FakeStudyEvaluator(),
    )
    assert updated.outcome == "studied"
    assert forge.disable_auto_merge_calls == [1]
    new_head = forge.get_pull_request("owner/repo", 1)["head"]["sha"]
    parents = _git(bare, "rev-list", "--parents", "-n", "1", new_head).strip().split()[1:]
    assert len(parents) == 1
    assert newer_main_sha not in parents


def test_reconcile_skips_active_lane_record_older_than_claim_skew(tmp_path: Path) -> None:
    c = load_contract(STUDY_CONTRACT + "steward: {allowed: [tests/]}\n", "owner/repo")
    claim_ts = 1_767_225_600.0  # 2026-01-01T00:00:00Z
    now_old = claim_ts + 10 * 3600

    # Active study record created 120s BEFORE claim comment (manual --issue slow setup)
    study_issue = {
        "number": 61,
        "title": "Slow start study",
        "body": "my-bench",
        "user": {"login": "alice"},
        "author_association": "OWNER",
        "labels": [{"name": "outerloop:study"}],
    }
    forge_study = FakeStudyForge(
        bare=tmp_path,
        issues=[study_issue],
        comments={
            61: [
                {
                    "body": f"{CLAIM_MARKER}\n{lane_marker('study')}\nClaimed.",
                    "user": {"login": BOT},
                    "created_at": "2026-01-01T00:00:00Z",
                }
            ]
        },
    )
    active_study = RunRecord(
        run_id="study-slow-1",
        target="owner/repo",
        task_title="study: slow",
        state=RUNNING,
        agent_id="study-01",
        issue_number=61,
        created=claim_ts - 120.0,
        stage={"role": "study"},
    )
    assert (
        release_orphaned_study_claims(
            forge_study, "owner/repo", [active_study], now_old, c, bot_login=BOT
        )
        == 0
    )

    # Same protection for steward lane!
    steward_issue = {**study_issue, "number": 62, "labels": [{"name": "outerloop:steward"}]}
    forge_steward = FakeStudyForge(
        bare=tmp_path,
        issues=[steward_issue],
        comments={
            62: [
                {
                    "body": f"{CLAIM_MARKER}\n{lane_marker('steward')}\nClaimed.",
                    "user": {"login": BOT},
                    "created_at": "2026-01-01T00:00:00Z",
                }
            ]
        },
    )
    active_steward = RunRecord(
        run_id="steward-slow-1",
        target="owner/repo",
        task_title="steward: my-bench",
        state=RUNNING,
        agent_id="steward-01",
        issue_number=62,
        created=claim_ts - 120.0,
    )
    assert (
        release_orphaned_claims(
            forge_steward, "owner/repo", [active_steward], now_old, bot_login=BOT
        )
        == 0
    )


def test_climb_pick_issue_does_not_skip_study_label_when_study_disabled(tmp_path: Path) -> None:
    legacy = load_contract(BASE_CONTRACT, "owner/repo")
    issue = {
        "number": 70,
        "title": "Improve my-bench",
        "body": "Work on my-bench.",
        "user": {"login": "alice"},
        "author_association": "OWNER",
        "labels": [{"name": "outerloop:study"}],
    }
    forge = FakeStudyForge(bare=tmp_path, issues=[issue])
    picked = pick_issue(forge, "owner/repo", legacy, BOT)
    assert picked is not None and picked.number == 70


def test_base_ref_rejects_leading_dash_and_bad_git_refs(tmp_path: Path) -> None:
    from outerloop import cli

    for bad in ("--upload-pack=evil", "-b", "a..b", "refs/@{0}", "foo bar", "a/b.lock"):
        with pytest.raises(ValueError, match="invalid base_ref"):
            validate_base_ref(bad)
    assert validate_base_ref("refs/pull/42/head") == "refs/pull/42/head"

    with pytest.raises(SystemExit) as exc:
        cli.main(
            [
                "study",
                "--target",
                "owner/repo",
                "--run-root",
                str(tmp_path),
                "--uncontained",
                "--base-ref=-evil",
            ]
        )
    assert exc.value.code == 2


# --- 7. CLI bootstrap, scheduler, and live-contract regression tests ---


def test_study_cli_resume_uses_shared_resume_path_and_preserves_flags(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from outerloop import attempt as attempt_mod
    from outerloop import study as study_mod

    seen: list[Any] = []

    def fake_resume(args: Any, parser: Any, forge: Any, bot_auth: Any) -> int:
        seen.append(args)
        return 0

    forge = FakeStudyForge(bare=tmp_path)
    monkeypatch.setattr(attempt_mod, "_run_resume_from_args", fake_resume)
    monkeypatch.setattr(study_mod, "forge_from_env", lambda *_a, **_k: forge)
    monkeypatch.delenv("OUTERLOOP_IMAGE", raising=False)

    # Without --image or --uncontained: refused cleanly (never silently injects --uncontained!)
    with pytest.raises(SystemExit) as exc:
        study_mod.main(["--resume", "study-abc-1", "--run-root", str(tmp_path)])
    assert exc.value.code == 2
    assert seen == []

    # With explicit --uncontained and resume flags: invokes shared _run_resume_from_args directly
    # preserving --backend, --model, --key-file, --codex-config, --base-branch, --deadline-margin-s.
    rc = study_mod.main(
        [
            "--resume",
            "study-abc-1",
            "--run-root",
            str(tmp_path),
            "--uncontained",
            "--backend",
            "codex",
            "--model",
            "gpt-5.4",
            "--key-file",
            str(tmp_path / "k"),
            "--codex-config",
            "use_legacy_landlock=true",
            "--base-branch",
            "release",
            "--deadline-margin-s",
            "95",
        ]
    )
    assert rc == 0
    assert len(seen) == 1
    rargs = seen[0]
    assert rargs.uncontained is True
    assert rargs.author_backend == "codex"
    assert rargs.model == "gpt-5.4"
    assert rargs.key_file == str(tmp_path / "k")
    assert rargs.codex_config == ["use_legacy_landlock=true"]
    assert rargs.base_branch == "release"
    assert rargs.deadline_margin_s == 95.0


def test_study_cli_fresh_bootstrap_codex_hermes_endpoint_lanes_and_eval_handoff(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from outerloop import study as study_mod
    from outerloop.attempt import AttemptOutcome

    codex_key = tmp_path / "codex_key"
    codex_key.write_text("sk-codex-secret-999\n")
    codex_key.chmod(0o600)
    claude_key = tmp_path / "claude_key"
    claude_key.write_text("sk-claude-wrong-111\n")
    claude_key.chmod(0o600)
    fake_img = tmp_path / "env.sif"
    fake_img.write_text("sif")
    hermes_repo = tmp_path / "hermes-repo"
    hermes_repo.mkdir()
    ep_key = tmp_path / "endpoint_key"
    ep_key.write_text("ep-secret-token-777\n")
    ep_key.chmod(0o600)

    monkeypatch.setenv("OUTERLOOP_CODEX_KEY_FILE", str(codex_key))
    monkeypatch.setenv("OUTERLOOP_CLAUDE_KEY_FILE", str(claude_key))
    monkeypatch.setenv("OUTERLOOP_GPU_LANES", json.dumps({"owner/repo": {"partition": "gpu-fast"}}))
    monkeypatch.setenv("OUTERLOOP_AUTHOR_MODEL", "gpt-5.4")
    monkeypatch.setenv("OUTERLOOP_AUTHOR_EFFORT", "high")
    monkeypatch.delenv("OUTERLOOP_AUTHOR_ENDPOINT", raising=False)
    monkeypatch.delenv("OUTERLOOP_ACCOUNT", raising=False)
    monkeypatch.delenv("OUTERLOOP_PARTITION", raising=False)

    captured: list[dict[str, Any]] = []
    default_branch_calls: list[str] = []

    class _SpyForge(FakeStudyForge):
        def default_branch(self, repo: str) -> str:
            default_branch_calls.append(repo)
            return super().default_branch(repo)

    forge = _SpyForge(bare=tmp_path)
    monkeypatch.setattr(study_mod, "forge_from_env", lambda *_a, **_k: forge)

    def fake_live_study(**kwargs: Any) -> AttemptOutcome:
        captured.append(kwargs)
        return AttemptOutcome(run_id=kwargs["run_id"], outcome="studied", pr_url="", report_path="")

    monkeypatch.setattr(study_mod, "live_study", fake_live_study)

    # 1. --backend codex --uncontained must be rejected by author_config_error
    with pytest.raises(SystemExit) as exc:
        study_mod.main(
            [
                "--target",
                "owner/repo",
                "--run-root",
                str(tmp_path / "r1"),
                "--backend",
                "codex",
                "--uncontained",
            ]
        )
    assert exc.value.code == 2

    # 2. Invalid --author-limits JSON fails cleanly via argparse (exit 2)
    with pytest.raises(SystemExit) as exc_bad_json:
        study_mod.main(
            [
                "--target",
                "owner/repo",
                "--run-root",
                str(tmp_path / "r1"),
                "--uncontained",
                "--author-limits",
                "{bad-json",
            ]
        )
    assert exc_bad_json.value.code == 2

    # 3. Fresh Codex study with empty account/partition:
    #    - uses OUTERLOOP_CODEX_KEY_FILE (not Claude key)
    #    - carries OUTERLOOP_AUTHOR_MODEL
    #    - loads gpu_lanes
    #    - constructs dispatch unconditionally
    #    - hands evaluator=None + eval_image=str(fake_img) so contract.environment binds evaluator

    # Disk preflight failure must return 3 BEFORE calling live_study
    from outerloop.disk import MountHealth

    monkeypatch.setattr(
        "outerloop.disk.check_mount",
        lambda *_a, **_k: MountHealth(
            path=str(tmp_path), writable=True, free_bytes=1, min_free_bytes=10**9, error="full"
        ),
    )
    rc_disk = study_mod.main(
        [
            "--target",
            "owner/repo",
            "--run-root",
            str(tmp_path / "r-disk"),
            "--backend",
            "codex",
            "--image",
            str(fake_img),
            "--min-free-gb",
            "5",
        ]
    )
    assert rc_disk == 3
    assert captured == []

    monkeypatch.setattr(
        "outerloop.disk.check_mount",
        lambda *_a, **_k: MountHealth(
            path=str(tmp_path), writable=True, free_bytes=10**12, min_free_bytes=1
        ),
    )

    rc = study_mod.main(
        [
            "--target",
            "owner/repo",
            "--run-root",
            str(tmp_path / "r2"),
            "--backend",
            "codex",
            "--image",
            str(fake_img),
        ]
    )
    assert rc == 0
    # Must NOT call forge.default_branch() before live_study creates the run record
    assert default_branch_calls == []
    call = captured[-1]
    assert call["base_branch"] == ""
    assert call["author_backend"] == "codex"
    assert call["author_model"] == "gpt-5.4"
    assert call["author_key_file"] == str(codex_key)
    assert call["harness"].effort == "high"
    assert "sk-codex-secret-999" in call["secrets"]
    assert "sk-claude-wrong-111" not in call["secrets"]
    assert call["evaluator"] is None
    assert call["eval_image"] == str(fake_img)
    assert call["dispatch"] is not None
    assert "owner/repo" in call["dispatch"].gpu_lanes
    assert call["dispatch"].gpu_lanes["owner/repo"].partition == "gpu-fast"

    # 4. OUTERLOOP_AUTHOR_ENDPOINT honored + endpoint profile key included in secrets + Hermes repo
    monkeypatch.setenv("OUTERLOOP_ENDPOINT_LOCALEP_URL", "https://endpoint.example/v1")
    monkeypatch.setenv("OUTERLOOP_ENDPOINT_LOCALEP_KEY_FILE", str(ep_key))
    monkeypatch.setenv("OUTERLOOP_ENDPOINT_LOCALEP_MODEL", "open-model-7b")
    monkeypatch.setenv("OUTERLOOP_ENDPOINT_LOCALEP_API", "chat,responses")
    monkeypatch.setenv("OUTERLOOP_AUTHOR_ENDPOINT", "localep")
    monkeypatch.setenv("OUTERLOOP_AUTHOR_MODEL", "open-model-7b")
    monkeypatch.setenv("REVIEW_HERMES_REPO", str(hermes_repo))
    monkeypatch.setattr("outerloop.hermes_install.hermes_ready", lambda p: p == hermes_repo)

    rc_h = study_mod.main(
        [
            "--target",
            "owner/repo",
            "--run-root",
            str(tmp_path / "r3"),
            "--backend",
            "hermes",
            "--image",
            str(fake_img),
        ]
    )
    assert rc_h == 0
    call_h = captured[-1]
    assert call_h["author_backend"] == "hermes"
    assert call_h["author_model"] == "open-model-7b[endpoint=localep]"
    assert "ep-secret-token-777" in call_h["secrets"]
    assert call_h["harness"].repo_dir == hermes_repo


def test_pending_landed_study_does_not_clear_on_prior_same_slot_record() -> None:
    from outerloop.tick import _pending_landed

    prior = RunRecord(
        run_id="study-prev-1",
        target="owner/repo",
        task_title="study: prev",
        state=PARKED,
        pr_url="https://example.test/owner/repo/pull/10",
        agent_id="study-01",
        issue_number=50,
        run_job_id="1001",
        created=970.0,
        stage={"role": "study"},
    )
    new_pending = {
        "benchmark": "study:next",
        "job_id": "1002",
        "submitted_at": 1000.0,
        "agent_id": "study-01",
        "issue_number": 51,
    }
    # Prior record on the same slot created 30s earlier must NOT clear the new pending!
    assert _pending_landed(new_pending, [prior], "owner/repo") is False

    # Same with local compute (no run_job_id) on prior record created < submitted_at
    prior_local = RunRecord(**{**prior.__dict__, "run_job_id": ""})
    assert _pending_landed(new_pending, [prior_local], "owner/repo") is False

    # Matching job_id lands cleanly
    landed_slurm = RunRecord(
        run_id="study-next-1",
        target="owner/repo",
        task_title="study: next",
        state=RUNNING,
        agent_id="study-01",
        issue_number=51,
        run_job_id="1002",
        created=995.0,
        stage={"role": "study"},
    )
    assert _pending_landed(new_pending, [prior, landed_slurm], "owner/repo") is True

    # Local compute record created >= submitted_at for the same issue lands cleanly
    landed_local = RunRecord(**{**landed_slurm.__dict__, "run_job_id": "", "created": 1002.0})
    assert _pending_landed(new_pending, [prior_local, landed_local], "owner/repo") is True


def test_publish_study_rechecks_live_base_scope_required_files_and_verify(tmp_path: Path) -> None:
    import time

    bare = _seed_study_repo(tmp_path)
    forge = FakeStudyForge(bare=bare)
    run_root = tmp_path / "runs-root"

    def _mutate_base_contract(new_contract: str) -> None:
        w = tmp_path / f"base-mut-{time.time_ns()}"
        subprocess.run(["git", "clone", "-q", str(bare), str(w)], check=True)
        (w / ".outerloop.yaml").write_text(new_contract)
        _git(w, "-c", "user.name=t", "-c", "user.email=t@t", "add", ".outerloop.yaml")
        _git(w, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "update contract")
        _git(w, "push", "-q", "origin", "main")

    # Case 1: base contract narrows study.scope.allowed while session runs -> publish refused
    class _MutatingHarness(FakeStudyHarness):
        on_run_hook: Any = None

        def run(
            self, brief_text: str, workspace: Path, resume_session_id: str | None = None
        ) -> SessionResult:
            res = super().run(brief_text, workspace, resume_session_id)
            if self.on_run_hook is not None:
                self.on_run_hook()
            return res

    h1 = _MutatingHarness(
        edits={
            "src/model/net.py": "BASELINE = 2\n",
            "reports/s1/README.md": "# Report\n",
            "reports/s1/tables.md": "| a | 1 |\n",
            "reports/README.md": "# Studies\n| s1 | ok |\n",
        }
    )
    h1.on_run_hook = lambda: _mutate_base_contract(
        STUDY_CONTRACT.replace("allowed: [src/model/, reports/]", "allowed: [reports/]")
    )
    out1 = live_study(
        config=StudyRunConfig(target="owner/repo", bot_login=BOT, study_slug="s1"),
        run_root=run_root,
        run_id="study-recheck-scope",
        harness=h1,
        evaluator=FakeStudyEvaluator(),
        github=forge,  # type: ignore[arg-type]
        bot_auth=None,
        now=1000.0,
    )

    def _inbox_dump(rid: str) -> str:
        inbox_dir = run_root / "runs" / rid / "inbox"
        return "\n".join(p.read_text() for p in sorted(inbox_dir.glob("*.json")))

    assert out1.outcome == "publish-refused"
    assert forge.pulls == []
    assert "study scope forbids src/model/net.py" in _inbox_dump("study-recheck-scope")

    # Case 2: base contract adds a new required_file while session runs -> publish refused
    bare2 = _seed_study_repo(tmp_path / "c2")
    forge2 = FakeStudyForge(bare=bare2)

    def _mut2() -> None:
        w = tmp_path / "c2-mut"
        subprocess.run(["git", "clone", "-q", str(bare2), str(w)], check=True)
        (w / ".outerloop.yaml").write_text(
            STUDY_CONTRACT.replace(
                "required_files: [reports/<study>/README.md, reports/<study>/tables.md]",
                "required_files: [reports/<study>/README.md, reports/<study>/tables.md, "
                "reports/<study>/extra.md]",
            )
        )
        _git(w, "-c", "user.name=t", "-c", "user.email=t@t", "add", ".outerloop.yaml")
        _git(w, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "add req file")
        _git(w, "push", "-q", "origin", "main")

    h2 = _MutatingHarness(
        edits={
            "reports/s2/README.md": "# Report\n",
            "reports/s2/tables.md": "| a | 1 |\n",
            "reports/README.md": "# Studies\n| s2 | ok |\n",
        }
    )
    h2.on_run_hook = _mut2
    out2 = live_study(
        config=StudyRunConfig(target="owner/repo", bot_login=BOT, study_slug="s2"),
        run_root=run_root,
        run_id="study-recheck-req",
        harness=h2,
        evaluator=FakeStudyEvaluator(),
        github=forge2,  # type: ignore[arg-type]
        bot_auth=None,
        now=1001.0,
    )
    assert out2.outcome == "publish-refused"
    assert forge2.pulls == []
    assert "reports/s2/extra.md" in _inbox_dump("study-recheck-req")

    # Case 3: base contract changes verify_command while session runs -> re-verified and refused,
    # AND secrets in EvalError stderr are redacted in BOTH payload AND message ID!
    bare3 = _seed_study_repo(tmp_path / "c3")
    forge3 = FakeStudyForge(bare=bare3)

    def _mut3() -> None:
        w = tmp_path / "c3-mut"
        subprocess.run(["git", "clone", "-q", str(bare3), str(w)], check=True)
        (w / ".outerloop.yaml").write_text(
            STUDY_CONTRACT.replace(
                'verify_command: "uv run python -m bench.verify"',
                "verify_command: \"python -c 'import sys; sys.exit(1)'\"",
            )
        )
        _git(w, "-c", "user.name=t", "-c", "user.email=t@t", "add", ".outerloop.yaml")
        _git(w, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "stricter verify")
        _git(w, "push", "-q", "origin", "main")

    class _SelectiveEvaluator:
        def __init__(self) -> None:
            self.commands: list[str] = []

        def check(self, workspace: Path, command: str) -> None:
            self.commands.append(command)
            if "sys.exit(1)" in command:
                raise EvalError("new base verify failed with SECRET_EVAL_TOK_888")

    ev3 = _SelectiveEvaluator()
    h3 = _MutatingHarness(
        edits={
            "reports/s3/README.md": "# Report\n",
            "reports/s3/tables.md": "| a | 1 |\n",
            "reports/README.md": "# Studies\n| s3 | ok |\n",
        }
    )
    h3.on_run_hook = _mut3
    out3 = live_study(
        config=StudyRunConfig(target="owner/repo", bot_login=BOT, study_slug="s3"),
        run_root=run_root,
        run_id="study-recheck-verify",
        harness=h3,
        evaluator=ev3,
        github=forge3,  # type: ignore[arg-type]
        bot_auth=None,
        now=1002.0,
        secrets=("SECRET_EVAL_TOK_888",),
    )
    assert out3.outcome == "publish-refused"
    assert forge3.pulls == []
    assert any("sys.exit(1)" in c for c in ev3.commands)
    inbox3 = _inbox_dump("study-recheck-verify")
    assert "base contract verification failed" in inbox3
    assert "SECRET_EVAL_TOK_888" not in inbox3

    # Case 4: changed verify_command SUCCEEDS -> PR opened with new verification note
    bare4 = _seed_study_repo(tmp_path / "c4")
    forge4 = FakeStudyForge(bare=bare4)

    def _mut4() -> None:
        w = tmp_path / "c4-mut"
        subprocess.run(["git", "clone", "-q", str(bare4), str(w)], check=True)
        (w / ".outerloop.yaml").write_text(
            STUDY_CONTRACT.replace(
                'verify_command: "uv run python -m bench.verify"',
                'verify_command: "uv run python -m bench.verify_v2"',
            )
        )
        _git(w, "-c", "user.name=t", "-c", "user.email=t@t", "add", ".outerloop.yaml")
        _git(w, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "v2 verify")
        _git(w, "push", "-q", "origin", "main")

    ev4 = FakeStudyEvaluator()
    h4 = _MutatingHarness(
        edits={
            "reports/s4/README.md": "# Report\n",
            "reports/s4/tables.md": "| a | 1 |\n",
            "reports/README.md": "# Studies\n| s4 | ok |\n",
        }
    )
    h4.on_run_hook = _mut4
    out4 = live_study(
        config=StudyRunConfig(target="owner/repo", bot_login=BOT, study_slug="s4"),
        run_root=run_root,
        run_id="study-recheck-verify-ok",
        harness=h4,
        evaluator=ev4,
        github=forge4,  # type: ignore[arg-type]
        bot_auth=None,
        now=1003.0,
    )
    assert out4.outcome == "studied"
    assert "bench.verify_v2" in forge4.pulls[0]["body"]

    # Case 5: base contract changes environment -> ends run cleanly (does not loop forever)
    bare5 = _seed_study_repo(tmp_path / "c5")
    forge5 = FakeStudyForge(bare=bare5)

    def _mut5() -> None:
        w = tmp_path / "c5-mut"
        subprocess.run(["git", "clone", "-q", str(bare5), str(w)], check=True)
        (w / ".outerloop.yaml").write_text(
            f"environment:\n  container: /opt/new.sif\n  sha256: {'a' * 64}\n" + STUDY_CONTRACT
        )
        _git(w, "-c", "user.name=t", "-c", "user.email=t@t", "add", ".outerloop.yaml")
        _git(w, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "add env")
        _git(w, "push", "-q", "origin", "main")

    h5 = _MutatingHarness(
        edits={
            "reports/s5/README.md": "# Report\n",
            "reports/s5/tables.md": "| a | 1 |\n",
            "reports/README.md": "# Studies\n| s5 | ok |\n",
        }
    )
    h5.on_run_hook = _mut5
    out5 = live_study(
        config=StudyRunConfig(target="owner/repo", bot_login=BOT, study_slug="s5"),
        run_root=run_root,
        run_id="study-recheck-env",
        harness=h5,
        evaluator=FakeStudyEvaluator(),
        github=forge5,  # type: ignore[arg-type]
        bot_auth=None,
        now=1004.0,
    )
    assert out5.outcome == "attempt-error"
    rec5 = load_record(run_root, "study-recheck-env")
    assert rec5.state == ENDED
    assert "environment changed" in rec5.ending_note

    # Case 6: transient fetch_origin failure at publish -> parks via refuse() (does NOT end run!)
    bare6 = _seed_study_repo(tmp_path / "c6")
    forge6 = FakeStudyForge(bare=bare6)

    def _break_origin() -> None:
        import shutil

        shutil.rmtree(bare6)

    h6 = _MutatingHarness(
        edits={
            "reports/s6/README.md": "# Report\n",
            "reports/s6/tables.md": "| a | 1 |\n",
            "reports/README.md": "# Studies\n| s6 | ok |\n",
        }
    )
    h6.on_run_hook = _break_origin
    out6 = live_study(
        config=StudyRunConfig(target="owner/repo", bot_login=BOT, study_slug="s6"),
        run_root=run_root,
        run_id="study-recheck-transient",
        harness=h6,
        evaluator=FakeStudyEvaluator(),
        github=forge6,  # type: ignore[arg-type]
        bot_auth=None,
        now=1005.0,
    )
    assert out6.outcome == "publish-refused"
    rec6 = load_record(run_root, "study-recheck-transient")
    assert rec6.state == PARKED
    assert "cannot confirm the base contract" in _inbox_dump("study-recheck-transient")


def test_unified_study_slot_occupancy_across_study_intake_and_climb(tmp_path: Path) -> None:
    from outerloop.runstate import acquire_lease, release_lease
    from outerloop.tick import (
        STRANDED_RUNNING_S,
        ServiceSpec,
        _study_holds_slot,
        service_intake,
        service_self_initiated,
        service_study,
        write_pending,
    )

    c = load_contract(
        STUDY_CONTRACT.replace("max_active_studies: 2", "max_active_studies: 1").replace(
            "runs_per_week: 4", "runs_per_week: 6"
        ),
        "owner/repo",
    )
    now = 1_700_000_000.0
    spec = ServiceSpec(
        target="owner/repo",
        home=tmp_path,
        run_root=tmp_path,
        image="",
        account="",
        partition="",
        gpu_partition="gpu",
        bot_login=BOT,
        panel="",
    )

    # Set global operator max_active_attempts = 1
    (tmp_path / "limits.toml").write_text('[targets."owner/repo"]\nmax_active_attempts = 1\n')

    # 1. Passively parked open study PR holds NO slot in any lane
    passive_pr = RunRecord(
        run_id="study-pr-passive",
        target="owner/repo",
        task_title="study: passive",
        state=PARKED,
        pr_url="https://example.test/owner/repo/pull/1",
        agent_id="study-01",
        created=now - 100,
        stage={"role": "study"},
    )
    assert _study_holds_slot(passive_pr, root=tmp_path, now=now) is False

    # 2. Open study PR woken and sleeping on review GPU jobs DOES hold a slot!
    review_sleeping_pr = RunRecord(
        run_id="study-pr-review-gpu",
        target="owner/repo",
        task_title="study: review-gpu",
        state=PARKED,
        pr_url="https://example.test/owner/repo/pull/2",
        agent_id="study-01",
        experiment_job_id="999",
        created=now - 100,
        stage={"role": "study", "phase": "author-sleep", "afterany": "afterany:999"},
    )
    assert _study_holds_slot(review_sleeping_pr, root=tmp_path, now=now) is True

    study_issue = {
        "number": 80,
        "title": "Next study",
        "body": "Run ablation.",
        "user": {"login": "alice"},
        "author_association": "OWNER",
        "labels": [{"name": "outerloop:study"}],
    }
    climb_issue = {
        "number": 81,
        "title": "Fix my-bench",
        "body": "Work on my-bench.",
        "user": {"login": "alice"},
        "author_association": "OWNER",
        "labels": [],
    }
    forge = FakeStudyForge(bare=tmp_path, issues=[study_issue, climb_issue])
    compute: Any = _FakeCompute()

    # Passively parked PR does NOT block study, intake, or self-initiated climb
    assert (
        service_study(tmp_path, forge, compute, spec, now, c, dry_run=True, records=[passive_pr])
        is not None
    )
    assert (
        service_intake(tmp_path, forge, compute, spec, now, c, dry_run=True, records=[passive_pr])
        is not None
    )
    assert (
        service_self_initiated(tmp_path, compute, spec, c, now, dry_run=True, records=[passive_pr])
        is not None
    )

    # 3. Open study PR woken under a live wake lease holds a slot across ALL 3 lanes!
    assert acquire_lease(tmp_path, passive_pr.run_id, "wake:1", "", now - 10)
    assert _study_holds_slot(passive_pr, root=tmp_path, compute=compute, now=now) is True
    assert (
        service_study(tmp_path, forge, compute, spec, now, c, dry_run=True, records=[passive_pr])
        is None
    )
    assert (
        service_intake(tmp_path, forge, compute, spec, now, c, dry_run=True, records=[passive_pr])
        is None
    )
    assert (
        service_self_initiated(tmp_path, compute, spec, c, now, dry_run=True, records=[passive_pr])
        is None
    )
    release_lease(tmp_path, passive_pr.run_id)

    # 4. Stranded old RUNNING study behaves consistently across ALL 3 lanes (none counts it!)
    stranded_study = RunRecord(
        run_id="study-stranded-1",
        target="owner/repo",
        task_title="study: stranded",
        state=RUNNING,
        agent_id="study-01",
        created=now - STRANDED_RUNNING_S - 60,
        updated=now - STRANDED_RUNNING_S - 60,
        stage={"role": "study"},
    )
    assert (
        service_study(
            tmp_path, forge, compute, spec, now, c, dry_run=True, records=[stranded_study]
        )
        is not None
    )
    assert (
        service_intake(
            tmp_path, forge, compute, spec, now, c, dry_run=True, records=[stranded_study]
        )
        is not None
    )
    assert (
        service_self_initiated(
            tmp_path, compute, spec, c, now, dry_run=True, records=[stranded_study]
        )
        is not None
    )

    # 5. Woken study PR sleeping on review GPU jobs blocks all 3 lanes under max_active_attempts=1
    assert (
        service_study(
            tmp_path, forge, compute, spec, now, c, dry_run=True, records=[review_sleeping_pr]
        )
        is None
    )
    assert (
        service_intake(
            tmp_path, forge, compute, spec, now, c, dry_run=True, records=[review_sleeping_pr]
        )
        is None
    )
    assert (
        service_self_initiated(
            tmp_path, compute, spec, c, now, dry_run=True, records=[review_sleeping_pr]
        )
        is None
    )

    # 6. Under operator max_active_attempts=3 (while climb contract width=1), an active study
    #    must NOT eat into service_intake's climb contract width!
    (tmp_path / "limits.toml").write_text('[targets."owner/repo"]\nmax_active_attempts = 3\n')
    assert (
        service_intake(
            tmp_path, forge, compute, spec, now, c, dry_run=True, records=[review_sleeping_pr]
        )
        is not None
    )
    (tmp_path / "limits.toml").write_text('[targets."owner/repo"]\nmax_active_attempts = 1\n')

    # 7. Live study pending blocks BOTH self-initiated climb AND study lane
    write_pending(tmp_path, "owner/repo", "study:q", "555", now - 10, agent="study-01")
    assert service_self_initiated(tmp_path, compute, spec, c, now, dry_run=True, records=[]) is None
    assert service_study(tmp_path, forge, compute, spec, now, c, dry_run=True, records=[]) is None


def test_study_pr_body_redacts_experiment_result_and_why(tmp_path: Path) -> None:
    from outerloop.study import study_pr_body

    forge = FakeStudyForge(bare=tmp_path)
    body = study_pr_body(
        target="owner/repo",
        study_slug="redact-test",
        agent_id="study-01",
        issue_number=5,
        verify_note="ok",
        report_text="report secret-tok-123",
        experiments=[
            {
                "sleep": 1,
                "launch": "eval-secret-tok-123",
                "commit": "abc1234",
                "why": "check secret-tok-123",
                "job": "42",
                "back": True,
                "exit_code": 0,
                "result": "stdout leaked secret-tok-123 here",
            }
        ],
        github=forge,  # type: ignore[arg-type]
        secrets=("secret-tok-123",),
    )
    assert "secret-tok-123" not in body


def test_context_feeds_at_bounds_huge_blob_without_full_show(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo-huge"
    (repo / "reports").mkdir(parents=True)
    (repo / "reports" / "huge.md").write_text("A" * 200_000)
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "huge")
    sha = _git(repo, "rev-parse", "HEAD").strip()

    ws = Workspace(root=repo)
    orig_git = ws.git
    git_calls: list[tuple[str, ...]] = []

    def spy_git(*args: str) -> str:
        git_calls.append(args)
        if args and args[0] == "show":
            raise AssertionError("must not call `git show` on oversized context feed blob")
        return orig_git(*args)

    monkeypatch.setattr(ws, "git", spy_git)
    feeds = context_feeds_at(ws, sha, ["reports/huge.md"])
    assert len(feeds) == 1
    assert len(feeds[0][1]) <= MAX_CONTEXT_FEED_CHARS
    assert "truncated to the context feed budget" in feeds[0][1]
    assert any(c[:2] == ("cat-file", "-s") for c in git_calls)


def test_service_study_preflights_multi_node_before_claiming(tmp_path: Path) -> None:
    from outerloop.tick import ServiceSpec, service_study

    c = load_contract(
        STUDY_CONTRACT.replace("    depth_k: 6\n", "    depth_k: 6\n    nodes: 2\n"),
        "owner/repo",
    )
    issue = {
        "number": 90,
        "title": "Multi-node study",
        "body": "Needs 2 nodes.",
        "user": {"login": "alice"},
        "author_association": "OWNER",
        "labels": [{"name": "outerloop:study"}],
    }
    forge = FakeStudyForge(bare=tmp_path, issues=[issue])
    compute: Any = _FakeCompute()

    # Contained deployment must refuse BEFORE claiming the issue
    spec_contained = ServiceSpec(
        target="owner/repo",
        home=tmp_path,
        run_root=tmp_path,
        image="/opt/env.sif",
        account="acct",
        partition="cpu",
        gpu_partition="gpu",
        bot_login=BOT,
        has_lanes=True,
    )
    assert service_study(tmp_path, forge, compute, spec_contained, 10_000.0, c) is None
    assert forge.comments == {}

    # Local compute (has_lanes=False) must also refuse BEFORE claiming
    spec_local = ServiceSpec(
        target="owner/repo",
        home=tmp_path,
        run_root=tmp_path,
        image="",
        account="",
        partition="",
        gpu_partition="",
        bot_login=BOT,
        has_lanes=False,
    )
    assert service_study(tmp_path, forge, compute, spec_local, 10_000.0, c) is None
    assert forge.comments == {}

    # Uncontained Slurm (image="", has_lanes=True) with contract.environment container MUST refuse
    c_env = load_contract(
        f"environment:\n  container: /opt/target.sif\n  sha256: {'b' * 64}\n"
        + STUDY_CONTRACT.replace("    depth_k: 6\n", "    depth_k: 6\n    nodes: 2\n"),
        "owner/repo",
    )
    spec_uncontained_slurm = ServiceSpec(
        target="owner/repo",
        home=tmp_path,
        run_root=tmp_path,
        image="",
        account="acct",
        partition="cpu",
        gpu_partition="gpu",
        bot_login=BOT,
        has_lanes=True,
    )
    assert service_study(tmp_path, forge, compute, spec_uncontained_slurm, 10_000.0, c_env) is None
    assert forge.comments == {}

    # Positive control: uncontained Slurm with no contract.environment allows multi-node study!
    assert (
        service_study(tmp_path, forge, compute, spec_uncontained_slurm, 10_000.0, c, dry_run=True)
        is not None
    )


def test_missing_required_files_enforces_exact_case(tmp_path: Path) -> None:
    ws_dir = tmp_path / "ws"
    (ws_dir / "reports" / "s1").mkdir(parents=True)
    (ws_dir / "reports" / "s1" / "readme.md").write_text("# wrong case\n")
    missing = missing_required_files(ws_dir, ["reports/s1/readme.md"], ["reports/s1/README.md"])
    assert missing == ["reports/s1/README.md"]


def test_study_endpoint_outage_admits_with_study_scope(tmp_path: Path) -> None:
    from outerloop.endpoints import EndpointUnavailable

    bare = _seed_study_repo(tmp_path)
    # Starting ref edits `reports/pre.md` (allowed by study.scope, NOT by solver scope.allowed)
    work = tmp_path / "pre-study"
    subprocess.run(["git", "clone", "-q", str(bare), str(work)], check=True)
    _git(work, "checkout", "-q", "-b", "pre-study")
    (work / "reports" / "pre.md").write_text("# pre-existing study draft\n")
    _git(work, "-c", "user.name=t", "-c", "user.email=t@t", "add", "-A")
    _git(work, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "pre")
    _git(work, "push", "-q", "origin", "pre-study")

    class _OutageHarness(FakeStudyHarness):
        def run(
            self, brief_text: str, workspace: Path, resume_session_id: str | None = None
        ) -> SessionResult:
            raise EndpointUnavailable("ep", "transient 503")

    forge = FakeStudyForge(bare=bare)
    run_root = tmp_path / "runs-root"
    out = live_study(
        config=StudyRunConfig(
            target="owner/repo", bot_login=BOT, study_slug="outage-ok", base_ref="pre-study"
        ),
        run_root=run_root,
        run_id="study-outage-1",
        harness=_OutageHarness(edits={}),
        evaluator=FakeStudyEvaluator(),
        github=forge,  # type: ignore[arg-type]
        bot_auth=None,
        now=1000.0,
    )
    # Must park cleanly (study_out_of_scope allows reports/pre.md!) rather than failing solver scope
    assert out.outcome == "parked"
    rec = load_record(run_root, "study-outage-1")
    assert rec.state == PARKED and rec.stage.get("capacity_wait") is True


def test_study_review_topup_gpu_hours_capped_at_1000() -> None:
    from pydantic import ValidationError

    # Boundary 1000.0 is accepted
    ok = STUDY_CONTRACT.replace(
        "    depth_k: 6\n",
        "    depth_k: 6\n    review_topup: {launches: 1, sleeps: 2, gpu_hours: 1000.0}\n",
    )
    parsed = load_contract(ok, "owner/repo")
    assert parsed.study is not None and parsed.study.budgets.review_topup is not None
    assert parsed.study.budgets.review_topup.gpu_hours == 1000.0

    # > 1000 rejected with ValidationError
    bad = STUDY_CONTRACT.replace(
        "    depth_k: 6\n",
        "    depth_k: 6\n    review_topup: {launches: 1, sleeps: 2, gpu_hours: 1500}\n",
    )
    with pytest.raises(ValidationError, match="<= 1000"):
        load_contract(bad, "owner/repo")

    # inf rejected with ValidationError
    inf_bad = STUDY_CONTRACT.replace(
        "    depth_k: 6\n",
        "    depth_k: 6\n    review_topup: {launches: 1, sleeps: 2, gpu_hours: .inf}\n",
    )
    with pytest.raises(ValidationError):
        load_contract(inf_bad, "owner/repo")


def test_study_evaluator_binds_contract_environment_container(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import hashlib

    target_img = tmp_path / "target-env.sif"
    target_img.write_bytes(b"fake-target-image")
    digest = hashlib.sha256(target_img.read_bytes()).hexdigest()
    env_contract = f"environment:\n  container: {target_img}\n  sha256: {digest}\n" + STUDY_CONTRACT
    bare = _seed_study_repo(tmp_path, contract_text=env_contract)
    forge = FakeStudyForge(bare=bare)
    run_root = tmp_path / "runs-root"

    seen_images: list[str] = []

    class _SpySubprocessEvaluator:
        def __init__(self, container_image: str = "") -> None:
            seen_images.append(container_image)

        def check(self, workspace: Path, command: str) -> None:
            return None

    monkeypatch.setattr("outerloop.orchestrator.SubprocessEvaluator", _SpySubprocessEvaluator)
    out = live_study(
        config=StudyRunConfig(target="owner/repo", bot_login=BOT, study_slug="env-bind"),
        run_root=run_root,
        run_id="study-env-bind-1",
        harness=FakeStudyHarness(
            edits={
                "reports/env-bind/README.md": "# Report\n",
                "reports/env-bind/tables.md": "| a | 1 |\n",
                "reports/README.md": "# Studies\n| env-bind | ok |\n",
            }
        ),
        evaluator=None,
        github=forge,  # type: ignore[arg-type]
        bot_auth=None,
        now=1000.0,
        eval_image="/opt/deploy-fallback.sif",
    )
    assert out.outcome == "studied"
    assert seen_images == [str(target_img)]


def test_live_study_defaults_base_branch_from_forge_on_non_main(tmp_path: Path) -> None:
    seed = tmp_path / "seed-trunk"
    (seed / "src" / "model").mkdir(parents=True)
    (seed / "docs").mkdir()
    (seed / "reports").mkdir()
    (seed / "results").mkdir()
    (seed / ".outerloop.yaml").write_text(STUDY_CONTRACT)
    (seed / "docs" / "roadmap.md").write_text("# roadmap\n")
    (seed / "src" / "model" / "net.py").write_text("BASELINE = 1\n")
    (seed / "reports" / "README.md").write_text("# Studies\n")
    (seed / "results" / "leader.json").write_text("{}\n")
    _git(seed, "init", "-q", "-b", "trunk")
    _git(seed, "-c", "user.name=t", "-c", "user.email=t@t", "add", "-A")
    _git(seed, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "seed trunk")
    bare = tmp_path / "origin-trunk.git"
    subprocess.run(
        ["git", "-C", str(tmp_path), "clone", "-q", "--bare", str(seed), str(bare)], check=True
    )

    forge = FakeStudyForge(bare=bare, default_branch_name="trunk")
    run_root = tmp_path / "runs-root"
    out = live_study(
        config=StudyRunConfig(target="owner/repo", bot_login=BOT, study_slug="trunk-s"),
        run_root=run_root,
        run_id="study-trunk-1",
        harness=FakeStudyHarness(
            edits={
                "reports/trunk-s/README.md": "# Report\n",
                "reports/trunk-s/tables.md": "| a | 1 |\n",
                "reports/README.md": "# Studies\n| trunk-s | ok |\n",
            }
        ),
        evaluator=FakeStudyEvaluator(),
        github=forge,  # type: ignore[arg-type]
        bot_auth=None,
        now=1000.0,
    )
    assert out.outcome == "studied"
    assert forge.pulls[0]["base"]["ref"] == "trunk"


def test_pick_study_issue_skips_steward_labeled_issues(tmp_path: Path) -> None:
    c = load_contract(STUDY_CONTRACT, "owner/repo")
    dual_labeled = {
        "number": 95,
        "title": "Dual labeled",
        "body": "Steward + study",
        "user": {"login": "alice"},
        "author_association": "OWNER",
        "labels": [{"name": "outerloop:steward"}, {"name": "outerloop:study"}],
    }
    study_only = {
        "number": 96,
        "title": "Study only",
        "body": "Run study",
        "user": {"login": "alice"},
        "author_association": "OWNER",
        "labels": [{"name": "outerloop:study"}],
    }
    forge = FakeStudyForge(bare=tmp_path, issues=[dual_labeled, study_only])
    picked = pick_study_issue(forge, "owner/repo", c, BOT)
    assert picked is not None and picked.number == 96


def test_study_verify_runs_in_clean_candidate_checkout_without_gitignored_files(
    tmp_path: Path,
) -> None:
    bare = _seed_study_repo(tmp_path)
    # Add .gitignore ignoring reports/local_only.txt
    w = tmp_path / "add-ignore"
    subprocess.run(["git", "clone", "-q", str(bare), str(w)], check=True)
    (w / ".gitignore").write_text("reports/local_only.txt\n")
    _git(w, "-c", "user.name=t", "-c", "user.email=t@t", "add", ".gitignore")
    _git(w, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "add gitignore")
    _git(w, "push", "-q", "origin", "main")

    seen_dirs: list[Path] = []

    class _FileCheckEvaluator:
        def __init__(self, required_rel: str) -> None:
            self.required_rel = required_rel

        def check(self, workspace: Path, command: str) -> None:
            seen_dirs.append(workspace)
            if not (workspace / self.required_rel).is_file():
                raise EvalError(f"missing {self.required_rel}")

    forge = FakeStudyForge(bare=bare)
    run_root = tmp_path / "runs-root"

    # 1. File exists ONLY in agent workspace (.gitignored -> absent from sealed candidate_sha)
    out_fail = live_study(
        config=StudyRunConfig(target="owner/repo", bot_login=BOT, study_slug="ign"),
        run_root=run_root,
        run_id="study-ign-fail",
        harness=FakeStudyHarness(
            edits={
                "reports/ign/README.md": "# Report\n",
                "reports/ign/tables.md": "| a | 1 |\n",
                "reports/README.md": "# Studies\n| ign | ok |\n",
                "reports/local_only.txt": "present only in dirty workspace\n",
            }
        ),
        evaluator=_FileCheckEvaluator("reports/local_only.txt"),
        github=forge,  # type: ignore[arg-type]
        bot_auth=None,
        now=1000.0,
    )
    assert out_fail.outcome == "study-gate-failed"
    assert forge.pulls == []
    # Confirmed the evaluator ran in a clean detached worktree, NOT the agent workspace
    assert seen_dirs and seen_dirs[-1] != (run_root / "runs" / "study-ign-fail" / "ws")

    # 2. Tracked file in sealed candidate_sha passes verification in the clean checkout
    out_ok = live_study(
        config=StudyRunConfig(target="owner/repo", bot_login=BOT, study_slug="trk"),
        run_root=run_root,
        run_id="study-trk-ok",
        harness=FakeStudyHarness(
            edits={
                "reports/trk/README.md": "# Report\n",
                "reports/trk/tables.md": "| a | 1 |\n",
                "reports/README.md": "# Studies\n| trk | ok |\n",
                "reports/tracked_ok.txt": "committed in candidate\n",
            }
        ),
        evaluator=_FileCheckEvaluator("reports/tracked_ok.txt"),
        github=forge,  # type: ignore[arg-type]
        bot_auth=None,
        now=1001.0,
    )
    assert out_ok.outcome == "studied"
    assert len(forge.pulls) == 1
    assert seen_dirs[-1] != (run_root / "runs" / "study-trk-ok" / "ws")


def test_ordinary_climb_with_study_agent_id_is_not_classified_as_study(tmp_path: Path) -> None:
    from outerloop.orchestrator import RunConfig
    from outerloop.study import is_study_record

    # Ordinary climb carrying agent_id="study-01" MUST NOT be classified as a study
    climb_rec = RunRecord(
        run_id="my-bench-20261221-study-01",
        target="owner/repo",
        task_title="my-bench",
        state=PARKED,
        benchmark="my-bench",
        agent_id="study-01",
    )
    assert is_study_record(climb_rec) is False
    assert (
        RunConfig(target="owner/repo", benchmark="my-bench", agent_id="study-01").branch_prefix
        == "feat/auto/study-01"
    )
    assert (
        RunConfig(target="owner/repo", benchmark="", agent_id="study-01").branch_prefix
        == "feat/study/study-01"
    )

    # Real study record (including after PR open / _clear_stage) stays classified as study
    bare = _seed_study_repo(tmp_path)
    forge = FakeStudyForge(bare=bare)
    run_root = tmp_path / "runs-root"
    out = live_study(
        config=StudyRunConfig(target="owner/repo", bot_login=BOT, study_slug="id-chk"),
        run_root=run_root,
        run_id="study-id-chk-1",
        harness=FakeStudyHarness(
            edits={
                "reports/id-chk/README.md": "# Report\n",
                "reports/id-chk/tables.md": "| a | 1 |\n",
                "reports/README.md": "# Studies\n| id-chk | ok |\n",
            }
        ),
        evaluator=FakeStudyEvaluator(),
        github=forge,  # type: ignore[arg-type]
        bot_auth=None,
        now=1000.0,
    )
    assert out.outcome == "studied"
    saved = load_record(run_root, "study-id-chk-1")
    assert saved.state == PARKED and saved.pr_url
    assert saved.stage.get("role") == "study"
    assert is_study_record(saved) is True


def test_sweep_reserves_study_and_global_capacity_before_waking_parked_study_pr(
    tmp_path: Path,
) -> None:
    # Configure max_active_studies: 1
    contract_one = STUDY_CONTRACT.replace("max_active_studies: 2", "max_active_studies: 1")
    bare = _seed_study_repo(tmp_path, contract_text=contract_one)
    forge = FakeStudyForge(bare=bare)
    run_root = tmp_path / "runs-root"

    out = live_study(
        config=StudyRunConfig(target="owner/repo", bot_login=BOT, study_slug="pr-cap"),
        run_root=run_root,
        run_id="study-pr-cap-1",
        harness=FakeStudyHarness(
            edits={
                "reports/pr-cap/README.md": "# Report\n",
                "reports/pr-cap/tables.md": "| a | 1 |\n",
                "reports/README.md": "# Studies\n| pr-cap | ok |\n",
            }
        ),
        evaluator=FakeStudyEvaluator(),
        github=forge,  # type: ignore[arg-type]
        bot_auth=None,
        now=1000.0,
    )
    assert out.outcome == "studied"

    # Occupy the 1/1 study slot with another active RUNNING study
    active_study = RunRecord(
        run_id="study-active-2",
        target="owner/repo",
        task_title="study: active-2",
        state=RUNNING,
        agent_id="study-01",
        created=1500.0,
        updated=1500.0,
        stage={"role": "study", "study_slug": "active-2"},
    )
    save_record(run_root, active_study, 1500.0)

    # Human posts a review comment on PR #1
    forge.pr_comments[1] = [
        {
            "id": 501,
            "body": "Please add a sensitivity table.",
            "user": {"login": "alice"},
            "author_association": "OWNER",
            "created_at": "2026-01-01T00:10:00Z",
        }
    ]

    woken_calls: list[tuple[str, str]] = []

    class _RecorderDispatcher:
        def dispatch(self, record: RunRecord, reason: str) -> str:
            woken_calls.append((record.run_id, reason))
            return "job-wake-1"

    # Sweep 1: study slot is full (1/1) -> parked study PR must be DEFERRED, NOT woken!
    rep1 = sweep(
        run_root,
        _FakeCompute(),  # type: ignore[arg-type]
        _RecorderDispatcher(),
        now=1600.0,
        github=forge,
        bot_login=BOT,
    )
    assert woken_calls == []
    assert rep1.woken == ()
    assert "study-pr-cap-1" in rep1.deferred

    # End the active study (freeing the study slot), but block via global max_active_attempts=1
    # occupied by an active climb!
    save_record(
        run_root,
        RunRecord(**{**active_study.__dict__, "state": ENDED, "ending": ABORTED}),
        1650.0,
    )
    (run_root / "limits.toml").write_text('[targets."owner/repo"]\nmax_active_attempts = 1\n')
    active_climb = RunRecord(
        run_id="climb-active-1",
        target="owner/repo",
        task_title="my-bench",
        state=RUNNING,
        benchmark="my-bench",
        agent_id="agent-01",
        created=1650.0,
        updated=1650.0,
    )
    save_record(run_root, active_climb, 1650.0)

    # Sweep 2: study slot is free, but global max_active_attempts=1 is full -> still DEFERRED!
    rep2 = sweep(
        run_root,
        _FakeCompute(),  # type: ignore[arg-type]
        _RecorderDispatcher(),
        now=1700.0,
        github=forge,
        bot_login=BOT,
    )
    assert woken_calls == []
    assert "study-pr-cap-1" in rep2.deferred

    # End the active climb -> both study slot and global cap are free -> study PR WAKES!
    save_record(
        run_root,
        RunRecord(**{**active_climb.__dict__, "state": ENDED, "ending": ABORTED}),
        1750.0,
    )
    rep3 = sweep(
        run_root,
        _FakeCompute(),  # type: ignore[arg-type]
        _RecorderDispatcher(),
        now=1800.0,
        github=forge,
        bot_login=BOT,
    )
    assert ("study-pr-cap-1", "inbox") in rep3.woken
    assert woken_calls == [("study-pr-cap-1", "inbox messages")]


def test_study_verify_allows_temp_files_and_git_metadata_in_isolated_clone(tmp_path: Path) -> None:
    bare = _seed_study_repo(tmp_path)
    forge = FakeStudyForge(bare=bare)
    run_root = tmp_path / "runs-root"

    git_heads: list[str] = []

    class _PycacheAndGitEvaluator:
        mutate_tracked: bool = False

        def check(self, workspace: Path, command: str) -> None:
            # Isolated standalone .git dir: git metadata works without sharing parent .git
            assert (workspace / ".git").is_dir()
            head = _git(workspace, "rev-parse", "HEAD").strip()
            assert len(head) == 40
            git_heads.append(head)
            # Creating temp/ignored files (e.g. Python bytecode) must NOT fail verification
            (workspace / "__pycache__").mkdir(exist_ok=True)
            (workspace / "__pycache__" / "mod.pyc").write_bytes(b"\x00pyc")
            (workspace / ".pytest_cache").mkdir(exist_ok=True)
            (workspace / ".pytest_cache" / "state").write_text("ok\n")
            if self.mutate_tracked:
                (workspace / "reports" / "mut" / "README.md").write_text("tampered\n")

    ev_ok = _PycacheAndGitEvaluator()
    out_ok = live_study(
        config=StudyRunConfig(target="owner/repo", bot_login=BOT, study_slug="gitmeta"),
        run_root=run_root,
        run_id="study-gitmeta-ok",
        harness=FakeStudyHarness(
            edits={
                "reports/gitmeta/README.md": "# Report\n",
                "reports/gitmeta/tables.md": "| a | 1 |\n",
                "reports/README.md": "# Studies\n| gitmeta | ok |\n",
            }
        ),
        evaluator=ev_ok,
        github=forge,  # type: ignore[arg-type]
        bot_auth=None,
        now=1000.0,
    )
    assert out_ok.outcome == "studied"
    assert len(git_heads) == 1

    # Modifying a tracked file during verification is still caught
    ev_mut = _PycacheAndGitEvaluator()
    ev_mut.mutate_tracked = True
    out_mut = live_study(
        config=StudyRunConfig(target="owner/repo", bot_login=BOT, study_slug="mut"),
        run_root=run_root,
        run_id="study-gitmeta-mut",
        harness=FakeStudyHarness(
            edits={
                "reports/mut/README.md": "# Report\n",
                "reports/mut/tables.md": "| a | 1 |\n",
                "reports/README.md": "# Studies\n| mut | ok |\n",
            }
        ),
        evaluator=ev_mut,
        github=forge,  # type: ignore[arg-type]
        bot_auth=None,
        now=1001.0,
    )
    assert out_mut.outcome == "study-gate-failed"


def test_service_study_counts_reused_agent_id_runs_individually(tmp_path: Path) -> None:
    # max_active_studies: 2 in STUDY_CONTRACT
    c = load_contract(STUDY_CONTRACT, "owner/repo")
    now = 1_700_000_000.0
    spec = ServiceSpec(
        target="owner/repo",
        home=tmp_path,
        run_root=tmp_path,
        image="",
        account="",
        partition="",
        gpu_partition="gpu",
        bot_login=BOT,
        panel="",
    )
    issue = {
        "number": 105,
        "title": "Third study",
        "body": "Should wait.",
        "user": {"login": "alice"},
        "author_association": "OWNER",
        "labels": [{"name": "outerloop:study"}],
    }
    forge = FakeStudyForge(bare=tmp_path, issues=[issue])
    compute: Any = _FakeCompute()

    # Two distinct slot-holding studies BOTH using agent_id="study-01" (reused slot)
    woken_pr = RunRecord(
        run_id="study-woken-pr",
        target="owner/repo",
        task_title="study: woken",
        state=PARKED,
        pr_url="https://example.test/owner/repo/pull/1",
        agent_id="study-01",
        experiment_job_id="777",
        created=now - 200,
        updated=now - 50,
        stage={"role": "study", "phase": "author-sleep", "afterany": "afterany:777"},
    )
    newer_active = RunRecord(
        run_id="study-newer-active",
        target="owner/repo",
        task_title="study: newer",
        state=RUNNING,
        agent_id="study-01",
        created=now - 100,
        updated=now - 10,
        stage={"role": "study"},
    )
    assert (
        service_study(
            tmp_path, forge, compute, spec, now, c, dry_run=True, records=[woken_pr, newer_active]
        )
        is None
    )


def test_study_cli_run_id_includes_agent_id_and_target_hash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from datetime import UTC, datetime

    from outerloop import study as study_mod
    from outerloop.attempt import AttemptOutcome
    from outerloop.disk import MountHealth

    key_file = tmp_path / "claude_key"
    key_file.write_text("sk-claude-test\n")
    key_file.chmod(0o600)
    monkeypatch.setenv("OUTERLOOP_CLAUDE_KEY_FILE", str(key_file))
    monkeypatch.delenv("OUTERLOOP_AUTHOR_ENDPOINT", raising=False)
    monkeypatch.delenv("OUTERLOOP_AUTHOR_BACKEND", raising=False)
    monkeypatch.setattr(
        "outerloop.disk.check_mount",
        lambda *_a, **_k: MountHealth(
            path=str(tmp_path), writable=True, free_bytes=10**12, min_free_bytes=1
        ),
    )

    fixed_now = datetime(2026, 12, 22, 12, 0, 0, tzinfo=UTC)

    class _FixedDatetime(datetime):
        @classmethod
        def now(cls, tz: Any = None) -> Any:
            return fixed_now

    monkeypatch.setattr(study_mod, "datetime", _FixedDatetime)

    forge = FakeStudyForge(bare=tmp_path)
    monkeypatch.setattr(study_mod, "forge_from_env", lambda *_a, **_k: forge)

    run_ids: list[str] = []

    def fake_live_study(**kwargs: Any) -> AttemptOutcome:
        run_ids.append(kwargs["run_id"])
        return AttemptOutcome(run_id=kwargs["run_id"], outcome="studied", pr_url="", report_path="")

    monkeypatch.setattr(study_mod, "live_study", fake_live_study)

    for target, agent in [
        ("owner/repo-a", "study-01"),
        ("owner/repo-a", "study-02"),
        ("owner/repo-b", "study-01"),
    ]:
        rc = study_mod.main(
            [
                "--target",
                target,
                "--run-root",
                str(tmp_path),
                "--agent-id",
                agent,
                "--study-slug",
                "ablation",
                "--uncontained",
            ]
        )
        assert rc == 0

    assert len(set(run_ids)) == 3
    assert all(len(rid) <= 128 for rid in run_ids)


def test_study_report_template_requires_covering_prefix_for_all_slugs() -> None:
    # A narrow scope like reports/study/ cannot satisfy reports/<study>/README.md
    # when an issue-derived slug resolves to reports/issue-40/README.md.
    # Keep index_file inside reports/study/ so ONLY the template fails coverage.
    narrow = STUDY_CONTRACT.replace(
        "allowed: [src/model/, reports/]", "allowed: [src/model/, reports/study/]"
    ).replace("index_file: reports/README.md", "index_file: reports/study/index.md")
    with pytest.raises(ScopeError, match=r"reports/<study>/README\.md.*not covered"):
        load_contract(narrow, "owner/repo")

    # Root-level placeholder without a covering directory is also rejected.
    root_placeholder = STUDY_CONTRACT.replace("reports/<study>/README.md", "<study>/README.md")
    with pytest.raises(ScopeError, match=r"not covered by study\.scope\.allowed"):
        load_contract(root_placeholder, "owner/repo")

    # Normalized-away placeholder (reports/<study>/../README.md -> reports/README.md)
    # must validate cleanly without raising StopIteration.
    collapsed = STUDY_CONTRACT.replace("reports/<study>/README.md", "reports/<study>/../README.md")
    assert load_contract(collapsed, "owner/repo").study is not None

    # Parent directory reports/ covers every possible slug.
    assert load_contract(STUDY_CONTRACT, "owner/repo").study is not None


def test_study_pr_followup_sleep_gate_failure_allows_subsequent_review_wake(
    tmp_path: Path,
) -> None:
    bare = _seed_study_repo(tmp_path)
    forge = FakeStudyForge(bare=bare)
    run_root = tmp_path / "runs-root"
    compute = _FakeCompute()
    dispatch = DispatchSettings(compute=compute, image="", account="", partition="")  # type: ignore[arg-type]

    first = live_study(
        config=StudyRunConfig(target="owner/repo", bot_login=BOT, study_slug="pr-gate"),
        run_root=run_root,
        run_id="study-pr-gate-1",
        harness=FakeStudyHarness(
            edits={
                "reports/pr-gate/README.md": "# Report v1\n",
                "reports/pr-gate/tables.md": "| a | 1 |\n",
                "reports/README.md": "# Studies\n| pr-gate | ok |\n",
            },
        ),
        evaluator=FakeStudyEvaluator(),
        github=forge,  # type: ignore[arg-type]
        bot_auth=None,
        now=1000.0,
    )
    assert first.outcome == "studied" and first.pr_url

    # Follow-up review wake launches an experiment job and parks in author-sleep.
    parked_res = resume_run(
        run_root,
        "study-pr-gate-1",
        dispatch=dispatch,
        github=forge,  # type: ignore[arg-type]
        bot_auth=None,
        now=1200.0,
        harness=FakeStudyHarness(
            edits={},
            edits_on_resume={"reports/pr-gate/README.md": "# Report v2 wip\n"},
            syscalls_on_resume={
                "type": "sleep",
                "launches": [
                    {
                        "name": "followup-cell",
                        "command": "echo 'ok'",
                        "minutes": 5,
                        "artifacts": [],
                        "why": "PR review ablation",
                    }
                ],
            },
        ),
        spec=study_spec(),
        study_evaluator=FakeStudyEvaluator(),
    )
    assert parked_res.outcome == "parked"

    # Follow-up wakes, edits workspace, and fails the study gate (verify command fails).
    failed_res = resume_run(
        run_root,
        "study-pr-gate-1",
        dispatch=dispatch,
        github=forge,  # type: ignore[arg-type]
        bot_auth=None,
        now=1400.0,
        harness=FakeStudyHarness(
            edits={},
            edits_on_resume={"reports/pr-gate/README.md": "# Report v2 broken\n"},
            syscalls_on_resume={"type": "sleep", "submit": True, "report": "v2 broken"},
        ),
        spec=study_spec(),
        study_evaluator=FakeStudyEvaluator(should_fail=True),
    )
    assert failed_res.outcome == "study-gate-failed"
    rec = load_record(run_root, "study-pr-gate-1")
    assert rec.state == PARKED
    assert not rec.stage.get("syscall_launches")

    # Next review wake MUST NOT abort with WorkspaceDrift; author fixes and publishes cleanly.
    fixed_res = resume_run(
        run_root,
        "study-pr-gate-1",
        dispatch=dispatch,
        github=forge,  # type: ignore[arg-type]
        bot_auth=None,
        now=1600.0,
        harness=FakeStudyHarness(
            edits={},
            edits_on_resume={"reports/pr-gate/README.md": "# Report v2 fixed\n"},
            syscalls_on_resume={"type": "sleep", "submit": True, "report": "v2 fixed"},
        ),
        spec=study_spec(),
        study_evaluator=FakeStudyEvaluator(),
    )
    assert fixed_res.outcome == "studied"
    assert load_record(run_root, "study-pr-gate-1").state == PARKED


def test_study_pr_followup_sleep_checks_workspace_drift(tmp_path: Path) -> None:
    bare = _seed_study_repo(tmp_path)
    forge = FakeStudyForge(bare=bare)
    run_root = tmp_path / "runs-root"
    compute = _FakeCompute()
    dispatch = DispatchSettings(compute=compute, image="", account="", partition="")  # type: ignore[arg-type]

    first = live_study(
        config=StudyRunConfig(target="owner/repo", bot_login=BOT, study_slug="pr-drift"),
        run_root=run_root,
        run_id="study-pr-drift-1",
        harness=FakeStudyHarness(
            edits={
                "reports/pr-drift/README.md": "# Report v1\n",
                "reports/pr-drift/tables.md": "| a | 1 |\n",
                "reports/README.md": "# Studies\n| pr-drift | ok |\n",
            },
        ),
        evaluator=FakeStudyEvaluator(),
        github=forge,  # type: ignore[arg-type]
        bot_auth=None,
        now=1000.0,
    )
    assert first.outcome == "studied" and first.pr_url

    # Follow-up review wake launches an experiment job and parks in author-sleep.
    parked_res = resume_run(
        run_root,
        "study-pr-drift-1",
        dispatch=dispatch,
        github=forge,  # type: ignore[arg-type]
        bot_auth=None,
        now=1200.0,
        harness=FakeStudyHarness(
            edits={},
            edits_on_resume={"reports/pr-drift/README.md": "# Report v2 wip\n"},
            syscalls_on_resume={
                "type": "sleep",
                "launches": [
                    {
                        "name": "followup-cell",
                        "command": "echo 'ok'",
                        "minutes": 5,
                        "artifacts": [],
                        "why": "PR review ablation",
                    }
                ],
            },
        ),
        spec=study_spec(),
        study_evaluator=FakeStudyEvaluator(),
    )
    assert parked_res.outcome == "parked"
    rec = load_record(run_root, "study-pr-drift-1")
    assert (
        rec.pr_url and rec.stage.get("phase") == "author-sleep" and rec.stage.get("candidate_sha")
    )

    # Mutate the parked study PR workspace before the follow-up wake runs.
    ws_path = run_root / "runs" / "study-pr-drift-1" / "ws"
    (ws_path / "reports" / "pr-drift" / "README.md").write_text("# Externally tampered\n")

    drifted = resume_run(
        run_root,
        "study-pr-drift-1",
        dispatch=dispatch,
        github=forge,  # type: ignore[arg-type]
        bot_auth=None,
        now=1500.0,
        harness=FakeStudyHarness(edits={}),
        spec=study_spec(),
        study_evaluator=FakeStudyEvaluator(),
    )
    assert drifted.outcome == "attempt-error"
    ended = load_record(run_root, "study-pr-drift-1")
    assert ended.state == ENDED
    assert "drifted" in (ended.ending_note or "").lower()
