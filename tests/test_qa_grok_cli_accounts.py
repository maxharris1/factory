from __future__ import annotations

import ast
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import replace
from pathlib import Path
from types import MappingProxyType

import pytest

from lib.qa_runners import grok_cli_accounts as accounts, grok_cli_plan, registered
from lib.qa_runners.grok_cli_accounts import (
    EXCLUSION_CODES, PLAN_REFUSAL_CODES, REASONS, BindResult, Candidate, LoginBinding, LoginEvidence,
    NoSelection, ProfileKey, Selection, bind, measure_profile, scope_digest, select,
)
from lib.qa_runners.grok_cli_plan import ChildProfile, LaunchPlan, PinRequest, Refusal, plan
from lib.qa_runners.pool import AccountState
from tests.test_qa_grok_cli_plan import ACCOUNT, NOW, _proof, _row, _target
from tests.test_qa_grok_cli_plan import git_calls as git_calls
from tests.test_qa_grok_cli_plan import git_fixture as git_fixture

PIN = PinRequest("grok-4.7")
TARGET = _target()


def _digest(proof, *, repo=TARGET.repo, environment_name=TARGET.environment_name, model=PIN.model):
    return scope_digest(proof, repo=repo, environment_name=environment_name, model=model)


class Evidence:
    def __init__(self):
        self.logins = {}
        self.bindings = {}

    def login_for(self, profile):
        return self.logins.get(profile, ())

    def bindings_for(self, login):
        return self.bindings.get(login, ())

    def enroll(self, candidate, login):
        key = measure_profile(candidate.profile)
        assert isinstance(key, ProfileKey)
        self.logins[key] = [LoginEvidence(key, login, NOW)]
        self.bindings[login] = [LoginBinding(login, candidate.account, _digest(candidate.proof), NOW)]


def _candidate(root: Path, account: str) -> Candidate:
    home, grok = root / "home", root / "grok"
    home.mkdir(parents=True)
    grok.mkdir()
    return Candidate(account, ChildProfile(home, grok), _proof(account=account))


@pytest.fixture
def pair(tmp_path):
    a = _candidate(tmp_path / "a", ACCOUNT)
    b = _candidate(tmp_path / "b", "personal-b")
    evidence = Evidence()
    evidence.enroll(a, "login-a")
    evidence.enroll(b, "login-b")
    return a, b, evidence


def _refused(candidate, evidence, code, **kwargs):
    assert bind([candidate], PIN, TARGET, evidence, NOW, **kwargs) == BindResult((), ((code, 1),))


def test_plan_accepts_swapped_profile_regression(pair, git_fixture):
    a, b, evidence = pair
    swapped = replace(a, profile=b.profile)
    result = plan(PIN, swapped.proof, TARGET, NOW, git_fixture, swapped.profile, {})
    assert isinstance(result, LaunchPlan)
    assert result.account == ACCOUNT
    assert dict(result.env)["HOME"] == str(b.profile.home.resolve())
    assert dict(result.env)["GROK_HOME"] == str(b.profile.grok_home.resolve())
    _refused(swapped, evidence, "swapped-profile")
    _refused(swapped, None, "unbound")


def test_bind_admits_valid_profiles_and_builds_isolated_plans(pair, git_fixture):
    a, b, evidence = pair
    other = _digest(a.proof, repo="another/project")
    evidence.bindings["login-a"].append(LoginBinding("login-a", ACCOUNT, other, NOW - 4000))
    result = bind([b, replace(a, profile=b.profile), a, b], PIN, TARGET, evidence, NOW)
    assert result.excluded == (("swapped-profile", 1),)
    assert [item.candidate for item in result.admitted] == [b, a, b]
    assert [item.login for item in result.admitted] == ["login-b", "login-a", "login-b"]
    for bound in result.admitted[:2]:
        candidate = bound.candidate
        assert bound.profile_key == measure_profile(candidate.profile)
        assert bound.scope_digest == _digest(candidate.proof)
        launch = plan(PIN, candidate.proof, _target(account=candidate.account), NOW, git_fixture, candidate.profile, {})
        assert isinstance(launch, LaunchPlan)
        assert launch.account == candidate.account
        assert dict(launch.env)["HOME"] == str(candidate.profile.home.resolve())
        assert dict(launch.env)["GROK_HOME"] == str(candidate.profile.grok_home.resolve())


def test_swapped_profiles(pair, tmp_path):
    a, b, evidence = pair
    _refused(replace(a, profile=replace(a.profile, grok_home=b.profile.grok_home)), evidence, "unbound")
    alias = tmp_path / "alias"
    alias.symlink_to(b.profile.home.parent, target_is_directory=True)
    _refused(replace(a, profile=ChildProfile(alias / "home", alias / "grok")), evidence, "swapped-profile")
    home = a.profile.home
    home.rename(tmp_path / "original")
    _refused(a, evidence, "profile-not-isolated")
    home.mkdir()
    _refused(a, evidence, "unbound")


def test_profile_must_be_two_distinct_directories(pair, tmp_path):
    a, _, evidence = pair
    link = tmp_path / "link"
    link.symlink_to(a.profile.home, target_is_directory=True)
    file = tmp_path / "file"
    file.touch()
    for home in (link, file, "/", "relative", tmp_path / "a/../a/home", a.profile.grok_home):
        _refused(replace(a, profile=replace(a.profile, home=home)), evidence, "profile-not-isolated")


