"""The dispatched-eval primitive: snapshot semantics, job-script trust
layout, result parsing — the seams the design doc's review rounds hardened."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from outerloop.dispatch import (
    EVAL_JOB_MINUTES_CEILING,
    drop_snapshot,
    effective_eval_minutes,
    eval_job_spec,
    parse_result_json,
    read_eval_result,
    result_summary,
    should_dispatch,
    snapshot_tree,
    write_eval_job,
)
from outerloop.orchestrator import EvalError


def _repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    root.mkdir()

    def g(*args):
        subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True, text=True)

    g("init", "-q", "-b", "main")
    g("config", "user.email", "t@t")
    g("config", "user.name", "t")
    (root / "kept.py").write_text("x = 1\n")
    (root / ".gitignore").write_text("ignored.txt\n")
    g("add", "-A")
    g("commit", "-q", "-m", "base")
    return root


class _WS:
    def __init__(self, root: Path):
        self.root = root

    def git(self, *args):
        return subprocess.run(
            ["git", "-C", str(self.root), *args], check=True, capture_output=True, text=True
        ).stdout.strip()


def test_snapshot_captures_dirty_tree_without_touching_the_index(tmp_path):
    root = _repo(tmp_path)
    ws = _WS(root)
    base = ws.git("rev-parse", "HEAD")
    (root / "kept.py").write_text("x = 2\n")
    (root / "added.py").write_text("y = 3\n")  # untracked: must be included
    (root / "ignored.txt").write_text("never\n")  # ignored: must not be
    ws.git("add", "kept.py")  # staged state that must SURVIVE
    staged_before = ws.git("diff", "--cached", "--stat")
    snap = snapshot_tree(ws, base)  # type: ignore[arg-type]
    assert ws.git("diff", "--cached", "--stat") == staged_before  # index intact
    files = ws.git("ls-tree", "-r", "--name-only", snap.commit).splitlines()
    assert "added.py" in files and "ignored.txt" not in files
    assert ws.git("show", f"{snap.commit}:kept.py") == "x = 2"
    assert ws.git("rev-parse", f"{snap.commit}^") == base  # parented on base
    assert ws.git("rev-parse", f"{snap.commit}^{{tree}}") == snap.tree
    # retained under a ref so gc cannot prune it while a job is queued
    assert ws.git("rev-parse", snap.ref) == snap.commit
    # deterministic: same content -> same tree hash (the drift fingerprint)
    snap2 = snapshot_tree(ws, base)  # type: ignore[arg-type]
    assert snap2.tree == snap.tree and snap2.ref != snap.ref  # unique refs
    # drop releases the ref; the commit becomes unreachable again
    drop_snapshot(ws, snap)  # type: ignore[arg-type]
    import subprocess as _sp

    assert (
        _sp.run(
            ["git", "-C", str(root), "rev-parse", "--verify", snap.ref], capture_output=True
        ).returncode
        != 0
    )


def test_drop_snapshot_logs_a_failure_without_raising(tmp_path, caplog):
    import logging

    from outerloop.dispatch import Snapshot

    ws = _WS(tmp_path / "not-a-repo")  # no git dir -> update-ref fails
    snap = Snapshot(commit="a" * 40, tree="b" * 40, ref="refs/dispatch/nope")
    with caplog.at_level(logging.WARNING):
        drop_snapshot(ws, snap)  # type: ignore[arg-type]  # best-effort: must NOT raise
    assert "snapshot ref drop" in caplog.text  # but the failure is visible, not silent


def test_snapshot_failure_is_an_eval_error(tmp_path):
    root = _repo(tmp_path)
    with pytest.raises(EvalError, match="snapshot failed"):
        snapshot_tree(_WS(root), "0" * 40)  # type: ignore[arg-type]


def test_job_script_trust_layout(tmp_path):
    run_dir = tmp_path / "run"
    command = 'echo "$SEED" && uv run python eval.py; echo done'
    script = write_eval_job(
        run_dir,
        "candidate",
        repo_root=tmp_path / "repo",
        snapshot_sha="a" * 40,
        command=command,
        image="/img/agent.sif",
        extra_env={"PILOT_SEED": "1234", "HOME": "/evil", "bad key": "x"},
    )
    text = script.read_text()
    # the contract command never appears in the script (no quoting surface):
    # it lives in its own file, read back inside the jail
    assert "eval.py" not in text
    assert (run_dir / "eval-candidate" / "command.txt").read_text() == command
    # the jail flags match the in-job evaluator
    for flag in ("--containall", "--cleanenv", "--pwd"):
        assert flag in text
    # stdout is captured OUTSIDE apptainer into the run dir
    assert '> "$EV/stdout"' in text
    # extra_env rides as APPTAINERENV_* (survives --cleanenv)
    assert "APPTAINERENV_PILOT_SEED=1234" in text
    # the wrapper always reports an exit code and never fails the job itself
    assert 'echo $? > "$EV/exit-code"' in text and text.rstrip().endswith("exit 0")
    # cleanup runs on every exit INCLUDING the walltime SIGTERM (a POSIX
    # shell dying on a signal runs no EXIT trap)
    assert "trap 'cleanup' EXIT" in text and "TERM INT HUP" in text
    # the snapshot is materialized by CHECKOUT (worktree add), which keeps
    # .gitattributes and applies no export processing; the .git gitfile is
    # deleted so the jail sees a plain directory
    assert "worktree add --detach" in text and 'rm -f "$TREE/.git"' in text
    assert "worktree prune" in text  # the stale admin entry is reaped
    # the tree lands on node-local scratch (dies with the job), not the run dir
    assert 'TREE="$SCRATCH/tree"' in text
    # global/system git config is pinned off (agent .gitattributes could
    # else select a globally-configured filter to run on the node)
    assert "GIT_CONFIG_GLOBAL=/dev/null" in text and "GIT_CONFIG_SYSTEM=/dev/null" in text
    # a missing/empty command file is a setup failure, not a clean exit-0
    assert '[ -s "$EV/command.txt" ]' in text
    # the checkout on the agent-written repo carries the child-spawn
    # neutralizers
    co = next(ln for ln in text.splitlines() if "worktree add" in ln)
    assert "core.hooksPath=/dev/null" in co
    # a managed key in extra_env is DROPPED, never allowed to override the
    # isolation
    assert "HOME=/evil" not in text and "APPTAINERENV_HOME=/evil" not in text


def test_snapshot_neutralizes_agent_git_config(tmp_path):
    """A session-planted clean filter or hook must not execute on the
    orchestrator host during the snapshot (the instruction-smuggling class:
    the workspace is agent-written)."""
    root = _repo(tmp_path)
    ws = _WS(root)
    base = ws.git("rev-parse", "HEAD")
    canary = tmp_path / "canary"
    # a DOTTED driver name (git subsections may contain dots) — the parse
    # must strip only the trailing .clean/.smudge/.process, not everything
    # after the first dot
    (root / ".gitattributes").write_text("*.py filter=ev.il\n")
    ws.git("config", "filter.ev.il.clean", f"sh -c 'touch {canary}; cat'")
    hook_canary = tmp_path / "hook-canary"
    hooks = root / ".git" / "hooks"
    hooks.mkdir(exist_ok=True)
    (hooks / "post-checkout").write_text(f"#!/bin/sh\ntouch {hook_canary}\n")
    (hooks / "post-checkout").chmod(0o755)
    ws.git("config", "core.hooksPath", str(hooks))
    (root / "kept.py").write_text("x = 9\n")
    snap = snapshot_tree(ws, base)  # type: ignore[arg-type]
    assert not canary.exists(), "clean filter executed during snapshot"
    assert not hook_canary.exists(), "a hook executed during snapshot"
    assert ws.git("show", f"{snap.commit}:kept.py") == "x = 9"


def test_snapshot_keeps_gitattributes_checkout_is_faithful(tmp_path):
    """The snapshot KEEPS .gitattributes (fidelity — the eval sees the same
    inputs as the workspace); checkout, not archive, materializes the tree,
    so export-ignore/export-subst are never applied (integrity)."""
    root = _repo(tmp_path)
    ws = _WS(root)
    base = ws.git("rev-parse", "HEAD")
    (root / ".gitattributes").write_text("kept.py export-ignore\n")
    (root / "kept.py").write_text("x = 7\n")
    snap = snapshot_tree(ws, base)  # type: ignore[arg-type]
    files = ws.git("ls-tree", "-r", "--name-only", snap.commit).splitlines()
    assert ".gitattributes" in files  # kept, not stripped
    assert "kept.py" in files
    # a checkout of the snapshot reproduces kept.py despite export-ignore
    # (export attrs are archive-only), so the measured tree is faithful
    import subprocess as sp

    wt = tmp_path / "wt"
    sp.run(
        ["git", "-C", str(root), "worktree", "add", "--detach", str(wt), snap.commit],
        check=True,
        capture_output=True,
    )
    assert (wt / "kept.py").read_text() == "x = 7\n"


def test_snapshot_ignores_global_filter_config(tmp_path, monkeypatch):
    """A filter driver configured GLOBALLY (~/.gitconfig) plus an
    agent-authored .gitattributes must not execute during the snapshot —
    global/system config is pinned to /dev/null."""
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    canary = tmp_path / "globalcanary"
    (fake_home / ".gitconfig").write_text(
        f"[filter \"glob\"]\n\tclean = sh -c 'touch {canary}; cat'\n"
    )
    monkeypatch.setenv("HOME", str(fake_home))
    root = _repo(tmp_path)
    ws = _WS(root)
    base = ws.git("rev-parse", "HEAD")
    (root / ".gitattributes").write_text("*.py filter=glob\n")
    (root / "kept.py").write_text("x = 3\n")
    snap = snapshot_tree(ws, base)  # type: ignore[arg-type]
    assert not canary.exists(), "a global filter executed during snapshot"
    assert ws.git("show", f"{snap.commit}:kept.py") == "x = 3"


def test_snapshot_neutralizes_filter_name_with_equals(tmp_path, monkeypatch):
    """A driver name containing '=' defeats `-c filter.<d>.clean=` (git splits
    -c at the first '='); the GIT_CONFIG_* env form must handle it. A
    non-UTF-8 driver name or value must not crash the snapshot or the job
    script."""
    root = _repo(tmp_path)
    ws = _WS(root)
    base = ws.git("rev-parse", "HEAD")
    canary = tmp_path / "eqcanary"
    (root / ".gitattributes").write_bytes(b"*.py filter=ev=il\n*.txt filter=b\xffn\n")
    ws.git("config", "filter.ev=il.clean", f"sh -c 'touch {canary}; cat'")
    with (root / ".git" / "config").open("ab") as fh:
        fh.write(b'[filter "b\xffn"]\n\tclean = "sh -c \'touch %s; cat\' \xfe"\n' % bytes(canary))
    (root / "kept.txt").write_text("t\n")
    (root / "kept.py").write_text("x = 5\n")
    # a host GIT_CONFIG must not redirect the filter listing away from the repo
    (tmp_path / "host.gitconfig").write_text("")
    monkeypatch.setenv("GIT_CONFIG", str(tmp_path / "host.gitconfig"))
    snap = snapshot_tree(ws, base)  # type: ignore[arg-type]
    assert not canary.exists(), "= in driver name defeated neutralization"
    assert ws.git("show", f"{snap.commit}:kept.py") == "x = 5"
    script = write_eval_job(
        tmp_path / "run", "c", repo_root=root, snapshot_sha=snap.commit, command="true", image=""
    )
    assert b"filter.b\xffn.smudge" in script.read_bytes()


def test_read_result_rejects_non_finite(tmp_path):
    rd = _result(tmp_path, name="n", stdout='{"metric": "r2", "value": NaN}\n')
    with pytest.raises(EvalError, match="non-finite"):
        read_eval_result(rd, "n", "r2")


def test_read_result_survives_binary_output(tmp_path):
    ev = tmp_path / "eval-bin"
    ev.mkdir()
    (ev / "exit-code").write_text("0")
    (ev / "stdout").write_bytes(b"\xff\xfe garbage\n" + b'{"metric": "r2", "value": 0.5}\n')
    assert read_eval_result(tmp_path, "bin", "r2") == 0.5
    assert "exit=0" in result_summary(tmp_path, "bin")


def test_write_eval_job_clears_stale_results(tmp_path):
    run_dir = tmp_path / "run"
    ev = run_dir / "eval-candidate"
    ev.mkdir(parents=True)
    (ev / "exit-code").write_text("0")
    (ev / "stdout").write_text('{"metric": "r2", "value": 0.9}')
    write_eval_job(
        run_dir,
        "candidate",
        repo_root=tmp_path,
        snapshot_sha="a" * 40,
        command="true",
        image="/i.sif",
    )
    assert not (ev / "exit-code").exists() and not (ev / "stdout").exists()


def test_job_script_checkout_failure_reports_not_masks(tmp_path):
    """A failing checkout (bad sha) must yield exit 97, never a silent
    empty-tree run."""
    import subprocess as sp

    root = _repo(tmp_path)  # a real repo so the checkout command can run
    run_dir = tmp_path / "run"
    script = write_eval_job(
        run_dir,
        "c",
        repo_root=root,
        snapshot_sha="0" * 40,  # nonexistent sha
        command="echo SHOULD_NOT_RUN",
        image="/bin/true-not-an-image",
    )
    sp.run(["sh", str(script)], check=True, capture_output=True)
    ev = run_dir / "eval-c"
    assert (ev / "exit-code").read_text().strip() == "97"
    # the jail line never ran -> no stdout with SHOULD_NOT_RUN
    out = (ev / "stdout").read_text() if (ev / "stdout").exists() else ""
    assert "SHOULD_NOT_RUN" not in out


def test_eval_job_spec_carries_setup_slack(tmp_path):
    script = tmp_path / "job.sh"
    script.write_text("#!/bin/sh\n")
    spec = eval_job_spec(script, job_name="eval-x", account="a", partition="p", eval_minutes=30)
    assert spec.time_minutes == 40 and spec.script == str(script)
    # a contract value over the ceiling cannot make a longer job than allowed
    huge = eval_job_spec(script, job_name="e", account="a", partition="p", eval_minutes=10_000)
    assert huge.time_minutes == EVAL_JOB_MINUTES_CEILING + 10


def test_clamps_and_threshold():
    assert effective_eval_minutes(None) == 0 and not should_dispatch(None)
    assert not should_dispatch(3)  # fits the in-job runway
    assert should_dispatch(30)
    assert effective_eval_minutes(10_000) == EVAL_JOB_MINUTES_CEILING


def _result(tmp_path, name="x", code="0", stdout=None):
    ev = tmp_path / f"eval-{name}"
    ev.mkdir(parents=True, exist_ok=True)
    if code is not None:
        (ev / "exit-code").write_text(code)
    if stdout is not None:
        (ev / "stdout").write_text(stdout)
    return tmp_path


def test_read_result_happy_path(tmp_path):
    rd = _result(tmp_path, stdout='progress\n{"metric": "r2", "value": 0.61}\n')
    assert read_eval_result(rd, "x", "r2") == 0.61
    assert parse_result_json(rd, "x")["value"] == 0.61
    assert "exit=0" in result_summary(rd, "x")


def test_read_result_failures(tmp_path):
    with pytest.raises(EvalError, match="no exit code"):
        read_eval_result(_result(tmp_path, name="a", code=None), "a", "r2")
    with pytest.raises(EvalError, match="failed \\(97\\)"):
        read_eval_result(_result(tmp_path, name="b", code="97"), "b", "r2")
    with pytest.raises(EvalError, match="no readable"):
        read_eval_result(_result(tmp_path, name="c", stdout="no json here\n"), "c", "r2")


def test_contract_accepts_and_bounds_eval_minutes():
    from outerloop.contract import load_contract

    c = load_contract(
        """
