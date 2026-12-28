"""The checks a builder's ready must pass at its head before it counts:
factory.md's `review.pre_ready` (#503), then `ci.local_gate` on a PR into a
base CI never runs on (#1463)."""

from __future__ import annotations

import fcntl
import os
import re
import secrets
import signal
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import AbstractContextManager, contextmanager, suppress
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import IO, TYPE_CHECKING, Literal

from lib.factory_md import CheckCommand, FactoryConfig, no_ci_base
from lib.harness_env import harness_environ, head_check_env, head_check_window
from lib.hold import FACTORY_MD, ORCH_YML
from lib.job_token import PROOF_ENV
from lib.process_tree import ProcessesUnknown, Tree, processes
from lib.queue import (
    LOCAL_GATE_FAILED,
    LOCAL_GATE_PASSED,
    LOCAL_GATE_RETRY,
    LOCAL_GATE_UNAVAILABLE,
    PRE_READY_DEFERRED,
    PRE_READY_FAILED,
    PRE_READY_PASSED,
    PRE_READY_RETRY,
    PRE_READY_UNAVAILABLE,
    Proof,
    SQLiteJobQueue,
)
from lib.redact_output import redact_output
from lib.wait import retry_locked
from lib.worktrees import NO_CLONE_HOOKS, WorktreeError, clean_settings

if TYPE_CHECKING:
    from lib.orch_yml import Approvals
    from lib.waiter import GhContextSource

TAIL_LINES = 40
TAIL_CHARS = 4000
TAIL_BYTES = 16 * 1024
OUTPUT_LIMIT = 50 * 1024 * 1024
POLL_SECONDS = 0.5
SIZE_POLL_SECONDS = 0.05
END_SECONDS = 10.0
# Every process of one check carries this in its environment. The job run
# around the check keeps its own tag (lib/process_tree.py RUN_TAG_ENV).
CHECK_TAG_ENV = "ORCH_CHECK_TAG"
JOB_CONTROL_VARIABLES = frozenset({PROOF_ENV, "ORCH_DB", "LINEAR_API_KEY"})
SECRET_ENV_PREFIXES = ("FACTORY_WEBHOOK_", "FACTORY_CLAUDE_FIRE_", "QA_S3_")
ORCH_INTERPRETER_ENV = "ORCH_PYTHON"
UNAVAILABLE_EXIT = os.EX_TEMPFAIL
# Files that commonly decide what a green CI ran. A repository's other CI
# scripts and configs belong in its ci.force_rerun_paths.
CI_DEFINING_PATHS = (
    ".github/**", "**/action.yml", "**/action.yaml", "**/conftest.py", "**/pytest.ini",
    "**/.pytest.ini", "**/pytest.toml", "**/.pytest.toml", "**/pyproject.toml", "**/setup.cfg", "**/tox.ini",
)


@dataclass(frozen=True)
class PreReadyResult:
    outcome: Literal["passed", "failed", "unavailable"]
    reason: str
    tail: str
    head: str
    proven_by_ci: bool = False

    @property
    def passed(self) -> bool:
        return self.outcome == "passed"


@dataclass(frozen=True)
class HeadCheck:
    name: str
    spec: CheckCommand
    passed_event: str
    failed_event: str
    unavailable_event: str
    retry_event: str
    # Required CI that makes the check redundant once green at the head (lib/pre_ready_ci.py),
    # unless the PR touches a path that can change what that CI, or its green, means.
    required_ci: tuple[str, ...] = ()
    trusted_paths: tuple[str, ...] = ()
    ci_base: bool = False
    ci_defining_paths: tuple[str, ...] = ()
    deferred_event: str | None = None


@dataclass(frozen=True, repr=False)
class HeadCheckRecorder:
    queue: SQLiteJobQueue
    job_id: str
    comment_id: str
    head: str
    proof: Proof | None

    def passed(self, check: HeadCheck, reason: str | None = None) -> None:
        self._record(check.passed_event, reason, check.spec.command)

    def deferred(self, check: HeadCheck, reason: str) -> None:
        assert check.deferred_event is not None
        self._record(check.deferred_event, reason, None)

    def _record(self, event: str, reason: str | None, command: str | None) -> None:
        retry_locked(
            lambda: self.queue.record_head_check(
                self.job_id, event=event, comment_id=self.comment_id,
                head=self.head, reason=reason, command=command, proof=self.proof,
            )
        )