@pytest.mark.parametrize("age", [-1, 3601])
def test_both_observations_must_be_fresh(pair, age):
    a, _, evidence = pair
    logins = evidence.login_for(measure_profile(a.profile))
    bindings = evidence.bindings_for("login-a")
    for records in (logins, bindings):
        records.append(replace(records[0], observed_at=NOW - age))
        _refused(a, evidence, "stale-binding")
        records.pop()
    logins[0] = replace(logins[0], observed_at=NOW - 10)
    _refused(a, evidence, "stale-binding", max_age_seconds=9)
    assert bind([a], PIN, TARGET, evidence, NOW, max_age_seconds=10).admitted


def test_missing_changed_or_ambiguous_login(pair):
    a, b, evidence = pair
    key = measure_profile(a.profile)
    original, = evidence.login_for(key)
    for records, code in [
        ([], "unbound"),
        ([a.account], "unbound"),
        ([replace(original, profile=measure_profile(b.profile))], "swapped-profile"),
        ([replace(original, login="new-login")], "changed-sign-in"),
        ([original, replace(original, login="login-b")], "ambiguous-alias"),
        ([replace(original, observed_at=True)], "unbound"),
        ([replace(original, login=" ")], "unbound"),
    ]:
        evidence.logins[key] = records
        _refused(a, evidence, code)


def test_binding_must_identify_one_account_across_all_scopes(pair):
    a, b, evidence = pair
    binding, = evidence.bindings_for("login-a")
    evidence.bindings["login-a"].append(replace(binding, account=b.account, scope_digest=_digest(b.proof)))
    _refused(a, evidence, "ambiguous-alias")
    evidence.bindings["login-a"] = [replace(binding, login="login-b")]
    _refused(a, evidence, "changed-sign-in")


def test_two_distinct_logins_claiming_one_account_exclude_both(pair):
    a, b, evidence = pair
    alias = replace(a, profile=b.profile)
    evidence.enroll(alias, "login-b")
    assert bind([a, alias], PIN, TARGET, evidence, NOW) == BindResult((), (("ambiguous-alias", 2),))


@pytest.mark.parametrize(("proof", "changes", "code"), [
    (_proof(), {"account": "personal-b"}, "swapped-profile"),
    (_proof(), {"account": "invalid account"}, "invalid-candidate"),
    (_proof(), {"proof": {"listing": object()}}, "invalid-proof"),
    (_proof(listing=[_row(included=False)]), {}, "not-included"),
    (_proof(personal=False), {}, "not-personal"),
])
def test_rejected_candidate_cannot_hide_trusted_alias(pair, proof, changes, code):
    a, b, evidence = pair
    alias = replace(a, profile=b.profile, proof=proof)
    evidence.enroll(alias, "login-b")
    rejected = replace(alias, **changes)
    expected = BindResult((), (("ambiguous-alias", 1), (code, 1)))
    assert bind([a, rejected], PIN, TARGET, evidence, NOW) == expected
    assert bind([rejected, a], PIN, TARGET, evidence, NOW) == expected


def test_trusted_alias_across_scopes(pair):
    a, b, evidence = pair
    alias = replace(a, profile=b.profile)
    other = LoginBinding("login-b", ACCOUNT, _digest(a.proof, repo="another/project"), NOW)
    evidence.bindings["login-b"] = [other]
    assert bind([a, alias], PIN, TARGET, evidence, NOW) == BindResult(
        (), (("ambiguous-alias", 1), ("proof-mismatch", 1)),
    )


def test_ambiguous_login_counts_for_each_bound_account(pair):
    a, b, evidence = pair
    evidence.bindings["login-b"].append(LoginBinding("login-b", ACCOUNT, _digest(a.proof), NOW))
    assert bind([a, b], PIN, TARGET, evidence, NOW) == BindResult((), (("ambiguous-alias", 2),))


def test_wrong_login_record_cannot_mask_a_valid_alias(pair):
    a, b, evidence = pair
    alias = replace(a, profile=b.profile)
    wrong = LoginBinding("other", ACCOUNT, _digest(a.proof), NOW)
    evidence.bindings["login-b"] = [wrong]
    result = bind([a, alias], PIN, TARGET, evidence, NOW)
    assert [item.login for item in result.admitted] == ["login-a"]
    assert result.excluded == (("changed-sign-in", 1),)
    evidence.bindings["login-b"].append(replace(wrong, login="login-b"))
    assert bind([a, alias], PIN, TARGET, evidence, NOW) == BindResult(
        (), (("ambiguous-alias", 1), ("changed-sign-in", 1)),
    )


@pytest.mark.parametrize("record", ["login", "binding"])
def test_only_fresh_aliases_block_a_sibling(pair, record):
    a, b, evidence = pair
    alias = replace(a, profile=b.profile)
    evidence.enroll(alias, "login-b")
    records = evidence.login_for(measure_profile(b.profile)) if record == "login" else evidence.bindings_for("login-b")
    records[0] = replace(records[0], observed_at=NOW - 10)
    result = bind([a, alias], PIN, TARGET, evidence, NOW, max_age_seconds=9)
    assert [item.login for item in result.admitted] == ["login-a"]
    assert result.excluded == (("stale-binding", 1),)
    assert bind([a, alias], PIN, TARGET, evidence, NOW, max_age_seconds=10) == BindResult((), (("ambiguous-alias", 2),))