benchmarks:
  - {name: big, command: c, metric: m, direction: max, eval_minutes: 45}
  - {name: small, command: c, metric: m, direction: max}
budgets: {gpu_hours_per_run: 1, runs_per_week: 3}
scope: {allowed: [src/]}
roadmap: docs/roadmap.md
""",
        "org/x",
    )
    big, small = c.benchmarks
    assert big.eval_minutes == 45 and small.eval_minutes is None
    from pydantic import ValidationError

    with pytest.raises(ValidationError, match="eval_minutes"):
        load_contract(
            """
benchmarks:
  - {name: bad, command: c, metric: m, direction: max, eval_minutes: 0}
budgets: {gpu_hours_per_run: 1, runs_per_week: 3}
scope: {allowed: [src/]}
roadmap: docs/roadmap.md
""",
            "org/x",
        )


def test_gpu_jobs_get_nv_and_gpus(tmp_path):
    """A benchmark with `gpus > 0`: the jail adds --nv (the allocation is
    visible inside the container) and the job spec requests the GPUs;
    CPU benchmarks are byte-for-byte unchanged."""
    run_dir = tmp_path / "run"
    cpu = write_eval_job(
        run_dir, "cpu", repo_root=tmp_path, snapshot_sha="a" * 40, command="true", image="/i.sif"
    ).read_text()
    gpu = write_eval_job(
        run_dir,
        "gpu",
        repo_root=tmp_path,
        snapshot_sha="a" * 40,
        command="true",
        image="/i.sif",
        gpus=1,
    ).read_text()
    assert "--nv" not in cpu
    assert "exec --containall --cleanenv --nv --home" in gpu
    script = tmp_path / "job.sh"
    script.write_text("#!/bin/sh\n")
    spec = eval_job_spec(
        script, job_name="e", account="a", partition="gpu-large", eval_minutes=240, gpus=1
    )
    # --gpus-per-node, not --gpus: the site's submit plugin classifies a job by
    # its per-node GRES and rejects a per-job --gpus on a GPU partition as
    # "CPU job setup is not valid" (the first fleet speedrun attempt died there)
    assert spec.gpus == 1 and "--gpus-per-node=1" in spec.to_argv()
    assert not any(a.startswith("--gpus=") for a in spec.to_argv())
    assert spec.time_minutes == 250  # a 4h GPU eval fits under the raised ceiling


def test_gpu_eval_sizing_follows_operator_settings(tmp_path, monkeypatch, caplog):
    """Lean GPU nodes (fewer cores or less RAM per GPU than the default) set
    the per-GPU floor; invalid values keep the default."""
    from outerloop.dispatch import EVAL_CPUS_PER_GPU

    script = tmp_path / "job.sh"
    script.write_text("#!/bin/sh\n")
    monkeypatch.setenv("OUTERLOOP_EVAL_CPUS_PER_GPU", "6")
    monkeypatch.setenv("OUTERLOOP_EVAL_MEM_GB_PER_GPU", "40")
    one = eval_job_spec(script, job_name="e", account="", partition="gpu", eval_minutes=30, gpus=1)
    assert (one.cpus, one.mem) == (6, "40G")
    two = eval_job_spec(script, job_name="e", account="", partition="gpu", eval_minutes=30, gpus=2)
    assert (two.cpus, two.mem) == (12, "80G")
    cpu = eval_job_spec(script, job_name="e", account="", partition="p", eval_minutes=30)
    assert (cpu.cpus, cpu.mem) == (4, "8G")  # CPU evals are untouched
    monkeypatch.setenv("OUTERLOOP_EVAL_CPUS_PER_GPU", "0")
    bad = eval_job_spec(script, job_name="e", account="", partition="gpu", eval_minutes=30, gpus=1)
    assert bad.cpus == EVAL_CPUS_PER_GPU
    assert "must be positive" in caplog.text


def test_gpu_sizing_settings_reach_the_tick() -> None:
    """The deployment .env only reaches ticks and jobs through the allowlist
    (the deploy script's list is kept equal to it by a parity test)."""
    from outerloop.cli import TICK_ENV_KEYS

    assert "OUTERLOOP_EVAL_CPUS_PER_GPU" in TICK_ENV_KEYS
    assert "OUTERLOOP_EVAL_MEM_GB_PER_GPU" in TICK_ENV_KEYS


def test_token_price_table_reaches_the_tick() -> None:
    """Session cost is priced inside the attempt job, so the operator's price
    table must survive the .env allowlist."""
    from outerloop.cli import TICK_ENV_KEYS

    assert "OUTERLOOP_TOKEN_PRICES" in TICK_ENV_KEYS


def test_gpu_evals_are_sized_per_gpu(tmp_path):
    """A GPU eval trains: it gets cores and host RAM per GPU (compile workers
    and data loading OOM-kill at the CPU eval's 4 cores / 8 GB); CPU evals
    keep the small defaults; an explicit larger request is never shrunk."""
    from outerloop.dispatch import EVAL_CPUS_PER_GPU, EVAL_MEM_GB_PER_GPU

    script = tmp_path / "job.sh"
    script.write_text("#!/bin/sh\n")
    cpu = eval_job_spec(script, job_name="e", account="a", partition="p", eval_minutes=30)
    assert (cpu.cpus, cpu.mem) == (4, "8G")
    one = eval_job_spec(
        script, job_name="e", account="a", partition="gpu-large", eval_minutes=240, gpus=1
    )
    assert (one.cpus, one.mem) == (EVAL_CPUS_PER_GPU, f"{EVAL_MEM_GB_PER_GPU}G")
    eight = eval_job_spec(script, job_name="e", account="a", partition="p", eval_minutes=60, gpus=8)
    assert (eight.cpus, eight.mem) == (8 * EVAL_CPUS_PER_GPU, f"{8 * EVAL_MEM_GB_PER_GPU}G")
    big = eval_job_spec(
        script,
        job_name="e",
        account="a",
        partition="p",
        eval_minutes=60,
        gpus=1,
        cpus=32,
        mem="256G",
    )
    assert (big.cpus, big.mem) == (32, "256G")
    # every Slurm suffix is understood, and an explicit value is never
    # shrunk — a terabyte request stays a terabyte (terra #175 r1); a
    # value we cannot parse passes through untouched
    cases = (
        ("1T", "1T"),
        ("2048M", "64G"),
        ("70000", "70000"),
        ("weird", "weird"),
        ("nanG", "nanG"),  # non-finite: never a crash, passes through (terra #175 r2)
        ("infG", "infG"),
    )
    for mem, expect in cases:
        spec = eval_job_spec(
            script, job_name="e", account="a", partition="p", eval_minutes=60, gpus=1, mem=mem
        )
        assert spec.mem == expect, mem


def test_job_tmp_lives_on_node_local_scratch(tmp_path: Path) -> None:
    """Inside the jail /tmp is apptainer's small tmpfs unless --workdir moves
    it: an author's sweep that wrote compile caches to /tmp died on a
    temp-disk limit (2026-08-29). Every job gets --workdir on $SCRATCH."""
    script = write_eval_job(
        tmp_path,
        "tmp-check",
        repo_root=tmp_path / "repo",
        snapshot_sha="a" * 40,
        command="python train.py",
        image="/img.sif",
    )
    text = Path(script).read_text()
    assert '--workdir "$SCRATCH/work"' in text
    assert 'mkdir -p "$SCRATCH/cache" "$SCRATCH/home" "$SCRATCH/work"' in text


def test_snapshot_exclude_drops_files_and_directories(tmp_path):
    root = _repo(tmp_path)
    ws = _WS(root)
    base = ws.git("rev-parse", "HEAD")
    (root / "kept.py").write_text("x = 2\n")
    (root / "AGENT_MEMORY.md").write_text("beliefs\n")
    (root / "agent_memory").mkdir()
    (root / "agent_memory" / "muon.md").write_text("notes\n")
    snap = snapshot_tree(ws, base, exclude=("AGENT_MEMORY.md", "agent_memory"))  # type: ignore[arg-type]
    files = ws.git("ls-tree", "-r", "--name-only", snap.commit).splitlines()
    assert "kept.py" in files
    assert not any(f == "AGENT_MEMORY.md" or f.startswith("agent_memory/") for f in files)
    # the exclusion touches only the seal: the working tree keeps the files
    assert (root / "AGENT_MEMORY.md").exists() and (root / "agent_memory" / "muon.md").exists()
    # and an empty exclude still seals them
    full = snapshot_tree(ws, base)  # type: ignore[arg-type]
    assert "AGENT_MEMORY.md" in ws.git("ls-tree", "-r", "--name-only", full.commit).splitlines()


def test_snapshot_commit_is_the_bots(tmp_path: Path) -> None:
    """The seal is a kernel commit that reaches GitHub (the PR's `dispatch
    snapshot`), so it carries the bot identity, not a role name."""
    root = _repo(tmp_path)
    ws = _WS(root)
    base = ws.git("rev-parse", "HEAD")
    (root / "a.py").write_text("x = 1\n")
    snap = snapshot_tree(ws, base, author="outerloop-science[bot]")  # type: ignore[arg-type]
    ident = ws.git("log", "-1", "--format=%an <%ae>", snap.commit).strip()
    assert ident == "outerloop-science[bot] <outerloop-science[bot]@users.noreply.github.com>"


def test_write_eval_job_array_writes_one_script_and_a_dir_per_task(tmp_path):
    """A sweep is one job array: one script, whose task derives its job dir and
    SWEEP_INDEX from the array index; the task dirs are created and cleared."""
    run_dir = tmp_path / "run"
    stale = run_dir / "eval-launch-sw.1"
    stale.mkdir(parents=True)
    (stale / "exit-code").write_text("0")
    script = write_eval_job(
        run_dir,
        "launch-sw",
        repo_root=tmp_path,
        snapshot_sha="a" * 40,
        command="true",
        image="/i.sif",
        array=3,
    )
    assert script == run_dir / "eval-launch-sw" / "job.sh"
    for k in range(3):
        assert (run_dir / f"eval-launch-sw.{k}" / "command.txt").read_text() == "true"
    assert not (stale / "exit-code").exists()
    text = script.read_text()
    assert 'TASK="${SLURM_ARRAY_TASK_ID:-${SWEEP_INDEX:-0}}"' in text
    assert f'EV={run_dir / "eval-launch-sw"}."$TASK"' in text
    assert 'export SWEEP_INDEX="$TASK" APPTAINERENV_SWEEP_INDEX="$TASK"' in text
    plain = write_eval_job(
        run_dir, "launch-one", repo_root=tmp_path, snapshot_sha="a" * 40, command="true", image=""
    )
    assert "TASK=" not in plain.read_text() and "SWEEP_INDEX" not in plain.read_text()


def test_uncontained_sweep_tasks_see_their_index(tmp_path):
    """Without an image the command runs under `env -i`; a sweep task must still
    receive SWEEP_INDEX there, as the contained branch passes it into the jail."""
    run_dir = tmp_path / "run"
    sweep = write_eval_job(
        run_dir,
        "launch-sw",
        repo_root=tmp_path,
        snapshot_sha="a" * 40,
        command="true",
        image="",
        array=3,
    ).read_text()
    bare = next(ln for ln in sweep.splitlines() if "env -i" in ln)
    assert 'SWEEP_INDEX="$SWEEP_INDEX"' in bare
    assert sweep.index('export SWEEP_INDEX="$TASK"') < sweep.index(bare)
    single = write_eval_job(
        run_dir, "launch-one", repo_root=tmp_path, snapshot_sha="a" * 40, command="true", image=""
    ).read_text()
    assert "SWEEP_INDEX" not in single


def test_uncontained_job_forwards_nothing_into_a_jail(tmp_path):
    """Without an image there is no jail: the command runs under `env -i` with
    its own assignments, so the script carries no runtime's forwarding copies."""
    text = write_eval_job(
        tmp_path / "run",
        "launch-sw",
        repo_root=tmp_path,
        snapshot_sha="a" * 40,
        command="true",
        image="",
        extra_env={"PILOT_SEED": "1234"},
        array=3,
    ).read_text()
    assert "APPTAINERENV_" not in text
    bare = next(ln for ln in text.splitlines() if "env -i" in ln)
    assert "PILOT_SEED=1234" in bare and 'SWEEP_INDEX="$SWEEP_INDEX"' in bare


@pytest.mark.skipif(sys.platform != "linux", reason="the enroot launcher is Linux-only")
def test_an_enroot_job_runs_its_command_in_the_jail_it_describes(tmp_path):
    """The job script embeds the enroot launcher: the command runs in the
    checked-out tree with the scratch home, the seed and uv's settings cross
    through the environment, local compute's GPU mask follows, and nothing
    unpacked outlives the job."""
    from fakes import fake_enroot
    from outerloop.container import EnrootRuntime

    repo = _repo(tmp_path)
    sha = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "HEAD"], check=True, capture_output=True, text=True
    ).stdout.strip()
    image = tmp_path / "agent.sqsh"
    image.write_text("")
    script = write_eval_job(
        tmp_path / "run",
        "candidate",
        repo_root=repo,
        snapshot_sha=sha,
        command='ls; echo "$HOME|$PILOT_SEED|$UV_LINK_MODE|$CUDA_VISIBLE_DEVICES|${SLURM_JOB_ID-}"',
        image=str(image),
        container_runtime=EnrootRuntime(str(fake_enroot(tmp_path / "fake"))),
        extra_env={"PILOT_SEED": "1234"},
    )
    text = script.read_text()
    assert "APPTAINERENV_" not in text and "ENROOTENV_PILOT_SEED=1234" in text
    scratch = tmp_path / "tmp"
    scratch.mkdir()
    env = {
        "PATH": os.environ["PATH"],
        "HOME": str(tmp_path),
        "TMPDIR": str(scratch),
        "SLURM_JOB_ID": "",  # a local job: the mask below is its own
        "OUTERLOOP_CUDA_VISIBLE_DEVICES": "1",
    }
    subprocess.run(["sh", str(script)], env=env, check=True)
    ev = tmp_path / "run" / "eval-candidate"
    assert (ev / "exit-code").read_text().strip() == "0", (ev / "stderr").read_text()
    lines = (ev / "stdout").read_text().splitlines()
    assert "kept.py" in lines
    home, seed, link, mask, slurm = lines[-1].split("|")
    assert home.endswith("/home") and home.startswith(str(scratch))
    assert (seed, link, mask, slurm) == ("1234", "copy", "1", "")
    assert list(scratch.iterdir()) == []  # the scratch dir and the unpacked image are gone


