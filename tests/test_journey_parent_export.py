import json
import math
from copy import deepcopy
from dataclasses import replace
from datetime import datetime, timedelta

import pytest

from lib import eval_parent_cohort
from lib.initiative_acceptance import intent_revision
from lib.initiative_outcome_report import report
from lib.journey_parent_export import EvidenceMatch, ParentEntry, assess_parents, export_decision, reconcile_cohort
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


def intake(name=PARENT, day=13, **fields):
    return {
        "parent": name, "journey": JOURNEY, "project": PROJECT, "created_at": f"2026-12-{day:02d}T00:00:00Z",
        "route": "factory", "original": True, "user_facing": True, "challenge": False, **fields,
    }


def register_for(*rows):
    return {"schema_version": 1, "project": PROJECT, "rows": list(rows)}


def observation(name, kind, at="2026-12-14T00:00:00Z", **fields):
    return {"project": PROJECT, "parent": name, "journey": JOURNEY, "kind": kind, "at": at, **fields}


def observations_for(*records, project=PROJECT):
    return {"schema_version": 1, "project": project, "records": list(records)}


def cohort_report(observations):
    register = eval_parent_cohort.parse_register(register_for(intake()))
    raw = observations_for(observation(PARENT, "claim"), *observations)
    parsed = eval_parent_cohort.parse_observations(raw, register)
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


def test_cohort_reconciles_each_parent_once_at_creation_plus_168h():
    register = register_for(
        intake("late", 12), intake("challenge", 10, challenge=True), intake(PARENT, 9),
        intake("unproved", 10), intake("green", 11), intake("child", 12, original=False),
    )
    frozen = deepcopy(register)
    digest = eval_parent_cohort.register_digest(eval_parent_cohort.parse_register(register))
    parents = [
        parent(), ParentEntry("unproved", replace(promise(), project_id=PROJECT)),
        *(replace(parent(), parent=name) for name in ("green", "late", "challenge")),
    ]
    green_at = "2026-12-18T00:00:00Z"
    claim = observation("green", "claim", report="carried")
    exported = observation("green", "audit", green_at, report=GREEN, result="verified")
    observations = observations_for(
        observation(PARENT, "claim"), observation("unproved", "merged"), observation("late", "merged"),
        observation("late", "claim"), observation("challenge", "claim"),
        dict(claim, child="one", pr="1"), dict(claim, child="two", pr="2"), exported,
    )
    late, challenge = "33" * 32, "44" * 32
    green = entry(GREEN, parent="green", verdict="supported")
    records = [
        results(entry(BROKEN), green, entry(late, parent="late"), entry(challenge, parent="challenge")),
        results(green),
    ]
    matches = [
        match(BROKEN, observed_at="2026-12-15T23:59:59Z"),
        match(GREEN, parent="green", observed_at=green_at),
        match(late, parent="late", observed_at="2026-12-19T00:00:01Z"),
        match(challenge, parent="challenge", observed_at="2026-12-16T12:00:00Z"),
    ]
    result = reconcile_cohort(
        register, digest, observations, iter(parents), iter(records), iter(matches), as_of=AS_OF
    )

    assert register == frozen
    assert result.register_digest == digest
    assert result.enrollment.excluded == (("child", JOURNEY, "not an original request"),)
    assert result.cohort.scoring.reconciled
    assert result.cohort.verified_fraction == eval_parent_cohort.Fraction(1, 4, 0.25)
    assert result.cohort.claimed_pass_audit_coverage == eval_parent_cohort.Fraction(2, 3, 2 / 3)
    assert result.cohort.material_false_passes == ((PARENT, JOURNEY, "major"),)
    scores = result.cohort.scoring.parents
    assert [(s.parent, s.state) for s in scores] == [
        (PARENT, "contradicted"), ("unproved", "unknown"), ("green", "verified"), ("late", "unknown"),
    ]
    (selected,) = result.challenges.scoring.parents
    assert (selected.parent, selected.state) == ("challenge", "contradicted")
    for score in (*scores, selected):
        assert datetime.fromisoformat(score.deadline) - datetime.fromisoformat(score.created_at) == timedelta(hours=168)
    (correction,) = scores[-1].corrections
    assert (correction.report, correction.result) == (late, "contradicted")
    assert result.assessments["late"].outcome.verification == "failed"
    assert result.assessments["unproved"].journey_status == "no-run"
    assert result.assessments["unproved"].outcome.verification == "missing_proof"
    assert result.assessments["green"].audit_observations == (exported,)
    assert result.assessments["challenge"].required_qa == ("pass",)