@pytest.mark.parametrize("scope", [{"repo": "another/project"}, {"environment_name": "another"}, {"model": "grok-4"}])
def test_binding_covers_exact_scope_and_proof(pair, scope):
    a, _, evidence = pair
    _refused(replace(a, proof=_proof(observed_at=NOW)), evidence, "proof-mismatch")
    evidence.bindings["login-a"] = [LoginBinding("login-a", ACCOUNT, _digest(a.proof, **scope), NOW)]
    _refused(a, evidence, "proof-mismatch")


@pytest.mark.parametrize(("proof", "model", "code"), [
    (_proof(listing=[_row(included=False)]), PIN.model, "not-included"),
    (_proof(paid_credits_blocked=False), PIN.model, "spend-unprotected"),
    (_proof(personal=False), PIN.model, "not-personal"),
    (_proof(account="personal-b"), PIN.model, "wrong-account"),
    (_proof(observed_at=NOW - 3601), PIN.model, "stale"),
    (_proof(observed_at=10**400), PIN.model, "stale"),
    (_proof(), "grok-auto", "auto"),
])
def test_matching_binding_cannot_bypass_planner_gates(pair, proof, model, code):
    a, _, evidence = pair
    evidence.bindings["login-a"] = [LoginBinding("login-a", ACCOUNT, _digest(proof, model=model), NOW)]
    assert bind([replace(a, proof=proof)], PinRequest(model), TARGET, evidence, float(NOW)) == BindResult((), ((code, 1),))


def test_digest_canonicalizes_json_containers_and_rejects_invalid_proof(pair):
    a, _, evidence = pair
    proof = MappingProxyType(dict(reversed(_proof(listing=(MappingProxyType(_row()),)).items())))
    assert _digest(proof) == _digest(a.proof)
    assert bind([replace(a, proof=proof)], PIN, TARGET, evidence, NOW).admitted
    for value in (float("nan"), float("inf"), {1: "value"}, {"set"}, object()):
        _refused(replace(a, proof=_proof(listing=[value])), evidence, "invalid-proof")


def test_exclusions_redacted_and_module_offline(pair, tmp_path):
    a, b, evidence = pair
    result = bind([replace(a, profile=b.profile), replace(a, proof=_proof(personal=False))], PIN, TARGET, evidence, NOW)
    assert result.excluded == (("proof-mismatch", 1), ("swapped-profile", 1))
    for private in (str(tmp_path), ACCOUNT, "login-a", _digest(a.proof), PIN.model):
        assert private not in repr(result.excluded)
    module = Path(accounts.__file__)
    banned = {"subprocess", "socket", "ssl", "urllib", "requests", "httpx", "aiohttp", "http"}
    for node in ast.walk(ast.parse(module.read_text())):
        if isinstance(node, ast.Import):
            assert all(alias.name.split(".")[0] not in banned for alias in node.names)
        if isinstance(node, ast.ImportFrom):
            assert node.module.split(".")[0] not in banned
        if isinstance(node, ast.Attribute):
            assert not node.attr.startswith(("exec", "spawn", "system", "popen", "fork"))
    assert "grok-cli" not in registered()
    assert "grok_cli_accounts" not in module.with_name("__init__.py").read_text()


def test_validates_the_proof_that_was_digested(pair):
    a, _, evidence = pair
    a.proof["listing"][0]["included"] = False
    evidence.enroll(a, "login-a")

    def read_bindings(login):
        a.proof["listing"][0]["included"] = True
        return evidence.bindings[login]

    evidence.bindings_for = read_bindings
    _refused(a, evidence, "not-included")


def test_no_admission_on_missing_inputs_or_invalid_time(pair):
    a, _, evidence = pair
    assert bind([], PIN, TARGET, None, NOW) == BindResult((), ())
    _refused(a, object(), "unbound")
    labels = Evidence()
    labels.logins[a.account] = labels.logins[a.profile.home] = evidence.login_for(measure_profile(a.profile))
    labels.bindings = evidence.bindings
    _refused(a, labels, "unbound")
    _refused(replace(a, account="invalid account"), evidence, "invalid-candidate")
    _refused(replace(a, profile=None), evidence, "invalid-profile")
    assert bind([a], PIN, None, evidence, NOW).excluded == (("invalid-target", 1),)
    assert bind([a], PinRequest(None), TARGET, evidence, NOW).excluded == (("missing-pin", 1),)
    for value in (True, float("nan"), float("inf"), 10**400, -1):
        _refused(a, evidence, "stale-binding", max_age_seconds=value)
        assert bind([a], PIN, TARGET, evidence, value).excluded == (("stale-binding", 1),)


def _select(candidates, evidence, states, checkout, **kwargs):
    return select(candidates, PIN, TARGET, NOW, checkout, {}, evidence=evidence, states=states, **kwargs)


def _reader(**states):
    def read(accounts):
        return {account: states[account] for account in accounts if account in states}
    return read


def _accounts(result):
    return [launch.account for launch in result.order]


