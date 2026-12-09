from __future__ import annotations

import ast
from collections.abc import Callable
from pathlib import Path

import pytest

from lib import handoff, rule_engine
from lib import types as lib_types
from lib.types import (
    CommentId,
    FindingId,
    GitPath,
    JobId,
    RepoSlug,
    Sha,
    TicketId,
    WorkflowState,
    comment_id,
    finding_id,
    git_path,
    job_id,
    repo_slug,
    sha,
    ticket_id,
    workflow_state,
)

EXPECTED_EXPORTS = frozenset({
    "FindingId",
    "CommentId",
    "Sha",
    "GitPath",
    "TicketId",
    "JobId",
    "RepoSlug",
    "WorkflowState",
    "finding_id",
    "comment_id",
    "sha",
    "git_path",
    "ticket_id",
    "job_id",
    "repo_slug",
    "workflow_state",
})

REEXPORTED_IN_RULE_ENGINE = (
    "FindingId",
    "CommentId",
    "Sha",
    "GitPath",
    "finding_id",
    "comment_id",
    "sha",
    "git_path",
)


def test_exports_match_contract() -> None:
    assert set(lib_types.__all__) == EXPECTED_EXPORTS
    for name in EXPECTED_EXPORTS:
        assert hasattr(lib_types, name)


def test_newtype_brands_are_str_supertypes() -> None:
    for brand in (FindingId, CommentId, Sha, GitPath, TicketId, JobId, RepoSlug, WorkflowState):
        assert brand.__supertype__ is str


@pytest.mark.parametrize(
    ("parse", "text"),
    [
        (finding_id, "ac-1"),
        (finding_id, "f-12"),
        (comment_id, "7083338990"),
        (comment_id, "revise-3"),
        (sha, "abc1234"),
        (sha, "0" * 40),
        (git_path, "lib/rule_engine.py"),
        (git_path, "docs/..notes.md"),
        (git_path, "**/*.lock"),
        (ticket_id, "1"),
        (ticket_id, "4118"),
        (ticket_id, "ENG-1"),
        (ticket_id, "A1-42"),
        (job_id, "0" * 32),
        (job_id, "a3f11d4b8a4a4c36992883b431bf5076"),
        (repo_slug, "maxharris1/factory"),
        (repo_slug, "aut0-code/aut0"),
        (repo_slug, "a.b_c-1/d.e_f-2"),
        *((workflow_state, state) for state in handoff.STATES),
    ],
)
def test_smart_constructors_accept_valid_inputs(parse: Callable[[str], str], text: str) -> None:
    assert parse(text) == text


@pytest.mark.parametrize(
    ("parse", "text"),
    [
        (finding_id, ""),
        (finding_id, "f-0"),
        (finding_id, "ac-0"),
        (finding_id, "merge now"),
        (finding_id, "ac-1\n"),
        (comment_id, ""),
        (comment_id, "12 34"),
        (comment_id, "merge now"),
        (comment_id, "42\n"),
        (sha, ""),
        (sha, "abc12"),
        (sha, "0" * 41),
        (sha, "HEAD"),
        (sha, "ABCDEF1"),
        (sha, "abc1234\n"),
        (git_path, ""),
        (git_path, "/etc/passwd"),
        (git_path, "../x"),
        (git_path, "a/../b"),
        (git_path, "a\nb"),
        (git_path, "a\x00b"),
        (ticket_id, ""),
        (ticket_id, "0"),
        (ticket_id, "01"),
        (ticket_id, "#12"),
        (ticket_id, "ENG-0"),
        (ticket_id, "ENG-01"),
        (ticket_id, "-1"),
        (ticket_id, "123-4"),
        (ticket_id, "ENG_1"),
        (ticket_id, "4118\n"),
        (job_id, ""),
        (job_id, "0" * 31),
        (job_id, "0" * 33),
        (job_id, "A" * 32),
        (job_id, "g" * 32),
        (job_id, "a3f11d4b-8a4a-4c36-9928-83b431bf5076"),
        (job_id, "0" * 32 + "\n"),
        (repo_slug, ""),
        (repo_slug, "owner"),
        (repo_slug, "owner/"),
        (repo_slug, "/repo"),
        (repo_slug, "a/b/c"),
        (repo_slug, "a b/c"),
        (repo_slug, "owner/repo\n"),
        (workflow_state, ""),
        (workflow_state, "Building"),
        (workflow_state, "nope"),
        (workflow_state, "queued"),
        (workflow_state, "building\n"),
    ],
)
def test_smart_constructors_reject_empty_or_malformed_inputs(parse: Callable[[str], str], text: str) -> None:
    with pytest.raises(ValueError):
        parse(text)


@pytest.mark.parametrize("name", REEXPORTED_IN_RULE_ENGINE)
def test_rule_engine_reexports_types_identically(name: str) -> None:
    assert getattr(rule_engine, name) is getattr(lib_types, name)


def test_types_module_has_no_forbidden_internal_imports() -> None:
    source = Path(lib_types.__file__).read_text(encoding="utf-8")
    tree = ast.parse(source, filename=lib_types.__file__)
    forbidden = ("lib.dispatch", "lib.dashboard", "lib.queue")
    imported: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            imported.append(module)
            for alias in node.names:
                imported.append(f"{module}.{alias.name}" if module else alias.name)
    offending = [
        name for name in imported if any(name == prefix or name.startswith(f"{prefix}.") for prefix in forbidden)
    ]
    assert offending == []
