import sqlite3
from contextlib import closing

import pytest

from lib import change_classifier, cli
from lib.commands import poll
from lib.dispatch.cycle_clock import CycleClock
from tests.test_change_classifier_drain import (
    ENV,
    SETTINGS,
    _CHANGE,
    _OFF,
    _SHADOW,
    _classified,
    _ok,
    _orch_yml,
    _reply,
)
from tests.test_security_scan_drain import scripted
from tests.test_wait_brief import _Spawn


def test_has_pending_is_false_for_a_missing_db_and_does_not_create_it(tmp_path):
    db = tmp_path / "orch.db"
    assert change_classifier.has_pending(db) is False
    assert not db.exists()


def test_has_pending_is_false_without_the_table(tmp_path):
    db = tmp_path / "orch.db"
    with closing(sqlite3.connect(db)) as connection:
        connection.execute("CREATE TABLE other (x)")
        assert change_classifier.has_pending(db) is False
        assert connection.execute("SELECT name FROM sqlite_master").fetchall() == [("other",)]


def test_has_pending_is_true_only_with_a_pending_row(tmp_path):
    db = tmp_path / "orch.db"
    with closing(sqlite3.connect(db)) as connection:
        change_classifier.ensure_table(connection)
        assert change_classifier.has_pending(db) is False
        for status in ("ready", "rejected", "failed"):
            _classified(connection, "Org/repo", "42", status, status=status)
        connection.commit()
        assert change_classifier.has_pending(db) is False
        change_classifier.enqueue(connection, _CHANGE, (), 1)
        connection.commit()
    assert change_classifier.has_pending(db) is True


def _run_after_poll(after):
    clock = CycleClock(wall=lambda: 0.0, monotonic=lambda: 0.0)
    after.cycle_clock = clock
    clock.start()
    with clock.phase("after-poll"):
        after()
    return clock.end()


@pytest.mark.parametrize(
    ("block", "environ"),
    [
        pytest.param("", ENV, id="no-section"),
        pytest.param(_OFF, ENV, id="mode-off"),
        pytest.param(_SHADOW, {}, id="env-unset"),
        pytest.param(_SHADOW, {"CLASSIFIER_KEY": "  "}, id="env-blank"),
    ],
)
def test_kicker_is_not_built_with_the_feature_off(tmp_path, block, environ):
    kick = poll._change_classifier_kicker(tmp_path / "orch.db", _orch_yml(tmp_path, block), environ=environ)
    assert kick is None
    after = poll._AfterPoll(lambda: None, None, change_classifications=kick)
    assert "change-classifications" not in _run_after_poll(after)


def test_kicker_spawns_drain_with_only_child_env_and_key_when_pending(tmp_path):
    db = tmp_path / "orch.db"
    orch = _orch_yml(tmp_path)
    kept = {**ENV, "PATH": "/fake/bin", "HOME": "/fake/home", "ORCH_POLL_LOG": "/fake/poller.log"}
    decoys = {"GH_TOKEN": "fake-gh", "LINEAR_API_KEY": "fake-linear", "SCAN_KEY": "fake-scan"}
    spawn = _Spawn()
    kick = poll._change_classifier_kicker(db, orch, environ={**kept, **decoys}, spawn=spawn)

    kick()
    with closing(sqlite3.connect(db)) as connection:
        kick()
        change_classifier.ensure_table(connection)
        _classified(connection, "Org/repo", "42", "h1")
        connection.commit()
        kick()
        assert spawn.calls == []
        change_classifier.enqueue(connection, _CHANGE, (), 1)
        connection.commit()

    kick()
    kick()
    ((argv, kwargs),) = spawn.calls
    assert argv[-6:] == ["classify", "drain", "--db", str(db), "--orch", str(orch)]
    assert kwargs["env"] == kept


def test_kicker_failure_is_one_redacted_line(tmp_path, monkeypatch):
    token = "ghp_" + "A1b2" * 9

    def boom(_db):
        raise RuntimeError(f"boom {token}\nsecond line")

    monkeypatch.setattr(change_classifier, "has_pending", boom)
    lines = []
    kick = poll._change_classifier_kicker(tmp_path / "orch.db", _orch_yml(tmp_path), environ=ENV, log=lines.append)
    kick()
    (line,) = lines
    assert line.startswith("change classifications: ")
    assert token not in line
    assert "\n" not in line


def test_after_poll_runs_change_classifications_after_security_scans():
    ran = []
    after = poll._AfterPoll(
        lambda: ran.append("backup"),
        lambda: ran.append("push"),
        lambda: ran.append("kick"),
        briefs=lambda: ran.append("briefs"),
        security_scans=lambda: ran.append("scans"),
        change_classifications=lambda: ran.append("classify"),
    )
    timing = _run_after_poll(after)
    assert ran == ["backup", "push", "briefs", "scans", "classify", "kick"]
    assert timing.endswith("security-scans 0.0s, change-classifications 0.0s, self-deploy 0.0s]")


@pytest.mark.parametrize(
    ("overlay", "base_url"),
    [
        pytest.param("1", SETTINGS.base_url, id="overlay-off"),
        pytest.param("", "https://local.example/v1", id="overlay-on"),
    ],
)
def test_drain_child_uses_the_pollers_overlay_choice(tmp_path, monkeypatch, overlay, base_url):
    db = tmp_path / "orch.db"
    orch = _orch_yml(tmp_path)
    (tmp_path / "orch.local.yml").write_text("change_classifier:\n  base_url: https://local.example/v1\n")
    with closing(sqlite3.connect(db)) as connection:
        change_classifier.ensure_table(connection)
        change_classifier.enqueue(connection, _CHANGE, (), 1)
        connection.commit()

    monkeypatch.setenv("ORCH_NO_LOCAL_OVERLAY", overlay)
    spawn = _Spawn()
    environ = {**ENV, "ORCH_NO_LOCAL_OVERLAY": overlay}
    kick = poll._change_classifier_kicker(db, orch, environ=environ, spawn=spawn)
    kick()
    ((argv, kwargs),) = spawn.calls
    assert ("--no-local-overlay" in argv) == bool(overlay)
    assert kwargs["env"] == ENV

    monkeypatch.delenv("ORCH_NO_LOCAL_OVERLAY")
    for name, value in kwargs["env"].items():
        monkeypatch.setenv(name, value)
    send = scripted(_ok(_reply(None)))
    monkeypatch.setattr(change_classifier, "_default_transport", lambda: send)
    assert cli.main(argv[argv.index("classify"):]) == 0
    assert [call[0] for call in send.calls] == [f"{base_url}/chat/completions"]
    assert change_classifier.has_pending(db) is False
