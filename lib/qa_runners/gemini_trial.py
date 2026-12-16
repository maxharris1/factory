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


def _is_clean_absolute(path: Path) -> bool:
    return path.is_absolute() and ".." not in path.parts


def build_invocation(ws: TrialWorkspace, lane: Lane) -> Invocation:
    if lane.model != NEON_LOW:
        raise ValueError(f"unsupported model: {lane.model!r}; expected {NEON_LOW!r}")
    if not _is_clean_absolute(ws.worker_root):
        raise ValueError(f"worker_root must be an absolute path without '..': {ws.worker_root}")
    if not _is_clean_absolute(ws.checkout):
        raise ValueError(f"checkout must be an absolute path without '..': {ws.checkout}")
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


def _mode_has_write_bits(mode: int) -> bool:
    return bool(stat.S_IMODE(mode) & 0o222)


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


def _forbidden_profile_dirs(environ: Mapping[str, str]) -> tuple[Path, ...]:
    dirs: list[Path] = []
    try:
        dirs.append(Path.home())
    except RuntimeError:
        pass
    for key in ("HOME", "GEMINI_CLI_HOME"):
        if raw := environ.get(key):
            dirs.append(Path(raw))
    return tuple(dirs)


def _overlaps_forbidden(path: Path, profile_dirs: tuple[Path, ...], state_dirs: set[Path]) -> bool:
    path_abs = Path(os.path.abspath(path))
    path_candidates = (path_abs, path.resolve(strict=False))
    for profile in profile_dirs:
        profile_candidates = (Path(os.path.abspath(profile)), profile.resolve(strict=False))
        for candidate in path_candidates:
            for forbidden in profile_candidates:
                if candidate.is_relative_to(forbidden) or forbidden.is_relative_to(candidate):
                    return True
    return overlaps_production_state(path_abs, state_dirs)


def _dir_has_symlink(root: Path) -> bool:
    stack = [root]
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as entries:
                for entry in entries:
                    st = entry.stat(follow_symlinks=False)
                    if stat.S_ISLNK(st.st_mode):
                        return True
                    if stat.S_ISDIR(st.st_mode):
                        stack.append(Path(entry.path))
        except OSError:
            return True
    return False


def _safe_isolated_dir(path: Path, expected_resolved: Path, *, require_empty: bool = False) -> bool:
    try:
        if os.path.lexists(path):
            st = path.lstat()
            if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
                return False
            if require_empty and any(path.iterdir()):
                return False
            if not require_empty and _dir_has_symlink(path):
                return False
        return path.resolve(strict=False) == expected_resolved
    except OSError:
        return False


def _safe_isolated_file(path: Path, expected_resolved: Path) -> bool:
    try:
        if os.path.lexists(path):
            st = path.lstat()
            if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
                return False
        return path.resolve(strict=False) == expected_resolved
    except OSError:
        return False


def _worker_isolated(ws: TrialWorkspace, environ: Mapping[str, str]) -> bool:
    if not _is_clean_absolute(ws.worker_root):
        return False
    try:
        if os.path.lexists(ws.worker_root):
            root_stat = ws.worker_root.lstat()
            if stat.S_ISLNK(root_stat.st_mode) or not stat.S_ISDIR(root_stat.st_mode):
                return False
        resolved_root = ws.worker_root.resolve(strict=False)
    except OSError:
        return False

    profile_dirs = _forbidden_profile_dirs(environ)
    state_dirs = production_state_dirs(environ, None)
    if _overlaps_forbidden(ws.worker_root, profile_dirs, state_dirs):
        return False

    brief_path = ws.worker_root / "brief.md"
    stream_path = ws.evidence / "stream.jsonl"
    if not _safe_isolated_dir(ws.home, resolved_root / "home", require_empty=True):
        return False
    if not _safe_isolated_dir(ws.evidence, resolved_root / "evidence"):
        return False
    if not _safe_isolated_file(brief_path, resolved_root / "brief.md"):
        return False
    if not _safe_isolated_file(stream_path, resolved_root / "evidence" / "stream.jsonl"):
        return False

    return not any(
        _overlaps_forbidden(dest, profile_dirs, state_dirs)
        for dest in (ws.home, ws.evidence, brief_path, stream_path)
    )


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


