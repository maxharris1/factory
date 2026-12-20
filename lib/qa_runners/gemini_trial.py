"""Isolated local Gemini trial arm pinned to Neon Low (#6382).

Not registered in lib/qa_runners/__init__.py; production registration is out of scope.
"""

from __future__ import annotations

import fcntl
import hashlib
import ipaddress
import json
import math
import os
import re
import secrets
import shutil
import signal
import stat
import subprocess
import sys
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager, suppress
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Literal, Protocol, get_args
from urllib.parse import urlsplit

from lib import exposure, qa_capabilities, qa_evidence, qa_storage
from lib.factory_md import QaConfig
from lib.qa_env_manifest import (
    ClaimRequirement,
    ScratchResources,
    build_manifest,
    overlaps_production_state,
    production_state_dirs,
    scope_for_lane,
    valid_scratch_path,
)
from lib.qa_observations import Observations, ProbeJob, read_observations
from lib.qa_runners import (
    AgentInfo, AgentStatus, Lane, Launched, LaunchFailed, RunnerOutage, uncertain_submission,
)
from lib.qa_runners.local_docker import write_lane_evidence

PROVIDER = "gemini-trial"
_OBSERVATION_RUNNER = "local-docker"
_RESERVED_EVIDENCE_FILES = frozenset({qa_storage.RESULT_NAME, qa_storage.BUNDLE_NAME, qa_evidence.MANIFEST_NAME})
MAX_TIMEOUT_SECONDS = 1800
_AGENT_ID_RE = re.compile(r"^gemini-trial-([0-9a-f]{24})$")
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
    "QA_ORIGIN",
})

_REVISION_RE = re.compile(r"^[0-9a-f]{40}$")
_PROBE_TIMEOUT_SECONDS = 10
_GIT_ENV = {"PATH": "/usr/bin:/bin", "GIT_TERMINAL_PROMPT": "0", "GIT_OPTIONAL_LOCKS": "0"}
_KILL_GRACE_SECONDS = 5
_STOP_SCHEMA = 2
_STOP_CASES = ("lifecycle", "group-stop", "replay")
_STOP_UNOBSERVABLE = ("gemini-cli", "hosted-model", "non-python-network", "supervisor-identity")
_STOP_KEYS = frozenset({
    "check", "schema_version", "status", "reason", "cases", "descendants", "profile", "runtime", "isolation",
    "unobservable",
})
_STOP_ISOLATION = {
    "scratch": "fresh", "client": "local-stand-in", "worker_env": "allowlisted", "network": "none-observed",
}


def _loopback_origin(origin: str) -> bool:
    try:
        parts = urlsplit(origin)
        host = ipaddress.ip_address(parts.hostname or "")
        port = parts.port
    except ValueError:
        return False
    return (
        parts.scheme == "http" and host.is_loopback and port is not None and port > 0
        and "@" not in parts.netloc and parts.path in ("", "/") and not parts.query and not parts.fragment
    )


@dataclass(frozen=True)
class TrialWorkspace:
    worker_root: Path
    checkout: Path
    revision: str
    client: Path
    browser: Path
    reset_fixture: Callable[[], None]
    outside: tuple[Path, ...] = ()
    origin: str | None = None

    def __post_init__(self) -> None:
        if not self.client.is_absolute():
            raise ValueError(f"client must be an explicit absolute path: {self.client}")
        if self.origin is not None and not _loopback_origin(self.origin):
            raise ValueError(f"origin must be http://<loopback IP>:<port>/: {self.origin!r}")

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
    if ws.origin is not None:
        env["QA_ORIGIN"] = ws.origin
    return Invocation(argv=argv, env=env, cwd=ws.checkout, stdin_path=stdin_path)


def _stop_digest(fields: dict) -> str:
    encoded = json.dumps(fields, sort_keys=True, separators=(",", ":")).encode()
    return "sha256:" + hashlib.sha256(encoded).hexdigest()


def stop_profile(invocation: Invocation) -> dict:
    fields = {
        "provider": PROVIDER, "model": NEON_LOW, "transport": LocalProcessTransport.__name__,
        "kill_grace_seconds": _KILL_GRACE_SECONDS,
    }
    argv = ["<client>", *(arg.replace(str(invocation.stdin_path), "<brief>") for arg in invocation.argv[1:])]
    return {**fields, "digest": _stop_digest({**fields, "argv": argv, "env": sorted(invocation.env)})}


def stop_runtime() -> dict:
    system = os.uname()
    fields = {
        "implementation": sys.implementation.name, "python": f"{sys.version_info.major}.{sys.version_info.minor}",
        "os": sys.platform, "machine": system.machine, "kernel": system.release,
    }
    return {**fields, "digest": _stop_digest(fields)}


def _same(value: object, expected: object) -> bool:
    try:
        return json.dumps(value, sort_keys=True) == json.dumps(expected, sort_keys=True)
    except (TypeError, ValueError):
        return False


def stop_result_refusal(result: object) -> str | None:
    if type(result) is not dict or set(result) != _STOP_KEYS or not _same(result["check"], "gemini-stop"):
        return "teardown-proof-missing"
    if not _same(result["schema_version"], _STOP_SCHEMA):
        return "teardown-proof-stale"
    expected = {
        "status": "ready", "reason": None, "cases": dict.fromkeys(_STOP_CASES, "pass"),
        "descendants": dict.fromkeys(_STOP_CASES, "none"), "isolation": _STOP_ISOLATION,
        "unobservable": _STOP_UNOBSERVABLE,
    }
    if not all(_same(result[key], value) for key, value in expected.items()):
        return "teardown-proof-refused"
    return None


