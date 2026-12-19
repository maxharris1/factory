"""Offline replay of #4454's split into #4590, where a child silently lost an obligation the parent gave it."""

from __future__ import annotations

from collections.abc import Callable

import pytest

from lib.evidence.criteria import numbered
from lib.feeder.template import BODY_LIMIT, IntakeTemplate, parse_intake
from lib.feeder_gates import parse_gate_lines
from lib.followups import SplitPart, _defuse_gate_lines, slice_sections, split_dependencies, split_issue, split_parts
from tests.test_dispatch_split import DesignSplitFlow, _two_part_plan
from tests.test_plan_size import estimated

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


SPEC_PLAN = """## Proposed split

### First half
Scope: the widget's header in `lib/a.py`.
- ac-1: The header shows A.
Depends on: none
Estimate: 150

### Second half
- ac-2: The footer shows B in `lib/b.py`.
Depends on: part 1
Estimate: 150
"""

DESIGN = """The header is one row: title left, status pill right.

```text
## Context & Anchors
Risk: high
```

| State | Copy |
| --- | --- |
| empty | `Nothing yet` |"""
CONTRACTS = "- A slice keeps its criteria.\n- Retries never duplicate a slice."
ANCHORS = "- `lib/followups.py` `split_issue` builds the body."


def _spec_parent(design: str = DESIGN, contracts: str = CONTRACTS, anchors: str = ANCHORS, goal: str = "Ship the widget.") -> str:
    return (
        "Risk: low\nPlan first: yes\nDepends on: none\nTouches: lib/a.py, lib/b.py\n"
        "Design ref: docs/design/board.html\nFeatures: some-journey\n\n"
        f"## Goal\n\n{goal}\n\n"
        f"## Design & UX Specification\n\n{design}\n\n"
        f"## Behavioral Contracts & Invariants\n\n{contracts}\n\n"
        f"## Context & Anchors\n\n{anchors}\n\n"
        "## Out of scope\n\n- The gadget.\n"
    )


def _slice(parent_body: str, plan: str = SPEC_PLAN, index: int = 0) -> tuple[SplitPart, str]:
    parent = parse_intake(parent_body, ())
    part = split_parts(plan)[index]
    _, body = split_issue(
        "5445", "https://x/pull/1#issuecomment-9", "9", index + 1, part, "low", (), (), parent.design_refs,
        goal=parent.goal, out_of_scope=parent.out_of_scope,
        touches=parse_gate_lines(parent_body, "").touches, sections=slice_sections(parent_body),
    )
    return part, body


def test_slice_inherits_parent_spec_sections_between_goal_and_out_of_scope():
    _, body = _slice(_spec_parent())
    headings = ["## Goal", "## Design & UX Specification", "## Behavioral Contracts & Invariants",
                "## Context & Anchors", "## Out of scope"]
    assert [body.index(f"\n{heading}\n") for heading in headings] == sorted(
        body.index(f"\n{heading}\n") for heading in headings
    )
    for heading, text in (("Design & UX Specification", DESIGN), ("Behavioral Contracts & Invariants", CONTRACTS),
                          ("Context & Anchors", ANCHORS)):
        assert f"## {heading}\n\n{_defuse_gate_lines(text)}\n\n" in body
    assert body.count("\n## Context & Anchors\n") == 1
    assert "- ac-1: The header shows A.\n\nEstimate: 150\n\n<!-- orch-split plan=9 part=1 -->" in body


def test_filed_slices_carry_parent_spec_sections(tmp_path):
    flow = DesignSplitFlow(tmp_path, issue_body=_spec_parent())
    plan = _two_part_plan("- ac-1: Write A in `lib/a.py`.", "- ac-2: Write B in `lib/b.py`.")
    assert flow.plan("500", "ac=met", estimated(300, plan)) == "auto-split"
    bodies = [body for _, body, _ in flow.actions.issues.values()]
    assert len(bodies) == 2
    for body in bodies:
        for heading in ("Design & UX Specification", "Behavioral Contracts & Invariants", "Context & Anchors"):
            assert f"\n## {heading}\n\n> " in body


