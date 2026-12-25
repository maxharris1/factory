"""An empty or short but successful answer from GitHub never drops a hold."""

from __future__ import annotations

import sqlite3
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path

import pytest

from lib.dispatch.merge_queue import _may_share_files
from lib.dispatcher import TicketRef, TrackedTicket
from lib.factory_md import HoldConfig
from lib.github_actions import CheckFacts
from lib.poll.cache import HOLD_INPUT_UNREAD_SECONDS, LABEL_EVENTS_RETENTION_SECONDS, LabelEventsSeen
from lib.poll.graphql import PullSnapshot
from lib.poll_source import LivePollSource
from tests.merge_queue_support import PR, Board, sha
from tests.test_ci_fresh import AFTER, BEFORE, CHANGE, FreshGh, run
from tests.test_live_poll import FACTORY, FakeGh, config, linear_issue, linear_transport_for

REPO = "acme/widgets"
REF = TicketRef(REPO, "12", "github")
APPROVER = "grok-login"
OK = "<!-- orch:v1 kind=ok head={head} -->\n"
PATHS = f"hold:\n  approver: {APPROVER}\n  paths: ['ops/**']\n"
LABEL = f"hold:\n  approver: {APPROVER}\n"
HELD = {"filename": "ops/run.sh", "status": "modified"}
FREE = {"filename": "lib/a.py", "status": "modified"}


def gate_gh(hold: str = PATHS, *, files: tuple[dict, ...] = (FREE,), **pull: object) -> FakeGh:
    gh = FakeGh(FACTORY.format(tickets="github", ship="merge").replace("skills: []\n", f"skills: []\n{hold}"))
    gh.files = list(files)
    gh.pull = {"changed_files": len(files), **pull}
    return gh


