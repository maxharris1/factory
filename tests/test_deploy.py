import os
import re
import shutil
import signal
import socket
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import pytest

from tests.conftest import reap_home, sandbox_env
from tests.loopback import port_of, reserved_port


ROOT = Path(__file__).resolve().parents[1]

FAKE_VENV_PYTHON = """#!/usr/bin/python3
import os
import sqlite3
import sys
from pathlib import Path

args = sys.argv[1:]
if args[:3] == ["-m", "pip", "install"]:
    if args[3:] != ["--require-hashes", "-r", os.environ["EXPECTED_REQUIREMENTS"]]:
        raise SystemExit(f"unexpected pip arguments: {args}")
    (Path(os.environ["HOME"]) / "requirements-installed").touch()
elif len(args) >= 2 and args[0].endswith("/bin/orch") and args[1] == "init-db":
    database = Path(os.environ["ORCH_DB"])
    database.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(database) as connection:
        connection.execute("CREATE TABLE IF NOT EXISTS jobs (id TEXT)")
        connection.execute("CREATE TABLE IF NOT EXISTS handled_comments (id TEXT)")
elif len(args) >= 2 and args[0].endswith("/bin/orch") and args[1] == "config":
    if args[2:] == ["path", "orch"]:
        print(os.environ["ORCH_CONFIG"])
else:
    raise SystemExit(f"unexpected venv python arguments: {args}")
"""


def _install_environment(tmp_path: Path, installer: str) -> dict[str, str]:
    fake_bin = tmp_path / "fake-bin"
    fake_bin.mkdir()
    installer_path = fake_bin / ("uv" if installer == "uv" else "python3")
    if installer == "uv":
        installer_source = """#!/usr/bin/python3
import os
import shutil
import sys
from pathlib import Path

if sys.argv[1] == "venv":
    if os.environ.get("UV_VENV_CLEAR") != "1":
        raise SystemExit("UV_VENV_CLEAR was not set")
    target = Path(sys.argv[2])
    shutil.rmtree(target, ignore_errors=True)
    (target / "bin").mkdir(parents=True)
    python = target / "bin/python"
    python.write_text(os.environ["FAKE_VENV_PYTHON"], encoding="utf-8")
    python.chmod(0o755)
elif sys.argv[1:3] == ["pip", "install"]:
    expected = [
        "pip",
        "install",
        "--python",
        str(Path(os.environ["HOME"]) / ".local/share/factory/venv/bin/python"),
        "--require-hashes",
        "-r",
        os.environ["EXPECTED_REQUIREMENTS"],
    ]
    if sys.argv[1:] != expected:
        raise SystemExit(f"unexpected uv pip arguments: {sys.argv[1:]}")
    (Path(os.environ["HOME"]) / "requirements-installed").touch()
else:
    raise SystemExit(f"unexpected uv arguments: {sys.argv[1:]}")
"""
    else:
        installer_source = """#!/usr/bin/python3
import os
import shutil
import sys
from pathlib import Path

if sys.argv[1:4] != ["-m", "venv", "--clear"] or len(sys.argv) != 5:
    raise SystemExit(f"unexpected python3 arguments: {sys.argv[1:]}")
target = Path(sys.argv[4])
shutil.rmtree(target, ignore_errors=True)
(target / "bin").mkdir(parents=True)
python = target / "bin/python"
python.write_text(os.environ["FAKE_VENV_PYTHON"], encoding="utf-8")
python.chmod(0o755)
"""
    installer_path.write_text(installer_source, encoding="utf-8")
    installer_path.chmod(0o755)
    orch_config = tmp_path / "orch.yml"
    orch_config.write_text(
        (ROOT / "orch.yml").read_text(encoding="utf-8").replace(
            "REPLACE_WITH_LINEAR_PROJECT_ID",
            "test-linear-project-id",
        )
        + "\ntrusted_linear_users:\n  test-user-id: [grok-bot]\n",
        encoding="utf-8",
    )
    return sandbox_env(
        tmp_path,
        EXPECTED_REQUIREMENTS=str(ROOT / "requirements.lock"),
        FAKE_VENV_PYTHON=FAKE_VENV_PYTHON,
        ORCH_CONFIG=str(orch_config),
        PATH=f"{fake_bin}:/usr/bin:/bin",
        ORCH_CRONTAB=str(fake_bin / "no-such-crontab"),
        ORCH_SYSTEMCTL=str(fake_bin / "no-such-systemctl"),
    )


@pytest.mark.parametrize("installer", ["uv", "venv"])
def test_install_is_idempotent_and_preserves_the_shared_database(
    tmp_path: Path,
    installer: str,
) -> None:
    environment = _install_environment(tmp_path, installer)

    first = subprocess.run(
        ["bash", "deploy/install.sh"],
        cwd=ROOT,
        env=environment,
        text=True,
        capture_output=True,
        check=False,
    )
    assert first.returncode == 0, first.stderr
    database = tmp_path / ".local/state/factory/orch.db"
    with sqlite3.connect(database) as connection:
        connection.execute("CREATE TABLE install_witness (value TEXT)")
        connection.execute("INSERT INTO install_witness VALUES ('kept')")

    second = subprocess.run(
        ["bash", "deploy/install.sh"],
        cwd=ROOT,
        env=environment,
        text=True,
        capture_output=True,
        check=False,
    )

    assert second.returncode == 0, second.stderr
    assert (tmp_path / "requirements-installed").is_file()
    with sqlite3.connect(database) as connection:
        assert connection.execute(
            "SELECT value FROM install_witness"
        ).fetchone() == ("kept",)
    wrapper = tmp_path / ".local/bin/orch"
    assert "# factory-orch-wrapper" in wrapper.read_text(encoding="utf-8")
    template = tmp_path / ".config/factory/webhook.env.example"
    assert template.read_text(encoding="utf-8") == (
        ROOT / "deploy/webhook.env.example"
    ).read_text(encoding="utf-8")
    assert template.stat().st_mode & 0o777 == 0o600
    assert not (tmp_path / ".config/factory/webhook.env").exists()


def test_profile_snippet_is_safe_before_install(tmp_path: Path) -> None:
    result = subprocess.run(
        [
            "bash",
            "-c",
            "set -e; source deploy/profile.sh; printf ok",
        ],
        cwd=ROOT,
        env=sandbox_env(tmp_path),
        text=True,
        capture_output=True,
        check=False,
    )

    assert result.returncode == 0
    assert result.stdout == "ok"


DASHBOARD_UNIT = ROOT / "deploy" / "factory-dashboard-http.service"
DASHBOARD_SERVER = ROOT / "deploy" / "factory-dashboard-http.py"
SERVER_ON_NODE = "/usr/local/lib/factory-dashboard/factory-dashboard-http.py"
PUSHED_DIR = "/home/cursor-bot/factory-dashboard"


def _unit_values(key: str) -> list[str]:
    return [
        line.split("=", 1)[1]
        for line in DASHBOARD_UNIT.read_text(encoding="utf-8").splitlines()
        if line.startswith(f"{key}=")
    ]


def _bot_pattern() -> re.Pattern[str]:
    (line,) = [line for line in DASHBOARD_SERVER.read_text(encoding="utf-8").splitlines()
               if line.startswith("BOT_USER = ")]
    return re.compile(line.split('"')[1])


def test_dashboard_server_unit_binds_only_the_tailnet_address() -> None:
    text = DASHBOARD_UNIT.read_text(encoding="utf-8")
    # Preservation guard: no wildcard, loopback or other bind in the unit.
    for forbidden in ("0.0.0.0", "--bind ::", "[::]", "--bind 127.", "--bind localhost"):
        assert forbidden not in text
    assert _unit_values("EnvironmentFile") == ["/etc/factory-dashboard/http.env"]


def test_dashboard_server_unit_runs_the_repo_handler_not_http_server() -> None:
    (exec_start,) = _unit_values("ExecStart")
    (guard,) = _unit_values("ExecStartPre")
    assert exec_start == f"/usr/bin/python3 -I {SERVER_ON_NODE}"
    assert guard == f"/usr/bin/python3 -I {SERVER_ON_NODE} --check"
    text = DASHBOARD_UNIT.read_text(encoding="utf-8")
    assert "http.server" not in "".join(_unit_values("ExecStart") + _unit_values("ExecStartPre"))
    # No ${VAR} expansion on the command line: an unset DASHBOARD_DIR can
    # never turn into an empty --directory argument.
    assert "${" not in exec_start and "$" not in guard
    assert "--directory" not in text
    assert DASHBOARD_SERVER.is_file()


