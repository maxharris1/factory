"""`orch job done --handoff <id>` checks the handoff it names (#191, T17a).

Before a job is marked done, its handoff comment is read from GitHub and
checked against the job: the repo, the PR, the author's login (a
trusted_logins key that may speak for the job's bot), and the orch:v1
header's `kind`, `from`, `role`, `head` and `round`. A handoff that fails
is `submitted-invalid` (lib/queue.py record_invalid_handoff): the job
stays running so the harness can post a correct one, until the third
invalid one fails the job for T6.

The expectations come from the same job facts the brief was rendered from
(lib/brief/common.py facts_of), so the check asks for exactly the header
the brief showed. A `questions` handoff is accepted from any job but a qa
job, with its role, and carries no head or round.

A ready names the PR's current head; a verdict names the job's head, when
the job has one. A qa job's handoff is a `kind=qa` from grok-bot at exactly
the job's 40-character head (#763). With no PR number on the job (a Linear
ticket before its PR is known) the PR is the comment's own: every handoff
kind, questions included, must be on a PR, and on the job's branch when the
job names one. A verdict body opens with `**Review round N of CAP: VERDICT**`
for its header's verdict, names each `ac-<n>` the ticket lists in a list item
or table row, lists a `[blocking]` item when it is a REVISE, and accounts for
each earlier open `f-<n>` as `[blocking] f-<n>` or `[closed] f-<n>` (#4123).
A plan needs an `Estimate: <n>` body line (#1021). A ready
for a job whose detail lists `proof` needs a `## Proof` entry for each
criterion it names (lib/proof.py, #1032). A plan or ready posted, by its
GitHub created_at, from 2026-12-15 on may not carry a `## Verify, live`
section (lib/evidence/scenarios.py live_section_refusal), and one posted
before then needs that section, when it has one, to parse as QA reads it
(live_section_problem). body_problems
runs the header and body checks alone, with no comment to read.
"""

from __future__ import annotations

import contextlib
import json
import re
import sqlite3
import subprocess
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from urllib.parse import quote

from markdown_it import MarkdownIt
from markdown_it.token import Token

from lib.approve_rule import approve_refusal, open_blocking
from lib.brief import brief_kind
from lib.brief.common import BOTS, BriefError, detail_of, facts_of
from lib.evidence.scenarios import live_section_problem
from lib.github_actions import GH
from lib.handoff import HandoffError, parse_comment, plan_estimate, plan_estimate_text
from lib.markdown_items import MARKDOWN, entries, list_item_leads
from lib.pr_title import validate_factory_pr_title
from lib.proof import Required, from_detail, missing
from lib.queue import Job, JobRequest, job_from_row

GH_TIMEOUT_SECONDS = 30.0
RETRY_DELAYS = (2.0, 8.0)
MAX_BRIEF_BYTES = 1024 * 1024

_MARKDOWN = MarkdownIt("commonmark")
_CONTEXT_HEADING = "additional context from factory.md"
_JOB_META_KEYS = frozenset({"job id", "bot", "action"})
_METADATA_ERRORS = (ValueError, KeyError, TypeError, IndexError, AttributeError, RecursionError, OverflowError)

_COMMENT_ID = re.compile(r"^[1-9][0-9]{0,19}$")
SERVER_ERROR = re.compile(r"HTTP 5\d\d")
_ISSUE_URL = re.compile(r"^https://api\.github\.com/repos/([^/]+/[^/]+)/issues/([1-9][0-9]*)$")
_VERDICT_HEADING = re.compile(
    r"^[*_]*Review round [1-9][0-9]*(?: of |/)[1-9][0-9]*:\s*[*_]*(APPROVE|REVISE|BLOCKED)\b", re.IGNORECASE
)
_CRITERION_ID = re.compile(r"^ac-[1-9][0-9]*$")
_FINDING_ID = re.compile(r"^f-[1-9][0-9]*$")
_CRITERION_ENTRY = re.compile(r"^(?:\[blocking\]\s+)?[*_`]*(ac-[1-9][0-9]*)(?![0-9])", re.IGNORECASE)
_FINDING_ITEM = re.compile(r"^\[(?:blocking|closed)\]\s+[*_`]*(f-[1-9][0-9]*)(?![0-9])", re.IGNORECASE)


