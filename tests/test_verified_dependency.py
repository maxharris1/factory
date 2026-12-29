import ast
from dataclasses import replace
from pathlib import Path
from typing import get_args

import pytest

from lib import verified_dependency
from lib.feeder_gates import Ref
from lib.verified_dependency import (
    REASON_CODES,
    PullRequestSnapshot,
    ReadEnvelope,
    ReasonCode,
    TrackerStateSnapshot,
    TrustedReviewStateMapping,
    VerifiedDependencyPolicy,
    VerifiedDependencyResult,
    verify_review_target,
)

NOW = 1000.0
READ = ReadEnvelope(read_at=NOW - 10)
MAPPING = TrustedReviewStateMapping("project", "review", team_id="team")
TRACKER = TrackerStateSnapshot("project", "team", "review", "Ready for Review", "started", READ)
PR = PullRequestSnapshot("Org/Repo", 42, "open", False, "main", "b" * 40, "a" * 40, NOW - 20, READ)
POLICY = VerifiedDependencyPolicy(
    dependency=Ref("linear", "org/repo", "TEAM-7"),
    mode="verified-review-head",
    authorized=True,
    state_mapping=MAPPING,
    expected_pr_repo="org/repo",
    expected_pr_number=42,
    expected_base_ref="main",
)


def test_ac1_accepts_exact_mapping_active_pr_full_shas():
    assert verify_review_target(POLICY, TRACKER, PR, now=NOW) == VerifiedDependencyResult(
        True, "verified-review-head", source_sha="a" * 40, base_sha="b" * 40, pr_number=42
    )


def test_ac1_default_policy_keeps_merged_requirement():
    policy = VerifiedDependencyPolicy(POLICY.dependency)
    assert policy.mode == "merged" and not policy.authorized
    result = verify_review_target(policy, TRACKER, PR, now=NOW)
    assert not result.satisfied and result.reason_code == "mode-not-selected"


def test_ac1_accepts_pinned_target_at_age_limit_without_team_constraint():
    policy = replace(
        POLICY,
        state_mapping=replace(MAPPING, team_id=None),
        max_read_age_seconds=10,
        expected_source_sha=PR.head_sha,
        expected_base_sha=PR.base_sha,
    )
    assert verify_review_target(policy, TRACKER, replace(PR, updated_at=READ.read_at), now=NOW).satisfied


REJECTIONS = [
    ("mode-not-selected", replace(POLICY, mode="merged"), TRACKER, PR),
    ("unauthorized-mode", replace(POLICY, authorized=False), TRACKER, PR),
    ("incomplete-policy", replace(POLICY, expected_pr_repo=" "), TRACKER, PR),
    ("incomplete-policy", replace(POLICY, expected_pr_number=None), TRACKER, PR),
    ("incomplete-policy", replace(POLICY, expected_pr_number=0), TRACKER, PR),
    ("incomplete-policy", replace(POLICY, expected_pr_number=True), TRACKER, replace(PR, number=1)),
    ("incomplete-policy", replace(POLICY, expected_base_ref=None), TRACKER, PR),
    ("incomplete-policy", replace(POLICY, max_read_age_seconds=float("inf")), TRACKER, PR),
    ("untrusted-state-mapping", replace(POLICY, state_mapping=None), TRACKER, PR),
    ("generic-started-state", POLICY, replace(TRACKER, state_name="In Progress", state_id="working"), PR),
    ("state-mapping-mismatch", POLICY, replace(TRACKER, state_id="other"), PR),
    ("state-mapping-mismatch", POLICY, replace(TRACKER, project_id="other"), PR),
    ("state-mapping-mismatch", POLICY, replace(TRACKER, team_id="other"), PR),
    ("state-mapping-mismatch", POLICY, replace(TRACKER, state_name="Review", state_type="unstarted"), PR),
    ("state-not-ready-for-review", POLICY, replace(TRACKER, state_id="end", state_name="Done", state_type="completed"), PR),
    ("provider-unavailable", POLICY, None, PR),
    ("provider-unavailable", POLICY, TRACKER, None),
    ("stale-read", POLICY, TRACKER, replace(PR, updated_at=NOW)),
    ("stale-read", POLICY, TRACKER, replace(PR, updated_at=float("nan"))),
    ("pr-inactive", POLICY, TRACKER, replace(PR, state="closed")),
    ("pr-inactive", POLICY, TRACKER, replace(PR, state="merged")),
    ("pr-inactive", POLICY, TRACKER, replace(PR, is_draft=True)),
    ("pr-mismatch", POLICY, TRACKER, replace(PR, repo="org/other")),
    ("pr-mismatch", POLICY, TRACKER, replace(PR, number=43)),
    ("pr-mismatch", replace(POLICY, expected_pr_number=1), TRACKER, replace(PR, number=True)),
    ("pr-mismatch", POLICY, TRACKER, replace(PR, base_ref="Main")),
    ("moved-head", replace(POLICY, expected_source_sha="c" * 40), TRACKER, PR),
    ("moved-base", replace(POLICY, expected_base_sha="c" * 40), TRACKER, PR),
]
for mapping in (
    replace(MAPPING, trusted=False),
    replace(MAPPING, state_id=""),
    replace(MAPPING, project_id=" "),
    replace(MAPPING, state_name=" "),
    replace(MAPPING, team_id=" "),
):
    REJECTIONS.append(("untrusted-state-mapping", replace(POLICY, state_mapping=mapping), TRACKER, PR))

