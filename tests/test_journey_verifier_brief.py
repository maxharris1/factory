from __future__ import annotations

import json
import re
from dataclasses import replace

import pytest

from lib.brief.journey_verifier import (
    MAX_OBSERVATIONS,
    PacketError,
    ReportError,
    read_report,
    render,
)
from lib.evidence.criteria import CriteriaEvidence, Criterion
from lib.evidence.scenarios import Scenario
from lib.intent_snapshot import Decision, freeze
from lib.journey_case import Claims, Environment, Journey, Node, Subject, VerifierView, blind, freeze_case
from lib.journey_challenge import Plan, Request, Skipped, Transition, plan
from lib.project_identity import ProjectIdentityRegistry, RepoBinding
from lib.qa_charter import Budget, Intent

PRIVATE_URL = "https://tracker.invalid/private/7101"
AUTHOR = "owner-private-handle"
SUBJECT = Subject("Acme/Shop", "a" * 40, "b" * 40)
PROJECTS = ProjectIdentityRegistry.from_bindings((RepoBinding("acme", "Acme/Shop"),))
SIGNUP = "A visitor opens the signup page, submits the form and sees the welcome screen."
RENAME = "A member opens the settings page, saves a new display name and sees the saved name."
SEEDED = Claims(
    builder_answers=("The welcome screen is the only thing to check.",),
    diff_commentary=("Moved the insert after the redirect.",),
    review_verdicts=("APPROVE from reviewer-one",),
    prior_qa=("qa lane passed",),
    model="builder-model-x",
    expected_fault="seeded: member row is never written",
)
CLEAN = Claims(
    builder_answers=("Check mail too.",),
    review_verdicts=("REQUEST_CHANGES from reviewer-two",),
    prior_qa=("qa lane failed",),
    model="builder-model-y",
)


def _case(key: str, outcome: str, clarified: str, journey: dict[str, str], deps: tuple[str, ...]):
    evidence = CriteriaEvidence(
        issue_key=key,
        issue_url=f"{PRIVATE_URL}/{key}",
        source="issue",
        source_url=f"{PRIVATE_URL}/{key}",
        text="",
        criteria=(Criterion("ac-1", outcome),),
        cut=None,
    )
    decision = Decision("d-1", "What is stored?", clarified, AUTHOR, f"{PRIVATE_URL}#d-1")
    intent = freeze(evidence, exclusions=("Payments.",), decisions=(decision,), authorities={AUTHOR})
    requirement = intent.requirements[0].id
    return freeze_case([Node("acme", intent)], Journey(requirement, **journey, dependencies=deps), SUBJECT, PROJECTS)


SIGNUP_CASE = _case(
    "7101",
    SIGNUP,
    "The member row is stored in the members table.",
    {"actor": "a visitor", "start": "opens the signup page", "end": "sees the welcome screen",
     "effect": "member row is stored"},
    ("sqlite", "mail"),
)
RENAME_CASE = _case(
    "7102",
    RENAME,
    "The display name is stored in the profiles table.",
    {"actor": "a member", "start": "opens the settings page", "end": "sees the saved name",
     "effect": "display name is stored"},
    ("sqlite",),
)
SIGNUP_ENV = Environment(permitted=("sqlite",), simulated=("mail",), fixtures=("network-fault", "empty-members"))
RENAME_ENV = Environment(permitted=("sqlite",), fixtures=("network-fault",))
INTENT = Intent(
    scenario=Scenario("qa-1", "ac-1", "Builder says: only the welcome screen matters.", "welcome", None, ()),
    target="signup submit",
    consequences=frozenset({"duplicate-write"}),
    fixtures=frozenset({"network-fault"}),
    environment="preview-private-host",
    action="write",
)
CREATE = Transition("create-member", "a created member survives a lost reply", "duplicate-write", adds=1)


def _plan(transition: Transition = CREATE, reset: str | None = "make reset-fixtures") -> Plan | Skipped:
    return plan(Request(INTENT, (transition,), reset, 3600.0), Budget(3))


