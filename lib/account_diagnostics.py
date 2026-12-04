"""Redacted per-(account, device) diagnostics buffer for zero-SSH debugging in Mission Control.

Every transcript or detail saved here is scrubbed through ``lib.redact_output.redact_output``
and clipped to bounded lines/bytes. Raw credentials, emails, org IDs, and full fingerprints
are never stored or returned.
"""

from __future__ import annotations

import hashlib
import re
import sqlite3

from lib import epoch
from dataclasses import dataclass

from lib.redact_output import redact_output

TABLE = "account_diagnostics"
MAX_LINES = 30
MAX_OUTPUT_BYTES = 2048
MAX_DETAIL_CHARS = 200
MAX_VERSION_CHARS = 64
_SAFE_FP = re.compile(r"^[0-9a-f]{1,64}$")
_SAFE_SOURCE = frozenset({"doctor", "signin", "smoke", "bootstrap", "reset"})
_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")
_EMAIL = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
_UUID = re.compile(r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b")
_ORG_ID = re.compile(r"\borg[_-][A-Za-z0-9_-]{4,}\b")
_LONG_HEX = re.compile(r"\b[0-9a-fA-F]{12,}\b")
_URL = re.compile(r"https?://[^\s'\"<>]+")
_BEARER = re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]+")
_KV_SECRET = re.compile(r"(?i)\b(?:token|credential|secret|api[_-]?key|password|authorization)\s*[=:]\s*[^\s,;\"']+")

_SCHEMA = f"""
CREATE TABLE IF NOT EXISTS {TABLE} (
    account TEXT NOT NULL,
    device TEXT NOT NULL,
    updated_at REAL NOT NULL,
    source TEXT NOT NULL,
    exit_code INTEGER,
    cli_version TEXT NOT NULL DEFAULT '',
    fingerprint_short TEXT NOT NULL DEFAULT '',
    gh_status TEXT NOT NULL DEFAULT '',
    detail TEXT NOT NULL DEFAULT '',
    redacted_output TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (account, device)
)
"""


@dataclass(frozen=True)
class Diagnostic:
    account: str
    device: str
    updated_at: float
    source: str
    exit_code: int | None
    cli_version: str
    fingerprint_short: str
    gh_status: str
    detail: str
    redacted_output: str


def ensure_table(connection: sqlite3.Connection) -> None:
    connection.execute(_SCHEMA)


def scrub_text(text: str, *, max_lines: int = MAX_LINES, max_bytes: int = MAX_OUTPUT_BYTES) -> str:
    if not text:
        return ""
    cleaned = _CONTROL.sub("", redact_output(text))
    cleaned = _URL.sub("[redacted-url]", cleaned)
    cleaned = _BEARER.sub("Bearer [redacted]", cleaned)
    cleaned = _KV_SECRET.sub("[redacted]", cleaned)
    cleaned = _EMAIL.sub("[redacted]", cleaned)
    cleaned = _UUID.sub("[redacted]", cleaned)
    cleaned = _ORG_ID.sub("[redacted]", cleaned)
    cleaned = _LONG_HEX.sub("[redacted]", cleaned)
    lines = cleaned.splitlines()[-max_lines:]
    joined = "\n".join(lines).strip()
    encoded = joined.encode("utf-8")
    if len(encoded) > max_bytes:
        joined = encoded[-max_bytes:].decode("utf-8", errors="ignore")
    return joined


def short_fingerprint(fingerprint: str | None) -> str:
    if not isinstance(fingerprint, str):
        return ""
    fp = fingerprint.strip().lower()
    if not _SAFE_FP.fullmatch(fp):
        return ""
    return hashlib.sha256(fp.encode("utf-8")).hexdigest()[:8]


def record(
    connection: sqlite3.Connection,
    *,
    account: str,
    device: str,
    now: float,
    source: str,
    exit_code: int | None = None,
    cli_version: str = "",
    fingerprint: str | None = None,
    gh_status: str = "",
    detail: str = "",
    raw_output: str | bytes = "",
) -> Diagnostic:
    ensure_table(connection)
    safe_source = source if source in _SAFE_SOURCE else "doctor"
    text = raw_output.decode("utf-8", errors="replace") if isinstance(raw_output, (bytes, bytearray)) else str(raw_output)
    safe_output = scrub_text(text)
    safe_detail = scrub_text(detail, max_lines=2, max_bytes=MAX_DETAIL_CHARS)
    safe_version = _CONTROL.sub("", cli_version.strip())[:MAX_VERSION_CHARS]
    safe_fp = short_fingerprint(fingerprint)
    safe_gh = _CONTROL.sub("", gh_status.strip())[:40]
    row = Diagnostic(
        account=account,
        device=device,
        updated_at=float(now),
        source=safe_source,
        exit_code=exit_code if type(exit_code) is int else None,
        cli_version=safe_version,
        fingerprint_short=safe_fp,
        gh_status=safe_gh,
        detail=safe_detail,
        redacted_output=safe_output,
    )
    connection.execute(
        f"INSERT INTO {TABLE} "
        "(account, device, updated_at, source, exit_code, cli_version, fingerprint_short, gh_status, detail, redacted_output) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
        "ON CONFLICT(account, device) DO UPDATE SET "
        "updated_at = excluded.updated_at, source = excluded.source, exit_code = excluded.exit_code, "
        "cli_version = CASE WHEN excluded.cli_version != '' THEN excluded.cli_version ELSE cli_version END, "
        "fingerprint_short = CASE WHEN excluded.fingerprint_short != '' THEN excluded.fingerprint_short ELSE fingerprint_short END, "
        "gh_status = CASE WHEN excluded.gh_status != '' THEN excluded.gh_status ELSE gh_status END, "
        "detail = excluded.detail, redacted_output = excluded.redacted_output",
        (
            row.account,
            row.device,
            row.updated_at,
            row.source,
            row.exit_code,
            row.cli_version,
            row.fingerprint_short,
            row.gh_status,
            row.detail,
            row.redacted_output,
        ),
    )
    return row


def read_all(connection: sqlite3.Connection) -> dict[tuple[str, str], Diagnostic]:
    try:
        rows = connection.execute(
            "SELECT account, device, updated_at, source, exit_code, cli_version, "
            f"fingerprint_short, gh_status, detail, redacted_output FROM {TABLE}"
        ).fetchall()
    except sqlite3.OperationalError:
        return {}
    return {
        (str(r[0]), str(r[1])): Diagnostic(
            account=str(r[0]),
            device=str(r[1]),
            updated_at=epoch.read(r[2]),
            source=str(r[3]),
            exit_code=r[4] if type(r[4]) is int else None,
            cli_version=str(r[5] or ""),
            fingerprint_short=str(r[6] or ""),
            gh_status=str(r[7] or ""),
            detail=str(r[8] or ""),
            redacted_output=str(r[9] or ""),
        )
        for r in rows
    }
