"""Dispatched measurement: run a climb's evals as their own jobs, park, resume.

Stage B (part 1) of docs/design/dispatcher.md, built on the `dispatch`
primitive. The insight that makes a climb resumable across a process death:
the SESSION cannot be re-run on wake (it already made its edits), but the
MEASURE-AND-DECIDE phase after the candidate is committed is a pure function
of committed trees + contract — so every measurement is cacheable by its
identity and the whole phase re-runs idempotently.

A `DispatchedMeasurer` turns a set of `Measure`s (each a committed tree sha +
the contract command) into: submit every not-yet-done measure as its own
eval job (one afterany wake covers the set), PARK by raising
`MeasurementPending`; on the wake, `results()` reads every job's output from
the run directory — a completed measure returns instantly, so the resumed
phase flows straight through to the decision.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import os
import time
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from outerloop.compute import GONE, Compute, JobSpec, is_terminal
from outerloop.container import runtime_from_env
from outerloop.contract import Contract
from outerloop.dispatch import (
    eval_job_spec,
    read_eval_result,
    write_eval_job,
)
from outerloop.gpu_lanes import GpuLane
from outerloop.job_names import run_job_name
from outerloop.orchestrator import EvalError

log = logging.getLogger(__name__)

# A container image is large and identical across measures in one process;
# (path, size, mtime) says when a re-hash is actually needed.
_image_digests: dict[tuple[str, int, int], str] = {}


def image_digest(image: str) -> str:
    """SHA-256 of the container image file, or "" when none is used/readable."""
    if not image:
        return ""
    try:
        stat = os.stat(image)
        key = (image, stat.st_size, stat.st_mtime_ns)
        if key not in _image_digests:
            with open(image, "rb") as stream:
                _image_digests[key] = hashlib.file_digest(stream, "sha256").hexdigest()
        return _image_digests[key]
    except OSError:
        return ""


class TargetImageError(ValueError):
    """The target image cannot be used with its declared pin and runtime."""


def verify_target_image(image: str, sha256: str) -> None:
    """Refuse an unreadable, changed or incompatible target image."""
    if not sha256:
        return
    if not Path(image).is_file():
        raise TargetImageError(
            f"target image {image!r}: expected sha256 {sha256}, actual <not a regular file>"
        )
    actual = image_digest(image)
    detail = (
        f"target image {image!r}: expected sha256 {sha256}, "
        f"actual {actual or '<missing or unreadable>'}"
    )
    if actual != sha256:
        raise TargetImageError(detail)
    runtime = runtime_from_env()
    if Path(image).suffix != runtime.image_suffix:
        raise TargetImageError(
            f"{detail}; {type(runtime).__name__} requires {runtime.image_suffix}"
        )


def measured_image(image: str, eval_files: tuple[Path, ...]) -> str:
    """The image digest(s) the measures ran under: those recorded at dispatch,
    comma-joined when baseline and candidate differ, else the image's digest now."""
    recorded = set()
    for path in eval_files:
        if path.name == "image-sha256":
            with contextlib.suppress(OSError):
                recorded.add(path.read_text().strip())
    recorded.discard("")
    return ",".join(sorted(recorded)) if recorded else image_digest(image)


class MeasurementPending(Exception):
    """Raised when one or more measures have not completed. Carries the wake
    dependency (the colon-joined job ids: `afterany:<a>:<b>` in one wake job)
    so the caller can park the run as `parked` on exactly this set."""

    def __init__(self, job_ids: tuple[str, ...], *, capacity_wait: bool = False, note: str = ""):
        self.note = note
        self.capacity_wait = capacity_wait
        self.job_ids = job_ids
        super().__init__(f"{len(job_ids)} measure(s) pending: {':'.join(job_ids)}")

    def afterany(self) -> str:
        """The Slurm dependency for the wake job, or "" when the pending set
        carries no known ids (a transient query failure) — the caller then
        relies on the tick sweep's deadline instead of an afterany wake."""
        return "afterany:" + ":".join(self.job_ids) if self.job_ids else ""