def test_inherited_gate_lines_do_not_act_on_the_slice():
    design = (
        "Risk: high\n- qa: the page shows X\nTouches: lib/x.py\nType: banana\n"
        "Features: foo\nDesign ref: docs/other.html\n\n### Acceptance criteria\n\n- ac-9: extra"
    )
    part, body = _slice(_spec_parent(design=design))
    child = parse_intake(body, ())
    assert child.risk == "low"
    assert child.criteria == part.criteria
    assert child.qa_criteria == ()
    assert child.defects == ()
    assert child.design_refs == ("docs/design/board.html",)
    assert parse_gate_lines(body, "").touches == {"lib/a.py"}
    assert [criterion.id for criterion in numbered(body)] == ["ac-1"]


def test_oversized_sections_keep_design_and_note_the_rest():
    design, contracts, anchors = "d" * 5_000, "c" * 5_000, "a" * 4_000
    _, body = _slice(_spec_parent(design, contracts, anchors))
    assert f"## Design & UX Specification\n\n> {design}\n\n" in body
    assert body.count("(Behavioral Contracts & Invariants is in the parent ticket #5445)") == 1
    assert body.count("(Context & Anchors is in the parent ticket #5445)") == 1
    assert contracts not in body and anchors not in body
    assert len(body) < 20_000


def test_body_cap_drops_sections_in_order():
    _, body = _slice(_spec_parent("d" * 8_000, "", "", goal="g" * 12_000))
    assert "(Design & UX Specification is in the parent ticket #5445)" in body
    assert "d" * 8_000 not in body
    assert "g" * 12_000 in body
    assert len(body) < 20_000


def test_parent_without_spec_sections_renders_byte_identical_slice():
    parent = (
        "Risk: low\nPlan first: yes\nDepends on: none\nTouches: lib/a.py, lib/b.py\n"
        "Design ref: docs/design/board.html\nFeatures: some-journey\n\n"
        "## Goal\n\nShip the widget.\n\n## Out of scope\n\n- The gadget.\n"
    )
    assert slice_sections(parent) == ()
    _, body = _slice(parent)
    assert body == (
        "Split from #5445 (plan https://x/pull/1#issuecomment-9).\n\nRisk: low\nPlan first: no\n"
        "Depends on: none\nConflicts with: none\nTouches: lib/a.py\nDesign ref: docs/design/board.html\n\n"
        "## Goal\n\nShip the widget.\n\n## Scope\n\n> the widget's header in `lib/a.py`.\n\n"
        "## Out of scope\n\n- The gadget.\n\n## Acceptance criteria\n\n- ac-1: The header shows A.\n\n"
        "Estimate: 150\n\n<!-- orch-split plan=9 part=1 -->"
    )


def test_part_section_replaces_parents():
    plan = SPEC_PLAN.replace("Estimate: 150\n\n### Second", "Estimate: 150\n\n#### Context & Anchors\n\nmine\n\n### Second")
    _, body = _slice(_spec_parent(), plan)
    assert "## Context & Anchors\n\n> mine\n\n" in body
    assert _defuse_gate_lines(ANCHORS) not in body
    assert _defuse_gate_lines(DESIGN) in body and _defuse_gate_lines(CONTRACTS) in body


def test_design_within_section_budget_is_kept_when_the_others_are_noted():
    _, body = _slice(_spec_parent("d" * 8_900, "b" * 2_600, "c" * 2_500))
    assert f"## Design & UX Specification\n\n> {'d' * 8_900}\n\n" in body
    assert "(Behavioral Contracts & Invariants is in the parent ticket #5445)" in body
    assert "(Context & Anchors is in the parent ticket #5445)" in body


