"""Cleanup saves the work only a placed job's own checkout holds, and it can be restored."""

from __future__ import annotations

import json
import os
import re
import shutil
import stat
import subprocess
import time
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path

import pytest

from lib import job_cleanup, job_leftovers, worktrees, wsl_prune
from tests.test_job_cleanup import (
    GIT_ENV,
    NOW,
    OLD,
    InProcessTransport,
    Runner,
    ShellTransport,
    age,
    checkout_folder,
    cleanup,
    database,
    files_under,
    git_out,
    kept_archive,
    kept_ids,
    machines,
    recent_archives,
    wall_clock_days_ago,
    work_root,
)
from tests.test_job_cleanup import (  # noqa: F401  (autouse in that module, needed here too)
    _only_this_tests_processes,
    flock_on_path,
    no_ambient_git_identity,
)


DAY = 24 * 3600.0


class Placed:
    """One finished job on a device, checked out by the real remote checkout script."""

    def __init__(self, tmp_path: Path):
        self.tmp = tmp_path
        self.root = work_root(tmp_path)
        self.runner: Runner = checkout_folder(tmp_path, self.root, "j")
        self.folder = self.root / "jobs" / "j"
        self.kept = self.root / "jobs-kept" / "j"
        self.ended = wall_clock_days_ago()
        self.start = git_out(self.folder, "rev-parse", "HEAD")

    def git(self, *args: str, cwd: Path | None = None) -> str:
        done = subprocess.run(["git", *args], cwd=cwd or self.folder, env={**os.environ, **GIT_ENV},
                              capture_output=True, text=True, check=True)
        return done.stdout.strip()

    def write(self, name: str, content: bytes) -> None:
        (self.folder / name).parent.mkdir(parents=True, exist_ok=True)
        (self.folder / name).write_bytes(content)

    def commit(self, name: str, content: bytes = b"committed, never pushed\n") -> str:
        self.write(name, content)
        self.git("add", "-f", "--", name)
        self.git("commit", "-q", "-m", name)
        return self.git("rev-parse", "HEAD")

    def clean_up(self, state: str = "failed") -> job_cleanup.Report:
        for path in (self.root / "jobs").iterdir():
            age(path, self.ended - 60)
        db = self.tmp / "orch.db"
        if not db.exists():
            database(self.tmp, [("j", "t1", state, self.ended)])
        [(_, report)] = job_cleanup.run(db, machines(self.tmp, "pc"), InProcessTransport(self.root),
                                        now=time.time(), grace_hours=1 / 6, dry_run=False)
        assert not isinstance(report, str), report
        return report

    def removed(self, state: str = "failed") -> None:
        report = self.clean_up(state)
        assert (set(report.removed), report.kept) == ({"j"}, {})
        assert not self.folder.exists()

    def still_there(self, why: str) -> None:
        report = self.clean_up()
        assert report.removed == {}
        assert why in report.kept["j"], report.kept
        assert self.folder.is_dir()

    def restore(self) -> Path:
        """Follow lib/job_leftovers.py's restore steps in a new clone of origin."""
        fresh = self.tmp / "fresh"
        self.git("clone", "-q", self.runner.url, str(fresh), cwd=self.tmp)
        bundle, patch = self.kept / worktrees.BUNDLE, self.kept / worktrees.PATCH
        if bundle.exists():
            self.git("fetch", "-q", str(bundle), "+refs/*:refs/restored/*", cwd=fresh)
            if self.git("for-each-ref", "refs/restored/orch-head/0", cwd=fresh):
                self.git("checkout", "-q", "--detach", "refs/restored/orch-head/0", cwd=fresh)
        if patch.exists():
            sha = patch.read_bytes().split(b"\n", 1)[0].removeprefix(b"HEAD ").decode()
            self.git("checkout", "-q", "--detach", sha, cwd=fresh)
            self.git("apply", str(patch), cwd=fresh)
        return fresh


@pytest.fixture
def placed(tmp_path: Path) -> Placed:
    return Placed(tmp_path)


@pytest.mark.parametrize("state", ["done", "failed", "cancelled"])
def test_every_kind_of_unpushed_work_comes_back_from_the_archive(placed: Placed, state: str) -> None:
    placed.git("switch", "-q", "-c", "ticket")
    placed.commit("a.py")
    head = placed.commit("b.py")
    placed.write("README", b"tracked edit\n")
    placed.write("docs/new plan.md", b"\x00binary\xffnested untracked\n")
    (placed.folder / "b.py").unlink()
    (placed.folder / "a.py").chmod(0o755)
    (placed.folder / "link").symlink_to("README")

    placed.removed(state)

    fresh = placed.restore()
    assert git_out(fresh, "rev-parse", "HEAD") == head
    assert git_out(fresh, "rev-parse", "refs/restored/heads/ticket") == head
    assert (fresh / "README").read_bytes() == b"tracked edit\n"
    assert (fresh / "docs/new plan.md").read_bytes() == b"\x00binary\xffnested untracked\n"
    assert not (fresh / "b.py").exists()
    assert os.access(fresh / "a.py", os.X_OK) and os.readlink(fresh / "link") == "README"


def test_uncommitted_work_alone_names_the_commit_it_applies_on(placed: Placed) -> None:
    placed.write("README", b"tracked edit\n")

    placed.removed()

    assert (placed.kept / worktrees.PATCH).read_text().startswith(f"HEAD {placed.start}\n")
    assert not (placed.kept / worktrees.BUNDLE).exists()
    assert (placed.restore() / "README").read_bytes() == b"tracked edit\n"


def test_other_branches_and_every_stash_come_back(placed: Placed) -> None:
    placed.git("switch", "-q", "-c", "wip")
    wip = placed.commit("wip.py")
    placed.git("checkout", "-q", "--detach", placed.start)
    for text in ("first", "second"):
        placed.write("README", text.encode())
        placed.git("stash", "-q")

    placed.removed()

    fresh = placed.restore()
    assert git_out(fresh, "rev-parse", "refs/restored/heads/wip") == wip
    assert {git_out(fresh, "show", f"refs/restored/orch-stash/{n}:README") for n in (0, 1)} == {
        "first", "second"}


def helper_commit(placed: Placed, helper: Path) -> str:
    placed.git("worktree", "add", "-q", "--detach", str(helper))
    (helper / "helper.py").write_text("committed in the helper\n")
    placed.git("add", "helper.py", cwd=helper)
    placed.git("commit", "-q", "-m", "helper", cwd=helper)
    return placed.git("rev-parse", "HEAD", cwd=helper)


def test_commits_only_a_detached_head_reaches_come_back(placed: Placed) -> None:
    placed.git("checkout", "-q", "--detach")
    head = placed.commit("a.py")
    inside = helper_commit(placed, placed.folder / ".helpers" / "one")
    outside = helper_commit(placed, placed.tmp / "helper")
    placed.write("README", b"stashed\n")
    placed.git("stash", "-q")
    assert placed.git("branch", "--contains", head, "--format=%(refname:short)").startswith("(HEAD")

    placed.removed()

    fresh = placed.restore()
    restored = {git_out(fresh, "rev-parse", f"refs/restored/orch-head/{n}") for n in (1, 2)}
    assert git_out(fresh, "rev-parse", "HEAD") == head and (fresh / "a.py").exists()
    assert restored == {inside, outside}
    assert git_out(fresh, "show", f"{outside}:helper.py") == "committed in the helper"
    assert git_out(fresh, "show", "refs/restored/orch-stash/0:README") == "stashed"


def test_a_commit_made_after_the_reflog_expired_is_not_taken_for_the_start(placed: Placed) -> None:
    placed.git("reflog", "expire", "--expire=now", "--all")
    head = placed.commit("a.py")

    placed.removed()

    assert git_out(placed.restore(), "rev-parse", "HEAD") == head


def test_staged_work_that_differs_from_the_file_is_kept_too(placed: Placed) -> None:
    placed.write("README", b"staged\n")
    placed.git("add", "README")
    placed.write("README", b"on disk\n")

    placed.removed()

    assert "+staged" in (placed.kept / worktrees.INDEX_PATCH).read_text()
    assert (placed.restore() / "README").read_bytes() == b"on disk\n"