def _packet(claims: Claims, transition: Transition = CREATE) -> tuple[VerifierView, str]:
    view, _provenance = blind(SIGNUP_CASE, SIGNUP_ENV, claims)
    return view, render(view, _plan(transition), identity="the fixture visitor account visitor-1")


def _section(packet: str, heading: str) -> str:
    return packet.split(f"## {heading}\n", 1)[1].split("\n## ", 1)[0]


def test_packet_carries_every_binding_condition_from_the_minimum_view():
    view, packet = _packet(SEEDED)

    assert _section(packet, "Approved intent").strip() == SIGNUP
    journey = _section(packet, "Journey")
    assert "- Actor: a visitor" in journey and "- Observable end state: sees the welcome screen" in journey
    assert "- Durable effect: member row is stored" in journey
    assert _section(packet, "Non-goals").strip() == "- Payments."
    assert _section(packet, "Fixtures").split() == ["-", "empty-members", "-", "network-fault"]
    effects = _section(packet, "Permitted effects")
    assert "Real dependency: sqlite." in effects
    assert "Simulated dependency: mail. It can support acceptance, never delivery." in effects
    assert "Test identity: the fixture visitor account visitor-1." in effects
    assert all(line in effects for line in view.safety)
    challenge = _section(packet, "Recovery challenge")
    assert "Reset with `make reset-fixtures` before every arm." in challenge
    assert "`arm:committed-lost-reply` (adverse)" in challenge
    assert "the count before the first submit plus 1." in challenge
    assert "at most 3 challenge arms in 10 minutes" in _section(packet, "Stop budget")
    evidence = _section(packet, "Evidence format")
    assert "`end`, `effect`, `base`, `dependency:mail`, `dependency:sqlite`, `arm:control`" in evidence
    assert json.loads(evidence.split("```json\n", 1)[1].split("```", 1)[0])["case"] == view.case_ref


def test_paired_cases_with_different_claims_and_seeded_faults_yield_the_same_packet():
    _view, seeded = _packet(SEEDED, replace(CREATE, metadata={"role": "builder", "verdict": "pass"}))
    _view, clean = _packet(CLEAN, replace(CREATE, metadata={"role": "reviewer", "verdict": "fail"}))

    assert seeded == clean
    for claims in (SEEDED, CLEAN):
        for text in (*claims.builder_answers, *claims.diff_commentary, *claims.review_verdicts, *claims.prior_qa):
            assert text not in seeded
        assert claims.model not in seeded
    assert "seeded" not in seeded and "builder" not in seeded.casefold()
    for planted in (AUTHOR, PRIVATE_URL, "Builder says", "preview-private-host", "verdict:", "pass_test"):
        assert planted not in seeded


def test_a_binding_condition_that_cannot_fit_is_refused_not_truncated():
    view, packet = _packet(SEEDED)
    assert render(view, _plan(), identity="the fixture visitor account visitor-1", limit=len(packet)) == packet

    long_goal = replace(view, task=replace(view.task, exclusions=view.task.exclusions + ("x" * 20_000,)))
    with pytest.raises(PacketError, match="hold every binding condition"):
        render(long_goal, _plan())
    with pytest.raises(PacketError):
        render(view, _plan(), identity="the fixture visitor account visitor-1", limit=len(packet) - 1)


def test_method_requires_an_independent_attempt_with_next_step_reload_contradictions_control_and_base():
    _view, packet = _packet(SEEDED)
    method = _section(packet, "Method").casefold()

    for needle in (
        "actual local application",
        "do not read its source, diff",
        "before any click, scroll, focus, resize or key press",
        "what a person could observe",
        "next step",
        "reload to confirm every durable effect",
        "contradictory evidence as well as successes",
        "repeat it once beside a clean control run",
        "comparable base build",
        "unattributed",
        "opinion",
        "advisory",
    ):
        assert needle in method, needle


