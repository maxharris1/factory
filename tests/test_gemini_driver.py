from __future__ import annotations

import io
import json
import os
import re
import shlex
import shutil
import sqlite3
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import get_args

import pytest

from lib import (
    account_doctor,
    account_home,
    cli,
    factory_md,
    harness_env,
    harnesses,
    lane_limit,
    orch_yml,
    pricing,
    pstack_models,
    pstack_pin,
    queue,
    schema,
    telemetry,
    usage_readings,
    wait,
    waiter,
)
from lib.account_requests import ADD_REFUSED
from lib.brief import render_brief
from lib.harnesses import HarnessDriver, StreamFlags
from lib.harnesses.gemini import AUTH_OVERRIDES, GeminiDriver
from lib.machines_yml import DEVICE_LOGIN_ONLY, load_machines_yml
from tests.spec_docs import doc_text
from tests.test_brief import job
from tests.test_remote_start import Ssh

ROOT = pstack_pin.ROOT

NOW = 1_800_000_000.0


def test_gemini_is_first_class_in_schema_wait_queue_and_registry() -> None:
    assert "gemini" in schema.HARNESSES
    assert wait.OWNING_BOTS["gemini-bot"] == "gemini"
    assert "gemini" in queue.RECIPIENTS
    assert "gemini-bot" in orch_yml.APP_BOTS
    assert ".gemini/skills" in pstack_pin.SKILL_DIRS
    assert pstack_pin.DIR_HARNESS[".gemini/skills"] == "gemini"
    assert "gemini" in harnesses.registered_names()

    driver = harnesses.get("gemini")
    assert isinstance(driver, GeminiDriver)
    assert isinstance(driver, HarnessDriver)
    assert driver.bot_user == "gemini-bot"
    assert driver.skills_dir == ".gemini/skills"
    assert driver.family_for_model("gemini-3.1-pro") == "google"
    assert driver.family_for_model(None) == "google"
    assert harnesses.driver_for_bot("gemini-bot") is driver
    assert driver.account_isolation() is None
    assert "gemini" in DEVICE_LOGIN_ONLY
    assert driver.probe_usage({}, NOW) == []
    assert "gemini" not in usage_readings.NOT_TRACKED


def test_a_gemini_account_cannot_run_from_a_folder_of_its_own() -> None:
    assert "gemini" not in harness_env.ACCOUNT_ISOLATION
    with pytest.raises(ValueError, match="cannot run from an account folder"):
        harness_env.account_environ({"PATH": "/usr/bin"}, "gemini", "/home/gemini-bot/.factory-accounts/gemini-ultra")


@pytest.mark.parametrize("path", ["README.md", "docs/SPEC.md", "bots/gemini-bot/SKILL.md"])
def test_the_docs_name_every_gemini_auth_override_the_job_drops(path: str) -> None:
    text = doc_text(path)
    assert [name for name in AUTH_OVERRIDES if f"`{name}`" not in text] == []


@pytest.mark.parametrize("path", ["README.md", "docs/SPEC.md", "bots/gemini-bot/SKILL.md"])
def test_the_docs_name_a_gemini_account_as_the_devices_gemini_bot_login(path: str) -> None:
    text = " ".join(doc_text(path).split())
    assert "each device's `gemini-bot` login" in text
    assert "`agy models`" in text
    assert not re.search(r"`GEMINI_CLI_HOME` \(Gemini\) set to `<home>/\.factory-accounts", text)


AGY_STREAM = Path(__file__).parent / "fixtures" / "telemetry" / "agy_stream.jsonl"
AGY_EVENTS = [json.loads(line) for line in AGY_STREAM.read_text(encoding="utf-8").splitlines()]
AGY_QUOTA = {"event": "result", "result": {"status": "ERROR", "error": "Individual quota limit reached for this model; try again in 2h"}}


def _gemini_session(
    tmp_path: Path, *, skills: telemetry.SkillReads | None = None
) -> tuple[telemetry.Session, io.BytesIO]:
    out = io.BytesIO()
    clock = iter(range(2000, 100000))
    session = telemetry.Session(
        connect=lambda: sqlite3.connect(tmp_path / "orch.db"),
        job_id="job-gem",
        bot="gemini-bot",
        repo="acme/widgets",
        harness="gemini",
        flags=harnesses.get("gemini").stream_flags(["agy", "-p", "hi"]),
        raw_log=None,
        scrub=telemetry.Scrubber({}),
        log=lambda message: None,
        stdout=out,
        clock=lambda: float(next(clock)),
        skills=skills,
    )
    return session, out


def _stream(*events: dict[str, object]) -> io.BytesIO:
    return io.BytesIO(b"".join(json.dumps(event).encode() + b"\n" for event in events))


def _agy_flags(argv: list[str], harness: str | None, added: bool, reason: str) -> StreamFlags:
    injected = [argv[0], "--output-format", "stream-json", *argv[1:]] if added else argv
    return StreamFlags(injected, harness, added, reason)


@pytest.mark.parametrize(
    ("argv", "bot_harness", "expected"),
    [
        (["agy", "-p", "hi"], "gemini", _agy_flags(["agy", "-p", "hi"], "gemini", True, "gemini")),
        (["/x/agy", "--print", "hi"], None, _agy_flags(["/x/agy", "--print", "hi"], "gemini", True, "gemini")),
        (["agy", "--prompt=hi"], None, _agy_flags(["agy", "--prompt=hi"], "gemini", True, "gemini")),
        (["agy", "--print=hi"], None, _agy_flags(["agy", "--print=hi"], "gemini", True, "gemini")),
        (
            ["agy", "-p", "--output-format", "stream-json", "hi"],
            "gemini",
            _agy_flags(["agy", "-p", "--output-format", "stream-json", "hi"], "gemini", False, "output format already set"),
        ),
        (["agy", "models"], "gemini", _agy_flags(["agy", "models"], "gemini", False, "not print mode")),
        (
            ["/srv/bin/wrap-agy", "-p", ""],
            "gemini",
            _agy_flags(["/srv/bin/wrap-agy", "-p", ""], "gemini", True, "gemini wrapper"),
        ),
        (["gemini", "-p", "hi"], None, StreamFlags(["gemini", "-p", "hi"], None, False, "not a known harness")),
    ],
)
def test_agy_stream_flags(argv: list[str], bot_harness: str | None, expected: StreamFlags) -> None:
    assert telemetry.stream_flags(argv, bot_harness) == expected