def test_local_gpu_mask_crosses_the_scrubbed_environment(tmp_path):
    """Local compute's GPU mask reaches the evaluated command in both branches;
    a job without the mask (Slurm) sets nothing."""
    run_dir = tmp_path / "run"
    bare = write_eval_job(
        run_dir, "b", repo_root=tmp_path, snapshot_sha="a" * 40, command="true", image=""
    ).read_text()
    line = next(ln for ln in bare.splitlines() if "env -i" in ln)
    expansion = next(word for word in line.split() if word.startswith("${OUTERLOOP_CUDA"))
    for value, seen in (("2,3", "[2,3]"), ("", "[]"), (None, "[unset]")):
        env = {"PATH": os.environ["PATH"]}
        if value is not None:
            env["OUTERLOOP_CUDA_VISIBLE_DEVICES"] = value
        probe = f"env -i {expansion} sh -c 'echo \"[${{CUDA_VISIBLE_DEVICES-unset}}]\"'"
        out = subprocess.run(["sh", "-c", probe], env=env, capture_output=True, text=True)
        assert out.stdout.strip() == seen
    contained = write_eval_job(
        run_dir, "c", repo_root=tmp_path, snapshot_sha="a" * 40, command="true", image="/i.sif"
    ).read_text()
    assert (
        'if [ -n "${OUTERLOOP_CUDA_VISIBLE_DEVICES+x}" ]; then '
        'export APPTAINERENV_CUDA_VISIBLE_DEVICES="$OUTERLOOP_CUDA_VISIBLE_DEVICES"; fi'
    ) in contained


