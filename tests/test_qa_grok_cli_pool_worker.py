"""Choose among several personal subscriptions and projects. Every account, CLI and remote here is disposable."""

from __future__ import annotations

import json
import re
import time
import traceback
from collections import defaultdict
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

import pytest

from lib import lane_limit
from lib.commands import qa as qa_command
from lib.machines_yml import Account, Device, MachinesConfig
from lib.qa_runners import (
    AgentInfo, Lane, Launched, LaunchFailed, RunnerOutage, grok_cli, grok_cli_lifecycle, grok_cli_send,
    submission_uncertain,
)
from lib.qa_runners.cursor_cloud import CursorCloudRunner
from lib.qa_runners.grok_cli import (
    GrokCliTransport,
    LaunchPreparation,
    ProductionOptIn,
    ProductionProofBundle,
    ReadinessDecision,
    SavedAttempt,
    evaluate_production_readiness,
    plan_production_launch,
)
from lib.qa_runners.grok_cli_accounts import (
    Candidate, LoginBinding, NoSelection, ProfileKey, Selection, measure_profile, select, whoami_gate, worker_states,
)
from lib.qa_runners.grok_cli_contract import PINNED_CLI_VERSION, SYNTHETIC_COMPATIBLE_CLI_VERSION
from lib.qa_runners.grok_cli_lifecycle import BoundRun, GrokCliLifecycle, PersistedRunState, RequestedProfile
from lib.qa_runners.grok_cli_plan import CheckoutSpec
from lib.qa_runners.grok_cli_records import AttemptBinding, SyntheticRunBinding, TrustedProfile
from lib.qa_runners.grok_cli_send import GrokCliSender
from lib.qa_runners.pool import AccountState
from lib.queue import JobRequest
from tests.test_qa_cloud import Lab
from tests.test_qa_grok_cli_accounts import (
    _SIGNED_OUT, PIN, TARGET, Evidence, _accounts, _candidate, _digest, _reader, _select, pair as pair,
)
from tests.test_qa_grok_cli_help import CLAP_CLOUD_HELP
from tests.test_qa_grok_cli_lifecycle import STOP_HELP, _argvs, _item, _j, _make_lifecycle, _page, _raw, _stop_scenario
from tests.test_qa_grok_cli_plan import ACCOUNT, NOW, _git, _proof, git_fixture as git_fixture
from tests.test_qa_grok_cli_qualification import control as control
from tests.test_qa_grok_cli_revision import rig as rig, unpublished as unpublished
from tests.test_qa_grok_cli_send import (
    _config, _FakeCli, fake_cli as fake_cli, git_calls as git_calls, work_root as work_root,
)
from tests.test_qa_grok_cli_worker import (
    _BILLING, _CLOUD_REPLY, _COLLECTION, _LIVE_HELP, _PROTECTION, _READY_FP, _READY_STATUS, _REMOVALS, _REVISION,
    _SEND_REPLY, _SIGNED_IN, _CloudWorker, _QueuedLane, _TrustedHost, _bound_bundle, _bound_plan, _cli_calls,
    _clap_help, _diagnosis, _hold, _kill, _receipt_state, _receipts, _record_2_0_25, _replace_slot, _runbook_section,
    _synthetic_reads, _with_2_0_25_help,
    cloud_worker as cloud_worker, host as host, no_rest as no_rest, ready as ready, transport as transport,
)

B, C = "personal-b", "personal-c"
REPO_1, REPO_2 = "maxharris1/factory", "maxharris1/second"


def _bundle(account: str, checkout: CheckoutSpec) -> ProductionProofBundle:
    scope = replace(_bound_plan(), account=account, head=checkout.head, environment_fingerprint=_READY_FP)
    return _bound_bundle(scope, now=NOW)


@dataclass
class _Pool:
    lane: Lane
    opt_in: ProductionOptIn
    bundles: dict[str, ProductionProofBundle]

    def with_bundles(self, *bundles: object, **states: AccountState) -> ProductionOptIn:
        """Rank ACCOUNT, B, C in that order unless ``states`` says otherwise."""
        scores = {ACCOUNT: AccountState(score=9), B: AccountState(score=5), C: AccountState(score=1)}
        return replace(
            self.opt_in, proof_bundle=None, proof_bundles=bundles,
            states=_reader(**{**scores, **{{"a": ACCOUNT, "b": B, "c": C}[key]: s for key, s in states.items()}}),
        )

    def qualified(self, *accounts: str, **states: AccountState) -> ProductionOptIn:
        return self.with_bundles(*(self.bundles[account] for account in accounts), **states)


@pytest.fixture
def pool(ready: Any, tmp_path: Path, git_fixture: CheckoutSpec) -> _Pool:
    lane, opt_in = ready()
    others = [_candidate(tmp_path / name, name) for name in (B, C)]
    for other in others:
        opt_in.evidence.enroll(other, f"login-{other.account}")
    opt_in = replace(opt_in, candidates=(*opt_in.candidates, *others))
    return _Pool(lane, opt_in, {account: _bundle(account, git_fixture) for account in (ACCOUNT, B, C)})


def _decide(pool: _Pool, opt_in: ProductionOptIn, saved: str | None = None) -> ReadinessDecision:
    return evaluate_production_readiness(pool.lane, opt_in, now=NOW, saved_account=lambda _lane_id: saved)


def _chosen(decision: ReadinessDecision) -> str | None:
    return decision.launch_plan.account if decision.launch_plan is not None else None


def _why(decision: ReadinessDecision) -> tuple[str | None, str | None]:
    assert not decision.allowed
    return decision.first_missing_proof, decision.refusal_code


PAUSED = AccountState(score=99, paused=True)


@pytest.mark.parametrize(("qualified", "states", "winner"), [
    pytest.param((C, B, ACCOUNT), {}, ACCOUNT, id="rank-beats-bundle-order"),
    pytest.param((ACCOUNT, B, C), {"b": AccountState(score=20)}, B, id="live-rank"),
    pytest.param((ACCOUNT, B, C), {"a": PAUSED}, B, id="held"),
    pytest.param((ACCOUNT, B, C), {"a": PAUSED, "b": AccountState(score=99, limited=True)}, C, id="held-and-exhausted"),
    pytest.param((ACCOUNT, B, C), {"a": AccountState(score=99, signed_in=False)}, B, id="signed-out"),
    pytest.param((B, C), {}, B, id="top-unqualified"),
    pytest.param((C,), {}, C, id="only-last-qualified"),
])
def test_highest_ranked_qualified_subscription_wins(
    pool: _Pool, qualified: tuple[str, ...], states: dict[str, AccountState], winner: str
) -> None:
    decision = _decide(pool, pool.qualified(*qualified, **states))
    assert decision.allowed and _chosen(decision) == winner


def test_stale_or_billed_proof_skips_to_the_next_subscription(pool: _Pool) -> None:
    stale = _replace_slot(pool.bundles[ACCOUNT], "billing", recorded_at=NOW - 101)
    billed = _replace_slot(pool.bundles[B], "billing", new_charges=1)
    assert _chosen(_decide(pool, pool.with_bundles(stale, billed, pool.bundles[C]))) == C
    assert _why(_decide(pool, pool.with_bundles(stale, billed))) == (_BILLING, "stale-proof")
    assert _why(_decide(pool, pool.with_bundles(stale, billed, c=PAUSED, a=PAUSED))) == (
        _BILLING, "billing-not-settled-zero"
    )


def test_refusal_names_the_subscription_that_got_furthest(pool: _Pool) -> None:
    late = _replace_slot(pool.bundles[C], "private_collection", summary_verified=False)
    assert _why(_decide(pool, pool.with_bundles(late))) == (_COLLECTION, "collection-unverified")
    assert _why(_decide(pool, pool.with_bundles())) == (_BILLING, "missing-proof")


def test_one_subscription_cannot_borrow_proofs_from_two_bundles(pool: _Pool) -> None:
    whole = pool.bundles[ACCOUNT]
    halves = (replace(whole, billing=None), ProductionProofBundle(billing=whole.billing))
    assert _why(_decide(pool, pool.with_bundles(*halves))) == ("served-grok-profile", "missing-proof")


def test_single_bundle_extends_and_equals_a_list_of_one(pool: _Pool) -> None:
    single = replace(pool.opt_in, candidates=pool.opt_in.candidates[:1])
    listed = replace(single, proof_bundle=None, proof_bundles=[pool.bundles[ACCOUNT]])
    assert _decide(pool, single).allowed and _decide(pool, single) == _decide(pool, listed)

    extended = replace(pool.qualified(B, a=PAUSED), proof_bundle=pool.bundles[ACCOUNT])
    assert _chosen(_decide(pool, extended)) == B
    assert _chosen(_decide(pool, replace(extended, states=pool.qualified().states))) == ACCOUNT


@pytest.mark.parametrize("changes", [
    {"proof_bundles": None}, {"proof_bundles": iter(())}, {"proof_bundles": {}},
    {"checkouts": None}, {"checkouts": [(REPO_1, None)]}, {"checkouts": {"": None}}, {"checkouts": {" ": None}},
    {"checkouts": {1: None}},
])
def test_malformed_pool_inputs_are_an_invalid_opt_in(
    pool: _Pool, transport: Any, git_calls: list[list[str]], changes: dict[str, Any]
) -> None:
    opt_in = replace(pool.qualified(ACCOUNT), **changes)
    git_calls.clear()
    assert _why(_decide(pool, opt_in)) == ("trusted-opt-in", "invalid-opt-in")
    assert _diagnosis(transport(opt_in).transport_status()) == ("refused", "trusted-opt-in", "invalid-opt-in")
    assert git_calls == []


@pytest.fixture
def second(tmp_path: Path, pool: _Pool) -> tuple[Lane, CheckoutSpec, CheckoutSpec]:
    remote = tmp_path / f"remote/{REPO_2}.git"
    remote.mkdir(parents=True)
    _git(remote, "init", "--bare", "-b", "main")
    root, base_root = tmp_path / "second", tmp_path / "second-base"
    _git(tmp_path, "clone", remote.as_uri(), str(root))
    (root / "file").write_text("second base")
    _git(root, "add", "file")
    _git(root, "commit", "-m", "second base")
    base = _git(root, "rev-parse", "HEAD")
    _git(root, "switch", "-c", "qa/disposable-2")
    (root / "file").write_text("second head")
    _git(root, "commit", "-am", "second head")
    _git(root, "push", "-u", "origin", "HEAD")
    _git(root, "worktree", "add", "-b", "qa/disposable-base", str(base_root), base)
    _git(base_root, "push", "-u", "origin", "HEAD")
    head = _git(root, "rev-parse", "HEAD")
    evidence: Any = pool.opt_in.evidence
    for [login] in evidence.logins.values():
        [binding] = evidence.bindings[login.login]
        [candidate] = [item for item in pool.opt_in.candidates if item.account == binding.account]
        evidence.bindings[login.login].append(
            LoginBinding(login.login, binding.account, _digest(candidate.proof, repo=REPO_2), NOW)
        )
    lane = replace(pool.lane, lane_id="lane-second", repo=REPO_2, commits=(head, base))
    return lane, CheckoutSpec(root, base, head, "factory-qa"), CheckoutSpec(base_root, base, base, "factory-qa")


def test_each_project_uses_its_own_checkout_and_subscription(
    pool: _Pool, second: Any, git_fixture: CheckoutSpec, git_calls: list[list[str]]
) -> None:
    lane, head, base = second
    opt_in = replace(
        pool.with_bundles(pool.bundles[B], _bundle(ACCOUNT, head), _bundle(C, base)),
        checkout=None, checkouts={REPO_1: git_fixture, REPO_2: (head, base)},
    )
    base_lane = replace(lane, lane_id="lane-second-base", commits=(base.head,))
    for asked, spec, account in ((pool.lane, git_fixture, B), (lane, head, ACCOUNT), (base_lane, base, C)):
        plan = evaluate_production_readiness(asked, opt_in, now=NOW).launch_plan
        assert plan is not None
        assert (plan.account, plan.head, plan.cwd) == (account, spec.head, str(Path(spec.checkout_dir).resolve()))

    swapped = replace(opt_in, checkouts={REPO_1: head, REPO_2: git_fixture})
    assert _why(_decide(pool, swapped)) == (_REVISION, "wrong-repo")

    git_calls.clear()
    unlisted = replace(opt_in, checkout=git_fixture, checkouts={REPO_2: head})
    assert _why(_decide(pool, unlisted)) == (_REVISION, "missing-checkout")
    malformed = replace(opt_in, checkouts={REPO_1: (git_fixture, None, None)})
    assert _why(_decide(pool, malformed)) == (_REVISION, "invalid-checkout")
    assert git_calls == []


def test_laneless_status_covers_every_project_and_bundle(
    pool: _Pool, second: Any, transport: Any, git_fixture: CheckoutSpec, git_calls: list[list[str]]
) -> None:
    _, head, base = second
    unready = replace(git_fixture, head="HEAD")
    opt_in = replace(
        pool.with_bundles(object(), _bundle(C, base)), checkout=None, checkouts={REPO_1: unready, REPO_2: (head, base)},
    )
    git_calls.clear()
    assert _diagnosis(transport(opt_in).transport_status()) == _READY_STATUS
    for changes, step, code in (
        ({"checkouts": {REPO_1: unready}}, _REVISION, "invalid-checkout"),
        ({"checkouts": {REPO_1: None}, "checkout": git_fixture}, _REVISION, "missing-checkout"),
        ({"proof_bundles": (_bundle("other", head), _replace_slot(_bundle(B, head), "billing", new_charges=1))},
         _BILLING, "billing-not-settled-zero"),
    ):
        assert _diagnosis(transport(replace(opt_in, **changes)).transport_status()) == ("refused", step, code)
    assert git_calls == []


@pytest.mark.parametrize(("qualified", "states", "expected"), [
    pytest.param((ACCOUNT, B, C), {}, C, id="ranked-last"),
    pytest.param((ACCOUNT, B), {}, (_BILLING, "scope-mismatch"), id="unqualified"),
    pytest.param((ACCOUNT, B, C), {"c": PAUSED}, (_PROTECTION, "paused"), id="held"),
    pytest.param((ACCOUNT, B, C), {"c": AccountState(limited=True)}, (_PROTECTION, "exhausted"), id="exhausted"),
    pytest.param((ACCOUNT, B, C), {"c": PAUSED, "b": AccountState(signed_in=False)},
                 (_PROTECTION, "no-eligible-candidate"), id="several-excluded"),
])
def test_saved_receipt_stays_with_its_subscription(
    pool: _Pool, qualified: tuple[str, ...], states: dict[str, AccountState], expected: object
) -> None:
    decision = _decide(pool, pool.qualified(*qualified, **states), saved=C)
    assert (_chosen(decision) if decision.allowed else _why(decision)) == expected


