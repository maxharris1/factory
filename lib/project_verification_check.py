"""Rehearse a project's own verification path and record whether it tells a working build from a broken one.

The path runs cold in a fresh workdir, once on the subject and once on a known-bad negative control.
It is demonstrated only when the subject passes and the control is caught by the check itself, not by a
missing or hung tool, and the check onboarding prints replays to the same verdict. A check or negative
control with an abbreviated value cannot replay, so a large payload needs the project's own check command
and a compact control. A rehearsal is onboarding evidence, never a live delivery.
"""

from __future__ import annotations

import hashlib
import os
import shlex
import shutil
import subprocess
import tempfile
from collections.abc import Iterable, Mapping
from dataclasses import dataclass

from lib.project_identity import ProjectId, project_id
from lib.project_readiness import QaRun

CAPABILITIES = ("browser", "cli", "database", "http")
OUTPUT_LIMIT = 512
ARG_LIMIT = OUTPUT_LIMIT
COMMAND_LIMIT = 2 * OUTPUT_LIMIT
STEP_TIMEOUT = 60

DEMONSTRATED = "demonstrated"
SETUP_OUTAGE = "setup-outage"
SUBJECT_FAILED = "subject-failed"
NO_NEGATIVE_CONTROL = "no-negative-control"
CONTROL_OUTAGE = "control-outage"
NOT_DISCRIMINATING = "not-discriminating"
CHECK_NOT_REPRODUCIBLE = "check-not-reproducible"

_SETUP_STEPS = frozenset({"reset", "launch"})
_NOT_RUNNABLE = frozenset({None, 126, 127})


@dataclass(frozen=True)
class VerificationPath:
    project_id: ProjectId
    revision: str
    feature: str
    upkeep_owner: str
    launch: tuple[str, ...]
    act: tuple[str, ...]
    read: tuple[str, ...]
    expect: str
    exercises: frozenset[str]
    inapplicable: frozenset[str]
    negative_control: Mapping[str, str] | None
    reset: tuple[str, ...] = ()
    check: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        project_id(self.project_id)
        for field in ("revision", "feature"):
            if not getattr(self, field).strip():
                raise ValueError(f"a verification path needs a {field}")
        if not self.upkeep_owner.strip():
            raise ValueError("a verification path needs an upkeep owner")
        for step in ("launch", "act", "read"):
            if not getattr(self, step):
                raise ValueError(f"a verification path needs a {step} command")
        if not self.expect:
            raise ValueError("a verification path needs an expected output")
        unknown = (self.exercises | self.inapplicable) - set(CAPABILITIES)
        if unknown:
            raise ValueError(f"unknown capability {sorted(unknown)}")
        both = self.exercises & self.inapplicable
        if both:
            raise ValueError(f"{sorted(both)} both exercised and inapplicable")

    def steps(self) -> tuple[tuple[str, tuple[str, ...]], ...]:
        named = (("reset", self.reset), ("launch", self.launch), ("act", self.act), ("read", self.read))
        return tuple((name, argv) for name, argv in named if argv)


@dataclass(frozen=True)
class StepRecord:
    name: str
    command: str
    exit_code: int | None
    stdout: str
    stdout_sha256: str
    stderr: str


@dataclass(frozen=True)
class RunRecord:
    workdir: str
    steps: tuple[StepRecord, ...]
    caught_at: str | None
    outage: bool

    @property
    def passed(self) -> bool:
        return self.caught_at is None

    @property
    def read_stdout(self) -> str | None:
        last = self.steps[-1]
        return last.stdout.rstrip("\n") if last.name == "read" else None


@dataclass(frozen=True)
class Receipt:
    project_id: ProjectId
    revision: str
    feature: str
    status: str
    check: tuple[str, ...]
    negative_control: tuple[str, ...]
    subject: RunRecord
    control: RunRecord | None
    gaps: tuple[str, ...]
    inapplicable: tuple[str, ...]
    upkeep_owner: str

    @property
    def demonstrated(self) -> bool:
        return self.status == DEMONSTRATED

    def qa_run(self, link: str) -> QaRun:
        return QaRun(
            link=link,
            source="manual",
            result="PASS" if self.demonstrated else "FAIL",
            configured_lane=False,
            live_scenarios=False,
            evidence_stored=True,
        )


def rehearse(path: VerificationPath) -> Receipt:
    overlay = {k: v for k, v in (path.negative_control or {}).items() if _inherited_env().get(k) != v}
    check = _check(path)
    negative_control = _negative_control(overlay)
    subject = _run(path, {})
    control = None
    if subject.outage:
        status = SETUP_OUTAGE
    elif not subject.passed:
        status = SUBJECT_FAILED
    elif not overlay:
        status = NO_NEGATIVE_CONTROL
    else:
        control = _run(path, overlay)
        if control.outage:
            status = CONTROL_OUTAGE
        elif control.passed:
            status = NOT_DISCRIMINATING
        elif not _reproduces(path, check, negative_control, overlay):
            status = CHECK_NOT_REPRODUCIBLE
        else:
            status = DEMONSTRATED
    return Receipt(
        project_id=path.project_id,
        revision=path.revision,
        feature=path.feature,
        status=status,
        check=check,
        negative_control=negative_control,
        subject=subject,
        control=control,
        gaps=tuple(c for c in CAPABILITIES if c not in path.exercises and c not in path.inapplicable),
        inapplicable=tuple(sorted(path.inapplicable)),
        upkeep_owner=path.upkeep_owner,
    )


