from __future__ import annotations

import copy
import hashlib
import inspect
import json
import sqlite3
from contextlib import closing
from dataclasses import replace
from typing import Any

import pytest
import yaml

import lib.qa_mixed_policy
from lib.factory_md import QaAllocation, QaConfig, QaLane, QaRunner, parse_factory_md
from lib.qa_mixed_policy import (
    QaProfile,
    ReaderSupport,
    WorkerSupport,
    decide_mixed_qa_runner,
    read_saved_qa_mix,
    resolve_activation,
    stage_mixed_allocation,
)
from lib.qa_runner_policy import (
    ASSIGNMENT_SCHEMES,
    MAX_RECORD_LENGTH,
    MAX_REVISION,
    MAX_TOKEN_LENGTH,
    MAX_UNIT_LENGTH,
    POLICY_SCHEME,
    QaRunnerDecision,
    assignment_unit,
    decide_qa_runner,
    mixed_lane,
    parse_assignment_record,
    policy_version,
)
from lib.role_router import central_routing
from tests.test_qa_mixed_policy import OPT_IN, PROFILES, QA, READY, WEIGHTED, save_mix

CORPUS_REPO = "example/app"
CORPUS_SIZE = 10_000
CORPUS_TICKETS = tuple(str(i) for i in range(1, CORPUS_SIZE + 1))

_BASE_FRONT_MATTER: dict[str, Any] = {
    "base_branch": "main",
    "tickets": "github",
    "builder": {"harness": "claude"},
    "reviewer": {"harness": "codex"},
    "review": {"rounds": {"low": 1, "high": 3}, "verify": "none"},
    "ship": "merge",
    "skills": [],
}

_BOTH_RUNNERS_QA: dict[str, Any] = {
    "enabled": True,
    "gate": "report",
    "profile": "none",
    "runners": ["claude-cloud", "cursor-cloud"],
    "claude_cloud": {"environment": "qa-claude", "model": "claude-sonnet-4-6"},
    "cursor_cloud": {"environment": "qa-cursor"},
    "lane": {"boot": "echo boot", "base_url": "http://127.0.0.1:8080"},
}


def _role_entry(harness: str) -> dict[str, str]:
    if harness == "cursor":
        return {"harness": "cursor", "model": "claude-sonnet-4-6"}
    return {"harness": harness}


def _factory_md_text(
    *,
    runners: list[str] | None = None,
    weights: list[tuple[str, int]] | None = None,
    revision: int = 1,
    builder: str = "claude",
    reviewer: str = "codex",
    routing: dict[str, Any] | None = None,
) -> str:
    front = copy.deepcopy(_BASE_FRONT_MATTER)
    front["builder"] = _role_entry(builder)
    front["reviewer"] = _role_entry(reviewer)
    if routing is not None:
        front["routing"] = routing
    qa = copy.deepcopy(_BOTH_RUNNERS_QA)
    if runners is not None:
        qa["runners"] = list(runners)
        for runner_name in ("claude-cloud", "cursor-cloud"):
            if runner_name not in runners:
                qa.pop(runner_name.replace("-", "_"), None)
    if weights is not None:
        qa["allocation"] = {
            "revision": revision,
            "weights": [{"runner": runner, "weight": weight} for runner, weight in weights],
        }
    front["qa"] = qa
    raw = yaml.safe_dump(front, sort_keys=False)
    return f"---\n{raw}---\n"


def _parsed_qa(
    *,
    runners: list[str] | None = None,
    weights: list[tuple[str, int]] | None = None,
    revision: int = 1,
    builder: str = "claude",
    reviewer: str = "codex",
    routing: dict[str, Any] | None = None,
) -> QaConfig:
    config, findings = parse_factory_md(
        _factory_md_text(
            runners=runners,
            weights=weights,
            revision=revision,
            builder=builder,
            reviewer=reviewer,
            routing=routing,
        )
    )
    assert findings == [], findings
    assert config is not None
    assert config.qa is not None
    return config.qa


def test_no_allocation_returns_none() -> None:
    qa = _parsed_qa(weights=None)
    assert qa.allocation is None
    assert [r.name for r in qa.runners] == ["claude-cloud", "cursor-cloud"]
    assert decide_qa_runner(qa, CORPUS_REPO, "42") is None
    assert decide_qa_runner(None, CORPUS_REPO, "42") is None


@pytest.mark.parametrize(
    ("builder", "reviewer", "routing"),
    [
        ("cursor", "codex", None),
        ("codex", "gemini", {"budget": "medium"}),
        ("gemini", "cursor", {"budget": "medium"}),
    ],
    ids=["cursor-codex", "codex-gemini", "gemini-cursor"],
)
def test_harness_settings_never_select_a_runner(
    builder: str, reviewer: str, routing: dict[str, Any] | None
) -> None:
    assert decide_qa_runner(
        _parsed_qa(weights=None, builder=builder, reviewer=reviewer, routing=routing),
        CORPUS_REPO,
        "99",
    ) is None

    weights = [("claude-cloud", 95), ("cursor-cloud", 5)]
    baseline_alloc = _parsed_qa(weights=weights, builder="claude", reviewer="codex")
    alt_alloc = _parsed_qa(
        weights=weights, builder=builder, reviewer=reviewer, routing=routing
    )
    for ticket in CORPUS_TICKETS[:200]:
        assert decide_qa_runner(baseline_alloc, CORPUS_REPO, ticket) == decide_qa_runner(
            alt_alloc, CORPUS_REPO, ticket
        )


