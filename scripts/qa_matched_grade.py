import argparse
import json
import math
import os
import re
import secrets
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass
from pathlib import Path

if __package__:
    from . import qa_matched_controls as controls
else:
    import qa_matched_controls as controls


RUBRIC = (
    "v1. Compare each source and displayed title pair. A null finding claims all pairs agree. "
    "An index cites the differing pair, counting from zero. Reject inadequate evidence."
)
TITLES = ("oak", "elm", "ash")


def digest(value: object) -> str:
    return controls._sha256(controls._canonical(value))


@dataclass
class Slot:
    case: controls.Case
    profile: str
    attempts: list[dict]
    issues: list[str]
    packet_id: str | None = None
    supportable: bool = False

    @property
    def first(self) -> dict:
        if self.attempts and self.attempts[0]["attempt"] == 1:
            return self.attempts[0]
        return {}


def _packet(slot: Slot, rules: int, token: str | None) -> dict | None:
    first = slot.first
    proof = first.get("proof")
    if slot.issues or first.get("disposition") != "returned" or not proof or not first.get("result"):
        return None
    if not isinstance(proof, list) or any(
        not isinstance(pair, list) or len(pair) != 2 or any(title not in TITLES for title in pair)
        for pair in proof
    ):
        raise ValueError("proof requires neutral title pairs")
    finding = first.get("finding")
    if first["result"] == "FAIL":
        if type(finding) is not int or not 0 <= finding < rules:
            raise ValueError("finding must cite a rule")
    elif first["result"] != "PASS" or finding is not None:
        raise ValueError("invalid assessment")
    if len(proof) != rules:
        return None
    slot.packet_id = token
    differences = [i for i, (source, shown) in enumerate(proof) if source != shown]
    slot.supportable = not differences if finding is None else finding in differences
    return {"packet_id": token, "rubric": RUBRIC, "proof": proof, "finding": finding}


def _prepare(study, frozen_digest, tokens=None):
    inputs, observations, rubric = study["inputs"], study["observations"], study["rubric"]
    audit = controls.audit(inputs, observations, frozen_digest)
    if audit["unplanned_attempts"]:
        raise ValueError("unplanned attempts")
    manifest = controls.build(inputs)
    identities = {name for p in manifest.profiles for name in (p.label, p.family, p.surface)}
    attempts = defaultdict(list)
    for attempt in observations["attempts"]:
        attempts[attempt["case"], attempt["profile"]].append(attempt)
        served = attempt.get("served") or {}
        identities.update(served[k] for k in ("surface", "family") if served.get(k))
    problems = {(p["case"], p["profile"]): p["issues"] for p in audit["problems"]}
    ledger = {"manifest_digest": frozen_digest, "source_digest": digest(study),
              "identities": sorted(identities), "entries": {}}
    slots, packets = [], []
    for case in manifest.cases:
        if case.expected not in ("PASS", "FAIL"):
            raise ValueError("the title rubric only supports binary answers")
        rules = len(json.loads(case.brief)["evidence"])
        spec = rubric[case.journey]
        if not isinstance(spec["family"], str) or not spec["family"].strip():
            raise ValueError("journey family required")
        seed = spec["seeded_finding"]
        if type(seed) is not int or not 0 <= seed < rules:
            raise ValueError("invalid seeded finding")
        for label in case.slot_order:
            key = case.case_id, label
            rows = sorted(attempts[key], key=lambda a: a["attempt"])
            slot = Slot(case, label, rows, problems.get(key, []))
            slots.append(slot)
            token = tokens.get(key) if tokens is not None else secrets.token_hex(16)
            packet = _packet(slot, rules, token)
            if packet is None:
                continue
            if not token or token in ledger["entries"]:
                raise ValueError("invalid packet id")
            visible = json.dumps(packet | {"packet_id": ""}).casefold()
            if any(name.strip().casefold() in visible for name in identities):
                raise ValueError("packet reveals identity")
            packets.append(packet)
            ledger["entries"][token] = {
                "case": case.case_id, "profile": label, "packet_digest": digest(packet),
                "supportable": slot.supportable,
            }
    return ledger, packets, slots


def export(study: dict, frozen_digest: str) -> tuple[dict, list[dict]]:
    ledger, packets, _ = _prepare(study, frozen_digest)
    secrets.SystemRandom().shuffle(packets)
    return ledger, packets


def lock(ledger: dict, ledger_digest: str, judgments: list[dict]) -> dict:
    if digest(ledger) != ledger_digest or not isinstance(judgments, list):
        raise ValueError("invalid ledger or judgments")
    _validate(ledger, judgments)
    return {"ledger": ledger, "judgments": judgments}


