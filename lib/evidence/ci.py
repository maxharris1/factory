"""The failed CI checks, their Actions runs and each failed job's log tail."""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from fnmatch import fnmatchcase

from lib.dispatch.helpers import failed_checks
from lib.dispatch.types import CHECK_FAILED, BaseCheck, Cause, CIResult, FailedCheck, result_cause
from lib.feeder_gates import Wait
from lib.redact_output import redact_output

LOG_LINES = 150
PASSED = ("success", "neutral", "skipped")
_ACTIONS_TIMESTAMP = re.compile(r"^\ufeff?\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z ?")
FAILING_TESTS = 10
_ANSI = re.compile(r"\x1b\[[0-9;]*m")
# gh run view --log-failed prints job<TAB>step<TAB> before each stamped line.
_JOB_STEP = re.compile(r"^[^\t]*\t[^\t]*\t(?=\ufeff?\d{4}-\d{2}-\d{2}T)")
_PYTEST_SUMMARY = re.compile(
    r"^(?:FAILED|ERROR) ([\w./-]+\.py(?:::[^\s\[]+)*(?:\[[^\]]*\])?)(?: - .*)?\s*$"
)
# Not "The operation was canceled.": a person or a concurrency group cancels too.
INFRA_LINE_PREFIXES: tuple[tuple[re.Pattern[str], str], ...] = tuple(
    (re.compile(pattern, re.IGNORECASE), label)
    for pattern, label in (
        (r"The job was not acquired by Runner of type \S+", "runner not acquired"),
        (r"No \S+ runner picked up the \S+ job within", "runner pickup timed out"),
        (
            r"The job was not started because (?:recent account payments have failed"
            r"|your spending limit needs to be increased)",
            "billing or spending limit",
        ),
        (r"The job was not started because your account is locked", "billing or spending limit"),
        (r"The job was not started\b", "job not started"),
        (r"The (?:self-hosted |hosted )?runner\b.* lost communication with the server", "runner lost"),
        (r"The runner has received a shutdown signal", "runner lost"),
        (r"No hosted runner found", "hosted runner unavailable"),
        (r"The hosted runner encountered an error while running your job", "hosted runner unavailable"),
        (r"GitHub Actions has encountered an internal error when running your job", "hosted runner unavailable"),
    )
)
_LINE_PREFIX = re.compile(r"^##\[error\]\s*")


@dataclass(frozen=True)
class CIJobLog:
    check: str
    run_id: str | None
    run_url: str | None
    log_tail: str | None
    cut: str | None
    cause: Cause
    signal: str | None


@dataclass(frozen=True)
class CIEvidence:
    failed_checks: tuple[str, ...]
    runs: tuple[tuple[str, str], ...]
    jobs: tuple[CIJobLog, ...]
    cause: Cause


def classify_failure(conclusion: str | None, texts: Iterable[str]) -> tuple[Cause, str | None]:
    signal = _infra_signal(texts)
    if signal is not None:
        return "infra", signal
    return ("code" if conclusion == "failure" else "unknown"), None


def ci_evidence(
    *,
    failed: Sequence[FailedCheck],
    logs: Mapping[str, str | None],
    limit: int = LOG_LINES,
) -> CIEvidence:
    runs: dict[str, str] = {}
    jobs: list[CIJobLog] = []
    for check in failed:
        if check.run_id is not None and check.run_url is not None:
            runs.setdefault(check.run_id, check.run_url)
        text = logs.get(check.job_id) if check.job_id is not None else None
        tail, cut = _tail(text, limit) if text is not None else (None, None)
        jobs.append(
            CIJobLog(check.name, check.run_id, check.run_url, tail, cut, check.cause, check.signal)
        )
    return CIEvidence(
        failed_checks=tuple(check.name for check in failed),
        runs=tuple(runs.items()),
        jobs=tuple(jobs),
        cause=result_cause(job.cause for job in jobs),
    )


def classify_logged(
    result: CIResult,
    logs: Mapping[str, str | None],
    steps: Mapping[str, int | None] | None = None,
) -> CIResult:
    if result.status != "failure":
        return result
    checks = []
    for check in failed_checks(result):
        text = logs.get(check.job_id) if check.job_id is not None else None
        if text is not None:
            signal = None if failing_tests(text) else _infra_signal((text,))
        elif steps is not None and check.job_id is not None and steps.get(check.job_id) == 0:
            signal = "job not started"
        else:
            signal = None
        checks.append(check if signal is None else replace(check, cause="infra", signal=signal))
    return replace(result, failed=tuple(checks))


