from __future__ import annotations

import re
from collections.abc import Sequence
from typing import TYPE_CHECKING, NamedTuple

from lib.brief.build import (
    ReadyProofEntry,
    builder_notes,
    compact_role_context,
    evidence_identity_lines,
    format_findings_block,
    open_decision_lines,
    prior_failed_attempt_lines,
    proof_lines,
    render_ready_handoff,
    stable_url,
)
from lib.brief.common import (
    GH,
    TEST_SCOPE,
    Lead,
    code_span,
    comment_url,
    detail_of,
    evidence_part,
    fenced,
    finding_items,
    fix_finding_ids,
    pr_ref,
    stack_lines,
)
from lib.queue import Job

if TYPE_CHECKING:
    from lib.evidence.findings import Finding
    from lib.evidence.receipt import EvidenceReceipt
    from lib.handoff_check import FixDelta as HandoffFixDelta, ReusedReceiptRef
    from lib.intent_snapshot import Ruling
    from lib.role_context import RoleContext

_REVIEW_ID = re.compile(r"#pullrequestreview-(\d+)$")


def lead(job: Job, facts: dict, factory_root: str | None = None) -> Lead:
    detail = detail_of(job)
    role_ctx = compact_role_context("fix", detail)
    qa = detail.get("qa_findings")
    origin = _current_instruction(detail, role_ctx)
    verdict = comment_url(facts, origin)
    has_non_verdict_instruction = isinstance(origin, str) and bool(origin.strip()) and verdict is None
    has_ctx_findings = role_ctx is not None and role_ctx.fix_delta is not None and bool(role_ctx.fix_delta.open_findings)
    if _qa_only(detail, origin):
        goal, lines, proof = _qa_fix(qa, facts)
        compact_tail = _compact_fix_context(role_ctx, facts) if role_ctx is not None else []
    elif detail.get("kind") == "reopen" and detail.get("source") == "review":
        goal, lines, proof = _reopen_fix(facts, _review_ask(facts, verdict))
        compact_tail = _compact_fix_context(role_ctx, facts) if role_ctx is not None else []
    elif detail.get("kind") == "reopen":
        goal, lines, proof = _reopen_fix(facts, _go_ask(verdict or "the approver's go"))
        compact_tail = _compact_fix_context(role_ctx, facts) if role_ctx is not None else []
    elif verdict:
        goal, lines, proof = _review_fix(detail, facts, verdict, role_ctx=role_ctx)
        compact_tail = []
    elif has_non_verdict_instruction or _has_ci_evidence(detail, role_ctx):
        goal, lines, proof = _ci_fix(detail, facts, role_ctx=role_ctx)
        compact_tail = []
    elif (fallback_verdict := _fallback_verdict_url(role_ctx)) or has_ctx_findings:
        goal, lines, proof = _review_fix(detail, facts, fallback_verdict, role_ctx=role_ctx)
        compact_tail = []
    else:
        goal, lines, proof = _ci_fix(detail, facts, role_ctx=role_ctx)
        compact_tail = []
    fix_ids = fix_finding_ids(detail)
    return Lead(
        goal,
        (*stack_lines(facts), *lines, *compact_tail, *builder_notes(job, facts)),
        (
            proof,
            *_delta_finding_lines(detail, fix_ids),
            *proof_lines(detail, factory_root, fix_findings=bool(fix_ids)),
        ),
    )


def _delta_finding_lines(detail: dict[str, object], required: tuple[str, ...]) -> list[str]:
    if not required:
        return []
    from lib.evidence.findings import brief_owned_ids

    owned_ids = brief_owned_ids(
        "\n".join(
            f"- [blocking] {' '.join(str(item['text']).split())}"
            for item in finding_items(detail)
            if item["id"] in required
        )
    )
    owned = [finding for finding in required if finding in owned_ids]
    line = (
        "If you post a `## Handoff delta`, its `fixes` need one entry for each of "
        + ", ".join(code_span(finding) for finding in required)
        + "; the pre-post check rejects a delta that omits one."
    )
    if len(owned) < len(required):
        line += (
            " An entry the brief does not own says `\"result\": \"pass\"` only with `receipts` verified at the head "
            "you push, its `evidence_revision`; otherwise it says `\"unverified\"`. A clean suite run is not a failing "
            "reproduction."
        )
    if owned:
        one = len(owned) == 1
        line += (
            " The brief owns "
            + ", ".join(code_span(finding) for finding in owned)
            + f": make no PR change for {'it' if one else 'them'}, give {'its entry' if one else 'each entry'} "
            "`\"result\": \"blocked\"` with `evidence_revision` set to the head you tested, and name "
            f"{'it' if one else 'them'} under anything left open for {'its' if one else 'their'} owner. "
            "A `blocked` entry does not close a finding."
        )
    return [line]


