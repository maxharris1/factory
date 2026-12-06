import io
import json
import sqlite3
import sys
from pathlib import Path

import pytest

from lib import job_run, steer_control, telemetry
from lib.harnesses.codex_steer import (
    APP_SERVER,
    OPTION_RULES,
    AppServerLaunch,
    CodexSteer,
    Refusal,
    launch,
)

WORKTREE = Path("/jobs/job-1")
DEFAULT_THREAD = {
    "cwd": "/jobs/job-1",
    "sandbox": "read-only",
    "approvalPolicy": "never",
    "ephemeral": False,
}


def _launched(*words: str) -> AppServerLaunch:
    result = launch(["/usr/local/bin/codex", *words], WORKTREE)
    assert isinstance(result, AppServerLaunch), result
    return result


ROWS = [
    pytest.param(["-c", "model_reasoning_effort=high"], ["-c", "model_reasoning_effort=high"], {}, id="effort"),
    pytest.param(["--config", 'model_provider="ollama"'], ["-c", 'model_provider="ollama"'], {}, id="config-long"),
    pytest.param(["--config=model_reasoning_effort=low"], ["-c", "model_reasoning_effort=low"], {}, id="config-equals"),
    pytest.param(["-m", "gpt-5.5"], ["-c", 'model="gpt-5.5"'], {}, id="model"),
    pytest.param(["--model", "gpt-5.5"], ["-c", 'model="gpt-5.5"'], {}, id="model-long"),
    pytest.param(["-s", "workspace-write"], [], {"sandbox": "workspace-write"}, id="sandbox"),
    pytest.param(["--sandbox", "danger-full-access"], [], {"sandbox": "danger-full-access"}, id="sandbox-long"),
    pytest.param(["-sworkspace-write"], [], {"sandbox": "workspace-write"}, id="sandbox-joined"),
    pytest.param(["-s=workspace-write"], [], {"sandbox": "workspace-write"}, id="sandbox-short-equals"),
    pytest.param(["-m=gpt-5.5"], ["-c", 'model="gpt-5.5"'], {}, id="model-short-equals"),
    pytest.param(
        ["-c=model_reasoning_effort=high"], ["-c", "model_reasoning_effort=high"], {}, id="effort-short-equals"
    ),
    pytest.param(["-C=sub/dir"], [], {"cwd": "/jobs/job-1/sub/dir"}, id="cd-short-equals"),
    pytest.param(["-a=never"], [], {"approvalPolicy": "never"}, id="approval-short-equals"),
    pytest.param(
        ["-c", 'sandbox_mode="workspace-write"'],
        ["-c", 'sandbox_mode="workspace-write"'],
        {"sandbox": "workspace-write"},
        id="sandbox-config",
    ),
    pytest.param(["--full-auto"], [], {"sandbox": "workspace-write"}, id="full-auto"),
    pytest.param(
        ["--dangerously-bypass-approvals-and-sandbox"],
        [],
        {"sandbox": "danger-full-access", "approvalPolicy": "never"},
        id="bypass",
    ),
    pytest.param(["--yolo"], [], {"sandbox": "danger-full-access", "approvalPolicy": "never"}, id="yolo"),
    pytest.param(
        ["-c", "sandbox_mode=danger-full-access"],
        ["-c", "sandbox_mode=danger-full-access"],
        {"sandbox": "danger-full-access"},
        id="sandbox-config-bare",
    ),
    pytest.param(
        ["-c", 'sandbox_mode = "workspace-write" # pinned'],
        ["-c", 'sandbox_mode = "workspace-write" # pinned'],
        {"sandbox": "workspace-write"},
        id="sandbox-config-comment",
    ),
    pytest.param(["-a", "never"], [], {"approvalPolicy": "never"}, id="approval"),
    pytest.param(["--ask-for-approval", "never"], [], {"approvalPolicy": "never"}, id="approval-long"),
    pytest.param(
        ["-c", "approval_policy='never'"],
        ["-c", "approval_policy='never'"],
        {"approvalPolicy": "never"},
        id="approval-config",
    ),
    pytest.param(["-C", "sub/dir"], [], {"cwd": "/jobs/job-1/sub/dir"}, id="cd-relative"),
    pytest.param(["--cd", "/elsewhere"], [], {"cwd": "/elsewhere"}, id="cd-absolute"),
    pytest.param(["--json"], [], {}, id="json"),
    pytest.param(["--experimental-json"], [], {}, id="experimental-json"),
    pytest.param(["--skip-git-repo-check"], [], {}, id="skip-git-repo-check"),
    pytest.param(["--color", "never"], [], {}, id="color"),
]


