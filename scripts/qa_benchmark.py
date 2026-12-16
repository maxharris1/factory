from __future__ import annotations

import argparse
import json
import math
import os
import re
import subprocess
import sys
import tempfile
import time
import xml.etree.ElementTree as ET
from collections import Counter
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING

ROOT = Path(__file__).resolve().parents[1]
if __name__ == "__main__":
    sys.dont_write_bytecode = True
    sys.path.insert(0, str(ROOT))

if TYPE_CHECKING:
    from scripts import qa_provider_trial as trial

FIXTURES = ROOT / "tests/fixtures/qa_provider_trial"
BLIND_CONTROLS = {
    f"blind-{surface}": f"test_challenge_pairs_share_brief_and_exercise_each_surface[{surface}]"
    for surface in ("report-window", "repository-inbox", "ticket-tree")
} | {
    f"blind-set-{width}": f"test_challenge_blind_controls[{width}]" for width in (390, 1365)
}
REPLAY_CONTROLS = {
    "replay-pass": "test_note_replay[pass-verified-parity-interaction-overflow0]",
    "replay-truncated": "test_note_replay[truncated-product-defect-parity-overflow1]",
    "replay-overflow": "test_note_replay[overflow-product-defect-parity-interaction-overflow2]",
    "replay-setup-outage": "test_setup_outage",
}
PYTEST_CONTROLS = {
    "tests.test_qa_provider_trial": BLIND_CONTROLS,
    "tests.test_qa_outcome_replay": REPLAY_CONTROLS,
}
REQUIRED_CONTROLS = ("synthetic-trial", *BLIND_CONTROLS, *REPLAY_CONTROLS)
PASS_COUNTS = dict(
    synthetic_arms=6, stopped_synthetic_arms=6, comparable_pairs=2, agreed_pairs=2,
    disagreed_pairs=0, setup_exclusions=2, provider_launches=0, github_comments=0,
    blind_control_checks=len(BLIND_CONTROLS), outcome_replay_checks=len(REPLAY_CONTROLS),
    controls_required=len(REQUIRED_CONTROLS), controls_passed=len(REQUIRED_CONTROLS),
    controls_failed=0, controls_skipped=0, controls_missing=0,
)
DIGEST_PATTERN = re.compile(r"[0-9a-f]{16}(:[0-9a-f]{16}){3}")


def parse_utc(value: object) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
        return dt.astimezone(timezone.utc) if dt.tzinfo is not None else None
    except (ValueError, OverflowError):
        return None


def format_revision(sha: str) -> str:
    if not re.fullmatch("[0-9a-f]{40}", sha):
        raise ValueError("invalid revision")
    return bytes.fromhex(sha).hex(":", 4)


def is_passing_report(report: dict, revision: object) -> bool:
    started = parse_utc(report.get("started_at_utc"))
    finished = parse_utc(report.get("finished_at_utc"))
    digest = report.get("manifest_digest")
    counts = report.get("counts")
    elapsed = report.get("elapsed_seconds")
    return (
        type(report.get("schema_version")) is int and report["schema_version"] == 1
        and report.get("source") == "offline-control-suite" and report.get("status") == "passed"
        and isinstance(revision, str) and re.fullmatch(r"[0-9a-f]{8}(:[0-9a-f]{8}){4}", revision) is not None
        and report.get("revision") == revision
        and report.get("digest_valid") is True
        and isinstance(digest, str) and DIGEST_PATTERN.fullmatch(digest) is not None
        and report.get("routing_verdict") == "inconclusive" and report.get("gate_effect") == "none"
        and "routing_favors" in report and report["routing_favors"] is None
        and report.get("failure_reasons") == []
        and report.get("controls") == dict.fromkeys(REQUIRED_CONTROLS, "passed")
        and counts == PASS_COUNTS and all(type(value) is int for value in counts.values())
        and started is not None and finished is not None and started <= finished
        and type(elapsed) in (int, float) and 0 <= elapsed < math.inf
        and report.get("exit_code", 0) == 0
    )


def _revision(root: Path, env: dict[str, str]) -> str:
    sha = subprocess.check_output(
        ["git", "rev-parse", "--verify", "HEAD"], cwd=root, env=env, stderr=subprocess.DEVNULL, text=True,
    ).strip()
    return format_revision(sha)


