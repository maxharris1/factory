import ast
import importlib.util
import json
import os
import random
import re
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from lib.eval_parent_cohort import (
    COHORT_SIZE, Fraction, Spend, enroll, parse_observations, parse_register, register_digest, report, score,
)

BASE = datetime(2026, 12, 1, tzinfo=UTC)


def _row(n, *, offset="Z", journey=None, **flags):
    instant = BASE + timedelta(hours=n)
    if offset == "Z":
        created = instant.strftime("%Y-%m-%dT%H:%M:%SZ")
    else:
        sign = 1 if offset[0] == "+" else -1
        hours, minutes = map(int, offset[1:].split(":"))
        shift = timedelta(hours=hours, minutes=minutes) * sign
        created = (instant + shift).strftime("%Y-%m-%dT%H:%M:%S") + offset
    row = {
        "parent": flags.pop("parent", f"p{n:03d}"),
        "journey": journey or f"j{n % 4}",
        "project": "factory",
        "created_at": created,
        "route": flags.pop("route", "factory" if n % 3 else "direct"),
        "original": True,
        "user_facing": True,
        "challenge": False,
    }
    row.update(flags)
    return row


def _register(rows, seed=None):
    rows = [dict(r) for r in rows]
    if seed is not None:
        random.Random(seed).shuffle(rows)
    return {"schema_version": 1, "project": "factory", "rows": rows}


def _parents(rows):
    return [r.parent for r in rows]


def test_ac1_shuffled_intake_selects_first_twenty_by_utc_creation():
    offsets = ("Z", "+05:30", "-08:00")
    rows = [_row(n, offset=offsets[n % 3]) for n in range(30)]
    rows.append(_row(40, challenge=True))
    rows.append(_row(41, unresolved="no linked PR yet"))
    tied_late = _row(5, parent="p005b", offset="+05:30")
    rows.append(tied_late)

    runs = [enroll(parse_register(_register(rows, seed))) for seed in range(5)]
    first = runs[0]
    for other in runs[1:]:
        assert _parents(other.enrolled) == _parents(first.enrolled)
        assert _parents(other.beyond_boundary) == _parents(first.beyond_boundary)
        assert other.register_digest == first.register_digest

    expected = [f"p{n:03d}" for n in range(6)] + ["p005b"] + [f"p{n:03d}" for n in range(6, 19)]
    assert _parents(first.enrolled) == expected
    assert len(first.enrolled) == COHORT_SIZE
    assert first.shortfall == 0
    assert _parents(first.beyond_boundary) == [f"p{n:03d}" for n in range(19, 30)]
    assert first.enrolled[0].created_at == "2026-12-01T00:00:00Z"

    naive = _row(50)
    naive["created_at"] = "2026-12-01T00:00:00"
    with pytest.raises(ValueError, match="has no timezone"):
        parse_register(_register(rows + [naive]))
    overprecise = _row(51)
    overprecise["created_at"] = "2026-12-01T00:00:00.1234567Z"
    with pytest.raises(ValueError, match="finer than microseconds"):
        parse_register(_register(rows + [overprecise]))

    edited = [dict(r) for r in rows]
    edited[3]["route"] = "direct" if edited[3]["route"] == "factory" else "factory"
    assert register_digest(parse_register(_register(edited))) != first.register_digest


