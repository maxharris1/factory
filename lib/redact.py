"""Zero-dependency secret, URL, credential, and key-block redaction."""

from __future__ import annotations

import functools
import re
from collections.abc import Callable, Sequence

# Each pattern tries a run of its own characters once, from the run's start,
# so its time grows with the text's length and not with its square. The part
# to hide starts at the last group; a rule keeps what comes before it.
_SCHEME_CHAR = r"[a-z0-9+.\-]"
_URL = re.compile(
    rf"(?i)(?<!{_SCHEME_CHAR})(?={_SCHEME_CHAR}*://[^\s'\"<>])"
    rf"{_SCHEME_CHAR}*?\b([a-z]{_SCHEME_CHAR}*://[^\s'\"<>]+)"
)
_USERINFO = re.compile(r":*([^\s:/@'\"]+:[^\s/@'\"]+@[A-Za-z0-9.\-]+)|[^\s/@'\"]+")
# The optional quote after a name catches JSON and repr keys ("token": ...).
_AUTH_HEADER = re.compile(
    r"(?i)\b((?:proxy-)?authorization|x-api-key|api-key|cookie|set-cookie)"
    r"([\"']?\s*[:=]\s*)[^\r\n]*"
)
_SCHEME_TOKEN = re.compile(r"(?i)\b(bearer|basic|token)(\s+)([A-Za-z0-9._~+/=\-]{6,})")
_KNOWN_TOKEN = re.compile(
    r"\b(?:"
    r"gh[pousr]_[A-Za-z0-9_]{16,}"
    r"|github_pat_[A-Za-z0-9_]{16,}"
    r"|lin_(?:api|oauth)_[A-Za-z0-9_]{16,}"
    r"|glpat-[A-Za-z0-9_\-]{16,}"
    r"|xox[abposr]-[A-Za-z0-9\-]{10,}"
    r"|sk-[A-Za-z0-9_\-]{16,}"
    r"|AKIA[0-9A-Z]{16}"
    r"|eyJ[A-Za-z0-9_\-]{8,}(?:\.[A-Za-z0-9_\-]+)*"
    r")"
)
_NAME_CHAR = r"[A-Za-z0-9_\-]"
# A whole run of name characters that holds a secret word. After a letter
# outside the run's alphabet the name starts at the run's first hyphen.
SECRET_NAME = (
    rf"(?<!{_NAME_CHAR})(?:(?<!\w)|(?<=\w)[A-Za-z0-9_]*(?=-))"
    rf"(?={_NAME_CHAR}*?"
    r"(?:token|secret|passw(?:or)?d|passphrase|pwd|api[_\-]?key|key|auth"
    r"|credential|session|cookie|signature))"
    rf"{_NAME_CHAR}+"
)
_SECRET_ASSIGNMENT = re.compile(
    rf"(?i)({SECRET_NAME})"
    r"([\"']?\s*[:=]\s*)"
    # A quoted string (escapes allowed, closing quote optional when cut short)
    # or a bare value.
    r"(\"(?:[^\"\\\n]|\\.)*\"?|'(?:[^'\\\n]|\\.)*'?|[^\s,;}\]]+)"
)
_EMAIL = re.compile(r"[A-Za-z0-9._%+\-]+(@[A-Za-z0-9\-]+(?:\.[A-Za-z0-9\-]+)*\.[A-Za-z]{2,})?")
# 32+ token characters; _opaque keeps ones that read like names, not keys.
_OPAQUE = re.compile(r"(?<![A-Za-z0-9_\-+/=])[A-Za-z0-9_\-+/=]{32,}")
_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")
# JSON string escapes that can hide a URL or a quoted key: \/ \" \' and
# \u00XX (ASCII only, so no lone surrogate can reach the UTF-8 writer).
_JSON_ESCAPE = re.compile(r"\\(?:u00([0-7][0-9A-Fa-f])|([/\"']))")
_DECODE_TRIGGERS = ("%", "\\")
DECODE_ROUNDS = 8
REDACT_PASSES = 4
ENCODED_MARK = "[redacted-encoded]"
REDACT_CACHE_SIZE = 1 << 16
# PEM/OpenSSH/PGP armor. A block without its END runs to the end of the text.
_KEY_MARKER = r"-----\s*{0} [A-Z0-9 ]{{1,60}}-----"
_KEY_BEGIN = re.compile(_KEY_MARKER.format("BEGIN"))
_KEY_END = re.compile(_KEY_MARKER.format("END"))
_KEY_BLOCK = re.compile(
    _KEY_MARKER.format("BEGIN") + r"[\s\S]*?(?:" + _KEY_MARKER.format("END") + r"|\Z)"
)
_KEY_ORPHAN_END = re.compile(r"\A[\s\S]*?" + _KEY_MARKER.format("END"))
KEY_BLOCK_MARK = "[redacted-key-block]"


