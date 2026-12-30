from __future__ import annotations

import hashlib
import json
import math
import os
import stat
from collections import Counter, defaultdict
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Protocol

from lib.qa_runners.grok_cli_plan import (
    PROVIDER,
    CheckoutSpec,
    ChildProfile,
    Gate,
    LaunchPlan,
    LaunchTarget,
    PinRequest,
    Refusal,
    _clean_abs_path,
    _non_empty_str,
    _pin_issue,
    _proof_issue,
    _target_issue,
    parse_proof_json,
    plan,
)
from lib.qa_runners.pool import AccountState, AccountStateReader, _rank, _valid_account
from lib.qa_trial_profiles import environment_fingerprint
from lib.qa_trial_readiness import DEFAULT_MAX_AGE_SECONDS, _finite

BIND_REFUSAL_CODES = frozenset({
    "invalid-candidate", "invalid-profile", "profile-not-isolated", "unbound", "stale-binding",
    "changed-sign-in", "ambiguous-alias", "swapped-profile", "proof-mismatch",
})
SELECT_REFUSAL_CODES = frozenset({"duplicate-login", "missing-state", "invalid-state", "paused", "signed-out", "exhausted"})
PLAN_REFUSAL_CODES = frozenset({
    "api-key-override", "auto", "checkout-base-mismatch", "checkout-detached", "checkout-dirty",
    "checkout-mismatched", "checkout-missing", "checkout-non-disposable", "checkout-stale",
    "checkout-unpublished", "checkout-unsafe", "cloud-ineligible", "contradictory",
    "environment-mismatch", "invalid-checkout", "invalid-environ", "invalid-profile",
    "invalid-proof", "invalid-target", "missing-checkout", "missing-commit", "missing-environ",
    "missing-pin", "missing-profile", "non-grok", "not-included", "not-personal",
    "profile-not-isolated", "spend-unprotected", "stale", "substituted", "substitution-risk",
    "unknown", "unrepresentable", "wrong-account", "wrong-repo",
})
EXCLUSION_CODES = BIND_REFUSAL_CODES | SELECT_REFUSAL_CODES | PLAN_REFUSAL_CODES | {"gate-refused"}
REASONS = frozenset({"no-candidates", "no-eligible-candidate"})


def _bounded(code: object) -> str:
    return code if type(code) is str and code in EXCLUSION_CODES else "gate-refused"


@dataclass(frozen=True)
class ProfileKey:
    home: tuple[int, int]
    grok_home: tuple[int, int]


@dataclass(frozen=True)
class LoginEvidence:
    profile: ProfileKey
    login: str = field(repr=False)
    observed_at: int


@dataclass(frozen=True)
class LoginBinding:
    login: str = field(repr=False)
    account: str
    scope_digest: str = field(repr=False)
    observed_at: int


class TrustedEvidence(Protocol):
    def login_for(self, profile: ProfileKey) -> Sequence[LoginEvidence]: ...
    def bindings_for(self, login: str) -> Sequence[LoginBinding]: ...


@dataclass(frozen=True)
class Candidate:
    account: str
    profile: ChildProfile = field(repr=False)
    proof: Mapping[str, object] = field(repr=False)


@dataclass(frozen=True)
class BoundCandidate:
    candidate: Candidate
    profile_key: ProfileKey
    login: str = field(repr=False)
    scope_digest: str = field(repr=False)
    observed_at: int


@dataclass(frozen=True)
class BindResult:
    admitted: tuple[BoundCandidate, ...] = field(repr=False)
    excluded: tuple[tuple[str, int], ...]


def _directory_id(value: object) -> tuple[int, int] | None:
    path = _clean_abs_path(value)
    if path is None:
        return None
    try:
        info = os.lstat(path)
        if not stat.S_ISDIR(info.st_mode):
            return None
        resolved = path.resolve(strict=True)
        if resolved == Path("/") or not os.path.samestat(info, os.lstat(resolved)):
            return None
        return info.st_dev, info.st_ino
    except (OSError, RuntimeError, ValueError):
        return None


def measure_profile(profile: object) -> ProfileKey | Refusal:
    if not isinstance(profile, ChildProfile):
        return Refusal("invalid-profile")
    home = _directory_id(profile.home)
    grok_home = _directory_id(profile.grok_home)
    if home is None or grok_home is None or home == grok_home:
        return Refusal("profile-not-isolated")
    return ProfileKey(home, grok_home)


