import copy
import json

import pytest

from scripts import qa_matched_controls as controls
from scripts import qa_matched_grade as grade


def study():
    inputs = controls.synthetic_inputs()
    inputs["journeys"] = inputs["journeys"][:2]
    manifest = controls.build(inputs)
    observations = controls.clean_observations(manifest, inputs)
    rubric = {j["journey"]: {"family": j["journey"], "seeded_finding": 0} for j in inputs["journeys"]}
    for attempt in observations["attempts"]:
        case = next(c for c in manifest.cases if c.case_id == attempt["case"])
        answer(attempt, case.expected)
        attempt.update(seconds=10, cost_usd=0.5)
    return {"inputs": inputs, "observations": observations, "rubric": rubric}


def answer(attempt, result, finding=0):
    proof = [["oak", "oak"] for _ in range(3)]
    if result == "FAIL":
        proof[finding][1] = "elm"
    attempt.update(result=result, finding=finding if result == "FAIL" else None, proof=proof)


def export(data):
    return grade.export(data, data["observations"]["manifest_digest"])


def judge(packet):
    return {"packet_id": packet["packet_id"], "packet_digest": grade.digest(packet),
            "judge": "auditor", "supported": True}


def test_blind_single_attempt_export_and_pending_bound():
    data = study()
    data["observations"]["attempts"][0].update(job_id="run-42", peer="FAIL", agent="claude")
    ledger, packets = export(data)
    assert len(packets) == 12
    for packet in packets:
        assert set(packet) == {"packet_id", "rubric", "proof", "finding"}
        assert len(packet["proof"]) == 3
        for private in ("claude", "cursor", "gemini", "run-42", "case-", "fixture", "pass", "fail",
                        "healthy", "faulty", "peer", "journey", "cost", "seconds"):
            assert private not in json.dumps(packet).lower()
    assert len({p["packet_id"] for p in packets + export(data)[1]}) == 24
    locked = grade.lock(ledger, grade.digest(ledger), [])
    report = grade.report(data, locked, grade.digest(locked))
    for arm in report["arms"].values():
        assert arm["pending"] == 4
        assert arm["verified_yield"] == {"confirmed": 0, "possible": 4, "assigned": 4}


@pytest.mark.parametrize("identity", [" Claude ", "CURSOR-cloud", "gemini-cli", "gemini-cloud", "claude-bot"])
def test_blind_refuses_self_grading(identity):
    ledger, packets = export(study())
    with pytest.raises(ValueError, match="independent"):
        grade.lock(ledger, grade.digest(ledger), [judge(packets[0]) | {"judge": identity}])


def test_blind_refuses_leaks_and_unsupported_findings():
    data = study()
    attempt = data["observations"]["attempts"][0]
    attempt["proof"][0][0] = "claude-cloud"
    with pytest.raises(ValueError, match="proof"):
        export(data)
    answer(attempt, "FAIL")
    attempt["proof"][0][1] = "oak"
    ledger, packets = export(data)
    with pytest.raises(ValueError, match="support"):
        grade.lock(ledger, grade.digest(ledger), list(map(judge, packets)))
    rejected = [judge(p) | {"supported": False} for p in packets]
    locked = grade.lock(ledger, grade.digest(ledger), rejected)
    report = grade.report(data, locked, grade.digest(locked))
    assert all(a["verified_yield"]["possible"] == 0 for a in report["arms"].values())


def test_blind_rejects_swaps_duplicates_and_changes_before_and_after_lock():
    data = study()
    ledger, packets = export(data)
    first, other = map(judge, packets[:2])
    for invalid in ([first, first], [first | {"packet_id": other["packet_id"]}],
                    [first | {"profile": "cursor"}], [first | {"packet_digest": "changed"}]):
        with pytest.raises(ValueError):
            grade.lock(ledger, grade.digest(ledger), invalid)
    pinned = grade.digest(ledger)
    with pytest.raises(ValueError):
        grade.lock(ledger | {"identities": []}, pinned, [first])
    locked = grade.lock(ledger, pinned, [first])
    seal = grade.digest(locked)
    for changed in ("proof", "rubric"):
        altered = copy.deepcopy(data)
        if changed == "proof":
            altered["observations"]["attempts"][0]["proof"][1] = ["elm", "elm"]
        else:
            altered["rubric"]["journey-01"]["seeded_finding"] = 1
        with pytest.raises(ValueError):
            grade.report(altered, locked, seal)
    locked["judgments"][0]["supported"] = False
    with pytest.raises(ValueError):
        grade.report(data, locked, seal)


