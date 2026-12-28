import contextlib
import dataclasses
import json
import sqlite3
from pathlib import Path

import pytest

from lib import security_scan
from lib.dispatch.cycle_clock import CycleClock
from lib.queue import SQLiteJobQueue
from tests.test_dashboard import add_ticket
from tests.test_security_scan_drain import SECURITY_SCAN_YML, _orch_yml
from tests.test_wait_brief import _Spawn

KEY = "k-123"


def _schema_db(path: Path) -> sqlite3.Connection:
    connection = sqlite3.connect(path)
    security_scan.ensure_table(connection)
    connection.commit()
    return connection


def _insert(connection: sqlite3.Connection, head: str, status: str) -> None:
    connection.execute(
        "INSERT INTO security_scans "
        "(repo, ticket_id, head, status, input_json, surfaces_json, attempts, created_at, updated_at) "
        "VALUES ('owner/repo', '42', ?, ?, '{}', '[]', 0, 1.0, 1.0)",
        (head, status),
    )
    connection.commit()


def test_has_pending_is_false_for_a_missing_db_and_does_not_create_it(tmp_path):
    db = tmp_path / "orch.db"
    assert security_scan.has_pending(db) is False
    assert not db.exists()


def test_has_pending_is_false_without_the_table(tmp_path):
    db = tmp_path / "orch.db"
    with contextlib.closing(sqlite3.connect(db)) as connection:
        connection.execute("CREATE TABLE other (x)")
    assert security_scan.has_pending(db) is False


def test_has_pending_is_true_only_with_a_pending_row(tmp_path):
    db = tmp_path / "orch.db"
    with contextlib.closing(_schema_db(db)) as connection:
        assert security_scan.has_pending(db) is False
        for index, status in enumerate(("clean", "findings", "skipped", "rejected", "failed")):
            _insert(connection, f"h{index}", status)
        assert security_scan.has_pending(db) is False
        _insert(connection, "h-pending", "pending")
    assert security_scan.has_pending(db) is True


def _dispatcher(tmp_path: Path, now: list[float], *, security_scans: bool, log=None):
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
        security_scans=security_scans,
    )
    return dispatcher, queue


def _tracked(queue: SQLiteJobQueue, *ticket_ids: str) -> None:
    with queue.connect() as connection:
        for ticket_id in ticket_ids:
            add_ticket(connection, "owner/repo", ticket_id)
        connection.commit()


def _pr(ticket_id: str, head: str | None = "abc", files: tuple[str, ...] | None = ("lib/auth.py",), **fields):
    from tests.test_dispatcher import ticket

    return dataclasses.replace(
        ticket(head=head, ticket_id=ticket_id), changed_files=files, pr_title=f"PR {ticket_id}", **fields
    )


def _scans(queue: SQLiteJobQueue) -> list[tuple]:
    with queue.connect() as connection:
        return [
            tuple(row)
            for row in connection.execute(
                "SELECT ticket_id, head, status, surfaces_json, input_json FROM security_scans ORDER BY ticket_id, head"
            )
        ]


def test_poll_writes_no_scans_when_off(tmp_path):
    from tests.test_dispatcher import FakeSource

    dispatcher, queue = _dispatcher(tmp_path, [1000.0], security_scans=False)
    _tracked(queue, "42")
    dispatcher.poll_once(FakeSource(_pr("42")))
    assert _scans(queue) == []


def test_poll_enqueues_open_non_draft_prs_once_per_head(tmp_path):
    from tests.test_dispatcher import FakeSource

    now = [1000.0]
    dispatcher, queue = _dispatcher(tmp_path, now, security_scans=True)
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
    first = _scans(queue)
    assert [row[:3] for row in first] == [("42", "abc", "pending")]
    assert json.loads(first[0][3]) == ["auth"]
    stored = json.loads(first[0][4])
    assert (stored["pr_title"], stored["changed_files"], stored["diff_text"]) == ("PR 42", ["lib/auth.py"], "")

    now[0] = 1060.0
    dispatcher.poll_once(source)
    assert _scans(queue) == first

    now[0] = 1120.0
    dispatcher.poll_once(FakeSource(dataclasses.replace(eligible, current_head="def"), *others))
    assert [row[:3] for row in _scans(queue)] == [("42", "abc", "pending"), ("42", "def", "pending")]