def test_work_on_a_start_commit_no_branch_holds_any_more_comes_back(tmp_path: Path) -> None:
    placed = Placed(tmp_path)
    placed.git("update-ref", "-d", "refs/remotes/origin/main")
    placed.git("update-ref", "-d", "refs/remotes/origin/HEAD")
    placed.write("README", b"tracked edit\n")

    placed.removed()

    empty = tmp_path / "empty"
    placed.git("init", "-q", str(empty), cwd=tmp_path)
    placed.git("fetch", "-q", str(placed.kept / worktrees.BUNDLE), "HEAD", cwd=empty)
    assert git_out(empty, "rev-parse", "FETCH_HEAD") == placed.start


@pytest.mark.parametrize("setting", [
    ("diff.noprefix", "true"), ("diff.external", "true"), ("color.ui", "always"),
    ("diff.mnemonicPrefix", "true"), ("diff.context", "0"), ("diff.interHunkContext", "9"),
    ("diff.submodule", "log"), ("diff.renames", "copies"), ("diff.suppressBlankEmpty", "true"),
    ("diff.wsErrorHighlight", "all"), ("diff.algorithm", "patience"), ("diff.relative", "true"),
    ("core.quotePath", "false"),
])
def test_the_jobs_git_config_cannot_make_a_patch_that_does_not_apply(
    placed: Placed, setting: tuple[str, str]
) -> None:
    long = [b"line %d\n" % n if n % 3 else b"\n" for n in range(60)]
    placed.commit("long.txt", b"".join(long))
    placed.commit("old name.txt", b"renamed\n" * 20)
    submodule(placed)
    placed.git("config", *setting)
    placed.write("README", b"tracked edit\n")
    long[10:11], long[40] = [], b"edited\n"
    placed.write("long.txt", b"".join(long))
    placed.git("mv", "old name.txt", "new n\u00e4me.txt")
    placed.git("rm", "-q", "vendor/sub")

    placed.removed()

    fresh = placed.restore()
    assert (fresh / "README").read_bytes() == b"tracked edit\n"
    assert (fresh / "long.txt").read_bytes() == b"".join(long)
    assert (fresh / "new n\u00e4me.txt").read_bytes() == b"renamed\n" * 20
    assert not (fresh / "old name.txt").exists() and not (fresh / "vendor/sub").exists()


def test_an_edit_git_diff_does_not_show_comes_back(placed: Placed) -> None:
    placed.commit("b.py")
    placed.git("push", "-q", "origin", "HEAD:refs/heads/ticket")
    placed.git("update-index", "--skip-worktree", "README")
    placed.git("update-index", "--assume-unchanged", "b.py")
    placed.write("README", b"local edit\n")
    placed.write("b.py", b"local edit too\n")

    placed.removed()

    fresh = placed.restore()
    assert (fresh / "README").read_bytes() == b"local edit\n"
    assert (fresh / "b.py").read_bytes() == b"local edit too\n"


def test_names_that_are_not_utf8_come_back_and_do_not_stop_the_pass(placed: Placed) -> None:
    for branch in ("caf\udce9", "plain"):
        placed.git("switch", "-q", "-c", branch)
        placed.commit(f"docs/{branch}.md")
        placed.git("push", "-q", "origin", "HEAD:refs/heads/ticket")
    placed.git("switch", "-q", "caf\udce9")
    head = placed.commit("unpushed.py")
    placed.write("docs/caf\udce9.md", b"edited\n")
    placed.write("docs/na\udcefve.md", b"untracked\n")

    placed.removed()

    fresh = placed.restore()
    assert git_out(fresh, "rev-parse", "HEAD") == head
    assert (fresh / "docs/caf\udce9.md").read_bytes() == b"edited\n"
    assert (fresh / "docs/na\udcefve.md").read_bytes() == b"untracked\n"


def second_job(placed: Placed) -> Path:
    """Another finished job of the same bot, sorted after the first."""
    target = placed.runner.target
    placed.runner.target = replace(target, job_id="k")
    placed.runner.checkout()
    placed.runner.target = target
    database(placed.tmp, [(job_id, "t1", "failed", placed.ended) for job_id in ("j", "k")])
    return placed.root / "jobs" / "k"


def test_a_name_no_terminal_can_print_is_reported_without_stopping_the_pass(
    placed: Placed, capsys, monkeypatch: pytest.MonkeyPatch
) -> None:
    other = second_job(placed)
    placed.git("clone", "-q", placed.runner.url, str(placed.folder / "caf\udce9"))
    placed.write("caf\udce9/README", b"work in the nested clone\n")
    for path in (placed.root / "jobs").iterdir():
        age(path, placed.ended - 60)
    monkeypatch.setattr(job_cleanup.health, "load_machines", lambda _: machines(placed.tmp, "pc"))

    job_cleanup.main(["run", "--bot", "claude-bot", "--db", str(placed.tmp / "orch.db")],
                     transport=ShellTransport(placed.tmp))

    out = capsys.readouterr().out
    assert "kept j error: " in out and "caf\\udce9/ with its own work" in out
    assert placed.folder.is_dir() and not other.exists()


def test_an_unexpected_error_in_one_job_does_not_stop_the_others(
    placed: Placed, monkeypatch: pytest.MonkeyPatch
) -> None:
    other = second_job(placed)
    real = job_leftovers.save_work

    def broken(root: Path, job_id: str, folder: Path) -> None:
        if job_id == "j":
            raise UnicodeDecodeError("utf-8", b"\xe9", 0, 1, "unexpected end of data")
        real(root, job_id, folder)

    monkeypatch.setattr(job_leftovers, "save_work", broken)
    for _ in range(2):
        report = placed.clean_up()
        assert report.kept["j"].startswith("error: unexpected UnicodeDecodeError: ")
        assert placed.folder.is_dir() and not other.exists()


@pytest.mark.parametrize(("broken_jobs", "code"), [({"j", "k"}, 1), ({"j"}, 0)])
def test_an_unexpected_error_in_every_job_fails_the_pass_at_once(
    placed: Placed, capsys, monkeypatch: pytest.MonkeyPatch, broken_jobs: set[str], code: int
) -> None:
    placed.ended = wall_clock_days_ago(1)
    second_job(placed)
    real = job_leftovers.save_work

    def broken(root: Path, job_id: str, folder: Path) -> None:
        if job_id in broken_jobs:
            raise AttributeError("no such helper")
        real(root, job_id, folder)

    monkeypatch.setattr(job_leftovers, "save_work", broken)
    monkeypatch.setattr(job_cleanup.health, "load_machines", lambda _: machines(placed.tmp, "pc"))
    for path in (placed.root / "jobs").iterdir():
        age(path, placed.ended - 60)

    assert job_cleanup.main(["run", "--bot", "claude-bot", "--db", str(placed.tmp / "orch.db")],
                            transport=InProcessTransport(placed.root)) == code

    out = capsys.readouterr().out
    assert ("every job this pass tried failed: j: unexpected AttributeError: no such helper" in out) == bool(
        code), out


def test_a_known_kind_of_error_in_every_job_does_not_fail_the_pass_at_once(
    placed: Placed, capsys, monkeypatch: pytest.MonkeyPatch
) -> None:
    stopped_rebase(placed, monkeypatch)
    placed.ended = wall_clock_days_ago(1)
    for path in (placed.root / "jobs").iterdir():
        age(path, placed.ended - 60)
    db = database(placed.tmp, [("j", "t1", "failed", placed.ended)])
    monkeypatch.setattr(job_cleanup.health, "load_machines", lambda _: machines(placed.tmp, "pc"))

    assert job_cleanup.main(["run", "--bot", "claude-bot", "--db", str(db)],
                            transport=InProcessTransport(placed.root)) == 0


def submodule(placed: Placed) -> Path:
    """A submodule vendor/sub, cloned, committed and pushed with the job's branch."""
    origin = placed.tmp / "sub.git"
    placed.git("clone", "-q", "--bare", placed.runner.url, str(origin), cwd=placed.tmp)
    placed.git("-c", "protocol.file.allow=always", "submodule", "--quiet", "add",
               f"file://{origin}", "vendor/sub")
    placed.git("commit", "-q", "-m", "submodule")
    placed.git("push", "-q", "origin", "HEAD:refs/heads/ticket")
    return placed.folder / "vendor/sub"


