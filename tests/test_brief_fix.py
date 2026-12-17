from __future__ import annotations

from dataclasses import asdict

from lib.brief.common import GH
from lib.dispatcher import FailedCheck
from lib.evidence.ci import ci_evidence
from tests.regenerate_brief_snapshots import HEAD
from tests.test_brief import contradictions_in
from tests.test_compact_handoffs import (
    NO_FALSE_ASKS,
    _blocked,
    _brief_text,
    _check_handoff,
    _code_fix,
    _delta_line,
    _finding_item,
    _fix_handoff,
    _mixed_fix_job,
    _mixed_items,
    _named,
    _render_fix,
)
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
        "Make the smallest correction that fixes them all.",
        "Keep what earlier rounds proved: the acceptance criteria, closed findings and passing tests.",
        "## Proof\nThe ready names the pushed head and, for each finding, the paths fixed and the test that covers it",
    ]
    positions = [task.index(step) for step in steps]
    assert positions == sorted(positions)
    assert "Fixing only the line the reviewer quoted is not a fix." not in task


EVIDENCE_ASK = (
    "A behavior fix adds the failing reproduction, its result now and a nearby case that must still work "
    "(a cutoff moved to 11 passes 10 but fails 11)."
)
RECEIPT_ASK = (
    "An entry the brief does not own says `\"result\": \"pass\"` only with `receipts` verified at the head you push, "
    "its `evidence_revision`; otherwise it says `\"unverified\"`. A clean suite run is not a failing reproduction."
)


def test_a_review_fix_asks_for_the_original_failure_its_result_and_a_nearby_control():
    proof = _review_fix().split("## Proof\n", 1)[1]

    asks = ["the failing reproduction", "its result now", "a nearby case that must still work", "passes 10 but fails 11"]
    positions = [proof.index(ask) for ask in asks]
    assert positions == sorted(positions)
    assert EVIDENCE_ASK in proof


def test_a_fix_never_invites_a_pass_it_did_not_see():
    assert "One that does not reproduce gets no change;" in _review_fix()
    assert "or the command and output showing it no longer reproduces" in _review_fix()
    assert "It claims no pass you did not run." in _review_fix()
    assert "It claims no pass you did not see." in _ci_fix(FailedCheck("pytest", cause="code"), logs={})


def test_an_infra_failure_gets_one_rerun_and_questions_when_the_environment_is_unchanged():
    task = _ci_fix(FailedCheck("macos", cause="infra", signal="runner lost"), logs={})

    assert "2. Change nothing in the repo: the code did not cause this." in task
    assert "saying you reran it, not that it passed" in task
    assert (
        "3. If it was already rerun and failed again with the same signal, the environment is unchanged: don't "
        "rerun or patch; post `questions` naming the signal and the runs."
    ) in task
    assert "Reproduce the failure" not in task
    assert "root cause" not in task
    assert "Push, then post" not in task


def test_a_code_failure_is_reproduced_and_fixed_at_its_root():
    task = _ci_fix(FailedCheck("pytest", cause="code"), logs={})

    assert "2. Reproduce the failure at the current head with the failing test or command from the log." in task
    assert "3. If this PR caused it: name its root cause" in task
    assert "make the smallest correction that fixes the class, keeping what earlier rounds proved" in task
    assert "the environment is unchanged" not in task


def test_a_head_moved_since_the_verdict_is_named_with_both_heads():
    moved = _review_fix(OLD_HEAD)

    assert (
        f"The verdict reviewed {OLD_HEAD}; the head has since moved to {HEAD}. A finding fixed there needs no change."
    ) in moved
    assert "has since moved" not in _review_fix(HEAD)
    assert "has since moved" not in _review_fix(HEAD[:12])
    assert "has since moved" not in _review_fix(None)


def test_every_fix_says_what_to_do_when_the_branch_moved_during_the_job():
    said = "If the branch moved past it, reproduce each failure at the new tip first."
    assert said in _review_fix()
    assert said in _ci_fix(FailedCheck("pytest", cause="code"), logs={})