@dataclass(frozen=True)
class Measure:
    """One eval a climb needs: a COMMITTED tree sha measured by the contract
    command. `name` keys its result file and must be unique within a climb
    (e.g. `baseline`, `candidate`, `sib-tsp-base`). `extra_env` carries the
    paired seed for suite comparisons."""

    name: str
    tree_sha: str
    command: str
    metric: str
    extra_env: tuple[tuple[str, str], ...] = ()
    # the measured BENCHMARK's GPUs — per measure, because a suite gate
    # measures siblings that may need a different lane than the climbed one
    gpus: int = 0
    # and its nodes (gpus is per node); 1 is the single-node job of old
    nodes: int = 1

    def env(self) -> dict[str, str]:
        return dict(self.extra_env)


@dataclass(frozen=True)
class SiblingSpec:
    """One suite sibling's resolved measurement facts. Each sibling carries
    its OWN seed variable — a sibling that resamples reads a DIFFERENT env var
    than the climbed benchmark (`sib.seed_env`, not the benchmark's). The
    in-job gate draws ONE `suite_seed` and hands that single value to every
    sibling through its own var, so callers set every sibling's `seed` to that
    one suite_seed; the pair (base and cand) always shares it (common random
    numbers). The per-sibling `seed` field only exists so the var, not the
    value, can differ."""

    name: str
    command: str
    metric: str
    seed_env: str = ""
    seed: int = 0
    gpus: int = 0
    nodes: int = 1

    def env(self) -> tuple[tuple[str, str], ...]:
        # inject only a REAL drawn seed: 0 is the ledger's "no seed recorded"
        # sentinel (draw_run_seed returns 1+), so a seeded sibling with an
        # unset (0) seed injects no var rather than a literal "0" that would
        # read as a real seed. Guards key off truthiness, per the convention.
        return ((self.seed_env, str(self.seed)),) if self.seed_env and self.seed else ()


def plan_measures(
    command: str,
    metric: str,
    base_sha: str,
    candidate_sha: str,
    seed_env: str = "",
    seed: int = 0,
    siblings: tuple[SiblingSpec, ...] = (),
    gpus: int = 0,
    nodes: int = 1,
) -> list[Measure]:
    """The measures a climb needs, as a pure function of its committed shas
    and contract facts — the same inputs a wake process reconstructs from the
    run record, so the plan is identical before and after a park.

    Always: `baseline` @ base_sha and `candidate` @ candidate_sha, paired on
    the same `seed` (common random numbers) when the benchmark resamples.
    For a suite gate, each `SiblingSpec` contributes a paired `sib-<name>-base`
    @ base_sha and `sib-<name>-cand` @ candidate_sha — each on the SIBLING's
    OWN seed_env and seed, exactly the 2N-paired comparison the in-job gate
    computes, now dispatched.
    """
    # inject only a REAL drawn seed (>= 1); seed 0 is the "no seed recorded"
    # sentinel, never a value to run under (see SiblingSpec.env / draw_run_seed).
    env: tuple[tuple[str, str], ...] = ((seed_env, str(seed)),) if seed_env and seed else ()
    plan = [
        Measure("baseline", base_sha, command, metric, env, gpus=gpus, nodes=nodes),
        Measure("candidate", candidate_sha, command, metric, env, gpus=gpus, nodes=nodes),
    ]
    for sib in siblings:
        plan.append(
            Measure(
                f"sib-{sib.name}-base",
                base_sha,
                sib.command,
                sib.metric,
                sib.env(),
                gpus=sib.gpus,
                nodes=sib.nodes,
            )
        )
        plan.append(
            Measure(
                f"sib-{sib.name}-cand",
                candidate_sha,
                sib.command,
                sib.metric,
                sib.env(),
                gpus=sib.gpus,
                nodes=sib.nodes,
            )
        )
    return plan