def test_enqueue_failure_is_logged_redacted_not_a_poll_error(tmp_path, monkeypatch):
    from tests.test_dispatcher import FakeSource

    lines: list[str] = []
    dispatcher, queue = _dispatcher(tmp_path, [1000.0], security_scans=True, log=lines.append)
    _tracked(queue, "42")
    token = "ghp_" + "A1b2" * 9

    def boom(*_args, **_kwargs):
        raise RuntimeError(f"failed with {token}\nsecond line")

    monkeypatch.setattr(security_scan, "enqueue", boom)
    dispatcher.poll_once(FakeSource(_pr("42")))

    with queue.connect() as connection:
        assert connection.execute("SELECT * FROM poll_errors").fetchall() == []
    scan_lines = [line for line in lines if line.startswith("security-scans:")]
    assert len(scan_lines) == 1
    assert "RuntimeError" in scan_lines[0]
    assert token not in scan_lines[0]
    assert "\n" not in scan_lines[0]
    assert _scans(queue) == []


def test_locked_db_is_a_lock_miss_not_a_poll_error(tmp_path, monkeypatch):
    import lib.queue as queue_mod
    from lib.dispatch import bookkeeping
    from tests.test_dispatcher import FakeSource

    monkeypatch.setattr(queue_mod, "BUSY_TIMEOUT_SECONDS", 0.01)
    monkeypatch.setattr(bookkeeping, "BOOKKEEPING_BUSY_SECONDS", 0.01)
    lines: list[str] = []
    dispatcher, queue = _dispatcher(tmp_path, [1000.0], security_scans=True, log=lines.append)
    _tracked(queue, "42")
    lock = sqlite3.connect(queue.path, isolation_level=None)
    original = dispatcher._queue_wait_briefs

    def lock_before_scans(tickets):
        original(tickets)
        lock.execute("BEGIN IMMEDIATE")

    dispatcher._queue_wait_briefs = lock_before_scans
    try:
        dispatcher.poll_once(FakeSource(_pr("42")))
    finally:
        if lock.in_transaction:
            lock.execute("ROLLBACK")
        lock.close()

    with queue.connect() as connection:
        assert connection.execute("SELECT * FROM poll_errors").fetchall() == []
    assert len([line for line in lines if line.startswith("security-scans:")]) == 1
    assert any(line.startswith("lock misses:") and "security_scans" in line for line in lines), lines
    assert _scans(queue) == []


def _kicker(db, orch, environ=None, spawn=None, lines=None):
    from lib.commands.poll import _security_scan_kicker

    return _security_scan_kicker(
        db,
        orch,
        environ={"SCAN_KEY": KEY} if environ is None else environ,
        spawn=_Spawn() if spawn is None else spawn,
        log=(lines if lines is not None else []).append,
    )


@pytest.mark.parametrize(
    ("block", "environ"),
    [
        pytest.param("", {"SCAN_KEY": KEY}, id="no-section"),
        pytest.param(SECURITY_SCAN_YML.replace("mode: report", "mode: off"), {"SCAN_KEY": KEY}, id="mode-off"),
        pytest.param(SECURITY_SCAN_YML, {}, id="env-unset"),
        pytest.param(SECURITY_SCAN_YML, {"SCAN_KEY": "  "}, id="env-blank"),
    ],
)
def test_kicker_is_not_built_with_the_feature_off(tmp_path, block, environ):
    from lib.commands.poll import _AfterPoll

    scans = _kicker(tmp_path / "orch.db", _orch_yml(tmp_path / "config", block), environ=environ)
    assert scans is None

    after = _AfterPoll(lambda: None, lambda: None, lambda: None, security_scans=scans)
    after.cycle_clock = CycleClock(wall=lambda: 0.0, monotonic=lambda: 0.0)
    after.cycle_clock.start()
    with after.cycle_clock.phase("after-poll"):
        after()
    assert "security-scans" not in after.cycle_clock.end()


def test_kicker_spawns_drain_with_only_child_env_and_key_when_pending(tmp_path):
    db = tmp_path / "orch.db"
    orch = _orch_yml(tmp_path / "config")
    kept = {"PATH": "/fake/bin", "HOME": "/fake/home", "ORCH_POLL_LOG": "/fake/poller.log", "SCAN_KEY": KEY}
    decoys = {"GH_TOKEN": "fake-gh", "LINEAR_API_KEY": "fake-linear", "WAIT_BRIEF_KEY": "fake-wait"}
    spawn = _Spawn()
    kick = _kicker(db, orch, environ={**kept, **decoys}, spawn=spawn)

    kick()
    connection = _schema_db(db)
    kick()
    _insert(connection, "h1", "clean")
    kick()
    assert spawn.calls == []

    _insert(connection, "h2", "pending")
    connection.close()
    kick()
    kick()

    assert len(spawn.calls) == 1
    argv, kwargs = spawn.calls[0]
    assert argv[-6:] == ["security-scan", "drain", "--db", str(db), "--orch", str(orch)]
    assert kwargs["env"] == kept


