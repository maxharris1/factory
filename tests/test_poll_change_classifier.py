import dataclasses
import json
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from lib import change_classifier, cli, policy_tree, self_deploy
from lib.commands import poll
from lib.commands.common import ROOT
from lib.dispatch.cycle_clock import CycleClock
from lib.queue import SQLiteJobQueue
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
from tests.test_poll_security_scan import _pr, _tracked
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


def _dispatcher(
    tmp_path: Path,
    now: list[float],
    *,
    change_classifications: bool,
    policy_roots=None,
    log=None,
):
    from lib.dispatcher import Dispatcher
    from tests.test_dispatcher import TRUSTED_LOGINS, FakeGrokDelivery, FakeReviewActions

    path = tmp_path / "orch.db"
    queue = SQLiteJobQueue(path, clock=lambda: now[0])
    dispatcher = Dispatcher(
        path,
        queue,
        trusted_logins=TRUSTED_LOGINS,
        review_actions=FakeReviewActions(),
        grok_delivery=FakeGrokDelivery(),
        log=log,
        change_classifications=change_classifications,
        policy_roots=policy_roots,
    )
    return dispatcher, queue


def _classifications(queue: SQLiteJobQueue) -> list[tuple]:
    with queue.connect() as connection:
        return [
            tuple(row)
            for row in connection.execute(
                "SELECT ticket_id, head, status, policy_sources_json, input_json "
                "FROM change_classifications ORDER BY ticket_id, head"
            )
        ]


def _user_message(row: tuple) -> str:
    return json.loads(row[4])["messages"][1]["content"]


def test_poll_writes_no_classifications_when_off(tmp_path):
    from tests.test_dispatcher import FakeSource

    dispatcher, queue = _dispatcher(tmp_path, [1000.0], change_classifications=False)
    _tracked(queue, "42")
    dispatcher.poll_once(FakeSource(_pr("42")))
    assert _classifications(queue) == []


def test_poll_enqueues_open_non_draft_prs_once_per_head(tmp_path):
    from tests.test_dispatcher import FakeSource

    now = [1000.0]
    dispatcher, queue = _dispatcher(tmp_path, now, change_classifications=True)
    _tracked(queue, "42", "43", "44", "45", "46", "47", "48")
    eligible = _pr("42", draft=False)
    others = (
        _pr("43", draft=True),
        _pr("44", merged=True),
        _pr("45", closed=True),
        _pr("46", head=None),
        _pr("47", files=None),
        _pr("48", files=()),
    )
    source = FakeSource(eligible, *others)

    dispatcher.poll_once(source)
    first = _classifications(queue)
    assert [row[:3] for row in first] == [("42", "abc", "pending")]
    assert json.loads(first[0][3]) == []
    assert "lib/auth.py" in _user_message(first[0])
    assert "Diff summary:\n````diff\n\n````" in _user_message(first[0])

    now[0] = 1060.0
    dispatcher.poll_once(source)
    assert _classifications(queue) == first

    now[0] = 1120.0
    dispatcher.poll_once(FakeSource(dataclasses.replace(eligible, current_head="def"), *others))
    assert [row[:3] for row in _classifications(queue)] == [("42", "abc", "pending"), ("42", "def", "pending")]


def test_merged_pr_read_through_a_wake_is_not_enqueued(tmp_path):
    from lib.factory_md import HoldConfig
    from tests.merge_queue_support import Board, sha

    board = Board(tmp_path, hold=HoldConfig())
    board.dispatcher.change_classifications = True
    pr = board.open("42", sha(1))
    pr.changed_files = ("lib/auth.py",)
    pr.merged = True
    with board.queue.connect() as connection:
        connection.execute(
            "INSERT INTO followup_wakes VALUES ('owner/repo', '42', 'notice', ?, 120, '{}')", (pr.head,)
        )

    board.poll()

    with board.queue.connect() as connection:
        state = connection.execute(
            "SELECT workflow_state FROM ticket_state WHERE repo = 'owner/repo' AND ticket_id = '42'"
        ).fetchone()[0]
    assert state == "merged"
    assert _classifications(board.queue) == []