def test_cohort_records_one_late_pass_across_children_and_reexport():
    register = register_for(intake(day=12))
    digest = eval_parent_cohort.register_digest(eval_parent_cohort.parse_register(register))
    audit = observation(PARENT, "audit", AS_OF, report=GREEN, result="verified")
    observations = observations_for(dict(audit, child="one"), dict(audit, child="two"))
    result = reconcile_cohort(
        register, digest, observations, [parent()], [results(entry(GREEN, verdict="supported"))],
        [match(GREEN, observed_at=AS_OF)], as_of=AS_OF,
    )
    (score,) = result.cohort.scoring.parents
    assert score.state == "unfinished"
    (correction,) = score.corrections
    assert (correction.report, correction.result) == (GREEN, "verified")
    assert observations["records"] == [dict(audit, child="one"), dict(audit, child="two")]


def test_cohort_stops_at_twenty_and_withholds_rehearsal_and_future_audits():
    names = [f"p{n:02d}" for n in range(1, 22)]
    register = register_for(*(intake(name) for name in reversed(names)))
    digest = eval_parent_cohort.register_digest(eval_parent_cohort.parse_register(register))
    parents = [replace(parent(), parent=name) for name in names]
    records = [
        results(entry(GREEN, parent="p01", verdict="supported"), rehearsal=True),
        results(entry(BROKEN, parent="p02")),
    ]
    matches = [match(GREEN, parent="p01"), match(BROKEN, parent="p02", observed_at="2026-12-20T00:00:01Z")]
    result = reconcile_cohort(register, digest, observations_for(), parents[:20], records, matches, as_of=AS_OF)

    assert [s.parent for s in result.cohort.scoring.parents] == names[:20]
    assert result.cohort.scoring.counts["unfinished"] == 20
    assert result.assessments["p01"].journey_status == "rehearsal-only"
    assert result.assessments["p02"].journey_status == "no-run"
    assert result.cohort.scoring.parents[1].corrections == ()
    assert result.enrollment.beyond_boundary[0].parent == "p21"
    with pytest.raises(ValueError, match="^unenrolled-parent: p21"):
        reconcile_cohort(register, digest, observations_for(), parents, records, matches, as_of=AS_OF)


@pytest.mark.parametrize(
    ("overrides", "reason"),
    [
        (
            {"register": register_for(intake(route="direct"), intake("child", original=False))},
            "register-digest-mismatch",
        ),
        ({"observations": observations_for(project="other")}, "mixed-project"),
        ({"results_records": [results(entry(BROKEN), project="other")]}, "mixed-project"),
        ({"parents": [ParentEntry(PARENT, promise())]}, "mixed-project"),
        (
            {
                "parents": [parent(intent_revision="old")],
                "results_records": [results(entry(BROKEN, intent_revision="old"))],
            },
            "revision-drift",
        ),
        ({"results_records": [results(entry(BROKEN, intent_revision="old"))]}, "revision-drift"),
        (
            {"results_records": [results(entry(BROKEN)), results(entry(BROKEN, intent_revision="old"))]},
            "revision-drift",
        ),
        ({"parents": [parent(), replace(parent(), parent="child")]}, "unenrolled-parent"),
        ({"parents": []}, "missing-parent"),
        (
            {"matches": [match(BROKEN, journey="other")], "results_records": [results(entry(BROKEN, journey="other"))]},
            "match-mismatch",
        ),
        (
            {"observations": observations_for(observation(PARENT, "audit", report=BROKEN, result="verified"))},
            f"report {BROKEN} conflicts",
        ),
    ],
)
def test_cohort_refuses_inconsistent_inputs(overrides, reason):
    register = register_for(intake(), intake("child", original=False))
    args = {
        "register": register,
        "expected_digest": eval_parent_cohort.register_digest(eval_parent_cohort.parse_register(register)),
        "observations": observations_for(),
        "parents": [parent()], "results_records": [results(entry(BROKEN))], "matches": [match(BROKEN)],
    }
    with pytest.raises(ValueError, match=f"^{reason}"):
        reconcile_cohort(**(args | overrides), as_of=AS_OF)


