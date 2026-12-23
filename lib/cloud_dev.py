"""Standalone cloud dev job coordinator (`CloudJobWorker`, CDW-05 + CDW-06).

Claims `venue="cloud"` dev jobs from `orch.db`, runs them in zero-credential
cloud sandboxes through the vendor-neutral `lib/qa_runners/` interface, pulls
uploaded handoff/artifact payloads back over scoped presigned S3 links, runs
sanitization + handoff validation, publishes tracker-native Issue/PR Artifacts
via `lib/artifact_store.py`, posts compact `orch:v1` handoff comments, and
finishes jobs cleanly.

Kept strictly decoupled from `lib/qa_cloud.py` so cloud dev work evolves
independently of the active QA worker stream.
"""

from __future__ import annotations

import json
import sqlite3
import tarfile
import tempfile
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Literal, Protocol

from lib import artifact_store, epoch, lane_limit
from lib.brief.cloud_dev import CloudBrief, CloudUploadTargets, render_cloud_plan_brief
from lib.factory_md import FactoryConfig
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
from lib.queue import Job, SQLiteJobQueue, claim_order

CLOUD_DEV_RUNNERS: tuple[str, ...] = ("claude-cloud", "cursor-cloud")
DEV_RECIPIENTS: tuple[str, ...] = ("claude", "cursor", "codex")
HANDOFF_KEY_NAME = "handoff.md"
MANIFEST_KEY_NAME = "manifest.json"
ARTIFACTS_KEY_NAME = "artifacts.tar.gz"
BUNDLE_KEY_NAME = "changes.bundle"

HANDOFF_MAX_BYTES = 1024 * 1024
MANIFEST_MAX_BYTES = 512 * 1024
ARTIFACTS_ARCHIVE_MAX_BYTES = 100 * 1024 * 1024
ARTIFACTS_EXTRACT_MAX_BYTES = 64 * 1024 * 1024
ARTIFACTS_MAX_FILES = 64
BUNDLE_MAX_BYTES = 50 * 1024 * 1024
UPLOAD_ALLOWANCE_SECONDS = 300
RUNNER_BACKOFF_SECONDS = 120.0
DEFAULT_MAX_CONCURRENT = 4
DEFAULT_SUPPORTED_ACTIONS: tuple[str, ...] = ("plan",)

RunState = Literal["launched", "done", "failed"]

_SCHEMA = """
CREATE TABLE IF NOT EXISTS cloud_dev_runs (
    job_id TEXT PRIMARY KEY,
    repo TEXT NOT NULL,
    ticket_id TEXT NOT NULL,
    action TEXT NOT NULL,
    recipient TEXT NOT NULL,
    runner TEXT NOT NULL,
    environment TEXT NOT NULL,
    agent_id TEXT NOT NULL,
    agent_url TEXT NOT NULL DEFAULT '',
    state TEXT NOT NULL CHECK (state IN ('launched', 'done', 'failed')),
    artifact_prefix TEXT NOT NULL,
    boot_app INTEGER NOT NULL DEFAULT 0,
    boot_reason TEXT NOT NULL DEFAULT '',
    started_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    finished_at REAL,
    error TEXT
)
"""


def ensure_tables(connection: sqlite3.Connection) -> None:
    connection.execute(_SCHEMA)


def dev_prefix(repo: str, job_id: str) -> str:
    repo_name = check_id(repo.split("/")[-1], "repo name")
    clean_job = check_id(job_id, "job_id")
    return f"dev/{repo_name}/{clean_job}/"


def mint_upload_targets(
    storage: Storage,
    repo: str,
    job_id: str,
    *,
    timeout_seconds: int,
    include_bundle: bool = False,
) -> tuple[str, CloudUploadTargets]:
    prefix = dev_prefix(repo, job_id)
    expires_s = max(300, int(timeout_seconds) + UPLOAD_ALLOWANCE_SECONDS)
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
    if not raw_name or "\x00" in raw_name or "\\" in raw_name:
        raise ArtifactArchiveError(f"forbidden archive member path: {raw_name!r}")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in raw_name):
        raise ArtifactArchiveError(f"control character in archive member path: {raw_name!r}")
    cleaned = raw_name.lstrip("./") if raw_name.startswith("./") else raw_name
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
    max_total_bytes: int = ARTIFACTS_EXTRACT_MAX_BYTES,
) -> dict[str, Path]:
    """Safely extract regular files from a gzipped tar archive under `dest_dir`.

    Rejects ZipSlip traversal, symlinks/hardlinks/devices/FIFOs, file-count
    overflow, and decompression bombs (enforced while streaming bytes rather
    than trusting header `member.size`).
    """
    dest_root = dest_dir.resolve()
    dest_root.mkdir(parents=True, exist_ok=True)
    extracted: dict[str, Path] = {}
    total_bytes = 0
    try:
        with tarfile.open(archive, mode="r:gz") as tf:
            for member in tf.getmembers():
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
                if key in extracted:
                    raise ArtifactArchiveError(f"duplicate archive member: {key!r}")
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
    raw_att = data.get("attachments", ())
    if raw_att is None:
        raw_att = ()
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


