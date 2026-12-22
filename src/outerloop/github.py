"""GitHub operations for the orchestrator: REST and git, behind a token provider.

Auth flows through :class:`TokenProvider` so a GitHub App installation-token
provider can replace the PAT file without touching callers
(docs/design/external.md). Every mutating operation respects ``dry_run``: log
the intent, touch nothing.

Credential rules enforced here:
- Tokens never appear in process arguments or in ``.git/config``; git auth is
  injected per-invocation via ``GIT_CONFIG_*`` environment variables.
- Only network git subcommands get that environment. Local subcommands run
  token-free with hooks disabled, so repo content written by an agent session
  (hooks, filters) can never read the credential.
- Credentialed invocations additionally neutralize every git setting that can
  spawn a child process (ssh command, credential helpers, alternate
  protocols), because the session owns the clone's ``.git/config``.
"""

from __future__ import annotations

import base64
import contextlib
import json
import logging
import os
import re
import stat
import subprocess
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

from outerloop.contract import CONTRACT_NAME, find_contract, read_context_feeds, read_guidance
from outerloop.forge import BODY_EDIT_MARKER as _BODY_EDIT_MARKER
from outerloop.forge import body_with_addendum, candidate_row_body
from outerloop.markers import with_kernel_marker


def bot_login_from_env(default: str = "") -> str:
    """The login the kernel posts and pushes as — the bot ACCOUNT under a PAT,
    the App's `<slug>[bot]` under App auth (docs/design/github-app-auth.md).
    `OUTERLOOP_BOT_LOGIN` sets it for every role at once (the tick exports
    it, jobs inherit it); every own-comment filter, alarm-issue lookup and
    intake-claim scan keys on this string, so it must follow the credential.
    There is no built-in default (#298): a wrong identity hides the kernel's
    own PRs from it, so an unset login fails closed — the tick refuses to
    service a target without one, and `init` records it on both auth paths."""
    return os.environ.get("OUTERLOOP_BOT_LOGIN", "").strip() or default


def git_identity(login: str = "") -> tuple[str, ...]:
    """`git -c` arguments that make a commit the kernel's: the bot login and
    its GitHub noreply address, so GitHub attributes the commit to the App or
    bot account like every other kernel write. One identity for every kernel
    commit — seals, line merges, ledger commits alike. An empty login takes
    OUTERLOOP_BOT_LOGIN."""
    login = login or bot_login_from_env()
    return ("-c", f"user.name={login}", "-c", f"user.email={login}@users.noreply.github.com")


def bot_aliases_from_env() -> tuple[str, ...]:
    """Former logins the kernel posted as (comma-separated
    `OUTERLOOP_BOT_ALIASES`). Every issue, claim, alarm and PR created
    before an identity flip carries the OLD login; recognition stays keyed on
    login — never on the public markers, which anyone can paste — so the set
    of our logins is what a flip must widen (live: after the App flip the
    intake lane claimed the kernel's own research-log issue, authored by the
    PAT account)."""
    raw = os.environ.get("OUTERLOOP_BOT_ALIASES", "")
    return tuple(dict.fromkeys(a.strip() for a in raw.split(",") if a.strip()))


IDENTITY_ENV = "OUTERLOOP_IDENTITY"
PERSONAL_IDENTITY = "personal"


def personal_identity() -> bool:
    """Whether the kernel posts as a person (`OUTERLOOP_IDENTITY=personal`).

    Read here, once, next to the alias list: personal mode shares the person's
    login, so `is_kernel_post` additionally requires a body marker. `init`
    writes the setting (step 2); blank means a dedicated identity, as before."""
    return os.environ.get(IDENTITY_ENV, "").strip().casefold() == PERSONAL_IDENTITY


def is_own_login(login: str, bot_login: str) -> bool:
    """Whether `login` is one of the kernel's identities: the login it posts
    as now, or a former one. Blank never matches (a blank identity must fail
    closed at every gate, as before)."""
    who = login.strip().casefold()
    if not who or not bot_login.strip():
        return False  # no identity of our own = no identity at all (aliases included)
    ours = {bot_login.strip().casefold()} | {a.casefold() for a in bot_aliases_from_env()}
    ours.discard("")
    return who in ours


log = logging.getLogger(__name__)

API = "https://api.github.com"
NETWORK_GIT_COMMANDS = frozenset({"clone", "fetch", "pull", "push", "ls-remote"})
# a remote that accepts the connection but never finishes must not hang the
# wake forever (the run would sit blocked until Slurm's walltime kill)
NETWORK_GIT_TIMEOUT_S = 900
# Settings a session could add to .git/config that make git spawn a child
# process; neutralized on every credentialed invocation.
SAFE_GIT_FLAGS = (
    "-c",
    "core.hooksPath=/dev/null",
    "-c",
    "core.sshCommand=false",
    "-c",
    "credential.helper=",
    "-c",
    "protocol.allow=never",
    "-c",
    "protocol.https.allow=always",
    "-c",
    "protocol.file.allow=always",
    "-c",
    "core.fsmonitor=",
    "-c",
    "core.quotePath=false",
)
Transport = Callable[[urllib.request.Request], Any]


class GitHubError(RuntimeError):
    """A GitHub API call failed."""

    def __init__(self, status: int, path: str, message: str) -> None:
        super().__init__(f"{status} on {path}: {message}")
        self.status = status
        self.path = path


class GitError(RuntimeError):
    """A git subcommand failed; carries git's own explanation."""

    def __init__(
        self,
        message: str,
        *,
        returncode: int | None = None,
        stderr: str = "",
        stdout: str = "",
    ) -> None:
        super().__init__(message)
        self.returncode = returncode
        self.stderr = stderr
        self.stdout = stdout


class NothingToCommit(GitError):
    """Nothing staged — an ordinary outcome, not a crash."""


class ForbiddenPathError(GitError):
    """A commit tried to stage a path the contract forbids."""


class TokenProvider(Protocol):
    def token(self) -> str: ...


@dataclass(frozen=True)
class EnvTokenProvider:
    """Reads a token from an environment variable (CI-supplied credentials)."""

    variable: str

    def token(self) -> str:
        token = os.environ.get(self.variable, "").strip()
        if not token:
            raise ValueError(f"{self.variable} is unset or empty")
        return token


@dataclass(frozen=True)
class FileTokenProvider:
    """Reads a credential file (the bot PAT on the orchestrator host)."""

    path: Path

    def token(self) -> str:
        if not self.path.is_file():
            raise ValueError(f"{self.path} is not a readable credential file")
        mode = self.path.stat().st_mode & 0o077
        if mode:
            raise PermissionError(f"{self.path} is group/world accessible; chmod 600 it")
        token = self.path.read_text().strip()
        if not token:
            raise ValueError(f"{self.path} is empty")
        return token


class _NoAuthRedirect(urllib.request.HTTPRedirectHandler):
    """Drop the Authorization header when a redirect changes host."""

    def redirect_request(
        self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str
    ) -> Any:
        if (
            urllib.parse.urlparse(req.full_url).scheme == "https"
            and urllib.parse.urlparse(newurl).scheme != "https"
        ):
            raise urllib.error.URLError("refusing HTTPS redirect downgrade")
        new = super().redirect_request(req, fp, code, msg, headers, newurl)
        old_parts = urllib.parse.urlparse(req.full_url)
        new_parts = urllib.parse.urlparse(newurl)
        if new is not None and (
            new_parts.netloc != old_parts.netloc or new_parts.scheme != old_parts.scheme
        ):
            for header in ("Authorization", "authorization"):
                new.headers.pop(header, None)
                new.unredirected_hdrs.pop(header, None)
        return new


# The one opener every API call shares — a redirect that changes host loses
# the Authorization header instead of forwarding the credential.
MAX_LOG_BYTES = 8_000_000

AUTH_SAFE_OPENER = urllib.request.build_opener(_NoAuthRedirect)


def _raw_transport(request: urllib.request.Request) -> str:
    """Fetch a non-JSON body (the diff media type returns text/plain)."""
    try:
        with AUTH_SAFE_OPENER.open(request, timeout=30) as response:
            return str(response.read().decode(errors="replace"))
    except urllib.error.HTTPError as exc:
        body = exc.read().decode(errors="replace")[:500]
        raise GitHubError(exc.code, urllib.parse.urlparse(request.full_url).path, body) from None
    except urllib.error.URLError as exc:
        raise GitHubError(
            0, urllib.parse.urlparse(request.full_url).path, str(exc.reason)
        ) from None


def _default_transport(request: urllib.request.Request) -> Any:
    try:
        with AUTH_SAFE_OPENER.open(request, timeout=30) as response:
            payload = response.read()
    except urllib.error.HTTPError as exc:
        body = exc.read().decode(errors="replace")[:500]
        raise GitHubError(exc.code, urllib.parse.urlparse(request.full_url).path, body) from None
    except urllib.error.URLError as exc:
        raise GitHubError(
            0, urllib.parse.urlparse(request.full_url).path, str(exc.reason)
        ) from None
    return json.loads(payload) if payload else None


