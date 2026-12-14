from __future__ import annotations

import subprocess
from contextlib import contextmanager
from dataclasses import replace
from datetime import date
from pathlib import Path

import pytest

from lib import project_adoption as adoption
from lib.orch_yml import Project
from lib.project_identity import ProjectIdentityRegistry, RepoBinding, project_id
from lib.project_manifest import ProductSource, ProjectManifest, TrustedSettings, validate_manifest

REPO = "acme/shop"
OTHER = "acme/other"
TODAY = date(2026, 12, 1)
PRODUCT = "docs/product.md"
ARCHITECTURE = "docs/architecture.md"
JOURNEY = "skills/verify-shop/features/checkout.md"
TEST = "tests/test_checkout.py"
FIXTURE = "tests/fixtures/cart.json"
REGISTRY = ProjectIdentityRegistry.from_bindings([
    RepoBinding(project_id("shop"), REPO, trusted_ref="main"),
    RepoBinding(project_id("other"), OTHER, trusted_ref="main"),
])


@pytest.fixture
def manifest() -> ProjectManifest:
    trusted = TrustedSettings(
        registrations=(Project(repo=REPO, factory_ref="main"),),
        reviewers=frozenset({"owner"}),
        journeys=frozenset({"checkout"}),
        registry=REGISTRY,
    )
    result = validate_manifest({
        "version": 1,
        "project": {"id": "shop"},
        "trusted_ref": "main",
        "repos": [{"repo": REPO}],
        "product_source": {"kind": "doc", "location": PRODUCT},
        "tracker": {"kind": "github"},
        "review": {"owners": ["owner"]},
        "verification": {"profile": "full-stack", "verify": "verify-shop", "journeys": ["checkout"]},
    }, trusted)
    assert result.manifest is not None, result.findings
    return result.manifest


def _git(root: Path, *args: str) -> str:
    return subprocess.check_output(
        [
            "git", "-C", root,
            "-c", "maintenance.auto=false", "-c", "gc.auto=0",
            "-c", "user.name=Test", "-c", "user.email=test@example.com",
            *args,
        ],
        text=True,
    ).strip()


def _repository(root: Path, repo: str, files: dict[str, str]) -> str:
    root.mkdir()
    _git(root, "init", "-q", "-b", "main")
    _git(root, "remote", "add", "origin", f"https://github.com/{repo}.git")
    for path, content in files.items():
        (root / path).parent.mkdir(parents=True, exist_ok=True)
        (root / path).write_text(content)
    _git(root, "add", ".")
    _git(root, "commit", "-qm", "initial")
    return _git(root, "rev-parse", "HEAD")


def _shop(root: Path, *, review_by: str = "2027-01-01", fixture: bool = True) -> str:
    files = {
        PRODUCT: f"# Shop\nReview by: {review_by}\n\n- checkout: Receipt by email\n- returns: Refund to card\n",
        ARCHITECTURE: "# Components\n- orders: Queue feeds the mail worker\n",
        "skills/verify-shop/SKILL.md": "# Verify shop\n",
        JOURNEY: f"# Checkout\n\n## Source paths\n- `src/*.py`\n- `{TEST}`\n- `{FIXTURE}`\n",
        "src/orders.py": "DELIVERY = 'SMS'\n",
        TEST: "def test_receipt():\n    assert send_receipt()\n",
    }
    if fixture:
        files[FIXTURE] = "{}"
    revision = _repository(root, REPO, files)
    (root / PRODUCT).write_text("- checkout: Uncommitted draft\n")
    return revision


@contextmanager
def _read_only(root: Path):
    modes = {p: p.stat().st_mode for p in (root, *root.rglob("*")) if not p.is_symlink()}
    try:
        for path, mode in modes.items():
            path.chmod(mode & ~0o222)
        yield
    finally:
        for path, mode in modes.items():
            path.chmod(mode)


def _snapshot(root: Path):
    return {path.relative_to(root): path.read_bytes() if path.is_file() else None for path in root.rglob("*")}


def test_reconstructs_knowledge_at_the_registered_revision(tmp_path, manifest):
    root = tmp_path / "shop"
    revision = _shop(root)
    _git(root, "switch", "-qc", "draft")
    _git(root, "commit", "-qam", "draft")
    history = adoption.IssueDecision(REPO, 12, "v2", "Approved: keep paper receipts")

    with _read_only(root):
        report = adoption.discover_project(root, manifest, REGISTRY, as_of=TODAY, history=(history,))

    assert (report.project_id, report.repo, report.revision) == ("shop", REPO, revision)
    assert report.product_map == (
        adoption.Fact("checkout", "Receipt by email", PRODUCT),
        adoption.Fact("returns", "Refund to card", PRODUCT),
    )
    assert adoption.Fact("orders", "Queue feeds the mail worker", ARCHITECTURE) in report.architecture
    assert adoption.Fact("checkout", "src/orders.py", JOURNEY) in report.architecture
    assert report.verification == (
        adoption.Fact("checkout", "journey", JOURNEY),
        adoption.Fact("checkout", "test", TEST),
        adoption.Fact("checkout", "fixture", FIXTURE),
    )
    assert [(q.code, q.sources) for q in report.questions] == [("missing-verification", (PRODUCT,))]
    assert "returns" in report.questions[0].prompt
    assert report.decisions[0].decision == history
    assert report.decisions[0].provisional