def test_ac1_exclusions_unresolved_routes_and_challenges_kept_apart():
    rows = [_row(n) for n in range(30)]
    rows[2] = _row(2, excluded="operator: duplicate of an internal test")
    rows[4] = _row(4, original=False)
    rows[6] = _row(6, user_facing=False)
    rows[8] = _row(8, unresolved="intake not triaged")
    rows[10] = _row(10, challenge=True)
    rows[12] = _row(12, challenge=True, unresolved="seeded")
    rows.append(_row(40, unresolved="awaiting owner"))
    register = parse_register(_register(rows, seed=7))

    result = enroll(register)

    assert result.excluded == (
        ("p002", "j2", "operator: duplicate of an internal test"),
        ("p004", "j0", "not an original request"),
        ("p006", "j2", "not user-facing"),
    )
    assert result.unresolved == (("p008", "j0", "intake not triaged"), ("p040", "j0", "awaiting owner"))
    assert _parents(result.challenges) == ["p010", "p012"]
    assert result.unresolved_before_boundary == ("p008",)

    eligible = [f"p{n:03d}" for n in range(30) if n not in (2, 4, 6, 8, 10, 12)]
    assert _parents(result.enrolled) == eligible[:COHORT_SIZE]
    assert _parents(result.beyond_boundary) == eligible[COHORT_SIZE:]
    assert result.routes == {
        "direct": sum(r.route == "direct" for r in result.enrolled),
        "factory": sum(r.route == "factory" for r in result.enrolled),
    }
    assert result.routes["direct"] and result.routes["factory"]

    buckets = (
        _parents(result.enrolled) + _parents(result.beyond_boundary) + _parents(result.challenges)
        + [p for p, _, _ in result.unresolved] + [p for p, _, _ in result.excluded]
    )
    assert sorted(buckets) == sorted(r.parent for r in register.rows)
    assert len(buckets) == len(register.rows)
    assert all(r.parent != r.journey for r in result.enrolled)

    same = _row(60, parent="j1", journey="j1")
    with pytest.raises(ValueError, match="parent equals its journey"):
        parse_register(_register(rows + [same]))
    with pytest.raises(ValueError, match="repeats parent p000"):
        parse_register(_register(rows + [_row(0)]))
    with pytest.raises(ValueError, match="mixed-project"):
        parse_register(_register(rows + [_row(61, project="other")]))
    with pytest.raises(ValueError, match="route"):
        parse_register(_register(rows + [_row(62, route="email")]))
    with pytest.raises(ValueError, match="original is not a boolean"):
        parse_register(_register(rows + [_row(63, original=1)]))


def test_ac1_later_success_never_backfills_earlier_failure():
    early = [_row(n) for n in range(COHORT_SIZE)]
    before = enroll(parse_register(_register(early)))

    late = [
        _row(100, journey=early[0]["journey"]),
        _row(101, original=False),
        _row(102),
    ]
    after = enroll(parse_register(_register(early + late, seed=3)))

    assert after.enrolled == before.enrolled
    assert _parents(after.beyond_boundary) == ["p100", "p102"]
    assert after.excluded == (("p101", "j1", "not an original request"),)
    assert after.register_digest != before.register_digest

    for outcome in ({"merged": True}, {"outcome": "verified"}, {"qa": "passed"}):
        with pytest.raises(ValueError, match="has unknown"):
            parse_register(_register(early + [_row(103, **outcome)]))
    with pytest.raises(ValueError, match="has unknown"):
        parse_register({**_register(early), "cohort_size": 40})


def test_ac1_short_register_reports_shortfall_and_every_unresolved_hole():
    rows = [_row(n) for n in range(5)] + [_row(9, unresolved="no owner")]
    result = enroll(parse_register(_register(rows)))
    assert _parents(result.enrolled) == [f"p{n:03d}" for n in range(5)]
    assert result.shortfall == COHORT_SIZE - 5
    assert result.unresolved_before_boundary == ("p009",)


def _event(n, kind, at="2026-12-03T00:00:00Z", **details):
    row = _row(n)
    return {
        "parent": row["parent"], "journey": row["journey"], "project": row["project"],
        "kind": kind, "at": at, **details,
    }


def _observations(register, *records):
    return parse_observations({"schema_version": 1, "project": "factory", "records": list(records)}, register)


def test_ac2_each_parent_scored_at_creation_plus_168_hours():
    register = parse_register(_register([_row(0, offset="-08:00"), _row(1, offset="+05:30")]))
    enrollment = enroll(register)
    exact = "2026-12-08T05:30:00+05:30"
    late = "2026-12-08T01:00:01Z"
    events = _observations(
        register,
        _event(0, "merged", exact),
        _event(0, "audit", exact, report="r0", result="verified"),
        _event(1, "merged", late),
        _event(1, "audit", late, report="r1", result="verified"),
    )

    before = score(enrollment, events, "2026-12-07T23:59:59Z")
    assert before.counts["immature"] == before.denominator == 2
    on_time = score(enrollment, events, exact)
    assert on_time.as_of == "2026-12-08T00:00:00Z"
    assert [p.deadline for p in on_time.parents] == ["2026-12-08T00:00:00Z", "2026-12-08T01:00:00Z"]
    assert [p.state for p in on_time.parents] == ["verified", "immature"]
    assert all(not p.corrections for p in on_time.parents)
    first, second = score(enrollment, events, late).parents
    assert first == on_time.parents[0]
    assert second.state == "unfinished"
    assert second.corrections == events[2:]