def _valid_score(score: trial.ProviderScore) -> bool:
    return (
        score.detection == "1/1" and score.unsupported_findings == "0/1"
        and score.first_return == "2/3" and score.evidence_valid == "2/2"
        and score.reproducible_evidence == "2/3"
        and score.audit_gaps == score.refused_evidence == score.launch_failures == 0
        and score.confusion.get("setup-failure") == {"setup-failure": 1}
    )


def _check_trial(manifest: trial.TrialManifest, ledger: trial.TrialLedger, report: dict) -> bool:
    from scripts import qa_provider_trial as trial

    records = ledger.arm_records
    expected = {
        (case.case_id, arm.provider): (case.expected_result or "BLOCKED", case.expected_cause)
        for case in manifest.cases for arm in manifest.arms
    }
    observed = {(r.case_id, r.provider): (r.decision, r.attribution_cause) for r in records}
    counts = report["counts"]
    if type(ledger.github_comments) is not int:
        return False
    counts.update(
        synthetic_arms=len(records), stopped_synthetic_arms=sum(r.stopped is True for r in records),
        github_comments=ledger.github_comments,
    )
    if ledger.gate_effect != "none":
        return False
    report["gate_effect"] = ledger.gate_effect
    if (
        ledger.manifest_digest != report["manifest_digest"]
        or ledger.github_comments != 0 or counts["stopped_synthetic_arms"] != 6
        or len(records) != 6 or observed != expected
    ):
        return False
    return _check_evaluation(manifest, trial.evaluate(manifest, ledger), report)


def _check_evaluation(manifest: trial.TrialManifest, result: trial.TrialEvaluation, report: dict) -> bool:
    pairs = dict(
        comparable_pairs=result.comparable_pairs, agreed_pairs=result.agreed_pairs,
        disagreed_pairs=result.disagreed_pairs, setup_exclusions=result.excluded["incomplete-result"],
    )
    if not all(type(value) is int and value >= 0 for value in pairs.values()):
        return False
    report["counts"].update(pairs)
    if result.paired.verdict != "inconclusive" or result.paired.favors is not None:
        return False
    report["routing_verdict"] = result.paired.verdict
    return (
        result.manifest_digest == report["manifest_digest"] and result.coverage_runs == 6
        and result.comparable_pairs == result.agreed_pairs == 2 and result.disagreed_pairs == 0
        and pairs["setup_exclusions"] == sum(result.excluded.values()) == 2
        and set(result.providers) == {arm.provider for arm in manifest.arms}
        and all(_valid_score(score) for score in result.providers.values())
    )


def _offline_env(scratch: Path) -> dict[str, str]:
    home = scratch / "home"
    home.mkdir()
    env = {
        "HOME": str(home), "PATH": os.environ.get("PATH", os.defpath), "TMPDIR": str(scratch),
        "PYTHONDONTWRITEBYTECODE": "1", "NO_PROXY": "127.0.0.1,localhost,::1", "no_proxy": "127.0.0.1,localhost,::1",
    }
    if __name__ == "__main__":
        os.environ.clear()
        os.environ.update(env)
        tempfile.tempdir = str(scratch)
    return env


def _junit_outcomes(xml: ET.ElementTree) -> dict:
    outcomes = {}
    for case in xml.iter("testcase"):
        key = case.get("classname"), case.get("name")
        if key in outcomes or case.find("failure") is not None or case.find("error") is not None:
            outcomes[key] = "failed"
        elif case.find("skipped") is not None:
            outcomes[key] = "skipped"
        else:
            outcomes[key] = "passed"
    return outcomes


