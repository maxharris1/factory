"""CRM proof runs in a separate VM on one approved PR. Neither bot can award QA."""
import ast
from dataclasses import replace
import hashlib
import json
from pathlib import Path
import re
import subprocess
import sys

import pytest
import yaml

from lib.brief import render_brief
from lib.brief.cloud_dev import render_cloud_build_brief, render_cloud_fix_brief
from lib.isolated_proof import _AREAS, Reviewed, verify
from tests.regenerate_brief_snapshots import _job
from tests.test_cloud_bundle import _factory, _targets

ROOT = Path(__file__).resolve().parents[1]
PILOT = ROOT / "scripts/crm_pilot"
WORKFLOW = ROOT / ".github/workflows/crm-pr-verification.yml"
REPO = "aut0-code/aut0-crm"


def test_trusted_reusable_workflow():
    text = WORKFLOW.read_text()
    config = yaml.safe_load(text)
    assert config[True] == {"workflow_call": None} and config["permissions"] == {}
    job, = config["jobs"].values()
    assert job["runs-on"] == "ubuntu-24.04" and job["timeout-minutes"] == 40
    assert all(k in job["if"] for k in (
        f"github.repository == '{REPO}'", "github.event_name == 'pull_request'",
        "github.event.action == 'synchronize'", "github.event.pull_request.number == 414",
        "github.event.pull_request.head.repo.full_name == github.repository",
        "github.head_ref == 'factory/issue-396'", "github.base_ref == 'main'", "github.run_attempt == '1'",
    ))
    assert "secrets" not in text.lower() and "github.token" not in text.lower()
    assert "environment" not in job and "permissions" not in job
    setup, launch = job["steps"]
    manual = yaml.safe_load((WORKFLOW.parent / "crm-verification.yml").read_text())
    assert setup == manual["jobs"]["prove"]["steps"][0]
    assert launch["env"]["CRM_HEAD"] == "${{ github.event.pull_request.head.sha }}"
    assert 'sudo -u crmproof env -i' in launch["run"] and 'sha256sum -c -' in launch["run"]
    assert launch["run"].index("FETCH_HEAD:scripts/crm_pilot") < launch["run"].index("checkout -q")
    assert launch["run"].index("user_manager_cleanup=stopped") < launch["run"].index("GITHUB_STEP_SUMMARY")
    for step in job["steps"]:
        assert 'test "$RUNNER_KIND" = github-hosted' in step["run"]
        subprocess.run(["bash", "-n"], input=step["run"], check=True, text=True)


def test_source_is_the_reviewed_tree_and_live_pr_head(tmp_path):
    def git(*args):
        return subprocess.check_output(["git", *args], cwd=tmp_path, text=True).strip()

    def commit():
        git("add", ".")
        git("-c", "user.name=test", "-c", "user.email=test@example.invalid", "commit", "-qm", "test")
        git("fetch", "-q", ".", "HEAD")
        return git("rev-parse", "HEAD")

    git("init", "-q")
    app = tmp_path / "app"
    app.write_text("approved")
    initial = commit()
    script = (PILOT / "check-source.sh").read_text()
    script = script.replace(next(x for x in script.splitlines() if x.startswith("approved=")),
                            "approved=" + git("rev-parse", "HEAD^{tree}"))

    def accepts(head):
        result = subprocess.run(["bash", "-c", script, "sh", head], cwd=tmp_path, capture_output=True)
        assert not result.stdout and not result.stderr
        return result.returncode == 0

    assert not accepts(initial)
    caller = tmp_path / ".github/workflows/crm-proof.yml"
    caller.parent.mkdir(parents=True)
    template = "uses: org/repo/.github/workflows/crm-pr-verification.yml@FACTORY_PIN\n"
    digest = hashlib.sha256(template.encode()).hexdigest()
    script = script.replace(next(x for x in script.splitlines() if x.startswith("expected=")), "expected=" + digest)
    caller.write_text(template.replace("FACTORY_PIN", "main"))
    assert not accepts(commit())
    caller.write_text(template.replace("FACTORY_PIN", "f"*40))
    head = commit()
    assert accepts(head) and not accepts(initial) and not accepts("main")
    app.write_text("changed")
    assert not accepts(commit())
    app.write_text("approved")
    caller.unlink()
    caller.symlink_to(app)
    assert not accepts(commit())


