"""Offline integration tests for CDW-05 (`CloudJobWorker`) and CDW-06 (Cloud Planner)."""

from __future__ import annotations

import hashlib
import io
import json
import tarfile
from datetime import datetime, timezone
from pathlib import Path

import pytest

from lib import artifact_store, cloud_dev, lane_limit
from lib.brief.cloud_dev import MAX_CLOUD_BRIEF_BYTES, render_cloud_plan_brief
from lib.factory_md import FactoryConfig, QaConfig, QaLane, QaRunner
from lib.qa_runners import (
    AgentInfo,
    AgentStatus,
    Lane,
    Launched,
    RunnerOutage,
    UsageLimit,
    uncertain_submission,
)
from lib.qa_storage import DownloadLink, StoredObject, UploadLink
from lib.queue import Job, JobRequest, SQLiteJobQueue


class _MemoryStorage:
    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}
        self.signed_uploads: list[UploadLink] = []

    def sign_upload(self, key: str, max_bytes: int, expires_s: int) -> UploadLink:
        link = UploadLink(
            key=key,
            max_bytes=max_bytes,
            expires_s=expires_s,
            url=f"https://s3.example.test/upload/{key}",
            fields={"key": key, "X-Amz-Signature": "deadbeef"},
        )
        self.signed_uploads.append(link)
        return link

    def sign_download(self, key: str, expires_s: int) -> DownloadLink:
        return DownloadLink(key=key, expires_s=expires_s, url=f"https://s3.example.test/get/{key}")

    def fetch(self, key: str, dest: Path, max_bytes: int) -> bool:
        data = self.objects.get(key)
        if data is None:
            return False
        if len(data) > max_bytes:
            raise cloud_dev.StorageError(f"object {key} exceeds {max_bytes}")
        dest.write_bytes(data)
        return True

    def list_keys(self, prefix: str) -> list[str]:
        return [k for k in sorted(self.objects) if k.startswith(prefix)]

    def list_objects(self, prefix: str) -> list[StoredObject]:
        now = datetime.now(timezone.utc)
        return [StoredObject(key=k, modified=now) for k in self.list_keys(prefix)]

    def delete(self, key: str) -> bool:
        return self.objects.pop(key, None) is not None

    def delete_prefix(self, prefix: str) -> int:
        keys = self.list_keys(prefix)
        for k in keys:
            del self.objects[k]
        return len(keys)


class _FakeRunner:
    def __init__(self) -> None:
        self.launched: list[Lane] = []
        self.statuses: dict[str, AgentStatus] = {}
        self.stopped: list[str] = []
        self.raise_on_launch: Exception | None = None
        self.recovered: Launched | None = None

    def launch(self, lane: Lane) -> Launched:
        if self.raise_on_launch is not None:
            raise self.raise_on_launch
        self.launched.append(lane)
        agent_id = f"agent-{len(self.launched)}"
        self.statuses[agent_id] = "running"
        return Launched(agent_id=agent_id, url=f"https://claude.ai/code/{agent_id}")

    def recover(self, _lane: Lane) -> Launched | None:
        return self.recovered

    def status(self, agent_id: str) -> AgentStatus:
        return self.statuses[agent_id]

    def stop(self, agent_id: str) -> None:
        self.stopped.append(agent_id)
        self.statuses[agent_id] = "ended"

    def describe(self, agent_id: str) -> AgentInfo:
        return AgentInfo(machine="cloud", version="1.0")

    def ping(self) -> str:
        return "1.0"


class _FakePublisher:
    platform = "github"

    def __init__(self) -> None:
        self.published: list[artifact_store.ArtifactDraft] = []

    def publish(self, draft: artifact_store.ArtifactDraft) -> artifact_store.PublishedArtifact:
        self.published.append(draft)
        return artifact_store.PublishedArtifact(
            platform="github",
            scope=draft.scope,
            repo=draft.repo,
            target_id=draft.target_id,
            name=draft.name,
            artifact_type=draft.artifact_type,
            commit_oid=draft.commit_oid,
            url=f"https://github.com/{draft.repo}/issues/{draft.target_id}#artifact-{draft.name}",
            body_sha256=hashlib.sha256(draft.body.encode("utf-8")).hexdigest(),
            attached_count=len(draft.attachments),
            sanitized=draft.visibility == "public",
        )

    def list_artifacts(self, repo: str, target_id: str, scope: artifact_store.ArtifactScope) -> list[dict[str, object]]:
        return []


