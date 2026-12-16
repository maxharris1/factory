from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from dataclasses import asdict, dataclass
from pathlib import Path

if __name__ == "__main__":
    sys.dont_write_bytecode = True
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from lib import qa_capabilities as caps
from lib.qa_audit import AskedScenario
from lib.qa_provider_eval import (
    GradingRules,
    ImmutableScenarioCase,
    format_criteria_digest,
    grading_rules_hash,
    scenario_bundle_hash,
)
from lib.qa_storage import BUNDLE_CAP, RESULT_CAP
from lib.redact import redact

CAPABILITIES = (caps.APP_SERVICES, caps.FIXTURES, caps.DATASTORE, caps.BROWSER, caps.ARTIFACTS)


@dataclass(frozen=True)
class ArmSpec:
    provider: str
    model: str
    version: str
    parity_gaps: tuple[str, ...]
    environment: str = "factory-qa"
    docker_available: bool = False


@dataclass(frozen=True)
class TrialCase:
    case_id: str
    kind: str
    doctor_status: int
    title_override: str | None
    expected_result: str | None
    expected_cause: str
    judged_by: str = "trial-author"


@dataclass(frozen=True)
class ProofBudget:
    asked: tuple[AskedScenario, ...]
    bundle_bytes: int = BUNDLE_CAP
    result_bytes: int = RESULT_CAP


@dataclass(frozen=True)
class Assignment:
    scenarios: tuple[ImmutableScenarioCase, ...]
    grading_rules: GradingRules
    proof_budget: ProofBudget
    ticket: str = "maxharris1/factory#4"
    revision: str = "4c4e07cbaa70169f233dd513c8e2736850050281"
    base_commit: str = "15db547c70c4a244ef8c8dcfedb46e739150732c"
    boot: str = (
        "python3 -m pip install -q --require-hashes --target $QA_LANE_DIR/pkgs -r requirements.lock"
        " && PYTHONPATH=$QA_LANE_DIR/pkgs python3 deploy/qa-dashboard-lane.py"
    )
    origin_host: str = "127.0.0.1"
    origin_port: int = 8787
    doctor: tuple[str, ...] = ("curl -fsS -o /dev/null $ORIGIN/status.json",)
    data_reset: tuple[str, ...] = (
        "python3 scripts/qa_dashboard_reset.py seed --root $ROOT --lane $LANE --run-id $RUN_ID",
        "python3 scripts/qa_dashboard_reset.py reset --root $ROOT --lane $LANE --run-id $RUN_ID",
    )
    browser: str = "Chromium, fresh context, 1440x900, record console and network events"
    tool_capabilities: tuple[str, ...] = CAPABILITIES
    timeout_seconds: int = 1800


@dataclass(frozen=True)
class TrialManifest:
    assignment: Assignment
    cases: tuple[TrialCase, ...]
    arms: tuple[ArmSpec, ...]
    schema_version: int = 1
    source: str = "synthetic"

    def blinded_case_payload(self) -> dict:
        work = self.assignment
        payload = asdict(work)
        for key in ("revision", "base_commit"):
            if not re.fullmatch("[0-9a-f]{40}", payload[key]):
                raise ValueError("unsafe trial revision")
            payload[key] = bytes.fromhex(payload[key]).hex(":", 4)
        payload["case_bundle_hash"] = format_criteria_digest(scenario_bundle_hash(work.scenarios))
        payload["grading_rules_hash"] = format_criteria_digest(grading_rules_hash(work.grading_rules))
        _checked_json(payload)
        return payload


def build_manifest() -> TrialManifest:
    asked = AskedScenario("ticket-band", "after-screenshot.png", "pass-test-output.txt")
    scenario = ImmutableScenarioCase(
        id=asked.id,
        criterion="Ticket #4 shows its own title in the dashboard ticket band.",
        steps="Open /ticket.html#t=maxharris1%2Ffactory%234 and read .tb-id and .tb-title in section.tb-band.",
        passes="The band reads factory#4 and Show the live run on the ticket page.",
        saves=(asked.after, asked.pass_output, "browser-events.json"),
    )
    gaps = tuple(f"{name} {caps.UNVERIFIED}" for name in CAPABILITIES)
    return TrialManifest(
        assignment=Assignment((scenario,), GradingRules("targeted", regression=(asked.id,)), ProofBudget((asked,))),
        cases=(
            TrialCase("01", "clean", 200, None, "PASS", "verified"),
            TrialCase("02", "seeded-defect", 200, "Publish QA evidence for each lane", "FAIL", "product-defect"),
            TrialCase("03", "unavailable-env", 503, None, None, "setup-failure"),
        ),
        arms=(
            ArmSpec("claude-cloud", "claude-fixture", "1.0", gaps),
            ArmSpec("cursor-cloud", "cursor-fixture", "1.0", gaps),
        ),
    )


def _checked_json(payload: dict) -> str:
    text = json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False)
    if redact(text) != text or re.search(r"/(?:Users|home|root)/|~/", text):
        raise ValueError("unsafe trial manifest")
    return text


def render(manifest: TrialManifest) -> str:
    allowed = {f"{name} {status}" for name in CAPABILITIES for status in (caps.UNAVAILABLE, caps.UNVERIFIED)}
    for arm in manifest.arms:
        for label in (arm.provider, arm.environment, arm.model, arm.version):
            if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,63}", label):
                raise ValueError("unsafe arm metadata")
        if not set(arm.parity_gaps) <= allowed:
            raise ValueError("unsafe parity gap")
    payload = asdict(manifest)
    payload["assignment"] = manifest.blinded_case_payload()
    digest = hashlib.sha256(_checked_json(payload).encode()).hexdigest()
    payload["manifest_digest"] = format_criteria_digest(digest)
    return _checked_json(payload)


class _TrialParser(argparse.ArgumentParser):
    def error(self, message):
        super().error("invalid trial arguments")


def main(argv: list[str] | None = None) -> int:
    parser = _TrialParser(prog="qa_provider_trial.py", description="Freeze an offline dashboard QA comparison.")
    commands = parser.add_subparsers(dest="command", required=True)
    manifest = commands.add_parser("manifest")
    manifest.add_argument("--format", choices=("json",), default="json")
    parser.parse_args(argv)
    try:
        print(render(build_manifest()))
    except ValueError:
        parser.exit(2, "unsafe trial manifest\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