class CommentPoster(Protocol):
    """Posts an `orch:v1` handoff comment and returns its platform comment ID."""

    def post_comment(self, job: Job, body: str) -> str: ...


class BundleFinalizer(Protocol):
    """Optional CDW-07/08 hook for verifying & pushing `changes.bundle` on build/fix jobs."""

    def finalize_bundle(
        self,
        job: Job,
        factory: FactoryConfig,
        bundle_path: Path,
        handoff_text: str,
        artifacts: Sequence[artifact_store.PublishedArtifact],
    ) -> tuple[str, str]:
        """Verify/push bundle and return (pushed_head_sha, updated_handoff_text)."""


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


@dataclass(frozen=True)
class TickSummary:
    launched: tuple[str, ...] = ()
    finished: tuple[str, ...] = ()
    failed: tuple[str, ...] = ()
    released: tuple[str, ...] = ()
    heartbeated: tuple[str, ...] = ()


def _validate_handoff_text(
    job: Job,
    text: str,
    *,
    visibility: artifact_store.ArtifactVisibility,
) -> str:
    cleaned = text.strip()
    if not cleaned:
        raise ValueError("handoff.md is empty")
    # Fail closed on leaked secrets, presigned URLs, tailnet URLs, or host paths before posting.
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
    if job.request.action == "plan":
        if kind not in ("plan", "questions"):
            raise ValueError(f"expected kind=plan or kind=questions, got kind={kind!r}")
        if kind == "plan" and plan_estimate(parsed.body) is None:
            raise ValueError("plan handoff is missing required `Estimate: <n>` line")
    elif job.request.action in ("build", "fix"):
        if kind not in ("ready", "questions", "blocked"):
            raise ValueError(
                f"expected kind=ready/questions/blocked for {job.request.action}, got kind={kind!r}"
            )
    return cleaned


def _append_artifact_links(handoff_text: str, published: Sequence[artifact_store.PublishedArtifact]) -> str:
    block = artifact_store.format_artifact_links(published).strip()
    if not block:
        return handoff_text
    return f"{handoff_text.rstrip()}\n\n{block}\n"


def _issue_target_from_job(job: Job, tracker: str) -> str:
    detail = json.loads(job.request.detail) if job.request.detail else {}
    if isinstance(detail, dict) and tracker == "github":
        source_issue = detail.get("source_issue")
        if isinstance(source_issue, int) and not isinstance(source_issue, bool) and source_issue > 0:
            return str(source_issue)
    return str(job.request.ticket_id)


def _pr_target_from_job(job: Job) -> str | None:
    detail = json.loads(job.request.detail) if job.request.detail else {}
    if isinstance(detail, dict):
        pr_num = detail.get("pr_number")
        if pr_num is not None and str(pr_num).isdigit():
            return str(pr_num)
    return None