def test_saved_subscription_removed_from_the_pool_is_not_replaced(pool: _Pool) -> None:
    opt_in = pool.qualified(ACCOUNT, B, C)
    removed = replace(opt_in, candidates=opt_in.candidates[:2])
    assert _why(_decide(pool, removed, saved=C)) == (_PROTECTION, "no-eligible-candidate")


def _drifting(real: Callable[..., Any]) -> Callable[..., Any]:
    def drifted(*args: Any, **kwargs: Any) -> Selection:
        chosen = real(*args, **kwargs)
        return replace(chosen, order=(*chosen.order[:-1], replace(chosen.order[-1], head="c" * 40)))
    return drifted


def test_a_drifted_sibling_plan_is_refused(pool: _Pool, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(grok_cli, "select", _drifting(grok_cli.select))
    assert _why(_decide(pool, pool.qualified(ACCOUNT, B, C))) == (_PROTECTION, "plan-drift")


def test_transport_sends_once_on_the_first_qualified_subscription(
    pool: _Pool, transport: Any, fake_cli: _FakeCli, work_root: Path, tmp_path: Path
) -> None:
    opt_in = pool.qualified(B, C)
    assert transport(opt_in).launch(pool.lane).agent_id == _SEND_REPLY["id"]
    [sent] = fake_cli.invocations()
    assert sent["env"]["HOME"] == str((tmp_path / B / "home").resolve())
    assert GrokCliSender(_config(fake_cli.binary, work_root)).saved_account(pool.lane.lane_id) == B

    for states in ({}, {"c": AccountState(score=99)}, {"b": PAUSED}):
        adopted = transport(pool.qualified(ACCOUNT, B, C, **states)).launch(pool.lane)
        assert adopted.agent_id == _SEND_REPLY["id"] and adopted.adopted is True
    assert len(fake_cli.invocations()) == 1


def test_unresolved_send_never_moves_to_another_subscription(
    pool: _Pool, transport: Any, fake_cli: _FakeCli, work_root: Path
) -> None:
    fake_cli.configure({"help": _LIVE_HELP, "exit_code": 1})
    with pytest.raises(RunnerOutage, match="^grok-send-cli-failed$"):
        transport(pool.qualified(B)).launch(pool.lane)

    everyone = (ACCOUNT, B, C)
    with pytest.raises(RunnerOutage, match="^grok-send-submission-unresolved$") as info:
        transport(pool.qualified(*everyone)).launch(pool.lane)
    assert submission_uncertain(info.value)
    held = transport(pool.qualified(*everyone, b=PAUSED))
    assert _diagnosis(held.transport_status(pool.lane)) == ("refused", _PROTECTION, "paused")
    with pytest.raises(LaunchFailed, match="^grok-transport-paused$"):
        held.launch(pool.lane)
    assert held.may_have_sent(pool.lane.lane_id) and _receipt_state(work_root) == "submitting"

    run = {
        **_SEND_REPLY, "account": B, "lane_id": pool.lane.lane_id, "environment": pool.lane.environment_name,
        "head": pool.lane.commits[0], "repo": pool.lane.repo,
    }
    fake_cli.configure({
        "help": _LIVE_HELP, "get": json.dumps(run), "list_stdout": json.dumps({"runs": [run], "next_cursor": None}),
    })
    assert transport(pool.qualified(*everyone)).reconcile(pool.lane) == Launched(run["id"], run["url"])
    assert len(fake_cli.invocations()) == 1


def test_lost_proof_after_the_probe_never_falls_through_to_a_sibling(
    pool: _Pool, transport: Any, fake_cli: _FakeCli, work_root: Path
) -> None:
    opt_in = pool.qualified(B, C)
    real = opt_in.states
    assert real is not None

    def states(names: Any) -> Any:
        current = dict(real(names))
        if fake_cli.probes():
            current[B] = PAUSED
        return current

    with pytest.raises(LaunchFailed, match="^grok-transport-plan-drift$"):
        transport(replace(opt_in, states=states)).launch(pool.lane)
    assert fake_cli.invocations() == [] and _receipts(work_root) == []


def _with_busier_control(rig: Any, tmp_path: Path) -> ProductionOptIn:
    other = _candidate(tmp_path / B, B)
    rig.opt_b.evidence.enroll(other, f"login-{B}")
    return replace(
        rig.opt_b, candidates=(other, *rig.opt_b.candidates),
        states=_reader(**{ACCOUNT: AccountState(score=1), B: AccountState(score=9)}),
    )


def _whole_pool(opt_in: ProductionOptIn, **late: AccountState) -> Callable[..., Any]:
    """Return a reader that ignores the names it is asked for, as a pool snapshot does."""
    assert opt_in.states is not None
    everyone = opt_in.states([ACCOUNT, B])
    return lambda _names: {**everyone, **late}


@pytest.mark.parametrize("whole_pool", [False, True], ids=["asked-names-only", "whole-pool"])
def test_control_qualifies_its_own_lower_ranked_subscription(rig: Any, tmp_path: Path, whole_pool: bool) -> None:
    opt_in = _with_busier_control(rig, tmp_path)
    if whole_pool:
        opt_in = replace(opt_in, states=_whole_pool(opt_in))
    transport = rig.transport(opt_in, rig.control)
    assert _diagnosis(transport.transport_status(rig.lane_b)) == _READY_STATUS
    assert transport.launch(rig.lane_b).agent_id == "run-b"
    [sent] = rig.cli.invocations()
    assert sent["env"]["HOME"] == str(Path(rig.opt_b.candidates[0].profile.home).resolve())


def test_control_account_held_after_the_probe_is_not_replaced(rig: Any, tmp_path: Path) -> None:
    opt_in = _with_busier_control(rig, tmp_path)
    before, after = _whole_pool(opt_in), _whole_pool(opt_in, **{ACCOUNT: PAUSED})
    opt_in = replace(opt_in, states=lambda names: (after if rig.cli.probes() else before)(names))
    with pytest.raises(LaunchFailed, match="^grok-transport-no-eligible-candidate$"):
        rig.transport(opt_in, rig.control).launch(rig.lane_b)
    assert rig.cli.invocations() == []


@pytest.mark.parametrize("sibling", [False, True], ids=["one-account", "with-sibling"])
def test_control_account_missing_after_the_probe_is_refused(rig: Any, tmp_path: Path, sibling: bool) -> None:
    opt_in = _with_busier_control(rig, tmp_path) if sibling else rig.opt_b
    # Indexing this snapshot would create a healthy state for a missing account.
    snapshot = defaultdict(AccountState, {ACCOUNT: AccountState(score=1), B: AccountState(score=9)})

    def states(_names: Any) -> Any:
        if rig.cli.probes():
            snapshot.pop(ACCOUNT, None)
        return snapshot

    with pytest.raises(LaunchFailed, match="^grok-transport-missing-state$"):
        rig.transport(replace(opt_in, states=states), rig.control).launch(rig.lane_b)
    assert rig.cli.invocations() == [] and _receipts(rig.work_root) == []


def test_higher_ranked_control_beats_a_lower_ranked_bundle(rig: Any, tmp_path: Path) -> None:
    opt_in = replace(
        _with_busier_control(rig, tmp_path), proof_bundles=(_bundle(B, rig.opt_b.checkout),),
        states=_reader(**{ACCOUNT: AccountState(score=9), B: AccountState(score=1)}),
    )
    transport = rig.transport(opt_in, rig.control)
    assert transport.launch(rig.lane_b).agent_id == "run-b"
    [sent] = rig.cli.invocations()
    assert sent["env"]["HOME"] == str(Path(rig.opt_b.candidates[0].profile.home).resolve())

    rig.authority.revoked = True
    rig.configure("run-c")
    assert transport.launch(replace(rig.lane_b, lane_id="lane-c")).agent_id == "run-c"
    assert rig.cli.invocations()[1]["env"]["HOME"] == str((tmp_path / B / "home").resolve())


def test_laneless_status_matches_a_control_to_its_own_project(rig: Any) -> None:
    spec = rig.opt_b.checkout
    opt_in = replace(rig.opt_b, checkout=None, checkouts={REPO_1: spec})
    assert _diagnosis(rig.transport(opt_in, rig.control).transport_status()) == _READY_STATUS
    elsewhere = replace(opt_in, checkouts={REPO_2: spec})
    assert _diagnosis(rig.transport(elsewhere, rig.control).transport_status()) == (
        "refused", _BILLING, "qualification-scope-mismatch"
    )


def test_pool_inputs_and_results_are_redacted(pool: _Pool, git_fixture: CheckoutSpec, tmp_path: Path) -> None:
    opt_in = replace(pool.qualified(ACCOUNT, B, C), checkouts={REPO_1: git_fixture})
    prepared = plan_production_launch(pool.lane, opt_in, now=NOW)
    assert isinstance(prepared, LaunchPreparation)
    chosen = select(
        opt_in.candidates, PIN, TARGET, NOW, git_fixture, {}, evidence=opt_in.evidence, states=opt_in.states
    )
    assert isinstance(chosen, Selection) and len(chosen.scopes) == len(chosen.order) == 3
    assert chosen.scopes[0] == chosen.scope and len({scope.login_digest for scope in chosen.scopes}) == 3
    private = (str(tmp_path), REPO_1, B, C, git_fixture.head, *(scope.login_digest for scope in chosen.scopes))
    for value in (opt_in, prepared, _decide(pool, opt_in)):
        assert not any(marker in repr(value) for marker in private)
    assert not any(scope.login_digest in repr(chosen) for scope in chosen.scopes)


EXHAUSTED = AccountState(limited=True)


def _exhausted(pair: Any, checkout: CheckoutSpec, **kwargs: Any) -> Selection | NoSelection:
    a, b, evidence = pair
    states = _reader(**{ACCOUNT: kwargs.pop("state", EXHAUSTED), B: kwargs.pop("sibling", EXHAUSTED)})
    return _select([a, b], evidence, states, checkout, **kwargs)


def test_allow_exhausted_saved_admits_only_the_receipt_owner(pair: Any, git_fixture: CheckoutSpec) -> None:
    owner = _exhausted(pair, git_fixture, allow_exhausted_saved=True, saved_account=ACCOUNT)
    assert _accounts(owner) == [ACCOUNT] and owner.excluded == (("exhausted", 1),)
    both = _exhausted(
        pair, git_fixture, allow_exhausted_saved=True, saved_account=ACCOUNT, sibling=AccountState(score=9)
    )
    assert _accounts(both) == [ACCOUNT, B] and both.excluded == ()


@pytest.mark.parametrize("kwargs", [
    {}, {"saved_account": ACCOUNT}, {"allow_exhausted_saved": True},
    {"allow_exhausted_saved": True, "saved_account": "other"},
    {"allow_exhausted_saved": 1, "saved_account": ACCOUNT},
])
def test_allow_exhausted_saved_keeps_fresh_sends_refused(
    pair: Any, git_fixture: CheckoutSpec, kwargs: dict[str, Any]
) -> None:
    assert _exhausted(pair, git_fixture, **kwargs) == NoSelection("no-eligible-candidate", (("exhausted", 2),))


def test_allow_exhausted_saved_is_off_for_readiness(pool: _Pool) -> None:
    opt_in = pool.qualified(ACCOUNT, a=EXHAUSTED, b=EXHAUSTED, c=EXHAUSTED)
    for saved in (None, ACCOUNT):
        assert _why(_decide(pool, opt_in, saved=saved)) == (_PROTECTION, "exhausted")


@pytest.mark.parametrize(("state", "code"), [
    (AccountState(limited=True, paused=True), "paused"),
    (AccountState(limited=True, signed_in=False), "signed-out"),
    (AccountState(limited=True, score=float("nan")), "invalid-state"),
    (None, "missing-state"),
])
def test_allow_exhausted_saved_keeps_other_holds(
    pair: Any, git_fixture: CheckoutSpec, state: object, code: str
) -> None:
    result = _exhausted(pair, git_fixture, allow_exhausted_saved=True, saved_account=ACCOUNT, state=state)
    assert result == NoSelection("no-eligible-candidate", tuple(sorted(((code, 1), ("exhausted", 1)))))


def test_allow_exhausted_saved_keeps_identity_checks(pair: Any, git_fixture: CheckoutSpec, tmp_path: Path) -> None:
    a, b, evidence = pair
    asked: dict[str, Any] = {"allow_exhausted_saved": True, "saved_account": ACCOUNT}
    states = _reader(**{ACCOUNT: EXHAUSTED, B: EXHAUSTED})

    def refused(*candidates: Candidate) -> tuple[tuple[str, int], ...]:
        result = _select(list(candidates), evidence, states, git_fixture, **asked)
        assert isinstance(result, NoSelection)
        return result.excluded

    assert refused(replace(a, profile=b.profile)) == (("swapped-profile", 1),)
    second_login = _candidate(tmp_path / "a2", ACCOUNT)
    evidence.enroll(second_login, "login-a2")
    assert refused(a, second_login) == (("ambiguous-alias", 2),)
    evidence.logins.clear()
    assert refused(a) == (("unbound", 1),)


def test_allow_exhausted_saved_needs_the_login_gate_for_a_live_sign_in(
    pair: Any, git_fixture: CheckoutSpec
) -> None:
    a, _, evidence = pair
    states = worker_states([a], _reader(**{ACCOUNT: EXHAUSTED}), lambda _key: pytest.fail("read an exhausted login"))
    result = _select(
        [a], evidence, states, git_fixture, allow_exhausted_saved=True, saved_account=ACCOUNT,
        post_gates=(whoami_gate(lambda _key: (0, _SIGNED_OUT)),),
    )
    assert result == NoSelection("no-eligible-candidate", (("signed-out", 1),))


AGENT, URL = _CLOUD_REPLY["id"], _CLOUD_REPLY["url"]
EVERYONE = (ACCOUNT, B, C)
RANKED_LAST = AccountState(score=1)
RANKED_FIRST = AccountState(score=9)
BOUND_TO_B = BoundRun(AGENT, AGENT, B, RequestedProfile("grok-4.7"))
_NOT_SIGNED_IN = (0, _SIGNED_OUT)


class _Owners:
    def __init__(self, tmp_path: Path, pool: _Pool, worker: _CloudWorker) -> None:
        self.pool, self.worker, self.tmp_path = pool, worker, tmp_path
        self.opt_in = pool.qualified(*EVERYONE)
        self.logins = dict.fromkeys(EVERYONE, _SIGNED_IN)
        self.now = NOW
        self.cli_version = SYNTHETIC_COMPATIBLE_CLI_VERSION
        self.attempts: dict[str, Any] = {}
        self.remote_status = "running"
        self.logs: dict[str, Path] = {}
        self.accounts = EVERYONE
        self.rank(B)
        for account in EVERYONE:
            self.control(account, {"help": _raw(STOP_HELP)})

    def rank(self, first: str, **states: AccountState) -> None:
        names = {"a": ACCOUNT, "b": B, "c": C}
        self.worker.accounts = {
            **{account: RANKED_FIRST if account == first else RANKED_LAST for account in EVERYONE},
            **{names[key]: state for key, state in states.items()},
        }

    def root(self, account: str) -> Path:
        return self.tmp_path / "control" / str(EVERYONE.index(account))

    def control(self, account: str, scenario: dict[str, Any]) -> None:
        folder = self.root(account)
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "state.json").unlink(missing_ok=True)
        _, self.logs[account], _ = _make_lifecycle(folder, scenario, bind=False)

    def profile(self, account: str) -> Any:
        return next(item.profile for item in self.opt_in.candidates if item.account == account)

    def home(self, account: str) -> str:
        return str(Path(self.profile(account).home).resolve())

    def key(self, account: str) -> ProfileKey:
        key = measure_profile(self.profile(account))
        assert isinstance(key, ProfileKey)
        return key

    def lifecycle(self, account: str) -> GrokCliLifecycle:
        folder, profile = self.root(account), self.profile(account)
        base, _, _ = _make_lifecycle(
            folder, json.loads((folder / "scenario.json").read_text()), bind=False, max_output_bytes=65536,
            cli_version=self.cli_version, work_root=folder / "state",
        )
        return GrokCliLifecycle(
            replace(base._config, home=Path(profile.home), extra_env={"GROK_HOME": str(profile.grok_home)})
        )

    def read_status(self, key: ProfileKey) -> tuple[int, bytes]:
        [account] = [name for name in EVERYONE if self.key(name) == key]
        return self.logins[account]

    def read_synthetic(self, key: ProfileKey, binding: SyntheticRunBinding) -> Any:
        assert key == self.key(binding.account)
        return _synthetic_reads(binding, self.remote_status)

    def source_fields(self, **changes: Any) -> dict[str, Any]:
        fields = {
            "lifecycle": None, "read_status": self.read_status, "clock": lambda: self.now,
            "attempts": self.attempts.get if self.attempts else None, "read_synthetic": self.read_synthetic, **changes,
        }
        if "lifecycles" not in fields:
            fields["lifecycles"] = {account: self.lifecycle(account) for account in self.accounts}
        return fields

    def runner(self, **changes: Any) -> CursorCloudRunner:
        return self.worker.runner(self.opt_in, **self.source_fields(**changes))

    def transport(self) -> GrokCliTransport:
        transport = self.runner()._personal_cli
        assert transport is not None
        return transport

    def save_attempt(self, account: str = B) -> None:
        lane = self.pool.lane
        prepared = plan_production_launch(lane, self.opt_in, now=NOW, saved_account=lambda _lane_id: account)
        assert isinstance(prepared, LaunchPreparation) and prepared.launch_plan.account == account
        profile = TrustedProfile(account, lane.environment_name, lane.model or "")
        binding: AttemptBinding | SyntheticRunBinding = (
            AttemptBinding(AGENT, AGENT, "wf-1", "sess-1", profile) if self.cli_version == PINNED_CLI_VERSION
            else SyntheticRunBinding(
                AGENT, account, lane.lane_id, prepared.launch_plan.head, lane.repo, lane.environment_name
            )
        )
        self.attempts[AGENT] = SavedAttempt(
            binding, profile, self.key(account), prepared.launch_plan, cli_version=self.cli_version
        )

    def states(self) -> dict[str, PersistedRunState]:
        found = {account: self.lifecycle(account).load_state(AGENT) for account in EVERYONE}
        return {account: state for account, state in found.items() if state is not None}

    def bound_only_to_b(self) -> bool:
        return list(self.states()) == [B] and self.lifecycle(B).bound_snapshot(BOUND_TO_B) is not None

    def stop_confirmed(self) -> bool:
        stop = self.states()[B].stop
        return stop is not None and stop.confirmed

    def control_calls(self) -> dict[str, list[list[str]]]:
        return {account: _argvs(log) for account, log in self.logs.items() if log.exists()}

    def forget_control_calls(self) -> None:
        for log in self.logs.values():
            log.unlink(missing_ok=True)

    def can_stop(
        self, account: str, statuses: tuple[str, ...] = ("running", "stopped"), *, acknowledged: bool = True
    ) -> None:
        def reply(status: str) -> dict[str, Any]:
            row = _item(AGENT, account, status, machine=f"worker-{EVERYONE.index(account)}", cli_version="1.4.0")
            return {"get": _j(row), "list": _j(_page([row]))}

        self.control(account, _stop_scenario(
            [reply(status) for status in statuses],
            stop=_j({"id": AGENT, "account": account, "acknowledged": acknowledged}),
        ))

    def sends(self) -> int:
        return len(self.worker.cli.invocations())

    def lose_the_reply(self) -> None:
        self.worker.cli.configure({"help": _LIVE_HELP, "exit_code": 1})
        with pytest.raises(RunnerOutage, match="^grok-send-cli-failed$"):
            self.runner().launch(self.pool.lane)
        assert self.receipt()["binding"]["account"] == B and self.receipt()["state"] == "submitting"
        self.list_runs(AGENT)

    def list_runs(self, *run_ids: str) -> None:
        lane = self.pool.lane
        runs = [{
            "id": run_id, "url": URL, "account": B, "lane_id": lane.lane_id, "environment": lane.environment_name,
            "head": lane.commits[0], "repo": lane.repo,
        } for run_id in run_ids]
        self.worker.cli.configure({
            "help": _LIVE_HELP, "get": json.dumps(runs[0]) if runs else "",
            "list_stdout": json.dumps({"runs": runs, "next_cursor": None}),
        })

    def receipt(self) -> dict[str, Any]:
        [path] = _receipts(self.worker.cli_root)
        return json.loads(path.read_bytes())

    def edit_receipt(self, edit: Callable[[dict[str, Any]], object]) -> None:
        [path] = _receipts(self.worker.cli_root)
        receipt = json.loads(path.read_bytes())
        edit(receipt)
        path.write_text(json.dumps(receipt))


