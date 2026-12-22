"""The tick's fail-safe sweep, scenario by scenario (fake Slurm, fake wakes)."""

from __future__ import annotations

import json
import subprocess
from dataclasses import dataclass, field, replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from fakes import RecordingDispatcher
from outerloop.compute import CommandResult, Compute, SlurmCompute
from outerloop.github import GitHubClient
from outerloop.runstate import (
    ENDED,
    PARKED,
    STUCK,
    RunRecord,
    acquire_lease,
    load_record,
    read_lease,
    save_record,
)
from outerloop.tick import (
    DEFAULT_MIN_TICK_S,
    PAUSE_SENTINEL,
    WORK_MARKER_NAME,
    _mark_worked,
    mark_tick_complete,
    tick,
    write_heartbeat,
)

NOW = 1_000_000.0
GRACE = 900.0
TTL = 4500.0


@pytest.fixture(autouse=True)
def author_credential(tmp_path, monkeypatch):
    """Panel preflight compares credentials with the effective author key."""
    key = tmp_path / "author-key"
    key.write_text("distinct-author-credential")
    key.chmod(0o600)
    monkeypatch.setenv("OUTERLOOP_CLAUDE_KEY_FILE", str(key))
    return key


@dataclass
class FakeSlurm:
    """status() by job id; '!' prefix means the query itself fails."""

    states: dict[str, str] = field(default_factory=dict)
    cancelled: list[str] = field(default_factory=list)
    reasons: dict[str, str] = field(default_factory=dict)  # squeue %r by job id
    queue: list[dict[str, str]] = field(default_factory=list)  # squeue --me rows
    released: list[str] = field(default_factory=list)
    partitions: dict[str, str] = field(default_factory=dict)  # squeue %P by job id
    cancel_sticks: bool = True  # scancel moves the job to CANCELLED, like Slurm
    cancel_fails: bool = False  # scancel itself fails (slurmctld down)

    def _runner(self, argv, timeout_s):
        if argv[0] == "sacct":
            job_id = argv[argv.index("-j") + 1]
            state = self.states.get(job_id, "")
            if state == "!":
                return CommandResult(1, "", "slurmdbd down")
            return CommandResult(0, state + "\n" if state else "", "")
        if argv[0] == "scancel":
            if self.cancel_fails:
                return CommandResult(1, "", "slurmctld down")
            self.cancelled.append(argv[1])
            if self.cancel_sticks:
                self.states[argv[1]] = "CANCELLED"
            return CommandResult(0, "", "")
        if argv[0] == "scontrol" and argv[1] == "release":
            self.released.append(argv[2])
            return CommandResult(0, "", "")
        if argv[0] == "squeue":
            if "-j" in argv:
                jid = argv[argv.index("-j") + 1]
                table = self.partitions if "%P" in argv else self.reasons
                value = table.get(jid, "")
                if value == "!":
                    return CommandResult(1, "", "squeue down")
                return CommandResult(0, value + "\n" if value else "", "")
            if "--me" in argv and "-o" in argv:
                from outerloop.compute import QUEUE_FIELDS

                lines = ["|".join(r.get(f, "") for f in QUEUE_FIELDS) for r in self.queue]
                return CommandResult(0, "\n".join(lines) + ("\n" if lines else ""), "")
            return CommandResult(0, "", "")  # no live jobs
        raise AssertionError(f"unexpected command {argv}")

    def compute(self) -> SlurmCompute:
        return SlurmCompute(runner=self._runner)


def waiting_run(root: Path, run_id: str = "r1", **overrides) -> RunRecord:
    base = dict(
        run_id=run_id,
        target="org/repo",
        task_title="t",
        state=PARKED,
        experiment_job_id="100",
        deadline=NOW + 10_000,
        # default: the sweep already saw the experiment terminal, grace passed
        terminal_seen=NOW - GRACE - 1,
    )
    record = RunRecord(**{**base, **overrides})
    save_record(root, record, now=NOW - GRACE - 1)
    return record


def run_tick(
    root: Path,
    slurm: FakeSlurm,
    dispatcher=None,
    now: float = NOW,
    min_tick_s: float = DEFAULT_MIN_TICK_S,
):
    dispatcher = dispatcher if dispatcher is not None else RecordingDispatcher()
    report = tick(root, slurm.compute(), dispatcher, now=now, min_tick_s=min_tick_s)
    # mirror main(): the caller stamps the coalesce marker at completion
    mark_tick_complete(root, report, now)
    return report, dispatcher


def woke(dispatcher) -> list[str]:
    """Run ids the dispatcher was asked to wake; the reason is not the subject."""
    return [run_id for run_id, _reason in dispatcher.dispatched]


def test_pause_sentinel_noops_but_heartbeats(tmp_path: Path) -> None:
    (tmp_path / PAUSE_SENTINEL).touch()
    waiting_run(tmp_path)
    report, dispatcher = run_tick(tmp_path, FakeSlurm(states={"100": "COMPLETED"}))
    assert report.paused
    assert dispatcher.dispatched == []
    assert (tmp_path / "heartbeat.json").exists()


def test_coalesce_skips_a_pileup_below_the_window_but_feeds_the_watchdog(tmp_path: Path) -> None:
    slurm = FakeSlurm(states={})
    # a completed tick 60s ago -> the next tick is a pile-up (< 10-min window)
    _mark_worked(tmp_path, NOW - 60)
    # seed a STALE heartbeat so the assertion below proves the COALESCED tick
    # refreshed it (not just that some earlier tick did)
    write_heartbeat(tmp_path, NOW - 9999)
    report, _ = run_tick(tmp_path, slurm)
    assert report.coalesced and not report.paused
    # the coalesced tick advanced the heartbeat NOW-9999 -> NOW: watchdog fed
    assert json.loads((tmp_path / "heartbeat.json").read_text())["ts"] == NOW
    # a completed tick 30 min ago (>= window) -> proceeds normally
    _mark_worked(tmp_path, NOW - 1800)
    report, _ = run_tick(tmp_path, slurm)
    assert not report.coalesced
    # a marker dated in the FUTURE (clock skew) -> never coalesce, always proceed
    _mark_worked(tmp_path, NOW + 5000)
    report, _ = run_tick(tmp_path, slurm)
    assert not report.coalesced


def test_a_crashed_tick_does_not_suppress_the_recovery_tick(tmp_path: Path) -> None:
    # the coalesce guard keys on WORK COMPLETION, not tick start: a tick that
    # crashed mid-work leaves a fresh heartbeat but NO work marker, so the next
    # tick must still run (recovery), not coalesce on the crashed tick's start.
    write_heartbeat(tmp_path, NOW - 5)  # crashed tick started 5s ago (very recent)
    # (no work marker — the crashed tick never reached its end)
    report, _ = run_tick(tmp_path, FakeSlurm(states={}))
    assert not report.coalesced  # recovery proceeds despite the fresh heartbeat
    assert (tmp_path / WORK_MARKER_NAME).exists()  # and this tick stamped the marker


def test_coalesce_is_disablable_and_pause_takes_precedence(tmp_path: Path) -> None:
    slurm = FakeSlurm(states={})
    # min_tick_s=0 disables coalescing even right after a completed tick
    _mark_worked(tmp_path, NOW - 1)
    report = tick(tmp_path, slurm.compute(), RecordingDispatcher(), now=NOW, min_tick_s=0)
    assert not report.coalesced
    # PAUSE wins over coalesce (paused reported, not coalesced)
    (tmp_path / PAUSE_SENTINEL).touch()
    _mark_worked(tmp_path, NOW - 1)
    report = tick(tmp_path, slurm.compute(), RecordingDispatcher(), now=NOW)
    assert report.paused and not report.coalesced


def test_mark_tick_complete_stamps_only_a_worked_tick_at_completion_time(tmp_path: Path) -> None:
    from outerloop.tick import TickReport, _last_worked_ts

    # a worked tick stamps the marker at the COMPLETION time the caller passes
    # (not the start-of-tick `now`) — so a long tick leaves a fresh marker
    mark_tick_complete(tmp_path, TickReport(), NOW + 999)
    assert _last_worked_ts(tmp_path) == NOW + 999
    # a paused or coalesced tick did no work -> marker left untouched
    mark_tick_complete(tmp_path, TickReport(paused=True), NOW + 5000)
    mark_tick_complete(tmp_path, TickReport(coalesced=True), NOW + 6000)
    assert _last_worked_ts(tmp_path) == NOW + 999


def test_last_worked_ts_survives_a_corrupt_marker(tmp_path: Path) -> None:
    from outerloop.tick import _last_worked_ts

    marker = tmp_path / WORK_MARKER_NAME
    for bad in (
        '{"ts": 1e400}',  # parses to inf
        '{"ts": ' + "9" * 400 + "}",  # huge int -> float() OverflowError
        '{"ts": true}',  # bool (int subclass) must not count
        '{"ts": "x"}',  # wrong type
        "not json",  # unparseable
        "[]",  # not a dict
        "[" * 6000 + "]" * 6000,  # deeply nested -> RecursionError
    ):
        marker.write_text(bad)
        assert _last_worked_ts(tmp_path) is None  # None, never a crash
    _mark_worked(tmp_path, NOW)  # a normal marker still reads back
    assert _last_worked_ts(tmp_path) == NOW


def test_coalesce_window_knobs_parse_clamp_and_scale_with_cadence(monkeypatch) -> None:
    from outerloop.tick import _default_min_tick_s, _min_tick_s_from_env

    # default cadence (30 min) -> safe ceiling = half-cadence = 15 min = 900s
    monkeypatch.delenv("OUTERLOOP_CADENCE_MIN", raising=False)
    monkeypatch.delenv("OUTERLOOP_MIN_TICK_MINUTES", raising=False)
    assert _min_tick_s_from_env() == DEFAULT_MIN_TICK_S  # unset -> default (10 min < ceiling)
    monkeypatch.setenv("OUTERLOOP_MIN_TICK_MINUTES", "5")
    assert _min_tick_s_from_env() == 300.0
    monkeypatch.setenv("OUTERLOOP_MIN_TICK_MINUTES", "0")
    assert _min_tick_s_from_env() == 0.0  # disables
    for bad in ("inf", "nan", "-inf", "abc"):  # non-finite / non-numeric -> default
        monkeypatch.setenv("OUTERLOOP_MIN_TICK_MINUTES", bad)
        assert _min_tick_s_from_env() == DEFAULT_MIN_TICK_S
    # a window at/above half the cadence is clamped so normal ticks aren't coalesced
    monkeypatch.setenv("OUTERLOOP_MIN_TICK_MINUTES", "9999")
    assert _min_tick_s_from_env() == 900.0  # clamped to the 15-min ceiling
    monkeypatch.setenv("OUTERLOOP_MIN_TICK_MINUTES", "25")  # > 15 (half of 30-min cadence)
    assert _min_tick_s_from_env() == 900.0
    monkeypatch.setenv("OUTERLOOP_CADENCE_MIN", "10")  # ceiling tracks the cadence
    assert _min_tick_s_from_env() == 300.0  # clamped to half of 10 min = 5 min

    # the unset MIN_TICK path derives its window from the cadence
    monkeypatch.delenv("OUTERLOOP_MIN_TICK_MINUTES", raising=False)
    # no cadence set -> assume 30-min cadence -> min(10, 15) = 10 min
    monkeypatch.delenv("OUTERLOOP_CADENCE_MIN", raising=False)
    assert _default_min_tick_s() == DEFAULT_MIN_TICK_S
    # a SHORT cadence scales the window down (half-cadence), so the default can't
    # swallow every on-cadence tick
    monkeypatch.setenv("OUTERLOOP_CADENCE_MIN", "6")
    assert _default_min_tick_s() == 180.0  # 6-min cadence -> 3-min window
    # a long cadence stays capped at the ceiling
    monkeypatch.setenv("OUTERLOOP_CADENCE_MIN", "120")
    assert _default_min_tick_s() == DEFAULT_MIN_TICK_S
    # garbage cadence -> 30-min fallback -> 10 min
    monkeypatch.setenv("OUTERLOOP_CADENCE_MIN", "abc")
    assert _default_min_tick_s() == DEFAULT_MIN_TICK_S
    # and the unset MIN_TICK path uses this cadence-aware default
    monkeypatch.setenv("OUTERLOOP_CADENCE_MIN", "6")
    assert _min_tick_s_from_env() == 180.0


def test_terminal_experiment_past_grace_gets_backup_wake(tmp_path: Path) -> None:
    waiting_run(tmp_path)
    report, dispatcher = run_tick(tmp_path, FakeSlurm(states={"100": "FAILED"}))
    assert report.woken == (("r1", "FAILED"),)
    assert woke(dispatcher) == ["r1"]
    # sync dispatch → lease released afterward
    assert read_lease(tmp_path, "r1") is None
    assert load_record(tmp_path, "r1").wake_attempts == 1


def test_blind_park_with_no_job_id_wakes_on_its_deadline(tmp_path: Path) -> None:
    # a park the measurer could not attach a job id to (Slurm was blind) still
    # hibernated with a deadline — the deadline floor is its ONLY wake.
    waiting_run(tmp_path, experiment_job_id="", deadline=NOW - 1)
    _, dispatcher = run_tick(tmp_path, FakeSlurm(states={}))
    assert dispatcher.dispatched == [("r1", "blind park past deadline")]


def test_blind_park_before_its_deadline_is_left_alone(tmp_path: Path) -> None:
    waiting_run(tmp_path, experiment_job_id="", deadline=NOW + 10_000)
    _, dispatcher = run_tick(tmp_path, FakeSlurm(states={}))
    assert dispatcher.dispatched == []


def test_multi_job_park_follows_every_afterany_job(tmp_path: Path) -> None:
    """A multi-job park (candidate + siblings, several author launches)
    records no single experiment_job_id — the sweep polls every id in the
    stage's afterany string instead of riding the deadline floor for hours
    (observed live 2026-08-25)."""
    stage = {"afterany": "afterany:200:201", "phase": "candidate"}
    waiting_run(tmp_path, experiment_job_id="", stage=stage)
    report, _ = run_tick(tmp_path, FakeSlurm(states={"200": "COMPLETED", "201": "COMPLETED"}))
    assert report.woken == (("r1", "COMPLETED"),)

    # not all done: no wake, and the grace clock must NOT start on a partial finish
    partial = tmp_path / "partial"
    waiting_run(partial, experiment_job_id="", terminal_seen=0.0, stage=stage)
    _, dispatcher = run_tick(partial, FakeSlurm(states={"200": "COMPLETED", "201": "RUNNING"}))
    assert woke(dispatcher) == []
    assert load_record(partial, "r1").terminal_seen == 0.0


def test_terminal_grace_starts_at_first_sighting(tmp_path: Path) -> None:
    """Grace runs from when the sweep FIRST saw the experiment terminal — a
    24h experiment must not be woken by the backup the instant it completes
    (the afterany job owns the fresh case)."""
    # seen moments ago: still inside the grace window
    waiting_run(tmp_path, terminal_seen=NOW - 10)
    report, dispatcher = run_tick(tmp_path, FakeSlurm(states={"100": "COMPLETED"}))
    assert report.woken == () and woke(dispatcher) == []

    # first sighting stamps the clock; no wake and no attempt spent
    root = tmp_path / "fresh"
    waiting_run(root, terminal_seen=0.0)
    _report, dispatcher = run_tick(root, FakeSlurm(states={"100": "COMPLETED"}))
    assert woke(dispatcher) == []
    assert load_record(root, "r1").terminal_seen == NOW
    assert load_record(root, "r1").wake_attempts == 0
    # next tick, grace elapsed → wake
    report2, _dispatcher2 = run_tick(
        root, FakeSlurm(states={"100": "COMPLETED"}), now=NOW + GRACE + 1
    )
    assert report2.woken == (("r1", "COMPLETED"),)


def test_dry_run_reports_without_any_writes(tmp_path: Path) -> None:
    """python -m outerloop.tick runs exactly this until phase 5: a healthy
    completed run must survive any number of dry ticks unchanged."""
    from fakes import RecordingDispatcher as RD
    from outerloop.tick import tick as tick_fn

    waiting_run(tmp_path)
    slurm = FakeSlurm(states={"100": "COMPLETED"})
    dispatcher = RD()
    for i in range(5):
        # min_tick_s=0: this test exercises dry-run idempotency across repeated
        # sweeps, not the coalesce guard (which would skip these 60s-apart ticks)
        report = tick_fn(
            tmp_path, slurm.compute(), dispatcher, now=NOW + i * 60, dry_run=True, min_tick_s=0
        )
        assert report.woken == (("r1", "COMPLETED"),)
    after = load_record(tmp_path, "r1")
    assert after.wake_attempts == 0
    assert after.state == PARKED
    assert dispatcher.dispatched == []
    assert read_lease(tmp_path, "r1") is None


def test_live_lease_blocks_the_sweep(tmp_path: Path) -> None:
    waiting_run(tmp_path)
    acquire_lease(tmp_path, "r1", "wake-job:55", "55", now=NOW - 60)
    report, dispatcher = run_tick(tmp_path, FakeSlurm(states={"100": "COMPLETED", "55": "RUNNING"}))
    assert dispatcher.dispatched == []
    assert report.reaped_leases == ()


def test_dead_holder_lease_is_reaped_then_next_tick_wakes(tmp_path: Path) -> None:
    waiting_run(tmp_path)
    acquire_lease(tmp_path, "r1", "wake-job:55", "55", now=NOW - 60)
    slurm = FakeSlurm(states={"100": "COMPLETED", "55": "FAILED"})
    report, dispatcher = run_tick(tmp_path, slurm)
    assert report.reaped_leases == ("r1",)
    # the same sweep pass continues after reaping — wake delivered
    assert woke(dispatcher) == ["r1"]


def test_query_failure_defers_never_concludes(tmp_path: Path) -> None:
    waiting_run(tmp_path, deadline=NOW - 1)  # even past deadline!
    report, dispatcher = run_tick(tmp_path, FakeSlurm(states={"100": "!"}))
    assert report.deferred == ("r1",)
    assert dispatcher.dispatched == []
    assert load_record(tmp_path, "r1").state == PARKED


def test_deadline_decides_which_experiment_states_wake(tmp_path: Path) -> None:
    # before the deadline every live state is left alone (empty sacct is lag)
    waiting_run(tmp_path, "r-run", experiment_job_id="100", deadline=NOW + 10_000)
    waiting_run(tmp_path, "r-pend-wait", experiment_job_id="101", deadline=NOW + 10_000)
    waiting_run(tmp_path, "r-gone-wait", experiment_job_id="102", deadline=NOW + 10_000)
    early = FakeSlurm(states={"100": "RUNNING", "101": "PENDING"})
    report, dispatcher = run_tick(tmp_path, early)
    assert woke(dispatcher) == [] and report.woken == () and early.cancelled == []

    # past the deadline: gone wakes as vanished, pending is cancelled and woken
    root = tmp_path / "due"
    waiting_run(root, "r-gone", experiment_job_id="200", deadline=NOW - 1)
    waiting_run(root, "r-pend", experiment_job_id="201", deadline=NOW - 1)
    waiting_run(root, "r-run2", experiment_job_id="202", deadline=NOW - 1)
    slurm = FakeSlurm(states={"201": "PENDING", "202": "RUNNING"})
    report, dispatcher = run_tick(root, slurm)
    assert slurm.cancelled == ["201"]
    assert set(report.woken) == {("r-gone", "vanished"), ("r-pend", "unschedulable")}
    assert set(woke(dispatcher)) == {"r-gone", "r-pend"}
    assert load_record(root, "r-run2").state == PARKED


def test_pending_past_deadline_on_a_queue_wait_extends_instead(tmp_path: Path) -> None:
    """A launch pending on a busy queue or on the account's own GPU cap is a
    wait, not an unschedulable job: no cancel, no wake, the deadline moves out
    by one slack window (observed 2026-09-06: four launches on QOSMaxGRESPerUser)."""
    from outerloop.tick import BLIND_PARK_SLACK_MIN

    # one wait and one never reason: the reason strings only branch through
    # is_queue_wait, classified exhaustively in test_is_queue_wait_classifies
    for reason, waits in (("QOSMaxGRESPerUser", True), ("DependencyNeverSatisfied", False)):
        root = tmp_path / reason  # one root per case: ticks on one root coalesce
        waiting_run(root, deadline=NOW - 1)
        slurm = FakeSlurm(states={"100": "PENDING"}, reasons={"100": reason})
        report, dispatcher = run_tick(root, slurm)
        if waits:
            assert slurm.cancelled == [], reason
            assert report.woken == () and dispatcher.dispatched == [], reason
            assert load_record(root, "r1").deadline == NOW + BLIND_PARK_SLACK_MIN * 60, reason
        else:
            assert slurm.cancelled == ["100"], reason
            assert report.woken == (("r1", "unschedulable"),), reason


def test_pending_past_deadline_reason_query_failure_defers(tmp_path: Path) -> None:
    """squeue failing on the reason is 'Slurm unknown': neither cancel nor wake."""
    waiting_run(tmp_path, deadline=NOW - 1)
    slurm = FakeSlurm(states={"100": "PENDING"}, reasons={"100": "!"})
    report, _dispatcher = run_tick(tmp_path, slurm)
    assert slurm.cancelled == [] and report.woken == ()
    assert report.deferred == ("r1",)


def test_is_queue_wait_classifies_slurm_reasons() -> None:
    from outerloop.tick import is_queue_wait

    waits = [
        "Priority",
        "Resources",
        "Dependency",
        "QOSMaxGRESPerUser",
        "QOSMaxJobsPerUserLimit",
        "AssocGrpGRES",
        "QOSGrpCpuLimit",
        "ReqNodeNotAvail, UnavailableNodes:gpu-01",
        "JobHeldUser",  # a held job is waiting too, not unschedulable
    ]
    nevers = [
        "",
        "DependencyNeverSatisfied",
        "QOSMaxWallDurationPerJobLimit",
        "QOSMaxGRESPerJob",
        "InvalidAccount",
        "InvalidQOS",
        "PartitionDown",
        "JobHeldAdmin",
        "BadConstraints",
    ]
    assert [r for r in waits if not is_queue_wait(r)] == []
    assert [r for r in nevers if is_queue_wait(r)] == []


def test_jobless_capacity_wait_wakes_at_deadline(tmp_path):
    from outerloop.attempt import _park_run
    from outerloop.harness import SessionResult
    from outerloop.inbox import Message, append
    from outerloop.orchestrator import RunParked
    from outerloop.syscall import SyscallRequest

    parked = RunParked(
        phase="author-sleep",
        afterany="",
        base_sha="base",
        seed=1,
        suite_seed=1,
        candidate_sha="candidate",
        session=SessionResult("end_turn", False, 1.0, 1, "same-session", "", ""),
        syscall=SyscallRequest(launches=()),
        capacity_wait=True,
        launches_used=1,
        sleeps_used=2,
        gpu_hours_used=0.25,
    )
    # old records have no capacity_wait marker; the jobless deadline still works
    for legacy in (False, True):
        root = tmp_path / ("legacy" if legacy else "current")
        record = waiting_run(root)
        append(
            root / "runs" / record.run_id,
            Message(
                0,
                "note",
                "kernel",
                "",
                NOW,
                "capacity",
                {"text": "Capacity may now be free; retry.", "context_only": True},
            ),
        )
        for cycle in range(5):
            now = NOW + cycle * 100
            _park_run(root, record, parked, "ref", 1, now, keep_wake_attempts=True)
            saved = load_record(root, record.run_id)
            assert saved.wake_attempts == 0 and saved.deadline == now + 60
            assert saved.resume_session_id == "same-session"
            if legacy:
                stage = dict(saved.stage)
                del stage["capacity_wait"]
                save_record(root, replace(saved, stage=stage), now)
            early, _ = run_tick(root, FakeSlurm(), now=now + 59, min_tick_s=0)
            assert not early.woken and not early.stuck
            due, _ = run_tick(root, FakeSlurm(), now=now + 61, min_tick_s=0)
            assert due.woken == ((record.run_id, "deadline"),) and not due.stuck
            record = load_record(root, record.run_id)
            assert record.state == PARKED and record.wake_attempts == 1


def test_attempts_exhausted_becomes_stuck(tmp_path: Path) -> None:
    waiting_run(tmp_path, wake_attempts=3)
    report, dispatcher = run_tick(tmp_path, FakeSlurm(states={"100": "COMPLETED"}))
    assert report.stuck == ("r1",)
    assert dispatcher.dispatched == []
    ended = load_record(tmp_path, "r1")
    assert ended.state == ENDED
    assert ended.ending == STUCK