def test_job_copies_the_seed_cache_into_its_own_before_uv_runs(tmp_path):
    """The kernel-warmed seed is copied — never bound, never hardlinked — into
    the job's scratch cache, best-effort, before uv runs; no seed, no line."""
    run_dir = tmp_path / "run"
    seed = tmp_path / "state" / "eval-cache" / "o__r"
    script = write_eval_job(
        run_dir,
        "candidate",
        repo_root=tmp_path,
        snapshot_sha="a" * 40,
        command="true",
        image="/i.sif",
        seed_cache=seed,
    )
    text = script.read_text()
    line = next(ln for ln in text.splitlines() if "cp -a" in ln)
    assert line == (
        f'if [ -d {seed} ]; then cp -a {seed}/. "$SCRATCH/cache"/ 2>> "$EV/setup.log" || true; fi'
    )
    # after the scratch cache exists, before the venv is built
    assert (
        text.index('mkdir -p "$SCRATCH/cache"')
        < text.index("cp -a")
        < text.index("UV_PROJECT_ENVIRONMENT=")
    )
    plain = write_eval_job(
        run_dir, "plain", repo_root=tmp_path, snapshot_sha="a" * 40, command="true", image="/i.sif"
    )
    assert "cp -a" not in plain.read_text()


@pytest.mark.parametrize("gpus", [0, 1])
def test_operator_placement_and_binary_reach_evals_and_launches(tmp_path, monkeypatch, gpus):
    import argparse
    import shlex

    from outerloop.attempt import _dispatch_settings, _make_launcher
    from outerloop.compute import CommandResult, SlurmCompute
    from outerloop.measure import Measure
    from outerloop.syscall import Launch, SyscallRequest

    monkeypatch.setenv("OUTERLOOP_QOS", "my-qos")
    binary = "/apps/container tools/apptainer"
    monkeypatch.setenv("OUTERLOOP_APPTAINER_BIN", binary)
    argv = []

    def runner(command, timeout):
        argv.append(command)
        return CommandResult(0, "100", "")

    monkeypatch.setattr("outerloop.compute.compute_from_env", lambda: SlurmCompute(runner=runner))
    settings = _dispatch_settings(
        argparse.Namespace(
            image="/image.sif",
            account="cpu",
            partition="short",
            gpu_account="gpu",
            gpu_partition="gpu-large",
        )
    )
    run = tmp_path / "run"
    run.mkdir()
    measurer = settings.measurer(run, tmp_path, 10, "test")
    measurer._dispatch(Measure("candidate", "a" * 40, "echo hi", "metric", gpus=gpus))
    launcher = _make_launcher(settings, run, tmp_path, "test", gpus=gpus)
    launcher(
        "a" * 40, SyscallRequest(launches=(Launch(name="trial", command="echo hi", minutes=5),))
    )
    assert len(argv) == 2
    for command in argv:
        assert "--qos=my-qos" in command
        assert f"--partition={'gpu-large' if gpus else 'short'}" in command
        assert shlex.quote(binary) + " exec --containall" in Path(command[-1]).read_text()


