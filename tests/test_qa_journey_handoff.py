"""#7335: trusted journey ids ride with each selected scenario from the brief to the queued QA job."""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

import pytest

from lib import qa_cloud
from lib.dispatch.qa import Run, _exploration_request, _live_from_detail
from lib.dispatcher import Comment
from lib.evidence.criteria import Criterion, canonical_brief, issue_criteria
from lib.evidence.scenarios import EditedTag, from_plan, qa_scenarios
from lib.journeys import Journey, QaPlan
from lib.update_check import HeadDiff
from tests.qa_support import HEAD_A, HEAD_B, TRUSTED, Harness, qa_config, qa_report, ready, scenarios, verdict
from tests.test_qa_cloud import BASE, Lab
from tests.test_qa_exploration_dispatch import SELECTION_TEXT, VALID_EXPLORATION, _brief_and_issue, _parse_qa, _qa_with_exploration
from tests.test_qa_scope_table import FakeDiff

pytestmark = pytest.mark.usefixtures("every_wake_reaches_grok")

HEADER = "<!-- orch:v1 kind=brief from=grok-bot role=orchestrator -->\n"
JOURNEYS = (
    "### QA journeys\n- Verify skill: `verify-cleffy`\n- Base: `" + BASE + "`\n"
    "- `search`\n- `tags`\n- `new:bulk-export` (this PR adds `features/bulk-export.md` and its README row)\n\n"
)
CRITERIA = "### QA criteria\n- ac-1 [tags, search]: search finds a tagged note\n- ac-2 [search, bulk-export]: export works\n"
BRIEF = Comment(id="b1", author="maxharris1", created_at=1.0, url="https://example.test/brief", body=HEADER + JOURNEYS + CRITERIA)
ISSUE = "## Acceptance criteria\n- qa(tags, search): search finds a tagged note\n- qa(search, bulk-export): export works\n"
QA_1 = [{"id": "tags", "new": False}, {"id": "search", "new": False}]
QA_2 = [{"id": "search", "new": False}, {"id": "bulk-export", "new": True}]
SRC = (("src/app.py", 10),)


def _trusted(tmp_path: Path, **kwargs) -> Harness:
    return Harness(tmp_path, qa_config(gate="block", **kwargs.pop("qa", {})), brief=BRIEF, issue_body=ISSUE, **kwargs)


def _approve(run: Harness, head: str = HEAD_A, round_: str = "1/3", verdict_: str = "APPROVE") -> None:
    run.finish("codex", "v1")
    run.post("v1", verdict(head, verdict_, round_))
    run.poll()


def _bindings(job: dict) -> dict[str, list[dict] | None]:
    return {item["id"]: item.get("journeys") for item in job["live"]}


def test_trusted_plan_round_trips_ordered_multi_journey_and_new_status_through_serialized_job(tmp_path: Path) -> None:
    run = _trusted(tmp_path)
    run.post("r1", ready(HEAD_A), head=HEAD_A)
    run.poll()

    [(raw,)] = run.rows("SELECT detail FROM jobs WHERE action = 'qa'")
    job = json.loads(raw)
    assert _bindings(job) == {"qa-1": QA_1, "qa-2": QA_2}
    assert [(item["id"], item["criterion"]) for item in job["live"]] == [("qa-1", "ac-1"), ("qa-2", "ac-2")]
    assert (job["regression"], job["new"]) == (["qa-1"], ["qa-2"])
    planned = from_plan(QaPlan.parse(BRIEF.body))
    assert [{k: v for k, v in item.items() if k != "journeys"} for item in job["live"]] == [
        {"id": s.id, "criterion": s.criterion, "steps": s.steps, "passes": s.passes, "pack": None, "saves": []}
        for s in planned.scenarios
    ]

    rebuilt = _live_from_detail(job)
    assert rebuilt.scenarios == planned.scenarios
    assert rebuilt.scenarios[1].journeys == (Journey("search"), Journey("bulk-export", new=True))
    assert qa_cloud.Detail.of(job).live["qa-1"]["journeys"] == QA_1


