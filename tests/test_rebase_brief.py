"""The rebase brief rebases onto the project base and pushes with a lease, never a merge (#1415)."""

from __future__ import annotations

import re
import shlex
import subprocess
from pathlib import Path

import pytest

from lib.brief import brief_kind, render_brief
from lib.dispatch.shared_rules import RebaseStep
from lib.factory_md import parse_factory_context
from lib.handoff import parse_header_line
from lib.queue import Job
from tests.regenerate_brief_snapshots import BOX_FACTORY_ROOT, FACTORY_MD, HEAD, REMOTE_DEVICE, _job
from tests.test_brief import contradictions_in

BRANCH = "factory/issue-42"


def rebase_job(base: str, branch: str | None = BRANCH) -> Job:
    return _job("fix", "claude", 1, HEAD, {"kind": "rebase", "base_branch": base, "gitBranchName": branch})


def render(job: Job, place: str) -> str:
    if place == "remote":
        return render_brief(
            job,
            bot="claude-bot",
            context=None,
            context_note="no factory.md on dev",
            remote_device=REMOTE_DEVICE,
            factory_root="/home/claude-bot/factory",
        )
    context, findings = parse_factory_context(FACTORY_MD)
    assert context is not None, findings
    return render_brief(job, bot="claude-bot", context=context, context_ref="dev", factory_root=BOX_FACTORY_ROOT)


def section(text: str, title: str) -> str:
    return text.split(f"## {title}\n", 1)[1].split("\n## ", 1)[0]


@pytest.fixture(params=["main", "dev"])
def base(request: pytest.FixtureRequest) -> str:
    return request.param


@pytest.fixture(params=["box", "remote"])
def place(request: pytest.FixtureRequest) -> str:
    return request.param


@pytest.fixture
def text(place: str, base: str) -> str:
    return render(rebase_job(base), place)


@pytest.fixture
def method(text: str) -> str:
    return section(text, "Method")


def test_brief_kind_is_rebase(text: str) -> None:
    assert brief_kind(rebase_job("main")) == "rebase"
    assert brief_kind(_job("fix", "claude", 1, HEAD, {"kind": "merge-only"})) == "merge-only"
    assert text.startswith("# Factory job brief: rebase\n")


def test_fetches_and_rebases_onto_the_job_base(text: str, method: str, base: str) -> None:
    assert f"`git fetch origin {base}`" in method
    assert f"`git rebase origin/{base}`" in method
    assert set(re.findall(r"origin/([\w/-]+)", text)) == {base}


def test_never_rebase_merges_never_merges(text: str, method: str) -> None:
    assert method.count("--rebase-merges") == 1
    assert "without `--rebase-merges`" in method
    assert len(re.findall(r"git merge\b", text)) == method.count("Never run `git merge`") == 1


def test_rebase_method_has_seven_repository_independent_steps(method: str) -> None:
    steps = re.findall(r"^(\d+)\. (.+)$", method, re.MULTILINE)
    assert [int(number) for number, _ in steps] == list(range(1, 8))
    assert "Resolve each conflict" in steps[2][1]
    assert "git rev-list --merges" in steps[3][1]
    assert "Run only the tests for the files you touched" in steps[4][1]
    assert "git push --force-with-lease" in steps[5][1]
    assert "Post the ready handoff" in steps[6][1]
    assert "Supabase" not in method
    assert "types command" not in method


def test_checks_for_no_merge_commits(method: str, base: str) -> None:
    assert f"`git rev-list --merges origin/{base}..HEAD` prints nothing" in method


def test_pushes_with_a_lease_on_the_branch_and_head(text: str, method: str) -> None:
    assert f"`git push --force-with-lease={BRANCH}:{HEAD} origin HEAD:{BRANCH}`" in method
    assert "Never push with a bare `--force`." in method
    assert re.search(r"push --force(?!-with-lease)", text) is None
    assert re.search(r"push\b[^\n`]* -f\b", text) is None


@pytest.mark.parametrize("branch", [None, "not a branch"])
def test_an_unknown_branch_prints_a_placeholder(branch: str | None) -> None:
    method = section(render(rebase_job("main", branch), "box"), "Method")
    assert f"`git push --force-with-lease=<pr-branch>:{HEAD} origin HEAD:<pr-branch>`" in method
    assert "Check out `<pr-branch>`" in method


