"""The seed cache: warmed by the kernel, wheels only, once per lockfile."""

from __future__ import annotations

import subprocess
from pathlib import Path
from types import SimpleNamespace

from outerloop.evalcache import (
    FAILED_LOCK_HASH,
    LOCK_HASH,
    conflicting_extras,
    lockfile_hash,
    seed_dir,
    warm,
)


class _GitHub:
    def __init__(self, files: dict[str, str | None]) -> None:
        self.files = files
        self.asked: list[tuple[str, str, str]] = []

    def get_file_content(self, repo: str, path: str, ref: str) -> str | None:
        self.asked.append((repo, path, ref))
        return self.files.get(path)


class _Runner:
    def __init__(self, returncode: int = 0) -> None:
        self.calls: list[dict] = []
        self.returncode = returncode

    def __call__(self, argv, **kw):
        self.calls.append({"argv": argv, **kw})
        return SimpleNamespace(
            returncode=self.returncode, stdout="", stderr="boom\nresolution failed"
        )


FILES = {"pyproject.toml": "[project]\nname='t'\n", "uv.lock": "version = 1\n"}


def test_warm_runs_uv_with_the_seed_as_cache_and_no_build(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_secret")
    monkeypatch.setenv("OUTERLOOP_PAT_FILE", "/keys/pat")
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy:3128")
    gh, run = _GitHub(dict(FILES)), _Runner()
    assert warm(tmp_path, "o/r", gh, "main", runner=run, uv="/bin/uv") == "warmed"
    assert gh.asked == [("o/r", "pyproject.toml", "main"), ("o/r", "uv.lock", "main")]
    (call,) = run.calls
    argv = call["argv"]
    assert argv[:3] == ["/bin/uv", "sync", "--frozen"]
    for flag in ("--no-install-project", "--no-build", "--all-extras"):
        assert flag in argv  # wheels only: nothing of the target's ever runs on the tick host
    assert argv[argv.index("--python") + 1] == "3.12"
    seed = seed_dir(tmp_path, "o/r")
    assert seed == tmp_path / "eval-cache" / "o__r"
    # warmed into a fresh directory beside the seed, then swapped in whole
    assert call["env"]["UV_CACHE_DIR"] != str(seed)
    assert call["env"]["UV_CACHE_DIR"].startswith(str(seed.parent / ".o__r.warm-"))
    assert call["env"]["UV_PROJECT_ENVIRONMENT"].startswith(call["cwd"])  # a throwaway env
    assert not Path(call["cwd"]).exists()  # the temp dir is gone
    assert (seed / LOCK_HASH).read_text() == lockfile_hash(FILES)
    assert [p.name for p in seed.parent.iterdir()] == ["o__r"]  # no leftovers beside it
    # the download process sees what it needs and no tick credential
    env = call["env"]
    assert env["HTTPS_PROXY"] == "http://proxy:3128" and "PATH" in env
    assert "GITHUB_TOKEN" not in env and "OUTERLOOP_PAT_FILE" not in env


def test_warm_is_a_no_op_until_the_lockfile_changes(tmp_path: Path) -> None:
    gh, run = _GitHub(dict(FILES)), _Runner()
    assert warm(tmp_path, "o/r", gh, "main", runner=run, uv="/bin/uv") == "warmed"
    assert warm(tmp_path, "o/r", gh, "main", runner=run, uv="/bin/uv") == "unchanged"
    assert len(run.calls) == 1
    stale = seed_dir(tmp_path, "o/r") / "wheels-v1" / "old.whl"
    stale.parent.mkdir()
    stale.write_text("x")
    gh.files["uv.lock"] = "version = 2\n"
    assert warm(tmp_path, "o/r", gh, "main", runner=run, uv="/bin/uv") == "warmed"
    assert len(run.calls) == 2
    # the seed is exactly the new lockfile's cache: nothing from before survives
    assert not stale.exists()
    changed = {**FILES, "uv.lock": "version = 2\n"}
    assert (seed_dir(tmp_path, "o/r") / LOCK_HASH).read_text() == lockfile_hash(changed)


def test_warm_skips_or_fails_loudly_and_records_failure(tmp_path: Path, monkeypatch) -> None:
    run = _Runner()
    status = warm(tmp_path, "o/r", _GitHub({"pyproject.toml": "x"}), "main", runner=run)
    assert status.startswith("skipped: no uv.lock") and run.calls == []
    monkeypatch.setattr("outerloop.evalcache.shutil.which", lambda name: None)
    status = warm(tmp_path, "o/r", _GitHub(dict(FILES)), "main", runner=run)
    assert status.startswith("skipped: uv is not") and run.calls == []
    assert not (tmp_path / "eval-cache").exists()
    failing = _Runner(returncode=2)
    status = warm(tmp_path, "o/r", _GitHub(dict(FILES)), "main", runner=failing, uv="/bin/uv")
    assert status.startswith("failed: uv sync exited 2") and "resolution failed" in status
    marker = tmp_path / "eval-cache" / f".o__r.{FAILED_LOCK_HASH}"
    assert f"not retried until the lockfile changes (remove {marker} to retry)" in status
    assert not (seed_dir(tmp_path, "o/r") / LOCK_HASH).exists()
    assert (tmp_path / "eval-cache" / f".o__r.{FAILED_LOCK_HASH}").read_text() == lockfile_hash(
        FILES
    )
    assert not any(p.name.startswith(".o__r.warm-") for p in (tmp_path / "eval-cache").iterdir())


def test_failed_warm_runs_once_per_hash_and_retries_on_change(tmp_path: Path) -> None:
    gh, run = _GitHub(dict(FILES)), _Runner(returncode=2)
    assert warm(tmp_path, "o/r", gh, "main", runner=run, uv="uv").startswith("failed:")
    assert warm(tmp_path, "o/r", gh, "main", runner=run, uv="uv") == "unchanged"
    assert len(run.calls) == 1
    gh.files["uv.lock"] = "version = 2\n"
    assert warm(tmp_path, "o/r", gh, "main", runner=run, uv="uv").startswith("failed:")
    assert len(run.calls) == 2
    gh.files["uv.lock"] = "version = 3\n"
    run.returncode = 0
    assert warm(tmp_path, "o/r", gh, "main", runner=run, uv="uv") == "warmed"
    assert [p.name for p in seed_dir(tmp_path, "o/r").parent.iterdir()] == ["o__r"]


def test_timeout_runs_once_per_hash(tmp_path: Path) -> None:
    calls = []

    def timeout(argv, **kw):
        calls.append(argv)
        raise subprocess.TimeoutExpired(argv, kw["timeout"])

    gh = _GitHub(dict(FILES))
    assert warm(tmp_path, "o/r", gh, "main", runner=timeout, uv="uv").startswith("failed:")
    assert warm(tmp_path, "o/r", gh, "main", runner=timeout, uv="uv") == "unchanged"
    assert len(calls) == 1


def test_oserror_runs_once_per_hash(tmp_path: Path) -> None:
    calls = []

    def fail(argv, **kwargs):
        calls.append(argv)
        raise OSError("cannot run")

    gh = _GitHub(dict(FILES))
    assert warm(tmp_path, "o/r", gh, "main", runner=fail, uv="uv").startswith("failed:")
    assert warm(tmp_path, "o/r", gh, "main", runner=fail, uv="uv") == "unchanged"
    assert len(calls) == 1


def test_removing_failed_marker_retries(tmp_path: Path) -> None:
    gh, run = _GitHub(dict(FILES)), _Runner(2)
    assert warm(tmp_path, "o/r", gh, "main", runner=run, uv="uv").startswith("failed:")
    seed = seed_dir(tmp_path, "o/r")
    (seed.parent / f".{seed.name}.{FAILED_LOCK_HASH}").unlink()
    assert warm(tmp_path, "o/r", gh, "main", runner=run, uv="uv").startswith("failed:")
    assert len(run.calls) == 2


def test_matching_seed_takes_precedence_over_failed_marker(tmp_path: Path) -> None:
    seed = seed_dir(tmp_path, "o/r")
    seed.mkdir(parents=True)
    (seed / LOCK_HASH).write_text(lockfile_hash(FILES))
    (seed.parent / f".{seed.name}.{FAILED_LOCK_HASH}").write_text(lockfile_hash(FILES))
    run = _Runner()
    assert warm(tmp_path, "o/r", _GitHub(dict(FILES)), "main", runner=run, uv="uv") == "unchanged"
    assert run.calls == []


def test_invalid_marker_encodings_allow_warm(tmp_path: Path) -> None:
    seed = seed_dir(tmp_path, "o/r")
    seed.mkdir(parents=True)
    (seed / LOCK_HASH).write_bytes(b"\xff")
    (seed.parent / f".{seed.name}.{FAILED_LOCK_HASH}").write_bytes(b"\xff")
    run = _Runner()
    assert warm(tmp_path, "o/r", _GitHub(dict(FILES)), "main", runner=run, uv="uv") == "warmed"
    assert len(run.calls) == 1


def test_failure_preserves_existing_seed(tmp_path: Path) -> None:
    gh, run = _GitHub(dict(FILES)), _Runner()
    assert warm(tmp_path, "o/r", gh, "main", runner=run, uv="uv") == "warmed"
    seed = seed_dir(tmp_path, "o/r")
    (seed / "wheel").write_bytes(b"wheel data\x00")
    before = {p.name: p.read_bytes() for p in seed.iterdir()}
    gh.files["uv.lock"] = "version = 2\n"
    run.returncode = 2
    assert warm(tmp_path, "o/r", gh, "main", runner=run, uv="uv").startswith("failed:")
    assert {p.name: p.read_bytes() for p in seed.iterdir()} == before
    assert (seed.parent / f".{seed.name}.{FAILED_LOCK_HASH}").exists()


def test_unwritable_failure_marker_does_not_raise(tmp_path: Path, monkeypatch) -> None:
    original = Path.write_text

    def write(path, *args, **kwargs):
        if path.name.endswith(FAILED_LOCK_HASH):
            raise OSError("unwritable")
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "write_text", write)
    run, gh = _Runner(2), _GitHub(dict(FILES))
    status = warm(tmp_path, "o/r", gh, "main", runner=run, uv="uv")
    assert status.startswith("failed: uv sync exited 2")
    assert "not retried" not in status
    assert warm(tmp_path, "o/r", gh, "main", runner=run, uv="uv").startswith("failed:")
    assert len(run.calls) == 2