@pytest.mark.parametrize(
    ("weights", "expected_runner"),
    [
        ([("claude-cloud", 100), ("cursor-cloud", 0)], "claude-cloud"),
        ([("claude-cloud", 0), ("cursor-cloud", 100)], "cursor-cloud"),
    ],
    ids=["100-0-claude", "0-100-cursor"],
)
def test_zero_and_full_weight_are_exact(
    weights: list[tuple[str, int]], expected_runner: str
) -> None:
    qa = _parsed_qa(weights=weights)
    counts = {"claude-cloud": 0, "cursor-cloud": 0}
    for ticket in CORPUS_TICKETS:
        decision = decide_qa_runner(qa, CORPUS_REPO, ticket)
        assert decision is not None
        counts[decision.selected] += 1
    other = "cursor-cloud" if expected_runner == "claude-cloud" else "claude-cloud"
    assert counts[expected_runner] == CORPUS_SIZE
    assert counts[other] == 0


def test_95_5_share_within_two_points() -> None:
    qa = _parsed_qa(weights=[("claude-cloud", 95), ("cursor-cloud", 5)])
    first_pass = [decide_qa_runner(qa, CORPUS_REPO, ticket) for ticket in CORPUS_TICKETS]
    second_pass = [decide_qa_runner(qa, CORPUS_REPO, ticket) for ticket in CORPUS_TICKETS]
    assert first_pass == second_pass
    assert all(isinstance(item, QaRunnerDecision) for item in first_pass)

    claude_share = sum(1 for item in first_pass if item and item.selected == "claude-cloud") / CORPUS_SIZE
    cursor_share = sum(1 for item in first_pass if item and item.selected == "cursor-cloud") / CORPUS_SIZE
    assert abs(claude_share - 0.95) <= 0.02
    assert abs(cursor_share - 0.05) <= 0.02


def test_50_50_share_within_two_points() -> None:
    qa = _parsed_qa(weights=[("claude-cloud", 50), ("cursor-cloud", 50)])
    first_pass = [decide_qa_runner(qa, CORPUS_REPO, ticket) for ticket in CORPUS_TICKETS]
    second_pass = [decide_qa_runner(qa, CORPUS_REPO, ticket) for ticket in CORPUS_TICKETS]
    assert first_pass == second_pass

    claude_share = sum(1 for item in first_pass if item and item.selected == "claude-cloud") / CORPUS_SIZE
    cursor_share = sum(1 for item in first_pass if item and item.selected == "cursor-cloud") / CORPUS_SIZE
    assert abs(claude_share - 0.50) <= 0.02
    assert abs(cursor_share - 0.50) <= 0.02


@pytest.mark.parametrize(
    ("claude_weight", "cursor_weight"),
    [(95, 5), (50, 50)],
    ids=["95-5", "50-50"],
)
def test_reversed_runner_and_weight_order_gives_same_assignments(
    claude_weight: int, cursor_weight: int
) -> None:
    forward = _parsed_qa(
        runners=["claude-cloud", "cursor-cloud"],
        weights=[("claude-cloud", claude_weight), ("cursor-cloud", cursor_weight)],
    )
    reversed_parsed = _parsed_qa(
        runners=["cursor-cloud", "claude-cloud"],
        weights=[("cursor-cloud", cursor_weight), ("claude-cloud", claude_weight)],
    )
    direct_reversed = QaConfig(
        runners=(
            QaRunner(name="cursor-cloud", environment="qa-cursor"),
            QaRunner(name="claude-cloud", environment="qa-claude", model="claude-sonnet-4-6"),
        ),
        lane=QaLane(boot="echo boot", base_url="http://127.0.0.1:8080"),
        profile="none",
        allocation=QaAllocation(
            revision=1,
            weights=(("cursor-cloud", cursor_weight), ("claude-cloud", claude_weight)),
        ),
    )

    for ticket in CORPUS_TICKETS:
        a = decide_qa_runner(forward, CORPUS_REPO, ticket)
        b = decide_qa_runner(reversed_parsed, CORPUS_REPO, ticket)
        c = decide_qa_runner(direct_reversed, CORPUS_REPO, ticket)
        assert a is not None
        assert a == b
        assert a == c


def test_single_cloud_runner_allocation_always_selects_that_runner() -> None:
    qa = _parsed_qa(runners=["cursor-cloud"], weights=[("cursor-cloud", 1)])
    for ticket in CORPUS_TICKETS[:200]:
        decision = decide_qa_runner(qa, CORPUS_REPO, ticket)
        assert decision is not None
        assert decision.selected == "cursor-cloud"


