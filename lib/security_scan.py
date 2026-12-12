"""Which security-sensitive surfaces a PR's diff touches (#4595, #4613).

`sensitive_surfaces` tags a change with each `Surface` it touches, in `SURFACES`
order without duplicates. A surface matches on a changed path, or on a line the
diff adds or removes, tied to the file named by its `--- a/<path>` / `+++ b/<path>`
header pair (Git C-quotes a path with special bytes; a deleted file uses the old path).
A `diff --git` line starts a new file, so a hunk under a header that does not parse
is not charged to the previous file. Docs, style sheets and tests are
benign: neither their paths nor their hunks are scanned, so a docs-, style- or
test-only change has no surfaces.

`parse_findings` accepts one JSON object, optionally inside one backtick code
fence with LF or CRLF line ends, with only JSON whitespace around it, whose keys
are exactly the fields of `ScanResult` and `Finding`. Every accepted string
passes through `lib.redact.redact`. Text fields must be strings free of Unicode
`Cc` and bidi control characters, and after redaction hold non-whitespace text within their `*_CAP` length. `status`, `severity` and `category`
must be one of their literals both before and after redaction. A result has at
most `MAX_FINDINGS` findings, none when `clean` and at least one when `findings`.
Anything else is `Rejected(reason)`.
"""

from __future__ import annotations

import json
import math
import re
import unicodedata
from collections.abc import Iterable
from dataclasses import dataclass, fields
from typing import Literal, TypeVar, cast, get_args

from lib.redact import redact
from lib.wait_brief import BIDI_CONTROLS, FENCED_JSON

Surface = Literal["auth", "sql-rls", "subprocess-ssh", "http-webhook", "file-io", "secrets-env", "ci-workflow"]
SURFACES: tuple[Surface, ...] = get_args(Surface)

_SEP = r"(?:^|[/_.-]|(?-i:(?<=[a-z])(?=[A-Z])))"
_END = r"(?=[/_.-]|(?-i:[A-Z])|$)"
_WORD_END = r"(?=[/_.-]|(?-i:(?<=[a-z])[A-Z])|$)"

SURFACE_RULES: dict[Surface, tuple[re.Pattern[str] | None, re.Pattern[str] | None]] = {
    "auth": (
        re.compile(
            rf"{_SEP}(?:o?auth(?!or(?:s|ed|ing|ship)?{_WORD_END})[a-z0-9]*|log[_-]?ins?|sign[_-]?ins?|sessions?|"
            rf"permissions?|acl|rbac|passwords?)\d*{_END}",
            re.I,
        ),
        re.compile(
            r"\bjwt\b|compare_digest|check_password|\bbcrypt\b|\bauthori[sz]\w*|\bauthenticat\w*|\boauth|"
            r"\bpermissions?\b|\blogin\b",
            re.I,
        ),
    ),
    "sql-rls": (
        re.compile(r"\.sql$|(?:^|/)migrations?/", re.I),
        re.compile(
            r"\bcreate\s+policy\b|row\s+level\s+security|\.execute(?:many|script)?\(|\bsqlite3\.connect\(|\bpsycopg|"
            r"\bselect\b.+\bfrom\b|\binsert\s+into\b|\bdelete\s+from\b|\bupdate\s+\w+\s+set\b",
            re.I,
        ),
    ),
    "subprocess-ssh": (
        re.compile(rf"{_SEP}ssh\w*{_END}", re.I),
        re.compile(
            r"\bsubprocess\.|\bPopen\b|\bos\.(?:system|popen|exec\w*|spawn\w*)\(|shell\s*=\s*True|"
            r"create_subprocess_\w+|\bparamiko\b|\bssh\b"
        ),
    ),
    "http-webhook": (
        re.compile(rf"{_SEP}(?:webhooks?|routes?|handlers?|endpoints?|views?){_END}", re.I),
        re.compile(
            r"\bwebhook|\bdo_(?:GET|POST|PUT|PATCH|DELETE|HEAD)\b|BaseHTTPRequestHandler|@\w+\.(?:route|get|post|put|patch|delete)\(|"
            r"\burlopen\(|\brequests\.(?:get|post|put|patch|delete|request)\(|X-Hub-Signature",
            re.I,
        ),
    ),
    "file-io": (
        None,
        re.compile(
            r"(?<![\w.])open\(|\b(?:os|io|codecs|tokenize|gzip|bz2|lzma|tarfile)\.(?:fd)?open\(|"
            r"\.open\(\s*(?:\)|[\"'][rwaxbt+]+[\"']|(?:mode|encoding|errors|buffering|newline)\s*=)|"
            r"\bPath\(.*\)\.open\(|\bshutil\.|"
            r"\.(?:write|read)_(?:text|bytes)\(|"
            r"\bos\.(?:remove|unlink|rename|replace|makedirs|chmod|chown)\(|\.unlink\(|\.rmdir\(|\btempfile\."
        ),
    ),
    "secrets-env": (
        re.compile(rf"(?:^|/)\.env(?:\.|$)|{_SEP}(?:secrets?|credentials?|tokens?|vault){_END}", re.I),
        re.compile(
            r"\bos\.environ|\bgetenv\(|\bsecrets\.|\$\{\{\s*secrets\.|api[_-]?key|private[_-]?key|\bsecret\b|\bpassword\b",
            re.I,
        ),
    ),
    "ci-workflow": (re.compile(r"^\.github/workflows/"), None),
}