def score(data):
    ledger, packets = export(data)
    locked = grade.lock(ledger, grade.digest(ledger), list(map(judge, packets)))
    return grade.report(data, locked, grade.digest(locked))


@pytest.mark.parametrize("policy, returned, verified, misses, alarms", [
    ("perfect", 4, 4, 0, 0),
    ("PASS", 4, 2, 2, 0),
    ("FAIL", 4, 2, 0, 2),
    ("blocked", 0, 0, 2, 0),
])
def test_slots_hand_counts(policy, returned, verified, misses, alarms):
    data = study()
    for attempt in data["observations"]["attempts"]:
        if policy == "blocked":
            attempt["disposition"] = "setup-fault"
        elif policy != "perfect":
            answer(attempt, policy)
    report = score(data)
    assert len(report["slots"]) == 12
    for arm in report["arms"].values():
        assert sum(arm["dispositions"].values()) == 4
        assert arm["first_return"] == returned
        assert arm["verified_yield"] == {"confirmed": verified, "possible": verified, "assigned": 4}
        assert arm["seeded"] == arm["clean"] == 2
        assert arm["missed_seeded_defects"] == misses
        assert arm["clean_false_alarms"] == alarms
        assert arm["seconds_per_verified"] == (40 / verified if verified else None)
        assert arm["cost_per_verified_usd"] == (2 / verified if verified else None)


def test_slots_missing_arm_and_failed_first_attempts_keep_their_denominator():
    data = study()
    observations = data["observations"]
    attempts = observations["attempts"] = [
        a for a in observations["attempts"] if a["profile"] != "gemini-standalone"
    ]
    absent, setup, timeout, wrong = [a for a in attempts if a["profile"] == "cursor-cloud"]
    attempts.insert(0, timeout | {"attempt": 2, "cost_usd": 1})
    absent.update(disposition="absent", cost_usd=0, seconds=0)
    setup.update(disposition="setup-fault")
    timeout.update(disposition="timeout")
    wrong["served"]["family"] = "gemini"
    arms = score(data)["arms"]
    missing = arms["gemini-standalone"]
    assert missing["dispositions"] == {"missing-observation": 4}
    assert missing["first_return"] == missing["verified_yield"]["possible"] == 0
    assert missing["cost_usd"] is None
    cursor = arms["cursor-cloud"]
    assert cursor["dispositions"] == {"no-run": 1, "setup-fault": 1, "timeout": 1, "wrong-profile": 1}
    assert cursor["first_return"] == cursor["retries"] == 1
    assert cursor["verified_yield"] == {"assigned": 4, "confirmed": 0, "possible": 0}
    assert cursor["cost_usd"] == 2.5
    assert cursor["retry_cost_usd"] == 1
    assert cursor["seconds"] == 40


def test_slots_wrong_reason_rejected_evidence_and_missing_proof_never_earn_credit():
    data = study()
    attempts = [a for a in data["observations"]["attempts"] if a["profile"] == "claude-cloud"]
    defect, other = [a for a in attempts if a["result"] == "FAIL"]
    answer(defect, "FAIL", 1)
    other["evidence_ok"] = False
    clean, incomplete = [a for a in attempts if a["result"] == "PASS"]
    incomplete.pop("proof")
    ledger, packets = export(data)
    judgments = [judge(p) | {"supported": ledger["entries"][p["packet_id"]]["case"] != clean["case"]}
                 for p in packets]
    locked = grade.lock(ledger, grade.digest(ledger), judgments)
    arm = grade.report(data, locked, grade.digest(locked))["arms"]["claude-cloud"]
    assert arm["first_return"] == arm["answer_matches"] == 4
    assert arm["verified_yield"]["possible"] == 0
    assert arm["missed_seeded_defects"] == 2
    assert arm["dispositions"]["missing-observation"] == 1


def test_slots_retries_count_once_unknown_spend_propagates():
    data = study()
    attempts = data["observations"]["attempts"]
    first = attempts[0]
    attempts.append(first | {"attempt": 2, "cost_usd": None})
    arm = score(data)["arms"][first["profile"]]
    assert arm["verified_yield"]["confirmed"] == 4
    assert arm["seconds_per_verified"] == 12.5
    assert arm["retry_cost_usd"] is arm["cost_usd"] is arm["cost_per_verified_usd"] is None