def teardown_refusal(proof: object, invocation: Invocation) -> str | None:
    if refused := stop_result_refusal(proof):
        return refused
    if not _same(proof["runtime"], stop_runtime()):
        return "teardown-proof-stale"
    if not _same(proof["profile"], stop_profile(invocation)):
        return "teardown-proof-mismatch"
    return None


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


def _path_forms(path: Path) -> tuple[Path, Path]:
    abs_path = Path(os.path.abspath(path))
    try:
        return abs_path, path.resolve(strict=False)
    except (OSError, RuntimeError):
        return abs_path, abs_path


_MAX_EMBEDDED_KEY_BYTES = 1024 * 1024
_MAX_SCAN_FILE_BYTES = 4 * 1024 * 1024
_MIN_EMBEDDED_NEEDLE_BYTES = 8


@dataclass(frozen=True)
class _OutsideContent:
    hashes: frozenset[str]
    byte_needles: tuple[bytes, ...]
    text_needles: tuple[str, ...]
    short_text_patterns: tuple[re.Pattern[str], ...]
    json_dicts: tuple[dict[str, object], ...]
    json_lists: tuple[list[object], ...]
    json_scalars: tuple[object, ...]

    @property
    def has_text_checks(self) -> bool:
        return bool(
            self.text_needles
            or self.short_text_patterns
            or self.json_dicts
            or self.json_lists
            or self.json_scalars
        )


def _short_needle_pattern(needle: str) -> re.Pattern[str]:
    return re.compile(
        r"(?<![A-Za-z0-9_#-])(?<![A-Za-z0-9_]\.)"
        + re.escape(needle)
        + r"(?![A-Za-z0-9_-])(?!\.[A-Za-z0-9_])"
    )


def _record_text_needle(value: str, text_needles: list[str], short_needles: list[str]) -> None:
    if not value:
        return
    if len(value.encode("utf-8")) >= _MIN_EMBEDDED_NEEDLE_BYTES:
        text_needles.append(value)
    elif any(ch.isalnum() for ch in value):
        short_needles.append(value)


def _read_regular_file(
    path: Path,
    *,
    nofollow: bool = False,
    max_bytes: int | None = None,
) -> tuple[str, bytes | None]:
    digest = hashlib.sha256()
    flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | (os.O_NOFOLLOW if nofollow else 0)
    fd = os.open(path, flags)
    chunks: list[bytes] | None = []
    captured = 0
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError(f"not a regular file: {path}")
        with os.fdopen(fd, "rb") as handle:
            fd = -1
            for chunk in iter(lambda: handle.read(65536), b""):
                digest.update(chunk)
                if chunks is not None:
                    captured += len(chunk)
                    if max_bytes is not None and captured > max_bytes:
                        chunks = None
                    else:
                        chunks.append(chunk)
    finally:
        if fd >= 0:
            os.close(fd)
    return digest.hexdigest(), (b"".join(chunks) if chunks is not None else None)


def _record_outside_file(
    digest: str,
    raw: bytes | None,
    hashes: set[str],
    byte_needles: list[bytes],
    text_needles: list[str],
    short_needles: list[str],
    json_dicts: list[dict[str, object]],
    json_lists: list[list[object]],
    json_scalars: list[object],
) -> None:
    hashes.add(digest)
    if raw is None:
        return
    stripped = raw.strip()
    if not stripped:
        return
    if len(stripped) >= _MIN_EMBEDDED_NEEDLE_BYTES:
        byte_needles.append(stripped)
    try:
        text = raw.decode("utf-8").replace("\r\n", "\n").strip()
    except UnicodeDecodeError:
        return
    if not text:
        return
    try:
        parsed = json.loads(text)
    except ValueError:
        _record_text_needle(text, text_needles, short_needles)
        json_scalars.append(text)
        return
    if isinstance(parsed, dict):
        if parsed:
            json_dicts.append(parsed)
            if len(text.encode("utf-8")) >= _MIN_EMBEDDED_NEEDLE_BYTES:
                text_needles.append(text)
    elif isinstance(parsed, list):
        if parsed:
            json_lists.append(parsed)
            if len(text.encode("utf-8")) >= _MIN_EMBEDDED_NEEDLE_BYTES:
                text_needles.append(text)
    elif isinstance(parsed, str):
        decoded = parsed.replace("\r\n", "\n").strip()
        if decoded:
            json_scalars.append(parsed)
            if decoded != parsed:
                json_scalars.append(decoded)
            if len(text.encode("utf-8")) >= _MIN_EMBEDDED_NEEDLE_BYTES:
                text_needles.append(text)
            _record_text_needle(decoded, text_needles, short_needles)
    elif isinstance(parsed, (int, float)) and not isinstance(parsed, bool) and math.isfinite(parsed):
        json_scalars.append(parsed)
        _record_text_needle(text, text_needles, short_needles)


