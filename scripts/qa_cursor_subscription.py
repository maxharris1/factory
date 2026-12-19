from __future__ import annotations

import json
import re
import sys
import time
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

if __name__ == "__main__":
    sys.dont_write_bytecode = True
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from lib import qa_trial_profiles as profiles
from lib.qa_trial_readiness import DEFAULT_MAX_AGE_SECONDS
from scripts import qa_matched_browser as browser

MAX_RANKS = 16
PREFLIGHT = {"account", "head", "ranking", "snapshot"}
AUDIT = PREFLIGHT | {"run", "serving", "billing", "browser", "retained", "production"}


@dataclass(frozen=True)
class Selection:
    category: str
    model: str | None = None


def _hex(value: object, length: int) -> bool:
    return isinstance(value, str) and len(value) == length and bool(re.fullmatch("[0-9a-f]+", value))


def _fresh(observed: object, now: int) -> bool:
    return type(observed) is int and 0 <= now - observed <= DEFAULT_MAX_AGE_SECONDS


def _grok_pin(name: str) -> bool:
    return bool(re.fullmatch(r"grok-[a-z0-9]+(?:[._-][a-z0-9]+)*", name)
                and not {"auto", "default", "latest", "unknown"}.intersection(re.split("[._-]", name)))


def select(packet: dict, now: int) -> Selection:
    if set(packet) - AUDIT:
        return Selection("invalid-input")
    account, ranking, snapshot = packet.get("account"), packet.get("ranking"), packet.get("snapshot")
    if not (_hex(account, 16) and _hex(packet.get("head"), 40) and isinstance(snapshot, dict)
            and isinstance(ranking, list) and 1 <= len(ranking) <= MAX_RANKS
            and all(isinstance(name, str) and 0 < len(name) <= 128 for name in ranking)
            and len(set(ranking)) == len(ranking)):
        return Selection("invalid-input")
    if snapshot.get("account") != account or snapshot.get("personal") is not True:
        return Selection("wrong-account")
    if not _fresh(snapshot.get("observed_at"), now):
        return Selection("stale")
    if snapshot.get("overage_blocked") is not True:
        return Selection("spend-unprotected")
    if set(snapshot) != {"account", "observed_at", "personal", "overage_blocked", "options"}:
        return Selection("invalid-input")
    options = snapshot["options"]
    if not isinstance(options, list):
        return Selection("invalid-input")
    by_name = {}
    for option in options:
        if not isinstance(option, dict) or set(option) != {"model", "kind", "available", "included"}:
            return Selection("invalid-input")
        name = option["model"]
        if not isinstance(name, str) or name in by_name:
            return Selection("invalid-input")
        by_name[name] = option
    for rank, name in enumerate(ranking, 1):
        row = by_name.get(name, {})
        if (_grok_pin(name) and row.get("kind") == profiles.PIN
                and row.get("available") is True and row.get("included") is True):
            return Selection(f"rank-{rank}", name)
    return Selection("no-eligible-model")


def _matched_control(summary: object) -> bool:
    if not isinstance(summary, dict):
        return False
    inputs = browser.manifest_inputs()
    manifest = browser.controls.build(inputs)
    clean = browser.controls.clean_observations(manifest, inputs)
    audit = browser.controls.audit(inputs, clean, manifest.digest)
    cases = {}
    grades = Counter()
    for case in manifest.cases:
        runs = []
        for profile in sorted(case.slot_order):
            for grade in sorted(browser.PLANNED[case.variant]):
                verdict = browser.GRADES[grade]
                grades[f"{grade}:{verdict}"] += 1
                runs.append(dict(profile=profile, grade=grade, status="accepted", reasons=[], regraded=verdict,
                                 expected=verdict, driver_verdict=verdict, label=browser.LABEL, unknown_fields=[]))
        cases[case.case_id] = dict(journey=case.journey, variant=case.variant, slots_planned=len(case.slot_order),
                                   slots_complete=len(case.slot_order), runs=runs)
    first = manifest.cases[0]
    faulty = grades["seeded:FAIL"]
    healthy = grades["clean:PASS"] + grades["restored:PASS"]
    expected = {
        "sizes": [list(size) for size in browser.SIZES],
        "journeys": {j.name: j.kind for j in browser.JOURNEYS},
        "controls": {
            "scripted:missed-seeded": 0, "scripted:flagged-healthy": 0, "scripted:rejected": 0,
            "always-pass:missed-seeded": faulty, "always-pass:flagged-healthy": 0, "always-pass:rejected": faulty,
            "always-fail:missed-seeded": 0, "always-fail:flagged-healthy": healthy, "always-fail:rejected": healthy,
            "missing-proof:total": len(cases), "missing-proof:rejected": len(cases),
            "swapped-case:total": len(cases), "swapped-case:rejected": len(cases),
            "unsupported-claim:total": faulty, "unsupported-claim:rejected": faulty,
        },
        "schema_version": browser.SCHEMA_VERSION, "label": browser.LABEL, "manifest_digest": manifest.digest,
        "cases": cases, "grades": grades, "external_requests": 0, "runs_without_record": 0,
        "source_facts_unchanged": True,
        "fixture_failures": [dict(case=first.case_id, profile=first.slot_order[0], stage="precheck",
                                  label=browser.LABEL, scored=False)],
        "matched_audit": {k: audit[k] for k in ("journeys", "blocks", "slots", "unplanned_attempts")},
    }
    actual = {k: v for k, v in summary.items() if k not in ("provider_scores", "unobservable")}
    return json.dumps(actual, sort_keys=True) == json.dumps(expected, sort_keys=True)


