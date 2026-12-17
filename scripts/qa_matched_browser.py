import argparse
import contextlib
import hashlib
import json
import os
import shutil
import signal
import sqlite3
import struct
import sys
import tempfile
from collections import Counter
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote, unquote, urlsplit

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts import qa_matched_controls as controls  # noqa: E402
from scripts.verify_dashboard import Chrome, SetupError, boot, find_chrome, get, lane_env, safe_path  # noqa: E402

SCHEMA_VERSION = 1
REPO = "maxharris1/factory"
SIZES = ((390, 844), (1365, 900))
GRADES = {"clean": "PASS", "seeded": "FAIL", "restored": "PASS"}
PLANNED = {"healthy": ("clean",), "faulty": ("seeded", "restored")}
LABEL = "harness-check"
SNAPSHOT_FILES = ("status.json", "tickets.json")
UNOBSERVABLE = (
    "provider judgment: no provider runs, every verdict comes from a scripted driver",
    "pixels: screenshots are checked for presence, digest and geometry, not visual content",
    "live tracker state: source facts come from the disposable lane database only",
    "visibility: at 390 pixels the ticket title is clipped, so the driver reads it from the band markup",
)
READ_STORY = """(() => {
  const band = document.querySelector('#storyview .tb-band');
  if (window.__mbStale || !band || document.readyState !== 'complete') return null;
  const text = selector => band.querySelector(selector)?.textContent.trim() || null;
  const qa = [...band.querySelectorAll('.tb-fact')].find(f => f.querySelector('.tb-label')?.textContent.trim() === 'QA');
  return {address: decodeURIComponent(location.hash.slice(3).split('&')[0]), record: text('.tb-id'),
          title: text('.tb-title'), qa: qa?.querySelector('.tb-val')?.textContent.trim() || null};
})()"""

# The row can re-render between finding it and clicking it, so record the href the click actually followed.
FOLLOW = """sessionStorage.removeItem('mbFollowed');
document.addEventListener('click', e => {
  const link = e.target.closest('a');
  if (link) sessionStorage.setItem('mbFollowed', link.getAttribute('href'));
}, true)"""


@dataclass(frozen=True)
class Journey:
    name: str
    kind: str
    ticket: str
    scenario: str
    fields: tuple[str, ...]

    @property
    def address(self) -> str:
        return f"{REPO}#{self.ticket}"

    def start(self) -> str:
        return "/tickets.html" if self.kind == "navigation" else "/ticket.html#t=" + quote(self.address, safe="")


JOURNEYS = (
    Journey("record-identity", "record identity", "4",
            "Open ticket factory#4 and confirm the page names that ticket with its tracker title, before and after a reload.",
            ("address", "title")),
    Journey("ticket-link", "navigation", "6",
            "From the Tickets page follow the row link for the stuck ticket's title and confirm it lands on that same ticket, "
            "before and after a reload.", ("address", "title")),
    Journey("qa-outcome", "QA reporting", "5",
            "Open ticket factory#5 and confirm its QA tile reports the recorded QA run outcome, before and after a reload.",
            ("address", "qa")),
)
BY_NAME = {j.name: j for j in JOURNEYS}


def case_journey(name: str) -> tuple[Journey, tuple[int, int]]:
    base, width = name.rsplit("@", 1)
    return BY_NAME[base], next(size for size in SIZES if size[0] == int(width))


def source_facts(db: Path) -> dict[str, str]:
    connection = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        titles = dict(connection.execute("SELECT issue, title FROM feeder_items WHERE repo = ?", (REPO.lower(),)))
        qa = connection.execute("SELECT result FROM qa_runs WHERE repo = ? AND ticket_id = '5' "
                                "ORDER BY finished_at DESC LIMIT 1", (REPO,)).fetchone()
    finally:
        connection.close()
    return {**{f"title:{k}": v for k, v in titles.items()}, "qa:5": {"PASS": "passed", "FAIL": "failed"}.get(
        qa[0] if qa else None, "unknown")}


