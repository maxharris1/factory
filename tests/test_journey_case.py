from __future__ import annotations

import json
from dataclasses import asdict, replace

import pytest

from lib.evidence.criteria import CriteriaEvidence, Criterion
from lib import intent_snapshot
from lib.intent_snapshot import Decision, freeze
from lib.journey_case import (
    PURPOSE,
    SAFETY,
    CaseError,
    Claims,
    Environment,
    Evidence,
    Journey,
    Node,
    Subject,
    blind,
    credits,
    freeze_case,
    read_record,
    to_record,
)
from lib.project_identity import ProjectIdentityRegistry, RepoBinding

PRIVATE_URL = "https://tracker.invalid/private/7001"
AUTHOR = "owner-private-handle"
SIGNUP = "A visitor opens the signup page, submits the form and sees the welcome screen."
NOTIFY = "The member is notified by mail after signup."
EXPORT = "An admin exports the member list as CSV."
SUBJECT = Subject("Acme/Shop", "a" * 40, "b" * 40)
PROJECTS = ProjectIdentityRegistry.from_bindings((RepoBinding("acme", "Acme/Shop"), RepoBinding("other", "Other/Shop")))


def _intent(key: str, *criteria: str, decisions: tuple[Decision, ...] = (), exclusions: tuple[str, ...] = ()):
    evidence = CriteriaEvidence(
        issue_key=key,
        issue_url=f"{PRIVATE_URL}/{key}",
        source="issue",
        source_url=f"{PRIVATE_URL}/{key}",
        text="",
        criteria=tuple(Criterion(f"ac-{n}", text) for n, text in enumerate(criteria, 1)),
        cut=None,
    )
    return freeze(evidence, exclusions=exclusions, decisions=decisions, authorities={AUTHOR})


def _clarify(answer: str) -> Decision:
    return Decision("d-1", "What is stored on signup?", answer, AUTHOR, f"{PRIVATE_URL}#d-1")


def _tree(parent_decisions: tuple[Decision, ...] = ()) -> list[Node]:
    parent = _intent("7001", SIGNUP, NOTIFY, EXPORT, decisions=parent_decisions, exclusions=("Payments.",))
    child = _intent("7002", NOTIFY, SIGNUP)
    grandchild = _intent("7003", SIGNUP)
    return [
        Node("acme", parent),
        Node("acme", child, parent="7001", parent_revision=parent.revision),
        Node("acme", grandchild, parent="7002", parent_revision=child.revision),
    ]


def _req(nodes: list[Node], ac: str) -> str:
    return next(r.id for r in nodes[0].intent.requirements if r.ac == ac)


def _journey(nodes: list[Node], effect: str = "member row is stored") -> Journey:
    return Journey(
        requirement=_req(nodes, "ac-1"),
        actor="a visitor",
        start="opens the signup page",
        end="sees the welcome screen",
        effect=effect,
        dependencies=("sqlite", "mail"),
    )


def _clarified() -> tuple[list[Node], Journey]:
    nodes = _tree((_clarify("The member row is stored in the members table."),))
    return nodes, _journey(nodes)


def test_case_round_trips_redacted_and_binds_the_original_journey():
    nodes, journey = _clarified()
    case = freeze_case(nodes, journey, SUBJECT, PROJECTS)
    parent = nodes[0].intent

    record = json.loads(json.dumps(to_record(case)))
    assert read_record(record, intent=parent, subject=SUBJECT, projects=PROJECTS) == case
    text = json.dumps(record)
    assert PRIVATE_URL not in text and AUTHOR not in text

    assert (case.project, case.parent, case.revision) == ("acme", "7001", parent.revision)
    assert case.outcome == SIGNUP
    assert (case.actor.source, case.start.source, case.end.source) == (journey.requirement,) * 3
    assert (case.effect.text, case.effect.source) == ("member row is stored", "d-1")
    assert case.exclusions == ("Payments.",)
    assert case.dependencies == ("mail", "sqlite")
    assert case.subject == Subject("acme/shop", "a" * 40, "b" * 40)


def _notify(nodes: list[Node], journey: Journey):
    notify = replace(
        journey, requirement=_req(nodes, "ac-2"), actor="member", start="after signup", end="notified by mail"
    )
    return freeze_case(nodes, notify, SUBJECT, PROJECTS)