def test_dashboard_server_unit_is_a_system_unit_that_replaces_the_static_one() -> None:
    assert _unit_values("Conflicts") == ["factory-dashboard.service"]
    assert _unit_values("WantedBy") == ["multi-user.target"]
    assert "tailscaled.service" in " ".join(_unit_values("After")).split()
    settings = [line for line in DASHBOARD_UNIT.read_text(encoding="utf-8").splitlines()
                if line and not line.startswith(("#", "["))]
    assert not [line for line in settings if "%h" in line or "~" in line]


def test_dashboard_server_unit_runs_as_its_own_non_bot_user() -> None:
    assert _unit_values("User") == ["factory-dash"]
    assert _unit_values("Group") == ["factory-dash"]
    assert _unit_values("SupplementaryGroups") == ["cursor-bot"]
    assert _bot_pattern().fullmatch("factory-dash") is None
    for bot in ("cursor-bot", "codex-bot", "claude-bot", "grok", "box"):
        assert _bot_pattern().fullmatch(bot) is not None, bot


def test_dashboard_server_unit_sees_only_the_pushed_directory_of_home() -> None:
    assert _unit_values("ProtectHome") == ["tmpfs"]
    assert _unit_values("BindReadOnlyPaths") == [PUSHED_DIR]
    assert _unit_values("BindPaths") == []
    assert _unit_values("ReadWritePaths") == []


@pytest.mark.parametrize(
    "key,value",
    [
        ("NoNewPrivileges", "yes"),
        ("ProtectSystem", "strict"),
        ("PrivateTmp", "yes"),
        ("PrivateDevices", "yes"),
        ("PrivateUsers", "yes"),
        ("ProtectKernelTunables", "yes"),
        ("ProtectKernelModules", "yes"),
        ("ProtectControlGroups", "yes"),
        ("RestrictAddressFamilies", "AF_INET AF_UNIX"),
        ("RestrictNamespaces", "yes"),
        ("RestrictRealtime", "yes"),
        ("RestrictSUIDSGID", "yes"),
        ("LockPersonality", "yes"),
        ("SystemCallArchitectures", "native"),
        ("SystemCallFilter", "@system-service"),
        ("UMask", "0077"),
    ],
)
def test_dashboard_server_unit_is_sandboxed(key: str, value: str) -> None:
    assert _unit_values(key) == [value]


def _check(env: dict[str, str]) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-I", str(DASHBOARD_SERVER), "--check"],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


@pytest.mark.parametrize(
    "address,ok",
    [
        ("100.101.102.103", True),
        ("100.64.0.1", True),
        ("0.0.0.0", False),
        ("127.0.0.1", False),
        ("192.168.1.20", False),
        ("8.8.8.8", False),
        ("100.128.0.1", False),
        ("100.101.102.103 ", False),
        ("::", False),
        ("", False),
    ],
)
def test_dashboard_server_guard_accepts_only_tailnet_ipv4(
    tmp_path: Path, address: str, ok: bool
) -> None:
    site = tmp_path / "site"
    site.mkdir()
    env = {"TAILNET_IP": address, "DASHBOARD_DIR": str(site), "HOME": str(tmp_path / "home")}
    result = _check(env)
    assert (result.returncode == 0) is ok, result.stderr
    if not ok:
        assert "TAILNET_IP" in result.stderr


def test_dashboard_server_guard_refuses_unset_tailnet_ip(tmp_path: Path) -> None:
    result = _check({"DASHBOARD_DIR": str(tmp_path), "HOME": str(tmp_path / "home")})
    assert result.returncode != 0
    assert "TAILNET_IP" in result.stderr


@pytest.mark.parametrize(
    "case",
    ["unset", "empty", "relative", "root", "home", "home-slash", "home-link", "home-parent",
     "missing", "file"],
)
def test_dashboard_server_guard_refuses_unsafe_directories(tmp_path: Path, case: str) -> None:
    home = tmp_path / "home" / "max"
    home.mkdir(parents=True)
    (tmp_path / "plain-file").write_text("x", encoding="utf-8")
    (tmp_path / "link-to-home").symlink_to(home)
    values = {
        "empty": "",
        "relative": "site",
        "root": "/",
        "home": str(home),
        "home-slash": str(home) + "/",
        "home-link": str(tmp_path / "link-to-home"),
        "home-parent": str(tmp_path / "home"),
        "missing": str(tmp_path / "nope"),
        "file": str(tmp_path / "plain-file"),
    }
    env = {"TAILNET_IP": "100.101.102.103", "HOME": str(home)}
    if case != "unset":
        env["DASHBOARD_DIR"] = values[case]
    result = _check(env)
    assert result.returncode != 0, case
    assert "DASHBOARD_DIR" in result.stderr