@pytest.mark.parametrize("option,carried,thread", ROWS)
def test_launch_maps_each_option_row(option: list[str], carried: list[str], thread: dict) -> None:
    result = _launched("exec", *option, "-")
    assert result.argv == ("/usr/local/bin/codex", *carried, *APP_SERVER)
    assert result.thread == {**DEFAULT_THREAD, **thread}
    assert result.prompt is None


def test_every_mapped_option_in_the_table_has_a_row_case() -> None:
    tested = {param.values[0][0].split("=")[0] for param in ROWS}
    mapped = {name for name, rule in OPTION_RULES.items() if rule.effect is not None}
    assert mapped <= tested


REFUSED = sorted(name for name, rule in OPTION_RULES.items() if rule.effect is None)


def test_the_refused_options_are_the_ones_with_no_app_server_form() -> None:
    assert REFUSED == sorted(
        [
            "--add-dir",
            "-p", "--profile",
            "-i", "--image",
            "-o", "--output-last-message",
            "--output-schema",
        ]
    )


@pytest.mark.parametrize("option", REFUSED)
def test_launch_refuses_each_option_with_no_app_server_form(option: str) -> None:
    result = launch(["codex", "exec", "--json", option, "value", "-"], WORKTREE)
    assert result == Refusal(option, "has no app-server form")
    assert str(result) == f"steering off: {option} has no app-server form"


@pytest.mark.parametrize(
    "word,option", [("--add-dir=/state", "--add-dir"), ("-ishot.png", "-i"), ("-i=shot.png", "-i")]
)
def test_launch_refuses_a_refused_option_in_its_joined_form(word: str, option: str) -> None:
    assert launch(["codex", "exec", word, "-"], WORKTREE) == Refusal(option, "has no app-server form")


def test_launch_refuses_an_option_with_no_row() -> None:
    assert launch(["codex", "exec", "--oss", "-"], WORKTREE) == Refusal(
        "--oss", "is not an exec option steering knows"
    )


def test_launch_refuses_an_option_missing_its_value() -> None:
    assert launch(["codex", "exec", "-m"], WORKTREE) == Refusal("-m", "has no value")


def test_launch_refuses_a_value_on_a_flag() -> None:
    assert launch(["codex", "exec", "--json=yes", "-"], WORKTREE) == Refusal(
        "--json", "takes no value"
    )


@pytest.mark.parametrize(
    "argv",
    [["codex", "login"], ["codex"], ["env", "codex", "exec", "-"], []],
    ids=["other-subcommand", "bare", "wrapper", "empty"],
)
def test_launch_refuses_a_command_that_is_not_codex_exec(argv: list[str]) -> None:
    result = launch(argv, WORKTREE)
    assert isinstance(result, Refusal)
    assert result.reason == "is not a codex exec command"


def test_launch_refuses_a_second_prompt_word() -> None:
    assert launch(["codex", "exec", "one", "two"], WORKTREE) == Refusal(
        "two", "is a second prompt"
    )


def test_launch_carries_a_positional_prompt() -> None:
    assert _launched("exec", "--json", "fix the bug").prompt == "fix the bug"


def test_launch_carries_the_prompt_after_a_double_dash() -> None:
    assert _launched("exec", "--", "-not an option").prompt == "-not an option"
    assert _launched("exec", "--", "review").prompt == "review"


def test_launch_reads_the_brief_from_stdin_with_no_prompt_or_a_dash() -> None:
    assert _launched("exec").prompt is None
    assert _launched("exec", "-").prompt is None


def test_launch_takes_global_options_before_exec_and_its_alias() -> None:
    result = _launched("-c", "model_provider=openai", "e", "-m", "o4", "-")
    assert result.argv == (
        "/usr/local/bin/codex",
        "-c", "model_provider=openai",
        "-c", 'model="o4"',
        *APP_SERVER,
    )


