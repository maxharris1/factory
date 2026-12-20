import json
from dataclasses import replace

import pytest

from lib import eval_parent_cohort
from lib.initiative_acceptance import intent_revision
from lib.initiative_outcome_report import report
from lib.journey_parent_export import EvidenceMatch, ParentEntry, assess_parents
from scripts import journey_verify
from tests.test_initiative_outcome_report import BASE_HEAD, HEAD, OLD_HEAD, PROJECT, initiative, passing_checks, promise

AS_OF = "2026-12-20T00:00:00Z"
NOW = 1_800_000_000
PARENT = "p-6940"
JOURNEY = "stock.recount"
REVISION = intent_revision(initiative())
BROKEN = "11" * 32
GREEN = "22" * 32


def grouped(digest):
    return bytes.fromhex(digest).hex(":", 8 if len(digest) == 64 else 4)


def entry(event, *, verdict="contradicted", attribution="introduced", head=HEAD, complete=True, **fields):
    return {
        "project": PROJECT,
        "parent": PARENT,
        "journey": JOURNEY,
        "intent_revision": REVISION,
        "required_qa": "pass",
        "status": "eligible",
        "base": grouped(BASE_HEAD),
        "head": grouped(head),
        "protocol": "journey-verify/1:" + grouped("ab" * 32),
        "event_id": grouped(event),
        "verdict": verdict,
        "completed": complete,
        "complete": complete,
        "attribution": attribution if verdict == "contradicted" else None,
        "incomplete_reasons": [] if complete else ["no-adapter"],
        "artifacts_verified": 3,
        "execution": "executed",
        **fields,
    }


def results(*entries, scope="independent", rehearsal=False, mode="offline-independent", project=PROJECT):
    provenance = {"project_id": project, "mode": mode, "scope": scope, "rehearsal": rehearsal}
    return {"provenance": provenance, "entries": list(entries)}


def match(event, *, outcome_id="offline-sync", proof_id="sync", observed_at="2026-12-19T12:00:00Z", **fields):
    values = {
        "event_id": grouped(event),
        "parent": PARENT,
        "journey": JOURNEY,
        "outcome_id": outcome_id,
        "proof_id": proof_id,
        "from_step": "edit offline",
        "to_step": "reconnect",
        "severity": "major",
        "observed_at": observed_at,
    }
    return EvidenceMatch(**(values | fields))


def parent(**fields):
    return ParentEntry(PARENT, replace(promise(passing_checks()), project_id=PROJECT), **fields)


def assess(records, matches, *, parents=None, project=PROJECT, as_of=AS_OF):
    return assess_parents(project, parents or [parent()], records, matches, as_of=as_of)


def cohort_report(observations):
    register = eval_parent_cohort.parse_register({
        "schema_version": 1,
        "project": PROJECT,
        "rows": [{
            "parent": PARENT, "journey": JOURNEY, "project": PROJECT, "created_at": "2026-12-13T00:00:00Z",
            "route": "factory", "original": True, "user_facing": True, "challenge": False,
        }],
    })
    claim = {"parent": PARENT, "journey": JOURNEY, "project": PROJECT, "kind": "claim", "at": "2026-12-14T00:00:00Z"}
    parsed = eval_parent_cohort.parse_observations(
        {"schema_version": 1, "project": PROJECT, "records": [claim, *observations]}, register
    )
    return eval_parent_cohort.report(eval_parent_cohort.enroll(register), parsed, AS_OF)