def test_kicker_failure_is_one_redacted_line(tmp_path, monkeypatch):
    token = "ghp_" + "A1b2" * 9

    def boom(_db):
        raise RuntimeError(f"boom {token}")

    monkeypatch.setattr(security_scan, "has_pending", boom)
    lines: list[str] = []
    kick = _kicker(tmp_path / "orch.db", _orch_yml(tmp_path / "config"), lines=lines)

    assert kick() is None
    assert len(lines) == 1
    assert lines[0].startswith("security scans: ")
    assert token not in lines[0]


def test_after_poll_runs_security_scans_after_wait_briefs():
    from lib.commands.poll import _AfterPoll

    ran: list[str] = []
    after = _AfterPoll(
        lambda: ran.append("backup"),
        lambda: ran.append("push"),
        lambda: ran.append("kick"),
        briefs=lambda: ran.append("briefs"),
        security_scans=lambda: ran.append("scans"),
    )
    after.cycle_clock = CycleClock(wall=lambda: 0.0, monotonic=lambda: 0.0)
    after.cycle_clock.start()
    with after.cycle_clock.phase("after-poll"):
        after()

    assert ran == ["backup", "push", "briefs", "scans", "kick"]
    assert after.cycle_clock.end().endswith(
        "after-poll 0.0s [backup 0.0s, dashboard-push 0.0s, wait-briefs 0.0s, security-scans 0.0s, self-deploy 0.0s]"
    )


def test_merged_pr_read_through_a_wake_is_not_enqueued(tmp_path):
    from lib.factory_md import HoldConfig
    from tests.merge_queue_support import Board, sha

    board = Board(tmp_path, hold=HoldConfig())
    board.dispatcher.security_scans = True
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
    assert _scans(board.queue) == []


def _overlay_config(tmp_path: Path) -> Path:
    orch = _orch_yml(tmp_path / "config")
    (orch.parent / "orch.local.yml").write_text("security_scan:\n  endpoint: https://local.example/v1\n")
    return orch


@pytest.mark.parametrize(
    ("overlay", "endpoint"),
    [
        pytest.param("1", "https://scan.example/v1", id="overlay-off"),
        pytest.param("", "https://local.example/v1", id="overlay-on"),
    ],
)
def test_drain_child_uses_the_pollers_overlay_choice(tmp_path, monkeypatch, capsys, overlay, endpoint):
    from lib import cli
    from lib.dashboard_push import CHILD_ENV
    from tests.test_security_scan_drain import CLEAN, scripted

    db = tmp_path / "orch.db"
    orch = _overlay_config(tmp_path)
    with contextlib.closing(_schema_db(db)) as connection:
        connection.execute(
            "INSERT INTO security_scans "
            "(repo, ticket_id, head, status, input_json, surfaces_json, attempts, created_at, updated_at) "
            "VALUES ('owner/repo', '42', 'h1', 'pending', ?, '[\"auth\"]', 0, 1.0, 1.0)",
            (json.dumps({"repo": "owner/repo", "pr_title": "t", "changed_files": ["auth.py"], "diff_text": ""}),),
        )
        connection.commit()
    monkeypatch.setenv("ORCH_NO_LOCAL_OVERLAY", overlay)
    spawn = _Spawn()
    kick = _kicker(db, orch, environ={"ORCH_NO_LOCAL_OVERLAY": overlay, "SCAN_KEY": KEY}, spawn=spawn)
    kick()
    argv, kwargs = spawn.calls[0]
    assert "ORCH_NO_LOCAL_OVERLAY" not in CHILD_ENV
    assert set(kwargs["env"]) <= {*CHILD_ENV, "SCAN_KEY"}

    monkeypatch.delenv("ORCH_NO_LOCAL_OVERLAY")
    for name, value in kwargs["env"].items():
        monkeypatch.setenv(name, value)
    send = scripted(CLEAN)
    monkeypatch.setattr("lib.security_scan._default_transport", lambda: send)
    assert cli.main(argv[argv.index("security-scan"):]) == 0
    capsys.readouterr()

    assert [call[0] for call in send.calls] == [endpoint]
    assert security_scan.has_pending(db) is False