@pytest.fixture
def owners(tmp_path: Path, pool: _Pool, cloud_worker: _CloudWorker) -> _Owners:
    return _Owners(tmp_path, pool, cloud_worker)


def _rooted(lifecycle: GrokCliLifecycle, root: Path | None) -> GrokCliLifecycle:
    return GrokCliLifecycle(replace(lifecycle._config, work_root=root))


@pytest.mark.parametrize("build", [
    pytest.param(lambda a, b: {}, id="empty"),
    pytest.param(lambda a, b: [(ACCOUNT, a)], id="not-a-mapping"),
    pytest.param(lambda a, b: {"": a}, id="blank-account"),
    pytest.param(lambda a, b: {f" {ACCOUNT}": a}, id="padded-account"),
    pytest.param(lambda a, b: {1: a}, id="non-text-account"),
    pytest.param(lambda a, b: {ACCOUNT: a, B: None}, id="no-lifecycle"),
    pytest.param(lambda a, b: {ACCOUNT: a, B: a}, id="shared-lifecycle"),
    pytest.param(lambda a, b: {ACCOUNT: _rooted(a, None)}, id="unsaved-runs"),
    pytest.param(lambda a, b: {ACCOUNT: a, B: _rooted(b, a.work_root)}, id="same-root"),
    pytest.param(lambda a, b: {ACCOUNT: a, B: _rooted(b, a.work_root / "b")}, id="nested-root"),
    pytest.param(lambda a, b: {ACCOUNT: _rooted(a, b.work_root / "a"), B: b}, id="enclosing-root"),
])
def test_lifecycle_map_refuses_shared_or_malformed_owners(owners: _Owners, build: Callable[..., Any]) -> None:
    lifecycles = build(owners.lifecycle(ACCOUNT), owners.lifecycle(B))
    with pytest.raises(LaunchFailed, match="^grok-transport-config$"):
        owners.runner(lifecycles=lifecycles)
    with pytest.raises(LaunchFailed, match="^grok-transport-config$"):
        grok_cli.for_host_factory(owners.opt_in, owners.worker.sender, lifecycles=lifecycles)


def test_lifecycle_map_is_exclusive_and_stays_clear_of_the_rest_root(owners: _Owners) -> None:
    with pytest.raises(LaunchFailed, match="^grok-transport-config$"):
        owners.runner(lifecycle=owners.lifecycle(ACCOUNT))
    roots = owners.transport().work_roots
    assert roots == (owners.worker.cli_root, *(owners.root(account) / "state" for account in EVERYONE))
    inside_rest = _rooted(owners.lifecycle(C), owners.worker.rest_root / "c")
    with pytest.raises(LaunchFailed, match="^grok-transport-config$"):
        owners.runner(lifecycles={ACCOUNT: owners.lifecycle(ACCOUNT), C: inside_rest})


@pytest.mark.parametrize("cli_version", [SYNTHETIC_COMPATIBLE_CLI_VERSION, PINNED_CLI_VERSION])
def test_lifecycle_of_the_sending_account_controls_its_run_after_a_restart(owners: _Owners, cli_version: str) -> None:
    owners.cli_version = cli_version
    assert owners.runner().launch(owners.pool.lane) == Launched(AGENT, URL)
    [sent] = owners.worker.cli.invocations()
    assert sent["env"]["HOME"] == owners.home(B) and owners.bound_only_to_b()
    owners.save_attempt()

    owners.rank(ACCOUNT)
    record = _record_2_0_25(AGENT, "wf-1", "sess-1", "FINISHED")
    if cli_version == PINNED_CLI_VERSION:
        owners.control(B, {"help": _raw(STOP_HELP), "get": _raw(record), "list": _raw(record + "\n")})
    owners.remote_status = "completed"
    owners.forget_control_calls()
    assert owners.transport().observe(AGENT).cli_version == cli_version
    assert owners.runner().status(AGENT) == "ended"
    assert set(owners.control_calls()) == ({B} if cli_version == PINNED_CLI_VERSION else set())

    owners.can_stop(B)
    owners.forget_control_calls()
    owners.runner().stop(AGENT)
    assert owners.runner().describe(AGENT) == AgentInfo("worker-1", "grok-cli-1.4.0")
    calls = owners.control_calls()
    assert list(calls) == [B] and ["cloud", "stop", AGENT, "--format", "json"] in calls[B]
    assert owners.stop_confirmed() and owners.bound_only_to_b()
    assert owners.runner().launch(owners.pool.lane).adopted is True and owners.sends() == 1


def _move_state(owners: _Owners) -> None:
    (owners.root(B) / "state").rename(owners.root(ACCOUNT) / "state")


@pytest.mark.parametrize(("change", "adopts"), [
    pytest.param(
        lambda owners: owners.lifecycle(ACCOUNT).register_run(replace(BOUND_TO_B, account=ACCOUNT)), False,
        id="two-accounts",
    ),
    pytest.param(_move_state, False, id="state-of-another-account"),
    pytest.param(
        lambda owners: owners.lifecycle(B).register_run(replace(BOUND_TO_B, account=ACCOUNT)), False,
        id="changed-account",
    ),
    pytest.param(lambda owners: owners.save_attempt(ACCOUNT), True, id="attempt-of-another-account"),
])
def test_lifecycle_conflict_is_refused_without_a_second_send(
    owners: _Owners, change: Callable[[_Owners], None], adopts: bool
) -> None:
    owners.runner().launch(owners.pool.lane)
    owners.save_attempt()
    for account in EVERYONE:
        owners.can_stop(account)
    change(owners)
    owners.forget_control_calls()
    runner, transport = owners.runner(), owners.transport()
    unrecorded = () if adopts else (owners.runner(attempts=None).stop,)
    for act in (runner.status, runner.stop, runner.describe, transport.stop, *unrecorded):
        with pytest.raises(RunnerOutage, match="^grok-transport-invalid-binding$"):
            act(AGENT)
    assert transport.observe(AGENT).reason == "absent-binding" and transport.status(AGENT) == "running"
    assert transport.describe(AGENT).machine == "unknown" and owners.control_calls() == {}
    if adopts:
        assert runner.launch(owners.pool.lane).adopted is True
    else:
        with pytest.raises(RunnerOutage, match="^grok-transport-invalid-binding$") as info:
            runner.launch(owners.pool.lane)
        assert submission_uncertain(info.value)
    assert owners.sends() == 1


def test_lifecycle_removed_from_the_worker_leaves_its_run_unresolved(owners: _Owners) -> None:
    owners.runner().launch(owners.pool.lane)
    owners.accounts = (ACCOUNT, C)
    owners.forget_control_calls()
    runner = owners.runner()
    for act in (runner.status, runner.stop, runner.describe):
        with pytest.raises(RunnerOutage, match="^grok-transport-original-source-required$"):
            act(AGENT)
    with pytest.raises(RunnerOutage, match="^stop-unconfirmed: unbound-run$"):
        owners.transport().stop(AGENT)
    with pytest.raises(RunnerOutage, match="^grok-transport-stop-unconfigured$") as info:
        runner.launch(owners.pool.lane)
    assert submission_uncertain(info.value) and owners.control_calls() == {} and owners.sends() == 1

    owners.accounts = EVERYONE
    owners.can_stop(B)
    owners.runner().stop(AGENT)
    assert owners.stop_confirmed()


def test_lifecycle_state_lost_after_the_send_is_bound_again_from_the_receipt(owners: _Owners) -> None:
    owners.runner().launch(owners.pool.lane)
    owners.save_attempt()
    [state] = (owners.root(B) / "state").rglob("*.json")
    state.unlink()
    transport = owners.transport()
    assert transport.owns(AGENT) and transport.status(AGENT) == "running"
    with pytest.raises(RunnerOutage, match="^stop-unconfirmed: unbound-run$"):
        transport.stop(AGENT)
    owners.rank(ACCOUNT)
    assert owners.runner().launch(owners.pool.lane).adopted is True
    assert owners.bound_only_to_b() and owners.sends() == 1


def _swap_home(owners: _Owners) -> None:
    home = Path(owners.home(B))
    home.rename(home.with_name("moved"))
    home.mkdir()


