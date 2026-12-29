import ast
import copy
import json
import os
import re
import shutil
import signal
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from lib import cli, waiter
from lib.commands import db as db_command
from lib.commands import poll as poll_command
from lib.commands import qa as qa_command
from lib.github_actions import GitHubReviewActions
from lib.orch_yml import OrchConfig, Project
from lib.queue import SQLiteJobQueue
from lib.state_backup import BackupError
from tests.test_dashboard import add_job, add_ticket, make_db

ROOT = Path(__file__).resolve().parents[1]

VALID = {
    "base_branch": "main",
    "tickets": "github",
    "builder": {"harness": "claude"},
    "reviewer": {"harness": "codex"},
    "review": {"rounds": {"low": 1, "high": 3}, "verify": "none"},
    "ship": "merge",
    "skills": [],
}


def run(args: list[str], cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(ROOT / "bin" / "orch"), *args],
        cwd=cwd or ROOT,
        text=True,
        capture_output=True,
        check=False,
    )


def write_factory(directory: Path, data: dict) -> Path:
    path = directory / "factory.md"
    raw = yaml.safe_dump(data, sort_keys=False)
    path.write_text(f"---\n{raw}---\n", encoding="utf-8")
    return path


def write_orch(directory: Path) -> Path:
    path = directory / "orch.yml"
    path.write_text(
        """
poll_seconds: 60
projects:
  - repo: owner/name
    factory_ref: main
grok:
  webhook_url_env: FACTORY_WEBHOOK_URL
  webhook_key_env: FACTORY_WEBHOOK_KEY
""".lstrip(),
        encoding="utf-8",
    )
    return path


def test_check_config_rejects_repo_placeholder_from_another_directory(
    tmp_path: Path,
) -> None:
    result = run(["check-config"], cwd=tmp_path)
    assert result.returncode == 1
    assert "linear_project_id must be a project id" in result.stderr


def test_check_config_allows_repo_placeholder_only_with_explicit_flag() -> None:
    result = run(["check-config", "--allow-placeholders"])

    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "ok"
    assert (
        "warning: accepted placeholder "
        "projects[0].linear_project_id"
    ) in result.stderr


def test_allow_placeholders_still_runs_other_orch_validation(
    tmp_path: Path,
) -> None:
    path = tmp_path / "orch.yml"
    path.write_text(
        "poll_seconds: 45\nprojects:\n"
        "  - repo: owner/name\n"
        "    linear_project_id: REPLACE_WITH_LINEAR_PROJECT_ID\n",
        encoding="utf-8",
    )

    result = run(
        [
            "check-config",
            "--orch",
            str(path),
            "--allow-placeholders",
        ]
    )

    assert result.returncode == 1
    assert "poll_seconds must be 30 or 60" in result.stderr


def test_check_config_accepts_the_minimal_orch_example() -> None:
    result = run(["check-config", "--orch", str(ROOT / "config" / "orch.example.yml")])
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "ok"


def test_init_db_works_before_the_settings_are_filled_in(tmp_path: Path) -> None:
    database = tmp_path / "orch.db"

    result = run(["init-db", "--db", str(database)])

    assert result.returncode == 0, result.stderr
    assert database.is_file()


def test_poll_rejects_a_repo_placeholder(tmp_path: Path) -> None:
    database = tmp_path / "orch.db"
    database.write_bytes(b"not-used")

    result = run(["poll", "--db", str(database)])

    assert result.returncode == 1
    assert "linear_project_id must be a project id" in result.stderr


def test_check_config_refuses_a_missing_field(tmp_path: Path) -> None:
    data = copy.deepcopy(VALID)
    del data["ship"]
    path = write_factory(tmp_path, data)
    result = run(["check-config", "--factory", str(path)])
    assert result.returncode == 1
    assert "missing required field 'ship'" in result.stderr
    assert "ok" not in result.stdout


def test_check_config_refuses_an_unknown_field(tmp_path: Path) -> None:
    data = copy.deepcopy(VALID)
    data["owner_bot"] = "grok"
    path = write_factory(tmp_path, data)
    result = run(["check-config", "--factory", str(path)])
    assert result.returncode == 1
    assert "unknown field 'owner_bot'" in result.stderr
    assert "ok" not in result.stdout


def test_check_config_refuses_a_same_family_reviewer(tmp_path: Path) -> None:
    data = copy.deepcopy(VALID)
    data["reviewer"]["harness"] = "claude"
    path = write_factory(tmp_path, data)
    result = run(["check-config", "--factory", str(path)])
    assert result.returncode == 1
    assert "same-family reviewer" in result.stderr


def test_check_config_refuses_linear_with_github_issues(tmp_path: Path) -> None:
    data = copy.deepcopy(VALID)
    data["tickets"] = "linear"
    data["github_issues"] = True
    path = write_factory(tmp_path, data)
    result = run(["check-config", "--factory", str(path)])
    assert result.returncode == 1
    assert "github_issues is true" in result.stderr


def test_check_config_refuses_linear_with_github_labels(tmp_path: Path) -> None:
    data = copy.deepcopy(VALID)
    data["tickets"] = "linear"
    data["github_labels"] = True
    path = write_factory(tmp_path, data)
    result = run(["check-config", "--factory", str(path)])
    assert result.returncode == 1
    assert "github_labels is true" in result.stderr


def test_check_config_warns_on_an_unknown_model_and_exits_zero(tmp_path: Path) -> None:
    data = copy.deepcopy(VALID)
    data["reviewer"]["model"] = "not-a-real-model"
    path = write_factory(tmp_path, data)
    orch = write_orch(tmp_path)
    result = run(
        ["check-config", "--orch", str(orch), "--factory", str(path)]
    )
    assert result.returncode == 0, result.stderr
    assert "warning: unknown model name 'not-a-real-model'" in result.stderr
    assert result.stdout.strip() == "ok"


