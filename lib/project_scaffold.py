"""Render and write a minimal Factory-compatible repository skeleton from a validated project manifest.

Every file comes from the manifest alone, so a rerun renders the same bytes and
no host path, user or hostname reaches the output. Writing never replaces a
file that is already there: a differing one is preserved and reported as a
conflict. Nothing here starts a process or touches a remote.
"""

from __future__ import annotations

import os
import re
import shlex
from dataclasses import dataclass
from pathlib import Path

import yaml

from lib.factory_md import parse_factory_md
from lib.project_identity import normalize_repo
from lib.project_manifest import ManifestRepo, ProjectManifest

FACTORY_MD = "factory.md"
INSTRUCTIONS = "AGENTS.md"
PRODUCT_NOTES = "docs/product.md"
SETUP = "scripts/setup.sh"
CHECK = "scripts/check.sh"


class ScaffoldError(ValueError):
    pass


@dataclass(frozen=True)
class SkeletonFile:
    path: str
    text: str
    executable: bool = False


@dataclass(frozen=True)
class ScaffoldReport:
    written: tuple[str, ...]
    unchanged: tuple[str, ...]
    conflicts: tuple[str, ...]


def render_skeleton(manifest: ProjectManifest, repo: str | None = None) -> tuple[SkeletonFile, ...]:
    """Render the skeleton for the manifest repo named by repo, or the first repo when None."""
    entry = _entry(manifest, repo)
    _refuse_local_path(manifest.product_source.location)
    factory_md = _factory_md(manifest, entry)
    _config, findings = parse_factory_md(factory_md, strict=True)
    if findings:
        raise ScaffoldError("; ".join(item.message for item in findings))
    settings = _settings(manifest, entry)
    name = manifest.name or str(manifest.project_id)
    return (
        SkeletonFile(FACTORY_MD, factory_md),
        SkeletonFile(INSTRUCTIONS, _instructions(name, settings)),
        SkeletonFile(PRODUCT_NOTES, _product_notes(manifest, name, settings)),
        SkeletonFile(SETUP, _setup(manifest, entry), executable=True),
        SkeletonFile(CHECK, _check(manifest, entry), executable=True),
    )


def write_skeleton(root: Path, files: tuple[SkeletonFile, ...]) -> ScaffoldReport:
    written: list[str] = []
    unchanged: list[str] = []
    conflicts: list[str] = []
    for item in files:
        target = root.joinpath(*item.path.split("/"))
        data = item.text.encode()
        if not _parents_are_dirs(root, target):
            conflicts.append(item.path)
        elif os.path.lexists(target):
            same = (
                target.is_file()
                and not target.is_symlink()
                and target.read_bytes() == data
                and (not item.executable or os.access(target, os.X_OK))
            )
            (unchanged if same else conflicts).append(item.path)
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            with open(target, "xb") as handle:
                handle.write(data)
            target.chmod(0o755 if item.executable else 0o644)
            written.append(item.path)
    return ScaffoldReport(tuple(written), tuple(unchanged), tuple(conflicts))


def _parents_are_dirs(root: Path, target: Path) -> bool:
    for parent in reversed(target.relative_to(root).parents[:-1]):
        path = root / parent
        if path.is_symlink() or (os.path.lexists(path) and not path.is_dir()):
            return False
    return True


_LOCAL_PATH = re.compile(r"[/\\~]|[A-Za-z]:|file:", re.IGNORECASE)


def _refuse_local_path(location: str) -> None:
    if _LOCAL_PATH.match(location) or ".." in re.split(r"[/\\]", location):
        raise ScaffoldError(
            f"product_source.location {location!r} is a local host path; name a repository-relative path instead"
        )


def _entry(manifest: ProjectManifest, repo: str | None) -> ManifestRepo:
    if repo is None:
        return manifest.repos[0]
    wanted = normalize_repo(repo)
    for entry in manifest.repos:
        if normalize_repo(entry.repo) == wanted:
            return entry
    raise ScaffoldError(f"{repo} is not a repository of project {manifest.project_id}")


def _intake(manifest: ProjectManifest) -> str:
    if manifest.intake is None:
        return "none"
    if manifest.tracker.kind == "linear":
        return f"Linear state `{manifest.intake.linear_state}`"
    return f"label `{manifest.intake.label}`"


def _settings(manifest: ProjectManifest, entry: ManifestRepo) -> str:
    lines = [
        f"- Repository: `{entry.repo}`",
        f"- Base branch: `{entry.base}`",
        f"- Tracker: {manifest.tracker.kind}",
    ]
    if manifest.tracker.linear_project_ids:
        ids = ", ".join(f"`{lid}`" for lid in manifest.tracker.linear_project_ids)
        lines.append(f"- Linear projects: {ids}")
    lines.append(f"- Intake: {_intake(manifest)}")
    return "\n".join(lines) + "\n"


