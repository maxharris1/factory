import hashlib
import json
import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Literal, get_args

from lib.factory_md import QaConfig, QaLane, validate_qa_lane_profiles, validate_qa_prerequisites
from lib.journeys import ID, FeatureJourney, FeatureMap, Journey, QaCheck, QaPlan

ReasonCode = Literal[
    "variant_selected",
    "no_variants",
    "invalid_policy",
    "exploratory_run",
    "untrusted_binding",
    "missing_binding",
    "empty_selection",
    "unbound_check",
    "new_journey",
    "unknown_journey",
    "journey_not_covered",
    "mixed_requirements",
]
REASON_CODES: tuple[ReasonCode, ...] = get_args(ReasonCode)


def _canonical_text(value: object) -> str | None:
    return value if value is None or isinstance(value, str) else f"<{type(value).__name__}>"


def _canonical_lane(lane: QaLane) -> dict[str, object]:
    prereqs = lane.prerequisites
    invalid = validate_qa_prerequisites(prereqs)
    doctor = lane.doctor
    return {
        "boot": _canonical_text(lane.boot),
        "base_url": _canonical_text(lane.base_url),
        "doctor": [_canonical_text(cmd) for cmd in doctor] if isinstance(doctor, tuple) else "invalid",
        "recover": _canonical_text(lane.recover),
        "executables": "invalid" if invalid else sorted(prereqs.executables),
        "boot_files": "invalid" if invalid else sorted(prereqs.boot_files),
    }


def _digest(data: dict[str, object]) -> str:
    payload = json.dumps(data, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode()).hexdigest()[:16]


def _policy(qa: QaConfig) -> tuple[str, bool]:
    if not isinstance(qa, QaConfig) or not isinstance(qa.lane, QaLane):
        raise TypeError("QA lane policy requires a QaConfig with a default QaLane")
    valid = not validate_qa_lane_profiles(qa.lane_profiles, qa.lane)
    policy: dict[str, object] = {
        "v": 1,
        "verify": _canonical_text(qa.verify),
        "lane": _canonical_lane(qa.lane),
        "variants": "invalid",
    }
    if valid:
        policy["variants"] = [
            {"id": p.id, "journeys": sorted(p.journeys), "lane": _canonical_lane(p.lane)}
            for p in sorted(qa.lane_profiles, key=lambda p: p.id)
        ]
    digest = _digest(policy)
    return f"qa-lane-policy:v1:{digest}", valid


def policy_identity(qa: QaConfig) -> str:
    return _policy(qa)[0]


@dataclass(frozen=True)
class LaneSelection:
    lane: QaLane = field(repr=False)
    profile_id: str | None = field(repr=False)
    is_default: bool
    reason: ReasonCode
    policy_identity: str

    def audit_record(self) -> dict[str, str | bool]:
        lane = f"qa-lane:v1:{_digest(_canonical_lane(self.lane))}"
        if (
            type(self.reason) is not str
            or self.reason not in REASON_CODES
            or type(self.is_default) is not bool
            or type(self.policy_identity) is not str
            or not re.fullmatch(r"qa-lane-policy:v1:[0-9a-f]{16}", self.policy_identity)
            or not re.fullmatch(r"qa-lane:v1:[0-9a-f]{16}", lane)
        ):
            raise ValueError("Invalid QA lane audit fields")
        return {
            "schema": "qa-lane-audit/v1",
            "reason": self.reason,
            "default": self.is_default,
            "policy": self.policy_identity,
            "lane": lane,
        }


def format_diagnostic(selection: LaneSelection) -> str:
    record = selection.audit_record()
    kind = "default" if record["default"] else "variant"
    return f"qa lane {kind} reason={record['reason']} policy={record['policy']} lane={record['lane']}"


def _journey_ids(rows: object, kind: type[Journey] | type[FeatureJourney]) -> set[str] | None:
    if not isinstance(rows, tuple) or not rows:
        return None
    ids: set[str] = set()
    for row in rows:
        if not isinstance(row, kind) or not isinstance(row.id, str):
            return None
        if not ID.fullmatch(row.id) or row.id in ids:
            return None
        if isinstance(row, Journey) and type(row.new) is not bool:
            return None
        ids.add(row.id)
    return ids


def _check_bindings(checks: object) -> dict[str, tuple[str, ...]] | None:
    if not isinstance(checks, tuple) or not checks:
        return None
    bindings: dict[str, tuple[str, ...]] = {}
    for check in checks:
        if (
            not isinstance(check, QaCheck)
            or not isinstance(check.ac, str)
            or not re.fullmatch(r"ac-[1-9][0-9]*", check.ac)
            or check.ac in bindings
            or not isinstance(check.journeys, tuple)
        ):
            return None
        bindings[check.ac] = check.journeys
    return bindings


def select_qa_lane(
    qa: QaConfig,
    *,
    plan: QaPlan | None,
    feature_map: FeatureMap | None,
    selected_checks: Sequence[str] | None,
    trusted: bool = True,
    exploratory: bool = False,
) -> LaneSelection:
    identity, valid = _policy(qa)

    def default(reason: ReasonCode) -> LaneSelection:
        return LaneSelection(qa.lane, None, True, reason, identity)

    if not valid:
        return default("invalid_policy")
    if not qa.lane_profiles:
        return default("no_variants")
    if exploratory is not False:
        return default("exploratory_run")
    if trusted is not True:
        return default("untrusted_binding")
    if (
        not isinstance(plan, QaPlan)
        or not isinstance(feature_map, FeatureMap)
        or not isinstance(qa.verify, str)
        or not re.fullmatch(r"\S+", qa.verify)
        or plan.verify != qa.verify
        or feature_map.verify != qa.verify
        or not isinstance(plan.base_sha, str)
        or not re.fullmatch(r"[0-9a-f]{40,64}", plan.base_sha)
        or not isinstance(selected_checks, Sequence)
        or isinstance(selected_checks, (str, bytes, bytearray))
    ):
        return default("missing_binding")

    planned = _journey_ids(plan.journeys, Journey)
    existing = _journey_ids(feature_map.journeys, FeatureJourney)
    bindings = _check_bindings(plan.checks)
    if planned is None or existing is None or bindings is None:
        return default("missing_binding")
    selected = tuple(selected_checks)
    if not selected:
        return default("empty_selection")
    if any(not isinstance(ac, str) for ac in selected):
        return default("unbound_check")

    required: set[str] = set()
    for ac in dict.fromkeys(selected):
        journeys = bindings.get(ac)
        if not journeys or any(not isinstance(j, str) or j not in planned for j in journeys):
            return default("unbound_check")
        required.update(journeys)
    if any(j.new and j.id in required for j in plan.journeys):
        return default("new_journey")
    if not required <= existing:
        return default("unknown_journey")

    profile_by_journey = {j: profile for profile in qa.lane_profiles for j in profile.journeys}
    matched = {profile_by_journey.get(j) for j in required}
    if len(matched) > 1:
        return default("mixed_requirements")
    profile = matched.pop()
    if profile is None:
        return default("journey_not_covered")
    return LaneSelection(profile.lane, profile.id, False, "variant_selected", identity)