def _baseline_cache_path(cache_dir: Path, benchmark: str, base_sha: str) -> Path:
    return cache_dir / f"{benchmark}@{base_sha}.json"


# how long a finished job's files may lag the scheduler's terminal state on a
# shared filesystem before the measurer calls it "no result"
RESULT_SETTLE_S = 90.0
RESULT_POLL_S = 3.0


def _no_result_note(job_id: str, state: str) -> str:
    """The note for a job that ended with no result. A TIMEOUT is the walltime
    the submit declared (or the contract's default), and the author must
    hear that a slower run needs more minutes — not that measurement broke."""
    if state.startswith("TIMEOUT"):
        return (
            f"job {job_id} hit its walltime (TIMEOUT) before producing a result; "
            "a slower run needs more minutes than were declared for its eval"
        )
    if state and state != GONE and is_terminal(state):
        return f"job {job_id} ended {state} without a result"
    return "dispatched job vanished without a result"


def read_baseline_cache(
    cache_dir: Path,
    benchmark: str,
    base_sha: str,
    *,
    image: str = "",
    command: str = "",
    metric: str = "",
    seed_env: str = "",
    gpus: int = 0,
    gpu_type: str = "",
    nodes: int = 1,
) -> dict[str, Any] | None:
    """The cached base-tree measurement for (benchmark, base sha), or None.
    The entry must have been measured under the SAME determinants the
    candidate will be — eval image, contract command, metric key, seed
    variable, GPU count, node count and resolved GPU type: everything the measurer's
    own eval identity carries except the tree sha (the key) and the seed VALUE (fresh per
    attempt by design) — or it is stale (terra #178): a comparison across
    determinants is not a comparison. A cache
    entry is only ever written from an orchestrator-measured value (below),
    never from anything an author produced."""
    try:
        data = json.loads(_baseline_cache_path(cache_dir, benchmark, base_sha).read_text())
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or "value" not in data:
        return None
    try:
        float(data["value"])
    except (TypeError, ValueError):
        return None
    if (
        data.get("image", "") != image
        or data.get("command", "") != command
        or data.get("metric", "") != metric
        or data.get("seed_env", "") != seed_env
        or data.get("gpus") != gpus
        or data.get("gpu_type") != gpu_type
        or data.get("nodes", 1) != nodes  # entries from before `nodes` are one node
    ):
        return None
    return data


def write_baseline_cache(
    cache_dir: Path,
    benchmark: str,
    base_sha: str,
    *,
    value: float,
    seed: int,
    run_tag: str,
    image: str = "",
    command: str = "",
    metric: str = "",
    seed_env: str = "",
    gpus: int = 0,
    gpu_type: str = "",
    nodes: int = 1,
) -> None:
    """Record an orchestrator-measured baseline for every later attempt on
    this base, with the determinants it was measured under. Atomic (a
    unique tmp per writer + replace): two width slots measuring the same
    base concurrently both land a valid file; last writer wins, and both
    values are real measurements."""
    import os
    import tempfile

    cache_dir.mkdir(parents=True, exist_ok=True)
    path = _baseline_cache_path(cache_dir, benchmark, base_sha)
    fd, tmp_name = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=cache_dir)
    with os.fdopen(fd, "w") as fh:
        json.dump(
            {
                "value": value,
                "seed": seed,
                "run": run_tag,
                "base_sha": base_sha,
                "image": image,
                "command": command,
                "metric": metric,
                "seed_env": seed_env,
                "gpus": gpus,
                "gpu_type": gpu_type,
                "nodes": nodes,
            },
            fh,
        )
    Path(tmp_name).replace(path)