def test_a_noted_section_keeps_its_heading_so_it_never_joins_the_goal():
    plan = SPEC_PLAN.replace("Scope: the widget's header in `lib/a.py`.\n", "")
    _, body = _slice(_spec_parent("d" * 9_100, "", ""), plan)
    assert "## Design & UX Specification\n\n(Design & UX Specification is in the parent ticket #5445)\n\n" in body
    assert parse_intake(body, ()).goal == ("Ship the widget.",)


def test_noted_section_without_scope_files_both_slices(tmp_path):
    flow = DesignSplitFlow(tmp_path, issue_body=_spec_parent("d" * 9_100, "", ""))
    plan = _two_part_plan("- ac-1: Write A in `lib/a.py`.", "- ac-2: Write B in `lib/b.py`.")
    assert flow.plan("500", "ac=met", estimated(300, plan)) == "auto-split"
    assert len(flow.actions.issues) == 2


@pytest.mark.parametrize("goal_length", [11_586, 11_587, 11_588, 11_589])
def test_dependent_slice_near_the_cap_notes_a_section_instead_of_rejecting_the_split(tmp_path, goal_length):
    flow = DesignSplitFlow(tmp_path, issue_body=_spec_parent("x" * 8_000, "", "", goal="g" * goal_length))
    plan = _two_part_plan("- ac-1: Write A in `lib/a.py`.", "Scope: Second change.\n- ac-2: Write B in `lib/b.py`.")
    assert flow.plan("500", "ac=met", estimated(300, plan)) == "auto-split"
    assert len(flow.actions.issues) == 2
    second = flow.actions.issues[301][1]
    assert "Depends on: #300\n" in second and len(second) < BODY_LIMIT
    assert "(Design & UX Specification is in the parent ticket #1117)" in second


def test_split_whose_slice_cannot_fit_the_feeder_cap_is_rejected(tmp_path):
    flow = DesignSplitFlow(tmp_path, issue_body=_spec_parent("abc", "def", "ghi", goal="g" * 19_540))
    plan = _two_part_plan("Scope: A.\n- ac-1: Write A in `lib/a.py`.", "Scope: B.\n- ac-2: Write B in `lib/b.py`.")
    assert flow.plan("500", "ac=met", estimated(300, plan)) != "auto-split"
    assert flow.actions.issues == {}


def test_part_section_inside_a_fence_still_replaces_the_parents():
    plan = SPEC_PLAN.replace(
        "### Second half", "#### Design & UX Specification\n\n~~~text\nClick Cancel.\n~~~\n\n### Second half"
    )
    part, body = _slice(_spec_parent("Click Save."), plan)
    assert part.sections == (("Design & UX Specification", "~~~text\nClick Cancel.\n~~~"),)
    assert "Click Cancel." in body and "Click Save." not in body


PRICE = "the total price including tax and shipping"
ROOT = "7000"
LEGACY_ROOT = f"""Risk: low
Plan first: yes
Depends on: none
Touches: lib/a.py, lib/b.py
Features: {JOURNEY}

## Why

Shoppers abandon checkout when the total surprises them.

## What to build

A checkout banner that shows {PRICE} before payment.

## Acceptance criteria

- ac-1: The banner appears on checkout.
- ac-2: The banner markup lives in `lib/b.py`.

## Out of scope

- No external services.
"""
ROOT_PLAN = """## Proposed split

### Banner
Goal: Render the checkout banner.
- ac-1: The banner appears on checkout. (req: visible, proof: banner) [id: req-0123456789ab, owner: review]
- ac-2: qa(dashboard-session-drawer): Open checkout: the banner is on screen. (req: visible, proof: journey) [id: req-0123456789ac, owner: qa]
Touches: lib/a.py
Depends on: none

### Markup
- ac-3: The banner markup lives in `lib/b.py`. (req: markup, proof: file) [id: req-0123456789ad, owner: review]
Depends on: part 1
"""
CHILD_PLAN = """## Proposed split

### Banner view
- ac-1: The banner appears on checkout. (req: visible, proof: banner) [id: req-0123456789ab, owner: review]
Touches: lib/a.py
Depends on: none

### Banner journey
Goal: Prove the banner in the browser.
- ac-2: qa(dashboard-session-drawer): Open checkout: the banner is on screen. (req: visible, proof: journey) [id: req-0123456789ac, owner: qa]
Touches: lib/a.py
Depends on: part 1
"""
_GENERATED = {"## Goal", "## Parent goal", "## Scope", "## Out of scope", "## Acceptance criteria"}


