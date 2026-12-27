"""Tests for CDW-07 (host-side git bundle bridge) and CDW-08 (cloud builder/fixer)."""

from __future__ import annotations

import hashlib
import io
import json
import os
import subprocess
import tarfile
from pathlib import Path

import pytest

from lib import artifact_store, cloud_bundle, cloud_dev
from lib.brief.cloud_dev import (
    CloudUploadTargets,
    render_cloud_build_brief,
    render_cloud_fix_brief,
)
from lib.factory_md import FactoryConfig, QaConfig, QaLane, QaRunner
from lib.qa_runners import AgentInfo, AgentStatus, Lane, Launched
from lib.qa_storage import UploadLink
from lib.queue import Job, JobRequest, SQLiteJobQueue


def _git(args: list[str], cwd: Path) -> str:
    env = dict(os.environ)
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    env["GIT_CONFIG_GLOBAL"] = os.devnull
    env["GIT_AUTHOR_NAME"] = "Test Bot"
    env["GIT_AUTHOR_EMAIL"] = "bot@example.test"
    env["GIT_COMMITTER_NAME"] = "Test Bot"
    env["GIT_COMMITTER_EMAIL"] = "bot@example.test"
    proc = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        env=env,
        check=False,
    )
    assert proc.returncode == 0, (
        f"git {' '.join(args)} failed ({proc.returncode}): "
        f"{proc.stderr.decode('utf-8', errors='replace')}"
    )
    return proc.stdout.decode("utf-8").strip()


def _init_origin_and_sandbox(tmp_path: Path) -> tuple[Path, Path, str]:
    """Create a real bare origin repo on `main` and a cloned sandbox checkout."""
    origin = tmp_path / "origin.git"
    origin.mkdir()
    _git(["init", "--bare", "--initial-branch=main"], origin)

    seed = tmp_path / "seed"
    _git(["clone", str(origin), str(seed)], tmp_path)
    (seed / "README.md").write_text("# Demo\n", encoding="utf-8")
    (seed / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    _git(["add", "README.md", "app.py"], seed)
    _git(["commit", "-m", "initial commit"], seed)
    _git(["push", "-u", "origin", "main"], seed)
    base_sha = _git(["rev-parse", "HEAD"], seed)

    sandbox = tmp_path / "sandbox"
    _git(["clone", str(origin), str(sandbox)], tmp_path)
    return origin, sandbox, base_sha


def _factory(
    *,
    tickets: str = "github",
    paths: tuple[str, ...] = ("lib/dashboard_pages/**",),
    with_lane: bool = True,
) -> FactoryConfig:
    return FactoryConfig(
        base_branch="main",
        tickets=tickets,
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
            lane=QaLane(boot="python -m http.server 8080", base_url="http://127.0.0.1:8080")
            if with_lane
            else None,
            profile="none",
            paths=paths,
        ),
    )


def _targets(include_bundle: bool = True) -> CloudUploadTargets:
    def _link(name: str) -> UploadLink:
        key = f"dev/factory/j1/{name}"
        return UploadLink(
            url="https://s3.example.test/bucket",
            fields={"key": key, "x-amz-signature": "sig123"},
            key=key,
            max_bytes=1024 * 1024,
            expires_s=1800,
        )

    return CloudUploadTargets(
        handoff=_link("handoff.md"),
        manifest=_link("manifest.json"),
        artifacts=_link("artifacts.tar.gz"),
        bundle=_link("changes.bundle") if include_bundle else None,
    )


def _job(
    *,
    repo: str = "maxharris1/factory",
    ticket_id: str = "7600",
    action: str = "build",
    head: str | None = None,
    detail: dict[str, object] | None = None,
) -> Job:
    return Job(
        id="job_cdw07_0001",
        dedupe_key="k1",
        request=JobRequest(
            repo=repo,
            ticket_id=ticket_id,
            action=action,
            recipient="claude",
            source_comment_id="c1",
            timeout_seconds=1800,
            head=head,
            detail=json.dumps(detail or {}),
        ),
        state="running",
        created_at=100.0,
        last_activity_at=100.0,
        finished_at=None,
        handoff_comment_id=None,
    )


class _MemoryStorage:
    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}
        self.deleted_prefixes: list[str] = []

    def sign_upload(self, key: str, max_bytes: int, expires_s: int, content_type: str = "") -> UploadLink:
        return UploadLink(
            url="https://s3.example.test/upload",
            fields={"key": key, "Content-Type": content_type, "x-amz-signature": "deadbeef" * 8},
            key=key,
            max_bytes=max_bytes,
            expires_s=expires_s,
        )

    def fetch(self, key: str, destination: Path, max_bytes: int) -> bool:
        data = self.objects.get(key)
        if data is None:
            return False
        if len(data) > max_bytes:
            raise ValueError("too large")
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(data)
        return True

    def list_keys(self, prefix: str) -> list[str]:
        return sorted(k for k in self.objects if k.startswith(prefix))

    def delete_prefix(self, prefix: str) -> int:
        self.deleted_prefixes.append(prefix)
        keys = self.list_keys(prefix)
        for k in keys:
            del self.objects[k]
        return len(keys)


class _FakeRunner:
    def __init__(self) -> None:
        self.launched: list[Lane] = []
        self.statuses: dict[str, AgentStatus] = {}

    def launch(self, lane: Lane) -> Launched:
        self.launched.append(lane)
        agent_id = f"agent-{len(self.launched)}"
        self.statuses[agent_id] = "running"
        return Launched(agent_id=agent_id, url=f"https://claude.ai/code/{agent_id}")

    def status(self, agent_id: str) -> AgentStatus:
        return self.statuses[agent_id]

    def stop(self, agent_id: str) -> None:
        self.statuses[agent_id] = "ended"

    def describe(self, agent_id: str) -> AgentInfo:
        return AgentInfo(machine="cloud", version="1.0")

    def ping(self) -> str:
        return "1.0"


class _FakePublisher:
    def __init__(self, platform: str) -> None:
        self.platform = platform
        self.published: list[artifact_store.ArtifactDraft] = []

    def publish(self, draft: artifact_store.ArtifactDraft) -> artifact_store.PublishedArtifact:
        self.published.append(draft)
        return artifact_store.PublishedArtifact(
            platform=self.platform,
            scope=draft.scope,
            repo=draft.repo,
            target_id=draft.target_id,
            name=draft.name,
            artifact_type=draft.artifact_type,
            commit_oid=draft.commit_oid,
            url=f"https://github.com/{draft.repo}/pull/{draft.target_id}#artifact-{draft.name}",
            body_sha256=hashlib.sha256(draft.body.encode("utf-8")).hexdigest(),
            attached_count=len(draft.attachments),
            sanitized=draft.visibility == "public",
        )

    def list_artifacts(self, repo: str, target_id: str, scope: artifact_store.ArtifactScope) -> list[dict[str, object]]:
        return []