def commit_in(placed: Placed, repository: Path) -> str:
    (repository / "inner.py").write_text("committed, never pushed\n")
    placed.git("add", "inner.py", cwd=repository)
    placed.git("commit", "-q", "-m", "inner", cwd=repository)
    return placed.git("rev-parse", "HEAD", cwd=repository)


def ignore(placed: Placed, *names: str) -> None:
    with (placed.folder / ".git/info/exclude").open("a") as exclude:
        exclude.writelines(f"{name}\n" for name in names)


def test_a_clean_submodule_and_clean_ignored_checkouts_do_not_hold_the_folder(placed: Placed) -> None:
    sub = submodule(placed)
    # Only the job's start commit names this submodule commit, as after a fetch by its id.
    for ref in placed.git("for-each-ref", "--format=%(refname)", "refs/remotes", "refs/heads",
                          cwd=sub).split():
        placed.git("checkout", "-q", "--detach", cwd=sub)
        placed.git("update-ref", "--no-deref", "-d", ref, cwd=sub)
    log = placed.folder / ".git/logs/HEAD"
    log.write_text(f"{'0' * 40} {git_out(placed.folder, 'rev-parse', 'HEAD')} T <t@x> 1 +0000\tcheckout\n")
    ignore(placed, "work/", ".claude/")
    unrelated = placed.tmp / "unrelated"
    placed.git("init", "-q", "-b", "main", str(unrelated), cwd=placed.tmp)
    commit_in(placed, unrelated)
    placed.git("clone", "-q", str(unrelated), str(placed.folder / "work/a"))
    placed.git("worktree", "add", "-q", "--detach", str(placed.folder / ".claude/worktrees/a"))
    placed.write("README", b"tracked edit\n")

    placed.removed()

    assert (placed.restore() / "README").read_bytes() == b"tracked edit\n"


def library(placed: Placed) -> str:
    """Another project's origin: its tag v1 and its ref refs/pull/1/head are on no branch."""
    origin = placed.tmp / "library"
    placed.git("init", "-q", "-b", "main", str(origin), cwd=placed.tmp)
    commit_in(placed, origin)
    for ref, name in (("refs/tags/v1", "release"), ("refs/pull/1/head", "pull")):
        placed.git("checkout", "-q", "--detach", "main", cwd=origin)
        (origin / "inner.py").write_text(name)
        placed.git("commit", "-q", "-am", name, cwd=origin)
        placed.git("update-ref", ref, "HEAD", cwd=origin)
    placed.git("checkout", "-q", "main", cwd=origin)
    placed.git("config", "uploadpack.allowAnySHA1InWant", "true", cwd=origin)
    return f"file://{origin}"


def shallow_tag(placed: Placed, clone: Path) -> None:
    placed.git("clone", "-q", "--depth", "1", "--branch", "v1", library(placed), str(clone))


def tag_off_any_branch(placed: Placed, clone: Path) -> None:
    placed.git("clone", "-q", library(placed), str(clone))
    placed.git("checkout", "-q", "v1", cwd=clone)


def fetched_ref(placed: Placed, clone: Path) -> None:
    placed.git("init", "-q", str(clone))
    placed.git("remote", "add", "origin", library(placed), cwd=clone)
    placed.git("fetch", "-q", "--depth", "1", "origin", "refs/pull/1/head", cwd=clone)
    placed.git("checkout", "-q", "FETCH_HEAD", cwd=clone)


def ref_fetched_into_a_clone(placed: Placed, clone: Path) -> None:
    placed.git("clone", "-q", library(placed), str(clone))
    placed.git("fetch", "-q", "--depth", "1", "origin", "refs/pull/1/head", cwd=clone)
    placed.git("checkout", "-q", "FETCH_HEAD", cwd=clone)


def fixture_with_a_commit(placed: Placed, clone: Path) -> None:
    placed.git("init", "-q", str(clone))
    commit_in(placed, clone)
    (clone / "inner.py").write_text("edited\n")


def fixture_without_a_commit(placed: Placed, clone: Path) -> None:
    placed.git("init", "-q", str(clone))
    placed.git("remote", "add", "origin", library(placed), cwd=clone)
    (clone / "staged.py").write_text("staged\n")
    placed.git("add", "staged.py", cwd=clone)


def empty_git_folder(placed: Placed, clone: Path) -> None:
    (clone / ".git").mkdir(parents=True)


CLONES = [shallow_tag, tag_off_any_branch, fetched_ref, ref_fetched_into_a_clone]


@pytest.mark.parametrize("make", [*CLONES, fixture_with_a_commit, fixture_without_a_commit, empty_git_folder])
def test_an_ordinary_checkout_under_an_ignored_path_does_not_hold_the_folder(
    placed: Placed, make: Callable[[Placed, Path], None]
) -> None:
    ignore(placed, "_deps/")
    clone = placed.folder / "_deps/lib-src"
    make(placed, clone)
    (clone / "lib.egg-info").mkdir()
    (clone / "lib.egg-info/PKG-INFO").write_text("built, not ignored by the clone\n")

    placed.removed()

    assert not placed.kept.joinpath(worktrees.PATCH).exists()


@pytest.mark.parametrize("make", CLONES)
@pytest.mark.parametrize("work", ["commit", "edit", "staged", "stash"])
def test_work_in_a_clone_under_an_ignored_path_holds_the_folder(
    placed: Placed, make: Callable[[Placed, Path], None], work: str
) -> None:
    ignore(placed, "_deps/")
    clone = placed.folder / "_deps/lib-src"
    make(placed, clone)
    if work == "commit":
        commit_in(placed, clone)
    else:
        (clone / "inner.py").write_text("edited\n")
    if work == "staged":
        placed.git("add", "inner.py", cwd=clone)
        (clone / "inner.py").write_text(git_out(clone, "show", "HEAD:inner.py"))
    if work == "stash":
        placed.git("stash", "-q", cwd=clone)

    why = "unpushed commits" if work in ("commit", "stash") else "uncommitted changes"
    placed.still_there(f"nested git repository _deps/lib-src/ with its own work: {why}")


def test_a_first_commit_never_pushed_from_an_ignored_repository_holds_the_folder(placed: Placed) -> None:
    ignore(placed, "_deps/")
    clone = placed.folder / "_deps/new"
    placed.git("init", "-q", str(clone))
    commit_in(placed, clone)
    placed.git("remote", "add", "origin", library(placed), cwd=clone)

    placed.still_there("nested git repository _deps/new/ with its own work: unpushed commits")


def test_an_ignored_clone_is_judged_with_its_own_submodule_and_inside_a_submodule(placed: Placed) -> None:
    sub = submodule(placed)
    placed.git("config", "protocol.file.allow", "always")
    with Path(placed.git("rev-parse", "--path-format=absolute", "--git-path", "info/exclude", cwd=sub)).open(
            "a") as exclude:
        exclude.write("_deps/\n")
    clone = sub / "_deps/lib-src"
    shallow_tag(placed, clone)
    placed.git("-c", "protocol.file.allow=always", "submodule", "--quiet", "add", placed.runner.url,
               "third", cwd=clone)
    placed.git("reset", "-q", "--hard", cwd=clone)
    assert (clone / "third/.git").exists()
    (clone / "third/new.o").write_text("built\n")

    placed.removed()


def test_untracked_files_in_a_linked_worktree_under_an_ignored_path_hold_the_folder(placed: Placed) -> None:
    ignore(placed, ".claude/")
    helper = placed.folder / ".claude/worktrees/x"
    placed.git("worktree", "add", "-q", "--detach", str(helper))
    (helper / "new.py").write_text("never committed\n")

    placed.still_there("nested git repository .claude/worktrees/x/ with its own work: uncommitted changes")


def test_ignored_build_output_in_a_submodule_does_not_hold_the_folder(placed: Placed) -> None:
    sub = submodule(placed)
    (sub / ".gitignore").write_text("*.o\n")
    placed.git("add", ".gitignore", cwd=sub)
    placed.git("commit", "-q", "-m", "ignore", cwd=sub)
    placed.git("push", "-q", "origin", "HEAD:refs/heads/main", cwd=sub)
    placed.git("commit", "-q", "-am", "bump")
    placed.git("push", "-q", "origin", "HEAD:refs/heads/ticket")
    (sub / "lib.o").write_text("built\n")

    placed.removed()