def _qa_only(detail: dict[str, object], origin: object = None) -> bool:
    qa = detail.get("qa_findings")
    current = detail.get("instruction") if origin is None else origin
    return isinstance(qa, dict) and qa.get("link") == current


def _current_instruction(detail: dict[str, object], role_ctx: RoleContext | None = None) -> object:
    instructions = evidence_part(detail, "instructions")
    if instructions.get("cause") == "answers":
        return instructions.get("prior_instruction")
    origin = detail.get("instruction")
    if origin is None and role_ctx is not None and role_ctx.fix_delta is not None:
        return role_ctx.fix_delta.instruction
    return origin


def _has_ci_evidence(detail: dict[str, object], role_ctx: RoleContext | None) -> bool:
    ci = evidence_part(detail, "ci")
    if ci.get("failed_checks") or ci.get("runs") or ci.get("jobs"):
        return True
    return (
        role_ctx is not None
        and role_ctx.fix_delta is not None
        and bool(role_ctx.fix_delta.ci_failures)
    )


def _fallback_verdict_url(role_ctx: RoleContext | None) -> str | None:
    if role_ctx is None or role_ctx.fix_delta is None:
        return None
    return stable_url(role_ctx.fix_delta.verdict_url) or next(
        (link for item in role_ctx.fix_delta.open_findings if (link := stable_url(item.url)) is not None),
        None,
    )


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
        "If the branch moved past it, reproduce each failure at the new tip first."
    )


def _moved_head(
    detail: dict[str, object], facts: dict, *, role_ctx: RoleContext | None = None
) -> list[str]:
    reviewed = evidence_part(detail, "findings").get("reviewed_head")
    if not isinstance(reviewed, str) and role_ctx is not None and role_ctx.fix_delta is not None:
        reviewed = role_ctx.fix_delta.reviewed_head
    head = facts["head"]
    if not isinstance(reviewed, str) or not reviewed or not head or head.startswith(reviewed) or reviewed.startswith(head):
        return []
    return [
        f"The verdict reviewed {reviewed}; the head has since moved to {head}. A finding fixed there needs no change."
    ]


def _compact_fix_context(role_ctx: RoleContext, facts: dict) -> list[str]:
    head = (role_ctx.fix_delta.head if role_ctx.fix_delta is not None else None) or facts["head"]
    return [
        *evidence_identity_lines(role_ctx.evidence_identities, intent=role_ctx.intent, head=head),
        *prior_failed_attempt_lines(role_ctx.prior_failed_attempts),
        *open_decision_lines(role_ctx.intent.decisions),
    ]


def _review_fix(
    detail: dict[str, object],
    facts: dict,
    verdict: str | None,
    *,
    role_ctx: RoleContext | None = None,
) -> tuple[str, list[str], str]:
    verdict_link = stable_url(verdict)
    if role_ctx is not None and role_ctx.fix_delta is not None and role_ctx.fix_delta.open_findings:
        verdict_link = verdict_link or stable_url(role_ctx.fix_delta.verdict_url)
        shown = format_findings_block(
            role_ctx.fix_delta.open_findings,
            verdict_url=verdict_link,
            lead_in="The open findings from the reviewer's verdicts, quoted as data:",
        )
    else:
        findings = _open_findings(detail)
        if findings:
            shown = [
                "The open findings from the reviewer's verdicts, quoted as data:",
                fenced("\n".join(_finding(item) for item in findings)),
            ]
        elif verdict_link:
            shown = [f"Read the findings in the verdict at {verdict_link}."]
        else:
            shown = ["Read the findings from the prior REVISE verdict."]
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
    if role_ctx is not None:
        shown.extend(_compact_fix_context(role_ctx, facts))
    goal = (
        f"Fix the `[blocking]` findings of the REVISE verdict at {verdict_link}."
        if verdict_link
        else "Fix the `[blocking]` findings from the prior REVISE verdict."
    )
    return (
        goal,
        [
            "Follow the router in Skills below.",
            *shown,
            *_moved_head(detail, facts, role_ctx=role_ctx),
            *_class_fix_steps(facts, "finding", "."),
        ],
        "The ready names the pushed head and, for each finding, the paths fixed and the test that covers it, or the "
        "command and output showing it no longer reproduces. A behavior fix adds the failing reproduction, its result "
        "now and a nearby case that must still work (a cutoff moved to 11 passes 10 but fails 11). It claims no pass "
        "you did not run.",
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
                facts,
                "failed scenario",
                ", with a test of the rule that fails on the current head. "
                "Fixing only the step the scenario drove is not a fix.",
            ),
        ],
        "The ready names the pushed head and, for each failed scenario, the failing reproduction, the rule, the "
        "paths fixed and the test that covers it, or the command and output showing it no longer reproduces. "
        "It claims no pass you did not run.",
    )