# Each rule returns None to leave a match alone, or (keep, marker): keep the
# first `keep` characters of the match (a key name, a scheme) and replace the
# rest with the marker.
Rule = Callable[[re.Match[str]], "tuple[int, str] | None"]


def _whole(marker: str) -> Rule:
    return lambda match: (0, marker)


def _last_group(marker: str) -> Rule:
    return lambda match: (match.start(1) - match.start(), marker) if match[1] else None


def _with_address_suffix(marker: str) -> Rule:
    return lambda match: (0, marker) if match[1] else None


def _scheme_token(match: re.Match[str]) -> tuple[int, str] | None:
    scheme, space, value = match.groups()
    # "Bearer x" is always a credential; "token"/"basic" need a token-like value.
    if scheme.lower() != "bearer" and not (
        any(ch.isdigit() for ch in value) or "=" in value or len(value) >= 16
    ):
        return None
    return len(scheme) + len(space), "[redacted]"


def _auth_header(match: re.Match[str]) -> tuple[int, str]:
    return len(match.group(1)) + len(match.group(2)), "[redacted]"


def _assignment(match: re.Match[str]) -> tuple[int, str] | None:
    if match.group(3).startswith("[redacted"):
        return None
    return len(match.group(1)) + len(match.group(2)), "[redacted]"


def _opaque(match: re.Match[str]) -> tuple[int, str] | None:
    value = match.group(0)
    digits = sum(ch.isdigit() for ch in value)
    letters = sum(ch.isalpha() for ch in value)
    # A repo path like owner1/some-long-repo-name has at most one digit.
    return (0, "[redacted]") if digits >= 2 and letters >= 2 else None


_RULES = (
    (_KEY_BLOCK, _whole(KEY_BLOCK_MARK)),
    (_KEY_ORPHAN_END, _whole(KEY_BLOCK_MARK)),
    (_URL, _last_group("[redacted-url]")),
    (_AUTH_HEADER, _auth_header),
    (_SCHEME_TOKEN, _scheme_token),
    (_KNOWN_TOKEN, _whole("[redacted-token]")),
    (_USERINFO, _last_group("[redacted-credentials]")),
    (_EMAIL, _with_address_suffix("[redacted-email]")),
    (_SECRET_ASSIGNMENT, _assignment),
    (_OPAQUE, _opaque),
)
_NON_OPAQUE_RULES = tuple(item for item in _RULES if item[0] is not _OPAQUE)
MARKER = -1  # origin of a character a rule inserted


def _apply_rules(
    text: str,
    rules: Sequence[tuple[re.Pattern[str], Callable[[re.Match[str]], tuple[int, str] | None]]] = _RULES,
) -> tuple[str, list[int], set[int]]:
    """Run every rule in order over text.

    Returns the redacted text, the origin of each of its characters (an
    index into `text`, or MARKER for inserted marker text) and the set of
    indices into `text` that some rule removed.
    """
    origin = list(range(len(text)))
    removed: set[int] = set()
    for pattern, rule in rules:
        pieces: list[str] = []
        origins: list[int] = []
        last = 0
        for match in pattern.finditer(text):
            decision = rule(match)
            if decision is None:
                continue
            keep, marker = decision
            cut = match.start() + keep
            pieces.append(text[last:cut])
            origins.extend(origin[last:cut])
            pieces.append(marker)
            origins.extend([MARKER] * len(marker))
            removed.update(index for index in origin[cut : match.end()] if index >= 0)
            last = match.end()
        if pieces:
            pieces.append(text[last:])
            origins.extend(origin[last:])
            text, origin = "".join(pieces), origins
    return text, origin, removed


def _hex(text: str) -> bool:
    return len(text) == 2 and all(ch in "0123456789abcdefABCDEF" for ch in text)