@pytest.mark.parametrize("action", ["build", "fix", "review", "plan"])
def test_scoped_briefs(action):
    def job(repo=REPO, pr="414"):
        entry = _job(action, "codex", 1, "f"*40, {"pr_number": pr, "base_branch": "main"})
        return replace(entry, request=replace(entry.request, repo=repo, ticket_id=pr))

    def brief(entry):
        return render_brief(entry, bot="codex-bot", context=None, factory_root="/home/factory")

    marker = "Isolated CRM evidence"
    assert (REPO, 414) == (Reviewed().repo, Reviewed().pr)
    assert marker not in brief(job(pr="415"))
    assert marker not in brief(job(repo="owner/elsewhere"))
    if action == "plan":
        assert marker not in brief(job())
        return
    bodies = [brief(job())]
    if action != "review":
        render = render_cloud_build_brief if action == "build" else render_cloud_fix_brief
        bodies.append(render(job(), _factory(), _targets()).text)
        assert marker not in render(job(pr="415"), _factory(), _targets()).text
    for body in bodies:
        section, = re.findall(rf"^## {marker}\n\n(.+)$", body, re.M)
        assert "`python -m lib.isolated_proof <bundle.json>`" in section
        assert "only when" in section and "`provenance=trusted` and `credit=yes`" in section
        assert "check name, green status or job summary alone proves nothing" in section
        assert "`pr.headRefOid` is the exact PR head" in section
        for field in _bundle():
            assert f"`{field}`" in section
        *first, last = _AREAS
        assert f"Report {', '.join(first)} and {last} separately, each as passed, failed or unverified" in section
        assert "Look for Settings" not in section and "/checks" not in section
        assert ("Do not launch another run, wait for post-review QA, release the hold or infer a QA verdict."
                in section)
        if action == "review":
            assert "First derive your own expected behavior" in section and "independent GET" in section
            assert "Collect the bundle from GitHub yourself" in section
            assert "never credit one the candidate or builder supplied" in section
        else:
            assert "Never claim hosted proof without that verdict" in section
            assert "mark hosted proof pending" in section


@pytest.mark.parametrize("fault", ["pass", "assertion", "setup", "reset", "regression"])
def test_journey_and_regression_are_distinct(tmp_path, fault):
    # Run the real orchestration with private, synthetic process doubles.
    root = tmp_path / "lane"
    root.mkdir()
    src = (PILOT / "exercise.sh").read_text()
    start = src.index("q=")
    (root / "exercise.sh").write_text(
        "set -euo pipefail\nquery() { if [[ $1 == *migration* ]]; then echo t; else cat rows; fi; }\n"
        + src[start:])
    (root / "rows").write_text("0")
    (root / "settings.sh").write_text(
        'echo PRIVATE >&2\necho "$1" >>work\nif [[ $1 == 390 ]]; then\n'
        'case $fault in assertion) exit 7;; setup) exit 1;; esac\nfi\n')
    for name, body in [
        ("node", "exit 0"),
        ("npx", """echo PRIVATE >&2
case "$*" in
 *reset*) echo reset >>work; echo 0 >rows; if [[ $fault == reset ]]; then exit 1; fi ;;
 *project*) echo 6 >rows; echo '  2 passed ' ;;
 *) echo regression >>work; echo 24 >rows; echo '  16 passed '; if [[ $fault == regression ]]; then exit 1; fi ;;
esac"""),
    ]:
        (root / name).write_text("#!/bin/bash\n" + body)
        (root / name).chmod(0o700)
    result = subprocess.run(["bash", "exercise.sh"], cwd=root, text=True, capture_output=True,
                            env={"PATH": f"{root}:/usr/bin:/bin", "fault": fault, "FACTORY_LANE_SLOT": "0"})
    assert result.stderr == "" and "PRIVATE" not in result.stdout
    assert (result.returncode == 0) == (fault == "pass")
    work = (root / "work").read_text().splitlines()
    if fault == "reset":
        assert work == ["1280", "reset"]
        return
    assert work[:5] == ["1280", "reset", "390", "reset", "regression"]
    expected = {"assertion": "failed", "setup": "blocked"}.get(fault, "passed")
    assert f"google_390={expected}" in result.stdout
    assert ("reseed_rows=6" in result.stdout) == (fault != "regression")