def test_ac2_six_states_partition_primary_denominator():
    register = parse_register(_register([_row(n) for n in range(21)] + [_row(22, challenge=True)]))
    enrollment = enroll(register)
    events = _observations(
        register,
        _event(0, "abandoned"),
        _event(0, "audit", report="r0", result="verified"),
        _event(1, "audit", report="r1", result="contradicted", material=True, severity="major"),
        _event(1, "audit", report="r2", result="verified"),
        _event(2, "merged"),
        _event(3, "merged"),
        _event(3, "abandoned"),
        _event(4, "started"),
        _event(19, "audit", report="early", result="verified"),
        _event(20, "audit", report="beyond", result="verified"),
        _event(22, "audit", report="challenge", result="verified"),
    )
    result = score(enrollment, events, "2026-12-08T18:00:00Z")

    assert result.reconciled
    assert sum(result.counts.values()) == result.denominator == len(result.parents) == 20
    assert result.counts == {
        "immature": 1, "verified": 1, "contradicted": 1, "unknown": 1, "unfinished": 15, "abandoned": 1,
    }
    assert [(p.parent, p.journey, p.route, p.created_at) for p in result.parents] == [
        (r.parent, r.journey, r.route, r.created_at) for r in enrollment.enrolled
    ]
    states = [p.state for p in result.parents]
    assert states[:4] == ["verified", "contradicted", "unknown", "abandoned"]
    assert states[4:19] == ["unfinished"] * 15
    assert states[19] == "immature"
    assert score(enrollment, events[::-1], result.as_of) == result


def test_ac2_corrections_after_deadline_stay_separate():
    register = parse_register(_register([_row(0), _row(1)]))
    enrollment = enroll(register)
    events = _observations(
        register,
        _event(0, "merged"),
        _event(0, "audit", "2026-12-08T00:00:00.000001Z", report="r0",
               result="contradicted", material=True, severity="major"),
        _event(1, "audit", "2026-12-08T02:00:00Z", report="r1", result="verified"),
        _event(1, "abandoned", "2026-12-08T02:00:01Z"),
    )
    result = score(enrollment, events, "2026-12-08T02:00:00Z")
    assert result.counts == score(enrollment, events[:1], result.as_of).counts
    assert [(p.state, p.corrections) for p in result.parents] == [
        ("unknown", (events[1],)), ("unfinished", (events[2],)),
    ]


def test_ac2_children_carried_reports_and_prs_credit_once():
    register = parse_register(_register([_row(n) for n in range(20)]))
    audit = _event(0, "audit", child="a", pr="pr1", report="proof", result="verified")
    carried = dict(audit, child="b", pr="pr2", at="2026-12-03T01:00:00+01:00")
    events = _observations(
        register,
        _event(0, "started", child="c"),
        _event(0, "merged", child="a", pr="pr1"),
        _event(0, "merged", child="b", pr="pr2"),
        audit, carried, audit,
    )
    assert len(events) == 4
    result = score(enroll(register), events, "2026-12-09T00:00:00Z")
    assert result.counts["verified"] == 1
    assert result.counts["unfinished"] == 19
    assert result.denominator == 20
    for conflict in (
        dict(carried, result="contradicted", material=True, severity="major"),
        dict(carried, parent="p004"),
        dict(carried, at="2026-12-09T00:00:00Z"),
    ):
        with pytest.raises(ValueError, match="report proof conflicts"):
            _observations(register, audit, conflict)


def test_ac2_observations_require_a_versioned_project_and_dated_records():
    register = parse_register(_register([_row(0)]))
    empty = {"schema_version": 1, "project": "factory", "records": []}
    assert parse_observations(empty, register) == ()
    with pytest.raises(ValueError, match="mixed-project"):
        parse_observations(dict(empty, project="other"), register)
    with pytest.raises(ValueError, match="schema_version"):
        parse_observations(dict(empty, schema_version=True), register)
    with pytest.raises(ValueError, match="records is not a list"):
        parse_observations(dict(empty, records={}), register)
    event = _event(0, "merged")
    del event["at"]
    with pytest.raises(ValueError, match="lacks at"):
        _observations(register, event)
    with pytest.raises(ValueError, match="as_of has no timezone"):
        score(enroll(register), (), "2026-12-08T00:00:00")


