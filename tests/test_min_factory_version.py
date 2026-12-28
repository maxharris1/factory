"""min_factory_version: a Factory too old for a repo leaves it alone until it is updated."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from lib import cli
from lib.dashboard import ATTENTION_REASONS
from lib.dispatch.cycle_clock import CycleClock
from lib.factory_md import min_version_fault, parse_factory_md, trust_front_matter_changed
from lib.orch_yml import Project
from lib.poll.errors import FactoryVersionError
from lib.queue import JobRequest, SQLiteJobQueue, held_repos, hold_repos
from lib.version import FACTORY_VERSION, version_fault
from tests.qa_support import scenarios
from tests.test_broken_gate_block import World, text
from tests.test_github_only_project import DOCUMENTED_READY, PR_HEAD, gh_comment
from tests.test_live_poll import FACTORY
from tests.test_project_rules import World as RulesWorld

pytestmark = pytest.mark.usefixtures("every_wake_reaches_grok")

NEWER = 'min_factory_version: "99.0"\n'
FLAGS = "SELECT repo, ticket_id, detail FROM needs_attention WHERE reason = 'factory-update-needed'"
READY = DOCUMENTED_READY.format(head=PR_HEAD) + scenarios("qa-1")


@pytest.mark.parametrize(
    ("wanted", "current", "works"),
    [
        ("1.0", "1.0", True),
        ("1.0.0", "1.0", True),
        ("0.9", "1.0", True),
        ("1.9", "1.10", True),
        ("1.10", "1.9", False),
        ("2.0", "10.0", True),
        ("1.0.1", "1.0", False),
        ("10.0", "9.9.9", False),
    ],
)
def test_versions_compare_as_numbers(wanted: str, current: str, works: bool) -> None:
    fault = version_fault(wanted, current)
    assert fault == (None if works else f"repo needs Factory {wanted}, this is {current}: update")


@pytest.mark.parametrize("value", [1.0, 1, None, True, "", "1", "v1.0", "1.0.0.0", "1.x", "1.0\n", "१.०", ["1.0"]])
def test_an_unreadable_version_is_a_fault(value: object) -> None:
    assert "must be a quoted version" in (version_fault(value) or "")


def test_this_version_reads_as_a_version() -> None:
    assert version_fault(FACTORY_VERSION) is None


@pytest.mark.parametrize("line", [NEWER, "min_factory_version: 1.0\n", "min_factory_version:\n"])
def test_factory_md_is_refused_strictly_and_ships_nothing_leniently(line: str) -> None:
    config, findings = parse_factory_md(text(line))
    assert config is None
    fault = min_version_fault(text(line))
    assert fault is not None and [item.message for item in findings] == [fault]
    lenient, _ = parse_factory_md(text(line), strict=False)
    assert lenient is not None and lenient.gate_faults == (fault,)


def test_a_near_miss_of_the_key_ships_nothing() -> None:
    config, _ = parse_factory_md(text('min_factory_versoin: "99.0"\n'), strict=False)
    assert config is not None and "did you mean 'min_factory_version'?" in config.gate_faults[0]


def test_a_version_this_factory_has_changes_nothing() -> None:
    config, findings = parse_factory_md(text(f'min_factory_version: "{FACTORY_VERSION}"\n'))
    assert findings == []
    assert config == parse_factory_md(text())[0]


def test_an_edit_of_the_version_is_a_trust_change() -> None:
    assert trust_front_matter_changed(text(), text(NEWER))


def test_orch_prints_its_version(capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["--version"]) == 0
    assert capsys.readouterr().out == f"Factory {FACTORY_VERSION}\n"


# --- the poller ----------------------------------------------------------------


@pytest.mark.parametrize(
    "line", [NEWER, "min_factory_version: 1.0\n", NEWER + "tickets: some-future-tracker\n"],
    ids=["newer", "unreadable", "newer-and-otherwise-invalid"],
)
def test_nothing_starts_and_the_reason_is_told_once(tmp_path: Path, line: str) -> None:
    blocked = text(line)
    if "some-future-tracker" in line:
        blocked = blocked.replace("tickets: github\n", "", 1)
    world = World(tmp_path, blocked)
    world.gh.comments.append(gh_comment(9001, READY))
    world.polls(3)

    assert world.rows("SELECT action FROM jobs") == []
    assert world.actions.states == [] and world.shipped() == []
    assert world.errors() == []
    (flag,) = world.rows(FLAGS)
    assert flag[:2] == ("maxharris1/factory", "factory.md")
    assert "factory-update-needed" in ATTENTION_REASONS
    with pytest.raises(FactoryVersionError):
        world.source.factory_context(world.source.config.projects[0])

    world.write(text())
    world.polls(1)
    assert world.rows(FLAGS) == []
    assert world.rows("SELECT action, state FROM jobs") == [("review", "queued")]


def test_the_hold_runs_in_a_timed_cycle_of_the_poll_loop(tmp_path: Path) -> None:
    world = World(tmp_path, text(NEWER))
    clock = CycleClock()
    world.dispatcher.cycle_clock = clock
    clock.start()
    world.poll()
    assert clock._rows[0][0] == "version-holds" and not clock._rows[0][2]
    assert len(world.rows(FLAGS)) == 1


@pytest.mark.parametrize("restart", [False, True])
def test_the_hold_outlasts_broken_yaml_and_a_restart(tmp_path: Path, restart: bool) -> None:
    world = World(tmp_path, text())
    world.gh.comments.append(gh_comment(9001, READY))
    world.polls(1)
    world.write(text(NEWER))
    world.polls(1)
    if restart:
        world.restart()
    (project,) = world.source.config.projects
    world.dispatcher.wake_routes = {project.repo.lower(): project}  # as orch poll configures it
    world.write("---\nnope: [\n---\n")
    world.polls(2)
    assert world.queue.claim("codex") is None
    assert len(world.rows(FLAGS)) == 1


def test_a_valid_older_parse_does_not_keep_the_repo_going(tmp_path: Path) -> None:
    world = World(tmp_path, text())
    world.polls(1)
    world.write(text(NEWER).replace("tickets: github", "tickets: some-future-tracker"))
    world.gh.comments.append(gh_comment(9001, READY))
    world.polls(2)
    assert world.rows("SELECT action FROM jobs") == []
    assert len(world.rows(FLAGS)) == 1

    # A file whose YAML then breaks says nothing about versions: the hold stays.
    world.write("---\nnope: [\n---\n")
    world.polls(2)
    assert world.rows("SELECT action FROM jobs") == []


@pytest.mark.parametrize("ship", ["merge", "handoff", "after:maxharris1"])
def test_a_running_job_finishes_and_its_approval_ships_only_after_the_update(tmp_path: Path, ship: str) -> None:
    world = World(tmp_path, text("", ship))
    world.gh.comments.append(gh_comment(9001, READY))
    world.polls(1)
    job = world.queue.claim("codex")
    assert job is not None

    world.write(text(NEWER, ship))
    world.polls(1)
    states = list(world.actions.states)
    world.queue.heartbeat(job.id, owner="codex")
    world.queue.finish(job.id, owner="codex", handoff_comment_id="9002")
    from tests.merge_queue_support import APPROVE

    world.gh.comments.append(gh_comment(9002, APPROVE.format(round="1/3", head=PR_HEAD), minute=5))
    world.polls(3)
    assert world.shipped() == [] and world.actions.states == states
    assert world.rows("SELECT state FROM jobs WHERE action = 'review'") == [("done",)]

    world.write(text("", ship))
    world.polls(4)
    assert len(world.shipped()) == 1


def test_a_merge_queue_member_waits(tmp_path: Path) -> None:
    good = text("finish_line: merge\n")
    world = World(tmp_path, good)
    world.gh.pull["mergeable"] = None
    world.review()
    world.polls(2)
    assert world.rows("SELECT workflow_state FROM ticket_state") == [("merge-queue",)]
    world.gh.pull["mergeable"] = True

    world.write(text(NEWER + "finish_line: merge\n"))
    world.polls(3)
    assert world.shipped() == [] and world.errors() == []

    world.write(good)
    world.polls(2)
    assert len(world.shipped()) == 1


def test_a_queued_job_is_not_claimed_and_does_not_time_out(tmp_path: Path) -> None:
    world = World(tmp_path, text())
    world.gh.comments.append(gh_comment(9001, READY))
    world.polls(1)
    world.write(text(NEWER))
    world.polls(1)
    assert world.queue.claim("codex") is None
    ((timeout,),) = world.rows("SELECT timeout_seconds FROM jobs")
    real = world.queue.clock
    world.queue.clock = lambda: real() + timeout + 1
    world.polls(2)
    assert world.rows("SELECT state FROM jobs") == [("queued",)]

    world.write(text())
    world.polls(1)
    assert world.queue.claim("codex") is not None


def test_a_failed_job_is_not_retried_while_the_repo_is_held(tmp_path: Path) -> None:
    world = World(tmp_path, text())
    world.gh.comments.append(gh_comment(9001, READY))
    world.polls(1)
    job = world.queue.claim("codex")
    assert job is not None
    world.write(text(NEWER))
    with world.queue.connect() as connection:
        connection.execute("UPDATE jobs SET state = 'failed', finished_at = 1 WHERE id = ?", (job.id,))
    world.polls(2)
    assert world.rows("SELECT state FROM jobs") == [("failed",)]

    world.write(text())
    world.polls(1)
    assert ("queued",) in world.rows("SELECT state FROM jobs")


def test_a_write_the_poller_still_holds_a_ticket_for_is_refused(tmp_path: Path) -> None:
    world = World(tmp_path, text())
    world.gh.comments.append(gh_comment(9001, READY))
    world.polls(1)
    (ticket,) = world.dispatcher._polled.values()
    actions = world.source.review_actions_by_repo()[ticket.repo.lower()]
    world.write(text(NEWER))
    world.source.begin_cycle()
    world.source.version_faults()
    for write in (
        lambda: actions.set_state(ticket, "review"),
        lambda: actions.merge(ticket, squash=True, match_head_commit=PR_HEAD),
        lambda: actions.comment_once(ticket, "note", "marker"),
    ):
        with pytest.raises(FactoryVersionError):
            write()


def test_other_repos_carry_on(tmp_path: Path) -> None:
    current = FACTORY.format(tickets="github", ship="merge")
    world = RulesWorld(
        tmp_path,
        (Project("acme/new", factory_ref="main"), Project("acme/widgets", factory_ref="main")),
        {"acme/new": current.replace("skills: []\n", "skills: []\n" + NEWER), "acme/widgets": current},
    )
    world.poll()
    status = {row["repo"]: (row["status"], row.get("reason")) for row in world.projects()}
    assert status["acme/widgets"] == ("ok", None)
    assert status["acme/new"][0] == "unknown" and "repo needs Factory 99.0" in (status["acme/new"][1] or "")

    for repo in ("acme/new", "acme/widgets"):
        world.queue.enqueue(JobRequest(repo, "1", "review", "codex", "c1", 60), dedupe_key=repo)
    job = world.queue.claim("codex")
    assert job is not None and job.request.repo == "acme/widgets"
    assert world.queue.claim("codex") is None


# --- the table ------------------------------------------------------------------


def test_a_repo_that_was_not_read_keeps_its_hold(tmp_path: Path) -> None:
    queue = SQLiteJobQueue(tmp_path / "d.db", clock=lambda: 1.0)
    with sqlite3.connect(queue.path) as connection:
        assert held_repos(connection) == frozenset()
        hold_repos(connection, {"Acme/A": "old", "acme/b": "old", "acme/c": None}, ["acme/a", "acme/b", "acme/c"])
        assert held_repos(connection) == {"acme/a", "acme/b"}
        hold_repos(connection, {"acme/c": None}, ["acme/a", "acme/c"])
        assert held_repos(connection) == {"acme/a"}
        hold_repos(connection, {"acme/a": None}, ["acme/a"])
        assert held_repos(connection) == frozenset()
