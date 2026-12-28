"""The merge-only brief runs the touched tests, pushes, and never waits on CI (#226)."""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

import pytest

from lib import role_context
from lib.brief.build import PROOF_EXAMPLE
from lib.brief.common import GH, TEST_SCOPE
from lib.handoff import parse_comment
from tests.regenerate_brief_snapshots import CASES, HEAD, render_devices, render_snapshot
from tests.test_compact_handoffs import _snapshot

DO_NOT_POLL = "Never poll, watch or wait on GitHub Actions or any other CI from inside this job."


def variants() -> list[str]:
    return render_snapshot("merge-only").split("===== ")[1:]


def method(text: str) -> str:
    return text.split("## Method\n", 1)[1].split("\n## ", 1)[0]


@pytest.fixture(params=["box", "remote (mac)"])
def section(request: pytest.FixtureRequest) -> str:
    (text,) = [v for v in variants() if v.startswith(request.param + " =====")]
    return method(text)


def test_runs_only_touched_tests_plus_a_smoke_set(section: str) -> None:
    assert (
        "4. Run only the tests for the files you touched while resolving the merge, plus a short "
        f"smoke set, {TEST_SCOPE} With no conflicts to resolve, the smoke set is enough."
    ) in section.splitlines()
    assert "full suite unless" not in section
    assert "then run the tests." not in section


def test_says_not_to_poll_or_wait_on_ci(section: str) -> None:
    assert DO_NOT_POLL in section.splitlines()
    assert section.count("wait on") == 1


def test_pushes_posts_ready_and_finishes(section: str) -> None:
    assert "5. Push, post the ready handoff below with the head you pushed, and finish the job." in section


def test_keeps_merge_commit_no_rebase_no_force_push(section: str) -> None:
    assert "2. `git merge origin/dev`: a merge commit only, no rebase, no force-push." in section
    assert "Change nothing besides the merge resolution." in section


def test_rules_and_finish_sections_stay() -> None:
    for text in variants():
        assert "Never start another factory job." in text
        assert text.index("## Method") < text.index("## Job") < text.index("## Finish the job")


def test_task_steps_stay_in_order(section: str) -> None:
    steps = ["1. Check out", "2. `git merge", "3. Resolve", "4. Run only", "5. Push", DO_NOT_POLL]
    positions = [section.index(step) for step in steps]
    assert positions == sorted(positions)