def label_event(number: int, action: str, actor: str = "someone", *, label: str = "factory:hold") -> dict:
    return {
        "id": number,
        "event": action,
        "label": {"name": label},
        "actor": {"login": actor},
        "created_at": datetime.fromtimestamp(number, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }


def poller(gh: FakeGh, db: Path | None = None, now: list[float] | None = None) -> LivePollSource:
    return LivePollSource(
        config(), gh_runner=gh, label_events_seen=LabelEventsSeen(db), wall=lambda: (now or [1000.0])[0]
    )


def read(source: LivePollSource, ref: TicketRef = REF) -> TrackedTicket:
    source.begin_cycle()
    ticket = source.fresh_ticket(ref)
    assert ticket is not None
    return ticket


class GateBoard(Board):
    """A Board whose hold inputs come from the live poll source."""

    def __init__(self, tmp_path: Path, gh: FakeGh, hold: HoldConfig):
        super().__init__(tmp_path, ship="merge", hold=hold)
        self.gh = gh
        self.db = tmp_path / "d.db"
        self.restart()

    def restart(self) -> None:
        self.source = poller(self.gh, self.db, self.now)

    def snapshot(self, pr: PR, *, fresh: bool = False) -> TrackedTicket:
        self.gh.head = pr.head
        live = read(self.source)
        return replace(
            super().snapshot(pr, fresh=fresh),
            labels=live.labels,
            changed_files=live.changed_files,
            label_events=live.label_events,
            factory_md_trust_changed=live.factory_md_trust_changed,
            orch_yml_trust_changed=live.orch_yml_trust_changed,
        )

    def approved(self, *, mergeable: bool | None = True) -> PR:
        pr = self.open("12", sha(1), repo=REPO)
        self.build_and_approve(pr, mergeable=mergeable)
        return pr

    def workflow(self) -> str:
        return self.state("12", REPO)["workflow_state"]


def test_an_empty_file_list_does_not_merge_a_path_held_pull_request(tmp_path: Path) -> None:
    gh = gate_gh(files=(HELD,))
    board = GateBoard(tmp_path, gh, HoldConfig(approver=APPROVER, paths=("ops/**",)))
    gh.files = []
    board.snapshot(PR(REPO, "12", sha(1)))
    gh.files = [HELD]

    pr = board.approved()
    assert board.actions.merges == []
    assert board.workflow() == "awaiting-ok"

    board.post(pr, "ok-1", OK.format(head=pr.head), APPROVER)
    board.poll()
    assert board.actions.merges == [(True, sha(1))]


def test_a_path_hold_on_a_pull_request_without_changes_waits_for_an_ok(tmp_path: Path) -> None:
    board = GateBoard(tmp_path, gate_gh(files=()), HoldConfig(approver=APPROVER, paths=("ops/**",)))
    pr = board.approved()
    assert board.actions.merges == []
    assert board.workflow() == "awaiting-ok"

    board.post(pr, "ok-1", OK.format(head=pr.head), APPROVER)
    board.poll()
    assert board.actions.merges == [(True, sha(1))]


def test_an_empty_label_list_does_not_merge_a_labeled_pull_request(tmp_path: Path) -> None:
    gh = gate_gh(LABEL)
    gh.label_events = [label_event(1, "labeled")]
    board = GateBoard(tmp_path, gh, HoldConfig(approver=APPROVER))

    pr = board.approved()
    assert board.actions.merges == []
    assert board.workflow() == "awaiting-ok"

    board.post(pr, "ok-1", OK.format(head=pr.head), APPROVER)
    board.poll()
    assert board.actions.merges == [(True, sha(1))]


def test_lost_label_events_after_a_restart_do_not_merge_until_a_later_ok(tmp_path: Path) -> None:
    gh = gate_gh(LABEL)
    gh.label_events = [label_event(1, "labeled"), label_event(2, "unlabeled")]
    board = GateBoard(tmp_path, gh, HoldConfig(approver=APPROVER))
    pr = board.approved(mergeable=None)
    assert board.workflow() == "awaiting-ok"
    board.post(pr, "ok-1", OK.format(head=pr.head), APPROVER)
    board.poll()
    assert board.workflow() == "merge-queue"

    gh.label_events = []
    board.restart()
    pr.mergeable, pr.mergeable_state = True, "clean"
    board.poll()
    assert board.actions.merges == []

    board.now[0] += 900
    board.restart()
    board.poll()
    assert board.actions.merges == []
    assert any(line.endswith("held (label)") for line in board.log)

    board.post(pr, "ok-2", OK.format(head=pr.head), APPROVER)
    board.poll()
    assert board.actions.merges == [(True, sha(1))]


def test_an_empty_event_list_after_a_restart_does_not_merge_a_held_pull_request(tmp_path: Path) -> None:
    gh = gate_gh(LABEL)
    gh.label_events = [label_event(1, "labeled"), label_event(2, "unlabeled")]
    board = GateBoard(tmp_path, gh, HoldConfig(approver=APPROVER))
    board.approved()
    assert board.workflow() == "awaiting-ok"

    good, gh.label_events = gh.label_events, []
    board.restart()
    for _ in range(3):
        board.poll()
    assert board.actions.merges == []

    gh.label_events = [*good, label_event(3, "unlabeled", APPROVER)]
    board.poll()
    assert board.actions.merges == [(True, sha(1))]


@pytest.mark.parametrize(
    ("files", "count"),
    [
        pytest.param((), 2, id="empty"),
        pytest.param((FREE,), 2, id="short"),
        pytest.param((FREE,), 0, id="zero-with-files"),
        pytest.param((), None, id="missing"),
        pytest.param((FREE,), True, id="bool"),
        pytest.param((FREE,), "1", id="text"),
    ],
)
@pytest.mark.parametrize("rerun_paths", ["[]", "['ci/**']"], ids=["hold-only", "with-rerun-paths"])
def test_a_file_list_without_a_matching_count_is_unread_and_never_kept(files, count, rerun_paths: str) -> None:
    gh = gate_gh(f"{PATHS}ci:\n  force_rerun_paths: {rerun_paths}\n", files=files, changed_files=count)
    source = poller(gh)
    assert read(source).changed_files is None

    gh.files, gh.pull = [FREE, HELD], {"changed_files": 2}
    assert read(source).changed_files == ("lib/a.py", "ops/run.sh")


def test_the_rerun_path_read_without_a_hold_does_not_keep_an_empty_list() -> None:
    gh = gate_gh("ci:\n  force_rerun_paths: ['ops/**']\n", files=(), changed_files=1)
    source = poller(gh)
    assert read(source).ci[gh.head].pending == ("CI freshness (unread)",)

    gh.files = [FREE]
    assert read(source).ci[gh.head].status == "success"


def test_the_read_after_a_mismatch_replays_no_cached_answer() -> None:
    gh = gate_gh(files=(), changed_files=1)
    source = poller(gh)
    read(source)
    read(source)

    calls = [call for call in gh.calls if any(part.endswith("/files?per_page=100") for part in call)]
    assert len(calls) == 2
    assert not any("--cache" in call or any("If-None-Match" in part for part in call) for call in calls)


def test_a_rename_counts_as_one_file_and_an_empty_diff_passes_a_label_only_hold() -> None:
    renamed = {"filename": "lib/b.py", "previous_filename": "ops/b.py", "status": "renamed"}
    assert read(poller(gate_gh(files=(renamed,)))).changed_files == ("lib/b.py", "ops/b.py")
    assert read(poller(gate_gh(LABEL, files=()))).changed_files == ()


@pytest.mark.parametrize(("count", "read_whole"), [(2999, True), (3000, False)])
def test_a_list_at_the_github_limit_is_unread(count: int, read_whole: bool) -> None:
    gh = gate_gh(files=tuple({"filename": f"lib/{n}.py"} for n in range(count)))
    assert (read(poller(gh)).changed_files is not None) is read_whole


def test_label_events_may_grow_but_not_lose_a_known_event(tmp_path: Path) -> None:
    db = tmp_path / "orch.db"
    gh = gate_gh(LABEL)
    gh.label_events = [label_event(1, "labeled")]
    assert len(read(poller(gh, db)).label_events) == 1
    gh.label_events = [label_event(1, "labeled"), label_event(2, "unlabeled")]
    assert len(read(poller(gh, db)).label_events) == 2

    gh.label_events = [label_event(1, "labeled"), label_event(3, "labeled", label="bug")]
    assert read(poller(gh, db)).label_events is None

    gh.label_events.append(label_event(2, "unlabeled"))
    assert [event.id for event in read(poller(gh, db)).label_events] == ["1", "3", "2"]


def test_known_label_events_are_kept_per_pull_request_and_repo_in_any_case(tmp_path: Path) -> None:
    seen = LabelEventsSeen(tmp_path / "orch.db")
    assert seen.observe("Acme/Widgets", "12", {"1"}, 10.0) is None
    other = LabelEventsSeen(tmp_path / "orch.db")
    assert other.observe("acme/widgets", "13", (), 20.0) is None
    assert other.observe("acme/other", "12", (), 20.0) is None
    assert other.observe("acme/widgets", "12", (), 20.0) == 20.0
    assert seen.observe("ACME/widgets", "12", (), 30.0) == 20.0


def test_a_second_lost_event_moves_the_time_and_a_full_list_clears_it() -> None:
    seen = LabelEventsSeen()
    seen.observe(REPO, "12", {"1", "2"}, 10.0)
    assert seen.observe(REPO, "12", {"2"}, 20.0) == 20.0
    assert seen.observe(REPO, "12", (), 30.0) == 30.0
    assert seen.observe(REPO, "12", {"1", "2"}, 40.0) is None
    assert seen.observe(REPO, "12", {"2"}, 50.0) == 50.0


def test_label_events_of_a_pull_request_no_longer_read_are_dropped() -> None:
    seen = LabelEventsSeen()
    later = LABEL_EVENTS_RETENTION_SECONDS + 1
    for number in ("12", "13"):
        seen.observe(REPO, number, {number}, 0.0)
    assert seen.observe(REPO, "12", (), later / 2) == later / 2
    assert seen.observe(REPO, "12", (), later) == later / 2
    assert seen._connection.execute("SELECT number FROM label_events_seen").fetchall() == [("12",)]


def test_a_locked_database_leaves_only_that_ticket_unread(tmp_path: Path) -> None:
    db = tmp_path / "orch.db"
    gh = gate_gh(LABEL)
    source = poller(gh, db)
    source.label_events_seen._connection.execute("PRAGMA busy_timeout = 0")
    read(source, TicketRef(REPO, "13", "github"))
    gh.label_events = [label_event(1, "labeled")]
    with sqlite3.connect(db, isolation_level=None) as other:
        other.execute("BEGIN IMMEDIATE")
        assert read(source).label_events is None
        gh.label_events = []
        assert read(source, TicketRef(REPO, "13", "github")).label_events == ()
        other.execute("ROLLBACK")
    gh.label_events = [label_event(1, "labeled")]
    assert len(read(source).label_events) == 1


def test_a_linear_ticket_keeps_label_events_under_its_pull_request_number(tmp_path: Path) -> None:
    db = tmp_path / "orch.db"
    gh = gate_gh(LABEL)
    gh.label_events = [label_event(1, "labeled")]

    def linear() -> LivePollSource:
        return LivePollSource(
            config(linear=True),
            environ={"LINEAR_KEY": "test-placeholder"},
            gh_runner=gh,
            linear_transport=linear_transport_for(linear_issue()),
            label_events_seen=LabelEventsSeen(db),
        )

    ref = TicketRef(REPO, "AUT-42", "linear")
    assert len(read(linear(), ref).label_events) == 1
    gh.label_events = []
    assert read(linear(), ref).label_events is None
    with sqlite3.connect(db) as connection:
        assert connection.execute("SELECT repo, number FROM label_events_seen").fetchall() == [(REPO, "12")]


@pytest.mark.parametrize("files", [(FREE,), tuple({"filename": f"lib/{n}.py"} for n in range(3000))], ids=["short", "limit"])
def test_a_file_list_that_stays_wrong_holds_until_an_ok(tmp_path: Path, files: tuple[dict, ...]) -> None:
    gh = gate_gh(files=files, changed_files=max(2, len(files)))
    board = GateBoard(tmp_path, gh, HoldConfig(approver=APPROVER, paths=("ops/**",)))
    pr = board.approved()
    assert (board.workflow(), board.actions.merges) == ("review", [])

    board.now[0] += HOLD_INPUT_UNREAD_SECONDS
    board.poll()
    assert (board.workflow(), board.actions.merges) == ("awaiting-ok", [])

    board.post(pr, "ok-1", OK.format(head=pr.head), APPROVER)
    board.poll()
    assert board.actions.merges == [(True, sha(1))]


def test_a_wrong_file_list_starts_its_wait_again_at_a_new_head() -> None:
    now = [1000.0]
    gh = gate_gh(files=(FREE,), changed_files=2)
    source = poller(gh, now=now)
    assert read(source).changed_files is None
    now[0] += HOLD_INPUT_UNREAD_SECONDS
    gh.head = sha(9)
    assert read(source).changed_files is None
    now[0] += HOLD_INPUT_UNREAD_SECONDS
    assert read(source).changed_files == ()


class CIBoard(GateBoard):
    live = False

    def snapshot(self, pr, *, fresh=False):
        ticket = super().snapshot(pr, fresh=fresh)
        return replace(ticket, ci=read(self.source).ci) if self.live else ticket


@pytest.mark.parametrize("paths", [(), ("ops/**",)], ids=["label-only", "paths"])
@pytest.mark.parametrize("count", [1, 2], ids=["whole", "short"])
def test_a_file_list_that_stays_wrong_does_not_make_old_checks_count(
    tmp_path: Path, paths: tuple[str, ...], count: int
) -> None:
    text = FACTORY.format(tickets="github", ship="merge").replace(
        "skills: []\n", f"skills: []\n{PATHS if paths else LABEL}"
    )
    gh = FreshGh(text, [run("test", BEFORE)], [".github/workflows/ci.yml"], CHANGE)
    gh.pull = {"changed_files": count}
    board = CIBoard(tmp_path, gh, HoldConfig(approver=APPROVER, paths=paths))
    pr = board.open("12", sha(1), repo=REPO)
    board.build_and_approve(pr, mergeable=None)
    board.live = True
    pr.mergeable, pr.mergeable_state = True, "clean"
    board.poll()
    board.now[0] += HOLD_INPUT_UNREAD_SECONDS
    board.poll()
    if paths:
        board.post(pr, "ok-1", OK.format(head=pr.head), APPROVER)
    for _ in range(3):
        board.poll()
    assert board.actions.merges == []

    gh.runs = [run("test", AFTER)]
    for _ in range(2):
        board.now[0] += HOLD_INPUT_UNREAD_SECONDS
        board.poll()
    assert board.actions.merges == [(True, sha(1))]


@pytest.mark.parametrize("files", [None, ()])
def test_a_pr_with_no_known_files_may_overlap_any_other(files: tuple[str, ...] | None) -> None:
    unknown = PR(repo="a/b", number="1", head=sha(1), changed_files=files)
    known = PR(repo="a/b", number="2", head=sha(2), changed_files=("docs/2.md",))
    other = PR(repo="a/b", number="3", head=sha(3), changed_files=("docs/3.md",))
    assert _may_share_files(unknown, known) and _may_share_files(known, unknown)
    assert not _may_share_files(known, other)


def _workflow_source(
    hold: str, started_at: float, *, linear: bool = False
) -> tuple[FreshGh, list[float], LivePollSource]:
    """A PR GitHub reports with two files but lists with one."""
    text = FACTORY.format(tickets="linear" if linear else "github", ship="merge").replace(
        "skills: []\n", f"skills: []\n{hold}"
    )
    gh = FreshGh(text, [run("test", started_at)], ["lib/a.py"], CHANGE)
    gh.pull = {"changed_files": 2}
    now = [5000.0]
    extra = (
        {"environ": {"LINEAR_KEY": "x"}, "linear_transport": linear_transport_for(linear_issue())} if linear else {}
    )
    source = LivePollSource(
        config(linear=linear), gh_runner=gh, wall=lambda: now[0], clock=lambda: now[0], **extra
    )
    return gh, now, source


@pytest.mark.parametrize("hold", [PATHS, LABEL], ids=["paths", "label-only"])
def test_a_tracked_read_does_not_reuse_a_file_list_that_was_wrong(hold: str) -> None:
    gh, now, source = _workflow_source(hold, BEFORE)

    def tracked() -> TrackedTicket:
        source.begin_cycle()
        project = source.config.projects[0]
        pull = {
            "number": 12,
            "head": {"sha": gh.head, "ref": "x"},
            "base": {"ref": "main", "sha": "b" * 40},
            "state": "open",
            **gh.pull,
        }
        facts = CheckFacts(gh.head, tuple(gh.runs), {"total_count": 0, "state": "pending", "statuses": []})
        snapshot = PullSnapshot("12", "same", pull, (), facts)
        return source._github_ticket(project, source._factory(project), "12", snapshot=snapshot)

    tracked()
    now[0] += HOLD_INPUT_UNREAD_SECONDS
    assert tracked().changed_files == ()
    gh.files = [{"filename": ".github/workflows/ci.yml"}, {"filename": "lib/a.py"}]
    assert read(source).ci[gh.head].status == "pending"
    now[0] += 5

    ticket = tracked()
    assert ticket.changed_files == (".github/workflows/ci.yml", "lib/a.py")
    assert ticket.ci[gh.head].status == "pending"


@pytest.mark.parametrize(("hold", "linear"), [(LABEL, True), ("", False), (LABEL, False)], ids=["linear", "no-hold", "hold"])
def test_checks_newer_than_the_head_count_when_the_file_list_stays_wrong(hold: str, linear: bool) -> None:
    gh, now, source = _workflow_source(hold, AFTER, linear=linear)
    ref = TicketRef(REPO, "AUT-42", "linear") if linear else REF
    assert read(source, ref).ci[gh.head].status == "pending"
    now[0] += HOLD_INPUT_UNREAD_SECONDS
    assert read(source, ref).ci[gh.head].status == "success"