class CloudJobWorker:
    """Poll-driven coordinator for cloud-routed dev jobs (`plan`, plus extensible `build`/`fix`)."""

    def __init__(
        self,
        queue: SQLiteJobQueue,
        *,
        storage: Storage,
        runners: Mapping[str, Runner],
        repo_context: Callable[[str], CloudRepoContext | None],
        poster: CommentPoster,
        publisher_for: Callable[[str], artifact_store.ArtifactPublisher] | None = None,
        shares_usage_with: Mapping[str, str] | None = None,
        supported_actions: Sequence[str] = DEFAULT_SUPPORTED_ACTIONS,
        recipients: Sequence[str] = DEV_RECIPIENTS,
        max_concurrent: int = DEFAULT_MAX_CONCURRENT,
        brief_builders: Mapping[str, BriefBuilder] | None = None,
        bundle_finalizer: BundleFinalizer | None = None,
        clock: Callable[[], float] = time.time,
        log: Callable[[str], None] | None = None,
    ) -> None:
        self.queue = queue
        self.storage = storage
        self.runners = dict(runners)
        self.repo_context = repo_context
        self.poster = poster
        self.publisher_for = publisher_for or (lambda tracker: artifact_store.select_publisher(tracker))
        self.shares_usage_with = dict(shares_usage_with or {"claude-cloud": "claude"})
        self.supported_actions = frozenset(supported_actions)
        self.recipients = tuple(recipients)
        self.max_concurrent = max(1, int(max_concurrent))
        self.brief_builders = dict(brief_builders or {})
        self.bundle_finalizer = bundle_finalizer
        self.clock = clock
        self.log = log or (lambda _msg: None)
        self._runner_backoff_until: dict[str, float] = {}
        with self.queue.connect() as conn:
            ensure_tables(conn)
            conn.commit()

    def has_active_work(self) -> bool:
        with self.queue.connect() as conn:
            ensure_tables(conn)
            row = conn.execute(
                "SELECT 1 FROM cloud_dev_runs WHERE state = 'launched' LIMIT 1"
            ).fetchone()
            return row is not None

    def _active_runs(self) -> list[sqlite3.Row]:
        with self.queue.connect() as conn:
            ensure_tables(conn)
            return list(
                conn.execute(
                    "SELECT * FROM cloud_dev_runs WHERE state = 'launched' ORDER BY started_at, job_id"
                ).fetchall()
            )

    def _load_job(self, job_id: str) -> Job | None:
        with self.queue.connect() as conn:
            row = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
            if row is None:
                return None
            from lib.queue import job_from_row

            return job_from_row(row, conn)

    def _select_runner(
        self,
        connection: sqlite3.Connection,
        factory: FactoryConfig,
        now: float,
    ) -> tuple[str, str, Runner] | None:
        if factory.qa is None:
            return None
        for spec in factory.qa.runners:
            if spec.name not in CLOUD_DEV_RUNNERS:
                continue
            runner = self.runners.get(spec.name)
            if runner is None:
                continue
            if now < self._runner_backoff_until.get(spec.name, 0.0):
                continue
            shared_recipient = self.shares_usage_with.get(spec.name)
            if (
                shared_recipient is not None
                and lane_limit.recipient_paused(connection, shared_recipient, now, None) is not None
            ):
                continue
            return spec.name, spec.environment, runner
        return None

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
        raise ValueError(f"no cloud brief builder registered for action {job.request.action!r}")

    def _record_launch(
        self,
        job: Job,
        *,
        runner_name: str,
        environment: str,
        agent_id: str,
        agent_url: str,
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
                    agent_id, agent_url, state, artifact_prefix, boot_app, boot_reason,
                    started_at, updated_at, finished_at, error
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'launched', ?, ?, ?, ?, ?, NULL, NULL)
                """,
                (
                    job.id,
                    job.request.repo,
                    job.request.ticket_id,
                    job.request.action,
                    job.request.recipient,
                    runner_name,
                    environment,
                    agent_id,
                    agent_url,
                    prefix,
                    1 if brief.boot_decision.requirement == "required" else 0,
                    brief.boot_decision.reason,
                    now,
                    now,
                ),
            )
            conn.commit()

    def _finish_run_row(
        self,
        job_id: str,
        *,
        state: Literal["done", "failed"],
        now: float,
        error: str | None = None,
    ) -> None:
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

    def _fail_job(
        self,
        job: Job,
        *,
        now: float,
        reason: str,
    ) -> None:
        self.log(f"cloud-dev {job.id[:8]} {job.request.repo}#{job.request.ticket_id}: failed: {reason}")
        self._finish_run_row(job.id, state="failed", now=now, error=reason[:500])
        if job.state == "running":
            self.queue.finish(job.id, owner=job.request.recipient, handoff_comment_id=None)

    def _publish_artifacts(
        self,
        job: Job,
        ctx: CloudRepoContext,
        prefix: str,
        work_dir: Path,
        *,
        commit_oid: str | None = None,
    ) -> tuple[artifact_store.PublishedArtifact, ...]:
        manifest_path = work_dir / MANIFEST_KEY_NAME
        if not self.storage.fetch(prefix + MANIFEST_KEY_NAME, manifest_path, MANIFEST_MAX_BYTES):
            return ()
        manifest = parse_manifest(manifest_path.read_bytes())
        attachments: list[artifact_store.MediaAttachment] = []
        extract_dir = work_dir / "extracted"
        if manifest.attachments:
            archive_path = work_dir / ARTIFACTS_KEY_NAME
            if not self.storage.fetch(
                prefix + ARTIFACTS_KEY_NAME, archive_path, ARTIFACTS_ARCHIVE_MAX_BYTES
            ):
                raise ArtifactArchiveError("manifest.json lists attachments but artifacts.tar.gz is missing")
            extracted = extract_artifacts_safely(archive_path, extract_dir)
            for item in manifest.attachments:
                path = extracted.get(item.file)
                if path is None:
                    raise ArtifactArchiveError(f"manifest attachment {item.file!r} missing from artifacts.tar.gz")
                attachments.append(artifact_store.MediaAttachment(path=path, alt_text=item.alt))
        body = manifest.summary or f"Cloud {job.request.action} artifact for {job.request.repo}#{job.request.ticket_id}."
        if not attachments and not manifest.summary:
            return ()

        publisher = self.publisher_for(ctx.tracker)
        pr_target = _pr_target_from_job(job)
        if job.request.action in ("build", "fix") and pr_target is not None and commit_oid:
            draft = artifact_store.ArtifactDraft(
                repo=job.request.repo,
                target_id=pr_target,
                scope="pull_request",
                name=manifest.artifact_name,
                body=body,
                artifact_type=manifest.artifact_type,
                commit_oid=commit_oid,
                attachments=tuple(attachments),
                visibility=ctx.visibility,
            )
        else:
            draft = artifact_store.ArtifactDraft(
                repo=job.request.repo,
                target_id=_issue_target_from_job(job, ctx.tracker),
                scope="issue",
                name=manifest.artifact_name,
                body=body,
                artifact_type="plan" if job.request.action == "plan" else manifest.artifact_type,
                attachments=tuple(attachments),
                visibility=ctx.visibility,
            )
        # Validate attachment containment under extract_dir before handing to publisher.
        artifact_store.validate_and_check_safety(
            draft, attachment_root=extract_dir if attachments else None
        )
        published = publisher.publish(draft)
        return (published,)

    def _collect_completed(self, run: sqlite3.Row, job: Job, now: float) -> Literal["done", "failed"]:
        ctx = self.repo_context(job.request.repo)
        if ctx is None:
            self._fail_job(job, now=now, reason="repo context unavailable")
            return "failed"
        prefix = str(run["artifact_prefix"])
        try:
            with tempfile.TemporaryDirectory(prefix="cloud-dev-") as tmp:
                work_dir = Path(tmp)
                handoff_path = work_dir / HANDOFF_KEY_NAME
                if not self.storage.fetch(prefix + HANDOFF_KEY_NAME, handoff_path, HANDOFF_MAX_BYTES):
                    self._fail_job(job, now=now, reason="missing handoff.md in cloud storage")
                    return "failed"
                handoff_text = _validate_handoff_text(
                    job,
                    handoff_path.read_text(encoding="utf-8"),
                    visibility=ctx.visibility,
                )
                commit_oid: str | None = job.request.head
                if job.request.action in ("build", "fix"):
                    if self.bundle_finalizer is None:
                        self._fail_job(job, now=now, reason="bundle finalizer not configured")
                        return "failed"
                    bundle_path = work_dir / BUNDLE_KEY_NAME
                    if not self.storage.fetch(prefix + BUNDLE_KEY_NAME, bundle_path, BUNDLE_MAX_BYTES):
                        self._fail_job(job, now=now, reason="missing changes.bundle in cloud storage")
                        return "failed"
                    published = self._publish_artifacts(
                        job, ctx, prefix, work_dir, commit_oid=commit_oid
                    )
                    commit_oid, handoff_text = self.bundle_finalizer.finalize_bundle(
                        job, ctx.factory, bundle_path, handoff_text, published
                    )
                else:
                    published = self._publish_artifacts(job, ctx, prefix, work_dir)
                    handoff_text = _append_artifact_links(handoff_text, published)

                # Re-validate final composed handoff before posting to tracker.
                handoff_text = _validate_handoff_text(job, handoff_text, visibility=ctx.visibility)
                comment_id = self.poster.post_comment(job, handoff_text)
        except (
            ArtifactArchiveError,
            artifact_store.ArtifactRefused,
            StorageError,
            ValueError,
            OSError,
            RuntimeError,
        ) as exc:
            self._fail_job(job, now=now, reason=f"{type(exc).__name__}: {exc}")
            return "failed"

        self.queue.finish(job.id, owner=job.request.recipient, handoff_comment_id=str(comment_id))
        self._finish_run_row(job.id, state="done", now=now)
        return "done"

    def _poll_active(
        self, now: float
    ) -> tuple[list[str], list[str], list[str]]:
        finished: list[str] = []
        failed: list[str] = []
        heartbeated: list[str] = []
        for run in self._active_runs():
            job_id = str(run["job_id"])
            job = self._load_job(job_id)
            runner = self.runners.get(str(run["runner"]))
            agent_id = str(run["agent_id"])
            if job is None or job.state != "running":
                if runner is not None:
                    try:
                        runner.stop(agent_id)
                    except Exception:
                        pass
                self._finish_run_row(job_id, state="failed", now=now, error="job no longer running")
                failed.append(job_id)
                continue
            if runner is None:
                self._fail_job(job, now=now, reason=f"runner {run['runner']!r} not registered")
                failed.append(job_id)
                continue
            started_at = epoch.cell(run["started_at"]) or now
            if now - started_at >= job.request.timeout_seconds:
                try:
                    runner.stop(agent_id)
                except Exception:
                    pass
                self._fail_job(job, now=now, reason="cloud dev job timed out")
                failed.append(job_id)
                continue
            try:
                status = runner.status(agent_id)
            except Exception as exc:
                self.log(f"cloud-dev {job_id[:8]}: status poll error: {type(exc).__name__}: {exc}")
                continue
            if status == "running":
                self.queue.heartbeat(job.id, owner=job.request.recipient)
                heartbeated.append(job_id)
                continue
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
        active_count = len(self._active_runs())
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
                        if ctx is None or self._select_runner(conn, ctx.factory, now) is None:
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

                ctx = self.repo_context(job.request.repo)
                with self.queue.connect() as conn:
                    picked = None if ctx is None else self._select_runner(conn, ctx.factory, now)
                if ctx is None or picked is None:
                    self.queue.release(job.id, owner=recipient)
                    released.append(job.id)
                    break

                runner_name, environment, runner = picked
                try:
                    prefix, targets = mint_upload_targets(
                        self.storage,
                        job.request.repo,
                        job.id,
                        timeout_seconds=job.request.timeout_seconds,
                        include_bundle=job.request.action in ("build", "fix"),
                    )
                    brief = self._render_brief(job, ctx, targets)
                    lane = Lane(
                        lane_id=f"dev-{job.id[:12]}",
                        brief=brief.text,
                        repo=job.request.repo,
                        base_ref=job.request.head or ctx.factory.base_branch,
                        environment_name=environment,
                        model=None,
                    )
                    result = runner.launch(lane)
                except UsageLimit as exc:
                    self._runner_backoff_until[runner_name] = now + RUNNER_BACKOFF_SECONDS
                    self.log(f"cloud-dev {job.id[:8]}: usage limit on {runner_name}: {exc}")
                    self.queue.release(job.id, owner=recipient)
                    released.append(job.id)
                    break
                except RunnerOutage as exc:
                    self._runner_backoff_until[runner_name] = now + RUNNER_BACKOFF_SECONDS
                    if submission_uncertain(exc):
                        recovered = None
                        recover_fn = getattr(runner, "recover", None)
                        if callable(recover_fn):
                            try:
                                recovered = recover_fn(lane)
                            except Exception:
                                recovered = None
                        if recovered is not None:
                            self._record_launch(
                                job,
                                runner_name=runner_name,
                                environment=environment,
                                agent_id=recovered.agent_id,
                                agent_url=recovered.url,
                                prefix=prefix,
                                brief=brief,
                                now=now,
                            )
                            launched.append(job.id)
                            active_count += 1
                            continue
                        self._fail_job(job, now=now, reason=f"uncertain launch outage on {runner_name}")
                        failed.append(job.id)
                    else:
                        self.queue.release(job.id, owner=recipient)
                        released.append(job.id)
                    break
                except (LaunchFailed, LaunchError, StorageError, ValueError) as exc:
                    self._fail_job(job, now=now, reason=f"{type(exc).__name__}: {exc}")
                    failed.append(job.id)
                    continue

                self._record_launch(
                    job,
                    runner_name=runner_name,
                    environment=environment,
                    agent_id=result.agent_id,
                    agent_url=result.url,
                    prefix=prefix,
                    brief=brief,
                    now=now,
                )
                launched.append(job.id)
                active_count += 1
        return launched, failed, released

    def tick(self) -> TickSummary:
        now = self.clock()
        finished, poll_failed, heartbeated = self._poll_active(now)
        launched, launch_failed, released = self._claim_and_launch(now)
        return TickSummary(
            launched=tuple(launched),
            finished=tuple(finished),
            failed=tuple((*poll_failed, *launch_failed)),
            released=tuple(released),
            heartbeated=tuple(heartbeated),
        )