def test_failed_root_query_cannot_succeed_with_plausible_stdout():
    script = (PILOT / "prove.sh").read_text()
    query = script.split("echo cgroup_driver=systemd-v2\n", 1)[1].split("empty_daemon()", 1)[0]
    shell = """set -eu
data_root=/private
docker() {
    if [[ $* == *DockerRootDir* ]]; then echo "$data_root"; return 1; fi
    echo overlay2
}
"""
    result = subprocess.run(["bash"], input=shell + query, capture_output=True, text=True)
    assert result.returncode != 0 and result.stdout == result.stderr == ""


HEAD, BASE, MERGE = "a"*40, "b"*40, "c"*40
CALLER = """on:
  pull_request:
    types: [synchronize]
permissions: {}
jobs:
  isolated:
    uses: maxharris1/factory/.github/workflows/crm-pr-verification.yml@FACTORY_PIN
"""
REVIEWED = replace(Reviewed(), caller_template_sha256=hashlib.sha256(CALLER.encode()).hexdigest())
PINNED = f"{REVIEWED.workflow_ref}@{REVIEWED.factory_pin}"
JOB_NAME = "isolated / Settings and independent regression"
AREAS = ("scenario", "regression", "cleanup")


def _edit(bundle, path, value):
    *parents, last = [int(k) if k.isdigit() else k for k in path.split(".")]
    for key in parents:
        bundle = bundle[key]
    if value is None:
        del bundle[last]
    else:
        bundle[last] = value


def _swap(bundle, path, old, new):
    target = bundle
    for key in path.split("."):
        target = target[key]
    assert old in target
    _edit(bundle, path, target.replace(old, new))


def _swap_callers(bundle, old, new, sources=("base", "head", "execution")):
    for source in sources:
        _swap(bundle, f"callers.{source}.text", old, new)


def _bundle():
    lines = [
        f"Uses: {PINNED} ({REVIEWED.factory_pin})", f"Complete job name: {JOB_NAME}",
        "\x1b[36;1m      echo user_manager_cleanup=failed\x1b[0m",
        "probe_cleanup=removed", "probe_volume_cleanup=absent", f"revision={HEAD}",
        "edge_google_connect=ready", "edge_users=ready", "google_1280=passed", "google_390=passed",
        "browser_cases=16", "synthetic_rows=24", "reset_readback=ok", "reseed_cases=2", "reseed_rows=6",
        "teardown=stopped", "daemon_empty=yes", "daemon_cleanup=stopped", "user_manager_cleanup=stopped",
        "isolated_crm_trial=passed",
    ]
    caller = CALLER.replace("FACTORY_PIN", REVIEWED.factory_pin)
    return {
        "pr": {"number": 414, "headRefOid": HEAD, "baseRefOid": BASE,
               "headRefName": "factory/issue-396", "baseRefName": "main"},
        "run": {
            "id": 7, "run_attempt": 1, "event": "pull_request", "path": REVIEWED.caller_path, "head_sha": HEAD,
            "status": "completed", "conclusion": "success",
            "repository": {"full_name": REPO}, "head_repository": {"full_name": REPO},
            "pull_requests": [{"number": 414, "head": {"sha": HEAD, "ref": "factory/issue-396"},
                               "base": {"sha": BASE, "ref": "main"}}],
            "referenced_workflows": [{"path": PINNED, "sha": REVIEWED.factory_pin}],
        },
        "jobs": [{"id": 70, "run_id": 7, "run_attempt": 1, "head_sha": HEAD, "name": JOB_NAME,
                  "status": "completed", "conclusion": "success",
                  "steps": [{"name": step, "status": "completed", "conclusion": "success"}
                            for step in ("Set up job", *REVIEWED.steps)]}],
        "execution": {"run_id": 7, "run_attempt": 1, "commit": MERGE, "parents": [BASE, HEAD]},
        "callers": {source: {"commit": commit, "path": REVIEWED.caller_path, "mode": "100644", "text": caller}
                    for source, commit in (("base", BASE), ("head", HEAD), ("execution", MERGE))},
        "workflow": WORKFLOW.read_text(),
        "log": {"job_id": 70, "text": "".join(f"2026-12-29T00:00:00.0000000Z {line}\n" for line in lines)},
    }