def test_the_driver_matches_only_the_agy_binary() -> None:
    driver = GeminiDriver()
    assert driver.matches_binary("agy")
    assert not driver.matches_binary("gemini")


def test_an_agy_stream_fills_the_summary_and_relays_the_handoff(tmp_path: Path) -> None:
    session, out = _gemini_session(tmp_path)
    session.consume(_stream(*AGY_EVENTS))
    session.finish(0)
    summary = session.summary

    assert summary.model == "gemini-3.1-pro"
    assert summary.turns == 1
    assert summary.commands == 1
    assert summary.test_runs == 1
    assert (summary.tests_passed, summary.tests_failed) == (5, 0)
    assert summary.files_touched == 1
    assert dict(summary.tool_calls) == {"run_command": 1, "write_to_file": 1, "view_file": 1}
    assert [(step["kind"], step["label"], step["status"]) for step in summary.steps] == [
        ("command", "command", "ok"),
        ("tool", "write_to_file", "ok"),
        ("tool", "view_file", "error"),
    ]
    assert (summary.tokens_in, summary.tokens_cached, summary.tokens_out) == (10418 + 8113, 8113, 589)
    assert summary.usage_seen
    assert summary.cli_reason == "success"
    assert out.getvalue() == b"ORCH-HANDOFF: 4242424242\n"
    assert waiter.handoff_marker(out.getvalue().decode()) == "4242424242"


def test_an_agy_run_killed_before_its_result_still_reports_step_usage(tmp_path: Path) -> None:
    session, _ = _gemini_session(tmp_path)
    session.consume(_stream(*(event for event in AGY_EVENTS if event["event"] != "result")))
    summary = session.summary

    assert summary.usage_seen
    assert (summary.tokens_in, summary.tokens_cached, summary.tokens_out) == (10302 + 8113 + 116, 8113, 582 + 7)
    assert summary.cli_reason is None


def test_agy_input_tokens_include_cache_reads_and_price_accurately() -> None:
    summary = telemetry.Summary("gemini", lambda value, limit=40: str(value))
    summary.feed(
        {
            "event": "result",
            "result": {
                "status": "SUCCESS",
                "usage": {"input_tokens": 2000, "cache_read_tokens": 50000, "output_tokens": 1500},
            },
        },
        NOW,
    )
    assert summary.usage_seen
    assert (summary.tokens_in, summary.tokens_cached, summary.tokens_out) == (52000, 50000, 1500)
    assert summary.tokens_in >= summary.tokens_cached
    in_rate, cached_rate, _, out_rate = pricing.DEFAULT_PRICING["gemini"]
    expected_cost = round((2000 * in_rate + 50000 * cached_rate + 1500 * out_rate) / 1_000_000.0, 6)
    assert (
        pricing.estimate_cost_usd(
            "gemini",
            tokens_in=summary.tokens_in,
            tokens_cached=summary.tokens_cached,
            tokens_out=summary.tokens_out,
        )
        == expected_cost
    )


def test_agy_step_usage_deduplicates_by_step_index_and_separates_anonymous_steps() -> None:
    summary = telemetry.Summary("gemini", lambda value, limit=40: str(value))
    for event in (
        {
            "event": "step_update",
            "step_update": {
                "step_index": 0,
                "state": "DONE",
                "step_type": "agent_response",
                "usage": {"input_tokens": 100, "cache_read_tokens": 200, "output_tokens": 10},
            },
        },
        {
            "event": "step_update",
            "step_update": {
                "step_index": 0,
                "state": "DONE",
                "step_type": "agent_response",
                "usage": {"input_tokens": 150, "cache_read_tokens": 250, "output_tokens": 20},
            },
        },
        {
            "event": "step_update",
            "step_update": {
                "step_index": 1,
                "state": "ERROR",
                "step_type": "tool",
                "usage": {"input_tokens": 30, "cache_read_tokens": 40, "output_tokens": 5},
            },
        },
        {
            "event": "step_update",
            "step_update": {
                "step_index": 1,
                "state": "ERROR",
                "step_type": "tool",
                "usage": {"input_tokens": 30, "cache_read_tokens": 40, "output_tokens": 5},
            },
        },
        {
            "event": "step_update",
            "step_update": {
                "state": "DONE",
                "step_type": "checkpoint",
                "usage": {"input_tokens": 10, "cache_read_tokens": 5, "output_tokens": 2},
            },
        },
        {
            "event": "step_update",
            "step_update": {
                "step_index": None,
                "state": "DONE",
                "step_type": "checkpoint",
                "usage": {"input_tokens": 20, "cache_read_tokens": 15, "output_tokens": 3},
            },
        },
    ):
        summary.feed(event, NOW)

    assert summary.usage_seen
    assert (summary.tokens_in, summary.tokens_cached, summary.tokens_out) == (
        (150 + 250) + (30 + 40) + (10 + 5) + (20 + 15),
        250 + 40 + 5 + 15,
        20 + 5 + 2 + 3,
    )