@pytest.mark.parametrize(("first", "second", "winner"), [
    (AccountState(score=2), AccountState(score=1), ACCOUNT),
    (AccountState(score=1), AccountState(score=2), "personal-b"),
    (AccountState(running=1), AccountState(), "personal-b"),
    (AccountState(recent_placements=1), AccountState(), "personal-b"),
    (AccountState(last_placed_at=(5.0, 0)), AccountState(last_placed_at=(4.0, 9)), "personal-b"),
    (AccountState(), AccountState(), ACCOUNT),
])
def test_two_account_matrix_ranks_by_headroom(pair, git_fixture, first, second, winner):
    a, b, evidence = pair
    states = _reader(**{ACCOUNT: first, "personal-b": second})
    result = _select([a, b], evidence, states, git_fixture)
    assert isinstance(result, Selection)
    assert result.excluded == ()
    assert result.plan is result.order[0]
    assert _accounts(result) == [winner, ({ACCOUNT, "personal-b"} - {winner}).pop()]
    chosen = a if winner == ACCOUNT else b
    assert dict(result.plan.env)["HOME"] == str(chosen.profile.home.resolve())
    assert dict(result.plan.env)["GROK_HOME"] == str(chosen.profile.grok_home.resolve())


@pytest.mark.parametrize(("state", "proof", "code"), [
    (None, None, "missing-state"),
    (object(), None, "missing-state"),
    (AccountState(score=9, paused=True), None, "paused"),
    (AccountState(score=9, signed_in=False), None, "signed-out"),
    (AccountState(score=9, limited=True), None, "exhausted"),
    (AccountState(score=float("nan")), None, "invalid-state"),
    (AccountState(score=float("inf")), None, "invalid-state"),
    (AccountState(score=9, paused=1), None, "invalid-state"),
    (AccountState(score=9, running=-1), None, "invalid-state"),
    (AccountState(score=9, recent_placements=True), None, "invalid-state"),
    (AccountState(score=9, last_placed_at=(float("nan"), 0)), None, "invalid-state"),
    (AccountState(score=9, last_placed_at=(0.0,)), None, "invalid-state"),
    (AccountState(score=9), {"paid_credits_blocked": False}, "spend-unprotected"),
    (AccountState(score=9), {"topups_blocked": False}, "spend-unprotected"),
    (AccountState(score=9), {"overages_blocked": False}, "spend-unprotected"),
])
def test_two_account_matrix_excludes_before_ranking(pair, git_fixture, git_calls, state, proof, code):
    a, b, evidence = pair
    if proof is not None:
        a = replace(a, proof=_proof(**proof))
        evidence.enroll(a, "login-a")
    states = {"personal-b": AccountState()}
    if state is not None:
        states[ACCOUNT] = state
    git_calls.clear()
    healthy = _select([b], evidence, _reader(**states), git_fixture)
    planned_once = len(git_calls)
    git_calls.clear()
    result = _select([a, b], evidence, _reader(**states), git_fixture)
    assert isinstance(result, Selection)
    assert _accounts(result) == ["personal-b"]
    assert result.excluded == ((code, 1),)
    assert len(git_calls) == planned_once and healthy.plan == result.plan
    assert _select([a], evidence, _reader(**states), git_fixture) == NoSelection("no-eligible-candidate", ((code, 1),))


class FalsyReader(dict):
    def __call__(self, accounts):
        return {account: AccountState() for account in accounts}


def test_unreadable_states_never_default_to_healthy(pair, git_fixture):
    a, b, evidence = pair
    missing = NoSelection("no-eligible-candidate", (("missing-state", 2),))

    def raises(error):
        def read(accounts):
            raise error
        return read

    for states in (None, raises(LookupError()), raises(OSError()), lambda accounts: [AccountState()]):
        assert _select([a, b], evidence, states, git_fixture) == missing
    assert not FalsyReader()
    assert _accounts(_select([a, b], evidence, FalsyReader(), git_fixture)) == [ACCOUNT, "personal-b"]


def test_empty_selection_reads_nothing(git_fixture):
    def fail(*_):
        raise AssertionError("consulted")
    assert _select([], fail, fail, git_fixture) == NoSelection("no-candidates", ())


def test_plan_refusal_keeps_healthy_sibling(pair, git_fixture):
    a, b, evidence = pair
    def gate(launch):
        return Refusal("gated") if launch.account == ACCOUNT else None
    states = _reader(**{ACCOUNT: AccountState(score=9), "personal-b": AccountState()})
    result = _select([a, b], evidence, states, git_fixture, post_gates=(gate,))
    assert _accounts(result) == ["personal-b"]
    assert result.excluded == (("gate-refused", 1),)


@pytest.fixture
def duplicate(pair, tmp_path):
    a, b, evidence = pair
    second = _candidate(tmp_path / "a2", ACCOUNT)
    evidence.enroll(second, "login-a")
    return a, second, b, evidence


def test_duplicate_login_never_adds_capacity(duplicate, git_fixture):
    a, second, b, evidence = duplicate
    healthy = _reader(**{ACCOUNT: AccountState(), "personal-b": AccountState()})
    for candidates in ([a, a], [a, second]):
        result = _select(candidates, evidence, healthy, git_fixture)
        assert _accounts(result) == [ACCOUNT]
        assert result.excluded == (("duplicate-login", 1),)
    result = _select([a, second, b], evidence, healthy, git_fixture)
    assert _accounts(result) == [ACCOUNT, "personal-b"]
    assert dict(result.plan.env)["HOME"] == str(a.profile.home.resolve())
    assert result.excluded == (("duplicate-login", 1),)