def _assert_unverified(verdict, reason):
    assert reason in verdict.reasons
    assert not verdict.trusted and not verdict.credit
    assert {getattr(verdict, area) for area in AREAS} == {"unverified"}


def test_reviewed_identity_is_pinned():
    reviewed = Reviewed()
    assert f"expected={reviewed.caller_template_sha256}\n" in (PILOT / "check-source.sh").read_text()
    assert (reviewed.factory_pin, reviewed.workflow_sha256) == (
        "da39daa34f5b88aa803fbc828212c7a09b242c75",
        "1fe6590825eccd5e32ee3bb6302526102fd81ebac67067e936f6f84ab393b7ee",
    )
    assert reviewed.workflow_sha256 == hashlib.sha256(WORKFLOW.read_bytes()).hexdigest()

    def git(*args):
        return subprocess.check_output(["git", *args], cwd=ROOT, text=True).strip()

    path = WORKFLOW.relative_to(ROOT).as_posix()
    assert reviewed.workflow_ref == f"maxharris1/factory/{path}"
    pin = subprocess.run(["git", "cat-file", "-e", reviewed.factory_pin], cwd=ROOT)
    if pin.returncode == 1:
        assert git("rev-parse", "--is-shallow-repository") == "true"
    else:
        pin.check_returncode()
        assert git("rev-parse", f"{reviewed.factory_pin}:{path}") == git("hash-object", path)
    job, = yaml.safe_load(WORKFLOW.read_text())["jobs"].values()
    assert job["name"] == reviewed.job_name
    assert tuple(step["name"] for step in job["steps"]) == reviewed.steps
    for guard in (f"github.repository == '{reviewed.repo}'", f"number == {reviewed.pr} ",
                  f"github.head_ref == '{reviewed.head_ref}'", f"github.base_ref == '{reviewed.base_ref}'"):
        assert guard in job["if"]
    scripts = [job["steps"][-1]["run"], *(path.read_text() for path in PILOT.glob("*.sh"))]
    reported = set(re.findall(r"(?:echo|remove) (\w*(?:cleanup|teardown))\b", "\n".join(scripts)))
    assert {"daemon_cleanup", "probe_cleanup", "user_manager_cleanup"} <= reported <= set(_AREAS["cleanup"])


def _prefix_log(bundle, job=JOB_NAME):
    bundle["log"]["text"] = re.sub("^(?=2026)", f"{job}\tVerify\t", bundle["log"]["text"], flags=re.M)


@pytest.mark.parametrize("style", ["api", "gh"])
def test_accepts_exact_match_only(style):
    bundle = _bundle()
    if style == "gh":
        _prefix_log(bundle)
    verdict = verify(bundle, REVIEWED)
    assert verdict.reasons == () and verdict.trusted and verdict.credit
    assert [getattr(verdict, area) for area in AREAS] == ["passed"]*3
    _assert_unverified(verify(bundle), "callers.execution.text")


def _leaves(value, path=""):
    if isinstance(value, dict):
        for key, child in value.items():
            yield f"{path}{key}"
            yield from _leaves(child, f"{path}{key}.")
    elif isinstance(value, list) and len(value) == 1:
        yield from _leaves(value[0], f"{path}0.")


@pytest.mark.parametrize("path", list(_leaves(_bundle())))
def test_missing_identity_is_unverified(path):
    bundle = _bundle()
    _edit(bundle, path, None)
    verdict = verify(bundle, REVIEWED)
    assert any(reason.startswith(path) for reason in verdict.reasons)
    _assert_unverified(verdict, verdict.reasons[0])


@pytest.mark.parametrize("bundle", [None, [], "x", 1, {"run": [], "jobs": {}, "log": 3, "callers": "x"}])
def test_malformed_bundle_is_unverified(bundle):
    _assert_unverified(verify(bundle, REVIEWED), "run.id")


def _green_no_op(bundle):
    noop = "on: pull_request\njobs:\n  isolated:\n    steps:\n      - run: echo isolated_crm_trial=passed\n"
    for caller in bundle["callers"].values():
        caller["text"] = noop
    bundle["run"]["referenced_workflows"] = []


def _other_pin(bundle):
    _swap_callers(bundle, REVIEWED.factory_pin, "d"*40)
    bundle["run"]["referenced_workflows"] = [{"path": f"{REVIEWED.workflow_ref}@{'d'*40}", "sha": "d"*40}]