@pytest.mark.parametrize(("change", "error"), [
    pytest.param(lambda owners: owners.attempts.update({AGENT: None}), "grok-transport-invalid-binding", id="missing"),
    pytest.param(
        lambda owners: owners.lifecycle(B).register_run(replace(BOUND_TO_B, run_id="bc-other")),
        "grok-transport-invalid-binding", id="changed-run",
    ),
    pytest.param(
        lambda owners: owners.lifecycle(B).register_run(replace(BOUND_TO_B, requested=RequestedProfile("grok-4.6"))),
        "grok-transport-invalid-binding", id="changed-model",
    ),
    pytest.param(
        lambda owners: owners.logins.update({B: _NOT_SIGNED_IN}), "stop-unconfirmed: auth-failed", id="signed-out",
    ),
    pytest.param(_swap_home, "grok-transport-invalid-binding", id="changed-profile"),
])
def test_lifecycle_stop_needs_the_unchanged_launch_record(
    owners: _Owners, change: Callable[[_Owners], None], error: str
) -> None:
    owners.runner().launch(owners.pool.lane)
    owners.save_attempt()
    owners.can_stop(B)
    transport = owners.transport()
    owners.forget_control_calls()
    change(owners)
    with pytest.raises((LaunchFailed, RunnerOutage), match=f"^{error}$"):
        transport.stop(AGENT)
    assert transport.status(AGENT) == "running" and owners.control_calls() == {}
    assert owners.states()[B].stop is None and owners.sends() == 1


def test_lifecycle_is_required_before_an_account_gets_new_work(owners: _Owners) -> None:
    owners.accounts = (C,)
    owners.rank(B, c=PAUSED)
    with pytest.raises(RunnerOutage, match="^grok-transport-stop-unconfigured$") as info:
        owners.runner().launch(owners.pool.lane)
    assert not submission_uncertain(info.value) and _cli_calls(owners.worker.cli) == (0, 0, 0)
    owners.rank(B)
    owners.runner().launch(owners.pool.lane)
    [sent] = owners.worker.cli.invocations()
    assert sent["env"]["HOME"] == owners.home(C) and list(owners.states()) == [C]


def test_lifecycle_of_the_planned_account_must_still_offer_the_stop_command(owners: _Owners) -> None:
    owners.control(B, {"help": _raw(CLAP_CLOUD_HELP)})
    with pytest.raises(RunnerOutage, match="^grok-transport-consumer-gate-refused$"):
        owners.runner().launch(owners.pool.lane)
    assert owners.sends() == 0 and list(owners.control_calls()) == [B]
    owners.rank(C)
    assert owners.runner().launch(owners.pool.lane).agent_id == AGENT and list(owners.states()) == [C]


def test_lifecycle_ping_needs_every_account_to_support_a_stop(owners: _Owners) -> None:
    owners.runner().ping()
    assert owners.control_calls() == {account: [["cloud", "--help"]] for account in EVERYONE}
    owners.control(C, {"help": _raw(CLAP_CLOUD_HELP)})
    with pytest.raises(RunnerOutage, match="^grok-transport-ping-refused: missing-remote-stop-command$"):
        owners.runner().ping()


def _launch(owners: _Owners) -> Launched | None:
    return owners.runner().launch(owners.pool.lane)


def _recover(owners: _Owners) -> Launched | None:
    return owners.runner().recover(owners.pool.lane)


def _reconcile(owners: _Owners) -> Launched | None:
    return owners.transport().reconcile(owners.pool.lane)


@pytest.mark.parametrize("sibling", [RANKED_FIRST, EXHAUSTED], ids=["eligible-sibling", "all-exhausted"])
@pytest.mark.parametrize(("act", "switch"), [
    pytest.param(_launch, "on", id="launch"), pytest.param(_recover, "on", id="recover"),
    pytest.param(_reconcile, "on", id="reconcile"), pytest.param(_launch, "off", id="launch-in-rollback"),
    pytest.param(_recover, "off", id="recover-in-rollback"),
])
def test_exhausted_owner_recovers_its_lost_reply_after_a_restart(
    owners: _Owners, act: Callable[[_Owners], Launched | None], switch: str, sibling: AccountState
) -> None:
    owners.lose_the_reply()
    owners.rank(ACCOUNT, a=sibling, b=EXHAUSTED, c=sibling)
    owners.worker.switch(switch)
    launched = act(owners)
    assert launched == Launched(AGENT, URL) and launched is not None and launched.adopted is True
    assert (owners.receipt()["state"], owners.receipt()["reconciled"]) == ("launched", True)
    assert owners.bound_only_to_b() and owners.sends() == 1
    assert {read["env"]["HOME"] for read in owners.worker.cli.reads()} == {owners.home(B)}

    owners.can_stop(B)
    owners.runner().stop(AGENT)
    assert owners.stop_confirmed()


@pytest.mark.parametrize("act", [_launch, _recover], ids=["launch", "recover"])
def test_exhausted_owner_recovers_at_the_spend_cutoff(
    owners: _Owners, act: Callable[[_Owners], Launched | None], monkeypatch: pytest.MonkeyPatch
) -> None:
    evidence = Evidence()
    candidates = tuple(
        replace(item, proof=_proof(account=item.account, spend_blocked_until=NOW + 601, max_billable_seconds=600))
        for item in owners.opt_in.candidates
    )
    for item in candidates:
        evidence.enroll(item, f"login-{item.account}")
    owners.opt_in = replace(owners.opt_in, candidates=candidates, evidence=evidence)
    owners.lose_the_reply()
    owners.now = NOW + 1
    monkeypatch.setattr(time, "time", lambda: owners.now)
    owners.rank(ACCOUNT, b=EXHAUSTED)
    assert act(owners) == Launched(AGENT, URL)
    assert owners.bound_only_to_b() and owners.sends() == 1


def test_exhausted_account_never_gets_a_new_send(owners: _Owners) -> None:
    owners.rank(B, a=EXHAUSTED, b=EXHAUSTED, c=EXHAUSTED)
    with pytest.raises(RunnerOutage, match="^grok-transport-exhausted$") as info:
        _launch(owners)
    assert not submission_uncertain(info.value)
    with pytest.raises(LaunchFailed, match="^grok-transport-exhausted$"):
        _reconcile(owners)
    assert _recover(owners) is None
    assert _cli_calls(owners.worker.cli) == (0, 0, 0) and _receipts(owners.worker.cli_root) == []


def _unbind(owners: _Owners) -> None:
    owners.opt_in = replace(owners.opt_in, evidence=Evidence())


@pytest.mark.parametrize("sibling", [RANKED_FIRST, EXHAUSTED], ids=["eligible-sibling", "all-exhausted"])
@pytest.mark.parametrize("change", [
    pytest.param(
        lambda owners: owners.worker.accounts.update({B: AccountState(limited=True, paused=True)}), id="paused",
    ),
    pytest.param(
        lambda owners: owners.worker.accounts.update({B: AccountState(limited=True, signed_in=False)}), id="signed-out",
    ),
    pytest.param(lambda owners: owners.logins.update({B: _NOT_SIGNED_IN}), id="cli-signed-out"),
    pytest.param(lambda owners: owners.logins.update({B: (1, b"")}), id="cli-login-unreadable"),
    pytest.param(_unbind, id="unbound"),
])
def test_exhausted_owner_without_a_verified_login_stays_unresolved(
    owners: _Owners, change: Callable[[_Owners], None], sibling: AccountState
) -> None:
    owners.lose_the_reply()
    owners.rank(ACCOUNT, a=sibling, b=EXHAUSTED, c=sibling)
    change(owners)
    for act in (_launch, _recover, _reconcile):
        with pytest.raises((LaunchFailed, RunnerOutage)) as info:
            act(owners)
        assert act is _reconcile or submission_uncertain(info.value)
    assert owners.receipt()["state"] == "submitting" and owners.states() == {}
    assert owners.sends() == 1 and owners.worker.cli.reads() == []


def test_exhausted_owner_with_two_logins_stays_unresolved(owners: _Owners) -> None:
    owners.lose_the_reply()
    owners.rank(ACCOUNT, b=EXHAUSTED)
    second = _candidate(owners.tmp_path / "second-login", B)
    evidence: Any = owners.opt_in.evidence
    evidence.enroll(second, "login-second")
    owners.opt_in = replace(owners.opt_in, candidates=(*owners.opt_in.candidates, second))
    for act in (_launch, _recover):
        with pytest.raises(RunnerOutage) as info:
            act(owners)
        assert submission_uncertain(info.value)
    assert owners.receipt()["state"] == "submitting" and owners.states() == {}
    assert owners.sends() == 1 and owners.worker.cli.reads() == []


@pytest.mark.parametrize(("listed", "code"), [
    ((), "grok-send-reconcile-not-listed"), ((AGENT, "bc-other"), "grok-send-reconcile-ambiguous"),
])
def test_exhausted_owner_keeps_an_unmatched_run_unresolved(
    owners: _Owners, listed: tuple[str, ...], code: str
) -> None:
    owners.lose_the_reply()
    owners.list_runs(*listed)
    owners.rank(ACCOUNT, b=EXHAUSTED)
    for act in (_launch, _recover):
        with pytest.raises(RunnerOutage, match=f"^{code}$") as info:
            act(owners)
        assert submission_uncertain(info.value)
    assert owners.receipt()["state"] == "submitting" and owners.states() == {} and owners.sends() == 1


def test_exhausted_owner_needs_a_login_reader_and_its_own_lifecycle(owners: _Owners) -> None:
    owners.lose_the_reply()
    unread = GrokCliTransport(
        owners.pool.qualified(*EVERYONE, b=EXHAUSTED), owners.worker.sender, clock=lambda: NOW,
        lifecycles={account: owners.lifecycle(account) for account in EVERYONE},
    )
    for act in (unread.launch, unread.reconcile):
        with pytest.raises(LaunchFailed):
            act(owners.pool.lane)
    owners.rank(ACCOUNT, b=EXHAUSTED)
    owners.accounts = (ACCOUNT, C)
    with pytest.raises(RunnerOutage, match="^grok-transport-exhausted$"):
        _launch(owners)
    with pytest.raises(RunnerOutage, match="^grok-transport-stop-unconfigured$"):
        _recover(owners)
    assert owners.receipt()["state"] == "submitting" and owners.sends() == 1 and owners.worker.cli.reads() == []


def _with_profile_of(owners: _Owners, account: str) -> dict[str, GrokCliLifecycle]:
    """B keeps its own run state but its commands run in ``account``'s directories."""
    lifecycles = {name: owners.lifecycle(name) for name in EVERYONE}
    other = lifecycles[account]._config
    lifecycles[B] = GrokCliLifecycle(replace(lifecycles[B]._config, home=other.home, extra_env=other.extra_env))
    return lifecycles


def _without_grok_home(owners: _Owners) -> dict[str, GrokCliLifecycle]:
    lifecycles = {name: owners.lifecycle(name) for name in EVERYONE}
    lifecycles[B] = GrokCliLifecycle(replace(lifecycles[B]._config, extra_env={}))
    return lifecycles


def _swapped_dirs(owners: _Owners) -> dict[str, GrokCliLifecycle]:
    _swap_home(owners)
    return {name: owners.lifecycle(name) for name in EVERYONE}


@pytest.mark.parametrize("recorded", [True, False], ids=["with-attempt", "without-attempt"])
@pytest.mark.parametrize("wire", [
    pytest.param(lambda owners: _with_profile_of(owners, ACCOUNT), id="sibling-profile"),
    pytest.param(_without_grok_home, id="no-grok-home"),
    pytest.param(_swapped_dirs, id="replaced-directory"),
])
def test_lifecycle_stop_runs_only_in_the_original_profile(
    owners: _Owners, wire: Callable[[_Owners], dict[str, GrokCliLifecycle]], recorded: bool
) -> None:
    owners.runner().launch(owners.pool.lane)
    if recorded:
        owners.save_attempt()
    owners.can_stop(B)
    owners.forget_control_calls()
    lifecycles = wire(owners)
    with pytest.raises((LaunchFailed, RunnerOutage), match="^grok-transport-invalid-binding$"):
        owners.runner(lifecycles=lifecycles).stop(AGENT)
    assert owners.control_calls() == {} and owners.states()[B].stop is None and owners.sends() == 1


def test_lifecycle_stop_without_an_attempt_uses_the_receipt_profile(owners: _Owners) -> None:
    owners.runner().launch(owners.pool.lane)
    owners.can_stop(B)
    owners.rank(ACCOUNT)
    owners.logins[B] = _NOT_SIGNED_IN
    owners.runner().stop(AGENT)
    assert owners.stop_confirmed() and owners.sends() == 1


def _another_receipt_profile(owners: _Owners) -> None:
    owners.save_attempt()
    owners.edit_receipt(lambda receipt: receipt["owner"].update(home=[1, 2]))


@pytest.mark.parametrize("change", [
    pytest.param(lambda owners: _enroll_b(owners, "new-login"), id="new-login"),
    pytest.param(lambda owners: (owners.save_attempt(), _enroll_b(owners, "new-login")), id="new-login-with-attempt"),
    pytest.param(_another_receipt_profile, id="receipt-and-attempt-disagree"),
])
def test_lifecycle_stop_refuses_a_replaced_login_or_a_conflicting_profile_record(
    owners: _Owners, change: Callable[[_Owners], object]
) -> None:
    owners.runner().launch(owners.pool.lane)
    owners.can_stop(B)
    owners.forget_control_calls()
    change(owners)
    with pytest.raises((LaunchFailed, RunnerOutage), match="^grok-transport-invalid-binding$"):
        owners.runner().stop(AGENT)
    assert owners.control_calls() == {}


def test_lifecycle_stop_without_any_profile_record_is_refused(owners: _Owners) -> None:
    owners.runner().launch(owners.pool.lane)
    owners.can_stop(B)
    owners.forget_control_calls()
    owners.edit_receipt(lambda receipt: receipt.pop("owner"))
    with pytest.raises(RunnerOutage, match="^grok-transport-invalid-binding$"):
        owners.runner().stop(AGENT)
    assert owners.control_calls() == {}


@pytest.mark.parametrize(("swap_after", "stops"), [(1, 0), (3, 0), (4, 1), (6, 1)])
def test_lifecycle_stop_is_unconfirmed_when_the_profile_changes_during_it(
    owners: _Owners, monkeypatch: pytest.MonkeyPatch, swap_after: int, stops: int
) -> None:
    """The stop runs help, get, list, stop, get and list, in that order."""
    owners.runner().launch(owners.pool.lane)
    owners.can_stop(B)
    runner, calls, real = owners.runner(), [], grok_cli_lifecycle._run_cli

    def run(config: Any, args: Any) -> Any:
        result = real(config, args)
        calls.append(list(args))
        if len(calls) == swap_after:
            _swap_home(owners)
        return result

    monkeypatch.setattr(grok_cli_lifecycle, "_run_cli", run)
    with pytest.raises(RunnerOutage, match="^stop-unconfirmed: changed-profile$"):
        runner.stop(AGENT)
    assert sum(call[:2] == ["cloud", "stop"] for call in calls) == stops
    assert owners.states()[B].stop is None


def test_lifecycle_in_another_profile_blocks_a_new_send(owners: _Owners) -> None:
    lifecycles = _with_profile_of(owners, ACCOUNT)
    with pytest.raises(RunnerOutage, match="^grok-transport-consumer-gate-refused$") as info:
        owners.runner(lifecycles=lifecycles).launch(owners.pool.lane)
    assert not submission_uncertain(info.value) and owners.sends() == 0 and owners.control_calls() == {}