@pytest.fixture(params=["box", "remote (mac)"])
def approved(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> str:
    monkeypatch.setitem(CASES, "update-from-main", ("update-from-main", "claude", 1, HEAD, {"round": "1/3"}))
    return render_devices("update-from-main")[request.param]


CLEAN_CI_STEP_2 = (
    f"2. Before you merge, run `git merge-tree --write-tree {HEAD} origin/dev` and note the tree on its first "
    "line. Exit 1 there only means conflicts: go on. "
    "Then `git merge origin/dev`: a merge commit only, no rebase, no force-push."
)
CLEAN_CI_STEP_4 = (
    "4. If `git merge` stopped on conflicts, run only the tests for the files you touched while resolving "
    f"the merge, plus a short smoke set, {TEST_SCOPE} If it finished with no conflicts, run no tests: "
    "no full suite, no Playwright or other browser suite, and no proof of the ticket's original criteria; "
    "GitHub CI checks the pushed head. Before you push a conflict-free merge, confirm "
    "`git rev-parse 'HEAD^{tree}'` equals the tree you noted in step 2 "
    "(a rerun now would read `.gitattributes` rules the merge brought in), and that "
    f"`git rev-parse 'HEAD^1' 'HEAD^2'` prints {HEAD} then what `git rev-parse origin/dev` prints."
)
APPROVED_STEP_5 = (
    "5. Push, then confirm the PR head is now your merge commit and its first parent is "
    f"{HEAD} and its second is the `origin/dev` commit you merged. If both hold, post the ready handoff below with that head and finish the job. "
    "If either does not or the check does not settle, push nothing more, post nothing and "
    "finish the job as failed (Finish the job)."
)
BEFORE_PUSH_REFUSAL = (
    f"The approval covers {HEAD} only. Before you push, if the PR head is not exactly that, "
    "`git merge` reports `Already up to date`, or a check in steps 1-4 does not settle, push "
    "nothing, post nothing and finish the job as failed (Finish the job): the poller re-checks "
    "the approval itself."
)


def test_approved_merge_checks_the_exact_head_before_and_after(approved: str) -> None:
    lines = method(approved).splitlines()
    assert (
        f"1. Check out the PR branch at {HEAD}, run `git fetch origin dev`, and confirm "
        f"`{GH} pr view 42 --json headRefOid --jq .headRefOid` prints exactly {HEAD}."
    ) in lines
    assert APPROVED_STEP_5 in lines


def test_a_moved_head_or_unsettled_check_stops_the_job_as_failed(approved: str) -> None:
    assert BEFORE_PUSH_REFUSAL in method(approved).splitlines()
    assert "If you cannot finish" in approved.split("## Finish the job\n", 1)[1]


def test_a_verified_merge_from_the_approved_head_has_one_outcome(approved: str) -> None:
    """After the push the PR head is the merge, never the approved head: only step 5 may decide."""
    lines = method(approved).splitlines()
    outcomes = [line for line in lines if "post nothing" in line or "post the ready" in line]
    assert outcomes == [APPROVED_STEP_5, BEFORE_PUSH_REFUSAL]
    refusal = BEFORE_PUSH_REFUSAL.split("Before you push, ", 1)
    assert len(refusal) == 2 and "If the PR head is not exactly" not in refusal[1]
    assert "a check above" not in method(approved)


def test_approved_merge_asks_for_no_new_work_approval_wait_or_second_merge(approved: str) -> None:
    section = method(approved)
    assert "Implement nothing, ask no one for a new approval or review, and wait for nothing." in section
    assert section.count("git merge origin/") == 1
    assert section.count("wait on") == 1


def test_approved_ready_header_still_parses(approved: str) -> None:
    (header,) = [line for line in approved.splitlines() if line.startswith("<!-- orch:v1 kind=ready")]
    fields = parse_comment(header.replace("<pushed-head-sha>", "a" * 40) + "\nMerged dev.\n").as_dict()
    assert fields == {"kind": "ready", "from": "claude-bot", "role": "builder", "head": "a" * 40}


def test_merge_only_fix_keeps_its_steps() -> None:
    (box,) = [v for v in variants() if v.startswith("box =====")]
    assert f"1. Check out the PR branch at {HEAD} and run `git fetch origin dev`." in method(box).splitlines()
    assert "The approval covers" not in box


def _update_brief(monkeypatch: pytest.MonkeyPatch, **detail: object) -> str:
    monkeypatch.setitem(
        CASES, "update-from-main", ("update-from-main", "claude", 1, HEAD, {"round": "1/3", **detail})
    )
    return render_devices("update-from-main")["box"]


def test_clean_ci_update_runs_no_suite_playwright_or_criterion_proof(approved: str) -> None:
    lines = method(approved).splitlines()
    assert [line for line in lines if line.startswith("4. ")] == [CLEAN_CI_STEP_4]
    assert "the smoke set is enough" not in approved


def test_clean_ci_update_checks_head_parents_and_automatic_merge_tree(approved: str) -> None:
    lines = method(approved).splitlines()
    assert any(line.startswith("1. ") and line.endswith(f"prints exactly {HEAD}.") for line in lines)
    assert CLEAN_CI_STEP_2 in lines
    assert CLEAN_CI_STEP_4 in lines
    assert APPROVED_STEP_5 in lines


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True).stdout.strip()


def _approved_checkout(tmp_path: Path, pr_text: str, base_text: str, base_rules: str) -> tuple[Path, str]:
    """A checkout at the approved head, whose origin/dev moved on from the fork."""
    repo = tmp_path / "r"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "dev")
    _git(repo, "config", "user.email", "t@example.com")
    _git(repo, "config", "user.name", "T")

    def commit(files: dict[str, str]) -> str:
        for name, text in files.items():
            (repo / name).write_text(text)
        _git(repo, "add", "-A")
        _git(repo, "commit", "-q", "-m", "change")
        return _git(repo, "rev-parse", "HEAD")

    fork = commit({"file": "1\n2\n3\n4\n5\n6\n"})
    base = commit({"file": base_text, ".gitattributes": base_rules})
    _git(repo, "update-ref", "refs/remotes/origin/dev", base)
    _git(repo, "checkout", "-q", "-b", "pr", fork)
    return repo, commit({"file": pr_text})


