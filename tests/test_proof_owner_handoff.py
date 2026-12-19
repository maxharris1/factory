from __future__ import annotations

import json
from pathlib import Path

import pytest

from lib.dispatch.detail import _ticket_criteria
from lib.evidence.criteria import numbered
from lib.evidence.scenarios import from_plan
from lib.factory_md import parse_factory_context
from lib.feeder.template import parse_intake
from lib.intent_snapshot import freeze
from lib.journeys import Journey, QaCheck, QaPlan, qa_plan
from lib.split_coverage import claims_from_child
from lib.ticket_check import preview_ticket
from tests.test_dispatch_split import QaPathSplitFlow, _child_feeder_brief, _no_tracker_writes
from tests.test_feed_ticket_skill import SKILL_MD, _markdown_blocks
from tests.test_feeder import BASE_SHA
from tests.test_plan_size import estimated

ROOT = Path(__file__).resolve().parents[1]
MIXED = _markdown_blocks(SKILL_MD.read_text(encoding="utf-8"))[1]
JOURNEY = "dashboard-qa-lane"
SCROLL, SIZE, BROWSER, NO_FRAMES = parse_intake(MIXED, ()).criteria
CSS = "lib/dashboard_static/css/qa_lane.css"
BROWSER_TEST = "tests/test_dashboard_qa_lane_phone.py"
UI_PATHS = f"{CSS}, {BROWSER_TEST}"
DATA_PATHS = "lib/qa_run_detail.py, tests/test_qa_run_detail.py"
DEAD_LINK = "review: For a pruned run, the lane replay omits the archive link. (req: archive-link, proof: page-test)"
STORAGE = "review: The storage layer deletes the archive row for a pruned run. (req: prune-storage, proof: unit)"
STATIC_HTML = "review: The rendered HTML for a pruned run omits the archive link. (req: no-link-html, proof: html-test)"


def _untag(criterion: str) -> str:
    return criterion.removeprefix(f"qa({JOURNEY}): ")


def _split(*parts: tuple[str, tuple[str, ...]]) -> str:
    sections, first = [], 1
    for touches, criteria in parts:
        lines = "".join(f"- ac-{n}: {text}\n" for n, text in enumerate(criteria, first))
        sections.append(f"### Part {len(sections) + 1}\n{lines}Touches: {touches}\nDepends on: none\nEstimate: 150\n")
        first += len(criteria)
    return "## Proposed split\n\n" + "\n".join(sections)


def _flow(tmp_path: Path, parent: str) -> QaPathSplitFlow:
    checks = ((c.id, c.text) for c in numbered(parent))
    plan = qa_plan("verify-factory", BASE_SHA, parse_intake(parent, ()).journeys, checks)
    return QaPathSplitFlow(tmp_path, issue_body=parent, qa_plan_obj=plan)


def _preview(body: str):
    context, findings = parse_factory_context((ROOT / "factory.md").read_text(encoding="utf-8"))
    assert context is not None, findings
    return preview_ticket(body, repo="maxharris1/factory", factory=context.config, feature_ids={JOURNEY})