@pytest.mark.parametrize(
    "result_usage",
    [
        None,
        {},
        {"input_tokens": 0, "cache_read_tokens": 0, "output_tokens": 0},
    ],
    ids=["missing", "empty", "all-zero"],
)
def test_agy_result_without_nonzero_usage_preserves_step_totals_and_blocks_late_steps(
    result_usage: dict[str, int] | None,
) -> None:
    summary = telemetry.Summary("gemini", lambda value, limit=40: str(value))
    summary.feed(
        {
            "event": "step_update",
            "step_update": {
                "step_index": 1,
                "state": "DONE",
                "step_type": "agent_response",
                "usage": {"input_tokens": 120, "cache_read_tokens": 300, "output_tokens": 45},
            },
        },
        NOW,
    )
    payload: dict[str, object] = {"status": "SUCCESS"}
    if result_usage is not None:
        payload["usage"] = result_usage
    summary.feed({"event": "result", "result": payload}, NOW)
    summary.feed(
        {
            "event": "step_update",
            "step_update": {
                "step_index": 2,
                "state": "DONE",
                "step_type": "checkpoint",
                "usage": {"input_tokens": 999, "cache_read_tokens": 999, "output_tokens": 999},
            },
        },
        NOW,
    )
    assert summary.usage_seen
    assert (summary.tokens_in, summary.tokens_cached, summary.tokens_out) == (420, 300, 45)


def test_agy_all_zero_result_usage_without_prior_steps_marks_usage_seen() -> None:
    zero = telemetry.Summary("gemini", lambda value, limit=40: str(value))
    zero.feed(
        {
            "event": "result",
            "result": {"status": "SUCCESS", "usage": {"input_tokens": 0, "cache_read_tokens": 0, "output_tokens": 0}},
        },
        NOW,
    )
    assert zero.usage_seen
    assert (zero.tokens_in, zero.tokens_cached, zero.tokens_out) == (0, 0, 0)

    empty = telemetry.Summary("gemini", lambda value, limit=40: str(value))
    empty.feed({"event": "result", "result": {"status": "SUCCESS", "usage": {}}}, NOW)
    assert not empty.usage_seen
    assert (empty.tokens_in, empty.tokens_cached, empty.tokens_out) == (0, 0, 0)


def test_an_agy_session_persists_pinned_skill_reads_to_job_telemetry(tmp_path: Path) -> None:
    skills_root = "/home/gemini-bot/factory/skills"
    skills = telemetry.SkillReads.pinned(skills_root, pstack_pin.load_pin(ROOT))
    session, _ = _gemini_session(tmp_path, skills=skills)
    events = [
        {"event": "init", "init": {"model": "gemini-3.1-pro"}},
        {
            "event": "step_update",
            "step_update": {
                "step_index": 1,
                "state": "DONE",
                "step_type": "tool",
                "tool_name": "read_file",
                "tool_info": {
                    "name": "read_file",
                    "parameters": {"Path": f"{skills_root}/pstack/skills/poteto-mode/SKILL.md"},
                    "output": "# Poteto mode\n",
                },
            },
        },
        {
            "event": "step_update",
            "step_update": {
                "step_index": 2,
                "state": "DONE",
                "step_type": "tool",
                "tool_name": "view_file",
                "tool_info": {
                    "name": "view_file",
                    "parameters": {"AbsolutePath": f"{skills_root}/pstack/skills/tdd/SKILL.md"},
                    "output": "# TDD\n",
                },
            },
        },
        {
            "event": "step_update",
            "step_update": {
                "step_index": 3,
                "state": "DONE",
                "step_type": "tool",
                "tool_name": "run_command",
                "tool_info": {
                    "name": "run_command",
                    "parameters": {"CommandLine": f"cat {skills_root}/factory/factory-builder/SKILL.md"},
                    "output": "Command exited with code 0.\n\nCommand output:\n# Builder\n",
                },
            },
        },
        {
            "event": "step_update",
            "step_update": {
                "step_index": 4,
                "state": "DONE",
                "step_type": "tool",
                "tool_name": "view_file",
                "tool_info": {
                    "name": "view_file",
                    "parameters": {"AbsolutePath": f"{skills_root}/pstack/skills/unslop/SKILL.md"},
                    "error": {"type": "NOT_FOUND", "message": "file not found"},
                },
            },
        },
        {
            "event": "step_update",
            "step_update": {
                "step_index": 5,
                "state": "DONE",
                "step_type": "tool",
                "tool_name": "view_file_outline",
                "tool_info": {
                    "name": "view_file_outline",
                    "parameters": {"AbsolutePath": f"{skills_root}/pstack/skills/arena/SKILL.md"},
                    "output": "outline\n",
                },
            },
        },
        {"event": "result", "result": {"status": "SUCCESS"}},
    ]
    session.consume(_stream(*events))
    session.finish(0)

    with sqlite3.connect(tmp_path / "orch.db") as connection:
        row = connection.execute(
            f"SELECT skill_reads FROM {telemetry.TABLE} WHERE job_id = ?", ("job-gem",)
        ).fetchone()
    assert row is not None
    assert json.loads(row[0]) == [
        "factory/factory-builder/SKILL.md",
        "pstack/skills/poteto-mode/SKILL.md",
        "pstack/skills/tdd/SKILL.md",
    ]


