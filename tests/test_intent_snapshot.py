from __future__ import annotations

import json
from dataclasses import asdict, replace

import pytest

from lib.dispatcher import Comment
from lib.evidence import criteria_evidence
from lib.intent_snapshot import Decision, freeze, read_record, to_record

ISSUE_URL = "https://github.com/o/r/issues/4879"


def _ticket(*criteria: str) -> str:
    items = "\n".join(f"- {text}" for text in criteria)
    return f"## Goal\nShip it.\n\n## Acceptance criteria\n{items}\n\n## Out of scope\n- Tables.\n"


def _evidence(*criteria: str, qa: tuple[str, ...] | None = None, brief: Comment | None = None):
    evidence = criteria_evidence(
        issue_key="4879",
        issue_url=ISSUE_URL,
        brief=brief,
        issue_body=_ticket(*criteria),
        pr_body=None,
        ready_starts_review=False,
    )
    return replace(evidence, qa_criteria=qa)


def _decision(did: str, question: str, answer: str, author: str | None = "max", supersedes: tuple[str, ...] = ()):
    return Decision(
        id=did,
        question=question,
        answer=answer,
        author=author,
        url=f"https://github.com/o/r/issues/4879#issuecomment-{did}",
        supersedes=supersedes,
    )


def _by_ac(snapshot):
    return {req.ac: req for req in snapshot.requirements}


def test_requirement_ids_are_stable_and_not_ticket_numbering():
    snapshot = freeze(_evidence("Alpha works.", "Beta works."))
    reordered = freeze(_evidence("  beta   **works**  ", "Alpha works."))

    assert [req.ac for req in snapshot.requirements] == ["ac-1", "ac-2"]
    assert all(req.id.startswith("req-") for req in snapshot.requirements)
    assert _by_ac(snapshot)["ac-1"].id == _by_ac(reordered)["ac-2"].id
    assert _by_ac(snapshot)["ac-2"].id == _by_ac(reordered)["ac-1"].id
    assert _by_ac(reordered)["ac-1"].outcome == "beta   **works**"
    assert reordered.revision == snapshot.revision


def test_snapshot_is_deterministic():
    decisions = (_decision("1", "Scope?", "Small."),)
    first = freeze(_evidence("Alpha works."), exclusions=("Tables.",), decisions=decisions, authorities={"max"})
    second = freeze(_evidence("Alpha works."), exclusions=("Tables.",), decisions=decisions, authorities={"max"})

    assert first == second
    assert json.dumps(to_record(first), sort_keys=True) == json.dumps(to_record(second), sort_keys=True)


def test_duplicate_outcomes_get_distinct_ids():
    snapshot = freeze(_evidence("Alpha works.", "Alpha works."))

    first, second = snapshot.requirements
    assert first.id != second.id


def test_editing_an_outcome_changes_its_id_and_the_revision():
    before = freeze(_evidence("Alpha works.", "Beta works."))
    after = freeze(_evidence("Alpha works.", "Beta works twice."))

    assert _by_ac(before)["ac-1"].id == _by_ac(after)["ac-1"].id
    assert _by_ac(before)["ac-2"].id != _by_ac(after)["ac-2"].id
    assert before.revision != after.revision


def test_changing_an_owner_keeps_the_id_and_changes_the_revision():
    review = freeze(_evidence("Alpha works.", "Beta works.", qa=()))
    qa = freeze(_evidence("Alpha works.", "Beta works.", qa=("ac-2",)))

    assert _by_ac(review)["ac-2"].owner == "review"
    assert _by_ac(qa)["ac-2"].owner == "qa"
    assert _by_ac(review)["ac-2"].id == _by_ac(qa)["ac-2"].id
    assert review.revision != qa.revision


def test_exclusions_and_accepted_answers_are_part_of_the_revision():
    base = freeze(_evidence("Alpha works."), exclusions=("Tables.",))

    assert freeze(_evidence("Alpha works."), exclusions=("Tables.", "UI.")).revision != base.revision
    answered = freeze(
        _evidence("Alpha works."),
        exclusions=("Tables.",),
        decisions=(_decision("1", "Scope?", "Small."),),
        authorities={"max"},
    )
    assert answered.revision != base.revision


def test_snapshot_keeps_the_source_that_drove_it():
    header = "<!-- orch:v1 kind=brief from=grok-bot role=orchestrator risk=low -->"
    brief = Comment(
        id="9",
        author="factory-app[bot]",
        body=f"{header}\n## Ticket\n```\n{_ticket('From the brief.')}```\n",
        created_at=1.0,
        url="https://github.com/o/r/pull/4991#issuecomment-9",
    )

    snapshot = freeze(_evidence("From the issue.", brief=brief))

    assert (snapshot.source, snapshot.source_url) == ("issue", ISSUE_URL)
    assert [req.outcome for req in snapshot.requirements] == ["From the issue."]


