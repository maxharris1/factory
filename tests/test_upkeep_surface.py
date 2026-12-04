import json

import pytest

from lib import worktrees
from lib.github_actions import GhResult, GitHubAdapterError
from lib.intake_live import GitHubIntakeClient
from lib.poll_source import LivePollSource
from tests.test_github_actions import RecordedGh
from tests.test_intake_live import ok
from tests.test_update_check import Repo


HEAD = "a" * 40
PULL = "repos/owner/app/pulls/42"
FILES = ("--paginate", f"{PULL}/files?per_page=100")


def test_ready_diff_uses_saved_merge_base_and_includes_both_rename_paths(tmp_path, monkeypatch):
    repo = Repo(tmp_path / "repo")
    repo.git("checkout", "-qb", "topic")
    repo.git("mv", "app.py", "renamed.py")
    head = repo.commit("rename")
    repo.git("checkout", "-q", "main")
    repo.write("base-only.py", "different work")
    base = repo.commit("base moved")
    repo.git("branch", "-f", "topic", base)

    def fetch(root, name, heads, template):
        assert name == "owner/app" and heads == (base, head)
        return repo.gitdir

    monkeypatch.setattr(worktrees, "fetched_clone", fetch)
    assert set(LivePollSource._ready_diff("owner/app", base, head)) == {"app.py", "renamed.py"}


def test_merge_file_pages_count_rows_before_flattening_renames():
    gh = RecordedGh()
    gh.route((PULL,), ok({"head": {"sha": HEAD}, "merged": True, "changed_files": 2}))
    renamed = {"filename": "new", "status": "renamed", "previous_filename": "old"}
    gh.route(FILES, GhResult(0, json.dumps([{"filename": "one"}]) + json.dumps([renamed]), ""))
    assert set(GitHubIntakeClient(gh).merged_pull_files("owner/app", "42", HEAD, 2)) == {
        "one", "old", "new",
    }


@pytest.mark.parametrize(("head", "merged", "total", "rows"), [
    ("b" * 40, True, 1, [{"filename": "one"}]),
    (HEAD, False, 1, [{"filename": "one"}]),
    (HEAD, True, 2, [{"filename": "new", "previous_filename": "old"}]),
    (HEAD, True, 2, [{"filename": "one"}, {"filename": "one"}]),
    (HEAD, True, 1, [{"filename": "new", "status": "renamed"}]),
    (HEAD, True, None, []),
])
def test_unconfirmed_or_incomplete_merge_remains_retryable(head, merged, total, rows):
    gh = RecordedGh()
    gh.route((PULL,), ok({"head": {"sha": head}, "merged": merged, "changed_files": total}))
    gh.route(FILES, ok(rows))
    with pytest.raises(GitHubAdapterError):
        GitHubIntakeClient(gh).merged_pull_files("owner/app", "42", HEAD, None)


def test_capped_feature_directory_is_an_incomplete_read():
    gh = RecordedGh()
    gh.route((f"repos/owner/app/contents/features?ref={HEAD}",), ok([
        {"name": f"feature-{n}.md", "type": "file"} for n in range(1000)
    ]))
    with pytest.raises(GitHubAdapterError):
        GitHubIntakeClient(gh).dir_names("owner/app", "features", HEAD)


@pytest.mark.parametrize("row", [{}, {"type": "file"}, {"type": "dir", "name": None}])
def test_malformed_feature_directory_is_an_incomplete_read(row):
    gh = RecordedGh()
    gh.route((f"repos/owner/app/contents/features?ref={HEAD}",), ok([row]))
    with pytest.raises(GitHubAdapterError):
        GitHubIntakeClient(gh).dir_names("owner/app", "features", HEAD)


@pytest.mark.parametrize("tree", [
    {"tree": []},
    {"tree": [{"type": "blob"}], "truncated": False},
])
def test_partial_skill_tree_does_not_resolve_a_skill(tree):
    gh = RecordedGh()
    gh.route((f"repos/owner/app/git/trees/{HEAD}?recursive=1",), ok(tree))
    with pytest.raises(GitHubAdapterError):
        GitHubIntakeClient(gh).tree_paths("owner/app", HEAD)