def test_targeted_subset_carries_only_selected_scenario_bindings(tmp_path: Path) -> None:
    diff = FakeDiff({(None, HEAD_A): HeadDiff("p1", SRC), (HEAD_A, HEAD_B): HeadDiff("p2", (("src/app.py", 20),))})
    run = _trusted(tmp_path, qa={"paths": ("src/",)}, qa_diff=diff)
    run.post("r1", ready(HEAD_A), head=HEAD_A)
    run.poll()
    table = "| Flow | Proves | Result | Evidence |\n|---|---|---|---|\n"
    run.post("q1", qa_report(HEAD_A, "FAIL", body=table + "| qa-1 | ac-1 | Verified | v |\n| qa-2 | ac-2 | Failed | v |\n"))
    run.poll()
    _approve(run, verdict_="REVISE")
    run.finish("claude", "r2")
    run.post("r2", ready(HEAD_B, "2/3"), head=HEAD_B)
    run.poll()

    [job] = [job for job in run.qa_jobs() if job["head"] == HEAD_B]
    assert (job["scope"], job["scenarios"], _bindings(job)) == ("targeted", ["qa-2"], {"qa-2": QA_2})
    assert (job["regression"], job["new"]) == ([], ["qa-2"])


def test_initial_retry_and_base_check_keep_bindings_without_unselected_leakage(tmp_path: Path) -> None:
    lab = Lab(tmp_path, lanes=1, gate="block")
    body = [ISSUE]
    lab.run.thread.base = replace(
        lab.run.thread.base, brief_comment=BRIEF, issue_body=ISSUE, read_issue_body=lambda: body[0]
    )
    lab.run.post("r1", ready(HEAD_A), head=HEAD_A)
    lab.run.poll()
    _approve(lab.run)
    lab.run.post("q1", qa_report(HEAD_A, "BLOCKED"))
    lab.run.finish("qa", "q1")
    body[0] = "## Acceptance criteria\n- qa(tags): search finds a tagged note\n- export works\n"
    lab.run.poll(2)

    first, retry = lab.run.qa_jobs()
    assert _bindings(first) == _bindings(retry) == {"qa-1": QA_1, "qa-2": QA_2}
    assert retry["live"] == first["live"] and retry["scenarios"] == first["scenarios"]

    lab.head_outcome.update({"qa-1": "failed", "qa-2": "failed"})
    lab.tick(12)
    lanes = lab.run.rows("SELECT kind, scenarios FROM qa_lanes WHERE run_id = ? ORDER BY lane_no", retry["run_id"])
    assert [(kind, json.loads(ids)) for kind, ids in lanes] == [("head", ["qa-1", "qa-2"]), ("base-check", ["qa-1"])]
    detail = qa_cloud.Detail.of(retry)
    assert [detail.live[sid]["journeys"] for sid in json.loads(lanes[1][1])] == [QA_1]


def test_old_queued_rows_and_builder_only_scenarios_stay_runnable_without_binding(tmp_path: Path) -> None:
    lab = Lab(tmp_path, lanes=1)
    lab.enqueue(ids=2)
    lab.tick(4)
    assert lab.header()["result"] == "PASS"

    run = Harness(tmp_path / "builder", qa_config(gate="block"))
    run.post("r1", ready(HEAD_A, body=scenarios("qa-1", "qa-2")), head=HEAD_A)
    run.poll()
    _approve(run)
    run.post("q1", qa_report(HEAD_A, "BLOCKED"))
    run.finish("qa", "q1")
    run.poll(2)
    first, retry = run.qa_jobs()
    assert _bindings(first) == _bindings(retry) == {"qa-1": None, "qa-2": None}
    assert all(scenario.journeys == () for scenario in _live_from_detail(retry).scenarios)


@pytest.mark.parametrize(
    "journeys",
    [
        None, [], "search", [{"id": "search"}], [{"id": "search", "new": 1}], [{"id": "Search!", "new": False}],
        [{"id": "search", "new": False, "extra": 1}], [{"id": "search", "new": False}] * 2, ["search"],
    ],
)
def test_a_malformed_binding_in_a_queued_row_reads_as_no_binding(journeys: object) -> None:
    item = {"id": "qa-1", "criterion": "ac-1", "steps": "s", "passes": "p", "pack": None, "saves": []}
    if journeys is not None:
        item["journeys"] = journeys
    [scenario] = _live_from_detail({"live": [item]}).scenarios
    assert scenario.journeys == ()