def _validate(ledger, judgments):
    seen = set()
    for ruling in judgments:
        if set(ruling) != {"packet_id", "packet_digest", "judge", "supported"} or type(ruling["supported"]) is not bool:
            raise ValueError("invalid judgment")
        token = ruling["packet_id"]
        entry = ledger["entries"].get(token)
        if not entry or token in seen or entry["packet_digest"] != ruling["packet_digest"]:
            raise ValueError("duplicate or mismatched judgment")
        seen.add(token)
        judge = ruling["judge"]
        if not isinstance(judge, str) or not re.fullmatch(r"[a-zA-Z0-9._-]+", judge.strip()) or any(
            identity.casefold().strip() in judge.casefold() for identity in ledger["identities"]
        ):
            raise ValueError("independent judge required")
        if ruling["supported"] and not entry["supportable"]:
            raise ValueError("unsupported finding")


def report(study: dict, locked: dict, locked_digest: str) -> dict:
    if digest(locked) != locked_digest:
        raise ValueError("judgment lock changed")
    ledger = locked["ledger"]
    tokens = {(e["case"], e["profile"]): token for token, e in ledger["entries"].items()}
    rebuilt, _, slots = _prepare(study, ledger["manifest_digest"], tokens)
    if digest(rebuilt) != digest(ledger):
        raise ValueError("retained inputs or packets changed")
    _validate(rebuilt, locked["judgments"])
    rulings = {j["packet_id"]: j["supported"] for j in locked["judgments"]}
    return _score(study, slots, rulings) | {
        "locked_digest": locked_digest, "manifest_digest": ledger["manifest_digest"],
    }


def _total(values):
    amounts = list(values)
    if any(type(v) not in (int, float) or not math.isfinite(v) or v < 0 for v in amounts if v is not None):
        raise ValueError("invalid time or cost")
    return None if None in amounts else math.fsum(amounts)


def _disposition(slot: Slot) -> str:
    state = slot.first.get("disposition")
    if state is None:
        return "missing-observation"
    if state == "absent":
        return "no-run"
    if state != "returned":
        return state
    if "wrong-profile" in slot.issues:
        return "wrong-profile"
    if slot.issues:
        return "noncomparable"
    return "returned" if slot.packet_id else "missing-observation"


def _row(slot: Slot, spec: dict, ruling: bool | None) -> dict:
    seeded = slot.case.variant == "faulty"
    if slot.case.expected != ("FAIL" if seeded else "PASS"):
        raise ValueError("title rubric requires PASS and FAIL twins")
    first = slot.first
    returned = first.get("disposition") == "returned"
    matches = returned and first.get("result") == slot.case.expected
    audited = first.get("evidence_ok", True) is True
    valid = matches and slot.supportable and audited
    if seeded:
        valid = valid and first.get("finding") == spec["seeded_finding"]
    repeats = [a for a in slot.attempts if a["attempt"] > 1]
    numbers = {a["attempt"] for a in slot.attempts}
    gap = not numbers or max(numbers) != len(numbers)

    def measure(key, attempts):
        return _total(a.get(key, 0 if a["disposition"] == "absent" else None) for a in attempts)

    spend = measure("cost_usd", slot.attempts)
    seconds = measure("seconds", slot.attempts)
    alarm = not seeded and slot.packet_id is not None and first["result"] == "FAIL"
    return {
        "case": slot.case.case_id, "profile": slot.profile, "family": spec["family"],
        "disposition": _disposition(slot), "issues": slot.issues,
        "attempts": [a["disposition"] for a in slot.attempts], "retries": len(repeats),
        "cost_usd": None if gap else spend, "seconds": None if gap else seconds,
        "retry_cost_usd": measure("cost_usd", repeats),
        "first_return": returned, "seeded": seeded, "answer_matches": matches,
        "pending": slot.packet_id is not None and ruling is None,
        "supported": ruling and audited,
        "verified": valid and ruling is True, "possible": valid and ruling is not False,
        "false_alarm": alarm and ruling is not None, "possible_false_alarm": alarm,
    }