def _outside_content(paths: tuple[Path, ...]) -> _OutsideContent:
    hashes: set[str] = set()
    byte_needles: list[bytes] = []
    text_needles: list[str] = []
    short_needles: list[str] = []
    json_dicts: list[dict[str, object]] = []
    json_lists: list[list[object]] = []
    json_scalars: list[object] = []
    for root in paths:
        if not os.path.lexists(root):
            continue
        st = root.stat()
        if stat.S_ISREG(st.st_mode):
            digest, raw = _read_regular_file(root, max_bytes=_MAX_EMBEDDED_KEY_BYTES)
            _record_outside_file(
                digest, raw, hashes, byte_needles, text_needles, short_needles, json_dicts, json_lists, json_scalars
            )
            continue
        if not stat.S_ISDIR(st.st_mode):
            continue
        stack = [root]
        while stack:
            current = stack.pop()
            with os.scandir(current) as entries:
                for entry in entries:
                    entry_stat = entry.stat(follow_symlinks=False)
                    if stat.S_ISREG(entry_stat.st_mode):
                        digest, raw = _read_regular_file(
                            Path(entry.path),
                            nofollow=True,
                            max_bytes=_MAX_EMBEDDED_KEY_BYTES,
                        )
                        _record_outside_file(
                            digest,
                            raw,
                            hashes,
                            byte_needles,
                            text_needles,
                            short_needles,
                            json_dicts,
                            json_lists,
                            json_scalars,
                        )
                    elif stat.S_ISDIR(entry_stat.st_mode):
                        stack.append(Path(entry.path))
    return _OutsideContent(
        hashes=frozenset(hashes),
        byte_needles=tuple(dict.fromkeys(byte_needles)),
        text_needles=tuple(dict.fromkeys(text_needles)),
        short_text_patterns=tuple(_short_needle_pattern(n) for n in dict.fromkeys(short_needles)),
        json_dicts=tuple(json_dicts),
        json_lists=tuple(json_lists),
        json_scalars=tuple(v for _, v in dict.fromkeys((type(v), v) for v in json_scalars)),
    )


def _json_equal(a: object, b: object) -> bool:
    if type(a) is not type(b):
        return False
    if isinstance(a, dict):
        return len(a) == len(b) and all(k in b and _json_equal(v, b[k]) for k, v in a.items())
    if isinstance(a, list):
        return len(a) == len(b) and all(_json_equal(x, y) for x, y in zip(a, b, strict=True))
    return a == b


def _iter_json_spans(text: str) -> Iterator[tuple[int, int, object]]:
    decoder = json.JSONDecoder()
    pos = 0
    length = len(text)
    while pos < length:
        brace = text.find("{", pos)
        bracket = text.find("[", pos)
        if brace == -1 and bracket == -1:
            break
        start = bracket if brace == -1 else (brace if bracket == -1 else min(brace, bracket))
        try:
            value, end = decoder.raw_decode(text, start)
        except ValueError:
            pos = start + 1
            continue
        yield start, end, value
        pos = end


def _json_matches_forbidden(value: object, forbidden: _OutsideContent, *, depth: int = 0) -> bool:
    if isinstance(value, dict):
        if any(
            all(k in value and _json_equal(value[k], v) for k, v in target.items())
            for target in forbidden.json_dicts
        ):
            return True
        return any(_json_matches_forbidden(item, forbidden, depth=depth) for item in value.values())
    if isinstance(value, list):
        if any(_json_equal(value, target) for target in forbidden.json_lists):
            return True
        return any(_json_matches_forbidden(item, forbidden, depth=depth) for item in value)
    if any(_json_equal(value, target) for target in forbidden.json_scalars):
        return True
    if isinstance(value, str) and depth < 2:
        return _text_matches_forbidden(value, forbidden, depth=depth + 1)
    return False


def _short_text_matches(text: str, patterns: tuple[re.Pattern[str], ...]) -> bool:
    return bool(text) and any(pattern.search(text) is not None for pattern in patterns)


def _text_matches_forbidden(text: str, forbidden: _OutsideContent, *, depth: int = 0) -> bool:
    normalized = text.replace("\r\n", "\n")
    if forbidden.text_needles and any(needle in normalized for needle in forbidden.text_needles):
        return True
    if "{" in normalized or "[" in normalized:
        plain_pos = 0
        for start, end, parsed in _iter_json_spans(normalized):
            if forbidden.short_text_patterns and _short_text_matches(
                normalized[plain_pos:start], forbidden.short_text_patterns
            ):
                return True
            if _json_matches_forbidden(parsed, forbidden, depth=depth):
                return True
            plain_pos = end
        return bool(forbidden.short_text_patterns) and _short_text_matches(
            normalized[plain_pos:], forbidden.short_text_patterns
        )
    return bool(forbidden.short_text_patterns) and _short_text_matches(normalized, forbidden.short_text_patterns)


def _bytes_violate_blinding(data: bytes | None, digest: str, forbidden: _OutsideContent) -> bool:
    if digest in forbidden.hashes:
        return True
    if data is None:
        return False
    if forbidden.byte_needles and any(needle in data for needle in forbidden.byte_needles):
        return True
    if not forbidden.has_text_checks:
        return False
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return False
    return _text_matches_forbidden(text, forbidden)


def _file_violates_blinding(path: Path, forbidden: _OutsideContent) -> bool:
    digest, data = _read_regular_file(path, nofollow=True, max_bytes=_MAX_SCAN_FILE_BYTES)
    return _bytes_violate_blinding(data, digest, forbidden)


def _blinding_violation(ws: TrialWorkspace, *, brief: str | None = None) -> bool:
    if not ws.outside:
        return False
    worker_forms = _path_forms(ws.worker_root)
    outside_forms = [form for path in ws.outside for form in _path_forms(path)]
    if any(_overlap(w, o) for w in worker_forms for o in outside_forms):
        return True
    try:
        forbidden = _outside_content(ws.outside)
        if brief is not None and forbidden.hashes:
            brief_bytes = brief.encode("utf-8")
            if _bytes_violate_blinding(brief_bytes, hashlib.sha256(brief_bytes).hexdigest(), forbidden):
                return True
        if not os.path.lexists(ws.worker_root):
            return False
        root_stat = ws.worker_root.lstat()
        if stat.S_ISLNK(root_stat.st_mode) or not stat.S_ISDIR(root_stat.st_mode):
            return False
        stack = [ws.worker_root]
        while stack:
            current = stack.pop()
            with os.scandir(current) as entries:
                for entry in entries:
                    entry_stat = entry.stat(follow_symlinks=False)
                    entry_path = Path(entry.path)
                    if stat.S_ISLNK(entry_stat.st_mode):
                        target = entry_path.resolve(strict=False)
                        if any(_overlap(target, o) for o in outside_forms):
                            return True
                    elif stat.S_ISREG(entry_stat.st_mode):
                        if forbidden.hashes and _file_violates_blinding(entry_path, forbidden):
                            return True
                    elif stat.S_ISDIR(entry_stat.st_mode):
                        stack.append(entry_path)
    except OSError:
        return True
    return False


