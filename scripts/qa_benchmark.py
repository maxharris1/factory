from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from collections import Counter
from contextlib import redirect_stderr, redirect_stdout
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if __name__ == "__main__":
    sys.dont_write_bytecode = True
    sys.path.insert(0, str(ROOT))

from lib import qa_env_manifest
from lib.redact import redact
from scripts import qa_provider_trial as trial

FIXTURES = ROOT / "tests/fixtures/qa_provider_trial"
REQUIRED_CONTROLS = ("synthetic-trial",)


def _revision(root: Path, env: dict[str, str]) -> str:
    sha = subprocess.check_output(
        ["git", "rev-parse", "--verify", "HEAD"], cwd=root, env=env, stderr=subprocess.DEVNULL, text=True,
    ).strip()
    if not re.fullmatch("[0-9a-f]{40}", sha):
        raise ValueError("invalid revision")
    return bytes.fromhex(sha).hex(":", 4)


def _valid_score(score: trial.ProviderScore) -> bool:
    return (
        score.detection == "1/1" and score.unsupported_findings == "0/1"
        and score.first_return == "2/3" and score.evidence_valid == "2/2"
        and score.reproducible_evidence == "2/3"
        and score.audit_gaps == score.refused_evidence == score.launch_failures == 0
        and score.confusion.get("setup-failure") == {"setup-failure": 1}
    )


def _check_trial(manifest: trial.TrialManifest, ledger: trial.TrialLedger, report: dict) -> bool:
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


def _run(args: argparse.Namespace, scratch: Path, report: dict) -> None:
    state_dirs = qa_env_manifest.production_state_dirs(os.environ, None)
    if qa_env_manifest.overlaps_production_state(scratch, state_dirs):
        report["failure_reasons"].append("unsafe-scratch")
        return
    env = _offline_env(scratch)
    report["revision"] = _revision(args.repo_root, env)
    manifest = trial.build_manifest()
    digest = json.loads(trial.render(manifest))["manifest_digest"]
    if not re.fullmatch(r"[0-9a-f]{16}(:[0-9a-f]{16}){3}", digest):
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
    else:
        report["failure_reasons"].append("control-failed:synthetic-trial")


def _now() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def run(args: argparse.Namespace) -> dict:
    start = time.monotonic()
    controls = dict.fromkeys(REQUIRED_CONTROLS, "not-run")
    counts = dict(
        synthetic_arms=0, stopped_synthetic_arms=0, comparable_pairs=0, agreed_pairs=0,
        disagreed_pairs=0, setup_exclusions=0, provider_launches=0, github_comments=0,
        blind_control_checks=0, outcome_replay_checks=0,
    )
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
