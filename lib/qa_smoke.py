from __future__ import annotations

import contextlib
import io
import json
import os
import shlex
import shutil
import subprocess
import tarfile
import tempfile
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from functools import cached_property
from pathlib import Path
from typing import BinaryIO

from lib import qa_evidence, qa_runners
from lib.factory_md import QaConfig, parse_factory_md
from lib.machines_yml import MachinesConfig
from lib.orch_yml import OrchConfig, QaStorage
from lib.qa_runners import local_docker
from lib.qa_storage import BUNDLE_NAME, RESULT_NAME, lane_prefix


@dataclass(frozen=True)
class Check:
    name: str
    ok: bool
    detail: str

    def line(self) -> str:
        return f"{'ok' if self.ok else 'fail'} {self.name}: {self.detail}"


@dataclass(frozen=True)
class _Target:
    config: OrchConfig
    repo: str
    runner: str
    machines: MachinesConfig | None = None

    @cached_property
    def backend(self) -> qa_runners.Runner:
        return qa_runners.create_for_host(self.runner, self.machines)

    def project(self) -> tuple[str, QaStorage]:
        for project in self.config.projects:
            if project.repo.lower() == self.repo.lower():
                if project.qa_storage is None:
                    raise ValueError(f"{project.repo} has no qa_storage entry in orch.yml")
                return project.repo, project.qa_storage
        raise ValueError(f"{self.repo} is not in orch.yml projects")


def _project(target: _Target) -> str:
    return str(target.project()[1].evidence_root)


def _runner(target: _Target) -> str:
    try:
        version = target.backend.ping()
    except (KeyError, qa_runners.LaunchError) as exc:
        raise ValueError(str(exc.args[0]) if exc.args else type(exc).__name__) from None
    return f"{target.runner} {version}"


def _evidence_root(target: _Target) -> str:
    root = target.project()[1].evidence_root
    if not root.exists():
        raise ValueError(f"{root} does not exist")
    if not root.is_dir():
        raise ValueError(f"{root} is not a directory")
    return str(root)


@dataclass(frozen=True)
class _Upload:
    objects: dict[str, bytes]

    def fetch(self, key: str, dest: Path, max_bytes: int) -> bool:
        data = self.objects.get(key)
        if data is None:
            return False
        dest.write_bytes(data)
        return True


def _upload(repo: str, run_id: str) -> tuple[_Upload, bytes]:
    result = json.dumps({"smoke": True, "run_id": run_id, "lane": 1, "artifacts": []}).encode()
    bundle = io.BytesIO()
    tarfile.open(fileobj=bundle, mode="w:gz").close()
    prefix = lane_prefix(repo, run_id, 1)
    return _Upload({prefix + RESULT_NAME: result, prefix + BUNDLE_NAME: bundle.getvalue()}), result


def _evidence_write(target: _Target) -> str:
    repo, storage = target.project()
    root = storage.evidence_root
    run_id = f"smoke-{datetime.now(timezone.utc):%Y%m%d%H%M%S}-{os.getpid()}"
    lane = qa_evidence.lane_dir(root, repo, "smoke", run_id, 1)
    run = lane.parent
    if run.exists():
        raise ValueError(f"{run} already exists")
    ticket_created = not run.parent.exists()
    upload, payload = _upload(repo, run_id)
    try:
        try:
            qa_evidence.collect(run_id, 1, storage=upload, repo=repo, ticket="smoke", root=root)
        except qa_evidence.EvidenceRefused as exc:
            raise ValueError(str(exc)) from None
        if (lane / RESULT_NAME).read_bytes() != payload:
            raise ValueError(f"{lane / RESULT_NAME} read back different bytes")
    finally:
        if run.exists():
            shutil.rmtree(run)
        if ticket_created:
            with contextlib.suppress(OSError):
                run.parent.rmdir()
    return str(lane / RESULT_NAME)


_CHECKS: tuple[tuple[str, str | None, Callable[[_Target], str]], ...] = (
    ("project", None, _project),
    ("runner", None, _runner),
    ("evidence root", "project", _evidence_root),
    ("evidence write", "evidence root", _evidence_write),
)


PROBE_SECONDS = 60
_REMEDIES = {
    "project": "check the project's qa_storage in orch.yml",
    "runner": "check the local-docker daemon and runner selection",
    "evidence root": "check that qa_storage.evidence_root is a directory",
    "evidence write": "check staging and write permissions in qa_storage.evidence_root",
    "setup": "check the local image and qa.setup",
    "boot": "check qa.lane.boot",
    "health": "check qa.lane.doctor or qa.lane.base_url",
    "seed": "check qa.fixtures.load",
}
_STAGES = ("setup", "boot", "health", "seed")


def _script(qa: QaConfig) -> str:
    doctors = qa.lane.doctor or (f"curl -qfsS -- {shlex.quote(qa.lane.base_url)}",)
    health = " && ".join(f"sh -c {shlex.quote(command)} 3>&-" for command in doctors)
    return f"""set -e
exec 3>&1 >/dev/null 2>&1
sh -c {shlex.quote(qa.setup or 'true')} 3>&-
echo boot >&3
sh -c {shlex.quote(qa.lane.boot)} 3>&- &
pid=$!
check_boot() {{
    if [ -n "$pid" ] && ! kill -0 "$pid" 2>/dev/null; then
        wait "$pid" || {{ echo boot >&3; exit 1; }}
        pid=
    fi
}}
sleep 0.1
check_boot
echo health >&3
until {health}; do
    check_boot
    [ -n "$pid" ] || exit 1
    sleep 0.25
done
check_boot
echo seed >&3
sh -c {shlex.quote(qa.fixtures_load or 'true')} 3>&-
"""