def _change_attempt(owners: _Owners, **binding: Any) -> None:
    saved = owners.attempts[AGENT]
    owners.attempts[AGENT] = replace(saved, binding=replace(saved.binding, **binding))


def _change_requested(owners: _Owners) -> None:
    saved = owners.attempts[AGENT]
    profile = replace(saved.profile, requested_model="grok-4.6")
    owners.attempts[AGENT] = replace(
        saved, profile=profile, binding=replace(saved.binding, profile=profile),
        plan=replace(saved.plan, lane=replace(saved.plan.lane, model="grok-4.6")),
    )


@pytest.mark.parametrize("change", [
    pytest.param(lambda owners: _change_attempt(owners, bc_id="bc-other"), id="run-id"),
    pytest.param(lambda owners: _change_attempt(owners, bc_id="bc other"), id="unusable-run-id"),
    pytest.param(_change_requested, id="requested-model"),
])
def test_lifecycle_does_not_attribute_a_run_that_conflicts_with_its_attempt(
    owners: _Owners, change: Callable[[_Owners], None]
) -> None:
    owners.cli_version = PINNED_CLI_VERSION
    owners.runner().launch(owners.pool.lane)
    owners.save_attempt()
    owners.can_stop(B)
    owners.runner().stop(AGENT)
    assert owners.transport().owns(AGENT) and owners.runner().describe(AGENT).machine == "worker-1"

    change(owners)
    owners.forget_control_calls()
    runner, transport = owners.runner(), owners.transport()
    for act in (transport.owns, runner.describe, runner.status, runner.stop):
        with pytest.raises(RunnerOutage, match="^grok-transport-invalid-binding$"):
            act(AGENT)
    assert transport.describe(AGENT).machine == "unknown" and transport.observe(AGENT).reason == "absent-binding"
    assert owners.control_calls() == {} and owners.sends() == 1


def _enroll_b(owners: _Owners, login: str) -> None:
    [candidate] = [item for item in owners.opt_in.candidates if item.account == B]
    evidence: Any = owners.opt_in.evidence
    evidence.enroll(candidate, login)


def _new_profile_and_login(owners: _Owners) -> None:
    _swap_home(owners)
    _enroll_b(owners, "new-login")


def _new_profile_same_login(owners: _Owners) -> None:
    _swap_home(owners)
    _enroll_b(owners, f"login-{B}")


@pytest.mark.parametrize("state", [EXHAUSTED, RANKED_LAST], ids=["exhausted", "eligible"])
@pytest.mark.parametrize("change", [
    pytest.param(_new_profile_and_login, id="new-profile-and-login"),
    pytest.param(_new_profile_same_login, id="new-profile"),
    pytest.param(lambda owners: _enroll_b(owners, "new-login"), id="new-login"),
    pytest.param(lambda owners: owners.edit_receipt(lambda receipt: receipt.pop("owner")), id="unrecorded-owner"),
])
def test_exhausted_or_eligible_account_under_a_new_login_cannot_recover_the_old_send(
    owners: _Owners, change: Callable[[_Owners], None], state: AccountState
) -> None:
    owners.lose_the_reply()
    owners.rank(ACCOUNT, b=state)
    change(owners)
    for act in (_launch, _recover, _reconcile):
        with pytest.raises((LaunchFailed, RunnerOutage), match="^grok-send-receipt-binding-mismatch$") as info:
            act(owners)
        assert act is _reconcile or submission_uncertain(info.value)
    assert owners.receipt()["state"] == "submitting" and owners.states() == {}
    assert owners.sends() == 1 and owners.worker.cli.reads() == []


def test_exhausted_owner_whose_profile_changes_during_the_lookup_stays_unresolved(
    owners: _Owners, monkeypatch: pytest.MonkeyPatch
) -> None:
    owners.lose_the_reply()
    owners.rank(ACCOUNT, b=EXHAUSTED)
    real = grok_cli_send._verify_get_match

    def verify(*args: Any) -> Any:
        launched = real(*args)
        _swap_home(owners)
        return launched

    monkeypatch.setattr(grok_cli_send, "_verify_get_match", verify)
    with pytest.raises(RunnerOutage, match="^grok-send-receipt-binding-mismatch$") as info:
        _recover(owners)
    assert submission_uncertain(info.value) and owners.receipt()["state"] == "submitting" and owners.states() == {}


def _two_logins(owners: _Owners) -> None:
    """The profile now has a new login, and evidence of the original one is still listed."""
    logins: Any = owners.opt_in.evidence
    [original] = logins.logins[owners.key(B)]
    _enroll_b(owners, "new-login")
    logins.logins[owners.key(B)].append(original)


def _unreadable_logins(owners: _Owners) -> None:
    class Broken(Evidence):
        def login_for(self, profile: ProfileKey) -> Any:
            raise OSError("unreadable")

    owners.opt_in = replace(owners.opt_in, evidence=Broken())


def _bindings_of_b(owners: _Owners) -> tuple[dict[str, Any], str]:
    evidence: Any = owners.opt_in.evidence
    return evidence.bindings, evidence.logins[owners.key(B)][0].login


def _drop_account(owners: _Owners) -> None:
    bindings, login = _bindings_of_b(owners)
    bindings.pop(login, None)


def _reassign_account(owners: _Owners) -> None:
    bindings, login = _bindings_of_b(owners)
    bindings[login] = [replace(item, account=ACCOUNT) for item in bindings[login]]


def _two_accounts(owners: _Owners) -> None:
    bindings, login = _bindings_of_b(owners)
    bindings[login] = [*bindings[login], replace(bindings[login][0], account=ACCOUNT)]


def _unreadable_accounts(owners: _Owners) -> None:
    bindings, login = _bindings_of_b(owners)
    bindings[login] = [object()]


def _damage_receipt(edit: Callable[[dict[str, Any]], object]) -> Callable[[_Owners], None]:
    """Damage the receipt, then replace the login that it can no longer be compared with."""
    def change(owners: _Owners) -> None:
        owners.edit_receipt(edit)
        _enroll_b(owners, "new-login")
    return change


def _delete_receipt(owners: _Owners) -> None:
    [path] = _receipts(owners.worker.cli_root)
    path.unlink()


def _another_run(owners: _Owners) -> None:
    owners.lifecycle(B).register_run(replace(BOUND_TO_B, run_id="bc-other"))


_LOGIN_CHANGES = [
    pytest.param(lambda owners: _enroll_b(owners, "new-login"), id="new-login"),
    pytest.param(_two_logins, id="two-logins"),
    pytest.param(_unreadable_logins, id="unreadable-logins"),
    pytest.param(_unbind, id="unbound"),
]
_ACCOUNT_CHANGES = [
    pytest.param(_drop_account, id="account-removed"),
    pytest.param(_reassign_account, id="account-reassigned"),
    pytest.param(_two_accounts, id="two-accounts"),
    pytest.param(_unreadable_accounts, id="unreadable-accounts"),
]
_RECEIPT_CHANGES = [
    pytest.param(_damage_receipt(lambda receipt: receipt["owner"].pop("login_digest")), id="receipt-without-login"),
    pytest.param(_damage_receipt(lambda receipt: receipt.pop("owner")), id="receipt-without-owner"),
    pytest.param(_damage_receipt(lambda receipt: receipt.pop("url")), id="unreadable-receipt"),
    pytest.param(_delete_receipt, id="no-receipt"),
]


@pytest.mark.parametrize("recorded", [True, False], ids=["with-attempt", "without-attempt"])
@pytest.mark.parametrize("cli_version", [SYNTHETIC_COMPATIBLE_CLI_VERSION, PINNED_CLI_VERSION])
@pytest.mark.parametrize("change", [
    *_LOGIN_CHANGES, *_ACCOUNT_CHANGES, *_RECEIPT_CHANGES,
    pytest.param(_another_run, id="another-run"),
    pytest.param(
        lambda owners: owners.lifecycle(B).register_run(replace(BOUND_TO_B, requested=RequestedProfile("grok-4.6"))),
        id="another-model",
    ),
])
def test_lifecycle_refuses_every_operation_that_conflicts_with_the_send_receipt(
    owners: _Owners, change: Callable[[_Owners], None], cli_version: str, recorded: bool
) -> None:
    owners.cli_version = cli_version
    owners.runner().launch(owners.pool.lane)
    if recorded:
        owners.save_attempt()
    owners.can_stop(B)
    change(owners)
    owners.forget_control_calls()
    runner, transport = owners.runner(), owners.transport()
    for act in (transport.owns, runner.status, runner.describe, runner.stop, transport.stop):
        with pytest.raises((LaunchFailed, RunnerOutage), match="^grok-transport-invalid-binding$"):
            act(AGENT)
    assert transport.describe(AGENT).machine == "unknown" and transport.observe(AGENT).reason == "absent-binding"
    assert owners.control_calls() == {} and owners.states()[B].stop is None and owners.sends() == 1


def test_lifecycle_stop_never_targets_a_run_the_receipt_does_not_name(owners: _Owners) -> None:
    owners.runner().launch(owners.pool.lane)
    _another_run(owners)
    rows = [_item("bc-other", B, status) for status in ("running", "stopped")]
    owners.control(B, _stop_scenario(
        [{"get": _j(row), "list": _j(_page([row]))} for row in rows],
        stop=_j({"id": "bc-other", "account": B, "acknowledged": True}),
    ))
    owners.forget_control_calls()
    with pytest.raises(RunnerOutage, match="^grok-transport-invalid-binding$"):
        owners.runner().stop(AGENT)
    assert owners.control_calls() == {} and owners.states()[B].stop is None


@pytest.mark.parametrize("recorded", [True, False], ids=["with-attempt", "without-attempt"])
@pytest.mark.parametrize("wire", [
    pytest.param(lambda owners: _with_profile_of(owners, ACCOUNT), id="sibling-profile"),
    pytest.param(_without_grok_home, id="no-grok-home"),
    pytest.param(_swapped_dirs, id="replaced-directory"),
])
def test_lifecycle_in_another_profile_does_not_own_or_describe_the_run(
    owners: _Owners, wire: Callable[[_Owners], dict[str, GrokCliLifecycle]], recorded: bool
) -> None:
    owners.cli_version = PINNED_CLI_VERSION
    owners.runner().launch(owners.pool.lane)
    if recorded:
        owners.save_attempt()
    owners.can_stop(B)
    owners.runner().stop(AGENT)
    assert owners.transport().owns(AGENT) and owners.runner().describe(AGENT).machine == "worker-1"

    owners.forget_control_calls()
    runner = owners.runner(lifecycles=wire(owners))
    transport = runner._personal_cli
    assert transport is not None
    for act in (transport.owns, runner.describe, runner.status):
        with pytest.raises(RunnerOutage, match="^grok-transport-invalid-binding$"):
            act(AGENT)
    assert transport.describe(AGENT).machine == "unknown" and transport.observe(AGENT).reason == "absent-binding"
    assert owners.control_calls() == {}


@pytest.mark.parametrize("change", _RECEIPT_CHANGES)
def test_lifecycle_state_alone_does_not_own_or_describe_a_stopped_run(
    owners: _Owners, change: Callable[[_Owners], None]
) -> None:
    owners.cli_version = PINNED_CLI_VERSION
    owners.runner().launch(owners.pool.lane)
    owners.can_stop(B)
    owners.runner().stop(AGENT)
    assert owners.runner().describe(AGENT).machine == "worker-1"

    change(owners)
    for lifecycles in ({name: owners.lifecycle(name) for name in EVERYONE}, _with_profile_of(owners, ACCOUNT)):
        runner = owners.runner(lifecycles=lifecycles)
        transport = runner._personal_cli
        assert transport is not None
        for act in (transport.owns, runner.describe):
            with pytest.raises(RunnerOutage, match="^grok-transport-invalid-binding$"):
                act(AGENT)
        assert transport.describe(AGENT).machine == "unknown"


def test_lifecycle_controls_its_run_under_old_evidence_for_several_projects(owners: _Owners) -> None:
    owners.cli_version = PINNED_CLI_VERSION
    owners.runner().launch(owners.pool.lane)
    owners.save_attempt()
    bindings, login = _bindings_of_b(owners)
    bindings[login] = [*bindings[login], replace(bindings[login][0], scope_digest="another-project")]
    owners.now = NOW + 10**9
    record = _record_2_0_25(AGENT, "wf-1", "sess-1", "FINISHED")
    owners.control(B, {"help": _raw(STOP_HELP), "get": _raw(record), "list": _raw(record + "\n")})
    assert owners.runner().status(AGENT) == "ended"
    owners.can_stop(B)
    owners.runner().stop(AGENT)
    assert owners.stop_confirmed() and owners.runner().describe(AGENT).machine == "worker-1"


@pytest.mark.parametrize("change", [
    pytest.param(lambda owners: _enroll_b(owners, "new-login"), id="new-login"), *_ACCOUNT_CHANGES[:3],
])
@pytest.mark.parametrize(("change_after", "stops"), [(1, 0), (3, 0), (4, 1), (6, 1)])
def test_lifecycle_stop_is_unconfirmed_when_the_login_changes_during_it(
    owners: _Owners, monkeypatch: pytest.MonkeyPatch, change_after: int, stops: int,
    change: Callable[[_Owners], None],
) -> None:
    owners.runner().launch(owners.pool.lane)
    owners.can_stop(B)
    runner, calls, real = owners.runner(), [], grok_cli_lifecycle._run_cli

    def run(config: Any, args: Any) -> Any:
        result = real(config, args)
        calls.append(list(args))
        if len(calls) == change_after:
            change(owners)
        return result

    monkeypatch.setattr(grok_cli_lifecycle, "_run_cli", run)
    with pytest.raises(RunnerOutage, match="^stop-unconfirmed: changed-profile$"):
        runner.stop(AGENT)
    assert sum(call[:2] == ["cloud", "stop"] for call in calls) == stops
    assert owners.states()[B].stop is None


@pytest.mark.parametrize("change", [*_LOGIN_CHANGES[:2], *_ACCOUNT_CHANGES[:3], _RECEIPT_CHANGES[0]])
@pytest.mark.parametrize("change_after", [0, 1, 2], ids=["before", "after-get", "after-list"])
def test_lifecycle_poll_accepts_an_end_only_under_the_receipt_login(
    owners: _Owners, monkeypatch: pytest.MonkeyPatch, change: Callable[[_Owners], None], change_after: int
) -> None:
    owners.cli_version = PINNED_CLI_VERSION
    owners.runner().launch(owners.pool.lane)
    owners.save_attempt()
    record = _record_2_0_25(AGENT, "wf-1", "sess-1", "FINISHED")
    owners.control(B, {"help": _raw(STOP_HELP), "get": _raw(record), "list": _raw(record + "\n")})
    transport, calls, real = owners.transport(), [], grok_cli_lifecycle._run_cli
    assert transport.status(AGENT) == "ended"

    def run(config: Any, args: Any) -> Any:
        result = real(config, args)
        calls.append(list(args))
        if len(calls) == change_after:
            change(owners)
        return result

    monkeypatch.setattr(grok_cli_lifecycle, "_run_cli", run)
    if change_after == 0:
        change(owners)
    assert transport.observe(AGENT).reason == "absent-binding"
    assert (len(calls) == 0) == (change_after == 0)
    assert transport.status(AGENT) == "running"