def test_only_an_exact_external_authorization_confirms_history(tmp_path, manifest):
    root = tmp_path / "shop"
    _shop(root)
    decision = adoption.IssueDecision(REPO, 12, "v2", "Keep paper receipts")
    history = (decision, replace(decision, revision="v3"), replace(decision, statement="Stop paper receipts"))

    report = adoption.discover_project(
        root, manifest, REGISTRY, as_of=TODAY, history=history, authorized_decisions=frozenset({decision}),
    )

    assert [d.provisional for d in report.decisions] == [False, True, True]
    assert all(f.source == PRODUCT for f in report.product_map)


def test_separates_questions_and_leaves_both_repositories_unchanged(tmp_path, manifest):
    root = tmp_path / "shop"
    _shop(root, review_by="2026-06-01", fixture=False)
    _repository(tmp_path / "other", OTHER, {FIXTURE: "private", PRODUCT: "unrelated"})
    (root / FIXTURE).parent.mkdir()
    (root / FIXTURE).symlink_to(tmp_path / "other" / FIXTURE)
    _git(root, "add", FIXTURE)
    _git(root, "commit", "-qm", "link")
    revision = _git(root, "rev-parse", "HEAD")
    observed = adoption.Observation(REPO, revision, "checkout", "Receipt by SMS", TEST)
    before = _snapshot(tmp_path)

    with _read_only(tmp_path):
        report = adoption.discover_project(root, manifest, REGISTRY, as_of=TODAY, observations=(observed,))

    assert _snapshot(tmp_path) == before
    questions = {q.code: q for q in report.questions}
    assert set(questions) == {"stale-document", "conflicting-behavior", "missing-fixture", "missing-verification"}
    assert questions["stale-document"].sources == (PRODUCT,)
    assert "2026-06-01" in questions["stale-document"].prompt
    assert questions["conflicting-behavior"].sources == (PRODUCT, TEST)
    assert "Receipt by email" in questions["conflicting-behavior"].prompt
    assert "Receipt by SMS" in questions["conflicting-behavior"].prompt
    assert questions["missing-fixture"].sources == (JOURNEY,)
    assert FIXTURE in questions["missing-fixture"].prompt
    assert all(q.prompt.endswith("?") for q in report.questions)
    assert report.product_map[0].value == "Receipt by email"
    assert FIXTURE not in {item.source for item in report.verification}
    assert "private" not in repr(report)


def test_rejects_foreign_registrations_history_and_unpinned_observations(tmp_path, manifest):
    root = tmp_path / "shop"
    revision = _shop(root)
    other = tmp_path / "other"
    _repository(other, OTHER, {PRODUCT: "unrelated"})
    with pytest.raises(ValueError, match="registration"):
        adoption.discover_project(other, manifest, REGISTRY, as_of=TODAY)
    with pytest.raises(ValueError, match="registration"):
        adoption.discover_project(root, replace(manifest, trusted_ref="dev"), REGISTRY, as_of=TODAY)
    decision = adoption.IssueDecision(OTHER, 12, "v2", "Unrelated")
    with pytest.raises(ValueError, match="issue"):
        adoption.discover_project(root, manifest, REGISTRY, as_of=TODAY, history=(decision,))
    observed = adoption.Observation(REPO, revision, "checkout", "Receipt by SMS", TEST)
    for invalid in (
        replace(observed, repo=OTHER),
        replace(observed, revision="a" * 40),
        replace(observed, test_path="tests/test_missing.py"),
    ):
        with pytest.raises(ValueError, match="observation"):
            adoption.discover_project(root, manifest, REGISTRY, as_of=TODAY, observations=(invalid,))


def test_finds_tests_without_a_journey_and_ignores_fenced_examples(tmp_path, manifest):
    root = tmp_path / "shop"
    _repository(root, REPO, {
        PRODUCT: "- checkout: Receipt by email\n```\n- fake: Example\n```\n",
        TEST: "raise RuntimeError('must not run during discovery')\n",
    })
    report = adoption.discover_project(root, manifest, REGISTRY, as_of=TODAY)

    assert report.product_map == (adoption.Fact("checkout", "Receipt by email", PRODUCT),)
    assert report.verification == (adoption.Fact("checkout", "test", TEST),)
    assert {q.code for q in report.questions} == {"missing-document", "missing-journey"}


def test_uses_journey_titles_when_product_source_is_external(tmp_path, manifest):
    root = tmp_path / "shop"
    _shop(root)
    external = replace(manifest, product_source=ProductSource("github", REPO))

    report = adoption.discover_project(root, external, REGISTRY, as_of=TODAY)

    assert report.product_map == (adoption.Fact("checkout", "Checkout", JOURNEY),)
    assert adoption.Fact("checkout", "src/orders.py", JOURNEY) in report.architecture


def test_invalid_review_date_and_sensitive_history_are_not_imported_silently(tmp_path, manifest):
    root = tmp_path / "shop"
    _shop(root, review_by="2026-13-01")
    report = adoption.discover_project(root, manifest, REGISTRY, as_of=TODAY)
    assert "invalid-review-date" in {q.code for q in report.questions}
    decision = adoption.IssueDecision(REPO, 12, "v1", "password=example")
    with pytest.raises(ValueError, match="sanitized") as error:
        adoption.discover_project(root, manifest, REGISTRY, as_of=TODAY, history=(decision,))
    assert "example" not in str(error.value)


def test_empty_external_source_asks_for_product_guidance(tmp_path, manifest):
    root = tmp_path / "shop"
    _repository(root, REPO, {"src/orders.py": "DELIVERY = 'SMS'\n"})
    external = replace(manifest, product_source=ProductSource("github", REPO))

    report = adoption.discover_project(root, external, REGISTRY, as_of=TODAY)

    assert not report.product_map
    assert "missing-product" in {q.code for q in report.questions}
    assert "SMS" not in repr(report)
