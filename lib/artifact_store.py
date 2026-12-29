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
   - Enforces strict public-repo sanitization across every published field
     (`name`, `body`, `link_url`, and attachment `alt_text`), including
     percent/JSON-escape decoding, credential/header/userinfo blocking,
     Tailscale domain & CGNAT blocking, and host path blocking.

2. **Smart app-boot eligibility policy (`decide_app_boot`):**
   - Backend/non-UI tickets skip live app boot across `plan`, `build`, `fix`,
     and `review` (unless `explicit_live_inspection=True` for `plan`).
   - Cloud `plan` boots the live app on UI tickets to capture clarifying
     visuals *unless* complete pre-approved design assets are already supplied
     and resolved without gaps.
   - Cloud `build` and `fix` require live app self-verification on UI tickets,
     with an explicit degraded-environment contract (report env failure instead
     of faking a pass).
"""

from __future__ import annotations

import hashlib
import ipaddress
import json
import os
import re
import stat
import subprocess
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, Protocol, get_args
from urllib.parse import unquote

from lib.feeder_gates import matches_at_or_under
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
VIDEO_SUFFIXES: frozenset[str] = frozenset({".webm", ".mp4"})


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
    "bad-visibility",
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
ARTIFACT_VISIBILITIES: tuple[ArtifactVisibility, ...] = get_args(ArtifactVisibility)
BOOT_ROLES: tuple[BootRole, ...] = get_args(BootRole)
MAX_ARTIFACT_BODY_BYTES = 512 * 1024
MAX_NAME_LENGTH = 128
MAX_ATTACHMENTS = 16
GH_TIMEOUT_SECONDS = 60.0
_DECODE_ROUNDS = 6

_REPO_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*/[A-Za-z0-9][A-Za-z0-9._-]*$")
_GITHUB_NUMBER_RE = re.compile(r"^[1-9][0-9]{0,9}$")
_LINEAR_KEY_RE = re.compile(r"^[A-Z][A-Z0-9]{0,9}-[1-9][0-9]{0,9}$")
_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 ._:/-]{0,127}$")
_PR_IDENT_RE = re.compile(r"[^A-Za-z0-9._-]+")
_HTTPS_URL_RE = re.compile(r"^https://[^\s\x00-\x1f\x7f]+$")

_JSON_ESCAPE_RE = re.compile(r"\\(?:u00([0-7][0-9A-Fa-f])|([/\"']))")
_PRESIGNED_PARAM_RE = re.compile(
    r"(?:"
    r"[?&#](?:X-Amz-Signature|X-Amz-Credential|X-Amz-Security-Token|"
    r"X-Goog-Signature|X-Goog-Credential|AWSAccessKeyId|sig|signature|access_token|token)="
    r"|\b(?:X-Amz-Signature|X-Amz-Credential|X-Amz-Security-Token|"
    r"X-Goog-Signature|X-Goog-Credential|AWSAccessKeyId)[\"']?\s*[:=]\s*[\"']?[^\s\"'`]+"
    r"|\bpolicy[\"']?\s*[:=]\s*[\"']?eyJ[A-Za-z0-9+/_-]{32,}=*"
    r")",
    re.IGNORECASE,
)
_EXTRA_SECRET_RE = re.compile(
    r"(?:"
    r"\b(?:(?:Proxy-)?Authorization|Cookie|Set-Cookie|X-Api-Key)[\"']?\s*[:=]\s*[^\r\n]+"
    r"|\bFACTORY_WEBHOOK_[A-Z0-9_]*\b"
    r"|\blin_oauth_[A-Za-z0-9_]{16,}"
    r"|\bglpat-[A-Za-z0-9_-]{16,}"
    r"|[A-Za-z][A-Za-z0-9+.-]*://[^\s/'\"<>:@]+:[^\s/'\"<>@]+@[^\s'\"<>]+"
    r")",
    re.IGNORECASE,
)
_AUTH_SCHEME_RE = re.compile(r"\b(Bearer|Basic)\s+([A-Za-z0-9._~+/=-]{6,})", re.IGNORECASE)
_KEY_BLOCK_RE = re.compile(r"-----\s*BEGIN [A-Z0-9 ]{1,60}-----")
_TAILNET_HOST_RE = re.compile(r"(?i)(?:^|[^A-Za-z0-9.-])[A-Za-z0-9-]{1,63}(?:\.[A-Za-z0-9-]{1,63})*\.ts\.net\b")
_IPV4_RE = re.compile(r"(?<![0-9.])(\d{1,3}(?:\.\d{1,3}){3})(?![0-9.])")
_TAILSCALE_CGNAT = ipaddress.ip_network("100.64.0.0/10")
_PRIVATE_HOST_PATH_RE = re.compile(
    r"(?<![A-Za-z0-9_.-])(?:"
    r"/home/(?:claude-bot|codex-bot|cursor-bot|gemini-bot|grok|box|dash|factory)(?:/|\b)"
    r"|/home/[A-Za-z0-9._-]+/(?:\.[A-Za-z0-9._-]+|[A-Za-z0-9._-]+/[A-Za-z0-9._-]+)"
    r"|/(?:srv|etc|var/lib|run)/factory(?:-dashboard)?(?:/|\b)"
    r"|/root/(?:[^\s'\"]+)"
    r"|~/\.(?:config|local/state)/factory(?:/|\b)"
    r"|/Users/[A-Za-z0-9._-]+/[^\s'\"]+"
    r"|/mnt/[a-z]/Users/[^\s'\"]+"
    r"|[A-Za-z]:\\Users\\[^\s'\"]+"
    r")",
)
_BAD_ALT_CHARS_RE = re.compile(r"[#\[\]()\x00-\x1f\x7f]")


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


def _decode_for_scan(text: str) -> tuple[str, bool]:
    current = text
    for _ in range(_DECODE_ROUNDS):
        step = _JSON_ESCAPE_RE.sub(
            lambda m: chr(int(m.group(1), 16)) if m.group(1) else m.group(2),
            current,
        )
        step = unquote(step)
        if step == current:
            return current, True
        current = step
    return current, False


def _has_tailscale_cgnat(text: str) -> bool:
    for match in _IPV4_RE.finditer(text):
        try:
            addr = ipaddress.IPv4Address(match.group(1))
        except ValueError:
            continue
        if addr in _TAILSCALE_CGNAT:
            return True
    return False


def _has_auth_scheme_token(text: str) -> bool:
    for match in _AUTH_SCHEME_RE.finditer(text):
        scheme, value = match.group(1).lower(), match.group(2)
        token_like = any(ch.isdigit() or ch in "=+/_" for ch in value) or len(value) >= 16
        if scheme == "bearer" and (token_like or match.group(1) == "Bearer" and value.lower() not in ("token", "tokens", "auth", "header")):
            return True
        if scheme == "basic" and token_like:
            return True
    return False


def _scan_text(text: str, *, field_name: str, visibility: ArtifactVisibility) -> None:
    decoded, settled = _decode_for_scan(text)
    if not settled:
        raise ArtifactRefused("secret-detected", f"over-encoded content in {field_name}")
    variants = (text,) if decoded == text else (text, decoded)
    for variant in variants:
        encoded = variant.encode("utf-8", errors="replace")
        if _KEY_BLOCK_RE.search(variant):
            raise ArtifactRefused("secret-detected", f"private key block detected in {field_name}")
        for pattern_name, pattern in SECRET_PATTERNS:
            if pattern.search(encoded):
                raise ArtifactRefused("secret-detected", f"secret pattern {pattern_name} matched in {field_name}")
        if _EXTRA_SECRET_RE.search(variant) or _has_auth_scheme_token(variant):
            raise ArtifactRefused("secret-detected", f"credential or webhook secret detected in {field_name}")
        if _PRESIGNED_PARAM_RE.search(variant):
            raise ArtifactRefused("presigned-url-detected", f"presigned query parameter in {field_name}")
        if visibility == "public":
            if _TAILNET_HOST_RE.search(variant) or _has_tailscale_cgnat(variant):
                raise ArtifactRefused("private-tailnet-url-detected", f"tailnet address in {field_name}")
            if _PRIVATE_HOST_PATH_RE.search(variant):
                raise ArtifactRefused("private-host-path-detected", f"host path in {field_name}")


def scan_public_text(text: str, *, field_name: str = "text") -> None:
    if type(text) is not str:
        raise ArtifactRefused("secret-detected", f"non-text content in {field_name}")
    _scan_text(text, field_name=field_name, visibility="public")


def _has_symlink_component(path: Path, *, root: Path | None = None) -> bool:
    # Always refuse a symlink leaf; only walk intermediate components below an explicit root
    # (or across relative path segments) so OS mount symlinks like macOS /var -> /private/var work.
    if path.is_symlink():
        return True
    if root is not None:
        resolved_root = root.resolve()
        try:
            rel = path.relative_to(root)
        except ValueError:
            try:
                rel = path.resolve().relative_to(resolved_root)
            except ValueError:
                return True
        current = root
        for part in rel.parts:
            current = current / part
            if current.is_symlink():
                return True
        return not path.resolve().is_relative_to(resolved_root)
    if not path.is_absolute():
        current = Path()
        for part in path.parts:
            current = current / part
            if current.is_symlink():
                return True
    return False


def _validate_attachment(
    item: MediaAttachment,
    *,
    visibility: ArtifactVisibility,
    attachment_root: Path | None = None,
) -> tuple[Path, str, str, int, str]:
    if not isinstance(item, MediaAttachment) or not isinstance(item.path, Path):
        raise ArtifactRefused("bad-attachment", "attachment path must be a Path")
    raw_path = str(item.path)
    if (
        not raw_path
        or "\x00" in raw_path
        or "\r" in raw_path
        or "\n" in raw_path
        or "#" in raw_path
        or raw_path.startswith("-")
        or ".." in item.path.parts
    ):
        raise ArtifactRefused("bad-attachment", "attachment path contains forbidden characters or traversal")

    suffix = item.path.suffix.lower()
    expected_ct = CONTENT_TYPES.get(suffix)
    if expected_ct is None:
        raise ArtifactRefused("bad-attachment", f"unsupported media type: {suffix or 'none'}")
    if item.content_type is not None and item.content_type != expected_ct:
        raise ArtifactRefused("bad-attachment", f"content_type {item.content_type!r} does not match {expected_ct!r}")

    if type(item.alt_text) is not str:
        raise ArtifactRefused("bad-attachment", "alt_text must be a string")
    alt = " ".join(item.alt_text.split()).strip()
    if not alt or _BAD_ALT_CHARS_RE.search(alt):
        raise ArtifactRefused("bad-attachment", "alt text must be non-empty without '#', brackets, parens or controls")
    _scan_text(alt, field_name="attachment.alt_text", visibility=visibility)

    try:
        if _has_symlink_component(item.path, root=attachment_root):
            raise ArtifactRefused("bad-attachment", f"symlink or out-of-root path refused: {item.path.name}")
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(item.path, flags)
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode):
                raise ArtifactRefused("bad-attachment", f"not a regular file: {item.path.name}")
            size = st.st_size
            if size <= 0 or size > UPLOAD_CAP_BYTES:
                raise ArtifactRefused("bad-attachment", f"attachment size out of bounds: {size}")
            hasher = hashlib.sha256()
            with os.fdopen(fd, "rb") as handle:
                fd = -1
                while chunk := handle.read(65536):
                    hasher.update(chunk)
        finally:
            if fd >= 0:
                os.close(fd)
    except ArtifactRefused:
        raise
    except (OSError, ValueError):
        raise ArtifactRefused("bad-attachment", f"unreadable attachment: {item.path.name}") from None

    return item.path, alt, expected_ct, size, hasher.hexdigest()


def validate_and_check_safety(
    draft: ArtifactDraft,
    *,
    attachment_root: Path | None = None,
) -> tuple[str, tuple[tuple[Path, str, str, int, str], ...]]:
    """Validate structure and fail closed on secret/private-host leaks before publish."""
    if type(draft.repo) is not str or not _REPO_RE.fullmatch(draft.repo) or ".." in draft.repo:
        raise ArtifactRefused("bad-repo", "repo must be owner/name")
    if type(draft.scope) is not str or draft.scope not in ARTIFACT_SCOPES:
        raise ArtifactRefused("bad-target", f"unknown scope {draft.scope!r}")
    if type(draft.artifact_type) is not str or draft.artifact_type not in ARTIFACT_TYPES:
        raise ArtifactRefused("bad-type", f"unknown artifact type {draft.artifact_type!r}")
    if type(draft.visibility) is not str or draft.visibility not in ARTIFACT_VISIBILITIES:
        raise ArtifactRefused("bad-visibility", f"unknown visibility {draft.visibility!r}")
    if type(draft.target_id) is not str or not draft.target_id.strip():
        raise ArtifactRefused("bad-target", "target_id must be a non-empty string")
    if type(draft.name) is not str or not _NAME_RE.fullmatch(draft.name) or ".." in draft.name:
        raise ArtifactRefused("bad-name", "invalid artifact name")
    if len(draft.attachments) > MAX_ATTACHMENTS:
        raise ArtifactRefused("bad-attachment", f"at most {MAX_ATTACHMENTS} attachments allowed")
    if draft.artifact_type == "link" and draft.attachments:
        raise ArtifactRefused("bad-attachment", "link artifacts cannot carry media attachments")

    if draft.scope == "pull_request":
        if not _GITHUB_NUMBER_RE.fullmatch(draft.target_id):
            raise ArtifactRefused("bad-target", "pull_request target_id must be a positive PR number")
        if draft.commit_oid is None:
            raise ArtifactRefused("missing-commit-oid", "pull_request artifacts must pin commit_oid")
        if type(draft.commit_oid) is not str or not _SHA_RE.fullmatch(draft.commit_oid):
            raise ArtifactRefused("bad-commit-oid", "commit_oid must be a 40-char lowercase hex SHA")
    elif draft.commit_oid is not None:
        if type(draft.commit_oid) is not str or not _SHA_RE.fullmatch(draft.commit_oid):
            raise ArtifactRefused("bad-commit-oid", "commit_oid must be a 40-char lowercase hex SHA")

    if draft.artifact_type == "link":
        if type(draft.link_url) is not str or not _HTTPS_URL_RE.fullmatch(draft.link_url):
            raise ArtifactRefused("empty-body", "link artifact requires a clean https:// link_url")
        body = draft.link_url
    else:
        body = draft.body
        if type(body) is not str or not body.strip():
            raise ArtifactRefused("empty-body", "artifact body must be non-empty")

    encoded = body.encode("utf-8")
    if len(encoded) > MAX_ARTIFACT_BODY_BYTES:
        raise ArtifactRefused("body-too-large", f"artifact exceeds {MAX_ARTIFACT_BODY_BYTES} bytes")

    _scan_text(draft.name, field_name="name", visibility=draft.visibility)
    _scan_text(body, field_name="body", visibility=draft.visibility)
    validated_attachments = tuple(
        _validate_attachment(attachment, visibility=draft.visibility, attachment_root=attachment_root)
        for attachment in draft.attachments
    )
    return body, validated_attachments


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
        body, attachments = validate_and_check_safety(draft)
        if not _GITHUB_NUMBER_RE.fullmatch(draft.target_id):
            raise ArtifactRefused("bad-target", "GitHub target_id must be a positive issue/PR number")
        digest = hashlib.sha256(body.encode("utf-8")).hexdigest()

        if draft.scope == "issue":
            return self._publish_issue_artifact(draft, body, digest, attachments)
        return self._publish_pr_artifact(draft, body, digest, attachments)

    def _publish_issue_artifact(
        self,
        draft: ArtifactDraft,
        body: str,
        digest: str,
        attachments: tuple[tuple[Path, str, str, int, str], ...],
    ) -> PublishedArtifact:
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
            for path, alt, _, _, _ in attachments:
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
            attached_count=len(attachments),
            sanitized=draft.visibility == "public",
        )

    def _publish_pr_artifact(
        self,
        draft: ArtifactDraft,
        body: str,
        digest: str,
        attachments: tuple[tuple[Path, str, str, int, str], ...],
    ) -> PublishedArtifact:
        if attachments:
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
        if (
            type(repo) is not str
            or not _REPO_RE.fullmatch(repo)
            or ".." in repo
            or type(target_id) is not str
            or not _GITHUB_NUMBER_RE.fullmatch(target_id)
            or type(scope) is not str
            or scope not in ARTIFACT_SCOPES
        ):
            raise ArtifactRefused("bad-target", "invalid GitHub repo, scope, or issue/PR number")
        resource = "issues" if scope == "issue" else "pulls"
        argv = ["gh", "api", f"repos/{repo}/{resource}/{target_id}/artifacts"]
        proc = self._run_gh(argv, None, self._timeout)
        if proc.returncode != 0:
            raise ArtifactRefused("publish-failed", f"gh api list artifacts exited {proc.returncode}")
        try:
            parsed = json.loads(proc.stdout.decode("utf-8") or "[]")
        except (UnicodeDecodeError, ValueError):
            raise ArtifactRefused("publish-failed", "gh api list artifacts returned malformed JSON") from None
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
        body, attachments = validate_and_check_safety(draft)
        if draft.scope == "pull_request":
            return self._github.publish(draft)
        if not _LINEAR_KEY_RE.fullmatch(draft.target_id):
            raise ArtifactRefused("bad-target", "Linear issue target_id must be a key like AUT-123")

        body_digest = hashlib.sha256(body.encode("utf-8")).hexdigest()
        name_hash = hashlib.sha256(draft.name.encode("utf-8")).hexdigest()[:16]
        composite_payload = json.dumps(
            {
                "name": draft.name,
                "type": draft.artifact_type,
                "body_sha256": body_digest,
                "attachments": [[path.name, alt, file_sha] for path, alt, _, _, file_sha in attachments],
            },
            sort_keys=True,
            separators=(",", ":"),
        )
        composite_digest = hashlib.sha256(composite_payload.encode("utf-8")).hexdigest()
        # Hash-only HTML comment marker prevents `--` in artifact names from breaking comment syntax.
        marker = f"<!-- factory-artifact id={name_hash} digest={composite_digest[:16]} -->"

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
                body_sha256=body_digest,
                attached_count=len(attachments),
                sanitized=draft.visibility == "public",
            )

        uploaded: list[tuple[Path, str, str]] = []
        for path, alt, content_type, size, _ in attachments:
            asset_url = self._linear.upload(path, path.name, content_type, size)
            uploaded.append((path, alt, asset_url))

        sections = [marker, f"### Artifact: {draft.name} ({draft.artifact_type})", body.strip()]
        if uploaded:
            images = [f"![{alt}]({url})" for path, alt, url in uploaded if path.suffix.lower() not in VIDEO_SUFFIXES]
            videos = [f"- [{alt}]({url})" for path, alt, url in uploaded if path.suffix.lower() in VIDEO_SUFFIXES]
            media_blocks: list[str] = []
            if images:
                media_blocks.append("\n\n".join(images))
            if videos:
                media_blocks.append("Videos:\n" + "\n".join(videos))
            sections.append("#### Attached visuals\n\n" + "\n\n".join(media_blocks))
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
            body_sha256=body_digest,
            attached_count=len(uploaded),
            sanitized=draft.visibility == "public",
        )

    def list_artifacts(self, repo: str, target_id: str, scope: ArtifactScope) -> list[dict[str, object]]:
        if type(scope) is not str or scope not in ARTIFACT_SCOPES:
            raise ArtifactRefused("bad-target", f"unknown scope {scope!r}")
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
    if type(tracker) is not str:
        raise ArtifactRefused("unsupported-tracker", "tracker name must be a string")
    key = tracker.strip().lower()
    if not key or not re.fullmatch(r"[a-z0-9_-]{1,32}", key):
        raise ArtifactRefused("unsupported-tracker", f"invalid tracker name {tracker!r}")
    _PUBLISHERS[key] = factory


def select_publisher(tracker: str, **kwargs: object) -> ArtifactPublisher:
    if type(tracker) is not str:
        raise ArtifactRefused("unsupported-tracker", "tracker name must be a string")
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
            item = line[2:].strip()
            if item:
                refs.append(item)
    return tuple(refs)


def decide_app_boot(data: AppBootInput) -> AppBootDecision:
    """Decide whether a cloud role should boot the live app for visual inspection/proof.

    - Non-UI tickets skip live app boot across every role so backend work stays fast
      (unless `explicit_live_inspection=True` on `plan`).
    - Cloud `plan` boots the live app on UI tickets unless complete pre-approved visual
      assets are already attached without unresolved gaps (and live inspection was not
      explicitly requested).
    - Cloud `build` and `fix` require live UI self-verification with an explicit
      degraded-environment reporting contract (never faking a pass).
    - Cloud `review` (unified verifier) boots the live app only on UI PRs.
    """
    if data.role not in BOOT_ROLES:
        raise ValueError(f"unsupported app-boot role {data.role!r}")

    parsed_refs = _brief_design_refs(data.brief_body) if data.brief_body else ()
    explicit_refs = tuple(ref.strip() for ref in data.design_refs if isinstance(ref, str) and ref.strip())
    all_refs = tuple(dict.fromkeys((*explicit_refs, *parsed_refs)))
    has_preapproved_assets = bool(all_refs) and data.unresolved_design_gaps == 0
    ui_surface = (
        data.has_qa_criteria
        or data.has_visual_criteria
        or bool(all_refs)
        or (
            bool(data.touched_paths)
            and bool(data.qa_paths)
            and any(matches_at_or_under(data.qa_paths, p) for p in data.touched_paths)
        )
    )

    if data.role == "plan" and data.explicit_live_inspection:
        if not data.has_app_env:
            return AppBootDecision(
                role="plan",
                requirement="skip",
                reason="repo-has-no-app-env",
                ui_surface=ui_surface,
                has_preapproved_assets=has_preapproved_assets,
            )
        return AppBootDecision(
            role="plan",
            requirement="required",
            reason="ui-clarification-needed",
            ui_surface=ui_surface,
            has_preapproved_assets=has_preapproved_assets,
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
        if has_preapproved_assets:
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
            has_preapproved_assets=False,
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
