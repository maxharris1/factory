"""An API-key account's vault key is replaced in everything `orch job run` publishes:
its normalized replay log and its telemetry row, for a box run and a placed one.

The private raw log (events.jsonl) keeps the harness's output as printed.
"""

from __future__ import annotations

import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import pytest

from lib import account_vault, remote
from lib.device_pool import DevicePool
from lib.queue import SQLiteJobQueue
from lib.redact import redact
from lib.telemetry import (
    ASSISTANT_TEXT_BYTES,
    HIDDEN,
    LABEL_LIMIT,
    PREVIEW_BYTES,
    TASK_TEXT_LIMIT,
    Scrubber,
)
from tests.test_job_run import _orch, _queue, _running_job
from tests.test_remote_start import Ssh, config_of, enqueue, machines_file, orch

# Words no shape rule of lib/redact.py matches: only a scrubber that knows the key hides it.
KEY = ".".join(("quartz", "plover", "marsh", "heron"))
SECOND_LINE = ".".join(("walrus", "tundra", "basalt"))
FRAGMENTS = ("quartz", "plover", "marsh", "heron", "walrus", "tundra", "basalt")

# Each text holds the key at its start or across the length its consumer cuts it to.
HARNESS = f"""
import json, os, sys
key = os.environ.get(sys.argv[1], "no-key")
def across(limit):
    return ("word " * (limit // 5 + 1))[: limit - 9] + " " + key + " end"
def say(kind, *content):
    print(json.dumps({{"type": kind, "message": {{"role": kind, "content": list(content)}}}}), flush=True)
def use(ident, name, **args):
    return {{"type": "tool_use", "id": ident, "name": name, "input": args}}
def result(ident, text):
    return {{"type": "tool_result", "tool_use_id": ident, "content": text}}
say("assistant", {{"type": "text", "text": "the key is " + key}})
say("assistant", {{"type": "text", "text": across({ASSISTANT_TEXT_BYTES})}})
say("assistant", use("t1", "Bash", command="env"))
say("user", result("t1", across({PREVIEW_BYTES})))
say("assistant", use("t2", across({LABEL_LIMIT}), path="x"))
say("user", result("t2", key))
say("assistant", use("t3", "TodoWrite", todos=[
    {{"content": across({TASK_TEXT_LIMIT}), "status": "in_progress", "activeForm": key}}]))
print(json.dumps({{"type": "result", "subtype": "success", "result": "done"}}), flush=True)
"""


def _account_machines(tmp_path: Path, harness: str, device: str, devices: str) -> Path:
    machines = tmp_path / "machines.yml"
    machines.write_text(
        "accounts:\n"
        f"  - {{id: {harness}-key, harness: {harness}, auth_mode: api_key, signed_in_on: [{device}]}}\n" + devices,
        encoding="utf-8",
    )
    return machines


def _place(queue: SQLiteJobQueue, job_id: str, harness: str) -> None:
    with queue.connect() as connection:
        connection.execute("UPDATE device_slots SET account = ? WHERE job_id = ?", (f"{harness}-key", job_id))


def _secret_file(home: Path, harness: str, data: bytes) -> None:
    folder = home / ".factory-accounts" / f"{harness}-key"
    folder.mkdir(parents=True)
    (folder / account_vault.SECRET_FILE).write_bytes(data)


def _box_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, harness: str, data: bytes) -> dict[str, str]:
    machines = _account_machines(
        tmp_path, harness, "box",
        "devices:\n  - name: box\n    local: true\n    slot_max: 3\n"
        f"    home: {tmp_path}/homes/{{bot}}\n"
        "    harnesses: {claude: claude-bot, codex: codex-bot}\n",
    )
    queue = _queue(tmp_path)
    job = _running_job(queue, recipient=harness, machines=machines)
    _place(queue, job.id, harness)
    _secret_file(tmp_path / "homes" / f"{harness}-bot", harness, data)
    for name in ("CLAUDE_CONFIG_DIR", "CODEX_HOME"):
        monkeypatch.delenv(name, raising=False)
    proc = _orch(
        "job", "run", f"{harness}-bot", job.id, "--machines", str(machines), "--db", str(tmp_path / "orch.db"),
        "--interval", "0.2", "--", sys.executable, "-c", HARNESS, account_vault.SECRET_ENV_BY_HARNESS[harness],
        env={"HOME": str(tmp_path / "login"), "ORCH_JOB_STATE_DIR": str(tmp_path / "state"), "ORCH_TELEMETRY": "on"},
        stdin=subprocess.DEVNULL,
    )
    return _published(tmp_path, proc)


