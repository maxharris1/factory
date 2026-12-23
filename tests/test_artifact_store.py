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
    PublishedArtifact,
    decide_app_boot,
    format_artifact_links,
    register_publisher,
    select_publisher,
    validate_and_check_safety,
)

_HEAD = "a" * 40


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


def _fake_media(tmp_path: Path, name: str = "before.png", content: bytes | None = None) -> Path:
    path = tmp_path / name
    payload = content if content is not None else (b"\x89PNG\r\n\x1a\n" + b"\x00" * 32)
    path.write_bytes(payload)
    return path


def test_github_issue_artifact_publish_with_attachments(tmp_path: Path) -> None:
    shot = _fake_media(tmp_path, "dashboard-before.png")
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
            body=(
                "## Plan\n"
                "- ac-1: Basic layout checks and session_cookie = None guard at /home/settings "
                "(no bearer tokens stored).\n"
            ),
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
    assert b"Basic layout checks" in (stdin or b"")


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


def test_linear_publisher_idempotency_tracks_attachments_video_and_double_dash_names(tmp_path: Path) -> None:
    shot = _fake_media(tmp_path, "aut0-before.png")
    clip = _fake_media(tmp_path, "walkthrough.webm", b"\x1a\x45\xdf\xa3" + b"\x00" * 32)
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

    draft_v1 = ArtifactDraft(
        repo="aut0-code/aut0",
        target_id="AUT-2501",
        scope="issue",
        name="Plan -- visual notes",
        artifact_type="plan",
        body="Captured before-state for dashboard filter bar.",
        attachments=(MediaAttachment(shot, "Filter bar before fix"),),
        visibility="private",
    )
    first = publisher.publish(draft_v1)
    # Exact replay is idempotent.
    replay = publisher.publish(draft_v1)
    assert first.platform == "linear"
    assert replay.body_sha256 == first.body_sha256
    assert len(fake_linear.uploads) == 1
    assert len(fake_linear.comments["uuid-2501"]) == 1
    # Marker contains no raw '--' from draft.name.
    marker_line = fake_linear.comments["uuid-2501"][0][1].splitlines()[0]
    assert marker_line.startswith("<!-- factory-artifact id=") and marker_line.endswith(" -->")
    assert marker_line.count("--") == 2  # only opening and closing HTML comment delimiters

    # Adding a video attachment with the same body publishes a new comment and renders video as link.
    draft_v2 = ArtifactDraft(
        repo="aut0-code/aut0",
        target_id="AUT-2501",
        scope="issue",
        name="Plan -- visual notes",
        artifact_type="plan",
        body="Captured before-state for dashboard filter bar.",
        attachments=(
            MediaAttachment(shot, "Filter bar before fix"),
            MediaAttachment(clip, "Filter walkthrough"),
        ),
        visibility="private",
    )
    second = publisher.publish(draft_v2)
    assert second.attached_count == 2
    assert len(fake_linear.comments["uuid-2501"]) == 2
    v2_body = fake_linear.comments["uuid-2501"][1][1]
    assert "![Filter bar before fix](" in v2_body
    assert "- [Filter walkthrough](" in v2_body
    assert "![Filter walkthrough](" not in v2_body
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