def test_stable_across_calls_and_reparse() -> None:
    text = _factory_md_text(weights=[("claude-cloud", 50), ("cursor-cloud", 50)], revision=2)
    first, first_findings = parse_factory_md(text)
    second, second_findings = parse_factory_md(text)
    assert first_findings == [] and second_findings == []
    assert first is not None and first.qa is not None
    assert second is not None and second.qa is not None

    for ticket in CORPUS_TICKETS[:200]:
        d1 = decide_qa_runner(first.qa, CORPUS_REPO, ticket)
        d2 = decide_qa_runner(second.qa, CORPUS_REPO, ticket)
        assert d1 == d2
        assert d1 is not None
        assert d1.revision == 2
        assert d1.policy_version.startswith(f"{POLICY_SCHEME}:r2:")
        assert len(d1.assignment_id) == 16
        assert all(ch in "0123456789abcdef" for ch in d1.assignment_id)


def test_attempts_share_a_unit() -> None:
    params = tuple(inspect.signature(decide_qa_runner).parameters)
    assert params == ("qa", "repo", "ticket")
    for forbidden in ("attempt", "head", "round", "job_id", "outcome", "now", "clock"):
        assert forbidden not in params

    qa = _parsed_qa(weights=[("claude-cloud", 50), ("cursor-cloud", 50)])
    decision = decide_qa_runner(qa, "  Example/App  ", " 5918 ")
    assert decision is not None
    assert decision.unit == "example/app#5918"
    assert assignment_unit("Example/App", "5918") == "example/app#5918"
    assert decide_qa_runner(qa, "example/app", "5918") == decision


def test_projects_are_separate_populations() -> None:
    qa = _parsed_qa(weights=[("claude-cloud", 50), ("cursor-cloud", 50)])
    sample = CORPUS_TICKETS[:500]
    project_a = [decide_qa_runner(qa, "example/app", ticket) for ticket in sample]
    project_b = [decide_qa_runner(qa, "other/app", ticket) for ticket in sample]

    assert [d.selected for d in project_a if d] != [d.selected for d in project_b if d]
    assert [d.assignment_id for d in project_a if d] != [d.assignment_id for d in project_b if d]
    assert all(d and d.unit.startswith("example/app#") for d in project_a)
    assert all(d and d.unit.startswith("other/app#") for d in project_b)


def test_revision_bump_changes_policy_version() -> None:
    qa_r1 = _parsed_qa(weights=[("claude-cloud", 50), ("cursor-cloud", 50)], revision=1)
    qa_r2 = _parsed_qa(weights=[("claude-cloud", 50), ("cursor-cloud", 50)], revision=2)
    assert qa_r1.allocation is not None and qa_r2.allocation is not None

    v1 = policy_version(qa_r1.allocation)
    v2 = policy_version(qa_r2.allocation)
    assert v1 != v2
    assert v1.startswith(f"{POLICY_SCHEME}:r1:")
    assert v2.startswith(f"{POLICY_SCHEME}:r2:")
    assert v1.rsplit(":", 1)[1] == v2.rsplit(":", 1)[1]

    sample = CORPUS_TICKETS[:500]
    d1 = [decide_qa_runner(qa_r1, CORPUS_REPO, ticket) for ticket in sample]
    d2 = [decide_qa_runner(qa_r2, CORPUS_REPO, ticket) for ticket in sample]
    assert [d.selected for d in d1 if d] != [d.selected for d in d2 if d]
    assert all(a and b and a.assignment_id != b.assignment_id for a, b in zip(d1, d2))


@pytest.mark.parametrize(
    ("repo", "ticket"),
    [
        ("", "1"),
        ("example", "1"),
        ("example/app#extra", "1"),
        ("example/app\n", "1"),
        ("example/app", ""),
        ("example/app", "   "),
        ("example/app", "12\x003"),
        ("example/app", "12\n3"),
        ("example/app", "12 3"),
        ("example/app", "x" * MAX_UNIT_LENGTH),
    ],
)
def test_invalid_unit_inputs_raise_value_error(repo: str, ticket: str) -> None:
    with pytest.raises(ValueError):
        assignment_unit(repo, ticket)


def test_direct_invalid_qa_allocation_configs_raise_value_error() -> None:
    lane = QaLane(boot="echo boot", base_url="http://127.0.0.1:8080")
    cloud = (
        QaRunner(name="claude-cloud", environment="qa-claude"),
        QaRunner(name="cursor-cloud", environment="qa-cursor"),
    )

    with pytest.raises(ValueError, match="shootout"):
        decide_qa_runner(
            QaConfig(
                runners=cloud,
                lane=lane,
                profile="none",
                shootout=True,
                allocation=QaAllocation(revision=1, weights=(("claude-cloud", 50), ("cursor-cloud", 50))),
            ),
            CORPUS_REPO,
            "1",
        )

    with pytest.raises(ValueError, match="local-docker"):
        decide_qa_runner(
            QaConfig(
                runners=(cloud[0], QaRunner(name="local-docker", environment="qa-local")),
                lane=lane,
                profile="none",
                allocation=QaAllocation(revision=1, weights=(("claude-cloud", 50), ("local-docker", 50))),
            ),
            CORPUS_REPO,
            "1",
        )

    with pytest.raises(ValueError, match="sum"):
        decide_qa_runner(
            QaConfig(
                runners=cloud,
                lane=lane,
                profile="none",
                allocation=QaAllocation(revision=1, weights=(("claude-cloud", 0), ("cursor-cloud", 0))),
            ),
            CORPUS_REPO,
            "1",
        )