def test_a_metadata_only_finding_is_fixed_without_a_commit_at_the_same_head():
    task = _review_fix()

    assert f"one only about PR metadata (title, body) needs `{GH} pr edit` and no commit." in task
    assert "4. Push, then post the ready handoff below with the head you pushed, or at the same head if you changed only PR metadata." in task


def test_a_fix_does_not_repeat_the_build_playbook():
    for task in (_review_fix(), _ci_fix(FailedCheck("pytest", cause="code"), logs={})):
        assert "Read the ticket's brief" not in task
        assert "Build ticket" not in task


def _qa_fix_task() -> str:
    action, attempt, head, extra = REVIEW_FIX
    qa = {"link": "comment:901", "evidence_link": "https://example.test/run/1", "failed": ["qa-1"]}
    return _task(_render(action, attempt, head, {**extra, "instruction": "comment:901", "qa_findings": qa, "evidence": _evidence()}))


def test_ready_guidance_asks_for_current_head_receipts_before_a_pass():
    job = _mixed_fix_job(_mixed_items("f-1", "f-2"))
    line = _delta_line(_render_fix(job))

    assert RECEIPT_ASK in line
    assert line.index(RECEIPT_ASK) < line.index("The brief owns `f-2`")
    assert _named(line) == ["f-1", "f-2", "f-2"]
    assert not any(phrase in line for phrase in NO_FALSE_ASKS)


def test_a_pass_without_a_current_head_receipt_is_still_rejected(tmp_path):
    job = _mixed_fix_job(_mixed_items("f-1", "f-2"))
    brief = _render_fix(job)

    unproven = _check_handoff(tmp_path, brief, job.id, _fix_handoff((_code_fix("f-1", "pass"), _blocked("f-2"))))
    assert unproven.returncode != 0
    assert "passing fix for f-1 must reference at least one verified receipt" in unproven.stdout + unproven.stderr
    honest = _check_handoff(tmp_path, brief, job.id, _fix_handoff((_code_fix("f-1"), _blocked("f-2"))))
    assert honest.returncode == 0, honest.stdout + honest.stderr


def test_mixed_owner_no_repro_and_metadata_paths_invent_nothing():
    mixed = _render_fix(_mixed_fix_job(_mixed_items("f-1", "f-2")))
    owned_only = _render_fix(_mixed_fix_job([_finding_item("f-2", _brief_text("f-2"))]))

    owned = _delta_line(mixed).split("The brief owns", 1)[1]
    assert "make no PR change for it" in owned and '`"result": "blocked"`' in owned
    assert "receipts" not in owned and '"pass"' not in owned
    assert RECEIPT_ASK not in owned_only
    for brief in (mixed, owned_only, _review_fix()):
        assert "One that does not reproduce gets no change;" in brief
        assert f"one only about PR metadata (title, body) needs `{GH} pr edit` and no commit." in brief
        assert "or at the same head if you changed only PR metadata." in brief


def test_ci_and_qa_only_fix_prompts_are_unchanged():
    qa = _qa_fix_task()
    ci = _ci_fix(FailedCheck("pytest", cause="code"), logs={})

    assert (
        "Make the smallest correction that fixes them all, with a test of the rule that fails on the current head. "
        "Fixing only the step the scenario drove is not a fix. Keep what earlier rounds proved"
    ) in qa
    assert (
        "## Proof\nThe ready names the pushed head and, for each failed scenario, the failing reproduction, the rule, "
        "the paths fixed and the test that covers it, or the command and output showing it no longer reproduces. "
        "It claims no pass you did not run."
    ) in qa
    for task in (qa, ci):
        assert EVIDENCE_ASK not in task
        assert "A clean suite run" not in task


def test_the_evidence_ask_renders_once_in_compact_and_full_fixtures():
    full = _review_fix()
    compact = _render_fix(_mixed_fix_job(_mixed_items("f-1", "f-2"))).split("## Job data", 1)[0]

    for brief, ids in ((full, ("f-2",)), (compact, ("f-1", "f-2"))):
        assert brief.count(EVIDENCE_ASK) == 1
        assert brief.count("A clean suite run is not a failing reproduction.") == 1
        for finding in ids:
            assert f"`{finding}`" in _delta_line(brief)
