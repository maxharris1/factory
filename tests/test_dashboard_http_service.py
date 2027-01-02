import fcntl
import hashlib
import http.client
import importlib.util
import json
import os
import socket
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SERVICE = ROOT / "deploy" / "dashboard-http-service.sh"
HTTP_UNIT = "factory-dashboard-http.service"
STATIC_UNIT = "factory-dashboard.service"

FAKE_SYSTEMCTL = """#!/usr/bin/env bash
dir="$(dirname "$0")"
printf '%s\\n' "$*" >>"$dir/calls.log"
verb="$1" now=""
shift
if [[ "${1:-}" == --now ]]; then
    now=1
    shift
fi
unit="${1:-}"
if [[ "$verb" == show ]]; then
    unit="${!#}"
fi
once="$dir/fail-once.$verb${unit:+.$unit}"
if [[ -f "$dir/fail.$verb${unit:+.$unit}" || -f "$once" ]]; then
    rm -f "$once"
    echo "Interactive authentication required." >&2
    exit 1
fi
# As systemd: a unit it has no file for is "not-found", and it cannot be disabled or enabled.
known() {
    [[ -e "$dir/enabled.$unit" || -e "$dir/active.$unit" || -e "${DASHBOARD_UNIT_DIR:-$dir}/$unit" ]]
}
start() {
    echo active >"$dir/active.$unit"
    case "$unit" in
        factory-dashboard-http.service) other=factory-dashboard.service ;;
        factory-dashboard.service) other=factory-dashboard-http.service ;;
        *) return ;;
    esac
    if [[ "$(cat "$dir/active.$other" 2>/dev/null)" == active ]]; then
        echo inactive >"$dir/active.$other"
    fi
}
case "$verb" in
    show)
        if [[ -f "$dir/replacement" ]]; then
            mv "$dir/replacement" "$DASHBOARD_LIB_DIR/factory-dashboard-http.py"
        fi
        cat "$dir/show.$unit"
        ;;
    daemon-reload) ;;
    is-active)
        if [[ -f "$dir/replacement.is-active" ]]; then
            mv "$dir/replacement.is-active" "$DASHBOARD_LIB_DIR/factory-dashboard-http.py"
        fi
        state="$(cat "$dir/active.$unit" 2>/dev/null || echo inactive)"
        echo "$state"
        [[ "$state" == active ]]
        ;;
    is-enabled)
        if ! known; then
            echo not-found
            exit 4
        fi
        state="$(cat "$dir/enabled.$unit" 2>/dev/null || echo disabled)"
        echo "$state"
        [[ "$state" == enabled ]]
        ;;
    enable | disable)
        if ! known; then
            echo "Failed to $verb unit: Unit file $unit does not exist." >&2
            exit 1
        fi
        ;;&
    enable)
        echo enabled >"$dir/enabled.$unit"
        [[ -z "$now" ]] || start
        ;;
    disable)
        echo disabled >"$dir/enabled.$unit"
        [[ -z "$now" ]] || echo inactive >"$dir/active.$unit"
        ;;
    stop) echo inactive >"$dir/active.$unit" ;;
    start) start ;;
    restart)
        if [[ -f "$dir/sleep-restart.$unit" ]]; then
            sleep "$(cat "$dir/sleep-restart.$unit")"
        fi
        start
        if [[ -f "$dir/inactive-after-restart-once.$unit" ]]; then
            rm -f "$dir/inactive-after-restart-once.$unit"
            echo inactive >"$dir/active.$unit"
        elif [[ -f "$dir/inactive-after-restart.$unit" ]]; then
            echo inactive >"$dir/active.$unit"
        fi
        if [[ -f "$dir/freeze-start-once.$unit" ]]; then
            rm "$dir/freeze-start-once.$unit"
        elif [[ ! -f "$dir/freeze-start.$unit" && -f "$dir/show.$unit" ]]; then
            sed "s/^ExecMainStartTimestamp=.*/ExecMainStartTimestamp=@$(date +%s.%N)/" \
                "$dir/show.$unit" >"$dir/new" && mv "$dir/new" "$dir/show.$unit"
        fi
        ;;
    *) exit 1 ;;
esac
"""

FAKE_GETENT = """#!/usr/bin/env bash
dir="$(dirname "$0")"
if [[ "$1 $2" == "passwd factory-dash" && -f "$dir/factory-dash.exists" ]]; then
    uid="$(cat "$dir/factory-dash.exists")"
    home="$(cat "$dir/factory-dash.home" 2>/dev/null || echo /nonexistent)"
    echo "factory-dash:x:${uid:-999}:999::${home}:/usr/sbin/nologin"
    exit 0
fi
if [[ "$1 $2" == "group cursor-bot" || "$1 $2" == "group factory-dash" ]]; then
    name="$2"
    if [[ -f "$dir/${name}.gid" ]]; then
        gid="$(cat "$dir/${name}.gid")"
    else
        gid="$(id -g)"
    fi
    echo "${name}:x:${gid}:"
    exit 0
fi
exit 2
"""

FAKE_USERADD = """#!/usr/bin/env bash
dir="$(dirname "$0")"
printf '%s\\n' "$*" >>"$dir/useradd.log"
touch "$dir/factory-dash.exists"
"""

FAKE_JOURNALCTL = """#!/usr/bin/env bash
echo "journal: $*"
"""


class Units:
    def __init__(self, root: Path) -> None:
        self.dir = root / "systemctl"
        self.dir.mkdir()
        self.path = self.dir / "systemctl"
        self.path.write_text(FAKE_SYSTEMCTL, encoding="utf-8")
        self.path.chmod(self.path.stat().st_mode | stat.S_IXUSR)

    def set(self, unit: str, *, active: str | None = None, enabled: str | None = None) -> None:
        if active is not None:
            (self.dir / f"active.{unit}").write_text(active + "\n", encoding="utf-8")
        if enabled is not None:
            (self.dir / f"enabled.{unit}").write_text(enabled + "\n", encoding="utf-8")

    def forget(self, unit: str) -> None:
        for kind in ("active", "enabled"):
            (self.dir / f"{kind}.{unit}").unlink()

    def fail(self, *call: str) -> None:
        (self.dir / ".".join(("fail", *call))).touch()

    def process(self, start: str, pid: int = 42) -> None:
        (self.dir / f"show.{HTTP_UNIT}").write_text(
            f"MainPID={pid}\nExecMainStartTimestamp={start}\n", encoding="utf-8")

    def calls(self) -> list[str]:
        log = self.dir / "calls.log"
        return log.read_text(encoding="utf-8").splitlines() if log.exists() else []

    def state(self, unit: str) -> tuple[str, str]:
        def read(kind: str, default: str) -> str:
            path = self.dir / f"{kind}.{unit}"
            return path.read_text(encoding="utf-8").strip() if path.exists() else default
        return read("active", "inactive"), read("enabled", "disabled")


class Listener(HTTPServer):
    status = 200

    def __init__(self, handler):
        super().__init__(("127.0.0.1", 0), handler)
        self.requests = []
        self.detail_statuses: list[int] = []