def _pytest_controls(root: Path, scratch: Path, env: dict[str, str], report: dict) -> None:
    selectors = dict.fromkeys(
        f"{module.replace('.', '/')}.py::{name.partition('[')[0]}"
        for module, cases in PYTEST_CONTROLS.items() for name in cases.values()
    )
    junit = scratch / "junit.xml"
    result = subprocess.run(
        [
            sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "-p", "no:xdist",
            "-p", "no:tests.shm_temp", "--basetemp", scratch / "pytest-tmp", "--junitxml", junit, *selectors,
        ],
        cwd=root, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    xml = ET.parse(junit)
    outcomes = _junit_outcomes(xml)
    controls = report["controls"]
    reasons = report["failure_reasons"]
    for module, cases in PYTEST_CONTROLS.items():
        for control, name in cases.items():
            status = outcomes.get((module, name), "missing")
            controls[control] = status
            if status != "passed":
                reasons.append(f"control-{status}:{control}")
    report["counts"]["blind_control_checks"] = sum(controls[c] == "passed" for c in BLIND_CONTROLS)
    report["counts"]["outcome_replay_checks"] = sum(controls[c] == "passed" for c in REPLAY_CONTROLS)
    suite_failed = any(
        int(suite.get(field, "0")) for suite in xml.iter("testsuite") for field in ("errors", "failures", "skipped")
    )
    if not reasons and (result.returncode or suite_failed):
        reasons.append("pytest-error")


def _run(args: argparse.Namespace, scratch: Path, report: dict) -> None:
    from lib import qa_env_manifest
    from scripts import qa_provider_trial as trial

    state_dirs = qa_env_manifest.production_state_dirs(os.environ, None)
    if qa_env_manifest.overlaps_production_state(scratch, state_dirs):
        report["failure_reasons"].append("unsafe-scratch")
        return
    env = _offline_env(scratch)
    report["revision"] = _revision(args.repo_root, env)
    manifest = trial.build_manifest()
    digest = json.loads(trial.render(manifest))["manifest_digest"]
    if not DIGEST_PATTERN.fullmatch(digest):
        raise ValueError("invalid digest")
    report["manifest_digest"] = digest
    try:
        frozen = args.digest_file.read_text(encoding="ascii").strip()
    except (OSError, UnicodeError):
        report["failure_reasons"].append("manifest-digest-unreadable")
        return
    if digest != frozen:
        report["failure_reasons"].append("manifest-digest-mismatch")
        return

    report["digest_valid"] = True
    controls = report["controls"]
    controls["synthetic-trial"] = "failed"
    ledger = trial.rehearse(manifest, root=scratch / "trial", fixtures_dir=args.fixtures, env=env)
    if _check_trial(manifest, ledger, report):
        controls["synthetic-trial"] = "passed"
        _pytest_controls(args.repo_root, scratch, env, report)
    else:
        report["failure_reasons"].append("control-failed:synthetic-trial")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def run(args: argparse.Namespace) -> dict:
    start = time.monotonic()
    controls = dict.fromkeys(REQUIRED_CONTROLS, "not-run")
    counts = dict.fromkeys(PASS_COUNTS, 0)
    report = {
        "schema_version": 1, "source": "offline-control-suite", "status": "failed",
        "started_at_utc": _now(), "revision": None, "manifest_digest": None, "digest_valid": False,
        "routing_verdict": None, "routing_favors": None, "gate_effect": None,
        "counts": counts, "controls": controls, "failure_reasons": [],
    }
    try:
        with tempfile.TemporaryDirectory(prefix="qa-benchmark-") as scratch:
            _run(args, Path(scratch), report)
    except Exception:
        report["failure_reasons"].append("benchmark-error")
    totals = Counter(controls.values())
    counts["controls_required"] = len(REQUIRED_CONTROLS)
    for status in ("passed", "failed", "skipped", "missing"):
        counts[f"controls_{status}"] = totals[status]
    if not report["failure_reasons"] and totals["passed"] == len(REQUIRED_CONTROLS):
        report["status"] = "passed"
    report["finished_at_utc"] = _now()
    report["elapsed_seconds"] = time.monotonic() - start
    return report


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        super().error("invalid benchmark arguments")


def main(argv: list[str] | None = None) -> int:
    from lib.redact import redact

    parser = _Parser(prog="qa_benchmark.py", description="Check the frozen offline QA trial.")
    parser.add_argument("command", choices=("run",))
    parser.add_argument("--format", choices=("json",), default="json")
    parser.add_argument("--fixtures", type=Path, default=FIXTURES)
    parser.add_argument("--digest-file", type=Path, default=FIXTURES / "manifest.sha256")
    parser.add_argument("--repo-root", type=Path, default=ROOT)
    args = parser.parse_args(argv)
    with redirect_stdout(None), redirect_stderr(None):
        report = run(args)
    text = json.dumps(report, sort_keys=True, separators=(",", ":"), allow_nan=False)
    if redact(text) != text or re.search(r"/|run-\d+-|agent_id|hostname", text):
        parser.exit(2, "unsafe benchmark output\n")
    print(text)
    return 0 if report["status"] == "passed" else 1


if __name__ == "__main__":
    raise SystemExit(main())
