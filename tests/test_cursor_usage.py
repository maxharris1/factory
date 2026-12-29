from __future__ import annotations

import ast
import inspect
import json
import math
import signal
import subprocess
import sys
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from lib import cursor_usage

MODULE = Path(cursor_usage.__file__)
SOURCE = MODULE.read_text(encoding="utf-8")
TOKEN = "test-token-not-a-secret"
CLI_REPLY = {"planUsage": {"totalPercentUsed": 42}, "billingCycleEnd": "1796400000000"}
SERVER_REPLY = {"planUsage": {"totalSpend": 1500, "limit": 2000}, "billingCycleEnd": 1796500000000}
MAX_BYTES = cursor_usage.MAX_BYTES
STALL_SECONDS = 10.0
PRELUDE = """
import json, sys
src = open(sys.argv[1], encoding="utf-8").read()
ns = {"__name__": "cursor_usage"}
exec(compile(src, "cursor_usage.py", "exec"), ns)
ns.update(json.loads(sys.argv[3]))
raise SystemExit(ns["run"](sys.argv[2]))
"""
SIGNALS_MISS_THE_MAIN_THREAD = """
import signal, threading
threading.Thread(target=threading.Event().wait, daemon=True).start()
signal.pthread_sigmask(signal.SIG_BLOCK, (signal.SIGTERM, signal.SIGHUP, signal.SIGINT))
"""

FAKE_CURSOR_AGENT = r"""
import json, os, sys, time

sys.stderr.write(TOKEN + "\n")
help_text, usage = os.environ["FAKE_HELP"], os.environ["FAKE_USAGE"]
if sys.argv[1:] == ["--help"]:
    if help_text == "hang":
        time.sleep(60)
    print(help_text)
elif sys.argv[1:] == ["usage", "--output-format", "json"] and usage != "fail":
    print(usage + " " * int(os.environ["FAKE_PAD"]))
else:
    sys.exit(2)
"""


class Server:
    def __init__(self, status: int = 200, body: bytes = b"", location: str = "", stall: bool = False,
                 drip: bool = False) -> None:
        self.requests: list[tuple[str, str | None]] = []
        self.seen, self.stop = threading.Event(), threading.Event()
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                self.rfile.read(int(self.headers.get("Content-Length", 0)))
                owner.requests.append((self.path, self.headers.get("Authorization")))
                owner.seen.set()
                if stall:
                    owner.stop.wait(STALL_SECONDS)
                self.send_response(status)
                self.send_header("X-Echo", TOKEN)
                if location:
                    self.send_header("Location", location)
                self.send_header("Content-Length", str(1000 if drip else len(body)))
                self.end_headers()
                self.wfile.write(body)
                for byte in (TOKEN * 100).encode()[:1000] if drip else b"":
                    if owner.stop.wait(0.2):
                        break
                    self.wfile.write(bytes([byte]))
                    self.wfile.flush()

            def log_message(self, *args: object) -> None:
                pass

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}/usage"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()


@pytest.fixture
def serve() -> Iterator:
    servers: list[Server] = []

    def start(*args: object, **kwargs: object) -> Server:
        servers.append(Server(*args, **kwargs))
        return servers[-1]

    yield start
    for server in servers:
        server.stop.set()
        server.httpd.shutdown()
        server.httpd.server_close()


def reader(tmp_path: Path, url: str, *, help_text: str = "", usage: str = "fail", pad: int = 0,
           auth: str | None = None, login: bool = True, cli: bool = True,
           overrides: dict | None = None) -> tuple[list[str], dict]:
    home, config, folder = tmp_path / "home", tmp_path / "config", tmp_path / "bin"
    for path in (home, config / "cursor", folder):
        path.mkdir(parents=True)
    if login:
        auth = json.dumps({"accessToken": TOKEN}) if auth is None else auth
        (config / "cursor" / "auth.json").write_text(auth, encoding="utf-8")
    if cli:
        script = FAKE_CURSOR_AGENT.replace("TOKEN", repr(TOKEN), 1)
        (folder / "cursor-agent").write_text(f"#!{sys.executable}\n{script}", encoding="utf-8")
        (folder / "cursor-agent").chmod(0o755)
    env = {"HOME": str(home), "XDG_CONFIG_HOME": str(config), "PATH": str(folder),
           "FAKE_HELP": help_text, "FAKE_USAGE": usage, "FAKE_PAD": str(pad)}
    argv = [sys.executable, "-I", "-S", "-c", PRELUDE, str(MODULE), url, json.dumps(overrides or {})]
    return argv, {"env": env, "cwd": tmp_path, "stdout": subprocess.PIPE, "stderr": subprocess.PIPE}