def _listener(server_version: str) -> Listener:
    class Handler(BaseHTTPRequestHandler):
        sys_version = ""

        def do_GET(self) -> None:
            detail = self.path.startswith("/api/qa/runs/") and server.detail_statuses
            self.send_response(server.detail_statuses.pop(0) if detail else server.status)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"ok")

        def log_request(self, *args) -> None:
            server.requests.append((self.command, self.path, set(self.headers.keys())))

    Handler.server_version = server_version
    server = Listener(Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


@pytest.fixture
def app():
    server = _listener("factory-dashboard")
    yield server
    server.shutdown()
    server.server_close()


@pytest.fixture
def static_server():
    server = _listener("SimpleHTTP/0.6")
    yield server
    server.shutdown()
    server.server_close()


@pytest.fixture
def units(tmp_path: Path) -> Units:
    return Units(tmp_path)


def _addr(server: HTTPServer) -> str:
    return f"127.0.0.1:{server.server_address[1]}"


from tests.loopback import bound_http_server, port_of, reserved_port


def _live(units: Units) -> None:
    units.set(HTTP_UNIT, active="active", enabled="enabled")
    units.set(STATIC_UNIT, active="inactive")


def _run(units: Units, *args: str, script: Path = SERVICE, **env: str) -> subprocess.CompletedProcess:
    base = {k: v for k, v in os.environ.items() if not k.startswith("DASHBOARD_")}
    base.update({"DASHBOARD_SYSTEMCTL": str(units.path), **env})
    return subprocess.run(["bash", str(script), *args], env=base, capture_output=True,
                          text=True, timeout=60)


def test_script_parses_and_is_executable() -> None:
    assert subprocess.run(["bash", "-n", str(SERVICE)]).returncode == 0
    assert os.access(SERVICE, os.X_OK)


def test_status_is_0_when_the_app_is_the_live_server(units: Units, app: HTTPServer) -> None:
    _live(units)
    result = _run(units, "status", DASHBOARD_PROBE_ADDR=_addr(app))
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.startswith("live: ")
    assert _addr(app) in result.stdout


def test_status_is_3_when_the_http_unit_is_not_active(units: Units, app: HTTPServer) -> None:
    _live(units)
    units.set(HTTP_UNIT, active="inactive")
    result = _run(units, "status", DASHBOARD_PROBE_ADDR=_addr(app))
    assert result.returncode == 3
    assert result.stdout.startswith("not live: ")
    assert HTTP_UNIT in result.stdout


def test_status_is_3_when_the_static_unit_is_active(units: Units, app: HTTPServer) -> None:
    _live(units)
    units.set(STATIC_UNIT, active="active")
    result = _run(units, "status", DASHBOARD_PROBE_ADDR=_addr(app))
    assert result.returncode == 3
    assert result.stdout.startswith("not live: ")
    assert STATIC_UNIT in result.stdout


def test_status_is_3_when_the_static_server_answers(units: Units, static_server: HTTPServer) -> None:
    _live(units)
    result = _run(units, "status", DASHBOARD_PROBE_ADDR=_addr(static_server))
    assert result.returncode == 3
    assert result.stdout.startswith("not live: ")
    assert "SimpleHTTP/0.6" in result.stdout


def test_status_is_3_when_nothing_listens(units: Units) -> None:
    _live(units)
    with reserved_port() as sock:
        addr = f"127.0.0.1:{port_of(sock)}"
        result = _run(units, "status", DASHBOARD_PROBE_ADDR=addr)
        assert result.returncode == 3
        assert result.stdout.startswith("not live: ")
        assert addr in result.stdout


def test_status_reads_only_the_address_from_the_env_file(
        tmp_path: Path, units: Units, app: HTTPServer) -> None:
    _live(units)
    env_file = tmp_path / "http.env"
    env_file.write_text(
        "TAILNET_IP=127.0.0.1\n"
        "DASHBOARD_DIR=/nowhere\n"
        f"DASHBOARD_PORT={app.server_address[1]}\n"
        "DASHBOARD_GITHUB_CLIENT_ID=SENTINEL-not-to-print\n",
        encoding="utf-8")
    result = _run(units, "status", DASHBOARD_ENV_FILE=str(env_file))
    assert result.returncode == 0, result.stdout + result.stderr
    assert _addr(app) in result.stdout
    assert "SENTINEL" not in result.stdout + result.stderr


@pytest.mark.parametrize("template", [
    'TAILNET_IP="127.0.0.1"\nDASHBOARD_PORT="{port}"\n',
    "TAILNET_IP='127.0.0.1'\nDASHBOARD_PORT='{port}'\n",
    "  TAILNET_IP=127.0.0.1\n\tDASHBOARD_PORT={port}\n",
    "TAILNET_IP = 127.0.0.1  \nDASHBOARD_PORT=  {port}\t\n",
    "TAILNET_IP=127.0.0.1\r\nDASHBOARD_PORT={port}\r\n",
    "TAILNET_IP=10.255.255.1\nDASHBOARD_PORT={dead}\nTAILNET_IP=127.0.0.1\nDASHBOARD_PORT={port}\n",
    "# TAILNET_IP=10.255.255.1\n; DASHBOARD_PORT={dead}\nTAILNET_IP=127.0.0.1\nDASHBOARD_PORT={port}\n",
    'TAILNET_IP=127.0.0.1\nDASHBOARD_PORT="{port}"\nDASHBOARD_DIR="/a \\"quoted\\" dir"\n',
    "TAILNET_IP=127.0.0.1\nDASHBOARD_PORT={port}",
], ids=["double-quoted", "single-quoted", "leading-whitespace", "whitespace-around-equals",
        "crlf", "last-assignment-wins", "comments", "other-quoted-values", "no-final-newline"])
def test_status_reads_the_address_as_systemd_environmentfile_does(
        tmp_path: Path, units: Units, app: HTTPServer, template: str) -> None:
    _live(units)
    env_file = tmp_path / "http.env"
    with reserved_port() as sock:
        env_file.write_text(template.format(port=app.server_address[1], dead=port_of(sock)),
                            encoding="utf-8")
        result = _run(units, "status", DASHBOARD_ENV_FILE=str(env_file))
    assert result.returncode == 0, result.stdout + result.stderr
    assert f"serves {_addr(app)}" in result.stdout


@pytest.mark.parametrize("contents", [
    None,
    "TAILNET_IP=127.0.0.1\n",
    "export TAILNET_IP=127.0.0.1\nexport DASHBOARD_PORT=8090\n",
    "#TAILNET_IP=127.0.0.1\n#DASHBOARD_PORT=8090\n",
], ids=["missing", "no-port", "export-prefix", "commented-out"])
def test_status_is_3_when_the_address_is_unknown(
        tmp_path: Path, units: Units, contents: str | None) -> None:
    _live(units)
    env_file = tmp_path / "http.env"
    if contents is not None:
        env_file.write_text(contents, encoding="utf-8")
    result = _run(units, "status", DASHBOARD_ENV_FILE=str(env_file))
    assert result.returncode == 3
    assert result.stdout.startswith("not live: ")
    assert str(env_file) in result.stdout
    assert not any(call.startswith("restart") for call in units.calls())


def test_restart_restarts_the_enabled_unit_and_waits_for_live(units: Units, app: HTTPServer) -> None:
    units.set(HTTP_UNIT, active="inactive", enabled="enabled")
    units.set(STATIC_UNIT, active="inactive")
    result = _run(units, "restart", DASHBOARD_PROBE_ADDR=_addr(app), DASHBOARD_START_WAIT="5")
    assert result.returncode == 0, result.stdout + result.stderr
    assert f"restart {HTTP_UNIT}" in units.calls()
    assert "live: " in result.stdout


def test_restart_is_3_when_the_app_never_goes_live(units: Units, static_server: HTTPServer) -> None:
    units.set(HTTP_UNIT, active="inactive", enabled="enabled")
    units.set(STATIC_UNIT, active="inactive")
    result = _run(units, "restart", DASHBOARD_PROBE_ADDR=_addr(static_server),
                  DASHBOARD_START_WAIT="1")
    assert result.returncode == 3
    assert f"restart {HTTP_UNIT}" in units.calls()
    assert "not live: " in result.stdout


@pytest.mark.parametrize("static_state", ["active", "activating", "reloading"])
def test_restart_refuses_while_the_static_unit_serves(
        units: Units, app: HTTPServer, static_state: str) -> None:
    units.set(HTTP_UNIT, active="inactive", enabled="enabled")
    units.set(STATIC_UNIT, active=static_state)
    result = _run(units, "restart", DASHBOARD_PROBE_ADDR=_addr(app))
    assert result.returncode == 3
    assert STATIC_UNIT in result.stderr
    assert "cutover" in result.stderr
    assert not any(call.startswith("restart") for call in units.calls())
    assert (units.dir / f"active.{STATIC_UNIT}").read_text(encoding="utf-8").strip() == static_state


def test_restart_fails_when_systemctl_restart_fails(units: Units, app: HTTPServer) -> None:
    _live(units)
    units.fail("restart", HTTP_UNIT)
    result = _run(units, "restart", DASHBOARD_PROBE_ADDR=_addr(app))
    assert result.returncode == 1, result.stdout + result.stderr
    assert f"systemctl restart {HTTP_UNIT} failed" in result.stderr
    assert "live: " in result.stdout


def test_restart_refuses_a_disabled_unit_without_a_cutover(units: Units, app: HTTPServer) -> None:
    units.set(HTTP_UNIT, active="inactive", enabled="disabled")
    units.set(STATIC_UNIT, active="active")
    result = _run(units, "restart", DASHBOARD_PROBE_ADDR=_addr(app))
    assert result.returncode == 3
    assert "install" in result.stdout + result.stderr
    assert not any(call.startswith("restart") for call in units.calls())


@pytest.mark.parametrize("args", [
    (), ("start",), ("bogus",), ("refresh-preview",), ("refresh-preview", "nothex"),
    ("refresh",), ("refresh", "g" * 64), ("refresh", "0" * 63), ("refresh", "0" * 64, "extra"),
])
def test_an_unknown_command_prints_usage_and_exits_2(units: Units, args: tuple[str, ...]) -> None:
    result = _run(units, *args)
    assert result.returncode == 2
    assert ("usage: dashboard-http-service.sh "
            "{install|status|verify|restart|rollback|refresh-preview <sha256>|refresh <sha256>}") in result.stderr


REQUIRED_KEYS = ["TAILNET_IP", "DASHBOARD_DIR", "DASHBOARD_PORT"]
PATH_KEYS = ["DASHBOARD_DIR", "DASHBOARD_SETTINGS_SPOOL", "DASHBOARD_SIGNIN_RELAY",
             "DASHBOARD_ACTIONS_AUDIT", "DASHBOARD_STEER_SPOOL"]
APP = ROOT / "deploy" / "factory-dashboard-http.py"
UNIT = ROOT / "deploy" / HTTP_UNIT


class Node:
    def __init__(self, root: Path, units: Units) -> None:
        self.units = units
        self.bin = root / "bin"
        self.bin.mkdir()
        for name, text in (("getent", FAKE_GETENT), ("useradd", FAKE_USERADD),
                           ("journalctl", FAKE_JOURNALCTL)):
            path = self.bin / name
            path.write_text(text, encoding="utf-8")
            path.chmod(0o755)
        self.etc = root / "etc"
        self.etc.mkdir()
        self.env_file = self.etc / "http.env"
        self.dashboard = root / "dashboard"
        self.dashboard.mkdir(mode=0o700)
        self.dashboard.chmod(0o700)
        self.unit_dir = root / "systemd"
        self.lib_dir = root / "lib"
        self.proc = root / "proc"
        units.set(STATIC_UNIT, active="active", enabled="enabled")
        units.set(HTTP_UNIT, active="inactive", enabled="disabled")

    def write_env(self, port: int, **keys: str | None) -> None:
        values: dict[str, str | None] = {
            "TAILNET_IP": "127.0.0.1", "DASHBOARD_DIR": str(self.dashboard),
            "DASHBOARD_PORT": str(port), **keys}
        self.env_file.write_text(
            "".join(f"{k}={v}\n" for k, v in values.items() if v is not None), encoding="utf-8")

    def install(self, script: Path = SERVICE, **env: str) -> subprocess.CompletedProcess:
        return self._verb("install", script, **env)

    def verify(self, code: int, verdict: str, **env: str) -> str:
        result = self._verb("verify", SERVICE, DASHBOARD_PROC_DIR=str(self.proc), **env)
        assert "SENTINEL" not in result.stdout + result.stderr
        assert result.returncode == code, result.stdout + result.stderr
        assert result.stdout.startswith("not live: " if code == 3 else "responsive: ")
        if code != 3:
            assert f"\nrelease: {verdict}:" in result.stdout
        if verdict != "verified current":
            assert "\nnext: " in result.stdout
        return result.stdout

    def rollback(self, **env: str) -> subprocess.CompletedProcess:
        return self._verb("rollback", SERVICE, **env)

    def _verb(self, verb: str, script: Path, **env: str) -> subprocess.CompletedProcess:
        return _run(self.units, verb, script=script,
                    PATH=f"{self.bin}:{os.environ['PATH']}",
                    DASHBOARD_ENV_FILE=str(self.env_file),
                    DASHBOARD_UNIT_DIR=str(self.unit_dir),
                    DASHBOARD_LIB_DIR=str(self.lib_dir), **env)

    def write_static_unit(self) -> None:
        self.unit_dir.mkdir(exist_ok=True)
        self.static_unit.write_text(
            "[Unit]\nDescription=Factory dashboard (static)\n\n"
            "[Service]\n"
            f"ExecStart=/usr/bin/python3 -m http.server --bind 127.0.0.1 8090 --directory {self.dashboard}\n"
            "Restart=on-failure\n\n"
            "[Install]\nWantedBy=multi-user.target\n",
            encoding="utf-8")

    def user_added(self) -> list[str]:
        log = self.bin / "useradd.log"
        return log.read_text(encoding="utf-8").splitlines() if log.exists() else []

    @property
    def installed_app(self) -> Path:
        return self.lib_dir / "factory-dashboard-http.py"

    @property
    def installed_unit(self) -> Path:
        return self.unit_dir / HTTP_UNIT

    @property
    def drop_in(self) -> Path:
        return self.unit_dir / f"{HTTP_UNIT}.d" / "paths.conf"

    @property
    def static_unit(self) -> Path:
        return self.unit_dir / STATIC_UNIT

    def assert_untouched(self) -> None:
        assert self.units.calls() == []
        assert not self.unit_dir.exists()
        assert not self.lib_dir.exists()
        assert self.user_added() == []
        assert stat.S_IMODE(self.dashboard.stat().st_mode) == 0o700


@pytest.fixture
def node(tmp_path: Path, units: Units) -> Node:
    return Node(tmp_path, units)


@pytest.fixture
def deployed(node: Node, app: HTTPServer) -> Node:
    _live(node.units)
    node.write_env(app.server_port, DASHBOARD_APPROVER="SENTINEL-approver")
    node.lib_dir.mkdir()
    node.write_static_unit()
    shutil.copyfile(UNIT, node.installed_unit)
    shutil.copyfile(APP, node.installed_app)
    (node.proc / "42").mkdir(parents=True)
    (node.proc / "42/cmdline").write_bytes(b"python3\0-I\0" + bytes(node.installed_app) + b"\0")
    node.units.process(f"@{int(node.installed_app.stat().st_ctime) + 60}")
    return node


def test_verify_distinguishes_current_older_installed_and_stale_process(deployed: Node) -> None:
    node = deployed
    node.installed_app.write_bytes(b"older handler")
    status = node._verb("status", SERVICE)
    assert status.returncode == 0 and status.stdout.startswith("live: ")
    drift = node.verify(4, "drift")
    assert "differs from trusted release" in drift and "restart does not copy" in drift

    shutil.copyfile(APP, node.installed_app)
    os.utime(node.installed_app, (1, 1))
    changed = int(node.installed_app.stat().st_ctime)
    node.units.process(f"@{changed - 1}.999999")
    assert "predates" in node.verify(4, "drift")
    node.units.process(str(changed))
    assert "pid 42" in node.verify(0, "verified current")
    os.utime(node.installed_app, (1, changed + 60.5))
    node.units.process(f"@{changed + 60}.4")
    assert "predates" in node.verify(4, "drift")
    node.units.process(f"@{changed + 60}.6")
    node.verify(0, "verified current")
    (node.proc / "42/cmdline").write_bytes(b"python3\0/other/SENTINEL.py\0")
    assert "cmdline" in node.verify(4, "drift")


def test_verify_replacement_during_process_lookup_is_unknown(deployed: Node) -> None:
    (deployed.units.dir / "replacement").write_bytes(b"other release")
    assert "changed during verification" in deployed.verify(5, "unknown")


def test_verify_absent_release_metadata_and_inaccessible_process_report_unknown(
        deployed: Node, tmp_path: Path) -> None:
    node = deployed
    meta = tmp_path / "release"
    assert "DASHBOARD_RELEASE_APP" in node.verify(5, "unknown", DASHBOARD_RELEASE_APP=str(meta))
    for contents in (None, "sha256=SENTINEL", "sha256=" + "0" * 64 + "\nsha256=" + "1" * 64):
        if contents is not None:
            meta.write_text(contents)
        assert "metadata" in node.verify(5, "unknown", DASHBOARD_RELEASE_META=str(meta))
    digest = hashlib.sha256(APP.read_bytes()).hexdigest()
    meta.write_text(f"release=dec11\nsha256={digest.upper()}\n")
    node.units.process("Fri 2100-01-01 00:00:00 UTC")
    node.verify(0, "verified current", DASHBOARD_RELEASE_META=str(meta), DASHBOARD_RELEASE_APP="missing")
    for start, pid in [("", 42), ("invalid", 42), ("@123", 0)]:
        node.units.process(start, pid)
        assert "systemctl show" in node.verify(5, "unknown")
    node.units.process("@2000000000")
    cmdline = node.proc / "42/cmdline"
    cmdline.write_bytes(b"")
    assert "cmdline" in node.verify(5, "unknown")
    cmdline.unlink()
    assert "cmdline" in node.verify(5, "unknown")
    node.units.fail("show", HTTP_UNIT)
    assert "systemctl show" in node.verify(5, "unknown")
    node.installed_app.unlink()
    assert "installed app" in node.verify(5, "unknown")


def test_verify_intentionally_pinned_deployments(deployed: Node, tmp_path: Path) -> None:
    node = deployed
    pin = node.lib_dir / "release-pin"
    digest = hashlib.sha256(APP.read_bytes()).hexdigest()
    pin.write_text(f"sha256={digest}\nreason=QA hold\n")
    assert "pin" in node.verify(0, "verified current")
    newer = tmp_path / "new.py"
    newer.write_bytes(b"next release")
    held = node.verify(0, "pinned", DASHBOARD_RELEASE_APP=str(newer))
    assert "QA hold" in held and "differs from trusted" in held
    assert "unavailable" in node.verify(0, "pinned", DASHBOARD_RELEASE_META="missing")
    override = tmp_path / "pin"
    assert "pin" in node.verify(5, "unknown", DASHBOARD_RELEASE_PIN_FILE=str(override))
    override.write_text("sha256=" + "a" * 64)
    assert "differs from pinned" in node.verify(4, "drift", DASHBOARD_RELEASE_PIN_FILE=str(override))
    node.units.process("@1")
    assert "predates" in node.verify(4, "drift")
    node.units.fail("show", HTTP_UNIT)
    assert "process" in node.verify(5, "unknown")
    pin.write_text("reason=SENTINEL")
    assert "pin" in node.verify(5, "unknown")


def test_verify_not_live_and_unauthorized_http_responses(deployed: Node, app: Listener) -> None:
    for app.status in (401, 403, 404):
        deployed.verify(0, "verified current")
    deployed.units.set(HTTP_UNIT, active="inactive")
    assert HTTP_UNIT in deployed.verify(3, "not live")
    assert len(app.requests) == 3


def test_verify_is_read_only_no_secrets_no_account_or_unit_changes(
        deployed: Node, tmp_path: Path, app: Listener) -> None:
    node = deployed
    secret = node.etc / "private"
    secret.write_bytes(b"SENTINEL")
    secret.chmod(0)
    pin = tmp_path / "hold"
    pin.write_text("sha256=" + hashlib.sha256(APP.read_bytes()).hexdigest())
    old = tmp_path / "old.py"
    old.write_bytes(b"old")
    log = node.units.dir / "calls.log"
    log.touch()

    def snapshot():
        return {p: (p.stat().st_mode, p.stat().st_mtime_ns,
                    p.read_bytes() if p.is_file() and p != secret else None)
                for p in tmp_path.rglob("*") if p != log}

    node.lib_dir.chmod(0o555)
    node.unit_dir.chmod(0o555)
    try:
        before = snapshot()
        node.verify(0, "verified current")
        node.verify(4, "drift", DASHBOARD_RELEASE_APP=str(old))
        node.verify(0, "pinned", DASHBOARD_RELEASE_APP=str(old), DASHBOARD_RELEASE_PIN_FILE=str(pin))
        node.verify(5, "unknown", DASHBOARD_RELEASE_META="missing")
        assert snapshot() == before
    finally:
        node.lib_dir.chmod(0o755)
        node.unit_dir.chmod(0o755)
    assert app.requests == [("GET", "/", {"Host", "Accept-Encoding"})] * 4
    assert not node.user_added()
    assert all(call.split()[0] in ("is-active", "show") for call in node.units.calls())
    assert node.units.state(HTTP_UNIT) == ("active", "enabled")
    assert node.units.state(STATIC_UNIT) == ("inactive", "enabled")


@pytest.fixture
def real_static_server(node: Node):
    with reserved_port(inheritable=True) as sock:
        port = port_of(sock)
        proc = subprocess.Popen(
            shlex.split(bound_http_server(sock, str(node.dashboard))),
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, pass_fds=(sock.fileno(),))
        deadline = time.monotonic() + 10
        while True:
            try:
                socket.create_connection(("127.0.0.1", port), timeout=1).close()
                break
            except OSError:
                assert proc.poll() is None, "bound HTTP server exited before it listened"
                assert time.monotonic() < deadline, "bound HTTP server never listened"
                time.sleep(0.05)
        try:
            yield port
        finally:
            proc.terminate()
            proc.wait(timeout=10)


def _changes(units: Units) -> list[str]:
    return [call for call in units.calls() if not call.startswith(("is-", "show "))]


def test_install_works_on_a_host_that_never_had_the_static_unit(node: Node, app: HTTPServer) -> None:
    node.write_env(app.server_address[1])
    node.units.forget(STATIC_UNIT)
    for _ in range(2):
        result = node.install()
        assert result.returncode == 0, result.stdout + result.stderr
        assert "live: " in result.stdout
    assert _changes(node.units) == ["daemon-reload", f"enable {HTTP_UNIT}", f"restart {HTTP_UNIT}"] * 2
    assert node.units.state(HTTP_UNIT) == ("active", "enabled")


@pytest.mark.parametrize("call", [("daemon-reload",), ("enable", HTTP_UNIT), ("restart", HTTP_UNIT)],
                         ids=lambda call: call[0])
def test_a_failed_install_without_a_static_unit_stops_the_http_unit_and_says_so(
        node: Node, app: HTTPServer, call: tuple[str, ...]) -> None:
    node.write_env(app.server_address[1])
    node.units.forget(STATIC_UNIT)
    node.units.fail(*call)
    result = node.install()
    assert result.returncode == 1, result.stdout + result.stderr
    assert f"systemctl {' '.join(call)} failed; stopping {HTTP_UNIT}, so nothing serves 8090" in result.stderr
    assert "reverting" not in result.stderr
    assert _changes(node.units)[-1] == f"disable --now {HTTP_UNIT}"
    assert not [change for change in _changes(node.units) if STATIC_UNIT in change]
    assert node.units.state(HTTP_UNIT) == ("inactive", "disabled")


@pytest.mark.parametrize("active", ["active", "inactive"])
def test_install_disables_a_static_unit_that_systemd_knows_from_another_directory(
        node: Node, app: HTTPServer, active: str) -> None:
    node.write_env(app.server_address[1])
    node.units.set(STATIC_UNIT, active=active, enabled="enabled")
    result = node.install()
    assert result.returncode == 0, result.stdout + result.stderr
    assert "not installed" not in result.stdout
    assert node.units.state(STATIC_UNIT) == ("inactive", "disabled")
    assert node.units.state(HTTP_UNIT) == ("active", "enabled")


def test_a_failed_install_goes_back_to_a_static_unit_from_another_directory(node: Node, app: HTTPServer) -> None:
    node.write_env(app.server_address[1])
    node.units.set(STATIC_UNIT, active="active", enabled="enabled")
    node.units.fail("enable", HTTP_UNIT)
    result = node.install()
    assert result.returncode == 1, result.stdout + result.stderr
    assert f"reverting to {STATIC_UNIT}" in result.stderr and "nothing serves 8090" not in result.stderr
    assert node.units.state(STATIC_UNIT) == ("active", "enabled")
    assert node.units.state(HTTP_UNIT) == ("inactive", "disabled")


def test_install_cuts_over_and_ends_live(node: Node, app: HTTPServer) -> None:
    node.write_env(app.server_address[1])
    node.write_static_unit()
    result = node.install()
    assert result.returncode == 0, result.stdout + result.stderr
    assert "live: " in result.stdout
    assert _changes(node.units) == [
        "daemon-reload", f"disable {STATIC_UNIT}", f"enable {HTTP_UNIT}", f"restart {HTTP_UNIT}"]
    assert node.units.state(STATIC_UNIT) == ("inactive", "disabled")
    assert node.units.state(HTTP_UNIT) == ("active", "enabled")
    status = _run(node.units, "status", DASHBOARD_ENV_FILE=str(node.env_file))
    assert status.returncode == 0, status.stdout + status.stderr


def test_install_reverts_to_the_static_unit_when_the_app_never_goes_live(
        node: Node, static_server: HTTPServer) -> None:
    node.write_env(static_server.server_address[1])
    node.write_static_unit()
    result = node.install(DASHBOARD_START_WAIT="1")
    assert result.returncode == 1, result.stdout + result.stderr
    assert "SimpleHTTP/0.6" in result.stderr
    assert f"journal: -u {HTTP_UNIT}" in result.stderr
    assert node.units.state(HTTP_UNIT) == ("inactive", "disabled")
    assert node.units.state(STATIC_UNIT) == ("active", "enabled")


def test_install_reverts_when_systemctl_restart_fails(node: Node, app: HTTPServer) -> None:
    node.write_env(app.server_address[1])
    node.write_static_unit()
    node.units.fail("restart", HTTP_UNIT)
    result = node.install()
    assert result.returncode == 1, result.stdout + result.stderr
    assert node.units.state(HTTP_UNIT) == ("inactive", "disabled")
    assert node.units.state(STATIC_UNIT) == ("active", "enabled")


@pytest.mark.parametrize("call", [
    ("daemon-reload",), ("disable", STATIC_UNIT), ("enable", HTTP_UNIT), ("restart", HTTP_UNIT),
], ids=lambda call: call[0])
def test_install_rerun_fails_when_a_cutover_systemctl_call_fails(
        node: Node, app: HTTPServer, call: tuple[str, ...]) -> None:
    node.write_env(app.server_address[1])
    node.write_static_unit()
    assert node.install().returncode == 0
    node.units.fail(*call)
    result = node.install()
    assert result.returncode == 1, result.stdout + result.stderr
    assert "live: " not in result.stdout
    assert f"systemctl {' '.join(call)} failed" in result.stderr
    assert node.units.state(HTTP_UNIT) == ("inactive", "disabled")
    assert node.units.state(STATIC_UNIT) == ("active", "enabled")


def test_install_names_the_three_lines_when_http_env_is_missing(node: Node) -> None:
    result = node.install()
    assert result.returncode == 78
    assert str(node.env_file) in result.stderr
    for line in ("TAILNET_IP=<tailscale ip -4>", "DASHBOARD_DIR=<pushed dashboard directory>",
                 "DASHBOARD_PORT=8090"):
        assert line in result.stderr
    node.assert_untouched()


def test_install_asks_for_root_when_http_env_is_unreadable(node: Node, app: HTTPServer) -> None:
    if os.geteuid() == 0:
        pytest.skip("root reads a mode 000 file")
    node.write_env(app.server_address[1])
    node.env_file.chmod(0)
    result = node.install()
    assert result.returncode == 78
    assert "root" in result.stderr
    node.assert_untouched()


@pytest.mark.parametrize("value", [None, ""], ids=["missing", "empty"])
@pytest.mark.parametrize("key", REQUIRED_KEYS)
def test_install_names_only_the_missing_key(
        node: Node, app: HTTPServer, key: str, value: str | None) -> None:
    node.write_env(app.server_address[1], **{key: value})
    result = node.install()
    assert result.returncode == 78
    assert f"{key}=" in result.stderr
    for other in REQUIRED_KEYS:
        if other != key:
            assert f"{other}=" not in result.stderr
    assert "127.0.0.1" not in result.stderr
    assert str(node.dashboard) not in result.stderr
    node.assert_untouched()


@pytest.mark.parametrize("value", [
    '"/srv/a b"', '"/srv/a\nExecStartPre=/bin/false"', "/srv/a:/srv/b", "srv/a",
    "/srv/%h", "/srv/caf\u00e9", "'/srv/a\"b'",
], ids=["space", "newline", "colon", "relative", "specifier", "non-ascii", "quote"])
@pytest.mark.parametrize("key", PATH_KEYS)
def test_install_refuses_a_path_systemd_would_misread(
        node: Node, app: HTTPServer, key: str, value: str) -> None:
    node.write_env(app.server_address[1], **{key: value})
    result = node.install()
    assert result.returncode == 78, result.stdout + result.stderr
    assert key in result.stderr
    assert "/srv/" not in result.stderr
    node.assert_untouched()


def test_install_refuses_a_dashboard_dir_that_does_not_exist(node: Node, app: HTTPServer) -> None:
    node.write_env(app.server_address[1], DASHBOARD_DIR=str(node.dashboard / "nowhere"))
    result = node.install()
    assert result.returncode == 78
    assert "DASHBOARD_DIR" in result.stderr
    node.assert_untouched()


def test_install_never_prints_or_writes_other_http_env_values(node: Node, app: HTTPServer) -> None:
    node.write_env(app.server_address[1],
                   DASHBOARD_GITHUB_CLIENT_ID="SENTINEL-client-id",
                   DASHBOARD_APPROVER="SENTINEL-approver",
                   DASHBOARD_ACTION_CLIENTS="SENTINEL-clients")
    before = node.env_file.read_bytes(), node.env_file.stat().st_mtime_ns
    result = node.install()
    assert result.returncode == 0, result.stdout + result.stderr
    for text in (result.stdout, result.stderr, node.installed_unit.read_text(encoding="utf-8"),
                 node.drop_in.read_text(encoding="utf-8")):
        assert "SENTINEL" not in text
    assert (node.env_file.read_bytes(), node.env_file.stat().st_mtime_ns) == before


def test_install_opens_no_secret_beside_http_env(node: Node, app: HTTPServer) -> None:
    node.write_env(app.server_address[1])
    for name in ("webhook.env", "token"):
        secret = node.etc / name
        secret.write_text("SENTINEL\n", encoding="utf-8")
        secret.chmod(0)
    result = node.install()
    assert result.returncode == 0, result.stdout + result.stderr
    text = SERVICE.read_text(encoding="utf-8").lower()
    assert "webhook" not in text
    assert "token" not in text


def test_install_copies_the_app_and_unit_and_opens_the_dashboard_to_its_group(
        node: Node, app: HTTPServer) -> None:
    node.write_env(app.server_address[1])
    result = node.install()
    assert result.returncode == 0, result.stdout + result.stderr
    assert node.installed_app.read_bytes() == APP.read_bytes()
    assert node.installed_unit.read_bytes() == UNIT.read_bytes()
    assert stat.S_IMODE(node.dashboard.stat().st_mode) & 0o050 == 0o050


def test_install_rerun_replaces_the_app_and_restarts_it(
        tmp_path: Path, node: Node, app: HTTPServer) -> None:
    deploy = tmp_path / "deploy"
    deploy.mkdir()
    for source in (SERVICE, APP, UNIT):
        (deploy / source.name).write_bytes(source.read_bytes())
    script = deploy / SERVICE.name
    node.write_env(app.server_address[1])
    assert node.install(script=script).returncode == 0
    updated = APP.read_bytes() + b"\n# updated\n"
    (deploy / APP.name).write_bytes(updated)
    result = node.install(script=script)
    assert result.returncode == 0, result.stdout + result.stderr
    assert node.installed_app.read_bytes() == updated
    assert node.units.calls().count(f"restart {HTTP_UNIT}") == 2


@pytest.mark.parametrize("exists", [True, False], ids=["user-exists", "no-user"])
def test_install_adds_factory_dash_only_when_missing(
        node: Node, app: HTTPServer, exists: bool) -> None:
    if exists:
        (node.bin / "factory-dash.exists").touch()
    node.write_env(app.server_address[1])
    result = node.install()
    assert result.returncode == 0, result.stdout + result.stderr
    expected = [] if exists else ["--system --no-create-home --shell /usr/sbin/nologin factory-dash"]
    assert node.user_added() == expected


def test_install_drop_in_binds_only_the_paths_http_env_sets(
        tmp_path: Path, node: Node, app: HTTPServer) -> None:
    spool, relay, audit = tmp_path / "spool", tmp_path / "relay", tmp_path / "audit" / "acts.jsonl"
    steer = tmp_path / "steer"
    steer.mkdir()
    steer.chmod(0o770)
    steer_stat = steer.stat()
    sessions = tmp_path / "sessions"
    sessions.mkdir(mode=0o700)
    sessions.chmod(0o700)
    (node.bin / "factory-dash.exists").write_text(str(os.getuid()), encoding="utf-8")
    port = app.server_address[1]
    node.write_env(port, DASHBOARD_SETTINGS_SPOOL=str(spool), DASHBOARD_SIGNIN_RELAY=str(relay),
                   DASHBOARD_ACTIONS_AUDIT=str(audit), DASHBOARD_SESSION_STORE=str(sessions),
                   DASHBOARD_STEER_SPOOL=str(steer))
    assert node.install().returncode == 0
    assert node.drop_in.read_text(encoding="utf-8").splitlines() == [
        "[Service]", f"BindReadOnlyPaths={node.dashboard}", f"BindPaths={spool}",
        f"BindPaths={relay}", f"BindPaths={audit.parent}", f"BindPaths={sessions}", f"BindPaths={steer}"]
    assert steer.stat() == steer_stat

    node.write_env(port, DASHBOARD_SETTINGS_SPOOL=str(spool), DASHBOARD_ACTIONS_AUDIT=str(audit))
    assert node.install().returncode == 0
    assert node.drop_in.read_text(encoding="utf-8").splitlines() == [
        "[Service]", f"BindReadOnlyPaths={node.dashboard}", f"BindPaths={spool}",
        f"BindPaths={audit.parent}"]

    node.write_env(port)
    assert node.install().returncode == 0
    assert node.drop_in.read_text(encoding="utf-8").splitlines() == [
        "[Service]", f"BindReadOnlyPaths={node.dashboard}"]
    assert [p.name for p in node.drop_in.parent.iterdir()] == ["paths.conf"]
    assert steer.stat() == steer_stat


@pytest.mark.parametrize("case", ["missing", "symlink", "file", "read", "write", "search", "unsafe"])
def test_install_refuses_invalid_steer_spool(tmp_path, node, app, case):
    path = tmp_path / "steer"
    if case == "symlink":
        path.symlink_to(node.dashboard)
    elif case == "file":
        path.touch()
    elif case == "unsafe":
        path = tmp_path / "%h"
        path.mkdir(mode=0o700)
    elif case != "missing":
        path.mkdir()
        path.chmod(0o770 | {"read": 4, "write": 2, "search": 1}[case])
    before = path.lstat().st_mode if case != "missing" else None
    node.write_env(app.server_address[1], DASHBOARD_STEER_SPOOL=str(path))
    result = node.install()
    assert result.returncode == 78, result.stdout + result.stderr
    assert "DASHBOARD_STEER_SPOOL" in result.stderr
    assert (path.lstat().st_mode if path.exists() else None) == before
    node.assert_untouched()


@pytest.mark.parametrize("key,value", [
    ("DASHBOARD_DIR", "/"),
    ("DASHBOARD_SETTINGS_SPOOL", "/"),
    ("DASHBOARD_SIGNIN_RELAY", "/srv/../etc"),
    ("DASHBOARD_SETTINGS_SPOOL", "/srv/./spool"),
    ("DASHBOARD_ACTIONS_AUDIT", "/acts.jsonl"),
    ("DASHBOARD_SESSION_STORE", "/"),
    ("DASHBOARD_SESSION_STORE", "/var/lib/../etc"),
    ("DASHBOARD_STEER_SPOOL", "/srv/../etc"),
], ids=["dir-root", "spool-root", "dotdot", "dot", "audit-in-root", "sessions-root", "sessions-dotdot",
        "steer-dotdot"])
def test_install_refuses_a_bind_that_would_unprotect_the_system(
        node: Node, app: HTTPServer, key: str, value: str) -> None:
    node.write_env(app.server_address[1], **{key: value})
    result = node.install()
    assert result.returncode == 78, result.stdout + result.stderr
    assert key in result.stderr
    node.assert_untouched()


class Direct:
    def __init__(self, root: Path) -> None:
        self.state = root / "state"
        self.state.mkdir()
        self.db = self.state / "orch.db"
        self.db.write_bytes(b"")
        self.checkout = root / "factory"
        (self.checkout / "lib").mkdir(parents=True)
        (self.checkout / "lib" / "dashboard_direct.py").write_text("", encoding="utf-8")
        self.logs = root / "logs"
        self.logs.mkdir()
        self.evals = root / "evals-state"
        self.evals.mkdir()

    def keys(self, **extra: str | None) -> dict[str, str | None]:
        return {"DASHBOARD_DB_PATH": str(self.db), "DASHBOARD_FACTORY_DIR": str(self.checkout),
                **extra}


@pytest.fixture
def direct(tmp_path: Path) -> Direct:
    return Direct(tmp_path)


def _drop_in(node: Node) -> list[str]:
    return node.drop_in.read_text(encoding="utf-8").splitlines()


def test_install_binds_the_database_dir_and_checkout_read_only_in_direct_mode(
        node: Node, app: HTTPServer, direct: Direct) -> None:
    node.write_env(app.server_address[1], **direct.keys())
    result = node.install()
    assert result.returncode == 0, result.stdout + result.stderr
    assert _drop_in(node) == [
        "[Service]", f"BindReadOnlyPaths={node.dashboard}",
        f"BindReadOnlyPaths={direct.state}", f"BindReadOnlyPaths={direct.checkout}"]


def test_install_binds_a_separate_poll_log_dir_and_state_dir_read_only(
        node: Node, app: HTTPServer, direct: Direct) -> None:
    node.write_env(app.server_address[1], **direct.keys(
        ORCH_POLL_LOG=str(direct.logs / "poller.log"), ORCH_STATE_DIR=str(direct.evals)))
    result = node.install()
    assert result.returncode == 0, result.stdout + result.stderr
    assert _drop_in(node) == [
        "[Service]", f"BindReadOnlyPaths={node.dashboard}",
        f"BindReadOnlyPaths={direct.state}", f"BindReadOnlyPaths={direct.checkout}",
        f"BindReadOnlyPaths={direct.logs}", f"BindReadOnlyPaths={direct.evals}"]


def test_install_binds_a_poll_log_or_state_dir_beside_the_database_once(
        node: Node, app: HTTPServer, direct: Direct) -> None:
    node.write_env(app.server_address[1], **direct.keys(
        ORCH_POLL_LOG=str(direct.state / "poller.log"), ORCH_STATE_DIR=str(direct.state)))
    result = node.install()
    assert result.returncode == 0, result.stdout + result.stderr
    assert _drop_in(node) == [
        "[Service]", f"BindReadOnlyPaths={node.dashboard}",
        f"BindReadOnlyPaths={direct.state}", f"BindReadOnlyPaths={direct.checkout}"]


def test_install_without_the_database_ignores_the_poll_log_and_state_dir(
        node: Node, app: HTTPServer, direct: Direct) -> None:
    node.write_env(app.server_address[1], ORCH_POLL_LOG=str(direct.logs / "poller.log"),
                   ORCH_STATE_DIR=str(direct.evals))
    result = node.install()
    assert result.returncode == 0, result.stdout + result.stderr
    assert _drop_in(node) == ["[Service]", f"BindReadOnlyPaths={node.dashboard}"]


def test_readme_sandbox_names_every_bind_the_installer_writes(
        tmp_path: Path, node: Node, app: HTTPServer, direct: Direct, replay_base: Path) -> None:
    steer = tmp_path / "steer"
    steer.mkdir(mode=0o700)
    sessions = tmp_path / "sessions"
    sessions.mkdir(mode=0o700)
    sessions.chmod(0o700)
    (node.bin / "factory-dash.exists").write_text(str(os.getuid()), encoding="utf-8")
    evidence = tmp_path / "qa-evidence"
    _mkdir(evidence, 0o755)
    replay = _replay_root(replay_base)
    keys = {
        "DASHBOARD_SETTINGS_SPOOL": tmp_path / "spool",
        "DASHBOARD_SIGNIN_RELAY": tmp_path / "relay",
        "DASHBOARD_ACTIONS_AUDIT": tmp_path / "audit" / "acts.jsonl",
        "DASHBOARD_STEER_SPOOL": steer,
        "DASHBOARD_SESSION_STORE": sessions,
        "ORCH_POLL_LOG": direct.logs / "poller.log",
        "ORCH_STATE_DIR": direct.evals,
        "DASHBOARD_QA_EVIDENCE_DIR": evidence,
        "DASHBOARD_REPLAY_ROOT": replay,
    }
    node.write_env(app.server_address[1], **direct.keys(**{k: str(v) for k, v in keys.items()}))
    assert node.install().returncode == 0
    source = {
        str(node.dashboard): "pushed directory",
        str(direct.state): "`DASHBOARD_DB_PATH`",
        str(direct.checkout): "`DASHBOARD_FACTORY_DIR`",
        str(direct.logs): "`ORCH_POLL_LOG`",
        str(direct.evals): "`ORCH_STATE_DIR`",
        str(evidence): "`DASHBOARD_QA_EVIDENCE_DIR`",
        str(replay): "`DASHBOARD_REPLAY_ROOT`",
        str(keys["DASHBOARD_SETTINGS_SPOOL"]): "`DASHBOARD_SETTINGS_SPOOL`",
        str(keys["DASHBOARD_SIGNIN_RELAY"]): "`DASHBOARD_SIGNIN_RELAY`",
        str(keys["DASHBOARD_ACTIONS_AUDIT"].parent): "`DASHBOARD_ACTIONS_AUDIT`",
        str(sessions): "`DASHBOARD_SESSION_STORE`",
        str(steer): "`DASHBOARD_STEER_SPOOL`",
    }
    binds: dict[str, list[str]] = {"BindReadOnlyPaths": [], "BindPaths": []}
    for line in _drop_in(node)[1:]:
        kind, path = line.split("=", 1)
        binds[kind].append(source[path])
    assert len(binds["BindReadOnlyPaths"]) == 7 and len(binds["BindPaths"]) == 5

    readme = " ".join((ROOT / "docs" / "architecture" / "dashboard.md").read_text(encoding="utf-8").split())
    start = readme.index("The unit is sandboxed:")
    sandbox = readme[start:readme.index("`PrivateUsers`", start)]
    read_only, read_write = sandbox.split("`BindPaths=`", 1)
    assert "`BindReadOnlyPaths=`" in read_only
    for name in binds["BindReadOnlyPaths"]:
        assert name in read_only, name
    for name in binds["BindPaths"]:
        assert name in read_write, name


@pytest.mark.parametrize("key", ["DASHBOARD_DB_PATH", "DASHBOARD_FACTORY_DIR"])
def test_install_refuses_one_direct_mode_key_without_the_other(
        node: Node, app: HTTPServer, direct: Direct, key: str) -> None:
    node.write_env(app.server_address[1], **direct.keys(**{key: None}))
    result = node.install()
    assert result.returncode == 78, result.stdout + result.stderr
    assert "DASHBOARD_DB_PATH" in result.stderr
    assert "DASHBOARD_FACTORY_DIR" in result.stderr
    node.assert_untouched()


@pytest.mark.parametrize("case", ["db-missing", "db-is-dir", "checkout-missing", "not-a-checkout",
                                  "log-dir-missing", "state-dir-missing"])
def test_install_refuses_a_missing_database_checkout_or_dir(
        node: Node, app: HTTPServer, direct: Direct, case: str) -> None:
    key, value = {
        "db-missing": ("DASHBOARD_DB_PATH", direct.state / "gone.db"),
        "db-is-dir": ("DASHBOARD_DB_PATH", direct.state),
        "checkout-missing": ("DASHBOARD_FACTORY_DIR", direct.checkout.parent / "gone"),
        "not-a-checkout": ("DASHBOARD_FACTORY_DIR", direct.logs),
        "log-dir-missing": ("ORCH_POLL_LOG", direct.logs / "gone" / "poller.log"),
        "state-dir-missing": ("ORCH_STATE_DIR", direct.evals / "gone"),
    }[case]
    node.write_env(app.server_address[1], **direct.keys(**{key: str(value)}))
    result = node.install()
    assert result.returncode == 78, result.stdout + result.stderr
    assert key in result.stderr
    node.assert_untouched()


@pytest.mark.parametrize("key,value", [
    ("DASHBOARD_DB_PATH", "/orch.db"),
    ("DASHBOARD_DB_PATH", "/srv/../orch.db"),
    ("DASHBOARD_DB_PATH", "/srv/a:b/orch.db"),
    ("DASHBOARD_DB_PATH", "orch.db"),
    ("DASHBOARD_FACTORY_DIR", "/"),
    ("DASHBOARD_FACTORY_DIR", "/srv/%h"),
    ("ORCH_POLL_LOG", "/poller.log"),
    ("ORCH_POLL_LOG", '"/srv/a b/poller.log"'),
    ("ORCH_STATE_DIR", "/"),
    ("ORCH_STATE_DIR", "/srv/./state"),
    ("DASHBOARD_QA_EVIDENCE_DIR", "qa-evidence"),
    ("DASHBOARD_QA_EVIDENCE_DIR", "/srv/a:b/qa-evidence"),
    ("DASHBOARD_REPLAY_ROOT", "replay"),
    ("DASHBOARD_REPLAY_ROOT", "/srv/a:b/replay"),
], ids=["db-in-root", "db-dotdot", "db-colon", "db-relative", "checkout-root",
        "checkout-specifier", "log-in-root", "log-space", "state-root", "state-dot",
        "evidence-relative", "evidence-colon", "replay-relative", "replay-colon"])
def test_install_refuses_an_unsafe_direct_mode_path(
        node: Node, app: HTTPServer, direct: Direct, key: str, value: str) -> None:
    node.write_env(app.server_address[1], **direct.keys(**{key: value}))
    result = node.install()
    assert result.returncode == 78, result.stdout + result.stderr
    assert key in result.stderr
    assert "/srv/" not in result.stderr
    node.assert_untouched()


def _mkdir(path: Path, mode: int) -> None:
    previous = os.umask(0)
    try:
        path.mkdir(mode=mode)
    finally:
        os.umask(previous)


def _evidence_modes(*paths: Path) -> dict[Path, int]:
    return {path: stat.S_IMODE(path.lstat().st_mode) for path in paths}


@pytest.mark.parametrize("group", ["cursor-bot", "factory-dash"])
def test_install_binds_the_qa_evidence_dir_read_only(
        node: Node, app: HTTPServer, direct: Direct, group: str) -> None:
    if group == "factory-dash":
        (node.bin / "cursor-bot.gid").write_text(str(os.getgid() + 1), encoding="utf-8")
    evidence = direct.checkout.parent / "qa-evidence"
    _mkdir(evidence, 0o755)
    lane = evidence / "lane"
    _mkdir(lane, 0o755)
    shot = lane / "shot.bin"
    previous = os.umask(0)
    try:
        shot.write_bytes(b"png")
    finally:
        os.umask(previous)
    before = _evidence_modes(evidence, lane, shot)
    assert before[evidence] == 0o755
    node.write_env(app.server_address[1], **direct.keys(DASHBOARD_QA_EVIDENCE_DIR=str(evidence)))
    result = node.install()
    assert result.returncode == 0, result.stdout + result.stderr
    assert _drop_in(node) == [
        "[Service]", f"BindReadOnlyPaths={node.dashboard}",
        f"BindReadOnlyPaths={direct.state}", f"BindReadOnlyPaths={direct.checkout}",
        f"BindReadOnlyPaths={evidence}"]
    assert _evidence_modes(evidence, lane, shot) == before
    assert stat.S_IMODE(node.dashboard.stat().st_mode) == 0o750


@pytest.mark.parametrize("key", ["DASHBOARD_QA_EVIDENCE_DIR", "DASHBOARD_REPLAY_ROOT"])
@pytest.mark.parametrize("case", ["neither", "db-only", "factory-only"])
def test_install_refuses_qa_evidence_dir_without_direct_mode(
        node: Node, app: HTTPServer, direct: Direct, case: str, key: str) -> None:
    evidence = direct.checkout.parent / "qa-evidence"
    _mkdir(evidence, 0o755)
    keys: dict[str, str] = {key: str(evidence)}
    if case == "db-only":
        keys["DASHBOARD_DB_PATH"] = str(direct.db)
    elif case == "factory-only":
        keys["DASHBOARD_FACTORY_DIR"] = str(direct.checkout)
    node.write_env(app.server_address[1], **keys)
    result = node.install()
    assert result.returncode == 78, result.stdout + result.stderr
    node.assert_untouched()
    if case == "neither":
        for name in (key, "DASHBOARD_DB_PATH", "DASHBOARD_FACTORY_DIR"):
            assert name in result.stderr
    else:
        assert "go together" in result.stderr
        assert key not in result.stderr


@pytest.mark.parametrize("case", [
    "symlink", "mode-0710", "mode-0740", "mode-0757", "other-group", "file", "missing", "pushed-dir",
])
def test_install_refuses_an_unsafe_qa_evidence_dir(
        node: Node, app: HTTPServer, direct: Direct, case: str) -> None:
    evidence = direct.checkout.parent / "qa-evidence"
    if case == "symlink":
        target = direct.checkout.parent / "qa-real"
        _mkdir(target, 0o755)
        evidence.symlink_to(target)
    elif case == "file":
        evidence.write_bytes(b"nope")
    elif case == "missing":
        pass
    elif case == "pushed-dir":
        evidence = node.dashboard
    elif case == "other-group":
        _mkdir(evidence, 0o755)
        (node.bin / "cursor-bot.gid").write_text(str(os.getgid() + 1), encoding="utf-8")
        (node.bin / "factory-dash.gid").write_text(str(os.getgid() + 2), encoding="utf-8")
    else:
        evidence.mkdir()
        evidence.chmod({"mode-0710": 0o710, "mode-0740": 0o740, "mode-0757": 0o757}[case])
    node.write_env(app.server_address[1], **direct.keys(DASHBOARD_QA_EVIDENCE_DIR=str(evidence)))
    result = node.install()
    assert result.returncode == 78, result.stdout + result.stderr
    assert "DASHBOARD_QA_EVIDENCE_DIR" in result.stderr
    node.assert_untouched()
    expected = {
        "symlink": "is a symlink",
        "mode-0710": "has mode 0710, which lacks group read or group execute",
        "mode-0740": "has mode 0740, which lacks group read or group execute",
        "mode-0757": "has mode 0757, which is world-writable",
        "other-group": "is not group cursor-bot or factory-dash",
        "file": "is not a directory",
        "missing": "does not exist",
        "pushed-dir": "has mode 0700, which lacks group read or group execute",
    }[case]
    assert expected in result.stderr


def test_install_binds_qa_evidence_dir_once_when_already_bound(
        node: Node, app: HTTPServer, direct: Direct) -> None:
    direct.state.chmod(0o750)
    node.write_env(app.server_address[1], **direct.keys(DASHBOARD_QA_EVIDENCE_DIR=str(direct.state)))
    result = node.install()
    assert result.returncode == 0, result.stdout + result.stderr
    assert _drop_in(node) == [
        "[Service]", f"BindReadOnlyPaths={node.dashboard}",
        f"BindReadOnlyPaths={direct.state}", f"BindReadOnlyPaths={direct.checkout}"]
    assert stat.S_IMODE(direct.state.stat().st_mode) == 0o750


def test_unit_and_readme_state_the_qa_evidence_dir_rules() -> None:
    unit = (ROOT / "deploy" / "factory-dashboard-http.service").read_text(encoding="utf-8")
    comment = unit.split("[Unit]", 1)[0]
    assert "DASHBOARD_QA_EVIDENCE_DIR=" in comment
    assert "group-readable" in comment
    assert "does not grant permission" in comment
    assert "not run as user factory" in comment
    assert "not made world-readable" in comment
    readme = (ROOT / "docs" / "architecture" / "dashboard.md").read_text(encoding="utf-8")
    start = readme.index("**`http.env`.**")
    end = readme.find("\n## ", start + 1)
    section = readme[start:] if end < 0 else readme[start:end]
    assert "DASHBOARD_QA_EVIDENCE_DIR" in section


BOT = "claude-bot"
REPLAY_UNIT_LINES = [
    "[Unit]", "Description=Factory dashboard server (tailnet only, read-only)",
    "Conflicts=factory-dashboard.service", "After=tailscaled.service network-online.target",
    "Wants=network-online.target",
    "[Service]", "Type=simple", "User=factory-dash", "Group=factory-dash",
    "SupplementaryGroups=cursor-bot", "EnvironmentFile=/etc/factory-dashboard/http.env",
    "ExecStartPre=/usr/bin/python3 -I /usr/local/lib/factory-dashboard/factory-dashboard-http.py --check",
    "ExecStart=/usr/bin/python3 -I /usr/local/lib/factory-dashboard/factory-dashboard-http.py",
    "Restart=on-failure", "RestartSec=30",
    "NoNewPrivileges=yes", "PrivateUsers=yes", "ProtectSystem=strict",
    "StateDirectory=factory-dashboard-sessions", "StateDirectoryMode=0700", "ProtectHome=tmpfs",
    "BindReadOnlyPaths=/home/cursor-bot/factory-dashboard", "PrivateTmp=yes", "PrivateDevices=yes",
    "ProtectKernelTunables=yes", "ProtectKernelModules=yes", "ProtectControlGroups=yes",
    "RestrictAddressFamilies=AF_INET AF_UNIX", "RestrictNamespaces=yes", "RestrictRealtime=yes",
    "RestrictSUIDSGID=yes", "LockPersonality=yes", "SystemCallArchitectures=native",
    "SystemCallFilter=@system-service", "UMask=0077",
    "[Install]", "WantedBy=multi-user.target",
]


@pytest.fixture
def replay_base():
    base = Path(tempfile.mkdtemp(prefix="replay-", dir="/tmp")).resolve()
    base.chmod(0o755)
    yield base
    for top, dirs, _ in os.walk(base):
        for name in dirs:
            path = Path(top) / name
            if not path.is_symlink():
                path.chmod(0o755)
    base.chmod(0o755)
    shutil.rmtree(base)


def _replay_root(base: Path, name: str = "replay") -> Path:
    root = base / name
    root.mkdir()
    root.chmod(0o755)
    (root / BOT).mkdir()
    (root / BOT).chmod(0o2750)
    return root


def _owners(*paths: Path) -> dict[Path, tuple[int, int, int]]:
    return {path: (path.lstat().st_mode, path.lstat().st_uid, path.lstat().st_gid) for path in paths}


def test_install_binds_the_replay_root_read_only(
        node: Node, app: HTTPServer, direct: Direct, replay_base: Path) -> None:
    root = _replay_root(replay_base)
    bot = root / BOT
    job = bot / "job-abc"
    job.mkdir()
    job.chmod(0o2750)
    stream = job / "stream.jsonl"
    stream.write_bytes(b'{"seq": 1}\n')
    stream.chmod(0o640)
    before = _owners(root, bot, job, stream)
    evidence = direct.checkout.parent / "qa-evidence"
    _mkdir(evidence, 0o755)
    keys = direct.keys(DASHBOARD_QA_EVIDENCE_DIR=str(evidence),
                       ORCH_POLL_LOG=str(direct.logs / "poller.log"), ORCH_STATE_DIR=str(direct.evals))
    node.write_env(app.server_address[1], **keys)
    result = node.install()
    assert result.returncode == 0, result.stdout + result.stderr
    without = node.drop_in.read_bytes()
    assert without.decode().splitlines() == [
        "[Service]", f"BindReadOnlyPaths={node.dashboard}",
        f"BindReadOnlyPaths={direct.state}", f"BindReadOnlyPaths={direct.checkout}",
        f"BindReadOnlyPaths={direct.logs}", f"BindReadOnlyPaths={direct.evals}",
        f"BindReadOnlyPaths={evidence}"]

    node.write_env(app.server_address[1], **keys, DASHBOARD_REPLAY_ROOT=str(root))
    result = node.install()
    assert result.returncode == 0, result.stdout + result.stderr
    assert node.drop_in.read_bytes() == without + f"BindReadOnlyPaths={root}\n".encode()
    assert _owners(root, bot, job, stream) == before
    assert not list(root.rglob("events.jsonl*"))


def test_install_binds_the_replay_root_once_when_already_bound(
        node: Node, app: HTTPServer, direct: Direct, replay_base: Path) -> None:
    root = _replay_root(replay_base)
    node.write_env(app.server_address[1], **direct.keys(
        ORCH_STATE_DIR=str(root), DASHBOARD_REPLAY_ROOT=str(root)))
    result = node.install()
    assert result.returncode == 0, result.stdout + result.stderr
    assert _drop_in(node) == [
        "[Service]", f"BindReadOnlyPaths={node.dashboard}",
        f"BindReadOnlyPaths={direct.state}", f"BindReadOnlyPaths={direct.checkout}",
        f"BindReadOnlyPaths={root}"]


REPLAY_REFUSALS = {
    "symlink": "has a symlink component",
    "symlink-parent": "has a symlink component",
    "missing": "does not exist",
    "file": "is not a directory",
    "group-writable": "is group- or world-writable",
    "world-writable": "is group- or world-writable",
    "unreadable": "is not readable and searchable by factory-dash at every level",
    "parent-unsearchable": "is not readable and searchable by factory-dash at every level",
    "dashboard-dir": "overlaps DASHBOARD_DIR",
    "inside-dashboard-dir": "overlaps DASHBOARD_DIR",
    "contains-dashboard-dir": "overlaps DASHBOARD_DIR",
    "dashboard-dir-symlink-inside": "overlaps DASHBOARD_DIR",
    "dashboard-dir-symlink-above": "overlaps DASHBOARD_DIR",
    "factory-dash-home-symlink": "is a home directory or above one",
    "above-factory-dash-home": "is a home directory or above one",
    "factory-dash-home": "is a home directory or above one",
    "system-home": "is a home directory or above one",
}


@pytest.mark.parametrize("case", list(REPLAY_REFUSALS))
def test_install_refuses_an_unsafe_replay_root(
        node: Node, app: HTTPServer, direct: Direct, replay_base: Path, case: str) -> None:
    keys: dict[str, str] = {}
    root = replay_base / "replay"
    if case == "symlink":
        real = _replay_root(replay_base, "real")
        root.symlink_to(real, target_is_directory=True)
    elif case == "symlink-parent":
        real = replay_base / "real"
        real.mkdir()
        real.chmod(0o755)
        _replay_root(real)
        (replay_base / "link").symlink_to(real, target_is_directory=True)
        root = replay_base / "link" / "replay"
    elif case == "missing":
        pass
    elif case == "file":
        root.write_bytes(b"nope")
    elif case in ("group-writable", "world-writable", "unreadable"):
        _replay_root(replay_base).chmod(
            {"group-writable": 0o775, "world-writable": 0o757, "unreadable": 0o700}[case])
    elif case == "parent-unsearchable":
        _replay_root(replay_base)
        replay_base.chmod(0o744)
    elif case == "dashboard-dir":
        keys["DASHBOARD_DIR"] = str(_replay_root(replay_base))
    elif case == "inside-dashboard-dir":
        dashboard = replay_base / "dashboard"
        dashboard.mkdir()
        dashboard.chmod(0o755)
        root = _replay_root(dashboard)
        keys["DASHBOARD_DIR"] = str(dashboard)
    elif case == "contains-dashboard-dir":
        keys["DASHBOARD_DIR"] = str(_replay_root(replay_base) / BOT)
    elif case in ("dashboard-dir-symlink-inside", "dashboard-dir-symlink-above"):
        target = _replay_root(replay_base) / BOT
        if case.endswith("above"):
            target = replay_base
        (replay_base / "dashboard").symlink_to(target, target_is_directory=True)
        keys["DASHBOARD_DIR"] = str(replay_base / "dashboard")
    elif case in ("above-factory-dash-home", "factory-dash-home", "factory-dash-home-symlink"):
        _replay_root(replay_base)
        home = root / BOT / "home" if case == "above-factory-dash-home" else root
        if case == "factory-dash-home-symlink":
            home = replay_base / "home"
            home.symlink_to(root, target_is_directory=True)
        (node.bin / "factory-dash.exists").write_text(str(os.getuid()), encoding="utf-8")
        (node.bin / "factory-dash.home").write_text(str(home), encoding="utf-8")
    elif case == "system-home":
        home = Path("/home")
        info = home.lstat() if home.exists() else None
        if info is None or not stat.S_ISDIR(info.st_mode) or stat.S_IMODE(info.st_mode) & 0o027 != 0o005:
            pytest.skip("needs /home as a directory others can read and search but not write")
        root = home
    node.write_env(app.server_address[1], **direct.keys(DASHBOARD_REPLAY_ROOT=str(root), **keys))
    try:
        result = node.install()
    finally:
        replay_base.chmod(0o755)
    assert result.returncode == 78, result.stdout + result.stderr
    assert "DASHBOARD_REPLAY_ROOT" in result.stderr
    assert REPLAY_REFUSALS[case] in result.stderr
    assert str(replay_base) not in result.stderr
    node.assert_untouched()
    if "dashboard-dir" in case or "home" in case:
        service = _service_module()
        dashboard = keys.get("DASHBOARD_DIR", str(node.dashboard))
        with pytest.raises(service.ConfigError, match="overlap DASHBOARD_DIR|HOME"):
            service.check_replay_root(
                str(root), str(home) if "home" in case else None, service.check_root(dashboard, None))


def _service_module():
    spec = importlib.util.spec_from_file_location(
        "factory_dashboard_http", ROOT / "deploy" / "factory-dashboard-http.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_unit_and_readme_state_the_replay_root_rules() -> None:
    unit = (ROOT / "deploy" / "factory-dashboard-http.service").read_text(encoding="utf-8")
    comment = " ".join(line.lstrip("# ") for line in unit.split("[Unit]", 1)[0].splitlines())
    for rule in (
        "DASHBOARD_REPLAY_ROOT=<optional absolute replay publication root, the same string "
        "as the waiters' ORCH_REPLAY_ROOT>",
        "and, when set, the QA evidence directory and the replay root read-only",
        "The replay root bind does not grant permission either.",
        'Root provisions the tree as README "Replay root" says.',
        "install refuses (exit 78) a replay root that is missing, has a symlink component, is not a "
        "directory, is not readable and searchable by factory-dash at every level, is group- or "
        "world-writable, overlaps DASHBOARD_DIR, or is a home directory or above one.",
    ):
        assert rule in comment, rule
    assert [line for line in unit.splitlines() if line.strip() and not line.startswith("#")] == REPLAY_UNIT_LINES

    readme = " ".join((ROOT / "docs" / "architecture" / "dashboard.md").read_text(encoding="utf-8").split())
    start = readme.index("**Replay root.**")
    replay = readme[start:readme.index("The unit is sandboxed:", start)]
    assert ("`install` binds it read-only in direct mode, does no chmod, and exits 78 on each unsafe "
            "root the unit lists.") in replay
    assert "`DASHBOARD_QA_EVIDENCE_DIR` and `DASHBOARD_REPLAY_ROOT` when each is set." in readme


def _session_store(tmp_path: Path, node: Node, case: str) -> Path:
    store = tmp_path / "sessions"
    if case == "missing":
        return store
    if case == "symlink":
        target = tmp_path / "real-sessions"
        target.mkdir(mode=0o700)
        target.chmod(0o700)
        store.symlink_to(target)
        return store
    store.mkdir(mode=0o700)
    store.chmod(0o755 if case == "mode-0755" else 0o700)
    if case == "other-owner":
        (node.bin / "factory-dash.exists").touch()
    return store


@pytest.mark.parametrize("case", ["mode-0755", "missing", "symlink", "other-owner"])
def test_install_refuses_an_unsafe_session_store_before_any_change(
        tmp_path: Path, node: Node, app: HTTPServer, case: str) -> None:
    store = _session_store(tmp_path, node, case)
    node.write_env(app.server_address[1], DASHBOARD_SESSION_STORE=str(store))
    result = node.install()
    assert result.returncode == 78, result.stdout + result.stderr
    assert "DASHBOARD_SESSION_STORE" in result.stderr
    node.assert_untouched()


def test_install_refuses_a_session_store_the_new_factory_dash_would_not_own(
        tmp_path: Path, node: Node, app: HTTPServer) -> None:
    store = tmp_path / "sessions"
    store.mkdir(mode=0o700)
    store.chmod(0o700)
    (node.bin / "useradd").write_text(
        FAKE_USERADD + f'echo {os.getuid() + 1} >"$dir/factory-dash.exists"\n', encoding="utf-8")
    node.write_env(app.server_address[1], DASHBOARD_SESSION_STORE=str(store))
    result = node.install()
    assert result.returncode == 78, result.stdout + result.stderr
    assert "DASHBOARD_SESSION_STORE" in result.stderr
    assert "not owned by factory-dash" in result.stderr
    assert node.units.calls() == []
    assert not node.unit_dir.exists()
    assert not node.lib_dir.exists()


def test_install_rerun_refuses_a_session_store_opened_to_others(
        tmp_path: Path, node: Node, app: HTTPServer) -> None:
    store = tmp_path / "sessions"
    store.mkdir(mode=0o700)
    store.chmod(0o700)
    (node.bin / "factory-dash.exists").write_text(str(os.getuid()), encoding="utf-8")
    node.write_env(app.server_address[1], DASHBOARD_SESSION_STORE=str(store))
    assert node.install().returncode == 0
    calls = node.units.calls()
    store.chmod(0o755)
    result = node.install()
    assert result.returncode == 78, result.stdout + result.stderr
    assert "DASHBOARD_SESSION_STORE" in result.stderr
    assert "0700" in result.stderr
    assert node.units.calls() == calls
    assert node.units.state(HTTP_UNIT) == ("active", "enabled")


def _installed(node: Node, app: HTTPServer, env_port: int) -> None:
    node.write_env(env_port)
    installed = node.install(DASHBOARD_PROBE_ADDR=_addr(app))
    assert installed.returncode == 0, installed.stdout + installed.stderr
    node.write_static_unit()


def _installed_then_rolled_back(node: Node, app: HTTPServer, static_port: int) -> subprocess.CompletedProcess:
    _installed(node, app, static_port)
    return node.rollback()


def test_rollback_after_install_restores_the_static_server(
        node: Node, app: HTTPServer, real_static_server: int) -> None:
    result = _installed_then_rolled_back(node, app, real_static_server)
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.startswith("rolled back"), result.stdout
    assert f"127.0.0.1:{real_static_server}" in result.stdout
    assert node.units.state(STATIC_UNIT) == ("active", "enabled")
    assert node.units.state(HTTP_UNIT) == ("inactive", "disabled")
    assert _changes(node.units)[-2:] == [f"enable --now {STATIC_UNIT}", f"disable --now {HTTP_UNIT}"]
    status = _run(node.units, "status", DASHBOARD_ENV_FILE=str(node.env_file))
    assert status.returncode == 3, status.stdout + status.stderr


def test_after_rollback_settings_is_read_only(
        node: Node, app: HTTPServer, real_static_server: int) -> None:
    result = _installed_then_rolled_back(node, app, real_static_server)
    assert result.returncode == 0, result.stdout + result.stderr
    conn = http.client.HTTPConnection("127.0.0.1", real_static_server, timeout=5)
    conn.request("GET", "/api/session")
    session = conn.getresponse()
    session.read()
    assert session.status == 404, "GET /api/session must not answer 200 after rollback"
    conn.request("GET", "/")
    index = conn.getresponse()
    index.read()
    conn.close()
    assert index.getheader("Server", "").startswith("SimpleHTTP"), index.getheader("Server")


def test_rollback_leaves_http_env_app_unit_and_drop_in_in_place(
        node: Node, app: HTTPServer, real_static_server: int) -> None:
    _installed(node, app, real_static_server)
    kept = [node.env_file, node.installed_app, node.installed_unit, node.drop_in, node.static_unit]
    before = [(path.read_bytes(), path.stat().st_mtime_ns) for path in kept]
    users_before = node.user_added()
    result = node.rollback()
    assert result.returncode == 0, result.stdout + result.stderr
    assert [(path.read_bytes(), path.stat().st_mtime_ns) for path in kept] == before
    assert node.user_added() == users_before


def test_rollback_refuses_when_the_static_unit_file_is_missing(
        node: Node, real_static_server: int) -> None:
    node.write_env(real_static_server)
    _live(node.units)
    result = node.rollback()
    assert result.returncode == 1, result.stdout + result.stderr
    assert str(node.static_unit) in result.stderr
    assert node.units.calls() == []


def test_rollback_keeps_the_app_when_starting_the_static_unit_fails(
        node: Node, app: HTTPServer) -> None:
    _installed(node, app, app.server_address[1])
    node.units.fail("enable", STATIC_UNIT)
    result = node.rollback()
    assert result.returncode == 1, result.stdout + result.stderr
    assert f"enable --now {STATIC_UNIT}" in result.stderr
    assert node.units.state(HTTP_UNIT) == ("active", "enabled")
    assert f"disable --now {HTTP_UNIT}" not in node.units.calls()


def test_rollback_says_the_http_unit_is_still_enabled_when_disabling_it_fails(
        node: Node, app: HTTPServer, real_static_server: int) -> None:
    _installed(node, app, real_static_server)
    node.units.fail("disable", HTTP_UNIT)
    result = node.rollback()
    assert result.returncode == 1, result.stdout + result.stderr
    assert f"{HTTP_UNIT} is still enabled" in result.stderr
    assert node.units.state(STATIC_UNIT) == ("active", "enabled")


def test_rollback_is_3_while_the_app_still_answers(
        node: Node, app: HTTPServer, real_static_server: int) -> None:
    _installed(node, app, real_static_server)
    result = node.rollback(DASHBOARD_PROBE_ADDR=_addr(app), DASHBOARD_START_WAIT="1")
    assert result.returncode == 3, result.stdout + result.stderr
    assert result.stdout.startswith("not rolled back: "), result.stdout
    assert "Server: factory-dashboard" in result.stdout
    assert node.units.state(STATIC_UNIT) == ("active", "enabled")
    assert node.units.state(HTTP_UNIT) == ("inactive", "disabled")


def test_rollback_is_3_when_api_session_answers_200(
        node: Node, static_server: HTTPServer, real_static_server: int) -> None:
    node.write_env(real_static_server)
    node.write_static_unit()
    result = node.rollback(DASHBOARD_PROBE_ADDR=_addr(static_server), DASHBOARD_START_WAIT="1")
    assert result.returncode == 3, result.stdout + result.stderr
    assert result.stdout.startswith("not rolled back: "), result.stdout
    assert "/api/session" in result.stdout


def test_rollback_is_3_when_nothing_listens(node: Node, real_static_server: int) -> None:
    node.write_env(real_static_server)
    _live(node.units)
    node.write_static_unit()
    with reserved_port() as sock:
        addr = f"127.0.0.1:{port_of(sock)}"
        result = node.rollback(DASHBOARD_PROBE_ADDR=addr, DASHBOARD_START_WAIT="1")
    assert result.returncode == 3, result.stdout + result.stderr
    assert result.stdout.startswith("not rolled back: "), result.stdout
    assert f"nothing answers at {addr}" in result.stdout
    assert node.units.state(STATIC_UNIT) == ("active", "enabled")
    assert node.units.state(HTTP_UNIT) == ("inactive", "disabled")


def test_rollback_is_3_when_the_address_is_unknown(node: Node) -> None:
    _live(node.units)
    node.write_static_unit()
    result = node.rollback(DASHBOARD_START_WAIT="1")
    assert result.returncode == 3, result.stdout + result.stderr
    assert result.stdout.startswith("not rolled back: "), result.stdout
    assert str(node.env_file) in result.stdout
    assert node.units.state(STATIC_UNIT) == ("active", "enabled")
    assert node.units.state(HTTP_UNIT) == ("inactive", "disabled")


def test_rollback_when_already_static_is_0(node: Node, real_static_server: int) -> None:
    node.write_env(real_static_server)
    node.write_static_unit()
    result = node.rollback()
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.startswith("rolled back"), result.stdout
    assert node.units.state(STATIC_UNIT) == ("active", "enabled")
    assert node.units.state(HTTP_UNIT) == ("inactive", "disabled")


class Preview:
    def __init__(self, node: Node, root: Path) -> None:
        self.node = node
        self.root = root
        self.approved = root / "approved" / "factory-dashboard-http.py"
        self.approved.parent.mkdir()
        shutil.copyfile(APP, self.approved)
        self.set_interpreter(sys.executable)
        (node.units.dir / "calls.log").touch()

    @property
    def digest(self) -> str:
        return hashlib.sha256(self.approved.read_bytes()).hexdigest()

    def set_interpreter(self, interpreter: str, handler: Path | None = None) -> None:
        unit = self.node.installed_unit
        unit.write_text("".join(
            f"ExecStart={interpreter} -I {handler or self.node.installed_app}\n" if line.startswith("ExecStart=")
            else line for line in unit.read_text(encoding="utf-8").splitlines(keepends=True)),
            encoding="utf-8")
        self.set_process(interpreter.encode(), b"-I", bytes(self.node.installed_app))

    def set_process(self, *argv: bytes) -> None:
        (self.node.proc / "42/cmdline").write_bytes(b"".join(arg + b"\0" for arg in argv))

    def env(self, **extra: str) -> dict[str, str]:
        base = {k: v for k, v in os.environ.items() if not k.startswith("DASHBOARD_")}
        base.update({
            "DASHBOARD_SYSTEMCTL": str(self.node.units.path),
            "PATH": f"{self.node.bin}:{os.environ['PATH']}",
            "DASHBOARD_ENV_FILE": str(self.node.env_file),
            "DASHBOARD_UNIT_DIR": str(self.node.unit_dir),
            "DASHBOARD_LIB_DIR": str(self.node.lib_dir),
            "DASHBOARD_PROC_DIR": str(self.node.proc),
            "DASHBOARD_RELEASE_APP": str(self.approved), **extra})
        return base

    def run(self, digest: str | None = None, *, verb: str = "refresh-preview",
            **env: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            ["bash", str(SERVICE), verb, digest or self.digest],
            env=self.env(**env), capture_output=True, text=True, timeout=60)

    def snapshot(self) -> dict:
        log = self.node.units.dir / "calls.log"
        return {p: (p.lstat().st_uid, p.lstat().st_gid, p.lstat().st_mode, p.lstat().st_mtime_ns,
                    p.read_bytes() if p.is_file() and not p.is_symlink() and os.access(p, os.R_OK)
                    else None)
                for p in self.root.rglob("*") if p != log}

    def assert_read_only(self, before: dict) -> None:
        assert self.snapshot() == before
        assert {call.split()[0] for call in self.node.units.calls()} <= {"is-active", "is-enabled", "show"}


@pytest.fixture
def preview(deployed: Node, tmp_path: Path) -> Preview:
    return Preview(deployed, tmp_path)


def _sha12(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()[:12]


def test_refresh_preview_rehearses_the_stale_handler_and_changes_nothing(
        preview: Preview, app: Listener) -> None:
    node = preview.node
    node.installed_app.write_bytes(b"# 79925c3d handler without QA run detail\n")
    old = _sha12(node.installed_app)
    app.status = 404
    before = preview.snapshot()
    result = preview.run()
    assert result.returncode == 0, result.stdout + result.stderr
    info = node.installed_app.stat()
    assert f"owner {info.st_uid}:{info.st_gid} mode {stat.S_IMODE(info.st_mode):04o}" in result.stdout
    assert "qa detail: route absent (older handler, direct mode off or GitHub actions off)" in result.stdout
    assert result.stdout.splitlines()[-1] == f"would refresh: installed {old} -> approved {preview.digest[:12]}"
    preview.assert_read_only(before)
    assert node.units.state(HTTP_UNIT) == ("active", "enabled")
    assert node.units.state(STATIC_UNIT) == ("inactive", "enabled")
    assert {path for _, path, _ in app.requests} == {"/", "/api/qa/runs/" + "0" * 32}
    assert not any("Cookie" in headers for _, _, headers in app.requests)

    app.status = 401
    result = preview.run()
    assert result.returncode == 0, result.stdout + result.stderr
    assert "qa detail: present (denied without a session)" in result.stdout
    preview.assert_read_only(before)


@pytest.fixture
def drawer(tmp_path: Path):
    from tests.test_qa_dashboard_lane import _load_lane

    lane = _load_lane()
    spec = importlib.util.spec_from_file_location("factory_dashboard_http_rehearsal", APP)
    handler = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(handler)
    fixture = lane.SessionDrawer(handler, tmp_path / "session-drawer", time.time())
    fixture.lane = lane
    threading.Thread(target=fixture.server.serve_forever, daemon=True).start()
    yield fixture
    fixture.stop()
    for server in (fixture.server, fixture.server.github):
        server.shutdown()
        server.server_close()


def test_refresh_rehearsal_tells_a_denied_probe_from_a_broken_feature(preview: Preview, drawer) -> None:
    from tests.test_qa_dashboard_lane import _Browser

    address = _addr(drawer.server)
    preview.node.installed_app.write_bytes(b"# 79925c3d handler without QA run detail\n")
    detail = f"/api/qa/runs/{drawer.qa_run}"
    browser = _Browser(f"http://{address}")
    assert json.loads(browser.call(detail, address_bar=True)[1]) == {"error": "no-session"}
    browser.sign_in(drawer.lane)
    assert browser.json("/api/session")[1]["qa_detail"] is True

    db = drawer.run / "orch.db"
    db.chmod(0)
    try:
        result = preview.run(DASHBOARD_PROBE_ADDR=address)
        broken = browser.call(detail, address_bar=True)
    finally:
        db.chmod(0o600)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "qa detail: present (denied without a session)" in result.stdout
    assert broken == (503, b'{"error": "unavailable"}')

    result = preview.run(DASHBOARD_PROBE_ADDR=address)
    assert "qa detail: present (denied without a session)" in result.stdout
    status, body = browser.call(detail, address_bar=True)
    assert status == 200, body
    assert len(json.loads(body)["lanes"]) == 2


def _wrong_digest(p: Preview) -> str:
    return "0" * 64


def _symlinked_source(p: Preview) -> None:
    real = p.root / "real.py"
    shutil.copyfile(p.approved, real)
    p.approved.unlink()
    p.approved.symlink_to(real)


def _unreadable_source(p: Preview) -> str:
    digest = p.digest
    p.approved.chmod(0)
    return digest


def _destination_symlink(p: Preview) -> None:
    real = p.root / "elsewhere.py"
    shutil.copyfile(p.node.installed_app, real)
    p.node.installed_app.unlink()
    p.node.installed_app.symlink_to(real)


def _uncompilable_source(p: Preview) -> None:
    p.approved.write_text("def (:\n")


def _pinned_older_build(p: Preview) -> None:
    p.node.installed_app.write_bytes(b"held handler")
    pin = p.node.lib_dir / "release-pin"
    pin.write_text(f"sha256={hashlib.sha256(b'held handler').hexdigest()}\nreason=QA hold\n")


STALE = b"# 79925c3d handler without QA run detail\n"


def _other_handler(p: Preview) -> Path:
    p.node.installed_app.write_bytes(STALE)
    other = p.root / "other" / "factory-dashboard-http.py"
    other.parent.mkdir()
    shutil.copyfile(p.approved, other)
    return other


def _unit_runs_other_handler(p: Preview) -> None:
    p.set_interpreter(sys.executable, _other_handler(p))


def _process_runs_other_handler(p: Preview) -> None:
    p.set_process(sys.executable.encode(), b"-I", bytes(_other_handler(p)))


def _service_runs_other_handler(p: Preview) -> None:
    _unit_runs_other_handler(p)
    p.set_process(sys.executable.encode(), b"-I", bytes(p.root / "other" / "factory-dashboard-http.py"))


def _wrapped_handler(p: Preview) -> list[str]:
    """Python runs other.py, which ignores the installed app it is given as an argument."""
    p.node.installed_app.write_bytes(STALE)
    other = p.root / "other.py"
    other.write_text("import sys\n")
    return [sys.executable, "-I", str(other), str(p.node.installed_app)]


def _unit_wraps_handler(p: Preview) -> None:
    unit = p.node.installed_unit
    unit.write_text("".join(
        f"ExecStart={' '.join(_wrapped_handler(p))}\n" if line.startswith("ExecStart=") else line
        for line in unit.read_text(encoding="utf-8").splitlines(keepends=True)), encoding="utf-8")


def _process_wraps_handler(p: Preview) -> None:
    (p.node.proc / "42/cmdline").write_bytes("\0".join(_wrapped_handler(p)).encode() + b"\0")


def _service_wraps_handler(p: Preview) -> None:
    _unit_wraps_handler(p)
    _process_wraps_handler(p)


def _process_runs_module(p: Preview) -> None:
    p.node.installed_app.write_bytes(STALE)
    p.set_process(sys.executable.encode(), b"-m", b"http.server", bytes(p.node.installed_app))


def _echo_interpreter(p: Preview) -> None:
    """An executable that exits 0 and prints its arguments without compiling anything."""
    echo = p.root / "echo"
    echo.write_text('#!/bin/sh\necho "$@"\n')
    echo.chmod(0o755)
    p.set_interpreter(str(echo))


def _echo_interpreter_on_stale_handler(p: Preview) -> None:
    p.node.installed_app.write_bytes(b"# old\n")
    _echo_interpreter(p)


def _echo_interpreter_on_uncompilable_source(p: Preview) -> None:
    _echo_interpreter_on_stale_handler(p)
    _uncompilable_source(p)


def _process_runs_handler_with_other_executable(p: Preview) -> None:
    p.set_process(b"/usr/bin/tail", bytes(p.node.installed_app))


def _process_runs_handler_with_relative_interpreter(p: Preview) -> None:
    p.set_process(b"python3", b"-I", bytes(p.node.installed_app))


REFUSALS = {
    "wrong-digest": (_wrong_digest, "approved source"),
    "symlinked-source": (_symlinked_source, "approved source"),
    "unreadable-source": (_unreadable_source, "approved source"),
    "destination-missing": (lambda p: p.node.installed_app.unlink(), "destination"),
    "destination-symlink": (_destination_symlink, "destination"),
    "lib-dir-not-writable": (lambda p: p.node.lib_dir.chmod(0o555), "privileges"),
    "http-unit-inactive": (lambda p: p.node.units.set(HTTP_UNIT, active="inactive"), "active service"),
    "http-unit-disabled": (lambda p: p.node.units.set(HTTP_UNIT, enabled="disabled"), "active service"),
    "static-unit-active": (lambda p: p.node.units.set(STATIC_UNIT, active="active"), "active service"),
    "unit-file-missing": (lambda p: p.node.installed_unit.unlink(), "runtime"),
    "interpreter-missing": (lambda p: p.set_interpreter("/nonexistent/python3"), "runtime"),
    "source-does-not-compile": (_uncompilable_source, "runtime"),
    "process-stale": (lambda p: p.node.units.process("@1"), "identity"),
    "pin-holds-other-build": (_pinned_older_build, "identity"),
    "unit-runs-other-handler": (_unit_runs_other_handler, "destination"),
    "process-runs-other-handler": (_process_runs_other_handler, "destination"),
    "service-runs-other-handler": (_service_runs_other_handler, "destination"),
    "unit-wraps-handler": (_unit_wraps_handler, "destination"),
    "process-wraps-handler": (_process_wraps_handler, "destination"),
    "service-wraps-handler": (_service_wraps_handler, "destination"),
    "process-runs-module": (_process_runs_module, "destination"),
    "interpreter-not-python": (_echo_interpreter_on_stale_handler, "runtime"),
    "interpreter-not-python-uncompilable": (_echo_interpreter_on_uncompilable_source, "runtime"),
    "interpreter-not-python-current": (_echo_interpreter, "runtime"),
    "process-other-executable": (_process_runs_handler_with_other_executable, "destination"),
    "process-relative-interpreter": (_process_runs_handler_with_relative_interpreter, "destination"),
}


@pytest.mark.parametrize("case", REFUSALS)
def test_refresh_preview_refuses_unsupported_conditions_without_mutation(
        preview: Preview, case: str) -> None:
    arrange, check = REFUSALS[case]
    digest = arrange(preview)
    before = preview.snapshot()
    try:
        result = preview.run(digest)
        assert result.returncode == 3, result.stdout + result.stderr
        lines = result.stdout.splitlines()
        assert lines[-2].startswith(f"refused: {check}: "), result.stdout
        assert lines[-1].startswith("next: ")
        preview.assert_read_only(before)
    finally:
        preview.node.lib_dir.chmod(0o755)
    assert preview.node.units.state(HTTP_UNIT)[1] == ("disabled" if case == "http-unit-disabled" else "enabled")


def test_refresh_preview_refusal_names_restart_for_a_stale_process(preview: Preview) -> None:
    preview.node.units.process("@1")
    result = preview.run()
    assert result.returncode == 3
    assert result.stdout.splitlines()[-1] == "next: dashboard-http-service.sh restart"


def test_refresh_preview_is_a_noop_on_a_verified_current_deployment(preview: Preview) -> None:
    before = preview.snapshot()
    result = preview.run()
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.splitlines()[-1] == f"no-op: verified current {preview.digest[:12]}"
    preview.assert_read_only(before)


def test_refresh_preview_is_a_noop_when_compiling_the_approved_source_warns(preview: Preview) -> None:
    """A SyntaxWarning on stderr is a diagnostic, not part of the compiled digest."""
    with preview.approved.open("a", encoding="utf-8") as f:
        f.write('DIGITS = "\\d+"\nassert (DIGITS, 1)\n')
    shutil.copyfile(preview.approved, preview.node.installed_app)
    preview.node.units.process(f"@{int(preview.node.installed_app.stat().st_ctime) + 60}")
    assert preview.node.verify(0, "verified current", DASHBOARD_RELEASE_APP=str(preview.approved))
    before = preview.snapshot()
    result = preview.run()
    assert result.returncode == 0, result.stdout + result.stderr
    assert "SyntaxWarning" in result.stderr
    assert result.stdout.splitlines()[-1] == f"no-op: verified current {preview.digest[:12]}"
    preview.assert_read_only(before)


def test_refresh_preview_refuses_an_interpreter_that_exits_nonzero_after_compiling(
        preview: Preview, tmp_path: Path) -> None:
    shim = tmp_path / "python-fails"
    shim.write_text(f'#!/bin/sh\n{sys.executable} "$@"\nexit 1\n')
    shim.chmod(0o755)
    preview.set_interpreter(str(shim))
    before = preview.snapshot()
    result = preview.run()
    assert result.returncode == 3, result.stdout + result.stderr
    lines = result.stdout.splitlines()
    assert lines[-2].startswith(f"refused: runtime: {shim} did not compile "), result.stdout
    preview.assert_read_only(before)


def test_refresh_preview_runs_no_handler_code(preview: Preview, tmp_path: Path) -> None:
    marker = tmp_path / "ran"
    preview.approved.write_text(f"open({str(marker)!r}, 'w').write('ran')\n", encoding="utf-8")
    log = tmp_path / "interpreter.log"
    shim = tmp_path / "python-shim"
    shim.write_text(f'#!/bin/sh\nprintf "%s\\n" "$1 $2 $3 $4" >>{log}\nexec {sys.executable} "$@"\n')
    shim.chmod(0o755)
    preview.set_interpreter(str(shim))
    result = preview.run()
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.splitlines()[-1].startswith("would refresh: ")
    assert not marker.exists()
    assert log.read_text().splitlines() == ["-I -S -B -c"]


def test_refresh_preview_refuses_a_handler_replaced_during_the_preview(preview: Preview) -> None:
    (preview.node.units.dir / "replacement.is-active").write_bytes(STALE)
    result = preview.run()
    assert result.returncode == 3, result.stdout + result.stderr
    lines = result.stdout.splitlines()
    assert lines[-2].startswith("refused: identity: "), result.stdout
    assert lines[-1] == "next: rerun dashboard-http-service.sh refresh-preview after deployment finishes"
    assert not any(line.startswith(("no-op", "would refresh")) for line in lines)


@pytest.mark.parametrize("suffix", ["", "/", "//", "/."])
def test_refresh_preview_refuses_a_symlinked_installation_directory(preview: Preview, suffix: str) -> None:
    preview.node.installed_app.write_bytes(STALE)
    link = preview.root / "lib-link"
    link.symlink_to(preview.node.lib_dir)
    before = preview.snapshot()
    result = preview.run(DASHBOARD_LIB_DIR=f"{link}{suffix}")
    assert result.returncode == 3, result.stdout + result.stderr
    assert result.stdout.splitlines()[-2].startswith("refused: destination: "), result.stdout
    preview.assert_read_only(before)


def test_refresh_preview_accepts_a_trailing_slash_on_a_real_installation_directory(
        preview: Preview) -> None:
    preview.node.installed_app.write_bytes(STALE)
    result = preview.run(DASHBOARD_LIB_DIR=f"{preview.node.lib_dir}/")
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.splitlines()[-1].startswith("would refresh: ")


@pytest.mark.parametrize("stale", [True, False])
@pytest.mark.parametrize("pin", ["sha256={}\n", "sha256={}\r\n", "sha256={}", "reason=hold\r\nsha256={}\r\n"])
def test_refresh_preview_honours_a_pin_of_the_approved_build(
        preview: Preview, stale: bool, pin: str) -> None:
    if stale:
        preview.node.installed_app.write_bytes(STALE)
    old = _sha12(preview.node.installed_app)
    (preview.node.lib_dir / "release-pin").write_bytes(pin.format(preview.digest.upper()).encode())
    before = preview.snapshot()
    result = preview.run()
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.splitlines()[-1] == (
        f"would refresh: installed {old} -> approved {preview.digest[:12]}" if stale
        else f"no-op: verified current {preview.digest[:12]}")
    preview.assert_read_only(before)


def test_refresh_preview_runtime_check_writes_no_bytecode_or_runs_site_hooks(preview: Preview) -> None:
    venv = preview.node.lib_dir / "venv"
    subprocess.run([sys.executable, "-m", "venv", "--without-pip", str(venv)], check=True)
    site = next(venv.glob("lib/python3*/site-packages"))
    (site / "hook.py").write_text("x = 1\n")
    (site / "hook.pth").write_text("import hook\n")
    preview.set_interpreter(str(venv / "bin" / "python"))
    before = preview.snapshot()
    result = preview.run()
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.splitlines()[-1] == f"no-op: verified current {preview.digest[:12]}"
    preview.assert_read_only(before)


@pytest.fixture
def stale(preview: Preview) -> Preview:
    node = preview.node
    node.installed_app.write_bytes(STALE)
    node.installed_app.chmod(0o640)
    sec, ns = divmod(node.installed_app.stat().st_ctime_ns, 10**9)
    node.units.process(f"@{sec}.{ns:09d}")
    node.units.set("factory-poller.service", active="active", enabled="enabled")
    node.drop_in.parent.mkdir()
    node.drop_in.write_text("[Service]\nPrivateTmp=true\n")
    (node.lib_dir / "sibling").write_text("keep")
    return preview


def _permissions(path: Path) -> tuple[int, int, int]:
    info = path.stat()
    return info.st_uid, info.st_gid, stat.S_IMODE(info.st_mode)


def _surroundings(p: Preview) -> dict:
    node = p.node
    snapshot = p.snapshot()
    for path in (node.installed_app, node.installed_app.with_suffix(".py.previous")):
        snapshot.pop(path, None)
    snapshot[node.lib_dir] = _permissions(node.lib_dir)
    return {path: data for path, data in snapshot.items() if not path.is_relative_to(node.units.dir)}


def _assert_no_static_fallback(node: Node, result: subprocess.CompletedProcess) -> None:
    output = result.stdout + result.stderr
    assert "SENTINEL" not in output
    assert all(call == f"restart {HTTP_UNIT}" for call in _changes(node.units)), _changes(node.units)
    assert node.units.state(STATIC_UNIT)[0] == "inactive"
    for temp in node.lib_dir.glob(".factory-dashboard-http.py.*"):
        assert str(temp) in output, f"unexpected leftover temp file: {temp}"


def _install_mv_fault(node: Node, target: Path, nth: int = 1) -> None:
    real = shutil.which("mv")
    assert real is not None
    marker = node.bin / "mv.fault"
    marker.write_text(f"{target}\n{nth}\n", encoding="utf-8")
    counter = node.units.dir / "fault.mv.count"
    shim = node.bin / "mv"
    shim.write_text(
        "#!/usr/bin/env bash\n"
        f'{{ IFS= read -r target; IFS= read -r nth; }} <"{marker}"\n'
        'if [[ "${@: -1}" == "$target" ]]; then\n'
        f'    count=0; [[ -f "{counter}" ]] && IFS= read -r count <"{counter}"\n'
        '    ((count += 1))\n'
        f'    printf "%s\\n" "$count" >"{counter}"\n'
        '    if (( count == nth )); then\n'
        '        echo "injected mv failure" >&2\n'
        '        exit 1\n'
        '    fi\n'
        'fi\n'
        f'exec "{real}" "$@"\n',
        encoding="utf-8")
    shim.chmod(0o755)


def _install_cat_fault(node: Node, target: Path, mode: str, nth: int = 1) -> None:
    real = shutil.which("cat")
    assert real is not None
    marker = node.bin / "cat.fault"
    marker.write_text(f"{mode}\n{target}\n{nth}\n", encoding="utf-8")
    counter = node.units.dir / "fault.cat.count"
    shim = node.bin / "cat"
    shim.write_text(
        "#!/usr/bin/env bash\n"
        f'{{ IFS= read -r mode; IFS= read -r target; IFS= read -r nth; }} <"{marker}"\n'
        'if [[ "${@: -1}" == "$target" ]]; then\n'
        f'    count=0; [[ -f "{counter}" ]] && IFS= read -r count <"{counter}"\n'
        '    ((count += 1))\n'
        f'    printf "%s\\n" "$count" >"{counter}"\n'
        '    if (( count == nth )); then\n'
        '        if [[ "$mode" == corrupt ]]; then\n'
        '            printf "# corrupted staged handler\\n"\n'
        '            exit 0\n'
        '        fi\n'
        '        echo "injected cat failure" >&2\n'
        '        exit 1\n'
        '    fi\n'
        'fi\n'
        f'exec "{real}" "$@"\n',
        encoding="utf-8")
    shim.chmod(0o755)


def _install_chmod_rewrite(node: Node, pattern: str, rewrite_path: Path, content: bytes,
                           nth: int = 1) -> None:
    real = shutil.which("chmod")
    assert real is not None
    marker = node.bin / "chmod.fault"
    marker.write_text(f"{pattern}\n{nth}\n{rewrite_path}\n", encoding="utf-8")
    payload = node.bin / "chmod.payload"
    payload.write_bytes(content)
    counter = node.units.dir / "fault.chmod.count"
    shim = node.bin / "chmod"
    shim.write_text(
        "#!/usr/bin/env bash\n"
        f'"{real}" "$@"\n'
        'rc=$?\n'
        f'{{ IFS= read -r pattern; IFS= read -r nth; IFS= read -r rewrite_path; }} <"{marker}"\n'
        'if [[ "${@: -1}" == $pattern ]]; then\n'
        f'    count=0; [[ -f "{counter}" ]] && IFS= read -r count <"{counter}"\n'
        '    ((count += 1))\n'
        f'    printf "%s\\n" "$count" >"{counter}"\n'
        '    if (( count == nth )); then\n'
        f'        cp -- "{payload}" "$rewrite_path"\n'
        '    fi\n'
        'fi\n'
        'exit "$rc"\n',
        encoding="utf-8")
    shim.chmod(0o755)


def _assert_live_and_isolated(node: Node, restarts: int) -> None:
    assert _changes(node.units) == [f"restart {HTTP_UNIT}"] * restarts
    assert node.units.state(HTTP_UNIT) == ("active", "enabled")
    assert node.units.state(STATIC_UNIT) == ("inactive", "enabled")
    assert node.units.state("factory-poller.service") == ("active", "enabled")
    assert node.user_added() == []
    assert node._verb("status", SERVICE).returncode == 0


@pytest.mark.parametrize("client_id", [None, "", "SENTINEL-client"])
def test_refresh_replaces_only_the_handler_atomically_and_preserves_state(
        stale: Preview, app: Listener, client_id: str | None) -> None:
    node = stale.node
    node.write_env(app.server_port, DASHBOARD_DB_PATH="/SENTINEL", DASHBOARD_FACTORY_DIR="/factory",
                   DASHBOARD_GITHUB_CLIENT_ID=client_id)
    app.status = 403 if client_id else 404
    installed = node.installed_app
    previous = installed.with_suffix(".py.previous")
    before = _surroundings(stale)
    permissions = _permissions(installed)
    with installed.open("rb") as old:
        result = stale.run(stale.digest.upper(), verb="refresh")
        assert result.returncode == 0, result.stdout + result.stderr
        assert old.read() == STALE
        assert os.fstat(old.fileno()).st_ino != installed.stat().st_ino
    assert "SENTINEL" not in result.stdout + result.stderr
    assert f"refreshed: {_sha12(previous)} -> {stale.digest[:12]}" in result.stdout
    assert installed.read_bytes() == stale.approved.read_bytes()
    assert previous.read_bytes() == STALE
    assert _permissions(installed) == _permissions(previous) == permissions
    assert _surroundings(stale) == before
    paths = [path for _, path, _ in app.requests]
    detail = "/api/qa/runs/" + "0" * 32
    assert paths.count(detail) == (2 if client_id else 1)
    assert "/" in paths[paths.index(detail) + 1:]
    _assert_live_and_isolated(node, 1)
    node.verify(0, "verified current", DASHBOARD_RELEASE_APP=str(stale.approved))


def test_refresh_noop_and_preflight_refusal_mutate_nothing(preview: Preview) -> None:
    node = preview.node
    inode = node.installed_app.stat().st_ino
    before = preview.snapshot()
    result = preview.run(verb="refresh")
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.splitlines()[-1] == f"no-op: verified current {preview.digest[:12]}"
    assert node.installed_app.stat().st_ino == inode
    preview.assert_read_only(before)
    assert preview.run("0" * 64, verb="refresh").returncode == 3
    preview.assert_read_only(before)
    node.installed_app.write_bytes(STALE)
    before = preview.snapshot()
    assert preview.run(verb="refresh", DASHBOARD_START_WAIT="invalid").returncode == 3
    preview.assert_read_only(before)
    node.units.set(STATIC_UNIT, active="active")
    before = preview.snapshot()
    assert preview.run(verb="refresh").returncode == 3
    preview.assert_read_only(before)


@pytest.mark.parametrize("verb", ["refresh-preview", "refresh"])
@pytest.mark.parametrize("problem", ["missing", "unreadable", "invalid"])
def test_refresh_refuses_bad_env_even_with_probe_override(
        stale: Preview, app: Listener, verb: str, problem: str) -> None:
    node = stale.node
    if problem == "missing":
        node.env_file.unlink()
    elif problem == "unreadable":
        node.env_file.chmod(0)
        if os.access(node.env_file, os.R_OK):
            pytest.skip("process can read mode 0000")
    else:
        node.env_file.write_bytes(b"DASHBOARD_GITHUB_CLIENT_ID=SENTINEL\0")
    node.installed_app.with_suffix(".py.previous").write_bytes(b"keep")
    before = stale.snapshot()
    result = stale.run(verb=verb, DASHBOARD_PROBE_ADDR=_addr(app))
    assert result.returncode == 3, result.stdout + result.stderr
    assert "refused: environment:" in result.stdout
    assert "SENTINEL" not in result.stdout + result.stderr
    stale.assert_read_only(before)


@pytest.mark.parametrize("kind", ["symlink", "directory"])
def test_refresh_refuses_unsafe_previous_copy(stale: Preview, kind: str) -> None:
    previous = stale.node.installed_app.with_suffix(".py.previous")
    if kind == "symlink":
        previous.symlink_to(stale.node.env_file)
    else:
        previous.mkdir()
    before = stale.snapshot()
    assert stale.run(verb="refresh").returncode == 3
    stale.assert_read_only(before)


def _refresh_section() -> str:
    text = (ROOT / "docs/architecture/qa.md").read_text(encoding="utf-8")
    start = text.index("\n## Refreshing the live dashboard handler\n")
    end = text.find("\n## ", start + 1)
    return " ".join(text[start:end if end != -1 else len(text)].split())


@pytest.mark.parametrize("case", ["accepted", "denied", "denied-restore-fails", "restart-fails"])
def test_refresh_probes_the_old_handler_then_the_new_one_as_the_procedure_says(
        stale: Preview, app: Listener, case: str) -> None:
    node = stale.node
    node.write_env(app.server_port, DASHBOARD_DB_PATH="/SENTINEL", DASHBOARD_FACTORY_DIR="/factory",
                   DASHBOARD_GITHUB_CLIENT_ID="SENTINEL-client")
    app.detail_statuses = [404, 401 if case == "accepted" else 404]
    if case == "denied-restore-fails":
        _install_mv_fault(node, node.installed_app, nth=2)
    if case == "restart-fails":
        (node.units.dir / f"fail-once.restart.{HTTP_UNIT}").touch()
    old = _sha12(node.installed_app)
    result = stale.run(verb="refresh")
    output = result.stdout + result.stderr
    assert "qa detail: route absent" in result.stdout
    probes = [path for _, path, _ in app.requests].count("/api/qa/runs/" + "0" * 32)
    postcheck = "refresh failed at postcheck: anonymous QA detail probe did not return 401 or 403"
    if case == "accepted":
        assert result.returncode == 0, output
        assert probes == 2
        assert node.installed_app.read_bytes() == stale.approved.read_bytes()
    elif case == "denied":
        assert result.returncode == 1, output
        assert probes == 2
        assert postcheck in result.stderr
        assert f"restored previous handler {old}; HTTP service live" in result.stderr
        assert node.installed_app.read_bytes() == STALE
    elif case == "denied-restore-fails":
        assert result.returncode == 6, output
        assert probes == 2
        assert postcheck in result.stderr
        assert "RECOVERY FAILED at restore-swap" in result.stderr
        assert node.installed_app.read_bytes() == stale.approved.read_bytes()
    else:
        assert result.returncode == 1, output
        assert probes == 1
        assert "refresh failed at restart:" in result.stderr
        assert postcheck not in result.stderr
        assert f"restored previous handler {old}; HTTP service live" in result.stderr

    doc = _refresh_section()
    assert "send one anonymous" not in doc
    assert "restores the previous handler and exits 1" not in doc
    assert "1 means it did not" not in doc
    for fact in ("describes the handler that is running before the refresh",
                 "`DASHBOARD_DB_PATH` and `DASHBOARD_GITHUB_CLIENT_ID`",
                 "probes again after the restart",
                 "anonymous QA detail probe did not return 401 or 403",
                 "tries to restore the previous handler",
                 "exits 1 when the restore brings the previous handler back live",
                 "exits 6 when the restore fails",
                 "`RECOVERY FAILED at restore-<step>`",
                 "`refresh failed at <step>`"):
        assert fact in doc, f"refresh procedure is missing {fact!r}"


def test_refresh_procedure_rehearses_the_current_client_on_the_held_qa_run() -> None:
    doc = _refresh_section()
    for fact in ("`/session-drawer/`", "/ticket.html#t=maxharris1%2Ffactory%237", "`#qa-proof`",
                 "`qa-2 · ac-2`", "scripts/verify_dashboard.py",
                 "skills/factory/verify-factory/features/dashboard-qa-run.md"):
        assert fact in doc, f"client rehearsal is missing {fact!r}"


@pytest.mark.parametrize("failure", [None, "restart", "stale-process", "both-restarts"])
def test_refresh_recovers_manually_from_previous_copy(
        stale: Preview, app: Listener, failure: str | None) -> None:
    node = stale.node
    node.write_env(app.server_port, DASHBOARD_DB_PATH="/SENTINEL", DASHBOARD_FACTORY_DIR="/factory",
                   DASHBOARD_GITHUB_CLIENT_ID="SENTINEL-client")
    previous = node.installed_app.with_suffix(".py.previous")
    app.status = 403
    assert stale.run(verb="refresh").returncode == 0
    app.status = 404
    if failure == "restart":
        (node.units.dir / f"fail-once.restart.{HTTP_UNIT}").touch()
    elif failure == "stale-process":
        (node.units.dir / f"freeze-start-once.{HTTP_UNIT}").touch()
    elif failure == "both-restarts":
        node.units.fail("restart", HTTP_UNIT)
    old = hashlib.sha256(STALE).hexdigest()
    result = stale.run(old, verb="refresh", DASHBOARD_RELEASE_APP=str(previous))
    if failure:
        assert node.installed_app.read_bytes() == stale.approved.read_bytes()
        assert previous.read_bytes() == STALE
        _assert_no_static_fallback(node, result)
        if failure == "both-restarts":
            assert result.returncode == 6, result.stdout + result.stderr
            backup, = node.lib_dir.glob(".factory-dashboard-http.py.copy.*")
            assert f"next: inspect {backup}" in result.stderr
            assert backup.read_bytes() == stale.approved.read_bytes()
            return
        assert result.returncode == 1, result.stdout + result.stderr
        _assert_live_and_isolated(node, 3)
        return
    assert result.returncode == 0, result.stdout + result.stderr
    assert node.installed_app.read_bytes() == STALE
    assert previous.read_bytes() == stale.approved.read_bytes()
    _assert_live_and_isolated(node, 2)
    original = stale.root / "original.py"
    original.write_bytes(STALE)
    node.verify(0, "verified current", DASHBOARD_RELEASE_APP=str(original))


@pytest.mark.parametrize("failure", ["restart", "stale-process", "missing-route", "inactive-after-restart"])
def test_refresh_restores_previous_handler_on_restart_and_postcheck_failure(
        stale: Preview, app: Listener, failure: str) -> None:
    node = stale.node
    extra_env: dict[str, str] = {}
    if failure == "restart":
        (node.units.dir / f"fail-once.restart.{HTTP_UNIT}").touch()
    elif failure == "stale-process":
        (node.units.dir / f"freeze-start-once.{HTTP_UNIT}").touch()
    elif failure == "inactive-after-restart":
        (node.units.dir / f"inactive-after-restart-once.{HTTP_UNIT}").touch()
        extra_env["DASHBOARD_START_WAIT"] = "1"
    else:
        app.status = 404
        node.write_env(app.server_port, DASHBOARD_DB_PATH="/SENTINEL", DASHBOARD_FACTORY_DIR="/factory",
                       DASHBOARD_GITHUB_CLIENT_ID="SENTINEL-client")
        (node.lib_dir / "release-pin").write_text(f"sha256={stale.digest}\n")
    before = _surroundings(stale)
    old = _sha12(node.installed_app)
    permissions = _permissions(node.installed_app)
    result = stale.run(verb="refresh", **extra_env)
    assert result.returncode == 1, result.stdout + result.stderr
    step = "restart" if failure == "restart" else "postcheck"
    assert f"refresh failed at {step}:" in result.stderr
    if failure == "inactive-after-restart":
        assert f"refresh failed at postcheck: {HTTP_UNIT} is inactive" in result.stderr
    assert f"restored previous handler {old}; HTTP service live" in result.stderr
    _assert_no_static_fallback(node, result)
    assert node.installed_app.read_bytes() == STALE
    assert _permissions(node.installed_app) == permissions
    assert _surroundings(stale) == before
    _assert_live_and_isolated(node, 2)
    previous = node.installed_app.with_suffix(".py.previous")
    assert previous.read_bytes() == STALE
    meta = stale.root / "old-pin"
    meta.write_text(f"sha256={hashlib.sha256(STALE).hexdigest()}\n")
    node.verify(0, "verified current", DASHBOARD_RELEASE_APP=str(previous),
                DASHBOARD_RELEASE_PIN_FILE=str(meta))


@pytest.mark.parametrize("fault", [
    "stage",
    "meta",
    "backup-copy",
    "changed-before-backup",
    "changed-during-staging",
    "backup-rename",
    "swap",
])
def test_refresh_fault_before_replacement_preserves_handler(
        stale: Preview, app: Listener, fault: str) -> None:
    node = stale.node
    node.write_env(app.server_port, DASHBOARD_GITHUB_CLIENT_ID="SENTINEL-client")
    previous = node.installed_app.with_suffix(".py.previous")
    prior_previous = b"# prior previous build\n"
    previous.write_bytes(prior_previous)
    old = _sha12(node.installed_app)
    old_inode = node.installed_app.stat().st_ino
    permissions = _permissions(node.installed_app)
    extra_env: dict[str, str] = {}
    ro_tmp: Path | None = None
    external_edit = b"# external edit during staging\n"

    if fault == "stage":
        _install_cat_fault(node, stale.approved, "corrupt")
    elif fault == "meta":
        ro_tmp = stale.root / "ro-tmp"
        ro_tmp.mkdir()
        ro_tmp.chmod(0o555)
        extra_env["TMPDIR"] = str(stale.root / "missing-tmp" if os.access(ro_tmp, os.W_OK) else ro_tmp)
    elif fault == "backup-copy":
        _install_cat_fault(node, node.installed_app, "fail")
    elif fault == "changed-before-backup":
        _install_chmod_rewrite(node, "*.staged.*", node.installed_app, external_edit)
    elif fault == "changed-during-staging":
        _install_chmod_rewrite(node, "*.copy.*", node.installed_app, external_edit)
    elif fault == "backup-rename":
        _install_mv_fault(node, previous)
    elif fault == "swap":
        _install_mv_fault(node, node.installed_app)

    before = _surroundings(stale)
    try:
        result = stale.run(verb="refresh", **extra_env)
    finally:
        if ro_tmp is not None:
            ro_tmp.chmod(0o755)

    assert result.returncode == 1, result.stdout + result.stderr
    expected_prefix = {
        "stage": "refresh failed at stage:",
        "meta": "refresh failed at stage:",
        "backup-copy": "refresh failed at backup:",
        "changed-before-backup": f"refresh failed at backup: cannot copy {node.installed_app}",
        "backup-rename": "refresh failed at backup:",
        "changed-during-staging": f"refresh failed at swap: {node.installed_app} changed during staging",
        "swap": f"refresh failed at swap: cannot replace {node.installed_app}",
    }[fault]
    assert expected_prefix in result.stderr, result.stderr
    changed = fault in ("changed-before-backup", "changed-during-staging")
    assert (f"previous handler {old} unchanged" in result.stderr) == (node.installed_app.read_bytes() == STALE)
    if changed:
        assert "unchanged" not in result.stderr, result.stderr
        assert f"refresh skipped replacement; {HTTP_UNIT} not restarted" in result.stderr, result.stderr
        assert node.installed_app.read_bytes() == external_edit
    else:
        assert f"previous handler {old} unchanged; {HTTP_UNIT} not restarted" in result.stderr, result.stderr
        assert node.installed_app.read_bytes() == STALE
        assert node.installed_app.stat().st_ino == old_inode
        assert _permissions(node.installed_app) == permissions
    if fault in ("stage", "meta", "backup-copy", "changed-before-backup", "backup-rename"):
        assert previous.read_bytes() == prior_previous
    else:
        assert previous.read_bytes() == STALE
    if ro_tmp is not None:
        ro_tmp.chmod(0o555)
    try:
        assert _surroundings(stale) == before
    finally:
        if ro_tmp is not None:
            ro_tmp.chmod(0o755)
    _assert_no_static_fallback(node, result)
    _assert_live_and_isolated(node, 0)


@pytest.mark.parametrize("fault", [
    "restore-swap",
    "restore-restart",
    "restore-postcheck",
    "restore-postcheck-inactive",
])
def test_refresh_reports_failed_recovery_accurately(
        stale: Preview, app: Listener, fault: str) -> None:
    node = stale.node
    node.write_env(app.server_port, DASHBOARD_GITHUB_CLIENT_ID="SENTINEL-client")
    previous = node.installed_app.with_suffix(".py.previous")

    if fault == "restore-swap":
        (node.units.dir / f"fail-once.restart.{HTTP_UNIT}").touch()
        _install_mv_fault(node, node.installed_app, nth=2)
        expected_disk = stale.approved.read_bytes()
        expected_step = "restore-swap"
        expected_restarts = 1
    elif fault == "restore-restart":
        node.units.fail("restart", HTTP_UNIT)
        expected_disk = STALE
        expected_step = "restore-restart"
        expected_restarts = 2
    elif fault == "restore-postcheck":
        (node.units.dir / f"freeze-start.{HTTP_UNIT}").touch()
        expected_disk = STALE
        expected_step = "restore-postcheck"
        expected_restarts = 2
    else:
        (node.units.dir / f"inactive-after-restart.{HTTP_UNIT}").touch()
        expected_disk = STALE
        expected_step = "restore-postcheck"
        expected_restarts = 2

    result = stale.run(verb="refresh", DASHBOARD_START_WAIT="1")
    assert result.returncode == 6, result.stdout + result.stderr
    assert node.installed_app.read_bytes() == expected_disk
    actual_disk = _sha12(node.installed_app)
    actual_state = node.units.state(HTTP_UNIT)[0]
    if fault == "restore-postcheck-inactive":
        assert actual_state == "inactive"
    assert f"RECOVERY FAILED at {expected_step}:" in result.stderr, result.stderr
    assert f"on disk {actual_disk}, {HTTP_UNIT} {actual_state};" in result.stderr, result.stderr
    assert f"next: inspect {previous} and systemctl status {HTTP_UNIT}" in result.stderr, result.stderr
    assert previous.read_bytes() == STALE
    assert _changes(node.units) == [f"restart {HTTP_UNIT}"] * expected_restarts
    _assert_no_static_fallback(node, result)
    assert list(node.lib_dir.glob(".factory-dashboard-http.py.*")) == []


def test_refresh_refuses_while_another_refresh_holds_the_lock(stale: Preview) -> None:
    node = stale.node
    fd = os.open(node.lib_dir, os.O_RDONLY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        before = stale.snapshot()
        result = stale.run(verb="refresh")
        assert result.returncode == 3, result.stdout + result.stderr
        lines = result.stdout.splitlines()
        assert lines[-2] == f"refused: lock: another refresh is running on {node.lib_dir.resolve()}", result.stdout
        assert lines[-1] == "next: wait for it to finish, then rerun refresh"
        stale.assert_read_only(before)
        _assert_no_static_fallback(node, result)

        preview_result = stale.run(verb="refresh-preview")
        assert preview_result.returncode == 0, preview_result.stdout + preview_result.stderr
        assert preview_result.stdout.splitlines()[-1].startswith("would refresh: ")
        stale.assert_read_only(before)
    finally:
        os.close(fd)

    lib_mode = stat.S_IMODE(node.lib_dir.stat().st_mode)
    node.lib_dir.chmod(0o300)
    try:
        if not os.access(node.lib_dir, os.R_OK):
            unreadable = stale.run(verb="refresh")
            assert unreadable.returncode == 3, unreadable.stdout + unreadable.stderr
            lines = unreadable.stdout.splitlines()
            assert lines[-2] == f"refused: lock: cannot lock {node.lib_dir.resolve()}", unreadable.stdout
            assert lines[-1].startswith("next: ")
            _assert_no_static_fallback(node, unreadable)
    finally:
        node.lib_dir.chmod(lib_mode)
    stale.assert_read_only(before)

    after = stale.run(verb="refresh")
    assert after.returncode == 0, after.stdout + after.stderr
    assert after.stdout.splitlines()[-1].startswith("refreshed: ")
    assert node.installed_app.read_bytes() == stale.approved.read_bytes()
    _assert_live_and_isolated(node, 1)


def test_concurrent_refreshes_run_once(stale: Preview) -> None:
    node = stale.node
    (node.units.dir / f"sleep-restart.{HTTP_UNIT}").write_text("2\n", encoding="utf-8")
    cmd = ["bash", str(SERVICE), "refresh", stale.digest]
    env = stale.env()
    first = subprocess.Popen(cmd, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    second = subprocess.Popen(cmd, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    results = []
    for proc in (first, second):
        stdout, stderr = proc.communicate(timeout=60)
        results.append(subprocess.CompletedProcess(cmd, proc.returncode, stdout, stderr))

    results.sort(key=lambda r: r.returncode)
    assert [r.returncode for r in results] == [0, 3], [(r.returncode, r.stdout, r.stderr) for r in results]
    winner, loser = results
    assert "refreshed: " in winner.stdout, winner.stdout + winner.stderr
    assert "refused: lock: " in loser.stdout, loser.stdout + loser.stderr
    assert "next: wait for it to finish, then rerun refresh" in loser.stdout
    assert node.installed_app.read_bytes() == stale.approved.read_bytes()
    assert node.installed_app.with_suffix(".py.previous").read_bytes() == STALE
    _assert_live_and_isolated(node, 1)
    _assert_no_static_fallback(node, winner)
    _assert_no_static_fallback(node, loser)