def test_superseded_decision_keeps_its_provenance():
    old = _decision("1", "Scope?", "Large.")
    new = _decision("2", "Scope?", "Small.", supersedes=("1",))

    rulings = {r.decision.id: r for r in freeze(_evidence("A."), decisions=(old, new), authorities={"max"}).decisions}

    assert rulings["1"].status == "superseded"
    assert rulings["1"].superseded_by == "2"
    assert rulings["1"].decision == old
    assert rulings["2"].status == "accepted"


def test_missing_authority_is_explicit_and_cannot_supersede():
    accepted = _decision("1", "Scope?", "Large.")
    stranger = _decision("2", "Scope?", "Small.", author="drive-by", supersedes=("1",))
    anonymous = _decision("3", "Deadline?", "Friday.", author=None)

    snapshot = freeze(_evidence("A."), decisions=(accepted, stranger, anonymous), authorities={"max"})
    statuses = {r.decision.id: r.status for r in snapshot.decisions}

    assert statuses == {"1": "accepted", "2": "missing-authority", "3": "missing-authority"}


def test_conflicting_answers_are_explicit():
    first = _decision("1", "Scope?", "Large.")
    second = _decision("2", "scope?", "Small.", author="lead")
    agreeing = _decision("3", "Deadline?", "Friday.")
    echo = _decision("4", "Deadline?", "friday", author="lead")

    snapshot = freeze(_evidence("A."), decisions=(first, second, agreeing, echo), authorities={"max", "lead"})
    statuses = {r.decision.id: r.status for r in snapshot.decisions}

    assert statuses == {"1": "conflict", "2": "conflict", "3": "accepted", "4": "accepted"}


def test_record_round_trips_through_json():
    snapshot = freeze(
        _evidence("Alpha works.", "Beta works.", qa=("ac-1",)),
        exclusions=("Tables.",),
        decisions=(_decision("1", "Scope?", "Large."), _decision("2", "Scope?", "Small.", supersedes=("1",))),
        authorities={"max"},
    )

    assert read_record(json.loads(json.dumps(to_record(snapshot)))) == snapshot


def test_legacy_criteria_record_still_reads():
    legacy = asdict(_evidence("Alpha works.", "Beta works.", qa=("ac-2",)))

    snapshot = read_record(legacy)

    assert snapshot == freeze(_evidence("Alpha works.", "Beta works.", qa=("ac-2",)))
    assert [(req.ac, req.owner) for req in snapshot.requirements] == [("ac-1", "review"), ("ac-2", "qa")]


def test_legacy_record_without_qa_criteria_still_reads():
    legacy = asdict(_evidence("Alpha works."))
    del legacy["qa_criteria"]
    del legacy["cut"]

    snapshot = read_record(legacy)

    assert snapshot.source == "issue"
    assert [req.owner for req in snapshot.requirements] == ["review"]


def test_unknown_record_version_is_refused():
    record = to_record(freeze(_evidence("A.")))

    with pytest.raises(ValueError, match="version 99"):
        read_record({**record, "version": 99})


@pytest.mark.parametrize(
    ("before", "after"),
    [
        ("Emit JSON key `user_id`.", "Emit JSON key `userid`."),
        ("Emit JSON key user_id.", "Emit JSON key userid."),
        ("Emit JSON key `UserId`.", "Emit JSON key `userid`."),
        ("Emit JSON key `v1.`", "Emit JSON key `v1`"),
    ],
)
def test_editing_a_literal_in_an_outcome_changes_its_id_and_the_revision(before, after):
    old = freeze(_evidence(before))
    new = freeze(_evidence(after))

    assert old.requirements[0].id != new.requirements[0].id
    assert old.revision != new.revision


def test_reordering_outcomes_that_differ_only_in_a_literal_keeps_their_ids():
    snapshot = freeze(_evidence("Emit JSON key `user_id`.", "Emit JSON key `userid`."))
    reordered = freeze(_evidence("Emit JSON key `userid`.", "Emit JSON key `user_id`."))

    ids = {req.outcome: req.id for req in snapshot.requirements}
    assert {req.outcome: req.id for req in reordered.requirements} == ids
    assert not any(req.id.endswith("-2") for req in snapshot.requirements)
    assert reordered.revision == snapshot.revision


def test_reformatting_emphasis_and_code_keeps_the_id():
    plain = freeze(_evidence("Emit JSON key user_id."))

    for text in ("Emit **JSON** key `user_id`", "emit _JSON_ key ``user_id``.", "Emit JSON   key *user_id*!"):
        assert freeze(_evidence(text)).requirements[0].id == plain.requirements[0].id