def _rerun(bundle):
    for record in (bundle["run"], bundle["jobs"][0], bundle["execution"]):
        record["run_attempt"] = 2


def _skipped(bundle):
    bundle["run"]["conclusion"] = bundle["jobs"][0]["conclusion"] = "skipped"


def _log_from_two_jobs(bundle):
    _prefix_log(bundle)
    _swap(bundle, "log.text", f"{JOB_NAME}\tVerify\t2026-12-29T00:00:00.0000000Z teardown=",
          "unrelated / other job\tVerify\t2026-12-29T00:00:00.0000000Z teardown=")


def _partly_prefixed_log(bundle):
    _swap(bundle, "log.text", "2026-12-29T00:00:00.0000000Z teardown=",
          f"{JOB_NAME}\tVerify\t2026-12-29T00:00:00.0000000Z teardown=")


def _keyed(path, /, **other):
    def change(bundle):
        *parents, last = path.split(".")
        for key in parents:
            bundle = bundle[key]
        only, = bundle[last]
        bundle[last] = {"0": only, "1": {**only, **other}}
    return change


def _step(**result):
    return lambda bundle: bundle["jobs"][0]["steps"][-1].update(result)


def _repeat_step(**result):
    return lambda bundle: bundle["jobs"][0]["steps"].append({**bundle["jobs"][0]["steps"][-1], **result})


def _set(path, value):
    return lambda bundle: _edit(bundle, path, value)


def _text(path, old, new):
    return lambda bundle: _swap(bundle, path, old, new)


