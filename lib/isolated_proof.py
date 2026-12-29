"""Offline check that one CRM #414 run was the reviewed caller running the reviewed workflow.

A trusted reviewer must collect the bundle from GitHub. This module compares the evidence and
cannot tell who collected it, so never credit a bundle that the candidate supplied.

The bundle is one JSON object:
  pr         number, headRefName, headRefOid, baseRefName, baseRefOid
  run        the REST workflow run
  jobs       every REST job of that run
  execution  run_id, run_attempt, commit and parents of the merge commit GitHub executed
  callers    base, head and execution, each with the commit, path, git mode and text of the caller there
  workflow   text of the reusable workflow at the reviewed pin
  log        job_id and timestamped text of that job's log
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import re
import sys


@dataclass(frozen=True)
class Reviewed:
    repo: str = "aut0-code/aut0-crm"
    pr: int = 414
    head_ref: str = "factory/issue-396"
    base_ref: str = "main"
    caller_path: str = ".github/workflows/crm-proof.yml"
    caller_template_sha256: str = "8990f7afdd94d59296c90c65dc9e78844b9aebe614d3f6ac9c8698d6b11db643"
    factory_pin: str = "da39daa34f5b88aa803fbc828212c7a09b242c75"
    workflow_ref: str = "maxharris1/factory/.github/workflows/crm-pr-verification.yml"
    workflow_sha256: str = "1fe6590825eccd5e32ee3bb6302526102fd81ebac67067e936f6f84ab393b7ee"
    job_name: str = "Settings and independent regression"
    steps: tuple[str, ...] = (
        "Prepare a separate unprivileged account on this disposable VM",
        "Verify the CRM head in private Docker",
    )


@dataclass(frozen=True)
class Verdict:
    reasons: tuple[str, ...]
    scenario: str = "unverified"
    regression: str = "unverified"
    cleanup: str = "unverified"
    credit: bool = False

    @property
    def trusted(self) -> bool:
        return not self.reasons


# `|` separates the values that all count as a pass.
_AREAS = {
    "scenario": {"edge_users": "ready", "edge_google_connect": "ready",
                 "google_1280": "passed", "google_390": "passed"},
    "regression": {"browser_cases": "16", "synthetic_rows": "24", "reset_readback": "ok",
                   "reseed_cases": "2", "reseed_rows": "6"},
    "cleanup": {"probe_cleanup": "removed|absent", "probe_volume_cleanup": "removed|absent",
                "teardown": "stopped", "daemon_empty": "yes", "daemon_cleanup": "stopped",
                "user_manager_cleanup": "stopped"},
}
_COMMIT = re.compile(r"[0-9a-f]{40}")
_PIN = re.compile(r"(?<=crm-pr-verification\.yml@)[0-9a-f]{40}$", re.M)
# `gh run view --log` puts the job and step names before the timestamp. The jobs API does not.
_LOG_LINE = re.compile(r"^(?:([^\t\n]*)\t[^\t\n]*\t)?\d{4}-\d\d-\d\dT[\d:.]+Z (.*?)\r?$", re.M)


def _at(value: object, path: str) -> object:
    for key in path.split("."):
        if key == "0":
            value = value[0] if isinstance(value, list) and len(value) == 1 else None
        else:
            value = value.get(key) if isinstance(value, dict) else None
    return value


def _text(bundle: object, path: str) -> str:
    value = _at(bundle, path)
    return value if isinstance(value, str) else ""


def _unique_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    value = dict(pairs)
    if len(value) != len(pairs):
        raise ValueError("repeated key")
    return value


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()


def _area(markers: dict[str, set[str]], expected: dict[str, str]) -> str:
    if any(markers.get(key, set()) - set(value.split("|")) for key, value in expected.items()):
        return "failed"
    return "passed" if all(key in markers for key in expected) else "unverified"


def verify(bundle: object, reviewed: Reviewed = Reviewed()) -> Verdict:
    head, base, merge = (_text(bundle, path) for path in ("pr.headRefOid", "pr.baseRefOid", "execution.commit"))
    run_id, job_id = _at(bundle, "run.id"), _at(bundle, "jobs.0.id")
    conclusion, job_name = _at(bundle, "jobs.0.conclusion"), _text(bundle, "jobs.0.name")
    steps = _at(bundle, "jobs.0.steps")
    results = [(name, _text(step, "status"), _text(step, "conclusion"))
               for step in (steps if isinstance(steps, list) else [])
               if (name := _text(step, "name")) in reviewed.steps]
    pinned = f"{reviewed.workflow_ref}@{reviewed.factory_pin}"

    expected = {
        "pr.number": reviewed.pr,
        "pr.headRefName": reviewed.head_ref,
        "pr.baseRefName": reviewed.base_ref,
        "run.repository.full_name": reviewed.repo,
        "run.head_repository.full_name": reviewed.repo,
        "run.event": "pull_request",
        "run.path": reviewed.caller_path,
        "run.head_sha": head,
        "run.run_attempt": 1,
        "run.status": "completed",
        "run.conclusion": conclusion,
        "run.pull_requests.0.number": reviewed.pr,
        "run.pull_requests.0.head.sha": head,
        "run.pull_requests.0.head.ref": reviewed.head_ref,
        "run.pull_requests.0.base.sha": base,
        "run.pull_requests.0.base.ref": reviewed.base_ref,
        "run.referenced_workflows.0.path": pinned,
        "run.referenced_workflows.0.sha": reviewed.factory_pin,
        "jobs.0.run_id": run_id,
        "jobs.0.run_attempt": 1,
        "jobs.0.head_sha": head,
        "jobs.0.status": "completed",
        "execution.run_id": run_id,
        "execution.run_attempt": 1,
        "execution.parents": [base, head],
        "log.job_id": job_id,
    }
    for source, commit in (("base", base), ("head", head), ("execution", merge)):
        expected[f"callers.{source}.commit"] = commit
        expected[f"callers.{source}.path"] = reviewed.caller_path
        expected[f"callers.{source}.mode"] = "100644"

    logged = [match.groups() for match in _LOG_LINE.finditer(_text(bundle, "log.text"))]
    lines = [line for _, line in logged]
    markers: dict[str, set[str]] = {}
    for line in lines:
        key, separator, value = line.partition("=")
        if separator:
            markers.setdefault(key, set()).add(value)
    uses = [line for line in lines if line.startswith("Uses: ")]

    checks = {
        "pr.headRefOid": _COMMIT.fullmatch(head),
        "pr.baseRefOid": _COMMIT.fullmatch(base),
        "execution.commit": _COMMIT.fullmatch(merge) and merge not in (head, base),
        "run.id": type(run_id) is int,
        "jobs.0.id": type(job_id) is int,
        "jobs.0.name": job_name.endswith(f" / {reviewed.job_name}"),
        "jobs.0.conclusion": conclusion in ("success", "failure"),
        "jobs.0.steps": tuple(name for name, *_ in results) == reviewed.steps,
        "jobs.0.steps.conclusion": conclusion != "success"
        or all(result == ["completed", "success"] for _, *result in results),
        "workflow": _sha256(_text(bundle, "workflow")) == reviewed.workflow_sha256,
        "log.text": lines,
        "log.job": {job for job, _ in logged} in ({None}, {job_name}),
        "log.uses": uses in ([f"Uses: {pinned}"], [f"Uses: {pinned} ({reviewed.factory_pin})"]),
        "log.job_name": [line for line in lines if line.startswith("Complete job name: ")]
        == [f"Complete job name: {job_name}"],
        "log.revision": markers.get("revision") == {head},
        "log.isolated_crm_trial": markers.get("isolated_crm_trial")
        == ({"passed"} if conclusion == "success" else None),
    }
    for path, want in expected.items():
        value = _at(bundle, path)
        # JSON `true` equals 1 in Python, so compare the type too.
        checks[path] = type(value) is type(want) and value == want
    for source in ("base", "head", "execution"):
        caller = _text(bundle, f"callers.{source}.text")
        checks[f"callers.{source}.text"] = (
            _sha256(_PIN.sub("FACTORY_PIN", caller)) == reviewed.caller_template_sha256)
        checks[f"callers.{source}.pin"] = _PIN.findall(caller) == [reviewed.factory_pin]

    reasons = tuple(name for name, passed in checks.items() if not passed)
    if reasons:
        return Verdict(reasons)
    areas = {name: _area(markers, wanted) for name, wanted in _AREAS.items()}
    stopped_during_regression = areas["scenario"] == "passed" and conclusion == "failure"
    if areas["regression"] == "unverified" and stopped_during_regression:
        areas["regression"] = "failed"
    return Verdict((), **areas, credit=conclusion == "success" and set(areas.values()) == {"passed"})


def main(argv: list[str]) -> int:
    try:
        path, = argv
        with open(path, "rb") as file:
            verdict, code = verify(json.load(file, object_pairs_hook=_unique_keys)), None
    except (OSError, ValueError, RecursionError):
        verdict, code = Verdict(("bundle",)), 2
    print("provenance=" + ("trusted" if verdict.trusted else "unverified"))
    for reason in verdict.reasons:
        print(f"reason={reason}")
    for area in _AREAS:
        print(f"{area}={getattr(verdict, area)}")
    print("credit=" + ("yes" if verdict.credit else "no"))
    return (0 if verdict.credit else 1) if code is None else code


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
