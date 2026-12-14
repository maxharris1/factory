"""Read provisional project knowledge from one registered Git revision.

The manifest's product Markdown and docs/architecture.md use `- key: value`
entries and an optional `Review by: YYYY-MM-DD`. Product keys match journey
IDs. Journey source paths identify components, tests and required fixtures.
All file sources in the report are relative to its repository and commit.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date
from pathlib import Path

from lib.feeder_gates import path_matches
from lib.journeys import parse_source_paths, skill_dir
from lib.markdown_fences import non_fenced_lines
from lib.project_identity import ProjectId, ProjectIdentityRegistry, normalize_repo
from lib.project_manifest import MANIFEST_VERSION, ProjectManifest, Verification
from lib.redact import redact
from lib.self_deploy import own_repo
from lib.ticket_check_git import git_read_blob, git_tree_blobs, resolve_trusted_revision


@dataclass(frozen=True)
class IssueDecision:
    repo: str
    issue: int
    revision: str
    statement: str


@dataclass(frozen=True)
class HistoricalDecision:
    decision: IssueDecision
    provisional: bool


@dataclass(frozen=True)
class Observation:
    repo: str
    revision: str
    feature: str
    value: str
    test_path: str


@dataclass(frozen=True)
class Fact:
    key: str
    value: str
    source: str


@dataclass(frozen=True)
class Question:
    code: str
    prompt: str
    sources: tuple[str, ...]


@dataclass(frozen=True)
class AdoptionReport:
    project_id: ProjectId
    repo: str
    revision: str
    product_map: tuple[Fact, ...]
    architecture: tuple[Fact, ...]
    verification: tuple[Fact, ...]
    decisions: tuple[HistoricalDecision, ...]
    questions: tuple[Question, ...]


def _source_kind(path: str) -> str:
    parts = path.split("/")
    if "fixtures" in parts:
        return "fixture"
    if "tests" in parts or "test" in parts or re.search(r"(^test_|\.(test|spec)\.)", parts[-1]):
        return "test"
    return "component"


class _Inspection:
    def __init__(self, checkout: Path, revision: str):
        self.checkout = checkout
        self.blobs = git_tree_blobs(checkout, revision)
        self.questions: list[Question] = []
        self.product: list[Fact] = []
        self.architecture: list[Fact] = []
        self.verification: list[Fact] = []

    def read(self, path: str) -> str:
        return redact(git_read_blob(self.checkout, self.blobs[path], label=path))

    def document(self, path: str, as_of: date) -> list[Fact]:
        if not path.endswith(".md") or path not in self.blobs:
            self.questions.append(Question("missing-document", f"Where is the current version of {path}?", (path,)))
            return []
        facts = []
        for line in non_fenced_lines(self.read(path)):
            if line.startswith("Review by:"):
                try:
                    due = date.fromisoformat(line.removeprefix("Review by:").strip())
                except ValueError:
                    self.questions.append(Question("invalid-review-date", f"When should we review {path}?", (path,)))
                    continue
                if due < as_of:
                    self.questions.append(Question(
                        "stale-document", f"Is {path} still current after its {due} review date?", (path,),
                    ))
            elif match := re.fullmatch(r"[-*] `?([a-z0-9][a-z0-9-]*)`?: (\S.*)", line):
                facts.append(Fact(match[1], match[2].strip(), path))
        if not facts:
            self.questions.append(Question("empty-document", f"Which entries should we use from {path}?", (path,)))
        return facts

    def journey_sources(self, feature: str, journey: str, text: str) -> None:
        for pattern in parse_source_paths(text):
            if pattern.endswith("/") or "*" in pattern or "?" in pattern:
                matches = [p for p in self.blobs if path_matches((pattern,), p) and redact(p) == p]
            else:
                matches = [pattern] if pattern in self.blobs else []
            if not matches:
                kind = _source_kind(pattern)
                self.questions.append(Question(
                    f"missing-{kind}", f"Where is the {kind} {pattern} required by {feature}?", (journey,),
                ))
            for path in matches:
                kind = _source_kind(path)
                if kind == "component":
                    self.architecture.append(Fact(feature, path, journey))
                else:
                    self.verification.append(Fact(feature, kind, path))

    def journeys(self, settings: Verification) -> None:
        directory = skill_dir(self.blobs, settings.verify) if settings.verify else None
        for feature in settings.journeys:
            journey = f"{directory}/features/{feature}.md" if directory else None
            if not journey or journey not in self.blobs:
                self.questions.append(Question(
                    "missing-journey", f"Where is the {feature} verification journey?",
                    (journey or "manifest.verification",),
                ))
                continue
            text = self.read(journey)
            if not any(f.key == feature for f in self.product):
                title = next((line[2:] for line in non_fenced_lines(text) if line.startswith("# ")), feature)
                self.product.append(Fact(feature, title, journey))
            self.verification.append(Fact(feature, "journey", journey))
            self.journey_sources(feature, journey, text)

    def tests(self) -> None:
        for fact in self.product:
            test = f"tests/test_{fact.key.replace('-', '_')}.py"
            if test in self.blobs:
                self.verification.append(Fact(fact.key, "test", test))
            if not any(p.key == fact.key and p.value in ("test", "journey") for p in self.verification):
                self.questions.append(Question(
                    "missing-verification", f"How can we verify {fact.key}?", (fact.source,),
                ))


def discover_project(
    checkout: Path,
    manifest: ProjectManifest,
    registry: ProjectIdentityRegistry,
    *,
    as_of: date,
    history: tuple[IssueDecision, ...] = (),
    authorized_decisions: frozenset[IssueDecision] = frozenset(),
    observations: tuple[Observation, ...] = (),
) -> AdoptionReport:
    """Inspect a validated manifest's checkout. Only the caller can authorize exact historical records."""
    repo = own_repo(checkout)
    if repo is None:
        raise ValueError("checkout has no recognized repository origin")
    binding = registry.resolve_binding(repo)
    entry = next((item for item in manifest.repos if normalize_repo(item.repo) == repo), None)
    if (
        manifest.version != MANIFEST_VERSION
        or entry is None
        or binding.project_id != manifest.project_id
        or binding.trusted_ref != manifest.trusted_ref
        or (entry.repo_id is not None and binding.repo_id != entry.repo_id)
    ):
        raise ValueError("manifest does not match the trusted repository registration")

    revision = resolve_trusted_revision(checkout, manifest.trusted_ref)
    inspection = _Inspection(checkout, revision)
    source = manifest.product_source
    if source.kind == "doc":
        inspection.product = inspection.document(source.location, as_of)
    documented = tuple(inspection.product)
    inspection.architecture = inspection.document("docs/architecture.md", as_of)
    inspection.journeys(manifest.verification)
    if not inspection.product and source.kind != "doc":
        inspection.questions.append(Question(
            "missing-product", "Which product features should we map?", ("manifest.product_source",),
        ))
    inspection.tests()

    for observation in observations:
        if (
            normalize_repo(observation.repo) != repo
            or observation.revision != revision
            or Fact(observation.feature, "test", observation.test_path) not in inspection.verification
        ):
            raise ValueError("observation does not match the repository revision and test")
        for fact in documented:
            if fact.key == observation.feature and fact.value != observation.value:
                inspection.questions.append(Question(
                    "conflicting-behavior",
                    f'{fact.key} documents "{fact.value}" but the test observed "{redact(observation.value)}". '
                    "Which behavior is intended?",
                    (fact.source, observation.test_path),
                ))

    decisions = []
    for record in history:
        if (
            normalize_repo(record.repo) != repo
            or type(record.issue) is not int
            or record.issue < 1
            or not record.revision.strip()
            or not record.statement.strip()
        ):
            raise ValueError("expected a versioned issue from the adopted repository")
        if redact(record.statement) != record.statement or redact(record.revision) != record.revision:
            raise ValueError("issue history must be sanitized before adoption")
        decisions.append(HistoricalDecision(record, record not in authorized_decisions))

    return AdoptionReport(
        project_id=manifest.project_id,
        repo=repo,
        revision=revision,
        product_map=tuple(inspection.product),
        architecture=tuple(dict.fromkeys(inspection.architecture)),
        verification=tuple(dict.fromkeys(inspection.verification)),
        decisions=tuple(decisions),
        questions=tuple(inspection.questions),
    )
