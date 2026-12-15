import hashlib
import itertools
import json
import shutil
import sqlite3
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from scripts import route_trial_report as rtr
from tests.test_experiment_score import _cheaper
from tests.test_experiment_spec import _valid_mapping

ROOT = Path(__file__).resolve().parents[1]
B = 1_800_000_000.0
DAY = 86400.0
INCUMBENT = "codex/gpt-x"
ESTABLISHED = "claude/opus"
NEW = "gemini/pro"
FAMILIES = ("claude", "codex", "gemini")
BUILDER = "cursor/grok-4"


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).date().isoformat()


def _pin(route, *, since=B - 60 * DAY, **extra):
    return {"route": route, "model_version": "m1", "prompt_version": "p1", "pinned_since": _iso(since), **extra}


def _spec(**over):
    base = {
        "project": "acme/app",
        "role": "reviewer",
        "risk": "low",
        "work_type": "feature",
        "decision_date": _iso(B + 60 * DAY),
        "minimum_gain": 0.1,
        "independent_units": 30,
        "maturity_days": 7,
        "max_interval_width": 0.5,
        "min_version_age_days": 14,
        "safety": {"max_escape_rate": 0.0, "max_material_misses": 0},
        "rollback": {"target": INCUMBENT, "procedure": "route every reviewer job to the incumbent"},
        "incumbent": _pin(INCUMBENT),
        "challengers": [_pin(ESTABLISHED, tier="established"), _pin(NEW, tier="new")],
        "salt": "pilot-1",
        "simulation_units": 10000,
    }
    base.update(over)
    return base


def _unit(route, wk, *, delivery="verified", verdict="approve", builder=BUILDER, judge=True, material=False,
          model="m1", prompt="p1"):
    scope = {"project": "acme/app", "role": "reviewer", "risk": "low", "task_class": "feature", "work_key": wk}
    intake = {**scope, "route": route, "model_version": model, "prompt_version": prompt, "builder_family": builder}
    run = {**scope, "attempt": 1, "at": B + 1, "assigned_route": route, "executed_route": route, "status": "complete",
           "cost_usd": 1.0}
    if verdict:
        run["first_review_verdict"] = verdict
    if delivery == "verified":
        run.update(post_ship_source="clean-shipped", shipped_at=B + 100)
    elif delivery == "escaped":
        run.update(post_ship_source="regression-fix", shipped_at=B + 100)
    elif delivery == "immature":
        run.update(post_ship_source="clean-shipped", shipped_at=B + 59 * DAY)
    elif delivery == "lost":
        run["status"] = "failed"
    assignment = {**scope, "attempt": 1, "at": B, "assigned_route": route, "status": "assigned",
                  "attempt_id": f"a-{wk}"}
    rows = [assignment, run]
    family = next(f for f in FAMILIES if f not in (route.split("/")[0], builder))
    judgments = [{"project": "acme/app", "work_key": wk, "family": family, "verdict": "approve",
                  "material_miss": material}] if judge else []
    return {"intake": [intake], "rows": rows, "judgments": judgments}


def _evidence(*units):
    out = {"intake": [], "rows": [], "judgments": []}
    for unit in units:
        for key in out:
            out[key] += unit[key]
    return out


def _cohort(incumbent=(15, 15), established=(29, 1), **unit_kw):
    units = []
    for route, (verified, lost) in ((INCUMBENT, incumbent), (ESTABLISHED, established)):
        for i in range(verified + lost):
            units.append(_unit(route, f"{route}-{i}", delivery="verified" if i < verified else "lost", **unit_kw))
    return units


def _favorable():
    return _evidence(*_cohort())