class _FakePoster:
    def __init__(self) -> None:
        self.calls: list[tuple[Job, str, str]] = []

    def post_comment(self, job: Job, body: str, *, marker: str) -> str:
        self.calls.append((job, body, marker))
        return f"comment-{len(self.calls)}"


def _make_tar_gz(files: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for name, data in files.items():
            info = tarfile.TarInfo(name=name)
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def _png_bytes() -> bytes:
    return b"\x89PNG\r\n\x1a\n" + (b"\x00" * 32)


def test_cloud_bundle_valid_fast_forward_push_and_short_sha_upgrade(tmp_path: Path) -> None:
    origin, sandbox, base_sha = _init_origin_and_sandbox(tmp_path)
    _git(["checkout", "-b", "feat/demo-change"], sandbox)
    (sandbox / "app.py").write_text("VALUE = 2\n", encoding="utf-8")
    _git(["add", "app.py"], sandbox)
    _git(["commit", "-m", "update value to 2"], sandbox)
    new_sha = _git(["rev-parse", "HEAD"], sandbox)

    bundle = tmp_path / "changes.bundle"
    _git(["bundle", "create", str(bundle), f"{base_sha}..HEAD"], sandbox)

    pre_checked: list[tuple[str, str, bool]] = []

    def _pre_check(_job: Job, _fac: FactoryConfig, checkout: Path, diff_base: str, head: str) -> None:
        pre_checked.append((diff_base, head, (checkout / "app.py").read_text(encoding="utf-8") == "VALUE = 2\n"))

    created_prs: list[tuple[str, str]] = []

    def _ensure_pr(_job: Job, _fac: FactoryConfig, branch: str, head_sha: str) -> str:
        created_prs.append((branch, head_sha))
        return "7601"

    finalizer = cloud_bundle.CloudBundleFinalizer(
        remote_url_for=lambda _repo: str(origin),
        pre_push_check=_pre_check,
        ensure_pr=_ensure_pr,
    )
    job = _job(head=base_sha, detail={"gitBranchName": "feat/demo-change"})
    # Agent supplies short 10-char SHA; finalizer upgrades it to canonical 40-char pushed SHA.
    handoff_in = f"<!-- orch:v1 kind=ready from=claude-bot role=builder head={new_sha[:10]} -->\n## Proof\n- ac-1: ok\n"
    res = finalizer.finalize_bundle(job, _factory(), bundle, handoff_in)

    assert res.head_sha == new_sha
    assert res.branch == "feat/demo-change"
    assert res.pr_number == "7601"
    assert f"head={new_sha}" in res.handoff_text
    assert pre_checked == [(base_sha, new_sha, True)]
    assert created_prs == [("feat/demo-change", new_sha)]
    # Verify commit actually landed on origin.
    pushed_tip = _git(["rev-parse", "refs/heads/feat/demo-change"], origin)
    assert pushed_tip == new_sha


def test_cloud_bundle_blocks_secrets_in_diff_and_commit_message_before_push(tmp_path: Path) -> None:
    origin, sandbox, base_sha = _init_origin_and_sandbox(tmp_path)
    _git(["checkout", "-b", "feat/leaked-diff"], sandbox)
    planted = "ghp_" + ("A" * 36)
    (sandbox / "leak.py").write_text(f'TOKEN = "{planted}"\n', encoding="utf-8")
    _git(["add", "leak.py"], sandbox)
    _git(["commit", "-m", "add config"], sandbox)
    head_sha = _git(["rev-parse", "HEAD"], sandbox)
    bundle = tmp_path / "leak.bundle"
    _git(["bundle", "create", str(bundle), f"{base_sha}..HEAD"], sandbox)

    finalizer = cloud_bundle.CloudBundleFinalizer(remote_url_for=lambda _repo: str(origin))
    job = _job(head=base_sha, detail={"gitBranchName": "feat/leaked-diff"})
    handoff_in = f"<!-- orch:v1 kind=ready from=claude-bot role=builder head={head_sha} -->\nReady.\n"

    with pytest.raises(cloud_bundle.BundleSecretError) as exc:
        finalizer.finalize_bundle(job, _factory(), bundle, handoff_in)
    assert "leak.py:github-token" in str(exc.value)
    assert planted not in str(exc.value)
    # Branch must NOT exist on origin.
    assert _git(["branch", "--list", "feat/leaked-diff"], origin) == ""

    # Secret inside commit message must also be blocked BEFORE push.
    _git(["checkout", base_sha], sandbox)
    _git(["checkout", "-b", "feat/leaked-msg"], sandbox)
    (sandbox / "ok.py").write_text("OK = True\n", encoding="utf-8")
    _git(["add", "ok.py"], sandbox)
    _git(["commit", "-m", f"debug with {planted}"], sandbox)
    msg_sha = _git(["rev-parse", "HEAD"], sandbox)
    msg_bundle = tmp_path / "msg.bundle"
    _git(["bundle", "create", str(msg_bundle), f"{base_sha}..HEAD"], sandbox)

    job2 = _job(head=base_sha, detail={"gitBranchName": "feat/leaked-msg"})
    with pytest.raises(cloud_bundle.BundleSecretError, match="commit message matched github-token"):
        finalizer.finalize_bundle(
            job2,
            _factory(),
            msg_bundle,
            f"<!-- orch:v1 kind=ready from=claude-bot role=builder head={msg_sha} -->\nReady.\n",
        )
    assert _git(["branch", "--list", "feat/leaked-msg"], origin) == ""


def test_cloud_bundle_rejects_non_ff_mismatch_head_empty_protected_and_tags(tmp_path: Path) -> None:
    origin, sandbox, base_sha = _init_origin_and_sandbox(tmp_path)
    # Create an existing remote PR branch with commit C1.
    _git(["checkout", "-b", "feat/existing"], sandbox)
    (sandbox / "app.py").write_text("VALUE = 10\n", encoding="utf-8")
    _git(["add", "app.py"], sandbox)
    _git(["commit", "-m", "commit C1"], sandbox)
    _git(["push", "-u", "origin", "feat/existing"], sandbox)
    c1_sha = _git(["rev-parse", "HEAD"], sandbox)

    # Diverge from base_sha (dropping C1 -> non-fast-forward!).
    _git(["checkout", base_sha], sandbox)
    _git(["checkout", "-b", "feat/rewrite"], sandbox)
    (sandbox / "app.py").write_text("VALUE = 99\n", encoding="utf-8")
    _git(["add", "app.py"], sandbox)
    _git(["commit", "-m", "rewrite history"], sandbox)
    diverged_sha = _git(["rev-parse", "HEAD"], sandbox)
    div_bundle = tmp_path / "div.bundle"
    _git(["bundle", "create", str(div_bundle), f"{base_sha}..HEAD"], sandbox)

    finalizer = cloud_bundle.CloudBundleFinalizer(remote_url_for=lambda _repo: str(origin))
    with pytest.raises(cloud_bundle.BundleValidationError, match="fast-forward descendant of remote branch"):
        finalizer.finalize_bundle(
            _job(head=base_sha, detail={"gitBranchName": "feat/existing"}),
            _factory(),
            div_bundle,
            f"<!-- orch:v1 kind=ready from=claude-bot role=builder head={diverged_sha} -->\nReady.\n",
        )
    assert _git(["rev-parse", "refs/heads/feat/existing"], origin) == c1_sha

    # Mismatched head in handoff.md aborts BEFORE pushing.
    wrong_sha = "f" * 40
    with pytest.raises(cloud_bundle.BundleValidationError, match="does not match bundled commit tip"):
        finalizer.finalize_bundle(
            _job(head=base_sha, detail={"gitBranchName": "feat/new-mismatch"}),
            _factory(),
            div_bundle,
            f"<!-- orch:v1 kind=ready from=claude-bot role=builder head={wrong_sha} -->\nReady.\n",
        )
    assert _git(["branch", "--list", "feat/new-mismatch"], origin) == ""

    # Protected base branch refused.
    with pytest.raises(cloud_bundle.BundleValidationError, match="protected/base branch"):
        finalizer.finalize_bundle(
            _job(head=base_sha, detail={"gitBranchName": "main"}),
            _factory(),
            div_bundle,
            f"<!-- orch:v1 kind=ready from=claude-bot role=builder head={diverged_sha} -->\nReady.\n",
        )

    # Tag smuggling in bundle refused.
    _git(["tag", "v999"], sandbox)
    tag_bundle = tmp_path / "tag.bundle"
    _git(["bundle", "create", str(tag_bundle), f"{base_sha}..HEAD", "v999"], sandbox)
    with pytest.raises(cloud_bundle.BundleValidationError, match="tag or note refs"):
        finalizer.finalize_bundle(
            _job(head=base_sha, detail={"gitBranchName": "feat/tags"}),
            _factory(),
            tag_bundle,
            f"<!-- orch:v1 kind=ready from=claude-bot role=builder head={diverged_sha} -->\nReady.\n",
        )

    # Empty commit (no file diff) refused.
    _git(["checkout", "feat/existing"], sandbox)
    _git(["commit", "--allow-empty", "-m", "noop commit"], sandbox)
    noop_sha = _git(["rev-parse", "HEAD"], sandbox)
    noop_bundle = tmp_path / "noop.bundle"
    _git(["bundle", "create", str(noop_bundle), f"{c1_sha}..HEAD"], sandbox)
    with pytest.raises(cloud_bundle.BundleValidationError, match="diff is empty"):
        finalizer.finalize_bundle(
            _job(head=c1_sha, detail={"gitBranchName": "feat/existing"}),
            _factory(),
            noop_bundle,
            f"<!-- orch:v1 kind=ready from=claude-bot role=builder head={noop_sha} -->\nReady.\n",
        )


def test_cloud_worker_build_e2e_ui_self_verify_degraded_env_and_aut0_pr_routing(
    tmp_path: Path,
) -> None:
    origin, sandbox, base_sha = _init_origin_and_sandbox(tmp_path)
    _git(["checkout", "-b", "factory/issue-7600"], sandbox)
    (sandbox / "ui.txt").write_text("button=ok\n", encoding="utf-8")
    _git(["add", "ui.txt"], sandbox)
    _git(["commit", "-m", "update button"], sandbox)
    pushed_sha = _git(["rev-parse", "HEAD"], sandbox)
    bundle_path = tmp_path / "ui.bundle"
    _git(["bundle", "create", str(bundle_path), f"{base_sha}..HEAD"], sandbox)
    bundle_bytes = bundle_path.read_bytes()

    now = [100.0]
    queue = SQLiteJobQueue(tmp_path / "orch.db", clock=lambda: now[0])
    storage = _MemoryStorage()
    runner = _FakeRunner()
    gh_pub = _FakePublisher("github")
    lin_pub = _FakePublisher("linear")
    poster = _FakePoster()

    finalizer = cloud_bundle.CloudBundleFinalizer(
        remote_url_for=lambda _repo: str(origin),
        ensure_pr=lambda _j, _f, _b, _h: "7601",
    )

    def _ctx(repo: str) -> cloud_dev.CloudRepoContext:
        if repo == "aut0-code/aut0":
            return cloud_dev.CloudRepoContext(
                factory=_factory(tickets="linear"), visibility="private", tracker="linear"
            )
        return cloud_dev.CloudRepoContext(
            factory=_factory(tickets="github"), visibility="public", tracker="github"
        )

    worker = cloud_dev.CloudJobWorker(
        queue,
        storage=storage,
        runners={"claude-cloud": runner},
        repo_context=_ctx,
        poster=poster,
        publisher_for=lambda tracker: lin_pub if tracker == "linear" else gh_pub,
        supported_actions=("plan", "build", "fix"),
        bundle_finalizer=finalizer,
        clock=lambda: now[0],
    )

    # 1. UI build job without self-verification manifest.json MUST fail closed BEFORE pushing!
    ui_fail = queue.enqueue(
        JobRequest(
            repo="maxharris1/factory",
            ticket_id="7600",
            action="build",
            recipient="claude",
            source_comment_id="c-fail",
            timeout_seconds=1800,
            head=base_sha,
            detail=json.dumps(
                {
                    "action": "build",
                    "brief_text": "Touches: lib/dashboard_pages/accounts.py\nUpdate UI button.",
                    "venue": {"venue": "cloud", "reason": "weighted-draw-cloud"},
                }
            ),
        ),
        dedupe_key="ui-missing-manifest",
    )
    assert worker.tick().launched == (ui_fail.id,)
    p1 = cloud_dev.dev_prefix("maxharris1/factory", ui_fail.id)
    storage.objects[p1 + "handoff.md"] = (
        f"<!-- orch:v1 kind=ready from=claude-bot role=builder head={pushed_sha} -->\nReady.\n"
    ).encode("utf-8")
    storage.objects[p1 + "changes.bundle"] = bundle_bytes
    runner.statuses["agent-1"] = "ended"
    assert worker.tick().failed == (ui_fail.id,)
    # Verify nothing was pushed when required UI self-verification manifest was omitted!
    assert _git(["branch", "--list", "factory/issue-7600"], origin) == ""

    # 1b. UI build job with summary-only manifest (zero visual attachments) MUST also fail closed BEFORE pushing!
    ui_no_att = queue.enqueue(
        JobRequest(
            repo="maxharris1/factory",
            ticket_id="7600",
            action="build",
            recipient="claude",
            source_comment_id="c-noatt",
            timeout_seconds=1800,
            head=base_sha,
            detail=json.dumps(
                {
                    "action": "build",
                    "brief_text": "Touches: lib/dashboard_pages/accounts.py\nUpdate UI button.",
                    "venue": {"venue": "cloud", "reason": "weighted-draw-cloud"},
                }
            ),
        ),
        dedupe_key="ui-summary-only-manifest",
    )
    assert worker.tick().launched == (ui_no_att.id,)
    p1b = cloud_dev.dev_prefix("maxharris1/factory", ui_no_att.id)
    storage.objects[p1b + "handoff.md"] = (
        f"<!-- orch:v1 kind=ready from=claude-bot role=builder head={pushed_sha} -->\nReady.\n"
    ).encode("utf-8")
    storage.objects[p1b + "changes.bundle"] = bundle_bytes
    storage.objects[p1b + "manifest.json"] = json.dumps(
        {"artifact_name": "self-verify", "artifact_type": "generic", "summary": "Claimed ok without screenshots."}
    ).encode("utf-8")
    runner.statuses["agent-2"] = "ended"
    assert worker.tick().failed == (ui_no_att.id,)
    assert _git(["branch", "--list", "factory/issue-7600"], origin) == ""

    # 2. UI build job hitting broken app env emits `kind=stuck` WITHOUT `changes.bundle` -> succeeds!
    ui_stuck = queue.enqueue(
        JobRequest(
            repo="maxharris1/factory",
            ticket_id="7600",
            action="build",
            recipient="claude",
            source_comment_id="c-stuck",
            timeout_seconds=1800,
            head=base_sha,
            detail=json.dumps(
                {
                    "action": "build",
                    "brief_text": "Touches: lib/dashboard_pages/accounts.py\nUpdate UI button.",
                    "venue": {"venue": "cloud", "reason": "weighted-draw-cloud"},
                }
            ),
        ),
        dedupe_key="ui-degraded-env",
    )
    assert worker.tick().launched == (ui_stuck.id,)
    p2 = cloud_dev.dev_prefix("maxharris1/factory", ui_stuck.id)
    storage.objects[p2 + "handoff.md"] = (
        "<!-- orch:v1 kind=stuck from=claude-bot role=builder -->\n"
        "## Environment failure\nApp boot exited 1 (port bind error).\n"
    ).encode("utf-8")
    runner.statuses["agent-3"] = "ended"
    assert worker.tick().finished == (ui_stuck.id,)
    assert len(poster.calls) == 1
    assert "kind=stuck" in poster.calls[0][1]
    assert _git(["branch", "--list", "factory/issue-7600"], origin) == ""

    # 3. Linear-backed private repo (`aut0-code/aut0`) UI build with self-verification screenshots:
    # pushes bundle, creates PR #7601, attaches commit-linked GitHub PR Artifact (NOT Linear!), and posts kind=ready on PR #7601!
    aut0_job = queue.enqueue(
        JobRequest(
            repo="aut0-code/aut0",
            ticket_id="AUT-42",
            action="build",
            recipient="claude",
            source_comment_id="c-aut0",
            timeout_seconds=1800,
            head=base_sha,
            detail=json.dumps(
                {
                    "action": "build",
                    "gitBranchName": "factory/issue-7600",
                    "brief_text": "Touches: lib/dashboard_pages/accounts.py\nUpdate UI button.",
                    "venue": {"venue": "cloud", "reason": "weighted-draw-cloud"},
                }
            ),
        ),
        dedupe_key="aut0-ui-ready",
    )
    assert worker.tick().launched == (aut0_job.id,)
    p3 = cloud_dev.dev_prefix("aut0-code/aut0", aut0_job.id)
    storage.objects[p3 + "handoff.md"] = (
        f"<!-- orch:v1 kind=ready from=claude-bot role=builder head={pushed_sha[:12]} -->\n"
        "## Proof\n- ac-1: verified in browser.\n"
    ).encode("utf-8")
    storage.objects[p3 + "changes.bundle"] = bundle_bytes
    storage.objects[p3 + "manifest.json"] = json.dumps(
        {
            "artifact_name": "self-verify",
            "artifact_type": "generic",
            "summary": "Verified updated button layout.",
            "attachments": [{"file": "after.png", "alt": "Updated button view"}],
        }
    ).encode("utf-8")
    storage.objects[p3 + "artifacts.tar.gz"] = _make_tar_gz({"after.png": _png_bytes()})
    runner.statuses["agent-4"] = "ended"

    assert worker.tick().finished == (aut0_job.id,)
    assert _git(["rev-parse", "refs/heads/factory/issue-7600"], origin) == pushed_sha
    # Commit-linked PR artifact routed to GitHub PR #7601 pinned to exact pushed SHA (never Linear).
    assert len(gh_pub.published) == 1 and len(lin_pub.published) == 0
    art = gh_pub.published[0]
    assert art.scope == "pull_request"
    assert art.target_id == "7601"
    assert art.commit_oid == pushed_sha
    assert art.visibility == "private"
    # Posted kind=ready comment targeted newly created PR #7601 with full 40-char SHA + artifact link.
    posted_job, posted_body, _ = poster.calls[-1]
    assert cloud_dev.pr_target_from_job(posted_job) == "7601"
    assert f"head={pushed_sha}" in posted_body
    assert "self-verify" in posted_body


def test_secret_scan_rejection_saves_work_privately_without_push_or_publish(tmp_path: Path) -> None:
    origin, sandbox, base_sha = _init_origin_and_sandbox(tmp_path)
    _git(["checkout", "-b", "factory/issue-7600"], sandbox)
    planted = "ghp_" + ("A" * 36)
    (sandbox / "leak.py").write_text(f'TOKEN = "{planted}"\n', encoding="utf-8")
    _git(["add", "leak.py"], sandbox)
    _git(["commit", "-m", "add config"], sandbox)
    head_sha = _git(["rev-parse", "HEAD"], sandbox)
    bundle_path = tmp_path / "leak.bundle"
    _git(["bundle", "create", str(bundle_path), f"{base_sha}..HEAD"], sandbox)
    upload = {
        "handoff.md": (
            f"<!-- orch:v1 kind=ready from=claude-bot role=builder head={head_sha} -->\nReady.\n"
        ).encode("utf-8"),
        "manifest.json": json.dumps(
            {"summary": "Layout.", "attachments": [{"file": "after.png", "alt": "Updated view"}]}
        ).encode("utf-8"),
        "artifacts.tar.gz": _make_tar_gz({"after.png": _png_bytes()}),
        "changes.bundle": bundle_path.read_bytes(),
    }

    queue = SQLiteJobQueue(tmp_path / "orch.db", clock=lambda: 100.0)
    storage = _MemoryStorage()
    runner = _FakeRunner()
    gh_pub = _FakePublisher("github")
    poster = _FakePoster()
    recovery_dir = tmp_path / ("recovery-" + "r" * 150)
    logs: list[str] = []
    worker = cloud_dev.CloudJobWorker(
        queue,
        storage=storage,
        runners={"claude-cloud": runner},
        repo_context=lambda _repo: cloud_dev.CloudRepoContext(
            factory=_factory(), visibility="public", tracker="github"
        ),
        poster=poster,
        publisher_for=lambda _tracker: gh_pub,
        supported_actions=("build",),
        bundle_finalizer=cloud_bundle.CloudBundleFinalizer(
            remote_url_for=lambda _repo: str(origin), ensure_pr=lambda _j, _f, _b, _h: "7601"
        ),
        recovery_dir=recovery_dir,
        clock=lambda: 100.0,
        log=logs.append,
    )
    job = queue.enqueue(
        JobRequest(
            repo="maxharris1/factory",
            ticket_id="7600",
            action="build",
            recipient="claude",
            source_comment_id="c-leak",
            timeout_seconds=1800,
            head=base_sha,
            detail=json.dumps(
                {
                    "action": "build",
                    "gitBranchName": "factory/issue-7600",
                    "brief_text": "Touches: leak.py\nAdd config.",
                    "venue": {"venue": "cloud", "reason": "weighted-draw-cloud"},
                }
            ),
        ),
        dedupe_key="leaked-build",
    )
    assert worker.tick().launched == (job.id,)
    prefix = cloud_dev.dev_prefix("maxharris1/factory", job.id)
    storage.objects.update({prefix + name: data for name, data in upload.items()})
    runner.statuses["agent-1"] = "ended"

    assert worker.tick().failed == (job.id,)

    assert _git(["branch", "--list", "factory/issue-7600"], origin) == ""
    assert gh_pub.published == []
    assert poster.calls == []

    (saved,) = recovery_dir.iterdir()
    assert recovery_dir.stat().st_mode & 0o777 == 0o700
    assert saved.stat().st_mode & 0o777 == 0o700
    assert {path.name: path.read_bytes() for path in saved.iterdir()} == upload
    assert {path.stat().st_mode & 0o777 for path in saved.iterdir()} == {0o600}
    assert storage.deleted_prefixes == [prefix]

    fresh = tmp_path / "fresh"
    _git(["clone", str(origin), str(fresh)], tmp_path)
    assert head_sha in _git(["bundle", "list-heads", str(saved / "changes.bundle")], fresh)
    _git(["fetch", str(saved / "changes.bundle"), "HEAD"], fresh)
    assert _git(["rev-parse", "FETCH_HEAD"], fresh) == head_sha

    with queue.connect() as conn:
        job_row = conn.execute("SELECT state FROM jobs WHERE id = ?", (job.id,)).fetchone()
        run_row = conn.execute(
            "SELECT state, error FROM cloud_dev_runs WHERE job_id = ?", (job.id,)
        ).fetchone()
    assert (job_row["state"], run_row["state"]) == ("failed", "failed")
    assert str(saved) in run_row["error"]
    assert "leak.py:github-token" in run_row["error"]
    assert any(f"git fetch {saved / 'changes.bundle'} HEAD" in line for line in logs)
    assert planted not in run_row["error"] + "".join(logs)


def test_cloud_bundle_blocks_intermediate_secret_binary_nul_merge_and_retries_idempotently(
    tmp_path: Path,
) -> None:
    origin, sandbox, base_sha = _init_origin_and_sandbox(tmp_path)
    planted = "ghp_" + ("B" * 36)
    finalizer = cloud_bundle.CloudBundleFinalizer(remote_url_for=lambda _repo: str(origin))

    # 1. Intermediate add-then-delete secret commit (net diff is clean, history still has secret!).
    _git(["checkout", "-b", "feat/add-del-secret"], sandbox)
    (sandbox / "temp.py").write_text(f'KEY = "{planted}"\n', encoding="utf-8")
    _git(["add", "temp.py"], sandbox)
    _git(["commit", "-m", "commit 1 adds secret"], sandbox)
    (sandbox / "temp.py").unlink()
    (sandbox / "clean.py").write_text("CLEAN = 1\n", encoding="utf-8")
    _git(["add", "-A"], sandbox)
    _git(["commit", "-m", "commit 2 removes secret"], sandbox)
    c2_sha = _git(["rev-parse", "HEAD"], sandbox)
    b1 = tmp_path / "add_del.bundle"
    _git(["bundle", "create", str(b1), f"{base_sha}..HEAD"], sandbox)

    with pytest.raises(cloud_bundle.BundleSecretError) as exc1:
        finalizer.finalize_bundle(
            _job(head=base_sha, detail={"gitBranchName": "feat/add-del-secret"}),
            _factory(),
            b1,
            f"<!-- orch:v1 kind=ready from=claude-bot role=builder head={c2_sha} -->\nReady.\n",
        )
    assert planted not in str(exc1.value)
    assert _git(["branch", "--list", "feat/add-del-secret"], origin) == ""

    # 2. Binary NUL-byte secret smuggling (git diff without --text omits binary content).
    _git(["checkout", base_sha], sandbox)
    _git(["checkout", "-b", "feat/bin-secret"], sandbox)
    (sandbox / "payload.bin").write_bytes(b"\x00\x01\x02" + planted.encode("ascii") + b"\x00")
    _git(["add", "payload.bin"], sandbox)
    _git(["commit", "-m", "add binary blob"], sandbox)
    bin_sha = _git(["rev-parse", "HEAD"], sandbox)
    b2 = tmp_path / "bin_secret.bundle"
    _git(["bundle", "create", str(b2), f"{base_sha}..HEAD"], sandbox)

    with pytest.raises(cloud_bundle.BundleSecretError) as exc2:
        finalizer.finalize_bundle(
            _job(head=base_sha, detail={"gitBranchName": "feat/bin-secret"}),
            _factory(),
            b2,
            f"<!-- orch:v1 kind=ready from=claude-bot role=builder head={bin_sha} -->\nReady.\n",
        )
    assert planted not in str(exc2.value)
    assert _git(["branch", "--list", "feat/bin-secret"], origin) == ""

    # 3. Evil `-s ours` merge smuggling blocked (non-linear merge commit rejected).
    _git(["checkout", "--orphan", "orphan-side"], sandbox)
    _git(["rm", "-rf", "."], sandbox)
    (sandbox / "contraband.txt").write_text("smuggled\n", encoding="utf-8")
    _git(["add", "contraband.txt"], sandbox)
    _git(["commit", "-m", "orphan contraband"], sandbox)
    _git(["checkout", base_sha], sandbox)
    _git(["checkout", "-b", "feat/evil-merge"], sandbox)
    _git(["merge", "-s", "ours", "--allow-unrelated-histories", "-m", "merge ours", "orphan-side"], sandbox)
    (sandbox / "app.py").write_text("VALUE = 42\n", encoding="utf-8")
    _git(["add", "app.py"], sandbox)
    _git(["commit", "--amend", "--no-edit"], sandbox)
    merge_sha = _git(["rev-parse", "HEAD"], sandbox)
    b3 = tmp_path / "evil_merge.bundle"
    _git(["bundle", "create", str(b3), f"{base_sha}..HEAD"], sandbox)

    with pytest.raises(cloud_bundle.BundleValidationError, match="merge commit"):
        finalizer.finalize_bundle(
            _job(head=base_sha, detail={"gitBranchName": "feat/evil-merge"}),
            _factory(),
            b3,
            f"<!-- orch:v1 kind=ready from=claude-bot role=builder head={merge_sha} -->\nReady.\n",
        )
    assert _git(["branch", "--list", "feat/evil-merge"], origin) == ""

    # 4. Idempotent retry after git push already landed (e.g. crash before PR/comment step).
    _git(["checkout", base_sha], sandbox)
    _git(["checkout", "-b", "feat/idempotent-retry"], sandbox)
    (sandbox / "app.py").write_text("VALUE = 7\n", encoding="utf-8")
    _git(["add", "app.py"], sandbox)
    _git(["commit", "-m", "clean change"], sandbox)
    idem_sha = _git(["rev-parse", "HEAD"], sandbox)
    b4 = tmp_path / "idem.bundle"
    _git(["bundle", "create", str(b4), f"{base_sha}..HEAD"], sandbox)

    calls = [0]

    def _flaky_pr(_j: Job, _f: FactoryConfig, _b: str, _h: str) -> str:
        calls[0] += 1
        if calls[0] == 1:
            raise cloud_bundle.BundleError("transient gh outage after push")
        return "7699"

    retry_fin = cloud_bundle.CloudBundleFinalizer(
        remote_url_for=lambda _repo: str(origin),
        ensure_pr=_flaky_pr,
    )
    job = _job(head=base_sha, detail={"gitBranchName": "feat/idempotent-retry"})
    handoff_in = f"<!-- orch:v1 kind=ready from=claude-bot role=builder head={idem_sha} -->\nReady.\n"
    with pytest.raises(cloud_bundle.BundleError, match="transient gh outage"):
        retry_fin.finalize_bundle(job, _factory(), b4, handoff_in)
    # Branch already landed on origin; second attempt succeeds idempotently and gets PR #7699!
    assert _git(["rev-parse", "refs/heads/feat/idempotent-retry"], origin) == idem_sha
    res = retry_fin.finalize_bundle(job, _factory(), b4, handoff_in)
    assert res.head_sha == idem_sha and res.pr_number == "7699"


def test_cloud_build_and_fix_briefs_ui_vs_backend_and_degrade_contract() -> None:
    ui_build_job = _job(
        action="build",
        head=None,
        detail={
            "start_head": "a" * 40,
            "gitBranchName": "feat/ui-panel",
            "brief_text": "Touches: lib/dashboard_pages/accounts.py\nAdd venue dial.",
            "plan_text": "Step 1: edit accounts.py\nEstimate: 40",
        },
    )
    ui_factory = _factory()
    assert ui_factory.qa is not None
    ui_factory = FactoryConfig(
        **{
            **ui_factory.__dict__,
            "qa": QaConfig(
                **{
                    **ui_factory.qa.__dict__,
                    "setup": "pip install -q -r requirements.lock",
                    "fixtures_load": "python3 scripts/qa_dashboard_reset.py reset",
                    "lane": QaLane(
                        boot=ui_factory.qa.lane.boot,
                        base_url=ui_factory.qa.lane.base_url,
                        doctor=("curl -fsS -o /dev/null http://127.0.0.1:8787/status.json",),
                    ),
                }
            ),
        }
    )
    ui_brief = render_cloud_build_brief(ui_build_job, ui_factory, _targets(), visibility="public")
    assert ui_brief.boot_decision.requirement == "required"
    assert ui_brief.boot_decision.degrade_contract == "report-env-failure-explicitly"
    assert "Live App Self-Verification: REQUIRED" in ui_brief.text
    # Canonical stage order: setup -> boot -> doctor -> fixtures_load (matching lib/qa_smoke.py).
    i_setup = ui_brief.text.index("pip install -q -r requirements.lock")
    i_boot = ui_brief.text.index(ui_factory.qa.lane.boot)
    i_doctor = ui_brief.text.index("curl -fsS -o /dev/null http://127.0.0.1:8787/status.json")
    i_fixtures = ui_brief.text.index("python3 scripts/qa_dashboard_reset.py reset")
    assert i_setup < i_boot < i_doctor < i_fixtures
    assert "kind=stuck" in ui_brief.text
    assert f"git cat-file -e '{'a' * 40}^{{commit}}' 2>/dev/null || git fetch --no-tags origin {'a' * 40}" in ui_brief.text
    assert f"git checkout -B feat/ui-panel {'a' * 40}" in ui_brief.text
    assert 'BASE_SHA="$(git rev-parse HEAD)"' in ui_brief.text
    assert 'git bundle create ./cloud-out/changes.bundle "${BASE_SHA}..HEAD"' in ui_brief.text
    assert "Approved Plan" in ui_brief.text
    assert "sig123" not in repr(ui_brief)

    # Multi-line commands and inline backticks in qa.setup/boot/fixtures_load escape cleanly.
    multiline_factory = FactoryConfig(
        **{
            **ui_factory.__dict__,
            "qa": QaConfig(
                **{
                    **ui_factory.qa.__dict__,
                    "setup": "echo `date`\npip install -q -r requirements.lock",
                    "fixtures_load": "echo `whoami`",
                    "lane": QaLane(
                        boot="export PORT=8787\npython3 server.py &",
                        base_url=ui_factory.qa.lane.base_url,
                        doctor=ui_factory.qa.lane.doctor,
                    ),
                }
            ),
        }
    )
    ml_brief = render_cloud_build_brief(ui_build_job, multiline_factory, _targets(), visibility="public")
    assert "  ```bash\n  echo `date`\n  pip install -q -r requirements.lock\n  ```\n" in ml_brief.text
    assert "  ```bash\n  export PORT=8787\n  python3 server.py &\n  ```\n" in ml_brief.text
    assert "``echo `whoami` ``" in ml_brief.text or "`` echo `whoami` ``" in ml_brief.text

    # Leading-dash base_ref fails closed rather than injecting a git option flag.
    bad_ref_job = _job(action="build", head="-f", detail={"gitBranchName": "feat/bad"})
    with pytest.raises(ValueError, match="invalid starting base_ref"):
        render_cloud_build_brief(bad_ref_job, ui_factory, _targets(), visibility="public")

    # Pure backend CI/review fix (no UI paths, no qa_findings) skips live app boot.
    backend_fix_job = _job(
        action="fix",
        head="b" * 40,
        detail={
            "pr_number": 7569,
            "gitBranchName": "feat/backend-fix",
            "brief_text": "Touches: lib/queue.py\nFix claim ordering.",
            "instruction": "Address review finding f-1.",
        },
    )
    fix_brief = render_cloud_fix_brief(backend_fix_job, _factory(), _targets(), visibility="public")
    assert fix_brief.boot_decision.requirement == "skip"
    assert fix_brief.boot_decision.reason == "non-ui-ticket"
    assert "Live App Self-Verification: SKIP (non-UI ticket)" in fix_brief.text
    assert "Fix Instruction" in fix_brief.text
    assert "#7569" in fix_brief.text

    # Fix job carrying `qa_findings` MUST require live app boot even without `Touches:` UI paths.
    qa_fix_job = _job(
        action="fix",
        head="c" * 40,
        detail={
            "pr_number": 7569,
            "gitBranchName": "feat/qa-fix",
            "brief_text": "Fix broken dashboard rendering.",
            "qa_findings": [{"id": "qa-1", "detail": "modal overlaps header"}],
        },
    )
    qa_fix_brief = render_cloud_fix_brief(qa_fix_job, _factory(), _targets(), visibility="public")
    assert qa_fix_brief.boot_decision.requirement == "required"
    assert "Live App Self-Verification: REQUIRED" in qa_fix_brief.text
    assert "QA Findings" in qa_fix_brief.text


def test_a_retry_after_the_push_judges_only_the_bundle_when_the_base_moved(tmp_path: Path) -> None:
    origin, sandbox, base_sha = _init_origin_and_sandbox(tmp_path)
    main = _git(["rev-parse", "--abbrev-ref", "HEAD"], origin)
    planted = "ghp_" + ("C" * 36)
    (sandbox / "old.py").write_text(f'KEY = "{planted}"\n', encoding="utf-8")
    _git(["add", "old.py"], sandbox)
    _git(["commit", "-m", "older line on the base"], sandbox)
    _git(["push", str(origin), f"HEAD:refs/heads/{main}"], sandbox)
    base_sha = _git(["rev-parse", "HEAD"], sandbox)

    _git(["checkout", "-b", "feat/no-start-head"], sandbox)
    (sandbox / "app.py").write_text("VALUE = 8\n", encoding="utf-8")
    _git(["add", "app.py"], sandbox)
    _git(["commit", "-m", "clean change"], sandbox)
    head = _git(["rev-parse", "HEAD"], sandbox)
    bundle = tmp_path / "retry.bundle"
    _git(["bundle", "create", str(bundle), f"{base_sha}..HEAD"], sandbox)

    calls: list[str] = []

    def flaky_pr(_job: Job, _factory: FactoryConfig, _branch: str, pushed: str) -> str:
        calls.append(pushed)
        if len(calls) == 1:
            raise cloud_bundle.BundleError("transient gh outage after push")
        return "7700"

    finalizer = cloud_bundle.CloudBundleFinalizer(
        remote_url_for=lambda _repo: str(origin), ensure_pr=flaky_pr, max_files=3
    )
    job = _job(head=None, detail={"gitBranchName": "feat/no-start-head"})
    handoff = f"<!-- orch:v1 kind=ready from=claude-bot role=builder head={head} -->\nReady.\n"
    with pytest.raises(cloud_bundle.BundleError, match="transient gh outage"):
        finalizer.finalize_bundle(job, _factory(), bundle, handoff)

    _git(["checkout", base_sha], sandbox)
    (sandbox / "old.py").unlink()
    for index in range(5):
        (sandbox / f"new{index}.py").write_text("X = 1\n", encoding="utf-8")
    _git(["add", "-A"], sandbox)
    _git(["commit", "-m", "the base moves on"], sandbox)
    _git(["push", str(origin), f"HEAD:refs/heads/{main}"], sandbox)

    result = finalizer.finalize_bundle(job, _factory(), bundle, handoff)
    assert (result.head_sha, result.pr_number) == (head, "7700")


_PEM = "-----BEGIN " + "RSA PRIVATE KEY-----\ndummy body\n-----END RSA PRIVATE KEY-----\n"
_OPEN_KEY = _PEM.partition("-----END")[0]
_TOKEN = "ghp_" + "D" * 36
_BINARY_TOKEN = "\0\n" + _TOKEN + "\n"
_FIXTURE = "tests/key fixture.py"


def _seed_scan_base(tmp_path: Path, content: str) -> tuple[Path, Path, str]:
    origin, sandbox, _ = _init_origin_and_sandbox(tmp_path)
    (sandbox / "tests").mkdir()
    (sandbox / _FIXTURE).write_text(content, encoding="utf-8")
    (sandbox / ".gitattributes").write_text("*.dat -diff\n", encoding="utf-8")
    _git(["add", "-A"], sandbox)
    _git(["commit", "-m", "seed fixture"], sandbox)
    _git(["push", "origin", "main"], sandbox)
    _git(["checkout", "-b", "feat/scan"], sandbox)
    return origin, sandbox, _git(["rev-parse", "HEAD"], sandbox)


def _finalize_scan(
    origin: Path, sandbox: Path, base: str, *, max_scan_bytes: int = cloud_bundle.DEFAULT_MAX_SCAN_BYTES
) -> cloud_bundle.BundleResult:
    _git(["add", "-A"], sandbox)
    _git(["commit", "-m", "edit fixtures"], sandbox)
    head = _git(["rev-parse", "HEAD"], sandbox)
    bundle = sandbox.parent / "changes.bundle"
    _git(["bundle", "create", str(bundle), f"{base}..HEAD"], sandbox)
    finalizer = cloud_bundle.CloudBundleFinalizer(
        remote_url_for=lambda _repo: str(origin), max_scan_bytes=max_scan_bytes
    )
    return finalizer.finalize_bundle(
        _job(head=base, detail={"gitBranchName": "feat/scan"}),
        _factory(),
        bundle,
        f"<!-- orch:v1 kind=ready from=claude-bot role=builder head={head} -->\nReady.\n",
    )


def test_unrelated_edit_beside_preexisting_private_key_fixture_passes(tmp_path: Path) -> None:
    content = f'KEY = """{_PEM}"""\nESCAPED = {_PEM!r}\nTOKEN = "{_TOKEN}"\n'
    origin, sandbox, base = _seed_scan_base(tmp_path, content)
    (sandbox / _FIXTURE).write_text(content + "VALUE = 2\n", encoding="utf-8")

    result = _finalize_scan(origin, sandbox, base)

    head = _git(["rev-parse", "HEAD"], sandbox)
    assert result.head_sha == head
    assert _git(["rev-parse", "refs/heads/feat/scan"], origin) == head


def _assert_scan_blocked(origin: Path, sandbox: Path, base: str, path: str, pattern: str) -> None:
    with pytest.raises(cloud_bundle.BundleSecretError) as exc:
        _finalize_scan(origin, sandbox, base)
    assert str(exc.value) == f"secret scan blocked push ({path}:{pattern})"
    assert _git(["branch", "--list", "feat/scan"], origin) == ""


@pytest.mark.parametrize(
    ("original", "changed", "pattern"),
    [
        pytest.param(_PEM, _PEM.replace("dummy", "changed"), "private-key", id="body"),
        pytest.param(_OPEN_KEY, _OPEN_KEY.replace("dummy", "changed"), "private-key", id="unterminated"),
        pytest.param(_BINARY_TOKEN, _BINARY_TOKEN.replace("D", "E"), "github-token", id="modified-token"),
        pytest.param(_BINARY_TOKEN, _BINARY_TOKEN + _TOKEN + "\n", "github-token", id="duplicate"),
    ],
)
def test_bundle_scan_blocks_changed_or_duplicate_secrets(
    tmp_path: Path, original: str, changed: str, pattern: str
) -> None:
    origin, sandbox, base = _seed_scan_base(tmp_path, original)
    (sandbox / _FIXTURE).write_text(changed, encoding="utf-8")
    _assert_scan_blocked(origin, sandbox, base, _FIXTURE, pattern)


@pytest.mark.parametrize("path", ["tests/new.py", "hidden.dat", "temporary.dat"])
def test_bundle_scan_blocks_newly_introduced_secrets(tmp_path: Path, path: str) -> None:
    origin, sandbox, base = _seed_scan_base(tmp_path, _PEM)
    (sandbox / path).write_text(_TOKEN + "\n", encoding="utf-8")
    if path == "temporary.dat":
        _git(["add", path], sandbox)
        _git(["commit", "-m", "temporary file"], sandbox)
        (sandbox / path).unlink()
        (sandbox / "app.py").write_text("VALUE = 2\n", encoding="utf-8")
    _assert_scan_blocked(origin, sandbox, base, path, "github-token")


@pytest.mark.parametrize("change", ["copy", "move", "shared-blob"])
def test_bundle_scan_blocks_secrets_at_another_path(tmp_path: Path, change: str) -> None:
    origin, sandbox, base = _seed_scan_base(tmp_path, _PEM)
    path = "tests/second.dat"
    if change == "move":
        _git(["mv", _FIXTURE, path], sandbox)
    else:
        source = sandbox / _FIXTURE
        if change == "shared-blob":
            source.write_text(_PEM + "\0\n", encoding="utf-8")
        (sandbox / path).write_bytes(source.read_bytes())
    _assert_scan_blocked(origin, sandbox, base, path, "private-key")


def test_bundle_scan_enforces_max_scan_bytes_across_new_and_base_blobs(tmp_path: Path) -> None:
    content = _PEM + "x" * 2048 + "\n"
    origin, sandbox, base = _seed_scan_base(tmp_path, content)
    (sandbox / _FIXTURE).write_text(content + "VALUE = 2\n", encoding="utf-8")

    with pytest.raises(cloud_bundle.BundleValidationError, match="secret-scan byte limit"):
        _finalize_scan(origin, sandbox, base, max_scan_bytes=4096)
    assert _git(["branch", "--list", "feat/scan"], origin) == ""


def test_bundle_scan_rejects_missing_and_non_blob_objects(tmp_path: Path) -> None:
    origin, _, commit = _init_origin_and_sandbox(tmp_path)
    for oid in (b"f" * 40, commit.encode("ascii")):
        with pytest.raises(cloud_bundle.BundleError, match="missing or invalid blob"):
            cloud_bundle._read_blobs(origin, [oid], remaining_bytes=4096, timeout=10)