def test_launch_keeps_routed_model_and_effort_in_order() -> None:
    result = _launched(
        "exec", "--json", "--skip-git-repo-check", "-s", "workspace-write",
        "-m", "gpt-5.5", "-c", "model_reasoning_effort=xhigh", "-",
    )
    assert result.argv == (
        "/usr/local/bin/codex",
        "-c", 'model="gpt-5.5"',
        "-c", "model_reasoning_effort=xhigh",
        "app-server", "--listen", "stdio://",
    )
    assert result.thread == {**DEFAULT_THREAD, "sandbox": "workspace-write"}


@pytest.mark.parametrize(
    "options,sandbox",
    [
        (["-s", "read-only", "-c", "sandbox_mode=workspace-write"], "read-only"),
        (["--full-auto", "-c", "sandbox_mode=danger-full-access"], "danger-full-access"),
        (["-s", "read-only", "--full-auto"], "read-only"),
        (["-s", "workspace-write", "-s", "danger-full-access"], "danger-full-access"),
        (["--yolo", "-s", "read-only"], "danger-full-access"),
    ],
    ids=["flag-beats-config", "config-beats-full-auto", "flag-beats-full-auto", "last-flag", "bypass-wins"],
)
def test_launch_resolves_the_sandbox_as_codex_sandbox_does(options: list[str], sandbox: str) -> None:
    assert _launched("exec", *options, "-").thread["sandbox"] == sandbox


@pytest.mark.parametrize(
    "option,value",
    [
        ("-a", "on-request"),
        ("--ask-for-approval", "untrusted"),
        ("-c", 'approval_policy="on-failure"'),
    ],
)
def test_launch_refuses_an_approval_policy_nothing_answers(option: str, value: str) -> None:
    result = launch(["codex", "exec", option, value, "-"], WORKTREE)
    assert isinstance(result, Refusal)
    assert result.option == option
    assert "approvals that nothing answers" in result.reason


@pytest.mark.parametrize(
    "option,value",
    [("-s", "bogus"), ("--sandbox", "readonly"), ("-c", 'sandbox_mode="full"')],
)
def test_launch_refuses_an_unknown_sandbox(option: str, value: str) -> None:
    result = launch(["codex", "exec", option, value, "-"], WORKTREE)
    assert isinstance(result, Refusal)
    assert result.option == option
    assert result.reason.startswith("names an unknown sandbox")


@pytest.mark.parametrize("subcommand", ["resume", "review", "help"])
def test_launch_refuses_an_exec_subcommand(subcommand: str) -> None:
    assert launch(["codex", "exec", "--json", subcommand, "abc"], WORKTREE) == Refusal(
        subcommand, "is an exec subcommand"
    )


def test_launch_uses_the_last_cd() -> None:
    assert _launched("exec", "-C", "a", "--cd", "b", "-").thread["cwd"] == "/jobs/job-1/b"


FAKE_SERVER = r'''
import json
import os
import signal
import sys

signal.alarm(10)
assert sys.argv[1:] == ["app-server", "--listen", "stdio://"]
thread = "0199a213-81c0-7800-8aa1-bbab2a035a53"
turn = {"id": "turn-1", "status": "inProgress"}


def receive():
    line = input()
    with open("requests.jsonl", "a") as log:
        log.write(line + "\n")
    return json.loads(line)


def send(**frame):
    print(json.dumps(frame), flush=True)


def notify(method, **params):
    send(method=method, params={"threadId": thread, **params})


first = receive()
assert first["method"] == "initialize"
assert all(first["params"]["clientInfo"][k] for k in ("name", "version"))
send(id=999, result={})
send(id=first["id"], method="item/commandExecution/requestApproval", params={})
answer = receive()
assert answer["id"] == first["id"] and answer["error"]["code"] == -32601
send(id=first["id"], result={})
ready = receive()
assert ready["method"] == "initialized" and "id" not in ready
start = receive()
assert start["method"] == "thread/start"
assert start["params"] == {
    "cwd": os.getcwd(), "sandbox": "workspace-write", "ephemeral": False, "approvalPolicy": "never",
}
send(id=first["id"], result={})
send(id=start["id"], result={"thread": {"id": thread}})
request = receive()
assert request["method"] == "turn/start"
assert request["params"] == {
    "threadId": thread, "input": [{"type": "text", "text": os.environ["EXPECTED_PROMPT"], "text_elements": []}],
}

late = os.environ["LATE_REPLY"] == "1"
if not late:
    send(id=request["id"], result={"turn": turn})
notify("turn/started", turn=turn)
notify("turn/completed", turn={})
notify("turn/completed", turn={"id": "other-turn", "status": "completed"})
notify("turn/completed", threadId="other-thread", turn={**turn, "status": "completed"})
total = {"inputTokens": 100, "cachedInputTokens": 40, "outputTokens": 8}
notify("thread/tokenUsage/updated", turnId=turn["id"], tokenUsage={"total": total})
message = {"id": "msg", "type": "agentMessage", "text": "Complete.\nORCH-HANDOFF: 123456"}
notify("item/completed", turnId=turn["id"], item=message)
notify("turn/completed", turn={**turn, "status": "completed"})
if late:
    send(id="check", method="unknown", params={})
    assert receive()["id"] == "check"
    send(id=request["id"], result={"turn": turn})
assert sys.stdin.read() == ""
trailer = {"id": "trailer", "type": "reasoning", "summary": ["drained after EOF"]}
notify("item/completed", turnId=turn["id"], item=trailer)
'''


