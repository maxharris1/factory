from __future__ import annotations

import dataclasses
import json
import random
import sqlite3
from dataclasses import replace

import pytest

from lib.evidence.scenarios import Scenario
from lib.journey_challenge import PURPOSE, Plan, Request, Skipped, Transition, plan, serialize
from lib.qa_charter import Budget, Intent

WRITE = Intent(
    scenario=Scenario("qa-1", "ac-1", "Rename the case and save.", 'the title reads "Renamed".', None, ()),
    target="save of the case title",
    consequences=frozenset({"duplicate-write", "data-loss"}),
    fixtures=frozenset({"network-fault", "long-text"}),
    environment="preview",
    action="write",
)
READ = replace(WRITE, action="read")
SAVE = Transition("save-title", "a saved title survives a lost reply", "duplicate-write", adds=0)
CREATE = Transition("create-case", "a created case survives a lost reply", "duplicate-write", adds=1)
STALE = Transition("switch-case", "the detail follows the latest selected case", "stale-view")
HIDDEN = Transition("open-explanation", "the explanation and its action are visible", "hidden-content")
ENOUGH = 60 * 60.0


def request(intent: Intent = WRITE, *transitions: Transition, reset: str | None = "make qa-reset") -> Request:
    return Request(intent, transitions or (SAVE,), reset, ENOUGH)


def chosen(result: Plan | Skipped) -> Plan:
    assert isinstance(result, Plan), result
    return result


def frozen(result: Plan | Skipped) -> dict:
    return json.loads(serialize(chosen(result)))


def test_a_lost_reply_write_contrasts_a_committed_write_with_a_pre_commit_failure_against_a_control() -> None:
    body = frozen(plan(request(), Budget(3)))
    arms = {arm["id"]: arm for arm in body["arms"]}

    assert body["challenge"] == "lost-reply-write"
    assert [(arm["id"], arm["role"]) for arm in body["arms"]] == [
        ("control", "control"),
        ("committed-lost-reply", "adverse"),
        ("pre-commit-failure", "contrast"),
    ]
    committed = " ".join(arms["committed-lost-reply"]["steps"] + arms["committed-lost-reply"]["oracle"])
    assert "commit" in committed and "Drop the write's reply" in committed and "inconclusive" in committed
    assert "a way to recover" in committed
    assert "After the retry the persisted count is still exactly the count before the first submit plus 0." in committed
    assert "Before the retry the written value is already persisted." in arms["committed-lost-reply"]["oracle"]
    assert "Before the retry the persisted count is unchanged." in arms["pre-commit-failure"]["oracle"]


def _count_after(statement: str) -> tuple[int, int]:
    db = sqlite3.connect(":memory:")
    db.execute("CREATE TABLE cases (id INTEGER PRIMARY KEY, title TEXT)")
    db.execute("INSERT INTO cases (title) VALUES ('Draft')")
    db.commit()
    before = db.execute("SELECT COUNT(*) FROM cases").fetchone()[0]
    for _ in range(2):
        db.execute(statement)
        db.commit()
    return before, db.execute("SELECT COUNT(*) FROM cases").fetchone()[0]


@pytest.mark.parametrize(
    ("transition", "statement"),
    [
        (SAVE, "UPDATE cases SET title='Renamed' WHERE id=1"),
        (CREATE, "INSERT OR IGNORE INTO cases (id, title) VALUES (2, 'Renamed')"),
    ],
)
def test_the_persisted_count_is_pinned_to_the_declared_write_effect(transition: Transition, statement: str) -> None:
    body = frozen(plan(request(WRITE, transition), Budget(3)))
    before, after = _count_after(statement)

    assert body["transition"]["adds"] == transition.adds
    assert after == before + body["transition"]["adds"]
    oracle = " ".join(line for arm in body["arms"] for line in arm["oracle"])
    assert f"plus {transition.adds}." in oracle
    assert "one more" not in oracle


def test_a_write_without_a_declared_effect_is_skipped() -> None:
    undeclared = replace(SAVE, adds=None)
    assert plan(request(WRITE, undeclared), Budget(3)) == Skipped("write effect is undeclared", SAVE.id)


def test_the_transition_oracle_budget_and_reset_are_frozen_with_a_digest_before_execution() -> None:
    result = chosen(plan(request(), Budget(3)))
    body = json.loads(serialize(result))

    assert body["purpose"] == PURPOSE
    assert body["promise"] == {"scenario": "qa-1", "criterion": "ac-1", "passes": 'the title reads "Renamed".'}
    assert body["transition"] == {
        "id": SAVE.id,
        "capability": SAVE.capability,
        "consequence": SAVE.consequence,
        "adds": 0,
    }
    assert body["budget"] == {"arms": 3, "minutes": 10}
    assert body["reset"] == {"command": "make qa-reset", "between": "every arm"}
    assert all(arm["oracle"] for arm in body["arms"])
    digest = body.pop("digest")
    assert len(digest) == 64
    edited = json.loads(serialize(replace(result, reset="make other-reset")))
    assert edited["digest"] != digest
    with pytest.raises(dataclasses.FrozenInstanceError):
        setattr(result, "reset", "make other-reset")