def test_lifecycle_synthetic_poll_refuses_a_login_that_changes_during_the_read(owners: _Owners) -> None:
    owners.runner().launch(owners.pool.lane)
    owners.save_attempt()
    owners.remote_status = "completed"
    assert owners.runner().status(AGENT) == "ended"

    def read(key: ProfileKey, binding: SyntheticRunBinding) -> Any:
        _enroll_b(owners, "new-login")
        return owners.read_synthetic(key, binding)

    assert owners.runner(read_synthetic=read).status(AGENT) == "running"


def _change_on_status_read(owners: _Owners, nth: int, change: Callable[[_Owners], object]) -> Callable[..., Any]:
    reads = []

    def read_status(key: ProfileKey) -> tuple[int, bytes]:
        if key == owners.key(B):
            reads.append(key)
            if len(reads) == nth:
                change(owners)
        return owners.read_status(key)

    return read_status


@pytest.mark.parametrize(("act", "nth"), [
    *(("launch", nth) for nth in (1, 2, 3, 4)), *((act, nth) for act in ("recover", "reconcile") for nth in (1, 2, 3)),
])
@pytest.mark.parametrize(("change_login", "code"), [
    pytest.param(lambda owners: _enroll_b(owners, "new-login"), "send-receipt-binding-mismatch", id="new-login"),
    pytest.param(_drop_account, "(send-receipt-binding-mismatch|transport-changed-sign-in)", id="account-removed"),
    pytest.param(_reassign_account, "(send-receipt-binding-mismatch|transport-swapped-profile)", id="reassigned"),
    pytest.param(_two_accounts, "(send-receipt-binding-mismatch|transport-ambiguous-alias)", id="two-accounts"),
])
def test_exhausted_owner_whose_login_changes_during_verification_stays_unresolved(
    owners: _Owners, act: str, nth: int, change_login: Callable[[_Owners], None], code: str
) -> None:
    owners.lose_the_reply()
    owners.rank(ACCOUNT, b=EXHAUSTED)
    changed = []

    def change(_owners: _Owners) -> None:
        changed.append(len(owners.worker.cli.reads()))
        change_login(owners)

    runner = owners.runner(read_status=_change_on_status_read(owners, nth, change))
    target: Any = runner._personal_cli if act == "reconcile" else runner
    with pytest.raises((LaunchFailed, RunnerOutage), match=f"^grok-{code}$"):
        getattr(target, act)(owners.pool.lane)
    assert len(changed) == 1 and owners.receipt()["state"] == "submitting" and owners.states() == {}
    assert owners.sends() == 1 and (changed != [0] or owners.worker.cli.reads() == [])


@pytest.mark.parametrize(("act", "state"), [
    pytest.param(_launch, EXHAUSTED, id="launch-exhausted"), pytest.param(_recover, RANKED_LAST, id="recover-eligible"),
    pytest.param(_reconcile, EXHAUSTED, id="reconcile-exhausted"),
])
@pytest.mark.parametrize("step", ["_list_matching_runs", "_verify_get_match"])
@pytest.mark.parametrize("change", [
    pytest.param(lambda owners: _enroll_b(owners, "new-login"), id="new-login"),
    pytest.param(_two_logins, id="two-logins"),
    pytest.param(lambda owners: owners.opt_in.evidence.logins.clear(), id="unbound"),
    pytest.param(_drop_account, id="account-removed"),
    pytest.param(lambda owners: owners.logins.update({B: _NOT_SIGNED_IN}), id="cli-signed-out"),
    pytest.param(
        lambda owners: owners.worker.accounts.update({B: AccountState(limited=True, paused=True)}), id="paused",
    ),
])
def test_exhausted_or_eligible_owner_that_changes_during_the_lookup_stays_unresolved(
    owners: _Owners, monkeypatch: pytest.MonkeyPatch, change: Callable[[_Owners], object], step: str,
    act: Callable[[_Owners], Launched | None], state: AccountState,
) -> None:
    owners.lose_the_reply()
    owners.rank(ACCOUNT, b=state)
    real, done = getattr(grok_cli_send, step), []

    def run(*args: Any) -> Any:
        result = real(*args)
        done.append(step)
        change(owners)
        return result

    monkeypatch.setattr(grok_cli_send, step, run)
    with pytest.raises((LaunchFailed, RunnerOutage)):
        act(owners)
    assert done and owners.receipt()["state"] == "submitting" and owners.states() == {} and owners.sends() == 1


def test_lifecycle_stop_does_not_follow_a_run_replaced_as_the_stop_begins(
    owners: _Owners, monkeypatch: pytest.MonkeyPatch
) -> None:
    owners.runner().launch(owners.pool.lane)
    owners.can_stop(B)
    owners.forget_control_calls()
    real = GrokCliLifecycle.stop_run

    def stop_run(self: GrokCliLifecycle, *args: Any, **kwargs: Any) -> Any:
        _another_run(owners)
        return real(self, *args, **kwargs)

    monkeypatch.setattr(GrokCliLifecycle, "stop_run", stop_run)
    with pytest.raises(RunnerOutage, match="^stop-unconfirmed: unbound-run$"):
        owners.runner().stop(AGENT)
    assert owners.control_calls() == {B: [["cloud", "--help"]]}


@pytest.mark.parametrize("conflict", [
    {"account": C}, {"model": "grok-4.6"}, {"model_params": "unreadable"}, {"owner": {}},
])
def test_lifecycle_refuses_a_run_that_two_send_receipts_claim(owners: _Owners, conflict: dict[str, Any]) -> None:
    owners.runner().launch(owners.pool.lane)
    owners.can_stop(B)
    [path] = _receipts(owners.worker.cli_root)
    second = json.loads(path.read_bytes())
    path.with_name(f"{'0' * 24}.json").write_text(json.dumps(second))
    path.with_name(f"{'0' * 24}.json").chmod(0o600)
    assert owners.transport().owns(AGENT)

    (second if "owner" in conflict else second["binding"]).update(conflict)
    path.with_name(f"{'0' * 24}.json").write_text(json.dumps(second))
    owners.forget_control_calls()
    transport = owners.transport()
    for act in (transport.owns, transport.stop):
        with pytest.raises(RunnerOutage, match="^grok-transport-invalid-binding$"):
            act(AGENT)
    assert owners.control_calls() == {}


def test_lifecycle_without_saved_state_does_not_own_a_run_from_another_profile(owners: _Owners) -> None:
    owners.runner().launch(owners.pool.lane)
    owners.save_attempt()
    [state] = (owners.root(B) / "state").rglob("*.json")
    state.unlink()
    assert owners.transport().owns(AGENT)
    transport = owners.runner(lifecycles=_with_profile_of(owners, ACCOUNT))._personal_cli
    assert transport is not None
    with pytest.raises(RunnerOutage, match="^grok-transport-invalid-binding$"):
        transport.owns(AGENT)


PAIR = (B, ACCOUNT)


class _PairWorker:
    def __init__(self, owners: _Owners, host: _TrustedHost) -> None:
        self.owners, self.host, self.lane = owners, host, owners.pool.lane
        self.candidates = {item.account: item for item in owners.opt_in.candidates}
        owners.accounts = PAIR
        self.offer(*PAIR)
        self.declare()

    def offer(self, *accounts: str) -> None:
        """Equal live load leaves the first offered account preferred."""
        self.opt_in = replace(
            self.owners.pool.qualified(*accounts), candidates=tuple(self.candidates[name] for name in accounts)
        )

    def change(self, **fields: Any) -> None:
        self.opt_in = replace(self.opt_in, **fields)

    def declare(self, *paused: str, signed_out: tuple[str, ...] = (), known: tuple[str, ...] = PAIR) -> None:
        device = Device("pc", 4, {"cursor": "cursor-bot"}, accounts={"cursor": "builder-login"}, home="/nonexistent")
        self.host.machines = MachinesConfig(devices=(device,), orch_host="pc", accounts=(
            Account("builder-login", "cursor"),
            *(Account(name, "cursor", paused=name in paused,
                      signed_in_on=frozenset() if name in signed_out else frozenset({"pc"})) for name in known),
        ))

    def exhaust(self, account: str) -> None:
        job = self.host.queue.enqueue(JobRequest("acme/app", "9", "build", "cursor", "go-9", 60), dedupe_key="b:9").id
        with self.host.queue.connect() as connection:
            lane_limit.record(
                connection, job_id=job, harness="cursor", bot="cursor-bot", account=account,
                limit=lane_limit.UsageLimit(int(NOW) + 600), now=NOW,
            )

    def restart(self) -> CursorCloudRunner:
        source = self.owners.worker.source(self.opt_in, **self.owners.source_fields())
        return self.host._started(lambda: qa_command.run_trusted_qa_worker(self.host.argv, personal_cli=source))

    def sent_by(self, lane: Lane | None = None) -> str:
        """Launch on a restarted worker and return the one account that the send, receipt and run state name."""
        lane, before = lane or self.lane, self.owners.sends()
        reply = {"id": f"bc-{lane.lane_id}", "url": URL}
        self.owners.worker.cli.configure({"help": _LIVE_HELP, "stdout": json.dumps(reply)})
        launched = self.restart().launch(lane)
        assert launched == Launched(reply["id"], URL) and launched.adopted is False
        assert self.restart().launch(lane).adopted is True
        [sent] = self.owners.worker.cli.invocations()[before:]
        [account] = [name for name in PAIR if self.owners.home(name) == sent["env"]["HOME"]]
        bindings = [json.loads(path.read_bytes())["binding"] for path in _receipts(self.owners.worker.cli_root)]
        assert [item["account"] for item in bindings if item["lane_id"] == lane.lane_id] == [account]
        assert [name for name in PAIR if self.owners.lifecycle(name).load_state(reply["id"])] == [account]
        return account

    def refuses(self, code: str, lane: Lane | None = None) -> str:
        """Expect a refusal before any CLI call or receipt, and return its traceback and transport status."""
        def effects() -> tuple[object, ...]:
            return _cli_calls(self.owners.worker.cli), _receipts(self.owners.worker.cli_root)

        runner, before = self.restart(), effects()
        with pytest.raises(RunnerOutage, match=f"^grok-transport-{code}$") as info:
            runner.launch(lane or self.lane)
        assert not submission_uncertain(info.value) and effects() == before
        return "".join(traceback.format_exception(info.value)) + repr(runner.transport_status(lane or self.lane))


@pytest.fixture
def duo(owners: _Owners, host: _TrustedHost) -> _PairWorker:
    return _PairWorker(owners, host)


@pytest.mark.parametrize(("first", "other"), [PAIR, PAIR[::-1]])
def test_pair_worker_sends_a_fresh_lane_on_either_subscription(duo: _PairWorker, first: str, other: str) -> None:
    duo.offer(first, other)
    assert duo.sent_by() == first
    duo.declare(first)
    assert duo.sent_by(replace(duo.lane, lane_id="lane-next")) == other


def _unbind_second_project(duo: _PairWorker) -> None:
    bindings, login = _bindings_of_b(duo.owners)
    bindings[login] = [item for item in bindings[login] if item.scope_digest != _digest(
        duo.candidates[B].proof, repo=REPO_2
    )]


@pytest.mark.parametrize(("b_has_bundle", "unqualify", "code"), [
    pytest.param(False, lambda duo: None, "scope-mismatch", id="no-project-proof"),
    pytest.param(True, _unbind_second_project, "proof-mismatch", id="login-not-bound-to-project"),
])
def test_pair_login_eligible_for_one_project_is_not_used_for_another(
    duo: _PairWorker, second: Any, git_fixture: CheckoutSpec, b_has_bundle: bool,
    unqualify: Callable[[_PairWorker], None], code: str,
) -> None:
    lane, head, _ = second
    bundles = duo.owners.pool.bundles
    duo.change(
        checkout=None, checkouts={REPO_1: git_fixture, REPO_2: head},
        proof_bundles=(bundles[B], bundles[ACCOUNT], _bundle(ACCOUNT, head), *([_bundle(B, head)] * b_has_bundle)),
    )
    unqualify(duo)
    assert duo.sent_by() == B
    assert duo.sent_by(lane) == ACCOUNT

    duo.change(candidates=(duo.candidates[B],))
    duo.refuses(code, replace(lane, lane_id="lane-second-next"))
    assert duo.sent_by(replace(duo.lane, lane_id="lane-next")) == B


def _rebill(duo: _PairWorker, account: str, **changes: Any) -> None:
    bundles = duo.owners.pool.bundles
    [other] = [name for name in PAIR if name != account]
    duo.change(proof_bundles=(_replace_slot(bundles[account], "billing", **changes), bundles[other]))


def _allow_paid_credits(duo: _PairWorker, account: str) -> None:
    _replace_proof(duo, account, paid_credits_blocked=False)


def _replace_proof(duo: _PairWorker, account: str, **fields: Any) -> None:
    candidate = replace(duo.candidates[account], proof=_proof(account=account, **fields))
    evidence: Any = duo.opt_in.evidence
    evidence.enroll(candidate, f"login-{account}")
    duo.candidates[account] = candidate
    duo.change(candidates=tuple(duo.candidates[item.account] for item in duo.opt_in.candidates))


def _forget_login(duo: _PairWorker, account: str) -> None:
    evidence: Any = duo.opt_in.evidence
    del evidence.logins[duo.owners.key(account)]


@pytest.mark.parametrize("account", PAIR)
@pytest.mark.parametrize(("disqualify", "code"), [
    pytest.param(lambda duo, name: duo.declare(name), "paused", id="held"),
    pytest.param(lambda duo, name: duo.declare(known=tuple({*PAIR} - {name})), "paused", id="undeclared"),
    pytest.param(lambda duo, name: duo.declare(signed_out=(name,)), "signed-out", id="signed-out"),
    pytest.param(lambda duo, name: duo.exhaust(name), "exhausted", id="exhausted"),
    pytest.param(lambda duo, name: _rebill(duo, name, new_charges=1), "billing-not-settled-zero", id="billed"),
    pytest.param(lambda duo, name: _rebill(duo, name, recorded_at=NOW - 101), "stale-proof", id="stale-proof"),
    pytest.param(_allow_paid_credits, "spend-unprotected", id="paid-credits"),
    pytest.param(_forget_login, "unbound", id="unverified-login"),
])
def test_pair_never_picks_a_held_or_unqualified_subscription(
    duo: _PairWorker, disqualify: Callable[[_PairWorker, str], None], code: str, account: str
) -> None:
    [sibling] = [name for name in PAIR if name != account]
    duo.offer(account, sibling)
    disqualify(duo, account)
    both = duo.opt_in
    duo.change(candidates=(duo.candidates[account],))
    duo.refuses(code)
    duo.opt_in = both
    assert duo.sent_by() == sibling