def test_goal_and_criteria_come_from_issue_brief_then_pr_body(tmp_path):
    from tests.test_dispatcher import FakeSource

    def no_network():
        raise AssertionError("poll_once must not call read_issue_body")

    dispatcher, queue = _dispatcher(tmp_path, [1000.0], change_classifications=True)
    _tracked(queue, "41", "42", "43", "44")
    from_issue = _pr(
        "41",
        issue_body="## Goal\nIssue goal text.\n\n## Acceptance criteria\n- ac-1: Keep issue check\n- ac-2: Guard edge\n",
        brief_text="- Goal: Brief fallback goal\n\n### Acceptance criteria\n- ac-1: Brief criterion\n",
        pr_body="## Goal\nPR fallback goal.\n\n## Acceptance criteria\n- ac-1: PR criterion\n",
        read_issue_body=no_network,
    )
    from_brief = _pr(
        "42",
        issue_body=None,
        brief_text="- Goal: Brief goal text\n\n### Acceptance criteria\n- ac-1: Brief criterion\n",
        pr_body="## Goal\nPR fallback goal.\n\n## Acceptance criteria\n- ac-1: PR criterion\n",
        read_issue_body=no_network,
    )
    from_pr_body = _pr(
        "43",
        issue_body=None,
        brief_text=None,
        pr_body="## Goal\nPR body goal.\n\n## Acceptance criteria\n- ac-1: PR body criterion\n",
        read_issue_body=no_network,
    )
    from_title = _pr(
        "44",
        issue_body=None,
        brief_text=None,
        pr_body=None,
        read_issue_body=no_network,
    )

    dispatcher.poll_once(FakeSource(from_issue, from_brief, from_pr_body, from_title))
    rows = {row[0]: _user_message(row) for row in _classifications(queue)}

    assert "Goal: Issue goal text." in rows["41"]
    assert "ac-1: Keep issue check" in rows["41"]
    assert "ac-2: Guard edge" in rows["41"]
    assert "Brief fallback goal" not in rows["41"]

    assert "Goal: Brief goal text" in rows["42"]
    assert "ac-1: Brief criterion" in rows["42"]
    assert "PR fallback goal" not in rows["42"]

    assert "Goal: PR body goal." in rows["43"]
    assert "ac-1: PR body criterion" in rows["43"]

    assert "Goal: PR 44" in rows["44"]


def test_policy_comes_from_the_local_root(tmp_path):
    from tests.test_dispatcher import FakeSource

    root = tmp_path / "repo"
    (root / "lib").mkdir(parents=True)
    (root / "factory.md").write_text("# Repo\n\n## Risk & Invariants\nRoot risk invariant.\n", encoding="utf-8")
    (root / "lib" / "POLICY.md").write_text("Auth module policy rule.\n", encoding="utf-8")

    dispatcher, queue = _dispatcher(
        tmp_path, [1000.0], change_classifications=True, policy_roots={"Owner/Repo": root}
    )
    _tracked(queue, "42")
    dispatcher.poll_once(FakeSource(_pr("42", files=("lib/auth.py",))))

    (row,) = _classifications(queue)
    assert json.loads(row[3]) == ["factory.md", "lib/POLICY.md"]
    message = _user_message(row)
    assert "Root risk invariant." in message
    assert "Auth module policy rule." in message


def test_repo_without_a_root_gets_empty_policy(tmp_path):
    from tests.test_dispatcher import FakeSource

    dispatcher, queue = _dispatcher(
        tmp_path, [1000.0], change_classifications=True, policy_roots={"other/repo": tmp_path}
    )
    _tracked(queue, "42")
    dispatcher.poll_once(FakeSource(_pr("42")))

    (row,) = _classifications(queue)
    assert json.loads(row[3]) == []
    assert "Policy:\n````\n\n````" in _user_message(row)


def test_policy_read_error_is_logged_and_still_enqueues(tmp_path, monkeypatch):
    from tests.test_dispatcher import FakeSource

    lines: list[str] = []
    dispatcher, queue = _dispatcher(
        tmp_path, [1000.0], change_classifications=True, policy_roots={"owner/repo": tmp_path}, log=lines.append
    )
    _tracked(queue, "42")
    token = "ghp_" + "A1b2" * 9

    def boom(*_args, **_kwargs):
        raise RuntimeError(f"policy read failed {token}\nsecond line")

    monkeypatch.setattr(policy_tree, "load_policy_context", boom)
    dispatcher.poll_once(FakeSource(_pr("42")))

    with queue.connect() as connection:
        assert connection.execute("SELECT * FROM poll_errors").fetchall() == []
    log_lines = [line for line in lines if line.startswith("change-classifications:")]
    assert len(log_lines) == 1
    assert "RuntimeError" in log_lines[0]
    assert token not in log_lines[0]
    assert "\n" not in log_lines[0]
    (row,) = _classifications(queue)
    assert row[:3] == ("42", "abc", "pending")
    assert json.loads(row[3]) == []
    assert "Policy:\n````\n\n````" in _user_message(row)