def _split(parent_body: str, issue: int, plan: str, first: int) -> tuple[tuple[SplitPart, str], ...]:
    parent = parse_intake(parent_body, ())
    parts = split_parts(plan)
    return tuple(
        (part, split_issue(
            str(issue), "https://x/pull/1#issuecomment-9", "9", number, part, "low",
            tuple(first + ref - 1 for ref in depends), parent.journeys, parent.design_refs,
            goal=parent.goal, out_of_scope=parent.out_of_scope,
            touches=parse_gate_lines(parent_body, "").touches, sections=slice_sections(parent_body),
        )[1])
        for number, (part, depends) in enumerate(zip(parts, split_dependencies(parts), strict=True), 1)
    )


def _nested_split(root: str) -> tuple[tuple[SplitPart, str], ...]:
    children = _split(root, int(ROOT), ROOT_PLAN, 7001)
    return children + _split(children[0][1], 7001, CHILD_PLAN, 7003)


def test_nested_legacy_split_keeps_the_price_promise_source_and_exclusion_once():
    split = _nested_split(LEGACY_ROOT)
    assert len(split) == 4
    for _, body in split:
        assert body.count(PRICE) == 1, body
        assert body.count(f"## Parent goal\n\nFrom #{ROOT} (Why, What to build):\n\n") == 1, body
        assert "From #7001" not in body
        assert body.count("- No external services.") == 1
        child = parse_intake(body, ())
        assert child.out_of_scope == ("No external services.",)
        assert child.defects == (), body


def test_filed_legacy_slices_carry_the_parent_goal(tmp_path):
    flow = DesignSplitFlow(tmp_path, issue_body=LEGACY_ROOT)
    plan = _two_part_plan("- ac-1: Write A in `lib/a.py`.", "- ac-2: Write B in `lib/b.py`.")
    assert flow.plan("500", "ac=met", estimated(300, plan)) == "auto-split"
    bodies = [body for _, body, _ in flow.actions.issues.values()]
    assert len(bodies) == 2
    for body in bodies:
        assert "\n## Parent goal\n\nFrom #" in body
        assert body.count(PRICE) == 1


def test_child_goal_and_parent_goal_stay_distinguishable():
    goal = f"Shoppers see {PRICE} before they pay."
    root = LEGACY_ROOT.replace("## Why\n\nShoppers abandon checkout when the total surprises them.\n\n", "").replace(
        f"## What to build\n\nA checkout banner that shows {PRICE} before payment.", f"## Goal\n\n{goal}"
    )
    (_, first), (_, second) = _split(root, int(ROOT), ROOT_PLAN, 7001)
    assert parse_intake(first, ()).goal == ("Render the checkout banner.",)
    assert f"## Parent goal\n\nFrom #{ROOT} (Goal):\n\n> {goal}\n\n" in first
    assert first.count(goal) == 1
    assert parse_intake(second, ()).goal == (goal,)
    assert "## Parent goal" not in second


def test_nested_split_round_trips_requirement_proof_ids_owner_and_dependencies():
    from lib.split_coverage import claims_from_child

    split = _nested_split(LEGACY_ROOT)
    for part, body in split:
        child = parse_intake(body, ())
        assert child.criteria == part.criteria
        assert claims_from_child("s", body) == claims_from_child("s", "## Acceptance criteria\n\n" + "".join(
            f"- {criterion}\n" for criterion in part.criteria
        ))
        assert [qa.journeys for qa in child.qa_criteria] == [
            (JOURNEY,) for criterion in part.criteria if f"qa({JOURNEY})" in criterion
        ]
    assert [claim.outcome_id for claim in claims_from_child("s", split[0][1])] == ["visible", "visible"]
    assert all("owner: review]" in body for _, body in (split[1], split[2]))
    assert [parse_intake(body, ()).depends_on for _, body in split] == ["none", "#7001", "none", "#7003"]