@pytest.mark.parametrize(("updates", "reason"), [
    ({"parent": "p099"}, "unregistered parent p099"),
    ({"journey": "j2"}, "journey j2 is not parent p000's journey"),
    ({"project": "other"}, "mixed-project"),
    ({"kind": "passed"}, "kind"),
    ({"kind": "merged"}, "result"),
    ({"report": None}, "report"),
    ({"result": None}, "result"),
    ({"result": "pass"}, "result"),
    ({"at": "2026-12-08T01:00:00"}, "has no timezone"),
    ({"notes": "extra"}, "has unknown"),
])
def test_ac2_rejects_invalid_observations(updates, reason):
    register = parse_register(_register([_row(0)]))
    audit = _event(0, "audit", report="proof", result="verified")
    with pytest.raises(ValueError, match=reason):
        _observations(register, audit | updates)


def _miss(n, severity="critical", **details):
    return _event(n, "audit", report=f"miss{n}", result="contradicted", severity=severity, **details)


def test_ac3_report_counts_claims_audits_and_false_passes():
    register = parse_register(_register([_row(n) for n in range(20)]))
    enrollment = enroll(register)
    claim = _event(0, "claim", report="ready", child="a")
    audit = _event(0, "audit", report="proof", result="verified")
    events = _observations(
        register,
        claim, dict(claim, child="b"), audit, dict(audit, pr="pr2"),
        _event(1, "claim"), _miss(1, "major", material=True),
        _event(2, "claim"), _miss(2, material=False),
        _event(3, "claim"), _miss(3, at="2026-12-08T03:00:01Z", material=True),
        _miss(4, material=True),
        _event(5, "claim", "2026-12-08T05:00:01Z"), _miss(5, material=True),
        _event(6, "audit", report="other", result="verified"),
        _event(19, "claim"), _miss(19, material=True),
    )
    assert [e.report for e in events if e.parent == "p000"] == ["ready", "proof"]
    cutoff = "2026-12-08T18:00:00Z"
    result = report(enrollment, events, cutoff)

    assert result.scoring == score(enrollment, events, cutoff)
    assert result.scoring.counts["immature"] == 1
    assert [e.kind for e in result.scoring.parents[3].corrections] == ["audit"]
    assert [e.kind for e in result.scoring.parents[5].corrections] == ["claim"]
    assert result.verified_fraction == Fraction(2, 20, 0.1)
    assert result.claimed_pass_audit_coverage == Fraction(3, 4, 0.75)
    assert result.material_false_passes == (("p001", "j1", "major"),)
    assert result.expansion == "clear"
    assert result.expansion_reasons == ()
    assert report(enrollment, (), cutoff).claimed_pass_audit_coverage.rate is None


def test_ac3_critical_miss_pauses_expansion():
    register = parse_register(_register([_row(0), _row(1)]))
    enrollment = enroll(register)
    cutoff = "2026-12-08T01:00:00Z"
    major = _observations(register, _event(0, "claim"), _miss(0, "major", material=True))
    result = report(enrollment, major, cutoff)
    assert result.scoring.parents[0].state == "contradicted"
    assert result.material_false_passes == (("p000", "j0", "major"),)
    assert result.expansion == "clear"

    first = major + _observations(register, dict(_miss(0, material=True), report="critical0"))
    paused = report(enrollment, first, cutoff)
    assert paused == report(enrollment, first[::-1], cutoff)
    assert paused.scoring.parents[0].state == "contradicted"
    assert paused.material_false_passes == (("p000", "j0", "critical"),)
    assert paused.expansion == "paused"
    reason, = paused.expansion_reasons
    assert "p000" in reason and "j0" in reason

    both = first + _observations(register, _event(1, "claim", cutoff), _miss(1, at=cutoff, material=True))
    paused = report(enrollment, both, cutoff)
    assert paused.scoring.counts["contradicted"] == 2
    assert paused.claimed_pass_audit_coverage == Fraction(2, 2, 1)
    assert paused.expansion == "paused"
    assert len(paused.expansion_reasons) == 2
    assert paused.expansion_reasons[0] == reason
    assert "p001" in paused.expansion_reasons[1] and "j1" in paused.expansion_reasons[1]