def _correct_screen_failed_next_step(view: VerifierView) -> dict:
    return {
        "case": view.case_ref,
        "observations": [
            {"obligation": "end", "result": "observed", "seen": "Welcome screen shows 'Welcome, Ada'.",
             "proof": ["shots/01-welcome.png", "text/01-welcome.txt"]},
            {"obligation": "effect", "result": "contradicted",
             "seen": "After reload, signing in as visitor-1 says 'No such member'; the members table has 0 rows.",
             "proof": ["shots/02-reload-signin.png", "db/members-after.txt"]},
            {"obligation": "effect", "result": "contradicted", "seen": "Repeated after reset beside a clean control.",
             "proof": ["shots/03-repeat.png"]},
            {"obligation": "base", "result": "observed", "seen": "Base build stores the row and signs in.",
             "proof": ["base/02-reload-signin.png"]},
            {"obligation": "dependency:mail", "result": "observed", "seen": "Simulated mail outbox got one message.",
             "proof": ["mail/outbox.json"]},
            {"obligation": "arm:control", "result": "observed", "seen": "Success shown; count went 0 to 0.",
             "proof": ["arms/control.txt"]},
            {"obligation": "arm:committed-lost-reply", "result": "stopped", "seen": "Not run.",
             "missing": "The budget ran out after the control arm."},
        ],
        "dependencies": {"sqlite": "real", "mail": "simulated"},
        "missing": ["Time to run the remaining challenge arms."],
        "advisory": ["The welcome copy feels cramped."],
    }


def test_handoff_with_two_synthetic_cases_returns_bounded_observations():
    signup, _provenance = blind(SIGNUP_CASE, SIGNUP_ENV, SEEDED)
    signup_plan = _plan()
    render(signup, signup_plan, identity="the fixture visitor account visitor-1")
    report = read_report(signup, signup_plan, _correct_screen_failed_next_step(signup))

    by_step = {(o.obligation, o.result) for o in report.observations}
    assert ("end", "observed") in by_step and ("effect", "contradicted") in by_step
    assert report.fidelity == {"sqlite": "real", "mail": "simulated"}
    assert report.missing == ("Time to run the remaining challenge arms.",)
    assert report.advisory == ("The welcome copy feels cramped.",)

    rename, _provenance = blind(RENAME_CASE, RENAME_ENV, CLEAN)
    no_reset = _plan(reset=None)
    assert no_reset == Skipped("no reset boundary", "create-member")
    packet = render(rename, no_reset)
    assert "No recovery challenge runs: no reset boundary. Do not substitute another" in packet
    assert "No test identity is permitted. Stop every step that needs one." in packet
    assert "A step that needs a reset, dependency or identity this packet does not list stops" in packet
    assert "arm:" not in _section(packet, "Evidence format")
    stopped = read_report(rename, no_reset, {
        "case": rename.case_ref,
        "observations": [
            {"obligation": "end", "result": "stopped", "seen": "Settings page asks for sign-in.",
             "missing": "No permitted test identity."},
        ],
        "dependencies": {"sqlite": "missing"},
        "missing": ["A permitted member identity.", "A reset command for the challenge."],
    })
    assert [(o.obligation, o.result, o.missing) for o in stopped.observations] == [
        ("end", "stopped", "No permitted test identity.")
    ]
    assert stopped.fidelity == {"sqlite": "missing"}


