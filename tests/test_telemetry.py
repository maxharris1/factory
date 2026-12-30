"""Job telemetry on the runner side (issue #93, lib/telemetry.py).

Parse fixtures for both CLIs' streams, scrubbing, the raw log's size cap,
the session's table row, and `orch job run` end to end with a fake harness.
No real CLI, network or ssh: the harness is a script in tmp_path.
"""

from __future__ import annotations

import ast
import importlib.util
import io
import json
import math
import os
import shutil
import warnings
import shlex
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

import pytest

from lib import job_run, pricing, steer_control, telemetry, waiter
from lib.device_steer import transition_line
from lib.harnesses.resume_steer import Phase, State, Steer, resume_command, step
from lib.pstack_pin import load_pin
from lib.queue import BUSY_TIMEOUT_SECONDS, JobRequest, SQLiteJobQueue
from lib.steer_control import new_request
from lib.telemetry import (
    EventLog,
    Scrubber,
    Session,
    SkillReads,
    Summary,
    count_tests,
    exit_reason,
    harness_argv,
    last_seen,
    start_session,
    stream_flags,
)
from tests.conftest import NO_SHARED_CACHE
from tests.pool_helpers import LOCAL_BOX_MACHINES, pool_claim
from tests.test_cursor_driver import CURSOR_HANDOFF_CASES
from tests.test_remote_start import past_uncontained

ROOT = Path(__file__).resolve().parents[1]
ORCH = ROOT / "bin" / "orch"
FIXTURES = ROOT / "tests" / "fixtures" / "telemetry"
# Fake secrets, built at runtime so no literal token shape sits in the repo.
GH_TOKEN = "gh" + "p_" + "Ab1Cd2Ef3Gh4Ij5Kl6Mn7Op8Qr9St0Uv1Wx2"
API_KEY = "sk" + "-proj-" + "Zq8Yw7Xv6Ut5Sr4Qp3On2Ml1"
ENV_SECRET = "hunter2-" + "very-private-value"


def fixture_lines(name: str) -> list[str]:
    text = (FIXTURES / name).read_text(encoding="utf-8")
    text = text.replace("@@GH_TOKEN@@", GH_TOKEN).replace("@@API_KEY@@", API_KEY)
    return text.splitlines()


def parse(name: str, harness: str) -> Summary:
    summary = Summary(harness, Scrubber({}))
    for index, line in enumerate(fixture_lines(name)):
        summary.feed(json.loads(line), 1000.0 + index)
    return summary


def no_secret(value: object) -> None:
    text = json.dumps(value) if not isinstance(value, str) else value
    for secret in (GH_TOKEN, API_KEY, ENV_SECRET):
        assert secret not in text


# --- the harness argv -------------------------------------------------------------


def test_claude_print_mode_gets_stream_json_and_verbose() -> None:
    argv, harness = harness_argv(["claude", "-p", "--dangerously-skip-permissions"])
    assert harness == "claude"
    assert argv == [
        "claude", "--output-format", "stream-json", "--verbose", "-p",
        "--dangerously-skip-permissions",
    ]
    argv, _ = harness_argv(["/usr/local/bin/claude", "--print", "--verbose"])
    assert argv == ["/usr/local/bin/claude", "--output-format", "stream-json", "--print", "--verbose"]


def test_a_claude_command_that_picks_its_own_output_or_is_interactive_runs_as_given() -> None:
    for command in (
        ["claude", "-p", "--output-format", "json"],
        ["claude", "-p", "--output-format=text"],
        ["claude", "--continue"],
    ):
        assert harness_argv(command) == (command, "claude")


def test_codex_exec_gets_json_right_after_exec() -> None:
    argv, harness = harness_argv(["codex", "-m", "gpt-5", "exec", "--full-auto", "-"])
    assert harness == "codex"
    assert argv == ["codex", "-m", "gpt-5", "exec", "--json", "--full-auto", "-"]
    for command in (["codex", "exec", "--json", "-"], ["codex", "resume"], ["codex", "--", "exec"]):
        assert harness_argv(command) == (command, "codex")


@pytest.mark.parametrize(
    "command, expected",
    [
        (
            ["codex", "--profile", "exec", "exec", "--help"],
            ["codex", "--profile", "exec", "exec", "--json", "--help"],
        ),
        (
            ["codex", "-p", "exec", "-m", "exec", "e", "-"],
            ["codex", "-p", "exec", "-m", "exec", "e", "--json", "-"],
        ),
        (
            ["codex", "-c", "exec", "--profile=exec", "exec", "-"],
            ["codex", "-c", "exec", "--profile=exec", "exec", "--json", "-"],
        ),
        (
            ["codex", "exec", "-", "--", "--json"],
            ["codex", "exec", "--json", "-", "--", "--json"],
        ),
        (["codex", "--profile", "exec", "resume"], ["codex", "--profile", "exec", "resume"]),
        (["codex", "-m", "exec"], ["codex", "-m", "exec"]),
        (["codex", "review", "exec"], ["codex", "review", "exec"]),
    ],
)
def test_codex_json_goes_after_the_exec_subcommand_never_an_option_value(
    command: list[str], expected: list[str]
) -> None:
    assert harness_argv(command) == (expected, "codex")


def test_any_other_command_runs_unchanged() -> None:
    for command in ([sys.executable, "-c", "pass"], ["unknown-agent", "-p"], []):
        assert harness_argv(command) == (command, None)


# --- parsing both CLIs' streams -----------------------------------------------------


def test_claude_stream_json_fixture_parses_into_the_summary() -> None:
    summary = parse("claude_stream.jsonl", "claude")
    assert summary.events == 12
    assert summary.turns == 6  # the result event's num_turns
    assert dict(summary.tool_calls) == {"Read": 1, "Edit": 1, "Bash": 2}
    assert summary.files_touched == 1
    assert summary.commands == 2
    assert (summary.test_runs, summary.tests_passed, summary.tests_failed) == (1, 41, 1)
    # tokens in counts every input token, cached ones included (Codex's convention).
    assert (summary.tokens_in, summary.tokens_cached, summary.tokens_out) == (5460, 5000, 300)
    assert summary.cost_usd == pytest.approx(0.4213)
    assert summary.cli_reason == "success"
    assert summary.last_event_at == 1011.0
    steps = [(step["kind"], step["status"], step["label"]) for step in summary.steps]
    assert steps == [
        ("tool", "ok", "Read"), ("tool", "ok", "Edit"), ("command", "error", "command"), ("command", "ok", "command"),
    ]
    no_secret(summary.row())


def test_claude_live_counts_before_the_result_dedupe_repeated_message_usage() -> None:
    summary = Summary("claude", Scrubber({}))
    for index, line in enumerate(fixture_lines("claude_stream.jsonl")[:-1]):
        summary.feed(json.loads(line), float(index))
    assert summary.turns == 5  # msg_01 arrives twice and counts once
    assert summary.tokens_in == (1210 + 1220 + 1310 + 1410 + 1710)
    assert summary.tokens_out == 5 + 40 + 30 + 20 + 200
    assert summary.cost_usd is None and summary.cli_reason is None


def test_codex_exec_json_fixture_parses_into_the_summary() -> None:
    summary = parse("codex_exec.jsonl", "codex")
    assert summary.events == 13
    assert summary.turns == 1
    assert dict(summary.tool_calls) == {"shell": 3, "file_change": 1, "mcp:github.get_pr": 1}
    assert summary.files_touched == 2
    assert summary.commands == 3
    assert (summary.test_runs, summary.tests_passed, summary.tests_failed) == (1, 2, 0)
    assert (summary.tokens_in, summary.tokens_cached, summary.tokens_out) == (24763, 24448, 122)
    assert summary.cost_usd is None  # Codex reports no cost
    assert summary.cli_reason == "completed"
    statuses = [(step["label"], step["status"]) for step in summary.steps]
    assert statuses == [
        ("command", "ok"), ("edit 2 files", "ok"), ("command", "ok"), ("mcp:github.get_pr", "ok"), ("command", "error"),
    ]
    no_secret(summary.row())


def test_claude_tokens_are_the_session_total_over_every_model_helpers_included(tmp_path: Path) -> None:
    session, db, _, _ = _session(tmp_path)
    session.consume(io.BytesIO((FIXTURES / "claude_helpers_stream.jsonl").read_bytes()))
    session.finish(0)
    row = _row(db)
    stored = (row["tokens_in"], row["tokens_cached"], row["tokens_out"])
    assert stored == (7 + 58000 + 12700 + 4 + 20000 + 30000, 58000 + 20000, 350 + 120)
    assert stored != (4 + 700 + 43000, 43000, 6)
    assert row["tokens_unknown"] == 0 and row["cost_usd"] == pytest.approx(0.5)


@pytest.mark.parametrize("model_usage", [{}, {"claude-opus-5-5": None}, None])
def test_claude_without_model_usage_keeps_the_result_usage(model_usage: object) -> None:
    usage = {"input_tokens": 100, "cache_read_input_tokens": 1000, "output_tokens": 200}
    summary = _feed(Summary("claude", Scrubber({})),
                    {"type": "result", "subtype": "success", "usage": usage, "modelUsage": model_usage})
    assert (summary.tokens_in, summary.tokens_cached, summary.tokens_out) == (1100, 1000, 200)


CODEX_154 = FIXTURES / "codex_154_review"


def _codex_session(tmp_path: Path, home: Path) -> tuple[Session, Path]:
    db = tmp_path / "orch.db"
    session = Session(
        connect=lambda: sqlite3.connect(db), job_id="job-154", bot="codex-bot", repo="acme/widgets",
        harness="codex", flags=stream_flags(["codex", "exec", "-"]), raw_log=None, scrub=Scrubber({}),
        log=lambda _m: None, stdout=io.BytesIO(), clock=lambda: 1794673532.0, rollout_home=str(home),
    )
    return session, db


def test_a_codex_review_stores_codex_own_session_total_not_the_turn_sums(tmp_path: Path) -> None:
    session, db = _codex_session(tmp_path, CODEX_154)
    session.consume(io.BytesIO((CODEX_154 / "exec.jsonl").read_bytes()))
    session.finish(0)
    row = _row(db, "job-154")
    assert (row["tokens_in"], row["tokens_cached"], row["tokens_out"]) == (5_200_000, 4_900_000, 40_000)
    assert row["tokens_in"] + row["tokens_out"] != 2100
    assert row["tokens_unknown"] == 0


def test_a_codex_turn_after_the_rollout_total_never_adds_to_it(tmp_path: Path) -> None:
    home = tmp_path / "codex-home"
    shutil.copytree(CODEX_154, home)
    [rollout] = (home / "sessions").rglob("rollout-*.jsonl")
    session, db = _codex_session(tmp_path, home)
    session.consume(io.BytesIO((CODEX_154 / "exec.jsonl").read_bytes()))
    session.flush()
    with rollout.open("ab") as out:
        out.write(b'{"timestamp":"2026-11-14T16:50:00.000Z","type":"event_msg","payload":'
                  b'{"type":"token_count","info":null,"rate_limits":null}}\n')
    session.consume(io.BytesIO(b'{"type":"turn.completed","usage":'
                               b'{"input_tokens":900,"cached_input_tokens":800,"output_tokens":70}}\n'))
    session.finish(0)
    row = _row(db, "job-154")
    assert (row["tokens_in"], row["tokens_cached"], row["tokens_out"]) == (5_200_000, 4_900_000, 40_000)


NULL_TOKEN_COUNT = (b'{"timestamp":"2026-11-14T16:50:00.000Z","type":"event_msg","payload":'
                    b'{"type":"token_count","info":null,"rate_limits":null}}\n')


@pytest.mark.parametrize("prior_flush", [False, True])
def test_a_last_token_count_without_info_keeps_the_last_session_total(tmp_path: Path, prior_flush: bool) -> None:
    home = tmp_path / "codex-home"
    shutil.copytree(CODEX_154, home)
    [rollout] = (home / "sessions").rglob("rollout-*.jsonl")
    session, db = _codex_session(tmp_path, home)
    session.consume(io.BytesIO((CODEX_154 / "exec.jsonl").read_bytes()))
    if prior_flush:
        session.flush()
    with rollout.open("ab") as out:
        out.write(NULL_TOKEN_COUNT)
    session.finish(0)
    row = _row(db, "job-154")
    assert (row["tokens_in"], row["tokens_cached"], row["tokens_out"]) == (5_200_000, 4_900_000, 40_000)


CODEX_154_THREAD = "00000000-0000-4000-8000-000000000154"


def _helper_rollout(parent: Path, thread: str, meta: dict, name: str | None = None) -> Path:
    lines = parent.read_text().splitlines()
    first = json.loads(lines[0])
    first["payload"].update(id=thread, **meta)
    path = parent.with_name(name or parent.name.replace(CODEX_154_THREAD, thread))
    path.write_text("\n".join([json.dumps(first), *lines[1:]]) + "\n")
    return path


def test_a_codex_job_total_includes_every_helper_agent_it_spawned(tmp_path: Path) -> None:
    home = tmp_path / "codex-home"
    shutil.copytree(CODEX_154, home)
    [parent] = (home / "sessions").rglob("rollout-*.jsonl")
    root = CODEX_154_THREAD
    child, grandchild = "00000000-0000-4000-8000-000000000155", "00000000-0000-4000-8000-000000000156"
    _helper_rollout(parent, child, {"parent_thread_id": root})
    later = parent.parent.parent / "15"
    later.mkdir()
    _helper_rollout(parent, grandchild,
                    {"source": {"subagent": {"thread_spawn": {"parent_thread_id": child, "depth": 2}}}}
                    ).rename(later / f"rollout-2026-11-15T00-10-00-{grandchild}.jsonl")
    _helper_rollout(parent, "00000000-0000-4000-8000-000000000157",
                    {"parent_thread_id": "00000000-0000-4000-8000-000000000999"})
    _helper_rollout(parent, "00000000-0000-4000-8000-000000000158", {"parent_thread_id": root},
                    name="rollout-2026-11-13T09-00-00-00000000-0000-4000-8000-000000000158.jsonl")
    session, db = _codex_session(tmp_path, home)
    session.consume(io.BytesIO((CODEX_154 / "exec.jsonl").read_bytes()))
    session.finish(0)
    row = _row(db, "job-154")
    assert (row["tokens_in"], row["tokens_cached"], row["tokens_out"]) == (15_600_000, 14_700_000, 120_000)


HELPER_155 = "00000000-0000-4000-8000-000000000155"
BIG_TOOL_OUTPUT = (json.dumps({"timestamp": "2026-11-14T16:48:00.000Z", "type": "response_item",
                               "payload": {"type": "function_call_output", "call_id": "call-1",
                                           "output": "x" * 200_000}}) + "\n").encode()
SMALLER_TOKEN_COUNT = (b'{"timestamp":"2026-11-14T16:50:00.000Z","type":"event_msg","payload":'
                       b'{"type":"token_count","info":{"total_token_usage":{"input_tokens":2600000,'
                       b'"cached_input_tokens":2400000,"output_tokens":21000,"total_tokens":2621000}},'
                       b'"rate_limits":null}}\n')


def _parent_and_helper(tmp_path: Path) -> tuple[Session, Path, dict[str, Path]]:
    home = tmp_path / "codex-home"
    shutil.copytree(CODEX_154, home)
    [parent] = (home / "sessions").rglob("rollout-*.jsonl")
    helper = _helper_rollout(parent, HELPER_155, {"parent_thread_id": CODEX_154_THREAD})
    session, db = _codex_session(tmp_path, home)
    session.consume(io.BytesIO((CODEX_154 / "exec.jsonl").read_bytes()))
    session.flush()
    assert _stored_tokens(db) == (10_400_000, 9_800_000, 80_000, 0)
    return session, db, {"parent": parent, "helper": helper}


def _stored_tokens(db: Path) -> tuple:
    row = _row(db, "job-154")
    return row["tokens_in"], row["tokens_cached"], row["tokens_out"], row["tokens_unknown"]


@pytest.mark.parametrize("rollout", ["helper", "parent"])
def test_a_rollout_total_pushed_out_of_the_read_window_keeps_its_share_of_the_job_total(
    tmp_path: Path, rollout: str
) -> None:
    session, db, rollouts = _parent_and_helper(tmp_path)
    with rollouts[rollout].open("ab") as out:
        out.write(BIG_TOOL_OUTPUT * 22 + NULL_TOKEN_COUNT)
    session.finish(0)
    assert _stored_tokens(db) == (10_400_000, 9_800_000, 80_000, 0)


def test_a_helper_rollout_that_cannot_be_read_keeps_its_share_of_the_job_total(tmp_path: Path) -> None:
    session, db, rollouts = _parent_and_helper(tmp_path)
    rollouts["helper"].unlink()
    session.finish(0)
    assert _stored_tokens(db) == (10_400_000, 9_800_000, 80_000, 0)


def test_a_newer_smaller_total_for_the_same_rollout_replaces_its_share(tmp_path: Path) -> None:
    session, db, rollouts = _parent_and_helper(tmp_path)
    with rollouts["helper"].open("ab") as out:
        out.write(SMALLER_TOKEN_COUNT)
    session.finish(0)
    assert _stored_tokens(db) == (5_200_000 + 2_600_000, 4_900_000 + 2_400_000, 40_000 + 21_000, 0)


def test_codex_turn_failures_and_errors_become_the_exit_reason() -> None:
    summary = Summary("codex", Scrubber({}))
    summary.feed({"type": "turn.started"}, 1.0)
    summary.feed({"type": "turn.failed", "error": {"message": f"401 with key {API_KEY}"}}, 2.0)
    assert summary.cli_reason == "turn failed"
    assert summary.steps[-1] == {"at": 2.0, "kind": "error", "status": "error", "label": "turn failed"}
    summary.feed({"type": "error", "message": "stream disconnected"}, 3.0)
    assert summary.cli_reason == "error"
    no_secret(summary.row())
    no_secret(summary.cli_reason)


def test_unknown_and_malformed_events_are_counted_and_ignored() -> None:
    summary = Summary("claude", Scrubber({}))
    for event in (
        {"type": "assistant", "message": "not a dict"},
        {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "nope"}]}},
        {"type": "item.completed", "item": ["x"]},
        {"type": "something-new"},
        {"no": "type"},
    ):
        summary.feed(event, 5.0)
    assert summary.events == 5
    assert summary.turns == 0 and not summary.steps and not summary.tool_calls


def test_claude_result_reasons_are_fixed_labels() -> None:
    for subtype, is_error, reason in [
        ("success", False, "success"), ("success", True, "error"), ("error_max_turns", True, "max turns reached"),
        ("error_max_budget_usd", True, "error"), (f"weird {API_KEY}", False, "finished"), (None, False, "finished"),
        (["x"], False, "finished"),
    ]:
        summary = Summary("claude", Scrubber({}))
        summary.feed({"type": "result", "subtype": subtype, "is_error": is_error, "result": API_KEY}, 1.0)
        assert summary.cli_reason == reason


def test_recent_steps_are_capped_and_files_only_counted() -> None:
    summary = Summary("claude", Scrubber({}))
    for index in range(telemetry.RECENT_STEPS + 15):
        summary.feed(
            {"type": "assistant", "message": {"id": f"m{index}", "content": [
                {"type": "tool_use", "id": f"t{index}", "name": "Write",
                 "input": {"file_path": f"src/file{index}.py"}}]}},
            float(index),
        )
    assert len(summary.steps) == telemetry.RECENT_STEPS
    assert summary.files_touched == telemetry.RECENT_STEPS + 15
    assert "files" not in summary.row() and "src/file" not in json.dumps(summary.row())


@pytest.mark.parametrize(
    ("command", "output", "expected"),
    [
        ("pytest -q", "...\n3 failed, 10 passed, 1 error in 1.0s\n", (10, 4)),
        ("npx jest", "Test Suites: 1 failed, 1 total\nTests:       2 failed, 5 passed, 7 total\nTime: 1s", (5, 2)),
        ("cargo test", "test result: ok. 4 passed; 0 failed; 0 ignored\ntest result: FAILED. 1 passed; 2 failed;", (5, 2)),
        ("make test", "all good, nothing counted", None),
        ("ls -la", "3 passed", None),
    ],
)
def test_count_tests(command: str, output: str, expected) -> None:
    assert count_tests(command, output) == expected


def test_exit_reason_names_the_cli_reason_and_how_the_process_ended() -> None:
    assert exit_reason(0, "success") == "success; exit 0"
    assert exit_reason(1, None) == "exit 1"
    assert exit_reason(143, "completed") == "completed; killed by signal 15"
    assert exit_reason(127, None) == "could not start (exit 127)"
    assert exit_reason(None, None) == "runner error"


# --- scrubbing -----------------------------------------------------------------------


def test_scrubber_removes_env_values_token_shapes_and_auth_headers() -> None:
    scrub = Scrubber({"MY_SERVICE_TOKEN": ENV_SECRET, "HOME": "/home/claude-bot", "SHORT_KEY": "abc"})
    text = scrub(f"echo {ENV_SECRET} && curl -H 'Authorization: token {GH_TOKEN}' x", limit=300)
    assert ENV_SECRET not in text and GH_TOKEN not in text
    assert "[redacted-env]" in text
    assert scrub(f"export OPENAI_API_KEY={API_KEY}").startswith("export OPENAI_API_KEY=[redacted")
    assert scrub("cat /home/claude-bot/notes") == "cat /home/claude-bot/notes"  # HOME is not secret
    assert "abc" not in scrub("echo abc")  # a short secret is scrubbed too
    assert scrub("a\nb\tc") == "a b c"
    long = scrub("x " * 400)
    assert len(long) == telemetry.LABEL_LIMIT and long.endswith("…")


@pytest.mark.parametrize("prefix", ["", "deploy --pin ", "x " * 2000])
def test_the_scrubber_matches_a_secret_before_it_cuts_the_text(prefix: str) -> None:
    """#100 r9 finding 2: a 2,400-character secret is matched whole, then the text is cut."""
    secret = "walrusharbor" * 200
    scrub = Scrubber({"DEPLOY_PASSWORD": secret})
    for limit in (telemetry.LABEL_LIMIT, 300):
        text = scrub(prefix + secret + " done", limit=limit)
        assert "walr" not in text and "harbor" not in text, text


def test_a_text_too_long_to_match_whole_is_hidden_whole() -> None:
    scrub = Scrubber({"DEPLOY_PASSWORD": "walrusharbor"})
    fits = "y " * (telemetry.SCRUB_LIMIT // 2)
    assert scrub(fits) == fits[: telemetry.LABEL_LIMIT - 1] + "…"
    assert scrub(fits + "y") == telemetry.HIDDEN


# --- the raw log's size cap ------------------------------------------------------------


def test_raw_log_is_private_and_rotates_at_its_cap(tmp_path: Path) -> None:
    messages: list[str] = []
    path = tmp_path / "state" / "job-1" / "events.jsonl"
    log = EventLog(path, max_bytes=100, log=messages.append)
    line = b'{"type":"turn.started"}\n'  # 24 bytes
    for _ in range(10):
        log.write(line)
    log.close()
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    rotated = path.with_name("events.jsonl.1")
    assert stat.S_IMODE(rotated.stat().st_mode) == 0o600
    assert path.stat().st_size <= 100 and rotated.stat().st_size <= 100
    assert sorted(p.name for p in path.parent.iterdir()) == ["events.jsonl", "events.jsonl.1"]
    # 4 lines fit under 100 bytes: [4][4][2] written, the first 4 rotated out.
    assert (rotated.stat().st_size, path.stat().st_size) == (4 * len(line), 2 * len(line))
    assert messages == []


def test_raw_log_default_cap_is_about_20_mb() -> None:
    assert telemetry.MAX_LOG_BYTES == 20 * 1024 * 1024


def test_an_unwritable_raw_log_is_one_line_and_never_stops_the_run(tmp_path: Path) -> None:
    blocked = tmp_path / "file"
    blocked.write_text("not a directory")
    messages: list[str] = []
    log = EventLog(blocked / "job" / "events.jsonl", log=messages.append)
    log.write(b"x\n")
    assert len(messages) == 1 and messages[0].startswith("telemetry: raw event log off")


# --- the session: tee, summary and table row --------------------------------------------


def _session(
    tmp_path: Path,
    *,
    harness: str = "claude",
    connect=None,
    max_bytes: int = telemetry.MAX_LOG_BYTES,
    environ=None,
    worker_env=False,
    skills=None,
    clock=None,
    monotonic=None,
    schedule=None,
    text=True,
    job_id: str = "job-abc",
    parent_job_id: str | None = None,
    observe_only: bool = False,
    defer_replay_truncate: bool = False,
):
    db = tmp_path / "orch.db"
    messages: list[str] = []
    out = io.BytesIO()
    ticks = iter(range(2000, 100000))
    timing = {}
    if monotonic is not None:
        timing["monotonic"] = monotonic
    if schedule is not None:
        timing["schedule"] = schedule
    session = Session(
        connect=connect or (lambda: sqlite3.connect(db)),
        job_id=job_id,
        bot=f"{harness}-bot",
        repo="acme/widgets",
        harness=harness,
        flags=stream_flags([harness]),
        raw_log=EventLog(tmp_path / "state" / "events.jsonl", max_bytes=max_bytes, log=messages.append),
        scrub=Scrubber(environ or {}, blind=worker_env),
        log=messages.append,
        stdout=out,
        clock=clock or (lambda: float(next(ticks))),
        worker_env=worker_env,
        skills=skills,
        text=text,
        parent_job_id=parent_job_id,
        observe_only=observe_only,
        defer_replay_truncate=defer_replay_truncate,
        **timing,
    )
    return session, db, out, messages


def _row(db: Path, job_id: str = "job-abc") -> dict:
    with sqlite3.connect(db) as connection:
        connection.row_factory = sqlite3.Row
        return dict(connection.execute("SELECT * FROM job_telemetry WHERE job_id = ?", (job_id,)).fetchone())


@pytest.mark.parametrize(
    ("stored", "marker", "unknown", "tokens_in", "expected", "estimated"),
    [
        (4.50, 1, 0, 1_000_000, 4.50, True),
        (0.0, 0, 1, 0, 0.0, False),
        (1.25, None, None, 0, 1.25, False),
        (None, None, None, 1_000_000, 2.50, True),
        (-1, 0, 0, 1_000_000, 2.50, True),
        (float("inf"), 1, 0, 1_000_000, 2.50, True),
        pytest.param(10**400, 0, 0, 1_000_000, 2.50, True, id="oversized-stored-cost"),
        pytest.param(None, None, 0, 10**400, None, False, id="oversized-token-count"),
        (False, None, 0, 1_000_000, 2.50, True),
        (None, None, 1, 1_000_000, None, False),
        (None, None, 0, 0, None, False),
    ],
)
def test_resolve_cost_preserves_provenance(stored, marker, unknown, tokens_in, expected, estimated) -> None:
    usage = dict(tokens_in=tokens_in, tokens_cached=0, tokens_out=0)
    cost = pricing.resolve_cost("codex", stored, cost_estimated=marker, tokens_unknown=unknown, **usage)
    assert (cost.cost_usd, cost.estimated) == (expected, estimated)
    assert cost.reported_usd == (None if estimated else expected)
    assert cost.flag == (None if expected is None else int(estimated))


@pytest.mark.parametrize(
    ("harness", "rates", "expected"),
    [
        ("claude", None, 3.75),
        ("custom", {"custom": (1, 1, 2, 1)}, 2.0),
        ("unpriced", None, None),
        ("custom", {"custom": (1, 1, float("inf"), 1)}, None),
    ],
)
def test_resolver_and_scalar_price_cache_writes(harness, rates, expected) -> None:
    usage = dict(tokens_in=1_000_000, tokens_cached=0, tokens_cache_write=1_000_000, tokens_out=0)
    cost = pricing.resolve_cost(harness, None, pricing=rates, **usage)
    assert cost.cost_usd == pricing.effective_cost_usd(harness, None, pricing=rates, **usage) == expected
    assert cost.estimated == (expected is not None)


@pytest.mark.parametrize(
    ("unknown", "writes", "known"), [(0, 0, True), (1, 1, False), (None, 0, False), (None, 1, True)]
)
def test_tokens_known_uses_legacy_counts_only_without_a_flag(unknown, writes, known) -> None:
    assert pricing.tokens_known(unknown, tokens_in=0, tokens_cached=0, tokens_out=0, tokens_cache_write=writes) is known


@pytest.mark.parametrize(
    ("cost_fields", "expected", "expected_raw"),
    [
        ({"total_cost_usd": 1.25}, (1.25, 0), 1.25),
        ({"cost_usd": 0}, (0.0, 0), 0.0),
        ({"total_cost_usd": 0.0, "cost_usd": 1.5}, (0.0, 0), 0.0),
        ({"total_cost_usd": None, "cost_usd": 0.5}, (0.5, 0), 0.5),
        ({"total_cost_usd": -1, "cost_usd": 0.5}, (0.5, 0), 0.5),
        ({}, (3.0, 1), None),
        ({"total_cost_usd": -1}, (3.0, 1), None),
        ({"total_cost_usd": float("nan")}, (3.0, 1), None),
        ({"total_cost_usd": float("inf")}, (3.0, 1), None),
    ],
)
def test_session_records_cli_cost_or_fallback_estimate_and_marker(
    tmp_path: Path, cost_fields, expected, expected_raw
) -> None:
    session, db, _, messages = _session(tmp_path)
    session.consume(io.BytesIO(b'{"type":"assistant","message":{"usage":{"input_tokens":1000000}}}\n'))
    session.flush()
    live = _row(db)
    assert session.summary.cost_usd is None
    assert (live["tokens_in"], live["cost_usd"], live["cost_estimated"]) == (1_000_000, 3.0, 1)

    result = json.dumps({"type": "result", **cost_fields})
    session.consume(io.BytesIO((result + "\n").encode()))
    session.flush()
    live = _row(db)
    assert session.summary.cost_usd == expected_raw
    assert (live["cost_usd"], live["cost_estimated"]) == expected
    session.finish(0)
    final = _row(db)
    assert session.summary.cost_usd == expected_raw
    assert (final["cost_usd"], final["cost_estimated"]) == expected
    assert messages == []


@pytest.mark.parametrize(
    ("harness", "events", "expected_unknown", "expected", "expected_raw"),
    [
        pytest.param("claude", [], 1, (None, None), None, id="unknown-tokens-no-cost"),
        pytest.param(
            "claude",
            [{"type": "result", "subtype": "success", "total_cost_usd": 0.0}],
            1,
            (0.0, 0),
            0.0,
            id="unknown-tokens-zero-reported-cost",
        ),
        pytest.param(
            "claude",
            [{"type": "result", "subtype": "success", "total_cost_usd": 0.25}],
            1,
            (0.25, 0),
            0.25,
            id="unknown-tokens-positive-reported-cost",
        ),
        pytest.param(
            "claude",
            [{"type": "result", "subtype": "success", "usage": {"input_tokens": 0, "output_tokens": 0}}],
            0,
            (None, None),
            None,
            id="zero-tokens-known-no-cost",
        ),
        pytest.param(
            "grok",
            [{"type": "turn.completed", "usage": {"input_tokens": 1_000_000, "output_tokens": 100_000}}],
            0,
            (None, None),
            None,
            id="unpriced-harness-known-tokens",
        ),
        pytest.param(
            "claude",
            [
                {
                    "type": "result",
                    "subtype": "success",
                    "usage": {
                        "input_tokens": 0,
                        "cache_creation_input_tokens": 1_000_000,
                        "cache_read_input_tokens": 0,
                        "output_tokens": 0,
                    },
                }
            ],
            0,
            (3.75, 1),
            None,
            id="claude-cache-write-fallback",
        ),
        pytest.param(
            "codex",
            [
                {
                    "type": "turn.completed",
                    "usage": {
                        "input_tokens": 1_000_000,
                        "cached_input_tokens": 400_000,
                        "output_tokens": 200_000,
                    },
                }
            ],
            0,
            (3.6, 1),
            None,
            id="codex-fallback-estimate",
        ),
        pytest.param(
            "gemini",
            [
                {
                    "event": "result",
                    "result": {
                        "status": "SUCCESS",
                        "usage": {
                            "input_tokens": 800_000,
                            "cache_read_tokens": 400_000,
                            "output_tokens": 100_000,
                        },
                    },
                }
            ],
            0,
            (2.125, 1),
            None,
            id="gemini-fallback-estimate",
        ),
    ],
)
def test_session_cost_resolution_edges_and_harnesses(
    tmp_path: Path, harness: str, events: list[dict], expected_unknown: int, expected, expected_raw
) -> None:
    session, db, _, messages = _session(tmp_path, harness=harness)
    stream = "".join(json.dumps(event) + "\n" for event in events)
    session.consume(io.BytesIO(stream.encode()))
    session.finish(0)
    row = _row(db)
    assert row["tokens_unknown"] == expected_unknown
    assert session.summary.cost_usd == expected_raw
    assert (row["cost_usd"], row["cost_estimated"]) == expected
    assert messages == []


def test_session_tees_the_stream_and_writes_the_scrubbed_summary(tmp_path: Path) -> None:
    session, db, out, messages = _session(tmp_path)
    lines = fixture_lines("claude_stream.jsonl")
    stream = "\n".join([lines[0], "plain warning line", *lines[1:]]) + "\n"
    session.consume(io.BytesIO(stream.encode()))
    session.flush()
    live = _row(db)
    assert live["finished_at"] is None and live["exit_reason"] is None and live["events"] == 12
    session.finish(0)
    row = _row(db)
    assert out.getvalue() == b"plain warning line\n"  # JSON events stay out of run.log
    raw = (tmp_path / "state" / "events.jsonl").read_bytes()
    assert raw == stream.encode()  # the raw log keeps everything, on this machine only
    assert row["exit_code"] == 0 and row["exit_reason"] == "success; exit 0"
    assert row["finished_at"] is not None and row["updated_at"] >= live["updated_at"]
    assert (row["turns"], row["commands"], row["files_touched"]) == (6, 2, 1)
    assert (row["tests_passed"], row["tests_failed"], row["test_runs"]) == (41, 1, 1)
    assert (row["tokens_in"], row["tokens_cached"], row["tokens_out"]) == (5460, 5000, 300)
    assert row["cost_usd"] == pytest.approx(0.4213)
    assert json.loads(row["tool_calls"]) == {"Bash": 2, "Read": 1, "Edit": 1}
    assert len(json.loads(row["steps"])) == 4
    no_secret(row)
    assert messages == []
    session.flush()  # a flush after finish never rewrites the final row
    assert _row(db)["finished_at"] == row["finished_at"]


def test_session_skips_an_oversized_line_and_keeps_going(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(telemetry, "MAX_LINE_BYTES", 64)
    session, db, out, _ = _session(tmp_path)
    huge_event = json.dumps({"type": "user", "message": {"content": "y" * 500}})
    huge_text = "z" * 200
    stream = "\n".join([huge_event, huge_text, '{"type":"turn.started"}']) + "\n"
    session.consume(io.BytesIO(stream.encode()))
    session.finish(0)
    assert out.getvalue() == (huge_text + "\n").encode()
    assert _row(db)["turns"] == 1


def test_a_job_with_no_events_still_gets_a_row_with_its_exit(tmp_path: Path) -> None:
    session, db, _, _ = _session(tmp_path)
    session.consume(io.BytesIO(b""))
    session.finish(137)
    row = _row(db)
    assert row["events"] == 0 and row["exit_reason"] == "killed by signal 9"
    assert json.loads(row["steps"]) == []


def test_a_failing_table_write_is_one_log_line_and_never_raises(tmp_path: Path) -> None:
    def broken() -> sqlite3.Connection:
        raise sqlite3.OperationalError("database is locked")

    session, _, _, messages = _session(tmp_path, connect=broken)
    session.consume(io.BytesIO(b'{"type":"turn.started"}\n'))
    session.flush()
    session.flush()
    session.finish(0)
    assert len(messages) == 1 and "database is locked" in messages[0]


def test_a_malformed_event_is_skipped_with_one_line(tmp_path: Path, monkeypatch) -> None:
    session, db, _, messages = _session(tmp_path)

    def boom(self, event, now):
        raise KeyError("x")

    monkeypatch.setattr(Summary, "feed", boom)
    session.consume(io.BytesIO(b'{"type":"a"}\n{"type":"b"}\n'))
    session.finish(0)
    assert messages == ["telemetry: skipped an event (KeyError)"]


def test_env_secrets_are_scrubbed_from_tool_names(tmp_path: Path) -> None:
    session, db, _, _ = _session(tmp_path, environ={"DEPLOY_SECRET": ENV_SECRET})
    event = {"type": "assistant", "message": {"id": "m", "content": [
        {"type": "tool_use", "id": "t", "name": "Bash", "input": {"command": f"deploy --pass {ENV_SECRET}"}},
        {"type": "tool_use", "id": "u", "name": f"mcp__{ENV_SECRET}", "input": {}}]}}
    session.consume(io.BytesIO((json.dumps(event) + "\n").encode()))
    session.finish(0)
    row = _row(db)
    no_secret(row)
    assert [step["label"] for step in json.loads(row["steps"])] == ["command", "mcp__[redacted-env]"]


@pytest.mark.parametrize("secret", ["7", "42", "4821", "pw!"])
def test_a_short_env_secret_never_reaches_the_table(tmp_path: Path, secret: str) -> None:
    session, db, _, _ = _session(tmp_path, environ={"DEPLOY_PASSWORD": secret + "\n"})
    command = f"deploy -p{secret} --pin={secret}"
    events = [
        {"type": "assistant", "message": {"id": "m", "content": [
            {"type": "tool_use", "id": "t", "name": "Bash", "input": {"command": command}},
            {"type": "tool_use", "id": "u", "name": "Edit", "input": {"file_path": f"/w/{secret}.txt"}}]}},
        {"type": "turn.failed", "error": {"message": f"bad pin {secret}"}},
    ]
    session.consume(io.BytesIO("".join(json.dumps(e) + "\n" for e in events).encode()))
    session.finish(0)
    row = _row(db)
    labels = [step["label"] for step in json.loads(row["steps"])]
    assert labels == ["command", "Edit", "turn failed"]
    for text in (*labels, row["exit_reason"], row["tool_calls"]):
        assert secret not in text, text


QUOTED_SECRET = "walrus'" + 'har"b\\or'
QUOTING_ONLY_SECRETS = ["\\", "'", '"', ("'" + '"' + "\\") * 4]


def _unquoted(text: str) -> str:
    return "".join(char for char in text if char not in "'\"\\")


def _strings(value: object) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        return [text for pair in value.items() for item in pair for text in _strings(item)]
    if isinstance(value, (list, tuple)):
        return [text for item in value for text in _strings(item)]
    return []


def _decoded_once(text: str) -> set[str]:
    """What `text` reads as after one round of shell, JSON or Python string decoding."""
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", DeprecationWarning)
        found = {text.encode("latin-1", "backslashreplace").decode("unicode_escape", "replace")}
    try:
        found.update(shlex.split(text))
    except ValueError:
        pass
    for candidate in (text, f'"{text}"'):
        try:
            found.update(_strings(json.loads(candidate)))
        except ValueError:
            pass
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", SyntaxWarning)
            found.update(_strings(ast.literal_eval(text)))
    except (ValueError, SyntaxError, TypeError, MemoryError, RecursionError):
        pass
    return found


def _readings(title: str, rounds: int = 3) -> set[str]:
    readings = frontier = {title}
    for _ in range(rounds):
        frontier = {text for item in frontier for text in _decoded_once(item)} - readings
        readings = readings | frontier
    return readings


def readable(secret: str, title: str) -> bool:
    """Whether `secret`, or a line of it, reads back from `title` as written,
    with quoting ignored, or after up to three rounds of shell, JSON or Python
    string decoding."""
    for reading in _readings(title):
        for line in {secret, *secret.splitlines()}:
            if line in reading:
                return True
            if _unquoted(line) and _unquoted(line) in _unquoted(reading):
                return True
    return not _unquoted(secret) and any(char in title for char in "'\"\\")


@pytest.mark.parametrize("secret", [
    QUOTED_SECRET, "plainpass", "multi\nline-secret-tail", "'walrus'", "\\harbor\"", *QUOTING_ONLY_SECRETS,
])
def test_the_scrubber_hides_a_shell_quoted_env_secret(secret: str) -> None:
    commands = [
        shlex.join(["deploy", "--pin", secret]),
        "deploy --pin " + json.dumps(secret),
        "deploy --pin " + "".join("\\" + char for char in secret),
        "bash -lc " + shlex.quote(shlex.join(["deploy", "--pin", secret])),
        "deploy --pin " + "''".join(secret),
    ]
    scrub = Scrubber({"DEPLOY_PASSWORD": secret})
    for command in commands:
        text = scrub(command, limit=300)
        assert "[redacted-env]" in text, text
        assert not readable(secret, text), text


ESCAPED_SECRETS = [
    "walrus\tharbor",
    "walrus\u00e9harbor",
    "walrus\U0001f600harbor",
    "walrus\x01harbor\x7f",
    "wal/rus\u2028harbor",
    "walrus\\u00e9harbor",
    "walrus\\tharbor",
    QUOTED_SECRET + "\t\u00e9",
]
STRING_ENCODINGS = {
    "json": json.dumps,
    "json-utf8": lambda text: json.dumps(text, ensure_ascii=False),
    "json-object": lambda text: json.dumps({"pin": text}),
    "json-twice": lambda text: json.dumps(json.dumps({"pin": text})),
    "python": repr,
    "python-ascii": ascii,
}
SHELL_ENCODINGS = {
    "as-is": lambda text: text,
    "quoted": shlex.quote,
    "backslashed": lambda text: "".join("\\" + char for char in text),
    "per-character": lambda text: "".join(shlex.quote(char) for char in text),
    "nested": lambda text: shlex.quote("deploy --pin " + shlex.quote(text)),
}


@pytest.mark.parametrize("secret", ESCAPED_SECRETS)
def test_the_scrubber_hides_an_escaped_env_secret(secret: str) -> None:
    commands = [
        "deploy --pin " + shell(string(secret))
        for string in STRING_ENCODINGS.values()
        for shell in SHELL_ENCODINGS.values()
    ]
    commands.append(shlex.join(["deploy", "--json", json.dumps({"pin": secret})]))
    scrub = Scrubber({"DEPLOY_PASSWORD": secret})
    for command in commands:
        text = scrub(command, limit=300)
        assert "[redacted-env]" in text, (command, text)
        assert not readable(secret, text), (command, text)


def test_the_scrubber_reads_bash_ansi_c_and_locale_quoting() -> None:
    """A sub-agent description is free text (#147), so a secret written in
    bash's $'...' (with its \\E escape) or $"..." quoting goes too."""
    esc, plain = "walrus\x1bharbor-pin", "otter" + "lantern-key"
    scrub = Scrubber({"DEPLOY_PASSWORD": esc, "DEPLOY_TOKEN": plain})
    for word in (
        "$'walrus\\Eharbor-pin'",
        "$'walrus\\eharbor-pin'",
        "$'walr'$'us\x1bh'$'arbo'$'r-pi'$'n'",
        '$"otte"$"rlan"$"tern"$"-key"',
        "$'otter\\x6cantern-key'",
    ):
        assert scrub(f"check {word} now", 200) == "check [redacted-env] now", word
    assert scrub("echo $'it\\'s' $\"HOME\" $5", 200) == "echo $'it\\'s' $\"HOME\" $5"


def test_escape_decoding_keeps_text_that_holds_no_secret() -> None:
    scrub = Scrubber({"DEPLOY_PASSWORD": "walrus\u00e9harbor"})
    command = 'printf "a\\tb\\u00e9" --json \'{"k": "v\\n"}\''
    assert scrub(command, limit=300) == command


def test_a_blank_line_in_a_secret_does_not_strip_quoting_from_every_text() -> None:
    scrub = Scrubber({"DEPLOY_KEY": "first-key-line\n\n  \nsecond-key-line"})
    assert scrub("echo 'hi' \"there\"") == "echo 'hi' \"there\""
    assert scrub("cat 'first-key-line'") == "cat [redacted-env]"


def test_flags_and_system_session_variables_are_not_treated_as_secrets() -> None:
    scrub = Scrubber({
        "XDG_SESSION_ID": "3", "XDG_SESSION_TYPE": "tty", "XDG_SESSION_CLASS": "user",
        "CLAUDE_CODE_CHILD_SESSION": "1", "USE_KEYRING": "true", "AUTH_DISABLED": "0",
    })
    assert scrub("pytest -n 3 tests/user_tty.py; exit 1 0 true", limit=300) == "pytest -n 3 tests/user_tty.py; exit 1 0 true"


@pytest.mark.parametrize(
    ("event", "expected_estimated"),
    [
        ({"type": "turn.completed", "usage": {"input_tokens": 2**63, "output_tokens": 10**30}}, 1),
        ({"type": "turn.completed", "usage": {"input_tokens": 1e309, "cached_input_tokens": float("nan")}}, None),
        ({"type": "assistant", "message": {"id": "m", "usage": {"input_tokens": 2**64, "output_tokens": 1e309}}}, 1),
        (
            {
                "type": "result",
                "subtype": "success",
                "num_turns": 2**70,
                "usage": {"input_tokens": 2**63, "cache_read_input_tokens": 2**63},
                "total_cost_usd": 1e309,
            },
            1,
        ),
        ({"type": "result", "subtype": "success", "total_cost_usd": float("nan")}, None),
    ],
)
def test_out_of_range_numbers_are_bounded_and_the_row_is_written(
    tmp_path: Path, event: dict, expected_estimated: int | None
) -> None:
    session, db, _, messages = _session(tmp_path)
    stream = json.dumps(event) + "\n" + json.dumps(event) + "\n"
    session.consume(io.BytesIO(stream.encode()))
    session.flush()
    session.finish(0)
    row = _row(db)
    assert messages == []
    for name in ("events", "turns", "tokens_in", "tokens_cached", "tokens_out"):
        assert isinstance(row[name], int) and 0 <= row[name] <= telemetry.MAX_COUNT, name
    assert session.summary.cost_usd is None
    assert row["cost_estimated"] == expected_estimated
    if expected_estimated == 1:
        assert isinstance(row["cost_usd"], float) and math.isfinite(row["cost_usd"]) and row["cost_usd"] > 0
    else:
        assert row["cost_usd"] is None
    assert row["events"] == 2


@pytest.mark.parametrize("error", [OverflowError, RecursionError, RuntimeError, KeyError])
def test_flush_and_finish_never_raise_whatever_the_write_raises(tmp_path: Path, error) -> None:
    def broken() -> sqlite3.Connection:
        raise error("boom")

    session, _, _, messages = _session(tmp_path, connect=broken)
    session.consume(io.BytesIO(b'{"type":"turn.started"}\n'))
    session.flush()
    session.flush()
    session.finish(0)
    assert len(messages) == 1 and messages[0].startswith("telemetry: summary not written")
    assert session.raw_log._fd < 0


@pytest.mark.parametrize("opener", ["[", '{"a":'])
def test_a_deeply_nested_line_never_stops_the_drain(tmp_path: Path, opener: str) -> None:
    session, db, out, messages = _session(tmp_path)
    closer = "]" if opener == "[" else "}"
    nested = opener * 100_000 + "1" + closer * 100_000
    stream = "\n".join([nested, '{"type":"turn.started"}', "after"]) + "\n"
    session.consume(io.BytesIO(stream.encode()))
    session.finish(0)
    assert _row(db)["turns"] == 1
    assert out.getvalue().endswith(b"after\n")


def test_session_entry_points_never_raise_from_a_broken_summary(tmp_path: Path, monkeypatch) -> None:
    session, db, _, messages = _session(tmp_path)

    def boom(self, **kwargs):
        raise OverflowError("int too large")

    monkeypatch.setattr(Summary, "row", boom)
    session.consume(io.BytesIO(b'{"type":"turn.started"}\n'))
    session.flush()
    session.finish(0)
    assert messages == ["telemetry: summary not written (OverflowError: int too large)"]


# --- a remote run's ORCH-HANDOFF line still reaches run.log (#87 merge) ------------------


def _stream(*events: object) -> bytes:
    return b"".join(
        (event if isinstance(event, str) else json.dumps(event)).encode() + b"\n" for event in events
    )


def test_claude_result_handoff_line_reaches_run_log_as_its_last_line(tmp_path: Path) -> None:
    session, db, out, _ = _session(tmp_path)
    lines = fixture_lines("claude_stream.jsonl")
    result = json.loads(lines[-1])
    result["result"] = "Posted the handoff.\n\nORCH-HANDOFF: 4242424242\n"
    session.consume(io.BytesIO(("\n".join([*lines[:-1], json.dumps(result)]) + "\n").encode()))
    session.finish(0)
    assert out.getvalue() == b"ORCH-HANDOFF: 4242424242\n"  # nothing else of the message
    assert waiter.handoff_marker(out.getvalue().decode()) == "4242424242"
    assert _row(db)["exit_reason"] == "success; exit 0"


@pytest.mark.parametrize(("result", "line", "comment_id"), CURSOR_HANDOFF_CASES)
def test_cursor_result_handoff_reaches_run_log(
    tmp_path: Path, result: str, line: str | None, comment_id: str | None,
) -> None:
    session, _, out, _ = _session(tmp_path, harness="cursor")
    session.consume(io.BytesIO(_stream({"type": "result", "subtype": "success", "result": result})))
    session.finish(0)
    assert out.getvalue() == (b"" if line is None else (line + "\n").encode())
    assert waiter.handoff_marker(out.getvalue().decode()) == comment_id


def test_cursor_later_malformed_result_overrides_a_recovered_handoff(tmp_path: Path) -> None:
    session, _, out, _ = _session(tmp_path, harness="cursor")
    session.consume(io.BytesIO(_stream(
        {"type": "result", "result": "ORCH-HANDOFF: 42Done."},
        {"type": "result", "result": "ORCH-HANDOFF: $(id)"},
    )))
    session.finish(0)
    assert out.getvalue() == b"ORCH-HANDOFF: 42\nORCH-HANDOFF: $(id)\n"
    assert waiter.handoff_marker(out.getvalue().decode()) is None


def test_final_message_uses_the_named_harness_before_the_fallback() -> None:
    event = {"type": "result", "result": "ORCH-HANDOFF: 42Done."}
    assert telemetry.final_message(event) == "ORCH-HANDOFF: 42Done."
    assert telemetry.final_message(event, harness="unknown") == "ORCH-HANDOFF: 42Done."
    assert telemetry.final_message(event, harness="cursor") == "ORCH-HANDOFF: 42"


def test_claude_glued_result_is_not_recovered(tmp_path: Path) -> None:
    session, _, out, _ = _session(tmp_path, harness="claude")
    session.consume(io.BytesIO(_stream({"type": "result", "result": "ORCH-HANDOFF: 42Done."})))
    session.finish(0)
    assert out.getvalue() == b"ORCH-HANDOFF: 42Done.\n"
    assert waiter.handoff_marker(out.getvalue().decode()) is None


def test_codex_handoff_line_comes_from_the_last_agent_message_only(tmp_path: Path) -> None:
    uuid = "0f8fad5b-d9cb-469f-a165-70867728950e"
    session, _, out, _ = _session(tmp_path)
    session.consume(io.BytesIO(_stream(
        {"type": "turn.started"},
        {"type": "item.completed", "item": {"id": "a", "type": "agent_message", "text": "ORCH-HANDOFF: 1"}},
        {"type": "item.completed", "item": {"id": "b", "type": "agent_message", "text": "Still working."}},
        {"type": "turn.completed", "usage": {}},
    )))
    session.finish(0)
    assert out.getvalue() == b""  # an earlier message's marker is not the final word

    (tmp_path / "second").mkdir()
    session, _, out, _ = _session(tmp_path / "second")
    session.consume(io.BytesIO(_stream(
        {"type": "turn.started"},
        {"type": "item.completed", "item": {"id": "a", "type": "agent_message", "text": f"Done.\nORCH-HANDOFF: {uuid}"}},
        {"type": "turn.completed", "usage": {}},
    )))
    session.finish(0)
    assert out.getvalue() == f"ORCH-HANDOFF: {uuid}\n".encode()  # once, at turn.completed
    assert waiter.handoff_marker(out.getvalue().decode()) == uuid


def test_handoff_line_goes_out_at_the_end_event_before_the_pipe_closes(tmp_path: Path) -> None:
    session, _, out, _ = _session(tmp_path)
    seen: list[bytes] = []
    lines = [
        json.dumps({"type": "result", "subtype": "success", "result": "ORCH-HANDOFF: failed"}).encode() + b"\n",
    ]

    class Pipe:
        def readline(self, limit: int = -1) -> bytes:
            if lines:
                return lines.pop(0)
            seen.append(out.getvalue())  # what run.log had while the pipe was still open
            return b""

    session.consume(Pipe())
    session.finish(1)
    assert seen == [b"ORCH-HANDOFF: failed\n"]
    assert out.getvalue() == b"ORCH-HANDOFF: failed\n"  # not written twice


def test_a_final_message_without_a_handoff_line_never_reaches_run_log(tmp_path: Path) -> None:
    session, _, out, _ = _session(tmp_path)
    session.consume(io.BytesIO(_stream(
        {"type": ["not", "hashable"], "result": 1},
        {"type": "item.completed", "item": {"type": "agent_message", "text": ["ORCH-HANDOFF: 1"]}},
        "a plain line",
        {"type": "result", "subtype": "success", "result": "Done.\nSay ORCH-HANDOFF: 12 to finish."},
    )))
    session.finish(0)
    assert out.getvalue() == b"a plain line\n"


def test_last_seen_reads_the_summary_time_or_none(tmp_path: Path) -> None:
    session, db, _, _ = _session(tmp_path)
    with sqlite3.connect(db) as connection:
        assert last_seen(connection, "job-abc") is None  # no table yet
    session.flush()
    with sqlite3.connect(db) as connection:
        assert last_seen(connection, "job-abc") == _row(db)["updated_at"]
        assert last_seen(connection, "other") is None


def test_start_session_is_off_with_orch_telemetry_off(tmp_path: Path) -> None:
    kwargs = dict(
        connect=lambda: sqlite3.connect(tmp_path / "orch.db"),
        database=tmp_path / "orch.db",
        job_id="j1",
        bot="codex-bot",
        repo="acme/widgets",
        command=["codex", "exec", "-"],
        log=lambda line: None,
    )
    assert start_session(environ={"ORCH_TELEMETRY": "off"}, **kwargs) is None
    assert not list(tmp_path.iterdir())
    session = start_session(environ={}, **kwargs)
    assert session is not None
    assert session.flags.argv == ["codex", "exec", "--json", "-c", 'model_reasoning_summary="auto"', "-"]
    assert session.harness == "codex"
    assert session.raw_log.path == tmp_path / "telemetry-codex-bot" / "j1" / "events.jsonl"
    session = start_session(environ={"ORCH_JOB_STATE_DIR": str(tmp_path / "w")}, **kwargs)
    assert session.raw_log.path == tmp_path / "w" / "events.jsonl"


# --- job_run.run hands the command's stdout to the session ---------------------------------


def test_run_passes_the_commands_stdout_to_output() -> None:
    seen: list[bytes] = []

    def output(stream) -> None:
        seen.extend(stream)

    code = job_run.run(
        [sys.executable, "-c", "print('a'); print('b'); raise SystemExit(3)"],
        beat=lambda: None,
        interval=5,
        log=lambda line: None,
        output=output,
    )
    assert code == 3
    assert seen == [b"a\n", b"b\n"]


def test_run_does_not_wait_forever_for_a_pipe_a_leftover_process_holds(monkeypatch) -> None:
    monkeypatch.setattr(job_run, "OUTPUT_GRACE_SECONDS", 0.2)
    started = time.monotonic()
    code = job_run.run(
        [sys.executable, "-c",
         "import subprocess, sys; subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(3)'])"],
        beat=lambda: None,
        interval=5,
        log=lambda line: None,
        output=lambda stream: stream.read(),
    )
    assert code == 0
    assert time.monotonic() - started < 2.5


# --- orch job run, end to end with a fake claude ---------------------------------------------


FAKE_CLAUDE = """#!{python}
import json, os, sys, time
argv = sys.argv[1:]
assert argv[:3] == ["--output-format", "stream-json", "--verbose"], argv
thoughts = [] if os.environ.get("ORCH_TELEMETRY") == "counters" else ["--thinking-display", "summarized"]
assert argv[3:] == [*thoughts, "-p", "--dangerously-skip-permissions"], argv
for line in open({fixture!r}, encoding="utf-8"):
    sys.stdout.write(line.replace("@@GH_TOKEN@@", {token!r}).replace("@@API_KEY@@", ""))
    sys.stdout.flush()
    time.sleep(0.02)
print("not json: a plain line")
time.sleep(0.5)
"""


def _running_job(tmp_path: Path, machines: Path | None = None):
    queue = SQLiteJobQueue(tmp_path / "orch.db", clock=time.time)
    queue.enqueue(
        JobRequest(
            repo="acme/widgets",
            ticket_id="12",
            action="build",
            recipient="claude",
            source_comment_id="1",
            timeout_seconds=600,
        ),
        dedupe_key=f"k-{time.monotonic_ns()}",
    )
    return queue, pool_claim(queue, "claude", machines)


def _fake_claude(tmp_path: Path, fixture: str = "claude_stream.jsonl") -> Path:
    path = tmp_path / "bin" / "claude"
    path.parent.mkdir()
    path.write_text(
        FAKE_CLAUDE.format(
            python=sys.executable, fixture=str(FIXTURES / fixture), token=GH_TOKEN
        ),
        encoding="utf-8",
    )
    path.chmod(0o755)
    return path


def _orch(*args: str, env: dict | None = None) -> subprocess.CompletedProcess:
    environment = {k: v for k, v in os.environ.items() if k not in ("ORCH_DB", "ORCH_TELEMETRY")}
    environment.update(env or {})
    return subprocess.run(
        [sys.executable, str(ORCH), *args],
        env=environment,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )


def test_cli_job_run_streams_claude_telemetry_into_the_table(tmp_path: Path) -> None:
    queue, job = _running_job(tmp_path)
    claude = _fake_claude(tmp_path)
    state = tmp_path / "waiter-job"
    done = _orch(
        "job", "run", "claude-bot", job.id, "--machines", str(LOCAL_BOX_MACHINES), "--db", str(tmp_path / "orch.db"), "--interval", "0.2",
        "--", str(claude), "-p", "--dangerously-skip-permissions",
        env={"ORCH_JOB_STATE_DIR": str(state)},
    )
    assert done.returncode == 0, done.stderr
    assert done.stdout == "not json: a plain line\n"
    assert [line for line in done.stderr.splitlines() if "telemetry" in line] == [
        "orch job run: telemetry: stream flags added (claude)"
    ]
    row = _row(tmp_path / "orch.db", job.id)
    assert row["bot"] == "claude-bot" and row["harness"] == "claude" and row["repo"] == "acme/widgets"
    assert row["exit_reason"] == "success; exit 0"
    assert (row["turns"], row["tests_passed"], row["tests_failed"]) == (6, 41, 1)
    assert row["cost_usd"] == pytest.approx(0.4213)
    assert row["elapsed_seconds"] > 0.2
    no_secret(row)
    raw = (state / "events.jsonl").read_text()
    assert GH_TOKEN in raw  # the raw log is local and unscrubbed; it never leaves the box
    assert stat.S_IMODE((state / "events.jsonl").stat().st_mode) == 0o600
    with queue.connect() as connection:
        heartbeat = connection.execute(
            "SELECT last_activity_at FROM jobs WHERE id = ?", (job.id,)
        ).fetchone()[0]
        # the summary moved with the heartbeats: the last flush came at or after the last beat
        assert last_seen(connection, job.id) >= heartbeat


@pytest.fixture
def steering_cli(tmp_path: Path, monkeypatch):
    _, job = _running_job(tmp_path)
    state = tmp_path / "state"
    fake = tmp_path / "bin" / "claude"
    fake.parent.mkdir()
    fake.write_text(f"#!{sys.executable}\n" + r'''
import json, os, sys
from pathlib import Path

if "ORCH_RUN_TAG" not in os.environ:
    sys.exit(0)
state = Path(os.environ["ORCH_JOB_STATE_DIR"])
(state / "argv").write_text(json.dumps(sys.argv[1:]))
if "--input-format" not in sys.argv:
    (state / "stdin").write_bytes(sys.stdin.buffer.read())
    sys.exit(0)

def emit(event):
    line = (event if isinstance(event, str) else json.dumps(event, separators=(", ", " : "))).encode() + b"\n"
    with (state / "sent").open("ab") as sent:
        sent.write(line)
    sys.stdout.buffer.write(line)
    sys.stdout.buffer.flush()

emit("starting fake Claude")
for raw in sys.stdin.buffer:
    with (state / "stdin").open("ab") as received:
        received.write(raw)
    frame = json.loads(raw)
    if frame["type"] == "control_request":
        emit({"type": "control_response", "response": {"request_id": frame["request_id"]}})
        emit({"type": "result", "terminal_reason": "aborted_streaming", "result": "ORCH-HANDOFF: 1111"})
    elif frame["message"]["content"] == "please continue":
        emit({"type": "result", "terminal_reason": "completed", "result": "Done.\nORCH-HANDOFF: 4242"})
''')
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", str(fake.parent) + os.pathsep + os.environ["PATH"])
    monkeypatch.setenv("ORCH_JOB_STATE_DIR", str(state))

    def run(brief: str, *flags: str, wait_for_start: bool = False):
        with subprocess.Popen(
            [sys.executable, str(ORCH), "job", "run", "claude-bot", job.id,
             "--machines", str(LOCAL_BOX_MACHINES), "--db", str(tmp_path / "orch.db"),
             "--", "claude", "-p", *flags],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        ) as child:
            try:
                if wait_for_start:
                    deadline = time.monotonic() + 5
                    while not (state / "argv").exists():
                        assert time.monotonic() < deadline, "child did not start with its input pipe open"
                        time.sleep(0.02)
                stdout, stderr = child.communicate(brief, timeout=20)
            finally:
                child.kill()
            return subprocess.CompletedProcess(child.args, child.returncode, stdout, stderr)

    return job.id, state, run


@pytest.mark.parametrize("brief_file", [False, True])
def test_cli_job_run_steers_local_claude_and_preserves_telemetry(
    tmp_path: Path, monkeypatch, steering_cli, brief_file: bool,
) -> None:
    job_id, state, run = steering_cli
    spool = tmp_path / "spool"
    spool.mkdir(mode=0o700)
    monkeypatch.setenv(steer_control.SPOOL_ENV, str(spool))
    request = steer_control.new_request(job_id, "nudge", "operator", text="please continue")
    queued = steer_control.enqueue_request(spool, request)
    brief = "the brief\nwith two lines\n"
    if brief_file:
        path = tmp_path / "brief"
        path.write_text(brief)
        monkeypatch.setenv("ORCH_JOB_BRIEF", str(path))
    done = run("ignored stdin" if brief_file else brief, wait_for_start=not brief_file)
    assert done.returncode == 0, done.stderr
    assert json.loads((state / "argv").read_text()) == [
        "--input-format", "stream-json", "--output-format", "stream-json", "--verbose",
        "--thinking-display", "summarized", "-p",
    ]
    first, interrupt, nudge = map(json.loads, (state / "stdin").read_bytes().splitlines())
    assert [first["message"]["content"], nudge["message"]["content"]] == [brief, request.text]
    assert interrupt["request"] == {"subtype": "interrupt"}
    assert json.loads(queued.read_text())["ack"]["status"] == "applied"
    assert (state / "events.jsonl").read_bytes() == (state / "sent").read_bytes()
    replay = map(json.loads, (state / "stream.jsonl").read_bytes().splitlines())
    [record] = [row for row in replay if row["kind"] == "steer"]
    assert (record["op"], record["actor"], record["text"], record["status"]) == (
        "nudge", "operator", request.text, "applied",
    )
    assert done.stdout.splitlines() == ["starting fake Claude", "ORCH-HANDOFF: 4242"]


@pytest.mark.parametrize("spool_setting", ["unset", "missing", "read-only", "missing-brief"])
def test_cli_job_run_keeps_one_shot_input_without_a_usable_spool(
    tmp_path: Path, monkeypatch, steering_cli, spool_setting: str,
) -> None:
    _, state, run = steering_cli
    if spool_setting != "unset":
        spool = tmp_path / "spool"
        if spool_setting == "read-only":
            spool.mkdir(mode=0o500)
        if spool_setting == "missing-brief":
            spool.mkdir(mode=0o700)
            monkeypatch.setenv("ORCH_JOB_BRIEF", str(tmp_path / "absent"))
        monkeypatch.setenv(steer_control.SPOOL_ENV, str(spool))
    done = run("plain stdin\n")
    assert done.returncode == 0, done.stderr
    assert json.loads((state / "argv").read_text()) == [
        "--output-format", "stream-json", "--verbose", "--thinking-display", "summarized", "-p",
    ]
    assert (state / "stdin").read_bytes() == b"plain stdin\n"
    assert ("steer: off (" in done.stderr) == (spool_setting != "unset")


@pytest.mark.parametrize("telemetry_off", [True, False])
def test_cli_job_run_keeps_one_shot_when_claude_output_is_not_streamed(
    tmp_path: Path, monkeypatch, steering_cli, telemetry_off: bool,
) -> None:
    _, state, run = steering_cli
    spool = tmp_path / "spool"
    spool.mkdir(mode=0o700)
    monkeypatch.setenv(steer_control.SPOOL_ENV, str(spool))
    if telemetry_off:
        monkeypatch.setenv("ORCH_TELEMETRY", "off")
    flags = [] if telemetry_off else ["--output-format", "text"]
    done = run("plain stdin\n", *flags)
    assert done.returncode == 0, done.stderr
    assert "steer: off (" in done.stderr
    assert json.loads((state / "argv").read_text()) == ["-p", *flags]
    assert (state / "stdin").read_bytes() == b"plain stdin\n"


def test_cli_job_run_with_telemetry_off_runs_the_command_as_given(tmp_path: Path) -> None:
    _, job = _running_job(tmp_path)
    script = "import sys; print(' '.join(sys.argv[1:]))"
    done = _orch(
        "job", "run", "claude-bot", job.id, "--machines", str(LOCAL_BOX_MACHINES), "--db", str(tmp_path / "orch.db"),
        "--", sys.executable, "-c", script, "-p",
        env={"ORCH_TELEMETRY": "off"},
    )
    assert done.returncode == 0, done.stderr
    assert done.stdout == "-p\n"
    with sqlite3.connect(tmp_path / "orch.db") as connection:
        tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master")}
    assert "job_telemetry" not in tables
    assert not (tmp_path / "telemetry-claude-bot").exists()


def test_cli_job_run_with_a_plain_command_records_no_events_and_its_exit(tmp_path: Path) -> None:
    _, job = _running_job(tmp_path)
    done = _orch(
        "job", "run", "claude-bot", job.id, "--machines", str(LOCAL_BOX_MACHINES), "--db", str(tmp_path / "orch.db"),
        "--", sys.executable, "-c", "print('hello'); raise SystemExit(4)",
    )
    assert done.returncode == 4
    assert done.stdout == "hello\n"
    row = _row(tmp_path / "orch.db", job.id)
    assert row["events"] == 0 and row["harness"] == "claude" and row["exit_reason"] == "exit 4"
    log = tmp_path / "telemetry-claude-bot" / job.id / "events.jsonl"
    assert log.read_text() == "hello\n"
    assert stat.S_IMODE(log.parent.parent.stat().st_mode) == 0o700


# --- a remote run scrubs against the worker's environment (#100 r5) ---------------------

WORKER_SECRET = "walrus" + "harbor-pin"
_REMOTE_EVENTS = {
    "claude": (
        ["-p"],
        "{'type': 'assistant', 'message': {'id': 'm', 'content': [{'type': 'tool_use', "
        "'id': 't', 'name': 'Bash', 'input': {'command': cmd}}]}}",
    ),
    "codex": (
        ["exec", "-"],
        "{'type': 'item.completed', 'item': {'id': 't', 'type': 'command_execution', "
        "'command': cmd, 'status': 'completed', 'exit_code': 0}}",
    ),
}
_PROFILES = {
    "newline": "echo welcome",
    "no-newline": "printf welcome",
    "background": (
        '(if [ -n "$ORCH_WORKER_TAG" ]; then w=0; '
        'until [ -e "$HOME/box-done" ] || [ "$w" -ge 600 ]; do sleep 0.05; w=$((w + 1)); done; '
        "else sleep 0.2; fi; printf late) &"
    ),
    "traced": "set -x",
}


def _remote_run(
    tmp_path: Path, harness: str, env: dict | None = None, *, profile: str = "newline",
    link_delay: float = 0,
):
    from tests.test_remote_start import remote_setup

    machines, queue, _, job_id, ssh = remote_setup(tmp_path, harness)
    if link_delay:
        ssh.fault(f"fakepc-{harness}-bot", "delay", link_delay)
    home = tmp_path / "worker-home"
    home.mkdir()
    worker_bin = tmp_path / "worker-bin"
    worker_bin.mkdir()
    (home / ".bash_profile").write_text(
        f"export PATH={shlex.quote(str(worker_bin))}:$PATH\n"
        f"export DEPLOY_PASSWORD={shlex.quote(WORKER_SECRET)}\n{_PROFILES[profile]}\n",
        encoding="utf-8",
    )
    args, event = _REMOTE_EVENTS[harness]
    cli = worker_bin / harness
    cli.write_text(
        f"#!{sys.executable}\nimport json, os\n"
        "cmd = 'deploy --pin ' + os.environ['DEPLOY_PASSWORD']\n"
        f"print(json.dumps({event}))\n"
        "print('plain worker line')\n",
        encoding="utf-8",
    )
    cli.chmod(0o755)
    run = _orch(
        "job", "run", f"{harness}-bot", job_id, "--db", str(queue.path),
        "--machines", str(machines), "--", str(cli), *args,
        env={"HOME": str(tmp_path), **ssh.env(), "FAKE_SSH_HOME": str(home), **(env or {})},
    )
    (home / "box-done").touch()
    return run, queue.path, job_id


@pytest.mark.parametrize("profile", sorted(_PROFILES))
@pytest.mark.parametrize("harness", ["claude", "codex"])
def test_a_secret_only_the_workers_login_profile_exports_is_never_published(
    tmp_path: Path, harness: str, profile: str
) -> None:
    from lib.dashboard import collect_snapshot, write_snapshot_pages

    run, db, job_id = _remote_run(tmp_path, harness, profile=profile)
    assert run.returncode == 0, run.stderr
    row = _row(db, job_id)
    stored = [step["label"] for step in json.loads(row["steps"])]
    status = write_snapshot_pages(
        tmp_path / "public", collect_snapshot(db, tmp_path / "empty-log", now=time.time())
    )[0]
    published = json.loads(status.read_text())["telemetry"]["recent"][0]["steps"]
    assert stored == [step["label"] for step in published] == ["command"]
    raw = (tmp_path / f"telemetry-{harness}-bot" / job_id / "events.jsonl").read_text()
    # #128: a detached run's device log holds its stdout and stderr together,
    # so the profile's own output is relayed ahead of the report line; it is
    # read with the scrubber still blind, and the report itself never kept.
    assert run.stdout.endswith("plain worker line\n") and raw.endswith("plain worker line\n")
    assert "late" not in raw
    for text in (run.stdout, run.stderr, raw):
        assert "ORCH-WORKER-ENV" not in text and WORKER_SECRET.encode().hex() not in text
    for text in (run.stdout, run.stderr, json.dumps(row), status.read_text()):
        assert WORKER_SECRET not in text


@pytest.mark.parametrize("harness", ["claude", "codex"])
def test_a_profiles_background_output_stays_out_of_the_relay_on_a_slow_link(
    tmp_path: Path, harness: str
) -> None:
    run, _, job_id = _remote_run(tmp_path, harness, profile="background", link_delay=0.3)
    assert run.returncode == 0, run.stderr
    raw = (tmp_path / f"telemetry-{harness}-bot" / job_id / "events.jsonl").read_text()
    assert run.stdout.endswith("plain worker line\n") and raw.endswith("plain worker line\n")
    assert "late" not in raw


_TRACING = {
    "xtrace": "set -x",
    "xtrace-fd": "exec 9>&2; BASH_XTRACEFD=9; set -o xtrace",
    "verbose": "set -xv",
    "debug-trap": "set -T; trap 'eval \"echo $BASH_COMMAND\" >&2' DEBUG",
}


@pytest.mark.parametrize("report_env", [False, True], ids=["plain", "reporting"])
@pytest.mark.parametrize("tracing", sorted(_TRACING))
def test_a_tracing_login_profile_never_echoes_an_environment_value(
    tmp_path: Path, tracing: str, report_env: bool
) -> None:
    from lib.remote import RemoteTarget, new_tag, start_script

    home = tmp_path / "home"
    home.mkdir()
    (home / ".bash_profile").write_text(
        f"export DEPLOY_PASSWORD={shlex.quote(WORKER_SECRET)}\n{_TRACING[tracing]}\n", encoding="utf-8"
    )
    job_secret = "otter" + "lantern-key"
    target = RemoteTarget("pc", "unused", "codex-bot", str(tmp_path / "work"), "job", new_tag())
    script = start_script(target, ["/usr/bin/printf", "finished\n"], {"JOB_TOKEN": job_secret}, report_env=report_env)
    run = subprocess.run(
        ["sh", "-c", script], env={"HOME": str(home), "PATH": "/usr/bin:/bin", "FACTORY_SHARED_CACHE": NO_SHARED_CACHE},
        start_new_session=True, capture_output=True, text=True, timeout=30,
    )
    assert run.returncode == 0, run.stderr
    assert run.stdout.endswith("finished\n")
    for secret in (WORKER_SECRET, job_secret):
        assert secret not in run.stderr and secret.encode().hex() not in run.stderr


def test_with_telemetry_off_a_remote_start_reports_no_environment(tmp_path: Path) -> None:
    run, db, _ = _remote_run(tmp_path, "codex", env={"ORCH_TELEMETRY": "off"})
    assert run.returncode == 0, run.stderr
    assert past_uncontained(run.stdout.encode()).splitlines()[0] == b"welcome"
    assert "ORCH-WORKER-ENV" not in run.stdout


def _report(environ: dict[str, str], *, end: bool = True) -> bytes:
    entries = [f"{name}={value}" for name, value in environ.items()] + (["ORCH-WORKER-ENV-END"] if end else [])
    return b"ORCH-WORKER-ENV " + "".join(entry + "\0" for entry in entries).encode().hex().encode() + b"\n"


def _remote_session(tmp_path: Path, stream: bytes):
    session, db, out, messages = _session(tmp_path, worker_env=True)
    session.consume(io.BytesIO(stream))
    session.finish(3)
    return _row(db), out, messages


def _tool_call(name: str) -> bytes:
    event = {"type": "assistant", "message": {"id": "m", "content": [
        {"type": "tool_use", "id": "t", "name": name, "input": {"command": name}}]}}
    return (json.dumps(event) + "\n").encode()


def test_a_remote_session_scrubs_the_reported_environment_and_never_keeps_the_report(tmp_path: Path) -> None:
    report = _report({"DEPLOY_PASSWORD": WORKER_SECRET, "PATH": "/usr/bin"})
    call = _tool_call(f"mcp__{WORKER_SECRET}")
    row, out, messages = _remote_session(tmp_path, b"hi\n" + report + call)
    assert [step["label"] for step in json.loads(row["steps"])] == ["mcp__[redacted-env]"]
    assert row["exit_reason"] == "exit 3" and WORKER_SECRET not in json.dumps(row)
    assert out.getvalue() == b"hi\n" and messages == []
    assert (tmp_path / "state" / "events.jsonl").read_bytes() == b"hi\n" + call


def test_a_report_that_does_not_start_its_line_is_still_never_kept(tmp_path: Path) -> None:
    report = _report({"DEPLOY_PASSWORD": WORKER_SECRET})
    call = _tool_call(f"mcp__{WORKER_SECRET}")
    row, out, messages = _remote_session(tmp_path, b"welcome" + report + call)
    assert [step["label"] for step in json.loads(row["steps"])] == ["mcp__[redacted-env]"]
    assert out.getvalue() == b"welcome" and messages == []
    assert (tmp_path / "state" / "events.jsonl").read_bytes() == b"welcome" + call


@pytest.mark.parametrize(
    "report",
    [b"", _report({"DEPLOY_PASSWORD": WORKER_SECRET}, end=False), b"ORCH-WORKER-ENV zz\n"],
    ids=["missing", "cut-short", "not-hex"],
)
def test_a_remote_session_without_a_whole_report_hides_every_text(tmp_path: Path, report: bytes) -> None:
    row, _, messages = _remote_session(tmp_path, report + _tool_call(f"mcp__{WORKER_SECRET}") + _tool_call("Bash"))
    assert [step["label"] for step in json.loads(row["steps"])] == ["[redacted-env]", "command"]
    assert json.loads(row["tool_calls"]) == {"[redacted-env]": 2}
    assert WORKER_SECRET not in json.dumps(row)
    assert row["exit_reason"] == "exit 3"
    assert messages == ([] if not report else ["telemetry: unreadable worker environment report; tool names hidden"])


def test_an_oversized_report_is_dropped_whole_and_the_session_stays_blind(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(telemetry, "MAX_LINE_BYTES", 64)
    report = _report({"DEPLOY_PASSWORD": WORKER_SECRET * 8})
    row, out, _ = _remote_session(tmp_path, report + b"after\n")
    assert out.getvalue() == b"after\n"
    assert (tmp_path / "state" / "events.jsonl").read_bytes() == b"after\n"
    assert row["exit_reason"] == "exit 3"


# --- the live run: plan, current and last task, sub-agents (#147) ------------------------

LIVE_RUN = ("plan", "current_task", "last_finished", "subagents")
LIVE_FIXTURES = [
    ("claude_subagents_stream.jsonl", "claude"),
    ("claude_tasks_v2_stream.jsonl", "claude"),
    ("codex_todo_exec.jsonl", "codex"),
]
# Text the fixtures hold in fields telemetry must never read: prompts, results,
# summaries, output files, a Bash description, a TaskCreate description, assistant text.
SENTINELS = ("SENTINEL",)
# The #93 table, as an older runner created it.
OLD_DDL = """
CREATE TABLE job_telemetry (
    job_id TEXT PRIMARY KEY, bot TEXT NOT NULL, harness TEXT NOT NULL, repo TEXT NOT NULL,
    started_at REAL NOT NULL, updated_at REAL NOT NULL, last_event_at REAL, finished_at REAL,
    elapsed_seconds REAL NOT NULL, events INTEGER NOT NULL, turns INTEGER NOT NULL,
    tool_calls TEXT NOT NULL, files_touched INTEGER NOT NULL, commands INTEGER NOT NULL,
    test_runs INTEGER NOT NULL, tests_passed INTEGER, tests_failed INTEGER,
    tokens_in INTEGER NOT NULL, tokens_cached INTEGER NOT NULL, tokens_out INTEGER NOT NULL,
    cost_usd REAL, exit_code INTEGER, exit_reason TEXT, steps TEXT NOT NULL
)
"""


def _feed(summary: Summary, *events: dict) -> Summary:
    for index, event in enumerate(events):
        summary.feed(event, 1000.0 + index)
    return summary


def _use(call_id: str, name: str, data: object) -> dict:
    return {"type": "assistant", "message": {"id": f"m-{call_id}", "content": [
        {"type": "tool_use", "id": call_id, "name": name, "input": data}]}}


def _result(call_id: str, text: str = "ok", *, error: bool = False) -> dict:
    return {"type": "user", "message": {"content": [
        {"type": "tool_result", "tool_use_id": call_id, "content": text, "is_error": error}]}}


def _todos(*items: tuple[str, str]) -> dict:
    return {"todos": [{"content": text, "status": status, "activeForm": f"Doing {text}"} for text, status in items]}


def _live(summary: Summary) -> dict:
    row = summary.row()
    return {
        "plan": json.loads(row["plan"]),
        "current_task": row["current_task"],
        "last_finished": row["last_finished"],
        "subagents": json.loads(row["subagents"]),
    }


def test_claude_subagents_fixture_fills_the_live_run() -> None:
    summary = parse("claude_subagents_stream.jsonl", "claude")
    live = _live(summary)
    assert live["plan"] == [
        {"text": "Read the telemetry module", "status": "done"},
        {"text": "Write the fixture tests in [path]", "status": "done"},
        {"text": "Push with GH_TOKEN=[redacted-token]", "status": "in_progress"},
    ]
    assert live["current_task"] == "Pushing with GH_TOKEN=[redacted-token]"  # the item's active form
    assert live["last_finished"] == "Write the fixture tests in [path]"
    assert live["subagents"] == [
        # background: the launch acknowledgement leaves it running; task_notification finishes it
        {"id": 1, "kind": "Explore", "description": "Find the stream parser", "status": "finished",
         "started_at": 1003.0, "finished_at": 1015.0},
        # run_in_background false: its tool_result is the finish, an error result is a failure
        {"id": 2, "kind": "general-purpose", "description": "Check the CI config", "status": "failed",
         "started_at": 1012.0, "finished_at": 1013.0},
        # finished, resumed by SendMessage (matched by task id), then stopped
        {"id": 3, "kind": "Plan", "description": "Review the diff", "status": "failed",
         "started_at": 1016.0, "finished_at": 1023.0},
        # no subagent_type: Claude Code's default; still running when the stream ends
        {"id": 4, "kind": "general-purpose", "description": "Summarize the run", "status": "running",
         "started_at": 1024.0, "finished_at": None},
    ]
    assert json.loads(summary.row()["tool_calls"]) == {"Agent": 4, "TodoWrite": 3, "Bash": 1, "SendMessage": 1}
    no_secret(summary.row())


def test_a_resumed_subagent_runs_again_until_its_next_notification() -> None:
    lines = [json.loads(line) for line in fixture_lines("claude_subagents_stream.jsonl")]
    resumed = next(index for index, event in enumerate(lines) if event.get("tool_use_id") == "toolu_send")
    summary = _feed(Summary("claude", Scrubber({})), *lines[: resumed + 1])
    review = [agent for agent in _live(summary)["subagents"] if agent["description"] == "Review the diff"]
    assert review == [{"id": 3, "kind": "Plan", "description": "Review the diff", "status": "running",
                       "started_at": 1016.0, "finished_at": None}]


def test_claude_tasks_v2_fixture_fills_the_plan() -> None:
    live = _live(parse("claude_tasks_v2_stream.jsonl", "claude"))
    assert live == {
        # task 3 was deleted; the create that failed never became an item
        "plan": [{"text": "Add the columns", "status": "done"}, {"text": "Parse the stream", "status": "in_progress"}],
        "current_task": "Parsing the stream",
        "last_finished": "Add the columns",
        "subagents": [],
    }


def test_codex_todo_list_fixture_fills_the_plan_and_derives_in_progress() -> None:
    summary = parse("codex_todo_exec.jsonl", "codex")
    live = _live(summary)
    assert live["plan"] == [
        {"text": "Inspect the repo layout", "status": "done"},
        {"text": "Write tests for [redacted-token] rotation", "status": "done"},
        {"text": "Run pytest", "status": "in_progress"},  # the first item not completed
    ]
    assert (live["current_task"], live["last_finished"]) == ("Run pytest", "Write tests for [redacted-token] rotation")
    assert summary.commands == 1 and summary.turns == 1
    no_secret(summary.row())


@pytest.mark.parametrize("harness", ["claude", "codex"])
def test_a_newly_finished_item_counts_even_when_its_text_repeats(harness: str) -> None:
    def snapshot(last_done: bool) -> dict:
        items = [("repeat", True), ("another", True), ("repeat", last_done)]
        if harness == "claude":
            return _use("t", "TodoWrite", _todos(*((text, "completed" if done else "pending") for text, done in items)))
        return {"type": "item.updated", "item": {"id": "t", "type": "todo_list",
                "items": [{"text": text, "completed": done} for text, done in items]}}

    summary = _feed(Summary(harness, Scrubber({})), snapshot(False))
    assert _live(summary)["last_finished"] == "another"
    assert _live(_feed(summary, snapshot(True)))["last_finished"] == "repeat"


def test_cursor_todo_updates_merge_and_finish() -> None:
    def update(call_id: str, subtype: str, **body: object) -> dict:
        return {"type": "tool_call", "subtype": subtype, "call_id": call_id,
                "tool_call": {"updateTodosToolCall": body}}

    first = {"id": "one", "content": "Read module", "status": "TODO_STATUS_IN_PROGRESS"}
    second = {"id": "two", "content": "Write tests", "status": "TODO_STATUS_PENDING"}
    start = update("one", "started", args={"todos": [first, second], "merge": False})
    summary = _feed(Summary("cursor", Scrubber({})), start, start)
    assert _live(summary)["plan"] == [
        {"text": "Read module", "status": "in_progress"}, {"text": "Write tests", "status": "pending"}]
    assert summary.row()["live_activity"] == "Read module"
    assert json.loads(summary.row()["tool_calls"]) == {"updateTodos": 1}
    first_done = dict(first, status="TODO_STATUS_COMPLETED")
    second_active = dict(second, status="TODO_STATUS_IN_PROGRESS")
    change = update("two", "started", args={"todos": [
        {"id": "one", "status": "TODO_STATUS_COMPLETED"},
        {"id": "two", "status": "TODO_STATUS_IN_PROGRESS"}], "merge": True})
    _feed(summary, change)
    assert _live(summary)["last_finished"] == "Read module"
    assert summary.row()["live_activity"] == "Write tests"
    _feed(summary, update("two", "completed", result={"success": {"todos": [first_done, second_active]}}))
    second_done = dict(second, status="TODO_STATUS_COMPLETED")
    done = update("three", "completed", result={"success": {"todos": [first_done, second_done]}})
    _feed(summary, done, done, change)
    assert _live(summary)["plan"] == [
        {"text": "Read module", "status": "done"}, {"text": "Write tests", "status": "done"}]
    assert _live(summary)["last_finished"] == "Write tests"
    assert _live(summary)["current_task"] == ""
    assert summary.row()["live_activity"] is None
    _feed(summary, update("one", "completed", result={"success": {"todos": [first, second]}}))
    assert _live(summary)["last_finished"] == "Write tests"
    assert summary.row()["live_activity"] is None
    _feed(summary, update("clear", "completed", result={"success": {"todos": []}}))
    assert _live(summary)["plan"] == []


@pytest.mark.parametrize("tool", ["updateTodosToolCall", "todoToolCall", "todoWriteToolCall", "createPlanToolCall"])
@pytest.mark.parametrize("result", [{"rejected": {}}, {"error": {}}, {"isError": True}, {"success": {"exitCode": 1}}])
def test_cursor_rejected_plan_restores_previous_live_run(tool: str, result: dict) -> None:
    def update(call_id: str, subtype: str, **body: object) -> dict:
        return {"type": "tool_call", "subtype": subtype, "call_id": call_id, "tool_call": {tool: body}}

    first = {"id": "a", "content": "Read module", "status": "completed"}
    active = {"id": "b", "content": "Write tests", "status": "in_progress"}
    summary = _feed(Summary("cursor", Scrubber({})),
                    update("base", "completed", result={"success": {"todos": [first, active]}}))
    prior = _live(summary)
    assert summary.row()["live_activity"] == "Write tests"
    start = update("reject", "started", args={"todos": [
        dict(active, status="completed"), {"id": "c", "content": "Rejected work", "status": "in_progress"}],
        "merge": True})
    _feed(summary, start)
    assert _live(summary)["last_finished"] == "Write tests"
    assert summary.row()["live_activity"] == "Rejected work"
    rejected = update("reject", "completed", result=result)
    _feed(summary, rejected, rejected, start)
    assert _live(summary) == prior
    assert summary.row()["live_activity"] == "Write tests"
    assert json.loads(summary.row()["steps"])[-1]["status"] == "error"


@pytest.mark.parametrize("later_done_first", [False, True])
def test_cursor_rejected_earlier_update_does_not_leak_into_later_merge(later_done_first: bool) -> None:
    def update(call_id: str, subtype: str, **body: object) -> dict:
        return {"type": "tool_call", "subtype": subtype, "call_id": call_id,
                "tool_call": {"updateTodosToolCall": body}}

    first = {"id": "a", "content": "Read module", "status": "in_progress"}
    second = {"id": "b", "content": "Write tests", "status": "pending"}
    summary = _feed(Summary("cursor", Scrubber({})),
                    update("base", "completed", result={"success": {"todos": [first, second]}}),
                    update("reject", "started", args={"todos": [
                        dict(first, status="completed"),
                        {"id": "c", "content": "Rejected work", "status": "completed"}], "merge": True}),
                    update("keep", "started", args={"todos": [dict(second, status="in_progress")], "merge": True}))
    assert _live(summary)["last_finished"] == "Rejected work"
    reject = update("reject", "completed", result={"rejected": {}})
    keep = update("keep", "completed", result={"success": {}})
    if later_done_first:
        _feed(summary, keep, reject)
    else:
        _feed(summary, reject, keep)
    assert _live(summary) == {
        "plan": [{"text": "Read module", "status": "in_progress"},
                 {"text": "Write tests", "status": "in_progress"}],
        "current_task": "Read module", "last_finished": "", "subagents": [],
    }
    assert summary.row()["live_activity"] == "Read module"


def test_cursor_rejected_earlier_update_does_not_change_authoritative_plan_history() -> None:
    def update(call_id: str, subtype: str, **body: object) -> dict:
        return {"type": "tool_call", "subtype": subtype, "call_id": call_id,
                "tool_call": {"updateTodosToolCall": body}}

    first = {"id": "a", "content": "Read module", "status": "in_progress"}
    second = {"id": "b", "content": "Write tests", "status": "pending"}
    summary = _feed(Summary("cursor", Scrubber({})),
                    update("base", "completed", result={"success": {"todos": [first, second]}}),
                    update("reject", "started", args={"todos": [dict(first, status="completed")], "merge": True}),
                    update("keep", "completed", result={"success": {"todos": [second]}}),
                    update("reject", "completed", result={"rejected": {}}))
    assert _live(summary) == {"plan": [{"text": "Write tests", "status": "pending"}],
                              "current_task": "", "last_finished": "", "subagents": []}
    assert summary.row()["live_activity"] is None


@pytest.mark.parametrize("earlier_done_first", [False, True])
def test_cursor_older_authoritative_plan_survives_newer_rejection(earlier_done_first: bool) -> None:
    def update(call_id: str, subtype: str, **body: object) -> dict:
        return {"type": "tool_call", "subtype": subtype, "call_id": call_id,
                "tool_call": {"updateTodosToolCall": body}}

    summary = _feed(Summary("cursor", Scrubber({})),
                    update("keep", "started"),
                    update("reject", "started", args={"todos": [
                        {"id": "b", "content": "Rejected work", "status": "in_progress"}]}))
    keep = update("keep", "completed", result={"success": {"todos": [
        {"id": "a", "content": "Read module", "status": "completed"}]}})
    reject = update("reject", "completed", result={"rejected": {}})
    if earlier_done_first:
        _feed(summary, keep, reject)
    else:
        _feed(summary, reject, keep)
    assert _live(summary) == {"plan": [{"text": "Read module", "status": "done"}],
                              "current_task": "", "last_finished": "Read module", "subagents": []}
    assert summary.row()["live_activity"] is None


def test_cursor_stale_authoritative_completion_does_not_change_newer_snapshot_history() -> None:
    def update(call_id: str, subtype: str, **body: object) -> dict:
        return {"type": "tool_call", "subtype": subtype, "call_id": call_id,
                "tool_call": {"updateTodosToolCall": body}}

    summary = _feed(Summary("cursor", Scrubber({})),
                    update("older", "started"),
                    update("newer", "completed", result={"success": {"todos": [
                        {"id": "b", "content": "Write tests", "status": "pending"}]}}))
    prior = _live(summary)
    _feed(summary, update("older", "completed", result={"success": {"todos": [
        {"id": "a", "content": "Read module", "status": "completed"}]}}))
    assert _live(summary) == prior
    assert summary.row()["live_activity"] is None


def test_cursor_structured_plan_omits_prose_and_cancelled_tasks() -> None:
    summary = Summary("cursor", Scrubber({}))
    _feed(summary, {"type": "tool_call", "subtype": "completed", "call_id": "plan",
                    "tool_call": {"createPlanToolCall": {"args": {
                        "plan": "PROMPT-SENTINEL", "overview": "SUMMARY-SENTINEL",
                        "todos": [{"id": "one", "content": "Read module"},
                                  {"id": "two", "content": "Write tests", "status": 2},
                                  {"id": "bad", "content": "BAD-SENTINEL", "status": []}]}}}})
    assert _live(summary)["plan"] == [
        {"text": "Read module", "status": "pending"}, {"text": "Write tests", "status": "in_progress"}]
    _feed(summary, {"type": "tool_call", "subtype": "completed", "call_id": "cancel",
                    "tool_call": {"todoToolCall": {"args": {"todos": [
                        {"id": "one", "status": "TODO_STATUS_UNSPECIFIED"},
                        {"id": "two", "status": "TODO_STATUS_CANCELLED"}], "merge": True}}}})
    assert _live(summary)["plan"] == [{"text": "Read module", "status": "pending"}]
    assert _live(summary)["last_finished"] == ""
    assert summary.row()["live_activity"] is None
    assert "SENTINEL" not in json.dumps(summary.row())


def test_agy_task_boundaries_track_current_and_finished_tasks() -> None:
    name = "default_api:task_boundary"
    first = _agy_tool_step(name, {"TaskName": "Read module", "TaskStatus": "Reading code",
                                  "TaskSummary": "SUMMARY-SENTINEL", "Mode": "PLANNING"})
    summary = _feed(Summary("gemini", Scrubber({})), first, first)
    assert _live(summary)["plan"] == [{"text": "Read module", "status": "in_progress"}]
    assert summary.row()["live_activity"] == "Reading code"
    _feed(summary, _agy_tool_done(name, {"TaskName": "Read module", "TaskStatus": "Reading code"}),
          _agy_tool_step(name, {"TaskName": "%SAME%"}, step_index=2),
          _agy_tool_done(name, {"TaskName": "%SAME%", "TaskStatus": "Reading tests"}, step_index=2))
    assert _live(summary)["plan"] == [{"text": "Read module", "status": "in_progress"}]
    assert summary.row()["live_activity"] == "Reading tests"
    second = _agy_tool_done(name, {"TaskName": "Write tests", "TaskStatus": "%SAME%"}, step_index=3)
    _feed(summary, _agy_tool_step(name, {}, step_index=3), second, second)
    assert _live(summary)["plan"] == [
        {"text": "Read module", "status": "done"}, {"text": "Write tests", "status": "in_progress"}]
    assert _live(summary)["last_finished"] == "Read module"
    assert summary.row()["live_activity"] == "Reading tests"
    _feed(summary, _agy_tool_done(name, {"TaskName": "%SAME%", "TaskStatus": "Adding tests"}, step_index=4))
    assert summary.row()["live_activity"] == "Adding tests"
    reset = _agy_tool_done(name, {}, step_index=5)
    _feed(summary, reset, reset, first)
    assert _live(summary)["plan"] == [
        {"text": "Read module", "status": "done"}, {"text": "Write tests", "status": "done"}]
    assert _live(summary)["last_finished"] == "Write tests"
    assert _live(summary)["current_task"] == ""
    assert summary.row()["live_activity"] is None
    assert "SENTINEL" not in json.dumps(summary.row())


def test_codex_collab_reports_only_subagent_kind_and_status(tmp_path: Path) -> None:
    events = [json.loads(line) for line in fixture_lines("codex_todo_exec.jsonl")]
    spawn_at = next(index for index, event in enumerate(events) if event.get("item", {}).get("tool") == "spawn_agent")
    summary = _feed(Summary("codex", Scrubber({})), *events[:spawn_at + 1])
    assert _live(summary)["subagents"] == [
        {"id": 1, "kind": "general-purpose", "description": "", "status": "running",
         "started_at": 1006.0, "finished_at": None}]
    summary.feed(events[spawn_at + 1], 1007.0)
    expected = [{"id": 1, "kind": "general-purpose", "description": "", "status": "finished",
                 "started_at": 1006.0, "finished_at": 1007.0}]
    assert _live(summary)["subagents"] == expected
    summary.feed(events[spawn_at + 1], 1009.0)
    summary.feed(events[spawn_at], 1010.0)
    assert _live(summary)["subagents"] == expected
    session, db, _, _ = _session(tmp_path, harness="codex")
    session.consume(io.BytesIO("".join(json.dumps(event) + "\n" for event in events).encode()))
    session.finish(0)
    row = _row(db)
    assert json.loads(row["subagents"])[0]["status"] == "finished"
    for sentinel in ("PROMPT-SENTINEL", "RESULT-SENTINEL", "thread-b"):
        assert sentinel not in json.dumps(row)


def test_codex_collab_correlates_child_state_independently_of_call_completion() -> None:
    def event(call_id: str, tool: str, status: str, states: dict[str, str]) -> dict:
        return {"type": "item.completed" if status == "completed" else "item.started",
                "item": {"id": call_id, "type": "collab_tool_call", "tool": tool, "status": status,
                         "receiver_thread_ids": list(states), "agents_states": {
                             child: {"status": state, "message": "RESULT-SENTINEL"} for child, state in states.items()}}}

    summary = _feed(Summary("codex", Scrubber({})),
                    event("spawn-a", "spawn_agent", "completed", {"child-a": "pending_init"}),
                    event("spawn-b", "spawn_agent", "completed", {"child-b": "running"}))
    assert [agent["status"] for agent in _live(summary)["subagents"]] == ["running", "running"]
    wait = event("wait", "wait", "completed", {"child-a": "completed", "child-b": "running"})
    summary.feed(wait, 1010.0)
    summary.feed(wait, 1011.0)
    summary.feed(event("close-a", "close_agent", "completed", {"child-a": "shutdown"}), 1012.0)
    assert [(agent["status"], agent["finished_at"]) for agent in _live(summary)["subagents"]] == [
        ("finished", 1010.0), ("running", None)]
    summary.feed(event("wait-b", "wait", "completed", {"child-b": "errored"}), 1020.0)
    assert [agent["status"] for agent in _live(summary)["subagents"]] == ["finished", "failed"]
    spawn = event("spawn-c", "spawn_agent", "completed", {})
    spawn["item"]["receiver_thread_ids"] = ["child-c"]
    summary.feed(spawn, 1021.0)
    assert [agent["status"] for agent in _live(summary)["subagents"]] == ["finished", "failed", "running"]
    assert "RESULT-SENTINEL" not in json.dumps(summary.row())


def test_codex_successful_close_finishes_child_despite_pre_close_state() -> None:
    def event(call_id: str, tool: str, status: str, child: str, state: str | None, *,
              done: bool = True, error: bool = False) -> dict:
        return {"type": "item.completed" if done else "item.started",
                "item": {"id": call_id, "type": "collab_tool_call", "tool": tool, "status": status,
                         "error": "RESULT-SENTINEL" if error else None, "receiver_thread_ids": [child],
                         "agents_states": {child: {"status": state}} if state is not None else {}}}

    summary = _feed(Summary("codex", Scrubber({})),
                    event("spawn-a", "spawn_agent", "completed", "child-a", "running"),
                    event("spawn-b", "spawn_agent", "completed", "child-b", "running"),
                    event("spawn-c", "spawn_agent", "completed", "child-c", "completed"),
                    event("spawn-d", "spawn_agent", "completed", "child-d", "running"))
    summary.feed(event("close-a", "close_agent", "in_progress", "child-a", "running", done=False), 1010.0)
    assert [agent["status"] for agent in _live(summary)["subagents"]] == ["running", "running", "finished", "running"]
    summary.feed(event("fail-b", "close_agent", "failed", "child-b", "running"), 1011.0)
    summary.feed(event("error-b", "close_agent", "completed", "child-b", "running", error=True), 1012.0)
    summary.feed(event("close-a", "close_agent", "completed", "child-a", "running"), 1013.0)
    summary.feed(event("close-a", "close_agent", "in_progress", "child-a", "running", done=False), 1014.0)
    summary.feed(event("close-a", "close_agent", "completed", "child-a", "running"), 1015.0)
    summary.feed(event("close-c", "close_agent", "completed", "child-c", "running"), 1016.0)
    summary.feed(event("close-d", "close_agent", "completed", "child-d", None), 1017.0)
    assert [(agent["status"], agent["finished_at"]) for agent in _live(summary)["subagents"]] == [
        ("finished", 1013.0), ("running", None), ("finished", 1002.0), ("finished", 1017.0)]
    assert "RESULT-SENTINEL" not in json.dumps(summary.row())

    summary = _feed(Summary("codex", Scrubber({})),
                    event("spawn-e", "spawn_agent", "completed", "child-e", "running"),
                    event("spawn-f", "spawn_agent", "completed", "child-f", "pending_init"),
                    event("spawn-g", "spawn_agent", "completed", "child-g", "errored"))
    malformed = event("close-e", "close_agent", "completed", "child-e", None)
    malformed["item"]["agents_states"] = {"child-e": None}
    summary.feed(malformed, 1018.0)
    no_receivers = event("close-f", "close_agent", "completed", "child-f", "pending_init")
    del no_receivers["item"]["receiver_thread_ids"]
    summary.feed(no_receivers, 1019.0)
    summary.feed(event("close-g", "close_agent", "completed", "child-g", "running"), 1020.0)
    assert [(agent["status"], agent["finished_at"]) for agent in _live(summary)["subagents"]] == [
        ("finished", 1018.0), ("finished", 1019.0), ("failed", 1002.0)]


def test_codex_first_list_puts_its_first_item_in_progress_and_finishes_nothing() -> None:
    item = {"id": "item_1", "type": "todo_list", "items": [
        {"text": "one", "completed": False}, {"text": "two", "completed": False}]}
    live = _live(_feed(Summary("codex", Scrubber({})), {"type": "item.started", "item": item}))
    assert live["plan"] == [{"text": "one", "status": "in_progress"}, {"text": "two", "status": "pending"}]
    assert (live["current_task"], live["last_finished"]) == ("one", "")


@pytest.mark.parametrize("name, harness", LIVE_FIXTURES)
def test_prompts_results_and_summaries_never_reach_the_row(name: str, harness: str) -> None:
    lines = fixture_lines(name)
    assert any(sentinel in line for line in lines for sentinel in SENTINELS)
    row = parse(name, harness).row()
    for sentinel in SENTINELS:
        assert sentinel not in json.dumps(row)
    no_secret(row)


def test_live_run_text_is_scrubbed_capped_and_one_line() -> None:
    scrub = Scrubber({"DEPLOY_SECRET": ENV_SECRET})
    long = "word " * 100
    summary = _feed(
        Summary("claude", scrub),
        _use("t1", "TodoWrite", _todos(
            (f"Rotate {GH_TOKEN} and\nthe {ENV_SECRET} key", "completed"),
            ("Call https://api.example.com/v1 as ops@example.com from ~/bin/run and /etc/hosts", "in_progress"),
            (long, "pending"),
            ("x" * (telemetry.SCRUB_LIMIT + 5), "pending"),
        )),
        _use("a1", "Agent", {"description": f"Check {API_KEY}\nfor leaks", "subagent_type": "k" * 80}),
    )
    row = summary.row()
    no_secret(row)
    live = _live(summary)
    texts = [item["text"] for item in live["plan"]]
    assert texts[0] == "Rotate [redacted-token] and the [redacted-env] key"
    assert texts[1] == "Call [redacted-url] as [redacted-email] from [path]"
    assert len(texts[2]) == telemetry.TASK_TEXT_LIMIT == 120 and texts[2].endswith("…")
    assert texts[3] == telemetry.HIDDEN  # longer than the scrubber reads: hidden whole
    assert live["current_task"] == "Doing Call [redacted-url] as [redacted-email] from [path]"
    agent = live["subagents"][0]
    assert agent["description"] == "Check [redacted-token] for leaks"
    assert len(agent["kind"]) == telemetry.LABEL_LIMIT
    for text in [*texts, live["current_task"], live["last_finished"], agent["description"], agent["kind"]]:
        assert "\n" not in text and len(text) <= telemetry.TASK_TEXT_LIMIT


ABSOLUTE_PATHS = [
    "/home/bot/private/deployment.txt",
    "//home/bot/private/deployment.txt",
    "~/private/deployment.txt",
    "~bot/private/deployment.txt",
    r"C:\Users\bot\private\deployment.txt",
    "C:/Users/bot/private/deployment.txt",
    r"c:\private",
    r"\\fileserver\bot\private\deployment.txt",
    r"\Users\bot\private\deployment.txt",
]


PATH_CUTS = [
    *((f"Inspect {path}", "Inspect [path]") for path in ABSOLUTE_PATHS),
    *((f"Inspect {path} then report", "Inspect [path]") for path in ABSOLUTE_PATHS),
    ("Inspect build-host:/srv/factory/private/deployment.txt", "Inspect [path]"),
    ("Inspect bot@build-host:/srv/factory/private/deployment.txt", "Inspect [path]"),
    ("Inspect bot@[2001:db8::1]:/srv/factory/private/deployment.txt", "Inspect [path]"),
    ("Inspect [2001:db8::1]:/srv/factory/private/deployment.txt", "Inspect [path]"),
    ("Inspect file:/srv/factory/private/deployment.txt", "Inspect [path]"),
    (r"Inspect build-host:C:\Users\bot\private\deployment.txt", "Inspect [path]"),
    ("Inspect path=/srv/factory/private/deployment.txt now", "Inspect [path]"),
    ("Inspect (/srv/factory/private/deployment.txt)", "Inspect [path]"),
    (r"Inspect %USERPROFILE%\private\deployment.txt", "Inspect [path]"),
    ('Read "/Users/John Doe/private/deployment.txt"', "Read [path]"),
    ("Read '/Users/John Doe/private/deployment.txt' first", "Read [path]"),
    ("Read `~/My Files/private/deployment.txt` first", "Read [path]"),
    (r'Read "C:\Users\John Doe\private\deployment.txt"', "Read [path]"),
    ('Read "build-host:/srv/John Doe/private/deployment.txt"', "Read [path]"),
    ('Read "/Users/John Doe/private/deployment.txt', "Read [path]"),
    (r'Read "/Users/John \"The Builder\" Doe/private/deployment.txt"', "Read [path]"),
    ("Read '/Users/John O'Brien/private/deployment.txt'", "Read [path]"),
    ("Read \u201c/Users/John Doe/private/deployment.txt\u201d", "Read [path]"),
    ("Read /Users/John\tDoe/private/deployment.txt", "Read [path]"),
    (r"Read /Users/John\ Doe/private/deployment.txt", "Read [path]"),
    ("/Users/John Doe/private/deployment.txt", "[path]"),
    ("Compile with -I/home/bot/private/include", "Compile with [path]"),
    ("Compile with --sysroot=/home/bot/private", "Compile with [path]"),
    (r"Compile with /I\home\bot\private", "Compile with [path]"),
    ('Read "/ company secrets/private.txt"', "Read [path]"),
    (r"Read '\ company secrets\private.txt'", "Read [path]"),
    ("Inspect lib/x,/home/bot/private/deployment.txt", "Inspect [path]"),
    ("Inspect x:/home/bot/private/deployment.txt", "Inspect [path]"),
    ("Inspect <~/private/deployment.txt>", "Inspect [path]"),
    (r"Read /\ company\ secrets/private.txt", "Read [path]"),
    (r"Read /\ company\ secrets/private.txt then report", "Read [path]"),
    ("Read /\\\tcompany/private.txt", "Read [path]"),
    (r"Read \\\ company\ secrets\private.txt", "Read [path]"),
    (r"Read //\ company/private.txt", "Read [path]"),
]


def _persisted_live(tmp_path: Path, harness: str, text: str, environ: dict | None = None) -> dict:
    if harness == "claude":
        events = [
            _use("t1", "TodoWrite", {"todos": [{"content": text, "status": "in_progress", "activeForm": text}]}),
            _use("a1", "Agent", {"description": text, "subagent_type": "general-purpose"}),
        ]
    else:
        events = [{"type": "item.started", "item": {
            "id": "t", "type": "todo_list", "items": [{"text": text, "completed": False}]}}]
    db = tmp_path / f"{harness}.db"
    session = Session(
        connect=lambda: sqlite3.connect(db), job_id=harness, bot=f"{harness}-bot", repo="acme/widgets",
        harness=harness, flags=stream_flags([]), raw_log=None, scrub=Scrubber(environ or {}), log=lambda _: None, stdout=io.BytesIO(),
    )
    session.consume(io.BytesIO("".join(json.dumps(event) + "\n" for event in events).encode()))
    session.finish(0)
    row = _row(db, harness)
    return {**row, "plan": json.loads(row["plan"]), "subagents": json.loads(row["subagents"])}


@pytest.mark.parametrize(("text", "cut"), PATH_CUTS)
def test_every_absolute_path_form_is_cut_whole_before_it_is_stored(tmp_path: Path, text: str, cut: str) -> None:
    claude = _persisted_live(tmp_path, "claude", text)
    codex = _persisted_live(tmp_path, "codex", text)
    for live in (claude, codex):
        assert [item["text"] for item in live["plan"]] == [cut]
        assert live["current_task"] == cut
        assert "private" not in json.dumps(live)
    assert claude["subagents"][0]["description"] == cut


@pytest.mark.parametrize("text", ["and/or", "TCP/IP", "1/2 done", "a / b", "Read a \\ b", r"Read a \\ b", "see https://example.com/x", "see file:///etc/x", "Note: a/b", "it's a/b", "edit lib/telemetry.py", "run ./setup.sh", "24/7 on-call", "edit lib/telemetry.py.", "see (lib/x.py)", "use ../x/y", "a // b"])
def test_relative_slashes_are_not_paths(text: str) -> None:
    live = _live(_feed(Summary("claude", Scrubber({})), _use("t1", "TodoWrite", _todos((text, "pending")))))
    assert "[path]" not in live["plan"][0]["text"]


@pytest.mark.parametrize("secret", ["correct horse /battery staple", "/srv/deploy key", "hunter2 -I/x"])
def test_an_environment_secret_with_a_slash_is_hidden_whole(tmp_path: Path, secret: str) -> None:
    for harness in ("claude", "codex"):
        live = _persisted_live(tmp_path, harness, f"Rotate {secret} now", {"DEPLOY_SECRET": secret})
        assert [item["text"] for item in live["plan"]] == ["Rotate [redacted-env] now"]
        assert live["current_task"] == "Rotate [redacted-env] now"


def test_a_blind_remote_session_hides_task_text(tmp_path: Path) -> None:
    session, db, _, _ = _session(tmp_path, worker_env=True)
    session.consume(io.BytesIO("".join(line + "\n" for line in fixture_lines("claude_subagents_stream.jsonl")).encode()))
    session.finish(0)
    row = _row(db)
    plan, agents = json.loads(row["plan"]), json.loads(row["subagents"])
    assert {item["text"] for item in plan} == {telemetry.HIDDEN}
    assert {agent["description"] for agent in agents} == {agent["kind"] for agent in agents} == {telemetry.HIDDEN}
    assert row["current_task"] == row["last_finished"] == telemetry.HIDDEN
    assert [item["status"] for item in plan] == ["done", "done", "in_progress"]


def test_current_task_falls_back_to_the_running_subagent_then_none() -> None:
    summary = Summary("claude", Scrubber({}))
    assert _live(summary) == {"plan": [], "current_task": "", "last_finished": "", "subagents": []}
    _feed(
        summary,
        _use("a1", "Agent", {"description": "Older helper"}),
        _use("a2", "Agent", {"description": "Newer helper"}),
        _use("b1", "Bash", {"command": "make", "description": "Bash text is never a task"}),
    )
    assert _live(summary)["current_task"] == "Newer helper"
    summary.feed({"type": "system", "subtype": "task_notification", "tool_use_id": "a2", "status": "completed"}, 2000.0)
    assert _live(summary)["current_task"] == "Older helper"
    summary.feed({"type": "system", "subtype": "task_notification", "tool_use_id": "a1", "status": "failed"}, 2001.0)
    assert _live(summary)["current_task"] == ""
    summary.feed(_use("t1", "TodoWrite", _todos(("Plan it", "pending"))), 2002.0)
    assert _live(summary)["current_task"] == ""  # a list with nothing in progress, and no running sub-agent


def test_a_long_plan_keeps_twelve_items_around_the_one_in_progress() -> None:
    items = [(f"step {n}", "completed" if n < 15 else "in_progress" if n == 15 else "pending") for n in range(30)]
    plan = _live(_feed(Summary("claude", Scrubber({})), _use("t", "TodoWrite", _todos(*items))))["plan"]
    assert [item["text"] for item in plan] == [f"step {n}" for n in range(13, 25)]
    near_end = [(f"step {n}", "in_progress" if n == 28 else "pending") for n in range(30)]
    plan = _live(_feed(Summary("claude", Scrubber({})), _use("t", "TodoWrite", _todos(*near_end))))["plan"]
    assert [item["text"] for item in plan] == [f"step {n}" for n in range(18, 30)]
    none_started = [(f"step {n}", "pending") for n in range(30)]
    plan = _live(_feed(Summary("claude", Scrubber({})), _use("t", "TodoWrite", _todos(*none_started))))["plan"]
    assert [item["text"] for item in plan] == [f"step {n}" for n in range(12)]


def test_subagents_keep_the_running_ones_then_the_latest_finished() -> None:
    summary = Summary("claude", Scrubber({}))
    for n in range(12):
        summary.feed(_use(f"a{n}", "Agent", {"description": f"agent {n}"}), 1000.0 + n)
    for n in (0, 1, 2, 3, 4, 5):
        summary.feed({"type": "system", "subtype": "task_notification", "tool_use_id": f"a{n}", "status": "completed"},
                     2000.0 - n)  # a0 finished last
    agents = _live(summary)["subagents"]
    assert [agent["description"] for agent in agents] == ["agent 0", "agent 1"] + [f"agent {n}" for n in range(6, 12)]
    for n in range(6, 12):
        summary.feed({"type": "system", "subtype": "task_notification", "tool_use_id": f"a{n}", "status": "completed"}, 3000.0)
    for n in range(12, 22):
        summary.feed(_use(f"a{n}", "Agent", {"description": f"agent {n}"}), 4000.0 + n)
    agents = _live(summary)["subagents"]
    assert [agent["description"] for agent in agents] == [f"agent {n}" for n in range(14, 22)]
    assert {agent["status"] for agent in agents} == {"running"}


def test_a_task_that_is_not_a_subagent_is_not_counted() -> None:
    summary = _feed(
        Summary("claude", Scrubber({})),
        _use("b1", "Bash", {"command": "sleep 9", "run_in_background": True}),
        {"type": "system", "subtype": "task_started", "task_id": "b1", "tool_use_id": "b1",
         "description": "sleep", "task_type": "local_bash"},
        {"type": "system", "subtype": "task_notification", "task_id": "b1", "tool_use_id": "b1", "status": "completed"},
    )
    assert _live(summary)["subagents"] == []


def test_the_old_task_tool_finishes_on_its_result() -> None:
    summary = _feed(
        Summary("claude", Scrubber({})),
        _use("t1", "Task", {"description": "Legacy helper", "subagent_type": "general-purpose", "prompt": "PROMPT-SENTINEL"}),
        _result("t1", "RESULT-SENTINEL"),
    )
    assert _live(summary)["subagents"] == [{"id": 1, "kind": "general-purpose", "description": "Legacy helper",
                                            "status": "finished", "started_at": 1000.0, "finished_at": 1001.0}]


@pytest.mark.parametrize(
    "data",
    [
        {"todos": "not a list"},
        {"todos": [None, 3, {"content": ["x"], "status": "pending"}, {"content": "x", "status": {"a": 1}},
                   {"content": "y", "status": "weird"}]},
        {"todos": {"content": "x"}},
    ],
)
def test_a_malformed_todo_input_is_dropped_and_counters_still_update(data: dict) -> None:
    summary = Summary("claude", Scrubber({}))
    summary.feed(_use("t0", "TodoWrite", _todos(("Kept", "in_progress"))), 999.0)
    _feed(
        summary,
        _use("t1", "TodoWrite", data),
        _use("u1", "TaskUpdate", {"taskId": ["1"], "status": "completed"}),
        _use("a1", "Agent", {"description": 7, "subagent_type": None, "run_in_background": "yes"}),
        {"type": "system", "subtype": "task_notification", "tool_use_id": ["a1"], "task_id": {}, "status": ["completed"]},
        {"type": "item.updated", "item": {"id": "i", "type": "todo_list", "items": "nope"}},
        {"type": "item.updated", "item": {"id": "j", "type": "todo_list", "items": [None, {"text": 4}]}},
    )
    assert summary.events == 7
    assert json.loads(summary.row()["tool_calls"]) == {"TodoWrite": 2, "TaskUpdate": 1, "Agent": 1}
    live = _live(summary)
    assert live["subagents"] == [{"id": 1, "kind": "general-purpose", "description": "", "status": "running",
                                  "started_at": 1002.0, "finished_at": None}]


def test_counters_only_setting_reads_counters_and_stores_no_text() -> None:
    assert telemetry.text_enabled({}) and telemetry.text_enabled({"ORCH_TELEMETRY": "on"})
    assert not telemetry.text_enabled({"ORCH_TELEMETRY": " Counters "})
    assert telemetry.enabled({"ORCH_TELEMETRY": "counters"})


@pytest.mark.parametrize("name, harness", LIVE_FIXTURES)
def test_counters_only_stores_no_live_run_text(tmp_path: Path, name: str, harness: str) -> None:
    rows = {}
    for mode in ("full", "counters"):
        session = start_session(
            connect=lambda: sqlite3.connect(tmp_path / f"{mode}.db"),
            database=tmp_path / f"{mode}.db",
            job_id="job-abc",
            bot=f"{harness}-bot",
            repo="acme/widgets",
            command=[harness, "-p"] if harness == "claude" else [harness, "exec", "-"],
            log=lambda line: None,
            environ={"ORCH_TELEMETRY": mode, "ORCH_JOB_STATE_DIR": str(tmp_path / mode)},
            stdout=io.BytesIO(),
        )
        assert session.summary.live is None if mode == "counters" else session.summary.live is not None
        stream = "".join(line + "\n" for line in fixture_lines(name)).encode()
        session.consume(io.BytesIO(stream))
        session.finish(0)
        rows[mode] = _row(tmp_path / f"{mode}.db")
    full, counters = rows["full"], rows["counters"]
    assert counters["replay_dir"] is None
    assert not (tmp_path / "counters" / "stream.jsonl").exists()
    assert (tmp_path / "counters" / "events.jsonl").read_bytes() == (tmp_path / "full" / "events.jsonl").read_bytes()
    assert full["replay_dir"] == str(tmp_path / "full")
    assert all(counters[name] is None for name in LIVE_RUN + ("live_activity",))
    assert all(full[name] is not None for name in LIVE_RUN + ("live_activity",))
    same = [name for name in telemetry.COLUMNS if name not in LIVE_RUN + ("live_activity", "replay_dir", "started_at", "updated_at",
                                                                          "finished_at", "elapsed_seconds", "last_event_at", "steps")]
    assert {name: counters[name] for name in same} == {name: full[name] for name in same}
    texts = {item["text"] for item in json.loads(full["plan"])}
    texts |= {agent["description"] for agent in json.loads(full["subagents"])}
    texts |= {full["current_task"], full["last_finished"]}
    texts.discard("")
    stored = json.dumps(counters)
    assert texts and not [text for text in texts if text in stored]


def test_counters_only_still_adds_the_stream_flags(tmp_path: Path) -> None:
    session = start_session(
        connect=lambda: sqlite3.connect(tmp_path / "orch.db"),
        database=tmp_path / "orch.db",
        job_id="j1",
        bot="claude-bot",
        repo="acme/widgets",
        command=["claude", "-p"],
        log=lambda line: None,
        environ={"ORCH_TELEMETRY": "counters"},
    )
    assert session.flags.argv == ["claude", "--output-format", "stream-json", "--verbose", "-p"]


def test_live_activity_prefers_current_task_then_falls_back_to_latest_work() -> None:
    summary = Summary("claude", Scrubber({}))
    assert summary.row()["live_activity"] is None
    _feed(summary, _use("read", "Read", {"file_path": "/other/src/main.py"}))
    assert summary.row()["live_activity"] == "Reading"
    _feed(summary, _use("plan", "TodoWrite", _todos(("Parse stream", "in_progress"))),
          _use("cmd", "Bash", {"command": "pytest -q"}), _result("cmd", "42 passed"))
    assert summary.row()["live_activity"] == "Doing Parse stream"
    _feed(summary, _use("done", "TodoWrite", _todos(("Parse stream", "completed"))))
    assert summary.row()["live_activity"] == "Running tests (42 passed)"
    _feed(summary, _use("shell", "Bash", {"command": f"echo {API_KEY} >/outside/path"}))
    assert summary.row()["live_activity"] == "Running command"


def test_live_activity_redacts_full_task_text_before_shortening() -> None:
    secret = "walrus" * 12
    summary = Summary("claude", Scrubber({"API_TOKEN": secret}))
    task = {"todos": [{"content": "plan", "status": "in_progress",
                       "activeForm": "A" * 85 + "\n" + secret + "\r\n" + "/outside/sensitive"}]}
    _feed(summary, _use("plan", "TodoWrite", task))
    activity = summary.row()["live_activity"]
    assert len(activity) <= 100
    assert activity.splitlines() == [activity]
    assert "walrus" not in activity and "outside" not in activity
    assert activity.startswith("A" * 85 + " [redacted")


def test_live_activity_path_requires_verified_local_containment(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "src").mkdir()
    (repo / "src" / "main.py").touch()
    outside = tmp_path / "outside"
    outside.mkdir()
    (repo / "link").symlink_to(outside, target_is_directory=True)
    (repo / "missing-link").symlink_to(outside / "missing", target_is_directory=True)
    (repo / "inside-link").symlink_to(repo / "src", target_is_directory=True)
    (repo / "loop").symlink_to("loop")
    summary = Summary("claude", Scrubber({"API_TOKEN": ENV_SECRET}), checkout_root=repo)
    for index, (path, expected) in enumerate([
        (str(repo / "src" / "main.py"), "Reading src/main.py"),
        ("src/main.py", "Reading src/main.py"),
        (str(outside / "private.py"), "Reading"),
        (str(repo / "link" / "private.py"), "Reading"),
        ("inside-link/main.py", "Reading src/main.py"),
        ("missing-link/private.py", "Reading"),
        ("loop/private.py", "Reading"),
        ("src/../main.py", "Reading"),
        ("../outside/private.py", "Reading"),
        (str(repo / f"src/{ENV_SECRET}.py"), "Reading"),
        ("src/evil.py\nextra args", "Reading"),
        ("src/evil.py\x00", "Reading"),
        ("src/main.py --token=secret", "Reading"),
        ("src/%2e%2e/private.py", "Reading"),
        (r"src\\..\\outside.py", "Reading"),
    ]):
        _feed(summary, _use(f"read-{index}", "Read", {"file_path": path}))
        assert summary.row()["live_activity"] == expected


def test_live_activity_hides_unverified_and_blind_worker_paths(tmp_path: Path) -> None:
    worker = Summary("claude", Scrubber({}, blind=True))
    _feed(worker, _use("remote", "Read", {"file_path": "/home/worker/repo/src/main.py"}))
    assert worker.row()["live_activity"] == "Reading"
    _feed(worker, _use("task", "TodoWrite", _todos(("Worker task", "in_progress"))))
    assert worker.row()["live_activity"] == telemetry.HIDDEN
    worker.scrub.learn({"API_TOKEN": ENV_SECRET})
    _feed(worker, _use("task-done", "TodoWrite", _todos(("Worker task", "completed"))),
          _use("next-read", "Read", {"file_path": "src/main.py"}))
    assert worker.row()["live_activity"] == "Reading"

    blind = Summary("claude", Scrubber({}, blind=True), checkout_root=tmp_path)
    _feed(blind, _use("read", "Read", {"file_path": "src/main.py"}))
    assert blind.row()["live_activity"] == "Reading"
    blind.scrub.learn({})
    _feed(blind, _use("read-again", "Read", {"file_path": "src/main.py"}))
    assert blind.row()["live_activity"] == "Reading src/main.py"


def test_live_activity_has_no_control_characters() -> None:
    summary = Summary("claude", Scrubber({}))
    task = "doing\u0000\u001b work\u2028new line\u200b now"
    _feed(summary, _use("task", "TodoWrite", _todos((task, "in_progress"))))
    activity = summary.row()["live_activity"]
    assert activity.splitlines() == [activity]
    assert all(char.isprintable() for char in activity)


def test_live_activity_omits_task_traversal_without_changing_current_task() -> None:
    summary = Summary("claude", Scrubber({}))
    _feed(summary, _use("task", "TodoWrite", _todos(("Read src/../../private/file.py", "in_progress"))))
    row = summary.row()
    assert row["current_task"] == "Doing Read src/../../private/file.py"
    assert row["live_activity"] == "Doing Read [path]"


def test_live_activity_shortens_long_verified_paths(tmp_path: Path) -> None:
    name = "src/" + "a" * 120 + ".py"
    summary = Summary("claude", Scrubber({}), checkout_root=tmp_path)
    _feed(summary, _use("edit", "Write", {"file_path": name}))
    activity = summary.row()["live_activity"]
    assert len(activity) == 100
    assert activity.startswith("Editing src/")
    assert str(tmp_path) not in activity


def test_live_activity_test_counts_belong_to_latest_started_step() -> None:
    summary = Summary("claude", Scrubber({}))
    _feed(summary, _use("one", "Bash", {"command": "pytest one"}))
    assert summary.row()["live_activity"] == "Running tests"
    _feed(summary, _use("two", "Bash", {"command": "pytest two"}), _result("two", "42 passed, 3 failed"))
    assert summary.row()["live_activity"] == "Running tests (42 passed, 3 failed)"
    _feed(summary, _result("one", "99 passed"))
    assert summary.row()["live_activity"] == "Running tests (42 passed, 3 failed)"
    _feed(summary, _use("three", "Bash", {"command": "pytest three"}),
          _use("read", "Read", {"file_path": "src/main.py"}), _result("three", "5 passed"))
    assert summary.row()["live_activity"] == "Reading"


@pytest.mark.parametrize("harness, event, expected", [
    ("cursor", {"type": "tool_call", "subtype": "started", "call_id": "read",
                "tool_call": {"readToolCall": {"args": {"path": "src/main.py"}}}}, "Reading src/main.py"),
    ("cursor", {"type": "tool_call", "subtype": "started", "call_id": "edit",
                "tool_call": {"writeToolCall": {"args": {"path": "src/main.py"}}}}, "Editing src/main.py"),
    ("gemini", {"event": "step_update", "step_update": {
        "step_index": 1, "state": "ACTIVE", "step_type": "tool", "tool_name": "view_file",
        "tool_info": {"name": "view_file", "parameters": {"AbsolutePath": "src/main.py"}}}}, "Reading src/main.py"),
    ("codex", {"type": "item.started", "item": {
        "id": "edit", "type": "file_change", "changes": [{"path": "src/main.py", "kind": "update"}]}}, "Editing src/main.py"),
    ("codex", {"type": "item.started", "item": {
        "id": "command", "type": "command_execution", "command": "cat src/main.py"}}, "Running command"),
])
def test_live_activity_from_other_harnesses(tmp_path: Path, harness: str, event: dict, expected: str) -> None:
    summary = Summary(harness, Scrubber({}), checkout_root=tmp_path)
    _feed(summary, event)
    assert summary.row()["live_activity"] == expected


@pytest.mark.parametrize("harness", ["cursor", "gemini", "codex"])
def test_live_activity_counts_tests_from_other_harnesses(harness: str) -> None:
    summary = Summary(harness, Scrubber({}))
    if harness == "codex":
        start, done = _exec("pytest"), _exec_done(0, "42 passed")
    elif harness == "gemini":
        params = {"CommandLine": "pytest"}
        start = _agy_tool_step("run_command", params)
        done = _agy_tool_done("run_command", params, output="42 passed")
    else:
        start = {"type": "tool_call", "subtype": "started", "call_id": "shell",
                 "tool_call": {"shellToolCall": {"args": {"command": "pytest"}}}}
        done = {"type": "tool_call", "subtype": "completed", "call_id": "shell",
                "tool_call": {"shellToolCall": {"result": {"success": {"stdout": "42 passed", "exitCode": 0}}}}}
    _feed(summary, start)
    assert summary.row()["live_activity"] == "Running tests"
    _feed(summary, done)
    assert summary.row()["live_activity"] == "Running tests (42 passed)"


@pytest.mark.parametrize("text", [True, False])
def test_attention_quiet_time_in_persisted_rows(tmp_path: Path, text: bool) -> None:
    now = 1000.0
    session, db, _, messages = _session(tmp_path, clock=lambda: now, text=text)
    for now, seconds, stuck in [(990.0, 0, False), (1089.9, 89, False), (1090.0, 90, True)]:
        session.flush()
        row = _row(db)
        assert row["updated_at"] == now
        assert json.loads(row["attention"]) == {
            "quiet_seconds": seconds, "stuck": stuck, "looping": False, "tests_failing": False, "paused": False,
        }
    now = 1100.0
    session.consume(io.BytesIO(b'{"type":"system","subtype":"init"}\n'))
    for now, seconds, stuck in [(1100.0, 0, False), (1189.9, 89, False), (1190.0, 90, True)]:
        session.flush()
        assert json.loads(_row(db)["attention"])["quiet_seconds"] == seconds
        assert json.loads(_row(db)["attention"])["stuck"] is stuck
    now = 1200.0
    session.finish(0)
    row = _row(db)
    assert row["finished_at"] == now
    assert json.loads(row["attention"]) == {
        "quiet_seconds": 100, "stuck": False, "looping": False, "tests_failing": False, "paused": False,
    }
    assert messages == []


@pytest.mark.parametrize("text", [True, False])
def test_attention_paused_defaults_false_and_follows_set_paused(tmp_path: Path, text: bool) -> None:
    summary = Summary("claude", Scrubber({}), text=text)
    assert json.loads(summary.row()["attention"])["paused"] is False
    summary.set_paused(True)
    assert json.loads(summary.row()["attention"])["paused"] is True
    session, db, _, messages, _, _ = _driven(tmp_path, text=text)
    session.flush()
    assert json.loads(_row(db)["attention"])["paused"] is False
    session.set_paused(True)
    session.flush()
    assert json.loads(_row(db)["attention"])["paused"] is True
    assert messages == []


def _attention_events(harness: str, ident: int, command: str, *, failed: bool, output: str = "") -> tuple[dict, dict]:
    if harness == "claude":
        return _use(str(ident), "Bash", {"command": command}), _result(str(ident), output, error=failed)
    if harness == "codex":
        start, done = _exec(command), _exec_done(int(failed), output)
        start["item"]["id"] = done["item"]["id"] = str(ident)
        return start, done
    if harness == "gemini":
        params = {"CommandLine": command}
        return (
            _agy_tool_step("run_command", params, step_index=ident),
            _agy_tool_done("run_command", params, step_index=ident, output=output, exit_code=int(failed)),
        )
    return (
        {"type": "tool_call", "subtype": "started", "call_id": str(ident),
         "tool_call": {"shellToolCall": {"args": {"command": command}}}},
        {"type": "tool_call", "subtype": "completed", "call_id": str(ident),
         "tool_call": {"shellToolCall": {"result": {"success": {"exitCode": int(failed), "stdout": output}}}}},
    )


@pytest.mark.parametrize("harness", ["claude", "cursor", "codex", "gemini"])
def test_attention_identical_failed_commands_and_duplicate_events(harness: str) -> None:
    summary = Summary(harness, Scrubber({}), text=False)
    assert json.loads(summary.row()["attention"]) == {
        "quiet_seconds": None, "stuck": False, "looping": False, "tests_failing": False, "paused": False,
    }
    for ident, command, failed, expected in [
        (1, f"echo {ENV_SECRET}", True, False),
        (2, f"echo {ENV_SECRET}", True, False),
        (3, "echo other", True, False),
        (4, f"echo {ENV_SECRET}", True, False),
        (5, f"echo {ENV_SECRET}", True, False),
        (6, f"echo {ENV_SECRET}", True, True),
        (7, f"echo {ENV_SECRET}", False, False),
        (8, f"echo {ENV_SECRET}", True, False),
        (9, f"echo {ENV_SECRET}", True, False),
        (10, f"echo {ENV_SECRET}", True, True),
    ]:
        start, done = _attention_events(harness, ident, command, failed=failed, output=f"result {ident}")
        before = json.loads(summary.row()["attention"])["looping"]
        _feed(summary, start, start)
        assert json.loads(summary.row()["attention"])["looping"] is before
        _feed(summary, done, done, start, done)
        row = summary.row()
        assert json.loads(row["attention"])["looping"] is expected
        assert row["commands"] == ident
        assert sum(json.loads(row["tool_calls"]).values()) == ident
        no_secret(row)


@pytest.mark.parametrize("harness", ["claude", "cursor"])
def test_attention_uses_updated_operands_until_completion(harness: str) -> None:
    summary = Summary(harness, Scrubber({}))
    earlier, _ = _attention_events(harness, 1, "echo earlier", failed=True)
    latest, done = _attention_events(harness, 1, "echo latest", failed=True)
    _feed(summary, earlier, latest, done, earlier, done, latest, done)
    assert not json.loads(summary.row()["attention"])["looping"]
    assert summary.row()["commands"] == 2
    for ident, expected in [(2, False), (3, True)]:
        _feed(summary, *_attention_events(harness, ident, "echo latest", failed=True))
        assert json.loads(summary.row()["attention"])["looping"] is expected


@pytest.mark.parametrize("harness", ["claude", "cursor", "codex", "gemini"])
def test_attention_tests_failing_tracks_only_latest_completed_test(harness: str) -> None:
    summary = Summary(harness, Scrubber({}))
    for ident, command, output, failed, expected, counts in [
        (1, "pytest", "4 passed, 1 failed", True, True, (4, 1)),
        (2, "echo other", "99 passed", False, True, (4, 1)),
        (3, "pytest", "unreported", True, False, (4, 1)),
        (4, "pytest", "2 failed", True, True, (0, 2)),
        (5, "pytest", "5 passed", False, False, (5, 0)),
    ]:
        start, done = _attention_events(harness, ident, command, failed=failed, output=output)
        before = json.loads(summary.row()["attention"])["tests_failing"]
        _feed(summary, start)
        assert json.loads(summary.row()["attention"])["tests_failing"] is before
        _feed(summary, done, done)
        row = summary.row()
        assert json.loads(row["attention"])["tests_failing"] is expected
        assert (row["tests_passed"], row["tests_failed"]) == counts
        assert row["test_runs"] == ident - int(ident >= 2)


@pytest.mark.parametrize("harness", ["claude", "cursor", "codex", "gemini"])
def test_attention_compares_structured_tool_operands_not_labels(harness: str) -> None:
    summary = Summary(harness, Scrubber({}, blind=True))
    for ident, name, args, expected in [
        (1, "Read", {"file_path": "first"}, False),
        (2, "Read", {"file_path": "second"}, False),
        (3, "Read", {"file_path": "second"}, False),
        (4, "Grep", {"file_path": "second"}, False),
        (5, "Read", {"file_path": "second", "options": {"a": 1, "b": 2}}, False),
        (6, "Read", {"options": {"b": 2, "a": 1}, "file_path": "second"}, False),
        (7, "Read", {"file_path": "second", "options": {"a": 1, "b": 2}}, True),
    ]:
        if harness == "claude":
            events = [_use(str(ident), name, args), _result(str(ident), "error", error=True)]
        elif harness == "codex":
            events = [{"type": "item.completed", "item": {
                "id": str(ident), "type": "mcp_tool_call", "server": "files", "tool": name,
                "arguments": args, "status": "failed", "error": {"message": f"failure {ident}"},
            }}]
        elif harness == "gemini":
            events = [_agy_tool_done(name, args, step_index=ident, error=f"failure {ident}")]
        else:
            events = [
                {"type": "tool_call", "subtype": "started", "call_id": str(ident),
                 "tool_call": {name: {"args": args}}},
                {"type": "tool_call", "subtype": "completed", "call_id": str(ident),
                 "tool_call": {name: {"result": {"error": {"message": f"failure {ident}"}}}}},
            ]
        _feed(summary, *events)
        assert json.loads(summary.row()["attention"])["looping"] is expected


STREAM_COLUMNS = ("live_activity", "attention", "replay_dir")


def test_new_telemetry_table_has_nullable_stream_columns() -> None:
    with sqlite3.connect(":memory:") as connection:
        connection.execute(telemetry.DDL)
        declarations = {row[1]: row[2:5] for row in connection.execute("PRAGMA table_info(job_telemetry)")}
    assert all(declarations[key] == ("TEXT", 0, None) for key in STREAM_COLUMNS)


def test_an_old_table_gains_the_live_run_columns(tmp_path: Path) -> None:
    db = tmp_path / "orch.db"
    with sqlite3.connect(db) as connection:
        connection.execute(OLD_DDL)
        connection.execute(
            "INSERT INTO job_telemetry VALUES ('old', 'b', 'claude', 'r', 1, 2, NULL, NULL, 1, 0, 0, '{}',"
            " 0, 0, 0, NULL, NULL, 0, 0, 0, 1.25, NULL, NULL, '[]')"
        )
    session, _, _, messages = _session(tmp_path)
    session.consume(io.BytesIO("".join(line + "\n" for line in fixture_lines("claude_tasks_v2_stream.jsonl")).encode()))
    session.flush()
    assert messages == []
    row = _row(db)
    assert json.loads(row["plan"])[1] == {"text": "Parse the stream", "status": "in_progress"}
    assert row["current_task"] == "Parsing the stream" and json.loads(row["subagents"]) == []
    old = _row(db, "old")
    assert all(old[name] is None for name in LIVE_RUN)  # NULL: an older runner recorded nothing
    assert all(old[name] is None for name in STREAM_COLUMNS)
    assert row["live_activity"] == "Parsing the stream"
    assert json.loads(row["attention"]) == {
        "quiet_seconds": int(row["updated_at"] - row["last_event_at"]),
        "stuck": False, "looping": False, "tests_failing": False, "paused": False,
    }
    assert row["replay_dir"] == str(tmp_path / "state")
    with sqlite3.connect(db) as connection:
        connection.execute("UPDATE job_telemetry SET live_activity = 'Reading' WHERE job_id = 'old'")
        telemetry.ensure_table(connection)
    assert _row(db, "old")["live_activity"] == "Reading"
    assert old["suite_wait_seconds"] is None
    assert old["account"] is None
    assert (old["cost_usd"], old["cost_estimated"]) == (1.25, None)


def test_two_runners_migrating_at_once_both_write(tmp_path: Path) -> None:
    db = tmp_path / "orch.db"
    with sqlite3.connect(db) as connection:
        connection.execute(OLD_DDL)
    first, second = sqlite3.connect(db), sqlite3.connect(db)
    try:
        stale = {row[1] for row in second.execute("PRAGMA table_info(job_telemetry)")}
        telemetry.ensure_table(first)
        first.commit()

        class Stale:  # the loser read the old columns before the winner added them
            def execute(self, sql, *args):
                if sql.startswith("PRAGMA"):
                    return [(0, name) for name in stale]
                return second.execute(sql, *args)

        telemetry.ensure_table(Stale())
        second.commit()
    finally:
        first.close()
        second.close()
    for job in ("one", "two"):
        session, _, _, messages = _session(tmp_path)
        session.job_id = job
        session.consume(io.BytesIO(b'{"type":"turn.started"}\n'))
        session.finish(0)
        assert messages == []
        assert json.loads(_row(db, job)["plan"]) == []
        assert _row(db, job)["parent_job_id"] is None
        assert _row(db, job)["explicit_usage"] is None
    with sqlite3.connect(db) as connection:
        columns = connection.execute("PRAGMA table_info(job_telemetry)").fetchall()
    assert [row[1] for row in columns] == list(telemetry.COLUMNS)
    declarations = {row[1]: row[2:5] for row in columns}
    assert declarations["cost_estimated"] == ("INTEGER", 0, None)
    assert declarations["account"] == ("TEXT", 0, None)
    assert declarations["parent_job_id"] == ("TEXT", 0, None)
    assert declarations["explicit_usage"] == ("TEXT", 0, None)
    assert all(declarations[key] == ("TEXT", 0, None) for key in STREAM_COLUMNS)


def test_owner_job_reads_the_parent_only_where_the_column_exists() -> None:
    assert telemetry.owner_job({"job_id", "parent_job_id"}, "t") == "COALESCE(t.parent_job_id, t.job_id)"
    assert telemetry.owner_job({"job_id"}, "t") == "t.job_id"


def test_cli_job_run_writes_the_live_run_and_counters_only_writes_none(tmp_path: Path) -> None:
    rows = {}
    for mode in ("on", "counters"):
        root = tmp_path / mode
        root.mkdir()
        _, job = _running_job(root)
        with sqlite3.connect(root / "orch.db") as connection:
            connection.execute(OLD_DDL)  # an orch.db an older runner made
        claude = _fake_claude(root, "claude_subagents_stream.jsonl")
        done = _orch(
            "job", "run", "claude-bot", job.id, "--machines", str(LOCAL_BOX_MACHINES), "--db", str(root / "orch.db"), "--interval", "0.2",
            "--", str(claude), "-p", "--dangerously-skip-permissions",
            env={"ORCH_JOB_STATE_DIR": str(root / "state"), "ORCH_TELEMETRY": mode},
        )
        assert done.returncode == 0, done.stderr
        assert [line for line in done.stderr.splitlines() if "telemetry" in line] == [
            "orch job run: telemetry: stream flags added (claude)"
        ]
        rows[mode] = _row(root / "orch.db", job.id)
    assert rows["on"]["current_task"] == "Pushing with GH_TOKEN=[redacted-token]"
    assert len(json.loads(rows["on"]["subagents"])) == 4
    no_secret(rows["on"])
    assert rows["on"]["live_activity"] == rows["on"]["current_task"]
    assert all(rows["counters"][name] is None for name in LIVE_RUN + ("live_activity",))
    assert rows["counters"]["events"] == rows["on"]["events"] == 31
    assert rows["on"]["skill_reads"] == rows["counters"]["skill_reads"] == "[]"



@pytest.mark.parametrize(
    "name, root, expected",
    [
        (
            "claude_skill_reads_stream.jsonl",
            "/home/claude-bot/factory/skills",
            [
                "cursor-team-kit/deslop/SKILL.md",
                "factory/factory-builder/SKILL.md",
                "pstack/agents/comment-sicko.md",
                "pstack/agents/poteto-agent.md",
                "pstack/docs/harness/claude-code.md",
                "pstack/skills/figure-it-out/SKILL.md",
                "pstack/skills/no-comments/SKILL.md",
                "pstack/skills/poteto-mode/SKILL.md",
                "pstack/skills/poteto-mode/playbooks/feature.md",
                "pstack/skills/poteto-mode/playbooks/opening-a-pr.md",
                "pstack/skills/principle-model-the-domain/SKILL.md",
                "pstack/skills/principle-prove-it-works/SKILL.md",
            ],
        ),
        (
            "codex_skill_reads_exec.jsonl",
            "/Users/codex-bot/factory/skills",
            [
                "factory/factory-reviewer/SKILL.md",
                "factory/harness/codex.md",
                "pstack/skills/arena/SKILL.md",
                "pstack/skills/blast-radius/SKILL.md",
                "pstack/skills/in-your-own-words/SKILL.md",
                "pstack/skills/interrogate/SKILL.md",
                "pstack/skills/poteto-mode/SKILL.md",
                "pstack/skills/principle-prove-it-works/SKILL.md",
                "pstack/skills/unslop/SKILL.md",
            ],
        ),
    ],
)
def test_a_recorded_session_stores_the_pinned_skill_files_it_read(
    tmp_path: Path, name: str, root: str, expected: list[str]
) -> None:
    session, db, _, messages = _session(tmp_path, skills=SkillReads.pinned(root, load_pin(ROOT)))
    session.consume(io.BytesIO("".join(line + "\n" for line in fixture_lines(name)).encode()))
    session.finish(0)
    assert json.loads(_row(db)["skill_reads"]) == expected
    assert messages == []


SKILLS = "/r/factory/skills"
LOCKED = frozenset({"pstack/skills/arena/SKILL.md", "pstack/skills/unslop/SKILL.md", "factory/factory-builder/SKILL.md"})


def _exec(command: str) -> dict:
    return {"type": "item.started", "item": {"id": "item_1", "type": "command_execution", "command": command}}


def _exec_done(exit_code: int, output: str = "") -> dict:
    status = "completed" if exit_code == 0 else "failed"
    item = {"id": "item_1", "type": "command_execution", "exit_code": exit_code, "status": status}
    item["aggregated_output"] = output
    return {"type": "item.completed", "item": item}


def _agy_tool_step(
    tool_name: str,
    parameters: dict[str, object],
    *,
    step_index: int = 1,
    state: str = "ACTIVE",
) -> dict:
    return {
        "event": "step_update",
        "step_update": {
            "step_index": step_index,
            "state": state,
            "step_type": "tool",
            "tool_name": tool_name,
            "tool_info": {"name": tool_name, "parameters": parameters},
        },
    }


def _agy_tool_done(
    tool_name: str,
    parameters: dict[str, object],
    *,
    step_index: int = 1,
    state: str = "DONE",
    output: str | None = None,
    error: object = None,
    exit_code: object = None,
    exitCode: object = None,
    is_error: bool = False,
    isError: bool = False,
) -> dict:
    info: dict[str, object] = {"name": tool_name, "parameters": parameters}
    if output is not None:
        info["output"] = output
    if error is not None:
        info["error"] = error
    if exit_code is not None:
        info["exit_code"] = exit_code
    if exitCode is not None:
        info["exitCode"] = exitCode
    if is_error:
        info["is_error"] = True
    if isError:
        info["isError"] = True
    return {
        "event": "step_update",
        "step_update": {
            "step_index": step_index,
            "state": state,
            "step_type": "tool",
            "tool_name": tool_name,
            "tool_info": info,
        },
    }


def _succeeded(event: dict) -> dict:
    if event.get("event") == "step_update":
        step = event["step_update"]
        return _agy_tool_done(
            step["tool_name"],
            step["tool_info"]["parameters"],
            step_index=step["step_index"],
            output="ok\n",
        )
    if event["type"] == "item.started":
        return _exec_done(0)
    return _result(event["message"]["content"][0]["id"])


@pytest.mark.parametrize(
    "event, expected",
    [
        (_use("t1", "Read", {"file_path": f"{SKILLS}/pstack/skills/arena/SKILL.md"}), ["pstack/skills/arena/SKILL.md"]),
        (_use("t1", "Read", {"file_path": "/elsewhere/skills/pstack/skills/arena/SKILL.md"}), []),
        (_use("t1", "Read", {"file_path": f"{SKILLS}/pstack/skills/arena/notes.md"}), []),
        (_use("t1", "Skill", {"skill": "pstack:unslop"}), ["pstack/skills/unslop/SKILL.md"]),
        (_use("t1", "Skill", {"skill": "claude-api"}), []),
        (_use("t1", "Bash", {"command": f"test -f {SKILLS}/pstack/skills/arena/SKILL.md && ls {SKILLS}/pstack"}), []),
        (_use("t1", "Bash", {"command": f"grep -n x {SKILLS}/pstack/skills/arena/SKILL.md | wc -l"}), []),
        (_use("t1", "Bash", {"command": f"sed -n 1,9p {SKILLS}/pstack/skills/arena/SKILL.md"}), ["pstack/skills/arena/SKILL.md"]),
        (_use("t1", "Bash", {"command": f"cd {SKILLS}/pstack/skills/unslop; head -n 3 ../arena/SKILL.md"}), ["pstack/skills/arena/SKILL.md"]),
        (_use("t1", "Bash", {"command": "cat pstack/skills/arena/SKILL.md"}), []),
        (_use("t1", "Bash", {"command": f"cat '{SKILLS}/pstack/skills/arena/SKILL.md"}), []),
        (_exec(f"/bin/zsh -lc 'cd {SKILLS}\ncat factory/factory-builder/SKILL.md > /tmp/out'"), ["factory/factory-builder/SKILL.md"]),
        (_exec(f"bash -lc 'cd $HOME && cat {SKILLS}/pstack/skills/*/SKILL.md'"), []),
        (_agy_tool_step("read_file", {"Path": f"{SKILLS}/pstack/skills/arena/SKILL.md"}), ["pstack/skills/arena/SKILL.md"]),
        (_agy_tool_step("default_api:read_file", {"file_path": f"{SKILLS}/pstack/skills/arena/SKILL.md"}), ["pstack/skills/arena/SKILL.md"]),
        (_agy_tool_step("view_file", {"AbsolutePath": f"{SKILLS}/pstack/skills/arena/SKILL.md"}), ["pstack/skills/arena/SKILL.md"]),
        (_agy_tool_step("view_file", {"path": f"{SKILLS}/pstack/skills/unslop/SKILL.md"}), ["pstack/skills/unslop/SKILL.md"]),
        (_agy_tool_step("read_file", {"Path": "/elsewhere/skills/pstack/skills/arena/SKILL.md"}), []),
        (_agy_tool_step("view_file", {"AbsolutePath": f"{SKILLS}/pstack/skills/arena/notes.md"}), []),
        (_agy_tool_step("view_file_outline", {"AbsolutePath": f"{SKILLS}/pstack/skills/arena/SKILL.md"}), []),
        (_agy_tool_step("write_to_file", {"TargetFile": f"{SKILLS}/pstack/skills/arena/SKILL.md"}), []),
        (_agy_tool_step("run_command", {"CommandLine": f"cat {SKILLS}/pstack/skills/arena/SKILL.md"}), ["pstack/skills/arena/SKILL.md"]),
        (_agy_tool_step("run_command", {"CommandLine": f"echo '# Arena' && cat {SKILLS}/pstack/skills/arena/SKILL.md"}), ["pstack/skills/arena/SKILL.md"]),
        (_agy_tool_step("run_command", {"CommandLine": f"sed -n 1,9p {SKILLS}/pstack/skills/unslop/SKILL.md"}), ["pstack/skills/unslop/SKILL.md"]),
        (_agy_tool_step("run_command", {"CommandLine": f"grep -n x {SKILLS}/pstack/skills/arena/SKILL.md"}), []),
    ],
    ids=[
        "read", "read-outside-root", "read-not-locked", "skill-tool", "skill-not-locked", "test-f-probe",
        "grep-is-no-read", "sed", "cd-base", "relative-without-cd", "unbalanced-quote",
        "codex-multi-line", "codex-glob",
        "gemini-read-file-path", "gemini-default-api-read-file", "gemini-view-file-absolute-path", "gemini-view-file-path",
        "gemini-outside-root", "gemini-not-locked", "gemini-view-file-outline", "gemini-write-to-file",
        "gemini-run-command-cat", "gemini-run-command-quoted-hash-and-cat", "gemini-run-command-sed", "gemini-run-command-grep",
    ],
)
def test_only_reads_of_locked_files_under_the_skills_tree_count(event: dict, expected: list[str]) -> None:
    harness = "gemini" if event.get("event") == "step_update" else "claude"
    summary = _feed(Summary(harness, Scrubber({}), skills=SkillReads(SKILLS, LOCKED)), event, _succeeded(event))
    assert json.loads(summary.row()["skill_reads"]) == expected


ARENA = f"{SKILLS}/pstack/skills/arena/SKILL.md"
UNSLOP = f"{SKILLS}/pstack/skills/unslop/SKILL.md"


@pytest.mark.parametrize(
    "harness, events, expected",
    [
        ("claude", [_use("t1", "Skill", {"skill": "pstack:unslop"})], []),
        ("claude", [_use("t1", "Skill", {"skill": "pstack:unslop"}), _result("t1", "disable-model-invocation", error=True)], []),
        ("claude", [_use("t1", "Read", {"file_path": ARENA}), _result("t1", "File does not exist.", error=True)], []),
        ("claude", [_use("t1", "Read", {"file_path": ARENA}), _result("t1", "EACCES", error=True)], []),
        (
            "claude",
            [_use("t1", "Bash", {"command": f"cat {ARENA}"}), _result("t1", f"Exit code 1\ncat: {ARENA}: No such file or directory", error=True)],
            [],
        ),
        (
            "claude",
            [_use("t1", "Bash", {"command": f"cat {ARENA}"}), _result("t1", f"Permission to use Bash with command cat {ARENA} has been denied.", error=True)],
            [],
        ),
        (
            "claude",
            [_use("t1", "Bash", {"command": f"cat {ARENA} /tmp/gone.md"}), _result("t1", "# Arena\ncat: /tmp/gone.md: No such file or directory", error=True)],
            ["pstack/skills/arena/SKILL.md"],
        ),
        (
            "claude",
            [
                _use("t1", "Bash", {"command": f"cd {SKILLS} && cat pstack/skills/arena/SKILL.md pstack/skills/unslop/SKILL.md"}),
                _result("t1", "# Arena\ncat: pstack/skills/unslop/SKILL.md: No such file or directory", error=True),
            ],
            ["pstack/skills/arena/SKILL.md"],
        ),
        ("claude", [_use("t1", "Read", {"file_path": ARENA}), _result("t2")], []),
        ("codex", [_exec(f"cat {ARENA}")], []),
        ("codex", [_exec(f"cat {ARENA}"), _exec_done(1)], []),
        ("codex", [_exec(f"cat {ARENA} /tmp/gone.md"), _exec_done(1, "# Arena\ncat: /tmp/gone.md: No such file or directory\n")], ["pstack/skills/arena/SKILL.md"]),
        (
            "claude",
            [
                _use("t1", "Read", {"file_path": ARENA}), _result("t1"),
                _use("t2", "Bash", {"command": f"cat {ARENA}"}), _result("t2", "Exit code 1", error=True),
            ],
            ["pstack/skills/arena/SKILL.md"],
        ),
        ("gemini", [_agy_tool_step("read_file", {"Path": ARENA})], []),
        (
            "gemini",
            [
                _agy_tool_step("read_file", {"Path": ARENA}),
                _agy_tool_done("read_file", {"Path": ARENA}, output="permission denied", error={"message": "EACCES"}),
            ],
            [],
        ),
        (
            "gemini",
            [
                _agy_tool_step("view_file", {"AbsolutePath": ARENA}),
                _agy_tool_done("view_file", {"AbsolutePath": ARENA}, state="ERROR", output="not found"),
            ],
            [],
        ),
        (
            "gemini",
            [
                _agy_tool_step("run_command", {"CommandLine": f"cat {ARENA}"}),
                _agy_tool_done("run_command", {"CommandLine": f"cat {ARENA}"}, error={"message": "Permission denied"}),
            ],
            [],
        ),
        (
            "gemini",
            [
                _agy_tool_step("run_command", {"CommandLine": f"cat {ARENA}"}),
                _agy_tool_done("run_command", {"CommandLine": f"cat {ARENA}"}, exit_code=1, output=""),
            ],
            [],
        ),
        (
            "gemini",
            [
                _agy_tool_step("run_command", {"CommandLine": f"cat {ARENA}"}),
                _agy_tool_done("run_command", {"CommandLine": f"cat {ARENA}"}, exitCode=1, output=""),
            ],
            [],
        ),
        (
            "gemini",
            [
                _agy_tool_step("run_command", {"CommandLine": f"cat {ARENA}"}),
                _agy_tool_done("run_command", {"CommandLine": f"cat {ARENA}"}, exit_code=True, output="# Arena\n"),
            ],
            ["pstack/skills/arena/SKILL.md"],
        ),
        (
            "gemini",
            [
                _agy_tool_step("run_command", {"CommandLine": f"cat {ARENA}"}),
                _agy_tool_done(
                    "run_command",
                    {"CommandLine": f"cat {ARENA}"},
                    output="Created At: 2026-12-02T00:00:00Z\nCompleted At: 2026-12-02T00:00:01Z\nCommand exited with code 1.\n\nNo output from the command.\n",
                ),
            ],
            [],
        ),
        (
            "gemini",
            [
                _agy_tool_step("run_command", {"CommandLine": f"cat {ARENA} /tmp/gone.md"}),
                _agy_tool_done(
                    "run_command",
                    {"CommandLine": f"cat {ARENA} /tmp/gone.md"},
                    output="Command exited with code 1.\n\nCommand output:\n# Arena\ncat: /tmp/gone.md: No such file or directory\n",
                ),
            ],
            ["pstack/skills/arena/SKILL.md"],
        ),
        (
            "gemini",
            [
                _agy_tool_step("run_command", {"CommandLine": f"cat {ARENA}"}),
                _agy_tool_done(
                    "run_command",
                    {"CommandLine": f"cat {ARENA}"},
                    output="Command exited with code 0.\n\nCommand output:\nCommand exited with code 1.\n",
                ),
            ],
            ["pstack/skills/arena/SKILL.md"],
        ),
        (
            "gemini",
            [
                _agy_tool_step("run_command", {"CommandLine": f"cat {ARENA}"}),
                _agy_tool_done("run_command", {"CommandLine": f"cat {ARENA}"}, state="DENIED", output="User denied execution."),
            ],
            [],
        ),
        (
            "gemini",
            [
                _agy_tool_step("run_command", {"CommandLine": f"cat {ARENA}; pytest"}),
                _agy_tool_done("run_command", {"CommandLine": f"cat {ARENA}; pytest"}, state="DENIED", output="User denied execution."),
            ],
            [],
        ),
        (
            "gemini",
            [
                _agy_tool_step("run_command", {"CommandLine": f"cat {ARENA}"}),
                _agy_tool_done("run_command", {"CommandLine": f"cat {ARENA}"}, error={"message": "denied"}, output="User denied execution."),
            ],
            [],
        ),
        (
            "gemini",
            [
                _agy_tool_step("run_command", {"CommandLine": f"cat {ARENA}"}),
                _agy_tool_done("run_command", {"CommandLine": f"cat {ARENA}"}, is_error=True, output="User denied execution."),
            ],
            [],
        ),
        (
            "gemini",
            [
                _agy_tool_step("run_command", {"CommandLine": f"cat {ARENA}"}),
                _agy_tool_done("run_command", {"CommandLine": f"cat {ARENA}"}, isError=True, output="User denied execution."),
            ],
            [],
        ),
        (
            "gemini",
            [
                _agy_tool_step("run_command", {"CommandLine": f"cat {ARENA}"}),
                _agy_tool_done("run_command", {"CommandLine": f"cat {ARENA}"}, exit_code=1, output="Permission denied"),
            ],
            [],
        ),
        (
            "gemini",
            [
                _agy_tool_step("run_command", {"CommandLine": f"cat {ARENA}"}),
                _agy_tool_done(
                    "run_command",
                    {"CommandLine": f"cat {ARENA}"},
                    output=(
                        "The tool's output was truncated (12000 chars).\n\n"
                        "Here is a preview of the first 200 chars:\n"
                        "Created At: 2026-12-02T00:00:00Z\nCompleted At: 2026-12-02T00:00:01Z\n"
                        "Command exited with code 1.\n\nNo output from the command.\n"
                    ),
                ),
            ],
            [],
        ),
        (
            "claude",
            [_use("t1", "Bash", {"command": f"cat {ARENA}"}), _result("t1", "User rejected tool use.", error=True)],
            [],
        ),
        (
            "claude",
            [_use("t1", "Bash", {"command": f"cat {ARENA} && cat {UNSLOP}"}), _result("t1", "User rejected tool use.", error=True)],
            [],
        ),
        (
            "claude",
            [_use("t1", "Bash", {"command": f"cat {ARENA}; cat {UNSLOP}"}), _result("t1", "User rejected tool use.", error=True)],
            [],
        ),
    ],
    ids=[
        "claude-no-result", "claude-skill-refused", "claude-read-failed", "claude-read-error-unnamed",
        "claude-bash-failed", "claude-bash-denied", "claude-bash-other-operand-failed", "claude-bash-relative-operand-failed",
        "claude-other-call-result", "codex-not-completed", "codex-failed", "codex-other-operand-failed", "earlier-success-kept",
        "gemini-active-only", "gemini-read-error-with-output", "gemini-view-error-state",
        "gemini-denied-command-no-output", "gemini-command-exit-code-1", "gemini-command-camel-exitCode-1",
        "gemini-command-bool-exit-code-ignored", "gemini-wrapper-exit-1-no-output",
        "gemini-wrapper-exit-1-partial-cat", "gemini-wrapper-exit-0-body-contains-exit-1",
        "gemini-denied-command-with-output", "gemini-denied-multi-step-with-output",
        "gemini-done-error-with-denial-output", "gemini-done-is-error-with-denial-output",
        "gemini-done-isError-with-denial-output", "gemini-exit-1-unrelated-output",
        "gemini-truncated-wrapper-exit-1-no-output",
        "claude-bash-rejected-single", "claude-bash-rejected-and-chain", "claude-bash-rejected-semicolon-chain",
    ],
)
def test_a_skill_file_counts_as_read_unless_its_call_failed_on_it(
    harness: str, events: list[dict], expected: list[str]
) -> None:
    summary = _feed(Summary(harness, Scrubber({}), skills=SkillReads(SKILLS, LOCKED)), *events)
    assert json.loads(summary.row()["skill_reads"]) == expected


def test_gemini_denied_run_command_marks_step_error_and_records_no_skill_reads() -> None:
    for command in (f"cat {ARENA}", f"cat {ARENA}; pytest"):
        summary = _feed(
            Summary("gemini", Scrubber({}), skills=SkillReads(SKILLS, LOCKED)),
            _agy_tool_step("run_command", {"CommandLine": command}),
            _agy_tool_done("run_command", {"CommandLine": command}, state="DENIED", output="User denied execution."),
        )
        assert [step["status"] for step in summary.steps] == ["error"]
        assert json.loads(summary.row()["skill_reads"]) == []


@pytest.mark.parametrize("harness", ["claude", "codex", "gemini"])
def test_relative_partial_read_after_valid_cd_keeps_printed_skill(tmp_path: Path, harness: str) -> None:
    root = tmp_path / "skills"
    router = root / "factory" / "factory-builder" / "SKILL.md"
    router.parent.mkdir(parents=True)
    router.write_text("# Factory builder\n", encoding="utf-8")
    command = f"cd {shlex.quote(str(root))} && cat factory/factory-builder/SKILL.md factory/missing.md"
    run = subprocess.run(["bash", "-c", command], capture_output=True, text=True, check=False)
    assert run.returncode == 1 and run.stdout == router.read_text(encoding="utf-8")
    if harness == "claude":
        events = [_use("t1", "Bash", {"command": command}), _result("t1", run.stdout + run.stderr, error=True)]
    elif harness == "gemini":
        wrapped = f"Command exited with code {run.returncode}.\n\nCommand output:\n{run.stdout}{run.stderr}"
        events = [
            _agy_tool_step("run_command", {"CommandLine": command}),
            _agy_tool_done("run_command", {"CommandLine": command}, output=wrapped),
        ]
    else:
        events = [_exec(command), _exec_done(run.returncode, run.stdout + run.stderr)]
    summary = _feed(Summary(harness, Scrubber({}), skills=SkillReads(str(root), LOCKED)), *events)
    assert json.loads(summary.row()["skill_reads"]) == ["factory/factory-builder/SKILL.md"]


@pytest.mark.parametrize("harness", ["claude", "codex", "gemini"])
def test_a_shell_read_that_fails_on_a_later_operand_keeps_the_file_it_printed(tmp_path: Path, harness: str) -> None:
    root = tmp_path / "skills"
    router = root / "factory" / "factory-builder" / "SKILL.md"
    router.parent.mkdir(parents=True)
    router.write_text("# Factory builder\n", encoding="utf-8")
    command = f"cat {shlex.quote(str(router))} {shlex.quote(str(tmp_path / 'missing.md'))}"
    run = subprocess.run(["bash", "-c", command], capture_output=True, text=True, check=False)
    assert run.returncode == 1 and run.stdout == router.read_text(encoding="utf-8")
    if harness == "claude":
        events = [_use("t1", "Bash", {"command": command}), _result("t1", run.stdout + run.stderr, error=True)]
    elif harness == "gemini":
        wrapped = (
            f"Created At: 2026-12-02T00:00:00Z\nCompleted At: 2026-12-02T00:00:01Z\n"
            f"Command exited with code {run.returncode}.\n\nCommand output:\n{run.stdout}{run.stderr}"
        )
        events = [
            _agy_tool_step("run_command", {"CommandLine": command}),
            _agy_tool_done("run_command", {"CommandLine": command}, output=wrapped),
        ]
    else:
        events = [_exec(command), _exec_done(run.returncode, run.stdout + run.stderr)]
    summary = _feed(Summary(harness, Scrubber({}), skills=SkillReads(str(root), LOCKED)), *events)
    assert json.loads(summary.row()["skill_reads"]) == ["factory/factory-builder/SKILL.md"]


BSD_SED = """sed() {
    local args=()
    while (($#)); do
        case $1 in
            -l|--line-length) [[ ${2:-} =~ ^[0-9]+$ ]] && shift ;;
            --line-length=*) ;;
            -nl|-nl[0-9]*) args+=(-n) ;;
            *) args+=("$1") ;;
        esac
        shift
    done
    command sed "${args[@]}"
}
"""


@pytest.mark.parametrize("harness", ["claude", "codex", "gemini"])
@pytest.mark.parametrize(
    "script, returncode, expected",
    [
        ("cat {missing} && cat {skill}", 1, []),
        ("cat {skill} && cat {missing}", 1, ["factory/factory-builder/SKILL.md"]),
        ("cat {skill}; cat {missing}", 1, ["factory/factory-builder/SKILL.md"]),
        ("cat {missing} || cat {skill}", 0, ["factory/factory-builder/SKILL.md"]),
        ("head -n 3 {guide} && cat {skill}; cat {missing}", 1, ["factory/factory-builder/SKILL.md"]),
        ("sed -n 3p {guide} && cat {skill}; cat {missing}", 1, ["factory/factory-builder/SKILL.md"]),
        ("head -n 3 {missing} && cat {skill}", 1, []),
        ("head -n 3 {missing} || cat {skill}", 0, ["factory/factory-builder/SKILL.md"]),
        ("sed -nl '1,3p' {skill}; cat {missing}", 1, ["factory/factory-builder/SKILL.md"]),
        ("sed -n -l '1,3p' {skill}; cat {missing}", 1, ["factory/factory-builder/SKILL.md"]),
        ("sed -n -l 80 '1,3p' {skill}; cat {missing}", 1, ["factory/factory-builder/SKILL.md"]),
        ("sed -nl80 '1,3p' {skill}; cat {missing}", 1, ["factory/factory-builder/SKILL.md"]),
        ("sed -n --line-length 80 '1,3p' {skill}; cat {missing}", 1, ["factory/factory-builder/SKILL.md"]),
        ("test -f {missing} || cat {skill}; cat {missing}", 1, ["factory/factory-builder/SKILL.md"]),
        ('bash -c "cat {missing} || cat {guide}" && cat {skill}; cat {missing}', 1, ["factory/factory-builder/SKILL.md"]),
        ('bash -c "cat {missing}; cat {guide}" && cat {skill}; cat {missing}', 1, ["factory/factory-builder/SKILL.md"]),
        ('bash -c "cat {guide} && cat {missing}" && cat {skill}', 1, []),
        ('bash -c "cat {missing};" && cat {skill}; cat {missing}', 1, []),
        ('bash -c "cat {missing}\n" && cat {skill}; cat {missing}', 1, []),
        ('bash -c "cat {missing}; # note" && cat {skill}; cat {missing}', 1, []),
        ("{{ cat {missing}; }} && cat {skill}; cat {missing}", 1, []),
        ("cd /nonexistent-directory && cat {skill}", 1, []),
        ("cd -P /nonexistent-directory && cat {skill}", 1, []),
        ('bash -c "cd /nonexistent-directory && cat {skill}"', 1, []),
        ('sh -c "cd /nonexistent-directory && cat {skill}"', (1, 2), []),
        ("cd /nonexistent-directory && cat {skill}; cat {missing}", 1, []),
        ("ls /nonexistent-dir && cat {skill}; cat {missing}", 1, []),
        ("nonexistent_cmd_xyz && cat {skill}", 127, []),
        ("nonexistent_cmd_xyz && cat {skill}; cat {missing}", 1, []),
        ("echo hi; test -f {missing} && cat {skill}", 1, []),
        ("echo hi; test -f {missing} && cat {skill} && cat {other}", 1, []),
        ("false && cat {skill}; cat {missing}", 1, []),
        ("true || cat {skill}; cat {missing}", 1, []),
        ("cat --bogus-flag {skill}", 1, []),
        ("cat --bogus-flag {skill}; cat {missing}", 1, []),
        ("cat {skill} < {missing}", 1, []),
        ("cat {skill} < {missing}; cat {missing}", 1, []),
        ("cat {skill} && (", 2, []),
        ("cat {skill}; cat --bogus-flag {missing}", 1, ["factory/factory-builder/SKILL.md"]),
        ("cat {skill} && cd /nonexistent-directory", 1, ["factory/factory-builder/SKILL.md"]),
        ("test -f {missing} && cat {skill}; cat {missing}", 1, []),
        ("test -f {guide} && cat {skill}; cat {missing}", 1, ["factory/factory-builder/SKILL.md"]),
        ("test -f {guide} || cat {skill}; cat {missing}", 1, []),
        ("echo hi; test -f {missing} && cat {skill}; cat {missing}", 1, []),
        ("cat {guide}; test -f {missing} && cat {skill}; cat {missing}", 1, []),
        ("bash -ec 'cat {skill}; cat {missing}; cat {guide}'", 1, ["factory/factory-builder/SKILL.md"]),
        ("bash -e -c 'cat {skill}; cat {missing}; cat {guide}'", 1, ["factory/factory-builder/SKILL.md"]),
        ("bash -ec 'cat {missing}; cat {skill}; cat {guide}'", 1, []),
        ("bash -ec 'cat {skill}; cat {missing}; cat {other}'", 1, ["factory/factory-builder/SKILL.md"]),
        ("set -e; cat {skill}; cat {missing}; cat {other}", 1, ["factory/factory-builder/SKILL.md"]),
        ("set -e; cat {missing}; cat {skill}", 1, []),
        ("cat {skill}; exit 1; cat {other}", 1, ["factory/factory-builder/SKILL.md"]),
        ("exit 1; cat {skill}", 1, []),
        ("bash -ec 'cat {missing} && cat {skill}; cat {other}; cat {missing}'", 1, ["pstack/skills/arena/SKILL.md"]),
        ("bash -ec 'cat {missing} || true; cat {skill}; cat {missing}'", 1, ["factory/factory-builder/SKILL.md"]),
        ("test -f {missing} && cat {skill}; cat {other}; cat {missing}", 1, ["pstack/skills/arena/SKILL.md"]),
        ("echo hi && cat {skill}; cat {missing}", 1, ["factory/factory-builder/SKILL.md"]),
        ("bash -ec 'echo hi; test -f {missing}; cat {skill}'", 1, []),
        ("test -f {skill} && cat {skill}; echo hi; cat {missing}", 1, ["factory/factory-builder/SKILL.md"]),
        ("echo hi; test -f {skill} && cat {skill}; cat {missing}", 1, ["factory/factory-builder/SKILL.md"]),
        ("test -f {missing} && cat {skill}; echo hi; cat {missing}", 1, []),
        ("test -f {missing} || cat {skill}; echo hi; cat {missing}", 1, ["factory/factory-builder/SKILL.md"]),
        ("test -f {guide} || cat {skill}; echo hi; cat {missing}", 1, []),
        ("cat {guide}; test -f {skill} && cat {skill}; cat {missing}", 1, ["factory/factory-builder/SKILL.md"]),
        ("test -f {skill} && cat {skill}; cat {other}; cat {missing}", 1, ["factory/factory-builder/SKILL.md", "pstack/skills/arena/SKILL.md"]),
        ("test -f {skill} && cat {skill}; test -f {missing} && cat {other}; cat {missing}", 1, ["factory/factory-builder/SKILL.md"]),
        ("test -f {skill} && cat {skill}; test -f {other} && cat {other}; cat {missing}", 1, ["factory/factory-builder/SKILL.md", "pstack/skills/arena/SKILL.md"]),
        ("pwd; test -f {skill} && cat {skill}; cat {missing}", 1, ["factory/factory-builder/SKILL.md"]),
        ("pwd; test -f {missing} && cat {skill}; cat {missing}", 1, []),
    ],
    ids=[
        "and-after-failure", "and-before-failure", "semicolon", "or-after-failure", "option-value-in-output",
        "sed-program-in-output", "head-failure", "or-after-head-failure", "bsd-sed-joined-l", "bsd-sed-spaced-l",
        "gnu-sed-spaced-l", "gnu-sed-joined-l", "gnu-sed-line-length", "or-after-failed-probe",
        "and-after-recovered-shell", "and-after-shell-recovered-by-semicolon", "and-after-failed-shell",
        "and-after-failed-shell-ending-in-semicolon", "and-after-failed-shell-ending-in-newline",
        "and-after-failed-shell-ending-in-comment", "and-after-failed-brace-group",
        "and-after-failed-cd", "and-after-failed-cd-flag", "bash-c-failed-cd", "sh-c-failed-cd",
        "and-after-failed-cd-then-missing", "and-after-failed-ls-then-missing",
        "and-after-missing-cmd", "and-after-missing-cmd-then-missing",
        "echo-then-failed-test-and-cat", "echo-then-failed-test-and-two-cats",
        "false-and-cat-then-missing", "true-or-cat-then-missing",
        "cat-bogus-flag", "cat-bogus-flag-then-missing",
        "cat-failed-stdin-redirect", "cat-failed-stdin-redirect-then-missing",
        "syntax-error-before-execution", "good-cat-then-bogus-flag-cat", "good-cat-then-failed-cd",
        "failed-test-and-cat-then-missing", "passed-test-and-cat-then-missing", "passed-test-or-cat-then-missing",
        "echo-then-failed-test-and-cat-then-missing", "guide-then-failed-test-and-cat-then-missing",
        "bash-ec-skill-then-missing-then-guide", "bash-e-c-skill-then-missing-then-guide",
        "bash-ec-missing-then-skill-then-guide", "bash-ec-skill-then-missing-then-other",
        "set-e-skill-then-missing-then-other", "set-e-missing-then-skill",
        "skill-then-exit-1-then-other", "exit-1-then-skill",
        "bash-ec-short-circuit-and-continues", "bash-ec-or-true-continues",
        "failed-test-and-skill-then-certain-other-then-missing",
        "echo-and-skill-then-missing",
        "bash-ec-echo-then-failed-test-then-skill",
        "passed-test-and-cat-then-echo-then-missing",
        "echo-then-passed-test-and-cat-then-missing",
        "failed-test-and-cat-then-echo-then-missing",
        "failed-test-or-cat-then-echo-then-missing",
        "passed-test-or-cat-then-echo-then-missing",
        "guide-then-passed-test-and-cat-then-missing",
        "passed-test-and-skill-then-certain-other-then-missing",
        "passed-test-and-skill-then-failed-test-and-other-then-missing",
        "passed-test-and-skill-then-passed-test-and-other-then-missing",
        "pwd-then-passed-test-and-cat-then-missing",
        "pwd-then-failed-test-and-cat-then-missing",
    ],
)
def test_a_shell_read_counts_only_if_its_place_in_the_chain_ran(
    tmp_path: Path, harness: str, script: str, returncode: int | tuple[int, ...], expected: list[str]
) -> None:
    root = tmp_path / "skills"
    router = root / "factory" / "factory-builder" / "SKILL.md"
    router.parent.mkdir(parents=True)
    router.write_text("# Factory builder\n", encoding="utf-8")
    other = root / "pstack" / "skills" / "arena" / "SKILL.md"
    other.parent.mkdir(parents=True)
    other.write_text("# Arena\n", encoding="utf-8")
    guide = tmp_path / "guide.md"
    guide.write_text("# Guide\n1. Read\n3. Run 3p\n", encoding="utf-8")
    command = script.format(
        skill=shlex.quote(str(router)),
        other=shlex.quote(str(other)),
        missing=shlex.quote(str(tmp_path / "missing.md")),
        guide=shlex.quote(str(guide)),
    )
    run = subprocess.run(["bash", "-c", BSD_SED + command], capture_output=True, text=True, check=False)
    allowed = (returncode,) if isinstance(returncode, int) else returncode
    assert run.returncode in allowed
    if harness == "claude":
        events = [_use("t1", "Bash", {"command": command}), _result("t1", run.stdout + run.stderr, error=run.returncode != 0)]
    elif harness == "gemini":
        combined = run.stdout + run.stderr
        body = f"Command output:\n{combined}" if combined else "No output from the command.\n"
        wrapped = f"Command exited with code {run.returncode}.\n\n{body}"
        events = [
            _agy_tool_step("run_command", {"CommandLine": command}),
            _agy_tool_done("run_command", {"CommandLine": command}, output=wrapped),
        ]
    else:
        events = [_exec(command), _exec_done(run.returncode, run.stdout + run.stderr)]
    summary = _feed(Summary(harness, Scrubber({}), skills=SkillReads(str(root), LOCKED)), *events)
    assert json.loads(summary.row()["skill_reads"]) == expected


@pytest.mark.parametrize("harness", ["claude", "codex", "gemini"])
@pytest.mark.parametrize(
    "command, output, expected",
    [
        (
            f"cat --bogus-flag {ARENA}; cat /tmp/gone.md",
            "cat: illegal option -- -\nusage: cat [-belnstuv] [file ...]\ncat: /tmp/gone.md: No such file or directory\n",
            [],
        ),
        (
            f"cat {ARENA}; cat --bogus-flag /tmp/gone.md",
            "# Arena\ncat: illegal option -- -\nusage: cat [-belnstuv] [file ...]\n",
            ["pstack/skills/arena/SKILL.md"],
        ),
        (
            f"cat --bogus-flag {ARENA}; cat /tmp/gone.md",
            "error: unexpected argument '--bogus-flag' found\n\nUsage: cat [OPTION]... [FILE]...\n\nFor more information, try '--help'.\ncat: /tmp/gone.md: No such file or directory\n",
            [],
        ),
        (
            f"cat {ARENA}; cat --bogus-flag /tmp/gone.md",
            "# Arena\nerror: unexpected argument '--bogus-flag' found\n\nUsage: cat [OPTION]... [FILE]...\n\nFor more information, try '--help'.\n",
            ["pstack/skills/arena/SKILL.md"],
        ),
        (
            f"cat -Z {ARENA}; cat /tmp/gone.md",
            "cat: illegal option -- Z\nusage: cat [-belnstuv] [file ...]\ncat: /tmp/gone.md: No such file or directory\n",
            [],
        ),
        (
            f"cat {ARENA}; cat -Z /tmp/gone.md",
            "# Arena\ncat: illegal option -- Z\nusage: cat [-belnstuv] [file ...]\n",
            ["pstack/skills/arena/SKILL.md"],
        ),
        (
            f"cat --bogus-flag {ARENA}",
            "error: unexpected argument '--bogus-flag' found\n\nUsage: cat [OPTION]... [FILE]...\n\nFor more information, try '--help'.\n",
            [],
        ),
        (
            f'sh -c "cd /nonexistent-directory && cat {ARENA}"',
            "sh: line 0: cd: /nonexistent-directory: No such file or directory\n",
            [],
        ),
        (
            f'sh -c "cd /nonexistent-directory && cat {ARENA}"',
            "sh: 1: cd: can't cd to /nonexistent-directory\n",
            [],
        ),
        (
            f"test -f /tmp/gone.md || cat {ARENA}; cat /tmp/gone.md",
            "name: factory-builder\ncat: /tmp/gone.md: No such file or directory\n",
            ["pstack/skills/arena/SKILL.md"],
        ),
        (
            f"cat {ARENA} /tmp/gone.md",
            "cat: note about reading skills\ncat: /tmp/gone.md: No such file or directory\n",
            ["pstack/skills/arena/SKILL.md"],
        ),
        (
            f"sed -n '1,3p' {ARENA}; cat /tmp/gone.md",
            "sed: use -n to suppress output\ncat: /tmp/gone.md: No such file or directory\n",
            ["pstack/skills/arena/SKILL.md"],
        ),
        (
            f"test -f {ARENA} && cat {ARENA}; echo hi; cat /tmp/gone.md",
            "unique skill contents\nhi\ncat: /tmp/gone.md: No such file or directory\n",
            ["pstack/skills/arena/SKILL.md"],
        ),
        (
            f"test -f /tmp/gone.md && cat {ARENA}; echo hi; cat /tmp/gone.md",
            "hi\ncat: /tmp/gone.md: No such file or directory\n",
            [],
        ),
    ],
    ids=[
        "bsd-bogus-flag-then-missing",
        "bsd-good-cat-then-bogus-flag",
        "uutils-bogus-flag-then-missing",
        "uutils-good-cat-then-bogus-flag",
        "bsd-short-flag-then-missing",
        "bsd-good-cat-then-short-flag",
        "uutils-bogus-flag-only",
        "macos-sh-exit-1-cd-stderr",
        "dash-sh-exit-2-cd-stderr",
        "yaml-frontmatter-is-content-not-diagnostic",
        "prose-with-verb-colon-is-not-option-error",
        "prose-with-verb-colon-and-flag-is-not-option-error",
        "synthetic-conditional-read-with-echo-residual",
        "synthetic-skipped-conditional-read-with-echo-only",
    ],
)
def test_shell_option_error_attribution_across_bsd_gnu_and_uutils(
    harness: str, command: str, output: str, expected: list[str]
) -> None:
    if harness == "claude":
        events = [_use("t1", "Bash", {"command": command}), _result("t1", output, error=True)]
    elif harness == "gemini":
        wrapped = f"Command exited with code 1.\n\nCommand output:\n{output}"
        events = [
            _agy_tool_step("run_command", {"CommandLine": command}),
            _agy_tool_done("run_command", {"CommandLine": command}, output=wrapped),
        ]
    else:
        events = [_exec(command), _exec_done(1, output)]
    summary = _feed(Summary(harness, Scrubber({}), skills=SkillReads(SKILLS, LOCKED)), *events)
    assert json.loads(summary.row()["skill_reads"]) == expected


def test_gemini_conditional_read_with_echo_and_later_failure_counts_actual_read(tmp_path: Path) -> None:
    root = tmp_path / "skills"
    skill = root / "factory" / "factory-builder" / "SKILL.md"
    skill.parent.mkdir(parents=True)
    skill.write_text("unique skill contents\n", encoding="utf-8")
    missing = tmp_path / "missing.md"
    q_skill, q_missing = shlex.quote(str(skill)), shlex.quote(str(missing))
    command = f"test -f {q_skill} && cat {q_skill}; echo hi; cat {q_missing}"
    run = subprocess.run(["bash", "-c", command], capture_output=True, text=True, check=False)
    assert run.returncode == 1
    assert run.stdout == "unique skill contents\nhi\n"
    assert str(missing) in run.stderr
    wrapped = f"Command exited with code {run.returncode}.\n\nCommand output:\n{run.stdout}{run.stderr}"
    summary = _feed(
        Summary("gemini", Scrubber({}), skills=SkillReads(str(root), LOCKED)),
        _agy_tool_step("run_command", {"CommandLine": command}),
        _agy_tool_done("run_command", {"CommandLine": command}, output=wrapped),
    )
    assert json.loads(summary.row()["skill_reads"]) == ["factory/factory-builder/SKILL.md"]

    skill.write_text("hi\n", encoding="utf-8")
    for sibling, expected in (
        (f"echo hi; test -f {q_missing} && cat {q_skill}; cat {q_missing}", []),
        (f"echo hi; test -f {q_skill} && cat {q_skill}; cat {q_missing}", ["factory/factory-builder/SKILL.md"]),
    ):
        sibling_run = subprocess.run(["bash", "-c", sibling], capture_output=True, text=True, check=False)
        assert sibling_run.returncode == 1
        sibling_wrapped = (
            f"Command exited with code {sibling_run.returncode}.\n\n"
            f"Command output:\n{sibling_run.stdout}{sibling_run.stderr}"
        )
        sibling_summary = _feed(
            Summary("gemini", Scrubber({}), skills=SkillReads(str(root), LOCKED)),
            _agy_tool_step("run_command", {"CommandLine": sibling}),
            _agy_tool_done("run_command", {"CommandLine": sibling}, output=sibling_wrapped),
        )
        assert json.loads(sibling_summary.row()["skill_reads"]) == expected


def test_bsd_sed_fixture_strips_gnu_line_length_options(tmp_path: Path) -> None:
    real_sed = shutil.which("sed")
    assert real_sed is not None
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    fake_sed = fake_bin / "sed"
    fake_sed.write_text(
        "#!/bin/sh\n"
        "for arg in \"$@\"; do\n"
        "  case \"$arg\" in\n"
        "    -nl80|--line-length|--line-length=*) echo \"sed: illegal option $arg\" >&2; exit 1 ;;\n"
        "  esac\n"
        "done\n"
        f"exec {shlex.quote(real_sed)} \"$@\"\n",
        encoding="utf-8",
    )
    fake_sed.chmod(0o755)
    sample = tmp_path / "sample.md"
    sample.write_text("# Sample\n", encoding="utf-8")
    env = {**os.environ, "PATH": f"{fake_bin}:{os.environ.get('PATH', '')}"}
    for invocation in (
        f"sed -nl '1,3p' {shlex.quote(str(sample))}",
        f"sed -n -l '1,3p' {shlex.quote(str(sample))}",
        f"sed -n -l 80 '1,3p' {shlex.quote(str(sample))}",
        f"sed -nl80 '1,3p' {shlex.quote(str(sample))}",
        f"sed -n --line-length 80 '1,3p' {shlex.quote(str(sample))}",
        f"sed -n --line-length=80 '1,3p' {shlex.quote(str(sample))}",
    ):
        run = subprocess.run(["bash", "-c", BSD_SED + invocation], capture_output=True, text=True, env=env, check=False)
        assert run.returncode == 0, f"{invocation}: {run.stderr}"
        assert run.stdout == "# Sample\n"


def test_a_refused_skill_tool_call_records_no_read(tmp_path: Path) -> None:
    skills = SkillReads("/tmp/skill-probe/skills", frozenset({"pstack/skills/poteto-mode/SKILL.md"}))
    session, db, _, _ = _session(tmp_path, skills=skills)
    lines = (ROOT / "tests" / "fixtures" / "skill_probe" / "claude_skill_refused.jsonl").read_text(encoding="utf-8")
    session.consume(io.BytesIO(lines.encode()))
    session.finish(0)
    assert json.loads(_row(db)["skill_reads"]) == []


def test_skill_reads_are_null_without_a_tree_and_empty_when_nothing_was_read(tmp_path: Path, monkeypatch) -> None:
    db = tmp_path / "orch.db"
    with sqlite3.connect(db) as connection:
        connection.execute(OLD_DDL)
    messages: list[str] = []
    kwargs = dict(
        connect=lambda: sqlite3.connect(db),
        database=db,
        bot="claude-bot",
        repo="acme/widgets",
        command=["claude", "-p"],
        log=messages.append,
        environ={"ORCH_TELEMETRY": "counters", "ORCH_JOB_STATE_DIR": str(tmp_path / "state")},
        stdout=io.BytesIO(),
    )
    read = [_use("t1", "Read", {"file_path": f"{SKILLS}/pstack/skills/poteto-mode/SKILL.md"}), _result("t1")]
    for job, root, events in (("none", None, read), ("tree", SKILLS, read), ("nothing", SKILLS, [{"type": "turn.started"}])):
        session = start_session(job_id=job, skills_root=root, **kwargs)
        session.consume(io.BytesIO("".join(json.dumps(event) + "\n" for event in events).encode()))
        session.finish(0)
    monkeypatch.setattr(telemetry, "FACTORY_CHECKOUT", tmp_path)
    session = start_session(job_id="no-lock", skills_root=SKILLS, **kwargs)
    session.finish(0)
    assert _row(db, "none")["skill_reads"] is None
    assert _row(db, "tree")["skill_reads"] == '["pstack/skills/poteto-mode/SKILL.md"]'
    assert _row(db, "nothing")["skill_reads"] == "[]"
    assert _row(db, "no-lock")["skill_reads"] is None
    assert [line for line in messages if "skill" in line] == [
        "telemetry: skill reads not recorded (skills.lock: FileNotFoundError)"
    ]


SLOT_RUN = "bin/suite-slot python -m pytest -q"


def _slot_output(seconds: int) -> str:
    return f"ORCH-SUITE-SLOT: waited {seconds}s, running\n...\n12 passed in 3.0s\n"


@pytest.mark.parametrize(
    "harness, events, expected",
    [
        ("claude", [_use("t1", "Bash", {"command": SLOT_RUN}), _result("t1", _slot_output(12))], 12),
        ("codex", [_exec(SLOT_RUN), _exec_done(0, _slot_output(12))], 12),
        (
            "claude",
            [
                _use("t1", "Bash", {"command": SLOT_RUN}), _result("t1", _slot_output(12)),
                _use("t2", "Bash", {"command": SLOT_RUN}), _result("t2", _slot_output(30)),
            ],
            42,
        ),
        ("claude", [_use("t1", "Bash", {"command": "python -m pytest -q"}), _result("t1", _slot_output(12))], None),
        ("claude", [_use("t1", "Bash", {"command": SLOT_RUN})], None),
        ("claude", [_use("t1", "Bash", {"command": "ls"}), _result("t1", "a\nb\n")], None),
    ],
    ids=["claude", "codex", "two-calls-sum", "no-helper", "unfinished", "no-shell-output"],
)
def test_suite_wait_seconds_sums_the_helper_s_reported_waits(harness: str, events: list[dict], expected) -> None:
    assert _feed(Summary(harness, Scrubber({})), *events).row()["suite_wait_seconds"] == expected


def test_suite_wait_seconds_reaches_the_table_and_stays_null_without_the_helper(tmp_path: Path) -> None:
    for job, events in (
        ("waited", [_use("t1", "Bash", {"command": SLOT_RUN}), _result("t1", _slot_output(37))]),
        ("plain", [_use("t1", "Bash", {"command": "ls"}), _result("t1", "a\n")]),
    ):
        session, db, _, messages = _session(tmp_path)
        session.job_id = job
        session.consume(io.BytesIO("".join(json.dumps(event) + "\n" for event in events).encode()))
        session.finish(0)
        assert messages == []
    assert _row(db, "waited")["suite_wait_seconds"] == 37
    assert _row(db, "plain")["suite_wait_seconds"] is None


def _replay(tmp_path: Path) -> list[dict]:
    path = tmp_path / "state" / "stream.jsonl"
    backup = path.with_suffix(".jsonl.1")
    files = [backup, path] if backup.exists() else [path]
    return [json.loads(line) for file in files for line in file.read_text().splitlines()]


def _assistant(text: str, *, delta: bool = False) -> dict:
    return {"type": "assistant", "delta": delta, "message": {"content": [{"type": "text", "text": text}]}}


@pytest.mark.parametrize(("harness", "fixture"), [
    ("claude", "claude_stream.jsonl"),
    ("codex", "codex_exec.jsonl"),
    ("gemini", "agy_stream.jsonl"),
])
def test_replay_normalizes_harness_events(tmp_path: Path, harness: str, fixture: str) -> None:
    session, db, _, _ = _session(tmp_path, harness=harness)
    session.consume(io.BytesIO(("\n".join(fixture_lines(fixture)) + "\n").encode()))
    session.finish(0)
    events = _replay(tmp_path)
    assert {event["kind"] for event in events} >= {"assistant", "tool_start", "tool_end"}
    assert [event["seq"] for event in events] == list(range(1, len(events) + 1))
    assert [event["ts"] for event in events] == sorted(event["ts"] for event in events)
    starts = [event["call_id"] for event in events if event["kind"] == "tool_start"]
    ends = [event["call_id"] for event in events if event["kind"] == "tool_end"]
    assert starts and all(isinstance(cid, str) and cid for cid in starts)
    assert sorted(starts) == sorted(ends)
    assert _row(db)["replay_dir"] == str(tmp_path / "state")
    assert stat.S_IMODE((tmp_path / "state" / "stream.jsonl").stat().st_mode) == 0o600
    no_secret(events)


def test_replay_scrubs_whole_text_before_clipping_and_never_copies_unlisted_fields(tmp_path: Path) -> None:
    secret = "hidden-private-credential"
    session, db, _, _ = _session(tmp_path, harness="cursor", environ={"API_KEY": secret})
    stream = _stream(
        _assistant("visible " + secret[:10], delta=True),
        {"type": "system", "subtype": "unrelated"},
        _assistant(secret[10:] + " joined", delta=True),
        {"type": "user", "message": {"content": "USER_PROMPT"}},
        _assistant("é" * 2050 + secret),
        _assistant("x" * (telemetry.SCRUB_LIMIT + 1) + secret),
        {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": f"call-{secret}",
            "name": "Agent", "extra": "UNLISTED_TOOL_FIELD", "input": {"description": "agent " + secret, "prompt": "AGENT_PROMPT",
            "subagent_type": "worker", "run_in_background": False}}]}},
        {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": f"call-{secret}",
            "content": "output " + secret + " " + GH_TOKEN}]}},
        {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "plan", "name": "TodoWrite",
            "input": {"todos": [{"content": "task " + secret, "status": "pending"}]}}]}},
        {"type": "result", "subtype": "error_during_execution", "result": "RAW_ERROR_DETAIL"},
    )
    session.consume(io.BytesIO(stream))
    session.finish(1)
    events = _replay(tmp_path)
    assert {event["kind"] for event in events} == {"assistant", "tool_start", "tool_end", "plan", "subagent", "error"}
    assistant = [event["text"] for event in events if event["kind"] == "assistant"]
    assert assistant[0] == "visible [redacted-env] joined"
    assert assistant[1] == "é" * 2050 + "[redacted-env]"
    assert assistant[2] == "x" * (telemetry.SCRUB_LIMIT + 1) + "[redacted-env]"
    output = next(event["output_preview"] for event in events if event["kind"] == "tool_end")
    assert output.startswith("output [redacted-env]")
    agent_start = next(event for event in events if event["kind"] == "tool_start" and event["title"] == "Agent")
    agent_end = next(event for event in events if event["kind"] == "tool_end" and event["title"] == "Agent")
    assert agent_start["call_id"] == agent_end["call_id"] == "call-[redacted-env]"
    plan_start = next(event for event in events if event["kind"] == "tool_start" and event["title"] == "TodoWrite")
    assert plan_start["call_id"] == "plan"
    assert all("call_id" not in event for event in events if event["kind"] == "error")
    serialized = json.dumps(events)
    for private in (secret, secret[:10], secret[10:], GH_TOKEN, "USER_PROMPT", "AGENT_PROMPT", "UNLISTED_TOOL_FIELD", "RAW_ERROR_DETAIL"):
        assert private not in serialized
    assert "task [redacted-env]" in serialized
    assert "agent [redacted-env]" in serialized
    assert secret.encode() in (tmp_path / "state" / "events.jsonl").read_bytes()
    assert secret not in json.dumps(_row(db))


@pytest.mark.parametrize(
    ("harness", "stream_events", "expected_title"),
    [
        (
            "claude",
            [
                _use("c-1", "Bash", {"command": "echo first"}),
                _use("c-2", "Bash", {"command": "echo second"}),
                _result("c-2", "second-out"),
                _result("c-1", "first-out"),
            ],
            "command",
        ),
        (
            "codex",
            [
                {"type": "item.started", "item": {"id": "cx-1", "type": "command_execution", "command": "echo first"}},
                {"type": "item.started", "item": {"id": "cx-2", "type": "command_execution", "command": "echo second"}},
                {"type": "item.completed", "item": {"id": "cx-2", "type": "command_execution", "exit_code": 0, "status": "completed", "aggregated_output": "second-out"}},
                {"type": "item.completed", "item": {"id": "cx-1", "type": "command_execution", "exit_code": 0, "status": "completed", "aggregated_output": "first-out"}},
            ],
            "command",
        ),
        (
            "cursor",
            [
                {"type": "tool_call", "subtype": "started", "call_id": "cur-1", "tool_call": {"shellToolCall": {"args": {"command": "echo first"}}}},
                {"type": "tool_call", "subtype": "started", "call_id": "cur-2", "tool_call": {"shellToolCall": {"args": {"command": "echo second"}}}},
                {"type": "tool_call", "subtype": "completed", "call_id": "cur-2", "tool_call": {"shellToolCall": {"result": {"success": {"stdout": "second-out", "exitCode": 0}}}}},
                {"type": "tool_call", "subtype": "completed", "call_id": "cur-1", "tool_call": {"shellToolCall": {"result": {"success": {"stdout": "first-out", "exitCode": 0}}}}},
            ],
            "command",
        ),
        (
            "gemini",
            [
                _agy_tool_step("run_command", {"CommandLine": "echo first"}, step_index=1),
                _agy_tool_step("run_command", {"CommandLine": "echo second"}, step_index=2),
                _agy_tool_done("run_command", {"CommandLine": "echo second"}, step_index=2, output="second-out"),
                _agy_tool_done("run_command", {"CommandLine": "echo first"}, step_index=1, output="first-out"),
            ],
            "command",
        ),
    ],
    ids=["claude", "codex", "cursor", "gemini"],
)
def test_replay_call_id_pairs_concurrent_same_title_calls_across_harnesses(
    tmp_path: Path, harness: str, stream_events: list[dict], expected_title: str,
) -> None:
    session, db, _, messages = _session(tmp_path, harness=harness)
    session.consume(io.BytesIO(_stream(*stream_events)))
    session.finish(0)
    assert messages == []
    events = _replay(tmp_path)
    starts = [event for event in events if event["kind"] == "tool_start"]
    ends = [event for event in events if event["kind"] == "tool_end"]
    assert len(starts) == len(ends) == 2
    assert all(event["title"] == expected_title for event in starts + ends)
    assert all(isinstance(event["call_id"], str) and event["call_id"] for event in starts + ends)
    assert starts[0]["call_id"] != starts[1]["call_id"]
    assert ends[0]["call_id"] == starts[1]["call_id"] and ends[0]["output_preview"] == "second-out"
    assert ends[1]["call_id"] == starts[0]["call_id"] and ends[1]["output_preview"] == "first-out"
    assert set(starts[0]) == {"seq", "ts", "kind", "title", "status", "call_id", "detail"}
    assert set(ends[0]) == {"seq", "ts", "kind", "title", "status", "output_preview", "call_id", "detail"}
    expected_detail = "echo" if expected_title == "command" else None
    assert all(event["detail"] == expected_detail for event in starts + ends)
    steps = json.loads(_row(db)["steps"])
    assert len(steps) == 2
    assert all(set(step) == {"at", "kind", "status", "label"} and step["label"] == expected_title for step in steps)


def test_replay_call_id_uses_stable_generated_fallback_when_absent(tmp_path: Path) -> None:
    for name, harness, stream_events, expect_end in (
        (
            "claude",
            "claude",
            [{"type": "assistant", "message": {"content": [
                {"type": "tool_use", "name": "Read", "input": {"file_path": "a.py"}},
                {"type": "tool_use", "id": "", "name": "Read", "input": {"file_path": "b.py"}},
            ]}}],
            False,
        ),
        (
            "codex",
            "codex",
            [{"type": "item.completed", "item": {"type": "file_change", "changes": [{"path": "a.py"}], "status": "completed"}}],
            True,
        ),
        (
            "cursor",
            "cursor",
            [{"type": "tool_call", "subtype": "completed", "tool_call": {"updateTodosToolCall": {
                "args": {"todos": [{"id": "1", "content": "Ship", "status": "completed"}]},
                "result": {"success": {}},
            }}}],
            True,
        ),
        (
            "gemini",
            "gemini",
            [{"event": "step_update", "step_update": {
                "state": "DONE", "step_type": "tool", "tool_name": "read_file",
                "tool_info": {"name": "read_file", "parameters": {"Path": "a.py"}, "output": "ok"},
            }}],
            True,
        ),
    ):
        case_dir = tmp_path / name
        case_dir.mkdir()
        session, _, _, _ = _session(case_dir, harness=harness)
        session.consume(io.BytesIO(_stream(*stream_events)))
        session.finish(0)
        events = _replay(case_dir)
        starts = [event for event in events if event["kind"] == "tool_start"]
        ends = [event for event in events if event["kind"] == "tool_end"]
        assert starts and all(isinstance(event["call_id"], str) and event["call_id"] for event in starts)
        assert len({event["call_id"] for event in starts}) == len(starts)
        if expect_end:
            assert len(starts) == len(ends) == 1
            assert ends[0]["call_id"] == starts[0]["call_id"]


def test_replay_call_id_scrubs_secrets_paths_and_collisions_and_keeps_blind_pairs(tmp_path: Path) -> None:
    scrub_dir = tmp_path / "scrub"
    scrub_dir.mkdir()
    session, db, _, _ = _session(
        scrub_dir,
        harness="claude",
        environ={"API_KEY": ENV_SECRET, "OTHER_KEY": "other-secret-value"},
    )
    uuid_a = "550e8400-e29b-41d4-a716-446655440001"
    uuid_b = "550e8400-e29b-41d4-a716-446655440002"
    raw_ids = [
        f"call-{ENV_SECRET}",
        "call-other-secret-value",
        ENV_SECRET,
        f"tok-{GH_TOKEN}",
        "/Users/alice/private/call",
        uuid_a,
        uuid_b,
    ]
    stream = _stream(
        *[_use(raw_id, "Read", {"file_path": f"f{idx}.py"}) for idx, raw_id in enumerate(raw_ids)],
        *[_result(raw_id, f"out-{idx}") for idx, raw_id in reversed(list(enumerate(raw_ids)))],
    )
    session.consume(io.BytesIO(stream))
    session.finish(0)
    events = _replay(scrub_dir)
    starts = [event for event in events if event["kind"] == "tool_start"]
    ends = [event for event in events if event["kind"] == "tool_end"]
    assert len(starts) == len(ends) == len(raw_ids)
    start_ids = [event["call_id"] for event in starts]
    assert len(set(start_ids)) == len(raw_ids)
    assert [event["call_id"] for event in ends] == list(reversed(start_ids))
    serialized = json.dumps(events)
    for secret in (ENV_SECRET, "other-secret-value", GH_TOKEN, "/Users/alice/private/call", uuid_a, uuid_b):
        assert secret not in serialized
    assert all(cid != telemetry.HIDDEN and cid != "[redacted]" and cid != "[path]" for cid in start_ids)
    steps = json.loads(_row(db)["steps"])
    assert all(set(step) == {"at", "kind", "status", "label"} and step["label"] == "Read" for step in steps)

    blind_dir = tmp_path / "blind"
    blind_dir.mkdir()
    blind, blind_db, _, _ = _session(blind_dir, harness="claude", worker_env=True)
    blind.consume(io.BytesIO(
        _stream(
            _use(f"raw-blind-1-{WORKER_SECRET}", "Bash", {"command": "echo 1"}),
            _use("raw-blind-2-plain", "Bash", {"command": "echo 2"}),
        )
        + _report({"DEPLOY_PASSWORD": WORKER_SECRET})
        + _stream(
            _use("post-env-call", "Bash", {"command": "echo 3"}),
            _result("raw-blind-2-plain", "done-2"),
            _result("post-env-call", "done-3"),
            _result(f"raw-blind-1-{WORKER_SECRET}", "done-1"),
        )
    ))
    blind.finish(0)
    blind_events = _replay(blind_dir)
    blind_starts = [event for event in blind_events if event["kind"] == "tool_start"]
    blind_ends = [event for event in blind_events if event["kind"] == "tool_end"]
    assert len(blind_starts) == len(blind_ends) == 3
    blind_id_1, blind_id_2, post_id = [event["call_id"] for event in blind_starts]
    assert blind_id_1 != blind_id_2
    assert post_id == "post-env-call"
    assert [(event["call_id"], event["output_preview"]) for event in blind_ends] == [
        (blind_id_2, "done-2"),
        ("post-env-call", "done-3"),
        (blind_id_1, "done-1"),
    ]
    blind_serialized = json.dumps(blind_events)
    for leaked in (WORKER_SECRET, "raw-blind-1", "raw-blind-2", "plain"):
        assert leaked not in blind_serialized
    blind_steps = json.loads(_row(blind_db)["steps"])
    assert all(set(step) == {"at", "kind", "status", "label"} and step["label"] == "command" for step in blind_steps)


@pytest.mark.parametrize("harness", ["claude", "codex", "cursor", "gemini"])
def test_replay_adoption_preserves_call_id_and_scrubbing_across_env_change(
    tmp_path: Path, harness: str,
) -> None:
    secret_a = "alpha-adopt-secret"
    secret_b = "beta-adopt-secret"
    secret_c = "gamma-adopt-secret"
    id_1 = f"call-{secret_a}"
    id_2 = secret_a
    id_3 = f"call-{secret_b}"
    id_4 = f"post-{secret_a}-{secret_b}-{secret_c}"

    def start_event(raw_id: str) -> dict:
        if harness == "claude":
            return _use(raw_id, "Bash", {"command": "echo hi"})
        if harness == "codex":
            return {"type": "item.started", "item": {"id": raw_id, "type": "command_execution", "command": "echo hi"}}
        if harness == "cursor":
            return {
                "type": "tool_call", "subtype": "started", "call_id": raw_id,
                "tool_call": {"shellToolCall": {"args": {"command": "echo hi"}}},
            }
        return _agy_tool_step("run_command", {"CommandLine": "echo hi"}, step_index=raw_id)

    def end_event(raw_id: str, output: str) -> dict:
        if harness == "claude":
            return _result(raw_id, output)
        if harness == "codex":
            return {
                "type": "item.completed",
                "item": {
                    "id": raw_id, "type": "command_execution", "exit_code": 0,
                    "status": "completed", "aggregated_output": output,
                },
            }
        if harness == "cursor":
            return {
                "type": "tool_call", "subtype": "completed", "call_id": raw_id,
                "tool_call": {"shellToolCall": {"result": {"success": {"stdout": output, "exitCode": 0}}}},
            }
        return _agy_tool_done("run_command", {"CommandLine": "echo hi"}, step_index=raw_id, output=output)

    starts_before = [start_event(id_1), start_event(id_2), start_event(id_3)]
    first, db, _, first_msgs = _session(
        tmp_path,
        harness=harness,
        environ={"API_KEY": secret_a, "OTHER_KEY": secret_b},
        observe_only=True,
        defer_replay_truncate=True,
    )
    first.consume(io.BytesIO(_stream(*starts_before)))
    first.flush()
    assert first.raw_log is not None
    assert first.replay is not None
    first.raw_log.close()
    first.replay.close()
    assert first_msgs == []

    stream_path = tmp_path / "state" / "stream.jsonl"
    prior_lines = stream_path.read_text(encoding="utf-8").splitlines()
    assert len(prior_lines) == 3
    prior_events = [json.loads(line) for line in prior_lines]
    prior_ids = [event["call_id"] for event in prior_events]
    assert len(set(prior_ids)) == 3
    assert all(secret not in stream_path.read_text(encoding="utf-8") for secret in (secret_a, secret_b))

    adopted, _, _, adopted_msgs = _session(
        tmp_path,
        harness=harness,
        environ={"API_KEY": secret_c},
        observe_only=True,
        defer_replay_truncate=True,
    )
    after_events = [
        *starts_before,
        end_event(id_3, f"done-3 {secret_b}"),
        end_event(id_2, f"done-2 {secret_a}"),
        end_event(id_1, f"done-1 {secret_a} {secret_b}"),
        start_event(id_4),
        end_event(id_4, f"done-4 {secret_a} {secret_b} {secret_c}"),
    ]
    adopted.consume(io.BytesIO(_stream(*after_events)))
    adopted.finish(0)
    assert adopted_msgs == []

    replay_text = stream_path.read_text(encoding="utf-8")
    assert replay_text.splitlines()[:3] == prior_lines
    events = _replay(tmp_path)
    starts = [event for event in events if event["kind"] == "tool_start"]
    ends = [event for event in events if event["kind"] == "tool_end"]
    assert len(starts) == len(ends) == 4
    assert [event["call_id"] for event in starts[:3]] == prior_ids
    assert [event["call_id"] for event in ends[:3]] == list(reversed(prior_ids))
    assert ends[3]["call_id"] == starts[3]["call_id"]
    for secret in (secret_a, secret_b, secret_c):
        assert secret not in replay_text
        assert secret not in json.dumps(_row(db))


def test_replay_adoption_preserves_rotated_blind_and_closed_call_id_state(tmp_path: Path) -> None:
    secret_a = "rotated-adopt-secret"
    secret_b = "fresh-adopt-secret"

    # Rotated open call: tool_start sits in stream.jsonl.1 while stream.jsonl holds later records.
    rot_dir = tmp_path / "rotated"
    rot_dir.mkdir()
    first, _, _, _ = _session(
        rot_dir,
        harness="claude",
        max_bytes=260,
        environ={"API_KEY": secret_a},
        observe_only=True,
        defer_replay_truncate=True,
    )
    rot_prefix = [
        _use(f"rot-{secret_a}", "Read", {"file_path": "a.py"}),
        _assistant("padding " * 20),
    ]
    first.consume(io.BytesIO(_stream(*rot_prefix)))
    first.flush()
    assert first.raw_log is not None and first.replay is not None
    first.raw_log.close()
    first.replay.close()
    assert (rot_dir / "state" / "stream.jsonl.1").exists()
    prior_start = next(event for event in _replay(rot_dir) if event["kind"] == "tool_start")

    adopted, _, _, _ = _session(
        rot_dir,
        harness="claude",
        max_bytes=260,
        environ={"API_KEY": secret_b},
        observe_only=True,
        defer_replay_truncate=True,
    )
    adopted.consume(io.BytesIO(_stream(*rot_prefix, _result(f"rot-{secret_a}", f"out {secret_a}"))))
    adopted.finish(0)
    rot_events = _replay(rot_dir)
    rot_end = next(event for event in rot_events if event["kind"] == "tool_end")
    assert rot_end["call_id"] == prior_start["call_id"] == "rot-[redacted-env]"
    assert secret_a not in json.dumps(rot_events)

    # Open call whose tool_start rotated out before stream.jsonl.1 still scrubs when a later record teaches the secret.
    evicted_dir = tmp_path / "evicted"
    evicted_dir.mkdir()
    evicted_first, _, _, _ = _session(
        evicted_dir,
        harness="claude",
        max_bytes=240,
        environ={"API_KEY": secret_a},
        observe_only=True,
        defer_replay_truncate=True,
    )
    evicted_prefix = [
        _use(f"evict-{secret_a}", "Read", {"file_path": "a.py"}),
        _assistant("filler " * 24),
        _assistant(f"learned {secret_a} " + "tail " * 24),
    ]
    evicted_first.consume(io.BytesIO(_stream(*evicted_prefix)))
    evicted_first.flush()
    assert evicted_first.raw_log is not None and evicted_first.replay is not None
    evicted_first.raw_log.close()
    evicted_first.replay.close()
    assert all(event["kind"] != "tool_start" for event in _replay(evicted_dir))

    evicted_adopted, _, _, _ = _session(
        evicted_dir,
        harness="claude",
        max_bytes=240,
        environ={"API_KEY": secret_b},
        observe_only=True,
        defer_replay_truncate=True,
    )
    evicted_adopted.consume(io.BytesIO(_stream(*evicted_prefix, _result(f"evict-{secret_a}", f"out {secret_a}"))))
    evicted_adopted.finish(0)
    evicted_events = _replay(evicted_dir)
    evicted_end = next(event for event in evicted_events if event["kind"] == "tool_end")
    assert evicted_end["call_id"] == "evict-[redacted-env]"
    assert secret_a not in json.dumps(evicted_events)

    # Blind-started open call adopted by a non-blind session preserves its opaque fallback call_id.
    blind_dir = tmp_path / "blind_adopt"
    blind_dir.mkdir()
    blind_first, _, _, _ = _session(
        blind_dir, harness="claude", worker_env=True, observe_only=True, defer_replay_truncate=True,
    )
    blind_start_ev = _use("tu_blind_open_1", "Bash", {"command": "echo 1"})
    blind_first.consume(io.BytesIO(_stream(blind_start_ev)))
    blind_first.flush()
    assert blind_first.raw_log is not None and blind_first.replay is not None
    blind_first.raw_log.close()
    blind_first.replay.close()
    blind_prior = _replay(blind_dir)[0]
    assert blind_prior["call_id"] == "call-1"

    blind_adopted, _, _, _ = _session(
        blind_dir, harness="claude", environ={}, observe_only=True, defer_replay_truncate=True,
    )
    blind_adopted.consume(io.BytesIO(_stream(blind_start_ev, _result("tu_blind_open_1", "ok"))))
    blind_adopted.finish(0)
    blind_events = _replay(blind_dir)
    assert [event["call_id"] for event in blind_events] == ["call-1", "call-1"]

    # Already-closed call with redacted call_id teaches the adopter to scrub subsequent events.
    closed_dir = tmp_path / "closed_learn"
    closed_dir.mkdir()
    closed_first, _, _, _ = _session(
        closed_dir,
        harness="claude",
        environ={"API_KEY": secret_a},
        observe_only=True,
        defer_replay_truncate=True,
    )
    closed_prefix = [
        _use(f"closed-{secret_a}", "Read", {"file_path": "a.py"}),
        _result(f"closed-{secret_a}", "ok"),
    ]
    closed_first.consume(io.BytesIO(_stream(*closed_prefix)))
    closed_first.flush()
    assert closed_first.raw_log is not None and closed_first.replay is not None
    closed_first.raw_log.close()
    closed_first.replay.close()

    closed_adopted, _, _, _ = _session(
        closed_dir,
        harness="claude",
        environ={"API_KEY": secret_b},
        observe_only=True,
        defer_replay_truncate=True,
    )
    closed_adopted.consume(io.BytesIO(_stream(
        *closed_prefix,
        _use(f"later-{secret_a}", "Read", {"file_path": "b.py"}),
        _result(f"later-{secret_a}", f"saw {secret_a}"),
    )))
    closed_adopted.finish(0)
    closed_events = _replay(closed_dir)
    assert [(event["kind"], event["call_id"]) for event in closed_events] == [
        ("tool_start", "closed-[redacted-env]"),
        ("tool_end", "closed-[redacted-env]"),
        ("tool_start", "later-[redacted-env]"),
        ("tool_end", "later-[redacted-env]"),
    ]
    assert secret_a not in json.dumps(closed_events)


def test_replay_hides_deltas_received_before_remote_environment_is_known(tmp_path: Path) -> None:
    session, _, _, _ = _session(tmp_path, harness="cursor", worker_env=True)
    session.consume(io.BytesIO(
        _stream(_assistant("blind text ", delta=True))
        + _report({"DEPLOY_PASSWORD": WORKER_SECRET})
        + _stream(_assistant("other text", delta=True), {"type": "user"},
                  _assistant("known " + WORKER_SECRET))
    ))
    session.finish(0)
    events = _replay(tmp_path)
    assert [event["text"] for event in events if event["kind"] == "assistant"] == [
        telemetry.HIDDEN, "known [redacted-env]",
    ]
    assert "ORCH-WORKER-ENV" not in json.dumps(events)


def test_steer_records_reach_the_replay_scrubbed_and_clipped(tmp_path: Path) -> None:
    session, db, _, messages = _session(tmp_path, environ={"API_KEY": ENV_SECRET}, clock=lambda: 5000.0)
    session.record_steer(f"op {ENV_SECRET}", "message", f"please stop {ENV_SECRET}", "sent")
    session.record_steer("operator", "pin", "x" * (telemetry.SCRUB_LIMIT + 1), "queued", pinned_to_pr=True)
    session.record_steer("operator", "message", "é" * 5000, "sent")
    session.record_steer("operator", "pause", None, "applied")
    assert _stored(db) is None
    session.finish(0)
    events = _replay(tmp_path)
    assert events[0] == {
        "seq": 1, "ts": 5000.0, "kind": "steer", "actor": "op [redacted-env]", "op": "message",
        "text": "please stop [redacted-env]", "status": "sent", "pinned_to_pr": False,
    }
    assert (events[1]["text"], events[1]["pinned_to_pr"]) == (telemetry.HIDDEN, True)
    assert events[2]["text"].startswith("é") and len(events[2]["text"].encode()) <= 4096
    assert events[3]["text"] is None
    assert ENV_SECRET not in (tmp_path / "state" / "stream.jsonl").read_text()
    assert messages == []

    (tmp_path / "blind").mkdir()
    blind, _, _, _ = _session(tmp_path / "blind", worker_env=True)
    blind.record_steer("operator", "message", "hello", "sent")
    blind.finish(0)
    assert [event["text"] for event in _replay(tmp_path / "blind")] == [telemetry.HIDDEN]


def test_steer_records_are_dropped_without_a_replay_log(tmp_path: Path) -> None:
    session, _, _, messages = _session(tmp_path, text=False)
    session.record_steer("operator", "message", "hello", "sent")
    session.finish(0)
    assert not (tmp_path / "state" / "stream.jsonl").exists()
    Summary("claude", Scrubber({})).record_steer("operator", "message", "hello", "sent")
    assert messages == []


def _claude_thinking(*blocks: dict, ident: str = "msg-1") -> dict:
    return {"type": "assistant", "message": {"id": ident, "content": list(blocks)}}


def _thought(text: str) -> dict:
    return {"type": "thinking", "thinking": text, "signature": "SIGNATURE_BYTES"}


def _reasoning(event: str, text: str | None = None, ident: str = "rs-1") -> dict:
    item = {"id": ident, "type": "reasoning"}
    if text is not None:
        item["text"] = text
    return {"type": event, "item": item}


def _thinking(events: list[dict]) -> list[dict]:
    return [event for event in events if event["kind"] == "thinking"]


def test_replay_claude_thinking_precedes_the_same_messages_text_and_tools(tmp_path: Path) -> None:
    session, _, _, _ = _session(tmp_path, environ={"API_KEY": ENV_SECRET})
    session.consume(io.BytesIO(_stream(
        _claude_thinking(
            _thought(f"weighing {ENV_SECRET} first"),
            {"type": "redacted_thinking", "data": "OPAQUE_REDACTED_DATA"},
            {"type": "text", "text": "answer"},
            {"type": "tool_use", "id": "t-1", "name": "Bash", "input": {"command": "true"}},
        ),
        _claude_thinking(_thought(" \n\t "), ident="msg-2"),
    )))
    session.finish(0)
    events = _replay(tmp_path)
    assert [event["kind"] for event in events] == ["thinking", "thinking", "assistant", "tool_start", "thinking"]
    assert [(event["text"], event["duration_ms"]) for event in _thinking(events)] == [
        ("weighing [redacted-env] first", None), (None, None), (None, None),
    ]
    assert [event["seq"] for event in events] == list(range(1, len(events) + 1))
    serialized = json.dumps(events)
    for private in (ENV_SECRET, "OPAQUE_REDACTED_DATA", "SIGNATURE_BYTES"):
        assert private not in serialized


def test_claude_thoughts_keep_their_reported_duration(tmp_path: Path) -> None:
    def timed(text: str, reported: object, ident: str = "msg-1", *more: dict) -> dict:
        return {**_claude_thinking(_thought(text), *more, ident=ident), "thinking_duration_ms": reported}

    session, _, _, _ = _session(tmp_path, environ={"API_KEY": ENV_SECRET})
    session.consume(io.BytesIO(_stream(
        timed(f"first {ENV_SECRET}", 1234),
        timed("second", 0),
        *(timed("bad", reported, ident=f"bad-{at}") for at, reported in enumerate((-1, True, 1.5, "9", None))),
        timed("one", 900, "msg-3", _thought("two")),
    )))
    session.finish(0)
    events = _replay(tmp_path)
    assert [(event["kind"], event["text"], event["duration_ms"]) for event in events] == [
        ("thinking", "first [redacted-env]", 1234), ("thinking", "second", 0),
        *[("thinking", "bad", None)] * 5,
        ("thinking", "one", None), ("thinking", "two", None),
    ]
    serialized = json.dumps(events)
    assert ENV_SECRET not in serialized and "SIGNATURE_BYTES" not in serialized


def test_codex_exec_reasoning_gives_one_record(tmp_path: Path) -> None:
    session, _, _, _ = _session(tmp_path, harness="codex", environ={"API_KEY": ENV_SECRET})
    session.consume(io.BytesIO(_stream(
        {"type": "turn.started"},
        _reasoning("item.completed", f"**Plan** first\nwith {ENV_SECRET}", ident="item_1"),
        {"type": "item.completed", "item": {"id": "item_2", "type": "agent_message", "text": "ok"}},
    )))
    session.finish(0)
    assert [(event["kind"], event["text"]) for event in _replay(tmp_path)] == [
        ("thinking", "**Plan** first with [redacted-env]"), ("assistant", "ok"),
    ]


def test_replay_codex_reasoning_emits_one_timed_thinking_record(tmp_path: Path) -> None:
    clock = iter([100.0, 100.0, 101.25, 101.25, 101.25, 101.25, 102.0, 102.0, 102.0, 102.0, 103.0, 103.0])
    session, _, _, _ = _session(
        tmp_path, harness="codex", environ={"API_KEY": ENV_SECRET}, clock=lambda: next(clock, 200.0),
    )
    session.consume(io.BytesIO(_stream(
        _reasoning("item.started", ""),
        _reasoning("item.updated", "**Plan**"),
        _reasoning("item.completed", f"**Plan** with {ENV_SECRET}"),
        _reasoning("item.completed", f"**Plan** with {ENV_SECRET}"),
        _reasoning("item.completed", ident="rs-2"),
    )))
    session.finish(0)
    events = _replay(tmp_path)
    assert [(event["kind"], event["text"], event["duration_ms"]) for event in events] == [
        ("thinking", "**Plan** with [redacted-env]", 2000),
        ("thinking", None, None),
    ]


@pytest.mark.parametrize(
    "events",
    [
        [("item.updated", "checking"), ("item.completed", "checking result")],
        [("item.updated", "checking")],
    ],
    ids=["updated-then-completed", "updated-left-open"],
)
def test_replay_codex_reasoning_without_item_started_has_null_duration(
    tmp_path: Path, events: list[tuple[str, str]]
) -> None:
    clock = iter([100.0, 100.0, 104.0, 104.0, 104.0, 104.0])
    session, _, _, _ = _session(tmp_path, harness="codex", environ={}, clock=lambda: next(clock, 108.0))
    session.consume(io.BytesIO(_stream(*(_reasoning(kind, text, ident="r1") for kind, text in events))))
    session.finish(0)
    [event] = _thinking(_replay(tmp_path))
    assert (event["text"], event["duration_ms"]) == (events[-1][1], None)


def test_replay_codex_reasoning_left_open_flushes_at_stream_end(tmp_path: Path) -> None:
    session, _, _, _ = _session(tmp_path, harness="codex")
    session.consume(io.BytesIO(_stream(_reasoning("item.started", "still thinking"))))
    session.finish(0)
    [event] = _replay(tmp_path)
    assert event["kind"] == "thinking" and event["text"] == "still thinking"
    assert isinstance(event["duration_ms"], int) and event["duration_ms"] >= 0


@pytest.mark.parametrize("harness", ["claude", "codex"])
def test_replay_thinking_scrubs_whole_text_before_clipping(tmp_path: Path, harness: str) -> None:
    def thinking(text: str, ident: str) -> dict:
        if harness == "claude":
            return _claude_thinking(_thought(text), ident=ident)
        return _reasoning("item.completed", text, ident=ident)

    session, _, _, _ = _session(tmp_path, harness=harness, environ={"API_KEY": ENV_SECRET})
    session.consume(io.BytesIO(_stream(
        thinking("é" * 2050 + ENV_SECRET, "long"),
        thinking("x" * (telemetry.SCRUB_LIMIT + 1) + ENV_SECRET, "over"),
        thinking("   ", "blank"),
    )))
    session.finish(0)
    clipped, over, blank = [event["text"] for event in _thinking(_replay(tmp_path))]
    assert clipped.startswith("é") and len(clipped.encode("utf-8")) <= telemetry.PREVIEW_BYTES
    assert over == telemetry.HIDDEN
    assert blank is None
    assert ENV_SECRET[:8] not in (tmp_path / "state" / "stream.jsonl").read_text()


def test_replay_thinking_is_hidden_while_the_scrubber_is_blind(tmp_path: Path) -> None:
    (tmp_path / "claude").mkdir()
    session, _, _, _ = _session(tmp_path / "claude", worker_env=True)
    session.consume(io.BytesIO(
        _stream(_claude_thinking(_thought(f"blind {WORKER_SECRET}")))
        + _report({"DEPLOY_PASSWORD": WORKER_SECRET})
        + _stream(_claude_thinking(_thought(f"known {WORKER_SECRET}"), ident="msg-2"))
    ))
    session.finish(0)
    assert [event["text"] for event in _replay(tmp_path / "claude")] == [telemetry.HIDDEN, "known [redacted-env]"]

    (tmp_path / "codex").mkdir()
    session, _, _, _ = _session(tmp_path / "codex", harness="codex", worker_env=True)
    session.consume(io.BytesIO(
        _stream(_reasoning("item.started", f"buffered {WORKER_SECRET}"))
        + _report({"DEPLOY_PASSWORD": WORKER_SECRET})
        + _stream(
            _reasoning("item.completed", f"buffered {WORKER_SECRET}"),
            _reasoning("item.started", "", ident="rs-2"),
            _reasoning("item.completed", f"known {WORKER_SECRET}", ident="rs-2"),
        )
    ))
    session.finish(0)
    assert [event["text"] for event in _replay(tmp_path / "codex")] == [telemetry.HIDDEN, "known [redacted-env]"]


def test_replay_thinking_buffered_across_a_dropped_line_is_hidden(tmp_path: Path) -> None:
    session, _, _, _ = _session(tmp_path, harness="codex")
    session.consume(io.BytesIO(
        _stream(_reasoning("item.started", "before the drop"))
        + b'{"type": "item.updated", "item": {"id": "rs-1", "type": "reasoning", "text": "torn\n'
        + _stream(_reasoning("item.completed", "after the drop"))
    ))
    session.finish(0)
    assert [event["text"] for event in _replay(tmp_path)] == [telemetry.HIDDEN]


@pytest.mark.parametrize("harness", ["claude", "codex", "cursor", "gemini"])
def test_thinking_never_reaches_the_table_or_a_counters_stream(tmp_path: Path, harness: str) -> None:
    marker = "THINKING_MARKER_" + harness
    event = {
        "claude": lambda: _claude_thinking(_thought(marker), {"type": "text", "text": "visible"}),
        "codex": lambda: _reasoning("item.completed", marker),
        "cursor": lambda: _cursor_thought(marker),
        "gemini": lambda: _agy_thought(marker, state="DONE"),
    }[harness]()
    for mode, text in (("full", True), ("counters", False)):
        (tmp_path / mode).mkdir()
        session, db, _, _ = _session(tmp_path / mode, harness=harness, text=text)
        session.consume(io.BytesIO(_stream(event)))
        session.finish(0)
        row = _row(db)
        assert marker not in json.dumps(row)
        assert row["events"] == 1
        stream = tmp_path / mode / "state" / "stream.jsonl"
        if text:
            assert row["replay_dir"] == str(tmp_path / mode / "state")
            assert marker in stream.read_text()
        else:
            assert row["replay_dir"] is None and not stream.exists()


@pytest.mark.parametrize("harness", ["claude", "codex"])
def test_replay_adoption_learns_redactions_from_prior_thinking(tmp_path: Path, harness: str) -> None:
    secret = "delta-adopt-thinking-secret"

    def thinking(text: str, ident: str) -> dict:
        if harness == "claude":
            return _claude_thinking(_thought(text), ident=ident)
        return _reasoning("item.completed", text, ident=ident)

    before = [thinking(f"first {secret}", "one")]
    first, db, _, _ = _session(
        tmp_path, harness=harness, environ={"API_KEY": secret}, observe_only=True, defer_replay_truncate=True,
    )
    first.consume(io.BytesIO(_stream(*before)))
    first.flush()
    first.raw_log.close()
    first.replay.close()
    stream_path = tmp_path / "state" / "stream.jsonl"
    prior_lines = stream_path.read_text().splitlines()
    assert [json.loads(line)["text"] for line in prior_lines] == ["first [redacted-env]"]

    adopted, _, _, messages = _session(tmp_path, harness=harness, observe_only=True, defer_replay_truncate=True)
    adopted.consume(io.BytesIO(_stream(*before, thinking(f"later {secret}", "two"))))
    adopted.finish(0)
    assert messages == []
    lines = stream_path.read_text().splitlines()
    assert lines[:1] == prior_lines
    assert [json.loads(line)["text"] for line in lines] == ["first [redacted-env]", "later [redacted-env]"]
    assert secret not in json.dumps(_row(db))


def _cursor_thought(text: str | None = None, subtype: str = "delta") -> dict:
    event = {"type": "thinking", "subtype": subtype}
    if text is not None:
        event["text"] = text
    return event


def _agy_thought(
    text: str | None = None, *, step_index: int = 1, state: str = "ACTIVE", step_type: str = "thinking"
) -> dict:
    step = {"step_index": step_index, "state": state, "step_type": step_type}
    if text is not None:
        step["text_delta"] = text
    return {"event": "step_update", "step_update": step}


def _agy_response(text: str, *, step_index: int, state: str = "DONE") -> dict:
    return {
        "event": "step_update",
        "step_update": {"step_index": step_index, "state": state, "step_type": "agent_response", "text_delta": text},
    }


_HALF = len(ENV_SECRET) // 2


@pytest.mark.parametrize(
    ("harness", "phase", "lone"),
    [
        (
            "cursor",
            [_cursor_thought(f"weighing {ENV_SECRET[:_HALF]}"), _cursor_thought(f"{ENV_SECRET[_HALF:]} first"),
             _cursor_thought(subtype="completed")],
            [_cursor_thought(subtype="completed")],
        ),
        *(
            (
                "gemini",
                [_agy_thought(f"weighing {ENV_SECRET[:_HALF]}", step_type=step_type),
                 _agy_thought(f"{ENV_SECRET[_HALF:]} first", step_type=step_type),
                 _agy_thought(state=state, step_type=step_type),
                 _agy_thought(state=state, step_type=step_type)],
                [_agy_thought(step_index=2, state=state, step_type=step_type)],
            )
            for step_type, state in (("thinking", "DONE"), ("thought", "ERROR"), ("reasoning", "CANCELLED"))
        ),
    ],
    ids=["cursor", "gemini-thinking-done", "gemini-thought-error", "gemini-reasoning-cancelled"],
)
def test_replay_streamed_thinking_joins_split_secret_into_one_timed_record(
    tmp_path: Path, harness: str, phase: list[dict], lone: list[dict]
) -> None:
    session, _, _, _ = _session(tmp_path, harness=harness, environ={"API_KEY": ENV_SECRET})
    session.consume(io.BytesIO(_stream(*phase, *lone)))
    session.finish(0)
    events = _replay(tmp_path)
    assert [event["kind"] for event in events] == ["thinking", "thinking"]
    timed, untimed = events
    assert timed["text"] == "weighing [redacted-env] first"
    assert isinstance(timed["duration_ms"], int) and timed["duration_ms"] > 0
    assert (untimed["text"], untimed["duration_ms"]) == (None, None)
    assert ENV_SECRET[_HALF:] not in (tmp_path / "state" / "stream.jsonl").read_text()


@pytest.mark.parametrize(
    ("next_event", "next_kind"),
    [
        ({"type": "tool_call", "subtype": "started", "call_id": "c1",
          "tool_call": {"shellToolCall": {"args": {"command": "true"}}}}, "tool_start"),
        (_assistant("answer"), "assistant"),
        ({"type": "user", "message": {"content": [{"type": "text", "text": "more"}]}}, None),
        ({"type": "result", "subtype": "success", "is_error": False}, None),
    ],
    ids=["tool_call", "assistant", "user", "result"],
)
def test_replay_cursor_thinking_flushes_before_the_next_event(
    tmp_path: Path, next_event: dict, next_kind: str | None
) -> None:
    session, _, _, _ = _session(tmp_path, harness="cursor")
    session.consume(io.BytesIO(_stream(
        _cursor_thought("first"), next_event, _cursor_thought("second"), _cursor_thought(subtype="completed"),
    )))
    session.finish(0)
    events = _replay(tmp_path)
    assert [(event["text"], event["kind"]) for event in _thinking(events)] == [
        ("first", "thinking"), ("second", "thinking"),
    ]
    assert events[0]["kind"] == "thinking" and events[-1]["kind"] == "thinking"
    if next_kind is not None:
        assert [event["kind"] for event in events[1:-1]] == [next_kind]
    assert [event["seq"] for event in events] == list(range(1, len(events) + 1))


def test_replay_cursor_thinking_follows_assistant_text_streamed_before_it(tmp_path: Path) -> None:
    session, _, _, _ = _session(tmp_path, harness="cursor")
    session.consume(io.BytesIO(_stream(
        _assistant("partial", delta=True), _cursor_thought("then"), _cursor_thought(subtype="completed"),
    )))
    session.finish(0)
    assert [(event["kind"], event["text"]) for event in _replay(tmp_path)] == [
        ("assistant", "partial"), ("thinking", "then"),
    ]


@pytest.mark.parametrize(
    ("next_event", "next_kind"),
    [
        (_agy_tool_step("view_file", {"AbsolutePath": "src/main.py"}, step_index=2), "tool_start"),
        (_agy_response("answer", step_index=2), "assistant"),
        ({"event": "result", "result": {"status": "SUCCESS"}}, None),
    ],
    ids=["tool", "agent_response", "result"],
)
def test_replay_gemini_thinking_flushes_before_the_next_event(
    tmp_path: Path, next_event: dict, next_kind: str | None
) -> None:
    session, _, _, _ = _session(tmp_path, harness="gemini")
    session.consume(io.BytesIO(_stream(_agy_thought("pondering"), next_event)))
    session.finish(0)
    events = _replay(tmp_path)
    assert [event["kind"] for event in events] == ["thinking", *([next_kind] if next_kind else [])]
    assert events[0]["text"] == "pondering"
    assert isinstance(events[0]["duration_ms"], int) and events[0]["duration_ms"] > 0


@pytest.mark.parametrize("late", [
    _agy_thought(state="DONE"), _agy_thought(" more", state="DONE"), _agy_thought(" more"),
    _agy_thought(state="ERROR", step_type="reasoning"),
], ids=["done", "done-with-text", "active", "error"])
@pytest.mark.parametrize(
    ("boundary", "boundary_kinds"),
    [
        ([_agy_tool_step("view_file", {"AbsolutePath": "src/main.py"}, step_index=2)], ["tool_start"]),
        ([_agy_response("answer", step_index=2)], ["assistant"]),
    ],
    ids=["tool", "agent_response"],
)
def test_replay_gemini_late_update_after_a_boundary_flush_emits_no_second_thinking(
    tmp_path: Path, late: dict, boundary: list[dict], boundary_kinds: list[str]
) -> None:
    session, _, _, _ = _session(tmp_path, harness="gemini")
    session.consume(io.BytesIO(_stream(_agy_thought("plan", step_type="reasoning"), *boundary, late)))
    session.finish(0)
    events = _replay(tmp_path)
    assert [event["kind"] for event in events] == ["thinking", *boundary_kinds]
    assert events[0]["text"] == "plan"


def test_replay_gemini_terminal_thinking_after_a_tool_keeps_one_record_per_phase(tmp_path: Path) -> None:
    session, _, _, _ = _session(tmp_path, harness="gemini")
    session.consume(io.BytesIO(_stream(
        _agy_thought("plan", step_type="reasoning"),
        _agy_tool_step("view_file", {"AbsolutePath": "src/main.py"}, step_index=2),
        _agy_thought(state="DONE", step_type="reasoning"),
        _agy_tool_step("view_file", {"AbsolutePath": "src/main.py"}, step_index=2, state="DONE"),
        _agy_thought("next", step_index=3),
        _agy_thought(step_index=3, state="DONE"),
    )))
    session.finish(0)
    assert [(event["kind"], event.get("text")) for event in _replay(tmp_path)] == [
        ("thinking", "plan"), ("tool_start", None), ("tool_end", None), ("thinking", "next"),
    ]


def test_replay_cursor_completion_after_a_boundary_flush_emits_no_second_thinking(tmp_path: Path) -> None:
    session, _, _, _ = _session(tmp_path, harness="cursor")
    session.consume(io.BytesIO(_stream(
        _cursor_thought("first"),
        {"type": "tool_call", "subtype": "started", "call_id": "c1",
         "tool_call": {"shellToolCall": {"args": {"command": "true"}}}},
        _cursor_thought(subtype="completed"),
        _cursor_thought("second"),
        _cursor_thought(subtype="completed"),
    )))
    session.finish(0)
    assert [(event["kind"], event.get("text")) for event in _replay(tmp_path)] == [
        ("thinking", "first"), ("tool_start", None), ("thinking", "second"),
    ]


def test_replay_codex_completion_after_an_overflow_flush_emits_no_second_thinking(tmp_path: Path) -> None:
    session, _, _, _ = _session(tmp_path, harness="codex")
    idents = [f"rs-{n}" for n in range(telemetry.MAX_TRACKED + 1)]
    session.consume(io.BytesIO(_stream(
        *(_reasoning("item.started", "", ident=ident) for ident in idents),
        *(_reasoning("item.completed", f"done {ident}", ident=ident) for ident in idents),
    )))
    session.finish(0)
    assert len(_thinking(_replay(tmp_path))) == len(idents)


def test_replay_rotation_caps_each_generation_and_keeps_sequence(tmp_path: Path) -> None:
    session, _, _, _ = _session(tmp_path, max_bytes=200)
    session.consume(io.BytesIO(_stream(*[_assistant("message " + str(n)) for n in range(20)])))
    session.finish(0)
    state = tmp_path / "state"
    assert sorted(path.name for path in state.glob("stream.jsonl*")) == ["stream.jsonl", "stream.jsonl.1"]
    for path in state.glob("stream.jsonl*"):
        assert path.stat().st_size <= 200
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
    seq = [event["seq"] for event in _replay(tmp_path)]
    assert seq == list(range(seq[0], 21))


def test_replay_failure_does_not_stop_raw_log_or_summary(tmp_path: Path) -> None:
    state = tmp_path / "state"
    state.mkdir()
    (state / "stream.jsonl").mkdir()
    session, db, _, messages = _session(tmp_path)
    session.consume(io.BytesIO(_stream(_assistant("still running"))))
    session.finish(0)
    assert _row(db)["replay_dir"] is None
    assert _row(db)["events"] == 1
    assert "still running" in (state / "events.jsonl").read_text()
    assert len(messages) == 1
    assert "replay" in messages[0]


def test_replay_cursor_tool_output_is_scrubbed_before_byte_clipping(tmp_path: Path) -> None:
    session, _, _, _ = _session(tmp_path, harness="cursor", environ={"API_KEY": ENV_SECRET})
    prefix = "é" * 2045
    stream = _stream(
        {"type": "tool_call", "subtype": "started", "call_id": "shell",
         "tool_call": {"shellToolCall": {"args": {
             "command": "/usr/bin/RAW_COMMAND --token=RAW_ARG https://example.com"}}}},
        {"type": "tool_call", "subtype": "completed", "call_id": "shell",
         "tool_call": {"shellToolCall": {"result": {"success": {"stdout": prefix + ENV_SECRET, "exitCode": 0}}}}},
    )
    session.consume(io.BytesIO(stream))
    session.finish(0)
    start, end = _replay(tmp_path)
    assert (start["kind"], end["kind"]) == ("tool_start", "tool_end")
    assert start["title"] == end["title"] == "command"
    preview = end["output_preview"]
    assert preview.startswith(prefix + "[redac")
    assert len(preview.encode("utf-8")) <= 4096
    assert ENV_SECRET[:6] not in preview
    assert start["detail"] == end["detail"] == "RAW_COMMAND"
    serialized = json.dumps([start, end])
    assert "RAW_ARG" not in serialized and "example.com" not in serialized and "/usr/bin" not in serialized
    assert serialized.count("RAW_COMMAND") == 2


def _tool_details(tmp_path: Path) -> list[tuple[str, str, str | None]]:
    return [(event["kind"], event["title"], event["detail"]) for event in _replay(tmp_path)
            if event["kind"] in ("tool_start", "tool_end")]


def _checkout(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    (repo / "src").mkdir(parents=True)
    (repo / "src" / "main.py").touch()
    return repo


@pytest.mark.parametrize(("harness", "events"), [
    ("claude", [_use("read", "Read", {"file_path": "{repo}/src/main.py"}), _result("read")]),
    ("claude", [_use("edit", "Edit", {"file_path": "src/main.py"}), _result("edit")]),
    ("cursor", [{"type": "tool_call", "subtype": "started", "call_id": "w",
                 "tool_call": {"writeToolCall": {"args": {"path": "src/main.py"}}}},
                {"type": "tool_call", "subtype": "completed", "call_id": "w",
                 "tool_call": {"writeToolCall": {"result": {"success": {}}}}}]),
    ("gemini", [_agy_tool_step("view_file", {"AbsolutePath": "{repo}/src/main.py"}),
                _agy_tool_done("view_file", {"AbsolutePath": "{repo}/src/main.py"}, output="x")]),
    ("codex", [{"type": "item.started", "item": {"id": "e", "type": "file_change",
                                                  "changes": [{"path": "src/main.py", "kind": "update"}]}},
               {"type": "item.completed", "item": {"id": "e", "type": "file_change", "status": "completed",
                                                    "changes": [{"path": "src/main.py", "kind": "update"}]}}]),
])
def test_replay_detail_names_verified_checkout_paths(tmp_path: Path, harness: str, events: list[dict]) -> None:
    repo = _checkout(tmp_path)
    session, _, _, _ = _session(tmp_path, harness=harness)
    session.summary.checkout_root = repo
    stream = _stream(*events).replace(b"{repo}", str(repo).encode())
    session.consume(io.BytesIO(stream))
    session.finish(0)
    details = [detail for _, _, detail in _tool_details(tmp_path)]
    assert details == ["src/main.py", "src/main.py"]
    assert str(repo) not in json.dumps(_replay(tmp_path))


@pytest.mark.parametrize("remote", [False, True])
def test_replay_detail_verifies_local_and_remote_relative_paths(tmp_path: Path, remote: bool) -> None:
    repo = _checkout(tmp_path)
    root = "/srv/work/jobs/job-abc" if remote else str(repo)
    session, _, _, _ = _session(tmp_path, environ={"API_TOKEN": ENV_SECRET})
    if remote:
        session.summary.remote_checkout_root = root
    else:
        session.summary.checkout_root = repo
    cases = [
        (f"{root}/src/main.py", "src/main.py"),
        ("src/main.py", "src/main.py"),
        ("./src//main.py", "src/main.py"),
        ("src/" + "a" * 120 + ".py", "src/" + "a" * 96),
        (f"{root}2/src/main.py", None),
        ("/etc/passwd", None),
        ("src/../main.py", None),
        ("../outside.py", None),
        ("src/a b.py", None),
        ("src/main.py\nextra", None),
        (f"src/{ENV_SECRET}.py", None),
        (root, None),
    ]
    session.consume(io.BytesIO(_stream(*(
        _use(f"read-{index}", "Read", {"file_path": path}) for index, (path, _) in enumerate(cases)
    ))))
    session.finish(0)
    assert [detail for _, _, detail in _tool_details(tmp_path)] == [expected for _, expected in cases]
    assert ENV_SECRET not in json.dumps(_replay(tmp_path))


def test_replay_detail_formats_codex_multi_file_changes(tmp_path: Path) -> None:
    repo = _checkout(tmp_path)
    session, _, _, _ = _session(tmp_path, harness="codex")
    session.summary.checkout_root = repo
    many = [{"path": f"src/{name}.py", "kind": "update"} for name in ("main", "b", "c")]
    unverified = [{"path": "/etc/passwd", "kind": "update"}, {"path": "src/main.py", "kind": "update"}]
    session.consume(io.BytesIO(_stream(
        {"type": "item.started", "item": {"id": "many", "type": "file_change", "changes": many}},
        {"type": "item.started", "item": {"id": "bad", "type": "file_change", "changes": unverified}},
    )))
    session.finish(0)
    assert _tool_details(tmp_path) == [
        ("tool_start", "edit 3 files", "src/main.py (+2 more)"),
        ("tool_start", "edit 2 files", None),
    ]


@pytest.mark.parametrize(("command", "start", "end"), [
    ("pytest -q tests/test_x.py", "Running tests", "3 passed, 1 failed"),
    ("cd repo && npm test -- --token=abc", "Running tests", "3 passed, 1 failed"),
    ("FOO=bar env -u GH_TOKEN -i X=1 /usr/local/bin/gh api --token=s3cr3t https://h/x", "gh", "gh"),
    ("if git status --porcelain; then echo dirty; fi", "git", "git"),
    ("bash -lc 'curl -H \"Authorization: x\" https://example.com'", "curl", "curl"),
    (f"/opt/{ENV_SECRET} --flag", None, None),
    ("'un closed", None, None),
])
def test_replay_command_detail_is_scrubbed_basename_or_test_counts(
    tmp_path: Path, command: str, start: str | None, end: str | None,
) -> None:
    session, _, _, _ = _session(tmp_path, environ={"API_TOKEN": ENV_SECRET})
    session.consume(io.BytesIO(_stream(
        _use("run", "Bash", {"command": command}),
        _result("run", "===== 3 passed, 1 failed in 0.2s ====="),
    )))
    session.finish(0)
    assert _tool_details(tmp_path) == [("tool_start", "command", start), ("tool_end", "command", end)]
    serialized = json.dumps(_replay(tmp_path))
    for raw in ("s3cr3t", "example.com", "GH_TOKEN", "--porcelain", "/usr/local", ENV_SECRET):
        assert raw not in serialized


@pytest.mark.parametrize("harness", ["codex", "cursor", "gemini"])
def test_replay_command_detail_counts_tests_across_harnesses(tmp_path: Path, harness: str) -> None:
    session, _, _, _ = _session(tmp_path, harness=harness)
    if harness == "codex":
        events = [_exec("pytest"), _exec_done(0, "42 passed"), _exec("make build"), _exec_done(0, "ok")]
        events[2]["item"]["id"] = events[3]["item"]["id"] = "item_2"
    elif harness == "gemini":
        events = [_agy_tool_step("run_command", {"CommandLine": "pytest"}),
                  _agy_tool_done("run_command", {"CommandLine": "pytest"}, output="42 passed"),
                  _agy_tool_step("run_command", {"CommandLine": "make build"}, step_index=2),
                  _agy_tool_done("run_command", {"CommandLine": "make build"}, step_index=2, output="ok")]
    else:
        def shell(call_id: str, command: str, out: str) -> list[dict]:
            return [{"type": "tool_call", "subtype": "started", "call_id": call_id,
                     "tool_call": {"shellToolCall": {"args": {"command": command}}}},
                    {"type": "tool_call", "subtype": "completed", "call_id": call_id,
                     "tool_call": {"shellToolCall": {"result": {"success": {"stdout": out, "exitCode": 0}}}}}]
        events = shell("one", "pytest", "42 passed") + shell("two", "make build", "ok")
    session.consume(io.BytesIO(_stream(*events)))
    session.finish(0)
    assert [detail for _, _, detail in _tool_details(tmp_path)] == ["Running tests", "42 passed", "make", "make"]


@pytest.mark.parametrize("remote", [False, True])
@pytest.mark.parametrize(("name", "key"), [
    ("write_to_file", "Path"), ("write_to_file", "TargetFile"), ("replace_file_content", "AbsolutePath"),
    ("default_api:replace_file_content", "file_path"), ("multi_replace_file_content", "path"),
])
def test_replay_detail_names_gemini_edit_paths_under_every_key(
    tmp_path: Path, remote: bool, name: str, key: str,
) -> None:
    repo = _checkout(tmp_path)
    root = "/work/job" if remote else str(repo)
    session, _, _, _ = _session(tmp_path, harness="gemini")
    if remote:
        session.summary.remote_checkout_root = root
    else:
        session.summary.checkout_root = repo
    params = {key: f"{root}/src/main.py"}
    session.consume(io.BytesIO(_stream(_agy_tool_step(name, params), _agy_tool_done(name, params, output="ok"))))
    session.finish(0)
    assert [detail for _, _, detail in _tool_details(tmp_path)] == ["src/main.py", "src/main.py"]


@pytest.mark.parametrize(("harness", "name", "params"), [
    ("gemini", "mcp:docs.write_note", {"path": "src/main.py"}),
    ("gemini", "mcp:docs.read_file", {"Path": "src/main.py"}),
    ("gemini", "mcp_docs_write_note", {"path": "src/main.py"}),
    ("gemini", "docs__replace_file_content", {"AbsolutePath": "src/main.py"}),
    ("gemini", "default_api:mcp_docs_edit", {"file_path": "src/main.py"}),
    ("cursor", "mcpToolCall", {"toolName": "write_file", "path": "src/main.py"}),
    ("cursor", "mcpWriteToolCall", {"path": "src/main.py"}),
])
def test_replay_detail_is_null_for_mcp_tools_named_like_file_tools(
    tmp_path: Path, harness: str, name: str, params: dict,
) -> None:
    session, _, _, _ = _session(tmp_path, harness=harness)
    session.summary.checkout_root = _checkout(tmp_path)
    if harness == "gemini":
        events = [_agy_tool_step(name, params), _agy_tool_done(name, params, output="ok")]
    else:
        events = [{"type": "tool_call", "subtype": "started", "call_id": "m", "tool_call": {name: {"args": params}}},
                  {"type": "tool_call", "subtype": "completed", "call_id": "m",
                   "tool_call": {name: {"result": {"success": {}}}}}]
    session.consume(io.BytesIO(_stream(*events)))
    session.finish(0)
    details = _tool_details(tmp_path)
    assert [kind for kind, _, _ in details] == ["tool_start", "tool_end"]
    assert all(detail is None for _, _, detail in details)


@pytest.mark.parametrize("command", [
    "env --split-string='printf %s' hello",
    "env -S 'printf %s' hello",
    "env -S'printf %s' hello",
    "env -iS 'printf %s' hello",
    "env --split-string 'FOO=1 printf %s' hello",
    "env -S '-i FOO=1 printf %s' hello",
    "env --argv0 hello printf x",
    "env -a hello printf x",
    "env --unset=hello printf x",
    "env -- printf hello",
    "env -P /usr/bin printf hello",
])
def test_replay_command_detail_reads_the_executable_through_env_options(tmp_path: Path, command: str) -> None:
    session, _, _, _ = _session(tmp_path)
    session.consume(io.BytesIO(_stream(_use("run", "Bash", {"command": command}), _result("run", "hello"))))
    session.finish(0)
    assert [detail for _, _, detail in _tool_details(tmp_path)] == ["printf", "printf"]


@pytest.mark.parametrize(("command", "executable"), [
    ("env -S 'printf\\_%s' hello", "printf"),
    ("env --split-string='printf\\_%s' hello", "printf"),
    ("env -S 'FOO=1\\_printf\\_%s' hello", "printf"),
    ("env -S '\"printf\" %s' hello", "printf"),
    ("env -S 'pr\"in\"tf %s' hello", "printf"),
    ("env -S 'printf # \\_ignored' hello", "printf"),
    ("env -S '\\c printf' hello", "hello"),
    ("env -S 'printf %s ${DEMO}'", "printf"),
    ("env -S 'printf \"a${DEMO}b\"' hello", "printf"),
    ("env -S 'FOO=${DEMO} printf %s' hello", "printf"),
    ("env -S '-u ${DEMO} printf %s' hello", "printf"),
    ("env -S '-C${DEMO} printf %s' hello", "printf"),
    ("env -S 'bash -c printf ${DEMO}' hello", "printf"),
    ("env -S 'bash ${DEMO} -c printf' hello", "bash"),
])
def test_replay_command_detail_splits_env_split_strings_as_env_does(
    tmp_path: Path, command: str, executable: str,
) -> None:
    session, _, _, _ = _session(tmp_path)
    session.consume(io.BytesIO(_stream(_use("run", "Bash", {"command": command}), _result("run", "hello"))))
    session.finish(0)
    assert [detail for _, _, detail in _tool_details(tmp_path)] == [executable, executable]


@pytest.mark.parametrize("command", [
    "env -S 'pri\\qntf' hello",
    "env -S 'printf\\' hello",
    "env -S '${CMD} x' hello",
    "env -S '$CMD x' hello",
    "env -S '\"printf' hello",
    "env -S 'printf\\t%s' hello",
    "env -S \"'printf\\_%s'\" hello",
    "env -S '\"\\c\" printf' hello",
    "env -S 'pr${CMD}' hello",
    "env -S '\"${CMD}\" x' hello",
    "env -S '-${OPT} printf' hello",
    "env -S '${NAME}=1 printf' hello",
    "env -S '-S ${CMD} printf' hello",
    "env -S 'bash -c ${CMD}' hello",
    "env -S 'printf ${1X}' hello",
    "env -S 'printf ${X' hello",
    "env -S 'printf $X' hello",
])
def test_replay_command_detail_is_null_for_env_split_strings_env_rejects_or_expands(
    tmp_path: Path, command: str,
) -> None:
    session, _, _, _ = _session(tmp_path)
    session.consume(io.BytesIO(_stream(_use("run", "Bash", {"command": command}), _result("run", "hello"))))
    session.finish(0)
    assert [detail for _, _, detail in _tool_details(tmp_path)] == [None, None]


@pytest.mark.parametrize(("harness", "name", "params", "output"), [
    ("gemini", "mcp:docs.run_command", {"path": "src/demo.py", "CommandLine": "printf hi"}, "hi"),
    ("gemini", "mcp:ci.run_command", {"CommandLine": "pytest"}, "5 passed"),
    ("gemini", "mcp_ci_shell", {"command": "git status"}, "ok"),
    ("cursor", "mcpShellToolCall", {"command": "pytest"}, "5 passed"),
])
def test_replay_detail_is_null_for_mcp_tools_named_like_command_tools(
    tmp_path: Path, harness: str, name: str, params: dict, output: str,
) -> None:
    session, _, _, _ = _session(tmp_path, harness=harness)
    session.summary.checkout_root = _checkout(tmp_path)
    if harness == "gemini":
        events = [_agy_tool_step(name, params), _agy_tool_done(name, params, output=output)]
    else:
        events = [{"type": "tool_call", "subtype": "started", "call_id": "m", "tool_call": {name: {"args": params}}},
                  {"type": "tool_call", "subtype": "completed", "call_id": "m",
                   "tool_call": {name: {"result": {"success": {"stdout": output, "exitCode": 0}}}}}]
    session.consume(io.BytesIO(_stream(*events)))
    session.finish(0)
    assert [(kind, detail) for kind, _, detail in _tool_details(tmp_path)] == [
        ("tool_start", None), ("tool_end", None)]


def test_replay_detail_is_null_while_scrubber_is_blind(tmp_path: Path) -> None:
    repo = _checkout(tmp_path)
    session, _, _, _ = _session(tmp_path, worker_env=True)
    session.summary.checkout_root = repo
    session.consume(io.BytesIO(_stream(
        _use("read", "Read", {"file_path": "src/main.py"}), _result("read"),
        _use("test", "Bash", {"command": "pytest"}), _result("test", "5 passed"),
        _use("git", "Bash", {"command": "git status"}), _result("git"),
    )))
    session.finish(0)
    details = _tool_details(tmp_path)
    assert len(details) == 6 and all(detail is None for _, _, detail in details)


@pytest.mark.parametrize(("harness", "events"), [
    ("claude", [_use("g", "Grep", {"pattern": "secret", "path": "src/main.py"}), _result("g"),
                _use("l", "Glob", {"pattern": "src/*.py", "path": "src"}), _result("l"),
                _use("w", "WebSearch", {"query": "how to"}), _result("w"),
                _use("a", "Agent", {"prompt": "read src/main.py"}), _result("a"),
                _use("t", "TodoWrite", {"todos": []}), _result("t")]),
    ("codex", [{"type": "item.started", "item": {"id": "m", "type": "mcp_tool_call", "server": "gh",
                                                  "tool": "read", "arguments": {"path": "src/main.py"}}},
               {"type": "item.completed", "item": {"id": "m", "type": "mcp_tool_call", "server": "gh",
                                                    "tool": "read", "status": "completed"}}]),
    ("cursor", [{"type": "tool_call", "subtype": "started", "call_id": "p",
                 "tool_call": {"updateTodosToolCall": {"args": {"todos": []}}}},
                {"type": "tool_call", "subtype": "completed", "call_id": "p",
                 "tool_call": {"updateTodosToolCall": {"result": {"success": {}}}}}]),
])
def test_replay_detail_is_null_for_non_file_non_command_tools(
    tmp_path: Path, harness: str, events: list[dict],
) -> None:
    session, _, _, _ = _session(tmp_path, harness=harness)
    session.summary.checkout_root = _checkout(tmp_path)
    session.consume(io.BytesIO(_stream(*events)))
    session.finish(0)
    details = _tool_details(tmp_path)
    assert details and all(kind in ("tool_start", "tool_end") and detail is None for kind, _, detail in details)
    assert {kind for kind, _, _ in details} == {"tool_start", "tool_end"}


def test_replay_detail_leaves_sqlite_steps_with_fixed_labels(tmp_path: Path) -> None:
    session, db, _, _ = _session(tmp_path)
    session.summary.checkout_root = _checkout(tmp_path)
    session.consume(io.BytesIO(_stream(
        _use("read", "Read", {"file_path": "src/main.py"}), _result("read", "body"),
        _use("run", "Bash", {"command": "git status"}), _result("run", "clean"),
    )))
    session.finish(0)
    steps = json.loads(_row(db)["steps"])
    assert [(step["kind"], step["label"], step["status"]) for step in steps] == [
        ("tool", "Read", "ok"), ("command", "command", "ok"),
    ]
    assert all(set(step) == {"at", "kind", "status", "label"} for step in steps)
    starts = [event for event in _replay(tmp_path) if event["kind"] == "tool_start"]
    ends = [event for event in _replay(tmp_path) if event["kind"] == "tool_end"]
    assert [(e["title"], e["status"], e["detail"]) for e in starts] == [
        ("Read", "running", "src/main.py"), ("command", "running", "git"),
    ]
    assert [(e["title"], e["status"], e["output_preview"], e["detail"]) for e in ends] == [
        ("Read", "ok", "body", "src/main.py"), ("command", "ok", "clean", "git"),
    ]
    assert [e["call_id"] for e in starts] == [e["call_id"] for e in ends] == ["read", "run"]


def test_replay_write_failure_keeps_raw_log_and_handoff(tmp_path: Path, monkeypatch) -> None:
    session, db, out, messages = _session(tmp_path)
    original_write = os.write
    replay_fd = session.replay.log._fd
    replay_writes = 0

    def failing_write(fd, data):
        nonlocal replay_writes
        if fd != replay_fd:
            return original_write(fd, data)
        replay_writes += 1
        if replay_writes == 2:
            return original_write(fd, data[:5])
        if replay_writes == 3:
            raise OSError("injected replay write failure")
        return original_write(fd, data)

    monkeypatch.setattr(os, "write", failing_write)
    stream = _stream(_assistant("first"), _assistant("second"),
                     {"type": "result", "subtype": "success", "result": "ORCH-HANDOFF: 42"})
    session.consume(io.BytesIO(stream))
    session.finish(0)
    assert [event["text"] for event in _replay(tmp_path)] == ["first"]
    assert _row(db)["replay_dir"] is None
    assert _row(db)["exit_code"] == 0 and _row(db)["events"] == 3
    assert (tmp_path / "state" / "events.jsonl").read_bytes() == stream
    assert out.getvalue() == b"ORCH-HANDOFF: 42\n"
    assert len(messages) == 1 and "replay log off" in messages[0]


def test_replay_assistant_snapshot_never_publishes_unscrubbed_delta_prefix(tmp_path: Path) -> None:
    session, _, _, _ = _session(tmp_path, harness="cursor", environ={"API_KEY": ENV_SECRET})
    session.consume(io.BytesIO(_stream(
        _assistant("text " + ENV_SECRET[:9], delta=True),
        _assistant("text " + ENV_SECRET),
    )))
    session.finish(0)
    assert [event["text"] for event in _replay(tmp_path)] == ["text [redacted-env]"]


def test_replay_same_job_starts_new_sequence_and_drops_old_backup(tmp_path: Path) -> None:
    session, _, _, _ = _session(tmp_path, max_bytes=200)
    session.consume(io.BytesIO(_stream(*[_assistant("message " + str(n)) for n in range(20)])))
    session.finish(0)
    assert (tmp_path / "state" / "stream.jsonl.1").exists()
    session, _, _, _ = _session(tmp_path)
    session.consume(io.BytesIO(_stream(_assistant("new run"))))
    session.finish(0)
    assert not (tmp_path / "state" / "stream.jsonl.1").exists()
    assert [(event["seq"], event["text"]) for event in _replay(tmp_path)] == [(1, "new run")]


BOT = "claude-bot"
JOB = "job-abc"
SERVER_PATH = ROOT / "deploy" / "factory-dashboard-http.py"


@pytest.fixture
def replay_base():
    base = Path(tempfile.mkdtemp(prefix="replay-", dir="/tmp")).resolve()
    base.chmod(0o755)
    yield base
    shutil.rmtree(base)


def _shared_root(base: Path) -> Path:
    root = base / "replay"
    root.mkdir()
    root.chmod(0o755)
    (root / BOT).mkdir()
    (root / BOT).chmod(0o750)
    return root


def _run_with_root(
    tmp_path: Path,
    root: object,
    *,
    job_id: str = JOB,
    state: Path | None = None,
    environ: dict | None = None,
    max_log_bytes: int = telemetry.MAX_LOG_BYTES,
    messages: int = 20,
) -> tuple[dict | None, list[str]]:
    db = tmp_path / "orch.db"
    log: list[str] = []
    env = {"ORCH_JOB_STATE_DIR": str(state or tmp_path / "state"), **(environ or {})}
    if root is not None:
        env[telemetry.REPLAY_ROOT_ENV] = str(root)
    session = start_session(
        connect=lambda: sqlite3.connect(db), database=db, job_id=job_id, bot=BOT, repo="acme/widgets",
        command=["claude", "-p", "go"], log=log.append, environ=env, stdout=io.BytesIO(),
        max_log_bytes=max_log_bytes,
    )
    if session is None:
        return None, log
    session.consume(io.BytesIO(_stream(*[_assistant("message " + str(n)) for n in range(messages)])))
    session.finish(0)
    return _row(db, job_id), log


def _records(directory: Path) -> list[dict]:
    files = [directory / "stream.jsonl.1", directory / "stream.jsonl"]
    return [json.loads(line) for file in files if file.exists() for line in file.read_text().splitlines()]


def _mode(path: Path) -> int:
    return stat.S_IMODE(path.lstat().st_mode)


def _other_group(path: Path) -> int:
    current = path.stat().st_gid
    probe = path.parent / "group-probe"
    probe.touch()
    try:
        for gid in os.getgroups():
            if gid == current:
                continue
            try:
                os.chown(probe, -1, gid)
            except OSError:
                continue
            return gid
    finally:
        probe.unlink()
    pytest.skip("needs a second usable group")


def _tree(top: Path) -> set[Path]:
    return {Path(base) / name for base, dirs, files in os.walk(top) for name in (*dirs, *files)}


@pytest.mark.parametrize("value", [None, ""])
def test_replay_stays_private_when_replay_root_is_unset_or_empty(tmp_path: Path, value) -> None:
    row, log = _run_with_root(tmp_path, value)
    state = tmp_path / "state"
    assert row["replay_dir"] == str(state)
    assert _mode(state) == 0o700
    assert _mode(state / "stream.jsonl") == 0o600
    assert [event["seq"] for event in _records(state)] == list(range(1, 21))
    assert not [line for line in log if "replay" in line]


def test_replay_root_publishes_only_the_normalized_stream(tmp_path: Path, replay_base: Path) -> None:
    root = _shared_root(replay_base)
    row, log = _run_with_root(tmp_path, root)
    job = root / BOT / JOB
    stream_file = job / "stream.jsonl"
    assert row["replay_dir"] == str(root / BOT / JOB) == f"{root}/{BOT}/{JOB}"
    assert _mode(stream_file) == 0o640 and stream_file.stat().st_nlink == 1
    assert _mode(job) & ~stat.S_ISGID == 0o750
    assert stream_file.stat().st_gid == job.stat().st_gid == (root / BOT).stat().st_gid
    state = tmp_path / "state"
    assert sorted(path.name for path in state.iterdir()) == ["events.jsonl"]
    assert _mode(state) == 0o700 and _mode(state / "events.jsonl") == 0o600
    assert not list(root.rglob("events.jsonl*"))
    events = _records(job)
    assert [event["seq"] for event in events] == list(range(1, 21))
    no_secret(events)
    assert not [line for line in log if "replay" in line]

    spec = importlib.util.spec_from_file_location("factory_dashboard_http_replay", SERVER_PATH)
    server = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(server)

    class Source:
        def replay_metadata(self, job_id: str):
            return (row["replay_dir"], row["finished_at"]) if job_id == JOB else None

    source = server._ReplaySource(Source(), root)
    try:
        with source.open(JOB) as replay:
            assert replay is not None and replay.current is not None
            assert [json.loads(line)["seq"] for line in replay.current.read().splitlines()] == list(range(1, 21))
    finally:
        source.close()


@pytest.mark.parametrize("value", [
    "replay", "/srv/../replay", "/srv/replay/", "/srv//replay", "/srv/./replay", "/srv\\replay", "/srv\0replay",
    "/srv/replay", "/srv/factory/replay",
])
def test_replay_root_accepts_exactly_the_paths_the_dashboard_accepts(tmp_path: Path, value: str) -> None:
    spec = importlib.util.spec_from_file_location("factory_dashboard_http_paths", SERVER_PATH)
    server = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(server)
    target = telemetry.replay_target(JOB, BOT, tmp_path / "state", {
        telemetry.REPLAY_ROOT_ENV: value, "HOME": str(tmp_path / "home"),
    })
    assert (target.refused is None) == (server._absolute_path(value) is not None)


def test_replay_root_rotation_keeps_both_generations_group_readable(tmp_path: Path, replay_base: Path) -> None:
    root = _shared_root(replay_base)
    row, _ = _run_with_root(tmp_path, root, max_log_bytes=200)
    job = root / BOT / JOB
    generations = sorted(job.glob("stream.jsonl*"))
    assert [path.name for path in generations] == ["stream.jsonl", "stream.jsonl.1"]
    for path in generations:
        info = path.stat()
        assert _mode(path) == 0o640 and info.st_nlink == 1 and info.st_size <= 200
        assert info.st_gid == (root / BOT).stat().st_gid
    seq = [event["seq"] for event in _records(job)]
    assert seq == list(range(seq[0], 21))
    assert row["replay_dir"] == str(job)
    raw = sorted((tmp_path / "state").glob("events.jsonl*"))
    assert [path.name for path in raw] == ["events.jsonl", "events.jsonl.1"]
    assert {_mode(path) for path in raw} == {0o600}


def test_replay_root_files_take_the_producer_directory_group(tmp_path: Path, replay_base: Path) -> None:
    root = _shared_root(replay_base)
    gid = _other_group(root / BOT)
    os.chown(root / BOT, -1, gid)
    (root / BOT).chmod(0o2750)
    row, log = _run_with_root(tmp_path, root, max_log_bytes=200)
    job = root / BOT / JOB
    assert row["replay_dir"] == str(job), log
    assert job.stat().st_gid == gid
    for path in job.glob("stream.jsonl*"):
        assert path.stat().st_gid == gid and _mode(path) == 0o640


def _symlinked_root(root: Path) -> str:
    (root.parent / "root-link").symlink_to(root)
    return str(root.parent / "root-link")


def _root_under_private_parent(tmp_path: Path) -> str:
    parent = tmp_path / "private"
    parent.mkdir()
    parent.chmod(0o700)
    return str(_shared_root(parent))


def _symlinked_bot(tmp_path: Path, root: Path) -> None:
    (root / BOT).rename(root / "real-bot")
    (root / BOT).symlink_to(root / "real-bot")


def _job_dir(root: Path, mode: int = 0o750) -> Path:
    job = root / BOT / JOB
    job.mkdir()
    job.chmod(mode)
    return job


def _symlinked_stream(tmp_path: Path, root: Path) -> None:
    target = tmp_path / "elsewhere"
    target.write_text("untouched\n")
    (_job_dir(root) / "stream.jsonl").symlink_to(target)


def _hardlinked_stream(tmp_path: Path, root: Path) -> None:
    job = _job_dir(root)
    (job / "stream.jsonl").write_text("old\n")
    os.link(job / "stream.jsonl", job / "second-link")


def _foreign_group_stream(tmp_path: Path, root: Path, monkeypatch) -> None:
    gid = _other_group(root / BOT)
    stream_file = _job_dir(root) / "stream.jsonl"
    stream_file.write_text("old\n")
    stream_file.chmod(0o600)
    os.chown(stream_file, -1, gid)

    def refuse(*args):
        raise PermissionError(1, "Operation not permitted")

    monkeypatch.setattr(os, "fchown", refuse)


FAIL_CLOSED = {
    "relative root": lambda tmp, root, mp: {"root": "replay"},
    "dot-dot root": lambda tmp, root, mp: {"root": f"{root}/../replay"},
    "trailing slash": lambda tmp, root, mp: {"root": f"{root}/"},
    "missing root": lambda tmp, root, mp: {"root": f"{root}-missing"},
    "symlinked root": lambda tmp, root, mp: {"root": _symlinked_root(root)},
    "group-writable root": lambda tmp, root, mp: root.chmod(0o775),
    "root 0700": lambda tmp, root, mp: root.chmod(0o700),
    "root 0711": lambda tmp, root, mp: root.chmod(0o711),
    "root 0705 in the bot dir's group": lambda tmp, root, mp: root.chmod(0o705),
    "root under a private parent": lambda tmp, root, mp: {"root": _root_under_private_parent(tmp)},
    "parent 0711": lambda tmp, root, mp: root.parent.chmod(0o711),
    "parent 0715 in the bot dir's group": lambda tmp, root, mp: root.parent.chmod(0o715),
    "root is home": lambda tmp, root, mp: {"environ": {"HOME": str(root)}},
    "root above home": lambda tmp, root, mp: {"environ": {"HOME": str(root / BOT / "home")}},
    "missing bot dir": lambda tmp, root, mp: (root / BOT).rmdir(),
    "symlinked bot dir": lambda tmp, root, mp: _symlinked_bot(tmp, root),
    "bot dir 0700": lambda tmp, root, mp: (root / BOT).chmod(0o700),
    "bot dir 0770": lambda tmp, root, mp: (root / BOT).chmod(0o770),
    "bot dir 0755": lambda tmp, root, mp: (root / BOT).chmod(0o755),
    "bot dir of another owner": lambda tmp, root, mp: mp.setattr(os, "geteuid", lambda: os.getuid() + 1),
    "job id ../x": lambda tmp, root, mp: {"job_id": "../x"},
    "job id a/b": lambda tmp, root, mp: {"job_id": "a/b"},
    "job id .": lambda tmp, root, mp: {"job_id": "."},
    "job id .hid": lambda tmp, root, mp: {"job_id": ".hid"},
    "job id of 65 chars": lambda tmp, root, mp: {"job_id": "j" * 65},
    "earlier job dir 0700": lambda tmp, root, mp: _job_dir(root, 0o700) and None,
    "symlinked stream": lambda tmp, root, mp: _symlinked_stream(tmp, root),
    "hardlinked stream": lambda tmp, root, mp: _hardlinked_stream(tmp, root),
    "umask 077": lambda tmp, root, mp: {"umask": 0o077},
    "state dir inside root": lambda tmp, root, mp: {"state": root / BOT / "state"},
    "fchown refused": lambda tmp, root, mp: _foreign_group_stream(tmp, root, mp),
}


@pytest.mark.parametrize("case", FAIL_CLOSED)
def test_replay_root_fails_closed(tmp_path: Path, replay_base: Path, monkeypatch, case: str) -> None:
    root = _shared_root(replay_base)
    options = FAIL_CLOSED[case](tmp_path, root, monkeypatch) or {}
    state = options.get("state", tmp_path / "state")
    before = _tree(tmp_path) | _tree(replay_base)
    old_umask = os.umask(options.get("umask", 0o022))
    try:
        row, log = _run_with_root(
            tmp_path, options.get("root", root), job_id=options.get("job_id", JOB), state=state,
            environ=options.get("environ"), messages=1,
        )
    finally:
        os.umask(old_umask)
    assert row["replay_dir"] is None
    assert len([line for line in log if "replay log off" in line]) == 1, log
    assert not (state / "stream.jsonl").exists()
    assert "message 0" in (state / "events.jsonl").read_text()
    assert row["events"] == 1
    created = {path for path in (_tree(tmp_path) | _tree(replay_base)) - before
               if not path.is_relative_to(state) and not path.name.startswith("orch.db")}
    assert all(path.is_relative_to(root / BOT) and not path.is_symlink() for path in created), created
    if case == "missing bot dir":
        assert not (root / BOT).exists()
    if case == "symlinked stream":
        assert (tmp_path / "elsewhere").read_text() == "untouched\n"
    if case == "hardlinked stream":
        assert (root / BOT / JOB / "second-link").read_text() == "old\n"
    if case == "fchown refused":
        assert _mode(root / BOT / JOB / "stream.jsonl") == 0o600


@pytest.mark.parametrize("mode", [0o755, 0o750, 0o705])
def test_replay_root_publishes_when_the_reader_can_open_the_root(tmp_path: Path, replay_base: Path, mode: int) -> None:
    root = _shared_root(replay_base)
    if mode == 0o705:
        os.chown(root, -1, _other_group(root / BOT))
    root.chmod(mode)
    row, log = _run_with_root(tmp_path, root, messages=1)
    assert row["replay_dir"] == str(root / BOT / JOB), log


@pytest.mark.skipif(os.geteuid() == 0, reason="root bypasses directory permissions")
@pytest.mark.parametrize("mode", [0o755, 0o750, 0o711, 0o715, 0o751, 0o705], ids=oct)
def test_replay_root_publishes_only_when_the_dashboard_reader_can_open_every_parent(
    tmp_path: Path, replay_base: Path, mode: int,
) -> None:
    spec = importlib.util.spec_from_file_location("factory_dashboard_http_parents", SERVER_PATH)
    server = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(server)
    root = _shared_root(replay_base)
    assert replay_base.stat().st_gid == (root / BOT).stat().st_gid
    replay_base.chmod(mode)
    row, log = _run_with_root(tmp_path, root, messages=1)
    replay_base.chmod((mode & 0o070) << 3)
    try:
        os.close(server.open_replay_root(root))
        opened = True
    except server.ConfigError:
        opened = False
    finally:
        replay_base.chmod(0o755)
    assert (row["replay_dir"] is not None) == opened, (oct(mode), log)
    assert row["events"] == 1 and "message 0" in (tmp_path / "state" / "events.jsonl").read_text()


def test_replay_root_same_job_rerun_restarts_sequence_and_drops_backup(tmp_path: Path, replay_base: Path) -> None:
    root = _shared_root(replay_base)
    job = root / BOT / JOB
    _run_with_root(tmp_path, root, max_log_bytes=200)
    assert (job / "stream.jsonl.1").exists()
    gid = job.stat().st_gid
    row, _ = _run_with_root(tmp_path, root, messages=2)
    assert not (job / "stream.jsonl.1").exists()
    assert [event["seq"] for event in _records(job)] == [1, 2]
    assert row["replay_dir"] == str(job)
    assert _mode(job / "stream.jsonl") == 0o640 and (job / "stream.jsonl").stat().st_gid == gid
    assert _mode(job) & ~stat.S_ISGID == 0o750 and job.stat().st_gid == gid


def test_replay_root_counters_and_off_publish_nothing(tmp_path: Path, replay_base: Path) -> None:
    root = _shared_root(replay_base)
    row, _ = _run_with_root(tmp_path, root, environ={"ORCH_TELEMETRY": "counters"})
    assert row["replay_dir"] is None
    assert not list((root / BOT).iterdir())
    assert "message 0" in (tmp_path / "state" / "events.jsonl").read_text()
    off_state = tmp_path / "off-state"
    row, _ = _run_with_root(tmp_path, root, state=off_state, environ={"ORCH_TELEMETRY": "off"})
    assert row is None
    assert not off_state.exists() and not list((root / BOT).iterdir())


def _stored(db: Path, job_id: str = "job-abc") -> dict | None:
    try:
        return _row(db, job_id)
    except (sqlite3.OperationalError, TypeError):
        return None


def _driven(
    tmp_path: Path,
    *,
    wall: float = 10_000.0,
    harness: str = "claude",
    text: bool = True,
    connect=None,
    job_id: str = "job-abc",
    parent_job_id: str | None = None,
):
    state = {"wall": wall, "mono": 0.0}
    armed: list[dict] = []

    def schedule(delay: float, fn):
        slot = {"delay": delay, "fn": fn, "live": True}
        armed.append(slot)

        def cancel() -> None:
            slot["live"] = False

        return cancel

    session, db, out, messages = _session(
        tmp_path,
        harness=harness,
        text=text,
        connect=connect,
        clock=lambda: state["wall"],
        monotonic=lambda: state["mono"],
        schedule=schedule,
        job_id=job_id,
        parent_job_id=parent_job_id,
    )
    return session, db, out, messages, state, armed


EVENT_GAP = 2.0


def test_event_flush_publishes_activity_plan_subagents_and_attention(tmp_path: Path) -> None:
    session, db, _, messages, state, armed = _driven(tmp_path)
    session.consume(io.BytesIO(_stream(_use("plan", "TodoWrite", _todos(("Parse stream", "in_progress"))))))
    row = _stored(db)
    assert row is not None and row["finished_at"] is None
    assert row["live_activity"] == "Doing Parse stream"
    assert json.loads(row["plan"]) == [{"text": "Parse stream", "status": "in_progress"}]
    assert armed == []

    state["mono"] = EVENT_GAP
    session.consume(io.BytesIO(_stream(_use(
        "agent", "Agent",
        {"description": "Find the parser", "subagent_type": "Explore", "prompt": "PROMPT-SENTINEL"},
    ))))
    row = _stored(db)
    assert json.loads(row["subagents"])[0]["kind"] == "Explore"
    assert json.loads(row["subagents"])[0]["description"] == "Find the parser"
    assert "PROMPT-SENTINEL" not in json.dumps(row)
    assert armed == []

    state["mono"] = EVENT_GAP + 0.5
    failures = []
    for ident in (1, 2, 3):
        start, done = _attention_events("claude", ident, "echo same", failed=True, output="nope")
        failures.extend((start, done))
    session.consume(io.BytesIO(_stream(*failures)))
    assert json.loads(_stored(db)["attention"])["looping"] is False
    assert len(armed) == 1 and armed[0]["live"] is True
    state["mono"] = EVENT_GAP * 2
    armed[0]["fn"]()
    assert json.loads(_stored(db)["attention"])["looping"] is True
    assert _stored(db)["finished_at"] is None
    assert messages == []
    session.finish(0)


def test_event_flushes_keep_a_two_second_gap_and_silence_publishes_the_newest(tmp_path: Path) -> None:
    session, db, _, _, state, armed = _driven(tmp_path)
    session.consume(io.BytesIO(_stream(_use("read", "Read", {"file_path": "src/main.py"}))))
    assert _stored(db)["live_activity"] == "Reading"
    assert _stored(db)["events"] == 1
    assert armed == []

    state["mono"] = 0.4
    session.consume(io.BytesIO(_stream(_use("cmd", "Bash", {"command": "pytest -q"}))))
    assert _stored(db)["live_activity"] == "Reading"
    assert _stored(db)["events"] == 1
    assert len(armed) == 1
    assert armed[0]["delay"] == pytest.approx(EVENT_GAP - 0.4)
    assert armed[0]["live"] is True

    state["mono"] = 1.0
    session.consume(io.BytesIO(_stream(_use("plan", "TodoWrite", _todos(("Parse stream", "in_progress"))))))
    assert _stored(db)["live_activity"] == "Reading"
    assert _stored(db)["events"] == 1
    assert len(armed) == 1

    state["mono"] = EVENT_GAP
    armed[0]["fn"]()
    published = _stored(db)
    assert published["live_activity"] == "Doing Parse stream"
    assert published["events"] == 3
    assert published["finished_at"] is None

    session.consume(io.BytesIO(_stream(
        {"type": "assistant", "message": {"id": "m-usage", "usage": {"input_tokens": 10, "output_tokens": 1}}},
    )))
    assert _stored(db)["events"] == published["events"]
    assert _stored(db)["live_activity"] == published["live_activity"]
    assert _stored(db)["updated_at"] == published["updated_at"]
    assert len(armed) == 1
    session.finish(0)


def test_heartbeat_publishes_stuck_and_a_change_still_inside_the_window(tmp_path: Path) -> None:
    session, db, _, _, state, armed = _driven(tmp_path, wall=1_000.0)
    session.consume(io.BytesIO(_stream(_use("read", "Read", {"file_path": "src/main.py"}))))
    assert json.loads(_stored(db)["attention"])["stuck"] is False
    state["mono"] = 0.5
    session.consume(io.BytesIO(_stream(_use("cmd", "Bash", {"command": "echo hi"}))))
    assert _stored(db)["live_activity"] == "Reading"
    assert len(armed) == 1 and armed[0]["live"] is True
    state["wall"] = 1_090.0
    session.flush()
    row = _stored(db)
    assert row["live_activity"] == "Running command"
    assert json.loads(row["attention"])["quiet_seconds"] == 90
    assert json.loads(row["attention"])["stuck"] is True
    assert armed[0]["live"] is False
    assert row["finished_at"] is None
    session.finish(0)


def test_set_paused_writes_a_change_through_the_live_window(tmp_path: Path) -> None:
    session, db, _, messages, state, armed = _driven(tmp_path)
    session.set_paused(True)
    assert json.loads(_stored(db)["attention"])["paused"] is True
    assert armed == []

    state["mono"] = 0.5
    session.set_paused(False)
    assert json.loads(_stored(db)["attention"])["paused"] is True
    assert len(armed) == 1 and armed[0]["delay"] == pytest.approx(EVENT_GAP - 0.5)
    state["mono"] = EVENT_GAP
    armed[0]["fn"]()
    assert json.loads(_stored(db)["attention"])["paused"] is False

    state["mono"], state["wall"] = EVENT_GAP * 3, state["wall"] + 5
    published = _stored(db)
    session.set_paused(False)
    assert _stored(db) == published and len(armed) == 1

    session.finish(0)
    final = _stored(db)
    session.set_paused(True)
    assert _stored(db) == final and len(armed) == 1
    assert json.loads(final["attention"])["paused"] is False
    assert messages == []


_PARSED = dict(zip(telemetry.USAGE_COLUMNS, (500, 0, 50, 0, 0.3, 0)))
_EXPLICIT = dict(zip(telemetry.USAGE_COLUMNS, (900, 100, 90, 0, 1.5, 0)))
_UNKNOWN = dict(zip(telemetry.USAGE_COLUMNS, (0, 0, 0, 1, None, None)))
_PAID_RESULT = {"type": "result", "subtype": "success", "total_cost_usd": 0.3,
                "usage": {"input_tokens": 500, "output_tokens": 50}}


@pytest.mark.parametrize(
    ("parsed", "explicit", "expected"),
    [
        pytest.param(_PARSED, _EXPLICIT, _PARSED, id="parsed-known-stands"),
        pytest.param(_UNKNOWN, _EXPLICIT, _EXPLICIT, id="unknown-takes-explicit-bundle"),
        pytest.param(_UNKNOWN, None, _UNKNOWN, id="unknown-without-explicit"),
    ],
)
def test_reconcile_usage_takes_one_whole_bundle_never_a_sum(parsed, explicit, expected) -> None:
    row = {"job_id": "run-1", **parsed}
    stored = None if explicit is None else json.dumps(explicit)
    assert telemetry.reconcile_usage(row, stored) == {"job_id": "run-1", **expected}
    assert row == {"job_id": "run-1", **parsed}


def _seed_attempt(tmp_path: Path, parent: str | None, explicit: dict | None = None) -> dict:
    session, db, _, messages = _session(tmp_path, job_id="run-1", parent_job_id=parent)
    session.consume(io.BytesIO(_stream(_PAID_RESULT)))
    session.finish(0)
    assert messages == []
    if explicit is not None:
        with sqlite3.connect(db) as connection:
            connection.execute("UPDATE job_telemetry SET explicit_usage = ?", (json.dumps(explicit),))
    return _row(db, "run-1")


@pytest.mark.parametrize(("owner", "intruder"), [("wake-p", "wake-q"), (None, "wake-p")])
def test_a_session_never_writes_over_a_row_another_parent_owns(tmp_path: Path, owner, intruder) -> None:
    seeded = _seed_attempt(tmp_path, owner)
    session, db, _, messages, _, armed = _driven(tmp_path, job_id="run-1", parent_job_id=intruder)
    write = session._write
    writes = []
    session._write = lambda *args, **kwargs: writes.append(kwargs) or write(*args, **kwargs)
    session.consume(io.BytesIO(_stream(_use("read", "Read", {"file_path": "src/main.py"}))))
    assert len(writes) == 1 and armed == []
    session.consume(io.BytesIO(_stream(_use("agent", "Agent", {"description": "Find it", "subagent_type": "Explore", "prompt": "p"}))))
    assert len(writes) == 1 and len(armed) == 1
    assert write(0, finished=True) == "refused"
    session.finish(0)
    assert _row(db, "run-1") == seeded
    assert len(messages) == 1


def _orchestrator_session(tmp_path: Path, messages: list[str]):
    session = start_session(
        connect=lambda: sqlite3.connect(tmp_path / "orch.db"),
        database=tmp_path / "orch.db",
        job_id="run-1",
        bot="orchestrator",
        repo="acme/widgets",
        command=[sys.executable, "stub.py"],
        log=messages.append,
        environ={},
        stdout=io.BytesIO(),
        parent_job_id="wake-p",
    )
    assert session is not None and session.harness == "other"
    return session


def test_start_session_writes_its_parent(tmp_path: Path) -> None:
    messages: list[str] = []
    session = _orchestrator_session(tmp_path, messages)
    session.flush()
    session.finish(0)
    assert _row(tmp_path / "orch.db", "run-1")["parent_job_id"] == "wake-p"


def test_start_session_leaves_a_worker_row_with_its_id_untouched(tmp_path: Path) -> None:
    seeded = _seed_attempt(tmp_path, None)
    messages: list[str] = []
    session = _orchestrator_session(tmp_path, messages)
    session.consume(io.BytesIO(_stream(_use("read", "Read", {"file_path": "src/main.py"}))))
    session.flush()
    session.finish(0)
    assert _row(tmp_path / "orch.db", "run-1") == seeded
    assert messages[1:] == ["telemetry: run run-1 belongs to a worker, not written"]
    assert messages[0].startswith("telemetry: stream flags")


def test_an_other_session_keeps_its_parents_stored_harness(tmp_path: Path) -> None:
    _seed_attempt(tmp_path, "wake-p")
    with sqlite3.connect(tmp_path / "orch.db") as connection:
        connection.execute("UPDATE job_telemetry SET harness = 'codex' WHERE job_id = 'run-1'")
    session, db, _, messages, state, _ = _driven(tmp_path, harness="other", job_id="run-1", parent_job_id="wake-p")
    session.consume(io.BytesIO(_stream(_use("read", "Read", {"file_path": "src/main.py"}))))
    assert _row(db, "run-1")["live_activity"] == "Reading"
    assert _row(db, "run-1")["harness"] == "codex"
    state["wall"] += 30
    session.flush()
    assert _row(db, "run-1")["harness"] == "codex"
    session.finish(0)
    final = _row(db, "run-1")
    assert final["harness"] == "codex"
    assert final["exit_code"] == 0 and final["finished_at"] is not None
    assert messages == []


def test_explicit_usage_survives_every_live_flush_of_its_own_parent(tmp_path: Path) -> None:
    explicit = json.dumps(_EXPLICIT)
    _seed_attempt(tmp_path, "wake-p", _EXPLICIT)
    session, db, _, messages, state, _ = _driven(tmp_path, job_id="run-1", parent_job_id="wake-p")
    session.consume(io.BytesIO(_stream(_use("read", "Read", {"file_path": "src/main.py"}))))
    assert _row(db, "run-1")["live_activity"] == "Reading"
    assert _row(db, "run-1")["explicit_usage"] == explicit
    state["wall"] += 30
    session.flush()
    assert _row(db, "run-1")["explicit_usage"] == explicit
    session.finish(0)
    final = _row(db, "run-1")
    assert final["explicit_usage"] == explicit
    assert {name: final[name] for name in telemetry.USAGE_COLUMNS} == _EXPLICIT
    assert messages == []


def test_a_late_event_flush_cannot_replace_the_final_row(tmp_path: Path) -> None:
    session, db, _, _, state, armed = _driven(tmp_path)
    session.consume(io.BytesIO(_stream(_use("read", "Read", {"file_path": "src/main.py"}))))
    state["mono"] = 0.5
    session.consume(io.BytesIO(_stream(_use("cmd", "Bash", {"command": "echo hi"}))))
    assert _stored(db)["live_activity"] == "Reading"
    assert _stored(db)["finished_at"] is None
    late = armed[0]["fn"]
    session.finish(0)
    final = _stored(db)
    assert final["exit_code"] == 0 and final["finished_at"] is not None
    assert final["live_activity"] == "Running command"
    late()
    again = _stored(db)
    assert again["finished_at"] == final["finished_at"]
    assert again["exit_code"] == final["exit_code"] == 0
    assert again["exit_reason"] == final["exit_reason"]
    assert again["updated_at"] == final["updated_at"]


def test_event_flush_errors_leave_the_stream_and_the_handoff_intact(tmp_path: Path) -> None:
    def broken() -> sqlite3.Connection:
        raise sqlite3.OperationalError("database is locked")

    session, _, out, messages, _, _ = _driven(tmp_path, connect=broken)
    stream = _stream(
        _use("read", "Read", {"file_path": "src/main.py"}),
        "not json, still drained",
        {"type": "result", "subtype": "success", "result": "Done.\nORCH-HANDOFF: 99\n"},
    )
    session.consume(io.BytesIO(stream))
    session.finish(0)
    assert out.getvalue() == b"not json, still drained\nORCH-HANDOFF: 99\n"
    assert (tmp_path / "state" / "events.jsonl").read_bytes() == stream
    assert len(messages) == 1
    assert messages[0].startswith("telemetry: summary not written")
    assert "database is locked" in messages[0]


class _ForeignGate:
    def __init__(self) -> None:
        self._inner = threading.Lock()
        self._owner = threading.get_ident()
        self.hold = False
        self.blocked = threading.Event()
        self.allow = threading.Event()

    def __enter__(self):
        if threading.get_ident() != self._owner and self.hold:
            self.blocked.set()
            assert self.allow.wait(5)
            self.hold = False
        assert self._inner.acquire(timeout=5)
        return self

    def __exit__(self, *exc) -> None:
        self._inner.release()


class _AuditConnection:
    def __init__(self, inner: sqlite3.Connection, audit: list[tuple], state: dict) -> None:
        self._inner = inner
        self._audit = audit
        self._state = state

    def execute(self, sql, parameters=()):
        if isinstance(sql, str) and sql.startswith("INSERT OR REPLACE INTO job_telemetry"):
            values = tuple(parameters)
            columns = telemetry.COLUMNS
            self._audit.append((
                self._state["mono"],
                values[columns.index("updated_at")],
                values[columns.index("live_activity")],
                values[columns.index("events")],
            ))
        return self._inner.execute(sql, parameters)

    def __enter__(self):
        self._inner.__enter__()
        return self

    def __exit__(self, exc_type, exc, tb):
        return self._inner.__exit__(exc_type, exc, tb)

    def close(self) -> None:
        self._inner.close()

    def __getattr__(self, name):
        return getattr(self._inner, name)


def _pause_dispatched_flush(tmp_path: Path):
    state = {"wall": 1000.0, "mono": 0.0}
    audit: list[tuple] = []
    timers: list[threading.Timer] = []
    gate = _ForeignGate()

    def connect() -> _AuditConnection:
        return _AuditConnection(sqlite3.connect(tmp_path / "orch.db"), audit, state)

    def schedule(delay: float, fn):
        timer = threading.Timer(delay, fn)
        timer.daemon = True
        timers.append(timer)
        timer.start()
        return timer.cancel

    session, _, _, messages = _session(
        tmp_path,
        connect=connect,
        clock=lambda: state["wall"],
        monotonic=lambda: state["mono"],
        schedule=schedule,
    )
    session._lock = gate
    session.consume(io.BytesIO(_stream(_use("read", "Read", {"file_path": "src/main.py"}))))
    gate.hold = True
    state["mono"] = 1.9
    session.consume(io.BytesIO(_stream(_use("cmd", "Bash", {"command": "echo hi"}))))
    assert len(timers) == 1
    assert gate.blocked.wait(5)
    return session, state, audit, timers[0], gate, messages


def test_a_dispatched_timer_does_not_write_again_after_the_reader(tmp_path: Path) -> None:
    session, state, audit, timer, gate, messages = _pause_dispatched_flush(tmp_path)
    state["mono"] = 2.0
    state["wall"] = 1002.0
    session.consume(io.BytesIO(_stream(_use("plan", "TodoWrite", _todos(("Parse stream", "in_progress"))))))
    gate.allow.set()
    timer.join(5)
    assert not timer.is_alive()
    assert audit == [
        (0.0, 1000.0, "Reading", 1),
        (2.0, 1002.0, "Doing Parse stream", 3),
    ]
    assert [audit[index + 1][0] - audit[index][0] for index in range(len(audit) - 1)] == [2.0]
    assert messages == []
    session.finish(0)


def test_a_dispatched_timer_does_not_write_again_after_a_heartbeat(tmp_path: Path) -> None:
    session, state, audit, timer, gate, messages = _pause_dispatched_flush(tmp_path)
    state["mono"] = 2.0
    state["wall"] = 1002.0
    session.flush()
    gate.allow.set()
    timer.join(5)
    assert not timer.is_alive()
    assert audit == [
        (0.0, 1000.0, "Reading", 1),
        (2.0, 1002.0, "Running command", 2),
    ]
    assert messages == []
    session.finish(0)


class _BlockingConnection:
    def __init__(self, inner: sqlite3.Connection, gate: dict) -> None:
        self._inner = inner
        self._gate = gate

    def execute(self, sql, parameters=()):
        if isinstance(sql, str) and sql.startswith("BEGIN IMMEDIATE"):
            with self._gate["lock"]:
                self._gate["begins"].append(time.monotonic())
                if len(self._gate["begins"]) >= 2:
                    self._gate["second"].set()
        return self._inner.execute(sql, parameters)

    def __enter__(self):
        self._inner.__enter__()
        return self

    def __exit__(self, exc_type, exc, tb):
        return self._inner.__exit__(exc_type, exc, tb)

    def close(self) -> None:
        self._inner.close()
        with self._gate["lock"]:
            self._gate["closed"] += 1

    def __getattr__(self, name):
        return getattr(self._inner, name)


def test_a_timer_blocked_on_sqlite_keeps_event_writes_two_seconds_apart(tmp_path: Path) -> None:
    db = tmp_path / "orch.db"
    setup = sqlite3.connect(db, timeout=BUSY_TIMEOUT_SECONDS)
    telemetry.ensure_table(setup)
    setup.execute(
        "CREATE TABLE telemetry_write_audit (at REAL NOT NULL, events INTEGER NOT NULL, activity TEXT)"
    )
    setup.execute(
        """
        CREATE TRIGGER telemetry_write_audit_insert
        AFTER INSERT ON job_telemetry
        BEGIN
            INSERT INTO telemetry_write_audit(at, events, activity)
            VALUES (audit_mono(), NEW.events, NEW.live_activity);
        END
        """
    )
    setup.commit()
    setup.close()

    gate = {"lock": threading.Lock(), "begins": [], "second": threading.Event(), "started": 0, "closed": 0}

    def connect() -> _BlockingConnection:
        connection = sqlite3.connect(db, timeout=BUSY_TIMEOUT_SECONDS)
        connection.execute(f"PRAGMA busy_timeout = {int(BUSY_TIMEOUT_SECONDS * 1000)}")
        connection.create_function("audit_mono", 0, time.monotonic)
        with gate["lock"]:
            gate["started"] += 1
        return _BlockingConnection(connection, gate)

    session, _, _, messages = _session(tmp_path, connect=connect, clock=time.time)
    session.consume(io.BytesIO(_stream(_use("read", "Read", {"file_path": "src/main.py"}))))
    assert _stored(db)["live_activity"] == "Reading"
    assert _stored(db)["events"] == 1

    held = threading.Event()
    release = threading.Event()

    def hold_write_lock() -> None:
        holder = sqlite3.connect(db, timeout=BUSY_TIMEOUT_SECONDS, isolation_level=None)
        holder.execute(f"PRAGMA busy_timeout = {int(BUSY_TIMEOUT_SECONDS * 1000)}")
        holder.execute("BEGIN IMMEDIATE")
        held.set()
        assert release.wait(20)
        holder.execute("ROLLBACK")
        holder.close()

    locker = threading.Thread(target=hold_write_lock, daemon=True)
    locker.start()
    assert held.wait(5)
    session.consume(io.BytesIO(_stream(_use("cmd", "Bash", {"command": "echo hi"}))))
    assert _stored(db)["live_activity"] == "Reading"
    assert _stored(db)["events"] == 1
    assert gate["second"].wait(8)

    time.sleep(2.1)
    todo_done = threading.Event()

    def send_todo() -> None:
        session.consume(io.BytesIO(_stream(_use("plan", "TodoWrite", _todos(("Publish the row", "in_progress"))))))
        todo_done.set()

    writer = threading.Thread(target=send_todo, daemon=True)
    writer.start()
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline and not todo_done.is_set():
        with gate["lock"]:
            if len(gate["begins"]) >= 3:
                break
        time.sleep(0.01)
    release.set()
    assert todo_done.wait(15)
    writer.join(5)
    locker.join(5)
    settle = time.monotonic() + 10
    while time.monotonic() < settle:
        with gate["lock"]:
            idle = gate["started"] >= 2 and gate["closed"] == gate["started"]
        if idle:
            break
        time.sleep(0.02)
    time.sleep(0.2)
    with gate["lock"]:
        assert gate["closed"] == gate["started"]

    with sqlite3.connect(db, timeout=BUSY_TIMEOUT_SECONDS) as connection:
        audit = connection.execute(
            "SELECT at, events, activity FROM telemetry_write_audit ORDER BY rowid"
        ).fetchall()
    gaps = [audit[index + 1][0] - audit[index][0] for index in range(len(audit) - 1)]
    assert audit, "event writes never committed"
    assert all(gap >= EVENT_GAP for gap in gaps), audit
    assert audit[-1][1:] == (3, "Doing Publish the row")
    row = _stored(db)
    assert row["events"] == 3
    assert row["live_activity"] == "Doing Publish the row"
    assert row["finished_at"] is None
    assert messages == []
    session.finish(0)


def test_a_delayed_event_write_keeps_the_heartbeat_time_and_attention(tmp_path: Path) -> None:
    from lib.dashboard import collect_snapshot, write_snapshot_pages
    from tests.test_dashboard import seeded
    from tests.dashboard_test_support import _running, _strict

    db, log = seeded(tmp_path)
    started = threading.Event()
    release = threading.Event()
    calls = {"n": 0}

    def connect() -> sqlite3.Connection:
        calls["n"] += 1
        if calls["n"] == 1:
            started.set()
            assert release.wait(5)
        return sqlite3.connect(db)

    session, _, _, messages, state, _armed = _driven(
        tmp_path, wall=1000.0, connect=connect, job_id="r-codex-review",
    )
    reader = threading.Thread(
        target=lambda: session.consume(io.BytesIO(_stream(_use("read", "Read", {"file_path": "src/main.py"}))))
    )
    reader.start()
    assert started.wait(5)
    state["wall"] = 1010.0
    state["mono"] = 10.0
    session.flush()
    heartbeat = _stored(db, "r-codex-review")
    assert heartbeat["updated_at"] == 1010.0
    assert json.loads(heartbeat["attention"])["quiet_seconds"] == 10
    assert heartbeat["elapsed_seconds"] == 10.0
    state["wall"] = 1000.0
    release.set()
    reader.join(5)
    assert not reader.is_alive()
    row = _stored(db, "r-codex-review")
    assert row["updated_at"] == 1010.0
    assert json.loads(row["attention"])["quiet_seconds"] == 10
    assert json.loads(row["attention"])["stuck"] is False
    assert row["elapsed_seconds"] == 10.0
    assert row["finished_at"] is None
    assert messages == []
    status = write_snapshot_pages(tmp_path / "out", collect_snapshot(db, log, now=1010.0))[0]
    item = _running(_strict(status.read_text()))["13"]["telemetry"]
    assert item["attention"]["quiet_seconds"] == 10
    assert item["updated_age_seconds"] == 0
    session.finish(0)


def test_a_delayed_live_writer_keeps_the_heartbeat_time_and_attention(tmp_path: Path) -> None:
    db = tmp_path / "orch.db"
    started = threading.Event()
    release = threading.Event()
    calls = {"n": 0}

    def connect() -> sqlite3.Connection:
        calls["n"] += 1
        if calls["n"] == 2:
            started.set()
            assert release.wait(5)
        return sqlite3.connect(db)

    session, _, _, messages, state, armed = _driven(tmp_path, wall=1000.0, connect=connect)
    session.consume(io.BytesIO(_stream(_use("read", "Read", {"file_path": "src/main.py"}))))
    state["mono"] = 0.5
    session.consume(io.BytesIO(_stream(_use("cmd", "Bash", {"command": "echo hi"}))))
    assert len(armed) == 1 and armed[0]["live"] is True
    state["mono"] = 10.0
    writer = threading.Thread(target=armed[0]["fn"])
    writer.start()
    assert started.wait(5)
    state["wall"] = 1010.0
    session.flush()
    heartbeat = _stored(db)
    assert heartbeat["updated_at"] == 1010.0
    assert json.loads(heartbeat["attention"])["quiet_seconds"] == 10
    state["wall"] = 1000.0
    release.set()
    writer.join(5)
    assert not writer.is_alive()
    row = _stored(db)
    assert row["updated_at"] == 1010.0
    assert json.loads(row["attention"])["quiet_seconds"] == 10
    assert json.loads(row["attention"])["stuck"] is False
    assert row["elapsed_seconds"] == 10.0
    assert row["finished_at"] is None
    assert messages == []
    session.finish(0)


def test_a_timer_that_cannot_start_keeps_the_stream_and_the_handoff(tmp_path: Path) -> None:
    state = {"wall": 1000.0, "mono": 0.0}
    session, db, out, messages = _session(
        tmp_path,
        clock=lambda: state["wall"],
        monotonic=lambda: state["mono"],
    )
    stream = _stream(
        _use("read", "Read", {"file_path": "src/main.py"}),
        _use("cmd", "Bash", {"command": "echo hi"}),
        "not json, still drained",
        {"type": "result", "subtype": "success", "result": "Done.\nORCH-HANDOFF: 99\n"},
    )
    original = threading.Thread.start

    def start(self, *args, **kwargs):
        if type(self) is threading.Timer:
            raise RuntimeError("can't start new thread")
        return original(self, *args, **kwargs)

    threading.Thread.start = start
    try:
        session.consume(io.BytesIO(stream))
    finally:
        threading.Thread.start = original
    assert out.getvalue() == b"not json, still drained\nORCH-HANDOFF: 99\n"
    assert (tmp_path / "state" / "events.jsonl").read_bytes() == stream
    assert len(messages) == 1
    assert messages[0].startswith("telemetry: event flush skipped")
    assert "can't start new thread" in messages[0]
    session.finish(0)
    row = _stored(db)
    assert row["live_activity"] == "Running command"
    assert row["events"] == 3
    assert row["exit_code"] == 0


def test_an_overlapping_live_write_cannot_replace_the_exit_row(tmp_path: Path) -> None:
    db_path = tmp_path / "orch.db"
    gate = {"block": False}
    started = threading.Event()
    release = threading.Event()

    def connect() -> sqlite3.Connection:
        if gate["block"]:
            gate["block"] = False
            started.set()
            release.wait(5)
        return sqlite3.connect(db_path)

    session, db, _, messages, state, armed = _driven(tmp_path, connect=connect)
    session.consume(io.BytesIO(_stream(_use("read", "Read", {"file_path": "src/main.py"}))))
    state["mono"] = 0.5
    session.consume(io.BytesIO(_stream(_use("cmd", "Bash", {"command": "echo hi"}))))
    assert len(armed) == 1 and armed[0]["live"] is True
    gate["block"] = True
    state["mono"] = EVENT_GAP
    writer = threading.Thread(target=armed[0]["fn"])
    finisher = threading.Thread(target=session.finish, args=(0,))
    writer.start()
    final = None
    try:
        assert started.wait(5)
        finisher.start()
        finisher.join(2)
        assert not finisher.is_alive()
        final = _stored(db)
        assert final is not None
        assert final["exit_code"] == 0 and final["finished_at"] is not None
    finally:
        release.set()
        writer.join(5)
        if finisher.ident is not None:
            finisher.join(5)
    assert final is not None
    assert not writer.is_alive() and not finisher.is_alive()
    again = _stored(db)
    assert again is not None
    assert again["finished_at"] == final["finished_at"]
    assert again["exit_code"] == 0
    assert again["updated_at"] == final["updated_at"]
    assert again["exit_reason"] == final["exit_reason"]
    assert messages == []


def test_cursor_result_camelcase_usage_populates_tokens_and_estimated_cost() -> None:
    summary = _feed(
        Summary("cursor", Scrubber({})),
        {
            "type": "result",
            "subtype": "success",
            "is_error": False,
            "result": "ORCH-HANDOFF: 42",
            "usage": {
                "inputTokens": 249_564,
                "outputTokens": 41_938,
                "cacheReadTokens": 4_361_856,
                "cacheWriteTokens": 10_000,
                "reasoningTokens": 33_601,
            },
        },
    )
    row = summary.row()
    assert row["tokens_unknown"] == 0
    assert row["tokens_in"] == 249_564 + 10_000 + 4_361_856
    assert row["tokens_cached"] == 4_361_856
    assert row["tokens_out"] == 41_938
    assert row["cost_estimated"] == 1
    assert row["cost_usd"] is not None and row["cost_usd"] > 0


def test_cursor_empty_or_unrecognized_usage_keeps_tokens_unknown() -> None:
    summary = _feed(
        Summary("cursor", Scrubber({})),
        {"type": "result", "subtype": "success", "is_error": False, "usage": {}},
    )
    row = summary.row()
    assert row["tokens_unknown"] == 1
    assert row["tokens_in"] == 0
    assert row["cost_usd"] is None


def test_cursor_tool_calls_record_skill_reads_for_read_and_shell() -> None:
    events = [
        {
            "type": "tool_call",
            "subtype": "started",
            "call_id": "c-read-ok",
            "tool_call": {"readToolCall": {"args": {"path": ARENA}}},
        },
        {
            "type": "tool_call",
            "subtype": "completed",
            "call_id": "c-read-ok",
            "tool_call": {"readToolCall": {"result": {"success": {"content": "# Arena\n"}}}},
        },
        {
            "type": "tool_call",
            "subtype": "started",
            "call_id": "c-shell-ok",
            "tool_call": {"shellToolCall": {"args": {"command": f"cat {UNSLOP}"}}},
        },
        {
            "type": "tool_call",
            "subtype": "completed",
            "call_id": "c-shell-ok",
            "tool_call": {"shellToolCall": {"result": {"success": {"exitCode": 0, "stdout": "# Unslop\n"}}}},
        },
        {
            "type": "tool_call",
            "subtype": "started",
            "call_id": "c-read-fail",
            "tool_call": {"readToolCall": {"args": {"path": f"{SKILLS}/factory/factory-builder/SKILL.md"}}},
        },
        {
            "type": "tool_call",
            "subtype": "completed",
            "call_id": "c-read-fail",
            "tool_call": {"readToolCall": {"result": {"error": {"message": "denied"}}}},
        },
    ]
    summary = _feed(Summary("cursor", Scrubber({}), skills=SkillReads(SKILLS, LOCKED)), *events)
    assert json.loads(summary.row()["skill_reads"]) == [
        "pstack/skills/arena/SKILL.md",
        "pstack/skills/unslop/SKILL.md",
    ]



# --- the browser: scrubbed URLs, browser replay events and has_browser --------------------------


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://user:pw@example.com:8443/a/b?token=x#frag", "https://example.com:8443/a/b"),
        ("http://Example.COM", "http://example.com"),
        ("ws://127.0.0.1:9222/devtools/page/1?ws=2", "ws://127.0.0.1:9222/devtools/page/1"),
        ("wss://[::1]:443/socket#x", "wss://[::1]:443/socket"),
        ("https://example.com/users/" + ENV_SECRET + "/x", "https://example.com/users/[redacted-env]/x"),
        ("https://" + ENV_SECRET + ".example.com/", "https://[redacted-env].example.com/"),
        ("about:blank", "about:blank"),
        ("about:blank#frag", "about:blank"),
        ("file:///home/me/.ssh/id_rsa", "file:"),
        ("data:text/html;base64,PHNjcmlwdD4=", "data:"),
        ("javascript:alert(document.cookie)", "javascript:"),
        ("chrome-extension://abc/page.html", "chrome-extension:"),
        ("http://example.com:99999/", telemetry.HIDDEN),
        ("http://[::1/", telemetry.HIDDEN),
        ("example.com/path", telemetry.HIDDEN),
    ],
)
def test_scrub_url_keeps_only_scheme_host_port_and_path(url: str, expected: str) -> None:
    assert telemetry.scrub_url(Scrubber({"API_KEY": ENV_SECRET}), url) == expected


def test_scrub_url_is_hidden_while_blind_and_clipped_to_the_task_limit() -> None:
    assert telemetry.scrub_url(Scrubber({}, blind=True), "https://example.com/") == telemetry.HIDDEN
    clipped = telemetry.scrub_url(Scrubber({}), "https://example.com/" + "a" * 500)
    assert len(clipped) == telemetry.TASK_TEXT_LIMIT and clipped.startswith("https://example.com/a")
    assert clipped.endswith("…")


def test_a_browser_frame_is_a_scrubbed_replay_event_and_sets_has_browser(tmp_path: Path) -> None:
    session, db, _, messages = _session(tmp_path, environ={"API_KEY": ENV_SECRET})
    session.flush()
    assert _row(db)["has_browser"] is None
    session.record_browser_frame(7, f"https://u:{GH_TOKEN}@example.com/p?q={ENV_SECRET}#f", "click " + ENV_SECRET, True)
    session.record_browser_frame("f-2", "about:blank", "load", 0)
    session.flush()
    assert _row(db)["has_browser"] == 1
    session.flush()
    assert _row(db)["has_browser"] == 1
    session.finish(0)
    assert _row(db)["has_browser"] == 1
    assert messages == []
    browser = [{key: event[key] for key in ("kind", "frame_id", "url", "action", "key_moment")}
               for event in _replay(tmp_path) if event["kind"] == "browser"]
    assert browser == [
        {"kind": "browser", "frame_id": "7", "url": "https://example.com/p", "action": "click [redacted-env]",
         "key_moment": True},
        {"kind": "browser", "frame_id": "f-2", "url": "about:blank", "action": "load", "key_moment": False},
    ]
    no_secret(_replay(tmp_path))


def test_a_browser_frame_without_replay_still_sets_has_browser(tmp_path: Path) -> None:
    session, db, _, messages = _session(tmp_path, text=False)
    session.record_browser_frame(1, "https://example.com/", "load", False)
    session.finish(0)
    assert _row(db)["has_browser"] == 1 and _row(db)["replay_dir"] is None
    assert not (tmp_path / "state" / "stream.jsonl").exists() and messages == []


def test_an_old_table_gains_a_nullable_has_browser_column(tmp_path: Path) -> None:
    db = tmp_path / "orch.db"
    with sqlite3.connect(db) as connection:
        connection.execute(OLD_DDL)
        connection.execute(
            "INSERT INTO job_telemetry VALUES ('old', 'b', 'claude', 'r', 1, 2, NULL, NULL, 1, 0, 0, '{}',"
            " 0, 0, 0, NULL, NULL, 0, 0, 0, 1.25, NULL, NULL, '[]')"
        )
    session, _, _, messages = _session(tmp_path)
    session.record_browser_frame(1, "https://example.com/", "load", True)
    session.finish(0)
    assert messages == []
    with sqlite3.connect(db) as connection:
        declarations = {row[1]: row[2:5] for row in connection.execute("PRAGMA table_info(job_telemetry)")}
    assert declarations["has_browser"] == ("INTEGER", 0, None)
    assert _row(db)["has_browser"] == 1 and _row(db, "old")["has_browser"] is None


def test_read_telemetry_projects_has_browser_as_a_boolean(tmp_path: Path) -> None:
    from lib import dashboard_telemetry

    for job, frame in (("browsed", True), ("plain", False)):
        session, db, _, _ = _session(tmp_path, job_id=job)
        if frame:
            session.record_browser_frame(1, "https://example.com/", "load", True)
        session.finish(0)
    with sqlite3.connect(db) as connection:
        connection.row_factory = sqlite3.Row
        rows = dashboard_telemetry.read_telemetry(connection, 3000.0)["rows"]
    projected = {job: dashboard_telemetry.summary(rows[job], 3000.0) for job in ("browsed", "plain")}
    assert {job: item["has_browser"] for job, item in projected.items()} == {"browsed": True, "plain": False}
    assert str(tmp_path) not in json.dumps(projected)

    old = tmp_path / "old.db"
    with sqlite3.connect(old) as connection:
        connection.execute(OLD_DDL)
        connection.execute(
            "INSERT INTO job_telemetry VALUES ('oldjob', 'b', 'claude', 'r', ?, ?, NULL, NULL, 1, 0, 0, '{}',"
            " 0, 0, 0, NULL, NULL, 0, 0, 0, 1.25, NULL, NULL, '[]')",
            (time.time(), time.time()),
        )
        connection.row_factory = sqlite3.Row
        rows = dashboard_telemetry.read_telemetry(connection, time.time())["rows"]
        assert dashboard_telemetry.summary(rows["oldjob"], time.time())["has_browser"] is False


def _steer_line() -> dict:
    prior = State(Phase.RUNNING, resume_command("cursor", ("cursor-agent", "--output-format", "stream-json", "-p")))
    event = Steer(new_request("job1", "nudge", "max", text="rebase"), "S-1")
    state, actions = step(prior, event)
    return json.loads(transition_line(state, event, actions))


def _fed_cursor() -> Summary:
    summary = Summary("cursor", Scrubber({}))
    summary.feed({"type": "system", "subtype": "init", "model": "gpt-5", "session_id": "S-1"}, 1000.0)
    summary.feed(_assistant("working"), 1001.0)
    return summary


@pytest.mark.parametrize("fed", [_fed_cursor, lambda: parse("agy_stream.jsonl", "gemini")], ids=["cursor", "gemini"])
def test_steer_transition_lines_leave_the_summary_untouched(fed) -> None:
    summary = fed()
    before = summary.row(now=2000.0)
    summary.feed(_steer_line(), 1500.0)
    assert summary.row(now=2000.0) == before
    summary.feed({"type": "mystery"}, 1500.0)
    assert summary.row(now=2000.0)["events"] == before["events"] + 1


def test_replay_adoption_keeps_redactions_from_prior_off_rail_subagent_updates(tmp_path: Path) -> None:
    secret = "plum orchard marker"
    launches = {"type": "assistant", "message": {"id": "m-launch", "content": [
        {"type": "tool_use", "id": f"a{n}", "name": "Agent", "input": {
            "description": f"check {secret}" if n == 0 else f"helper {n}",
            "subagent_type": "Explore", "run_in_background": True}}
        for n in range(9)
    ]}}
    before = [launches, *(_result(f"a{n}", "launched") for n in range(9))]
    first, db, _, _ = _session(
        tmp_path, environ={"SYNTHETIC_KEY": secret}, observe_only=True, defer_replay_truncate=True,
    )
    first.consume(io.BytesIO(_stream(*before)))
    first.flush()
    first.raw_log.close()
    first.replay.close()
    prior = _replay(tmp_path)
    hidden = [row for event in prior for row in event.get("updates", []) if row["id"] == 1]
    assert hidden and all(secret not in row["description"] for row in hidden)

    adopted, _, _, messages = _session(tmp_path, environ={}, observe_only=True, defer_replay_truncate=True)
    done = {"type": "system", "subtype": "task_notification", "tool_use_id": "a0", "status": "completed"}
    adopted.consume(io.BytesIO(_stream(*before, done)))
    adopted.finish(0)
    assert messages == []
    events = _replay(tmp_path)
    finished = [
        row for event in events for row in [*event.get("subagents", []), *event.get("updates", [])]
        if row["id"] == 1 and row["status"] == "finished"
    ]
    assert finished
    assert secret not in json.dumps(events)
    assert secret not in json.dumps(_row(db))