@dataclass
class GitHubClient:
    """Minimal REST surface the orchestrator needs. Mutations honor dry_run."""

    auth: TokenProvider
    transport: Transport = field(default=_default_transport)
    raw_transport: Callable[[urllib.request.Request], str] = field(default=_raw_transport)
    dry_run: bool = False
    # Default branches seen by this client; the tick builds one client per tick.
    _default_branches: dict[str, str] = field(default_factory=dict, repr=False)

    def _request(self, method: str, path: str, body: dict[str, Any] | None = None) -> Any:
        request = urllib.request.Request(
            f"{API}{path}",
            method=method,
            data=json.dumps(body).encode() if body is not None else None,
            headers={
                "Authorization": f"Bearer {self.auth.token()}",
                "Accept": "application/vnd.github+json",
                "Content-Type": "application/json",
            },
        )
        return self.transport(request)

    def clone_url(self, target: str) -> str:
        """The canonical HTTPS clone URL for `owner/repo` — the one source of
        truth for where a run's git pushes go, never the session-writable
        `remote.origin.url`."""
        return f"https://github.com/{target}.git"

    @property
    def name(self) -> str:
        """The forge's name in user-visible text."""
        return "GitHub"

    def credential(self) -> TokenProvider:
        """The credential a `Workspace` uses for its network git calls."""
        return self.auth

    def secrets(self) -> tuple[str, ...]:
        """Values to redact from logs, records and public text."""
        token = self.auth.token()
        return (token,) if token else ()

    def ref_for(self, repo: str, kind: str, ident: int | str) -> tuple[str, str]:
        """A stable reference for a record and its link on this forge. `pull`
        and `issue` name records; `commit`, `blob` and `tree` let the ledger,
        the board and the research log link into the target's own repository."""
        segment = {
            "pull": "pull",
            "issue": "issues",
            "commit": "commit",
            "blob": "blob",
            "tree": "tree",
        }.get(kind, "issues")
        return f"{repo}#{ident}", f"https://github.com/{repo}/{segment}/{ident}"

    @staticmethod
    def _expect_dict(data: Any, path: str) -> dict[str, Any]:
        if not isinstance(data, dict):
            raise GitHubError(200, path, f"expected an object, got {type(data).__name__}")
        return data

    def default_branch(self, repo: str) -> str:
        if repo not in self._default_branches:
            path = f"/repos/{urllib.parse.quote(repo)}"
            data = self._expect_dict(self._request("GET", path), path)
            self._default_branches[repo] = str(data["default_branch"])
        return self._default_branches[repo]

    def branch_sha(self, repo: str, branch: str) -> str:
        """Read the current branch tip, independently of a PR's recorded base."""
        ref = urllib.parse.quote(branch, safe="")
        path = f"/repos/{urllib.parse.quote(repo)}/git/ref/heads/{ref}"
        data = self._expect_dict(self._request("GET", path), path)
        obj = self._expect_dict(data.get("object"), path)
        sha = obj.get("sha")
        if not isinstance(sha, str) or not sha:
            raise GitHubError(200, path, "missing branch SHA")
        return sha

    def commit_tree(self, repo: str, sha: str) -> str:
        """Read the root tree SHA from a commit."""
        ref = urllib.parse.quote(sha, safe="")
        path = f"/repos/{urllib.parse.quote(repo)}/git/commits/{ref}"
        data = self._expect_dict(self._request("GET", path), path)
        tree = self._expect_dict(data.get("tree"), path)
        tree_sha = tree.get("sha")
        if not isinstance(tree_sha, str) or not tree_sha:
            raise GitHubError(200, path, "missing commit tree SHA")
        return tree_sha

    def get_tree(self, repo: str, sha: str) -> dict:
        """Read a recursive Git tree; callers check truncation."""
        ref = urllib.parse.quote(sha, safe="")
        path = f"/repos/{urllib.parse.quote(repo)}/git/trees/{ref}?recursive=1"
        return self._expect_dict(self._request("GET", path), path)

    def create_ref(self, repo: str, ref: str, sha: str) -> None:
        """Create a ref without replacing an existing ref."""
        if self.dry_run:
            log.info("[dry-run] create Git ref")
            return
        self._request(
            "POST", f"/repos/{urllib.parse.quote(repo)}/git/refs", {"ref": ref, "sha": sha}
        )

    def compare(self, repo: str, base: str, head: str) -> dict:
        """Compare a head with a base using GitHub's commit ancestry."""
        base_ref = urllib.parse.quote(base, safe="")
        head_ref = urllib.parse.quote(head, safe="")
        path = f"/repos/{urllib.parse.quote(repo)}/compare/{base_ref}...{head_ref}"
        data = self._expect_dict(self._request("GET", path), path)
        status, ahead, behind = data.get("status"), data.get("ahead_by"), data.get("behind_by")
        if (
            not isinstance(status, str)
            or status not in ("ahead", "behind", "diverged", "identical")
            or type(ahead) is not int
            or type(behind) is not int
        ):
            raise GitHubError(200, path, "invalid comparison")
        return {"status": status, "ahead_by": ahead, "behind_by": behind}

    def head_contains(self, repo: str, base: str, head: str) -> bool:
        """Whether the head contains the base tip."""
        return self.compare(repo, base, head)["status"] in ("ahead", "identical")

    def get_file(self, repo: str, path: str, ref: str) -> str:
        """Fetch a file's text at a ref — used to read contracts from the
        default branch, never from PR branches."""
        query = urllib.parse.urlencode({"ref": ref})
        api_path = f"/repos/{urllib.parse.quote(repo)}/contents/{urllib.parse.quote(path)}?{query}"
        data = self._expect_dict(self._request("GET", api_path), api_path)
        if data.get("type") != "file":
            raise GitHubError(200, api_path, f"not a file (type={data.get('type')!r})")
        if data.get("encoding") != "base64":
            raise GitHubError(200, api_path, f"unreadable encoding {data.get('encoding')!r}")
        return base64.b64decode(data["content"]).decode()

    def list_open_issues(
        self, repo: str, max_pages: int = 3, creator: str = ""
    ) -> list[dict[str, Any]]:
        """Open issues (PRs excluded — the issues API mixes them in); `creator`
        narrows them to one author's, server-side."""
        query = urllib.parse.urlencode({"creator": creator}) if creator else ""
        items = self._paginate(f"/repos/{urllib.parse.quote(repo)}/issues", max_pages, query)
        return [i for i in items if "pull_request" not in i]

    def create_pull(
        self, repo: str, title: str, head: str, base: str, body: str, draft: bool = False
    ) -> str:
        """Open a pull request; returns its html url."""
        if self.dry_run:
            log.info("[dry-run] PR on %s: %s (%s -> %s)", repo, title, head, base)
            return f"https://github.com/{repo}/pull/dry-run"
        path = f"/repos/{urllib.parse.quote(repo)}/pulls"
        data = self._request(
            "POST",
            path,
            {
                "title": title,
                "head": head,
                "base": base,
                "body": with_kernel_marker(body),
                "draft": draft,
            },
        )
        if not isinstance(data, dict) or "html_url" not in data:
            raise GitHubError(0, path, f"unexpected create_pull response: {str(data)[:200]}")
        return str(data["html_url"])

    def get_pull_request(self, repo: str, number: int) -> dict[str, Any]:
        path = f"/repos/{urllib.parse.quote(repo)}/pulls/{number}"
        return self._expect_dict(self._request("GET", path), path)

    def list_check_runs(self, repo: str, ref: str) -> list[dict]:
        """Read all check runs for this commit, including reruns."""
        ref = urllib.parse.quote(ref, safe="")
        path = f"/repos/{urllib.parse.quote(repo)}/commits/{ref}/check-runs"
        runs: list[dict] = []
        page = 1
        while True:
            data = self._expect_dict(
                self._request("GET", f"{path}?per_page=100&page={page}&filter=all"), path
            )
            batch = data["check_runs"]
            runs.extend(batch)
            if len(batch) < 100:
                return runs
            page += 1

    def job_log_tail(self, repo: str, job_id: int, max_chars: int) -> str:
        """Best-effort last lines; storage redirects lose API credentials."""
        try:
            if max_chars <= 0:
                return ""
            path = f"/repos/{urllib.parse.quote(repo)}/actions/jobs/{job_id}/logs"
            request = urllib.request.Request(
                f"{API}{path}",
                headers={"Authorization": f"Bearer {self.auth.token()}"},
            )
            tail_bytes = bytearray()
            total = 0
            with AUTH_SAFE_OPENER.open(request, timeout=30) as response:
                while total < MAX_LOG_BYTES:
                    chunk = response.read(min(65536, MAX_LOG_BYTES - total))
                    if not chunk:
                        break
                    total += len(chunk)
                    tail_bytes.extend(chunk)
                    del tail_bytes[: max(0, len(tail_bytes) - 4 * max_chars)]
            text = tail_bytes.decode("utf-8", errors="replace")
            text = re.sub(
                r"\x1b(?:\][^\x07\x1b]*(?:\x07|\x1b\\)|\[[0-?]*[ -/]*[@-~]|[@-_])", "", text
            )
            if len(text) <= max_chars:
                return text
            tail = text[-max_chars:]
            return tail.split("\n", 1)[1] if "\n" in tail else ""
        except Exception as exc:
            log.info("job log for %s job %s unavailable: %s", repo, job_id, str(exc)[:200])
            return ""

    def find_open_pull_for_head(
        self, repo: str, head_branch: str, base: str
    ) -> dict[str, Any] | None:
        """The OPEN PR from `head_branch` INTO `base` (owner:branch, base-scoped
        so a same-branch PR to a different base is never matched), or None.
        Returns the raw PR dict (`html_url`, `number`, `draft`, …). Used for
        idempotency: a wake that died after opening the PR but before recording
        it reconciles to that PR instead of re-pushing (non-fast-forward) and
        opening a duplicate."""
        owner = repo.split("/")[0]
        query = urllib.parse.urlencode(
            {"head": f"{owner}:{head_branch}", "base": base, "state": "open"}
        )
        path = f"/repos/{urllib.parse.quote(repo)}/pulls?{query}"
        data = self._request("GET", path)
        if isinstance(data, list):
            for item in data:
                if isinstance(item, dict) and item.get("html_url"):
                    return item
        return None

    BODY_EDIT_MARKER = _BODY_EDIT_MARKER

    def update_candidate_row(
        self, repo: str, number: int, candidate: float, digits: int | None = None
    ) -> bool:
        """Rewrite the results table's candidate row in place (PATCH).

        The text transformation is shared with the local backend
        (`forge.candidate_row_body`); this method is only its GET and PATCH.
        Returns False when the row cannot be rewritten (older body formats),
        in which case the Edit addendum still carries the number.
        """
        if self.dry_run:
            log.info("[dry-run] update candidate row %s#%d -> %s", repo, number, candidate)
            return True
        path = f"/repos/{urllib.parse.quote(repo)}/pulls/{number}"
        current = str(self._expect_dict(self._request("GET", path), path).get("body") or "")
        updated = candidate_row_body(current, candidate, digits)
        if updated is None:
            return False
        self._request("PATCH", path, {"body": updated})
        return True

    def append_pull_body(self, repo: str, number: int, addendum: str) -> None:
        """Upsert an EDIT addendum onto a PR body (read-modify-write PATCH).

        The text transformation is shared with the local backend
        (`forge.body_with_addendum`); this method is only its GET and PATCH.
        """
        if self.dry_run:
            log.info("[dry-run] upsert PR body edit %s#%d (%d chars)", repo, number, len(addendum))
            return
        path = f"/repos/{urllib.parse.quote(repo)}/pulls/{number}"
        current = str(self._expect_dict(self._request("GET", path), path).get("body") or "")
        self._request("PATCH", path, {"body": body_with_addendum(current, addendum)})

    def _graphql(self, query: str, variables: dict[str, Any]) -> dict[str, Any]:
        data = self._request("POST", "/graphql", {"query": query, "variables": variables})
        if not isinstance(data, dict):
            raise GitHubError(0, "/graphql", f"expected an object, got {type(data).__name__}")
        # GraphQL reports failures inside a 200; status 0 keeps callers'
        # retry/permanence classification honest (this is not an HTTP 200
        # success and not an HTTP error either).
        if data.get("errors"):
            raise GitHubError(0, "/graphql", str(data["errors"])[:300])
        inner = data.get("data")
        return inner if isinstance(inner, dict) else {}

    def review_decision(self, repo: str, number: int) -> str:
        """The PR's reviewDecision ("REVIEW_REQUIRED", "APPROVED",
        "CHANGES_REQUESTED", or "" when the base branch requires no
        reviews). GraphQL-only; readable with normal read permissions."""
        owner, _, name = repo.partition("/")
        query = (
            "query($owner: String!, $name: String!, $number: Int!) {"
            " repository(owner: $owner, name: $name) {"
            " pullRequest(number: $number) { reviewDecision } } }"
        )
        data = self._graphql(query, {"owner": owner, "name": name, "number": number})
        pr = (data.get("repository") or {}).get("pullRequest") or {}
        return str(pr.get("reviewDecision") or "")

    def allowed_merge_methods(self, repo: str) -> list[str]:
        """Merge methods the repo permits, in our preference order (merge
        commits first — trailer/provenance-preserving)."""
        path = f"/repos/{urllib.parse.quote(repo)}"
        settings = self._expect_dict(self._request("GET", path), path)
        order = [
            ("MERGE", "allow_merge_commit"),
            ("SQUASH", "allow_squash_merge"),
            ("REBASE", "allow_rebase_merge"),
        ]
        return [m for m, key in order if settings.get(key)]

    def mark_ready_for_review(self, repo: str, number: int, expected_head: str = "") -> None:
        """Mark a draft PR ready after a clean panel read of `expected_head`."""
        if self.dry_run:
            log.info("[dry-run] mark PR ready for review %s#%d", repo, number)
            return
        pr = self.get_pull_request(repo, number)
        head = str((pr.get("head") or {}).get("sha") or "")
        if expected_head and head != expected_head:
            log.info("not marking %s#%d ready: head moved since the panel read", repo, number)
            return
        node_id = pr.get("node_id")
        if not node_id:
            raise GitHubError(0, f"/repos/{repo}/pulls/{number}", "no node_id in PR payload")
        mutation = (
            "mutation($pr: ID!) {"
            " markPullRequestReadyForReview(input: {pullRequestId: $pr})"
            " { pullRequest { number } } }"
        )
        self._graphql(mutation, {"pr": str(node_id)})

    def enable_auto_merge(
        self, repo: str, number: int, method: str = "MERGE", expected_head: str = ""
    ) -> None:
        """Arm GitHub's auto-merge on a PR (a GraphQL-only capability).
        `expected_head` checks the head when arming. It does not prevent a
        later push from merging under that arm. Auto mode uses merge_pull
        with an expected head instead.

        Arming does not merge anything: it hands the merge to whatever
        branch protection still requires. Callers that must preserve the
        bot-never-merges rule should use arm_auto_merge_when_review_required
        instead of calling this directly. Repos that also run the follow-up
        lane should have dismiss-stale-reviews enabled, so a bot push after
        arming re-requires a human look instead of merging unseen code.
        """
        if self.dry_run:
            log.info("[dry-run] arm auto-merge on %s#%d", repo, number)
            return
        pr_path = f"/repos/{urllib.parse.quote(repo)}/pulls/{number}"
        node_id = self.get_pull_request(repo, number).get("node_id")
        if not node_id:
            raise GitHubError(0, pr_path, "no node_id in PR payload")
        variables: dict[str, Any] = {"pr": str(node_id), "method": method}
        if expected_head:
            mutation = (
                "mutation($pr: ID!, $method: PullRequestMergeMethod!, $head: GitObjectID!) {"
                " enablePullRequestAutoMerge(input: {pullRequestId: $pr, mergeMethod: $method,"
                " expectedHeadOid: $head}) { pullRequest { number } } }"
            )
            variables["head"] = expected_head
        else:
            mutation = (
                "mutation($pr: ID!, $method: PullRequestMergeMethod!) {"
                " enablePullRequestAutoMerge(input: {pullRequestId: $pr, mergeMethod: $method})"
                " { pullRequest { number } } }"
            )
        self._graphql(mutation, variables)

    def arm_auto_merge_when_review_required(self, repo: str, number: int) -> bool:
        """Arm auto-merge ONLY when branch protection makes a human review
        the missing condition (reviewDecision == REVIEW_REQUIRED).

        On a repo without required reviews, arming would merge the bot's own
        PR the moment CI is green — no human ever acts. That would break the
        bot-never-merges rule via nothing but per-repo config drift, so the
        guard lives here, in code. The merge method falls back through what
        the repo allows (merge-commit preferred: it preserves the Agent
        trailers and commit sequence as provenance)."""
        decision = self.review_decision(repo, number)
        if decision != "REVIEW_REQUIRED":
            log.warning(
                "not arming auto-merge on %s#%d: reviewDecision=%r "
                "(no required human review would stand between arming and merging)",
                repo,
                number,
                decision,
            )
            return False
        methods = self.allowed_merge_methods(repo) or ["MERGE"]
        self.enable_auto_merge(repo, number, method=methods[0])
        return True

    def disable_auto_merge(self, repo: str, number: int) -> bool:
        """Ensure GitHub auto-merge will not fire on this PR, and report whether
        that is confirmed. The follow-up lane calls this before pushing new
        commits to an auto-mode PR: an armed PR would merge the NEW head on green
        CI without a fresh gate/suite/panel (terra #171).

        The property to confirm is "auto-merge is not armed". We always run the
        disarm mutation — never skipping it on a prior read, which would let
        another actor arm auto-merge between the read and the push. When nothing
        is armed the mutation errors, and its text varies by the repo's "Allow
        auto-merge" setting and the token type (App vs PAT), so we confirm by
        RE-READING the PR's `auto_merge` state rather than matching a string: if
        auto-merge is off afterward, the safety property holds and pushing is
        safe. Returns False only when auto-merge is still armed and could not be
        disarmed."""
        if self.dry_run:
            log.info("[dry-run] disarm auto-merge on %s#%d", repo, number)
            return True
        try:
            node_id = self.get_pull_request(repo, number).get("node_id")
            if not node_id:
                return False
            mutation = (
                "mutation($pr: ID!) {"
                " disablePullRequestAutoMerge(input: {pullRequestId: $pr})"
                " { pullRequest { number } } }"
            )
            try:
                self._graphql(mutation, {"pr": str(node_id)})
                return True
            except GitHubError as exc:
                # Disarming a PR with nothing armed errors; the message is not a
                # reliable signal (merge:manual repo, "Allow auto-merge" off, or
                # App-token phrasing), so confirm by state: off now = safe.
                if not self.get_pull_request(repo, number).get("auto_merge"):
                    return True
                log.warning("auto-merge disarm on %s#%s failed: %s", repo, number, exc)
                return False
        except GitHubError as exc:
            log.warning("auto-merge disarm on %s#%s failed: %s", repo, number, exc)
            return False

    def merge_pull(
        self,
        repo: str,
        number: int,
        method: str = "merge",
        expected_head: str = "",
        *,
        author: tuple[str, str] | None = None,
    ) -> bool:
        """Directly merge a clean pull request in auto mode (REST). `expected_head`
        rides the API's `sha` guard: GitHub refuses (409) when the head moved
        since the caller checked it."""
        if self.dry_run:
            log.info("[dry-run] merge %s#%s", repo, number)
            return True
        body: dict[str, Any] = {"merge_method": method}
        if expected_head:
            body["sha"] = expected_head
        try:
            self._request(
                "PUT",
                f"/repos/{urllib.parse.quote(repo)}/pulls/{number}/merge",
                body,
            )
            return True
        except GitHubError as exc:
            log.warning("direct merge of %s#%s failed: %s", repo, number, exc)
            return False

    def get_pull_request_diff(self, repo: str, number: int) -> str:
        """Fetch a PR's unified diff (uses the diff media type)."""
        path = f"/repos/{urllib.parse.quote(repo)}/pulls/{number}"
        request = urllib.request.Request(
            f"{API}{path}",
            method="GET",
            headers={
                "Authorization": f"Bearer {self.auth.token()}",
                "Accept": "application/vnd.github.v3.diff",
            },
        )
        return self.raw_transport(request)

    def get_compare_diff(self, repo: str, base: str, head: str) -> str:
        """The unified diff `base...head` (from their merge base, as a PR diff
        is) between two fixed commits, so a later push cannot change it."""
        path = (
            f"/repos/{urllib.parse.quote(repo)}/compare/"
            f"{urllib.parse.quote(base, safe='')}...{urllib.parse.quote(head, safe='')}"
        )
        request = urllib.request.Request(
            f"{API}{path}",
            method="GET",
            headers={
                "Authorization": f"Bearer {self.auth.token()}",
                "Accept": "application/vnd.github.v3.diff",
            },
        )
        return self.raw_transport(request)

    def list_directory(self, repo: str, path: str, ref: str) -> list[dict[str, Any]]:
        """Entries of a directory at a ref ([] when absent or not a dir).

        ONE request, deliberately: the contents API returns the whole
        listing for a directory (capped ~1,000 entries) and IGNORES
        page/per_page — a pagination loop would re-fetch the same list and
        accumulate duplicates. Trees larger than the cap need the git
        trees API; callers here read a handful of entries.
        """
        query = urllib.parse.urlencode({"ref": ref})
        api_path = f"/repos/{urllib.parse.quote(repo)}/contents/{urllib.parse.quote(path)}?{query}"
        try:
            data = self._request("GET", api_path)
        except GitHubError as exc:
            if exc.status == 404:
                return []
            raise
        return [item for item in data if isinstance(item, dict)] if isinstance(data, list) else []

    def get_file_content(self, repo: str, path: str, ref: str) -> str | None:
        """A file's text at `ref`, or None when it can't be provided.

        Best-effort by design (reviewer context): directories, submodules,
        files over the API's inline limit, and missing paths all return None
        rather than raising. A symlink returns None too — its blob text is
        the link target, not file content (the same refusal the git-object
        reader applies).
        """
        api_path = (
            f"/repos/{urllib.parse.quote(repo)}/contents/"
            f"{urllib.parse.quote(path)}?ref={urllib.parse.quote(ref)}"
        )
        try:
            data = self._request("GET", api_path)
        except GitHubError as exc:
            if exc.status != 404:  # 404 = expected (path gone); the rest deserve a trace
                log.warning("context fetch failed for %s@%s: %s", path, ref, exc)
            return None
        if not isinstance(data, dict) or data.get("encoding") != "base64":
            return None
        if data.get("type") != "file":
            return None
        try:
            raw = base64.b64decode(data.get("content", ""))
            if b"\x00" in raw:
                return None  # binary
            return raw.decode("utf-8")
        except (ValueError, TypeError, UnicodeDecodeError):
            return None

    def list_comments(
        self, repo: str, issue_number: int, max_pages: int = 20
    ) -> list[dict[str, Any]]:
        """All comments on an issue/PR, following pagination."""
        comments: list[dict[str, Any]] = []
        for page in range(1, max_pages + 1):
            path = (
                f"/repos/{urllib.parse.quote(repo)}/issues/{issue_number}"
                f"/comments?per_page=100&page={page}"
            )
            data = self._request("GET", path)
            if not isinstance(data, list) or not data:
                break
            comments.extend(item for item in data if isinstance(item, dict))
            if len(data) < 100:
                break
        return comments

    def list_pr_reviews(self, repo: str, number: int, max_pages: int = 10) -> list[dict[str, Any]]:
        """Top-level PR reviews (the 'Review changes' submissions)."""
        return self._paginate(
            f"/repos/{urllib.parse.quote(repo)}/pulls/{number}/reviews", max_pages
        )

    def list_pr_review_comments(
        self, repo: str, number: int, max_pages: int = 10
    ) -> list[dict[str, Any]]:
        """Inline (Files changed) review comments."""
        return self._paginate(
            f"/repos/{urllib.parse.quote(repo)}/pulls/{number}/comments", max_pages
        )

    def _paginate(self, base_path: str, max_pages: int, query: str = "") -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        extra = f"&{query}" if query else ""
        for page in range(1, max_pages + 1):
            data = self._request("GET", f"{base_path}?per_page=100&page={page}{extra}")
            if not isinstance(data, list) or not data:
                break
            items.extend(item for item in data if isinstance(item, dict))
            if len(data) < 100:
                break
        return items

    def create_pr_review(
        self,
        repo: str,
        number: int,
        body: str,
        comments: list[dict[str, Any]] | None = None,
        commit_id: str = "",
    ) -> None:
        """Post a PR review with optional inline comments, attached to
        `commit_id` when given (else GitHub picks the PR's current head).

        The event is hard-coded to COMMENT: this client must never be able
        to approve or request changes — a Write-role bot review that blocks
        or endorses would hand a model role the exact powers the
        constitution denies it.
        """
        if self.dry_run:
            log.info(
                "[dry-run] review on %s#%s (%d chars, %d inline)",
                repo,
                number,
                len(body),
                len(comments or []),
            )
            return
        payload: dict[str, Any] = {"body": body, "event": "COMMENT"}
        if comments:
            payload["comments"] = comments
        if commit_id:
            payload["commit_id"] = commit_id
        self._request(
            "POST",
            f"/repos/{urllib.parse.quote(repo)}/pulls/{number}/reviews",
            payload,
        )

    def create_issue(self, repo: str, title: str, body: str, labels: Sequence[str] = ()) -> int:
        """Open an issue; returns its number (0 in dry-run). Labels are sent
        only when given, so the plain call is unchanged."""
        if self.dry_run:
            log.info("[dry-run] issue on %s: %s", repo, title)
            return 0
        payload: dict[str, Any] = {"title": title, "body": with_kernel_marker(body)}
        if labels:
            payload["labels"] = list(labels)
        data = self._request(
            "POST",
            f"/repos/{urllib.parse.quote(repo)}/issues",
            payload,
        )
        return int(data.get("number", 0)) if isinstance(data, dict) else 0

    def update_issue(self, repo: str, number: int, body: str, *, title: str | None = None) -> None:
        """Replace an issue's body (the rolling maintenance digest), and its
        title when one is given (the digest carries the scan date there)."""
        if self.dry_run:
            log.info("[dry-run] update issue %s#%s (%d chars)", repo, number, len(body))
            return
        payload: dict[str, str] = {"body": body}
        if title is not None:
            payload["title"] = title
        self._request(
            "PATCH",
            f"/repos/{urllib.parse.quote(repo)}/issues/{number}",
            payload,
        )

    def close_issue(self, repo: str, number: int) -> None:
        if self.dry_run:
            log.info("[dry-run] close issue %s#%s", repo, number)
            return
        self._request(
            "PATCH",
            f"/repos/{urllib.parse.quote(repo)}/issues/{number}",
            {"state": "closed"},
        )

    def ensure_branch(self, repo: str, branch: str) -> bool:
        """The branch exists (created from the default branch's head if not).
        Returns False only when creation failed."""
        quoted = urllib.parse.quote(repo)
        try:
            self._request("GET", f"/repos/{quoted}/git/ref/heads/{urllib.parse.quote(branch)}")
            return True
        except GitHubError:
            pass
        if self.dry_run:
            log.info("[dry-run] create branch %s on %s", branch, repo)
            return True
        try:
            default = self.default_branch(repo)
            ref = self._request(
                "GET", f"/repos/{quoted}/git/ref/heads/{urllib.parse.quote(default)}"
            )
            sha = ref["object"]["sha"] if isinstance(ref, dict) else ""
            self._request(
                "POST", f"/repos/{quoted}/git/refs", {"ref": f"refs/heads/{branch}", "sha": sha}
            )
            return True
        except (GitHubError, KeyError, TypeError) as exc:
            log.warning("could not create branch %s on %s: %s", branch, repo, exc)
            return False

    def put_file(self, repo: str, path: str, content: str, branch: str, message: str) -> str:
        """Create or update one file on `branch` via the contents API.
        Returns "created" | "updated" ("" on failure) — callers use the
        distinction for idempotency (an update means this artifact was
        already published once)."""
        if self.dry_run:
            log.info("[dry-run] put %s on %s@%s", path, repo, branch)
            return "created"
        quoted = urllib.parse.quote(repo)
        api = f"/repos/{quoted}/contents/{urllib.parse.quote(path)}"
        body: dict[str, Any] = {
            "message": message,
            "content": base64.b64encode(content.encode()).decode(),
            "branch": branch,
        }
        try:
            existing = self._request("GET", f"{api}?ref={urllib.parse.quote(branch)}")
            if isinstance(existing, dict) and existing.get("sha"):
                body["sha"] = existing["sha"]
        except GitHubError:
            pass  # new file
        try:
            self._request("PUT", api, body)
            return "updated" if "sha" in body else "created"
        except GitHubError as exc:
            log.warning("could not put %s on %s@%s: %s", path, repo, branch, exc)
            return ""

    def branch_head(self, repo: str, branch: str) -> str | None:
        """The branch's current commit sha; "" when the branch does not
        exist (nothing to protect), None on an outage or malformed reply
        (the caller must not write unguarded)."""
        quoted = urllib.parse.quote(repo)
        try:
            ref = self._request(
                "GET", f"/repos/{quoted}/git/ref/heads/{urllib.parse.quote(branch)}"
            )
            return str(ref["object"]["sha"])
        except GitHubError as exc:
            return "" if getattr(exc, "status", None) == 404 else None
        except (KeyError, TypeError):
            return None

    def put_files(
        self,
        repo: str,
        files: dict[str, str],
        branch: str,
        message: str,
        expected_head: str | None = None,
    ) -> bool:
        """Create or update SEVERAL files on `branch` as ONE commit (git data
        API: blobs -> tree -> commit -> ref). All-or-nothing: True only when
        the ref moved; on failure nothing changed and the caller retries the
        whole batch next pass.

        Concurrency: pass `expected_head` (the head the caller SNAPSHOTTED
        before reading the files it compared against) and the batch refuses
        when the branch has moved since — a write that landed mid-pass is
        never buried under stale content. A write landing after this check
        still cannot be clobbered: the unforced ref update rejects any
        non-fast-forward."""
        if not files:
            return True
        if self.dry_run:
            log.info("[dry-run] batch put %d file(s) on %s@%s", len(files), repo, branch)
            return True
        quoted = urllib.parse.quote(repo)
        ref_path = f"/repos/{quoted}/git/refs/heads/{urllib.parse.quote(branch)}"
        try:
            ref = self._request(
                "GET", f"/repos/{quoted}/git/ref/heads/{urllib.parse.quote(branch)}"
            )
            base_sha = ref["object"]["sha"]
            if expected_head and base_sha != expected_head:
                log.warning(
                    "batch on %s@%s refused: head moved %s -> %s (retry next pass)",
                    repo,
                    branch,
                    expected_head[:9],
                    str(base_sha)[:9],
                )
                return False
            base_tree = self._request("GET", f"/repos/{quoted}/git/commits/{base_sha}")["tree"][
                "sha"
            ]
            entries = []
            for path, content in sorted(files.items()):
                blob = self._request(
                    "POST",
                    f"/repos/{quoted}/git/blobs",
                    {
                        "content": base64.b64encode(content.encode()).decode(),
                        "encoding": "base64",
                    },
                )
                entries.append({"path": path, "mode": "100644", "type": "blob", "sha": blob["sha"]})
            tree = self._request(
                "POST", f"/repos/{quoted}/git/trees", {"base_tree": base_tree, "tree": entries}
            )
            commit = self._request(
                "POST",
                f"/repos/{quoted}/git/commits",
                {"message": message, "tree": tree["sha"], "parents": [base_sha]},
            )
            self._request("PATCH", ref_path, {"sha": commit["sha"]})
            return True
        except (GitHubError, KeyError, TypeError) as exc:
            log.warning(
                "batched put of %d file(s) on %s@%s failed: %s", len(files), repo, branch, exc
            )
            return False

    def comment(self, repo: str, issue_number: int, body: str) -> None:
        if self.dry_run:
            log.info("[dry-run] comment on %s#%s (%d chars)", repo, issue_number, len(body))
            return
        body = with_kernel_marker(body)
        path = f"/repos/{urllib.parse.quote(repo)}/issues/{issue_number}/comments"
        self._request("POST", path, {"body": body})


