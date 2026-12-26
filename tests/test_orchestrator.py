"""The single-benchmark climb, against fakes for every seam."""

from __future__ import annotations

import sys
from dataclasses import dataclass, field, replace
from pathlib import Path

import pytest

from fakes import FakeHarness
from outerloop.container import ApptainerRuntime
from outerloop.harness import SessionResult
from outerloop.orchestrator import (
    EvalError,
    RunConfig,
    attempt_once,
    improved,
    metric_from_output,
    pr_body,
)

CONTRACT = """
benchmarks:
  - name: tsp
    command: uv run python -m pilot.eval --benchmark tsp --json
    metric: mean_tour_length
    direction: min
  - name: sokoban
    command: uv run python -m pilot.eval --benchmark sokoban --json
    metric: solve_rate
    direction: max
budgets: {gpu_hours_per_run: 1, runs_per_week: 10}
scope: {allowed: [src/pilot/solvers/]}
roadmap: docs/roadmap.md
"""

CONFIG = RunConfig(target="org/pilot", benchmark="tsp")


def ok_session(text: str = "Report: replaced NN with NN+2-opt.") -> SessionResult:
    return SessionResult(
        stop_reason="end_turn",
        is_error=False,
        cost_usd=1.25,
        num_turns=20,
        session_id="s1",
        final_text=text,
        transcript_path="",
    )


@dataclass
class FakeEvaluator:
    """Returns queued metric values; records calls."""

    values: list[float] = field(default_factory=list)
    calls: list[tuple[str, str]] = field(default_factory=list)
    seen_env: list = field(default_factory=list)
    seen_ws: list = field(default_factory=list)

    def evaluate(self, workspace: Path, command: str, metric: str, extra_env=None) -> float:
        self.calls.append((command, metric))
        self.seen_env.append(dict(extra_env) if extra_env else None)
        self.seen_ws.append(workspace)
        value = self.values.pop(0)
        if isinstance(value, Exception):
            raise value
        return value


def _wire(evaluator, workspace, base_ws=None):
    """An inline measurer over the fake evaluator + a fake snapshot, mirroring
    the real wiring's semantics minus git: each measure is evaluated once per
    identity (sha + contract facts) and cached — like the one measurer's slot
    cache — so call-count assertions see one eval per distinct measure."""

    class _InlineMeasurer:
        def __init__(self) -> None:
            self._cache: dict = {}

        def results(self, measures):
            from outerloop.orchestrator import EvalError as _EvalError

            out = {}
            for m in measures:
                key = (m.name, m.tree_sha, m.command, m.metric, m.extra_env)
                if key not in self._cache:
                    ws = base_ws if (base_ws is not None and m.tree_sha == "base") else workspace
                    try:
                        self._cache[key] = evaluator.evaluate(
                            ws, m.command, m.metric, extra_env=m.env() or None
                        )
                    except _EvalError as exc:
                        # both real backends name the failing measure
                        raise _EvalError(f"{m.name}: {exc}") from exc
                out[m.name] = self._cache[key]
            return out

    counter = {"n": 0}

    def snapshot() -> str:
        counter["n"] += 1
        return f"cand{counter['n']}"

    return _InlineMeasurer(), snapshot


def run_climb(
    tmp_path,
    values=(),
    session=None,
    config=CONFIG,
    changed=None,
    harness=None,
    contract=None,
    measurer=None,
    snapshot=None,
    inbox_dir=None,
    **kw,
):
    """attempt_once over the standard fake wiring; every seam is overridable
    (a custom `measurer`/`snapshot`/`inbox_dir` replaces the inline ones, and
    `changed` may be a list or a callable returning the paths per call)."""
    harness = harness or FakeHarness(result=session or ok_session())
    evaluator = FakeEvaluator(values=list(values))
    if measurer is None or snapshot is None:
        wired, wired_snapshot = _wire(evaluator, tmp_path)
        measurer = measurer or wired
        snapshot = snapshot or wired_snapshot
    # `created` is a brief-only input, so a resume rejects it; a fresh run gets the
    # usual stamp. (Callers can still override via kw.)
    if "created" not in kw and not kw.get("resume_session_id"):
        kw["created"] = "2026-08-06T00:00:00Z"
    if changed is None:
        changed = ["src/pilot/solvers/tsp.py"]
    result = attempt_once(
        config,
        contract or CONTRACT,
        tmp_path,
        harness,
        measurer,
        "base",
        snapshot,
        inbox_dir=inbox_dir or run_dir(tmp_path),
        ruler="mean tour length over the frozen pool",
        changed_paths=changed if callable(changed) else (lambda: changed),
        **kw,
    )
    return result, harness, evaluator


def run_dir(tmp_path: Path) -> Path:
    """The inbox directory `run_climb` wires by default."""
    return tmp_path.parent / f"{tmp_path.name}-run"


def refusal_receipts(directory: Path) -> list:
    """The kernel's refusal receipts in a run's inbox, oldest first."""
    from outerloop.inbox import pending

    return [m for m in pending(directory, 0) if m.key.startswith("refusal:")]


def test_improvement_end_to_end(tmp_path: Path) -> None:
    # The gate re-measures both sides ([13.876, 13.10]) after the session; the
    # result includes the sealed candidate sha for the caller to publish.
    result, _, evaluator = run_climb(tmp_path, [13.876, 13.10], brief_baseline=13.876)
    assert result.outcome == "improved"
    assert result.baseline == 13.876  # measured by the gate, not the ledger
    assert result.candidate == 13.10
    assert result.candidate_sha == "cand1"
    assert result.branch == "feat/auto/agent-01/tsp"
    # eval ran twice (baseline + candidate) with the contract's command
    assert (
        evaluator.calls
        == [("uv run python -m pilot.eval --benchmark tsp --json", "mean_tour_length")] * 2
    )