def shallow_submodule(placed: Placed) -> Path:
    """vendor/sub fetched with --depth 1 at a commit that is not the tip of its remote."""
    sub = submodule(placed)
    placed.git("commit", "-q", "--allow-empty", "-m", "newer", cwd=sub)
    placed.git("push", "-q", "origin", "HEAD:refs/heads/main", cwd=sub)
    placed.git("submodule", "--quiet", "deinit", "-f", "vendor/sub")
    shutil.rmtree(placed.folder / ".git/modules/vendor/sub")
    origin = placed.tmp / "sub.git"
    placed.git("config", "uploadpack.allowAnySHA1InWant", "true", cwd=origin)
    placed.git("-c", "protocol.file.allow=always", "submodule", "--quiet", "update", "--init",
               "--depth", "1", "vendor/sub")
    # The job started before the submodule was added.
    log = placed.folder / ".git/logs/HEAD"
    log.write_text(log.read_text().splitlines(keepends=True)[0])
    return sub


@pytest.mark.parametrize("removed", [False, True])
def test_a_shallow_submodule_does_not_hold_the_folder(placed: Placed, removed: bool) -> None:
    sub = shallow_submodule(placed)
    assert (placed.folder / ".git/modules/vendor/sub/shallow").exists()
    assert placed.git("rev-list", "--all", "--not", "--remotes", cwd=sub)
    if removed:
        placed.git("rm", "-q", "vendor/sub")
        placed.git("commit", "-q", "-m", "remove")
        placed.git("push", "-q", "origin", "HEAD:refs/heads/ticket")

    placed.removed()


@pytest.mark.parametrize("removed", [False, True])
def test_a_commit_made_in_a_shallow_submodule_holds_the_folder(placed: Placed, removed: bool) -> None:
    commit_in(placed, shallow_submodule(placed))
    if removed:
        placed.git("commit", "-q", "-am", "bump")
        placed.git("rm", "-q", "vendor/sub")
        placed.git("commit", "-q", "-m", "remove")
        placed.git("push", "-q", "origin", "HEAD:refs/heads/ticket")

    placed.still_there("work in a removed submodule" if removed else "with its own work: unpushed commits")


def merged_bump(placed: Placed) -> Path:
    """The job's branch merged a bump of vendor/sub, whose checkout is still at the commit before it."""
    sub = submodule(placed)
    before = git_out(sub, "rev-parse", "HEAD")
    commit_in(placed, sub)
    placed.git("push", "-q", "origin", "HEAD:refs/heads/main", cwd=sub)
    placed.git("switch", "-q", "-c", "bump")
    placed.git("commit", "-q", "-am", "bump")
    placed.git("checkout", "-q", "--detach", "HEAD~1")
    placed.commit("own.py")
    placed.git("merge", "-q", "--no-edit", "bump")
    placed.git("push", "-q", "origin", "HEAD:refs/heads/ticket")
    placed.git("branch", "-q", "-D", "bump")
    placed.git("checkout", "-q", "--detach", before, cwd=sub)
    assert placed.git("status", "--porcelain") == "M vendor/sub"
    return sub


@pytest.mark.parametrize("edited", [False, True])
def test_a_submodule_not_updated_after_a_merged_bump_does_not_hold_the_folder(
    placed: Placed, edited: bool
) -> None:
    merged_bump(placed)
    if edited:
        placed.write("README", b"tracked edit\n")

    placed.removed()

    assert placed.kept.joinpath(worktrees.PATCH).exists() is edited
    if edited:
        assert b"vendor/sub" not in (placed.kept / worktrees.PATCH).read_bytes()
        assert (placed.restore() / "README").read_bytes() == b"tracked edit\n"


def test_a_large_edit_beside_a_submodule_not_updated_is_measured(
    placed: Placed, monkeypatch: pytest.MonkeyPatch
) -> None:
    merged_bump(placed)
    monkeypatch.setattr(worktrees, "MAX_SAVED_BYTES", 1000)
    placed.write("README", b"tracked edit\n" * 100)

    placed.still_there("bytes of unsaved files, over 1000")


def test_an_edit_in_a_submodule_not_updated_after_a_bump_holds_the_folder(placed: Placed) -> None:
    (merged_bump(placed) / "README").write_text("edited in the submodule\n")

    placed.still_there("nested git repository vendor/sub/ with its own work: uncommitted changes")


def test_a_submodule_staged_back_to_the_commit_before_a_bump_holds_the_folder(placed: Placed) -> None:
    merged_bump(placed)
    placed.git("add", "vendor/sub")

    placed.still_there("work in a submodule")


def test_commits_in_an_ignored_worktree_come_back(placed: Placed) -> None:
    ignore(placed, ".claude/")
    head = helper_commit(placed, placed.folder / ".claude/worktrees/a")

    placed.removed()

    assert git_out(placed.restore(), "show", f"{head}:helper.py") == "committed in the helper"


def test_a_clean_helper_worktrees_files_are_not_copied_into_the_patch(placed: Placed) -> None:
    placed.git("worktree", "add", "-q", "--detach", str(placed.folder / ".helpers" / "one"))
    placed.write("docs/plan.md", b"plan\n")

    placed.removed()

    assert b".helpers" not in (placed.kept / worktrees.PATCH).read_bytes()
    assert (placed.restore() / "docs/plan.md").read_bytes() == b"plan\n"


def push_all(placed: Placed) -> None:
    placed.git("switch", "-q", "-c", "ticket")
    placed.commit("a.py")
    placed.git("push", "-q", "origin", "ticket")


def untouched(placed: Placed) -> None:
    pass


@pytest.mark.parametrize("ended", [push_all, untouched])
def test_a_job_with_nothing_unpushed_archives_no_work(
    placed: Placed, ended: Callable[[Placed], None]
) -> None:
    ended(placed)
    placed.write("handoff.md", b"the handoff\n")
    placed.write("node_modules/pkg/index.js", b"cache\n")
    placed.write("interrogate-a/notes.md", b"scratch\n")

    placed.removed("done")

    assert [name for name in files_under(placed.kept) if ".orch-worker" not in name] == [
        "j.launched", "j/handoff.md", "kept.json"]
    assert json.loads((placed.kept / "kept.json").read_text())["loose_work"] is False


def test_a_loose_file_beside_the_handoff_is_saved_work(placed: Placed) -> None:
    placed.write("handoff.md", b"the handoff\n")
    placed.write("handoff.md.notes", b"loose\n")

    placed.removed()

    assert json.loads((placed.kept / "kept.json").read_text())["loose_work"] is True


def test_a_top_level_untracked_file_is_moved_once_and_not_copied_into_the_patch(placed: Placed) -> None:
    placed.write("notes.md", b"loose\n")
    placed.write("README", b"tracked edit\n")

    placed.removed()

    assert (placed.kept / "j" / "notes.md").read_bytes() == b"loose\n"
    assert b"loose" not in (placed.kept / worktrees.PATCH).read_bytes()


def test_secrets_stay_out_when_ignored_and_private_when_saved(placed: Placed) -> None:
    placed.write("app/.gitignore", b".env\n")
    placed.write("app/.env", b"TOKEN=ignored-value\n")
    placed.write("other/.env", b"TOKEN=not-ignored-value\n")
    placed.commit("a.py")

    placed.removed()

    saved = [placed.kept / worktrees.PATCH, placed.kept / worktrees.BUNDLE]
    assert {stat.S_IMODE(path.stat().st_mode) for path in saved} == {0o600}
    patch = saved[0].read_bytes()
    assert b"ignored-value" in patch and b"TOKEN=ignored-value" not in patch


def test_the_bundle_holds_only_what_origin_lacks(tmp_path: Path) -> None:
    placed = Placed(tmp_path)
    placed.git("switch", "-q", "-c", "ticket")
    placed.commit("big.bin", os.urandom(2 << 20))
    placed.git("push", "-q", "origin", "ticket")
    placed.commit("small.py")

    placed.removed()

    assert (placed.kept / worktrees.BUNDLE).stat().st_size < 64 << 10
    assert (placed.restore() / "small.py").exists()