def _front_line(key: str, value: str) -> str:
    line = yaml.safe_dump({key: value}, width=float("inf")).removesuffix("\n")
    if "\n" in line:
        raise ScaffoldError(f"{key} {value!r} does not fit on one front matter line")
    return line


def _factory_md(manifest: ProjectManifest, entry: ManifestRepo) -> str:
    pinned = (_front_line("base_branch", entry.base), _front_line("tickets", manifest.tracker.kind))
    rest = {
        "builder": {"harness": "claude"},
        "reviewer": {"harness": "codex"},
        "review": {
            "rounds": {"low": 1, "high": 3},
            "verify": manifest.verification.verify or "none",
        },
        "ship": "handoff",
        "skills": [],
    }
    body = (
        "## Context\n"
        f"- PRs target `{entry.base}`. Setup is `{SETUP}`; checks are `{CHECK}`.\n"
        f"- Project instructions are in `{INSTRUCTIONS}`; product notes are in `{PRODUCT_NOTES}`.\n"
    )
    return f"---\n{pinned[0]}\n{pinned[1]}\n{yaml.safe_dump(rest, sort_keys=False)}---\n\n{body}"


def _instructions(name: str, settings: str) -> str:
    return (
        f"# {name}\n\n"
        "## Factory settings\n"
        f"{settings}\n"
        "## Working here\n"
        f"- Run `{SETUP}` once, then `{CHECK}` before every handoff.\n"
        f"- Product intent lives in `{PRODUCT_NOTES}`.\n"
    )


def _product_notes(manifest: ProjectManifest, name: str, settings: str) -> str:
    source = manifest.product_source
    owners = ", ".join(f"`{login}`" for login in manifest.review_owners)
    return (
        f"# {name} product notes\n\n"
        f"- Product source: {source.kind} `{source.location}`\n"
        f"- Review owners: {owners}\n"
        f"{settings}"
    )


def _script_header(manifest: ProjectManifest, entry: ManifestRepo) -> str:
    return (
        "#!/bin/sh\n"
        "set -eu\n"
        f"BASE_BRANCH={shlex.quote(entry.base)}\n"
        f"TRACKER={shlex.quote(manifest.tracker.kind)}\n"
        'cd "$(dirname "$0")/.."\n'
    )


def _setup(manifest: ProjectManifest, entry: ManifestRepo) -> str:
    return _script_header(manifest, entry) + 'echo "setup: base $BASE_BRANCH, tracker $TRACKER; nothing to install yet"\n'


_CHECK_FRONT_MATTER = """\
import sys

try:
    import yaml
except ImportError:
    sys.exit("check: reading factory.md needs python3 with PyYAML")

base, tracker, path = sys.argv[1:]


class Loader(yaml.SafeLoader):
    # The same limit as Factory's own loader (lib/load.py) sets on repeated aliases.
    def get_single_node(self):
        top = super().get_single_node()
        sizes = {}

        def size(node):
            if node not in sizes:
                sizes[node] = 0
                parts = node.value if isinstance(node, yaml.CollectionNode) else []
                if isinstance(node, yaml.MappingNode):
                    parts = [part for pair in parts for part in pair]
                sizes[node] = 1 + sum(map(size, parts))
            elif sizes[node] == 0:
                raise yaml.YAMLError("an alias names a node that contains it")
            return sizes[node]

        if top is not None and size(top) > len(sizes) + 10_000:
            raise yaml.YAMLError("aliases repeat too much of the document")
        return top


def mapping(loader, node, deep=False):
    data = {}
    for key_node, value_node in node.value:
        key = loader.construct_object(key_node, deep=deep)
        if key in data:
            raise yaml.YAMLError(f"duplicate key {key!r}")
        data[key] = loader.construct_object(value_node, deep=deep)
    return data


Loader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, mapping)

with open(path, encoding="utf-8", newline="") as handle:
    lines = handle.read().splitlines(keepends=True)
if not lines or lines[0].strip() != "---":
    sys.exit(f"check: {path} has no YAML front matter")
close = next((index for index in range(1, len(lines)) if lines[index].strip() == "---"), None)
if close is None:
    sys.exit(f"check: {path} front matter is not closed")
try:
    data = yaml.load("".join(lines[1:close]), Loader=Loader)
except (yaml.YAMLError, TypeError) as exc:
    sys.exit(f"check: {path} front matter is not valid YAML: {exc}")
if not isinstance(data, dict) or data.get("base_branch") != base or data.get("tickets") != tracker:
    sys.exit(f"check: {path} does not set base_branch {base} and tickets {tracker}")
"""


def _check(manifest: ProjectManifest, entry: ManifestRepo) -> str:
    return _script_header(manifest, entry) + (
        f'python3 - "$BASE_BRANCH" "$TRACKER" {FACTORY_MD} <<\'PY\'\n{_CHECK_FRONT_MATTER}PY\n'
        'echo "check: factory.md matches base $BASE_BRANCH and tracker $TRACKER"\n'
    )
