"""#784: the runner registry and the fake runner."""

from __future__ import annotations

import ast
import json
from collections.abc import Mapping, Sequence
from pathlib import Path

import pytest

from lib import qa_runners
from lib.factory_md import QA_RUNNERS, parse_factory_md
from lib.machines_yml import Device, MachinesConfig
from lib.qa_runners import (
    AccountPool,
    AccountState,
    AccountStateReader,
    AccountTarget,
    Lane,
    Launched,
    LaunchError,
    LaunchFailed,
    RunnerOutage,
    UsageLimit,
    parse_environment_map,
    pools,
)
from lib.qa_runners.claude_cloud import ENVIRONMENTS_ENV, WORK_ROOT_ENV
from tests.qa_fakes import FakeRunner

LANE = Lane("lane-1", "brief", "acme/widgets", "main", "full-stack", None)


def test_fake_registers_by_name_and_starts_stops_and_describes() -> None:
    assert "fake" in qa_runners.registered()
    runner = qa_runners.create("fake")
    launched = runner.launch(LANE)
    assert runner.status(launched.agent_id) == "running"
    runner.stop(launched.agent_id)
    assert runner.status(launched.agent_id) == "ended"
    runner.stop(launched.agent_id)
    assert runner.describe(launched.agent_id).machine


def test_stopping_an_ended_agent_is_not_an_error() -> None:
    runner = FakeRunner()
    agent = runner.launch(LANE).agent_id
    runner.end(agent)
    runner.stop(agent)
    assert runner.stopped == []


def test_fake_replays_a_lane_id_it_already_launched() -> None:
    runner = FakeRunner()
    first = runner.launch(LANE)

    assert runner.launch(LANE) == first
    assert runner.launched == [LANE]
    assert list(runner.agents) == [first.agent_id]


def test_the_three_errors_are_runner_errors() -> None:
    assert all(issubclass(error, LaunchError) for error in (RunnerOutage, UsageLimit, LaunchFailed))
    runner = FakeRunner()
    runner.launch_errors.append(UsageLimit("limit"))
    with pytest.raises(UsageLimit):
        runner.launch(LANE)
    assert runner.launched == []


def test_an_unknown_runner_name_is_refused() -> None:
    with pytest.raises(KeyError):
        qa_runners.create("nope")


def test_factory_md_cannot_select_fake() -> None:
    assert "fake" not in QA_RUNNERS
    text = (
        "---\nbase_branch: main\ntickets: github\nbuilder: claude\nreviewer: codex\nrounds: {low: 1, high: 3}\n"
        "verify: none\nship: handoff\nqa:\n  enabled: true\n  runners: [fake]\n  profile: full-stack\n"
        "  lane: {boot: make boot, base_url: 'http://localhost:3000'}\n---\n"
    )
    _, findings = parse_factory_md(text, strict=True)
    assert any("qa.runners[0] must be" in finding.message for finding in findings), findings


def test_parse_environment_map_keeps_scalar_targets_as_strings() -> None:
    assert parse_environment_map('{"factory-qa": "ccpool_x"}') == {"factory-qa": "ccpool_x"}
    assert parse_environment_map("factory-qa=ccpool_x, other=/cfg") == {"factory-qa": "ccpool_x", "other": "/cfg"}
    assert parse_environment_map("") == {}
    assert parse_environment_map("factory-qa=ccpool_x,qa-bad=") == {"factory-qa": "ccpool_x", "qa-bad": ""}


def test_parse_environment_map_reads_account_lists_as_targets() -> None:
    parsed = parse_environment_map(
        '{"one": [{"account": "acct-a", "target": "t-a"}],'
        ' "two": [{"account": "acct-a", "target": "t-a"}, {"account": "acct-b", "target": "t-b"}],'
        ' "legacy": "t-c"}'
    )

    assert parsed == {
        "one": (AccountTarget("acct-a", "t-a"),),
        "two": (AccountTarget("acct-a", "t-a"), AccountTarget("acct-b", "t-b")),
        "legacy": "t-c",
    }
    assert pools(parsed) == {"one": frozenset({"acct-a"}), "two": frozenset({"acct-a", "acct-b"})}
    assert pools(parse_environment_map("legacy=t-c")) == {}


@pytest.mark.parametrize(
    "raw",
    [
        '{"qa": []}',
        '{"qa": [{"account": "acct-a"}]}',
        '{"qa": [{"account": "acct-a", "target": ""}]}',
        '{"qa": [{"account": "", "target": "t-a"}]}',
        '{"qa": [{"account": "bad id", "target": "t-a"}]}',
        '{"qa": [{"account": " acct-a", "target": "t-a"}]}',
        '{"qa": [{"account": "acct/a", "target": "t-a"}]}',
        '{"qa": [{"account": "..", "target": "t-a"}]}',
        '{"qa": [{"account": "%s", "target": "t-a"}]}' % ("a" * 65),
        '{"qa": [{"account": "acct-a", "target": 3}]}',
        '{"qa": ["t-a"]}',
        '{"qa": [{"account": "acct-a", "target": "t-a"}, {"account": "acct-a", "target": "t-b"}]}',
        '{"qa": 7}',
        '{"qa": ',
        '["qa"]',
    ],
)
def test_parse_environment_map_fails_closed_on_malformed_lists(raw: str) -> None:
    with pytest.raises(LaunchFailed):
        parse_environment_map(raw)