def test_live_lease_defers_even_the_stuck_verdict(tmp_path: Path) -> None:
    """Attempt 3's wake session may be the one that succeeds — a run with a
    LIVE lease must not be truncated to stuck underneath it."""
    waiting_run(tmp_path, wake_attempts=3)
    acquire_lease(tmp_path, "r1", "wake-job:55", "55", now=NOW - 60)
    report, _dispatcher = run_tick(
        tmp_path, FakeSlurm(states={"100": "COMPLETED", "55": "RUNNING"})
    )
    assert report.stuck == ()
    assert load_record(tmp_path, "r1").state == PARKED


def test_tick_held_lease_reaped_by_ttl_alone(tmp_path: Path) -> None:
    """A crashed tick's lease has no holder job id — only the TTL can free
    it. This is the sole escape path; a regression here strands runs."""
    waiting_run(tmp_path)
    acquire_lease(tmp_path, "r1", "tick:dead-host:1", "", now=NOW - TTL - 1)
    report, dispatcher = run_tick(tmp_path, FakeSlurm(states={"100": "COMPLETED"}))
    assert report.reaped_leases == ("r1",)
    assert woke(dispatcher) == ["r1"]


def test_corrupt_empty_lease_is_reaped_via_mtime(tmp_path: Path) -> None:
    """A crash between lease create and write must not strand the run."""
    import os as _os

    waiting_run(tmp_path)
    lease_path = tmp_path / "runs" / "r1" / "lease.json"
    lease_path.touch()  # empty: unreadable as JSON
    old = NOW - TTL - 100
    _os.utime(lease_path, (old, old))
    report, dispatcher = run_tick(tmp_path, FakeSlurm(states={"100": "COMPLETED"}))
    assert report.reaped_leases == ("r1",)
    assert woke(dispatcher) == ["r1"]


def test_legacy_zero_deadline_still_wakes_gone_runs(tmp_path: Path) -> None:
    """save_record forbids new waiting runs without a deadline, but a legacy
    record must not be immortal: GONE wakes anyway (safe), PENDING does not
    get cancelled (destructive)."""
    import json as _json

    directory = tmp_path / "runs" / "legacy"
    directory.mkdir(parents=True)
    record = dict(
        run_id="legacy",
        target="o/r",
        task_title="t",
        state=PARKED,
        agent_id="a",
        experiment_job_id="100",
        resume_session_id="",
        wake_attempts=0,
        deadline=0.0,
        terminal_seen=0.0,
        ending="",
        ending_note="",
        created=NOW - 5000,
        updated=NOW - 5000,
    )
    (directory / "state.json").write_text(_json.dumps(record))
    # min_tick_s=0: this test exercises the sweep twice, not the coalesce guard
    report, _ = run_tick(tmp_path, FakeSlurm(states={}), min_tick_s=0)  # GONE
    assert report.woken == (("legacy", "vanished"),)

    (directory / "state.json").write_text(_json.dumps(record))
    slurm = FakeSlurm(states={"100": "PENDING"})
    _report2, _ = run_tick(tmp_path, slurm, min_tick_s=0)
    assert slurm.cancelled == []  # healthy pending job never cancelled


def test_dispatch_exception_releases_lease_and_counts_attempt(tmp_path: Path) -> None:
    waiting_run(tmp_path)

    class ExplodingDispatcher:
        def dispatch(self, record, reason):
            raise RuntimeError("boom")

    report, _ = run_tick(tmp_path, FakeSlurm(states={"100": "COMPLETED"}), ExplodingDispatcher())
    assert report.woken == ()
    assert read_lease(tmp_path, "r1") is None  # released, not stranded
    assert load_record(tmp_path, "r1").wake_attempts == 1  # counts toward stuck


def test_async_dispatch_hands_the_lease_and_keeps_the_wake_idempotent(
    tmp_path: Path,
) -> None:
    """The lease is exactly what makes the backup layer idempotent."""
    waiting_run(tmp_path)
    slurm = FakeSlurm(states={"100": "COMPLETED", "777": "RUNNING"})
    dispatcher = RecordingDispatcher(holder_job_id="777")
    # min_tick_s=0: both sweeps must run — the lease (not coalescing) is what
    # makes the second wake idempotent, which is exactly what this asserts
    report, _ = run_tick(tmp_path, slurm, dispatcher, min_tick_s=0)
    assert report.woken == (("r1", "COMPLETED"),)
    lease = read_lease(tmp_path, "r1")
    assert lease is not None and lease.holder_job_id == "777"
    run_tick(tmp_path, slurm, dispatcher, now=NOW + 60, min_tick_s=0)
    assert len(dispatcher.dispatched) == 1


def test_ended_and_non_waiting_runs_are_ignored(tmp_path: Path) -> None:
    waiting_run(tmp_path, run_id="active", state="running")
    save_record(
        tmp_path,
        RunRecord(run_id="done", target="o/r", task_title="t", state=ENDED, ending="merged"),
        now=NOW - 5000,
    )
    report, dispatcher = run_tick(tmp_path, FakeSlurm())
    assert report.swept == 0
    assert dispatcher.dispatched == []


def test_heartbeat_written_every_tick(tmp_path: Path) -> None:
    run_tick(tmp_path, FakeSlurm())
    import json

    beat = json.loads((tmp_path / "heartbeat.json").read_text())
    assert beat["ts"] == NOW
    assert "host" in beat


def test_one_bad_record_does_not_blind_the_sweep(tmp_path: Path) -> None:
    """Per-record isolation: a record that makes processing raise must not
    stop the remaining runs from being swept."""
    import json as _json

    # legacy zero-deadline record whose experiment is TERMINAL: the sighting
    # save would raise without the repair; either way the sweep must go on
    directory = tmp_path / "runs" / "a-bad"
    directory.mkdir(parents=True)
    record = dict(
        run_id="a-bad",
        target="o/r",
        task_title="t",
        state=PARKED,
        agent_id="a",
        experiment_job_id="200",
        resume_session_id="",
        wake_attempts=0,
        deadline=0.0,
        terminal_seen=0.0,
        ending="",
        ending_note="",
        created=NOW - 5000,
        updated=NOW - 5000,
    )
    (directory / "state.json").write_text(_json.dumps(record))
    waiting_run(tmp_path, run_id="z-good")
    slurm = FakeSlurm(states={"200": "COMPLETED", "100": "COMPLETED"})
    report, _dispatcher = run_tick(tmp_path, slurm)
    assert ("z-good", "COMPLETED") in report.woken  # the good run was served


def test_legacy_terminal_record_gets_deadline_repaired_on_sighting(tmp_path: Path) -> None:
    import json as _json

    directory = tmp_path / "runs" / "legacy2"
    directory.mkdir(parents=True)
    record = dict(
        run_id="legacy2",
        target="o/r",
        task_title="t",
        state=PARKED,
        agent_id="a",
        experiment_job_id="300",
        resume_session_id="",
        wake_attempts=0,
        deadline=0.0,
        terminal_seen=0.0,
        ending="",
        ending_note="",
        created=NOW - 5000,
        updated=NOW - 5000,
    )
    (directory / "state.json").write_text(_json.dumps(record))
    run_tick(tmp_path, FakeSlurm(states={"300": "FAILED"}))
    repaired = load_record(tmp_path, "legacy2")
    assert repaired.terminal_seen == NOW
    assert repaired.deadline > 0


def test_cli_grace_flag_reaches_the_sweep(tmp_path: Path, monkeypatch) -> None:
    """--grace-s must actually change sweep behavior (was parsed-but-ignored)."""
    import sys

    import outerloop.tick as tick_mod

    waiting_run(tmp_path, terminal_seen=NOW - 5)  # 5s since sighting
    captured: dict = {}

    real_tick = tick_mod.tick

    def spy(root, compute, dispatcher, now, grace_s=0, lease_ttl_s=0, dry_run=False, **kw):
        captured["grace_s"] = grace_s
        return real_tick(root, compute, dispatcher, now, grace_s, lease_ttl_s, dry_run)

    monkeypatch.setattr(tick_mod, "tick", spy)
    monkeypatch.setattr(tick_mod, "compute_from_env", lambda: FakeSlurm(states={}).compute())
    monkeypatch.setattr(sys, "argv", ["tick", "--root", str(tmp_path), "--grace-s", "1"])
    assert tick_mod.main() == 0
    assert captured["grace_s"] == 1.0


def _self_contract():
    from outerloop.contract import load_contract

    return load_contract(
        """
benchmarks:
  - {name: tsp, command: c, metric: m, direction: min}
  - {name: denoise, command: c, metric: m, direction: min}
  - {name: reach, command: c, metric: m, direction: max}
budgets: {gpu_hours_per_run: 1, runs_per_week: 3}
scope: {allowed: [src/]}
roadmap: docs/roadmap.md
""",
        "org/pilot",
    )


def _panel_key(root: Path, name: str = "vkey") -> Path:
    """A usable 0600 panel key, as the preflight demands."""
    key = root / name
    key.write_text("k")
    key.chmod(0o600)
    return key


def _run(run_id, benchmark, created, state=ENDED, ending="negative-result", target="org/pilot"):
    return RunRecord(
        run_id=run_id,
        target=target,
        task_title="t",
        benchmark=benchmark,
        state=state,
        ending=ending if state == ENDED else "",
        created=created,
        updated=created,
    )


def test_self_initiated_selection_rules() -> None:
    from outerloop.tick import STRANDED_RUNNING_S, pick_self_initiated

    contract = _self_contract()
    pick = lambda records, **kw: pick_self_initiated(records, contract, "org/pilot", now=NOW, **kw)

    # empty history -> alphabetically-first untouched benchmark
    assert pick([]) == "denoise"
    # an ACTIVE run serializes: nothing new
    assert pick([_run("a", "tsp", NOW - 100, state="running", ending="")]) is None
    # cooldown: recently-attempted benchmarks skipped, oldest eligible picked
    records = [
        _run("a", "denoise", NOW - 60),
        _run("b", "reach", NOW - 8 * 3600),
    ]
    assert pick(records) == "tsp"
    # weekly budget: 3 runs in the window -> None
    records = [_run(f"r{i}", "tsp", NOW - i * 3600) for i in range(3)]
    assert pick(records) is None
    # a pending attempt that died pre-record still counts toward cooldown
    assert pick([], dead_attempts={"denoise": NOW - 60}) == "reach"
    # another target's active run + full budget: neither blocks org/pilot
    other = [_run(f"o{i}", "tsp", NOW - i * 60, target="org/other") for i in range(3)]
    other.append(_run("oa", "tsp", NOW - 30, state="running", ending="", target="org/other"))
    assert pick(other) == "denoise"
    # while org/other itself is both serialized and over budget
    assert pick_self_initiated(other, contract, "org/other", now=NOW) is None
    # a crashed climb job's record stops counting as active after the stranded
    # window, but its benchmark keeps its cooldown slot: another one is picked
    dead = _run("d", "tsp", NOW - STRANDED_RUNNING_S - 3600, state="running", ending="")
    assert pick([dead]) == "denoise"


def test_self_initiated_pending_marker_blocks_duplicates(tmp_path: Path) -> None:
    from outerloop.tick import (
        ServiceSpec,
        list_pendings,
        service_self_initiated,
    )

    contract = _self_contract()
    panel_key = _panel_key(tmp_path, "verifier_key")
    spec = ServiceSpec(
        qos="priority",
        target="org/pilot",
        account="acct",
        partition="part",
        run_root=tmp_path,
        image="img.sif",
        home=tmp_path,
        bot_login="bot",
        panel_key_file=str(panel_key),
    )
    submitted: list[str] = []

    def runner(argv, timeout_s):
        if argv[0] == "sbatch":
            assert "--qos=priority" in argv
            submitted.append(" ".join(argv))
            return CommandResult(0, "123\n", "")
        return CommandResult(0, "RUNNING\n", "")  # sacct liveness probe

    compute = SlurmCompute(runner=runner)
    out = service_self_initiated(tmp_path, compute, spec, contract, NOW)
    assert out == ("denoise", "123")
    marker = dict(list_pendings(tmp_path, "org/pilot")).get("agent-01")
    assert marker is not None and marker["benchmark"] == "denoise"
    # next tick, record not yet written, job alive -> NO duplicate submit
    assert service_self_initiated(tmp_path, compute, spec, contract, NOW + 1800) is None
    assert len(submitted) == 1
    # once the climb writes its run record, the marker clears and the
    # active-run serialization (not the marker) is what blocks
    save_record(
        tmp_path,
        _run("r-live", "denoise", NOW + 1900, state="running", ending=""),
        now=NOW + 1900,
    )
    assert service_self_initiated(tmp_path, compute, spec, contract, NOW + 3600) is None
    assert list_pendings(tmp_path, "org/pilot") == []
    assert len(submitted) == 1


def test_disk_preflight_gates_launch_lanes(tmp_path: Path, monkeypatch) -> None:
    """A failed preflight turns every LAUNCH lane off for the tick (no
    follow-up submissions, no intake, no self-initiated) but the tick still
    heartbeats and reports why; the healthy path actually runs the lanes."""
    import json as _json

    from outerloop.tick import ServiceSpec, tick

    class G:
        def get_file_content(self, repo, path, ref):
            raise AssertionError("self-initiated must not even fetch the contract")

        def list_issues(self, *a, **k):
            raise AssertionError("intake must not scan issues")

    spec = ServiceSpec(
        target="org/pilot",
        account="a",
        partition="p",
        run_root=tmp_path,
        image="img.sif",
        home=tmp_path,
    )

    def unused_runner(argv, timeout_s):
        if argv[0] == "squeue":  # the flight reaper's liveness query
            return CommandResult(0, "", "")
        raise AssertionError("no slurm calls expected")

    report = tick(
        tmp_path,
        SlurmCompute(runner=unused_runner),
        RecordingDispatcher(),
        now=NOW,
        github=G(),
        service_spec=spec,
        min_free_bytes=2**62,  # no filesystem passes: forces the block
    )
    assert report.disk and any("BLOCKED" in w for w in report.disk)
    assert report.launch_blocked is True
    assert report.intake == ("", "") and report.self_initiated == ("", "")
    heartbeat = _json.loads((tmp_path / "heartbeat.json").read_text())
    assert heartbeat["disk"]["launch_ok"] is False

    # healthy path: the report fields are populated by the github branch, so
    # a real client shows both intake and self-initiated fetched the contract
    ok = tmp_path / "ok"
    ok.mkdir()
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: ok))
    fetched = []

    class HealthyG:
        def default_branch(self, repo):
            return "main"

        def secrets(self):
            return ()

        def get_file_content(self, repo, path, ref):
            fetched.append(repo)
            return None  # no contract: self-initiated stops AFTER the gate

    spec = ServiceSpec(
        target="org/pilot",
        account="a",
        partition="p",
        run_root=ok,
        image="img.sif",
        home=ok,
    )
    report = tick(
        ok,
        FakeSlurm().compute(),
        RecordingDispatcher(),
        now=NOW,
        github=HealthyG(),
        service_spec=spec,
        min_free_bytes=1,
    )
    assert fetched and set(fetched) == {"org/pilot"}  # the lanes RAN
    assert report.disk == () and report.launch_blocked is False


@pytest.mark.parametrize("dry_run", [False, True])
def test_hold_launches_preserves_servicing_and_resumes(tmp_path, monkeypatch, caplog, dry_run):
    import logging
    from unittest.mock import Mock

    import outerloop.tick as tick_mod

    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    contract = _self_contract()
    monkeypatch.setattr("outerloop.contract.load_contract", lambda *a: contract)
    monkeypatch.setattr(tick_mod, "contract_alarm", Mock())
    # the lanes are tried in order; only the first with work runs
    for lane in ("intake", "steward", "self_initiated"):
        root = tmp_path / lane
        root.mkdir()
        github = Mock()
        github.get_file_content.return_value = "contract"
        services = {}
        for name in (
            "service_syncs",
            "service_eval_cache",
            "service_research_log",
            "service_boards",
        ):
            services[name] = Mock()
            monkeypatch.setattr(tick_mod, name, services[name])
        lanes = {}
        for name in ("intake", "steward", "self_initiated"):
            lanes[name] = Mock(return_value=("work", "123") if name == lane else None)
            monkeypatch.setattr(tick_mod, "service_" + name, lanes[name])
        spec = tick_mod.ServiceSpec(
            target="org/pilot",
            account="a",
            partition="p",
            run_root=root,
            image="img.sif",
            home=tmp_path,
        )
        slurm = FakeSlurm(states={"77": "TIMEOUT", "100": "COMPLETED"})
        _running_run(root, "killed", job_id="77", age_s=3600)
        # First observation starts the killed-job grace period.
        tick(root, slurm.compute(), RecordingDispatcher(), now=NOW, min_free_bytes=1)
        waiting_run(root)
        sentinel = root / tick_mod.HOLD_LAUNCHES_SENTINEL
        sentinel.touch()
        dispatcher = RecordingDispatcher()

        def step(now, root=root, slurm=slurm, dispatcher=dispatcher, github=github, spec=spec):
            return tick(
                root,
                slurm.compute(),
                dispatcher,
                now=now,
                github=github,
                service_spec=spec,
                dry_run=dry_run,
                # deliberately inverted so the lane assertions below fail if the
                # lanes ever receive dry_run instead of service_dry_run
                service_dry_run=not dry_run,
                min_free_bytes=1,
                min_tick_s=0,
            )

        with caplog.at_level(logging.INFO):
            held = step(NOW + GRACE + 1)
            step(NOW + GRACE + 2)
        assert held.launch_blocked
        assert held.intake == held.steward == held.self_initiated == ("", "")
        assert all(mock.call_count == 0 for mock in lanes.values())
        assert held.running_ended == ("killed",)
        assert load_record(root, "killed").state == ENDED
        assert held.woken == (("r1", "COMPLETED"),)
        assert bool(dispatcher.dispatched) is not dry_run
        assert load_record(root, "r1").wake_attempts == (0 if dry_run else 2)
        assert caplog.messages.count(f"launches held: {sentinel}") == 2
        for name, mock in services.items():
            assert mock.call_count == (0 if name == "service_eval_cache" and dry_run else 2)
        assert github.get_file_content.call_count == 2

        sentinel.unlink()
        resumed = step(NOW + GRACE + 3)
        assert not resumed.launch_blocked
        assert getattr(resumed, lane) == ("work", "123")
        assert lanes[lane].call_args.kwargs["dry_run"] is (not dry_run)
        for name in ("intake", "steward", "self_initiated"):
            if name != lane:
                assert getattr(resumed, name) == ("", "")


def test_hold_launches_is_reported_without_services_and_when_coalesced(tmp_path, caplog):
    import logging

    from outerloop.tick import HOLD_LAUNCHES_SENTINEL

    # no services at all: the hold is still reported
    plain = tmp_path / "plain"
    plain.mkdir()
    (plain / HOLD_LAUNCHES_SENTINEL).touch()
    report = tick(plain, FakeSlurm().compute(), RecordingDispatcher(), NOW, min_free_bytes=1)
    assert report.launch_blocked

    # a coalesced tick still says why launches are held
    root = tmp_path / "coalesced"
    root.mkdir()
    sentinel = root / HOLD_LAUNCHES_SENTINEL
    sentinel.touch()
    slurm = FakeSlurm()
    run_tick(root, slurm, min_tick_s=0)  # stamps the work marker at NOW
    with caplog.at_level(logging.INFO):
        report = tick(
            root,
            slurm.compute(),
            RecordingDispatcher(),
            NOW + 1,
            min_free_bytes=1,
            min_tick_s=600,
        )
    assert report.coalesced and report.launch_blocked
    assert f"launches held: {sentinel}" in caplog.messages


def test_one_run_record_snapshot_per_tick(tmp_path: Path, monkeypatch) -> None:
    """The whole tick walks runs/ a fixed, small number of times, not once per
    service. Two snapshots (the read services share one, the board shares one,
    research_log reads fresh) plus the three mutation-phase reads that must stay
    fresh (sweep, cancel-on-end, the running sweep) = 6. Before this refactor the same
    tick read runs/ ~10-12 times."""
    import outerloop.climbboard as board_mod
    import outerloop.tick as tick_mod
    from outerloop.runstate import list_runs as real_list_runs

    calls = {"n": 0}

    def counting(root):
        calls["n"] += 1
        return real_list_runs(root)

    # both modules imported the name directly, so patch it in each namespace
    monkeypatch.setattr(tick_mod, "list_runs", counting)
    monkeypatch.setattr(board_mod, "list_runs", counting)

    spec = tick_mod.ServiceSpec(
        target="org/pilot",
        account="a",
        partition="p",
        run_root=tmp_path,
        image="img.sif",
        home=tmp_path,
    )

    class G:  # contract absent -> launch lanes sit out; the read services + board still run
        def get_file_content(self, repo, path, ref):
            return None

    tick_mod.tick(
        tmp_path,
        FakeSlurm().compute(),
        RecordingDispatcher(),
        now=NOW,
        github=G(),
        service_spec=spec,
        min_free_bytes=1,
    )
    # 3 mutation-phase reads (sweep, cancel_ended_launches, _sweep_running)
    # + 1 shared read-service snapshot + 1 fresh read in research_log (it
    # publishes terminal outcomes) + 1 shared board snapshot
    assert calls["n"] == 6


def test_launch_lanes_use_the_passed_snapshot_not_a_fresh_read(tmp_path, monkeypatch) -> None:
    """service_steward and service_self_initiated read the shared snapshot the
    tick hands them; given records they never walk runs/ themselves. Passing
    records=[] skips the fresh-read branch, so a 0 count proves the snapshot is
    used; a lane reverting to an unconditional list_runs would count 1 (terra:
    the whole-tick count test does not exercise these two lanes)."""
    import contextlib

    import outerloop.tick as tick_mod
    from outerloop.runstate import list_runs as real_list_runs

    calls = {"n": 0}

    def counting(root):
        calls["n"] += 1
        return real_list_runs(root)

    monkeypatch.setattr(tick_mod, "list_runs", counting)
    from outerloop.limits import effective_limits

    spec = tick_mod.ServiceSpec(
        target="org/pilot",
        account="a",
        partition="p",
        run_root=tmp_path,
        image="img.sif",
        home=tmp_path,
    )
    compute = FakeSlurm().compute()
    limits = effective_limits(None)
    invocations = [
        lambda: tick_mod.service_self_initiated(tmp_path, compute, spec, None, NOW, records=[]),
        lambda: tick_mod.service_steward(
            tmp_path, None, compute, spec, NOW, None, limits, records=[]
        ),
    ]
    for call in invocations:
        calls["n"] = 0
        with contextlib.suppress(Exception):
            call()
        assert calls["n"] == 0


def _running_run(root: Path, run_id: str, job_id: str = "", age_s: float = 0.0) -> None:
    from outerloop.runstate import RUNNING

    save_record(
        root,
        RunRecord(
            run_id=run_id,
            target="org/pilot",
            task_title="t",
            benchmark="tsp",
            state=RUNNING,
            run_job_id=job_id,
        ),
        now=NOW - age_s,
    )


def test_killed_climb_is_ended_after_first_seen_grace(tmp_path: Path) -> None:
    """Walltime/preemption/scancel leaves no exception to contain. Tick 1
    only STAMPS first-observed-terminal (during KillWait the job reports
    terminal while the SIGTERM containment may still be writing); the
    ending lands a full grace later, with a report."""
    _running_run(tmp_path, "r-killed", job_id="77", age_s=3600)
    report1, _ = run_tick(tmp_path, FakeSlurm(states={"77": "TIMEOUT"}))
    assert report1.running_ended == ()  # stamped, not ended
    # the stamp is a SIDECAR, never a record write: the record is untouched
    stamped = load_record(tmp_path, "r-killed")
    assert stamped.state == "running" and stamped.terminal_seen == 0.0
    from outerloop.tick import _kill_stamp

    assert _kill_stamp(tmp_path, "r-killed").exists()

    report2, _ = run_tick(tmp_path, FakeSlurm(states={"77": "TIMEOUT"}), now=NOW + GRACE + 1)
    assert report2.running_ended == ("r-killed",)
    record = load_record(tmp_path, "r-killed")
    assert record.state == ENDED and record.ending == "aborted"
    assert "ended TIMEOUT without a verdict" in record.ending_note
    from outerloop.runstate import run_dir as _run_dir

    assert "aborted" in (_run_dir(tmp_path, "r-killed") / "report.md").read_text()


