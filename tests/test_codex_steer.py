import io
import json
import os
import select
import sqlite3
import subprocess
import sys
import threading
import time
from functools import partial
from pathlib import Path

import pytest

from lib import job_run, steer_control, telemetry
from lib.harnesses.claude_steer import continuation
from lib.harnesses.codex_steer import (
    APP_SERVER,
    OPTION_RULES,
    AppServerLaunch,
    CodexSteer,
    Refusal,
    launch,
)
from lib.queue import JobRequest, SQLiteJobQueue
from lib.telemetry import start_session
from tests.pool_helpers import LOCAL_BOX_MACHINES, pool_claim

REPO = Path(__file__).resolve().parent.parent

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


@pytest.mark.parametrize("mode, carried", [("", ("-c", 'model_reasoning_summary="auto"')), ("counters", ())])
def test_launch_carries_the_summary_request_to_the_app_server(
    tmp_path: Path, mode: str, carried: tuple[str, ...]
) -> None:
    session = start_session(
        connect=lambda: sqlite3.connect(tmp_path / "orch.db"), database=tmp_path / "orch.db", job_id="job-1",
        bot="codex-bot", repo="acme/widgets", command=["codex", "exec", "-c", "model_reasoning_effort=xhigh", "-"],
        log=lambda _line: None, environ={"ORCH_TELEMETRY": mode},
    )
    assert session is not None
    result = launch(session.flags.argv, WORKTREE)
    assert isinstance(result, AppServerLaunch), result
    assert result.argv == ("codex", *carried, "-c", "model_reasoning_effort=xhigh", *APP_SERVER)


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
    adapter = CodexSteer(plan, brief, session, budget=job_run.Budget(600))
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
    adapter = CodexSteer(_launched("exec", "-"), "brief", session, budget=job_run.Budget(600))
    adapter.run(stdin, io.BytesIO())
    assert stdin.closed
    assert session.summary.events == 0


def test_initialize_error_reaches_the_exec_stream(codex_session, tmp_path: Path) -> None:
    session, _ = codex_session
    stdin = io.BytesIO()
    server = io.BytesIO(b'{"id":1,"error":{"code":-32000,"message":"cannot initialize"}}\n')
    CodexSteer(_launched("exec", "-"), "brief", session, budget=job_run.Budget(600)).run(stdin, server)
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
    adapter = CodexSteer(_launched("exec", "-"), "brief", session, budget=job_run.Budget(600))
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


def enqueue(op, text=None):
    sys.path.insert(0, os.environ["REPO"])
    from pathlib import Path
    from lib import steer_control
    request = steer_control.new_request("steer", op, "ops", text=text)
    steer_control.enqueue_request(Path(os.environ["SPOOL"]), request)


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
elif scenario == "pause":
    enqueue("pause")
    interrupt = expect("turn/interrupt")
    assert interrupt["params"] == {"threadId": thread, "turnId": "turn-1"}
    send(id=interrupt["id"], result={})
    notify("turn/completed", turn=turn("turn-1", "interrupted"))
    still_reading()
    enqueue("resume", "then add the tests")
    start = expect("turn/start")
    assert start["params"] == {"threadId": thread, "input": [{
        "type": "text", "text": os.environ["CONTINUATION"], "text_elements": [],
    }]}
    send(id=start["id"], result={"turn": turn("turn-2")})
    notify("turn/started", turn=turn("turn-2"))
    notify("turn/completed", turn=turn("turn-2", "completed"))
