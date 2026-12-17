import ast
import copy
import json
import socket
import sqlite3
import subprocess
import sys
import urllib.request
from collections import Counter
from itertools import permutations
from pathlib import Path

import pytest

from scripts import qa_matched_controls as mc

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts/qa_matched_controls.py"


def _frozen():
    inputs = mc.synthetic_inputs()
    manifest = mc.build(inputs)
    return inputs, manifest, mc.clean_observations(manifest, inputs)


def _slot(observations, case_id, profile):
    return next(a for a in observations["attempts"] if a["case"] == case_id and a["profile"] == profile)


def _cli(*args):
    return subprocess.run([sys.executable, str(SCRIPT), *args], capture_output=True, text=True, cwd=ROOT)


def test_two_builds_from_the_same_frozen_inputs_reproduce_digest_and_case_order():
    first, second = mc.build(mc.synthetic_inputs()), mc.build(mc.synthetic_inputs())

    assert first.digest == second.digest
    assert [c.case_id for c in first.cases] == [c.case_id for c in second.cases]
    assert first.private_payload() == second.private_payload()
    assert _cli("build", "--synthetic").stdout == _cli("build", "--synthetic").stdout

    reseeded = mc.synthetic_inputs() | {"seed": "another-seed"}
    assert mc.build(reseeded).digest != first.digest


@pytest.mark.parametrize("change", [
    lambda j: j.update(revision="f" * 40),
    lambda j: j.update(scenario=j["scenario"] + " Then reload."),
    lambda j: j["fixtures"].update(faulty="fixture:other"),
    lambda j: j["browser"].update(width=1280),
    lambda j: j["evidence"].append("trace"),
    lambda j: j["limits"].update(max_cost_usd=3.0),
])
def test_each_case_is_bound_to_revision_scenario_fixture_geometry_evidence_and_limits(change):
    inputs = mc.synthetic_inputs()
    baseline = mc.build(inputs).digest
    change(inputs["journeys"][0])

    assert mc.build(inputs).digest != baseline


def test_profiles_and_twins_receive_byte_identical_public_briefs():
    _, manifest, _ = _frozen()

    by_case = {}
    for case_id, _, brief in manifest.deliveries():
        by_case.setdefault(case_id, set()).add(brief)
    assert all(len(briefs) == 1 for briefs in by_case.values())

    twins = {}
    for case in manifest.cases:
        twins.setdefault(case.journey, []).append(case)
    for healthy_or_faulty in twins.values():
        assert {c.variant for c in healthy_or_faulty} == {"healthy", "faulty"}
        assert {c.expected for c in healthy_or_faulty} == {"PASS", "FAIL"}
        assert len({c.brief for c in healthy_or_faulty}) == 1
        assert len({c.fixture for c in healthy_or_faulty}) == 2


def test_slot_orders_vary_across_cases_and_twins_are_separated():
    _, manifest, _ = _frozen()
    labels = [p.label for p in manifest.profiles]

    orders = Counter(c.slot_order for c in manifest.cases)
    assert set(orders) == set(permutations(labels))
    assert set(orders.values()) == {2}
    assert all(a.slot_order != b.slot_order for a, b in zip(manifest.cases, manifest.cases[1:]))

    position = {}
    for index, case in enumerate(manifest.cases):
        position.setdefault(case.journey, []).append((index, case.slot_order))
    for (first, first_order), (second, second_order) in position.values():
        assert second - first >= 2
        assert first_order[0] != second_order[0]


def test_no_arm_answer_variant_digest_result_or_peer_hint_reaches_a_participant():
    _, manifest, _ = _frozen()
    private = [manifest.seed, manifest.digest, "healthy", "faulty", "expected", "variant", "slot", "result"]
    for profile in manifest.profiles:
        private += [profile.label, profile.surface, profile.family]
    for case in manifest.cases:
        private += [case.case_id, case.fixture]

    for _, _, brief in manifest.deliveries():
        assert sorted(json.loads(brief)) == sorted(mc.BRIEF_KEYS)
        assert not [token for token in private if token.lower() in brief.decode().lower()]