def test_split_children_keep_each_visible_claim_live_and_the_nonvisual_claim_reviewable(tmp_path: Path) -> None:
    assert not _preview(MIXED).warnings
    flow = _flow(tmp_path, MIXED)

    plan = _split((UI_PATHS, (SCROLL, SIZE, BROWSER)), (DATA_PATHS, (NO_FRAMES,)))
    assert flow.plan("500", "ac=met", estimated(300, plan)) == "auto-split"
    (ui_number, (ui_title, ui_body, _)), (data_number, (data_title, data_body, _)) = flow.actions.issues.items()

    ui = parse_intake(ui_body, ())
    assert [j.id for j in ui.journeys] == [JOURNEY]
    child_plan = qa_plan("verify-factory", BASE_SHA, ui.journeys, ((c.id, c.text) for c in numbered(ui_body)))
    ui_brief = _child_feeder_brief(flow.factory, ui_number, ui_title, ui_body, qa=child_plan)
    rendered = QaPlan.parse(ui_brief)
    assert rendered == child_plan
    assert [check.journeys for check in rendered.checks] == [(JOURNEY,), (JOURNEY,)]
    scroll, size = from_plan(rendered).scenarios
    assert [scroll.passes, size.passes] == [_untag(SCROLL), _untag(SIZE)]
    for passes, action, measure, proof in (
        (scroll.passes, "Scroll the narration", "visible and stationary", "Save before/after screenshots"),
        (size.passes, "both key-step controls", "at least 44 CSS px", "Record both heights"),
    ):
        assert "At 390x844" in passes and "ticket #7" in passes and "lane 1 replay" in passes
        assert action in passes and measure in passes and proof in passes
    assert BROWSER in ui_brief and BROWSER.removeprefix("review: ") not in "".join(c.text for c in rendered.checks)
    ui_claims = [(c.label, c.outcome_id, c.proof_ids) for c in claims_from_child("ui", ui_body)]
    assert ui_claims == [
        ("ac-1", "phone-scroll", ("live-scroll",)),
        ("ac-2", "tap-size", ("live-size",)),
        ("ac-3", "tap-size", ("browser-size",)),
    ]

    data = _preview(data_body)
    assert not data.journeys and not data.warnings and not data.defects
    assert [(c.owner, c.qa_gate_status) for c in data.criteria] == [("review", "not-applicable")]
    assert [(c.outcome_id, c.proof_ids) for c in claims_from_child("data", data_body)] == [
        ("no-frames", ("unit-no-frames",))
    ]
    data_brief = _child_feeder_brief(flow.factory, data_number, data_title, data_body)
    assert NO_FRAMES in data_brief and "### QA criteria" not in data_brief


@pytest.mark.parametrize("swapped", [False, True], ids=["reordered", "swapped-ids"])
def test_qa_split_owner_annotations_follow_reordered_criteria_and_two_journeys(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], swapped: bool
) -> None:
    resume = "Resume at step 3. Keep the receipt visible. (req: resume, proof: phone)"
    export = "Download the receipt. Check the total. (req: export, proof: pdf)"
    review = "review: Persist the total. (req: store, proof: unit)"
    parent = (
        "Risk: high\nPlan first: yes\nDepends on: none\nFeatures: resume, export\n"
        f"Touches: {UI_PATHS}, {DATA_PATHS}\n\n## Acceptance criteria\n"
        f"- qa(resume): {resume}\n- qa(export): {export}\n- {review}\n"
    )
    flow = _flow(tmp_path, parent)
    resume_req, export_req, store_req = freeze(_ticket_criteria(flow.snapshot(), full=True)).requirements
    resume_id, export_id = resume_req.id, export_req.id
    if swapped:
        resume_id, export_id = export_id, resume_id
    store = f"{review} [id: {store_req.id}, owner: review]"
    plan = _split(
        (UI_PATHS, (f"qa(export): {export} [id: {export_id}, owner: qa]", store)),
        (DATA_PATHS, (f"qa(resume): {resume} [id: {resume_id}, owner: qa]",)),
    )
    outcome = flow.plan("500", "ac=met", estimated(300, plan))
    if swapped:
        assert outcome == "waiting-max-size"
        assert "qa-unowned: ac-1 [resume]" in capsys.readouterr().err
        assert flow.actions.issues == {}
        return

    assert outcome == "auto-split"
    assert list(flow.actions.issues) == [300, 301]
    for number, journey, text, requirement in ((300, "export", export, export_req), (301, "resume", resume, resume_req)):
        title, body, _ = flow.actions.issues[number]
        child = parse_intake(body, ())
        assert child.journeys == (Journey(journey),)
        emitted = qa_plan("verify-factory", BASE_SHA, child.journeys, ((c.id, c.text) for c in numbered(body)))
        rendered = QaPlan.parse(_child_feeder_brief(flow.factory, number, title, body, qa=emitted))
        assert rendered == emitted
        expected = f"{text} [id: {requirement.id}, owner: qa]"
        assert rendered.checks == (QaCheck("ac-1", (journey,), expected),)
        [scenario] = from_plan(rendered).scenarios
        assert scenario.passes == expected

    _, exported, _ = flow.actions.issues[300]
    _, resumed, _ = flow.actions.issues[301]
    assert f"- ac-2: {store}" in exported.splitlines()
    assert [(c.outcome_id, c.proof_ids) for c in claims_from_child("export", exported)] == [
        ("export", ("pdf",)), ("store", ("unit",))
    ]
    assert [(c.outcome_id, c.proof_ids) for c in claims_from_child("resume", resumed)] == [("resume", ("phone",))]