def test_warm_leaves_out_extras_declared_to_conflict(tmp_path: Path) -> None:
    """`uv sync --all-extras` refuses a project whose `[tool.uv] conflicts`
    names two extras, so the warm failed every tick for such a target. The
    conflicting extras are left out; the rest still warms."""
    pyproject = (
        "[project]\nname='t'\n"
        "[project.optional-dependencies]\na=['x']\nb=['y']\nc=['z']\n"
        "[tool.uv]\nconflicts=[[{extra='b'},{extra='a'}],[{group='g1'},{group='g2'}]]\n"
    )
    gh, run = _GitHub({**FILES, "pyproject.toml": pyproject}), _Runner()
    assert warm(tmp_path, "o/r", gh, "main", runner=run, uv="/bin/uv") == "warmed"
    argv = run.calls[0]["argv"]
    assert "--all-extras" in argv
    assert [a for a in argv if a.startswith("--no-extra")] == ["--no-extra=a", "--no-extra=b"]
    # no conflicts (or an unreadable pyproject): the argv is as before
    for text in (FILES["pyproject.toml"], "not = [toml"):
        run = _Runner()
        warm(
            tmp_path / text[:3],
            "o/r",
            _GitHub({**FILES, "pyproject.toml": text}),
            "m",
            runner=run,
            uv="/bin/uv",
        )
        assert not [a for a in run.calls[0]["argv"] if a.startswith("--no-extra")]