def test_dashboard_server_guard_accepts_a_site_directory_under_home(tmp_path: Path) -> None:
    home = tmp_path / "home"
    site = home / "factory-dashboard"
    site.mkdir(parents=True)
    result = _check(
        {"TAILNET_IP": "100.101.102.103", "DASHBOARD_DIR": str(site), "HOME": str(home)}
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == f"ok: would serve {site} on 100.101.102.103:8787"


@pytest.mark.parametrize("port,ok", [("8787", True), ("1024", True), ("80", False),
                                     ("65536", False), ("x", False), ("", False)])
def test_dashboard_server_guard_checks_the_port(tmp_path: Path, port: str, ok: bool) -> None:
    site = tmp_path / "site"
    site.mkdir()
    env = {"TAILNET_IP": "100.101.102.103", "DASHBOARD_DIR": str(site),
           "HOME": str(tmp_path / "home"), "DASHBOARD_PORT": port}
    result = _check(env)
    assert (result.returncode == 0) is ok, result.stderr


@pytest.mark.parametrize(
    "extra,needle",
    [
        ({"USER": "cursor-bot"}, "bot account"),
        ({"USER": "factory-dash", "DASHBOARD_ACTION_CLIENTS": ""}, "DASHBOARD_ACTION_CLIENTS"),
        ({"USER": "factory-dash", "DASHBOARD_ACTION_CLIENTS": "100.101.102.103"},
         "DASHBOARD_ACTION_CLIENTS"),
    ],
)
def test_dashboard_server_guard_refuses_unsafe_github_actions(
    tmp_path: Path, extra: dict[str, str], needle: str
) -> None:
    site = tmp_path / "site"
    site.mkdir()
    env = {"TAILNET_IP": "100.101.102.103", "DASHBOARD_DIR": str(site),
           "HOME": str(tmp_path / "home"), "DASHBOARD_GITHUB_CLIENT_ID": "Ov23liTESTCLIENT",
           "DASHBOARD_APPROVER": "maxharris1", "DASHBOARD_ACTION_CLIENTS": "100.64.0.7", **extra}
    result = _check(env)
    assert result.returncode != 0
    # On a host whose own user is a bot account (the box), that refusal comes first.
    assert needle in result.stderr or "bot account" in result.stderr


def test_dashboard_server_unit_is_not_installed_by_install_sh() -> None:
    install = (ROOT / "deploy" / "install.sh").read_text(encoding="utf-8")
    assert "factory-dashboard" not in install


def test_webhook_template_names_every_accepted_variable() -> None:
    template = (ROOT / "deploy/webhook.env.example").read_text(encoding="utf-8")
    orch = (ROOT / "orch.yml").read_text(encoding="utf-8")
    for name in (
        "FACTORY_WEBHOOK_URL",
        "FACTORY_WEBHOOK_AUTH",
        "FACTORY_WEBHOOK_KEY",
    ):
        assert f"{name}=" in template
        assert name in orch


def test_run_poller_exports_both_env_files_unbuffered(tmp_path: Path) -> None:
    config = tmp_path / ".config/factory"
    config.mkdir(parents=True)
    (config / "webhook.env").write_text(
        'FACTORY_WEBHOOK_URL="https://webhook.test"\n'
        'FACTORY_WEBHOOK_AUTH="Bearer test-value"\n',
        encoding="utf-8",
    )
    (config / "orch-poll.env").write_text(
        'ORCH_DB="/tmp/orch.db"\n',
        encoding="utf-8",
    )
    orch = tmp_path / ".local/bin/orch"
    orch.parent.mkdir(parents=True)
    orch.write_text(
        "#!/usr/bin/env bash\n"
        'printf "%s|%s|%s|%s\\n" "$*" "$PYTHONUNBUFFERED" '
        '"${FACTORY_WEBHOOK_AUTH:+set}" "$ORCH_DB"\n',
        encoding="utf-8",
    )
    orch.chmod(0o755)

    result = subprocess.run(
        ["bash", "deploy/run-poller.sh", "--once"],
        cwd=ROOT,
        env=sandbox_env(tmp_path, PATH="/usr/bin:/bin"),
        text=True,
        capture_output=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout == "poll --once|1|set|/tmp/orch.db\n"


def test_orch_poll_service_starts_only_through_run_poller() -> None:
    """#107 f: one launcher; run-poller.sh sources the env and sets PYTHONUNBUFFERED."""
    unit = (ROOT / "deploy/orch-poll.service").read_text(encoding="utf-8")
    assert "ExecStart=%h/factory/deploy/run-poller.sh\n" in unit
    assert "EnvironmentFile" not in unit
    assert "TimeoutStopSec=300" in unit
    service = (ROOT / "deploy/poller-service.sh").read_text(encoding="utf-8")
    assert 'RUNNER="${HERE}/run-poller.sh"' in service


@pytest.mark.parametrize("missing", ["webhook.env", "orch-poll.env"])
def test_run_poller_refuses_to_start_without_its_env(tmp_path: Path, missing: str) -> None:
    config = tmp_path / ".config/factory"
    config.mkdir(parents=True)
    for name in ("webhook.env", "orch-poll.env"):
        if name != missing:
            (config / name).write_text('FACTORY_WEBHOOK_URL="https://webhook.test/x"\n',
                                       encoding="utf-8")
    orch = tmp_path / ".local/bin/orch"
    orch.parent.mkdir(parents=True)
    orch.write_text("#!/bin/sh\ntouch \"$HOME/started\"\n", encoding="utf-8")
    orch.chmod(0o755)

    result = subprocess.run(["bash", "deploy/run-poller.sh"], cwd=ROOT,
                            env=sandbox_env(tmp_path, PATH="/usr/bin:/bin"),
                            text=True, capture_output=True, check=False)

    assert result.returncode == 78
    assert result.stderr == f"run-poller: missing ~/.config/factory/{missing}\n"
    assert "webhook.test" not in result.stderr + result.stdout
    assert not (tmp_path / "started").exists()


def test_a_retired_host_refuses_to_run_the_poller(tmp_path: Path) -> None:
    config = tmp_path / ".config/factory"
    config.mkdir(parents=True)
    for name in ("webhook.env", "orch-poll.env"):
        (config / name).write_text("", encoding="utf-8")
    retired = config / "orch-retired"
    retired.write_text("pc 2026-11-17T13:00Z\nsecond line\n", encoding="utf-8")
    orch = tmp_path / ".local/bin/orch"
    orch.parent.mkdir(parents=True)
    orch.write_text("#!/bin/sh\ntouch \"$HOME/started\"\n", encoding="utf-8")
    orch.chmod(0o755)

    result = subprocess.run(["bash", "deploy/run-poller.sh"], cwd=ROOT,
                            env=sandbox_env(tmp_path, PATH="/usr/bin:/bin"),
                            text=True, capture_output=True, check=False)

    assert result.returncode == 79
    assert f"{retired}: pc 2026-11-17T13:00Z" in result.stderr
    assert "second line" not in result.stderr
    assert not (tmp_path / "started").exists()


def test_systemd_does_not_restart_a_poller_a_retired_host_refused() -> None:
    unit = (ROOT / "deploy/orch-poll.service").read_text(encoding="utf-8")
    assert "\nRestartPreventExitStatus=79\n" in unit


ORCH_POLL_TOKEN = re.compile(r"(?<![\w.])orch(?![\w.-]).*(?<![\w.-])poll(?!\w)")
PRETTY_PRINT = subprocess.run(["bash", "--pretty-print", "/dev/null"], capture_output=True).returncode == 0
needs_pretty_print = pytest.mark.skipif(not PRETTY_PRINT, reason="bash has no --pretty-print (bash 5.2+)")


def _shell_code_lines(text: str) -> list[str]:
    printed = subprocess.run(["bash", "--pretty-print", "/dev/stdin"], input=text, capture_output=True,
                             text=True, timeout=30)
    assert printed.returncode == 0, printed.stderr
    return printed.stdout.replace("\\\n", " ").split("\n")


def _unit_code_lines(text: str) -> list[str]:
    lines = (line for line in text.split("\n") if not line.lstrip().startswith(("#", ";")))
    logical = []
    for line in lines:
        while line.endswith("\\"):
            line = line[:-1] + " " + next(lines, "")
        logical.append(line)
    return logical


def _code_lines(name: str, text: str) -> list[str]:
    if name.endswith(".sh"):
        return _shell_code_lines(text)
    if name.endswith((".service", ".timer")):
        return _unit_code_lines(text)
    return text.split("\n")


def _orch_poll_tokens(name: str, text: str) -> list[str]:
    return [
        line.strip()
        for line in _code_lines(name, text)
        if ORCH_POLL_TOKEN.search(re.sub(r"[\"'\\]", "", line))
    ]


ORCH_POLL_LAUNCHER = ("run-poller.sh", 'exec "${HOME}/.local/bin/orch" poll "$@"')
ORCH_POLL_MENTIONS = [
    ("poller-service.sh", 'if (($# > i + 1)) && [[ "${@:i+1:1}" =~ (^|/)orch$ && "${@:i+2:1}" == poll ]]; then'),
    ("poller-service.sh", 'say "orch poll already running (pid ${pid})";'),
    ("poller-service.sh", 'say "orch poll already running (poll lock held)";'),
    ("poller-service.sh", 'say "started orch poll (pid ${pid})";'),
    ("poller-service.sh", 'say "orch poll already running (pid ${pid}); stopping launch ${child}";'),
    ("poller-service.sh", 'say "orch poll exited at startup; see ${LOG}" 1>&2;'),
    ("poller-service.sh", 'say "orch poll did not write ${PIDFILE} within ${START_WAIT}s; stopping it; see ${LOG}" 1>&2;'),
    ("poller-service.sh", 'say "orch poll is not running";'),
    ("poller-service.sh", 'say "stopped orch poll (pid ${pid})";'),
    ("poller-service.sh", 'say "orch poll (pid ${pid}) did not stop within ${STOP_WAIT}s" 1>&2;'),
    ("run-poller.sh", 'echo "run-poller: this host is retired as the orch host (${RETIRED}: $(head -n 1 "$RETIRED" 2> /dev/null || true)); not starting orch poll" 1>&2; exit 79;'),
    ("webhook.env.example", "# Grok webhook variables for orch poll. Copy to ~/.config/factory/webhook.env,"),
]

@pytest.mark.parametrize(
    ("name", "text", "flagged"),
    [
        ("x.sh", 'exec "${HOME}/.local/bin/orch" poll "$@"', True),
        ("x.sh", "nohup orch poll --once &", True),
        ("x.sh", "env PYTHONUNBUFFERED=1 orch poll --once", True),
        ("x.sh", "nohup orch \\\n    poll --once", True),
        ("x.sh", 'bash -c "orch poll --once"', True),
        ("x.sh", "sh -c 'exec nohup orch poll' &", True),
        ("x.sh", "orch --some-flag poll", True),
        ("x.sh", "python3 bin/orch poll", True),
        ("x.sh", "pid=$(orch poll --once)", True),
        ("x.sh", "pid=`orch poll --once`", True),
        ("x.sh", "o\\rch po''ll", True),
        ("x.sh", "eval \"or\"\"ch poll\"", True),
        ("x.sh", "echo $'orch' poll", True),
        ("x.sh", 'say "orch poll already running"', True),
        ("x.sh", "echo 'orch poll'; orch dashboard push", True),
        ("x.sh", "echo '# starting poller'; orch poll --once", True),
        ("x.sh", "true # comment \\\norch poll --once", True),
        ("x.sh", "echo 'a\n# '; orch poll --once", True),
        ("x.sh", "echo ${x:-a\n# }; orch poll --once", True),
        ("x.sh", "cat <<'EOF'\n# data, not a comment: orch poll\nEOF", True),
        ("x.sh", "# ExecStart=%h/.local/bin/orch poll", False),
        ("x.sh", "true  # orch poll", False),
        ("x.sh", "x=1;# orch poll", False),
        ("x.sh", "orch polling", False),
        ("x.sh", ". ~/.config/factory/orch-poll.env", False),
        ("x.sh", 'LOG="${ORCH_POLL_LOG:-poller.log}"', False),
        ("x.sh", "cat <<'EOF'\nit's data\nEOF\necho done", False),
        ("x.sh", "echo $((1 << 2)); echo done", False),
        ("x.service", "[Service]\nExecStart=%h/.local/bin/orch poll\n", True),
        ("x.service", "ExecStartPre=/bin/true ; /usr/bin/orch poll --once\n", True),
        ("x.service", "Description=Factory's poller\nExecStart=-orch poll\n", True),
        ("x.service", "ExecStart=/bin/sh -c 'orch poll'\n", True),
        ("x.service", "ExecStart=/usr/bin/env \\\n    orch poll\n", True),
        ("x.service", "Description=runs orch poll through run-poller.sh\n", True),
        ("x.service", "ExecStart=%h/factory/deploy/run-poller.sh\n", False),
        ("x.service", "# ExecStart=orch poll\n; ExecStart=orch poll\n", False),
        ("x.env.example", "# orch poll reads these\n", True),
    ],
)
def test_the_orch_poll_token_rule(name: str, text: str, flagged: bool) -> None:
    if name.endswith(".sh") and not PRETTY_PRINT:
        pytest.skip("bash has no --pretty-print (bash 5.2+)")
    assert bool(_orch_poll_tokens(name, text)) is flagged


@needs_pretty_print
def test_the_token_rule_refuses_a_script_bash_cannot_parse() -> None:
    with pytest.raises(AssertionError, match="syntax error"):
        _orch_poll_tokens("x.sh", "true\n}\norch poll --once\n")


HIDDEN_LAUNCHERS = [
    "cat <<'UNIT' > /dev/null\nDescription=Factory's poller\nUNIT\norch poll --once\n",
    'cat <<"UNIT" > /dev/null\nDescription=Factory\'s poller\nUNIT\norch poll --once\n',
    "cat <<\\UNIT > /dev/null\nDescription=Factory's poller\nUNIT\norch poll --once\n",
    "cat <<UNIT > /dev/null\nDescription=Factory's poller\nUNIT\norch poll --once\n",
    "cat <<U'NI'T > /dev/null\nDescription=Factory's poller\nUNIT\norch poll --once\n",
    "cat<<UNIT>/dev/null\nDescription=Factory's poller\nUNIT\norch poll --once\n",
    "\tcat <<-UNIT > /dev/null\n\tDescription=Factory's poller\n\tUNIT\norch poll --once\n",
    "cat <<A <<B > /dev/null\nit's\nA\nit's\nB\norch poll --once\n",
    "x=\"$(cat <<UNIT\nFactory's poller\nUNIT\n)\"\necho 'a\nb'; orch poll --once\n",
    "cat <<UNIT > /dev/null\n$(orch poll --once)\nUNIT\n",
    "cat <<UNIT > /dev/null\n`orch poll --once`\nUNIT\n",
    "bash <<'EOF'\necho 'a\nb'; orch poll --once\nEOF\n",
    "cat <<'EOF' | bash\necho it\\'s; orch poll --once\nEOF\n",
    "bash <<'EOF'\norch \\\n  poll --once\nEOF\n",
    "cat <<'EOF' | bash\norch \\\n  poll --once\nEOF\n",
    "echo $((1 << 2))\necho 'a\nb'; orch poll --once\n",
    "echo \"$((1 << 2))\"\necho 'a\nb'; orch poll --once\n",
    "x=1; ((x <<= 1))\necho 'a\nb'; orch poll --once\n",
    "echo $'Factory\\'s poller'; orch poll --once\n",
    "read -r x <<<'it'; orch poll --once\n",
    "((orch poll --once) )\n",
    "echo $((orch poll --once) )\n",
    "declare -A a; a[\"))\"]=1; echo $((a[\"))\"])); orch poll --once\n",
    "declare -A a; a['))']=1; echo $((a['))'])); orch poll --once\n",
    "declare -A a; a[\"))\"]=1; ((a[\"))\"])); orch poll --once\n",
    "declare -A a; a['))']=1; ((a['))'])); orch poll --once\n",
    "declare -A a; a[\"))\"]=1; echo \"$((a[\"))\"]))\"; orch poll --once\n",
    "declare -A a; a[x]=1; echo $((a[\\)])); orch poll --once\n",
    "declare -A a; a[\"it's\"]=1; echo \"$((a[$'it\\'s']))\" # ')#)\norch poll --once\n",
    "echo 'a\n# '; orch poll --once\n",
    "echo ${x:-a\n# }; orch poll --once\n",
]


@needs_pretty_print
@pytest.mark.parametrize("script", HIDDEN_LAUNCHERS)
def test_the_token_rule_catches_a_launcher_bash_runs(tmp_path: Path, script: str) -> None:
    bins = tmp_path / "bin"
    bins.mkdir()
    (bins / "orch").write_text('#!/bin/sh\necho "orch $*" >> "$0.calls"\n', encoding="utf-8")
    (bins / "orch").chmod(0o755)
    (tmp_path / "probe.sh").write_text(script, encoding="utf-8")
    subprocess.run(["bash", "probe.sh"], cwd=tmp_path, capture_output=True,
                   env={"PATH": f"{bins}:/usr/bin:/bin"}, timeout=10)
    assert (bins / "orch.calls").read_text(encoding="utf-8") == "orch poll --once\n"
    assert _orch_poll_tokens("probe.sh", script)


COMMENTED_UNIT_LAUNCHERS = [
    "[Service]\nType=oneshot\nExecStart=/usr/bin/env \\\n# Keep the command readable.\n    orch poll\n",
    "[Service]\nType=oneshot\nExecStart=/usr/bin/env \\\n    ; a comment\n    orch poll\n",
    "[Service]\nType=oneshot\n# note \\\nExecStart=/usr/bin/env orch poll\n",
    "[Service]\nType=oneshot\n  ; note \\\nExecStart=/usr/bin/env orch poll\n",
]


@pytest.mark.parametrize("unit", COMMENTED_UNIT_LAUNCHERS)
def test_the_token_rule_catches_a_launcher_systemd_runs(tmp_path: Path, unit: str) -> None:
    analyze = shutil.which("systemd-analyze")
    if analyze is None:
        pytest.skip("systemd-analyze is not installed")
    stub = tmp_path / "orch"
    stub.write_text("#!/bin/sh\n", encoding="utf-8")
    stub.chmod(0o755)
    (tmp_path / ".run").mkdir(mode=0o700)
    (tmp_path / "probe.service").write_text(unit.replace("orch", str(stub)), encoding="utf-8")
    result = subprocess.run(
        [analyze, "--user", "--man=no", "--generators=no", "verify", str(tmp_path / "probe.service")],
        capture_output=True, text=True, timeout=30, env=sandbox_env(tmp_path, SYSTEMD_LOG_LEVEL="debug"),
    )
    command_lines = re.findall(r"Command Line: (.*)", result.stdout + result.stderr)
    if not command_lines:
        pytest.skip(f"systemd-analyze printed no command line: {result.stderr[-500:]}")
    assert any(line.endswith(f"{stub} poll") for line in command_lines)
    assert _orch_poll_tokens("probe.service", unit)


def _shipped_deploy_files(root: Path) -> list[Path]:
    listed = subprocess.run(["git", "-C", str(root), "ls-files", "-z", "--", "deploy"],
                            capture_output=True, text=True, check=True, timeout=30)
    return sorted(root / name for name in listed.stdout.split("\0") if name)


def test_the_fence_scans_only_the_files_git_ships(tmp_path: Path) -> None:
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True, timeout=30)
    (tmp_path / "deploy/__pycache__").mkdir(parents=True)
    (tmp_path / "deploy/__pycache__/x.cpython-312.pyc").write_bytes(b"\x00orch poll")
    (tmp_path / "deploy/run-poller.sh").write_text("true\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(tmp_path), "add", "deploy/run-poller.sh"], check=True, timeout=30)
    assert _shipped_deploy_files(tmp_path) == [tmp_path / "deploy/run-poller.sh"]


@needs_pretty_print
def test_run_poller_is_the_only_deploy_file_that_runs_orch_poll() -> None:
    hits = [
        (path.name, line)
        for path in _shipped_deploy_files(ROOT)
        for line in _orch_poll_tokens(path.name, path.read_text(encoding="utf-8"))
    ]
    assert sorted(hits) == sorted([ORCH_POLL_LAUNCHER, *ORCH_POLL_MENTIONS])



def test_ci_runs_once_per_push() -> None:
    """#107 j: push on main only (main.yml), plus pull_request (ci.yml)."""
    import yaml

    pr_wf = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8"))
    main_wf = yaml.safe_load((ROOT / ".github/workflows/main.yml").read_text(encoding="utf-8"))
    assert "pull_request" in pr_wf[True]
    assert main_wf[True]["push"] == {"branches": ["main"]}


def test_ci_cancels_superseded_pr_runs_and_runs_every_shard_and_serial_test() -> None:
    import yaml

    pr_wf = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8"))
    main_wf = yaml.safe_load((ROOT / ".github/workflows/main.yml").read_text(encoding="utf-8"))
    assert pr_wf["concurrency"]["cancel-in-progress"] is True
    assert main_wf["concurrency"]["cancel-in-progress"] is True
    assert "github.ref" in main_wf["concurrency"]["group"]

    test = main_wf["jobs"]["test"]
    shards = test["strategy"]["matrix"]["shard"]
    assert shards == list(range(1, len(shards) + 1))
    pytest_runs = [step["run"] for step in test["steps"] if "pytest" in step.get("run", "")]
    assert len(pytest_runs) == 1
    assert '-m "not serial and not browser"' in pytest_runs[0]
    assert "scripts/shard_files.py --shard ${{ matrix.shard }}/${{ strategy.job-total }}" in pytest_runs[0]

    runs = [step.get("run", "") for job in main_wf["jobs"].values() for step in job["steps"]]
    assert any(run.startswith("pytest -m serial -p no:xdist") for run in runs)


def _ci_jobs() -> dict:
    import yaml

    return yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8"))["jobs"]


def _py311_compile_step() -> str:
    steps = [
        step["run"]
        for step in _ci_jobs()["ci"]["steps"]
        if step.get("name") == "Byte-compile on Python 3.11"
    ]
    assert len(steps) == 1
    return steps[0]


def test_ci_byte_compiles_lib_and_bin_on_python_311() -> None:
    script = _py311_compile_step()
    assert "python3.11 -m compileall -q lib bin" in script
    assert "python3.11 -m py_compile bin/orch bin/skill-probe" in script
    assert "sys.version_info[:2] == (3, 11)" in script

    steps = _ci_jobs()["ci"]["steps"]
    setup_uv = next(step for step in steps if step.get("uses", "").startswith("astral-sh/setup-uv@"))
    assert setup_uv["with"]["python-version"] == "3.12"
    assert any("uv python install 3.11" in step.get("run", "") for step in steps)


@pytest.mark.parametrize("bad", [None, "lib/dashboard_pages/new.py", "bin/orch"])
def test_ci_py311_compile_job_fails_on_a_pep701_fstring(tmp_path: Path, bad: str | None) -> None:
    python = shutil.which("python3.11")
    if python is None:
        assert not os.environ.get("GITHUB_ACTIONS"), "the CI test job installs Python 3.11"
        pytest.skip("no Python 3.11 here")
    shims = tmp_path / "shims"
    shims.mkdir()
    (shims / "python3.11").symlink_to(python)
    tree = tmp_path / "tree"
    for name in ("lib/dashboard_pages/ok.py", "bin/orch", "bin/skill-probe"):
        (tree / name).parent.mkdir(parents=True, exist_ok=True)
        (tree / name).write_text("x = {'k': 1}\nprint(f\"{x['k']}\")\n", encoding="utf-8")
    if bad:
        (tree / bad).write_text("x = {'k': 1}\nprint(f\"{x[\"k\"]}\")\n", encoding="utf-8")
    script = "set -e\n" + _py311_compile_step()
    env = {**os.environ, "PATH": f"{shims}:{os.environ['PATH']}"}
    result = subprocess.run(["bash", "-c", script], cwd=tree, env=env, capture_output=True, text=True)
    assert (result.returncode == 0) == (bad is None), result.stdout + result.stderr


FAKE_CRONTAB = """#!/usr/bin/python3
import os, sys
from pathlib import Path

table = Path(os.environ["HOME"]) / "crontab.txt"
if sys.argv[1:] == ["-l"]:
    if not table.exists():
        print("no crontab for test", file=sys.stderr)
        raise SystemExit(1)
    sys.stdout.write(table.read_text())
elif sys.argv[1:] == ["-"]:
    table.write_text(sys.stdin.read())
else:
    raise SystemExit(f"unexpected crontab arguments {sys.argv[1:]}")
"""


def _install(environment: dict[str, str], *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["bash", "deploy/install.sh", *args],
        cwd=ROOT,
        env=environment,
        text=True,
        capture_output=True,
        check=False,
    )


def test_install_does_not_enable_autostart_by_default(tmp_path: Path) -> None:
    environment = _install_environment(tmp_path, "venv")
    crontab = tmp_path / "fake-bin" / "crontab"
    crontab.write_text(FAKE_CRONTAB, encoding="utf-8")
    crontab.chmod(0o755)
    environment["ORCH_CRONTAB"] = str(crontab)

    result = _install(environment)

    assert result.returncode == 0, result.stderr
    lines = (tmp_path / "crontab.txt").read_text(encoding="utf-8").splitlines()
    assert lines and all(line.endswith("# factory-self-heal") for line in lines)
    assert not (tmp_path / ".config/factory/poller-autostart").exists()


def test_install_autostart_installs_cron_and_the_profile_hook(tmp_path: Path) -> None:
    environment = _install_environment(tmp_path, "venv")
    crontab = tmp_path / "fake-bin" / "crontab"
    crontab.write_text(FAKE_CRONTAB, encoding="utf-8")
    crontab.chmod(0o755)
    environment["ORCH_CRONTAB"] = str(crontab)

    assert _install(environment, "--autostart").returncode == 0
    result = _install(environment, "--autostart")

    assert result.returncode == 0, result.stderr
    lines = (tmp_path / "crontab.txt").read_text(encoding="utf-8").splitlines()
    service = ROOT / "deploy" / "poller-service.sh"
    assert [line for line in lines if "# factory-orch-poll" in line] == [
        f"@reboot {service} ensure >>{tmp_path}/.local/state/factory/"
        "poller-service.log 2>&1 # factory-orch-poll",
        f"*/5 * * * * {service} ensure >>{tmp_path}/.local/state/factory/"
        "poller-service.log 2>&1 # factory-orch-poll",
    ]
    assert (tmp_path / ".config/factory/poller-autostart").is_file()


def test_install_refuses_an_unknown_option(tmp_path: Path) -> None:
    environment = _install_environment(tmp_path, "venv")
    result = _install(environment, "--bogus")
    assert result.returncode == 2
    assert "usage:" in result.stderr
    assert not (tmp_path / ".local").exists()


def _profile_env(tmp_path: Path) -> dict[str, str]:
    return sandbox_env(
        tmp_path,
        PATH="/usr/bin:/bin",
        ORCH_POLL_START_WAIT="10",
        ORCH_CRONTAB=str(tmp_path / "no-such-crontab"),
    )


def test_a_sandboxed_bot_shell_may_autostart_while_the_suite_holds_a_job_proof(
    tmp_path: Path,
) -> None:
    assert os.environ.get("ORCH_JOB_PROOF")
    result = subprocess.run(
        ["sh", "-c", ". deploy/host-pidns.sh; factory_may_autostart"],
        cwd=ROOT, env=sandbox_env(tmp_path), text=True,
        capture_output=True, timeout=30, check=False,
    )
    assert result.returncode == 0, result.stderr


def test_profile_hook_runs_ensure_only_when_autostart_is_on(tmp_path: Path) -> None:
    environment = _install_environment(tmp_path, "venv")
    assert _install(environment).returncode == 0
    # Swap the installed wrapper for a fake long-running poller.
    wrapper = tmp_path / ".local/bin/orch"
    wrapper.write_text(
        "#!/usr/bin/python3\n"
        "import os, sys, time\n"
        "assert sys.argv[1:3] == ['poll', '--pidfile'], sys.argv\n"
        "open(sys.argv[3], 'w').write(f'{os.getpid()}\\n')\n"
        "time.sleep(60)\n",
        encoding="utf-8",
    )
    config = tmp_path / ".config/factory"
    (config / "webhook.env").write_text("", encoding="utf-8")
    (config / "orch-poll.env").write_text("", encoding="utf-8")
    (config / "self-heal-autostart").unlink()
    pidfile = tmp_path / ".local/state/factory/poller.pid"
    source = ["bash", "-c", "set -e; . deploy/profile.sh; printf ok"]

    try:
        off = subprocess.run(
            source, cwd=ROOT, env=_profile_env(tmp_path), text=True,
            capture_output=True, timeout=30, check=False,
        )
        assert off.returncode == 0 and off.stdout == "ok", off.stderr
        time.sleep(0.5)
        assert not pidfile.exists()

        (config / "poller-autostart").touch()
        started = time.monotonic()
        on = subprocess.run(
            source, cwd=ROOT, env=_profile_env(tmp_path), text=True,
            capture_output=True, timeout=30, check=False,
        )
        assert on.returncode == 0 and on.stdout == "ok", on.stderr
        assert time.monotonic() - started < 5
        deadline = time.monotonic() + 15
        while not pidfile.exists():
            assert time.monotonic() < deadline, (
                tmp_path / ".local/state/factory/poller-service.log"
            ).read_text() if (tmp_path / ".local/state/factory/poller-service.log").exists() else "no log"
            time.sleep(0.1)
    finally:
        try:
            subprocess.run(["bash", "deploy/poller-service.sh", "stop"], cwd=ROOT,
                           env=_profile_env(tmp_path), capture_output=True, timeout=60, check=False)
        finally:
            reap_home(tmp_path)


# --- #107: profile, self-heal and legacy launchers ---------------------------------------------


def _fake(tmp_path: Path, name: str, source: str) -> Path:
    path = tmp_path / "fake-bin" / name
    path.write_text(source, encoding="utf-8")
    path.chmod(0o755)
    return path


FAKE_SYSTEMCTL = """#!/usr/bin/python3
import os, sys
from pathlib import Path

with open(Path(os.environ["HOME"]) / "systemctl.log", "a") as log:
    log.write(" ".join(sys.argv[1:]) + "\\n")
"""


def test_install_puts_self_heal_on_a_systemd_timer_when_there_is_one(tmp_path: Path) -> None:
    environment = _install_environment(tmp_path, "venv")
    environment["ORCH_SYSTEMCTL"] = str(_fake(tmp_path, "systemctl", FAKE_SYSTEMCTL))

    result = _install(environment)

    assert result.returncode == 0, result.stderr
    units = tmp_path / ".config/systemd/user"
    service = (units / "factory-self-heal.service").read_text(encoding="utf-8")
    assert f"ExecStart={ROOT}/deploy/self-heal.sh once" in service
    assert "KillMode=process" in service
    assert "OnUnitActiveSec=2min" in (units / "factory-self-heal.timer").read_text(encoding="utf-8")
    calls = (tmp_path / "systemctl.log").read_text(encoding="utf-8").splitlines()
    assert "--user enable --now factory-self-heal.timer" in calls
    assert not (tmp_path / ".config/factory/self-heal-autostart").exists()


def test_install_falls_back_to_the_profile_loop_and_cron_without_systemd(tmp_path: Path) -> None:
    environment = _install_environment(tmp_path, "venv")
    environment["ORCH_CRONTAB"] = str(_fake(tmp_path, "crontab", FAKE_CRONTAB))

    assert _install(environment).returncode == 0
    assert _install(environment).returncode == 0

    lines = (tmp_path / "crontab.txt").read_text(encoding="utf-8").splitlines()
    job = (f"{ROOT}/deploy/self-heal.sh ensure >>{tmp_path}/.local/state/factory/"
           "self-heal-service.log 2>&1 # factory-self-heal")
    assert lines == [f"@reboot {job}", f"*/5 * * * * {job}"]
    assert (tmp_path / ".config/factory/self-heal-autostart").is_file()
    profile = (tmp_path / ".config/factory/profile.sh").read_text(encoding="utf-8")
    assert f'"{ROOT}/deploy/self-heal.sh" ensure' in profile
    assert f'"{tmp_path}/.local/share/factory/linear-webhook-service.sh" ensure' in profile


def test_the_profile_is_guarded_and_makes_its_state_dir(tmp_path: Path) -> None:
    environment = _install_environment(tmp_path, "venv")
    assert _install(environment).returncode == 0
    (tmp_path / ".config/factory/self-heal-autostart").unlink()
    state = tmp_path / ".local/state/factory"
    for child in state.iterdir():
        if child.is_file():
            child.unlink()
    state.rmdir()

    result = subprocess.run(
        ["bash", "-c", 'set -e; . deploy/profile.sh; PATH=/x; . deploy/profile.sh; '
                       'printf "%s" "$PATH"'],
        cwd=ROOT, env=_profile_env(tmp_path), text=True, capture_output=True, check=False)

    assert result.returncode == 0, result.stderr
    assert result.stdout == "/x"
    assert state.is_dir()


def test_install_autostart_adds_the_listener_only_with_a_linear_webhook(tmp_path: Path) -> None:
    environment = _install_environment(tmp_path, "venv")
    environment["ORCH_CRONTAB"] = str(_fake(tmp_path, "crontab", FAKE_CRONTAB))
    assert _install(environment, "--autostart").returncode == 0
    assert not (tmp_path / ".config/factory/linear-webhook-autostart").exists()

    config = Path(environment["ORCH_CONFIG"])
    config.with_name("orch.local.yml").write_text(
        "linear_webhook:\n  public_url: https://box.example.ts.net/linear-webhook\n",
        encoding="utf-8")
    assert _install(environment, "--autostart").returncode == 0

    assert (tmp_path / ".config/factory/linear-webhook-autostart").is_file()
    table = (tmp_path / "crontab.txt").read_text(encoding="utf-8")
    assert table.count("# factory-linear-webhook") == 2


def _child(pid_file: Path) -> int:
    while not pid_file.is_file() or not pid_file.read_text(encoding="utf-8").endswith("\n"):
        time.sleep(0.01)
    return int(pid_file.read_text(encoding="utf-8"))


def _ends(pid: int) -> bool:
    stat = Path(f"/proc/{pid}/stat")
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        try:
            if stat.read_text(encoding="utf-8").rsplit(") ", 1)[1].startswith("Z"):
                return True
        except (FileNotFoundError, ProcessLookupError):
            return True
        time.sleep(0.01)
    return False


def test_install_retires_the_legacy_launchers(tmp_path: Path) -> None:
    environment = _install_environment(tmp_path, "venv")
    environment["ORCH_CRONTAB"] = str(_fake(tmp_path, "crontab", FAKE_CRONTAB))
    legacy = tmp_path / ".local/share/factory"
    legacy.mkdir(parents=True)
    poller = legacy / "run-poller.sh"
    poller.write_text('#!/bin/sh\nsleep 60 &\necho $! >"$HOME/child-$$"\nwait\n'
                      'touch "$HOME/poller-continued"\n', encoding="utf-8")
    poller.chmod(0o755)
    listener = legacy / "linear-webhook-service.sh"
    listener.write_text('#!/bin/sh\n[ "$1" = stop ] && touch "$HOME/legacy-stopped"\n',
                        encoding="utf-8")
    listener.chmod(0o755)
    (tmp_path / "crontab.txt").write_text(
        f"*/5 * * * * {poller} >>/tmp/x 2>&1\n"
        f"@reboot {listener} ensure\n"
        "0 3 * * * /usr/bin/true # keep\n",
        encoding="utf-8")
    poller_env = sandbox_env(tmp_path)
    pollers: list[subprocess.Popen] = []
    bystander = subprocess.Popen(["/bin/sh", "-c", f"sleep 60 # {poller}"],
                                 start_new_session=True)
    try:
        pollers.extend(subprocess.Popen(["/bin/sh", str(poller)], env=poller_env)
                       for _ in range(20))
        children = [_child(tmp_path / f"child-{proc.pid}") for proc in pollers]
        result = _install(environment)

        assert result.returncode == 0, result.stderr
        assert [proc.wait(timeout=10) for proc in pollers] == [-signal.SIGTERM] * 20
        assert not (tmp_path / "poller-continued").exists()
        assert all(_ends(child) for child in children)
        assert bystander.poll() is None
        assert not poller.exists()
        # Merged with #134: the listener path now holds the service script's
        # installed copy, which a later install leaves in place.
        assert listener.read_bytes() == (ROOT / "deploy/linear-webhook-service.sh").read_bytes()
        assert (tmp_path / "legacy-stopped").is_file()
        table = (tmp_path / "crontab.txt").read_text(encoding="utf-8")
        assert "0 3 * * * /usr/bin/true # keep" in table
        assert str(legacy) not in table
        assert f"stopped legacy {poller}" in result.stdout
        again = _install(environment)
        assert again.returncode == 0, again.stderr
        assert f"removed legacy launcher {listener}" not in again.stdout
        assert listener.exists()
    finally:
        os.killpg(bystander.pid, signal.SIGKILL)
        reap_home(tmp_path)
        for proc in (*pollers, bystander):
            if proc.poll() is None:
                proc.kill()
            proc.wait()


def test_install_leaves_the_legacy_launchers_when_the_crontab_is_unreadable(
    tmp_path: Path,
) -> None:
    environment = _install_environment(tmp_path, "venv")
    environment["ORCH_CRONTAB"] = str(_fake(
        tmp_path, "crontab", "#!/bin/sh\necho 'permission denied' >&2\nexit 1\n"))
    legacy = tmp_path / ".local/share/factory/run-poller.sh"
    legacy.parent.mkdir(parents=True)
    legacy.write_text("#!/bin/sh\n", encoding="utf-8")

    result = _install(environment)

    assert result.returncode == 1
    assert "cannot read the crontab" in result.stderr
    assert legacy.exists()


def test_profile_makes_the_state_dir_before_logging(tmp_path: Path) -> None:
    """#66 fix 3: the profile redirects into the state dir, which a reboot lost."""
    environment = _install_environment(tmp_path, "venv")
    assert _install(environment).returncode == 0
    profile = (tmp_path / ".config/factory/profile.sh").read_text(encoding="utf-8")
    state = f"{tmp_path}/.local/state/factory"

    assert profile.index(f'mkdir -p "{state}"') < profile.index(f'>>"{state}/poller-service.log"')


@pytest.mark.skipif(shutil.which("flock") is None, reason="needs flock(1)")
def test_install_copies_the_linear_service_and_the_profile_runs_its_ensure(
    tmp_path: Path,
) -> None:
    environment = _install_environment(tmp_path, "venv")
    assert _install(environment).returncode == 0
    installed = tmp_path / ".local/share/factory/linear-webhook-service.sh"
    assert installed.read_bytes() == (ROOT / "deploy/linear-webhook-service.sh").read_bytes()
    assert installed.stat().st_mode & 0o777 == 0o755
    wrapper = tmp_path / ".local/bin/orch"
    wrapper.write_text("#!/bin/sh\nexec sleep 60\n", encoding="utf-8")
    held = reserved_port()
    sock = held.__enter__()
    port = port_of(sock)
    env = {
        **_profile_env(tmp_path),
        "LINEAR_WEBHOOK_PORT": str(port),
        "LINEAR_WEBHOOK_TUNNEL_HOST": "",
    }
    source = ["bash", "-c", "set -e; . deploy/profile.sh; printf ok"]
    lock = tmp_path / ".local/state/factory/linear-webhook-listener.lock"
    (tmp_path / ".config/factory/self-heal-autostart").unlink()

    try:
        off = subprocess.run(source, cwd=ROOT, env=env, text=True,
                             capture_output=True, timeout=30, check=False)
        assert off.returncode == 0 and off.stdout == "ok", off.stderr
        time.sleep(0.5)
        assert not lock.exists()

        (tmp_path / ".config/factory/linear-webhook-autostart").touch()
        on = subprocess.run(source, cwd=ROOT, env=env, text=True,
                            capture_output=True, timeout=30, check=False)
        assert on.returncode == 0 and on.stdout == "ok", on.stderr
        deadline = time.monotonic() + 15
        while not (tmp_path / ".local/state/factory/linear-webhook-listener.pid").exists():
            assert time.monotonic() < deadline, "the profile hook never started the listener loop"
            time.sleep(0.1)
        status = subprocess.run([str(installed), "status"], env=env, text=True,
                                capture_output=True, timeout=30, check=False)
        assert status.returncode == 0, status.stdout + status.stderr
    finally:
        try:
            stopped = subprocess.run([str(installed), "stop"], env=env, text=True,
                                     capture_output=True, timeout=60, check=False)
        finally:
            held.__exit__(None, None, None)
            reap_home(tmp_path)
    assert stopped.returncode == 0, stopped.stdout + stopped.stderr


@pytest.mark.parametrize("installer", ["uv", "venv"])
def test_install_update_keeps_the_venv_running_processes_use(
    tmp_path: Path, installer: str
) -> None:
    """#219: self-deploy's `install.sh --update` installs requirements into
    the existing venv instead of recreating it; with no venv it makes one."""
    environment = _install_environment(tmp_path, installer)
    first = _install(environment, "--update")
    assert first.returncode == 0, first.stderr
    witness = tmp_path / ".local/share/factory/venv/witness"
    witness.write_text("in use", encoding="utf-8")
    (tmp_path / "requirements-installed").unlink()

    second = _install(environment, "--update")

    assert second.returncode == 0, second.stderr
    assert witness.read_text(encoding="utf-8") == "in use"
    assert (tmp_path / "requirements-installed").is_file()
    assert (tmp_path / ".local/bin/orch").is_file()
    assert (tmp_path / ".config/factory/profile.sh").is_file()

    plain = _install(environment)
    assert plain.returncode == 0, plain.stderr
    assert not witness.exists()


def _fake_proc(tmp_path: Path, nspid: str, ns: str) -> Path:
    proc = tmp_path / "fake-proc"
    (proc / "self/ns").mkdir(parents=True)
    (proc / "self/status").write_text(f"Name:\tsh\nNSpid:\t{nspid}\n", encoding="utf-8")
    (proc / "self/ns/pid").symlink_to(ns)
    return proc


def test_install_records_the_host_pid_namespace(tmp_path: Path) -> None:
    environment = _install_environment(tmp_path, "venv")

    result = _install(environment)

    assert result.returncode == 0, result.stderr
    record = tmp_path / ".config/factory/host-pidns"
    assert record.read_text(encoding="utf-8").strip() == os.readlink("/proc/self/ns/pid")
    helper = tmp_path / ".local/share/factory/host-pidns.sh"
    assert helper.read_bytes() == (ROOT / "deploy/host-pidns.sh").read_bytes()


@pytest.mark.parametrize(
    ("nspid", "ns", "extra"),
    [
        ("1728748\t61", "pid:[1]", {}),
        ("61", "pid:[4026532782]", {}),
        ("4484", None, {"ORCH_JOB_PROOF": "x"}),
        ("4484", None, {"CODEX_SANDBOX": "seatbelt"}),
    ],
    ids=["two-field-nspid", "own-proc-mount", "job", "codex-sandbox"],
)
def test_install_update_keeps_the_host_record_outside_the_host(
    tmp_path: Path, nspid: str, ns: str | None, extra: dict[str, str],
) -> None:
    environment = _install_environment(tmp_path, "venv")
    assert _install(environment).returncode == 0
    record = tmp_path / ".config/factory/host-pidns"
    host = os.readlink("/proc/self/ns/pid")
    environment |= extra
    environment["ORCH_PROC_DIR"] = str(_fake_proc(tmp_path, nspid, ns or host))

    again = _install(environment, "--update")

    assert again.returncode == 0, again.stderr
    assert "not recording the host PID namespace" in again.stderr
    assert record.read_text(encoding="utf-8").strip() == host


@pytest.mark.parametrize(
    ("attested", "holder", "refreshed"),
    [(True, False, True), (True, True, False), (False, False, False)],
    ids=["boot-record-agrees", "live-process-in-recorded-namespace", "no-boot-record"],
)
def test_install_update_refreshes_a_stale_record_only_from_the_boot_record(
    tmp_path: Path, attested: bool, holder: bool, refreshed: bool,
) -> None:
    old, new = "pid:[4026531836]", "pid:[4026532250]"
    environment = _install_environment(tmp_path, "venv")
    record = tmp_path / ".config/factory/host-pidns"
    record.parent.mkdir(parents=True, exist_ok=True)
    record.write_text(old + "\n", encoding="utf-8")
    proc = _fake_proc(tmp_path, "4484", new)
    if holder:
        (proc / "4242/ns").mkdir(parents=True)
        (proc / "4242/ns/pid").symlink_to(old)
        (proc / "4243/ns").mkdir(parents=True)
        (proc / "4243/ns/pid").touch(mode=0)
    boot = tmp_path / "factory-host-pidns"
    if attested:
        boot.write_text(new + "\n", encoding="utf-8")
        boot.chmod(0o644)
    environment |= {
        "ORCH_PROC_DIR": str(proc), "ORCH_HOST_PIDNS_ATTESTATION": str(boot),
        "ORCH_HOST_PIDNS_ATTESTATION_UID": str(os.getuid()), "WSL_DISTRO_NAME": "Ubuntu",
    }

    result = _install(environment, "--update")

    assert result.returncode == 0, result.stderr
    assert record.read_text(encoding="utf-8") == (new if refreshed else old) + "\n"
    assert ("sudo deploy/wsl-boot.sh" in result.stderr) is not attested


@pytest.mark.parametrize(
    ("nspid", "ns", "extra"),
    [
        ("1728748\t61", None, {}),
        ("61", "pid:[4026532782]", {}),
        (None, None, {"ORCH_JOB_PROOF": "x"}),
        (None, None, {"CODEX_SANDBOX": "seatbelt"}),
    ],
    ids=["two-field-nspid", "recorded-namespace-differs", "job", "codex-sandbox"],
)
def test_profile_hook_starts_nothing_outside_the_host_pid_namespace(
    tmp_path: Path, nspid: str | None, ns: str | None, extra: dict[str, str],
) -> None:
    environment = _install_environment(tmp_path, "venv")
    assert _install(environment).returncode == 0
    ran = tmp_path / "ran"
    (tmp_path / ".local/bin/orch").write_text(
        f"#!/bin/sh\ntouch {ran}\nsleep 30\n", encoding="utf-8",
    )
    config = tmp_path / ".config/factory"
    for flag in ["poller-autostart", "waiter-autostart-claude-bot", "self-heal-autostart",
                 "linear-webhook-autostart", "signin-broker-autostart"]:
        (config / flag).touch()
    state = tmp_path / ".local/state/factory"
    pidfiles = {state / "poller.pid": "1599489\n", state / "waiter-claude-bot.pid": "1667506\n"}
    for path, text in pidfiles.items():
        path.write_text(text, encoding="utf-8")
    stamps = {path: path.stat().st_mtime_ns for path in pidfiles}
    logs_before = sorted(state.glob("*.log"))
    env = _profile_env(tmp_path) | extra
    if nspid is not None:
        host = os.readlink("/proc/self/ns/pid")
        env["ORCH_PROC_DIR"] = str(_fake_proc(tmp_path, nspid, ns or host))

    try:
        sourced = subprocess.run(
            ["bash", "-c", "set -e; . deploy/profile.sh; printf ok"], cwd=ROOT, env=env,
            text=True, capture_output=True, timeout=30, check=False,
        )

        assert sourced.returncode == 0 and sourced.stdout == "ok", sourced.stderr
        assert sourced.stderr == ""
        time.sleep(2)
        assert not ran.exists()
        for path, text in pidfiles.items():
            assert path.read_text(encoding="utf-8") == text
            assert path.stat().st_mtime_ns == stamps[path]
        assert sorted(state.glob("*.log")) == logs_before
    finally:
        reap_home(tmp_path)


def test_profile_hook_still_runs_in_the_recorded_host_namespace(tmp_path: Path) -> None:
    environment = _install_environment(tmp_path, "venv")
    assert _install(environment).returncode == 0
    (tmp_path / ".config/factory/self-heal-autostart").unlink()
    (tmp_path / ".config/factory/poller-autostart").touch()
    env = _profile_env(tmp_path)
    env.pop("ORCH_JOB_PROOF", None)
    env.pop("CODEX_SANDBOX", None)
    env["ORCH_PROC_DIR"] = str(_fake_proc(tmp_path, "4484", os.readlink("/proc/self/ns/pid")))

    try:
        sourced = subprocess.run(
            ["bash", "-c", "set -e; . deploy/profile.sh; printf ok"], cwd=ROOT, env=env,
            text=True, capture_output=True, timeout=30, check=False,
        )

        assert sourced.returncode == 0 and sourced.stdout == "ok", sourced.stderr
        log = tmp_path / ".local/state/factory/poller-service.log"
        deadline = time.monotonic() + 10
        while not log.exists():
            assert time.monotonic() < deadline, "the hook did not run poller-service.sh ensure"
            time.sleep(0.1)
    finally:
        reap_home(tmp_path)


def test_profile_hook_ensures_the_signin_broker_when_its_autostart_is_on(tmp_path: Path) -> None:
    environment = _install_environment(tmp_path, "venv")
    assert _install(environment).returncode == 0
    (tmp_path / ".config/factory/self-heal-autostart").unlink()
    (tmp_path / ".config/factory/signin-broker-autostart").touch()
    env = _profile_env(tmp_path)
    env.pop("ORCH_JOB_PROOF", None)
    env.pop("CODEX_SANDBOX", None)
    env["ORCH_PROC_DIR"] = str(_fake_proc(tmp_path, "4484", os.readlink("/proc/self/ns/pid")))

    try:
        sourced = subprocess.run(
            ["bash", "-c", "set -e; . deploy/profile.sh; printf ok"], cwd=ROOT, env=env,
            text=True, capture_output=True, timeout=30, check=False,
        )

        assert sourced.returncode == 0 and sourced.stdout == "ok", sourced.stderr
        log = tmp_path / ".local/state/factory/signin-broker-service.log"
        deadline = time.monotonic() + 10
        while not log.exists():
            assert time.monotonic() < deadline, "the hook did not run signin-broker-service.sh ensure"
            time.sleep(0.1)
    finally:
        reap_home(tmp_path)


# --- settings: ~/.config/factory, never the checkout (lib/config_home.py) -----------------------

FAKE_VENV_RUNNING_ORCH = """#!/bin/sh
case "$1" in */bin/orch) exec "$REAL_PYTHON" "$@" ;; esac
"""


class Checkout:
    """A committed copy of this checkout and an empty home, for install.sh to run in."""

    def __init__(self, tmp_path: Path):
        self.home, self.root = tmp_path, tmp_path / "factory"
        for name in ("bin", "config", "deploy", "lib"):
            shutil.copytree(ROOT / name, self.root / name, ignore=shutil.ignore_patterns("__pycache__"))
        for name in ("orch.yml", "machines.yml", "requirements.txt", "requirements.lock", ".gitignore"):
            shutil.copy(ROOT / name, self.root)
        self.git("init", "--quiet", "--initial-branch=main")
        self.git("add", "-A")
        self.git("commit", "--quiet", "-m", "seed")
        self.env = _install_environment(tmp_path, "venv")
        for name in ("ORCH_CONFIG", "ORCH_NO_LOCAL_OVERLAY", "ORCH_DB"):
            self.env.pop(name, None)
        self.env.update(FAKE_VENV_PYTHON=FAKE_VENV_RUNNING_ORCH, REAL_PYTHON=sys.executable)
        self.folder = tmp_path / ".config/factory"
        self.db = tmp_path / ".local/state/factory/orch.db"

    def git(self, *args: str) -> None:
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.test", *args],
                       cwd=self.root, check=True, capture_output=True)

    def install(self, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run(["bash", str(self.root / "deploy/install.sh"), *args], cwd=self.root,
                              env=self.env, text=True, capture_output=True, check=False)

    def is_starter(self) -> bool:
        return all((self.folder / f"{name}.yml").read_bytes()
                   == (self.root / f"config/{name}.starter.yml").read_bytes() for name in ("orch", "machines"))


@pytest.fixture
def checkout(tmp_path: Path) -> Checkout:
    return Checkout(tmp_path)


def test_a_fresh_install_gets_starter_settings_not_the_checkouts(checkout: Checkout) -> None:
    result = checkout.install()
    assert result.returncode == 0, result.stderr
    assert checkout.is_starter() and checkout.db.is_file()

    again = checkout.install("--update")
    assert again.returncode == 0, again.stderr
    assert checkout.is_starter()


def test_a_fresh_install_that_stopped_halfway_still_gets_a_starter(checkout: Checkout) -> None:
    """The wrapper is in place before the settings are, so it does not mean settings exist."""
    checkout.folder.mkdir(parents=True)
    checkout.folder.chmod(0o755)
    broken = checkout.root / "config/orch.starter.yml"
    kept = broken.read_bytes()
    broken.unlink()
    assert checkout.install().returncode != 0
    assert (checkout.home / ".local/bin/orch").exists() and not checkout.db.exists()
    broken.write_bytes(kept)

    result = checkout.install()

    assert result.returncode == 0, result.stderr
    assert checkout.is_starter()


@pytest.mark.parametrize("evidence", ["db", "overlay", "edit", "autostart"])
def test_a_known_install_moves_its_own_settings(checkout: Checkout, evidence: str) -> None:
    if evidence == "db":
        checkout.db.parent.mkdir(parents=True)
        sqlite3.connect(checkout.db).close()
    elif evidence == "overlay":
        (checkout.root / "machines.local.yml").write_text(
            "devices:\n  - {name: box, slot_max: 1}\n", encoding="utf-8")
    elif evidence == "edit":
        with (checkout.root / "machines.yml").open("a", encoding="utf-8") as out:
            out.write("# mine\n")
    else:
        checkout.folder.mkdir(parents=True)
        (checkout.folder / "self-heal-autostart").touch()

    result = checkout.install("--update")

    assert result.returncode == 0, result.stderr
    names = ["orch.yml", "machines.yml"] + (["machines.local.yml"] if evidence == "overlay" else [])
    for name in names:
        assert (checkout.folder / name).read_bytes() == (checkout.root / name).read_bytes()


def test_a_move_that_fails_warns_and_the_install_goes_on_with_the_checkouts_files(
    checkout: Checkout,
) -> None:
    (checkout.root / "orch.local.yml").write_text("poll_seconds: 60\n", encoding="utf-8")
    checkout.folder.mkdir(parents=True)
    (checkout.folder / "orch.local.yml").write_text("poll_seconds: 30\n", encoding="utf-8")

    result = checkout.install("--update")

    assert result.returncode == 0, result.stderr
    assert "warning: settings not all moved out of" in result.stderr
    assert not (checkout.folder / "orch.yml").exists()
    assert checkout.db.is_file()


@pytest.mark.skipif(os.geteuid() != 0, reason="giving a checkout to another account needs root")
def test_an_account_that_does_not_own_the_checkout_writes_no_settings(checkout: Checkout) -> None:
    os.chown(checkout.root, 65534, 65534)
    result = checkout.install()
    assert "the settings are those of the account that owns" in result.stderr
    assert not (checkout.folder / "orch.yml").exists()