def test_ac3_missing_spend_stays_unknown():
    register = parse_register(_register([_row(0), _row(1), _row(2)]))
    enrollment = enroll(register)
    cutoff = "2026-12-08T01:00:00Z"
    receipt = _event(0, "spend", report="bill", child="a", cost_usd=1.25)
    events = _observations(
        register,
        _event(0, "audit", report="a0", result="verified"),
        _event(1, "audit", report="a1", result="verified"),
        receipt, dict(receipt, child="b", pr="pr2"),
        _event(0, "spend", report="extra", cost_usd=2),
        _event(0, "spend", cutoff, report="late", cost_usd=10),
        _event(1, "spend", cutoff, report="free", cost_usd=0),
        _event(2, "spend", "2026-12-08T01:00:01Z", report="future", cost_usd=7),
    )
    partial = report(enrollment, events, cutoff)
    assert partial.spend == Spend(2, 3, 1, 3.25, None, None, "unknown")

    complete = events + _observations(register, _event(2, "spend", report="young", cost_usd=0.75))
    assert report(enrollment, complete, cutoff).spend == Spend(3, 3, 0, 4, 4, 2, "measured")
    assert report(enrollment, (), cutoff).spend.known_total is None
    with pytest.raises(ValueError, match="report bill conflicts"):
        _observations(register, receipt, dict(receipt, cost_usd=2))


def test_ac3_late_receipt_cannot_fill_a_spend_gap():
    register = parse_register(_register([_row(0)]))
    enrollment = enroll(register)
    cutoff = "2026-12-08T00:00:01Z"
    late = _observations(register, _event(0, "spend", cutoff, report="late", cost_usd=1))
    assert report(enrollment, late, cutoff).spend == Spend(0, 1, 1, None, None, None, "unknown")
    free = _observations(register, _event(0, "spend", report="free", cost_usd=0))
    assert report(enrollment, free, cutoff).spend == Spend(1, 1, 0, 0, 0, None, "measured")


def test_ac3_empty_cohort_has_no_rates():
    result = report(enroll(parse_register(_register([]))), (), "2026-12-08T00:00:00Z")
    assert result.verified_fraction == result.claimed_pass_audit_coverage == Fraction(0, 0, None)
    assert result.spend == Spend(0, 0, 0, None, None, None, "unknown")


@pytest.mark.parametrize(("record", "reason"), [
    (_miss(0), "material"),
    (_event(0, "audit", report="a", result="contradicted", material=True), "severity"),
    (_miss(0, material="yes"), "material"),
    (_miss(0, material=1), "material"),
    (_miss(0, "high", material=True), "severity"),
    (_event(0, "audit", report="a", result="verified", severity="minor"), "severity"),
    (_event(0, "claim", severity="major"), "severity"),
    (_event(0, "claim", material=None), "material"),
    (_event(0, "claim", result="verified"), "result"),
    (_event(0, "claim", result=None), "result"),
    (_event(0, "claim", report=""), "report"),
    (_event(0, "claim", cost_usd=None), "cost_usd"),
    (_event(0, "spend", cost_usd=1), "report"),
    (_event(0, "spend", report="b"), "cost_usd"),
    *[(_event(0, "spend", report="b", cost_usd=value), "cost_usd")
      for value in (-1, float("nan"), float("inf"), True, "1")],
])
def test_ac3_rejects_invalid_claims_spend_and_severity(record, reason):
    register = parse_register(_register([_row(0)]))
    with pytest.raises(ValueError, match=reason):
        _observations(register, record)


ROOT = Path(__file__).resolve().parent.parent
CLI = ROOT / "scripts" / "parent_cohort.py"
_spec = importlib.util.spec_from_file_location("parent_cohort", CLI)
cli = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(cli)
AS_OF = "2026-12-08T20:30:00Z"


def _cli(capsys, *argv):
    code = cli.main([str(a) for a in argv])
    out, err = capsys.readouterr()
    return code, out, err


