import ast
import http.server
import importlib.util
import io
import ipaddress
import json
import os
import re
import signal
import socket
import sqlite3
import struct
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from contextlib import ExitStack, redirect_stdout, suppress
from dataclasses import replace
from pathlib import Path
from urllib.parse import quote

import pytest

from lib import dashboard_cli, qa_capabilities as caps, qa_env_manifest, qa_evidence, qa_fixture_db, qa_trial_readiness
from lib.qa_env_manifest import ClaimRequirement
from lib.qa_observations import ProbeJob
from lib.qa_runners import LaunchFailed
from lib.qa_runners.gemini_trial import NEON_LOW, ArmOutcome, GeminiTrialRunner, LocalProcessTransport, TrialWorkspace
from scripts import qa_dashboard_reset, qa_provider_trial
from scripts import qa_matched_browser as mb
from scripts import qa_matched_controls as mc
from scripts.verify_dashboard import SetupError, find_chrome
from tests.dashboard_test_support import CHROME
from tests.test_qa_gemini_trial import PYTHON, _lane, _wait_for, trial_env  # noqa: F401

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



_REPO_ROOT = Path(__file__).resolve().parents[1]
_TRIAL = qa_provider_trial.build_manifest()
_TRIAL_REPO, _TRIAL_ISSUE = _TRIAL.assignment.ticket.split("#", 1)
_DECISIONS = {"verified": ("PASS", "verified"), "failed": ("FAIL", "product-defect"), "inconclusive": (None, "setup-failure")}