def one_safe_line(returncode: int, stdout: bytes, stderr: bytes) -> dict:
    assert returncode == 0
    assert stderr == b""
    assert TOKEN.encode() not in stdout
    assert stdout.endswith(b"\n") and stdout.count(b"\n") == 1, stdout
    outcome = json.loads(stdout)
    if outcome["weekly"] is None:
        assert set(outcome) == {"weekly", "why"} and outcome["why"] in cursor_usage.WHY, outcome
    else:
        weekly = outcome["weekly"]
        assert set(outcome) == {"weekly", "via"} and outcome["via"] in ("cli", "unofficial"), outcome
        assert set(weekly) <= {"used", "resetsAt"} and isinstance(weekly["used"], float), outcome
        assert 0 <= weekly["used"] <= 1, outcome
        assert math.isfinite(weekly.get("resetsAt", 0)), outcome
    return outcome


def echoed(reply: dict, pad: int = 0) -> bytes:
    return json.dumps({**reply, "echo": TOKEN, "pad": "x" * pad}).encode()


USAGE_HELP = "Commands:\n  usage   Show usage"
CLI_OUTCOME = {"weekly": {"used": 0.42, "resetsAt": 1796400000.0}, "via": "cli"}
SERVER_OUTCOME = {"weekly": {"used": 0.75, "resetsAt": 1796500000.0}, "via": "unofficial"}
SHORT = {"DEADLINE_SECONDS": 1.0}
CASES = {
    "cli": ({}, {"help_text": USAGE_HELP, "usage": echoed(CLI_REPLY).decode()}, CLI_OUTCOME, False),
    "help without usage": ({}, {"help_text": "Usage: cursor-agent [options]", "usage": echoed(CLI_REPLY).decode()},
                           SERVER_OUTCOME, True),
    "usage exits nonzero": ({}, {"help_text": USAGE_HELP}, SERVER_OUTCOME, True),
    "cli prints too much": ({}, {"help_text": USAGE_HELP, "usage": echoed(CLI_REPLY).decode(), "pad": MAX_BYTES},
                            SERVER_OUTCOME, True),
    "no login": ({}, {"login": False, "cli": False}, {"weekly": None, "why": "no login"}, False),
    "redirect": ({"status": 302}, {}, {"weekly": None, "why": "refused"}, True),
    "server error": ({"status": 500}, {}, {"weekly": None, "why": "failed"}, True),
    "not json": ({"body": f"not json {TOKEN}".encode()}, {}, {"weekly": None, "why": "unexpected reply"}, True),
    "too deep": ({"body": b"[" * 100000 + TOKEN.encode()}, {}, {"weekly": None, "why": "unexpected reply"}, True),
    "no number": ({"body": echoed({})}, {}, {"weekly": None, "why": "no number"}, True),
    "too much output": ({"body": echoed(SERVER_REPLY, MAX_BYTES)}, {}, {"weekly": None, "why": "too much output"},
                        True),
    "stalled server": ({"stall": True}, {"overrides": SHORT}, {"weekly": None, "why": "timed out"}, True),
    "dripping body": ({"drip": True}, {"overrides": {**SHORT, "TIMEOUT_SECONDS": 0.5}},
                      {"weekly": None, "why": "timed out"}, True),
    "hung cli": ({}, {"help_text": "hang", "overrides": SHORT}, {"weekly": None, "why": "timed out"}, False),
    "auth not json": ({}, {"auth": f"{{{TOKEN}"}, {"weekly": None, "why": "failed"}, False),
    "token breaks the header": ({}, {"auth": json.dumps({"accessToken": f"{TOKEN}\nX: y"})},
                                {"weekly": None, "why": "failed"}, False),
    "internal error": ({}, {"overrides": {"read_usage": None}}, {"weekly": None, "why": "failed"}, False),
}


@pytest.mark.parametrize(("server_options", "options", "expected", "reaches"), CASES.values(), ids=CASES)
def test_every_outcome_prints_one_safe_line(tmp_path: Path, serve, server_options: dict, options: dict,
                                            expected: dict, reaches: bool) -> None:
    elsewhere = serve(body=echoed(SERVER_REPLY))
    server = serve(**{"body": echoed(SERVER_REPLY), "location": elsewhere.url, **server_options})
    argv, kwargs = reader(tmp_path, server.url, **options)
    limit = 3.0 if "overrides" in options and "DEADLINE_SECONDS" in options["overrides"] else 20.0
    run = subprocess.run(argv, timeout=limit, **kwargs)

    assert one_safe_line(run.returncode, run.stdout, run.stderr) == expected
    assert server.requests == ([("/usage", f"Bearer {TOKEN}")] if reaches else [])
    assert elsewhere.requests == []


@pytest.mark.parametrize("signum", [signal.SIGTERM, signal.SIGHUP], ids=["SIGTERM", "SIGHUP"])
def test_a_signal_still_prints_one_line(tmp_path: Path, serve, signum: int) -> None:
    server = serve(body=echoed(SERVER_REPLY), stall=True)
    argv, kwargs = reader(tmp_path, server.url, cli=False)
    child = subprocess.Popen(argv, **kwargs)
    try:
        assert server.seen.wait(10)
        child.send_signal(signum)
        stdout, stderr = child.communicate(timeout=5)
    finally:
        child.kill()

    assert one_safe_line(child.returncode, stdout, stderr) == {"weekly": None, "why": "failed"}
    assert server.requests == [("/usage", f"Bearer {TOKEN}")]