def test_rehearsal_shows_every_stage_and_complete_favorable_evidence_simulates_80_20():
    report = rtr.build(_spec(), _favorable())

    assert report["rehearsal"]["stages"] == {
        "intake": 60, "first_review": 60, "independent_judgment": 60, "mature_delivery": 60,
    }
    assert report["rehearsal"]["complete"] == 60
    assert report["recommendation"] == "propose-mix", report["reasons"]
    assert report["applied"] is False
    sim = report["simulation"]
    assert sim["planned"] == {"incumbent": 0.8, "established": 0.15, "new": 0.05}
    assert all(abs(sim["drift"][tier]) <= 0.02 for tier in ("incumbent", "established", "new"))
    assert sim["drift_exceeds"] == []
    assert sim["cross_family_violations"] == 0
    assert set(sim["routes"]) == {INCUMBENT, ESTABLISHED, NEW}
    assert rtr.build(_spec(), _favorable())["simulation"] == sim


def _drop_judgment(ev):
    ev["judgments"].pop()


def _drop_first_review(ev):
    ev["rows"][-1].pop("first_review_verdict")


def _orphan_judgment(ev):
    ev["judgments"].append({"project": "acme/app", "work_key": "elsewhere", "family": "gemini", "material_miss": False})


def _same_family_judge(ev):
    ev["judgments"][0]["family"] = "codex"


def _immature(ev):
    ev.update(_evidence(*_cohort(), _unit(INCUMBENT, "late", delivery="immature")))


@pytest.mark.parametrize(
    ("mutate", "spec_over", "reason"),
    [
        (_drop_judgment, {}, "missing-evidence:independent_judgment"),
        (_same_family_judge, {}, "missing-evidence:independent_judgment"),
        (_drop_first_review, {}, "missing-evidence:first_review"),
        (_orphan_judgment, {}, "disjoint-evidence"),
        (None, {"independent_units": 40}, f"insufficient-independent-units:{ESTABLISHED}"),
        (None, {"max_interval_width": 0.2}, f"wide-interval:{ESTABLISHED}"),
        (None, {"incumbent": _pin(INCUMBENT, since=B + 55 * DAY)}, f"fresh-model-version:{INCUMBENT}"),
        (_immature, {}, f"immature-follow-up:{INCUMBENT}"),
    ],
)
def test_each_evidence_gap_withholds_the_recommendation(mutate, spec_over, reason):
    evidence = _favorable()
    if mutate:
        mutate(evidence)
    report = rtr.build(_spec(**spec_over), evidence)

    assert report["recommendation"] == "withhold"
    assert reason in report["reasons"]
    assert report["simulation"] is None


def test_no_evidence_withholds():
    report = rtr.build(_spec(), {})
    assert report["recommendation"] == "withhold"
    assert "missing-evidence:intake" in report["reasons"]


@pytest.mark.parametrize(
    ("extra", "reason"),
    [
        (_unit(ESTABLISHED, "breach", delivery="escaped"), f"mature-escape:{ESTABLISHED}"),
        (_unit(NEW, "miss", material=True), f"material-miss:{NEW}"),
    ],
)
def test_material_safety_breach_calls_for_rollback_despite_favorable_delivery(extra, reason):
    report = rtr.build(_spec(), _evidence(*_cohort(), extra))

    assert report["recommendation"] == "rollback"
    assert reason in report["reasons"]
    assert report["rollback"]["target"] == INCUMBENT
    assert report["simulation"] is None


def test_paired_shadow_advantage_warrants_a_primary_route_test_but_never_a_mix_change():
    shadow = _valid_mapping(mode="replay")
    shadow["sample_rule"]["min_units_per_arm"] = 5
    shadow["primary_outcome"].update(metric="cost_usd", direction="lower", minimum_effect=0.25, unit="usd")
    report = rtr.build(_spec(shadow_experiment=shadow), {"shadow_pairs": _cheaper()})

    assert report["identical_case"]["kind"] == "identical-case"
    assert report["identical_case"]["verdict"] == "retain"
    assert report["identical_case"]["warrants"] == "test-primary-route"
    assert report["recommendation"] == "withhold"
    assert report["simulation"] is None


