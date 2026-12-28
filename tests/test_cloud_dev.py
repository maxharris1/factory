"""Offline integration tests for CDW-05 (`CloudJobWorker`), CDW-06 (Cloud Planner), and CLI wiring."""

from __future__ import annotations

import base64
import hashlib
import hmac
import http.client
import io
import json
import os
import re
import stat
import subprocess
import tarfile
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from lib import artifact_store, cloud_bundle, cloud_dev, cloud_telemetry_collector, lane_limit, telemetry
from lib.brief.cloud_dev import (
    MAX_CLOUD_BRIEF_BYTES,
    CloudBrief,
    CloudTelemetryForm,
    render_cloud_build_brief,
    render_cloud_fix_brief,
    render_cloud_plan_brief,
)
from lib.cloud_telemetry import BATCH_MAX_BYTES, CloudRunFollower, batch_key, telemetry_prefix
from lib.commands import cloud_dev as cloud_dev_cmd
from lib.dispatch.types import ForeignTicketError
from lib.factory_md import FactoryConfig, QaConfig, QaLane, QaRunner
from lib.poll.errors import FactoryVersionError
from lib.qa_runners import (
    AgentInfo,
    AgentStatus,
    Lane,
    Launched,
    LaunchFailed,
    RunnerOutage,
    UsageLimit,
    uncertain_submission,
)
from lib.qa_storage import DownloadLink, S3Storage, Storage, StoredObject, UploadLink, _signing_key
from lib.queue import Job, JobRequest, SQLiteJobQueue


