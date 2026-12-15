from __future__ import annotations

import copy
import re
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
FORK_GUARD = "github.event_name != 'pull_request' || github.event.pull_request.head.repo.full_name == github.repository"
PR_FORK_GUARD = "github.event.pull_request.head.repo.full_name == github.repository"
SECRET_REF = re.compile(r"\bsecrets\s*(?:\.(?!GITHUB_TOKEN\b)|\[)")
TOKEN_SHAPE = re.compile(r"\bA[A-Z0-9]{28}\b|--token\s+\S")
WORKFLOWS = sorted((ROOT / ".github/workflows").glob("*.yml"))


def _workflow(name: str = "ci.yml") -> dict:
    return yaml.safe_load((ROOT / ".github/workflows" / name).read_text(encoding="utf-8"))


def _labels(job: dict) -> list[str]:
    runs_on = job.get("runs-on", [])
    return [runs_on] if isinstance(runs_on, str) else list(runs_on)


def _grants_id_token(permissions: object) -> bool:
    return permissions == "write-all" or (
        isinstance(permissions, dict) and permissions.get("id-token") == "write"
    )


def _self_hosted_credential_jobs(workflow: dict) -> list[str]:
    return [
        name
        for name, job in workflow.get("jobs", {}).items()
        if "self-hosted" in _labels(job)
        and (
            SECRET_REF.search(yaml.safe_dump(job)) is not None
            or "environment" in job
            or _grants_id_token(job.get("permissions"))
            or _grants_id_token(workflow.get("permissions"))
        )
    ]


def test_pr_ci_plans_diff_aware_or_sharded_all_on_hosted_runners() -> None:
    workflow = _workflow("ci.yml")
    assert set(workflow[True]) == {"pull_request"}
    assert workflow["concurrency"]["cancel-in-progress"] is True
    assert set(workflow["jobs"]) == {"plan", "ci"}
    plan = workflow["jobs"]["plan"]
    assert plan["runs-on"] == "ubuntu-latest"
    assert PR_FORK_GUARD in plan.get("if", "")
    plan_runs = "\n".join(step.get("run", "") for step in plan["steps"])
    assert "scripts/select_tests.py" in plan_runs
    assert "scripts/shard_files.py --plan-shards" in plan_runs
    assert "uv" not in plan_runs
    job = workflow["jobs"]["ci"]
    assert job["runs-on"] == "ubuntu-latest"
    assert job["needs"] == "plan"
    assert PR_FORK_GUARD in job.get("if", "")
    runs = "\n".join(step.get("run", "") for step in job["steps"])
    assert "scripts/select_tests.py" in runs
    assert "scripts/shard_files.py" in runs
    assert "--files-from -" in runs
    assert "--dist worksteal" in runs
    assert '-m "not serial and not browser"' in runs
    assert "scripts/check_invariants.py --check-prose" in runs
    assert "\nmypy\n" in f"\n{runs}\n"
    assert "pytest -m serial -p no:xdist tests/test_wait.py" in runs
    assert "scripts/shard_files.py --emit-timings" in runs


def test_main_workflow_coalesces_pushes_and_runs_full_sharded_suite() -> None:
    workflow = _workflow("main.yml")
    triggers = workflow[True]
    assert triggers["push"] == {"branches": ["main"]}
    assert "schedule" in triggers and "workflow_dispatch" in triggers
    assert workflow["concurrency"]["cancel-in-progress"] is True
    assert "github.ref" in workflow["concurrency"]["group"]
    jobs = workflow["jobs"]
    assert set(jobs) == {"test", "checks"}
    test = jobs["test"]
    assert test["strategy"]["matrix"]["shard"] == [1, 2, 3, 4, 5, 6, 7, 8]
    assert any(
        "scripts/shard_files.py --shard ${{ matrix.shard }}/${{ strategy.job-total }}" in step.get("run", "")
        and "--dist worksteal" in step.get("run", "")
        and "--junitxml=" in step.get("run", "")
        and '-m "not serial and not browser"' in step.get("run", "")
        for step in test["steps"]
    )
    assert any("scripts/shard_files.py --emit-timings" in step.get("run", "") for step in test["steps"])