def test_faster_approval_alone_cannot_win():
    units = [_unit(INCUMBENT, f"i{i}", verdict="revise") for i in range(30)]
    units += [_unit(ESTABLISHED, f"e{i}", verdict="approve") for i in range(30)]
    report = rtr.build(_spec(minimum_gain=0.15), _evidence(*units))

    routes = report["assigned"]["routes"]
    assert routes[ESTABLISHED]["not_decisive"]["first_approval_rate"] == 1.0
    assert routes[INCUMBENT]["not_decisive"]["first_approval_rate"] == 0.0
    assert report["recommendation"] == "keep-incumbent"
    assert report["simulation"] is None
    assert rtr.build(_spec(minimum_gain=0.05), _evidence(*units))["recommendation"] == "withhold"


def test_configurable_challenger_split_with_deterministic_cross_family_placement():
    spec = rtr.parse_spec(_spec(mix={"incumbent": 0.8, "established": 0.1, "new": 0.1}))
    established = spec.tier("established")
    open_sim = rtr.simulate_mix(spec, established, ["xai"])
    assert open_sim["planned"]["established"] == 0.1
    assert all(abs(open_sim["drift"][t]) <= 0.02 for t in ("incumbent", "established", "new"))

    constrained = rtr.simulate_mix(spec, established, ["openai", "xai"])
    assert constrained == rtr.simulate_mix(spec, established, ["xai", "openai"])
    assert constrained["cross_family_violations"] == 0
    assert constrained["fallback"] > 0
    assert "incumbent" in constrained["drift_exceeds"]
    assert constrained["realized"]["incumbent"] == pytest.approx(0.4, abs=0.02)


def test_observed_mix_reports_planned_and_realized_shares_fallback_and_drift():
    report = rtr.build(_spec(), _favorable())
    observed = report["observed_mix"]

    assert observed["planned"]["incumbent"] == 0.8
    assert observed["realized"]["incumbent"] == 0.5
    assert observed["realized"]["established"] == 0.5
    assert observed["drift"]["incumbent"] == pytest.approx(-0.3)
    assert observed["fallback"] == 0
    assert "incumbent" in observed["drift_exceeds"]
    assert observed["cross_family_violations"] == 0


def test_changed_model_or_prompt_starts_a_separate_comparison():
    base = rtr.build(_spec(), _favorable())
    changed = [_unit(ESTABLISHED, f"p2-{i}", delivery="lost", prompt="p2") for i in range(5)]
    changed.append(_unit(ESTABLISHED, "m2", delivery="lost", model="m2"))
    report = rtr.build(_spec(), _evidence(*_cohort(), *changed))

    assert report["assigned"] == base["assigned"]
    assert report["recommendation"] == base["recommendation"]
    assert report["separate_comparisons"][f"{ESTABLISHED}|m1|p2"]["units"] == 5
    assert report["separate_comparisons"][f"{ESTABLISHED}|m2|p1"]["units"] == 1


def _tree(path):
    return {
        str(p.relative_to(path)): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in sorted(path.rglob("*")) if p.is_file()
    }


def test_generating_and_repeating_the_report_writes_nothing(tmp_path):
    shutil.copy(ROOT / "orch.yml", tmp_path / "orch.yml")
    with sqlite3.connect(tmp_path / "orch.db") as db:
        db.execute("CREATE TABLE jobs (id TEXT, route TEXT)")
        db.execute("INSERT INTO jobs VALUES ('live-1', ?)", (INCUMBENT,))
    (tmp_path / "spec.json").write_text(json.dumps(_spec()))
    (tmp_path / "evidence.json").write_text(json.dumps(_favorable()))
    before = _tree(tmp_path)

    def run(*extra):
        return subprocess.run(
            [sys.executable, str(ROOT / "scripts/route_trial_report.py"), "--spec", "spec.json",
             "--evidence", "evidence.json", *extra],
            cwd=tmp_path, capture_output=True, text=True, check=True, env={"ORCH_DB": str(tmp_path / "orch.db")},
        ).stdout

    first, second = run("--json"), run("--json")
    text = run()

    assert first == second
    assert json.loads(first)["recommendation"] == "propose-mix"
    assert json.loads(first)["applied"] is False
    assert "Recommendation: propose-mix" in text
    assert _tree(tmp_path) == before