def test_locked_db_is_a_lock_miss_not_a_poll_error(tmp_path, monkeypatch):
    import lib.queue as queue_mod
    from lib.dispatch import bookkeeping
    from tests.test_dispatcher import FakeSource

    monkeypatch.setattr(queue_mod, "BUSY_TIMEOUT_SECONDS", 0.01)
    monkeypatch.setattr(bookkeeping, "BOOKKEEPING_BUSY_SECONDS", 0.01)
    lines: list[str] = []
    dispatcher, queue = _dispatcher(tmp_path, [1000.0], change_classifications=True, log=lines.append)
    _tracked(queue, "42")
    lock = sqlite3.connect(queue.path, isolation_level=None)
    original = dispatcher._queue_security_scans

    def lock_before_classifications(tickets):
        original(tickets)
        lock.execute("BEGIN IMMEDIATE")

    dispatcher._queue_security_scans = lock_before_classifications
    try:
        dispatcher.poll_once(FakeSource(_pr("42")))
    finally:
        if lock.in_transaction:
            lock.execute("ROLLBACK")
        lock.close()

    with queue.connect() as connection:
        assert connection.execute("SELECT * FROM poll_errors").fetchall() == []
    assert "change_classifications" in dispatcher.lock_ledger.summary()
    assert len([line for line in lines if line.startswith("change-classifications:")]) == 1
    assert any(line.startswith("lock misses:") and "change_classifications" in line for line in lines), lines
    assert _classifications(queue) == []


def test_enqueue_failure_is_logged_redacted_not_a_poll_error(tmp_path, monkeypatch):
    from tests.test_dispatcher import FakeSource

    lines: list[str] = []
    dispatcher, queue = _dispatcher(tmp_path, [1000.0], change_classifications=True, log=lines.append)
    _tracked(queue, "42")
    token = "ghp_" + "A1b2" * 9

    def boom(*_args, **_kwargs):
        raise RuntimeError(f"failed with {token}\nsecond line")

    monkeypatch.setattr(change_classifier, "enqueue", boom)
    dispatcher.poll_once(FakeSource(_pr("42")))

    with queue.connect() as connection:
        assert connection.execute("SELECT * FROM poll_errors").fetchall() == []
    log_lines = [line for line in lines if line.startswith("change-classifications:")]
    assert len(log_lines) == 1
    assert "RuntimeError" in log_lines[0]
    assert token not in log_lines[0]
    assert "\n" not in log_lines[0]
    assert _classifications(queue) == []


def _runtime_orch(tmp_path: Path, name: str, block: str) -> Path:
    base = (
        "poll_seconds: 60\n"
        "grok:\n  webhook_url_env: U\n  webhook_key_env: K\n"
        "trusted_logins:\n  grok-login: [grok-bot]\n"
        "projects:\n  - repo: owner/repo\n    factory_ref: main\n"
    )
    path = tmp_path / name
    path.write_text(base + block, encoding="utf-8")
    return path


def test_runtime_enables_classifications_with_local_policy_root(tmp_path, monkeypatch):
    db_path = tmp_path / "rt" / "orch.db"
    orch = _runtime_orch(tmp_path, "shadow.yml", _SHADOW)
    monkeypatch.setenv("CLASSIFIER_KEY", "k")

    created, _ = poll._runtime(db_path, orch, create=True)
    assert created.change_classifications is False
    assert created.policy_roots == {}

    own = self_deploy.own_repo(ROOT)
    assert own
    enabled_rt, _ = poll._runtime(db_path, orch, create=False)
    assert enabled_rt.change_classifications is True
    assert enabled_rt.policy_roots == {own.lower(): ROOT}

    monkeypatch.delenv("CLASSIFIER_KEY", raising=False)
    unset_rt, _ = poll._runtime(db_path, orch, create=False)
    assert unset_rt.change_classifications is False
    assert unset_rt.policy_roots == {}


@pytest.mark.parametrize(
    "block",
    [
        pytest.param("", id="no-section"),
        pytest.param(_OFF, id="mode-off"),
    ],
)
def test_runtime_disables_classifications_when_off(tmp_path, monkeypatch, block):
    db_path = tmp_path / "rt" / "orch.db"
    orch = _runtime_orch(tmp_path, "orch.yml", block)
    monkeypatch.setenv("CLASSIFIER_KEY", "k")
    poll._runtime(db_path, orch, create=True)

    dispatcher, _ = poll._runtime(db_path, orch, create=False)
    assert dispatcher.change_classifications is False
    assert dispatcher.policy_roots == {}