def test_poll_requires_a_database_path() -> None:
    result = run(["poll"], cwd=ROOT)
    assert result.returncode == 1
    assert "pass --db or set ORCH_DB" in result.stderr
    assert "Traceback" not in result.stderr


def test_poll_refuses_a_missing_database(tmp_path: Path) -> None:
    database = tmp_path / "missing.db"

    result = run(["poll", "--db", str(database), "--once"])

    assert result.returncode == 1
    assert "does not exist; run orch init-db first" in result.stderr
    assert not database.exists()


def test_poll_refuses_a_sqlite_file_without_a_jobs_table(tmp_path: Path) -> None:
    database = tmp_path / "orch.db"
    connection = sqlite3.connect(database)
    connection.execute("CREATE TABLE other (id INTEGER)")
    connection.close()
    orch = tmp_path / "orch.yml"
    orch.write_text(
        """
poll_seconds: 60
projects:
  - repo: owner/name
    factory_ref: main
grok:
  webhook_url_env: FACTORY_WEBHOOK_URL
  webhook_key_env: FACTORY_WEBHOOK_KEY
trusted_logins:
  someone:
    - grok-bot
""".lstrip(),
        encoding="utf-8",
    )
    before = database.read_bytes()

    result = run(["poll", "--db", str(database), "--orch", str(orch), "--once"])

    assert result.returncode == 1
    assert "no jobs table" in result.stderr
    assert "Traceback" not in result.stderr
    assert database.read_bytes() == before


def test_poll_lock_refuses_a_second_poller(tmp_path: Path) -> None:
    database = tmp_path / "orch.db"
    database.write_bytes(b"database")

    with cli._poll_lock(database):
        with pytest.raises(ValueError, match="another orch poll"):
            with cli._poll_lock(database):
                pass


@pytest.mark.parametrize(("locked", "spilled"), [("orch.db", "alias.db"), ("alias.db", "orch.db")])
def test_poll_lock_is_shared_by_a_symlinked_database(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], locked: str, spilled: str
) -> None:
    database = tmp_path / "orch.db"
    original = json.dumps({"instruction": "keep inline while locked"})
    with sqlite3.connect(database) as connection:
        connection.execute("CREATE TABLE jobs (id TEXT, detail TEXT)")
        connection.execute("INSERT INTO jobs VALUES (?, ?)", ("j1", original))
    (tmp_path / "alias.db").symlink_to(database)

    with cli._poll_lock(tmp_path / locked):
        rc = cli.main(["db-spill-detail", "--db", str(tmp_path / spilled), "--vacuum"])

    assert rc == 1
    assert "another orch poll owns" in capsys.readouterr().err
    with sqlite3.connect(database) as connection:
        assert connection.execute("SELECT detail FROM jobs").fetchone() == (original,)


def _spill_db(tmp_path: Path, cold: int = 2, blob: int = 5000) -> Path:
    db = tmp_path / "state" / "orch.db"
    db.parent.mkdir()
    make_db(db)
    with sqlite3.connect(db) as connection:
        add_ticket(connection, "maxharris1/cleffy", "90", state="merged")
        add_job(connection, "live", state="running", ticket_id="90", detail='{"instruction":"go","round":"1/3"}')
        for index in range(cold):
            add_job(connection, f"cold-{index}", state="done", ticket_id="90", detail=f'{{"log":"{"x" * blob}","pr_number":"90"}}')
    return db


def _details(db: Path) -> dict[str, str]:
    with sqlite3.connect(db) as connection:
        return dict(connection.execute("SELECT id, detail FROM jobs"))


def _size(db: Path) -> int:
    wal = Path(f"{db}-wal")
    return db.stat().st_size + (wal.stat().st_size if wal.exists() else 0)