_MINIMAL_GIT_CONFIG = b"[core]\n\trepositoryformatversion = 0\n"
# config sections that can REDIRECT a git operation to attacker-chosen refs
# or files: url.*.insteadOf rewrites, and include/includeIf that pull in more
# config (possibly a FIFO that would block git's own parse forever). The
# session-writable .git/config is the only config source under credential
# (global/system are /dev/null), so stripping these here disarms the whole
# class before any git subcommand — local or network — reads the file.
_REDIRECT_SECTIONS = ("url", "include", "includeif")
_SECTION_RE = re.compile(r"^\s*\[\s*([A-Za-z0-9.-]+)")


# The parts of a workspace's .git the kernel relies on after a session ran.
# 2026-09-03 an author copied the pack files into the container's private
# /tmp and symlinked objects/pack there, so the kernel's git on the host
# found refs with no objects behind them. The guard runs inside every kernel
# git call (Workspace.git / git_network), so no path can skip it.
# config and config.worktree are NOT here: _ensure_regular_config sanitizes
# them in place (a FIFO or symlink config is replaced, not fatal) and runs
# first, so the guard's own git subprocess never reads a tampered config.
_GIT_REGULAR_FILES = ("HEAD",)  # must exist and be regular files
_GIT_REGULAR_IF_PRESENT = (
    "index",
    "packed-refs",
    "shallow",
    "MERGE_HEAD",
    "FETCH_HEAD",
    "ORIG_HEAD",
    "COMMIT_EDITMSG",
    "description",
    "objects/info/packs",
    "info/exclude",  # the wake writes it; a symlink would carry the write elsewhere
)
_GIT_DIRS = ("objects", "refs")  # must exist and be directories
_GIT_DIRS_IF_PRESENT = ("objects/pack", "objects/info", "hooks", "info", "logs", "logs/refs")
# No symlink may appear among .git's own entries, nor ANYWHERE under the
# small control trees git writes to or reads from (refs, reflogs, hooks,
# info): a link there carries a ref update, a reflog append, or a hook read
# outside the workspace. The object store is checked one level deep plus
# its pack/info dirs (loose-object trees are large; a missing object is
# caught by the HEAD readability check below).
_GIT_NO_SYMLINK_TREES = ("refs", "logs", "hooks", "info")
_GIT_NO_SYMLINK_ENTRIES = ("", "objects", "objects/info", "objects/pack")


