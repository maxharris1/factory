"""The replay stream carries an agent's whole message up to 32 KiB, and marks a cut one (#5365)."""

from __future__ import annotations

import io
import json
from pathlib import Path

import pytest

from lib import telemetry
from tests.test_telemetry import (
    ENV_SECRET,
    GH_TOKEN,
    _agy_response,
    _assistant,
    _claude_thinking,
    _replay,
    _session,
    _stream,
    _thinking,
    _thought,
    no_secret,
)


def _multibyte_message(size: int) -> str:
    words = []
    while sum(len(word.encode()) + 1 for word in words) < size:
        words.append("aéééééé")
    text = " ".join(words)
    while len(text.encode()) > size:
        text = text[:-1]
    text = text.rstrip()
    return text + "a" * (size - len(text.encode()))


def _agent_message(text: str) -> dict:
    return {"type": "item.completed", "item": {"id": "msg-1", "type": "agent_message", "text": text}}


def _assistants(tmp_path: Path, harness: str, text: str, environ=None) -> list[dict]:
    session, _, _, _ = _session(tmp_path, harness=harness, environ=environ)
    event = _assistant(text) if harness == "claude" else _agent_message(text)
    session.consume(io.BytesIO(_stream(event)))
    session.finish(0)
    return [event for event in _replay(tmp_path) if event["kind"] == "assistant"]


@pytest.mark.parametrize("harness", ["claude", "codex"])
def test_a_20000_byte_message_is_emitted_whole(tmp_path: Path, harness: str) -> None:
    text = _multibyte_message(20_000)
    assert len(text.encode()) == 20_000
    [event] = _assistants(tmp_path, harness, text)
    assert event["text"] == text
    assert "cut" not in event


@pytest.mark.parametrize("harness", ["claude", "codex"])
def test_a_50000_byte_message_is_cut_on_a_character_and_marked(tmp_path: Path, harness: str) -> None:
    text = _multibyte_message(50_000)
    assert len(text.encode()) == 50_000
    [event] = _assistants(tmp_path, harness, text)
    emitted = event["text"].encode("utf-8")
    assert len(emitted) <= telemetry.ASSISTANT_TEXT_BYTES == 32 * 1024
    assert len(emitted) > 32 * 1024 - 4
    assert text.startswith(emitted.decode("utf-8"))
    assert event["cut"] is True


def test_a_message_streamed_in_deltas_past_the_limit_is_cut_and_marked(tmp_path: Path) -> None:
    text = _multibyte_message(50_000)
    session, _, _, _ = _session(tmp_path)
    chunks = [text[index : index + 1000] for index in range(0, len(text), 1000)]
    session.consume(io.BytesIO(_stream(*(_assistant(chunk, delta=True) for chunk in chunks))))
    session.finish(0)
    [event] = [event for event in _replay(tmp_path) if event["kind"] == "assistant"]
    assert text.startswith(event["text"]) and len(event["text"].encode()) > 32 * 1024 - 4
    assert event["cut"] is True