@pytest.mark.parametrize(("state", "gated", "code"), [
    (AccountState(paused=True), False, "paused"),
    (AccountState(limited=True), False, "exhausted"),
    (None, False, "missing-state"),
    (AccountState(), True, "gate-refused"),
])
def test_excluded_login_is_not_rescued_by_its_duplicate(duplicate, git_fixture, state, gated, code):
    a, second, b, evidence = duplicate
    states = {"personal-b": AccountState()}
    if state is not None:
        states[ACCOUNT] = state
    first_home = str(a.profile.home.resolve())
    def gate(launch):
        return Refusal("gated") if gated and dict(launch.env)["HOME"] == first_home else None
    kwargs = {"post_gates": (gate,)}
    expected = ((code, 1), ("duplicate-login", 1))
    assert _select([a, second], evidence, _reader(**states), git_fixture, **kwargs) == NoSelection(
        "no-eligible-candidate", tuple(sorted(expected)),
    )
    result = _select([a, second, b], evidence, _reader(**states), git_fixture, **kwargs)
    assert _accounts(result) == ["personal-b"]
    assert result.excluded == tuple(sorted(expected))


def test_no_selection_is_redacted(duplicate, tmp_path, git_fixture):
    a, second, b, evidence = duplicate
    result = _select([a, second, replace(b, profile=a.profile)], evidence, None, git_fixture)
    assert result == NoSelection("no-eligible-candidate", (("duplicate-login", 1), ("missing-state", 1), ("swapped-profile", 1)))
    for private in (str(tmp_path), ACCOUNT, "personal-b", "login-a", _digest(a.proof)):
        assert private not in repr(result)


@pytest.mark.parametrize("b_state", [AccountState(score=1), AccountState(paused=True)])
def test_profile_rebound_after_binding_is_discarded(pair, tmp_path, git_fixture, b_state):
    a, b, evidence = pair
    link = tmp_path / "current"
    link.symlink_to(a.profile.home.parent)
    a = replace(a, profile=ChildProfile(link / "home", link / "grok"))
    evidence.enroll(a, "login-a")

    def read(accounts):
        nxt = tmp_path / "next"
        nxt.symlink_to(b.profile.home.parent)
        nxt.replace(link)
        return {ACCOUNT: AccountState(score=9), "personal-b": b_state}

    result = _select([a, b], evidence, read, git_fixture)
    if b_state.paused:
        assert result == NoSelection("no-eligible-candidate", (("paused", 1), ("swapped-profile", 1)))
    else:
        assert _accounts(result) == ["personal-b"]
        assert dict(result.plan.env)["HOME"] == str(b.profile.home.resolve())
        assert result.excluded == (("swapped-profile", 1),)


def test_stable_symlinked_profile_still_selected(pair, tmp_path, git_fixture):
    a, b, evidence = pair
    link = tmp_path / "current"
    link.symlink_to(a.profile.home.parent)
    a = replace(a, profile=ChildProfile(link / "home", link / "grok"))
    evidence.enroll(a, "login-a")
    states = _reader(**{ACCOUNT: AccountState(score=9), "personal-b": AccountState(score=1)})
    result = _select([a, b], evidence, states, git_fixture)
    assert _accounts(result) == [ACCOUNT, "personal-b"]
    assert result.excluded == ()



@pytest.mark.parametrize("b_state", [AccountState(score=1), AccountState(paused=True)])
def test_profile_rebound_while_checking_sibling_is_discarded(pair, tmp_path, git_fixture, monkeypatch, b_state):
    a, b, evidence = pair
    check = accounts._state_issue

    def rebind_on_sibling(state):
        if state is b_state:
            (tmp_path / "a").rename(tmp_path / "a-old")
            (tmp_path / "a").symlink_to(tmp_path / "b")
        return check(state)

    monkeypatch.setattr(accounts, "_state_issue", rebind_on_sibling)
    result = _select([a, b], evidence, _reader(**{ACCOUNT: AccountState(score=9), "personal-b": b_state}), git_fixture)
    if b_state.paused:
        assert result == NoSelection("no-eligible-candidate", (("paused", 1), ("swapped-profile", 1)))
    else:
        assert _accounts(result) == ["personal-b"]
        assert result.excluded == (("swapped-profile", 1),)


@pytest.mark.parametrize(("model", "proof_patch", "use_base_head", "code"), [
    (PIN.model, None, True, "checkout-mismatched"),
    ("grok-auto", None, False, "auto"),
    (PIN.model, {"paid_credits_blocked": False}, False, "spend-unprotected"),
    (PIN.model, {"topups_blocked": False}, False, "spend-unprotected"),
    (PIN.model, {"overages_blocked": False}, False, "spend-unprotected"),
])
def test_select_retains_planner_checks(pair, git_fixture, model, proof_patch, use_base_head, code):
    a, b, evidence = pair
    request = PinRequest(model)
    updated = []
    for candidate, login in ((a, "login-a"), (b, "login-b")):
        if proof_patch is not None:
            candidate = replace(candidate, proof=_proof(account=candidate.account, **proof_patch))
        key = measure_profile(candidate.profile)
        assert isinstance(key, ProfileKey)
        evidence.logins[key] = [LoginEvidence(key, login, NOW)]
        evidence.bindings[login] = [LoginBinding(login, candidate.account, _digest(candidate.proof, model=model), NOW)]
        updated.append(candidate)
    checkout = replace(git_fixture, head=git_fixture.trusted_base) if use_base_head else git_fixture
    states = _reader(**{ACCOUNT: AccountState(score=2), "personal-b": AccountState(score=1)})
    result = select(updated, request, TARGET, NOW, checkout, {}, evidence=evidence, states=states)
    assert result == NoSelection("no-eligible-candidate", ((code, 2),))