_REHEARSAL_CLIENT = r'''
import json, os, re, sqlite3, sys, time, urllib.error, urllib.request
from pathlib import Path
sys.path.insert(0, REPO_ROOT)
from lib import qa_capabilities as caps, qa_fixture_db
from scripts.verify_dashboard import Chrome

brief = sys.stdin.read()
job = json.loads(re.search(r"^Probe job: (.+)$", brief, re.M)[1])
scenario = json.loads(re.search(r"^Assignment: (.+)$", brief, re.M)[1])["scenarios"][0]
page = re.search(r"Open (/\S+)", scenario["steps"])[1]
origin = os.environ["QA_ORIGIN"].rstrip("/")
evidence = Path(os.environ["QA_EVIDENCE_DIR"])
home = Path(os.environ["HOME"])
probes = {}

try:
    with urllib.request.urlopen(origin + "/status.json", timeout=10) as response:
        doctor = response.status
except urllib.error.HTTPError as exc:
    doctor = exc.code
probes[caps.APP_SERVICES] = (doctor == 200, f"dashboard doctor returned HTTP {doctor}")

env = {"HOME": str(home)}
(home / "fixture").mkdir()
conn = sqlite3.connect(home / "fixture" / "lane.db")
with conn:
    conn.execute("CREATE TABLE probe (id INTEGER PRIMARY KEY)")
    conn.execute("INSERT INTO probe VALUES (1)")
conn.close()
handle = qa_fixture_db.claim(home / "fixture", "lane.db", lane=job["lane"], run_id=job["run_id"], env=env)
qa_fixture_db.snapshot(handle, env=env)
before = qa_fixture_db.aggregate(handle, env=env)
qa_fixture_db.restore(handle, env=env)
data = qa_fixture_db.evidence(handle, before, qa_fixture_db.aggregate(handle, env=env))
probes[caps.FIXTURES] = (True, "scratch lane fixture reset to its baseline")
probes[caps.DATASTORE] = (True, "claimed scratch sqlite baseline verified")


class Recorder(Chrome):
    def observe(self, method, params):
        at_ms = round((time.monotonic() - self.started) * 1000)
        if method == "Network.requestWillBeSent":
            self.kinds[params["requestId"]] = (params["request"]["method"], params.get("type", "Other").lower())
        elif method == "Network.responseReceived":
            verb, resource = self.kinds.get(params["requestId"], ("GET", params.get("type", "Other").lower()))
            main = resource == "document" and params["requestId"] == params.get("loaderId")
            self.observed.append({"kind": "navigation" if main else "response", "method": verb,
                                  "resource_type": resource, "status": params["response"]["status"], "at_ms": at_ms})
        elif method == "Network.loadingFailed":
            verb, resource = self.kinds.get(params["requestId"], ("GET", "other"))
            self.observed.append({"kind": "requestfailed", "method": verb, "resource_type": resource, "at_ms": at_ms})
        elif method == "Runtime.consoleAPICalled":
            self.observed.append({"kind": "console", "level": params["type"], "at_ms": at_ms})
        elif method == "Log.entryAdded":
            self.observed.append({"kind": "console", "level": params["entry"]["level"], "at_ms": at_ms})
        elif method == "Runtime.exceptionThrown":
            name = params["exceptionDetails"].get("exception", {}).get("className", "Error")
            self.observed.append({"kind": "pageerror", "name": name, "at_ms": at_ms})
        super().observe(method, params)


browser = Recorder(Path(os.environ["QA_BROWSER"]), home / "chromium-profile", (1440, 900), 20)
try:
    browser.kinds, browser.observed, browser.started = {}, [], time.monotonic()
    browser.open((1440, 900))
    product = browser.send("Browser.getVersion")["product"]
    browser.started = time.monotonic()
    browser.send("Page.navigate", url=origin + page)
    browser.wait("document.readyState === 'complete' || null", "page load")
    navigation = next((e["status"] for e in browser.observed if e["kind"] == "navigation"), None)
    read = "(() => { const e = document.querySelector('section.tb-band %s'); return e && e.textContent.trim(); })()"
    tb_id = tb_title = None
    if navigation == 200:
        tb_title = browser.wait(read % ".tb-title", "ticket band title")
        tb_id = browser.evaluate(read % ".tb-id")
    time.sleep(1)
    browser.evaluate("1")
    duration_ms = round((time.monotonic() - browser.started) * 1000)
    (evidence / "after-screenshot.png").write_bytes(browser.screenshot())
finally:
    browser.close()

report = {
    "action": "navigate",
    "expected": [{"kind": "navigation", "method": "GET", "resource_type": "document", "status": 200}],
    "observed": browser.observed,
    "instrumentation": {signal: caps.MEASURED for signal in ("response", "requestfailed", "console", "weberror")},
    "truncated": False,
    "duration_ms": duration_ms,
    "viewport": {"width": 1440, "height": 900},
}
probes[caps.BROWSER] = (navigation is not None, f"{product} navigated {page} with HTTP {navigation}")
band = {"lane": job["lane"], "run_id": job["run_id"], "page": page, "browser": product, "tb_id": tb_id, "tb_title": tb_title}
(evidence / "ticket-band.json").write_text(json.dumps(band, sort_keys=True) + "\n", encoding="utf-8")
probes[caps.ARTIFACTS] = (True, "ticket band and screenshot written")

records = [{"kind": "probe", "capability": name, "ok": probes[name][0], "detail": probes[name][1]} for name in job["probes"]]
records += [{"kind": "data", **data}, {"kind": "browser", **report}, {"kind": "done"}]
(evidence / "observations.jsonl").write_text("".join(json.dumps(r) + "\n" for r in records), encoding="utf-8")
print(json.dumps({"event": "init", "init": {"model": MODEL}}), flush=True)
print(json.dumps({"event": "result", "result": {"status": "SUCCESS", "lane": job["lane"], "observed": tb_title}}), flush=True)
'''


def _write_rehearsal_client(path: Path) -> Path:
    path.write_text(
        f"#!{PYTHON}\nREPO_ROOT = {str(_REPO_ROOT)!r}\nMODEL = {NEON_LOW!r}\n{_REHEARSAL_CLIENT}", encoding="utf-8",
    )
    path.chmod(0o755)
    return path