def test_a_20000_byte_thinking_record_keeps_todays_limit(tmp_path: Path) -> None:
    text = "é" * 10_000
    session, _, _, _ = _session(tmp_path)
    session.consume(io.BytesIO(_stream(_claude_thinking(_thought(text)))))
    session.finish(0)
    [event] = _thinking(_replay(tmp_path))
    assert event["text"] == "é" * (telemetry.PREVIEW_BYTES // 2)
    assert telemetry.PREVIEW_BYTES == 4096
    assert "cut" not in event


@pytest.mark.parametrize("harness", ["claude", "codex"])
@pytest.mark.parametrize("size", [100, 20_000, 50_000])
def test_a_secret_in_a_message_is_scrubbed_at_any_length(tmp_path: Path, harness: str, size: int) -> None:
    filler = _multibyte_message(size)
    text = f"{GH_TOKEN} and {ENV_SECRET} {filler}"
    [event] = _assistants(tmp_path, harness, text, environ={"DEPLOY_SECRET": ENV_SECRET})
    assert event["text"].startswith(f"[redacted-token] and [redacted-env] {filler[:1000]}")
    no_secret(event)
    stream = (tmp_path / "state" / "stream.jsonl").read_text()
    assert GH_TOKEN[:12] not in stream and ENV_SECRET[:8] not in stream


@pytest.mark.parametrize("harness", ["claude", "codex"])
def test_a_secret_across_the_cut_point_is_redacted_whole(tmp_path: Path, harness: str) -> None:
    secret = "violet pineapple meadow"
    text = "a " * 16376 + secret + " end"
    [event] = _assistants(tmp_path, harness, text, environ={"DEPLOY_SECRET": secret})
    assert event["text"] == ("a " * 16376 + "[redacted-env] end")[: telemetry.ASSISTANT_TEXT_BYTES]
    assert event["cut"] is True
    assert "violet" not in (tmp_path / "state" / "stream.jsonl").read_text()


@pytest.mark.parametrize("harness", ["claude", "codex"])
def test_the_byte_limit_and_cut_apply_to_the_scrubbed_text(tmp_path: Path, harness: str) -> None:
    [spaced] = _assistants(tmp_path / "spaced", harness, "hello     " * 5000)
    assert spaced == {**spaced, "text": " ".join(["hello"] * 5000)}
    assert "cut" not in spaced
    [solid] = _assistants(tmp_path / "solid", harness, "y" * 50_000)
    assert solid["text"] == "y" * telemetry.ASSISTANT_TEXT_BYTES
    assert solid["cut"] is True


def test_a_message_streamed_past_the_longest_line_is_hidden_and_marked(tmp_path: Path) -> None:
    assert telemetry.ASSISTANT_SCAN_CHARS == telemetry.MAX_LINE_BYTES
    session, _, _, _ = _session(tmp_path)
    chunk = "a " * 50_000
    deltas = [_assistant(chunk, delta=True)] * (telemetry.ASSISTANT_SCAN_CHARS // len(chunk) + 1)
    session.consume(io.BytesIO(_stream(*deltas)))
    session.finish(0)
    [event] = [event for event in _replay(tmp_path) if event["kind"] == "assistant"]
    assert event["text"] == telemetry.HIDDEN
    assert event["cut"] is True


@pytest.mark.parametrize("stream", ["claude", "codex", "claude-deltas"])
@pytest.mark.parametrize("gap", [8, 9, 100])
def test_a_padded_message_that_scrubs_under_the_limit_is_whole(tmp_path: Path, stream: str, gap: int) -> None:
    text = ("hello" + " " * gap) * 5000
    if stream == "claude-deltas":
        session, _, _, _ = _session(tmp_path, environ={})
        chunks = [text[index : index + 1000] for index in range(0, len(text), 1000)]
        session.consume(io.BytesIO(_stream(*(_assistant(chunk, delta=True) for chunk in chunks))))
        session.finish(0)
        [event] = [event for event in _replay(tmp_path) if event["kind"] == "assistant"]
    else:
        [event] = _assistants(tmp_path, stream, text, environ={})
    assert event == {**event, "text": " ".join(["hello"] * 5000)}
    assert "cut" not in event


@pytest.mark.parametrize("stream", ["claude", "codex", "claude-deltas"])
def test_a_secret_holding_spaces_in_a_padded_message_is_still_scrubbed(tmp_path: Path, stream: str) -> None:
    secret = "violet \t  pineapple"
    text = "a" + " " * 70_000 + secret + "\n" * 70_000 + "b"
    if stream == "claude-deltas":
        session, _, _, _ = _session(tmp_path, environ={"DEPLOY_SECRET": secret})
        chunks = [text[index : index + 999] for index in range(0, len(text), 999)]
        session.consume(io.BytesIO(_stream(*(_assistant(chunk, delta=True) for chunk in chunks))))
        session.finish(0)
        [event] = [event for event in _replay(tmp_path) if event["kind"] == "assistant"]
    else:
        [event] = _assistants(tmp_path, stream, text, environ={"DEPLOY_SECRET": secret})
    assert event == {"seq": event["seq"], "ts": event["ts"], "kind": "assistant", "text": "a [redacted-env]\n\nb"}


@pytest.mark.parametrize(
    "secret, text",
    [
        ("violet \t  pineapple", "x violet \t  pineapple" + " " * 20 + "y"),
        ("violet \t  pineapple", "x violet" + " \t" * 6 + "pineapple y"),
        ('"  tok"', "a" + " " * 20 + "tok" + "\n" * 20 + "b"),
        ("a  b", "a" + " " * 9 + "b a  b"),
        ("tok", "'" + " " * 40 + "'tok" + "\t" * 40),
        ("x", "\\" + " " * 30 + "x"),
    ],
)
def test_squeezing_whitespace_never_changes_what_the_scrubber_shows(secret: str, text: str) -> None:
    scrub = telemetry.Scrubber({"DEPLOY_SECRET": secret})
    squeezed = scrub.squeeze(text)
    assert len(squeezed) < len(text)
    assert scrub(squeezed, telemetry.SCRUB_LIMIT) == scrub(text, telemetry.SCRUB_LIMIT)
    assert (secret.strip('"') in text) == ("[redacted-env]" in scrub(text, telemetry.SCRUB_LIMIT))


def test_a_message_squeezed_before_a_spaced_secret_is_learned_is_hidden(tmp_path: Path) -> None:
    path = tmp_path / "stream.jsonl"
    scrub = telemetry.Scrubber({})
    replay = telemetry.Replay(telemetry.EventLog(path, log=lambda _: None), scrub)
    replay.assistant(0.0, "assistant", "violet" + " " * 12, done=False)
    scrub.learn({"DEPLOY_SECRET": "violet" + " " * 12 + "pineapple"})
    replay.assistant(0.0, "assistant", "pineapple", done=True)
    [event] = [json.loads(line) for line in path.read_text().splitlines()]
    assert event["text"] == telemetry.HIDDEN


def _streamed(tmp_path: Path, stream: str, text: str, environ) -> dict:
    if stream != "claude-deltas":
        [event] = _assistants(tmp_path, stream, text, environ=environ)
        return event
    session, _, _, _ = _session(tmp_path, environ=environ)
    chunks = [text[index : index + 1000] for index in range(0, len(text), 1000)]
    session.consume(io.BytesIO(_stream(*(_assistant(chunk, delta=True) for chunk in chunks))))
    session.finish(0)
    [event] = [event for event in _replay(tmp_path) if event["kind"] == "assistant"]
    return event


@pytest.mark.parametrize("stream", ["claude", "codex", "claude-deltas"])
def test_padding_beside_a_spaced_secret_is_decided_by_the_scrubbed_text(tmp_path: Path, stream: str) -> None:
    environ = {"DEPLOY_SECRET": "violet" + " " * 4 + "pineapple"}
    whole = _streamed(tmp_path / "whole", stream, ("hello" + " " * 9) * 5000, environ)
    assert whole == {**whole, "text": " ".join(["hello"] * 5000)}
    assert "cut" not in whole
    long = _streamed(tmp_path / "long", stream, ("hello" + " " * 9) * 70_000, environ)
    assert long["text"] == " ".join(["hello"] * 70_000)[: telemetry.ASSISTANT_TEXT_BYTES]
    assert long["cut"] is True


@pytest.mark.parametrize("harness", ["claude", "cursor"])
@pytest.mark.parametrize(
    "start, rest",
    [
        ("a" * 15_000 + " " * 3, "\n" + "b" * 4996),
        ("Start ", "\nend"),
        ("x" + " " * 20, "\t\ty"),
        ("x  ", "y"),
        ("x" + " " * 19 + "\n", "\ty"),
        ("a" + " " * 10 + "x" + " " * 19 + "\n", "\ty"),
    ],
)
def test_a_snapshot_after_its_own_delta_replaces_it(tmp_path: Path, harness: str, start: str, rest: str) -> None:
    session, _, _, _ = _session(tmp_path, harness=harness, environ={"DEPLOY_SECRET": "violet pineapple"})
    session.consume(io.BytesIO(_stream(_assistant(start, delta=True), _assistant(start + rest))))
    session.finish(0)
    [event] = [event for event in _replay(tmp_path) if event["kind"] == "assistant"]
    assert event == {**event, "text": telemetry.Scrubber({"DEPLOY_SECRET": "violet pineapple"}).scrub_message(start + rest)}
    assert "cut" not in event


@pytest.mark.parametrize("harness", ["claude", "cursor"])
@pytest.mark.parametrize(
    "start, snapshot",
    [
        ("x" + " " * 2, "x \ty"),
        ("x" + " " * 3, "x" + " " * 2 + "y"),
        ("x  \n", "x  \ty"),
        ("x  \n", "x  \t\ty"),
        ("a" + " " * 10 + "x  \n", "a" + " " * 10 + "x  \ty"),
    ],
)
def test_a_snapshot_that_does_not_extend_the_delta_is_appended(
    tmp_path: Path, harness: str, start: str, snapshot: str
) -> None:
    session, _, _, _ = _session(tmp_path, harness=harness, environ={"DEPLOY_SECRET": "violet pineapple"})
    session.consume(io.BytesIO(_stream(_assistant(start, delta=True), _assistant(snapshot))))
    session.finish(0)
    [event] = [event for event in _replay(tmp_path) if event["kind"] == "assistant"]
    assert event["text"] == telemetry.Scrubber({"DEPLOY_SECRET": "violet pineapple"}).scrub_message(start + snapshot)


@pytest.mark.parametrize("harness", ["claude", "codex", "cursor", "agy"])
def test_multiline_markdown_blocks_and_indentation_survive_recording(tmp_path: Path, harness: str) -> None:
    msg = (
        "# Heading\r\n\r\n\r\n- First\n  - Nested\n\t- Tab nested\n- Second\n\n"
        f"```py\ndef f():\n    return 1\n```\n\nSecret {ENV_SECRET} and [link](https://example.org/run)"
    )
    session, _, _, _ = _session(tmp_path, harness=harness, environ={"DEPLOY_SECRET": ENV_SECRET})
    mid = len(msg) // 2
    events = (
        [_agent_message(msg)] if harness == "codex"
        else [_agy_response(msg[:mid], step_index=1, state="RUNNING"), _agy_response(msg[mid:], step_index=1, state="DONE")]
        if harness == "agy"
        else [*(_assistant(msg[i : i + 17], delta=True) for i in range(0, len(msg), 17)), _assistant(msg)]
    )
    session.consume(io.BytesIO(_stream(*events)))
    session.finish(0)
    [event] = [event for event in _replay(tmp_path) if event["kind"] == "assistant"]
    assert event["text"] == (
        "# Heading\n\n- First\n  - Nested\n    - Tab nested\n- Second\n\n"
        "```py\ndef f():\n    return 1\n```\n\nSecret [redacted-env] and [link]([redacted-url]"
    )
    no_secret(event)


@pytest.mark.parametrize("environ", [{}, {"DEPLOY_SECRET": "violet pineapple"}])
@pytest.mark.parametrize("parts", [
    ("# Results\r\n\r\n- First  \r", "\n- Second"), ("# Results\r\n", "\r\n- First  \r\n- Second"),
    ("x\r\n", "\ny"), ("x   \r", "  y"), ("x   ", "\r  y"), ("  \r", "\n  x"),
])
def test_split_crlf_deltas_and_snapshot_match_unsplit_recording(
    tmp_path: Path, environ: dict[str, str], parts: tuple[str, str]
) -> None:
    full, scrub = "".join(parts), telemetry.Scrubber(environ)
    expected = telemetry.Replay(None, scrub).assistant_text(full)["text"]
    for seq, snap in ((parts, False), (parts, True), ((parts[0],), True)):
        emitted: list[str] = []
        replay = telemetry.Replay(None, scrub)
        replay.emit = lambda now, kind, **kw: emitted.append(kw["text"])
        for index, part in enumerate(seq):
            replay.assistant(index + 1, "assistant", part, done=not snap and index == len(seq) - 1)
        if snap:
            replay.assistant(len(seq) + 1, "assistant", full, done=True, snapshot=True)
        assert emitted == [expected]
    for harness in ("claude", "cursor"):
        session, _, _, _ = _session(tmp_path / harness, harness=harness, environ=environ)
        session.consume(io.BytesIO(_stream(*(_assistant(p, delta=True) for p in parts), _assistant(full))))
        session.finish(0)
        assert [e["text"] for e in _replay(tmp_path / harness) if e["kind"] == "assistant"] == [expected]


@pytest.mark.parametrize("secret, text", [
    ("violet \t  pineapple", "x violet \t  pineapple" + " " * 20 + "y"),
    ("violet\n  pineapple", "# Title\n\n" + " \n" * 40 + "violet\n  pineapple\n\n  - item"),
    ('"  tok"', "a" + " " * 20 + "tok" + "\n" * 20 + "  b"),
    ("a  b", " " * 60 + "a" + " " * 9 + "b\r\n\r\n  c"),
    ("tok", "a" + " \n" * 100 + "    tok\n" + " " * 60 + "d"),
])
def test_squeezing_message_whitespace_never_changes_what_scrub_message_shows(secret: str, text: str) -> None:
    scrub = telemetry.Scrubber({"DEPLOY_SECRET": secret})
    squeezed = scrub.squeeze_message(text)
    assert len(squeezed) < len(text)
    assert scrub.scrub_message(squeezed, telemetry.SCRUB_LIMIT) == scrub.scrub_message(text, telemetry.SCRUB_LIMIT)
    assert (secret.strip('"') in text) == ("[redacted-env]" in scrub.scrub_message(text, telemetry.SCRUB_LIMIT))


def test_learn_prior_redaction_aligns_multiline_assistant_record() -> None:
    raw, prior = "# Summary\n\n- Fixed secret-alpha-77\n- Done", f"# Summary\n\n- Fixed {telemetry.HIDDEN}\n- Done"
    scrub = telemetry.Scrubber({})
    assert scrub.learn_prior_redaction(raw, prior, limit=telemetry.SCRUB_LIMIT, cut_paths=False, store_override=False, preserve_lines=True)
    assert scrub.scrub_message(raw, telemetry.ASSISTANT_SCAN_CHARS) == prior
