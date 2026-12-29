"""The one-shot CRM trial cannot run on PRs or accept a caller-supplied checkout."""
import os
from pathlib import Path
import re
import shutil
import struct
import subprocess
import sys

import pytest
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
                           ("connection refused", "network"), ("OCI runtime create failed", "runtime"),
                           ("failed to create docker network", "container-network"),
                           ("invalid mount config", "mount"), ("SQLSTATE 40001", "database"),
                           ("error running container", "container"), ("private", "unclassified")):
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
        assert (tmp_path / "stack.exit").read_text() == "0\n"
        assert (tmp_path / "stack.log").read_text().split() == [
            "--no-install", "supabase", *args, "--exclude",
            "studio,postgres-meta,imgproxy,logflare,vector,supavisor",
        ]
        env["PILOT_NPX"] = "/bin/false"
        assert run(*args).returncode == 1
        assert (tmp_path / "stack.exit").read_text() == "1\n"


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
    docker.write_text("""#!/bin/sh
if [ "$1" = info ]; then echo rootless; exit; fi
echo "$@" >> "$HOME/calls"
case "$1:$FAULT" in
  volume:volcreate) echo "get PRIVATE: no such volume" >&2; exit 1 ;;
  volume:volcleanup) if [ "$2" = rm ]; then echo "PRIVATE volume is in use" >&2; exit 1; fi ;;
  create:volcopy) echo "copying PRIVATE to volumes/PRIVATE/_data: overlay2 xattr: invalid argument" >&2; exit 1 ;;
  pull:pull) echo "rate limit PRIVATE" >&2; exit 1 ;;
  image:tag) echo "PRIVATE" >&2; exit 1 ;;
  create:create) echo "OCI runtime PRIVATE" >&2; exit 125 ;;
  start:start) echo "PRIVATE" >&2; exit 1 ;;
  inspect:start) echo "PRIVATE cgroup" ;;
  wait:wait) echo "PRIVATE" >&2; exit 124 ;;
  wait:invalid) echo "PRIVATE" ;;
  wait:range) echo 300 ;;
  wait:exit) echo 127 ;;
  logs:exit) echo "PRIVATE exec /bin/true" ;;
  wait:*) echo "PRIVATE warning" >&2; echo 0 ;;
  rm:cleanup) echo "PRIVATE" >&2; exit 1 ;;
  rm:create|rm:volcreate|rm:volcopy) echo "no such container PRIVATE" >&2; exit 1 ;;
  *) echo PRIVATE ;;
esac
""")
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
        result = subprocess.run(cmd, env=env, check=True, capture_output=True, text=True)
        assert "PRIVATE" not in result.stdout + result.stderr
        assert result.stdout.splitlines()[-8:] == [
            "probe_volume_rc=0", "probe_create_rc=0", "probe_start_rc=0", "probe_wait_rc=0",
            "probe_exit=0", "probe_cleanup=removed", "probe_volume_cleanup=removed", "container_probe=passed",
        ]
        expected = []
        for tag, digest in rows:
            assert re.fullmatch(r"sha256:[a-f0-9]{64}", digest)
            source = f"ghcr.io/supabase/{tag.split(':')[0]}@{digest}"
            expected += [f"pull --platform linux/amd64 {source}", f"image tag {source} ghcr.io/supabase/{tag}"]
        postgres = next(digest for tag, digest in rows if tag.startswith("postgres:"))
        calls = tmp_path / "calls"
        actual = calls.read_text().splitlines()
        name = actual[len(expected)].split()[-1]
        assert re.fullmatch("crm-probe-[0-9a-f-]{36}", name)
        expected += [
            f"volume create {name}",
            f"create --name {name} --pull=never --network=none --read-only --cap-drop ALL "
            f"--mount type=volume,src={name},dst=/var/lib/postgresql/data "
            f"--entrypoint /bin/true ghcr.io/supabase/postgres@{postgres}",
            f"start {name}", f"wait {name}", f"rm -fv {name}", f"volume rm {name}",
        ]
        assert actual == expected
        for fault, markers in [
            ("pull", ["stack=rate-limit"]), ("tag", ["image_tag=failed"]),
            ("volcreate", ["probe_volume_rc=1", "probe_cleanup=absent", "probe_volume_cleanup=absent"]),
            ("volcopy", ["probe_volume_rc=0", "probe_create_rc=1", "probe_error=volume", "probe_cleanup=absent"]),
            ("volcleanup", ["probe_exit=0", "probe_cleanup=removed", "probe_volume_cleanup=failed"]),
            ("create", ["probe_create_rc=125", "stack=runtime", "probe_cleanup=absent"]),
            ("start", ["probe_start_rc=1", "probe_error=cgroup-or-session"]),
            ("wait", ["probe_wait_rc=124"]),
            ("exit", ["probe_wait_rc=0", "probe_exit=127", "probe_error=entrypoint"]),
            ("invalid", ["probe_exit=unconfirmed"]),
            ("range", ["probe_exit=unconfirmed"]),
            ("cleanup", ["probe_exit=0", "probe_cleanup=failed"]),
        ]:
            calls.write_text("")
            r = subprocess.run(cmd, env={**env, "FAULT": fault}, capture_output=True, text=True)
            assert r.returncode and all(x in r.stdout.splitlines() for x in markers)
            assert "PRIVATE" not in r.stdout + r.stderr and "container_probe=passed" not in r.stdout
            commands = calls.read_text().splitlines()
            actions = [line.split()[0] for line in commands]
            if fault in {"pull", "tag"}:
                assert actions == (["pull"] if fault == "pull" else ["pull", "image"])
                continue
            assert "container_probe=failed" in r.stdout and actions.count("rm") == 1
            assert sum(line.startswith("volume rm crm-probe-") for line in commands) == 1
            assert actions.count("create") == int(fault != "volcreate")
            assert actions.count("start") == int(fault not in {"volcreate", "volcopy", "create"})
            assert actions.count("wait") == int(fault not in {"volcreate", "volcopy", "create", "start"})
            if fault not in {"volcreate", "volcopy", "create", "cleanup"}:
                assert "probe_cleanup=removed" in r.stdout.splitlines()
            if fault not in {"volcreate", "volcleanup"}:
                assert "probe_volume_cleanup=removed" in r.stdout.splitlines()



