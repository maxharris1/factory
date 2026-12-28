"""Read-only corroboration of operator observations against retained QA files.

The input is a private, reduced export. Nothing in it grants placement or
promotion. In particular a pass alone cannot establish runtime isolation.
"""
from __future__ import annotations

import hashlib
import re
from itertools import combinations
from pathlib import Path

from lib import qa_evidence as storage
from lib.qa_audit import AskedScenario, LaneEvidence, audit
from lib.qa_storage import PASS_OUTPUT, RESULT_NAME, check_id

IDENTITY = ("repo", "runner", "account", "environment", "worker")
RESOURCES = ("sandbox", "workspace", "ports", "database")
SHA = re.compile(r"[0-9a-f]{40}")
CAPABILITIES = {
    "playwright_chromium": "verify Playwright drove Chromium against the app",
    "private_docker": "verify a working lane-private Docker daemon",
    "supabase_reset_readback": "verify a disposable Supabase reset and fixture readback",
    "cold_start": "verify a fresh boot",
    "cleanup": "confirm teardown of disposable services",
    "browser_assertion": "inspect the assertion and screenshot against the brief",
}


class AuditGap(ValueError):
    """Only fixed operator guidance may be printed."""


def _require(ok: object, reason: str) -> None:
    if not ok:
        raise AuditGap(reason)


def _known(value: object) -> bool:
    return isinstance(value, str) and value.strip().lower() not in ("", "unknown", "unavailable", "n/a", "none")


def _files(fd: int, manifest: dict, needed: set[str], screenshots: dict) -> None:
    """Check post-scrub bytes, never the pre-scrub log hash in result.json."""
    entries = manifest.get("files")
    _require(isinstance(entries, list) and manifest.get("mismatches") == [], "check manifest and intake mismatches")
    listed = set()
    for item in entries:
        _require(isinstance(item, dict), "invalid manifest entry")
        path = item.get("path")
        parts = storage._safe_parts(path)
        _require(parts and "/".join(parts) == path and path not in listed, "invalid or duplicate file")
        listed.add(path)
        if path not in needed:
            continue  # Optional traces may already have expired.
        size = item.get("size")
        _require(type(size) is int and size > 0 and storage.confined_file_size(fd, parts) == size,
                 "missing, unsafe or truncated retained file")
        if path in screenshots:
            original = screenshots[path]
            _require(original["size"] == size and original["sha256"] == item.get("sha256"),
                     "screenshot differs from scenario receipt")
        with storage._open_file(fd, parts) as stream:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
        _require(digest == item.get("sha256"), "retained digest mismatch")
    _require(needed <= listed, "required browser evidence absent from manifest")


def _screenshots(observed: list[dict], asked: list[AskedScenario]) -> dict:
    """Bind each file to its scenario. Text can legitimately change when scrubbed."""
    images = {}
    by_id = {s["id"]: s for s in observed}
    for scenario in asked:
        artifacts = by_id[scenario.id].get("artifacts")
        _require(isinstance(artifacts, list), "missing scenario receipts")
        receipts = {}
        for item in artifacts:
            path = item.get("path") if isinstance(item, dict) else None
            parts = storage._safe_parts(path) if isinstance(path, str) else None
            _require(parts and "/".join(parts) == path and path not in receipts, "invalid scenario receipt")
            receipts[path] = item
        for path in (scenario.after, scenario.pass_output):
            entry = receipts.get(path, {})
            _require(type(entry.get("size")) is int and entry["size"] > 0
                     and isinstance(entry.get("sha256"), str) and re.fullmatch(r"[0-9a-f]{64}", entry["sha256"]),
                     "missing or malformed scenario receipt")
        images[scenario.after] = receipts[scenario.after]
    return images