@pytest.fixture
def codex_session(tmp_path: Path):
    out = io.BytesIO()
    session = telemetry.Session(
        connect=lambda: sqlite3.connect(tmp_path / "orch.db"), job_id="steer", bot="codex-bot",
        repo="acme/widgets", harness="codex", flags=telemetry.stream_flags(["codex", "exec", "--json", "-"]),
        raw_log=telemetry.EventLog(tmp_path / "events.jsonl", log=print), scrub=telemetry.Scrubber({}),
        log=print, stdout=out,
    )
    yield session, out
    session.finish(0)


@pytest.mark.parametrize("prompt,late_reply", [(None, False), ("argv prompt", True)])
def test_app_server_turn_reaches_telemetry_and_exits(tmp_path: Path, codex_session, prompt, late_reply) -> None:
    fake = tmp_path / "codex"
    fake.write_text(f"#!{sys.executable}\n{FAKE_SERVER}")
    fake.chmod(0o755)
    brief = "First line\nsecond line"
    plan = launch(["codex", "exec", "--sandbox", "workspace-write", prompt or "-"], tmp_path)
    assert isinstance(plan, AppServerLaunch)
    session, out = codex_session
    adapter = CodexSteer(plan, brief, session)
    code = job_run.run(
        plan.argv, beat=lambda: None, interval=1, log=print, cwd=tmp_path,
        env={"PATH": str(tmp_path), "EXPECTED_PROMPT": prompt or brief, "LATE_REPLY": str(int(late_reply))},
        duplex=adapter.run,
    )
    assert code == 0
    assert adapter.thread_id == session.summary.thread_id == "0199a213-81c0-7800-8aa1-bbab2a035a53"
    requests = [json.loads(line) for line in (tmp_path / "requests.jsonl").read_text().splitlines()]
    assert [request["method"] for request in requests if "method" in request] == [
        "initialize", "initialized", "thread/start", "turn/start",
    ]
    assert len({request["id"] for request in requests if "method" in request and "id" in request}) == 3
    assert adapter.active_turn is None
    events = [json.loads(line) for line in (tmp_path / "events.jsonl").read_text().splitlines()]
    assert [e["type"] for e in events] == [
        "thread.started", "turn.started", "item.completed", "turn.completed", "item.completed",
    ]
    assert events[-1]["item"]["text"] == "drained after EOF"
    assert (session.summary.tokens_in, session.summary.tokens_cached, session.summary.tokens_out) == (100, 40, 8)
    replay = [json.loads(line) for line in (tmp_path / "stream.jsonl").read_text().splitlines()]
    assert any(e["kind"] == "assistant" and "Complete." in e["text"] for e in replay)
    assert out.getvalue() == b"ORCH-HANDOFF: 123456\n"


def test_eof_during_initialize_closes_stdin(codex_session) -> None:
    session, _ = codex_session
    stdin = io.BytesIO()
    adapter = CodexSteer(_launched("exec", "-"), "brief", session)
    adapter.run(stdin, io.BytesIO())
    assert stdin.closed
    assert session.summary.events == 0