def test_renumbered_children_keep_distinct_requirement_ids():
    nodes, journey = _clarified()
    signup = freeze_case(nodes, journey, SUBJECT, PROJECTS)
    notify = _notify(nodes, journey)
    assert signup.requirement != notify.requirement
    assert [(c.issue_key, c.ac) for c in signup.carriers] == [("7002", "ac-2"), ("7003", "ac-1")]
    assert [(c.issue_key, c.ac) for c in notify.carriers] == [("7002", "ac-1")]


@pytest.mark.parametrize(
    ("mutate", "reason"),
    [
        (lambda nodes: [], "missing intent"),
        (lambda nodes: [nodes[0], replace(nodes[1], parent=None)], "ambiguous parent"),
        (lambda nodes: [*nodes, replace(nodes[2], parent="7002")], "ambiguous parent"),
        (lambda nodes: [nodes[0], nodes[1], replace(nodes[2], parent="7999")], "ambiguous parent"),
        (lambda nodes: [nodes[0], replace(nodes[1], project="other")], "mixed project"),
        (lambda nodes: [nodes[0], replace(nodes[1], parent_revision="0" * 16), nodes[2]], "partial revision"),
        (
            lambda nodes: [
                _truncated(nodes[0]),
                replace(nodes[1], parent_revision=nodes[0].intent.revision[:4]),
                nodes[2],
            ],
            "partial revision",
        ),
        (
            lambda nodes: [nodes[0], nodes[1], replace(nodes[2], intent=replace(nodes[2].intent, revision="0" * 16))],
            "partial revision",
        ),
    ],
)
def test_unsound_sources_cannot_yield_a_case(mutate, reason):
    nodes, journey = _clarified()
    with pytest.raises(CaseError, match=reason):
        freeze_case(mutate(nodes), journey, SUBJECT, PROJECTS)


def _truncated(node: Node) -> Node:
    return replace(node, intent=replace(node.intent, revision=node.intent.revision[:4]))


@pytest.mark.parametrize("repo", ["Other/Shop", "Unknown/Shop"])
def test_subject_outside_the_root_project_cannot_yield_a_case(repo):
    nodes, journey = _clarified()
    with pytest.raises(CaseError, match="mixed project"):
        freeze_case(nodes, journey, replace(SUBJECT, repo=repo), PROJECTS)
    assert freeze_case(nodes, journey, replace(SUBJECT, repo="acme/shop"), PROJECTS).subject.repo == "acme/shop"


def test_subject_must_name_exact_head_and_base():
    nodes, journey = _clarified()
    for subject in (replace(SUBJECT, head="main"), replace(SUBJECT, base=SUBJECT.head)):
        with pytest.raises(CaseError, match="exact head"):
            freeze_case(nodes, journey, subject, PROJECTS)


def _blind(claims: Claims, environment: Environment | None = None):
    nodes, journey = _clarified()
    case = freeze_case(nodes, journey, SUBJECT, PROJECTS)
    environment = environment or Environment(permitted=("sqlite",), simulated=("mail",), fixtures=("seed.sql",))
    return case, *blind(case, environment, claims)


def test_verifier_view_ignores_every_claim_and_provenance_keeps_them():
    variants = [
        Claims(),
        Claims(
            ("Fixed it in signup.py",), ("Refactors the welcome view",), ("APPROVE",), ("QA passed",), "model-x", "drop row"
        ),
        Claims(
            ("No change needed",), ("Only docs",), ("REQUEST_CHANGES",), ("QA failed",), "model-y", "wrong redirect"
        ),
    ]
    results = [_blind(claims) for claims in variants]
    views = {json.dumps(asdict(view), sort_keys=True) for _, view, _ in results}
    assert len(views) == 1

    case, view, provenance = results[1]
    assert set(asdict(view)) == {"case_ref", "task", "environment", "obligations", "safety", "purpose", "version"}
    assert view.case_ref == case.case_id and view.purpose == PURPOSE and view.safety == SAFETY
    assert view.environment.fixtures == ("seed.sql",)
    rendered = views.pop()
    for claim in ("signup.py", "welcome view", "APPROVE", "QA passed", "model-x", "drop row", case.revision):
        assert claim not in rendered
    assert provenance.claims == variants[1]
    assert {p.view_digest for _, _, p in results} == {provenance.view_digest}


