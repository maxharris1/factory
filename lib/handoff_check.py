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
(live_section_problem). When a handoff carries a top-level `## Handoff delta`
JSON block, validate_handoff_delta checks fix entries, inline receipts and
reused receipt references read-only against lib/evidence/receipt.py while
treating blockquoted or fenced text as data (#4912). body_problems
runs the header and body checks alone, with no comment to read.
"""

from __future__ import annotations

import contextlib
import json
import math
import re
import sqlite3
import subprocess
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Literal
from urllib.parse import quote

from markdown_it import MarkdownIt
from markdown_it.token import Token

from lib.approve_rule import approve_refusal, open_blocking
from lib.brief import brief_kind
from lib.brief.common import BOTS, BriefError, detail_of, facts_of, fix_finding_ids
from lib.evidence.receipt import (
    VERSION as RECEIPT_VERSION,
    EvidenceReceipt,
    Verification,
    read_record as read_receipt_record,
    to_record as receipt_to_record,
    verify as verify_receipt,
)
from lib.evidence.scenarios import live_section_problem
from lib.github_actions import GH
from lib.handoff import HandoffError, parse_comment, plan_estimate, plan_estimate_text
from lib.intent_snapshot import IntentSnapshot
from lib.markdown_items import MARKDOWN, entries, list_item_leads
from lib.pr_title import validate_factory_pr_title
from lib.proof import Required, from_detail, missing
from lib.queue import Job, JobRequest, job_from_row
from lib.redact import redact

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

DELTA_VERSION = 1
_DELTA_HEADING = "handoff delta"
FixResult = Literal["pass", "fail", "blocked", "unverified"]
FIX_RESULTS = frozenset({"pass", "fail", "blocked", "unverified"})
ReceiptLookup = Mapping[str, EvidenceReceipt] | Iterable[EvidenceReceipt] | Callable[[str], EvidenceReceipt | None]

_DELTA_KEYS = frozenset({"version", "fixes", "receipts", "reused_receipts", "intent_revision"})
_FIX_KEYS = frozenset({"finding", "change", "result", "evidence_revision", "receipts", "intent_revision"})
_REUSED_RECEIPT_KEYS = frozenset(
    {"object_key", "sha256", "requirement_id", "tested_head", "intent_revision", "issue_key"}
)
_RECEIPT_REQUIRED_FIELDS = (
    "issue_key",
    "intent_revision",
    "requirement_id",
    "tested_head",
    "claim",
    "observation",
    "environment",
    "kind",
    "object_key",
    "sha256",
    "expires_at",
)
_RECEIPT_KEYS = frozenset({"version", *_RECEIPT_REQUIRED_FIELDS})
_FULL_SHA = re.compile(r"^[0-9a-f]{40}$")
_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_INTENT_REV = re.compile(r"^[0-9a-f]{16}$")
_REQ_ID = re.compile(r"^req-[0-9a-f]{12}(?:-[0-9]+)?$")
_RUN_ID = re.compile(r"^[0-9a-f]{32}$")
_OBJECT_KEY = re.compile(r"^[A-Za-z0-9._-]+(?:/[A-Za-z0-9._-]+)*$")
_QUERY_PARAM = re.compile(r"[?&]\S*=")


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
    fix_findings: tuple[str, ...] = ()


@dataclass(frozen=True)
class DeltaDiagnostic:
    field: str
    code: str
    message: str

    def format(self) -> str:
        return f"{self.field}: {self.message}"


@dataclass(frozen=True)
class FixDelta:
    finding: str
    change: str
    result: FixResult
    evidence_revision: str
    receipts: tuple[str, ...] = ()
    intent_revision: str | None = None


@dataclass(frozen=True)
class ReusedReceiptRef:
    object_key: str
    sha256: str
    requirement_id: str
    tested_head: str | None = None
    intent_revision: str | None = None
    issue_key: str | None = None


@dataclass(frozen=True)
class HandoffDelta:
    version: int = DELTA_VERSION
    fixes: tuple[FixDelta, ...] = ()
    receipts: tuple[EvidenceReceipt, ...] = ()
    reused_receipts: tuple[ReusedReceiptRef, ...] = ()
    intent_revision: str | None = None


@dataclass(frozen=True)
class ReceiptContext:
    snapshot: IntentSnapshot
    head: str
    fetch: Callable[[str], bytes | None]
    now: int
    known_receipts: ReceiptLookup | None = None


@dataclass(frozen=True)
class DeltaValidation:
    present: bool
    delta: HandoffDelta | None
    verified_receipts: tuple[Verification, ...]
    diagnostics: tuple[DeltaDiagnostic, ...]

    @property
    def ok(self) -> bool:
        return not self.diagnostics

    @property
    def is_legacy(self) -> bool:
        return not self.present

    @property
    def problems(self) -> list[str]:
        return [item.format() for item in self.diagnostics]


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
        fix_findings=fix_finding_ids(detail) if job.request.action == "fix" else (),
    )


def _ids(found: Iterable[object], shape: re.Pattern[str]) -> tuple[str, ...]:
    return tuple(dict.fromkeys(item for item in found if isinstance(item, str) and shape.fullmatch(item)))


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
    fix_findings = payload.get("fix_findings")
    if fix_findings is not None:
        if not isinstance(fix_findings, list) or not all(isinstance(item, str) for item in fix_findings):
            raise ExpectedError("brief ## Job data 'fix_findings' must be a list of strings or null")
        detail_map["evidence"] = {"findings": {"findings": [{"id": item, "text": item} for item in fix_findings]}}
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


def turned_down(connection: sqlite3.Connection, job: Job, comment_id: str) -> str | None:
    """Why a review cannot finish with a verdict the dispatcher already turned
    down: it was judged once and is not read again, so the reviewer must post
    its own. None for every other handoff."""
    if job.request.action != "review":
        return None
    known = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'handled_comments'"
    ).fetchone()
    row = known and connection.execute(
        "SELECT outcome FROM handled_comments WHERE repo = ? AND ticket_id = ? AND comment_id = ?",
        (job.request.repo.lower(), job.request.ticket_id, comment_id),
    ).fetchone()
    if row is None or row[0] not in ("rejected-approve-author", "rejected-unregistered-verdict"):
        return None
    return f"comment {comment_id} was already handled as {row[0]}: post a new verdict for this review"


def problems(
    expected: Expected,
    comment_id: str,
    read: Read,
    trusted_logins: Mapping[str, frozenset[str]],
    *,
    receipt_context: ReceiptContext | None = None,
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
        receipt_context=receipt_context,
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
    if receipt_context is None and pull is not None and _FULL_SHA.fullmatch(pull.sha) and check.delta is not None:
        found.extend(_delta_head_problems(check.delta, pull.sha))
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
    receipt_context: ReceiptContext | None = None,
) -> list[str]:
    """Why a handoff body does not fit the job, as `orch job done` checks it,
    without the comment's repo, PR, author and PR-head checks."""
    return _check_body(
        expected,
        body,
        posted_at=posted_at,
        subject=subject,
        receipt_context=receipt_context,
    ).problems


@dataclass(frozen=True)
class _BodyCheck:
    problems: list[str]
    ready_head: str | None = None
    delta: HandoffDelta | None = None


def _check_body(
    expected: Expected,
    handoff_text: str,
    *,
    posted_at: float | None,
    subject: str,
    receipt_context: ReceiptContext | None = None,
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
    delta_head = receipt_context.head if receipt_context is not None else fields.get("head") or expected.head
    delta_now = (
        receipt_context.now
        if receipt_context is not None
        else (math.floor(posted_at) if posted_at is not None else None)
    )
    delta_check = validate_handoff_delta(
        handoff.body,
        snapshot=receipt_context.snapshot if receipt_context is not None else None,
        head=delta_head,
        fetch=receipt_context.fetch if receipt_context is not None else None,
        now=delta_now,
        known_receipts=receipt_context.known_receipts if receipt_context is not None else None,
        expected_findings=expected.fix_findings if kind == "ready" else (),
        require_fix=False,
    )
    found.extend(delta_check.problems)
    return _BodyCheck(found, fields["head"] if kind == "ready" else None, delta_check.delta)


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
    number: int | None = None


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
    head = pull.sha if _same_head(named, pull.sha) else named
    return ReadyAt(head, pull.base, int(match.group(2)))


def delta_to_record(delta: HandoffDelta) -> dict[str, object]:
    if type(delta) is not HandoffDelta:
        raise TypeError("expected a handoff delta")
    if type(delta.version) is not int or delta.version != DELTA_VERSION:
        raise ValueError("unsupported handoff delta version")
    record: dict[str, object] = {"version": delta.version}
    if delta.intent_revision is not None:
        record["intent_revision"] = delta.intent_revision
    if delta.fixes:
        record["fixes"] = [
            {
                "finding": fix.finding,
                "change": fix.change,
                "result": fix.result,
                "evidence_revision": fix.evidence_revision,
                **({"receipts": list(fix.receipts)} if fix.receipts else {}),
                **({"intent_revision": fix.intent_revision} if fix.intent_revision is not None else {}),
            }
            for fix in delta.fixes
        ]
    if delta.receipts:
        record["receipts"] = [receipt_to_record(receipt) for receipt in delta.receipts]
    if delta.reused_receipts:
        record["reused_receipts"] = [
            {
                "object_key": ref.object_key,
                "sha256": ref.sha256,
                "requirement_id": ref.requirement_id,
                **({"tested_head": ref.tested_head} if ref.tested_head is not None else {}),
                **({"intent_revision": ref.intent_revision} if ref.intent_revision is not None else {}),
                **({"issue_key": ref.issue_key} if ref.issue_key is not None else {}),
            }
            for ref in delta.reused_receipts
        ]
    return record


def format_handoff_delta(delta: HandoffDelta) -> str:
    encoded = json.dumps(delta_to_record(delta), indent=2)
    return f"## Handoff delta\n```json\n{encoded}\n```\n"


def validate_handoff_delta(
    body: str,
    *,
    snapshot: IntentSnapshot | None = None,
    head: str | None = None,
    fetch: Callable[[str], bytes | None] | None = None,
    now: int | None = None,
    known_receipts: ReceiptLookup | None = None,
    expected_findings: Iterable[str] = (),
    require_fix: bool = False,
) -> DeltaValidation:
    markdown_body, header_head = _split_handoff_body(body)
    effective_head = head if head is not None else header_head
    section_tokens, extract_error = _extract_delta_section(markdown_body)
    if extract_error is not None:
        return DeltaValidation(True, None, (), (extract_error,))
    if section_tokens is None:
        if require_fix:
            return DeltaValidation(
                False,
                None,
                (),
                (DeltaDiagnostic("delta", "missing-delta", "fix handoff is missing a ## Handoff delta section"),),
            )
        return DeltaValidation(False, None, (), ())

    payload, json_error = _parse_delta_payload(section_tokens)
    if json_error is not None:
        return DeltaValidation(True, None, (), (json_error,))
    assert payload is not None

    diagnostics: list[DeltaDiagnostic] = [
        DeltaDiagnostic(f"delta.{key}", "invalid-field", f"unknown handoff delta field {key!r}")
        for key in sorted(set(payload) - _DELTA_KEYS)
    ]
    if "version" not in payload:
        diagnostics.append(DeltaDiagnostic("delta.version", "missing-field", "missing required delta field 'version'"))
    elif type(payload["version"]) is not int or payload["version"] != DELTA_VERSION:
        diagnostics.append(
            DeltaDiagnostic("delta.version", "invalid-field", f"unsupported handoff delta version (expected {DELTA_VERSION})")
        )

    intent_revision = _optional_intent_revision(payload, "delta", snapshot, diagnostics)
    lookup = _freeze_receipt_lookup(known_receipts)
    seen_pairs: set[tuple[str, str]] = set()
    declared_by_key: dict[str, list[EvidenceReceipt | None]] = {}
    verified: list[Verification] = []
    parsed_receipts: list[EvidenceReceipt] = []
    parsed_reused: list[ReusedReceiptRef] = []

    raw_receipts = _expect_list(payload, "receipts", "receipt objects", diagnostics)
    for idx, raw in enumerate(raw_receipts):
        prefix = f"receipts[{idx}]"
        raw_key = raw.get("object_key") if isinstance(raw, dict) and isinstance(raw.get("object_key"), str) else None
        receipt, entry_diags = _parse_inline_receipt(raw, prefix)
        if entry_diags:
            diagnostics.extend(entry_diags)
            if raw_key is not None:
                declared_by_key.setdefault(raw_key, []).append(None)
            continue
        assert receipt is not None
        if not _claim_receipt_pair(seen_pairs, receipt.object_key, receipt.requirement_id, prefix, diagnostics):
            declared_by_key.setdefault(receipt.object_key, []).append(None)
            continue
        parsed_receipts.append(receipt)
        _record_verified(
            receipt, prefix, snapshot=snapshot, head=effective_head, fetch=fetch, now=now,
            diagnostics=diagnostics, verified=verified, declared_by_key=declared_by_key,
        )

    raw_reused = _expect_list(payload, "reused_receipts", "reused receipt references", diagnostics)
    for idx, raw in enumerate(raw_reused):
        prefix = f"reused_receipts[{idx}]"
        raw_key = raw.get("object_key") if isinstance(raw, dict) and isinstance(raw.get("object_key"), str) else None
        ref, ref_diags = _parse_reused_receipt(raw, prefix)
        if ref_diags:
            diagnostics.extend(ref_diags)
            if raw_key is not None:
                declared_by_key.setdefault(raw_key, []).append(None)
            continue
        assert ref is not None
        if not _claim_receipt_pair(seen_pairs, ref.object_key, ref.requirement_id, prefix, diagnostics):
            declared_by_key.setdefault(ref.object_key, []).append(None)
            continue
        parsed_reused.append(ref)
        resolved, resolve_diags = _resolve_reused_receipt(ref, prefix, lookup)
        if resolve_diags:
            diagnostics.extend(resolve_diags)
            declared_by_key.setdefault(ref.object_key, []).append(None)
            continue
        assert resolved is not None
        _record_verified(
            resolved, prefix, snapshot=snapshot, head=effective_head, fetch=fetch, now=now,
            diagnostics=diagnostics, verified=verified, declared_by_key=declared_by_key,
        )

    fixes_field_invalid = "fixes" in payload and not isinstance(payload["fixes"], list)
    raw_fixes = _expect_list(payload, "fixes", "fix updates", diagnostics)
    parsed_fixes: list[FixDelta] = []
    for idx, raw in enumerate(raw_fixes):
        prefix = f"fixes[{idx}]"
        fix, fix_diags = _parse_fix_entry(raw, prefix)
        if fix_diags:
            diagnostics.extend(fix_diags)
            continue
        assert fix is not None
        parsed_fixes.append(fix)
        _validate_fix_links(fix, prefix, snapshot, effective_head, declared_by_key, diagnostics)

    if require_fix and not fixes_field_invalid and not raw_fixes:
        diagnostics.append(
            DeltaDiagnostic("fixes", "missing-field", "fix handoff delta must include at least one entry in 'fixes'")
        )

    wanted = tuple(dict.fromkeys(item for item in expected_findings if isinstance(item, str) and item.strip()))
    if wanted:
        named = {fix.finding.casefold() for fix in parsed_fixes}
        omitted = [item for item in wanted if item.casefold() not in named]
        if omitted:
            diagnostics.append(
                DeltaDiagnostic("fixes", "missing-finding", f"fix delta omits original finding {', '.join(omitted)}")
            )

    if not diagnostics and not parsed_fixes and not parsed_receipts and not parsed_reused:
        diagnostics.append(
            DeltaDiagnostic("delta", "missing-proof", "handoff delta must include at least one fix, receipt, or reused_receipt")
        )

    delta = (
        HandoffDelta(
            version=DELTA_VERSION,
            fixes=tuple(parsed_fixes),
            receipts=tuple(parsed_receipts),
            reused_receipts=tuple(parsed_reused),
            intent_revision=intent_revision,
        )
        if not diagnostics
        else None
    )
    return DeltaValidation(True, delta, tuple(verified), tuple(diagnostics))


def _expect_list(
    payload: Mapping[str, object], key: str, desc: str, diagnostics: list[DeltaDiagnostic]
) -> list[object]:
    raw = payload.get(key, [])
    if isinstance(raw, list):
        return raw
    diagnostics.append(DeltaDiagnostic(key, "invalid-field", f"{key!r} must be a list of {desc}"))
    return []


def _claim_receipt_pair(
    seen: set[tuple[str, str]],
    object_key: str,
    requirement_id: str,
    prefix: str,
    diagnostics: list[DeltaDiagnostic],
) -> bool:
    pair = (object_key, requirement_id)
    if pair in seen:
        diagnostics.append(
            DeltaDiagnostic(f"{prefix}.object_key", "duplicate-receipt", f"duplicate receipt for {object_key!r}")
        )
        return False
    seen.add(pair)
    return True


def _record_verified(
    receipt: EvidenceReceipt,
    prefix: str,
    *,
    snapshot: IntentSnapshot | None,
    head: str | None,
    fetch: Callable[[str], bytes | None] | None,
    now: int | None,
    diagnostics: list[DeltaDiagnostic],
    verified: list[Verification],
    declared_by_key: dict[str, list[EvidenceReceipt | None]],
) -> None:
    check, verify_diags = _verify_delta_receipt(receipt, prefix, snapshot=snapshot, head=head, fetch=fetch, now=now)
    if verify_diags:
        diagnostics.extend(verify_diags)
        declared_by_key.setdefault(receipt.object_key, []).append(None)
        return
    if check is not None:
        verified.append(check)
    declared_by_key.setdefault(receipt.object_key, []).append(receipt)


def _validate_fix_links(
    fix: FixDelta,
    prefix: str,
    snapshot: IntentSnapshot | None,
    effective_head: str | None,
    declared_by_key: Mapping[str, list[EvidenceReceipt | None]],
    diagnostics: list[DeltaDiagnostic],
) -> None:
    if fix.intent_revision is not None and snapshot is not None and fix.intent_revision != snapshot.revision:
        diagnostics.append(
            DeltaDiagnostic(
                f"{prefix}.intent_revision",
                "wrong-revision",
                f"fix intent_revision {fix.intent_revision} does not match current intent snapshot {snapshot.revision}",
            )
        )
    if fix.result == "pass":
        if effective_head is not None and not _head_matches(fix.evidence_revision, effective_head):
            diagnostics.append(
                DeltaDiagnostic(
                    f"{prefix}.evidence_revision",
                    "stale-revision",
                    f"passing fix evidence_revision {fix.evidence_revision} does not match current head {effective_head}",
                )
            )
        if not fix.receipts:
            diagnostics.append(
                DeltaDiagnostic(
                    f"{prefix}.receipts",
                    "missing-proof",
                    f"passing fix for {fix.finding} must reference at least one verified receipt",
                )
            )
    for j, key in enumerate(fix.receipts):
        declared = declared_by_key.get(key)
        if not declared:
            diagnostics.append(
                DeltaDiagnostic(
                    f"{prefix}.receipts[{j}]",
                    "unresolved-receipt",
                    f"receipt {key!r} is not declared in delta 'receipts' or 'reused_receipts'",
                )
            )
        elif fix.result == "pass" and any(item is None for item in declared):
            diagnostics.append(
                DeltaDiagnostic(
                    f"{prefix}.receipts[{j}]",
                    "unverified-pass",
                    f"passing fix for {fix.finding} cannot claim pass with unverified receipt {key!r}",
                )
            )
        elif fix.result == "pass" and any(item.tested_head != fix.evidence_revision for item in declared if item is not None):
            diagnostics.append(
                DeltaDiagnostic(
                    f"{prefix}.receipts[{j}]",
                    "stale-receipt",
                    f"receipt {key!r} tested_head does not match fix evidence_revision {fix.evidence_revision}",
                )
            )


def _split_handoff_body(text: str) -> tuple[str, str | None]:
    try:
        handoff = parse_comment(text)
    except HandoffError:
        return text, None
    return handoff.body, handoff.as_dict().get("head")


def _extract_delta_section(body: str) -> tuple[list[Token] | None, DeltaDiagnostic | None]:
    try:
        tokens = _MARKDOWN.parse(body)
    except RecursionError:
        return None, DeltaDiagnostic("delta", "malformed", "handoff markdown is too deeply nested")
    found: list[Token] | None = None
    active_start: int | None = None
    for i, token in enumerate(tokens):
        if token.type != "heading_open" or token.level != 0 or token.tag not in ("h1", "h2"):
            continue
        if active_start is not None:
            found = tokens[active_start:i]
            active_start = None
        title = tokens[i + 1].content.strip().casefold() if i + 1 < len(tokens) and tokens[i + 1].type == "inline" else ""
        if token.tag == "h2" and title == _DELTA_HEADING:
            if found is not None:
                return None, DeltaDiagnostic("delta", "duplicate-section", "handoff has duplicate ## Handoff delta section")
            close = i + 2 if i + 2 < len(tokens) and tokens[i + 2].type == "heading_close" else i + 1
            active_start = close + 1
    if active_start is not None:
        found = tokens[active_start:]
    return found, None


def _reject_json_constant(constant: str) -> object:
    raise ValueError(f"invalid JSON constant {constant!r}")


def _parse_delta_payload(tokens: list[Token]) -> tuple[dict[str, object] | None, DeltaDiagnostic | None]:
    fences = [token for token in tokens if token.type == "fence" and token.level == 0]
    if len(fences) != 1:
        message = (
            "## Handoff delta must contain one JSON fenced block"
            if not fences
            else f"## Handoff delta must contain exactly one JSON fenced block, found {len(fences)}"
        )
        return None, DeltaDiagnostic("delta", "malformed", message)
    info = fences[0].info.strip().split(None, 1)[0].lower() if fences[0].info.strip() else ""
    if info not in ("", "json"):
        return None, DeltaDiagnostic("delta", "malformed", "## Handoff delta fence must be JSON")
    try:
        payload = json.loads(fences[0].content, parse_constant=_reject_json_constant)
    except (ValueError, RecursionError):
        return None, DeltaDiagnostic("delta", "malformed", "## Handoff delta fence is not valid JSON")
    if not isinstance(payload, dict):
        return None, DeltaDiagnostic("delta", "malformed", "## Handoff delta JSON must be an object")
    return payload, None


def _delta_text_problem(value: object, label: str) -> str | None:
    if not isinstance(value, str) or not value.strip() or not value.isprintable():
        return f"{label} must be a non-empty single line"
    if "//" in value or _QUERY_PARAM.search(value) or redact(value) != value:
        return f"{label} must omit links and credentials"
    return None


def _object_key_problem(value: object) -> str | None:
    if not isinstance(value, str) or ".." in value or not _OBJECT_KEY.fullmatch(value):
        return "expected a relative storage object key"
    for part in value.split("/"):
        if part == "." or (not _RUN_ID.fullmatch(part) and redact(part) != part):
            return "invalid storage object key component"
    return None


def _optional_intent_revision(
    payload: Mapping[str, object],
    prefix: str,
    snapshot: IntentSnapshot | None,
    diagnostics: list[DeltaDiagnostic],
) -> str | None:
    raw = payload.get("intent_revision")
    if raw is None:
        return None
    if not isinstance(raw, str) or not _INTENT_REV.fullmatch(raw):
        diagnostics.append(
            DeltaDiagnostic(f"{prefix}.intent_revision", "invalid-field", "intent_revision must be a 16-character hex string")
        )
        return None
    if snapshot is not None and raw != snapshot.revision:
        diagnostics.append(
            DeltaDiagnostic(
                f"{prefix}.intent_revision",
                "wrong-revision",
                f"intent_revision {raw} does not match current intent snapshot {snapshot.revision}",
            )
        )
    return raw


def _parse_inline_receipt(raw: object, prefix: str) -> tuple[EvidenceReceipt | None, list[DeltaDiagnostic]]:
    if not isinstance(raw, dict):
        return None, [DeltaDiagnostic(prefix, "malformed", "receipt entry must be a JSON object")]
    found: list[DeltaDiagnostic] = []
    if "version" not in raw:
        found.append(DeltaDiagnostic(f"{prefix}.version", "missing-field", "missing required receipt field 'version'"))
    elif type(raw["version"]) is not int or raw["version"] != RECEIPT_VERSION:
        found.append(
            DeltaDiagnostic(
                f"{prefix}.version", "invalid-field", f"unsupported evidence receipt version (expected {RECEIPT_VERSION})"
            )
        )
    for key in sorted(set(raw) - _RECEIPT_KEYS):
        found.append(DeltaDiagnostic(f"{prefix}.{key}", "invalid-field", f"unknown receipt field {key!r}"))
    for name in _RECEIPT_REQUIRED_FIELDS:
        if name not in raw:
            found.append(DeltaDiagnostic(f"{prefix}.{name}", "missing-field", f"missing required receipt field {name!r}"))
    for name in ("issue_key", "claim", "observation", "environment"):
        if name in raw and (problem := _delta_text_problem(raw[name], name)) is not None:
            found.append(DeltaDiagnostic(f"{prefix}.{name}", "invalid-field", problem))
    if "object_key" in raw and (problem := _object_key_problem(raw["object_key"])) is not None:
        found.append(DeltaDiagnostic(f"{prefix}.object_key", "invalid-field", problem))
    for name, pattern, desc in (
        ("intent_revision", _INTENT_REV, "16-character hex string"),
        ("requirement_id", _REQ_ID, "req-<12-hex> identifier"),
        ("tested_head", _FULL_SHA, "40-character lowercase hex commit SHA"),
        ("sha256", _SHA256, "64-character lowercase hex SHA-256 digest"),
    ):
        if name in raw and (not isinstance(raw[name], str) or not pattern.fullmatch(raw[name])):
            found.append(DeltaDiagnostic(f"{prefix}.{name}", "invalid-field", f"{name} must be a {desc}"))
    if "kind" in raw and raw["kind"] not in ("test-result", "screenshot"):
        found.append(DeltaDiagnostic(f"{prefix}.kind", "invalid-field", "kind must be 'test-result' or 'screenshot'"))
    if "expires_at" in raw and raw["expires_at"] is not None and type(raw["expires_at"]) is not int:
        found.append(DeltaDiagnostic(f"{prefix}.expires_at", "invalid-field", "expires_at must be Unix seconds or null"))
    if found:
        return None, found
    try:
        return read_receipt_record(raw), []
    except ValueError:
        return None, [DeltaDiagnostic(prefix, "malformed", "receipt record failed schema validation")]


def _parse_reused_receipt(raw: object, prefix: str) -> tuple[ReusedReceiptRef | None, list[DeltaDiagnostic]]:
    if not isinstance(raw, dict):
        return None, [DeltaDiagnostic(prefix, "malformed", "reused receipt entry must be a JSON object")]
    found = [
        DeltaDiagnostic(f"{prefix}.{key}", "invalid-field", f"unknown reused receipt field {key!r}")
        for key in sorted(set(raw) - _REUSED_RECEIPT_KEYS)
    ]
    if "object_key" not in raw:
        found.append(DeltaDiagnostic(f"{prefix}.object_key", "missing-field", "missing required reused receipt field 'object_key'"))
    elif (problem := _object_key_problem(raw["object_key"])) is not None:
        found.append(DeltaDiagnostic(f"{prefix}.object_key", "invalid-field", problem))
    for name, pattern, desc, required in (
        ("sha256", _SHA256, "64-character lowercase hex SHA-256 digest", True),
        ("requirement_id", _REQ_ID, "req-<12-hex> identifier", True),
        ("tested_head", _FULL_SHA, "40-character lowercase hex commit SHA", False),
        ("intent_revision", _INTENT_REV, "16-character hex string", False),
    ):
        if name not in raw:
            if required:
                found.append(
                    DeltaDiagnostic(f"{prefix}.{name}", "missing-field", f"missing required reused receipt field {name!r}")
                )
        elif raw[name] is not None or required:
            if not isinstance(raw[name], str) or not pattern.fullmatch(raw[name]):
                found.append(DeltaDiagnostic(f"{prefix}.{name}", "invalid-field", f"{name} must be a {desc}"))
    issue_key = raw.get("issue_key")
    if issue_key is not None and (problem := _delta_text_problem(issue_key, "issue_key")) is not None:
        found.append(DeltaDiagnostic(f"{prefix}.issue_key", "invalid-field", problem))
    if found:
        return None, found
    return (
        ReusedReceiptRef(
            object_key=str(raw["object_key"]),
            sha256=str(raw["sha256"]),
            requirement_id=str(raw["requirement_id"]),
            tested_head=raw.get("tested_head") if isinstance(raw.get("tested_head"), str) else None,
            intent_revision=raw.get("intent_revision") if isinstance(raw.get("intent_revision"), str) else None,
            issue_key=issue_key if isinstance(issue_key, str) else None,
        ),
        [],
    )


def _freeze_receipt_lookup(
    known_receipts: ReceiptLookup | None,
) -> Mapping[str, EvidenceReceipt] | tuple[EvidenceReceipt, ...] | Callable[[str], EvidenceReceipt | None] | None:
    if known_receipts is None or isinstance(known_receipts, Mapping) or callable(known_receipts):
        return known_receipts
    return tuple(known_receipts)


def _lookup_reused_receipt(
    ref: ReusedReceiptRef,
    lookup: Mapping[str, EvidenceReceipt] | tuple[EvidenceReceipt, ...] | Callable[[str], EvidenceReceipt | None] | None,
) -> EvidenceReceipt | None:
    if lookup is None:
        return None
    if isinstance(lookup, Mapping):
        candidate = lookup.get(ref.object_key)
        return candidate if type(candidate) is EvidenceReceipt else None
    if callable(lookup):
        candidate = lookup(ref.object_key)
        return candidate if type(candidate) is EvidenceReceipt else None
    fallback: EvidenceReceipt | None = None
    for item in lookup:
        if type(item) is not EvidenceReceipt or item.object_key != ref.object_key:
            continue
        if item.requirement_id == ref.requirement_id:
            return item
        if fallback is None:
            fallback = item
    return fallback


def _resolve_reused_receipt(
    ref: ReusedReceiptRef,
    prefix: str,
    lookup: Mapping[str, EvidenceReceipt] | tuple[EvidenceReceipt, ...] | Callable[[str], EvidenceReceipt | None] | None,
) -> tuple[EvidenceReceipt | None, list[DeltaDiagnostic]]:
    resolved = _lookup_reused_receipt(ref, lookup)
    if resolved is None:
        return None, [
            DeltaDiagnostic(
                f"{prefix}.object_key", "unresolved-receipt", f"reused receipt {ref.object_key!r} could not be resolved"
            )
        ]
    mismatches = [
        DeltaDiagnostic(f"{prefix}.{name}", "receipt-mismatch", f"reused receipt {name} does not match resolved receipt")
        for name in ("object_key", "sha256", "requirement_id", "tested_head", "intent_revision", "issue_key")
        if (claimed := getattr(ref, name)) is not None and getattr(resolved, name) != claimed
    ]
    return (None, mismatches) if mismatches else (resolved, [])


def _receipt_metadata_diagnostics(
    receipt: EvidenceReceipt,
    prefix: str,
    *,
    snapshot: IntentSnapshot | None,
    head: str | None,
    now: int | None,
) -> list[DeltaDiagnostic]:
    found: list[DeltaDiagnostic] = []
    if head is not None and not _head_matches(receipt.tested_head, head):
        found.append(
            DeltaDiagnostic(
                f"{prefix}.tested_head",
                "stale-receipt",
                f"receipt tested_head {receipt.tested_head} does not match current head {head}",
            )
        )
    if snapshot is not None:
        if receipt.intent_revision != snapshot.revision:
            found.append(
                DeltaDiagnostic(
                    f"{prefix}.intent_revision",
                    "wrong-revision",
                    f"receipt intent_revision {receipt.intent_revision} does not match current intent snapshot {snapshot.revision}",
                )
            )
        if receipt.issue_key != snapshot.issue_key:
            found.append(
                DeltaDiagnostic(
                    f"{prefix}.issue_key",
                    "wrong-criterion",
                    f"receipt issue_key {receipt.issue_key!r} does not match snapshot issue {snapshot.issue_key!r}",
                )
            )
        elif not any(req.id == receipt.requirement_id for req in snapshot.requirements):
            found.append(
                DeltaDiagnostic(
                    f"{prefix}.requirement_id",
                    "wrong-criterion",
                    f"receipt requirement_id {receipt.requirement_id!r} is not in current intent snapshot",
                )
            )
    if now is not None and receipt.expires_at is not None and now >= receipt.expires_at:
        found.append(
            DeltaDiagnostic(
                f"{prefix}.expires_at", "expired-receipt", f"receipt expired at {receipt.expires_at} (now={now})"
            )
        )
    return found


def _verify_delta_receipt(
    receipt: EvidenceReceipt,
    prefix: str,
    *,
    snapshot: IntentSnapshot | None,
    head: str | None,
    fetch: Callable[[str], bytes | None] | None,
    now: int | None,
) -> tuple[Verification | None, list[DeltaDiagnostic]]:
    if snapshot is None or head is None or fetch is None:
        return None, _receipt_metadata_diagnostics(receipt, prefix, snapshot=snapshot, head=head, now=now)
    if now is None:
        if receipt.expires_at is not None:
            return None, [
                DeltaDiagnostic(f"{prefix}.expires_at", "expired-receipt", "cannot verify receipt expiry without current timestamp")
            ]
        effective_now = 0
    else:
        effective_now = now
    if len(head) != 40 and not _same_head(receipt.tested_head, head):
        return None, _receipt_metadata_diagnostics(receipt, prefix, snapshot=snapshot, head=head, now=effective_now)
    target_head = head if len(head) == 40 else receipt.tested_head
    check = verify_receipt(receipt, snapshot=snapshot, head=target_head, fetch=fetch, now=effective_now)
    if check.status == "verified":
        return check, []
    if check.status == "absent":
        return None, [
            DeltaDiagnostic(f"{prefix}.object_key", "absent-artifact", f"receipt artifact {receipt.object_key!r} is absent from storage")
        ]
    if check.status == "digest-mismatch":
        return None, [
            DeltaDiagnostic(f"{prefix}.sha256", "digest-mismatch", f"receipt artifact {receipt.object_key!r} does not match declared sha256")
        ]
    return None, _receipt_metadata_diagnostics(receipt, prefix, snapshot=snapshot, head=head, now=effective_now)


def _parse_fix_entry(raw: object, prefix: str) -> tuple[FixDelta | None, list[DeltaDiagnostic]]:
    if not isinstance(raw, dict):
        return None, [DeltaDiagnostic(prefix, "invalid-field", "fix entry must be a JSON object")]
    found = [
        DeltaDiagnostic(f"{prefix}.{key}", "invalid-field", f"unknown fix field {key!r}")
        for key in sorted(set(raw) - _FIX_KEYS)
    ]
    for name, missing_msg in (
        ("finding", "fix must name the original finding (e.g. 'f-1')"),
        ("change", "fix must name the attempted change"),
    ):
        if raw.get(name) is None:
            found.append(DeltaDiagnostic(f"{prefix}.{name}", "missing-field", missing_msg))
        elif (problem := _delta_text_problem(raw[name], name)) is not None:
            found.append(DeltaDiagnostic(f"{prefix}.{name}", "invalid-field", problem))
    if raw.get("result") is None:
        found.append(
            DeltaDiagnostic(f"{prefix}.result", "missing-field", "fix must name the result ('pass', 'fail', 'blocked', or 'unverified')")
        )
    elif not isinstance(raw["result"], str) or raw["result"] not in FIX_RESULTS:
        found.append(
            DeltaDiagnostic(f"{prefix}.result", "invalid-field", "result must be one of 'pass', 'fail', 'blocked', 'unverified'")
        )
    if raw.get("evidence_revision") is None:
        found.append(
            DeltaDiagnostic(f"{prefix}.evidence_revision", "missing-field", "fix must name the 40-character evidence revision")
        )
    elif not isinstance(raw["evidence_revision"], str) or not _FULL_SHA.fullmatch(raw["evidence_revision"]):
        found.append(
            DeltaDiagnostic(
                f"{prefix}.evidence_revision", "invalid-field", "evidence_revision must be a 40-character lowercase hex commit SHA"
            )
        )
    raw_refs = raw.get("receipts")
    receipt_refs: list[str] = []
    if raw_refs is not None:
        if not isinstance(raw_refs, list):
            found.append(DeltaDiagnostic(f"{prefix}.receipts", "invalid-field", "'receipts' must be a list of receipt object keys"))
        else:
            for j, item in enumerate(raw_refs):
                if (problem := _object_key_problem(item)) is not None:
                    found.append(DeltaDiagnostic(f"{prefix}.receipts[{j}]", "invalid-field", problem))
                else:
                    assert isinstance(item, str)
                    receipt_refs.append(item)
    intent_revision = raw.get("intent_revision")
    if intent_revision is not None and (not isinstance(intent_revision, str) or not _INTENT_REV.fullmatch(intent_revision)):
        found.append(
            DeltaDiagnostic(f"{prefix}.intent_revision", "invalid-field", "intent_revision must be a 16-character hex string")
        )
    if found:
        return None, found
    return (
        FixDelta(
            finding=str(raw["finding"]).strip(),
            change=str(raw["change"]).strip(),
            result=raw["result"],
            evidence_revision=str(raw["evidence_revision"]),
            receipts=tuple(receipt_refs),
            intent_revision=intent_revision if isinstance(intent_revision, str) else None,
        ),
        [],
    )


def _head_matches(full_sha: str, current: str) -> bool:
    return full_sha == current if len(current) == 40 else _same_head(full_sha, current)


def _delta_head_problems(delta: HandoffDelta, pull_sha: str) -> list[str]:
    found: list[str] = []
    for i, fix in enumerate(delta.fixes):
        if fix.result == "pass" and fix.evidence_revision != pull_sha:
            found.append(
                f"fixes[{i}].evidence_revision: passing fix evidence_revision {fix.evidence_revision} "
                f"does not match PR head {pull_sha}"
            )
    for i, receipt in enumerate(delta.receipts):
        if receipt.tested_head != pull_sha:
            found.append(
                f"receipts[{i}].tested_head: receipt tested_head {receipt.tested_head} does not match PR head {pull_sha}"
            )
    return found