class NotFound(Exception):
    """GitHub answered 404."""


class ReadError(Exception):
    """GitHub could not be read (not a 404): nothing is decided."""

    def __init__(self, message: str, *, retryable: bool = False) -> None:
        super().__init__(message)
        self.retryable = retryable


class ExpectedError(Exception):
    """Job expectations could not be resolved from the database or a brief."""


Read = Callable[[str], Mapping[str, object]]


@dataclass(frozen=True)
class Expected:
    repo: str
    pr: int | None
    branch: str | None
    bot: str
    role: str
    kind: str
    head: str | None
    round: str | None
    proof: tuple[Required, ...] | None = None
    check: str | None = None
    criteria: tuple[str, ...] = ()
    prior_findings: tuple[str, ...] = ()


def expected_for(job: Job, bot: str) -> Expected:
    detail = detail_of(job)
    facts = facts_of(job, detail, None)
    try:
        kind = brief_kind(job)
    except BriefError:
        kind = "implement"
    branch = detail.get("gitBranchName")
    if job.request.action == "qa":
        bot, role, handoff, round_text = "grok-bot", "qa", "qa", None
    elif kind == "review":
        role, handoff, round_text = "reviewer", "verdict", facts["round"]
    elif job.request.action == "plan":
        role, handoff, round_text = "builder", "plan", f"{facts['plan_round']}/2"
    else:
        role, handoff, round_text = "builder", "ready", None
    return Expected(
        repo=job.request.repo,
        pr=facts["pr"],
        branch=branch if isinstance(branch, str) and branch else None,
        bot=bot,
        role=role,
        kind=handoff,
        head=facts["head"] if handoff in ("verdict", "qa") else None,
        round=round_text,
        proof=from_detail(detail.get("proof")) if handoff == "ready" else None,
        check="qa-evidence" if facts.get("qa_evidence_check") else None,
        criteria=_ids((ac for ac, _ in facts["ticket_text"].criteria), _CRITERION_ID) if handoff == "verdict" else (),
        prior_findings=(
            _ids((item["id"] for item in facts["prior_findings"]), _FINDING_ID)
            if handoff == "verdict" and not facts.get("qa_evidence_check") and not facts.get("update")
            else ()
        ),
    )


def _ids(found: Iterable[str], shape: re.Pattern[str]) -> tuple[str, ...]:
    return tuple(dict.fromkeys(item for item in found if shape.fullmatch(item)))


def bot_for_job(job: Job) -> str:
    """Resolve the harness bot name for a job."""
    if job.request.action == "qa" or job.request.recipient == "qa":
        return "grok-bot"
    bot = f"{job.request.recipient}-bot"
    if bot in BOTS:
        return bot
    raise ExpectedError(f"job {job.id!r} has non-harness recipient {job.request.recipient!r}")


def _expected_for_resolved(job: Job, bot: str, source: str) -> Expected:
    try:
        return expected_for(job, bot)
    except ExpectedError:
        raise
    except _METADATA_ERRORS as exc:
        raise ExpectedError(f"invalid metadata for job {job.id!r} in {source}: {exc}") from exc


def expected_from_db(db_path: Path, job_id: str) -> Expected:
    """Load expected handoff metadata for job_id from orch.db without writing."""
    _require_job_id(job_id)
    real = _resolve_file(db_path, "database")
    try:
        with contextlib.closing(sqlite3.connect(f"{real.as_uri()}?mode=ro", uri=True, timeout=5)) as conn:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA query_only = ON")
            if conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'jobs'").fetchone() is None:
                raise ExpectedError(f"database {db_path} has no jobs table")
            row = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
            if row is None:
                raise ExpectedError(f"job {job_id!r} not found in {db_path}")
            job = job_from_row(row, conn)
    except ExpectedError:
        raise
    except (sqlite3.Error, OSError, *_METADATA_ERRORS) as exc:
        raise ExpectedError(f"cannot load job {job_id!r} from {db_path}: {exc}") from exc
    return _expected_for_resolved(job, bot_for_job(job), str(db_path))