def test_boot_report_limits_output_to_known_service_milestones(tmp_path, monkeypatch):
    import socket
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    monkeypatch.chdir(runtime)
    log = tmp_path / "log"
    log.write_text("Starting database...\nInitialising schema...\nApplying migration PRIVATE\nStopping containers...")
    docker = tmp_path / "docker"
    docker.write_text("""#!/bin/sh
[ "$1" = events ] || exit 2
[ "$4" = --until ] || exit 2
case "$5" in *.[0-9][0-9][0-9][0-9][0-9][0-9][0-9][0-9][0-9]) ;; *) exit 1 ;; esac
case "$*" in *"label=com.supabase.cli.project=atomic-crm-e2e-lane-4 "*) ;; *) exit 1 ;; esac
[ ! -f "$HOME/error" ] || { echo PRIVATE >&2; exit 1; }
echo "create supabase_db_atomic-crm-e2e-lane-4"
echo "start supabase_db_atomic-crm-e2e-lane-4"
echo "health_status: healthy supabase_db_atomic-crm-e2e-lane-4"
echo "die supabase_db_atomic-crm-e2e-lane-4"
echo "start supabase_storage_atomic-crm-e2e-lane-4"
echo "create supabase_kong_atomic-crm-e2e-lane-4"
echo "start supabase_auth_atomic-crm-e2e-lane-6"
echo "::error::PRIVATE"
""")
    docker.chmod(0o700)
    env = {"HOME": str(tmp_path), "PATH": f"{tmp_path}:/usr/bin:/bin",
           "DOCKER_HOST": f"unix://{runtime}/docker.sock"}
    def report():
        r = subprocess.run(["bash", PILOT / "boot-status.sh", log], env=env,
                           check=True, text=True, capture_output=True)
        assert not r.stderr and "PRIVATE" not in r.stdout
        return r.stdout.splitlines()
    assert report() == ["supabase_start=unconfirmed", "boot_phase=migration", "service_events=unavailable"]
    with socket.socket(socket.AF_UNIX) as sock:
        sock.bind("docker.sock")
        (tmp_path / "stack.exit").write_text("1\n")
        assert report() == [
            "supabase_start=failed", "boot_phase=migration", "service_db=healthy", "service_kong=created",
            "service_auth=unobserved", "service_rest=unobserved", "service_inbucket=unobserved",
            "service_realtime=unobserved", "service_storage=started", "service_edge_runtime=unobserved",
        ]
        (tmp_path / "error").touch()
        log.write_text("Starting database...\n")
        (tmp_path / "stack.exit").write_text("0\n")
        assert report() == ["supabase_start=passed", "boot_phase=database", "service_events=unavailable"]