def _served(run: dict, serving: dict, selected: str, now: int) -> bool:
    models = serving["models"]
    if serving["source"] != "execution" or serving["complete"] is not True:
        return False
    if not isinstance(models, list) or not models or None in models:
        return False
    bound = profiles.BoundProfile("cursor-cloud", selected, profiles.PIN, None, profiles.OMITTED, run["environment"])
    receipts = [
        profiles.ExecutionReceipt("provider", serving["run_id"], "cursor-cloud", serving["environment"],
                                  model, None, serving["recorded_at"])
        for model in models
    ]
    verdict = profiles.qualify_attempt(bound, run["run_id"], run["started_at"], True, receipts, now=now)
    return run["selected"] == selected and verdict.model_attributed


def _included(billing: dict) -> bool:
    return (billing["final"] is True and billing["category"] == "included"
            and all(type(billing[key]) is int and billing[key] == 0 for key in ("paid_credit_debit", "new_charges")))


def _retained(run: dict, control: dict, retained: object) -> bool:
    return (control["platform"] == "cursor-cloud" and control["environment"] == run["environment"]
            and _hex(control["archive_sha256"], 64) and isinstance(retained, dict)
            and set(retained) == {"run_id", "archive_sha256", "summary"}
            and retained["run_id"] == run["run_id"] and retained["archive_sha256"] == control["archive_sha256"]
            and _matched_control(retained["summary"]))


PRODUCTION = ("duplicate_delivery", "private_head_assignment", "result_collection", "confirmed_cancellation")
RUN_FIELDS = {"run_id", "account", "head", "started_at", "environment", "platform", "personal", "selected",
              "completed", "count"}
BINDING = {"run_id", "account", "head"}


def audit(packet: dict, now: int) -> dict:
    selection = select(packet, now)
    run = packet.get("run")
    hosted = (isinstance(run, dict) and set(run) == RUN_FIELDS
              and _hex(run["run_id"], 16) and _hex(run["environment"], 16)
              and _hex(run["account"], 16) and run["account"] == packet.get("account")
              and _hex(run["head"], 40) and run["head"] == packet.get("head")
              and run["platform"] == "cursor-cloud" and run["personal"] is True and run["completed"] is True
              and type(run["count"]) is int and run["count"] == 1 and _fresh(run["started_at"], now))
    selected = selection.model
    if selected is not None:
        hosted = hosted and packet["snapshot"]["observed_at"] <= run["started_at"]

    def matched(section: str, fields: set[str]) -> bool:
        receipt = packet.get(section)
        return (hosted and isinstance(receipt, dict) and set(receipt) == BINDING | {"recorded_at"} | fields
                and all(receipt[k] == run[k] for k in BINDING)
                and _fresh(receipt["recorded_at"], now) and receipt["recorded_at"] >= run["started_at"])

    serving = matched("serving", {"environment", "source", "complete", "models"})
    billing = matched("billing", {"final", "category", "paid_credit_debit", "new_charges"})
    control = matched("browser", {"environment", "platform", "archive_sha256"})

    def status(section: str, ok: bool) -> str:
        if section not in packet:
            return "unverified"
        return "verified" if ok else "failed"

    checks = {
        "hosted": status("run", hosted),
        "served_model": status("serving", serving and selected is not None
                               and _served(run, packet["serving"], selected, now)),
        "billing": status("billing", billing and _included(packet["billing"])),
        "browser": status("browser", control and _retained(run, packet["browser"], packet.get("retained"))),
    }
    production = packet.get("production")
    production = production if isinstance(production, dict) else {}
    blockers = {k: "failed" if production.get(k) == "failed" else "unverified" for k in PRODUCTION}
    if isinstance(run, dict):
        if type(run.get("count")) is int and run["count"] > 1:
            blockers["duplicate_delivery"] = "failed"
        if "head" in run and run["head"] != packet.get("head"):
            blockers["private_head_assignment"] = "failed"
    complete = all(result == "verified" for result in checks.values())
    return {"selection": selection.category, **checks, "pilot": "verified" if complete else "blocked",
            "defect_detection": "unscored", "automatic_cutover": "blocked", "production": blockers}


def _unique(pairs: list[tuple]) -> dict:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError
    return result


def main() -> int:
    try:
        packet = json.load(sys.stdin, object_pairs_hook=_unique)
    except (ValueError, RecursionError, OSError):
        packet = None
    if isinstance(packet, dict) and sys.argv[1:] == ["select"] and set(packet) <= PREFLIGHT:
        selection = select(packet, int(time.time()))
        print(json.dumps({"selection": selection.category}))
        return 0 if selection.model is not None else 2
    if isinstance(packet, dict) and sys.argv[1:] == ["audit"]:
        report = audit(packet, int(time.time()))
        print(json.dumps(report, sort_keys=True))
        return 0 if report["pilot"] == "verified" else 2
    print('{"error":"invalid-input"}')
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
