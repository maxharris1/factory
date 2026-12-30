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
TRANSPORTS = ("automation", "direct-cli")
CLI_FIELDS = {"monitor_only", "remote_stop_attended", "api_key_override", "substitution_blocked", "cloud_eligible"}
CHECKOUT_FIELDS = {"head", "branch", "detached", "published", "remote_head", "dirty", "untracked"}
LEGACY_PREFLIGHT = {"account", "head", "ranking", "snapshot"}
PREFLIGHT = LEGACY_PREFLIGHT | {"transport", "cli", "checkout"}
AUDIT = LEGACY_PREFLIGHT | {"transport", "run", "serving", "billing", "browser", "retained", "production"}
DIRECT_AUDIT = PREFLIGHT | {"send", "stop", "run", "serving", "billing", "browser", "retained", "production"}
SEND_FIELDS = {"outcome", "requested_model", "local_exit", "reconciled", "duplicate_send", "auto_retry"}
POST_PREFLIGHT = {"send", "stop", "run", "serving", "billing", "browser", "retained"}


@dataclass(frozen=True)
class Selection:
    category: str
    model: str | None = None
    transport: str = "automation"


def _hex(value: object, length: int) -> bool:
    return isinstance(value, str) and len(value) == length and bool(re.fullmatch("[0-9a-f]+", value))


def _fresh(observed: object, now: int) -> bool:
    return type(observed) is int and 0 <= now - observed <= DEFAULT_MAX_AGE_SECONDS


def _grok_pin(name: str) -> bool:
    return bool(re.fullmatch(r"grok-[a-z0-9]+(?:[._-][a-z0-9]+)*", name)
                and not {"auto", "default", "latest", "unknown"}.intersection(re.split("[._-]", name)))


def _transport(packet: dict) -> str | None:
    if "transport" not in packet:
        return "automation"
    value = packet["transport"]
    return value if isinstance(value, str) and value in TRANSPORTS else None


def _branch(name: object) -> bool:
    return (isinstance(name, str) and 0 < len(name) <= 128
            and name != "HEAD" and name.lower() != "unknown"
            and bool(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/-]*", name))
            and "//" not in name and ".." not in name
            and not name.endswith(("/", ".", ".lock"))
            and not any(part.startswith(".") or part.endswith(".lock") for part in name.split("/")))


def _direct_cli_issue(cli: object, *, completed_control: bool = False) -> str | None:
    allowed = CLI_FIELDS | {"verify_after_run"} if completed_control else CLI_FIELDS
    if not isinstance(cli, dict) or set(cli) - allowed:
        return "invalid-input"
    if cli.get("api_key_override") is not False:
        return "api-key-override"
    if "verify_after_run" in cli:
        if (cli["verify_after_run"] is not True or cli.get("monitor_only") is not True
                or cli.get("substitution_blocked", False) is not None):
            return "substitution-risk"
    elif cli.get("substitution_blocked") is not True:
        return "substitution-risk"
    if cli.get("cloud_eligible") is not True:
        return "cloud-ineligible"
    if "monitor_only" in cli:
        if cli["monitor_only"] is True and cli.get("remote_stop_attended") is False:
            return None
        return "invalid-input"
    if cli.get("remote_stop_attended") is not True:
        return "stop-unattended"
    return None


def _checkout_issue(checkout: object, head: str) -> str | None:
    if not isinstance(checkout, dict):
        return "checkout-unsafe"
    if set(checkout) - CHECKOUT_FIELDS:
        return "invalid-input"
    if not (
        _hex(checkout.get("head"), 40) and checkout["head"] == head
        and _hex(checkout.get("remote_head"), 40) and checkout["remote_head"] == head
        and _branch(checkout.get("branch"))
        and checkout.get("detached") is False and checkout.get("published") is True
        and checkout.get("dirty") is False and checkout.get("untracked") is False
    ):
        return "checkout-unsafe"
    return None