@pytest.mark.parametrize("amount", [-1, True, "0.2", float("inf")])
def test_slots_reject_invalid_spend(amount):
    data = study()
    data["observations"]["attempts"][0]["cost_usd"] = amount
    with pytest.raises(ValueError):
        score(data)


def test_pairs_selective_dropout_reverses_the_complete_case_difference():
    data = study()
    rows = data["observations"]["attempts"]
    for row in rows:
        if row["case"] == rows[0]["case"]:
            if row["profile"] == "claude-cloud":
                answer(row, "FAIL" if row["result"] == "PASS" else "PASS")
        elif row["profile"] == "cursor-cloud":
            row["disposition"] = "timeout"
    report = score(data)
    pair = report["comparisons"]["cursor-cloud"]
    assert pair["paired"] == 1
    assert pair["missing"] == {"challenger": 3}
    assert (pair["challenger_only"], pair["claude_only"]) == (1, 0)
    assert pair["paired_difference"] == 1
    assert pair["assignment_bounds"] == [-0.5, -0.5]
    assert pair["planned"] == 4
    assert report["comparisons"]["gemini-standalone"]["missing"] == {"third": 3}
    assert report["routing_recommendation"] is None


def test_pairs_correlated_viewports_and_twins_get_one_family_vote():
    data = study()
    data["inputs"]["journeys"][1]["browser"]["width"] = 720
    manifest = controls.build(data["inputs"])
    data["observations"]["manifest_digest"] = manifest.digest
    for a in data["observations"]["attempts"]:
        case = next(c for c in manifest.cases if c.case_id == a["case"])
        a["brief_digest"] = case.brief_digest
        if a["profile"] == "cursor-cloud":
            answer(a, "FAIL" if a["result"] == "PASS" else "PASS")
    for spec in data["rubric"].values():
        spec["family"] = "board"
    pair = score(data)["comparisons"]["cursor-cloud"]
    assert pair["paired"] == pair["claude_only"] == 4
    assert pair["families"] == {"n": 1, "wins": 0, "losses": 1, "ties": 0, "mean_difference": -1,
                                "sign_p_two_sided": 1}


def test_pairs_ungraded_and_invalid_blocks_stay_out_and_widen_only_possible_yield():
    data = study()
    attempts = data["observations"]["attempts"]
    attempts[0]["fixture"] = attempts[3]["fixture"]
    attempts.append(attempts[3].copy())
    attempts[6]["served"]["surface"] = "unplanned"
    complete = score(data)
    assert all(pair["paired"] == 1 for pair in complete["comparisons"].values())
    assert sum(a["verified_yield"]["confirmed"] for a in complete["arms"].values()) == 9
    ledger, _ = export(data)
    locked = grade.lock(ledger, grade.digest(ledger), [])
    report = grade.report(data, locked, grade.digest(locked))
    for label, pair in report["comparisons"].items():
        assert pair["paired"] == 0 and pair["paired_difference"] is None
        assert sum(pair["missing"].values()) == 4
        assert pair["families"]["n"] == 0
        arms = report["arms"]
        assert pair["assignment_bounds"] == [-arms["claude-cloud"]["verified_yield"]["possible"] / 4,
                                               arms[label]["verified_yield"]["possible"] / 4]


def test_pairs_label_permutation_keeps_claude_as_reference():
    data = study()
    attempts = data["observations"]["attempts"]
    attempts[0]["disposition"] = "timeout"
    answer(attempts[4], "FAIL" if attempts[4]["result"] == "PASS" else "PASS")
    before = score(data)
    profiles = data["inputs"]["profiles"]
    labels = [p["label"] for p in profiles]
    rename = dict(zip(labels, labels[1:] + labels[:1]))
    for p in profiles:
        p["label"] = rename[p["label"]]
    for a in attempts:
        a["profile"] = rename[a["profile"]]
    data["observations"]["manifest_digest"] = controls.build(data["inputs"]).digest
    after = score(data)
    for key in ("arms", "comparisons"):
        assert after[key] == {rename[k]: v for k, v in before[key].items()}