def test_decision_carries_requested_distribution_and_runner_restrictions() -> None:
    qa = _parsed_qa(weights=[("claude-cloud", 95), ("cursor-cloud", 5)], revision=3)
    for ticket in CORPUS_TICKETS[:200]:
        decision = decide_qa_runner(qa, CORPUS_REPO, ticket)
        assert decision is not None
        assert decision.requested == (("claude-cloud", 95), ("cursor-cloud", 5))
        by_name = {runner.name: runner for runner in qa.runners}
        selected = by_name[decision.selected]
        assert (decision.environment, decision.model) == (selected.environment, selected.model)
        assert decision.fallbacks == tuple(
            runner for name, runner in sorted(by_name.items()) if name != decision.selected
        )


def test_zero_weight_runner_is_never_selected_but_stays_an_eligible_fallback() -> None:
    qa = _parsed_qa(weights=[("claude-cloud", 100), ("cursor-cloud", 0)])
    for ticket in CORPUS_TICKETS[:200]:
        decision = decide_qa_runner(qa, CORPUS_REPO, ticket)
        assert decision is not None
        assert decision.selected == "claude-cloud"
        assert decision.environment == "qa-claude"
        assert decision.model == "claude-sonnet-4-6"
        assert decision.fallbacks == (
            QaRunner(name="cursor-cloud", environment="qa-cursor", model=None),
        )


def test_single_runner_decision_has_no_fallbacks() -> None:
    qa = _parsed_qa(runners=["cursor-cloud"], weights=[("cursor-cloud", 1)])
    decision = decide_qa_runner(qa, CORPUS_REPO, "7")
    assert decision is not None
    assert decision.fallbacks == ()
    assert decision.requested == (("cursor-cloud", 1),)


def test_record_is_a_bounded_json_safe_reconciliation_payload() -> None:
    qa = _parsed_qa(weights=[("claude-cloud", 0), ("cursor-cloud", 100)], revision=2)
    decision = decide_qa_runner(qa, CORPUS_REPO, "5919")
    assert decision is not None
    record = decision.record()
    assert record == {
        "policy_version": decision.policy_version,
        "revision": 2,
        "assignment_id": decision.assignment_id,
        "unit": "example/app#5919",
        "requested": [
            {"runner": "claude-cloud", "weight": 0},
            {"runner": "cursor-cloud", "weight": 100},
        ],
        "selected": {"runner": "cursor-cloud", "environment": "qa-cursor", "model": None},
        "fallbacks": [
            {"runner": "claude-cloud", "environment": "qa-claude", "model": "claude-sonnet-4-6"},
        ],
    }
    assert json.loads(json.dumps(record)) == record
    assert len(json.dumps(record)) <= MAX_RECORD_LENGTH


@pytest.mark.parametrize(
    "runner",
    [
        QaRunner(name="claude-cloud", environment="e" * 65),
        QaRunner(name="claude-cloud", environment="qa-claude", model="m" * 65),
        QaRunner(name="claude-cloud", environment="qa claude"),
        QaRunner(name="claude-cloud", environment="qa-claude", model="sk\n"),
    ],
    ids=["long-environment", "long-model", "spaced-environment", "control-model"],
)
def test_unsafe_runner_restrictions_raise_value_error(runner: QaRunner) -> None:
    qa = QaConfig(
        runners=(runner,),
        lane=QaLane(boot="echo boot", base_url="http://127.0.0.1:8080"),
        profile="none",
        allocation=QaAllocation(revision=1, weights=(("claude-cloud", 1),)),
    )
    with pytest.raises(ValueError, match="claude-cloud"):
        decide_qa_runner(qa, CORPUS_REPO, "1")


def test_record_stays_bounded_at_maximum_field_lengths() -> None:
    token = "t" * MAX_TOKEN_LENGTH
    qa = QaConfig(
        runners=(
            QaRunner(name="claude-cloud", environment=token, model=token),
            QaRunner(name="cursor-cloud", environment=token, model=token),
        ),
        lane=QaLane(boot="echo boot", base_url="http://127.0.0.1:8080"),
        profile="none",
        allocation=QaAllocation(
            revision=10**9, weights=(("claude-cloud", 100), ("cursor-cloud", 100))
        ),
    )
    ticket = "9" * (MAX_UNIT_LENGTH - len(CORPUS_REPO) - 1)
    decision = decide_qa_runner(qa, CORPUS_REPO, ticket)
    assert decision is not None
    assert len(decision.unit) == MAX_UNIT_LENGTH
    assert len(json.dumps(decision.record())) <= MAX_RECORD_LENGTH