def test_measure_event_records_ruler_image_and_result_refs(tmp_path: Path) -> None:
    import hashlib

    from outerloop.trajectory import read

    evaluator = FakeEvaluator(values=[13.876, 13.10])
    measurer, snapshot = _wire(evaluator, tmp_path)
    image = tmp_path / "image.sif"
    image.write_bytes(b"container image bytes")
    measurer.image = str(image)
    directory = run_dir(tmp_path)
    directory.mkdir(parents=True, exist_ok=True)
    files = []
    for name, body in (("candidate-exit-code", b"0"), ("candidate-stdout", b'{"v": 13.1}')):
        path = directory / name
        path.write_bytes(body)
        files.append(path)

    measurer.result_files = lambda measures: tuple(files)
    run_climb(
        tmp_path,
        measurer=measurer,
        snapshot=snapshot,
        ruler_sha=lambda sha: f"ruler-{sha}",
    )

    event = next(e for e in read(directory) if e["type"] == "measure")
    assert event["data"]["ruler"] == "ruler-cand1"
    assert event["data"]["image_sha256"] == hashlib.sha256(image.read_bytes()).hexdigest()
    assert event["refs"] == [
        {"path": path.name, "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}
        for path in files
    ]


def test_brief_carries_the_ledger_baseline_and_leaves_publishing_to_the_author(
    tmp_path: Path,
) -> None:
    # `brief_baseline` is the ledger's last-known score, for the brief only; it
    # is stated as a FACT (a distinct value proves it flowed through, rather
    # than the gate's measurement) and the finish stays the author's call.
    _, harness, _ = run_climb(tmp_path, [13.876, 13.10], brief_baseline=11.111)
    brief_text = harness.calls[0][0]
    assert "currently 11.111" in brief_text
    assert "lower is better" in brief_text  # metric direction as context
    assert "You decide when your result is worth publishing" in brief_text
    assert "src/pilot/solvers/" in brief_text


def test_attempt_once_resume_entry_skips_the_brief(tmp_path: Path) -> None:
    # A resumed session gets only its pending inbox and current budgets.
    from outerloop.inbox import AUTHOR_PROTOCOL, Message, append

    append(
        run_dir(tmp_path),
        Message(0, "note", "human", "", 1.0, "note:1", {"text": "beat 13.876"}),
    )
    result, harness, _ = run_climb(tmp_path, [13.876, 13.10], resume_session_id="prev-sess")
    assert result.outcome == "improved"
    brief_text, _ws, resumed = harness.calls[0]  # the FIRST call is the resume
    assert "# Task" not in brief_text
    assert "beat 13.876" in brief_text and resumed == "prev-sess"
    assert brief_text.startswith("Budgets:") and AUTHOR_PROTOCOL in brief_text


def test_resume_entry_requires_a_resuming_backend(tmp_path: Path) -> None:
    # resuming on a no-resume backend would end the climb as session-error; the
    # primitive rejects it up front (the depth loop picks resume-capable backends).
    # match the message unique to THIS check (not just "resume", which the coupling
    # error also contains) so a mis-firing precondition can't false-pass.
    with pytest.raises(ValueError, match="does not support resume"):
        run_climb(
            tmp_path,
            [13.876, 13.10],
            resume_session_id="prev-sess",
            harness=FakeHarness(result=ok_session(), supports_resume=False),
        )


def test_resume_entry_rejects_brief_only_inputs(tmp_path: Path) -> None:
    # a resume skips build_brief, so brief-only inputs would be silently dropped;
    # the primitive rejects them loudly (the same anti-silent-discard stance).
    for brief_only in (
        {"task_hypothesis": "try 3-opt"},
        {"lessons": "prior climbs overfit the pool"},
        {"recent_reports": ("last week's report",)},
        {"report_archive": True},
        {"created": "2026-08-06T00:00:00Z"},
        {"line_ref": "agents/agent-07"},
        {"line_memory": "- depth pays"},
        {"line_divergence": "1 file changed"},
        {"brief_baseline": 13.876},
    ):  # every one of the nine guarded brief-only inputs, so dropping any regresses
        with pytest.raises(ValueError, match="no effect on a resume"):
            run_climb(
                tmp_path,
                [13.876, 13.10],
                resume_session_id="prev-sess",
                **brief_only,
            )


def test_first_run_brief_has_no_baseline_number(tmp_path: Path) -> None:
    # a benchmark's first climb has no ledger entry -> the brief drops the
    # reference number (never the gate, which still measures both sides).
    result, harness, _ = run_climb(tmp_path, [13.876, 13.10])  # brief_baseline defaults None
    assert result.outcome == "improved" and result.baseline == 13.876
    brief_text = harness.calls[0][0]
    assert "current score unknown" in brief_text  # no reference number
    assert "currently" not in brief_text  # and no fabricated baseline
    assert "lower is better" in brief_text  # the metric context still orients


# --- author syscalls (research-loop-buildout.md Phase A): the sleep side ---


def _write_syscall(tmp_path: Path, payload: dict) -> None:
    import json

    d = tmp_path / ".outerloop"
    d.mkdir(exist_ok=True)
    # the tool tags every sleep with its syscall type; mirror that here
    (d / "syscall.json").write_text(json.dumps({"type": "sleep", **payload}))


def _fake_launcher(log: list):
    def launcher(sha: str, request) -> str:
        log.append((sha, request))
        ids = [f"90{i}" for i in range(len(request.launches))]
        return "afterany:" + ":".join(ids) if ids else ""  # same contract as the real one

    return launcher


DEEP_CONTRACT = CONTRACT.replace(
    "metric: mean_tour_length", "metric: mean_tour_length\n    depth_k: 3"
)


def test_author_sleep_parks_on_a_sealed_snapshot(tmp_path: Path) -> None:
    # the author launched work and slept: the tree is sealed, the launcher is
    # handed the request, and the park carries request + budget counts.
    from outerloop.orchestrator import RunParked

    _write_syscall(
        tmp_path,
        {
            "launches": [{"name": "probe", "command": "uv run probe.py"}],
            "messages": [{"to": "self", "text": "check tails", "reply_to": None}],
        },
    )
    launched: list = []
    with pytest.raises(RunParked) as exc:
        run_climb(tmp_path, [], contract=DEEP_CONTRACT, launcher=_fake_launcher(launched))
    p = exc.value
    assert p.phase == "author-sleep"
    assert p.afterany == "afterany:900"
    assert p.candidate_sha == "cand1"  # sealed BEFORE the jobs were submitted
    assert p.syscall is not None and p.syscall.messages[0]["text"] == "check tails"
    assert p.launches_used == 1 and p.sleeps_used == 1
    sha, request = launched[0]
    assert sha == "cand1" and request.launches[0].name == "probe"


def test_sweep_pace_is_clamped_to_the_contracts_gpu_ceiling(tmp_path: Path) -> None:
    """A sweep's concurrency is clamped to `max_concurrent_gpus // gpus` before
    the launcher sees it and before the park records it; never refused."""
    from outerloop.orchestrator import RunParked

    contract = DEEP_CONTRACT.replace(
        "budgets: {gpu_hours_per_run: 1, runs_per_week: 10}",
        "budgets: {gpu_hours_per_run: 1, runs_per_week: 10, max_concurrent_gpus: 3}",
    )
    _write_syscall(tmp_path, {"launches": [{"name": "s", "command": "x", "array": 8}]})
    launched: list = []
    with pytest.raises(RunParked) as exc:
        run_climb(tmp_path, [], contract=contract, launcher=_fake_launcher(launched))
    _sha, request = launched[0]
    assert request.launches[0].concurrency == 3  # tsp has no gpus: the ceiling counts tasks
    assert exc.value.syscall is not None and exc.value.syscall.launches[0].concurrency == 3


def test_checkpoint_sleep_parks_with_no_dependency(tmp_path: Path) -> None:
    from outerloop.orchestrator import RunParked

    _write_syscall(tmp_path, {"launches": []})
    with pytest.raises(RunParked) as exc:
        run_climb(tmp_path, [], contract=DEEP_CONTRACT, launcher=_fake_launcher([]))
    assert exc.value.afterany == "" and exc.value.sleeps_used == 1
    assert exc.value.launches_used == 0  # a checkpoint burns only the sleep
    from outerloop.trajectory import read

    decisions = [
        event["data"] for event in read(run_dir(tmp_path)) if event["type"] == "syscall.decision"
    ]
    assert decisions == [{"verb": "sleep", "outcome": "accepted", "reason": ""}]


@pytest.mark.parametrize("capacity_wait", [False, True])
def test_submit_parks_the_dispatched_gate_with_the_submitted_marker(
    tmp_path: Path, capacity_wait: bool
) -> None:
    # `submit` is a launch whose job is the GATE (buildout Phase B): the tree
    # is sealed, the dispatched gate parks the run as a candidate carrying the
    # submitted marker + budget counts, and a sibling launch rides the same
    # afterany, submitted on the sealed sha.
    from outerloop.orchestrator import RunParked

    _write_syscall(
        tmp_path,
        {
            "launches": [{"name": "probe", "command": "uv run probe.py"}],
            "submit": True,
            "report": "H: the change helps",
        },
    )
    launched: list = []
    harness = FakeHarness(result=ok_session())
    m = ParkingMeasurer(park_on_call=1)
    if capacity_wait:
        from outerloop.measure import MeasurementPending

        def wait(*args, **kwargs):
            raise MeasurementPending((), capacity_wait=True, note="measure infrastructure wait")

        m.results = wait  # type: ignore[method-assign]
    with pytest.raises(RunParked) as exc:
        run_climb(
            tmp_path,
            harness=harness,
            contract=DEEP_CONTRACT,
            measurer=m,
            snapshot=_bare_snapshot(),
            launcher=_fake_launcher(launched),
        )
    p = exc.value
    assert p.phase == "candidate" and p.submitted
    assert p.syscall is not None and p.syscall.submit
    assert p.launches_used == 1 and p.sleeps_used == 1  # the submit rode one sleep
    assert p.afterany.endswith(":900")  # gate evals + the sibling launch, one afterany
    sha, request = launched[0]
    assert sha == "cand1" and request.launches[0].name == "probe"

    from outerloop.attempt import _park_run
    from outerloop.launchlog import read_ledger
    from outerloop.runstate import RunRecord

    assert p.wait_note == ("measure infrastructure wait" if capacity_wait else "")
    assert p.capacity_wait == capacity_wait
    record = RunRecord(run_id="test", target="org/pilot", task_title="t", state="running")
    _park_run(tmp_path, record, p, "ref", None, 1000)
    rows = read_ledger(tmp_path / "runs" / "test")
    assert len(rows) == 1
    assert rows[0]["event"] == "submitted"
    assert rows[0]["job_ids"] == ["900"]
    assert rows[0]["commit"] == "cand1"


def test_a_submits_sibling_sweep_is_clamped_too(tmp_path: Path) -> None:
    """The ceiling applies before either path: a submit's sibling launches are
    dispatched from the candidate park with the clamped pace."""
    from outerloop.orchestrator import RunParked

    contract = DEEP_CONTRACT.replace(
        "budgets: {gpu_hours_per_run: 1, runs_per_week: 10}",
        "budgets: {gpu_hours_per_run: 1, runs_per_week: 10, max_concurrent_gpus: 3}",
    )
    _write_syscall(
        tmp_path,
        {
            "launches": [{"name": "s", "command": "x", "array": 8}],
            "submit": True,
            "report": "H: the change helps",
        },
    )
    launched: list = []
    with pytest.raises(RunParked) as exc:
        run_climb(
            tmp_path,
            contract=contract,
            measurer=ParkingMeasurer(park_on_call=1),
            snapshot=_bare_snapshot(),
            launcher=_fake_launcher(launched),
        )
    assert exc.value.submitted
    _sha, request = launched[0]
    assert request.launches[0].concurrency == 3
    assert exc.value.syscall is not None and exc.value.syscall.launches[0].concurrency == 3


def test_stop_without_submit_is_unmeasured(tmp_path: Path) -> None:
    result, _harness, evaluator = run_climb(
        tmp_path, [], contract=DEEP_CONTRACT, launcher=_fake_launcher([])
    )
    assert result.outcome == "no-improvement" and result.note == "ended without a submit"
    assert evaluator.calls == []
    assert result.session is not None and result.session.final_text


def test_unchanged_tree_finish_is_never_measured(tmp_path: Path) -> None:
    """A finish with no changed paths has nothing to measure — the gate
    would compare base against itself (metered or not)."""
    result, _, evaluator = run_climb(tmp_path, [13.9], changed=[])
    assert result.outcome == "no-improvement"  # maps to the negative-result ending
    assert "no code change; metric noise" in result.note
    assert evaluator.calls == []  # nothing was measured


def test_submitted_unchanged_tree_is_fed_back_without_a_gate(tmp_path: Path) -> None:
    """A submit sealing an unchanged tree runs no base-vs-base gate: the
    author gets the feedback (and the eval charge back); conceding then
    ends the run honestly."""
    harness = _SeqHarness(["the claim", "conceded"], submit_on=(1,))
    result, _, evaluator = run_climb(tmp_path, [13.9], harness=harness, changed=[])
    assert result.outcome == "no-improvement"
    assert evaluator.calls == []  # base-vs-base was never run


def test_feature_off_metered_runs_still_measure_at_finish(tmp_path: Path) -> None:
    """With syscalls disabled (launcher None) zero launches is structural,
    not a choice: the terminal gate is the run's ONLY measurement and must
    run."""
    from outerloop.orchestrator import RunParked

    metered = CONTRACT.replace(
        "    metric: mean_tour_length\n",
        "    metric: mean_tour_length\n    gpus: 1\n    eval_minutes: 240\n",
    ).replace("gpu_hours_per_run: 1", "gpu_hours_per_run: 10")
    m = ParkingMeasurer(park_on_call=1)
    with pytest.raises(RunParked) as exc:  # the gate parked = it RAN
        run_climb(tmp_path, contract=metered, measurer=m, snapshot=_bare_snapshot(), launcher=None)
    assert exc.value.phase == "candidate"


def _gate_negative_attempt(tmp_path: Path, values, harness, contract: str = CONTRACT):
    """A submit the inline gate rejects: every seal has the same content, a
    stub launcher (nothing is ever launched)."""
    return run_climb(
        tmp_path,
        values,
        harness=harness,
        contract=contract,
        launcher=lambda sha, req: "",
        tree_of=lambda sha: "same-tree",
    )


def test_unchanged_tree_after_a_gate_negative_is_not_measured_again(tmp_path: Path) -> None:
    """The author hears the gate's negative and concludes without touching the
    tree: that verdict stands, and the identical tree is not sealed and
    measured a second time (the speedrun fleet paid a second 8 GPU-hour gate
    for an identical tree, 2026-08-28)."""
    harness = _SeqHarness(["the claim", "conceded"], submit_on=(1,))
    # a third eval would empty the queue
    result, _, evaluator = _gate_negative_attempt(tmp_path, [13.9, 13.9], harness)
    assert result.outcome == "no-improvement"
    assert harness.resumes == [None, "s1"]
    assert len(evaluator.calls) == 2


def test_identical_resubmit_is_told_so_without_a_second_gate(tmp_path: Path) -> None:
    """A resubmit of the tree the gate already judged runs nothing: the author
    is told the verdict stands and decides again (bounded by sleep_k)."""
    harness = _SeqHarness(["the claim", "again", "conceded"], submit_on=(1, 2))
    result, _, evaluator = _gate_negative_attempt(tmp_path, [13.9, 13.9], harness)
    assert result.outcome == "no-improvement"
    assert harness.resumes == [None, "s1", "s2"]
    assert len(evaluator.calls) == 2
    assert "identical to the candidate the gate already measured" in harness.prompts[2]
    from outerloop.trajectory import read

    assert len([event for event in read(run_dir(tmp_path)) if event["type"] == "measure"]) == 1


def test_conceding_after_an_errored_eval_ends_without_another_gate(tmp_path: Path) -> None:
    """The gate's eval errored; the author read the note and concluded
    without touching the tree. The attempt ends on that error — the
    identical tree is not evaluated again."""
    from outerloop.orchestrator import EvalError

    harness = _SeqHarness(["the claim", "conceded"], submit_on=(1,))
    result, _, evaluator = _gate_negative_attempt(
        tmp_path, [13.9, EvalError("job hit its walltime (TIMEOUT)")], harness
    )
    assert result.outcome == "no-improvement"
    assert result.note == "ended without a submit"
    assert harness.resumes == [None, "s1"]
    assert len(evaluator.calls) == 2


def test_resubmitting_after_an_errored_eval_runs_it_again(tmp_path: Path) -> None:
    """After an errored eval a resubmit of the same tree is the retry (more
    minutes declared, say): it is measured again, not answered from memory."""
    from outerloop.orchestrator import EvalError

    harness = _SeqHarness(["the claim", "again", "conceded"], submit_on=(1, 2))
    result, _, evaluator = _gate_negative_attempt(
        tmp_path, [13.9, EvalError("job hit its walltime (TIMEOUT)"), 13.9], harness
    )
    assert result.outcome == "no-improvement"
    assert harness.resumes == [None, "s1", "s2"]
    assert len(evaluator.calls) == 3
    assert "identical" not in harness.prompts[2]  # the retry ran; it was not refused


def test_resubmit_after_a_gate_verdict_keeps_scope_and_snapshot_guards(tmp_path: Path) -> None:
    """The early seal of a resubmit runs behind the same guards as the late
    one: an out-of-scope edit is a scope violation before anything is
    snapshotted, and a failed snapshot is the eval error it always was."""
    from outerloop.orchestrator import EvalError

    harness = _SeqHarness(["the claim", "again"], submit_on=(1, 2))
    seals = {"n": 0}

    def snapshot() -> str:
        seals["n"] += 1
        if seals["n"] > 1:
            raise EvalError("git objects unwritable")
        return f"cand{seals['n']}"

    result, _, _ = run_climb(
        tmp_path,
        [13.9, 13.9],
        harness=harness,
        snapshot=snapshot,
        launcher=lambda sha, req: "",
        tree_of=lambda sha: "same-tree",
    )
    assert result.outcome == "eval-error" and "snapshot" in result.note
    assert seals["n"] == 2

    harness = _SeqHarness(["the claim", "again", "still dirty", "abandoned"], submit_on=(1, 2, 3))
    paths = iter([["src/pilot/solvers/tsp.py"], ["docs/roadmap.md"], ["docs/roadmap.md"]])
    result, _, _ = run_climb(
        tmp_path,
        [13.9, 13.9],
        harness=harness,
        changed=lambda: next(paths),
        launcher=lambda sha, req: "",
        tree_of=lambda sha: "same-tree",
    )
    assert result.outcome == "no-improvement" and result.tree_rejected
    assert len(harness.prompts) == 4


def test_identical_resubmit_past_the_sleep_budget_ends_on_the_verdict(tmp_path: Path) -> None:
    """An exhausted submit is refused; the ensuing stop ends unmeasured."""
    one_sleep = CONTRACT.replace("    direction: min\n", "    direction: min\n    sleep_k: 1\n", 1)
    harness = _SeqHarness(["the claim", "again", "never reached"], submit_on=(1, 2))
    result, _, evaluator = _gate_negative_attempt(
        tmp_path, [13.9, 13.9], harness, contract=one_sleep
    )
    assert result.outcome == "no-improvement"
    assert harness.resumes == [None, "s1", "s2"]
    assert result.note == "ended without a submit"
    assert len(evaluator.calls) == 2


def test_inline_gate_never_dispatches_a_submits_sibling_launches(tmp_path: Path) -> None:
    # terra #144 r2: siblings dispatch only once the gate has PROVEN dispatched
    # (inside the MeasurementPending handler) — an inline gate would orphan
    # launch jobs no wake ever gathers. The author is told they did not run
    # and their budget stays unspent.
    _write_syscall(
        tmp_path,
        {
            "launches": [{"name": "probe", "command": "x"}],
            "submit": True,
            "report": "H: the change helps",
        },
    )
    launched: list = []
    result, _, _ = run_climb(
        tmp_path,
        [13.9, 13.9, 13.9],
        harness=_SeqHarness(["the claim", "conceded"]),
        launcher=_fake_launcher(launched),
    )
    assert result.outcome == "no-improvement"
    assert launched == []  # nothing dispatched, nothing orphaned


def test_syscalls_are_ignored_without_a_launcher(tmp_path: Path) -> None:
    # feature off (no launcher wired): a stray request file is inert and the
    # climb behaves exactly as today.
    _write_syscall(tmp_path, {"launches": [{"name": "probe", "command": "x"}]})
    result, _, _ = run_climb(tmp_path, [13.876, 13.10])
    assert result.outcome == "improved"
    assert (tmp_path / ".outerloop" / "syscall.json").exists()  # not even consumed


def test_over_budget_request_wakes_one_refusal_then_measures(tmp_path: Path) -> None:
    # depth_k=1 here: a two-launch ask exceeds the budget. The author is
    # woken ONCE with the refusal (same session), then the climb measures the
    # tree as it stands. Nothing was launched.
    _write_syscall(
        tmp_path,
        {"launches": [{"name": "a", "command": "x"}, {"name": "b", "command": "y"}]},
    )
    launched: list = []
    tight = CONTRACT.replace("    direction: min\n", "    direction: min\n    depth_k: 1\n", 1)
    result, harness, _ = run_climb(
        tmp_path, [13.876, 13.10], contract=tight, launcher=_fake_launcher(launched)
    )
    assert result.outcome == "no-improvement" and launched == []
    refusal_text, _ws, resumed = harness.calls[1]  # second call = the refusal wake
    assert "REFUSED" in refusal_text and "launch budget" in refusal_text
    assert resumed == "s1"  # the SAME session was woken


def test_author_sleep_refuses_an_out_of_scope_tree_before_launching(tmp_path: Path) -> None:
    # same invariant as the candidate path: an out-of-scope tree is never
    # snapshotted OR executed — a launch would run code from it in an external
    # job (the edit could be to the ruler itself). No snapshot, no jobs.
    _write_syscall(tmp_path, {"launches": [{"name": "probe", "command": "x"}]})
    launched: list = []
    result, _, _ = run_climb(
        tmp_path,
        [],
        contract=DEEP_CONTRACT,
        launcher=_fake_launcher(launched),
        changed=["docs/ruler-tamper.md"],
    )
    assert result.outcome == "no-improvement" and launched == []


def test_malformed_syscall_request_is_a_loud_error(tmp_path: Path) -> None:
    (tmp_path / ".outerloop").mkdir()
    (tmp_path / ".outerloop" / "syscall.json").write_text("{broken")
    result, _, _ = run_climb(tmp_path, [], launcher=_fake_launcher([]))
    assert result.outcome == "session-error"
    assert "unhonorable syscall request" in result.note


def test_noise_below_threshold_is_no_improvement(tmp_path: Path) -> None:
    result, _, _ = run_climb(tmp_path, [100.0, 99.9])  # 0.1% < 0.5% floor
    assert result.outcome == "no-improvement"


SEEDED_CONTRACT = CONTRACT.replace(
    "    direction: min\n",
    "    direction: min\n    seed_env: PILOT_TSP_SEED\n    min_delta: 0.5\n",
    1,
)


def test_seeded_benchmark_measures_both_sides_under_one_fresh_seed(tmp_path: Path) -> None:
    """seed_env: the orchestrator draws ONE seed per climb, pins baseline
    and candidate to it (paired), and reports it on the result for the
    ledger — nothing about the pool was knowable when the solver wrote."""
    result, _, evaluator = run_climb(tmp_path, [13.876, 13.10], contract=SEEDED_CONTRACT)
    assert result.outcome == "improved"
    first, second = evaluator.seen_env
    assert first is not None and set(first) == {"PILOT_TSP_SEED"}
    assert first == second  # paired: common random numbers
    assert result.run_seed == int(first["PILOT_TSP_SEED"]) > 0


def test_unseeded_benchmark_injects_nothing(tmp_path: Path) -> None:
    result, _, evaluator = run_climb(tmp_path, [13.876, 13.10])
    assert evaluator.seen_env == [None, None]
    assert result.run_seed == 0


def test_relative_floor_scales_with_the_level() -> None:
    from outerloop.orchestrator import benchmark_floor, clears_min_delta

    # 13% relative floor: at level 500 the floor is 65, at 550 it is 71.5
    assert benchmark_floor(500.0, None, 0.13) == 65.0
    assert benchmark_floor(550.0, None, 0.13) == 71.5
    # a max benchmark must beat the recorded best by more than the scaled floor
    assert clears_min_delta(500.0, 566.0, "max", None, 0.13)  # +66 > 65
    assert not clears_min_delta(500.0, 564.0, "max", None, 0.13)  # +64 < 65
    # both set: the more conservative (max) applies
    assert benchmark_floor(500.0, 100.0, 0.13) == 100.0  # abs 100 > rel 65
    assert benchmark_floor(500.0, 40.0, 0.13) == 65.0  # rel 65 > abs 40
    # neither: no floor
    assert benchmark_floor(500.0, None, None) == 0.0
    assert clears_min_delta(500.0, 500.001, "max", None, None)
    # a declared floor with a non-finite recorded best fails closed, not open
    assert not clears_min_delta(float("nan"), 600.0, "max", None, 0.13)
    assert not clears_min_delta(float("inf"), 600.0, "max", 5.0, None)


def test_clears_min_delta_is_direction_aware_and_absolute() -> None:
    from outerloop.orchestrator import clears_min_delta, reaches_floor

    assert clears_min_delta(12.0, 11.4, "min", 0.5)  # 0.6 > 0.5
    assert clears_min_delta(12.0, 11.5, "min", 0.5)  # exactly at the floor: credited
    # binary floats: 0.3 - 0.2 is 0.09999999999999998, still an exact-floor
    # improvement in the contract's decimal terms (absolute and relative)
    assert clears_min_delta(0.3, 0.2, "min", 0.1)
    assert clears_min_delta(0.2, 0.3, "max", 0.1)
    assert clears_min_delta(0.3, 0.27, "min", None, 0.1)  # floor 0.03 vs 0.02999…
    # a delta genuinely short of the floor is not rescued by the tolerance
    assert not clears_min_delta(0.3, 0.2000001, "min", 0.1)
    assert not clears_min_delta(0.3, 0.2700001, "min", None, 0.1)
    # exact decimal arithmetic: no tolerance for a short delta at any scale
    assert not clears_min_delta(1_000_000_000.0, 0.0009, "min", 999_999_999.9991 + 0.0009)
    assert clears_min_delta(1_000_000_000.0, 0.0, "min", 1_000_000_000.0)
    assert not reaches_floor(1_000_000_000.0, 0.0009, "min", 1_000_000_000.0, None)
    # an infinite floor (`min_delta: .inf` parses) is never reached, never a crash
    assert not clears_min_delta(10.0, 0.0, "min", float("inf"))
    assert not reaches_floor(10.0, 0.0, "min", float("inf"), None)
    assert not reaches_floor(10.0, 0.0, "min", float("nan"), None)
    assert not clears_min_delta(12.0, 11.6, "min", 0.5)  # 0.4 < 0.5: pool luck
    assert clears_min_delta(0.54, 0.65, "max", 0.10)
    assert not clears_min_delta(0.54, 0.60, "max", 0.10)  # inside pool luck
    assert clears_min_delta(12.0, 11.9, "min", None)  # no floor declared
    assert clears_min_delta(12.0, 11.9, "min", 0)  # zero floor = no floor
    assert not clears_min_delta(float("nan"), 11.9, "min", 0.5)


class ParkingMeasurer:
    """A Measurer that PARKS (raises MeasurementPending) on a chosen call —
    stands in for the dispatched backend without a cluster."""

    def __init__(self, park_on_call: int, values: dict[str, float] | None = None):
        self.park_on = park_on_call
        self.values = values or {}
        self.calls = 0

    def results(self, measures):
        from outerloop.measure import MeasurementPending

        self.calls += 1
        if self.calls == self.park_on:
            raise MeasurementPending(("101", "102"))
        return {m.name: self.values[m.name] for m in measures}


def _bare_snapshot():
    n = {"i": 0}

    def snapshot() -> str:
        n["i"] += 1
        return f"cand{n['i']}"

    return snapshot


def test_candidate_measure_parks_after_the_session(tmp_path: Path) -> None:
    # The ONLY park: the session runs (no pre-session baseline), then the gate
    # dispatches baseline+candidate together and hibernates. A dispatched climb
    # never has a baseline park.
    from outerloop.orchestrator import RunParked

    harness = FakeHarness(result=ok_session())
    m = ParkingMeasurer(park_on_call=1)  # the gate's first (baseline+candidate) call parks
    with pytest.raises(RunParked) as exc:
        run_climb(tmp_path, harness=harness, measurer=m, snapshot=_bare_snapshot())
    assert exc.value.phase == "candidate"
    assert exc.value.candidate_sha == "cand1"
    assert exc.value.session is not None  # the session ran before this park
    assert harness.calls  # and it did start


def test_session_error_runs_no_eval(tmp_path: Path) -> None:
    # nothing is measured before the session, so a session error measures
    # nothing at all (the gate, which measures baseline+candidate, never runs).
    bad = SessionResult(
        stop_reason="spawn-error",
        is_error=True,
        cost_usd=0.0,
        num_turns=0,
        session_id="",
        final_text="",
        transcript_path="",
    )
    result, _, evaluator = run_climb(tmp_path, [13.876, 999.0], session=bad)
    assert result.outcome == "session-error"
    assert evaluator.calls == []  # no measurement without a candidate
    assert result.baseline is None


def test_exhausted_session_is_a_budget_ending_not_an_error(tmp_path: Path) -> None:
    """Turns or walltime running out is 'caps hit mid-run' — the outcome
    names it, and the note carries the real cause, not a stop reason."""
    for stop, detail in (
        ("timeout", "session hit its 90-minute walltime and was killed"),
        ("tool_use", "error_max_turns: Reached maximum number of turns (120)"),
    ):
        dry = SessionResult(
            stop_reason=stop,
            is_error=True,
            cost_usd=1.0,
            num_turns=120,
            session_id="",
            final_text="",
            transcript_path="",
            error_detail=detail,
        )
        result, _, _evaluator = run_climb(tmp_path, [13.876, 999.0], session=dry)
        assert result.outcome == "session-budget"
        assert result.note == detail


def test_candidate_eval_failure_is_eval_error_with_session(tmp_path: Path) -> None:
    """The agent broke the eval — that's a failed run, not an improvement."""
    result, _, _ = run_climb(tmp_path, [13.876, EvalError("crashed")])
    assert result.outcome == "eval-error"
    assert result.session is not None


def test_snapshot_failure_is_eval_error_not_a_crash(tmp_path: Path) -> None:
    """A snapshot failure (the session ran, the tree could not be captured) is
    an eval-error result with the session — never an escaping exception."""
    harness = FakeHarness(result=ok_session())

    def snapshot() -> str:
        raise EvalError("git write-tree failed")

    result, _, _ = run_climb(tmp_path, [13.876], harness=harness, snapshot=snapshot)
    assert result.outcome == "eval-error"
    assert result.session is not None and "snapshot" in result.note


def test_unknown_benchmark_raises(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="not in contract"):
        run_climb(tmp_path, [1.0], config=RunConfig(target="org/pilot", benchmark="chess"))


def test_improved_direction_semantics() -> None:
    assert improved(0.25, 0.31, "max", 0.005)
    assert not improved(0.25, 0.2501, "max", 0.005)
    assert improved(13.876, 13.0, "min", 0.005)
    assert not improved(13.876, 14.0, "min", 0.005)
    assert not improved(0.25, 0.24, "max", 0.005)


def test_metric_parsing_is_strict_json() -> None:
    # The pilot's eval also prints the metric NAME as a value: this exact line
    # would have aborted the first climb.
    pilot = (
        '{"benchmark": "tsp", "metric": "mean_tour_length",'
        ' "value": 13.875696168157484, "direction": "min"}'
    )
    assert metric_from_output(pilot, "mean_tour_length") == 13.875696168157484
    assert metric_from_output(pilot, "solve_rate") is None
    assert metric_from_output('{"mean_tour_length": 13.1}', "mean_tour_length") == 13.1
    noisy = 'log line\n{"other": 1}\n{"solve_rate": 0.31, "n": 40}'
    assert metric_from_output(noisy, "solve_rate") == 0.31
    assert metric_from_output("nothing here", "solve_rate") is None
    assert metric_from_output('{"solve_rate": "high"}', "solve_rate") is None
    # NO regex fallback: a fuzzy match that reads a progress line or a
    # prefixed metric name is worse than a clean failure
    assert metric_from_output("solve_rate: 0.28", "solve_rate") is None
    assert metric_from_output('{"mean_solve_rate": 0.99}', "solve_rate") is None


def test_scope_violation_blocks_before_the_snapshot_and_eval(tmp_path: Path) -> None:
    """An out-of-scope edit could be to the ruler itself — the tree is never
    snapshotted OR measured, not merely rejected after the fact."""
    snapshotted: list[int] = []

    def snapshot() -> str:
        snapshotted.append(1)
        return "cand1"

    result, _, evaluator = run_climb(
        tmp_path,
        [13.876, 1.0],
        snapshot=snapshot,
        changed=["src/pilot/solvers/tsp.py", "src/pilot/eval.py"],
    )
    assert result.outcome == "scope-violation"
    assert "src/pilot/eval.py" in result.note
    assert snapshotted == []  # never snapshotted
    assert evaluator.calls == []  # scope checked before any measure; nothing ran


def test_forbidden_paths_are_scope_violations(tmp_path: Path) -> None:
    result, _, _ = run_climb(tmp_path, [13.876, 1.0], changed=[".github/workflows/ci.yml"])
    assert result.outcome == "scope-violation"


def test_improved_rejects_nonfinite_and_zero_baseline_uses_absolute() -> None:
    assert not improved(float("nan"), 1.0, "max", 0.005)
    assert not improved(1.0, float("inf"), "max", 0.005)
    assert not improved(0.0, 1e-12, "max", 0.005)  # absolute threshold at 0
    assert improved(0.0, 0.01, "max", 0.005)


def test_draw_run_seed_never_returns_the_sentinel() -> None:
    from outerloop.orchestrator import draw_run_seed

    for _ in range(64):
        seed = draw_run_seed()
        assert 1 <= seed <= 2**30  # 0 stays the "no seed recorded" sentinel


def test_extra_env_cannot_override_managed_isolation_vars(tmp_path: Path) -> None:
    """HOME/UV_* are the eval's isolation; a colliding injection is dropped
    (the contract validator rejects such seed_env names — this is depth)."""
    from outerloop.orchestrator import SubprocessEvaluator

    value = SubprocessEvaluator(timeout_s=30).evaluate(
        tmp_path,
        'if [ "$HOME" = "/tmp/hijack" ]; then printf \'{"m": 1}\'; '
        'else printf \'{"m": %s}\' "$M_SEED"; fi',
        "m",
        extra_env={"HOME": "/tmp/hijack", "M_SEED": "7"},
    )
    assert value == 7.0


def test_subprocess_evaluator_injects_extra_env(tmp_path: Path) -> None:
    """The seed reaches the eval subprocess (the base env is a scrubbed
    allowlist, so injection must be explicit and is tested for real)."""
    from outerloop.orchestrator import SubprocessEvaluator

    value = SubprocessEvaluator(timeout_s=30).evaluate(
        tmp_path,
        'printf \'{"m": %s}\\n\' "$PILOT_TSP_SEED"',
        "m",
        extra_env={"PILOT_TSP_SEED": "42"},
    )
    assert value == 42.0


def test_subprocess_evaluator_scrubs_home(tmp_path: Path) -> None:
    """The eval runs agent-written code; the orchestrator's real HOME (which
    shelters the bot PAT) must never be visible to it."""
    import os

    from outerloop.orchestrator import SubprocessEvaluator

    real_home = os.environ.get("HOME", "")
    value = SubprocessEvaluator(timeout_s=30).evaluate(
        tmp_path, f'[ "$HOME" = "{real_home}" ] && echo \'{{"m": 1}}\' || echo \'{{"m": 0}}\'', "m"
    )
    assert value == 0.0


def test_subprocess_evaluator_nonzero_exit_is_eval_error(tmp_path: Path) -> None:
    from outerloop.orchestrator import SubprocessEvaluator

    with pytest.raises(EvalError, match="eval failed"):
        SubprocessEvaluator(timeout_s=30).evaluate(tmp_path, "exit 3", "m")


def test_subprocess_evaluator_rejects_nonfinite(tmp_path: Path) -> None:
    from outerloop.orchestrator import SubprocessEvaluator

    with pytest.raises(EvalError, match="not finite"):
        SubprocessEvaluator(timeout_s=30).evaluate(tmp_path, """printf '{"m": Infinity}\n'""", "m")


@pytest.mark.parametrize("configured", [False, True])
def test_subprocess_evaluator_container_wrapping(tmp_path: Path, monkeypatch, configured) -> None:
    """With an image set, the eval command runs inside apptainer."""
    import stat as stat_mod

    from outerloop.orchestrator import SubprocessEvaluator

    fake = tmp_path / "apptainer"
    fake.write_text(
        f'#!/bin/sh\nprintf "%s " "$@" > {tmp_path}/eval_argv\nprintf \'{{"m": 2.5}}\n\'\n'
    )
    fake.chmod(fake.stat().st_mode | stat_mod.S_IEXEC)
    monkeypatch.setenv("OUTERLOOP_APPTAINER_BIN", str(fake) if configured else "/wrong/path")
    evaluator = SubprocessEvaluator(
        timeout_s=30,
        container_image="/img/pilot.sif",
        **({} if configured else {"container_runtime": ApptainerRuntime(str(fake))}),
    )
    ws = tmp_path / "ws"
    ws.mkdir()
    assert evaluator.evaluate(ws, "run-the-eval", "m") == 2.5
    argv = (tmp_path / "eval_argv").read_text()
    assert "exec --containall --cleanenv" in argv
    assert f"--bind {ws}:{ws}" in argv
    # a real-disk home: apptainer's tmpfs home is size-capped and uv blows it
    assert "--home " in argv and "ws-eval-home-" in argv
    assert "/img/pilot.sif sh -c run-the-eval" in argv
    # /tmp inside the jail is a per-evaluation directory under this eval's
    # own cache dir — created for the run, removed with it (never a shared,
    # surviving $TMPDIR/work)
    tokens = argv.split()
    workdir = Path(tokens[tokens.index("--workdir") + 1])
    assert workdir.name == "work" and "uv-cache-" in workdir.parent.name
    assert not workdir.exists()


@pytest.mark.skipif(sys.platform != "linux", reason="the enroot launcher is Linux-only")
def test_subprocess_evaluator_runs_through_the_enroot_launcher(tmp_path: Path) -> None:
    """Under enroot the eval command goes through the launcher: uv's settings
    and the seed cross, the eval's own home and workspace are the jail's, and
    the unpacked image leaves with the eval's work directory."""
    from fakes import fake_enroot
    from outerloop.container import EnrootRuntime
    from outerloop.orchestrator import SubprocessEvaluator

    image = tmp_path / "agent.sqsh"
    image.write_text("")
    evaluator = SubprocessEvaluator(
        timeout_s=60,
        container_image=str(image),
        container_runtime=EnrootRuntime(str(fake_enroot(tmp_path / "fake"))),
    )
    ws = tmp_path / "ws"
    ws.mkdir()
    home, cache = tmp_path / "eval-home", tmp_path / "cache"
    home.mkdir()
    cache.mkdir()
    out = evaluator._run(
        ws, 'pwd; echo "$HOME|$PILOT_SEED|$UV_LINK_MODE"', home, cache, {"PILOT_SEED": "7"}
    )
    assert out.splitlines() == [str(ws), f"{home}|7|copy"]
    assert sorted(p.name for p in (cache / "work").iterdir()) == ["tmp", "var_tmp"]
    assert evaluator.evaluate(ws, """printf '{"m": 2.5}\n'""", "m") == 2.5


def test_pr_body_refuses_non_improved_results(tmp_path: Path) -> None:
    result, _, _ = run_climb(tmp_path, [13.876, 14.5])
    with pytest.raises(ValueError, match="requires an improved result"):
        pr_body(result, CONFIG, redact_secrets=())


def test_pr_body_carries_table_and_redacts(tmp_path: Path) -> None:
    session = ok_session(text="did the thing; key sk-secret-1 leaked")
    result, _, _ = run_climb(tmp_path, [13.876, 13.1], session=session)
    body = pr_body(result, CONFIG, redact_secrets=("sk-secret-1",))
    assert "| baseline (tsp) | 13.876 |" in body
    assert "sk-secret-1" not in body
    assert "[redacted]" in body
    assert "measured by the orchestrator" in body
    assert "written before the orchestrator measured" in body


def test_pr_body_measurement_provenance() -> None:
    from outerloop.orchestrator import AttemptResult

    result = AttemptResult(
        outcome="improved", baseline=4096, candidate=3712, candidate_sha="abcdef0123456789"
    )
    body = pr_body(result, CONFIG, (), base_sha="123456789abcdef0")
    measured = body.split("## Measured", 1)[1]
    assert "Base `1234567` and candidate `abcdef0`" in measured
    assert "same eval command read from the base tree" in measured
    assert "| baseline (tsp) | 4096" in measured
    assert "| candidate | 3712" in measured


def test_pr_body_marks_inherited_prose_from_a_resumed_session(tmp_path: Path) -> None:
    """A candidate-wake publish reruns no session; the PR must say so."""
    session = ok_session(text="predecessor's report, carried forward")
    session = replace(session, stop_reason="resumed")
    result, _, _ = run_climb(tmp_path, [13.876, 13.1], session=session)
    body = pr_body(result, CONFIG, redact_secrets=())
    assert "came from the previous session in this line" in body
    assert "no agent session ran for this attempt" in body


def test_pr_body_does_not_mark_zero_turn_backends_as_carried_forward(tmp_path: Path) -> None:
    """Codex reports num_turns=0 on every completed session; only the
    resumed stop_reason means the prose was carried forward."""
    session = ok_session(text="fresh codex report")
    session = replace(session, num_turns=0, stop_reason="completed")
    result, _, _ = run_climb(tmp_path, [13.876, 13.1], session=session)
    body = pr_body(result, CONFIG, redact_secrets=())
    assert "came from the previous session" not in body
    assert "Session prose, written before the orchestrator measured" in body


def test_report_covers_failure_outcomes(tmp_path: Path) -> None:
    # 14.5 against 13.876 is a minimize-direction regression: a bare negative
    result, _, _ = run_climb(tmp_path, [13.876, 14.5])
    assert result.outcome == "no-improvement"
    assert "negative result" in result.note
    report = result.report(CONFIG)
    assert "no-improvement" in report
    assert "13.876" in report
    assert "Agent's report" in report


def test_eval_home_is_outside_the_clone(tmp_path: Path) -> None:
    """Eval cache/state must not masquerade as agent edits in the diff."""
    from outerloop.orchestrator import SubprocessEvaluator

    ws = tmp_path / "ws"
    ws.mkdir()
    SubprocessEvaluator(timeout_s=30).evaluate(
        ws, """touch "$HOME/marker" && printf '{"m": 1}\\n'""", "m"
    )
    assert not (ws / "marker").exists()  # never lands in the clone
    # and the per-eval home is cleaned up afterward (bounded disk)
    assert list(tmp_path.glob("ws-eval-home-*")) == []


def test_report_redacts_secrets(tmp_path: Path) -> None:
    session = ok_session(text="oops the key is sk-report-leak")
    result, _, _ = run_climb(tmp_path, [13.876, 14.5], session=session)
    report = result.report(CONFIG, redact_secrets=("sk-report-leak",))
    assert "sk-report-leak" not in report
    assert "[redacted]" in report


def test_progress_render_and_ledger_roundtrip(tmp_path: Path) -> None:
    from outerloop.progress import (
        LeaderEntry,
        load_leader,
        render_markdown,
        write_progress,
    )

    entries = {
        "tsp": LeaderEntry("tsp", "mean_tour_length", "min", 13.876, 13.1, "r1", "2026-08-06"),
        "sokoban": LeaderEntry("sokoban", "solve_rate", "max", 0.25, 0.31, "r2", "2026-08-06"),
    }
    write_progress(tmp_path, entries, "org/pilot")
    reloaded = load_leader(tmp_path)
    assert reloaded == entries
    table = render_markdown(reloaded, "org/pilot")
    assert "| sokoban | `solve_rate` ↑ | 0.25 | 0.31 | ▲ +24.0% |" in table
    assert "measured by the orchestrator" in table


def test_leader_survives_corruption(tmp_path: Path) -> None:
    from outerloop.progress import LEADER_FILE, load_leader

    path = tmp_path / LEADER_FILE
    path.parent.mkdir(parents=True)
    path.write_text("{broken")
    assert load_leader(tmp_path) == {}


def test_eval_cache_is_bound_alone_and_cleaned(tmp_path: Path, monkeypatch) -> None:
    """Only the per-eval cache dir is bound into the container — never the
    whole host tmp — and it dies with the eval."""
    import stat as stat_mod

    from outerloop.orchestrator import SubprocessEvaluator

    scratch = tmp_path / "scratch"
    scratch.mkdir()
    monkeypatch.setenv("TMPDIR", str(scratch))
    fake = tmp_path / "apptainer"
    fake.write_text(
        "#!/bin/sh\n"
        f'printf "%s " "$@" > {tmp_path}/eval_argv\n'
        f"env > {tmp_path}/eval_env\n"
        "printf '{\"m\": 3.5}\\n'\n"
    )
    fake.chmod(fake.stat().st_mode | stat_mod.S_IEXEC)
    ws = tmp_path / "ws"
    ws.mkdir()
    evaluator = SubprocessEvaluator(
        timeout_s=30,
        container_image="/img/pilot.sif",
        container_runtime=ApptainerRuntime(str(fake)),
    )
    assert evaluator.evaluate(ws, "run", "m") == 3.5
    argv = (tmp_path / "eval_argv").read_text()
    assert f"--bind {scratch}/uv-cache-" in argv  # the cache dir, specifically
    assert f"--bind {scratch}:{scratch}" not in argv  # never the whole tmp
    seen_env = (tmp_path / "eval_env").read_text()
    assert "APPTAINERENV_UV_CACHE_DIR=" in seen_env
    # the private env crosses --cleanenv too, or the container's uv would
    # silently fall back to the workspace venv — the raced, session-built
    # state this design removes
    assert "APPTAINERENV_UV_PROJECT_ENVIRONMENT=" in seen_env
    assert list(scratch.glob("uv-cache-*")) == []  # cleaned up after


def test_subprocess_evaluator_env_is_private_per_eval(tmp_path: Path) -> None:
    """The eval never consumes a workspace venv (no shared mutable state
    with the session, no NFS close-to-open race, no session-authored
    entrypoints in the orchestrator's path): UV_PROJECT_ENVIRONMENT points
    at node-local scratch beside the uv cache, unique per eval."""
    from outerloop.orchestrator import SubprocessEvaluator

    command = (
        """printf '{"m": %s}\\n' """
        '''"$(echo "$UV_PROJECT_ENVIRONMENT" | grep -c "cache")"'''
    )
    evaluator = SubprocessEvaluator(timeout_s=30)
    assert evaluator.evaluate(tmp_path, command, "m") == 1.0
    # and the venv path is unique per eval: capture it twice
    capture = 'printf \'{"m": 1}\\n\'; echo "$UV_PROJECT_ENVIRONMENT" >> ' + str(
        tmp_path / "seen.txt"
    )
    evaluator.evaluate(tmp_path, capture, "m")
    evaluator.evaluate(tmp_path, capture, "m")
    seen = (tmp_path / "seen.txt").read_text().split()
    assert len(seen) == 2 and seen[0] != seen[1]


# ---- suite no-regression gate --------------------------------------------

SHARED_CONTRACT = """
benchmarks:
  - name: tsp
    command: uv run python -m pilot.eval --benchmark tsp --json
    metric: mean_tour_length
    direction: min
  - name: sokoban
    command: uv run python -m pilot.eval --benchmark sokoban --json
    metric: solve_rate
    direction: max
budgets: {gpu_hours_per_run: 1, runs_per_week: 10}
scope: {allowed: [src/pilot/], shared: [src/pilot/model/]}
roadmap: docs/roadmap.md
"""


def run_shared_climb(tmp_path, values, changed, contract=SHARED_CONTRACT, **kw):
    harness = FakeHarness(result=ok_session())
    evaluator = FakeEvaluator(values=list(values))
    baseline_ws = tmp_path / "pristine"
    baseline_ws.mkdir(exist_ok=True)
    measurer, snapshot = _wire(evaluator, tmp_path, base_ws=baseline_ws)
    result = attempt_once(
        CONFIG,
        contract,
        tmp_path,
        harness,
        measurer,
        "base",
        snapshot,
        inbox_dir=run_dir(tmp_path),
        ruler="mean tour length over the frozen pool",
        changed_paths=lambda: changed,
        created="2026-08-06T00:00:00Z",
        **kw,
    )
    return result, evaluator


def test_shared_diff_measures_every_sibling_and_passes(tmp_path: Path) -> None:
    result, evaluator = run_shared_climb(
        tmp_path, [13.876, 13.10, 0.8, 0.8], changed=["src/pilot/model/encoder.py"]
    )
    assert result.outcome == "improved"
    # 2 climbed evals + a paired pass per sibling, each pair measuring its own
    # benchmark's contract command and metric
    assert evaluator.calls == [
        ("uv run python -m pilot.eval --benchmark tsp --json", "mean_tour_length"),
        ("uv run python -m pilot.eval --benchmark tsp --json", "mean_tour_length"),
        ("uv run python -m pilot.eval --benchmark sokoban --json", "solve_rate"),
        ("uv run python -m pilot.eval --benchmark sokoban --json", "solve_rate"),
    ]
    # both sides of every pair: pristine baseline tree vs the session tree
    pristine = evaluator.seen_ws[0]
    assert pristine.name == "pristine"
    assert evaluator.seen_ws[0] == evaluator.seen_ws[2] == pristine
    assert evaluator.seen_ws[1] == evaluator.seen_ws[3] == pristine.parent
    (row,) = result.suite
    assert row.name == "sokoban" and not row.regressed
    assert row.baseline == 0.8 and row.candidate == 0.8


def test_shared_diff_regressing_a_sibling_loses_credit(tmp_path: Path) -> None:
    result, _ = run_shared_climb(
        tmp_path, [13.876, 13.10, 0.8, 0.5], changed=["src/pilot/model/encoder.py"]
    )
    assert result.outcome == "suite-regression"
    assert "sokoban" in result.note and "0.8" in result.note
    assert result.branch == ""  # no PR is opened from this outcome
    (row,) = result.suite
    assert row.regressed


def test_env_specific_diff_skips_the_suite_pass(tmp_path: Path) -> None:
    result, evaluator = run_shared_climb(
        tmp_path, [13.876, 13.10], changed=["src/pilot/solvers/tsp.py"]
    )
    assert result.outcome == "improved"
    assert len(evaluator.calls) == 2  # cheap path: only the climbed benchmark
    assert result.suite == ()


def test_sibling_floor_gives_a_stochastic_eval_its_tolerance(tmp_path: Path) -> None:
    floored = SHARED_CONTRACT.replace(
        "    direction: max\n", "    direction: max\n    min_delta: 0.05\n", 1
    )
    result, _ = run_shared_climb(
        tmp_path,
        [13.876, 13.10, 0.8, 0.77],
        changed=["src/pilot/model/encoder.py"],
        contract=floored,
    )
    assert result.outcome == "improved"  # a 0.03 drop sits inside sokoban's 0.05 floor
    (row,) = result.suite
    assert not row.regressed


def test_sibling_eval_failure_is_an_eval_error_naming_it(tmp_path: Path) -> None:
    result, _ = run_shared_climb(
        tmp_path,
        [13.876, 13.10, EvalError("harness crashed")],
        changed=["src/pilot/model/encoder.py"],
    )
    assert result.outcome == "eval-error"
    assert "sokoban" in result.note  # the failing sibling measure is named


def test_seeded_sibling_pair_is_pinned_to_one_suite_seed(tmp_path: Path) -> None:
    seeded = SHARED_CONTRACT.replace(
        "    direction: max\n", "    direction: max\n    seed_env: PILOT_SOKOBAN_SEED\n", 1
    )
    result, evaluator = run_shared_climb(
        tmp_path,
        [13.876, 13.10, 0.8, 0.8],
        changed=["src/pilot/model/encoder.py"],
        contract=seeded,
    )
    assert result.outcome == "improved"
    sib_envs = evaluator.seen_env[2:]
    assert sib_envs[0] == sib_envs[1]  # paired: same seed both sides
    assert sib_envs[0] and "PILOT_SOKOBAN_SEED" in sib_envs[0]
    assert result.suite_seed > 0


def test_seeded_benchmark_shares_its_run_seed_with_the_suite(tmp_path: Path) -> None:
    # the in-job gate REUSED the climbed benchmark's run_seed for the siblings;
    # the resumable path keeps that (fixed once, persisted), rather than drawing
    # an independent suite seed.
    seeded = SHARED_CONTRACT.replace(
        "    direction: min\n", "    direction: min\n    seed_env: PILOT_TSP_SEED\n", 1
    ).replace("    direction: max\n", "    direction: max\n    seed_env: PILOT_SOKOBAN_SEED\n", 1)
    result, _ = run_shared_climb(
        tmp_path,
        [13.876, 13.10, 0.8, 0.8],
        changed=["src/pilot/model/encoder.py"],
        contract=seeded,
    )
    assert result.outcome == "improved"
    assert result.run_seed > 0 and result.suite_seed == result.run_seed


def test_suite_regressed_is_direction_aware_and_fails_closed() -> None:
    from outerloop.orchestrator import suite_regressed

    assert suite_regressed(0.8, 0.5, "max")  # max: drop is a regression
    assert not suite_regressed(0.8, 0.9, "max")
    assert suite_regressed(10.0, 12.0, "min")  # min: rise is a regression
    assert not suite_regressed(10.0, 9.0, "min")
    assert not suite_regressed(0.8, 0.77, "max", min_delta=0.05)  # inside the floor
    assert suite_regressed(0.8, 0.70, "max", min_delta=0.05)  # beyond it
    assert suite_regressed(float("nan"), 0.8, "max")  # unmeasurable fails closed


def test_pr_body_carries_the_suite_table(tmp_path: Path) -> None:
    result, _ = run_shared_climb(
        tmp_path, [13.876, 13.10, 0.8, 0.8], changed=["src/pilot/model/encoder.py"]
    )
    body = pr_body(result, CONFIG, redact_secrets=())
    assert "| sokoban | 0.8 | 0.8 |" in body
    assert "all passed their sibling regression policies" in body
    assert "legacy-floor" in body


def test_task_names_the_suite_gate_only_when_it_exists(tmp_path: Path) -> None:
    from outerloop.contract import load_contract
    from outerloop.orchestrator import make_task

    gated = make_task(load_contract(SHARED_CONTRACT, "org/pilot"), "tsp", 13.876)
    assert "suite-gated" in gated.done_criteria
    ungated = make_task(load_contract(CONTRACT, "org/pilot"), "tsp", 13.876)
    assert "suite-gated" not in ungated.done_criteria


def test_attempt_once_refuses_a_read_only_spec(tmp_path: Path) -> None:
    # the author is an editing role; a non-executing spec here is a deployment bug
    from outerloop.rolespec import Execution, RoleSpec, SessionBudget

    read_only = RoleSpec(
        name="reviewer",
        instructions="x",
        key="reviewer",
        tools=("Read",),
        execution=Execution(environment="gh-runner", can_execute=False),
        budget=SessionBudget(max_turns=1, walltime_s=1),
    )

    with pytest.raises(ValueError, match="must allow execution"):
        run_climb(tmp_path, [13.876], spec=read_only)


def test_shared_match_is_case_folded_like_the_other_path_checks(tmp_path: Path) -> None:
    # a Model/ spelling must not dodge the gate (forbidden/steward checks fold too)
    result, _ = run_shared_climb(
        tmp_path, [13.876, 13.10, 0.8, 0.8], changed=["src/pilot/Model/encoder.py"]
    )
    assert result.outcome == "improved"
    assert result.suite and not result.suite[0].regressed  # the suite pass ran


# ---- the pre-PR panel loop -------------------------------------------------


class _SeqHarness:
    """Queued session results; records resume ids like the real backends.
    A leg number in `submit_on` ends that leg with a staged `submit` syscall
    (the author sealing its candidate for the gate + panel, buildout Phase B)."""

    def __init__(
        self, texts: list[str], supports_resume: bool = True, submit_on: tuple[int, ...] = ()
    ) -> None:
        self._texts = list(texts)
        self.resumes: list[str | None] = []
        self.prompts: list[str] = []
        self.supports_resume = supports_resume
        self.submit_on = set(submit_on)

    def run(self, brief_text, workspace, resume_session_id=None) -> SessionResult:
        self.resumes.append(resume_session_id)
        self.prompts.append(brief_text)
        if len(self.resumes) in self.submit_on:
            import json as _json

            d = workspace / ".outerloop"
            d.mkdir(exist_ok=True)
            (d / "syscall.json").write_text(
                _json.dumps(
                    {
                        "type": "sleep",
                        "launches": [],
                        "submit": True,
                        "report": "H: the change helps",
                    }
                )
            )
        return SessionResult(
            stop_reason="end_turn",
            is_error=False,
            cost_usd=0.1,
            num_turns=2,
            session_id=f"s{len(self.resumes)}",
            final_text=self._texts.pop(0),
            transcript_path="",
        )


class _QueuedPanel:
    """Scripted PanelVerdicts; records the (baseline, candidate, report) args."""

    def __init__(self, verdicts: list) -> None:
        self._verdicts = list(verdicts)
        self.calls: list[tuple[float, float, str]] = []

    def __call__(self, baseline, candidate, report):
        self.calls.append((baseline, candidate, report))
        return self._verdicts.pop(0)


def _verdict(blocking: bool, round_no: int):
    from outerloop.panel import PanelVerdict
    from outerloop.review import Finding

    findings = (
        (
            Finding(
                file="src/pilot/solvers/tsp.py",
                line=1,
                confidence="high",
                summary="gamed",
                detail="d",
                blocking=True,
            ),
        )
        if blocking
        else ()
    )
    return PanelVerdict(
        blocking=findings,
        transcript=f"**Verification round {round_no}**\n- judge: {int(blocking)} blocking",
    )


def _run_panel_climb(tmp_path, values, verdicts, texts=None, supports_resume=True, submit_on=()):
    panel = _QueuedPanel(verdicts)
    result, harness, evaluator = run_climb(
        tmp_path,
        values,
        harness=_SeqHarness(
            texts or ["report r1", "report r2"],
            supports_resume=supports_resume,
            submit_on=submit_on,
        ),
        panel_runner=panel,
        # a stub launcher arms the syscall surface (submit rides it); no
        # launch is ever staged by these tests so it must never be called
        launcher=(lambda sha, req: (_ for _ in ()).throw(AssertionError("launcher called")))
        if submit_on
        else None,
    )
    return result, harness, evaluator, panel


def test_clean_panel_read_passes_through(tmp_path: Path) -> None:
    result, harness, _evaluator, panel = _run_panel_climb(
        tmp_path, [13.9, 13.1], [_verdict(False, 1)]
    )
    assert result.outcome == "improved"
    assert result.panel_rounds == 1 and not result.panel_blocking_open
    assert "Verification round 1" in result.panel_transcript
    assert panel.calls[0][0] == 13.9 and panel.calls[0][1] == 13.1
    assert panel.calls[0][2] == "report r1"  # the panel read the CLAIM
    assert len(harness.resumes) == 1  # no wake


def test_blocking_submit_preserves_credited_tree_for_draft(tmp_path: Path) -> None:
    from outerloop.inbox import pending

    result, _harness, evaluator, _panel = _run_panel_climb(
        tmp_path, [13.9, 13.1], [_verdict(True, 1)], submit_on=(1,)
    )
    assert result.outcome == "improved" and result.panel_blocking_open
    assert result.panel_rounds == 1 and len(evaluator.calls) == 2
    messages = pending(run_dir(tmp_path), 0)
    assert {m.kind for m in messages} == {"panel-verdict", "gate-verdict"}


def test_a_backend_that_cannot_resume_drafts_a_blocking_finding(tmp_path: Path) -> None:
    """a no-resume backend declares supports_resume=False: a blocking finding
    on a SUBMITTED claim must DRAFT the verified improvement, never attempt a
    resume the backend can't do that would lose it as a session-error."""
    result, harness, evaluator, _panel = _run_panel_climb(
        tmp_path, [13.9, 13.1], [_verdict(True, 1)], supports_resume=False, submit_on=(1,)
    )
    assert result.outcome == "improved"  # improvement preserved, not session-error
    assert result.panel_blocking_open and result.panel_rounds == 1
    assert harness.resumes == [None]  # NO resume attempted
    assert len(evaluator.calls) == 2  # baseline + candidate only (no revise re-measure)


def test_blocking_on_a_plain_finish_stays_open_for_a_draft_pr(tmp_path: Path) -> None:
    # a finish WITHOUT a submit gets no author loop: blocking findings stay
    # open and the caller drafts the PR for a human (the orchestrator-driven
    # revision policy is retired — the author drives depth via submit)
    result, harness, _evaluator, _panel = _run_panel_climb(
        tmp_path, [13.9, 13.1], [_verdict(True, 1)]
    )
    assert result.outcome == "improved"  # still credited; the PR will be a DRAFT
    assert result.panel_blocking_open and result.panel_rounds == 1
    assert harness.resumes == [None]  # NO resume without a submit


def test_panel_pr_body_carries_banner_and_transcript(tmp_path: Path) -> None:
    result, _h, _e, _p = _run_panel_climb(tmp_path, [13.9, 13.1], [_verdict(True, 1)])
    body = pr_body(result, CONFIG, redact_secrets=())
    assert body.startswith(
        "> **Draft — the verification panel found blocking issues.** "
        "They are listed under Pre-PR verification below; "
        "the author has been asked to address them."
    )
    assert "## Pre-PR verification" in body
    assert "Verification round 1" in body


def test_degraded_final_read_marks_the_result_and_skips_the_wake(tmp_path: Path) -> None:
    from outerloop.panel import PanelVerdict

    degraded = PanelVerdict(
        blocking=(),
        transcript="**Verification round 1**\n- judge: no verdict",
        degraded=True,
    )
    result, harness, _e, _p = _run_panel_climb(tmp_path, [13.9, 13.1], [degraded])
    assert result.outcome == "improved"
    assert result.panel_degraded and not result.panel_blocking_open
    assert len(harness.resumes) == 1  # nothing woke: an outage is not the author's to fix
    body = pr_body(result, CONFIG, redact_secrets=())
    assert body.startswith("> **Draft") and "degraded" in body


def test_wake_without_a_session_id_fails_closed_to_draft(tmp_path: Path) -> None:
    class _NoIdHarness(_SeqHarness):
        def run(self, brief_text, workspace, resume_session_id=None):
            session = super().run(brief_text, workspace, resume_session_id)
            return SessionResult(**{**session.__dict__, "session_id": ""})

    harness = _NoIdHarness(["report r1"])
    result, _, _ = run_climb(
        tmp_path, [13.9, 13.1], harness=harness, panel_runner=_QueuedPanel([_verdict(True, 1)])
    )
    assert result.outcome == "improved"
    assert result.panel_blocking_open  # draft path, not a blind fresh session
    assert len(harness.resumes) == 1  # no wake attempted


FLOOR_CONTRACT = CONTRACT.replace(
    "    direction: min\n",
    "    direction: min\n    min_delta: 0.5\n",
    1,
)

DECIMAL_FLOOR_CONTRACT = CONTRACT.replace(
    "    direction: min\n",
    "    direction: min\n    min_delta: 0.1\n",
    1,
)

INF_FLOOR_CONTRACT = CONTRACT.replace(
    "    direction: min\n",
    "    direction: min\n    min_delta: .inf\n",
    1,
)


def test_gate_applies_the_contracts_declared_floor(tmp_path: Path) -> None:
    """The yolo#16 class: a delta that clears the relative default but sits
    inside the contract's declared min_delta must end no-improvement — the
    gate speaks the contract's significance language, not only the global
    relative default. (Same-seed pairing removes pool noise, not training
    stochasticity — which is what a declared floor is calibrated to.)"""
    # 13.876 -> 13.5: 2.7% relative (clears the 0.5% default) but delta
    # 0.376 < the declared 0.5 floor
    result, _, _ = run_climb(tmp_path, [13.876, 13.5], contract=FLOOR_CONTRACT)
    assert result.outcome == "no-improvement"
    assert "significance" in result.note and "floor" in result.note

    # 13.876 -> 13.0 clears the declared floor and publishes
    result, _, _ = run_climb(tmp_path, [13.876, 13.0], contract=FLOOR_CONTRACT)
    assert result.outcome == "improved"


@pytest.mark.parametrize(
    ("contract", "at_the_floor", "below_the_floor"),
    [
        # boundary matches clears_min_delta: the floor is INCLUSIVE — the
        # contract's floor is the smallest movement it calls real, so a delta
        # equal to it publishes; anything below it is the noise the floor models
        (FLOOR_CONTRACT, [13.876, 13.376], [13.876, 13.4]),
        # 0.3 - 0.2 is 0.09999999999999998 in binary; the contract said 0.1 and
        # the candidate moved 0.1, so the gate must credit it
        (DECIMAL_FLOOR_CONTRACT, [0.3, 0.2], [0.3, 0.2001]),
        # an infinite floor has no at-the-floor case: it rejects even a huge
        # movement instead of crashing on it
        (INF_FLOOR_CONTRACT, None, [13.876, 1.0]),
    ],
)
def test_gate_credits_an_exact_floor_delta_and_rejects_below_it(
    tmp_path: Path,
    contract: str,
    at_the_floor: list[float] | None,
    below_the_floor: list[float],
) -> None:
    if at_the_floor is not None:
        result, _, _ = run_climb(tmp_path, at_the_floor, contract=contract)
        assert result.outcome == "improved"
    result, _, _ = run_climb(tmp_path, below_the_floor, contract=contract)
    assert result.outcome == "no-improvement"
    assert "inside the contract's significance floor" in (result.note or "")


def test_branch_prefix_derives_from_the_agent_id() -> None:
    assert RunConfig(target="o/r", benchmark="b", agent_id="agent-02").branch_prefix == (
        "feat/auto/agent-02"
    )
    # a legacy record with no agent id — or a malformed one an old CLI let
    # into a record — keeps the old spelling, never an invalid ref
    for legacy in ("", "bad..id", "bad id", "a/b"):
        assert RunConfig(target="o/r", benchmark="b", agent_id=legacy).branch_prefix == (
            "feat/auto/agent-01"
        )


def test_a_submits_report_is_what_the_panel_reads_and_the_pr_shows(tmp_path: Path) -> None:
    """The author's report at submit is the claim: the panel reads it in place
    of the session's last message, and the result carries it for the PR."""
    from outerloop.panel import PanelVerdict

    _write_syscall(tmp_path, {"launches": [], "submit": True, "report": "H: warmdown 6400 helps"})
    seen: list = []

    def panel(baseline, candidate, text):
        seen.append(text)
        return PanelVerdict(blocking=(), transcript="panel: ok")

    result, _harness, _ = run_climb(
        tmp_path,
        [13.876, 13.10],
        contract=DEEP_CONTRACT,
        launcher=_fake_launcher([]),
        panel_runner=panel,
    )
    assert result.outcome == "improved"
    assert seen == ["H: warmdown 6400 helps"]
    assert result.submit_report == "H: warmdown 6400 helps"


def test_pr_body_leads_with_the_report_and_lists_the_experiments() -> None:
    from outerloop.orchestrator import AttemptResult

    result = AttemptResult(
        outcome="improved",
        baseline=13.876,
        candidate=13.1,
        session=ok_session(),
        submit_report="## Hypothesis\n\nA longer warmdown helps.",
    )
    rows = [
        {
            "sleep": 1,
            "launch": "wd",
            "commit": "abcdef0123456789",
            "why": "try 6400",
            "array": 1,
            "concurrency": 0,
            "job": "wd",
            "back": True,
            "exit_code": 0,
            "state": "",
            "elapsed": 4500,
            "result": '{"val": 3.28} | tail',
        },
        {
            "sleep": 2,
            "launch": "lr",
            "why": "lr sweep",
            "array": 4,
            "concurrency": 2,
            "job": "lr.3",
            "back": True,
            "exit_code": None,
            "state": "TIMEOUT",
            "elapsed": None,
            "result": "",
        },
        {
            "sleep": 3,
            "launch": "late",
            "why": "",
            "array": 1,
            "concurrency": 0,
            "job": "late",
            "back": False,
            "exit_code": None,
            "state": "",
            "elapsed": None,
            "result": "",
        },
    ]
    body = pr_body(result, CONFIG, redact_secrets=(), experiments=rows)
    report_at = body.index("## Research report")
    experiments_at = body.index("## Experiments")
    measured_at = body.index("## Measured")
    assert report_at < experiments_at < measured_at
    assert "Written by the author at submit" in body and "A longer warmdown helps." in body
    assert '| 1 | wd | abcdef0 | try 6400 | wd | exit 0, 1h15m | {"val": 3.28} \\| tail |' in body
    # a pipe at the cut is escaped after the cut, so no bare backslash escapes the separator
    cut = pr_body(
        result,
        CONFIG,
        redact_secrets=(),
        experiments=[{**rows[0], "result": "x" * 159 + "|" + "y" * 20}],
    )
    assert "x" * 159 + "\\| |" in cut and "x\\ |" not in cut
    assert "| 2 | lr (x4, 2 at a time) | unknown | lr sweep | lr.3 | TIMEOUT |  |" in body
    assert "| 3 | late | unknown |  | late | not back |  |" in body
    # no report: the session's last words, with the old banner; no table when nothing ran
    plain = pr_body(
        AttemptResult(outcome="improved", baseline=1.0, candidate=0.9, session=ok_session()),
        CONFIG,
        redact_secrets=(),
    )
    assert "Session prose" in plain and "## Experiments" not in plain


def test_unmatched_numbers_skips_only_seeds_and_references() -> None:
    from outerloop.number_check import unmatched_numbers

    # only the seed and the #12 reference are skipped; small numbers and years are checked
    report = (
        "Baseline 0.512 (see #12) in 2024, candidate 0.501 from seed 8271 at step 4. "
        "The sweep cell gave 3.28; the candidate curve peaked at 13.4."
    )
    assert unmatched_numbers(report, "mean_tour_length", [(0.5123, 0.5014)], ['{"val": 3.28}']) == [
        "2024",
        "4",
        "13.4",
    ]
    # an integer metric on a line naming seeds is still checked
    steps = "Candidate steps_to_target with seeds 3, 4 and 5 was 1840; baseline 2176."
    assert unmatched_numbers(steps, "steps_to_target", [(2176, 1856)], []) == ["1840"]
    # a reported gain is the gap between measurements, with either sign; a
    # percentage is the relative gap
    gain = "Baseline 2176, candidate 1856: a gain of 320 (delta -320), 14.7 % fewer, not 30%."
    assert unmatched_numbers(gain, "steps_to_target", [(2176, 1856)], []) == ["30"]
    # scientific notation and a zero gap
    sci = "Candidate loss 1.2e-3 vs baseline 1.20e-3; gap 0.0."
    assert unmatched_numbers(sci, "loss", [(0.0012, 0.0012)], []) == []


def test_unmatched_numbers_skips_an_oxford_comma_seed_list() -> None:
    from outerloop.number_check import unmatched_numbers

    listed = "Candidate mean over seeds 3, 4, and 5 was 1840."
    assert unmatched_numbers(listed, "steps_to_target", [], []) == ["1840"]
    # a decimal after the seeds is a reported value, so it is still checked
    decimal = "Candidate used seed 3, and 0.501 was the result."
    assert unmatched_numbers(decimal, "loss", [], []) == ["0.501"]


def test_unmatched_numbers_pairs_gaps_within_one_measure_event() -> None:
    from outerloop.number_check import measured_values, unmatched_numbers

    events = [
        {"type": "measure", "data": {"baseline": 100, "candidate": 90}},
        {"type": "measure", "data": {"baseline": 25, "candidate": 20}},
        # a failed eval leaves one side unmeasured
        {"type": "measure", "data": {"baseline": 60, "candidate": None}},
    ]
    measured = measured_values(events)
    # each event's own values, gap and relative gap match
    own = "Baseline 100, candidate 90: a gain of 10 (10%). Baseline 25, candidate 20: 5 (20%)."
    assert unmatched_numbers(own, "score", measured, []) == []
    assert unmatched_numbers("Baseline 60.", "score", measured, []) == []
    # 80 = 100 - 20, 40 = 100 - 60 and 75% = (100 - 25) / 100 each mix two events
    mixed = "The candidate gained 80, then 40, or 75%."
    assert unmatched_numbers(mixed, "score", measured, []) == ["80", "40", "75"]


def test_pr_body_number_check_is_report_only() -> None:
    from outerloop.orchestrator import AttemptResult

    result = AttemptResult(
        outcome="improved",
        baseline=0.512,
        candidate=0.501,
        submit_report="Baseline 0.512, candidate 0.501; the curve peaked at 13.4.",
    )
    config = RunConfig(target="org/pilot", benchmark="tsp")
    body = pr_body(
        result, config, (), metric="mean_tour_length", measured_values=[(0.5123, 0.5014)]
    )
    assert "## Number check" in body
    assert (
        "match no measurement recorded for this run: 13.4. "
        "Report-only; nothing was blocked." in body
    )
    matched = pr_body(
        result,
        config,
        (),
        metric="mean_tour_length",
        measured_values=[(0.5123, 0.5014), (13.4,)],
    )
    assert "## Number check" not in matched
    # the check reads the redacted text the body shows: a secret's digits never surface
    leaky = AttemptResult(
        outcome="improved",
        baseline=0.512,
        candidate=0.501,
        submit_report="Baseline 0.512 with run-77814, candidate 0.501.",
    )
    redacted = pr_body(
        leaky, config, ("run-77814",), metric="mean_tour_length", measured_values=[(0.5123, 0.5014)]
    )
    assert "77814" not in redacted


def test_submit_without_report_is_accepted(tmp_path: Path) -> None:
    _write_syscall(tmp_path, {"launches": [], "submit": True})
    result, harness, _ = run_climb(
        tmp_path, [13.876, 13.10], contract=DEEP_CONTRACT, launcher=_fake_launcher([])
    )
    # one author session: a retry would charge an extra author leg
    assert result.outcome == "improved" and len(harness.calls) == 1
    assert "no report was given" in pr_body(result, CONFIG, ())


def test_a_report_less_resubmit_of_a_judged_tree_is_refused_too(tmp_path: Path) -> None:
    """The failed-gate fast path (same tree the gate already judged) never
    carries a submit past the report check."""
    from outerloop.orchestrator import AttemptResult

    _write_syscall(tmp_path, {"launches": [], "submit": True})
    judged = (
        "base",
        "cand1",
        AttemptResult(outcome="no-improvement", baseline=13.876, candidate=13.9),
    )
    result, harness, _ = run_climb(
        tmp_path,
        [13.876, 13.10],
        contract=DEEP_CONTRACT,
        launcher=_fake_launcher([]),
        judged=judged,
    )
    refusal_text, _ws, resumed = harness.calls[1]
    assert "gate-verdict" in refusal_text and "REFUSED" not in refusal_text
    assert resumed == "s1"
    # the run went on: with no new request the judged negative stands, never a dead run
    assert result.outcome == "no-improvement"


@pytest.mark.parametrize("judged_note", ["", "candidate is inside the significance floor"])
def test_explicit_end_uses_report_and_last_verdict(tmp_path, judged_note):
    from outerloop.orchestrator import AttemptResult
    from outerloop.syscall_cli import main

    class Author:
        def run(self, brief_text, workspace, resume_session_id=None):
            (workspace / "report.md").write_text("A useful negative finding.")
            assert main(["stop", "--report", "report.md"], root=workspace) == 0
            return ok_session("Final text is not the report.")

    judged = (
        ("base", "sealed", AttemptResult(outcome="no-improvement", note=judged_note))
        if judged_note
        else None
    )
    result, _, evaluator = run_climb(
        tmp_path,
        [],
        harness=Author(),
        launcher=_fake_launcher([]),
        judged=judged,
    )
    assert result.outcome == "no-improvement"
    assert result.note == (judged_note or "ended without a submit")
    assert result.session.final_text == "A useful negative finding."
    assert not evaluator.calls


@pytest.mark.parametrize("added", [False, True])
def test_review_topup_meter_file_brief_and_wake(tmp_path, added):
    import json

    from outerloop.contract import load_contract
    from outerloop.syscall import Launch, SyscallRequest, budget_error
    from outerloop.syscall_cli import main

    contract_text = CONTRACT.replace(
        "    direction: min", "    direction: min\n    gpus: 1\n    eval_minutes: 30"
    )
    contract = load_contract(contract_text, "org/pilot")
    bench = contract.benchmarks[0]
    ceilings = contract.budgets.ceilings(bench, added)
    request = SyscallRequest(launches=(Launch("probe", "true", 30),))
    assert (
        bool(
            budget_error(
                request,
                launches_used=bench.depth_k,
                launch_budget=ceilings[0],
                sleeps_used=bench.sleep_k,
                sleep_budget=ceilings[1],
                gpu_hours_used=1,
                gpu_hour_budget=ceilings[2],
                gpus=1,
            )
        )
        is not added
    )
    # Each ceiling independently enforces the added allowance.
    for changes, expected in (
        ({"launches_used": ceilings[0]}, "launch budget"),
        ({"sleeps_used": ceilings[1]}, "sleep budget"),
        ({"gpu_hours_used": ceilings[2]}, "GPU-hour budget"),
    ):
        assert expected in budget_error(
            request,
            launch_budget=ceilings[0],
            sleep_budget=ceilings[1],
            gpu_hour_budget=ceilings[2],
            gpus=1,
            launches_used=int(changes.get("launches_used", 0)),
            sleeps_used=int(changes.get("sleeps_used", 0)),
            gpu_hours_used=float(changes.get("gpu_hours_used", 0)),
        )

    class Author:
        def run(self, brief_text, workspace, resume_session_id=None):
            note = contract.budgets.review_topup.note(added)
            assert note in brief_text
            budget = json.loads((workspace / ".outerloop" / "budget.json").read_text())
            assert budget == dict(
                launches_remaining=ceilings[0],
                sleeps_remaining=ceilings[1],
                gpu_hours_remaining=ceilings[2],
                review_topup=note,
            )
            if resume_session_id:
                assert f"{ceilings[0]} launches and {ceilings[1]} sleeps" in brief_text
                assert f"{ceilings[2]:.1f} GPU-hours" in brief_text
            else:
                assert f"{ceilings[0]} experiment launches, {ceilings[1]} sleeps" in brief_text
                assert f"{ceilings[2]:g} GPU-hours this run" in brief_text
            assert main(["stop"], root=workspace) == 0
            return ok_session()

    for resume in ("", "s1"):
        result, _, _ = run_climb(
            tmp_path,
            [],
            harness=Author(),
            contract=contract_text,
            launcher=_fake_launcher([]),
            review_topup=added,
            resume_session_id=resume,
        )
        assert result.outcome == "no-improvement"


@pytest.mark.parametrize("kind", ["comment", "check-result"])
def test_author_inbox_redacts_rendered_content(kind):
    from outerloop.inbox import Message
    from outerloop.orchestrator import _render_author_inbox

    secret = "planted-kernel-secret"
    message = Message(
        1,
        kind,
        "ci" if kind == "check-result" else "human",
        "org/repo#9",
        0,
        "key",
        {"text": secret, "body": secret, "log_tail": secret, "url": "https://example.com"},
    )
    prompt = _render_author_inbox([message], budgets="budget", redact_secrets=(secret,))
    assert secret not in prompt
    assert "[redacted]" in prompt


def test_same_tree_new_base_runs_gate(tmp_path):
    from outerloop.orchestrator import AttemptResult

    result, _, evaluator = run_climb(
        tmp_path,
        [13.0, 12.0],
        judged=("old-base", "old-seal", AttemptResult(outcome="no-improvement")),
        tree_of=lambda sha: "same-tree",
    )
    assert result.outcome == "improved"
    assert len(evaluator.calls) == 2


def test_same_tree_same_base_reuses_gate(tmp_path):
    from outerloop.orchestrator import AttemptResult

    result, _, evaluator = run_climb(
        tmp_path,
        [],
        judged=("base", "old-seal", AttemptResult(outcome="no-improvement", note="old verdict")),
        tree_of=lambda sha: "same-tree",
    )
    assert result.outcome == "no-improvement"
    assert result.note == "old verdict"
    assert not evaluator.calls


def test_legacy_judged_without_base_is_not_reused(tmp_path):
    from outerloop.attempt import _stage_judged
    from outerloop.runstate import RunRecord

    record = RunRecord(
        run_id="legacy",
        target="org/pilot",
        task_title="t",
        state="parked",
        stage={"judged": {"sha": "old-seal", "outcome": "no-improvement"}},
    )
    judged = _stage_judged(record)
    assert judged is None
    result, _, evaluator = run_climb(
        tmp_path, [13.0, 12.0], judged=judged, tree_of=lambda sha: "same-tree"
    )
    assert result.outcome == "improved"
    assert len(evaluator.calls) == 2


def _stale_checkpoint(tmp_path, **kwargs):
    from outerloop.orchestrator import RunParked, SubmitPreflight

    _write_syscall(
        tmp_path,
        {
            "submit": True,
            "report": "H: candidate",
            "launches": [{"name": "probe", "command": "never run"}],
        },
    )
    with pytest.raises(RunParked) as caught:
        run_climb(
            tmp_path,
            [],
            contract=DEEP_CONTRACT,
            launcher=lambda *a: pytest.fail("launcher ran"),
            panel_runner=lambda *a: pytest.fail("panel ran"),
            submit_preflight=lambda: SubmitPreflight("stale", "fresh", "release"),
            **kwargs,
        )
    return caught.value


def test_stale_submit_checkpoint_has_no_compute_charge(tmp_path):
    p = _stale_checkpoint(tmp_path, launches_used=3, gpu_hours_used=1.0)
    assert (p.launches_used, p.sleeps_used, p.gpu_hours_used) == (3, 1, 1.0)
    assert p.phase == "author-sleep" and p.afterany == "" and not p.submitted
    assert p.base_sha == "fresh" and p.candidate_sha == "cand1" and p.session


def test_stale_submit_discards_sibling_launches(tmp_path):
    from outerloop.attempt import _park_run
    from outerloop.inbox import pending
    from outerloop.launchlog import read_ledger
    from outerloop.runstate import RunRecord, load_record

    p = _stale_checkpoint(tmp_path)
    assert p.syscall is not None and p.syscall.launches == () and not p.syscall.submit
    record = RunRecord(run_id="test", target="org/pilot", task_title="t", state="running")
    _park_run(tmp_path, record, p, "ref", None, 1000)
    assert load_record(tmp_path, "test").stage["syscall_launches"] == []
    assert read_ledger(tmp_path / "runs" / "test") == []
    messages = pending(run_dir(tmp_path), 0)
    receipt = next(m for m in messages if m.key.startswith("refused:"))
    assert "No sibling launches ran" in receipt.payload["text"]
    assert "must be restaged" in receipt.payload["text"]


def test_stale_submit_respects_sleep_cap(tmp_path):
    from outerloop.orchestrator import SubmitPreflight

    harness = _SeqHarness(["submit", "again"], submit_on=(1, 2))
    meters = []
    result, _, evaluator = run_climb(
        tmp_path,
        [],
        harness=harness,
        contract=DEEP_CONTRACT,
        sleeps_used=20,
        launcher=lambda *a: pytest.fail("launch"),
        submit_preflight=lambda: SubmitPreflight("stale", "fresh", "main"),
        on_meter=lambda *counts: meters.append(counts),
    )
    assert result.outcome == "no-improvement" and "no gate" in result.note
    assert not evaluator.calls
    assert all(counts == (0, 20, 0.0) for counts in meters)


def test_stale_submit_repeated_tip_still_delivers_receipt(tmp_path):
    from outerloop.inbox import pending

    _stale_checkpoint(tmp_path)
    directory = run_dir(tmp_path)
    messages = pending(directory, 0)
    last = messages[-1].seq
    _stale_checkpoint(tmp_path, sleeps_used=1, inbox_seq=last)
    assert len([m for m in pending(directory, 0) if m.key == "base:fresh:2"]) == 1
    assert any(m.key == "refused:fresh:2" for m in pending(directory, last))


def test_folded_submit_with_old_pin_checkpoints(tmp_path):
    from outerloop.inbox import pending
    from outerloop.orchestrator import RunParked, SubmitPreflight

    _write_syscall(tmp_path, {"submit": True, "report": "H: folded"})
    with pytest.raises(RunParked) as caught:
        run_climb(
            tmp_path,
            [],
            launcher=lambda *a: pytest.fail("launch"),
            submit_preflight=lambda: SubmitPreflight("outdated-pin", "tip", "main"),
        )
    assert caught.value.base_sha == "tip"
    messages = pending(run_dir(tmp_path), 0)
    assert not any(m.kind == "base-moved" for m in messages)
    assert any(
        "contains tip, but the gate was pinned to a base tip that has since moved"
        in m.payload.get("text", "")
        for m in messages
    )


def test_stale_preflight_precedes_cache_and_compute_budget(tmp_path):
    from outerloop.orchestrator import RunParked, SubmitPreflight

    class NeverMeasured:
        @property
        def baseline_cache(self):
            pytest.fail("cached baseline looked up")

        def results(self, measures):
            pytest.fail("measurement ran")

    contract = DEEP_CONTRACT.replace(
        "    direction: min\n",
        "    direction: min\n    baseline: cached\n    min_delta: 0.01\n"
        "    gpus: 1\n    eval_minutes: 60\n",
    )
    _write_syscall(
        tmp_path,
        {
            "submit": True,
            "report": "H: candidate",
            "launches": [{"name": "probe", "command": "x", "minutes": 60}],
        },
    )
    with pytest.raises(RunParked) as caught:
        run_climb(
            tmp_path,
            contract=contract,
            measurer=NeverMeasured(),
            snapshot=lambda: "seal",
            inbox_dir=tmp_path / "inbox",
            launcher=lambda *a: pytest.fail("launch"),
            launches_used=3,
            gpu_hours_used=1.0,
            submit_preflight=lambda: SubmitPreflight("stale", "tip", "main"),
        )
    assert caught.value.gpu_hours_used == 1.0 and caught.value.launches_used == 3


@pytest.mark.parametrize("nodes", [1, 2])
def test_launches_charge_every_node(tmp_path, nodes):
    """GPU-hours are per job: a multi-node benchmark's launch holds gpus on
    every node, and the meter charges (and budgets) all of them."""
    from outerloop.orchestrator import RunParked

    contract = DEEP_CONTRACT.replace(
        "    direction: min\n",
        f"    direction: min\n    gpus: 2\n    nodes: {nodes}\n    eval_minutes: 60\n",
    ).replace("gpu_hours_per_run: 1,", "gpu_hours_per_run: 3,")
    _write_syscall(tmp_path, {"launches": [{"name": "probe", "command": "x", "minutes": 30}]})
    launched: list = []
    with pytest.raises(RunParked) as caught:
        run_climb(tmp_path, [], contract=contract, launcher=_fake_launcher(launched))
    assert launched
    assert caught.value.gpu_hours_used == pytest.approx(30 * 2 * nodes / 60)
    # and the budget is checked against every node: 2 GPU-hours exceed 1
    from outerloop.contract import load_contract
    from outerloop.syscall import Launch, SyscallRequest, budget_error

    bench = load_contract(contract, "org/pilot").benchmarks[0]
    refusal = budget_error(
        SyscallRequest(launches=(Launch("probe", "x", 30),)),
        launches_used=0,
        launch_budget=3,
        sleeps_used=0,
        sleep_budget=4,
        gpu_hours_used=0,
        gpu_hour_budget=1,
        gpus=bench.total_gpus,
    )
    assert bool(refusal) == (nodes == 2)


def test_stale_checkpoint_checks_scope_before_sealing(tmp_path):
    from outerloop.orchestrator import SubmitPreflight

    _write_syscall(tmp_path, {"submit": True, "report": "H: candidate"})
    result, _, evaluator = run_climb(
        tmp_path,
        [],
        changed=[".github/workflows/ci.yml"],
        launcher=lambda *a: pytest.fail("launch"),
        submit_preflight=lambda: SubmitPreflight("stale", "tip", "main"),
    )
    assert result.outcome == "no-improvement" and not evaluator.calls


def test_withdraw_consumed_after_session_without_compute(tmp_path):
    from outerloop.orchestrator import AttemptResult
    from outerloop.syscall_cli import main

    events: list[str] = []

    class Author:
        def run(self, brief_text, workspace, resume_session_id=None):
            assert main(["stop", "--withdraw", "Superseded"], root=workspace) == 0
            assert not events
            events.append("session ended")
            return ok_session()

    def withdraw(reason):
        assert events == ["session ended"]
        events.append(reason)
        return ""

    result, _, evaluator = run_climb(
        tmp_path,
        [],
        harness=Author(),
        launcher=_fake_launcher([]),
        on_withdraw=withdraw,
        on_stop=lambda session: AttemptResult(outcome="review", session=session),
    )
    assert events == ["session ended", "Superseded"]
    assert result.outcome == "review"
    assert not evaluator.calls


def test_gpu_capacity_refusal_reaches_author_without_charging(tmp_path):
    from outerloop.operator_limits import CapacityError

    _write_syscall(tmp_path, {"launches": [{"name": "probe", "command": "x"}]})
    calls = []
    meters = []
    note = "operator GPU limit: requested 2, reserved/running 4, effective max_gpus 4"

    def launcher(sha, request):
        calls.append(request)
        raise CapacityError(note)

    result, harness, _ = run_climb(
        tmp_path, [], launcher=launcher, on_meter=lambda *args: meters.append(args)
    )
    assert result.outcome == "no-improvement"
    assert "REFUSED" in harness.calls[1][0]
    assert note in harness.calls[1][0]
    assert harness.calls[1][2] == "s1"
    assert meters
    assert all(launches == sleeps == hours == 0 for launches, sleeps, hours in meters)
    assert len(calls) == 1


@pytest.mark.parametrize("can_resume", [False, True])
def test_capacity_refusal_parks_and_next_wake_delivers_note(tmp_path, can_resume):
    from outerloop.inbox import pending, wake_pending
    from outerloop.operator_limits import CapacityError
    from outerloop.orchestrator import RunParked
    from outerloop.runstate import RunRecord

    note = "operator GPU limit for owner/repo: requested 1, running/pending 4, effective max_gpus 4"
    launched = []
    meters = []

    class Author:
        supports_resume = can_resume
        calls = 0

        def run(self, brief_text, workspace, resume_session_id=None):
            self.calls += 1
            if self.calls == 2:
                assert resume_session_id == "s1"
                assert note in brief_text
            _write_syscall(workspace, {"launches": [{"name": "probe", "command": "x"}]})
            return ok_session()

    def launcher(sha, request):
        launched.append(sha)
        raise CapacityError(note)

    author = Author()
    with pytest.raises(RunParked) as caught:
        run_climb(
            tmp_path,
            [],
            harness=author,
            contract=DEEP_CONTRACT,
            launcher=launcher,
            launches_used=1,
            sleeps_used=1,
            gpu_hours_used=0.1,
            on_meter=lambda *args: meters.append(args),
        )
    park = caught.value
    assert author.calls == len(launched) == (2 if can_resume else 1)
    assert park.capacity_wait and park.phase == "author-sleep"
    assert park.candidate_sha == launched[-1]
    assert park.session and park.session.session_id == "s1"
    assert park.syscall is not None and not park.syscall.launches
    assert not park.afterany and not park.submitted
    assert (park.launches_used, park.sleeps_used, park.gpu_hours_used) == (1, 1, 0.1)
    assert all(meter == (1, 1, 0.1) for meter in meters)
    directory = run_dir(tmp_path)
    refusal = pending(directory, 0)[-1]
    assert refusal.source == "kernel" and refusal.kind == "note"
    assert refusal.payload["quoted_text"] == note
    # Deliver on wake without the note triggering a hot retry loop.
    record = RunRecord("run", "owner/repo", "work", "parked", inbox_seq=refusal.seq - 1)
    assert not wake_pending(directory, record)
    _, harness, _ = run_climb(
        tmp_path,
        [],
        contract=DEEP_CONTRACT,
        launcher=launcher,
        resume_session_id=park.session.session_id,
        inbox_seq=refusal.seq - 1,
        launches_used=park.launches_used,
        sleeps_used=park.sleeps_used,
        gpu_hours_used=park.gpu_hours_used,
    )
    assert harness.calls[0][2] == "s1"
    assert note in harness.calls[0][0]
    assert "Capacity may now be free" in harness.calls[0][0]


def test_repeated_budget_refusal_keeps_existing_ending(tmp_path):
    class Author:
        calls = 0

        def run(self, brief_text, workspace, resume_session_id=None):
            self.calls += 1
            _write_syscall(workspace, {"launches": [{"name": "probe", "command": "x"}]})
            return ok_session()

    author = Author()
    result, _, evaluator = run_climb(
        tmp_path,
        [],
        harness=author,
        contract=DEEP_CONTRACT,
        launcher=lambda *args: pytest.fail("over-budget launch"),
        launches_used=100,
    )
    assert author.calls == 2
    assert result.outcome == "no-improvement" and result.note == "ended without a submit"
    assert not evaluator.calls


@pytest.mark.parametrize("waiting", [False, True])
def test_sibling_launch_capacity_race_keeps_evaluations_and_notifies_author(tmp_path, waiting):
    from outerloop.inbox import pending
    from outerloop.operator_limits import CapacityError
    from outerloop.orchestrator import RunParked

    _write_syscall(
        tmp_path,
        {"launches": [{"name": "probe", "command": "x"}], "submit": True, "report": "candidate"},
    )
    directory = run_dir(tmp_path)

    def launcher(sha, request):
        raise CapacityError("operator GPU limit: capacity filled during evaluation dispatch")

    measurer = ParkingMeasurer(park_on_call=1)
    if waiting:
        from outerloop.measure import MeasurementPending

        def wait(*args, **kwargs):
            raise MeasurementPending((), capacity_wait=True)

        measurer.results = wait  # type: ignore[method-assign]
    with pytest.raises(RunParked) as caught:
        run_climb(
            tmp_path,
            contract=DEEP_CONTRACT,
            measurer=measurer,
            snapshot=_bare_snapshot(),
            inbox_dir=directory,
            launcher=launcher,
        )
    parked = caught.value
    assert parked.afterany == ("" if waiting else "afterany:101:102")
    assert parked.capacity_wait == waiting
    assert parked.launches_used == 0
    assert parked.syscall is not None and not parked.syscall.launches
    assert any(
        "REFUSED" in str(m.payload) and "operator GPU limit" in str(m.payload)
        for m in pending(directory, 0)
    )


def test_endpoint_loss_between_legs_preserves_session(tmp_path, monkeypatch):
    from outerloop.endpoints import EndpointUnavailable
    from outerloop.orchestrator import RunParked

    _write_syscall(
        tmp_path, {"launches": [{"name": "a", "command": "x"}, {"name": "b", "command": "y"}]}
    )
    original = FakeHarness.run

    def run(self, brief_text, workspace, resume_session_id=None):
        if resume_session_id:
            raise EndpointUnavailable("down")
        return original(self, brief_text, workspace, resume_session_id)

    monkeypatch.setattr(FakeHarness, "run", run)
    tight = CONTRACT.replace("    direction: min\n", "    direction: min\n    depth_k: 1\n", 1)
    with pytest.raises(RunParked) as raised:
        run_climb(tmp_path, [], contract=tight, launcher=_fake_launcher([]))
    park = raised.value
    assert park.capacity_wait and park.phase == "author-sleep"
    assert park.session and park.session.session_id == "s1"
    assert park.candidate_sha and park.sleeps_used == 0 and park.launches_used == 0


@pytest.mark.parametrize(
    "kind,retry,entry",
    [
        # one case per distinct entry into the refusal (the `where` word and the
        # preflight that turns a submit into a checkpoint)
        ("stale", "end", "fresh"),
        ("launch", "end", "replies-only"),  # no launcher wired, replies only
        ("submit", "end", "wake"),  # refusal delivered into a resume entry
        ("submit", "explicit-end", "fresh"),  # an explicit stop, no stop callback
        # failed wakes preserve the rejection and name the right outcome; one
        # per session classification (generic error, walltime, max-turns,
        # outage)
        ("submit", "error", "fresh"),
        ("submit", "timeout", "fresh"),
        ("submit", "budget", "fresh"),
        ("submit", "outage", "fresh"),
        # recovery: an in-scope request proceeds and only the new work is
        # charged — the measured gate, or a park when the request launches
        ("submit", "clean", "fresh"),
        ("launch", "clean", "fresh"),
    ],
)
def test_scope_refusal_runs_nothing_and_resumes(tmp_path, kind, retry, entry):
    from outerloop.endpoints import EndpointUnavailable
    from outerloop.orchestrator import RunParked, SubmitPreflight

    # Nonzero starting meters catch both accidental charges and resets.
    meters: list[tuple[int, int, float]] = []
    seals: list[tuple[str, ...]] = []
    launches: list = []
    paths = [".github/workflows/ci.yml", *[f"report-{i:02}.md" for i in range(12)]]
    request: dict[str, object] = {"launches": [{"name": "probe", "command": "x", "minutes": 1}]}
    if kind != "launch":
        request.update(submit=True, report="H: candidate")
    evaluator = FakeEvaluator(values=[13.9, 13.9])
    measurer, _ = _wire(evaluator, tmp_path)
    directory = tmp_path / "run"

    class Author:
        calls = 0

        def run(self, brief_text, workspace, resume_session_id=None):
            self.calls += 1
            if self.calls == 1:
                _write_syscall(workspace, request)
            elif self.calls == 2 or (retry == "clean" and self.calls <= 4):
                assert resume_session_id == "s1"
                assert (
                    "Refused:" in brief_text if self.calls == 2 else "Refused again:" in brief_text
                )
                assert "Nothing ran and nothing was charged." in brief_text
                assert "Authors may change: src/pilot/solvers/." in brief_text
                assert ".github/workflows/ci.yml" in brief_text
                assert "report-08.md" in brief_text and "report-09.md" not in brief_text
                assert not seals and not launches and not evaluator.calls
                assert meters and all(m == (1, 2, 0.25) for m in meters)
                if retry == "outage":
                    raise EndpointUnavailable("unavailable")
                if retry in ("timeout", "budget", "error"):
                    return replace(
                        ok_session(),
                        is_error=True,
                        stop_reason="timeout" if retry == "timeout" else "tool_use",
                        error_detail="error_max_turns: Reached maximum number of turns (120)"
                        if retry == "budget"
                        else "session failed",
                    )
                if retry == "explicit-end":
                    _write_syscall(workspace, {"type": "stop", "report": "abandoned"})
                if retry == "clean":
                    if self.calls == 4:
                        paths[:] = ["src/pilot/solvers/tsp.py"]
                    _write_syscall(workspace, request)
            else:
                assert retry == "clean" and kind == "submit"
            return ok_session()

    def snapshot():
        seals.append(tuple(paths))
        return "candidate"

    contract = DEEP_CONTRACT.replace(
        "    direction: min\n", "    direction: min\n    gpus: 1\n    eval_minutes: 10\n"
    )
    author = Author()

    def launcher(sha, request):
        launches.append((sha, request))
        return "afterany:1"

    def attempt():
        return attempt_once(
            CONFIG,
            contract,
            tmp_path,
            author,
            measurer,
            "base",
            snapshot,
            inbox_dir=directory,
            ruler="r",
            changed_paths=lambda: paths,
            launcher=launcher if entry != "replies-only" else None,
            on_replies=lambda replies: None,
            resume_session_id="s1" if entry == "wake" else "",
            submit_preflight=lambda: SubmitPreflight(
                kind if kind in ("stale", "outdated-pin") else "ready", "tip", "main"
            ),
            launches_used=1,
            sleeps_used=2,
            gpu_hours_used=0.25,
            on_meter=lambda *m: meters.append(m),
        )

    if retry == "clean" and kind != "submit":
        with pytest.raises(RunParked) as caught:
            attempt()
        park = caught.value
        assert park.sleeps_used == 3
        assert park.launches_used == (2 if kind == "launch" else 1)
        assert park.gpu_hours_used == pytest.approx(0.25 + (1 / 60 if kind == "launch" else 0))
        assert len(seals) == 1
        assert len(launches) == (1 if kind == "launch" else 0)
        assert not evaluator.calls
    else:
        result = attempt()
        expected = {
            "outage": "session-outage",
            "timeout": "session-budget",
            "budget": "session-budget",
            "error": "session-error",
        }
        assert result.outcome == expected.get(retry, "no-improvement")
        assert result.tree_rejected == (retry != "clean")
        if retry == "clean":
            assert len(seals) == 1 and len(evaluator.calls) == 2 and not launches
            assert meters[-1] == pytest.approx((1, 3, 0.25 + 20 / 60))
        else:
            assert not seals and not launches and not evaluator.calls
            assert all(m == (1, 2, 0.25) for m in meters)
            assert author.calls == 2
    receipts = refusal_receipts(directory)
    assert len(receipts) == (3 if retry == "clean" else 1)
    assert all(m.payload["text"].startswith("Refused again:") for m in receipts[1:])
    assert receipts[0].source == "kernel" and receipts[0].kind == "note"
    assert ".github/workflows/ci.yml" in receipts[0].payload["text"]
    assert ".github/workflows/ci.yml" in (tmp_path / ".outerloop/messages.json").read_text()


def test_repeated_scope_refusals_then_clean_request(tmp_path):
    paths = ["src/pilot/solvers/tsp.py"]
    meters: list[tuple[int, int, float]] = []

    class Author:
        calls = 0

        def run(self, brief_text, workspace, resume_session_id=None):
            self.calls += 1
            if self.calls == 1:
                # Spend the existing refusal allowance before any scope refusal.
                _write_syscall(
                    workspace, {"launches": [{"name": str(i), "command": "x"} for i in range(4)]}
                )
            elif self.calls in (2, 3, 4, 5):
                if self.calls == 2:
                    paths[:] = ["report.md"]
                else:
                    assert (
                        "Refused:" in brief_text
                        if self.calls == 3
                        else "Refused again:" in brief_text
                    )
                    assert "report.md. Nothing ran and nothing was charged." in brief_text
                    assert "Authors may change: src/pilot/solvers/." in brief_text
                    assert meters and all(m == (0, 0, 0.0) for m in meters)
                if self.calls == 5:
                    paths[:] = ["src/pilot/solvers/tsp.py"]
                _write_syscall(workspace, {"submit": True, "report": "H: candidate"})
            else:
                assert self.calls == 6
            return ok_session()

    harness = Author()
    result, _, evaluator = run_climb(
        tmp_path,
        [13.9, 13.9],
        harness=harness,
        contract=DEEP_CONTRACT,
        launcher=lambda *a: pytest.fail("launch"),
        changed=paths,
        on_meter=lambda *m: meters.append(m),
    )
    assert result.outcome == "no-improvement" and harness.calls == 6
    assert not result.tree_rejected
    assert len(evaluator.calls) == 2
    assert meters[-1] == (0, 1, 0.0)
    assert len(refusal_receipts(run_dir(tmp_path))) == 4


def test_scope_refusal_after_accepted_submit_still_says_again(tmp_path):
    paths = iter([["report.md"], ["src/pilot/solvers/tsp.py"], ["report.md"]])
    harness = _SeqHarness(["dirty", "clean", "dirty again", "abandoned"], submit_on=(1, 2, 3))
    result, harness, evaluator = run_climb(
        tmp_path,
        [13.9, 13.9],
        harness=harness,
        contract=DEEP_CONTRACT,
        changed=lambda: next(paths),
        launcher=lambda *a: pytest.fail("launch"),
    )
    assert result.outcome == "no-improvement" and result.tree_rejected
    assert len(harness.prompts) == 4 and len(evaluator.calls) == 2
    notes = refusal_receipts(run_dir(tmp_path))
    assert len(notes) == 2
    assert notes[0].payload["text"].startswith("Refused:")
    assert notes[1].payload["text"].startswith("Refused again:")


@pytest.mark.parametrize(
    "history,large_scope",
    [
        ("none", "count"),  # many allowed roots: only the first ten are listed
        ("none", "length"),  # one very long root: the list is length-bounded
        ("legacy", "count"),  # a note from an older kernel still marks a repeat
        ("current", "count"),
    ],
)
def test_scope_refusal_bounded_scope_and_prior_run_notes(tmp_path, history, large_scope):
    from outerloop.inbox import Message, append, pending

    directory = run_dir(tmp_path)
    if history != "none":
        # Delivered notes from earlier kernels remain readable and mark a repeat.
        payload = (
            {
                "text": "Your syscall request was REFUSED.",
                "quoted_text": "out-of-scope paths: old.md",
            }
            if history == "legacy"
            else {
                "text": (
                    "Refused: this request changes paths the contract does not allow "
                    "authors to change: old.md."
                )
            }
        )
        append(directory, Message(0, "note", "kernel", "", 0, "refusal:old:0", payload))
    allowed = (
        [f"src/allowed-{i:02}/" for i in range(12)]
        if large_scope == "count"
        else ["src/" + "long/" * 250]
    )
    contract = DEEP_CONTRACT.replace("[src/pilot/solvers/]", "[" + ", ".join(allowed) + "]")
    harness = _SeqHarness(["candidate", "abandoned"], submit_on=(1,))
    result, _, evaluator = run_climb(
        tmp_path,
        [],
        harness=harness,
        contract=contract,
        changed=["report.md"],
        launcher=lambda *a: pytest.fail("launch"),
        inbox_seq=1 if history != "none" else 0,
    )
    assert result.outcome == "no-improvement" and result.tree_rejected
    assert not evaluator.calls
    note = pending(directory, 0)[-1].payload["text"]
    assert note.startswith("Refused:" if history == "none" else "Refused again:")
    lead = "The kernel reported this result:\nQuoted data:"
    assert f"{lead}\n```\n{note}\n```" in harness.prompts[1]
    scope = note.split("Authors may change: ", 1)[1]
    assert len(scope) <= 1001
    assert scope.endswith("….")
    if large_scope == "count":
        assert ", ".join(allowed[:10]) in scope
        assert allowed[10] not in scope


def test_measure_and_decide_scope_backstop_is_terminal():
    from outerloop.contract import load_contract
    from outerloop.orchestrator import AttemptResult, measure_and_decide

    class NeverMeasured:
        def results(self, measures):
            pytest.fail("out-of-scope tree measured")

    contract = load_contract(CONTRACT, CONFIG.target)
    result = measure_and_decide(
        contract,
        contract.benchmarks[0],
        base_sha="base",
        candidate_sha="candidate",
        seed=1,
        suite_seed=2,
        measured_paths=[".github/workflows/ci.yml"],
        measurer=NeverMeasured(),
        min_relative_improvement=0.005,
    )
    assert isinstance(result, AttemptResult)
    assert result.outcome == "scope-violation" and ".github/workflows/ci.yml" in result.note
    assert result.tree_rejected


@pytest.mark.parametrize("problem", ["budget", "malformed"])
def test_scope_refusals_repeat_for_requests_with_other_problems(tmp_path, problem):
    """A scope refusal keeps repeating (and says "again") even when the request
    has an unrelated problem of its own: over budget or malformed."""

    class Author:
        calls = 0

        def run(self, brief_text, workspace, resume_session_id=None):
            self.calls += 1
            assert self.calls <= 4
            if self.calls > 1:
                assert (
                    "Refused:" in brief_text if self.calls == 2 else "Refused again:" in brief_text
                )
            if self.calls == 4:
                return ok_session()
            request: dict[str, object] = {
                "launches": [{"name": str(i), "command": "x"} for i in range(4)]
            }
            if problem == "malformed":
                request = {"submit": "not-a-bool"}
            _write_syscall(workspace, request)
            return ok_session()

    result, author, evaluator = run_climb(
        tmp_path,
        [],
        harness=Author(),
        contract=DEEP_CONTRACT,
        changed=["report.md"],
        launcher=lambda *a: pytest.fail("launch"),
    )
    assert result.outcome == "no-improvement" and result.tree_rejected
    assert author.calls == 4 and not evaluator.calls
    assert len(refusal_receipts(run_dir(tmp_path))) == 3


@pytest.mark.parametrize("explicit", [False, True], ids=["implicit-stop", "explicit-stop"])
def test_scope_refusal_preserves_rejection_through_stop_callback(tmp_path, explicit):
    from outerloop.orchestrator import AttemptResult

    class Author:
        calls = 0

        def run(self, brief_text, workspace, resume_session_id=None):
            self.calls += 1
            if self.calls == 1:
                _write_syscall(workspace, {"submit": True, "report": "candidate"})
            elif explicit:
                _write_syscall(workspace, {"type": "stop"})
            return ok_session()

    result, author, evaluator = run_climb(
        tmp_path,
        [],
        harness=Author(),
        changed=["report.md"],
        on_replies=lambda replies: None,
        on_stop=lambda session: AttemptResult(outcome="review", session=session),
    )
    assert result.outcome == "review" and result.tree_rejected
    assert author.calls == 2 and not evaluator.calls


def test_scope_admission_uses_refreshed_submit_ancestry(tmp_path):
    from outerloop.orchestrator import RunParked, SubmitPreflight

    paths = ["docs/upstream.md", "src/pilot/solvers/tsp.py"]

    class Author:
        def run(self, brief_text, workspace, resume_session_id=None):
            _write_syscall(workspace, {"submit": True, "report": "folded upstream"})
            return ok_session()

    def preflight():
        # Fetching the new base removes upstream-owned changes from the diff.
        paths[:] = ["src/pilot/solvers/tsp.py"]
        return SubmitPreflight("outdated-pin", "tip", "main")

    with pytest.raises(RunParked) as caught:
        run_climb(
            tmp_path,
            [],
            harness=Author(),
            changed=paths,
            launcher=lambda *a: pytest.fail("launch"),
            submit_preflight=preflight,
        )
    assert caught.value.base_sha == "tip"
    assert caught.value.sleeps_used == 1 and caught.value.launches_used == 0


@pytest.mark.parametrize(
    "change,main_evals",
    [
        ("same", 1),  # matching resource identity: the cached baseline is reused
        ("count", 2),  # a different GPU count re-measures
        ("type", 2),  # same count, different GPU type: re-measures (and budgets)
        ("legacy", 2),  # a cache entry predating the identity fields re-measures
    ],
)
def test_cached_baseline_resource_identity_and_budget(tmp_path, monkeypatch, change, main_evals):
    import json

    from outerloop.contract import load_contract
    from outerloop.measure import write_baseline_cache
    from outerloop.orchestrator import MeasureOK, measure_and_decide
    from outerloop.syscall import budget_error

    contract_text = CONTRACT.replace(
        "    direction: min\n",
        "    direction: min\n    baseline: cached\n    min_delta: 0.01\n"
        "    gpus: 2\n    eval_minutes: 30\n",
    )
    contract = load_contract(contract_text, CONFIG.target)
    bench = contract.benchmarks[0]

    class Measurer:
        baseline_cache = tmp_path / "baselines"
        image = "/eval.sif"
        gpu_type = "type-a"

        def results(self, measures):
            assert len(measures) == main_evals
            return {m.name: 10.0 if m.name == "baseline" else 9.0 for m in measures}

    measurer = Measurer()
    write_baseline_cache(
        measurer.baseline_cache,
        bench.name,
        "base",
        value=10.0,
        seed=0,
        run_tag="old",
        image=measurer.image,
        command=bench.command,
        metric=bench.metric,
        gpus=1 if change == "count" else 2,
        gpu_type="type-b" if change == "type" else measurer.gpu_type,
    )
    if change == "legacy":
        path = measurer.baseline_cache / f"{bench.name}@base.json"
        data = json.loads(path.read_text())
        del data["gpus"], data["gpu_type"]
        path.write_text(json.dumps(data))

    checked = []

    def check_budget(request, **kwargs):
        assert kwargs["main_evals"] == main_evals
        error = budget_error(request, **kwargs)
        assert bool(error) == (main_evals == 2)
        checked.append(True)
        return error

    monkeypatch.setattr("outerloop.orchestrator.syscall_budget_error", check_budget)
    _write_syscall(tmp_path, {"submit": True, "report": "H: candidate"})
    run_climb(
        tmp_path,
        contract=contract_text,
        measurer=measurer,
        snapshot=lambda: "candidate",
        inbox_dir=tmp_path / "inbox",
        launcher=_fake_launcher([]),
    )
    assert checked
    outcome = measure_and_decide(
        contract,
        bench,
        base_sha="base",
        candidate_sha="candidate",
        seed=0,
        suite_seed=0,
        measured_paths=("src/pilot/solvers/tsp.py",),
        measurer=measurer,
        min_relative_improvement=0.005,
    )
    assert isinstance(outcome, MeasureOK)


@pytest.mark.parametrize("interrupt", [False, True])
def test_v021_parked_brief_uses_current_rubric(tmp_path, rc1_record, monkeypatch, interrupt):
    from unittest.mock import Mock

    from outerloop.contract import read_guidance
    from outerloop.panel import PanelVerdict
    from outerloop.review import PullRequest
    from outerloop.runstate import load_record
    from outerloop.verifier import build_verify_agent_brief, verify_result_from_data

    directory, source = rc1_record()
    record = load_record(tmp_path, "one")
    old_brief = (source / "brief.txt").read_text()
    history = [old_brief]
    calls = []
    judgments = []
    # Owner-approved tolerance: session history is immutable; no corrected or
    # repeated initial brief is delivered. The next judgment uses today's rubric.
    monkeypatch.setattr(
        "outerloop.orchestrator.build_brief",
        Mock(side_effect=AssertionError("fresh brief on resume")),
    )

    class Author:
        supports_resume = True
        fail = interrupt

        def run(self, text, workspace, resume_session_id=None):
            assert resume_session_id == record.resume_session_id == "s1"
            assert old_brief not in text and "# Task" not in text
            calls.append(text)
            if self.fail:
                self.fail = False
                raise KeyboardInterrupt
            history.append(text)
            return ok_session("A mixture improved the score without an ablation.")

    def judge(baseline, candidate, report):
        pr = PullRequest(
            repo="org/pilot",
            number=9,
            title="research",
            body=report,
            diff="+new mixture",
            author="agentic-learning-bot",
            labels=(),
        )
        brief = build_verify_agent_brief(
            pr, CONTRACT, guidance=read_guidance(lambda name: None, "default")[1]
        )
        assert "documents each change's own effect" in brief
        assert "picture of the landscape" in brief
        judgment = verify_result_from_data(
            {
                "findings": [
                    {
                        "summary": "Missing ablation",
                        "category": "other",
                        "blocking": True,
                        "confidence": "high",
                    }
                ],
                "notes": "",
            }
        )
        assert judgment.findings[0].category == "other"
        judgments.append(brief)
        return PanelVerdict(
            blocking=tuple(judgment.findings), transcript="current rubric: taste advisory"
        )

    author = Author()
    # Inline measurer retains the new slots over a retry; no second measurement.
    evaluator = FakeEvaluator(values=[13.9, 13.0])
    measurer, snapshot = _wire(evaluator, tmp_path)

    def resume():
        return run_climb(
            tmp_path,
            harness=author,
            measurer=measurer,
            snapshot=snapshot,
            inbox_dir=directory,
            resume_session_id=record.resume_session_id,
            panel_runner=judge,
        )[0]

    if interrupt:
        with pytest.raises(KeyboardInterrupt):
            resume()
        assert history == [old_brief] and not judgments
    first = resume()
    assert first.panel_blocking_open and first.outcome == "improved"
    # A new wake on the same sealed bytes gets the same standard. Fix the
    # snapshot seam to the candidate already measured by the first pass.
    snapshot = lambda: first.candidate_sha
    second = resume()
    assert second.panel_blocking_open and second.candidate_sha == first.candidate_sha
    assert len(evaluator.calls) == 2
    assert len(judgments) == 2 and judgments[0] == judgments[1]
    assert history.count(old_brief) == 1
    assert (source / "brief.txt").read_text() == old_brief


def test_v021_capacity_error_becomes_durable_park(tmp_path, rc1_record):
    from outerloop.attempt import _park_run
    from outerloop.inbox import pending
    from outerloop.operator_limits import CapacityError
    from outerloop.orchestrator import RunParked
    from outerloop.runstate import load_record

    directory, _ = rc1_record()
    legacy = load_record(tmp_path, "one")
    workspace = tmp_path / "ws"
    workspace.mkdir()
    refused = []

    class Author:
        supports_resume = True
        retry_launch = True

        def run(self, text, workspace, resume_session_id=None):
            assert resume_session_id == "s1"
            if self.retry_launch:
                _write_syscall(workspace, {"launches": [{"name": "probe", "command": "true"}]})
            else:
                # a stop after the capacity note is the author's answer: no nudge
                assert "Capacity may now be free" in text
            return ok_session()

    def launch(sha, request):
        refused.append(sha)
        raise CapacityError("operator GPU limit: full")

    author = Author()
    meters = []

    def resume(record):
        return attempt_once(
            CONFIG,
            DEEP_CONTRACT,
            workspace,
            author,
            _wire(FakeEvaluator(), workspace)[0],
            str(record.stage["base_sha"]),
            lambda: str(record.stage["candidate_sha"]),
            ruler="mean tour length",
            changed_paths=lambda: ["src/pilot/solvers/tsp.py"],
            inbox_dir=directory,
            inbox_seq=record.inbox_seq,
            resume_session_id=record.resume_session_id,
            launcher=launch,
            launches_used=int(record.stage["launches_used"]),
            sleeps_used=int(record.stage["sleeps_used"]),
            gpu_hours_used=float(record.stage["gpu_hours_used"]),
            on_meter=lambda *args: meters.append(args),
        )

    with pytest.raises(RunParked) as caught:
        resume(legacy)
    park = caught.value
    assert park.syscall is not None
    assert park.capacity_wait and not park.afterany and not park.syscall.launches
    assert len(refused) == 2  # one bounded in-session retry, then a durable park
    for _ in range(2):
        _park_run(tmp_path, legacy, park, "", 1, 1000002)
    saved = load_record(tmp_path, "one")
    notes = pending(directory, saved.inbox_seq)
    capacity_notes = [m for m in notes if m.payload.get("context_only")]
    assert len(capacity_notes) == 1 and "GPU limit" in capacity_notes[0].payload["quoted_text"]
    assert saved.stage["capacity_wait"]
    assert (
        saved.stage["launches_used"],
        saved.stage["sleeps_used"],
        saved.stage["gpu_hours_used"],
    ) == (1, 1, 0.1)
    author.retry_launch = False
    result = resume(saved)
    assert result.outcome == "no-improvement"
    assert len(refused) == 2
    assert all(meter == (1, 1, 0.1) for meter in meters)


@pytest.mark.parametrize(
    "candidate,gain,refused,rule",
    [
        (99, 0, False, "no-regression"),  # inside the free relative allowance
        (100, 0, False, "no-regression"),  # unchanged score is not a regression
        (100.5, 0, False, "free-allowance"),  # exactly at the allowance boundary
        (100.5001, 0.049999, True, "insufficient-gain"),  # just above it needs gain
        (133, 0.049999, True, "insufficient-gain"),  # just short of the gain
        (133, 0.05, False, "gain-unlocked"),  # exactly at the gain boundary
        (149.9999, 0.27, False, "gain-unlocked"),  # just below the hard cap
        (150, 0.27, True, "hard-cap"),  # exactly at the hard cap
        (133, None, True, "insufficient-gain"),  # no climbed gain measured
        (133, float("nan"), True, "non-finite"),
        (133, float("inf"), True, "non-finite"),
        (float("nan"), 0.27, True, "non-finite"),
        (float("inf"), 0.27, True, "non-finite"),
    ],
)
def test_conditional_suite_regression(candidate, gain, refused, rule):
    from outerloop.contract import Regression
    from outerloop.orchestrator import suite_regressed, suite_regression_verdict

    policy = Regression(free_rel=0.005, max_rel=0.5, requires_gain_rel=0.05)
    args = dict(regression=policy, climbed_gain_rel=gain)
    assert suite_regressed(100, candidate, "min", **args) is refused
    assert suite_regression_verdict(100, candidate, "min", **args) == (refused, rule)


@pytest.mark.parametrize("direction,baseline,sign", [("min", 100, 1), ("max", -100, -1)])
def test_regression_units_directions_and_defaults(direction, baseline, sign):
    from outerloop.contract import Regression
    from outerloop.orchestrator import suite_regressed

    def refused(loss, policy, **kwargs):
        return suite_regressed(
            baseline,
            baseline + sign * loss,
            direction,
            min_delta=2,
            min_delta_rel=0.05,
            regression=policy,
            **kwargs,
        )

    assert not refused(5, None)
    assert refused(5.01, None)
    assert not refused(5, Regression())
    assert refused(5.01, Regression())
    assert not refused(49, Regression(free_rel=0.005, max_rel=0.5))
    assert refused(50, Regression(free_rel=0.005, max_rel=0.5))
    assert not refused(2, Regression(max=10, requires_gain=3))
    assert refused(3, Regression(max=10, requires_gain=3), climbed_gain=2.99)
    assert not refused(3, Regression(max=10, requires_gain=3), climbed_gain=3)
    assert refused(10, Regression(max=10, requires_gain=3), climbed_gain=100)
    assert refused(5, Regression(free_rel=0.05, max_rel=0.05))


def test_regression_zero_and_nonfinite_baseline():
    from outerloop.contract import Regression
    from outerloop.orchestrator import suite_regressed

    policy = Regression(free_rel=0.005, max_rel=0.5)
    assert not suite_regressed(0, 0, "min", regression=policy)
    assert suite_regressed(0, 0.001, "min", regression=policy)
    for baseline in (float("nan"), float("inf"), -float("inf")):
        assert suite_regressed(baseline, 1, "min", regression=policy)
        assert suite_regressed(baseline, 1, "min")


def test_legacy_suite_row_and_rule_reports():
    import json
    from dataclasses import replace

    from outerloop.orchestrator import AttemptResult, SuiteMeasurement

    legacy = json.loads(
        (Path(__file__).parent / "fixtures/suite_measurement_legacy.json").read_text()
    )
    row = SuiteMeasurement(**legacy)
    assert row.rule == "legacy-floor"
    for rule in ("legacy-floor", "gain-unlocked", "hard-cap"):
        result = AttemptResult(
            outcome="improved", baseline=100, candidate=73, suite=(replace(row, rule=rule),)
        )
        assert rule in result.report(CONFIG)
        assert rule in pr_body(result, CONFIG, redact_secrets=())


def test_silent_stop_is_resumed_and_an_explicit_end_ends_the_run(tmp_path):
    from outerloop.syscall_cli import main

    class Author:
        supports_resume = True

        def __init__(self):
            self.calls = []

        def run(self, brief_text, workspace, resume_session_id=None):
            self.calls.append((brief_text, resume_session_id))
            if len(self.calls) == 2:
                assert "ended without a syscall" in brief_text
                assert main(["stop"], root=workspace) == 0
            return ok_session()

    author = Author()
    result, _, evaluator = run_climb(tmp_path, [], harness=author, launcher=_fake_launcher([]))
    assert len(author.calls) == 2 and author.calls[1][1] == "s1"
    assert result.outcome == "no-improvement"
    assert not evaluator.calls


def test_silent_stops_are_bounded(tmp_path):
    from outerloop.orchestrator import SILENT_STOP_RESUMES

    result, harness, _ = run_climb(tmp_path, [], launcher=_fake_launcher([]))
    assert len(harness.calls) == 1 + SILENT_STOP_RESUMES
    assert all("ended without a syscall" in call[0] for call in harness.calls[1:])
    assert result.outcome == "no-improvement" and result.note == "ended without a submit"


def test_silent_stop_with_an_open_pr_still_parks_for_review(tmp_path):
    from outerloop.orchestrator import AttemptResult

    stopped = []

    def on_stop(session):
        stopped.append(session)
        return AttemptResult(outcome="review", session=session)

    result, harness, _ = run_climb(tmp_path, [], launcher=_fake_launcher([]), on_stop=on_stop)
    assert len(harness.calls) == 1 and len(stopped) == 1
    assert result.outcome == "review"


@pytest.mark.parametrize(
    "key",
    ["refusal:", "refused:", "capacity-refusal:", "message-refused:", "publish-refused:"],
    ids=["refusal", "refused", "capacity-refusal", "message-refused", "publish-refused"],
)
def test_a_stop_after_a_delivered_refusal_is_not_nudged(tmp_path, key):
    import time

    from outerloop.inbox import Message, append

    # Every refusal-prefixed receipt counts as a delivered refusal (the kernel
    # writes a different prefix per subsystem).
    inbox = run_dir(tmp_path)
    inbox.mkdir(exist_ok=True)
    append(inbox, Message(0, "note", "kernel", "", time.time(), key + "x", {"text": "refused"}))
    result, harness, _ = run_climb(tmp_path, [], launcher=_fake_launcher([]))
    assert len(harness.calls) == 1
    assert result.outcome == "no-improvement"


def test_a_refusal_from_an_earlier_leg_does_not_disable_the_nudge(tmp_path):
    import time

    from outerloop.inbox import Message, append
    from outerloop.orchestrator import SILENT_STOP_RESUMES

    inbox = run_dir(tmp_path)
    inbox.mkdir(exist_ok=True)
    note = {"text": "Refused: out-of-scope", "quoted_text": "out-of-scope paths: x"}
    append(inbox, Message(0, "note", "kernel", "", time.time(), "refusal:old", note))
    # the refusal was delivered on an earlier leg: this leg starts past it
    result, harness, _ = run_climb(tmp_path, [], launcher=_fake_launcher([]), inbox_seq=1)
    assert len(harness.calls) == 1 + SILENT_STOP_RESUMES
    assert result.outcome == "no-improvement"