def test_an_agy_session_excludes_unrun_and_denied_shell_reads_while_keeping_partial_reads(tmp_path: Path) -> None:
    skills_root = tmp_path / "skills"
    builder = skills_root / "factory" / "factory-builder" / "SKILL.md"
    arena = skills_root / "pstack" / "skills" / "arena" / "SKILL.md"
    unslop = skills_root / "pstack" / "skills" / "unslop" / "SKILL.md"
    for path, content in ((builder, "# Builder\n"), (arena, "# Arena\n"), (unslop, "# Unslop\n")):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")

    missing = tmp_path / "missing.md"
    failed_cd_cmd = f"bash -c {shlex.quote(f'cd /nonexistent-directory && cat {shlex.quote(str(builder))}')}"
    failed_cd_run = subprocess.run(["bash", "-c", failed_cd_cmd], capture_output=True, text=True, check=False)
    assert failed_cd_run.returncode == 1 and failed_cd_run.stdout == ""

    partial_cmd = f"cat {shlex.quote(str(unslop))} {shlex.quote(str(missing))}"
    partial_run = subprocess.run(["bash", "-c", partial_cmd], capture_output=True, text=True, check=False)
    assert partial_run.returncode == 1 and partial_run.stdout == "# Unslop\n"

    skills = telemetry.SkillReads.pinned(str(skills_root), pstack_pin.load_pin(ROOT))
    session, _ = _gemini_session(tmp_path, skills=skills)
    events = [
        {"event": "init", "init": {"model": "gemini-3.1-pro"}},
        {
            "event": "step_update",
            "step_update": {
                "step_index": 1,
                "state": "DONE",
                "step_type": "tool",
                "tool_name": "read_file",
                "tool_info": {
                    "name": "read_file",
                    "parameters": {"Path": f"{skills_root}/pstack/skills/poteto-mode/SKILL.md"},
                    "output": "# Poteto mode\n",
                },
            },
        },
        {
            "event": "step_update",
            "step_update": {
                "step_index": 2,
                "state": "DONE",
                "step_type": "tool",
                "tool_name": "run_command",
                "tool_info": {
                    "name": "run_command",
                    "parameters": {"CommandLine": failed_cd_cmd},
                    "output": f"Command exited with code {failed_cd_run.returncode}.\n\nCommand output:\n{failed_cd_run.stderr}",
                },
            },
        },
        {
            "event": "step_update",
            "step_update": {
                "step_index": 3,
                "state": "DENIED",
                "step_type": "tool",
                "tool_name": "run_command",
                "tool_info": {
                    "name": "run_command",
                    "parameters": {"CommandLine": f"cat {shlex.quote(str(arena))}"},
                    "output": "User denied execution.",
                },
            },
        },
        {
            "event": "step_update",
            "step_update": {
                "step_index": 4,
                "state": "DONE",
                "step_type": "tool",
                "tool_name": "run_command",
                "tool_info": {
                    "name": "run_command",
                    "parameters": {"CommandLine": partial_cmd},
                    "output": f"Command exited with code {partial_run.returncode}.\n\nCommand output:\n{partial_run.stdout}{partial_run.stderr}",
                },
            },
        },
        {"event": "result", "result": {"status": "SUCCESS"}},
    ]
    session.consume(_stream(*events))
    session.finish(0)

    with sqlite3.connect(tmp_path / "orch.db") as connection:
        row = connection.execute(
            f"SELECT skill_reads FROM {telemetry.TABLE} WHERE job_id = ?", ("job-gem",)
        ).fetchone()
    assert row is not None
    assert json.loads(row[0]) == [
        "pstack/skills/poteto-mode/SKILL.md",
        "pstack/skills/unslop/SKILL.md",
    ]
    assert [step["status"] for step in session.summary.steps] == ["ok", "error", "error", "error"]


def test_an_agy_error_result_is_an_error_and_its_quota_message_a_lane_limit() -> None:
    assert lane_limit.error_text("gemini", AGY_QUOTA) == AGY_QUOTA["result"]["error"]
    assert lane_limit.detect("gemini", AGY_QUOTA, NOW) is not None
    assert lane_limit.error_text("gemini", AGY_EVENTS[-1]) is None
    summary = telemetry.Summary("gemini", lambda value, limit=40: str(value))
    summary.feed(AGY_QUOTA, NOW)
    assert summary.cli_reason == "error"
    assert [step["status"] for step in summary.steps] == ["error"]


def test_upstream_gemini_events_are_no_longer_read() -> None:
    upstream_result = {"type": "result", "response": "ORCH-HANDOFF: 1"}
    assert GeminiDriver().handoff_marker(upstream_result) is None
    assert telemetry.final_message(upstream_result) is None
    summary = telemetry.Summary("gemini", lambda value, limit=40: str(value))
    summary.feed({"type": "tool_use", "tool_id": "t1", "tool_name": "run_shell_command", "parameters": {"command": "ls"}}, NOW)
    summary.feed({"type": "message", "role": "assistant", "content": "hi"}, NOW)
    assert (dict(summary.tool_calls), summary.turns, summary.commands) == ({}, 0, 0)
    assert lane_limit.error_text("gemini", {"type": "error", "message": "x"}) is None


def test_the_waiter_example_runs_agy_unattended_on_the_brief(tmp_path: Path) -> None:
    folder = tmp_path / "factory"
    folder.mkdir(mode=0o700)
    config = folder / "waiter-gemini-bot.yml"
    config.write_text((ROOT / "config" / "waiter-gemini-bot.example.yml").read_text(encoding="utf-8"), encoding="utf-8")
    config.chmod(0o600)
    command = list(waiter.load_harness_command(config, "gemini-bot").command)
    assert command[0] == "agy"
    assert "--dangerously-skip-permissions" in command
    assert "--yolo" not in command
    assert "ORCH_JOB_BRIEF" in command[command.index("-p") + 1]
    assert telemetry.stream_flags(command, "gemini").added


def test_google_family_cross_family_review_and_contradiction_rules(tmp_path: Path) -> None:
    def check_md(builder: str, reviewer: str, b_model: str = "", r_model: str = "") -> list[str]:
        bm = f"\n  model: {b_model}" if b_model else ""
        rm = f"\n  model: {r_model}" if r_model else ""
        p = tmp_path / "factory.md"
        p.write_text(
            f"""---
base_branch: main
tickets: github
builder:
  harness: {builder}{bm}
reviewer:
  harness: {reviewer}{rm}
review:
  rounds:
    low: 1
    high: 3
  verify: none
ship: merge
skills: []
---
""",
            encoding="utf-8",
        )
        _, findings = factory_md.load_factory_md(p)
        return [f.message for f in findings if f.severity == "error"]

    assert any("same-family reviewer" in m for m in check_md("gemini", "gemini"))
    assert any("same-family reviewer" in m for m in check_md("cursor", "gemini", b_model="gemini-3.1-pro"))
    assert check_md("gemini", "claude") == []
    assert check_md("gemini", "codex") == []
    assert check_md("claude", "gemini") == []
    assert check_md("codex", "gemini") == []
    assert any("contradicts gemini harness" in m for m in check_md("gemini", "codex", b_model="claude-opus-4-6"))
    assert "gemini" in pstack_models.load_map()