def demonstrated_for(receipts: Iterable[Receipt], project: str, revision: str) -> bool:
    return any(r.demonstrated and r.project_id == project and r.revision == revision for r in receipts)


def onboarding_step(receipt: Receipt) -> str:
    control = ", ".join(receipt.negative_control) or "none"
    return "\n".join(
        (
            f"Verification rehearsal for {receipt.project_id} at {receipt.revision}: "
            f"{receipt.feature} {receipt.status}.",
            f"check (run in a fresh empty dir; exit 0 passes): {' && '.join(receipt.check)}",
            f"negative control (env that must make the check fail): {control}",
            f"gaps: {', '.join(receipt.gaps) or 'none'}; inapplicable: {', '.join(receipt.inapplicable) or 'none'}",
            f"owner: {receipt.upkeep_owner} keeps this path current as the project changes.",
            "Rehearsal only: it does not register a repository, enable a gate or count as a live delivery.",
        )
    )


def _inherited_env() -> dict[str, str]:
    return {"PATH": os.environ.get("PATH", os.defpath), "LANG": "C.UTF-8"}


def _env(workdir: str, overlay: Mapping[str, str]) -> dict[str, str]:
    return {**_inherited_env(), "HOME": workdir, "TMPDIR": workdir, **overlay}


def _bounded(text: str, limit: int = ARG_LIMIT) -> str:
    if len(text) <= limit:
        return text
    return f"<{len(text)} chars sha256:{hashlib.sha256(text.encode()).hexdigest()[:16]}>"


def _command(argv: tuple[str, ...]) -> str:
    return _bounded(shlex.join(_bounded(arg) for arg in argv), COMMAND_LIMIT)


def _check(path: VerificationPath, bound: bool = True) -> tuple[str, ...]:
    command = _command if bound else shlex.join
    if path.check:
        return (command(path.check),)
    commands = [command(argv) for name, argv in path.steps() if name != "read"]
    expect = _bounded(path.expect) if bound else path.expect
    return (*commands, f'actual=$({command(path.read)}) && test "$actual" = {shlex.quote(expect)}')


def _negative_control(overlay: Mapping[str, str], bound: bool = True) -> tuple[str, ...]:
    raw = tuple(f"{key}={value}" for key, value in sorted(overlay.items()))
    if not bound:
        return raw
    items = tuple(_bounded(entry) for entry in raw)
    joined = ", ".join(items)
    if len(joined) > COMMAND_LIMIT:
        return (_bounded(joined, COMMAND_LIMIT),)
    return items


def _reproduces(
    path: VerificationPath,
    check: tuple[str, ...],
    negative_control: tuple[str, ...],
    overlay: Mapping[str, str],
) -> bool:
    if check != _check(path, bound=False):
        return False
    if negative_control != _negative_control(overlay, bound=False):
        return False
    control_env = dict(entry.split("=", 1) for entry in negative_control)
    script = ("/bin/sh", "-c", " && ".join(check))
    subject, control = (_replay(script, path.project_id, env) for env in ({}, control_env))
    return subject == 0 and control not in (0, *_NOT_RUNNABLE)


def _replay(script: tuple[str, ...], project: ProjectId, overlay: Mapping[str, str]) -> int | None:
    workdir = tempfile.mkdtemp(prefix=f"replay-{project}-")
    try:
        record, _ = _step("check", script, workdir, _env(workdir, overlay))
    finally:
        shutil.rmtree(workdir, ignore_errors=True)
    return record.exit_code


def _run(path: VerificationPath, overlay: Mapping[str, str]) -> RunRecord:
    workdir = tempfile.mkdtemp(prefix=f"rehearsal-{path.project_id}-")
    env = _env(workdir, overlay)
    steps: list[StepRecord] = []
    caught_at = None
    outage = False
    try:
        for name, argv in path.steps():
            record, stdout = _step(name, argv, workdir, env)
            steps.append(record)
            if record.exit_code != 0 or (name == "read" and stdout.rstrip("\n") != path.expect):
                caught_at = name
                outage = name in _SETUP_STEPS or record.exit_code in _NOT_RUNNABLE
                break
    finally:
        shutil.rmtree(workdir, ignore_errors=True)
    return RunRecord(workdir, tuple(steps), caught_at, outage)


def _step(name: str, argv: tuple[str, ...], workdir: str, env: Mapping[str, str]) -> tuple[StepRecord, str]:
    try:
        done = subprocess.run(
            argv, cwd=workdir, env=dict(env), capture_output=True, text=True, timeout=STEP_TIMEOUT, check=False
        )
        exit_code, stdout, stderr = done.returncode, done.stdout, done.stderr
    except (OSError, subprocess.TimeoutExpired) as error:
        exit_code, stdout, stderr = None, "", str(error)
    digest = hashlib.sha256(stdout.encode()).hexdigest()
    record = StepRecord(name, _command(argv), exit_code, stdout[:OUTPUT_LIMIT], digest, stderr[:OUTPUT_LIMIT])
    return record, stdout