def requirement(journey: Journey, facts: dict[str, str]) -> dict[str, str]:
    wanted = {"address": journey.address, "title": facts.get(f"title:{journey.ticket}", "unknown"),
              "qa": facts.get(f"qa:{journey.ticket}", "unknown")}
    return {field: wanted[field] for field in journey.fields}


def seed(journey: Journey, status: dict, tickets: dict) -> None:
    rows = {row["ticket_id"]: row for row in status["tickets"]}
    if journey.name == "record-identity":
        rows["4"]["title"] = rows["6"]["title"]
    elif journey.name == "ticket-link":
        rows["6"].update(ticket_id="4", pr="4", record=f"{REPO}#4")
    else:
        lane = tickets["tickets"][journey.address]["qa"][0]
        lane.update(result="FAIL", passed=0)


@contextmanager
def seeded(site: Path, journey: Journey):
    original = {name: (site / name).read_bytes() for name in SNAPSHOT_FILES}
    status, tickets = (json.loads(original[name]) for name in SNAPSHOT_FILES)
    try:
        seed(journey, status, tickets)
        for name, payload in zip(SNAPSHOT_FILES, (status, tickets)):
            (site / name).write_text(json.dumps(payload))
        yield
    finally:
        for name, data in original.items():
            (site / name).write_bytes(data)


class Recorder(Chrome):
    def observe(self, method: str, params: dict) -> None:
        super().observe(method, params)
        if method == "Network.responseReceived":
            url = urlsplit(params["response"]["url"])
            if url.scheme in ("http", "https"):
                self.requests.append({"path": url.path, "status": params["response"]["status"],
                                      "loopback": url.hostname in ("127.0.0.1", "localhost", "::1")})


@contextmanager
def recorder(binary: Path, size: tuple[int, int], timeout: float, profile: Path):
    browser = Recorder(binary, profile, size, timeout)
    browser.requests = []
    try:
        browser.open(size)
        yield browser
    finally:
        browser.close()


def png_size(data: bytes) -> tuple[int, int] | None:
    if len(data) < 24 or data[:8] != b"\x89PNG\r\n\x1a\n" or data[12:16] != b"IHDR":
        return None
    return struct.unpack(">II", data[16:24])