def test_readback_refuses_changed_intent_subject_or_record():
    nodes, journey = _clarified()
    case = freeze_case(nodes, journey, SUBJECT, PROJECTS)
    record = to_record(case)
    other_intent = _intent("7001", SIGNUP, NOTIFY)
    with pytest.raises(CaseError, match="intent changed"):
        read_record(record, intent=other_intent, subject=SUBJECT, projects=PROJECTS)
    with pytest.raises(CaseError, match="subject changed"):
        read_record(record, intent=nodes[0].intent, subject=replace(SUBJECT, head="c" * 40), projects=PROJECTS)
    with pytest.raises(CaseError, match="record changed"):
        read_record({**record, "outcome": "Anything."}, intent=nodes[0].intent, subject=SUBJECT, projects=PROJECTS)


@pytest.mark.parametrize(
    ("path", "text"),
    [
        (("requirements", 0, "outcome"), "Signup has been disabled."),
        (("decisions", 0, "decision", "answer"), "The member row is stored in the members table, never."),
        (("decisions", 0, "decision", "answer"), "Nothing is stored."),
    ],
)
def test_readback_refuses_intent_text_changed_under_the_same_revision(path, text):
    nodes, journey = _clarified()
    case = freeze_case(nodes, journey, SUBJECT, PROJECTS)
    saved = json.loads(json.dumps(intent_snapshot.to_record(nodes[0].intent)))
    target = saved
    for key in path[:-1]:
        target = target[key]
    target[path[-1]] = text
    edited = intent_snapshot.read_record(saved)
    with pytest.raises(CaseError, match="intent changed"):
        read_record(to_record(case), intent=edited, subject=SUBJECT, projects=PROJECTS)
    original = intent_snapshot.read_record(json.loads(json.dumps(intent_snapshot.to_record(nodes[0].intent))))
    assert read_record(to_record(case), intent=original, subject=SUBJECT, projects=PROJECTS) == case


def test_view_states_before_results_that_simulation_supports_acceptance_never_delivery():
    _, view, _ = _blind(Claims())
    mail = next(o for o in view.obligations if o.id == "dependency:mail")
    assert mail.simulated
    assert credits(view, Evidence("dependency:mail", simulated=True, claim="accepted"))
    assert not credits(view, Evidence("dependency:mail", simulated=True, claim="delivered"))
    assert not credits(view, Evidence("dependency:mail", simulated=False, claim="delivered"))
    assert credits(view, Evidence("dependency:sqlite", simulated=False, claim="delivered"))
    assert not credits(view, Evidence("dependency:sqlite", simulated=True, claim="delivered"))
    assert not credits(view, Evidence("unknown", simulated=False, claim="accepted"))


def test_simulated_dependency_never_credits_delivery_through_the_journey_end():
    nodes, journey = _clarified()
    notify = _notify(nodes, journey)
    view, _ = blind(notify, Environment(permitted=("sqlite",), simulated=("mail",)), Claims())
    for obligation in ("end", "effect", "base", "dependency:mail"):
        assert credits(view, Evidence(obligation, simulated=False, claim="accepted"))
        assert not credits(view, Evidence(obligation, simulated=False, claim="delivered"))
    assert credits(view, Evidence("dependency:sqlite", simulated=False, claim="delivered"))

    real, _ = blind(notify, Environment(permitted=("sqlite", "mail")), Claims())
    assert credits(real, Evidence("end", simulated=False, claim="delivered"))
    assert not credits(real, Evidence("end", simulated=True, claim="delivered"))


def test_environment_must_provide_every_required_dependency():
    with pytest.raises(CaseError, match="lacks dependencies"):
        _blind(Claims(), Environment(permitted=("sqlite",)))


def test_clarification_makes_a_new_revision_and_keeps_the_old_promise():
    plain = _tree()
    clarified, journey = _clarified()
    with pytest.raises(CaseError, match="silent on effect"):
        freeze_case(plain, _journey(plain), SUBJECT, PROJECTS)
    assert plain[0].intent.revision != clarified[0].intent.revision
    assert plain[0].intent.requirements == clarified[0].intent.requirements
    case = freeze_case(clarified, journey, SUBJECT, PROJECTS)
    assert case.outcome == SIGNUP
    with pytest.raises(CaseError, match="intent changed"):
        read_record(to_record(case), intent=plain[0].intent, subject=SUBJECT, projects=PROJECTS)


@pytest.mark.parametrize(
    "answer",
    ["No member row is stored.", "Not one member row is stored.", "It is not true that a member row is stored."],
)
def test_negated_source_cannot_bind_a_positive_step(answer):
    nodes = _tree((_clarify(answer),))
    with pytest.raises(CaseError, match="ambiguous binding for effect"):
        freeze_case(nodes, _journey(nodes), SUBJECT, PROJECTS)


