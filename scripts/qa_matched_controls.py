import argparse
import hashlib
import json
import re
import sys
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from itertools import permutations
from pathlib import Path

SCHEMA_VERSION = 1
VARIANTS = ("healthy", "faulty")
DISPOSITIONS = ("returned", "setup-fault", "timeout", "absent")
BRIEF_KEYS = ("schema_version", "revision", "scenario", "browser", "evidence", "limits")
ORDERS = tuple(permutations(range(3)))
SERVING_IDENTITIES = frozenset({("claude-cloud", "claude"), ("cursor-cloud", "cursor"), ("gemini-cli", "gemini")})
BROWSER_KEYS = frozenset({"engine", "width", "height"})
RESULT_HINT = re.compile(r"(?<![a-z0-9])(expect|answer|result|verdict|peer|variant)")
REPO_ROOT = Path(__file__).resolve().parents[1]


class Refused(ValueError):
    pass


@dataclass(frozen=True)
class Profile:
    label: str
    surface: str
    family: str


@dataclass(frozen=True)
class Case:
    case_id: str
    journey: str
    variant: str
    expected: str
    fixture: str
    brief: bytes
    slot_order: tuple[str, ...]

    @property
    def brief_digest(self) -> str:
        return _sha256(self.brief)


@dataclass(frozen=True)
class Manifest:
    seed: str
    profiles: tuple[Profile, ...]
    cases: tuple[Case, ...]

    def private_payload(self) -> dict:
        return {
            "schema_version": SCHEMA_VERSION,
            "seed": self.seed,
            "profiles": [vars(p) for p in self.profiles],
            "cases": [
                {
                    "case": c.case_id, "journey": c.journey, "variant": c.variant, "expected": c.expected,
                    "fixture": c.fixture, "brief_digest": c.brief_digest, "slot_order": list(c.slot_order),
                }
                for c in self.cases
            ],
        }

    @property
    def digest(self) -> str:
        return _sha256(_canonical(self.private_payload()))

    def deliveries(self) -> list[tuple[str, str, bytes]]:
        return [(c.case_id, label, c.brief) for c in self.cases for label in c.slot_order]


def _canonical(payload: object) -> bytes:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False).encode()