@pytest.mark.parametrize(("change", "next_sender"), [
    pytest.param(lambda duo: _enroll_b(duo.owners, "new-login"), B, id="new-login"),
    pytest.param(lambda duo: _two_logins(duo.owners), ACCOUNT, id="two-logins"),
    pytest.param(lambda duo: _drop_account(duo.owners), ACCOUNT, id="account-removed"),
    pytest.param(lambda duo: _swap_home(duo.owners), ACCOUNT, id="new-profile"),
    pytest.param(lambda duo: duo.owners.logins.update({B: _NOT_SIGNED_IN}), ACCOUNT, id="cli-signed-out"),
    pytest.param(lambda duo: None, None, id="unchanged"),
])
def test_pair_rechecks_the_binding_before_send_without_moving_to_the_sibling(
    duo: _PairWorker, change: Callable[[_PairWorker], None], next_sender: str | None
) -> None:
    runner = duo.restart()
    launched = _hold(duo.owners.worker, lambda: runner.launch(duo.lane), lambda: change(duo))
    if next_sender is None:
        assert launched.result().adopted is False and duo.owners.receipt()["binding"]["account"] == B
        return
    with pytest.raises(RunnerOutage, match="^grok-transport-plan-drift$") as info:
        launched.result()
    assert not submission_uncertain(info.value)
    assert duo.owners.sends() == 0 and _receipts(duo.owners.worker.cli_root) == [] and duo.owners.states() == {}
    assert duo.sent_by() == next_sender


@pytest.mark.parametrize(("gate", "remove", "code"), _REMOVALS, ids=[gate for gate, _, _ in _REMOVALS])
def test_pair_keeps_every_single_account_requirement(duo: _PairWorker, gate: str, remove: Any, code: str) -> None:
    bundles, own_proof = duo.owners.pool.bundles, code == "missing-proof"
    duo.change(proof_bundle=bundles[B], proof_bundles=(), candidates=(duo.candidates[B],))
    lane, opt_in = remove(duo.lane, duo.opt_in)
    duo.opt_in = opt_in
    duo.refuses(code, lane)
    duo.change(proof_bundles=(bundles[ACCOUNT],), candidates=tuple(duo.candidates[name] for name in PAIR))
    if own_proof:
        assert duo.sent_by(lane) == ACCOUNT
    else:
        duo.refuses(code, lane)


IDENTITY = ("private-7584@example.test", "user_private7584")


def _whoami(status: object, active: object, code: int = 0) -> tuple[int, bytes]:
    fields = {"status": status, "isAuthenticated": active, "account": B, "email": IDENTITY[0], "userId": IDENTITY[1]}
    return code, json.dumps({key: value for key, value in fields.items() if value is not None}).encode()


def _assert_private(duo: _PairWorker, printed: str) -> None:
    saved = {path: path.read_bytes() for path in duo.owners.tmp_path.rglob("*") if path.is_file()}
    assert {duo.host.db, *_receipts(duo.owners.worker.cli_root)} <= saved.keys()
    for marker in IDENTITY:
        assert marker not in printed
        assert [path for path, data in saved.items() if marker.encode() in data] == []


@pytest.mark.parametrize(("reply", "code"), [
    pytest.param(_whoami("unauthenticated", False), "signed-out", id="exit-0-unauthenticated"),
    pytest.param(None, "missing-state", id="missing-reply"),
    pytest.param((0, b""), "missing-state", id="missing-output"),
    pytest.param(_whoami(None, None), "missing-state", id="missing-both-fields"),
    pytest.param(_whoami(None, True), "missing-state", id="missing-status"),
    pytest.param(_whoami("authenticated", None), "missing-state", id="missing-flag"),
    pytest.param((0, " ".join(IDENTITY).encode()), "missing-state", id="malformed-text"),
    pytest.param((0, _whoami("authenticated", True)[1][:-1]), "missing-state", id="malformed-truncated"),
    pytest.param((0, b"[" + _whoami("authenticated", True)[1] + b"]"), "missing-state", id="malformed-list"),
    pytest.param((0, _whoami("authenticated", True)[1] + b"\xff"), "missing-state", id="malformed-encoding"),
    pytest.param(_whoami("authenticated", "true"), "missing-state", id="malformed-flag"),
    pytest.param(_whoami("authenticated", False), "missing-state", id="contradictory-flag"),
    pytest.param(_whoami("unauthenticated", True), "missing-state", id="contradictory-status"),
    pytest.param(_whoami("authenticated", True, code=1), "missing-state", id="contradictory-exit"),
    pytest.param(
        (0, _whoami("authenticated", False)[1][:-1] + b', "isAuthenticated": true}'), "missing-state",
        id="contradictory-repeated-flag",
    ),
])
def test_auth_matrix_excludes_only_the_unverified_login_and_keeps_it_private(
    duo: _PairWorker, reply: Any, code: str, capfd: pytest.CaptureFixture[str], caplog: pytest.LogCaptureFixture
) -> None:
    duo.owners.logins[B] = reply
    duo.change(candidates=(duo.candidates[B],))
    printed = duo.refuses(code)
    duo.offer(*PAIR)
    assert duo.sent_by() == ACCOUNT
    duo.owners.logins[B] = _SIGNED_IN
    assert duo.sent_by(replace(duo.lane, lane_id="lane-next")) == B
    _assert_private(duo, printed + "".join(capfd.readouterr()) + caplog.text)


@pytest.mark.parametrize(("change", "code", "pair_code"), [
    pytest.param(lambda duo: _forget_login(duo, B), "unbound", None, id="identity-unverified"),
    pytest.param(lambda duo: _drop_account(duo.owners), "changed-sign-in", None, id="identity-without-account"),
    pytest.param(
        lambda duo: _reassign_account(duo.owners), "swapped-profile", "no-eligible-candidate",
        id="identity-of-the-sibling",
    ),
    pytest.param(lambda duo: _allow_paid_credits(duo, B), "spend-unprotected", None, id="spend-unprotected"),
    pytest.param(
        lambda duo: duo.change(proof_bundles=(duo.owners.pool.bundles[ACCOUNT],)), "scope-mismatch", None,
        id="no-launch-proof",
    ),
    pytest.param(lambda duo: duo.declare(B), "paused", None, id="held-by-the-host"),
    pytest.param(
        lambda duo: duo.owners.worker.switch("off"), "opt-in-disabled", "opt-in-disabled", id="launches-off",
    ),
])
def test_auth_matrix_positive_flag_alone_grants_nothing(
    duo: _PairWorker, change: Callable[[_PairWorker], None], code: str, pair_code: str | None,
    capfd: pytest.CaptureFixture[str],
) -> None:
    duo.owners.logins = dict.fromkeys(EVERYONE, _whoami("authenticated", True))
    change(duo)
    both = duo.opt_in
    duo.change(candidates=(duo.candidates[B],))
    printed = duo.refuses(code)
    duo.opt_in = both
    if pair_code is None:
        assert duo.sent_by() == ACCOUNT
    else:
        printed += duo.refuses(pair_code)
    _assert_private(duo, printed + "".join(capfd.readouterr()))


FRESH = "lane-next"
UNRESOLVED = ("gap", "launch-unresolved:RunnerOutage", None)


class _PairQueue(_QueuedLane):
    def __init__(self, tmp_path: Path, duo: _PairWorker, runners: tuple[str, ...] = ("cursor-cloud",)) -> None:
        self.duo, self.owners = duo, duo.owners
        super().__init__(tmp_path, duo.owners.worker, duo.lane, duo.opt_in, runners)

    def restart(self, runner: CursorCloudRunner | None = None) -> None:
        super().restart(runner or self.duo.restart())

    def _follow(self) -> None:
        [(lane_id,)] = self.lab.run.rows("SELECT lane_id FROM qa_lanes")
        self.duo.lane = self.owners.pool.lane = replace(self.lane, lane_id=lane_id)
        assert self.owners.sends() == 1 and self.owners.receipt()["binding"]["account"] == B

    def send(self) -> None:
        self.lab.tick()
        self._follow()
        self.owners.save_attempt()
        assert self.row() == ("running", None, AGENT) and self.owners.bound_only_to_b()

    def lose_the_reply(self) -> None:
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(grok_cli_send, "_commit_receipt", _kill)
            self.crash()
        self._follow()
        assert self.owners.receipt()["state"] == "submitting" and self.row() == ("launching", None, None)
        self.owners.list_runs(AGENT)

    def tick_after_restart(self) -> None:
        self.owners.forget_control_calls()
        self.restart()
        self.lab.tick()

    def report(self) -> None:
        self.lab.silent.clear()
        self.lab.tick()
        assert self.row() == ("reported", None, AGENT)
        [(result,)] = self.lab.run.rows("SELECT result FROM qa_lanes")
        reported, sent = json.loads(result), self.owners.receipt()["binding"]
        assert (reported["commit"], reported["base_commit"]) == (sent["head"], sent["trusted_base"])


@pytest.fixture
def relay(tmp_path: Path, duo: _PairWorker) -> _PairQueue:
    (tmp_path / "lab").mkdir()
    return _PairQueue(tmp_path, duo)


def _finishes_only_on_b_after(relay: _PairQueue, cli_version: str, change: Callable[[], None]) -> None:
    owners = relay.owners
    owners.cli_version = cli_version
    relay.send()
    change()
    record = _record_2_0_25(AGENT, "wf-1", "sess-1", "RUNNING")
    if cli_version == PINNED_CLI_VERSION:
        owners.control(B, {"help": _raw(STOP_HELP), "get": _raw(record), "list": _raw(record + "\n")})
    relay.tick_after_restart()
    assert relay.row() == ("running", None, AGENT) and owners.states()[B].stop is None
    assert set(owners.control_calls()) == ({B} if cli_version == PINNED_CLI_VERSION else set())

    owners.can_stop(B)
    owners.forget_control_calls()
    relay.report()
    calls = owners.control_calls()
    assert list(calls) == [B] and calls[B].count(["cloud", "stop", AGENT, "--format", "json"]) == 1
    assert owners.stop_confirmed() and owners.bound_only_to_b() and owners.sends() == 1


@pytest.mark.parametrize("cli_version", [SYNTHETIC_COMPATIBLE_CLI_VERSION, PINNED_CLI_VERSION])
def test_restart_polls_collects_and_stops_on_the_original_login_after_a_new_ranking(
    relay: _PairQueue, cli_version: str
) -> None:
    _finishes_only_on_b_after(relay, cli_version, lambda: relay.duo.offer(ACCOUNT, B))
    assert relay.duo.sent_by(replace(relay.duo.lane, lane_id=FRESH)) == ACCOUNT


@pytest.mark.parametrize(("acknowledged", "statuses", "state"), [
    pytest.param(True, ("running", "stopped"), "cancelled", id="acknowledged-and-ended"),
    pytest.param(False, ("running", "stopped"), "cancelled", id="ended-without-acknowledgement"),
    pytest.param(True, ("running",) * 5, "running", id="acknowledged-still-running"),
])
def test_restart_confirms_a_stop_by_the_run_outcome_not_the_acknowledgement(
    relay: _PairQueue, acknowledged: bool, statuses: tuple[str, ...], state: str
) -> None:
    owners = relay.owners
    relay.send()
    relay.duo.offer(ACCOUNT, B)
    relay.cancel_run()
    owners.can_stop(B, statuses, acknowledged=acknowledged)
    relay.tick_after_restart()
    stop = owners.states()[B].stop
    assert stop is not None and (stop.acknowledged, stop.confirmed) == (acknowledged, state == "cancelled")
    assert relay.row() == (state, None, AGENT) and list(owners.control_calls()) == [B]

    owners.can_stop(B)
    relay.tick_after_restart()
    assert relay.row() == ("cancelled", None, AGENT) and owners.stop_confirmed() and owners.sends() == 1


def test_restart_confirms_an_outcome_without_any_stop(relay: _PairQueue) -> None:
    owners = relay.owners
    relay.send()
    relay.duo.offer(ACCOUNT, B)
    owners.remote_status = "completed"
    owners.can_stop(B, ("stopped",))
    relay.tick_after_restart()
    stop = owners.states()[B].stop
    assert stop is not None and (stop.status, stop.acknowledged, stop.stop_invoked) == ("already-ended", False, False)
    assert relay.row() == ("gap", "ended-without-result", AGENT) and owners.sends() == 1


def _keeps_the_first_send(launch: Callable[[Lane], Launched], lane: Lane) -> bool:
    try:
        return launch(lane).adopted is True
    except RunnerOutage as exc:
        return submission_uncertain(exc)


def _claim_twice(duo: _PairWorker) -> None:
    [path] = _receipts(duo.owners.worker.cli_root)
    second = json.loads(path.read_bytes())
    second["binding"]["account"] = ACCOUNT
    copy = path.with_name(f"{'0' * 24}.json")
    copy.write_text(json.dumps(second))
    copy.chmod(0o600)


@pytest.mark.parametrize("change", [
    pytest.param(lambda duo: _forget_login(duo, B), id="missing-login"),
    pytest.param(lambda duo: duo.owners.logins.update({B: _NOT_SIGNED_IN}), id="signed-out"),
    pytest.param(lambda duo: _enroll_b(duo.owners, "new-login"), id="new-login"),
    pytest.param(lambda duo: _reassign_account(duo.owners), id="reassigned-login"),
    pytest.param(lambda duo: _swap_home(duo.owners), id="new-profile"),
    pytest.param(_claim_twice, id="two-receipts"),
    pytest.param(
        lambda duo: duo.owners.lifecycle(ACCOUNT).register_run(replace(BOUND_TO_B, account=ACCOUNT)), id="two-owners",
    ),
])
def test_restart_with_a_changed_binding_never_resends_or_controls_the_run(
    relay: _PairQueue, change: Callable[[_PairWorker], None]
) -> None:
    owners = relay.owners
    relay.send()
    for account in PAIR:
        owners.can_stop(account)
    owners.remote_status = "completed"
    relay.duo.offer(ACCOUNT, B)
    change(relay.duo)
    relay.tick_after_restart()
    assert relay.row() == ("running", None, AGENT)
    relay.cancel_run()
    relay.lab.tick()
    assert relay.row() == ("running", None, AGENT) and _keeps_the_first_send(relay.duo.restart().launch, relay.duo.lane)
    assert owners.control_calls() == {} and owners.states()[B].stop is None and owners.sends() == 1