def test_account_ids_follow_the_machines_config_grammar() -> None:
    from lib import machines_yml
    from lib.qa_runners import pool

    assert pool.ACCOUNT_ID.pattern == machines_yml.ACCOUNT_ID.pattern
    assert parse_environment_map('{"qa": [{"account": "%s", "target": "t-a"}]}' % ("a" * 64))["qa"][0].account == "a" * 64


def test_create_passes_account_states_only_to_runners_that_accept_them() -> None:
    seen: list[object] = []

    def pooled_factory(account_states: AccountStateReader | None = None) -> FakeRunner:
        seen.append(account_states)
        return FakeRunner("pooled")

    def reader(accounts: Sequence[str], project: str | None = None) -> Mapping[str, AccountState]:
        return {}

    qa_runners.register("test-pooled", pooled_factory, accepts_account_states=True)
    qa_runners.register("test-plain", FakeRunner)
    try:
        assert isinstance(qa_runners.create("test-pooled", account_states=reader), FakeRunner)
        assert isinstance(qa_runners.create("test-plain", account_states=reader), FakeRunner)
        assert isinstance(qa_runners.create("test-pooled"), FakeRunner)
    finally:
        qa_runners._REGISTRY.pop("test-pooled")
        qa_runners._REGISTRY.pop("test-plain")
    assert seen == [reader, None]


MACHINES_YML_ALLOWED = {"claude_cloud.py", "__init__.py"}


def test_qa_runners_never_imports_the_database_or_machines_config() -> None:
    package = Path(qa_runners.__file__).parent
    for path in package.glob("*.py"):
        tree = ast.parse(path.read_text())
        imported = {alias.name for node in ast.walk(tree) if isinstance(node, ast.Import) for alias in node.names}
        imported |= {node.module or "" for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)}
        leaves = {name.split(".")[-1] for name in imported}
        assert "sqlite3" not in leaves, path.name
        if path.name not in MACHINES_YML_ALLOWED:
            assert "machines_yml" not in leaves, path.name
    assert (package / "pool.py").exists()


class CursorShapedRunner:
    def __init__(self, targets: Sequence[AccountTarget[str]], account_states: AccountStateReader) -> None:
        self.pool = AccountPool(targets, account_states)
        self.limited_keys: set[str] = set()
        self.attempts: list[str] = []

    def launch(self, lane: Lane) -> Launched:
        return self.pool.launch(lambda target: self._launch_on(target, lane))

    def _launch_on(self, target: AccountTarget[str], lane: Lane) -> Launched:
        self.attempts.append(target.account)
        if target.target in self.limited_keys:
            raise UsageLimit(f"{target.account} is at its usage limit")
        return Launched(f"{target.account}-{lane.lane_id}", f"https://agents.invalid/{target.account}")


TWO_ACCOUNTS = (AccountTarget("acct-a", "CURSOR_KEY_A"), AccountTarget("acct-b", "CURSOR_KEY_B"))


def _reader(**by_name: AccountState) -> AccountStateReader:
    states = {name.replace("_", "-"): state for name, state in by_name.items()}
    return lambda accounts, project=None: {account: states[account] for account in accounts if account in states}


def test_pool_picks_the_account_with_the_most_headroom() -> None:
    runner = CursorShapedRunner(
        TWO_ACCOUNTS, _reader(acct_a=AccountState(score=0.2), acct_b=AccountState(score=0.9))
    )

    assert runner.launch(LANE).agent_id == "acct-b-lane-1"
    assert runner.attempts == ["acct-b"]


@pytest.mark.parametrize(
    ("a", "b", "picked"),
    [
        (AccountState(score=0.5, running=2), AccountState(score=0.5, running=1), "acct-b"),
        (AccountState(score=0.5, recent_placements=3), AccountState(score=0.5, recent_placements=1), "acct-b"),
        (AccountState(score=0.5, last_placed_at=(20.0, 0)), AccountState(score=0.5, last_placed_at=(10.0, 0)), "acct-b"),
        (AccountState(score=0.5), AccountState(score=0.5), "acct-a"),
    ],
)
def test_pool_breaks_headroom_ties_like_build_placement(a: AccountState, b: AccountState, picked: str) -> None:
    runner = CursorShapedRunner(TWO_ACCOUNTS, _reader(acct_a=a, acct_b=b))

    runner.launch(LANE)

    assert runner.attempts == [picked]