def test_gemini_is_tracked_in_efficiency_and_settings(tmp_path: Path) -> None:
    import sqlite3
    from lib import dashboard_accounts, dashboard_usage
    from lib.dashboard_pages import efficiency, settings
    from lib.machines_yml import Account, Device, MachinesConfig

    config = MachinesConfig(
        (Device("pc", 1, {"gemini": "gemini-bot"}, home="/home/gemini-bot"),),
        accounts=(Account("gemini-ultra", "gemini", plan="ultra", signed_in_on=frozenset({"pc"})),),
    )
    with sqlite3.connect(":memory:") as db:
        db.execute(usage_readings.DDL)
        usage = dashboard_usage.read_usage(db, NOW, config)
        entry = next(e for e in usage["accounts"] if e["account"] == "gemini-ultra")
        assert entry["state"] == "no reading"
        assert entry["not_tracked"] is None
        html = efficiency._headroom({"usage": usage, "generated_at_epoch": NOW})
        assert "not tracked" not in html

        accounts = dashboard_accounts.read_accounts(db, NOW, config)
        acct = next(a for a in accounts if a["id"] == "gemini-ultra")
        assert acct["plan"] == "ultra"
        assert acct["not_tracked"] is None
        facts = dict((k, v) for k, v, _ in settings.account_facts(acct))
        assert facts["plan"] == "ultra"
        assert "usage" not in facts and "5h used" in facts


GEMINI_STATUS = Path(__file__).parent / "fixtures" / "gemini_status"
PLANTED_LOGIN = {name: f"SYNTHETIC-{index}" for index, name in enumerate((*AUTH_OVERRIDES, "GEMINI_CLI_HOME"))}
FAKE_AGY = """\
#!/bin/sh
printf '%s|%s\\n' "$(env | cut -d= -f1 | tr '\\n' ' ')" "$*" >> {log}
reply={replies}/$(cat {state})
if [ -f "$reply.out" ]; then cat "$reply.out"; fi
if [ -f "$reply.err" ]; then cat "$reply.err" >&2; fi
exit "$(cat "$reply.code")"
"""


class FakeAgy:
    def __init__(self, tmp_path: Path) -> None:
        self.bin = tmp_path / "agy-bin"
        self.bin.mkdir()
        self.log = tmp_path / "agy.log"
        self.state = tmp_path / "agy-reply"
        self.answer("signed-in")
        fake = self.bin / "agy"
        fake.write_text(FAKE_AGY.format(log=self.log, replies=GEMINI_STATUS, state=self.state), encoding="utf-8")
        fake.chmod(0o755)

    def answer(self, name: str) -> None:
        self.state.write_text(name, encoding="utf-8")

    def calls(self) -> list[tuple[set[str], str]]:
        lines = self.log.read_text(encoding="utf-8").splitlines() if self.log.exists() else []
        return [(set(names.split()), args) for names, args in (line.split("|") for line in lines)]


def gemini_status(name: str) -> tuple[int, bytes, bytes]:
    stdout, stderr = (GEMINI_STATUS / f"{name}.out", GEMINI_STATUS / f"{name}.err")
    return (
        int((GEMINI_STATUS / f"{name}.code").read_text()),
        stdout.read_bytes() if stdout.exists() else b"",
        stderr.read_bytes() if stderr.exists() else b"",
    )


@pytest.mark.parametrize("name, logged_in, detail", [
    ("signed-in", True, ""),
    ("models-with-warning", True, ""),
    ("one-model", True, ""),
    ("signed-out", False, account_doctor.NOT_LOGGED_IN),
    ("no-models", False, account_doctor.NOT_UNDERSTOOD),
    ("no-models-text", False, account_doctor.NOT_UNDERSTOOD),
    ("sign-in-text", False, account_doctor.NOT_UNDERSTOOD),
    ("cache-warning", False, account_doctor.NOT_UNDERSTOOD),
    ("warning-word", False, account_doctor.NOT_UNDERSTOOD),
])
def test_the_gemini_status_probe_reads_each_recorded_reply(name: str, logged_in: bool, detail: str) -> None:
    probe = account_doctor.parse_gemini("gemini-ultra", "pc", *gemini_status(name))
    assert (probe.reached, probe.logged_in, probe.detail) == (True, logged_in, detail)


@pytest.mark.parametrize("code, stdout, stderr", [
    (1, b"", b"Error: could not reach the model service\n"),
    (0, gemini_status("signed-out")[2], b""),
    (0, b"", gemini_status("signed-out")[2]),
    (0, b"", gemini_status("signed-in")[1]),
    (42, b"", b"No input provided via stdin.\n"),
    (41, b"", b"Please set an Auth method in your settings.json\n"),
    (127, b"", b"sh: 1: agy: not found\n"),
    (0, b"Warning: model cache is unavailable\ngemini-3.1-pro-high Gemini 3.1 Pro (High)\n", b""),
    (0, b"WARNING:\n", b""),
    (0, b"Please sign in to view available models\n", b""),
    (0, b"No models available\n", b""),
    (0, b"gemini-3.1-pro-high\n", b""),
    (0, b"Gemini-3.1-Pro-High Gemini 3.1 Pro (High)\n", b""),
    (0, b"gemini Gemini\n", b""),
], ids=[
    "other-error", "sign-in-text-exit-0", "sign-in-text-on-stderr-exit-0", "model-list-on-stderr",
    "upstream-no-input", "upstream-no-auth", "missing-binary", "warning-mixed-into-a-list", "warning-word-on-stdout",
    "bare-sign-in-sentence-exit-0", "no-models-sentence-exit-0", "model-id-without-display-name",
    "upper-case-model-id", "model-id-without-a-hyphen",
])
def test_a_gemini_model_reply_or_other_failure_never_reads_signed_in(code: int, stdout: bytes, stderr: bytes) -> None:
    probe = account_doctor.parse_gemini("gemini-ultra", "pc", code, stdout, stderr)
    assert (probe.logged_in, probe.detail) == (False, account_doctor.NOT_UNDERSTOOD)