def too_big(placed: Placed, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(worktrees, "MAX_SAVED_BYTES", 1000)
    for n in range(20):
        placed.write(f"data/{n}.bin", os.urandom(100))


def too_big_commits(placed: Placed, monkeypatch: pytest.MonkeyPatch) -> None:
    placed.write("README", b"tracked edit\n")
    placed.commit("big.bin", os.urandom(200_000))
    monkeypatch.setattr(worktrees, "MAX_SAVED_BYTES", 100_000)


def too_big_deletion(placed: Placed, monkeypatch: pytest.MonkeyPatch) -> None:
    placed.commit("big.bin", os.urandom(200_000))
    placed.git("push", "-q", "origin", "HEAD:refs/heads/ticket")
    (placed.folder / "big.bin").unlink()
    monkeypatch.setattr(worktrees, "MAX_SAVED_BYTES", 100_000)


def stopped_rebase(placed: Placed, _monkeypatch: pytest.MonkeyPatch) -> None:
    placed.git("switch", "-q", "-c", "ticket")
    placed.commit("a.py", b"one side\n")
    placed.git("checkout", "-q", "--detach", placed.start)
    placed.commit("a.py", b"other side\n")
    with pytest.raises(subprocess.CalledProcessError):
        placed.git("rebase", "-q", "ticket")
    placed.write("a.py", b"resolved\n")
    placed.git("add", "a.py")


def archive_is_a_symlink(placed: Placed, _monkeypatch: pytest.MonkeyPatch) -> None:
    placed.commit("a.py")
    placed.kept.parent.mkdir()
    (placed.tmp / "elsewhere").mkdir()
    placed.kept.symlink_to(placed.tmp / "elsewhere")


def archive_folder_is_a_symlink(placed: Placed, _monkeypatch: pytest.MonkeyPatch) -> None:
    placed.commit("a.py")
    placed.kept.mkdir(parents=True)
    (placed.tmp / "elsewhere").mkdir()
    (placed.kept / "j").symlink_to(placed.tmp / "elsewhere")


def nested_repository(placed: Placed, _monkeypatch: pytest.MonkeyPatch) -> None:
    nested = placed.folder / "vendor" / "tool"
    placed.git("clone", "-q", placed.runner.url, str(nested))
    (nested / "README").write_text("work in the nested clone\n")


def full_disk(placed: Placed, monkeypatch: pytest.MonkeyPatch) -> None:
    placed.commit("a.py")
    placed.write("README", b"tracked edit\n")

    def refuse(_dest: Path, name: str, _write: object) -> None:
        raise OSError(28, f"No space left on device: {name}")

    monkeypatch.setattr(worktrees, "_save_kept", refuse)


def unreadable_repository(placed: Placed, _monkeypatch: pytest.MonkeyPatch) -> None:
    placed.git("init", "-q", str(placed.root), cwd=placed.root)  # git must not fall back to this one
    (placed.folder / ".git" / "HEAD").unlink()


def lfs_objects(placed: Placed, _monkeypatch: pytest.MonkeyPatch) -> None:
    placed.commit("a.py")
    placed.write(".git/lfs/objects/ab/cd/abcd", b"large file content\n")


def new_lfs_file(placed: Placed, monkeypatch: pytest.MonkeyPatch) -> None:
    """Stands in for git LFS: the clean filter stores the content and gives git a pointer."""
    lfs = placed.tmp / "lfs-bin" / "git-lfs"
    lfs.parent.mkdir()
    lfs.write_text('#!/bin/sh\nd=$(git rev-parse --absolute-git-dir)/lfs/objects/ab/cd\nmkdir -p "$d"\n'
                   'cat > "$d/abcd"\necho "version https://git-lfs.github.com/spec/v1"\n')
    lfs.chmod(0o755)
    monkeypatch.setenv("PATH", f"{lfs.parent}:{os.environ['PATH']}")
    placed.write(".gitattributes", b"*.bin filter=lfs\n")
    placed.git("config", "filter.lfs.clean", "git-lfs clean -- %f")
    placed.write("data/new.bin", b"large file content\n")


def pushed_submodule_bump(placed: Placed, _monkeypatch: pytest.MonkeyPatch) -> None:
    commit_in(placed, submodule(placed))
    placed.git("commit", "-q", "-am", "bump")
    placed.git("push", "-q", "origin", "HEAD:refs/heads/ticket")


def submodule_stash(placed: Placed, _monkeypatch: pytest.MonkeyPatch) -> None:
    sub = submodule(placed)
    (sub / "README").write_text("stashed in the submodule\n")
    placed.git("stash", "-q", cwd=sub)


def ignored_submodule_edit(placed: Placed, _monkeypatch: pytest.MonkeyPatch) -> None:
    (submodule(placed) / "README").write_text("edited in the submodule\n")
    placed.git("config", "submodule.vendor/sub.ignore", "all")


def ignored_submodule_bump(placed: Placed, _monkeypatch: pytest.MonkeyPatch) -> None:
    sub = submodule(placed)
    commit_in(placed, sub)
    placed.git("push", "-q", "origin", "HEAD:refs/heads/ticket", cwd=sub)
    placed.git("config", "diff.ignoreSubmodules", "all")


def removed_submodule_commit(placed: Placed, _monkeypatch: pytest.MonkeyPatch) -> None:
    commit_in(placed, submodule(placed))
    placed.git("commit", "-q", "-am", "bump")
    placed.git("rm", "-q", "vendor/sub")
    placed.git("commit", "-q", "-m", "remove")
    placed.git("push", "-q", "origin", "HEAD:refs/heads/ticket")


def edited_ignored_worktree(placed: Placed, _monkeypatch: pytest.MonkeyPatch) -> None:
    ignore(placed, ".claude/")
    helper = placed.folder / ".claude/worktrees/a"
    placed.git("worktree", "add", "-q", "--detach", str(helper))
    (helper / "README").write_text("edited in the worktree\n")


def unpushed_ignored_clone(placed: Placed, _monkeypatch: pytest.MonkeyPatch) -> None:
    ignore(placed, "work/")
    clone = placed.folder / "work/a"
    placed.git("clone", "-q", placed.runner.url, str(clone))
    commit_in(placed, clone)


def ignored_worktree_of_an_ignored_clone(placed: Placed, _monkeypatch: pytest.MonkeyPatch) -> None:
    ignore(placed, "work/")
    placed.git("clone", "-q", placed.runner.url, str(placed.folder / "work/a"))
    helper = placed.folder / "work/b"
    placed.git("worktree", "add", "-q", "--detach", str(helper), cwd=placed.folder / "work/a")
    (helper / "README").write_text("edited in the worktree\n")


def unborn_with_files(placed: Placed, _monkeypatch: pytest.MonkeyPatch) -> None:
    placed.write("docs/plan.md", b"plan\n")
    placed.git("symbolic-ref", "HEAD", "refs/heads/unborn")


UNSAVABLE = {
    too_big: "over 1000",
    too_big_commits: "over 100000",
    too_big_deletion: "over 100000",
    archive_is_a_symlink: "is a symlink",
    archive_folder_is_a_symlink: "is a symlink",
    stopped_rebase: "a git operation in progress",
    nested_repository: "nested git repository vendor/tool/",
    full_disk: "No space left on device",
    unreadable_repository: "git rev-parse failed",
    lfs_objects: "git LFS objects",
    new_lfs_file: "git LFS objects",
    pushed_submodule_bump: "nested git repository vendor/sub/ with its own work: unpushed commits",
    submodule_stash: "nested git repository vendor/sub/ with its own work: unpushed commits",
    ignored_submodule_edit: "nested git repository vendor/sub/ with its own work: uncommitted changes",
    ignored_submodule_bump: "work in a submodule",
    removed_submodule_commit: "work in a removed submodule modules/vendor/sub",
    edited_ignored_worktree: "nested git repository .claude/worktrees/a/ with its own work: uncommitted",
    unpushed_ignored_clone: "nested git repository work/a/ with its own work: unpushed commits",
    ignored_worktree_of_an_ignored_clone: "nested git repository work/b/ with its own work: uncommitted",
    unborn_with_files: "git rev-parse failed",
}


@pytest.mark.parametrize("make", UNSAVABLE)
def test_work_that_cannot_be_saved_keeps_the_whole_folder_every_pass(
    placed: Placed, monkeypatch: pytest.MonkeyPatch,
    make: Callable[[Placed, pytest.MonkeyPatch], None],
) -> None:
    make(placed, monkeypatch)
    before = {name: (placed.folder / name).read_bytes() for name in files_under(placed.folder)
              if not name.startswith(".git/")}

    placed.still_there(UNSAVABLE[make])
    placed.still_there(UNSAVABLE[make])

    assert {name: (placed.folder / name).read_bytes() for name in before} == before
    assert not files_under(placed.kept), "nothing half saved, and nothing beyond a symlink"


@pytest.mark.parametrize(("days", "code"), [(2, 0), (4, 1)])
def test_a_folder_that_cannot_be_saved_fails_the_pass_after_three_days(
    placed: Placed, capsys, monkeypatch: pytest.MonkeyPatch, days: float, code: int
) -> None:
    stopped_rebase(placed, monkeypatch)
    placed.ended = wall_clock_days_ago(days)
    for path in (placed.root / "jobs").iterdir():
        age(path, placed.ended - 60)
    db = database(placed.tmp, [("j", "t1", "failed", placed.ended)])
    monkeypatch.setattr(job_cleanup.health, "load_machines", lambda _: machines(placed.tmp, "pc"))

    assert job_cleanup.main(["run", "--bot", "claude-bot", "--db", str(db)],
                            transport=ShellTransport(placed.tmp)) == code

    out = capsys.readouterr().out
    assert f"kept j error: {placed.folder} has a git operation in progress" in out
    failed = re.escape(f"orch cleanup run: failed: pc claude-bot {placed.folder} not cleaned up 3 days after"
                       f" its job finished, save or delete it by hand: {placed.folder} has a git operation")
    assert bool(re.match(failed, out.splitlines()[-1])) == bool(code), out
    assert placed.folder.is_dir()


def test_a_save_that_stops_partway_leaves_nothing_that_counts_as_saved(
    placed: Placed, monkeypatch: pytest.MonkeyPatch
) -> None:
    placed.commit("a.py")
    placed.write("README", b"tracked edit\n")
    real = Path.write_bytes

    def half(path: Path, data: bytes) -> int:
        real(path, data[:len(data) // 2])
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(Path, "write_bytes", half)
    placed.still_there("No space left on device")
    monkeypatch.setattr(Path, "write_bytes", real)
    assert list(placed.kept.iterdir()) == []

    placed.kept.joinpath(f".{worktrees.BUNDLE}.tmp").write_bytes(b"half a bundle of a killed pass")
    placed.removed()

    assert sorted(path.name for path in placed.kept.iterdir() if path.is_file()) == [
        "j.launched", job_leftovers.KEPT_JSON, worktrees.BUNDLE, worktrees.PATCH]
    assert (placed.restore() / "README").read_bytes() == b"tracked edit\n"


def test_a_symlink_in_place_of_a_saved_file_is_not_taken_for_it(placed: Placed) -> None:
    placed.write("README", b"tracked edit\n")
    index = worktrees._patches(placed.folder, lambda _index: None)
    elsewhere = placed.tmp / "elsewhere"
    elsewhere.write_bytes(f"HEAD {placed.start}\n\n".encode() + index[0])
    placed.kept.mkdir(parents=True)
    (placed.kept / worktrees.PATCH).symlink_to(elsewhere)

    placed.removed()

    saved = placed.kept / f"{worktrees.PATCH}.1"
    assert saved.is_file() and saved.read_bytes() == elsewhere.read_bytes()


def test_a_pass_after_a_failed_save_saves_the_work_once(
    placed: Placed, monkeypatch: pytest.MonkeyPatch
) -> None:
    placed.commit("a.py")
    placed.write("README", b"tracked edit\n")
    real = worktrees._bundle_all

    def fail(*_args: object, **_kwargs: object) -> None:
        raise worktrees.WorktreeError("git bundle failed: TimeoutExpired")

    monkeypatch.setattr(worktrees, "_bundle_all", fail)
    placed.still_there("git bundle failed")
    monkeypatch.setattr(worktrees, "_bundle_all", real)

    placed.removed()

    saved = [path.name for path in placed.kept.iterdir() if "patch" in path.name or "bundle" in path.name]
    assert sorted(saved) == [worktrees.BUNDLE, worktrees.PATCH]
    assert (placed.restore() / "README").read_bytes() == b"tracked edit\n"


def test_a_clean_helper_worktree_does_not_hold_the_folder(placed: Placed) -> None:
    placed.git("worktree", "add", "-q", "--detach", str(placed.folder / ".helpers" / "one"))

    placed.removed("done")


def test_a_checkout_that_failed_before_its_first_commit_is_removed(placed: Placed) -> None:
    for name in ("README", ".git/index"):
        (placed.folder / name).unlink()
    placed.git("symbolic-ref", "HEAD", "refs/heads/unborn")

    placed.removed()


def test_an_uninitialised_submodule_does_not_hold_the_folder(placed: Placed) -> None:
    placed.git("update-index", "--add", "--cacheinfo", f"160000,{placed.start},vendor/sub")
    (placed.folder / "vendor/sub").mkdir(parents=True)
    placed.git("commit", "-q", "-m", "submodule")
    placed.git("push", "-q", "origin", "HEAD:refs/heads/ticket")
    placed.write("README", b"tracked edit\n")

    placed.removed()

    assert (placed.restore() / "README").read_bytes() == b"tracked edit\n"


def test_saved_work_outlives_the_day_and_the_newest_fifteen_then_goes(placed: Placed) -> None:
    placed.commit("a.py")
    placed.removed()
    logs = [f"later{n}" for n in range(job_leftovers.KEPT_KEEP + 1)]
    recent_archives(placed.root, logs)
    bot = (frozenset({"j", *logs}),)

    now = time.time()
    pruned, _ = job_leftovers.prune_kept(placed.root, now=now, bots=bot)
    assert set(pruned) == {logs[0]}
    job_leftovers.prune_kept(placed.root, now=now + job_leftovers.KEPT_MAX_AGE_SECONDS + 60, bots=bot)
    assert kept_ids(placed.root) == ["j"]
    job_leftovers.prune_kept(placed.root, now=now + 60, bots=bot, keep=0, max_age=0)
    assert (placed.kept / worktrees.BUNDLE).exists()

    job_leftovers.prune_kept(placed.root, now=now + job_leftovers.WORK_MAX_AGE_SECONDS + 60, bots=bot)
    assert kept_ids(placed.root) == []


@pytest.mark.parametrize("setting", ["core.hooksPath", "core.fsmonitor", "diff.external", "gpg.program"])
def test_saving_a_jobs_work_runs_no_program_its_checkout_names(placed: Placed, setting: str) -> None:
    placed.commit("a.py")
    placed.write("README", b"stashed\n")
    placed.git("stash", "-q")
    placed.write("README", b"edited\n")
    placed.write("new.py", b"never committed\n")
    ran, program = placed.tmp / "ran", placed.tmp / "program"
    program.write_text(f"#!/bin/sh\necho ran >> '{ran}'\n")
    program.chmod(0o755)
    value = program
    if setting == "core.hooksPath":
        value = placed.tmp / "hooks"
        value.mkdir()
        for name in ("reference-transaction", "post-index-change"):
            (value / name).symlink_to(program)
    if setting == "gpg.program":
        placed.git("config", "log.showSignature", "true")
    placed.git("config", setting, str(value))

    placed.removed()

    assert not ran.exists()
    assert (placed.kept / worktrees.BUNDLE).exists() and (placed.kept / worktrees.PATCH).exists()


def work_archive(root: Path, job_id: str, age_seconds: float, size: int = 0) -> Path:
    archive = kept_archive(root, job_id, time.time() - age_seconds)
    (archive / worktrees.BUNDLE).write_bytes(b"x" * (size or 1))
    return archive


def test_over_fifty_archives_with_saved_work_the_oldest_go_and_are_named(
    placed: Placed, capsys, monkeypatch: pytest.MonkeyPatch
) -> None:
    ids = [f"w{n:02d}" for n in range(job_leftovers.WORK_KEEP + 1)]
    for n, job_id in enumerate(reversed(ids)):
        work_archive(placed.root, job_id, 60 * (n + 1))
    kept_archive(placed.root, "log", time.time() - 7200)
    work_archive(placed.root, "theirs", 6 * DAY)
    placed.commit("a.py")
    for path in (placed.root / "jobs").iterdir():
        age(path, OLD - 60)
    db = database(placed.tmp, [(job_id, "t1", "done", OLD) for job_id in ("j", "log", "theirs", *ids)],
                  recipients={"theirs": "codex"})
    monkeypatch.setattr(job_cleanup.health, "load_machines", lambda _: machines(placed.tmp, "pc"))

    code, out = cleanup(["run", "--backlog", "--db", str(db)], ShellTransport(placed.tmp), capsys)

    assert code == 0, out
    assert kept_ids(placed.root) == sorted(["j", "log", "theirs", *ids[2:]]), out
    for dropped in ids[:2]:
        assert f"jobs-kept/{dropped} (its saved work, over the limit) " in out


def loose_archive(root: Path, job_id: str, age_seconds: float, size: int = 0) -> None:
    archive = kept_archive(root, job_id, time.time() - age_seconds)
    (archive / "notes.bin").write_bytes(b"x" * size)
    record = archive / "kept.json"
    record.write_text(json.dumps({**json.loads(record.read_text()), "loose_work": True}))


def test_archives_with_only_loose_files_go_before_an_older_one_with_a_bundle(tmp_path: Path) -> None:
    work_archive(tmp_path, "bundle", 3 * DAY)
    loose = [f"l{n:02d}" for n in range(job_leftovers.WORK_KEEP)]
    for n, job_id in enumerate(loose):
        loose_archive(tmp_path, job_id, 60 * (n + 1))

    job_leftovers.prune_kept(tmp_path, now=time.time(), bots=(frozenset({"bundle", *loose}),))

    assert kept_ids(tmp_path) == sorted(["bundle", *loose[:-1]])


def test_the_newest_archive_stays_when_it_has_only_loose_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(job_leftovers, "WORK_MAX_BYTES", 250_000)
    loose_archive(tmp_path, "newest", 60, size=50_000)
    loose_archive(tmp_path, "loose", 120, size=50_000)
    for n, job_id in enumerate(["bundle1", "bundle2"]):
        work_archive(tmp_path, job_id, 180 + 60 * n, size=80_000)

    job_leftovers.prune_kept(
        tmp_path, now=time.time(), bots=(frozenset({"newest", "loose", "bundle1", "bundle2"}),))

    assert kept_ids(tmp_path) == ["bundle1", "bundle2", "newest"]


@pytest.mark.parametrize("staged", [False, True])
def test_a_handoff_in_a_patch_is_no_saved_work(placed: Placed, staged: bool) -> None:
    placed.write("handoff.md", b"the handoff\ndiff --git a/x b/x\n")
    if staged:
        placed.git("add", "-A")
    placed.removed()
    assert (placed.kept / worktrees.PATCH).exists() is staged
    assert not job_leftovers._holds_work(placed.kept)


def test_a_patch_with_more_than_the_handoff_is_saved_work(placed: Placed) -> None:
    placed.write("handoff.md", b"the handoff\n")
    placed.write("README", b"an edit\n")
    placed.git("add", "-A")
    placed.removed()
    assert job_leftovers._holds_work(placed.kept)


def test_over_the_byte_limit_the_oldest_go_but_never_the_newest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for n, job_id in enumerate(["newest", "middle", "oldest"]):
        work_archive(tmp_path, job_id, 60 * (n + 1), size=100_000)
    bot = (frozenset({"newest", "middle", "oldest"}),)
    dropped: set[str] = set()

    monkeypatch.setattr(job_leftovers, "WORK_MAX_BYTES", 250_000)
    dry, _ = job_leftovers.prune_kept(tmp_path, now=time.time(), bots=bot, dry_run=True)
    assert set(dry) == {"oldest"} and len(kept_ids(tmp_path)) == 3
    job_leftovers.prune_kept(tmp_path, now=time.time(), bots=bot, over_cap=dropped)
    assert (kept_ids(tmp_path), dropped) == (["middle", "newest"], {"oldest"})

    monkeypatch.setattr(job_leftovers, "WORK_MAX_BYTES", 1)
    job_leftovers.prune_kept(tmp_path, now=time.time(), bots=bot, saved=frozenset({"middle", "newest"}))
    assert kept_ids(tmp_path) == ["middle", "newest"], "one pass saved both"
    job_leftovers.prune_kept(tmp_path, now=time.time(), owned=bot[0])
    assert kept_ids(tmp_path) == ["newest"]


def test_an_archive_over_the_limit_by_itself_does_not_push_out_the_small_ones(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(job_leftovers, "WORK_MAX_BYTES", 250_000)
    sizes = {"small1": 50_000, "huge1": 400_000, "small2": 50_000, "small3": 50_000}
    for n, (job_id, size) in enumerate(sizes.items()):
        work_archive(tmp_path, job_id, 60 * (n + 2), size=size)
    bot = (frozenset({"huge0", *sizes}),)

    assert set(job_leftovers.prune_kept(tmp_path, now=time.time(), bots=bot)[0]) == {"huge1"}
    work_archive(tmp_path, "huge0", 60, size=400_000)
    assert job_leftovers.prune_kept(tmp_path, now=time.time(), bots=bot) == ({}, {})
    assert kept_ids(tmp_path) == ["huge0", "small1", "small2", "small3"]


@pytest.mark.parametrize(("name", "days"), [("newmodule.py", 7), (".env", 1)])
def test_a_new_top_level_file_git_does_not_ignore_is_kept_the_week(
    placed: Placed, name: str, days: int
) -> None:
    ignore(placed, ".env")
    placed.write(name, b"never committed\n")
    placed.write(".orch-worker.pid", b"1\n")

    placed.removed()

    now = time.time()
    job_leftovers.prune_kept(placed.root, now=now + days * DAY - 60)
    assert (placed.kept / "j" / name).read_bytes() == b"never committed\n"
    job_leftovers.prune_kept(placed.root, now=now + days * DAY + 60)
    assert kept_ids(placed.root) == []


def test_a_new_file_moved_by_a_pass_that_crashed_is_kept_the_week(
    placed: Placed, monkeypatch: pytest.MonkeyPatch
) -> None:
    placed.write("newmodule.py", b"never committed\n")
    real = job_leftovers.archive

    def crash(*args: object, **kwargs: object) -> None:
        real(*args, **kwargs)
        raise OSError("the device went down")

    monkeypatch.setattr(job_leftovers, "archive", crash)
    assert "the device went down" in placed.clean_up().kept["j"]
    monkeypatch.setattr(job_leftovers, "archive", real)
    placed.clean_up()

    job_leftovers.prune_kept(placed.root, now=time.time() + 2 * DAY)
    assert (placed.kept / "j" / "newmodule.py").read_bytes() == b"never committed\n"


@pytest.mark.parametrize("suffix", [".cleanup", ".gone"])
def test_an_old_archive_a_rerun_is_being_saved_into_is_not_pruned(tmp_path: Path, suffix: str) -> None:
    work_archive(tmp_path, "j", 8 * DAY)
    (tmp_path / "jobs" / f"j{suffix}").mkdir(parents=True)

    assert job_leftovers.prune_kept(tmp_path, now=time.time()) == ({}, {})
    (tmp_path / "jobs" / f"j{suffix}").rmdir()
    assert set(job_leftovers.prune_kept(tmp_path, now=time.time())[0]) == {"j"}


SWEEPS = {
    "bot": ["run", "--bot", "claude-bot"],
    "backlog": ["run", "--backlog"],
    "retired root": ["run", "--backlog", "--root", "pc:{old}"],
    "daily prune": ["run", "--only", "job-checkouts"],
}


@pytest.mark.parametrize("sweep", SWEEPS)
def test_every_sweep_keeps_saved_work_a_week_and_never_leaves_jobs_kept(
    tmp_path: Path, sweep: str, capsys, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "old-root" if sweep == "retired root" else work_root(tmp_path)
    (root / "jobs").mkdir(parents=True)
    outside = tmp_path / "outside"
    work_archive(outside, "archive", 30 * DAY)
    before = files_under(outside)
    kept = root / "jobs-kept"
    work_archive(root, "week", 6 * DAY)
    expired = work_archive(root, "expired", 8 * DAY)
    (expired / "folder").symlink_to(outside)
    (expired / "file").symlink_to(outside / "jobs-kept" / "archive" / worktrees.BUNDLE)
    kept_archive(root, "log", time.time() - 2 * DAY)
    (kept / "linked").symlink_to(outside / "jobs-kept" / "archive")
    fake = kept_archive(root, "fake", time.time() - 2 * DAY)
    (fake / worktrees.BUNDLE).symlink_to(outside / "jobs-kept" / "archive" / worktrees.BUNDLE)
    record = work_archive(root, "record", 0)
    (record / job_leftovers.KEPT_JSON).unlink()
    (record / job_leftovers.KEPT_JSON).symlink_to(outside / "jobs-kept" / "archive" / "kept.json")
    ids = ["week", "expired", "log", "linked", "fake", "record"]
    db = database(tmp_path, [(job_id, "t1", "done", OLD) for job_id in ids])
    monkeypatch.setattr(job_cleanup.health, "load_machines", lambda _: machines(tmp_path, "pc"))
    argv = [arg.format(old=root) for arg in SWEEPS[sweep]] + ["--db", str(db)]

    main = wsl_prune.main if sweep == "daily prune" else job_cleanup.main
    code = main(argv, clock=lambda: NOW, transport=ShellTransport(tmp_path))

    assert code == 0, capsys.readouterr().out
    assert sorted(path.name for path in kept.iterdir()) == ["linked", "record", "week"]
    assert (kept / "linked").is_symlink()
    assert files_under(outside) == before


def _fetch_into(placed: Placed, sub: Path, start: str) -> None:
    placed.git("fetch", "-q", ".", "topic:keep", cwd=sub)


def _pull_into(placed: Placed, sub: Path, start: str) -> None:
    placed.git("checkout", "-q", "-b", "keep", start, cwd=sub)
    placed.git("pull", "-q", "--ff-only", ".", "topic", cwd=sub)


@pytest.mark.parametrize("ignored", [False, True])
@pytest.mark.parametrize("removed", [False, True])
@pytest.mark.parametrize("fetch", [_fetch_into, _pull_into])
def test_a_commit_fetched_from_a_local_path_is_still_work(
    placed: Placed, fetch: Callable[[Placed, Path, str], None], removed: bool, ignored: bool,
) -> None:
    sub = submodule(placed)
    if ignored:
        ignore(placed, "work/")
        sub = placed.folder / "work/a"
        placed.git("clone", "-q", placed.runner.url, str(sub))
    start = placed.git("rev-parse", "HEAD", cwd=sub)
    placed.git("checkout", "-q", "-b", "topic", cwd=sub)
    commit_in(placed, sub)
    fetch(placed, sub, start)
    placed.git("checkout", "-q", "--detach", start, cwd=sub)
    if removed:
        placed.git("rm", "-q", "vendor/sub")
        placed.git("commit", "-q", "-m", "remove")
        placed.git("push", "-q", "origin", "HEAD:refs/heads/ticket")

    placed.still_there("work in a removed submodule" if removed and not ignored
                       else "with its own work: unpushed commits")


@pytest.mark.parametrize("url, written", [
    ("git@h:/p/r.git", "h:/p/r"),
    ("ssh://git@h:22/p/r.git", "ssh://h:22/p/r"),
    ("https://me:pw@h/p/r.git/", "https://h/p/r"),
    ("https://h/p/r", "https://h/p/r"),
    ("git@github.com:o/r.git", "github.com:o/r"),
    ("/p/a@b/r.git", "/p/a@b/r"),
    ("mine@up", "mine@up"),
])
def test_a_remote_is_found_as_git_writes_it_after_a_fetch(url: str, written: str) -> None:
    assert worktrees._as_fetched(url) == worktrees._as_fetched(written) == written


@pytest.mark.parametrize("fetched", [True, False])
def test_a_worktree_of_an_ignored_clone_holds_only_a_commit_that_was_not_fetched(
    placed: Placed, fetched: bool,
) -> None:
    ignore(placed, "work/")
    clone = placed.folder / "work/a"
    commit_in(placed, placed.folder)
    placed.git("push", "-q", "origin", "HEAD:refs/pull/1/head")
    placed.git("reset", "-q", "--hard", "HEAD~1")
    placed.git("clone", "-q", placed.runner.url, str(clone))
    start = placed.git("rev-parse", "HEAD", cwd=clone)
    if fetched:
        placed.git("fetch", "-q", "origin", "refs/pull/1/head", cwd=clone)
        placed.git("worktree", "add", "-q", "--detach", "../pr", "FETCH_HEAD", cwd=clone)
        placed.removed()
        return
    placed.git("checkout", "-q", "--detach", cwd=clone)
    (clone / "own").write_text("made here\n")
    placed.git("add", "own", cwd=clone)
    placed.git("commit", "-q", "-m", "own", cwd=clone)
    placed.git("worktree", "add", "-q", "--detach", "../pr", cwd=clone)
    placed.git("checkout", "-q", "--detach", start, cwd=clone)
    placed.still_there("work/pr/ with its own work: unpushed commits")


def test_a_first_commit_that_git_am_made_is_still_work(placed: Placed) -> None:
    ignore(placed, "work/")
    clone = placed.folder / "work/a"
    commit_in(placed, placed.folder)
    patch = placed.git("format-patch", "-1", "--stdout", "--root")
    placed.git("reset", "-q", "--hard", "HEAD~1")
    placed.git("init", "-q", str(clone))
    placed.git("remote", "add", "origin", placed.runner.url, cwd=clone)
    (placed.tmp / "one.patch").write_text(patch + "\n")
    placed.git("am", "-q", str(placed.tmp / "one.patch"), cwd=clone)

    placed.still_there("work/a/ with its own work: unpushed commits")


def test_a_dead_git_file_under_an_ignored_path_does_not_hold_the_folder(placed: Placed) -> None:
    ignore(placed, "third/")
    placed.write("third/pkg/.git", b"gitdir: /nowhere/.git/modules/pkg\n")

    placed.removed()


RUNS_A_COMMAND = "touch {ran}; true"


def test_a_setting_that_runs_a_command_is_gone_before_git_reads_a_checkout(placed: Placed) -> None:
    sub = submodule(placed)
    placed.git("worktree", "add", "-q", "--detach", ".claude/worktrees/a")
    clone = placed.folder / "vendor/clone"
    placed.git("clone", "-q", str(placed.tmp / "sub.git"), str(clone))
    ignore(placed, "vendor/clone/", ".claude/")
    ran = placed.tmp / "ran"
    for repository in (placed.folder, sub, placed.folder / ".claude/worktrees/a", clone):
        placed.git("config", "core.fsmonitor", RUNS_A_COMMAND.format(ran=ran), cwd=repository)
        placed.git("config", "filter.x.clean", f"touch {ran}; cat", cwd=repository)
        attributes = Path(placed.git("rev-parse", "--path-format=absolute", "--git-path", "info/attributes",
                                     cwd=repository))
        attributes.parent.mkdir(exist_ok=True)
        attributes.write_text("* filter=x\n")
        for name in (repository / "README", repository / "a.py"):
            if name.exists():
                os.utime(name, (1, 1))
    ran.unlink(missing_ok=True)

    placed.removed()

    assert not ran.exists()


def test_a_checkout_of_a_repository_outside_the_folder_is_kept_and_its_settings_stay(placed: Placed) -> None:
    outside = placed.tmp / "own"
    placed.git("clone", "-q", placed.runner.url, str(outside))
    placed.git("config", "alias.st", "status", cwd=outside)
    placed.git("worktree", "add", "-q", "--detach", str(placed.folder / "tool"), cwd=outside)

    placed.still_there("nested git repository tool/ with its own work: it belongs to a repository outside the folder")

    assert placed.git("config", "alias.st", cwd=outside) == "status"
