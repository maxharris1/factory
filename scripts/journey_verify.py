import hashlib
import json

from lib import intent_snapshot, journey_case, journey_challenge
from lib.evidence.criteria import CriteriaEvidence, Criterion
from lib.evidence.scenarios import Scenario
from lib.intent_snapshot import IntentSnapshot
from lib.journey_case import JourneyCase, Subject
from lib.project_identity import ProjectIdentityRegistry, project_id
from lib.qa_charter import Budget, Intent
from lib.qa_exploration import HANDOVER_MARGIN_MINUTES
from scripts.parent_verification_report import Refused


def _canonical(record: dict) -> str:
    return json.dumps(record, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _check_version(raw: dict, expected: int) -> None:
    if not isinstance(raw, dict) or type(raw.get("version")) is not int or raw["version"] != expected:
        raise Refused("version-mismatch")


def verify_intent_record(raw: dict, *, parent: str, intent_revision: str) -> IntentSnapshot:
    _check_version(raw, intent_snapshot.VERSION)
    try:
        snap = intent_snapshot.read_record(raw)
        criteria = tuple(Criterion(r.ac, r.outcome) for r in snap.requirements)
        if any(not isinstance(c.id, str) or not c.id.strip() for c in criteria):
            raise Refused("invalid-intent")
        if len({c.id for c in criteria}) != len(criteria):
            raise Refused("invalid-intent")
        evidence = CriteriaEvidence(
            snap.issue_key, snap.issue_url, snap.source, snap.source_url,
            text="",
            criteria=criteria,
            cut=None,
            qa_criteria=tuple(r.ac for r in snap.requirements if r.owner == "qa"),
        )
        rebuilt = intent_snapshot.freeze(
            evidence,
            exclusions=snap.exclusions,
            decisions=tuple(r.decision for r in snap.decisions),
            authorities={
                r.decision.author for r in snap.decisions if r.status != "missing-authority" and r.decision.author
            },
        )
        if _canonical(intent_snapshot.to_record(rebuilt)) != _canonical(raw):
            raise Refused("tampered-intent")
    except (AttributeError, KeyError, TypeError, ValueError):
        raise Refused("invalid-intent") from None
    if (snap.issue_key, snap.revision) != (parent, intent_revision):
        raise Refused("intent-binding")
    return snap


def verify_case_record(
    raw: dict, *, intent: IntentSnapshot, subject: Subject, project: str, projects: ProjectIdentityRegistry
) -> JourneyCase:
    _check_version(raw, journey_case.VERSION)
    try:
        case = journey_case.read_record(raw, intent=intent, subject=subject, projects=projects)
        if _canonical(journey_case.to_record(case)) != _canonical(raw):
            raise Refused("tampered-case")
        if project_id(case.project) != project_id(project):
            raise Refused("case-binding")
    except journey_case.CaseError as exc:
        if str(exc).startswith("journey case record changed"):
            raise Refused("tampered-case") from None
        if str(exc).startswith(("intent changed", "subject changed", "mixed project")):
            raise Refused("case-binding") from None
        raise Refused("invalid-case") from None
    except (AttributeError, KeyError, TypeError, ValueError):
        raise Refused("invalid-case") from None
    return case


def verify_challenge_record(raw: dict, *, case: JourneyCase, intent: IntentSnapshot) -> journey_challenge.Plan:
    if not isinstance(raw, dict):
        raise Refused("invalid-challenge")
    try:
        body = {k: v for k, v in raw.items() if k != "digest"}
        if raw.get("digest") != hashlib.sha256(_canonical(body).encode()).hexdigest():
            raise Refused("tampered-challenge")

        promise = body["promise"]
        scenario = Scenario(promise["scenario"], promise["criterion"], "", promise["passes"], None, ())
        transition = journey_challenge.Transition(**body["transition"])
        writes, reset = body["writes"], body["reset"]["command"]
        arms, minutes = body["budget"]["arms"], body["budget"]["minutes"]
        if type(writes) is not bool or type(arms) is not int or type(minutes) is not int:
            raise Refused("invalid-challenge")
        if transition.adds is not None and type(transition.adds) is not int:
            raise Refused("invalid-challenge")
        fields = (
            scenario.id, scenario.criterion, scenario.passes, transition.id, transition.capability,
            transition.consequence, body["environment"], reset,
        )
        if not all(isinstance(value, str) for value in fields):
            raise Refused("invalid-challenge")
        request_intent = Intent(
            scenario,
            target="",
            consequences=frozenset({transition.consequence}),
            fixtures=frozenset(body["fixtures"]),
            environment=body["environment"],
            action="write" if writes else "read",
        )
        request = journey_challenge.Request(
            request_intent, (transition,), reset, 60 * (minutes + HANDOVER_MARGIN_MINUTES)
        )
        plan = journey_challenge.plan(request, Budget(arms))
    except (KeyError, TypeError, ValueError):
        raise Refused("invalid-challenge") from None
    if not isinstance(plan, journey_challenge.Plan) or json.loads(journey_challenge.serialize(plan)) != raw:
        raise Refused("catalog-forgery")
    if (case.parent, case.revision) != (intent.issue_key, intent.revision):
        raise Refused("challenge-binding")
    requirement = next((r for r in intent.requirements if r.id == case.requirement), None)
    if requirement is None or scenario.criterion != requirement.ac:
        raise Refused("challenge-binding")
    return plan