@pytest.mark.parametrize(
    "unavailable",
    [AccountState(score=1.0, paused=True), AccountState(score=1.0, signed_in=False), AccountState(score=1.0, limited=True)],
)
def test_pool_skips_a_paused_unsigned_in_or_limited_account(unavailable: AccountState) -> None:
    assert not unavailable.eligible
    runner = CursorShapedRunner(TWO_ACCOUNTS, _reader(acct_a=unavailable, acct_b=AccountState(score=0.1)))

    runner.launch(LANE)

    assert runner.attempts == ["acct-b"]


def test_pool_falls_back_to_the_next_account_on_a_usage_limit() -> None:
    runner = CursorShapedRunner(
        TWO_ACCOUNTS, _reader(acct_a=AccountState(score=0.9), acct_b=AccountState(score=0.1))
    )
    runner.limited_keys.add("CURSOR_KEY_A")

    assert runner.launch(LANE).agent_id == "acct-b-lane-1"
    assert runner.attempts == ["acct-a", "acct-b"]


def test_pool_raises_usage_limit_once_every_account_is_tried_with_no_further_retry() -> None:
    runner = CursorShapedRunner(
        TWO_ACCOUNTS, _reader(acct_a=AccountState(score=0.9), acct_b=AccountState(score=0.1))
    )
    runner.limited_keys.update({"CURSOR_KEY_A", "CURSOR_KEY_B"})

    with pytest.raises(UsageLimit):
        runner.launch(LANE)
    assert runner.attempts == ["acct-a", "acct-b"]


def test_pool_raises_usage_limit_when_one_account_is_limited_and_the_other_paused() -> None:
    runner = CursorShapedRunner(
        TWO_ACCOUNTS, _reader(acct_a=AccountState(limited=True), acct_b=AccountState(paused=True))
    )

    with pytest.raises(UsageLimit):
        runner.launch(LANE)
    assert runner.attempts == []


def test_pool_raises_launch_failed_when_every_account_is_paused_or_signed_out() -> None:
    runner = CursorShapedRunner(
        TWO_ACCOUNTS, _reader(acct_a=AccountState(paused=True), acct_b=AccountState(signed_in=False))
    )

    with pytest.raises(LaunchFailed):
        runner.launch(LANE)
    assert runner.attempts == []


@pytest.mark.parametrize("error", [RunnerOutage("down"), LaunchFailed("bad lane")])
def test_pool_propagates_outages_and_launch_failures_without_retrying(error: LaunchError) -> None:
    pool = AccountPool(TWO_ACCOUNTS, _reader(acct_a=AccountState(score=0.9), acct_b=AccountState(score=0.1)))
    attempts: list[str] = []

    def attempt(target: AccountTarget[str]) -> Launched:
        attempts.append(target.account)
        raise error

    with pytest.raises(type(error)):
        pool.launch(attempt)
    assert attempts == ["acct-a"]


def test_pool_without_a_reader_tries_accounts_in_config_order() -> None:
    pool = AccountPool(TWO_ACCOUNTS)

    assert pool.launch(lambda target: target.account) == "acct-a"


class EmptyCacheReader(dict[str, AccountState]):
    def __call__(self, accounts: Sequence[str], project: str | None = None) -> Mapping[str, AccountState]:
        return {"acct-a": AccountState(paused=True), "acct-b": AccountState(score=0.9)}


def test_pool_consults_a_reader_that_is_false_valued() -> None:
    reader = EmptyCacheReader()
    assert not reader

    assert AccountPool(TWO_ACCOUNTS, reader).launch(lambda target: target.account) == "acct-b"


@pytest.mark.parametrize(
    "targets",
    [
        (),
        (AccountTarget("acct-a", "CURSOR_KEY_A"), AccountTarget("acct-a", "CURSOR_KEY_B")),
        (AccountTarget("bad id", "CURSOR_KEY_A"),),
        (AccountTarget("a" * 65, "CURSOR_KEY_A"),),
    ],
)
def test_pool_refuses_no_accounts_or_a_repeated_account(targets: tuple[AccountTarget[str], ...]) -> None:
    with pytest.raises(LaunchFailed):
        AccountPool(targets)


def test_create_for_host_hands_the_account_state_reader_to_the_claude_cloud_runner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[tuple[str, ...]] = []

    def reader(accounts: Sequence[str], project: str | None = None) -> Mapping[str, AccountState]:
        seen.append(tuple(accounts))
        return {account: AccountState(paused=True) for account in accounts}

    monkeypatch.setenv(WORK_ROOT_ENV, str(tmp_path / "work"))
    monkeypatch.setenv(
        ENVIRONMENTS_ENV,
        json.dumps({"qa-pool": [{"account": "acct-a", "target": "/srv/a"}, {"account": "acct-b", "target": "/srv/b"}]}),
    )
    here = Device(name="here", slot_max=1, harnesses={"claude": "claude-bot"}, local=True)
    runner = qa_runners.create_for_host("claude-cloud", MachinesConfig(devices=(here,), orch_host="here"), reader)

    with pytest.raises(LaunchFailed, match="signed in"):
        runner.launch(Lane("lane-1", "brief", "acme/widgets", "main", "qa-pool", None))
    assert seen == [("acct-a", "acct-b")]