class _FakePoster:
    def __init__(self) -> None:
        self.comments: list[tuple[str, str]] = []

    def post_comment(self, job: Job, body: str) -> str:
        self.comments.append((job.id, body))
        return str(9000 + len(self.comments))


def _factory(paths: tuple[str, ...] = ("lib/dashboard_pages/**",)) -> FactoryConfig:
    return FactoryConfig(
        base_branch="main",
        tickets="github",
        builder_harness="claude",
        builder_model=None,
        reviewer_harness="codex",
        reviewer_model=None,
        rounds_low=1,
        rounds_high=3,
        verify="none",
        ship="handoff",
        skills=(),
        qa=QaConfig(
            runners=(QaRunner(name="claude-cloud", environment="factory-qa"),),
            lane=QaLane(boot="python3 app.py", base_url="http://127.0.0.1:8787/"),
            profile="none",
            paths=paths,
        ),
    )


def _make_tar_gz(files: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for name, data in files.items():
            info = tarfile.TarInfo(name=name)
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def test_cloud_plan_brief_smart_app_boot_and_size_cap() -> None:
    storage = _MemoryStorage()
    _, targets = cloud_dev.mint_upload_targets(storage, "maxharris1/factory", "job123", timeout_seconds=1800)
    fac = _factory()

    # 1. UI ticket WITHOUT pre-approved design refs -> boots live app for visual clarification.
    ui_job = Job(
        id="job123",
        dedupe_key="k1",
        request=JobRequest(
            repo="maxharris1/factory",
            ticket_id="7565",
            action="plan",
            recipient="claude",
            source_comment_id="c1",
            timeout_seconds=1800,
            detail=json.dumps({"brief_text": "Touches: lib/dashboard_pages/accounts.py\nUpdate routing layout."}),
        ),
        state="running",
        created_at=100.0,
        last_activity_at=100.0,
        finished_at=None,
        handoff_comment_id=None,
    )
    ui_brief = render_cloud_plan_brief(ui_job, fac, targets)
    assert ui_brief.boot_decision.requirement == "required"
    assert ui_brief.boot_decision.reason == "ui-clarification-needed"
    assert "Live App Inspection: REQUIRED" in ui_brief.text
    assert "python3 app.py" in ui_brief.text
    # Presigned URLs never appear in repr(CloudBrief).
    assert "X-Amz-Signature" not in repr(ui_brief)

    # 2. UI ticket WITH pre-approved design reference -> skips redundant live app boot.
    preapproved_job = Job(
        id="job124",
        dedupe_key="k2",
        request=JobRequest(
            repo="maxharris1/factory",
            ticket_id="7565",
            action="plan",
            recipient="claude",
            source_comment_id="c2",
            timeout_seconds=1800,
            detail=json.dumps(
                {
                    "brief_text": (
                        "### Design reference\n"
                        "- https://figma.com/file/abc/approved-mockup\n\n"
                        "Touches: lib/dashboard_pages/accounts.py\n"
                    )
                }
            ),
        ),
        state="running",
        created_at=100.0,
        last_activity_at=100.0,
        finished_at=None,
        handoff_comment_id=None,
    )
    pre_brief = render_cloud_plan_brief(preapproved_job, fac, targets)
    assert pre_brief.boot_decision.requirement == "skip"
    assert pre_brief.boot_decision.reason == "preapproved-assets-present"
    assert "SKIP (pre-approved visual assets supplied)" in pre_brief.text

    # 3. Backend ticket -> skips app boot.
    backend_job = Job(
        id="job125",
        dedupe_key="k3",
        request=JobRequest(
            repo="maxharris1/factory",
            ticket_id="7565",
            action="plan",
            recipient="claude",
            source_comment_id="c3",
            timeout_seconds=1800,
            detail=json.dumps({"brief_text": "Touches: lib/queue.py\nAdd index."}),
        ),
        state="running",
        created_at=100.0,
        last_activity_at=100.0,
        finished_at=None,
        handoff_comment_id=None,
    )
    be_brief = render_cloud_plan_brief(backend_job, fac, targets)
    assert be_brief.boot_decision.requirement == "skip"
    assert be_brief.boot_decision.reason == "non-ui-ticket"

    # 4. Huge ticket brief is truncated cleanly beneath MAX_CLOUD_BRIEF_BYTES while keeping upload commands.
    huge_job = Job(
        id="job126",
        dedupe_key="k4",
        request=JobRequest(
            repo="maxharris1/factory",
            ticket_id="7565",
            action="plan",
            recipient="claude",
            source_comment_id="c4",
            timeout_seconds=1800,
            detail=json.dumps({"brief_text": "A" * 180_000}),
        ),
        state="running",
        created_at=100.0,
        last_activity_at=100.0,
        finished_at=None,
        handoff_comment_id=None,
    )
    huge_brief = render_cloud_plan_brief(huge_job, fac, targets)
    assert huge_brief.truncated is True
    assert len(huge_brief.text.encode("utf-8")) <= MAX_CLOUD_BRIEF_BYTES
    assert "Output handover (zero-credential S3 upload)" in huge_brief.text


def test_cloud_job_worker_end_to_end_plan_publishes_artifact_and_finishes(tmp_path: Path) -> None:
    now = [100.0]
    queue = SQLiteJobQueue(tmp_path / "orch.db", clock=lambda: now[0])
    storage = _MemoryStorage()
    runner = _FakeRunner()
    publisher = _FakePublisher()
    poster = _FakePoster()

    # Local job must NEVER be claimed by CloudJobWorker.
    local_job = queue.enqueue(
        JobRequest(
            repo="maxharris1/factory",
            ticket_id="10",
            action="plan",
            recipient="claude",
            source_comment_id="c-loc",
            timeout_seconds=1800,
            detail=json.dumps({"action": "plan", "venue": {"venue": "local", "reason": "weighted-draw-local"}}),
        ),
        dedupe_key="loc-plan",
    )
    cloud_job = queue.enqueue(
        JobRequest(
            repo="maxharris1/factory",
            ticket_id="7565",
            action="plan",
            recipient="claude",
            source_comment_id="c-cld",
            timeout_seconds=1800,
            detail=json.dumps(
                {
                    "action": "plan",
                    "source_issue": 7565,
                    "brief_text": "Touches: lib/dashboard_pages/accounts.py\nAdd venue controls.",
                    "venue": {"venue": "cloud", "reason": "prefer-cloud-path", "held": False},
                }
            ),
        ),
        dedupe_key="cld-plan",
    )

    worker = cloud_dev.CloudJobWorker(
        queue,
        storage=storage,
        runners={"claude-cloud": runner},
        repo_context=lambda _repo: cloud_dev.CloudRepoContext(factory=_factory(), visibility="public", tracker="github"),
        poster=poster,
        publisher_for=lambda _t: publisher,
        clock=lambda: now[0],
    )

    # Tick 1: claims and launches only the cloud plan job; leaves local job untouched.
    t1 = worker.tick()
    assert t1.launched == (cloud_job.id,)
    assert len(runner.launched) == 1
    assert worker.has_active_work() is True

    # Tick 2 while running: heartbeats active job.
    now[0] = 130.0
    t2 = worker.tick()
    assert t2.heartbeated == (cloud_job.id,)

    # Cloud sandbox uploads handoff.md + manifest.json + artifacts.tar.gz (with PNG screenshot).
    prefix = cloud_dev.dev_prefix("maxharris1/factory", cloud_job.id)
    storage.objects[prefix + "handoff.md"] = (
        "<!-- orch:v1 kind=plan from=claude-bot role=builder round=1/2 ac=met -->\n"
        "Estimate: 120\n\n"
        "- ac-1: Update accounts page.\n"
    ).encode("utf-8")
    storage.objects[prefix + "manifest.json"] = json.dumps(
        {
            "artifact_name": "plan-visual-context",
            "artifact_type": "plan",
            "summary": "Captured current Accounts screen layout using synthetic fixtures.",
            "attachments": [{"file": "accounts.png", "alt": "Accounts routing panel baseline"}],
        }
    ).encode("utf-8")
    storage.objects[prefix + "artifacts.tar.gz"] = _make_tar_gz({"accounts.png": b"\x89PNG\r\n\x1a\nfake"})
    runner.statuses["agent-1"] = "ended"

    # Tick 3: collects, sanitizes, publishes Issue Artifact, appends compact link, posts comment, finishes job.
    now[0] = 160.0
    t3 = worker.tick()
    assert t3.finished == (cloud_job.id,)
    assert worker.has_active_work() is False
    assert len(publisher.published) == 1
    assert publisher.published[0].scope == "issue"
    assert publisher.published[0].target_id == "7565"
    assert len(publisher.published[0].attachments) == 1

    assert len(poster.comments) == 1
    posted_job_id, posted_body = poster.comments[0]
    assert posted_job_id == cloud_job.id
    assert "## Artifacts" in posted_body
    assert "plan-visual-context" in posted_body

    with queue.connect() as conn:
        c_row = conn.execute("SELECT state, handoff_comment_id FROM jobs WHERE id = ?", (cloud_job.id,)).fetchone()
        l_row = conn.execute("SELECT state FROM jobs WHERE id = ?", (local_job.id,)).fetchone()
    assert c_row["state"] == "done" and c_row["handoff_comment_id"] == "9001"
    assert l_row["state"] == "queued"


def test_public_sanitization_blocks_secret_or_presigned_leak_in_handoff(tmp_path: Path) -> None:
    now = [100.0]
    queue = SQLiteJobQueue(tmp_path / "orch.db", clock=lambda: now[0])
    storage = _MemoryStorage()
    runner = _FakeRunner()
    poster = _FakePoster()

    cloud_job = queue.enqueue(
        JobRequest(
            repo="maxharris1/factory",
            ticket_id="7565",
            action="plan",
            recipient="claude",
            source_comment_id="c-leak",
            timeout_seconds=1800,
            detail=json.dumps({"action": "plan", "venue": {"venue": "cloud", "reason": "weighted-draw-cloud"}}),
        ),
        dedupe_key="cld-leak",
    )
    worker = cloud_dev.CloudJobWorker(
        queue,
        storage=storage,
        runners={"claude-cloud": runner},
        repo_context=lambda _repo: cloud_dev.CloudRepoContext(factory=_factory(), visibility="public", tracker="github"),
        poster=poster,
        publisher_for=lambda _t: _FakePublisher(),
        clock=lambda: now[0],
    )
    assert worker.tick().launched == (cloud_job.id,)

    prefix = cloud_dev.dev_prefix("maxharris1/factory", cloud_job.id)
    leaked = "ghp_" + ("X" * 36)
    storage.objects[prefix + "handoff.md"] = (
        f"<!-- orch:v1 kind=plan from=claude-bot role=builder round=1/2 ac=met -->\n"
        f"Estimate: 40\nToken: {leaked}\n"
    ).encode("utf-8")
    runner.statuses["agent-1"] = "ended"

    res = worker.tick()
    assert res.failed == (cloud_job.id,)
    assert poster.comments == []


def test_extract_artifacts_safely_blocks_zipslip_symlinks_and_bombs(tmp_path: Path) -> None:
    # 1. ZipSlip path traversal refused.
    traversal = tmp_path / "traversal.tar.gz"
    traversal.write_bytes(_make_tar_gz({"../escape.png": b"bad"}))
    with pytest.raises(cloud_dev.ArtifactArchiveError, match="traversal"):
        cloud_dev.extract_artifacts_safely(traversal, tmp_path / "out1")

    # 2. Symlink member refused.
    sym_buf = io.BytesIO()
    with tarfile.open(fileobj=sym_buf, mode="w:gz") as tf:
        info = tarfile.TarInfo(name="link.png")
        info.type = tarfile.SYMTYPE
        info.linkname = "/etc/passwd"
        tf.addfile(info)
    sym_tar = tmp_path / "sym.tar.gz"
    sym_tar.write_bytes(sym_buf.getvalue())
    with pytest.raises(cloud_dev.ArtifactArchiveError, match="non-regular"):
        cloud_dev.extract_artifacts_safely(sym_tar, tmp_path / "out2")

    # 3. Decompression bomb refused by streaming byte cap.
    bomb = tmp_path / "bomb.tar.gz"
    bomb.write_bytes(_make_tar_gz({"big.png": b"\x00" * 2048}))
    with pytest.raises(cloud_dev.ArtifactArchiveError, match="max_total_bytes"):
        cloud_dev.extract_artifacts_safely(bomb, tmp_path / "out3", max_total_bytes=1024)


def test_cloud_worker_usage_limit_release_uncertain_outage_and_timeout(tmp_path: Path) -> None:
    now = [100.0]
    queue = SQLiteJobQueue(tmp_path / "orch.db", clock=lambda: now[0])
    storage = _MemoryStorage()
    runner = _FakeRunner()
    poster = _FakePoster()

    job = queue.enqueue(
        JobRequest(
            repo="maxharris1/factory",
            ticket_id="7565",
            action="plan",
            recipient="claude",
            source_comment_id="c-1",
            timeout_seconds=60,
            detail=json.dumps({"action": "plan", "venue": {"venue": "cloud", "reason": "weighted-draw-cloud"}}),
        ),
        dedupe_key="cld-u1",
    )

    worker = cloud_dev.CloudJobWorker(
        queue,
        storage=storage,
        runners={"claude-cloud": runner},
        repo_context=lambda _repo: cloud_dev.CloudRepoContext(factory=_factory(), visibility="public", tracker="github"),
        poster=poster,
        publisher_for=lambda _t: _FakePublisher(),
        clock=lambda: now[0],
    )

    # UsageLimit releases the job cleanly back to queued and backs off the runner.
    runner.raise_on_launch = UsageLimit("5h cap")
    t1 = worker.tick()
    assert t1.released == (job.id,)
    with queue.connect() as conn:
        assert conn.execute("SELECT state FROM jobs WHERE id = ?", (job.id,)).fetchone()[0] == "queued"

    # Shared lane_limit pause prevents claiming while paused.
    now[0] = 500.0
    with queue.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        lane_limit.record(
            conn,
            job_id=job.id,
            harness="claude",
            bot="claude-bot",
            account="claude-bot",
            limit=lane_limit.UsageLimit(resets_at=600),
            now=now[0],
        )
        conn.commit()
    runner.raise_on_launch = None
    assert worker.tick().launched == ()

    # After pause expires, launch succeeds; timeout stops the runner and fails the job.
    now[0] = 650.0
    assert worker.tick().launched == (job.id,)
    now[0] = 720.0
    t_to = worker.tick()
    assert t_to.failed == (job.id,)
    assert runner.stopped == ["agent-1"]

    # Uncertain RunnerOutage does NOT release (avoids duplicate launch); fails closed if unrecoverable.
    job2 = queue.enqueue(
        JobRequest(
            repo="maxharris1/factory",
            ticket_id="7566",
            action="plan",
            recipient="claude",
            source_comment_id="c-2",
            timeout_seconds=60,
            detail=json.dumps({"action": "plan", "venue": {"venue": "cloud", "reason": "weighted-draw-cloud"}}),
        ),
        dedupe_key="cld-u2",
    )
    runner.raise_on_launch = uncertain_submission(RunnerOutage("connection reset after send"))
    t_unc = worker.tick()
    assert t_unc.failed == (job2.id,)
    assert t_unc.released == ()
