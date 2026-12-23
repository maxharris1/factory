"""Tests for tracker-pluggable artifact publishing and smart app-boot policy."""

from __future__ import annotations

import json
import subprocess
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path

import pytest

from lib.artifact_store import (
    AppBootInput,
    ArtifactDraft,
    ArtifactRefused,
    GitHubArtifactsPublisher,
    LinearArtifactsPublisher,
    MediaAttachment,
    decide_app_boot,
    format_artifact_links,
    select_publisher,
    validate_and_check_safety,
)


@dataclass
class _FakeLinear:
    issues: dict[str, str] = field(default_factory=dict)
    comments: dict[str, list[tuple[str, str]]] = field(default_factory=dict)
    uploads: list[tuple[Path, str, str, int]] = field(default_factory=list)

    def issue_id(self, identifier: str) -> str:
        return self.issues[identifier]

    def find_comment(self, issue_id: str, marker: str) -> str | None:
        return next(
            (cid for cid, body in self.comments.get(issue_id, []) if marker.strip() in body.splitlines()),
            None,
        )

    def upload(self, path: Path, filename: str, content_type: str, size: int) -> str:
        self.uploads.append((path, filename, content_type, size))
        return f"https://uploads.linear.invalid/{len(self.uploads)}/{filename}"

    def comment(self, issue_id: str, body: str) -> str:
        cid = f"comment-{sum(map(len, self.comments.values())) + 1}"
        self.comments.setdefault(issue_id, []).append((cid, body))
        return cid

_HEAD = "a" * 40


def _fake_png(tmp_path: Path, name: str = "before.png") -> Path:
    path = tmp_path / name
    path.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 32)
    return path


def test_github_issue_artifact_publish_with_attachments(tmp_path: Path) -> None:
    shot = _fake_png(tmp_path, "dashboard-before.png")
    calls: list[tuple[list[str], bytes | None]] = []

    def fake_gh(argv: Sequence[str], stdin: bytes | None, _timeout: float) -> subprocess.CompletedProcess[bytes]:
        calls.append((list(argv), stdin))
        return subprocess.CompletedProcess(
            list(argv),
            0,
            b"Created artifact https://github.com/maxharris1/factory/issues/7565#artifact-1\n",
            b"",
        )

    publisher = select_publisher("github", run_gh=fake_gh)
    assert isinstance(publisher, GitHubArtifactsPublisher)

    published = publisher.publish(
        ArtifactDraft(
            repo="maxharris1/factory",
            target_id="7565",
            scope="issue",
            name="Plan and visual context",
            artifact_type="plan",
            body="## Plan\n- ac-1: Fix routing slider layout.\n",
            attachments=(MediaAttachment(shot, "Current routing layout"),),
            visibility="public",
        )
    )

    assert published.platform == "github"
    assert published.scope == "issue"
    assert published.attached_count == 1
    assert published.sanitized is True
    assert published.url == "https://github.com/maxharris1/factory/issues/7565#artifact-1"
    argv, stdin = calls[0]
    assert argv[:5] == ["gh", "issue", "artifact", "create", "7565"]
    assert "--type" in argv and argv[argv.index("--type") + 1] == "plan"
    assert "--attach" in argv
    assert f"{shot}#Current routing layout" in argv
    assert stdin == b"## Plan\n- ac-1: Fix routing slider layout.\n"


def test_github_pr_artifact_publish_pins_commit_oid() -> None:
    calls: list[tuple[list[str], bytes | None]] = []

    def fake_gh(argv: Sequence[str], stdin: bytes | None, _timeout: float) -> subprocess.CompletedProcess[bytes]:
        calls.append((list(argv), stdin))
        reply = json.dumps({"html_url": "https://github.com/maxharris1/Cleffy/pull/1412/artifacts/self-verify"})
        return subprocess.CompletedProcess(list(argv), 0, reply.encode("utf-8"), b"")

    publisher = GitHubArtifactsPublisher(run_gh=fake_gh)
    published = publisher.publish(
        ArtifactDraft(
            repo="maxharris1/Cleffy",
            target_id="1412",
            scope="pull_request",
            name="Self Verify",
            artifact_type="generic",
            commit_oid=_HEAD,
            body="## Self-verification\nAll UI scenarios verified on fixture seed.\n",
            visibility="public",
        )
    )

    assert published.commit_oid == _HEAD
    assert published.url == "https://github.com/maxharris1/Cleffy/pull/1412/artifacts/self-verify"
    argv, stdin = calls[0]
    assert argv[:5] == ["gh", "api", "-X", "PUT", "repos/maxharris1/Cleffy/pulls/1412/artifacts/self-verify"]
    payload = json.loads((stdin or b"").decode("utf-8"))
    assert payload["type"] == "generic"
    assert payload["commit_oid"] == _HEAD

    summary = format_artifact_links([published])
    assert "## Artifacts" in summary
    assert "[Self Verify](https://github.com/maxharris1/Cleffy/pull/1412/artifacts/self-verify)" in summary
    assert f"`{_HEAD[:12]}`" in summary