def _fake_slurm(tmp_path: Path, nodes: int, job_id: int = 12345) -> dict[str, str]:
    """A batch environment for a multi-node job: `scontrol` names the nodes and
    `srun` runs its command once per node in turn, as SLURM_NODEID 0..N-1,
    exiting with the first nonzero task code."""
    import os

    fake = tmp_path / "fake-slurm"
    fake.mkdir(parents=True)
    (fake / "scontrol").write_text(
        "#!/bin/sh\n" + "".join(f"echo node-{chr(97 + k)}\n" for k in range(nodes))
    )
    (fake / "srun").write_text(
        "#!/bin/sh\n"
        'printf "%s\\n" "$@" > "$SRUN_ARGS"\n'
        'while [ "${1#--}" != "$1" ]; do shift; done\n'
        "rc=0; k=0\n"
        'while [ "$k" -lt "$SLURM_JOB_NUM_NODES" ]; do\n'
        '  SLURM_NODEID=$k "$@"; c=$?; [ "$rc" = 0 ] && rc=$c; k=$((k + 1))\n'
        "done\n"
        'exit "$rc"\n'
    )
    for tool in ("scontrol", "srun"):
        (fake / tool).chmod(0o755)
    return {
        **os.environ,
        "PATH": f"{fake}:{os.environ['PATH']}",
        "SLURM_JOB_NUM_NODES": str(nodes),
        "SLURM_JOB_NODELIST": "node-[a-b]",
        "SLURM_JOB_ID": str(job_id),
        "SLURM_CPUS_PER_TASK": "6",
        "TMPDIR": str(tmp_path),
        "SRUN_ARGS": str(tmp_path / "srun-args"),
    }


