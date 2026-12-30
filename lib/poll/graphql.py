"""GraphQL pull snapshots mapped to the REST pull fields the poller reads."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from lib.github_actions import (
    PULL_BATCH_SIZE,
    ROLLUP_FIELDS,
    CheckFacts,
    GitHubReviewActions,
    check_facts_from_rollup,
)


PULL_KEYS = frozenset({
    "number", "state", "merged", "draft", "title", "body", "html_url", "head", "base",
    "mergeable", "mergeable_state", "additions", "deletions", "changed_files", "commits", "closed_at",
})
SNAPSHOT_FIELDS = f"""
    number state isDraft updatedAt title body url
    headRefName headRefOid headRepository {{ nameWithOwner }} baseRefName baseRefOid mergeable mergeStateStatus
    additions deletions changedFiles closedAt commitCount: commits {{ totalCount }}
    labels(first: 100) {{ totalCount pageInfo {{ hasNextPage }} nodes {{ name }} }}
    comments(last: 100) {{ totalCount nodes {{ databaseId updatedAt }} }}
    reviews {{ totalCount }}
    commits(last: 1) {{ nodes {{ commit {{ {ROLLUP_FIELDS} }} }} }}
"""

_STATES = {"OPEN": ("open", False), "CLOSED": ("closed", False), "MERGED": ("closed", True)}
_MERGEABLE = {"MERGEABLE": True, "CONFLICTING": False, "UNKNOWN": None}
_MERGE_STATES = frozenset({"BEHIND", "BLOCKED", "CLEAN", "DIRTY", "DRAFT", "HAS_HOOKS", "UNKNOWN", "UNSTABLE"})


@dataclass(frozen=True)
class PullSnapshot:
    number: str
    fingerprint: str
    pull: Mapping[str, Any]
    labels: tuple[str, ...]
    checks: CheckFacts


def parse_pull(number: str, payload: Mapping[str, Any]) -> PullSnapshot | None:
    """`pull` holds PULL_KEYS, with `head` cut to ref, sha and repo name, and `base` to ref and sha."""
    state = _STATES.get(payload["state"])
    mergeable_state = payload["mergeStateStatus"]
    if state is None or payload["mergeable"] not in _MERGEABLE or mergeable_state not in _MERGE_STATES:
        return None
    labels = _label_names(payload["labels"])
    commit = _last_commit(payload["commits"])
    if labels is None or commit is None:
        return None
    checks = check_facts_from_rollup(payload["headRefOid"], commit)
    if checks is None:
        return None

    head_repo = payload["headRepository"]
    pull = {
        "number": payload["number"],
        "state": state[0],
        "merged": state[1],
        "draft": payload["isDraft"],
        "title": payload["title"],
        "body": payload["body"] or None,
        "html_url": payload["url"],
        "head": {
            "ref": payload["headRefName"],
            "sha": payload["headRefOid"],
            "repo": None if head_repo is None else {"full_name": head_repo["nameWithOwner"]},
        },
        "base": {"ref": payload["baseRefName"], "sha": payload["baseRefOid"]},
        "mergeable": _MERGEABLE[payload["mergeable"]],
        "mergeable_state": mergeable_state.lower(),
        "additions": payload["additions"],
        "deletions": payload["deletions"],
        "changed_files": payload["changedFiles"],
        "commits": payload["commitCount"]["totalCount"],
        "closed_at": payload["closedAt"],
    }
    return PullSnapshot(
        number=number,
        fingerprint=json.dumps(payload, sort_keys=True, separators=(",", ":")),
        pull=pull,
        labels=labels,
        checks=checks,
    )


def fetch_snapshots(
    github: GitHubReviewActions, repo: str, numbers: Sequence[str]
) -> dict[str, PullSnapshot]:
    """Leaves out numbers whose alias has an error, a null payload or an
    unmappable pull; raises when a query fails as a whole."""
    wanted = list(dict.fromkeys(numbers))
    snapshots: dict[str, PullSnapshot] = {}
    for start in range(0, len(wanted), PULL_BATCH_SIZE):
        chunk = wanted[start : start + PULL_BATCH_SIZE]
        pulls, broken = github.pull_batch(repo, chunk, SNAPSHOT_FIELDS)
        for number in chunk:
            payload = pulls.get(f"p{number}")
            if f"p{number}" in broken or not isinstance(payload, dict):
                continue
            if (snapshot := parse_pull(number, payload)) is not None:
                snapshots[number] = snapshot
    return snapshots


def _label_names(labels: Any) -> tuple[str, ...] | None:
    if not isinstance(labels, dict) or (labels.get("pageInfo") or {}).get("hasNextPage") is not False:
        return None
    nodes, count = labels.get("nodes"), labels.get("totalCount")
    if not isinstance(nodes, list) or type(count) is not int or len(nodes) != count:
        return None
    names = [node.get("name") if isinstance(node, dict) else None for node in nodes]
    if not all(isinstance(name, str) for name in names):
        return None
    return tuple(sorted(names))


def _last_commit(commits: Any) -> Mapping[str, Any] | None:
    nodes = commits.get("nodes") if isinstance(commits, dict) else None
    if not isinstance(nodes, list) or len(nodes) != 1 or not isinstance(nodes[0], dict):
        return None
    commit = nodes[0].get("commit")
    return commit if isinstance(commit, dict) else None