@pytest.mark.parametrize(("listed", "row"), [
    ((AGENT,), ("running", None, AGENT)), ((), UNRESOLVED), ((AGENT, "bc-other"), UNRESOLVED),
], ids=["one-match", "no-match", "two-matches"])
def test_restart_after_an_uncertain_send_only_looks_it_up_on_the_original_login(
    relay: _PairQueue, listed: tuple[str, ...], row: tuple[object, ...]
) -> None:
    owners, duo = relay.owners, relay.duo
    relay.lose_the_reply()
    owners.list_runs(*listed)
    duo.offer(ACCOUNT, B)
    relay.tick_after_restart()
    assert relay.row() == row and _keeps_the_first_send(duo.restart().launch, duo.lane) and owners.sends() == 1
    assert {read["env"]["HOME"] for read in owners.worker.cli.reads()} == {owners.home(B)}
    assert list(owners.states()) == ([B] if row != UNRESOLVED else [])


def test_restart_during_a_send_cannot_send_the_same_lane_from_the_sibling(duo: _PairWorker) -> None:
    first = duo.restart()
    duo.offer(ACCOUNT, B)
    second = duo.restart()
    with ThreadPoolExecutor(max_workers=1) as pool:
        late: list[Any] = []
        launched = _hold(
            duo.owners.worker, lambda: first.launch(duo.lane),
            lambda: late.append(pool.submit(_keeps_the_first_send, second.launch, duo.lane)),
        )
        assert late[0].result() is True
    assert launched.result().adopted is False and duo.owners.sends() == 1
    assert duo.owners.receipt()["binding"]["account"] == B and list(duo.owners.states()) == [B]
    assert duo.restart().launch(duo.lane).adopted is True and duo.owners.sends() == 1


CUTOFF = int(NOW) + 1


def _exhaust_after_a_lost_reply(relay: _PairQueue, sibling: bool, now: float) -> None:
    _replace_proof(relay.duo, B, spend_blocked_until=CUTOFF + 600, max_billable_seconds=600)
    relay.restart()
    relay.lose_the_reply()
    relay.duo.exhaust(B)
    relay.duo.offer(*((ACCOUNT, B) if sibling else (B,)))
    relay.owners.now = now
    relay.worker.patch.setattr(time, "time", lambda: now)


@pytest.mark.parametrize(("now", "refusal"), [(NOW, "exhausted"), (CUTOFF, "spend-unprotected")], ids=[
    "before-cutoff", "at-cutoff",
])
@pytest.mark.parametrize("sibling", [True, False], ids=["eligible-sibling", "no-sibling"])
def test_exhausted_receipt_is_reconciled_on_its_own_login_with_one_send(
    relay: _PairQueue, sibling: bool, now: float, refusal: str
) -> None:
    owners, duo = relay.owners, relay.duo
    _exhaust_after_a_lost_reply(relay, sibling, now)
    relay.tick_after_restart()
    receipt = owners.receipt()
    assert (receipt["state"], receipt["reconciled"], receipt["binding"]["account"]) == ("launched", True, B)
    assert relay.row() == ("running", None, AGENT) and owners.bound_only_to_b() and owners.sends() == 1
    assert {read["env"]["HOME"] for read in owners.worker.cli.reads()} == {owners.home(B)}
    owners.can_stop(B)
    relay.report()
    assert owners.stop_confirmed() and list(owners.control_calls()) == [B] and owners.sends() == 1

    fresh = replace(duo.lane, lane_id=FRESH)
    duo.offer(B)
    duo.refuses(refusal, fresh)
    if sibling:
        duo.offer(B, ACCOUNT)
        assert duo.sent_by(fresh) == ACCOUNT


@pytest.mark.parametrize("now", [NOW, CUTOFF], ids=["before-cutoff", "at-cutoff"])
@pytest.mark.parametrize("sibling", [True, False], ids=["eligible-sibling", "no-sibling"])
@pytest.mark.parametrize("change", [
    pytest.param(lambda duo: duo.declare(B), id="paused"),
    pytest.param(lambda duo: duo.declare(signed_out=(B,)), id="signed-out"),
    pytest.param(lambda duo: duo.owners.logins.update({B: _NOT_SIGNED_IN}), id="cli-signed-out"),
    pytest.param(lambda duo: _forget_login(duo, B), id="unbound"),
    pytest.param(lambda duo: _two_logins(duo.owners), id="two-logins"),
    pytest.param(lambda duo: duo.owners.list_runs(), id="no-match"),
    pytest.param(lambda duo: duo.owners.list_runs(AGENT, "bc-other"), id="two-matches"),
])
def test_exhausted_receipt_without_one_verified_match_stays_unresolved(
    relay: _PairQueue, change: Callable[[_PairWorker], None], sibling: bool, now: float
) -> None:
    owners, duo = relay.owners, relay.duo
    _exhaust_after_a_lost_reply(relay, sibling, now)
    change(duo)
    relay.tick_after_restart()
    assert relay.row() == UNRESOLVED
    for act in (duo.restart().launch, duo.restart().recover):
        with pytest.raises(RunnerOutage) as info:
            act(duo.lane)
        assert submission_uncertain(info.value)
    assert owners.receipt()["state"] == "submitting" and owners.states() == {} and owners.sends() == 1


def _queued_lane_is_refused_without_a_send(tmp_path: Path, duo: _PairWorker, step: str, code: str) -> None:
    worker, rest_calls = duo.owners.worker, []
    worker.patch.setattr(CursorCloudRunner, "_request", lambda _self, *args, **_kwargs: rest_calls.append(args))
    for others, state, lanes in (
        ((), "queued", []), (("claude-cloud",), "running", [("claude-cloud", "running", "claude-cloud-1")]),
    ):
        folder = tmp_path / f"queue-{state}"
        (folder / "lab").mkdir(parents=True)
        relay = _PairQueue(folder, duo, ("cursor-cloud", *others))
        relay.lab.tick()
        assert _diagnosis(relay.lab.fakes["cursor-cloud"].transport_status()) == ("refused", step, code)
        assert [tuple(row) for row in relay.lab.run.rows("SELECT state FROM jobs")] == [(state,)]
        assert [tuple(row) for row in relay.lab.run.rows("SELECT runner, state, agent_id FROM qa_lanes")] == lanes
    assert rest_calls == [] and worker.cli.reads() == [] and duo.owners.sends() == 0
    assert _receipts(worker.cli_root) == [] and duo.owners.states() == {}
    assert [*worker.rest_root.glob("lanes/*.json"), *worker.rest_root.glob("personal/*/*")] == []


def _bill_both(duo: _PairWorker) -> None:
    duo.change(proof_bundles=tuple(
        _replace_slot(duo.owners.pool.bundles[name], "billing", new_charges=1) for name in PAIR
    ))


@pytest.mark.parametrize(("disqualify", "step", "code"), [
    pytest.param(lambda duo: duo.declare(*PAIR), _PROTECTION, "paused", id="paused"),
    pytest.param(lambda duo: [duo.exhaust(name) for name in PAIR], _PROTECTION, "exhausted", id="exhausted"),
    pytest.param(
        lambda duo: duo.declare(B, signed_out=(ACCOUNT,)), _PROTECTION, "no-eligible-candidate",
        id="paused-and-signed-out",
    ),
    pytest.param(_bill_both, _BILLING, "billing-not-settled-zero", id="billed"),
    pytest.param(
        lambda duo: [_forget_login(duo, name) for name in PAIR], _PROTECTION, "unbound", id="unverified-login",
    ),
    pytest.param(lambda duo: duo.change(candidates=()), _PROTECTION, "no-candidates", id="none-offered"),
])
def test_zero_eligible_subscriptions_send_nothing_and_never_meter(
    tmp_path: Path, duo: _PairWorker, disqualify: Callable[[_PairWorker], object], step: str, code: str
) -> None:
    disqualify(duo)
    _queued_lane_is_refused_without_a_send(tmp_path, duo, step, code)
    duo.refuses(code)
    assert _cli_calls(duo.owners.worker.cli) == (0, 0, 0) and duo.owners.control_calls() == {}


def test_2_0_25_help_sends_nothing_on_either_subscription(tmp_path: Path, duo: _PairWorker) -> None:
    duo.opt_in = _with_2_0_25_help(duo.opt_in, _clap_help())
    _queued_lane_is_refused_without_a_send(tmp_path, duo, "cli-contract", "contract-unverified")
    duo.refuses("contract-unverified")
    assert _cli_calls(duo.owners.worker.cli) == (0, 0, 0) and duo.owners.control_calls() == {}


def test_2_0_25_installed_without_a_stop_command_sends_nothing_on_either_subscription(
    tmp_path: Path, duo: _PairWorker
) -> None:
    owners = duo.owners
    owners.cli_version = PINNED_CLI_VERSION
    owners.worker.cli.configure({"help": _LIVE_HELP, "cloud_help": CLAP_CLOUD_HELP})
    for account in PAIR:
        owners.control(account, {"help": _raw(CLAP_CLOUD_HELP)})
    for first, other in (PAIR, PAIR[::-1]):
        duo.offer(first, other)
        before = len(owners.worker.cli.probes())
        _queued_lane_is_refused_without_a_send(
            tmp_path / first, duo, "unattended-cancellation", "consumer-gate-refused"
        )
        assert {probe["env"]["HOME"] for probe in owners.worker.cli.probes()[before:]} == {owners.home(first)}
    with pytest.raises(RunnerOutage, match="^grok-transport-ping-refused: missing-remote-stop-command$"):
        duo.restart().ping()


@pytest.mark.parametrize("cli_version", [SYNTHETIC_COMPATIBLE_CLI_VERSION, PINNED_CLI_VERSION])
def test_withdrawn_subscription_keeps_its_run_and_gets_no_new_work(relay: _PairQueue, cli_version: str) -> None:
    duo = relay.duo
    _finishes_only_on_b_after(relay, cli_version, lambda: duo.declare(B))
    assert duo.restart().launch(duo.lane).adopted is True and relay.owners.sends() == 1
    assert duo.sent_by(replace(duo.lane, lane_id=FRESH)) == ACCOUNT
    duo.offer(B)
    last = replace(duo.lane, lane_id="lane-last")
    duo.refuses("paused", last)
    duo.declare()
    assert duo.sent_by(last) == B


def test_withdrawn_subscription_with_a_lost_reply_stays_unresolved(relay: _PairQueue) -> None:
    owners, duo = relay.owners, relay.duo
    relay.lose_the_reply()
    duo.declare(B)
    relay.tick_after_restart()
    assert relay.row() == UNRESOLVED and _keeps_the_first_send(duo.restart().launch, duo.lane)
    duo.declare()
    relay.tick_after_restart()
    assert relay.row() == UNRESOLVED and owners.receipt()["state"] == "submitting"
    assert owners.worker.cli.reads() == [] and owners.states() == {} and owners.sends() == 1


def _open_cursor_lanes(relay: _PairQueue) -> list[str]:
    """Run the runbook's own check for lanes that still need their account."""
    [query] = re.findall(r"^ *```sql\n(.*?)^ *```$", _runbook_section("Run several personal subscriptions"), re.M | re.S)
    return [lane_id for lane_id, *_ in relay.lab.run.rows(query)]


def _remove_b(relay: _PairQueue) -> CursorCloudRunner:
    relay.owners.accounts = (ACCOUNT,)
    relay.duo.offer(ACCOUNT)
    return relay.duo.restart()


@pytest.mark.parametrize("detach", [
    pytest.param(_remove_b, id="account-removed"), pytest.param(lambda relay: relay.duo.host.plain(), id="plain-worker"),
])
@pytest.mark.parametrize(("cancelled", "closed"), [
    (True, ("cancelled", None, AGENT)), (False, ("gap", "ended-without-result", AGENT)),
], ids=["cancelled", "not-cancelled"])
def test_an_ended_run_still_needs_its_subscription_until_its_lane_closes(
    relay: _PairQueue, cancelled: bool, closed: tuple[object, ...], detach: Callable[[_PairQueue], CursorCloudRunner]
) -> None:
    owners, duo = relay.owners, relay.duo
    relay.send()
    duo.declare(B)
    owners.remote_status = "completed"
    owners.can_stop(B, ("stopped",))
    if cancelled:
        relay.cancel_run()
    assert _open_cursor_lanes(relay) == [duo.lane.lane_id]
    relay.restart(detach(relay))
    relay.lab.tick(3)
    assert relay.row() == ("running", None, AGENT) and _open_cursor_lanes(relay) == [duo.lane.lane_id]

    owners.accounts = PAIR
    duo.offer(*PAIR)
    relay.tick_after_restart()
    assert relay.row() == closed and _open_cursor_lanes(relay) == []
    relay.restart(detach(relay))
    relay.lab.tick(3)
    assert relay.row() == closed and owners.sends() == 1


@pytest.mark.parametrize(("refuse", "code"), [
    pytest.param(lambda duo: duo.declare(*PAIR), "paused", id="paused"),
    pytest.param(lambda duo: duo.owners.worker.switch("off"), "opt-in-disabled", id="rolled-back"),
])
@pytest.mark.parametrize("base_check", [False, True], ids=["second-slice", "base-check"])
def test_a_refused_later_lane_closes_as_a_gap_without_a_backup(
    tmp_path: Path, duo: _PairWorker, base_check: bool, refuse: Callable[[_PairWorker], None], code: str
) -> None:
    (tmp_path / "lab").mkdir()
    runners, ids = ("cursor-cloud", "claude-cloud"), 1 if base_check else 2
    relay = _PairQueue(tmp_path, duo, runners)
    lab = relay.lab = Lab(tmp_path / "later", lanes=ids, cap=1, runners=runners, gate="block")
    lab.current_head = duo.lane.commits[0]
    lab.enqueue(ids=ids, runner="cursor-cloud", head=duo.lane.commits[0])
    lab.head_outcome = {"qa-1": "failed"} if base_check else {}
    lab.silent.add((0, 1))
    relay.restart()
    lab.tick()
    assert duo.owners.sends() == 1

    refuse(duo)
    duo.owners.can_stop(B)
    relay.restart()
    lab.silent.clear()
    lab.tick(4)
    gap = "launch-failed:RunnerOutage"
    assert [tuple(row) for row in lab.run.rows("SELECT kind, state, reason, runner FROM qa_lanes ORDER BY slice")] == [
        ("head", "reported", None, "cursor-cloud"),
        ("base-check" if base_check else "head", "gap", gap, "cursor-cloud"),
    ]
    assert f"grok-transport-{code}" in " ".join(lab.logs)
    assert lab.fakes["claude-cloud"].launched == [] and duo.owners.sends() == 1
    assert f"`{gap}`" in _runbook_section("Run several personal subscriptions")