def test_pairs_private_cli_round_trip_stays_offline(tmp_path, monkeypatch, capsys):
    import hashlib
    import socket
    import sqlite3

    def forbidden(*args, **kwargs):
        pytest.fail("unexpected live access")

    monkeypatch.setattr(socket, "socket", forbidden)
    monkeypatch.setattr(sqlite3, "connect", forbidden)
    data = study()
    path = tmp_path / "study.json"
    path.write_text(json.dumps(data))
    manifest = data["observations"]["manifest_digest"]
    batch, sealed, result = (tmp_path / name for name in ("batch", "sealed", "result"))

    def run(command, out, pin, *args):
        argv = [command, "--out", out, "--digest", pin, *args]
        assert grade.main(list(map(str, argv))) == 0
        output = capsys.readouterr()
        assert output.out.startswith("sha256:") and len(output.out.strip()) == 71
        assert not output.err
        assert out.stat().st_mode & 0o777 == 0o700
        assert all(file.stat().st_mode & 0o777 == 0o600 for file in out.rglob("*.json"))
        return output.out.strip()

    ledger_digest = run("export", batch, manifest, "--study", path)
    packets = list((batch / "packets").glob("*.json"))
    assert len(packets) == 12
    responses = []
    for packet in packets:
        response = judge(json.loads(packet.read_bytes()))
        assert response["packet_digest"] == "sha256:" + hashlib.sha256(packet.read_bytes()).hexdigest()
        responses.append(response)
    judgments = tmp_path / "judgments.json"
    judgments.write_text(json.dumps(responses))
    lock_digest = run("lock", sealed, ledger_digest, "--ledger", batch / "ledger.json", "--judgments", judgments)
    pin = run("report", result, lock_digest, "--study", path, "--locked", sealed / "locked.json")
    report = json.loads((result / "report.json").read_bytes())
    assert grade.digest(report) == pin
    assert report["comparisons"]["cursor-cloud"]["paired"] == 4
    assert report["routing_recommendation"] is None
    assert "proof" not in json.dumps(report)

    for invalid in (batch, controls.REPO_ROOT / "forbidden-output"):
        assert grade.main(["export", "--out", str(invalid), "--digest", manifest, "--study", str(path)]) == 2
        assert not capsys.readouterr().out


def test_blind_identity_in_fixed_vocabulary_and_retry_service():
    data = study()
    attempts = data["observations"]["attempts"]
    attempts.append(attempts[0] | {"attempt": 2, "served": {"surface": "spare", "family": "other"}})
    ledger, packets = export(data)
    with pytest.raises(ValueError, match="independent"):
        grade.lock(ledger, grade.digest(ledger), [judge(packets[0]) | {"judge": "SPARE"}])
    attempts[-1]["served"]["surface"] = "oak"
    with pytest.raises(ValueError, match="identity"):
        export(data)


def test_blind_rejects_foreign_manifest_and_packet_replay():
    data = study()
    with pytest.raises(ValueError):
        grade.export(data, "sha256:stale")
    ledger, _ = export(data)
    with pytest.raises(ValueError):
        grade.lock(ledger, grade.digest(ledger), [judge(export(data)[1][0])])


def test_slots_pending_wrong_answers_cannot_raise_possible_yield():
    data = study()
    for attempt in data["observations"]["attempts"]:
        if attempt["profile"] == "cursor-cloud":
            answer(attempt, "FAIL")
    ledger, _ = export(data)
    locked = grade.lock(ledger, grade.digest(ledger), [])
    report = grade.report(data, locked, grade.digest(locked))
    cursor = report["arms"]["cursor-cloud"]
    assert cursor["pending"] == 4
    assert cursor["verified_yield"]["possible"] == 2
    assert cursor["clean_false_alarms"] == 0
    assert cursor["possible_clean_false_alarms"] == 2
    assert cursor["minimum_missed_seeded_defects"] == 0
    assert report["comparisons"]["cursor-cloud"]["assignment_bounds"] == [-1, 0.5]


def test_slots_missing_first_observation_cannot_promote_retry_or_assume_free():
    data = study()
    first = data["observations"]["attempts"][0]
    first["attempt"] = 2
    arm = score(data)["arms"][first["profile"]]
    assert arm["first_return"] == arm["verified_yield"]["confirmed"] == 3
    assert arm["dispositions"]["missing-observation"] == 1
    assert arm["seconds"] is arm["cost_usd"] is None
    assert arm["retry_cost_usd"] == 0.5