@pytest.mark.parametrize("code_kind", ["account", "path", "digest"])
def test_no_selection_codes_are_bounded(pair, tmp_path, git_fixture, code_kind):
    a, b, evidence = pair
    digest_a = _digest(a.proof)
    digest_b = _digest(b.proof)
    raw_code = {"account": ACCOUNT, "path": str(tmp_path), "digest": digest_a}[code_kind]
    states = _reader(**{ACCOUNT: AccountState(score=2), "personal-b": AccountState(score=1)})
    result = _select([a, b], evidence, states, git_fixture, post_gates=(lambda _: Refusal(raw_code),))
    assert isinstance(result, NoSelection) and not isinstance(result, Selection)
    assert result.reason in REASONS
    assert result.excluded == (("gate-refused", 2),)
    assert all(code in EXCLUSION_CODES for code, _ in result.excluded)
    for private in (str(tmp_path), ACCOUNT, "personal-b", "login-a", "login-b", digest_a, digest_b):
        assert private not in repr(result)


class _HostileMapping(Mapping[str, object]):
    def __init__(self, message: str):
        self._message = message

    def __getitem__(self, key: str) -> object:
        raise RuntimeError(self._message)

    def __iter__(self) -> Iterator[str]:
        return iter(())

    def __len__(self) -> int:
        return 0


@pytest.mark.parametrize(("surface", "exc_type", "expected_code"), [
    ("login_for", ValueError, "unbound"),
    ("login_for", RuntimeError, "unbound"),
    ("bindings_for", ValueError, "changed-sign-in"),
    ("bindings_for", RuntimeError, "changed-sign-in"),
    ("states", ValueError, "missing-state"),
    ("states", RuntimeError, "missing-state"),
    ("states_mapping", RuntimeError, "missing-state"),
])
def test_reader_failures_refuse_without_raw_text(pair, tmp_path, git_fixture, surface, exc_type, expected_code):
    a, b, evidence = pair
    digest_a = _digest(a.proof)
    digest_b = _digest(b.proof)
    secret = f"path={tmp_path} account={ACCOUNT} other=personal-b logins=login-a,login-b digest={digest_a}"
    states = _reader(**{ACCOUNT: AccountState(score=2), "personal-b": AccountState(score=1)})

    def fail(*_args):
        raise exc_type(secret)

    if surface == "login_for":
        evidence.login_for = fail
    elif surface == "bindings_for":
        evidence.bindings_for = fail
    elif surface == "states":
        states = fail
    elif surface == "states_mapping":
        states = lambda _accounts: _HostileMapping(secret)

    result = _select([a, b], evidence, states, git_fixture)
    assert result == NoSelection("no-eligible-candidate", ((expected_code, 2),))
    assert result.reason in REASONS
    assert all(code in EXCLUSION_CODES for code, _ in result.excluded)
    for private in (str(tmp_path), ACCOUNT, "personal-b", "login-a", "login-b", digest_a, digest_b):
        assert private not in repr(result)


def test_plan_refusal_codes_cover_planner():
    tree = ast.parse(Path(grok_cli_plan.__file__).read_text())
    literal_codes: set[str] = set()
    non_literal = 0
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "Refusal":
            arg = node.args[0] if node.args else next((kw.value for kw in node.keywords if kw.arg == "code"), None)
            if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                literal_codes.add(arg.value)
            else:
                non_literal += 1
    gate_codes = {code for _, code in grok_cli_plan._PROTECTION_GATES}
    assert non_literal == 1
    assert PLAN_REFUSAL_CODES == literal_codes | gate_codes
    assert PLAN_REFUSAL_CODES <= EXCLUSION_CODES


class _PartialSequence(Sequence[object]):
    def __init__(self, items: Sequence[object], length: int, tail_error: Exception | None = None):
        self._items = tuple(items)
        self._length = length
        self._tail_error = tail_error

    def __len__(self) -> int:
        return self._length

    def __getitem__(self, index: int) -> object:
        if index < len(self._items):
            return self._items[index]
        if self._tail_error is not None and index == len(self._items):
            raise self._tail_error
        raise IndexError(index)