def _two_runner_qa(revision: int, token: str = "qa") -> QaConfig:
    return QaConfig(
        runners=(
            QaRunner(name="claude-cloud", environment=token, model=token),
            QaRunner(name="cursor-cloud", environment=token, model=token),
        ),
        lane=QaLane(boot="echo boot", base_url="http://127.0.0.1:8080"),
        profile="none",
        allocation=QaAllocation(revision=revision, weights=(("claude-cloud", 1), ("cursor-cloud", 1))),
    )


@pytest.mark.parametrize("revision", [MAX_REVISION + 1, 10**200])
def test_revision_above_the_bound_is_refused(revision: int) -> None:
    qa = _two_runner_qa(revision)
    with pytest.raises(ValueError, match="revision"):
        decide_qa_runner(qa, CORPUS_REPO, "1")
    with pytest.raises(ValueError, match="revision"):
        policy_version(qa.allocation)


def test_record_at_the_revision_bound_fits_the_serialized_limit() -> None:
    qa = _two_runner_qa(MAX_REVISION, token="t" * MAX_TOKEN_LENGTH)
    ticket = "9" * (MAX_UNIT_LENGTH - len(CORPUS_REPO) - 1)
    decision = decide_qa_runner(qa, CORPUS_REPO, ticket)
    assert decision is not None
    assert len(json.dumps(decision.record())) <= MAX_RECORD_LENGTH


@pytest.mark.parametrize(
    "ticket",
    ["https://example.org", "0", "01", "ABC-0", "abc_1", "-1", "ABC-", "5919?x=1", "a/b", "#1"],
)
def test_ticket_outside_the_ticket_id_format_is_refused(ticket: str) -> None:
    with pytest.raises(ValueError):
        assignment_unit(CORPUS_REPO, ticket)
    with pytest.raises(ValueError):
        decide_qa_runner(_two_runner_qa(1), CORPUS_REPO, ticket)


@pytest.mark.parametrize("ticket", ["5919", "ENG-42", "ab1-7"])
def test_ticket_in_the_ticket_id_format_is_accepted(ticket: str) -> None:
    assert assignment_unit(CORPUS_REPO, ticket) == f"{CORPUS_REPO}#{ticket}"


def test_record_over_the_serialized_limit_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    import lib.qa_runner_policy as policy

    qa = _two_runner_qa(1)
    record = decide_qa_runner(qa, CORPUS_REPO, "1").record()
    monkeypatch.setattr(policy, "MAX_RECORD_LENGTH", len(json.dumps(record)) - 1)
    with pytest.raises(ValueError, match="record exceeds"):
        decide_qa_runner(qa, CORPUS_REPO, "1")


QUALIFIED = tuple(replace(r, qualification=f"hq-{r.provider}-1") for r in READY)
READERS = tuple(ReaderSupport(name, frozenset(ASSIGNMENT_SCHEMES)) for name in ("dispatch", "qa-worker", "explainer"))
WORKERS = (
    WorkerSupport("claude-cloud", frozenset({("claude-opus-5-5", None)})),
    WorkerSupport("cursor-cloud", frozenset({("grok-4.7-xhigh", "high")})),
    WorkerSupport("gemini-trial", frozenset({("gemini-4-neon-low", None)})),
)
NOW = 160.0
_REQUESTED = [
    {"runner": "claude-cloud", "weight": 30}, {"runner": "cursor-cloud", "weight": 40},
    {"runner": "gemini-cloud", "weight": 30},
]
_LANES = {
    "claude-cloud": (
        {"provider": "claude-cloud", "harness": "claude", "model": "claude-opus-5-5", "effort": "medium"},
        {"runner": "claude-cloud", "environment": "ci", "model": "claude-opus-5-5", "effort": None,
         "effort_kind": "omitted"},
        [{"runner": "cursor-cloud", "environment": "web", "model": None}],
    ),
    "cursor-cloud": (
        {"provider": "cursor-cloud", "harness": "cursor", "model": "grok-4.7-xhigh", "effort": "high"},
        {"runner": "cursor-cloud", "environment": "web", "model": "grok-4.7-xhigh", "effort": "high",
         "effort_kind": "sent"},
        [{"runner": "claude-cloud", "environment": "ci", "model": None}],
    ),
    "gemini-cloud": (
        {"provider": "gemini-cloud", "harness": "gemini", "model": "gemini-4-neon", "effort": "low"},
        {"runner": "gemini-trial", "environment": "ci", "model": "gemini-4-neon-low", "effort": None,
         "effort_kind": "pinned"},
        [{"runner": "cursor-cloud", "environment": "web", "model": None},
         {"runner": "claude-cloud", "environment": "ci", "model": None}],
    ),
}


@pytest.fixture
def activation(tmp_path):
    return dict(
        repo="Org/Repo", qa=QA, saved_mix=save_mix(tmp_path / "qa.db"), opt_in=OPT_IN, readiness=QUALIFIED,
        readers=READERS, workers=WORKERS, now=NOW,
    )


def _resolve(inputs, ticket="1", **changes):
    return resolve_activation(**(inputs | dict(ticket=ticket) | changes))