def test_manager_lifetime_is_scoped_to_disposable_account():
    launch = yaml.safe_load(WORKFLOW.read_text())["jobs"]["prove"]["steps"][1]["run"]
    assert 'test "$(stat -fc %T /sys/fs/cgroup)" = cgroup2fs' in launch
    assert 'proof_uid=$(id -u crmproof)' in launch
    assert "enable-linger" not in launch
    assert launch.index('sudo systemctl start "$manager"') < launch.index("sudo -u crmproof env -i")
    # Exercise the actual outer trap without sudo or a user manager.
    script = launch[launch.index('manager="user@'):launch.index('sudo -u crmproof env -i')]
    fake = """
set -eu
proof_uid=12345
sudo() {
  echo "$*"
  if [[ $2 == stop ]]; then return "$stop_rc"; fi
}
"""
    for pilot_rc, stop_rc in [(0, 0), (7, 0), (0, 1)]:
        result = subprocess.run(["bash"], input=fake + script + f"exit {pilot_rc}",
                                env={"stop_rc": str(stop_rc)}, text=True, capture_output=True)
        assert result.returncode == (pilot_rc or stop_rc)
        assert "systemctl stop user@12345.service user-runtime-dir@12345.service" in result.stdout
        assert ("isolated_crm_trial=passed" in result.stdout) == (result.returncode == 0)