def test_integrate_broken_next_step_contradicts_two_green_children():
    baseline = report(parent().promise, now=NOW)
    assert baseline.verification == "verified"
    assert (baseline.implementation.done, baseline.implementation.total) == (2, 2)

    records = [results(entry(BROKEN), entry(GREEN, verdict="supported"))]
    assessed = assess(records, [match(BROKEN), match(GREEN, outcome_id="scan-count", proof_id="scan")])[PARENT]

    row = assessed.outcome
    assert row.verification == "failed"
    assert row.implementation == baseline.implementation
    assert row.obligations == baseline.obligations
    assert assessed.required_qa == ("pass", "pass")
    assert assessed.journey_status == "matched"

    (broken,) = assessed.contradictions
    assert (broken.evidence.match.from_step, broken.evidence.match.to_step) == ("edit offline", "reconnect")
    assert (broken.evidence.match.outcome_id, broken.evidence.match.proof_id, broken.owner_id) == (
        "offline-sync", "sync", "syncer",
    )
    assert broken.outcome_text == "An offline edit syncs on reconnect."
    assert broken.outcome_source == "ac"
    assert broken.proof_method == "Edit offline, reconnect and read the synced count."
    assert broken.evidence.match.event_id == grouped(BROKEN)
    assert broken.evidence.protocol.startswith("journey-verify/1:")
    assert (broken.evidence.head, broken.evidence.base_head, broken.evidence.artifacts_verified) == (
        HEAD, BASE_HEAD, 3,
    )
    assert broken.evidence.attribution == "introduced"
    assert broken.evidence.material is True
    assert (broken.attribution.cause, broken.attribution.role) == ("product-defect", "builder")

    (transition,) = row.contradictions
    assert (transition.kind, transition.outcome_id, transition.proof_id, transition.owner_id) == (
        "transition", "offline-sync", "sync", "syncer",
    )
    assert (transition.from_step, transition.to_step, transition.head, transition.base_head) == (
        "edit offline", "reconnect", HEAD, BASE_HEAD,
    )
    assert transition.attribution == broken.attribution

    contradicted, verified = sorted(assessed.audit_observations, key=lambda item: item["result"])
    assert contradicted == {
        "parent": PARENT, "journey": JOURNEY, "project": PROJECT, "kind": "audit",
        "at": "2026-12-19T12:00:00Z", "report": BROKEN, "result": "contradicted",
        "material": True, "severity": "major",
    }
    assert verified["result"] == "verified" and "material" not in verified and "severity" not in verified
    cohort = cohort_report(assessed.audit_observations)
    assert cohort.material_false_passes == ((PARENT, JOURNEY, "major"),)


def test_integrate_inherited_stale_and_incomplete_evidence():
    inherited = assess([results(entry(BROKEN, attribution="inherited"))], [match(BROKEN)])[PARENT]
    assert inherited.outcome.verification == "failed"
    assert inherited.contradictions[0].evidence.material is False
    assert inherited.contradictions[0].attribution.cause == "pre-existing"
    assert inherited.audit_observations[0]["material"] is False

    baseline = report(parent().promise, now=NOW)
    for record, status in (
        (entry(BROKEN, head=OLD_HEAD), "stale-head"),
        (entry(BROKEN, complete=False), "evaluator-error"),
        (entry(BROKEN, verdict="inconclusive"), "evaluator-error"),
        (entry(BROKEN, execution="missing-adapter"), "evaluator-error"),
    ):
        assessed = assess([results(record)], [match(BROKEN)])[PARENT]
        assert assessed.evidence[0].status == status
        assert assessed.journey_status == status
        assert assessed.outcome == baseline
        assert assessed.audit_observations == ()

    late = assess([results(entry(BROKEN))], [match(BROKEN, observed_at="2026-12-21T00:00:00Z")])[PARENT]
    assert late.outcome == baseline
    assert late.journey_status == "no-run"


def test_integrate_retry_prefers_completed_entry():
    records = [results(entry(BROKEN, complete=False)), results(entry(BROKEN))]
    assert assess(records, [match(BROKEN)])[PARENT].outcome.verification == "failed"
    reversed_records = list(reversed(records))
    assert assess(reversed_records, [match(BROKEN)])[PARENT].outcome.verification == "failed"
    with pytest.raises(ValueError, match="^conflicting-event"):
        assess([results(entry(BROKEN)), results(entry(BROKEN, verdict="supported"))], [match(BROKEN)])


@pytest.mark.parametrize(
    ("kwargs", "reason"),
    [
        ({"records": [results(entry(BROKEN), project="other")]}, "mixed-project"),
        ({"records": [results(entry(BROKEN, project="other"))]}, "mixed-project"),
        ({"parents": [ParentEntry(PARENT, promise(passing_checks()))]}, "mixed-project"),
        ({"matches": [match(BROKEN, proof_id="scan")]}, "unknown-obligation"),
        ({"matches": [match(BROKEN), match(BROKEN)]}, "duplicate-match"),
        ({"matches": [match(GREEN)]}, "unknown-event"),
        ({"matches": [match(BROKEN, journey="other.journey")]}, "match-mismatch"),
        ({"parents": [parent(intent_revision="f" * 16)]}, "revision-drift"),
        ({"as_of": "2026-12-20T00:00:00"}, "invalid-timestamp"),
        ({"matches": [match(BROKEN, observed_at="2026-12-19T12:00:00.1234567Z")]}, "invalid-timestamp"),
    ],
)
def test_integrate_refusals(kwargs, reason):
    args = {"records": [results(entry(BROKEN))], "matches": [match(BROKEN)]} | kwargs
    with pytest.raises(ValueError, match=f"^{reason}:"):
        assess(args.pop("records"), args.pop("matches"), **args)