@pytest.mark.parametrize("scenario", [
    "Ask the gemini lane what it saw.",
    "Compare with the claude-cloud run.",
    "This is the faulty twin.",
    "Expect fixture:01:b2 to load.",
])
def test_build_refuses_a_brief_that_would_leak_private_material(scenario):
    inputs = mc.synthetic_inputs()
    inputs["journeys"][0]["scenario"] = scenario

    with pytest.raises(mc.Refused, match="leaks private material"):
        mc.build(inputs)


def test_clean_cohort_matches_every_block_and_slot():
    inputs, manifest, observations = _frozen()

    report = mc.audit(inputs, observations, manifest.digest)

    assert report["journeys"] == {"planned": 6, "matched": 6}
    assert report["blocks"] == {"planned": 12, "matched": 12, "incomplete": 0, "noncomparable": 0}
    assert report["slots"] == {"planned": 36, "matched": 36, "incomplete": 0, "missing": 0, "noncomparable": 0}
    assert report["problems"] == []


def test_crossed_assignments_are_caught_when_per_profile_totals_match():
    inputs, manifest, observations = _frozen()
    a, b = manifest.cases[0].case_id, manifest.cases[1].case_id
    first, second = _slot(observations, a, "cursor-cloud"), _slot(observations, b, "cursor-cloud")
    for key in ("fixture", "brief_digest"):
        first[key], second[key] = second[key], first[key]

    report = mc.audit(inputs, observations, manifest.digest)

    assert {p["attempts"] for p in report["profiles"].values()} == {12}
    assert report["problems"] == [
        {"case": a, "profile": "cursor-cloud", "status": "noncomparable", "issues": ["crossed"]},
        {"case": b, "profile": "cursor-cloud", "status": "noncomparable", "issues": ["crossed"]},
    ]
    assert report["blocks"]["noncomparable"] == 2


def test_missing_and_duplicated_slots_are_caught_when_per_profile_totals_match():
    inputs, manifest, observations = _frozen()
    gone, doubled = manifest.cases[2].case_id, manifest.cases[3].case_id
    observations["attempts"].remove(_slot(observations, gone, "claude-cloud"))
    observations["attempts"].append(copy.deepcopy(_slot(observations, doubled, "claude-cloud")))

    report = mc.audit(inputs, observations, manifest.digest)

    assert report["profiles"]["claude-cloud"]["attempts"] == 12
    assert report["problems"] == [
        {"case": gone, "profile": "claude-cloud", "status": "missing", "issues": []},
        {"case": doubled, "profile": "claude-cloud", "status": "noncomparable", "issues": ["duplicate"]},
    ]
    assert report["blocks"] == {"planned": 12, "matched": 10, "incomplete": 1, "noncomparable": 1}


@pytest.mark.parametrize(("profile", "change", "issue"), [
    ("claude-cloud", {"fixture": "fixture:unplanned"}, "changed-fixture"),
    ("claude-cloud", {"brief_digest": "sha256:" + "0" * 64}, "changed-brief"),
    ("claude-cloud", {"limits": {"timeout_seconds": 3600, "max_attempts": 2, "max_cost_usd": 2.0}}, "changed-limits"),
    ("claude-cloud", {"browser": {"engine": "chromium", "width": 390, "height": 844}}, "changed-browser"),
    ("claude-cloud", {"served": {"surface": "cursor-cloud", "family": "cursor"}}, "wrong-profile"),
    ("gemini-standalone", {"served": {"surface": "cursor-cloud", "family": "gemini"}}, "wrong-profile"),
    ("cursor-cloud", {"served": {"surface": "cursor-cloud", "family": "gemini"}}, "wrong-profile"),
])
def test_substitutions_make_the_block_noncomparable(profile, change, issue):
    inputs, manifest, observations = _frozen()
    case_id = manifest.cases[4].case_id
    _slot(observations, case_id, profile).update(change)

    report = mc.audit(inputs, observations, manifest.digest)

    assert report["problems"] == [{"case": case_id, "profile": profile, "status": "noncomparable", "issues": [issue]}]
    assert report["blocks"]["planned"] == 12
    assert report["slots"]["planned"] == 36


