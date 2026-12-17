import ast
import json
import os
import signal
import socket
import sqlite3
import struct
import subprocess
import sys
import time
import urllib.request
from pathlib import Path
from urllib.parse import quote

import pytest

from scripts import qa_matched_browser as mb
from scripts import qa_matched_controls as mc
from tests.dashboard_test_support import CHROME

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts/qa_matched_browser.py"
needs_chrome = pytest.mark.skipif(CHROME is None, reason="no Chrome or Chromium found")
WANT = {"address": "maxharris1/factory#4", "title": "Show the live run on the ticket page"}
IDENTITY = mb.BY_NAME["record-identity"]


def png(size: tuple[int, int]) -> bytes:
    return b"\x89PNG\r\n\x1a\n" + b"\0\0\0\rIHDR" + struct.pack(">II", *size) + b"\x08\x02\0\0\0"


def write_run(run: Path, case: str, size=(390, 844), before=WANT, after=WANT, *, reload=True,
              network_path="/status.json", loopback=True, journey=mb.BY_NAME["record-identity"]) -> dict:
    run.mkdir(parents=True)
    shots = {}
    for phase in ("before", "after"):
        data = png(size) + phase.encode()
        (run / f"{phase}.png").write_bytes(data)
        shots[phase] = mb.digest(data)
    actions = [{"do": "navigate", "path": journey.start()}]
    pages = [journey.start().split("#")[0]]
    if journey.kind == "navigation":
        actions.append({"do": "click", "href": "ticket.html#t=" + quote(before.get("address", ""), safe="")})
        pages.append("/ticket.html")
    actions.append({"do": "read", "phase": "before", "observed": before})
    actions += [{"do": "reload"}] if reload else []
    actions += [{"do": "read", "phase": "after", "observed": after}]
    request = {"path": network_path, "status": 200, "loopback": loopback}
    loaded = [{"path": page, "status": 200, "loopback": True} for page in pages]
    record = {"case": case, "journey": journey.name, "size": list(size), "actions": actions,
              "network": {"before": loaded + [request], "after": [request]}, "blocked": 0, "screenshots": shots}
    (run / "record.json").write_text(json.dumps(record))
    verdict = "PASS" if before == after == WANT else "FAIL"
    return {"case": case, "verdict": verdict, "claims": after, "evidence": ["before.png", "after.png", "record.json"]}


def test_matrix_is_a_matched_manifest_with_two_widths_and_three_journey_kinds():
    inputs = mb.manifest_inputs()
    manifest = mc.build(inputs)

    assert {j.kind for j in mb.JOURNEYS} == {"record identity", "navigation", "QA reporting"}
    assert sorted({j["browser"]["width"] for j in inputs["journeys"]}) == [390, 1365]
    assert len(manifest.cases) == 12 and len(manifest.deliveries()) == 36
    assert {(p.surface, p.family) for p in manifest.profiles} == mc.SERVING_IDENTITIES
    assert mc.build(mb.manifest_inputs()).digest == manifest.digest
    for case in manifest.cases:
        brief = case.brief.decode()
        assert case.fixture not in brief and "mismatch" not in brief and "PASS" not in brief


def test_seeding_changes_only_the_rendered_snapshot_and_restores_it_on_interrupt(tmp_path):
    status = {"tickets": [{"ticket_id": t, "title": f"title {t}", "record": f"{mb.REPO}#{t}", "pr": t}
                          for t in ("4", "5", "6")]}
    tickets = {"tickets": {f"{mb.REPO}#5": {"qa": [{"result": "PASS", "passed": 1}]}}}
    (tmp_path / "status.json").write_text(json.dumps(status))
    (tmp_path / "tickets.json").write_text(json.dumps(tickets))
    original = {name: (tmp_path / name).read_bytes() for name in mb.SNAPSHOT_FILES}

    seen = {}
    for journey in mb.JOURNEYS:
        with pytest.raises(KeyboardInterrupt), mb.seeded(tmp_path, journey):
            seen[journey.name] = tuple(json.loads((tmp_path / n).read_text()) for n in mb.SNAPSHOT_FILES)
            raise KeyboardInterrupt
        assert {name: (tmp_path / name).read_bytes() for name in mb.SNAPSHOT_FILES} == original

    assert seen["record-identity"][0]["tickets"][0]["title"] == "title 6"
    assert seen["ticket-link"][0]["tickets"][2]["record"] == f"{mb.REPO}#4"
    assert seen["qa-outcome"][1]["tickets"][f"{mb.REPO}#5"]["qa"][0]["result"] == "FAIL"