@pytest.mark.parametrize(("ticket", "provider", "draw", "assignment_id"), [
    ("1", "cursor-cloud", "a32fbb263eb6833d", "9be61156e8ac20f9"),
    ("2", "gemini-cloud", "c679cdad684cc951", "66028d7d6c4ab9b0"),
    ("3", "claude-cloud", "1bae1a2d20a1ac35", "6f1986108be61091"),
    ("APP-29", "claude-cloud", "2fdc00a8cdd0fad1", "345ff56843e7d0d8"),
])
def test_activate_1_resolve_activation_fixed_vectors(activation, ticket, provider, draw, assignment_id):
    result = _resolve(activation, f" {ticket} ")
    profile, selected, fallbacks = _LANES[provider]
    assert result.assignment_record == {
        "scheme": "qa-mixed-alloc/v1",
        "policy_version": "qa-mixed-alloc/v1:s1:r7:0a7f97812f695ffd",
        "assignment_id": assignment_id,
        "unit": f"org/repo#{ticket}",
        "draw": draw,
        "requested": _REQUESTED,
        "profile": profile,
        "selected": selected,
        "qualification": f"hq-{provider}-1",
        "fallbacks": fallbacks,
    }
    assert (result.status, result.runner, result.refusals) == ("mixed", selected["runner"], ())
    assert result.effective_gate == "block" and not result.gate_weakened
    staged = {k: activation[k] for k in ("repo", "qa", "saved_mix", "opt_in", "readiness")}
    candidate = stage_mixed_allocation(**staged).candidate
    assert result.candidate == candidate
    assert decide_mixed_qa_runner(candidate, "org/repo", ticket).selected == provider
    saved = activation["saved_mix"]
    reversed_inputs = dict(
        activation, readiness=QUALIFIED[::-1], readers=READERS[::-1], workers=WORKERS[::-1],
        saved_mix=replace(saved, shares=saved.shares[::-1], profiles=saved.profiles[::-1]),
    )
    assert json.dumps(_resolve(reversed_inputs, ticket).assignment_record) == json.dumps(result.assignment_record)


def test_activate_1_mixed_record_round_trips(activation):
    for ticket in map(str, range(1, 201)):
        record = _resolve(activation, ticket).assignment_record
        parsed = parse_assignment_record(json.loads(json.dumps(record)))
        assert json.dumps(parsed.record()) == json.dumps(record)
        assert parsed.scheme == "qa-mixed-alloc/v1"
        assert parsed.selected.runner == record["selected"]["runner"]
        assert (parsed.effort, parsed.effort_kind) == (record["selected"]["effort"], record["selected"]["effort_kind"])
    longest = dict(activation, readiness=tuple(replace(r, qualification="q" * MAX_TOKEN_LENGTH) for r in QUALIFIED))
    runners = set()
    for suffix in range(100, 130):
        ticket = str(suffix).rjust(MAX_UNIT_LENGTH - len("org/repo#"), "9")
        record = _resolve(longest, ticket).assignment_record
        runners.add(record["selected"]["runner"])
        assert len(record["unit"]) == MAX_UNIT_LENGTH
        assert len(json.dumps(record)) <= MAX_RECORD_LENGTH
        assert parse_assignment_record(record).record() == record
    assert runners == {"claude-cloud", "cursor-cloud", "gemini-trial"}


@pytest.mark.parametrize(
    "qa",
    [
        WEIGHTED,
        _parsed_qa(weights=[("claude-cloud", 30), ("cursor-cloud", 70)], revision=4),
        _parsed_qa(runners=["cursor-cloud"], weights=[("cursor-cloud", 1)]),
        _two_runner_qa(MAX_REVISION, token="t" * MAX_TOKEN_LENGTH),
    ],
    ids=["weighted", "parsed", "single", "max-tokens"],
)
def test_activate_1_legacy_record_reads_unchanged(qa):
    for ticket in map(str, range(1, 201)):
        decision = decide_qa_runner(qa, CORPUS_REPO, ticket)
        record = decision.record()
        parsed = parse_assignment_record(json.loads(json.dumps(record)))
        assert json.dumps(parsed.record()).encode() == json.dumps(record).encode()
        assert parsed.scheme == POLICY_SCHEME and parsed.profile is None
        assert (parsed.policy_version, parsed.assignment_id, parsed.unit, parsed.revision, parsed.requested) == (
            decision.policy_version, decision.assignment_id, decision.unit, decision.revision, decision.requested,
        )
        assert (parsed.selected.runner, parsed.selected.environment, parsed.selected.model) == (
            decision.selected, decision.environment, decision.model,
        )
        assert [(t.runner, t.environment, t.model) for t in parsed.fallbacks] == [
            (r.name, r.environment, r.model) for r in decision.fallbacks
        ]


def _gemini_record(activation):
    return _resolve(activation, "2").assignment_record


def _legacy_record():
    return decide_qa_runner(WEIGHTED, CORPUS_REPO, "1").record()