def _tree_immutable(root: Path) -> bool:
    try:
        root_stat = root.lstat()
        resolved_root = root.resolve(strict=True)
    except OSError:
        return False
    if stat.S_ISLNK(root_stat.st_mode) or not stat.S_ISDIR(root_stat.st_mode):
        return False
    if _mode_has_write_bits(root_stat.st_mode):
        return False

    stack = [root]
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as entries:
                for entry in entries:
                    st = entry.stat(follow_symlinks=False)
                    if stat.S_ISLNK(st.st_mode):
                        target = Path(entry.path).resolve(strict=False)
                        if not target.is_relative_to(resolved_root):
                            return False
                        if target.exists() and _mode_has_write_bits(target.stat().st_mode):
                            return False
                        continue
                    if _mode_has_write_bits(st.st_mode):
                        return False
                    if stat.S_ISDIR(st.st_mode):
                        stack.append(Path(entry.path))
        except (OSError, RuntimeError):
            return False
    return True


def _checkout_immutable(checkout: Path, revision: str) -> bool:
    if not _REVISION_RE.fullmatch(revision) or not _is_clean_absolute(checkout):
        return False
    if not os.path.lexists(checkout / ".git") or not _tree_immutable(checkout):
        return False
    try:
        resolved_checkout = checkout.resolve(strict=True)
    except OSError:
        return False
    for git_arg in ("--absolute-git-dir", "--git-common-dir"):
        raw_dir = _git_output(checkout, "rev-parse", git_arg)
        if raw_dir is None:
            return False
        git_path = Path(raw_dir.strip())
        if not git_path.is_absolute():
            git_path = checkout / git_path
        try:
            resolved_git = git_path.resolve(strict=True)
        except OSError:
            return False
        if not resolved_git.is_relative_to(resolved_checkout) and not _tree_immutable(resolved_git):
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
    if not (_worker_isolated(ws, env) and _checkout_immutable(ws.checkout, ws.revision)):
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


def _open_isolated_file(path: Path, expected_resolved: Path, *, write: bool):
    if not _safe_isolated_file(path, expected_resolved):
        raise OSError(f"unsafe destination: {path}")
    flags = (
        (os.O_WRONLY | os.O_CREAT | os.O_TRUNC) if write else os.O_RDONLY
    ) | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
    fd = os.open(path, flags, 0o600)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode) or path.resolve(strict=True) != expected_resolved:
            raise OSError(f"destination escaped isolated workspace: {path}")
        return os.fdopen(fd, "wb" if write else "rb")
    except Exception:
        os.close(fd)
        raise


def run_arm(
    ws: TrialWorkspace,
    lane: Lane,
    *,
    environ: Mapping[str, str] | None = None,
    timeout: float = 1800,
) -> ArmRun:
    env = os.environ if environ is None else environ
    refusals = preflight(ws, lane, env)
    if refusals:
        return ArmRun(refusals=refusals, returncode=None, reported_model=None, stream_path=None)

    inv = build_invocation(ws, lane)
    stream_path = ws.evidence / "stream.jsonl"
    if not _worker_isolated(ws, env):
        return ArmRun(refusals=("isolation-missing",), returncode=None, reported_model=None, stream_path=None)

    try:
        ws.worker_root.mkdir(parents=True, exist_ok=True)
        ws.home.mkdir(parents=True, exist_ok=True)
        ws.evidence.mkdir(parents=True, exist_ok=True)
        resolved_root = ws.worker_root.resolve(strict=True)
        if not (
            _safe_isolated_dir(ws.home, resolved_root / "home", require_empty=True)
            and _safe_isolated_dir(ws.evidence, resolved_root / "evidence")
        ):
            return ArmRun(refusals=("isolation-missing",), returncode=None, reported_model=None, stream_path=None)
        with _open_isolated_file(inv.stdin_path, resolved_root / "brief.md", write=True) as brief_file:
            brief_file.write(lane.brief.encode("utf-8"))
        stdin_file = _open_isolated_file(inv.stdin_path, resolved_root / "brief.md", write=False)
        try:
            stdout_file = _open_isolated_file(stream_path, resolved_root / "evidence" / "stream.jsonl", write=True)
        except Exception:
            stdin_file.close()
            raise
    except OSError:
        return ArmRun(refusals=("isolation-missing",), returncode=None, reported_model=None, stream_path=None)

    with stdin_file, stdout_file:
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
