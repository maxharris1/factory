"""Check an operator-supplied Linear roster against GitHub. Only --open writes a draft."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from lib.feeder.template import is_group_branch
from lib.github_actions import GitHubAdapterError
from lib.intake_live import GitHubIntakeClient


def _unique(pairs: list[tuple[str, object]]) -> dict:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate manifest key")
    return result


def _validate(data: dict) -> None:
    # branch_sha validates the repository and base before any request.
    branches = {data["base"]}
    seen = set()
    for group, entry in data["groups"].items():
        if not entry["children"] or group in entry["children"]:
            raise ValueError("expected a non-empty roster of distinct child tickets")
        for key, branch in [(group, entry["branch"]), *entry["children"].items()]:
            if not is_group_branch(key, branch):
                raise ValueError(f"expected the Linear branch for {key}")
            if key in seen or branch in branches:
                raise ValueError(f"repeated ticket or branch for {key}")
            seen.add(key)
            branches.add(branch)


def _pull(github: GitHubIntakeClient, repo: str, branch: str) -> dict | None:
    pulls = github._branch_pull_items(repo, branch)
    if not pulls:
        return None
    if len(pulls) != 1:
        raise ValueError(f"ambiguous PR history on {branch}")
    pull = pulls[0]
    for ref in ("head", "base"):
        if pull[ref]["repo"]["full_name"].lower() != repo.lower():
            raise ValueError(f"unexpected {ref} repository on {branch}")
    return pull


def check(github: GitHubIntakeClient, data: dict, group: str, *, publish: bool) -> int:
    _validate(data)
    repo, base = data["repo"], data["base"]
    entry = data["groups"][group]
    branch = entry["branch"]
    origin, head = github.branch_sha(repo, base), github.branch_sha(repo, branch)
    if not origin or not head:
        raise ValueError("base or group branch missing")
    print(f"{group}  {repo}  {branch} @ {head} → {base}")
    changes = github.pull_commits(repo, origin, head) if origin != head else frozenset()
    lines = []
    for key, child in entry["children"].items():
        pr = _pull(github, repo, child)
        if not pr:
            print(f"{key}  no PR")
            continue
        label = f"{key}  #{pr['number']}"
        if pr["base"]["ref"] != branch:
            print(f"{label}  {pr['state']} on {pr['base']['ref']} (wrong base)")
        elif pr["state"] != "closed" or not pr["merged_at"]:
            print(f"{label}  {pr['state']}, unmerged")
        elif pr["merge_commit_sha"] not in changes or pr["head"]["sha"] not in changes:
            print(f"{label}  missing merge commit or child head in combined diff")
        else:
            lines.append(f"- {label} at `{pr['head']['sha']}`")
            print(f"{label}  included")
    existing = _pull(github, repo, branch)
    if existing:
        print(f"Group PR #{existing['number']} {existing['state']} on {existing['base']['ref']}")
        if existing["state"] != "open" or existing["base"]["ref"] != base or existing["head"]["sha"] != head:
            raise ValueError("inspect existing group PR before proceeding")
    if len(lines) != len(entry["children"]):
        return 1
    if github.branch_sha(repo, branch) != head or github.branch_sha(repo, base) != origin:
        raise ValueError("base or group moved during verification, retry")
    if publish and not existing:
        number = github.open_draft_pull(
            repo, branch=branch, base=base, title=f"{group}: Review combined changes",
            body=f"Roster verified at `{head}` against `{origin}`.\n\n" + "\n".join(lines)
            + "\n\nCheck the full diff against the parent criteria, CI and evidence before approval.",
        )
        print(f"Opened draft #{number}")
    return 0


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="orch review-group")
    parser.add_argument("manifest", type=Path, help="trusted JSON roster, see knowledge-base/OPERATIONS.md")
    parser.add_argument("group", help="Linear parent identifier")
    parser.add_argument("--open", action="store_true", help="open one combined draft if all members landed")
    args = parser.parse_args(argv)
    try:
        data = json.loads(args.manifest.read_text(), object_pairs_hook=_unique)
        return check(GitHubIntakeClient(may_merge=False), data, args.group, publish=args.open)
    except (OSError, ValueError, KeyError, AttributeError, TypeError, GitHubAdapterError) as exc:
        print(f"review-group: {exc}", file=sys.stderr)
        return 2