def preflight(ws: TrialWorkspace, lane: Lane, environ: Mapping[str, str] | None = None) -> tuple[str, ...]:
    env = os.environ if environ is None else environ
    refusals: list[str] = []
    if lane.model != NEON_LOW:
        refusals.append("unsupported-model")
    if not _browser_ok(ws.browser):
        refusals.append("browser-absent")
    if not (_worker_isolated(ws, env) and _checkout_immutable(ws.checkout, ws.revision)):
        refusals.append("isolation-missing")
    blinding_failed = _blinding_violation(ws, brief=lane.brief)
    if blinding_failed:
        refusals.append("blinding-violation")
    try:
        ws.reset_fixture()
    except Exception:
        refusals.append("fixture-reset-failed")
    if not blinding_failed and _blinding_violation(ws, brief=lane.brief):
        refusals.append("blinding-violation")
    return tuple(refusals)


def _result_status(raw: bytes) -> str | None:
    status: str | None = None
    for line in raw.decode("utf-8", errors="replace").splitlines():
        if not line.strip():
            continue
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict) or event.get("event") != "result":
            continue
        payload = event.get("result")
        raw_status = payload.get("status") if isinstance(payload, dict) else None
        status = raw_status.strip() if isinstance(raw_status, str) and raw_status.strip() else None
    return status


def _reported_model(stream_path: Path) -> str | None:
    seen: list[str | None] = []
    try:
        with _open_isolated_file(stream_path, stream_path.parent.resolve() / stream_path.name, write=False) as stream:
            lines = stream.read().decode("utf-8", errors="replace").splitlines()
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


def _prepare_worker_files(ws: TrialWorkspace, lane: Lane, env: Mapping[str, str]) -> Invocation:
    if not _worker_isolated(ws, env):
        raise OSError("isolation-missing")
    inv = build_invocation(ws, lane)
    ws.worker_root.mkdir(parents=True, exist_ok=True)
    ws.home.mkdir(parents=True, exist_ok=True)
    ws.evidence.mkdir(parents=True, exist_ok=True)
    resolved_root = ws.worker_root.resolve(strict=True)
    if not (
        _safe_isolated_dir(ws.home, resolved_root / "home", require_empty=True)
        and _safe_isolated_dir(ws.evidence, resolved_root / "evidence")
    ):
        raise OSError("isolation-missing")
    with _open_isolated_file(inv.stdin_path, resolved_root / "brief.md", write=True) as brief_file:
        brief_file.write(lane.brief.encode("utf-8"))
    return inv


def run_arm(
    ws: TrialWorkspace,
    lane: Lane,
    *,
    environ: Mapping[str, str] | None = None,
    timeout: float = MAX_TIMEOUT_SECONDS,
) -> ArmRun:
    env = os.environ if environ is None else environ
    refusals = preflight(ws, lane, env)
    if refusals:
        return ArmRun(refusals=refusals, returncode=None, reported_model=None, stream_path=None)

    stream_path = ws.evidence / "stream.jsonl"
    try:
        inv = _prepare_worker_files(ws, lane, env)
        if _blinding_violation(ws):
            return ArmRun(refusals=("blinding-violation",), returncode=None, reported_model=None, stream_path=None)
        resolved_root = ws.worker_root.resolve(strict=True)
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


AttemptState = Literal["reserved", "started", "ambiguous", "torn-down", "shutdown-unknown"]
Outcome = Literal["completed", "ambiguous", "cancelled", "timeout"]
PollState = Literal["running", "exited", "unknown"]


@dataclass(frozen=True)
class WorkerHandle:
    nonce: str
    handle_id: str | None = None


@dataclass(frozen=True)
class PollResult:
    state: PollState
    nonce: str
    returncode: int | None = None


class WorkerTransport(Protocol):
    def start(self, invocation: Invocation, nonce: str, stream_path: Path) -> WorkerHandle: ...
    def poll(self, handle: WorkerHandle) -> PollResult: ...
    def terminate(self, handle: WorkerHandle) -> None: ...
    def confirm_gone(self, handle: WorkerHandle) -> bool | None: ...