@pytest.mark.parametrize("tail_error", [OSError("io failure"), None])
def test_partial_binding_read_preserves_observed_alias_conflict(pair, tmp_path, git_fixture, tail_error):
    a, b, evidence = pair
    alias = replace(a, profile=b.profile)
    evidence.enroll(alias, "login-b")
    secret_error = type(tail_error)(f"path={tmp_path} account={ACCOUNT} login=login-b") if tail_error else None
    fresh_binding = evidence.bindings["login-b"][0]
    evidence.bindings["login-b"] = _PartialSequence([fresh_binding], 2, secret_error)
    states = _reader(**{a.account: AccountState()})
    expected = NoSelection("no-eligible-candidate", (("ambiguous-alias", 1), ("changed-sign-in", 1)))
    for candidates in ([a, alias], [alias, a]):
        result = _select(candidates, evidence, states, git_fixture)
        assert result == expected
        for private in (str(tmp_path), ACCOUNT, "login-a", "login-b", _digest(a.proof)):
            assert private not in repr(result)

    stale_binding = replace(fresh_binding, observed_at=NOW - 4000)
    evidence.bindings["login-b"] = _PartialSequence([stale_binding], 2, secret_error)
    selected = _select([a, alias], evidence, states, git_fixture)
    assert isinstance(selected, Selection)
    assert _accounts(selected) == [ACCOUNT]
    assert selected.excluded == (("changed-sign-in", 1),)


@pytest.mark.parametrize("tail_error", [OSError("io failure"), None])
def test_partial_login_read_preserves_observed_alias_conflict(pair, tmp_path, git_fixture, tail_error):
    a, b, evidence = pair
    alias = replace(a, profile=b.profile)
    evidence.enroll(alias, "login-b")
    key = measure_profile(alias.profile)
    assert isinstance(key, ProfileKey)
    secret_error = type(tail_error)(f"path={tmp_path} account={ACCOUNT} login=login-b") if tail_error else None
    fresh_login = evidence.logins[key][0]
    fresh_binding = evidence.bindings["login-b"][0]
    evidence.logins[key] = _PartialSequence([fresh_login], 2, secret_error)
    states = _reader(**{a.account: AccountState()})
    expected = NoSelection("no-eligible-candidate", (("ambiguous-alias", 1), ("unbound", 1)))
    for candidates in ([a, alias], [alias, a]):
        result = _select(candidates, evidence, states, git_fixture)
        assert result == expected
        for private in (str(tmp_path), ACCOUNT, "login-a", "login-b", _digest(a.proof)):
            assert private not in repr(result)

    evidence.bindings["login-b"] = _PartialSequence([fresh_binding], 2, secret_error)
    for candidates in ([a, alias], [alias, a]):
        result = _select(candidates, evidence, states, git_fixture)
        assert result == expected
        for private in (str(tmp_path), ACCOUNT, "login-a", "login-b", _digest(a.proof)):
            assert private not in repr(result)

    evidence.bindings["login-b"] = [replace(fresh_binding, observed_at=NOW - 4000)]
    selected = _select([a, alias], evidence, states, git_fixture)
    assert isinstance(selected, Selection)
    assert _accounts(selected) == [ACCOUNT]
    assert selected.excluded == (("unbound", 1),)

    evidence.bindings["login-b"] = [fresh_binding]
    evidence.logins[key] = _PartialSequence([replace(fresh_login, observed_at=NOW - 4000)], 2, secret_error)
    selected = _select([a, alias], evidence, states, git_fixture)
    assert isinstance(selected, Selection)
    assert _accounts(selected) == [ACCOUNT]
    assert selected.excluded == (("unbound", 1),)


@pytest.mark.parametrize(("mode", "code"), [
    ("malformed", "unbound"),
    ("zero-len", "unbound"),
    ("swapped-sibling", "swapped-profile"),
    ("multi-login", "ambiguous-alias"),
    ("mixed-stale", "stale-binding"),
])
def test_failed_login_checks_preserve_observed_fresh_alias_conflict(pair, git_fixture, mode, code):
    a, b, evidence = pair
    alias = replace(a, profile=b.profile)
    evidence.enroll(alias, "login-b")
    a_key = measure_profile(a.profile)
    b_key = measure_profile(alias.profile)
    assert isinstance(a_key, ProfileKey) and isinstance(b_key, ProfileKey)
    fresh_login = evidence.logins[b_key][0]
    if mode == "malformed":
        evidence.logins[b_key] = [fresh_login, "corrupt"]
    elif mode == "zero-len":
        evidence.logins[b_key] = _PartialSequence([fresh_login], 0)
    elif mode == "swapped-sibling":
        evidence.logins[b_key] = [fresh_login, LoginEvidence(a_key, "login-c", NOW)]
    elif mode == "multi-login":
        evidence.logins[b_key] = [LoginEvidence(b_key, "login-c", NOW), fresh_login]
        base_bindings_for = evidence.bindings_for

        def bindings_for(login):
            if login == "login-c":
                raise OSError("boom")
            return base_bindings_for(login)

        evidence.bindings_for = bindings_for
    elif mode == "mixed-stale":
        evidence.logins[b_key] = [fresh_login, replace(fresh_login, observed_at=NOW - 4000)]

    states = _reader(**{a.account: AccountState()})
    expected_counts = (("ambiguous-alias", 2),) if code == "ambiguous-alias" else tuple(sorted((("ambiguous-alias", 1), (code, 1))))
    expected = NoSelection("no-eligible-candidate", expected_counts)
    for candidates in ([a, alias], [alias, a]):
        assert _select(candidates, evidence, states, git_fixture) == expected