@dataclass
class DispatchedMeasurer:
    """Submits and reads a climb's measures as jobs on any `Compute` backend.
    Stateless beyond the compute handle: all durable state is the eval job
    output in the run dir, so a fresh process on wake reads exactly what the
    parked one submitted. On a synchronous backend (`LocalCompute`) every job
    is done by the time it is checked, so nothing parks and `results()` flows
    straight through — the one measurer covers dispatched and local evals."""

    compute: Compute
    run_dir: Path
    repo_root: Path
    image: str
    account: str
    partition: str
    eval_minutes: int
    run_tag: str = "run"  # disambiguates job names across runs on one account
    # the GPU lane; a measure with `gpus > 0` is placed there at dispatch
    # time (per MEASURE — a suite's siblings may differ from the climbed
    # benchmark), everything else on account/partition
    gpu_partition: str = ""
    gpu_account: str = ""
    # where a `baseline: cached` benchmark's base-tree measurements live
    # (target-wide); None = no cache, every gate measures its own baseline
    baseline_cache: Path | None = None
    # the target's kernel-warmed seed cache, copied into each job (evalcache)
    seed_cache: Path | None = None
    qos: str = ""

    gpu_type: str = ""
    gpu_extra: tuple[str, ...] = ()
    image_sha256: str = ""

    @property
    def cache_image(self) -> str:
        return f"{self.image}@sha256:{self.image_sha256}" if self.image_sha256 else self.image

    def _placement(self, m: Measure) -> tuple[str, str]:
        if m.gpus <= 0 or not self.compute.has_lanes:
            return self.account, self.partition
        if not self.gpu_partition:
            raise ValueError(
                f"measure {m.name} needs {m.gpus} GPU(s) but no GPU lane is configured "
                "(set OUTERLOOP_GPU_PARTITION)"
            )
        return self.gpu_account or self.account, self.gpu_partition

    def _det(self, m: Measure) -> str:
        # Everything a measure's RESULT depends on and that can vary across a
        # PARK/RESUME (when a fresh measurer reads this run_dir): the container
        # image, the measure's logical role, the code (tree_sha), and the
        # contract facts it is evaluated under (command, metric, seeded env),
        # GPU and node counts, and the resolved GPU type from the lane (nodes
        # only when above 1, so one-node slots keep the identity they had).
        # A cache key missing any of these would return a value computed under
        # DIFFERENT inputs — e.g. a resume that re-fetched the contract after
        # its command changed, or ran under a rebuilt image, reading the stale
        # pre-change result. (account / walltime don't change a result's value,
        # only whether it completes.) NUL separators keep the parts unambiguous
        # (`a`+`bc` != `ab`+`c`).
        env = "".join(f"\0{k}={v}" for k, v in sorted(m.env().items()))
        return (
            f"{self.cache_image}\0{m.name}\0{m.tree_sha}\0{m.command}\0{m.metric}"
            f"\0{m.gpus}\0{self.gpu_type}{env}" + (f"\0\0nodes={m.nodes}" if m.nodes > 1 else "")
            # a double NUL cannot start an env entry, so this never aliases one
        )

    def _slot(self, m: Measure) -> str:
        # Storage identity = the full determinant, with NOTHING truncated: the
        # eval dir is the durable result cache, so any prefix could alias two
        # distinct measurements into one stale read. Readable role + FULL sha
        # (verbatim, debuggable) + the FULL sha1 hex of the whole determinant
        # (the collision-free disambiguator for the contract facts the sha
        # alone does not pin — command/metric/seed). A re-measure that changes
        # the sha OR any contract input lands in a fresh dir; a resume with
        # identical inputs reuses it. `m.name` stays the caller-facing key
        # (results["candidate"]). A dir has 255 chars to spare (~91 used).
        h = hashlib.sha1(self._det(m).encode()).hexdigest()
        return f"{m.name}-{m.tree_sha}-{h}"

    def _ev(self, m: Measure) -> Path:
        return self.run_dir / f"eval-{self._slot(m)}"

    def result_files(self, measures: list[Measure]) -> tuple[Path, ...]:
        """The eval result files the kernel reads, when they exist.

        `read_eval_result` reads exit-code and stdout for the metric, and
        stderr to explain a failure; provenance refs name the same files, plus
        the image digest recorded at dispatch.
        """
        files: list[Path] = []
        for m in measures:
            ev = self._ev(m)
            for name in ("exit-code", "stdout", "stderr", "image-sha256"):
                path = ev / name
                if path.exists():
                    files.append(path)
        return tuple(files)

    def _job_name(self, m: Measure) -> str:
        # A LIVENESS HINT, not a durable key: the cluster is asked "is this
        # measure's job live" by name. Slurm caps name length, so this hash is
        # necessarily bounded (16 hex = 64 bits) rather than full-width like the
        # slot. That bound is safe because a job-name collision cannot cause a
        # stale RESULT — results are read from the collision-free slot; the
        # worst case is one measure seeing another's job as "live" and parking
        # instead of dispatching, which the deadline sweep then re-checks. The
        # hash covers the whole determinant (+ run_tag, which disambiguates
        # jobs across runs sharing one Slurm account); the readable prefixes
        # are for a human reading squeue.
        h = hashlib.sha1(f"{self.run_tag}\0{self._det(m)}".encode()).hexdigest()[:16]
        run_id = self.run_dir.name if self.run_dir.parent.name == "runs" else self.run_tag
        return run_job_name(run_id, prefix="eval-", suffix=f"-{m.name[:12]}-{h}")

    def _readable(self, m: Measure) -> bool:
        """The result can be read: a nonzero exit-code is final on its own (the
        job writer records a failed checkout as exit 97 with no stdout); a
        clean exit also needs its stdout, which can arrive later on a lagging
        filesystem."""
        ev = self._ev(m)
        code, out = ev / "exit-code", ev / "stdout"
        if not code.exists():
            return False
        if code.read_text().strip() != "0":
            return True
        return out.exists() and out.stat().st_size > 0

    def _settled(self, m: Measure) -> bool:
        """Wait a little for a finished job's files. A shared filesystem can
        show the scheduler's terminal state before the job's exit-code and
        stdout reach the node reading them (a second site, 2026-09-15: a
        measured improvement was read as "no result"). True once the result
        is readable; False after RESULT_SETTLE_S."""
        deadline = time.monotonic() + RESULT_SETTLE_S
        while not self._readable(m):
            if time.monotonic() >= deadline:
                return False
            time.sleep(RESULT_POLL_S)
        return True

    def _end_state(self, m: Measure) -> str:
        job_id = self._marker(m)
        try:
            return self.compute.status(job_id) if job_id else ""
        except Exception:
            return ""

    def _infra_retry_path(self, m: Measure) -> Path:
        return self._ev(m) / "infra-retries.json"

    def _retry_journal(self, m: Measure) -> dict[str, Any]:
        """The measure's persisted no-result count, {} when absent or unreadable."""
        try:
            data = json.loads(self._infra_retry_path(m).read_text())
        except (OSError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}

    def _retry_no_result(self, m: Measure, state: str) -> tuple[str, bool]:
        """A dispatched eval that ended without a result. A baseline (its tree
        is the fixed comparison base) or a cleanly completed job points at the
        infrastructure, not the code: journal the failure. The count includes
        the original attempt and retries reserved before submission;
        re-dispatch up to the original attempt plus two retries, then park
        until an operator fixes the cause and deletes the journal. Anything
        else is the measure's own failure.
        A crash between reserving and submitting spends that retry, erring
        toward fewer retries, never more."""
        prior = self._retry_journal(m)
        job_id = self._marker(m) or prior.get("job_id", "")
        baseline = m.name == "baseline" or (m.name.startswith("sib-") and m.name.endswith("-base"))
        code_file = self._ev(m) / "exit-code"
        clean = state.startswith("COMPLETED") or (
            code_file.exists() and code_file.read_text().strip() == "0"
        )
        # a journal naming THIS job means this delivery was already classified
        # as infra before a crash — an unavailable status must not fail it
        if not (baseline or clean or prior.get("job_id") == job_id):
            raise EvalError(f"measure {m.name}: {_no_result_note(job_id, state)}")
        failures = prior.get("retries", 0) or 1
        note = (
            f"measure {m.name}: job {job_id} ended {state or 'UNKNOWN'}; "
            "results could not be written (infrastructure failure)"
        )
        exhausted = failures >= 3
        if exhausted:
            note += (
                f"; 2 retries exhausted; parked until an operator fixes the cause "
                f"and deletes {self._infra_retry_path(m)}"
            )
        from outerloop.harness_cli import write_atomic

        try:
            write_atomic(
                self._infra_retry_path(m),
                json.dumps({"retries": failures, "job_id": job_id, "note": note}),
            )
        except OSError:
            # without the journal the retry count cannot survive a restart:
            # park the run now rather than re-dispatch without a bound
            exhausted = True
            note += "; retry state could not be saved; parked uncharged"
        log.warning("%s", note)
        return note, exhausted

    def _marker(self, m: Measure) -> str:
        f = self._ev(m) / "submitted"
        return f.read_text().strip() if f.exists() else ""

    def _dispatch(self, m: Measure) -> str:
        verify_target_image(self.image, self.image_sha256)
        script = write_eval_job(
            self.run_dir,
            self._slot(m),
            repo_root=self.repo_root,
            snapshot_sha=m.tree_sha,
            command=m.command,
            image=self.image,
            image_sha256=self.image_sha256,
            extra_env=m.env(),
            gpus=m.gpus,
            nodes=m.nodes,
            seed_cache=self.seed_cache,
        )
        account, partition = self._placement(m)
        spec: JobSpec = eval_job_spec(
            script,
            job_name=self._job_name(m),
            account=account,
            qos=self.qos,
            partition=partition,
            eval_minutes=self.eval_minutes,
            gpus=m.gpus,
            nodes=m.nodes,
            gpu_type=self.gpu_type if m.gpus and self.compute.has_lanes else "",
            extra=self.gpu_extra if m.gpus and self.compute.has_lanes else (),
        )
        from outerloop.harness_cli import write_atomic
        from outerloop.operator_limits import CapacityError, run_target, state_root, submit_batch

        prior = self._retry_journal(m)
        if prior:
            # Reserve the retry before submission, even if its marker is lost.
            try:
                write_atomic(
                    self._infra_retry_path(m),
                    json.dumps({**prior, "retries": prior["retries"] + 1}),
                )
            except OSError:
                raise MeasurementPending(
                    (), capacity_wait=True, note="retry state could not be saved; parked uncharged"
                ) from None
        # recorded before submission: the image file may be replaced while the
        # run parks, and a crash after submit must not lose the digest
        digest = image_digest(self.image)
        if digest:
            (self._ev(m) / "image-sha256").write_text(digest)
        try:
            job_id = submit_batch(
                state_root(self.run_dir),
                run_target(self.run_dir),
                self.compute,
                [spec],
            )[0]
        except CapacityError:
            if prior:
                write_atomic(self._infra_retry_path(m), json.dumps(prior))
            raise
        (self._ev(m) / "submitted").write_text(job_id)
        log.info("dispatched measure %s (sha %s) as job %s", m.name, m.tree_sha[:12], job_id)
        return job_id

    def results(self, measures: list[Measure]) -> dict[str, float]:
        """Every measure's value, or PARK / FAIL. The CLUSTER is the source of
        truth for liveness (a job named for the measure, found by squeue),
        never just the local marker — so a submitter that died before writing
        its id cannot cause a duplicate submit. Per not-yet-done measure:
          * a live job with this name -> park on its id (authoritative);
          * a marker or retry journal but NO live job -> vanished without a
            result: baseline or clean completion -> infrastructure retry;
            unknown / signal death of a candidate -> EvalError, never resubmit;
          * no live job, marker, or retry journal -> dispatch;
          * squeue unavailable -> park (marker id if any) rather than risk a
            duplicate; the wake set may be empty -> the sweep deadline retries.
        """
        pending: list[str] = []
        blind = False
        capacity_wait = False
        infra_notes: dict[str, str] = {}
        for m in measures:
            if self._readable(m):
                continue
            prior = self._retry_journal(m)
            if prior:
                # a measure on infra retries parks uncharged, carrying the
                # journal's note; with the original attempt and both retries
                # lost, it parks for an operator instead of dispatching again
                capacity_wait = True
                infra_notes[m.name] = str(prior.get("note", ""))
            try:
                live = self.compute.job_id_for_name(self._job_name(m))
            except Exception:
                # cannot tell if it is running: do NOT dispatch (would risk a
                # duplicate) and do NOT declare it dead — re-check next wake
                marker = self._marker(m)
                if marker:
                    pending.append(marker)
                else:
                    blind = True
                continue
            if live:
                pending.append(live)  # queued or running — the real job id
                continue
            if self._marker(m) or prior:
                # was dispatched, not live, no result -> died before result,
                # unless the files are merely late on the shared filesystem
                if self._settled(m):
                    continue
                infra_notes[m.name], exhausted = self._retry_no_result(m, self._end_state(m))
                capacity_wait = True
                if exhausted:
                    blind = True
                    continue
            # A first submission has no retry journal to preserve a lost marker.
            from outerloop.operator_limits import CapacityError

            try:
                job_id = self._dispatch(m)
            except CapacityError as exc:
                capacity_wait = True
                log.warning("measure %s waiting for capacity: %s", m.name, exc)
                blind = True
                continue
            if self._readable(m):
                continue  # a synchronous compute finished the job inside submit
            try:
                state = self.compute.status(job_id)
            except Exception:
                state = ""  # status unknown right after submit is normal; park
            if state and is_terminal(state):
                # the job already ENDED without writing a result (a local
                # timeout, an instant cluster failure): parking would wait on
                # a job that will never deliver — fail like a vanished job,
                # once the filesystem has had its moment
                if self._settled(m):
                    continue
                infra_notes[m.name], exhausted = self._retry_no_result(m, state)
                capacity_wait = True
                blind = True
                continue
            pending.append(job_id)
        if pending or blind:
            raise MeasurementPending(
                tuple(pending), capacity_wait=capacity_wait, note="; ".join(infra_notes.values())
            )
        out: dict[str, float] = {}
        for m in measures:
            self._settled(m)  # exit-code seen, stdout possibly still on its way
            try:
                out[m.name] = read_eval_result(self.run_dir, self._slot(m), m.metric)
            except EvalError as exc:
                raise EvalError(self._explain_signal_exit(m, str(exc))) from None
        return out

    def _explain_signal_exit(self, m: Measure, message: str) -> str:
        """Exit 143 is the job script's record of a TERM: Slurm sends one at
        the walltime, on scancel, and on preemption alike, so only its end
        state for the job says which. The walltime case is the author's to
        fix (more minutes); the others are the cluster's."""
        try:
            code = (self._ev(m) / "exit-code").read_text().strip()
        except OSError:
            return message
        if code != "143":
            return message
        job_id = self._marker(m)
        try:
            state = self.compute.status(job_id) if job_id.isdigit() else ""
        except Exception:
            state = ""
        if state.startswith("TIMEOUT"):
            why = (
                "was killed at its walltime (exit 143); a slower run needs more minutes "
                "than were declared for its eval"
            )
        elif state.startswith("CANCELLED"):
            why = "was cancelled (exit 143)"
        elif state.startswith("PREEMPTED"):
            why = "was preempted (exit 143); nothing about the tree is known"
        else:
            why = "was killed by a signal (exit 143)"
        return f"measure {m.name} {why}; {message}"