class LocalProcessTransport:
    def __init__(self) -> None:
        self._procs: dict[str, tuple[str, subprocess.Popen[bytes]]] = {}
        self._gone: set[tuple[str, str]] = set()

    def _own(self, handle: WorkerHandle) -> subprocess.Popen[bytes] | None:
        nonce, proc = self._procs.get(handle.handle_id or "", (None, None))
        return proc if nonce == handle.nonce else None

    def start(self, invocation: Invocation, nonce: str, stream_path: Path) -> WorkerHandle:
        root = invocation.stdin_path.parent.resolve(strict=True)
        expected_stream = root / stream_path.relative_to(invocation.stdin_path.parent)
        with (
            _open_isolated_file(invocation.stdin_path, root / invocation.stdin_path.name, write=False) as stdin,
            _open_isolated_file(stream_path, expected_stream, write=True) as stdout,
        ):
            proc = subprocess.Popen(
                invocation.argv,
                stdin=stdin,
                stdout=stdout,
                stderr=subprocess.DEVNULL,
                cwd=invocation.cwd,
                env=invocation.env,
                start_new_session=True,
            )
        self._procs[str(proc.pid)] = (nonce, proc)
        return WorkerHandle(nonce, str(proc.pid))

    def poll(self, handle: WorkerHandle) -> PollResult:
        proc = self._own(handle)
        if proc is None:
            return PollResult("unknown", handle.nonce)
        returncode = proc.poll()
        if returncode is None:
            return PollResult("running", handle.nonce)
        return PollResult("exited", handle.nonce, returncode)

    def terminate(self, handle: WorkerHandle) -> None:
        proc = self._own(handle)
        if proc is None:
            return
        with suppress(ProcessLookupError):
            os.killpg(proc.pid, signal.SIGTERM)
        with suppress(subprocess.TimeoutExpired):
            proc.wait(_KILL_GRACE_SECONDS)
        with suppress(ProcessLookupError):
            os.killpg(proc.pid, signal.SIGKILL)

    def confirm_gone(self, handle: WorkerHandle) -> bool | None:
        if (handle.handle_id, handle.nonce) in self._gone:
            return True
        proc = self._own(handle)
        if proc is None:
            return None
        try:
            proc.wait(_KILL_GRACE_SECONDS)
        except subprocess.TimeoutExpired:
            return None
        deadline = time.monotonic() + _KILL_GRACE_SECONDS
        while True:
            try:
                os.killpg(proc.pid, 0)
            except ProcessLookupError:
                del self._procs[str(proc.pid)]
                self._gone.add((str(proc.pid), handle.nonce))
                return True
            except OSError:
                return None
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.01)


@dataclass(frozen=True)
class AttemptResult:
    agent_id: str
    lane_id: str
    nonce: str
    state: AttemptState
    outcome: Outcome
    returncode: int | None
    reported_model: str | None
    refusals: tuple[str, ...]
    stream_path: Path
    torn_down: bool


@dataclass(frozen=True)
class ArmOutcome:
    provider: str
    agent_id: str
    lane_id: str
    run_id: str
    nonce: str
    origin: Literal["rehearsal"]
    attempt: AttemptResult
    result_status: str | None
    observations: Observations
    evidence_dir: Path
    result_path: Path
    bundle_path: Path
    env_manifest: Mapping[str, object]


@dataclass
class _Attempt:
    lane_id: str
    agent_id: str
    nonce: str
    worker_root: str
    device: int
    inode: int
    started_at: float
    deadline_at: float
    state: AttemptState
    handle_id: str | None = None
    outcome: Outcome | None = None
    returncode: int | None = None
    reported_model: str | None = None
    revision: str | None = None

    @property
    def filename(self) -> str:
        return hashlib.sha256(self.lane_id.encode()).hexdigest()[:32] + ".json"

    @property
    def handle(self) -> WorkerHandle:
        return WorkerHandle(self.nonce, self.handle_id)

    @property
    def stream(self) -> Path:
        return Path(self.worker_root) / "evidence" / "stream.jsonl"

    def launched(self, adopted: bool) -> Launched:
        return Launched(self.agent_id, f"local-trial://{self.agent_id}", adopted=adopted)

    def save(self, directory: int) -> None:
        name = self.filename if self.state == "reserved" else f".{secrets.token_hex(12)}.tmp"
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC
        with os.fdopen(os.open(name, flags, 0o600, dir_fd=directory), "w") as file:
            json.dump(asdict(self), file)
            file.flush()
            os.fsync(file.fileno())
        if name != self.filename:
            os.replace(name, self.filename, src_dir_fd=directory, dst_dir_fd=directory)
        os.fsync(directory)

    def valid(self, name: str) -> bool:
        match = _AGENT_ID_RE.fullmatch(self.agent_id)
        if not match or match[1] != self.nonce or not self.lane_id.strip() or self.filename != name:
            return False
        if self.handle_id is not None and not self.handle_id.strip():
            return False
        if self.state in ("reserved", "ambiguous"):
            valid_state = self.handle_id is None and self.outcome is None
        elif self.state == "started":
            valid_state = self.handle_id is not None and self.outcome in (None, "completed")
        else:
            valid_state = self.state in ("shutdown-unknown", "torn-down") and self.outcome in get_args(Outcome)
        return (
            valid_state and _is_clean_absolute(Path(self.worker_root))
            and type(self.device) is int and type(self.inode) is int
            and self.started_at < self.deadline_at <= self.started_at + MAX_TIMEOUT_SECONDS
            and (self.returncode is None or self.outcome == "completed" and type(self.returncode) is int)
            and (self.reported_model is None or exposure.reported_model(self.reported_model) is not None)
            and (self.revision is None or isinstance(self.revision, str) and _REVISION_RE.fullmatch(self.revision) is not None)
        )


def _overlap(a: Path, b: Path) -> bool:
    return a.is_relative_to(b) or b.is_relative_to(a)