def test_main_workflow_fetches_main_ref_only_off_main() -> None:
    steps = _workflow("main.yml")["jobs"]["test"]["steps"]
    checkout = next(i for i, step in enumerate(steps) if str(step.get("uses", "")).startswith("actions/checkout@"))
    fetch = next(
        i for i, step in enumerate(steps) if "refs/heads/main:refs/remotes/origin/main" in step.get("run", "")
    )
    pytest_step = next(i for i, step in enumerate(steps) if "pytest -n 4" in step.get("run", ""))
    assert checkout < fetch < pytest_step
    assert steps[fetch]["if"] == "github.event_name == 'workflow_dispatch'"
    assert "fetch-depth" not in steps[checkout].get("with", {})


@pytest.mark.parametrize(
    ("ref", "fetches"),
    [
        ("refs/heads/main", False),
        ("refs/heads/MAIN", True),
        ("refs/heads/Main", True),
        ("refs/heads/factory/issue-5195", True),
        ("refs/tags/v1", True),
    ],
)
def test_main_workflow_fetch_guard_compares_ref_case_sensitively(tmp_path: Path, ref: str, fetches: bool) -> None:
    steps = _workflow("main.yml")["jobs"]["test"]["steps"]
    script = next(step["run"] for step in steps if "refs/heads/main:refs/remotes/origin/main" in step.get("run", ""))
    log = tmp_path / "git.log"
    stub = tmp_path / "bin" / "git"
    stub.parent.mkdir()
    stub.write_text(f'#!/bin/sh\necho "$*" >> {log}\n', encoding="utf-8")
    stub.chmod(0o755)
    env = {"PATH": f"{stub.parent}:/usr/bin:/bin", "GITHUB_REF": ref}
    subprocess.run(["bash", "-e", "-c", script], env=env, check=True)
    calls = log.read_text(encoding="utf-8").splitlines() if log.exists() else []
    assert calls == (["fetch --no-tags --depth=1 origin +refs/heads/main:refs/remotes/origin/main"] if fetches else [])


def test_browser_workflow_is_path_gated_and_lists_every_chrome_test_file() -> None:
    workflow = _workflow("browser.yml")
    triggers = workflow[True]
    paths = triggers["pull_request"]["paths"]
    assert "lib/dashboard*.py" in paths
    assert "lib/dashboard_static/**" in paths
    assert "push" not in triggers
    assert "schedule" in triggers and "workflow_dispatch" in triggers
    job = workflow["jobs"]["browser"]
    assert job["runs-on"] == "ubuntu-latest"
    assert FORK_GUARD in job.get("if", "")
    cmd = next(step["run"] for step in job["steps"] if "-m browser" in step.get("run", ""))
    chrome_files = sorted(
        path.relative_to(ROOT).as_posix()
        for path in (ROOT / "tests").rglob("test_*.py")
        if re.search(r"CHROME is None|@pytest\.mark\.browser\b", path.read_text(encoding="utf-8", errors="ignore"))
        and path.name not in {"test_ci_workflow.py", "test_dashboard_ci.py"}
    )
    assert chrome_files, "expected browser test files"
    for rel in chrome_files:
        assert any(Path(rel).match(pattern) for pattern in paths), f"{rel} does not trigger browser.yml"
        assert rel in cmd, f"{rel} runs Chrome tests but is missing from browser.yml: {cmd}"