def test_initialize_error_reaches_the_exec_stream(codex_session, tmp_path: Path) -> None:
    session, _ = codex_session
    stdin = io.BytesIO()
    server = io.BytesIO(b'{"id":1,"error":{"code":-32000,"message":"cannot initialize"}}\n')
    CodexSteer(_launched("exec", "-"), "brief", session).run(stdin, server)
    assert stdin.closed
    assert json.loads((tmp_path / "events.jsonl").read_text()) == {"type": "error", "message": "cannot initialize"}


def test_stdout_eof_with_an_active_turn_drains_telemetry(codex_session, tmp_path: Path) -> None:
    session, out = codex_session
    stdin = io.BytesIO()
    thread_id = "0199a213-81c0-7800-8aa1-bbab2a035a53"
    frames = [
        {"id": 1, "result": {}},
        {"id": 2, "result": {"thread": {"id": thread_id}}},
        {"id": 3, "result": {"turn": {"id": "turn-1"}}},
        {"method": "item/completed", "params": {"threadId": thread_id, "turnId": "turn-1", "item": {
            "id": "message", "type": "agentMessage", "text": "ORCH-HANDOFF: 123456",
        }}},
    ]
    stdout = io.BytesIO(b"".join(json.dumps(frame).encode() + b"\n" for frame in frames))
    adapter = CodexSteer(_launched("exec", "-"), "brief", session)
    adapter.run(stdin, stdout)
    assert stdin.closed
    assert adapter.active_turn is not None and adapter.active_turn.id == "turn-1"
    assert out.getvalue() == b"ORCH-HANDOFF: 123456\n"
    assert (tmp_path / "stream.jsonl").is_file()


STEER_SERVER = r'''
import json
import os
import signal
import sys
import time

signal.alarm(10)
thread = "thread-1"


def receive():
    line = sys.stdin.readline()
    with open("requests.jsonl", "a") as log:
        log.write(line)
    return json.loads(line) if line else None


def expect(method):
    frame = receive()
    assert frame is not None and frame.get("method") == method, (method, frame)
    return frame


def send(**frame):
    print(json.dumps(frame), flush=True)


def notify(method, **params):
    send(method=method, params={"threadId": thread, **params})


def turn(ident, status="inProgress"):
    return {"id": ident, "status": status}


def still_reading():
    send(id="check", method="unknown", params={})
    assert receive()["id"] == "check"


send(id=expect("initialize")["id"], result={})
expect("initialized")
send(id=expect("thread/start")["id"], result={"thread": {"id": thread}})
send(id=expect("turn/start")["id"], result={"turn": turn("turn-1")})
notify("turn/started", turn=turn("turn-1"))
scenario = os.environ["SCENARIO"]
if scenario == "steer":
    steer = expect("turn/steer")
    time.sleep(0.3)
    send(id=steer["id"], result={"turnId": "turn-1"})
    notify("turn/completed", turn=turn("turn-1", "completed"))
elif scenario == "race":
    steer = expect("turn/steer")
    notify("turn/completed", turn=turn("turn-1", "completed"))
    still_reading()
    send(id=steer["id"], error={"code": -32600, "message": "no active turn to steer"})
    start = expect("turn/start")
    send(id=start["id"], result={"turn": turn("turn-2")})
    notify("turn/started", turn=turn("turn-2"))
    still_reading()
    notify("turn/completed", turn=turn("turn-2", "completed"))
elif scenario == "stop":
    interrupt = expect("turn/interrupt")
    send(id=interrupt["id"], result={})
    notify("turn/completed", turn=turn("turn-1", "interrupted"))
assert sys.stdin.read() == ""
'''


