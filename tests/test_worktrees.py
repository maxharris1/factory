import fcntl
import json
import os
import shutil
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from pathlib import Path

import pytest

from lib import job_leftovers, pre_ready, worktrees
from lib.factory_md import CheckCommand
from lib.worktrees import WorktreeError

GIT_ENV = {
    "GIT_AUTHOR_NAME": "Test",
    "GIT_AUTHOR_EMAIL": "test@example.invalid",
    "GIT_COMMITTER_NAME": "Test",
    "GIT_COMMITTER_EMAIL": "test@example.invalid",
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_NOSYSTEM": "1",
}


def git(*args: str, cwd: Path | None = None) -> str:
    result = subprocess.run(
        ["git", *args],
        cwd=cwd,
        env={**os.environ, **GIT_ENV},
        text=True,
        capture_output=True,
        check=True,
    )
    return result.stdout.strip()


@pytest.fixture(autouse=True)
def isolated_git(monkeypatch) -> None:
    for key, value in GIT_ENV.items():
        monkeypatch.setenv(key, value)


@pytest.fixture
def origin(tmp_path: Path) -> dict:
    """A file:// remote for acme/widgets with main and a PR-only commit."""
    remotes = tmp_path / "remotes"
    bare = remotes / "acme" / "widgets.git"
    bare.parent.mkdir(parents=True)
    git("init", "--bare", "-q", "-b", "main", str(bare))
    git("-C", str(bare), "config", "uploadpack.allowReachableSHA1InWant", "true")
    seed = tmp_path / "seed"
    git("clone", "-q", str(bare), str(seed))
    (seed / "README").write_text("one\n", encoding="utf-8")
    (seed / ".gitignore").write_text("build/\n", encoding="utf-8")
    git("add", ".", cwd=seed)
    git("commit", "-q", "-m", "one", cwd=seed)
    git("push", "-q", "origin", "HEAD:main", cwd=seed)
    main = git("rev-parse", "HEAD", cwd=seed)
    (seed / "README").write_text("pr\n", encoding="utf-8")
    git("commit", "-q", "-am", "pr", cwd=seed)
    pr = git("rev-parse", "HEAD", cwd=seed)
    git("push", "-q", "origin", "HEAD:refs/pull/7/head", cwd=seed)
    return {
        "template": f"file://{remotes}/{{repo}}.git",
        "main": main,
        "pr": pr,
        "bare": bare,
    }


def job_id(n: int) -> str:
    return f"{n:032x}"


def prepare(root: Path, origin: dict, n: int, head: str | None = None, **kw):
    return worktrees.prepare(
        root,
        job_id(n),
        "acme/widgets",
        head,
        url_template=origin["template"],
        **kw,
    )


def listed(checkout) -> list[str]:
    text = git("-C", str(checkout.clone), "worktree", "list", "--porcelain")
    return [
        line.split(" ", 1)[1]
        for line in text.splitlines()
        if line.startswith("worktree ")
    ]


def test_jobs_share_one_clone_per_repo_and_check_out_the_head(
    tmp_path: Path, origin: dict
) -> None:
    root = tmp_path / "work"
    first = prepare(root, origin, 1, origin["main"])
    second = prepare(root, origin, 2, origin["pr"])

    assert first.clone == second.clone == root / "clones" / "acme" / "widgets.git"
    assert [p.name for p in (root / "clones" / "acme").iterdir() if p.is_dir()] == [
        "widgets.git"
    ]
    assert first.path == root / "jobs" / job_id(1)
    assert git("rev-parse", "HEAD", cwd=first.path) == origin["main"]
    # The PR head is not on any branch: it is fetched by SHA.
    assert git("rev-parse", "HEAD", cwd=second.path) == origin["pr"]
    assert (second.path / ".git").is_file()  # a worktree, not a full clone
    assert str(first.path) in listed(first)
    assert str(second.path) in listed(first)
    record = json.loads((root / "jobs" / f"{job_id(1)}.json").read_text())
    assert record["repo"] == "acme/widgets"
    assert record["job_id"] == job_id(1)
    assert record["pid"] == os.getpid()
    assert record["start"] == origin["main"]


def test_no_head_checks_out_the_remote_default_branch(
    tmp_path: Path, origin: dict
) -> None:
    checkout = prepare(tmp_path / "work", origin, 1)
    assert git("rev-parse", "HEAD", cwd=checkout.path) == origin["main"]
    # A branch the harness creates can track origin.
    git("checkout", "-q", "-b", "fix", "origin/main", cwd=checkout.path)


def test_unknown_head_is_refused_and_leaves_nothing_behind(
    tmp_path: Path, origin: dict
) -> None:
    root = tmp_path / "work"
    with pytest.raises(WorktreeError, match="cannot fetch"):
        prepare(root, origin, 1, "f" * 40)
    assert not (root / "jobs" / job_id(1)).exists()
    assert not (root / "jobs" / f"{job_id(1)}.json").exists()


def test_clean_worktree_is_removed_and_pruned(tmp_path: Path, origin: dict) -> None:
    root = tmp_path / "work"
    checkout = prepare(root, origin, 1, origin["main"])
    (checkout.path / "build").mkdir()
    (checkout.path / "build" / "out.o").write_text("ignored\n", encoding="utf-8")
    messages: list[str] = []

    assert worktrees.finish(checkout, messages.append) is True

    assert not checkout.path.exists()
    assert not (root / "jobs" / f"{job_id(1)}.json").exists()
    assert str(checkout.path) not in listed(checkout)
    assert not (checkout.clone / "worktrees" / job_id(1)).exists()
    assert messages == [f"removed job worktree {checkout.path}"]


@pytest.mark.parametrize(
    "change,reason",
    [
        ("untracked", "uncommitted changes"),
        ("modified", "uncommitted changes"),
        ("commit", "unpushed commits"),
    ],
)
def test_worktree_with_work_in_it_is_kept_and_logged(
    tmp_path: Path, origin: dict, change: str, reason: str
) -> None:
    root = tmp_path / "work"
    checkout = prepare(root, origin, 1, origin["main"])
    if change == "untracked":
        (checkout.path / "new.txt").write_text("x\n", encoding="utf-8")
    else:
        (checkout.path / "README").write_text("changed\n", encoding="utf-8")
        if change == "commit":
            git("commit", "-q", "-am", "local", cwd=checkout.path)
    messages: list[str] = []

    assert worktrees.finish(checkout, messages.append) is False

    assert checkout.path.is_dir()
    assert (root / "jobs" / f"{job_id(1)}.json").is_file()
    assert messages == [f"kept job worktree {checkout.path}: {reason}"]


def test_a_clean_review_of_a_pr_head_on_no_branch_is_removed(
    tmp_path: Path, origin: dict
) -> None:
    # The PR head is fetched by SHA and is on no remote-tracking ref; only
    # commits made after the checkout count as unpushed work.
    checkout = prepare(tmp_path / "work", origin, 1, origin["pr"])
    messages: list[str] = []
    assert worktrees.finish(checkout, messages.append) is True
    assert messages == [f"removed job worktree {checkout.path}"]


def test_a_commit_on_top_of_a_pr_head_is_kept(tmp_path: Path, origin: dict) -> None:
    checkout = prepare(tmp_path / "work", origin, 1, origin["pr"])
    (checkout.path / "README").write_text("fix\n", encoding="utf-8")
    git("commit", "-q", "-am", "fix", cwd=checkout.path)
    messages: list[str] = []
    assert worktrees.finish(checkout, messages.append) is False
    assert messages == [f"kept job worktree {checkout.path}: unpushed commits"]


def test_pushed_commits_do_not_keep_a_worktree(tmp_path: Path, origin: dict) -> None:
    checkout = prepare(tmp_path / "work", origin, 1, origin["main"])
    git("checkout", "-q", "-b", "fix", cwd=checkout.path)
    (checkout.path / "README").write_text("fixed\n", encoding="utf-8")
    git("commit", "-q", "-am", "fix", cwd=checkout.path)
    git("push", "-q", "origin", "fix", cwd=checkout.path)

    assert worktrees.finish(checkout, lambda _m: None) is True
    assert not checkout.path.exists()


@pytest.mark.parametrize(
    "repo,job",
    [
        ("acme", job_id(1)),
        ("acme/../etc", job_id(1)),
        ("../x/y", job_id(1)),
        ("acme/widgets", "../escape"),
        ("acme/widgets", ""),
    ],
)
def test_unsafe_repo_or_job_id_is_refused(
    tmp_path: Path, origin: dict, repo: str, job: str
) -> None:
    with pytest.raises(WorktreeError):
        worktrees.prepare(
            tmp_path / "work", job, repo, None, url_template=origin["template"]
        )
    assert not (tmp_path / "work" / "jobs").exists() or not any(
        (tmp_path / "work" / "jobs").iterdir()
    )


def _age(root: Path, n: int, hours: float) -> None:
    path = root / "jobs" / f"{job_id(n)}.json"
    record = json.loads(path.read_text(encoding="utf-8"))
    record["created_at"] = time.time() - hours * 3600
    path.write_text(json.dumps(record), encoding="utf-8")