def test_integrate_control_run_and_rehearsal_never_create_production_audit(tmp_path):
    control = journey_verify.run_batch(
        journey_verify.load_batch(json.dumps(journey_verify.build_control_batch())),
        out_dir=tmp_path / "out",
        rehearsal=True,
    )
    first = control["entries"][0]
    control_parent = ParentEntry(
        first["parent"],
        replace(promise(passing_checks()), project_id=journey_verify.CONTROL_PROJECT),
        intent_revision=first["intent_revision"],
    )
    control_match = replace(match(first["event_id"].replace(":", "")), parent=first["parent"], journey=first["journey"])
    (assessed,) = assess_parents(
        journey_verify.CONTROL_PROJECT, [control_parent], [control], [control_match], as_of=AS_OF
    ).values()
    assert assessed.evidence[0].production is False
    assert assessed.journey_status == "evaluator-error"
    assert assessed.audit_observations == ()
    assert assessed.outcome == report(control_parent.promise, now=NOW)

    baseline = report(parent().promise, now=NOW)
    no_evidence = cohort_report(())
    for record in (
        results(entry(BROKEN), scope="control", rehearsal=True, mode="offline-rehearsal"),
        results(entry(BROKEN), scope="control"),
        results(entry(BROKEN), mode="offline-rehearsal"),
        results(entry(BROKEN), rehearsal=None),
        results(entry(BROKEN, scope="control")),
        results(entry(BROKEN, rehearsal=True)),
    ):
        rehearsed = assess([record], [match(BROKEN)])[PARENT]
        assert rehearsed.evidence[0].production is False
        assert rehearsed.evidence[0].status == "matched"
        assert rehearsed.journey_status == "rehearsal-only"
        assert rehearsed.contradictions == ()
        assert rehearsed.outcome == baseline
        assert rehearsed.audit_observations == ()
        assert cohort_report(rehearsed.audit_observations) == no_evidence

    with pytest.raises(ValueError, match="^mixed-project:"):
        assess([control], [control_match])


def test_integrate_rehearsal_twin_never_masks_production_contradiction():
    rehearsal = results(entry(BROKEN), scope="control", rehearsal=True, mode="offline-rehearsal")
    production = results(entry(BROKEN))
    for records in ([rehearsal, production], [production, rehearsal]):
        assessed = assess(records, [match(BROKEN)])[PARENT]
        assert assessed.outcome.verification == "failed"
        assert len(assessed.contradictions) == 1
        assert len(assessed.audit_observations) == 1
        assert assessed.evidence[0].production is True

    only_rehearsals = [rehearsal, results(entry(BROKEN), mode="offline-rehearsal")]
    assessed = assess(only_rehearsals, [match(BROKEN)])[PARENT]
    assert assessed.journey_status == "rehearsal-only"
    assert assessed.audit_observations == ()


@pytest.mark.parametrize("verdict", ["supported", "contradicted"])
def test_integrate_foreign_initiative_supplies_no_overlay_or_audit(verdict):
    own = parent()
    foreign = replace(own, promise=replace(own.promise, initiative_id="other-initiative"))
    assessed = assess([results(entry(BROKEN, verdict=verdict))], [match(BROKEN)], parents=[foreign])[PARENT]
    assert assessed.outcome == report(foreign.promise, now=NOW)
    assert assessed.outcome.verification == "missing_proof"
    assert assessed.contradictions == ()
    assert assessed.audit_observations == ()
    assert cohort_report(assessed.audit_observations) == cohort_report(())

    owned = assess([results(entry(BROKEN, verdict=verdict))], [match(BROKEN)], parents=[own])[PARENT]
    assert len(owned.audit_observations) == 1