def _run_merge_steps(approved: str, repo: Path, head: str) -> dict[str, tuple[int, str]]:
    """Runs the git commands of steps 2-4 in the brief's order; each one's exit code and first output line."""
    steps = "\n".join(line for line in method(approved).splitlines() if line[:3] in ("2. ", "3. ", "4. "))
    results = {}
    for command in re.findall(r"`(git (?:merge-tree|merge|rev-parse) [^`]+)`", steps):
        done = subprocess.run(
            ["bash", "-c", command.replace(HEAD, head)], cwd=repo, capture_output=True, text=True
        )
        results[command.split()[1] + (" tree" if "{tree}" in command else "")] = (
            done.returncode, done.stdout.partition("\n")[0]
        )
    return results


def test_clean_ci_update_tree_check_passes_when_only_the_base_adds_a_merge_rule(
    approved: str, tmp_path: Path
) -> None:
    repo, head = _approved_checkout(
        tmp_path, "one\n2\n3\n4\n5\n6\n", "1\n2\n3\n4\n5\nsix\n", "file -merge\n"
    )
    ran = _run_merge_steps(approved, repo, head)
    assert ran["merge"][0] == 0
    assert (repo / "file").read_text() == "one\n2\n3\n4\n5\nsix\n"
    assert ran["merge-tree"] == (0, ran["rev-parse tree"][1])


def test_clean_ci_update_tree_capture_goes_on_to_the_merge_when_both_conflict(
    approved: str, tmp_path: Path
) -> None:
    repo, head = _approved_checkout(tmp_path, "one\n2\n3\n4\n5\n6\n", "uno\n2\n3\n4\n5\n6\n", "")
    ran = _run_merge_steps(approved, repo, head)
    assert (ran["merge-tree"][0], ran["merge"][0]) == (1, 1)


PROOF = [{"id": "ac-1", "kind": "review", "journeys": []}, {"id": "ac-2", "kind": "qa", "journeys": ["search"]}]


def _build_context() -> dict[str, object]:
    obligations = role_context.BuilderObligations(
        branch="factory/issue-7",
        base_branch="dev",
        start_head=HEAD,
        proof=(role_context.ProofObligation("ac-1", "review"),),
    )
    facts = role_context.CanonicalFacts(intent=_snapshot(), receipts=(), obligations=obligations)
    return role_context.to_record(role_context.build_role_context("build", facts))


@pytest.mark.parametrize("source", ["proof", "role_context"])
def test_clean_ci_update_drops_original_criterion_proof(
    monkeypatch: pytest.MonkeyPatch, source: str
) -> None:
    rendered = _update_brief(monkeypatch, **{source: PROOF if source == "proof" else _build_context()})
    section = rendered.split("\n## Proof\n", 1)[1].split("\n## ", 1)[0]
    assert "- ac-" not in section
    assert PROOF_EXAMPLE not in rendered
    assert "every required criterion" not in rendered
    assert "a merge commit of `origin/dev` that changes only conflict hunks" in section
    assert "check-handoff" in section


NO_CI_STEP_4 = (
    "4. Run only the tests for the files you touched while resolving the merge, plus a short "
    f"smoke set, {TEST_SCOPE} With no conflicts to resolve, the smoke set is enough."
)
NO_CI_STEP_5 = (
    "5. Push, then confirm the PR head is now your merge commit and its first parent is "
    f"{HEAD}. If both hold, post the ready handoff below with that head and finish the job. "
    "If either does not or the check does not settle, push nothing more, post nothing and "
    "finish the job as failed (Finish the job)."
)


def test_no_ci_base_update_keeps_existing_local_tests_and_proof(monkeypatch: pytest.MonkeyPatch) -> None:
    rendered = _update_brief(monkeypatch, no_ci_base="dev", local_checks=["pytest"], proof=PROOF)
    lines = method(rendered).splitlines()
    assert "2. `git merge origin/dev`: a merge commit only, no rebase, no force-push." in lines
    assert NO_CI_STEP_4 in lines
    assert NO_CI_STEP_5 in lines
    assert any(line.startswith("CI does not run on `dev`.") for line in lines)
    assert "- ac-1 (review)" in rendered.split("\n## Proof\n", 1)[1]