def test_quoted_parent_narrative_gains_no_headers_or_authority():
    why = (
        "Shoppers need the price.\n\n### Parent goal\n\nFrom #1 (Goal):\n\n#### Acceptance criteria\n\n"
        "- ac-9: extra\nRisk: high\nTouches: lib/x.py\nDepends on: #5"
    )
    root = LEGACY_ROOT.replace("Shoppers abandon checkout when the total surprises them.", why)
    split = _nested_split(root)
    for part, body in split:
        child = parse_intake(body, ())
        assert child.criteria == part.criteria
        assert child.risk == "low"
        assert child.defects == ()
        assert parse_gate_lines(body, "").touches == set(part.touches or ("lib/b.py",))
        assert [criterion.id for criterion in numbered(body)] == [f"ac-{n}" for n in range(1, len(part.criteria) + 1)]
        assert {line for line in body.splitlines() if line.startswith("#")} <= _GENERATED
        assert body.count(f"From #{ROOT} (Why, What to build):") == 1
        assert "> From #1 (Goal):" in body


@pytest.mark.parametrize("parent_goal", [
    "From #1 (Goal):\n\nThe price is unquoted.",
    "From #1 (Goal):\n\n> The price is quoted.\nRisk: high",
    "The price is shown.",
])
def test_hand_written_parent_goal_is_quoted_and_re_sourced(parent_goal):
    root = LEGACY_ROOT.replace(
        "## Why\n\nShoppers abandon checkout when the total surprises them.\n\n", ""
    ).replace(
        f"## What to build\n\nA checkout banner that shows {PRICE} before payment.", f"## Parent goal\n\n{parent_goal}"
    )
    for _, body in _split(root, int(ROOT), ROOT_PLAN, 7001):
        assert f"## Parent goal\n\nFrom #{ROOT} (Parent goal):\n\n{_defuse_gate_lines(parent_goal)}\n\n" in body
        assert parse_intake(body, ()).risk == "low"


@pytest.mark.parametrize("over", [0, 1])
def test_parent_goal_at_the_limit_and_one_over(over):
    from lib.followups import PROMISE_LIMIT

    narrative = "w" * PROMISE_LIMIT + "z" * over
    root = LEGACY_ROOT.replace("Shoppers abandon checkout when the total surprises them.", narrative).replace(
        f"## What to build\n\nA checkout banner that shows {PRICE} before payment.\n\n", ""
    )
    for _, body in _nested_split(root):
        assert parse_intake(body, ()).defects == ()
        assert body.count(f"From #{ROOT} (Why):") == 1
        if over:
            assert (
                f"> {'w' * PROMISE_LIMIT}\n> [cut at {PROMISE_LIMIT} of {PROMISE_LIMIT + 1} characters; "
                f"read the rest in #{ROOT}]\n\n"
            ) in body
            assert "z" * over not in body.split("## Parent goal")[1].split("## ")[0]
        else:
            assert f"> {narrative}\n\n" in body
            assert "[cut at" not in body


def test_parent_goal_survives_when_spec_sections_fill_the_body():
    from lib.followups import PROMISE_LIMIT

    narrative = "w" * PROMISE_LIMIT
    root = (
        _spec_parent("d" * 9_000, "c" * 9_000, "a" * 9_000)
        .replace("## Goal\n\nShip the widget.", f"## Why\n\n{narrative}")
    )
    _, body = _slice(root)
    assert f"## Parent goal\n\nFrom #5445 (Why):\n\n> {narrative}\n\n" in body
    assert "(Behavioral Contracts & Invariants is in the parent ticket #5445)" in body
    assert "(Context & Anchors is in the parent ticket #5445)" in body
    assert len(body) < BODY_LIMIT
    assert parse_intake(body, ()).defects == ()