def _evidence(root: Path, run: dict) -> None:
    run_id, lane, head = run["run_id"], run["lane"], run["head"]
    _require(type(lane) is int and 1 <= lane <= 8, "verify lane number")
    folder = storage.run_dir(root, run["repo"], run["ticket"], run_id)
    with storage.open_run_evidence(root, run_id, str(folder)) as run_fd:
        _require(run_fd is not None, "locate retained run folder")
        with storage.open_lane_dir(run_fd, lane) as fd:
            _require(fd is not None, "locate retained lane folder")
            manifest = storage.read_confined_json(fd, storage.MANIFEST_NAME)
            result = storage.read_confined_json(fd, RESULT_NAME)
            for doc in (manifest, result):
                _require(doc and doc.get("run_id") == run_id and type(doc.get("lane")) is int
                         and doc["lane"] == lane and doc.get("commit") == head, "verify retained run, lane and head")
            _require(result.get("status") == "PASS" and result.get("kind") == "head", "verify head lane verdict")
            ids = run["scenarios"]
            _require(isinstance(ids, list) and ids and all(isinstance(s, str) and re.fullmatch(r"s-[0-9]+", s)
                                                          for s in ids) and len(ids) == len(set(ids)),
                     "verify dispatched scenarios")
            asked = [AskedScenario(s, f"{s}/after-screenshot.png", f"{s}/{PASS_OUTPUT}") for s in ids]
            observed = result.get("scenarios")
            _require(isinstance(observed, list) and len(observed) == len(ids)
                     and all(isinstance(s, dict) and s.get("result") == "verified" for s in observed),
                     "inspect scenario outcomes")
            _require(_known(run.get("method")), "verify assigned method")
            lane_data = LaneEvidence(lane, head, run["method"], result, manifest)
            _require(audit([lane_data], asked, start_commit=head, current_head=head) == "clean",
                     "verify assigned scenarios, method and artifacts")
            needed = {RESULT_NAME, *(path for a in asked for path in (a.after, a.pass_output))}
            _files(fd, manifest, needed, _screenshots(observed, asked))


def _identity(target: dict, run: dict, gaps: list[str]) -> None:
    for key in IDENTITY:
        if not _known(target.get(key)) or target[key] != run.get(key):
            gaps.append(f"verify actual {key} against target")
    if not SHA.fullmatch(str(run.get("worker"))):
        gaps.append("verify full worker revision")
    if run.get("account_confirmed") is not True:
        gaps.append("confirm actual account attribution")
    _require(run["repo"] == target["repo"] and SHA.fullmatch(run["head"]), "verify tested repo and revision")
    _require(run.get("source") == "dispatched" and run.get("scope") == "full" and run.get("report") == "PASS", "confirm dispatched full PASS report")
    check_id(run["run_id"], "run")


def _overlap(a: dict, b: dict) -> bool:
    return max(a["started"], b["started"]) < min(a["ended"], b["ended"])


def assess(root: Path, receipt: dict) -> dict:
    """Only the operator supplies host observations. Return no user-controlled text."""
    gaps: list[str] = []
    verified = []
    seen = set()
    isolated = False
    try:
        target, runs = receipt["target"], receipt["runs"]
        _require(isinstance(runs, list) and 1 <= len(runs) <= 20, "supply one to twenty observations")
        _require(all(_known(target.get(k)) and target[k] == runs[0].get(k) for k in ("ticket", "head", "run_id")),
                 "match first report to requested ticket, head and run")
        for run in runs:
            _identity(target, run, gaps)
            _require(run["run_id"] not in seen, "duplicate dispatch")
            seen.add(run["run_id"])
            _evidence(root, run)
            verified.append(run)
            if not re.fullmatch(r"v?24[.][0-9]+[.][0-9]+", str(run.get("node"))):
                gaps.append("verify Node 24 in the lane")
            for key, remedy in CAPABILITIES.items():
                if run.get(key) is not True:
                    gaps.append(remedy)
            if run.get("shared_host_socket") is not False or run.get("production_access") is not False:
                gaps.append("exclude shared host sockets and production access")
            _require(all(type(run[k]) is int for k in ("started", "ended"))
                     and 0 < run["started"] < run["ended"], "verify observed runtime interval")
            if not all(_known(run.get(k)) for k in RESOURCES):
                gaps.append("identify isolated lane resources")
        for a, b in combinations(verified, 2):
            if a.get("sandbox") == b.get("sandbox"):
                gaps.append("confirm independent cold starts")
            if _overlap(a, b):
                if (all(_known(a.get(k)) and _known(b.get(k)) and a[k] != b[k] for k in RESOURCES)
                        and all(r.get("cross_read_denied") is True for r in (a, b))):
                    isolated = True
                else:
                    gaps.append("check shared resources and concurrent cross-read isolation")
    except AuditGap as exc:
        gaps.append(str(exc))
    except (ValueError, KeyError, TypeError, AttributeError, RecursionError, OSError):
        gaps.append("incomplete or invalid private receipt or evidence")
    if len(verified) < 2:
        gaps.append("need a second independent dispatched pass")
    if not isolated:
        gaps.append("need overlapping isolation proof")
    return {"status": "BLOCKED" if gaps else "CORROBORATED", "retained_passes": len(verified),
            "overlap_proven": isolated and not gaps, "remedies": list(dict.fromkeys(gaps))}