GUARD_GIT_TIMEOUT_S = 20  # the guard's own git read; a stall here is a stall everywhere


def _regular_files_only(git_dir: Path, rel: str, allow_dirs: tuple[str, ...] = ()) -> None:
    """Every entry of .git/<rel> must be a regular file (directory-entry type,
    no per-file stat); `allow_dirs` names the subdirectories git itself
    creates there (objects/info/commit-graphs for a split commit graph),
    which are checked the same way one level down."""
    try:
        with os.scandir(git_dir / rel) as entries:
            for entry in entries:
                if entry.is_dir(follow_symlinks=False) and entry.name in allow_dirs:
                    _regular_files_only(git_dir, f"{rel}/{entry.name}")
                    continue
                if not entry.is_file(follow_symlinks=False):
                    raise _altered(f".git/{rel}/{entry.name} is not a regular file")
    except PermissionError:
        raise _altered(f".git/{rel} is unreadable") from None
    except FileNotFoundError:
        return


def _altered(what: str) -> GitError:
    return GitError(f"workspace .git altered by the session: {what}")


def ensure_regular_git_dir(root: Path | None) -> list[str]:
    """Refuse a workspace whose .git a session reshaped. `.git` must be a
    real directory (no symlink, no gitdir file); HEAD and config must be
    regular files and the other control files regular when present (a FIFO
    would hang the next git call); objects and refs must be directories, as
    must objects/pack when present; object alternates are never ours. A
    root with no .git at all is left to git's own error."""
    if root is None:
        return []
    git_dir = Path(root) / ".git"
    try:
        st = os.lstat(git_dir)
    except OSError:
        return []
    if stat.S_ISLNK(st.st_mode):
        raise _altered(".git is a symlink")
    if not stat.S_ISDIR(st.st_mode):
        raise _altered(".git is not a directory (a gitdir file)")
    _ensure_regular_config(root)  # before any git subprocess below reads it
    # The kernel clones with the files ref backend; a reftable repository
    # (`git init --ref-format=reftable`, or a `git refs migrate`) keeps its
    # refs in `.git/reftable/`, where none of the ref reads below would see
    # them, so an emptied object store could slip past. It is not one the
    # kernel made: refuse it.
    if os.path.lexists(git_dir / "reftable"):
        raise _altered("ref storage is not the files backend (reftable present)")

    def check(rel: str, want_dir: bool, required: bool) -> None:
        try:
            st = os.lstat(git_dir / rel)
        except OSError:
            if required:
                raise _altered(f".git/{rel} is missing") from None
            return
        if stat.S_ISLNK(st.st_mode):
            raise _altered(f".git/{rel} is a symlink")
        if want_dir and not stat.S_ISDIR(st.st_mode):
            raise _altered(f".git/{rel} is not a directory")
        if not want_dir and not stat.S_ISREG(st.st_mode):
            raise _altered(f".git/{rel} is not a regular file")

    for rel in _GIT_REGULAR_FILES:
        check(rel, want_dir=False, required=True)
    for rel in _GIT_REGULAR_IF_PRESENT:
        check(rel, want_dir=False, required=False)
    for rel in _GIT_DIRS:
        check(rel, want_dir=True, required=True)
    for rel in _GIT_DIRS_IF_PRESENT:
        check(rel, want_dir=True, required=False)
    for rel in _GIT_NO_SYMLINK_ENTRIES:
        try:
            with os.scandir(git_dir / rel if rel else git_dir) as entries:
                for entry in entries:
                    if entry.is_symlink():
                        shown = f"{rel}/{entry.name}" if rel else entry.name
                        raise _altered(f".git/{shown} is a symlink")
        except PermissionError:
            raise _altered(f".git/{rel or '.'} is unreadable") from None
        except OSError:
            continue

    def _unreadable(err: OSError) -> None:
        shown = os.path.relpath(err.filename or "?", git_dir)
        raise _altered(f".git/{shown} is unreadable") from None

    for rel in _GIT_NO_SYMLINK_TREES:
        top = git_dir / rel
        if not top.is_dir():
            continue
        for dirpath, dirnames, filenames in os.walk(top, followlinks=False, onerror=_unreadable):
            for name in (*dirnames, *filenames):
                full = os.path.join(dirpath, name)
                if os.path.islink(full):
                    shown = os.path.relpath(full, git_dir)
                    raise _altered(f".git/{shown} is a symlink")
            for name in filenames:
                # a FIFO or device where a loose ref, reflog, or hook was would
                # stall the next git command that scans this tree
                full = os.path.join(dirpath, name)
                try:
                    if not stat.S_ISREG(os.lstat(full).st_mode):
                        shown = os.path.relpath(full, git_dir)
                        raise _altered(f".git/{shown} is not a regular file")
                except FileNotFoundError:
                    continue
    if os.path.lexists(git_dir / "objects" / "info" / "alternates"):
        raise _altered("object alternates are present")
    # Every loose object and pack file must be a regular file: a FIFO in
    # place of one would stall the next git call that reads it. d_type from
    # scandir, no per-file stat, so this stays cheap on large stores.
    objects = git_dir / "objects"
    try:
        fanouts = [e for e in os.scandir(objects) if e.is_dir(follow_symlinks=False)]
    except OSError:
        fanouts = []
    for fan in fanouts:
        if fan.name not in ("pack", "info") and not (
            len(fan.name) == 2 and _HEX2.fullmatch(fan.name)
        ):
            raise _altered(f".git/objects/{fan.name} is not a git object directory")
        _regular_files_only(git_dir, f"objects/{fan.name}", allow_dirs=("commit-graphs",))
    # A promisor remote makes any object read fetch through the session's
    # config; the kernel never uses partial clones, and older git ignores
    # GIT_NO_LAZY_FETCH, so refuse before the object read below. The control files are regular by
    # now, so the listing cannot block on a FIFO.
    keys = _config_keys(Path(root))
    if any(
        key == "extensions.partialclone"
        or (key.startswith("remote.") and key.endswith(".promisor"))
        for key in keys
    ):
        raise _altered("a promisor remote is configured (the kernel never uses partial clones)")
    # The structure can be intact with the objects gone (pack files deleted,
    # or moved and the link removed): a commit the refs name must still be
    # readable. HEAD's commit when HEAD is born; otherwise any other ref (a
    # clone whose remote HEAD names an unpushed branch has an unborn local
    # HEAD beside real remote refs); a fresh repository with no refs at all
    # has nothing to check.
    sha = _head_commit_sha(git_dir) or _any_ref_sha(git_dir)
    if sha is not None:
        try:
            # No root, so no filter-override listing: `cat-file -e` never
            # converts working-tree files, so no filter driver can run in it.
            _run_git(
                ["git", "-C", str(root), *SAFE_GIT_FLAGS, "cat-file", "-e", f"{sha}^{{commit}}"],
                _git_env(None),
                timeout=GUARD_GIT_TIMEOUT_S,  # a stalled read is refused, not waited on
            )
        except GitError as exc:
            if "timed out" in str(exc):
                raise _altered("the object store did not answer: a git read stalled") from None
            raise _altered(
                "HEAD's commit is unreadable: the object store was emptied or moved"
            ) from None
    return keys