@pytest.mark.parametrize("change, reason", [
    pytest.param(_green_no_op, "run.referenced_workflows.0.path", id="green-no-op"),
    pytest.param(_green_no_op, "callers.execution.text", id="green-no-op-caller"),
    pytest.param(lambda b: _swap_callers(b, "    uses:", "    if: always()\n    uses:"),
                 "callers.execution.text", id="caller-guard"),
    pytest.param(lambda b: _swap_callers(b, "permissions: {}", "permissions: write-all"),
                 "callers.execution.text", id="caller-permissions"),
    pytest.param(_text("workflow", " &&\n      github.run_attempt == '1'", ""), "workflow", id="workflow-guard"),
    pytest.param(_text("workflow", "permissions: {}", "permissions: write-all"), "workflow",
                 id="workflow-permissions"),
    pytest.param(lambda b: _swap_callers(b, "@" + REVIEWED.factory_pin, "@main"),
                 "callers.execution.pin", id="branch-ref"),
    pytest.param(_other_pin, "callers.execution.pin", id="other-pin"),
    pytest.param(_other_pin, "run.referenced_workflows.0.sha", id="other-pin-executed"),
    pytest.param(_set("run.referenced_workflows.0.path", PINNED.replace("maxharris1", "evil")),
                 "run.referenced_workflows.0.path", id="fork-workflow"),
    pytest.param(lambda b: b["run"]["referenced_workflows"].append({"path": "evil/x", "sha": "d"*40}),
                 "run.referenced_workflows.0.path", id="extra-workflow"),
    pytest.param(_skipped, "jobs.0.conclusion", id="skipped-job"),
    pytest.param(_set("jobs.0.conclusion", "failure"), "run.conclusion", id="conflicting-conclusions"),
    pytest.param(_set("pr.headRefOid", "d"*40), "run.head_sha", id="stale-head"),
    pytest.param(_set("pr.baseRefOid", "d"*40), "execution.parents", id="stale-base"),
    pytest.param(_rerun, "run.run_attempt", id="rerun"),
    pytest.param(_set("run.run_attempt", True), "run.run_attempt", id="boolean-attempt"),
    pytest.param(_set("run.event", "workflow_dispatch"), "run.event", id="event"),
    pytest.param(_set("run.head_repository.full_name", "evil/aut0-crm"), "run.head_repository.full_name", id="fork"),
    pytest.param(lambda b: _swap_callers(b, "synchronize", "opened", ["base"]), "callers.base.text",
                 id="conflicting-base"),
    pytest.param(lambda b: _swap_callers(b, "synchronize", "opened", ["head"]), "callers.head.text",
                 id="conflicting-head"),
    pytest.param(lambda b: _swap_callers(b, "synchronize", "opened", ["execution"]), "callers.execution.text",
                 id="conflicting-execution"),
    pytest.param(lambda b: _swap_callers(b, REVIEWED.factory_pin, "d"*40, ["base"]), "callers.base.pin",
                 id="conflicting-base-pin"),
    pytest.param(lambda b: _swap_callers(b, REVIEWED.factory_pin, "d"*40, ["head"]), "callers.head.pin",
                 id="conflicting-head-pin"),
    pytest.param(_set("callers.execution.mode", "120000"), "callers.execution.mode", id="symlink"),
    pytest.param(_set("callers.execution.commit", HEAD), "callers.execution.commit", id="head-as-execution"),
    pytest.param(_set("execution.commit", HEAD), "execution.commit", id="execution-is-head"),
    pytest.param(_set("execution.run_id", 8), "execution.run_id", id="execution-from-other-run"),
    pytest.param(_set("jobs.0.run_id", 8), "jobs.0.run_id", id="job-from-other-run"),
    pytest.param(_set("jobs.0.run_attempt", 2), "jobs.0.run_attempt", id="job-from-other-attempt"),
    pytest.param(lambda b: b["jobs"].append(b["jobs"][0]), "jobs.0.id", id="extra-job"),
    pytest.param(_keyed("jobs", id=71, conclusion="skipped"), "jobs.0.id", id="keyed-jobs"),
    pytest.param(_keyed("run.pull_requests", number=415), "run.pull_requests.0.number", id="keyed-pull-requests"),
    pytest.param(_keyed("run.referenced_workflows", path="evil/x"), "run.referenced_workflows.0.path",
                 id="keyed-workflows"),
    pytest.param(_step(conclusion="skipped"), "jobs.0.steps.conclusion", id="skipped-step"),
    pytest.param(_step(conclusion="failure"), "jobs.0.steps.conclusion", id="failed-step"),
    pytest.param(_step(conclusion=None), "jobs.0.steps.conclusion", id="step-without-conclusion"),
    pytest.param(_step(status="in_progress"), "jobs.0.steps.conclusion", id="unfinished-step"),
    pytest.param(lambda b: b["jobs"][0]["steps"].pop(), "jobs.0.steps", id="missing-step"),
    pytest.param(_repeat_step(), "jobs.0.steps", id="duplicate-step"),
    pytest.param(_repeat_step(conclusion="skipped"), "jobs.0.steps", id="conflicting-step"),
    pytest.param(_set("log.job_id", 71), "log.job_id", id="log-from-other-job"),
    pytest.param(_log_from_two_jobs, "log.job", id="line-from-other-job"),
    pytest.param(_partly_prefixed_log, "log.job", id="line-from-unnamed-job"),
    pytest.param(lambda b: _prefix_log(b, "other / job"), "log.job", id="every-line-from-other-job"),
    pytest.param(_text("log.text", "Z probe_cleanup=", "Z Complete job name: unrelated / other job\n"
                       "2026-12-29T00:00:00.0000000Z probe_cleanup="), "log.job_name", id="log-of-two-jobs"),
    pytest.param(_text("log.text", f"revision={HEAD}", f"revision={BASE}"), "log.revision", id="log-revision"),
    pytest.param(_text("log.text", f"Uses: {PINNED}", "Uses: evil/x@main"), "log.uses", id="log-workflow"),
    pytest.param(_text("log.text", "name: isolated /", "name: other /"), "log.job_name", id="log-job-name"),
    pytest.param(_text("log.text", "isolated_crm_trial=passed", ""), "log.isolated_crm_trial", id="no-trial-result"),
])
def test_rejects_substituted_proof(change, reason):
    bundle = _bundle()
    change(bundle)
    _assert_unverified(verify(bundle, REVIEWED), reason)


@pytest.mark.parametrize("old, new, cleanup", [
    ("Z user_manager_cleanup=stopped\n", "Z \n", "unverified"),
    ("Z teardown=stopped\n", "Z \n", "unverified"),
    ("Z teardown=stopped\n", "Z xteardown=stopped\n", "unverified"),
    ("teardown=stopped", "teardown=failed", "failed"),
    ("daemon_empty=yes", "daemon_empty=no", "failed"),
    ("Z daemon_cleanup=stopped\n", "Z \n", "unverified"),
    ("daemon_cleanup=stopped", "daemon_cleanup=failed", "failed"),
    ("Z probe_cleanup=removed\n", "Z \n", "unverified"),
    ("probe_volume_cleanup=absent", "probe_volume_cleanup=failed", "failed"),
])
def test_incomplete_teardown_gets_no_credit(old, new, cleanup):
    bundle = _bundle()
    _swap(bundle, "log.text", old, new)
    verdict = verify(bundle, REVIEWED)
    assert verdict.trusted and verdict.cleanup == cleanup and not verdict.credit