def test_absent_attempts_and_retries_never_become_new_matched_cases():
    inputs, manifest, observations = _frozen()
    retried, absent = manifest.cases[0].case_id, manifest.cases[1].case_id
    slot = _slot(observations, retried, "gemini-standalone")
    slot["disposition"] = "absent"
    observations["attempts"].append(slot | {"attempt": 2, "disposition": "returned"})
    _slot(observations, absent, "gemini-standalone")["disposition"] = "absent"
    observations["attempts"].append(slot | {"case": "case-unplanned", "attempt": 1})

    report = mc.audit(inputs, observations, manifest.digest)

    assert report["blocks"] == {"planned": 12, "matched": 11, "incomplete": 1, "noncomparable": 0}
    assert report["slots"]["planned"] == 36
    assert report["unplanned_attempts"] == 1
    assert report["problems"] == [
        {"case": absent, "profile": "gemini-standalone", "status": "incomplete", "issues": []},
    ]


def test_setup_faults_and_a_partial_cohort_keep_the_full_denominator():
    inputs, manifest, observations = _frozen()
    observed = {c.case_id for c in manifest.cases[:4]}
    observations["attempts"] = [a for a in observations["attempts"] if a["case"] in observed]
    _slot(observations, manifest.cases[0].case_id, "cursor-cloud")["disposition"] = "setup-fault"

    report = mc.audit(inputs, observations, manifest.digest)

    assert report["journeys"] == {"planned": 6, "matched": 0}
    assert report["blocks"] == {"planned": 12, "matched": 3, "incomplete": 9, "noncomparable": 0}
    assert report["slots"] == {"planned": 36, "matched": 11, "incomplete": 1, "missing": 24, "noncomparable": 0}


@pytest.mark.parametrize("order", list(permutations(range(3))))
def test_each_profile_order_and_a_consistent_rename_give_the_same_audit(order):
    inputs, manifest, observations = _frozen()
    _slot(observations, manifest.cases[5].case_id, "cursor-cloud")["fixture"] = "fixture:unplanned"
    baseline = mc.audit(inputs, observations, manifest.digest)

    rename = {p["label"]: f"profile-{chr(65 + i)}" for i, p in enumerate(inputs["profiles"])}
    renamed = copy.deepcopy(inputs)
    renamed["profiles"] = [inputs["profiles"][i] | {"label": rename[inputs["profiles"][i]["label"]]} for i in order]
    renamed_manifest = mc.build(renamed)
    renamed_observations = copy.deepcopy(observations) | {"manifest_digest": renamed_manifest.digest}
    for attempt in renamed_observations["attempts"]:
        attempt["profile"] = rename[attempt["profile"]]

    report = mc.audit(renamed, renamed_observations, renamed_manifest.digest)

    assert [c.case_id for c in renamed_manifest.cases] == [c.case_id for c in manifest.cases]
    for key in ("journeys", "blocks", "slots", "unplanned_attempts"):
        assert report[key] == baseline[key]
    assert report["profiles"] == {rename[label]: counts for label, counts in baseline["profiles"].items()}
    assert {(p["case"], p["profile"], p["status"]) for p in report["problems"]} == {
        (p["case"], rename[p["profile"]], p["status"]) for p in baseline["problems"]
    }


def test_tampering_is_refused_deterministically(tmp_path):
    inputs, manifest, observations = _frozen()
    tampered = copy.deepcopy(inputs)
    tampered["journeys"][0]["fixtures"]["healthy"] = "fixture:swapped"
    with pytest.raises(mc.Refused, match="do not reproduce"):
        mc.audit(tampered, observations, manifest.digest)
    with pytest.raises(mc.Refused, match="another manifest"):
        mc.audit(inputs, observations | {"manifest_digest": "sha256:" + "1" * 64}, manifest.digest)

    (tmp_path / "inputs.json").write_text(json.dumps(tampered))
    (tmp_path / "observations.json").write_text(json.dumps(observations))
    args = ("audit", "--inputs", str(tmp_path / "inputs.json"),
            "--observations", str(tmp_path / "observations.json"), "--digest", manifest.digest)
    runs = [_cli(*args) for _ in range(2)]
    assert [(r.returncode, r.stdout, r.stderr) for r in runs] == [
        (2, "", "refused: frozen inputs do not reproduce the frozen manifest digest\n"),
    ] * 2