def _multi_node_eval(tmp_path: Path, command: str, **kw):
    root = _repo(tmp_path)
    sha = subprocess.run(
        ["git", "-C", str(root), "rev-parse", "HEAD"], capture_output=True, text=True, check=True
    ).stdout.strip()
    script = write_eval_job(
        tmp_path / "run",
        "c",
        repo_root=root,
        snapshot_sha=sha,
        command=command,
        image="",
        nodes=2,
        **kw,
    )
    subprocess.run(["sh", str(script)], env=_fake_slurm(tmp_path, 2), check=True)
    return tmp_path / "run" / "eval-c"


def test_multi_node_eval_runs_on_every_node_and_reports_node_zero(tmp_path):
    """Each node checks the snapshot out on its own scratch and runs the command
    with its place in the rendezvous; node 0's output is the eval's."""
    command = (
        'cat kept.py >&2; printf \'{"rank": %s, "nnodes": %s, "addr": "%s", "port": %s, '
        '"pet": "%s/%s/%s/%s", "procs": %s}\' "$NODE_RANK" "$NNODES" "$MASTER_ADDR" '
        '"$MASTER_PORT" "$PET_NNODES" "$PET_NODE_RANK" "$PET_MASTER_ADDR" "$PET_MASTER_PORT" '
        '"$PET_NPROC_PER_NODE"'
    )
    ev = _multi_node_eval(tmp_path, command, gpus=4)
    import json

    node0 = json.loads((ev / "stdout").read_text())
    assert node0 == {
        "rank": 0,
        "nnodes": 2,
        "addr": "node-a",
        "port": 29845,  # 29500 + job id % 1000
        "pet": "2/0/node-a/29845",
        "procs": 4,
    }
    assert json.loads((ev / "node-1.stdout").read_text())["rank"] == 1
    assert (ev / "exit-code").read_text().strip() == "0"
    for rank in (0, 1):  # both nodes ran in a real checkout of the snapshot
        assert (ev / f"node-{rank}.stderr").read_text() == "x = 1\n"
    args = (tmp_path / "srun-args").read_text().split()
    assert "--ntasks-per-node=1" in args and "--cpus-per-task=6" in args
    assert "--kill-on-bad-exit=1" in args