def test_public_repo_sanitization_blocks_all_bypasses(tmp_path: Path) -> None:
    shot = _fake_media(tmp_path, "clean.png")
    fake_gh_token = "ghp_" + "a" * 40
    fake_key_header = "-----" + "BEGIN PRIVATE KEY" + "-----"
    fake_bearer = "Authorization: " + "Bearer " + "secretvalue123"
    fake_webhook = "FACTORY_WEBHOOK_" + "AUTH=abc"

    body_cases = [
        (f"token leak {fake_gh_token}", "secret-detected"),
        (f"key {fake_key_header}\nabc", "secret-detected"),
        (fake_bearer, "secret-detected"),
        ("Basic " + "dXNlcjpwYXNz==", "secret-detected"),
        (fake_webhook, "secret-detected"),
        ("db postgres://admin:supersecret@db.internal:5432/app", "secret-detected"),
        ("see https://bucket.s3.amazonaws.com/k?X-Amz-Signature=deadbeef", "presigned-url-detected"),
        ("encoded https://bucket.s3.amazonaws.com/k?X-Amz-Signature%3Ddeadbeef", "presigned-url-detected"),
        ("dashboard https://pc-wsl-bots.tail68624b.ts.net:8443/qa/runs/1", "private-tailnet-url-detected"),
        ("proto-rel //pc-wsl-bots.tail68624b.ts.net:8443/img.png", "private-tailnet-url-detected"),
        ("tailscale ip 100.88.12.4:8443", "private-tailnet-url-detected"),
        ("read /home/claude-bot/factory-work/run.log", "private-host-path-detected"),
        ("win path C:\\Users\\suhtl\\Factory\\factory", "private-host-path-detected"),
        ("wsl path /mnt/c/Users/suhtl/secret.txt", "private-host-path-detected"),
    ]
    for body, expected_reason in body_cases:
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

    # Visibility must fail closed on unknown strings.
    with pytest.raises(ArtifactRefused) as vis_err:
        validate_and_check_safety(
            ArtifactDraft(
                repo="maxharris1/factory",
                target_id="7565",
                scope="issue",
                name="Plan",
                body="Clean.",
                visibility="Public",  # type: ignore[arg-type]
            )
        )
    assert vis_err.value.reason == "bad-visibility"

    # Name and attachment alt_text are scanned too.
    with pytest.raises(ArtifactRefused) as name_err:
        validate_and_check_safety(
            ArtifactDraft(
                repo="maxharris1/factory",
                target_id="7565",
                scope="issue",
                name=fake_gh_token,
                body="Clean.",
                visibility="public",
            )
        )
    assert name_err.value.reason == "secret-detected"

    with pytest.raises(ArtifactRefused) as alt_err:
        validate_and_check_safety(
            ArtifactDraft(
                repo="maxharris1/factory",
                target_id="7565",
                scope="issue",
                name="Plan",
                body="Clean.",
                attachments=(MediaAttachment(shot, "See pc.tail1.ts.net"),),
                visibility="public",
            )
        )
    assert alt_err.value.reason == "private-tailnet-url-detected"


def test_attachment_and_link_validation_hardening(tmp_path: Path) -> None:
    txt = _fake_media(tmp_path, "notes.txt", b"hello")
    png = _fake_media(tmp_path, "ok.png")
    hash_dir = tmp_path / "issue-#7565"
    hash_dir.mkdir()
    hash_png = _fake_media(hash_dir, "shot.png")

    # Unsupported extension cannot be bypassed via content_type override.
    with pytest.raises(ArtifactRefused) as ct_err:
        validate_and_check_safety(
            ArtifactDraft(
                repo="maxharris1/factory",
                target_id="7565",
                scope="issue",
                name="Plan",
                body="Clean.",
                attachments=(MediaAttachment(txt, "Not an image", content_type="image/png"),),
            )
        )
    assert ct_err.value.reason == "bad-attachment"

    # Mismatched content_type for valid suffix is rejected.
    with pytest.raises(ArtifactRefused) as mismatch_err:
        validate_and_check_safety(
            ArtifactDraft(
                repo="maxharris1/factory",
                target_id="7565",
                scope="issue",
                name="Plan",
                body="Clean.",
                attachments=(MediaAttachment(png, "Bad mime", content_type="text/html"),),
            )
        )
    assert mismatch_err.value.reason == "bad-attachment"

    # '#' in path and Markdown brackets in alt_text are rejected.
    with pytest.raises(ArtifactRefused) as hash_err:
        validate_and_check_safety(
            ArtifactDraft(
                repo="maxharris1/factory",
                target_id="7565",
                scope="issue",
                name="Plan",
                body="Clean.",
                attachments=(MediaAttachment(hash_png, "Caption"),),
            )
        )
    assert hash_err.value.reason == "bad-attachment"

    with pytest.raises(ArtifactRefused) as md_err:
        validate_and_check_safety(
            ArtifactDraft(
                repo="maxharris1/factory",
                target_id="7565",
                scope="issue",
                name="Plan",
                body="Clean.",
                attachments=(MediaAttachment(png, "x](https://evil.test)"),),
            )
        )
    assert md_err.value.reason == "bad-attachment"

    # Link artifacts reject attachments and control characters in link_url.
    with pytest.raises(ArtifactRefused) as link_att_err:
        validate_and_check_safety(
            ArtifactDraft(
                repo="maxharris1/factory",
                target_id="7565",
                scope="issue",
                name="Link",
                body="",
                artifact_type="link",
                link_url="https://github.com/maxharris1/factory/issues/7565",
                attachments=(MediaAttachment(png, "Caption"),),
            )
        )
    assert link_att_err.value.reason == "bad-attachment"

    with pytest.raises(ArtifactRefused) as link_nul_err:
        validate_and_check_safety(
            ArtifactDraft(
                repo="maxharris1/factory",
                target_id="7565",
                scope="issue",
                name="Link",
                body="",
                artifact_type="link",
                link_url="https://github.com/maxharris1/factory\x00/bad",
            )
        )
    assert link_nul_err.value.reason == "empty-body"