def test_db_spill_detail_dry_run_reads_without_the_poller_lock(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    db = _spill_db(tmp_path)
    before = db.read_bytes()

    with cli._poll_lock(db):
        rc = cli.main(["db-spill-detail", "--db", str(db), "--dry-run"])

    out = capsys.readouterr().out
    assert rc == 0
    assert re.search(r"^live: 1 rows, \d+ inline bytes$", out, re.M)
    assert re.search(r"^replayable: 0 rows, 0 inline bytes$", out, re.M)
    assert re.search(r"^cold: 2 rows, \d+ inline bytes$", out, re.M)
    assert re.search(r"^would strip: 0 skill_preflight file maps, 0 inline bytes$", out, re.M)
    assert re.search(r"^would move: 10004 bytes$", out, re.M)
    assert re.search(r"^non-object rows: 0$", out, re.M)
    assert re.search(r"^  log +10004$", out, re.M)
    assert re.search(r"^  pr_number +8$", out, re.M)
    assert re.search(r"^  instruction +4$", out, re.M)
    assert db.read_bytes() == before
    assert not (db.parent / "job-detail").exists()


def test_db_spill_detail_refuses_dry_run_with_vacuum(tmp_path: Path) -> None:
    db = _spill_db(tmp_path)

    assert cli.main(["db-spill-detail", "--db", str(db), "--dry-run", "--vacuum"]) == 2


def test_db_spill_detail_spills_after_a_checked_backup(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    db = _spill_db(tmp_path)
    with sqlite3.connect(db) as connection:
        add_job(connection, "preflight", state="done", ticket_id="90",
                detail='{"skill_preflight":{"files":{"a":"b"}}}')

    rc = cli.main(["db-spill-detail", "--db", str(db), "--dir", str(tmp_path / "backups")])

    out = capsys.readouterr().out
    [backup] = (tmp_path / "backups").glob("orch-*-pre-spill.db")
    assert rc == 0
    with sqlite3.connect(backup) as connection:
        assert connection.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
    assert f"backup: {backup}" in out
    assert f"restore with: orch restore-db --db {db} --backup {backup}" in out
    assert re.search(r"^stripped 1 skill_preflight file maps, -?\d+ inline bytes$", out, re.M)
    assert re.search(r"^moved 1 jobs by key, 2 cold jobs$", out, re.M)
    assert re.search(r"^moved \d+ inline bytes$", out, re.M)
    assert sorted((db.parent / "job-detail").iterdir()) == [
        db.parent / "job-detail" / f"{job}.json" for job in ("cold-0", "cold-1", "live")
    ]
    assert all(len(detail) < 100 for detail in _details(db).values())


def _corrupt(path: Path) -> None:
    with path.open("r+b") as handle:
        handle.seek(path.stat().st_size // 2)
        handle.write(b"\xff" * 8192)
        handle.seek(0)
        handle.write(b"\x00" * 100)


@pytest.mark.parametrize(("failure", "message"), [("backup", "disk full"), ("check", "integrity")])
def test_db_spill_detail_writes_nothing_when_the_backup_fails(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    failure: str,
    message: str,
) -> None:
    db = _spill_db(tmp_path)
    details = _details(db)
    real = db_command.labelled_backup

    def failing(*args):
        if failure == "backup":
            raise BackupError("disk full")
        target, pruned = real(*args)
        _corrupt(target)
        return target, pruned

    monkeypatch.setattr(db_command, "labelled_backup", failing)

    rc = cli.main(["db-spill-detail", "--db", str(db), "--dir", str(tmp_path / "backups")])

    assert rc == 1
    assert message in capsys.readouterr().err
    assert _details(db) == details
    assert not (db.parent / "job-detail").exists()


def test_db_spill_detail_vacuum_shrinks_the_database(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    db = _spill_db(tmp_path, cold=300, blob=80_000)
    before = _size(db)

    rc = cli.main(["db-spill-detail", "--db", str(db), "--dir", str(tmp_path / "backups"), "--vacuum"])

    out = capsys.readouterr().out
    assert rc == 0
    assert _size(db) < before / 10
    assert f"vacuumed {db}: {before} -> {_size(db)} bytes" in out


def test_db_spill_detail_vacuum_refuses_while_a_waiter_holds_its_lock(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    db = _spill_db(tmp_path)
    details = _details(db)
    fd = waiter.hold_waiter_lock(db, "claude-bot")
    try:
        rc = cli.main(["db-spill-detail", "--db", str(db), "--dir", str(tmp_path / "backups"), "--vacuum"])
    finally:
        os.close(fd)

    assert rc == 1
    assert str(waiter.lock_path(db, "claude-bot")) in capsys.readouterr().err
    assert not (tmp_path / "backups").exists()
    assert _details(db) == details
    assert not (db.parent / "job-detail").exists()


def test_vacuum_runs_only_inside_db_spill_detail() -> None:
    hits = []
    for path in sorted(Path(cli.__file__).parent.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        spill = [
            node
            for node in ast.walk(tree)
            if isinstance(node, ast.FunctionDef) and node.name == "_db_spill_detail" and (path.name == "cli.py" or path.parent.name == "commands")
        ]
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                if re.search(r"(?:^|;)\s*VACUUM\b", node.value, re.I):
                    inside = any(f.lineno <= node.lineno <= f.end_lineno for f in spill)
                    hits.append((path.name, node.lineno, inside))

    assert hits
    assert all(inside for _name, _line, inside in hits), hits


def test_poll_reloads_the_machines_yml_it_was_started_with(tmp_path: Path) -> None:
    database = tmp_path / "orch.db"
    orch = tmp_path / "orch.yml"
    orch.write_text(
        "poll_seconds: 60\n"
        "grok:\n  webhook_url_env: U\n  webhook_key_env: K\n"
        "trusted_logins:\n  grok-login: [grok-bot]\n"
        "projects:\n  - repo: acme/widgets\n    factory_ref: main\n",
        encoding="utf-8",
    )
    machines = tmp_path / "machines.yml"
    box = "devices:\n  - name: box\n    local: true\n    slot_max: {}\n    harnesses: {{claude: claude-bot}}\n"
    machines.write_text(box.format(1), encoding="utf-8")
    cli._runtime(database, orch, create=True)
    dispatcher, _ = cli._runtime(database, orch, create=False, machines_path=machines)
    assert dispatcher.devices.config.device("box").slot_max == 1

    machines.write_text(box.format(2), encoding="utf-8")
    os.utime(machines, ns=(10**18, 10**18))
    dispatcher.devices.reload()

    assert dispatcher.devices.config.device("box").slot_max == 2


def test_poll_sees_a_machines_yml_edit_made_while_it_started(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database = tmp_path / "orch.db"
    orch = tmp_path / "orch.yml"
    orch.write_text(
        "poll_seconds: 60\n"
        "grok:\n  webhook_url_env: U\n  webhook_key_env: K\n"
        "trusted_logins:\n  grok-login: [grok-bot]\n"
        "projects:\n  - repo: acme/widgets\n    factory_ref: main\n",
        encoding="utf-8",
    )
    machines = tmp_path / "machines.yml"
    box = "devices:\n  - name: box\n    local: true\n    slot_max: {}\n    harnesses: {{claude: claude-bot}}\n"
    machines.write_text(box.format(1), encoding="utf-8")
    cli._runtime(database, orch, create=True)
    built = poll_command._device_pool

    def edited_after_the_read(queue, config, path, **kwargs):
        machines.write_text(box.format(2), encoding="utf-8")
        os.utime(machines, ns=(10**18, 10**18))
        return built(queue, config, path, **kwargs)

    monkeypatch.setattr(poll_command, "_device_pool", edited_after_the_read)
    dispatcher, _ = cli._runtime(database, orch, create=False, machines_path=machines)
    assert dispatcher.devices.config.device("box").slot_max == 1
    assert dispatcher.devices.pool.pins.path == orch

    dispatcher.devices.reload()

    assert dispatcher.devices.config.device("box").slot_max == 2


def test_init_db_creates_dispatcher_schema(tmp_path: Path) -> None:
    database = tmp_path / "state" / "orch.db"
    orch = write_orch(tmp_path)

    result = run(["init-db", "--db", str(database), "--orch", str(orch)])

    assert result.returncode == 0, result.stderr
    assert result.stdout == "ok\n"
    connection = sqlite3.connect(database)
    try:
        tables = {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )
        }
    finally:
        connection.close()
    assert {"jobs", "tracked_tickets", "handled_comments"} <= tables


def test_doctor_runtime_requires_orch_db(monkeypatch, capsys) -> None:
    monkeypatch.delenv("ORCH_DB", raising=False)

    assert cli.main(["doctor-runtime"]) == 1
    assert "ORCH_DB is not set" in capsys.readouterr().err


def healthy_runtime(tmp_path: Path, monkeypatch, capsys) -> None:
    database = tmp_path / "orch.db"
    orch_config = tmp_path / "orch.yml"
    orch_config.write_text(
        (ROOT / "orch.yml").read_text(encoding="utf-8").replace(
            "REPLACE_WITH_LINEAR_PROJECT_ID",
            "test-linear-project-id",
        )
        + "\ntrusted_linear_users:\n  test-user-id: [grok-bot]\n",
        encoding="utf-8",
    )
    assert cli.main(
        [
            "init-db",
            "--db",
            str(database),
            "--orch",
            str(orch_config),
        ]
    ) == 0
    capsys.readouterr()
    wrapper = tmp_path / ".local/bin/orch"
    wrapper.parent.mkdir(parents=True)
    wrapper.write_text("#!/bin/sh\n", encoding="utf-8")
    wrapper.chmod(0o755)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("PATH", str(wrapper.parent))
    monkeypatch.setenv("ORCH_DB", str(database))


def test_doctor_runtime_accepts_existing_sqlite_db(
    tmp_path: Path,
    monkeypatch,
    capsys,
) -> None:
    healthy_runtime(tmp_path, monkeypatch, capsys)

    assert cli.main(["doctor-runtime"]) == 0
    assert capsys.readouterr().out == "ok\n"


@pytest.mark.parametrize(
    ("missing", "packages"),
    [(("yaml",), ["PyYAML"]), (("markdown_it",), ["markdown-it-py"]),
     (("yaml", "markdown_it"), ["PyYAML", "markdown-it-py"])],
    ids=["yaml", "markdown_it", "both"],
)
def test_doctor_runtime_names_each_python_module_that_does_not_import(
    tmp_path: Path, monkeypatch, capsys, missing: tuple[str, ...], packages: list[str]
) -> None:
    healthy_runtime(tmp_path, monkeypatch, capsys)
    for module in missing:
        monkeypatch.setitem(sys.modules, module, None)

    assert cli.main(["doctor-runtime"]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err.splitlines() == [
        f"orch doctor-runtime: {package} ({module}) is not importable under {sys.executable}"
        for module, package in zip(missing, packages)
    ]


@pytest.mark.parametrize(
    ("missing", "packages"),
    [(("yaml",), ["PyYAML"]), (("markdown_it",), ["markdown-it-py"]),
     (("yaml", "markdown_it"), ["PyYAML", "markdown-it-py"])],
    ids=["yaml", "markdown_it", "both"],
)
def test_bin_orch_doctor_runtime_names_each_python_module_that_does_not_import(
    tmp_path: Path, missing: tuple[str, ...], packages: list[str]
) -> None:
    for module in missing:
        (tmp_path / f"{module}.py").write_text(
            f"raise ImportError('no {module}')\n", encoding="utf-8"
        )
    env = {key: value for key, value in os.environ.items() if key != "ORCH_DB"}
    env["PYTHONPATH"] = str(tmp_path)

    result = subprocess.run(
        [sys.executable, str(ROOT / "bin" / "orch"), "doctor-runtime"],
        cwd=ROOT, env=env, text=True, capture_output=True, check=False,
    )

    assert result.returncode == 1
    assert "Traceback" not in result.stderr
    lines = result.stderr.splitlines()
    for module, package in zip(missing, packages):
        assert (
            f"orch doctor-runtime: {package} ({module}) is not importable under {sys.executable}"
            in lines
        )
    assert "orch doctor-runtime: ORCH_DB is not set" in lines


def test_doctor_runtime_rejects_database_without_runtime_tables(
    tmp_path: Path,
    monkeypatch,
    capsys,
) -> None:
    database = tmp_path / "orch.db"
    sqlite3.connect(database).close()
    wrapper = tmp_path / ".local/bin/orch"
    wrapper.parent.mkdir(parents=True)
    wrapper.write_text("#!/bin/sh\n", encoding="utf-8")
    wrapper.chmod(0o755)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("PATH", str(wrapper.parent))
    monkeypatch.setenv("ORCH_DB", str(database))

    assert cli.main(["doctor-runtime"]) == 1
    assert "database is missing runtime tables" in capsys.readouterr().err


def test_check_config_accepts_the_minimal_machines_example() -> None:
    result = run(
        [
            "check-config",
            "--orch",
            str(ROOT / "config" / "orch.example.yml"),
            "--machines",
            str(ROOT / "config" / "machines.example.yml"),
        ]
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "ok"
    assert result.stderr == ""


def test_check_config_skips_shipped_machines_placeholder_device_with_a_warning() -> None:
    result = run(
        [
            "check-config",
            "--orch",
            str(ROOT / "config" / "orch.example.yml"),
            "--machines",
            "machines.yml",
        ]
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "ok"
    for field in ("workdir_root", "ssh_alias"):
        assert (
            "machines.yml: warning: skipping device 'mac': "
            f"devices[2].{field} is an install placeholder; it will not be scheduled"
        ) in result.stderr
    assert "devices[0]." not in result.stderr
    assert "devices[1]." not in result.stderr


def test_check_config_still_fails_a_real_error_beside_a_placeholder_device(
    tmp_path: Path,
) -> None:
    machines = tmp_path / "machines.yml"
    machines.write_text(
        "orch_host: pc\n"
        "devices:\n"
        "  - name: pc\n"
        "    tailscale_name: pc.example.ts.net\n"
        "    slot_max: 0\n"
        "    harnesses: {claude: claude-bot}\n"
        "    workdir_root: /home/{bot}/factory-work\n"
        "    ssh_alias: pc-{bot}\n"
        "    factory_root: /home/{bot}/factory\n"
        "  - name: mac\n"
        "    tailscale_name: mac.example.ts.net\n"
        "    slot_max: 2\n"
        "    harnesses: {claude: claude-bot}\n"
        "    workdir_root: REPLACE_WITH_MAC_WORKDIR_ROOT\n"
        "    ssh_alias: mac-{bot}\n"
        "    factory_root: /Users/{bot}/factory\n",
        encoding="utf-8",
    )

    result = run(
        [
            "check-config",
            "--orch",
            str(ROOT / "config" / "orch.example.yml"),
            "--machines",
            str(machines),
        ]
    )

    assert result.returncode == 1
    assert result.stdout.strip() != "ok"
    assert f"{machines}: devices[0].slot_max must be a positive integer" in result.stderr
    assert (
        f"{machines}: warning: skipping device 'mac': "
        "devices[1].workdir_root is an install placeholder; it will not be scheduled"
    ) in result.stderr


def test_check_config_reports_machines_placeholders_and_disabled_devices() -> None:
    result = run(
        [
            "check-config",
            "--orch",
            "orch.yml",
            "--machines",
            "machines.yml",
            "--allow-placeholders",
        ]
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "ok"
    assert "devices[1]." not in result.stderr
    for line in (
        "machines.yml: warning: skipping device 'mac': "
        "devices[2].workdir_root is an install placeholder; it will not be scheduled",
        "machines.yml: warning: device 'mac' is disabled (enabled: false); "
        "it will not be scheduled",
    ):
        assert line in result.stderr
    assert "device 'pc' is disabled" not in result.stderr


def test_bare_check_config_covers_the_shipped_machines_yml() -> None:
    result = run(["check-config", "--allow-placeholders"])

    assert result.returncode == 0, result.stderr
    assert "machines.yml: warning: device 'mac' is disabled" in result.stderr


def test_check_config_refuses_a_machines_schema_error(tmp_path: Path) -> None:
    path = tmp_path / "machines.yml"
    path.write_text(
        "devices:\n"
        "  - name: pc\n"
        "    tailscale_name: pc.example.ts.net\n"
        "    slot_max: 2\n"
        "    harnesses: {claude: codex-bot}\n"
        "    workdir_root: /mnt/c/work\n",
        encoding="utf-8",
    )

    result = run(
        [
            "check-config",
            "--orch",
            str(ROOT / "config" / "orch.example.yml"),
            "--machines",
            str(path),
            "--allow-placeholders",
        ]
    )

    assert result.returncode == 1
    assert "devices[0].workdir_root must not be under /mnt/" in result.stderr
    assert "devices[0].harnesses.claude must be 'claude-bot'" in result.stderr


# --- #108 Unit 1: orch job cancel (#66) -------------------------------------------


def _cancel_queue(tmp_path: Path):
    from lib.queue import JobRequest
    from tests.test_dispatcher import setup

    queue = setup(tmp_path)[1]
    job = queue.enqueue(
        JobRequest(
            repo="owner/repo",
            ticket_id="42",
            action="review",
            recipient="codex",
            source_comment_id="ready-1",
            timeout_seconds=3600,
        ),
        dedupe_key="review:k",
    )
    return queue, job


def _job_state(queue, job_id: str) -> str:
    with queue.connect() as connection:
        return str(
            connection.execute("SELECT state FROM jobs WHERE id = ?", (job_id,)).fetchone()[0]
        )


def test_job_cancel_cancels_a_queued_job(tmp_path: Path, capsys) -> None:
    queue, job = _cancel_queue(tmp_path)

    code = cli.main(["job", "cancel", job.id, "--db", str(queue.path), "--reason", "bad replay"])

    assert code == 0
    assert capsys.readouterr().out == (
        f"cancelled {job.id} (owner/repo#42 review -> codex)\n"
    )
    assert _job_state(queue, job.id) == "cancelled"
    with queue.connect() as connection:
        detail = connection.execute(
            "SELECT detail FROM job_events WHERE job_id = ? AND event = 'cancelled'",
            (job.id,),
        ).fetchone()[0]
    assert detail == "bad replay"


def test_job_cancel_refuses_a_running_job(tmp_path: Path, capsys) -> None:
    queue, job = _cancel_queue(tmp_path)
    assert queue.claim("codex") is not None

    code = cli.main(["job", "cancel", job.id, "--db", str(queue.path)])

    assert code == 1
    assert "job is running; stop its worker first" in capsys.readouterr().err
    assert _job_state(queue, job.id) == "running"


def test_job_cancel_of_an_unknown_job_exits_2(tmp_path: Path, capsys) -> None:
    queue, _job = _cancel_queue(tmp_path)

    assert cli.main(["job", "cancel", "nope", "--db", str(queue.path)]) == 2
    assert "unknown job nope" in capsys.readouterr().err


TOKEN_VARIABLES = ("GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN")
RETRY_GH = """\
import json, os, sys
with open(os.environ["RETRY_GH_LOG"], "a", encoding="utf-8") as handle:
    tokens = sorted(name for name in {tokens!r} if name in os.environ)
    handle.write(json.dumps({{"argv": sys.argv[1:], "tokens": tokens}}) + "\\n")
status = os.environ.get("RETRY_GH_STATUS")
if status:
    print(f"gh: Resource not accessible (HTTP {{status}})", file=sys.stderr)
    sys.exit(1)
print(json.dumps({{"id": 987654}}))
"""


@pytest.fixture
def retry_gh(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    directory = tmp_path / "retry-gh"
    directory.mkdir()
    fallback = None
    script = _write_retry_gh(directory)
    if not os.access(script, os.X_OK):
        fallback = Path(tempfile.mkdtemp(prefix="pytest-retry-gh-", dir="/tmp"))
        directory, script = fallback, _write_retry_gh(fallback)
    log = tmp_path / "gh-calls.jsonl"
    log.write_text("", encoding="utf-8")
    monkeypatch.setenv("PATH", f"{directory}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("RETRY_GH_LOG", str(log))
    for name in TOKEN_VARIABLES:
        monkeypatch.setenv(name, "must-not-reach-gh")
    yield lambda: [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
    if fallback is not None:
        shutil.rmtree(fallback, ignore_errors=True)


def _write_retry_gh(directory: Path) -> Path:
    body = directory / "retry_gh.py"
    body.write_text(RETRY_GH.format(tokens=TOKEN_VARIABLES), encoding="utf-8")
    script = directory / "gh"
    script.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{body}" "$@"\n', encoding="utf-8")
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    return script


def _retry_db(tmp_path: Path, *, stuck: bool | None, state: str = "fixing"):
    from tests.test_dispatcher import setup

    queue = setup(tmp_path)[1]
    if stuck is not None:
        with sqlite3.connect(queue.path) as connection:
            connection.execute(
                "INSERT INTO ticket_state (repo, ticket_id, stuck, workflow_state, stuck_reason) "
                "VALUES ('owner/repo', '42', ?, ?, ?)",
                (int(stuck), state, "job-failed-2" if stuck else None),
            )
    return queue


def _posted_body(call: dict) -> str:
    argv = call["argv"]
    field = argv[argv.index("-f") + 1]
    assert field.startswith("body=")
    return field[len("body="):]


@pytest.mark.parametrize(
    "ticket",
    [
        "owner/repo#42",
        "https://github.com/owner/repo/pull/42",
        "https://github.com/owner/repo/issues/42",
        "https://github.com/owner/repo/pull/42#issuecomment-1",
    ],
)
def test_retry_posts_on_the_parsed_ticket(tmp_path: Path, retry_gh, capsys, ticket: str) -> None:
    queue = _retry_db(tmp_path, stuck=True)

    code = cli.main(["retry", ticket, "--reason", "Max: try once more", "--db", str(queue.path)])

    assert code == 0
    [call] = retry_gh()
    assert call["argv"][:4] == ["api", "-X", "POST", "repos/owner/repo/issues/42/comments"]
    assert "987654" in capsys.readouterr().out


@pytest.mark.parametrize(
    "ticket",
    [
        "owner/repo",
        "repo#42",
        "owner/repo#",
        "aut0-code/aut0#AUT-7",
        "https://linear.app/aut0/issue/AUT-7",
        "https://gitlab.com/owner/repo/pull/42",
        "https://github.com/owner/repo/commit/42",
    ],
)
def test_retry_rejects_anything_but_a_github_ticket(retry_gh, ticket: str) -> None:
    assert cli.main(["retry", ticket, "--reason", "why", "--force"]) == 2
    assert retry_gh() == []


def test_retry_names_linear_as_out_of_scope(retry_gh, capsys) -> None:
    assert cli.main(["retry", "aut0-code/aut0#AUT-7", "--reason", "why", "--force"]) == 2
    assert "Linear tickets are out of scope" in capsys.readouterr().err


def test_retry_needs_a_reason(retry_gh) -> None:
    assert cli.main(["retry", "owner/repo#42", "--reason", "  ", "--force"]) == 2
    assert cli.main(["retry", "owner/repo#42", "--force"]) == 2
    assert retry_gh() == []


@pytest.mark.parametrize(
    ("stuck", "shown"), [(False, "state fixing"), (None, "state untracked")]
)
def test_retry_refuses_a_ticket_that_is_not_stuck(
    tmp_path: Path, retry_gh, capsys, stuck: bool | None, shown: str
) -> None:
    queue = _retry_db(tmp_path, stuck=stuck)

    code = cli.main(["retry", "Owner/Repo#42", "--reason", "why", "--db", str(queue.path)])

    assert code == 1
    assert f"not stuck ({shown}); nothing to retry" in capsys.readouterr().err
    assert retry_gh() == []


def _fix_running_on_pc(tmp_path: Path, *, failing: bool, pc_enabled: bool) -> tuple[Path, Path]:
    from lib.device_pool import DevicePool
    from lib.queue import JobRequest
    from tests.test_remote_start import config_of, machines_file

    queue = _retry_db(tmp_path, stuck=False)
    queue.enqueue(
        JobRequest(
            repo="owner/repo",
            ticket_id="42",
            action="fix",
            recipient="claude",
            source_comment_id="c-1",
            timeout_seconds=3600,
        ),
        dedupe_key="fix:k",
    )
    pool = DevicePool(queue, config_of(machines_file(tmp_path, box_enabled=False)))
    assert pool.claim("claude") is not None
    if failing:
        pool.record_contact("pc", ok=False, at=100.0)
    (tmp_path / "now").mkdir()
    return queue.path, machines_file(tmp_path / "now", box_enabled=False, pc=pc_enabled)


@pytest.mark.parametrize(
    ("failing", "pc_enabled", "code"),
    [(True, True, 0), (False, False, 0), (False, True, 1)],
    ids=["unreachable", "disabled", "reachable"],
)
def test_retry_posts_for_a_job_stranded_on_its_device(
    tmp_path: Path, retry_gh, capsys, failing: bool, pc_enabled: bool, code: int
) -> None:
    db, machines = _fix_running_on_pc(tmp_path, failing=failing, pc_enabled=pc_enabled)

    assert cli.main(
        ["retry", "owner/repo#42", "--reason", "why", "--db", str(db), "--machines", str(machines)]
    ) == code

    assert len(retry_gh()) == 1 - code
    if code:
        assert "not stuck (state fixing); nothing to retry" in capsys.readouterr().err


def test_retry_reads_device_health_alone_without_a_machines_file(
    tmp_path: Path, retry_gh, capsys
) -> None:
    db, _ = _fix_running_on_pc(tmp_path, failing=True, pc_enabled=True)

    code = cli.main(
        ["retry", "owner/repo#42", "--reason", "why", "--db", str(db),
         "--machines", str(tmp_path / "missing.yml")]
    )

    assert code == 0
    assert len(retry_gh()) == 1
    assert "missing.yml" in capsys.readouterr().err


def _plan_done_with_event(tmp_path: Path, event: str | None):
    from lib.queue import JobRequest

    queue = _retry_db(tmp_path, stuck=False, state="planning")
    queue.enqueue(
        JobRequest(
            repo="owner/repo",
            ticket_id="42",
            action="plan",
            recipient="claude",
            source_comment_id="go-0",
            timeout_seconds=5400,
        ),
        dedupe_key="plan:k",
    )
    plan = queue.claim("claude")
    assert plan is not None
    queue.finish(plan.id, owner="claude", handoff_comment_id="wrong-pr-plan")
    if event is not None:
        with sqlite3.connect(queue.path) as connection:
            connection.execute(
                "INSERT INTO job_events (job_id, repo, ticket_id, action, recipient, event, "
                "detail, recorded_at) VALUES (?, 'owner/repo', '42', 'plan', 'claude', ?, ?, 101)",
                (plan.id, event, "handoff comment wrong-pr-plan is not on the ticket"),
            )
    return queue


def test_retry_allows_a_plan_whose_handoff_never_landed(tmp_path: Path, retry_gh) -> None:
    queue = _plan_done_with_event(tmp_path, "handoff-unverified")

    code = cli.main(["retry", "Owner/Repo#42", "--reason", "why", "--db", str(queue.path)])

    assert code == 0
    assert len(retry_gh()) == 1


@pytest.mark.parametrize("event", ["handoff-verified", None])
def test_retry_refuses_a_planning_ticket_whose_handoff_landed(
    tmp_path: Path, retry_gh, capsys, event: str | None
) -> None:
    queue = _plan_done_with_event(tmp_path, event)

    code = cli.main(["retry", "Owner/Repo#42", "--reason", "why", "--db", str(queue.path)])

    assert code == 1
    assert "not stuck (state planning); nothing to retry" in capsys.readouterr().err
    assert retry_gh() == []


def test_retry_refuses_while_a_harness_job_is_active(
    tmp_path: Path, retry_gh, capsys, monkeypatch: pytest.MonkeyPatch
) -> None:
    from lib.queue import JobRequest

    queue = _retry_db(tmp_path, stuck=True)
    job = queue.enqueue(
        JobRequest(
            repo="owner/repo",
            ticket_id="42",
            action="fix",
            recipient="claude",
            source_comment_id="c-1",
            timeout_seconds=3600,
        ),
        dedupe_key="fix:k",
    )
    monkeypatch.setenv("ORCH_DB", str(queue.path))

    assert cli.main(["retry", "owner/repo#42", "--reason", "why"]) == 1
    assert f"has job {job.id} fix -> claude queued" in capsys.readouterr().err
    assert retry_gh() == []


def test_retry_force_posts_without_the_check(tmp_path: Path, retry_gh) -> None:
    queue = _retry_db(tmp_path, stuck=False)

    code = cli.main(
        ["retry", "owner/repo#42", "--reason", "why", "--force", "--db", str(queue.path)]
    )

    assert code == 0
    assert len(retry_gh()) == 1


def test_retry_posts_a_grok_header_with_max_words_and_no_token(
    tmp_path: Path, retry_gh
) -> None:
    from lib.handoff import parse_comment

    queue = _retry_db(tmp_path, stuck=True)

    code = cli.main(
        ["retry", "owner/repo#42", "--reason", "Max: one more go", "--db", str(queue.path)]
    )

    assert code == 0
    [call] = retry_gh()
    assert call["tokens"] == []
    posted = parse_comment(_posted_body(call))
    assert posted.as_dict() == {"kind": "retry", "from": "grok-bot", "role": "orchestrator"}
    assert posted.body == "\nRetry requested: Max: one more go\n"


def test_retry_names_the_trusted_login_on_a_403(
    tmp_path: Path, retry_gh, capsys, monkeypatch: pytest.MonkeyPatch
) -> None:
    queue = _retry_db(tmp_path, stuck=True)
    monkeypatch.setenv("RETRY_GH_STATUS", "403")

    code = cli.main(["retry", "owner/repo#42", "--reason", "why", "--db", str(queue.path)])

    assert code == 1
    assert "trusted_logins login for grok-bot" in capsys.readouterr().err


def test_help_lists_retry(capsys) -> None:
    assert cli.main(["--help"]) == 0
    assert "retry <owner/repo>#<n> --reason TEXT" in capsys.readouterr().out


def test_qa_worker_posts_for_a_mixed_case_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    posted: list[tuple] = []

    def post_once(self, repo: str, number: int, body: str, marker: str) -> str:
        posted.append((repo, number, body, marker))
        return "comment-1"

    monkeypatch.setattr(GitHubReviewActions, "post_issue_comment_once", post_once)
    config = OrchConfig(poll_seconds=60, projects=(Project("MaxHarris1/Factory", factory_ref="main"),))
    SQLiteJobQueue(tmp_path / "orch.db", clock=lambda: 1000.0)
    worker = cli._qa_runtime(tmp_path / "orch.db", config)

    assert worker.post("MaxHarris1/Factory", 7, "body", "marker") == "comment-1"
    assert posted == [("MaxHarris1/Factory", 7, "body", "marker")]


class SweepingWorker:
    def __init__(self) -> None:
        self.calls: list[str] = []
        self.swept = threading.Event()

    def tick(self) -> None:
        self.calls.append("tick")

    def stream_activity(self) -> None:
        self.calls.append("stream")

    def sweep_bucket(self) -> None:
        self.calls.append("sweep")
        self.swept.set()

    def poll_followers(self) -> None:
        pass

    def has_active_work(self) -> bool:
        return False


def qa_worker_with(monkeypatch: pytest.MonkeyPatch, worker: SweepingWorker) -> None:
    monkeypatch.setattr(qa_command, "_runtime_config", lambda path: None)
    monkeypatch.setattr(qa_command, "_qa_runtime", lambda path, config, orch=None, *, personal_cli=None: worker)


def test_qa_worker_once_ticks_then_sweeps_the_bucket(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    worker = SweepingWorker()
    qa_worker_with(monkeypatch, worker)

    assert cli._qa_worker(["--db", str(tmp_path / "orch.db"), "--once"]) == 0
    assert worker.calls == ["tick", "stream", "sweep"]


def test_qa_worker_sweeps_the_bucket_while_a_tick_is_still_running(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    worker = SweepingWorker()

    def blocked_tick() -> None:
        assert worker.swept.wait(timeout=10), "the sweep waited for the tick"
        raise KeyboardInterrupt

    worker.tick = blocked_tick
    qa_worker_with(monkeypatch, worker)

    assert cli._qa_worker(["--db", str(tmp_path / "orch.db")]) == 130
    assert worker.calls[0] == "sweep"


def test_qa_worker_keeps_ticking_while_an_activity_poll_hangs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    worker = SweepingWorker()
    polling, release = threading.Event(), threading.Event()
    ticks: list[str] = []

    def hung_stream() -> None:
        polling.set()
        release.wait(timeout=10)

    def tick() -> None:
        assert polling.wait(timeout=10), "the activity poll never started"
        ticks.append("tick")
        if len(ticks) == 3:
            release.set()
            raise KeyboardInterrupt

    worker.stream_activity = hung_stream
    worker.tick = tick
    monkeypatch.setattr(qa_command, "time", SimpleNamespace(sleep=lambda seconds: None))
    qa_worker_with(monkeypatch, worker)

    assert cli._qa_worker(["--db", str(tmp_path / "orch.db")]) == 130
    assert ticks == ["tick"] * 3


@pytest.mark.parametrize("how", ["interrupt", "sigterm"])
def test_qa_worker_stops_background_threads_on_exit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, how: str,
) -> None:
    worker = SweepingWorker()

    def tick() -> None:
        assert worker.swept.wait(timeout=10), "the sweep never ran"
        if how == "interrupt":
            raise KeyboardInterrupt
        os.kill(os.getpid(), signal.SIGTERM)
        time.sleep(5)

    worker.tick = tick
    qa_worker_with(monkeypatch, worker)
    before = set(threading.enumerate())
    previous = signal.getsignal(signal.SIGTERM)
    try:
        if how == "interrupt":
            assert cli._qa_worker(["--db", str(tmp_path / "orch.db")]) == 130
        else:
            with pytest.raises(SystemExit) as exit_:
                cli._qa_worker(["--db", str(tmp_path / "orch.db")])
            assert exit_.value.code == 143
    finally:
        signal.signal(signal.SIGTERM, previous)

    leaked = [t.name for t in set(threading.enumerate()) - before if t.is_alive()]
    assert leaked == []


def test_db_spill_detail_docs_name_the_sequence_and_the_restore() -> None:
    text = " ".join(cli.USAGE.split())

    for phrase in (
        "db-spill-detail",
        "--dry-run",
        "--vacuum",
        "--dir",
        "pre-spill",
        "waiter-<bot>.lock",
        "restore-db --db",
        "--backup <printed backup path>",
        "job-detail/<id>.json",
        "merged readers",
        "raw SQL read",
    ):
        assert phrase in text, phrase


def test_usage_documents_security_scan() -> None:
    text = " ".join(cli.USAGE.split())
    assert "security-scan drain pending security scans or export their predictions" in text
    assert "security-scan drain [--db PATH] [--orch PATH] [--no-local-overlay]" in text
    assert "security-scan predictions --db PATH --out PATH" in text


def test_usage_documents_classify() -> None:
    text = " ".join(cli.USAGE.split())
    assert "classify drain pending change classifications or compare them with path holds" in text
    assert "classify drain [--db PATH] [--orch PATH] [--no-local-overlay]" in text
    assert "classify compare --db PATH [--json] [--predictions-out PATH]" in text
    assert "holds currently recorded" in text