@dataclass(frozen=True)
class Unmet:
    """The first head check that did not pass. `unavailable` holds every event to
    record, with its reason, when it could not run: the checks after it did not
    run either, and a ready settles only with an event for each planned check."""

    name: str
    result: PreReadyResult
    failed_event: str
    unavailable: tuple[tuple[str, str], ...]


class ContextUnavailable(Exception):
    """The base factory.md could not be read, so nothing is decided."""


def planned(factory: FactoryConfig, pr_base: str | None) -> tuple[HeadCheck, ...]:
    checks: list[HeadCheck] = []
    if factory.pre_ready is not None:
        # A stacked base may hold a parent PR's unreviewed workflow edits.
        # A faulty hold block names no paths, so nothing says what to protect.
        ci_base = (
            pr_base == factory.project_base
            and no_ci_base(factory, pr_base) is None
            and not factory.gate_faults
        )
        ci_defining_paths = (*CI_DEFINING_PATHS, FACTORY_MD, ORCH_YML, *factory.ci_force_rerun_paths)
        checks.append(
            HeadCheck(
                "pre_ready",
                factory.pre_ready,
                PRE_READY_PASSED,
                PRE_READY_FAILED,
                PRE_READY_UNAVAILABLE,
                PRE_READY_RETRY,
                required_ci=factory.ci_required_checks if ci_base else (),
                trusted_paths=(
                    *ci_defining_paths,
                    *(factory.hold.paths if factory.hold is not None else ()),
                ),
                ci_base=ci_base,
                ci_defining_paths=ci_defining_paths,
                deferred_event=PRE_READY_DEFERRED,
            )
        )
    if factory.ci_local_gate is not None and no_ci_base(factory, pr_base) is not None:
        checks.append(
            HeadCheck(
                "local_gate",
                factory.ci_local_gate,
                LOCAL_GATE_PASSED,
                LOCAL_GATE_FAILED,
                LOCAL_GATE_UNAVAILABLE,
                LOCAL_GATE_RETRY,
            )
        )
    return tuple(checks)


def checks_for(source: GhContextSource, repo: str, pr_base: str | None) -> tuple[HeadCheck, ...]:
    """The planned checks from factory.md at the repo's factory_ref, never the PR head."""
    config = source.config
    project = None if config is None else next(
        (item for item in config.projects if item.repo.lower() == repo.lower()), None
    )
    if project is None or project.factory_ref is None:
        return ()
    loaded = source.load(repo)
    if loaded.context is None:
        raise ContextUnavailable(loaded.note or f"{repo} factory.md could not be read")
    return planned(loaded.context.config, pr_base)


def check_environ(environ: Mapping[str, str], approvals: Approvals | None) -> dict[str, str]:
    env = harness_environ(environ, approvals)
    kept = {
        name: value
        for name, value in env.items()
        if name not in JOB_CONTROL_VARIABLES and not name.startswith(SECRET_ENV_PREFIXES)
    }
    return {**kept, **head_check_env(kept), ORCH_INTERPRETER_ENV: sys.executable}


def cut(text: str, *, clipped: bool = False) -> str:
    """text redacted and cut to its last lines; clipped says it already lost its start."""
    lines = redact_output(text).splitlines()
    kept = lines[-TAIL_LINES:]
    tail = "\n".join(kept)[-TAIL_CHARS:]
    if not clipped and len(kept) == len(lines) and len(tail) == len("\n".join(kept)):
        return tail
    count = len(tail.splitlines())
    return f"[pre_ready output cut to its last {count} lines]\n{tail}"


