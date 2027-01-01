"""The plan job: the builder maps every criterion to work, in a handoff comment."""

from __future__ import annotations

import hashlib

from lib.brief.common import (
    QA_SPLIT,
    QUESTIONS_LINES,
    REQUIREMENT,
    Lead,
    answers_lines,
    detail_of,
    exact_code_span,
    journey_lines,
    read_ticket_line,
    resume_lines,
    ticket_ref,
    title_line,
)
from lib.factory_md import padding_text
from lib.queue import Job

# The most a plan handoff carries: GitHub caps a comment at 65,536 characters.
PLAN_HANDOFF_LIMIT = 60_000


def lead(job: Job, facts: dict, mode: str | None = None) -> Lead:
    if mode == "light":
        mapping = (
            "2. Write the light plan yourself in one pass. Map each acceptance criterion to the "
            "affected file, edit and proof. Then check one concrete edge case and say how to verify it."
        )
        stance = _STANCE
    else:
        mapping = (
            "2. Map every acceptance criterion to the work that meets it and a proof: a test, "
            "command or observation."
        )
        stance = f"{_STANCE} For a consequential tradeoff, name the options and why you chose one."
    return Lead(
        f"Plan {ticket_ref(facts)}.",
        (
            "Follow the router in Skills below.",
            f"1. {read_ticket_line(facts)}",
            *_first_plan_lines(facts),
            f"{mapping} The plan goes in the handoff, not a repo file. {stance}",
            *(journey_lines("plan", facts["qa_plan"]) if facts["qa_plan"] else []),
            "3. Estimate all added and deleted lines in all files: production code, tests, test fixtures, "
            "snapshots, and docs. Put `Estimate: <n>` on its own line in the plan body before any "
            "`## Proposed split`. `orch job done` requires it.",
            "   Optional, on the next line: `Breakdown: production=<n> tests=<n> fixtures=<n> docs=<n>`, "
            "summing to the estimate, with snapshots under fixtures and all other lines under docs. "
            "It explains a size stop and never changes the size.",
            "4. The size check multiplies the estimate by "
            f"{padding_text(facts['plan_padding_factor'])} and rounds up. "
            f"Above {facts['plan_max_lines']} lines or {facts['plan_max_criteria']} criteria, add a "
            "`## Proposed split` with a `### <title>` block per part. Use `- ac-<n>: ...` lines, "
            "with criteria the part delivers in full copied word for word, including each `ac-<n>` id, "
            "`qa(<journey>):` tag, targeted journey, file or command, and named test or obligation. "
            "When an outcome spans parts, the integrating part copies "
            "the criterion and its full pass test word for word and lists every prerequisite in `Depends on:`. "
            "Each prerequisite states an obligation testable on its own revision under the same `ac-<n>` id "
            "and any `(req: <id>)` tag, without the parent's `proof:` IDs. A prerequisite never claims "
            "the integration proof. Give each part `Estimate: <n>` and one `Depends on: part <i>, <k>` "
            "line naming every part it needs, or `Depends on: none`. If the parent has `Touches:`, "
            "filing requires a matching write path per part. Optional `Touches: <paths>` lines may list "
            "only matching paths. "
            + (
                "Every part whose write set matches `qa.paths` must carry at least one `qa:` criterion: "
                "give it one of the parent's `qa:` criteria if it delivers it, else write a new standalone "
                "`qa:` criterion for what that part makes visible, naming where to go, what to do and what "
                "must be seen, drivable with the journey's fixtures. "
                if _has_qa_split_rule(facts)
                else ""
            )
            + "If the ticket keeps work from an abandoned or replaced PR, plan to port it onto this branch "
            "as new commits with the factory's `bin/port-branch`, never by merging or starting from the old head, "
            "and repeat that rule in the `Scope:` text of every split part that carries the work. "
            "With GitHub tickets and an intake label, the dispatcher files each "
            "parsed part as a ticket and the parent issue closes when its last part merges. Otherwise "
            "the plan waits for Max. Neither starts the build.",
            f"5. Post the plan handoff below with `round={facts['plan_round']}/2`: "
            "`ac=met` when every criterion is mapped, else `ac=unmet unsat=<ac-n>` naming the "
            "unmapped one; omit `unsat=` otherwise.",
            title_line(facts),
            *answers_lines(detail_of(job)),
            *resume_lines(detail_of(job)),
            *QUESTIONS_LINES,
        ),
        ("The plan maps every `ac-<n>` to work and a named proof, and carries the `Estimate:` line.",),
    )


