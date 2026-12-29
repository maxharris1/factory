"""ReviewActions on GitHub, run on the factory device under Max's gh login.

Every process call is `env -u GH_TOKEN -u GITHUB_TOKEN -u
GH_ENTERPRISE_TOKEN -u GITHUB_ENTERPRISE_TOKEN gh api ...`, built as an
argv list and passed to run_gh, the one gh seam. gh therefore
uses only the login stored on the device and ignores any of those four
token variables in the environment. The adapter never reads, passes or
logs a token.

Every read goes to GitHub's REST API at call time. There is no local
clone and no cache.

- is_merged: GET pulls/<n>. head.sha must be a full SHA, open or merged.
  A 5xx or timeout on the read is raised with retryable=True, as for merge,
  so a ship's merge preflight gets the same one re-drive.
  True only when merged and head.sha is head.
- branch_tip: GET git/ref/heads/<branch>. The full lowercase SHA, or raise.
- base_moved: GET compare/<base>...<head>, uncached. One response holds both
  the base branch's tip and the merge base, so the two cannot disagree.
- fast_forward: PATCH git/refs/heads/<branch> with sha=<head> and
  force=false. GitHub's 422 "not a fast forward" raises
  NotFastForwardError. It never sends force=true, merges or squashes.
- merge: first the handoff's mark-ready (GET pulls/<n>, and only for a
  draft the GraphQL markPullRequestReadyForReview; issue #83: GitHub
  refuses to merge a draft with HTTP 405; a PR that became a draft since
  the ticket was read is refused, retryable), then GET pulls/<n>/commits and
  PUT pulls/<n>/merge with merge_method=squash, sha=<head>, a commit_title
  of the PR's title and number, and a commit_message of its commit messages.
  Neither holds a [skip ci]-style directive or skip-checks trailer, so the
  push to the base branch starts its workflows (#3709), nor control or
  invisible characters. Text matching a lib.secret_scan pattern is
  replaced. sha=<head> is the API form of --squash
  --match-head-commit. GitHub's 409 head mismatch raises
  HeadMismatchError. A failure that may pass on a later try (405 not
  mergeable, a 5xx, a timeout, or a mark-ready that did not land) is
  raised with retryable=True, so the dispatcher re-drives it once.
- list_comments, list_reviews and ci_status: GET with --paginate. ci_status counts only
  the latest attempt of each check (issue #84: a rerun at the same head
  replaces the attempt it reran) and is success only with at least one
  successful check run or a success commit status, and nothing failing or
  pending.
- set_state: the orch:state/<state> label. Linear and Aut0 get no labels.
- handoff: GET pulls/<n>, then, only for a draft, the GraphQL mutation
  markPullRequestReadyForReview on the pull's node_id (`gh api -X POST
  graphql`). GitHub has no REST route for draft -> ready (issue #47);
  this is the mutation `gh pr ready` sends. -X POST keeps it out of gh's
  --cache, which also caches POSTs to graphql. A failure before the
  mutation's response confirms isDraft=false sets write_confirmed=False.
  The Linear adapter then moves the issue to Ready for Review only when
  the fresh read shows it still before review; an unknown state fails
  before any write.
- stable_patch_id: GET pulls/<n> for base.ref, then compare/<base>...<head>
  as a diff (the three-dot form diffs head against its merge base, so it
  is the PR's own diff), piped to `git patch-id --verbatim`. It raises, so
  T4 queues a re-review, on any gh error, an empty diff, a diff naming a
  binary file (GitHub's diff omits binary content, so two heads differing
  only there would match), a diff that is not UTF-8 (decoding replaced the
  bytes), or a git failure or timeout.
- file_repo_issue and comment_once (issue #259): GET issues?state=all&since=
  (the row's time less an hour, for clock skew) or the PR's comments, and
  return the earlier write when a body carries the marker line; only then
  POST. Only an issue (not a PR) or comment that the gh login (GET user,
  read once) wrote counts, so no one else's text can pose as the write.
  The lookup is a REST list, not the lagging search index, so a retry
  after a crash between the write and its record finds the write.

A GitHub ticket_id is the PR number. Every error is a GitHubAdapterError,
which is a ShipError. Its safe_detail never holds gh's stdout or stderr,
so no response body, URL or token reaches ship_intents.error. Its
stderr_summary is gh's last stderr line that says what failed, scrubbed and
capped, for a log line.
"""

from __future__ import annotations

import json
import os
import re
import signal
import subprocess
import threading
import unicodedata
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from fnmatch import fnmatchcase
from itertools import compress
from typing import Any, TypeVar
from urllib.parse import quote

from lib import watchdog
from lib.dispatch.errors_text import names_credential, scrub_detail
from lib.dispatch.helpers import _base_mismatch
from lib.dispatch.types import (
    ACTIONS_READ_MISSING,
    CHECK_FAILED,
    NEEDS_APPROVAL,
    NEEDS_NAMING,
    NEEDS_RERUN,
    BaseCheck,
    Cause,
    CheckRow,
    CIJobStatus,
    DispatchOutcome,
    DraftEvent,
    ForeignTicketError,
    HttpAdapterError,
    PoolRunner,
    PullReview,
    RerunOutcome,
    RunJob,
    RunnerKind,
    has_subsecond_precision,
)
from lib.dispatcher import (
    LINEAR_STATE_PHASES,
    AlreadyMergedShip,
    CIResult,
    Comment,
    FailedCheck,
    RetryableShipError,
    RetryableStateError,
    ShipError,
    TicketRef,
    TrackedTicket,
)
from lib.feeder_gates import github_ref
from lib.followups import (
    ISSUE_BODY_LIMIT,
    FollowupIssueComment,
    FollowupIssueSnapshot,
    OpenTicketRef,
    has_auto_close_body_marker,
    has_marker,
    is_followup_title,
)
from lib.handoff import STATES
from lib.hold import LabelEvent
from lib.outbound import mask_fields
from lib.pr_title import SOURCE, TITLE_LIMIT
from lib.redact import KEY_BLOCK_MARK, redact, redact_key_blocks
from lib.schema import AUT0_REPO
from lib.secret_scan import PATTERNS as SECRET_PATTERNS

TOKEN_VARIABLES = (
    "GH_TOKEN",
    "GITHUB_TOKEN",
    "GH_ENTERPRISE_TOKEN",
    "GITHUB_ENTERPRISE_TOKEN",
)
GH = ("env", *(part for name in TOKEN_VARIABLES for part in ("-u", name)), "gh")
TIMEOUT_SECONDS = 60.0
STATE_LABEL_PREFIX = "orch:state/"
PULL_FILES_LIMIT = 3000
GH_DRAIN_SECONDS = 2.0
ANNOTATION_MEMO = 1024
BASE_RUN_PAGES = 3
BASE_READ_MEMO = 64
# At four bytes a character this and SQUASH_CREDITS trailers still fit in one
# exec argument, 128 KiB on Linux.
SQUASH_MESSAGE_LIMIT = 25_000
SQUASH_CREDITS = 20

_OWNER = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})")
_REPO_NAME = re.compile(r"[A-Za-z0-9._-]{1,100}")
_BRANCH = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*(?:/[A-Za-z0-9][A-Za-z0-9._-]*)*")
_NOT_A_BRANCH = re.compile(r"[\x00-\x20\x7f~^:?*\[\\]|\.\.|@\{|//|/\.|\.lock(/|$)|^[./-]|[./]$")
_NUMBER = re.compile(r"[1-9][0-9]{0,9}")
_SHA = re.compile(r"[0-9a-f]{40}")
_BINARY_DIFF = re.compile(r"^(?:Binary files |GIT binary patch)", re.MULTILINE)
_LOGIN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]*(?:\[bot\])?")
_APPROVER = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]*")
_STATE_LABEL = re.compile(r"orch:state/[a-z][a-z-]*")
_ISO_8601 = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]+)?"
    r"(?:Z|[+-][0-9]{2}:[0-9]{2})"
)
CI_SKIP_DIRECTIVE = re.compile(r"\[(?:skip\s+ci|ci\s+skip|no\s+ci|skip\s+actions|actions\s+skip)\]", re.IGNORECASE)
_CO_AUTHOR = re.compile(r"co-authored-by: .{1,200}", re.IGNORECASE)
_SKIP_CHECKS = re.compile(r"^\s*skip-checks\s*:", re.IGNORECASE)
_HTTP_STATUS = re.compile(r"\(HTTP ([0-9]{3})\)")
_QUOTED_URL = re.compile(r'(?<!\S)"https?://[^"\s]*"(?=:?(?:\s|$))')
_SOCKET = r"(?:[0-9]{1,3}(?:\.[0-9]{1,3}){3}|\[[0-9A-Fa-f:.]+(?:%\w+)?\]):[0-9]+"
_SOCKET_PAIR = re.compile(rf"(?<!\S){_SOCKET}->{_SOCKET}:?(?:\s+|$)")
# A word whose start scrub_detail would keep, or whose URL it would miss. It hides a plain URL itself.
_UNSAFE_WORD = re.compile(
    r"(?<!\S)(?!https?://[!-~]*(?:\s|$))\S*(?:[^\sA-Za-z0-9_.,:;()'/=+-]|://)\S*"
)
_GH_ADVICE = re.compile(
    r"\s*(?:A new release of .+ is available:|To upgrade, run:|check your internet connection\b"
    r"|gh: This API operation needs the\b)"
)
_SUMMARY_MARK = re.compile(r"<[a-z ]+>|\[redacted[a-z-]*\]")
_STDERR_SUMMARY_LIMIT = 160
_INCLUDED_STATUS = re.compile(r"^HTTP/\S+\s+([0-9]{3})\b")
_GRAPHQL_ERROR_TYPE = re.compile(r'"type"\s*:\s*"([A-Z][A-Z_]{0,39})"')
_NODE_ID = re.compile(r"[A-Za-z0-9_=+/-]{4,128}")
_ROUTE_PART = re.compile(r"[A-Za-z0-9_.-]{1,100}")
MARK_READY_QUERY = (
    "mutation($id: ID!) { markPullRequestReadyForReview(input: {pullRequestId: $id}) "
    "{ pullRequest { id isDraft headRefOid } } }"
)

PULL_BATCH_SIZE = 100

ROLLUP_FIELDS = """
    oid
    statusCheckRollup { contexts(first: 100) {
      totalCount pageInfo { hasNextPage }
      nodes {
        __typename
        ... on CheckRun {
          databaseId name status conclusion startedAt completedAt detailsUrl
          title summary annotations { totalCount }
          checkSuite { databaseId app { databaseId } }
        }
        ... on StatusContext { context state createdAt }
      }
    } }
"""

_CHECK_NOT_RUN = ("neutral", "skipped")
_CHECK_STATUSES = ("queued", "in_progress", "completed", "waiting", "requested", "pending")
_RUN_TO_COME = ("queued", "in_progress", "requested", "pending")
_CHECK_CONCLUSIONS = (*CHECK_FAILED, "success", *_CHECK_NOT_RUN, None)
_CONTEXT_STATES = ("success", "pending", "failure", "error")


LINEAR_NO_READY_STATE_NOTE = "linear-not-moved: team has no Ready for Review state"
LINEAR_NOT_REOPENED_NOTE = (
    "linear-not-reopened: team has no In Progress or other started state "
    "before Ready for Review"
)


class GitHubAdapterError(ShipError, HttpAdapterError):
    """safe_detail defaults to the message, so a message must never hold
    gh's stdout or stderr; a wrapper passes on the inner safe_detail."""

    def __init__(
        self,
        message: str,
        *,
        safe_detail: str | None = None,
        http_status: int | None = None,
        api_message: str | None = None,
        rate_limited: bool = False,
        stderr_summary: str | None = None,
    ):
        super().__init__(message)
        self.safe_detail = message if safe_detail is None else safe_detail
        self.http_status = http_status
        self.api_message = api_message
        self.rate_limited = rate_limited
        self.stderr_summary = stderr_summary


class PullFilesDisagree(GitHubAdapterError):
    """GitHub answered, but its file list is not the PR's whole list."""


class NotFastForwardError(GitHubAdapterError):
    pass


class PartialPullStates(GitHubAdapterError):
    """A pull_states read where a batch failed; states holds the batches that did not."""

    def __init__(self, failure: GitHubAdapterError, states: dict[str, str]):
        super().__init__(
            str(failure),
            safe_detail=failure.safe_detail,
            http_status=failure.http_status,
            api_message=failure.api_message,
            rate_limited=failure.rate_limited,
            stderr_summary=failure.stderr_summary,
        )
        self.states = states


class HeadMismatchError(GitHubAdapterError):
    pass


class AlreadyMergedError(GitHubAdapterError, AlreadyMergedShip):
    pass


@dataclass(frozen=True)
class GhResult:
    returncode: int
    stdout: str
    stderr: str
    replayed: bool | None = None
    rate_headers: Mapping[str, str] | None = None


Runner = Callable[[Sequence[str], float], GhResult]
_Parsed = TypeVar("_Parsed")


@dataclass(frozen=True)
class _BaseRun:
    run_id: int
    workflow: object
    head: str
    cancelled: bool
    attempt: object
    updated_at: object

    @property
    def settled(self) -> bool:
        """A rerun changes both fields, so jobs read under them stay true."""
        return isinstance(self.attempt, int) and isinstance(self.updated_at, str)


def _base_run(run: Mapping[str, Any]) -> _BaseRun:
    run_id = run.get("id")
    if isinstance(run_id, bool) or not isinstance(run_id, int):
        raise GitHubAdapterError("workflow run has no numeric id")
    head = run.get("head_sha")
    if not isinstance(head, str):
        raise GitHubAdapterError("workflow run has no head sha")
    return _BaseRun(
        run_id,
        run.get("workflow_id"),
        head,
        run.get("conclusion") == "cancelled",
        run.get("run_attempt"),
        run.get("updated_at"),
    )


def run_gh(argv: Sequence[str], timeout: float) -> GhResult:
    process = subprocess.Popen(
        list(argv),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )
    try:
        stdout, stderr = process.communicate(timeout=timeout)
    except BaseException:
        _kill_group(process)
        raise
    finally:
        watchdog.beat()
    return GhResult(process.returncode, _text(stdout), _text(stderr))


def _text(output: bytes) -> str:
    return output.decode("utf-8", errors="replace")


def _kill_group(process: subprocess.Popen[bytes]) -> None:
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    try:
        process.communicate(timeout=GH_DRAIN_SECONDS)
    except subprocess.TimeoutExpired:
        # A process that left the group with setsid still holds the pipes.
        for pipe in (process.stdout, process.stderr):
            if pipe is not None:
                pipe.close()
        process.wait()


