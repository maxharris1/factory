"""The merge-only brief runs the touched tests, pushes, and never waits on CI (#226)."""

from __future__ import annotations

import pytest

from lib.brief.common import GH, TEST_SCOPE
from lib.handoff import parse_comment
from tests.regenerate_brief_snapshots import CASES, HEAD, render_devices, render_snapshot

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


APPROVED_STEP_5 = (
    "5. Push, then confirm the PR head is now your merge commit and its first parent is "
    f"{HEAD}. If both hold, post the ready handoff below with that head and finish the job. "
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