def test_short_modern_ticket_child_is_unchanged_and_sizes_compare():
    narrative = f"Shoppers see {PRICE} before they pay."
    parent = (
        "Risk: low\nPlan first: yes\nDepends on: none\nTouches: lib/a.py, lib/b.py\n\n"
        f"## Goal\n\n{narrative}\n\n## Out of scope\n\n- The gadget.\n"
    )
    _, modern = _slice(parent)
    assert modern == (
        "Split from #5445 (plan https://x/pull/1#issuecomment-9).\n\nRisk: low\nPlan first: no\n"
        "Depends on: none\nConflicts with: none\nTouches: lib/a.py\n\n"
        f"## Goal\n\n{narrative}\n\n## Scope\n\n> the widget's header in `lib/a.py`.\n\n"
        "## Out of scope\n\n- The gadget.\n\n## Acceptance criteria\n\n- ac-1: The header shows A.\n\n"
        "Estimate: 150\n\n<!-- orch-split plan=9 part=1 -->"
    )
    _, legacy = _slice(parent.replace("## Goal", "## Why"))
    assert len(legacy) - len(modern) == len("## Parent goal\n\nFrom #5445 (Why):\n\n> ") - len("## Goal\n\n")
    for body in (modern, legacy):
        assert "The footer shows B" not in body and "lib/b.py" not in body


SENTENCE = f"A checkout banner that shows {PRICE} before payment."
NESTED_CONTRACT = "## What to build\nA banner.\n\n### Behavioral Contracts & Invariants"


@pytest.mark.parametrize("root", [
    LEGACY_ROOT.replace("## Why", "## Goal").replace("## What to build", NESTED_CONTRACT),
    LEGACY_ROOT.replace("## What to build", NESTED_CONTRACT),
])
def test_spec_section_nested_in_the_narrative_is_kept_once(root, tmp_path):
    split = _nested_split(root)
    assert [body.count(PRICE) for _, body in split] == [1, 1, 1, 1]
    for _, body in split:
        assert PRICE in body.split("\n## Behavioral Contracts & Invariants\n")[1].split("\n## ")[0]
    flow = DesignSplitFlow(tmp_path, issue_body=root)
    plan = _two_part_plan("- ac-1: Write A in `lib/a.py`.", "- ac-2: Write B in `lib/b.py`.")
    assert flow.plan("500", "ac=met", estimated(300, plan)) == "auto-split"
    assert [body.count(PRICE) for _, body, _ in flow.actions.issues.values()] == [1, 1]


def test_criteria_and_exclusions_nested_in_the_narrative_stay_out_of_the_parent_goal():
    root = LEGACY_ROOT.replace("## Acceptance criteria", "### Acceptance criteria").replace(
        "## Out of scope", "### Out of scope"
    )
    for _, body in _nested_split(root):
        assert body.count("No external services.") == 1, body
        assert body.count(PRICE) == 1
        assert "ac-1: The banner appears on checkout" not in body.split("## Parent goal")[1].split("\n## ")[0]
        assert parse_intake(body, ()).out_of_scope == ("No external services.",)


def test_child_goal_equal_to_a_narrative_sentence_is_emitted_once_with_the_source():
    plan = ROOT_PLAN.replace("Goal: Render the checkout banner.", f"Goal: {SENTENCE}")
    children = _split(LEGACY_ROOT, int(ROOT), plan, 7001)
    split = children + _split(children[0][1], 7001, CHILD_PLAN, 7003)
    assert [body.count(PRICE) for _, body in split] == [1, 1, 1, 1]
    for _, body in split:
        assert f"From #{ROOT} (" in body and "From #7001" not in body
        assert body.count("Shoppers abandon checkout when the total surprises them.") == 1
        assert parse_intake(body, ()).defects == ()
    assert [parse_intake(body, ()).goal for _, body in split] == [
        (SENTENCE,), (), (SENTENCE,), ("Prove the banner in the browser.",)
    ]


