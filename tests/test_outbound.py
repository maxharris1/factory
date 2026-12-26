"""What a job sends to GitHub is read before it is sent (lib/outbound.py). Every
fixture token is joined at run time, so this file holds no literal one."""

from __future__ import annotations

import base64
import json
import os
import shutil
import stat
import subprocess
import sys
import time
from pathlib import Path

import pytest

from lib import outbound, remote
from lib.github_actions import GhResult, GitHubReviewActions

ROOT = Path(__file__).resolve().parents[1]
GUARD = ROOT / "bin" / "guard"
TOKEN = "gh" + "p_" + "A1b2C3d4E5" * 4
OTHER = "gh" + "p_" + "Z9y8X7w6V5" * 4
VALUE = "quartz.plover.marsh.heron"
KEY_BODY = "\n".join("Ab1+" * 16 for _ in range(3))
PEM = "-----BEGIN " + "PRIVATE KEY-----\n" + KEY_BODY + "\n-----END " + "PRIVATE KEY-----\n"


def script(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    path.chmod(0o755)
    return path


@pytest.fixture
def env(tmp_path: Path) -> dict[str, str]:
    """A job's environment: the guard, a gh that records its call, an ssh that
    runs the remote command here, and a job secret under a secret's name."""
    script(
        tmp_path / "tools/gh",
        f'#!/bin/sh\nfor a in "$@"; do printf "%s\\n" "$a"; done >> {tmp_path}/sent\n'
        f'for a in "$@"; do case $a in *@/*|/*) cat "${{a#*@}}" >> {tmp_path}/sent;; esac; done\n'
        f'case "$*" in *-) cat >> {tmp_path}/sent;; esac\nexit 7\n',
    )
    ssh = script(tmp_path / "ssh", '#!/bin/sh\nfor last; do :; done\nexec sh -c "$last"\n')
    base = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    return {
        **base,
        "PATH": f"{GUARD}:{tmp_path}/tools:{os.environ['PATH']}",
        "HOME": str(tmp_path),
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_SSH_COMMAND": str(ssh),
        "GIT_SSH_VARIANT": "simple",
        "GIT_AUTHOR_NAME": "a", "GIT_AUTHOR_EMAIL": "a@example.com",
        "GIT_COMMITTER_NAME": "a", "GIT_COMMITTER_EMAIL": "a@example.com",
        "JOB_TOKEN": VALUE,
    }


def run(env: dict[str, str], cwd: Path, *argv: str, stdin: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.run(argv, cwd=cwd, env=env, input=stdin, capture_output=True, text=True, timeout=60)


# --- gh -------------------------------------------------------------------------


@pytest.mark.parametrize("secret", [TOKEN, PEM, VALUE])
@pytest.mark.parametrize(
    "argv",
    [
        ("api", "repos/o/r/issues/1/comments", "-F", "body=@handoff.md"),
        ("api", "repos/o/r/issues/1/comments", "-Fbody=@handoff.md"),
        ("api", "repos/o/r/issues/1/comments", "--field=body=@handoff.md"),
        ("api", "repos/o/r/issues/1/comments", "--input", "handoff.md"),
        ("pr", "comment", "1", "--body-file", "handoff.md"),
        ("pr", "comment", "1", "-Fhandoff.md"),
        ("pr", "comment", "1", "--attach", "handoff.md#log"),
        ("pr", "create", "-dFhandoff.md", "-t", "x"),
        ("pr", "review", "1", "-cFhandoff.md"),
        ("pr", "comment", "1", "--body-file", "/dev/stdin"),
        ("gist", "create", "-d", "notes"),
        ("workflow", "run", "x.yml", "--json"),
        ("variable", "set", "NAME"),
        ("-R", "o/r", "variable", "set", "NAME"),
        ("gist", "new"),
        ("gist", "new", "-f", "README.md"),
        ("gist", "create", "-pd", "README.md"),
        ("gist", "-d", "x", "new"),
        ("--title", "secret", "pr", "create", "--body", "SECRET"),
        ("workflow", "run", "x.yml", "--json=true"),
        ("pr", "create", "--title", "t", "--body", "SECRET"),
        ("issue", "edit", "1", "--title=SECRET"),
        ("api", "graphql", "-f", "query=mutation{x(body:\"SECRET\")}"),
        ("pr", "comment", "1", "--body-file", "-"),
        ("api", "repos/o/r/issues/1/comments", "-F", "body=@-"),
        ("api", "repos/o/r/issues/1/comments", "--input=-"),
    ],
)
def test_gh_is_not_run_when_any_text_it_would_send_reads_as_a_secret(tmp_path, env, argv, secret) -> None:
    (tmp_path / "handoff.md").write_text(f"done\n{secret}\n")
    (tmp_path / "README.md").write_text("plain\n")

    result = run(env, tmp_path, "gh", *(a.replace("SECRET", secret) for a in argv), stdin=f"x\n{secret}\n")

    assert result.returncode == 1, result.stderr
    assert not (tmp_path / "sent").exists()
    assert "nothing was sent" in result.stderr
    assert secret.strip() not in result.stderr + result.stdout


def test_gh_reads_a_pipe_once_and_the_real_gh_gets_the_same_text(tmp_path, env) -> None:
    bad = run(env, tmp_path, "bash", "-c", f"gh pr comment 1 --body-file <(echo {TOKEN})")
    assert (bad.returncode, (tmp_path / "sent").exists()) == (1, False)

    good = run(env, tmp_path, "bash", "-c", "gh pr comment 1 --body-file <(echo hello there)")
    assert good.returncode == 7
    assert "hello there" in (tmp_path / "sent").read_text()


def test_gh_passes_plain_calls_through_with_their_arguments_input_and_status(tmp_path, env) -> None:
    (tmp_path / "handoff.md").write_text("all good\n")
    calls = ["env", "-u", "GH_TOKEN", "gh", "api", "x", "-F", f"body=@{tmp_path}/handoff.md", "a b", ""]
    assert run(env, tmp_path, *calls).returncode == 7
    assert (tmp_path / "sent").read_text() == f"api\nx\n-F\nbody=@{tmp_path}/handoff.md\na b\n\nall good\n"

    assert run(env, tmp_path, "gh", "pr", "comment", "-F", "-", stdin="typed").returncode == 7
    assert (tmp_path / "sent").read_text().endswith("typed")


@pytest.mark.parametrize("before", [(), ("-R", "o/r"), ("--repo", "o/r")])
def test_a_repository_secret_may_be_set(tmp_path, env, before) -> None:
    result = run(env, tmp_path, "gh", *before, "secret", "set", "X", "--body", TOKEN)

    assert (tmp_path / "sent").exists(), result.stderr


def test_gh_reads_a_large_file_across_the_pieces_it_is_read_in(tmp_path, env) -> None:
    for start in (outbound.PIECE_BYTES - 10, outbound.PIECE_BYTES + 5):
        (tmp_path / "asset").write_bytes(b"." * start + TOKEN.encode() + b"." * 99)
        assert run(env, tmp_path, "gh", "release", "upload", "v1", "asset").returncode == 1
    (tmp_path / "asset").write_bytes(b"." * (outbound.MAX_FILE_BYTES + 1))
    assert run(env, tmp_path, "gh", "release", "upload", "v1", "asset").returncode == 7


@pytest.mark.parametrize("argv", [
    ("api", "repos/o/r/pulls/1/comments", "-f", "body=x", "-f", "path=notes.py"),
    ("api", "repos/o/r/pulls/1/comments", "--raw-field=path=notes.py"),
    ("api", "repos/o/r/pulls/1/comments", "-F", "path=notes.py"),
    ("pr", "diff", "1", "--", "notes.py"),
    ("pr", "comment", "1", "--body", "xai-" + "grok-code-fast-1-0825"),
    ("pr", "create", "--head", "sk-" + "123-add-the-new-login-page"),
    ("pr", "create", "--head", "sk-" + "1234-add-oauth2-login-flow"),
])
def test_gh_may_name_a_file_it_does_not_send_and_a_model_or_branch(tmp_path, env, argv) -> None:
    (tmp_path / "notes.py").write_text(TOKEN)
    result = run(env, tmp_path, "gh", *argv)
    assert result.returncode == 7, result.stderr


def test_gh_reads_no_input_for_a_body_that_is_a_dash(tmp_path, env) -> None:
    read, write = os.pipe()
    try:
        result = subprocess.run(
            ["gh", "pr", "comment", "1", "--body", "-", "--repo", "o/r"], cwd=tmp_path, env=env, stdin=read, timeout=30
        )
    finally:
        os.close(read)
        os.close(write)
    assert result.returncode == 7


@pytest.mark.parametrize("words", [("pr", "comment", "1", "--body=-"), ("api", "x", "-f", "body=-"), ("pr", "diff", "-")])
def test_gh_reads_no_input_for_text_that_ends_in_a_dash(words) -> None:
    assert not any(outbound._names_input(words, index) for index in range(len(words)))


def test_gh_with_its_input_closed_sends_an_empty_one(tmp_path, env) -> None:
    result = run(env, tmp_path, "sh", "-c", "gh pr comment 1 -F - <&-")
    assert (result.returncode, result.stderr) == (7, "")


def test_a_long_argument_is_read_in_a_moment(tmp_path, env) -> None:
    started = time.monotonic()
    assert run(env, tmp_path, "gh", "pr", "comment", "1", "--body", "=" * 60_000).returncode == 7
    assert time.monotonic() - started < 10


@pytest.mark.parametrize("call", ["exec {}", "{}"])
@pytest.mark.parametrize("folders", ["W:G:R", "G:W:R", "G:W:G:R", "W:G:W2:G:R", "G:R:W", "W:G:G:R"])
@pytest.mark.parametrize("words", [("git", "--version"), ("gh", "--version"), ("gh", "pr", "comment", "1", "-F", "-")])
def test_a_wrapper_that_runs_the_guard_reaches_the_real_one(tmp_path, env, call, folders, words) -> None:
    for name in ("W", "W2"):
        script(tmp_path / name / words[0], "#!/bin/sh\n" + call.format(f'{GUARD}/{words[0]} "$@"') + "\n")
    places = {"G": str(GUARD), "R": env["PATH"].partition(":")[2]}
    path = ":".join(places.get(name, f"{tmp_path}/{name}") for name in folders.split(":"))
    result = run({**env, "PATH": path}, tmp_path, *words, stdin="hi")
    assert result.returncode == {"git": 0, "gh": 7}[words[0]], result.stderr


@pytest.mark.parametrize("name", ["git", "gh"])
def test_a_wrapper_with_nothing_behind_the_guard_ends(tmp_path, env, name) -> None:
    script(tmp_path / f"front/{name}", f'#!/bin/sh\nexec {GUARD}/{name} "$@"\n')
    (tmp_path / "front/python3").symlink_to(sys.executable)
    result = run({**env, "PATH": f"{tmp_path}/front:{GUARD}"}, tmp_path, name, "--version")
    assert (result.returncode, result.stderr) == (127, f"{name}: not found\n")


@pytest.mark.parametrize("name", ["git", "gh"])
def test_a_guard_that_is_last_on_the_path_finds_the_one_in_front(tmp_path, env, name) -> None:
    folders = f"{tmp_path}/tools:{os.environ['PATH']}:{GUARD}"
    result = run({**env, "PATH": folders}, tmp_path, f"{GUARD}/{name}", "--version")
    assert result.returncode == {"git": 0, "gh": 7}[name], result.stderr


def test_gh_missing_behind_the_guard_is_not_found(tmp_path, env) -> None:
    (tmp_path / "bare").mkdir()
    for tool in ("python3", "sh"):
        (tmp_path / "bare" / tool).symlink_to(shutil.which(tool))
    assert run({**env, "PATH": f"{GUARD}:{tmp_path}/bare"}, tmp_path, "gh", "x").returncode == 127


# --- git push -------------------------------------------------------------------


@pytest.fixture
def repo(tmp_path: Path, env: dict[str, str]) -> Path:
    """A checkout of host:<bare repo>, whose main holds one commit."""
    run(env, tmp_path, "git", "init", "-q", "--bare", "-b", "main", "origin.git")
    run(env, tmp_path, "git", "init", "-q", "-b", "main", "work")
    work = tmp_path / "work"
    run(env, work, "git", "remote", "add", "origin", f"host:{tmp_path}/origin.git")
    commit(env, work, "readme.txt", "hello\n")
    assert push(env, work, "main").returncode == 0
    run(env, work, "git", "remote", "set-head", "origin", "main")
    run(env, work, "git", "checkout", "-q", "-b", "job")
    return work


def commit(env: dict[str, str], work: Path, name: str, text: str, message: str = "change") -> None:
    (work / name).write_text(text)
    run(env, work, "git", "add", name)
    assert run(env, work, "git", "commit", "-q", "-m", message).returncode == 0


def push(env: dict[str, str], work: Path, *args: str, git: str = "git") -> subprocess.CompletedProcess[str]:
    return run(env, work, git, "push", "-q", "origin", *args)


def branches(tmp_path: Path, env: dict[str, str]) -> set[str]:
    listed = run(env, tmp_path, "git", "-C", "origin.git", "for-each-ref", "--format=%(refname)").stdout
    return set(listed.split())


@pytest.mark.parametrize("secret", [TOKEN, PEM, VALUE])
def test_a_push_whose_commit_adds_a_secret_sends_nothing(tmp_path, env, repo, secret) -> None:
    commit(env, repo, "config.txt", f"a\n{secret}\n")

    result = push(env, repo, "job")

    assert result.returncode != 0
    assert branches(tmp_path, env) == {"refs/heads/main"}
    assert "config.txt" in result.stderr
    assert secret.strip() not in result.stderr


def test_a_secret_a_later_commit_removed_is_still_refused(tmp_path, env, repo) -> None:
    commit(env, repo, "config.txt", TOKEN)
    commit(env, repo, "config.txt", "clean")
    assert push(env, repo, "job").returncode != 0
    assert branches(tmp_path, env) == {"refs/heads/main"}


def test_a_secret_in_a_commit_or_tag_message_is_refused(tmp_path, env, repo) -> None:
    run(env, repo, "git", "tag", "-a", "v1", "-m", f"see {TOKEN}")
    assert push(env, repo, "v1").returncode != 0
    commit(env, repo, "a.txt", "a", message=f"use {TOKEN}")
    assert push(env, repo, "job").returncode != 0
    assert branches(tmp_path, env) == {"refs/heads/main"}


def test_a_merge_counts_only_what_no_parent_holds(tmp_path, env, repo) -> None:
    commit(env, repo, "a.txt", "job\n")
    run(env, repo, "git", "checkout", "-q", "main")
    commit(env, repo, "a.txt", "main\n")
    assert push(env, repo, "main").returncode == 0
    run(env, repo, "git", "checkout", "-q", "job")
    run(env, repo, "git", "merge", "-q", "main")
    (repo / "a.txt").write_text(f"{TOKEN}\n")
    run(env, repo, "git", "commit", "-q", "-a", "-m", "merge")
    assert push(env, repo, "job").returncode != 0

    (repo / "a.txt").write_text("both\n")
    run(env, repo, "git", "commit", "-q", "-a", "--amend", "-m", "merge")
    assert push(env, repo, "job").returncode == 0


@pytest.mark.parametrize(
    "words",
    [
        ("push", "--no-verify", "origin", "job"),
        ("push", "origin", "job", "--no-verif"),
        ("-c", "core.hooksPath=/dev/null", "push", "origin", "job"),
        ("-C", ".", "push", "origin", "job"),
        ("--no-pager", "push", "-u", "origin", "HEAD:job"),
    ],
)
def test_no_flag_or_setting_turns_the_check_off(tmp_path, env, repo, words) -> None:
    run(env, repo, "git", "config", "core.hooksPath", "/dev/null")
    commit(env, repo, "config.txt", TOKEN)
    assert run(env, repo, "git", *words).returncode != 0
    assert branches(tmp_path, env) == {"refs/heads/main"}


def test_text_the_remote_already_holds_may_move_and_be_pushed_again(tmp_path, env, repo) -> None:
    real = outbound.real_binary("git", env)[0]
    run(env, repo, "git", "checkout", "-q", "main")
    commit(env, repo, "fixture.txt", f"{TOKEN}\n{PEM}")
    assert run(env, repo, real, "push", "-q", "origin", "main").returncode == 0
    run(env, repo, "git", "checkout", "-q", "-B", "job")
    commit(env, repo, "copy.txt", f"{TOKEN}\n{PEM}")
    assert push(env, repo, "job").returncode == 0

    commit(env, repo, "copy.txt", OTHER)
    assert push(env, repo, "job").returncode != 0


def test_a_push_to_a_path_on_this_machine_is_not_read(tmp_path, env, repo) -> None:
    commit(env, repo, "config.txt", TOKEN)
    assert run(env, repo, "git", "push", "-q", f"{tmp_path}/origin.git", "job").returncode == 0


def test_what_another_remote_holds_is_still_read_for_this_one(tmp_path, env, repo) -> None:
    run(env, tmp_path, "git", "init", "-q", "--bare", "copy.git")
    run(env, tmp_path, "git", "init", "-q", "--bare", "other.git")
    run(env, repo, "git", "remote", "add", "copy", f"{tmp_path}/copy.git")
    run(env, repo, "git", "remote", "add", "other", f"host:{tmp_path}/other.git")
    commit(env, repo, "config.txt", TOKEN)
    assert run(env, repo, "git", "push", "-q", "copy", "job").returncode == 0
    assert push(env, repo, "job").returncode != 0
    assert run(env, repo, "git", "push", "-q", "other", "job").returncode != 0
    assert run(env, repo, "git", "push", "-q", f"host:{tmp_path}/other.git", "job").returncode != 0
    assert run(env, repo, "git", "push", "-q", "other", "main").returncode == 0


def test_a_fixture_of_a_base_branch_with_any_name_may_be_copied(tmp_path, env, repo) -> None:
    real = outbound.real_binary("git", env)[0]
    run(env, repo, "git", "checkout", "-q", "-b", "develop")
    commit(env, repo, "fixture.txt", TOKEN)
    assert run(env, repo, real, "push", "-q", "origin", "develop").returncode == 0
    run(env, repo, "git", "checkout", "-q", "-b", "topic")
    commit(env, repo, "copy.txt", TOKEN)
    assert push(env, repo, "topic").returncode == 0


def test_a_first_commit_is_read_whatever_log_shows(tmp_path, env, repo) -> None:
    run(env, repo, "git", "config", "log.showRoot", "false")
    run(env, repo, "git", "checkout", "-q", "--orphan", "fresh")
    commit(env, repo, "config.txt", TOKEN)
    assert push(env, repo, "fresh").returncode != 0


def test_a_repositorys_own_hook_runs_with_the_pushs_own_settings(tmp_path, env, repo) -> None:
    script(repo / "theirs/pre-push", f"#!/bin/sh\ngit config --get-all core.hooksPath > {tmp_path}/own\n"
                                     f"git config my.key >> {tmp_path}/own\nexit 0\n")
    commit(env, repo, "a.txt", "a")
    words = ("-c", "my.key=v", "-c", "core.hooksPath=theirs", "push", "-q", "origin", "job")
    assert run(env, repo, "git", *words).returncode == 0
    assert (tmp_path / "own").read_text() == "theirs\nv\n"


def test_a_branch_delete_is_pushed(tmp_path, env, repo) -> None:
    commit(env, repo, "a.txt", "a")
    assert push(env, repo, "job").returncode == 0
    assert push(env, repo, "--delete", "job").returncode == 0
    assert branches(tmp_path, env) == {"refs/heads/main"}


@pytest.mark.parametrize("folder", [".git/hooks", "tools/hooks"])
def test_the_repositorys_own_hook_still_runs_and_no_verify_skips_only_it(tmp_path, env, repo, folder) -> None:
    script(repo / folder / "pre-push", f'#!/bin/sh\n{{ echo "$1"; cat; }} >> {tmp_path}/own\nexit 1\n')
    if folder == "tools/hooks":
        run(env, repo, "git", "config", "core.hooksPath", folder)
    commit(env, repo, "a.txt", "a")

    assert push(env, repo, "job").returncode != 0
    own = (tmp_path / "own").read_text()
    assert own.startswith("origin\nrefs/heads/job ")
    assert push(env, repo, "job", "--no-verify").returncode == 0
    assert (tmp_path / "own").read_text() == own


@pytest.mark.parametrize("folders", ["G:W:R", "G:W:G:R", "W:G:R"])
def test_a_push_through_a_wrapper_runs_the_repositorys_hook_once(tmp_path, env, repo, folders) -> None:
    script(tmp_path / "W/git", f'#!/bin/sh\nexec {GUARD}/git "$@"\n')
    places = {"G": str(GUARD), "W": f"{tmp_path}/W", "R": env["PATH"].partition(":")[2]}
    env = {**env, "PATH": ":".join(places[name] for name in folders.split(":"))}
    script(repo / ".git/hooks/pre-push", f"#!/bin/sh\necho ran >> {tmp_path}/ran\n")
    (repo / "a.txt").write_text("plain\n")
    run(env, repo, "git", "add", ".")
    run(env, repo, "git", "commit", "-qm", "one")
    skipped = run(env, repo, "git", "push", "--no-verify", "origin", "HEAD:refs/heads/one")
    assert (skipped.returncode, (tmp_path / "ran").exists()) == (0, False), skipped.stderr
    pushed = run(env, repo, "git", "push", "origin", "HEAD:refs/heads/two")
    assert (pushed.returncode, (tmp_path / "ran").read_text()) == (0, "ran\n"), pushed.stderr


def test_the_box_starts_the_guard_with_its_own_python(tmp_path, env) -> None:
    script(tmp_path / "old/python3", "#!/bin/sh\nexit 127\n")
    env = {**env, "PATH": f"{GUARD}:{tmp_path}/old:{env['PATH'].partition(':')[2]}"}
    assert run(env, tmp_path, "gh", "x").returncode == 127
    assert run({**env, outbound.PYTHON_ENV: sys.executable}, tmp_path, "gh", "x").returncode == 7


def test_git_passes_every_other_command_through(tmp_path, env, repo) -> None:
    assert run(env, repo, "git", "log", "--format=%s", "-1").stdout == "change\n"
    assert run(env, repo, "git", "commit", "--allow-empty", "-qm", "push a b").returncode == 0
    assert run(env, repo, "git", "log", "--format=%s", "-1").stdout == "push a b\n"
    assert run(env, repo, "git", "nonesuch").returncode == 1


def test_an_installed_hook_checks_a_push_made_without_the_guards_path(tmp_path, env, repo) -> None:
    bare = {**env, "PATH": env["PATH"].removeprefix(f"{GUARD}:")}
    for _ in range(2):
        assert run(bare, tmp_path, str(GUARD / "install-hook"), str(repo)).returncode == 0
    commit(env, repo, "config.txt", TOKEN)
    assert push(bare, repo, "job").returncode != 0
    assert push(env, repo, "job").returncode != 0
    assert branches(tmp_path, env) == {"refs/heads/main"}
    commit(env, repo, "config.txt", "x")
    run(env, repo, "git", "reset", "-q", "--soft", "main")
    run(env, repo, "git", "commit", "-q", "-m", "clean")
    assert push(bare, repo, "job").returncode == 0


def test_an_installed_hook_whose_guard_is_gone_lets_the_push_go_and_says_so(tmp_path, env, repo) -> None:
    root = tmp_path / "it's a root"
    shutil.copytree(GUARD, root / "bin/guard")
    shutil.copytree(ROOT / "lib", root / "lib", ignore=shutil.ignore_patterns("*.pyc", "dashboard*"))
    bare = {**env, "PATH": env["PATH"].removeprefix(f"{GUARD}:")}
    assert run(bare, tmp_path, str(root / "bin/guard/install-hook"), str(repo)).returncode == 0
    commit(env, repo, "config.txt", TOKEN)
    assert push(bare, repo, "job").returncode != 0
    shutil.rmtree(root)
    result = push(bare, repo, "job")
    assert (result.returncode, "is gone" in result.stderr) == (0, True)


def test_the_install_leaves_a_repository_that_uses_git_lfs(tmp_path, env, repo) -> None:
    install = (str(GUARD / "install-hook"), str(repo))
    assert run(env, tmp_path, *install).returncode == 0
    commit(env, repo, ".gitattributes", "*.bin filter=lfs -text\n")
    assert run(env, tmp_path, *install).returncode == 0
    assert not (repo / ".git/hooks/pre-push").exists()


def test_the_install_leaves_a_repositorys_own_hook(tmp_path, env, repo) -> None:
    own = script(repo / ".git/hooks/pre-push", "#!/bin/sh\nexit 0\n")
    assert run(env, tmp_path, str(GUARD / "install-hook"), str(repo)).returncode == 0
    assert own.read_text() == "#!/bin/sh\nexit 0\n"


# --- values and masking -----------------------------------------------------------


def jwt(**claims: str) -> str:
    def part(value: dict) -> str:
        return base64.urlsafe_b64encode(json.dumps(value).encode()).decode().rstrip("=")

    return ".".join((part({"alg": "HS256"}), part(claims), "c2lnbmF0dXJl" * 2))


def test_a_value_made_to_be_published_is_not_a_secret() -> None:
    for text in (
        "AK" + "IA" + "IOSFODNN7EXAMPLE",
        jwt(role="anon", iss="supabase"),
        jwt(role="service_role", iss="supabase-demo"),
        "if '-----BEGIN " + "PRIVATE KEY-----' in text: at " + "ab12" * 10,
        "sk-" + "toggleable__label-arrow",
        jwt(sub="1234567890", name="John Doe"),
    ):
        assert not list(outbound.find(text.encode())), text
    assert list(outbound.find(jwt(role="service_role", iss="supabase").encode()))


@pytest.mark.parametrize("written", [
    lambda key: key, lambda key: json.dumps(key), lambda key: json.dumps(json.dumps(key)),
    lambda key: key.replace("\n", "\n# "), lambda key: key.replace("\n", "\\\n"),
    lambda key: key.replace("\n", "\n    "), lambda key: key.replace("\n", "\r\n"),
    lambda key: key.replace("\n", "\n// "), lambda key: key.replace("\n", "\n * "),
    lambda key: key.replace("\n", "\n- "), lambda key: key.replace("\n", "\n; "),
    lambda key: json.dumps(key.replace("Ab1+", "Ab1/")).replace("/", "\\/"),
])
@pytest.mark.parametrize("lines", ["", "Version: GnuPG v2\n\n", "Proc-Type: 4,ENCRYPTED\nDEK-Info: AES-256-CBC,0A1B\n\n"])
def test_a_private_key_is_found_and_masked_however_it_is_written(written, lines) -> None:
    text = written(PEM.replace("-----\nAb1+", f"-----\n{lines}Ab1+", 1))
    assert [name for name, _ in outbound.find(text.encode())] == ["private-key"]
    assert "Ab1" not in outbound.mask(text)


def test_a_key_with_hyphens_is_no_name_made_of_words() -> None:
    for key in ("sk-" + "0b9f3c1e-77aa-4c1d-9e55-1f2e3d4c5b6a", "sk-" + "Ab3-dE9_kLm2-Qr7xYz01-t"):
        assert [name for name, _ in outbound.find(key.encode())] == ["api-key"]


def test_only_long_values_of_secret_names_that_are_not_paths_count() -> None:
    environ = {
        "API_KEY": VALUE, "ORCH_JOB_PROOF": "p" * 20, "DB_PASSWORD": "short",
        "REGISTRY_PASSWORD": "r" * 20, "CANONICAL_API_KEY": "c" * 20, "SECRET_URL": "https://u:pw@example.com",
        "NEXT_PUBLIC_API_KEY": "p" * 30, "TOKEN_ENDPOINT": "https://auth.example.com/token",
        "SECRET_LINK": "https://auth.example.com/token", "AWS_SECRET_NAME": "prod/service/database",
        "VAULT_SECRET_ID": "v" * 20, "GH_PUBLIC_REPO_TOKEN": "g" * 20,
        "SUPABASE_ANON_KEY": "a" * 20, "STRIPE_PUBLISHABLE_KEY": "s" * 20, "SSH_PUBLIC_KEY": "k" * 20,
        "GOPRIVATE": "example.com/private", "AWS_SECRET_ARN": "arn:aws:service:prod/database",
        "KEY_FILE_TOKEN": "/home/bot/some/long/path", "MAX_TOKENS": "1" * 20, "PLAIN": "x" * 40,
    }
    assert set(outbound.secret_values(environ)) == {
        VALUE.encode(), b"p" * 20, b"r" * 20, b"c" * 20, b"v" * 20, b"g" * 20, b"https://u:pw@example.com",
    }


def test_mask_hides_each_secret_and_leaves_the_rest() -> None:
    assert outbound.mask(f"a {TOKEN} b\n{PEM}c") == "a [redacted] b\n[redacted]\nc"
    assert outbound.mask("plain é text") == "plain é text"
    marker = "<!-- followup id=" + "ab12" * 10 + " -->"
    header = PEM.partition("\n")[0]
    for quoted in (f"misses `{header}` lines\n\n{marker}", f"{header}\n\n{marker}"):
        assert outbound.mask(quoted) == quoted
    assert outbound.mask(f"{header}\n{KEY_BODY}\n\n{marker}") == f"[redacted]\n\n{marker}"
    escaped = PEM.replace("\n", "\\n")
    assert outbound.mask(f'k = "{escaped}"') == 'k = "[redacted]\\n"'


def test_what_the_control_process_posts_is_masked() -> None:
    calls: list[list[str]] = []

    def runner(argv, timeout):
        calls.append(list(argv))
        return GhResult(0, "{}", "")

    GitHubReviewActions(runner=runner).post_issue_comment("o/r", 1, f"see {TOKEN}")

    assert calls[0][-2:] == ["-f", "body=see [redacted]"]


# --- a job's start -----------------------------------------------------------------


def test_a_device_start_puts_the_guard_first_and_the_hook_in_its_checkout(tmp_path, env) -> None:
    target = remote.RemoteTarget("mac", "mac-bot", "bot", str(tmp_path / "root"), "job1", tag="a" * 32)
    Path(target.job_dir).mkdir(parents=True)
    run(env, Path(target.job_dir), "git", "init", "-q", ".")
    start = remote.start_script(
        target, ["/bin/sh", "-c", f"{{ command -v gh; command -v git; }} > {tmp_path}/found"], {}, outbound_guard=str(GUARD)
    )
    result = run({**env, "PATH": os.environ["PATH"]}, tmp_path, "sh", "-c", start)
    assert result.returncode == 0, result.stderr
    assert (tmp_path / "found").read_text().split() == [f"{GUARD}/gh", f"{GUARD}/git"]
    hook = Path(target.job_dir, ".git/hooks/pre-push")
    assert str(GUARD) in hook.read_text() and hook.stat().st_mode & stat.S_IXUSR


def test_a_device_without_the_guard_still_starts_and_says_so(tmp_path, env) -> None:
    target = remote.RemoteTarget("mac", "mac-bot", "bot", str(tmp_path / "root"), "job1", tag="a" * 32)
    Path(target.job_dir).mkdir(parents=True)
    start = remote.start_script(target, ["/bin/echo", "ran"], {}, outbound_guard=str(tmp_path / "none"))
    result = run(env, tmp_path, "sh", "-c", start)
    assert (result.returncode, result.stdout) == (0, "ran\n")
    assert "outbound guard: not on this device" in result.stderr


def test_a_device_without_python3_starts_without_the_guard_and_says_so(tmp_path, env) -> None:
    script(tmp_path / "old/python3", "#!/bin/sh\nexit 127\n")
    target = remote.RemoteTarget("mac", "mac-bot", "bot", str(tmp_path / "root"), "job1", tag="a" * 32)
    Path(target.job_dir).mkdir(parents=True)
    start = remote.start_script(target, ["/bin/sh", "-c", "command -v gh"], {}, outbound_guard=str(GUARD))
    result = run({**env, "PATH": f"{tmp_path}/old:{tmp_path}/tools:{os.environ['PATH']}"}, tmp_path, "sh", "-c", start)
    assert (result.returncode, result.stdout) == (0, f"{tmp_path}/tools/gh\n")
    assert "outbound guard: no python3" in result.stderr