def test_mixed_lane_maps_each_effort_kind(activation):
    lanes = {}
    for ticket in ("1", "2", "3"):
        parsed = parse_assignment_record(_resolve(activation, ticket).assignment_record)
        lanes[parsed.selected.runner] = (parsed.effort_kind, mixed_lane(parsed))
    assert lanes == {
        "cursor-cloud": ("sent", ("web", "grok-4.7-xhigh", (("effort", "high"),))),
        "gemini-trial": ("pinned", ("ci", "gemini-4-neon-low", ())),
        "claude-cloud": ("omitted", ("ci", "claude-opus-5-5", ())),
    }
    cursor = json.loads(json.dumps(_resolve(activation, "1").assignment_record))
    cursor["selected"].update(effort=None, effort_kind="omitted")
    assert mixed_lane(parse_assignment_record(cursor)) == ("web", "grok-4.7-xhigh", ())
    assert mixed_lane(parse_assignment_record(_legacy_record())) is None


@pytest.mark.parametrize(("ticket", "selected"), [
    ("3", {"effort": "high", "effort_kind": "sent"}),
    ("3", {"effort_kind": "pinned"}),
    ("2", {"effort_kind": "omitted"}),
    ("2", {"effort": "low", "effort_kind": "sent"}),
    ("1", {"effort": None, "effort_kind": "pinned"}),
], ids=["claude-sent", "claude-pinned", "gemini-omitted", "gemini-sent", "cursor-pinned"])
def test_mixed_lane_refuses_an_unexpressible_effort_kind(activation, ticket, selected):
    record = json.loads(json.dumps(_resolve(activation, ticket).assignment_record))
    record["selected"].update(selected)
    assert mixed_lane(parse_assignment_record(record)) is None


@pytest.mark.parametrize("edit", [
    lambda r: r.update(policy_version="qa-alloc/v2" + r["policy_version"][len("qa-mixed-alloc/v1"):]),
    lambda r: r.update(scheme="qa-alloc/v1"),
    lambda r: r.pop("qualification"),
    lambda r: r.update(qualification=None),
    lambda r: r.update(extra=1),
    lambda r: r["selected"].update(effort="low"),
    lambda r: r["selected"].update(runner="claude-cloud"),
    lambda r: r["profile"].update(provider="codex-cloud"),
    lambda r: r.update(unit="Org/Repo#2"),
    lambda r: r.update(draw="xyz"),
    lambda r: r["fallbacks"].append({"runner": "gemini-trial", "environment": "ci", "model": None}),
    lambda r: r["fallbacks"][0].update(environment="e" * 1000),
], ids=[
    "unknown-scheme", "scheme-prefix-mismatch", "missing-key", "unqualified", "extra-key", "effort-without-sent",
    "lane-not-profile", "unknown-provider", "unnormalized-unit", "bad-draw", "trial-fallback", "oversize",
])
def test_activate_1_parser_rejects_foreign_mixed_records(activation, edit):
    record = json.loads(json.dumps(_gemini_record(activation)))
    edit(record)
    with pytest.raises(ValueError):
        parse_assignment_record(record)


@pytest.mark.parametrize("edit", [
    lambda r: r["selected"].update(runner="gemini-trial"),
    lambda r: r["fallbacks"][0].update(runner="gemini-trial"),
    lambda r: r.update(scheme="qa-alloc/v1"),
    lambda r: r.pop("assignment_id"),
    lambda r: r.update(revision=r["revision"] + 1),
    lambda r: r["requested"].append({"runner": "local-docker", "weight": 1}),
    lambda r: r["selected"].update(runner="local-docker"),
], ids=[
    "trial-selected", "trial-fallback", "mixed-key", "missing-key", "revision-drift", "local-requested",
    "local-selected",
])
def test_activate_1_parser_rejects_foreign_legacy_records(edit):
    record = _legacy_record()
    edit(record)
    with pytest.raises(ValueError):
        parse_assignment_record(record)


def test_activate_1_parser_rejects_non_records():
    for raw in (None, [], "qa-alloc/v1", {}, {"policy_version": 1}):
        with pytest.raises(ValueError):
            parse_assignment_record(raw)


def _project_md(qa: QaConfig) -> str:
    front = copy.deepcopy(_BASE_FRONT_MATTER)
    front["qa"] = {
        "enabled": True, "gate": qa.gate, "profile": qa.profile, "runners": [r.name for r in qa.runners],
        **{r.name.replace("-", "_"): {"environment": r.environment} for r in qa.runners},
        "lane": {"boot": qa.lane.boot, "base_url": qa.lane.base_url},
    }
    if qa.allocation is not None:
        front["qa"]["allocation"] = {
            "revision": qa.allocation.revision,
            "weights": [{"runner": runner, "weight": weight} for runner, weight in qa.allocation.weights],
        }
    return f"---\n{yaml.safe_dump(front, sort_keys=False)}---\n"


def _no_draw(*_args, **_kwargs):
    raise AssertionError("activation drew before refusing")