_BENIGN_PATH = re.compile(
    r"(?:^|/)(?:docs?|tests?|specs?|__tests__|__mocks__)/|\.(?:md|rst|css|scss|sass|less)$|"
    r"(?:^|/)(?:test_[^/]*|conftest)\.py$|_test\.py$|\.(?:test|spec)\.[cm]?[jt]sx?$",
    re.I,
)
_HEADER_PATH = re.compile(r'^(?:"[ab]/((?:[^"\\]|\\.)*)"|[ab]/(.+?)|(/dev/null))\t?$')
_C_ESCAPES = {"a": 7, "b": 8, "t": 9, "n": 10, "v": 11, "f": 12, "r": 13}


def _benign(path: str) -> bool:
    return bool(_BENIGN_PATH.search(path))


def _unquote(quoted: str) -> str:
    """Decode a path Git C-quoted because it held a non-ASCII or special byte."""
    out = bytearray()
    chars = iter(quoted)
    for char in chars:
        if char != "\\":
            out += char.encode()
            continue
        escaped = next(chars, "")
        if escaped and escaped in "01234567":
            out.append(int(escaped + next(chars, "") + next(chars, ""), 8))
        else:
            out.append(_C_ESCAPES.get(escaped, ord(escaped or "\\")))
    return out.decode(errors="replace")


def _header_path(text: str) -> str | None:
    """The file a `--- `/`+++ ` header names: a path, "" for /dev/null, None if it is no header."""
    match = _HEADER_PATH.match(text)
    if not match:
        return None
    quoted, plain, _null = match.groups()
    return _unquote(quoted) if quoted is not None else plain or ""


def _changed_lines(diff_text: str) -> Iterable[tuple[str, str]]:
    lines = diff_text.splitlines()
    path, in_header = "", False
    for line, following in zip(lines, [*lines[1:], ""]):
        if in_header:
            in_header = False
        elif line.startswith("diff --git "):
            path = ""
        elif line.startswith("--- ") and following.startswith("+++ ") and None not in (
            old := _header_path(line[4:]),
            new := _header_path(following[4:]),
        ):
            path, in_header = new or old, True
        elif path and line[:1] in ("+", "-") and not _benign(path):
            yield path, line[1:]


def sensitive_surfaces(changed_files: Iterable[str], diff_text: str | None = None) -> tuple[Surface, ...]:
    paths = [p for p in changed_files if not _benign(p)]
    lines = [text for _path, text in _changed_lines(diff_text)] if diff_text else []
    found: set[Surface] = set()
    for surface, (path_rule, line_rule) in SURFACE_RULES.items():
        if path_rule is not None and any(path_rule.search(p) for p in paths):
            found.add(surface)
        elif line_rule is not None and any(line_rule.search(text) for text in lines):
            found.add(surface)
    return tuple(s for s in SURFACES if s in found)