for reason, read in (
    ("provider-unavailable", replace(READ, available=False)),
    ("incomplete-read", replace(READ, complete=False)),
    ("incomplete-read", replace(READ, error="partial")),
    ("incomplete-read", replace(READ, error="")),
    ("stale-read", ReadEnvelope()),
    ("stale-read", ReadEnvelope(read_at=NOW + 1)),
    ("stale-read", ReadEnvelope(read_at=NOW - 301)),
    ("stale-read", ReadEnvelope(read_at=float("nan"))),
):
    REJECTIONS.append((reason, POLICY, replace(TRACKER, read=read), PR))
    REJECTIONS.append((reason, POLICY, TRACKER, replace(PR, read=read, updated_at=None)))

for sha in ("a" * 7, "A" * 40, "a" * 64, "g" * 40, "a" * 40 + "\n", None):
    REJECTIONS.append(("invalid-sha", POLICY, TRACKER, replace(PR, head_sha=sha)))
    REJECTIONS.append(("invalid-sha", POLICY, TRACKER, replace(PR, base_sha=sha)))


@pytest.mark.parametrize("reason,policy,tracker,pr", REJECTIONS)
def test_ac1_rejects(reason, policy, tracker, pr):
    result = verify_review_target(policy, tracker, pr, now=NOW)
    assert not result.satisfied and result.reason_code == reason
    assert result.private_reason
    assert result.source_sha is result.base_sha is result.pr_number is None


def test_ac1_private_reason_is_redacted():
    error = "provider detail ghp_" + "x" * 36 + " https://example.org/path reader@example.org"
    tracker = replace(TRACKER, read=replace(READ, error=error))
    result = verify_review_target(POLICY, tracker, PR, now=NOW)
    assert result.reason_code == "incomplete-read"
    assert result.private_reason and all(word not in result.private_reason for word in error.split())


def test_ac1_reason_codes_closed():
    assert REASON_CODES == frozenset(get_args(ReasonCode)) == {row[0] for row in REJECTIONS}


def test_ac1_module_is_pure():
    tree = ast.parse(Path(verified_dependency.__file__).read_text())
    imports = {alias.name for node in ast.walk(tree) if isinstance(node, ast.Import) for alias in node.names}
    imports.update(node.module for node in ast.walk(tree) if isinstance(node, ast.ImportFrom))
    assert imports <= {"__future__", "re", "dataclasses", "math", "typing", "lib.feeder_gates", "lib.redact"}