def _steered(tmp_path: Path, session, scenario: str, *ops: tuple[str, str | None]):
    fake = tmp_path / "codex"
    fake.write_text(f"#!{sys.executable}\n{STEER_SERVER}")
    fake.chmod(0o755)
    spool = tmp_path / "spool"
    spool.mkdir(mode=0o700)
    ids = []
    for op, text in ops:
        request = steer_control.new_request("steer", op, "ops", text=text)
        steer_control.enqueue_request(spool, request)
        ids.append(request.id)
    plan = launch(["codex", "exec", "-"], tmp_path)
    assert isinstance(plan, AppServerLaunch)
    logs: list[str] = []
    adapter = CodexSteer(plan, "brief", session, spool=spool, job_id="steer", log=logs.append, poll_seconds=0.05)
    code = job_run.run(
        plan.argv, beat=lambda: None, interval=1, log=print, cwd=tmp_path,
        env={"PATH": str(tmp_path), "SCENARIO": scenario}, duplex=adapter.run,
    )
    sent = [json.loads(line) for line in (tmp_path / "requests.jsonl").read_text().splitlines()]
    acks = [json.loads(next(spool.glob(f"*{request_id}.json")).read_text()).get("ack") for request_id in ids]
    assert logs == []
    return code, adapter, [frame for frame in sent if "method" in frame], acks


def _steer_records(tmp_path: Path) -> list[dict]:
    replay = [json.loads(line) for line in (tmp_path / "stream.jsonl").read_text().splitlines()]
    return [
        {key: record[key] for key in ("actor", "op", "text", "status")}
        for record in replay if record["kind"] == "steer"
    ]


def _input(text: str) -> list[dict]:
    return [{"type": "text", "text": text, "text_elements": []}]


def test_a_nudge_mid_turn_steers_the_active_turn_once(tmp_path: Path, codex_session) -> None:
    session, _ = codex_session
    code, adapter, sent, acks = _steered(tmp_path, session, "steer", ("nudge", "also add tests"))
    assert code == 0
    assert [frame["method"] for frame in sent] == [
        "initialize", "initialized", "thread/start", "turn/start", "turn/steer",
    ]
    assert sent[-1]["params"] == {"threadId": "thread-1", "expectedTurnId": "turn-1", "input": _input("also add tests")}
    assert [ack["status"] for ack in acks] == ["applied"]
    assert adapter.active_turn is None
    session.finish(0)
    assert _steer_records(tmp_path) == [{"actor": "ops", "op": "nudge", "text": "also add tests", "status": "applied"}]


def test_a_nudge_that_loses_the_completion_race_starts_a_new_turn(tmp_path: Path, codex_session) -> None:
    session, _ = codex_session
    code, adapter, sent, acks = _steered(tmp_path, session, "race", ("nudge", "one more thing"))
    assert code == 0
    assert [frame["method"] for frame in sent] == [
        "initialize", "initialized", "thread/start", "turn/start", "turn/steer", "turn/start",
    ]
    assert sent[-1]["params"] == {"threadId": "thread-1", "input": _input("one more thing")}
    assert [ack["status"] for ack in acks] == ["applied"]
    assert adapter.active_turn is None
    events = [json.loads(line)["type"] for line in (tmp_path / "events.jsonl").read_text().splitlines()]
    assert events == ["thread.started", "turn.started", "turn.completed", "turn.started", "turn.completed"]


def test_stop_interrupts_the_turn_and_ends_the_session(tmp_path: Path, codex_session) -> None:
    session, _ = codex_session
    code, _adapter, sent, acks = _steered(tmp_path, session, "stop", ("stop", None))
    assert code == 0
    assert sent[-1] == {"id": sent[-1]["id"], "method": "turn/interrupt", "params": {
        "threadId": "thread-1", "turnId": "turn-1",
    }}
    assert [ack["status"] for ack in acks] == ["applied"]


def test_each_request_is_recorded_and_acked(tmp_path: Path, codex_session) -> None:
    session, _ = codex_session
    _code, _adapter, sent, acks = _steered(
        tmp_path, session, "stop", ("pause", None), ("resume", "go on"), ("stop", None), ("nudge", "too late"),
    )
    assert [frame["method"] for frame in sent].count("turn/interrupt") == 1
    assert [(ack["status"], ack["detail"]) for ack in acks] == [
        ("rejected", "Codex steering does not support pause yet"),
        ("rejected", "Codex steering does not support resume yet"),
        ("applied", ""),
        ("rejected", "session ended"),
    ]
    session.finish(0)
    assert _steer_records(tmp_path) == [
        {"actor": "ops", "op": "pause", "text": None, "status": "rejected"},
        {"actor": "ops", "op": "resume", "text": "go on", "status": "rejected"},
        {"actor": "ops", "op": "stop", "text": None, "status": "applied"},
        {"actor": "ops", "op": "nudge", "text": "too late", "status": "rejected"},
    ]