@dataclass(frozen=True)
class GeminiDevices:
    ssh: Ssh
    agy: FakeAgy
    home: Path
    machines: Path
    db: Path


def gemini_devices(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> GeminiDevices:
    ssh = Ssh(tmp_path)
    for device in ("pc", "lap"):
        (ssh.hosts / f"{device}-gemini-bot").write_text("gemini-bot", encoding="utf-8")
    ssh.offline("lap-gemini-bot").touch()
    home = tmp_path / "device-home"
    home.mkdir()
    agy = FakeAgy(tmp_path)
    fake_gh = agy.bin / "gh"
    fake_gh.write_text("#!/bin/sh\nprintf 'success\\n'\nexit 0\n", encoding="utf-8")
    fake_gh.chmod(0o755)
    (home / ".bash_profile").write_text(
        f"export PATH={agy.bin}:$PATH\n" + "".join(f"export {name}={value}\n" for name, value in PLANTED_LOGIN.items()),
        encoding="utf-8",
    )
    machines = tmp_path / "machines.yml"
    machines.write_text("orch_host: pc\naccounts:\n  - {id: gemini-ultra, harness: gemini, plan: ultra}\ndevices:\n" + "".join(
        f"""\
  - name: {device}
    tailscale_name: {device}.example.ts.net
    slot_max: 2
    harnesses: {{gemini: {{bot: gemini-bot, account: gemini-ultra}}}}
    workdir_root: /home/{{bot}}/work
    ssh_alias: {device}-{{bot}}
    factory_root: {ROOT}
    home: {home}
""" for device in ("pc", "lap")), encoding="utf-8")
    for name, value in ssh.env().items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("FAKE_SSH_HOME", str(home))
    monkeypatch.setenv("ORCH_SSH_MUX", "off")
    return GeminiDevices(ssh, agy, home, machines, tmp_path / "orch.db")


def run_doctor(devices: GeminiDevices) -> dict[tuple[str, str], tuple[str, str]]:
    assert cli.main(["accounts", "doctor", "--db", str(devices.db), "--machines", str(devices.machines)]) == 0
    with sqlite3.connect(devices.db) as connection:
        rows = list(connection.execute(f"SELECT account, device, status, detail FROM {account_doctor.TABLE}"))
    assert not [value for value in PLANTED_LOGIN.values() if value in repr(rows)]
    return {(account, device): (status, detail) for account, device, status, detail in rows}


def test_the_doctor_probes_the_gemini_bot_login_with_agy_models_and_every_override_unset(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    devices = gemini_devices(tmp_path, monkeypatch)
    assert run_doctor(devices) == {
        ("gemini-ultra", "pc"): ("ok", ""),
        ("gemini-ultra", "lap"): ("unreachable", account_doctor.SSH_DOWN),
    }
    devices.agy.answer("signed-out")
    assert run_doctor(devices) == {
        ("gemini-ultra", "pc"): ("signed-out", account_doctor.NOT_LOGGED_IN),
        ("gemini-ultra", "lap"): ("unreachable", account_doctor.SSH_DOWN),
    }
    calls = devices.agy.calls()
    expected_calls = 2 + account_doctor.PROBE_RETRIES
    assert [args for _, args in calls] == ["models"] * expected_calls
    assert [names & set(PLANTED_LOGIN) for names, _ in calls] == [set()] * expected_calls


@pytest.mark.parametrize("name", ["cache-warning", "warning-word", "no-models", "no-models-text", "sign-in-text"])
def test_an_exit_0_reply_with_no_model_list_on_stdout_keeps_the_gemini_hold(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    devices = gemini_devices(tmp_path, monkeypatch)
    with sqlite3.connect(devices.db) as connection:
        account_doctor.hold(connection, "gemini-ultra", "pc", "runtime", account_doctor.AUTHENTICATION_FAILED, NOW)
    devices.agy.answer(name)
    assert run_doctor(devices)[("gemini-ultra", "pc")] == ("signed-out", account_doctor.NOT_UNDERSTOOD)
    with sqlite3.connect(devices.db) as connection:
        assert list(connection.execute("SELECT account, device FROM signin_holds")) == [("gemini-ultra", "pc")]


@pytest.mark.parametrize("name", ["signed-in", "one-model", "models-with-warning"])
def test_an_exit_0_model_list_reads_signed_in_and_clears_the_gemini_hold(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    devices = gemini_devices(tmp_path, monkeypatch)
    with sqlite3.connect(devices.db) as connection:
        account_doctor.hold(
            connection, "gemini-ultra", "pc", "runtime", account_doctor.AUTHENTICATION_FAILED, time.time() - 60
        )
    devices.agy.answer(name)
    assert run_doctor(devices)[("gemini-ultra", "pc")] == ("ok", "")
    with sqlite3.connect(devices.db) as connection:
        assert list(connection.execute("SELECT account, device FROM signin_holds")) == []


def test_running_the_doctor_on_a_gemini_device_login_prepares_no_account_folder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from lib import settings_apply
    from lib.remote import SshTransport
    from tests.test_settings_apply import OWNER, Runner

    devices = gemini_devices(tmp_path, monkeypatch)
    with (devices.home / ".bash_profile").open("a", encoding="utf-8") as profile:
        profile.write("export LOGNAME=gemini-bot USER=gemini-bot\n")
    sqlite3.connect(devices.db).close()
    state = tmp_path / "state"
    state.mkdir()
    spool = tmp_path / "spool"
    spool.mkdir()
    spool.chmod(0o755)
    applier = settings_apply.Applier(
        machines=devices.machines, state_dir=state, deploy=tmp_path / "deploy",
        approver="maxharris1", environ={}, restart=("poller",), pending=(),
        claims=settings_apply.claim_lock(devices.db), run=Runner(None), clock=lambda: NOW,
        db=devices.db, transport=SshTransport(), repo=None,
    )
    rid = "pair-0001-abcdefghijk"
    request = spool / f"{rid}.json"
    request.write_text(json.dumps({
        "id": rid, "actor": "maxharris1", "requested_at": "2026-11-22T10:00:00Z",
        "target": "account", "op": "doctor", "account": "gemini-ultra", "device": "pc",
    }), encoding="utf-8")
    request.chmod(0o644)

    (entry,) = settings_apply.run_pass(applier, settings_apply.LocalSpool(spool), OWNER)

    assert (entry.result, entry.error, entry.new) == ("applied", None, "ok"), entry
    assert [call for call in devices.ssh.calls() if "accounts prepare" in call["script"]] == []
    assert not (devices.home / ".factory-accounts").exists()


def test_the_dashboard_and_doctor_give_the_interactive_agy_sign_in_command(tmp_path: Path) -> None:
    from lib import dashboard_accounts
    from lib.machines_yml import Account, Device, MachinesConfig

    command = account_doctor.login_command("gemini", None)
    assert command == "env " + " ".join(f"-u {name}" for name in AUTH_OVERRIDES) + " -u GEMINI_CLI_HOME agy"
    config = MachinesConfig(
        (Device("pc", 1, {"gemini": "gemini-bot"}, accounts={"gemini": "gemini-ultra"}, home="/home/gemini-bot"),),
        accounts=(Account("gemini-ultra", "gemini", plan="ultra"),),
    )
    with sqlite3.connect(":memory:") as db:
        rows = dashboard_accounts.read_accounts(db, NOW, config)
    commands = {account["id"]: [row["command"] for row in account["signed_in_on"]] for account in rows}
    assert commands["gemini-ultra"] == [command]


GEMINI_MACHINES = """\
orch_host: pc
accounts:
  - {{id: gemini-ultra, harness: gemini, plan: ultra{signed_in_on}}}
devices:
  - name: pc
    tailscale_name: pc.example.ts.net
    slot_max: 2
    harnesses: {{gemini: {harness}}}
    workdir_root: /home/{{bot}}/factory-work
    ssh_alias: pc-{{bot}}
    factory_root: /home/{{bot}}/factory
    home: {home}
"""


def test_a_gemini_account_is_each_devices_gemini_bot_login_with_no_folder(tmp_path: Path) -> None:
    bot_home = tmp_path / "gemini-home"
    bot_home.mkdir()
    machines = tmp_path / "machines.yml"
    machines.write_text(GEMINI_MACHINES.format(
        signed_in_on="", harness="{bot: gemini-bot, account: gemini-ultra}", home=bot_home.as_posix(),
    ), encoding="utf-8")
    config, findings = load_machines_yml(machines, overlay=False)
    assert config is not None and findings == []
    assert config.accounts_on("pc", "gemini") == ("gemini-ultra",)
    assert config.account_home("pc", "gemini", "gemini-ultra") is None
    assert account_home.prepare(config, "pc", "gemini-bot", bot_home) == []
    assert not (bot_home / ".factory-accounts").exists()


def test_settings_refuses_to_add_every_device_login_harness_with_the_machines_yml_step() -> None:
    assert set(ADD_REFUSED) == DEVICE_LOGIN_ONLY
    assert "harnesses.gemini" in ADD_REFUSED["gemini"] and "machines.yml" in ADD_REFUSED["gemini"]


def test_a_gemini_account_signed_in_from_a_folder_is_refused(tmp_path: Path) -> None:
    machines = tmp_path / "machines.yml"
    machines.write_text(GEMINI_MACHINES.format(
        signed_in_on=", signed_in_on: [pc]", harness="gemini-bot", home="/home/gemini-bot",
    ), encoding="utf-8")
    config, findings = load_machines_yml(machines, overlay=False)
    assert config is None
    assert any("signed_in_on is not supported for a gemini account" in item.message for item in findings)


GEMINI_DECISION = "docs/decisions/1412-gemini-harness.md"
GEMINI_BOT_SKILL = "bots/gemini-bot/SKILL.md"
GEMINI_ADAPTER = "skills/factory/harness/gemini.md"
GEMINI_DOCS = (GEMINI_DECISION, "docs/ACCOUNTS.md", "docs/RUNBOOK-HARDENING.md", GEMINI_BOT_SKILL, GEMINI_ADAPTER)
SHELL_FENCES = {"", "sh", "bash", "shell", "console"}


def _doc(path: str) -> str:
    return (pstack_pin.ROOT / path).read_text(encoding="utf-8")


def _fenced_blocks(text: str) -> list[tuple[str, str]]:
    return re.findall(r"^\s*```([\w-]*)[^\n]*\n(.*?)^\s*```", text, flags=re.MULTILINE | re.DOTALL)


def _command_word(part: str) -> str:
    part = re.sub(r"^\s*(?:\$\s*)?sudo\s.*?\s-\w*c\s+['\"]", "", part)
    words = part.split()
    while words:
        if words[0] == "-u" and len(words) > 1:
            words = words[2:]
        elif words[0] in {"$", "env", "sudo", "-H"} or re.fullmatch(r"[A-Za-z_]\w*=\S*", words[0]):
            words = words[1:]
        else:
            break
    return words[0].strip("'\"") if words else ""


def _gemini_commands(text: str) -> list[str]:
    return [
        line.strip()
        for tag, block in _fenced_blocks(text)
        if tag in SHELL_FENCES
        for line in block.splitlines()
        for part in re.split(r";|&&|\|\||\||`", line)
        if _command_word(part) == "gemini"
    ]


@pytest.mark.parametrize("line, runs_gemini", [
    ("NO_BROWSER=true gemini", True),
    ("env -u X gemini -p hi", True),
    ("sudo -u gemini-bot -H bash -lc 'gemini'", True),
    ("orch status && gemini auth", True),
    ("- gemini", False),
    ("sudo -u gemini-bot -H bash -lc 'env -u GEMINI_CLI_HOME agy'", False),
])
def test_the_fenced_command_scanner_finds_gemini_run_as_a_command(line: str, runs_gemini: bool) -> None:
    assert bool(_gemini_commands(f"```sh\n{line}\n```\n")) is runs_gemini
    assert _gemini_commands(f"```yaml\n{line}\n```\n") == []


@pytest.mark.parametrize("path", GEMINI_DOCS)
def test_no_fenced_block_runs_gemini_as_a_command(path: str) -> None:
    assert _gemini_commands(_doc(path)) == []


@pytest.mark.parametrize("path", GEMINI_DOCS)
def test_the_gemini_docs_name_the_agy_models_probe(path: str) -> None:
    assert "`agy models`" in " ".join(_doc(path).split())


@pytest.mark.parametrize("path", [GEMINI_DECISION, "docs/ACCOUNTS.md", "docs/RUNBOOK-HARDENING.md"])
def test_the_gemini_sign_in_docs_give_the_login_command_verbatim(path: str) -> None:
    command = account_doctor.login_command("gemini", None)
    assert any(command in block for _, block in _fenced_blocks(_doc(path)))


@pytest.mark.parametrize("path", [GEMINI_BOT_SKILL, GEMINI_ADAPTER])
def test_the_gemini_bot_skill_and_adapter_describe_headless_agy_on_the_device_login(path: str) -> None:
    text = " ".join(_doc(path).split())
    for needed in ("agy -p", "--dangerously-skip-permissions", "--output-format stream-json", "`agy models`",
                   "each device's `gemini-bot` login"):
        assert needed in text
    for stale in ("GEMINI_CLI_HOME", ".factory-accounts", "--yolo", "gemini -p"):
        assert stale not in text


def test_the_gemini_decision_and_sign_in_docs_name_plan_a_on_google_ai_ultra() -> None:
    decision = _doc(GEMINI_DECISION)
    assert "#1639" in decision
    assert "Google AI Ultra" in decision
    for path in ("docs/ACCOUNTS.md", "docs/RUNBOOK-HARDENING.md"):
        assert "Gemini Code Assist" not in _doc(path)


def test_gemini_pstack_adapter_and_bot_skill_exist_and_verify() -> None:
    assert pstack_pin.verify_pin(pstack_pin.ROOT) == []
    assert (pstack_pin.ROOT / "bots" / "gemini-bot" / "SKILL.md").is_file()
    assert (pstack_pin.ROOT / "config" / "waiter-gemini-bot.example.yml").is_file()
    brief = render_brief(
        job("build", "gemini"),
        bot="gemini-bot",
        context=None,
        factory_root="/home/gemini-bot/factory",
    )
    assert "## Skills" in brief
    assert "`/home/gemini-bot/factory/skills/factory/harness/gemini.md`" in brief
    assert "inherit-parent" in brief


def _runbook_gemini_step() -> str:
    text = _doc("docs/RUNBOOK-HARDENING.md")
    return text[text.index("2. **Gemini (`agy`):**"):text.index("3. **Additional Same-Harness Accounts")]


def test_the_runbook_gemini_step_writes_a_machines_local_yml_that_loads(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("ORCH_NO_LOCAL_OVERLAY", raising=False)
    blocks = [block for tag, block in _fenced_blocks(_runbook_gemini_step()) if tag == "yaml"]
    assert len(blocks) == 1
    shutil.copy(ROOT / "machines.yml", tmp_path / "machines.yml")
    (tmp_path / "machines.local.yml").write_text(blocks[0], encoding="utf-8")
    config, findings = load_machines_yml(tmp_path / "machines.yml")
    assert [f for f in findings if f.severity == "error"] == []
    assert config is not None
    assert "gemini" in config.device("pc").harnesses


def _orch_job_run_commands() -> list[tuple[str, str]]:
    paths = [*sorted(ROOT.glob("bots/*/SKILL.md")), *sorted(ROOT.glob("skills/factory/harness/*.md"))]
    return [
        (str(path.relative_to(ROOT)), span)
        for path in paths
        for span in re.findall(r"`(orch job run [^`]*)`", " ".join(path.read_text(encoding="utf-8").split()))
        if "$ORCH_JOB_BRIEF" in span
    ]


def _shell_words(command: str) -> list[str]:
    stubbed = re.sub(r"<[^>]*>", "X", command)
    script = 'orch() { printf "%s\\0" "$@"; }; ' + stubbed
    env = {key: value for key, value in os.environ.items() if key != "ORCH_JOB_BRIEF"}
    out = subprocess.run(["bash", "-c", script], env=env, capture_output=True, text=True, check=True).stdout
    return out.split("\0")[:-1]


def test_the_shell_word_reader_sees_double_quotes_expand_the_brief_path() -> None:
    assert not any("$ORCH_JOB_BRIEF" in word for word in _shell_words('orch job run b X -- agy -p "Read $ORCH_JOB_BRIEF"'))
    assert "Read $ORCH_JOB_BRIEF" in _shell_words("orch job run b X -- agy -p 'Read $ORCH_JOB_BRIEF'")


def test_every_shipped_orch_job_run_command_keeps_the_brief_path_for_orch_to_set() -> None:
    commands = _orch_job_run_commands()
    assert GEMINI_BOT_SKILL in {path for path, _ in commands}
    for path, command in commands:
        assert any("$ORCH_JOB_BRIEF" in word for word in _shell_words(command)), (path, command)