class _MemoryStorage:
    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}
        self.signed_uploads: list[UploadLink] = []
        self.deleted_prefixes: list[str] = []

    def sign_upload(self, key: str, max_bytes: int, expires_s: int) -> UploadLink:
        link = UploadLink(
            key=key,
            max_bytes=max_bytes,
            expires_s=expires_s,
            url=f"https://s3.example.test/upload/{key}",
            fields={"key": key, "x-amz-signature": "deadbeef" * 8},
        )
        self.signed_uploads.append(link)
        return link

    def sign_upload_prefix(self, prefix: str, max_bytes: int, expires_s: int) -> UploadLink:
        link = UploadLink(
            key=prefix,
            max_bytes=max_bytes,
            expires_s=expires_s,
            url=f"https://s3.example.test/upload/{prefix}",
            fields={"x-amz-signature": "deadbeef" * 8},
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
        self.deleted_prefixes.append(prefix)
        keys = self.list_keys(prefix)
        for k in keys:
            del self.objects[k]
        return len(keys)


class _FakeRunner:
    def __init__(self) -> None:
        self.launched: list[Lane] = []
        self.launch_attempts: int = 0
        self.statuses: dict[str, AgentStatus] = {}
        self.stopped: list[str] = []
        self.raise_on_launch: Exception | None = None
        self.recovered: Launched | None = None

    def launch(self, lane: Lane) -> Launched:
        self.launch_attempts += 1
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
        self.comments: list[tuple[str, str, str]] = []

    def post_comment(self, job: Job, body: str, *, marker: str) -> str:
        self.comments.append((job.id, body, marker))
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


def test_cloud_plan_brief_reads_standard_issue_criteria_smart_boot_and_size_cap() -> None:
    storage = _MemoryStorage()
    _, targets = cloud_dev.mint_upload_targets(storage, "maxharris1/factory", "job123", timeout_seconds=1800)
    fac = _factory()

    # 1. Standard factory:ready issue (no brief_text; criteria in evidence.criteria.text & brief).
    std_ui_job = Job(
        id="job123",
        dedupe_key="k1",
        request=JobRequest(
            repo="maxharris1/factory",
            ticket_id="7565",
            action="plan",
            recipient="claude",
            source_comment_id="c1",
            timeout_seconds=1800,
            detail=json.dumps(
                {
                    "brief": "https://github.com/maxharris1/factory/issues/7565",
                    "evidence": {
                        "criteria": {
                            "text": "Touches: lib/dashboard_pages/accounts.py\n- ac-1: Add venue panel.",
                            "qa_criteria": ["qa: open accounts.html and verify venue section"],
                        }
                    },
                }
            ),
        ),
        state="running",
        created_at=100.0,
        last_activity_at=100.0,
        finished_at=None,
        handoff_comment_id=None,
    )
    ui_brief = render_cloud_plan_brief(std_ui_job, fac, targets)
    assert ui_brief.boot_decision.requirement == "required"
    assert ui_brief.boot_decision.reason == "ui-clarification-needed"
    assert "Add venue panel." in ui_brief.text
    assert "python3 app.py" in ui_brief.text
    assert "x-amz-signature" not in repr(ui_brief)

    # 2. UI ticket WITH pre-approved design reference in evidence.criteria.text -> skips app boot.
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
                    "brief": (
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

    # 3. Backend ticket mentioning "qa:" in prose (not structured criterion) -> skips app boot.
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
            detail=json.dumps({"brief": "Touches: lib/queue.py\nNote about qa: config key."}),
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

    # 4. Oversized ticket brief truncates cleanly beneath MAX_CLOUD_BRIEF_BYTES.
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


@pytest.mark.parametrize(
    ("action", "render"),
    [
        pytest.param("plan", render_cloud_plan_brief, id="plan"),
        pytest.param("build", render_cloud_build_brief, id="build"),
        pytest.param("fix", render_cloud_fix_brief, id="fix"),
    ],
)
def test_cloud_briefs_start_and_stop_collector(
    action: str, render: Callable[..., CloudBrief], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, job_id, signature = "maxharris1/factory", "job7690", "feedface" * 8
    storage = _MemoryStorage()
    prefix, targets = cloud_dev.mint_upload_targets(
        storage, repo, job_id, timeout_seconds=1800, include_bundle=action != "plan"
    )
    attempt_prefix = telemetry_prefix(prefix, 2)
    link = storage.sign_upload_prefix(attempt_prefix, 512 * 1024, 1800)
    link = replace(link, fields={"policy": "it's $HOME `id` \\n", "x-amz-signature": signature})
    targets = replace(targets, telemetry=CloudTelemetryForm(link=link, job_id=job_id, attempt=2, harness="claude"))

    def brief(text: str = "Touches: lib/queue.py\n- ac-1: Do it.") -> CloudBrief:
        job = Job(
            id=job_id,
            dedupe_key="k",
            request=JobRequest(
                repo=repo,
                ticket_id="7690",
                action=action,
                recipient="claude",
                source_comment_id="c",
                timeout_seconds=1800,
                detail=json.dumps({"brief_text": text}),
            ),
            state="running",
            created_at=100.0,
            last_activity_at=100.0,
            finished_at=None,
            handoff_comment_id=None,
        )
        return render(job, _factory(), targets)

    def commands(text: str) -> tuple[str, str]:
        start = re.search(r"^## Step 1: .*?^```bash\n(.*?)^```$", text, re.M | re.S)
        stop = re.search(r"^ *(python3 .* stop --config .*)$", text, re.M)
        assert start and stop
        return start[1], stop[1]

    home, checkout = tmp_path / "home", tmp_path / "checkout"
    home.mkdir()
    checkout.mkdir()

    def sandbox(command: str) -> None:
        env = {"PATH": os.environ["PATH"], "HOME": str(home), "ORCH_TELEMETRY": "off"}
        done = subprocess.run(["bash", "-c", command], cwd=checkout, env=env, capture_output=True, text=True, timeout=30)
        assert (done.returncode, done.stdout, done.stderr) == (0, "", "")

    monkeypatch.delenv("ORCH_TELEMETRY", raising=False)
    text = brief().text
    start, stop = commands(text)
    assert text.count(signature) == 1
    assert set(re.findall(r"telemetry/a\d+/", text)) == {"telemetry/a2/"}
    assert re.findall(r"^## .*", text, re.M)[0].startswith("## Step 1: ")
    assert text.index(start) < text.index(stop) < text.index("curl -fsS")

    sandbox(start)
    installed = home / ".orch-telemetry"
    config_path = installed / "config.json"
    assert (installed / "collector.py").read_bytes() == Path(cloud_telemetry_collector.__file__).read_bytes()
    assert stat.S_IMODE(config_path.stat().st_mode) == 0o600
    assert cloud_telemetry_collector.Config(**json.loads(config_path.read_text())) == cloud_telemetry_collector.Config(
        url=link.url,
        fields=link.fields,
        prefix=attempt_prefix,
        job_id=job_id,
        attempt=2,
        harness="claude",
        cwd=str(checkout.resolve()),
        state_dir=str(installed / "state"),
        counters_only=False,
    )
    sandbox(stop)
    assert list(checkout.iterdir()) == []

    capped = brief("A" * 180_000)
    assert capped.truncated is True
    assert len(capped.text.encode("utf-8")) <= MAX_CLOUD_BRIEF_BYTES
    assert commands(capped.text) == (start, stop)

    monkeypatch.setenv("ORCH_TELEMETRY", "counters")
    sandbox(commands(brief().text)[0])
    assert json.loads(config_path.read_text())["counters_only"] is True

    monkeypatch.setenv("ORCH_TELEMETRY", "off")
    off = brief().text
    assert "Step 1: " not in off and "stop --config" not in off and signature not in off


def test_cloud_job_worker_end_to_end_plan_artifact_cleanup_and_header_validation(tmp_path: Path) -> None:
    now = [100.0]
    queue = SQLiteJobQueue(tmp_path / "orch.db", clock=lambda: now[0])
    storage = _MemoryStorage()
    runner = _FakeRunner()
    publisher = _FakePublisher()
    poster = _FakePoster()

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
                    "source_issue": "#7565",
                    "instruction": "round=2/2",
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

    assert worker.tick().launched == (cloud_job.id,)
    now[0] = 130.0
    assert worker.tick().heartbeated == (cloud_job.id,)

    prefix = cloud_dev.dev_prefix("maxharris1/factory", cloud_job.id)
    storage.objects[prefix + "handoff.md"] = (
        "<!-- orch:v1 kind=plan from=claude-bot role=builder round=2/2 ac=met -->\n"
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

    now[0] = 160.0
    t3 = worker.tick()
    assert t3.finished == (cloud_job.id,)
    assert publisher.published[0].target_id == "7565"
    assert len(poster.comments) == 1
    assert poster.comments[0][2] == f"<!-- cloud-dev-handoff {cloud_job.id} -->"
    assert "## Artifacts" in poster.comments[0][1]
    # Temporary S3 objects are cleaned up after completion.
    assert prefix in storage.deleted_prefixes
    assert storage.objects == {}

    with queue.connect() as conn:
        c_row = conn.execute("SELECT state, handoff_comment_id FROM jobs WHERE id = ?", (cloud_job.id,)).fetchone()
        l_row = conn.execute("SELECT state FROM jobs WHERE id = ?", (local_job.id,)).fetchone()
    assert c_row["state"] == "done" and c_row["handoff_comment_id"] == "9001"
    assert l_row["state"] == "queued"

    # Header validation rejects mismatched from=, wrong round, and allows kind=stuck for build.
    with pytest.raises(ValueError, match="from="):
        cloud_dev._validate_handoff_text(
            cloud_job,
            "<!-- orch:v1 kind=plan from=codex-bot role=builder round=2/2 ac=met -->\nEstimate: 10\n",
            visibility="public",
        )
    with pytest.raises(ValueError, match="round"):
        cloud_dev._validate_handoff_text(
            cloud_job,
            "<!-- orch:v1 kind=plan from=claude-bot role=builder round=1/2 ac=met -->\nEstimate: 10\n",
            visibility="public",
        )
    build_job = Job(
        id="b1",
        dedupe_key="kb1",
        request=JobRequest(
            repo="maxharris1/factory",
            ticket_id="7565",
            action="build",
            recipient="claude",
            source_comment_id="c-b",
            timeout_seconds=1800,
        ),
        state="running",
        created_at=100.0,
        last_activity_at=100.0,
        finished_at=None,
        handoff_comment_id=None,
    )
    assert "kind=stuck" in cloud_dev._validate_handoff_text(
        build_job,
        "<!-- orch:v1 kind=stuck from=claude-bot role=builder -->\nBlocked on env.\n",
        visibility="public",
    )


@pytest.mark.parametrize("lost_after", [0, 1])
def test_a_job_whose_ticket_left_this_factory_publishes_nothing_more(tmp_path: Path, lost_after: int) -> None:
    now = [100.0]
    queue = SQLiteJobQueue(tmp_path / "orch.db", clock=lambda: now[0])
    storage, runner, publisher, poster = _MemoryStorage(), _FakeRunner(), _FakePublisher(), _FakePoster()
    asked: list[str] = []

    def may_write(job: Job) -> None:
        asked.append(job.request.ticket_id)
        if len(asked) > lost_after:
            raise ForeignTicketError("not written")

    job = queue.enqueue(
        JobRequest(repo="maxharris1/factory", ticket_id="7565", action="plan", recipient="claude",
                   source_comment_id="c", timeout_seconds=1800,
                   detail=json.dumps({"action": "plan", "source_issue": "#7565", "instruction": "round=2/2",
                                      "brief_text": "Touches: a.py", "venue": {"venue": "cloud"}})),
        dedupe_key="k",
    )
    worker = cloud_dev.CloudJobWorker(
        queue, storage=storage, runners={"claude-cloud": runner},
        repo_context=lambda _repo: cloud_dev.CloudRepoContext(factory=_factory(), visibility="public", tracker="github"),
        poster=poster, may_write=may_write, publisher_for=lambda _t: publisher, clock=lambda: now[0],
    )
    worker.tick()
    storage.objects[cloud_dev.dev_prefix("maxharris1/factory", job.id) + "handoff.md"] = (
        b"<!-- orch:v1 kind=plan from=claude-bot role=builder round=2/2 ac=met -->\nEstimate: 120\n\n- ac-1: x.\n"
    )
    runner.statuses["agent-1"] = "ended"
    now[0] = 160.0

    assert worker.tick().failed == (job.id,)
    assert asked == ["7565"] * (lost_after + 1)
    assert poster.comments == []


@pytest.mark.parametrize("then", ["uploaded", "ended", "timed out"])
def test_a_copied_database_leaves_the_original_factorys_run_alone(tmp_path: Path, then: str) -> None:
    now = [100.0]
    queue = SQLiteJobQueue(tmp_path / "orch.db", clock=lambda: now[0])
    storage, runner, poster = _MemoryStorage(), _FakeRunner(), _FakePoster()
    job = queue.enqueue(
        JobRequest(repo="maxharris1/factory", ticket_id="7565", action="plan", recipient="claude",
                   source_comment_id="c", timeout_seconds=1800,
                   detail=json.dumps({"action": "plan", "source_issue": "#7565", "instruction": "round=2/2",
                                      "brief_text": "Touches: a.py", "venue": {"venue": "cloud"}})),
        dedupe_key="k",
    )

    def worker(fault: str | None) -> cloud_dev.CloudJobWorker:
        return cloud_dev.CloudJobWorker(
            queue, storage=storage, runners={"claude-cloud": runner},
            repo_context=lambda _repo: cloud_dev.CloudRepoContext(
                factory=_factory(), visibility="public", tracker="github"),
            poster=poster, database_fault=lambda repo: fault if repo == "maxharris1/factory" else None,
            publisher_for=lambda _t: _FakePublisher(), clock=lambda: now[0], max_concurrent=1,
        )

    assert worker(None).tick().launched == (job.id,)
    storage.objects[cloud_dev.dev_prefix("maxharris1/factory", job.id) + "handoff.md"] = (
        b"<!-- orch:v1 kind=plan from=claude-bot role=builder round=2/2 ac=met -->\nEstimate: 120\n\n- ac-1: x.\n"
    )
    runner.statuses["agent-1"] = "running" if then == "uploaded" else "ended"
    if then == "uploaded":
        storage.objects[cloud_dev.dev_prefix("maxharris1/factory", job.id) + "manifest.json"] = b"{}"
    now[0] = 9000.0 if then == "timed out" else 160.0
    before = dict(storage.objects)

    queue.enqueue(replace(job.request, ticket_id="7566"), dedupe_key="theirs")
    now[0] += 1  # so theirs is first in line
    own = queue.enqueue(replace(job.request, repo="maxharris1/own"), dedupe_key="own")
    summary = worker("this database belongs to another machine").tick()
    assert summary.finished == summary.failed == () and summary.launched == (own.id,)
    assert before.items() <= storage.objects.items() and poster.comments == []
    if then == "ended":
        assert worker(None).tick().finished == (job.id,)


@pytest.mark.parametrize("refusal", ["held", "copied"])
def test_a_job_that_arrives_after_the_scan_is_given_back(tmp_path: Path, refusal: str) -> None:
    now = [100.0]
    queue = SQLiteJobQueue(tmp_path / "orch.db", clock=lambda: now[0])
    request = JobRequest(repo="maxharris1/own", ticket_id="1", action="plan", recipient="claude",
                         source_comment_id="c", timeout_seconds=1800,
                         detail=json.dumps({"action": "plan", "source_issue": "#1", "instruction": "round=2/2",
                                            "brief_text": "Touches: a.py", "venue": {"venue": "cloud"}}))
    worker = cloud_dev.CloudJobWorker(
        queue, storage=_MemoryStorage(), runners={"claude-cloud": _FakeRunner()}, poster=_FakePoster(),
        repo_context=lambda repo: cloud_dev.CloudRepoContext(
            factory=_factory(), visibility="public", tracker="github",
            held=refusal == "held" and repo == "maxharris1/factory"),
        database_fault=lambda repo: "elsewhere" if refusal == "copied" and repo == "maxharris1/factory" else None,
        publisher_for=lambda _t: _FakePublisher(), clock=lambda: now[0],
    )
    own = queue.enqueue(request, dedupe_key="own")
    late: list[Job] = []
    claim = queue.claim

    def claim_after_an_arrival(*args: object, **kwargs: object) -> Job | None:
        if not late:
            now[0] = 50.0  # first in line
            late.append(queue.enqueue(replace(request, repo="maxharris1/factory"), dedupe_key="late"))
            now[0] = 100.0
        return claim(*args, **kwargs)  # type: ignore[arg-type]

    queue.claim = claim_after_an_arrival  # type: ignore[method-assign]
    summary = worker.tick()
    assert summary.launched == summary.failed == () and summary.released == (late[0].id,)
    summary = worker.tick()
    assert summary.launched == (own.id,) and summary.released == ()


def test_public_sanitization_blocks_sigv4_post_form_fields_and_secrets(tmp_path: Path) -> None:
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

    # P0 #2: Agent accidentally echoes SigV4 POST form upload command (no leading ? or &).
    prefix = cloud_dev.dev_prefix("maxharris1/factory", cloud_job.id)
    storage.objects[prefix + "handoff.md"] = (
        "<!-- orch:v1 kind=plan from=claude-bot role=builder round=1/2 ac=met -->\n"
        "Estimate: 40\n"
        "Ran: curl -F x-amz-signature=" + ("ab" * 32) + " https://s3.example.test/upload\n"
    ).encode("utf-8")
    runner.statuses["agent-1"] = "ended"

    res = worker.tick()
    assert res.failed == (cloud_job.id,)
    assert poster.comments == []
    assert prefix in storage.deleted_prefixes

    # Also verify raw and JSON-quoted SigV4 fields are refused directly by artifact_store.
    policy_val = "eyJleHBpcmF0aW9uIjoiMjAyNi0xMi0yM1QwNjowMDowMFoiLCJjb25kaXRpb25zIjpbXX0="
    for bad_body in (
        f"curl -F policy={policy_val}",
        json.dumps({"x-amz-signature": "ab" * 32}),
        json.dumps({"policy": policy_val}),
    ):
        with pytest.raises(artifact_store.ArtifactRefused, match="presigned-url-detected"):
            artifact_store.validate_and_check_safety(
                artifact_store.ArtifactDraft(
                    repo="maxharris1/factory",
                    target_id="7565",
                    scope="issue",
                    name="test",
                    body=bad_body,
                    visibility="public",
                )
            )


def test_extract_artifacts_safely_blocks_dot_slash_traversal_collisions_colons_and_bombs(
    tmp_path: Path,
) -> None:
    # P0 #3: ./../escape.png must be rejected (NOT stripped by lstrip("./") into escape.png!).
    dot_traversal = tmp_path / "dot_traversal.tar.gz"
    dot_traversal.write_bytes(_make_tar_gz({"./../escape.png": b"bad"}))
    with pytest.raises(cloud_dev.ArtifactArchiveError, match="traversal"):
        cloud_dev.extract_artifacts_safely(dot_traversal, tmp_path / "out_dt")

    # Case-insensitive collision refused.
    collide = tmp_path / "collide.tar.gz"
    collide.write_bytes(_make_tar_gz({"Screen.png": b"1", "screen.png": b"2"}))
    with pytest.raises(cloud_dev.ArtifactArchiveError, match="colliding"):
        cloud_dev.extract_artifacts_safely(collide, tmp_path / "out_col")

    # Colon in path refused.
    colon = tmp_path / "colon.tar.gz"
    colon.write_bytes(_make_tar_gz({"c:evil.png": b"1"}))
    with pytest.raises(cloud_dev.ArtifactArchiveError, match="forbidden"):
        cloud_dev.extract_artifacts_safely(colon, tmp_path / "out_colon")

    # Symlink member refused.
    sym_buf = io.BytesIO()
    with tarfile.open(fileobj=sym_buf, mode="w:gz") as tf:
        info = tarfile.TarInfo(name="link.png")
        info.type = tarfile.SYMTYPE
        info.linkname = "/etc/passwd"
        tf.addfile(info)
    sym_tar = tmp_path / "sym.tar.gz"
    sym_tar.write_bytes(sym_buf.getvalue())
    with pytest.raises(cloud_dev.ArtifactArchiveError, match="non-regular"):
        cloud_dev.extract_artifacts_safely(sym_tar, tmp_path / "out_sym")

    # Streaming member-count bomb (many empty directories) refused.
    dir_buf = io.BytesIO()
    with tarfile.open(fileobj=dir_buf, mode="w:gz") as tf:
        for i in range(10):
            d = tarfile.TarInfo(name=f"d{i}")
            d.type = tarfile.DIRTYPE
            tf.addfile(d)
    dir_tar = tmp_path / "dirs.tar.gz"
    dir_tar.write_bytes(dir_buf.getvalue())
    with pytest.raises(cloud_dev.ArtifactArchiveError, match="max_members"):
        cloud_dev.extract_artifacts_safely(dir_tar, tmp_path / "out_dirs", max_members=5)

    # Streaming byte cap bomb refused.
    bomb = tmp_path / "bomb.tar.gz"
    bomb.write_bytes(_make_tar_gz({"big.png": b"\x00" * 2048}))
    with pytest.raises(cloud_dev.ArtifactArchiveError, match="max_total_bytes"):
        cloud_dev.extract_artifacts_safely(bomb, tmp_path / "out_bomb", max_total_bytes=1024)


def test_cloud_worker_bundle_order_crash_recovery_backoff_persistence_and_empty_shares(
    tmp_path: Path,
) -> None:
    now = [100.0]
    queue = SQLiteJobQueue(tmp_path / "orch.db", clock=lambda: now[0])
    storage = _MemoryStorage()
    runner = _FakeRunner()
    publisher = _FakePublisher()
    poster = _FakePoster()

    # P1 #7: Build job runs finalize_bundle BEFORE publishing PR artifacts, pinning new head SHA.
    call_order: list[str] = []

    class _OrderFinalizer:
        def finalize_bundle(self, job, factory, bundle_path, handoff_text):
            call_order.append("finalize_bundle")
            return ("b" * 40), handoff_text

    class _OrderPublisher(_FakePublisher):
        def publish(self, draft):
            call_order.append(f"publish:{draft.commit_oid}")
            return super().publish(draft)

    ord_pub = _OrderPublisher()
    build_job = queue.enqueue(
        JobRequest(
            repo="maxharris1/factory",
            ticket_id="7565",
            action="build",
            recipient="claude",
            source_comment_id="c-b",
            timeout_seconds=1800,
            head="a" * 40,
            detail=json.dumps(
                {
                    "action": "build",
                    "pr_number": 7569,
                    "venue": {"venue": "cloud", "reason": "weighted-draw-cloud"},
                }
            ),
        ),
        dedupe_key="cld-build-order",
    )

    def _build_brief(job, fac, targets, vis):
        return render_cloud_plan_brief(job, fac, targets, visibility=vis)

    worker = cloud_dev.CloudJobWorker(
        queue,
        storage=storage,
        runners={"claude-cloud": runner},
        repo_context=lambda _repo: cloud_dev.CloudRepoContext(factory=_factory(), visibility="public", tracker="github"),
        poster=poster,
        publisher_for=lambda _t: ord_pub,
        supported_actions=("plan", "build"),
        brief_builders={"build": _build_brief},
        bundle_finalizer=_OrderFinalizer(),
        shares_usage_with={},  # P1 #10: explicit empty dict must be respected (not replaced with default).
        clock=lambda: now[0],
    )
    assert worker.shares_usage_with == {}
    assert worker.tick().launched == (build_job.id,)

    prefix = cloud_dev.dev_prefix("maxharris1/factory", build_job.id)
    storage.objects[prefix + "handoff.md"] = (
        f"<!-- orch:v1 kind=ready from=claude-bot role=builder head={'b' * 40} -->\nReady.\n"
    ).encode("utf-8")
    storage.objects[prefix + "changes.bundle"] = b"fake-bundle"
    storage.objects[prefix + "manifest.json"] = json.dumps(
        {"artifact_name": "self-verify", "artifact_type": "generic", "summary": "Verified UI."}
    ).encode("utf-8")
    runner.statuses["agent-1"] = "ended"

    assert worker.tick().finished == (build_job.id,)
    assert call_order == ["finalize_bundle", f"publish:{'b' * 40}"]

    # P1 #8: Crash recovery of a pre-launch 'launching' row via runner.recover.
    crash_job = queue.enqueue(
        JobRequest(
            repo="maxharris1/factory",
            ticket_id="7566",
            action="plan",
            recipient="claude",
            source_comment_id="c-crash",
            timeout_seconds=600,
            detail=json.dumps({"action": "plan", "venue": {"venue": "cloud", "reason": "weighted-draw-cloud"}}),
        ),
        dedupe_key="cld-crash",
    )
    claimed = queue.claim("claude", venue="cloud")
    assert claimed is not None and claimed.id == crash_job.id
    with queue.connect() as conn:
        conn.execute(
            """
            INSERT INTO cloud_dev_runs (
                job_id, repo, ticket_id, action, recipient, runner, environment,
                lane_id, base_ref, agent_id, agent_url, state, artifact_prefix,
                started_at, updated_at
            ) VALUES (?, 'maxharris1/factory', '7566', 'plan', 'claude', 'claude-cloud',
                      'factory-qa', 'dev-crash', 'main', '', '', 'launching', 'dev/factory/crash/', 100.0, 100.0)
            """,
            (crash_job.id,),
        )
        conn.commit()
    # Transient recover() error retries without falsely failing, then recovers + heartbeats.
    orig_recover = runner.recover
    runner.recover = lambda _lane: (_ for _ in ()).throw(RuntimeError("transient api 502"))
    t_retry = worker.tick()
    assert t_retry.failed == () and t_retry.heartbeated == ()
    runner.recover = orig_recover

    now[0] = 150.0
    runner.recovered = Launched(agent_id="agent-recovered", url="https://claude.ai/code/recovered")
    runner.statuses["agent-recovered"] = "running"
    assert worker.tick().heartbeated == (crash_job.id,)
    with queue.connect() as conn:
        rec_row = conn.execute(
            "SELECT state, agent_id FROM cloud_dev_runs WHERE job_id = ?", (crash_job.id,)
        ).fetchone()
        hb_row = conn.execute(
            "SELECT last_activity_at FROM jobs WHERE id = ?", (crash_job.id,)
        ).fetchone()
    assert (rec_row["state"], rec_row["agent_id"]) == ("launched", "agent-recovered")
    assert float(hb_row["last_activity_at"]) == 150.0

    # A stuck 'launching' row whose recover() keeps failing STILL enforces job timeout.
    stuck_job = queue.enqueue(
        JobRequest(
            repo="maxharris1/factory",
            ticket_id="75660",
            action="plan",
            recipient="claude",
            source_comment_id="c-stuck-launch",
            timeout_seconds=30,
            detail=json.dumps({"action": "plan", "venue": {"venue": "cloud", "reason": "weighted-draw-cloud"}}),
        ),
        dedupe_key="cld-stuck-launch",
    )
    assert queue.claim("claude", venue="cloud") is not None
    with queue.connect() as conn:
        conn.execute(
            """
            INSERT INTO cloud_dev_runs (
                job_id, repo, ticket_id, action, recipient, runner, environment,
                lane_id, base_ref, agent_id, agent_url, state, artifact_prefix,
                started_at, updated_at
            ) VALUES (?, 'maxharris1/factory', '75660', 'plan', 'claude', 'claude-cloud',
                      'factory-qa', 'dev-stuck', 'main', '', '', 'launching', 'dev/factory/stuck/', 150.0, 150.0)
            """,
            (stuck_job.id,),
        )
        conn.commit()
    runner.recover = lambda _lane: (_ for _ in ()).throw(RuntimeError("still 502"))
    now[0] = 190.0
    t_to = worker.tick()
    assert stuck_job.id in t_to.failed
    runner.recover = orig_recover

    # P1 #10: UsageLimit backoff persists in SQLite across a new CloudJobWorker instance.
    now[0] = 200.0
    job3 = queue.enqueue(
        JobRequest(
            repo="maxharris1/factory",
            ticket_id="7567",
            action="plan",
            recipient="claude",
            source_comment_id="c-3",
            timeout_seconds=60,
            detail=json.dumps({"action": "plan", "venue": {"venue": "cloud", "reason": "weighted-draw-cloud"}}),
        ),
        dedupe_key="cld-u3",
    )
    runner.raise_on_launch = UsageLimit("5h cap")
    assert worker.tick().released == (job3.id,)

    # New worker instance after restart still sees persisted backoff at t=250.
    now[0] = 250.0
    runner.raise_on_launch = None
    restarted = cloud_dev.CloudJobWorker(
        queue,
        storage=storage,
        runners={"claude-cloud": runner},
        repo_context=lambda _repo: cloud_dev.CloudRepoContext(factory=_factory(), visibility="public", tracker="github"),
        poster=poster,
        publisher_for=lambda _t: publisher,
        clock=lambda: now[0],
    )
    assert restarted.tick().launched == ()

    # After backoff expires AND lane_limit pause clears, uncertain RunnerOutage fails closed.
    now[0] = 500.0
    with queue.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        lane_limit.record(
            conn,
            job_id=job3.id,
            harness="claude",
            bot="claude-bot",
            account="claude-bot",
            limit=lane_limit.UsageLimit(resets_at=600),
            now=now[0],
        )
        conn.commit()
    assert restarted.tick().launched == ()
    now[0] = 650.0
    runner.recovered = None
    runner.raise_on_launch = uncertain_submission(RunnerOutage("reset after send"))
    t_unc = restarted.tick()
    assert t_unc.failed == (job3.id,)
    assert t_unc.released == ()


def test_a_repo_that_needs_a_newer_factory_keeps_its_last_context_for_a_running_job() -> None:
    config = SimpleNamespace(projects=(SimpleNamespace(repo="a/b", factory_ref="main"),))
    answers: list[object] = [FactoryVersionError("too old"), _factory(), FactoryVersionError("too old"), OSError("down")]

    class Source:
        def _factory_at(self, _repo: str, _ref: str) -> FactoryConfig:
            answer = answers.pop(0)
            if isinstance(answer, Exception):
                raise answer
            assert isinstance(answer, FactoryConfig)
            return answer

    lookup = cloud_dev_cmd._project_context_lookup(config, Source(), visibility_probe=lambda _repo: "private")
    first, read, held, failed = (lookup("A/B") for _ in range(4))
    assert first is None and failed is None
    assert read is not None and not read.held and held == replace(read, held=True)


def test_a_held_repo_launches_nothing_and_finishes_what_runs(tmp_path: Path) -> None:
    now = [100.0]
    queue = SQLiteJobQueue(tmp_path / "orch.db", clock=lambda: now[0])
    storage, runner, poster = _MemoryStorage(), _FakeRunner(), _FakePoster()
    context = [cloud_dev.CloudRepoContext(factory=_factory(), visibility="public", tracker="github")]

    def add(ticket: str) -> Job:
        return queue.enqueue(
            JobRequest(repo="maxharris1/factory", ticket_id=ticket, action="plan", recipient="claude",
                       source_comment_id="c", timeout_seconds=1800,
                       detail=json.dumps({"action": "plan", "source_issue": f"#{ticket}", "instruction": "round=2/2",
                                          "brief_text": "Touches: a.py", "venue": {"venue": "cloud"}})),
            dedupe_key=ticket,
        )

    worker = cloud_dev.CloudJobWorker(
        queue, storage=storage, runners={"claude-cloud": runner}, repo_context=lambda _repo: context[0],
        poster=poster, publisher_for=lambda _t: _FakePublisher(), clock=lambda: now[0],
    )
    first = add("7565")
    assert worker.tick().launched == (first.id,)
    context[0] = replace(context[0], held=True)
    second = add("7566")
    storage.objects[cloud_dev.dev_prefix("maxharris1/factory", first.id) + "handoff.md"] = (
        b"<!-- orch:v1 kind=plan from=claude-bot role=builder round=2/2 ac=met -->\nEstimate: 120\n\n- ac-1: x.\n"
    )
    runner.statuses["agent-1"] = "ended"
    now[0] = 160.0
    summary = worker.tick()
    assert summary.finished == (first.id,) and summary.launched == summary.released == ()
    context[0] = replace(context[0], held=False)
    assert worker.tick().launched == (second.id,)


def test_commands_cloud_dev_lookup_storage_and_tracker_poster() -> None:
    # P0 #1 + P2 #13: Directly exercise lib/commands/cloud_dev.py helpers.
    fake_entry = SimpleNamespace(bucket="b1")
    fake_proj = SimpleNamespace(repo="maxharris1/factory", factory_ref="main", qa_storage=fake_entry)
    fake_cfg = SimpleNamespace(projects=(fake_proj,))

    class _FakeSource:
        def _factory_at(self, repo: str, ref: str) -> FactoryConfig:
            assert (repo, ref) == ("maxharris1/factory", "main")
            return _factory()

    ctx_fn = cloud_dev_cmd._project_context_lookup(
        fake_cfg, _FakeSource(), visibility_probe=lambda _r: "public"
    )
    ctx = ctx_fn("MAXHARRIS1/FACTORY")
    assert ctx is not None and ctx.visibility == "public" and ctx.tracker == "github"
    assert ctx_fn("unknown/repo") is None

    seen_entries: list[object] = []
    store_fn = cloud_dev_cmd._storage_lookup(
        fake_cfg,
        factory=lambda entry: (seen_entries.append(entry) or _MemoryStorage()),
    )
    s1 = store_fn("maxharris1/factory")
    s2 = store_fn("MAXHARRIS1/FACTORY")
    assert s1 is s2 and seen_entries == [fake_entry]

    # GitHub poster uses post_issue_comment_once with parsed source_issue="#7565".
    gh_calls: list[tuple[str, int, str, str]] = []

    class _FakeActions:
        def post_issue_comment_once(self, repo: str, number: int, body: str, marker: str) -> str:
            gh_calls.append((repo, number, body, marker))
            return "777"

    lin_calls: list[tuple[str, str]] = []

    class _FakeLinear:
        def issue_id(self, identifier: str) -> str:
            return f"uuid-{identifier}"

        def find_comment(self, _issue_id: str, _marker: str) -> str | None:
            return None

        def upload(self, path, filename, content_type, size):
            return "https://linear.app/f"

        def comment(self, issue_id: str, body: str) -> str:
            lin_calls.append((issue_id, body))
            return "lin-999"

    poster = cloud_dev_cmd._TrackerCommentPoster(
        github_actions={"maxharris1/factory": _FakeActions()},
        linear=_FakeLinear(),
        tracker_for=lambda repo: "linear" if repo == "aut0-code/aut0" else "github",
    )
    gh_job = Job(
        id="gh1",
        dedupe_key="kgh1",
        request=JobRequest(
            repo="maxharris1/factory",
            ticket_id="7565",
            action="plan",
            recipient="claude",
            source_comment_id="c1",
            timeout_seconds=1800,
            detail=json.dumps({"source_issue": "#7565"}),
        ),
        state="running",
        created_at=100.0,
        last_activity_at=100.0,
        finished_at=None,
        handoff_comment_id=None,
    )
    assert poster.post_comment(gh_job, "body", marker="<!-- m1 -->") == "777"
    assert gh_calls == [("maxharris1/factory", 7565, "body\n\n<!-- m1 -->\n", "<!-- m1 -->")]

    lin_job = Job(
        id="lin1",
        dedupe_key="klin1",
        request=JobRequest(
            repo="aut0-code/aut0",
            ticket_id="AUT-42",
            action="plan",
            recipient="claude",
            source_comment_id="c2",
            timeout_seconds=1800,
            detail=json.dumps({}),
        ),
        state="running",
        created_at=100.0,
        last_activity_at=100.0,
        finished_at=None,
        handoff_comment_id=None,
    )
    assert poster.post_comment(lin_job, "plan body", marker="<!-- m2 -->") == "lin-999"
    assert lin_calls == [("uuid-AUT-42", "plan body\n\n<!-- m2 -->\n")]


def test_pr_head_sha_launches_from_trusted_base_branch_with_commits(tmp_path: Path) -> None:
    db = tmp_path / "orch.db"
    now = [100.0]
    queue = SQLiteJobQueue(db, clock=lambda: now[0])
    storage = _MemoryStorage()
    runner = _FakeRunner()
    poster = _FakePoster()
    publisher = _FakePublisher()
    pr_sha = "1be923bb1444f5f1a99ffcb58183848c1c5ec195"

    job = queue.enqueue(
        JobRequest(
            repo="maxharris1/factory",
            ticket_id="7605",
            action="build",
            recipient="claude",
            source_comment_id="c-7607",
            timeout_seconds=1800,
            head=pr_sha,
            detail=json.dumps(
                {
                    "action": "build",
                    "pr_number": 7607,
                    "gitBranchName": "factory/issue-7605",
                    "brief_text": "Touches: lib/queue.py\nImplement change.",
                    "venue": {"venue": "cloud", "reason": "ticket-override-cloud"},
                }
            ),
        ),
        dedupe_key="cld-pr-sha-1",
    )

    worker = cloud_dev.CloudJobWorker(
        queue,
        storage=storage,
        runners={"claude-cloud": runner},
        repo_context=lambda _r: cloud_dev.CloudRepoContext(
            factory=_factory(), visibility="public", tracker="github"
        ),
        poster=poster,
        publisher_for=lambda _t: publisher,
        supported_actions=("plan", "build", "fix"),
        clock=lambda: now[0],
    )
    tick = worker.tick()
    assert tick.launched == (job.id,)
    assert len(runner.launched) == 1
    lane = runner.launched[0]
    # Must launch from trusted base_branch ("main"), NOT a per-commit untrusted directory!
    assert lane.base_ref == "main"
    assert lane.commits == (pr_sha,)
    assert f"git cat-file -e '{pr_sha}^{{commit}}' 2>/dev/null || git fetch --no-tags origin {pr_sha}" in lane.brief
    assert f"git checkout -B factory/issue-7605 {pr_sha}" in lane.brief
    assert 'BASE_SHA="$(git rev-parse HEAD)"' in lane.brief

    with queue.connect() as conn:
        row = conn.execute("SELECT base_ref FROM cloud_dev_runs WHERE job_id = ?", (job.id,)).fetchone()
    assert row is not None and row["base_ref"] == "main"

    # Crash recovery for a launching row also supplies base_ref="main" and commits=(pr_sha,).
    recovered_lanes: list[Lane] = []
    runner.statuses["rec-1"] = "running"
    runner.recover = lambda l: (recovered_lanes.append(l) or Launched(agent_id="rec-1", url="https://claude.ai/code/rec-1"))  # type: ignore[method-assign]
    with queue.connect() as conn:
        conn.execute("UPDATE cloud_dev_runs SET state = 'launching', agent_id = '' WHERE job_id = ?", (job.id,))
        conn.commit()
    now[0] = 120.0
    worker.tick()
    assert len(recovered_lanes) == 1
    assert recovered_lanes[0].base_ref == "main"
    assert recovered_lanes[0].commits == (pr_sha,)

    # Uppercase 40-char SHA normalizes to lowercase in Lane.commits and brief, still using base_ref="main".
    upper_sha = pr_sha.upper()
    job_upper = queue.enqueue(
        JobRequest(
            repo="maxharris1/factory",
            ticket_id="7605",
            action="build",
            recipient="claude",
            source_comment_id="c-7607-upper",
            timeout_seconds=1800,
            head=upper_sha,
            detail=json.dumps(
                {
                    "action": "build",
                    "pr_number": 7607,
                    "gitBranchName": "factory/issue-7605",
                    "brief_text": "Touches: lib/queue.py\nImplement change.",
                    "venue": {"venue": "cloud", "reason": "ticket-override-cloud"},
                }
            ),
        ),
        dedupe_key="cld-pr-sha-upper",
    )
    # Non-base branch start_head also launches from trusted base_branch ("main") with commits=(),
    # while the brief fetches and checks out origin/<start_head>.
    job_branch = queue.enqueue(
        JobRequest(
            repo="maxharris1/factory",
            ticket_id="7606",
            action="build",
            recipient="claude",
            source_comment_id="c-7606-branch",
            timeout_seconds=1800,
            head=None,
            detail=json.dumps(
                {
                    "action": "build",
                    "start_head": "feat/custom",
                    "gitBranchName": "factory/issue-7606",
                    "brief_text": "Touches: lib/queue.py\nImplement change.",
                    "venue": {"venue": "cloud", "reason": "ticket-override-cloud"},
                }
            ),
        ),
        dedupe_key="cld-pr-branch",
    )
    now[0] = 130.0
    tick_more = worker.tick()
    assert set(tick_more.launched) == {job_upper.id, job_branch.id}
    lanes_by_branch = {
        ("upper" if pr_sha in ln.brief else "branch"): ln for ln in runner.launched[1:]
    }
    assert lanes_by_branch["upper"].base_ref == "main"
    assert lanes_by_branch["upper"].commits == (pr_sha,)
    assert f"git cat-file -e '{pr_sha}^{{commit}}' 2>/dev/null || git fetch --no-tags origin {pr_sha}" in lanes_by_branch["upper"].brief
    assert lanes_by_branch["branch"].base_ref == "main"
    assert lanes_by_branch["branch"].commits == ()
    assert "git fetch --no-tags origin +feat/custom:refs/remotes/origin/feat/custom 2>/dev/null || true" in lanes_by_branch["branch"].brief
    assert "git checkout -B factory/issue-7606 refs/remotes/origin/feat/custom --" in lanes_by_branch["branch"].brief


def test_runner_preference_and_same_tick_failover_past_disabled_cursor_cloud(tmp_path: Path) -> None:
    db = tmp_path / "orch.db"
    now = [100.0]
    queue = SQLiteJobQueue(db, clock=lambda: now[0])
    storage = _MemoryStorage()
    cursor_runner = _FakeRunner()
    claude_runner = _FakeRunner()
    poster = _FakePoster()
    publisher = _FakePublisher()

    base_factory = _factory()
    assert base_factory.qa is not None
    # Exact factory.md runner order: cursor-cloud first, claude-cloud second.
    multi_factory = FactoryConfig(
        **{
            **base_factory.__dict__,
            "qa": QaConfig(
                **{
                    **base_factory.qa.__dict__,
                    "runners": (
                        QaRunner(name="cursor-cloud", environment="factory-qa"),
                        QaRunner(name="claude-cloud", environment="factory-qa"),
                    ),
                }
            ),
        }
    )

    worker = cloud_dev.CloudJobWorker(
        queue,
        storage=storage,
        runners={"cursor-cloud": cursor_runner, "claude-cloud": claude_runner},
        repo_context=lambda _r: cloud_dev.CloudRepoContext(
            factory=multi_factory, visibility="public", tracker="github"
        ),
        poster=poster,
        publisher_for=lambda _t: publisher,
        supported_actions=("plan", "build", "fix"),
        max_concurrent=10,
        clock=lambda: now[0],
    )

    # 1. recipient="claude" prefers claude-cloud directly without touching cursor-cloud.
    cursor_runner.raise_on_launch = RunnerOutage("metered API disabled")
    j_claude = queue.enqueue(
        JobRequest(
            repo="maxharris1/factory",
            ticket_id="7605",
            action="build",
            recipient="claude",
            source_comment_id="c-1",
            timeout_seconds=1800,
            detail=json.dumps({"action": "build", "venue": {"venue": "cloud", "reason": "ticket-override-cloud"}}),
        ),
        dedupe_key="pref-claude",
    )
    t1 = worker.tick()
    assert t1.launched == (j_claude.id,)
    assert claude_runner.launch_attempts == 1
    assert cursor_runner.launch_attempts == 0
    with queue.connect() as conn:
        backoff_row = conn.execute(
            "SELECT * FROM cloud_dev_backoff WHERE runner = 'cursor-cloud'"
        ).fetchone()
    assert backoff_row is None

    # 2. recipient="codex" tries cursor-cloud first, hits pre-submission RunnerOutage, backs it off,
    #    and fails over to claude-cloud IN THE SAME TICK without releasing/failing the job.
    j_codex = queue.enqueue(
        JobRequest(
            repo="maxharris1/factory",
            ticket_id="7606",
            action="build",
            recipient="codex",
            source_comment_id="c-2",
            timeout_seconds=1800,
            detail=json.dumps({"action": "build", "venue": {"venue": "cloud", "reason": "ticket-override-cloud"}}),
        ),
        dedupe_key="failover-codex",
    )
    t2 = worker.tick()
    assert t2.launched == (j_codex.id,)
    assert t2.released == ()
    assert t2.failed == ()
    assert cursor_runner.launch_attempts == 1
    assert claude_runner.launch_attempts == 2

    # 3. After backoff expires, LaunchFailed fails CLOSED without falling over to claude-cloud
    #    (preventing duplicate launches if a session was created before the failure).
    now[0] = 400.0
    cursor_runner.raise_on_launch = LaunchFailed("NO_REPLY after submit")
    j_cursor = queue.enqueue(
        JobRequest(
            repo="maxharris1/factory",
            ticket_id="7608",
            action="build",
            recipient="cursor",
            source_comment_id="c-3",
            timeout_seconds=1800,
            detail=json.dumps({"action": "build", "venue": {"venue": "cloud", "reason": "ticket-override-cloud"}}),
        ),
        dedupe_key="fail-closed-launch-failed",
    )
    t3 = worker.tick()
    assert t3.launched == ()
    assert t3.failed == (j_cursor.id,)
    assert cursor_runner.launch_attempts == 2
    assert claude_runner.launch_attempts == 2

    # 4. When all runners raise UsageLimit / pre-submission RunnerOutage, the job is released
    #    back to queued cleanly with no orphan cloud_dev_runs row left behind.
    now[0] = 700.0
    cursor_runner.raise_on_launch = RunnerOutage("metered API disabled")
    claude_runner.raise_on_launch = UsageLimit("quota reached")
    j_all_out = queue.enqueue(
        JobRequest(
            repo="maxharris1/factory",
            ticket_id="7610",
            action="build",
            recipient="codex",
            source_comment_id="c-4",
            timeout_seconds=1800,
            detail=json.dumps({"action": "build", "venue": {"venue": "cloud", "reason": "ticket-override-cloud"}}),
        ),
        dedupe_key="all-runners-out",
    )
    t4 = worker.tick()
    assert t4.launched == ()
    assert t4.released == (j_all_out.id,)
    assert t4.failed == ()
    assert cursor_runner.launch_attempts == 3
    assert claude_runner.launch_attempts == 3
    with queue.connect() as conn:
        reloaded = conn.execute("SELECT state FROM jobs WHERE id = ?", (j_all_out.id,)).fetchone()
        orphan = conn.execute(
            "SELECT * FROM cloud_dev_runs WHERE job_id = ?", (j_all_out.id,)
        ).fetchone()
    assert reloaded is not None and reloaded["state"] == "queued"
    assert orphan is None

    # Clear j_all_out before testing step 5 in isolation.
    with queue.connect() as conn:
        conn.execute("UPDATE jobs SET state = 'done' WHERE id = ?", (j_all_out.id,))
        conn.commit()

    # 5. Uncertain RunnerOutage on the first runner NEVER duplicate-launches on fallback (fails closed).
    now[0] = 1200.0
    claude_runner.raise_on_launch = None
    cursor_runner.raise_on_launch = uncertain_submission(RunnerOutage("reset mid-launch"))
    cursor_runner.recovered = None
    j_unc = queue.enqueue(
        JobRequest(
            repo="maxharris1/factory",
            ticket_id="7609",
            action="build",
            recipient="cursor",
            source_comment_id="c-5",
            timeout_seconds=1800,
            detail=json.dumps({"action": "build", "venue": {"venue": "cloud", "reason": "ticket-override-cloud"}}),
        ),
        dedupe_key="uncertain-no-dup",
    )
    t5 = worker.tick()
    assert t5.failed == (j_unc.id,)
    assert cursor_runner.launch_attempts == 4
    assert claude_runner.launch_attempts == 3


TELEMETRY_PREFIX = cloud_dev.dev_prefix("maxharris1/widgets", "job-1") + "telemetry/attempt-1/"


def _s3_storage() -> S3Storage:
    return S3Storage(
        bucket="dev-bucket",
        region="us-east-1",
        access_key_id="AKIDEXAMPLE",
        secret_key="example",
        now=lambda: datetime(2026, 12, 27, 12, 0, 0, tzinfo=timezone.utc),
    )


def test_sign_upload_prefix_policy() -> None:
    storage = _s3_storage()

    form = storage.sign_upload_prefix(TELEMETRY_PREFIX, 65536, 3600)
    exact = storage.sign_upload(TELEMETRY_PREFIX + "0001.jsonl", 65536, 3600)

    assert (form.key, form.max_bytes, form.expires_s) == (TELEMETRY_PREFIX, 65536, 3600)
    assert form.url == exact.url == "https://s3.us-east-1.amazonaws.com/dev-bucket"
    credential = "AKIDEXAMPLE/20261227/us-east-1/s3/aws4_request"
    policy = json.loads(base64.b64decode(form.fields["policy"]))
    assert policy == {
        "expiration": "2026-12-27T13:00:00Z",
        "conditions": [
            {"bucket": "dev-bucket"},
            ["starts-with", "$key", "dev/widgets/job-1/telemetry/attempt-1/"],
            ["content-length-range", 0, 65536],
            {"x-amz-algorithm": "AWS4-HMAC-SHA256"},
            {"x-amz-credential": credential},
            {"x-amz-date": "20261227T120000Z"},
        ],
    }
    signature = hmac.new(
        _signing_key("example", "20261227", "us-east-1"), form.fields["policy"].encode(), hashlib.sha256
    ).hexdigest()
    assert form.fields == {
        "policy": form.fields["policy"],
        "x-amz-algorithm": "AWS4-HMAC-SHA256",
        "x-amz-credential": credential,
        "x-amz-date": "20261227T120000Z",
        "x-amz-signature": signature,
    }

    exact_policy = json.loads(base64.b64decode(exact.fields["policy"]))
    assert exact.fields["key"] == exact.key
    assert exact_policy["conditions"][1] == {"key": exact.key}
    assert "starts-with" not in json.dumps(exact_policy)


@pytest.mark.parametrize(
    "prefix", ["", "/", "/dev/x/", "../x/", "dev/../x/", "dev/a..b/", "dev/x", "dev/x y/", "dev/x/\n"]
)
def test_sign_upload_prefix_refuses_unsafe_prefix(prefix: str) -> None:
    with pytest.raises(ValueError):
        _s3_storage().sign_upload_prefix(prefix, 10, 60)


@pytest.mark.parametrize(("max_bytes", "expires_s"), [(-1, 60), (True, 60), (10, 0), (10, 604801)])
def test_sign_upload_prefix_refuses_bad_limits(max_bytes: int, expires_s: int) -> None:
    with pytest.raises(ValueError):
        _s3_storage().sign_upload_prefix(TELEMETRY_PREFIX, max_bytes, expires_s)


def test_memory_storage_prefix_form() -> None:
    memory = _MemoryStorage()
    storage: Storage = memory
    for name in (n for n in vars(Storage) if not n.startswith("_")):
        assert callable(getattr(memory, name, None)), name
        assert callable(getattr(S3Storage, name, None)), name
    assert "sign_upload_prefix" in vars(Storage)

    form = storage.sign_upload_prefix(TELEMETRY_PREFIX, 65536, 3600)

    assert (form.key, form.max_bytes, form.expires_s) == (TELEMETRY_PREFIX, 65536, 3600)
    assert memory.signed_uploads == [form]
    assert form.url not in repr(form)
    assert form.fields["x-amz-signature"] not in repr(form)


_PLAN_HANDOFF = b"<!-- orch:v1 kind=plan from=claude-bot role=builder round=1/2 ac=met -->\nEstimate: 40\n"


class _RecordingFinalizer:
    def __init__(self) -> None:
        self.bundles: list[bytes] = []

    def finalize_bundle(self, job, factory, bundle_path, handoff_text):
        self.bundles.append(bundle_path.read_bytes())
        return "b" * 40, handoff_text


class _LaunchedRun:
    def __init__(
        self,
        tmp_path: Path,
        *,
        action: str = "plan",
        recipient: str = "claude",
        runner_name: str = "claude-cloud",
        runner: _FakeRunner | None = None,
        storage: _MemoryStorage | None = None,
        finalizer: cloud_dev.BundleFinalizer | None = None,
        recovery_dir: Path | None = None,
        telemetry_environ: Mapping[str, str] | None = None,
        detail: Mapping[str, object] | None = None,
    ) -> None:
        self.now = 100.0
        self.logs: list[str] = []
        self.telemetry_environ = telemetry_environ or {}
        self.queue = SQLiteJobQueue(tmp_path / "orch.db", clock=lambda: self.now)
        self.storage = storage or _MemoryStorage()
        self.runner = runner or _FakeRunner()
        self.poster = _FakePoster()
        self.finalizer = finalizer or _RecordingFinalizer()
        factory = _factory()
        assert factory.qa is not None
        factory = replace(
            factory,
            qa=replace(factory.qa, runners=(QaRunner(name=runner_name, environment="factory-qa"),)),
        )
        self.request = JobRequest(
            repo="maxharris1/factory",
            ticket_id="7672",
            action=action,
            recipient=recipient,
            source_comment_id="c-7672",
            timeout_seconds=1800,
            detail=json.dumps(
                {
                    "action": action,
                    "pr_number": 7678,
                    "brief_text": "Touches: lib/queue.py\nImplement change.",
                    "venue": {"venue": "cloud", "reason": "weighted-draw-cloud"},
                    **(detail or {}),
                }
            ),
        )
        self.job = self.queue.enqueue(self.request, dedupe_key="cld-7672")
        self.factory = factory
        self.recovery_dir = recovery_dir
        self.runner_name = runner_name
        self.worker = self.new_worker()
        assert self.worker.tick().launched == (self.job.id,)

    def new_worker(self, *, follow_in_background: bool = False) -> cloud_dev.CloudJobWorker:
        return cloud_dev.CloudJobWorker(
            self.queue,
            storage=self.storage,
            runners={self.runner_name: self.runner},
            repo_context=lambda _r: cloud_dev.CloudRepoContext(
                factory=self.factory, visibility="public", tracker="github"
            ),
            poster=self.poster,
            publisher_for=lambda _t: _FakePublisher(),
            supported_actions=("plan", "build", "fix"),
            bundle_finalizer=self.finalizer,
            recovery_dir=self.recovery_dir,
            clock=lambda: self.now,
            log=self.logs.append,
            telemetry_environ=self.telemetry_environ,
            follow_in_background=follow_in_background,
        )

    def upload(self, name: str, data: bytes) -> None:
        self.storage.objects[cloud_dev.dev_prefix("maxharris1/factory", self.job.id) + name] = data

    def tick(self) -> cloud_dev.TickSummary:
        self.now += 30.0
        return self.worker.tick()

    def assert_still_running(self) -> None:
        tick = self.tick()
        assert (tick.finished, tick.failed, tick.heartbeated) == ((), (), (self.job.id,))
        assert self.runner.stopped == []
        assert self.poster.comments == []

    def assert_collected(self) -> None:
        tick = self.tick()
        assert (tick.finished, tick.failed) == ((self.job.id,), ())
        assert self.states() == ("done", "done")
        assert len(self.poster.comments) == 1

    def states(self) -> tuple[str, str]:
        with self.queue.connect() as conn:
            job = conn.execute("SELECT state FROM jobs WHERE id = ?", (self.job.id,)).fetchone()
            run = conn.execute("SELECT state FROM cloud_dev_runs WHERE job_id = ?", (self.job.id,)).fetchone()
        return job["state"], run["state"]


def test_claude_cloud_running_status_collects_on_complete_s3_upload(tmp_path: Path) -> None:
    run = _LaunchedRun(tmp_path)
    run.assert_still_running()

    run.upload("handoff.md", _PLAN_HANDOFF)
    run.assert_still_running()

    run.upload(
        "manifest.json",
        json.dumps({"summary": "Layout.", "attachments": [{"file": "a.png", "alt": "Accounts"}]}).encode(),
    )
    run.assert_still_running()

    run.upload("artifacts.tar.gz", _make_tar_gz({"a.png": b"\x89PNG\r\n\x1a\nfake"}))
    assert run.runner.statuses["agent-1"] == "running"
    run.assert_collected()
    assert run.runner.stopped == ["agent-1"]
    assert run.runner.statuses["agent-1"] == "ended"


@pytest.mark.parametrize("action", ["build", "fix"])
def test_claude_cloud_ready_code_run_waits_for_changes_bundle(tmp_path: Path, action: str) -> None:
    run = _LaunchedRun(tmp_path, action=action)
    run.upload(
        "handoff.md",
        f"<!-- orch:v1 kind=ready from=claude-bot role=builder head={'b' * 40} -->\nReady.\n".encode(),
    )
    run.upload("manifest.json", b'{"attachments": []}')
    run.assert_still_running()
    assert run.finalizer.bundles == []

    run.upload("changes.bundle", b"fake-bundle")
    run.assert_collected()
    assert run.finalizer.bundles == [b"fake-bundle"]
    assert run.runner.stopped == ["agent-1"]


def test_claude_cloud_build_questions_collects_without_changes_bundle(tmp_path: Path) -> None:
    run = _LaunchedRun(tmp_path, action="build")
    run.upload("handoff.md", b"<!-- orch:v1 kind=questions from=claude-bot role=builder -->\nWhich page?\n")
    run.upload("manifest.json", b"{}")
    run.assert_collected()
    assert run.finalizer.bundles == []


def test_s3_completion_collects_when_stop_raises(tmp_path: Path) -> None:
    class _StopFails(_FakeRunner):
        def stop(self, agent_id: str) -> None:
            self.stopped.append(agent_id)
            raise RunnerOutage("claude stop failed")

    run = _LaunchedRun(tmp_path, runner=_StopFails())
    run.upload("handoff.md", _PLAN_HANDOFF)
    run.upload("manifest.json", b"{}")
    run.assert_collected()
    assert run.runner.stopped == ["agent-1"]


def test_s3_error_while_running_heartbeats_and_retries(tmp_path: Path) -> None:
    class _FlakyStorage(_MemoryStorage):
        down = False

        def list_keys(self, prefix: str) -> list[str]:
            if self.down:
                raise cloud_dev.StorageError(f"list {prefix}: HTTP 503")
            return super().list_keys(prefix)

    storage = _FlakyStorage()
    run = _LaunchedRun(tmp_path, storage=storage)
    run.upload("handoff.md", _PLAN_HANDOFF)
    run.upload("manifest.json", b"{}")
    storage.down = True
    run.assert_still_running()
    storage.down = False
    run.assert_collected()


class _FaultyGetStorage(_MemoryStorage):
    """Counts GETs per file and fails the chosen one: a 503, or a body cut short of its Content-Length."""

    def __init__(self, name: str, nth: int, *, short: bool = False) -> None:
        super().__init__()
        self.fault = (name, nth)
        self.short = short
        self.gets: dict[str, int] = {}

    def fetch(self, key: str, dest: Path, max_bytes: int) -> bool:
        name = key.rpartition("/")[2]
        self.gets[name] = self.gets.get(name, 0) + 1
        if (name, self.gets[name]) != self.fault:
            return super().fetch(key, dest, max_bytes)
        if not self.short:
            raise cloud_dev.StorageError(f"fetch {key}: HTTP 503")
        body = self.objects[key]
        raw = b"HTTP/1.1 200 OK\r\nContent-Length: %d\r\n\r\n" % len(body) + body[:-1]

        def opener(_url: str, timeout: float) -> http.client.HTTPResponse:
            response = http.client.HTTPResponse(SimpleNamespace(makefile=lambda _mode: io.BytesIO(raw)))
            response.begin()
            return response

        s3 = S3Storage(bucket="b", region="us-east-1", access_key_id="id", secret_key="k", opener=opener)
        return s3.fetch(key, dest, max_bytes)


_READY_HANDOFF = f"<!-- orch:v1 kind=ready from=claude-bot role=builder head={'b' * 40} -->\nReady.\n".encode()
_READY_UPLOAD = {
    "handoff.md": _READY_HANDOFF,
    "manifest.json": json.dumps(
        {"summary": "Layout.", "attachments": [{"file": "a.png", "alt": "Accounts"}]}
    ).encode(),
    "artifacts.tar.gz": _make_tar_gz({"a.png": b"\x89PNG\r\n\x1a\nfake"}),
    "changes.bundle": b"fake-bundle",
}


@pytest.mark.parametrize("short", [False, True], ids=["http-503", "short-body"])
@pytest.mark.parametrize("name", list(_READY_UPLOAD))
def test_failed_download_while_running_keeps_the_upload_for_retry(
    tmp_path: Path, name: str, short: bool
) -> None:
    run = _LaunchedRun(tmp_path, action="build", storage=_FaultyGetStorage(name, 1, short=short))
    for key, data in _READY_UPLOAD.items():
        run.upload(key, data)
    run.assert_still_running()
    assert len(run.storage.objects) == len(_READY_UPLOAD)

    run.assert_collected()
    assert run.finalizer.bundles == [b"fake-bundle"]


def test_short_manifest_read_keeps_a_build_without_its_bundle_running(tmp_path: Path) -> None:
    run = _LaunchedRun(tmp_path, action="build", storage=_FaultyGetStorage("manifest.json", 1, short=True))
    run.upload("handoff.md", _READY_HANDOFF)
    run.upload("manifest.json", b"{}")
    run.assert_still_running()
    assert len(run.storage.objects) == 2

    run.upload("changes.bundle", b"fake-bundle")
    run.assert_still_running()
    assert len(run.storage.objects) == 3
    run.assert_collected()


def test_bad_manifest_does_not_waive_the_missing_bundle(tmp_path: Path) -> None:
    run = _LaunchedRun(tmp_path, action="build")
    run.upload("handoff.md", _READY_HANDOFF)
    run.upload("manifest.json", b"{")
    run.assert_still_running()

    run.upload("changes.bundle", b"fake-bundle")
    assert run.tick().failed == (run.job.id,)
    assert run.runner.stopped == ["agent-1"]
    assert run.finalizer.bundles == []


def test_collection_downloads_each_uploaded_file_once(tmp_path: Path) -> None:
    storage = _FaultyGetStorage("handoff.md", 2)
    run = _LaunchedRun(tmp_path, action="build", recipient="cursor", runner_name="cursor-cloud", storage=storage)
    for key, data in _READY_UPLOAD.items():
        run.upload(key, data.replace(b"claude-bot", b"cursor-bot"))
    run.assert_collected()
    assert storage.gets == dict.fromkeys(_READY_UPLOAD, 1)


class _SecretFinalizer:
    def __init__(self, *, unreadable_bundle: bool) -> None:
        self.unreadable_bundle = unreadable_bundle

    def finalize_bundle(self, job, factory, bundle_path, handoff_text):
        if self.unreadable_bundle:
            bundle_path.unlink()
            bundle_path.mkdir()
        raise cloud_bundle.BundleSecretError("secret scan blocked push (leak.py:github-token)")


@pytest.mark.parametrize("fails", ["mkdir", "copy"])
def test_secret_scan_rejection_keeps_storage_when_local_save_fails(tmp_path: Path, fails: str) -> None:
    parent = tmp_path / "parent"
    if fails == "mkdir":
        parent.write_text("a file, so nothing can be created under it", encoding="utf-8")
    recovery_dir = parent / "recovery"
    run = _LaunchedRun(
        tmp_path,
        action="build",
        finalizer=_SecretFinalizer(unreadable_bundle=fails == "copy"),
        recovery_dir=recovery_dir,
    )
    for key, data in _READY_UPLOAD.items():
        run.upload(key, data)

    assert run.tick().failed == (run.job.id,)

    prefix = cloud_dev.dev_prefix("maxharris1/factory", run.job.id)
    assert run.storage.deleted_prefixes == []
    assert run.storage.objects == {prefix + key: data for key, data in _READY_UPLOAD.items()}
    assert run.poster.comments == []
    assert run.states() == ("failed", "failed")
    assert not recovery_dir.exists() or list(recovery_dir.iterdir()) == []
    with run.queue.connect() as conn:
        row = conn.execute("SELECT error FROM cloud_dev_runs WHERE job_id = ?", (run.job.id,)).fetchone()
    assert prefix in row["error"]
    assert "leak.py:github-token" in row["error"]


def test_unparseable_upload_fails_while_status_is_running(tmp_path: Path) -> None:
    run = _LaunchedRun(tmp_path)
    run.upload("handoff.md", _PLAN_HANDOFF)
    run.upload("manifest.json", b"not json")
    assert run.tick().failed == (run.job.id,)
    assert run.states() == ("failed", "failed")
    assert run.runner.stopped == ["agent-1"]
    assert run.poster.comments == []


def test_cursor_cloud_ended_status_collects_without_manifest(tmp_path: Path) -> None:
    run = _LaunchedRun(tmp_path, recipient="cursor", runner_name="cursor-cloud")
    run.upload("handoff.md", _PLAN_HANDOFF.replace(b"claude-bot", b"cursor-bot"))
    run.assert_still_running()
    run.runner.statuses["agent-1"] = "ended"
    run.assert_collected()
    assert run.runner.stopped == []


class _FollowedRun(_LaunchedRun):
    @property
    def prefix(self) -> str:
        return self.prefix_for(self.job.id)

    @staticmethod
    def prefix_for(job_id: str) -> str:
        return telemetry_prefix(cloud_dev.dev_prefix("maxharris1/factory", job_id), 1)

    def restart(self, *, follow_in_background: bool = False) -> None:
        self.worker.close()
        self.worker = self.new_worker(follow_in_background=follow_in_background)

    def say(self, seq: int, text: str, job_id: str | None = None) -> None:
        job_id = job_id or self.job.id
        header = {
            "v": 1, "job_id": job_id, "attempt": 1, "harness": self.runner_name.removesuffix("-cloud"),
            "source": "transcript", "batch": seq, "first_seq": seq, "last_seq": seq, "final": False,
        }
        event = {
            "type": "assistant",
            "message": {"id": f"msg_{seq}", "content": [{"type": "text", "text": text}]},
        }
        rows = (header, {"seq": seq, "event": event})
        key = batch_key(self.prefix_for(job_id), seq, seq)
        self.storage.objects[key] = "".join(json.dumps(r) + "\n" for r in rows).encode()

    def row(self, job_id: str | None = None) -> dict[str, object] | None:
        with self.queue.connect() as conn:
            if conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'job_telemetry'").fetchone() is None:
                return None
            row = conn.execute("SELECT * FROM job_telemetry WHERE job_id = ?", (job_id or self.job.id,)).fetchone()
        return None if row is None else dict(row)

    def events(self, job_id: str | None = None) -> object:
        return (self.row(job_id) or {}).get("events")

    def once(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.worker.close()
        self.worker = self.new_worker(follow_in_background=True)
        monkeypatch.setattr(cloud_dev_cmd, "_runtime_config", lambda _path: None)
        monkeypatch.setattr(cloud_dev_cmd, "_build_worker", lambda *_args, **_kw: self.worker)
        monkeypatch.setattr(cloud_dev_cmd.signal, "signal", lambda *_args: None)
        assert cloud_dev_cmd._cloud_dev_worker(["--once", "--db", str(self.queue.path)]) == 0

    def replay(self) -> str:
        return "".join(path.read_text() for path in self.queue.path.parent.glob("telemetry-*/*/stream.jsonl"))


def _wait_until(done: Callable[[], bool], seconds: float) -> bool:
    deadline = time.monotonic() + seconds
    while not done():
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.01)
    return True


@pytest.mark.parametrize(
    ("runner_name", "recipient", "harness"),
    [("claude-cloud", "claude", "claude"), ("cursor-cloud", "cursor", "cursor"), ("cursor-cloud", "codex", "cursor")],
)
def test_worker_follows_running_job(tmp_path: Path, runner_name: str, recipient: str, harness: str) -> None:
    baseline = threading.active_count()
    run = _FollowedRun(tmp_path, runner_name=runner_name, recipient=recipient)
    [form] = [link for link in run.storage.signed_uploads if link.key == run.prefix]
    brief = run.runner.launched[0].brief
    assert form.url in brief and run.prefix in brief
    assert f"'harness': '{harness}'" in brief

    signature = form.fields["x-amz-signature"]
    run.say(1, f"posting to {form.url} signed {signature}")
    run.tick()
    row = run.row()
    assert row is not None
    assert (row["events"], row["bot"], row["harness"], row["finished_at"]) == (1, f"{recipient}-bot", harness, None)

    run.restart(follow_in_background=True)
    run.tick()
    assert run.events() == 1
    run.say(2, "second")
    assert _wait_until(lambda: run.events() == 2, 3.0)
    followers = dict(run.worker._followers)
    assert list(followers) == [run.job.id]
    run.tick()
    run.tick()
    assert run.worker._followers == followers
    assert run.events() == 2

    run.restart(follow_in_background=True)
    run.tick()
    assert run.events() == 2
    run.say(3, f"third {signature}")
    run.tick()
    assert run.events() == 3

    published = run.replay() + json.dumps(run.row()) + "\n".join(run.logs)
    assert "posting to" in published
    assert signature not in published and form.url not in published

    run.worker.close()
    assert _wait_until(lambda: threading.active_count() <= baseline, 2.0)


@pytest.mark.parametrize("uncertain", [False, True])
@pytest.mark.parametrize("once", [False, True])
def test_a_launch_tick_reads_what_the_run_already_uploaded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, once: bool, uncertain: bool
) -> None:
    run = _FollowedRun(tmp_path)
    second = run.queue.enqueue(run.request, dedupe_key="uploads-during-launch")
    launch = run.runner.launch

    def launch_and_upload(lane: Lane) -> Launched:
        launched = launch(lane)
        run.say(1, "already uploaded", second.id)
        if uncertain:
            run.runner.recovered = launched
            raise uncertain_submission(RunnerOutage("connection reset"))
        return launched

    monkeypatch.setattr(run.runner, "launch", launch_and_upload)
    if once:
        run.once(monkeypatch)
    else:
        run.restart(follow_in_background=True)
        assert run.tick().launched == (second.id,)
    assert run.events(second.id) == 1
    run.worker.close()


@pytest.mark.parametrize("ending", ["running", "collected", "timed-out"])
def test_once_reads_every_run_however_slow_the_tick(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ending: str
) -> None:
    class _SlowReads(_MemoryStorage):
        def fetch(self, key: str, dest: Path, max_bytes: int) -> bool:
            if "telemetry" in key:
                time.sleep(0.06)
            return super().fetch(key, dest, max_bytes)

    run = _FollowedRun(tmp_path, storage=_SlowReads())
    second = run.queue.enqueue(run.request, dedupe_key="second-run")
    assert run.tick().launched == (second.id,)
    for job_id in (run.job.id, second.id):
        for seq in range(1, 11):
            run.say(seq, f"line {seq}", job_id)
    if ending == "collected":
        prefix = cloud_dev.dev_prefix("maxharris1/factory", second.id)
        run.storage.objects |= {prefix + "handoff.md": _PLAN_HANDOFF, prefix + "manifest.json": b"{}"}
    elif ending == "timed-out":
        run.now += 1800.0

    def slow_status(_agent_id: str) -> AgentStatus:
        time.sleep(0.6)
        return "running"

    monkeypatch.setattr(run.runner, "status", slow_status)
    monkeypatch.setattr(cloud_dev, "TELEMETRY_DRAIN_SECONDS", 0.5)
    run.once(monkeypatch)
    assert (run.events(), run.events(second.id)) == (10, 10)
    run.worker.close()


def test_once_gives_up_on_storage_that_never_answers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    released = threading.Event()

    class _Stalled(_MemoryStorage):
        def list_keys(self, prefix: str) -> list[str]:
            if "telemetry" in prefix:
                released.wait(30)
            return super().list_keys(prefix)

    monkeypatch.setattr(cloud_dev, "TELEMETRY_DRAIN_SECONDS", 0.05)
    run = _FollowedRun(tmp_path, storage=_Stalled())
    started = time.monotonic()
    try:
        run.once(monkeypatch)
        assert time.monotonic() - started < 10
        assert run.states() == ("running", "launched")
    finally:
        released.set()
        run.worker.close()


@pytest.mark.parametrize(
    ("action", "detail"),
    [
        ("plan", {"brief_text": "B" * 95_000 + "\nlast line"}),
        ("build", {"brief_text": "B" * 50_000, "plan_text": "P" * 45_000, "answers": ["Use fleet region eu-west-1."]}),
        ("fix", {"brief_text": "B" * 50_000, "instruction": "I" * 45_000 + "\nlast line"}),
        ("build", {"brief_text": "B" * 50_000, "plan_text": "P" * 90_000}),
    ],
    ids=["plan", "build", "fix", "too-long-either-way"],
)
def test_telemetry_never_clips_the_task(tmp_path: Path, action: str, detail: dict[str, object]) -> None:
    (tmp_path / "off").mkdir()
    off = _FollowedRun(tmp_path / "off", action=action, detail=detail, telemetry_environ={"ORCH_TELEMETRY": "off"})
    run = _FollowedRun(tmp_path, action=action, detail=detail)
    expected = off.runner.launched[0].brief.replace(off.job.id, run.job.id)
    assert run.runner.launched[0].brief == expected
    run.assert_still_running()


def test_worker_with_telemetry_off_follows_nothing(tmp_path: Path) -> None:
    run = _FollowedRun(tmp_path, telemetry_environ={"ORCH_TELEMETRY": "off"})
    run.say(1, "unread")
    run.assert_still_running()
    assert [link.key for link in run.storage.signed_uploads if "telemetry" in link.key] == []
    assert "collector.py" not in run.runner.launched[0].brief
    assert run.worker._followers == {}
    assert run.row() is None


def test_worker_follows_a_recovered_launch(tmp_path: Path) -> None:
    run = _FollowedRun(tmp_path)
    with run.queue.connect() as conn:
        conn.execute("UPDATE cloud_dev_runs SET state = 'launching', agent_id = ''")
        conn.commit()
    run.runner.recovered = Launched(agent_id="agent-1", url="https://claude.ai/code/agent-1")
    run.restart()
    run.say(1, "before the crash")
    run.assert_still_running()
    assert run.events() == 1


@pytest.mark.parametrize("ending", ["collected", "timed-out", "cancelled"])
def test_worker_stops_following_a_run_that_ends(tmp_path: Path, ending: str) -> None:
    baseline = threading.active_count()
    run = _FollowedRun(tmp_path)
    run.restart(follow_in_background=True)
    run.assert_still_running()
    assert list(run.worker._followers) == [run.job.id]
    if ending == "collected":
        run.upload("handoff.md", _PLAN_HANDOFF)
        run.upload("manifest.json", b"{}")
        run.assert_collected()
    elif ending == "timed-out":
        run.now += 1800.0
        assert run.tick().failed == (run.job.id,)
    else:
        with run.queue.connect() as conn:
            conn.execute("UPDATE jobs SET state = 'cancelled' WHERE id = ?", (run.job.id,))
            conn.commit()
        assert run.tick().failed == (run.job.id,)
    assert run.worker._followers == {}
    assert (run.row() or {})["finished_at"] is not None
    assert _wait_until(lambda: threading.active_count() <= baseline, 2.0)


class _OrderedStorage(_MemoryStorage):
    def __init__(self) -> None:
        super().__init__()
        self.calls: list[tuple[str, str]] = []
        self.on_handoff_fetch: Callable[[], None] = lambda: None

    def fetch(self, key: str, dest: Path, max_bytes: int) -> bool:
        if key.endswith("/handoff.md"):
            self.on_handoff_fetch()
        self.calls.append(("fetch", key))
        return super().fetch(key, dest, max_bytes)

    def delete_prefix(self, prefix: str) -> int:
        self.calls.append(("delete_prefix", prefix))
        return super().delete_prefix(prefix)


def _end_on_next_tick(run: _FollowedRun, outcome: str) -> None:
    if outcome == "success":
        run.upload("handoff.md", _PLAN_HANDOFF)
        run.upload("manifest.json", b"{}")
    elif outcome == "failure":
        run.runner.statuses["agent-1"] = "ended"
    elif outcome == "timeout":
        run.now += 1800.0
    else:
        state = {"cancelled": "cancelled", "job-done": "done", "job-failed": "failed"}[outcome]
        with run.queue.connect() as conn:
            conn.execute("UPDATE jobs SET state = ? WHERE id = ?", (state, run.job.id))
            conn.commit()


@pytest.mark.parametrize("restarted", [False, True], ids=["same-worker", "restarted"])
@pytest.mark.parametrize(
    ("outcome", "exit_code", "exit_reason"),
    [
        ("success", 0, "exit 0"),
        ("failure", 1, "failed; exit 1"),
        ("cancelled", 143, "cancelled; killed by signal 15"),
        ("timeout", 124, "timed out; exit 124"),
        ("job-done", 0, "exit 0"),
        ("job-failed", 1, "failed; exit 1"),
    ],
)
def test_terminal_paths_drain_telemetry_before_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, outcome: str, exit_code: int, exit_reason: str, restarted: bool
) -> None:
    storage = _OrderedStorage()
    run = _FollowedRun(tmp_path, storage=storage)
    run.say(1, "early words")
    run.assert_still_running()
    assert run.events() == 1
    if restarted:
        run.restart()

    def last_words() -> None:
        run.say(2, "last words")

    stop = run.runner.stop

    def stop_and_upload(agent_id: str) -> None:
        stop(agent_id)
        last_words()

    run_state_at_finish: list[str] = []
    finish = CloudRunFollower.finish

    def recorded_finish(follower: CloudRunFollower, code: int | None, reason: str | None = None) -> bool:
        run_state_at_finish.append(run.states()[1])
        return finish(follower, code, reason)

    monkeypatch.setattr(CloudRunFollower, "finish", recorded_finish)
    monkeypatch.setattr(run.runner, "stop", stop_and_upload)
    if outcome == "failure":
        storage.on_handoff_fetch = last_words
    _end_on_next_tick(run, outcome)
    tick = run.tick()
    assert (tick.finished, tick.failed) == (((run.job.id,), ()) if outcome == "success" else ((), (run.job.id,)))

    assert run_state_at_finish == ["launched"], "a crash here must leave the run resumable"
    last_batch = ("fetch", batch_key(run.prefix, 2, 2))
    cleanup = ("delete_prefix", cloud_dev.dev_prefix("maxharris1/factory", run.job.id))
    assert storage.calls.index(last_batch) < storage.calls.index(cleanup)
    row = run.row()
    assert row is not None
    assert (row["events"], row["exit_code"], row["exit_reason"]) == (2, exit_code, exit_reason)
    assert row["finished_at"] is not None
    assert "early words" in run.replay() and "last words" in run.replay()
    assert run.worker._followers == {}


@pytest.mark.parametrize("outcome", ["success", "failure", "cancelled", "timeout"])
def test_final_telemetry_row_not_overwritten(tmp_path: Path, outcome: str) -> None:
    run = _FollowedRun(tmp_path)
    run.say(1, "only words")
    run.assert_still_running()
    _end_on_next_tick(run, outcome)
    run.tick()
    final = run.row()
    assert final is not None and final["finished_at"] is not None

    run.say(1, "only words")
    run.say(2, "too late")
    run.tick()
    run.restart()
    run.tick()
    stray = CloudRunFollower(
        run.storage,
        connect=run.queue.connect,
        database=run.queue.path,
        job_id=run.job.id,
        attempt=1,
        bot="claude-bot",
        repo="maxharris1/factory",
        harness="claude",
        artifact_prefix=cloud_dev.dev_prefix("maxharris1/factory", run.job.id),
        log=run.logs.append,
        environ={},
        background=False,
    )
    assert stray.start()
    assert stray.poll_once() == 2
    stray.finish(0, "other")
    assert run.row() == final


@pytest.mark.parametrize("outcome", ["success", "failure", "cancelled", "timeout"])
@pytest.mark.parametrize("fault", ["list", "fetch", "malformed", "oversized", "start", "finish", "unwritten"])
def test_telemetry_errors_leave_outcome_unchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault: str, outcome: str
) -> None:
    class _FaultyTelemetry(_MemoryStorage):
        def list_keys(self, prefix: str) -> list[str]:
            if fault == "list" and "telemetry" in prefix:
                raise RuntimeError("https://s3.example.test/private")
            return super().list_keys(prefix)

        def fetch(self, key: str, dest: Path, max_bytes: int) -> bool:
            if fault == "fetch" and "telemetry" in key:
                raise RuntimeError("https://s3.example.test/private")
            return super().fetch(key, dest, max_bytes)

    def broken(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("https://s3.example.test/private")

    def ended(run: _FollowedRun) -> tuple[object, ...]:
        _end_on_next_tick(run, outcome)
        tick = run.tick()
        with run.queue.connect() as conn:
            error = conn.execute("SELECT error FROM cloud_dev_runs").fetchone()["error"]
        return (
            len(tick.finished), len(tick.failed), run.states(), error, run.runner.stopped,
            [body.replace(run.job.id, "JOB") for _, body, _ in run.poster.comments],
            [prefix.replace(run.job.id, "JOB") for prefix in run.storage.deleted_prefixes],
        )

    (tmp_path / "off").mkdir()
    expected = ended(_FollowedRun(tmp_path / "off", telemetry_environ={"ORCH_TELEMETRY": "off"}))

    if fault == "start":
        monkeypatch.setattr(telemetry, "start_session", broken)
    elif fault == "finish":
        monkeypatch.setattr(CloudRunFollower, "finish", broken)
    elif fault == "unwritten":
        monkeypatch.setattr(CloudRunFollower, "finish", lambda *_args, **_kwargs: False)
    run = _FollowedRun(tmp_path, storage=_FaultyTelemetry())
    run.say(1, "words")
    if fault in ("malformed", "oversized"):
        body = b"not json" if fault == "malformed" else b"x" * (BATCH_MAX_BYTES + 1)
        run.storage.objects[batch_key(run.prefix, 1, 1)] = body
    assert ended(run) == expected
    assert run.worker._followers == {}
    logs = "\n".join(run.logs)
    assert "s3.example.test" not in logs
    if fault == "finish":
        assert "telemetry not finished (RuntimeError)" in logs
    elif fault == "unwritten":
        assert "final telemetry row not written" in logs
    elif fault != "start":
        assert (run.row() or {})["finished_at"] is not None


def test_failover_brief_names_the_launched_runners_harness(tmp_path: Path) -> None:
    queue = SQLiteJobQueue(tmp_path / "orch.db", clock=lambda: 100.0)
    storage = _MemoryStorage()
    cursor, claude = _FakeRunner(), _FakeRunner()
    cursor.raise_on_launch = RunnerOutage("metered API disabled")
    factory = _factory()
    assert factory.qa is not None
    runners = tuple(QaRunner(name=name, environment="factory-qa") for name in ("cursor-cloud", "claude-cloud"))
    factory = replace(factory, qa=replace(factory.qa, runners=runners))
    worker = cloud_dev.CloudJobWorker(
        queue,
        storage=storage,
        runners={"cursor-cloud": cursor, "claude-cloud": claude},
        repo_context=lambda _r: cloud_dev.CloudRepoContext(factory=factory, visibility="public", tracker="github"),
        poster=_FakePoster(),
        telemetry_environ={},
        follow_in_background=False,
    )
    job = queue.enqueue(
        JobRequest(
            repo="maxharris1/factory",
            ticket_id="7732",
            action="plan",
            recipient="cursor",
            source_comment_id="c-7732",
            timeout_seconds=1800,
            detail=json.dumps({"venue": {"venue": "cloud", "reason": "weighted-draw-cloud"}}),
        ),
        dedupe_key="failover-harness",
    )
    assert worker.tick().launched == (job.id,)
    assert cursor.launch_attempts == 1
    assert "'harness': 'claude'" in claude.launched[0].brief
    assert len([link for link in storage.signed_uploads if "telemetry" in link.key]) == 1
    worker.close()


def test_telemetry_faults_leave_the_job_running(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    class _Faulty(_MemoryStorage):
        released = threading.Event()

        def sign_upload_prefix(self, prefix: str, max_bytes: int, expires_s: int) -> UploadLink:
            raise RuntimeError("https://s3.example.test/private")

        def list_keys(self, prefix: str) -> list[str]:
            if "telemetry" in prefix:
                self.released.wait(30)
            return super().list_keys(prefix)

    monkeypatch.setattr(cloud_dev, "TELEMETRY_DRAIN_SECONDS", 0.05)
    storage = _Faulty()
    run = _FollowedRun(tmp_path, storage=storage)
    assert "collector.py" not in run.runner.launched[0].brief
    started = time.monotonic()
    try:
        run.assert_still_running()
        run.assert_still_running()
        assert time.monotonic() - started < 10
        run.upload("handoff.md", _PLAN_HANDOFF)
        run.upload("manifest.json", b"{}")
        run.assert_collected()
    finally:
        storage.released.set()
    logs = "\n".join(run.logs)
    assert logs.count("telemetry form not signed (RuntimeError)") == 1
    assert "s3.example.test" not in logs


def test_unreadable_collector_source_launches_without_telemetry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(cloud_telemetry_collector, "__file__", str(tmp_path / "missing.py"))
    run = _FollowedRun(tmp_path)
    assert "collector.py" not in run.runner.launched[0].brief
    assert "curl -fsS" in run.runner.launched[0].brief
    run.assert_still_running()


class _StalledListStorage(_MemoryStorage):
    def __init__(self) -> None:
        super().__init__()
        self.stalled = False
        self.entered = threading.Event()
        self.released = threading.Event()

    def list_keys(self, prefix: str) -> list[str]:
        if self.stalled and "telemetry" in prefix:
            self.entered.set()
            self.released.wait(30)
        return super().list_keys(prefix)


def _poll_threads_since(before: set[threading.Thread]) -> list[threading.Thread]:
    return [t for t in threading.enumerate() if t not in before and "(poll)" in t.name]


def test_stalled_telemetry_drain_reuses_in_flight_reader(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(cloud_dev, "TELEMETRY_DRAIN_SECONDS", 0.01)
    storage = _StalledListStorage()
    run = _FollowedRun(tmp_path, storage=storage)
    before = set(threading.enumerate())
    try:
        storage.stalled = True
        run.restart(follow_in_background=True)
        for _ in range(8):
            run.assert_still_running()
        assert storage.entered.wait(2.0)
        alive = _poll_threads_since(before)
        assert len(alive) == 1
        assert run.worker._drains == {run.job.id: alive[0]}

        run.worker.close()
        assert run.worker._drains == {}
        assert len(_poll_threads_since(before)) == 1
    finally:
        storage.released.set()
        run.worker.close()
    assert _wait_until(lambda: _poll_threads_since(before) == [], 2.0)


def test_stalled_telemetry_drain_recovers_and_clears_on_finish(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(cloud_dev, "TELEMETRY_DRAIN_SECONDS", 0.01)
    storage = _StalledListStorage()
    run = _FollowedRun(tmp_path, storage=storage)
    before = set(threading.enumerate())
    orig_finish = CloudRunFollower.finish
    try:
        storage.stalled = True
        for _ in range(3):
            run.assert_still_running()
        assert storage.entered.wait(2.0)
        assert len(_poll_threads_since(before)) == 1
        assert list(run.worker._drains) == [run.job.id]

        run.say(1, "during stall")
        storage.stalled = False
        storage.released.set()
        monkeypatch.setattr(cloud_dev, "TELEMETRY_DRAIN_SECONDS", 2.0)
        run.assert_still_running()
        assert run.events() == 1
        assert run.worker._drains == {}
        assert _wait_until(lambda: _poll_threads_since(before) == [], 2.0)

        run.say(2, "after stall")
        run.assert_still_running()
        assert run.events() == 2
        assert run.worker._drains == {}

        storage.entered.clear()
        storage.released.clear()
        storage.stalled = True
        monkeypatch.setattr(cloud_dev, "TELEMETRY_DRAIN_SECONDS", 0.01)
        monkeypatch.setattr(
            CloudRunFollower,
            "finish",
            lambda follower, code, reason=None: orig_finish(follower, code, reason, timeout=0.05),
        )
        run.assert_still_running()
        assert storage.entered.wait(2.0)
        assert list(run.worker._drains) == [run.job.id]

        run.now += 1800.0
        assert run.tick().failed == (run.job.id,)
        assert run.worker._followers == {}
        assert run.worker._drains == {}
    finally:
        storage.stalled = False
        storage.released.set()
        run.worker.close()
    assert _wait_until(lambda: _poll_threads_since(before) == [], 2.0)


def test_reused_drain_exiting_early_runs_fresh_drain_before_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    b1_entered = threading.Event()
    b1_release = threading.Event()
    keys: dict[str, str] = {}

    class _SlowSecondBatch(_MemoryStorage):
        def fetch(self, key: str, dest: Path, max_bytes: int) -> bool:
            if key == keys.get("b1"):
                b1_entered.set()
                b1_release.wait(30)
            elif key == keys.get("b2"):
                time.sleep(0.35)
            return super().fetch(key, dest, max_bytes)

    storage = _SlowSecondBatch()
    run = _FollowedRun(tmp_path, storage=storage)
    keys["b1"] = batch_key(run.prefix, 1, 1)
    keys["b2"] = batch_key(run.prefix, 2, 2)
    orig_finish = CloudRunFollower.finish
    before = set(threading.enumerate())
    monkeypatch.setattr(
        CloudRunFollower,
        "finish",
        lambda follower, code, reason=None: orig_finish(follower, code, reason, timeout=0.1),
    )
    try:
        monkeypatch.setattr(cloud_dev, "TELEMETRY_DRAIN_SECONDS", 0.05)
        run.restart(follow_in_background=True)
        run.say(1, "batch one message")
        run.assert_still_running()
        assert b1_entered.wait(2.0)
        assert list(run.worker._drains) == [run.job.id]

        run.say(2, "batch two message")
        _end_on_next_tick(run, "success")

        monkeypatch.setattr(cloud_dev, "TELEMETRY_DRAIN_SECONDS", 2.0)
        timer = threading.Timer(0.05, b1_release.set)
        timer.start()
        try:
            run.assert_collected()
        finally:
            timer.cancel()

        assert run.events() == 2
        replay = run.replay()
        assert "batch one message" in replay
        assert "batch two message" in replay
        assert keys["b2"] not in storage.objects
        assert run.worker._drains == {}
    finally:
        b1_release.set()
        run.worker.close()
    assert _wait_until(lambda: _poll_threads_since(before) == [], 2.0)


def test_fresh_drain_after_reused_reader_preserves_one_reader_bound(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    b1_entered = threading.Event()
    b1_release = threading.Event()
    b2_entered = threading.Event()
    b2_release = threading.Event()
    keys: dict[str, str] = {}

    class _TwoStalledBatches(_MemoryStorage):
        def fetch(self, key: str, dest: Path, max_bytes: int) -> bool:
            if key == keys.get("b1"):
                b1_entered.set()
                b1_release.wait(30)
            elif key == keys.get("b2"):
                b2_entered.set()
                b2_release.wait(30)
            return super().fetch(key, dest, max_bytes)

    storage = _TwoStalledBatches()
    run = _FollowedRun(tmp_path, storage=storage)
    keys["b1"] = batch_key(run.prefix, 1, 1)
    keys["b2"] = batch_key(run.prefix, 2, 2)
    before = set(threading.enumerate())
    try:
        monkeypatch.setattr(cloud_dev, "TELEMETRY_DRAIN_SECONDS", 0.05)
        run.say(1, "first stalled")
        run.assert_still_running()
        assert b1_entered.wait(2.0)
        [first_reader] = _poll_threads_since(before)
        assert run.worker._drains == {run.job.id: first_reader}

        run.say(2, "second stalled")
        monkeypatch.setattr(cloud_dev, "TELEMETRY_DRAIN_SECONDS", 0.3)
        timer = threading.Timer(0.03, b1_release.set)
        timer.start()
        try:
            run.assert_still_running()
        finally:
            timer.cancel()
        assert b2_entered.wait(2.0)
        assert run.events() == 1
        alive = _poll_threads_since(before)
        assert len(alive) == 1
        second_reader = alive[0]
        assert second_reader is not first_reader
        assert run.worker._drains == {run.job.id: second_reader}

        monkeypatch.setattr(cloud_dev, "TELEMETRY_DRAIN_SECONDS", 0.01)
        for _ in range(3):
            run.assert_still_running()
        assert _poll_threads_since(before) == [second_reader]

        b2_release.set()
        monkeypatch.setattr(cloud_dev, "TELEMETRY_DRAIN_SECONDS", 2.0)
        run.assert_still_running()
        assert run.events() == 2
        assert run.worker._drains == {}
    finally:
        b1_release.set()
        b2_release.set()
        run.worker.close()
    assert _wait_until(lambda: _poll_threads_since(before) == [], 2.0)