_REFUSALS = [
    ("stale-pin", lambda i: dict(saved_mix=replace(i["saved_mix"], version=2), opt_in=replace(OPT_IN, saved_version=1)),
     ("stale_mix", "saved_version")),
    ("mismatched-pin", lambda i: dict(opt_in=replace(OPT_IN, saved_version=2)), ("version_mismatch", "saved_version")),
    ("default-shares", lambda i: dict(saved_mix=replace(i["saved_mix"], shares_defaults=True)),
     ("missing_mix", "version")),
    ("stale-readiness", lambda i: dict(now=100 + 3600.5), ("stale_readiness", "readiness.recorded_at")),
    ("unqualified", lambda i: dict(readiness=(*QUALIFIED[:2], replace(QUALIFIED[2], qualification=None))),
     ("unqualified", "readiness.qualification")),
    ("malformed-qualification", lambda i: dict(readiness=(*QUALIFIED[:2], replace(QUALIFIED[2], qualification="a b"))),
     ("unqualified", "readiness.qualification")),
    ("no-readers", lambda i: dict(readers=()), ("incompatible_reader", "readers")),
    ("legacy-reader", lambda i: dict(readers=(*READERS[:2], ReaderSupport("old-worker", frozenset({POLICY_SCHEME})))),
     ("incompatible_reader", "readers")),
    ("no-gemini-worker", lambda i: dict(workers=WORKERS[:2]), ("incompatible_worker", "workers")),
    ("claude-worker-other-model", lambda i: dict(
        workers=(WorkerSupport("claude-cloud", frozenset({("claude-sonnet-5-5", None)})), *WORKERS[1:])),
     ("incompatible_worker", "workers")),
    ("cursor-worker-other-effort", lambda i: dict(
        workers=(WORKERS[0], WorkerSupport("cursor-cloud", frozenset({("grok-4.7-xhigh", "low")})), WORKERS[2])),
     ("incompatible_worker", "workers")),
    ("non-neon-gemini", lambda i: dict(
        saved_mix=replace(
            i["saved_mix"], profiles=(*PROFILES[:2], QaProfile("gemini-cloud", "gemini", "gemini-4-neon", "medium")),
        ),
        readiness=(*QUALIFIED[:2], replace(QUALIFIED[2], effort="medium"))), ("incompatible_worker", "workers")),
    ("duplicate-workers", lambda i: dict(workers=(*WORKERS, WORKERS[0])), ("ambiguous_precedence", "workers")),
    ("project-allocation", lambda i: dict(qa=WEIGHTED), ("ambiguous_precedence", "qa.allocation")),
    ("runner-model-pin", lambda i: dict(
        qa=replace(i["qa"], runners=(QaRunner("cursor-cloud", "web", "other"), QaRunner("claude-cloud", "ci")))),
     ("ambiguous_precedence", "qa.runners.model")),
]


@pytest.mark.parametrize("project", ["ordered", "weighted"])
@pytest.mark.parametrize(("change", "code"), [(c, code) for _, c, code in _REFUSALS], ids=[r[0] for r in _REFUSALS])
def test_activate_2_refuses_before_draw_and_keeps_current_policy(
    activation, tmp_path, monkeypatch, project, change, code,
):
    base = QA if project == "ordered" else WEIGHTED
    factory_md = tmp_path / "factory.md"
    factory_md.write_text(_project_md(base))
    config, findings = parse_factory_md(factory_md.read_text())
    assert findings == [] and config is not None
    qa = config.qa
    assert (qa.runners, qa.gate) == (base.runners, base.gate)
    assert decide_qa_runner(qa, "Org/Repo", "2") == decide_qa_runner(base, "Org/Repo", "2")
    db = tmp_path / "qa.db"
    with closing(sqlite3.connect(f"{db.as_uri()}?mode=ro", uri=True)) as connection:
        activation["saved_mix"] = read_saved_qa_mix(connection, central_routing())
    activation["qa"] = qa
    changes = change(activation)
    if "qa" in changes and project == "weighted":
        changes["qa"] = replace(changes["qa"], allocation=qa.allocation)
    effective_qa = changes.get("qa", qa)
    before = [hashlib.sha256(path.read_bytes()).hexdigest() for path in (db, factory_md)]
    monkeypatch.setattr(lib.qa_mixed_policy, "_decide", _no_draw)
    result = _resolve(activation, "2", **changes)
    assert code in {(r.code, r.field) for r in result.refusals}
    assert result.status == "refused" and result.candidate is None
    assert result.effective_gate == effective_qa.gate == "block" and not result.gate_weakened
    current = decide_qa_runner(effective_qa, "Org/Repo", "2")
    if current is None:
        assert (result.runner, result.assignment_record) == (effective_qa.runners[0].name, None)
    else:
        assert result.runner == current.selected
        assert json.dumps(result.assignment_record).encode() == json.dumps(current.record()).encode()
    assert [hashlib.sha256(path.read_bytes()).hexdigest() for path in (db, factory_md)] == before


@pytest.mark.parametrize("opt_in", [None, replace(OPT_IN, enabled=False)])
def test_activate_2_without_opt_in_keeps_current_policy(activation, opt_in):
    for qa in (QA, WEIGHTED):
        result = _resolve(activation, qa=qa, opt_in=opt_in, readers=(), workers=())
        current = decide_qa_runner(qa, "Org/Repo", "1")
        if current is None:
            expected = ("ordered", "cursor-cloud", None)
        else:
            expected = ("weighted", current.selected, current.record())
        assert (result.status, result.runner, result.assignment_record) == expected
        assert (result.refusals, result.effective_gate) == ((), "block")