def _json_value(value: object) -> object:
    if isinstance(value, Mapping):
        result = {}
        for key, item in value.items():
            if type(key) is not str:
                raise ValueError("invalid-proof")
            result[key] = _json_value(item)
        return result
    if isinstance(value, (list, tuple)):
        return [_json_value(item) for item in value]
    if value is None or type(value) in (str, int, float, bool):
        return value
    raise ValueError("invalid-proof")


def _scoped_proof(
    proof: Mapping[str, object], repo: str, environment_name: str, model: str,
) -> tuple[dict[str, object], str]:
    snapshot = _json_value(proof)
    if not isinstance(snapshot, dict):
        raise ValueError("invalid-proof")
    scope = {
        "provider": PROVIDER,
        "repo": repo,
        "environment_fingerprint": environment_fingerprint(PROVIDER, environment_name),
        "model": model,
        "proof": snapshot,
    }
    encoded = json.dumps(scope, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return snapshot, hashlib.sha256(encoded.encode()).hexdigest()


def scope_digest(proof: Mapping[str, object], *, repo: str, environment_name: str, model: str) -> str:
    _, digest = _scoped_proof(proof, repo, environment_name, model)
    return digest


def _sequence_len(value: object) -> int | None:
    if not isinstance(value, Sequence) or isinstance(value, (str, bytes)):
        return None
    length = len(value)
    return length if length >= 0 else None


def _trimmed(value: object) -> bool:
    return isinstance(value, str) and bool(value) and value == value.strip()


def _fresh(observed_at: int, now: float, max_age: float) -> bool:
    return _finite(observed_at) and 0 <= now - observed_at <= max_age


def _collect_login_bindings(
    bindings_for: Callable[[str], Sequence[LoginBinding]],
    login: str,
    now: float,
    max_age: float,
    logins: dict[str, set[str]],
) -> list[LoginBinding] | Refusal:
    valid: list[LoginBinding] = []
    observed = 0
    try:
        raw_bindings = bindings_for(login)
        declared_bindings = _sequence_len(raw_bindings)
        if declared_bindings is None:
            return Refusal("changed-sign-in")
        for binding in raw_bindings:
            observed += 1
            if (
                isinstance(binding, LoginBinding)
                and binding.login == login
                and _trimmed(binding.account)
                and _trimmed(binding.scope_digest)
                and type(binding.observed_at) is int
            ):
                if _fresh(binding.observed_at, now, max_age):
                    logins[binding.account].add(login)
                valid.append(binding)
        if declared_bindings == 0 or observed != declared_bindings or len(raw_bindings) != declared_bindings:
            return Refusal("changed-sign-in")
    except Exception:
        return Refusal("changed-sign-in")
    if len(valid) != declared_bindings:
        return Refusal("changed-sign-in")
    return valid


def _collect_bindings(
    evidence: TrustedEvidence | None, key: ProfileKey, now: float, max_age: float, logins: dict[str, set[str]],
) -> tuple[int, Sequence[LoginBinding]] | Refusal:
    try:
        login_for = getattr(evidence, "login_for", None)
        bindings_for = getattr(evidence, "bindings_for", None)
    except Exception:
        return Refusal("unbound")
    if not callable(login_for) or not callable(bindings_for):
        return Refusal("unbound")

    records: list[LoginEvidence] = []
    fresh_logins: list[str] = []
    declared_records: int | None = None
    observed = 0
    incomplete = False
    swapped = False
    try:
        raw_records = login_for(key)
        declared_records = _sequence_len(raw_records)
        if declared_records is None:
            return Refusal("unbound")
        for record in raw_records:
            observed += 1
            if isinstance(record, LoginEvidence) and _trimmed(record.login) and type(record.observed_at) is int:
                records.append(record)
                if record.profile != key:
                    swapped = True
                elif _fresh(record.observed_at, now, max_age) and record.login not in fresh_logins:
                    fresh_logins.append(record.login)
        if declared_records == 0 or observed != declared_records or len(raw_records) != declared_records:
            incomplete = True
    except Exception:
        incomplete = True

    if incomplete or len(records) != declared_records:
        login_refusal: Refusal | None = Refusal("unbound")
    elif swapped:
        login_refusal = Refusal("swapped-profile")
    elif len({r.login for r in records}) != 1:
        login_refusal = Refusal("ambiguous-alias")
    elif not all(_fresh(item.observed_at, now, max_age) for item in records):
        login_refusal = Refusal("stale-binding")
    else:
        login_refusal = None

    if login_refusal is not None:
        for login in fresh_logins:
            _collect_login_bindings(bindings_for, login, now, max_age, logins)
        return login_refusal

    bindings = _collect_login_bindings(bindings_for, records[0].login, now, max_age, logins)
    if isinstance(bindings, Refusal):
        return bindings
    return min(item.observed_at for item in records), bindings


def trusted_identity(evidence: TrustedEvidence | None, profile: ProfileKey) -> tuple[str, str] | None:
    """Return the login digest and account that trusted evidence names for the profile, or None unless both are unique.

    It is for control of a run already sent, so it accepts evidence of any age.
    """
    collected = _collect_bindings(evidence, profile, math.inf, math.inf, defaultdict(set))
    if isinstance(collected, Refusal):
        return None
    identities = {(login_digest(item.login), item.account) for item in collected[1]}
    return identities.pop() if len(identities) == 1 else None


def _candidate_scope(
    candidate: Candidate, request: PinRequest, target: LaunchTarget,
) -> tuple[dict[str, object], str] | Refusal:
    if not _valid_account(candidate.account):
        return Refusal("invalid-candidate")
    issue = _target_issue(target)
    if issue:
        return issue
    if not isinstance(request, PinRequest) or not _non_empty_str(request.model):
        return Refusal("missing-pin")
    assert isinstance(request.model, str)
    try:
        return _scoped_proof(candidate.proof, target.repo, target.environment_name, request.model)
    except (TypeError, ValueError, RecursionError, LookupError):
        return Refusal("invalid-proof")


def _bind_one(
    candidate: Candidate, request: PinRequest, target: LaunchTarget, evidence: TrustedEvidence | None,
    now: float, max_age: float, logins: dict[str, set[str]], saved_account: str | None,
) -> BoundCandidate | Refusal:
    if not isinstance(candidate, Candidate):
        return Refusal("invalid-candidate")
    if not isinstance(target, LaunchTarget):
        return Refusal("invalid-target")
    target = replace(target, account=candidate.account)
    key = measure_profile(candidate.profile)
    if isinstance(key, Refusal):
        return key
    if not _finite(now) or not _finite(max_age) or max_age < 0:
        return Refusal("stale-binding")
    scope = _candidate_scope(candidate, request, target)
    collected = _collect_bindings(evidence, key, now, max_age, logins)
    if isinstance(scope, Refusal):
        return scope
    if isinstance(collected, Refusal):
        return collected
    snapshot, digest = scope
    login_observed_at, bindings = collected
    if len({b.account for b in bindings}) != 1:
        return Refusal("ambiguous-alias")
    if bindings[0].account != candidate.account:
        return Refusal("swapped-profile")
    matching = [b for b in bindings if b.scope_digest == digest]
    if not matching:
        return Refusal("proof-mismatch")
    if not all(_fresh(item.observed_at, now, max_age) for item in matching):
        return Refusal("stale-binding")
    try:
        proof = _proof_issue(snapshot, target, now, saved_account)
    except OverflowError:
        return Refusal("stale")
    if isinstance(proof, Refusal):
        return proof
    pin = _pin_issue(request, proof.listing_by_name, target)
    if isinstance(pin, Refusal):
        return pin
    observed_at = min(login_observed_at, *(item.observed_at for item in matching))
    return BoundCandidate(replace(candidate, proof=snapshot), key, bindings[0].login, digest, observed_at)


def eligible_pins(
    candidate: object, pins: Sequence[PinRequest], now: float, cli_params: frozenset[str]
) -> tuple[PinRequest, ...] | Refusal:
    """Return the pins the candidate's own proof includes, without reading its profile, login or account state."""
    if not isinstance(candidate, Candidate) or not _valid_account(candidate.account):
        return Refusal("invalid-candidate")
    target = LaunchTarget("", "", "", "", candidate.account, "", frozenset(pin.model or "" for pin in pins), cli_params)
    try:
        proof = _proof_issue(candidate.proof, target, now)
    except OverflowError:
        return Refusal("stale")
    if isinstance(proof, Refusal):
        return proof
    issues = {pin: _pin_issue(pin, proof.listing_by_name, target) for pin in pins}
    eligible = tuple(pin for pin, issue in issues.items() if not isinstance(issue, Refusal))
    return eligible or next((issue for issue in issues.values() if isinstance(issue, Refusal)), Refusal("missing-pin"))


def bind(
    candidates: Sequence[Candidate],
    request: PinRequest,
    target: LaunchTarget,
    evidence: TrustedEvidence | None,
    now: int | float,
    *,
    max_age_seconds: float = DEFAULT_MAX_AGE_SECONDS,
    saved_account: str | None = None,
) -> BindResult:
    excluded: Counter[str] = Counter()
    verified = []
    logins: dict[str, set[str]] = defaultdict(set)
    for candidate in candidates:
        result = _bind_one(candidate, request, target, evidence, now, max_age_seconds, logins, saved_account)
        if isinstance(result, Refusal):
            excluded[_bounded(result.code)] += 1
        else:
            verified.append(result)

    admitted = []
    for result in verified:
        if len(logins[result.candidate.account]) > 1:
            excluded["ambiguous-alias"] += 1
        else:
            admitted.append(result)
    return BindResult(tuple(admitted), tuple(sorted(excluded.items())))


@dataclass(frozen=True, repr=False)
class SelectedScope:
    """``login_observed_at`` is the oldest login or binding observation the selection relied on."""

    login_digest: str
    subscription_scope_digest: str
    login_observed_at: int


def login_digest(login: str) -> str:
    return hashlib.sha256(json.dumps(login).encode()).hexdigest()


def _selected_scope(bound: BoundCandidate, launch: LaunchPlan) -> SelectedScope:
    # bind() already authenticated the entire snapshot including observed_at.
    # Only the observation clock can advance without changing this qualification.
    proof = dict(bound.candidate.proof)
    proof.pop("observed_at")
    lane = launch.lane
    assert lane.model is not None
    return SelectedScope(
        login_digest(bound.login),
        scope_digest(
            {"base_ref": lane.base_ref, "subscription": proof}, repo=lane.repo,
            environment_name=lane.environment_name, model=lane.model,
        ),
        bound.observed_at,
    )


@dataclass(frozen=True)
class Selection:
    plan: LaunchPlan
    order: tuple[LaunchPlan, ...] = field(repr=False)
    scope: SelectedScope = field(repr=False)
    excluded: tuple[tuple[str, int], ...] = ()
    scopes: tuple[SelectedScope, ...] = field(default=(), repr=False)


@dataclass(frozen=True)
class NoSelection:
    reason: str
    excluded: tuple[tuple[str, int], ...]


def _state_issue(state: object) -> str | None:
    if not isinstance(state, AccountState):
        return "missing-state"
    placed = state.last_placed_at
    if not (
        all(type(flag) is bool for flag in (state.signed_in, state.paused, state.limited))
        and _finite(state.score)
        and all(type(n) is int and n >= 0 for n in (state.running, state.recent_placements))
        and isinstance(placed, tuple) and len(placed) == 2 and _finite(placed[0]) and type(placed[1]) is int
    ):
        return "invalid-state"
    if not state.signed_in:
        return "signed-out"
    if state.paused:
        return "paused"
    if state.limited:
        return "exhausted"
    return None


def _read_states(states: AccountStateReader | None, accounts: Sequence[str]) -> dict[str, object]:
    if not callable(states):
        return {}
    try:
        raw = states(list(accounts))
        if not isinstance(raw, Mapping):
            return {}
        return {account: raw.get(account) for account in accounts}
    except Exception:
        return {}


def _planned_profile(launch: LaunchPlan) -> ProfileKey | Refusal:
    env = dict(launch.env)
    return measure_profile(ChildProfile(env["HOME"], env["GROK_HOME"]))


def whoami_gate(read: Callable[[ProfileKey], tuple[int, bytes]]) -> Gate:
    """Veto an unavailable CLI login without granting identity, spend or launch authority.

    The caller supplies a fresh exit code and bounded JSON stdout from the
    isolated profile. Use the gate during selection and again before sending.
    """
    def check(launch: LaunchPlan) -> Refusal | None:
        key = _planned_profile(launch)
        if isinstance(key, Refusal):
            return key
        try:
            code, raw = read(key)
        except Exception:
            return Refusal("invalid-state")
        if _planned_profile(launch) != key:
            return Refusal("swapped-profile")
        return _status_issue(code, raw)
    return check


def signed_in(code: int, raw: bytes) -> bool:
    """Accept only a bounded authenticated status from the isolated CLI profile."""
    return _status_issue(code, raw) is None


def _status_issue(code: int, raw: bytes) -> Refusal | None:
    if type(code) is not int or code != 0 or type(raw) is not bytes or len(raw) > 65536:
        return Refusal("invalid-state")
    try:
        data = parse_proof_json(raw.decode("utf-8"))
        if isinstance(data, Refusal):
            return Refusal("invalid-state")
        # The standard decoder also accepts non-finite numbers in extra fields.
        json.dumps(data, allow_nan=False)
    except (ValueError, RecursionError):
        return Refusal("invalid-state")
    status, active = data.get("status"), data.get("isAuthenticated")
    if status == "unauthenticated" and active is False:
        return Refusal("signed-out")
    if status != "authenticated" or active is not True:
        return Refusal("invalid-state")
    return None


def worker_states(
    candidates: Sequence[Candidate],
    states: AccountStateReader | None,
    read_status: Callable[[ProfileKey], tuple[int, bytes]],
) -> AccountStateReader:
    """Use worker policy and a fresh CLI status for each otherwise eligible subscription."""
    profiles: dict[str, ChildProfile] = {}
    expected: dict[str, ProfileKey | Refusal] = {}
    for item in candidates:
        if item.account in expected:
            expected[item.account] = Refusal("ambiguous-alias")
            continue
        profiles[item.account] = item.profile
        expected[item.account] = measure_profile(item.profile)

    def read(accounts: Sequence[str]) -> Mapping[str, AccountState]:
        names = [name for name in accounts if isinstance(expected.get(name), ProfileKey)]
        current = _read_states(states, names) if names else {}
        result: dict[str, AccountState] = {}
        for name in names:
            state = current.get(name)
            if not isinstance(state, AccountState):
                continue
            if _state_issue(state):
                result[name] = state
                continue
            key = expected[name]
            if not isinstance(key, ProfileKey) or measure_profile(profiles[name]) != key:
                continue
            try:
                issue = _status_issue(*read_status(key))
            except Exception:
                continue
            if measure_profile(profiles[name]) != key:
                continue
            if issue is None:
                result[name] = state
            elif issue.code == "signed-out":
                result[name] = replace(state, signed_in=False)
        return result

    return read


def select(
    candidates: Sequence[Candidate],
    request: PinRequest,
    target: LaunchTarget,
    now: int | float,
    checkout: CheckoutSpec | None,
    environ: Mapping[str, str] | None,
    *,
    evidence: TrustedEvidence | None,
    states: AccountStateReader | None,
    max_age_seconds: float = DEFAULT_MAX_AGE_SECONDS,
    post_gates: Sequence[Gate] = (),
    saved_account: str | None = None,
    allow_exhausted_saved: bool = False,
) -> Selection | NoSelection:
    """Plan every eligible candidate and rank them, ``saved_account`` first.

    ``allow_exhausted_saved`` keeps ``saved_account``, and no other account, eligible while it is exhausted. Set it
    only to control a run that account already sent, never for a new send. ``worker_states`` does not read an
    exhausted account's CLI login, so also pass ``whoami_gate`` in ``post_gates``.
    """
    if not candidates:
        return NoSelection("no-candidates", ())
    bound = bind(
        candidates, request, target, evidence, now, max_age_seconds=max_age_seconds, saved_account=saved_account
    )
    excluded = Counter(dict(bound.excluded))

    unique: dict[str, BoundCandidate] = {}
    for item in bound.admitted:
        if item.login in unique:
            excluded["duplicate-login"] += 1
        else:
            unique[item.login] = item

    read = _read_states(states, [item.candidate.account for item in unique.values()]) if unique else {}
    planned = []
    for index, item in enumerate(unique.values()):
        candidate = item.candidate
        state = read.get(candidate.account)
        issue = _state_issue(state)
        if issue == "exhausted" and allow_exhausted_saved is True and candidate.account == saved_account:
            issue = None
        if issue:
            excluded[_bounded(issue)] += 1
            continue
        assert isinstance(state, AccountState)
        result = plan(
            request, candidate.proof, replace(target, account=candidate.account), now, checkout,
            candidate.profile, environ, post_gates=post_gates, saved_account=saved_account,
        )
        if isinstance(result, Refusal):
            excluded[_bounded(result.code)] += 1
        else:
            planned.append((_rank(state, index), result, item))

    ranked = []
    for rank, result, bound_item in planned:
        if _planned_profile(result) != bound_item.profile_key:
            excluded["swapped-profile"] += 1
        else:
            ranked.append((rank, result, bound_item))

    summary = tuple(sorted(excluded.items()))
    if not ranked:
        return NoSelection("no-eligible-candidate", summary)
    # Only the account that already sent can match the lane's receipt, whatever its load is now.
    ranked.sort(key=lambda entry: (entry[1].account != saved_account, entry[0]))
    order = tuple(launch for _, launch, _ in ranked)
    scopes = tuple(_selected_scope(item, launch) for _, launch, item in ranked)
    return Selection(order[0], order, scopes[0], summary, scopes)
