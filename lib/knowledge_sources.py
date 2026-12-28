from __future__ import annotations

import re
import subprocess
from collections import Counter
from collections.abc import Collection, Iterable, Iterator
from dataclasses import dataclass
from hashlib import sha256
from io import StringIO
from pathlib import Path

from lib import policy_tree
from lib.factory_md import capped, parse_factory_md
from lib.knowledge_claims import ClaimRevision, ClaimScope, InvalidScopeError
from lib.load import split_front_matter
from lib.markdown_items import MARKDOWN
from lib.orch_yml import Project
from lib.project_identity import default_repo_key, normalize_repo
from lib.project_manifest import ProjectManifest
from lib.project_rules import FactoryRead
from lib.remote import plain_branch
from lib.secret_scan import PATTERNS
from lib.self_deploy import own_repo

_MARKDOWN_PATH = re.compile(r"(?:[\w-][\w.-]*/)*[\w-][\w.-]*\.md")


@dataclass(frozen=True)
class GuidanceEntry:
    repo: str
    scope: ClaimScope
    path: str
    line: int
    headings: tuple[str, ...]
    text: str
    revision: ClaimRevision

    @property
    def anchor(self) -> str:
        return f"{self.repo}@{self.revision.git_sha}:{self.path}#L{self.line}"

    @property
    def fingerprint(self) -> tuple:
        return self.repo, self.scope, self.revision.ref, self.path, self.headings, self.revision.content_hash


@dataclass(frozen=True)
class GuidanceIndex:
    entries: tuple[GuidanceEntry, ...]
    findings: tuple[tuple[str, str], ...]

    def invalidated_since(self, previous: GuidanceIndex) -> tuple[str, ...]:
        current = Counter(entry.fingerprint for entry in self.entries)
        invalidated = []
        for entry in previous.entries:
            if current[entry.fingerprint]:
                current[entry.fingerprint] -= 1
            else:
                invalidated.append(entry.anchor)
        return tuple(invalidated)


