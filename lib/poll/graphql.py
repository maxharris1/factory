"""GraphQL pull snapshots mapped to the REST pull fields the poller reads."""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from lib.github_actions import ROLLUP_FIELDS, CheckFacts, check_facts_from_rollup


PULL_BATCH_SIZE = 100
PULL_KEYS = frozenset({
    "number", "state", "merged", "draft", "title", "body", "html_url", "head", "base",
    "mergeable", "mergeable_state", "additions", "deletions", "changed_files", "commits", "closed_at",
})
SNAPSHOT_FIELDS = f"""
    number state isDraft updatedAt title body url
    headRefName headRefOid baseRefName baseRefOid mergeable mergeStateStatus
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
    """`pull` holds PULL_KEYS, with `head` and `base` cut to ref and sha."""
    state = _STATES.get(payload["state"])
    mergeable_state = payload["mergeStateStatus"]
    if state is None or payload["mergeable"] not in _MERGEABLE or mergeable_state not in _MERGE_STATES:
        return None
    labels = payload["labels"]
    if labels["pageInfo"]["hasNextPage"] is not False:
        return None
    commits = payload["commits"]["nodes"]
    if not commits:
        return None
    checks = check_facts_from_rollup(payload["headRefOid"], commits[0]["commit"])
    if checks is None:
        return None

    pull = {
        "number": payload["number"],
        "state": state[0],
        "merged": state[1],
        "draft": payload["isDraft"],
        "title": payload["title"],
        "body": payload["body"] or None,
        "html_url": payload["url"],
        "head": {"ref": payload["headRefName"], "sha": payload["headRefOid"]},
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
        labels=tuple(sorted(node["name"] for node in labels["nodes"])),
        checks=checks,
    )