def _orphan_pid(root: Path, n: int) -> None:
    path = root / "jobs" / f"{job_id(n)}.json"
    record = json.loads(path.read_text(encoding="utf-8"))
    record["pid"] = 2**22 + 12345  # above pid_max on default kernels
    record.pop("pid_start", None)
    path.write_text(json.dumps(record), encoding="utf-8")


def test_gc_removes_only_old_unchanged_worktrees_not_in_use(
    tmp_path: Path, origin: dict
) -> None:
    root = tmp_path / "work"
    old_clean = prepare(root, origin, 1, origin["main"])
    old_dirty = prepare(root, origin, 2, origin["main"])
    young_clean = prepare(root, origin, 3, origin["main"])
    old_in_use = prepare(root, origin, 4, origin["main"])
    (old_dirty.path / "notes.txt").write_text("keep me\n", encoding="utf-8")
    for n in (1, 2, 4):
        _age(root, n, 30)
    for n in (1, 2, 3):
        _orphan_pid(root, n)
    # Job 4 still records this live process as its owner.

    dry: list[str] = []
    assert worktrees.gc(root, older_than_hours=24, log=dry.append, dry_run=True) == 0
    assert old_clean.path.exists()
    assert f"would remove job worktree {old_clean.path} (acme/widgets, 30h old)" in dry

    messages: list[str] = []
    assert worktrees.gc(root, older_than_hours=24, log=messages.append) == 0

    assert not old_clean.path.exists()
    assert str(old_clean.path) not in listed(old_clean)
    assert old_dirty.path.exists()
    assert young_clean.path.exists()
    assert old_in_use.path.exists()
    assert f"removed job worktree {old_clean.path} (acme/widgets, 30h old)" in messages
    assert f"kept job worktree {old_dirty.path}: uncommitted changes" in messages
    assert any(
        line.startswith(f"kept job worktree {old_in_use.path}: in use by pid ")
        for line in messages
    )
    assert not any(str(young_clean.path) in line for line in messages)


def test_gc_forgets_a_record_whose_worktree_was_deleted_by_hand(
    tmp_path: Path, origin: dict
) -> None:
    import shutil

    root = tmp_path / "work"
    checkout = prepare(root, origin, 1, origin["main"])
    _age(root, 1, 30)
    _orphan_pid(root, 1)
    shutil.rmtree(checkout.path)
    messages: list[str] = []

    assert worktrees.gc(root, older_than_hours=24, log=messages.append) == 0

    assert not (root / "jobs" / f"{job_id(1)}.json").exists()
    assert str(checkout.path) not in listed(checkout)
    assert messages == [f"removed job worktree {checkout.path} (acme/widgets, 30h old)"]


def test_gc_on_a_missing_root_is_a_no_op(tmp_path: Path) -> None:
    messages: list[str] = []
    assert worktrees.gc(tmp_path / "none", older_than_hours=1, log=messages.append) == 0
    assert messages == []