def test_climb_that_lands_its_own_ending_wins_the_race(tmp_path: Path) -> None:
    """Between first-seen and grace expiry the climb's honest ending (or a
    move to waiting) must never be clobbered by the sweep."""
    _running_run(tmp_path, "r-race", job_id="77", age_s=3600)
    run_tick(tmp_path, FakeSlurm(states={"77": "CANCELLED"}))  # stamps
    honest = replace(
        load_record(tmp_path, "r-race"),
        state=ENDED,
        ending="negative-result",
        ending_note="the climb's own containment got there first",
    )
    save_record(tmp_path, honest, now=NOW + 30)
    report, _ = run_tick(tmp_path, FakeSlurm(states={"77": "CANCELLED"}), now=NOW + GRACE + 1)
    assert report.running_ended == ()
    assert load_record(tmp_path, "r-race").ending == "negative-result"


def test_live_attempt_job_is_left_alone(tmp_path: Path) -> None:
    _running_run(tmp_path, "r-live", job_id="77", age_s=GRACE + 60)
    report, _ = run_tick(tmp_path, FakeSlurm(states={"77": "RUNNING"}))
    assert report.running_ended == ()
    record = load_record(tmp_path, "r-live")
    assert record.state == "running" and record.terminal_seen == 0.0


def test_slurm_outage_never_reads_as_dead_climb(tmp_path: Path) -> None:
    _running_run(tmp_path, "r-out", job_id="77", age_s=GRACE + 60)
    report, _ = run_tick(tmp_path, FakeSlurm(states={"77": "!"}))
    assert report.running_ended == ()
    from outerloop.tick import _kill_stamp

    assert not _kill_stamp(tmp_path, "r-out").exists()


def test_sweep_never_clobbers_a_report_the_climb_wrote(tmp_path: Path) -> None:
    """A climb killed AFTER writing its report keeps that report; the sweep
    only fills the gap when none exists."""
    from outerloop.runstate import run_dir as _run_dir

    _running_run(tmp_path, "r-rep", job_id="77", age_s=3600)
    (_run_dir(tmp_path, "r-rep") / "report.md").write_text("# the climb's own words\n")
    run_tick(tmp_path, FakeSlurm(states={"77": "FAILED"}))  # stamp
    report, _ = run_tick(tmp_path, FakeSlurm(states={"77": "FAILED"}), now=NOW + GRACE + 1)
    assert report.running_ended == ("r-rep",)
    assert (_run_dir(tmp_path, "r-rep") / "report.md").read_text() == "# the climb's own words\n"


def test_legacy_record_without_job_id_ends_only_past_deadline(tmp_path: Path) -> None:
    """No Slurm evidence -> only the 24h run deadline authors an ending; the
    stranded window frees the picker lane but never writes verdicts."""
    from outerloop.tick import STRANDED_RUNNING_S

    _running_run(tmp_path, "r-old", job_id="", age_s=25 * 3600)
    _running_run(tmp_path, "r-stranded", job_id="", age_s=STRANDED_RUNNING_S + 60)
    report, _ = run_tick(tmp_path, FakeSlurm(states={}))
    assert report.running_ended == ("r-old",)
    assert load_record(tmp_path, "r-stranded").state == "running"
    assert "past its run deadline" in load_record(tmp_path, "r-old").ending_note


def test_self_initiated_carries_contract_limits_into_the_job(tmp_path: Path) -> None:
    """The submitted climb job wears the contract's (clamped) limits: Slurm
    walltime from attempt_job_minutes, and the climb argv carries the session
    knobs plus its own walltime for the self-deadline."""
    from outerloop.contract import load_contract
    from outerloop.tick import ServiceSpec, service_self_initiated

    contract = load_contract(
        """
benchmarks:
  - {name: tsp, command: c, metric: m, direction: min}
budgets:
  gpu_hours_per_run: 1
  runs_per_week: 3
  session_max_turns: 30
  session_minutes: 25
  attempt_job_minutes: 100000
scope: {allowed: [src/]}
roadmap: docs/roadmap.md
""",
        "org/pilot",
    )
    panel_key = _panel_key(tmp_path, "verifier_key")
    spec = ServiceSpec(
        target="org/pilot",
        account="acct",
        partition="part",
        run_root=tmp_path,
        image="img.sif",
        home=tmp_path,
        panel_key_file=str(panel_key),
    )
    submitted: list[list[str]] = []

    def runner(argv, timeout_s):
        submitted.append(list(argv))
        return CommandResult(0, "123\n", "")

    out = service_self_initiated(tmp_path, SlurmCompute(runner=runner), spec, contract, NOW)
    assert out == ("tsp", "123")
    sbatch = submitted[0]
    # contract budget (100000 clamped to the 120 ceiling) + the panel
    # allowance the TICK adds (3 reads x 2 lenses x 30-min judge budget
    # + the 25-min session for the revision wake = 205): the contract can
    # never raise orchestrator spend, so the panel brings its own time
    assert "--time=325" in sbatch
    wrap = sbatch[-1]
    assert "--max-turns 30" in wrap
    assert "--session-minutes 25" in wrap
    assert "--job-minutes 325" in wrap  # the ACTUAL walltime, for the alarm
    assert "--panel verify,review" in wrap  # the pre-PR panel is ON by default
    # config-driven author: the tick threads neither the author key nor the
    # backend — climb resolves them from OUTERLOOP_AUTHOR_* env by backend.
    # (ServiceSpec has no author key_file field at all — the tick can't thread it.)
    assert "--key-file" not in wrap and "--author-backend" not in wrap