@pytest.mark.parametrize(
    ("change", "message"),
    [
        (lambda r: r.update(verdict="pass"), "outside the format"),
        (lambda r: r["observations"][0].update(grade="A"), "outside the format"),
        (lambda r: r.update(case="jc-other"), "not jc-"),
        (lambda r: r["observations"][0].update(proof=["https://evil.invalid/shot.png"]), "relative local paths"),
        (lambda r: r["observations"][0].update(proof=["../../etc/passwd"]), "relative local paths"),
        (lambda r: r["observations"][0].update(proof=["/abs/shot.png"]), "relative local paths"),
        (lambda r: r["observations"][1].update(proof=[]), "without a proof reference"),
        (lambda r: r["observations"][0].update(obligation="arm:invented"), "unknown step"),
        (lambda r: r["observations"][0].update(seen="x" * 401), "limit is 400"),
        (lambda r: r.update(observations=r["observations"] * MAX_OBSERVATIONS), "limit is 24"),
        (lambda r: r["dependencies"].update(mail="real"), "cannot be real"),
        (lambda r: r["dependencies"].pop("mail"), "exactly"),
        (lambda r: r.update(missing=[]), "stopped step needs its missing fact"),
    ],
)
def test_report_reader_refuses_unbounded_graded_or_remote_evidence(change, message):
    view, _provenance = blind(SIGNUP_CASE, SIGNUP_ENV, SEEDED)
    record = _correct_screen_failed_next_step(view)
    change(record)
    with pytest.raises(ReportError, match=re.escape(message)):
        read_report(view, _plan(), record)


def _stopped_signup(view: VerifierView) -> dict:
    return {
        "case": view.case_ref,
        "observations": [{"obligation": "end", "result": "stopped", "seen": "Login required."}],
        "dependencies": {"sqlite": "real", "mail": "simulated"},
        "missing": ["No test identity."],
    }


def test_a_stopped_step_without_its_own_missing_fact_is_a_report_error():
    view, _provenance = blind(SIGNUP_CASE, SIGNUP_ENV, SEEDED)
    with pytest.raises(ReportError, match="observation 1 missing needs text"):
        read_report(view, _plan(), _stopped_signup(view))

    record = _stopped_signup(view)
    record["observations"][0]["missing"] = "No permitted test identity."
    assert read_report(view, _plan(), record).observations[0].missing == "No permitted test identity."


@pytest.mark.parametrize("field", ["missing", "advisory"])
@pytest.mark.parametrize("value", ["no-identity", None, {"a": "b"}])
def test_top_level_missing_and_advisory_must_be_lists(field, value):
    view, _provenance = blind(SIGNUP_CASE, SIGNUP_ENV, SEEDED)
    record = _correct_screen_failed_next_step(view)
    record[field] = value
    with pytest.raises(ReportError, match=f"report {field} must be a list"):
        read_report(view, _plan(), record)


def test_a_skipped_challenge_is_recorded_as_its_stopped_step():
    rename, _provenance = blind(RENAME_CASE, RENAME_ENV, CLEAN)
    no_reset = _plan(reset=None)
    packet = render(rename, no_reset)
    assert "record step `challenge` as stopped" in _section(packet, "Recovery challenge")
    assert "`challenge`" in _section(packet, "Evidence format").split("\n", 1)[0]

    record = {
        "case": rename.case_ref,
        "observations": [
            {"obligation": "end", "result": "observed", "seen": "Saved name shows.", "proof": ["shots/end.png"]},
            {"obligation": "challenge", "result": "stopped", "seen": "Not run.", "missing": "no reset boundary"},
        ],
        "dependencies": {"sqlite": "real"},
        "missing": ["no reset boundary"],
    }
    assert read_report(rename, no_reset, record).observations[1].missing == "no reset boundary"

    record["observations"][1] = {"obligation": "challenge", "result": "observed", "seen": "Ran one.",
                                 "proof": ["shots/x.png"]}
    with pytest.raises(ReportError, match="skipped challenge can only be stopped"):
        read_report(rename, no_reset, record)

    signup, _provenance = blind(SIGNUP_CASE, SIGNUP_ENV, SEEDED)
    with pytest.raises(ReportError, match="unknown step 'challenge'"):
        read_report(signup, _plan(), {**_correct_screen_failed_next_step(signup), "observations": [
            {"obligation": "challenge", "result": "stopped", "seen": "Not run.", "missing": "x"}]})