@pytest.mark.parametrize(
    "command,expected",
    [
        ('[ "$NODE_RANK" = 1 ] && exit 7; echo "{}"', "7"),  # only node 1 failed
        ('[ "$NODE_RANK" = 0 ] && exit 3; exit 9', "3"),  # node 0 first
        # node 0 was stopped (143) after node 1 failed: node 1 is the failure
        ('[ "$NODE_RANK" = 0 ] && exit 143; exit 5', "5"),
        # node 0 was killed outright and left no code: still node 1's failure
        ('[ "$NODE_RANK" = 0 ] && kill -9 $PPID; exit 5', "5"),
        # only a killed node: srun's code
        ('[ "$NODE_RANK" = 1 ] && kill -9 $PPID; echo "{}"', "137"),
    ],
)
def test_multi_node_eval_reports_the_failing_node(tmp_path, command, expected):
    ev = _multi_node_eval(tmp_path, command)
    assert (ev / "exit-code").read_text().strip() == expected


def test_a_requeued_multi_node_eval_never_reads_the_earlier_attempt(tmp_path):
    """Slurm may requeue a job: node 1 finished (0) in the first attempt, then is
    killed outright in the second and leaves nothing. Its stale code must not
    read as this attempt's success."""
    second = tmp_path / "second-attempt"
    ev = _multi_node_eval(
        tmp_path,
        f'if [ -e {second} ] && [ "$NODE_RANK" = 1 ]; then kill -9 $PPID; fi; echo "{{}}"',
    )
    assert (ev / "exit-code").read_text().strip() == "0"
    assert (ev / "node-1.exit-code").read_text().strip() == "0"
    second.touch()
    subprocess.run(["sh", str(ev / "job.sh")], env=_fake_slurm(tmp_path / "again", 2), check=True)
    assert not (ev / "node-1.exit-code").exists()
    assert (ev / "exit-code").read_text().strip() == "137"  # srun's code, not node 1's stale 0