def test_statechart_is_path_gated_in_its_own_workflow() -> None:
    workflow = _workflow("statechart.yml")
    triggers = workflow[True]
    expected_paths = ["model/**", "skills/pstack/skills/statechart/**", ".github/workflows/statechart.yml"]
    assert triggers["pull_request"]["paths"] == expected_paths
    assert triggers["push"] == {"branches": ["main"], "paths": expected_paths}
    assert "schedule" in triggers and "workflow_dispatch" in triggers
    safety_job = workflow["jobs"]["statechart"]
    assert safety_job["runs-on"] == "ubuntu-latest"
    assert FORK_GUARD in safety_job.get("if", "")
    assert [step["run"] for step in safety_job["steps"] if "run" in step] == ["bash model/check.sh safety"]
    liveness_job = workflow["jobs"]["liveness"]
    assert liveness_job["runs-on"] == "ubuntu-latest"
    assert liveness_job.get("if") == "github.event_name == 'schedule' || github.event_name == 'workflow_dispatch'"
    assert [step["run"] for step in liveness_job["steps"] if "run" in step] == ["bash model/check.sh liveness"]


def test_statechart_job_has_room_for_the_full_model_checks() -> None:
    job = _workflow("statechart.yml")["jobs"]["statechart"]
    assert job["timeout-minutes"] >= 45


def test_liveness_runs_in_parallel_with_its_own_timeout() -> None:
    jobs = _workflow("statechart.yml")["jobs"]
    assert "needs" not in jobs["liveness"]
    assert jobs["statechart"]["timeout-minutes"] == 60
    assert jobs["liveness"]["timeout-minutes"] >= 90


def test_macos_runs_only_on_nightly_schedule_and_manual_dispatch() -> None:
    workflow = _workflow("macos.yml")
    triggers = workflow[True]
    assert set(triggers) == {"schedule", "workflow_dispatch"}
    assert "macos-pickup" not in workflow["jobs"]
    macos = workflow["jobs"]["macos"]
    assert macos["runs-on"] == "macos-latest"
    runs = [step.get("run") for step in macos["steps"]]
    assert (
        "pytest tests/test_process_discovery.py tests/test_remote_tree.py "
        "tests/test_remote_start.py::test_a_lost_box_jobs_untagged_orphan_born_after_the_last_look_is_killed "
        "-p no:xdist -s -rs"
    ) in runs
    assert "pytest tests/test_job_run.py -k macos -p no:xdist -s -rs -v" in runs


def test_checks_runs_every_file_containing_serial_markers_explicitly() -> None:
    steps = _workflow("main.yml")["jobs"]["checks"]["steps"]
    serial_cmd = next(step["run"] for step in steps if "pytest -m serial" in step.get("run", ""))
    marker = re.compile(r"^\s*(?:@|pytestmark\s*=.*\b)pytest\.mark\.serial\b", re.M)
    serial_files = sorted(
        path.relative_to(ROOT).as_posix()
        for path in (ROOT / "tests").rglob("test_*.py")
        if marker.search(path.read_text(encoding="utf-8", errors="ignore"))
    )
    assert serial_files, "expected at least one serial test file"
    for rel in serial_files:
        assert rel in serial_cmd, f"{rel} has serial tests missing from main.yml checks: {serial_cmd}"


@pytest.mark.parametrize("path", WORKFLOWS, ids=lambda path: path.name)
def test_no_job_targets_a_self_hosted_runner(path: Path) -> None:
    workflow = yaml.safe_load(path.read_text(encoding="utf-8"))
    for name, job in workflow.get("jobs", {}).items():
        assert {"self-hosted", "factory-mac", "macOS"}.isdisjoint(_labels(job)), (path.name, name)


@pytest.mark.parametrize("path", WORKFLOWS, ids=lambda path: path.name)
def test_every_self_hosted_python_job_uses_setup_uv(path: Path) -> None:
    workflow = yaml.safe_load(path.read_text(encoding="utf-8"))
    for name, job in workflow.get("jobs", {}).items():
        if "self-hosted" not in _labels(job):
            continue
        uses = [step.get("uses", "") for step in job["steps"]]
        runs = " ".join(step.get("run", "") for step in job["steps"])
        assert not any(use.startswith("actions/setup-python@") for use in uses), (path.name, name)
        if re.search(r"\b(python|pytest|pip)\b", runs):
            setup = [step for step in job["steps"] if step.get("uses", "").startswith("astral-sh/setup-uv@")]
            assert len(setup) == 1, (path.name, name)
            assert setup[0]["with"]["activate-environment"] is True, (path.name, name)
            assert not re.search(r"(?<!uv )\bpip install\b", runs), (path.name, name)


