"""Exercise the same Cursor registry paths used by the automatic QA worker."""
from dataclasses import replace

import pytest

from lib import qa_runners
from lib.machines_yml import MachinesConfig
from lib.qa_runners.cursor_cloud import CursorCloudRunner
from lib.qa_runners.grok_cli import ProductionOptIn
from lib.qa_runners.grok_cli_accounts import NoSelection, measure_profile, select
from lib.qa_runners.pool import AccountState
from tests.test_qa_grok_cli_accounts import NOW, PIN, TARGET, _SIGNED_IN, _SIGNED_OUT, pair as pair
from tests.test_qa_grok_cli_plan import git_fixture as git_fixture
from tests.test_qa_grok_cli_worker import _clap_help


def _worker(path, states):
    if path == "registry":
        runner = qa_runners.create("cursor-cloud", states)
    else:
        runner = qa_runners.create_for_host("cursor-cloud", MachinesConfig() if path == "host" else None, states)
    assert isinstance(runner, CursorCloudRunner)
    return runner


def _inputs(pair, checkout):
    a, b, evidence = pair
    return ProductionOptIn(
        enabled=True, approved_models=TARGET.approved, cli_version="2.0.25", help_fixtures=_clap_help(),
        candidates=[a, b], checkout=checkout, environ={}, evidence=evidence,
        states=lambda names: {name: AccountState(score=999) for name in names},
    )


def _select(inputs):
    return select(inputs.candidates, PIN, TARGET, NOW, inputs.checkout, inputs.environ,
                  evidence=inputs.evidence, states=inputs.states)


@pytest.mark.parametrize("path", ["registry", "host", "no-machines"])
def test_worker_combines_fresh_db_and_profile_vetoes(path, pair, git_fixture):
    a, b, _ = pair
    ka, kb = measure_profile(a.profile), measure_profile(b.profile)
    live = {a.account: AccountState(score=10), b.account: AccountState(score=1)}
    replies = {ka: _SIGNED_OUT, kb: _SIGNED_IN}
    observed = []

    def status(key):
        observed.append(key)
        return 0, replies[key]

    runner = _worker(path, lambda names: live.copy())
    inputs = runner.subscription_inputs(_inputs(pair, git_fixture), status)
    assert _select(inputs).plan.account == b.account
    assert observed == [ka, kb]
    observed.clear()
    live[b.account] = replace(live[b.account], limited=True)
    assert isinstance(_select(inputs), NoSelection)
    assert observed == [ka]
    replies[ka] = _SIGNED_IN
    assert _select(inputs).plan.account == a.account
    live[a.account] = replace(live[a.account], paused=True)
    observed.clear()
    assert isinstance(_select(inputs), NoSelection)
    assert not observed
    with pytest.raises(qa_runners.RunnerOutage, match="metered API launches are disabled"):
        runner.ping()


def test_host_state_never_defaults_to_caller_or_sends_for_unknown_alias(pair, git_fixture):
    a, b, _ = pair
    original = _inputs(pair, git_fixture)
    assert _select(original).plan.account == a.account
    for state in (None, lambda names: {}, lambda names: 1 / 0):
        bound = _worker("host", state).subscription_inputs(original, lambda key: pytest.fail("unexpected read"))
        assert isinstance(_select(bound), NoSelection)
    runner = _worker("host", lambda names: {name: AccountState() for name in names})
    repeated = replace(original, candidates=[a, replace(b, account=a.account)])
    bound = runner.subscription_inputs(repeated, lambda key: pytest.fail("ambiguous profile"))
    assert not bound.states([a.account, "unknown"])


def test_only_the_unchanged_profile_can_supply_status(tmp_path, pair, git_fixture):
    a, b, _ = pair
    runner = _worker("host", lambda names: {name: AccountState() for name in names})

    def read(key):
        if key == measure_profile(a.profile):
            raise OSError("private-value")
        b.profile.grok_home.rename(tmp_path / "old-home")
        b.profile.grok_home.mkdir()
        return 0, _SIGNED_IN

    inputs = runner.subscription_inputs(_inputs(pair, git_fixture), read)
    assert not inputs.states([a.account, b.account])