_SHA_RE = re.compile(r"[0-9a-f]{40,64}")
_HEX2 = re.compile(r"[0-9a-f]{2}")
_REF_RE = re.compile(r"refs/[A-Za-z0-9][A-Za-z0-9._/-]{0,200}")


PACKED_REFS_MAX_BYTES = 64 * 1024 * 1024  # far beyond any real repository's packed-refs


def _read_small_regular(path: Path, limit: int = 512) -> str | None:
    """Read a control file only if it is a regular file (never follow a
    symlink or block on a FIFO); None when absent. A file larger than
    `limit` is refused rather than truncated: a truncated read would silently
    drop entries (a HEAD ref past the cut would read as unborn)."""
    try:
        st = os.lstat(path)
    except OSError:
        return None
    if not stat.S_ISREG(st.st_mode):
        raise _altered(f"{path.name} is not a regular file")
    if st.st_size > limit:
        raise _altered(f"{path.name} is oversized ({st.st_size} bytes)")
    try:
        with open(path, "rb") as fh:
            return fh.read(limit).decode("utf-8", errors="replace")
    except OSError as exc:  # chmod 000 and friends: unreadable is altered, not "absent"
        raise _altered(f"{path.name} is unreadable ({exc.strerror})") from None


def _ref_sha(git_dir: Path, ref: str, _depth: int = 0) -> str | None:
    """A ref's sha from its loose file (inside .git only) or packed-refs,
    following a symbolic loose ref (`ref: refs/...`) the way git resolves it.
    Without the chain, a HEAD -> refs/heads/X -> refs/heads/real symref left the
    object unverified (the non-sha loose file read as unborn), so an emptied
    object store behind `real` slipped past the guard and only failed later at a
    raw `git reset` ("Could not parse object 'HEAD'"). A too-deep chain is a
    cycle git never writes: tampering, not a state to resolve."""
    if _depth > 8:
        raise _altered("a ref symref chain is too deep (a cycle?)")
    loose = _read_small_regular(git_dir / ref)
    if loose is not None:
        value = loose.strip()
        if _SHA_RE.fullmatch(value):
            return value
        if value.startswith("ref: "):
            target = value[5:].strip()
            if not _REF_RE.fullmatch(target) or ".." in target.split("/"):
                raise _altered("a ref names a target outside refs/")
            return _ref_sha(git_dir, target, _depth + 1)
        return None  # neither a sha nor a symref: an unborn/placeholder ref
    packed = _read_small_regular(git_dir / "packed-refs", limit=PACKED_REFS_MAX_BYTES) or ""
    for line in packed.splitlines():
        if line.endswith(" " + ref) and _SHA_RE.fullmatch(line.split(" ", 1)[0]):
            return line.split(" ", 1)[0]
    return None