def test_unresolvable_conflict_aborts_and_asks(text: str, method: str) -> None:
    (paragraph,) = [line for line in method.splitlines() if "git rebase --abort" in line]
    assert "wall-clock budget" in paragraph
    steps = [
        "`git diff --name-only --diff-filter=U`",
        f"`git rebase --abort 2>/dev/null; git reset --hard {HEAD}`",
        f"`git rev-parse HEAD` prints `{HEAD}`",
        "push nothing",
        "`questions` handoff that names each file",
    ]
    positions = [paragraph.index(step) for step in steps]
    assert positions == sorted(positions)
    assert "Post only this job's handoff, or a `questions` handoff." in text
    assert "and message no other bot" in text


def test_wall_clock_line_pushes_nothing(text: str) -> None:
    assert "Near it, take the conflict steps above: push nothing and post `questions`." in section(text, "Job")
    assert "push what you have" not in text


def test_no_contradiction_in_the_rebase_brief(text: str) -> None:
    assert contradictions_in(text) == []
    assert "no rebase, no force-push" not in text


def git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True)


def commit(repo: Path, name: str, text: str) -> str:
    (repo / name).write_text(text)
    git(repo, "add", name)
    assert git(repo, "commit", "-q", "-m", name).returncode == 0
    return git(repo, "rev-parse", "HEAD").stdout.strip()


@pytest.fixture
def git_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    for key in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{key}_NAME", "t")
        monkeypatch.setenv(f"GIT_{key}_EMAIL", "t@example.com")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    commit(repo, "a.txt", "base\n")
    return repo


@pytest.mark.parametrize("stage", ["conflicted", "finished"])
def test_budget_cleanup_restores_the_original_head(git_repo: Path, stage: str) -> None:
    repo = git_repo
    git(repo, "checkout", "-q", "-b", BRANCH)
    head = commit(repo, "a.txt", "branch\n")
    git(repo, "checkout", "-q", "main")
    commit(repo, "a.txt" if stage == "conflicted" else "b.txt", "main\n")
    git(repo, "checkout", "-q", BRANCH)
    rebase = git(repo, "rebase", "main")
    assert (rebase.returncode != 0) == (stage == "conflicted")
    assert git(repo, "rev-parse", "HEAD").stdout.strip() != head

    job = _job("fix", "claude", 1, head, {"kind": "rebase", "base_branch": "main", "gitBranchName": BRANCH})
    method = section(render(job, "box"), "Method")
    (paragraph,) = [line for line in method.splitlines() if "git rebase --abort" in line]
    cleanup = re.search(r"run `([^`]*git rebase --abort[^`]*)`", paragraph)
    assert cleanup is not None, paragraph
    subprocess.run(cleanup.group(1), shell=True, cwd=repo, capture_output=True)

    assert git(repo, "rev-parse", "HEAD").stdout.strip() == head
    assert git(repo, "status", "--porcelain").stdout == ""
    assert git(repo, "rev-parse", "-q", "--verify", "REBASE_HEAD").returncode != 0
    assert "rebase" not in git(repo, "status").stdout


ONTO_FROM = "b" * 40
STEP = {"from_state": "review", "from_head": HEAD, "round": 1}


def job_with_step(rebase: dict[str, object], base: str = "main", head: str = HEAD) -> Job:
    return _job("fix", "claude", 1, head, {
        "kind": "rebase", "base_branch": base, "gitBranchName": BRANCH, "rebase": rebase,
    })


def test_onto_from_rebases_only_the_commits_above_the_old_base(place: str) -> None:
    text = render(job_with_step({**STEP, "onto_from": ONTO_FROM}), place)
    method = section(text, "Method")
    assert f"`git rebase --onto origin/main {ONTO_FROM}`, without `--rebase-merges`." in method
    assert "`git rebase origin/main`" not in method
    assert "`git rev-list --merges origin/main..HEAD` prints nothing" in method
    assert contradictions_in(text) == []


