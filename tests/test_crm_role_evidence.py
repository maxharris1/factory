"""CRM proof runs in a separate VM on one approved PR. Neither bot can award QA."""
from dataclasses import replace
import hashlib
from pathlib import Path
import subprocess

import pytest
import yaml

from lib.brief import render_brief
from lib.brief.cloud_dev import render_cloud_build_brief, render_cloud_fix_brief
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
    assert marker not in brief(job(pr="415"))
    assert marker not in brief(job(repo="owner/elsewhere"))
    if action == "plan":
        assert marker not in brief(job())
        return
    body = brief(job())
    assert marker in body and "post-review QA" in body
    if action == "review":
        assert "independent GET" in body
    else:
        render = render_cloud_build_brief if action == "build" else render_cloud_fix_brief
        assert "hosted proof pending" in render(job(), _factory(), _targets()).text
        assert marker not in render(job(pr="415"), _factory(), _targets()).text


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
