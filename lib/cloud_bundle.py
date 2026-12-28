"""Host-side git bundle verification, secret scanning, and push bridge (CDW-07).

Cloud dev sandboxes (`build`/`fix`) run with zero GitHub/Linear/SSH push
credentials. Instead of pushing directly from the cloud sandbox, they upload a
`git bundle` (`changes.bundle`) to a scoped presigned S3 object alongside
`handoff.md` and self-verification artifacts.

This module runs exclusively on the trusted host inside `CloudJobWorker`:
1. Fetches the repository's trusted base branch (and existing PR branch, if any)
   into an isolated temporary bare git directory (never mutating live worktrees).
2. Validates bundle size, single-tip ref structure (rejecting multi-tip,
   unvalidated ref names, or tag/note-smuggling bundles), and full cryptographic
   object/prerequisite integrity via `git bundle verify`.
3. Enforces strict linear fast-forward ancestry (rejecting merge commits,
   history rewrites, empty diffs, protected base branches, and newly added
   `160000` submodule gitlinks). Supports idempotent retries when `git push`
   already landed before a worker crash.
4. Checks each changed path in every commit for secret occurrences beyond
   those at the same path in the scan base. Scans raw blobs (including binary
   files), the unified diff's added lines, and every commit message before push.
5. Verifies `handoff.md` carries `kind=ready` matching the exact bundled tip
   SHA BEFORE pushing, and normalizes `head=<40-char-sha>`.
6. Runs an optional host-side `pre_push_check` callback on a clean checkout
   (with hooks and submodule recursion disabled).
7. Performs a strictly non-force `git push origin <sha>:refs/heads/<branch>`,
   and optionally finds/creates the PR on the trusted host via `ensure_pr`.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import tempfile
from collections import Counter
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path

from lib import handoff, ownership, secret_scan, worktrees
from lib.factory_md import FactoryConfig
from lib.github_actions import TOKEN_VARIABLES
from lib.queue import Job

MAX_BUNDLE_BYTES = 25 * 1024 * 1024
DEFAULT_MAX_COMMITS = 50
DEFAULT_MAX_FILES = 200
DEFAULT_MAX_SCAN_BYTES = 4 * 1024 * 1024
DEFAULT_GIT_TIMEOUT_SECONDS = 180.0

_SHA40_RE = re.compile(r"^[0-9a-f]{40}$")
_SAFE_REF_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,199}$")
_PROTECTED_BRANCHES = frozenset({"main", "master"})


class BundleError(RuntimeError):
    """Base error for rejected or failed cloud bundle finalization."""


class BundleValidationError(BundleError):
    """Raised when a bundle fails format, ancestry, bounds, or policy checks."""


class BundleSecretError(BundleError):
    """Raised when secret scanning blocks a bundle before pushing."""


@dataclass(frozen=True)
class BundleResult:
    """Verified push outcome returned by `CloudBundleFinalizer.finalize_bundle`."""

    head_sha: str
    handoff_text: str
    branch: str
    pr_number: str | None = None


PrePushCheck = Callable[[Job, FactoryConfig, Path, str, str], None]
EnsurePrHook = Callable[[Job, FactoryConfig, str, str], str | None]


def validate_branch_name(branch: str, *, base_branch: str) -> str:
    """Validate that `branch` is a safe non-protected branch name."""
    cleaned = branch.strip()
    if not cleaned:
        raise BundleValidationError("target git branch name is empty")
    if cleaned.startswith("refs/heads/"):
        cleaned = cleaned[len("refs/heads/") :]
    if cleaned.startswith("refs/") or cleaned == "HEAD":
        raise BundleValidationError(f"forbidden target branch name: {branch!r}")
    if (
        cleaned.lower() in _PROTECTED_BRANCHES
        or cleaned.lower() == base_branch.strip().lower()
    ):
        raise BundleValidationError(
            f"cloud bundle push may not target protected/base branch {cleaned!r}"
        )
    if (
        not _SAFE_REF_RE.fullmatch(cleaned)
        or ".." in cleaned
        or "//" in cleaned
        or "@{" in cleaned
        or cleaned.startswith((".", "/", "-"))
        or cleaned.endswith((".", "/", ".lock"))
        or any(seg in ("", ".", "..") or seg.endswith(".lock") for seg in cleaned.split("/"))
    ):
        raise BundleValidationError(f"unsafe target branch name: {branch!r}")
    return cleaned


def validate_base_ref(ref: str) -> str:
    """Validate a base branch name or commit SHA passed to git."""
    cleaned = ref.strip()
    if not cleaned or cleaned.startswith("-") or ".." in cleaned or "@{" in cleaned:
        raise BundleValidationError(f"unsafe base ref: {ref!r}")
    if not _SAFE_REF_RE.fullmatch(cleaned):
        raise BundleValidationError(f"invalid base ref: {ref!r}")
    return cleaned


def target_branch_from_job(job: Job, factory: FactoryConfig) -> str:
    """Resolve and validate the target branch for a cloud `build`/`fix` job."""
    detail = json.loads(job.request.detail) if job.request.detail else {}
    if isinstance(detail, dict):
        raw = detail.get("gitBranchName")
        if isinstance(raw, str) and raw.strip():
            return validate_branch_name(raw, base_branch=factory.base_branch)
    raw_id = str(job.request.ticket_id).strip().lstrip("#")
    slug = re.sub(r"[^A-Za-z0-9._-]+", "-", raw_id).strip(".-")
    if not slug:
        raise BundleValidationError("cannot derive target branch name from empty ticket_id")
    candidate = f"factory/issue-{slug.lower()}"
    return validate_branch_name(candidate, base_branch=factory.base_branch)


def _pr_number_from_detail(detail: dict[str, object]) -> str | None:
    raw = detail.get("pr_number")
    if raw is None or isinstance(raw, bool):
        return None
    s = str(raw).strip().lstrip("#")
    return s if s.isdigit() and int(s) > 0 else None


def _expected_start_sha(job: Job, detail: dict[str, object]) -> str | None:
    for candidate in (job.request.head, detail.get("start_head"), detail.get("head")):
        if isinstance(candidate, str) and _SHA40_RE.fullmatch(candidate.strip()):
            return candidate.strip()
    return None


def _git_env() -> dict[str, str]:
    env = dict(os.environ)
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    env["GIT_LFS_SKIP_SMUDGE"] = "1"
    return env


def _run_git(
    args: list[str],
    *,
    cwd: Path | None = None,
    input_bytes: bytes | None = None,
    timeout: float = DEFAULT_GIT_TIMEOUT_SECONDS,
    block_file_protocol: bool = False,
) -> subprocess.CompletedProcess[bytes]:
    cmd = [
        "git",
        "-c",
        f"core.hooksPath={os.devnull}",
        "-c",
        "submodule.recurse=false",
    ]
    if block_file_protocol:
        cmd.extend(["-c", "protocol.file.allow=never"])
    cmd.extend(args)
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(cwd) if cwd is not None else None,
            input=input_bytes,
            capture_output=True,
            timeout=timeout,
            env=_git_env(),
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise BundleError(f"git {args[0]} timed out after {timeout:.0f}s") from exc
    except OSError as exc:
        raise BundleError(f"git invocation failed: {exc}") from exc
    return proc


def _rev_parse(bare_dir: Path, ref: str, *, timeout: float) -> str:
    proc = _run_git(["rev-parse", "--verify", f"{ref}^{{commit}}"], cwd=bare_dir, timeout=timeout)
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", errors="replace").strip()
        raise BundleError(f"git rev-parse {ref!r} failed: {err[:200]}")
    sha = proc.stdout.decode("utf-8", errors="replace").strip()
    if not _SHA40_RE.fullmatch(sha):
        raise BundleError(f"git rev-parse {ref!r} returned non-SHA {sha!r}")
    return sha


def _validate_bundle_ref(ref: str, *, timeout: float) -> str:
    if ref == "HEAD":
        return ref
    if not ref.startswith("refs/heads/"):
        raise BundleValidationError(f"unsupported ref in bundle: {ref!r}")
    short = ref[len("refs/heads/") :]
    if (
        not short
        or not _SAFE_REF_RE.fullmatch(short)
        or ".." in short
        or "//" in short
        or "@{" in short
        or short.startswith((".", "/", "-"))
        or short.endswith((".", "/", ".lock"))
    ):
        raise BundleValidationError(f"unsafe ref in bundle: {ref!r}")
    chk = _run_git(["check-ref-format", ref], timeout=timeout)
    if chk.returncode != 0:
        raise BundleValidationError(f"git rejected bundle ref {ref!r}")
    return ref


def _parse_bundle_heads(raw: bytes, *, timeout: float) -> tuple[str, str]:
    """Validate `git bundle list-heads` output and return `(tip_sha, ref_to_fetch)`."""
    lines = [line.strip() for line in raw.decode("utf-8", errors="replace").splitlines() if line.strip()]
    if not lines:
        raise BundleValidationError("git bundle contains no refs")
    refs: list[tuple[str, str]] = []
    for line in lines:
        parts = line.split(None, 1)
        if len(parts) != 2:
            raise BundleValidationError(f"malformed bundle head line: {line!r}")
        sha, ref = parts[0].strip(), parts[1].strip()
        if not _SHA40_RE.fullmatch(sha):
            raise BundleValidationError(f"invalid commit SHA in bundle: {sha!r}")
        if ref.startswith("refs/tags/") or ref.startswith("refs/notes/"):
            raise BundleValidationError(f"bundle may not carry tag or note refs: {ref!r}")
        validated_ref = _validate_bundle_ref(ref, timeout=timeout)
        refs.append((sha, validated_ref))
    distinct_shas = {sha for sha, _ in refs}
    if len(distinct_shas) != 1:
        raise BundleValidationError(
            f"bundle must point to exactly one commit tip, found {len(distinct_shas)}"
        )
    tip_sha = next(iter(distinct_shas))
    chosen_ref = next((ref for _, ref in refs if ref == "HEAD"), refs[0][1])
    return tip_sha, chosen_ref


def _scan_commit_messages(bare_dir: Path, diff_base: str, tip_sha: str, *, timeout: float) -> None:
    proc = _run_git(["log", "--format=%B", f"{diff_base}..{tip_sha}"], cwd=bare_dir, timeout=timeout)
    if proc.returncode != 0:
        raise BundleError(f"git log failed: {proc.stderr.decode('utf-8', errors='replace').strip()}")
    for name, pattern in secret_scan.PATTERNS:
        if pattern.search(proc.stdout):
            raise BundleSecretError(f"secret scan blocked push: commit message matched {name}")


def _reject_merge_commits(bare_dir: Path, diff_base: str, tip_sha: str, *, timeout: float) -> None:
    proc = _run_git(["rev-list", "--merges", f"{diff_base}..{tip_sha}"], cwd=bare_dir, timeout=timeout)
    if proc.returncode != 0:
        raise BundleError("git rev-list --merges failed")
    merges = [ln.strip() for ln in proc.stdout.decode("utf-8", errors="replace").splitlines() if ln.strip()]
    if merges:
        raise BundleValidationError(
            f"bundle contains merge commit(s) ({merges[0][:12]}); cloud dev pushes must be strictly linear"
        )


def _reject_new_gitlinks(bare_dir: Path, diff_base: str, tip_sha: str, *, timeout: float) -> None:
    """Reject any commit in `diff_base..tip_sha` introducing or modifying a `160000` gitlink."""
    proc = _run_git(
        ["log", "--raw", "--no-abbrev", "--format=", f"{diff_base}..{tip_sha}"],
        cwd=bare_dir,
        timeout=timeout,
    )
    if proc.returncode != 0:
        raise BundleError("git log --raw failed during gitlink check")
    for line in proc.stdout.decode("utf-8", errors="replace").splitlines():
        if not line.startswith(":"):
            continue
        meta, _, path = line.partition("\t")
        fields = meta.lstrip(":").split()
        if len(fields) >= 2 and fields[1] == "160000":
            raise BundleValidationError(
                f"bundle introduces or modifies forbidden submodule gitlink: {path.strip()!r}"
            )


def _secret_occurrences(content: bytes) -> Counter[tuple[str, bytes]]:
    occurrences: Counter[tuple[str, bytes]] = Counter()
    for name, pattern in secret_scan.PATTERNS:
        for match in pattern.finditer(content):
            start = content.rfind(b"\n", 0, match.start()) + 1
            end = match.end()
            if name == "private-key":
                marker = match.group().replace(b"BEGIN ", b"END ", 1)
                closing = content.find(marker, end)
                end = closing + len(marker) if closing >= 0 else len(content)
            newline = content.find(b"\n", end)
            span = content[start:newline] if newline >= 0 else content[start:]
            occurrences[name, hashlib.sha256(span).digest()] += 1
    return occurrences


def _changed_blob_entries(
    bare_dir: Path, diff_base: str, tip_sha: str, *, timeout: float
) -> list[tuple[bytes, bytes]]:
    proc = _run_git(
        ["log", "--raw", "-z", "--no-renames", "--no-abbrev", "--format=", f"{diff_base}..{tip_sha}"],
        cwd=bare_dir,
        timeout=timeout,
    )
    if proc.returncode != 0:
        raise BundleError("git log --raw failed during blob scan")
    fields = proc.stdout.split(b"\0")
    if fields.pop() or len(fields) % 2:
        raise BundleError("incomplete git log --raw record")
    entries: dict[tuple[bytes, bytes], None] = {}
    for header, path in zip(fields[::2], fields[1::2], strict=True):
        record = re.fullmatch(rb":[0-7]{6} ([0-7]{6}) [0-9a-f]{40} ([0-9a-f]{40}) ([AMDT])", header)
        if not record or not path:
            raise BundleError("malformed git log --raw record")
        mode, oid, status = record.groups()
        if status == b"D":
            if mode != b"000000" or oid != b"0" * 40:
                raise BundleError("invalid git log deletion")
            continue
        if mode == b"160000":
            raise BundleValidationError("bundle introduces or modifies forbidden submodule gitlink")
        if mode not in (b"100644", b"100755", b"120000") or oid == b"0" * 40:
            raise BundleError("invalid git log blob entry")
        entries[path, oid] = None
    return list(entries)


def _base_tree_blobs(bare_dir: Path, diff_base: str, *, timeout: float) -> dict[bytes, bytes]:
    proc = _run_git(["ls-tree", "-r", "-z", diff_base], cwd=bare_dir, timeout=timeout)
    if proc.returncode != 0:
        raise BundleError("git ls-tree failed during blob scan")
    records = proc.stdout.split(b"\0")
    if records.pop():
        raise BundleError("incomplete git ls-tree record")
    blobs: dict[bytes, bytes] = {}
    for record in records:
        header, _, path = record.partition(b"\t")
        entry = re.fullmatch(rb"((?:100644|100755|120000) blob|160000 commit) ([0-9a-f]{40})", header)
        if not path or not entry:
            raise BundleError("malformed git ls-tree record")
        kind, oid = entry.groups()
        if kind != b"160000 commit":
            blobs[path] = oid
    return blobs


def _read_blobs(
    bare_dir: Path, oids: list[bytes], *, remaining_bytes: int, timeout: float
) -> tuple[dict[bytes, bytes], int]:
    if not oids:
        return {}, remaining_bytes
    batch_in = b"\n".join(oids) + b"\n"
    meta = _run_git(["cat-file", "--batch-check"], cwd=bare_dir, input_bytes=batch_in, timeout=timeout)
    headers = meta.stdout.split(b"\n")
    if meta.returncode != 0 or headers.pop() or len(headers) != len(oids):
        raise BundleError("incomplete git cat-file --batch-check output")

    sizes: list[int] = []
    for oid, header in zip(oids, headers, strict=True):
        record = re.fullmatch(rb"([0-9a-f]{40}) blob ([0-9]{1,20})", header)
        if not record or record[1] != oid:
            raise BundleError("missing or invalid blob in git cat-file --batch-check")
        sizes.append(int(record[2]))
    remaining_bytes -= sum(sizes)
    if remaining_bytes < 0:
        raise BundleValidationError("blobs exceed secret-scan byte limit")

    data = _run_git(["cat-file", "--batch"], cwd=bare_dir, input_bytes=batch_in, timeout=timeout)
    if data.returncode != 0:
        raise BundleError("git cat-file --batch failed during blob scan")
    blobs: dict[bytes, bytes] = {}
    pos = 0
    for oid, header, size in zip(oids, headers, sizes, strict=True):
        if not data.stdout.startswith(header + b"\n", pos):
            raise BundleError("unexpected git cat-file --batch header")
        start = pos + len(header) + 1
        end = start + size
        if not data.stdout.startswith(b"\n", end):
            raise BundleError("truncated blob payload from git cat-file --batch")
        blobs[oid] = data.stdout[start:end]
        pos = end + 1
    if pos != len(data.stdout):
        raise BundleError("unexpected trailing git cat-file --batch data")
    return blobs, remaining_bytes


def _scan_introduced_blobs(
    bare_dir: Path,
    diff_base: str,
    tip_sha: str,
    *,
    max_scan_bytes: int,
    timeout: float,
) -> None:
    entries = _changed_blob_entries(bare_dir, diff_base, tip_sha, timeout=timeout)
    oids = sorted({oid for _, oid in entries})
    blobs, remaining = _read_blobs(bare_dir, oids, remaining_bytes=max_scan_bytes, timeout=timeout)
    occurrences = {oid: _secret_occurrences(content) for oid, content in blobs.items()}
    flagged = [(path, oid) for path, oid in entries if occurrences[oid]]
    if not flagged:
        return

    base = _base_tree_blobs(bare_dir, diff_base, timeout=timeout)
    needed = {base[path] for path, _ in flagged if path in base} - occurrences.keys()
    originals, _ = _read_blobs(bare_dir, sorted(needed), remaining_bytes=remaining, timeout=timeout)
    occurrences.update((oid, _secret_occurrences(content)) for oid, content in originals.items())

    hits: dict[str, None] = {}
    for path, oid in flagged:
        if base.get(path) == oid:
            continue
        added = occurrences[oid]
        if path in base:
            added = added - occurrences[base[path]]
        for name, _ in added:
            hits[f"{path.decode('utf-8', errors='replace')}:{name}"] = None
    if hits:
        raise BundleSecretError(f"secret scan blocked push ({', '.join(list(hits)[:8])})")


def _rewrite_ready_head(
    handoff_text: str,
    pushed_head_sha: str,
    *,
    require_match: bool = True,
) -> str:
    """Ensure `handoff.md` carries `kind=ready` with canonical `head=<pushed_head_sha>`."""
    try:
        parsed = handoff.parse_comment(handoff_text)
    except handoff.HandoffError as exc:
        raise BundleValidationError(f"invalid orch:v1 handoff before bundle push: {exc}") from None
    fields = parsed.as_dict()
    if fields.get("kind") != "ready":
        raise BundleValidationError(
            f"bundle push requires kind=ready handoff, got kind={fields.get('kind')!r}"
        )
    if require_match:
        reported = fields.get("head", "")
        if handoff.matching_head(reported, pushed_head_sha) is None:
            raise BundleValidationError(
                f"handoff.md head={reported!r} does not match bundled commit tip {pushed_head_sha}"
            )
    first = handoff.first_line(handoff_text).strip()
    visible = first.startswith("`") and first.endswith("`")
    updated_fields = dict(fields)
    updated_fields["head"] = pushed_head_sha
    header_line = handoff.format_header(updated_fields, visible=visible)
    body = parsed.body
    if body and not body.startswith("\n"):
        return f"{header_line}\n{body}"
    return f"{header_line}\n{body.lstrip(chr(10))}"


def _find_open_github_pr(repo: str, branch: str, env: dict[str, str]) -> str | None:
    expected_owner = repo.split("/", 1)[0].lower()
    try:
        list_proc = subprocess.run(
            [
                "gh",
                "pr",
                "list",
                "--repo",
                repo,
                "--head",
                branch,
                "--state",
                "open",
                "--json",
                "number,headRepositoryOwner",
            ],
            capture_output=True,
            timeout=30,
            env=env,
            check=False,
        )
    except (subprocess.TimeoutExpired, OSError) as exc:
        raise BundleError(f"gh pr list failed for {repo} ({branch}): {exc}") from exc
    if list_proc.returncode != 0:
        return None
    try:
        items = json.loads(list_proc.stdout.decode("utf-8"))
    except ValueError:
        return None
    if not isinstance(items, list):
        return None
    for item in items:
        if not isinstance(item, dict):
            continue
        owner_obj = item.get("headRepositoryOwner")
        owner_login = (
            owner_obj.get("login", "").lower()
            if isinstance(owner_obj, dict) and isinstance(owner_obj.get("login"), str)
            else None
        )
        if owner_login is not None and owner_login != expected_owner:
            continue
        num = item.get("number")
        if isinstance(num, int) and not isinstance(num, bool) and num > 0:
            return str(num)
    return None


def ensure_github_pr(
    job: Job,
    factory: FactoryConfig,
    branch: str,
    head_sha: str,
    owners: Mapping[str, str] | None = None,
) -> str | None:
    """Find an existing open same-owner PR for `branch` on GitHub or create one on the trusted host.

    `owners` maps a shared repo (lowercased) to the slug its pull requests are marked with."""
    env = {k: v for k, v in os.environ.items() if k not in TOKEN_VARIABLES}
    existing = _find_open_github_pr(job.request.repo, branch, env)
    if existing is not None:
        return existing

    detail = json.loads(job.request.detail) if job.request.detail else {}
    issue_num = str(job.request.ticket_id).strip().lstrip("#")
    if isinstance(detail, dict):
        src = detail.get("source_issue")
        if isinstance(src, int) and not isinstance(src, bool) and src > 0:
            issue_num = str(src)
        elif isinstance(src, str) and src.strip().lstrip("#").isdigit():
            issue_num = src.strip().lstrip("#")

    title = f"#{issue_num}: cloud build ({branch})" if issue_num.isdigit() else f"{issue_num}: cloud build"
    body_lines = [
        f"Cloud-built changes verified and pushed from scoped bundle at `{head_sha[:12]}`.",
    ]
    if factory.tickets == "github" and issue_num.isdigit():
        body_lines.append("")
        body_lines.append(f"Closes #{issue_num}")
    if (owner := (owners or {}).get(job.request.repo.lower())) is not None:
        body_lines += ["", ownership.marker_line(owner)]
    try:
        create_proc = subprocess.run(
            [
                "gh",
                "pr",
                "create",
                "--repo",
                job.request.repo,
                "--base",
                factory.base_branch,
                "--head",
                branch,
                "--title",
                title,
                "--body",
                "\n".join(body_lines),
            ],
            capture_output=True,
            timeout=60,
            env=env,
            check=False,
        )
    except (subprocess.TimeoutExpired, OSError) as exc:
        raise BundleError(f"gh pr create failed for {job.request.repo} ({branch}): {exc}") from exc
    if create_proc.returncode != 0:
        # Handle race / transient initial list failure if PR already exists for this branch.
        rechecked = _find_open_github_pr(job.request.repo, branch, env)
        if rechecked is not None:
            return rechecked
        stderr = create_proc.stderr.decode("utf-8", errors="replace").strip()
        raise BundleError(f"gh pr create failed for {job.request.repo} ({branch}): {stderr[:300]}")
    url = create_proc.stdout.decode("utf-8", errors="replace").strip()
    match = re.search(r"/pull/([1-9][0-9]*)\b", url)
    if match is None:
        raise BundleError(f"gh pr create returned unexpected output: {url[:200]!r}")
    return match.group(1)


class CloudBundleFinalizer:
    """Verifies, secret-scans, and non-force pushes cloud `changes.bundle` files."""

    def __init__(
        self,
        *,
        remote_url_for: Callable[[str], str] | None = None,
        pre_push_check: PrePushCheck | None = None,
        ensure_pr: EnsurePrHook | None = None,
        max_bundle_bytes: int = MAX_BUNDLE_BYTES,
        max_commits: int = DEFAULT_MAX_COMMITS,
        max_files: int = DEFAULT_MAX_FILES,
        max_scan_bytes: int = DEFAULT_MAX_SCAN_BYTES,
        git_timeout_seconds: float = DEFAULT_GIT_TIMEOUT_SECONDS,
    ) -> None:
        self._remote_url_for = remote_url_for or (
            lambda repo: worktrees.url_template(None).format(repo=repo)
        )
        self._pre_push_check = pre_push_check
        self._ensure_pr = ensure_pr
        self.max_bundle_bytes = max(1024, int(max_bundle_bytes))
        self.max_commits = max(1, int(max_commits))
        self.max_files = max(1, int(max_files))
        self.max_scan_bytes = max(4096, int(max_scan_bytes))
        self.git_timeout_seconds = max(10.0, float(git_timeout_seconds))

    def _remote_url(self, repo: str) -> str:
        url = self._remote_url_for(repo).strip()
        if not url:
            raise BundleValidationError(f"empty remote git URL for {repo!r}")
        try:
            worktrees.check_remote_url(url)
        except worktrees.WorktreeError as exc:
            raise BundleValidationError(str(exc)) from None
        return url

    def finalize_bundle(
        self,
        job: Job,
        factory: FactoryConfig,
        bundle_path: Path,
        handoff_text: str,
    ) -> BundleResult:
        if not bundle_path.is_file():
            raise BundleValidationError(f"bundle file missing: {bundle_path}")
        size = bundle_path.stat().st_size
        if size <= 0:
            raise BundleValidationError("changes.bundle is empty")
        if size > self.max_bundle_bytes:
            raise BundleValidationError(
                f"changes.bundle ({size} bytes) exceeds limit ({self.max_bundle_bytes} bytes)"
            )

        # Validate handoff shape early before spending network I/O on git fetch/push.
        _rewrite_ready_head(handoff_text, "0" * 40, require_match=False)

        detail = json.loads(job.request.detail) if job.request.detail else {}
        if not isinstance(detail, dict):
            detail = {}
        base_branch = validate_base_ref(factory.base_branch)
        target_branch = target_branch_from_job(job, factory)
        expected_sha = _expected_start_sha(job, detail)
        remote_url = self._remote_url(job.request.repo)

        chk = _run_git(["check-ref-format", "--branch", target_branch], timeout=self.git_timeout_seconds)
        if chk.returncode != 0:
            raise BundleValidationError(f"git rejected branch name {target_branch!r}")

        heads_proc = _run_git(
            ["bundle", "list-heads", str(bundle_path.resolve())],
            timeout=self.git_timeout_seconds,
        )
        if heads_proc.returncode != 0:
            err = heads_proc.stderr.decode("utf-8", errors="replace").strip()
            raise BundleValidationError(f"git bundle list-heads failed: {err[:300]}")
        expected_tip_sha, bundle_ref = _parse_bundle_heads(
            heads_proc.stdout, timeout=self.git_timeout_seconds
        )

        with tempfile.TemporaryDirectory(prefix="cloud-bundle-") as tmp:
            tmp_path = Path(tmp)
            bare_dir = tmp_path / "repo.git"
            init_proc = _run_git(["init", "--bare", str(bare_dir)], timeout=self.git_timeout_seconds)
            if init_proc.returncode != 0:
                raise BundleError("git init --bare failed")
            rem_proc = _run_git(
                ["remote", "add", "origin", remote_url],
                cwd=bare_dir,
                timeout=self.git_timeout_seconds,
            )
            if rem_proc.returncode != 0:
                raise BundleError("git remote add origin failed")

            fetch_base = _run_git(
                [
                    "fetch",
                    "--no-tags",
                    "origin",
                    f"refs/heads/{base_branch}:refs/remotes/origin/{base_branch}",
                ],
                cwd=bare_dir,
                timeout=self.git_timeout_seconds,
            )
            if fetch_base.returncode != 0:
                err = fetch_base.stderr.decode("utf-8", errors="replace").strip()
                raise BundleError(f"failed to fetch base branch {base_branch!r}: {err[:300]}")

            base_branch_sha = _rev_parse(
                bare_dir, f"refs/remotes/origin/{base_branch}", timeout=self.git_timeout_seconds
            )

            remote_branch_tip: str | None = None
            ls_proc = _run_git(
                ["ls-remote", "--heads", "origin", f"refs/heads/{target_branch}"],
                cwd=bare_dir,
                timeout=self.git_timeout_seconds,
            )
            if ls_proc.returncode != 0:
                err = ls_proc.stderr.decode("utf-8", errors="replace").strip()
                raise BundleError(f"git ls-remote failed: {err[:300]}")
            ls_lines = [
                ln.strip()
                for ln in ls_proc.stdout.decode("utf-8", errors="replace").splitlines()
                if ln.strip()
            ]
            if ls_lines:
                fetch_tgt = _run_git(
                    [
                        "fetch",
                        "--no-tags",
                        "origin",
                        f"refs/heads/{target_branch}:refs/remotes/origin/{target_branch}",
                    ],
                    cwd=bare_dir,
                    timeout=self.git_timeout_seconds,
                )
                if fetch_tgt.returncode != 0:
                    err = fetch_tgt.stderr.decode("utf-8", errors="replace").strip()
                    raise BundleError(f"failed to fetch target branch {target_branch!r}: {err[:300]}")
                remote_branch_tip = _rev_parse(
                    bare_dir, f"refs/remotes/origin/{target_branch}", timeout=self.git_timeout_seconds
                )

            if expected_sha is not None:
                has_sha = _run_git(
                    ["cat-file", "-e", f"{expected_sha}^{{commit}}"],
                    cwd=bare_dir,
                    timeout=self.git_timeout_seconds,
                )
                if has_sha.returncode != 0:
                    _run_git(
                        ["fetch", "--no-tags", "origin", expected_sha],
                        cwd=bare_dir,
                        timeout=self.git_timeout_seconds,
                    )
                    has_sha = _run_git(
                        ["cat-file", "-e", f"{expected_sha}^{{commit}}"],
                        cwd=bare_dir,
                        timeout=self.git_timeout_seconds,
                    )
                    if has_sha.returncode != 0:
                        raise BundleValidationError(
                            f"expected base commit {expected_sha[:12]} is not reachable on origin"
                        )

            expected_base_sha = expected_sha or remote_branch_tip or base_branch_sha

            verify_proc = _run_git(
                ["bundle", "verify", str(bundle_path.resolve())],
                cwd=bare_dir,
                timeout=self.git_timeout_seconds,
            )
            if verify_proc.returncode != 0:
                err = verify_proc.stderr.decode("utf-8", errors="replace").strip()
                raise BundleValidationError(f"git bundle verify failed: {err[:300]}")

            unbundle_proc = _run_git(
                ["fetch", "--no-tags", str(bundle_path.resolve()), f"{bundle_ref}:refs/cloud-bundle/tip"],
                cwd=bare_dir,
                timeout=self.git_timeout_seconds,
            )
            if unbundle_proc.returncode != 0:
                err = unbundle_proc.stderr.decode("utf-8", errors="replace").strip()
                raise BundleValidationError(f"failed to unpack verified bundle: {err[:300]}")

            bundle_head_sha = _rev_parse(
                bare_dir, "refs/cloud-bundle/tip", timeout=self.git_timeout_seconds
            )
            if bundle_head_sha != expected_tip_sha:
                raise BundleValidationError("unpacked bundle tip SHA mismatch")

            # Strict fast-forward ancestry checks.
            anc_base = _run_git(
                ["merge-base", "--is-ancestor", expected_base_sha, bundle_head_sha],
                cwd=bare_dir,
                timeout=self.git_timeout_seconds,
            )
            if anc_base.returncode != 0:
                raise BundleValidationError(
                    f"bundle head {bundle_head_sha[:12]} is not a fast-forward descendant of expected base {expected_base_sha[:12]}"
                )
            if remote_branch_tip is not None:
                anc_remote = _run_git(
                    ["merge-base", "--is-ancestor", remote_branch_tip, bundle_head_sha],
                    cwd=bare_dir,
                    timeout=self.git_timeout_seconds,
                )
                if anc_remote.returncode != 0:
                    raise BundleValidationError(
                        f"bundle head {bundle_head_sha[:12]} is not a fast-forward descendant of remote branch tip {remote_branch_tip[:12]}"
                    )

            # Support idempotent retry if this exact bundle head already landed on origin
            # before a worker crash prior to PR creation / artifact publish / comment post.
            already_pushed = (
                remote_branch_tip is not None
                and remote_branch_tip == bundle_head_sha
                and bundle_head_sha != (expected_sha or base_branch_sha)
            )
            if not already_pushed:
                scan_base = remote_branch_tip or expected_base_sha
            elif expected_sha:
                scan_base = expected_sha
            else:
                # The base branch may have moved since the push; its own changes are not the bundle's.
                fork = _run_git(
                    ["merge-base", base_branch_sha, bundle_head_sha],
                    cwd=bare_dir,
                    timeout=self.git_timeout_seconds,
                )
                if fork.returncode != 0:
                    raise BundleValidationError("bundle head shares no history with the base branch")
                scan_base = fork.stdout.decode("ascii").strip()
            if bundle_head_sha == scan_base:
                raise BundleValidationError("bundle introduces no new commits")

            # Enforce strictly linear history (reject merge commits / `-s ours` smuggling).
            _reject_merge_commits(bare_dir, scan_base, bundle_head_sha, timeout=self.git_timeout_seconds)

            # Bounds: commit count and changed file count.
            count_proc = _run_git(
                ["rev-list", "--count", f"{scan_base}..{bundle_head_sha}"],
                cwd=bare_dir,
                timeout=self.git_timeout_seconds,
            )
            if count_proc.returncode != 0:
                raise BundleError("git rev-list --count failed")
            commit_count = int(count_proc.stdout.decode("utf-8").strip() or "0")
            if commit_count <= 0:
                raise BundleValidationError("bundle contains zero new commits")
            if commit_count > self.max_commits:
                raise BundleValidationError(
                    f"bundle commit count ({commit_count}) exceeds limit ({self.max_commits})"
                )

            files_proc = _run_git(
                ["diff", "--name-only", f"{scan_base}..{bundle_head_sha}"],
                cwd=bare_dir,
                timeout=self.git_timeout_seconds,
            )
            if files_proc.returncode != 0:
                raise BundleError("git diff --name-only failed")
            changed_files = [
                line.strip()
                for line in files_proc.stdout.decode("utf-8", errors="replace").splitlines()
                if line.strip()
            ]
            if not changed_files:
                raise BundleValidationError("bundle diff is empty (no file changes)")
            if len(changed_files) > self.max_files:
                raise BundleValidationError(
                    f"bundle changes {len(changed_files)} files (limit {self.max_files})"
                )

            # Reject newly introduced submodule gitlinks (`160000`).
            _reject_new_gitlinks(bare_dir, scan_base, bundle_head_sha, timeout=self.git_timeout_seconds)

            # Mandatory fail-closed secret scans BEFORE push:
            # 1) Every newly introduced blob's raw bytes (closes add-then-delete & NUL binaries),
            # 2) Full unified added diff via lib.secret_scan.scan_added,
            # 3) All commit messages in scan_base..bundle_head_sha.
            _scan_introduced_blobs(
                bare_dir,
                scan_base,
                bundle_head_sha,
                max_scan_bytes=self.max_scan_bytes,
                timeout=self.git_timeout_seconds,
            )
            diff_proc = _run_git(
                ["diff", "--no-color", "--no-ext-diff", f"{scan_base}..{bundle_head_sha}"],
                cwd=bare_dir,
                timeout=self.git_timeout_seconds,
            )
            if diff_proc.returncode != 0:
                raise BundleError("git diff failed during secret scan")
            scan = secret_scan.scan_added(diff_proc.stdout)
            if scan.status == "too-large":
                raise BundleValidationError(
                    f"bundle diff ({len(diff_proc.stdout)} bytes) exceeds secret-scan limit ({secret_scan.MAX_DIFF_BYTES} bytes)"
                )
            if scan.status == "found":
                summary = ", ".join(f"{hit.path}:{hit.pattern}" for hit in scan.hits[:8])
                raise BundleSecretError(f"secret scan blocked push ({summary})")
            _scan_commit_messages(bare_dir, scan_base, bundle_head_sha, timeout=self.git_timeout_seconds)

            # Verify handoff.md head matches the bundled tip BEFORE pushing any commit.
            updated_handoff = _rewrite_ready_head(handoff_text, bundle_head_sha)

            if not already_pushed:
                if self._pre_push_check is not None:
                    checkout_dir = tmp_path / "checkout"
                    clone_proc = _run_git(
                        ["clone", "--no-hardlinks", str(bare_dir), str(checkout_dir)],
                        timeout=self.git_timeout_seconds,
                    )
                    if clone_proc.returncode != 0:
                        raise BundleError("failed to materialize checkout for pre_push_check")
                    co_proc = _run_git(
                        ["checkout", "--detach", bundle_head_sha],
                        cwd=checkout_dir,
                        timeout=self.git_timeout_seconds,
                        block_file_protocol=True,
                    )
                    if co_proc.returncode != 0:
                        raise BundleError("failed to checkout bundle head for pre_push_check")
                    self._pre_push_check(job, factory, checkout_dir, scan_base, bundle_head_sha)

                push_proc = _run_git(
                    [
                        "push",
                        "--no-verify",
                        "origin",
                        f"{bundle_head_sha}:refs/heads/{target_branch}",
                    ],
                    cwd=bare_dir,
                    timeout=self.git_timeout_seconds,
                )
                if push_proc.returncode != 0:
                    err = push_proc.stderr.decode("utf-8", errors="replace").strip()
                    raise BundleError(f"non-force git push failed for {target_branch!r}: {err[:300]}")

        pr_number = _pr_number_from_detail(detail)
        if pr_number is None and self._ensure_pr is not None:
            pr_number = self._ensure_pr(job, factory, target_branch, bundle_head_sha)

        return BundleResult(
            head_sha=bundle_head_sha,
            handoff_text=updated_handoff,
            branch=target_branch,
            pr_number=pr_number,
        )
