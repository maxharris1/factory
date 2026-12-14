"""Read-only local Git helpers for `orch check-ticket`."""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

from lib.journeys import FeatureMap, read_feature_map
from lib.self_deploy import own_repo

_HEX_SHA = re.compile(r"^[0-9a-fA-F]{40}$")
_GIT_TIMEOUT_SECONDS = 15


class GitCheckoutError(Exception):
    """Raised when a trusted local checkout or ref cannot be read."""


def _run_git(checkout: Path, *args: str) -> subprocess.CompletedProcess[bytes]:
    try:
        return subprocess.run(
            ["git", "-C", str(checkout), "-c", "protocol.allow=never", *args],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=_GIT_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise GitCheckoutError(f"git failed in {checkout}: {type(exc).__name__}") from exc


def _git_stdout(checkout: Path, *args: str) -> bytes:
    done = _run_git(checkout, *args)
    if done.returncode != 0:
        detail = done.stderr.decode("utf-8", errors="replace").strip()
        raise GitCheckoutError(detail or f"git {args[0]} failed in {checkout}")
    return done.stdout


def resolve_checkout_root(path: Path) -> Path:
    done = _run_git(path, "rev-parse", "--show-toplevel")
    if done.returncode == 0:
        top = done.stdout.decode("utf-8", errors="surrogateescape").strip()
        if top:
            return Path(top)
    return path


def resolve_local_checkout(
    repo: str,
    checkout_arg: Path | None,
    *,
    fallback_root: Path,
) -> Path:
    if checkout_arg is not None:
        if not checkout_arg.is_dir():
            raise GitCheckoutError(f"checkout directory not found: {checkout_arg}")
        return resolve_checkout_root(checkout_arg)
    wanted = repo.lower()
    for candidate in (Path.cwd(), fallback_root):
        if own_repo(candidate) == wanted:
            return resolve_checkout_root(candidate)
    raise GitCheckoutError(
        f"cannot locate a local checkout for {repo}; pass --checkout or --factory"
    )


def resolve_trusted_revision(checkout: Path, factory_ref: str) -> str:
    candidates = [*_branch_refs(factory_ref), f"refs/tags/{factory_ref}^{{commit}}"]
    if _HEX_SHA.fullmatch(factory_ref):
        candidates.append(f"{factory_ref}^{{commit}}")
    return _first_revision(checkout, candidates, factory_ref)


def resolve_branch_revision(checkout: Path, branch: str) -> str:
    """Resolve a branch, never a tag, a bare commit or an alias such as HEAD, to its commit."""
    done = _run_git(checkout, "check-ref-format", "--branch", branch)
    if done.returncode != 0 or done.stdout.decode("utf-8", errors="replace").strip() != branch:
        raise GitCheckoutError(f"{branch!r} is not a branch name")
    return _first_revision(checkout, _branch_refs(branch), branch)


def _branch_refs(branch: str) -> list[str]:
    return [f"refs/remotes/origin/{branch}^{{commit}}", f"refs/heads/{branch}^{{commit}}"]


def _first_revision(checkout: Path, candidates: list[str], factory_ref: str) -> str:
    for ref in candidates:
        done = _run_git(checkout, "rev-parse", "--verify", "--quiet", ref)
        if done.returncode == 0:
            sha = done.stdout.decode("ascii", errors="replace").strip()
            if _HEX_SHA.fullmatch(sha):
                return sha
    raise GitCheckoutError(
        f"trusted factory_ref {factory_ref!r} not found in local checkout {checkout}"
    )


def git_tree_blobs(checkout: Path, revision: str) -> dict[str, str]:
    raw = _git_stdout(checkout, "ls-tree", "--full-tree", "-r", "-z", revision)
    blobs: dict[str, str] = {}
    for entry in raw.split(b"\x00"):
        if not entry:
            continue
        meta_bytes, sep, path_bytes = entry.partition(b"\t")
        if not sep:
            continue
        parts = meta_bytes.decode("ascii", errors="replace").split(" ")
        if len(parts) != 3:
            continue
        mode, obj_type, sha = parts
        if obj_type != "blob" or mode not in ("100644", "100755"):
            continue
        blobs[path_bytes.decode("utf-8", errors="surrogateescape")] = sha
    return blobs


def git_tree_entries(checkout: Path, revision: str) -> dict[str, tuple[str, str]]:
    """Map every path in the tree, directories included, to its (mode, object id)."""
    raw = _git_stdout(checkout, "ls-tree", "--full-tree", "-r", "-t", "-z", revision)
    entries: dict[str, tuple[str, str]] = {}
    for entry in raw.split(b"\x00"):
        meta_bytes, sep, path_bytes = entry.partition(b"\t")
        parts = meta_bytes.decode("ascii", errors="replace").split(" ")
        if sep and len(parts) == 3:
            entries[path_bytes.decode("utf-8", errors="surrogateescape")] = (parts[0], parts[2])
    return entries


def git_blob_bytes(checkout: Path, sha: str) -> bytes:
    return _git_stdout(checkout, "cat-file", "blob", sha)


def git_read_blob(checkout: Path, sha: str, *, label: str) -> str:
    raw = git_blob_bytes(checkout, sha)
    try:
        return raw.decode("utf-8")
    except UnicodeError as exc:
        raise GitCheckoutError(f"{label} is not valid UTF-8") from exc


def load_git_feature_map(checkout: Path, blobs: dict[str, str], verify: str) -> FeatureMap | None:
    tail = f"/{verify}/SKILL.md"
    best = min((path for path in blobs if ("/" + path).endswith(tail)), default=None)
    if best is None:
        return None
    skill_dir = best.removesuffix("/SKILL.md")
    prefix = f"{skill_dir}/features/" if skill_dir else "features/"
    dir_names = [
        path[len(prefix):]
        for path in blobs
        if path.startswith(prefix) and "/" not in path[len(prefix):]
    ]
    return read_feature_map(
        verify,
        skill_dir,
        dir_names,
        lambda path: git_read_blob(checkout, blobs[path], label=path),
    )