def test_assignment_only_id_fallback_contributes_failed_spend_to_one_unit():
    scope = {"project": "acme/app", "role": "reviewer", "risk": "low", "task_class": "feature", "work_key": "f1"}
    assignment = {**scope, "attempt": 1, "at": B, "assigned_route": INCUMBENT, "status": "assigned", "attempt_id": "a1"}
    failed = {**scope, "attempt": 1, "at": B + 1, "assigned_route": INCUMBENT, "executed_route": INCUMBENT,
              "status": "failed", "cost_usd": 1.0}
    fallback = {**scope, "attempt": 1, "at": B + 2, "assigned_route": ESTABLISHED, "executed_route": ESTABLISHED,
                "fallback": True, "status": "complete", "cost_usd": 2.0, "first_review_verdict": "approve",
                "post_ship_source": "clean-shipped", "shipped_at": B + 100}
    intake = {**scope, "route": INCUMBENT, "model_version": "m1", "prompt_version": "p1", "builder_family": "cursor"}

    for rows in itertools.permutations([assignment, failed, fallback]):
        report = rtr.build(_spec(), {"intake": [intake], "rows": list(rows)})
        unit, = report["units"]
        assert (unit["known_cost_usd"], unit["retries"], unit["attempts"], unit["fell_back"]) == (3.0, 1, 2, True)
        routes = report["assigned"]["routes"]
        assert routes[INCUMBENT]["cost_usd"] == 3.0
        assert routes[INCUMBENT]["retries"] == 1
        assert routes[INCUMBENT]["fallback_units"] == 1
        assert routes[ESTABLISHED]["cost_usd"] == 0.0
        assert report["observed_mix"]["fallback"] == 1


def _group(rows, initiative="group1"):
    for row in rows:
        row["initiative_id"] = initiative


def test_each_outcome_unit_is_counted_and_charged_once():
    evidence = _favorable()
    _group(r for r in evidence["rows"]
           if r["assigned_route"] == ESTABLISHED and r["work_key"] != ESTABLISHED + "-29")
    report = rtr.build(_spec(), evidence)

    established = report["assigned"]["routes"][ESTABLISHED]
    assert established["units"] == 2
    assert established["cost_usd"] == 30.0
    assert report["rehearsal"]["units"] == 32
    assert report["recommendation"] == "withhold"
    assert f"insufficient-independent-units:{ESTABLISHED}" in report["reasons"]


def test_post_ship_cohort_cannot_shorten_the_pinned_follow_up_window():
    evidence = _favorable()
    evidence["rows"][1]["shipped_at"] = B + 58 * DAY
    assert rtr.build(_spec(), evidence)["recommendation"] == "withhold"
    evidence["post_ship"] = {"maturity_seconds": 86400, "records": [
        {"project": "acme/app", "work_key": evidence["intake"][0]["work_key"], "source": "clean-shipped",
         "shipped_at": B + 58 * DAY},
    ]}
    report = rtr.build(_spec(), evidence)

    assert report["recommendation"] == "withhold"
    assert f"immature-follow-up:{INCUMBENT}" in report["reasons"]


def _judged_by_executing_family(ev):
    ev["rows"][1].update(assigned_route=ESTABLISHED, executed_route=ESTABLISHED, fallback=True)


def _unknown_judge_family(ev):
    ev["judgments"][0]["family"] = None


def _unknown_builder_family(ev):
    ev["intake"][0]["builder_family"] = "cursor"