def test_linear_publisher_posts_issue_artifacts_to_linear_and_pr_to_github(tmp_path: Path) -> None:
    shot = _fake_png(tmp_path, "aut0-before.png")
    fake_linear = _FakeLinear(issues={"AUT-2501": "uuid-2501"})
    gh_calls: list[list[str]] = []

    def fake_gh(argv: Sequence[str], stdin: bytes | None, _timeout: float) -> subprocess.CompletedProcess[bytes]:
        gh_calls.append(list(argv))
        return subprocess.CompletedProcess(
            list(argv),
            0,
            b'{"html_url":"https://github.com/aut0-code/aut0/pull/1520/artifacts/self-verify"}',
            b"",
        )

    publisher = select_publisher(
        "linear",
        linear=fake_linear,
        github_pr_publisher=GitHubArtifactsPublisher(run_gh=fake_gh),
    )
    assert isinstance(publisher, LinearArtifactsPublisher)

    issue_draft = ArtifactDraft(
        repo="aut0-code/aut0",
        target_id="AUT-2501",
        scope="issue",
        name="Plan visual notes",
        artifact_type="plan",
        body="Captured before-state for dashboard filter bar.",
        attachments=(MediaAttachment(shot, "Filter bar before fix"),),
        visibility="private",
    )
    first = publisher.publish(issue_draft)
    # Idempotent replay should not duplicate uploads or comments.
    second = publisher.publish(issue_draft)

    assert first.platform == "linear"
    assert first.attached_count == 1
    assert second.body_sha256 == first.body_sha256
    assert len(fake_linear.uploads) == 1
    assert len(fake_linear.comments["uuid-2501"]) == 1
    assert "![Filter bar before fix](https://uploads.linear.invalid/1/aut0-before.png)" in fake_linear.comments["uuid-2501"][0][1]
    # GitHub was never called for the Linear issue artifact.
    assert gh_calls == []

    # PR-level commit-linked artifact still routes to private GitHub PR Artifacts.
    pr_pub = publisher.publish(
        ArtifactDraft(
            repo="aut0-code/aut0",
            target_id="1520",
            scope="pull_request",
            name="Self Verify",
            commit_oid=_HEAD,
            body="Passed UI check at /home/claude-bot/factory-work (private repo allowed).",
            visibility="private",
        )
    )
    assert pr_pub.platform == "github"
    assert len(gh_calls) == 1


def test_public_repo_sanitization_blocks_secrets_presigned_urls_tailnet_and_host_paths() -> None:
    fake_gh_token = "ghp_" + "a" * 40
    fake_key_header = "-----" + "BEGIN PRIVATE KEY" + "-----"

    cases = [
        (f"token leak {fake_gh_token}", "secret-detected"),
        (f"key {fake_key_header}\nabc", "secret-detected"),
        ("see https://bucket.s3.amazonaws.com/k?X-Amz-Signature=deadbeef", "presigned-url-detected"),
        ("dashboard https://pc-wsl-bots.tail68624b.ts.net:8443/qa/runs/1", "private-tailnet-url-detected"),
        ("read /home/claude-bot/factory-work/run.log", "private-host-path-detected"),
    ]
    for body, expected_reason in cases:
        draft = ArtifactDraft(
            repo="maxharris1/factory",
            target_id="7565",
            scope="issue",
            name="Plan",
            body=body,
            visibility="public",
        )
        with pytest.raises(ArtifactRefused) as exc_info:
            validate_and_check_safety(draft)
        assert exc_info.value.reason == expected_reason


def test_pr_artifact_requires_valid_commit_oid() -> None:
    missing = ArtifactDraft(
        repo="maxharris1/factory",
        target_id="7566",
        scope="pull_request",
        name="Self Verify",
        body="Checked.",
        commit_oid=None,
    )
    with pytest.raises(ArtifactRefused) as exc_info:
        validate_and_check_safety(missing)
    assert exc_info.value.reason == "missing-commit-oid"