_STANCE = (
    "Cite each `ac-<n>`; do not reprint the ticket. Its goal and criteria bind; "
    "its implementation suggestions are yours to revise. Name each material unknown (one that "
    "changes the work or a proof) and how you settled it, or say none."
)


def _brief_ticket_body(body: str) -> str | None:
    lines = body.splitlines()
    for index, line in enumerate(lines[:-1]):
        fence = lines[index + 1]
        if line == "### Ticket" and len(fence) >= 3 and set(fence) == {"`"}:
            rest = lines[index + 2 :]
            return "\n".join(rest[: rest.index(fence)]) if fence in rest else None
    return None


def _has_qa_split_rule(facts: dict) -> bool:
    qa_plan = facts["qa_plan"]
    if qa_plan is None:
        return False
    if qa_plan.checks:
        return True
    ticket_text = facts["ticket_text"]
    from lib.feeder.template import parse_intake

    for text in (
        _brief_ticket_body(ticket_text.brief) if ticket_text.brief else None,
        ticket_text.criteria_text,
        ticket_text.brief,
    ):
        if text and parse_intake(text, ()).qa_criteria:
            return True
    return False


def _first_plan_lines(facts: dict) -> list[str]:
    if facts["plan_round"] != 2:
        return []
    lines = []
    unmapped = facts["unmapped"]
    if unmapped and unmapped.startswith(REQUIREMENT):
        lines.append(
            f"The first plan's split does not carry {_requirement_ref(unmapped.removeprefix(REQUIREMENT))} "
            "as the ticket maps it. Copy the ticket's `(req: <id>, proof: <id>)` tags into the parts that own them, "
            "add no ID the ticket does not name, and keep what the first plan already mapped."
        )
    elif unmapped and unmapped.startswith(QA_SPLIT):
        parts = unmapped.removeprefix(QA_SPLIT).split(",")
        reasons = "; ".join(f"part {number} touches qa paths and has no qa criterion" for number in parts)
        lines.append(
            f"The first plan's split was refused: {reasons}. "
            "Give each offending part one of the parent's `qa:` criteria if it delivers it, else write a new "
            "standalone `qa:` criterion for what it makes visible, and keep what the first plan already mapped."
        )
    elif unmapped:
        lines.append(
            f"The first plan left `{unmapped}` unmapped. Map it, and keep what the "
            "first plan already mapped."
        )
    if facts["plan_text"]:
        lines.append("The first plan is quoted in the First plan section below.")
    return lines


# Longest requirement ID a correction quotes; split_coverage IDs have no length cap of their own.
_REQUIREMENT_LIMIT = 128
_REQUIREMENT_PREFIX = 64


def _requirement_ref(requirement: str) -> str:
    if requirement.isprintable() and requirement == requirement.strip() and len(requirement) <= _REQUIREMENT_LIMIT:
        return f"requirement {exact_code_span(requirement)}"
    prefix = "".join(
        ch if ch.isprintable() else ch.encode("unicode_escape").decode() for ch in requirement[:_REQUIREMENT_PREFIX]
    )
    digest = hashlib.sha256(requirement.encode("utf-8", "surrogatepass")).hexdigest()[:16]
    return (
        f"the requirement whose ID begins {exact_code_span(prefix)} "
        f"({len(requirement)} characters, SHA-256 `{digest}`)"
    )


def handoff(bot: str, facts: dict) -> tuple[str, str]:
    header = (
        f"<!-- orch:v1 kind=plan from={bot} role=builder ac=<met|unmet> "
        f"round={facts['plan_round']}/2 unsat=<id> -->"
    )
    example = f"The plan and any proposed split in at most {PLAN_HANDOFF_LIMIT:,} characters."
    return header, example
