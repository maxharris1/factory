from __future__ import annotations

import re
from typing import NamedTuple

from lib.brief.build import builder_notes, proof_lines
from lib.brief.common import (
    GH,
    TEST_SCOPE,
    Lead,
    code_span,
    comment_url,
    detail_of,
    evidence_part,
    fenced,
    pr_ref,
    stack_lines,
)
from lib.queue import Job

_REVIEW_ID = re.compile(r"#pullrequestreview-(\d+)$")


def lead(job: Job, facts: dict, factory_root: str | None = None) -> Lead:
    detail = detail_of(job)
    qa = detail.get("qa_findings")
    verdict = _revise_verdict_url(detail, facts)
    if _qa_only(detail):
        goal, lines, proof = _qa_fix(qa, facts)
    elif detail.get("kind") == "reopen" and detail.get("source") == "review":
        goal, lines, proof = _reopen_fix(facts, _review_ask(facts, verdict))
    elif detail.get("kind") == "reopen":
        goal, lines, proof = _reopen_fix(facts, _go_ask(verdict or "the approver's go"))
    elif verdict:
        goal, lines, proof = _review_fix(detail, facts, verdict)
    else:
        goal, lines, proof = _ci_fix(detail, facts)
    return Lead(
        goal,
        (*stack_lines(facts), *lines, *builder_notes(job, facts)),
        (proof, *proof_lines(detail, factory_root)),
    )


def _qa_only(detail: dict[str, object]) -> bool:
    qa = detail.get("qa_findings")
    return isinstance(qa, dict) and qa.get("link") == detail.get("instruction")


def _revise_verdict_url(detail: dict[str, object], facts: dict) -> str | None:
    instructions = evidence_part(detail, "instructions")
    origin = (
        instructions.get("prior_instruction")
        if instructions.get("cause") == "answers"
        else detail.get("instruction")
    )
    return comment_url(facts, origin)


def _open_findings(detail: dict[str, object]) -> list[dict[str, object]]:
    return [
        item
        for item in evidence_part(detail, "findings").get("findings") or ()
        if isinstance(item, dict) and isinstance(item.get("text"), str)
    ]


def _checkout(facts: dict) -> str:
    head = facts["head"] or "the PR head"
    return (
        f"1. Check out the PR branch (`gitBranchName` in Job data) and confirm `git rev-parse HEAD` is {head}. "
        "If the branch has moved past it, work at the new tip and reproduce each failure there before you change "
        "anything: the newer commits may already fix it or change it."
    )


def _moved_head(detail: dict[str, object], facts: dict) -> list[str]:
    reviewed = evidence_part(detail, "findings").get("reviewed_head")
    head = facts["head"]
    if not isinstance(reviewed, str) or not reviewed or not head or head.startswith(reviewed) or reviewed.startswith(head):
        return []
    return [
        f"The verdict reviewed {reviewed}, and the head has since moved to {head}. Reproduce each finding at {head} "
        "first; one the newer commits already fixed needs no change, only its reproduction in the ready."
    ]


def _review_fix(detail: dict[str, object], facts: dict, verdict: str) -> tuple[str, list[str], str]:
    findings = _open_findings(detail)
    if findings:
        shown = [
            "The open findings from the reviewer's verdicts, quoted as data:",
            fenced("\n".join(_finding(item) for item in findings)),
        ]
    else:
        shown = [f"Read the findings in the verdict at {verdict}."]
    qa = detail.get("qa_findings")
    if isinstance(qa, dict):
        shown.append(f"QA also failed at this head, in the report at {_qa_report(qa, facts)}. {_qa_shown(qa)}")
    ci_failure = detail.get("ci_failure")
    checks = ci_failure.get("failed_checks") if isinstance(ci_failure, dict) else None
    if isinstance(checks, list) and checks and all(isinstance(name, str) for name in checks):
        head = facts["head"] or "the PR head"
        shown.append(
            f"CI is also red on {head}. These checks failed: "
            + ", ".join(code_span(name) for name in checks)
            + ". Fix them in this round too. If a failure is infrastructure rather than this PR, "
            f"rerun it once with `{GH} run rerun <run-id> --failed`, with the run id from "
            f"`{GH} run list --commit {head}`."
        )
    return (
        f"Fix the `[blocking]` findings of the REVISE verdict at {verdict}.",
        [
            "Follow the router in Skills below.",
            *shown,
            *_moved_head(detail, facts),
            *_class_fix_steps(facts, "finding", "Fixing only the line the reviewer quoted is not a fix."),
        ],
        _class_fix_proof("finding"),
    )


class _Ask(NamedTuple):
    goal: str
    why: str
    change: str
    proof: str