def _git(checkout: Path, *args: str) -> bytes:
    try:
        result = subprocess.run(
            [
                "git", "-C", str(checkout), "-c", "protocol.allow=never",
                "--no-replace-objects", "--literal-pathspecs", *args,
            ],
            stdin=subprocess.DEVNULL, capture_output=True, timeout=15,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise ValueError(f"cannot read trusted guidance with git {args[0]}") from exc
    if result.returncode:
        raise ValueError(f"cannot read trusted guidance with git {args[0]}")
    return result.stdout


def _documents(
    checkout: Path, revision: str, paths: Collection[str],
) -> Iterator[tuple[str, str, str | None]]:
    tree = _git(checkout, "ls-tree", "--full-tree", "-lz", revision, "--", *paths)
    blobs = {}
    for record in tree.split(b"\0"):
        if record:
            metadata, name = record.split(b"\t", 1)
            blobs[name.decode("utf-8", "surrogateescape")] = metadata
    for path in paths:
        text, reason = _read_document(checkout, blobs.get(path))
        yield path, text, reason


def _read_document(checkout: Path, metadata: bytes | None) -> tuple[str, str | None]:
    if metadata is None:
        return "", "missing"
    mode, kind, oid, size = metadata.split()
    if kind != b"blob" or mode not in (b"100644", b"100755"):
        return "", "disallowed"
    if int(size) > policy_tree.MAX_POLICY_FILE_BYTES:
        return "", "too-large"
    raw = _git(checkout, "cat-file", "blob", oid.decode("ascii"))
    if b"\0" in raw or any(pattern.search(raw) for _, pattern in PATTERNS):
        return "", "disallowed"
    try:
        return raw.decode("utf-8"), None
    except UnicodeDecodeError:
        return "", "invalid-utf8"


def _sections(text: str) -> Iterator[tuple[int, tuple[str, ...], str]]:
    lines = StringIO(text, newline="").readlines()
    start = 0
    headings: list[tuple[str, str]] = []
    tokens = MARKDOWN.parse(text)
    for i, token in enumerate(tokens):
        if token.type != "heading_open" or token.level or not token.map:
            continue
        end = token.map[0]
        section = "".join(lines[start:end])
        if section.strip():
            yield start + 1, tuple(title for _, title in headings), section
        while headings and headings[-1][0] >= token.tag:
            headings.pop()
        headings.append((token.tag, tokens[i + 1].content))
        start = end
    section = "".join(lines[start:])
    if section.strip():
        yield start + 1, tuple(title for _, title in headings), section


def index_guidance(
    checkout: Path,
    project: Project,
    factory: FactoryRead,
    manifest: ProjectManifest,
    *,
    changed_files: Iterable[str] = (),
    documents: Iterable[str] = (),
    permitted_paths: Collection[str] = (),
) -> GuidanceIndex:
    repo = normalize_repo(project.repo)
    registration = next((r for r in manifest.repos if normalize_repo(r.repo) == repo), None)
    if registration is None or normalize_repo(factory.repo) != repo or own_repo(checkout) != repo:
        raise ValueError("guidance repository mismatch")
    ref = plain_branch(project.factory_ref, "factory_ref")
    if not ref or manifest.trusted_ref != ref or factory.config is None or factory.config.base_branch != ref:
        raise ValueError("guidance requires a successful factory read at the registered factory_ref")
    revision = _git(checkout, "show-ref", "--verify", "--hash", f"refs/remotes/origin/{ref}").decode().strip()
    repo_key = default_repo_key(repo, repo_id=registration.repo_id)
    project_scope = ClaimScope.for_project(manifest.project_id, repo_key=repo_key)

    policies = {
        "/".join((*parts, "POLICY.md")): "/".join(parts)
        for parts in policy_tree._ancestor_dirs(changed_files) if parts
    }
    requested = set(documents)
    if manifest.product_source.kind == "doc":
        requested.add(manifest.product_source.location)
    allowed = policies.keys() | {path for path in permitted_paths if not path.endswith("/POLICY.md")}
    findings = []
    sources = {"factory.md": project_scope, "POLICY.md": project_scope}
    for path in sorted(requested | policies.keys()):
        if path in sources:
            continue
        if path not in allowed or not _MARKDOWN_PATH.fullmatch(path):
            findings.append((path, "disallowed"))
            continue
        if path in policies:
            try:
                sources[path] = ClaimScope.for_subsystem(manifest.project_id, policies[path], repo_key=repo_key)
            except InvalidScopeError:
                findings.append((path, "disallowed"))
        else:
            sources[path] = project_scope

    entries = []
    for path, text, reason in _documents(checkout, revision, sources):
        if path == "factory.md":
            config, _ = parse_factory_md(text, strict=False)
            if config is None or capped(config, project.local_finish_line_cap) != factory.config:
                raise ValueError("trusted factory.md does not match the factory read")
        if reason:
            if reason != "missing" or path in requested:
                findings.append((path, reason))
            continue
        if text.partition("\n")[0].strip() == "---":
            try:
                split_front_matter(text)
            except ValueError:
                findings.append((path, "invalid-front-matter"))
                continue
        entries.extend(document_entries(repo, sources[path], path, text, revision=revision, ref=ref))
    return GuidanceIndex(tuple(entries), tuple(findings))


def document_entries(
    repo: str, scope: ClaimScope, path: str, text: str, *, revision: str, ref: str,
) -> list[GuidanceEntry]:
    """One trusted markdown document at one revision, split into its heading sections."""
    offset = 0
    if text.partition("\n")[0].strip() == "---":
        _, body = split_front_matter(text)
        offset = text.count("\n") - body.count("\n")
        text = body
    entries = []
    for line, headings, section in _sections(text):
        digest = "sha256:" + sha256(section.encode()).hexdigest()
        entries.append(GuidanceEntry(
            repo, scope, path, offset + line, headings, section,
            ClaimRevision(version=1, git_sha=revision, ref=ref, content_hash=digest),
        ))
    return entries