@pytest.mark.parametrize("mutate", [_judged_by_executing_family, _unknown_judge_family, _unknown_builder_family])
def test_judgment_must_be_independent_of_the_executing_and_building_families(mutate):
    evidence = _favorable()
    mutate(evidence)
    report = rtr.build(_spec(), evidence)

    assert report["recommendation"] == "withhold"
    assert "missing-evidence:independent_judgment" in report["reasons"]
    assert report["rehearsal"]["stages"]["independent_judgment"] == 59


@pytest.mark.parametrize("reverse", [False, True])
def test_material_miss_from_any_judgment_calls_for_rollback_in_any_order(reverse):
    evidence = _favorable()
    judgment = evidence["judgments"][-2]
    judgment["material_miss"] = True
    evidence["judgments"].append(dict(judgment, family="gemini", material_miss=False))
    if reverse:
        evidence["judgments"].reverse()
    report = rtr.build(_spec(), evidence)

    assert report["recommendation"] == "rollback"
    assert f"material-miss:{ESTABLISHED}" in report["reasons"]
    assert report["assigned"]["routes"][ESTABLISHED]["material_misses"] == 1


def test_cross_family_placement_uses_model_families():
    from lib.role_router import family_for

    spec = rtr.parse_spec(_spec())
    builder = family_for("cursor", "gpt-5.4")[0]
    sim = rtr.simulate_mix(spec, spec.tier("established"), [builder])

    assert INCUMBENT not in sim["routes"]
    assert sim["cross_family_violations"] == 0
    assert [r.family for r in spec.routes] == ["openai", "anthropic", "google"]

    evidence = _favorable()
    for record in evidence["intake"]:
        record["builder_family"] = "cursor/gpt-5.4"
    observed = rtr.build(_spec(), evidence)
    assert observed["observed_mix"]["cross_family_violations"] == 30
    assert observed["recommendation"] == "withhold"


def test_unit_mixing_model_or_prompt_versions_stays_out_of_the_pinned_comparison():
    evidence = _favorable()
    _group(evidence["rows"][-4:-2])
    changed = _unit(ESTABLISHED, "different", prompt="p2", delivery="lost")
    _group(changed["rows"])
    report = rtr.build(_spec(), _evidence(evidence, changed))

    pinned = report["assigned"]["routes"][ESTABLISHED]
    assert (pinned["units"], pinned["verified_deliveries"], pinned["cost_usd"]) == (29, 28, 29.0)
    mixed, = (v for k, v in report["separate_comparisons"].items() if k.startswith("mixed:"))
    assert (mixed["units"], mixed["cost_usd"]) == (1, 2.0)
    assert report["recommendation"] == "withhold"
    assert any(r.startswith("mixed-version-unit:") for r in report["reasons"])


def test_independent_judgment_must_judge_the_work_key_of_the_first_review():
    evidence = _favorable()
    _group(evidence["rows"][:2])
    evidence["judgments"].pop(0)
    unreviewed = _unit(INCUMBENT, "other", verdict=None)
    _group(unreviewed["rows"])
    report = rtr.build(_spec(), _evidence(evidence, unreviewed))

    assert report["recommendation"] == "withhold"
    assert "missing-evidence:independent_judgment" in report["reasons"]
    assert report["rehearsal"]["complete"] == 59


@pytest.mark.parametrize(("prompt", "pinned_miss"), [("p2", True), ("p1", True), ("p2", False)])
def test_known_breach_on_pinned_work_survives_version_separation(prompt, pinned_miss):
    evidence = _favorable()
    _group(evidence["rows"][-4:-2])
    changed = _unit(ESTABLISHED, "different", prompt=prompt, material=not pinned_miss)
    evidence["judgments"][-2]["material_miss"] = pinned_miss
    _group(changed["rows"])
    report = rtr.build(_spec(), _evidence(evidence, changed))

    if prompt == "p2" and not pinned_miss:
        assert report["recommendation"] == "withhold"
        assert not any(r.startswith("material-miss:") for r in report["reasons"])
    else:
        assert report["recommendation"] == "rollback"
        assert report["reasons"] == [f"material-miss:{ESTABLISHED}"]