def test_source_facts_are_read_only_and_keep_unknowns(tmp_path):
    db = tmp_path / "orch.db"
    with sqlite3.connect(db) as connection:
        connection.execute("CREATE TABLE feeder_items (repo TEXT, issue TEXT, title TEXT)")
        connection.execute("CREATE TABLE qa_runs (repo TEXT, ticket_id TEXT, result TEXT, finished_at REAL)")
        connection.execute("INSERT INTO feeder_items VALUES ('maxharris1/factory', '4', 'Real title')")
    connection.close()
    before = db.read_bytes()

    facts = mb.source_facts(db)

    assert facts == {"title:4": "Real title", "qa:5": "unknown"}
    assert db.read_bytes() == before
    assert mb.requirement(mb.BY_NAME["qa-outcome"], facts) == {"address": "maxharris1/factory#5", "qa": "unknown"}


def test_regrade_accepts_honest_evidence_and_grades_from_source_facts(tmp_path):
    clean = mb.regrade(write_run(tmp_path / "a", "case-a"), tmp_path / "a", "case-a", IDENTITY, (390, 844), WANT)
    wrong = {**WANT, "title": "Retry the build on a fresh worker"}
    seeded = mb.regrade(write_run(tmp_path / "b", "case-b", after=wrong), tmp_path / "b", "case-b", IDENTITY, (390, 844), WANT)

    assert clean == {"status": "accepted", "reasons": [], "regraded": "PASS"}
    assert seeded == {"status": "accepted", "reasons": [], "regraded": "FAIL"}


@pytest.mark.parametrize("tamper, reason", [
    ("delete-after", "missing-proof"),
    ("wrong-width", "missing-proof"),
    ("no-reload", "missing-proof"),
    ("reload-after-reads", "missing-proof"),
    ("no-refetch", "missing-proof"),
    ("swapped", "swapped-case"),
    ("claims", "unsupported-claim"),
    ("external", "external-request"),
])
def test_regrade_rejects_tampered_proof_even_with_the_right_verdict_word(tmp_path, tamper, reason):
    wrong = {**WANT, "title": "Retry the build on a fresh worker"}
    run = tmp_path / "run"
    submission = write_run(
        run, "case-other" if tamper == "swapped" else "case-a", (1365, 900) if tamper == "wrong-width" else (390, 844),
        after=wrong, reload=tamper != "no-reload", network_path="/app.js" if tamper == "no-refetch" else "/status.json",
        loopback=tamper != "external")
    submission["case"] = "case-a"
    if tamper == "delete-after":
        (run / "after.png").unlink()
    if tamper == "claims":
        submission["claims"] = WANT
    if tamper == "reload-after-reads":
        edit_record(run, lambda r: r["actions"].append(r["actions"].pop(-2)))
    assert submission["verdict"] == "FAIL"

    outcome = mb.regrade(submission, run, "case-a", IDENTITY, (390, 844), WANT)

    assert outcome["status"] == "rejected" and reason in outcome["reasons"]


def edit_record(run: Path, change) -> None:
    record = json.loads((run / "record.json").read_text())
    change(record)
    (run / "record.json").write_text(json.dumps(record))


def test_regrade_rejects_reads_that_both_precede_the_reload_even_with_a_pass_verdict(tmp_path):
    run = tmp_path / "run"
    submission = write_run(run, "case-a")
    edit_record(run, lambda r: r["actions"].append(r["actions"].pop(-2)))

    outcome = mb.regrade(submission, run, "case-a", IDENTITY, (390, 844), WANT)

    assert outcome == {"status": "rejected", "reasons": ["missing-proof"], "regraded": "unknown"}


def test_fixed_verdict_drivers_miss_seeded_defects_and_flag_healthy_cases(tmp_path):
    wrong = {**WANT, "title": "Retry the build on a fresh worker"}
    runs = []
    for n, (grade, after) in enumerate((("clean", WANT), ("seeded", wrong), ("restored", WANT))):
        run = tmp_path / f"run-{n}"
        submission = write_run(run, f"case-{n}", after=after)
        runs.append({"run": run, "case": f"case-{n}", "journey": "record-identity@390", "size": (390, 844),
                     "want": WANT, "grade": grade, "submission": submission})

    counts = mb.control_report(runs, tmp_path / "controls")

    assert counts["scripted:missed-seeded"] == counts["scripted:flagged-healthy"] == counts["scripted:rejected"] == 0
    assert counts["always-pass:missed-seeded"] == 1 and counts["always-pass:flagged-healthy"] == 0
    assert counts["always-fail:flagged-healthy"] == 2 and counts["always-fail:missed-seeded"] == 0
    assert counts["always-pass:rejected"] == 1 and counts["always-fail:rejected"] == 2
    assert counts["swapped-case:rejected"] == counts["swapped-case:total"] == 3
    assert counts["missing-proof:rejected"] == counts["missing-proof:total"] == 3
    assert counts["unsupported-claim:rejected"] == counts["unsupported-claim:total"] == 1