assert sys.stdin.read() == ""
'''


def _steered(
    tmp_path: Path, session, scenario: str, *ops: tuple[str, str | None], budget: job_run.Budget | None = None,
):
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
    adapter = CodexSteer(
        plan, "brief", session, spool=spool, job_id="steer", log=logs.append, poll_seconds=0.05,
        budget=budget or job_run.Budget(600),
    )
    code = job_run.run(
        plan.argv, beat=lambda: None, interval=1, log=print, cwd=tmp_path,
        env={
            "PATH": str(tmp_path), "SCENARIO": scenario, "SPOOL": str(spool), "REPO": str(REPO),
            "CONTINUATION": continuation("then add the tests"),
        },
        duplex=adapter.run,
    )
    sent = [json.loads(line) for line in (tmp_path / "requests.jsonl").read_text().splitlines()]
    entries = sorted(spool.glob("*.json")) if not ids else [next(spool.glob(f"*{i}.json")) for i in ids]
    acks = [json.loads(entry.read_text()).get("ack") for entry in entries]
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



REPLIES = {
    "initialize": {}, "thread/start": {"thread": {"id": "thread-1"}}, "turn/start": {"turn": {"id": "turn-1"}},
    "turn/interrupt": {},
}


class Peer:
    def __init__(self, adapter: CodexSteer) -> None:
        client_in, self._requests = os.pipe()
        self._replies, client_out = os.pipe()
        self._buffer = b""
        self.methods: list[str] = []
        self._out = os.fdopen(client_out, "wb")
        self._thread = threading.Thread(
            target=adapter.run, args=(os.fdopen(self._requests, "wb"), os.fdopen(self._replies, "rb")), daemon=True,
        )
        self._in = client_in
        self._thread.start()

    def receive(self, timeout: float = 2.0) -> dict | None:
        while b"\n" not in self._buffer:
            assert select.select([self._in], [], [], timeout)[0], "client sent nothing"
            chunk = os.read(self._in, 65536)
            if not chunk:
                return None
            self._buffer += chunk
        line, self._buffer = self._buffer.split(b"\n", 1)
        frame = json.loads(line)
        self.methods.extend([frame["method"]] if "method" in frame else [])
        return frame

    def expect(self, method: str) -> dict:
        frame = self.receive()
        assert frame is not None and frame.get("method") == method, (method, frame)
        return frame

    def send(self, **frame) -> None:
        self.write(json.dumps(frame).encode() + b"\n")

    def write(self, raw: bytes) -> None:
        self._out.write(raw)
        self._out.flush()

    def notify(self, method: str, **params) -> None:
        self.send(method=method, params={"threadId": "thread-1", **params})

    def still_reading(self) -> None:
        self.send(id="check", method="unknown", params={})
        assert self.receive()["id"] == "check"

    def start(self) -> None:
        for method in ("initialize", "thread/start", "turn/start"):
            frame = self.expect(method)
            self.send(id=frame["id"], result=REPLIES[method])
            if method == "initialize":
                self.expect("initialized")
        self.still_reading()

    def serve(self) -> None:
        while (frame := self.receive()) is not None:
            if "id" in frame:
                self.send(id=frame["id"], result=REPLIES[frame["method"]])

    def close(self) -> None:
        if not self._out.closed:
            self._out.close()
            os.close(self._in)
        self._thread.join(10)
        assert not self._thread.is_alive()


@pytest.fixture
def app_server():
    peers: list[Peer] = []

    def start(adapter: CodexSteer) -> Peer:
        peers.append(Peer(adapter))
        return peers[-1]

    yield start
    for peer in peers:
        peer.close()


def _spool(tmp_path: Path) -> Path:
    spool = tmp_path / "spool"
    spool.mkdir(mode=0o700)
    return spool


def _enqueue(spool: Path, op: str, text: str | None = None, *, readable: bool = True) -> str:
    request = steer_control.new_request("steer", op, "ops", text=text)
    staging = spool.with_name("staging")
    staging.mkdir(mode=0o700, exist_ok=True)
    path = steer_control.enqueue_request(staging, request)
    if not readable:
        path.chmod(0)
    path.rename(spool / path.name)
    return request.id


def _ack(spool: Path, request_id: str) -> dict | None:
    return json.loads(next(spool.glob(f"*{request_id}.json")).read_text()).get("ack")


def _restore_later(path: Path, mode: int):
    timer = threading.Timer(0.3, path.chmod, (mode,))
    return lambda _message: timer.ident is None and timer.start()


def _adapter(
    session, spool: Path, log=print, poll_seconds: float = 0.05, budget: job_run.Budget | None = None,
) -> CodexSteer:
    return CodexSteer(
        _launched("exec", "-"), "brief", session, spool=spool, job_id="steer", log=log, poll_seconds=poll_seconds,
        budget=budget or job_run.Budget(600),
    )


@pytest.mark.parametrize("withheld", ["initialize", "thread/start", "turn/start"])
def test_stop_lands_while_a_reply_that_names_the_thread_or_turn_is_withheld(
    tmp_path: Path, codex_session, app_server, withheld: str,
) -> None:
    session, _ = codex_session
    spool = _spool(tmp_path)
    peer = app_server(_adapter(session, spool, poll_seconds=0.01))
    while (frame := peer.receive())["method"] != withheld:
        if "id" in frame:
            peer.send(id=frame["id"], result=REPLIES[frame["method"]])
    stop = _enqueue(spool, "stop")
    assert peer.receive() is None
    peer.close()
    assert _ack(spool, stop) == {**_ack(spool, stop), "status": "applied"}


def test_queued_nudges_start_one_turn_at_a_time_and_settle(tmp_path: Path, codex_session, app_server) -> None:
    session, _ = codex_session
    spool = _spool(tmp_path)
    adapter = _adapter(session, spool, poll_seconds=60)
    peer = app_server(adapter)
    peer.start()
    first, second = _enqueue(spool, "nudge", "one"), _enqueue(spool, "nudge", "two")
    peer.notify("turn/completed", turn={"id": "turn-1", "status": "completed"})
    start = peer.expect("turn/start")
    assert start["params"]["input"] == _input("one")
    peer.send(id=start["id"], result={"turn": {"id": "shared"}})
    steer = peer.expect("turn/steer")
    assert steer["params"]["expectedTurnId"] == "shared"
    peer.notify("turn/completed", turn={"id": "shared", "status": "completed"})
    peer.send(id=steer["id"], error={"code": -32600, "message": "no active turn to steer"})
    restart = peer.expect("turn/start")
    assert restart["params"]["input"] == _input("two")
    peer.send(id=restart["id"], result={"turn": {"id": "shared"}})
    peer.notify("turn/completed", turn={"id": "shared", "status": "completed"})
    assert peer.receive() is None
    peer.close()
    assert adapter.active_turn is None
    assert [_ack(spool, request_id)["status"] for request_id in (first, second)] == ["applied", "applied"]


def _two_steers(peer: Peer, spool: Path) -> tuple[str, str, dict, dict]:
    peer.start()
    first, second = _enqueue(spool, "nudge", "one"), _enqueue(spool, "nudge", "two")
    steers = peer.expect("turn/steer"), peer.expect("turn/steer")
    assert [steer["params"]["expectedTurnId"] for steer in steers] == ["turn-1", "turn-1"]
    peer.notify("turn/completed", turn={"id": "turn-1", "status": "completed"})
    return first, second, *steers


def _refuse(peer: Peer, steer: dict) -> None:
    peer.send(id=steer["id"], error={"code": -32600, "message": "no active turn to steer"})


def test_a_fallback_start_that_joins_a_turn_completed_before_its_reply_settles(
    tmp_path: Path, codex_session, app_server,
) -> None:
    session, _ = codex_session
    spool = _spool(tmp_path)
    adapter = _adapter(session, spool)
    peer = app_server(adapter)
    first, second, steer_one, steer_two = _two_steers(peer, spool)
    _refuse(peer, steer_one)
    start = peer.expect("turn/start")
    peer.send(id=start["id"], result={"turn": {"id": "shared"}})
    _refuse(peer, steer_two)
    restart = peer.expect("turn/start")
    assert restart["params"] == {"threadId": "thread-1", "input": _input("two")}
    peer.notify("turn/completed", turn={"id": "shared", "status": "completed"})
    peer.send(id=restart["id"], result={"turn": {"id": "shared"}})
    assert peer.receive() is None
    peer.close()
    assert adapter.active_turn is None
    assert [_ack(spool, request_id)["status"] for request_id in (first, second)] == ["applied", "applied"]


def test_a_steer_refused_while_a_start_is_outstanding_falls_back_to_a_start(
    tmp_path: Path, codex_session, app_server,
) -> None:
    session, _ = codex_session
    spool = _spool(tmp_path)
    peer = app_server(_adapter(session, spool))
    first, second, steer_one, steer_two = _two_steers(peer, spool)
    _refuse(peer, steer_one)
    start = peer.expect("turn/start")
    _refuse(peer, steer_two)
    peer.send(id=start["id"], result={"turn": {"id": "shared"}})
    restart = peer.expect("turn/start")
    assert restart["params"] == {"threadId": "thread-1", "input": _input("two")}
    peer.notify("turn/completed", turn={"id": "shared", "status": "completed"})
    peer.send(id=restart["id"], result={"turn": {"id": "turn-3"}})
    peer.notify("turn/completed", turn={"id": "turn-3", "status": "completed"})
    assert peer.receive() is None
    peer.close()
    assert [_ack(spool, request_id)["status"] for request_id in (first, second)] == ["applied", "applied"]


def test_stop_is_polled_while_a_long_frame_is_still_arriving(tmp_path: Path, codex_session, app_server) -> None:
    session, _ = codex_session
    spool = _spool(tmp_path)
    peer = app_server(_adapter(session, spool))
    peer.start()
    item = {"threadId": "thread-1", "turnId": "turn-1", "item": {"id": "m", "type": "agentMessage", "text": "TAIL"}}
    head, tail = json.dumps({"method": "item/completed", "params": item}).encode().split(b"TAIL")
    peer.write(head)
    done = threading.Event()

    def stream() -> None:
        while not done.wait(0.005):
            peer.write(b"x" * 1024)

    writer = threading.Thread(target=stream, daemon=True)
    writer.start()
    stop = _enqueue(spool, "stop")
    try:
        interrupt = peer.expect("turn/interrupt")
    finally:
        done.set()
        writer.join()
    assert interrupt["params"] == {"threadId": "thread-1", "turnId": "turn-1"}
    peer.write(tail + b"\n")
    assert peer.receive() is None
    peer.close()
    assert _ack(spool, stop)["status"] == "applied"


def test_stop_interrupts_a_turn_announced_before_its_start_reply(tmp_path: Path, codex_session, app_server) -> None:
    session, _ = codex_session
    spool = _spool(tmp_path)
    peer = app_server(_adapter(session, spool))
    for method in ("initialize", "thread/start"):
        peer.send(id=peer.expect(method)["id"], result=REPLIES[method])
        if method == "initialize":
            peer.expect("initialized")
    peer.expect("turn/start")
    peer.notify("turn/started", turn={"id": "turn-1", "status": "inProgress"})
    peer.still_reading()
    stop = _enqueue(spool, "stop")
    interrupt = peer.expect("turn/interrupt")
    assert interrupt["params"] == {"threadId": "thread-1", "turnId": "turn-1"}
    assert peer.receive() is None
    peer.close()
    assert _ack(spool, stop)["status"] == "applied"


@pytest.mark.parametrize("announced_first", [True, False])
def test_a_nudge_steers_a_turn_announced_before_its_start_reply(
    tmp_path: Path, codex_session, app_server, announced_first: bool,
) -> None:
    session, _ = codex_session
    spool = _spool(tmp_path)
    peer = app_server(_adapter(session, spool))
    for method in ("initialize", "thread/start"):
        peer.send(id=peer.expect(method)["id"], result=REPLIES[method])
        if method == "initialize":
            peer.expect("initialized")
    start = peer.expect("turn/start")
    if announced_first:
        peer.notify("turn/started", turn={"id": "turn-1", "status": "inProgress"})
        peer.still_reading()
    nudge = _enqueue(spool, "nudge", "incorporate this before finishing")
    if not announced_first:
        resume = _enqueue(spool, "resume")
        while _ack(spool, resume) is None:
            peer.still_reading()
        peer.notify("turn/started", turn={"id": "turn-1", "status": "inProgress"})
    steer = peer.expect("turn/steer")
    assert steer["params"] == {
        "threadId": "thread-1", "expectedTurnId": "turn-1", "input": _input("incorporate this before finishing"),
    }
    peer.send(id=steer["id"], result={"turnId": "turn-1"})
    peer.notify("turn/completed", turn={"id": "turn-1", "status": "completed"})
    peer.send(id=start["id"], result=REPLIES["turn/start"])
    assert peer.receive() is None
    peer.close()
    assert _ack(spool, nudge)["status"] == "applied"


def test_an_unreadable_spool_entry_keeps_an_idle_session_open(tmp_path: Path, codex_session, app_server) -> None:
    session, _ = codex_session
    spool = _spool(tmp_path)
    failed = threading.Event()
    adapter = _adapter(session, spool, log=lambda _message: failed.set(), poll_seconds=60)
    peer = app_server(adapter)
    peer.start()
    nudge = _enqueue(spool, "nudge", "late", readable=False)
    peer.notify("turn/completed", turn={"id": "turn-1", "status": "completed"})
    assert failed.wait(2)
    next(spool.glob(f"*{nudge}.json")).chmod(0o600)
    peer.still_reading()
    start = peer.expect("turn/start")
    assert start["params"]["input"] == _input("late")
    peer.send(id=start["id"], result={"turn": {"id": "turn-2"}})
    peer.notify("turn/completed", turn={"id": "turn-2", "status": "completed"})
    assert peer.receive() is None
    peer.close()
    assert _ack(spool, nudge)["status"] == "applied"


def test_a_failed_ack_is_retried_after_the_session_ends(tmp_path: Path, codex_session, app_server) -> None:
    session, _ = codex_session
    spool = _spool(tmp_path)
    stop = _enqueue(spool, "stop")
    spool.chmod(0o500)
    peer = app_server(_adapter(session, spool, log=_restore_later(spool, 0o700)))
    peer.serve()
    peer.close()
    assert _ack(spool, stop)["status"] == "applied"
    session.finish(0)
    assert [record["status"] for record in _steer_records(tmp_path)] == ["applied"]


def test_an_entry_unreadable_at_the_final_scan_is_still_acked(tmp_path: Path, codex_session, app_server) -> None:
    session, _ = codex_session
    spool = _spool(tmp_path)
    _enqueue(spool, "stop")
    nudge = _enqueue(spool, "nudge", "after stop", readable=False)
    restore = _restore_later(next(spool.glob(f"*{nudge}.json")), 0o600)
    peer = app_server(_adapter(session, spool, log=restore))
    peer.serve()
    peer.close()
    assert _ack(spool, nudge) == {**_ack(spool, nudge), "status": "rejected", "detail": "session ended"}


def test_stop_interrupts_the_turn_and_ends_the_session(tmp_path: Path, codex_session, app_server) -> None:
    session, _ = codex_session
    spool = _spool(tmp_path)
    peer = app_server(_adapter(session, spool))
    peer.start()
    stop = _enqueue(spool, "stop")
    interrupt = peer.expect("turn/interrupt")
    assert interrupt["params"] == {"threadId": "thread-1", "turnId": "turn-1"}
    peer.send(id=interrupt["id"], result={})
    assert peer.receive() is None
    peer.notify("turn/completed", turn={"id": "turn-1", "status": "interrupted"})
    peer.close()
    assert _ack(spool, stop)["status"] == "applied"


def test_each_request_is_recorded_and_acked(tmp_path: Path, codex_session, app_server) -> None:
    session, _ = codex_session
    spool = _spool(tmp_path)
    peer = app_server(_adapter(session, spool))
    peer.start()
    ops = (("pause", None), ("resume", "go on"), ("stop", None), ("nudge", "too late"))
    ids = [_enqueue(spool, op, text) for op, text in ops]
    peer.serve()
    peer.close()
    assert peer.methods.count("turn/interrupt") == 2
    assert [(ack["status"], ack["detail"]) for ack in map(partial(_ack, spool), ids)] == [
        ("applied", ""),
        ("rejected", "session ended"),
        ("applied", ""),
        ("rejected", "session ended"),
    ]
    session.finish(0)
    assert sorted(_steer_records(tmp_path), key=lambda record: record["op"]) == [
        {"actor": "ops", "op": "nudge", "text": "too late", "status": "rejected"},
        {"actor": "ops", "op": "pause", "text": None, "status": "applied"},
        {"actor": "ops", "op": "resume", "text": "go on", "status": "rejected"},
        {"actor": "ops", "op": "stop", "text": None, "status": "applied"},
    ]


def _settled(peer: Peer, spool: Path, request_id: str) -> dict:
    while (ack := _ack(spool, request_id)) is None:
        peer.still_reading()
    return ack


def _poll_a_while(peer: Peer, seconds: float = 0.3) -> None:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        peer.still_reading()


def _paused(peer: Peer, spool: Path) -> str:
    peer.start()
    pause = _enqueue(spool, "pause")
    interrupt = peer.expect("turn/interrupt")
    assert interrupt["params"] == {"threadId": "thread-1", "turnId": "turn-1"}
    peer.send(id=interrupt["id"], result={})
    peer.notify("turn/completed", turn={"id": "turn-1", "status": "interrupted"})
    peer.still_reading()
    return pause


def test_pause_interrupts_the_turn_and_holds_the_run_open(tmp_path: Path, codex_session, app_server) -> None:
    session, _ = codex_session
    spool = _spool(tmp_path)
    budget = job_run.Budget(600)
    peer = app_server(_adapter(session, spool, budget=budget))
    pause = _paused(peer, spool)
    assert _ack(spool, pause)["status"] == "applied"
    assert budget.paused and session.summary.paused
    assert peer.methods[-1] == "turn/interrupt"


def test_pause_resends_the_interrupt_on_the_turns_next_notification_after_no_active_turn(
    tmp_path: Path, codex_session, app_server,
) -> None:
    session, _ = codex_session
    spool = _spool(tmp_path)
    peer = app_server(_adapter(session, spool))
    peer.start()
    _enqueue(spool, "pause")
    interrupt = peer.expect("turn/interrupt")
    peer.send(id=interrupt["id"], error={"code": -32600, "message": "no active turn to interrupt"})
    peer.still_reading()
    peer.notify("turn/started", turn={"id": "turn-1", "status": "inProgress"})
    again = peer.expect("turn/interrupt")
    assert again["params"] == interrupt["params"] == {"threadId": "thread-1", "turnId": "turn-1"}
    peer.send(id=again["id"], result={})
    peer.notify("turn/completed", turn={"id": "turn-1", "status": "interrupted"})
    peer.still_reading()
    assert peer.methods.count("turn/interrupt") == 2


def test_pause_interrupts_a_turn_whose_start_was_in_flight(tmp_path: Path, codex_session, app_server) -> None:
    session, _ = codex_session
    spool = _spool(tmp_path)
    adapter = _adapter(session, spool)
    peer = app_server(adapter)
    for method in ("initialize", "thread/start"):
        peer.send(id=peer.expect(method)["id"], result=REPLIES[method])
        if method == "initialize":
            peer.expect("initialized")
    start = peer.expect("turn/start")
    budget = adapter.budget
    pause = _enqueue(spool, "pause")
    while not budget.paused:
        peer.still_reading()
    assert _ack(spool, pause) is None
    peer.send(id=start["id"], result=REPLIES["turn/start"])
    interrupt = peer.expect("turn/interrupt")
    assert interrupt["params"] == {"threadId": "thread-1", "turnId": "turn-1"}
    peer.send(id=interrupt["id"], result={})
    assert _settled(peer, spool, pause)["status"] == "applied"


def test_a_nudge_while_paused_runs_an_interactive_turn_and_resume_continues_to_the_end(
    tmp_path: Path, codex_session, app_server,
) -> None:
    session, _ = codex_session
    spool = _spool(tmp_path)
    budget = job_run.Budget(600)
    peer = app_server(_adapter(session, spool, budget=budget))
    _paused(peer, spool)
    nudge = _enqueue(spool, "nudge", "what is blocking you?")
    start = peer.expect("turn/start")
    assert start["params"] == {"threadId": "thread-1", "input": _input("what is blocking you?")}
    peer.send(id=start["id"], result={"turn": {"id": "turn-2"}})
    peer.notify("turn/completed", turn={"id": "turn-2", "status": "completed"})
    peer.still_reading()
    assert _ack(spool, nudge)["status"] == "applied"
    assert budget.paused and session.summary.paused
    resume = _enqueue(spool, "resume")
    restart = peer.expect("turn/start")
    assert restart["params"] == {"threadId": "thread-1", "input": _input(continuation(None))}
    assert not budget.paused and not session.summary.paused
    peer.send(id=restart["id"], result={"turn": {"id": "turn-3"}})
    peer.notify("turn/completed", turn={"id": "turn-3", "status": "completed"})
    assert peer.receive() is None
    assert _ack(spool, resume)["status"] == "applied"


def test_a_resume_while_not_paused_is_rejected(tmp_path: Path, codex_session, app_server) -> None:
    session, _ = codex_session
    spool = _spool(tmp_path)
    budget = job_run.Budget(600)
    peer = app_server(_adapter(session, spool, budget=budget))
    peer.start()
    ack = _settled(peer, spool, _enqueue(spool, "resume", "go on"))
    assert (ack["status"], ack["detail"]) == ("rejected", "not paused")
    assert peer.methods.count("turn/start") == 1
    assert not budget.paused and not session.summary.paused


def test_pause_then_resume_through_the_app_server_exits_zero(tmp_path: Path, codex_session) -> None:
    session, _ = codex_session
    budget = job_run.Budget(600)
    code, adapter, sent, acks = _steered(tmp_path, session, "pause", budget=budget)
    assert code == 0
    assert [frame["method"] for frame in sent] == [
        "initialize", "initialized", "thread/start", "turn/start", "turn/interrupt", "turn/start",
    ]
    assert [ack["status"] for ack in acks] == ["applied", "applied"]
    assert adapter.active_turn is None
    assert not budget.paused and not session.summary.paused
    session.finish(0)
    assert _steer_records(tmp_path) == [
        {"actor": "ops", "op": "pause", "text": None, "status": "applied"},
        {"actor": "ops", "op": "resume", "text": "then add the tests", "status": "applied"},
    ]


def test_a_nudge_sent_while_paused_waits_out_the_interrupted_turn_even_after_a_resume(
    tmp_path: Path, codex_session, app_server,
) -> None:
    session, _ = codex_session
    spool = _spool(tmp_path)
    adapter = _adapter(session, spool)
    peer = app_server(adapter)
    peer.start()
    _enqueue(spool, "pause")
    interrupt = peer.expect("turn/interrupt")
    peer.send(id=interrupt["id"], result={})
    nudge = _enqueue(spool, "nudge", "what is blocking you?")
    resume = _enqueue(spool, "resume")
    while adapter.paused:
        peer.still_reading()
    peer.still_reading()
    peer.notify("turn/completed", turn={"id": "turn-1", "status": "interrupted"})
    start = peer.expect("turn/start")
    assert start["params"]["input"] == _input("what is blocking you?")
    peer.send(id=start["id"], result={"turn": {"id": "turn-2"}})
    peer.notify("turn/completed", turn={"id": "turn-2", "status": "completed"})
    restart = peer.expect("turn/start")
    assert restart["params"]["input"] == _input(continuation(None))
    peer.send(id=restart["id"], result={"turn": {"id": "turn-3"}})
    peer.notify("turn/completed", turn={"id": "turn-3", "status": "completed"})
    assert peer.receive() is None
    peer.close()
    assert [_ack(spool, request_id)["status"] for request_id in (nudge, resume)] == ["applied", "applied"]


def test_a_resume_before_the_thread_starts_delivers_its_text_after_the_brief(
    tmp_path: Path, codex_session, app_server,
) -> None:
    session, _ = codex_session
    spool = _spool(tmp_path)
    adapter = _adapter(session, spool)
    peer = app_server(adapter)
    initialize = peer.expect("initialize")
    _settled(peer, spool, _enqueue(spool, "pause"))
    resume = _enqueue(spool, "resume", "please fix failing tests first")
    while adapter.paused:
        peer.still_reading()
    peer.send(id=initialize["id"], result={})
    peer.expect("initialized")
    peer.send(id=peer.expect("thread/start")["id"], result=REPLIES["thread/start"])
    start = peer.expect("turn/start")
    assert start["params"]["input"] == _input("brief")
    peer.send(id=start["id"], result=REPLIES["turn/start"])
    peer.notify("turn/completed", turn={"id": "turn-1", "status": "completed"})
    restart = peer.expect("turn/start")
    assert restart["params"]["input"] == _input(continuation("please fix failing tests first"))
    peer.send(id=restart["id"], result={"turn": {"id": "turn-2"}})
    peer.notify("turn/completed", turn={"id": "turn-2", "status": "completed"})
    assert peer.receive() is None
    peer.close()
    assert _ack(spool, resume)["status"] == "applied"


def test_a_brief_waits_for_a_resume_when_paused_before_the_thread_starts(
    tmp_path: Path, codex_session, app_server,
) -> None:
    session, _ = codex_session
    spool = _spool(tmp_path)
    peer = app_server(_adapter(session, spool))
    initialize = peer.expect("initialize")
    _settled(peer, spool, _enqueue(spool, "pause"))
    peer.send(id=initialize["id"], result={})
    peer.expect("initialized")
    peer.send(id=peer.expect("thread/start")["id"], result=REPLIES["thread/start"])
    peer.still_reading()
    _enqueue(spool, "resume", "go on")
    assert peer.expect("turn/start")["params"]["input"] == _input("brief")


def test_a_failed_pause_interrupt_is_acked_failed_and_unpauses(tmp_path: Path, codex_session, app_server) -> None:
    session, _ = codex_session
    spool = _spool(tmp_path)
    budget = job_run.Budget(600)
    peer = app_server(_adapter(session, spool, budget=budget))
    peer.start()
    pause = _enqueue(spool, "pause")
    interrupt = peer.expect("turn/interrupt")
    peer.send(id=interrupt["id"], error={"code": -32603, "message": "internal error"})
    ack = _settled(peer, spool, pause)
    assert (ack["status"], ack["detail"]) == ("failed", "internal error")
    assert not budget.paused and not session.summary.paused
    item = {"id": "m", "type": "agentMessage", "text": "still working"}
    peer.notify("item/completed", turnId="turn-1", item=item)
    peer.still_reading()
    again = _enqueue(spool, "pause")
    peer.send(id=peer.expect("turn/interrupt")["id"], result={})
    assert _settled(peer, spool, again)["status"] == "applied"
    assert budget.paused and session.summary.paused


def test_a_pause_is_acked_only_once_its_interrupt_lands(tmp_path: Path, codex_session, app_server) -> None:
    session, _ = codex_session
    spool = _spool(tmp_path)
    budget = job_run.Budget(600)
    peer = app_server(_adapter(session, spool, budget=budget))
    peer.start()
    pause = _enqueue(spool, "pause")
    interrupt = peer.expect("turn/interrupt")
    peer.still_reading()
    assert _ack(spool, pause) is None
    peer.send(id=interrupt["id"], result={})
    assert _settled(peer, spool, pause)["status"] == "applied"


def test_a_failed_resume_start_is_acked_failed_and_keeps_the_run_paused(
    tmp_path: Path, codex_session, app_server,
) -> None:
    session, _ = codex_session
    spool = _spool(tmp_path)
    budget = job_run.Budget(600)
    peer = app_server(_adapter(session, spool, budget=budget))
    _paused(peer, spool)
    resume = _enqueue(spool, "resume")
    start = peer.expect("turn/start")
    peer.send(id=start["id"], error={"code": -32000, "message": "temporarily unavailable"})
    ack = _settled(peer, spool, resume)
    assert (ack["status"], ack["detail"]) == ("failed", "temporarily unavailable")
    assert budget.paused and session.summary.paused
    retry = _enqueue(spool, "resume")
    restart = peer.expect("turn/start")
    peer.send(id=restart["id"], result={"turn": {"id": "turn-2"}})
    peer.notify("turn/completed", turn={"id": "turn-2", "status": "completed"})
    assert peer.receive() is None
    peer.close()
    assert _ack(spool, retry)["status"] == "applied"


def test_a_resume_queued_behind_a_failed_pause_is_rejected_and_the_pause_fails(
    tmp_path: Path, codex_session, app_server,
) -> None:
    session, _ = codex_session
    spool = _spool(tmp_path)
    budget = job_run.Budget(600)
    peer = app_server(_adapter(session, spool, budget=budget))
    peer.start()
    pause = _enqueue(spool, "pause")
    interrupt = peer.expect("turn/interrupt")
    resume = _enqueue(spool, "resume")
    _poll_a_while(peer)
    assert _ack(spool, resume) is None and budget.paused
    peer.send(id=interrupt["id"], error={"code": -32603, "message": "internal error"})
    ack = _settled(peer, spool, pause)
    assert (ack["status"], ack["detail"]) == ("failed", "internal error")
    ack = _settled(peer, spool, resume)
    assert (ack["status"], ack["detail"]) == ("rejected", "not paused")
    assert not budget.paused and not session.summary.paused
    assert peer.methods.count("turn/start") == 1


def test_a_resume_queued_behind_a_raced_pause_waits_for_the_resent_interrupt(
    tmp_path: Path, codex_session, app_server,
) -> None:
    session, _ = codex_session
    spool = _spool(tmp_path)
    budget = job_run.Budget(600)
    peer = app_server(_adapter(session, spool, budget=budget))
    peer.start()
    pause = _enqueue(spool, "pause")
    interrupt = peer.expect("turn/interrupt")
    resume = _enqueue(spool, "resume")
    _poll_a_while(peer)
    peer.send(id=interrupt["id"], error={"code": -32600, "message": "no active turn to interrupt"})
    peer.notify("item/completed", turnId="turn-1", item={"id": "m", "type": "agentMessage", "text": "working"})
    again = peer.expect("turn/interrupt")
    assert again["params"] == {"threadId": "thread-1", "turnId": "turn-1"}
    assert _ack(spool, pause) is None and _ack(spool, resume) is None and budget.paused
    peer.send(id=again["id"], result={})
    peer.notify("turn/completed", turn={"id": "turn-1", "status": "interrupted"})
    restart = peer.expect("turn/start")
    assert restart["params"]["input"] == _input(continuation(None))
    assert _ack(spool, pause)["status"] == "applied"
    peer.send(id=restart["id"], result={"turn": {"id": "turn-2"}})
    assert _settled(peer, spool, resume)["status"] == "applied"
    assert not budget.paused


def test_a_pause_queued_behind_a_waiting_resume_interrupts_the_continuation(
    tmp_path: Path, codex_session, app_server,
) -> None:
    session, _ = codex_session
    spool = _spool(tmp_path)
    budget = job_run.Budget(600)
    peer = app_server(_adapter(session, spool, budget=budget))
    _paused(peer, spool)
    _enqueue(spool, "nudge", "what is blocking you?")
    start = peer.expect("turn/start")
    peer.send(id=start["id"], result={"turn": {"id": "turn-2"}})
    resume = _enqueue(spool, "resume")
    pause = _enqueue(spool, "pause")
    _poll_a_while(peer)
    assert _ack(spool, resume) is None and _ack(spool, pause) is None
    peer.notify("turn/completed", turn={"id": "turn-2", "status": "completed"})
    restart = peer.expect("turn/start")
    assert restart["params"]["input"] == _input(continuation(None))
    assert not budget.paused
    peer.send(id=restart["id"], result={"turn": {"id": "turn-3"}})
    interrupt = peer.expect("turn/interrupt")
    assert interrupt["params"] == {"threadId": "thread-1", "turnId": "turn-3"}
    assert _ack(spool, resume)["status"] == "applied" and _ack(spool, pause) is None
    peer.send(id=interrupt["id"], result={})
    assert _settled(peer, spool, pause)["status"] == "applied"
    assert budget.paused and session.summary.paused


def test_a_nudge_queued_behind_a_failed_pause_steers_and_the_run_ends(
    tmp_path: Path, codex_session, app_server,
) -> None:
    session, _ = codex_session
    spool = _spool(tmp_path)
    adapter = _adapter(session, spool)
    peer = app_server(adapter)
    peer.start()
    pause = _enqueue(spool, "pause")
    interrupt = peer.expect("turn/interrupt")
    nudge = _enqueue(spool, "nudge", "add the tests")
    _poll_a_while(peer)
    peer.send(id=interrupt["id"], error={"code": -32603, "message": "internal error"})
    steer = peer.expect("turn/steer")
    assert steer["params"]["expectedTurnId"] == "turn-1"
    peer.send(id=steer["id"], result={})
    peer.notify("turn/completed", turn={"id": "turn-1", "status": "completed"})
    assert peer.receive() is None
    peer.close()
    assert [_ack(spool, request_id)["status"] for request_id in (pause, nudge)] == ["failed", "applied"]
    assert adapter.failure is None and not adapter.paused


@pytest.mark.parametrize("how", ["turn", "thread", "exit"])
def test_a_failed_turn_or_thread_or_early_exit_marks_the_run_failed(
    tmp_path: Path, codex_session, app_server, how: str,
) -> None:
    session, _ = codex_session
    adapter = _adapter(session, _spool(tmp_path))
    peer = app_server(adapter)
    peer.send(id=peer.expect("initialize")["id"], result={})
    peer.expect("initialized")
    thread = peer.expect("thread/start")
    if how == "thread":
        peer.send(id=thread["id"], error={"code": -32000, "message": "thread refused"})
    else:
        peer.send(id=thread["id"], result=REPLIES["thread/start"])
        peer.send(id=peer.expect("turn/start")["id"], result=REPLIES["turn/start"])
        if how == "turn":
            failed = {"id": "turn-1", "status": "failed", "error": {"message": "provider unavailable"}}
            peer.notify("turn/completed", turn=failed)
        else:
            peer.still_reading()
            peer.close()
    if how != "exit":
        assert peer.receive() is None
        peer.close()
    assert adapter.failure == {"turn": "provider unavailable", "thread": "thread refused",
                               "exit": "app-server exited mid-run"}[how]


FAKE_CODEX = r'''
import json
import os
import sys