def _head_commit_sha(git_dir: Path) -> str | None:
    """The sha HEAD names, or None when HEAD's branch is unborn. A HEAD that
    is not a plain sha or a well-formed `ref: refs/...` (a path with `..`, an
    absolute path, junk) is tampering, not a state git ever writes."""
    head = (_read_small_regular(git_dir / "HEAD") or "").strip()
    if not head:
        raise _altered("HEAD is empty")
    if _SHA_RE.fullmatch(head):
        return head
    if not head.startswith("ref: "):
        raise _altered("HEAD is malformed")
    ref = head[5:].strip()
    if not _REF_RE.fullmatch(ref) or ".." in ref.split("/"):
        raise _altered("HEAD names a ref outside refs/")
    return _ref_sha(git_dir, ref)


def _any_ref_sha(git_dir: Path) -> str | None:
    """Some commit-bearing ref's sha (packed first, then loose under refs/),
    used to verify the object store when HEAD is unborn; None when the
    repository has no refs at all."""
    packed = _read_small_regular(git_dir / "packed-refs", limit=PACKED_REFS_MAX_BYTES) or ""
    for line in packed.splitlines():
        if line and not line.startswith(("#", "^")):
            sha = line.split(" ", 1)[0]
            if _SHA_RE.fullmatch(sha):
                return sha
    top = git_dir / "refs"
    if top.is_dir():
        for path in sorted(top.rglob("*")):
            if path.is_file() and not path.is_symlink():
                value = (_read_small_regular(path) or "").strip()
                if _SHA_RE.fullmatch(value):
                    return value
    return None


def _ensure_regular_config(root: Path | None) -> None:
    """Sanitize .git/config before any git command reads it. A session can
    (a) replace the file with a FIFO/symlink/device — git's own parse, or a
    read, would BLOCK forever with no writer, hanging the wake — or (b) leave
    a regular file that INCLUDES a FIFO or rewrites URLs. Non-regular files are
    replaced with a minimal config; a regular file's redirect sections
    (url/include/includeIf) are stripped in place. A clean config is left
    untouched (a cheap lstat and, at most, one small read)."""
    if root is None:
        return
    # every session-writable config file git reads under credential: the
    # main local config and the per-worktree config (extensions.worktreeConfig).
    # global/system are /dev/null via the env, so this list is exhaustive.
    for cfg in (root / ".git" / "config", root / ".git" / "config.worktree"):
        _sanitize_one_config(cfg)