@pytest.mark.parametrize("onto_from", [None, "", "b" * 6, "HEAD~1", f"{ONTO_FROM} --exec x", 7])
def test_a_rebase_without_a_valid_onto_from_gets_todays_brief(onto_from: object) -> None:
    today = render(job_with_step(STEP), "box")
    step = STEP if onto_from is None else {**STEP, "onto_from": onto_from}
    text = render(job_with_step(step), "box")
    assert text.split("## Job data\n")[0] == today.split("## Job data\n")[0]
    assert section(today, "Method") == section(render(rebase_job("main"), "box"), "Method")
    assert "--onto" not in today


def test_every_rebase_reconciles_both_sides_even_without_a_conflict(method: str, base: str) -> None:
    (step,) = [line for line in method.splitlines() if line.startswith("3. ")]
    analysis, _, resolve = step.partition(" Resolve each conflict")
    assert analysis == (
        f"3. Conflict or not, name each PR assumption `origin/{base}` changed, their overlap, each side's tests "
        "and any open decision."
    )
    assert resolve == " without changing behavior, keeping both changes, then `git rebase --continue`."


def test_both_a_conflicted_and_a_clean_rebase_rerun_each_sides_tests(method: str) -> None:
    (step,) = [line for line in method.splitlines() if line.startswith("5. ")]
    assert step.startswith("5. Run only the tests for the files you touched and for each side, plus a short smoke set,")
    assert "while resolving conflicts" not in step


def test_the_ready_reports_the_reconciliation_conflict_or_not(text: str, base: str) -> None:
    proof = section(text, "Proof")
    assert proof.startswith(
        f"The ready names the pushed head: `origin/{base}` plus the PR's commits, with no merge commit, "
        "and step 3's findings.\n"
    )
    assert "applied cleanly" not in proof


def test_an_open_decision_takes_the_existing_stop_path(method: str) -> None:
    (paragraph,) = [line for line in method.splitlines() if "git rebase --abort" in line]
    assert paragraph.startswith(
        "If a conflict or open decision cannot be resolved without changing behavior or deciding what a "
        "change is for, or the wall-clock budget runs short:"
    )
    assert paragraph.endswith(
        "post a `questions` handoff that names each file and open decision. "
        "That questions handoff is the job's handoff."
    )


def test_parsed_handoff_and_finish_contracts_are_unchanged(text: str) -> None:
    handoff = section(text, "Handoff comment")
    assert re.findall(r"<!-- orch:v1 .*? -->", handoff) == [
        "<!-- orch:v1 kind=ready from=claude-bot role=builder head=<pushed-head-sha> -->",
        "<!-- orch:v1 kind=questions from=claude-bot role=builder -->",
    ]
    fields = parse_header_line(f"<!-- orch:v1 kind=ready from=claude-bot role=builder head={HEAD} -->")
    assert (fields["kind"], fields["head"]) == ("ready", HEAD)
    assert "Near it, take the conflict steps above: push nothing and post `questions`." in section(text, "Job")
    assert "## Finish the job\n" in text


@pytest.fixture
def port_text(base: str, place: str) -> str:
    return render(job_with_step({**STEP, "port": True}, base), place)


def test_port_brief_rebuilds_on_base_and_ports_the_checked_head(port_text: str, base: str, place: str) -> None:
    root = BOX_FACTORY_ROOT if place == "box" else "/home/claude-bot/factory"
    method = section(port_text, "Method")
    steps = [
        f"Check out `{BRANCH}` at {HEAD}",
        f"`git fetch origin {base}`",
        f"`git checkout -B {BRANCH} origin/{base}`",
        f"`{root}/bin/port-branch origin/{base} {HEAD}`",
        f"`git rev-list --merges origin/{base}..HEAD` prints nothing",
        "Run only the tests for the files you touched",
        f"`git push --force-with-lease={BRANCH}:{HEAD} origin HEAD:{BRANCH}`",
        "Post the ready handoff",
    ]
    positions = [method.index(step) for step in steps]
    assert positions == sorted(positions)
    assert f"`origin/{base}` plus one port commit" in section(port_text, "Proof")


def test_port_brief_never_merges_rebases_or_bare_forces(port_text: str) -> None:
    method = section(port_text, "Method")
    assert not re.search(r"git (merge|rebase)\b|--force(?!-with-lease)|git push [^`]*-f\b", method)
    assert method.count("git push") == 1
    assert contradictions_in(port_text) == []