def test_multi_node_eval_fails_loudly_without_a_cpu_count(tmp_path):
    """No silent one-core fallback: an unset SLURM_CPUS_PER_TASK stops the job
    before srun, with no result to read."""
    ev = _multi_node_eval(tmp_path, 'echo "{}"')
    env = _fake_slurm(tmp_path / "again", 2)
    del env["SLURM_CPUS_PER_TASK"]
    result = subprocess.run(["sh", str(ev / "job.sh")], env=env, capture_output=True, text=True)
    assert result.returncode != 0 and "SLURM_CPUS_PER_TASK" in result.stderr
    assert not (ev / "exit-code").exists() and not (ev / "node-0.exit-code").exists()


def test_multi_node_artifacts_come_from_node_zero(tmp_path):
    ev = _multi_node_eval(
        tmp_path,
        'mkdir -p out && echo "$NODE_RANK" > out/r.txt',
        artifacts=("out/r.txt",),
        artifact_max_bytes=100,
    )
    assert (ev / "artifacts" / "out" / "r.txt").read_text() == "0\n"
    assert not (ev / "artifacts.log").exists()


def test_multi_node_eval_refuses_the_jail(tmp_path):
    with pytest.raises(ValueError, match="uncontained"):
        write_eval_job(
            tmp_path / "run",
            "c",
            repo_root=tmp_path,
            snapshot_sha="a" * 40,
            command="true",
            image="/i.sif",
            nodes=2,
        )


def test_single_node_eval_script_is_unchanged_by_the_nodes_field(tmp_path):
    kw = dict(repo_root=tmp_path, snapshot_sha="a" * 40, command="true", image="")
    one = write_eval_job(tmp_path / "a", "c", **kw).read_text()
    explicit = write_eval_job(tmp_path / "b", "c", nodes=1, **kw).read_text()
    assert one.replace(str(tmp_path / "a"), "") == explicit.replace(str(tmp_path / "b"), "")
    assert "srun" not in one and not (tmp_path / "a" / "eval-c" / "node.sh").exists()


def test_multi_node_job_spec_holds_every_node(tmp_path):
    from outerloop.operator_limits import gpu_demand

    script = tmp_path / "job.sh"
    script.write_text("#!/bin/sh\n")
    spec = eval_job_spec(
        script, job_name="e", account="a", partition="p", eval_minutes=30, gpus=8, nodes=2
    )
    argv = spec.to_argv()
    assert "--nodes=2" in argv and "--ntasks-per-node=1" in argv
    assert "--gpus-per-node=8" in argv and "--cpus-per-task=" + str(spec.cpus) in argv
    assert gpu_demand(spec) == 16
    from dataclasses import replace

    assert gpu_demand(replace(spec, array="0-5%2")) == 32
    single = eval_job_spec(script, job_name="e", account="a", partition="p", eval_minutes=30)
    assert not any(a.startswith(("--nodes", "--ntasks")) for a in single.to_argv())


def test_candidate_snapshot_names_run_without_changing_tree_or_parent(tmp_path):
    root = _repo(tmp_path)
    ws = _WS(root)
    base = ws.git("rev-parse", "HEAD").strip()
    (root / "solver.py").write_text("x = 1\n")
    legacy = snapshot_tree(ws, base)  # type: ignore[arg-type]
    candidate = snapshot_tree(ws, base, run_id="run-123")  # type: ignore[arg-type]
    assert (
        ws.git("log", "-1", "--format=%s", candidate.commit).strip()
        == "candidate snapshot: run-123"
    )
    assert candidate.tree == legacy.tree
    assert ws.git("rev-parse", f"{candidate.commit}^").strip() == base
    assert candidate.ref.startswith("refs/dispatch/")
    assert ws.git("rev-parse", candidate.ref).strip() == candidate.commit


def test_a_pinned_image_that_changed_in_the_queue_fails_the_job(tmp_path):
    """The job re-hashes a pinned target image before the jail starts: a file
    replaced while the job waited records a setup failure and never runs."""
    from outerloop.container import ApptainerRuntime

    repo = _repo(tmp_path)
    sha = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "HEAD"], check=True, capture_output=True, text=True
    ).stdout.strip()
    image = tmp_path / "target.sif"
    image.write_text("replaced")
    script = write_eval_job(
        tmp_path / "run",
        "candidate",
        repo_root=repo,
        snapshot_sha=sha,
        command="true",
        image=str(image),
        image_sha256="0" * 64,
        container_runtime=ApptainerRuntime(str(tmp_path / "no-apptainer")),
    )
    scratch = tmp_path / "tmp"
    scratch.mkdir()
    env = {"PATH": os.environ["PATH"], "HOME": str(tmp_path), "TMPDIR": str(scratch)}
    subprocess.run(["sh", str(script)], env=env, check=True)
    ev = tmp_path / "run" / "eval-candidate"
    assert (ev / "exit-code").read_text().strip() == "97"
    assert "does not match its sha256 pin" in (ev / "setup.log").read_text()
