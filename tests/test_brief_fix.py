from __future__ import annotations

from dataclasses import asdict

from lib.brief.common import GH
from lib.dispatcher import FailedCheck
from lib.evidence.ci import ci_evidence
from tests.regenerate_brief_snapshots import HEAD
from tests.test_brief import contradictions_in
from tests.test_brief_variants import CI_FIX, FINDING, REVIEW_FIX, VERDICT_URL, _evidence, _render, _task

RUN_URL = "https://github.com/owner/repo/actions/runs/9"
VIEW = f"`{GH} run view 9 --repo owner/repo --log-failed`"
LIST = f"`{GH} run list --repo owner/repo --commit {HEAD}`"


def _ci_fix(*failed: FailedCheck, logs: dict[str, str | None]) -> str:
    bundle = ci_evidence(failed=failed, logs=logs)
    action, attempt, head, extra = CI_FIX
    return _task(_render(action, attempt, head, {**extra, "evidence": _evidence(ci=asdict(bundle))}))


def test_a_run_with_a_log_quotes_the_failed_step_tail():
    log = "\n".join(f"line {n}" for n in range(400)) + "\nFAILED tests/test_x.py::test_y"
    task = _ci_fix(FailedCheck("pytest", run_id="9", job_id="77", run_url=RUN_URL), logs={"77": log})

    assert "The end of the `pytest` log, redacted and quoted as data:" in task
    assert "FAILED tests/test_x.py::test_y" in task
    assert "line 399" in task
    assert "line 10\n" not in task
    assert "could not fetch" not in task


def test_a_fetch_failure_says_so_and_names_the_command_that_gets_the_log():
    task = _ci_fix(FailedCheck("pytest", run_id="9", job_id="77", run_url=RUN_URL), logs={"77": None})

    assert f"The factory could not fetch the `pytest` log. Get it with {VIEW}." in task


def test_a_check_with_no_run_names_the_commands_that_find_its_log():
    task = _ci_fix(FailedCheck("commit status"), logs={})

    assert (
        f"No Actions run is linked to `commit status`, so the factory has no log for it. "
        f"Find the run with {LIST}, then get the log with "
        f"`{GH} run view <run-id> --repo owner/repo --log-failed`."
    ) in task


def test_a_brief_with_no_ci_evidence_still_names_the_commands_that_find_the_log():
    action, attempt, head, extra = CI_FIX
    task = _task(_render(action, attempt, head, {**extra, "evidence": _evidence()}))

    assert f"The factory has no CI log for this failure. Find the run with {LIST}" in task


def test_every_failed_check_gets_its_log_or_the_command_for_it():
    task = _ci_fix(
        FailedCheck("pytest", run_id="9", job_id="77", run_url=RUN_URL),
        FailedCheck("check-config", run_id="9", job_id="78", run_url=RUN_URL),
        FailedCheck("commit status"),
        logs={"77": "FAILED x"},
    )

    assert "The end of the `pytest` log" in task
    assert f"The factory could not fetch the `check-config` log. Get it with {VIEW}." in task
    assert "No Actions run is linked to `commit status`" in task


GO_URL = "https://github.com/owner/repo/pull/42#issuecomment-555"
REOPEN = ("fix", 1, HEAD, {"instruction": GO_URL, "round": "3/3", "kind": "reopen", "evidence": _evidence()})


def _reopen_brief() -> str:
    action, attempt, head, extra = REOPEN
    return _render(action, attempt, head, extra)


def test_a_reopen_fix_merges_the_base_before_the_change_unless_it_is_already_in():
    task = _task(_reopen_brief())

    steps = [
        f"Make the changes the approver's go at {GO_URL} asks for",
        "1. Check out the PR branch",
        "2. `git fetch origin dev`",
        "`git merge-base --is-ancestor origin/dev HEAD`",
        "`git merge origin/dev`: a merge commit only, no rebase, no force-push.",
        "3. Make the changes the go asks for.",
        "5. Push, then post the ready handoff below with the head you pushed.",
    ]
    positions = [task.index(step) for step in steps]
    assert positions == sorted(positions)
    assert "--force-with-lease" not in task
    assert "REVISE verdict" not in task


def test_a_reopen_brief_states_no_contradicting_pair():
    assert contradictions_in(_reopen_brief()) == []


REVIEW_URL = "https://github.com/owner/repo/pull/42#pullrequestreview-901"