def _failed_run(old, new):
    bundle = _bundle()
    bundle["run"]["conclusion"] = bundle["jobs"][0]["conclusion"] = "failure"
    _step(conclusion="failure")(bundle)
    _swap(bundle, "log.text", "isolated_crm_trial=passed", "")
    _swap(bundle, "log.text", old, new)
    return bundle


@pytest.mark.parametrize("conclusion", ["failure", "skipped"])
def test_failed_run_keeps_its_diagnosis(conclusion):
    bundle = _failed_run("daemon_cleanup=stopped", "daemon_cleanup=failed")
    _step(conclusion=conclusion)(bundle)
    verdict = verify(bundle, REVIEWED)
    assert verdict.trusted and not verdict.credit
    assert [getattr(verdict, area) for area in AREAS] == ["passed", "passed", "failed"]


@pytest.mark.parametrize("google, regression", [("passed", "failed"), ("blocked", "unverified")])
def test_regression_that_never_reported(google, regression):
    bundle = _failed_run("google_390=passed", f"google_390={google}")
    _swap(bundle, "log.text", "reseed_rows=6", "")
    verdict = verify(bundle, REVIEWED)
    assert verdict.trusted and verdict.regression == regression and not verdict.credit


def _copy_cli_pinned_to_synthetic_caller(root, source):
    digest = Reviewed().caller_template_sha256
    assert source.count(digest) == 1
    (root / "lib").mkdir()
    (root / "lib/__init__.py").touch()
    (root / "lib/isolated_proof.py").write_text(source.replace(digest, REVIEWED.caller_template_sha256))


def test_cli_reports_areas_separately(tmp_path):
    source = (ROOT / "lib/isolated_proof.py").read_text()
    imported = {name.name for node in ast.walk(ast.parse(source)) if isinstance(node, ast.Import)
                for name in node.names}
    imported |= {node.module for node in ast.walk(ast.parse(source)) if isinstance(node, ast.ImportFrom)}
    assert imported <= {"__future__", "dataclasses", "hashlib", "json", "re", "sys"}

    _copy_cli_pinned_to_synthetic_caller(tmp_path, source)
    path = tmp_path / "bundle.json"

    def run(content, cwd=tmp_path, args=(str(path),)):
        path.write_text(content)
        result = subprocess.run([sys.executable, "-m", "lib.isolated_proof", *args], cwd=cwd,
                                env={"PATH": "/usr/bin:/bin"}, capture_output=True, text=True)
        assert result.stderr == ""
        return result.returncode, result.stdout.splitlines()

    good = json.dumps(_bundle())
    assert run(good) == (0, ["provenance=trusted", "scenario=passed", "regression=passed", "cleanup=passed",
                             "credit=yes"])
    failed = json.dumps(_failed_run("google_390=passed", "google_390=failed"))
    assert run(failed) == (1, ["provenance=trusted", "scenario=failed", "regression=passed", "cleanup=passed",
                               "credit=no"])
    unverified = ["scenario=unverified", "regression=unverified", "cleanup=unverified", "credit=no"]
    code, lines = run(good, cwd=ROOT)
    assert code == 1 and lines[0] == "provenance=unverified" and lines[-4:] == unverified
    assert lines[1:-4] == [f"reason=callers.{source}.text" for source in ("base", "head", "execution")]
    other_job = json.dumps([dict(_bundle()["jobs"][0], id=71, conclusion="skipped")])
    repeated = f'{{"jobs": {other_job}, {good[1:]}'
    assert json.loads(repeated) == json.loads(good)
    for content, args in (("{", (str(path),)), ("["*100_000, (str(path),)), (repeated, (str(path),)),
                          (good, (str(tmp_path / "none"),)), (good, ())):
        assert run(content, args=args) == (2, ["provenance=unverified", "reason=bundle", *unverified])