def test_quote_binds_whole_words_and_keeps_a_stated_negation():
    nodes = _tree((_clarify("No member row is stored. The welcome screen is shown."),))
    case = freeze_case(nodes, _journey(nodes, effect="No member row is stored"), SUBJECT, PROJECTS)
    assert (case.effect.text, case.effect.source) == ("No member row is stored", "d-1")
    with pytest.raises(CaseError, match="silent on actor"):
        freeze_case(nodes, replace(_journey(nodes), actor="a visit"), SUBJECT, PROJECTS)


def test_unknown_requirement_or_conflicting_decisions_yield_no_case():
    nodes, journey = _clarified()
    with pytest.raises(CaseError, match="does not state"):
        freeze_case(nodes, replace(journey, requirement="req-invented"), SUBJECT, PROJECTS)
    conflicted = _tree((_clarify("The member row is stored."), replace(_clarify("Nothing is stored."), id="d-2")))
    with pytest.raises(CaseError, match="conflicting"):
        freeze_case(conflicted, _journey(conflicted), SUBJECT, PROJECTS)


def test_readback_rechecks_current_project_ownership():
    nodes, journey = _clarified()
    foreign = replace(SUBJECT, repo="Other/Shop")
    then = ProjectIdentityRegistry.from_bindings((RepoBinding("acme", "Other/Shop"),))
    saved = json.loads(json.dumps(to_record(freeze_case(nodes, journey, foreign, then))))
    assert read_record(saved, intent=nodes[0].intent, subject=foreign, projects=then).subject.repo == "other/shop"
    with pytest.raises(CaseError, match="mixed project"):
        read_record(saved, intent=nodes[0].intent, subject=foreign, projects=PROJECTS)


def test_simulated_dependency_the_journey_omits_still_blocks_delivery():
    nodes, journey = _clarified()
    notify = _notify(nodes, replace(journey, dependencies=("sqlite",)))
    view, _ = blind(notify, Environment(permitted=("sqlite",), simulated=("mail",)), Claims())
    assert credits(view, Evidence("end", simulated=False, claim="accepted"))
    assert not credits(view, Evidence("end", simulated=False, claim="delivered"))
    real, _ = blind(notify, Environment(permitted=("sqlite",)), Claims())
    assert credits(real, Evidence("end", simulated=False, claim="delivered"))
    bare, _ = blind(replace(notify, dependencies=()), Environment(permitted=()), Claims())
    assert not credits(bare, Evidence("end", simulated=False, claim="delivered"))


@pytest.mark.parametrize(
    "answer",
    [
        "It is false that a member row is stored.",
        "The claim that a member row is stored is wrong.",
        "Nobody believes a member row is stored.",
        "“A member row is stored” is false.",
        "A member row is stored is untrue.",
        "'A member row is stored', the old spec said.",
    ],
)
def test_excerpt_inside_a_wider_assertion_is_refused(answer):
    nodes = _tree((_clarify(answer),))
    with pytest.raises(CaseError, match="ambiguous binding for effect"):
        freeze_case(nodes, _journey(nodes), SUBJECT, PROJECTS)


def test_period_inside_a_word_does_not_split_the_assertion():
    text = "Member data persists in members.sqlite"
    nodes = _tree((_clarify(text),))
    case = freeze_case(nodes, _journey(nodes, effect=text), SUBJECT, PROJECTS)
    assert (case.effect.text, case.effect.source) == (text, "d-1")
    saved = json.loads(json.dumps(to_record(case)))
    assert read_record(saved, intent=nodes[0].intent, subject=SUBJECT, projects=PROJECTS) == case


def test_step_quoted_inside_another_bound_step_keeps_its_binding():
    text = "A member row is stored after a visitor submits the form"
    nodes = _tree((_clarify(text + "."),))
    case = freeze_case(nodes, _journey(nodes, effect=text), SUBJECT, PROJECTS)
    assert (case.actor.text, case.effect.text, case.effect.source) == ("a visitor", text, "d-1")
    saved = json.loads(json.dumps(to_record(case)))
    assert read_record(saved, intent=nodes[0].intent, subject=SUBJECT, projects=PROJECTS) == case
    wrapped = _tree((_clarify("An admin claims a visitor opens the signup page."),))
    with pytest.raises(CaseError, match="ambiguous binding for actor"):
        freeze_case(wrapped, _journey(wrapped, effect="opens the signup page"), SUBJECT, PROJECTS)