Status = Literal["clean", "findings"]
Severity = Literal["critical", "high", "medium", "low"]
Category = Literal["injection", "authz", "ssrf", "path-traversal", "secret-leak", "privilege-escalation", "other"]
RejectReason = Literal[
    "not-json",
    "duplicate-key",
    "unknown-key",
    "missing-key",
    "wrong-type",
    "bad-enum",
    "control",
    "empty",
    "oversize",
    "finding-count",
    "status-mismatch",
]
STATUSES: frozenset[Status] = frozenset(get_args(Status))
SEVERITIES: frozenset[Severity] = frozenset(get_args(Severity))
CATEGORIES: frozenset[Category] = frozenset(get_args(Category))
MAX_FINDINGS = 20
T = TypeVar("T", bound=str)


FILE_CAP = 300
SUMMARY_CAP = 300
EVIDENCE_CAP = 1000


@dataclass(frozen=True)
class Finding:
    severity: Severity
    category: Category
    file: str
    summary: str
    evidence: str


@dataclass(frozen=True)
class ScanResult:
    status: Status
    findings: tuple[Finding, ...]


@dataclass(frozen=True)
class Rejected:
    reason: RejectReason


class _Reject(Exception):
    def __init__(self, reason: RejectReason) -> None:
        super().__init__(reason)
        self.reason: RejectReason = reason


def parse_findings(raw_text: str) -> ScanResult | Rejected:
    try:
        return _result(_load(raw_text))
    except _Reject as error:
        return Rejected(error.reason)


def _load(text: str) -> dict[str, object]:
    stripped = text.replace("\r\n", "\n").strip(" \t\r\n")
    fenced = FENCED_JSON.fullmatch(stripped)
    try:
        raw = json.loads(
            fenced.group(1) if fenced else stripped,
            object_pairs_hook=_unique,
            parse_constant=_not_json,
            parse_float=_finite,
        )
    except (ValueError, RecursionError) as error:
        raise _Reject("not-json") from error
    if not isinstance(raw, dict):
        raise _Reject("not-json")
    return raw


def _not_json(literal: str) -> object:
    raise _Reject("not-json")


def _finite(literal: str) -> float:
    number = float(literal)
    if not math.isfinite(number):
        raise _Reject("not-json")
    return number


def _unique(pairs: list[tuple[str, object]]) -> dict[str, object]:
    raw = dict(pairs)
    if len(raw) != len(pairs):
        raise _Reject("duplicate-key")
    return raw


def _keys(raw: object, shape: type) -> dict[str, object]:
    if not isinstance(raw, dict):
        raise _Reject("wrong-type")
    names = {field.name for field in fields(shape)}
    if raw.keys() - names:
        raise _Reject("unknown-key")
    if names - raw.keys():
        raise _Reject("missing-key")
    return raw


def _result(raw: dict[str, object]) -> ScanResult:
    top = _keys(raw, ScanResult)
    status = _literal(top["status"], STATUSES)
    findings = top["findings"]
    if not isinstance(findings, list):
        raise _Reject("wrong-type")
    if len(findings) > MAX_FINDINGS:
        raise _Reject("finding-count")
    parsed = tuple(_finding(finding) for finding in findings)
    if (status == "findings") != bool(parsed):
        raise _Reject("status-mismatch")
    return ScanResult(status=status, findings=parsed)


def _finding(raw: object) -> Finding:
    entry = _keys(raw, Finding)
    return Finding(
        severity=_literal(entry["severity"], SEVERITIES),
        category=_literal(entry["category"], CATEGORIES),
        file=_text(entry["file"], FILE_CAP),
        summary=_text(entry["summary"], SUMMARY_CAP),
        evidence=_text(entry["evidence"], EVIDENCE_CAP),
    )


def _literal(value: object, allowed: frozenset[T]) -> T:
    if not isinstance(value, str):
        raise _Reject("wrong-type")
    redacted = redact(value)
    if value not in allowed or redacted not in allowed:
        raise _Reject("bad-enum")
    return cast(T, redacted)


def _text(value: object, cap: int) -> str:
    if not isinstance(value, str):
        raise _Reject("wrong-type")
    if any(unicodedata.category(ch) == "Cc" or ch in BIDI_CONTROLS for ch in value):
        raise _Reject("control")
    text = redact(value)
    if not text.strip():
        raise _Reject("empty")
    if len(text) > cap:
        raise _Reject("oversize")
    return text