@pytest.mark.parametrize("path", WORKFLOWS, ids=lambda path: path.name)
def test_a_self_hosted_workflow_never_runs_on_privileged_triggers(path: Path) -> None:
    workflow = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not any("self-hosted" in _labels(job) for job in workflow["jobs"].values()):
        return
    triggers = workflow[True]
    names = {triggers} if isinstance(triggers, str) else set(triggers)
    assert names.isdisjoint({"pull_request_target", "workflow_run"})


@pytest.mark.parametrize("path", WORKFLOWS, ids=lambda path: path.name)
def test_no_self_hosted_job_holds_a_credential(path: Path) -> None:
    assert _self_hosted_credential_jobs(yaml.safe_load(path.read_text(encoding="utf-8"))) == []


@pytest.mark.parametrize(
    "workflow",
    [
        {"jobs": {"deploy": {"env": {"KEY": "${{ secrets.DEPLOY_KEY }}"}}}},
        {"jobs": {"deploy": {"steps": [{"run": "echo ${{ secrets['DEPLOY_KEY'] }}"}]}}},
        {"jobs": {"deploy": {"environment": "production"}}},
        {"jobs": {"deploy": {"permissions": {"id-token": "write"}}}},
        {"jobs": {"deploy": {"permissions": "write-all"}}},
        {"permissions": {"id-token": "write"}, "jobs": {"deploy": {}}},
    ],
)
def test_a_self_hosted_job_holding_a_credential_is_flagged(workflow: dict) -> None:
    workflow = copy.deepcopy(workflow)
    workflow["jobs"]["deploy"]["runs-on"] = ["self-hosted", "Linux"]
    assert _self_hosted_credential_jobs(workflow) == ["deploy"]


@pytest.mark.parametrize(
    "job",
    [
        {"runs-on": "ubuntu-latest", "env": {"KEY": "${{ secrets.DEPLOY_KEY }}"}},
        {"runs-on": ["self-hosted", "Linux"], "env": {"GH_TOKEN": "${{ secrets.GITHUB_TOKEN }}"}},
    ],
)
def test_a_hosted_job_or_a_github_token_is_not_a_held_credential(job: dict) -> None:
    assert _self_hosted_credential_jobs({"jobs": {"build": job}}) == []


def test_no_runner_registration_token_is_committed() -> None:
    paths = [ROOT / "factory.md"] + [
        path for root in (".github", "docs", "deploy") for path in (ROOT / root).rglob("*") if path.is_file()
    ]
    hits = [
        f"{path.relative_to(ROOT)}:{text.count(chr(10), 0, match.start()) + 1}"
        for path in paths
        for text in [path.read_text(encoding="utf-8", errors="ignore")]
        for match in TOKEN_SHAPE.finditer(text)
    ]
    assert hits == []


def test_the_test_jobs_start_a_lingering_user_manager_before_pytest() -> None:
    for wf_name, job_name in (("ci.yml", "ci"), ("main.yml", "test")):
        steps = _workflow(wf_name)["jobs"][job_name]["steps"]
        runs = [step.get("run", "") for step in steps]
        linger = next(i for i, run in enumerate(runs) if "enable-linger" in run)
        pytest_step = next(i for i, run in enumerate(runs) if "pytest -n 4" in run)
        assert linger < pytest_step, (wf_name, job_name)
        assert "XDG_RUNTIME_DIR" in runs[linger]
        assert "systemd-run --user --scope" in runs[linger]