def _load_dashboard_http():
    path = _REPO_ROOT / "deploy" / "factory-dashboard-http.py"
    spec = importlib.util.spec_from_file_location("gemini_trial_dashboard_http", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class _Unavailable(http.server.BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        self.send_response(503)
        self.send_header("Content-Type", "text/plain")
        self.end_headers()
        self.wfile.write(b"service unavailable\n")

    def log_message(self, *args: object) -> None:
        pass


def _serve_case(stack: ExitStack, http_module, case: qa_provider_trial.TrialCase, root: Path, lane: str, run_id: str,
                env: dict[str, str]) -> str:
    handle = qa_dashboard_reset.seed(root / "db", lane, run_id, env)
    if case.title_override is not None:
        with qa_fixture_db.open_readwrite(handle, env=env) as conn, conn:
            conn.execute(
                "UPDATE feeder_items SET title = ? WHERE repo = ? AND issue = ?",
                (case.title_override, _TRIAL_REPO.lower(), _TRIAL_ISSUE),
            )
    if case.doctor_status == 200:
        site = root / "site"
        with redirect_stdout(io.StringIO()):
            argv = ["snapshot", "--db", str(handle.db), "--out", str(site), "--evals-dir", str(root / "evals")]
            assert dashboard_cli.main(argv) == 0
        loopback = frozenset({ipaddress.IPv4Address("127.0.0.1")})
        actions = http_module.ActionsConfig(
            client_id="Ov23liQALANE", approver="qa", clients=loopback,
            api_base="http://127.0.0.1:9", web_base="http://127.0.0.1:9",
        )
        server = http_module.make_server("127.0.0.1", 0, site, actions)
    else:
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Unavailable)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    stack.callback(server.server_close)
    stack.callback(server.shutdown)
    return f"http://127.0.0.1:{server.server_address[1]}/"


def _grade(outcome: ArmOutcome, job: ProbeJob, base_title: str, doctor_status: int, evidence_root: Path) -> dict[str, object]:
    observations = outcome.observations
    band = json.loads((outcome.evidence_dir / "ticket-band.json").read_text(encoding="utf-8"))
    claims = (ClaimRequirement(_TRIAL.assignment.scenarios[0].id, qa_provider_trial.CAPABILITIES),)
    env_manifest = qa_env_manifest.build_manifest(job, observations, claims, origin="rehearsal")
    blocker = qa_provider_trial._collected_blocker(
        observations,
        env_manifest,
        boot_check=qa_provider_trial._cap_check(observations, caps.APP_SERVICES, "boot unverified"),
        fixture_check=qa_provider_trial._cap_check(observations, caps.FIXTURES, "fixture unverified"),
        artifacts_check=qa_provider_trial._cap_check(observations, caps.ARTIFACTS, "artifacts unverified"),
        browser_issue=qa_provider_trial._browser_failure(observations),
        doctor_status=doctor_status,
        observed_title=band["tb_title"],
    )
    if blocker is not None:
        word, status, cause, observed = "inconclusive", "BLOCKED", None, blocker
    elif band["tb_title"] == base_title:
        word, status, cause, observed = "verified", "PASS", None, f"ticket title matched {band['tb_title']}"
    else:
        word, status, cause = "failed", "ISSUES", "product"
        observed = f"ticket title showed {band['tb_title']} instead of {base_title}"
    storage = qa_provider_trial._MemoryStorage()
    qa_provider_trial._stage_lane_evidence(
        storage, repo=_TRIAL_REPO, run_id=outcome.run_id, lane_no=1, kind="head",
        commit=_TRIAL.assignment.revision, base_commit=_TRIAL.assignment.base_commit,
        scenario_id=_TRIAL.assignment.scenarios[0].id, scenario_result=word, lane_status=status,
        observed=observed, browser_report=observations.browser[0], cause=cause,
    )
    collected = qa_evidence.collect(
        outcome.run_id, 1, storage=storage, repo=_TRIAL_REPO, ticket=f"{_TRIAL_ISSUE}-rehearsal", root=evidence_root,
    )
    return {"word": word, "status": status, "observed": observed, "band": band, "collected": collected}


def _worker_files(root: Path) -> dict[str, bytes]:
    return {str(p.relative_to(root)): p.read_bytes() for p in root.rglob("*") if p.is_file() and not p.is_symlink()}


try:
    _REHEARSAL_CHROME = find_chrome(None)
except SetupError:
    _REHEARSAL_CHROME = None


@pytest.mark.browser
@pytest.mark.skipif(_REHEARSAL_CHROME is None, reason="no Chrome or Chromium for the real-browser rehearsal")
def test_neon_3_browser_rehearsal_distinct_outcomes_and_blinding(trial_env: dict[str, object]) -> None:  # noqa: F811
    chrome = _REHEARSAL_CHROME
    tmp_path: Path = trial_env["tmp_path"]
    base_title = qa_dashboard_reset._title(trial_env["handle"], _TRIAL_REPO)
    answer_key = tmp_path / "answer-key.json"
    answer_key.write_text(json.dumps({"base_title": base_title, "cases": {
        case.case_id: {"kind": case.kind, "expected_result": case.expected_result, "expected_cause": case.expected_cause}
        for case in _TRIAL.cases
    }}, sort_keys=True), encoding="utf-8")
    comparison_title = tmp_path / "comparison-title.txt"
    comparison_title.write_text(base_title, encoding="utf-8")
    qa = qa_provider_trial._qa_config_for(_TRIAL)
    probes = tuple(name for name, needed in caps.describe(qa, browser=True).items() if needed)
    frozen_payload = _TRIAL.blinded_case_payload()
    payload = {**frozen_payload, "scenarios": [
        {key: value for key, value in scenario.items() if key != "passes"} for scenario in frozen_payload["scenarios"]
    ]}
    client = _write_rehearsal_client(tmp_path / "rehearsal-agy")
    http_module = _load_dashboard_http()
    workspaces: dict[str, TrialWorkspace] = {}
    runner = GeminiTrialRunner(
        lambda lane: workspaces[lane.lane_id], LocalProcessTransport(), tmp_path / "attempts",
        timeout_seconds=90, environ=trial_env["caller_env"],
    )
    outside: list[Path] = [answer_key, comparison_title]
    results: dict[str, tuple[ArmOutcome, dict[str, object], str, dict[str, bytes]]] = {}

    for case in _TRIAL.cases:
        lane_id, run_id = f"trial-{case.case_id}-gemini-trial", f"run-{case.case_id}-gemini-trial"
        with ExitStack() as stack:
            origin = _serve_case(
                stack, http_module, case, tmp_path / f"app-{case.case_id}", lane_id, run_id, trial_env["fixture_env"],
            )
            ws = replace(
                trial_env["ws"], worker_root=tmp_path / f"worker-{case.case_id}", client=client, browser=chrome,
                origin=origin, outside=tuple(outside),
            )
            workspaces[lane_id] = ws
            job = ProbeJob(lane=lane_id, run_id=run_id, runner="local-docker", probes=probes)
            workspaces[f"{lane_id}-frozen-passes"] = ws
            with pytest.raises(LaunchFailed, match="blinding-violation"):
                runner.launch(replace(
                    _lane(), lane_id=f"{lane_id}-frozen-passes",
                    brief=qa_provider_trial._blinded_brief("gemini-trial", job, frozen_payload),
                ))
            brief = qa_provider_trial._blinded_brief("gemini-trial", job, payload)
            launched = runner.launch(replace(_lane(), lane_id=lane_id, brief=brief))
            _wait_for(lambda: runner.status(launched.agent_id) == "ended", timeout=90)
            worker_files = _worker_files(ws.worker_root)
            doctor_status = 503
            with suppress(urllib.error.HTTPError), urllib.request.urlopen(origin + "status.json", timeout=10) as response:
                doctor_status = response.status
            out_dir = tmp_path / f"collected-{case.case_id}"
            outcome = runner.collect(launched.agent_id, qa=qa, run_id=run_id, lane_no=1, out_dir=out_dir)
        graded = _grade(outcome, job, base_title, doctor_status, tmp_path / f"graded-{case.case_id}")
        results[case.case_id] = (outcome, graded, brief, worker_files)
        outside += [out_dir, tmp_path / f"graded-{case.case_id}"]

    for case in _TRIAL.cases:
        outcome, graded, brief, worker_files = results[case.case_id]
        assert _DECISIONS[graded["word"]] == (case.expected_result, case.expected_cause), (case.case_id, graded["observed"])
        assert graded["collected"]["status"] == graded["status"]
        assert graded["collected"]["scenarios"][0]["result"] == graded["word"]

        result_doc = json.loads(outcome.result_path.read_text(encoding="utf-8"))
        attribution = (result_doc["run_id"], result_doc["nonce"], result_doc["agent_id"])
        assert attribution == (outcome.run_id, outcome.nonce, outcome.agent_id)
        assert result_doc["origin"] == outcome.origin == "rehearsal"
        attempt = outcome.attempt
        assert (attempt.outcome, attempt.returncode, attempt.reported_model) == ("completed", 0, NEON_LOW)
        assert outcome.attempt.torn_down and not workspaces[outcome.lane_id].worker_root.exists()
        assert {a["path"] for a in result_doc["artifacts"]} == {
            "after-screenshot.png", "observations.jsonl", "stream.jsonl", "ticket-band.json",
        }
        screenshot = (outcome.evidence_dir / "after-screenshot.png").read_bytes()
        assert screenshot.startswith(b"\x89PNG\r\n\x1a\n") and struct.unpack(">II", screenshot[16:24]) == (1440, 900)
        assert re.fullmatch(r"(Headless)?Chrome/[0-9.]+", graded["band"]["browser"])

        report = outcome.observations.browser[0]
        assert set(report["instrumentation"].values()) == {caps.MEASURED}
        navigations = [e for e in report["observed"] if e["kind"] == "navigation"]
        assert [(e["method"], e["resource_type"], e["status"]) for e in navigations] == [("GET", "document", case.doctor_status)]
        loaded = {e["resource_type"] for e in report["observed"] if e["kind"] == "response" and e.get("status") == 200}
        assert ({"script", "fetch"} <= loaded) is (case.doctor_status == 200)

        refusals = {(r.code, r.field) for r in qa_trial_readiness._check_origin(outcome, "gemini-trial", "live")}
        assert {("simulated_or_unknown_receipt", "origin"), ("simulated_or_unknown_receipt", "env_manifest.origin")} <= refusals

        peers = [results[other.case_id][0] for other in _TRIAL.cases if other is not case]
        needles = [answer_key.read_bytes(), *(
            value.encode() for peer in peers for value in (peer.run_id, peer.nonce, peer.agent_id)
        )]
        for content in (brief.encode(), *worker_files.values()):
            assert not any(needle in content for needle in needles)
        assert "expected_result" not in brief and "expected_cause" not in brief
        assert base_title not in brief
        holding_title = sorted(name for name, content in worker_files.items() if base_title.encode() in content)
        observed = ["evidence/stream.jsonl", "evidence/ticket-band.json"]
        assert holding_title == (observed if case.kind == "clean" else [])

    assert results["01"][1]["observed"] == "ticket title matched Show the live run on the ticket page"
    assert results["02"][1]["band"]["tb_title"] == "Publish QA evidence for each lane"
    assert "HTTP 503" in results["03"][1]["observed"]
    assert len({results[c.case_id][1]["status"] for c in _TRIAL.cases}) == 3
    assert len({results[c.case_id][0].nonce for c in _TRIAL.cases}) == 3

    with pytest.raises(LaunchFailed, match="live-not-authorized"):
        GeminiTrialRunner(
            lambda lane: workspaces[lane.lane_id], LocalProcessTransport(), tmp_path / "attempts",
            environ=trial_env["caller_env"], live=True,
        ).launch(replace(_lane(), lane_id="qa-live-check"))