def _infra_signal(texts: Iterable[str]) -> str | None:
    for text in texts:
        for line in text.splitlines():
            entry = _ACTIONS_TIMESTAMP.sub("", _JOB_STEP.sub("", _ANSI.sub("", line))).strip()
            entry = _LINE_PREFIX.sub("", entry)
            for pattern, label in INFRA_LINE_PREFIXES:
                if pattern.match(entry):
                    return label
    return None


def run_logs_by_job(
    run_logs: Mapping[str, str], checks: Iterable[FailedCheck | BaseCheck]
) -> dict[str, str]:
    """Each check's job log from one run's job-keyed logs, for checks that name exactly one job."""
    jobs = [(check.name, check.job_id) for check in checks if check.job_id is not None]
    logs = {job_id: run_logs[name] for name, job_id in jobs if name in run_logs}
    # A check named "CI / test (3/3)", as gh pr checks shows it, is "test (3/3)" in the job column.
    unprefixed: dict[str, list[str]] = {}
    for name, job_id in jobs:
        if name not in run_logs:
            unprefixed.setdefault(name.partition(" / ")[2], []).append(job_id)
    exact = {name for name, _ in jobs}
    for job, job_ids in unprefixed.items():
        if job in run_logs and job not in exact and len(job_ids) == 1:
            logs[job_ids[0]] = run_logs[job]
    return logs


def failing_tests(log_text: str, limit: int | None = FAILING_TESTS) -> list[str]:
    """The test ids on pytest's FAILED and ERROR summary lines, first limit distinct."""
    found: dict[str, None] = {}
    for line in log_text.splitlines():
        entry = _ACTIONS_TIMESTAMP.sub("", _JOB_STEP.sub("", _ANSI.sub("", line)))
        match = _PYTEST_SUMMARY.match(entry)
        if match is not None:
            found.setdefault(match.group(1))
            if len(found) == limit:
                break
    return list(found)


def base_red(
    failed: Sequence[FailedCheck],
    pr_logs: Mapping[str, str | None],
    base: Mapping[str, BaseCheck],
    base_logs: Mapping[str, str | None],
) -> bool:
    red = [check for check in base.values() if check.conclusion in CHECK_FAILED]
    base_tests = {
        test
        for check in red
        for test in failing_tests(base_logs.get(check.job_id) or "", limit=None)
    }

    def explained(check: FailedCheck) -> bool:
        text = pr_logs.get(check.job_id) if check.job_id is not None else None
        tests = failing_tests(text or "", limit=None)
        if tests and base_tests:
            return base_tests.issuperset(tests)
        same = base.get(check.name)
        return same is not None and same.conclusion in CHECK_FAILED

    return bool(failed) and all(map(explained, failed))



@dataclass(frozen=True)
class MainRed:
    head: str
    checks: tuple[BaseCheck, ...]

    @property
    def wait(self) -> Wait:
        names = ", ".join(check.name for check in self.checks)
        return Wait(f"main is red at {self.head[:8]}: {names}")


def main_red(checks: Mapping[str, BaseCheck], required: Sequence[str]) -> MainRed | None:
    """The base's red checks that match a required job-name glob, at the
    head of the newest red run."""
    red = sorted(
        (
            check
            for name, check in checks.items()
            if check.conclusion in CHECK_FAILED
            and any(fnmatchcase(name, pattern) for pattern in required)
        ),
        key=lambda check: check.name,
    )
    if not red:
        return None
    newest = max(red, key=lambda check: int(check.run_id))
    return MainRed(newest.head_sha, tuple(red))


def main_green(checks: Mapping[str, BaseCheck], required: Sequence[str]) -> tuple[str, int] | None:
    """The revision and oldest run behind the checks matching a required
    job-name glob when they all ran at that one revision, each glob has a
    successful check and none of them failed or is unfinished."""
    matched = [
        check for name, check in checks.items()
        if any(fnmatchcase(name, pattern) for pattern in required)
    ]
    heads = {check.head_sha for check in matched}
    green = len(heads) == 1 and all(check.conclusion in PASSED for check in matched) and all(
        any(check.conclusion == "success" and fnmatchcase(check.name, pattern) for check in matched)
        for pattern in required
    )
    return (heads.pop(), min(int(check.run_id) for check in matched)) if green else None


def _tail(text: str, limit: int) -> tuple[str, str | None]:
    unstamped = [_ACTIONS_TIMESTAMP.sub("", line) for line in text.rstrip().splitlines()]
    lines = redact_output("\n".join(unstamped)).splitlines()
    if len(lines) <= limit:
        return "\n".join(lines), None
    cut = f"[cut {len(lines) - limit} earlier lines]"
    return "\n".join([cut, *lines[len(lines) - limit :]]), cut