def expected_from_brief(brief_text: str, job_id: str) -> Expected:
    """Extract expected handoff metadata for job_id from a rendered markdown brief."""
    _require_job_id(job_id)
    job_tokens, data_tokens = _brief_sections(brief_text)
    meta = _parse_job_meta(job_tokens)
    if meta.get("job id") != job_id:
        raise ExpectedError(f"brief ## Job id {meta.get('job id')!r} does not match {job_id!r}")
    payload = _parse_job_data(data_tokens)
    action = _str_field(payload, "action", required=True)
    if "action" in meta and meta["action"] != action:
        raise ExpectedError(f"brief ## Job action {meta['action']!r} does not match {action!r}")
    head = payload.get("head")
    if head is not None and not isinstance(head, str):
        raise ExpectedError("brief ## Job data 'head' must be a string or null")
    has_job_id = "job_id" in payload
    has_recipient = "recipient" in payload
    if has_job_id and not has_recipient:
        request, bot = _slim_job_request(payload, meta, job_id, action, head)
        job = Job(job_id, "", request, "running", 0.0, 0.0, None, None)
    elif has_recipient and not has_job_id:
        request = _legacy_job_request(payload, action, head)
        job = Job(job_id, "", request, "running", 0.0, 0.0, None, None)
        bot = bot_for_job(job)
        if "bot" in meta and meta["bot"] != bot:
            raise ExpectedError(f"brief ## Job bot {meta['bot']!r} does not match {bot!r}")
    else:
        raise ExpectedError(
            "brief ## Job data must carry either 'job_id' (slim) or 'recipient' (legacy), not both or neither"
        )
    return _expected_for_resolved(job, bot, "brief")


def _legacy_job_request(payload: Mapping[str, object], action: str, head: str | None) -> JobRequest:
    raw_detail = payload.get("detail")
    if raw_detail is None or isinstance(raw_detail, str):
        detail: str | None = raw_detail
    elif isinstance(raw_detail, dict):
        try:
            detail = json.dumps(raw_detail)
        except (ValueError, TypeError, RecursionError) as exc:
            raise ExpectedError(f"brief ## Job data 'detail' cannot be serialized: {exc}") from exc
    else:
        raise ExpectedError("brief ## Job data 'detail' must be an object, string, or null")
    return JobRequest(
        repo=_str_field(payload, "repo", required=True),
        ticket_id=_str_field(payload, "ticket_id"),
        action=action,
        recipient=_str_field(payload, "recipient", required=True),
        source_comment_id=_str_field(payload, "source_comment_id"),
        timeout_seconds=_int_field(payload, "timeout_seconds"),
        generation=_int_field(payload, "generation"),
        attempt=_int_field(payload, "attempt"),
        head=head,
        detail=detail,
    )