def _cohort_files(tmp_path, *, seed=11, register_edit=None, observations_edit=None):
    rows = [_row(n) for n in range(22)]
    rows[2] = _row(2, excluded="operator: internal test")
    rows[5] = _row(5, challenge=True)
    claim = _event(3, "claim", report="ready3", child="a")
    audit = _event(3, "audit", report="proof3", child="a", result="verified")
    records = [
        _event(0, "claim"), _event(0, "audit", report="a0", result="verified"),
        _event(1, "claim"),
        claim, dict(claim, child="b"), audit, dict(audit, child="b", pr="pr2"),
        _event(4, "claim"), _miss(4, "minor", material=False),
        _miss(6, "major", material=True),
        _event(7, "claim", "2026-12-08T08:00:00Z"), _event(7, "audit", report="a7", result="verified"),
        _event(8, "claim"), _miss(8, material=True),
        _event(9, "claim"), _miss(9, "major", material=True),
        _event(21, "claim"), _miss(21, material=True),
        *[_event(n, "spend", report=f"bill{n}", cost_usd=n / 4) for n in range(22) if n not in (2, 5, 10)],
    ]
    register = _register(rows, seed=seed)
    observations = {"schema_version": 1, "project": "factory", "records": records}
    if register_edit:
        register_edit(register)
    if observations_edit:
        observations_edit(observations)
    register_path, observations_path = tmp_path / "register.json", tmp_path / "observations.json"
    register_path.write_text(json.dumps(register))
    observations_path.write_text(json.dumps(observations))
    return register, observations, register_path, observations_path


def _naive(register, observations, as_of):
    def instant(text):
        return datetime.fromisoformat(text.replace("Z", "+00:00")).astimezone(UTC)

    eligible = [
        r for r in register["rows"]
        if not r["challenge"] and not r.get("unresolved") and not r.get("excluded") and r["original"] and r["user_facing"]
    ]
    cohort = sorted(eligible, key=lambda r: (instant(r["created_at"]), r["parent"]))[:20]
    unique, seen = [], set()
    for record in observations["records"]:
        if record.get("report") in seen:
            continue
        if "report" in record:
            seen.add(record["report"])
        unique.append(record)
    cutoff = instant(as_of)
    verified = claimed = audited = 0
    spend, false_passes = 0.0, set()
    for row in cohort:
        deadline = instant(row["created_at"]) + timedelta(hours=168)
        mine = [r for r in unique if r["parent"] == row["parent"] and instant(r["at"]) <= min(deadline, cutoff)]
        spend += sum(r["cost_usd"] for r in mine if r["kind"] == "spend")
        if cutoff < deadline:
            continue
        results = {r["result"] for r in mine if r["kind"] == "audit"}
        verified += results == {"verified"}
        if not any(r["kind"] == "claim" for r in mine):
            continue
        claimed += 1
        audited += bool(results)
        misses = [r["severity"] for r in mine if r.get("result") == "contradicted" and r["material"]]
        if misses:
            false_passes.add((row["parent"], row["journey"], min(misses, key=["critical", "major", "minor"].index)))
    return verified / len(cohort), audited / claimed, false_passes, spend


def test_ac3_cli_report_matches_independent_recomputation(tmp_path, capsys):
    register, observations, register_path, observations_path = _cohort_files(tmp_path)
    code, out, err = _cli(capsys, "enroll", "--register", register_path)
    assert (code, err) == (0, "")
    digest = json.loads(out)["register_digest"]

    argv = ("report", "--register", register_path, "--observations", observations_path, "--digest", digest, "--as-of", AS_OF)
    code, out, err = _cli(capsys, *argv)
    assert (code, err) == (0, "")
    printed = json.loads(out)
    assert printed["register_digest"] == digest
    result = printed["report"]
    verified_rate, coverage_rate, false_passes, spend = _naive(register, observations, AS_OF)

    assert result["scoring"]["denominator"] == 20
    assert result["scoring"]["counts"]["immature"] == 1
    assert result["verified_fraction"]["rate"] == verified_rate == 3 / 20
    assert result["claimed_pass_audit_coverage"]["rate"] == coverage_rate == 5 / 6
    assert {tuple(f) for f in result["material_false_passes"]} == false_passes == {
        ("p008", "j0", "critical"), ("p009", "j1", "major"),
    }
    assert result["expansion"] == "paused"
    reason, = result["expansion_reasons"]
    assert "p008" in reason and "j0" in reason
    assert result["spend"]["status"] == "unknown"
    assert result["spend"]["total"] is None and result["spend"]["per_verified"] is None
    assert result["spend"]["known_total"] == spend
    assert _cli(capsys, *argv)[1] == out

    env = {k: v for k, v in os.environ.items() if k != "ORCH_DB"}
    run = subprocess.run(
        [sys.executable, str(CLI), "enroll", "--register", str(register_path)],
        capture_output=True, text=True, env=env, cwd=tmp_path, check=False,
    )
    assert (run.returncode, run.stderr) == (0, "")
    assert json.loads(run.stdout)["register_digest"] == digest