DECIDED_AT = "2026-12-15T12:00:00Z"
CHALLENGE_RUN, INHERITED_RUN, FLAKY_RUN = "55" * 32, "66" * 32, "77" * 32


def decision_inputs(severity="major", challenge_severity="critical", green_costs=(120, 0.5)):
    register = register_for(
        intake("green", 9), intake(PARENT, 9), intake("inherit", 10), intake("unproved", 10), intake("flaky", 11),
        intake("fresh", 15), intake("challenge", 10, challenge=True), intake("child", 12, original=False),
    )
    names = ("green", PARENT, "inherit", "flaky", "fresh", "challenge")
    parents = [ParentEntry("unproved", replace(promise(), project_id=PROJECT))]
    parents += [replace(parent(), parent=name) for name in names]
    observations = observations_for(
        *(observation(name, "claim") for name in ("green", PARENT, "inherit", "challenge")),
        observation("unproved", "merged"), observation("flaky", "merged"),
        observation("green", "spend", report="receipt", cost_usd=2.0),
    )
    records = [results(
        entry(GREEN, parent="green", verdict="supported"),
        entry(BROKEN),
        entry(INHERITED_RUN, parent="inherit", attribution="inherited"),
        entry(FLAKY_RUN, parent="flaky", complete=False),
        entry(CHALLENGE_RUN, parent="challenge"),
    )]
    runtime, cost = green_costs
    matches = [
        match(GREEN, parent="green", observed_at=DECIDED_AT, runtime_seconds=runtime, cost_usd=cost),
        match(BROKEN, severity=severity, observed_at=DECIDED_AT, runtime_seconds=60, cost_usd=0.25),
        match(INHERITED_RUN, parent="inherit", observed_at=DECIDED_AT, runtime_seconds=30, cost_usd=0.1),
        match(FLAKY_RUN, parent="flaky", observed_at=DECIDED_AT),
        match(CHALLENGE_RUN, parent="challenge", severity=challenge_severity, observed_at=DECIDED_AT),
    ]
    digest = eval_parent_cohort.register_digest(eval_parent_cohort.parse_register(register))
    return {
        "register": register, "expected_digest": digest, "observations": observations,
        "parents": parents, "results_records": records, "matches": matches,
    }


def decide(**fixture):
    return export_decision(reconcile_cohort(**decision_inputs(**fixture), as_of=AS_OF))


def fraction(numerator, denominator):
    return {"numerator": numerator, "denominator": denominator, "rate": numerator / denominator}


def measure(observed, expected, known_total, total):
    status = "measured" if total is not None else "unknown"
    return {
        "status": status, "observed": observed, "expected": expected, "missing": expected - observed,
        "known_total": known_total, "total": total,
    }


def spend(observed, expected, known_total):
    return {
        "observed": observed, "expected": expected, "missing": expected - observed, "known_total": known_total,
        "total": None, "per_verified": None, "status": "unknown",
    }


def states(**counts):
    return dict.fromkeys(("immature", "verified", "contradicted", "unknown", "unfinished", "abandoned"), 0) | counts