def select(packet: dict, now: int) -> Selection:
    return _select(packet, now, completed_control=False)


def _select(packet: dict, now: int, *, completed_control: bool) -> Selection:
    if not isinstance(packet, dict):
        return Selection("invalid-input")
    transport = _transport(packet)
    if transport is None:
        return Selection("invalid-input")
    allowed = PREFLIGHT if transport == "direct-cli" else AUDIT
    if set(packet) - allowed:
        return Selection("invalid-input", transport=transport)
    account, head, ranking, snapshot = (
        packet.get("account"), packet.get("head"), packet.get("ranking"), packet.get("snapshot")
    )
    if not (_hex(account, 16) and _hex(head, 40) and isinstance(snapshot, dict)
            and isinstance(ranking, list) and 1 <= len(ranking) <= MAX_RANKS
            and all(isinstance(name, str) and 0 < len(name) <= 128 for name in ranking)
            and len(set(ranking)) == len(ranking)):
        return Selection("invalid-input", transport=transport)
    if snapshot.get("account") != account or snapshot.get("personal") is not True:
        return Selection("wrong-account", transport=transport)
    if not _fresh(snapshot.get("observed_at"), now):
        return Selection("stale", transport=transport)
    if snapshot.get("overage_blocked") is not True:
        return Selection("spend-unprotected", transport=transport)
    fields = {"account", "observed_at", "personal", "overage_blocked", "options"}
    if transport == "direct-cli":
        cli_issue = _direct_cli_issue(packet.get("cli"), completed_control=completed_control)
        if cli_issue is not None:
            return Selection(cli_issue, transport=transport)
        if snapshot.get("paid_credits_blocked") is not True:
            return Selection("paid-credits-unprotected", transport=transport)
        if snapshot.get("topups_blocked") is not True:
            return Selection("topups-unprotected", transport=transport)
        fields.update({"paid_credits_blocked", "topups_blocked"})
    if set(snapshot) != fields:
        return Selection("invalid-input", transport=transport)
    options = snapshot["options"]
    if not isinstance(options, list):
        return Selection("invalid-input", transport=transport)
    by_name = {}
    for option in options:
        if not isinstance(option, dict) or set(option) != {"model", "kind", "available", "included"}:
            return Selection("invalid-input", transport=transport)
        name = option["model"]
        if not isinstance(name, str) or name in by_name:
            return Selection("invalid-input", transport=transport)
        by_name[name] = option
    if transport == "direct-cli":
        checkout_issue = _checkout_issue(packet.get("checkout"), head)
        if checkout_issue is not None:
            return Selection(checkout_issue, transport=transport)
        # The disposable composer kit checked spending before launch and deferred
        # model and included-category verification to the hosted receipts.
        if completed_control and packet["cli"].get("verify_after_run") is True:
            if ranking != ["grok-4.7"] or list(by_name) != ranking:
                return Selection("no-eligible-model", transport=transport)
            row = by_name["grok-4.7"]
            if row["kind"] == profiles.PIN and row["available"] is True and row["included"] is None:
                return Selection("rank-1", "grok-4.7", transport)
    for rank, name in enumerate(ranking, 1):
        row = by_name.get(name, {})
        if (_grok_pin(name) and row.get("kind") == profiles.PIN
                and row.get("available") is True and row.get("included") is True):
            return Selection(f"rank-{rank}", name, transport)
    return Selection("no-eligible-model", transport=transport)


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


def _retained(run: dict, control: dict, retained: object, transport: str = "automation") -> bool:
    expected_keys = {"run_id", "archive_sha256", "summary"}
    if transport == "direct-cli":
        expected_keys |= {"transport"}
    return (control["platform"] == "cursor-cloud" and control["environment"] == run["environment"]
            and _hex(control["archive_sha256"], 64) and isinstance(retained, dict)
            and set(retained) == expected_keys
            and (transport != "direct-cli" or retained["transport"] == "direct-cli")
            and retained["run_id"] == run["run_id"] and retained["archive_sha256"] == control["archive_sha256"]
            and _matched_control(retained["summary"]))


