"""A factory.md whose qa or hold block is broken ships nothing until it is fixed."""

from __future__ import annotations

from pathlib import Path

import pytest

from lib.dispatcher import Dispatcher, ReviewShipper, ShipError
from lib.factory_md import parse_factory_md
from lib.hook_t8 import T8Hook
from lib.poll_source import LivePollSource
from tests.merge_queue_support import APPROVE
from tests.qa_support import scenarios
from tests.test_dispatcher import FakeGrokDelivery
from tests.test_github_only_project import DOCUMENTED_READY, PR_HEAD, FactoryPrWorld, gh_comment
from tests.test_live_poll import FACTORY, _factory_payload

pytestmark = pytest.mark.usefixtures("every_wake_reaches_grok")

QA = """qa:
  enabled: true
  gate: block
  runners: [claude-cloud]
  claude_cloud: {environment: qa-env}
  profile: full-stack
  timeout_minutes: 30
  lane:
    boot: make boot
    base_url: http://127.0.0.1:8080
"""
HOLD = "hold:\n  approver: maxharris1\n  paths: [lib/**]\n"


def text(block: str = "", ship: str = "merge") -> str:
    return FACTORY.format(tickets="github", ship=ship).replace("skills: []\n", f"skills: []\n{block}")


class World(FactoryPrWorld):
    def __init__(self, tmp_path: Path, factory: str) -> None:
        super().__init__(tmp_path)
        self.logins = {
            "github": {"maxharris1": {"grok-bot", "claude-bot", "codex-bot", "tracy-site"}}, "linear": {},
        }
        self.write(factory)
        self.gh.pull = {"mergeable": True, "mergeable_state": "clean", "html_url": "https://github.test/pull/51"}
        self.restart()

    def write(self, factory: str) -> None:
        self.gh.factory = _factory_payload(factory)

    def restart(self) -> None:
        hook = T8Hook()
        self.dispatcher = Dispatcher(
            self.path, self.queue, trusted_logins=self.logins,
            review_actions=self.actions, grok_delivery=FakeGrokDelivery(), hooks=(hook,),
        )
        self.warnings: list[str] = []
        self.source = LivePollSource(
            self.source.config, gh_runner=self.gh, sleep=lambda seconds: None,
            error_sink=self.dispatcher.record_poll_error,
        )
        self.source.warning_sink = self.warnings.append
        hook.shipper = ReviewShipper(self.dispatcher, self.source)

    def polls(self, count: int = 4) -> None:
        for _ in range(count):
            try:
                self.poll()
            except Exception as exc:
                assert "source error" in str(exc), exc

    def review(self) -> None:
        self.gh.comments.append(gh_comment(9001, DOCUMENTED_READY.format(head=PR_HEAD) + scenarios("qa-1")))
        self.polls(1)
        job = self.queue.claim("codex")
        assert job is not None
        self.queue.finish(job.id, owner="codex", handoff_comment_id="9002")
        self.gh.comments.append(gh_comment(9002, APPROVE.format(round="1/3", head=PR_HEAD), minute=5))

    def shipped(self) -> list:
        return [*self.actions.merges, *self.actions.handoffs, *self.actions.approvals]

    def shipped_tip(self) -> str:
        return self.actions.fast_forwards[-1][1] if self.actions.fast_forwards else "0" * 40

    def rows(self, query: str) -> list[tuple]:
        with self.queue.connect() as connection:
            return [tuple(row) for row in connection.execute(query).fetchall()]

    def errors(self) -> list[str]:
        return [row[0] for row in self.rows("SELECT error FROM poll_errors ORDER BY id")]


BROKEN = [
    ("[claude-cloud]", "[local-playwright]", "qa.runners[0] must be"),
    ("gate: block", "gate: blok", "qa.gate must be report or block"),
    ("gate: block", "gate:", "qa.gate must be report or block"),
    ("gate: block", "gates: block", "unknown field 'qa.gates', did you mean 'qa.gate'?"),
    ("timeout_minutes: 30", "timeout_minutes: 3", "qa.timeout_minutes must be"),
    ("enabled: true", "enabld: true", "missing required field 'qa.enabled'"),
    ("qa:\n", "qas:\n", "unknown field 'qas', did you mean 'qa'?"),
    ("hold:\n", "holds:\n", "unknown field 'holds', did you mean 'hold'?"),
    ("  paths: [lib/**]", "  path: [lib/**]", "unknown field 'hold.path', did you mean 'hold.paths'?"),
    ("  paths: [lib/**]", "  paths: lib/**", "hold.paths must be a list"),
]