app_server = "app-server" in sys.argv


def log(**entry):
    with open(os.environ["CODEX_LOG"], "a") as handle:
        handle.write(json.dumps(entry) + "\n")


def send(**frame):
    print(json.dumps(frame), flush=True)


if not app_server:
    log(argv=sys.argv[1:], prompt=sys.stdin.read())
    send(type="item.completed", item={"id": "m", "type": "agent_message", "text": "ORCH-HANDOFF: 7"})
    sys.exit(0)


def reply(method, result):
    frame = json.loads(sys.stdin.readline())
    assert frame["method"] == method, frame
    send(id=frame["id"], result=result)
    return frame


fail = os.environ.get("FAIL")
if fail == "pipe":
    frame = json.loads(sys.stdin.readline())
    os.close(0)
    send(id=frame["id"], result={})
    sys.exit(0)
reply("initialize", {})
assert json.loads(sys.stdin.readline())["method"] == "initialized"
if fail == "thread":
    frame = json.loads(sys.stdin.readline())
    send(id=frame["id"], error={"code": -32000, "message": "thread refused"})
    assert sys.stdin.read() == ""
    sys.exit(0)
reply("thread/start", {"thread": {"id": "t"}})
start = reply("turn/start", {"turn": {"id": "u"}})
log(argv=sys.argv[1:], prompt=start["params"]["input"][0]["text"])
item = {"id": "m", "type": "agentMessage", "text": "ORCH-HANDOFF: 7"}
send(method="item/completed", params={"threadId": "t", "turnId": "u", "item": item})
turn = {"id": "u", "status": "completed"}
if fail == "turn":
    turn = {"id": "u", "status": "failed", "error": {"message": "provider unavailable"}}