def test_mature_escape_of_a_unit_holding_pinned_work_calls_for_rollback_after_version_separation():
    evidence = _favorable()
    _group(evidence["rows"][-4:-2])
    changed = _unit(ESTABLISHED, "different", prompt="p2", delivery="escaped")
    _group(changed["rows"])
    report = rtr.build(_spec(), _evidence(evidence, changed))

    assert report["recommendation"] == "rollback"
    assert report["reasons"] == [f"mature-escape:{ESTABLISHED}"]


_ABSENT = object()


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("verdict", _ABSENT), ("verdict", ""), ("verdict", "unknown"), ("verdict", "Approve"), ("verdict", None),
        ("verdict", ["approve"]), ("material_miss", _ABSENT), ("material_miss", None),
        ("material_miss", "false"), ("material_miss", 0), ("material_miss", 0.0),
    ],
    ids=lambda v: "absent" if v is _ABSENT else repr(v),
)
def test_judge_identity_without_a_decision_and_safety_classification_earns_no_credit(field, value):
    one, everyone = _favorable(), _favorable()
    for judgment in (one["judgments"][0], *everyone["judgments"]):
        if value is _ABSENT:
            del judgment[field]
        else:
            judgment[field] = value

    for evidence, judged in ((one, 59), (everyone, 0)):
        report = rtr.build(_spec(), evidence)
        assert report["rehearsal"]["stages"]["independent_judgment"] == judged
        assert report["rehearsal"]["complete"] == judged
        assert report["recommendation"] == "withhold"
        assert "missing-evidence:independent_judgment" in report["reasons"]
        assert report["simulation"] is None


@pytest.mark.parametrize("verdict", ["approve", "block"])
def test_either_recognized_decision_with_a_boolean_classification_completes_the_judgment(verdict):
    evidence = _favorable()
    for judgment in evidence["judgments"]:
        judgment["verdict"] = verdict
    report = rtr.build(_spec(), evidence)

    assert report["rehearsal"]["complete"] == 60
    assert report["recommendation"] == "propose-mix", report["reasons"]


def test_complementary_incomplete_judgments_are_not_joined():
    evidence = _favorable()
    judgment = evidence["judgments"][0]
    decision_only = {k: v for k, v in judgment.items() if k != "material_miss"}
    classification_only = {k: v for k, v in judgment.items() if k != "verdict"}
    evidence["judgments"][0:1] = [decision_only, classification_only]
    report = rtr.build(_spec(), evidence)

    assert report["rehearsal"]["stages"]["independent_judgment"] == 59
    assert report["recommendation"] == "withhold"


def test_judgment_of_a_different_work_key_earns_no_credit():
    evidence = _favorable()
    evidence["judgments"][0]["work_key"] = evidence["judgments"][1]["work_key"]
    report = rtr.build(_spec(), evidence)

    assert report["rehearsal"]["stages"]["independent_judgment"] == 59
    assert report["recommendation"] == "withhold"


@pytest.mark.parametrize("scope", ["one", "cohort"])
@pytest.mark.parametrize("reverse", [False, True])
def test_known_material_miss_calls_for_rollback_beside_incomplete_judgments(scope, reverse):
    evidence = _favorable()
    corrupted = evidence["judgments"][:1] if scope == "one" else evidence["judgments"]
    for judgment in corrupted:
        judgment.pop("verdict")
    miss = evidence["judgments"][-2]
    miss["material_miss"] = True
    evidence["judgments"].append({"project": miss["project"], "work_key": miss["work_key"], "family": "gemini",
                                  "verdict": "approve", "material_miss": False})
    if reverse:
        evidence["judgments"].reverse()
    report = rtr.build(_spec(), evidence)

    assert report["recommendation"] == "rollback"
    assert report["reasons"] == [f"material-miss:{ESTABLISHED}"]
    assert report["simulation"] is None