def faulty_runs(tmp_path: Path, wants: list[dict] | None = None) -> tuple[mc.Manifest, dict, list[dict]]:
    inputs = mb.manifest_inputs()
    manifest = mc.build(inputs)
    case = next(c for c in manifest.cases if c.variant == "faulty")
    journey, size = mb.case_journey(case.journey)
    wrong = {**WANT, "title": "Retry the build on a fresh worker"}
    runs = []
    for n, profile in enumerate(case.slot_order):
        want = (wants or [WANT] * 3)[n]
        for grade, seen in (("seeded", wrong if want is WANT else want), ("restored", want)):
            run = tmp_path / "evidence" / profile / grade
            runs.append({"run": run, "case": case.case_id, "journey": case.journey, "variant": case.variant,
                         "grade": grade, "profile": profile, "size": size, "want": want,
                         "submission": write_run(run, case.case_id, size, before=seen, after=seen, journey=journey)})
    audit = mc.audit(inputs, mc.clean_observations(manifest, inputs), manifest.digest)
    return manifest, audit, runs


def test_summary_is_deterministic_redacted_and_keeps_unknowns_and_fixture_failures_apart(tmp_path, monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError("offline grading must not open connections")

    monkeypatch.setattr(socket.socket, "connect", forbidden)
    monkeypatch.setattr(urllib.request, "urlopen", forbidden)
    unknown = {"address": "maxharris1/factory#5", "title": "unknown"}
    manifest, audit, runs = faulty_runs(tmp_path, [WANT, WANT, unknown])
    runs[2]["submission"] = write_run(runs[2]["run"].with_name("again"), runs[2]["case"], runs[2]["size"],
                                      journey=mb.BY_NAME["ticket-link"])
    runs[2]["run"] = runs[2]["run"].with_name("again")
    case = runs[0]["case"]
    fault = [{"case": case, "profile": runs[0]["profile"], "stage": "precheck", "label": mb.LABEL, "scored": False}]

    first = mb.summarize(manifest, runs, audit, fault, True, tmp_path / "c1")
    second = mb.summarize(manifest, runs, audit, fault, True, tmp_path / "c2")
    text = json.dumps(first, sort_keys=True)

    assert text == json.dumps(second, sort_keys=True)
    assert str(tmp_path) not in text and "127.0.0.1" not in text
    assert first["label"] == mb.LABEL and "excluded" in first["provider_scores"]
    entry = first["cases"][case]
    assert [r["regraded"] for r in entry["runs"]].count("unknown") == 2
    assert {r["label"] for r in entry["runs"]} == {mb.LABEL}
    assert sorted(f["stage"] for f in first["fixture_failures"]) == ["fixture", "precheck"]
    assert all(f["scored"] is False for f in first["fixture_failures"])
    assert entry["slots_complete"] == 2 and entry["slots_planned"] == 3
    assert first["unobservable"] and first["external_requests"] == 0 and first["runs_without_record"] == 0


@pytest.mark.parametrize("damage", ["seeded-after-png", "seeded-record", "truncated-png", "null-screenshots",
                                    "reads-before-reload"])
def test_a_slot_is_complete_only_when_every_planned_grade_has_accepted_known_evidence(tmp_path, damage):
    manifest, audit, runs = faulty_runs(tmp_path)
    seeded = next(r for r in runs if r["profile"] == runs[2]["profile"] and r["grade"] == "seeded")
    if damage == "seeded-after-png":
        (seeded["run"] / "after.png").unlink()
    elif damage == "seeded-record":
        (seeded["run"] / "record.json").unlink()
    elif damage == "truncated-png":
        (seeded["run"] / "after.png").write_bytes((seeded["run"] / "after.png").read_bytes()[:16])
    elif damage == "null-screenshots":
        edit_record(seeded["run"], lambda r: r.update(screenshots=None))
    else:
        edit_record(seeded["run"], lambda r: r["actions"].append(r["actions"].pop(-2)))

    summary = mb.summarize(manifest, runs, audit, [], True, tmp_path / "controls")

    entry = summary["cases"][seeded["case"]]
    assert entry["slots_complete"] == 2 and entry["slots_planned"] == 3
    assert summary["grades"] == {"restored:PASS": 3, "seeded:FAIL": 2, "seeded:unknown": 1}
    damaged = next(r for r in entry["runs"] if r["profile"] == seeded["profile"] and r["grade"] == "seeded")
    assert damaged["status"] == "rejected" and "missing-proof" in damaged["reasons"]
    assert summary["runs_without_record"] == (damage == "seeded-record")
    controls = summary["controls"]
    assert controls["missing-proof:total"] + controls.get("missing-proof:unavailable", 0) == 1
    assert controls["swapped-case:total"] + controls.get("swapped-case:unavailable", 0) == 1


def test_controls_report_unavailable_proof_instead_of_aborting_the_summary(tmp_path):
    manifest, audit, runs = faulty_runs(tmp_path)
    (runs[0]["run"] / "after.png").unlink()

    summary = mb.summarize(manifest, runs, audit, [], True, tmp_path / "controls")

    assert summary["controls"]["missing-proof:unavailable"] == 1 and "missing-proof:total" not in summary["controls"]
    assert summary["controls"]["swapped-case:unavailable"] == 1
    assert summary["cases"][runs[0]["case"]]["slots_complete"] == 2


def test_complete_faulty_case_counts_all_three_slots(tmp_path):
    manifest, audit, runs = faulty_runs(tmp_path)

    summary = mb.summarize(manifest, runs, audit, [], True, tmp_path / "controls")

    assert summary["cases"][runs[0]["case"]]["slots_complete"] == 3
    assert summary["grades"] == {"restored:PASS": 3, "seeded:FAIL": 3}


def test_png_size_rejects_short_headers():
    assert mb.png_size(png((390, 844))[:16]) is None
    assert mb.png_size(b"") is None
    assert mb.png_size(png((390, 844))) == (390, 844)


@pytest.mark.parametrize("before, after", [({}, {}), ({"address": WANT["address"]}, {"address": WANT["address"]}),
                                           ({**WANT, "title": None}, {**WANT, "title": None})])
def test_regrade_requires_every_journey_field_in_both_reads(tmp_path, before, after):
    submission = write_run(tmp_path / "run", "case-a", before=before, after=after)

    outcome = mb.regrade(submission, tmp_path / "run", "case-a", IDENTITY, (390, 844), WANT)

    assert outcome["status"] == "rejected" and "missing-proof" in outcome["reasons"]
    assert outcome["regraded"] == "unknown"


LINK = mb.BY_NAME["ticket-link"]
LINK_WANT = {"address": "maxharris1/factory#6", "title": "Retry the build on a fresh worker"}


@pytest.mark.parametrize("tamper", ["no-navigate", "no-click", "click-elsewhere", "no-before-network",
                                    "other-journey"])
def test_regrade_requires_the_journeys_own_path_before_the_first_read(tmp_path, tamper):
    run = tmp_path / "run"
    submission = write_run(run, "case-a", before=LINK_WANT, after=LINK_WANT, journey=LINK)
    submission["verdict"] = "FAIL"
    record = json.loads((run / "record.json").read_text())
    if tamper == "no-navigate":
        record["actions"] = [a for a in record["actions"] if a["do"] != "navigate"]
    elif tamper == "no-click":
        record["actions"] = [a for a in record["actions"] if a["do"] != "click"]
    elif tamper == "click-elsewhere":
        next(a for a in record["actions"] if a["do"] == "click")["href"] = "ticket.html#t=maxharris1%2Ffactory%234"
    elif tamper == "no-before-network":
        record["network"]["before"] = []
    else:
        record["journey"] = "record-identity"
    (run / "record.json").write_text(json.dumps(record))

    outcome = mb.regrade(submission, run, "case-a", LINK, (390, 844), LINK_WANT)

    reason = "swapped-case" if tamper == "other-journey" else "missing-proof"
    assert outcome["status"] == "rejected" and reason in outcome["reasons"]


def test_regrade_accepts_a_followed_link_and_grades_where_it_landed(tmp_path):
    clean = write_run(tmp_path / "clean", "case-a", before=LINK_WANT, after=LINK_WANT, journey=LINK)
    landed = {**LINK_WANT, "address": "maxharris1/factory#4"}
    seeded = write_run(tmp_path / "seeded", "case-a", before=landed, after=landed, journey=LINK)

    assert mb.regrade({**clean, "verdict": "PASS"}, tmp_path / "clean", "case-a", LINK, (390, 844), LINK_WANT) == {
        "status": "accepted", "reasons": [], "regraded": "PASS"}
    assert mb.regrade(seeded, tmp_path / "seeded", "case-a", LINK, (390, 844), LINK_WANT) == {
        "status": "accepted", "reasons": [], "regraded": "FAIL"}


def test_runner_imports_no_provider_tracker_routing_or_database_modules():
    tree = ast.parse(SCRIPT.read_text())
    imported = {alias.name.split(".")[0] for node in ast.walk(tree) if isinstance(node, ast.Import)
                for alias in node.names}
    imported |= {node.module for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)}
    allowed = {"argparse", "contextlib", "hashlib", "json", "os", "shutil", "signal", "sqlite3", "struct", "sys",
               "tempfile", "collections", "dataclasses", "pathlib", "urllib.parse", "scripts", "scripts.verify_dashboard"}
    assert imported <= allowed, imported - allowed
    text = SCRIPT.read_text()
    assert "mode=ro" in text and "api.github.com" not in text and "ORCH_DB" not in text