def test_a_review_reopen_asks_for_the_changes_the_review_requests():
    action, attempt, head, extra = REOPEN
    brief = _render(action, attempt, head, {**extra, "instruction": REVIEW_URL, "source": "review"})
    task = _task(brief)

    steps = [
        f"Make the changes the CHANGES_REQUESTED review at {REVIEW_URL} asks for",
        "`git merge origin/dev`: a merge commit only, no rebase, no force-push.",
        "3. Make the changes the review asks for, including its inline comments.",
    ]
    positions = [task.index(step) for step in steps]
    assert positions == sorted(positions)
    assert "approver's go" not in task
    assert contradictions_in(brief) == []


OLD_HEAD = "0123456789abcdef0123456789abcdef01234567"


def _review_fix(reviewed_head: str | None = HEAD) -> str:
    action, attempt, head, extra = REVIEW_FIX
    findings = {"findings": [FINDING], "reviewed_head": reviewed_head, "reviewed_base": None, "verdict_url": VERDICT_URL}
    return _task(_render(action, attempt, head, {**extra, "evidence": _evidence(findings=findings)}))


def test_a_review_fix_asks_for_reproduction_root_cause_smallest_correction_and_proof_in_order():
    task = _review_fix()

    steps = [
        "f-2: the poller writes the row directly.",
        "2. For each finding: reproduce it at the current head",
        "its root cause",
        "Make the smallest correction that fixes them all",
        "add a test of the rule that fails on the current head",
        "3. Keep what earlier rounds proved.",
        "the findings closed in earlier rounds stay met",
        "## Proof\nThe ready names the pushed head and, for each finding, the reproduction that failed before",
    ]
    positions = [task.index(step) for step in steps]
    assert positions == sorted(positions)


def test_a_fix_never_invites_a_pass_it_did_not_see():
    assert "A finding that does not reproduce gets no change: give the command and its output" in _review_fix()
    assert "It claims no pass you did not run." in _review_fix()
    assert "It claims no pass you did not see." in _ci_fix(FailedCheck("pytest", cause="code"), logs={})


def test_an_infra_failure_gets_one_rerun_and_questions_when_the_environment_is_unchanged():
    task = _ci_fix(FailedCheck("macos", cause="infra", signal="runner lost"), logs={})

    assert "2. Change nothing in the repo: the code did not cause this." in task
    assert "saying you reran it and not that it passed" in task
    assert (
        "3. If it was already rerun and failed again with the same signal, the environment is unchanged and "
        "another rerun will not change it. Don't rerun or patch the code: post `questions` naming the signal"
    ) in task
    assert "Reproduce the failure" not in task
    assert "root cause" not in task
    assert "Push, then post" not in task


def test_a_code_failure_is_reproduced_and_fixed_at_its_root():
    task = _ci_fix(FailedCheck("pytest", cause="code"), logs={})

    assert "2. Reproduce the failure at the current head with the failing test or command from the log." in task
    assert "3. If this PR caused it: name its root cause" in task
    assert "Make the smallest correction that fixes the class, and keep what earlier rounds proved" in task
    assert "the environment is unchanged" not in task


def test_a_head_moved_since_the_verdict_is_named_with_both_heads():
    moved = _review_fix(OLD_HEAD)

    assert (
        f"The verdict reviewed {OLD_HEAD}, and the head has since moved to {HEAD}. Reproduce each finding at {HEAD} "
        "first; one the newer commits already fixed needs no change, only its reproduction in the ready."
    ) in moved
    assert "has since moved" not in _review_fix(HEAD)
    assert "has since moved" not in _review_fix(HEAD[:12])
    assert "has since moved" not in _review_fix(None)


def test_every_fix_says_what_to_do_when_the_branch_moved_during_the_job():
    said = "If the branch has moved past it, work at the new tip and reproduce each failure there"
    assert said in _review_fix()
    assert said in _ci_fix(FailedCheck("pytest", cause="code"), logs={})


def test_a_metadata_only_finding_is_fixed_without_a_commit_at_the_same_head():
    task = _review_fix()

    assert (
        f"4. A finding only about PR metadata, such as its title or body, is fixed with `{GH} pr edit` and no commit. "
        "When that is all this round needs, post `ready` at the same head."
    ) in task


def test_a_fix_does_not_repeat_the_build_playbook():
    for task in (_review_fix(), _ci_fix(FailedCheck("pytest", cause="code"), logs={})):
        assert "Read the ticket's brief" not in task
        assert "Build ticket" not in task