@dataclass(frozen=True)
class DispatchSettings:
    """The cluster coordinates a dispatched measurer needs, grouped so the
    composition root (the climb CLI) reads them ONCE from its args/env and the
    climb just carries them. The per-run pieces (run dir, snapshot repo, the
    benchmark's eval hint, the run tag) are bound at build time by `measurer`,
    so this stays a static description of WHERE to dispatch, not a live handle
    to one run."""

    compute: Compute
    image: str
    account: str
    partition: str
    # the GPU lane: where jobs of a benchmark with `gpus > 0` go. Empty
    # gpu_partition = this deployment cannot place GPU jobs (the tick refuses
    # to launch such benchmarks); empty gpu_account = same account as CPU jobs.
    gpu_partition: str = ""
    gpu_account: str = ""
    # the target's seed cache (evalcache.seed_dir), copied into every job
    seed_cache: Path | None = None
    qos: str = ""

    gpu_lanes: dict[str, GpuLane] = field(default_factory=dict)
    target: str = ""

    image_sha256: str = ""

    def for_contract(self, contract: Contract) -> DispatchSettings:
        """Bind the trusted contract's image for fresh climbs and wakes."""
        if contract.environment is None:
            return self
        env = contract.environment
        verify_target_image(env.container, env.sha256)
        return replace(self, image=env.container, image_sha256=env.sha256)

    def lane(self, gpus: int) -> GpuLane:
        if gpus <= 0 or not self.compute.has_lanes:
            return GpuLane(self.partition, self.account)
        lane = self.gpu_lanes.get(self.target)
        if lane is not None:
            return GpuLane(lane.partition, lane.account or self.account, lane.gpu_type, lane.extra)
        account, partition = self._fleet_placement(gpus)
        return GpuLane(partition, account)

    def placement(self, gpus: int) -> tuple[str, str]:
        lane = self.lane(gpus)
        return lane.account, lane.partition

    def _fleet_placement(self, gpus: int) -> tuple[str, str]:
        """(account, partition) for a job needing `gpus` GPUs. Raises when a
        GPU job has no lane — a queue that can never run is worse than a
        loud refusal. A backend without lanes (local compute) runs every job,
        GPUs included, on the default placement."""
        if gpus <= 0 or not self.compute.has_lanes:
            return self.account, self.partition
        if not self.gpu_partition:
            raise ValueError(
                f"benchmark needs {gpus} GPU(s) but no GPU lane is configured "
                "(set OUTERLOOP_GPU_PARTITION)"
            )
        return self.gpu_account or self.account, self.gpu_partition

    def measurer(
        self, run_dir: Path, repo_root: Path, eval_minutes: int, run_tag: str
    ) -> DispatchedMeasurer:
        """Bind these coordinates to one run's dispatched measurer. `repo_root`
        is the workspace whose `refs/dispatch/*` snapshots the eval jobs check
        out; `eval_minutes` is the benchmark's contract hint (clamped in the
        job spec). GPUs are per MEASURE (Measure.gpus): the measurer carries
        the lane and places each measure when it dispatches it."""
        lane = (
            self.lane(1)
            if self.target in self.gpu_lanes
            else GpuLane(self.gpu_partition, self.gpu_account)
        )
        return DispatchedMeasurer(
            compute=self.compute,
            run_dir=run_dir,
            repo_root=repo_root,
            image=self.image,
            image_sha256=self.image_sha256,
            account=self.account,
            qos=self.qos,
            partition=self.partition,
            eval_minutes=eval_minutes,
            run_tag=run_tag,
            gpu_partition=lane.partition,
            gpu_account=lane.account,
            gpu_type=lane.gpu_type,
            gpu_extra=lane.extra,
            # target-wide, beside the run dirs: every attempt on one base
            # shares its cached baseline measurement (Benchmark.baseline)
            baseline_cache=run_dir.parent / "baselines",
            seed_cache=self.seed_cache,
        )