def test_hidden_content_measures_explanation_and_action_bounds_before_any_interaction() -> None:
    body = frozen(plan(request(READ, HIDDEN), Budget(2)))

    assert body["challenge"] == "hidden-content-bounds"
    assert body["writes"] is False
    assert body["pins"] == {
        "input": "the fixture's shortest and longest explanation",
        "dimensions": "320x640 and 1280x800 viewports",
        "order": "measure at each viewport before any click, scroll, focus or key press",
        "comparison": "first paint, before the first interaction",
    }
    adverse = body["arms"][1]
    assert adverse["role"] == "adverse"
    assert "Record the explanation's and its action's bounding boxes." in adverse["steps"]
    assert "The explanation and the action do not overlap." in adverse["oracle"]


def test_stale_view_holds_distinct_pending_dependencies_at_the_first_selection() -> None:
    body = frozen(plan(request(READ, STALE), Budget(2)))

    assert body["challenge"] == "stale-view-pending-dependencies"
    assert body["pins"] == {
        "input": "two rows whose detail and proof ids all differ",
        "dimensions": "a 1280x800 viewport",
        "order": "the first row's pending responses resolve after the second row's",
        "comparison": "after every pending request settles",
    }
    adverse = body["arms"][1]
    assert adverse["steps"][0] == "Hold every dependency of the first row pending, each with its own id, and select it."
    assert "No id of the first row is shown after the settle." in adverse["oracle"]


@pytest.mark.parametrize("transition", [STALE, HIDDEN])
def test_visible_selection_is_deterministic_within_budget(transition: Transition) -> None:
    assert len({serialize(chosen(plan(request(READ, transition), Budget(2)))) for _ in range(5)}) == 1
    bodies = [frozen(plan(request(READ, transition), Budget(probes))) for probes in (2, 3, 5)]
    assert len({json.dumps((body["challenge"], body["pins"], body["arms"])) for body in bodies}) == 1
    assert plan(request(READ, transition), Budget(1)) == Skipped("needs 2 arms, budget allows 1", transition.id)


@pytest.mark.parametrize(
    ("result", "reason"),
    [
        (plan(request(replace(WRITE, fixtures=frozenset())), Budget(3)), "fixture inventory is empty"),
        (plan(request(replace(WRITE, fixtures=frozenset({"long-text"}))), Budget(3)), "needs fixture network-fault"),
        (plan(request(reset=None), Budget(3)), "no reset boundary"),
        (plan(request(reset="  "), Budget(3)), "no reset boundary"),
        (plan(request(replace(WRITE, action=None)), Budget(3)), "write authority is ambiguous"),
        (plan(request(READ), Budget(3)), "a read-only case cannot select a write"),
        (plan(request(), Budget(2)), "needs 3 arms, budget allows 2"),
        (
            plan(replace(request(), remaining_seconds=14 * 60.0), Budget(3)),
            "needs 10 minutes plus 5 for the hand-over",
        ),
    ],
)
def test_a_blocked_challenge_is_skipped_with_its_reason(result: Plan | Skipped, reason: str) -> None:
    assert result == Skipped(reason, SAVE.id)


def test_a_blocked_write_is_never_replaced_by_an_easier_challenge() -> None:
    result = plan(request(READ, HIDDEN, SAVE, STALE), Budget(5))

    assert result == Skipped("a read-only case cannot select a write", SAVE.id)


def test_an_empty_request_and_an_unguarded_consequence_are_skipped() -> None:
    assert plan(Request(WRITE, (), "make qa-reset", ENOUGH), Budget(3)) == Skipped("no transition named")
    role = Transition("revoke-role", "a revoked editor cannot save", "unauthorized-access")
    assert plan(request(WRITE, role, STALE), Budget(3)) == Skipped(
        "no challenge guards unauthorized-access", role.id
    )


def test_ordering_survives_shuffled_inputs_and_unrelated_model_metadata() -> None:
    transitions = [
        HIDDEN,
        STALE,
        Transition("save-body", "a saved body survives a lost reply", "duplicate-write", adds=0),
        SAVE,
    ]
    expected = serialize(chosen(plan(request(WRITE, *transitions), Budget(3))))
    assert json.loads(expected)["transition"]["id"] == "save-body"

    shuffler = random.Random(6985)
    for _ in range(20):
        shuffled = [
            replace(item, metadata={"model": shuffler.choice(["opus", "sonnet"]), "verdict": "pass"})
            for item in shuffler.sample(transitions, len(transitions))
        ]
        fixtures = frozenset(shuffler.sample(sorted(WRITE.fixtures), 2))
        assert serialize(chosen(plan(request(replace(WRITE, fixtures=fixtures), *shuffled), Budget(3)))) == expected


@pytest.mark.parametrize("adds", [None, 1])
def test_conflicting_effects_for_one_transition_are_skipped_in_either_order(adds: int | None) -> None:
    other = replace(SAVE, adds=adds)
    conflict = Skipped("transition save-title declares conflicting effects", SAVE.id)

    assert plan(request(WRITE, SAVE, other), Budget(3)) == conflict
    assert plan(request(WRITE, other, SAVE), Budget(3)) == conflict


def test_a_repeated_transition_differing_only_in_metadata_still_plans() -> None:
    tagged = replace(SAVE, metadata={"model": "opus"})
    expected = serialize(chosen(plan(request(WRITE, SAVE), Budget(3))))

    assert serialize(chosen(plan(request(WRITE, SAVE, tagged), Budget(3)))) == expected
    assert serialize(chosen(plan(request(WRITE, tagged, SAVE), Budget(3)))) == expected
