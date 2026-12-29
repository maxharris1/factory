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


def test_private_stack_diagnostics_are_bounded(tmp_path):
    proof = tmp_path / "proof"
    log = tmp_path / "log"
    proof.write_text("failure=boot:exited\napp=http://127.0.0.1:5179/ 000\n"
                     "api_health=http://127.0.0.1:54421/auth/v1/health 200\n"
                     "stage=untrusted\ninvalid-secret=redact")
    for message, label in (("x509: invalid", "tls"), ("no space left on device", "disk"),
                           ("permission denied", "permission"), ("unhealthy", "unhealthy"),
                           ("rate limit", "rate-limit"), ("failed to resolve reference", "image-pull"),
                           ("connection refused", "network"), ("private", "unclassified")):
        log.write_text(message + "\ninvalid-secret=redact\n::warning::private\n")
        result = subprocess.run(["bash", PILOT / "diagnose.sh", proof, log], check=True,
                                capture_output=True, text=True)
        assert result.stdout.splitlines() == [
            "startup=boot-exited", "api_ready=yes", "app_ready=unconfirmed", f"stack={label}",
        ]
        assert result.stderr == ""


def test_stack_launcher_only_narrows_pinned_start(tmp_path):
    import socket
    wrapper = PILOT / "bin" / "npx"
    stack = tmp_path / ".supabase-e2e/supabase"
    stack.mkdir(parents=True)
    config = stack / "config.toml"
    db = tmp_path / "docker.sock"
    env = {"HOME": str(tmp_path), "PILOT_NPX": "/bin/echo", "CRM_PILOT_ROOT": str(tmp_path),
           "FACTORY_LANE_SLOT": "4", "DOCKER_HOST": f"unix://{db}"}
    def run(*args):
        return subprocess.run([wrapper, "--no-install", "supabase", *args],
                              env=env, cwd=tmp_path, capture_output=True, text=True)
    for args in [("stop", "--no-backup"), ("db", "reset", "--local")]:
        assert run(*args).stdout.strip().split() == ["--no-install", "supabase", *args]
    args = ("start", "--workdir", ".supabase-e2e")
    with socket.socket(socket.AF_UNIX) as sock:
        sock.bind(str(db))
        config.write_text('project_id = "other"\n')
        assert run(*args).returncode
        config.write_text('project_id = "atomic-crm-e2e-lane-4"\n')
        result = run(*args)
        assert (result.returncode, result.stdout, result.stderr) == (0, "", "")
        assert (tmp_path / "stack.log").read_text().split() == [
            "--no-install", "supabase", *args, "--exclude",
            "studio,postgres-meta,imgproxy,logflare,vector,supavisor",
        ]


def test_isolated_images_are_pinned_and_scoped(tmp_path, monkeypatch):
    import socket
    launcher = (PILOT / "prove.sh").read_text()
    assert launcher.index("export SUPABASE_INTERNAL_IMAGE_REGISTRY=ghcr.io") < launcher.index("prepare-images.sh")
    assert launcher.index("prepare-images.sh") < launcher.index("scripts/check-local-crm.sh")
    rows = [line.split() for line in (PILOT / "images.lock").read_text().splitlines()]
    assert len(rows) == 8
    assert {tag.split(":")[0] for tag, _ in rows} == {
        "edge-runtime", "gotrue", "kong", "mailpit", "postgres", "postgrest", "realtime", "storage-api",
    }
    docker = tmp_path / "docker"
    docker.write_text('#!/bin/sh\nif [ "$1" = info ]; then echo rootless; exit; fi\n'
                      'echo "$@" >> "$HOME/calls"\n'
                      'if [ -f "$HOME/fail" ]; then echo "rate limit PRIVATE" >&2; exit 1; fi\n')
    docker.chmod(0o700)
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    daemon = runtime / "docker.sock"
    env = {"HOME": str(tmp_path), "PATH": f"{tmp_path}:/usr/bin:/bin", "DOCKER_HOST": f"unix://{daemon}",
           "SUPABASE_INTERNAL_IMAGE_REGISTRY": "ghcr.io"}
    with socket.socket(socket.AF_UNIX) as sock:
        # A deep CI temp directory can exceed the Unix socket path limit.
        monkeypatch.chdir(runtime)
        sock.bind(daemon.name)
        cmd = ["bash", PILOT / "prepare-images.sh"]
        subprocess.run(cmd, env=env, check=True)
        expected = []
        for tag, digest in rows:
            assert re.fullmatch(r"sha256:[a-f0-9]{64}", digest)
            source = f"ghcr.io/supabase/{tag.split(':')[0]}@{digest}"
            expected += [f"pull --platform linux/amd64 {source}", f"image tag {source} ghcr.io/supabase/{tag}"]
        assert (tmp_path / "calls").read_text().splitlines() == expected
        (tmp_path / "fail").touch()
        failed = subprocess.run(cmd, env=env, capture_output=True, text=True)
        assert failed.returncode and "stack=rate-limit" in failed.stdout
        assert "PRIVATE" not in failed.stdout + failed.stderr