@pytest.mark.parametrize("signum", [signal.SIGTERM, signal.SIGHUP, signal.SIGINT], ids=["SIGTERM", "SIGHUP", "SIGINT"])
def test_a_signal_that_does_not_interrupt_the_wait_still_stops_the_reader(tmp_path: Path, serve, signum: int) -> None:
    server = serve(body=echoed(SERVER_REPLY), stall=True)
    argv, kwargs = reader(tmp_path, server.url, cli=False, overrides={"TIMEOUT_SECONDS": STALL_SECONDS * 2})
    argv[argv.index(PRELUDE)] = SIGNALS_MISS_THE_MAIN_THREAD + PRELUDE
    child = subprocess.Popen(argv, **kwargs)
    try:
        assert server.seen.wait(10)
        child.send_signal(signum)
        stdout, stderr = child.communicate(timeout=STALL_SECONDS / 2)
    finally:
        child.kill()

    assert one_safe_line(child.returncode, stdout, stderr) == {"weekly": None, "why": "failed"}


@pytest.mark.parametrize("signum", [signal.SIGTERM, signal.SIGHUP, signal.SIGINT], ids=["SIGTERM", "SIGHUP", "SIGINT"])
def test_a_signal_while_the_source_loads_still_prints_one_line(tmp_path: Path, signum: int) -> None:
    env = {"HOME": str(tmp_path), "XDG_CONFIG_HOME": str(tmp_path), "PATH": str(tmp_path)}
    argv = [sys.executable, "-I", "-S", "-X", "importtime", "-c", SOURCE]
    child = subprocess.Popen(argv, env=env, cwd=tmp_path, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    try:
        for line in child.stderr:
            if line.rstrip().endswith(b"| json"):
                break
        child.send_signal(signal.SIGSTOP)
        child.send_signal(signum)
        child.send_signal(signal.SIGCONT)
        stdout, _ = child.communicate(timeout=10)
    finally:
        child.kill()

    assert (child.returncode, stdout) == (0, json.dumps({"weekly": None, "why": "failed"}).encode() + b"\n")


LAUNCH_WITH_A_PENDING_SIGNAL = """
import os, signal, sys
signal.pthread_sigmask(signal.SIG_BLOCK, (signal.SIGTERM, signal.SIGHUP, signal.SIGINT))
os.kill(os.getpid(), int(sys.argv[1]))
os.execv(sys.executable, [sys.executable, "-I", "-S", "-c", sys.argv[2]])
"""


@pytest.mark.parametrize("signum", [signal.SIGTERM, signal.SIGHUP, signal.SIGINT], ids=["SIGTERM", "SIGHUP", "SIGINT"])
def test_a_signal_before_the_first_statement_still_prints_one_line(tmp_path: Path, signum: int) -> None:
    env = {"HOME": str(tmp_path), "XDG_CONFIG_HOME": str(tmp_path), "PATH": str(tmp_path)}
    argv = [sys.executable, "-I", "-S", "-c", LAUNCH_WITH_A_PENDING_SIGNAL, str(int(signum)), SOURCE]
    run = subprocess.run(argv, env=env, cwd=tmp_path, capture_output=True, timeout=10)

    failed = json.dumps({"weekly": None, "why": "failed"}).encode() + b"\n"
    assert (run.returncode, run.stdout, run.stderr) == (0, failed, b"")


def test_the_reader_is_stdlib_only() -> None:
    imported = set()
    for node in ast.walk(ast.parse(SOURCE)):
        if isinstance(node, ast.Import):
            imported.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            imported.add((node.module or "").split(".")[0])
    assert imported <= set(sys.stdlib_module_names) | {"__future__"}, imported
    assert not imported & {"lib", "tests", "conftest"}


def test_main_reads_only_the_fixed_endpoint() -> None:
    assert cursor_usage.ENDPOINT == "https://api2.cursor.sh/aiserver.v1.DashboardService/GetCurrentPeriodUsage"
    assert inspect.signature(cursor_usage.main).parameters == {}
    tree = ast.parse(SOURCE)
    [main] = [node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == "main"]
    assert [ast.unparse(statement) for statement in main.body] == ["return run(ENDPOINT)"]
    attributes = {(function.name, node.attr) for function in ast.walk(tree) if isinstance(function, ast.FunctionDef)
                  for node in ast.walk(function) if isinstance(node, ast.Attribute)}
    assert {name for name, attr in attributes if attr in ("environ", "getenv", "argv")} == {"_token"}
    assert ("_token", "argv") not in attributes and ("_token", "getenv") not in attributes