def _slim_job_request(
    payload: Mapping[str, object],
    meta: Mapping[str, str],
    job_id: str,
    action: str,
    head: str | None,
) -> tuple[JobRequest, str]:
    payload_job_id = _str_field(payload, "job_id", required=True)
    if payload_job_id != job_id:
        raise ExpectedError(f"brief ## Job data 'job_id' {payload_job_id!r} does not match {job_id!r}")
    if "detail" in payload:
        raise ExpectedError("brief ## Job data slim payload must not contain 'detail'")
    bot = meta.get("bot")
    if action == "qa":
        if bot != "grok-bot":
            raise ExpectedError(f"brief ## Job bot {bot!r} must be 'grok-bot' for qa")
        recipient = "qa"
    else:
        if not isinstance(bot, str) or bot not in BOTS:
            raise ExpectedError(f"brief ## Job bot {bot!r} is not a harness bot")
        recipient = bot.removesuffix("-bot")
    detail_map: dict[str, object] = {}
    pr = payload.get("pr")
    if pr is not None:
        if isinstance(pr, bool) or not isinstance(pr, (int, str)):
            raise ExpectedError("brief ## Job data 'pr' must be an int, string, or null")
        detail_map["pr_number"] = pr
    base = payload.get("base")
    if base is not None:
        if not isinstance(base, str):
            raise ExpectedError("brief ## Job data 'base' must be a string or null")
        detail_map["base_branch"] = base
    branch = payload.get("gitBranchName")
    if branch is not None:
        if not isinstance(branch, str):
            raise ExpectedError("brief ## Job data 'gitBranchName' must be a string or null")
        detail_map["gitBranchName"] = branch
    round_text = payload.get("round")
    if round_text is not None:
        if not isinstance(round_text, str):
            raise ExpectedError("brief ## Job data 'round' must be a string or null")
        if action == "plan":
            if round_text not in ("1/2", "2/2"):
                raise ExpectedError(f"brief ## Job data 'round' {round_text!r} is not valid for plan")
            detail_map["plan_round"] = int(round_text[0])
        else:
            detail_map["round"] = round_text
    proof = payload.get("proof")
    if proof is not None:
        if not isinstance(proof, list):
            raise ExpectedError("brief ## Job data 'proof' must be a list or null")
        detail_map["proof"] = proof
    source = payload.get("source")
    if source is not None:
        if not isinstance(source, str):
            raise ExpectedError("brief ## Job data 'source' must be a string or null")
        detail_map["source"] = source
    if detail_map:
        try:
            detail: str | None = json.dumps(detail_map)
        except (ValueError, TypeError, RecursionError) as exc:
            raise ExpectedError(f"brief ## Job data cannot be serialized: {exc}") from exc
    else:
        detail = None
    request = JobRequest(
        repo=_str_field(payload, "repo", required=True),
        ticket_id=_str_field(payload, "ticket_id"),
        action=action,
        recipient=recipient,
        source_comment_id="",
        timeout_seconds=1,
        head=head,
        detail=detail,
    )
    return request, bot


def resolve_expected(job_id: str, *, db: Path | None = None, brief: Path | None = None) -> Expected:
    """Resolve expected handoff metadata, preferring orch.db and falling back to brief."""
    _require_job_id(job_id)
    db_error: ExpectedError | None = None
    if db is not None:
        try:
            return expected_from_db(db, job_id)
        except ExpectedError as exc:
            if brief is None:
                raise
            db_error = exc
    if brief is None:
        raise ExpectedError("need either db or brief to resolve expected handoff")
    try:
        return expected_from_brief(_read_brief(brief), job_id)
    except ExpectedError as brief_error:
        if db_error is not None:
            raise ExpectedError(f"db: {db_error}; brief: {brief_error}") from brief_error
        raise


def _require_job_id(job_id: str) -> None:
    if not job_id or not job_id.strip():
        raise ExpectedError("job id must not be empty")


def _resolve_file(path: Path, label: str) -> Path:
    try:
        real = path.resolve(strict=True)
        is_file = real.is_file()
    except (OSError, RuntimeError, ValueError) as exc:
        raise ExpectedError(f"{label} {path} is unavailable: {exc}") from exc
    if not is_file:
        raise ExpectedError(f"{label} {path} is not a file")
    return real


def _read_brief(path: Path) -> str:
    real = _resolve_file(path, "brief")
    try:
        with real.open("rb") as handle:
            raw = handle.read(MAX_BRIEF_BYTES + 1)
    except OSError as exc:
        raise ExpectedError(f"cannot read brief {path}: {exc}") from exc
    if len(raw) > MAX_BRIEF_BYTES:
        raise ExpectedError(f"brief {path} exceeds {MAX_BRIEF_BYTES} bytes")
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ExpectedError(f"brief {path} is not valid UTF-8: {exc}") from exc