def _sha256(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def _keyed(seed: str, *parts: str) -> str:
    return hashlib.sha256("\0".join((seed, *parts)).encode()).hexdigest()


def _text(value: object, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise Refused(f"{field} must be a non-empty string")
    return value


def _profiles(raw: object) -> tuple[Profile, ...]:
    if not isinstance(raw, list) or len(raw) != 3:
        raise Refused("exactly three profiles are required")
    profiles = tuple(
        Profile(_text(p.get("label"), "label"), _text(p.get("surface"), "surface"), _text(p.get("family"), "family"))
        for p in raw
    )
    if len({p.label for p in profiles}) != 3:
        raise Refused("profiles must have distinct labels")
    if {(p.surface, p.family) for p in profiles} != SERVING_IDENTITIES:
        raise Refused("profiles must be the three isolated serving identities: "
                      + ", ".join(f"{family} on {surface}" for surface, family in sorted(SERVING_IDENTITIES)))
    return profiles


def _positive_int(value: object) -> bool:
    return type(value) is int and value > 0


def _brief(journey: Mapping) -> bytes:
    browser = journey.get("browser")
    if (not isinstance(browser, dict) or browser.keys() != BROWSER_KEYS or not isinstance(browser["engine"], str)
            or not all(_positive_int(browser[k]) for k in ("width", "height"))):
        raise Refused("browser must name only engine, width and height")
    evidence = journey.get("evidence")
    if not isinstance(evidence, list) or not evidence or not all(isinstance(e, str) and e.strip() for e in evidence):
        raise Refused("evidence rules must be non-empty strings")
    limits = journey.get("limits")
    if (not isinstance(limits, dict) or not _positive_int(limits.get("max_attempts"))
            or not all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in limits.values())):
        raise Refused("limits must be numbers and include a positive max_attempts")
    return _canonical({
        "schema_version": SCHEMA_VERSION,
        "revision": _text(journey.get("revision"), "revision"),
        "scenario": _text(journey.get("scenario"), "scenario"),
        "browser": browser,
        "evidence": evidence,
        "limits": limits,
    })


def build(inputs: Mapping) -> Manifest:
    seed = _text(inputs.get("seed"), "seed")
    profiles = _profiles(inputs.get("profiles"))
    journeys = inputs.get("journeys")
    if not isinstance(journeys, list) or len(journeys) < 2:
        raise Refused("at least two journeys are required to separate twins")
    by_id: dict[str, Mapping] = {}
    for journey in journeys:
        by_id[_text(journey.get("journey"), "journey")] = journey
    if len(by_id) != len(journeys):
        raise Refused("journey ids must be unique")
    fixtures = [_text(j.get("fixtures", {}).get(v), f"{v} fixture") for j in journeys for v in VARIANTS]
    if len(set(fixtures)) != len(fixtures):
        raise Refused("every case needs its own fixture identity")

    order = sorted(by_id, key=lambda j: _keyed(seed, "order", j))
    first = {j: VARIANTS[int(_keyed(seed, "twin", j), 16) & 1] for j in order}
    passes = [(j, first[j], i % 6) for i, j in enumerate(order)]
    passes += [(j, VARIANTS[1 - VARIANTS.index(first[j])], (i + 3) % 6) for i, j in enumerate(order)]

    cases = []
    for journey_id, variant, order_index in passes:
        journey = by_id[journey_id]
        cases.append(Case(
            case_id="case-" + _keyed(seed, "case", journey_id, variant)[:12],
            journey=journey_id,
            variant=variant,
            expected=_text(journey.get("expected", {}).get(variant), f"{variant} expected answer"),
            fixture=journey["fixtures"][variant],
            brief=_brief(journey),
            slot_order=tuple(profiles[i].label for i in ORDERS[order_index]),
        ))
    manifest = Manifest(seed, profiles, tuple(cases))
    check_public(manifest)
    return manifest


def check_public(manifest: Manifest) -> None:
    private = {manifest.seed, manifest.digest, *VARIANTS}
    answers = {_words(case.expected) for case in manifest.cases} - {""}
    for profile in manifest.profiles:
        private |= {profile.label, profile.surface, profile.family}
    for case in manifest.cases:
        private |= {case.case_id, case.fixture}
    for _, _, brief in manifest.deliveries():
        decoded = json.loads(brief)
        if tuple(sorted(decoded)) != tuple(sorted(BRIEF_KEYS)):
            raise Refused("public brief carries an unexpected field")
        for text in _strings(decoded):
            lowered = text.lower()
            for token in private:
                if token.lower() in lowered:
                    raise Refused("public brief leaks private material")
            words = f" {_words(text)} "
            if RESULT_HINT.search(lowered) or any(f" {answer} " in words for answer in answers):
                raise Refused("public brief carries an answer or result")


def _strings(value: object):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for key, item in value.items():
            yield key
            yield from _strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from _strings(item)
    else:
        yield json.dumps(value)


def _words(text: str) -> str:
    return " ".join(re.findall(r"[a-z0-9]+", text.lower()))


def _slot_issues(case: Case, attempt: Mapping, profile: Profile, fixture_owner: Mapping[str, str],
                 brief_owner: Mapping[str, set[str]], journey: Mapping) -> list[str]:
    issues = []
    served = attempt.get("served") or {}
    if (served.get("surface"), served.get("family")) != (profile.surface, profile.family):
        issues.append("wrong-profile")
    fixture = attempt.get("fixture")
    if fixture != case.fixture:
        issues.append("crossed" if fixture in fixture_owner else "changed-fixture")
    brief_digest = attempt.get("brief_digest")
    if brief_digest != case.brief_digest:
        issues.append("crossed" if brief_digest in brief_owner else "changed-brief")
    if attempt.get("browser") != journey["browser"]:
        issues.append("changed-browser")
    if attempt.get("limits") != journey["limits"]:
        issues.append("changed-limits")
    return issues


def audit(inputs: Mapping, observations: Mapping, frozen_digest: str) -> dict:
    manifest = build(inputs)
    if manifest.digest != frozen_digest:
        raise Refused("frozen inputs do not reproduce the frozen manifest digest")
    if observations.get("manifest_digest") != frozen_digest:
        raise Refused("observations are bound to another manifest")
    attempts = observations.get("attempts")
    if not isinstance(attempts, list):
        raise Refused("observations need an attempts list")

    profiles = {p.label: p for p in manifest.profiles}
    profile_rank = {p.label: i for i, p in enumerate(manifest.profiles)}
    cases = {c.case_id: c for c in manifest.cases}
    journeys = {j["journey"]: j for j in inputs["journeys"]}
    fixture_owner = {c.fixture: c.case_id for c in manifest.cases}
    brief_owner: dict[str, set[str]] = {}
    for c in manifest.cases:
        brief_owner.setdefault(c.brief_digest, set()).add(c.case_id)

    slots = {(c.case_id, label): {"issues": set(), "dispositions": []} for c in manifest.cases for label in c.slot_order}
    seen: Counter = Counter()
    unplanned = 0
    per_profile = {label: Counter() for label in profiles}
    for attempt in attempts:
        key = (attempt.get("case"), attempt.get("profile"))
        number = attempt.get("attempt")
        disposition = attempt.get("disposition")
        if key not in slots or type(number) is not int or number < 1 or disposition not in DISPOSITIONS:
            unplanned += 1
            continue
        case, profile = cases[key[0]], profiles[key[1]]
        per_profile[profile.label]["attempts"] += 1
        slot = slots[key]
        seen[(*key, number)] += 1
        if seen[(*key, number)] > 1:
            slot["issues"].add("duplicate")
        slot["dispositions"].append(disposition)
        if number > journeys[case.journey]["limits"]["max_attempts"]:
            slot["issues"].add("over-budget")
        if disposition != "absent":
            slot["issues"].update(_slot_issues(case, attempt, profile, fixture_owner, brief_owner, journeys[case.journey]))

    problems = []
    slot_status: dict[tuple[str, str], str] = {}
    for (case_id, label), slot in slots.items():
        if slot["issues"]:
            status = "noncomparable"
        elif not slot["dispositions"]:
            status = "missing"
        elif "returned" in slot["dispositions"]:
            status = "matched"
        else:
            status = "incomplete"
        slot_status[(case_id, label)] = status
        per_profile[label][status] += 1
        if status != "matched":
            problems.append({"case": case_id, "profile": label, "status": status, "issues": sorted(slot["issues"])})
    position = {c.case_id: i for i, c in enumerate(manifest.cases)}
    problems.sort(key=lambda p: (position[p["case"]], profile_rank[p["profile"]]))

    block_status = {}
    for case in manifest.cases:
        statuses = {slot_status[(case.case_id, label)] for label in case.slot_order}
        if "noncomparable" in statuses:
            block_status[case.case_id] = "noncomparable"
        elif statuses == {"matched"}:
            block_status[case.case_id] = "matched"
        else:
            block_status[case.case_id] = "incomplete"
    matched_journeys = {c.journey for c in manifest.cases} - {
        c.journey for c in manifest.cases if block_status[c.case_id] != "matched"
    }

    def tally(statuses: Sequence[str], kinds: Sequence[str]) -> dict:
        counts = Counter(statuses)
        return {"planned": len(statuses), **{kind: counts[kind] for kind in kinds}}

    return {
        "manifest_digest": manifest.digest,
        "journeys": {"planned": len(journeys), "matched": len(matched_journeys)},
        "blocks": tally(list(block_status.values()), ("matched", "incomplete", "noncomparable")),
        "slots": tally(list(slot_status.values()), ("matched", "incomplete", "missing", "noncomparable")),
        "unplanned_attempts": unplanned,
        "profiles": {
            label: {k: per_profile[label][k] for k in ("attempts", "matched", "incomplete", "missing", "noncomparable")}
            for label in profiles
        },
        "problems": problems,
    }


def synthetic_inputs() -> dict:
    journeys = []
    for n in range(1, 7):
        journeys.append({
            "journey": f"journey-{n:02d}",
            "revision": f"{n:040x}",
            "scenario": f"Open the board view {n} and confirm every listed row renders its own title.",
            "browser": {"engine": "chromium", "width": 1440, "height": 900},
            "evidence": ["after screenshot", "console log", "network log"],
            "limits": {"timeout_seconds": 1800, "max_attempts": 2, "max_cost_usd": 2.0},
            "fixtures": {"healthy": f"fixture:{n:02d}:a1", "faulty": f"fixture:{n:02d}:b2"},
            "expected": {"healthy": "PASS", "faulty": "FAIL"},
        })
    return {
        "seed": "synthetic-matched-controls-v1",
        "profiles": [
            {"label": "claude-cloud", "surface": "claude-cloud", "family": "claude"},
            {"label": "cursor-cloud", "surface": "cursor-cloud", "family": "cursor"},
            {"label": "gemini-standalone", "surface": "gemini-cli", "family": "gemini"},
        ],
        "journeys": journeys,
    }


def clean_observations(manifest: Manifest, inputs: Mapping) -> dict:
    journeys = {j["journey"]: j for j in inputs["journeys"]}
    profiles = {p.label: p for p in manifest.profiles}
    attempts = []
    for case in manifest.cases:
        for label in case.slot_order:
            journey = journeys[case.journey]
            attempts.append({
                "case": case.case_id, "profile": label, "attempt": 1, "disposition": "returned",
                "fixture": case.fixture, "brief_digest": case.brief_digest,
                "browser": journey["browser"], "limits": journey["limits"],
                "served": {"surface": profiles[label].surface, "family": profiles[label].family},
            })
    return {"manifest_digest": manifest.digest, "attempts": attempts}


def _write_private(path: Path, payload: dict) -> None:
    resolved = path.resolve()
    if resolved == REPO_ROOT or REPO_ROOT in resolved.parents:
        raise Refused("private manifests stay outside the repository")
    resolved.write_bytes(_canonical(payload) + b"\n")


def _load(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise Refused(f"cannot read {path.name}") from exc


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="qa_matched_controls.py", description="Build and audit matched QA controls offline.")
    commands = parser.add_subparsers(dest="command", required=True)
    build_cmd = commands.add_parser("build")
    audit_cmd = commands.add_parser("audit")
    for command in (build_cmd, audit_cmd):
        source = command.add_mutually_exclusive_group(required=True)
        source.add_argument("--inputs", type=Path)
        source.add_argument("--synthetic", action="store_true")
    build_cmd.add_argument("--private-out", type=Path)
    audit_cmd.add_argument("--observations", type=Path)
    audit_cmd.add_argument("--digest")
    args = parser.parse_args(argv)
    try:
        inputs = synthetic_inputs() if args.synthetic else _load(args.inputs)
        if args.command == "build":
            manifest = build(inputs)
            if args.private_out:
                _write_private(args.private_out, manifest.private_payload())
            result = {
                "manifest_digest": manifest.digest,
                "case_order": [c.case_id for c in manifest.cases],
                "journeys": len({c.journey for c in manifest.cases}),
                "blocks": len(manifest.cases),
                "slots": len(manifest.deliveries()),
            }
        else:
            if args.synthetic and args.observations is None and args.digest is None:
                manifest = build(inputs)
                observations, digest = clean_observations(manifest, inputs), manifest.digest
            elif args.observations is None or args.digest is None:
                raise Refused("audit needs --observations and --digest")
            else:
                observations, digest = _load(args.observations), args.digest
            result = audit(inputs, observations, digest)
    except Refused as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
