"""No real GitHub, Linear or queue writes."""

import json
from unittest.mock import Mock

import pytest

from lib import cli
from lib.commands import review_group
from lib.intake_live import GitHubIntakeClient

REPO = "example/app"
GROUP = "max/aut-1-feature"
CHILD = "max/aut-2-part"
HEAD, MERGE, TIP, BASE = (ch * 40 for ch in "abcd")
ROSTER = {"repo": REPO, "base": "dev", "groups": {"AUT-1": {"branch": GROUP, "children": {"AUT-2": CHILD}}}}


def pull(branch=CHILD, base=GROUP, head=HEAD):
    return {
        "number": 123, "head": {"ref": branch, "sha": head, "repo": {"full_name": REPO}},
        "base": {"ref": base, "repo": {"full_name": REPO}},
        "state": "closed", "merged_at": "2026-12-29", "merge_commit_sha": MERGE,
    }


@pytest.fixture
def github():
    gh = Mock(spec=GitHubIntakeClient)
    gh.branch_sha.side_effect = lambda repo, branch: BASE if branch == "dev" else TIP
    gh.pull_commits.return_value = {HEAD, MERGE}
    gh._branch_pull_items.side_effect = lambda repo, branch: [pull()] if branch == CHILD else []
    gh.open_draft_pull.return_value = 456
    return gh


def test_default_read_only_and_explicit_draft(tmp_path, github, monkeypatch):
    path = tmp_path / "roster.json"
    path.write_text(json.dumps(ROSTER))
    monkeypatch.setattr(review_group, "GitHubIntakeClient", lambda may_merge: github)
    argv = ["review-group", str(path), "AUT-1"]
    assert cli.main(argv) == 0
    github.open_draft_pull.assert_not_called()
    assert cli.main([*argv, "--open"]) == 0
    kwargs = github.open_draft_pull.call_args.kwargs
    assert (kwargs["branch"], kwargs["base"]) == (GROUP, "dev")
    assert "AUT-2  #123" in kwargs["body"] and HEAD in kwargs["body"]


@pytest.mark.parametrize("children", [
    [], [pull(base="dev")], [dict(pull(), state="open")], [dict(pull(), merged_at=None)],
    [pull(head="e" * 40)], [dict(pull(), merge_commit_sha="e" * 40)],
])
def test_incomplete_group_never_opens(github, children):
    github._branch_pull_items.side_effect = [children, []]
    assert review_group.check(github, ROSTER, "AUT-1", publish=True) == 1
    github.open_draft_pull.assert_not_called()


def test_existing_draft_reused(github):
    github._branch_pull_items.side_effect = [[pull()], [dict(pull(GROUP, "dev", TIP), state="open", merged_at=None)]]
    assert review_group.check(github, ROSTER, "AUT-1", publish=True) == 0
    github.open_draft_pull.assert_not_called()


@pytest.mark.parametrize("problem", ["ambiguous", "fork", "moved", "empty", "reused"])
def test_uncertain_group_aborts(github, problem):
    roster = json.loads(json.dumps(ROSTER))
    if problem == "ambiguous":
        github._branch_pull_items.side_effect = [[pull(), pull()]]
    elif problem == "fork":
        pr = pull()
        pr["head"]["repo"]["full_name"] = "fork/app"
        github._branch_pull_items.side_effect = [[pr]]
    elif problem == "moved":
        github.branch_sha.side_effect = [BASE, TIP, "f" * 40]
    elif problem == "empty":
        roster["groups"]["AUT-1"]["children"] = {}
    else:
        roster["groups"]["AUT-3"] = {"branch": "max/aut-3-new", "children": {"AUT-2": CHILD}}
    with pytest.raises(ValueError):
        review_group.check(github, roster, "AUT-1", publish=True)
    github.open_draft_pull.assert_not_called()