def _brief_sections(brief_text: str) -> tuple[list[Token], list[Token]]:
    try:
        tokens = _MARKDOWN.parse(brief_text)
    except RecursionError as exc:
        raise ExpectedError(f"brief markdown is too deeply nested: {exc}") from exc
    sections: dict[str, list[Token]] = {}
    active: tuple[str, int] | None = None
    for i, token in enumerate(tokens):
        if token.type != "heading_open" or token.level != 0 or token.tag not in ("h1", "h2"):
            continue
        if active is not None:
            sections[active[0]] = tokens[active[1]:i]
            active = None
        title = tokens[i + 1].content.strip().casefold() if i + 1 < len(tokens) and tokens[i + 1].type == "inline" else ""
        if token.tag == "h2" and title == _CONTEXT_HEADING:
            break
        if token.tag == "h2" and title in ("job", "job data"):
            if title in sections:
                raise ExpectedError(f"brief has duplicate ## {title} section")
            close = i + 2 if i + 2 < len(tokens) and tokens[i + 2].type == "heading_close" else i + 1
            active = (title, close + 1)
    else:
        if active is not None:
            sections[active[0]] = tokens[active[1]:]
    if "job" not in sections or "job data" not in sections:
        raise ExpectedError(f"brief is missing {'## Job' if 'job' not in sections else '## Job data'} section")
    return sections["job"], sections["job data"]


def _parse_job_meta(tokens: list[Token]) -> dict[str, str]:
    meta: dict[str, str] = {}
    in_bullet = False
    for i, token in enumerate(tokens):
        if token.level == 0 and token.type == "bullet_list_open":
            in_bullet = True
        elif token.level == 0 and token.type == "bullet_list_close":
            in_bullet = False
        elif (
            in_bullet and token.type == "list_item_open" and token.level == 1
            and i + 2 < len(tokens) and tokens[i + 1].type == "paragraph_open"
            and tokens[i + 1].level == 2 and tokens[i + 2].type == "inline"
        ):
            key, sep, value = tokens[i + 2].content.partition(":")
            normalized = key.strip().casefold()
            if sep and normalized in _JOB_META_KEYS:
                if normalized in meta:
                    raise ExpectedError(f"brief ## Job has duplicate {normalized!r} entry")
                meta[normalized] = value.strip()
    return meta


def _parse_job_data(tokens: list[Token]) -> dict[str, object]:
    fences = [token for token in tokens if token.type == "fence" and token.level == 0]
    if len(fences) != 1:
        raise ExpectedError(f"brief ## Job data must have exactly one fence, found {len(fences)}")
    try:
        payload = json.loads(fences[0].content)
    except (ValueError, RecursionError) as exc:
        raise ExpectedError(f"brief ## Job data fence is not valid JSON: {exc}") from exc
    if not isinstance(payload, dict):
        raise ExpectedError("brief ## Job data fence must be a JSON object")
    return payload


def _str_field(payload: Mapping[str, object], key: str, *, required: bool = False) -> str:
    value = payload.get(key) if required else payload.get(key, "")
    if not isinstance(value, str) or (required and not value.strip()):
        raise ExpectedError(f"brief ## Job data {key!r} must be a {'non-empty ' if required else ''}string")
    return value


def _int_field(payload: Mapping[str, object], key: str) -> int:
    value = payload.get(key, 1)
    if type(value) is not int:
        raise ExpectedError(f"brief ## Job data {key!r} must be an integer")
    return value