def _sanitize_one_config(cfg: Path) -> None:
    try:
        st = os.lstat(cfg)
    except OSError:
        return

    def _write(data: bytes) -> None:
        with contextlib.suppress(OSError):
            if cfg.exists():
                cfg.unlink()
            fd = os.open(cfg, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
            try:
                os.write(fd, data)
            finally:
                os.close(fd)

    if not stat.S_ISREG(st.st_mode) or st.st_size > 1_000_000:
        _write(_MINIMAL_GIT_CONFIG)  # FIFO/symlink/device/oversize: hostile
        return
    # a regular file never blocks a read (reading does NOT follow includes),
    # so this is safe; only the redirect sections are removed
    try:
        text = cfg.read_text(errors="replace")
    except OSError:
        return
    kept: list[str] = []
    dropping = False
    changed = False
    for line in text.splitlines(keepends=True):
        m = _SECTION_RE.match(line)
        if m is not None:  # a new section header decides the next block
            dropping = m.group(1).split(".", 1)[0].casefold() in _REDIRECT_SECTIONS
        if dropping:
            changed = True
            continue
        kept.append(line)
    if changed:
        _write("".join(kept).encode())


def _config_keys(root: Path) -> list[str]:
    """Every key in the repo config at `root`, byte-safe (non-UTF-8 bytes
    survive as surrogates). Reading config never fetches or runs a program."""
    listing = subprocess.run(
        [
            "git",
            "-C",
            str(root),
            "config",
            "-z",
            "--list",
        ],
        # no inherited GIT_* (GIT_CONFIG, GIT_DIR, ...): list exactly the
        # repo config at `root`, the one the guarded git calls read
        env={
            **{k: v for k, v in os.environ.items() if not k.startswith("GIT_")},
            "GIT_CONFIG_GLOBAL": "/dev/null",
            "GIT_CONFIG_SYSTEM": "/dev/null",
            "GIT_CONFIG_COUNT": "0",
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_NO_LAZY_FETCH": "1",
        },
        capture_output=True,
        timeout=30,
        check=False,
    )
    # BYTES + surrogateescape, never text=True: the config is session-written,
    # so a non-UTF-8 byte in a value must not crash the git call — and the
    # surrogates roundtrip through the env (os.fsencode), so an override key
    # still matches a weird-byte driver name EXACTLY (a lossy decode would
    # silently fail to neutralize that driver).
    # -z: NUL-separated records, each "key\nvalue" — a value containing a
    # newline can never masquerade as a second record. --list, matched here,
    # not --get-regexp: git's regex skips a key that is not valid UTF-8.
    records = listing.stdout.decode("utf-8", "surrogateescape").split("\0")
    return [record.split("\n", 1)[0] for record in records]


def git_config_override_pairs(
    root: Path | None, keys: list[str] | None = None
) -> list[tuple[str, str]]:
    """Override session-written commands, preserving filter and merge content.

    Keys and values travel separately in the environment so driver names
    containing '=' or non-UTF-8 bytes still match exactly. Diff commands also
    need --no-ext-diff/--no-textconv: empty values do not disable them.
    """
    pairs: list[tuple[str, str]] = [
        ("core.attributesFile", "/dev/null"),
        ("diff.external", ""),
        ("commit.gpgSign", "false"),
        ("tag.gpgSign", "false"),
        ("push.gpgSign", "false"),
        ("merge.verifySignatures", "false"),
        ("log.showSignature", "false"),
        ("gpg.program", "false"),
        ("gpg.openpgp.program", "false"),
        ("gpg.x509.program", "false"),
        ("gpg.ssh.program", "false"),
        ("gpg.ssh.defaultKeyCommand", "false"),
        ("core.editor", "true"),
        ("core.pager", "cat"),
        ("core.askPass", "false"),
        ("core.alternateRefsCommand", "true"),
        ("gc.auto", "0"),
        ("maintenance.auto", "false"),
        ("fetch.recurseSubmodules", "false"),
        ("submodule.recurse", "false"),
        ("push.recurseSubmodules", "no"),
    ]
    if root is None:
        return pairs
    for key in _config_keys(Path(root)) if keys is None else keys:
        section, _, rest = key.partition(".")
        driver, _, variable = rest.rpartition(".")
        if section == "pager":
            pairs.append((key, "false"))
        if "." not in rest:
            continue
        if section == "filter" and variable in {"clean", "smudge", "process"}:
            pairs += [
                (f"filter.{driver}.clean", "cat"),
                (f"filter.{driver}.smudge", "cat"),
                (f"filter.{driver}.process", ""),
            ]
        elif section == "diff" and variable in {"command", "textconv"}:
            pairs.append((key, ""))
        elif section == "merge" and variable == "driver":
            pairs.append((key, "git merge-file --marker-size=%L %A %O %B"))
        elif section == "protocol" and variable == "allow" and driver not in {"https", "file"}:
            pairs.append((key, "never"))
        elif section == "hook":
            pairs.append((f"hook.{driver}.enabled", "false"))
        elif section == "branch" and variable == "mergeoptions":
            pairs.append((key, ""))
    return list(dict.fromkeys(pairs))  # a key repeated in the config is one override


# Config overrides a hand-off check remembered, keyed by resolved workspace
# root: between hand-offs only kernel code runs, so a listing cannot go
# stale. The entry is also the root's hand-off MARK: its presence is what
# lets Workspace.git skip the per-call guard. A lookup MISS never populates
# the cache, so a caller that skipped its hand-off check recomputes per call
# and re-runs the guard — slow, never unsafe.
_CONFIG_OVERRIDES: dict[Path, list[tuple[str, str]]] = {}


def handoff_git_dir(root: Path | None) -> None:
    """The session-boundary check: the full guard plus the root's command
    overrides, remembered so the kernel git calls until the next untrusted
    launch neither re-run the guard nor re-list the config."""
    keys = ensure_regular_git_dir(root)  # the guard's config listing, reused
    if root is not None and (Path(root) / ".git").is_dir():
        _CONFIG_OVERRIDES[Path(root).resolve()] = git_config_override_pairs(root, keys)


def _config_pairs_for(root: Path | None) -> list[tuple[str, str]]:
    """The command overrides for a root: the hand-off check's listing when one
    is remembered (a copy — callers append the credential header), computed
    fresh otherwise."""
    if root is None:
        return git_config_override_pairs(None)
    remembered = _CONFIG_OVERRIDES.get(Path(root).resolve())
    if remembered is None:
        return git_config_override_pairs(root)
    return list(remembered)


def forget_filter_overrides(root: Path | None) -> None:
    """Drop a root's remembered listing AND hand-off mark: untrusted code is
    about to run on it, so the next git call re-runs the guard and
    recomputes, never reuses."""
    if root is not None:
        _CONFIG_OVERRIDES.pop(Path(root).resolve(), None)


def _guard_git_dir(root: Path) -> None:
    """The per-call guard behind Workspace.git: skipped on a root a hand-off
    checked (only kernel code has run on it since), the full check otherwise,
    so a path no hand-off covers keeps today's per-call protection."""
    if Path(root).resolve() not in _CONFIG_OVERRIDES:
        ensure_regular_git_dir(root)


def _basic(token: str) -> str:
    """The Basic credential git sends for an installation or PAT token."""
    return base64.b64encode(f"x-access-token:{token}".encode()).decode()


def _run_git_with_credential(
    args: list[str], token: str | None, root: Path | None = None, timeout: float | None = None
) -> str:
    """_run_git with the token in the environment. An empty token is refused
    before any network call (a provider that yields one is misconfigured,
    and git would send a bad credential). A failure's message never carries
    the token or its Basic form, whatever git echoed, and the original
    exception is not chained (a traceback would print it whole)."""
    if token == "":
        raise GitError("the GitHub token is empty; no credentialed git call is made")
    try:
        return _run_git(args, _git_env(token, root), timeout=timeout)
    except GitError as exc:
        if not token:
            raise
        message = str(exc).replace(token, "[redacted]").replace(_basic(token), "[redacted]")
        raise GitError(message) from None


def _git_env(token: str | None, root: Path | None = None) -> dict[str, str]:
    """Environment for a git invocation: host global/system config never
    loads (a host-configured filter driver must not be selectable by a
    session-written .gitattributes), repo-defined commands are
    neutralized, and the token — present only for network
    subcommands — rides an env-injected header."""
    env = dict(os.environ)
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GIT_CONFIG_GLOBAL"] = "/dev/null"
    env["GIT_CONFIG_SYSTEM"] = "/dev/null"
    # The session owns the clone and can write refs/replace/*, which git
    # honors in ancestry checks (merge-base) and object lookups
    # (rev-parse sha:path) — either would let a doctored object stand in
    # for a real one during post-session verification. The kernel never
    # uses replace refs; disable them on every invocation.
    env["GIT_NO_REPLACE_OBJECTS"] = "1"
    # a session can mark a remote as a promisor and delete objects, so any
    # read would lazily fetch through its config: the kernel never lazy-fetches
    env["GIT_NO_LAZY_FETCH"] = "1"
    pairs = _config_pairs_for(root)
    if token is not None:
        pairs.append(
            ("http.https://github.com/.extraheader", f"Authorization: Basic {_basic(token)}")
        )
    env["GIT_CONFIG_COUNT"] = str(len(pairs))
    for i, (k, v) in enumerate(pairs):
        env[f"GIT_CONFIG_KEY_{i}"] = k
        env[f"GIT_CONFIG_VALUE_{i}"] = v
    return env


def _run_git(args: list[str], env: dict[str, str], timeout: float | None = None) -> str:
    try:
        result = subprocess.run(
            args, capture_output=True, text=True, env=env, check=False, timeout=timeout
        )
    except subprocess.TimeoutExpired as exc:
        raise GitError(f"git timed out after {timeout:.0f}s: {' '.join(args[3:5])}") from exc
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip()
        skip = {"-C", "-c"}
        subcommand = next(
            (a for i, a in enumerate(args[1:], 1) if a not in skip and args[i - 1] not in skip),
            "?",
        )
        raise GitError(
            f"git {subcommand} failed: {detail}",
            returncode=result.returncode,
            stderr=result.stderr or "",
            stdout=result.stdout or "",
        )
    return result.stdout.strip()


def _is_path_url(url: str) -> bool:
    """Whether `url` names a local path (including `file://`), as opposed to
    an HTTPS/SSH remote or an scp-style `host:path` spelling."""
    if url.startswith("file://"):
        return True
    if "://" in url:
        return False
    # scp-style remotes have no scheme but carry `user@host:` before any path
    return re.match(r"^[^/]+@[^/]+:", url) is None


@dataclass
class Workspace:
    """A working clone the agent session edits; pushes happen orchestrator-side."""

    root: Path
    auth: TokenProvider | None = None
    dry_run: bool = False
    url: str | None = None
    channels: dict[str, bool] | None = None
    self_agent: str = ""

    def git(self, *args: str) -> str:
        """Run a local git subcommand: no credential, no child-spawning config,
        repo-defined filter drivers neutralized. A session-reshaped .git is
        refused at each hand-off into kernel code (handoff_git_dir); with no
        hand-off remembered for the root the guard runs per call instead
        (_guard_git_dir), so an unchecked path is covered either way."""
        _guard_git_dir(self.root)
        sub = 0  # the subcommand follows any `-c key=value` pairs
        while sub + 1 < len(args) and args[sub] == "-c":
            sub += 2
        if sub < len(args) and args[sub] in {"diff", "show", "log"}:
            args = (*args[: sub + 1], "--no-ext-diff", "--no-textconv", *args[sub + 1 :])
        return _run_git(
            ["git", "-C", str(self.root), *SAFE_GIT_FLAGS, *args], _git_env(None, self.root)
        )

    def git_network(self, *args: str) -> str:
        """Run a git subcommand that talks to the remote, with credentials.
        The full guard runs on every call, hand-off or not, since it also
        sanitizes the config (redirect sections stripped), and the fetch/push
        pass an explicit URL + refspec, so no session-controlled remote or
        rewrite can steer a credentialed op."""
        if args and args[0] not in NETWORK_GIT_COMMANDS:
            raise ValueError(f"{args[0]!r} is not a network git command")
        ensure_regular_git_dir(self.root)  # sanitizes the config first, too
        # Remote upload/receive commands use the FIRST config value, so env
        # overrides cannot replace them. Explicit URLs can name config remotes.
        # A submodule's fetch reads the submodule's own config, so never recurse.
        if args and args[0] == "push":
            args = ("push", "--receive-pack=git-receive-pack", "--recurse-submodules=no", *args[1:])
        elif args and args[0] in {"fetch", "pull"}:
            args = (args[0], "--upload-pack=git-upload-pack", "--no-recurse-submodules", *args[1:])
        elif args and args[0] in {"clone", "ls-remote"}:
            args = (args[0], "--upload-pack=git-upload-pack", *args[1:])
        token = self.auth.token() if self.auth is not None else None
        return _run_git_with_credential(
            ["git", "-C", str(self.root), *SAFE_GIT_FLAGS, *args],
            token,
            self.root,
            timeout=NETWORK_GIT_TIMEOUT_S,
        )

    def has_transport(self) -> bool:
        """Whether this workspace can fetch and push: a credential (GitHub) or
        a local path URL (the local forge, where permissions are the auth)."""
        return self.auth is not None or (self.url is not None and _is_path_url(self.url))

    def remote_url(self) -> str:
        """The remote URL as recorded at clone time, read token-free."""
        return self.git("config", "--get", "remote.origin.url")

    @classmethod
    def clone(
        cls,
        url: str,
        dest: Path,
        auth: TokenProvider | None = None,
        dry_run: bool = False,
        single_branch: str = "",
    ) -> Workspace:
        token = auth.token() if auth is not None else None
        _run_git_with_credential(
            [
                "git",
                "clone",
                "--quiet",
                *SAFE_GIT_FLAGS,
                *(
                    ["--single-branch", "--branch", single_branch, "--no-tags"]
                    if single_branch
                    else []
                ),
                # A path URL is a local clone: without --no-local git hardlinks
                # object files and writes an alternates file, so the session
                # clone would share objects with the kernel's bare repository.
                *(["--no-local"] if _is_path_url(url) else []),
                url,
                str(dest),
            ],
            token,
        )
        return cls(root=dest, auth=auth, dry_run=dry_run, url=url)

    @classmethod
    def clone_for_channels(
        cls,
        url: str,
        dest: Path,
        target: str,
        base_branch: str,
        self_agent: str,
        auth: TokenProvider | None = None,
    ) -> Workspace:
        """Discover policy in a kernel checkout before exposing an author tree.

        Defaults use the original full clone, with no subsequent fetch. Restricted
        authors get a fresh base-only clone: hidden objects never enter their tree.
        """
        from outerloop.contract import contract_text_in_tree, load_contract

        with tempfile.TemporaryDirectory(
            prefix=".outerloop-bootstrap-", dir=dest.parent
        ) as directory:
            bootstrap = cls.clone(url, Path(directory) / "ws", auth=auth)
            bootstrap.git("checkout", "-q", "-B", base_branch, f"origin/{base_branch}")
            contract = load_contract(contract_text_in_tree(bootstrap.root), target)
            channels = contract.channels.model_dump(exclude_defaults=True)
            if all(channels.get(k, True) for k in ("branches", "siblings", "shared_reports")):
                bootstrap.root.rename(dest)
                bootstrap.root = dest
                ws = bootstrap
            else:
                ws = cls.clone(url, dest, auth=auth, single_branch=base_branch)
                ws.configure_channels(channels, self_agent)
                ws.fetch_origin()
            if channels:
                ws.configure_channels(channels, self_agent)
            return ws

    def branch(self, name: str) -> None:
        self.git("switch", "-c", name)

    def staged_paths(self) -> list[str]:
        """Staged paths, NUL-delimited so unicode/space/newline names survive."""
        output = self.git("diff", "--cached", "--name-only", "-z")
        return [entry for entry in output.split("\0") if entry]

    def commit_all(
        self,
        message: str,
        author: str,
        forbidden: Callable[[str], bool] | None = None,
    ) -> None:
        """Stage everything and commit.

        `forbidden(path)` — normally `partial(path_is_forbidden, contract=...)`
        — vetoes the commit if the session touched a path the contract puts
        off-limits, so the invariant is enforced against the diff, not only
        against the contract's own scope list.
        """
        self.git("add", "-A")
        staged = self.staged_paths()
        if not staged:
            raise NothingToCommit("nothing to commit; working tree clean")
        if forbidden is not None:
            violations = [p for p in staged if forbidden(p)]
            if violations:
                self.git("reset")
                raise ForbiddenPathError(f"commit touches forbidden paths: {sorted(violations)}")
        self.git(
            *git_identity(author),
            "commit",
            "-m",
            message,
        )

    def configure_channels(self, channels: dict[str, bool], self_agent: str) -> None:
        self.channels = channels
        self.self_agent = self_agent
        unrestricted = all(
            channels.get(k, True) for k in ("branches", "siblings", "shared_reports")
        )
        if unrestricted:
            # Restore normal clone fetch/tag defaults after the base-only bootstrap.
            self.git(
                "config",
                "--replace-all",
                "remote.origin.fetch",
                "+refs/heads/*:refs/remotes/origin/*",
            )
            self.git("config", "--replace-all", "remote.origin.tagOpt", "")
        # Remove old advertised refs too, including workspaces resumed after an upgrade.
        if not unrestricted:
            refs = self.git("for-each-ref", "--format=%(refname)", "refs/remotes/origin/")
            for ref in refs.splitlines():
                branch = ref.removeprefix("refs/remotes/origin/")
                if not self._offered_branch(branch):
                    self.git("update-ref", "-d", ref)

    def _offered_branch(self, branch: str) -> bool:
        channels = self.channels or {}
        if branch == "research-log":
            return channels.get("shared_reports", True) and channels.get("siblings", True)
        if branch.startswith("agents/") and not channels.get("branches", True):
            return branch == f"agents/{self.self_agent}"
        return True

    def fetch_origin(self) -> None:
        """Refresh refs/remotes/origin/* from the URL captured at clone time —
        never the "origin" remote, whose url and uploadpack live in
        session-writable .git/config. The credential is host-scoped
        (extraheader), so a rewritten URL could not receive it, but the
        CONTENT must come from the canonical repo too: a poisoned fetch
        source would forge what origin/<base> means to every downstream
        comparison."""
        if self.dry_run:
            log.info("[dry-run] fetch into %s", self.root)
            return
        target = self.url or self.remote_url()
        if self.channels is None or all(
            self.channels.get(k, True) for k in ("branches", "siblings", "shared_reports")
        ):
            self.git_network(
                "fetch", "--prune", target, "--", "+refs/heads/*:refs/remotes/origin/*"
            )
        else:
            refs = self.git_network("ls-remote", "--heads", target)
            offered = [
                line.split()[1].removeprefix("refs/heads/")
                for line in refs.splitlines()
                if len(line.split()) == 2
            ]
            specs = [
                f"+refs/heads/{b}:refs/remotes/origin/{b}"
                for b in offered
                if self._offered_branch(b)
            ]
            if specs:
                self.git_network("fetch", "--no-tags", target, "--", *specs)

    def fetch_branch(self, branch: str) -> None:
        """Fetch one branch into FETCH_HEAD from the canonical URL (resolved
        before the clean-config window, never the mutable "origin" remote)."""
        target = self.url or self.remote_url()
        self.git_network("fetch", target, branch)

    def push(self, branch: str) -> None:
        if self.dry_run:
            log.info("[dry-run] push %s from %s", branch, self.root)
            return
        # Push to the URL captured at clone time: the session can rewrite
        # remote.origin.url, and "origin" would follow it.
        target = self.url or self.remote_url()
        self.git_network("push", target, "--", f"{branch}:{branch}")


def contract_at(ws: Any, sha: str) -> str:
    """The target's `.outerloop.yaml` at `sha` via Workspace.git.

    Raises GitError naming the contract when it is absent."""

    def read(name: str) -> str | None:
        try:
            return ws.git("show", f"{sha}:{name}")
        except GitError:
            return None

    found = find_contract(read)
    if found is None:
        raise GitError(f"no contract at {sha} ({CONTRACT_NAME})")
    return found[1]


def _blob_at(ws: Any, sha: str, name: str, *, max_bytes: int | None = None) -> str | None:
    """Read a regular-file blob at `sha` via git objects; refuses symlinks.

    When `max_bytes` is set, checks `git cat-file -s` before reading so a huge
    committed blob is bounded via a capped stream instead of buffered in full.
    """
    try:
        meta = ws.git("ls-tree", sha, "--", name).split()
        if not meta or meta[0] not in ("100644", "100755"):
            return None
        spec = f"{sha}:{name}"
        if max_bytes is not None:
            size = int(ws.git("cat-file", "-s", spec).strip())
            if size > max_bytes:
                root = getattr(ws, "root", None)
                if not isinstance(root, Path):
                    return None
                _guard_git_dir(root)
                import select
                import time

                proc = subprocess.Popen(
                    ["git", "-C", str(root), *SAFE_GIT_FLAGS, "cat-file", "blob", spec],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                    env=_git_env(None, root),
                )
                try:
                    assert proc.stdout is not None
                    fd = proc.stdout.fileno()
                    chunks: list[bytes] = []
                    remaining = max_bytes + 1
                    deadline = time.monotonic() + 10.0
                    while remaining > 0:
                        wait = deadline - time.monotonic()
                        if wait <= 0:
                            raise subprocess.TimeoutExpired(proc.args, 10.0)
                        ready, _, _ = select.select([fd], [], [], wait)
                        if not ready:
                            raise subprocess.TimeoutExpired(proc.args, 10.0)
                        chunk = os.read(fd, remaining)
                        if not chunk:
                            break
                        chunks.append(chunk)
                        remaining -= len(chunk)
                    proc.stdout.close()
                finally:
                    proc.terminate()
                    try:
                        proc.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        proc.wait(timeout=5)
                return b"".join(chunks).decode("utf-8", errors="replace")
        return ws.git("show", spec)
    except (GitError, ValueError, OSError, subprocess.TimeoutExpired):
        return None


def guidance_at(ws: Any, sha: str, mode: str) -> tuple[str, str]:
    """The target's guidance texts at `sha` via Workspace.git — the same git
    objects `contract_at` reads the contract from (a wake reads guidance at
    the pinned base sha, never the session's working tree). This is the one
    reader: every site reads blobs, never a checked-out file, so a symlink
    (mode 120000 — whose `git show` text is its TARGET, not file content)
    cannot read outside the repo or into `.outerloop/`; it is refused as
    empty guidance, like a missing path."""

    return read_guidance(lambda name: _blob_at(ws, sha, name), mode)


def context_feeds_at(ws: Any, sha: str, paths: Sequence[str]) -> tuple[tuple[str, str], ...]:
    """Read base-ref context feed blobs at `sha` via Workspace.git.

    Uses the exact same git-object reader as `guidance_at`: never reads the
    working tree, refuses symlink blobs (mode 120000) and symlinked parent
    directories, and bounds blob reads before loading into memory."""
    if not paths:
        return ()
    from outerloop.contract import MAX_CONTEXT_FEED_CHARS

    max_bytes = MAX_CONTEXT_FEED_CHARS * 4
    return read_context_feeds(lambda name: _blob_at(ws, sha, name, max_bytes=max_bytes), paths)