@pytest.mark.parametrize("ship", ["merge", "handoff", "after:maxharris1"])
@pytest.mark.parametrize(("right", "wrong", "said"), BROKEN)
def test_a_broken_gate_block_ships_nothing_after_a_restart_and_is_recorded_once(
    tmp_path: Path, right: str, wrong: str, said: str, ship: str
) -> None:
    good = text(HOLD + QA, ship)
    assert right in good
    world = World(tmp_path, good.replace(right, wrong))
    world.review()
    world.polls()

    assert world.shipped() == []
    assert world.rows("SELECT state FROM jobs WHERE action = 'review'") == [("done",)]
    (error,) = world.errors()
    assert said in error and "maxharris1/factory factory.md" in error

    world.write(text("", ship))
    world.polls()
    assert len(world.shipped()) == 1
    assert len(world.errors()) == 1


@pytest.mark.parametrize("finish_line", ["ready-for-review", "merge"])
def test_a_block_broken_while_the_merge_queue_waits_stops_it_until_fixed(tmp_path: Path, finish_line: str) -> None:
    good = text(f"finish_line: {finish_line}\n", "handoff")
    world = World(tmp_path, good)
    world.gh.pull["mergeable"] = None if finish_line == "merge" else True
    world.review()
    if finish_line == "merge":
        world.polls(2)
        assert world.rows("SELECT workflow_state FROM ticket_state") == [("merge-queue",)]
        world.gh.pull["mergeable"] = True
    before = world.shipped()
    world.write(good.replace("skills: []\n", "skills: []\n" + QA.replace("[claude-cloud]", "[local-playwright]")))

    world.polls()
    assert world.shipped() == before
    if finish_line == "merge":
        assert world.rows("SELECT reason FROM merge_queue_observations") == [("gate-config",)]
    world.restart()
    world.polls()
    assert world.shipped() == before

    world.write(good)
    world.polls()
    assert len(world.shipped()) == len(before) + 1


def test_an_approvers_ok_ships_only_once_the_block_is_fixed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    good = text(ship="after:tracy-site")
    world = World(tmp_path, good)
    monkeypatch.setattr(world.actions, "branch_tip", lambda ticket, branch: world.shipped_tip(), raising=False)
    world.review()
    world.polls(2)
    assert world.rows("SELECT workflow_state FROM ticket_state") == [("waiting-external",)]

    world.write(text(QA.replace("[claude-cloud]", "[local-playwright]"), "after:tracy-site"))
    world.gh.comments.append(
        gh_comment(9003, f"<!-- orch:v1 kind=ok from=tracy-site role=approver head={PR_HEAD} -->", minute=9)
    )
    world.polls()
    assert world.actions.fast_forwards == []

    world.write(good)
    world.polls()
    assert world.actions.fast_forwards == [("main", PR_HEAD)]