def _set(path, value):
    def edit(doc):
        *keys, last = path
        for key in keys:
            doc = doc[key]
        doc[last] = value
    return edit


def _flip_route(register):
    row = register["rows"][0]
    row["route"] = "direct" if row["route"] == "factory" else "factory"


@pytest.mark.parametrize(("command", "edits", "reason"), [
    ("report", {"register_edit": _flip_route}, "register-digest-mismatch"),
    ("report-no-digest", {}, "register-digest-mismatch"),
    ("report", {"register_edit": _set(("rows", 3, "project"), "other")}, r"invalid input: rows\[\d+\] is mixed-project"),
    ("report", {"observations_edit": _set(("project",), "other")}, "invalid input: observations are mixed-project"),
    ("report", {"observations_edit": _set(("records", 4, "project"), "other")}, r"invalid input: records\[4\] is mixed-project"),
    ("enroll", {"register_edit": _set(("rows", 0, "excluded"), "ghp_" + "a" * 36)}, "unsafe cohort output"),
    ("unreadable", {}, "invalid input: register is unreadable"),
])
def test_ac3_cli_refuses_changed_digest_or_mixed_project(tmp_path, capsys, command, edits, reason):
    _, _, register_path, _ = _cohort_files(tmp_path)
    digest = json.loads(_cli(capsys, "enroll", "--register", register_path)[1])["register_digest"]
    changed = tmp_path / "changed"
    changed.mkdir()
    _, _, register_path, observations_path = _cohort_files(changed, **edits)
    if command == "unreadable":
        register_path.write_text("{not json")
    if reason == "register-digest-mismatch":
        observations_path.unlink()
    argv = ["report", "--register", register_path, "--observations", observations_path, "--as-of", AS_OF]
    if command in ("report", "unreadable"):
        argv += ["--digest", digest]
    elif command == "enroll":
        argv = ["enroll", "--register", register_path]

    code, out, err = _cli(capsys, *argv)

    assert (code, out) == (2, "")
    assert err.splitlines() == [err.strip()]
    assert re.fullmatch(reason, err.strip())

    shuffled = tmp_path / "shuffled"
    shuffled.mkdir()
    _, _, register_path, observations_path = _cohort_files(shuffled, seed=99)
    argv = ("report", "--register", register_path, "--observations", observations_path, "--digest", digest, "--as-of", AS_OF)
    assert _cli(capsys, *argv)[0] == 0


@pytest.mark.parametrize("target", ["register", "observations"])
@pytest.mark.parametrize("pair", [
    '"project": "other", "project": "factory"',
    '"project": "factory", "project": "other"',
])
def test_ac3_cli_refuses_a_duplicated_field_in_either_order(tmp_path, capsys, target, pair):
    _, _, register_path, observations_path = _cohort_files(tmp_path)
    digest = json.loads(_cli(capsys, "enroll", "--register", register_path)[1])["register_digest"]
    path = register_path if target == "register" else observations_path
    head, field, tail = path.read_text().partition('"project": "factory"')
    tail = tail.replace('"project": "factory"', pair, 1)
    path.write_text(head + field + tail)
    argv = ("report", "--register", register_path, "--observations", observations_path, "--digest", digest, "--as-of", AS_OF)

    assert _cli(capsys, *argv) == (2, "", f"invalid input: {target} has a duplicate JSON field\n")


def test_cohort_cli_is_not_imported_by_live_code():
    named = [
        path.relative_to(ROOT).as_posix()
        for top in ("lib", "bin", "scripts")
        for path in (ROOT / top).rglob("*")
        if path.is_file() and path != CLI and "__pycache__" not in path.parts
        and "parent_cohort" in path.read_text(encoding="utf-8", errors="ignore").replace("eval_parent_cohort", "")
    ]
    assert named == []
    tree = ast.parse(CLI.read_text())
    imports = {
        node.module for node in ast.walk(tree) if isinstance(node, ast.ImportFrom) and node.module
    } | {alias.name for node in ast.walk(tree) if isinstance(node, ast.Import) for alias in node.names}
    assert {name for name in imports if name.startswith("lib")} == {"lib.eval_parent_cohort", "lib.redact"}
    assert "ORCH_DB" not in CLI.read_text()