def _read_evidence_files(root: Path) -> dict[str, bytes]:
    evidence_dir = root / "evidence"
    if not os.path.lexists(evidence_dir):
        return {}
    try:
        st = evidence_dir.lstat()
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
            raise RunnerOutage("isolation-missing")
        resolved_evidence = evidence_dir.resolve(strict=True)
        if resolved_evidence != root.resolve(strict=True) / "evidence":
            raise RunnerOutage("isolation-missing")
    except OSError as exc:
        raise RunnerOutage("isolation-missing") from exc

    files: dict[str, bytes] = {}
    stack = [evidence_dir]
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as entries:
                for entry in entries:
                    entry_stat = entry.stat(follow_symlinks=False)
                    entry_path = Path(entry.path)
                    if stat.S_ISLNK(entry_stat.st_mode):
                        raise RunnerOutage("isolation-missing")
                    if stat.S_ISDIR(entry_stat.st_mode):
                        if not entry_path.resolve(strict=True).is_relative_to(resolved_evidence):
                            raise RunnerOutage("isolation-missing")
                        stack.append(entry_path)
                    elif stat.S_ISREG(entry_stat.st_mode):
                        rel = entry_path.relative_to(evidence_dir)
                        rel_posix = rel.as_posix()
                        if rel_posix in _RESERVED_EVIDENCE_FILES:
                            raise RunnerOutage("isolation-missing")
                        expected = resolved_evidence / rel
                        with _open_isolated_file(entry_path, expected, write=False) as handle:
                            files[rel_posix] = handle.read()
                    else:
                        raise RunnerOutage("isolation-missing")
        except OSError as exc:
            raise RunnerOutage("isolation-missing") from exc
    return files


def _remove_worker_tree(root: str) -> None:
    pending = [root]
    while pending:
        directory = pending.pop()
        mode = os.lstat(directory).st_mode
        if not stat.S_ISDIR(mode):
            continue
        if mode & 0o700 != 0o700:
            os.chmod(directory, stat.S_IMODE(mode) | 0o700, follow_symlinks=False)
        with os.scandir(directory) as entries:
            pending.extend(entry.path for entry in entries if entry.is_dir(follow_symlinks=False))
    shutil.rmtree(root)


