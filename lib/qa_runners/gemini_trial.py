"""Isolated local Gemini trial arm pinned to Neon Low (#6382).

Not registered in lib/qa_runners/__init__.py; production registration is out of scope.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import stat
import subprocess
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path

from lib import exposure
from lib.qa_env_manifest import overlaps_production_state, production_state_dirs
from lib.qa_runners import Lane

NEON_LOW = "gemini-4-neon-low"
ENV_ALLOWLIST = frozenset({
    "PATH",
    "HOME",
    "XDG_CONFIG_HOME",
    "XDG_CACHE_HOME",
    "XDG_DATA_HOME",
    "TERM",
    "CI",
    "NO_COLOR",
    "QA_BRIEF",
    "QA_EVIDENCE_DIR",
    "QA_BROWSER",
})

_REVISION_RE = re.compile(r"^[0-9a-f]{40}$")
_PROBE_TIMEOUT_SECONDS = 10
_GIT_ENV = {"PATH": "/usr/bin:/bin", "GIT_TERMINAL_PROMPT": "0", "GIT_OPTIONAL_LOCKS": "0"}


@dataclass(frozen=True)
class TrialWorkspace:
    worker_root: Path
    checkout: Path
    revision: str
    client: Path
    browser: Path
    reset_fixture: Callable[[], None]

    def __post_init__(self) -> None:
        if not self.client.is_absolute():
            raise ValueError(f"client must be an explicit absolute path: {self.client}")

    @property
    def home(self) -> Path:
        return self.worker_root / "home"

    @property
    def evidence(self) -> Path:
        return self.worker_root / "evidence"


@dataclass(frozen=True)
class Invocation:
    argv: tuple[str, ...]
    env: dict[str, str]
    cwd: Path
    stdin_path: Path


@dataclass(frozen=True)
class ArmRun:
    refusals: tuple[str, ...]
    returncode: int | None
    reported_model: str | None
    stream_path: Path | None


def build_invocation(ws: TrialWorkspace, lane: Lane) -> Invocation:
    if lane.model != NEON_LOW:
        raise ValueError(f"unsupported model: {lane.model!r}; expected {NEON_LOW!r}")
    stdin_path = ws.worker_root / "brief.md"
    argv = (
        str(ws.client),
        "-p",
        f"Execute the QA brief provided on stdin ({stdin_path}).",
        "--model",
        NEON_LOW,
        "--output-format",
        "stream-json",
        "--dangerously-skip-permissions",
    )
    env = {
        "PATH": "/usr/bin:/bin",
        "HOME": str(ws.home),
        "XDG_CONFIG_HOME": str(ws.home / ".config"),
        "XDG_CACHE_HOME": str(ws.home / ".cache"),
        "XDG_DATA_HOME": str(ws.home / ".local" / "share"),
        "TERM": "dumb",
        "CI": "1",
        "NO_COLOR": "1",
        "QA_BRIEF": str(stdin_path),
        "QA_EVIDENCE_DIR": str(ws.evidence),
        "QA_BROWSER": str(ws.browser),
    }
    return Invocation(argv=argv, env=env, cwd=ws.checkout, stdin_path=stdin_path)


def _has_write_bits(path: Path) -> bool:
    return bool(stat.S_IMODE(path.stat().st_mode) & 0o222)


def _browser_ok(browser: Path) -> bool:
    if not browser.is_absolute():
        return False
    try:
        st = browser.stat()
    except OSError:
        return False
    if not stat.S_ISREG(st.st_mode) or not (stat.S_IMODE(st.st_mode) & 0o111) or not os.access(browser, os.X_OK):
        return False
    try:
        proc = subprocess.run(
            [str(browser), "--version"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env={"PATH": "/usr/bin:/bin"},
            timeout=_PROBE_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return proc.returncode == 0


def _home_clean(home: Path) -> bool:
    if not os.path.lexists(home):
        return True
    if home.is_symlink() or not home.is_dir():
        return False
    try:
        return not any(home.iterdir())
    except OSError:
        return False


def _worker_isolated(worker_root: Path, environ: Mapping[str, str]) -> bool:
    worker_abs = Path(os.path.abspath(worker_root))
    worker_candidates = (worker_abs, worker_root.resolve())

    dev_homes: list[Path] = []
    try:
        dev_homes.append(Path.home())
    except RuntimeError:
        pass
    if env_home := environ.get("HOME"):
        dev_homes.append(Path(env_home))

    for dev_home in dev_homes:
        home_candidates = (Path(os.path.abspath(dev_home)), dev_home.resolve())
        for worker_path in worker_candidates:
            for home_path in home_candidates:
                if worker_path.is_relative_to(home_path) or home_path.is_relative_to(worker_path):
                    return False

    return not overlaps_production_state(worker_abs, production_state_dirs(environ, None))


def _git_output(checkout: Path, *args: str) -> str | None:
    git = shutil.which("git") or "/usr/bin/git"
    try:
        proc = subprocess.run(
            [git, "--no-optional-locks", "-C", str(checkout), *args],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            env=_GIT_ENV,
            timeout=_PROBE_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    return proc.stdout if proc.returncode == 0 else None


def _checkout_immutable(checkout: Path, revision: str) -> bool:
    if not _REVISION_RE.fullmatch(revision):
        return False
    git_dir = checkout / ".git"
    try:
        if not checkout.is_dir() or not git_dir.exists():
            return False
        if _has_write_bits(checkout) or _has_write_bits(git_dir):
            return False
    except OSError:
        return False
    head = _git_output(checkout, "rev-parse", "HEAD")
    if head is None or head.strip() != revision:
        return False
    status = _git_output(checkout, "status", "--porcelain")
    return status == ""


def preflight(ws: TrialWorkspace, lane: Lane, environ: Mapping[str, str] | None = None) -> tuple[str, ...]:
    env = os.environ if environ is None else environ
    refusals: list[str] = []
    if lane.model != NEON_LOW:
        refusals.append("unsupported-model")
    if not _browser_ok(ws.browser):
        refusals.append("browser-absent")
    if not (_home_clean(ws.home) and _worker_isolated(ws.worker_root, env) and _checkout_immutable(ws.checkout, ws.revision)):
        refusals.append("isolation-missing")
    try:
        ws.reset_fixture()
    except Exception:
        refusals.append("fixture-reset-failed")
    return tuple(refusals)


def _reported_model(stream_path: Path) -> str | None:
    seen: list[str | None] = []
    try:
        lines = stream_path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return None
    for line in lines:
        if not line.strip():
            continue
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict) or event.get("event") != "init":
            continue
        payload = event.get("init")
        seen.append(exposure.reported_model(payload.get("model")) if isinstance(payload, dict) else None)
    if not seen:
        return None
    for model in seen:
        if model != NEON_LOW:
            return model
    return NEON_LOW


def run_arm(
    ws: TrialWorkspace,
    lane: Lane,
    *,
    environ: Mapping[str, str] | None = None,
    timeout: float = 1800,
) -> ArmRun:
    refusals = preflight(ws, lane, environ)
    if refusals:
        return ArmRun(refusals=refusals, returncode=None, reported_model=None, stream_path=None)

    inv = build_invocation(ws, lane)
    ws.worker_root.mkdir(parents=True, exist_ok=True)
    ws.home.mkdir(parents=True, exist_ok=True)
    ws.evidence.mkdir(parents=True, exist_ok=True)
    inv.stdin_path.write_text(lane.brief, encoding="utf-8")
    stream_path = ws.evidence / "stream.jsonl"

    with inv.stdin_path.open("rb") as stdin_file, stream_path.open("wb") as stdout_file:
        proc = subprocess.run(
            inv.argv,
            stdin=stdin_file,
            stdout=stdout_file,
            stderr=subprocess.PIPE,
            cwd=inv.cwd,
            env=inv.env,
            start_new_session=True,
            timeout=timeout,
            check=False,
        )

    reported = _reported_model(stream_path)
    post_refusals = () if reported == NEON_LOW else ("model-substituted",)
    return ArmRun(
        refusals=post_refusals,
        returncode=proc.returncode,
        reported_model=reported,
        stream_path=stream_path,
    )