def test_a_failed_handoff_is_not_retried_while_the_block_is_broken(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    good = text(ship="handoff")
    world = World(tmp_path, good)

    def fail(ticket: object, head: str) -> None:
        error = ShipError("not ready")
        error.write_confirmed = False
        raise error

    with monkeypatch.context() as patched:
        patched.setattr(world.actions, "handoff", fail)
        world.review()
        world.polls(1)
    assert world.rows("SELECT status, redrive FROM ship_intents") == [("failed", "eligible")]

    world.write(text(QA.replace("[claude-cloud]", "[local-playwright]"), "handoff"))
    world.polls()
    assert world.shipped() == []
    assert world.rows("SELECT status, redrive FROM ship_intents") == [("failed", "eligible")]

    world.write(good)
    world.polls()
    assert world.shipped() == [PR_HEAD]


def test_a_fixed_block_runs_its_gate_before_the_pr_ships(tmp_path: Path) -> None:
    world = World(tmp_path, text(QA.replace("[claude-cloud]", "[local-playwright]")))
    world.review()
    world.polls()
    assert world.rows("SELECT 1 FROM jobs WHERE action = 'qa'") == []

    world.write(text(QA))
    world.polls()
    assert world.rows("SELECT state FROM jobs WHERE action = 'qa'") == [("queued",)]
    assert world.shipped() == []


def test_each_distinct_mistake_is_recorded_once(tmp_path: Path) -> None:
    world = World(tmp_path, text(QA))
    world.polls(2)
    assert world.errors() == []
    for wrong in ("gate: blok", "gates: block"):
        world.write(text(QA.replace("gate: block", wrong)))
        for _ in range(3):
            world.polls(1)
            world.source.factory_context(world.source.config.projects[0])
    first, second = world.errors()
    assert "qa.gate must be" in first and "'qa.gates'" in second


@pytest.mark.parametrize("ship", ["merge", "handoff", "after:maxharris1"])
def test_a_broken_block_shows_one_attention_item_until_it_is_fixed(tmp_path: Path, ship: str) -> None:
    flags = "SELECT repo, ticket_id, detail FROM needs_attention WHERE reason = 'gate-config-invalid'"
    world = World(tmp_path, text(QA.replace("gate: block", "gate: blok"), ship))
    world.review()
    world.polls()
    (first,) = world.rows(flags)
    assert first[:2] == ("maxharris1/factory", "factory.md")
    assert first[2].startswith("qa.gate must be report or block;")
    assert first[2].endswith("nothing ships until it is fixed")
    wakes = world.rows("SELECT action FROM jobs WHERE recipient = 'grok'")
    assert wakes == []

    world.restart()
    world.write(text(QA.replace("gate: block", "gates: block"), ship))
    world.polls()
    (second,) = world.rows(flags)
    assert "'qa.gates'" in second[2]
    assert world.rows("SELECT action FROM jobs WHERE recipient = 'grok'") == wakes

    world.write("---\nnope: [\n---\n")
    world.polls(2)
    assert world.rows(flags) == [second]

    world.restart()
    world.write(text(QA, ship))
    world.polls(2)
    assert world.rows(flags) == []


@pytest.mark.parametrize(
    "block",
    [
        "",
        QA.replace("enabled: true", "enabled: false"),
        QA.replace("enabled: true", "enabled: false").replace("timeout_minutes: 30", "timeout_minutes: 3"),
        QA.replace("enabled: true", "enabled: false").replace("[claude-cloud]", "[local-playwright]"),
        "new_policy: {strict: true}\n",
        "hold:\n  approver: maxharris1\n  paths: [db/**]\n  escalation: later\n",
    ],
    ids=["none", "off", "off-invalid", "off-unknown-runner", "newer-key", "newer-hold-key"],
)
def test_no_broken_gate_still_merges(tmp_path: Path, block: str) -> None:
    world = World(tmp_path, text(block))
    world.gh.label_events = []
    world.gh.files = [{"filename": "docs/a.md", "status": "modified"}]
    world.review()
    world.polls()
    assert len(world.actions.merges) == 1
    assert world.errors() == []


@pytest.mark.parametrize("runners", ["[claude-cloud, local-playwright]", "[local-playwright, claude-cloud]"])
def test_a_known_runner_beside_an_unknown_one_keeps_the_gate_on(tmp_path: Path, runners: str) -> None:
    mixed = text(QA.replace("[claude-cloud]", runners) + "  local_playwright: {environment: x}\n")
    strict, findings = parse_factory_md(mixed)
    assert strict is None and any("qa.runners[" in item.message for item in findings)
    config, _ = parse_factory_md(mixed, strict=False)
    assert config is not None and config.qa is not None and config.gate_faults == ()
    assert ([runner.name for runner in config.qa.runners], config.qa.gate) == (["claude-cloud"], "block")

    world = World(tmp_path, mixed)
    world.review()
    world.polls()
    assert world.shipped() == []
    assert world.rows("SELECT state FROM jobs WHERE action = 'qa'") == [("queued",)]


@pytest.mark.parametrize(
    ("block", "said"),
    [
        ("finish_lin: merge\n", None),
        ("finish_line: marge\n", "finish_line must be"),
    ],
)
def test_a_finish_line_typo_never_merges_a_handoff(tmp_path: Path, block: str, said: str | None) -> None:
    world = World(tmp_path, text(block, "handoff"))
    if said is None:
        world.review()
    world.polls()
    assert world.actions.merges == []
    assert said is None or said in world.errors()[0]
