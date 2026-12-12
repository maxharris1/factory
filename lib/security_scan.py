"""Which security-sensitive surfaces a PR's diff touches (#4595, #4613).

`sensitive_surfaces` tags a change with each `Surface` it touches, in `SURFACES`
order without duplicates. A surface matches on a changed path, or on a line the
diff adds or removes, tied to the file named by its `--- a/<path>` / `+++ b/<path>`
header pair (Git C-quotes a path with special bytes; a deleted file uses the old path).
A `diff --git` line starts a new file, so a hunk under a header that does not parse
is not charged to the previous file. Docs, style sheets and tests are
benign: neither their paths nor their hunks are scanned, so a docs-, style- or
test-only change has no surfaces.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from typing import Literal, get_args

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