def test_runner_refuses_evidence_inside_the_repository():
    result = subprocess.run([sys.executable, str(SCRIPT), "--out", str(ROOT / "evidence")], cwd=ROOT,
                            capture_output=True, text=True, timeout=60)
    assert result.returncode == 2 and "outside the repository" in result.stderr
    assert not (ROOT / "evidence").exists()


@needs_chrome
@pytest.mark.timeout(600)
def test_full_matrix_in_chromium(tmp_path):
    env = {**os.environ, "TMPDIR": str(tmp_path)}
    result = subprocess.run([sys.executable, str(SCRIPT), "--chrome", CHROME, "--out", str(tmp_path / "out")],
                            cwd=ROOT, env=env, capture_output=True, text=True, timeout=600)
    assert result.returncode == 0, result.stdout + result.stderr
    summary = json.loads(result.stdout)

    assert summary["grades"] == {"clean:PASS": 18, "restored:PASS": 18, "seeded:FAIL": 18}
    assert summary["matched_audit"]["slots"] == {"planned": 36, "matched": 36, "incomplete": 0, "missing": 0,
                                                 "noncomparable": 0}
    assert all(c["slots_complete"] == 3 for c in summary["cases"].values())
    assert [f["stage"] for f in summary["fixture_failures"]] == ["precheck"]
    assert summary["source_facts_unchanged"] is True and summary["external_requests"] == 0
    controls = summary["controls"]
    assert controls["always-pass:missed-seeded"] == 18 and controls["always-fail:flagged-healthy"] == 36
    assert controls["scripted:missed-seeded"] == controls["scripted:flagged-healthy"] == 0
    evidence = tmp_path / "out" / "evidence"
    assert {p.name for p in evidence.iterdir()} == {"claude-cloud", "cursor-cloud", "gemini-standalone"}
    assert not list(evidence.rglob("manifest.json")) and not list(evidence.rglob("observations.json"))
    assert [p.name for p in tmp_path.iterdir()] == ["out"]


@needs_chrome
def test_interrupt_stops_lanes_and_browsers_and_removes_scratch(tmp_path):
    env = {**os.environ, "TMPDIR": str(tmp_path)}
    process = subprocess.Popen([sys.executable, str(SCRIPT), "--chrome", CHROME, "--out", str(tmp_path / "out")],
                               cwd=ROOT, env=env, stdout=subprocess.PIPE, text=True)
    deadline = time.monotonic() + 120
    while not list((tmp_path / "out").rglob("record.json")) and time.monotonic() < deadline:
        time.sleep(0.2)
    process.send_signal(signal.SIGINT)
    stdout, _ = process.communicate(timeout=60)

    assert process.returncode == 130
    assert json.loads(stdout) == {"label": mb.LABEL, "ok": False, "scratch_removed": True, "stage": "interrupted"}
    assert [p.name for p in tmp_path.iterdir()] == ["out"]
    leftover = subprocess.run(["pgrep", "-f", str(tmp_path)], capture_output=True, text=True)
    assert leftover.stdout == ""