def _placed_run(tmp_path: Path, data: bytes) -> dict[str, str]:
    devices = machines_file(tmp_path, box_enabled=False).read_text(encoding="utf-8").replace(
        "    ssh_alias: fakepc-{bot}\n", f"    ssh_alias: fakepc-{{bot}}\n    home: {tmp_path}/homes/{{bot}}\n"
    )
    machines = _account_machines(tmp_path, "claude", "pc", devices)
    queue = SQLiteJobQueue(tmp_path / "orch.db", clock=time.time)
    job_id = enqueue(queue, "claude", "1")
    assert DevicePool(queue, config_of(machines)).claim("claude") is not None
    _place(queue, job_id, "claude")
    home = tmp_path / "homes" / "claude-bot"
    _secret_file(home, "claude", data)
    ssh = Ssh(tmp_path)
    proc = orch(
        "job", "run", "claude-bot", job_id, "--db", str(tmp_path / "orch.db"), "--machines", str(machines),
        "--", sys.executable, "-c", HARNESS, "ANTHROPIC_API_KEY",
        env={**ssh.env(), "FAKE_SSH_HOME": str(home), "ORCH_JOB_STATE_DIR": str(tmp_path / "state"),
             "ORCH_TELEMETRY": "on"},
    )
    return {**_published(tmp_path, proc), "ssh calls": ssh.log.read_text(encoding="utf-8")}


def _published(tmp_path: Path, proc: subprocess.Popen) -> dict[str, str]:
    stdout, stderr = proc.communicate(timeout=60)
    assert proc.returncode == 0, stderr
    with sqlite3.connect(tmp_path / "orch.db") as connection:
        database = "\n".join(connection.iterdump())
    return {
        "stdout": stdout, "stderr": stderr, "orch.db": database,
        "replay": (tmp_path / "state" / "stream.jsonl").read_text(encoding="utf-8"),
    }


def _shown(seen: dict[str, str]) -> list[tuple[str, str]]:
    return [
        (where, form) for where, text in seen.items()
        for form in (*FRAGMENTS, KEY.encode().hex()) if form in text
    ]


def test_the_sample_key_has_no_shape_the_pattern_rules_know() -> None:
    assert redact(f"{KEY} {SECOND_LINE}") == f"{KEY} {SECOND_LINE}"


@pytest.mark.parametrize("harness", ["claude", "codex"])
@pytest.mark.parametrize(
    "data",
    [
        pytest.param(KEY.encode(), id="bare"),
        pytest.param(f"  {KEY}\r\n".encode(), id="padded"),
        pytest.param(f"{KEY}\n{SECOND_LINE}\n".encode(), id="two-lines"),
    ],
)
def test_a_box_run_publishes_no_part_of_its_accounts_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, harness: str, data: bytes
) -> None:
    seen = _box_run(tmp_path, monkeypatch, harness, data)
    assert KEY in (tmp_path / "state" / "events.jsonl").read_text(encoding="utf-8")
    assert _shown(seen) == []
    if harness == "claude":
        assert HIDDEN in seen["replay"] and HIDDEN in seen["orch.db"]


def test_a_box_run_whose_key_file_is_not_text_starts_without_a_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen = _box_run(tmp_path, monkeypatch, "claude", b"\xff\xfe" + KEY.encode())
    assert "the key is no-key" in seen["replay"]
    assert _shown(seen) == []


@pytest.mark.parametrize("end", ["\n", ""])
def test_a_placed_run_publishes_no_part_of_its_accounts_key(tmp_path: Path, end: str) -> None:
    seen = _placed_run(tmp_path, f"{KEY}{end}".encode())
    raw = (tmp_path / "state" / "events.jsonl").read_text(encoding="utf-8")
    assert KEY in raw
    assert KEY.encode().hex() not in raw
    assert _shown(seen) == []
    assert f"the key is {HIDDEN}" in seen["replay"], "the scrubber learned the device's environment"
    assert list((tmp_path / "remote").rglob(remote.ENV_FILE)) == []


@pytest.mark.parametrize("name", sorted({*account_vault.SECRET_ENV_BY_HARNESS.values()}))
def test_the_scrubber_treats_every_vault_variable_as_secret(name: str) -> None:
    assert Scrubber({name: KEY})(f"key {KEY}") == f"key {HIDDEN}"
