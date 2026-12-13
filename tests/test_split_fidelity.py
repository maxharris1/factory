"""Offline replay of #4454's split into #4590, where a child silently lost an obligation the parent gave it."""

from __future__ import annotations

from collections.abc import Callable

import pytest

from lib.feeder.template import IntakeTemplate, parse_intake
from lib.followups import split_dependencies, split_issue, split_parts

BOARD = "docs/design/mission-control/live-qa/artboards/QaLane.dc.html"
JOURNEY = "dashboard-session-drawer"
BAR = "a bar with one segment per scenario"

UI_PARENT = f"""Risk: low
Plan first: no
Depends on: none
Features: {JOURNEY}
Design ref: {BOARD}

## Acceptance criteria
- qa({JOURNEY}): In the sign-in lane, click `replay` on lane 1: the page shows a frame image and a scrubber.
- A frame request that answers 404 shows `frame expired` in place of the image.
- The header shows {BAR}.
- Signed out, the view shows the read-only notice.
"""

UI_PLAN = f"""## Proposed split

### the QA lane view: header and Plan
- ac-4: Signed out, the view shows the read-only notice.
- ac-3: The header shows {BAR}.
Depends on: none

### the QA lane view: browser stage
- ac-2: The stage matches board `{BOARD}`. A frame request that answers 404 shows `frame expired` in place of the image.
Depends on: part 1

### the QA lane view: the sign-in lane's replay
- ac-1: qa({JOURNEY}): In the sign-in lane, click `replay` on lane 1: the page shows a frame image and a scrubber.
Depends on: part 2
"""

UI_OWNERS = {"bar": 1, "board": 2, "qa": 3}

BACKEND_PARENT = """Risk: low
Plan first: no
Depends on: none

## Acceptance criteria
- poll_once enqueues one shadow classification per changed ticket.
- has_pending reports a queued classification.
"""

BACKEND_PLAN = """## Proposed split

### enqueue from poll_once
- ac-1: poll_once enqueues one shadow classification per changed ticket.
Depends on: none

### has_pending
- ac-2: has_pending reports a queued classification.
Depends on: part 1
"""

BACKEND_REQUIREMENTS = {
    "enqueue": ("one shadow classification per changed ticket", 1),
    "has_pending": ("has_pending reports", 2),
}


def _children(plan: str, parent: IntakeTemplate) -> tuple[IntakeTemplate, ...]:
    parts = split_parts(plan)
    children = []
    for number, (part, depends) in enumerate(zip(parts, split_dependencies(parts), strict=True), 1):
        _, body = split_issue(
            "4454", "https://example.invalid/plan", "7645527595", number, part,
            part.risk or "low", tuple(4588 + ref for ref in depends), parent.journeys,
        )
        child = parse_intake(body, ())
        assert child.defects == (), body
        children.append(child)
    return tuple(children)


Kept = Callable[[IntakeTemplate], bool]


def _obligations(
    parent: IntakeTemplate, owners: dict[str, int], requirements: dict[str, tuple[str, int]]
) -> dict[str, tuple[int, Kept]]:
    found = {name: (owner, lambda c, p=phrase: any(p in item for item in c.criteria))
             for name, (phrase, owner) in requirements.items()}
    for ref in parent.design_refs:
        found["board"] = (owners["board"], lambda c, r=ref: r in c.design_refs or any(r in i for i in c.criteria))
    for journey in parent.journeys:
        found["qa"] = (owners["qa"], lambda c, j=journey.id: j in {x.id for x in c.journeys}
                       and any(j in q.journeys for q in c.qa_criteria))
    return found


def _losses(parent_body: str, plan: str, owners: dict[str, int], requirements: dict[str, tuple[str, int]]):
    parent = parse_intake(parent_body, ())
    assert parent.defects == ()
    children = _children(plan, parent)
    return tuple(
        name for name, (owner, kept) in _obligations(parent, owners, requirements).items()
        if owner > len(children) or not kept(children[owner - 1])
    )


def _ui_losses(plan: str) -> tuple[str, ...]:
    return _losses(UI_PARENT, plan, UI_OWNERS, {"bar": (BAR, UI_OWNERS["bar"])})


def test_complete_split_keeps_bar_board_and_qa_with_their_children():
    parent = parse_intake(UI_PARENT, ())
    obligations = _obligations(parent, UI_OWNERS, {"bar": (BAR, UI_OWNERS["bar"])})
    assert sorted(obligations) == ["bar", "board", "qa"]
    assert _ui_losses(UI_PLAN) == ()


@pytest.mark.parametrize(("lost", "old", "new"), [
    ("bar", f"- ac-3: The header shows {BAR}.\n", f"Scope:\n- The header's per-scenario progress bar.\n"),
    ("board", f"The stage matches board `{BOARD}`. ", ""),
    ("qa", f"- ac-1: qa({JOURNEY}): ", "- ac-1: "),
])
def test_dropping_one_obligation_names_exactly_that_loss(lost, old, new):
    assert old in UI_PLAN
    assert _ui_losses(UI_PLAN.replace(old, new)) == (lost,)


def test_backend_split_reports_no_false_loss():
    assert _losses(BACKEND_PARENT, BACKEND_PLAN, {}, BACKEND_REQUIREMENTS) == ()