def _git_home(tmp_path: Path) -> Path:
    home = tmp_path / "checkout"
    home.mkdir()
    (home / "marker.txt").write_text("v1\n")
    subprocess.run(["git", "-C", str(home), "init", "-q", "-b", "main"], check=True)
    subprocess.run(
        ["git", "-C", str(home), "-c", "user.name=t", "-c", "user.email=t@t", "add", "-A"],
        check=True,
    )
    subprocess.run(
        ["git", "-C", str(home), "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "s"],
        check=True,
    )
    return home


def test_flight_snapshot_survives_a_deploy_reset(tmp_path: Path) -> None:
    """A submitted job runs the tree that SUBMITTED it: the shared checkout
    is reset --hard at every deploy, and the flight must not move with it."""
    from outerloop.tick import _flight_command, flight_checkout

    home = _git_home(tmp_path)
    cmd = _flight_command(home, "climb-tsp", NOW, ["echo", "hi"])
    assert "flights/climb-tsp-" in cmd and "echo hi" in cmd
    flight = next((home.parent / "flights").iterdir())
    assert (flight / "marker.txt").read_text() == "v1\n"
    # deploy rewrites the shared checkout; the flight keeps its tree
    (home / "marker.txt").write_text("v2\n")
    subprocess.run(
        [
            "git",
            "-C",
            str(home),
            "-c",
            "user.name=t",
            "-c",
            "user.email=t@t",
            "commit",
            "-aqm",
            "d",
        ],
        check=True,
    )
    assert (flight / "marker.txt").read_text() == "v1\n"
    # a same-tick name collision gets its own tree, not a silent fallback
    second = flight_checkout(home, "climb-tsp", NOW)
    assert second != flight and second.name.endswith("-2") and second.exists()
    # and failure falls back to the shared checkout, never grounding the job
    bare = tmp_path / "notarepo"
    bare.mkdir()
    assert flight_checkout(bare, "x", NOW) == bare


def test_reap_flights_removes_only_expired(tmp_path: Path) -> None:
    from outerloop.tick import FLIGHT_TTL_S, flight_checkout, reap_flights

    home = _git_home(tmp_path)
    import os as _os

    old_flight = flight_checkout(home, "old", NOW)
    old_collided = flight_checkout(home, "old", NOW)  # -2 suffix
    fresh = flight_checkout(home, "fresh", NOW)
    queued = flight_checkout(home, "climb-nav", NOW)
    stale = NOW - FLIGHT_TTL_S - 10
    for d in (old_flight, old_collided, queued):
        _os.utime(d, (stale, stale))  # age is mtime, not name parsing
    (home.parent / "flights" / "not-a-flight").mkdir()  # ignored: fresh mtime
    # a PENDING/RUNNING job's flight is immune regardless of age: GPU
    # queues can pend past any TTL, and age alone must never strand a job
    assert reap_flights(home, NOW, live_job_names=["climb-nav"]) == 2
    assert not old_flight.exists() and not old_collided.exists()
    assert fresh.exists() and queued.exists()


def test_reap_clears_non_worktree_debris(tmp_path: Path) -> None:
    """A half-created flight (not a registered worktree) must still go
    away instead of warning forever."""
    import os as _os

    from outerloop.tick import FLIGHT_TTL_S, reap_flights

    home = _git_home(tmp_path)
    debris = home.parent / "flights" / "climb-x-123"
    debris.mkdir(parents=True)
    stale = NOW - FLIGHT_TTL_S - 10
    _os.utime(debris, (stale, stale))
    assert reap_flights(home, NOW) == 1
    assert not debris.exists()


def test_flight_name_exhaustion_still_gets_a_unique_tree(tmp_path: Path) -> None:
    from outerloop.tick import flight_checkout

    home = _git_home(tmp_path)
    made = [flight_checkout(home, "same", NOW) for _ in range(7)]
    assert len({str(m) for m in made}) == 7  # no silent fallback to home
    assert all(m != home for m in made)


class AlarmGitHub:
    """Duck-typed client for contract_alarm: one issue store, optional close
    refusal and a secret to redact."""

    def __init__(self, number: int = 7, refuse_close: bool = False, redact: str = "") -> None:
        self.issues: list[dict] = []
        self.comments: list[tuple[int, str]] = []
        self.closed: list[int] = []
        self.next = number
        self.refuse_close = refuse_close
        self.redact = redact

    def secrets(self):
        return (self.redact,) if self.redact else ()

    def list_open_issues(self, repo, max_pages: int = 3):
        return [i for i in self.issues if i["number"] not in self.closed]

    def create_issue(self, repo, title, body):
        self.issues.append(
            {
                "number": self.next,
                "title": title,
                "body": body,
                "user": {"login": "agentic-learning-bot"},
            }
        )
        return self.next

    def comment(self, repo, number, body):
        self.comments.append((number, body))

    def close_issue(self, repo, number):
        if self.refuse_close:
            raise RuntimeError("403")
        self.closed.append(number)


def test_contract_alarm_opens_once_and_closes_on_recovery(tmp_path: Path) -> None:
    """Three consecutive failures open ONE issue on the target; recovery
    comments and closes it. State loss must not spawn duplicates."""
    from outerloop.tick import CONTRACT_ALARM_MARKER, contract_alarm

    g = AlarmGitHub()
    contract_alarm(tmp_path, g, "org/pilot", "ScopeError: overlaps forbidden", NOW)
    contract_alarm(tmp_path, g, "org/pilot", "ScopeError: overlaps forbidden", NOW)
    assert g.issues == []  # below the threshold: log-only
    contract_alarm(tmp_path, g, "org/pilot", "ScopeError: overlaps forbidden", NOW)
    (issue,) = g.issues
    assert CONTRACT_ALARM_MARKER in issue["body"] and "overlaps forbidden" in issue["body"]
    contract_alarm(tmp_path, g, "org/pilot", "ScopeError: overlaps forbidden", NOW)
    assert len(g.issues) == 1  # never a duplicate while open
    # state loss: the open-issue search still prevents a duplicate
    (tmp_path / "contract-alarm.json").unlink()
    for _ in range(3):
        contract_alarm(tmp_path, g, "org/pilot", "ScopeError: overlaps forbidden", NOW)
    assert len(g.issues) == 1
    # recovery: comment + close + state cleared
    contract_alarm(tmp_path, g, "org/pilot", None, NOW)
    assert g.closed == [7]
    assert any("lanes resume" in body for _, body in g.comments)
    assert not (tmp_path / "contract-alarm.json").exists()
    # healthy steady state: no writes at all
    contract_alarm(tmp_path, g, "org/pilot", None, NOW)
    assert g.closed == [7] and len(g.comments) == 1


def test_contract_alarm_close_failure_keeps_state_for_retry(tmp_path: Path) -> None:
    """A failed close must not orphan the open alarm: state survives so
    the next healthy tick retries — and a lost issue number is recovered
    by the marker search."""
    from outerloop.tick import contract_alarm

    g = AlarmGitHub(number=9, refuse_close=True)
    for _ in range(3):
        contract_alarm(tmp_path, g, "org/pilot", "boom", NOW)
    assert len(g.issues) == 1
    contract_alarm(tmp_path, g, "org/pilot", None, NOW)  # close refused
    assert g.closed == [] and (tmp_path / "contract-alarm.json").exists()
    g.refuse_close = False
    contract_alarm(tmp_path, g, "org/pilot", None, NOW)  # retried and closed
    assert g.closed == [9] and not (tmp_path / "contract-alarm.json").exists()

    # lost issue number (e.g. dry-run created nothing recordable): the
    # recovery path still finds an open alarm by marker and closes it
    g2 = AlarmGitHub(number=9)
    for _ in range(3):
        contract_alarm(tmp_path, g2, "org/pilot", "boom", NOW)
    (tmp_path / "contract-alarm.json").write_text('{"count": 3}')  # number lost
    contract_alarm(tmp_path, g2, "org/pilot", None, NOW)
    assert g2.closed == [9]

    # a stranger's issue carrying the (public) marker is never adopted:
    # the bot must not close third-party issues or let them suppress the
    # real alarm
    g3 = AlarmGitHub(number=9)
    g3.issues.append(
        {
            "number": 1,
            "title": "spoof",
            "body": "<!-- outerloop:contract-alarm -->\nmine now",
            "user": {"login": "stranger"},
        }
    )
    for _ in range(3):
        contract_alarm(tmp_path, g3, "org/pilot", "boom", NOW)
    assert [i["number"] for i in g3.issues] == [1, 9]  # real alarm created
    contract_alarm(tmp_path, g3, "org/pilot", None, NOW)
    assert g3.closed == [9]  # the stranger's issue is untouched


def test_contract_alarm_redacts_and_fences_the_error(tmp_path: Path) -> None:
    """Transport errors can echo request material; loader errors echo
    contract content. Neither may leak a token or escape the fence."""
    from outerloop.tick import contract_alarm

    g = AlarmGitHub(number=3, redact="tok-fixture-98765")
    nasty = "401 fetching contract; request carried tok-fixture-98765\n```\nescape attempt"
    for _ in range(3):
        contract_alarm(tmp_path, g, "org/pilot", nasty, NOW)
    (issue,) = g.issues
    assert "tok-fixture-98765" not in issue["body"]
    # the fence around the error is longer than any backtick run inside
    import re as _re

    runs = sorted(_re.findall(r"`+", issue["body"]), key=len, reverse=True)
    assert len(runs[0]) >= 4  # widened past the embedded ```


def test_shape_service_spec_clamps_strictly_downward() -> None:
    """The clamp itself, against untrusted contract values (round-1
    finding: the argv test alone left the tick's clamp unverified)."""
    from outerloop.contract import load_contract
    from outerloop.limits import effective_limits
    from outerloop.tick import ServiceSpec, shape_service_spec

    base = """
benchmarks:
  - {name: tsp, command: c, metric: m, direction: min}
budgets: {gpu_hours_per_run: 0, runs_per_week: 20%s}
scope: {allowed: [src/]}
roadmap: docs/roadmap.md
"""
    spec = ServiceSpec(
        target="org/pilot",
        account="a",
        partition="p",
        run_root=Path("/tmp"),
        image="i",
        home=Path("/tmp"),
    )
    # contract asking for MORE turns than the ceiling gets the ceiling
    greedy = load_contract(base % ", session_max_turns: 100000", "org/pilot")
    shaped = shape_service_spec(spec, effective_limits(greedy.budgets), greedy)
    assert shaped.max_turns == 120 and shaped.time_minutes == 90
    # a contract SILENT on turns never reduces deliberate operator config
    silent = load_contract(base % "", "org/pilot")
    raised = replace(spec, max_turns=200)
    assert shape_service_spec(raised, effective_limits(silent.budgets), silent).max_turns == 200
    # contract shrinking turns shrinks follow-ups too, walltime untouched
    frugal = load_contract(base % ", session_max_turns: 15", "org/pilot")
    shaped = shape_service_spec(spec, effective_limits(frugal.budgets), frugal)
    assert shaped.max_turns == 15 and shaped.time_minutes == 90
    # explicit followup walltime shrinks walltime
    tight = load_contract(base % ", followup_job_minutes: 30", "org/pilot")
    shaped = shape_service_spec(spec, effective_limits(tight.budgets), tight)
    assert shaped.time_minutes == 30
    # no contract at all: pure defaults, nothing raised
    shaped = shape_service_spec(spec, effective_limits(None), None)
    assert shaped.max_turns == 120 and shaped.time_minutes == 90


class StewardIssueGitHub:
    """One owner-labelled outerloop:steward issue, open for claiming; the
    steward lane's standard scenario."""

    def __init__(self, number: int = 21, title: str = "re-base the tsp pool"):
        self.issue = {
            "number": number,
            "title": title,
            "body": "",
            "user": {"login": "renmengye"},
            "author_association": "OWNER",
            "labels": [{"name": "outerloop:steward"}],
        }
        self.comments_posted: list[tuple[int, str]] = []

    def list_open_issues(self, repo, max_pages: int = 3):
        return [self.issue]

    def list_comments(self, repo, number, max_pages: int = 20):
        return []

    def comment(self, repo, number, body):
        self.comments_posted.append((number, body))


def test_steward_lane_gates_on_key_and_contract_scope(tmp_path: Path) -> None:
    """Off without the steward's own key; off without a contract steward
    section; claims + submits when both exist."""
    from outerloop.contract import load_contract
    from outerloop.limits import effective_limits
    from outerloop.tick import ServiceSpec, service_steward

    base_contract = """
benchmarks:
  - {name: tsp, command: c, metric: m, direction: min}
budgets: {gpu_hours_per_run: 0, runs_per_week: 20}
scope: {allowed: [src/pilot/solvers/]}
%s
roadmap: docs/roadmap.md
"""
    with_steward = load_contract(
        base_contract % "steward: {allowed: [src/pilot/instances.py]}", "org/pilot"
    )
    without_steward = load_contract(base_contract % "", "org/pilot")
    limits = effective_limits(with_steward.budgets)

    submitted: list[list[str]] = []

    def runner(argv, timeout_s):
        if argv[0] == "sbatch":
            assert "--qos=priority" in argv
        submitted.append(list(argv))
        return CommandResult(0, "321\n", "")

    def spec(key: str) -> ServiceSpec:
        return ServiceSpec(
            qos="priority",
            target="org/pilot",
            account="a",
            partition="p",
            run_root=tmp_path,
            image="img.sif",
            home=tmp_path,
            steward_key_file=key,
        )

    compute = SlurmCompute(runner=runner)
    # no key -> lane off, not even an issue scan
    assert (
        service_steward(
            tmp_path, StewardIssueGitHub(), compute, spec(""), NOW, with_steward, limits
        )
        is None
    )
    # no steward section -> lane off
    assert (
        service_steward(
            tmp_path, StewardIssueGitHub(), compute, spec("/k"), NOW, without_steward, limits
        )
        is None
    )
    assert submitted == []
    # an ACTIVE run for the target serializes the lane
    save_record(
        tmp_path,
        RunRecord(
            run_id="busy",
            target="org/pilot",
            task_title="t",
            state="running",
        ),
        now=NOW - 5000,
    )
    assert (
        service_steward(
            tmp_path, StewardIssueGitHub(), compute, spec("/k"), NOW, with_steward, limits
        )
        is None
    )
    save_record(
        tmp_path,
        RunRecord(
            run_id="busy",
            target="org/pilot",
            task_title="t",
            state="ended",
            ending="aborted",
        ),
        now=NOW - 5000,
    )
    # both present -> claim BEFORE submit, job carries the steward module + key
    github = StewardIssueGitHub()
    out = service_steward(tmp_path, github, compute, spec("/k"), NOW, with_steward, limits)
    assert out == ("steward-issue-21", "321")
    # the queue window is bridged: pending marker written, second pass no-ops
    from outerloop.tick import list_pendings

    [(_, marker)] = list_pendings(tmp_path, "org/pilot")  # steward lane: legacy marker
    assert marker is not None and marker["benchmark"] == "steward:tsp"
    assert (
        service_steward(
            tmp_path, StewardIssueGitHub(), compute, spec("/k"), NOW + 60, with_steward, limits
        )
        is None
    )
    assert github.comments_posted and "Claimed by the steward" in github.comments_posted[0][1]
    wrap = submitted[0][-1]
    assert "outerloop.steward" in wrap
    assert "--key-file /k" in wrap
    assert "--job-minutes 120" in wrap


def test_panel_spec_disables_and_reconfigures_the_climb_argv(tmp_path: Path) -> None:
    """An empty panel spec drops the flags; a custom panel and key file ride
    into the climb argv verbatim."""
    from outerloop.tick import ServiceSpec, _climb_panel_argv

    def make(panel: str = "verify,review", panel_key_file: str = "") -> ServiceSpec:
        return ServiceSpec(
            target="org/pilot",
            account="a",
            partition="p",
            run_root=tmp_path,
            image="i.sif",
            home=tmp_path,
            panel=panel,
            panel_key_file=panel_key_file,
        )

    assert _climb_panel_argv(make(panel="")) == []
    assert _climb_panel_argv(make()) == ["--panel", "verify,review"]
    assert _climb_panel_argv(make(panel="verify", panel_key_file="/keys/verifier")) == [
        "--panel",
        "verify",
        "--panel-key-file",
        "/keys/verifier",
    ]


def test_panel_env_knobs_flow_into_the_spec(monkeypatch: Any, tmp_path: Path) -> None:
    """OUTERLOOP_PANEL/OUTERLOOP_PANEL_KEY_FILE reach the ServiceSpec
    through the chain environment, and empty OUTERLOOP_PANEL turns the
    panel off (not back to the default)."""
    from outerloop.tick import _service_spec_from_env

    image = tmp_path / "agent.sif"
    image.write_text("")
    pat = tmp_path / "pat"
    pat.write_text("t")
    for runtime in ("ApptainerRuntime", "EnrootRuntime"):
        monkeypatch.setattr(
            f"outerloop.container.{runtime}.check",
            lambda self, **kw: pytest.fail("tick must not probe the container runtime"),
        )
    env = {
        "OUTERLOOP_QOS": "priority",
        "OUTERLOOP_PAT_FILE": str(pat),
        "OUTERLOOP_ACCOUNT": "a",
        "OUTERLOOP_PARTITION": "p",
        "OUTERLOOP_IMAGE": str(image),
        "OUTERLOOP_HOME": str(tmp_path),
        "OUTERLOOP_TARGET": "org/repo",
        "OUTERLOOP_BOT_LOGIN": "agentic-learning-bot",
        "OUTERLOOP_PANEL": "verify",
        "OUTERLOOP_PANEL_KEY_FILE": "/keys/verifier",
    }
    import outerloop.tick as tick_mod

    monkeypatch.setattr(tick_mod.os, "environ", env)
    _github, spec = _service_spec_from_env(tmp_path)
    assert spec is not None and spec.qos == "priority"
    assert spec.target == "org/repo"
    assert spec.panel == "verify" and spec.panel_key_file == "/keys/verifier"
    # no target, no servicing: there is no fallback repo to write to
    without = {k: v for k, v in env.items() if k != "OUTERLOOP_TARGET"}
    monkeypatch.setattr(tick_mod.os, "environ", without)
    assert _service_spec_from_env(tmp_path) == (None, None)
    monkeypatch.setattr(tick_mod.os, "environ", env)
    env["OUTERLOOP_PANEL"] = ""
    _github, off = _service_spec_from_env(tmp_path)
    assert off is not None and off.panel == ""
    # work jobs can ride a longer partition than the tick chain, with the
    # walltime cap raised in lockstep (clamped to the code-side ceiling)
    env["OUTERLOOP_JOB_PARTITION"] = "cpu48"
    env["OUTERLOOP_MAX_JOB_MINUTES"] = "480"
    _github, longer = _service_spec_from_env(tmp_path)
    assert longer is not None
    assert longer.job_partition == "cpu48" and longer.max_job_minutes == 480
    env["OUTERLOOP_MAX_JOB_MINUTES"] = "9000"  # above the ceiling
    _github, capped = _service_spec_from_env(tmp_path)
    assert capped is not None and capped.max_job_minutes == 600


def test_author_config_preflight_blocks_before_side_effects(
    tmp_path: Path, monkeypatch: Any
) -> None:
    """A codex misconfig (backend=codex, no non-claude model) is caught on the
    tick host BEFORE self-initiated submits or intake claims — the same
    strand-safety the panel preflight has, now for the config-driven author."""
    from outerloop.tick import ServiceSpec, _author_config_error, service_self_initiated

    # a VALID panel key, so the panel preflight passes and the AUTHOR gate is what
    # blocks below (else "submits nothing" could be the panel preflight, not us)
    panel_key = _panel_key(tmp_path, "verifier_key")

    def make(**kw: Any) -> ServiceSpec:
        return ServiceSpec(
            target="org/pilot",
            account="a",
            partition="p",
            run_root=tmp_path,
            image="img.sif",
            home=tmp_path,
            panel_key_file=str(panel_key),
            **kw,
        )

    monkeypatch.delenv("OUTERLOOP_AUTHOR_MODEL", raising=False)
    # claude (default) is always fine; codex with the claude default model is not
    monkeypatch.setenv("OUTERLOOP_AUTHOR_BACKEND", "claude")
    assert _author_config_error(make()) == ""
    monkeypatch.setenv("OUTERLOOP_AUTHOR_BACKEND", "codex")
    assert _author_config_error(make()) != ""  # codex + default claude model
    # a codex fleet with no valid model submits NOTHING (no wasted job)
    contract = _self_contract()
    submitted: list[str] = []

    def runner(argv, timeout_s):
        submitted.append(" ".join(argv))
        return CommandResult(0, "1\n", "")

    out = service_self_initiated(tmp_path, SlurmCompute(runner=runner), make(), contract, NOW)
    assert out is None and submitted == []
    # once the model is set, codex is accepted
    monkeypatch.setenv("OUTERLOOP_AUTHOR_MODEL", "gpt-5.6-terra")
    assert _author_config_error(make()) == ""


def test_panel_key_preflight_blocks_claim_and_launch(
    tmp_path: Path, monkeypatch: Any, author_credential: Path
) -> None:
    """Panel on + a key the climb would reject (missing, group-readable,
    empty): the intake lane claims nothing and the self-initiated lane
    submits nothing — the strand is caught before any side effect. The
    preflight reads through FileTokenProvider so its acceptance rules ARE
    the climb's; a 0600 non-empty key or a disabled panel passes, and a
    ~ path expands (operator env values arrive verbatim)."""
    from outerloop.tick import (
        ServiceSpec,
        _panel_preflight_error,
        service_intake,
        service_self_initiated,
    )

    def make(**kw: Any) -> ServiceSpec:
        return ServiceSpec(
            qos="priority",
            target="org/pilot",
            account="a",
            partition="p",
            run_root=tmp_path,
            image="i.sif",
            home=tmp_path,
            **kw,
        )

    loose = tmp_path / "loose"
    loose.write_text("k")
    loose.chmod(0o644)  # pinned: write_text's mode depends on the umask
    empty = tmp_path / "empty"
    empty.write_text("")
    empty.chmod(0o600)
    good = tmp_path / "good"
    good.write_text("k")
    good.chmod(0o600)
    assert "chmod 600" in _panel_preflight_error(make(panel_key_file=str(loose)))
    assert "empty" in _panel_preflight_error(make(panel_key_file=str(empty)))
    assert _panel_preflight_error(make(panel_key_file=str(tmp_path / "nope"))) != ""
    assert _panel_preflight_error(make(panel_key_file=str(good))) == ""
    assert _panel_preflight_error(make(panel="")) == ""
    monkeypatch.setenv("HOME", str(tmp_path))
    assert _panel_preflight_error(make(panel_key_file="~/good")) == ""
    # the climb's OTHER startup rejections are preflighted too: a typo'd lens
    # spec (climb dies at argparse) and a relative key path (the climb runs
    # from a flight dir, not the tick's cwd)
    both_wrong = make(panel="verfy:hermes", panel_key_file=str(good))
    err = _panel_preflight_error(both_wrong)
    assert "unknown kind" in err  # kind is checked before backend
    assert "claude backend" not in err
    # a hermes lens preflights the shelled-judge rules (image first)
    assert "requires a real container image" in _panel_preflight_error(
        make(panel="verify:hermes:judge-model", panel_key_file=str(good))
    )
    # a codex lens preflights the image requirement too (climb parity)
    judge = tmp_path / "panel_codex_key"
    judge.write_text("sk-judge")
    judge.chmod(0o600)
    monkeypatch.setenv("OUTERLOOP_PANEL_CODEX_KEY_FILE", str(judge))
    no_image = ServiceSpec(
        qos="priority",
        target="org/pilot",
        account="a",
        partition="p",
        run_root=tmp_path,
        image="",
        home=tmp_path,
        panel="review:codex:gpt-5.6-terra",
        panel_key_file=str(good),
    )
    assert "requires a real container image" in _panel_preflight_error(no_image)
    assert "relative" in _panel_preflight_error(make(panel_key_file="good"))
    # role separation: the panel key must not BE the (resolved) author key. The
    # author key is now config-driven — resolved per the fleet backend from env —
    # so the collision is set via OUTERLOOP_CLAUDE_KEY_FILE, not spec.key_file.
    monkeypatch.setenv("OUTERLOOP_CLAUDE_KEY_FILE", str(good))
    assert "author key" in _panel_preflight_error(make(panel_key_file=str(good)))
    # ... and a RELATIVE author key path fails too (the climb resolves from a
    # flight dir): a relative env value survives ~-expansion as non-absolute
    monkeypatch.setenv("OUTERLOOP_CLAUDE_KEY_FILE", "keys/author")
    rel_err = _panel_preflight_error(make(panel_key_file=str(good)))
    assert "author key path" in rel_err and "relative" in rel_err
    monkeypatch.setenv("OUTERLOOP_CLAUDE_KEY_FILE", str(author_credential))

    # both lanes consult it BEFORE side effects: nothing claimed or submitted
    bad = make(panel_key_file=str(tmp_path / "nope"))
    submitted: list[str] = []

    def runner(argv, timeout_s):
        assert "--qos=priority" in argv
        submitted.append(" ".join(argv))
        return CommandResult(0, "123\n", "")

    contract = _self_contract()
    compute = SlurmCompute(runner=runner)
    assert service_self_initiated(tmp_path, compute, bad, contract, NOW) is None

    class IntakeGitHub:
        def __init__(self) -> None:
            self.comments: list[str] = []

        def list_open_issues(self, repo):
            return [
                {
                    "number": 5,
                    "title": "improve tsp",
                    "body": "",
                    "user": {"login": "mengye"},
                    "author_association": "OWNER",
                    "labels": [],
                }
            ]

        def list_comments(self, repo, number):
            return []

        def comment(self, repo, number, body):
            self.comments.append(body)

    gh = IntakeGitHub()
    assert service_intake(tmp_path, gh, compute, bad, NOW, contract=contract) is None
    assert submitted == [] and gh.comments == []
    # positive control: the same issue IS claimed once the key is usable,
    # so the bad-path assertions above cannot pass vacuously
    ok = make(panel_key_file=str(good))
    assert service_intake(tmp_path, gh, compute, ok, NOW, contract=contract) is not None
    assert len(gh.comments) == 1 and len(submitted) == 1

    # a failed submit RELEASES the claim (pick_issue skips claimed issues,
    # so without the release the issue would be stranded forever)
    from outerloop.intake import RELEASE_MARKER

    def failing_runner(argv, timeout_s):
        if argv[0] == "sacct":
            return CommandResult(0, "COMPLETED\n", "")
        return CommandResult(1, "", "sbatch: error")

    gh2 = IntakeGitHub()
    out = service_intake(
        tmp_path, gh2, SlurmCompute(runner=failing_runner), ok, NOW, contract=contract
    )
    assert out is None
    assert any(RELEASE_MARKER in c for c in gh2.comments)

    # the walltime allowance exists exactly when the panel does — and the
    # panel-augmented total clamps at the 6h partition cap (sbatch would
    # REJECT a longer request outright, grounding every climb)
    from outerloop.limits import effective_limits
    from outerloop.tick import MAX_ATTEMPT_JOB_MINUTES, _panel_job_minutes

    limits = effective_limits()  # defaults: 120-min job, 90-min session
    assert _panel_job_minutes(make(panel=""), limits) == 0
    wanted = limits.attempt_job_minutes + _panel_job_minutes(make(), limits)
    # the default path NEEDS the clamp (spec.max_job_minutes defaults to
    # MAX_ATTEMPT_JOB_MINUTES = the placement partition's 6h MaxTime)
    assert wanted > MAX_ATTEMPT_JOB_MINUTES
    submitted2: list[str] = []

    def runner2(argv, timeout_s):
        if argv[0] == "sacct":
            return CommandResult(0, "COMPLETED\n", "")
        submitted2.append(" ".join(argv))
        return CommandResult(0, "77\n", "")

    # a low cap must reach BOTH consumers at every site: the Slurm request
    # AND the --job-minutes the self-deadline arms against (a deadline armed
    # past the real walltime is a kill before a clean ending)
    low = make(panel_key_file=str(good), max_job_minutes=60)
    submitted_low: list[str] = []

    def runner_low(argv, timeout_s):
        submitted_low.append(" ".join(argv))
        return CommandResult(0, "88\n", "")

    from outerloop.tick import clear_pending

    clear_pending(tmp_path, "org/pilot")
    clear_pending(tmp_path, "org/pilot", "agent-01")
    clear_pending(tmp_path, "org/pilot", "intake-5")
    out_low = service_self_initiated(
        tmp_path, SlurmCompute(runner=runner_low), low, contract, NOW + 4000
    )
    assert out_low is not None
    assert "--time=60" in submitted_low[0] and "--job-minutes 60" in submitted_low[0]
    # the session shrinks to fit the capped job (same rule as the contract
    # clamp): 60-min job - 20-min overhead, never the full 90-min default
    assert "--session-minutes 40" in submitted_low[0]
    clear_pending(tmp_path, "org/pilot")
    clear_pending(tmp_path, "org/pilot", "agent-01")

    ok2 = make(panel_key_file=str(good))
    from outerloop.contract import load_contract

    default_contract = load_contract(
        """
benchmarks:
  - {name: tsp, command: c, metric: m, direction: min}
budgets: {gpu_hours_per_run: 1, runs_per_week: 3}
scope: {allowed: [src/]}
roadmap: docs/roadmap.md
""",
        "org/pilot",
    )
    out2 = service_self_initiated(
        tmp_path, SlurmCompute(runner=runner2), ok2, default_contract, NOW + 9000
    )
    assert out2 is not None
    assert f"--time={MAX_ATTEMPT_JOB_MINUTES}" in submitted2[0]
    assert f"--job-minutes {MAX_ATTEMPT_JOB_MINUTES}" in submitted2[0]


def test_job_wake_dispatcher_submits_a_resume_job_after_the_eval_jobs(tmp_path, monkeypatch):
    # the production WakeDispatcher: a wake becomes a Slurm job that runs the
    # wake CLI (`climb --resume <run_id>`), depending on the eval jobs so it
    # fires when they finish.
    from outerloop.runstate import RunRecord
    from outerloop.tick import JobWakeDispatcher, ServiceSpec

    submits = []

    def runner(argv, timeout_s):
        if argv[0] == "sbatch":
            assert "--qos=priority" in argv
            submits.append(list(argv))
            return CommandResult(0, "9001\n", "")
        raise AssertionError(argv)

    compute = SlurmCompute(runner=runner)
    spec = ServiceSpec(
        qos="priority",
        account="acct",
        partition="cpu-short",
        run_root=tmp_path,
        image="/img/a.sif",
        home=tmp_path,
        pat_file="/pat",
        panel="verify,review",
    )
    # isolate the dispatcher's job spec from flight_checkout's git dependency
    monkeypatch.setattr(
        "outerloop.tick._flight_command", lambda home, name, now, argv: " ".join(argv)
    )
    record = RunRecord(
        run_id="tsp-1",
        target="org/pilot",
        task_title="improve tsp",
        benchmark="tsp",
        state="parked",
        stage={"afterany": "afterany:501:502"},
    )
    job_id = JobWakeDispatcher(compute, spec, now=NOW).dispatch(record, "eval done")
    assert job_id == "9001"  # async: the wake job now owns the lease
    argv = submits[0]
    joined = " ".join(argv)
    assert "outerloop.attempt" in joined and "--resume tsp-1" in joined
    assert "--dependency=afterany:501:502" in argv  # runs after the eval jobs
    assert "--panel verify,review" in joined  # the wake runs the verification panel
    assert "--account=acct" in argv and "--partition=cpu-short" in argv


def test_wake_dispatcher_is_live_by_default_and_disarms(tmp_path, monkeypatch, caplog):
    import logging

    # wakes are on by default (an unarmed loop strands every parked run, silently);
    # the operator disarms with the env var or the sentinel, and a chain env
    # that cannot run a wake job still fails safe to dry.
    from outerloop.tick import (
        DISARM_WAKE_SENTINEL,
        JobWakeDispatcher,
        LoggingDispatcher,
        ServiceSpec,
        _wake_dispatcher_from_env,
    )

    compute = SlurmCompute(runner=lambda argv, t: CommandResult(0, "", ""))
    spec = ServiceSpec(account="a", partition="p", run_root=tmp_path, image="/i.sif", home=tmp_path)
    # default: no env, no sentinel, complete env -> live sweep, real dispatcher
    monkeypatch.delenv("OUTERLOOP_DISPATCH_WAKE", raising=False)
    dispatcher, live = _wake_dispatcher_from_env(compute, spec, NOW, tmp_path)
    assert isinstance(dispatcher, JobWakeDispatcher) and live is True
    # incomplete env -> fail SAFE to dry, not a wake that can't run — and say so
    with caplog.at_level(logging.WARNING):
        dispatcher, live = _wake_dispatcher_from_env(compute, None, NOW, tmp_path)
    assert isinstance(dispatcher, LoggingDispatcher) and live is False
    assert "chain env is incomplete" in caplog.text
    # the env var disarms, and a dry sweep is never silent; "1" (the old on-switch) is still on
    monkeypatch.setenv("OUTERLOOP_DISPATCH_WAKE", "0")
    with caplog.at_level(logging.INFO):
        dispatcher, live = _wake_dispatcher_from_env(compute, spec, NOW, tmp_path)
    assert isinstance(dispatcher, LoggingDispatcher) and live is False
    assert "dispatched wakes are OFF" in caplog.text
    monkeypatch.setenv("OUTERLOOP_DISPATCH_WAKE", "1")
    dispatcher, live = _wake_dispatcher_from_env(compute, spec, NOW, tmp_path)
    assert isinstance(dispatcher, JobWakeDispatcher) and live is True
    # the sentinel disarms without a restart (mirrors PAUSE), and rm re-arms
    monkeypatch.delenv("OUTERLOOP_DISPATCH_WAKE", raising=False)
    (tmp_path / DISARM_WAKE_SENTINEL).touch()
    dispatcher, live = _wake_dispatcher_from_env(compute, spec, NOW, tmp_path)
    assert isinstance(dispatcher, LoggingDispatcher) and live is False
    (tmp_path / DISARM_WAKE_SENTINEL).unlink()
    dispatcher, live = _wake_dispatcher_from_env(compute, spec, NOW, tmp_path)
    assert isinstance(dispatcher, JobWakeDispatcher) and live is True
    # every spelling of "off" in the env disarms; the predicate is shared with parks
    from outerloop.tick import dispatch_wake_armed

    for off in ("0", "off", "False", "no"):
        monkeypatch.setenv("OUTERLOOP_DISPATCH_WAKE", off)
        assert not dispatch_wake_armed(tmp_path)


def test_job_wake_dispatcher_walltime_includes_the_panel(tmp_path, monkeypatch):
    # the wake now runs the verification panel, so its Slurm walltime must be
    # more than the bare read+PR base when a panel is configured.
    from outerloop.runstate import RunRecord
    from outerloop.tick import JobWakeDispatcher, ServiceSpec, _wake_panel_minutes

    times = []

    def runner(argv, timeout_s):
        if argv[0] == "sbatch":
            for a in argv:
                if a.startswith("--time="):
                    times.append(int(a.split("=")[1]))
            return CommandResult(0, "9001\n", "")
        raise AssertionError(argv)

    monkeypatch.setattr(
        "outerloop.tick._flight_command", lambda home, name, now, argv: " ".join(argv)
    )
    record = RunRecord(
        run_id="tsp-1", target="o/r", task_title="t", benchmark="tsp", state="parked", stage={}
    )
    base = dict(account="a", partition="p", run_root=tmp_path, image="/i.sif", home=tmp_path)
    with_panel = ServiceSpec(**base, panel="verify,review")
    no_panel = ServiceSpec(**base, panel="")
    JobWakeDispatcher(SlurmCompute(runner=runner), with_panel, now=NOW).dispatch(record, "x")
    JobWakeDispatcher(SlurmCompute(runner=runner), no_panel, now=NOW).dispatch(record, "x")
    assert _wake_panel_minutes(with_panel) > 0 and _wake_panel_minutes(no_panel) == 0
    assert times[0] == 20 + _wake_panel_minutes(with_panel)  # panel allowance added
    assert times[1] == 20  # no panel -> just the base


def test_author_sleep_wake_gets_a_full_session_walltime(tmp_path, monkeypatch):
    # an author-sleep wake resumes a FULL author session, so its Slurm job must
    # fit the session (+ overhead) and pass --session-minutes, not the short
    # candidate-wake budget (terra #135 r3).
    from outerloop.limits import ATTEMPT_OVERHEAD_MINUTES
    from outerloop.roles import author_spec
    from outerloop.runstate import RunRecord
    from outerloop.tick import JobWakeDispatcher, ServiceSpec

    times: list[int] = []
    joined_argv: list[str] = []

    def runner(argv, timeout_s):
        if argv[0] == "sbatch":
            joined_argv.append(" ".join(argv))
            for a in argv:
                if a.startswith("--time="):
                    times.append(int(a.split("=")[1]))
            return CommandResult(0, "9001\n", "")
        raise AssertionError(argv)

    monkeypatch.setattr(
        "outerloop.tick._flight_command", lambda home, name, now, argv: " ".join(argv)
    )
    spec = ServiceSpec(
        account="a", partition="p", run_root=tmp_path, image="/i.sif", home=tmp_path, panel=""
    )
    sleep_rec = RunRecord(
        run_id="tsp-1",
        target="o/r",
        task_title="t",
        benchmark="tsp",
        state="parked",
        stage={"phase": "author-sleep", "afterany": "afterany:501"},
    )
    JobWakeDispatcher(SlurmCompute(runner=runner), spec, now=NOW).dispatch(sleep_rec, "x")
    session_minutes = author_spec().budget.walltime_s // 60
    assert times[0] == session_minutes + ATTEMPT_OVERHEAD_MINUTES  # fits the session
    assert times[0] > 20  # far more than a candidate wake's base
    assert f"--session-minutes {session_minutes}" in joined_argv[0]  # self-deadline set


class LedgerGitHub:
    """Duck-typed fake for the research-log service (cast at call sites)."""

    def __init__(self, issues=(), put_ok=True):
        self.issues = list(issues)
        self.put_ok = put_ok
        self.files = []
        self.comments = []
        self.created = []

    def ensure_branch(self, repo, branch):
        return True

    def ref_for(self, repo, kind, ident):
        segment = {
            "pull": "pull",
            "commit": "commit",
            "blob": "blob",
            "tree": "tree",
        }.get(kind, "issues")
        return f"{repo}#{ident}", f"https://github.com/{repo}/{segment}/{ident}"

    def put_file(self, repo, path, content, branch, message):
        if not self.put_ok:
            return ""
        created = path not in {p for p, _, _ in self.files}
        self.files.append((path, content, branch))
        return "created" if created else "updated"

    def list_open_issues(self, repo, max_pages=3):
        return self.issues

    def create_issue(self, repo, title, body):
        self.created.append(title)
        return 91

    def comment(self, repo, number, body):
        self.comments.append((number, body))


def _ended_run(root: Path, run_id: str, saved_at: float = NOW, **over) -> None:
    from outerloop.runstate import run_dir as _rd

    base = dict(
        run_id=run_id,
        target="org/yolo",
        task_title="t",
        state=ENDED,
        ending="negative-result",
        benchmark="heldout_probe",
    )
    # save_record stamps `updated` with the save time
    save_record(root, RunRecord(**{**base, **over}), saved_at)
    (_rd(root, run_id) / "report.md").write_text("# report\ncontent")


def _spec(target="org/yolo"):
    from outerloop.tick import ServiceSpec

    return ServiceSpec(
        account="a",
        partition="p",
        run_root=Path("/tmp"),
        image="i.sif",
        home=Path("/tmp"),
        target=target,
    )


def test_research_log_first_pass_adopts_history_silently(tmp_path: Path) -> None:
    from outerloop.tick import _ledger_marker, service_research_log

    _ended_run(tmp_path, "old-1", saved_at=NOW - 100)
    # a run that went terminal DURING the first pass is new work, not history
    _ended_run(tmp_path, "fresh-1", saved_at=NOW + 1)
    gh = LedgerGitHub()
    assert service_research_log(tmp_path, gh, _spec(), NOW) == 1
    assert len(gh.files) == 1 and gh.files[0][0].endswith("-fresh-1.md")
    assert _ledger_marker(tmp_path, "old-1").exists()  # adopted silently


def test_research_log_publishes_once_and_routes_to_rolling_issue(tmp_path: Path) -> None:
    from outerloop.tick import _ledger_since, service_research_log

    _ledger_since(tmp_path, "org/yolo").write_text("1")  # past first pass
    _ended_run(tmp_path, "r-1")
    # Unrelated open issues mentioning the benchmark name must not hijack the
    # rolling research log (self-initiated runs always post to Research log).
    gh = LedgerGitHub(
        issues=[
            {"number": 15, "title": "Study: heldout_probe ablations", "body": "heldout_probe"},
        ]
    )
    assert service_research_log(tmp_path, gh, _spec(), NOW) == 1
    ((path, content, branch),) = gh.files
    assert branch == "research-log" and path.endswith("-r-1.md") and "content" in content
    assert gh.created == ["Research log"]
    ((num, line),) = gh.comments
    assert num == 91 and "negative-result" in line and "research-log" in line
    # idempotent: second pass publishes nothing
    assert service_research_log(tmp_path, gh, _spec(), NOW) == 0


def test_research_log_archive_failure_defers_pointer_and_retries(tmp_path: Path) -> None:
    from outerloop.tick import _ledger_marker, _ledger_since, service_research_log

    _ledger_since(tmp_path, "org/yolo").write_text("1")
    _ended_run(tmp_path, "r-2")
    gh = LedgerGitHub(put_ok=False)
    assert service_research_log(tmp_path, gh, _spec(), NOW) == 0
    assert gh.comments == []  # no dead link
    assert not _ledger_marker(tmp_path, "r-2").exists()  # retried next tick
    gh.put_ok = True
    assert service_research_log(tmp_path, gh, _spec(), NOW) == 1


def test_research_log_rolling_issue_created_once_via_cache(tmp_path: Path) -> None:
    from outerloop.tick import _ledger_since, service_research_log

    _ledger_since(tmp_path, "org/yolo").write_text("1")
    _ended_run(tmp_path, "r-3", benchmark="tsp")
    _ended_run(tmp_path, "r-4", benchmark="tsp")
    gh = LedgerGitHub()  # no order issues -> rolling issue
    assert service_research_log(tmp_path, gh, _spec(), NOW) == 2
    assert gh.created == ["Research log"]  # created once, cached, reused
    assert [n for n, _ in gh.comments] == [91, 91]


def test_research_log_claimed_issue_gets_no_duplicate_pointer(tmp_path: Path) -> None:
    from outerloop.tick import _ledger_since, service_research_log

    _ledger_since(tmp_path, "org/yolo").write_text("1")
    _ended_run(tmp_path, "r-5", issue_number=15)
    gh = LedgerGitHub(issues=[{"number": 15, "title": "heldout_probe: order", "body": ""}])
    assert service_research_log(tmp_path, gh, _spec(), NOW) == 1
    assert len(gh.files) == 1 and gh.comments == []  # archived, not re-posted


def test_research_log_pointer_failure_retries_pointer_only(tmp_path: Path) -> None:
    """terra #170 r3: a comment failure after a successful archive must NOT
    be treated as posted — the staged marker ("archived") makes the next
    pass retry the POINTER without re-putting the archive, then mark done."""
    from outerloop.tick import _ledger_marker, _ledger_since, service_research_log

    _ledger_since(tmp_path, "org/yolo").write_text("1")
    _ended_run(tmp_path, "r-6")

    gh = LedgerGitHub()
    boom = {"on": True}
    real_comment = gh.comment

    def flaky_comment(repo, number, body):
        if boom["on"]:
            raise RuntimeError("comment API down")
        real_comment(repo, number, body)

    gh.comment = flaky_comment  # type: ignore[method-assign]
    assert service_research_log(tmp_path, gh, _spec(), NOW) == 0
    assert _ledger_marker(tmp_path, "r-6").read_text().splitlines()[0] == "pointer-pending"
    assert len(gh.files) == 1 and gh.comments == []
    boom["on"] = False
    assert service_research_log(tmp_path, gh, _spec(), NOW) == 1
    assert _ledger_marker(tmp_path, "r-6").read_text().splitlines()[0] == "done"
    assert len(gh.files) == 1  # archive NOT re-put
    assert len(gh.comments) == 1  # the pointer arrived exactly once


def test_research_log_lost_marker_duplicates_at_most_once(tmp_path: Path) -> None:
    """If the marker FILE is lost after full success, the retry re-posts one
    pointer — the bounded duplicate is the accepted price of never silently
    losing a pointer (the r2/r3 trade, documented in the publisher)."""
    from outerloop.tick import _ledger_marker, _ledger_since, service_research_log

    _ledger_since(tmp_path, "org/yolo").write_text("1")
    _ended_run(tmp_path, "r-7")
    gh = LedgerGitHub()
    assert service_research_log(tmp_path, gh, _spec(), NOW) == 1
    _ledger_marker(tmp_path, "r-7").unlink()
    assert service_research_log(tmp_path, gh, _spec(), NOW) == 1
    assert _ledger_marker(tmp_path, "r-7").read_text().splitlines()[0] == "done"  # settled
    assert len(gh.comments) == 2  # one bounded duplicate, then stable
    assert service_research_log(tmp_path, gh, _spec(), NOW) == 0


def test_research_log_unwritable_marker_stalls_without_posting(tmp_path: Path) -> None:
    """terra #170 r4: a persistently unwritable marker must stall the
    publish (retry next tick), never stream duplicate pointers — the marker
    write is the license to post."""
    import os

    from outerloop.runstate import run_dir as _rd
    from outerloop.tick import _ledger_since, service_research_log

    _ledger_since(tmp_path, "org/yolo").write_text("1")
    _ended_run(tmp_path, "r-8")
    gh = LedgerGitHub()
    rd = _rd(tmp_path, "r-8")
    os.chmod(rd, 0o555)  # marker dir read-only
    try:
        assert service_research_log(tmp_path, gh, _spec(), NOW) == 0
        assert gh.comments == []  # no pointer without a successful probe
        assert service_research_log(tmp_path, gh, _spec(), NOW) == 0
        assert gh.comments == []  # still stalled, still zero — bounded
    finally:
        os.chmod(rd, 0o755)
    assert service_research_log(tmp_path, gh, _spec(), NOW) == 1
    assert len(gh.comments) == 1  # posts exactly once after recovery


def test_research_log_stale_cached_issue_self_heals(tmp_path: Path) -> None:
    """terra #170 r5: a cached rolling-issue number that no longer accepts
    comments (locked/deleted) must not stall delivery forever — the failed
    comment drops the cache, and the next pass re-creates."""
    from outerloop.tick import (
        _ledger_issue_cache,
        _ledger_since,
        service_research_log,
    )

    _ledger_since(tmp_path, "org/yolo").write_text("1")
    _ended_run(tmp_path, "r-9", benchmark="tsp")
    _ledger_issue_cache(tmp_path, "org/yolo").write_text("404")  # stale

    gh = LedgerGitHub()
    real_comment = gh.comment

    def locked_404(repo, number, body):
        if number == 404:
            raise RuntimeError("issue locked")
        real_comment(repo, number, body)

    gh.comment = locked_404  # type: ignore[method-assign]
    assert service_research_log(tmp_path, gh, _spec(), NOW) == 0
    assert not _ledger_issue_cache(tmp_path, "org/yolo").exists()  # dropped
    assert service_research_log(tmp_path, gh, _spec(), NOW) == 1  # re-created
    assert gh.created == ["Research log"] and len(gh.comments) == 1


def test_research_log_lost_cache_rediscovers_instead_of_duplicating(tmp_path: Path) -> None:
    """A failed/lost cache write must not spawn a second rolling issue: the
    marker scan is the source of truth, the cache only a fast path."""
    from outerloop.tick import (
        RESEARCH_LOG_MARKER,
        _ledger_issue_cache,
        _ledger_since,
        service_research_log,
    )

    _ledger_since(tmp_path, "org/yolo").write_text("1")
    _ended_run(tmp_path, "r-10", benchmark="tsp")
    gh = LedgerGitHub(issues=[{"number": 77, "title": "Research log", "body": RESEARCH_LOG_MARKER}])
    assert service_research_log(tmp_path, gh, _spec(), NOW) == 1
    assert gh.created == []  # rediscovered via the marker, no duplicate
    assert gh.comments == [(77, gh.comments[0][1])]
    assert _ledger_issue_cache(tmp_path, "org/yolo").read_text() == "77"  # re-cached


def test_cooldown_dial_zero_redispatches_immediately(tmp_path: Path) -> None:
    """The RSI-era dial: attempt_cooldown_minutes: 0 re-dispatches
    back-to-back (runs_per_week is the spend guard); unset keeps the 6h
    default for standard research repos."""
    from outerloop.contract import load_contract
    from outerloop.tick import pick_self_initiated

    base = """
benchmarks:
  - {name: reach, command: c, metric: m, direction: max}
budgets: {gpu_hours_per_run: 1, runs_per_week: 500%s}
scope: {allowed: [src/]}
roadmap: docs/roadmap.md
"""
    just_ended = RunRecord(
        run_id="r1",
        target="o/r",
        task_title="t",
        state=ENDED,
        benchmark="reach",
        created=NOW - 60,
    )
    hot = load_contract(base % ", attempt_cooldown_minutes: 0", "o/r")
    assert pick_self_initiated([just_ended], hot, "o/r", NOW) == "reach"
    standard = load_contract(base % "", "o/r")
    assert pick_self_initiated([just_ended], standard, "o/r", NOW) is None  # 6h holds


def test_zero_cooldown_keeps_the_dead_launch_backoff(tmp_path: Path) -> None:
    """terra #172: a launch that died before writing a record is invisible
    to runs_per_week, so even a zero-cooldown contract backs it off by the
    dead-launch floor instead of resubmitting every tick."""
    from outerloop.contract import load_contract
    from outerloop.tick import DEAD_LAUNCH_BACKOFF_S, pick_self_initiated

    hot = load_contract(
        """
benchmarks:
  - {name: reach, command: c, metric: m, direction: max}
budgets: {gpu_hours_per_run: 1, runs_per_week: 500, attempt_cooldown_minutes: 0}
scope: {allowed: [src/]}
roadmap: docs/roadmap.md
""",
        "o/r",
    )
    # a pre-record death 60s ago: blocked despite cooldown 0
    assert pick_self_initiated([], hot, "o/r", NOW, {"reach": NOW - 60}) is None
    # past the floor: dispatches again
    assert (
        pick_self_initiated([], hot, "o/r", NOW, {"reach": NOW - DEAD_LAUNCH_BACKOFF_S - 1})
        == "reach"
    )


def test_dead_launch_tombstones_are_per_benchmark(tmp_path: Path) -> None:
    """terra #172 r2/r3: crash memory is a per-benchmark tombstone that a
    SECOND benchmark's launch cannot erase, persists across ticks inside its
    window, and prunes itself after."""
    from outerloop.contract import load_contract
    from outerloop.tick import (
        DEAD_LAUNCH_BACKOFF_S,
        pick_self_initiated,
        read_tombstones,
        write_tombstone,
    )

    hot = load_contract(
        """
benchmarks:
  - {name: reach, command: c, metric: m, direction: max}
  - {name: denoise, command: c, metric: m, direction: max}
budgets: {gpu_hours_per_run: 1, runs_per_week: 500, attempt_cooldown_minutes: 0}
scope: {allowed: [src/]}
roadmap: docs/roadmap.md
""",
        "o/r",
    )
    write_tombstone(tmp_path, "o/r", "reach", NOW - 60)
    dead = read_tombstones(tmp_path, "o/r", hot, NOW)
    # reach is floored; denoise still dispatches (width of the SELECTION,
    # not an overwrite of reach's memory)
    assert pick_self_initiated([], hot, "o/r", NOW, dead) == "denoise"
    # denoise also crashes: BOTH tombstones coexist, nothing dispatches
    write_tombstone(tmp_path, "o/r", "denoise", NOW - 30)
    dead = read_tombstones(tmp_path, "o/r", hot, NOW)
    assert pick_self_initiated([], hot, "o/r", NOW, dead) is None
    # a second tick inside the window: same refusal (persistence)
    dead = read_tombstones(tmp_path, "o/r", hot, NOW + 60)
    assert pick_self_initiated([], hot, "o/r", NOW + 60, dead) is None
    # past the window: pruned on read, dispatch resumes
    later = NOW + DEAD_LAUNCH_BACKOFF_S + 61
    assert read_tombstones(tmp_path, "o/r", hot, later) == {}
    assert pick_self_initiated([], hot, "o/r", later, {}) == "denoise"


def test_width_dial_runs_two_slots_and_caps(tmp_path: Path) -> None:
    """WIDTH-V1: max_active_attempts: 2 dispatches two concurrent attempts
    with distinct agent identities (branch/ledger uniqueness), refuses a
    third while both slots are occupied, and frees slots as runs land+end."""
    from outerloop.contract import load_contract
    from outerloop.tick import ServiceSpec, service_self_initiated

    contract = load_contract(
        """
benchmarks:
  - {name: tsp, command: c, metric: m, direction: min}
budgets:
  gpu_hours_per_run: 1
  runs_per_week: 500
  attempt_cooldown_minutes: 0
  max_active_attempts: 2
scope: {allowed: [src/]}
roadmap: docs/roadmap.md
""",
        "org/pilot",
    )
    panel_key = _panel_key(tmp_path)
    spec = ServiceSpec(
        target="org/pilot",
        account="acct",
        partition="part",
        run_root=tmp_path,
        image="img.sif",
        home=tmp_path,
        bot_login="bot",
        panel_key_file=str(panel_key),
    )
    submitted: list[str] = []
    job_ids = iter(["101", "102", "103"])

    def runner(argv, timeout_s):
        if argv[0] == "sbatch":
            submitted.append(" ".join(argv))
            return CommandResult(0, next(job_ids) + "\n", "")
        return CommandResult(0, "RUNNING\n", "")  # both holders alive

    compute = SlurmCompute(runner=runner)
    assert service_self_initiated(tmp_path, compute, spec, contract, NOW) == ("tsp", "101")
    assert "--agent-id agent-01" in submitted[0]
    # slot 2: dispatches concurrently with a DISTINCT identity
    assert service_self_initiated(tmp_path, compute, spec, contract, NOW + 60) == ("tsp", "102")
    assert "--agent-id agent-02" in submitted[1]
    # both slots occupied: the third asks is refused
    assert service_self_initiated(tmp_path, compute, spec, contract, NOW + 120) is None
    assert len(submitted) == 2
    # slot 1 lands and ends -> a slot frees, dispatch resumes as agent-01
    save_record(
        tmp_path,
        RunRecord(
            run_id="w1",
            run_job_id="101",
            target="org/pilot",
            task_title="t",
            state=ENDED,
            ending="negative-result",
            benchmark="tsp",
            agent_id="agent-01",
            created=NOW + 61,
        ),
        NOW + 200,
    )
    assert service_self_initiated(tmp_path, compute, spec, contract, NOW + 300) == ("tsp", "103")
    assert "--agent-id agent-01" in submitted[2]
    # the landed check is SLOT-SCOPED: agent-01's record must not have
    # cleared agent-02's still-live marker (terra #173 r1)
    from outerloop.tick import list_pendings

    assert "agent-02" in dict(list_pendings(tmp_path, "org/pilot"))


def _slots_contract(width: int) -> Any:
    from outerloop.contract import load_contract

    return load_contract(
        f"""
benchmarks:
  - {{name: tsp, command: c, metric: m, direction: min}}
budgets:
  gpu_hours_per_run: 1
  runs_per_week: 500
  attempt_cooldown_minutes: 0
  max_active_attempts: {width}
scope: {{allowed: [src/]}}
roadmap: docs/roadmap.md
""",
        "org/pilot",
    )


def _slots_spec(tmp_path: Path) -> Any:
    from outerloop.tick import ServiceSpec

    return ServiceSpec(
        target="org/pilot",
        account="acct",
        partition="part",
        run_root=tmp_path,
        image="img.sif",
        home=tmp_path,
        bot_login="bot",
        panel_key_file=str(_panel_key(tmp_path)),
    )


def test_operator_slots_choose_listed_agents(tmp_path: Path) -> None:
    """limits.toml slots pin self-initiated runs to the listed identities,
    in listed order, even above the contract's width; the width still caps
    concurrency, so slots never add capacity."""
    from outerloop.tick import service_self_initiated

    contract, spec = _slots_contract(2), _slots_spec(tmp_path)
    (tmp_path / "limits.toml").write_text(
        '[targets."org/pilot"]\nslots = ["agent-04", "agent-07", "agent-09"]\n'
    )
    submitted: list[str] = []
    job_ids = iter(["101", "102", "103"])

    def runner(argv, timeout_s):
        if argv[0] == "sbatch":
            submitted.append(" ".join(argv))
            return CommandResult(0, next(job_ids) + "\n", "")
        return CommandResult(0, "RUNNING\n", "")  # both holders alive

    compute = SlurmCompute(runner=runner)
    assert service_self_initiated(tmp_path, compute, spec, contract, NOW) == ("tsp", "101")
    assert "--agent-id agent-04" in submitted[0]
    assert service_self_initiated(tmp_path, compute, spec, contract, NOW + 60) == ("tsp", "102")
    assert "--agent-id agent-07" in submitted[1]
    # width 2 is full: agent-09 is listed and free, but slots add no capacity
    assert service_self_initiated(tmp_path, compute, spec, contract, NOW + 120) is None
    assert len(submitted) == 2


def test_list_pendings_is_delimited_by_target(tmp_path: Path) -> None:
    """org/pilot's marker scan must not absorb org/pilotx's markers ("/"
    encodes as "__" so a bare glob is prefix-ambiguous), nor any suffixed
    file that isn't a width-slot name (terra #173 r1), nor the LEGACY
    marker of a repo literally named pilot__agent-01 — "_" is legal in
    repo names, which is why the slot separator is "@" (terra #173 r2)."""
    from outerloop.tick import list_pendings, write_pending

    write_pending(tmp_path, "org/pilot", "tsp", "1", NOW, agent="agent-01")
    write_pending(tmp_path, "org/pilotx", "tsp", "2", NOW)
    write_pending(tmp_path, "org/pilotx", "tsp", "3", NOW, agent="agent-01")
    write_pending(tmp_path, "org/pilot", "tsp", "4", NOW, agent="not-a-slot")
    write_pending(tmp_path, "org/pilot__agent-01", "tsp", "5", NOW)
    got = [(agent, p["job_id"]) for agent, p in list_pendings(tmp_path, "org/pilot")]
    assert got == [("agent-01", "1")]
    [(_, marker)] = list_pendings(tmp_path, "org/pilot__agent-01")
    assert marker is not None and marker["job_id"] == "5"


def test_width_queued_slots_count_toward_weekly_budget(tmp_path: Path) -> None:
    """With one run left in runs_per_week, a width-2 target must not submit
    two attempts in the pre-record queue window (terra #173 r2)."""
    from outerloop.contract import load_contract
    from outerloop.tick import ServiceSpec, service_self_initiated

    contract = load_contract(
        """
benchmarks:
  - {name: tsp, command: c, metric: m, direction: min}
budgets:
  gpu_hours_per_run: 1
  runs_per_week: 1
  attempt_cooldown_minutes: 0
  max_active_attempts: 2
scope: {allowed: [src/]}
roadmap: docs/roadmap.md
""",
        "org/pilot",
    )
    panel_key = _panel_key(tmp_path)
    spec = ServiceSpec(
        target="org/pilot",
        account="acct",
        partition="part",
        run_root=tmp_path,
        image="img.sif",
        home=tmp_path,
        bot_login="bot",
        panel_key_file=str(panel_key),
    )
    job_ids = iter(["101", "102"])

    def runner(argv, timeout_s):
        if argv[0] == "sbatch":
            return CommandResult(0, next(job_ids) + "\n", "")
        return CommandResult(0, "RUNNING\n", "")

    compute = SlurmCompute(runner=runner)
    assert service_self_initiated(tmp_path, compute, spec, contract, NOW) == ("tsp", "101")
    # slot 2 is free, but the queued slot already spent the last weekly run
    assert service_self_initiated(tmp_path, compute, spec, contract, NOW + 60) is None


def test_width_never_launches_beside_a_steward_run(tmp_path: Path) -> None:
    """Width applies AMONG self-initiated slots; an active stewardship keeps
    its pre-width one-run-per-target exclusivity (terra #173 r1)."""
    from outerloop.contract import load_contract
    from outerloop.tick import ServiceSpec, service_self_initiated

    contract = load_contract(
        """
benchmarks:
  - {name: tsp, command: c, metric: m, direction: min}
budgets:
  gpu_hours_per_run: 1
  runs_per_week: 500
  max_active_attempts: 2
scope: {allowed: [src/]}
roadmap: docs/roadmap.md
""",
        "org/pilot",
    )
    spec = ServiceSpec(
        target="org/pilot",
        account="acct",
        partition="part",
        run_root=tmp_path,
        image="img.sif",
        home=tmp_path,
        bot_login="bot",
    )
    save_record(
        tmp_path,
        RunRecord(
            run_id="stew",
            target="org/pilot",
            task_title="t",
            state="running",
            agent_id="steward-01",
        ),
        now=NOW - 100,
    )
    compute = SlurmCompute(runner=lambda argv, timeout_s: CommandResult(0, "RUNNING\n", ""))
    assert service_self_initiated(tmp_path, compute, spec, contract, NOW) is None


def test_steward_waits_for_a_queued_width_slot(tmp_path: Path) -> None:
    """A slotted pending marker (width launch queued, record not written yet)
    blocks the steward lane the same way an active run does (terra #173 r1
    parity: the lane used to read only the legacy un-suffixed marker)."""
    from outerloop.contract import load_contract
    from outerloop.tick import ServiceSpec, effective_limits, service_steward, write_pending

    contract = load_contract(
        """
benchmarks:
  - {name: tsp, command: c, metric: m, direction: min}
budgets: {gpu_hours_per_run: 0, runs_per_week: 20}
scope: {allowed: [src/pilot/solvers/]}
steward: {allowed: [src/pilot/instances.py]}
roadmap: docs/roadmap.md
""",
        "org/pilot",
    )
    limits = effective_limits(contract.budgets)

    spec = ServiceSpec(
        target="org/pilot",
        account="a",
        partition="p",
        run_root=tmp_path,
        image="img.sif",
        home=tmp_path,
        steward_key_file="/k",
    )
    write_pending(tmp_path, "org/pilot", "tsp", "777", NOW, agent="agent-02")
    compute = SlurmCompute(runner=lambda argv, timeout_s: CommandResult(0, "RUNNING\n", ""))
    github = StewardIssueGitHub()
    assert service_steward(tmp_path, github, compute, spec, NOW + 60, contract, limits) is None
    assert github.comments_posted == []


def test_gpu_benchmark_refused_without_a_gpu_lane(tmp_path: Path) -> None:
    """A contract asking for GPUs on a deployment with no GPU lane must not
    launch: its evals would queue into jobs that can never run. With a lane,
    the launch proceeds and the climb job carries the lane coordinates."""
    from outerloop.contract import load_contract
    from outerloop.tick import ServiceSpec, service_self_initiated

    contract = load_contract(
        """
benchmarks:
  - {name: speedrun, command: c, metric: m, direction: min, gpus: 1, eval_minutes: 240}
budgets:
  gpu_hours_per_run: 60
  runs_per_week: 40
  attempt_cooldown_minutes: 0
scope: {allowed: [train.py]}
roadmap: docs/roadmap.md
""",
        "org/speedrun",
    )
    panel_key = _panel_key(tmp_path)

    def spec(gpu_partition: str) -> ServiceSpec:
        return ServiceSpec(
            target="org/speedrun",
            account="acct",
            partition="cpu",
            run_root=tmp_path,
            image="img.sif",
            home=tmp_path,
            bot_login="bot",
            panel_key_file=str(panel_key),
            gpu_partition=gpu_partition,
        )

    submitted: list[str] = []

    def runner(argv, timeout_s):
        if argv[0] == "sbatch":
            submitted.append(" ".join(argv))
            return CommandResult(0, "501\n", "")
        return CommandResult(0, "RUNNING\n", "")

    compute = SlurmCompute(runner=runner)
    assert service_self_initiated(tmp_path, compute, spec(""), contract, NOW) is None
    assert submitted == []
    assert service_self_initiated(tmp_path, compute, spec("gpu-large"), contract, NOW) == (
        "speedrun",
        "501",
    )


def test_gpu_benchmark_is_not_stewarded(tmp_path: Path) -> None:
    """A stewardship validates its rewrite in-job, inside the CPU work job:
    a GPU benchmark cannot be stewarded yet, lane or no lane (terra #174 r2)."""
    from outerloop.contract import load_contract
    from outerloop.tick import ServiceSpec, effective_limits, service_steward

    contract = load_contract(
        """
benchmarks:
  - {name: speedrun, command: c, metric: m, direction: min, gpus: 1, eval_minutes: 240}
budgets: {gpu_hours_per_run: 60, runs_per_week: 40}
scope: {allowed: [train.py]}
steward: {allowed: [eval/]}
roadmap: docs/roadmap.md
""",
        "org/speedrun",
    )
    limits = effective_limits(contract.budgets)
    github = StewardIssueGitHub(number=7, title="re-cut the val shard")

    spec = ServiceSpec(
        target="org/speedrun",
        account="a",
        partition="p",
        run_root=tmp_path,
        image="img.sif",
        home=tmp_path,
        steward_key_file="/k",
        gpu_partition="gpu-large",
    )
    submitted: list[list[str]] = []

    def runner(argv, timeout_s):
        submitted.append(list(argv))
        return CommandResult(0, "9\n", "")

    compute = SlurmCompute(runner=runner)
    assert service_steward(tmp_path, github, compute, spec, NOW, contract, limits) is None
    assert submitted == [] and github.comments_posted == []


def test_gpu_sibling_needs_the_lane_even_for_a_cpu_climb(tmp_path: Path) -> None:
    """The suite gate measures siblings: a CPU benchmark's climb on a
    contract with a GPU sibling still needs the GPU lane (terra #174 r3)."""
    from outerloop.contract import load_contract
    from outerloop.tick import ServiceSpec, _gpu_lane_error

    contract = load_contract(
        """
benchmarks:
  - {name: tsp, command: c, metric: m, direction: min}
  - {name: speedrun, command: s, metric: steps, direction: min, gpus: 1, eval_minutes: 240}
budgets: {gpu_hours_per_run: 60, runs_per_week: 40}
scope: {allowed: [src/]}
roadmap: docs/roadmap.md
""",
        "org/mixed",
    )

    def spec(gpu_partition: str) -> ServiceSpec:
        return ServiceSpec(
            target="org/mixed",
            account="acct",
            partition="cpu",
            run_root=tmp_path,
            image="img.sif",
            home=tmp_path,
            gpu_partition=gpu_partition,
        )

    assert "speedrun" in _gpu_lane_error(contract, "tsp", spec(""))
    assert _gpu_lane_error(contract, "tsp", spec("gpu-large")) == ""


def test_multi_node_benchmarks_need_an_uncontained_slurm_deployment(tmp_path: Path) -> None:
    """Any multi-node benchmark in the contract (the suite gate measures
    siblings) keeps attempts from launching where its jobs cannot run: in the
    jail, or on local compute."""
    from outerloop.contract import load_contract
    from outerloop.tick import ServiceSpec, _gpu_lane_error

    contract = load_contract(
        """
benchmarks:
  - {name: tsp, command: c, metric: m, direction: min}
  - {name: pretrain, command: t, metric: loss, direction: min, gpus: 8, nodes: 2,
     eval_minutes: 240}
budgets: {gpu_hours_per_run: 60, runs_per_week: 40}
scope: {allowed: [src/]}
roadmap: docs/roadmap.md
""",
        "org/mixed",
    )

    def spec(image: str, has_lanes: bool = True) -> ServiceSpec:
        return ServiceSpec(
            target="org/mixed",
            account="acct",
            partition="cpu",
            run_root=tmp_path,
            image=image,
            home=tmp_path,
            gpu_partition="gpu-large",
            has_lanes=has_lanes,
        )

    contained = _gpu_lane_error(contract, "tsp", spec("img.sif"))
    assert "pretrain" in contained and "contained" in contained
    assert "OUTERLOOP_UNCONTAINED=1" in contained
    assert "local compute" in _gpu_lane_error(contract, "tsp", spec("", has_lanes=False))
    assert _gpu_lane_error(contract, "tsp", spec("")) == ""


def _wake_spec(tmp_path: Path):
    from outerloop.tick import ServiceSpec

    return ServiceSpec(
        account="acct", partition="cpu-short", run_root=tmp_path, image="/img/a.sif", home=tmp_path
    )


def _sbatch_capture():
    submits: list[list[str]] = []

    def runner(argv, timeout_s):
        if argv[0] == "sbatch":
            submits.append(list(argv))
            return CommandResult(0, f"{9000 + len(submits)}\n", "")
        raise AssertionError(argv)

    return submits, SlurmCompute(runner=runner)


def test_arm_wake_submits_the_dependent_wake_and_hands_it_the_lease(
    tmp_path: Path, monkeypatch
) -> None:
    """A park submits its own wake at once, depending on the jobs it waits
    on — the same job and lease the sweep would use, only ~30 minutes
    (cadence + grace + cadence) earlier; arming is not a redelivery, so the
    stuck counter does not move. A re-parking wake job hands over its own
    lease; a lease held by someone else is respected."""
    from outerloop.tick import JobWakeDispatcher, arm_wake

    monkeypatch.setattr(
        "outerloop.tick._flight_command", lambda home, name, now, argv: " ".join(argv)
    )
    submits, compute = _sbatch_capture()
    dispatcher = JobWakeDispatcher(compute, _wake_spec(tmp_path), NOW)
    record = waiting_run(tmp_path, experiment_job_id="", stage={"afterany": "afterany:501:502"})
    assert arm_wake(tmp_path, record, dispatcher, NOW, holder_job_id="") == "9001"
    assert "--dependency=afterany:501:502" in submits[0]
    lease = read_lease(tmp_path, "r1")
    assert lease is not None and lease.holder == "wake-job:9001" and lease.holder_job_id == "9001"
    assert load_record(tmp_path, "r1").wake_attempts == 0

    # a wake job (55) re-parks: its own lease passes to the wake it arms
    handover = tmp_path / "handover"
    record = waiting_run(handover, experiment_job_id="", stage={"afterany": "afterany:601"})
    acquire_lease(handover, "r1", "wake-job:55", "55", now=NOW - 60)
    assert arm_wake(handover, record, dispatcher, NOW, holder_job_id="55") == "9002"
    lease = read_lease(handover, "r1")
    assert lease is not None and lease.holder_job_id == "9002"
    # a lease held by someone else (a tick mid-delivery) is respected: nothing armed
    other = waiting_run(
        handover, run_id="r2", experiment_job_id="", stage={"afterany": "afterany:7"}
    )
    acquire_lease(handover, "r2", "tick:host:1", "", now=NOW - 5)
    assert arm_wake(handover, other, dispatcher, NOW, holder_job_id="55") == ""
    assert len(submits) == 2
    assert load_record(handover, "r2").wake_attempts == 0


def test_sweep_leaves_an_armed_pending_wake_alone_however_old(tmp_path: Path) -> None:
    """A wake armed at park time waits in the queue as long as the evals run;
    an alive holder is never reaped by age."""
    waiting_run(tmp_path)
    acquire_lease(tmp_path, "r1", "wake-job:55", "55", now=NOW - 3 * 3600)
    slurm = FakeSlurm(states={"100": "RUNNING", "55": "PENDING"}, reasons={"55": "Dependency"})
    report, dispatcher = run_tick(tmp_path, slurm)
    assert dispatcher.dispatched == [] and report.reaped_leases == ()


def test_sweep_reaps_an_armed_wake_slurm_will_never_start(tmp_path: Path) -> None:
    """The cluster does not kill jobs whose dependency can never be satisfied: such a
    wake would hold the lease forever. The sweep cancels it, reaps the lease,
    and redelivers — in the same tick."""
    waiting_run(tmp_path)
    acquire_lease(tmp_path, "r1", "wake-job:55", "55", now=NOW - 60)
    slurm = FakeSlurm(
        states={"100": "COMPLETED", "55": "PENDING"}, reasons={"55": "DependencyNeverSatisfied"}
    )
    report, dispatcher = run_tick(tmp_path, slurm)
    assert slurm.cancelled == ["55"]
    assert report.reaped_leases == ("r1",)
    assert woke(dispatcher) == ["r1"]


def test_sweep_gives_a_dependency_pending_wake_the_grace_window(tmp_path: Path) -> None:
    """Dependencies all terminal but the wake still pending on them: the grace
    window runs from when the sweep first saw that, then it is redelivered."""
    from outerloop.tick import tick as tick_fn

    waiting_run(tmp_path, terminal_seen=0.0)
    acquire_lease(tmp_path, "r1", "wake-job:55", "55", now=NOW - 60)
    slurm = FakeSlurm(states={"100": "COMPLETED", "55": "PENDING"}, reasons={"55": "Dependency"})
    from fakes import RecordingDispatcher as RD

    d = RD()
    tick_fn(tmp_path, slurm.compute(), d, now=NOW, min_tick_s=0)
    assert woke(d) == [] and slurm.cancelled == []
    assert load_record(tmp_path, "r1").terminal_seen == NOW
    tick_fn(tmp_path, slurm.compute(), d, now=NOW + GRACE + 1, min_tick_s=0)
    assert slurm.cancelled == ["55"] and woke(d) == ["r1"]


def test_wake_spec_round_trips_and_is_absent_when_wakes_are_dry(tmp_path: Path) -> None:
    from outerloop.tick import load_wake_spec, remove_wake_spec, write_wake_spec

    assert load_wake_spec(tmp_path) is None
    spec = _wake_spec(tmp_path)
    write_wake_spec(tmp_path, spec)
    assert load_wake_spec(tmp_path) == spec
    remove_wake_spec(tmp_path)
    assert load_wake_spec(tmp_path) is None
    (tmp_path / "wake-spec.json").write_text("not json")
    assert load_wake_spec(tmp_path) is None


def test_arm_wake_skips_a_park_with_nothing_to_depend_on(tmp_path: Path, monkeypatch) -> None:
    """A checkpoint sleep or blind park has no jobs: an armed wake would run
    at once instead of at the deadline floor, so nothing is armed."""
    from outerloop.tick import JobWakeDispatcher, arm_wake

    monkeypatch.setattr(
        "outerloop.tick._flight_command", lambda home, name, now, argv: " ".join(argv)
    )
    record = waiting_run(tmp_path, experiment_job_id="", stage={"afterany": ""})
    submits, compute = _sbatch_capture()
    dispatcher = JobWakeDispatcher(compute, _wake_spec(tmp_path), NOW)
    assert arm_wake(tmp_path, record, dispatcher, NOW, holder_job_id="") == ""
    assert submits == [] and read_lease(tmp_path, "r1") is None


def test_sweep_keeps_a_wake_it_could_not_cancel(tmp_path: Path) -> None:
    """Redelivery waits for a cancellation Slurm confirms: a wake still pending
    after scancel would otherwise run beside its replacement."""
    waiting_run(tmp_path)
    acquire_lease(tmp_path, "r1", "wake-job:55", "55", now=NOW - 60)
    slurm = FakeSlurm(
        states={"100": "COMPLETED", "55": "PENDING"},
        reasons={"55": "DependencyNeverSatisfied"},
        cancel_sticks=False,
    )
    report, dispatcher = run_tick(tmp_path, slurm)
    assert slurm.cancelled == ["55"]
    assert report.reaped_leases == () and dispatcher.dispatched == []


def test_sync_is_serviced_even_without_followup_servicing(tmp_path: Path, monkeypatch) -> None:
    """service_syncs runs from the tick when service_spec is set, regardless
    of github/contract — the gate the review flagged."""
    import outerloop.tick as tick_mod

    calls = []
    monkeypatch.setattr(
        tick_mod,
        "service_syncs",
        lambda root, spec, now, records=None: calls.append((root, spec, now)),
    )
    spec = tick_mod.ServiceSpec(
        account="a",
        partition="cpu-short",
        run_root=tmp_path,
        image="/img.sif",
        home=Path("/home/x/autoresearch"),
        target="org/pilot",
        pat_file="/tmp/pat",
    )
    # github=None: follow-up/board servicing is OFF, but sync must still run
    tick_mod.tick(
        tmp_path,
        FakeSlurm(states={}).compute(),
        RecordingDispatcher(),
        now=1000.0,
        github=cast(GitHubClient, None),
        service_spec=spec,
    )
    assert calls and calls[0][1] is spec


def test_service_syncs_fetches_for_live_sessions(tmp_path: Path, monkeypatch) -> None:
    """A live running run's sync request gets a pinned-URL fetch and a
    done stamp; ended runs and unrequested workspaces are untouched."""
    import subprocess

    from outerloop.runstate import RunRecord, run_dir, save_record
    from outerloop.syscall import SYSCALL_DIR, sync_requested
    from outerloop.tick import service_syncs

    def _g(cwd, *args):
        return subprocess.run(
            ["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True
        ).stdout

    seed = tmp_path / "seed"
    (seed / "docs").mkdir(parents=True)
    (seed / "docs" / "a.md").write_text("v1\n")
    _g(tmp_path, "init", "-q", "-b", "main", str(seed))
    _g(seed, "-c", "user.name=t", "-c", "user.email=t@t", "add", "-A")
    _g(seed, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "seed")
    bare = tmp_path / "origin.git"
    _g(tmp_path, "clone", "-q", "--bare", str(seed), str(bare))

    record = RunRecord(
        run_id="r-live",
        target="org/pilot",
        task_title="t",
        state="running",
        benchmark="tsp",
    )
    save_record(tmp_path, record, 1.0)
    ws = run_dir(tmp_path, "r-live") / "ws"
    ws.parent.mkdir(parents=True, exist_ok=True)
    _g(tmp_path, "clone", "-q", str(bare), str(ws))
    (ws / SYSCALL_DIR).mkdir()
    (ws / SYSCALL_DIR / "sync-request").touch()

    # main moves after the clone
    mover = tmp_path / "mover"
    _g(tmp_path, "clone", "-q", str(bare), str(mover))
    (mover / "docs" / "b.md").write_text("new\n")
    _g(mover, "-c", "user.name=t", "-c", "user.email=t@t", "add", "-A")
    _g(mover, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "moves")
    _g(mover, "push", "-q", "origin", "main")

    class Spec:
        pat_file = ""
        github_app_file = ""

    monkeypatch.setattr(
        "outerloop.tick.forge_from_env",
        lambda *a, **k: SimpleNamespace(
            credential=lambda: None, clone_url=lambda target: str(bare)
        ),
    )
    service_syncs(tmp_path, Spec(), 2.0)
    assert sync_requested(ws) is None  # done stamped
    assert _g(ws, "show", "origin/main:docs/b.md").strip() == "new"


def test_followup_spec_needs_placement_defaults_and_a_bot_login(
    monkeypatch: Any, tmp_path: Path
) -> None:
    """The followup service comes up without account/partition in both modes
    (#300): on Slurm, empty ones use the cluster's default association and
    partition, as `start` already allows; under OUTERLOOP_COMPUTE=local
    subprocess jobs have no placement at all. Set, the account passes through.
    No built-in identity (#298): Slurm mode needs OUTERLOOP_BOT_LOGIN."""
    from outerloop.tick import _service_spec_from_env

    image = tmp_path / "agent.sif"
    image.write_text("")
    pat = tmp_path / "pat"
    pat.write_text("t")
    env = {
        "OUTERLOOP_PAT_FILE": str(pat),
        "OUTERLOOP_IMAGE": str(image),
        "OUTERLOOP_HOME": str(tmp_path),
        "OUTERLOOP_TARGET": "org/repo",
        "OUTERLOOP_BOT_LOGIN": "agentic-learning-bot",
    }
    import outerloop.tick as tick_mod

    monkeypatch.setattr(tick_mod.os, "environ", env)
    _github, spec = _service_spec_from_env(tmp_path)
    assert spec is not None  # slurm mode, no account, no partition
    assert spec.account == "" and spec.partition == ""
    env["OUTERLOOP_ACCOUNT"] = "acct"
    _github, spec = _service_spec_from_env(tmp_path)
    assert spec is not None
    assert spec.account == "acct" and spec.partition == ""
    del env["OUTERLOOP_ACCOUNT"]
    del env["OUTERLOOP_BOT_LOGIN"]
    assert _service_spec_from_env(tmp_path) == (None, None)  # no built-in identity
    env["OUTERLOOP_BOT_LOGIN"] = "someone[bot]"
    _github, spec = _service_spec_from_env(tmp_path)
    assert spec is not None and spec.bot_login == "someone[bot]"
    env["OUTERLOOP_COMPUTE"] = "local"
    _github, spec = _service_spec_from_env(tmp_path)
    assert spec is not None
    assert spec.account == "" and spec.partition == ""


def test_an_accepted_isolation_gap_is_said_once_when_contained(
    monkeypatch: Any, tmp_path: Path, caplog: Any
) -> None:
    """An enroot opt-in lets jails run without a wall Apptainer's keep on
    machines where enroot cannot build it; the loop says so once, as it does
    for running uncontained. Apptainer, or no opt-in, says nothing."""
    import logging

    import outerloop.tick as tick_mod
    from outerloop.tick import _service_spec_from_env

    image = tmp_path / "agent.sqsh"
    image.write_text("")
    pat = tmp_path / "pat"
    pat.write_text("t")
    env = {
        "OUTERLOOP_PAT_FILE": str(pat),
        "OUTERLOOP_IMAGE": str(image),
        "OUTERLOOP_HOME": str(tmp_path),
        "OUTERLOOP_TARGET": "org/repo",
        "OUTERLOOP_BOT_LOGIN": "bot",
        "OUTERLOOP_CONTAINER_RUNTIME": "enroot",
    }
    monkeypatch.setattr(tick_mod.os, "environ", env)
    monkeypatch.setattr(tick_mod, "_GAP_WARNED", False)
    with caplog.at_level(logging.WARNING):
        assert _service_spec_from_env(tmp_path)[1] is not None
    assert "OUTERLOOP_ENROOT" not in caplog.text
    env["OUTERLOOP_ENROOT_SHARED_PROCESSES"] = "1"
    with caplog.at_level(logging.WARNING):
        _service_spec_from_env(tmp_path)
        _service_spec_from_env(tmp_path)
    said = "OUTERLOOP_ENROOT_SHARED_PROCESSES=1: where enroot cannot give a jail its own"
    assert caplog.text.count(said) == 1


def test_resume_gate_needs_only_the_containment_choice(
    monkeypatch: Any, tmp_path: Path, capsys: Any
) -> None:
    """The resume gate accepts empty account/partition under
    OUTERLOOP_COMPUTE=local (terra #223: locally dispatched wakes died at
    the parser) and on Slurm (#300: the cluster's defaults apply). Proof of
    admission: the CLI proceeds far enough to complain about the missing
    parked run, not about the placement. The dispatch settings come from the
    backend, so the only thing the parser insists on is the containment
    choice: an image that exists, or --uncontained."""
    import sys

    import pytest

    import outerloop.attempt as attempt_mod

    image = tmp_path / "agent.sif"
    image.write_text("")
    pat = tmp_path / "pat"
    pat.write_text("t")
    pat.chmod(0o600)
    argv = [
        "attempt",
        "--resume",
        "r-x",
        "--run-root",
        str(tmp_path),
        "--image",
        str(image),
        "--pat-file",
        str(pat),
    ]
    monkeypatch.delenv("OUTERLOOP_ACCOUNT", raising=False)
    monkeypatch.delenv("OUTERLOOP_PARTITION", raising=False)
    monkeypatch.setattr(sys, "argv", argv)

    monkeypatch.setenv("OUTERLOOP_COMPUTE", "local")
    # past the placement gate, the resume proceeds to the record read and
    # fails THERE (no parked run in this tmp root) — proof of admission
    with pytest.raises(FileNotFoundError, match=r"state\.json"):
        attempt_mod.main()
    assert "needs --image" not in capsys.readouterr().err

    # Slurm mode, no account, no partition: admitted the same way
    monkeypatch.delenv("OUTERLOOP_COMPUTE", raising=False)
    with pytest.raises(FileNotFoundError, match=r"state\.json"):
        attempt_mod.main()
    assert "needs --image" not in capsys.readouterr().err

    # an image path that is not a file is refused by the parser itself
    missing = str(tmp_path / "missing.sif")
    monkeypatch.setattr(sys, "argv", [(missing if a == str(image) else a) for a in argv])
    with pytest.raises(SystemExit):
        attempt_mod.main()
    assert "is not a file" in capsys.readouterr().err
    # --uncontained instead of an image: admitted the same way
    monkeypatch.setattr(
        sys, "argv", [a for a in argv if a not in ("--image", str(image))] + ["--uncontained"]
    )
    with pytest.raises(FileNotFoundError, match=r"state\.json"):
        attempt_mod.main()


def test_fresh_climb_dispatches_without_account_or_partition(
    monkeypatch: Any, tmp_path: Path
) -> None:
    """The fresh climb always builds its dispatch settings (#300): with no
    --account and no --partition the settings carry the empty placement
    (JobSpec then omits both flags, Slurm applies its defaults); a set account
    passes through; --uncontained without an image dispatches the same way;
    an image path that is not a file is refused by the parser. main() is
    halted right past the gate with a BaseException, which the run's
    `except Exception` containment does not swallow."""
    import sys

    import pytest

    import outerloop.attempt as attempt_mod

    class _Stop(BaseException):
        pass

    image = tmp_path / "agent.sif"
    image.write_text("")
    for name in ("pat", "key"):
        f = tmp_path / name
        f.write_text("t")
        f.chmod(0o600)
    argv = [
        "attempt",
        "--target",
        "org/repo",
        "--benchmark",
        "b",
        "--run-root",
        str(tmp_path),
        "--image",
        str(image),
        "--pat-file",
        str(tmp_path / "pat"),
        "--key-file",
        str(tmp_path / "key"),
        "--min-free-gb",
        "0",
    ]
    for name in ("OUTERLOOP_COMPUTE", "OUTERLOOP_ACCOUNT", "OUTERLOOP_PARTITION"):
        monkeypatch.delenv(name, raising=False)
    seen: dict[str, Any] = {}

    def fake_dispatch_settings(args: Any) -> Any:
        seen["dispatch_args"] = (args.account, args.partition)
        raise _Stop

    def fake_live_attempt(**kwargs: Any) -> Any:
        seen["live_dispatch"] = kwargs["dispatch"]
        raise _Stop

    monkeypatch.setattr(attempt_mod, "_dispatch_settings", fake_dispatch_settings)
    monkeypatch.setattr(attempt_mod, "live_attempt", fake_live_attempt)
    monkeypatch.setattr(attempt_mod, "build_harness", lambda *a, **k: None)

    # no account, no partition: dispatched with the empty placement
    monkeypatch.setattr(sys, "argv", argv)
    with pytest.raises(_Stop):
        attempt_mod.main()
    assert seen.pop("dispatch_args") == ("", "")
    assert "live_dispatch" not in seen

    # a set account passes through
    monkeypatch.setattr(sys, "argv", [*argv, "--account", "acct"])
    with pytest.raises(_Stop):
        attempt_mod.main()
    assert seen.pop("dispatch_args") == ("acct", "")

    # --uncontained, no image: dispatched all the same (the backend decides)
    monkeypatch.setattr(
        sys, "argv", [a for a in argv if a not in ("--image", str(image))] + ["--uncontained"]
    )
    with pytest.raises(_Stop):
        attempt_mod.main()
    assert seen.pop("dispatch_args") == ("", "")
    # an image path that is not a file is refused by the parser
    missing = str(tmp_path / "missing.sif")
    monkeypatch.setattr(sys, "argv", [(missing if a == str(image) else a) for a in argv])
    with pytest.raises(SystemExit):
        attempt_mod.main()
    assert seen == {}


def test_local_jobs_inherit_the_config_env(tmp_path: Path, monkeypatch: Any) -> None:
    """LocalCompute's job-env scrub passes OUTERLOOP_*/REVIEW_HERMES_*
    through as a prefix rule — a locally submitted wake must arrive still in
    local mode (terra #223), and enumerated names are how flags die."""
    from outerloop.compute import LocalCompute

    monkeypatch.setenv("OUTERLOOP_COMPUTE", "local")
    monkeypatch.setenv("OUTERLOOP_AUTHOR_BACKEND", "codex")
    monkeypatch.setenv("REVIEW_HERMES_REPO", "/x/hermes")
    monkeypatch.setenv("APPTAINERENV_EVIL", "1")
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-live")
    monkeypatch.setenv("OUTERLOOP_BOT_PAT", "github_pat_secret")
    monkeypatch.setenv("OUTERLOOP_PANEL_KEY", "sk-ant-secret")
    monkeypatch.setenv("OUTERLOOP_CODEX_KEY_FILE", "/keys/codex")
    out = tmp_path / "env.txt"
    from outerloop.compute import JobSpec

    LocalCompute().submit(
        JobSpec(
            job_name="envprobe",
            account="",
            partition="",
            time_minutes=1,
            command="env",
            output=str(out),
        )
    )
    dumped = out.read_text()
    assert "OUTERLOOP_COMPUTE=local" in dumped
    assert "OUTERLOOP_AUTHOR_BACKEND=codex" in dumped
    assert "REVIEW_HERMES_REPO=/x/hermes" in dumped
    assert "APPTAINERENV_EVIL" not in dumped  # would cross --cleanenv
    assert "OPENROUTER_API_KEY" not in dumped  # raw secrets never pass
    # secret-VALUED names under the prefix are excluded; path names survive
    assert "OUTERLOOP_BOT_PAT" not in dumped
    assert "OUTERLOOP_PANEL_KEY" not in dumped
    assert "OUTERLOOP_CODEX_KEY_FILE=/keys/codex" in dumped


def test_loop_cadence_is_clamped_finite(monkeypatch: Any) -> None:
    """--cadence-min inf must not OverflowError out of the loop after one
    tick (terra #223): the PRODUCTION clamp bounds to [60s, 24h] and defers
    non-positive values to the env knob."""
    import math

    from outerloop.tick import _loop_cadence_s

    monkeypatch.setenv("OUTERLOOP_CADENCE_MIN", "45")
    for raw, expect in ((math.inf, 24 * 3600.0), (0.0001, 60.0), (30.0, 1800.0)):
        clamped = _loop_cadence_s(raw)
        assert clamped == expect
        assert math.isfinite(clamped)
    assert _loop_cadence_s(0.0) == 45 * 60  # non-positive defers to the env


def test_sweep_redelivers_an_armed_wake_the_site_moved_off_its_partition(tmp_path: Path) -> None:
    """The site can shift a pending job to a lower-tier catch-all partition where
    it starves (2026-09-02: wake 16787511 sat on `all` for hours). A holder
    whose partition is not the recipe's is treated as lost: cancelled, lease
    reaped, redelivered onto the right partition — in the same tick."""
    from dataclasses import replace as dc_replace

    from outerloop.tick import write_wake_spec

    waiting_run(tmp_path)
    acquire_lease(tmp_path, "r1", "wake-job:55", "55", now=NOW - 60)
    write_wake_spec(
        tmp_path, dc_replace(_wake_spec(tmp_path), partition="cpu-short", job_partition="")
    )
    slurm = FakeSlurm(
        states={"100": "COMPLETED", "55": "PENDING"},
        reasons={"55": "Priority"},
        partitions={"55": "all"},
    )
    report, dispatcher = run_tick(tmp_path, slurm)
    assert slurm.cancelled == ["55"]
    assert report.reaped_leases == ("r1",)
    assert woke(dispatcher) == ["r1"]

    # relocated but its dependencies still RUN: nothing to redeliver, no cancel
    waiting_run(tmp_path, run_id="r3", experiment_job_id="300")
    acquire_lease(tmp_path, "r3", "wake-job:77", "77", now=NOW - 60)
    slurm3 = FakeSlurm(
        states={"300": "RUNNING", "77": "PENDING"},
        reasons={"77": "Dependency"},
        partitions={"77": "cs"},
    )
    _r3, d3 = run_tick(tmp_path, slurm3, now=NOW + 2, min_tick_s=0)
    assert "77" not in slurm3.cancelled and d3.dispatched == []

    # relocated, dependencies terminal, but seen terminal only now: the grace
    # window runs first (stamped), the cancel comes a tick later
    waiting_run(tmp_path, run_id="r4", terminal_seen=0.0, experiment_job_id="400")
    acquire_lease(tmp_path, "r4", "wake-job:88", "88", now=NOW - 60)
    slurm4 = FakeSlurm(
        states={"400": "COMPLETED", "88": "PENDING"},
        reasons={"88": "Priority"},
        partitions={"88": "cs"},
    )
    _r4, d4 = run_tick(tmp_path, slurm4, now=NOW + 3, min_tick_s=0)
    assert "88" not in slurm4.cancelled and d4.dispatched == []
    assert load_record(tmp_path, "r4").terminal_seen == NOW + 3
    _r4b, d4b = run_tick(tmp_path, slurm4, now=NOW + 3 + GRACE + 1, min_tick_s=0)
    assert slurm4.cancelled == ["88"] and woke(d4b) == ["r4"]

    # the same partition is not a move: the grace path stands (no cancel yet)
    waiting_run(tmp_path, run_id="r2", terminal_seen=0.0, experiment_job_id="200")
    acquire_lease(tmp_path, "r2", "wake-job:66", "66", now=NOW - 60)
    slurm2 = FakeSlurm(
        states={"200": "COMPLETED", "66": "PENDING"},
        reasons={"66": "Dependency"},
        partitions={"66": "cpu-short"},
    )
    _report2, dispatcher2 = run_tick(tmp_path, slurm2, now=NOW + 1, min_tick_s=0)
    assert "66" not in slurm2.cancelled and dispatcher2.dispatched == []


def test_moved_off_partition_matches_lists_by_membership(tmp_path: Path) -> None:
    from dataclasses import replace as dc_replace

    from outerloop.tick import _moved_off_partition, write_wake_spec

    write_wake_spec(
        tmp_path,
        dc_replace(_wake_spec(tmp_path), partition="cpu-short,cpu-preempt", job_partition=""),
    )
    slurm = FakeSlurm(partitions={"1": "cpu-short", "2": "cpu-short,all", "3": "all", "4": ""})
    c = slurm.compute()
    assert _moved_off_partition(tmp_path, c, "1") is None  # holds one we asked for
    assert _moved_off_partition(tmp_path, c, "2") is None  # list overlaps
    assert _moved_off_partition(tmp_path, c, "3") == ("all", "cpu-short,cpu-preempt")
    assert _moved_off_partition(tmp_path, c, "4") is None  # unknown is not moved


def test_jobs_run_the_installed_interpreter_outside_a_checkout(tmp_path: Path) -> None:
    """From a source checkout a job runs `uv run python`, which resolves the
    project's environment. From the local loop's plain home there is no
    project, so the job runs this interpreter, where the package is (#288)."""
    import sys

    from outerloop.tick import _interpreter

    assert _interpreter(tmp_path) == [sys.executable]
    (tmp_path / "pyproject.toml").write_text("[project]\nname = 'x'\n")
    assert _interpreter(tmp_path) == ["uv", "run", "python"]


def test_uncontained_runs_without_an_image_in_local_or_opt_in_slurm_mode(
    monkeypatch: Any, tmp_path: Path
) -> None:
    """No Apptainer image: local mode comes up uncontained (#289); on a cluster
    only the explicit OUTERLOOP_UNCONTAINED=1 opt-in does, even with an image
    on disk. The panel stays opt-in in both, and no job inherits a missing image."""
    from outerloop.tick import _containment, _service_spec_from_env

    image = tmp_path / "agent.sif"
    image.write_text("")
    pat = tmp_path / "pat"
    pat.write_text("t")
    env = {
        "OUTERLOOP_PAT_FILE": str(pat),
        "OUTERLOOP_IMAGE": str(tmp_path / "missing.sif"),
        "OUTERLOOP_HOME": str(tmp_path),
        "OUTERLOOP_TARGET": "org/repo",
        "OUTERLOOP_BOT_LOGIN": "agentic-learning-bot",
    }
    import outerloop.tick as tick_mod

    monkeypatch.setattr(tick_mod.os, "environ", env)
    assert _service_spec_from_env(tmp_path) == (None, None)  # slurm: image required
    env["OUTERLOOP_COMPUTE"] = "local"
    _github, spec = _service_spec_from_env(tmp_path)
    assert spec is not None and spec.image == "" and spec.panel == ""  # judge is opt-in
    assert "OUTERLOOP_IMAGE" not in env  # the jobs do not inherit a missing image
    assert _containment(spec.image) == ["--uncontained"]
    assert _containment("/img/a.sif") == ["--image", "/img/a.sif"]
    env["OUTERLOOP_PANEL_UNCONTAINED"] = "1"
    _github, spec = _service_spec_from_env(tmp_path)
    assert spec is not None and spec.panel == "verify,review"

    # a cluster: no silent fallback, only the explicit opt-in
    del env["OUTERLOOP_COMPUTE"]
    del env["OUTERLOOP_PANEL_UNCONTAINED"]
    env["OUTERLOOP_IMAGE"] = str(tmp_path / "missing.sif")
    for value in ("0", "", "yes"):
        env["OUTERLOOP_UNCONTAINED"] = value
        assert _service_spec_from_env(tmp_path) == (None, None)
    env["OUTERLOOP_UNCONTAINED"] = "1"
    env["OUTERLOOP_IMAGE"] = str(image)  # an image on disk does not override the opt-in
    _github, spec = _service_spec_from_env(tmp_path)
    assert spec is not None and spec.image == "" and spec.panel == ""  # judge is opt-in
    assert "OUTERLOOP_IMAGE" not in env
    assert _containment(spec.image) == ["--uncontained"]
    env["OUTERLOOP_PANEL_UNCONTAINED"] = "1"
    _github, spec = _service_spec_from_env(tmp_path)
    assert spec is not None and spec.panel == "verify,review"


def _qrow(
    job_id: str, name: str, state: str, reason: str = "None", gpus: int = 8
) -> dict[str, str]:
    return {
        "id": job_id,
        "name": name,
        "state": state,
        "elapsed": "0:00",
        "partition": "gpu-large",
        "submitted": "2026-09-06T00:00:00",
        "reason": reason,
        "gres": f"gres/gpu:{gpus}" if gpus else "N/A",
    }


def test_cancel_on_end_cancels_an_ended_runs_pending_launches(tmp_path: Path) -> None:
    """A run that ended while its author's launches are still queued or running
    has nothing to read their results: the sweep cancels them, once."""
    from outerloop.runstate import ENDED
    from outerloop.tick import cancel_ended_launches

    stage = {"phase": "author-sleep", "afterany": "afterany:7:8", "launch_afterany": "afterany:7:8"}
    waiting_run(tmp_path, "r9", state=ENDED, ending="merged", stage=stage, updated=NOW - 60)
    waiting_run(
        tmp_path, "r8", state=ENDED, ending="merged", stage=stage, updated=NOW - 30 * 86400
    )  # long ago
    slurm = FakeSlurm(states={"7": "PENDING", "8": "COMPLETED"})
    # a failed scancel leaves the run unstamped, so the next tick tries again
    slurm.cancel_fails = True
    assert cancel_ended_launches(tmp_path, slurm.compute(), NOW) == []
    assert "launches_cancelled" not in load_record(tmp_path, "r9").stage
    slurm.cancel_fails = False
    assert cancel_ended_launches(tmp_path, slurm.compute(), NOW) == ["7"]
    assert slurm.cancelled == ["7"]
    assert load_record(tmp_path, "r9").stage["launches_cancelled"] is True
    assert load_record(tmp_path, "r8").stage["launches_cancelled"] is True  # stamped, never queried
    # once: the stamp keeps an ended run from being queried again
    slurm.states["7"] = "PENDING"
    assert cancel_ended_launches(tmp_path, slurm.compute(), NOW + 1) == []
    assert slurm.cancelled == ["7"]
    # dry run reports, cancels nothing, stamps nothing
    waiting_run(tmp_path, "r7", state=ENDED, ending="merged", stage=stage, updated=NOW - 60)
    slurm.states["7"] = "RUNNING"  # a running launch of an ended run holds GPUs for nothing
    assert cancel_ended_launches(tmp_path, slurm.compute(), NOW, dry_run=True) == ["7"]
    assert (
        slurm.cancelled == ["7"] and "launches_cancelled" not in load_record(tmp_path, "r7").stage
    )


def test_a_tick_warms_the_targets_seed_cache(tmp_path: Path, monkeypatch) -> None:
    """The scheduled tick itself, not just the service: with a GitHub client and
    a target, one tick warms the seed from the default branch."""
    from outerloop.tick import ServiceSpec, tick

    seen: list = []

    def fake_warm(root, target, gh, ref, **kw):
        seen.append((target, ref))
        return "warmed"

    monkeypatch.setattr("outerloop.evalcache.warm", fake_warm)

    class G:
        def default_branch(self, repo):
            return "main"

        def get_file_content(self, repo, path, ref):
            return None  # no contract: the launch lanes stop after the gate

    spec = ServiceSpec(
        target="org/pilot",
        account="a",
        partition="p",
        run_root=tmp_path,
        image="img.sif",
        home=tmp_path,
    )

    def runner(argv, timeout_s):
        if argv[0] == "squeue":
            return CommandResult(0, "", "")
        raise AssertionError("no slurm calls expected")

    tick(
        tmp_path,
        SlurmCompute(runner=runner),
        RecordingDispatcher(),
        now=NOW,
        github=G(),
        service_spec=spec,
    )
    assert seen == [("org/pilot", "main")]


@pytest.mark.parametrize("at_cap", [False, True])
def test_submitted_review_candidate_sweep(tmp_path: Path, at_cap: bool) -> None:
    from outerloop.runstate import MAX_WAKE_ATTEMPTS

    waiting_run(
        tmp_path,
        pr_url="https://github.com/org/repo/pull/9",
        wake_attempts=MAX_WAKE_ATTEMPTS if at_cap else 0,
        stage={"phase": "candidate", "submitted": True, "afterany": "afterany:100"},
    )
    report, dispatcher = run_tick(tmp_path, FakeSlurm(states={"100": "COMPLETED"}))
    record = load_record(tmp_path, "r1")
    if at_cap:
        assert report.stuck == ("r1",) and not dispatcher.dispatched
        assert record.state == ENDED and record.ending == STUCK
    else:
        assert not report.stuck and len(dispatcher.dispatched) == 1
        assert dispatcher.dispatched[0][0] == "r1"
        assert record.state == PARKED and record.wake_attempts == 1


def test_terminal_finish_preserves_live_launches_for_common_cancellation(tmp_path):
    from typing import cast

    from outerloop.attempt import _finish_attempt
    from outerloop.contract import load_contract
    from outerloop.github import GitHubClient, Workspace
    from outerloop.harness import SessionResult
    from outerloop.orchestrator import AttemptResult, RunConfig
    from outerloop.tick import cancel_ended_launches

    config = RunConfig(target="org/pilot", benchmark="tsp")
    contract = load_contract(
        """
benchmarks:
  - {name: tsp, command: 'echo score=1', metric: score, direction: min}
budgets: {gpu_hours_per_run: 1, runs_per_week: 1}
scope: {allowed: [src/]}
roadmap: docs/roadmap.md
""",
        config.target,
    )
    record = RunRecord(
        run_id="end",
        task_title="end this run",
        target=config.target,
        benchmark="tsp",
        state="parked",
        stage={"phase": "author-sleep", "afterany": "afterany:7:8"},
    )
    save_record(tmp_path, record, NOW)
    directory = tmp_path / "runs" / record.run_id
    session = SessionResult(
        stop_reason="end_turn",
        is_error=False,
        cost_usd=0,
        num_turns=1,
        session_id="s1",
        final_text="End report",
        transcript_path="",
    )
    _finish_attempt(
        result=AttemptResult(
            outcome="no-improvement", session=session, note="ended without a submit"
        ),
        ws=Workspace(root=directory),
        workspace=directory,
        run_root=tmp_path,
        run_dir=directory,
        run_id=record.run_id,
        record=record,
        config=config,
        contract=contract,
        github=cast(GitHubClient, None),
        now=NOW,
        secrets=(),
        base_branch="main",
        base_sha="base",
        issue_number=0,
        line_ref="",
        date="2026-09-12",
    )
    slurm = FakeSlurm(states={"7": "PENDING", "8": "COMPLETED"})
    assert cancel_ended_launches(tmp_path, slurm.compute(), NOW) == ["7"]
    assert load_record(tmp_path, record.run_id).stage["launches_cancelled"] is True


class QuietPRGitHub:
    """A quiet open PR on org/repo based on 'base': empty discussion, green
    checks, head containing the base tip. Sweep tests subclass and vary what
    their behaviour needs."""

    def __init__(self):
        self.pr = {
            "state": "open",
            "head": {"sha": "head"},
            "base": {"sha": "base", "ref": "main"},
        }

    def clone_url(self, target):
        return f"https://github.com/{target}.git"

    def credential(self):
        return None

    def secrets(self):
        return ()

    def default_branch(self, repo):
        return "main"

    def head_contains(self, repo, base, head):
        return True

    def branch_sha(self, repo, branch):
        assert (repo, branch) == ("org/repo", "main")
        return "base"

    def get_pull_request(self, *args):
        return self.pr

    def list_comments(self, *args):
        return []

    def list_pr_reviews(self, *args):
        return []

    def list_pr_review_comments(self, *args):
        return []

    def list_check_runs(self, *args):
        return []


@pytest.mark.parametrize("event", ["comment", "base", "merged", "closed"])
def test_sweep_pr_events_use_one_wake(tmp_path, event):
    from ledger_fake import LedgerGitHub
    from outerloop.inbox import pending
    from outerloop.runstate import run_dir
    from outerloop.tick import sweep

    # agent_id is fixed: the steward/agent split only names a merge-refusal
    # reason (never asserted here) and this PR is unblessed anyway
    record = waiting_run(
        tmp_path,
        experiment_job_id="",
        deadline=0,
        pr_url="https://github.com/org/repo/pull/9",
        agent_id="agent-01",
        stage={"base_sha": "old"},
    )

    class GitHub(LedgerGitHub):
        def head_contains(self, repo, base, head):
            return base != "new"

        def branch_sha(self, repo, branch):
            assert (repo, branch) == ("org/repo", "main")
            return "new" if event == "base" else "old"

        def get_pull_request(self, *args):
            return {
                "state": "closed" if event == "closed" else "open",
                "merged": event == "merged",
                "head": {"sha": "head"},
                "base": {"sha": "old", "ref": "main"},
            }

        def list_check_runs(self, *args):
            return []

        def list_comments(self, *args):
            return (
                [
                    {
                        "id": 1,
                        "body": "Please explain",
                        "user": {"login": "human"},
                        "author_association": "MEMBER",
                    }
                ]
                if event == "comment"
                else []
            )

        def list_pr_reviews(self, *args):
            return []

        def list_pr_review_comments(self, *args):
            return []

    dispatcher = RecordingDispatcher()
    report = sweep(
        tmp_path, FakeSlurm().compute(), dispatcher, NOW, github=GitHub(), bot_login="bot"
    )
    latest = load_record(tmp_path, record.run_id)
    if event in ("merged", "closed"):
        assert latest.state == ENDED
        assert latest.ending == ("merged" if event == "merged" else "rejected")
        assert not report.woken
        assert (run_dir(tmp_path, record.run_id) / "report.md").is_file()
    else:
        assert report.woken == ((record.run_id, "inbox"),)
        assert latest.state == PARKED
        messages = pending(run_dir(tmp_path, record.run_id), 0)
        assert len(messages) == 1
        assert messages[0].kind == ("comment" if event == "comment" else "base-moved")
        # Same base and same collection id cannot produce a second message.
        sweep(
            tmp_path, FakeSlurm().compute(), dispatcher, NOW + 1, github=GitHub(), bot_login="bot"
        )
        assert len(pending(run_dir(tmp_path, record.run_id), 0)) == 1


@pytest.mark.parametrize(
    "blocked",
    [
        "",
        "busy",
        "comment",
        "lease",
        "draft",
        "head",
        "manual",
        "steward",
        "unclean",
        "running",
        "base-race",
        "checks403",
        "methods",
    ],
)
def test_sweep_merges_only_quiet_blessed_pr(tmp_path, blocked, caplog):
    from outerloop.inbox import Message, append
    from outerloop.runstate import RUNNING, run_dir
    from outerloop.tick import sweep

    record = waiting_run(
        tmp_path,
        experiment_job_id="100" if blocked == "busy" else "",
        deadline=NOW + 1000,
        pr_url="https://github.com/org/repo/pull/9",
        auto_blessed_head="head",
        stage={"base_sha": "base"},
        agent_id="steward" if blocked == "steward" else "agent-01",
    )
    if blocked == "running":
        save_record(tmp_path, replace(record, state=RUNNING), NOW)
    if blocked == "busy":
        # an author still at work (a job in flight, a verdict unread) does not hold a cleared head
        append(
            run_dir(tmp_path, record.run_id),
            Message(0, "note", "kernel", "org/repo#9", NOW, "note", {"text": "feedback"}),
        )
    if blocked == "comment":
        append(
            run_dir(tmp_path, record.run_id),
            Message(0, "comment", "human", "org/repo#9", NOW, "comment:1", {"body": "why?"}),
        )
    if blocked == "lease":
        acquire_lease(tmp_path, record.run_id, "wake", "100", NOW)

    from ledger_fake import LedgerGitHub

    class GitHub(LedgerGitHub):
        def __init__(self):
            super().__init__()
            self.merged = []

        def head_contains(self, repo, base, head):
            return base != "moved"

        def branch_sha(self, repo, branch):
            assert (repo, branch) == ("org/repo", "main")
            lease = read_lease(tmp_path, record.run_id)
            under_lease = lease is not None and lease.holder.startswith("tick:")
            moved = blocked == "base-race" and under_lease
            return "moved" if moved else "base"

        def get_pull_request(self, *args):
            return {
                "state": "closed" if self.merged else "open",
                "merged": bool(self.merged),
                "base": {"sha": "base", "ref": "main"},
                "head": {"sha": "changed" if blocked == "head" else "head"},
                "draft": blocked == "draft",
                "mergeable_state": "blocked" if blocked == "unclean" else "clean",
            }

        def list_comments(self, *args):
            return []

        list_pr_reviews = list_comments
        list_pr_review_comments = list_comments

        def get_file_content(self, *args, **kwargs):
            return (
                "benchmarks: [{name: x, command: echo, metric: score, direction: max}]\n"
                "budgets: {gpu_hours_per_run: 1, runs_per_week: 3}\n"
                "scope: {allowed: [src/]}\nroadmap: docs/roadmap.md\nmerge: "
                + ("manual" if blocked == "manual" else "auto")
            )

        def list_check_runs(self, *args):
            if blocked == "checks403":
                from outerloop.github import GitHubError

                raise GitHubError(403, "/check-runs", "Forbidden")
            return []

        def allowed_merge_methods(self, repo):
            return [] if blocked == "methods" else ["SQUASH", "MERGE"]

        def merge_pull(self, repo, number, method, expected_head):
            lease = read_lease(tmp_path, record.run_id)
            assert lease is not None and lease.holder.startswith("tick:")
            self.merged.append((repo, number, method, expected_head))

    caplog.set_level("INFO")
    github = GitHub()
    sweep(
        tmp_path,
        FakeSlurm(states={"100": "RUNNING"}).compute(),
        RecordingDispatcher(),
        NOW,
        github=github,
        bot_login="bot",
    )
    assert github.merged == (
        [] if blocked not in ("", "busy", "checks403") else [("org/repo", 9, "squash", "head")]
    )
    if blocked == "checks403":
        assert "cannot read check runs" in caplog.text
        from outerloop.inbox import pending

        assert not pending(run_dir(tmp_path, record.run_id), 0)
    if blocked == "methods":
        assert "no allowed merge methods" in caplog.text
    # a blessed PR that is not merged says why in the tick log
    waits = {
        "comment": "a comment waits for the author",
        "draft": "the PR is a draft",
        "head": "the head changed is not the blessed one",
        "unclean": "GitHub says blocked",
        "base-race": "the head head does not contain the base tip moved",
        "manual": "the base contract is not auto",
        "steward": "a steward's PR",
    }
    if blocked in waits:
        assert waits[blocked] in caplog.text
    if blocked in ("", "busy", "checks403", "methods"):
        assert read_lease(tmp_path, record.run_id) is None

    if not blocked:
        from outerloop.runstate import ENDED

        report = sweep(
            tmp_path,
            FakeSlurm().compute(),
            RecordingDispatcher(),
            NOW + 1,
            github=github,
            bot_login="bot",
        )
        assert report.review_ended == ((record.run_id, "merged"),)
        assert load_record(tmp_path, record.run_id).state == ENDED
        report = sweep(
            tmp_path,
            FakeSlurm().compute(),
            RecordingDispatcher(),
            NOW + 2,
            github=github,
            bot_login="bot",
        )
        assert not report.review_ended


def test_comments_wait_with_jobs_and_idle_pr_does_not_spend_attempts(tmp_path):
    from outerloop.inbox import Message, append
    from outerloop.runstate import run_dir
    from outerloop.tick import sweep

    record = waiting_run(tmp_path, pr_url="https://github.com/org/repo/pull/9")
    message = append(
        run_dir(tmp_path, record.run_id),
        Message(0, "comment", "human", "org/repo#9", NOW, "comment:1", {"body": "question"}),
    )
    dispatcher = RecordingDispatcher()
    report = sweep(tmp_path, FakeSlurm(states={"100": "RUNNING"}).compute(), dispatcher, NOW)
    assert not report.woken
    report = sweep(tmp_path, FakeSlurm(states={"100": "COMPLETED"}).compute(), dispatcher, NOW)
    assert report.woken
    from outerloop.runstate import release_lease

    release_lease(tmp_path, record.run_id)
    save_record(
        tmp_path,
        replace(record, experiment_job_id="", deadline=0, inbox_seq=message.seq, wake_attempts=3),
        NOW,
    )
    report = sweep(tmp_path, FakeSlurm().compute(), dispatcher, NOW + 10000)
    assert not report.woken and not report.stuck
    assert load_record(tmp_path, record.run_id).state == PARKED


@pytest.mark.parametrize(
    "failed_request,duty",
    [
        ("list_comments", "jobs"),
        ("list_comments", "deadline"),
        ("list_comments", "stuck"),
        ("get_pull_request", "jobs"),
    ],
)
def test_github_failure_does_not_skip_sweep_duties(tmp_path, caplog, failed_request, duty):
    from outerloop.tick import MAX_WAKE_ATTEMPTS, sweep

    record = waiting_run(
        tmp_path,
        pr_url="https://github.com/org/repo/pull/9",
        experiment_job_id="100" if duty == "jobs" else "",
        deadline=NOW - 1,
        wake_attempts=MAX_WAKE_ATTEMPTS if duty == "stuck" else 0,
    )

    class GitHub:
        def credential(self):
            return None

        def clone_url(self, target):
            return f"https://github.com/{target}.git"

        def get_pull_request(self, *args):
            if failed_request == "get_pull_request":
                raise RuntimeError("GitHub down")
            return {"state": "open"}

        def list_comments(self, *args):
            if failed_request == "list_comments":
                raise RuntimeError("GitHub down")
            return []

    dispatcher = RecordingDispatcher()
    report = sweep(
        tmp_path,
        FakeSlurm(states={"100": "COMPLETED"}).compute(),
        dispatcher,
        NOW,
        github=GitHub(),
    )
    assert "GitHub polling failed" in caplog.text
    if duty == "stuck":
        assert report.stuck == (record.run_id,)
        assert load_record(tmp_path, record.run_id).ending == STUCK
    else:
        assert report.woken == ((record.run_id, "COMPLETED" if duty == "jobs" else "deadline"),)


@pytest.mark.parametrize("minutes,cap", [(37, 180), (90, 45)])
def test_pr_wake_walltime_uses_followup_budget(tmp_path, minutes, cap):
    from outerloop.limits import ATTEMPT_OVERHEAD_MINUTES
    from outerloop.tick import JobWakeDispatcher, ServiceSpec

    jobs = []

    class RecordingCompute:
        def submit(self, job):
            jobs.append(job)
            return "123"

    spec = ServiceSpec(
        home=tmp_path,
        run_root=tmp_path,
        account="",
        partition="",
        image="",
        time_minutes=minutes,
        max_job_minutes=cap,
    )
    record = waiting_run(tmp_path, pr_url="https://github.com/org/repo/pull/9")
    assert (
        JobWakeDispatcher(cast(Compute, RecordingCompute()), spec, NOW).dispatch(record, "comment")
        == "123"
    )
    assert jobs[0].time_minutes == min(minutes, cap)
    assert f"--session-minutes {min(minutes, cap) - ATTEMPT_OVERHEAD_MINUTES}" in jobs[0].command


@pytest.mark.parametrize("conclusion", ["failure", "success"])
def test_check_message_wakes_only_on_failure(tmp_path, conclusion):
    from outerloop.inbox import pending
    from outerloop.runstate import run_dir
    from outerloop.tick import sweep

    record = waiting_run(
        tmp_path,
        experiment_job_id="",
        deadline=0,
        pr_url="https://github.com/org/repo/pull/9",
        stage={"base_sha": "base"},
    )

    class GitHub(QuietPRGitHub):
        def list_check_runs(self, *args):
            return [
                {
                    "id": 1,
                    "name": "checks",
                    "status": "completed",
                    "conclusion": conclusion,
                    "app": {"slug": "github-actions"},
                }
            ]

        def job_log_tail(self, *args):
            return "failed assertion"

    report = sweep(
        tmp_path,
        FakeSlurm().compute(),
        RecordingDispatcher(),
        NOW,
        github=GitHub(),
        bot_login="bot",
    )
    messages = pending(run_dir(tmp_path, record.run_id), 0)
    assert len(messages) == 1 and messages[0].kind == "check-result"
    assert bool(report.woken) == (conclusion == "failure")


@pytest.mark.parametrize(
    "state,armer,blessed",
    [
        ("parked", "bot", "blessed"),  # withdrawal + both head reports
        ("parked", "human", "blessed"),  # a human's arm is left alone, heads reported
        ("parked", "former-bot", "blessed"),  # a former alias's arm is still withdrawn
        ("running", "bot", "blessed"),  # withdrawal, but a live run gets no report
        ("parked", "bot", ""),  # unblessed: reports are for the measured head only
    ],
)
def test_auto_sweep_withdraws_arm_and_reports_each_head_once(
    tmp_path, state, armer, blessed, caplog, monkeypatch
):
    from outerloop.inbox import pending
    from outerloop.runstate import release_lease, run_dir
    from outerloop.tick import sweep

    record = waiting_run(
        tmp_path,
        experiment_job_id="",
        deadline=0,
        state=state,
        pr_url="https://github.com/org/repo/pull/9",
        auto_blessed_head=blessed,
        stage={"base_sha": "base"},
    )

    class GitHub(QuietPRGitHub):
        armed = True
        disarms = 0

        def __init__(self):
            super().__init__()
            self.head = "human-1"

        def get_pull_request(self, *args):
            pr = dict(self.pr, auto_merge={"enabled_by": {"login": armer}} if self.armed else None)
            pr["head"] = {"sha": self.head}
            return pr

        def get_file_content(self, *args, **kwargs):
            return (
                "benchmarks: [{name: x, command: echo, metric: score, direction: max}]\n"
                "budgets: {gpu_hours_per_run: 1, runs_per_week: 3}\n"
                "scope: {allowed: [src/]}\nroadmap: docs/roadmap.md\nmerge: auto"
            )

        def disable_auto_merge(self, *args):
            self.disarms += 1
            self.armed = False
            return True

        def merge_pull(self, *args, **kwargs):
            raise AssertionError("unblessed head must never merge")

    # the alias path through withdrawal; the rest is the plain login test
    monkeypatch.setenv("OUTERLOOP_BOT_ALIASES", "former-bot")
    github = GitHub()
    caplog.set_level("INFO")
    for index, head in enumerate(["human-1", "human-1", "human-2"]):
        github.head = head
        release_lease(tmp_path, record.run_id)
        sweep(
            tmp_path,
            FakeSlurm().compute(),
            RecordingDispatcher(),
            NOW + index,
            github=github,
            bot_login="bot",
        )
    assert github.disarms == int(armer in {"bot", "former-bot"})
    if github.disarms:
        assert "auto-merge withdrawal" in caplog.text
    messages = pending(run_dir(tmp_path, record.run_id), 0)
    if state == "running" or not blessed:
        assert not messages
        return
    assert [m.key for m in messages] == ["head:human-1", "head:human-2"]
    assert all(m.kind == "head-moved" and m.source == "git" for m in messages)
    assert messages[1].payload["head"] == "human-2"


@pytest.mark.parametrize(
    "stage,personal,disarms",
    [
        # the stage says the kernel armed this PR (whatever its head now):
        # withdraw, though `enabled_by` cannot tell the kernel from the person
        ({"auto_merge_armed": {"pr": 9}}, True, True),
        # a record for another PR is not this PR's arm
        ({"auto_merge_armed": {"pr": 8}}, True, False),
        # cleared after a withdrawal: an arm under the same login is a human's
        ({"auto_merge_armed": {}}, True, False),
        # personal mode never reads `enabled_by`
        ({}, True, False),
        # no record with a dedicated identity: `enabled_by` decides, as before
        ({}, False, True),
    ],
)
def test_auto_sweep_honors_the_stage_arm_record(
    tmp_path, stage, personal, disarms, caplog, monkeypatch
):
    from outerloop.runstate import release_lease
    from outerloop.tick import sweep

    enabled_by = "bot"

    record = waiting_run(
        tmp_path,
        experiment_job_id="",
        deadline=0,
        state="running",
        pr_url="https://github.com/org/repo/pull/9",
        stage={**stage, "base_sha": "base"},
    )

    class GitHub(QuietPRGitHub):
        disarms = 0

        def __init__(self):
            super().__init__()
            self.head = "human-1"
            self.armed = True

        def get_pull_request(self, *args):
            pr = dict(
                self.pr,
                auto_merge={"enabled_by": {"login": enabled_by}} if self.armed else None,
            )
            pr["head"] = {"sha": self.head}
            return pr

        def get_file_content(self, *args, **kwargs):
            return (
                "benchmarks: [{name: x, command: echo, metric: score, direction: max}]\n"
                "budgets: {gpu_hours_per_run: 1, runs_per_week: 3}\n"
                "scope: {allowed: [src/]}\nroadmap: docs/roadmap.md\nmerge: auto"
            )

        def disable_auto_merge(self, *args):
            self.disarms += 1
            self.armed = False
            return True

        def merge_pull(self, *args, **kwargs):
            raise AssertionError("a running record must not merge")

    monkeypatch.delenv("OUTERLOOP_BOT_ALIASES", raising=False)
    if personal:
        monkeypatch.setenv("OUTERLOOP_IDENTITY", "personal")
    else:
        monkeypatch.delenv("OUTERLOOP_IDENTITY", raising=False)
    github = GitHub()
    caplog.set_level("INFO")
    release_lease(tmp_path, record.run_id)
    sweep(
        tmp_path,
        FakeSlurm().compute(),
        RecordingDispatcher(),
        NOW,
        github=github,
        bot_login="bot",
    )
    assert github.disarms == int(disarms)
    if disarms:
        assert "auto-merge withdrawal" in caplog.text
    if stage.get("auto_merge_armed"):
        # withdrawn, or not this PR's: a later arm is a human's, so the
        # record no longer claims one
        assert load_record(tmp_path, record.run_id).stage["auto_merge_armed"] == {}


@pytest.mark.parametrize(
    "changed",
    [
        "",
        "running",
        "unblessed",
        "comment",
        "base",
        "tip-error",
        "tip-empty",
        "compare-error",
        "stale-pin",
    ],
)
def test_merge_holds_lease_and_reloads_record(tmp_path, monkeypatch, caplog, changed):
    from outerloop import tick
    from outerloop.github import GitHubClient, GitHubError
    from outerloop.inbox import Message, append
    from outerloop.runstate import run_dir

    record = waiting_run(
        tmp_path,
        experiment_job_id="",
        deadline=0,
        pr_url="https://github.com/org/repo/pull/9",
        auto_blessed_head="head",
        stage={"base_sha": "base"},
    )
    events = []

    def acquire(root, run_id, holder, job, now):
        events.append("acquire")
        updated = record
        if changed == "stale-pin":
            updated = replace(record, stage={"base_sha": "old"})
        elif changed == "running":
            updated = replace(record, state="running")
        elif changed == "unblessed":
            updated = replace(record, auto_blessed_head="")
        elif changed == "comment":
            append(
                run_dir(root, run_id),
                Message(0, "comment", "human", "org/repo#9", now, "comment:1", {"body": "why?"}),
            )
        save_record(root, updated, now)
        return True

    monkeypatch.setattr(tick, "acquire_lease", acquire)
    monkeypatch.setattr(tick, "release_lease", lambda *a: events.append("release"))
    monkeypatch.setattr(tick, "_base_dial", lambda *a: "auto")

    pr = {
        "state": "open",
        "mergeable_state": "dirty" if changed == "base" else "clean",
        "head": {"sha": "head"},
        "base": {"sha": "base", "ref": "main"},
    }

    class GitHub:
        head_contains = GitHubClient.head_contains

        def secrets(self):
            return ()

        def compare(self, repo, base, head):
            assert events == ["acquire"]
            assert (repo, base, head) == (
                "org/repo",
                "new-tip-123456" if changed == "base" else "base",
                "head",
            )
            events.append("compare")
            if changed == "compare-error":
                raise GitHubError(500, "/secret-path", "secret-response")
            return {"status": "diverged" if changed == "base" else "ahead"}

        def branch_sha(self, repo, branch):
            assert (repo, branch) == ("org/repo", "main")
            assert events == ["acquire"]
            if changed == "tip-error":
                raise GitHubError(403, "/secret-path", "secret-response")
            if changed == "tip-empty":
                return ""
            return "new-tip-123456" if changed == "base" else "base"

        def get_pull_request(self, repo, number):
            assert events == ["acquire"]  # re-read under the lease
            return pr

        def allowed_merge_methods(self, repo):
            return ["SQUASH"]

        def merge_pull(self, *a, **k):
            assert events == ["acquire", "compare"]
            events.append("merge")

    caplog.set_level("INFO")
    tick._merge_blessed_pr(tmp_path, record, GitHub(), pr, "tick", NOW)
    expected = ["acquire"]
    if changed not in ("unblessed", "tip-error", "tip-empty"):
        expected.append("compare")
    if changed in ("", "stale-pin"):
        expected.append("merge")
    assert events == [*expected, "release"]

    if changed == "base":
        assert "the head head does not contain the base tip new-tip-" in caplog.text
        assert "GitHub says dirty" not in caplog.text
    if changed == "tip-error":
        assert "cannot read PR base branch tip" in caplog.text
        assert "secret-path" not in caplog.text and "secret-response" not in caplog.text

    if changed == "compare-error":
        assert "cannot compare PR head with base tip (GitHub status 500)" in caplog.text
        assert "secret-path" not in caplog.text and "secret-response" not in caplog.text


@pytest.mark.parametrize(
    "loop,ending",
    [(True, "interrupt"), (True, "term"), (True, "loop_error")],  # a single tick takes no lease
)
def test_tick_main_releases_root_lease(tmp_path, monkeypatch, loop, ending):
    import json
    import signal
    import sys
    import time

    from outerloop import tick as mod
    from outerloop.runstate import acquire_tick_lease, release_tick_lease

    monkeypatch.setenv("OUTERLOOP_COMPUTE", "slurm")
    monkeypatch.setenv("OUTERLOOP_TICK_HOST", "login")
    monkeypatch.setattr("outerloop.cli._resident_jobs", lambda: [])
    monkeypatch.setattr(
        sys, "argv", ["tick", "--root", str(tmp_path)] + (["--loop"] if loop else [])
    )
    monkeypatch.setattr(mod, "_service_spec_from_env", lambda root, **kwargs: (None, None))
    seen = []

    def one_tick(*args, **kwargs):
        data = json.loads((tmp_path / "TICK").read_text())
        seen.append(data)
        with pytest.raises(RuntimeError, match="tick lease held"):
            acquire_tick_lease(tmp_path, "second:99", time.time(), 5400)
        if ending in ("error", "loop_error"):
            raise ValueError("failed tick")
        return mod.TickReport()

    def sleep(seconds):
        assert json.loads((tmp_path / "TICK").read_text())["heartbeat"] >= seen[0]["heartbeat"]
        with pytest.raises(RuntimeError, match="tick lease held"):
            acquire_tick_lease(tmp_path, "second:99", time.time(), 5400)
        if ending == "term":
            signal.raise_signal(signal.SIGTERM)
        raise KeyboardInterrupt

    monkeypatch.setattr(mod, "tick", one_tick)
    monkeypatch.setattr(time, "sleep", sleep)
    if ending == "ok":
        assert mod.main() == 0
    else:
        with pytest.raises(
            {
                "error": ValueError,
                "interrupt": KeyboardInterrupt,
                "term": SystemExit,
                "loop_error": KeyboardInterrupt,
            }[ending]
        ):
            mod.main()
    assert len(seen) == 1 and ":" in seen[0]["holder"]
    lease = acquire_tick_lease(tmp_path, "next:1", time.time(), 5400)
    release_tick_lease(lease)


def test_login_loop_stops_when_a_resident_is_queued(tmp_path, monkeypatch, caplog):
    import sys

    from outerloop import tick as mod

    monkeypatch.setenv("OUTERLOOP_COMPUTE", "slurm")
    monkeypatch.setattr(mod, "tick", lambda *a, **k: pytest.fail("the loop must not tick"))
    # queued/running, and unknown (squeue failed): both stop the loop
    for index, resident in enumerate((["777"], None)):
        root = tmp_path / str(index)
        root.mkdir()
        monkeypatch.setattr(sys, "argv", ["tick", "--root", str(root), "--loop"])
        monkeypatch.setattr("outerloop.cli._resident_jobs", lambda resident=resident: resident)
        assert mod.main() == 2
        assert "this loop stops" in caplog.text
        assert (root / "TICK").read_text() == ""  # released on the way out


def test_self_merge_status_deduplicates_under_lease(tmp_path):
    prefix = "outerloop"
    from outerloop.tick import _merge_blessed_pr

    record = waiting_run(
        tmp_path,
        pr_url="https://github.com/org/repo/pull/9",
        auto_bless_reason="base moved: origin/main new != measured old",
    )

    class GitHub(QuietPRGitHub):
        def __init__(self):
            super().__init__()
            self.comments = []
            self.posts = []
            self.fail_lookup = False
            self.dial = "auto"
            self.lookups = 0

        def get_file_content(self, *args, **kwargs):
            return (
                "benchmarks: [{name: x, command: echo, metric: score, direction: max}]\n"
                "budgets: {gpu_hours_per_run: 1, runs_per_week: 3}\n"
                f"scope: {{allowed: [src/]}}\nroadmap: docs/roadmap.md\nmerge: {self.dial}"
            )

        def list_comments(self, *args):
            assert read_lease(tmp_path, record.run_id) is not None
            self.lookups += 1
            if self.fail_lookup:
                raise RuntimeError("lookup failed")
            return self.comments

        def comment(self, repo, number, body):
            assert read_lease(tmp_path, record.run_id) is not None
            self.posts.append(body)
            self.comments.append({"body": body, "user": {"login": "bot"}})

    github = GitHub()

    def tick_once():
        _merge_blessed_pr(tmp_path, record, github, github.pr, "tick", NOW, "bot")
        assert read_lease(tmp_path, record.run_id) is None

    tick_once()
    # the only check of the user-facing status sentence in the suite
    assert github.posts == [
        "<!-- outerloop:self-merge-status -->\nSelf-merge waiting: no head was blessed at publish: "
        "base moved: origin/main new != measured old."
    ]
    github.comments[0]["body"] = github.comments[0]["body"].replace("outerloop:", f"{prefix}:")
    github.comments.append(
        {"body": "<!-- outerloop:self-merge-status -->\nunrelated", "user": {"login": "human"}}
    )
    tick_once()
    assert len(github.posts) == 1
    save_record(tmp_path, replace(record, auto_bless_reason="panel did not run"), NOW)
    tick_once()
    assert len(github.posts) == 2
    assert github.posts[-1].endswith("panel did not run.")
    tick_once()
    assert len(github.posts) == 2
    save_record(tmp_path, record, NOW)
    github.fail_lookup = True
    tick_once()
    assert len(github.posts) == 2
    github.fail_lookup = False
    tick_once()
    assert len(github.posts) == 3
    assert github.posts[0] == github.posts[-1]
    # a manual-merge PR is a human's to merge: no status comment, no lookup
    save_record(tmp_path, replace(record, auto_bless_reason="contract merge is manual"), NOW)
    github.dial = "manual"
    lookups = github.lookups
    tick_once()
    assert len(github.posts) == 3
    assert github.lookups == lookups


def test_sigterm_handler_is_installed_before_the_lease(tmp_path, monkeypatch):
    import signal
    import sys

    from outerloop import tick as mod

    monkeypatch.setenv("OUTERLOOP_COMPUTE", "local")
    monkeypatch.setattr(sys, "argv", ["tick", "--root", str(tmp_path), "--loop"])
    monkeypatch.setattr(mod, "_service_spec_from_env", lambda root, **kwargs: (None, None))
    seen = []

    def acquire(*args, **kwargs):
        seen.append(callable(signal.getsignal(signal.SIGTERM)))
        raise RuntimeError("held elsewhere")

    monkeypatch.setattr(mod, "acquire_tick_lease", acquire)
    before = signal.getsignal(signal.SIGTERM)
    assert mod.main() == 2
    assert seen == [True]
    assert signal.getsignal(signal.SIGTERM) is before  # restored on the way out


@pytest.mark.parametrize("state", ["unset", "incomplete", "ready"])
def test_hermes_panel_preflight_runtime(tmp_path, monkeypatch, state):
    from outerloop.hermes_install import HERMES_SHA, hermes_runtime
    from outerloop.tick import ServiceSpec, _panel_preflight_error

    image = tmp_path / "image.sif"
    image.touch()
    key = tmp_path / "judge-key"
    key.write_text("judge-secret")
    key.chmod(0o600)
    monkeypatch.setenv("OUTERLOOP_PANEL_HERMES_KEY_FILE", str(key))
    monkeypatch.setenv("REVIEW_HERMES_PROVIDER", "openai")
    monkeypatch.delenv("REVIEW_HERMES_REPO", raising=False)
    repo = tmp_path / "hermes"
    if state != "unset":
        repo.mkdir()
        (repo / "run_agent.py").touch()
        monkeypatch.setenv("REVIEW_HERMES_REPO", str(repo))
    if state in ("incomplete", "ready"):
        runtime = hermes_runtime(repo)
        (runtime / "venv/bin").mkdir(parents=True)
        python = runtime / "venv/bin/python"
        python.touch()
        python.chmod(0o755)
        if state == "ready":
            (runtime / ".complete").write_text(HERMES_SHA)
    spec = ServiceSpec(
        qos="priority",
        target="org/pilot",
        account="a",
        partition="p",
        run_root=tmp_path,
        image=str(image),
        home=tmp_path,
        panel="review:hermes:judge-model",
    )
    problem = _panel_preflight_error(spec)
    if state == "ready":
        assert problem == ""
    else:
        assert "bash scripts/install_hermes.sh" in problem


def test_malformed_overrides_do_not_stop_tick_main(tmp_path, monkeypatch, caplog):
    import sys

    from outerloop import tick as mod

    compute = FakeSlurm(states={"100": "FAILED"}).compute()
    spec = mod.ServiceSpec(
        account="", partition="", run_root=tmp_path, target="o/r", home=tmp_path, image=""
    )
    monkeypatch.setattr(mod, "compute_from_env", lambda: compute)
    monkeypatch.setattr(mod, "_service_spec_from_env", lambda *a, **kw: (None, spec))
    monkeypatch.setattr("time.time", lambda: NOW)
    # unparseable JSON and a parsed-but-wrong shape both fall back to no overrides
    for index, raw in enumerate(["broken json", '{"o/r":{"unexpected":true}}']):
        root = tmp_path / str(index)
        root.mkdir()
        waiting_run(root)
        dispatcher = RecordingDispatcher()
        monkeypatch.setenv("OUTERLOOP_AUTHOR_OVERRIDES", raw)
        monkeypatch.setattr(sys, "argv", ["tick", "--root", str(root), "--min-free-gb", "0"])
        monkeypatch.setattr(
            mod, "_wake_dispatcher_from_env", lambda *a, dispatcher=dispatcher: (dispatcher, True)
        )
        assert mod.main() == 0
        assert woke(dispatcher) == ["r1"]
        assert load_record(root, "r1").wake_attempts == 1
    assert caplog.text.count("fresh claims held:") == 2
    assert mod._author_config_error(spec)


def test_missing_benchmark_gpu_count_refuses_scheduling(tmp_path, monkeypatch, caplog):
    from unittest.mock import Mock

    from outerloop.contract import ContractError, load_contract
    from outerloop.intake import IssueTask
    from outerloop.tick import ServiceSpec, _benchmark_gpus, effective_limits, service_steward

    contract = load_contract(
        """
benchmarks:
  - {name: renamed, command: evaluate, metric: score, direction: max}
budgets: {gpu_hours_per_run: 0, runs_per_week: 10}
scope: {allowed: [src/]}
steward: {allowed: [eval/]}
roadmap: README.md
""",
        "owner/repo",
    )
    message = "benchmark 'original' not in contract (['renamed'])"
    with pytest.raises(ContractError) as error:
        _benchmark_gpus(contract, "original")
    assert str(error.value) == message
    task = IssueTask(1, "update evaluation", "", "maintainer", "original")
    monkeypatch.setattr("outerloop.steward.pick_steward_issue", lambda *args: task)
    monkeypatch.setattr("outerloop.steward.release_orphaned_claims", lambda *args, **kwargs: None)
    github = Mock()
    compute = Mock()
    spec = ServiceSpec(
        target="owner/repo",
        account="",
        partition="",
        run_root=tmp_path,
        image="",
        home=tmp_path,
        steward_key_file="/key",
    )
    assert (
        service_steward(
            tmp_path,
            github,
            compute,
            spec,
            NOW,
            contract,
            effective_limits(contract.budgets),
            records=[],
        )
        is None
    )
    assert message in caplog.text
    compute.submit.assert_not_called()
    github.comment.assert_not_called()


def test_base_dial_reads_an_explicit_base_when_the_default_branch_is_unreadable(monkeypatch):
    import outerloop.tick as tick_mod

    class Down:
        def default_branch(self, repo):
            raise RuntimeError("api down")

    monkeypatch.setattr(tick_mod, "_contract_text", lambda g, t, ref: "x" if ref == "dev" else None)
    monkeypatch.setattr(
        "outerloop.contract.load_contract", lambda raw, t: SimpleNamespace(merge="auto")
    )
    assert tick_mod._base_dial(Down(), "o/r", {"base": {"ref": "dev"}}, None, "o/r") == "auto"
    assert tick_mod._base_dial(Down(), "o/r", {}, None, "o/r") == "manual"  # no base: doubt


def test_a_fresh_climb_targets_the_repositorys_default_branch(
    tmp_path: Path, monkeypatch: Any
) -> None:
    """Without --base-branch a fresh climb clones the repository's default
    branch, which need not be `main`; an explicit --base-branch still wins and
    skips the lookup; a failed lookup ends the run through its record."""
    import sys

    import pytest

    import outerloop.attempt as attempt_mod
    from outerloop.runstate import load_record

    class _Stop(BaseException):
        pass

    lookups: list[str] = []

    class _Forge:
        fail = False

        def default_branch(self, repo: str) -> str:
            lookups.append(repo)
            if self.fail:
                raise RuntimeError("forge unreachable")
            return "agent"

        def secrets(self) -> tuple[str, ...]:
            return ()

        def credential(self) -> None:
            return None

        def clone_url(self, repo: str) -> str:
            return f"https://example.invalid/{repo}.git"

    forge = _Forge()
    for name in ("pat", "key"):
        f = tmp_path / name
        f.write_text("t")
        f.chmod(0o600)
    argv = [
        "attempt",
        "--target",
        "org/repo",
        "--benchmark",
        "b",
        "--run-root",
        str(tmp_path),
        "--uncontained",
        "--pat-file",
        str(tmp_path / "pat"),
        "--key-file",
        str(tmp_path / "key"),
        "--min-free-gb",
        "0",
    ]
    cloned: list[str] = []

    def fake_clone(url: str, dest: Any, target: str, base_branch: str, *a: Any, **k: Any) -> Any:
        cloned.append(base_branch)
        raise _Stop

    monkeypatch.setattr(attempt_mod, "forge_from_env", lambda *a, **k: forge)
    monkeypatch.setattr(attempt_mod, "forge_identity", lambda forge: "bot")
    monkeypatch.setattr(attempt_mod, "build_harness", lambda *a, **k: None)
    monkeypatch.setattr(attempt_mod.Workspace, "clone_for_channels", staticmethod(fake_clone))
    for args, expected, looked_up in (
        (argv, "agent", ["org/repo"]),
        ([*argv, "--base-branch", "dev"], "dev", []),
    ):
        monkeypatch.setattr(sys, "argv", args)
        with pytest.raises(_Stop):
            attempt_mod.main()
        assert cloned.pop() == expected
        assert lookups == looked_up
        lookups.clear()

    forge.fail = True
    monkeypatch.setattr(sys, "argv", argv)
    attempt_mod.main()
    assert cloned == []
    run_dirs = sorted((tmp_path / "runs").iterdir())
    assert load_record(tmp_path, run_dirs[-1].name).state == "ended"