def test_conflicting_extras_reads_only_the_projects_own_extras() -> None:
    head = "[project]\nname='My_Proj'\n[tool.uv]\n"
    assert conflicting_extras(head + "conflicts=[[{extra='a'},{extra=''}]]") == ["a"]
    scoped = "conflicts=[[{package='other',extra='x'},{package='my-proj',extra='y'}]]"
    assert conflicting_extras(head + scoped) == ["y"]
    assert conflicting_extras(head + "conflicts='nope'") == []
    assert conflicting_extras(head + "conflicts=[['a', 3]]") == []
    assert conflicting_extras("project = 3\n[tool.uv]\nconflicts=[[{extra='a'}]]") == []


def test_a_pathologically_nested_pyproject_warms_without_exclusions(tmp_path: Path) -> None:
    """tomllib recurses on nesting; a deep pyproject raises RecursionError,
    which is treated as unreadable (no exclusions), never a crash that
    leaves a fresh warm directory behind."""
    deep = "x = " + "[" * 100_000 + "]" * 100_000 + "\n"
    assert conflicting_extras(deep) == []
    run = _Runner(returncode=1)
    status = warm(
        tmp_path, "o/r", _GitHub({**FILES, "pyproject.toml": deep}), "m", runner=run, uv="/bin/uv"
    )
    assert status.startswith("failed:")
    assert not [a for a in run.calls[0]["argv"] if a.startswith("--no-extra")]
    assert not list((tmp_path / "eval-cache").glob(".*warm-*"))


def test_an_overlong_integer_reads_as_an_unreadable_pyproject(tmp_path: Path) -> None:
    """tomllib raises ValueError (not TOMLDecodeError) for an integer past
    Python's int digit limit; the warm still returns a status."""
    huge = "x = " + "9" * 5000 + "\n[tool.uv]\nconflicts=[[{extra='a'},{extra='b'}]]\n"
    assert conflicting_extras(huge) == []
    run = _Runner()
    gh = _GitHub({**FILES, "pyproject.toml": huge})
    assert warm(tmp_path, "o/r", gh, "m", runner=run, uv="/bin/uv") == "warmed"
    assert not list((tmp_path / "eval-cache").glob(".*warm-*"))


def test_an_invalid_extra_name_never_reaches_uv(tmp_path: Path) -> None:
    """An extra with a NUL would make subprocess raise after the fresh warm
    directory exists; only valid extra names become --no-extra flags."""
    head = "[project]\nname='t'\n[tool.uv]\n"
    text = head + "conflicts=[[{extra='a\\u0000b'},{extra='-x'},{extra='ok'}]]\n"
    assert conflicting_extras(text) == ["ok"]

    def nul_refusing(argv, **kw):
        if any("\0" in a for a in argv):
            raise ValueError("embedded null byte")
        return _Runner()(argv, **kw)

    gh = _GitHub({**FILES, "pyproject.toml": text})
    assert warm(tmp_path, "o/r", gh, "m", runner=nul_refusing, uv="/bin/uv") == "warmed"
    assert not list((tmp_path / "eval-cache").glob(".*warm-*"))