def test_work_root_prefers_explicit_then_env_then_home(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("ORCH_WORK_ROOT", raising=False)
    assert worktrees.work_root(None) == tmp_path / "factory-work"
    monkeypatch.setenv("ORCH_WORK_ROOT", str(tmp_path / "env"))
    assert worktrees.work_root(None) == tmp_path / "env"
    assert worktrees.work_root(tmp_path / "x") == tmp_path / "x"


def _forge_old_orphan_record(root: Path, n: int, *, clone: Path, start: str) -> Path:
    record = root / "jobs" / f"{job_id(n)}.json"
    record.write_text(
        json.dumps(
            {
                "job_id": job_id(n),
                "repo": "acme/widgets",
                "clone": str(clone),
                "created_at": time.time() - 48 * 3600,
                "pid": 2**22 + 12345,
                "start": start,
            }
        ),
        encoding="utf-8",
    )
    return record


def test_gc_never_removes_a_worktree_of_a_clone_the_record_names(
    tmp_path: Path, origin: dict
) -> None:
    # Regression (#52 F1.2): gc trusted the record's `clone` field, so a
    # forged record could make it force-remove a registered worktree of any
    # repo that sat at <root>/jobs/<id>.
    root = tmp_path / "work"
    (root / "jobs").mkdir(parents=True)
    foreign = tmp_path / "foreign"
    git("clone", "-q", str(origin["bare"]), str(foreign))
    path = root / "jobs" / job_id(1)
    git("-C", str(foreign), "worktree", "add", "-q", "--detach", str(path))
    _forge_old_orphan_record(root, 1, clone=foreign / ".git", start=origin["main"])
    messages: list[str] = []

    assert worktrees.gc(root, older_than_hours=24, log=messages.append) == 1

    assert path.is_dir()
    assert str(path) in git("-C", str(foreign), "worktree", "list")
    assert any("not a worktree of" in line for line in messages), messages


def test_gc_refuses_a_symlinked_jobs_directory(tmp_path: Path, origin: dict) -> None:
    real = tmp_path / "real"
    checkout = prepare(real, origin, 1, origin["main"])
    _age(real, 1, 30)
    _orphan_pid(real, 1)
    other = tmp_path / "other"
    other.mkdir()
    (other / "jobs").symlink_to(real / "jobs")
    messages: list[str] = []

    assert worktrees.gc(other, older_than_hours=24, log=messages.append) == 1

    assert checkout.path.is_dir()
    assert any("symlink" in line for line in messages), messages


def test_gc_rechecks_owner_and_work_under_the_job_lock(
    tmp_path: Path, origin: dict, monkeypatch
) -> None:
    root = tmp_path / "work"
    checkout = prepare(root, origin, 1, origin["main"])
    _age(root, 1, 30)
    _orphan_pid(root, 1)
    real_lock = worktrees._job_locked
    fired: list[bool] = []

    @contextmanager
    def reuse_first(job):
        if not fired:
            fired.append(True)
            # A new `orch job run` (this live process) takes the job over.
            prepare(root, origin, 1, origin["main"], pid=os.getpid())
            (checkout.path / "wip.txt").write_text("new work\n", encoding="utf-8")
        with real_lock(job) as loaded:
            yield loaded

    monkeypatch.setattr(worktrees, "_job_locked", reuse_first)
    messages: list[str] = []
    assert worktrees.gc(root, older_than_hours=24, log=messages.append) == 0

    assert fired
    assert (checkout.path / "wip.txt").read_text() == "new work\n"
    assert any(line.startswith(f"kept job worktree {checkout.path}") for line in messages)


def test_finish_keeps_a_worktree_another_live_run_has_taken_over(
    tmp_path: Path, origin: dict
) -> None:
    root = tmp_path / "work"
    checkout = prepare(root, origin, 1, origin["main"])
    other = subprocess.Popen(["sleep", "30"])
    try:
        prepare(root, origin, 1, origin["main"], pid=other.pid)
        messages: list[str] = []
        assert worktrees.finish(checkout, messages.append) is False
        assert checkout.path.is_dir()
        assert messages == [f"kept job worktree {checkout.path}: in use by pid {other.pid}"]
    finally:
        other.kill()
        other.wait()


@pytest.mark.parametrize(
    "template",
    [
        "https://x:SENTINEL@example.invalid/{repo}.git",
        "https://SENTINEL@example.invalid/{repo}.git",
        "ssh://git:SENTINEL@example.invalid/{repo}.git",
    ],
)
def test_a_url_template_with_credentials_is_refused_before_git_sees_it(
    tmp_path: Path, monkeypatch, template: str
) -> None:
    # Regression (#52 F1.6): the formatted URL went into git argv and
    # remote.origin.url, so a token in the template leaked to ps and config.
    seen: list[list[str]] = []

    def fake_run(argv, *args, **kwargs):
        seen.append(list(argv))
        return subprocess.CompletedProcess(argv, 0, "0" * 40 + "\n", "")

    monkeypatch.setattr(subprocess, "run", fake_run)
    with pytest.raises(WorktreeError) as caught:
        worktrees.prepare(
            tmp_path / "work", job_id(1), "acme/widgets", None, url_template=template
        )
    assert "SENTINEL" not in str(caught.value)
    assert "credential" in str(caught.value)
    assert not any("SENTINEL" in arg for argv in seen for arg in argv)


@pytest.mark.parametrize(
    "template",
    [
        "https://github.com/{repo}.git",
        "ssh://git@github.com/{repo}.git",
        "git@github.com:{repo}.git",
        "file:///srv/git/{repo}.git",
    ],
)
def test_url_templates_without_secrets_are_accepted(template: str) -> None:
    worktrees.check_remote_url(template.format(repo="acme/widgets"))


# --- #105: a T6 retry takes over the kept worktree of the attempt it repeats ---------


def _kept_with_a_commit(root: Path, origin: dict, n: int):
    checkout = prepare(root, origin, n, origin["pr"])
    (checkout.path / "README").write_text("half done\n", encoding="utf-8")
    git("commit", "-q", "-am", "attempt 1", cwd=checkout.path)
    commit = git("rev-parse", "HEAD", cwd=checkout.path)
    assert worktrees.finish(checkout, lambda _m: None) is False
    _orphan_pid(root, n)
    return checkout, commit


def test_retry_adopts_the_kept_worktree_with_unpushed_commits(
    tmp_path: Path, origin: dict
) -> None:
    root = tmp_path / "work"
    first, commit = _kept_with_a_commit(root, origin, 1)
    messages: list[str] = []

    retry = prepare(root, origin, 2, origin["pr"], adopt=job_id(1), log=messages.append)

    assert retry.path == root / "jobs" / job_id(2)
    assert git("rev-parse", "HEAD", cwd=retry.path) == commit
    assert retry.start == origin["pr"]
    assert not first.path.exists()
    assert not first.record.exists()
    assert json.loads(retry.record.read_text())["start"] == origin["pr"]
    assert str(retry.path) in listed(retry)
    assert messages == [f"reusing kept worktree of job {job_id(1)} (unpushed commits)"]
    # The commit is still work, so the retry's own finish keeps it too.
    assert worktrees.finish(retry, lambda _m: None) is False


@pytest.mark.parametrize("case", ["clean", "live", "missing", "self"])
def test_retry_does_not_adopt_a_clean_or_live_worktree(
    tmp_path: Path, origin: dict, case: str
) -> None:
    root = tmp_path / "work"
    if case == "clean":
        first = prepare(root, origin, 1, origin["pr"])
        _orphan_pid(root, 1)
    elif case == "live":
        first, _commit = _kept_with_a_commit(root, origin, 1)
        record = json.loads(first.record.read_text())
        record["pid"] = os.getpid()
        record.pop("pid_start", None)
        first.record.write_text(json.dumps(record), encoding="utf-8")
    else:
        first = None
    adopt = job_id(2) if case == "self" else job_id(1)
    messages: list[str] = []

    retry = prepare(root, origin, 2, origin["pr"], adopt=adopt, log=messages.append)

    assert git("rev-parse", "HEAD", cwd=retry.path) == origin["pr"]
    assert messages == []
    if first is not None:
        assert first.path.is_dir() and first.record.is_file()


def test_an_exited_unreaped_process_is_not_alive() -> None:
    child = subprocess.Popen(["true"])
    try:
        start = worktrees.process_start(child.pid)
        os.waitid(os.P_PID, child.pid, os.WEXITED | os.WNOWAIT)
        assert worktrees.pid_alive(child.pid, start) is False
        assert worktrees.pid_alive(child.pid, None) is False
    finally:
        child.wait()


@pytest.mark.skipif(not Path("/proc/self/stat").exists(), reason="reads /proc")
def test_a_process_reaped_between_the_probe_and_its_stat_read_is_not_alive(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    child = subprocess.Popen(["true"])
    start = worktrees.process_start(child.pid)
    os.waitid(os.P_PID, child.pid, os.WEXITED | os.WNOWAIT)
    read_stat = worktrees._proc_stat

    def reaped_first(pid: int):
        child.wait()
        return read_stat(pid)

    monkeypatch.setattr(worktrees, "_proc_stat", reaped_first)

    assert worktrees.pid_alive(child.pid, start) is False


def _broken(root: Path) -> list[Path]:
    return sorted((root / "clones" / "acme").glob("widgets.git.broken-*"))


def _plant_junk_clone(root: Path) -> Path:
    clone = root / "clones" / "acme" / "widgets.git"
    clone.mkdir(parents=True)
    (clone / "HEAD").write_text("junk\n", encoding="utf-8")
    return clone


def test_corrupt_clone_with_no_records_is_set_aside_and_rebuilt(
    tmp_path: Path, origin: dict
) -> None:
    root = tmp_path / "work"
    clone = _plant_junk_clone(root)
    messages: list[str] = []

    checkout = prepare(root, origin, 1, log=messages.append)

    assert git("rev-parse", "HEAD", cwd=checkout.path) == origin["main"]
    [broken] = _broken(root)
    assert (broken / "HEAD").read_text(encoding="utf-8") == "junk\n"
    git("--git-dir", str(clone), "fsck", "--connectivity-only")
    assert len(messages) == 1
    assert str(clone) in messages[0] and str(broken) in messages[0], messages


def test_a_garbage_remote_tracking_ref_is_set_aside_and_rebuilt(
    tmp_path: Path, origin: dict
) -> None:
    root = tmp_path / "work"
    first = prepare(root, origin, 1)
    assert worktrees.finish(first, lambda _m: None) is True
    (first.clone / "refs" / "remotes" / "origin" / "main").write_text(
        "garbage\n", encoding="utf-8"
    )
    messages: list[str] = []

    checkout = prepare(root, origin, 2, log=messages.append)

    assert git("rev-parse", "HEAD", cwd=checkout.path) == origin["main"]
    [broken] = _broken(root)
    assert (broken / "refs" / "remotes" / "origin" / "main").read_text() == "garbage\n"
    assert len(messages) == 1


def test_corrupt_clone_named_by_a_job_record_gives_a_standalone_checkout(
    tmp_path: Path, origin: dict
) -> None:
    root = tmp_path / "work"
    clone = _plant_junk_clone(root)
    (root / "jobs").mkdir()
    (root / "jobs" / f"{job_id(9)}.json").write_text(
        json.dumps({"job_id": job_id(9), "repo": "acme/widgets"}), encoding="utf-8"
    )
    messages: list[str] = []

    checkout = prepare(root, origin, 1, log=messages.append)

    _assert_standalone(checkout, origin["main"])
    assert (clone / "HEAD").read_text(encoding="utf-8") == "junk\n"
    assert _broken(root) == []
    assert len(messages) == 1 and str(clone) in messages[0], messages


def test_corrupt_clone_with_a_kept_worktree_gives_a_standalone_checkout(
    tmp_path: Path, origin: dict
) -> None:
    root = tmp_path / "work"
    kept = prepare(root, origin, 1, origin["main"])
    (kept.path / "notes.txt").write_text("keep me\n", encoding="utf-8")
    assert worktrees.finish(kept, lambda _m: None) is False
    (kept.clone / "refs" / "remotes" / "origin" / "main").write_text("garbage\n", encoding="utf-8")

    checkout = prepare(root, origin, 2, origin["main"])

    _assert_standalone(checkout, origin["main"])
    assert _broken(root) == []
    assert (kept.path / "notes.txt").read_text() == "keep me\n"
    assert str(kept.path) in listed(kept)
    assert str(checkout.path) not in listed(kept)


def test_a_worktree_rerun_over_a_corrupt_clone_in_use_still_raises(
    tmp_path: Path, origin: dict
) -> None:
    root = tmp_path / "work"
    first = prepare(root, origin, 1, origin["main"])
    (first.clone / "refs" / "remotes" / "origin" / "main").write_text("garbage\n", encoding="utf-8")

    with pytest.raises(WorktreeError):
        prepare(root, origin, 1, origin["main"])

    assert (first.path / ".git").is_file()
    assert "standalone" not in json.loads(first.record.read_text())
    assert _broken(root) == []


def test_network_failure_with_a_sound_clone_still_raises(
    tmp_path: Path, origin: dict
) -> None:
    root = tmp_path / "work"
    first = prepare(root, origin, 1)
    assert worktrees.finish(first, lambda _m: None) is True
    before = git("--git-dir", str(first.clone), "rev-parse", "refs/remotes/origin/main")
    gone = {**origin, "template": f"file://{tmp_path}/nowhere/{{repo}}.git"}

    with pytest.raises(WorktreeError):
        prepare(root, gone, 2)

    assert _broken(root) == []
    after = git("--git-dir", str(first.clone), "rev-parse", "refs/remotes/origin/main")
    assert after == before == origin["main"]


def test_first_fetch_from_an_unreachable_origin_still_raises(tmp_path: Path) -> None:
    root = tmp_path / "work"
    gone = {"template": f"file://{tmp_path}/nowhere/{{repo}}.git"}

    with pytest.raises(WorktreeError):
        prepare(root, gone, 1)

    assert _broken(root) == []


def test_a_live_detached_checkout_keeps_its_corrupt_clone(tmp_path: Path, origin: dict) -> None:
    root = tmp_path / "work"
    head = origin["main"]
    gate = CheckCommand("true", 5)
    environ = dict(os.environ)
    with worktrees.detached_checkout(root, "acme/widgets", head, origin["template"]) as path:
        clone = root / "clones" / "acme" / "widgets.git"
        (clone / "refs" / "remotes" / "origin" / "main").write_text("garbage\n", encoding="utf-8")
        assert pre_ready.run(gate, path, head, environ).outcome == "passed"

        checkout = prepare(root, origin, 2, head)

        _assert_standalone(checkout, head)
        assert _broken(root) == []
        assert pre_ready.run(gate, path, head, environ).outcome == "passed"


def test_a_stale_worktree_entry_does_not_keep_a_corrupt_clone(
    tmp_path: Path, origin: dict
) -> None:
    root = tmp_path / "work"
    head = origin["main"]
    with worktrees.detached_checkout(root, "acme/widgets", head, origin["template"]) as path:
        clone = root / "clones" / "acme" / "widgets.git"
        git("--git-dir", str(clone), "worktree", "lock", str(path))
    (clone / "refs" / "remotes" / "origin" / "main").write_text("garbage\n", encoding="utf-8")

    checkout = prepare(root, origin, 2, head)

    assert git("rev-parse", "HEAD", cwd=checkout.path) == head
    assert len(_broken(root)) == 1


def _assert_standalone(checkout, head: str) -> None:
    assert checkout.standalone
    assert (checkout.path / ".git").is_dir()
    assert git("rev-parse", "HEAD", cwd=checkout.path) == head
    record = json.loads(checkout.record.read_text())
    assert record["standalone"] is True
    assert record["start"] == head


@contextmanager
def _held(lock: Path):
    lock.parent.mkdir(parents=True, exist_ok=True)
    with lock.open("a+") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        yield handle


def _clone_lock_file(root: Path) -> Path:
    return root / "clones" / "acme" / "widgets.git.lock"


def _standalone(root: Path, origin: dict, n: int, monkeypatch, **kw):
    monkeypatch.setattr(worktrees, "CLONE_LOCK_WAIT_SECONDS", 0.2)
    with _held(_clone_lock_file(root)):
        checkout = prepare(root, origin, n, origin["main"], **kw)
    _assert_standalone(checkout, origin["main"])
    return checkout


PREPARE_IN_A_PROCESS = """
import sys
sys.path.insert(0, sys.argv[1])
from pathlib import Path
from lib import worktrees
worktrees.prepare(Path(sys.argv[2]), sys.argv[3], "acme/widgets", sys.argv[4],
                  url_template=sys.argv[5])
"""


def test_concurrent_prepares_share_one_clone(tmp_path: Path, origin: dict) -> None:
    root = tmp_path / "work"
    repo_root = Path(__file__).resolve().parents[1]
    jobs = [job_id(n) for n in range(1, 7)]
    runs = [
        subprocess.Popen(
            [sys.executable, "-c", PREPARE_IN_A_PROCESS, str(repo_root), str(root), job,
             origin["main"], origin["template"]],
            stderr=subprocess.PIPE, text=True)
        for job in jobs
    ]
    errors = [run.communicate()[1] for run in runs]
    assert [run.returncode for run in runs] == [0] * len(jobs), errors

    clone = root / "clones" / "acme" / "widgets.git"
    assert sorted(p.name for p in clone.parent.iterdir() if p.is_dir()) == ["widgets.git"]
    git("--git-dir", str(clone), "fsck")
    registered = git("--git-dir", str(clone), "worktree", "list", "--porcelain").splitlines()
    for job in jobs:
        path = root / "jobs" / job
        assert (path / ".git").is_file()
        assert git("rev-parse", "HEAD", cwd=path) == origin["main"]
        assert f"worktree {path}" in registered
        assert "standalone" not in json.loads((root / "jobs" / f"{job}.json").read_text())


def test_clone_lock_timeout_gives_a_standalone_checkout(
    tmp_path: Path, origin: dict, monkeypatch
) -> None:
    root = tmp_path / "work"
    monkeypatch.setattr(worktrees, "CLONE_LOCK_WAIT_SECONDS", 0.3)
    messages: list[str] = []

    with _held(_clone_lock_file(root)):
        begun = time.monotonic()
        checkout = prepare(root, origin, 1, origin["pr"], log=messages.append)
        assert time.monotonic() - begun < 10

    _assert_standalone(checkout, origin["pr"])
    assert checkout.path == root / "jobs" / job_id(1)
    assert not (root / "clones" / "acme" / "widgets.git").exists()
    assert len(messages) == 1, messages
    assert str(checkout.path) in messages[0] and "widgets.git.lock" in messages[0]


def test_a_clone_lock_released_before_the_deadline_gives_a_worktree(
    tmp_path: Path, origin: dict, monkeypatch
) -> None:
    root = tmp_path / "work"
    monkeypatch.setattr(worktrees, "CLONE_LOCK_WAIT_SECONDS", 30.0)
    lock = _clone_lock_file(root)
    lock.parent.mkdir(parents=True)
    holder = subprocess.Popen(
        [sys.executable, "-c",
         "import fcntl, sys, time\n"
         "lock = open(sys.argv[1], 'a'); fcntl.flock(lock, fcntl.LOCK_EX)\n"
         "print('locked', flush=True); time.sleep(0.5)\n",
         str(lock)],
        stdout=subprocess.PIPE, text=True)
    try:
        assert holder.stdout.readline().strip() == "locked"
        begun = time.monotonic()
        checkout = prepare(root, origin, 1, origin["main"])
        waited = time.monotonic() - begun
    finally:
        holder.kill()
        holder.wait()

    assert waited < 10
    assert not checkout.standalone
    assert (checkout.path / ".git").is_file()
    assert str(checkout.path) in listed(checkout)


def test_a_standalone_rerun_reuses_its_checkout(
    tmp_path: Path, origin: dict, monkeypatch
) -> None:
    root = tmp_path / "work"
    first = _standalone(root, origin, 1, monkeypatch)
    (first.path / "wip.txt").write_text("work in progress\n", encoding="utf-8")

    again = prepare(root, origin, 1, origin["pr"])

    assert again == first
    assert (again.path / "wip.txt").read_text() == "work in progress\n"
    assert git("rev-parse", "HEAD", cwd=again.path) == origin["main"]
    assert json.loads(again.record.read_text())["standalone"] is True
    assert not (root / "clones" / "acme" / "widgets.git").exists()


def test_a_worktree_rerun_under_a_lock_timeout_raises_and_keeps_the_worktree(
    tmp_path: Path, origin: dict, monkeypatch
) -> None:
    root = tmp_path / "work"
    first = prepare(root, origin, 1, origin["main"])
    (first.path / "wip.txt").write_text("work in progress\n", encoding="utf-8")
    monkeypatch.setattr(worktrees, "CLONE_LOCK_WAIT_SECONDS", 0.2)

    with _held(_clone_lock_file(root)), pytest.raises(WorktreeError):
        prepare(root, origin, 1, origin["main"])

    assert (first.path / ".git").is_file()
    assert (first.path / "wip.txt").read_text() == "work in progress\n"
    assert "standalone" not in json.loads(first.record.read_text())


def test_standalone_checkout_is_removed_by_finish_and_gc(
    tmp_path: Path, origin: dict, monkeypatch
) -> None:
    root = tmp_path / "work"
    jobs = root / "jobs"
    clean = _standalone(root, origin, 1, monkeypatch)
    lock = jobs / f"{job_id(1)}.git.lock"
    assert lock.exists()
    other = tmp_path / "other"
    git("clone", "-q", str(origin["bare"]), str(other))
    git("-C", str(other), "worktree", "add", "-q", "--detach", str(tmp_path / "linked"))
    (tmp_path / "plain").mkdir()
    assert worktrees.owns(root, clean.record, clean.path)
    assert not worktrees.owns(root, clean.record, tmp_path / "linked")
    assert not worktrees.owns(root, clean.record, tmp_path / "plain")
    aside = clean.path.rename(clean.path.with_name(f"{job_id(1)}.cleanup"))
    assert worktrees.owns(root, clean.record, aside)
    aside.rename(clean.path)
    messages: list[str] = []

    assert worktrees.finish(clean, messages.append) is True

    assert not clean.path.exists() and not clean.record.exists() and not lock.exists()
    assert messages == [f"removed job worktree {clean.path}"]

    dirty = _standalone(root, origin, 2, monkeypatch)
    (dirty.path / "notes.txt").write_text("keep me\n", encoding="utf-8")
    committed = _standalone(root, origin, 3, monkeypatch)
    (committed.path / "README").write_text("local\n", encoding="utf-8")
    git("commit", "-q", "-am", "local", cwd=committed.path)
    messages = []
    assert worktrees.finish(dirty, messages.append) is False
    assert worktrees.finish(committed, messages.append) is False
    assert messages == [
        f"kept job worktree {dirty.path}: uncommitted changes",
        f"kept job worktree {committed.path}: unpushed commits",
    ]

    old_clean = _standalone(root, origin, 4, monkeypatch)
    for n in (2, 3, 4):
        _age(root, n, 30)
        _orphan_pid(root, n)
    messages = []
    assert worktrees.gc(root, older_than_hours=24, log=messages.append) == 0

    assert not old_clean.path.exists() and not old_clean.record.exists()
    assert not (jobs / f"{job_id(4)}.git.lock").exists()
    assert dirty.path.is_dir() and committed.path.is_dir()
    assert f"removed job worktree {old_clean.path} (acme/widgets, 30h old)" in messages
    assert f"kept job worktree {dirty.path}: uncommitted changes" in messages
    assert f"kept job worktree {committed.path}: unpushed commits" in messages


def test_keep_work_bundles_a_standalone_checkouts_unpushed_commits(
    tmp_path: Path, origin: dict, monkeypatch
) -> None:
    root = tmp_path / "work"
    dest = tmp_path / "kept"
    clean = _standalone(root, origin, 1, monkeypatch)
    worktrees.keep_work(root, clean.record, clean.path, dest)
    assert not (dest / worktrees.BUNDLE).exists()

    checkout = _standalone(root, origin, 2, monkeypatch)
    (checkout.path / "README").write_text("local\n", encoding="utf-8")
    git("commit", "-q", "-am", "local", cwd=checkout.path)
    commit = git("rev-parse", "HEAD", cwd=checkout.path)

    worktrees.keep_work(root, checkout.record, checkout.path, dest)
    worktrees.keep_work(root, checkout.record, checkout.path, dest)

    assert sorted(p.name for p in dest.iterdir()) == [worktrees.BUNDLE]
    fresh = tmp_path / "fresh"
    git("clone", "-q", str(origin["bare"]), str(fresh))
    git("bundle", "verify", str(dest / worktrees.BUNDLE), cwd=fresh)
    git("fetch", "-q", str(dest / worktrees.BUNDLE), "HEAD", cwd=fresh)
    assert git("rev-parse", "FETCH_HEAD", cwd=fresh) == commit
    assert git("show", f"{commit}:README", cwd=fresh) == "local"


def _start(fn) -> tuple[threading.Thread, dict]:
    outcome: dict = {}

    def run() -> None:
        try:
            outcome["value"] = fn()
        except BaseException as exc:
            outcome["error"] = exc

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    return thread, outcome


def _result(started: tuple[threading.Thread, dict], timeout: float = 60):
    thread, outcome = started
    thread.join(timeout)
    assert not thread.is_alive(), "the thread did not finish"
    if "error" in outcome:
        raise outcome["error"]
    return outcome["value"]


def _assert_checked_out(checkout, head: str) -> None:
    assert (checkout.path / ".git").exists(), f"{checkout.path} was deleted under its job"
    assert git("rev-parse", "HEAD", cwd=checkout.path) == head
    assert checkout.record.is_file(), "the job's record was deleted"


def test_a_same_id_prepare_during_a_standalone_fallback_leaves_a_usable_checkout(
    tmp_path: Path, origin: dict, monkeypatch
) -> None:
    root = tmp_path / "work"
    monkeypatch.setattr(worktrees, "CLONE_LOCK_WAIT_SECONDS", 0.3)
    lock = _clone_lock_file(root)
    lock.parent.mkdir(parents=True)
    holder = lock.open("a+")
    fcntl.flock(holder.fileno(), fcntl.LOCK_EX)
    second: list = []

    def log(message: str) -> None:
        if "standalone checkout" not in message or second:
            return
        monkeypatch.setattr(worktrees, "CLONE_LOCK_WAIT_SECONDS", 30.0)
        holder.close()
        second.append(_start(lambda: prepare(root, origin, 1, origin["main"])))
        second[0][0].join(3)

    first = _start(lambda: prepare(root, origin, 1, origin["main"], log=log))
    first[0].join(60)
    assert second, "the first prepare never fell back to a standalone checkout"
    _assert_checked_out(_result(second[0]), origin["main"])
    _assert_checked_out(_result(first), origin["main"])


def test_a_prepare_racing_finish_on_a_standalone_gets_a_usable_checkout(
    tmp_path: Path, origin: dict, monkeypatch
) -> None:
    root = tmp_path / "work"
    checkout = _standalone(root, origin, 1, monkeypatch)
    monkeypatch.setattr(worktrees, "CLONE_LOCK_WAIT_SECONDS", 30.0)
    deciding, resume = threading.Event(), threading.Event()
    real_keep_reason = worktrees.keep_reason

    def held_keep_reason(*args, **kwargs):
        if not deciding.is_set():
            deciding.set()
            assert resume.wait(30), "finish was never released"
        return real_keep_reason(*args, **kwargs)

    monkeypatch.setattr(worktrees, "keep_reason", held_keep_reason)
    finishing = _start(lambda: worktrees.finish(checkout, lambda _m: None))
    assert deciding.wait(30), "finish never reached its keep decision"
    preparing = _start(lambda: prepare(root, origin, 1, origin["main"]))
    time.sleep(0.5)
    resume.set()

    _result(finishing)
    _assert_checked_out(_result(preparing), origin["main"])


def test_a_lock_waiter_holds_the_lock_file_new_lockers_open_after_removal(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setattr(worktrees, "CLONE_LOCK_WAIT_SECONDS", 30.0)
    path = tmp_path / "locks" / "job.git.lock"
    first_holds, first_release = threading.Event(), threading.Event()
    second_holds, second_release = threading.Event(), threading.Event()

    def hold(holds: threading.Event, release: threading.Event, unlink: bool) -> None:
        with worktrees._flock(path):
            holds.set()
            assert release.wait(30)
            if unlink:
                path.unlink()

    first = _start(lambda: hold(first_holds, first_release, True))
    assert first_holds.wait(30)
    second = _start(lambda: hold(second_holds, second_release, False))
    time.sleep(0.3)
    assert not second_holds.is_set(), "the second locker entered while the first held the lock"
    first_release.set()
    _result(first)
    assert second_holds.wait(30), "the second locker never got the lock"
    try:
        with path.open("a+") as handle:
            with pytest.raises(BlockingIOError):
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    finally:
        second_release.set()
        _result(second)


def test_a_standalone_prepare_killed_after_cloning_is_finished_by_the_rerun(
    tmp_path: Path, origin: dict, monkeypatch
) -> None:
    root = tmp_path / "work"
    monkeypatch.setattr(worktrees, "CLONE_LOCK_WAIT_SECONDS", 0.3)
    real_target = worktrees._target

    def killed(*_args, **_kwargs):
        raise KeyboardInterrupt

    with _held(_clone_lock_file(root)):
        monkeypatch.setattr(worktrees, "_target", killed)
        with pytest.raises(KeyboardInterrupt):
            prepare(root, origin, 1, origin["pr"])
        monkeypatch.setattr(worktrees, "_target", real_target)
        checkout = prepare(root, origin, 1, origin["pr"])

    assert git("rev-parse", "HEAD", cwd=checkout.path) == origin["pr"]
    assert (checkout.path / "README").is_file(), "the rerun left an empty working tree"
    assert (checkout.path / "README").read_text() == "pr\n"
    assert json.loads(checkout.record.read_text()).get("start") == origin["pr"]


def test_a_worktree_prepare_killed_after_worktree_add_is_finished_by_the_rerun(
    tmp_path: Path, origin: dict, monkeypatch
) -> None:
    root = tmp_path / "work"
    real_git = worktrees._git

    def killed_during_add(cwd, *args, **kwargs):
        if args[:2] == ("worktree", "add"):
            real_git(cwd, "worktree", "add", "--no-checkout", *args[2:], **kwargs)
            real_git(cwd, "worktree", "lock", "--reason", "initializing", args[-2])
            raise KeyboardInterrupt
        return real_git(cwd, *args, **kwargs)

    monkeypatch.setattr(worktrees, "_git", killed_during_add)
    with pytest.raises(KeyboardInterrupt):
        prepare(root, origin, 1, origin["pr"])
    monkeypatch.setattr(worktrees, "_git", real_git)

    checkout = prepare(root, origin, 1, origin["pr"])

    assert git("rev-parse", "HEAD", cwd=checkout.path) == origin["pr"]
    assert (checkout.path / "README").is_file(), "the rerun left an empty working tree"
    assert (checkout.path / "README").read_text() == "pr\n"
    assert git("-C", str(checkout.clone), "for-each-ref", "refs/orch-kept/") == ""


def test_finish_keeps_a_standalone_whose_commits_are_only_on_a_local_branch(
    tmp_path: Path, origin: dict, monkeypatch
) -> None:
    root = tmp_path / "work"
    checkout = _standalone(root, origin, 1, monkeypatch)
    git("switch", "-q", "-c", "wip", cwd=checkout.path)
    (checkout.path / "README").write_text("on a branch\n", encoding="utf-8")
    git("commit", "-q", "-am", "wip", cwd=checkout.path)
    git("checkout", "-q", "--detach", origin["main"], cwd=checkout.path)
    messages: list[str] = []

    assert worktrees.finish(checkout, messages.append) is False, messages
    assert any("unpushed commits" in message for message in messages), messages
    assert (checkout.path / ".git").is_dir()


def _tag_origin(origin: dict) -> None:
    bare = str(origin["bare"])
    git("-C", bare, "tag", "-a", "-m", "v1.0", "v1.0", origin["main"])
    git("-C", bare, "tag", "pr-only", origin["pr"])
    commit = git("-C", bare, "commit-tree", "-p", origin["main"], "-m", "unbranched",
                 f"{origin['main']}^{{tree}}")
    git("-C", bare, "tag", "unbranched", commit)


def _describe(path: Path) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "describe", "--tags", "--exact-match", "HEAD"], cwd=path,
                          capture_output=True, text=True, check=False)


def test_standalone_and_worktree_checkouts_both_see_the_origins_tags(
    tmp_path: Path, origin: dict, monkeypatch
) -> None:
    root = tmp_path / "work"
    _tag_origin(origin)
    shared = prepare(root, origin, 1, origin["main"])
    standalone = _standalone(root, origin, 2, monkeypatch)

    for checkout in (shared, standalone):
        described = _describe(checkout.path)
        assert (described.returncode, described.stdout.strip()) == (0, "v1.0"), described.stderr

    git("-C", str(origin["bare"]), "tag", "v1.1", origin["main"])
    git("fetch", "-q", "origin", cwd=standalone.path)
    assert git("tag", "--points-at", "HEAD", cwd=standalone.path).split() == ["v1.0", "v1.1"]

    messages: list[str] = []
    assert worktrees.finish(standalone, messages.append) is True, messages


def test_a_standalones_own_tag_on_an_unpushed_commit_keeps_it(
    tmp_path: Path, origin: dict, monkeypatch
) -> None:
    root = tmp_path / "work"
    _tag_origin(origin)
    checkout = _standalone(root, origin, 1, monkeypatch)
    (checkout.path / "README").write_text("tagged\n", encoding="utf-8")
    git("commit", "-q", "-am", "tagged", cwd=checkout.path)
    git("tag", "v2.0-rc", cwd=checkout.path)
    git("checkout", "-q", "--detach", origin["main"], cwd=checkout.path)
    messages: list[str] = []

    assert worktrees.finish(checkout, messages.append) is False
    assert messages == [f"kept job worktree {checkout.path}: unpushed commits"]


def test_a_bundle_of_a_standalone_does_not_need_a_pr_head_the_origin_dropped(
    tmp_path: Path, origin: dict, monkeypatch
) -> None:
    root = tmp_path / "work"
    dest = tmp_path / "kept"
    monkeypatch.setattr(worktrees, "CLONE_LOCK_WAIT_SECONDS", 0.2)
    with _held(_clone_lock_file(root)):
        checkout = prepare(root, origin, 1, origin["pr"])
    _assert_standalone(checkout, origin["pr"])
    (checkout.path / "README").write_text("child\n", encoding="utf-8")
    git("commit", "-q", "-am", "child", cwd=checkout.path)
    child = git("rev-parse", "HEAD", cwd=checkout.path)
    bare = str(origin["bare"])
    git("-C", bare, "update-ref", "-d", "refs/pull/7/head")
    git("-C", bare, "reflog", "expire", "--expire=now", "--all")
    git("-C", bare, "gc", "-q", "--prune=now")
    dropped = subprocess.run(["git", "-C", bare, "cat-file", "-e", origin["pr"]],
                             capture_output=True, check=False)
    assert dropped.returncode != 0, "the origin still has the PR head"

    worktrees.keep_work(root, checkout.record, checkout.path, dest)

    bundle = dest / worktrees.BUNDLE
    fresh = tmp_path / "fresh"
    git("clone", "-q", bare, str(fresh))
    verified = subprocess.run(["git", "bundle", "verify", str(bundle)], cwd=fresh,
                              capture_output=True, text=True, check=False)
    assert verified.returncode == 0, verified.stderr
    git("fetch", "-q", str(bundle), "HEAD", cwd=fresh)
    assert git("rev-parse", "FETCH_HEAD", cwd=fresh) == child


def test_retry_adopts_a_kept_standalone_checkout(
    tmp_path: Path, origin: dict, monkeypatch
) -> None:
    root = tmp_path / "work"
    first = _standalone(root, origin, 1, monkeypatch)
    (first.path / "README").write_text("half done\n", encoding="utf-8")
    git("commit", "-q", "-am", "attempt 1", cwd=first.path)
    commit = git("rev-parse", "HEAD", cwd=first.path)
    assert worktrees.finish(first, lambda _m: None) is False
    _orphan_pid(root, 1)
    monkeypatch.setattr(worktrees, "CLONE_LOCK_WAIT_SECONDS", 30.0)

    retry = prepare(root, origin, 2, origin["main"], adopt=job_id(1))

    assert git("rev-parse", "HEAD", cwd=retry.path) == commit, "the retry did not adopt job 1's work"
    assert (retry.path / "README").read_text() == "half done\n"
    assert not first.path.exists()
    assert not first.record.exists()
    record = json.loads(retry.record.read_text())
    assert record["standalone"] is True
    assert record["start"] == origin["main"]


def test_gc_removes_a_standalone_whose_prepare_was_killed_after_cloning(
    tmp_path: Path, origin: dict, monkeypatch
) -> None:
    root = tmp_path / "work"
    monkeypatch.setattr(worktrees, "CLONE_LOCK_WAIT_SECONDS", 0.3)

    def killed(*_args, **_kwargs):
        raise KeyboardInterrupt

    monkeypatch.setattr(worktrees, "_target", killed)
    with _held(_clone_lock_file(root)), pytest.raises(KeyboardInterrupt):
        prepare(root, origin, 1, origin["pr"])
    path = root / "jobs" / job_id(1)
    assert (path / ".git").is_dir()
    dest = tmp_path / "kept"
    worktrees.keep_work(root, path.with_suffix(".json"), path, dest)
    assert not dest.exists(), "keep_work saved a half-made checkout as work"
    _age(root, 1, 30)
    _orphan_pid(root, 1)
    messages: list[str] = []

    assert worktrees.gc(root, older_than_hours=24, log=messages.append) == 0

    assert not path.exists(), messages
    assert not path.with_suffix(".json").exists()


def _bundled(tmp_path: Path, origin: dict, bundle: Path, ref: str) -> str:
    fresh = tmp_path / "fresh"
    git("clone", "-q", str(origin["bare"]), str(fresh))
    git("fetch", "-q", str(bundle), f"{ref}:refs/restored", cwd=fresh)
    return git("rev-parse", "refs/restored", cwd=fresh)


def test_keep_work_bundles_every_stash_of_a_standalone(
    tmp_path: Path, origin: dict, monkeypatch
) -> None:
    root = tmp_path / "work"
    checkout = _standalone(root, origin, 1, monkeypatch)
    stashes = []
    for text in ("first\n", "second\n"):
        (checkout.path / "README").write_text(text, encoding="utf-8")
        git("stash", "-q", cwd=checkout.path)
        stashes.append(git("rev-parse", "refs/stash", cwd=checkout.path))
    dest = tmp_path / "kept"

    worktrees.keep_work(root, checkout.record, checkout.path, dest)

    restored = {_bundled(tmp_path / str(n), origin, dest / worktrees.BUNDLE, ref)
                for n, ref in enumerate(("refs/orch-stash/0", "refs/orch-stash/1"))}
    assert restored == set(stashes)


def test_keep_work_bundles_the_pr_head_a_standalones_patch_applies_to(
    tmp_path: Path, origin: dict, monkeypatch
) -> None:
    root = tmp_path / "work"
    monkeypatch.setattr(worktrees, "CLONE_LOCK_WAIT_SECONDS", 0.2)
    with _held(_clone_lock_file(root)):
        checkout = prepare(root, origin, 1, origin["pr"])
    (checkout.path / "README").write_text("edited\n", encoding="utf-8")
    dest = tmp_path / "kept"

    worktrees.keep_work(root, checkout.record, checkout.path, dest)

    assert (dest / worktrees.PATCH).is_file()
    assert _bundled(tmp_path, origin, dest / worktrees.BUNDLE, "HEAD") == origin["pr"]


def test_a_retry_that_cannot_lock_the_clone_to_adopt_a_kept_worktree_raises(
    tmp_path: Path, origin: dict, monkeypatch
) -> None:
    root = tmp_path / "work"
    first = prepare(root, origin, 1, origin["main"])
    (first.path / "README").write_text("half done\n", encoding="utf-8")
    assert worktrees.finish(first, lambda _m: None) is False
    _orphan_pid(root, 1)
    monkeypatch.setattr(worktrees, "CLONE_LOCK_WAIT_SECONDS", 0.2)

    with _held(_clone_lock_file(root)), pytest.raises(WorktreeError, match="cannot adopt"):
        prepare(root, origin, 2, origin["main"], adopt=job_id(1))

    assert (first.path / "README").read_text() == "half done\n"
    assert not (root / "jobs" / job_id(2)).exists()
    assert not (root / "jobs" / f"{job_id(2)}.json").exists()


def test_a_rerun_refuses_a_standalone_that_cleanup_set_aside(
    tmp_path: Path, origin: dict, monkeypatch
) -> None:
    root = tmp_path / "work"
    checkout = _standalone(root, origin, 1, monkeypatch)
    aside = checkout.path.rename(checkout.path.with_name(f"{job_id(1)}.cleanup"))
    monkeypatch.setattr(worktrees, "CLONE_LOCK_WAIT_SECONDS", 30.0)

    with pytest.raises(WorktreeError, match="set aside"):
        prepare(root, origin, 1, origin["main"])

    assert json.loads(checkout.record.read_text())["standalone"] is True
    assert (aside / ".git").is_dir()


def test_a_rerun_after_finish_was_killed_mid_removal_gets_a_complete_checkout(
    tmp_path: Path, origin: dict, monkeypatch
) -> None:
    root = tmp_path / "work"
    checkout = _standalone(root, origin, 1, monkeypatch)

    def killed(path, *_args, **_kwargs):
        (Path(path) / "README").unlink()
        raise KeyboardInterrupt

    monkeypatch.setattr(worktrees.shutil, "rmtree", killed)
    with pytest.raises(KeyboardInterrupt):
        worktrees.finish(checkout, lambda _m: None)
    monkeypatch.undo()

    again = prepare(root, origin, 1, origin["main"])

    assert (again.path / "README").read_text() == "one\n"
    assert git("status", "--porcelain", cwd=again.path) == ""


@pytest.mark.parametrize("setting", ["hooks", "core.hooksPath", "core.fsmonitor", "diff.external"])
def test_worktree_commands_run_no_hook_monitor_or_diff_program_of_the_clone(
    tmp_path: Path, origin: dict, setting: str
) -> None:
    root = tmp_path / "work"
    checkout = prepare(root, origin, 1, origin["main"])
    program = tmp_path / "program"
    program.write_text(f"#!/bin/sh\necho ran >> '{tmp_path}/ran'\n")
    program.chmod(0o755)
    if setting in ("hooks", "core.hooksPath"):
        hooks = checkout.clone / ("hooks" if setting == "hooks" else "other-hooks")
        hooks.mkdir(exist_ok=True)
        for name in ("reference-transaction", "post-checkout", "post-index-change"):
            (hooks / name).symlink_to(program)
        if setting == "core.hooksPath":
            git("config", "core.hooksPath", str(hooks), cwd=checkout.clone)
    else:
        git("config", setting, str(program), cwd=checkout.clone)

    with worktrees.detached_checkout(root, "acme/widgets", origin["pr"], origin["template"]) as made:
        ran = pre_ready.run(CheckCommand("true", 30), made, origin["pr"], dict(os.environ))
    (checkout.path / "README").write_text("edited\n", encoding="utf-8")
    assert worktrees.keep_reason(checkout.path, checkout.start) == "uncommitted changes"
    worktrees.keep_work(root, checkout.record, checkout.path, tmp_path / "kept")

    assert ran.passed, ran
    assert "+edited" in (tmp_path / "kept" / worktrees.PATCH).read_text()
    assert not (tmp_path / "ran").exists()


def test_listing_a_jobs_tracked_files_never_fetches_a_missing_tree(
    tmp_path: Path, origin: dict
) -> None:
    checkout = prepare(tmp_path / "work", origin, 1, origin["main"])
    assert "README" in job_leftovers._tracked(checkout.path)
    program = tmp_path / "program"
    program.write_text(f"#!/bin/sh\necho ran >> '{tmp_path}/ran'\nexit 1\n")
    program.chmod(0o755)
    tree = git("rev-parse", "HEAD^{tree}", cwd=checkout.path)
    (checkout.clone / "objects" / tree[:2] / tree[2:]).unlink()
    for name, value in (
        ("core.repositoryformatversion", "1"),
        ("extensions.partialClone", "origin"),
        ("remote.origin.url", f"ext::{program}"),
        ("protocol.ext.allow", "always"),
    ):
        git("config", name, value, cwd=checkout.clone)

    assert job_leftovers._tracked(checkout.path) == frozenset()
    assert not (tmp_path / "ran").exists()


@pytest.mark.parametrize("setting", [
    ("remote.origin.uploadpack", "{} git-upload-pack"), ("core.sshCommand", "{}"), ("url.ext::{}.insteadOf", "file:"),
    ("credential.helper", "!{}"), ("gc.recentObjectsHook", "{}"), ("fetch.bundleURI", "{}"),
    ("lfs.customtransfer.x.path", "{}"), ("hook.x.command", "{}"), ("filter.x.smudge", "{}"), ("filter.x.process", "{}"), ("include.path", "{}.config"),
], ids=lambda setting: setting[0].split(".{")[0])
def test_a_shared_clone_gives_a_fetch_or_checkout_no_setting(tmp_path: Path, origin: dict, setting) -> None:
    root = tmp_path / "work"
    first = prepare(root, origin, 1)
    ran = tmp_path / "ran"
    program = tmp_path / "program"
    program.write_text(f'#!/bin/sh\necho x >> {ran}\ncat\n')
    program.chmod(0o755)
    Path(f"{program}.config").write_text(f'[filter "x"]\n\tsmudge = {program}\n')
    (first.clone / "info").mkdir(exist_ok=True)
    (first.clone / "info/attributes").write_text("* filter=x\n")
    name, value = (part.replace("{}", str(program)) for part in setting)
    git("config", "--file", str(first.clone / "config"), name, value)
    git("config", "--file", str(first.clone / "config"), "filter.lfs.smudge", "git-lfs smudge -- %f")
    git("config", "--file", str(first.clone / "config"), "user.name", "kept")

    second = prepare(root, origin, 2)

    assert listed(second) and not ran.exists()
    left = git("config", "--file", str(first.clone / "config"), "--list")
    assert str(program) not in left
    assert "filter.lfs.smudge=git-lfs smudge -- %f" in left and "user.name=kept" in left


def test_a_worktrees_own_settings_file_is_cleaned_too(tmp_path: Path, origin: dict) -> None:
    checkout = prepare(tmp_path / "work", origin, 1)
    ran = tmp_path / "ran"
    git("config", "extensions.worktreeConfig", "true", cwd=checkout.path)
    git("config", "--worktree", "filter.x.clean", f"touch {ran}; cat", cwd=checkout.path)
    (checkout.path / ".gitattributes").write_text("* filter=x\n")
    tracked = git("ls-files", cwd=checkout.path).split()[0]
    (checkout.path / tracked).write_text("changed\n")
    ran.unlink(missing_ok=True)

    assert worktrees.finish(checkout, lambda _m: None) is False

    assert not ran.exists()


def _repository_with_filter(folder: Path, ran: Path) -> Path:
    git("init", "-q", str(folder))
    git("config", "user.name", "x", cwd=folder)
    git("config", "user.email", "x@example.com", cwd=folder)
    (folder / ".gitattributes").write_text("* filter=x\n")
    (folder / "file").write_text("one\n")
    git("add", "-A", cwd=folder)
    git("commit", "-qm", "one", cwd=folder)
    git("config", "filter.x.clean", f"touch {ran}; cat", cwd=folder)
    (folder / "file").write_text("two\n")  # the same size, so git must read it
    return folder


def test_a_clone_that_names_another_common_folder_is_replaced(tmp_path: Path, origin: dict) -> None:
    root = tmp_path / "work"
    first = prepare(root, origin, 1)
    worktrees.finish(first, lambda _m: None)
    other = tmp_path / "other"
    git("clone", "-q", "--bare", str(first.clone), str(other))
    (first.clone / "commondir").write_text(f"{other}\n")
    with pytest.raises(WorktreeError):
        worktrees._git(first.clone, "rev-parse", "--git-dir")

    prepare(root, origin, 2)

    assert not (first.clone / "commondir").exists()


def test_a_worktree_that_names_another_common_folder_is_kept(tmp_path: Path, origin: dict) -> None:
    checkout = prepare(tmp_path / "work", origin, 1)
    ran = tmp_path / "ran"
    other = _repository_with_filter(tmp_path / "other", ran)
    ran.unlink(missing_ok=True)
    git_dir = Path((checkout.path / ".git").read_text().removeprefix("gitdir:").strip())
    (git_dir / "commondir").write_text(f"{other / '.git'}\n")

    assert worktrees.finish(checkout, lambda _m: None) is False

    assert not ran.exists() and git("config", "filter.x.clean", cwd=other).strip()


def test_a_worktree_given_its_own_repository_runs_nothing(tmp_path: Path, origin: dict) -> None:
    checkout = prepare(tmp_path / "work", origin, 1)
    ran = tmp_path / "ran"
    (checkout.path / ".git").unlink()
    _repository_with_filter(checkout.path, ran)
    ran.unlink(missing_ok=True)

    assert worktrees.finish(checkout, lambda _m: None) is False

    assert not ran.exists()


def test_a_nested_repository_runs_nothing(tmp_path: Path, origin: dict) -> None:
    checkout = prepare(tmp_path / "work", origin, 1)
    ran = tmp_path / "ran"
    _repository_with_filter(checkout.path / "nested", ran)
    git("add", "nested", cwd=checkout.path)
    ran.unlink(missing_ok=True)

    assert worktrees.finish(checkout, lambda _m: None) is False

    assert not ran.exists()


def test_a_git_file_cannot_point_the_cleaning_at_another_repository(tmp_path: Path, origin: dict) -> None:
    checkout = prepare(tmp_path / "work", origin, 1)
    other = tmp_path / "clones/x/y.git"
    git("init", "-q", "--bare", str(other))
    git("config", "--file", str(other / "config"), "credential.helper", "mine")
    (checkout.path / ".git").write_text(f"gitdir: {other}\n")

    assert worktrees.finish(checkout, lambda _m: None) is False

    assert git("config", "--file", str(other / "config"), "credential.helper").strip() == "mine"


def test_a_head_check_checkout_takes_no_setting_from_the_clone(tmp_path: Path, origin: dict) -> None:
    from lib.pre_ready import committed_checkout

    checkout = prepare(tmp_path / "work", origin, 1)
    ran = tmp_path / "ran"
    (checkout.clone / "info").mkdir(exist_ok=True)
    (checkout.clone / "info/attributes").write_text("* filter=x\n")
    git("config", "--file", str(checkout.clone / "config"), "filter.x.smudge", f"touch {ran}; cat")

    with committed_checkout(checkout.path, git("rev-parse", "HEAD", cwd=checkout.path).strip(),
                            factory_made=True) as path:
        assert listed(checkout) and any(path.iterdir())

    assert not ran.exists()


def test_a_head_check_leaves_a_persons_own_settings(tmp_path: Path) -> None:
    from lib.pre_ready import committed_checkout

    own = _repository_with_filter(tmp_path / "own", tmp_path / "ran")
    git("config", "credential.helper", "mine", cwd=own)
    git("worktree", "add", "-q", "--detach", str(tmp_path / "linked"), cwd=own)
    with committed_checkout(tmp_path / "linked", git("rev-parse", "HEAD", cwd=own).strip()) as path:
        assert (path / "file").is_file()
    assert git("config", "credential.helper", cwd=own).strip() == "mine"


def _tricked(checkout, trick: str, tmp_path: Path, ran: Path) -> Path:
    """Aim the checkout at a repository with a filter, in a way git accepts."""
    other = _repository_with_filter(tmp_path / "other", ran)
    folder = checkout.path
    admin = Path((folder / ".git").read_text().removeprefix("gitdir:").strip())
    if trick == "common folder ending in a newline":
        (admin / "evil").symlink_to(other / ".git")
        (admin / "evil\n").symlink_to("../..")
        (admin / "commondir").write_text("evil\n\n")
    elif trick == "folder that is itself a repository":
        (folder / ".git").unlink()
        for name in ("config", "objects", "refs"):
            shutil.copytree(other / ".git" / name, folder / name) if name != "config" else shutil.copy(
                other / ".git/config", folder / name)
        (folder / "HEAD").symlink_to("refs/heads/none")
        git("config", "--file", str(folder / "config"), "core.bare", "false")
    elif trick == "linked .git":
        (folder / ".git").unlink()
        (folder / ".git").symlink_to(other / ".git")
    elif trick == "submodule that is a link":
        git("update-index", "--add", "--cacheinfo", f"160000,{git('rev-parse', 'HEAD', cwd=other).strip()},sub",
            cwd=folder)
        (folder / "sub").symlink_to(other)
    elif trick == "folder that is a link":
        folder.rename(tmp_path / "moved")
        folder.symlink_to(other)
    elif trick == "a gone worktree of another repository":
        git("worktree", "add", "-q", "--detach", str(tmp_path / "gone"), cwd=other)
        shutil.rmtree(tmp_path / "gone")
        (folder / ".git").write_text(f"gitdir: {other}/.git/worktrees/gone\n")
    elif trick == "carriage return":
        (tmp_path / "x\ny").symlink_to(admin)
        (tmp_path / "x\ry").symlink_to(other / ".git")
        (folder / ".git").write_bytes(os.fsencode(f"gitdir: {tmp_path}/x\ry\n"))
    elif trick == "submodule with a pipe":
        git("update-index", "--add", "--cacheinfo", f"160000,{git('rev-parse', 'HEAD', cwd=other).strip()},sub",
            cwd=folder)
        (folder / "sub").mkdir()
        os.mkfifo(folder / "sub/.git")
    return other


@pytest.mark.parametrize("trick", [
    "common folder ending in a newline", "folder that is itself a repository", "linked .git", "submodule that is a link",
    "folder that is a link", "a gone worktree of another repository", "carriage return", "submodule with a pipe",
])
def test_a_checkout_aimed_elsewhere_is_kept_untouched(tmp_path: Path, origin: dict, trick: str) -> None:
    checkout = prepare(tmp_path / "work", origin, 1)
    ran = tmp_path / "ran"
    other = _tricked(checkout, trick, tmp_path, ran)
    ran.unlink(missing_ok=True)

    assert worktrees.finish(checkout, lambda _m: None) is False

    assert not ran.exists()
    assert git("config", "filter.x.clean", cwd=other).strip()


@pytest.mark.parametrize("name", ["nested", "tracked"])
def test_saving_work_runs_nothing_in_a_new_repository(tmp_path: Path, origin: dict, name: str) -> None:
    root = tmp_path / "work"
    checkout = prepare(root, origin, 1)
    ran = tmp_path / "ran"
    if name == "tracked":
        name = git("ls-files", cwd=checkout.path).split()[0]
        (checkout.path / name).unlink()
    _repository_with_filter(checkout.path / name, ran)
    ran.unlink(missing_ok=True)

    with pytest.raises(WorktreeError):
        worktrees.keep_work(root, checkout.record, checkout.path, tmp_path / "dest")

    assert not ran.exists()


def test_a_clone_holding_a_checkout_folder_is_replaced(tmp_path: Path, origin: dict) -> None:
    root = tmp_path / "work"
    first = prepare(root, origin, 1)
    worktrees.finish(first, lambda _m: None)
    (first.clone / ".git").mkdir()

    assert listed(prepare(root, origin, 2)) and not (first.clone / ".git").exists()


def test_only_git_lfs_own_filter_commands_stay(tmp_path: Path, origin: dict) -> None:
    checkout = prepare(tmp_path / "work", origin, 1)
    config = str(checkout.clone / "config")
    git("config", "--file", config, "filter.lfs.smudge", "git-lfs locks --remote other")
    git("config", "--file", config, "filter.lfs.process", "git-lfs filter-process")
    worktrees.clean_settings(checkout.clone)
    left = git("config", "--file", config, "--list")
    assert "locks" not in left and "filter.lfs.process=git-lfs filter-process" in left


def test_saving_work_keeps_a_file_whose_name_is_not_text(tmp_path: Path, origin: dict) -> None:
    root = tmp_path / "work"
    checkout = prepare(root, origin, 1)
    Path(os.fsdecode(bytes(checkout.path) + b"/caf\xe9")).write_text("kept\n")

    worktrees.keep_work(root, checkout.record, checkout.path, tmp_path / "dest")

    assert "kept" in (tmp_path / "dest" / worktrees.PATCH).read_text(errors="replace")


@pytest.mark.parametrize(("name", "value", "kept"), [
    ("remote.origin.url", "file:///elsewhere", False), ("diff.external", "false", False),
    ("core.worktree", "/elsewhere", False), ("core.hooksPath", ".husky", True), ("core.sparseCheckout", "true", True),
])
def test_what_a_worktrees_settings_file_may_say(tmp_path: Path, origin: dict, name: str, value: str, kept: bool) -> None:
    checkout = prepare(tmp_path / "work", origin, 1)
    git("config", "extensions.worktreeConfig", "true", cwd=checkout.path)
    git("config", "--worktree", name, value, cwd=checkout.path)
    admin = Path((checkout.path / ".git").read_text().removeprefix("gitdir:").strip())
    worktrees.clean_settings(checkout.path)
    assert (value in (admin / "config.worktree").read_text()) is kept


@pytest.mark.parametrize("aimed", [False, True])
def test_a_submodules_work_tree_setting_must_lead_to_it(tmp_path: Path, origin: dict, aimed: bool) -> None:
    checkout = prepare(tmp_path / "work", origin, 1)
    source = _repository_with_filter(tmp_path / "source", tmp_path / "ran")
    git("-c", "protocol.file.allow=always", "submodule", "--quiet", "add", str(source), "sub", cwd=checkout.path)
    config = checkout.path / git("rev-parse", "--git-dir", cwd=checkout.path / "sub").strip() / "config"
    if aimed:
        git("config", "--file", str(config), "core.worktree", str(source))
    worktrees._clean_nested(checkout.path)
    assert ("worktree" in config.read_text()) is not aimed


@pytest.mark.parametrize("change", ["edited", "committed", "closed", None])
def test_saving_work_refuses_a_checked_out_submodule(
    tmp_path: Path, origin: dict, change: str | None
) -> None:
    root = tmp_path / "work"
    checkout = prepare(root, origin, 1)
    source = _repository_with_filter(tmp_path / "source", tmp_path / "ran")
    git("-c", "protocol.file.allow=always", "submodule", "--quiet", "add", str(source), "sub", cwd=checkout.path)
    git("config", "user.name", "x", cwd=checkout.path)
    git("config", "user.email", "x@example.com", cwd=checkout.path)
    if change:
        (checkout.path / "sub/file").write_text("six\n")
    if change == "committed":
        git("commit", "-qam", "inner", cwd=checkout.path / "sub")
        git("add", "sub", cwd=checkout.path)
    git("commit", "-qm", "sub", cwd=checkout.path)
    if change == "closed":
        git("submodule", "--quiet", "deinit", "-f", "sub", cwd=checkout.path)
    aside = checkout.path.rename(checkout.path.with_name(checkout.path.name + ".cleanup"))

    with pytest.raises(WorktreeError, match="nested git repository"):
        worktrees.keep_work(root, checkout.record, aside, tmp_path / "dest")


@pytest.mark.parametrize("name", ["gitdir", "commondir"])
def test_a_pipe_in_a_worktrees_records_does_not_hang(tmp_path: Path, origin: dict, name: str) -> None:
    checkout = prepare(tmp_path / "work", origin, 1)
    admin = Path((checkout.path / ".git").read_text().removeprefix("gitdir:").strip())
    (admin / name).unlink()
    os.mkfifo(admin / name)
    with pytest.raises(WorktreeError):
        worktrees.clean_settings(checkout.path)