def _decode_once(
    text: str, spans: list[tuple[int, int]]
) -> tuple[str, list[tuple[int, int]]]:
    """One round of percent and JSON-escape decoding, keeping for every output
    character the span of original characters it came from."""
    out: list[str] = []
    out_spans: list[tuple[int, int]] = []
    index = 0
    while index < len(text):
        char = text[index]
        if char == "%" and _hex(text[index + 1 : index + 3]):
            # A run of %XX bytes decodes as UTF-8 together, like unquote.
            end = index
            data = bytearray()
            while text[end : end + 1] == "%" and _hex(text[end + 1 : end + 3]):
                data.append(int(text[end + 1 : end + 3], 16))
                end += 3
            span = (spans[index][0], spans[end - 1][1])
            for decoded in data.decode("utf-8", errors="replace"):
                out.append(decoded)
                out_spans.append(span)
            index = end
            continue
        if char == "\\":
            match = _JSON_ESCAPE.match(text, index)
            if match is not None:
                out.append(
                    chr(int(match.group(1), 16)) if match.group(1) else match.group(2)
                )
                out_spans.append((spans[index][0], spans[match.end() - 1][1]))
                index = match.end()
                continue
        out.append(char)
        out_spans.append(spans[index])
        index += 1
    return "".join(out), out_spans


def _decode_map(text: str) -> tuple[str, list[tuple[int, int]], bool]:
    """Undo percent-encoding and JSON string escapes until nothing changes.

    Repeated, so double-encoded text (%253A) is seen too. Returns the
    decoded text, for each decoded character the [start, end) span of
    `text` it came from, and whether decoding settled within DECODE_ROUNDS.
    Control characters an escape produced (%0A is kept as a line break,
    \u0000 is dropped) are removed, as in `_strip_control`.
    """
    spans = [(index, index + 1) for index in range(len(text))]
    current = text
    settled = False
    for _ in range(DECODE_ROUNDS):
        decoded, decoded_spans = _decode_once(current, spans)
        if decoded == current:
            settled = True
            break
        current, spans = decoded, decoded_spans
    kept = [
        (char, span)
        for char, span in zip(current, spans)
        if char == "\n" or not _CONTROL.match(char)
    ]
    current = "".join(" " if char == "\t" else char for char, _ in kept)
    return current, [span for _, span in kept], settled


def _token_end(text: str, index: int) -> int:
    while index < len(text) and not text[index].isspace():
        index += 1
    return index


def _widen(text: str, decoded: str, spans: list[tuple[int, int]]) -> set[int]:
    """Indices of `text` to hide because its decoded form holds a secret.

    The rules run again over the decoded text. Every character they remove
    maps back to the original characters it came from, and the hidden part
    runs on from there to the end of that original whitespace-separated
    token. A separator that exists only once decoded (%20, %3B, %22, \")
    can therefore end a match early but never shows what follows it.
    """
    if decoded == text:
        return set()
    _, _, removed = _apply_rules(decoded)
    hidden: set[int] = set()
    hidden_to = 0
    run_start = previous = None
    for index in sorted(removed) + [None]:
        if index is not None and previous is not None and index == previous + 1:
            previous = index
            continue
        if run_start is not None and previous is not None:
            start = max(spans[run_start][0], hidden_to)
            hidden_to = _token_end(text, max(spans[previous][1], hidden_to))
            hidden.update(range(start, hidden_to))
        run_start = previous = index
    return hidden


def _drop(text: str, origin: list[int], hidden: set[int]) -> str:
    """Replace each run of characters whose origin is hidden with a marker
    (none when the run touches a marker already there)."""
    pieces: list[str] = []
    index = 0
    while index < len(text):
        if origin[index] not in hidden or origin[index] == MARKER:
            pieces.append(text[index])
            index += 1
            continue
        end = index
        while end < len(text) and origin[end] != MARKER and origin[end] in hidden:
            end += 1
        touches = (index > 0 and origin[index - 1] == MARKER) or (
            end < len(text) and origin[end] == MARKER
        )
        if not touches:
            pieces.append("[redacted]")
        index = end
    return "".join(pieces)


def _redact_pass(text: str) -> str:
    if not any(char in text for char in _DECODE_TRIGGERS):
        return _apply_rules(text)[0]
    return _decoded_pass(text)