def test_daemon_requires_user_bus_and_delegation_before_pulls(tmp_path, monkeypatch):
    import socket
    script = (PILOT / "prove.sh").read_text()
    assert '[[ ! -r /var/run/docker.sock && ! -w /var/run/docker.sock ]]' in script
    assert 'session=/run/user/$(id -u)' in script
    # Run the script from its first line, without the account checks only the hosted VM can pass.
    launch = (script[:script.index('[[ $(id -un)')]
              + script[script.index('export DOCKER_HOST='):script.index('export SUPABASE_INTERNAL_IMAGE_REGISTRY')])
    launch = launch.replace('session=/run/user/$(id -u)', 'session=$HOME')
    stub = """#!/bin/bash
set -eu
cmd=${0##*/}
echo "PRIVATE $cmd $HOME" >&2
if [[ -n $fault && "$cmd $* " == *"$fault"* ]]; then exit 1; fi
if [[ $cmd == docker ]]; then
  [[ $XDG_RUNTIME_DIR == "$HOME/runtime" && -z ${DBUS_SESSION_BUS_ADDRESS:-} ]]
  case "$*" in
    *SecurityOptions*) echo rootless ;;
    *CgroupDriver*) echo "$driver" ;;
    *DockerRootDir*) echo "$root_dir" ;;
    *Driver*) echo "$storage" ;;
  esac
  exit 0
fi
case "$cmd $*" in
  "getfacl -cpd $HOME") echo "$home_acl"; exit ;;
  "getfacl -cpd $HOME/docker-data") [[ -e stripped ]] || echo "$home_acl"; echo "$kept_acl"; exit ;;
  "getfacl -cpa $HOME/docker-data") echo user::rwx; [[ ! -e stripped ]] || echo "$access_drift"; exit ;;
  "setfacl -k $HOME/docker-data") touch stripped; exit "$acl_rc" ;;
  *facl*) exit 2 ;;
esac
[[ $XDG_RUNTIME_DIR == "$HOME" && $DBUS_SESSION_BUS_ADDRESS == "unix:path=$HOME/bus" ]]
echo "$cmd $*" >>calls
case "$cmd $*" in
  "busctl --user "*) exit "$bus_rc" ;;
  "systemctl --user show "*) echo "$delegate" ;;
  "systemctl --user stop "*) exit "$stop_rc" ;;
esac
"""
    for command in ("docker", "systemctl", "systemd-run", "busctl", "getfacl", "setfacl"):
        (tmp_path / command).write_text(stub)
        (tmp_path / command).chmod(0o700)
    tmp_path.chmod(0o700)
    (tmp_path / "runtime").mkdir()
    monkeypatch.chdir(tmp_path)
    env = {"HOME": str(tmp_path), "PATH": f"{tmp_path}:/usr/bin:/bin", "XDG_RUNTIME_DIR": str(tmp_path / "runtime"),
           "driver": "systemd 2", "delegate": "yes", "bus_rc": "0", "stop_rc": "0", "acl_rc": "0",
           "home_acl": "user:PRIVATE:---", "kept_acl": "", "access_drift": "", "storage": "overlay2",
           "root_dir": str(tmp_path / "docker-data"), "fault": ""}
    data_root = tmp_path / "docker-data"
    before_daemon = {"bus_rc", "acl_rc", "kept_acl", "access_drift", "existing"}
    # Each failed query must stop the run at its last fixed label, never a guessed one.
    late_faults = {
        f"getfacl -cpd {tmp_path} ": "home_default_acl=failed", "is-active": "daemon_error=startup",
        "SecurityOptions": "delegation=enabled", "CgroupDriver": "delegation=enabled",
        "DockerRootDir": "cgroup_driver=systemd-v2", "{{.Driver}}": "storage_driver=failed",
        "docker ps": "storage_driver=overlay2", "docker volume ls": "storage_driver=overlay2",
    }
    with socket.socket(socket.AF_UNIX) as bus, socket.socket(socket.AF_UNIX) as daemon:
        bus.bind("bus")
        daemon.bind("runtime/docker.sock")
        for override in ({}, {"bus_rc": "1"}, {"delegate": "no"}, {"driver": "none 2"}, {"stop_rc": "1"},
                         {"acl_rc": "127"}, {"kept_acl": "user:PRIVATE:---"}, {"access_drift": "user:PRIVATE:rwx"},
                         {"existing": "directory"}, {"existing": "symlink"}, {"root_dir": "/PRIVATE"},
                         {"fault": f"getfacl -cpd {tmp_path}/docker-data"}, *({"fault": fault} for fault in late_faults)):
            (tmp_path / "calls").write_text("")
            (tmp_path / "stripped").unlink(missing_ok=True)
            if data_root.is_symlink():
                data_root.unlink()
            elif data_root.exists():
                data_root.rmdir()
            if override.get("existing") == "directory":
                data_root.mkdir()
            elif override.get("existing") == "symlink":
                data_root.symlink_to(tmp_path / "runtime")
            result = subprocess.run(["bash", "-eu"], input=launch, env=env | override,
                                    capture_output=True, text=True)
            assert bool(result.returncode) == bool(override), result.stdout
            assert result.stderr == "" and "PRIVATE" not in result.stdout and str(tmp_path) not in result.stdout
            calls = (tmp_path / "calls").read_text()
            labels = [line for line in result.stdout.splitlines() if line != "daemon_cleanup=stopped"]
            fault = override.get("fault", "")
            if before_daemon & override.keys() or fault.endswith("docker-data"):
                assert "systemd-run" not in calls and "data_root=private" not in result.stdout
                assert "bus_rc" in override or labels[-1] == "data_root=failed"
                continue
            if fault:
                assert labels[-1] == late_faults[fault]
                assert calls.endswith("systemctl --user stop crmproof-docker.service\n") == ("systemd-run" in calls)
                continue
            assert "data_root=private\nhome_default_acl=present\n" in result.stdout
            assert ("storage_driver=overlay2" in result.stdout) == (not {"delegate", "driver", "root_dir"} & override.keys())
            assert "systemd-run --user --quiet --unit=crmproof-docker.service --property=Delegate=yes" in calls
            assert "-- /usr/bin/env -i HOME=" in calls
            assert (f"--host=unix://{tmp_path}/runtime/docker.sock --exec-opt native.cgroupdriver=systemd "
                    f"--data-root={data_root}\n") in calls
            assert calls.endswith("systemctl --user stop crmproof-docker.service\n")
            assert ("daemon_cleanup=failed" in result.stdout) == ("stop_rc" in override)