def run(spec: CheckCommand, cwd: Path, head: str, environ: Mapping[str, str]) -> PreReadyResult:
    """Run the check in cwd, which must be a clean checkout at head.

    The check ends when its shell does, and the shell's exit code decides.
    Its output goes to an unnamed file, so a process it leaves behind holds
    nothing up. Every process that still carries the check's mark then, or
    belongs to its process tree, is killed: also a daemon the check started
    on purpose, such as a build server, even in a session of its own."""
    at = _git(cwd, "rev-parse", "HEAD")
    dirty = _git(cwd, "status", "--porcelain", "--untracked-files=no")
    if at is None or at != head or dirty is None or dirty:
        return PreReadyResult("unavailable", f"checkout not at head {head}", "", head)
    tag = secrets.token_hex(16)
    try:
        output = tempfile.TemporaryFile()
    except OSError as exc:
        return PreReadyResult("unavailable", f"could not start: {type(exc).__name__}", "", head)
    with output:
        try:
            # A command that reopens and truncates /dev/stdout must not leave a hole.
            fcntl.fcntl(output, fcntl.F_SETFL, fcntl.fcntl(output, fcntl.F_GETFL) | os.O_APPEND)
            with _head_check_cpus():
                process = subprocess.Popen(
                    ["/bin/sh", "-c", spec.command],
                    cwd=cwd,
                    env={**environ, CHECK_TAG_ENV: tag},
                    stdin=subprocess.DEVNULL,
                    stdout=output,
                    stderr=subprocess.STDOUT,
                    start_new_session=True,
                )
        except OSError as exc:
            return PreReadyResult("unavailable", f"could not start: {type(exc).__name__}", "", head)
        tree = Tree(process.pid, tag, scan=partial(processes, tag_env=CHECK_TAG_ENV))
        try:
            stopped = _stopped(process, tree, output, spec.timeout_seconds)
        finally:
            _kill_group(process.pid)
            process.wait()
            _end_leftovers(tree)
        tail = _tail(output)
    if stopped is not None:
        return PreReadyResult("failed", stopped, tail, head)
    if process.returncode == 0:
        return PreReadyResult("passed", "exit 0", tail, head)
    outcome = "unavailable" if process.returncode == UNAVAILABLE_EXIT else "failed"
    return PreReadyResult(outcome, f"exit {process.returncode}", tail, head)


def _stopped(
    process: subprocess.Popen[bytes], tree: Tree, output: IO[bytes], timeout_seconds: int
) -> str | None:
    """Wait for the shell: None once it exited, else why the check must be ended."""
    deadline = time.monotonic() + timeout_seconds
    look_at = 0.0
    while True:
        # The size is read more often than the processes: a fast writer fills gigabytes a second.
        if time.monotonic() >= look_at:
            tree.track_if_listable()
            look_at = time.monotonic() + POLL_SECONDS
        try:
            process.wait(timeout=max(0.0, min(SIZE_POLL_SECONDS, deadline - time.monotonic())))
            return None
        except subprocess.TimeoutExpired:
            pass
        if os.fstat(output.fileno()).st_size > OUTPUT_LIMIT:
            return f"output above {OUTPUT_LIMIT // (1024 * 1024)} MB"
        if time.monotonic() >= deadline:
            return f"timeout after {timeout_seconds}s"


def _end_leftovers(tree: Tree) -> None:
    """Kill what the check left running. It never changes the check's result."""
    deadline = time.monotonic() + END_SECONDS
    try:
        while members := tree.kill_round():
            if time.monotonic() >= deadline:
                print(f"head check: processes {sorted(members)} still live after SIGKILL", file=sys.stderr)
                return
            time.sleep(0.05)
    except ProcessesUnknown as exc:
        print(f"head check: {exc}; its leftover processes were not looked for", file=sys.stderr)


@contextmanager
def _head_check_cpus() -> Iterator[None]:
    """Start the check inside head_check_window. Affinity belongs to the calling
    thread and a child inherits it, so the check never runs a moment uncapped
    and this process gets its own CPUs back. No affinity API (macOS) or a
    refusal leaves the check uncapped: the cap spares the host, it decides nothing."""
    try:
        allowed = os.sched_getaffinity(0)
        window = head_check_window(allowed)
        if window is not None:
            os.sched_setaffinity(0, window)
    except (AttributeError, OSError):
        window = None
    try:
        yield
    finally:
        if window is not None:
            with suppress(OSError):  # raising here would orphan a started check
                os.sched_setaffinity(0, allowed)