def _decoded_pass(text: str) -> str:
    decoded, spans, settled = _decode_map(text)
    if not settled:
        # Still changing after DECODE_ROUNDS rounds: too deep to inspect.
        return ENCODED_MARK
    redacted, origin, _ = _apply_rules(text)
    hidden = _widen(text, decoded, spans)
    return _drop(redacted, origin, hidden) if hidden else redacted


@functools.lru_cache(maxsize=REDACT_CACHE_SIZE)
def redact(text: str) -> str:
    """Remove anything shaped like a credential, key, URL or email address.

    The rules run on the text as written, then on its decoded form (percent
    and JSON escapes undone); anything the decoded pass finds is cut out of
    the original text together with the rest of its token (see `_widen`).
    Decoding can only widen what is hidden. The result is the original text
    with secrets replaced by markers, never a decoded form, and is checked
    again until a further pass changes nothing.
    """
    text = _strip_control(text)
    for _ in range(REDACT_PASSES):
        redacted = _redact_pass(text)
        if redacted == text:
            return redacted
        text = redacted
    return ENCODED_MARK if _redact_pass(text) != text else text


def redact_identifier(text: str, *, secret_patterns: Sequence[re.Pattern[bytes]]) -> str:
    """Mask a sensitive identifier as a unit, allowing long opaque IDs.

    Use redact() for free text. Both raw and decoded identifiers are checked
    against the caller's token patterns and the non-opaque redaction rules.
    """
    if not text.isprintable():
        return "[redacted]"
    decoded, _, settled = _decode_map(text)
    if not settled:
        return ENCODED_MARK
    for candidate in {text, decoded}:
        if _apply_rules(candidate, _NON_OPAQUE_RULES)[2]:
            return "[redacted]"
        encoded = candidate.encode()
        if any(pattern.search(encoded) for pattern in secret_patterns):
            return "[redacted]"
    return text


def _starts_inside_key_block(decoded_lines: Sequence[str]) -> bool:
    for line in decoded_lines:
        begin = _KEY_BEGIN.search(line)
        end = _KEY_END.search(line)
        if end is not None and (begin is None or end.start() < begin.start()):
            return True
        if begin is not None:
            return False
    return False


def redact_key_blocks(lines: Sequence[str]) -> list[str]:
    """Replace every log line inside a private-key block with a marker.

    The tail is read line by line, so a block spans entries: the BEGIN line,
    the base64 body (whose short last line no other rule would catch) and
    the END line. The markers are looked for in each line's decoded form,
    so percent- or JSON-escaped markers count too; the text kept around a
    marker is the original. When the tail starts inside a block (an END
    comes before any BEGIN, because the BEGIN line scrolled out), the lines
    up to that END are treated as the block's body. A block with no END
    hides the rest of the tail.
    """
    decoded_lines = [_decode_map(line) for line in lines]
    inside = _starts_inside_key_block([decoded for decoded, _, _ in decoded_lines])
    result: list[str] = []
    for line, (decoded, spans, _) in zip(lines, decoded_lines):
        pieces: list[str] = []
        raw_at = 0
        decoded_at = 0
        if inside:
            end = _KEY_END.search(decoded)
            if end is None:
                result.append(KEY_BLOCK_MARK)
                continue
            pieces.append(KEY_BLOCK_MARK)
            raw_at = spans[end.end() - 1][1]
            decoded_at = end.end()
            inside = False
        while True:
            block = _KEY_BLOCK.search(decoded, decoded_at)
            if block is None:
                break
            pieces.append(line[raw_at : max(raw_at, spans[block.start()][0])])
            pieces.append(KEY_BLOCK_MARK)
            if _KEY_END.search(block.group(0)) is None:
                inside = True
                raw_at = len(line)
                break
            raw_at = spans[block.end() - 1][1]
            decoded_at = block.end()
        pieces.append(line[raw_at:])
        result.append("".join(pieces))
    return result


def _strip_control(text: str) -> str:
    return _CONTROL.sub("", text.replace("\t", " "))


__all__ = [
    "DECODE_ROUNDS",
    "ENCODED_MARK",
    "KEY_BLOCK_MARK",
    "MARKER",
    "REDACT_CACHE_SIZE",
    "REDACT_PASSES",
    "Rule",
    "SECRET_NAME",
    "redact",
    "redact_identifier",
    "redact_key_blocks",
]