def test_decide_app_boot_skips_backend_and_preapproved_planner_assets() -> None:
    # 1. Pure backend ticket skips app boot in every role.
    for role in ("plan", "build", "fix", "review"):
        decision = decide_app_boot(
            AppBootInput(
                role=role,
                touched_paths=("lib/venue_routing.py",),
                qa_paths=("lib/dashboard_pages/**",),
            )
        )
        assert decision.requirement == "skip"
        assert decision.reason == "non-ui-ticket"

    # 2. UI ticket WITHOUT pre-approved assets -> planner MUST boot app to clarify visuals.
    needs_clarify = decide_app_boot(
        AppBootInput(
            role="plan",
            touched_paths=("lib/dashboard_pages/accounts.py",),
            qa_paths=("lib/dashboard_pages/**",),
        )
    )
    assert needs_clarify.requirement == "required"
    assert needs_clarify.reason == "ui-clarification-needed"
    assert needs_clarify.has_preapproved_assets is False

    # 3. UI ticket WITH pre-approved design assets in brief -> planner SKIPS unnecessary app boot.
    brief_with_assets = (
        "### Design reference\n"
        "- docs/design/mission-control/live-qa/stills/QaLanePhone.png\n"
        "### Ticket\n"
        "Update the layout.\n"
    )
    preapproved = decide_app_boot(
        AppBootInput(
            role="plan",
            touched_paths=("lib/dashboard_pages/accounts.py",),
            qa_paths=("lib/dashboard_pages/**",),
            brief_body=brief_with_assets,
            unresolved_design_gaps=0,
        )
    )
    assert preapproved.requirement == "skip"
    assert preapproved.reason == "preapproved-assets-present"
    assert preapproved.has_preapproved_assets is True

    # 4. If design assets have unresolved gaps, planner still boots the app.
    gapped = decide_app_boot(
        AppBootInput(
            role="plan",
            touched_paths=("lib/dashboard_pages/accounts.py",),
            qa_paths=("lib/dashboard_pages/**",),
            brief_body=brief_with_assets,
            unresolved_design_gaps=1,
        )
    )
    assert gapped.requirement == "required"
    assert gapped.reason == "ui-clarification-needed"

    # 5. Builder STILL requires live app self-verification on UI tickets even when pre-approved assets exist.
    builder_ui = decide_app_boot(
        AppBootInput(
            role="build",
            touched_paths=("lib/dashboard_pages/accounts.py",),
            qa_paths=("lib/dashboard_pages/**",),
            brief_body=brief_with_assets,
        )
    )
    assert builder_ui.requirement == "required"
    assert builder_ui.reason == "ui-self-verification-required"
    assert builder_ui.degrade_contract == "report-env-failure-explicitly"

    # 6. Unified verifier (review) requires live app boot on UI PRs.
    verifier_ui = decide_app_boot(
        AppBootInput(
            role="review",
            touched_paths=("src/features/viewer/ScoreView.tsx",),
            qa_paths=("src/**",),
        )
    )
    assert verifier_ui.requirement == "required"
    assert verifier_ui.reason == "ui-independent-verification-required"

    # 7. Explicit live inspection overrides pre-approved assets for planner; missing app env degrades explicitly for builder.
    forced_plan = decide_app_boot(
        AppBootInput(
            role="plan",
            touched_paths=("lib/dashboard_pages/accounts.py",),
            qa_paths=("lib/dashboard_pages/**",),
            brief_body=brief_with_assets,
            explicit_live_inspection=True,
        )
    )
    assert forced_plan.requirement == "required"
    assert forced_plan.reason == "ui-clarification-needed"

    no_env_build = decide_app_boot(
        AppBootInput(
            role="build",
            touched_paths=("lib/dashboard_pages/accounts.py",),
            qa_paths=("lib/dashboard_pages/**",),
            has_app_env=False,
        )
    )
    assert no_env_build.requirement == "skip"
    assert no_env_build.reason == "repo-has-no-app-env"
    assert no_env_build.degrade_contract == "report-env-failure-explicitly"


def test_custom_tracker_registration_and_list_artifacts() -> None:
    from lib.artifact_store import PublishedArtifact, register_publisher

    class _DummyPublisher:
        platform = "shortcut"

        def publish(self, draft: ArtifactDraft) -> PublishedArtifact:
            validate_and_check_safety(draft)
            return PublishedArtifact(
                platform="shortcut",
                scope=draft.scope,
                repo=draft.repo,
                target_id=draft.target_id,
                name=draft.name,
                artifact_type=draft.artifact_type,
                commit_oid=draft.commit_oid,
                url="https://app.shortcut.com/story/9",
                body_sha256="0" * 64,
                attached_count=0,
                sanitized=draft.visibility == "public",
            )

        def list_artifacts(self, repo: str, target_id: str, scope: str) -> list[dict[str, object]]:
            return [{"repo": repo, "target_id": target_id, "scope": scope}]

    register_publisher("shortcut", lambda: _DummyPublisher())
    pub = select_publisher("shortcut")
    res = pub.publish(
        ArtifactDraft(
            repo="maxharris1/factory",
            target_id="SC-9",
            scope="issue",
            name="Plan",
            body="Structured plan.",
        )
    )
    assert res.platform == "shortcut"
    assert pub.list_artifacts("maxharris1/factory", "SC-9", "issue") == [
        {"repo": "maxharris1/factory", "target_id": "SC-9", "scope": "issue"}
    ]

    def fake_gh(argv: Sequence[str], stdin: bytes | None, _timeout: float) -> subprocess.CompletedProcess[bytes]:
        return subprocess.CompletedProcess(list(argv), 0, b'[{"name":"plan"}]', b"")

    gh_pub = GitHubArtifactsPublisher(run_gh=fake_gh)
    assert gh_pub.list_artifacts("maxharris1/factory", "7565", "issue") == [{"name": "plan"}]