def test_answers_that_differ_only_in_a_literal_conflict():
    ann = _decision("1", "Which JSON key?", "`user_id`", author="ann")
    lee = _decision("2", "Which JSON key?", "`userid`", author="lee")

    snapshot = freeze(_evidence("A."), decisions=(ann, lee), authorities={"ann", "lee"})

    assert [r.status for r in snapshot.decisions] == ["conflict", "conflict"]


def test_an_answer_or_exclusion_literal_edit_changes_the_revision():
    def revision(answer: str, exclusion: str) -> str:
        decision = _decision("1", "Which JSON key?", answer)
        return freeze(_evidence("A."), exclusions=(exclusion,), decisions=(decision,), authorities={"max"}).revision

    base = revision("`user_id`", "No `snake_case` keys.")
    assert revision("`userid`", "No `snake_case` keys.") != base
    assert revision("`user_id`", "No `snakecase` keys.") != base


COMMA = "Join names with `,`."
COMMA_SPACE = "Join names with `, `."


def test_a_space_inside_a_code_literal_is_part_of_the_outcome():
    comma = freeze(_evidence(COMMA))
    comma_space = freeze(_evidence(COMMA_SPACE))

    assert comma.requirements[0].id != comma_space.requirements[0].id
    assert comma.revision != comma_space.revision
    assert freeze(_evidence(" Join names with ` , `")).requirements[0].id == comma.requirements[0].id


def test_reordering_outcomes_that_differ_only_in_a_code_space_keeps_their_ids():
    snapshot = freeze(_evidence(COMMA, COMMA_SPACE))
    reordered = freeze(_evidence(COMMA_SPACE, COMMA))

    ids = {req.outcome: req.id for req in snapshot.requirements}
    assert {req.outcome: req.id for req in reordered.requirements} == ids
    assert not any(req.id.endswith("-2") for req in snapshot.requirements)


def test_answers_that_differ_only_in_a_code_space_conflict():
    ann = _decision("1", "Which separator?", "`,`", author="ann")
    lee = _decision("2", "Which separator?", "`, `", author="lee")

    snapshot = freeze(_evidence("A."), decisions=(ann, lee), authorities={"ann", "lee"})

    assert [r.status for r in snapshot.decisions] == ["conflict", "conflict"]


def test_a_code_space_edit_in_an_answer_question_or_exclusion_changes_the_revision():
    def revision(question: str, answer: str, exclusion: str) -> str:
        decision = _decision("1", question, answer)
        return freeze(_evidence("A."), exclusions=(exclusion,), decisions=(decision,), authorities={"max"}).revision

    base = revision("Split on `,`?", "`,`", "No `,` joins.")
    assert revision("Split on `, `?", "`,`", "No `,` joins.") != base
    assert revision("Split on `,`?", "`, `", "No `,` joins.") != base
    assert revision("Split on `,`?", "`,`", "No `, ` joins.") != base


LITERAL_PAIRS = [
    ("user_id", "userid"),
    ("userId", "userid"),
    ("`a`", "` a `"),
    ("`user_id`", "`userid`"),
    ("`,`", "`, `"),
    ("`a` → `b`", "`a `→` b`"),
    ('","', '", "'),
    ('"a b"', '"a  b"'),
    ("`a b`", "`a` `b`"),
    ("``a`b``", "``ab``"),
]


@pytest.mark.parametrize(("left", "right"), LITERAL_PAIRS)
def test_raw_outcomes_keep_independent_ids_when_reordered(left, right):
    before, after = f"Replace {left}.", f"Replace {right}."
    old = freeze(_evidence(before))
    new = freeze(_evidence(after))
    ids = {before: old.requirements[0].id, after: new.requirements[0].id}

    assert ids[before] != ids[after]
    assert old.revision != new.revision
    for order in ((before, after), (after, before)):
        snapshot = freeze(_evidence(*order))
        assert {req.outcome: req.id for req in snapshot.requirements} == ids


@pytest.mark.parametrize(("left", "right"), LITERAL_PAIRS)
def test_raw_answers_conflict_only_for_the_same_question(left, right):
    first = _decision("1", left, left, author="ann")
    second = _decision("2", left, right, author="lee")

    def statuses(other):
        snapshot = freeze(_evidence("A."), decisions=(first, other), authorities={"ann", "lee"})
        return [r.status for r in snapshot.decisions]

    assert statuses(second) == ["conflict", "conflict"]
    assert statuses(replace(second, question=right)) == ["accepted", "accepted"]


@pytest.mark.parametrize(("left", "right"), LITERAL_PAIRS)
def test_raw_answer_question_and_exclusion_each_change_revision(left, right):
    def revision(question=left, answer=left, exclusion=left):
        decision = _decision("1", question, answer)
        return freeze(_evidence("A."), decisions=(decision,), exclusions=(exclusion,), authorities={"max"}).revision

    original = revision()
    assert revision(answer=right) != original
    assert revision(question=right) != original
    assert revision(exclusion=right) != original
