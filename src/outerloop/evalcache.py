"""The seed cache: one uv cache per target, warmed by the kernel on the tick
host and copied into each job's own scratch cache before `uv` runs there
(docs/design/eval-cache.md). Jobs never write shared state: the warmer
downloads and unpacks wheels only (`--no-build`, so no build backend of the
target's ever runs here), and a job's copy is its own from the first byte."""

from __future__ import annotations

import contextlib
import hashlib
import logging
import os
import re
import shutil
import subprocess
import tempfile
import time
import tomllib
from collections.abc import Callable
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

SEED_DIR = "eval-cache"
LOCK_HASH = ".lockfile-sha256"
FAILED_LOCK_HASH = "failed-lockfile-sha256"
# what uv sync needs to resolve a locked project without its sources
WARM_FILES = ("pyproject.toml", "uv.lock")
# the interpreter the eval jobs run under (the agent image's); wheels are
# picked for it, and the tick host's uv fetches it when it has none
EVAL_PYTHON = "3.12"
WARM_TIMEOUT_S = 30 * 60
# retry failed lockfiles after one day
FAILED_RETRY_S = 24 * 3600
# what uv needs to download wheels and nothing more: the tick host's
# environment holds credentials (token providers, key paths) that an
# uncontained download process has no business seeing
WARM_ENV_KEYS = (
    "PATH",
    "HOME",
    "LANG",
    "LC_ALL",
    "TMPDIR",
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "NO_PROXY",
    "http_proxy",
    "https_proxy",
    "no_proxy",
    "SSL_CERT_FILE",
    "SSL_CERT_DIR",
    "REQUESTS_CA_BUNDLE",
)

Runner = Callable[..., Any]


def seed_dir(root: Path, target: str) -> Path:
    """Where a target's seed lives under the state root."""
    return root / SEED_DIR / target.replace("/", "__")


def lockfile_hash(files: dict[str, str]) -> str:
    h = hashlib.sha256()
    for name in sorted(files):
        h.update(name.encode())
        h.update(b"\0")
        h.update(files[name].encode())
        h.update(b"\0")
    return h.hexdigest()


# a valid extra name (PEP 508/685); anything else never reaches uv's argv
EXTRA_NAME = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?")


def conflicting_extras(pyproject: str) -> list[str]:
    """The project's own extras named in its `[tool.uv] conflicts`.
    `--all-extras` cannot install two extras declared to conflict (uv refuses
    the whole sync), so the warm leaves every one of them out: the seed holds
    what all jobs share, and a job downloads the side of a conflict it chose.
    Entries scoped to another workspace package are not the project's extras
    and are skipped; group conflicts are not handled here."""
    try:
        data = tomllib.loads(pyproject)
        groups = data["tool"]["uv"]["conflicts"]
        project = str(data.get("project", {}).get("name", ""))
    # ValueError covers TOMLDecodeError and an integer past Python's digit limit
    except (ValueError, RecursionError, KeyError, TypeError, AttributeError):
        return []
    if not isinstance(groups, list):
        return []

    def normal(name: str) -> str:
        return re.sub(r"[-_.]+", "-", name).lower()

    names = {
        item["extra"]
        for group in groups
        if isinstance(group, list)
        for item in group
        if isinstance(item, dict)
        and isinstance(item.get("extra"), str)
        and EXTRA_NAME.fullmatch(item["extra"])
        and normal(str(item.get("package", project))) == normal(project)
    }
    return sorted(names)


def warm(
    root: Path,
    target: str,
    github: Any,
    ref: str,
    *,
    runner: Runner = subprocess.run,
    uv: str | None = None,
    python: str = EVAL_PYTHON,
) -> str:
    """Warm the target's seed from its lockfile at `ref`, when the lockfile
    changed since the last warm. Fetches `pyproject.toml` and `uv.lock` only
    (never the sources), and runs `uv sync --frozen --no-install-project
    --no-build --all-extras` (less any extras declared to conflict) into a
    throwaway environment with the seed as
    uv's cache. Returns one word on what happened, for the tick's report:
    "warmed", "unchanged", or "skipped: ..." / "failed: ..." with the reason.
    A failure leaves the seed as it was and is retried when the hash changes
    or after a day."""
    files: dict[str, str] = {}
    for name in WARM_FILES:
        text = github.get_file_content(target, name, ref)
        if text is None:
            return f"skipped: no {name} at {ref}"
        files[name] = text
    digest = lockfile_hash(files)
    seed = seed_dir(root, target)
    marker = seed / LOCK_HASH
    try:
        if marker.read_text().strip() == digest:
            return "unchanged"
    except (OSError, ValueError):
        pass
    failed_marker = seed.parent / f".{seed.name}.{FAILED_LOCK_HASH}"
    try:
        if (
            failed_marker.read_text().strip() == digest
            and failed_marker.stat().st_mtime > time.time() - FAILED_RETRY_S
        ):
            return "unchanged"
    except (OSError, ValueError):
        pass

    def failed(reason: str) -> str:
        shutil.rmtree(fresh, ignore_errors=True)
        try:
            failed_marker.write_text(digest)
        except OSError:
            return f"failed: {reason}"
        return (
            f"failed: {reason}; retried in {FAILED_RETRY_S // 3600} h or when the lockfile changes "
            f"(remove {failed_marker} to retry now)"
        )

    uv = uv or shutil.which("uv")
    if not uv:
        return "skipped: uv is not on the tick host's PATH"
    # parsed before the fresh directory exists, so nothing is left behind
    excluded = conflicting_extras(files["pyproject.toml"])
    # warm into a fresh directory beside the seed and swap it in whole: the
    # seed then holds exactly this lockfile's wheels (nothing accumulates
    # across lockfile changes), and a job copying mid-swap fails its
    # best-effort copy rather than seeing a half-written cache
    seed.parent.mkdir(parents=True, exist_ok=True)
    fresh = seed.parent / f".{seed.name}.warm-{digest[:12]}"
    shutil.rmtree(fresh, ignore_errors=True)
    fresh.mkdir()
    with tempfile.TemporaryDirectory(prefix="outerloop-warm-") as tmp:
        for name, text in files.items():
            (Path(tmp) / name).write_text(text)
        env = {k: os.environ[k] for k in WARM_ENV_KEYS if k in os.environ}
        env.update(
            UV_CACHE_DIR=str(fresh),
            UV_PROJECT_ENVIRONMENT=str(Path(tmp) / ".venv"),
            UV_LINK_MODE="copy",
        )
        argv = [
            uv,
            "sync",
            "--frozen",
            "--no-install-project",
            "--no-build",
            "--all-extras",
            *(f"--no-extra={name}" for name in excluded),
            "--python",
            python,
        ]
        try:
            proc = runner(
                argv, cwd=tmp, env=env, capture_output=True, text=True, timeout=WARM_TIMEOUT_S
            )
        except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
            return failed(f"{type(exc).__name__}: {exc}")
    if proc.returncode != 0:
        tail = (proc.stderr or "").strip().splitlines()[-3:]
        return failed(f"uv sync exited {proc.returncode}: {' | '.join(tail)}")
    (fresh / LOCK_HASH).write_text(digest)
    old = seed.parent / f".{seed.name}.old"
    shutil.rmtree(old, ignore_errors=True)
    if seed.exists():
        os.replace(seed, old)
    os.replace(fresh, seed)
    shutil.rmtree(old, ignore_errors=True)
    with contextlib.suppress(OSError):
        failed_marker.unlink(missing_ok=True)
    return "warmed"
