"""The standard brief a waiter hands its harness for one job (#80).

`orch wait <bot> --autostart` claims a job and starts the bot's harness under
`orch job run` itself, so the brief is the whole hand-off: no model turn and
no bot-to-bot message sits between the claim and the start. There is one
brief per job kind:

* implement: a `build` or `plan` job (the builder);
* fix: a `fix` job (CI red, or a REVISE verdict);
* review: a `review` job (the cross-family reviewer);
* merge-only: an `update-from-main` job (#130), or a `fix` job whose detail
  says `"kind": "merge-only"` (bring the base branch in by a merge commit,
  nothing else);
* rebase: a `fix` job whose detail says `"kind": "rebase"` (rebase onto the
  base branch or rebuild from it with one port commit when `rebase.port` is
  true, then push with a lease).

Each brief is rendered from the job row alone: repo, PR or ticket, head sha,
round and cap, risk, the review rules (docs/SPEC.md section 8) in a review
brief, and the orch:v1 handoff header the job must end with (section 5). The target repo's factory.md prose is appended as an
additional-context section (lib/factory_md.py parse_factory_context), so
project-specific behavior stays in each repo's factory.md.

Job text is data. Concise job identifiers, operational fields (`gitBranchName`,
`proof`, `brief_url`), and any non-JSON `raw_detail` appear inside one fenced
"Job data" block, whose fence is longer than any backtick run in it. A value
shown outside that block (repo, ticket, head, round, risk, base branch, PR
number) is shown only when it matches its strict form; otherwise the brief
says it is missing and points at the data.
The brief is passed to the harness on stdin and as a file, never in an argv.

A job placed on a remote device (issue #85) gets the same brief with two
differences: its working directory is the job's checkout in the job
directory on that device (`$ORCH_JOB_WORKTREE`), and since the device has no
orch.db, the harness does not run `orch job done`. It ends its output with
`ORCH-HANDOFF: <comment-id>` (or `ORCH-HANDOFF: failed`) and the waiter runs
`orch job done` on the box.

The package splits the renderer by part: `common` (job facts and the shared
sections), `context` (factory.md), `rules`, `skills`, and one module per job
(`plan`, `build`, `fix`, `review`, `merge_only`, `rebase`). `qa` renders the
brief for one QA lane (#762), a cloud agent that drives the app live; it takes
a lane's facts, not a job row, through `render_qa_brief`. tests/snapshots/brief holds
one rendered brief per job kind and tests/snapshots/qa one per lane kind;
regenerate both with `python tests/regenerate_brief_snapshots.py`, never by
hand.
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

from lib.brief import build, fix, merge_only, plan, rebase, review, skills
from lib.brief.qa import render_qa_brief
from lib.brief.crm_evidence import isolated_evidence
from lib.brief.common import (
    BOTS,
    TEXT_LIMIT,
    BriefError,
    Lead,
    blocked_lead,
    data_section,
    decided_section,
    detail_of,
    facts_of,
    handoff_section,
    job_section,
    lead_sections,
    questions_handoff_section,
    title,
)
from lib.brief.context import context_section
from lib.brief.inline import PLAN_TEXT_LIMIT, quoted_section, ticket_section
from lib.brief.plan import PLAN_HANDOFF_LIMIT
from lib.brief.rules import finish_section, review_rules, rules
from lib.factory_md import FactoryContext
from lib.pstack_pin import ROOT
from lib.queue import Job

__all__ = [
    "KINDS",
    "PLAN_HANDOFF_LIMIT",
    "TEXT_LIMIT",
    "BriefError",
    "brief_kind",
    "render_brief",
    "render_qa_brief",
]

KINDS = ("implement", "fix", "review", "merge-only", "rebase")

_NO_ROUTER = ("merge-only", "rebase")

_ACTION_KINDS = {
    "build": "implement",
    "plan": "implement",
    "fix": "fix",
    "review": "review",
    "update-from-main": "merge-only",
}


def brief_kind(job: Job) -> str:
    action = job.request.action
    kind = _ACTION_KINDS.get(action)
    if kind is None:
        raise BriefError(f"no standard brief for a {action!r} job")
    named = detail_of(job).get("kind") if action == "fix" else None
    return named if named in _NO_ROUTER else kind


def render_brief(
    job: Job,
    *,
    bot: str,
    context: FactoryContext | None,
    context_ref: str | None = None,
    context_note: str | None = None,
    remote_device: str | None = None,
    factory_root: str | None = None,
    pin_root: Path = ROOT,
    handoff_via_marker: bool = False,
) -> str:
    """The brief for job, as `bot` runs it. See the module doc.

    remote_device names the remote device the job is placed on, or None on
    the box. factory_root is the placed device's deployed factory checkout;
    the Skills section names files under it, checked against pin_root's
    skills.lock. A plan, build, fix or review job whose files cannot be named
    gets a questions-only brief (fail closed)."""
    if bot not in BOTS:
        raise BriefError(f"{bot!r} is not a harness bot")
    if f"{job.request.recipient}-bot" != bot:
        raise BriefError(f"job {job.id} belongs to {job.request.recipient}, not {bot}")
    kind = brief_kind(job)
    detail = detail_of(job)
    facts = facts_of(job, detail, context)
    role = "reviewer" if kind == "review" else "builder"
    mode = None
    if kind == "review":
        mode = review.review_mode(facts)[0]
    elif _is_plan(job, kind) and detail.get("plan_mode") == "light":
        mode = "light"
    router = (
        None
        if kind in _NO_ROUTER
        else skills.resolve(
            role,
            bot,
            factory_root,
            pin_root,
            action=job.request.action,
            mode=mode,
        )
    )
    decided = (
        decided_section(detail, reviewer=kind == "review")
        if kind not in _NO_ROUTER and not isinstance(router, str)
        else None
    )
    ticket = (
        ticket_section(facts["ticket_text"], review=kind == "review", criteria_url=review.criteria_url(detail, facts))
        if kind not in _NO_ROUTER and not isinstance(router, str)
        else None
    )
    if isinstance(router, str):
        lead = blocked_lead(router)
        middle = [questions_handoff_section(bot, role, facts)]
    else:
        lead = _lead(job, kind, facts, mode, factory_root)
        if kind in _NO_ROUTER:
            lead = replace(lead, method=(*lead.method, skills.method_only_note(factory_root)))
        middle = [
            *([skills.section(router)] if router is not None else []),
            *(review.evidence_sections(detail, facts) if kind == "review" else []),
            *([ticket] if ticket is not None else []),
            *(isolated_evidence(facts["repo"], facts["pr"], role) if not _is_plan(job, kind) else []),
            *_knowledge_sections(detail),
            *_quoted_sections(facts),
            *([decided] if decided is not None else []),
            _handoff(job, bot, kind, facts),
        ]
    parts = [
        title(kind),
        lead_sections(bot, lead),
        job_section(job, bot, kind, facts, remote_device),
        *middle,
        finish_section(job, bot, remote_device, handoff_via_marker=handoff_via_marker),
        *([review_rules(facts)] if kind == "review" else []),
        rules(
            remote_device,
            follow_ups=kind != "review" and review.filing_active(facts),
            factory_root=factory_root,
        ),
        data_section(job, detail, facts),
        context_section(facts, context, context_ref, context_note, reviewer=kind == "review"),
    ]
    return "\n\n".join(part.rstrip() for part in parts) + "\n"


def _knowledge_sections(detail: dict) -> list[str]:
    from lib import role_context

    packet = detail.get("role_context")
    if not isinstance(packet, dict):
        return []
    try:
        knowledge = role_context.read_knowledge(packet.get("knowledge"))
    except ValueError as exc:
        raise BriefError(f"invalid knowledge packet: {exc}") from exc
    return [] if knowledge is None else [role_context.render_knowledge(knowledge)]


def _quoted_sections(facts: dict) -> list[str]:
    sections = []
    if facts["plan_text"]:
        sections.append(
            quoted_section(facts["plan_title"], facts["plan_text"], facts["plan"], PLAN_TEXT_LIMIT)
        )
    return sections


def _is_plan(job: Job, kind: str) -> bool:
    return kind == "implement" and job.request.action == "plan"


def _lead(job: Job, kind: str, facts: dict, mode: str | None, factory_root: str | None = None) -> Lead:
    if _is_plan(job, kind):
        return plan.lead(job, facts, mode)
    if kind == "implement":
        return build.lead(job, facts, factory_root)
    if kind == "fix":
        return fix.lead(job, facts, factory_root)
    if kind == "review":
        return review.lead(facts, detail_of(job))
    if kind == "rebase":
        return rebase.lead(job, facts, factory_root)
    return merge_only.lead(job, facts, factory_root)


def _handoff(job: Job, bot: str, kind: str, facts: dict) -> str:
    if kind == "review":
        detail = detail_of(job)
        header, example = (
            review.handoff(bot, facts, detail)
            if "role_context" in detail
            else review.handoff(bot, facts)
        )
    elif _is_plan(job, kind):
        header, example = plan.handoff(bot, facts)
    else:
        header, example = build.ready_handoff(bot)
    role = "reviewer" if kind == "review" else "builder"
    return handoff_section(bot, role, facts, header, example)