PRODUCTION = ("duplicate_delivery", "private_head_assignment", "result_collection", "confirmed_cancellation")
RUN_FIELDS = {"run_id", "account", "head", "started_at", "environment", "platform", "personal", "selected",
              "completed", "count"}
DIRECT_RUN_FIELDS = RUN_FIELDS | {"transport"}
BINDING = {"run_id", "account", "head"}
STOP_FIELDS = BINDING | {"transport", "recorded_at", "attended", "ack", "remote_terminal_confirmed", "local_exit"}


def _send_valid(send: object) -> bool:
    return (
        isinstance(send, dict) and set(send) == SEND_FIELDS
        and send["outcome"] in ("accepted", "uncertain")
        and isinstance(send["requested_model"], str) and 0 < len(send["requested_model"]) <= 128
        and type(send["local_exit"]) is int
        and type(send["reconciled"]) is bool
        and type(send["duplicate_send"]) is bool
        and type(send["auto_retry"]) is bool
    )


def _blockers(packet: dict) -> dict[str, str]:
    production = packet.get("production")
    production = production if isinstance(production, dict) else {}
    blockers = {k: "failed" if production.get(k) == "failed" else "unverified" for k in PRODUCTION}
    run = packet.get("run")
    if isinstance(run, dict):
        if type(run.get("count")) is int and run["count"] > 1:
            blockers["duplicate_delivery"] = "failed"
        if "head" in run and run["head"] != packet.get("head"):
            blockers["private_head_assignment"] = "failed"
    send = packet.get("send")
    if isinstance(send, dict) and (send.get("duplicate_send") is True or send.get("auto_retry") is True):
        blockers["duplicate_delivery"] = "failed"
    return blockers