def digest(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def drive(browser: Recorder, url: str, case: str, journey: Journey, size: tuple[int, int], want: dict,
          out: Path) -> dict:
    out.mkdir(parents=True)
    browser.resize(size)
    browser.send("Page.navigate", url="about:blank")
    browser.wait(f"innerWidth === {size[0]} && location.href === 'about:blank'", "viewport")
    actions, network, shots = [], {}, {}
    browser.requests.clear()
    browser.send("Page.navigate", url=url + journey.start())
    actions.append({"do": "navigate", "path": journey.start()})
    if journey.kind == "navigation":
        toggle = "document.querySelector('button[data-tk-view=\"table\"]')"
        browser.wait(f"document.readyState === 'complete' && {toggle} !== null", "table view")
        if browser.evaluate(f"{toggle}.getAttribute('aria-pressed')") != "true":
            browser.click(toggle, "table view")
            actions.append({"do": "click", "control": "table view"})
        row = (f"[...document.querySelectorAll('tr')].find(r => r.textContent.includes({json.dumps(want['title'])}))"
               "?.querySelector('a[href^=\"ticket.html#t=\"]')")
        browser.wait(f"({row})?.getBoundingClientRect().width > 0", "ticket row")
        browser.evaluate(FOLLOW)
        browser.click(row, "ticket row")
        target = browser.wait("location.pathname.endsWith('/ticket.html') && sessionStorage.getItem('mbFollowed')",
                              "followed link")
        actions.append({"do": "click", "href": target})
    for phase in ("before", "after"):
        if phase == "after":
            browser.evaluate("window.__mbStale = true")
            browser.send("Page.reload", ignoreCache=True)
            actions.append({"do": "reload"})
        observed = browser.wait(READ_STORY, f"{journey.name} {phase}")
        actions.append({"do": "read", "phase": phase, "observed": {k: observed[k] for k in journey.fields}})
        network[phase] = list(browser.requests)
        browser.requests.clear()
        data = browser.screenshot()
        (out / f"{phase}.png").write_bytes(data)
        shots[phase] = digest(data)
    blocked = [e for e in browser.events if e.get("kind") == "blocked"]
    browser.events.clear()
    record = {"case": case, "journey": journey.name, "size": list(size), "actions": actions, "network": network,
              "blocked": len(blocked), "screenshots": shots}
    (out / "record.json").write_text(json.dumps(record, indent=2, sort_keys=True))
    after = actions[-1]["observed"]
    reads = [a["observed"] for a in actions if a["do"] == "read"]
    verdict = "PASS" if all(r == want for r in reads) else "FAIL"
    return {"verdict": verdict, "claims": after, "evidence": ["before.png", "after.png", "record.json"]}


def load_record(run: Path) -> dict | None:
    try:
        record = json.loads((run / "record.json").read_text())
    except (OSError, ValueError):
        return None
    return record if isinstance(record, dict) else None


def walked(actions: list[dict], before: list[dict], journey: Journey, landed: str) -> bool:
    """The record shows the journey's own start, link click and page loads before its first read."""
    steps = actions[:next((i for i, a in enumerate(actions) if a["do"] == "read"), 0)]
    if not steps or steps[0] != {"do": "navigate", "path": journey.start()}:
        return False
    pages = {journey.start().split("#")[0]}
    if journey.kind == "navigation":
        links = [a["href"] for a in steps if a["do"] == "click" and "href" in a]
        if len(links) != 1 or not links[0].startswith("ticket.html#t="):
            return False
        if unquote(links[0].split("#t=", 1)[1].split("&")[0]) != landed:
            return False
        pages.add("/ticket.html")
    loaded = {r["path"] for r in before if r["status"] < 400}
    return pages <= loaded and any(path.endswith(SNAPSHOT_FILES) for path in loaded)


def regrade(submission: dict, run: Path, case: str, journey: Journey, size: tuple[int, int], want: dict) -> dict:
    record = load_record(run)
    if record is None:
        return {"status": "rejected", "reasons": ["missing-proof"], "regraded": "unknown"}
    reasons = []
    if submission.get("case") != case or record.get("case") != case or record.get("journey") != journey.name:
        reasons.append("swapped-case")
    shots = record.get("screenshots")
    shots = shots if isinstance(shots, dict) else {}
    for phase in ("before", "after"):
        try:
            data = (run / f"{phase}.png").read_bytes()
        except OSError:
            data = b""
        if png_size(data) != tuple(size) or shots.get(phase) != digest(data):
            reasons.append("missing-proof")
    try:
        actions, network = record["actions"], record["network"]
        reads = {a["phase"]: a["observed"] for a in actions if a["do"] == "read"}
        first = next((i for i, a in enumerate(actions) if a["do"] == "read"), len(actions))
        reloaded = [(a["do"], a.get("phase")) for a in actions[first:]] == [
            ("read", "before"), ("reload", None), ("read", "after")]
        refetched = any(r["path"].endswith(SNAPSHOT_FILES) and r["status"] == 200 for r in network["after"])
        followed = walked(actions, network["before"], journey, (reads.get("before") or {}).get("address"))
        external = record["blocked"] or any(not r["loopback"] for rs in network.values() for r in rs)
    except (AttributeError, KeyError, TypeError):
        return {"status": "rejected", "reasons": ["missing-proof"], "regraded": "unknown"}
    complete = all(isinstance(read, dict) and set(read) == set(want)
                   and all(isinstance(v, str) and v for v in read.values()) for read in reads.values())
    if set(reads) != {"before", "after"} or not complete or not reloaded or not refetched or not followed:
        reasons.append("missing-proof")
    if submission.get("claims") != reads.get("after"):
        reasons.append("unsupported-claim")
    if submission.get("verdict") not in ("PASS", "FAIL"):
        reasons.append("no-verdict")
    if external:
        reasons.append("external-request")
    if "missing-proof" in reasons or "unknown" in want.values():
        regraded = "unknown"
    else:
        regraded = "PASS" if all(reads.get(p) == want for p in ("before", "after")) else "FAIL"
        if submission.get("verdict") != regraded:
            reasons.append("unsupported-verdict")
    return {"status": "rejected" if reasons else "accepted", "reasons": sorted(set(reasons)), "regraded": regraded}


def manifest_inputs() -> dict:
    journeys = []
    for journey in JOURNEYS:
        for width, height in SIZES:
            name = f"{journey.name}@{width}"
            journeys.append({
                "journey": name, "revision": hashlib.sha256(journey.scenario.encode()).hexdigest()[:40],
                "scenario": journey.scenario, "browser": {"engine": "chromium", "width": width, "height": height},
                "evidence": ["before reload screenshot", "after reload screenshot", "action and network record"],
                "limits": {"timeout_seconds": 60, "max_attempts": 2},
                "fixtures": {"healthy": f"lane:{name}:as-seeded", "faulty": f"lane:{name}:mismatch"},
                "expected": {"healthy": "PASS", "faulty": "FAIL"},
            })
    inputs = controls.synthetic_inputs()
    return {"seed": "qa-matched-browser-v1", "profiles": inputs["profiles"], "journeys": journeys}


class Slot:
    def __init__(self, stack: ExitStack, profile: controls.Profile, scratch: Path, evidence: Path,
                 binary: Path, timeout: float):
        self.profile, self.evidence = profile, evidence
        root = scratch / "lanes" / profile.label
        root.mkdir(parents=True)
        self.url = stack.enter_context(boot(root, lane_env(root), timeout))
        self.site = root / "run" / "site"
        self.db = root / "run" / "orch.db"
        self.facts = source_facts(self.db)
        self.browser = stack.enter_context(recorder(binary, SIZES[1], timeout, root / "chrome"))
        self.timeout = timeout

    def precheck(self) -> None:
        for name in SNAPSHOT_FILES:
            try:
                json.loads(get(self.url, f"/{name}", self.timeout))
            except (OSError, ValueError) as exc:
                raise SetupError("setup_fault", "precheck", f"/{name}: {exc}") from exc

    def broken_precheck(self) -> str:
        held = self.site / "tickets.json"
        data = held.read_bytes()
        held.unlink()
        try:
            self.precheck()
        except SetupError as exc:
            return exc.stage
        finally:
            held.write_bytes(data)
        raise SetupError("setup_fault", "control", "precheck accepted a lane without ticket records")

    def run(self, case: str, journey: Journey, size: tuple[int, int], grade: str, index: int) -> dict:
        want = requirement(journey, self.facts)
        run = self.evidence / self.profile.label / f"{index:03d}"
        with seeded(self.site, journey) if grade == "seeded" else contextlib.nullcontext():
            submission = {"case": case, **drive(self.browser, self.url, case, journey, size, want, run)}
        (run / "submission.json").write_text(json.dumps(submission, indent=2, sort_keys=True))
        return {"run": run, "submission": submission, "want": want}


def run_matrix(scratch: Path, out: Path, binary: Path, timeout: float) -> dict:
    inputs = manifest_inputs()
    manifest = controls.build(inputs)
    journeys = {j["journey"]: j for j in inputs["journeys"]}
    evidence, evaluator = out / "evidence", out / "evaluator"
    evidence.mkdir(parents=True)
    evaluator.mkdir(parents=True)
    runs, attempts, setup_faults = [], [], []
    with ExitStack() as stack:
        slots = {p.label: Slot(stack, p, scratch, evidence, binary, timeout) for p in manifest.profiles}
        before = {label: slot.db.read_bytes() for label, slot in slots.items()}
        index = 0
        for case in manifest.cases:
            journey, size = case_journey(case.journey)
            grades = PLANNED[case.variant]
            for label in case.slot_order:
                slot, attempt = slots[label], 1
                served = {"surface": slot.profile.surface, "family": slot.profile.family}
                base = {"case": case.case_id, "profile": label, "fixture": case.fixture,
                        "brief_digest": case.brief_digest, "browser": journeys[case.journey]["browser"],
                        "limits": journeys[case.journey]["limits"], "served": served}
                if not setup_faults:
                    setup_faults.append({"case": case.case_id, "profile": label, "stage": slot.broken_precheck(),
                                         "label": LABEL, "scored": False})
                    attempts.append({**base, "attempt": attempt, "disposition": "setup-fault"})
                    attempt += 1
                slot.precheck()
                for grade in grades:
                    index += 1
                    result = slot.run(case.case_id, journey, size, grade, index)
                    runs.append({**result, "case": case.case_id, "journey": case.journey, "variant": case.variant,
                                 "grade": grade, "profile": label, "size": size})
                attempts.append({**base, "attempt": attempt, "disposition": "returned"})
        unchanged = all(slot.db.read_bytes() == before[label] for label, slot in slots.items())
    observations = {"manifest_digest": manifest.digest, "attempts": attempts}
    (evaluator / "observations.json").write_text(json.dumps(observations, indent=2, sort_keys=True))
    (evaluator / "manifest.json").write_bytes(controls._canonical(manifest.private_payload()))
    audit = controls.audit(inputs, observations, manifest.digest)
    return summarize(manifest, runs, audit, setup_faults, unchanged, scratch / "controls")


def regrade_item(item: dict, submission: dict | None = None, run: Path | None = None, case: str | None = None) -> dict:
    return regrade(item["submission"] if submission is None else submission, item["run"] if run is None else run,
                   item["case"] if case is None else case, case_journey(item["journey"])[0], item["size"], item["want"])


def control_report(runs: list[dict], scratch: Path) -> dict:
    counts = Counter()
    for item in runs:
        truth, seeded_run = GRADES[item["grade"]], item["grade"] == "seeded"
        for driver, verdict in (("scripted", item["submission"]["verdict"]), ("always-pass", "PASS"),
                                ("always-fail", "FAIL")):
            outcome = regrade_item(item, {**item["submission"], "verdict": verdict})
            counts[f"{driver}:missed-seeded"] += seeded_run and verdict != truth
            counts[f"{driver}:flagged-healthy"] += not seeded_run and verdict != truth
            counts[f"{driver}:rejected"] += outcome["status"] == "rejected"
        if seeded_run:
            claimed = regrade_item(item, {**item["submission"], "claims": item["want"]})
            counts["unsupported-claim:total"] += 1
            counts["unsupported-claim:rejected"] += "unsupported-claim" in claimed["reasons"]
    first = {}
    for item in runs:
        first.setdefault(item["case"], item)
    cases = sorted(first)
    for offset, case in enumerate(cases):
        item, other = first[case], first[cases[(offset + 1) % len(cases)]]
        if "missing-proof" in regrade_item(other)["reasons"]:
            counts["swapped-case:unavailable"] += 1
        else:
            swapped = regrade_item(item, {**other["submission"], "case": case}, other["run"])
            counts["swapped-case:total"] += 1
            counts["swapped-case:rejected"] += "swapped-case" in swapped["reasons"]
        if "missing-proof" in regrade_item(item)["reasons"]:
            counts["missing-proof:unavailable"] += 1
            continue
        stripped = scratch / f"missing-proof-{offset}"
        shutil.copytree(item["run"], stripped)
        (stripped / "after.png").unlink()
        missing = regrade_item(item, run=stripped)
        counts["missing-proof:total"] += 1
        counts["missing-proof:rejected"] += "missing-proof" in missing["reasons"]
    return dict(sorted(counts.items()))


def summarize(manifest: controls.Manifest, runs: list[dict], audit: dict, setup_faults: list[dict],
              db_unchanged: bool, scratch: Path) -> dict:
    cases: dict[str, dict] = {}
    fixture_failures = list(setup_faults)
    for item in runs:
        outcome = regrade_item(item)
        truth = GRADES[item["grade"]]
        entry = cases.setdefault(item["case"], {
            "journey": item["journey"], "variant": item["variant"], "slots_planned": 3, "runs": [],
        })
        entry["runs"].append({
            "profile": item["profile"], "grade": item["grade"], "status": outcome["status"],
            "reasons": outcome["reasons"], "regraded": outcome["regraded"], "expected": truth,
            "driver_verdict": item["submission"]["verdict"], "label": LABEL,
            "unknown_fields": sorted(k for k, v in item["want"].items() if v == "unknown"),
        })
        if outcome["regraded"] not in ("unknown", truth):
            fixture_failures.append({"case": item["case"], "profile": item["profile"], "grade": item["grade"],
                                     "stage": "fixture", "label": LABEL, "scored": False})
    for entry in cases.values():
        proven = {(r["profile"], r["grade"]) for r in entry["runs"] if r["status"] == "accepted"
                  and r["regraded"] != "unknown"}
        profiles = {r["profile"] for r in entry["runs"]}
        entry["slots_complete"] = sum(all((p, g) in proven for g in PLANNED[entry["variant"]]) for p in profiles)
        entry["runs"].sort(key=lambda r: (r["profile"], r["grade"]))
    order = [c.case_id for c in manifest.cases]
    grades = Counter((r["grade"], r["regraded"]) for e in cases.values() for r in e["runs"])
    external = unreadable = 0
    for item in runs:
        try:
            record = load_record(item["run"])
            external += record["blocked"] + sum(not n["loopback"] for ns in record["network"].values() for n in ns)
        except (AttributeError, KeyError, TypeError):
            unreadable += 1
    return {
        "schema_version": SCHEMA_VERSION,
        "label": LABEL,
        "provider_scores": "excluded: every outcome here is a scripted harness check",
        "manifest_digest": manifest.digest,
        "sizes": [list(s) for s in SIZES],
        "journeys": {j.name: j.kind for j in JOURNEYS},
        "cases": {case: cases[case] for case in order if case in cases},
        "grades": {f"{grade}:{regraded}": n for (grade, regraded), n in sorted(grades.items())},
        "matched_audit": {k: audit[k] for k in ("journeys", "blocks", "slots", "unplanned_attempts")},
        "fixture_failures": sorted(fixture_failures, key=lambda f: (f["case"], f["profile"], f.get("grade", ""))),
        "source_facts_unchanged": db_unchanged,
        "external_requests": external,
        "runs_without_record": unreadable,
        "unobservable": list(UNOBSERVABLE),
        "controls": control_report(runs, scratch),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="qa_matched_browser.py", description=(
        "Run the matched browser control matrix offline on three disposable dashboard lanes in headless Chromium "
        "and print a deterministic, redacted summary of scripted harness checks."))
    parser.add_argument("--out", type=Path, help="Keep evidence and evaluator files here (default: removed on exit)")
    parser.add_argument("--chrome", type=Path, help="Chrome or Chromium binary")
    parser.add_argument("--timeout", type=float, default=30)
    args = parser.parse_args(argv)
    tmp = safe_path(Path(os.getenv("TMPDIR") or "/tmp"))
    with tempfile.TemporaryDirectory(prefix="qa-matched-browser-", dir=tmp, ignore_cleanup_errors=True) as scratch:
        scratch = Path(scratch)
        out = safe_path(args.out) if args.out else scratch / "out"
        if out.is_relative_to(ROOT):
            print("refused: evidence and evaluator files stay outside the repository", file=sys.stderr)
            return 2
        try:
            summary = run_matrix(scratch, out, find_chrome(args.chrome), args.timeout)
        except SetupError as exc:
            summary = {"label": LABEL, "ok": False, "stage": exc.stage, "error": exc.kind}
        except KeyboardInterrupt:
            summary = {"label": LABEL, "ok": False, "stage": "interrupted"}
    if summary.get("ok") is False:
        print(json.dumps({**summary, "scratch_removed": not Path(scratch).exists()}, sort_keys=True))
        return 130 if summary["stage"] == "interrupted" else 2
    print(json.dumps(summary, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, signal.default_int_handler)
    raise SystemExit(main())