def _container_probe(
    runner: local_docker.LocalDockerRunner, lane: qa_runners.Lane, archive: BinaryIO, deadline: float,
) -> Check | None:
    config = runner.config
    name = local_docker.container_name_for(lane.lane_id)
    command = [
        config.docker_binary, "run", "--rm", "-i", "--name", name,
        "--label", f"factory.job={os.environ.get('ORCH_JOB_ID', lane.lane_id)}",
        "--network=none", "--pull=never", "--read-only", "--cap-drop=ALL",
        "--security-opt=no-new-privileges", "--user", f"{os.getuid()}:{os.getgid()}",
        "--memory", config.memory, "--cpus", config.cpus, "--pids-limit", str(config.pids_limit),
        "--tmpfs", "/tmp:rw,exec,size=1g", "--workdir", "/tmp",
        "--entrypoint", "/bin/sh", runner._image_for(lane),
        "-c", 'export HOME=/tmp; tar xf - && cd workspace && exec sh ../probe.sh',
    ]
    result = None
    problem = ""
    try:
        result = subprocess.run(
            command, stdin=archive, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            timeout=deadline - time.monotonic(),
        )
        if result.returncode == 0:
            return None
        output = result.stdout
    except subprocess.TimeoutExpired as exc:
        output = exc.stdout or b""
        problem = "timed out, "
    finally:
        if result is None:
            try:
                subprocess.run([config.docker_binary, "rm", "-f", name], timeout=5, check=True,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            except (OSError, subprocess.SubprocessError):
                problem += "cleanup failed, "
    marker = output.strip().split(b"\n")[-1]
    stage = next((s for s in _STAGES if s.encode() == marker), "setup")
    return Check(stage, False, problem + _REMEDIES[stage])


def _skipped(stages: tuple[str, ...], cause: str) -> tuple[Check, ...]:
    return tuple(Check(stage, False, f"skipped ({cause} failed)") for stage in stages)


def _probe(target: _Target, checkout: Path) -> tuple[Check, ...]:
    deadline = time.monotonic() + PROBE_SECONDS
    runner = target.backend
    if not isinstance(runner, local_docker.LocalDockerRunner):
        return (Check("setup", False, "project probes require local-docker"), *_skipped(_STAGES[1:], "setup"))

    def git(*args: str, stdout=subprocess.PIPE) -> bytes:
        return subprocess.run(
            [runner.config.git_binary, "-c", "protocol.allow=never", *args], cwd=checkout, check=True,
            stdout=stdout, stderr=subprocess.DEVNULL, timeout=deadline - time.monotonic(),
        ).stdout

    details = dict.fromkeys(_STAGES, "passed")
    try:
        revision = git("rev-parse", "--verify", "HEAD").decode().strip()
        factory, _ = parse_factory_md(git("show", f"{revision}:factory.md").decode())
        qa = factory.qa if factory else None
        if qa is None:
            raise ValueError
        selected = next((r for r in qa.runners if r.name == target.runner), None)
        if not selected:
            raise ValueError
        details["setup"] = revision
        if qa.fixtures_load is None:
            details["seed"] = "not configured"
        lane = qa_runners.Lane(uuid.uuid4().hex, "", target.repo, revision, selected.environment, None)
        with tempfile.TemporaryDirectory() as scratch, tempfile.TemporaryFile() as archive:
            script = Path(scratch) / "probe.sh"
            script.write_text(_script(qa), encoding="utf-8")
            git("archive", "--prefix=", f"--add-file={script}", "--prefix=workspace/", revision, stdout=archive)
            archive.seek(0)
            failure = _container_probe(runner, lane, archive, deadline)
    except subprocess.TimeoutExpired:
        failure = Check("setup", False, "timed out, check the checkout and local Docker daemon")
    except (OSError, ValueError, subprocess.CalledProcessError):
        failure = Check("setup", False, "check committed factory.md and enable qa with local-docker")
    checks = []
    for index, stage in enumerate(_STAGES):
        if failure and stage == failure.name:
            return (*checks, failure, *_skipped(_STAGES[index + 1:], stage))
        checks.append(Check(stage, True, details[stage]))
    return tuple(checks)


def run(
    config: OrchConfig, repo: str, runner: str, machines: MachinesConfig | None = None,
    *, probe_project: Path | None = None,
) -> tuple[Check, ...]:
    target = _Target(config, repo, runner, machines)
    done: dict[str, Check] = {}
    for name, prerequisite, check in _CHECKS:
        if prerequisite is not None and not done[prerequisite].ok:
            done[name] = Check(name, False, f"skipped ({prerequisite} failed)")
            continue
        if probe_project is not None and name == "runner" and runner != local_docker.RUNNER_NAME:
            done[name] = Check(name, False, "project probes require local-docker")
            continue
        try:
            done[name] = Check(name, True, check(target))
        except ValueError as exc:
            done[name] = Check(name, False, str(exc))
        except OSError as exc:
            where = f": {exc.filename}" if exc.filename else ""
            done[name] = Check(name, False, f"{exc.strerror or exc}{where}")
        if probe_project is not None:
            ok = done[name].ok
            done[name] = Check(name, ok, "passed" if ok else _REMEDIES[name])
    if probe_project is not None:
        first = next((c for c in done.values() if not c.ok), None)
        if first:
            return (*done.values(), *_skipped(_STAGES, first.name))
        return (*done.values(), *_probe(target, probe_project))
    return tuple(done.values())