@contextmanager
def committed_checkout(worktree: Path, head: str, *, factory_made: bool = False) -> Iterator[Path]:
    """A throwaway detached worktree of head made from the job's worktree, so
    a check sees the committed source and nothing the builder left uncommitted.
    The settings of a factory_made worktree are cleaned first."""
    with tempfile.TemporaryDirectory(prefix="orch-checkout-") as scratch:
        path = Path(scratch) / "checkout"
        if not factory_made or _settings_cleaned(worktree):
            _git(worktree, "worktree", "add", "--detach", "--quiet", str(path), head)
        try:
            yield path
        finally:
            if not factory_made or _settings_cleaned(worktree):
                _git(worktree, "worktree", "remove", "--force", str(path))


@contextmanager
def checkout_clone(checkout: Callable[[], AbstractContextManager[Path]]) -> Iterator[Path]:
    with checkout() as path:
        common = _git(path, "rev-parse", "--git-common-dir")
        if not common:
            raise WorktreeError("cannot find the checkout's Git directory")
        yield path / common


def _settings_cleaned(worktree: Path) -> bool:
    """False when the settings cannot be cleaned; run then finds no checkout at head."""
    try:
        clean_settings(worktree)
    except WorktreeError:
        return False
    return True


def fault_reason(exc: BaseException) -> str:
    """The class and redacted first line of what kept a check from running."""
    line = next(iter(redact_output(str(exc)).strip().splitlines()), "")[:200]
    return f"{type(exc).__name__}: {line}" if line else type(exc).__name__


def first_unmet(
    source: GhContextSource,
    repo: str,
    pr_base: str | None,
    head: str,
    checkout: Callable[[], AbstractContextManager[Path]],
    approvals: Approvals | None,
    passed: Callable[[HeadCheck], None],
    left: Callable[[tuple[HeadCheck, ...]], tuple[HeadCheck, ...]],
) -> Unmet | None:
    """Run the head checks planned for an accepted ready that `left` leaves to run
    (lib/pre_ready_ci.py); None when all passed or none is left. A factory.md that cannot be read or a checkout that cannot be
    made says nothing about the change, so it leaves the checks unavailable."""
    try:
        planned_checks = checks_for(source, repo, pr_base)
    except ContextUnavailable as exc:
        reason = fault_reason(exc)
        return Unmet(
            "pre_ready", PreReadyResult("unavailable", reason, "", head), PRE_READY_FAILED,
            ((PRE_READY_UNAVAILABLE, reason), (LOCAL_GATE_UNAVAILABLE, reason)),
        )
    checks = left(planned_checks)
    if not checks:
        return None
    environ = check_environ(os.environ, approvals)
    index, result = 0, None
    try:
        with checkout() as path:
            for index, check in enumerate(checks):
                result = run(check.spec, path, head, environ)
                if not result.passed:
                    break
                passed(check)
    except (WorktreeError, OSError) as exc:
        if result is None or result.passed:
            result = PreReadyResult("unavailable", fault_reason(exc), "", head)
    if result is None or result.passed:
        return None
    unmet, later = checks[index], checks[index + 1:]
    return Unmet(
        unmet.name, result, unmet.failed_event,
        (
            (unmet.unavailable_event, result.reason),
            *((check.unavailable_event, f"not run: {unmet.name} was unavailable") for check in later),
        ),
    )


def _tail(output: IO[bytes]) -> str:
    """The end of the output. Its first line there may start inside a secret, so it
    goes; only its first word when no other line follows it (progress on one line)."""
    start = max(0, os.fstat(output.fileno()).st_size - TAIL_BYTES)
    data = os.pread(output.fileno(), TAIL_BYTES, start)
    if start:
        rests = (re.split(cut_at, data, maxsplit=1)[1:] for cut_at in (rb"[\r\n]", rb"\s"))
        data = next((rest[0] for rest in rests if rest and rest[0].strip()), b"")
    return cut(data.decode("utf-8", errors="replace"), clipped=start > 0)


def _kill_group(pid: int) -> None:
    try:
        os.killpg(pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass


def _git(cwd: Path, *args: str) -> str | None:
    try:
        done = subprocess.run(
            ["git", *NO_CLONE_HOOKS, *args],
            cwd=cwd, capture_output=True, text=True, timeout=30, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return done.stdout.strip() if done.returncode == 0 else None
