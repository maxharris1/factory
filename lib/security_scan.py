"""Which security-sensitive surfaces a PR's diff touches (#4595, #4613).

`sensitive_surfaces` tags a change with each `Surface` it touches, in `SURFACES`
order without duplicates. A surface matches on a changed path, or on a line the
diff adds or removes, tied to the file named by the nearest `+++ b/<path>` (or,
for a deleted file, `--- a/<path>`) header. Docs, style sheets and tests are
benign: neither their paths nor their hunks are scanned, so a docs-, style- or
test-only change has no surfaces.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from typing import Literal, get_args

Surface = Literal["auth", "sql-rls", "subprocess-ssh", "http-webhook", "file-io", "secrets-env", "ci-workflow"]
SURFACES: tuple[Surface, ...] = get_args(Surface)

_SEP = r"(?:^|[/_.-])"
_END = r"(?=[/_.-]|$)"

SURFACE_RULES: dict[Surface, tuple[re.Pattern[str] | None, re.Pattern[str] | None]] = {
    "auth": (
        re.compile(rf"{_SEP}(?:o?auth(?!or)[a-z]*|login|signin|sessions?|permissions?|acl|rbac|passwords?){_END}", re.I),
        re.compile(
            r"\bjwt\b|compare_digest|check_password|\bbcrypt\b|\bAuthorization\b|\bauthenticat\w*|\boauth|"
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
            r"(?<![\w.])open\(|\bPath\([^)]*\)\.open\(|\bshutil\.|\.(?:write|read)_(?:text|bytes)\(|"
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
    r"(?:^|/)(?:docs?|tests?)/|\.(?:md|rst|css|scss|sass|less)$|(?:^|/)test_[^/]*\.py$|_test\.py$|"
    r"\.(?:test|spec)\.[jt]sx?$",
    re.I,
)
_HEADER = re.compile(r"^(\+\+\+|---) (?:[ab]/(.+?)|/dev/null)\t?$")


def _benign(path: str) -> bool:
    return bool(_BENIGN_PATH.search(path))


def _changed_lines(diff_text: str) -> Iterable[tuple[str, str]]:
    path = ""
    for line in diff_text.splitlines():
        header = _HEADER.match(line)
        if header:
            marker, named = header.groups()
            if named or marker == "---":
                path = named or ""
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