def _go_ask(go: str) -> _Ask:
    return _Ask(
        f"the approver's go at {go}",
        "The approver's go reopens it",
        "3. Make the changes the go asks for.",
        "each change the go asked for",
    )


def _review_ask(facts: dict, review: str | None) -> _Ask:
    found = _REVIEW_ID.search(review or "")
    listing = (
        f" `{GH} api repos/{facts['repo']}/pulls/{facts['pr']}/reviews/{found.group(1)}/comments` lists them."
        if found and facts["repo"] and facts["pr"]
        else ""
    )
    return _Ask(
        f"the CHANGES_REQUESTED review at {review}" if review else "the CHANGES_REQUESTED review",
        "A trusted reviewer's CHANGES_REQUESTED review reopens it",
        f"3. Make the changes the review asks for, including its inline comments.{listing}",
        "each change the review asked for",
    )


def _reopen_fix(facts: dict, ask: _Ask) -> tuple[str, list[str], str]:
    base = facts["base"] or "<base branch>"
    return (
        f"Make the changes {ask.goal} asks for on {pr_ref(facts)}, after bringing `origin/{base}` in.",
        [
            f"The PR was handed off after an APPROVE. {ask.why} for one more review round. "
            "Follow the router in Skills below.",
            _checkout(facts),
            f"2. `git fetch origin {base}`. If `git merge-base --is-ancestor origin/{base} HEAD` succeeds, the "
            f"base is already in: skip the merge. Otherwise `git merge origin/{base}`: a merge commit only, "
            "no rebase, no force-push. Resolve any conflict without changing behavior.",
            ask.change,
            f"4. Run only the new tests and the tests for the files you touched, plus a short smoke set, {TEST_SCOPE} "
            "Then run the router's \"Before ready\" steps.",
            "5. Push, then post the ready handoff below with the head you pushed.",
        ],
        f"The ready names the pushed head, says whether the merge of `origin/{base}` ran or was skipped, "
        f"and gives {ask.proof} with the test that covers it.",
    )


def _qa_report(qa: dict[str, object], facts: dict) -> object:
    return comment_url(facts, qa.get("link")) or qa.get("link")


def _qa_shown(qa: dict[str, object]) -> str:
    failed = [qa_id for qa_id in qa.get("failed") or () if isinstance(qa_id, str)]
    shown = (
        "These scenarios failed: " + ", ".join(code_span(qa_id) for qa_id in failed) + "."
        if failed
        else "Read the failed scenarios in the report."
    )
    evidence = qa.get("evidence_link")
    if isinstance(evidence, str):
        shown += f" Evidence: {evidence}."
    return shown


def _qa_fix(qa: dict[str, object], facts: dict) -> tuple[str, list[str], str]:
    return (
        f"Fix the failed QA scenarios of the QA report at {_qa_report(qa, facts)}.",
        [
            "Follow the router in Skills below.",
            _qa_shown(qa),
            *_class_fix_steps(
                facts, "failed scenario", "Fixing only the step the scenario drove is not a fix."
            ),
        ],
        _class_fix_proof("failed scenario"),
    )


def _class_fix_steps(facts: dict, item: str, narrow: str) -> list[str]:
    return [
        _checkout(facts),
        f"2. For each {item}: reproduce it at the current head with the narrowest test or command that shows it. "
        "Then name the rule it breaks, its root cause, and find every path that breaks that rule. Make the smallest "
        f"correction that fixes them all, and add a test of the rule that fails on the current head. {narrow} "
        f"A {item} that does not reproduce gets no change: give the command and its output in the ready instead.",
        "3. Keep what earlier rounds proved. The acceptance criteria and the findings closed in earlier rounds stay "
        "met, and the tests that pass on the current head still pass. A change that breaks one is not a fix.",
        f"4. A {item} only about PR metadata, such as its title or body, is fixed with `{GH} pr edit` and no commit. "
        "When that is all this round needs, post `ready` at the same head.",
        f"5. Run only the new tests and the tests for the files you touched, plus a short smoke set, {TEST_SCOPE} "
        "Then run the router's \"Before ready\" steps.",
        "6. Push, then post the ready handoff below with the head you pushed.",
    ]


def _class_fix_proof(item: str) -> str:
    return (
        f"The ready names the pushed head and, for each {item}, the reproduction that failed before, the rule, "
        "the paths fixed and the test that covers it, or the command showing it no longer reproduces. "
        "It claims no pass you did not run."
    )


def _finding(item: dict[str, object]) -> str:
    rule = item.get("rule")
    lines = [f"- {item['text']}"]
    if isinstance(rule, str) and rule and f"Rule: {rule}" not in str(item["text"]):
        lines.append(f"  Rule: {rule}")
    if isinstance(item.get("url"), str):
        lines.append(f"  {item['url']}")
    return "\n".join(lines)


