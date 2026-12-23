"""Tracker-pluggable context & evidence artifacts and smart app-boot policy.

Implements two Wave 1 foundations for the Cloud-First Dev Workflow initiative:

1. **Tracker-pluggable ArtifactPublisher (`GitHubArtifactsPublisher`,
   `LinearArtifactsPublisher`, and extensible registry):**
   - For GitHub-tracked repos (`maxharris1/factory`, `maxharris1/Cleffy`),
     publishes sanitized, fixture-only issue plans/visual context via GitHub
     Issue Artifacts (`gh issue artifact create`) and commit-linked builder
     self-verification / verifier packets via GitHub PR Artifacts
     (`PUT /repos/{owner}/{repo}/pulls/{pr}/artifacts/{name}`).
   - For Linear-tracked repos (`aut0-code/aut0`), publishes issue-level plans
     and visuals to Linear via `lib/linear_upload.py` (never mirroring GitHub
     issues) while publishing commit-linked PR packets to GitHub PR Artifacts.
   - Enforces public-repo sanitization so credentials, presigned URLs, tailnet
     hosts, and private host filesystem paths never leak onto public repos.

2. **Smart app-boot eligibility policy (`decide_app_boot`):**
   - Backend/non-UI tickets skip live app boot across `plan`, `build`, `fix`,
     and `review`.
   - Cloud `plan` boots the live app on UI tickets to capture clarifying
     visuals *unless* complete pre-approved design assets are already supplied
     and resolved without gaps.
   - Cloud `build` and `fix` require live app self-verification on UI tickets,
     with an explicit degraded-environment contract (report env failure instead
     of faking a pass).
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, Protocol, get_args

from lib.feeder_gates import path_matches
from lib.markdown_fences import non_fenced_lines
from lib.secret_scan import PATTERNS as SECRET_PATTERNS

GH_TOKEN_VARIABLES: tuple[str, ...] = (
    "GH_TOKEN",
    "GITHUB_TOKEN",
    "GH_ENTERPRISE_TOKEN",
    "GITHUB_ENTERPRISE_TOKEN",
)
UPLOAD_CAP_BYTES = 100 * 2**20
CONTENT_TYPES: Mapping[str, str] = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".webm": "video/webm",
    ".mp4": "video/mp4",
}


class LinearClient(Protocol):
    """Structural subset of `lib.linear_upload.LinearClient` for decoupled imports."""

    def issue_id(self, identifier: str) -> str: ...
    def find_comment(self, issue_id: str, marker: str) -> str | None: ...
    def upload(self, path: Path, filename: str, content_type: str, size: int) -> str: ...
    def comment(self, issue_id: str, body: str) -> str: ...

ArtifactScope = Literal["issue", "pull_request"]
ArtifactType = Literal["plan", "generic", "embedded_html", "link"]
ArtifactVisibility = Literal["public", "private"]
BootRole = Literal["plan", "build", "fix", "review"]
BootRequirement = Literal["required", "skip"]
BootReason = Literal[
    "non-ui-ticket",
    "repo-has-no-app-env",
    "preapproved-assets-present",
    "ui-clarification-needed",
    "ui-self-verification-required",
    "ui-independent-verification-required",
]
RefusalReason = Literal[
    "bad-repo",
    "bad-target",
    "bad-name",
    "bad-type",
    "missing-commit-oid",
    "bad-commit-oid",
    "empty-body",
    "body-too-large",
    "secret-detected",
    "presigned-url-detected",
    "private-host-path-detected",
    "private-tailnet-url-detected",
    "bad-attachment",
    "unsupported-tracker",
    "publish-failed",
]

ARTIFACT_SCOPES: tuple[ArtifactScope, ...] = get_args(ArtifactScope)
ARTIFACT_TYPES: tuple[ArtifactType, ...] = get_args(ArtifactType)
MAX_ARTIFACT_BODY_BYTES = 512 * 1024
MAX_NAME_LENGTH = 128
MAX_ATTACHMENTS = 16
GH_TIMEOUT_SECONDS = 60.0

_REPO_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*/[A-Za-z0-9][A-Za-z0-9._-]*$")
_GITHUB_NUMBER_RE = re.compile(r"^[1-9][0-9]{0,9}$")
_LINEAR_KEY_RE = re.compile(r"^[A-Z][A-Z0-9]{0,9}-[1-9][0-9]{0,9}$")
_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 ._:/-]{0,127}$")
_PR_IDENT_RE = re.compile(r"[^A-Za-z0-9._-]+")
_HTTPS_URL_RE = re.compile(r"^https://\S+$")

_PRESIGNED_PARAM_RE = re.compile(
    r"[?&#](?:X-Amz-Signature|X-Amz-Credential|X-Amz-Security-Token|"
    r"X-Goog-Signature|X-Goog-Credential|sig|signature|access_token|token)=",
    re.IGNORECASE,
)
_TAILNET_URL_RE = re.compile(r"https?://[^\s'\"<>]*\.ts\.net(?::\d+)?(?:/|\b)", re.IGNORECASE)
_PRIVATE_HOST_PATH_RE = re.compile(
    r"(?<![A-Za-z0-9_.-])(?:/home/[A-Za-z0-9._-]+|/srv/factory|/etc/factory(?:-dashboard)?|"
    r"~/\.config/factory|~/\.local/state/factory|/Users/[A-Za-z0-9._-]+/\.config/factory)",
)
_KEY_BLOCK_RE = re.compile(r"-----\s*BEGIN [A-Z0-9 ]{1,60}-----")


class ArtifactRefused(ValueError):
    """Raised when an artifact draft violates validation or public-repo safety."""

    def __init__(self, reason: RefusalReason, detail: str = "") -> None:
        super().__init__(f"{reason}: {detail}" if detail else reason)
        self.reason = reason
        self.detail = detail


@dataclass(frozen=True)
class MediaAttachment:
    path: Path
    alt_text: str
    content_type: str | None = None


@dataclass(frozen=True)
class ArtifactDraft:
    repo: str
    target_id: str
    scope: ArtifactScope
    name: str
    body: str
    artifact_type: ArtifactType = "generic"
    commit_oid: str | None = None
    attachments: tuple[MediaAttachment, ...] = ()
    visibility: ArtifactVisibility = "public"
    link_url: str | None = None


@dataclass(frozen=True)
class PublishedArtifact:
    platform: str
    scope: ArtifactScope
    repo: str
    target_id: str
    name: str
    artifact_type: ArtifactType
    commit_oid: str | None
    url: str | None
    body_sha256: str
    attached_count: int
    sanitized: bool

    def compact_link_line(self) -> str:
        commit_part = f" at `{self.commit_oid[:12]}`" if self.commit_oid else ""
        media_part = f", {self.attached_count} media" if self.attached_count else ""
        digest = f"`sha256:{self.body_sha256[:12]}`"
        label = f"[{self.name}]({self.url})" if self.url else f"`{self.name}`"
        return f"- {label} ({self.platform} {self.scope} {self.artifact_type}{commit_part}{media_part}, {digest})"


class ArtifactPublisher(Protocol):
    platform: str

    def publish(self, draft: ArtifactDraft) -> PublishedArtifact: ...

    def list_artifacts(self, repo: str, target_id: str, scope: ArtifactScope) -> list[dict[str, object]]: ...


GhRunner = Callable[[Sequence[str], bytes | None, float], subprocess.CompletedProcess[bytes]]


def _default_gh_runner(argv: Sequence[str], stdin: bytes | None, timeout: float) -> subprocess.CompletedProcess[bytes]:
    env = {k: v for k, v in os.environ.items() if k not in GH_TOKEN_VARIABLES}
    return subprocess.run(
        list(argv),
        input=stdin,
        capture_output=True,
        timeout=timeout,
        env=env,
        check=False,
    )


def _pr_identifier(name: str) -> str:
    slug = _PR_IDENT_RE.sub("-", name.strip().lower()).strip("-.")
    if not slug:
        raise ArtifactRefused("bad-name", "artifact identifier is empty after normalization")
    return slug[:64]


def _validate_attachment(item: MediaAttachment) -> tuple[Path, str, str, int]:
    if not isinstance(item.path, Path):
        raise ArtifactRefused("bad-attachment", "attachment path must be a Path")
    if item.path.is_symlink() or not item.path.is_file():
        raise ArtifactRefused("bad-attachment", f"attachment missing or symlink: {item.path.name}")
    suffix = item.path.suffix.lower()
    content_type = item.content_type or CONTENT_TYPES.get(suffix)
    if content_type is None:
        raise ArtifactRefused("bad-attachment", f"unsupported media type: {suffix or 'none'}")
    size = item.path.stat().st_size
    if size <= 0 or size > UPLOAD_CAP_BYTES:
        raise ArtifactRefused("bad-attachment", f"attachment size out of bounds: {size}")
    alt = " ".join(item.alt_text.split()).strip()
    if not alt or "#" in alt or "\x00" in alt:
        raise ArtifactRefused("bad-attachment", "alt text must be non-empty without '#' or NUL")
    return item.path, alt, content_type, size


def validate_and_check_safety(draft: ArtifactDraft) -> str:
    """Validate structure and fail closed on secret/private-host leaks before publish."""
    if type(draft.repo) is not str or not _REPO_RE.fullmatch(draft.repo) or ".." in draft.repo:
        raise ArtifactRefused("bad-repo", "repo must be owner/name")
    if draft.scope not in ARTIFACT_SCOPES:
        raise ArtifactRefused("bad-target", f"unknown scope {draft.scope!r}")
    if draft.artifact_type not in ARTIFACT_TYPES:
        raise ArtifactRefused("bad-type", f"unknown artifact type {draft.artifact_type!r}")
    if type(draft.name) is not str or not _NAME_RE.fullmatch(draft.name) or ".." in draft.name:
        raise ArtifactRefused("bad-name", "invalid artifact name")
    if len(draft.attachments) > MAX_ATTACHMENTS:
        raise ArtifactRefused("bad-attachment", f"at most {MAX_ATTACHMENTS} attachments allowed")

    if draft.scope == "pull_request":
        if not _GITHUB_NUMBER_RE.fullmatch(draft.target_id):
            raise ArtifactRefused("bad-target", "pull_request target_id must be a positive PR number")
        if draft.commit_oid is None:
            raise ArtifactRefused("missing-commit-oid", "pull_request artifacts must pin commit_oid")
        if not _SHA_RE.fullmatch(draft.commit_oid):
            raise ArtifactRefused("bad-commit-oid", "commit_oid must be a 40-char lowercase hex SHA")
    elif draft.commit_oid is not None and not _SHA_RE.fullmatch(draft.commit_oid):
        raise ArtifactRefused("bad-commit-oid", "commit_oid must be a 40-char lowercase hex SHA")

    if draft.artifact_type == "link":
        if not draft.link_url or not _HTTPS_URL_RE.fullmatch(draft.link_url):
            raise ArtifactRefused("empty-body", "link artifact requires an https:// link_url")
        body = draft.link_url
    else:
        body = draft.body
        if type(body) is not str or not body.strip():
            raise ArtifactRefused("empty-body", "artifact body must be non-empty")

    encoded = body.encode("utf-8")
    if len(encoded) > MAX_ARTIFACT_BODY_BYTES:
        raise ArtifactRefused("body-too-large", f"artifact exceeds {MAX_ARTIFACT_BODY_BYTES} bytes")

    if _KEY_BLOCK_RE.search(body):
        raise ArtifactRefused("secret-detected", "private key block detected")
    for pattern_name, pattern in SECRET_PATTERNS:
        if pattern.search(encoded):
            raise ArtifactRefused("secret-detected", f"secret pattern matched: {pattern_name}")
    if _PRESIGNED_PARAM_RE.search(body):
        raise ArtifactRefused("presigned-url-detected", "presigned or credentialed query parameter detected")

    if draft.visibility == "public":
        if _TAILNET_URL_RE.search(body):
            raise ArtifactRefused("private-tailnet-url-detected", "tailnet URL not allowed in public artifact")
        if _PRIVATE_HOST_PATH_RE.search(body):
            raise ArtifactRefused("private-host-path-detected", "host path not allowed in public artifact")

    for attachment in draft.attachments:
        _validate_attachment(attachment)
    return body


class GitHubArtifactsPublisher:
    """Publishes GitHub Issue Artifacts (`gh issue artifact`) and commit-linked PR Artifacts."""

    platform = "github"

    def __init__(
        self,
        *,
        run_gh: GhRunner = _default_gh_runner,
        timeout: float = GH_TIMEOUT_SECONDS,
    ) -> None:
        self._run_gh = run_gh
        self._timeout = timeout

    def publish(self, draft: ArtifactDraft) -> PublishedArtifact:
        body = validate_and_check_safety(draft)
        if not _GITHUB_NUMBER_RE.fullmatch(draft.target_id):
            raise ArtifactRefused("bad-target", "GitHub target_id must be a positive issue/PR number")
        digest = hashlib.sha256(body.encode("utf-8")).hexdigest()

        if draft.scope == "issue":
            return self._publish_issue_artifact(draft, body, digest)
        return self._publish_pr_artifact(draft, body, digest)

    def _publish_issue_artifact(self, draft: ArtifactDraft, body: str, digest: str) -> PublishedArtifact:
        if draft.artifact_type == "link":
            assert draft.link_url is not None
            argv = [
                "gh", "issue", "artifact", "create", draft.target_id,
                "--repo", draft.repo,
                draft.link_url,
                "--name", draft.name,
            ]
            stdin = None
        else:
            argv = [
                "gh", "issue", "artifact", "create", draft.target_id,
                "--repo", draft.repo,
                "--name", draft.name,
                "--type", draft.artifact_type,
                "--body-file", "-",
            ]
            for item in draft.attachments:
                path, alt, _, _ = _validate_attachment(item)
                argv.extend(["--attach", f"{path}#{alt}"])
            stdin = body.encode("utf-8")

        proc = self._run_gh(argv, stdin, self._timeout)
        if proc.returncode != 0:
            raise ArtifactRefused("publish-failed", f"gh issue artifact create exited {proc.returncode}")
        url = _extract_url(proc.stdout.decode("utf-8", errors="replace"))
        return PublishedArtifact(
            platform=self.platform,
            scope="issue",
            repo=draft.repo,
            target_id=draft.target_id,
            name=draft.name,
            artifact_type=draft.artifact_type,
            commit_oid=draft.commit_oid,
            url=url,
            body_sha256=digest,
            attached_count=len(draft.attachments),
            sanitized=draft.visibility == "public",
        )

    def _publish_pr_artifact(self, draft: ArtifactDraft, body: str, digest: str) -> PublishedArtifact:
        if draft.attachments:
            raise ArtifactRefused(
                "bad-attachment",
                "PR REST artifacts embed media via markdown/HTML links rather than --attach",
            )
        ident = _pr_identifier(draft.name)
        pr_type = "embedded_html" if draft.artifact_type == "embedded_html" else "generic"
        payload: dict[str, object] = {
            "type": pr_type,
            "body": body,
            "commit_oid": draft.commit_oid,
        }
        argv = [
            "gh", "api", "-X", "PUT",
            f"repos/{draft.repo}/pulls/{draft.target_id}/artifacts/{ident}",
            "--input", "-",
        ]
        proc = self._run_gh(argv, json.dumps(payload).encode("utf-8"), self._timeout)
        if proc.returncode != 0:
            raise ArtifactRefused("publish-failed", f"gh api PUT PR artifact exited {proc.returncode}")
        raw = proc.stdout.decode("utf-8", errors="replace").strip()
        url = _url_from_json(raw) or _extract_url(raw)
        return PublishedArtifact(
            platform=self.platform,
            scope="pull_request",
            repo=draft.repo,
            target_id=draft.target_id,
            name=draft.name,
            artifact_type=pr_type,
            commit_oid=draft.commit_oid,
            url=url,
            body_sha256=digest,
            attached_count=0,
            sanitized=draft.visibility == "public",
        )

    def list_artifacts(self, repo: str, target_id: str, scope: ArtifactScope) -> list[dict[str, object]]:
        if not _REPO_RE.fullmatch(repo) or not _GITHUB_NUMBER_RE.fullmatch(target_id):
            raise ArtifactRefused("bad-target", "invalid GitHub repo or issue/PR number")
        resource = "issues" if scope == "issue" else "pulls"
        argv = ["gh", "api", f"repos/{repo}/{resource}/{target_id}/artifacts"]
        proc = self._run_gh(argv, None, self._timeout)
        if proc.returncode != 0:
            raise ArtifactRefused("publish-failed", f"gh api list artifacts exited {proc.returncode}")
        parsed = json.loads(proc.stdout.decode("utf-8") or "[]")
        return [entry for entry in parsed if isinstance(entry, dict)] if isinstance(parsed, list) else []


class LinearArtifactsPublisher:
    """Publishes Linear issue context/media via LinearClient and PR packets via GitHub PR Artifacts."""

    platform = "linear"

    def __init__(
        self,
        linear: LinearClient,
        *,
        github_pr_publisher: GitHubArtifactsPublisher | None = None,
    ) -> None:
        self._linear = linear
        self._github = github_pr_publisher if github_pr_publisher is not None else GitHubArtifactsPublisher()

    def publish(self, draft: ArtifactDraft) -> PublishedArtifact:
        body = validate_and_check_safety(draft)
        if draft.scope == "pull_request":
            return self._github.publish(draft)
        if not _LINEAR_KEY_RE.fullmatch(draft.target_id):
            raise ArtifactRefused("bad-target", "Linear issue target_id must be a key like AUT-123")

        digest = hashlib.sha256(body.encode("utf-8")).hexdigest()
        marker = f"<!-- factory-artifact name={draft.name} sha256={digest[:16]} -->"
        issue_uuid = self._linear.issue_id(draft.target_id)
        existing = self._linear.find_comment(issue_uuid, marker)
        if existing is not None:
            return PublishedArtifact(
                platform=self.platform,
                scope="issue",
                repo=draft.repo,
                target_id=draft.target_id,
                name=draft.name,
                artifact_type=draft.artifact_type,
                commit_oid=draft.commit_oid,
                url=None,
                body_sha256=digest,
                attached_count=len(draft.attachments),
                sanitized=draft.visibility == "public",
            )

        uploaded: list[tuple[str, str]] = []
        for item in draft.attachments:
            path, alt, content_type, size = _validate_attachment(item)
            asset_url = self._linear.upload(path, path.name, content_type, size)
            uploaded.append((alt, asset_url))

        sections = [marker, f"### Artifact: {draft.name} ({draft.artifact_type})", body.strip()]
        if uploaded:
            media_lines = "\n".join(f"![{alt}]({asset_url})" for alt, asset_url in uploaded)
            sections.append(f"#### Attached visuals\n\n{media_lines}")
        self._linear.comment(issue_uuid, "\n\n".join(sections) + "\n")
        return PublishedArtifact(
            platform=self.platform,
            scope="issue",
            repo=draft.repo,
            target_id=draft.target_id,
            name=draft.name,
            artifact_type=draft.artifact_type,
            commit_oid=draft.commit_oid,
            url=None,
            body_sha256=digest,
            attached_count=len(uploaded),
            sanitized=draft.visibility == "public",
        )

    def list_artifacts(self, repo: str, target_id: str, scope: ArtifactScope) -> list[dict[str, object]]:
        if scope == "pull_request":
            return self._github.list_artifacts(repo, target_id, scope)
        return []


PublisherFactory = Callable[..., ArtifactPublisher]
_PUBLISHERS: dict[str, PublisherFactory] = {
    "github": lambda **kw: GitHubArtifactsPublisher(**kw),
    "linear": lambda **kw: LinearArtifactsPublisher(**kw),
}


def register_publisher(tracker: str, factory: PublisherFactory) -> None:
    """Register an additional tracker artifact publisher (e.g. Jira/Shortcut)."""
    key = tracker.strip().lower()
    if not key or not re.fullmatch(r"[a-z0-9_-]{1,32}", key):
        raise ArtifactRefused("unsupported-tracker", f"invalid tracker name {tracker!r}")
    _PUBLISHERS[key] = factory


def select_publisher(tracker: str, **kwargs: object) -> ArtifactPublisher:
    key = tracker.strip().lower()
    factory = _PUBLISHERS.get(key)
    if factory is None:
        raise ArtifactRefused("unsupported-tracker", f"no artifact publisher registered for {tracker!r}")
    return factory(**kwargs)


def format_artifact_links(artifacts: Sequence[PublishedArtifact]) -> str:
    """Render compact Markdown artifact pointers for concise `orch:v1` handoff comments."""
    if not artifacts:
        return ""
    lines = ["## Artifacts", *(item.compact_link_line() for item in artifacts)]
    return "\n".join(lines) + "\n"


def _extract_url(text: str) -> str | None:
    for token in text.split():
        cleaned = token.strip("<>()[].,;\"'")
        if cleaned.startswith("https://"):
            return cleaned
    return None


def _url_from_json(text: str) -> str | None:
    if not text.startswith("{"):
        return None
    try:
        parsed = json.loads(text)
    except ValueError:
        return None
    if isinstance(parsed, Mapping):
        for key in ("html_url", "url"):
            val = parsed.get(key)
            if isinstance(val, str) and val.startswith("https://"):
                return val
    return None


@dataclass(frozen=True)
class AppBootInput:
    role: BootRole
    touched_paths: tuple[str, ...] = ()
    qa_paths: tuple[str, ...] = ()
    has_qa_criteria: bool = False
    has_visual_criteria: bool = False
    has_app_env: bool = True
    brief_body: str | None = None
    design_refs: tuple[str, ...] = ()
    unresolved_design_gaps: int = 0
    explicit_live_inspection: bool = False


@dataclass(frozen=True)
class AppBootDecision:
    role: BootRole
    requirement: BootRequirement
    reason: BootReason
    ui_surface: bool
    has_preapproved_assets: bool
    degrade_contract: Literal["none", "report-env-failure-explicitly"] = "none"


def _brief_design_refs(body: str) -> tuple[str, ...]:
    refs: list[str] = []
    inside = False
    for line in non_fenced_lines(body):
        if line.strip() == "### Ticket":
            break
        if line.startswith("#"):
            inside = line.strip() == "### Design reference"
        elif inside and line.startswith("- "):
            refs.append(line[2:].strip())
    return tuple(refs)


def decide_app_boot(data: AppBootInput) -> AppBootDecision:
    """Decide whether a cloud role should boot the live app for visual inspection/proof.

    - Non-UI tickets skip live app boot across every role so backend work stays fast.
    - Cloud `plan` boots the live app on UI tickets unless complete pre-approved visual
      assets are already attached without unresolved gaps (and live inspection was not
      explicitly requested).
    - Cloud `build` and `fix` require live UI self-verification with an explicit
      degraded-environment reporting contract (never faking a pass).
    - Cloud `review` (unified verifier) boots the live app only on UI PRs.
    """
    parsed_refs = _brief_design_refs(data.brief_body) if data.brief_body else ()
    all_refs = tuple(dict.fromkeys((*data.design_refs, *parsed_refs)))
    has_preapproved_assets = bool(all_refs) and data.unresolved_design_gaps == 0
    ui_surface = (
        data.has_qa_criteria
        or data.has_visual_criteria
        or bool(all_refs)
        or (bool(data.touched_paths) and bool(data.qa_paths) and any(path_matches(data.qa_paths, p) for p in data.touched_paths))
    )

    if not ui_surface:
        return AppBootDecision(
            role=data.role,
            requirement="skip",
            reason="non-ui-ticket",
            ui_surface=False,
            has_preapproved_assets=has_preapproved_assets,
        )

    if not data.has_app_env:
        return AppBootDecision(
            role=data.role,
            requirement="skip",
            reason="repo-has-no-app-env",
            ui_surface=True,
            has_preapproved_assets=has_preapproved_assets,
            degrade_contract="report-env-failure-explicitly" if data.role in ("build", "fix") else "none",
        )

    if data.role == "plan":
        if has_preapproved_assets and not data.explicit_live_inspection:
            return AppBootDecision(
                role="plan",
                requirement="skip",
                reason="preapproved-assets-present",
                ui_surface=True,
                has_preapproved_assets=True,
            )
        return AppBootDecision(
            role="plan",
            requirement="required",
            reason="ui-clarification-needed",
            ui_surface=True,
            has_preapproved_assets=has_preapproved_assets,
        )

    if data.role in ("build", "fix"):
        return AppBootDecision(
            role=data.role,
            requirement="required",
            reason="ui-self-verification-required",
            ui_surface=True,
            has_preapproved_assets=has_preapproved_assets,
            degrade_contract="report-env-failure-explicitly",
        )

    return AppBootDecision(
        role="review",
        requirement="required",
        reason="ui-independent-verification-required",
        ui_surface=True,
        has_preapproved_assets=has_preapproved_assets,
    )