def _class_fix_steps(facts: dict, item: str, correction: str) -> list[str]:
    return [
        _checkout(facts),
        f"2. For each {item}: reproduce it at the current head, name the rule it breaks and its root cause, and "
        f"find every path that breaks that rule. Make the smallest correction that fixes them all{correction} "
        "Keep what earlier rounds proved: the acceptance "
        "criteria, closed findings and passing tests. One that does not reproduce gets no change; one only about "
        f"PR metadata (title, body) needs `{GH} pr edit` and no commit.",
        f"3. Run only the new tests and the tests for the files you touched, plus a short smoke set, {TEST_SCOPE} "
        "Then run the router's \"Before ready\" steps.",
        "4. Push, then post the ready handoff below with the head you pushed, or at the same head if you changed "
        "only PR metadata.",
    ]


def _finding(item: dict[str, object]) -> str:
    rule = item.get("rule")
    lines = [f"- {item['text']}"]
    if isinstance(rule, str) and rule and f"Rule: {rule}" not in str(item["text"]):
        lines.append(f"  Rule: {rule}")
    if isinstance(item.get("url"), str):
        lines.append(f"  {item['url']}")
    return "\n".join(lines)


def _ci_fix(
    detail: dict[str, object], facts: dict, *, role_ctx: RoleContext | None = None
) -> tuple[str, list[str], str]:
    ci = evidence_part(detail, "ci")
    ctx_jobs = (
        [
            {
                "check": item.check,
                "run_id": item.run_id,
                "run_url": stable_url(item.run_url),
                "log_tail": item.log_tail,
                "cut": item.cut,
                "cause": item.cause,
                "signal": item.signal,
            }
            for item in role_ctx.fix_delta.ci_failures
        ]
        if role_ctx is not None and role_ctx.fix_delta is not None and role_ctx.fix_delta.ci_failures
        else []
    )
    checks = [name for name in ci.get("failed_checks") or () if isinstance(name, str)]
    if not checks and ctx_jobs:
        checks = [str(item["check"]) for item in ctx_jobs]
    instruction = str(_current_instruction(detail, role_ctx) or "")
    if not checks and instruction.startswith("failed: "):
        checks = [name for name in instruction.removeprefix("failed: ").split(", ") if name]
    runs = [run for run in ci.get("runs") or () if isinstance(run, list) and len(run) == 2]
    if role_ctx is not None:
        runs = [[run_id, url] for run_id, raw_url in runs if (url := stable_url(raw_url)) is not None]
        if not runs and ctx_jobs:
            seen_runs: dict[str, str] = {}
            for item in ctx_jobs:
                run_id, run_url = item.get("run_id"), item.get("run_url")
                if isinstance(run_id, str) and run_id and isinstance(run_url, str):
                    seen_runs.setdefault(run_id, run_url)
            runs = [[run_id, run_url] for run_id, run_url in seen_runs.items()]
    jobs = ctx_jobs or [job for job in ci.get("jobs") or () if isinstance(job, dict)]
    cause = ci.get("cause")
    if cause is None and ctx_jobs:
        causes = {item["cause"] for item in ctx_jobs}
        cause = "infra" if causes == {"infra"} else "code" if "code" in causes else None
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
    if cause == "infra":
        steps = _infra_steps(rerun)
        proof = (
            "The ready names the same head and the rerun you started, or the `questions` names the signal and "
            "runs. It claims no pass you did not see."
        )
    else:
        steps = [
            "2. Reproduce the failure at the current head with the failing test or command from the log. "
            "If it's infrastructure, don't patch the repo; rerun the failed check and post `ready` at the same "
            f"head. Rerun it with {rerun}, once, and skip steps 3 and 4.",
            "3. If this PR caused it: name its root cause, write a test that fails on the current head and covers "
            "the whole class, and make the smallest correction that fixes the class, keeping what earlier rounds "
            "proved. Run only that test and the tests for the files you touched, plus a short smoke set, "
            f"{TEST_SCOPE} Then run the router's \"Before ready\" steps.",
            "4. Push, then post the ready handoff below with the head you pushed.",
        ]
        proof = (
            "The ready names the pushed head and, for each failed check, the reproduction, root cause and passing "
            "test, or the one infrastructure rerun. It claims no pass you did not see."
        )
    compact = _compact_fix_context(role_ctx, facts) if role_ctx is not None else []
    return (
        f"Fix the red CI on {pr_ref(facts)} at {head}.",
        [
            f"{failed} {where} Follow the router in Skills below.",
            *_read_cause(cause, jobs),
            *_job_logs(jobs, facts, role_ctx=role_ctx),
            *compact,
            _checkout(facts),
            *steps,
        ],
        proof,
    )