SHELL_DIFF = (
    "diff --git a/lib/x.py b/lib/x.py\n--- a/lib/x.py\n+++ b/lib/x.py\n"
    "@@ -1 +1 @@\n-run(cmd)\n+run(cmd, shell=True)\n"
)


def test_poll_stores_the_diff_and_reads_it_once_per_head_for_both_ledgers(tmp_path):
    from tests.test_dispatcher import FakeSource

    now, reads = [1000.0], []
    dispatcher, queue = _dispatcher(tmp_path, now, security_scans=True)
    dispatcher.change_classifications = True

    def read(repo, base, head):
        reads.append((repo, base, head))
        return SHELL_DIFF

    dispatcher.pr_diff = read
    _tracked(queue, "42", "43")
    source = FakeSource(_pr("42", files=("lib/x.py",), pr_base="release"), _pr("43", merged=True))
    dispatcher.poll_once(source)
    now[0] = 1060.0
    dispatcher.poll_once(source)

    assert reads == [("owner/repo", "release", "abc")]
    ((_ticket, _head, status, surfaces, stored),) = _scans(queue)
    assert (status, json.loads(surfaces)) == ("pending", ["subprocess-ssh"])
    assert json.loads(stored)["diff_text"] == SHELL_DIFF
    with queue.connect() as connection:
        ((classified,),) = connection.execute("SELECT input_json FROM change_classifications").fetchall()
    assert "+run(cmd, shell=True)" in json.loads(classified)["messages"][1]["content"]


def test_an_unread_diff_queues_nothing_and_is_retried_later(tmp_path):
    from tests.test_dispatcher import FakeSource

    now, lines, reads = [1000.0], [], []
    dispatcher, queue = _dispatcher(tmp_path, now, security_scans=True, log=lines.append)

    def read(_repo, _base, head):
        reads.append(head)
        if len(reads) == 1:
            raise ValueError("no merge base")
        return SHELL_DIFF

    dispatcher.pr_diff = read
    _tracked(queue, "42")
    source = FakeSource(_pr("42", files=("lib/x.py",)))
    for at in (1000.0, 1060.0):
        now[0] = at
        dispatcher.poll_once(source)
    assert _scans(queue) == []
    assert reads == ["abc"]
    assert len([line for line in lines if line.startswith("security-scans:") and "diff unread" in line]) == 1

    now[0] = 1600.0
    dispatcher.poll_once(source)
    assert [row[2] for row in _scans(queue)] == ["pending"]


def test_the_pollers_diff_is_the_prs_own_change_from_its_base(tmp_path, monkeypatch):
    import subprocess

    from lib.commands import poll

    origin = tmp_path / "origin"

    def git(*args):
        return subprocess.run(
            ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-C", str(origin), *args],
            check=True, capture_output=True, text=True,
        ).stdout.strip()

    def commit(name, text):
        (origin / name).write_text(text)
        git("add", "-A")
        git("commit", "-qm", name)

    origin.mkdir()
    git("init", "-q", "-b", "main")
    commit("x.py", "run(cmd)\n")
    git("checkout", "-q", "-b", "topic")
    commit("x.py", "run(cmd, shell=True)\n")
    head = git("rev-parse", "HEAD")
    git("checkout", "-q", "main")
    commit("other.py", "unrelated = 1\n")
    monkeypatch.setattr(poll.worktrees, "work_root", lambda _value: tmp_path / "work")
    monkeypatch.setattr(poll.worktrees, "url_template", lambda _value: str(origin))

    diff = poll._pr_diff("owner/repo", "main", head)
    assert "+run(cmd, shell=True)" in diff
    assert "unrelated" not in diff
    assert security_scan.sensitive_surfaces(("x.py",), diff) == ("subprocess-ssh",)

    monkeypatch.setattr("lib.update_check.MAX_DIFF_BYTES", 60)
    cut = poll._pr_diff("owner/repo", "main", head)
    assert diff.startswith(cut) and cut.endswith("\n") and 0 < len(cut) <= 60


@pytest.mark.parametrize("mark", ["\x0c", "\u2028", "\r"])
def test_only_a_newline_ends_a_diff_line(mark):
    hidden = SHELL_DIFF.replace("-run(cmd)\n", f"-run(cmd){mark}diff --git a/docs/a.md b/docs/a.md\n")
    assert security_scan.sensitive_surfaces((), hidden) == ("subprocess-ssh",)
