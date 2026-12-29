"""The one-shot CRM trial cannot run on PRs or accept a caller-supplied checkout."""
from pathlib import Path
import re
import subprocess

import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github/workflows/crm-verification.yml"
PILOT = ROOT / "scripts/crm_pilot"


def test_manual_hosted_trial_has_no_caller_inputs_or_secrets():
    text = WORKFLOW.read_text()
    data = yaml.safe_load(text)
    assert data[True] == {"workflow_dispatch": None}
    assert data["permissions"] == {}
    assert list(data["jobs"]) == ["prove"]
    prove = data["jobs"]["prove"]
    assert prove["runs-on"] == "ubuntu-24.04"
    assert "github.ref == 'refs/heads/main'" in prove["if"]
    assert "github.repository == 'maxharris1/factory'" in prove["if"]
    assert "environment" not in prove and "permissions" not in prove
    assert "secrets." not in text and "github.token" not in text.lower()
    assert "sudo -u crmproof env -i" in text
    for step in prove["steps"]:
        assert "uses" not in step
        assert 'test "$RUNNER_KIND" = github-hosted' in step["run"]
        subprocess.run(["bash", "-n"], input=step["run"], text=True, check=True)


def test_pilot_is_pinned_and_checks_teardown():
    script = (PILOT / "prove.sh").read_text()
    exercise = (PILOT / "exercise.sh").read_text()
    revision, = re.findall(r"^revision=([a-f0-9]{40})$", script, re.MULTILINE)
    assert revision in exercise
    assert 'aut0-code/aut0-crm.git "$revision"' in script
    assert "dockerd-rootless.sh" in script
    assert "teardown=stopped" in script
    assert script.count("\nempty_daemon\n") == 2
    for path in PILOT.glob("*.sh"):
        subprocess.run(["bash", "-n", str(path)], check=True)
    assert "db reset --local" in exercise
    assert "edge-check.mjs" in exercise
    assert "scripts/check-local-crm.sh" in script


def test_hosted_rootless_launcher_verified_before_it_can_run():
    steps = yaml.safe_load(WORKFLOW.read_text())["jobs"]["prove"]["steps"]
    setup, launch = (step["run"] for step in steps)
    assert "docker-ce-rootless-extras" not in setup
    assert "fuse-overlayfs rootlesskit" in setup
    assert "sudo chmod 700 /home/crmproof" in setup
    assert "raw.githubusercontent.com/moby/moby/v28.0.4/contrib/dockerd-rootless.sh" in launch
    assert re.search(r"[0-9a-f]{64}  bin/dockerd-rootless.sh' [|] sha256sum -c -", launch)
    markers = [
        "sudo -u crmproof env -i", "curl --fail", "sha256sum -c -",
        "chmod 700 bin/dockerd-rootless.sh", 'export PATH="$HOME/bin:$PATH"', "bash factory/scripts/crm_pilot/prove.sh",
    ]
    assert [launch.index(m) for m in markers] == sorted(launch.index(m) for m in markers)