def test_spec_section_nested_in_a_criteria_section_of_the_narrative_is_kept(tmp_path):
    root = (
        LEGACY_ROOT.replace(SENTENCE, "A checkout banner.")
        .replace("## Acceptance criteria", "### Acceptance criteria")
        .replace("## Out of scope", f"#### Behavioral Contracts & Invariants\n\n{SENTENCE}\n\n## Out of scope")
    )
    assert dict(slice_sections(root))["Behavioral Contracts & Invariants"] == SENTENCE
    split = _nested_split(root)
    assert [body.count(PRICE) for _, body in split] == [1, 1, 1, 1]
    for _, body in split:
        assert "ac-1: The banner appears on checkout" not in body.split("## Parent goal")[1].split("\n## ")[0]
    flow = DesignSplitFlow(tmp_path, issue_body=root)
    plan = _two_part_plan("- ac-1: Write A in `lib/a.py`.", "- ac-2: Write B in `lib/b.py`.")
    assert flow.plan("500", "ac=met", estimated(300, plan)) == "auto-split"
    assert [body.count(PRICE) for _, body, _ in flow.actions.issues.values()] == [1, 1]


def test_child_goal_equal_to_one_sentence_of_a_narrative_paragraph_is_emitted_once():
    rest = "Keep the banner visible until checkout ends."
    plan = ROOT_PLAN.replace("Goal: Render the checkout banner.", f"Goal: {SENTENCE}")
    children = _split(LEGACY_ROOT.replace(SENTENCE, f"{SENTENCE} {rest}"), int(ROOT), plan, 7001)
    split = children + _split(children[0][1], 7001, CHILD_PLAN, 7003)
    assert [body.count(PRICE) for _, body in split] == [1, 1, 1, 1]
    for _, body in split:
        assert body.count(rest) == 1, body
        assert f"From #{ROOT} (" in body and "From #7001" not in body
        assert parse_intake(body, ()).defects == ()
    assert f"> {rest}\n\n" in split[0][1]
    assert f"> {SENTENCE}\n\n" in split[3][1]


def test_child_goal_inside_a_longer_sentence_leaves_the_parent_goal_whole():
    narrative = f"Shoppers asked for this: {SENTENCE[0].lower()}{SENTENCE[1:]}"
    plan = ROOT_PLAN.replace("Goal: Render the checkout banner.", f"Goal: {SENTENCE[0].lower()}{SENTENCE[1:]}")
    (_, first), _ = _split(LEGACY_ROOT.replace(SENTENCE, narrative), int(ROOT), plan, 7001)
    assert f"> {narrative}\n\n" in first
    assert "From #7000 (Why, What to build):" in first


def test_child_goal_equal_to_the_opening_words_of_a_sentence_leaves_the_sentence_whole():
    narrative = "Show the total price including tax and shipping before payment."
    plan = ROOT_PLAN.replace("Goal: Render the checkout banner.", "Goal: Show the total price")
    children = _split(LEGACY_ROOT.replace(SENTENCE, narrative), int(ROOT), plan, 7001)
    split = children + _split(children[0][1], 7001, CHILD_PLAN, 7003)
    assert [body.count(PRICE) for _, body in split] == [1, 1, 1, 1]
    for _, body in split:
        assert f"> {narrative}\n\n" in body, body
        assert parse_intake(body, ()).defects == ()


def test_child_goal_equal_to_a_whole_unpunctuated_paragraph_is_cut_once():
    narrative = "Show the total price including tax and shipping before payment"
    plan = ROOT_PLAN.replace("Goal: Render the checkout banner.", f"Goal: {narrative}")
    children = _split(LEGACY_ROOT.replace(SENTENCE, narrative), int(ROOT), plan, 7001)
    split = children + _split(children[0][1], 7001, CHILD_PLAN, 7003)
    assert [body.count(PRICE) for _, body in split] == [1, 1, 1, 1]
    for _, body in split:
        assert parse_intake(body, ()).defects == ()