@pytest.mark.skipif(sys.platform != "linux", reason="POSIX ACLs and user namespaces are Linux kernel features")
def test_inherited_default_acl_breaks_volume_copy_in_user_namespace(tmp_path):
    home, volume = tmp_path / "home", tmp_path / "volume"
    home.mkdir()
    # Name the caller's own IDs: a worker's namespace may map no others. The child below maps none.
    # Write the kernel's ACL format (version 2, then tag, permissions and ID) so no ACL tools are needed.
    name, any_id = "system.posix_acl_default", 0xFFFFFFFF
    entries = [(0x01, 7, any_id), (0x02, 0, os.getuid()), (0x04, 0, any_id), (0x08, 0, os.getgid()),
               (0x10, 0, any_id), (0x20, 0, any_id)]
    os.setxattr(home, name, struct.pack("<I", 2) + b"".join(struct.pack("<HHI", *entry) for entry in entries))
    # Docker copies the image data directory's xattrs onto the new volume from inside its namespace.
    copy = ("import os,sys; name,source,target=sys.argv[1:]\n"
            "if name in os.listxattr(source): os.setxattr(target, name, os.getxattr(source, name))")
    for root, strip in (("inherited", False), ("private", True)):
        data = home / root
        data.mkdir(mode=0o700)
        assert name in os.listxattr(data)
        if strip and shutil.which("setfacl"):
            subprocess.run(["setfacl", "-k", data], check=True)
        elif strip:
            os.removexattr(data, name)
        image = data / "image"
        image.mkdir()
        volume.mkdir(exist_ok=True)
        result = subprocess.run(["unshare", "--user", sys.executable, "-c", copy, name, image, volume],
                                capture_output=True, text=True)
        assert (result.returncode == 0) == strip, result.stderr
        assert ("[Errno 22] Invalid argument" in result.stderr) == (not strip), result.stderr


def test_failed_supabase_operation_is_classified_from_its_own_error(tmp_path):
    log = tmp_path / "stack.log"
    exit_file = tmp_path / "stack.exit"
    exit_file.write_text("1\n")
    env = {"HOME": str(tmp_path), "PATH": "/usr/bin:/bin"}

    def report():
        r = subprocess.run(["bash", PILOT / "boot-status.sh", log], env=env, check=True,
                           text=True, capture_output=True)
        assert not r.stderr
        lines = r.stdout.splitlines()
        assert lines[-1] == "service_events=unavailable"
        return lines[:-1]

    failed = ["supabase_start=failed", "boot_phase=database"]
    prefix = "Starting database...\n::error::PRIVATE permission denied\n"
    create = "failed to create docker container: Error response from daemon: "
    start = 'failed to start docker container "PRIVATE": '
    for msg, op, cause in [
        (create + "port is already allocated", "create", "port-busy"),
        (create + "unable to derive IP for host-gateway", "create", "host-gateway"),
        (create + "No such image: PRIVATE", "create", "image-missing"),
        (create + "invalid mount config", "create", "mount"),
        (create + "network PRIVATE not found", "create", "network"),
        (create + "client version is too old", "create", "api-version"),
        (create + "PRIVATE", "create", "unknown"),
        (start + "userland proxy: bind: address already in use", "start", "port-busy"),
        (start + "RootlessKit port driver failed", "start", "port-forwarder"),
        (start + "systemd cgroup failure", "start", "cgroup-session"),
        (start + "AppArmor denial", "start", "security-profile"),
        (start + "failed to create task", "start", "runtime"),
        ("error running container: exit 1", "run", "process-exit"),
    ]:
        log.write_text(prefix + msg + "\n::warning::PRIVATE\n" + start + "disk quota exceeded\n")
        assert report() == failed + [f"container_op={op}", f"container_cause={cause}"]

    daemon = tmp_path / "daemon.log"
    daemon.write_text('Handler for DELETE /containers/PRIVATE returned error: mount failed\n'
                      'Handler for POST /v1.47/containers/PRIVATE/start returned error: '
                      'setup network PRIVATE: operation not permitted\n')
    log.write_text(prefix + start + "mount PRIVATE: read-only file system\n")
    assert report() == failed + ["container_op=start", "container_cause=mount", "container_detail=read-only",
                                 "daemon_op=start", "daemon_cause=network", "daemon_detail=permission"]
    daemon.write_text('Handler for POST /v1.47/containers/create?name=PRIVATE returned error: '
                      'volume PRIVATE: invalid argument\n')
    log.write_text(prefix)
    assert report() == failed + ["daemon_op=create", "daemon_cause=volume", "daemon_detail=invalid-argument"]
    exit_file.write_text("0\n")
    assert report() == ["supabase_start=passed", "boot_phase=database"]