def gh_reader(run: Callable[..., subprocess.CompletedProcess] = subprocess.run) -> Read:
    def read(path: str) -> Mapping[str, object]:
        try:
            result = run(
                [*GH, "api", "-X", "GET", path],
                capture_output=True,
                text=True,
                timeout=GH_TIMEOUT_SECONDS,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise ReadError(
                f"gh api {path}: {type(exc).__name__}",
                retryable=isinstance(exc, subprocess.TimeoutExpired),
            ) from exc
        if result.returncode != 0:
            text = " ".join(f"{result.stderr} {result.stdout}".split())
            if "HTTP 404" in text or "Not Found" in text:
                raise NotFound(path)
            raise ReadError(
                f"gh api {path}: {text[:300] or f'exit {result.returncode}'}",
                retryable=SERVER_ERROR.search(text) is not None,
            )
        try:
            value = json.loads(result.stdout)
        except ValueError as exc:
            raise ReadError(f"gh api {path}: not JSON") from exc
        if not isinstance(value, dict):
            raise ReadError(f"gh api {path}: not an object")
        return value

    return read


def retrying(
    read: Read,
    log: Callable[[str], None],
    sleep: Callable[[float], None] = time.sleep,
    *,
    label: str = "handoff check",
) -> Read:
    def read_again(path: str) -> Mapping[str, object]:
        delays = RETRY_DELAYS
        total = len(delays) + 1
        for attempt, delay in enumerate(delays, 1):
            try:
                return read(path)
            except ReadError as exc:
                if not exc.retryable:
                    raise
                log(f"{label}: {exc}; attempt {attempt} of {total}, retrying in {delay:g}s")
            sleep(delay)
        try:
            return read(path)
        except ReadError as exc:
            if not exc.retryable:
                raise
            raise ReadError(f"{exc} (attempt {total} of {total})") from exc

    return read_again


def problems(
    expected: Expected,
    comment_id: str,
    read: Read,
    trusted_logins: Mapping[str, frozenset[str]],
) -> list[str]:
    """Why the handoff comment does not fit the job; empty when it does.

    Raises ReadError when GitHub could not be read, so a network failure
    is never taken for an invalid handoff."""
    if not _COMMENT_ID.fullmatch(comment_id):
        return [f"{comment_id!r} is not a GitHub comment id"]
    try:
        comment = read(f"repos/{expected.repo}/issues/comments/{comment_id}")
    except NotFound:
        return [f"comment {comment_id} does not exist in {expected.repo}"]
    found: list[str] = []
    match = _ISSUE_URL.fullmatch(str(comment.get("issue_url") or ""))
    if match is None:
        return [f"comment {comment_id} is not on an issue or PR"]
    repo, number = match.group(1), int(match.group(2))
    if repo.lower() != expected.repo.lower():
        found.append(f"comment {comment_id} is in {repo}, not {expected.repo}")
    if expected.pr is not None and number != expected.pr:
        found.append(f"comment {comment_id} is on #{number}, not PR #{expected.pr}")
    pull = None
    if expected.pr is None:
        pull = _pull(repo, number, read)
        if pull is None:
            found.append(f"#{number} is not a PR")
        elif expected.branch is not None and pull.ref != expected.branch:
            found.append(f"#{number} is on branch {pull.ref}, not {expected.branch}")
    user = comment.get("user")
    login = str(user.get("login") or "") if isinstance(user, Mapping) else ""
    if expected.bot not in _bots_for(trusted_logins, login):
        found.append(f"author {login or '(none)'} is not a trusted_logins login for {expected.bot}")
    check = _check_body(
        expected,
        str(comment.get("body") or ""),
        posted_at=_posted_at(comment.get("created_at")),
        subject=f"comment {comment_id}",
    )
    found.extend(check.problems)
    if check.ready_head is None:
        return found
    if expected.pr is not None:
        pull = _pull(repo, number, read)
        if pull is None:
            found.append(f"#{number} is not a PR")
    if pull is not None and not _same_head(check.ready_head, pull.sha):
        found.append(
            f"head={check.ready_head} is not the head of #{number} ({pull.sha or 'unknown'})"
        )
    if pull is not None and pull.title is not None:
        title_error = validate_factory_pr_title(pull.title)
        if title_error is not None:
            found.append(f"PR #{number} title {pull.title!r}: {title_error}")
    return found


def body_problems(
    expected: Expected,
    body: str,
    *,
    posted_at: float | None = None,
    subject: str = "handoff",
) -> list[str]:
    """Why a handoff body does not fit the job, as `orch job done` checks it,
    without the comment's repo, PR, author and PR-head checks."""
    return _check_body(expected, body, posted_at=posted_at, subject=subject).problems


@dataclass(frozen=True)
class _BodyCheck:
    problems: list[str]
    ready_head: str | None = None


def _check_body(
    expected: Expected, handoff_text: str, *, posted_at: float | None, subject: str
) -> _BodyCheck:
    try:
        handoff = parse_comment(handoff_text)
    except HandoffError as exc:
        return _BodyCheck([f"{subject} has no valid orch:v1 header ({exc})"])
    found: list[str] = []
    fields = handoff.as_dict()
    kind = fields.get("kind")
    role = fields.get("role", "qa" if kind == "qa" else None)
    if fields.get("from") != expected.bot:
        found.append(f"from={fields.get('from')} is not {expected.bot}")
    if role != expected.role:
        found.append(f"role={role} is not {expected.role}")
    if kind == "questions" and expected.kind != "qa":
        return _BodyCheck(found)
    if kind != expected.kind:
        allowed = "" if expected.kind == "qa" else " (or questions)"
        return _BodyCheck([*found, f"kind={kind} is not {expected.kind}{allowed}"])
    if expected.round is not None and fields.get("round") != expected.round:
        found.append(f"round={fields.get('round')} is not {expected.round}")
    if kind == "verdict" and expected.head is not None:
        reported = fields.get("head")
        if reported is None:
            found.append(f"no head; the reviewed head is {expected.head}")
        elif not _same_head(reported, expected.head):
            found.append(f"head={reported} is not the reviewed head {expected.head}")
    if kind == "verdict":
        if expected.check is not None:
            if fields.get("check") is None:
                found.append(f"no check; expected check={expected.check}")
            elif fields.get("check") != expected.check:
                found.append(f"check={fields.get('check')} is not {expected.check}")
        elif fields.get("check") is not None:
            found.append(f"unexpected check={fields.get('check')} on a full review")
        found.extend(_verdict_body_problems(expected, fields.get("verdict"), handoff.body))
    if kind == "qa" and fields["head"] != expected.head:
        found.append(f"head={fields['head']} is not the job's head {expected.head}")
    if kind == "plan" and plan_estimate(handoff.body) is None:
        text = plan_estimate_text(handoff.body)
        found.append(
            'plan has no "Estimate: <n>" line' if text is None
            else f"plan Estimate {text!r} is not a whole number of lines, 0 to 999999999"
        )
    if kind == "ready" and expected.proof is not None:
        found.extend(missing(expected.proof, handoff.body))
    if kind in ("plan", "ready") and posted_at is not None:
        live = live_section_problem(handoff.body, posted_at)
        if live is not None:
            found.append(f"{kind} {live}")
    refusal = approve_refusal(fields, handoff.body)
    if refusal is not None:
        found.append(refusal.message)
    return _BodyCheck(found, fields["head"] if kind == "ready" else None)


def _verdict_body_problems(expected: Expected, verdict: str | None, body: str) -> list[str]:
    found: list[str] = []
    said = _verdict_heading(body)
    if said is None:
        found.append(f"verdict body has no `**Review round N of CAP: {verdict}**` line")
    elif said != verdict:
        found.append(f"verdict body says {said}, not verdict={verdict}")
    named = {match[1].lower() for entry in entries(body) if (match := _CRITERION_ENTRY.match(entry))}
    unnamed = [ac for ac in expected.criteria if ac not in named]
    if unnamed:
        found.append(
            f"verdict names no {', '.join(unnamed)}: give each as "
            "`- ac-<n>: <state>. Owner: <review|qa>. <evidence>.`"
        )
    if verdict == "REVISE" and not open_blocking(body):
        found.append("verdict=REVISE lists no `[blocking]` finding")
    accounted = {match[1].lower() for lead in list_item_leads(body) if (match := _FINDING_ITEM.match(lead))}
    dropped = [finding for finding in expected.prior_findings if finding not in accounted]
    if dropped:
        found.append(
            f"verdict drops earlier finding {', '.join(dropped)}: carry each as `[blocking] f-<n>` "
            "or close it as `[closed] f-<n>`"
        )
    return found


def _verdict_heading(body: str) -> str | None:
    """The verdict a top-level heading or paragraph opens with, outside lists, quotes and code."""
    tokens = MARKDOWN.parse(body)
    for opener, token in zip(tokens, tokens[1:]):
        if (
            opener.type in ("paragraph_open", "heading_open")
            and opener.level == 0
            and (match := _VERDICT_HEADING.match(token.content))
        ):
            return match[1].upper()
    return None


def _posted_at(created_at: object) -> float | None:
    try:
        return datetime.fromisoformat(str(created_at)).timestamp() if created_at else None
    except ValueError:
        return None


@dataclass(frozen=True)
class _Pull:
    sha: str
    ref: str
    base: str | None = None
    title: str | None = None


def _pull(repo: str, number: int, read: Read) -> _Pull | None:
    try:
        pull = read(f"repos/{repo}/pulls/{number}")
    except NotFound:
        return None
    head, base = pull.get("head"), pull.get("base")
    base_ref = (str(base.get("ref") or "") or None) if isinstance(base, Mapping) else None
    raw_title = pull.get("title")
    title = raw_title if isinstance(raw_title, str) else None
    if not isinstance(head, Mapping):
        return _Pull(sha="", ref="", base=base_ref, title=title)
    sha, ref = str(head.get("sha") or ""), str(head.get("ref") or "")
    if ref and pull.get("state") == "closed" and not pull.get("merged"):
        sha = _branch_tip(repo, ref, read) or sha
    return _Pull(sha=sha, ref=ref, base=base_ref, title=title)


def _branch_tip(repo: str, ref: str, read: Read) -> str | None:
    """GitHub freezes a closed PR's head.sha, so a branch rebuilt after
    the PR auto-closed (#705) is read from the branch itself."""
    try:
        found = read(f"repos/{repo}/git/ref/heads/{quote(ref, safe='/')}")
    except NotFound:
        return None
    target = found.get("object")
    sha = target.get("sha") if isinstance(target, Mapping) else None
    return sha if isinstance(sha, str) and sha else None


def _same_head(reported: str, current: str | None) -> bool:
    if not current or min(len(reported), len(current)) < 7:
        return False
    return current.startswith(reported) or reported.startswith(current)


def _bots_for(trusted_logins: Mapping[str, frozenset[str]], login: str) -> frozenset[str]:
    wanted = login.casefold()
    for key, bots in trusted_logins.items():
        if key.casefold() == wanted:
            return frozenset(bots)
    return frozenset()


@dataclass(frozen=True)
class ReadyAt:
    head: str
    base: str | None


def ready_at(expected: Expected, comment_id: str, read: Read) -> ReadyAt | None:
    """The head a ready names (#503), as the PR's full sha when they still
    agree, and the PR's base; None when the handoff is not a ready."""
    if expected.kind != "ready":
        return None
    comment = read(f"repos/{expected.repo}/issues/comments/{comment_id}")
    try:
        fields = parse_comment(str(comment.get("body") or "")).as_dict()
    except HandoffError:
        return None
    if fields.get("kind") != "ready":
        return None
    match = _ISSUE_URL.fullmatch(str(comment.get("issue_url") or ""))
    if match is None:
        return None
    pull = _pull(match.group(1), int(match.group(2)), read)
    named = str(fields.get("head") or "")
    if pull is None:
        return ReadyAt(named, None)
    return ReadyAt(pull.sha if _same_head(named, pull.sha) else named, pull.base)