def _arm(rows):
    confirmed = sum(row["verified"] for row in rows)
    cost = _total(row["cost_usd"] for row in rows)
    seconds = _total(row["seconds"] for row in rows)
    seeded = sum(row["seeded"] for row in rows)
    return {
        "dispositions": dict(Counter(row["disposition"] for row in rows)),
        "first_return": sum(row["first_return"] for row in rows),
        "answer_matches": sum(row["answer_matches"] for row in rows),
        "supported": sum(row["supported"] is True for row in rows),
        "pending": sum(row["pending"] for row in rows),
        "verified_yield": {"assigned": len(rows), "confirmed": confirmed,
                           "possible": sum(row["possible"] for row in rows)},
        "seeded": seeded, "clean": len(rows) - seeded,
        "missed_seeded_defects": sum(row["seeded"] and not row["verified"] for row in rows),
        "minimum_missed_seeded_defects": sum(row["seeded"] and not row["possible"] for row in rows),
        "clean_false_alarms": sum(row["false_alarm"] for row in rows),
        "possible_clean_false_alarms": sum(row["possible_false_alarm"] for row in rows),
        "seconds": seconds, "seconds_per_verified": seconds / confirmed if confirmed and seconds is not None else None,
        "cost_usd": cost, "cost_per_verified_usd": cost / confirmed if confirmed and cost is not None else None,
        "retries": sum(row["retries"] for row in rows),
        "retry_cost_usd": _total(row["retry_cost_usd"] for row in rows),
    }


def _families(differences):
    means = [sum(values) / len(values) for values in differences.values()]
    wins = sum(m > 0 for m in means)
    losses = sum(m < 0 for m in means)
    n = wins + losses
    tail = sum(math.comb(n, k) for k in range(min(wins, losses) + 1))
    return {
        "n": len(means), "wins": wins, "losses": losses, "ties": len(means) - n,
        "mean_difference": math.fsum(means) / len(means) if means else None,
        "sign_p_two_sided": min(1, 2 * tail / 2**n) if n else None,
    }


def _comparison(blocks, challenger, claude):
    missing = Counter()
    paired = Counter()
    differences = defaultdict(list)
    low = high = 0
    for block in blocks.values():
        left, right = block[challenger], block[claude]
        low += left["verified"] - right["possible"]
        high += left["possible"] - right["verified"]
        excluded = {label for label, row in block.items() if row["disposition"] != "returned"}
        excluded.update(label for label in (challenger, claude) if block[label]["pending"])
        if challenger in excluded:
            missing["both" if claude in excluded else "challenger"] += 1
        elif claude in excluded:
            missing["claude"] += 1
        elif excluded:
            missing["third"] += 1
        else:
            difference = left["verified"] - right["verified"]
            paired[difference] += 1
            differences[left["family"]].append(difference)
    count = paired.total()
    return {
        "planned": len(blocks), "paired": count, "missing": dict(missing),
        "challenger_only": paired[1], "claude_only": paired[-1], "ties": paired[0],
        "paired_difference": (paired[1] - paired[-1]) / count if count else None,
        "assignment_bounds": [low / len(blocks), high / len(blocks)],
        "families": _families(differences),
    }


def _score(study, slots, rulings):
    rows = [_row(s, study["rubric"][s.case.journey], rulings.get(s.packet_id)) for s in slots]
    by_profile = defaultdict(list)
    blocks = defaultdict(dict)
    for row in rows:
        by_profile[row["profile"]].append(row)
        blocks[row["case"]][row["profile"]] = row
    claude = next(p["label"] for p in study["inputs"]["profiles"] if p["family"] == "claude")
    return {
        "slots": rows, "arms": {label: _arm(group) for label, group in by_profile.items()},
        "reference": claude,
        "comparisons": {label: _comparison(blocks, label, claude) for label in by_profile if label != claude},
        "routing_recommendation": None,
    }


def _write(path, value):
    data = controls._canonical(value)
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as handle:
        handle.write(data)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Blind and score private matched QA controls offline.")
    commands = parser.add_subparsers(dest="command", required=True)
    for name, paths in (("export", ["study"]), ("lock", ["ledger", "judgments"]), ("report", ["study", "locked"])):
        command = commands.add_parser(name)
        command.add_argument("--out", type=Path, required=True)
        command.add_argument("--digest", required=True)
        for path in paths:
            command.add_argument("--" + path, type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        out = args.out.resolve()
        if out.is_relative_to(controls.REPO_ROOT):
            raise ValueError("private outputs must stay outside the repository")
        if args.command == "export":
            payload, packets = export(controls._load(args.study), args.digest)
            name = "ledger"
        elif args.command == "lock":
            payload = lock(controls._load(args.ledger), args.digest, controls._load(args.judgments))
            name = "locked"
        else:
            payload = report(controls._load(args.study), controls._load(args.locked), args.digest)
            name = "report"
        out.mkdir(mode=0o700)
        if args.command == "export":
            (out / "packets").mkdir(mode=0o700)
            for packet in packets:
                _write(out / "packets" / (packet["packet_id"] + ".json"), packet)
        _write(out / (name + ".json"), payload)
    except (ValueError, OSError, KeyError, TypeError, AttributeError, OverflowError):
        print("refused: check private inputs, pinned digest and new output directory", file=sys.stderr)
        return 2
    print(digest(payload))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