def _audit_direct(packet: dict, now: int) -> dict:
    valid_keys = not (set(packet) - DIRECT_AUDIT)
    preflight_packet = {k: packet[k] for k in PREFLIGHT if k in packet}
    completed = {"send", "run", "serving", "billing", "browser", "retained"} <= packet.keys() and "stop" not in packet
    selection = (_select(preflight_packet, now, completed_control=completed)
                 if valid_keys else Selection("invalid-input", transport="direct-cli"))
    selected = selection.model

    has_post_send = bool((POST_PREFLIGHT - {"send"}) & packet.keys())
    send = packet.get("send")
    send_present = "send" in packet
    send_valid = _send_valid(send)
    dup_violation = send_valid and (send["duplicate_send"] or send["auto_retry"])
    uncertain = send_valid and send["outcome"] == "uncertain" and not send["reconciled"]
    if not send_present:
        reconciliation = "failed" if has_post_send else "not-required"
    elif not send_valid:
        reconciliation = "failed"
    elif uncertain:
        reconciliation = "required"
    elif send["reconciled"]:
        reconciliation = "reconciled"
    else:
        reconciliation = "not-required"
    send_ready = send_valid and not uncertain and not dup_violation
    send_violation = send_present and (not send_valid or dup_violation)

    run = packet.get("run")
    run_bound = (
        valid_keys and selected is not None and send_ready
        and isinstance(run, dict) and set(run) == DIRECT_RUN_FIELDS
        and run["transport"] == "direct-cli"
        and _hex(run["run_id"], 16) and _hex(run["environment"], 16)
        and _hex(run["account"], 16) and run["account"] == packet.get("account")
        and _hex(run["head"], 40) and run["head"] == packet.get("head")
        and run["platform"] == "cursor-cloud" and run["personal"] is True
        and type(run["completed"]) is bool
        and type(run["count"]) is int and run["count"] == 1
        and _fresh(run["started_at"], now)
        and packet["snapshot"]["observed_at"] <= run["started_at"]
    )
    hosted_ok = run_bound and run["completed"] is True and "stop" not in packet

    def matched(section: str, fields: set[str]) -> bool:
        receipt = packet.get(section)
        return (hosted_ok and isinstance(receipt, dict)
                and set(receipt) == BINDING | {"transport", "recorded_at"} | fields
                and receipt["transport"] == "direct-cli"
                and all(receipt[k] == run[k] for k in BINDING)
                and _fresh(receipt["recorded_at"], now) and receipt["recorded_at"] >= run["started_at"])

    serving = matched("serving", {"environment", "source", "complete", "models"})
    billing = matched("billing", {"final", "category", "paid_credit_debit", "new_charges"})
    control = matched("browser", {"environment", "platform", "archive_sha256"})

    stop = packet.get("stop")
    stop_ok = (
        run_bound and packet["cli"]["remote_stop_attended"] is True and run["completed"] is False
        and isinstance(stop, dict) and set(stop) == STOP_FIELDS
        and stop["transport"] == "direct-cli"
        and all(stop[k] == run[k] for k in BINDING)
        and _fresh(stop["recorded_at"], now) and stop["recorded_at"] >= run["started_at"]
        and stop["attended"] is True and type(stop["ack"]) is bool
        and stop["remote_terminal_confirmed"] is True and type(stop["local_exit"]) is int
    )

    def status(section: str, ok: bool) -> str:
        if section not in packet:
            return "unverified"
        return "verified" if ok else "failed"

    checks = {
        "hosted": "failed" if send_violation else status("run", hosted_ok),
        "served_model": status("serving", serving and selected is not None
                               and send["requested_model"] == selected
                               and _served(run, packet["serving"], selected, now)),
        "billing": status("billing", billing and _included(packet["billing"])),
        "browser": status("browser", control and _retained(run, packet["browser"], packet.get("retained"), "direct-cli")),
    }
    remote_stop = status("stop", stop_ok)
    complete = valid_keys and all(result == "verified" for result in checks.values())

    if valid_keys and selected is not None and not (POST_PREFLIGHT & packet.keys()):
        phase = "preflight"
    elif valid_keys and selected is not None and uncertain:
        phase = "uncertain-acceptance"
    elif complete:
        phase = "hosted-completion"
    elif stop_ok:
        phase = "confirmed-remote-stop"
    else:
        phase = "blocked"

    return {
        "transport": "direct-cli", "phase": phase, "reconciliation": reconciliation,
        "remote_stop": remote_stop, "selection": selection.category, **checks,
        "pilot": "verified" if complete else "blocked", "defect_detection": "unscored",
        "automatic_cutover": "blocked", "production": _blockers(packet),
    }


def audit(packet: dict, now: int) -> dict:
    transport = _transport(packet)
    if transport == "direct-cli":
        return _audit_direct(packet, now)
    automation = transport == "automation" and not (set(packet) - AUDIT)
    selection = select(packet, now) if automation else Selection("invalid-input")
    run = packet.get("run")
    hosted = (automation and isinstance(run, dict) and set(run) == RUN_FIELDS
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
    complete = automation and all(result == "verified" for result in checks.values())
    return {
        "transport": transport or "invalid", "selection": selection.category, **checks,
        "pilot": "verified" if complete else "blocked", "defect_detection": "unscored",
        "automatic_cutover": "blocked", "production": _blockers(packet),
    }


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
        output = {"selection": selection.category}
        if selection.transport == "direct-cli":
            output.update({"transport": "direct-cli", "phase": "preflight"})
        print(json.dumps(output, sort_keys=True))
        return 0 if selection.model is not None else 2
    if isinstance(packet, dict) and sys.argv[1:] == ["audit"]:
        report = audit(packet, int(time.time()))
        print(json.dumps(report, sort_keys=True))
        return 0 if report["pilot"] == "verified" else 2
    print('{"error":"invalid-input"}')
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