def test_preview_names_the_one_visible_requirement_dropped_from_the_qa_map() -> None:
    omitted = MIXED.replace(SIZE, _untag(SIZE))
    preview = _preview(omitted)

    assert [(c.id, c.owner, c.qa_gate_status) for c in preview.criteria] == [
        ("ac-1", "qa", "covered"),
        ("ac-2", "review", "uncovered"),
        ("ac-3", "review", "uncovered"),
        ("ac-4", "review", "not-applicable"),
    ]
    warning, supporting = preview.warnings
    assert (warning.code, warning.value) == ("qa-gate-uncovered", "ac-2")
    assert (supporting.code, supporting.value) == ("qa-gate-uncovered", "ac-3")
    assert all("tap-size" in w.message for w in preview.warnings)
    assert '("measure at least 44 CSS px")' in warning.message
    assert f"tag it `qa({JOURNEY}):`" in warning.message


def test_a_split_that_drops_one_visible_check_is_refused_by_name(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    flow = _flow(tmp_path, MIXED)

    plan = _split((UI_PATHS, (SCROLL, _untag(SIZE), BROWSER)), (DATA_PATHS, (NO_FRAMES,)))
    assert flow.plan("500", "ac=met", estimated(300, plan)) == "waiting-max-size"
    assert flow.actions.issues == {}
    assert f"qa-unowned: ac-2 [{JOURNEY}]: {_untag(SIZE)}" in capsys.readouterr().err


def test_a_brief_only_correction_keeps_the_code_defect_owned(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    corrected = MIXED.replace(SIZE, f"review: {_untag(SIZE)}")
    preview = _preview(corrected)
    assert [(w.code, w.value) for w in preview.warnings] == [
        ("qa-gate-uncovered", "ac-2"),
        ("qa-gate-uncovered", "ac-3"),
    ]
    assert [(c.id, c.owner) for c in preview.criteria if c.text == NO_FRAMES] == [("ac-4", "review")]

    flow = _flow(tmp_path, corrected)
    plan = _split((CSS, (SCROLL,)), (BROWSER_TEST, (f"review: {_untag(SIZE)}", BROWSER)))
    assert flow.plan("500", "ac=met", estimated(300, plan)) == "queued-plan-gap"
    _no_tracker_writes(flow)
    assert "auto-split rejected: requirement-lost: no-frames (missing)" in capsys.readouterr().err


def test_mixed_brief_handoff_flags_only_the_untested_visible_recovery_state(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from lib.commands.config import _check_ticket

    body = MIXED.replace(f"- {NO_FRAMES}\n", f"- {NO_FRAMES}\n- {STORAGE}\n- {STATIC_HTML}\n- {DEAD_LINK}\n")
    assert [(w.code, w.value) for w in _preview(body).warnings] == [("qa-gate-uncovered", "ac-7")]

    draft = tmp_path / "draft.md"
    draft.write_text(body, encoding="utf-8")
    args = [
        "--repo", "maxharris1/factory", "--draft", str(draft), "--handoffs", "--json",
        "--factory", str(ROOT / "factory.md"), "--features-dir", str(ROOT / "skills/factory/verify-factory/features"),
    ]
    assert _check_ticket(args) == 0
    payload = json.loads(capsys.readouterr().out)
    [warning] = payload["warnings"]
    assert (warning["code"], warning["value"]) == ("qa-gate-uncovered", "ac-7")
    assert "pruned state" in warning["message"] and "archive-link" in warning["message"]
    assert payload["proof_assignments"]["uncovered"] == ["ac-7"]
    handoffs = payload["handoffs"]
    assert handoffs["review_owners"][3:] == [
        {"id": f"ac-{n}", "kind": "review", "journeys": []} for n in range(4, 8)
    ]
    assert DEAD_LINK in handoffs["brief"] and STATIC_HTML in handoffs["brief"]
    assert [s["criterion"] for s in handoffs["lane_pass_tests"]] == ["ac-1", "ac-2"]