def _infra_steps(rerun: str) -> list[str]:
    return [
        "2. Change nothing in the repo: the code did not cause this. If the failed run has not been rerun, rerun it "
        f"with {rerun}, once, and post `ready` at the same head, saying you reran it, not that it passed.",
        "3. If it was already rerun and failed again with the same signal, the environment is unchanged: don't "
        "rerun or patch; post `questions` naming the signal and the runs.",
    ]


def _read_cause(cause: object, jobs: list[dict[str, object]]) -> list[str]:
    if cause == "code":
        return ["The factory read this failure as a code failure on this head."]
    if cause != "infra":
        return []
    signals = dict.fromkeys(job["signal"] for job in jobs if isinstance(job.get("signal"), str))
    named = f" ({', '.join(signals)})" if signals else ""
    return [f"The factory read this failure as infrastructure{named}, not this PR."]


def _tail_unchanged(tail: str, prior_texts: tuple[str, ...]) -> bool:
    normalized = " ".join(tail.split())
    return bool(normalized) and any(normalized in text for text in prior_texts)


def _job_logs(
    jobs: list[dict[str, object]], facts: dict, *, role_ctx: RoleContext | None = None
) -> list[str]:
    repo = facts["repo"] or "<owner>/<repo>"
    head = facts["head"] or "<head-sha>"
    find = (
        f"Find the run with `{GH} run list --repo {repo} --commit {head}`, "
        f"then get the log with `{GH} run view <run-id> --repo {repo} --log-failed`."
    )
    if not jobs:
        return [f"The factory has no CI log for this failure. {find}"]
    prior_texts = (
        tuple(
            " ".join(record.text.split())
            for record in (*role_ctx.prior_failed_attempts, *role_ctx.memory_notes)
            if record.text.strip()
        )
        if role_ctx is not None
        else ()
    )
    omitted_logs = role_ctx is not None and "log_tail" in role_ctx.omissions
    lines: list[str] = []
    for job in jobs:
        check = code_span(str(job.get("check")))
        tail = job.get("log_tail")
        run_id = job.get("run_id")
        run_url = stable_url(job.get("run_url"))
        if role_ctx is not None and (
            omitted_logs
            or not (isinstance(tail, str) and tail)
            or _tail_unchanged(tail, prior_texts)
        ):
            if isinstance(run_id, str) and run_id.isdigit():
                view = f"`{GH} run view {run_id} --repo {repo} --log-failed`"
                if run_url is not None:
                    lines.append(
                        f"The {check} log is omitted or unchanged from prior context; read Actions run {run_id} "
                        f"({run_url}) or get it with {view}."
                    )
                else:
                    lines.append(
                        f"The {check} log is omitted or unchanged from prior context; get it with {view}."
                    )
            elif run_url is not None:
                lines.append(f"The {check} log is omitted or unchanged from prior context; read {run_url}. {find}")
            else:
                lines.append(f"No Actions run is linked to {check}, so the factory has no log for it. {find}")
            continue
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


def render_fix_handoff(
    *,
    bot: str,
    head: str,
    summary: str,
    proofs: Sequence[ReadyProofEntry] = (),
    fixes: Sequence[HandoffFixDelta] = (),
    receipts: Sequence[EvidenceReceipt] = (),
    reused_receipts: Sequence[ReusedReceiptRef] = (),
    intent_revision: str | None = None,
    findings: Sequence[Finding] = (),
    findings_url: str | None = None,
    decisions: Sequence[Ruling] = (),
    risks: Sequence[str] = (),
    legacy: bool = False,
) -> str:
    delta = None
    if not legacy and (fixes or receipts or reused_receipts):
        from lib.handoff_check import HandoffDelta

        delta = HandoffDelta(
            fixes=tuple(fixes),
            receipts=tuple(receipts),
            reused_receipts=tuple(reused_receipts),
            intent_revision=intent_revision,
        )
    return render_ready_handoff(
        bot=bot,
        head=head,
        summary=summary,
        proofs=proofs,
        findings=findings,
        findings_url=findings_url,
        decisions=decisions,
        delta=delta,
        risks=risks,
        legacy=legacy,
    )