@pytest.mark.parametrize("port", [None, False, "yes", 1])
def test_a_rebase_without_port_true_gets_todays_brief(port: object, base: str, place: str) -> None:
    step = STEP if port is None else {**STEP, "port": port}
    text = render(job_with_step(step, base), place)
    assert section(text, "Method") == section(render(rebase_job(base), place), "Method")


def test_rebase_step_round_trips_port() -> None:
    assert RebaseStep(**STEP).block() == STEP
    step = {**STEP, "port": True}
    assert RebaseStep(**step).block() == step


def test_port_stop_path_pushes_nothing_and_posts_questions(port_text: str) -> None:
    (stop,) = [line for line in section(port_text, "Method").splitlines() if "git reset --hard" in line]
    assert "`port-branch` exits nonzero" in stop and "lease push is rejected" in stop
    assert "conflict" in stop and "open decision" in stop and "wall-clock budget" in stop
    assert "do not retry" in stop
    assert f"`git reset --hard {HEAD}`" in stop
    assert f"`git rev-parse HEAD` prints `{HEAD}`" in stop
    assert "push nothing" in stop and "post a `questions` handoff" in stop


@pytest.mark.parametrize("case", ["unchanged", "moved", "conflict"])
def test_port_recovery_against_bare_remote(git_repo: Path, tmp_path: Path, case: str) -> None:
    repo = git_repo
    remote = tmp_path / "origin.git"
    other = tmp_path / "other"
    git(repo, "init", "--bare", "-b", "main", str(remote)).check_returncode()
    git(repo, "remote", "add", "origin", str(remote)).check_returncode()
    git(repo, "checkout", "-b", BRANCH).check_returncode()
    head = commit(repo, "a.txt", "branch\n")
    git(repo, "push", "origin", "main", BRANCH).check_returncode()
    git(repo, "clone", str(remote), str(other)).check_returncode()
    base = commit(other, "a.txt" if case == "conflict" else "b.txt", "base update\n")
    git(other, "push", "origin", "main").check_returncode()
    expected = head
    if case == "moved":
        git(other, "checkout", BRANCH).check_returncode()
        expected = commit(other, "c.txt", "concurrent change\n")
        git(other, "push", "origin", BRANCH).check_returncode()

    job = job_with_step({**STEP, "from_head": head, "port": True}, head=head)
    method = section(render(job, "box"), "Method")
    commands = re.findall(r"`([^`]+)`", method)

    def run(prefix: str) -> subprocess.CompletedProcess[str]:
        (command,) = [cmd for cmd in commands if cmd.startswith(prefix)]
        args = shlex.split(command)
        if args[0].startswith(BOX_FACTORY_ROOT):
            args[0] = args[0].replace(BOX_FACTORY_ROOT, str(Path(__file__).resolve().parents[1]))
        return subprocess.run(args, cwd=repo, capture_output=True, text=True)

    run("git fetch").check_returncode()
    run("git checkout -B").check_returncode()
    port = run(f"{BOX_FACTORY_ROOT}/bin/port-branch")
    if case == "conflict":
        assert port.returncode != 0 and "does not apply cleanly" in port.stderr
        assert git(repo, "rev-parse", "HEAD").stdout.strip() == base
        assert git(repo, "status", "--porcelain").stdout == ""
    else:
        port.check_returncode()
        merges = run("git rev-list --merges")
        merges.check_returncode()
        assert merges.stdout == ""
        push = run("git push")
        if case == "moved":
            assert push.returncode != 0 and "stale info" in push.stderr
        else:
            push.check_returncode()
            expected = git(repo, "rev-parse", "HEAD").stdout.strip()
            assert git(repo, "rev-list", "--parents", "-1", "HEAD").stdout.split() == [expected, base]
            assert expected != head
            assert (repo / "a.txt").read_text() == "branch\n"

    if case != "unchanged":
        run("git reset --hard").check_returncode()
        assert run("git rev-parse HEAD").stdout.strip() == head
        assert git(repo, "status", "--porcelain").stdout == ""
    assert git(repo, "ls-remote", "origin", f"refs/heads/{BRANCH}").stdout.split()[0] == expected
