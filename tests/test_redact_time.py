"""Redaction takes time in step with a line's length and hides what the earlier patterns hid."""

from __future__ import annotations

import random
import re
import time

import pytest

from lib import redact as redaction
from lib.dispatch import errors_text
from lib.redact_output import redact_output

SIZE = 16_000

# The patterns these rules had before each run was tried once; kept only to compare.
EARLIER_NAME = (
    r"[A-Za-z0-9_\-]*"
    r"(?:token|secret|passw(?:or)?d|passphrase|pwd|api[_\-]?key|key|auth"
    r"|credential|session|cookie|signature)"
    r"[A-Za-z0-9_\-]*"
)
EARLIER = {
    redaction._URL: (
        re.compile(r"(?i)\b[a-z][a-z0-9+.\-]*://[^\s'\"<>]+"), redaction._whole("[redacted-url]")
    ),
    redaction._USERINFO: (
        re.compile(r"[^\s:/@'\"]+(:[^\s/@'\"]+@[A-Za-z0-9.\-]+)?"),
        redaction._with_address_suffix("[redacted-credentials]"),
    ),
    redaction._SECRET_ASSIGNMENT: (
        re.compile(
            rf"(?i)\b({EARLIER_NAME})([\"']?\s*[:=]\s*)"
            r"(\"(?:[^\"\\\n]|\\.)*\"?|'(?:[^'\\\n]|\\.)*'?|[^\s,;}\]]+)"
        ),
        redaction._assignment,
    ),
}
EARLIER_RULES = tuple(EARLIER.get(pattern, (pattern, rule)) for pattern, rule in redaction._RULES)
EARLIER_URL = re.compile(r"\b[A-Za-z][A-Za-z0-9+.-]*://\S*")
PIECES = (
    "token", "api-key", "KEY", "auth", "\u017fecret", "\u212aey", "\u00e9", "\u6c49", "session", "-", "-", "_",
    ":", ":", "=", "=", "://", "@", "/", ".", " ", " ", "\n", '"', "'", "\\", "a", "b1", "x9", "http", "git+ssh",
    "example.com", ".io", "common", "user", "0", ",", "}", "<", "$", "+",
)


def texts(count: int) -> list[str]:
    choice = random.Random(4)
    return ["".join(choice.choices(PIECES, k=choice.randint(1, 20))) for _ in range(count)]


def test_the_rules_hide_what_the_earlier_patterns_hid() -> None:
    changed = 0
    for text in texts(6_000):
        found = redaction._apply_rules(text)
        assert found == redaction._apply_rules(text, EARLIER_RULES), repr(text)
        changed += found[0] != text
    assert changed > 1_000


def test_the_span_rules_hide_what_the_earlier_patterns_hid() -> None:
    for text in texts(6_000):
        earlier = errors_text._SECRET_HOST_PATH.sub("<host>", EARLIER_URL.sub("<url>", text))
        assert errors_text._redact_spans(text) == errors_text._SECRET_TOKEN.sub("<secret>", earlier), repr(text)


@pytest.mark.parametrize("unit", ["some-long-hyphenated-word-", "a-", "a:", "a.", "a+"])
def test_a_long_line_is_redacted_promptly(unit: str) -> None:
    text = (unit * SIZE)[:SIZE]
    started = time.process_time()
    redaction.redact.__wrapped__(text)
    redact_output(text)
    assert time.process_time() - started < 2


@pytest.mark.parametrize("text", ["a-" * 8_000 + "\n  indented", "token" + " " * SIZE])
def test_credential_words_are_scrubbed_promptly(text: str) -> None:
    started = time.process_time()
    redact_output(text)
    assert time.process_time() - started < 2


def test_the_credential_words_match_what_the_earlier_patterns_matched() -> None:
    word = re.compile(errors_text._CREDENTIAL_WORD.pattern.replace("(?<![A-Za-z0-9_-])", ""))
    assignment = re.compile(errors_text._SECRET_ASSIGNMENT.pattern.replace(r"\s*(?:[:=]\s*)?", r"\s*[:=]?\s*"))
    assert word.pattern != errors_text._CREDENTIAL_WORD.pattern
    assert assignment.pattern != errors_text._SECRET_ASSIGNMENT.pattern
    for text in texts(6_000):
        earlier, found = word.search(text), errors_text._CREDENTIAL_WORD.search(text)
        assert (earlier and earlier.span()) == (found and found.span()), repr(text)
        assert assignment.sub("<secret>", text) == errors_text._SECRET_ASSIGNMENT.sub("<secret>", text), repr(text)