def test_private_manifest_is_refused_inside_the_repository(tmp_path):
    inside = _cli("build", "--synthetic", "--private-out", str(ROOT / "matched-manifest.json"))
    assert (inside.returncode, inside.stderr) == (2, "refused: private manifests stay outside the repository\n")
    assert not (ROOT / "matched-manifest.json").exists()

    outside = _cli("build", "--synthetic", "--private-out", str(tmp_path / "manifest.json"))
    assert outside.returncode == 0
    private = json.loads((tmp_path / "manifest.json").read_text())
    assert private == mc.build(mc.synthetic_inputs()).private_payload()
    assert "fixture:01:a1" not in outside.stdout


def test_only_the_standard_library_is_imported():
    tree = ast.parse(SCRIPT.read_text())
    imported = {alias.name.split(".")[0] for node in ast.walk(tree) if isinstance(node, ast.Import) for alias in node.names}
    imported |= {node.module.split(".")[0] for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)}

    assert imported <= set(sys.stdlib_module_names)


def test_build_and_audit_make_no_hosted_calls_production_reads_tracker_writes_or_routing_changes(monkeypatch, capsys):
    def forbidden(*args, **kwargs):
        raise AssertionError("side effect")

    monkeypatch.setattr(socket.socket, "connect", forbidden)
    monkeypatch.setattr(socket, "create_connection", forbidden)
    monkeypatch.setattr(urllib.request, "urlopen", forbidden)
    monkeypatch.setattr(subprocess, "Popen", forbidden)
    monkeypatch.setattr(sqlite3, "connect", forbidden)

    assert mc.main(["build", "--synthetic"]) == 0
    assert mc.main(["audit", "--synthetic"]) == 0
    assert '"matched": 12' in capsys.readouterr().out


@pytest.mark.parametrize("change", [
    lambda j: j["browser"].update(expected="FAIL", peer_result="PASS"),
    lambda j: j["limits"].update(peer_result=1),
    lambda j: j["evidence"].append({"expected": "FAIL"}),
    lambda j: j.update(scenario=j["scenario"] + " Expected answer: FAIL. Peer result: PASS."),
    lambda j: j.update(scenario=j["scenario"] + " The right call here is FAIL."),
    lambda j: j.update(scenario=j["scenario"] + " Another lane already reported its results."),
])
def test_build_refuses_answers_and_peer_results_in_nested_public_fields(change):
    inputs = mc.synthetic_inputs()
    change(inputs["journeys"][0])

    with pytest.raises(mc.Refused):
        mc.build(inputs)


@pytest.mark.parametrize("answer, change", [
    ("17", lambda j: j["limits"].update(correct_count=17)),
    ("2.5", lambda j: j["limits"].update(threshold=2.5)),
    ("TITLE_MISMATCH", lambda j: j.update(scenario=j["scenario"] + "\nTITLE_MISMATCH")),
    ("title mismatch", lambda j: j["evidence"].append("Note the Title Mismatch")),
])
def test_build_refuses_numeric_and_complete_multiword_answers(answer, change):
    inputs = mc.synthetic_inputs()
    journey = inputs["journeys"][0]
    journey["expected"]["faulty"] = answer
    change(journey)

    with pytest.raises(mc.Refused, match="answer or result"):
        mc.build(inputs)


def test_answer_values_inside_other_numbers_and_words_are_not_refused():
    inputs = mc.synthetic_inputs()
    journey = inputs["journeys"][0]
    journey["expected"]["faulty"] = "TITLE_MISMATCH"
    journey["limits"]["correct_count"] = 170
    journey["scenario"] += " Check the subtitle_mismatches panel."
    inputs["journeys"][1]["expected"]["faulty"] = "17"

    assert mc.build(inputs).cases


