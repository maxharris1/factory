"""Standalone cloud dev job coordinator (`CloudJobWorker`, CDW-05 + CDW-06).

Claims `venue="cloud"` dev jobs from `orch.db`, runs them in zero-credential
cloud sandboxes through the vendor-neutral `lib/qa_runners/` interface, pulls
uploaded handoff/artifact payloads back over scoped presigned S3 links, runs
sanitization + handoff validation, publishes tracker-native Issue/PR Artifacts
via `lib/artifact_store.py`, posts compact `orch:v1` handoff comments, cleans
up temporary S3 prefixes, and finishes jobs cleanly.

Kept strictly decoupled from `lib/qa_cloud.py` so cloud dev work evolves
independently of the active QA worker stream.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import sqlite3
import subprocess
import tarfile
import tempfile
import threading
import time
import weakref
from collections.abc import Callable, Mapping, Sequence
from contextlib import nullcontext
from dataclasses import dataclass, replace
from pathlib import Path, PurePosixPath
from typing import Literal, Protocol

from lib import artifact_store, cloud_bundle, epoch, lane_limit, telemetry
from lib.brief.cloud_dev import (
    CloudBrief,
    CloudTelemetryForm,
    CloudUploadTargets,
    expected_plan_round,
    render_cloud_build_brief,
    render_cloud_fix_brief,
    render_cloud_plan_brief,
    resolve_base_ref,
)
from lib.cloud_telemetry import BATCH_MAX_BYTES, CloudRunFollower, telemetry_prefix
from lib.factory_md import FactoryConfig
from lib.github_actions import TOKEN_VARIABLES
from lib.handoff import HandoffError, parse_comment, plan_estimate
from lib.qa_runners import (
    Lane,
    LaunchError,
    LaunchFailed,
    Runner,
    RunnerOutage,
    UsageLimit,
    submission_uncertain,
)
from lib.qa_storage import Storage, StorageError, UploadLink, check_id
from lib.queue import CLOUD_DEV_RECIPIENTS, Job, QueueError, SQLiteJobQueue, claim_order, job_from_row

CLOUD_DEV_RUNNERS: tuple[str, ...] = ("claude-cloud", "cursor-cloud")
_RECIPIENT_PREFERRED_RUNNER: dict[str, str] = {
    "claude": "claude-cloud",
    "cursor": "cursor-cloud",
}
_RUNNER_HARNESS: dict[str, str] = {"claude-cloud": "claude", "cursor-cloud": "cursor"}
_SHA40_RE = re.compile(r"^[0-9a-fA-F]{40}$")
DEV_RECIPIENTS: tuple[str, ...] = CLOUD_DEV_RECIPIENTS
HANDOFF_KEY_NAME = "handoff.md"
MANIFEST_KEY_NAME = "manifest.json"
ARTIFACTS_KEY_NAME = "artifacts.tar.gz"
BUNDLE_KEY_NAME = "changes.bundle"

HANDOFF_MAX_BYTES = 1024 * 1024
MANIFEST_MAX_BYTES = 512 * 1024
ARTIFACTS_ARCHIVE_MAX_BYTES = 100 * 1024 * 1024
ARTIFACTS_EXTRACT_MAX_BYTES = 64 * 1024 * 1024
ARTIFACTS_MAX_FILES = 64
ARTIFACTS_MAX_MEMBERS = 256
BUNDLE_MAX_BYTES = 50 * 1024 * 1024
UPLOAD_ALLOWANCE_SECONDS = 300
TELEMETRY_DRAIN_SECONDS = 20.0
RUNNER_BACKOFF_SECONDS = 120.0
DEFAULT_MAX_CONCURRENT = 4
DEFAULT_SUPPORTED_ACTIONS: tuple[str, ...] = ("plan",)

RunState = Literal["launching", "launched", "done", "failed"]
PublishedExitReason = Literal["failed", "timed out", "cancelled"]

_SCHEMA = """
CREATE TABLE IF NOT EXISTS cloud_dev_runs (
    job_id TEXT PRIMARY KEY,
    repo TEXT NOT NULL,
    ticket_id TEXT NOT NULL,
    action TEXT NOT NULL,
    recipient TEXT NOT NULL,
    runner TEXT NOT NULL,
    environment TEXT NOT NULL,
    lane_id TEXT NOT NULL DEFAULT '',
    base_ref TEXT NOT NULL DEFAULT '',
    agent_id TEXT NOT NULL DEFAULT '',
    agent_url TEXT NOT NULL DEFAULT '',
    state TEXT NOT NULL CHECK (state IN ('launching', 'launched', 'done', 'failed')),
    artifact_prefix TEXT NOT NULL,
    boot_app INTEGER NOT NULL DEFAULT 0,
    boot_reason TEXT NOT NULL DEFAULT '',
    started_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    finished_at REAL,
    error TEXT
)
"""

_BACKOFF_SCHEMA = """
CREATE TABLE IF NOT EXISTS cloud_dev_backoff (
    runner TEXT PRIMARY KEY,
    until REAL NOT NULL,
    reason TEXT NOT NULL DEFAULT ''
)
"""


def ensure_tables(connection: sqlite3.Connection) -> None:
    connection.execute(_SCHEMA)
    connection.execute(_BACKOFF_SCHEMA)
    cols = {str(r[1]) for r in connection.execute("PRAGMA table_info(cloud_dev_runs)")}
    if "lane_id" not in cols:
        connection.execute("ALTER TABLE cloud_dev_runs ADD COLUMN lane_id TEXT NOT NULL DEFAULT ''")
    if "base_ref" not in cols:
        connection.execute("ALTER TABLE cloud_dev_runs ADD COLUMN base_ref TEXT NOT NULL DEFAULT ''")


def dev_prefix(repo: str, job_id: str) -> str:
    repo_name = check_id(repo.split("/")[-1], "repo name")
    clean_job = check_id(job_id, "job_id")
    return f"dev/{repo_name}/{clean_job}/"


def _upload_expiry(timeout_seconds: int) -> int:
    return max(300, int(timeout_seconds) + UPLOAD_ALLOWANCE_SECONDS)


def mint_upload_targets(
    storage: Storage,
    repo: str,
    job_id: str,
    *,
    timeout_seconds: int,
    include_bundle: bool = False,
) -> tuple[str, CloudUploadTargets]:
    prefix = dev_prefix(repo, job_id)
    expires_s = _upload_expiry(timeout_seconds)
    handoff = storage.sign_upload(prefix + HANDOFF_KEY_NAME, HANDOFF_MAX_BYTES, expires_s)
    manifest = storage.sign_upload(prefix + MANIFEST_KEY_NAME, MANIFEST_MAX_BYTES, expires_s)
    artifacts = storage.sign_upload(
        prefix + ARTIFACTS_KEY_NAME, ARTIFACTS_ARCHIVE_MAX_BYTES, expires_s
    )
    bundle: UploadLink | None = None
    if include_bundle:
        bundle = storage.sign_upload(prefix + BUNDLE_KEY_NAME, BUNDLE_MAX_BYTES, expires_s)
    return prefix, CloudUploadTargets(
        handoff=handoff,
        manifest=manifest,
        artifacts=artifacts,
        bundle=bundle,
    )


class ArtifactArchiveError(ValueError):
    """Raised when a cloud artifacts archive fails structural or bomb-safety checks."""


def _safe_member_relpath(raw_name: str) -> PurePosixPath:
    if not raw_name or "\x00" in raw_name or "\\" in raw_name or ":" in raw_name:
        raise ArtifactArchiveError(f"forbidden archive member path: {raw_name!r}")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in raw_name):
        raise ArtifactArchiveError(f"control character in archive member path: {raw_name!r}")
    cleaned = raw_name
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    if cleaned.startswith("/") or not cleaned:
        raise ArtifactArchiveError(f"absolute or empty archive member path: {raw_name!r}")
    path = PurePosixPath(cleaned)
    if any(part in ("", ".", "..") for part in path.parts):
        raise ArtifactArchiveError(f"path traversal in archive member: {raw_name!r}")
    return path


def extract_artifacts_safely(
    archive: Path,
    dest_dir: Path,
    *,
    max_files: int = ARTIFACTS_MAX_FILES,
    max_members: int = ARTIFACTS_MAX_MEMBERS,
    max_total_bytes: int = ARTIFACTS_EXTRACT_MAX_BYTES,
) -> dict[str, Path]:
    """Safely extract regular files from a gzipped tar archive under `dest_dir`.

    Streams tar members (never `getmembers()`), capping total member headers
    (including directories), extracted file count, and streamed uncompressed
    bytes while rejecting ZipSlip traversal, symlinks/hardlinks/devices/FIFOs,
    colon paths, and case-insensitive path collisions.
    """
    dest_root = dest_dir.resolve()
    dest_root.mkdir(parents=True, exist_ok=True)
    extracted: dict[str, Path] = {}
    seen_lower: set[str] = set()
    member_count = 0
    total_bytes = 0
    try:
        with tarfile.open(archive, mode="r:gz") as tf:
            for member in tf:
                member_count += 1
                if member_count > max_members:
                    raise ArtifactArchiveError(f"archive exceeds max_members ({max_members})")
                if member.isdir():
                    continue
                if member.issym() or member.islnk() or not member.isfile():
                    raise ArtifactArchiveError(
                        f"non-regular archive member refused: {member.name!r}"
                    )
                if member.size < 0:
                    raise ArtifactArchiveError(f"negative member size: {member.name!r}")
                rel = _safe_member_relpath(member.name)
                key = rel.as_posix()
                lower_key = key.casefold()
                if lower_key in seen_lower:
                    raise ArtifactArchiveError(f"duplicate or colliding archive member: {key!r}")
                if len(extracted) >= max_files:
                    raise ArtifactArchiveError(f"archive exceeds max_files ({max_files})")
                target = (dest_root / Path(*rel.parts)).resolve()
                if not target.is_relative_to(dest_root):
                    raise ArtifactArchiveError(f"archive member escapes destination: {key!r}")
                target.parent.mkdir(parents=True, exist_ok=True)
                src = tf.extractfile(member)
                if src is None:
                    raise ArtifactArchiveError(f"unreadable archive member: {key!r}")
                with src, target.open("wb") as dst:
                    while True:
                        chunk = src.read(65536)
                        if not chunk:
                            break
                        total_bytes += len(chunk)
                        if total_bytes > max_total_bytes:
                            raise ArtifactArchiveError(
                                f"archive exceeds max_total_bytes ({max_total_bytes})"
                            )
                        dst.write(chunk)
                seen_lower.add(lower_key)
                extracted[key] = target
    except ArtifactArchiveError:
        raise
    except (tarfile.TarError, OSError, EOFError) as exc:
        raise ArtifactArchiveError(f"invalid artifacts archive: {exc}") from None
    return extracted


@dataclass(frozen=True)
class ManifestAttachment:
    file: str
    alt: str


@dataclass(frozen=True)
class ArtifactManifest:
    artifact_name: str
    artifact_type: artifact_store.ArtifactType
    summary: str
    attachments: tuple[ManifestAttachment, ...] = ()


def parse_manifest(raw: bytes) -> ArtifactManifest:
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise ArtifactArchiveError(f"manifest.json is not valid UTF-8 JSON: {exc}") from None
    if not isinstance(data, dict):
        raise ArtifactArchiveError("manifest.json must be a JSON object")
    name = str(data.get("artifact_name") or "cloud-dev-context").strip()
    raw_type = data.get("artifact_type", "generic")
    if raw_type not in artifact_store.ARTIFACT_TYPES:
        raise ArtifactArchiveError(f"unsupported artifact_type in manifest.json: {raw_type!r}")
    summary = str(data.get("summary") or "").strip()
    raw_att = data.get("attachments")
    if raw_att is None:
        raw_att = []
    if not isinstance(raw_att, list):
        raise ArtifactArchiveError("manifest.json attachments must be a list")
    attachments: list[ManifestAttachment] = []
    for item in raw_att:
        if not isinstance(item, dict):
            raise ArtifactArchiveError("each manifest attachment must be an object")
        fname = item.get("file")
        alt = item.get("alt")
        if not isinstance(fname, str) or not fname.strip():
            raise ArtifactArchiveError("manifest attachment requires non-empty string 'file'")
        if not isinstance(alt, str) or not alt.strip():
            raise ArtifactArchiveError("manifest attachment requires non-empty string 'alt'")
        rel = _safe_member_relpath(fname.strip()).as_posix()
        attachments.append(ManifestAttachment(file=rel, alt=alt.strip()))
    return ArtifactManifest(
        artifact_name=name,
        artifact_type=raw_type,
        summary=summary,
        attachments=tuple(attachments),
    )


def _fetch_once(storage: Storage, prefix: str, dest: Path, max_bytes: int) -> bool:
    return dest.exists() or storage.fetch(prefix + dest.name, dest, max_bytes)


class CommentPoster(Protocol):
    """Posts an `orch:v1` handoff comment idempotently and returns its platform comment ID."""

    def post_comment(self, job: Job, body: str, *, marker: str) -> str: ...


class BundleFinalizer(Protocol):
    """CDW-07/08 hook for verifying & pushing `changes.bundle` on build/fix jobs."""

    def finalize_bundle(
        self,
        job: Job,
        factory: FactoryConfig,
        bundle_path: Path,
        handoff_text: str,
    ) -> object:
        """Verify/push bundle and return `BundleResult` or `(pushed_head_sha, updated_handoff_text)`."""


class BriefBuilder(Protocol):
    """Optional hook for custom cloud brief rendering (e.g. build/fix in CDW-08)."""

    def __call__(
        self,
        job: Job,
        factory: FactoryConfig,
        targets: CloudUploadTargets,
        visibility: artifact_store.ArtifactVisibility,
    ) -> CloudBrief: ...


@dataclass(frozen=True)
class CloudRepoContext:
    factory: FactoryConfig
    visibility: artifact_store.ArtifactVisibility = "public"
    tracker: str = "github"
    held: bool = False  # only runs already launched may use it


@dataclass(frozen=True)
class TickSummary:
    launched: tuple[str, ...] = ()
    finished: tuple[str, ...] = ()
    failed: tuple[str, ...] = ()
    released: tuple[str, ...] = ()
    heartbeated: tuple[str, ...] = ()


def _handoff_marker(job_id: str) -> str:
    return f"<!-- cloud-dev-handoff {job_id} -->"


def _round_number_of(raw: str | None) -> int | None:
    if not raw:
        return None
    head, _, _ = raw.partition("/")
    return int(head) if head.isdigit() else None


def _validate_handoff_text(
    job: Job,
    text: str,
    *,
    visibility: artifact_store.ArtifactVisibility,
) -> str:
    cleaned = text.strip()
    if not cleaned:
        raise ValueError("handoff.md is empty")
    artifact_store.validate_and_check_safety(
        artifact_store.ArtifactDraft(
            repo=job.request.repo,
            target_id=str(job.request.ticket_id),
            scope="issue",
            name="handoff-check",
            body=cleaned,
            artifact_type="generic",
            visibility=visibility,
        )
    )
    try:
        parsed = parse_comment(cleaned)
    except HandoffError as exc:
        raise ValueError(f"invalid orch:v1 handoff header: {exc}") from None

    fields = parsed.as_dict()
    kind = fields.get("kind")
    expected_from = f"{job.request.recipient}-bot"
    if fields.get("from") != expected_from:
        raise ValueError(
            f"handoff from={fields.get('from')!r} does not match expected {expected_from!r}"
        )
    expected_role = "reviewer" if job.request.action == "review" else "builder"
    if fields.get("role") != expected_role:
        raise ValueError(
            f"handoff role={fields.get('role')!r} does not match expected {expected_role!r}"
        )

    if job.request.action == "plan":
        if kind not in ("plan", "questions"):
            raise ValueError(f"expected kind=plan or kind=questions, got kind={kind!r}")
        if kind == "plan":
            detail = json.loads(job.request.detail) if job.request.detail else {}
            exp_round = expected_plan_round(
                detail if isinstance(detail, dict) else {}, job.request.detail
            )
            got_round = _round_number_of(fields.get("round"))
            if got_round != exp_round:
                raise ValueError(
                    f"plan handoff round={fields.get('round')!r} does not match expected round {exp_round}/2"
                )
            if plan_estimate(parsed.body) is None:
                raise ValueError("plan handoff is missing required `Estimate: <n>` line")
    elif job.request.action in ("build", "fix"):
        if kind not in ("ready", "questions", "stuck"):
            raise ValueError(
                f"expected kind=ready/questions/stuck for {job.request.action}, got kind={kind!r}"
            )
    return cleaned


def _append_artifact_links(handoff_text: str, published: Sequence[artifact_store.PublishedArtifact]) -> str:
    block = artifact_store.format_artifact_links(published).strip()
    if not block:
        return handoff_text
    return f"{handoff_text.rstrip()}\n\n{block}\n"


def repo_visibility(repo: str) -> artifact_store.ArtifactVisibility:
    """Query GitHub visibility for `repo`, failing closed to `'public'` on error."""
    env = {k: v for k, v in os.environ.items() if k not in TOKEN_VARIABLES}
    proc = subprocess.run(
        ["gh", "repo", "view", repo, "--json", "isPrivate"],
        capture_output=True,
        timeout=30,
        env=env,
        check=False,
    )
    if proc.returncode != 0:
        return "public"
    try:
        data = json.loads(proc.stdout.decode("utf-8"))
    except ValueError:
        return "public"
    return "private" if data.get("isPrivate") is True else "public"


def issue_target_from_job(job: Job, tracker: str) -> str:
    """Resolve the issue identifier for `job` (handling `#7565` strings and ints)."""
    detail = json.loads(job.request.detail) if job.request.detail else {}
    if isinstance(detail, dict) and tracker == "github":
        source_issue = detail.get("source_issue")
        if isinstance(source_issue, int) and not isinstance(source_issue, bool) and source_issue > 0:
            return str(source_issue)
        if isinstance(source_issue, str):
            stripped = source_issue.strip().lstrip("#")
            if stripped.isdigit() and int(stripped) > 0:
                return stripped
    return str(job.request.ticket_id).strip().lstrip("#") if tracker == "github" else str(job.request.ticket_id)


def pr_target_from_job(job: Job) -> str | None:
    detail = json.loads(job.request.detail) if job.request.detail else {}
    if isinstance(detail, dict):
        pr_num = detail.get("pr_number")
        if pr_num is not None:
            s = str(pr_num).strip().lstrip("#")
            if s.isdigit() and int(s) > 0:
                return s
    return None


def _log_once(log: Callable[[str], None]) -> Callable[[str], None]:
    seen: set[str] = set()

    def emit(message: str) -> None:
        if message not in seen:
            seen.add(message)
            log(message)

    return emit


def _close_follower(followers: dict[str, CloudRunFollower], job_id: str, log: Callable[[str], None]) -> None:
    follower = followers.pop(job_id, None)
    if follower is None:
        return
    try:
        follower.close()
    except Exception as exc:
        log(f"cloud-dev {job_id[:8]}: telemetry follower not closed ({type(exc).__name__})")


def _close_followers(followers: dict[str, CloudRunFollower], log: Callable[[str], None]) -> None:
    for job_id in list(followers):
        _close_follower(followers, job_id, log)


def _ended_job_exit(job: Job | None) -> tuple[int, PublishedExitReason | None]:
    if job is not None and job.state == "done":
        # The worker stopped after finishing the job and before closing its run row.
        return 0, None
    if job is not None and job.state == "failed":
        return 1, "failed"
    return 143, "cancelled"


class CloudJobWorker:
    """Poll-driven coordinator for cloud-routed dev jobs (`plan`, plus extensible `build`/`fix`)."""

    def __init__(
        self,
        queue: SQLiteJobQueue,
        *,
        storage: Storage | Callable[[str], Storage],
        runners: Mapping[str, Runner],
        repo_context: Callable[[str], CloudRepoContext | None],
        poster: CommentPoster,
        may_write: Callable[[Job], None] = lambda _job: None,
        database_fault: Callable[[str], str | None] = lambda _repo: None,
        publisher_for: Callable[[str], artifact_store.ArtifactPublisher] | None = None,
        shares_usage_with: Mapping[str, str] | None = None,
        supported_actions: Sequence[str] = DEFAULT_SUPPORTED_ACTIONS,
        recipients: Sequence[str] = DEV_RECIPIENTS,
        max_concurrent: int = DEFAULT_MAX_CONCURRENT,
        brief_builders: Mapping[str, BriefBuilder] | None = None,
        bundle_finalizer: BundleFinalizer | None = None,
        recovery_dir: Path | None = None,
        clock: Callable[[], float] = time.time,
        log: Callable[[str], None] | None = None,
        telemetry_environ: Mapping[str, str] | None = None,
        follow_in_background: bool = True,
    ) -> None:
        self.queue = queue
        self._storage_for: Callable[[str], Storage] = (
            storage if callable(storage) else (lambda _repo: storage)
        )
        self.runners = dict(runners)
        self.repo_context = repo_context
        self.poster = poster
        self.may_write = may_write  # raises when the job's ticket is no longer this Factory's
        self.database_fault = database_fault  # why a repo's recorded runs are another Factory's
        self.publisher_for = publisher_for or (lambda tracker: artifact_store.select_publisher(tracker))
        self.shares_usage_with = (
            {"claude-cloud": "claude"} if shares_usage_with is None else dict(shares_usage_with)
        )
        self.supported_actions = frozenset(supported_actions)
        self.recipients = tuple(recipients)
        self.max_concurrent = max(1, int(max_concurrent))
        self.brief_builders = dict(brief_builders or {})
        self.bundle_finalizer = bundle_finalizer
        self.recovery_dir = (recovery_dir or queue.path.parent / "cloud-dev-recovery").absolute()
        self.clock = clock
        self.log = log or (lambda _msg: None)
        self._telemetry_environ = os.environ if telemetry_environ is None else telemetry_environ
        self._follow_in_background = follow_in_background
        self._telemetry_log = _log_once(self.log)
        self._followers: dict[str, CloudRunFollower] = {}
        self._drains: dict[str, threading.Thread] = {}
        # `--once` and SIGTERM exit without calling close().
        weakref.finalize(self, _close_followers, self._followers, self._telemetry_log)
        with self.queue.connect() as conn:
            ensure_tables(conn)
            conn.commit()

    def close(self) -> None:
        """Stop following every run; a new worker on the same database resumes them."""
        _close_followers(self._followers, self._telemetry_log)
        self._drains.clear()

    def has_active_work(self) -> bool:
        with self.queue.connect() as conn:
            ensure_tables(conn)
            row = conn.execute(
                "SELECT 1 FROM cloud_dev_runs WHERE state IN ('launching', 'launched') LIMIT 1"
            ).fetchone()
            return row is not None

    def _active_runs(self) -> list[sqlite3.Row]:
        with self.queue.connect() as conn:
            ensure_tables(conn)
            return list(
                conn.execute(
                    "SELECT * FROM cloud_dev_runs WHERE state IN ('launching', 'launched')"
                    " ORDER BY started_at, job_id"
                ).fetchall()
            )

    def _own_runs(self) -> list[sqlite3.Row]:
        """The active runs, without any that a copied database has from another machine."""
        return [run for run in self._active_runs() if self.database_fault(str(run["repo"])) is None]

    def _runner_backed_off(self, connection: sqlite3.Connection, runner_name: str, now: float) -> bool:
        row = connection.execute(
            "SELECT until FROM cloud_dev_backoff WHERE runner = ?", (runner_name,)
        ).fetchone()
        if row is None:
            return False
        until = epoch.cell(row[0])
        return until is not None and now < until

    def _record_runner_backoff(self, runner_name: str, *, until: float, reason: str) -> None:
        with self.queue.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            ensure_tables(conn)
            conn.execute(
                "INSERT INTO cloud_dev_backoff (runner, until, reason) VALUES (?, ?, ?)"
                " ON CONFLICT(runner) DO UPDATE SET until = max(cloud_dev_backoff.until, excluded.until),"
                " reason = excluded.reason",
                (runner_name, until, reason[:200]),
            )
            conn.commit()

    def _load_job(self, job_id: str) -> Job | None:
        with self.queue.connect() as conn:
            row = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
            if row is None:
                return None
            return job_from_row(row, conn)

    def _ordered_runners(
        self,
        connection: sqlite3.Connection,
        factory: FactoryConfig,
        now: float,
        *,
        recipient: str | None = None,
    ) -> list[tuple[str, str, Runner]]:
        if factory.qa is None:
            return []
        eligible: list[tuple[str, str, Runner]] = []
        for spec in factory.qa.runners:
            if spec.name not in CLOUD_DEV_RUNNERS:
                continue
            runner = self.runners.get(spec.name)
            if runner is None:
                continue
            if self._runner_backed_off(connection, spec.name, now):
                continue
            shared_recipient = self.shares_usage_with.get(spec.name)
            if (
                shared_recipient is not None
                and lane_limit.recipient_paused(connection, shared_recipient, now, None) is not None
            ):
                continue
            eligible.append((spec.name, spec.environment, runner))
        preferred = _RECIPIENT_PREFERRED_RUNNER.get(recipient or "")
        if preferred:
            eligible.sort(key=lambda item: (0 if item[0] == preferred else 1))
        return eligible

    def _select_runner(
        self,
        connection: sqlite3.Connection,
        factory: FactoryConfig,
        now: float,
        *,
        recipient: str | None = None,
    ) -> tuple[str, str, Runner] | None:
        ordered = self._ordered_runners(connection, factory, now, recipient=recipient)
        return ordered[0] if ordered else None

    @staticmethod
    def _lane_git_refs(job: Job, factory: FactoryConfig) -> tuple[str, tuple[str, ...]]:
        """Always launch runners from the trusted `factory.base_branch` checkout.

        Passing a per-PR commit SHA or feature branch as `Lane.base_ref` makes
        `claude-cloud` create a fresh untrusted checkout directory per ticket/commit
        and fail closed on workspace trust. Launching from `factory.base_branch`
        reuses the operator-trusted checkout while pre-fetching 40-char PR SHAs
        into `refs/tags/factory-qa/<sha>` via `Lane.commits`.
        """
        start_ref = resolve_base_ref(job, factory)
        if _SHA40_RE.fullmatch(start_ref):
            return factory.base_branch, (start_ref.lower(),)
        return factory.base_branch, ()

    def _render_brief(
        self,
        job: Job,
        ctx: CloudRepoContext,
        targets: CloudUploadTargets,
    ) -> CloudBrief:
        builder = self.brief_builders.get(job.request.action)
        if builder is not None:
            return builder(job, ctx.factory, targets, ctx.visibility)
        if job.request.action == "plan":
            return render_cloud_plan_brief(
                job,
                ctx.factory,
                targets,
                visibility=ctx.visibility,
            )
        if job.request.action == "build":
            return render_cloud_build_brief(
                job,
                ctx.factory,
                targets,
                visibility=ctx.visibility,
            )
        if job.request.action == "fix":
            return render_cloud_fix_brief(
                job,
                ctx.factory,
                targets,
                visibility=ctx.visibility,
            )
        raise ValueError(f"no cloud brief builder registered for action {job.request.action!r}")

    def _mint_telemetry_form(self, storage: Storage, prefix: str, job: Job) -> UploadLink | None:
        if not telemetry.enabled(self._telemetry_environ):
            return None
        try:
            return storage.sign_upload_prefix(
                telemetry_prefix(prefix, job.request.attempt),
                BATCH_MAX_BYTES,
                _upload_expiry(job.request.timeout_seconds),
            )
        except Exception as exc:
            self._telemetry_log(f"cloud-dev {job.id[:8]}: telemetry form not signed ({type(exc).__name__})")
            return None

    def _render_briefs(
        self,
        job: Job,
        ctx: CloudRepoContext,
        targets: CloudUploadTargets,
        form: UploadLink | None,
        runner_names: Sequence[str],
    ) -> dict[str, CloudBrief]:
        """One brief per runner. The collector is left out of a brief it would clip."""
        plain = self._render_brief(job, ctx, targets)
        briefs = dict.fromkeys(runner_names, plain)
        if form is None:
            return briefs
        try:
            for name in runner_names:
                collector = CloudTelemetryForm(
                    link=form, job_id=job.id, attempt=job.request.attempt, harness=_RUNNER_HARNESS[name]
                )
                brief = self._render_brief(job, ctx, replace(targets, telemetry=collector))
                if brief.truncated:
                    self._telemetry_log(f"cloud-dev {job.id[:8]}: brief without telemetry (no room)")
                else:
                    briefs[name] = brief
        except Exception as exc:
            self._telemetry_log(f"cloud-dev {job.id[:8]}: brief without telemetry ({type(exc).__name__})")
        return briefs

    def _ensure_follower(
        self, job: Job, runner_name: str, prefix: str, upload_links: Sequence[UploadLink] = ()
    ) -> None:
        if job.id in self._followers or not telemetry.enabled(self._telemetry_environ):
            return
        try:
            follower = CloudRunFollower(
                self._storage_for(job.request.repo),
                connect=self.queue.connect,
                database=self.queue.path,
                job_id=job.id,
                attempt=job.request.attempt,
                bot=f"{job.request.recipient}-bot",
                repo=job.request.repo,
                harness=_RUNNER_HARNESS[runner_name],
                artifact_prefix=prefix,
                log=self._telemetry_log,
                environ=self._telemetry_environ,
                upload_links=upload_links,
                background=self._follow_in_background,
            )
            if follower.start():
                self._followers[job.id] = follower
        except Exception as exc:
            self._telemetry_log(f"cloud-dev {job.id[:8]}: telemetry not followed ({type(exc).__name__})")

    def _drain_telemetry(self, job_id: str, deadline: float | None) -> None:
        """Ingest what the run has uploaded.

        Storage still busy at `deadline` must not hold up the loop's heartbeats. `--once` has no later
        tick, so it passes None: read everything, unless storage yields no batch for a whole
        `TELEMETRY_DRAIN_SECONDS`."""
        follower = self._followers.get(job_id)
        if follower is None:
            return
        def wait(reader: threading.Thread) -> bool:
            if deadline is not None:
                reader.join(max(0.0, deadline - time.monotonic()))
            else:
                read = -1
                while reader.is_alive() and follower.batches_read > read:
                    read = follower.batches_read
                    reader.join(TELEMETRY_DRAIN_SECONDS)
            if reader.is_alive():
                return False
            self._drains.pop(job_id, None)
            return True

        existing = self._drains.get(job_id)
        if existing is not None:
            if existing.is_alive():
                if not wait(existing):
                    return
                if deadline is not None and time.monotonic() >= deadline:
                    return
            else:
                self._drains.pop(job_id, None)

        def poll() -> None:
            try:
                follower.poll_once()
            except Exception as exc:
                self._telemetry_log(f"cloud-dev {job_id[:8]}: telemetry not read ({type(exc).__name__})")

        try:
            reader = threading.Thread(target=poll, daemon=True)
            reader.start()
        except RuntimeError as exc:
            self._telemetry_log(f"cloud-dev {job_id[:8]}: telemetry not read ({type(exc).__name__})")
            return
        self._drains[job_id] = reader
        if wait(reader) and deadline is None and follower.batches_read:
            try:
                follower.flush()
            except Exception as exc:
                self._telemetry_log(f"cloud-dev {job_id[:8]}: telemetry not read ({type(exc).__name__})")

    def _finish_telemetry(self, job_id: str, code: int, reason: PublishedExitReason | None) -> None:
        self._drains.pop(job_id, None)
        follower = self._followers.pop(job_id, None)
        if follower is None:
            return
        try:
            if not follower.finish(code, reason):
                self._telemetry_log(f"cloud-dev {job_id[:8]}: final telemetry row not written")
        except Exception as exc:
            self._telemetry_log(f"cloud-dev {job_id[:8]}: telemetry not finished ({type(exc).__name__})")

    def _record_prelaunch(
        self,
        job: Job,
        *,
        runner_name: str,
        environment: str,
        lane_id: str,
        base_ref: str,
        prefix: str,
        brief: CloudBrief,
        now: float,
    ) -> None:
        with self.queue.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            ensure_tables(conn)
            conn.execute(
                """
                INSERT OR REPLACE INTO cloud_dev_runs (
                    job_id, repo, ticket_id, action, recipient, runner, environment,
                    lane_id, base_ref, agent_id, agent_url, state, artifact_prefix,
                    boot_app, boot_reason, started_at, updated_at, finished_at, error
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, '', '', 'launching', ?, ?, ?, ?, ?, NULL, NULL)
                """,
                (
                    job.id,
                    job.request.repo,
                    job.request.ticket_id,
                    job.request.action,
                    job.request.recipient,
                    runner_name,
                    environment,
                    lane_id,
                    base_ref,
                    prefix,
                    1 if brief.boot_decision.requirement == "required" else 0,
                    brief.boot_decision.reason,
                    now,
                    now,
                ),
            )
            conn.commit()

    def _mark_launched(
        self,
        job_id: str,
        *,
        agent_id: str,
        agent_url: str,
        now: float,
    ) -> None:
        with self.queue.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            ensure_tables(conn)
            conn.execute(
                """
                UPDATE cloud_dev_runs
                SET agent_id = ?, agent_url = ?, state = 'launched', updated_at = ?, error = NULL
                WHERE job_id = ?
                """,
                (agent_id, agent_url, now, job_id),
            )
            conn.commit()

    def _delete_run_row(self, job_id: str) -> None:
        with self.queue.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            ensure_tables(conn)
            conn.execute("DELETE FROM cloud_dev_runs WHERE job_id = ?", (job_id,))
            conn.commit()

    def _finish_run_row(
        self,
        job_id: str,
        *,
        state: Literal["done", "failed"],
        now: float,
        exit_code: int,
        exit_reason: PublishedExitReason | None,
        error: str | None = None,
    ) -> None:
        # A crash after the run row leaves `launched` would leave the telemetry row live for good.
        self._finish_telemetry(job_id, exit_code, exit_reason)
        with self.queue.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            ensure_tables(conn)
            conn.execute(
                """
                UPDATE cloud_dev_runs
                SET state = ?, updated_at = ?, finished_at = ?, error = ?
                WHERE job_id = ?
                """,
                (state, now, now, error, job_id),
            )
            conn.commit()

    def _cleanup_prefix(self, repo: str, prefix: str) -> None:
        try:
            self._storage_for(repo).delete_prefix(prefix)
        except Exception as exc:
            self.log(f"cloud-dev cleanup {prefix}: {type(exc).__name__}: {exc}")

    def _safe_finish_queue(
        self, job: Job, *, handoff_comment_id: str | None
    ) -> None:
        latest = self._load_job(job.id)
        if latest is None or latest.state != "running":
            return
        try:
            self.queue.finish(
                job.id,
                owner=job.request.recipient,
                handoff_comment_id=handoff_comment_id,
            )
        except QueueError as exc:
            self.log(f"cloud-dev {job.id[:8]}: queue.finish skipped: {exc}")

    def _fail_job(
        self,
        job: Job,
        *,
        now: float,
        reason: str,
        prefix: str | None = None,
        exit_code: int = 1,
        exit_reason: PublishedExitReason = "failed",
    ) -> None:
        self.log(f"cloud-dev {job.id[:8]} {job.request.repo}#{job.request.ticket_id}: failed: {reason}")
        self._finish_run_row(
            job.id, state="failed", now=now, exit_code=exit_code, exit_reason=exit_reason, error=reason[:500]
        )
        self._safe_finish_queue(job, handoff_comment_id=None)
        if prefix:
            self._cleanup_prefix(job.request.repo, prefix)

    def _fail_secret_rejection(
        self,
        job: Job,
        work_dir: Path,
        *,
        now: float,
        prefix: str,
        rejection: cloud_bundle.BundleSecretError,
    ) -> None:
        try:
            saved = self._save_rejected_work(job, work_dir, now)
        except OSError as exc:
            self._fail_job(
                job,
                now=now,
                reason=(
                    f"rejected work kept in storage at {prefix} "
                    f"(local save failed: {type(exc).__name__}): {rejection}"
                ),
            )
            return
        self.log(
            f"cloud-dev {job.id[:8]}: to recover rejected work, run "
            f"`git fetch {saved / BUNDLE_KEY_NAME} HEAD` in a checkout"
        )
        self._fail_job(job, now=now, reason=f"rejected work saved to {saved}: {rejection}", prefix=prefix)

    def _save_rejected_work(self, job: Job, work_dir: Path, now: float) -> Path:
        self.recovery_dir.mkdir(parents=True, exist_ok=True)
        self.recovery_dir.chmod(0o700)
        saved = self.recovery_dir / f"{check_id(job.id, 'job_id')}-{int(now)}"
        saved.mkdir(mode=0o700)
        try:
            saved.chmod(0o700)
            for name in (HANDOFF_KEY_NAME, MANIFEST_KEY_NAME, ARTIFACTS_KEY_NAME, BUNDLE_KEY_NAME):
                source = work_dir / name
                if not source.exists():
                    continue
                fd = os.open(saved / name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
                with os.fdopen(fd, "wb") as dest, source.open("rb") as src:
                    os.fchmod(fd, 0o600)
                    shutil.copyfileobj(src, dest)
        except OSError:
            shutil.rmtree(saved, ignore_errors=True)
            raise
        return saved

    def _prepare_artifact_payload(
        self,
        job: Job,
        ctx: CloudRepoContext,
        storage: Storage,
        prefix: str,
        work_dir: Path,
        *,
        require_manifest: bool = False,
    ) -> tuple[ArtifactManifest | None, tuple[artifact_store.MediaAttachment, ...], Path | None]:
        manifest_path = work_dir / MANIFEST_KEY_NAME
        if not _fetch_once(storage, prefix, manifest_path, MANIFEST_MAX_BYTES):
            if require_manifest:
                raise ArtifactArchiveError(
                    f"UI {job.request.action} kind=ready requires self-verification manifest.json"
                )
            return None, (), None
        manifest = parse_manifest(manifest_path.read_bytes())
        attachments: list[artifact_store.MediaAttachment] = []
        extract_dir = work_dir / "extracted"
        if manifest.attachments:
            archive_path = work_dir / ARTIFACTS_KEY_NAME
            if not _fetch_once(storage, prefix, archive_path, ARTIFACTS_ARCHIVE_MAX_BYTES):
                raise ArtifactArchiveError("manifest.json lists attachments but artifacts.tar.gz is missing")
            extracted = extract_artifacts_safely(archive_path, extract_dir)
            for item in manifest.attachments:
                path = extracted.get(item.file)
                if path is None:
                    raise ArtifactArchiveError(f"manifest attachment {item.file!r} missing from artifacts.tar.gz")
                attachments.append(artifact_store.MediaAttachment(path=path, alt_text=item.alt))
        if require_manifest and not attachments:
            raise ArtifactArchiveError(
                f"UI {job.request.action} self-verification manifest.json must attach at least one visual proof screenshot or video"
            )
        if not attachments and not manifest.summary:
            return None, (), None
        # Pre-check safety before any git push so invalid/unsafe UI artifacts abort before pushing.
        pr_target = pr_target_from_job(job)
        if job.request.action in ("build", "fix") and pr_target is not None:
            pre_draft = artifact_store.ArtifactDraft(
                repo=job.request.repo,
                target_id=pr_target,
                scope="pull_request",
                name=manifest.artifact_name,
                body=manifest.summary or f"Cloud {job.request.action} artifact.",
                artifact_type=manifest.artifact_type,
                commit_oid="0" * 40,
                attachments=tuple(attachments),
                visibility=ctx.visibility,
            )
        else:
            pre_draft = artifact_store.ArtifactDraft(
                repo=job.request.repo,
                target_id=issue_target_from_job(job, ctx.tracker),
                scope="issue",
                name=manifest.artifact_name,
                body=manifest.summary or f"Cloud {job.request.action} artifact.",
                artifact_type=manifest.artifact_type,
                attachments=tuple(attachments),
                visibility=ctx.visibility,
            )
        artifact_store.validate_and_check_safety(
            pre_draft, attachment_root=extract_dir if attachments else None
        )
        return manifest, tuple(attachments), (extract_dir if attachments else None)

    def _publish_prepared_artifacts(
        self,
        job: Job,
        ctx: CloudRepoContext,
        manifest: ArtifactManifest | None,
        attachments: tuple[artifact_store.MediaAttachment, ...],
        extract_dir: Path | None,
        *,
        commit_oid: str | None = None,
    ) -> tuple[artifact_store.PublishedArtifact, ...]:
        if manifest is None:
            return ()
        body = manifest.summary or f"Cloud {job.request.action} artifact for {job.request.repo}#{job.request.ticket_id}."
        pr_target = pr_target_from_job(job)
        if job.request.action in ("build", "fix") and pr_target is not None and commit_oid:
            # Commit-linked PR artifacts ALWAYS publish to GitHub PR Artifacts (including private aut0 PRs).
            publisher = self.publisher_for("github")
            draft = artifact_store.ArtifactDraft(
                repo=job.request.repo,
                target_id=pr_target,
                scope="pull_request",
                name=manifest.artifact_name,
                body=body,
                artifact_type=manifest.artifact_type,
                commit_oid=commit_oid,
                attachments=attachments,
                visibility=ctx.visibility,
            )
        else:
            publisher = self.publisher_for(ctx.tracker)
            draft = artifact_store.ArtifactDraft(
                repo=job.request.repo,
                target_id=issue_target_from_job(job, ctx.tracker),
                scope="issue",
                name=manifest.artifact_name,
                body=body,
                artifact_type="plan" if job.request.action == "plan" else manifest.artifact_type,
                attachments=attachments,
                visibility=ctx.visibility,
            )
        artifact_store.validate_and_check_safety(draft, attachment_root=extract_dir)
        published = publisher.publish(draft)
        return (published,)

    @staticmethod
    def _unpack_bundle_result(res: object) -> tuple[str, str, str | None]:
        if hasattr(res, "head_sha") and hasattr(res, "handoff_text"):
            return (
                str(getattr(res, "head_sha")),
                str(getattr(res, "handoff_text")),
                getattr(res, "pr_number", None),
            )
        if isinstance(res, tuple) and len(res) == 2:
            return str(res[0]), str(res[1]), None
        if isinstance(res, tuple) and len(res) == 3:
            return str(res[0]), str(res[1]), (str(res[2]) if res[2] is not None else None)
        raise ValueError(f"unsupported finalize_bundle return value: {type(res).__name__}")

    @staticmethod
    def _job_with_pr(job: Job, pr_number: str | None) -> Job:
        if not pr_number or pr_target_from_job(job) == pr_number:
            return job
        detail = json.loads(job.request.detail) if job.request.detail else {}
        if not isinstance(detail, dict):
            detail = {}
        detail["pr_number"] = int(pr_number) if pr_number.isdigit() else pr_number
        return replace(job, request=replace(job.request, detail=json.dumps(detail)))

    def _collect_completed(
        self, run: sqlite3.Row, job: Job, now: float, *, downloads: Path | None = None
    ) -> Literal["done", "failed"]:
        ctx = self.repo_context(job.request.repo)
        prefix = str(run["artifact_prefix"])
        if ctx is None:
            self._fail_job(job, now=now, reason="repo context unavailable", prefix=prefix)
            return "failed"
        try:
            storage = self._storage_for(job.request.repo)
            with (
                nullcontext(downloads) if downloads else tempfile.TemporaryDirectory(prefix="cloud-dev-")
            ) as tmp:
                work_dir = Path(tmp)
                handoff_path = work_dir / HANDOFF_KEY_NAME
                if not _fetch_once(storage, prefix, handoff_path, HANDOFF_MAX_BYTES):
                    self._fail_job(
                        job, now=now, reason="missing handoff.md in cloud storage", prefix=prefix
                    )
                    return "failed"
                handoff_text = _validate_handoff_text(
                    job,
                    handoff_path.read_text(encoding="utf-8"),
                    visibility=ctx.visibility,
                )
                handoff_kind = parse_comment(handoff_text).as_dict().get("kind")
                require_self_verify = (
                    job.request.action in ("build", "fix")
                    and handoff_kind == "ready"
                    and bool(run["boot_app"])
                )
                # Validate artifacts (and required UI self-verification proof) BEFORE pushing code.
                manifest, attachments, extract_dir = self._prepare_artifact_payload(
                    job,
                    ctx,
                    storage,
                    prefix,
                    work_dir,
                    require_manifest=require_self_verify,
                )
                self.may_write(job)
                effective_job = job
                commit_oid: str | None = job.request.head
                if job.request.action in ("build", "fix") and handoff_kind == "ready":
                    if self.bundle_finalizer is None:
                        self._fail_job(
                            job, now=now, reason="bundle finalizer not configured", prefix=prefix
                        )
                        return "failed"
                    bundle_path = work_dir / BUNDLE_KEY_NAME
                    if not _fetch_once(storage, prefix, bundle_path, BUNDLE_MAX_BYTES):
                        self._fail_job(
                            job,
                            now=now,
                            reason="missing changes.bundle in cloud storage",
                            prefix=prefix,
                        )
                        return "failed"
                    # Verify and push code bundle BEFORE publishing commit-linked PR artifacts.
                    try:
                        raw_res = self.bundle_finalizer.finalize_bundle(
                            job, ctx.factory, bundle_path, handoff_text
                        )
                    except cloud_bundle.BundleSecretError as exc:
                        self._fail_secret_rejection(job, work_dir, now=now, prefix=prefix, rejection=exc)
                        return "failed"
                    commit_oid, handoff_text, resolved_pr = self._unpack_bundle_result(raw_res)
                    effective_job = self._job_with_pr(job, resolved_pr)
                    published = self._publish_prepared_artifacts(
                        effective_job,
                        ctx,
                        manifest,
                        attachments,
                        extract_dir,
                        commit_oid=commit_oid,
                    )
                else:
                    published = self._publish_prepared_artifacts(
                        effective_job,
                        ctx,
                        manifest,
                        attachments,
                        extract_dir,
                    )

                handoff_text = _append_artifact_links(handoff_text, published)
                handoff_text = _validate_handoff_text(
                    effective_job, handoff_text, visibility=ctx.visibility
                )
                marker = _handoff_marker(job.id)
                self.may_write(job)
                comment_id = self.poster.post_comment(effective_job, handoff_text, marker=marker)
        except (
            ArtifactArchiveError,
            artifact_store.ArtifactRefused,
            StorageError,
            ValueError,
            OSError,
            RuntimeError,
        ) as exc:
            self._fail_job(job, now=now, reason=f"{type(exc).__name__}: {exc}", prefix=prefix)
            return "failed"

        self._safe_finish_queue(job, handoff_comment_id=str(comment_id))
        self._finish_run_row(job.id, state="done", now=now, exit_code=0, exit_reason=None)
        self._cleanup_prefix(job.request.repo, prefix)
        return "done"

    def _download_complete_upload(self, run: sqlite3.Row, job: Job, work_dir: Path) -> bool:
        """Download every file the collector needs, or return False while one is not uploaded yet."""
        prefix = str(run["artifact_prefix"])
        storage = self._storage_for(job.request.repo)
        uploaded = {key.removeprefix(prefix) for key in storage.list_keys(prefix)}
        if not {HANDOFF_KEY_NAME, MANIFEST_KEY_NAME} <= uploaded:
            return False
        handoff_path = work_dir / HANDOFF_KEY_NAME
        if not storage.fetch(prefix + HANDOFF_KEY_NAME, handoff_path, HANDOFF_MAX_BYTES):
            return False
        try:
            kind = parse_comment(handoff_path.read_text(encoding="utf-8").strip()).as_dict().get("kind")
        except ValueError:
            return True
        needs_bundle = job.request.action in ("build", "fix") and kind == "ready"
        if needs_bundle and BUNDLE_KEY_NAME not in uploaded:
            return False
        manifest_path = work_dir / MANIFEST_KEY_NAME
        if not storage.fetch(prefix + MANIFEST_KEY_NAME, manifest_path, MANIFEST_MAX_BYTES):
            return False
        try:
            manifest = parse_manifest(manifest_path.read_bytes())
        except ValueError:
            return True
        if manifest.attachments and not (
            ARTIFACTS_KEY_NAME in uploaded
            and storage.fetch(
                prefix + ARTIFACTS_KEY_NAME, work_dir / ARTIFACTS_KEY_NAME, ARTIFACTS_ARCHIVE_MAX_BYTES
            )
        ):
            return False
        return not needs_bundle or storage.fetch(
            prefix + BUNDLE_KEY_NAME, work_dir / BUNDLE_KEY_NAME, BUNDLE_MAX_BYTES
        )

    def _collect_if_uploaded(
        self, run: sqlite3.Row, job: Job, runner: Runner, now: float
    ) -> Literal["done", "failed"] | None:
        """Stop and collect a run whose runner still says `running`; None while its upload is incomplete."""
        try:
            with tempfile.TemporaryDirectory(prefix="cloud-dev-") as tmp:
                if not self._download_complete_upload(run, job, Path(tmp)):
                    return None
                try:
                    runner.stop(str(run["agent_id"]))
                except Exception as exc:
                    self.log(f"cloud-dev {job.id[:8]}: stop after upload failed: {type(exc).__name__}: {exc}")
                return self._collect_completed(run, job, now, downloads=Path(tmp))
        except (StorageError, ValueError, OSError, RuntimeError) as exc:
            self.log(f"cloud-dev {job.id[:8]}: upload check error: {type(exc).__name__}: {exc}")
            return None

    def _reconcile_launching(
        self, run: sqlite3.Row, job: Job, runner: Runner, now: float
    ) -> Literal["recovered", "retry", "failed"]:
        """Recover a pre-launch row left behind by a worker crash between claim and launch."""
        recover_fn = getattr(runner, "recover", None)
        recovered = None
        if callable(recover_fn):
            ctx = self.repo_context(job.request.repo)
            fallback_ref = "main"
            commits: tuple[str, ...] = ()
            if ctx is not None:
                try:
                    fallback_ref, commits = self._lane_git_refs(job, ctx.factory)
                except ValueError:
                    fallback_ref = ctx.factory.base_branch
            else:
                raw_sha = job.request.head.strip() if isinstance(job.request.head, str) else ""
                if not raw_sha and job.request.detail:
                    try:
                        parsed_detail = json.loads(job.request.detail)
                    except ValueError:
                        parsed_detail = None
                    if isinstance(parsed_detail, dict) and isinstance(parsed_detail.get("start_head"), str):
                        raw_sha = parsed_detail["start_head"].strip()
                if _SHA40_RE.fullmatch(raw_sha):
                    commits = (raw_sha.lower(),)
            lane = Lane(
                lane_id=str(run["lane_id"]) or f"dev-{job.id[:12]}",
                brief="",
                repo=job.request.repo,
                base_ref=str(run["base_ref"]) or fallback_ref,
                environment_name=str(run["environment"]),
                model=None,
                commits=commits,
            )
            try:
                recovered = recover_fn(lane)
            except Exception as exc:
                self.log(f"cloud-dev {job.id[:8]}: recover error: {type(exc).__name__}: {exc}")
                return "retry"
        if recovered is not None:
            self._mark_launched(job.id, agent_id=recovered.agent_id, agent_url=recovered.url, now=now)
            return "recovered"
        self._fail_job(
            job,
            now=now,
            reason="orphaned pre-launch cloud dev run could not be recovered",
            prefix=str(run["artifact_prefix"]),
        )
        return "failed"

    def _poll_active(
        self, now: float, drain_deadline: float | None
    ) -> tuple[list[str], list[str], list[str]]:
        finished: list[str] = []
        failed: list[str] = []
        heartbeated: list[str] = []
        for run in self._own_runs():
            job_id = str(run["job_id"])
            job = self._load_job(job_id)
            runner = self.runners.get(str(run["runner"]))
            agent_id = str(run["agent_id"])
            prefix = str(run["artifact_prefix"])
            if job is None or job.state != "running":
                if runner is not None and agent_id:
                    try:
                        runner.stop(agent_id)
                    except Exception:
                        pass
                if job is not None and run["state"] == "launched":
                    self._ensure_follower(job, str(run["runner"]), prefix)
                    self._drain_telemetry(job_id, drain_deadline)
                exit_code, exit_reason = _ended_job_exit(job)
                self._finish_run_row(
                    job_id,
                    state="failed",
                    now=now,
                    exit_code=exit_code,
                    exit_reason=exit_reason,
                    error="job no longer running",
                )
                self._cleanup_prefix(str(run["repo"]), prefix)
                failed.append(job_id)
                continue
            if run["state"] == "launched":
                self._ensure_follower(job, str(run["runner"]), prefix)
                self._drain_telemetry(job_id, drain_deadline)
            if runner is None:
                self._fail_job(
                    job, now=now, reason=f"runner {run['runner']!r} not registered", prefix=prefix
                )
                failed.append(job_id)
                continue
            started_at = epoch.cell(run["started_at"]) or now
            if now - started_at >= job.request.timeout_seconds:
                if agent_id:
                    try:
                        runner.stop(agent_id)
                    except Exception:
                        pass
                self._fail_job(
                    job,
                    now=now,
                    reason="cloud dev job timed out",
                    prefix=prefix,
                    exit_code=124,
                    exit_reason="timed out",
                )
                failed.append(job_id)
                continue
            if run["state"] == "launching":
                rec_state = self._reconcile_launching(run, job, runner, now)
                if rec_state == "recovered":
                    try:
                        self.queue.heartbeat(job.id, owner=job.request.recipient)
                    except QueueError as exc:
                        self.log(f"cloud-dev {job_id[:8]}: heartbeat skipped: {exc}")
                    else:
                        heartbeated.append(job_id)
                    self._ensure_follower(job, str(run["runner"]), prefix)
                    self._drain_telemetry(job_id, drain_deadline)
                elif rec_state == "failed":
                    failed.append(job_id)
                continue
            try:
                status = runner.status(agent_id)
            except Exception as exc:
                self.log(f"cloud-dev {job_id[:8]}: status poll error: {type(exc).__name__}: {exc}")
                continue
            if status == "running":
                outcome = self._collect_if_uploaded(run, job, runner, now)
                if outcome is None:
                    try:
                        self.queue.heartbeat(job.id, owner=job.request.recipient)
                    except QueueError as exc:
                        self.log(f"cloud-dev {job_id[:8]}: heartbeat skipped: {exc}")
                    else:
                        heartbeated.append(job_id)
                    continue
            else:
                outcome = self._collect_completed(run, job, now)
            if outcome == "done":
                finished.append(job_id)
            else:
                failed.append(job_id)
        return finished, failed, heartbeated

    def _claim_and_launch(self, now: float) -> tuple[list[str], list[str], list[str]]:
        launched: list[str] = []
        failed: list[str] = []
        released: list[str] = []
        active_count = len(self._own_runs())
        if active_count >= self.max_concurrent:
            return launched, failed, released

        for recipient in self.recipients:
            while active_count < self.max_concurrent:
                excluded: set[str] = set()
                with self.queue.connect() as conn:
                    candidates = claim_order(conn, recipient, now=now, venue="cloud")
                    if not candidates:
                        break
                    for cand in candidates:
                        if cand.action not in self.supported_actions:
                            excluded.add(cand.id)
                            continue
                        ctx = self.repo_context(cand.repo)
                        if (
                            ctx is None
                            or ctx.held
                            or self.database_fault(cand.repo) is not None
                            or self._select_runner(conn, ctx.factory, now, recipient=recipient) is None
                        ):
                            excluded.add(cand.id)
                    if len(excluded) == len(candidates):
                        break

                job = self.queue.claim(
                    recipient,
                    excluded_job_ids=excluded,
                    venue="cloud",
                )
                if job is None:
                    break

                # P1 #6: Re-check supported_actions after claim to guard against concurrent enqueue race.
                if job.request.action not in self.supported_actions:
                    self.queue.release(job.id, owner=recipient)
                    released.append(job.id)
                    break

                ctx = self.repo_context(job.request.repo)
                with self.queue.connect() as conn:
                    runner_choices = (
                        []
                        if ctx is None or ctx.held or self.database_fault(job.request.repo) is not None
                        else self._ordered_runners(conn, ctx.factory, now, recipient=recipient)
                    )
                if ctx is None or not runner_choices:
                    self.queue.release(job.id, owner=recipient)
                    released.append(job.id)
                    break

                lane_id = f"dev-{job.id[:12]}"
                prefix: str | None = None
                try:
                    lane_base_ref, lane_commits = self._lane_git_refs(job, ctx.factory)
                    storage = self._storage_for(job.request.repo)
                    prefix, targets = mint_upload_targets(
                        storage,
                        job.request.repo,
                        job.id,
                        timeout_seconds=job.request.timeout_seconds,
                        include_bundle=job.request.action in ("build", "fix"),
                    )
                    telemetry_form = self._mint_telemetry_form(storage, prefix, job)
                    briefs = self._render_briefs(
                        job, ctx, targets, telemetry_form, [name for name, _, _ in runner_choices]
                    )
                except (StorageError, ValueError) as exc:
                    self._fail_job(
                        job, now=now, reason=f"{type(exc).__name__}: {exc}", prefix=prefix
                    )
                    failed.append(job.id)
                    continue

                upload_links = [
                    link
                    for link in (
                        targets.handoff, targets.manifest, targets.artifacts, targets.bundle, telemetry_form
                    )
                    if link is not None
                ]
                released_job = False
                for idx, (runner_name, environment, runner) in enumerate(runner_choices):
                    has_fallback = idx + 1 < len(runner_choices)
                    brief = briefs[runner_name]
                    lane = Lane(
                        lane_id=lane_id,
                        brief=brief.text,
                        repo=job.request.repo,
                        base_ref=lane_base_ref,
                        environment_name=environment,
                        model=None,
                        commits=lane_commits,
                    )
                    try:
                        # P1 #8: Persist 'launching' row before runner.launch so crash recovery finds it.
                        self._record_prelaunch(
                            job,
                            runner_name=runner_name,
                            environment=environment,
                            lane_id=lane_id,
                            base_ref=lane_base_ref,
                            prefix=prefix,
                            brief=brief,
                            now=now,
                        )
                        result = runner.launch(lane)
                    except UsageLimit as exc:
                        self._record_runner_backoff(
                            runner_name, until=now + RUNNER_BACKOFF_SECONDS, reason="usage-limit"
                        )
                        self.log(f"cloud-dev {job.id[:8]}: usage limit on {runner_name}: {exc}")
                        self._delete_run_row(job.id)
                        if has_fallback:
                            continue
                        self.queue.release(job.id, owner=recipient)
                        released.append(job.id)
                        released_job = True
                        break
                    except RunnerOutage as exc:
                        self._record_runner_backoff(
                            runner_name, until=now + RUNNER_BACKOFF_SECONDS, reason="runner-outage"
                        )
                        if submission_uncertain(exc):
                            recovered = None
                            recover_fn = getattr(runner, "recover", None)
                            if callable(recover_fn):
                                try:
                                    recovered = recover_fn(lane)
                                except Exception:
                                    recovered = None
                            if recovered is not None:
                                self._mark_launched(
                                    job.id,
                                    agent_id=recovered.agent_id,
                                    agent_url=recovered.url,
                                    now=now,
                                )
                                self._ensure_follower(job, runner_name, prefix, upload_links)
                                launched.append(job.id)
                                active_count += 1
                                break
                            self._fail_job(
                                job,
                                now=now,
                                reason=f"uncertain launch outage on {runner_name}",
                                prefix=prefix,
                            )
                            failed.append(job.id)
                            break
                        self.log(f"cloud-dev {job.id[:8]}: runner outage on {runner_name}: {exc}")
                        self._delete_run_row(job.id)
                        if has_fallback:
                            continue
                        self.queue.release(job.id, owner=recipient)
                        released.append(job.id)
                        released_job = True
                        break
                    except (LaunchFailed, LaunchError) as exc:
                        # Fail closed on LaunchFailed/LaunchError (matching qa_cloud.py):
                        # ClaudeCloudRunner raises LaunchFailed on post-submission errors where a
                        # cloud session may already exist, so never duplicate-launch on a fallback.
                        # Local policy refusals (e.g. MeteredApiLaunchDisabled) subclass RunnerOutage
                        # and already fail over cleanly in the RunnerOutage branch above.
                        self._fail_job(
                            job, now=now, reason=f"{type(exc).__name__}: {exc}", prefix=prefix
                        )
                        failed.append(job.id)
                        break

                    self._mark_launched(
                        job.id,
                        agent_id=result.agent_id,
                        agent_url=result.url,
                        now=now,
                    )
                    self._ensure_follower(job, runner_name, prefix, upload_links)
                    launched.append(job.id)
                    active_count += 1
                    break

                if released_job:
                    break
        return launched, failed, released

    def tick(self, *, once: bool = False) -> TickSummary:
        now = self.clock()
        drain_deadline = None if once else time.monotonic() + TELEMETRY_DRAIN_SECONDS
        finished, poll_failed, heartbeated = self._poll_active(now, drain_deadline)
        launched, launch_failed, released = self._claim_and_launch(now)
        for job_id in launched:
            self._drain_telemetry(job_id, drain_deadline)
        return TickSummary(
            launched=tuple(launched),
            finished=tuple(finished),
            failed=tuple((*poll_failed, *launch_failed)),
            released=tuple(released),
            heartbeated=tuple(heartbeated),
        )