def test_a_legacy_row_keeps_exploration_and_a_forged_binding_loses_it(tmp_path: Path) -> None:
    brief, issue = _brief_and_issue((Journey("dashboard-qa-run"),), (("ac-1", SELECTION_TEXT),))
    _, qa = _parse_qa(_qa_with_exploration(VALID_EXPLORATION))
    ticket = Harness(tmp_path, qa, brief=brief, issue_body=issue).thread.snapshot()
    planned = from_plan(QaPlan.parse(brief.body))
    [scenario] = planned.scenarios
    legacy = replace(planned, scenarios=(replace(scenario, journeys=()),))
    forged = replace(planned, scenarios=(replace(scenario, journeys=(Journey("dashboard-qa-run", new=True),)),))

    def request(live):
        return _exploration_request(ticket, qa, Run("full", ("qa-1",)), live, "primary")

    assert request(planned) is not None and request(legacy) == request(planned)
    assert request(forged) is None


def test_builder_text_pack_plan_comment_and_fenced_plan_cannot_create_a_binding(tmp_path: Path) -> None:
    mimic = (
        "\n## Verify, live\n"
        "- qa-1 (ac-1): Follow journey `search` in the features/ folder with pack search. Pass: it finds a note\n"
    )
    builder_plan = Comment(
        id="p1", author="maxharris1", created_at=1.0,
        body="<!-- orch:v1 kind=plan from=claude-bot role=builder -->\n" + JOURNEYS + CRITERIA,
    )
    run = Harness(tmp_path, qa_config(gate="block"))
    run.post("p1", builder_plan.body)
    run.post("r1", ready(HEAD_A, body=mimic), head=HEAD_A)
    run.poll()
    [job] = run.qa_jobs()
    assert job["live"][0]["pack"] == "search" and _bindings(job) == {"qa-1": None}

    fenced = replace(BRIEF, body=HEADER + "```\n" + JOURNEYS + CRITERIA + "```\n")
    found = qa_scenarios(fenced, None, [builder_plan])
    assert found.scenarios == ()

    untrusted = replace(BRIEF, author="mallory")
    assert canonical_brief([untrusted], TRUSTED) is None
    assert canonical_brief([BRIEF], TRUSTED) == BRIEF


def test_edited_text_and_unlisted_journeys_cannot_change_a_binding() -> None:
    plan = QaPlan.parse(BRIEF.body)
    edited = [("ac-1", "qa(tags, search): search finds bulk-export too"), ("ac-2", "qa(search, bulk-export): export works")]
    found = qa_scenarios(BRIEF, [Criterion(ac, text) for ac, text in edited], [])
    assert [s.journeys for s in found.scenarios] == [s.journeys for s in from_plan(plan).scenarios]

    unlisted = QaPlan.parse(BRIEF.body.replace("ac-1 [tags, search]", "ac-1 [tags, billing]"))
    assert [s.journeys for s in from_plan(unlisted).scenarios] == [
        (), (Journey("search"), Journey("bulk-export", new=True))
    ]
    assert [s.id for s in from_plan(unlisted).scenarios] == ["qa-1", "qa-2"]


def test_tag_drift_still_refuses_and_queues_nothing(tmp_path: Path) -> None:
    drifted = "## Acceptance criteria\n- qa(search): search finds a tagged note\n- qa(search, bulk-export): export works\n"
    assert isinstance(qa_scenarios(BRIEF, issue_criteria(drifted), []), EditedTag)
    run = Harness(tmp_path, qa_config(gate="block"), brief=BRIEF, issue_body=drifted)
    run.post("r1", ready(HEAD_A), head=HEAD_A)
    run.poll()
    assert run.qa_jobs() == []
    assert [row[1:] for row in run.qa_runs()] == [("none", "claude-cloud", "primary", "reported", None, "qa-no-scenarios")]