def test_answer_words_inside_ordinary_words_are_not_refused():
    inputs = mc.synthetic_inputs()
    inputs["journeys"][0]["scenario"] = "Open the password form and confirm the failover banner renders."

    assert mc.build(inputs).cases


def test_attempts_past_the_frozen_budget_make_the_block_noncomparable():
    inputs, manifest, observations = _frozen()
    first = observations["attempts"][0]
    first["disposition"] = "timeout"
    observations["attempts"].append(dict(first, attempt=2))

    within = mc.audit(inputs, observations, manifest.digest)
    assert within["blocks"] == {"planned": 12, "matched": 11, "incomplete": 1, "noncomparable": 0}

    observations["attempts"].append(dict(first, attempt=3, disposition="returned"))
    over = mc.audit(inputs, observations, manifest.digest)

    assert over["blocks"] == {"planned": 12, "matched": 11, "incomplete": 0, "noncomparable": 1}
    assert over["problems"] == [
        {"case": first["case"], "profile": first["profile"], "status": "noncomparable", "issues": ["over-budget"]},
    ]


@pytest.mark.parametrize("change", [
    lambda p: p[2].update(surface="cursor-cloud"),
    lambda p: p[1].update(family="gemini"),
    lambda p: p[0].update(surface="gemini-cli", family="gemini"),
])
def test_build_refuses_profiles_that_are_not_the_three_isolated_serving_identities(change):
    inputs = mc.synthetic_inputs()
    change(inputs["profiles"])

    with pytest.raises(mc.Refused, match="serving identities"):
        mc.build(inputs)


def test_synthetic_audit_honors_a_supplied_digest_and_observations(tmp_path):
    lone = _cli("audit", "--synthetic", "--digest", "sha256:bad")
    assert (lone.returncode, lone.stdout, lone.stderr) == (2, "", "refused: audit needs --observations and --digest\n")

    manifest = mc.build(mc.synthetic_inputs())
    (tmp_path / "observations.json").write_text(json.dumps({"manifest_digest": manifest.digest, "attempts": []}))
    empty = _cli("audit", "--synthetic", "--observations", str(tmp_path / "observations.json"), "--digest", manifest.digest)
    assert empty.returncode == 0
    assert json.loads(empty.stdout)["blocks"] == {"planned": 12, "matched": 0, "incomplete": 12, "noncomparable": 0}

    (tmp_path / "clean.json").write_text(json.dumps(mc.clean_observations(manifest, mc.synthetic_inputs())))
    bad = _cli("audit", "--synthetic", "--observations", str(tmp_path / "clean.json"), "--digest", "sha256:bad")
    assert (bad.returncode, bad.stderr) == (2, "refused: frozen inputs do not reproduce the frozen manifest digest\n")

    clean = _cli("audit", "--synthetic")
    assert json.loads(clean.stdout)["blocks"]["matched"] == 12


@pytest.mark.parametrize("change", [
    lambda j: j.update(scenario=j["scenario"] + "\nPeer:\nPASS"),
    lambda j: j.update(scenario=j["scenario"] + "\tExpected:\tFAIL"),
    lambda j: j.update(scenario=j["scenario"] + "\n\"FAIL\""),
    lambda j: j["limits"].update({"\npeer": 1}),
    lambda j: j["evidence"].append("Screenshot\nresult"),
])
def test_build_checks_decoded_public_text_not_its_json_escapes(change):
    inputs = mc.synthetic_inputs()
    change(inputs["journeys"][0])

    with pytest.raises(mc.Refused, match="answer or result"):
        mc.build(inputs)


def test_escaped_whitespace_without_hints_still_builds():
    inputs = mc.synthetic_inputs()
    inputs["journeys"][0]["scenario"] += "\nOpen the\tpassword form.\n"

    assert mc.build(inputs).cases


@pytest.mark.parametrize("args", [
    ("--digest", ""),
    ("--observations", ""),
    ("--observations", "", "--digest", ""),
])
def test_synthetic_audit_refuses_explicitly_empty_options(args):
    result = _cli("audit", "--synthetic", *args)

    assert (result.returncode, result.stdout) == (2, "")
    assert result.stderr.startswith("refused: ")
