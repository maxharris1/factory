from __future__ import annotations

import ast
import inspect
import json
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
PRELUDE = """
import sys
src = open(sys.argv[1], encoding="utf-8").read()
ns = {"__name__": "cursor_usage"}
exec(compile(src, "cursor_usage.py", "exec"), ns)
raise SystemExit(ns["run"](sys.argv[2]))
"""

FAKE_CURSOR_AGENT = r'''
import json
import os
import sys

help_text, usage = os.environ["FAKE_HELP"], os.environ["FAKE_USAGE"]
if sys.argv[1:] == ["--help"]:
    print(help_text)
elif sys.argv[1:] == ["usage", "--output-format", "json"] and usage != "fail":
    print(usage)
else:
    sys.exit(2)
'''


class Server:
    def __init__(self, status: int, body: bytes = b"", location: str = "") -> None:
        self.requests: list[tuple[str, str | None]] = []
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                self.rfile.read(int(self.headers.get("Content-Length", 0)))
                owner.requests.append((self.path, self.headers.get("Authorization")))
                self.send_response(status)
                if location:
                    self.send_header("Location", location)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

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
        server.httpd.shutdown()
        server.httpd.server_close()


def read(tmp_path: Path, url: str, *, help_text: str = "", usage: str = "fail",
         login: bool = True, cli: bool = True) -> dict:
    home, config, folder = tmp_path / "home", tmp_path / "config", tmp_path / "bin"
    for path in (home, config / "cursor", folder):
        path.mkdir(parents=True)
    if login:
        (config / "cursor" / "auth.json").write_text(json.dumps({"accessToken": TOKEN}), encoding="utf-8")
    if cli:
        (folder / "cursor-agent").write_text(f"#!{sys.executable}\n{FAKE_CURSOR_AGENT}", encoding="utf-8")
        (folder / "cursor-agent").chmod(0o755)
    env = {"HOME": str(home), "XDG_CONFIG_HOME": str(config), "PATH": str(folder),
           "FAKE_HELP": help_text, "FAKE_USAGE": usage}
    run = subprocess.run([sys.executable, "-I", "-S", "-c", PRELUDE, str(MODULE), url], capture_output=True,
                         env=env, cwd=tmp_path, timeout=30)
    assert run.returncode == 0, run.stderr
    lines = run.stdout.decode().splitlines()
    assert len(lines) == 1 and run.stdout.endswith(b"\n"), run.stdout
    return json.loads(lines[0])


def test_a_cli_with_a_usage_command_answers_without_the_token(tmp_path: Path, serve) -> None:
    server = serve(200, json.dumps(SERVER_REPLY).encode())
    outcome = read(tmp_path, server.url, help_text="Commands:\n  usage   Show usage", usage=json.dumps(CLI_REPLY))

    assert outcome == {"weekly": {"used": 0.42, "resetsAt": 1796400000.0}, "via": "cli"}
    assert server.requests == []


@pytest.mark.parametrize(("help_text", "usage"), [
    ("Usage: cursor-agent [options]", json.dumps(CLI_REPLY)),
    ("Commands:\n  usage   Show usage", "fail"),
])
def test_without_a_working_usage_command_the_endpoint_answers(tmp_path: Path, serve, help_text: str,
                                                              usage: str) -> None:
    server = serve(200, json.dumps(SERVER_REPLY).encode())
    outcome = read(tmp_path, server.url, help_text=help_text, usage=usage)

    assert outcome == {"weekly": {"used": 0.75, "resetsAt": 1796500000.0}, "via": "unofficial"}
    assert server.requests == [("/usage", f"Bearer {TOKEN}")]


def test_a_redirect_is_refused_and_not_followed(tmp_path: Path, serve) -> None:
    elsewhere = serve(200, json.dumps(SERVER_REPLY).encode())
    server = serve(302, location=elsewhere.url)
    outcome = read(tmp_path, server.url)

    assert outcome == {"weekly": None, "why": "refused"}
    assert len(server.requests) == 1
    assert elsewhere.requests == []


def test_no_cli_and_no_auth_file_is_no_login(tmp_path: Path, serve) -> None:
    server = serve(200, json.dumps(SERVER_REPLY).encode())

    assert read(tmp_path, server.url, login=False, cli=False) == {"weekly": None, "why": "no login"}
    assert server.requests == []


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