def test_pr_artifact_requires_valid_commit_oid_and_list_handles_bad_json() -> None:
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

    def bad_json_gh(argv: Sequence[str], stdin: bytes | None, _timeout: float) -> subprocess.CompletedProcess[bytes]:
        return subprocess.CompletedProcess(list(argv), 0, b"{not-json", b"")

    gh_pub = GitHubArtifactsPublisher(run_gh=bad_json_gh)
    with pytest.raises(ArtifactRefused) as json_err:
        gh_pub.list_artifacts("maxharris1/factory", "7565", "issue")
    assert json_err.value.reason == "publish-failed"

    with pytest.raises(ArtifactRefused) as scope_err:
        gh_pub.list_artifacts("maxharris1/factory", "7565", "bogus")  # type: ignore[arg-type]
    assert scope_err.value.reason == "bad-target"


def test_decide_app_boot_handles_directory_touches_blank_refs_explicit_override_and_invalid_roles() -> None:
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

    # 2. Directory Touches: entry (e.g. lib/dashboard_pages/) still matches qa_paths!
    dir_plan = decide_app_boot(
        AppBootInput(
            role="plan",
            touched_paths=("lib/dashboard_pages/",),
            qa_paths=("lib/dashboard_pages/**",),
        )
    )
    assert dir_plan.requirement == "required"
    assert dir_plan.reason == "ui-clarification-needed"

    # 3. Blank design ref lines do NOT set has_preapproved_assets or ui_surface.
    blank_brief = "### Design reference\n-   \n### Ticket\nRefactor backend.\n"
    blank_backend = decide_app_boot(
        AppBootInput(
            role="plan",
            touched_paths=("lib/venue_routing.py",),
            qa_paths=("lib/dashboard_pages/**",),
            brief_body=blank_brief,
            design_refs=("  ",),
        )
    )
    assert blank_backend.ui_surface is False
    assert blank_backend.has_preapproved_assets is False
    assert blank_backend.requirement == "skip"

    # 4. Complete pre-approved design assets let planner skip unnecessary app boot.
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

    # 5. explicit_live_inspection=True overrides both non-UI path and pre-approved assets for planner.
    explicit_non_ui = decide_app_boot(
        AppBootInput(
            role="plan",
            touched_paths=("lib/dashboard_telemetry.py",),
            qa_paths=("lib/dashboard_pages/**",),
            explicit_live_inspection=True,
        )
    )
    assert explicit_non_ui.requirement == "required"
    assert explicit_non_ui.reason == "ui-clarification-needed"

    # 6. Builder requires live UI self-verification even with pre-approved assets, and degrades explicitly when no app env.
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

    # 7. Unknown role raises ValueError instead of silently coercing to review.
    with pytest.raises(ValueError, match="unsupported app-boot role"):
        decide_app_boot(AppBootInput(role="qa"))  # type: ignore[arg-type]


def test_custom_tracker_registration_and_list_artifacts() -> None:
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