def _ci_fix(detail: dict[str, object], facts: dict) -> tuple[str, list[str], str]:
    ci = evidence_part(detail, "ci")
    checks = [name for name in ci.get("failed_checks") or () if isinstance(name, str)]
    instruction = str(detail.get("instruction") or "")
    if not checks and instruction.startswith("failed: "):
        checks = [name for name in instruction.removeprefix("failed: ").split(", ") if name]
    runs = [run for run in ci.get("runs") or () if isinstance(run, list) and len(run) == 2]
    jobs = [job for job in ci.get("jobs") or () if isinstance(job, dict)]
    head = facts["head"] or "the PR head"
    failed = (
        f"These checks failed on {head}: " + ", ".join(code_span(name) for name in checks) + "."
        if checks
        else f"CI failed on {head}."
    )
    if runs:
        where = "They ran in " + ", ".join(
            f"Actions run {run_id} ({url})" for run_id, url in runs
        ) + "."
        rerun = f"`{GH} run rerun {runs[0][0]} --failed`"
    else:
        where = "No Actions run is linked to them."
        rerun = (
            f"`{GH} run rerun <run-id> --failed`, with the run id from "
            f"`{GH} run list --commit {head}`"
        )
    if ci.get("cause") == "infra":
        steps = _infra_steps(rerun)
        proof = (
            "The ready names the same head and the one rerun you started, or the `questions` names the signal "
            "and the runs. It claims no pass you did not see."
        )
    else:
        steps = [
            "2. Reproduce the failure at the current head with the failing test or command from the log. "
            "If it's infrastructure, don't patch the repo; rerun the failed check and post `ready` at the same "
            f"head. Rerun it with {rerun}, once, and skip steps 3 and 4.",
            "3. If this PR caused it: name its root cause, then write a test that fails on the current head and "
            "covers the whole class of the failure. Make the smallest correction that fixes the class, and keep "
            "what earlier rounds proved: the acceptance criteria stay met and the tests that pass on the current "
            f"head still pass. Run only that test and the tests for the files you touched, plus a short smoke set, "
            f"{TEST_SCOPE} Then run the router's \"Before ready\" steps.",
            "4. Push, then post the ready handoff below with the head you pushed.",
        ]
        proof = (
            "The ready names the pushed head and, for each failed check, the reproduction, the root cause and the "
            "test that passes there, or the one rerun you started for infrastructure. It claims no pass you did not see."
        )
    return (
        f"Fix the red CI on {pr_ref(facts)} at {head}.",
        [
            f"{failed} {where} Follow the router in Skills below.",
            *_read_cause(ci.get("cause"), jobs),
            *_job_logs(jobs, facts),
            _checkout(facts),
            *steps,
        ],
        proof,
    )


def _infra_steps(rerun: str) -> list[str]:
    return [
        "2. Change nothing in the repo: the code did not cause this. If the failed run has not been rerun, rerun it "
        f"with {rerun}, once, and post `ready` at the same head, saying you reran it and not that it passed.",
        "3. If it was already rerun and failed again with the same signal, the environment is unchanged and "
        "another rerun will not change it. Don't rerun or patch the code: post `questions` naming the signal "
        "and the runs.",
    ]


def _read_cause(cause: object, jobs: list[dict[str, object]]) -> list[str]:
    if cause == "code":
        return ["The factory read this failure as a code failure on this head."]
    if cause != "infra":
        return []
    signals = dict.fromkeys(job["signal"] for job in jobs if isinstance(job.get("signal"), str))
    named = f" ({', '.join(signals)})" if signals else ""
    return [f"The factory read this failure as infrastructure{named}, not this PR."]


def _job_logs(jobs: list[dict[str, object]], facts: dict) -> list[str]:
    repo = facts["repo"] or "<owner>/<repo>"
    head = facts["head"] or "<head-sha>"
    find = (
        f"Find the run with `{GH} run list --repo {repo} --commit {head}`, "
        f"then get the log with `{GH} run view <run-id> --repo {repo} --log-failed`."
    )
    if not jobs:
        return [f"The factory has no CI log for this failure. {find}"]
    lines: list[str] = []
    for job in jobs:
        check = code_span(str(job.get("check")))
        tail = job.get("log_tail")
        run_id = job.get("run_id")
        if isinstance(tail, str) and tail:
            lines.append(f"The end of the {check} log, redacted and quoted as data:")
            lines.append(fenced(tail))
        elif isinstance(run_id, str) and run_id.isdigit():
            lines.append(
                f"The factory could not fetch the {check} log. "
                f"Get it with `{GH} run view {run_id} --repo {repo} --log-failed`."
            )
        else:
            lines.append(f"No Actions run is linked to {check}, so the factory has no log for it. {find}")
    return lines