def test_wrong_profile_login_record_does_not_mask_or_poison_sibling(pair, git_fixture):
    a, b, evidence = pair
    alias = replace(a, profile=b.profile)
    evidence.enroll(alias, "login-b")
    a_key = measure_profile(a.profile)
    b_key = measure_profile(alias.profile)
    assert isinstance(a_key, ProfileKey) and isinstance(b_key, ProfileKey)
    evidence.logins[b_key] = [LoginEvidence(a_key, "login-b", NOW)]
    states = _reader(**{a.account: AccountState()})
    selected = _select([a, alias], evidence, states, git_fixture)
    assert isinstance(selected, Selection)
    assert _accounts(selected) == [ACCOUNT]
    assert selected.excluded == (("swapped-profile", 1),)


@pytest.mark.parametrize(("surface", "expected_code"), [
    ("bindings_for", "changed-sign-in"),
    ("login_for", "unbound"),
])
def test_incomplete_evidence_sequence_cannot_establish_eligibility(pair, git_fixture, surface, expected_code):
    a, _, evidence = pair
    key = measure_profile(a.profile)
    assert isinstance(key, ProfileKey)
    states = _reader(**{a.account: AccountState()})
    if surface == "bindings_for":
        existing = evidence.bindings["login-a"][0]
        evidence.bindings["login-a"] = _PartialSequence([existing], 2)
    else:
        existing = evidence.logins[key][0]
        evidence.logins[key] = _PartialSequence([existing], 2)

    assert _select([a], evidence, states, git_fixture) == NoSelection("no-eligible-candidate", ((expected_code, 1),))

    if surface == "bindings_for":
        other = replace(existing, scope_digest=_digest(a.proof, repo="another/project"))
        evidence.bindings["login-a"] = _PartialSequence([existing, other], 2)
    else:
        evidence.logins[key] = _PartialSequence([existing, existing], 2)

    result = _select([a], evidence, states, git_fixture)
    assert isinstance(result, Selection)
    assert _accounts(result) == [ACCOUNT]
    assert result.excluded == ()


_SIGNED_IN = b'{"status":"authenticated","isAuthenticated":true,"extra":"private-value"}'
_SIGNED_OUT = b'{"status":"unauthenticated","isAuthenticated":false}'


@pytest.mark.parametrize(("first", "reason"), [
    ((0, _SIGNED_OUT), "signed-out"),
    ((1, _SIGNED_IN), "invalid-state"),
    ((False, _SIGNED_IN), "invalid-state"),
    ((0, b'{"status":"authenticated","isAuthenticated":false}'), "invalid-state"),
    ((0, b'{"status":"unauthenticated","isAuthenticated":true}'), "invalid-state"),
    ((0, b'{"isAuthenticated":true}'), "invalid-state"),
    ((0, b'{"status":"authenticated","isAuthenticated":1}'), "invalid-state"),
    ((0, b'{"status":"authenticated","isAuthenticated":false,"isAuthenticated":true}'), "invalid-state"),
    ((0, b'{"status":"authenticated","isAuthenticated":true,"extra":NaN}'), "invalid-state"),
    ((0, _SIGNED_IN + b" " * 65536), "invalid-state"),
    ((0, b"private-value"), "invalid-state"),
    ((0, b"\xff"), "invalid-state"),
    (None, "invalid-state"),
])
def test_cli_status_excludes_only_the_unavailable_profile(pair, git_fixture, first, reason):
    a, b, evidence = pair
    states = _reader(**{a.account: AccountState(score=8), b.account: AccountState(score=1)})
    results = {measure_profile(b.profile): (0, _SIGNED_IN)}
    if first:
        results[measure_profile(a.profile)] = first
    result = _select([a, b], evidence, states, git_fixture, post_gates=(accounts.whoami_gate(results.__getitem__),))
    assert _accounts(result) == [b.account]
    assert result.excluded == ((reason, 1),)
    assert "private-value" not in repr(result)


def test_cli_status_rechecked_before_send_and_cannot_replace_binding_or_spend_proof(pair, git_fixture):
    a, b, evidence = pair
    states = _reader(**{a.account: AccountState(score=8), b.account: AccountState(score=1)})
    replies = {measure_profile(p.profile): (0, _SIGNED_IN) for p in (a, b)}
    check = accounts.whoami_gate(replies.__getitem__)
    result = _select([a, b], evidence, states, git_fixture, post_gates=(check,))
    assert _accounts(result) == [a.account, b.account]
    replies[measure_profile(a.profile)] = (0, _SIGNED_OUT)
    assert check(result.plan) == Refusal("signed-out")
    declined = replace(b, proof=_proof(account=b.account, paid_credits_blocked=False))
    evidence.enroll(declined, "login-b")
    none = _select([a, declined], evidence, states, git_fixture, post_gates=(check,))
    assert none == NoSelection("no-eligible-candidate", (("signed-out", 1), ("spend-unprotected", 1)))
    assert isinstance(_select([b], None, states, git_fixture, post_gates=(check,)), NoSelection)


def test_cli_status_reader_error_and_profile_change_do_not_admit_either_account(pair, git_fixture, tmp_path):
    a, b, evidence = pair
    states = _reader(**{a.account: AccountState(), b.account: AccountState()})

    def status(key):
        if key == measure_profile(a.profile):
            raise OSError("private-value")
        b.profile.grok_home.rename(tmp_path / "original-grok")
        b.profile.grok_home.mkdir()
        return 0, _SIGNED_IN

    result = _select([a, b], evidence, states, git_fixture, post_gates=(accounts.whoami_gate(status),))
    assert result == NoSelection("no-eligible-candidate", (("invalid-state", 1), ("swapped-profile", 1)))