send(method="turn/completed", params={"threadId": "t", "turn": turn})
assert sys.stdin.read() == ""
'''


def _cli_run(
    tmp_path: Path, spool_state: str, options: list[str], brief: str = "the brief", **extra: str,
) -> subprocess.CompletedProcess:
    queue = SQLiteJobQueue(tmp_path / "orch.db", clock=time.time)
    queue.enqueue(
        JobRequest(repo="acme/widgets", ticket_id="12", action="review", recipient="codex",
                   source_comment_id="1", timeout_seconds=60),
        dedupe_key="codex-steer",
    )
    job = pool_claim(queue, "codex")
    codex = tmp_path / "bin" / "codex"
    codex.parent.mkdir()
    codex.write_text(f"#!{sys.executable}\n{FAKE_CODEX}")
    codex.chmod(0o755)
    env = {k: v for k, v in os.environ.items() if k not in ("ORCH_DB", "ORCH_TELEMETRY", steer_control.SPOOL_ENV)}
    env.update(ORCH_JOB_STATE_DIR=str(tmp_path / "state"), CODEX_LOG=str(tmp_path / "codex.jsonl"), **extra)
    if spool_state == "set":
        env[steer_control.SPOOL_ENV] = str(_spool(tmp_path))
    return subprocess.run(
        [sys.executable, str(REPO / "bin" / "orch"), "job", "run", "codex-bot", job.id,
         "--machines", str(LOCAL_BOX_MACHINES), "--db", str(tmp_path / "orch.db"), "--interval", "0.2",
         "--", str(codex), "exec", *options, "-"],
        input=brief, env=env, capture_output=True, text=True, timeout=60, check=False,
    )


OVERSIZE = "A" * (1024 * 1024 + 1) + "END"


@pytest.mark.parametrize(
    "spool_state,options,brief,runs,steer_log",
    [
        ("unset", [], "the brief", ["exec", "--json"], []),
        ("set", [], "the brief", ["-c", 'model_reasoning_summary="auto"', "app-server", "--listen", "stdio://"], []),
        ("set", ["--add-dir", "/data"], "the brief", ["exec", "--json"],
         ["steer: off (--add-dir has no app-server form)"]),
        ("unset", [], OVERSIZE, ["exec", "--json"], []),
        ("set", [], OVERSIZE, ["exec", "--json"], ["steer: off (the brief on stdin is over 1048576 bytes)"]),
    ],
    ids=["unset", "set", "refused", "oversize-unset", "oversize-set"],
)
def test_cli_job_run_steers_a_codex_job_only_with_a_spool_and_an_option_launch_keeps(
    tmp_path: Path, spool_state: str, options: list[str], brief: str, runs: list[str], steer_log: list[str],
) -> None:
    done = _cli_run(tmp_path, spool_state, options, brief)
    assert done.returncode == 0, done.stderr
    [ran] = [entry for line in (tmp_path / "codex.jsonl").read_text().splitlines()
             if (entry := json.loads(line))["argv"] != ["--version"]]
    assert ran["argv"][: len(runs)] == runs
    assert ran["prompt"] == brief
    assert done.stdout.splitlines()[-1] == "ORCH-HANDOFF: 7"
    assert [line.removeprefix("orch job run: ") for line in done.stderr.splitlines() if "steer" in line] == steer_log


@pytest.mark.parametrize("fail", ["turn", "thread", "pipe"])
def test_cli_job_run_fails_a_steered_codex_job_whose_turn_or_thread_or_pipe_failed(tmp_path: Path, fail: str) -> None:
    done = _cli_run(tmp_path, "set", [], FAIL=fail)
    assert done.returncode == 1, done.stderr


class _BlockingSession:
    def __init__(self, release: threading.Event) -> None:
        self._release = release
        self.lines: list[bytes] = []

    def consume(self, stream) -> None:
        self._release.wait()
        while line := stream.readline():
            self.lines.append(line)

    def record_steer(self, *_args) -> None:
        pass

    def set_paused(self, _paused: bool) -> None:
        pass


def test_stop_acks_while_telemetry_consumer_is_stalled_and_stdin_fills(tmp_path: Path, app_server) -> None:
    release = threading.Event()
    stop_flood = threading.Event()
    session = _BlockingSession(release)
    spool = _spool(tmp_path)
    peer = app_server(_adapter(session, spool, poll_seconds=0.05))
    peer.start()
    payload = "x" * 4096

    def flood() -> None:
        fd = peer._out.fileno()
        for i in range(256):
            while not stop_flood.is_set() and not select.select([], [fd], [], 0.05)[1]:
                pass
            if stop_flood.is_set():
                return
            peer.notify(
                "item/completed",
                item={"id": f"flood-{i}", "type": "agentMessage", "text": payload},
            )

    flooder = threading.Thread(target=flood, daemon=True)
    flooder.start()
    try:
        time.sleep(0.2)
        nudges = [_enqueue(spool, "nudge", "\U0001f600" * 4000) for _ in range(3)]
        time.sleep(0.2)
        stop = _enqueue(spool, "stop")
        deadline = time.monotonic() + 3.0
        while _ack(spool, stop) is None:
            assert time.monotonic() < deadline, "stop was not acked while telemetry consumer was stalled"
            time.sleep(0.02)
        assert _ack(spool, stop)["status"] == "applied"
    finally:
        stop_flood.set()
        release.set()
        flooder.join(5)
        peer.close()
    assert all(_ack(spool, nudge) is not None for nudge in nudges)


def test_slow_telemetry_consumer_receives_all_events_without_loss(tmp_path: Path, app_server) -> None:
    release = threading.Event()
    session = _BlockingSession(release)
    spool = _spool(tmp_path)
    adapter = _adapter(session, spool, poll_seconds=0.05)
    peer = app_server(adapter)
    peer.start()
    payload = "y" * 4096

    def emit_and_finish() -> None:
        for i in range(128):
            peer.notify(
                "item/completed",
                item={"id": f"msg-{i}", "type": "agentMessage", "text": payload},
            )
        peer.notify("turn/completed", turn={"id": "turn-1", "status": "completed"})

    sender = threading.Thread(target=emit_and_finish, daemon=True)
    sender.start()
    try:
        time.sleep(0.3)
        release.set()
        assert peer.receive(timeout=5.0) is None
    finally:
        release.set()
        sender.join(5)
        peer.close()
    assert adapter.failure is None
    events = [json.loads(line) for line in session.lines]
    items = [event for event in events if event["type"] == "item.completed"]
    assert len(items) == 128
    assert events[-1]["type"] == "turn.completed"


class _TrickleSession:
    def __init__(self, release: threading.Event) -> None:
        self._release = release

    def consume(self, stream) -> None:
        while stream.read(1024):
            if not self._release.is_set():
                time.sleep(0.01)

    def record_steer(self, *_args) -> None:
        pass

    def set_paused(self, _paused: bool) -> None:
        pass


def test_stop_is_not_starved_by_a_slow_trickle_telemetry_consumer(tmp_path: Path, app_server) -> None:
    release = threading.Event()
    stop_flood = threading.Event()
    session = _TrickleSession(release)
    spool = _spool(tmp_path)
    peer = app_server(_adapter(session, spool, poll_seconds=0.1))
    peer.start()
    payload = "z" * 4096

    def flood() -> None:
        fd = peer._out.fileno()
        for i in range(256):
            while not stop_flood.is_set() and not select.select([], [fd], [], 0.05)[1]:
                pass
            if stop_flood.is_set():
                return
            peer.notify(
                "item/completed",
                item={"id": f"trickle-{i}", "type": "agentMessage", "text": payload},
            )

    flooder = threading.Thread(target=flood, daemon=True)
    flooder.start()
    try:
        time.sleep(0.2)
        stop = _enqueue(spool, "stop")
        deadline = time.monotonic() + 3.0
        while _ack(spool, stop) is None:
            assert time.monotonic() < deadline, "stop was starved by slow trickle consumer"
            time.sleep(0.02)
        assert _ack(spool, stop)["status"] == "applied"
    finally:
        stop_flood.set()
        release.set()
        flooder.join(5)
        peer.close()