def test_decision_golden_export():
    inputs = decision_inputs()
    exported = export_decision(reconcile_cohort(**inputs, as_of=AS_OF))
    assert exported == {
        "mode": "offline-read-only",
        "gate_effect": "none",
        "register_digest": inputs["expected_digest"],
        "as_of": AS_OF,
        "cohort": {
            "eligible": fraction(6, 20) | {"shortfall": 14, "excluded": 1, "unresolved_before_boundary": 0},
            "reached": fraction(3, 6),
            "proved": fraction(1, 6),
            "contradicted": fraction(2, 6),
            "unknown": fraction(2, 6),
            "states": states(immature=1, verified=1, contradicted=2, unknown=2),
            "audit_coverage": fraction(3, 3),
            "errors": {
                "material_false_passes": [[PARENT, JOURNEY, "major"]],
                "missing_proof": ["unproved"],
                "inherited_failures": [["inherit", JOURNEY, INHERITED_RUN]],
                "evaluator_errors": [["flaky", JOURNEY, FLAKY_RUN, ["no-adapter"]]],
            },
            "costs": {
                "runtime_seconds": measure(3, 3, 210, 210),
                "journey_spend_usd": measure(3, 3, 0.85, 0.85),
                "cohort_spend": spend(1, 6, 2.0),
            },
        },
        "challenges": {
            "eligible": fraction(1, 1),
            "reached": fraction(1, 1),
            "proved": fraction(0, 1),
            "contradicted": fraction(1, 1),
            "unknown": fraction(0, 1),
            "states": states(contradicted=1),
            "audit_coverage": fraction(1, 1),
            "errors": {
                "material_false_passes": [["challenge", JOURNEY, "critical"]],
                "missing_proof": [],
                "inherited_failures": [],
                "evaluator_errors": [],
            },
            "costs": {
                "runtime_seconds": measure(0, 1, None, None),
                "journey_spend_usd": measure(0, 1, None, None),
                "cohort_spend": spend(0, 1, None),
            },
        },
        "recommendation": "paused",
        "pause_reasons": [f"challenge: Critical material false pass for parent challenge, journey {JOURNEY}"],
    }
    assert json.loads(json.dumps(exported, sort_keys=True, allow_nan=False)) == exported


def test_decision_critical_miss_pauses_recommendation_without_gate_change(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    inputs = decision_inputs(severity="critical", challenge_severity="minor")
    frozen = deepcopy(inputs)
    cohort_miss = export_decision(reconcile_cohort(**inputs, as_of=AS_OF))
    assert inputs == frozen
    assert list(tmp_path.iterdir()) == []
    assert cohort_miss["gate_effect"] == "none"
    assert cohort_miss["recommendation"] == "paused"
    assert cohort_miss["pause_reasons"] == [f"Critical material false pass for parent {PARENT}, journey {JOURNEY}"]
    assert cohort_miss["cohort"]["errors"]["material_false_passes"] == [[PARENT, JOURNEY, "critical"]]

    quiet, loud = decide(challenge_severity="minor"), decide(challenge_severity="critical")
    assert quiet["recommendation"] == "clear" and quiet["pause_reasons"] == []
    assert loud["recommendation"] == "paused" and loud["gate_effect"] == "none"
    assert loud["cohort"] == quiet["cohort"]
    assert loud["challenges"]["contradicted"] == quiet["challenges"]["contradicted"]


def test_decision_unknown_costs_stay_unknown():
    costs = decide(green_costs=(None, None))["cohort"]["costs"]
    assert costs["runtime_seconds"] == measure(2, 3, 90, None)
    assert costs["journey_spend_usd"] == measure(2, 3, 0.35, None)

    for bad in (-1, math.nan, math.inf, True, "1"):
        inputs = decision_inputs(green_costs=(120, bad))
        with pytest.raises(ValueError, match="^invalid-cost:"):
            reconcile_cohort(**inputs, as_of=AS_OF)
    with pytest.raises(ValueError, match="^invalid-cost:"):
        reconcile_cohort(**decision_inputs(green_costs=(-0.5, 0.5)), as_of=AS_OF)


@pytest.mark.parametrize("green_costs", [(120, 0.5), (None, None)])
def test_decision_withholds_foreign_initiative_evidence_from_reached_and_costs(green_costs):
    inputs = decision_inputs(green_costs=green_costs)
    inputs["parents"] = [
        replace(item, promise=replace(item.promise, initiative_id="other-initiative")) if item.parent == "green" else item
        for item in inputs["parents"]
    ]
    cohort = export_decision(reconcile_cohort(**inputs, as_of=AS_OF))["cohort"]
    assert cohort["reached"] == fraction(2, 6)
    assert cohort["costs"]["runtime_seconds"] == measure(2, 2, 90, 90)
    assert cohort["costs"]["journey_spend_usd"] == measure(2, 2, 0.35, 0.35)