class GeminiTrialRunner:
    def __init__(
        self,
        workspace_for_lane: TrialWorkspace | Callable[[Lane], TrialWorkspace],
        transport: WorkerTransport,
        attempts_dir: Path,
        *,
        clock: Callable[[], float] = time.monotonic,
        timeout_seconds: float = MAX_TIMEOUT_SECONDS,
        environ: Mapping[str, str] | None = None,
        live: bool = False,
    ) -> None:
        if not 0 < timeout_seconds <= MAX_TIMEOUT_SECONDS:
            raise ValueError("invalid timeout")
        self.workspace = workspace_for_lane
        self.transport = transport
        self.clock = clock
        self.timeout = timeout_seconds
        self.env = os.environ if environ is None else environ
        self.live = live
        self.directory = attempts_dir
        if not self._safe_root(attempts_dir):
            raise ValueError("unsafe attempts directory")
        attempts_dir.mkdir(mode=0o700, parents=True, exist_ok=True)

    def _safe_root(self, path: Path) -> bool:
        try:
            return (
                _is_clean_absolute(path) and path.resolve() == path
                and not _overlaps_forbidden(path, _forbidden_profile_dirs(self.env), production_state_dirs(self.env, None))
            )
        except (OSError, RuntimeError):
            return False

    def _read_records(self, directory: int) -> dict[str, _Attempt]:
        records = {}
        for name in os.listdir(directory):
            if re.fullmatch(r"\.[0-9a-f]{24}\.tmp", name):
                continue
            path = self.directory / name
            try:
                with _open_isolated_file(path, path, write=False) as file:
                    rec = _Attempt(**json.load(file))
                if not rec.valid(name) or rec.agent_id in records:
                    raise RunnerOutage("attempt-record-corrupt")
            except (OSError, TypeError, ValueError, AttributeError) as exc:
                raise RunnerOutage("attempt-record-corrupt") from exc
            records[rec.agent_id] = rec
        return records

    @contextmanager
    def _records(self) -> Iterator[tuple[int, dict[str, _Attempt]]]:
        try:
            if not self._safe_root(self.directory):
                raise RunnerOutage("attempt-record-corrupt")
            directory = os.open(self.directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                fcntl.flock(directory, fcntl.LOCK_EX | fcntl.LOCK_NB)
                yield directory, self._read_records(directory)
            finally:
                os.close(directory)
        except BlockingIOError as exc:
            raise RunnerOutage("attempt-busy") from exc
        except OSError as exc:
            raise RunnerOutage("attempt-storage-unavailable") from exc

    @contextmanager
    def _resolve_record(self, agent_id: str) -> Iterator[tuple[int, _Attempt]]:
        with self._records() as (directory, records):
            if not isinstance(agent_id, str) or agent_id not in records:
                raise LaunchFailed("identity-mismatch")
            yield directory, records[agent_id]

    def attempt_id_for_lane(self, lane_id: str) -> str | None:
        with self._records() as (_, records):
            return next((r.agent_id for r in records.values() if r.lane_id == lane_id), None)

    def describe(self, agent_id: str) -> AgentInfo:
        with self._resolve_record(agent_id):
            return AgentInfo("local-gemini-trial", NEON_LOW)

    def _check_available(self, records: dict[str, _Attempt]) -> None:
        if self.live:
            raise LaunchFailed("live-not-authorized")
        if any(r.state == "shutdown-unknown" for r in records.values()):
            raise RunnerOutage("shutdown-unknown-blocks-start")

    def ping(self) -> str:
        with self._records() as (_, records):
            self._check_available(records)
            return f"{PROVIDER}:{NEON_LOW}"

    def invocation(self, lane: Lane) -> Invocation:
        ws = self.workspace(lane) if callable(self.workspace) else self.workspace
        return build_invocation(ws, lane)

    def launch(self, lane: Lane) -> Launched:
        with self._records() as (directory, records):
            self._check_available(records)
            if not lane.lane_id.strip():
                raise LaunchFailed("invalid-lane-id")
            for rec in records.values():
                if rec.lane_id == lane.lane_id:
                    if rec.state in ("reserved", "ambiguous"):
                        raise uncertain_submission(RunnerOutage(f"attempt-uncertain: {rec.agent_id}"))
                    return rec.launched(adopted=True)

            ws = self.workspace(lane) if callable(self.workspace) else self.workspace
            root = ws.worker_root
            if not self._safe_root(root) or _overlap(root, self.directory) or any(
                r.state != "torn-down" and _overlap(root, Path(r.worker_root)) for r in records.values()
            ):
                raise LaunchFailed("isolation-missing")
            if refusals := preflight(ws, lane, self.env):
                raise LaunchFailed(",".join(refusals))
            try:
                if root.exists() and any(p not in (ws.home, ws.evidence) or any(p.iterdir()) for p in root.iterdir()):
                    raise LaunchFailed("isolation-missing")
                inv = _prepare_worker_files(ws, lane, self.env)
                st = root.lstat()
            except OSError as exc:
                raise LaunchFailed("isolation-missing") from exc
            if _blinding_violation(ws):
                raise LaunchFailed("blinding-violation")
            nonce = secrets.token_hex(12)
            now = self.clock()
            rec = _Attempt(
                lane.lane_id, f"{PROVIDER}-{nonce}", nonce, str(root), st.st_dev, st.st_ino,
                now, now + self.timeout, "reserved", revision=ws.revision,
            )
            rec.save(directory)
            try:
                handle = self.transport.start(inv, nonce, rec.stream)
            except Exception as exc:
                rec.state = "ambiguous"
                rec.save(directory)
                raise uncertain_submission(RunnerOutage(f"attempt-uncertain: {rec.agent_id}")) from exc
            if not (
                isinstance(handle, WorkerHandle) and handle.nonce == nonce
                and isinstance(handle.handle_id, str) and handle.handle_id.strip()
            ):
                rec.state = "ambiguous"
                rec.save(directory)
                raise uncertain_submission(RunnerOutage(f"identity-mismatch: {rec.agent_id}"))
            rec.handle_id = handle.handle_id
            rec.state = "started"
            rec.save(directory)
            return rec.launched(adopted=False)

    def _status(self, directory: int, rec: _Attempt, *, teardown: bool = True) -> AgentStatus:
        if rec.state == "shutdown-unknown":
            raise RunnerOutage(f"shutdown-unknown: {rec.agent_id}")
        if rec.state in ("reserved", "ambiguous"):
            raise RunnerOutage(f"attempt-uncertain: {rec.agent_id}")
        if rec.state == "torn-down" or rec.outcome == "completed":
            return "ended"
        if not rec.started_at <= self.clock() < rec.deadline_at:
            self._stop_record(directory, rec, "timeout", remove_root=teardown)
            return "ended"
        try:
            poll = self.transport.poll(rec.handle)
        except Exception as exc:
            raise RunnerOutage("status-unknown") from exc
        if not isinstance(poll, PollResult) or poll.nonce != rec.nonce:
            raise LaunchFailed("identity-mismatch")
        if poll.state == "running":
            return "running"
        if poll.state != "exited" or (poll.returncode is not None and type(poll.returncode) is not int):
            raise RunnerOutage("status-unknown")
        rec.outcome = "completed"
        rec.returncode = poll.returncode
        rec.save(directory)
        return "ended"

    def status(self, agent_id: str) -> AgentStatus:
        with self._resolve_record(agent_id) as (directory, rec):
            return self._status(directory, rec)

    def stop(self, agent_id: str) -> None:
        with self._resolve_record(agent_id) as (directory, rec):
            outcome: Outcome = "ambiguous" if rec.state in ("reserved", "ambiguous") else "cancelled"
            self._stop_record(directory, rec, outcome)

    def _worker_present(self, rec: _Attempt) -> bool:
        root = Path(rec.worker_root)
        if not self._safe_root(root) or _overlap(root, self.directory):
            raise RunnerOutage("isolation-missing")
        try:
            st = root.lstat()
        except FileNotFoundError:
            return False
        if (st.st_dev, st.st_ino) != (rec.device, rec.inode):
            raise RunnerOutage("isolation-missing")
        return True

    def _snapshot(self, rec: _Attempt) -> None:
        if self._worker_present(rec) and rec.reported_model in (None, NEON_LOW):
            if os.path.islink(rec.stream.parent) or not _safe_isolated_file(rec.stream, rec.stream):
                rec.reported_model = None
            else:
                rec.reported_model = _reported_model(rec.stream) or rec.reported_model

    def _finish_teardown(self, directory: int, rec: _Attempt) -> None:
        if self._worker_present(rec):
            _remove_worker_tree(rec.worker_root)
        rec.state = "torn-down"
        rec.save(directory)

    def _stop_record(
        self,
        directory: int,
        rec: _Attempt,
        outcome: Outcome,
        *,
        remove_root: bool = True,
    ) -> None:
        if rec.state == "torn-down":
            return
        rec.outcome = rec.outcome or outcome
        rec.state = "shutdown-unknown"
        rec.save(directory)
        with suppress(Exception):
            self.transport.terminate(rec.handle)
        try:
            gone = self.transport.confirm_gone(rec.handle)
        except Exception:
            gone = None
        if gone is not True:
            raise RunnerOutage(f"shutdown-unknown: {rec.agent_id}")
        self._snapshot(rec)
        rec.save(directory)
        if remove_root:
            self._finish_teardown(directory, rec)

    def _result(self, directory: int, rec: _Attempt, *, teardown: bool = True) -> AttemptResult:
        status = self._status(directory, rec, teardown=teardown)
        if rec.state == "started":
            self._snapshot(rec)
            if status == "running":
                if rec.reported_model in (None, NEON_LOW):
                    raise RunnerOutage("attempt-running")
                self._stop_record(directory, rec, "cancelled", remove_root=teardown)
            else:
                rec.save(directory)
        assert rec.outcome is not None
        substituted = rec.reported_model != NEON_LOW and (
            rec.outcome == "completed" or rec.reported_model is not None
        )
        return AttemptResult(
            rec.agent_id, rec.lane_id, rec.nonce, rec.state, rec.outcome, rec.returncode, rec.reported_model,
            ("model-substituted",) if substituted else (), rec.stream, rec.state == "torn-down",
        )

    def collect_result(self, agent_id: str) -> AttemptResult:
        with self._resolve_record(agent_id) as (directory, rec):
            return self._result(directory, rec)

    def _validate_out_dir(self, out_dir: Path, rec: _Attempt, records: Mapping[str, _Attempt]) -> Path:
        dest = Path(out_dir)
        out_forms = _path_forms(dest)
        forbidden = [
            *_path_forms(Path(rec.worker_root)),
            *_path_forms(self.directory),
            *(
                form
                for other in records.values()
                if other.agent_id != rec.agent_id and other.state != "torn-down"
                for form in _path_forms(Path(other.worker_root))
            ),
        ]
        if not self._safe_root(dest) or any(_overlap(o, f) for o in out_forms for f in forbidden):
            raise LaunchFailed("isolation-missing")
        try:
            if os.path.lexists(dest):
                st = dest.lstat()
                if stat.S_ISLNK(st.st_mode):
                    raise LaunchFailed("isolation-missing")
                if not stat.S_ISDIR(st.st_mode) or any(dest.iterdir()):
                    raise LaunchFailed("evidence-root-reused")
        except OSError as exc:
            raise LaunchFailed("isolation-missing") from exc
        return dest

    def _build_env_manifest(
        self,
        job: ProbeJob,
        observations: Observations,
        out_dir: Path,
        worker_root: Path,
    ) -> dict[str, object]:
        claims = (ClaimRequirement(PROVIDER, job.probes),) if job.probes else ()
        scratch_paths = tuple(
            str(path) for path in (worker_root, out_dir) if valid_scratch_path(str(path), job.lane)
        )
        if not scratch_paths:
            scoped_path = out_dir / job.lane
            if valid_scratch_path(str(scoped_path), job.lane):
                scratch_paths = (str(scoped_path),)
        if scratch_paths:
            manifest = build_manifest(
                job,
                observations,
                claims,
                origin="rehearsal",
                scratch=ScratchResources(job.lane, job.run_id, scratch_paths),
            )
            return scope_for_lane(
                manifest,
                lane=job.lane,
                run_id=job.run_id,
                runner=_OBSERVATION_RUNNER,
                origin="rehearsal",
                env=self.env,
            ).receipt()
        return build_manifest(job, observations, claims, origin="rehearsal").receipt()

    def collect(
        self,
        agent_id: str,
        *,
        qa: QaConfig,
        run_id: str,
        lane_no: int,
        out_dir: Path,
    ) -> ArmOutcome:
        with self._records() as (directory, records):
            if not isinstance(agent_id, str) or agent_id not in records:
                raise LaunchFailed("identity-mismatch")
            rec = records[agent_id]
            dest = self._validate_out_dir(out_dir, rec, records)
            attempt = self._result(directory, rec, teardown=False)
            shutdown_confirmed = rec.state == "shutdown-unknown"
            try:
                root = Path(rec.worker_root)
                files = _read_evidence_files(root) if self._worker_present(rec) else {}
                probes = tuple(name for name, needed in qa_capabilities.describe(qa, browser=True).items() if needed)
                job = ProbeJob(lane=rec.lane_id, run_id=run_id, runner=_OBSERVATION_RUNNER, probes=probes)
                observations = read_observations(job, files.get("observations.jsonl", b""), qa, browser=True)
                result_status = _result_status(files.get("stream.jsonl", b""))
                env_manifest = self._build_env_manifest(job, observations, dest, root)
                commit = rec.revision or (self.workspace.revision if isinstance(self.workspace, TrialWorkspace) else "")
                result_path, bundle_path = write_lane_evidence(
                    dest,
                    run_id=run_id,
                    lane_no=lane_no,
                    result={
                        "commit": commit,
                        "provider": PROVIDER,
                        "nonce": rec.nonce,
                        "agent_id": rec.agent_id,
                        "origin": "rehearsal",
                        "outcome": attempt.outcome,
                        "reported_model": attempt.reported_model,
                        "refusals": list(attempt.refusals),
                    },
                    files=files,
                )
            finally:
                if shutdown_confirmed:
                    self._finish_teardown(directory, rec)
            if not shutdown_confirmed:
                self._stop_record(directory, rec, attempt.outcome)
            final_attempt = replace(attempt, state=rec.state, torn_down=rec.state == "torn-down")
            return ArmOutcome(
                provider=PROVIDER,
                agent_id=rec.agent_id,
                lane_id=rec.lane_id,
                run_id=run_id,
                nonce=rec.nonce,
                origin="rehearsal",
                attempt=final_attempt,
                result_status=result_status,
                observations=observations,
                evidence_dir=dest,
                result_path=result_path,
                bundle_path=bundle_path,
                env_manifest=env_manifest,
            )