def git_patch_id(diff: str, timeout: float) -> str:
    """`git patch-id --verbatim` of diff: stable, and whitespace counts, since
    indentation can change what the code does. It needs no repository."""
    try:
        completed = subprocess.run(
            ["git", "patch-id", "--verbatim"],
            input=diff,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise GitHubAdapterError(f"git patch-id timed out after {exc.timeout:g}s") from exc
    except OSError as exc:
        raise GitHubAdapterError(f"git could not run: {type(exc).__name__}") from exc
    fields = completed.stdout.split()
    if completed.returncode != 0 or not fields or _SHA.fullmatch(fields[0]) is None:
        raise GitHubAdapterError(f"git patch-id exited {completed.returncode} with no id")
    return fields[0]


# The second is GitHub moving a stacked PR whose parent branch was deleted.
BASE_CHANGE_EVENTS = ("base_ref_changed", "automatic_base_change_succeeded")


class GitHubReviewActions:
    # repo -> the logins whose issues this Factory takes, on a shared repo. An issue it files
    # there is assigned to one of them.
    issue_takers: Mapping[str, frozenset[str]] = {}

    def __init__(
        self,
        runner: Runner = run_gh,
        *,
        timeout_seconds: float = TIMEOUT_SECONDS,
        cleared_variables: Sequence[str] = (),
        cache_ttl: str | None = None,
        may_merge: bool = True,
    ):
        self.runner = runner
        self.may_merge = may_merge
        self.timeout_seconds = timeout_seconds
        names = (*TOKEN_VARIABLES, *cleared_variables)
        unique = tuple(dict.fromkeys(names))
        self.gh = (
            "env",
            *(part for name in unique for part in ("-u", name)),
            "gh",
        )
        self.cache_ttl = cache_ttl
        self.login: str | None = None
        self.warning_sink: Callable[[str], None] | None = None
        # Raises when a pull request's body, just read, says it is another Factory's.
        self.check_owner: Callable[[str, object], None] = lambda repo, body: None
        self._contradictions_logged: set[tuple[str, str, int | str]] = set()
        self._completed_run_annotations: dict[tuple[str, int], tuple[str, ...]] = {}
        self._base_run_pages: dict[str, tuple[str | None, tuple[_BaseRun, ...]]] = {}
        self._base_run_jobs: dict[tuple[str, str], dict[_BaseRun, tuple[dict[str, Any], ...]]] = {}
        self._memo_lock = threading.Lock()

    def set_state(self, ticket: TrackedTicket, state: str) -> None:
        if state not in STATES:
            raise GitHubAdapterError(f"unknown state {state!r}")
        if ticket.factory.tickets == "linear" or ticket.repo.lower() == AUT0_REPO:
            return
        issue = f"{_repo_path(ticket.repo)}/issues/{_pr_number(ticket)}"
        wanted = f"{STATE_LABEL_PREFIX}{state}"
        current = _labels(self._pages(f"{issue}/labels?per_page=100"))
        if wanted not in current:
            self._call("-X", "POST", f"{issue}/labels", "-f", f"labels[]={wanted}")
        for name in current:
            if name != wanted and _STATE_LABEL.fullmatch(name):
                self._call("-X", "DELETE", f"{issue}/labels/{quote(name, safe='')}")

    def stable_patch_id(self, ticket: TrackedTicket, head: str) -> str:
        head = _sha(head, "head")
        repo = _repo_path(ticket.repo)
        pull = _object(self._json(f"{repo}/pulls/{_pr_number(ticket)}"))
        base = _branch(_object(pull.get("base")).get("ref"))
        diff = self._call(
            "-H",
            "Accept: application/vnd.github.diff",
            f"{repo}/compare/{quote(base, safe='/')}...{head}",
        )
        if not diff.strip():
            raise GitHubAdapterError("the PR diff is empty")
        if _BINARY_DIFF.search(diff):
            raise GitHubAdapterError("the PR diff names a binary file")
        if "\ufffd" in diff:
            raise GitHubAdapterError("the PR diff is not UTF-8")
        return git_patch_id(diff, self.timeout_seconds)

    def is_merged(self, ticket: TrackedTicket, head: str) -> bool:
        head = _sha(head, "head")
        try:
            read = self._json(f"{_repo_path(ticket.repo)}/pulls/{_pr_number(ticket)}")
        except GitHubAdapterError as exc:
            exc.retryable = _transient(exc)
            raise
        pull = _object(read)
        merged = pull.get("merged")
        if not isinstance(merged, bool):
            raise GitHubAdapterError("pull request has no boolean merged field")
        pr_head = _sha(_object(pull.get("head")).get("sha"), "pull request head")
        return merged and pr_head == head

    def _check_may_merge(self, ticket: TrackedTicket) -> None:
        """The last check before a merge write, whatever config the caller read."""
        if not self.may_merge:
            raise GitHubAdapterError(
                f"orch.yml local_finish_line_cap is ready-for-review: this Factory does not merge in {ticket.repo}"
            )

    def merge(
        self,
        ticket: TrackedTicket,
        *,
        squash: bool,
        match_head_commit: str,
    ) -> None:
        self._check_may_merge(ticket)
        if not squash:
            raise GitHubAdapterError("only squash merges are built")
        head = _sha(match_head_commit, "match_head_commit")
        endpoint = f"{_repo_path(ticket.repo)}/pulls/{_pr_number(ticket)}/merge"
        try:
            pull, _marked = self._ready_pull(ticket, head, undraft=ticket.draft is not False)
        except HeadMismatchError:
            raise
        except GitHubAdapterError as exc:
            # Nothing merged; the mark-ready read or write did not land.
            exc.retryable = not _refusal(exc)
            raise
        try:
            title, message = self._squash_text(ticket, pull)
        except GitHubAdapterError as exc:
            exc.retryable = _transient(exc)
            raise
        try:
            result = _object(
                self._json(
                    "-X",
                    "PUT",
                    endpoint,
                    "-f",
                    "merge_method=squash",
                    "-f",
                    f"sha={head}",
                    "-f",
                    f"commit_title={title}",
                    "-f",
                    f"commit_message={message}",
                )
            )
        except GitHubAdapterError as exc:
            status = _status(exc)
            if status == 409:
                raise HeadMismatchError(
                    f"PR head is not {head}: {exc.safe_detail}"
                ) from exc
            exc.retryable = status == 405 or _transient(exc)
            raise
        if result.get("merged") is not True:
            raise GitHubAdapterError(f"squash merge of {head} was not confirmed")

    def _squash_text(self, ticket: TrackedTicket, pull: Mapping[str, Any]) -> tuple[str, str]:
        """The squash commit's title and body, fit for a branch that may be public.

        Text that matches a secret pattern is replaced, not held: the PR shows it
        already, and only the copy on the base branch can still be prevented."""
        number = _pr_number(ticket)
        suffix = f" (#{number})"
        source = ticket.source_issue
        neutral = f"{source}: merge{suffix}" if source and SOURCE.fullmatch(source) else f"Merge PR{suffix}"
        raw = pull.get("title")
        # GitHub's own titles are shorter than this bound.
        title = _cut(raw if isinstance(raw, str) else "", 4 * TITLE_LIMIT)[0]
        title = _without_ci_skip(" ".join(_plain(title).split()))
        if (name := _secret_in(title)) is not None:
            self._warn_withheld(ticket, "title", name)
            title = ""
        subject = title.removesuffix(suffix)[: TITLE_LIMIT - len(suffix)].rstrip()
        return (f"{subject}{suffix}" if subject else neutral), self._squash_message(ticket)

    def _warn_withheld(self, ticket: TrackedTicket, part: str, pattern: str) -> None:
        if self.warning_sink is not None:
            self.warning_sink(
                f"{ticket.repo}#{ticket.ticket_id}: squash {part} replaced: it matches {pattern}"
            )

    def _squash_message(self, ticket: TrackedTicket) -> str:
        """The commit messages, cut before they are cleaned (the cost grows faster
        than the length) and scanned after, as they will be published."""
        endpoint = f"{_repo_path(ticket.repo)}/pulls/{_pr_number(ticket)}/commits?per_page=100"
        parts: list[str] = []
        credits: dict[str, None] = {}
        room, shortened = SQUASH_MESSAGE_LIMIT, False
        for page in self._pages(endpoint, use_cache=False):
            if not isinstance(page, list):
                raise GitHubAdapterError("commit page is not a list")
            for item in page:
                message = _object(_object(item).get("commit")).get("message")
                if not isinstance(message, str):
                    raise GitHubAdapterError("pull request commit has no message")
                kept, rest = _cut(message, room)
                shortened = shortened or len(kept) < len(message)
                room = max(0, room - len(kept) - len("* \n\n"))
                if cleaned := _without_ci_skip(_plain(kept)):
                    parts.append(self._withhold(ticket, f"* {cleaned}", "* A commit message is"))
                credits |= dict.fromkeys(_credits(rest))
        if shortened:
            parts.append("[shortened]")
            trailers = [self._withhold(ticket, line, "") for line in list(credits)[:SQUASH_CREDITS]]
            parts.append("\n".join(filter(None, trailers)))
        return self._withhold(ticket, "\n\n".join(parts).rstrip(), "The commit messages are")

    def _withhold(self, ticket: TrackedTicket, text: str, instead: str) -> str:
        name = _secret_in(text)
        if name is None:
            return text
        self._warn_withheld(ticket, "message", name)
        return f"{instead} left out for matching the {name} secret pattern." if instead else ""

    def fast_forward(
        self,
        ticket: TrackedTicket,
        *,
        branch: str,
        head: str,
    ) -> None:
        self._check_may_merge(ticket)
        head = _sha(head, "head")
        endpoint = f"{_repo_path(ticket.repo)}/git/refs/heads/{_branch(branch)}"
        try:
            ref = _object(
                self._json(
                    "-X",
                    "PATCH",
                    endpoint,
                    "-f",
                    f"sha={head}",
                    "-F",
                    "force=false",
                )
            )
        except GitHubAdapterError as exc:
            if _status(exc) == 422 and "fast forward" in str(exc).lower():
                raise NotFastForwardError(
                    f"{head} is not a fast-forward of {branch}: {exc.safe_detail}"
                ) from exc
            raise
        moved = _ref_sha(ref, branch)
        if moved != head:
            raise GitHubAdapterError(f"{branch} moved to {moved}, not {head}")

    def branch_tip(self, ticket: TrackedTicket, branch: str) -> str:
        return self._branch_tip(_repo_path(ticket.repo), _branch(branch), use_cache=True)

    def _branch_tip(self, repo_path: str, branch: str, *, use_cache: bool) -> str:
        endpoint = f"{repo_path}/git/ref/heads/{branch}"
        return _ref_sha(_object(self._json(endpoint, use_cache=use_cache)), branch)

    def commits_ahead(self, ticket: TrackedTicket, *, base: str, head: str) -> int:
        base = quote(_branch(base), safe="/")
        compare = f"{_repo_path(ticket.repo)}/compare/{base}...{_sha(head, 'head')}"
        ahead = _object(self._json(compare)).get("ahead_by")
        if type(ahead) is not int:
            raise GitHubAdapterError("the compare response has no ahead_by count")
        return ahead

    def protected_base_wait(self, ticket: TrackedTicket, *, base: str, head: str) -> str | None:
        from lib.protected_base import blocker

        def read(path: str) -> object:
            return self._json(f"{_repo_path(ticket.repo)}/{path}", use_cache=False)

        return blocker(read, _branch(base), _sha(head, "candidate"), ticket.factory.ci_required_checks)

    def base_moved(self, ticket: TrackedTicket, *, base: str, head: str) -> bool:
        base = quote(_branch(base), safe="/")
        endpoint = f"{_repo_path(ticket.repo)}/compare/{base}...{_sha(head, 'head')}?per_page=1"
        compare = _object(self._json(endpoint, use_cache=False))
        tip = _sha(_object(compare.get("base_commit")).get("sha"), "base tip")
        return _sha(_object(compare.get("merge_base_commit")).get("sha"), "merge base") != tip

    def reopen(self, ticket: TrackedTicket) -> None:
        self._call(
            "-X",
            "PATCH",
            f"{_repo_path(ticket.repo)}/pulls/{_pr_number(ticket)}",
            "-f",
            "state=open",
        )

    def set_pull_base(self, ticket: TrackedTicket, base: str) -> None:
        if not _github_branch(base):
            raise GitHubAdapterError(f"branch {base!r} is not a branch name git accepts")
        endpoint = f"{_repo_path(ticket.repo)}/pulls/{_pr_number(ticket)}"
        if _object(_object(self._json(endpoint)).get("base")).get("ref") == base:
            return
        patched = _object(self._json("-X", "PATCH", endpoint, "-f", f"base={base}"))
        moved = _object(patched.get("base")).get("ref")
        if moved != base:
            raise GitHubAdapterError(f"PR base moved to {moved!r}, not {base}")

    def close_pull(self, ticket: TrackedTicket) -> None:
        endpoint = f"{_repo_path(ticket.repo)}/pulls/{_pr_number(ticket)}"
        pull = _object(self._json(endpoint))
        if pull.get("merged") is True:
            raise AlreadyMergedError(f"PR #{_pr_number(ticket)} is merged; it cannot be closed")
        if pull.get("state") == "closed":
            return
        self.check_owner(ticket.repo, pull.get("body"))
        closed = _object(self._json("-X", "PATCH", endpoint, "-f", "state=closed"))
        if closed.get("state") != "closed":
            raise GitHubAdapterError(f"close of PR #{_pr_number(ticket)} was not confirmed")

    def handoff(self, ticket: TrackedTicket, head: str) -> str | None:
        self._mark_ready(ticket, head)
        return None

    def reopen_linear(self, ticket: TrackedTicket) -> str | None:
        del ticket
        return None

    def _mark_ready(self, ticket: TrackedTicket, head: str) -> bool:
        return self._ready_pull(ticket, head)[1]

    def _ready_pull(
        self, ticket: TrackedTicket, head: str, *, undraft: bool = True
    ) -> tuple[dict[str, Any], bool]:
        """Mark the PR ready if it is a draft. The pull as read, and True when
        this call confirmed it ready. With undraft False a draft raises: it
        became one after the ticket's read.

        Every error raised before GitHub's response confirms isDraft=false
        has write_confirmed=False: nothing this call sent is known to have
        landed, and a retry re-reads the pull first.
        """
        try:
            head = _sha(head, "head")
            pull = _object(
                self._json(f"{_repo_path(ticket.repo)}/pulls/{_pr_number(ticket)}")
            )
            current = _sha(_object(pull.get("head")).get("sha"), "pull request head")
            if current != head:
                raise HeadMismatchError(f"PR head is {current}, not {head}")
            if pull.get("merged") is True:
                raise AlreadyMergedError("cannot hand off a merged pull request")
            self.check_owner(ticket.repo, pull.get("body"))
            if pull.get("state") != "open":
                raise GitHubAdapterError(
                    "cannot hand off a pull request that is not open"
                )
            if pull.get("draft") is not True:
                return pull, False
            if not undraft:
                raise GitHubAdapterError("the pull request became a draft before the merge")
            node_id = pull.get("node_id")
            if not isinstance(node_id, str) or _NODE_ID.fullmatch(node_id) is None:
                raise GitHubAdapterError("pull request has no valid node_id")
            response = _object(
                self._json(
                    "-X",
                    "POST",
                    "graphql",
                    "-f",
                    f"query={MARK_READY_QUERY}",
                    "-f",
                    f"id={node_id}",
                    "-f",
                    f"owner={ticket.repo.partition('/')[0]}",
                )
            )
            if response.get("errors"):
                raise GitHubAdapterError(
                    "markPullRequestReadyForReview returned errors",
                    safe_detail=(
                        "markPullRequestReadyForReview returned errors "
                        + _graphql_detail(json.dumps(response))
                    ).rstrip(),
                )
            ready = _object(
                _object(
                    _object(response.get("data")).get("markPullRequestReadyForReview")
                ).get("pullRequest")
            )
            if ready.get("isDraft") is not False:
                raise GitHubAdapterError("GitHub did not confirm the PR is ready")
        except GitHubAdapterError as exc:
            exc.write_confirmed = False
            raise
        if ready.get("headRefOid") != head:
            raise HeadMismatchError(
                f"PR was marked ready at {ready.get('headRefOid')!r}, not {head}"
            )
        return pull, True

    def await_approver(
        self,
        ticket: TrackedTicket,
        head: str,
        approver: str,
    ) -> None:
        head = _sha(head, "head")
        if _APPROVER.fullmatch(approver) is None:
            raise GitHubAdapterError(f"approver {approver!r} is not a name")
        issue = f"{_repo_path(ticket.repo)}/issues/{_pr_number(ticket)}"
        body = (
            f"Preview for {approver}: head {head}. Waiting for {approver}'s "
            "ok on this exact SHA, or a decline."
        )
        self._call("-X", "POST", f"{issue}/comments", "-f", f"body={body}")

    def set_title(self, ticket: TrackedTicket, title: str) -> None:
        """The REST write `gh pr edit --title` makes (issue #115)."""
        if not title or len(title) > TITLE_LIMIT:
            raise GitHubAdapterError(f"a PR title is 1 to {TITLE_LIMIT} characters")
        self._call(
            "-X",
            "PATCH",
            f"{_repo_path(ticket.repo)}/pulls/{_pr_number(ticket)}",
            "-f",
            f"title={title}",
        )

    def file_issue(
        self,
        ticket: TrackedTicket,
        title: str,
        body: str,
        labels: tuple[str, ...],
        marker: str,
        since: float,
    ) -> int:
        return self.file_repo_issue(ticket.repo, title, body, labels, marker, since)

    def ensure_label(self, repo: str, label: str) -> None:
        endpoint = f"{_repo_path(repo)}/labels"
        try:
            self._call(f"{endpoint}/{quote(label, safe='')}", use_cache=False)
        except GitHubAdapterError as exc:
            if exc.http_status != 404:
                raise
        else:
            return
        try:
            self._call("-X", "POST", endpoint, "-f", f"name={label}")
        except GitHubAdapterError as exc:
            if exc.http_status != 422 or "already_exists" not in str(exc):
                raise

    def file_repo_issue(
        self,
        repo: str,
        title: str,
        body: str,
        labels: tuple[str, ...],
        marker: str,
        since: float,
        *,
        before_post: Callable[[], None] | None = None,
    ) -> int:
        """The marked issue, posting it first when there is none. before_post
        runs between the marker search and the POST and may raise to stop it."""
        found = self.marked_issues(repo, marker, since)
        if found:
            return found[0]
        if before_post is not None:
            before_post()
        args = ["-X", "POST", _repo_path(repo) + "/issues", "-f", f"title={title}", "-f", f"body={body}"]
        seen: set[str] = set()
        for label in labels:
            key = label.casefold()
            if label and key not in seen:
                seen.add(key)
                if is_followup_title(title):
                    self.ensure_label(repo, label)
                args.extend(("-f", f"labels[]={label}"))
        if takers := self.issue_takers.get(repo.lower()):
            own = self._login()
            args.extend(("-f", f"assignees[]={own if own.lower() in takers else min(takers)}"))
        return _issue_number(_object(self._json(*args)).get("number"))

    def marked_issues(self, repo: str, marker: str, since: float) -> tuple[int, ...]:
        """This login's issues (not PRs) carrying marker, lowest number first."""
        after = datetime.fromtimestamp(since - 3600, tz=timezone.utc)
        listing = f"{_repo_path(repo)}/issues?state=all&since={after:%Y-%m-%dT%H:%M:%SZ}&per_page=100"
        found: set[int] = set()
        for page in self._pages(listing, use_cache=False):
            if not isinstance(page, list):
                raise GitHubAdapterError("issue page is not a list")
            for item in page:
                raw = _object(item)
                body_text = raw.get("body")
                if (
                    isinstance(body_text, str)
                    and has_marker(body_text, marker)
                    and "pull_request" not in raw
                    and _object(raw.get("user")).get("login") == self._login()
                ):
                    found.add(_issue_number(raw.get("number")))
        return tuple(sorted(found))

    def close_issue(
        self,
        repo: str,
        number: int,
        comment: str | None,
        *,
        completed: bool = False,
        body: str | None = None,
    ) -> None:
        if body is not None and len(body) > ISSUE_BODY_LIMIT:
            raise ValueError(f"issue body exceeds GitHub's {ISSUE_BODY_LIMIT}-character limit")
        if comment is not None:
            self.post_issue_comment(repo, number, comment)
        reason = ("-f", "state_reason=completed") if completed else ()
        body_arg = ("-f", f"body={body}") if body is not None else ()
        path = f"{_repo_path(repo)}/issues/{_issue_number(number)}"
        self._call("-X", "PATCH", path, "-f", "state=closed", *reason, *body_arg)

    def remove_issue_label(self, repo: str, number: int, label: str) -> None:
        try:
            self._call(
                "-X",
                "DELETE",
                f"{_repo_path(repo)}/issues/{_issue_number(number)}/labels/{quote(label, safe='')}",
            )
        except GitHubAdapterError as exc:
            if _status(exc) != 404:
                raise

    def issue_state(self, repo: str, number: int) -> str:
        state = _object(self._json(f"{_repo_path(repo)}/issues/{_issue_number(number)}")).get("state")
        if not isinstance(state, str):
            raise GitHubAdapterError("issue state is not readable")
        return state

    def comment_once(self, ticket: TrackedTicket, body: str, marker: str) -> None:
        self._comment_once(ticket.repo, _pr_number(ticket), body, marker)

    def comment_on_issue_once(
        self, ticket: TrackedTicket, number: int, body: str, marker: str
    ) -> None:
        self._comment_once(ticket.repo, str(_issue_number(number)), body, marker)

    def issue_labels(self, ticket: TrackedTicket, number: int) -> tuple[str, ...]:
        endpoint = f"{_repo_path(ticket.repo)}/issues/{_issue_number(number)}/labels?per_page=100"
        return tuple(sorted(dict.fromkeys(_labels(self._pages(endpoint, use_cache=False)))))

    def open_issue_labels(self, ticket: TrackedTicket, number: int) -> tuple[str, ...] | None:
        issue_number = _issue_number(number)
        raw = _object(self._json(f"{_repo_path(ticket.repo)}/issues/{issue_number}"))
        if raw.get("state") != "open":
            return None
        body = raw.get("body")
        if isinstance(body, str) and has_auto_close_body_marker(
            body, ticket.repo, issue_number
        ):
            return None
        return tuple(sorted(_labels([raw.get("labels")])))

    def read_followup_issue(self, repo: str, number: int) -> FollowupIssueSnapshot:
        raw = _object(
            self._json(f"{_repo_path(repo)}/issues/{_issue_number(number)}", use_cache=False)
        )
        resolved_number = _issue_number(raw.get("number"))
        state = raw.get("state")
        if not isinstance(state, str):
            raise GitHubAdapterError("issue state is not readable")
        title = raw.get("title")
        if not isinstance(title, str):
            raise GitHubAdapterError("issue title is not readable")
        if "body" not in raw:
            raise GitHubAdapterError("issue body is missing")
        raw_body = raw["body"]
        if raw_body is not None and not isinstance(raw_body, str):
            raise GitHubAdapterError("issue body is not readable")
        if "comments" not in raw:
            raise GitHubAdapterError("issue comment count is missing")
        comment_count = raw["comments"]
        if isinstance(comment_count, bool) or not isinstance(comment_count, int) or comment_count < 0:
            raise GitHubAdapterError("issue comment count is not readable")
        labels = tuple(_labels([raw.get("labels")]))
        created_at = _created_at(raw.get("created_at"))
        author, author_type = _optional_user(raw.get("user"))
        closed_by, closed_by_type = _optional_user(raw.get("closed_by"))
        resolved_repo = repo
        repository_url = raw.get("repository_url")
        prefix = "https://api.github.com/repos/"
        if isinstance(repository_url, str) and repository_url.startswith(prefix):
            candidate_repo = repository_url.removeprefix(prefix).strip("/")
            if candidate_repo:
                resolved_repo = candidate_repo
        return FollowupIssueSnapshot(
            repo=resolved_repo,
            number=resolved_number,
            state=state,
            is_pull_request="pull_request" in raw,
            title=title,
            body="" if raw_body is None else raw_body,
            labels=labels,
            created_at=created_at,
            author=author,
            author_type=author_type,
            comment_count=comment_count,
            closed_by=closed_by,
            closed_by_type=closed_by_type,
            assignees=tuple(
                str(_object(entry).get("login") or "") for entry in raw.get("assignees") or ()
            ),
        )

    def list_followup_comments(
        self, repo: str, number: int
    ) -> tuple[FollowupIssueComment, ...]:
        endpoint = f"{_repo_path(repo)}/issues/{_issue_number(number)}/comments?per_page=100"
        comments: list[FollowupIssueComment] = []
        seen: set[int] = set()
        for page in self._pages(endpoint, use_cache=False):
            if not isinstance(page, list):
                raise GitHubAdapterError("comment page is not a list")
            for item in page:
                comment = _followup_comment(item)
                comment_id = int(comment.id)
                if comment_id in seen:
                    raise GitHubAdapterError(f"comment {comment.id} is listed twice")
                seen.add(comment_id)
                comments.append(comment)
        return tuple(sorted(comments, key=lambda item: (item.created_at, int(item.id))))

    def _list_open_tickets_once(self, repo: str) -> tuple[dict[int, OpenTicketRef], bool]:
        endpoint = f"{_repo_path(repo)}/issues?state=open&per_page=100"
        pages = self._pages(endpoint, use_cache=False)
        by_number: dict[int, OpenTicketRef] = {}
        for page in pages:
            if not isinstance(page, list):
                raise GitHubAdapterError("issue page is not a list")
            for item in page:
                raw = _object(item)
                issue_num = _issue_number(raw.get("number"))
                state = raw.get("state")
                if state is not None and (not isinstance(state, str) or state.lower() != "open"):
                    raise GitHubAdapterError(f"open issue #{issue_num} has non-open state")
                if "body" not in raw:
                    raise GitHubAdapterError("issue body is missing")
                raw_body = raw["body"]
                if raw_body is not None and not isinstance(raw_body, str):
                    raise GitHubAdapterError("issue body is not readable")
                body = "" if raw_body is None else raw_body
                if issue_num in by_number:
                    raise GitHubAdapterError(f"open issue #{issue_num} is listed twice")
                by_number[issue_num] = OpenTicketRef(github_ref(repo, issue_num), body)
        multi_or_full = len(pages) > 1 or any(len(page) >= 100 for page in pages)
        return by_number, multi_or_full

    def list_open_tickets(self, repo: str) -> tuple[OpenTicketRef, ...]:
        first, multi_or_full = self._list_open_tickets_once(repo)
        if multi_or_full:
            second, _ = self._list_open_tickets_once(repo)
            if first != second:
                raise GitHubAdapterError("open issues changed during pagination")
        return tuple(first[num] for num in sorted(first))

    def _comment_once(self, repo: str, number: str, body: str, marker: str) -> None:
        issue = int(_number(number))
        if not self.issue_has_marker(repo, issue, marker):
            self.post_issue_comment(repo, issue, body)

    def issue_has_marker(self, repo: str, number: int, marker: str) -> bool:
        return any(
            has_marker(comment.body, marker)
            and comment.author.casefold() == self._login().casefold()
            for comment in self.list_comments(repo, str(_issue_number(number)))
        )

    def post_issue_comment(self, repo: str, number: int, body: str) -> None:
        self._call(
            "-X", "POST", f"{_repo_path(repo)}/issues/{_issue_number(number)}/comments",
            "-f", f"body={body}",
        )

    def post_issue_comment_once(self, repo: str, number: int, body: str, marker: str) -> str:
        """The id of this login's comment carrying marker, posting body first when there is none."""
        for comment in self.list_comments(repo, str(_issue_number(number))):
            if (
                has_marker(comment.body, marker)
                and comment.author.casefold() == self._login().casefold()
            ):
                return comment.id
        posted = _object(
            self._json(
                "-X", "POST", f"{_repo_path(repo)}/issues/{_issue_number(number)}/comments",
                "-f", f"body={body}",
            )
        )
        return str(posted["id"])

    def _login(self) -> str:
        if self.login is None:
            login = _object(self._json("user")).get("login")
            if not isinstance(login, str) or _LOGIN.fullmatch(login) is None:
                raise GitHubAdapterError("gh user has no valid login")
            self.login = login
        return self.login

    def list_comments(self, repo: str, number: str) -> tuple[Comment, ...]:
        """Every issue comment, all pages, ordered by (created_at, int id)."""
        endpoint = (
            f"{_repo_path(repo)}/issues/{_number(number)}/comments?per_page=100"
        )
        comments: list[Comment] = []
        seen: set[int] = set()
        for page in self._pages(endpoint):
            if not isinstance(page, list):
                raise GitHubAdapterError("comment page is not a list")
            for item in page:
                comment = _comment(item)
                if int(comment.id) in seen:
                    raise GitHubAdapterError(f"comment {comment.id} is listed twice")
                seen.add(int(comment.id))
                comments.append(comment)
        return tuple(sorted(comments, key=lambda item: (item.created_at, int(item.id))))

    def list_reviews(self, repo: str, number: str) -> tuple[PullReview, ...]:
        """Every submitted PR review, all pages, ordered by (submitted_at, int id)."""
        endpoint = f"{_repo_path(repo)}/pulls/{_number(number)}/reviews?per_page=100"
        reviews: list[PullReview] = []
        for page in self._pages(endpoint):
            if not isinstance(page, list):
                raise GitHubAdapterError("review page is not a list")
            reviews.extend(review for item in page if (review := _review(item)) is not None)
        return tuple(sorted(reviews, key=lambda item: (item.submitted_at, int(item.id))))

    def pull_states(self, repo: str, numbers: Sequence[str]) -> dict[str, str]:
        """Each observed number's PR state: OPEN, CLOSED or MERGED. A number
        missing from the result was not observed, never assumed open. A failed
        batch raises PartialPullStates after every other batch is read."""
        states: dict[str, str] = {}
        failure: GitHubAdapterError | None = None
        for chunk in _pull_chunks(numbers):
            try:
                pulls, broken = self.pull_batch(repo, chunk, "state")
            except GitHubAdapterError as exc:
                failure = failure or exc
                continue
            for number in chunk:
                pull = pulls.get(f"p{number}")
                if f"p{number}" not in broken and isinstance(pull, dict):
                    state = pull.get("state")
                    if isinstance(state, str):
                        states[number] = state
        if failure is not None:
            raise PartialPullStates(failure, states)
        return states

    def pull_batch(
        self, repo: str, numbers: Sequence[str], fields: str
    ) -> tuple[dict[str, Any], set[str]]:
        """One aliased query (alias pN) for at most PULL_BATCH_SIZE
        numbers. Returns the repository object and the aliases with errors;
        raises when the query failed as a whole."""
        numbers = [_number(number) for number in numbers]
        owner, _, name = _repo_path(repo).removeprefix("repos/").partition("/")
        aliases = " ".join(
            f"p{number}: pullRequest(number: {number}) {{ ...pull }}" for number in numbers
        )
        query = (
            "query($owner: String!, $name: String!) { repository(owner: $owner, name: $name) "
            f"{{ {aliases} }} }} fragment pull on PullRequest {{ {fields} }}"
        )
        document = _object(
            self._json(
                "-X", "POST", "graphql",
                "-f", f"query={query}",
                "-f", f"owner={owner}",
                "-f", f"name={name}",
                partial_graphql=True,
            )
        )
        pulls = _object(document.get("data")).get("repository")
        broken = _error_aliases(document)
        if not isinstance(pulls, dict) or None in broken:
            raise GitHubAdapterError("pull request batch query failed")
        return pulls, {alias for alias in broken if alias is not None}

    def pull_labels(self, repo: str, number: str) -> tuple[str, ...]:
        """The PR's labels, all pages (issue #86 hold label)."""
        endpoint = f"{_repo_path(repo)}/issues/{_number(number)}/labels?per_page=100"
        return tuple(sorted(_labels(self._pages(endpoint))))

    def pull_head(self, repo: str, number: str) -> str:
        pull = _object(self._json(f"{_repo_path(repo)}/pulls/{_number(number)}"))
        return _sha(_object(pull.get("head")).get("sha"), "pull request head")

    def pull_files(self, repo: str, number: str, listed_count: object) -> tuple[str, ...]:
        """Every path the PR's diff against base touches, all pages, with a
        rename's old path too (issue #86 hold paths). listed_count is the PR's
        own changed_files; a list that disagrees with it is refused. GitHub
        lists at most 3000 files; a PR at that limit is refused rather than
        read short."""
        files, paths = self._pull_file_paths(repo, number, use_cache=True)
        if files >= PULL_FILES_LIMIT:
            raise PullFilesDisagree("pull request lists 3000 or more files")
        if type(listed_count) is int and files != listed_count:
            raise PullFilesDisagree(
                "pull request file list disagrees with its changed_files",
                safe_detail=f"pull request lists {files} files but reports {listed_count} changed",
            )
        return paths

    def merged_pull_files(
        self, repo: str, number: str, head: str, observed_count: int | None
    ) -> tuple[str, ...]:
        pull = _object(self._json(f"{_repo_path(repo)}/pulls/{_number(number)}", use_cache=False))
        if pull.get("merged") is not True or _object(pull.get("head")).get("sha") != head:
            raise GitHubAdapterError("merged pull request at the recorded head was not confirmed")
        count = pull.get("changed_files")
        if type(count) is not int or count < 0 or (observed_count is not None and count != observed_count):
            raise GitHubAdapterError("merged pull request file count was not confirmed")
        files, paths = self._pull_file_paths(repo, number, use_cache=False)
        if files != count:
            raise GitHubAdapterError("merged pull request file list is incomplete")
        return paths

    def _pull_file_paths(self, repo: str, number: str, *, use_cache: bool) -> tuple[int, tuple[str, ...]]:
        endpoint = f"{_repo_path(repo)}/pulls/{_number(number)}/files?per_page=100"
        paths: set[str] = set()
        previous_paths: set[str] = set()
        for page in self._pages(endpoint, use_cache=use_cache):
            if not isinstance(page, list):
                raise GitHubAdapterError("pull request files page is not a list")
            for item in page:
                raw = _object(item)
                name = raw.get("filename")
                if not isinstance(name, str) or not name or name in paths:
                    raise GitHubAdapterError("pull request file has a missing or repeated filename")
                paths.add(name)
                previous = raw.get("previous_filename")
                if previous is not None or raw.get("status") == "renamed":
                    if not isinstance(previous, str) or not previous:
                        raise GitHubAdapterError("pull request file has no previous_filename")
                    previous_paths.add(previous)
        return len(paths), tuple(sorted(paths | previous_paths))

    def label_events(self, repo: str, number: str) -> tuple[LabelEvent, ...]:
        """The PR's labeled and unlabeled events, all pages (issue #86)."""
        endpoint = f"{_repo_path(repo)}/issues/{_number(number)}/events?per_page=100"
        events: list[LabelEvent] = []
        for page in self._pages(endpoint):
            if not isinstance(page, list):
                raise GitHubAdapterError("issue events page is not a list")
            for item in page:
                raw = _object(item)
                action = raw.get("event")
                if action not in ("labeled", "unlabeled"):
                    continue
                name = _object(raw.get("label")).get("name")
                actor = _object(raw.get("actor")).get("login")
                if not isinstance(name, str) or not name:
                    raise GitHubAdapterError("label event has no label name")
                if not isinstance(actor, str) or _LOGIN.fullmatch(actor) is None:
                    raise GitHubAdapterError("label event has no valid actor login")
                events.append(
                    LabelEvent(
                        id=str(_comment_id(raw.get("id"))),
                        action=str(action),
                        label=name,
                        actor=actor,
                        created_at=_created_at(raw.get("created_at")),
                    )
                )
        return tuple(events)

    def draft_events(self, repo: str, number: str) -> tuple[DraftEvent, ...]:
        """The PR's convert_to_draft and ready_for_review events, all pages. A PR
        opened as a draft has none."""
        endpoint = f"{_repo_path(repo)}/issues/{_number(number)}/events?per_page=100"
        events: list[DraftEvent] = []
        for page in self._pages(endpoint):
            if not isinstance(page, list):
                raise GitHubAdapterError("issue events page is not a list")
            for raw in map(_object, page):
                if raw.get("event") not in ("convert_to_draft", "ready_for_review"):
                    continue
                if raw.get("actor") is None:
                    continue  # A deleted account.
                actor = _object(raw["actor"]).get("login")
                if not isinstance(actor, str) or _LOGIN.fullmatch(actor) is None:
                    raise GitHubAdapterError("draft event has no valid actor login")
                events.append(
                    DraftEvent(
                        id=str(_comment_id(raw.get("id"))),
                        actor=actor,
                        drafted=raw["event"] == "convert_to_draft",
                        created_at=_created_at(raw.get("created_at")),
                    )
                )
        return tuple(events)

    def only_ran_into(self, repo: str, number: str, head: str, base: str) -> bool:
        """Whether every workflow run at head can only have tested a merge into
        base: the PR never changed its base, and no run names a PR into another.
        A green from before a retarget is still listed at the same head."""
        for page in self._pages(f"{_repo_path(repo)}/issues/{_number(number)}/events?per_page=100"):
            if not isinstance(page, list):
                raise GitHubAdapterError("issue events page is not a list")
            if any(_object(raw).get("event") in BASE_CHANGE_EVENTS for raw in page):
                return False
        for page in self._pages(f"{_repo_path(repo)}/actions/runs?head_sha={head}&per_page=100"):
            runs = _object(page).get("workflow_runs")
            if not isinstance(runs, list):
                raise GitHubAdapterError("workflow-runs response malformed")
            for run in map(_object, runs):
                pulls = run.get("pull_requests") or []
                if not isinstance(pulls, list):
                    raise GitHubAdapterError("workflow-runs response malformed")
                if any(_object(_object(pull).get("base")).get("ref") != base for pull in pulls):
                    return False
        return True

    def base_workflow_commits(
        self, repo: str, branch: str, paths: Sequence[str]
    ) -> tuple[tuple[str, float], ...]:
        # The commits API path filter takes no glob, so each glob is read by
        # its literal directory, and one with none by the whole branch.
        commits: dict[str, float] = {}
        for prefix in dict.fromkeys(map(_literal_prefix, paths)):
            path = f"&path={quote(prefix, safe='/')}" if prefix else ""
            page = self._json(
                f"{_repo_path(repo)}/commits?sha={quote(_branch(branch), safe='/')}"
                f"{path}&per_page=1"
            )
            if not isinstance(page, list):
                raise GitHubAdapterError("commits page is not a list")
            for commit in map(_object, page):
                committer = _object(_object(commit.get("commit")).get("committer"))
                commits[_sha(commit.get("sha"), "commit")] = _created_at(committer.get("date"))
        return tuple(commits.items())

    def contains_commit(self, repo: str, head: str, commit: str) -> bool:
        compare = _object(
            self._json(
                f"{_repo_path(repo)}/compare/{_sha(commit, 'commit')}...{_sha(head, 'head')}"
            )
        )
        return compare.get("status") in ("ahead", "identical")

    def committed_at(self, repo: str, sha: str) -> float:
        commit = _object(self._json(f"{_repo_path(repo)}/commits/{_sha(sha, 'commit')}"))
        committer = _object(_object(commit.get("commit")).get("committer"))
        return _created_at(committer.get("date"))

    def run_created_at(self, repo: str, run_id: str) -> float:
        run = _object(self._json(f"{_repo_path(repo)}/actions/runs/{run_id}"))
        return _created_at(run.get("created_at"))

    def ci_status(
        self,
        repo: str,
        head: str,
        *,
        required_checks: Sequence[str] = (),
        facts: CheckFacts | None = None,
        pull: PullHead | None = None,
        settle: bool = False,
    ) -> CIResult:
        """Check runs and commit statuses on head.

        success needs at least one check run that concluded success, or a
        success combined status, and nothing failing or pending. All
        neutral or skipped is pending. Nothing reported at all is pending
        with reported=False (#255). A short read is pending with
        observation_complete=False: runs or commit statuses received that
        do not match total_count on every page, or status pages that
        disagree on state or repeat a context in any letter case.

        A short read is pending even when a run in view failed: a rerun on
        an unread page may supersede that failure, so pending is the safe
        answer, at the cost of one poll.

        A run is pending only with no conclusion; a conclusion decides it
        even when status is not completed (#720).

        When a check run in a check suite on head failed, workflow-run
        metadata is read for head so earlier failed workflow_dispatch runs
        superseded by a later run (by run number) in the same workflow file
        and check name, and non-PR (workflow_dispatch, schedule) runs
        outside required_checks, do not red-gate the PR (#1579). A run is
        matched to its workflow run by check suite. checks keeps every
        latest attempt so the board sees each completion; a discarded run's
        row has gates=False. A short workflow-runs read is pending with
        every row ungated.

        facts on head replace the check-runs and status reads. A run in
        facts that concluded in CHECK_FAILED, even a superseded attempt,
        falls back to those reads because GitHub's rollup can omit runs
        from issues, issue_comment and dynamic events.

        settle is for a read a merge acts on. It always reads the workflow
        runs. Only this PR's own runs then clear CI: a pull_request or push
        run on pull's branch, or another run there of a check required_checks
        names. Other apps' checks and commit statuses count as before. What
        those runs have not told yet is listed in unsettled.
        """
        head = _sha(head, "head")
        if facts is None or facts.head != head or any(
            run.get("conclusion") in CHECK_FAILED for run in facts.runs
        ):
            facts = self._read_check_facts(repo, head)
            if facts is None:
                return CIResult("pending", observation_complete=False)
        if not facts.runs and not facts.combined["total_count"]:
            return CIResult("pending", reported=False)
        return self._judge(
            repo, head, list(facts.runs), facts.combined, required_checks, pull=pull, settle=settle
        )

    def _read_check_facts(self, repo: str, head: str) -> CheckFacts | None:
        commit = f"{_repo_path(repo)}/commits/{head}"
        runs: list[dict[str, Any]] = []
        counted: set[int] = set()
        for page in self._pages(f"{commit}/check-runs?per_page=100"):
            listed = _object(page).get("check_runs")
            if not isinstance(listed, list):
                raise GitHubAdapterError("check-runs page has no check_runs list")
            counted.add(_count(_object(page).get("total_count"), "check-runs"))
            runs.extend(_object(item) for item in listed)
        statuses: list[dict[str, Any]] = []
        status_counted: set[int] = set()
        states: set[object] = set()
        for page in self._pages(f"{commit}/status?per_page=100"):
            listed = _object(page).get("statuses")
            if not isinstance(listed, list):
                raise GitHubAdapterError("combined status page has no statuses list")
            total = _count(_object(page).get("total_count"), "combined status")
            state = _object(page).get("state")
            if total and state not in _CONTEXT_STATES:
                raise GitHubAdapterError(f"combined status is {state!r}")
            status_counted.add(total)
            states.add(state)
            for item in map(_object, listed):
                if not isinstance(item.get("context"), str):
                    raise GitHubAdapterError("combined status entry has no context")
                statuses.append(item)
        contexts = {status["context"].casefold() for status in statuses}
        if (
            counted != {len(runs)}
            or status_counted != {len(statuses)}
            or len(states) != 1
            or len(contexts) != len(statuses)
        ):
            return None
        combined = {"total_count": len(statuses), "state": states.pop(), "statuses": statuses}
        return CheckFacts(head, tuple(runs), combined)

    def _judge(
        self,
        repo: str,
        head: str,
        runs: list[dict[str, Any]],
        combined: dict[str, Any],
        required_checks: Sequence[str],
        *,
        pull: PullHead | None = None,
        settle: bool = False,
    ) -> CIResult:
        from lib.evidence.ci import classify_failure

        runs = _latest_attempts(runs)
        keep = [True] * len(runs)
        has_failed_suite = any(
            run.get("conclusion") in CHECK_FAILED and _check_suite_id(run) is not None
            for run in runs
        )
        has_required_suite = bool(required_checks) and any(
            _matches_required(str(run.get("name")), required_checks)
            and (_check_suite_id(run) is not None or _actions_run_id(run) is not None)
            for run in runs
        )
        workflow_read: _WorkflowRunsRead | None = None
        read_workflows = settle or has_failed_suite or has_required_suite
        if read_workflows:
            workflow_read = self._head_workflow_runs(repo, head)
            if workflow_read.short_read:
                return CIResult(
                    "pending",
                    checks=tuple(_check_row(run, gates=False) for run in runs),
                    observation_complete=False,
                    workflow_runs_error=workflow_read.error,
                    unsettled=(WORKFLOW_RUNS_UNREAD,) if settle else (),
                )
            if (has_failed_suite or settle) and workflow_read.runs:
                keep = _filter_non_pr_runs(runs, workflow_read.runs, required_checks, pull)
        workflow_map = workflow_read.runs if workflow_read is not None else None
        workflow_runs_error = workflow_read.error if workflow_read is not None else None
        metas = [_workflow_run_of(run, workflow_map or {}) for run in runs]
        unsettled: tuple[str, ...] = ()
        if settle and workflow_read is not None:
            if workflow_map is None:
                unsettled = (
                    ACTIONS_READ_MISSING if workflow_read.forbidden else WORKFLOW_RUNS_UNREAD,
                )
            else:
                keep = [
                    gate and _may_clear(run, meta, required_checks)
                    for run, meta, gate in zip(runs, metas, keep, strict=True)
                ]
                unsettled = _unsettled_runs(runs, metas, workflow_map, pull, required_checks)
        unread_workflows = read_workflows and workflow_map is None
        checks = tuple(
            _check_row(
                run,
                gate,
                run_status=_workflow_run_status(
                    run, meta, unread=unread_workflows, required_checks=required_checks
                ),
                own_run=settle and _proves(meta, pull),
            )
            for run, meta, gate in zip(runs, metas, keep, strict=True)
        )
        statuses = _status_rows(combined)
        failed: list[FailedCheck] = []
        pending: list[str] = []
        passed = False
        for run in compress(runs, keep):
            name = str(run.get("name"))
            status = run.get("status")
            conclusion = run.get("conclusion")
            if conclusion is None and status != "completed":
                pending.append(name)
                continue
            if status != "completed":
                self._warn_contradiction(repo, head, run, name, status, conclusion)
            if conclusion in CHECK_FAILED:
                cause, signal = classify_failure(conclusion, self._failure_texts(repo, run))
                failed.append(_failed_check(name, run.get("details_url"), cause, signal))
            elif conclusion == "success":
                passed = True
            elif conclusion not in _CHECK_NOT_RUN:
                raise GitHubAdapterError(f"check run {name} concluded {conclusion!r}")
        if combined["total_count"]:
            state = combined.get("state")
            if state in ("failure", "error"):
                cause, signal = classify_failure(state, ())
                failed.append(FailedCheck("commit status", cause=cause, signal=signal))
            elif state == "pending":
                pending.extend(_pending_contexts(combined) or ["commit status"])
            elif state == "success":
                passed = True
            else:
                raise GitHubAdapterError(f"combined status is {state!r}")
        if settle:
            unsettled += _not_this_pr(runs, metas, keep, required_checks, passed, pull)
        if failed:
            return CIResult(
                "failure",
                "failed: " + ", ".join(check.name for check in failed),
                failed=tuple(failed),
                pending=tuple(pending),
                checks=checks,
                statuses=statuses,
                workflow_runs_error=workflow_runs_error,
                unsettled=unsettled,
            )
        return CIResult(
            "success" if passed and not pending else "pending",
            pending=tuple(pending),
            checks=checks,
            statuses=statuses,
            workflow_runs_error=workflow_runs_error,
            unsettled=unsettled,
        )

    def _failure_texts(self, repo: str, run: dict[str, Any]) -> list[str]:
        output = run.get("output")
        output = output if isinstance(output, dict) else {}
        texts = [text for text in (output.get("title"), output.get("summary")) if isinstance(text, str)]
        run_id = run.get("id")
        count = output.get("annotations_count")
        if isinstance(run_id, bool) or not isinstance(run_id, int):
            return texts
        if isinstance(count, bool) or not isinstance(count, int) or count <= 0:
            return texts
        key = (repo.lower(), run_id)
        with self._memo_lock:
            annotations = self._completed_run_annotations.get(key)
        if annotations is None:
            annotations = self._read_failure_annotations(repo, run_id)
            if annotations is None:
                return texts
            if run.get("status") == "completed":
                with self._memo_lock:
                    if len(self._completed_run_annotations) >= ANNOTATION_MEMO:
                        del self._completed_run_annotations[next(iter(self._completed_run_annotations))]
                    self._completed_run_annotations[key] = annotations
        return [*texts, *annotations]

    def own_run_to_come(self, repo: str, head: str, pull: PullHead) -> bool:
        """Whether this PR has a workflow run under way at head, for a head whose
        deciding checks are not listed yet. An own run that failed or waits for
        approval is a no."""
        runs = self._head_workflow_runs(repo, head).runs
        if runs is None:
            return False
        own = [run for run in runs.values() if _proves(run, pull)]
        if any(run.status == "waiting" or run.conclusion in CHECK_FAILED for run in own):
            return False
        return any(run.conclusion is None and run.status in _RUN_TO_COME for run in own)

    def _head_workflow_runs(self, repo: str, head: str) -> _WorkflowRunsRead:
        """Workflow-run metadata for head by run id, fail-closed on adapter/shape errors (#1579)."""
        try:
            pages = self._pages(f"{_repo_path(repo)}/actions/runs?head_sha={head}&per_page=100")
        except GitHubAdapterError as exc:
            return _WorkflowRunsRead(
                runs=None,
                error=_workflow_runs_error(exc),
                forbidden=exc.http_status == 403 and not exc.rate_limited,
            )
        raw_runs: list[dict[str, Any]] = []
        counted: set[int] = set()
        for page in pages:
            if not isinstance(page, dict):
                return _WorkflowRunsRead(runs=None, error="workflow-runs response malformed")
            listed = page.get("workflow_runs")
            if not isinstance(listed, list) or not all(isinstance(item, dict) for item in listed):
                return _WorkflowRunsRead(runs=None, error="workflow-runs response malformed")
            try:
                counted.add(_count(page.get("total_count"), "workflow-runs"))
            except GitHubAdapterError:
                return _WorkflowRunsRead(runs=None, error="workflow-runs response malformed")
            raw_runs.extend(listed)
        if counted != {len(raw_runs)}:
            return _WorkflowRunsRead(
                runs=None, short_read=True, error="workflow-runs response incomplete"
            )
        result: dict[int, _WorkflowRunMeta] = {}
        for item in raw_runs:
            run_id = _int(item.get("id"))
            suite_id = _int(item.get("check_suite_id"))
            event = item.get("event")
            if run_id is None or not isinstance(event, str):
                return _WorkflowRunsRead(runs=None, error="workflow-runs response malformed")
            if run_id in result:
                return _WorkflowRunsRead(
                    runs=None, short_read=True, error="workflow-runs response incomplete"
                )
            item_head = item.get("head_sha")
            if isinstance(item_head, str) and item_head and item_head.lower() != head.lower():
                continue
            run_number = _int(item.get("run_number"))
            path = item.get("path")
            workflow_id = item.get("workflow_id")
            if isinstance(path, str) and path:
                workflow: str | None = path
            elif isinstance(workflow_id, int) and not isinstance(workflow_id, bool):
                workflow = f"workflow-id:{workflow_id}"
            else:
                workflow = None
            status = item.get("status")
            conclusion = item.get("conclusion")
            branch = item.get("head_branch")
            owner = item.get("head_repository")
            full_name = owner.get("full_name") if isinstance(owner, dict) else None
            result[run_id] = _WorkflowRunMeta(
                run_id=run_id,
                suite_id=suite_id,
                run_number=-1 if run_number is None else run_number,
                event=event,
                workflow=workflow,
                status=status if isinstance(status, str) and status else None,
                conclusion=conclusion if isinstance(conclusion, str) and conclusion else None,
                at_head=isinstance(item_head, str) and item_head.lower() == head.lower(),
                branch=branch if isinstance(branch, str) else None,
                repo=full_name if isinstance(full_name, str) else None,
            )
        return _WorkflowRunsRead(runs=result)

    def _read_failure_annotations(self, repo: str, run_id: int) -> tuple[str, ...] | None:
        try:
            pages = self._pages(f"{_repo_path(repo)}/check-runs/{run_id}/annotations?per_page=100")
        except GitHubAdapterError:
            return None
        if not all(isinstance(page, list) for page in pages):
            return None
        return tuple(
            text
            for page in pages
            for item in page
            if isinstance(item, dict) and item.get("annotation_level") == "failure"
            for text in (item.get("title"), item.get("message"))
            if isinstance(text, str) and text
        )

    def _warn_contradiction(
        self, repo: str, head: str, run: dict[str, Any], name: str, status: Any, conclusion: Any
    ) -> None:
        run_id = run.get("id")
        key = (repo, head, run_id if isinstance(run_id, int) else name)
        sink = self.warning_sink
        if sink is None:
            return
        with self._memo_lock:
            if key in self._contradictions_logged:
                return
            self._contradictions_logged.add(key)
        sink(
            f"check run {name} reports status={status} with conclusion={conclusion}; using the conclusion"
        )

    def failed_run_logs(self, repo: str, run_id: str) -> dict[str, str]:
        if not run_id.isdigit():
            raise GitHubAdapterError("Actions run id is not a number")
        _repo_path(repo)
        text = self._gh(
            ("run", "view", run_id, "--repo", repo, "--log-failed"), route="gh run view --log-failed"
        )
        logs: dict[str, list[str]] = {}
        for line in text.splitlines():
            job, _, rest = line.partition("\t")
            _, _, entry = rest.partition("\t")
            logs.setdefault(job, []).append(entry)
        return {job: "\n".join(lines) for job, lines in logs.items()}

    def run_jobs(self, repo: str, run_id: str) -> tuple[RunJob, ...]:
        """The jobs of the run's latest attempt, one page of 100."""
        if not run_id.isdigit():
            raise GitHubAdapterError("Actions run id is not a number")
        page = _object(self._json(f"{_repo_path(repo)}/actions/runs/{run_id}/jobs?per_page=100"))
        jobs = page.get("jobs")
        if not isinstance(jobs, list):
            raise GitHubAdapterError("run jobs page has no jobs list")
        return tuple(_run_job(_object(job)) for job in jobs)

    def list_runners(self, repo: str) -> tuple[PoolRunner, ...]:
        page = _object(
            self._json(
                "--include", f"{_repo_path(repo)}/actions/runners?per_page=100", cache_ttl="60s"
            )
        )
        runners = page.get("runners")
        if not isinstance(runners, list):
            raise GitHubAdapterError("runners page has no runners list")
        return tuple(_pool_runner(_object(runner)) for runner in runners)

    def job_log(self, repo: str, job_id: str) -> str:
        """gh 2.97+ exits 1 on a body with escape sequences unless allowed,
        and pytest's output is coloured."""
        if not job_id.isdigit():
            raise GitHubAdapterError("Actions job id is not a number")
        return self._call(
            f"{_repo_path(repo)}/actions/jobs/{job_id}/logs", "--allow-escape-sequences"
        )

    def base_checks(self, repo: str, branch: str) -> dict[str, BaseCheck]:
        """Each check's latest result on branch, from its completed push runs.

        The poller asks every cycle, and the answer changes only when a run
        completes. So each page of runs is a conditional read, which GitHub does
        not bill when it answers 304, and a finished run's jobs are kept until
        the run's attempt or updated_at changes.
        """
        path = _repo_path(repo)
        runs_by_workflow: dict[object, list[_BaseRun]] = {}
        for number in range(1, BASE_RUN_PAGES + 1):
            runs = self._base_runs(
                f"{path}/actions/runs?branch={quote(_branch(branch), safe='')}"
                f"&event=push&status=completed&per_page=100&page={number}"
            )
            for run in runs:
                runs_by_workflow.setdefault(run.workflow, []).append(run)
            if len(runs) < 100:
                break
        read: list[_BaseRun] = []
        for workflow_runs in runs_by_workflow.values():
            for run in sorted(workflow_runs, key=lambda run: run.run_id, reverse=True):
                read.append(run)
                if not run.cancelled:
                    break
        held = self._base_run_jobs.get((path.lower(), branch), {})
        kept: dict[_BaseRun, tuple[dict[str, Any], ...]] = {}
        checks: dict[str, BaseCheck] = {}
        inventories: dict[object, set[str]] = {}
        for run in sorted(read, key=lambda run: run.run_id, reverse=True):
            jobs = held.get(run)
            if jobs is None:
                jobs = tuple(map(_object, self._run_jobs(f"{path}/actions/runs/{run.run_id}/jobs")))
            if run.settled and jobs and all(isinstance(job.get("conclusion"), str) for job in jobs):
                kept[run] = tuple({key: job.get(key) for key in ("id", "name", "conclusion")} for job in jobs)
            inventory = inventories.get(run.workflow) or {str(job.get("name")) for job in jobs}
            inventories[run.workflow] = inventory
            for job in jobs:
                job_id, name, conclusion = job.get("id"), str(job.get("name")), job.get("conclusion")
                if isinstance(job_id, bool) or not isinstance(job_id, int):
                    raise GitHubAdapterError("run job has no numeric id")
                if run.cancelled and conclusion == "cancelled" or inventory and name not in inventory:
                    continue
                checks.setdefault(
                    name,
                    BaseCheck(
                        name,
                        conclusion if isinstance(conclusion, str) else None,
                        str(run.run_id),
                        str(job_id),
                        run.head,
                    ),
                )
        self._hold(self._base_run_jobs, (path.lower(), branch), kept)
        return checks

    def _base_runs(self, endpoint: str) -> tuple[_BaseRun, ...]:
        def parse(document: object) -> tuple[_BaseRun, ...]:
            listed = _object(document).get("workflow_runs")
            if not isinstance(listed, list):
                raise GitHubAdapterError("workflow runs page has no workflow_runs list")
            return tuple(_base_run(_object(run)) for run in listed)

        etag, runs = self._read_unless_unchanged(endpoint, self._base_run_pages.get(endpoint), parse)
        self._hold(self._base_run_pages, endpoint, (etag, runs))
        return runs

    def _read_unless_unchanged(
        self, endpoint: str, held: tuple[str | None, _Parsed] | None, parse: Callable[[object], _Parsed]
    ) -> tuple[str | None, _Parsed]:
        """endpoint's (ETag, parsed answer), or held when GitHub answers its ETag with 304.

        GitHub does not bill a 304. Any other failure is raised, never answered from held.
        """
        args = ["api", "--include", endpoint]
        if held is not None and held[0] is not None:
            args[2:2] = ["-H", f"If-None-Match: {held[0]}"]
        result: list[GhResult] = []
        try:
            text = self._gh(args, route=f"gh api {_route((endpoint,))}", seen=result.append)
        except GitHubAdapterError:
            if held is not None and result and _included_status(result[0].stdout) == 304:
                return held
            raise
        try:
            document = json.loads(text)
        except json.JSONDecodeError as exc:
            raise GitHubAdapterError(f"gh returned malformed JSON: {exc}") from exc
        return _included_etag(result[0].stdout), parse(document)

    def _hold(self, memo: dict[Any, Any], key: object, value: object) -> None:
        """Keep value as the newest entry, dropping the oldest past BASE_READ_MEMO."""
        with self._memo_lock:
            memo.pop(key, None)
            memo[key] = value
            if len(memo) > BASE_READ_MEMO:
                del memo[next(iter(memo))]

    def _run_jobs(self, endpoint: str) -> list[object]:
        jobs: list[object] = []
        number = 1
        while True:
            page = _object(self._json(f"{endpoint}?filter=latest&per_page=100&page={number}"))
            listed = page.get("jobs")
            if not isinstance(listed, list):
                raise GitHubAdapterError("run jobs page has no jobs list")
            jobs.extend(listed)
            if len(listed) < 100:
                return jobs
            number += 1

    def proof_workflow(self, repo: str, run_id: str) -> tuple[int, str]:
        if not isinstance(run_id, str) or not re.fullmatch(r"[0-9]+", run_id):
            raise GitHubAdapterError("Actions run id is not a number")
        try:
            raw = self._json(f"{_repo_path(repo)}/actions/runs/{run_id}")
        except GitHubAdapterError as exc:
            exc.retryable = _transient(exc) or exc.rate_limited
            raise
        run = _object(raw)
        workflow_id = _int(run.get("workflow_id"))
        if workflow_id is None:
            raise GitHubAdapterError("workflow run has no numeric workflow id")
        path = run.get("path")
        if not isinstance(path, str) or not re.fullmatch(r"\.github/workflows/[^/\\\r\n]+\.ya?ml", path):
            raise GitHubAdapterError("workflow run has no valid workflow path")
        return workflow_id, path

    def dispatch_workflow(self, repo: str, workflow_id: int, branch: str, head: str) -> DispatchOutcome:
        """GitHub resolves the branch again at dispatch, so callers must verify
        the run's head even after 'requested'. An 'ambiguous' POST may have
        landed and must not be repeated.
        """
        path = _repo_path(repo)
        branch = _branch(branch)
        if branch.startswith("refs/") or _SHA.fullmatch(branch.lower()):
            raise GitHubAdapterError("dispatch requires a plain branch name")
        _sha(head, "head")
        if _int(workflow_id) is None:
            raise GitHubAdapterError("Actions workflow id is not a number")

        try:
            raw_ref = self._json(f"{path}/git/ref/heads/{branch}", use_cache=False)
        except GitHubAdapterError as exc:
            if exc.http_status == 404:
                return "moved"
            exc.write_confirmed = False
            exc.retryable = _transient(exc) or exc.rate_limited
            raise
        try:
            tip = _ref_sha(_object(raw_ref), branch)
        except GitHubAdapterError as exc:
            exc.write_confirmed = False
            raise
        if tip != head:
            return "moved"

        endpoint = f"{path}/actions/workflows/{workflow_id}/dispatches"
        try:
            self._call("-X", "POST", endpoint, "-f", f"ref={branch}")
        except GitHubAdapterError as exc:
            if _transient(exc) or exc.rate_limited:
                return "ambiguous"
            raise
        return "requested"

    def rerun_failed_jobs(self, repo: str, run_ids: Sequence[str]) -> RerunOutcome:
        return self._rerun(repo, run_ids, "rerun-failed-jobs")

    def rerun_workflow_runs(self, repo: str, run_ids: Sequence[str]) -> RerunOutcome:
        return self._rerun(repo, run_ids, "rerun")

    def _rerun(self, repo: str, run_ids: Sequence[str], verb: str) -> RerunOutcome:
        if not all(run_id.isdigit() for run_id in run_ids):
            raise GitHubAdapterError("Actions run id is not a number")
        if not all(self._run_completed(repo, run_id) for run_id in run_ids):
            return "running"
        requested = False
        for run_id in run_ids:
            try:
                self._call("-X", "POST", f"{_repo_path(repo)}/actions/runs/{run_id}/{verb}")
            except GitHubAdapterError as exc:
                already = exc.http_status == 403 and "already running" in (
                    exc.api_message or ""
                ).lower()
                if not already and self._run_completed(repo, run_id):
                    raise
            else:
                requested = True
        return "requested" if requested else "running"

    def _run_completed(self, repo: str, run_id: str) -> bool:
        endpoint = f"{_repo_path(repo)}/actions/runs/{run_id}"
        try:
            text = self._gh(("api", "--include", endpoint), route=f"gh api {_route((endpoint,))}")
            run = _object(json.loads(text))
        except json.JSONDecodeError:
            return False
        except GitHubAdapterError as exc:
            if _transient(exc) or exc.rate_limited:
                return False
            raise
        return run.get("status") == "completed"

    def _call(
        self,
        *args: str,
        cache_ttl: str | None = None,
        partial_graphql: bool = False,
        use_cache: bool = True,
    ) -> str:
        """One gh api call; a secret in a title, body or message it writes is
        masked. cache_ttl caches this call even when it is a
        GraphQL query (gh caches POSTs to graphql too), so pass it only for
        a read. partial_graphql returns GraphQL data that came back with
        errors (gh exits 1 then); the caller checks the errors."""
        argv = ["api"]
        if cache_ttl is not None:
            argv.extend(("--cache", cache_ttl))
        elif use_cache and self.cache_ttl is not None and _is_read(args):
            argv.extend(("--cache", self.cache_ttl))
        argv.extend(mask_fields(args))
        return self._gh(argv, route=f"gh api {_route(args)}", partial_graphql=partial_graphql)

    def _gh(
        self,
        args: Sequence[str],
        *,
        route: str,
        partial_graphql: bool = False,
        seen: Callable[[GhResult], None] | None = None,
    ) -> str:
        """seen gets the raw result, headers and all, before a failure is raised."""
        try:
            result = self.runner([*self.gh, *args], self.timeout_seconds)
        except subprocess.TimeoutExpired as exc:
            # The runner may use its own timeout (the poller runs writes at
            # 60 s), so report the one the timed-out call actually had.
            raise GitHubAdapterError(
                f"gh api timed out after {exc.timeout:g}s",
                safe_detail=f"{route} timed out after {exc.timeout:g}s",
            ) from exc
        except OSError as exc:
            raise GitHubAdapterError(
                f"gh could not run: {type(exc).__name__}",
                safe_detail=f"{route} could not run: {type(exc).__name__}",
            ) from exc
        if seen is not None:
            seen(result)
        if result.returncode != 0 and partial_graphql and _has_graphql_data(result.stdout):
            return result.stdout
        included = "--include" in args or "-i" in args
        body = _without_headers(result.stdout) if included else result.stdout
        if result.returncode != 0:
            detail = " ".join(f"{result.stderr} {body}".split())[:500]
            safe = f"{route} exited {result.returncode}"
            found = _HTTP_STATUS.search(result.stderr)
            status = int(found.group(1)) if found is not None else None
            if status is None and included:
                status = _included_status(result.stdout)
            if status is not None:
                safe += f" (HTTP {status})"
            graphql = _graphql_detail(body)
            if graphql:
                safe += f" {graphql}"
            raise GitHubAdapterError(
                f"gh exited {result.returncode}: {detail or 'no output'}",
                safe_detail=safe,
                http_status=status,
                api_message=_api_message(body),
                rate_limited=rate_limited(status, result.stdout, result.stderr),
                stderr_summary=_stderr_summary(result.stderr),
            )
        return body

    def _json(
        self,
        *args: str,
        cache_ttl: str | None = None,
        partial_graphql: bool = False,
        use_cache: bool = True,
    ) -> object:
        text = self._call(
            *args,
            cache_ttl=cache_ttl,
            partial_graphql=partial_graphql,
            use_cache=use_cache,
        )
        try:
            return json.loads(text)
        except json.JSONDecodeError as exc:
            raise GitHubAdapterError(
                f"gh returned malformed JSON: {exc}",
                safe_detail=f"gh api {_route(args)} returned malformed JSON",
            ) from exc

    def _pages(self, endpoint: str, *, use_cache: bool = True) -> list[object]:
        """gh api --paginate prints one JSON document per page, back to back."""
        text = self._call("--paginate", endpoint, use_cache=use_cache)
        decoder = json.JSONDecoder()
        pages: list[object] = []
        index = 0
        while True:
            while index < len(text) and text[index].isspace():
                index += 1
            if index == len(text):
                break
            try:
                page, index = decoder.raw_decode(text, index)
            except json.JSONDecodeError as exc:
                raise GitHubAdapterError(f"gh returned malformed JSON: {exc}") from exc
            pages.append(page)
        if not pages:
            raise GitHubAdapterError("gh returned no JSON")
        return pages


class LinearReviewActions(GitHubReviewActions):
    """GitHub PR actions plus the one explicitly enabled Linear ship write."""

    def __init__(
        self,
        *,
        move_ready_for_review: bool,
        linear_ready: Callable[[TrackedTicket], None],
        linear_reopen: Callable[[TrackedTicket], None],
        fresh_ticket: Callable[[TicketRef], TrackedTicket | None] | None = None,
        runner: Runner = run_gh,
        timeout_seconds: float = TIMEOUT_SECONDS,
        cleared_variables: Sequence[str] = (),
        cache_ttl: str | None = None,
    ):
        super().__init__(
            runner=runner,
            timeout_seconds=timeout_seconds,
            cleared_variables=cleared_variables,
            cache_ttl=cache_ttl,
        )
        self.move_ready_for_review = move_ready_for_review
        self.linear_ready = linear_ready
        self.linear_reopen = linear_reopen
        self.fresh_ticket = fresh_ticket

    def set_state(self, ticket: TrackedTicket, state: str) -> None:
        del ticket, state

    def merge(
        self,
        ticket: TrackedTicket,
        *,
        squash: bool,
        match_head_commit: str,
    ) -> None:
        del ticket, squash, match_head_commit
        raise GitHubAdapterError("Linear tickets can only use handoff")

    def fast_forward(
        self,
        ticket: TrackedTicket,
        *,
        branch: str,
        head: str,
    ) -> None:
        del ticket, branch, head
        raise GitHubAdapterError("Linear tickets can only use handoff")

    def handoff(self, ticket: TrackedTicket, head: str) -> str | None:
        if self.fresh_ticket is not None:
            try:
                fresh = self.fresh_ticket(
                    TicketRef(
                        repo=ticket.repo,
                        ticket_id=ticket.ticket_id,
                        tracker="linear",
                    )
                )
            except RetryableStateError as exc:
                raise RetryableShipError(str(exc)) from None
            if fresh is None:
                error = GitHubAdapterError("linked Linear ticket is unavailable")
                error.write_confirmed = False
                raise error
            if fresh.pr_number != ticket.pr_number:
                error = GitHubAdapterError("linked pull request changed before handoff")
                error.write_confirmed = False
                raise error
            mismatch = _base_mismatch(fresh)
            if mismatch is not None:
                raise RetryableShipError(mismatch)
            ticket = fresh
        if (
            self.move_ready_for_review
            and ticket.linear_state_phase not in LINEAR_STATE_PHASES
        ):
            error = GitHubAdapterError("Linear issue state is unavailable")
            error.write_confirmed = False
            raise error
        marked = self._mark_ready(ticket, head)
        if (
            self.move_ready_for_review
            and ticket.linear_state_phase == "no-ready-state"
        ):
            return LINEAR_NO_READY_STATE_NOTE
        if self.move_ready_for_review and ticket.linear_state_phase in (
            "before-review",
            "rework",
        ):
            try:
                self.linear_ready(ticket)
            except ForeignTicketError:
                raise
            except RetryableStateError as exc:
                error = GitHubAdapterError(
                    "Linear handoff update was not confirmed: "
                    f"{type(exc).__name__}"
                )
                error.write_confirmed = marked
                raise error from None
        return None

    def reopen_linear(self, ticket: TrackedTicket) -> str | None:
        if not self.move_ready_for_review:
            return None
        if ticket.linear_reopen_state_id is None:
            return LINEAR_NOT_REOPENED_NOTE
        self.linear_reopen(ticket)
        return None


@dataclass(frozen=True)
class CheckFacts:
    head: str
    runs: tuple[dict[str, Any], ...]
    combined: dict[str, Any]


def _rollup_run(node: Mapping[str, Any]) -> dict[str, Any] | None:
    suite = node.get("checkSuite") or {}
    run_id = _int(node.get("databaseId"))
    suite_id = _int(suite.get("databaseId"))
    app_id = _int((suite.get("app") or {}).get("databaseId"))
    if run_id is None or suite_id is None or app_id is None:
        return None
    annotations = node.get("annotations")
    annotations_count = _int(annotations.get("totalCount")) if isinstance(annotations, Mapping) else None
    if annotations_count is None or annotations_count < 0:
        return None
    status = str(node.get("status")).lower()
    conclusion = node.get("conclusion")
    if conclusion is not None:
        conclusion = str(conclusion).lower()
    if status not in _CHECK_STATUSES or conclusion not in _CHECK_CONCLUSIONS:
        return None
    return {
        "id": run_id,
        "name": node["name"],
        "status": status,
        "conclusion": conclusion,
        "started_at": node.get("startedAt"),
        "completed_at": node.get("completedAt"),
        "details_url": node.get("detailsUrl"),
        "output": {
            "title": node.get("title"),
            "summary": node.get("summary"),
            "annotations_count": annotations_count,
        },
        "app": {"id": app_id},
        "check_suite": {"id": suite_id},
    }


def check_facts_from_rollup(head: str, commit: Mapping[str, Any]) -> CheckFacts | None:
    if commit.get("oid") != head or "statusCheckRollup" not in commit:
        return None
    rollup = commit["statusCheckRollup"]
    if rollup is None:
        return CheckFacts(head, (), {"total_count": 0, "state": "pending", "statuses": []})
    contexts = rollup.get("contexts") or {}
    nodes = contexts.get("nodes")
    if (contexts.get("pageInfo") or {}).get("hasNextPage") is not False:
        return None
    if not isinstance(nodes, list) or len(nodes) != _int(contexts.get("totalCount")):
        return None

    runs = []
    statuses = []
    for node in nodes:
        if not isinstance(node, dict):
            return None
        if node.get("__typename") == "CheckRun":
            run = _rollup_run(node)
            if run is None:
                return None
            runs.append(run)
        elif node.get("__typename") == "StatusContext":
            state = str(node.get("state")).lower()
            if state not in _CONTEXT_STATES:
                return None
            statuses.append({"context": node["context"], "state": state, "created_at": node["createdAt"]})
        else:
            return None

    runs.sort(key=lambda run: run["id"], reverse=True)
    states = {status["state"] for status in statuses}
    if states & {"failure", "error"}:
        combined_state = "failure"
    elif not states or "pending" in states:
        combined_state = "pending"
    else:
        combined_state = "success"
    combined = {"total_count": len(statuses), "state": combined_state, "statuses": statuses}
    return CheckFacts(head, tuple(runs), combined)


_NON_PR_EVENTS = frozenset({"workflow_dispatch", "schedule"})
_PR_EVENTS = frozenset({"pull_request", "pull_request_target", "push"})
_BRANCH_EVENTS = _PR_EVENTS | _NON_PR_EVENTS | {"merge_group", "workflow_run"}
_ACTIONS_APP_ID = 15368
WORKFLOW_RUNS_UNREAD = "workflow runs (unread)"


@dataclass(frozen=True)
class PullHead:
    """The branch a PR's own runs are on. None is unknown and matches any."""

    branch: str | None = None
    repo: str | None = None


@dataclass(frozen=True)
class _WorkflowRunsRead:
    runs: dict[int, _WorkflowRunMeta] | None
    short_read: bool = False
    error: str | None = None
    forbidden: bool = False


def _workflow_runs_error(exc: GitHubAdapterError) -> str:
    if exc.http_status is not None and exc.api_message:
        return f"workflow-runs read failed (HTTP {exc.http_status}: {exc.api_message})"
    if exc.http_status is not None:
        return f"workflow-runs read failed (HTTP {exc.http_status})"
    if exc.safe_detail:
        return f"workflow-runs read failed ({exc.safe_detail})"
    return f"workflow-runs read failed ({type(exc).__name__})"


@dataclass(frozen=True)
class _WorkflowRunMeta:
    run_id: int
    run_number: int
    event: str
    workflow: str | None
    status: str | None = None
    conclusion: str | None = None
    suite_id: int | None = None
    at_head: bool = False
    branch: str | None = None
    repo: str | None = None


def _elsewhere(meta: _WorkflowRunMeta, pull: PullHead | None) -> bool:
    """The run is another branch's, on the same commit."""
    if pull is None or meta.event not in _BRANCH_EVENTS:
        return False
    return (None not in (meta.branch, pull.branch) and meta.branch != pull.branch) or (
        meta.repo is not None and pull.repo is not None and meta.repo.lower() != pull.repo.lower()
    )


def _is_own(meta: _WorkflowRunMeta, pull: PullHead | None) -> bool:
    return meta.event in _PR_EVENTS and not _elsewhere(meta, pull)


def _proves(meta: _WorkflowRunMeta | None, pull: PullHead | None) -> bool:
    """Known to be this PR's run at the head read; an unknown is a no, and so
    is pull_request_target, which checks out the base by default."""
    return (
        meta is not None
        and pull is not None
        and None not in (meta.branch, meta.repo, pull.branch, pull.repo)
        and meta.at_head
        and meta.event != "pull_request_target"
        and _is_own(meta, pull)
    )


def _workflow_run_of(
    run: Mapping[str, Any], workflow_runs: Mapping[int, _WorkflowRunMeta]
) -> _WorkflowRunMeta | None:
    """The workflow run a check is in, by the run id its link names. Another
    app's check can link to a run too, but is in a suite of its own."""
    linked = _actions_run_id(run)
    suite = _check_suite_id(run)
    if linked is not None:
        meta = workflow_runs.get(int(linked))
        return meta if meta is None or suite is None or suite == meta.suite_id else None
    if suite is None:
        return None
    return next((meta for meta in workflow_runs.values() if meta.suite_id == suite), None)


def _from_actions(run: Mapping[str, Any]) -> bool:
    app = run.get("app")
    if isinstance(app, dict) and ("id" in app or "slug" in app):
        return app.get("id") == _ACTIONS_APP_ID or app.get("slug") == "github-actions"
    return _actions_run_id(run) is not None


def _may_clear(
    run: Mapping[str, Any], meta: _WorkflowRunMeta | None, required_checks: Sequence[str]
) -> bool:
    """Whether a check may count in a merge read. Only a success can be turned away."""
    if run.get("conclusion") != "success":
        return True
    if meta is None:
        return not _from_actions(run)
    return meta.event in _PR_EVENTS or _matches_required(str(run.get("name")), required_checks)


def _unsettled_runs(
    runs: Sequence[Mapping[str, Any]],
    metas: Sequence[_WorkflowRunMeta | None],
    workflow_runs: Mapping[int, _WorkflowRunMeta],
    pull: PullHead | None,
    required_checks: Sequence[str],
) -> tuple[str, ...]:
    """This PR's workflow runs whose listed checks do not tell the result.

    An unfinished run with no unfinished check has jobs to come. With
    required_checks an unfinished check may be optional, and nothing tells
    which run will create a required one, so any unfinished run waits. A run that
    ended without success and lists no failed check never told why
    (startup_failure, action_required). Its own checks explain a run, never
    another run's, so a failed optional job does not block. A later run of the
    same workflow replaces an ended one if it had the same event, or if the
    ended one was cancelled. A check whose run is not listed means the list
    lags.
    """
    found = [
        f"workflow run {linked} (not listed)"
        for run in runs
        if _from_actions(run)
        and (linked := _actions_run_id(run)) is not None
        and int(linked) not in workflow_runs
    ]
    listed: dict[int, set[object]] = {}
    for run, meta in zip(runs, metas, strict=True):
        if meta is not None and _actions_run_id(run) is not None:
            listed.setdefault(meta.run_id, set()).add(run.get("conclusion"))
    own = [meta for meta in workflow_runs.values() if _is_own(meta, pull)]
    for meta in own:
        conclusions = listed.get(meta.run_id, set())
        ended = meta.status == "completed" and meta.conclusion is not None
        if not ended:
            told = None in conclusions and not required_checks
        else:
            told = (
                meta.conclusion in ("success", *_CHECK_NOT_RUN)
                or not conclusions.isdisjoint(CHECK_FAILED)
                or any(
                    later.workflow == meta.workflow is not None
                    and (later.run_number, later.run_id) > (meta.run_number, meta.run_id)
                    and later.conclusion not in _CHECK_NOT_RUN
                    and (later.event == meta.event or meta.conclusion == "cancelled")
                    for later in own
                )
            )
        if not told:
            state = meta.conclusion if ended else meta.status or "status unknown"
            needs = (
                NEEDS_APPROVAL if state in ("action_required", "waiting") else NEEDS_RERUN if ended else ""
            )
            found.append(f"{meta.workflow or f'workflow run {meta.run_id}'} ({state}){needs}")
    return tuple(dict.fromkeys(found))


def _not_this_pr(
    runs: Sequence[Mapping[str, Any]],
    metas: Sequence[_WorkflowRunMeta | None],
    keep: Sequence[bool],
    required_checks: Sequence[str],
    passed: bool,
    pull: PullHead | None,
) -> tuple[str, ...]:
    """The green checks that would have cleared CI had they been this PR's,
    and whether naming one in ci.required_checks would let it count."""
    green = [
        (str(run.get("name")), gate, meta is not None and not _elsewhere(meta, pull))
        for run, meta, gate in zip(runs, metas, keep, strict=True)
        if run.get("conclusion") == "success"
    ]
    names = [
        f"{name} (not from this PR's CI){NEEDS_NAMING if here and not required_checks else ''}"
        for glob in required_checks or (() if passed else ("*",))
        if not any(gate and fnmatchcase(name, glob) for name, gate, _ in green)
        for name, _, here in green
        if fnmatchcase(name, glob)
    ]
    return tuple(dict.fromkeys(names))


def _run_app_key(run: Mapping[str, Any]) -> str:
    app = run.get("app")
    if isinstance(app, dict):
        return str(app.get("id", app.get("slug", "")))
    return ""


def _int(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _check_suite_id(run: Mapping[str, Any]) -> int | None:
    suite = run.get("check_suite")
    return _int(suite.get("id")) if isinstance(suite, dict) else None


def _workflow_order(run: Mapping[str, Any], meta: _WorkflowRunMeta) -> tuple[int, int, int]:
    check_id = _int(run.get("id"))
    return (meta.run_number, meta.run_id, -1 if check_id is None else check_id)


def _matches_required(name: str, required_checks: Sequence[str]) -> bool:
    return any(fnmatchcase(name, glob) for glob in required_checks)


def _filter_non_pr_runs(
    runs: list[dict[str, Any]],
    workflow_runs: Mapping[int, _WorkflowRunMeta],
    required_checks: Sequence[str],
    pull: PullHead | None = None,
) -> list[bool]:
    """Which runs gate CI, one flag per run (#1579).

    A run belongs to the workflow run its link names, else to the one whose
    check suite it is in. A run on another branch than pull's never gates. Within
    the same workflow file and check name on the same head, any later
    workflow run (by run number, then id) that actually ran or is running
    supersedes earlier failed workflow_dispatch runs. Remaining
    workflow_dispatch / schedule runs do not fail (or gate) CI unless their
    check name matches required_checks. PR-triggered runs and runs whose
    workflow metadata is missing keep the existing #84 / #87 behavior.
    """
    latest_order: dict[tuple[str, str, str], tuple[int, int, int]] = {}
    metas = [_workflow_run_of(run, workflow_runs) for run in runs]
    for run, meta in zip(runs, metas, strict=True):
        if meta is None or meta.workflow is None or _elsewhere(meta, pull):
            continue
        if run.get("conclusion") in _CHECK_NOT_RUN:
            continue
        key = (_run_app_key(run), meta.workflow, str(run.get("name")))
        order = _workflow_order(run, meta)
        current = latest_order.get(key)
        if current is None or order > current:
            latest_order[key] = order

    return [
        (meta is None or not _elsewhere(meta, pull)) and _gates(run, meta, latest_order, required_checks)
        for run, meta in zip(runs, metas, strict=True)
    ]


def _gates(
    run: Mapping[str, Any],
    meta: _WorkflowRunMeta | None,
    latest_order: Mapping[tuple[str, str, str], tuple[int, int, int]],
    required_checks: Sequence[str],
) -> bool:
    if meta is None:
        return True
    name = str(run.get("name"))
    if (
        meta.event == "workflow_dispatch"
        and meta.workflow is not None
        and run.get("conclusion") in CHECK_FAILED
    ):
        newest = latest_order.get((_run_app_key(run), meta.workflow, name))
        if newest is not None and _workflow_order(run, meta) < newest:
            return False
    return meta.event not in _NON_PR_EVENTS or _matches_required(name, required_checks)


def _latest_attempts(runs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Only the latest attempt of each check (issue #84).

    A rerun at the same head adds a new check run with the same name, from
    the same app, in the same workflow run. Only such a rerun supersedes an
    earlier attempt; the latest is the one that started last (then the
    higher id). Two workflows that share a job name are distinct checks
    (#87 F1.1), and a run with no workflow identity supersedes nothing, so a
    failure there always keeps the merge gate.
    """
    latest: dict[tuple[str, str, str], dict[str, Any]] = {}
    for run in runs:
        key = (
            _run_app_key(run),
            _workflow_identity(run),
            str(run.get("name")),
        )
        current = latest.get(key)
        if current is None or _attempt_order(run) > _attempt_order(current):
            latest[key] = run
    return list(latest.values())


def _literal_prefix(pattern: str) -> str:
    cut = min((pattern.find(char) for char in "*?[" if char in pattern), default=-1)
    if cut < 0:
        return pattern.rstrip("/")
    return pattern[:cut].rpartition("/")[0]


_ACTIONS_RUN = re.compile(r"/actions/runs/([0-9]+)(?:/|$)")
_ACTIONS_JOB = re.compile(
    r"^(https://github\.com/[^/\s]+/[^/\s]+/actions/runs/([0-9]+))/job/([0-9]+)(?:[/?#]|$)"
)


def _pending_contexts(combined: dict[str, Any]) -> list[str]:
    statuses = combined.get("statuses")
    if not isinstance(statuses, list):
        return []
    return [
        str(status.get("context"))
        for status in map(_object, statuses)
        if status.get("state") == "pending"
    ]


def _status_rows(combined: dict[str, Any]) -> tuple[CheckRow, ...]:
    statuses = combined.get("statuses")
    if not isinstance(statuses, list):
        return ()
    return tuple(
        CheckRow(
            name=str(status.get("context")),
            status="completed",
            conclusion=str(status.get("state")),
            started_at=_display_time(status.get("created_at")),
        )
        for status in map(_object, statuses)
    )


def _failed_check(name: str, details: object, cause: Cause, signal: str | None) -> FailedCheck:
    match = _ACTIONS_JOB.match(details) if isinstance(details, str) else None
    if match is None:
        return FailedCheck(name, cause=cause, signal=signal)
    return FailedCheck(
        name,
        run_id=match.group(2),
        job_id=match.group(3),
        run_url=match.group(1),
        cause=cause,
        signal=signal,
    )


def _actions_run_id(run: Mapping[str, Any]) -> str | None:
    details = run.get("details_url")
    if not isinstance(details, str):
        return None
    match = _ACTIONS_RUN.search(details)
    return None if match is None else match.group(1)


def _workflow_run_status(
    run: Mapping[str, Any],
    meta: _WorkflowRunMeta | None,
    *,
    unread: bool,
    required_checks: Sequence[str],
) -> str | None:
    if unread:
        if (
            required_checks
            and _matches_required(str(run.get("name")), required_checks)
            and (_check_suite_id(run) is not None or _actions_run_id(run) is not None)
        ):
            return "unknown"
        return None
    if meta is None:
        return None
    if meta.conclusion is not None:
        return "completed"
    return meta.status


def _check_row(
    run: dict[str, Any], gates: bool = True, *, run_status: str | None = None, own_run: bool = False
) -> CheckRow:
    conclusion = run.get("conclusion")
    status = _board_status(run.get("status"), conclusion)
    details = run.get("details_url")
    job = _ACTIONS_JOB.match(details) if isinstance(details, str) else None
    return CheckRow(
        name=str(run.get("name")),
        status=status,
        conclusion=conclusion if isinstance(conclusion, str) else None,
        started_at=None if status == "queued" else _display_time(run.get("started_at")),
        completed_at=_display_time(run.get("completed_at")) if status == "completed" else None,
        log_url=None if job is None else details,
        run_id=None if job is None else job.group(2),
        job_id=None if job is None else job.group(3),
        check_id=None if run.get("id") is None else str(run["id"]),
        workflow=_workflow_identity(run),
        gates=gates,
        run_status=run_status,
        own_run=own_run,
    )


def _run_job(job: dict[str, Any]) -> RunJob:
    job_id = job.get("id")
    if isinstance(job_id, bool) or not isinstance(job_id, int):
        raise GitHubAdapterError("run job has no numeric id")
    status = _board_status(job.get("status"), job.get("conclusion"))
    runner = job.get("runner_name")
    runner = runner if isinstance(runner, str) and runner else None
    kind: RunnerKind | None
    if runner is not None:
        hosted = job.get("runner_group_name") == "GitHub Actions"
        kind = "github-hosted" if hosted else "self-hosted"
    else:
        kind = "none" if status == "completed" else None
    return RunJob(
        job_id=str(job_id),
        name=str(job.get("name")),
        status=status,
        created_at=_display_time(job.get("created_at")),
        started_at=None if status == "queued" else _display_time(job.get("started_at")),
        completed_at=_display_time(job.get("completed_at")) if status == "completed" else None,
        runner_name=runner,
        runner_kind=kind,
        steps=len(steps) if isinstance(steps := job.get("steps"), list) else None,
    )


def _pool_runner(runner: dict[str, Any]) -> PoolRunner:
    name = runner.get("name")
    if not isinstance(name, str) or not name:
        raise GitHubAdapterError("runner has no name")
    os_name = runner.get("os")
    labels = runner.get("labels")
    return PoolRunner(
        name=name,
        os=os_name if isinstance(os_name, str) else "",
        status="online" if runner.get("status") == "online" else "offline",
        busy=runner.get("busy") is True,
        labels=tuple(
            label["name"]
            for label in (labels if isinstance(labels, list) else ())
            if isinstance(label, dict) and isinstance(label.get("name"), str)
        ),
    )


def _board_status(status: object, conclusion: object) -> CIJobStatus:
    if conclusion is not None:
        return "completed"
    return "in_progress" if status == "in_progress" else "queued"


def _display_time(value: object) -> float | None:
    try:
        return _created_at(value)
    except GitHubAdapterError:
        return None


def _workflow_identity(run: dict[str, Any]) -> str:
    """The workflow run a check run belongs to, stable across its reruns.

    GitHub Actions names the workflow run in details_url
    (`.../actions/runs/<run id>/job/<job id>`), and a rerun keeps the run id.
    Any other app's checks are grouped by check suite. With neither, the
    check run's own id: it is its own check and supersedes nothing.
    """
    details = run.get("details_url")
    if isinstance(details, str):
        match = _ACTIONS_RUN.search(details)
        if match is not None:
            return f"actions-run:{match.group(1)}"
    suite = run.get("check_suite")
    if isinstance(suite, dict):
        suite_id = suite.get("id")
        if isinstance(suite_id, int) and not isinstance(suite_id, bool):
            return f"suite:{suite_id}"
    run_id = run.get("id")
    if isinstance(run_id, int) and not isinstance(run_id, bool):
        return f"check-run:{run_id}"
    return f"unidentified:{id(run)}"


def _attempt_order(run: dict[str, Any]) -> tuple[str, int]:
    started = run.get("started_at")
    run_id = run.get("id")
    return (
        started if isinstance(started, str) else "",
        run_id if isinstance(run_id, int) and not isinstance(run_id, bool) else -1,
    )


def _refusal(exc: GitHubAdapterError) -> bool:
    """A mark-ready failure that a retry cannot fix: merged, or not open."""
    text = str(exc)
    return "merged pull request" in text or "not open" in text


def _route(args: Sequence[str]) -> str:
    """METHOD and API route for an error detail: no host, query or values."""
    method = "GET"
    if "-X" in args:
        index = args.index("-X")
        if index + 1 < len(args):
            method = args[index + 1]
    endpoint = next(
        (
            arg
            for index, arg in enumerate(args)
            if not arg.startswith("-")
            and (index == 0 or args[index - 1] not in ("-X", "-f", "-F", "-H", "--cache"))
        ),
        "",
    )
    parts = endpoint.split("?", 1)[0].split("/")
    if parts[:1] == ["repos"] and len(parts) >= 3:
        parts = parts[3:]
    route = "/".join(
        part if _ROUTE_PART.fullmatch(part) else "<value>" for part in parts
    )
    if method not in ("GET", "POST", "PUT", "PATCH", "DELETE"):
        method = "<method>"
    return f"{method} {route or '<route>'}"


def _pull_chunks(numbers: Sequence[str]) -> list[list[str]]:
    wanted = list(dict.fromkeys(_number(number) for number in numbers))
    return [
        wanted[start : start + PULL_BATCH_SIZE]
        for start in range(0, len(wanted), PULL_BATCH_SIZE)
    ]


def _error_aliases(document: dict[str, Any]) -> set[str | None]:
    """The repository field each GraphQL error sits under; None for an
    error that names no single field, which spoils the whole response."""
    errors = document.get("errors")
    aliases: set[str | None] = set()
    for error in errors if isinstance(errors, list) else ():
        path = error.get("path") if isinstance(error, dict) else None
        named = isinstance(path, list) and len(path) > 1 and path[0] == "repository"
        aliases.add(path[1] if named and isinstance(path[1], str) else None)
    return aliases


def _has_graphql_data(text: str) -> bool:
    try:
        document = json.loads(text)
    except json.JSONDecodeError:
        return False
    return isinstance(document, dict) and isinstance(document.get("data"), dict)


def _graphql_detail(text: str) -> str:
    """GraphQL error types only, such as NOT_FOUND. Never messages."""
    types = sorted(set(_GRAPHQL_ERROR_TYPE.findall(text)))[:3]
    return f"graphql errors: {','.join(types)}" if types else ""


_BODY_FLAGS = ("-f", "-F", "--field", "--raw-field", "--input")


def _is_read(args: Sequence[str]) -> bool:
    """Whether a ``gh api`` call is provably a GET, so safe to cache or retry.

    gh sends POST when any field or --input is given without a method, so
    any body flag, any method other than GET, and any graphql call (a POST)
    make the call a non-read. Fields under an explicit ``-X GET`` would be
    query parameters, but no read here needs them, so they are not trusted.
    """
    methods: list[str] = []
    for index, arg in enumerate(args):
        if arg == "graphql":
            return False
        if arg in ("-X", "--method"):
            methods.append(args[index + 1] if index + 1 < len(args) else "")
        elif arg.startswith("--method="):
            methods.append(arg.partition("=")[2])
        elif arg.startswith("-X"):
            methods.append(arg[2:])
        elif any(
            arg == flag
            or arg.startswith(f"{flag}=")
            or (len(flag) == 2 and arg.startswith(flag))
            for flag in _BODY_FLAGS
        ):
            return False
    return all(method.upper() == "GET" for method in methods)


def _repo_path(repo: str) -> str:
    owner, slash, name = repo.partition("/")
    if (
        not slash
        or _OWNER.fullmatch(owner) is None
        or _REPO_NAME.fullmatch(name) is None
        or name in (".", "..")
    ):
        raise GitHubAdapterError(f"repo {repo!r} is not owner/name")
    return f"repos/{owner}/{name}"


def _branch(branch: str) -> str:
    if (
        not isinstance(branch, str)
        or len(branch) > 255
        or _BRANCH.fullmatch(branch) is None
        or ".." in branch
        or branch.endswith((".", ".lock"))
    ):
        raise GitHubAdapterError(f"branch {branch!r} is not a plain branch name")
    return branch


def _github_branch(name: object) -> bool:
    return isinstance(name, str) and name not in ("", "@") and not _NOT_A_BRANCH.search(name)


def _number(value: str) -> str:
    if not isinstance(value, str) or _NUMBER.fullmatch(value) is None:
        raise GitHubAdapterError(f"{value!r} is not a GitHub issue or PR number")
    return value


def _pr_number(ticket: TrackedTicket) -> str:
    number = ticket.pr_number
    if number is None and ticket.factory.tickets == "github":
        number = ticket.ticket_id
    if number is None:
        raise GitHubAdapterError(f"{ticket.repo}#{ticket.ticket_id} has no linked PR")
    return _number(number)


def _sha(value: object, what: str) -> str:
    if not isinstance(value, str) or _SHA.fullmatch(value) is None:
        raise GitHubAdapterError(f"{what} {value!r} is not a 40-character lowercase SHA")
    return value


def _object(value: object) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise GitHubAdapterError("gh returned JSON that is not an object")
    return value


def _plain(text: str) -> str:
    """text without control, bidi, zero-width or surrogate characters, and with
    one kind of space. Only a newline breaks a line, so no other separator can
    start a trailer."""
    kept = []
    for char in text.replace("\r\n", "\n"):
        category = unicodedata.category(char)
        if category in ("Cf", "Cs"):
            continue
        kept.append(" " if category in ("Cc", "Zs", "Zl", "Zp") and char not in "\n\t" else char)
    return "".join(kept)


def _cut(text: str, room: int) -> tuple[str, str]:
    """text up to room and the whole lines after it. The cut is at a line break,
    or else a space, so it never leaves a part of a token no pattern matches."""
    if len(text) <= room:
        return text, ""
    end = text.rfind("\n", 0, room + 1)
    if end < 0:
        words = text[:room].rsplit(None, 1)
        end = len(words[0]) if len(words) == 2 else 0
    return text[:end], text[end:].partition("\n")[2]


def _credits(text: str) -> Iterator[str]:
    for line in text.split("\n"):
        # A longer line is no credit, cleaned or not.
        if len(line) <= 1_000 and _CO_AUTHOR.fullmatch(line := _without_ci_skip(_plain(line))):
            yield line


def _secret_in(text: str) -> str | None:
    data = text.encode()
    return next((name for name, pattern in SECRET_PATTERNS if pattern.search(data)), None)


def _without_directives(line: str) -> str:
    """line, one space between words, without a directive or one that removing
    another would build. One pass: a directive can only end at a bracket."""
    kept: list[str] = []
    for char in " ".join(line.split()):
        if char == " " and kept[-1:] == [" "]:
            continue
        kept.append(char)
        if char == "]" and (found := CI_SKIP_DIRECTIVE.search("".join(kept[-len("[skip actions]") :]))):
            del kept[-len(found.group()) :]
    return "".join(kept).strip()


def _without_ci_skip(message: str) -> str:
    lines = []
    for line in message.splitlines():
        if CI_SKIP_DIRECTIVE.search(line):
            line = _without_directives(line)
        if _SKIP_CHECKS.match(line) is None:
            lines.append(line)
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


def _ref_sha(ref: dict[str, Any], branch: str) -> str:
    if ref.get("ref") != f"refs/heads/{branch}":
        raise GitHubAdapterError(f"GitHub returned ref {ref.get('ref')!r} for {branch}")
    target = _object(ref.get("object"))
    if target.get("type") != "commit":
        raise GitHubAdapterError(f"refs/heads/{branch} does not point at a commit")
    return _sha(target.get("sha"), f"refs/heads/{branch}")


def _count(value: object, what: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise GitHubAdapterError(f"{what} has no total_count")
    return value


def _labels(pages: list[object]) -> list[str]:
    names: list[str] = []
    for page in pages:
        if not isinstance(page, list):
            raise GitHubAdapterError("label page is not a list")
        for item in page:
            name = _object(item).get("name")
            if not isinstance(name, str):
                raise GitHubAdapterError("label has no name")
            names.append(name)
    return names


def _transient(exc: GitHubAdapterError) -> bool:
    """A failure a later try may pass: a 5xx, a timeout, or no HTTP status at all."""
    status = _status(exc)
    return status is None or status >= 500


def rate_limited(status: int | None, stdout: str, stderr: str) -> bool:
    if status == 429:
        return True
    if status != 403:
        return False
    text = f"{stdout}\n{stderr}".lower()
    headers = _header_block(stdout)
    return (
        "rate limit" in text
        or "abuse detection" in text
        or re.search(r"(?im)^x-ratelimit-remaining:\s*0\s*$", headers) is not None
        or re.search(r"(?im)^retry-after:", headers) is not None
    )


def _included_status(stdout: str) -> int | None:
    found = _INCLUDED_STATUS.match(stdout)
    return int(found.group(1)) if found is not None else None


def _included_etag(stdout: str) -> str | None:
    if not stdout.startswith("HTTP/"):
        return None
    found = re.search(r"(?im)^etag:[ \t]*(\S[^\r\n]*?)[ \t]*\r?$", _header_block(stdout))
    return found.group(1) if found is not None else None


def _header_block(stdout: str) -> str:
    if not stdout.startswith("HTTP/"):
        return stdout
    found = re.search(r"\r?\n\r?\n", stdout)
    return stdout[: found.start()] if found is not None else stdout


def _without_headers(stdout: str) -> str:
    if not stdout.startswith("HTTP/"):
        return stdout
    found = re.search(r"\r?\n\r?\n", stdout)
    return stdout[found.end() :] if found is not None else ""


def _stderr_summary(stderr: str) -> str | None:
    """The last line that says what failed, else the last one, scrubbed and capped. Nothing after
    a line with a credential word is read: its value can be on the next line."""
    summary, says_what = None, False
    for line in redact_key_blocks(stderr.splitlines()):
        line = line.partition(KEY_BLOCK_MARK)[0]
        if _GH_ADVICE.match(line):
            continue
        scrubbed = _scrubbed_line(line)
        informative = any(map(str.isalpha, _SUMMARY_MARK.sub("", scrubbed)))
        if scrubbed and (informative or not says_what):
            summary, says_what = scrubbed, informative
        if names_credential(line):
            break
    return summary and summary[:_STDERR_SUMMARY_LIMIT]


def _scrubbed_line(line: str) -> str:
    # Go's network errors put a quoted URL and a socket pair, which scrub_detail cuts at, before the cause.
    line = _SOCKET_PAIR.sub("", _QUOTED_URL.sub("https://url", line))
    return redact(scrub_detail(_UNSAFE_WORD.sub("<", line)))


def _api_message(stdout: str) -> str | None:
    try:
        body = json.loads(stdout)
    except json.JSONDecodeError:
        return None
    message = body.get("message") if isinstance(body, dict) else None
    return message[:200] if isinstance(message, str) else None


def _status(exc: GitHubAdapterError) -> int | None:
    found = _HTTP_STATUS.search(str(exc))
    return int(found.group(1)) if found is not None else None


def _comment_id(value: object) -> int:
    """Positive integer ids only, so 9 sorts before 10. Anything else raises."""
    if isinstance(value, bool):
        raise GitHubAdapterError(f"comment id {value!r} is not a positive integer")
    if isinstance(value, int) and value > 0:
        return value
    if isinstance(value, str) and _NUMBER.fullmatch(value):
        return int(value)
    raise GitHubAdapterError(f"comment id {value!r} is not a positive integer")


def _issue_number(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise GitHubAdapterError(f"issue number {value!r} is not a positive integer")
    return value


def _created_at(value: object) -> float:
    if not isinstance(value, str) or _ISO_8601.fullmatch(value) is None:
        raise GitHubAdapterError(f"created_at {value!r} is not ISO-8601")
    try:
        return datetime.fromisoformat(value).timestamp()
    except ValueError as exc:
        raise GitHubAdapterError(f"created_at {value!r} is not ISO-8601") from exc


def _review(item: object) -> PullReview | None:
    """None for a review not yet submitted (PENDING has no submitted_at) or
    one whose author's account is deleted."""
    raw = _object(item)
    if raw.get("user") is None:
        return None
    review_id = _comment_id(raw.get("id"))
    login = _object(raw.get("user")).get("login")
    if not isinstance(login, str) or _LOGIN.fullmatch(login) is None:
        raise GitHubAdapterError(f"review {review_id} has no valid author login")
    state = raw.get("state")
    if not isinstance(state, str):
        raise GitHubAdapterError(f"review {review_id} has no state")
    submitted = raw.get("submitted_at")
    if submitted is None:
        return None
    url = raw.get("html_url")
    return PullReview(
        id=str(review_id),
        author=login,
        state=state,
        submitted_at=_created_at(submitted),
        url=url if isinstance(url, str) else None,
    )


def _optional_user(value: object) -> tuple[str | None, str | None]:
    if value is None:
        return None, None
    user = _object(value)
    login = user.get("login")
    user_type = user.get("type")
    author = login if isinstance(login, str) and login.strip() else None
    resolved_type = user_type if isinstance(user_type, str) and user_type.strip() else None
    return author, resolved_type


def _followup_comment(item: object) -> FollowupIssueComment:
    raw = _object(item)
    comment_id = _comment_id(raw.get("id"))
    author, author_type = _optional_user(raw.get("user"))
    body = raw.get("body")
    if not isinstance(body, str):
        raise GitHubAdapterError(f"comment {comment_id} has no body")
    return FollowupIssueComment(
        id=str(comment_id),
        author=author,
        author_type=author_type,
        body=body,
        created_at=_created_at(raw.get("created_at")),
    )


def _comment(item: object) -> Comment:
    raw = _object(item)
    comment_id = _comment_id(raw.get("id"))
    login = _object(raw.get("user")).get("login")
    if not isinstance(login, str) or _LOGIN.fullmatch(login) is None:
        raise GitHubAdapterError(f"comment {comment_id} has no valid author login")
    body = raw.get("body")
    if not isinstance(body, str):
        raise GitHubAdapterError(f"comment {comment_id} has no body")
    url = raw.get("html_url")
    if url is not None and not isinstance(url, str):
        raise GitHubAdapterError(f"comment {comment_id} has a bad html_url")
    raw_created_at = raw.get("created_at")
    created_at = _created_at(raw_created_at)
    updated = raw.get("updated_at")
    updated_at = created_at if updated is None else _created_at(updated)
    return Comment(
        id=str(comment_id),
        author=login,
        body=body,
        created_at=created_at,
        url=url,
        edited_at=updated_at if updated_at > created_at else None,
        created_at_subsecond=has_subsecond_precision(raw_created_at),
    )
