import ast
import hashlib
import importlib
import json
import pkgutil
import re
import sqlite3
import subprocess
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

import lib.dispatch
from lib.brief import render_brief
import lib.dispatch.plan as dispatch_plan
import lib.dispatcher
from lib.dispatcher import Dispatcher
from lib.dispatch.detail import _ticket_criteria
from lib.dispatch.qa import _design_refs as qa_design_refs
from lib.dispatch.types import Comment, RetryableStateError, TrackedTicket
from lib.evidence.criteria import numbered
from lib.evidence.scenarios import from_plan
from lib.factory_md import FactoryConfig, FactoryContext
from lib.feeder.template import IntakeIssue, _brief as render_feeder_brief, parse_brief_design_refs, parse_intake
from lib.feeder_gates import github_ref, parse_gate_lines
from lib.followups import has_marker, missing_qa_parts, split_issue, split_link_marker, split_marker, split_parts
from lib.github_actions import GhResult, GitHubReviewActions
from lib.intent_snapshot import freeze
from lib.journeys import Journey, QaCheck, QaPlan, qa_plan
from lib.orch_yml import Intake, Project
from lib.proof import Required, required
from lib.split_coverage import Claim, claims_from_child
from tests.qa_support import HEAD_A, Harness, qa_config, ready
from tests.test_approver_credential import MAX
from tests.test_brief import FACTORY_ROOT
from tests.test_plan_size import SPLIT_BODY, FlakyCreates, SplitFlow, estimated, plan_header, size_wakes
from tests.test_qa_cloud import NEW_JOURNEY_ISSUE
from tests.test_wait import _exec_calls

ROOT = Path(__file__).resolve().parents[1]
FACADE = ROOT / "lib" / "dispatcher.py"
DISPATCH_FILES = sorted((ROOT / "lib" / "dispatch").glob("*.py"))

REPO_USED_NAMES = (
    "AlreadyMergedShip", "BASE_UPDATE_GRACE_SECONDS", "CIResult", "Comment",
    "Dispatcher", "Hook", "LINEAR_HANDOFF_QUERY", "LINEAR_STATE_PHASES", "LabelEvent",
    "OFF_LOOP_VERIFY_READS", "POLL_ERROR_LIMIT", "POLL_SECONDS", "PollLoop",
    "RetryableShipError", "RetryableStateError", "ReviewActions", "ReviewShipper",
    "ShipError", "ShipRequest", "TicketRef", "TrackedTicket", "_comment_order",
    "_holds", "_scope", "_spread", "poll_error_text", "safe_ship_error", "scrub_detail",
    "ship_mode", "trusted_bots",
)

NAMES_BEFORE_SPLIT = (
    "ACTED_VERDICT_OUTCOMES", "AlreadyMergedShip", "Approvals",
    "BASE_UPDATE_GRACE_SECONDS", "CIResult", "CORE_KINDS", "Callable", "Comment",
    "DEAD", "DEFAULT_JOB_TIMEOUT_MINUTES", "DeviceChecks", "Dispatcher",
    "FINISHED_STATES", "FactoryConfig", "Feeder", "GITHUB_STATE_LABEL_PREFIX",
    "GROK_WAKE_REASONS", "GrokDelivery", "GrokDeliveryError", "HARNESSES",
    "HandoffError", "HoldDecision", "Hook", "Job", "JobRequest", "JobStateConfig",
    "LINEAR_HANDOFF_QUERY", "LINEAR_STATE_PHASES", "LabelEvent", "Liveness",
    "MERGED_BEFORE_HANDOFF", "Mapping", "OFF_LOOP_VERIFY_READS", "ORCHESTRATOR",
    "POLL_ERROR_DETAIL_LIMIT", "POLL_ERROR_FRAMES", "POLL_ERROR_LIMIT",
    "POLL_ERROR_STREAK", "POLL_SECONDS", "Path", "PollLoop", "PollSource", "Protocol",
    "QueueError", "RELEASED_UNSTARTED", "RESTORED", "RUN_DIED", "RetryableShipError",
    "RetryableStateError", "ReviewActions", "ReviewShipper", "SETTLE_FAILURES_TO_WAKE",
    "SHIP_ERROR_LIMIT", "SLOTS_TABLE", "SOURCES_TABLE", "SQLiteJobQueue", "STALE",
    "STOPPED_POLL_SECONDS", "STOPPED_STATES", "STUCK_WAKE_FAILURE_LIMIT", "Sequence",
    "ShipError", "ShipRequest", "TITLE_LIMIT", "TicketRef", "TrackedTicket",
    "UPDATE_FAILURES_TO_STOP", "UPDATE_READY_GRACE_SECONDS", "UpdateClass",
    "UpdateClassifier", "WATCHED_STATES", "WORKER_KINDS", "_ABANDONED_JOB_DETAIL",
    "_ANSWERS", "_CREDENTIAL_WORD", "_FENCE_OPEN", "_HANDOFF_UNREAD", "_LIST_MARKER",
    "_NOT_FINISHED", "_NO_QUESTIONS", "_PLAIN_MESSAGE", "_PLAIN_REDACTED",
    "_POLL_ERROR_CAUSE", "_POLL_ERROR_CONTEXT", "_QUESTIONS_HEADING", "_REDACTED_MARKS",
    "_REJECTED_OUTCOMES", "_SECRET_ASSIGNMENT", "_SECRET_HOST_PATH", "_SECRET_NAME",
    "_SECRET_TOKEN", "_SECRET_URL", "_UNVERIFIED_HANDOFF", "_acted_verdict",
    "_add_missing_columns", "_after_poll", "_cap", "_collapse_fences", "_comment_link",
    "_comment_order", "_detail_project_bot", "_detail_round_number",
    "_grok_logical_key", "_has_questions", "_holds", "_is_full_sha", "_is_patch_id",
    "_job", "_matching_head", "_named", "_normalize_trusted_logins", "_plain_prefix",
    "_question_item", "_queue_state", "_redact", "_redact_spans", "_redrive_eligible",
    "_retry_detail", "_round_number", "_scope", "_section_asks", "_ship_state",
    "_spread", "_state_for_action", "_without_body", "annotations", "attention",
    "claimed_too_long", "dataclass", "decide", "derive", "free_slots", "islice", "json",
    "last_run_end", "parse_comment", "poll_error_detail", "poll_error_text", "prefixed",
    "project_rules", "re", "read_placements", "requeue_unstarted", "restored_claim",
    "retire_requeued", "safe_ship_error", "scrub_detail", "ship_mode", "sqlite3", "sys",
    "time", "traceback", "trusted_bots", "unstarted_too_long", "used_slots", "zlib",
)

DISPATCHER_METHODS = (
    "__init__", "_abandon_closed", "_advance_merge_queue", "_advance_merge_queues",
    "_advance_poll_error_streak", "_after_finish", "_answered_by", "_app_may_post",
    "_approval_covers", "_base_update_out",
    "_cancel_answered", "_cancel_answered_jobs", "_check_devices", "_check_job_states",
    "_classify_update", "_clear_poll_error_streak", "_close_abandoned_jobs", "_closed_unfinished",
    "_config_cap", "_connect",
    "_deliver_grok_jobs", "_device_lost",
    "_discover", "_done_from_handoff", "_duplicate_verdict", "_effective_cap",
    "_enqueue_or_flag", "_enqueue_step", "_ensure_all_stuck_wakes",
    "_ensure_stuck_wake", "_ensure_stuck_wake_in_transaction", "_enter_merge_queue",
    "_enter_merged",
    "_fail_abandoned_queued", "_fail_dead", "_fail_died_run", "_feed",
    "_finished_identity", "_flag_attention_once",
    "_flag_ready_after_cap", "_fresh_ticket", "_generation", "_handled_outcome",
    "_handoff_problem",
    "_has_review_job",
    "_is_abandoned", "_is_handled", "_is_stuck",
    "_is_stuck_identity", "_job_builder_harness", "_job_detail", "_job_event_recorded",
    "_latest_review_head", "_latest_review_verdict",
    "_latest_step", "_leave_merge_queue", "_log_abandoned_jobs", "_log_job_event",
    "_mark_handled", "_mark_stuck_and_wake",
    "_merge_queue_head", "_merge_queue_members", "_merge_turn",
    "_no_free_slot", "_note_timeout_held", "_observed",
    "_open_fix_for_head", "_over_cap", "_paused_between", "_posted_handoff",
    "_previewed_head",
    "_process_comments", "_project_wake_detail", "_queue_base_update", "_queue_comment",
    "_queue_patch_review", "_queue_review", "_queue_row", "_queue_update",
    "_record_approval", "_record_ci_result", "_record_factory_reads",
    "_record_job_error", "_record_job_event", "_record_job_event_once",
    "_record_poll_error", "_reenter_after_handoff",
    "_reject_edited", "_release_claimed", "_release_unstarted",
    "_requeue_unanswered_jobs", "_restart_queue_wait", "_restored_failure_waits",
    "_resume_after_cap", "_review_actions", "_review_context", "_review_retry_waits",
    "_run_hooks", "_set_stuck_in_transaction", "_set_workflow_state",
    "_settle_update",
    "_shipped_approval", "_skip_review_retry", "_starts_tracking",
    "_superseded_by_revise", "_t1", "_t2", "_t3", "_t4", "_t5_abandoned", "_t5_answers",
    "_t5_questions", "_t6", "_title_pull", "_tracked_github_ids",
    "_tracked_linear_ids", "_tracked_refs", "_tracker", "_trusted", "_trusted_bots",
    "_trusted_reviewer", "_trusted_session",
    "_unpolled_handoff_refs", "_update_failed",
    "_update_job_before", "_update_unanswered", "_verdict_after",
    "_verdict_behind_question", "_verify_handoffs",
    "_wake_comment_problem", "_wake_done",
    "_write_state_label", "active_job_tickets", "clear_attention", "flag_attention",
    "gate_count", "is_stuck", "poll_once", "process", "reconcile_jobs",
    "record_poll_deferral", "record_poll_error", "record_poll_exception",
    "record_terminal", "unpolled_linear_tickets", "wake_grok_once",
)


def _dispatch_modules():
    return [
        importlib.import_module(f"lib.dispatch.{info.name}")
        for info in pkgutil.iter_modules(lib.dispatch.__path__)
    ]


def test_every_name_the_facade_had_still_resolves() -> None:
    assert set(REPO_USED_NAMES) <= set(NAMES_BEFORE_SPLIT)
    for name in NAMES_BEFORE_SPLIT:
        assert hasattr(lib.dispatcher, name), name


def test_facade_names_are_the_objects_their_dispatch_module_defines() -> None:
    for module in _dispatch_modules():
        for name, value in vars(module).items():
            if getattr(value, "__module__", None) == module.__name__ and name in NAMES_BEFORE_SPLIT:
                assert getattr(lib.dispatcher, name) is value, name


def test_every_dispatcher_method_is_defined_once_and_only_in_a_mixin() -> None:
    owners = {}
    for cls in Dispatcher.__mro__[1:]:
        for name, value in vars(cls).items():
            if callable(value) and cls is not object:
                assert name not in owners, (name, owners.get(name), cls)
                owners[name] = cls
    for name in DISPATCHER_METHODS:
        assert name in owners, name
        assert owners[name].__module__.startswith("lib.dispatch."), name
    assert not [v for v in vars(Dispatcher).values() if callable(v)]


def test_the_facade_only_imports_and_composes() -> None:
    text = FACADE.read_text(encoding="utf-8")
    assert len(text.splitlines()) < 400
    tree = ast.parse(text)
    for node in tree.body:
        if isinstance(node, ast.Expr):
            assert isinstance(node.value, ast.Constant) and isinstance(node.value.value, str)
        elif isinstance(node, ast.ClassDef):
            assert node.name == "Dispatcher"
            assert all(isinstance(item, (ast.Expr, ast.Pass)) for item in node.body)
        else:
            assert isinstance(node, (ast.Import, ast.ImportFrom)), ast.dump(node)


def _runtime_imports(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    type_only = {
        id(inner)
        for node in ast.walk(tree)
        if isinstance(node, ast.If) and ast.unparse(node.test) == "TYPE_CHECKING"
        for inner in ast.walk(node)
    }
    modules: set[str] = set()
    for node in ast.walk(tree):
        if id(node) in type_only:
            continue
        if isinstance(node, ast.Import):
            modules.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module is not None:
            modules.add(node.module)
    return modules


def test_the_moved_code_keeps_the_dispatcher_invariants() -> None:
    forbidden = {"subprocess", "os", "lib.waiter", "lib.job_run", "lib.brief", "lib.placed_run"}
    for path in [FACADE, *DISPATCH_FILES]:
        assert not forbidden & _runtime_imports(path), path
        assert _exec_calls(path) == [], path
        text = path.read_text(encoding="utf-8")
        assert "90 minutes" not in text, path
        assert "job_timeout: 90" not in text, path
    for path in DISPATCH_FILES:
        assert "lib.dispatcher" not in _runtime_imports(path), path


class RecordingActions(FlakyCreates):
    def __init__(self) -> None:
        super().__init__()
        self.called: list[str] = []

    def __getattribute__(self, name: str):
        value = super().__getattribute__(name)
        if callable(value) and not name.startswith("_"):
            super().__getattribute__("called").append(name)
        return value


def test_an_auto_split_leaves_the_parent_issue_open(tmp_path: Path) -> None:
    flow = SplitFlow(tmp_path)
    flow.actions = RecordingActions()
    flow.dispatcher.review_actions = flow.actions

    assert flow.plan("500", "ac=met", estimated(300, SPLIT_BODY)) == "auto-split"

    assert list(flow.actions.issues) == [300, 301]
    assert flow.state()["workflow_state"] == "abandoned"
    called = flow.actions.called
    assert "file_issue" in called
    assert not [name for name in called if "close" in name and name != "close_pull"]
    assert 1117 not in flow.actions.closed
    assert 1117 not in flow.actions.issue_comments
    last_write = max(i for i, name in enumerate(called) if name in ("file_issue", "comment_once"))
    assert called.index("close_pull") > last_write


def test_a_transient_close_failure_stays_at_plan_check_and_the_next_poll_closes_once(tmp_path: Path) -> None:
    flow = SplitFlow(tmp_path)
    flow.actions.close_error = RetryableStateError("transient")

    assert flow.plan("500", "ac=met", estimated(300, SPLIT_BODY)) == "auto-split"

    assert flow.state()["workflow_state"] == "plan-check"
    assert flow.actions.pulls_closed == []
    assert list(flow.actions.issues) == [300, 301]
    assert len(flow.links()) == 1
    assert any(ref.ticket_id == "42" for ref in flow.dispatcher._tracked_refs(flow.now[0]))

    flow.poll()

    assert flow.actions.creates == 2
    assert len(flow.links()) == 1
    assert flow.actions.pulls_closed == ["42"]
    assert flow.state()["workflow_state"] == "abandoned"
    assert flow.transitions("abandoned") == [("plan-check", "plan-auto-split")]


def test_an_auto_split_whose_pr_is_already_closed_still_abandons(tmp_path: Path) -> None:
    flow = SplitFlow(tmp_path)
    flow.actions.pr_closed = True

    assert flow.plan("500", "ac=met", estimated(300, SPLIT_BODY)) == "auto-split"

    assert flow.actions.pulls_closed == []
    assert flow.state()["workflow_state"] == "abandoned"
    assert flow.transitions("abandoned") == [("plan-check", "plan-auto-split")]


def test_an_auto_split_whose_pr_merged_concurrently_is_not_closed(tmp_path: Path) -> None:
    flow = SplitFlow(tmp_path)
    flow.actions.close_merged = True

    assert flow.plan("500", "ac=met", estimated(300, SPLIT_BODY)) == "auto-split"

    assert flow.actions.pulls_closed == []
    assert flow.transitions("abandoned") == []

    flow.poll()

    assert flow.actions.creates == 2
    assert len(flow.links()) == 1
    assert flow.actions.pulls_closed == []
    assert flow.transitions("abandoned") == []


def test_an_auto_split_close_that_landed_before_a_timeout_finishes_the_split_next_poll(
    tmp_path: Path,
) -> None:
    flow = SplitFlow(tmp_path)
    flow.actions.close_error = subprocess.TimeoutExpired(["gh", "api"], 30)
    flow.actions.pr_closed = True

    assert flow.plan("500", "ac=met", estimated(300, SPLIT_BODY)) == "auto-split"

    assert flow.state()["workflow_state"] == "plan-check"
    flow.closed = True
    flow.poll()

    state = flow.state()
    assert (state["workflow_state"], state["plan_check_comment_id"], state["paused_plan_text"]) == (
        "abandoned", None, None
    )
    assert flow.transitions("abandoned") == [("plan-check", "plan-auto-split")]
    assert flow.actions.creates == 2
    assert len(flow.links()) == 1


QA_BASE = "a" * 40
REPLAY_JOURNEY = "dashboard-session-drawer"
REPLAY_TEXT = "In the sign-in lane, click `replay` on lane 1: the page shows a frame image and a scrubber."


class QaSplitFlow(SplitFlow):
    def __init__(
        self, tmp_path: Path, qa_plan: QaPlan, *, features: str, criteria: str = "- Placeholder."
    ) -> None:
        self.qa_plan = qa_plan
        self.parent_body = (
            f"Risk: high\nPlan first: yes\nDepends on: none\nFeatures: {features}\n\n"
            f"## Acceptance criteria\n{criteria}\n"
        )
        super().__init__(tmp_path)

    def snapshot(self) -> TrackedTicket:
        ticket = super().snapshot()
        assert ticket.brief_comment is not None
        qa_block = "\n".join(self.qa_plan.render())
        brief_comment = replace(ticket.brief_comment, body=f"{ticket.brief_comment.body}\n\n{qa_block}\n")
        return replace(ticket, brief_comment=brief_comment, issue_body=self.parent_body)


def _qa_plan(journeys: tuple[Journey, ...], checks: tuple[QaCheck, ...]) -> QaPlan:
    return QaPlan("verify-app", QA_BASE, journeys, checks)


def test_ordinary_split_keeps_qa_owned_pass_test_verbatim(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    check = "Export a note and open the zip to see its text (req: export, proof: zip-contents)."
    export = f"ac-1: qa(export-notes): {check}"
    pin = "ac-2: Pins a note (req: pin, proof: pin-test)."
    plan = _qa_plan((Journey("export-notes"),), (QaCheck("ac-1", ("export-notes",), check),))
    flow = QaSplitFlow(tmp_path, plan, features="export-notes", criteria=f"- {export}\n- {pin}")
    split = (
        "## Proposed split\n\n"
        f"### Export\n- {export}\nDepends on: none\nEstimate: 150\n\n"
        f"### Pin\n- {pin}\nDepends on: none\nEstimate: 150\n"
    )

    assert flow.plan("500", "ac=met", estimated(300, split)) == "auto-split"
    assert "qa-unowned" not in capsys.readouterr().err
    (_, exported, _), (_, pinned, _) = flow.actions.issues.values()
    for body, criterion in ((exported, export), (pinned, pin)):
        assert f"- {criterion}" in body.splitlines()
        assert parse_intake(body, ()).depends_on == "none"
    assert parse_intake(exported, ()).journeys == plan.journeys
    assert required(exported) == (Required("ac-1", "qa", ("export-notes",)),)
    assert required(pinned) == (Required("ac-2", "review"),)
    assert claims_from_child("export", exported) == (Claim("export", "export", ("zip-contents",), "ac-1"),)
    assert claims_from_child("pin", pinned) == (Claim("pin", "pin", ("pin-test",), "ac-2"),)


RECEIPT_CHECK = "Resume at step 3. Keep the receipt visible. (req: resume, proof: phone)"
RECEIPT_REVIEW = "- ac-2: review: Store the step (req: store, proof: unit)."


@pytest.fixture
def receipt_split(tmp_path: Path) -> tuple[QaSplitFlow, str, str]:
    plan = _qa_plan((Journey("resume"),), (QaCheck("ac-1", ("resume",), RECEIPT_CHECK),))
    criteria = f"- ac-1: qa(resume): {RECEIPT_CHECK}\n{RECEIPT_REVIEW}"
    flow = QaSplitFlow(tmp_path, plan, features="resume", criteria=criteria)
    receipt, store = freeze(_ticket_criteria(flow.snapshot(), full=True)).requirements
    return flow, f"[id: {receipt.id}, owner: qa]", store.id


@pytest.mark.parametrize("tail", [" {annotation}", ". {annotation}", ""], ids=["annotated", "period", "unannotated"])
def test_qa_split_owner_annotation_tail_keeps_complete_check_owned(
    receipt_split: tuple[QaSplitFlow, str, str], tail: str, capsys: pytest.CaptureFixture[str]
) -> None:
    flow, annotation, _ = receipt_split
    [job] = flow.queue.outstanding()
    brief = render_brief(job, bot="claude-bot", factory_root=FACTORY_ROOT, context=None)
    assert f"qa(resume): {RECEIPT_CHECK} {annotation}" in brief
    copied = RECEIPT_CHECK + tail.format(annotation=annotation)
    split = _two_part_plan(f"- ac-1: qa(resume): {copied}", RECEIPT_REVIEW)

    assert flow.plan("500", "ac=met", estimated(300, split)) == "auto-split"
    assert "qa-unowned" not in capsys.readouterr().err
    (title, body, _), (_, review, _) = flow.actions.issues.values()
    assert required(body) == (Required("ac-1", "qa", ("resume",)),)
    assert required(review) == (Required("ac-2", "review"),)
    child = parse_intake(body, ())
    emitted = qa_plan("verify-app", QA_BASE, child.journeys, ((c.id, c.text) for c in numbered(body)))
    rendered = QaPlan.parse(_child_feeder_brief(flow.factory, 300, title, body, qa=emitted))
    assert rendered == emitted
    assert rendered.checks == (QaCheck("ac-1", ("resume",), copied),)
    [scenario] = from_plan(rendered).scenarios
    assert scenario.passes == copied
    assert QaPlan.parse("\n".join(rendered.render())) == rendered
    assert dispatch_plan._child_owns(rendered, RECEIPT_CHECK, "resume", f" {annotation}")


@pytest.mark.parametrize(
    "criterion",
    [
        pytest.param("qa(resume): Keep the receipt visible. (req: resume, proof: phone) {annotation}", id="dropped"),
        pytest.param("qa(resume): " + RECEIPT_CHECK.replace("3", "4") + " {annotation}", id="step"),
        pytest.param("qa(resume): " + RECEIPT_CHECK.replace("visible", "hidden") + " {annotation}", id="visibility"),
        pytest.param("qa(resume): " + RECEIPT_CHECK.replace("phone", "tablet") + " {annotation}", id="proof"),
        pytest.param("{check} {annotation}", id="no-journey"),
        pytest.param("qa(resume): {annotation}", id="annotation-only"),
        pytest.param("qa(resume): Resume at step 3. {annotation}", id="partial"),
        pytest.param("qa(resume): {check} {review}", id="wrong-owner"),
        pytest.param("qa(resume): {check} [id: {other}, owner: qa]", id="other-criterion"),
        pytest.param("qa(resume): {check} {numbered}", id="wrong-occurrence"),
        pytest.param("qa(resume): {check} [id: req-0123456789ab, owner: qa]", id="unknown-id"),
        pytest.param("qa(resume): {check} [note: x]", id="note"),
        pytest.param('qa(resume): {check} "{annotation}"', id="quoted-annotation"),
        pytest.param('qa(resume): "{check}" {annotation}', id="quoted-directive"),
        pytest.param("qa(resume): {check} {annotation} {annotation}", id="duplicate"),
        pytest.param("qa(resume): {check} {annotation} except on mobile", id="nonterminal"),
    ],
)
def test_qa_split_owner_annotation_cannot_stand_in_for_evidence(
    receipt_split: tuple[QaSplitFlow, str, str], criterion: str, capsys: pytest.CaptureFixture[str]
) -> None:
    flow, annotation, other = receipt_split
    copied = criterion.format(
        check=RECEIPT_CHECK,
        annotation=annotation,
        review=annotation.replace("owner: qa", "owner: review"),
        numbered=annotation.replace(", owner", "-2, owner"),
        other=other,
    )
    split = _two_part_plan(f"- ac-1: {copied}", RECEIPT_REVIEW)

    assert flow.plan("500", "ac=met", estimated(300, split)) == "waiting-max-size"
    assert flow.actions.issues == {}
    assert f"qa-unowned: ac-1 [resume]: {RECEIPT_CHECK}" in capsys.readouterr().err


def test_qa_unowned_split_repeating_check_without_tag_files_nothing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    plan_obj = _qa_plan(
        (Journey(REPLAY_JOURNEY),),
        (QaCheck("ac-1", (REPLAY_JOURNEY,), REPLAY_TEXT),),
    )
    flow = QaSplitFlow(tmp_path, plan_obj, features=REPLAY_JOURNEY)
    split_plan = (
        "## Proposed split\n\n"
        f"### Replay lane\n- ac-1: {REPLAY_TEXT}\n\nEstimate: 150\n\n"
        "### Header\n- ac-2: The header shows a bar with one segment per scenario.\n\nEstimate: 150\n"
    )

    assert flow.plan("500", "ac=met", estimated(300, split_plan)) == "waiting-max-size"

    assert flow.actions.issues == {}
    assert flow.state()["workflow_state"] == "waiting-max"
    assert f"qa-unowned: ac-1 [{REPLAY_JOURNEY}]: {REPLAY_TEXT}" in capsys.readouterr().err


def test_qa_unowned_split_dropping_one_journey_names_that_journey(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    check_text = "Save updates both views."
    plan_obj = _qa_plan(
        (Journey("alpha"), Journey("beta")),
        (QaCheck("ac-1", ("alpha", "beta"), check_text),),
    )
    flow = QaSplitFlow(tmp_path, plan_obj, features="alpha, beta")
    split_plan = (
        "## Proposed split\n\n"
        f"### Alpha view\n- ac-1: qa(alpha): {check_text}\n\nEstimate: 150\n\n"
        "### Cleanup\n- ac-2: Backend persists the state.\n\nEstimate: 150\n"
    )

    assert flow.plan("500", "ac=met", estimated(300, split_plan)) == "waiting-max-size"

    assert flow.actions.issues == {}
    assert f"qa-unowned: ac-1 [beta]: {check_text}" in capsys.readouterr().err


def test_qa_unowned_finish_auto_split_files_nothing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    plan_obj = _qa_plan(
        (Journey(REPLAY_JOURNEY),),
        (QaCheck("ac-1", (REPLAY_JOURNEY,), REPLAY_TEXT),),
    )
    flow = QaSplitFlow(tmp_path, plan_obj, features=REPLAY_JOURNEY)
    bad_plan = estimated(
        300,
        "## Proposed split\n\n"
        f"### Replay lane\n- ac-1: {REPLAY_TEXT}\n\nEstimate: 150\n\n"
        "### Header\n- ac-2: The header shows a bar.\n\nEstimate: 150\n",
    )
    with flow.queue.connect() as connection:
        connection.execute(
            """
            UPDATE ticket_state
            SET workflow_state = 'plan-check', plan_check_comment_id = '500', paused_plan_text = ?
            WHERE repo = 'owner/repo' AND ticket_id = '42'
            """,
            (bad_plan,),
        )
        connection.execute(
            "INSERT INTO plan_events (repo, ticket_id, comment_id, outcome) VALUES ('owner/repo', '42', '500', 'auto-split')"
        )
        connection.commit()

    flow.poll()

    assert flow.actions.issues == {}
    assert flow.links() == []
    assert flow.actions.pulls_closed == []
    assert flow.state()["workflow_state"] == "waiting-max"
    assert len(size_wakes(flow)) == 1
    assert f"qa-unowned: ac-1 [{REPLAY_JOURNEY}]: {REPLAY_TEXT}" in capsys.readouterr().err

    flow.poll()
    assert capsys.readouterr().err == ""
    assert flow.actions.issues == {}
    assert len(size_wakes(flow)) == 1
    assert flow.say("501", "/go\nBuild it.", MAX) == "resumed-build"
    assert flow.state()["workflow_state"] == "building"


def test_qa_reordered_split_with_renumbered_ac_ids_files_its_parts(tmp_path: Path) -> None:
    plan_obj = _qa_plan(
        (Journey("alpha"), Journey("beta")),
        (
            QaCheck("ac-1", ("alpha",), "Export writes a zip."),
            QaCheck("ac-2", ("beta",), "Export lists the notes."),
        ),
    )
    flow = QaSplitFlow(tmp_path, plan_obj, features="alpha, beta")
    split_plan = (
        "## Proposed split\n\n"
        "### List first\n- ac-1: qa(beta): Export lists the notes.\n\nEstimate: 150\n\n"
        "### Zip second\n- ac-2: qa(alpha): Export writes a zip.\n\nEstimate: 150\n"
    )

    assert flow.plan("500", "ac=met", estimated(300, split_plan)) == "auto-split"

    assert list(flow.actions.issues) == [300, 301]
    assert flow.state()["workflow_state"] == "abandoned"


def test_qa_new_journey_from_dependency_still_owns_its_check(tmp_path: Path) -> None:
    plan_obj = _qa_plan(
        (Journey("bulk-export", new=True),),
        (
            QaCheck("ac-1", ("bulk-export",), "Export writes a zip."),
            QaCheck("ac-2", ("bulk-export",), "Export lists the notes."),
        ),
    )
    flow = QaSplitFlow(tmp_path, plan_obj, features="new:bulk-export")
    split_plan = (
        "## Proposed split\n\n"
        "### Export zip\n- ac-1: qa(bulk-export): Export writes a zip.\nDepends on: none\n\nEstimate: 140\n\n"
        "### Export list\n- ac-2: qa(bulk-export): Export lists the notes.\nDepends on: part 1\n\nEstimate: 160\n"
    )

    assert flow.plan("500", "ac=met", estimated(300, split_plan)) == "auto-split"

    assert list(flow.actions.issues) == [300, 301]
    (_, first, _), (_, second, _) = flow.actions.issues.values()
    assert "Features: new:bulk-export\n" in first
    assert "Depends on: #300" in second
    assert "Features: bulk-export\n" in second
    assert "Features: new:bulk-export\n" not in second


def test_qa_unowned_duplicating_unrelated_check_does_not_cover_dropped_one(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    plan_obj = _qa_plan(
        (Journey("bulk-export"),),
        (
            QaCheck("ac-1", ("bulk-export",), "Export writes a zip."),
            QaCheck("ac-2", ("bulk-export",), "Export lists the notes."),
        ),
    )
    flow = QaSplitFlow(tmp_path, plan_obj, features="bulk-export")
    split_plan = (
        "## Proposed split\n\n"
        "### Export zip\n- ac-1: Export writes a zip.\n"
        "- ac-2: qa(bulk-export): Export lists the notes.\n\nEstimate: 150\n\n"
        "### Export list\n- ac-1: qa(bulk-export): Export lists the notes.\n\nEstimate: 150\n"
    )

    assert flow.plan("500", "ac=met", estimated(300, split_plan)) == "waiting-max-size"

    assert flow.actions.issues == {}
    assert "qa-unowned: ac-1 [bulk-export]: Export writes a zip." in capsys.readouterr().err


def test_qa_bare_tag_on_child_covers_all_parent_journeys(tmp_path: Path) -> None:
    plan_obj = _qa_plan(
        (Journey("alpha"), Journey("beta")),
        (QaCheck("ac-1", ("alpha", "beta"), "Save updates both views."),),
    )
    flow = QaSplitFlow(tmp_path, plan_obj, features="alpha, beta")
    split_plan = (
        "## Proposed split\n\n"
        "### Save views\n- ac-1: qa: Save updates both views.\n\nEstimate: 150\n\n"
        "### Cleanup\n- ac-2: Backend persists the state.\n\nEstimate: 150\n"
    )

    assert flow.plan("500", "ac=met", estimated(300, split_plan)) == "auto-split"

    assert list(flow.actions.issues) == [300, 301]


@pytest.mark.parametrize(
    ("journey", "unowned", "tagged"),
    [
        ("notes", "Pin a note.", "Unpin a note."),
        ("export", "Export succeeds.", "Cancel export succeeds."),
        ("export", "Export succeeds", "Export succeeds when offline"),
        ("notes", "Pin a note.", 'Check the onboarding tip reads "Create a note. Pin a note. Share a note."'),
        ("notes", "Pin a note.", "Check the onboarding tip reads `Create a note. Pin a note. Share a note.`"),
        ("notes", "Pin a note.", "Check the onboarding tip reads ``Press `p`. Pin a note. Share a note.``"),
        ("notes", "Pin a note.", "Check the onboarding tip reads 'Don't skip. Pin a note. Share a note.'"),
        ("notes", "Pin a note.", "Check the onboarding tip reads \u201cCreate a note. Pin a note. Share a note.\u201d"),
        ("notes", "Pin a note.", "Check the onboarding tip (Create a note. Pin a note. Share a note.) renders."),
        ("notes", "Pin a note.", "Check [Create a note. Pin a note. Share a note.](https://example.com) renders."),
        ("notes", "Pin a note.", "Check the onboarding tip reads *Create a note. Pin a note. Share a note.*"),
        (
            "notes",
            "Pin a note.",
            "Check the onboarding tip reads <code>Create a note. Pin a note. Share a note.</code>",
        ),
        ("editor", "In the editor, press `p` in normal mode.", "In the editor, press `P` in normal mode."),
        ("editor", "In the editor, press ``p`` in normal mode.", "In the editor, press ``P`` in normal mode."),
        ("editor", 'In the editor, press "p" in normal mode.', 'In the editor, press "P" in normal mode.'),
        (
            "editor",
            "In the editor, press <kbd>p</kbd> in normal mode.",
            "In the editor, press <kbd>P</kbd> in normal mode.",
        ),
        (
            "notes",
            "Pin a note.",
            "Check the onboarding tip reads \u2018Open the editors\u2019 board. Pin a note. Share a note.\u2019",
        ),
        (
            "notes",
            "Pin a note.",
            "Check the onboarding tip reads 'Open the editors' board. Pin a note. Share a note.'",
        ),
        (
            "notes",
            "Pin a note.",
            "Check the onboarding tip reads \u2018Open the editors\u2019 and reviewers\u2019 board. Pin a note. Share a note.\u2019",
        ),
        (
            "notes",
            "Pin a note.",
            "Check the onboarding tip reads \u2018Back in the \u201990s. Pin a note. Share a note.\u2019",
        ),
        (
            "notes",
            "Pin a note.",
            "Check the onboarding tip reads 'Back in the '90s. Pin a note. Share a note.'",
        ),
        (
            "notes",
            "Pin a note.",
            'Check the onboarding tip reads "Type `"` to search. Pin a note. Share a note."',
        ),
        (
            "notes",
            "Pin a note.",
            'Check the onboarding tip reads "Type ``"`` to search. Pin a note. Share a note."',
        ),
        (
            "notes",
            "Pin a note.",
            "Check the onboarding tip reads \u2018Type `\u2019` to search. Pin a note. Share a note.\u2019",
        ),
        (
            "notes",
            "Pin a note.",
            'Check the onboarding tip reads "Type <kbd>"</kbd> to search. Pin a note. Share a note."',
        ),
        (
            "notes",
            "Pin a note.",
            "Check the onboarding tip reads \u201cSay \u201chi\u201d. Pin a note. Share a note.\u201d",
        ),
        (
            "notes",
            "Pin a note.",
            'Check the onboarding tip reads "Say "hi". Pin a note. Share a note."',
        ),
        (
            "notes",
            "Pin a note.",
            'Check the onboarding tip reads "Type \'"\' to search. Pin a note. Share a note."',
        ),
        (
            "notes",
            "Pin a note.",
            'Check the onboarding tip reads "Use a 12" screen. Pin a note. Share a note."',
        ),
        (
            "notes",
            "Pin a note.",
            "Check the onboarding tip reads <em>Create a note. Pin a note. Share a note.</em>",
        ),
        (
            "notes",
            "Pin a note.",
            "Check the onboarding tip reads ~~Create a note. Pin a note. Share a note.~~",
        ),
        (
            "notes",
            "Pin a note.",
            'Check the onboarding tip reads "Create a note. Pin a note. Share a note.',
        ),
        (
            "notes",
            "Pin a note.",
            "Check the onboarding tip reads \u2018Create a note. Pin a note. Share a note.",
        ),
        (
            "notes",
            "Pin a note.",
            "Check the onboarding tip reads `Create a note. Pin a note. Share a note.",
        ),
        (
            "notes",
            "Pin a note.",
            "Check the onboarding tip (Create a note. Pin a note. Share a note.",
        ),
        (
            "notes",
            "Pin a note.",
            "Check the onboarding tip reads <code>Create a note. Pin a note. Share a note.",
        ),
        (
            "notes",
            "Pin a note.",
            'Check the onboarding tip reads "Type `" to search. Pin a note. Share a note."',
        ),
        (
            "notes",
            "Pin a note.",
            "Check the onboarding tip reads \u2018Open the editors\u2019 board. Pin a note. Click \u2018OK\u2019.\u2019",
        ),
        (
            "notes",
            "Pin a note.",
            "Check the onboarding tip reads \u2018Open the editors\u2019 board. Pin a note. Click \u2018Notes\u2019.\u2019",
        ),
        (
            "notes",
            "Pin a note.",
            "Check the onboarding tip reads 'Open the editors' board. Pin a note. Back in the '90s'",
        ),
        (
            "notes",
            "Pin a note.",
            "Check ('Open the editors' board. Pin a note.') today.",
        ),
        (
            "notes",
            "Pin a note.",
            "Check the onboarding tip reads 'Press '9' to save. Pin a note. Share a note.'",
        ),
    ],
    ids=[
        "pin-unpin",
        "export-cancel-export",
        "trailing-clause",
        "double-quoted-copy",
        "backtick-copy",
        "multi-backtick-copy",
        "single-quoted-copy",
        "curly-quoted-copy",
        "parenthetical-copy",
        "markdown-link-copy",
        "emphasis-copy",
        "inline-html-copy",
        "code-span-case",
        "multi-backtick-case",
        "quoted-case",
        "kbd-html-case",
        "curly-single-possessive-copy",
        "straight-single-possessive-copy",
        "multiple-possessives-copy",
        "curly-leading-apostrophe-copy",
        "straight-leading-apostrophe-copy",
        "quote-in-code-inside-quote",
        "quote-in-multi-backtick-inside-quote",
        "curly-quote-in-code-inside-quote",
        "quote-in-html-inside-quote",
        "nested-curly-double-quotes",
        "nested-straight-double-quotes",
        "nested-single-in-double-quote",
        "inch-mark-inside-quote",
        "em-html-copy",
        "strikethrough-copy",
        "unclosed-double-quote",
        "unclosed-curly-single-quote",
        "unclosed-code-span",
        "unclosed-parenthesis",
        "unclosed-html-code",
        "unclosed-code-before-quote",
        "possessive-with-nested-curly-quote",
        "possessive-with-nested-s-ending-curly-quote",
        "possessive-with-trailing-decade-quote",
        "possessive-inside-parenthesized-quote",
        "nested-digit-quote-inside-single-quote",
    ],
)
def test_qa_unowned_substring_action_does_not_cover_dropped_check(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    journey: str,
    unowned: str,
    tagged: str,
) -> None:
    plan_obj = _qa_plan(
        (Journey(journey),),
        (
            QaCheck("ac-1", (journey,), unowned),
            QaCheck("ac-2", (journey,), tagged),
        ),
    )
    flow = QaSplitFlow(tmp_path, plan_obj, features=journey)
    split_plan = (
        "## Proposed split\n\n"
        f"### First\n- ac-1: {unowned}\n"
        f"- ac-2: qa({journey}): {tagged}\n\nEstimate: 150\n\n"
        f"### Second\n- ac-1: qa({journey}): {tagged}\n\nEstimate: 150\n"
    )

    assert flow.plan("500", "ac=met", estimated(300, split_plan)) == "waiting-max-size"

    assert flow.actions.issues == {}
    assert f"qa-unowned: ac-1 [{journey}]: {unowned}" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("journey", "checks", "merged"),
    [
        (
            "notes",
            (
                QaCheck("ac-1", ("notes",), "Pin a note."),
                QaCheck("ac-2", ("notes",), "Unpin a note."),
            ),
            "qa(notes): Pin a note. Unpin a note.",
        ),
        (
            "export",
            (QaCheck("ac-1", ("export",), "Export succeeds."),),
            "qa(export): The stage matches board `foo.html`. Export succeeds.",
        ),
        (
            "notes",
            (QaCheck("ac-1", ("notes",), "Pin a note."),),
            "qa(notes): User's note doesn't disappear. Pin a note.",
        ),
        (
            "notes",
            (QaCheck("ac-1", ("notes",), "Pin a note."),),
            'qa(notes): Match `"` in the parser. Pin a note.',
        ),
        (
            "notes",
            (QaCheck("ac-1", ("notes",), "Pin a note."),),
            "qa(notes): Open the board (after login). Pin a note.",
        ),
        (
            "notes",
            (
                QaCheck("ac-1", ("notes",), 'Check the tip reads "Done."'),
                QaCheck("ac-2", ("notes",), "Pin a note."),
            ),
            'qa(notes): Check the tip reads "Done." Pin a note.',
        ),
        (
            "editor",
            (QaCheck("ac-1", ("editor",), "In the editor, press `p` in normal mode."),),
            "qa(editor): Open a file. In the editor, press `p` in normal mode.",
        ),
        (
            "notes",
            (
                QaCheck("ac-1", ("notes",), "Check the tip reads \u2018Open the editors\u2019 board.\u2019"),
                QaCheck("ac-2", ("notes",), "Pin a note."),
            ),
            "qa(notes): Check the tip reads \u2018Open the editors\u2019 board.\u2019 Pin a note.",
        ),
        (
            "notes",
            (
                QaCheck("ac-1", ("notes",), "Check the tip reads 'Open the editors' board.'"),
                QaCheck("ac-2", ("notes",), "Pin a note."),
            ),
            "qa(notes): Check the tip reads 'Open the editors' board.' Pin a note.",
        ),
        (
            "notes",
            (
                QaCheck("ac-1", ("notes",), 'Check the tip reads "Type `"` to search."'),
                QaCheck("ac-2", ("notes",), "Pin a note."),
            ),
            'qa(notes): Check the tip reads "Type `"` to search." Pin a note.',
        ),
        (
            "notes",
            (QaCheck("ac-1", ("notes",), "Pin a note."),),
            "qa(notes): Open the editors' board. Pin a note.",
        ),
        (
            "notes",
            (QaCheck("ac-1", ("notes",), "Pin a note."),),
            "qa(notes): Open the editors\u2019 board. Pin a note.",
        ),
        (
            "notes",
            (QaCheck("ac-1", ("notes",), "Pin a note."),),
            "qa(notes): Click \u2018editors\u2019 to open. Pin a note. Click \u2018reviewers\u2019 to close.",
        ),
        (
            "notes",
            (QaCheck("ac-1", ("notes",), "Pin a note."),),
            "qa(notes): Click 'editors' to open. Pin a note. Click 'reviewers' to close.",
        ),
        (
            "notes",
            (
                QaCheck(
                    "ac-1",
                    ("notes",),
                    "Check the onboarding tip reads \u2018Open the editors\u2019 board. Pin a note. Share a note.\u2019",
                ),
            ),
            "qa(notes): Check the onboarding tip reads \u2018Open the editors\u2019 board. Pin a note. Share a note.\u2019",
        ),
        (
            "notes",
            (
                QaCheck(
                    "ac-1",
                    ("notes",),
                    'Check the onboarding tip reads "Type `"` to search. Pin a note. Share a note."',
                ),
            ),
            'qa(notes): Check the onboarding tip reads "Type `"` to search. Pin a note. Share a note."',
        ),
        (
            "notes",
            (
                QaCheck(
                    "ac-1",
                    ("notes",),
                    'Check the onboarding tip reads "Create a note. Pin a note.',
                ),
            ),
            'qa(notes): Check the onboarding tip reads "Create a note. Pin a note.',
        ),
    ],
    ids=[
        "two-checks-merged",
        "prefix-sentence-merged",
        "apostrophes-before-merged",
        "quote-in-code-before-merged",
        "parenthetical-before-merged",
        "quoted-sentence-before-merged",
        "same-case-code-span-merged",
        "curly-possessive-quote-before-merged",
        "straight-possessive-quote-before-merged",
        "quote-in-code-quote-before-merged",
        "top-level-straight-possessive-merged",
        "top-level-curly-possessive-merged",
        "two-curly-single-quotes-merged",
        "two-straight-single-quotes-merged",
        "self-owns-curly-possessive-tip",
        "self-owns-quote-in-code-tip",
        "self-owns-unclosed-quote-tip",
    ],
)
def test_qa_merged_criterion_with_distinct_sentences_owns_each_check(
    tmp_path: Path,
    journey: str,
    checks: tuple[QaCheck, ...],
    merged: str,
) -> None:
    plan_obj = _qa_plan((Journey(journey),), checks)
    flow = QaSplitFlow(tmp_path, plan_obj, features=journey)
    split_plan = (
        "## Proposed split\n\n"
        f"### Merged\n- ac-1: {merged}\n\nEstimate: 150\n\n"
        "### Backend\n- ac-2: Backend persists the state.\n\nEstimate: 150\n"
    )

    assert flow.plan("500", "ac=met", estimated(300, split_plan)) == "auto-split"

    assert list(flow.actions.issues) == [300, 301]


@pytest.mark.parametrize(
    ("first", "second"),
    [
        ("Open the editors\u2019 board.", "Click \u2018Notes\u2019."),
        ("Open the editors' board.", "Click 'Notes'."),
        ("Open the editors\u2019 board.", "Click \u2018Notes\u2019 to open."),
        ("Open the editors' board.", "Click 'Notes' to open."),
        ('Use a 12" screen.', 'Set width to "10".'),
        ('Use a 12" screen.', 'Set width to "10" now.'),
        ("Open the editors\u2019 board.", "Click (\u2018Notes\u2019)."),
        ('Type "\'".', "Click 'Notes'."),
        ("Type '\"'.", 'Set width to "10" now.'),
        ("Click '+'.", "Click 'Notes' to open."),
        ('Click ".".', 'Set width to "10" now.'),
        ("Check the tip reads \u2018Open the editors\u2019 board.\u2019", "Click \u2018Notes\u2019."),
        ("Check the tip reads 'Open the editors' board.'", "Click 'Notes'."),
        ('Check the tip reads "Use a 12" screen."', 'Set width to "10".'),
        ("Open the editors' board.", "Check the tip reads \"Use '90s.\""),
        ("Open the editors' board.", "Open the '90s archive."),
        ("Click '+'.", "Open the '90s archive."),
        ("Click '.'.", "Open the '90s archive."),
        ("Press '9' to save.", "Click 'Notes' to open."),
        ("\u2018Notes\u2019 opens.", 'Check the tip reads "Done."'),
    ],
    ids=[
        "curly-possessive-and-curly-quote",
        "straight-possessive-and-straight-quote",
        "curly-possessive-and-mid-sentence-curly-quote",
        "straight-possessive-and-mid-sentence-straight-quote",
        "inch-mark-and-digit-double-quote",
        "inch-mark-and-mid-sentence-digit-double-quote",
        "curly-possessive-and-bracketed-curly-quote",
        "single-quote-in-double-and-single-quote",
        "double-quote-in-single-and-mid-sentence-double-quote",
        "punct-single-quote-and-mid-sentence-single-quote",
        "punct-double-quote-and-mid-sentence-double-quote",
        "nested-curly-possessive-and-curly-quote",
        "nested-straight-possessive-and-straight-quote",
        "nested-inch-mark-and-digit-double-quote",
        "possessive-and-decade-inside-double-quote",
        "possessive-and-top-level-decade",
        "punct-single-quote-and-top-level-decade",
        "period-single-quote-and-top-level-decade",
        "digit-single-quote-and-mid-sentence-single-quote",
        "quote-started-sentence-and-quoted-sentence",
    ],
)
def test_qa_reordering_owned_checks_preserves_valid_split(
    tmp_path: Path,
    first: str,
    second: str,
) -> None:
    checks = (
        QaCheck("ac-1", ("notes",), first),
        QaCheck("ac-2", ("notes",), second),
    )
    for label, merged in (("forward", f"{first} {second}"), ("reversed", f"{second} {first}")):
        plan_obj = _qa_plan((Journey("notes"),), checks)
        flow = QaSplitFlow(tmp_path / label, plan_obj, features="notes")
        split_plan = (
            "## Proposed split\n\n"
            f"### Merged\n- ac-1: qa(notes): {merged}\n\nEstimate: 150\n\n"
            "### Backend\n- ac-2: Backend persists the state.\n\nEstimate: 150\n"
        )

        assert flow.plan("500", "ac=met", estimated(300, split_plan)) == "auto-split", label
        assert list(flow.actions.issues) == [300, 301], label


def test_child_past_feeder_cap_files_nothing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    plan_obj = _qa_plan(
        (Journey("export"),),
        (QaCheck("ac-1", ("export",), "Export succeeds."),),
    )
    flow = QaSplitFlow(tmp_path, plan_obj, features="export")
    long_criterion = "System captures the operation. " * 700
    split_plan = (
        "## Proposed split\n\n"
        f"### Export\n- ac-1: {long_criterion}\n"
        "- ac-2: qa(export): Export succeeds.\n\nEstimate: 150\n\n"
        "### Backend\n- ac-3: Backend persists the state.\n\nEstimate: 150\n"
    )

    assert flow.plan("500", "ac=met", estimated(300, split_plan)) == "waiting-max-size"

    assert flow.actions.issues == {}
    assert "auto-split part 1 rejected: too-long: " in capsys.readouterr().err


def test_qa_child_within_live_qa_cutoff_emits_live_check_and_files(tmp_path: Path) -> None:
    plan_obj = _qa_plan(
        (Journey("export"),),
        (QaCheck("ac-1", ("export",), "Export succeeds."),),
    )
    flow = QaSplitFlow(tmp_path, plan_obj, features="export")
    short_criterion = "System captures the operation. " * 100
    split_plan = (
        "## Proposed split\n\n"
        f"### Export\n- ac-1: {short_criterion}\n"
        "- ac-2: qa(export): Export succeeds.\n\nEstimate: 150\n\n"
        "### Backend\n- ac-3: Backend persists the state.\n\nEstimate: 150\n"
    )

    assert flow.plan("500", "ac=met", estimated(300, split_plan)) == "auto-split"

    assert list(flow.actions.issues) == [300, 301]
    _, first_body, _ = flow.actions.issues[300]
    emitted = qa_plan(
        "verify-app",
        QA_BASE,
        (Journey("export"),),
        ((c.id, c.text) for c in numbered(first_body)),
    )
    assert emitted.checks == (QaCheck("ac-2", ("export",), "Export succeeds."),)


@pytest.mark.parametrize("fail_at", [1, 2], ids=["none-filed", "one-filed"])
def test_qa_rejected_pending_split_parks_once_and_recovers(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], fail_at: int
) -> None:
    plan_obj = _qa_plan((Journey("notes"),), ())
    flow = QaSplitFlow(tmp_path, plan_obj, features="notes")
    flow.actions.fail_at = fail_at
    split_plan = (
        "## Proposed split\n\n"
        "### Pin\n- ac-1: Pin a note.\n\nEstimate: 150\n\n"
        "### Backend\n- ac-2: Backend persists the note.\n\nEstimate: 150\n"
    )

    assert flow.plan("500", "ac=met", estimated(300, split_plan)) == "auto-split"
    assert flow.state()["workflow_state"] == "plan-check"
    expected_issues = [] if fail_at == 1 else [300]
    assert list(flow.actions.issues) == expected_issues

    flow.qa_plan = _qa_plan(
        (Journey("notes"),),
        (QaCheck("ac-1", ("notes",), "Pin a note."),),
    )
    capsys.readouterr()

    flow.poll()

    assert list(flow.actions.issues) == expected_issues
    assert flow.links() == []
    assert flow.actions.pulls_closed == []
    assert flow.state()["workflow_state"] == "waiting-max"
    assert len(size_wakes(flow)) == 1
    assert "qa-unowned: ac-1 [notes]: Pin a note." in capsys.readouterr().err

    flow.poll()
    flow.poll()

    assert capsys.readouterr().err == ""
    assert list(flow.actions.issues) == expected_issues
    assert flow.actions.pulls_closed == []
    assert len(size_wakes(flow)) == 1
    assert flow.say("501", "/go\nBuild it as one PR.", MAX) == "resumed-build"
    assert flow.state()["workflow_state"] == "building"


DESIGN_4454_REFS = (
    "https://claude.ai/artifact/ShVtSkNkaqwoEug8yY9keL",
    "docs/design/mission-control/live-qa/README.md",
    "docs/design/mission-control/live-qa/artboards/QaLane.dc.html",
    "docs/design/mission-control/live-qa/artboards/QaStates.dc.html",
)


class DesignSplitFlow(SplitFlow):
    def __init__(
        self,
        tmp_path: Path,
        *,
        issue_body: str | None,
        brief_refs: tuple[str, ...] = (),
        brief_body: str | None = None,
        fail_at: int = 0,
    ) -> None:
        self.parent_body = issue_body
        self.brief_refs = brief_refs
        self.brief_body = brief_body
        super().__init__(tmp_path, fail_at=fail_at)

    def snapshot(self) -> TrackedTicket:
        ticket = super().snapshot()
        brief_comment = ticket.brief_comment
        if self.brief_refs and brief_comment is not None:
            section = "\n\n### Design reference\n" + "".join(f"- {ref}\n" for ref in self.brief_refs)
            brief_comment = replace(brief_comment, body=brief_comment.body + section)
        if self.brief_body is not None and brief_comment is not None:
            brief_comment = replace(brief_comment, body=self.brief_body)
        return replace(ticket, issue_body=self.parent_body, brief_comment=brief_comment)


def _child_feeder_brief(
    factory: FactoryConfig, number: int, title: str, body: str, *, qa: QaPlan | None = None
) -> str:
    intake = parse_intake(body, ("factory:ready",))
    assert intake.defects == (), body
    issue = IntakeIssue(
        repo="owner/repo",
        tracker="github",
        key=str(number),
        title=title,
        body=body,
        labels=("factory:ready",),
        created_at=1.0,
        applied_by="maxharris1",
        url=f"https://github.com/owner/repo/issues/{number}",
    )
    context = FactoryContext(config=replace(factory, qa=qa_config(gate="block")), body="")
    return render_feeder_brief(
        issue,
        context,
        number=number,
        branch=f"factory/issue-{number}",
        base="main",
        risk=intake.risk or "low",
        state="building",
        visible=True,
        template=intake,
        qa=qa,
    )


def _child_qa_payload(tmp_path: Path, brief_text: str, child_body: str) -> dict:
    brief_comment = Comment(id="brief", author="maxharris1", created_at=1.0, body=brief_text)
    run = Harness(tmp_path, qa_config(gate="block"), brief=brief_comment, issue_body=child_body)
    run.post("r1", ready(HEAD_A), head=HEAD_A)
    run.poll()
    [job] = run.qa_jobs()
    return job


def test_4454_replay_carries_approved_design_refs_to_every_child_brief_and_qa_input(
    tmp_path: Path,
) -> None:
    parent_body = (
        "Risk: low\nPlan first: yes\nDepends on: none\n"
        f"Features: {REPLAY_JOURNEY}\n"
        f"Design ref: {', '.join(DESIGN_4454_REFS)}\n\n"
        "## Acceptance criteria\n"
        "- The header shows a bar with one segment per scenario.\n"
        "- A frame request that answers 404 shows `frame expired` in place of the image.\n"
        f"- qa({REPLAY_JOURNEY}): {REPLAY_TEXT}\n"
    )
    split_plan = (
        "## Proposed split\n\n"
        "### the QA lane view: header and Plan\n"
        "- ac-1: The header shows a bar with one segment per scenario.\n"
        "Depends on: none\nEstimate: 100\n\n"
        "### the QA lane view: browser stage\n"
        "- ac-2: A frame request that answers 404 shows `frame expired` in place of the image.\n"
        "Depends on: part 1\nEstimate: 100\n\n"
        "### the QA lane view: the sign-in lane replay\n"
        f"- ac-3: qa({REPLAY_JOURNEY}): {REPLAY_TEXT}\n"
        "Depends on: part 2\nEstimate: 100\n"
    )
    flow = DesignSplitFlow(tmp_path / "split", issue_body=parent_body)

    assert flow.plan("500", "ac=met", estimated(300, split_plan)) == "auto-split"
    assert list(flow.actions.issues) == [300, 301, 302]

    for number, (title, body, _) in flow.actions.issues.items():
        intake = parse_intake(body, ("factory:ready",))
        assert intake.defects == (), body
        assert intake.design_refs == DESIGN_4454_REFS
        assert sum(line.startswith("Design ref:") for line in body.splitlines()) == 1

        qa = _qa_plan(
            (Journey(REPLAY_JOURNEY),),
            (QaCheck("ac-1", (REPLAY_JOURNEY,), REPLAY_TEXT),),
        )
        brief_text = _child_feeder_brief(flow.factory, number, title, body, qa=qa)
        assert "### Design reference" in brief_text
        assert parse_brief_design_refs(brief_text) == DESIGN_4454_REFS

        child_ticket = replace(
            flow.snapshot(),
            brief_comment=Comment(id=f"b-{number}", author="maxharris1", created_at=1.0, body=brief_text),
            issue_body=body,
        )
        assert qa_design_refs(child_ticket) == DESIGN_4454_REFS

        qa_issue_body = body if number == 302 else f"## Acceptance criteria\n- qa({REPLAY_JOURNEY}): {REPLAY_TEXT}\n"
        payload = _child_qa_payload(tmp_path / f"qa-{number}", brief_text, qa_issue_body)
        assert payload["design_refs"] == list(DESIGN_4454_REFS)


def test_mixed_parent_per_part_design_ref_scopes_design_child_and_opts_out_backend(
    tmp_path: Path,
) -> None:
    lane_board = "docs/design/mission-control/live-qa/artboards/QaLane.dc.html"
    states_board = "docs/design/mission-control/live-qa/artboards/QaStates.dc.html"
    parent_body = (
        "Risk: low\nPlan first: yes\nDepends on: none\n"
        f"Design ref: {lane_board}, {states_board}\n\n"
        "## Acceptance criteria\n"
        "- Render the lane stage.\n"
        "- Persist replay query state.\n"
    )
    split_plan = (
        "## Proposed split\n\n"
        "### Lane stage\n"
        "- ac-1: Render the lane stage.\n"
        f"Design ref: `{lane_board}`\n"
        "Depends on: none\nEstimate: 150\n\n"
        "### Backend state\n"
        "- ac-2: Persist replay query state.\n"
        "Design ref: none\n"
        "Depends on: part 1\nEstimate: 150\n"
    )
    flow = DesignSplitFlow(tmp_path / "split", issue_body=parent_body)

    assert flow.plan("500", "ac=met", estimated(300, split_plan)) == "auto-split"
    assert list(flow.actions.issues) == [300, 301]
    (design_title, design_body, _), (backend_title, backend_body, _) = flow.actions.issues.values()

    design_intake = parse_intake(design_body, ("factory:ready",))
    assert design_intake.defects == ()
    assert design_intake.design_refs == (lane_board,)
    assert states_board not in design_body

    qa = _qa_plan((Journey("bulk-export", new=True),), (QaCheck("ac-1", ("bulk-export",), "export works"),))
    design_brief = _child_feeder_brief(flow.factory, 300, design_title, design_body, qa=qa)
    assert parse_brief_design_refs(design_brief) == (lane_board,)
    design_payload = _child_qa_payload(tmp_path / "qa-design", design_brief, NEW_JOURNEY_ISSUE)
    assert design_payload["design_refs"] == [lane_board]

    backend_intake = parse_intake(backend_body, ("factory:ready",))
    assert backend_intake.defects == ()
    assert backend_intake.design_refs == ()
    assert "Design ref:" not in backend_body

    backend_brief = _child_feeder_brief(flow.factory, 301, backend_title, backend_body, qa=qa)
    assert "### Design reference" not in backend_brief
    assert parse_brief_design_refs(backend_brief) == ()
    backend_payload = _child_qa_payload(tmp_path / "qa-backend", backend_brief, NEW_JOURNEY_ISSUE)
    assert "design_refs" not in backend_payload


def test_backend_control_split_emits_no_design_refs_anywhere(tmp_path: Path) -> None:
    parent_body = (
        "Risk: low\nPlan first: yes\nDepends on: none\n\n"
        "## Acceptance criteria\n"
        "- poll_once enqueues one shadow classification per changed ticket.\n"
        "- has_pending reports a queued classification.\n"
    )
    split_plan = (
        "## Proposed split\n\n"
        "### enqueue from poll_once\n"
        "- ac-1: poll_once enqueues one shadow classification per changed ticket.\n"
        "Depends on: none\nEstimate: 150\n\n"
        "### has_pending\n"
        "- ac-2: has_pending reports a queued classification.\n"
        "Depends on: part 1\nEstimate: 150\n"
    )
    flow = DesignSplitFlow(tmp_path / "split", issue_body=parent_body)

    assert flow.plan("500", "ac=met", estimated(300, split_plan)) == "auto-split"
    assert list(flow.actions.issues) == [300, 301]
    qa = _qa_plan((Journey("bulk-export", new=True),), (QaCheck("ac-1", ("bulk-export",), "export works"),))
    for number, (title, body, _) in flow.actions.issues.items():
        assert "Design ref:" not in body
        assert parse_intake(body, ("factory:ready",)).design_refs == ()
        brief_text = _child_feeder_brief(flow.factory, number, title, body, qa=qa)
        assert "### Design reference" not in brief_text
        assert parse_brief_design_refs(brief_text) == ()
        payload = _child_qa_payload(tmp_path / f"qa-{number}", brief_text, NEW_JOURNEY_ISSUE)
        assert "design_refs" not in payload


def test_rejected_parent_design_refs_never_reach_children_briefs_or_qa(tmp_path: Path) -> None:
    approved = "docs/design/mission-control/live-qa/artboards/QaLane.dc.html"
    rejected = (
        "../outside.png",
        "http://insecure.example/mock",
        "/etc/passwd",
        "javascript:alert(1)",
    )
    parent_body = (
        "Risk: low\nPlan first: yes\nDepends on: none\n"
        f"Design ref: {approved}, {', '.join(rejected)}\n\n"
        "## Acceptance criteria\n- Render board.\n- Persist state.\n"
    )
    split_plan = (
        "## Proposed split\n\n"
        "### Part 1\n- ac-1: Render board.\nDepends on: none\nEstimate: 150\n\n"
        "### Part 2\n- ac-2: Persist state.\nDepends on: part 1\nEstimate: 150\n"
    )
    flow = DesignSplitFlow(tmp_path / "mixed", issue_body=parent_body)
    assert flow.plan("500", "ac=met", estimated(300, split_plan)) == "auto-split"

    qa = _qa_plan((Journey("bulk-export", new=True),), (QaCheck("ac-1", ("bulk-export",), "export works"),))
    for number, (title, body, _) in flow.actions.issues.items():
        intake = parse_intake(body, ("factory:ready",))
        assert intake.defects == ()
        assert intake.design_refs == (approved,)
        for bad in rejected:
            assert bad not in body
        brief_text = _child_feeder_brief(flow.factory, number, title, body, qa=qa)
        assert parse_brief_design_refs(brief_text) == (approved,)
        payload = _child_qa_payload(tmp_path / f"qa-mixed-{number}", brief_text, NEW_JOURNEY_ISSUE)
        assert payload["design_refs"] == [approved]

    only_bad_body = (
        "Risk: low\nPlan first: yes\nDepends on: none\n"
        f"Design ref: {', '.join(rejected)}\n\n"
        "## Acceptance criteria\n- Render board.\n- Persist state.\n"
    )
    only_bad_flow = DesignSplitFlow(tmp_path / "only-bad", issue_body=only_bad_body)
    assert only_bad_flow.plan("500", "ac=met", estimated(300, split_plan)) == "auto-split"
    for _, body, _ in only_bad_flow.actions.issues.values():
        assert "Design ref:" not in body
        for bad in rejected:
            assert bad not in body

    fallback_flow = DesignSplitFlow(
        tmp_path / "brief-fallback",
        issue_body=None,
        brief_refs=(approved, "docs/my mock.png", "../secret.png", "https://example.com/a,b", "none"),
    )
    assert fallback_flow.plan("500", "ac=met", estimated(300, split_plan)) == "auto-split"
    for _, body, _ in fallback_flow.actions.issues.values():
        assert parse_intake(body, ("factory:ready",)).design_refs == (approved,)
        for bad in ("docs/my mock.png", "../secret.png", "https://example.com/a,b"):
            assert bad not in body

    edited_away_flow = DesignSplitFlow(
        tmp_path / "issue-body-wins",
        issue_body=(
            "Risk: low\nPlan first: yes\nDepends on: none\n\n"
            "## Acceptance criteria\n- Render board.\n- Persist state.\n"
        ),
        brief_refs=(approved,),
    )
    assert edited_away_flow.plan("500", "ac=met", estimated(300, split_plan)) == "auto-split"
    for _, body, _ in edited_away_flow.actions.issues.values():
        assert "Design ref:" not in body
        assert approved not in body

    part = split_parts(split_plan)[0]
    _, direct_body = split_issue(
        "4454",
        "https://example.invalid/plan",
        "500",
        1,
        part,
        "low",
        (),
        (),
        (approved, "../outside.png", approved, "none", "http://insecure.example/mock"),
    )
    assert parse_intake(direct_body, ()).design_refs == (approved,)
    assert sum(line.startswith("Design ref:") for line in direct_body.splitlines()) == 1


@pytest.mark.parametrize(
    "bad_ref",
    ["../outside.png", "docs/unapproved.png"],
    ids=["traversal", "not-in-parent"],
)
def test_per_part_unapproved_or_rejected_design_ref_rejects_split(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    bad_ref: str,
) -> None:
    parent_body = (
        "Risk: low\nPlan first: yes\nDepends on: none\n"
        "Design ref: docs/design/approved.png\n\n"
        "## Acceptance criteria\n- Render board.\n- Persist state.\n"
    )
    split_plan = (
        "## Proposed split\n\n"
        f"### Part 1\n- ac-1: Render board.\nDesign ref: {bad_ref}\nDepends on: none\nEstimate: 150\n\n"
        "### Part 2\n- ac-2: Persist state.\nDepends on: part 1\nEstimate: 150\n"
    )
    flow = DesignSplitFlow(tmp_path, issue_body=parent_body)

    assert flow.plan("500", "ac=met", estimated(300, split_plan)) == "waiting-max-size"
    assert flow.actions.issues == {}
    assert flow.state()["workflow_state"] == "waiting-max"
    err = capsys.readouterr().err
    assert "bad-design-ref" in err
    assert bad_ref in err


def test_refiling_same_design_plan_preserves_markers_dependencies_and_single_header(
    tmp_path: Path,
) -> None:
    parent_body = (
        "Risk: low\nPlan first: yes\nDepends on: none\n"
        f"Design ref: {', '.join(DESIGN_4454_REFS)}\n\n"
        "## Acceptance criteria\n"
        "- Render the header.\n"
        "- Render the stage.\n"
    )
    split_plan = (
        "## Proposed split\n\n"
        "### Header\n- ac-1: Render the header.\nDepends on: none\nEstimate: 150\n\n"
        "### Stage\n- ac-2: Render the stage.\nDepends on: part 1\nEstimate: 150\n"
    )
    flow = DesignSplitFlow(tmp_path, issue_body=parent_body, fail_at=2)

    assert flow.plan("500", "ac=met", estimated(300, split_plan)) == "auto-split"
    assert list(flow.actions.issues) == [300]
    assert flow.state()["workflow_state"] == "plan-check"

    flow.poll()
    assert flow.actions.creates == 2
    assert list(flow.actions.issues) == [300, 301]
    assert flow.state()["workflow_state"] == "abandoned"

    flow.poll()
    assert flow.actions.creates == 2

    (_, first_body, _), (_, second_body, _) = flow.actions.issues.values()
    assert split_marker("500", 1) in first_body
    assert split_marker("500", 2) in second_body
    assert "Depends on: none\n" in first_body
    assert "Depends on: #300\n" in second_body
    for body in (first_body, second_body):
        assert sum(line.startswith("Design ref:") for line in body.splitlines()) == 1
        assert parse_intake(body, ("factory:ready",)).design_refs == DESIGN_4454_REFS

    parts = split_parts(split_plan)
    first_again = split_issue(
        "1117",
        "https://github.com/owner/repo/pull/42#issuecomment-500",
        "500",
        1,
        parts[0],
        "high",
        (),
        (),
        DESIGN_4454_REFS,
    )[1]
    assert first_again == first_body
    assert sum(line.startswith("Design ref:") for line in first_again.splitlines()) == 1


@pytest.mark.parametrize(
    ("parent_touches", "first_names", "expected"),
    [
        ("lib/a.py, lib/b.py", "lib/a.py", ({"lib/a.py"}, {"lib/b.py"})),
        ("lib/qa/, lib/b.py", "lib/qa/fixture.py", ({"lib/qa/fixture.py"}, {"lib/b.py"})),
        ("lib/qa/, lib/b.py", "lib/other.py", None),
    ],
    ids=["file", "directory", "outside-directory"],
)
def test_read_only_anchor_and_sibling_only_file_are_not_path_locks(
    tmp_path: Path, parent_touches: str, first_names: str, expected: tuple[set[str], set[str]] | None
) -> None:
    parent_body = (
        f"Risk: low\nPlan first: yes\nDepends on: none\nTouches: {parent_touches}\n\n"
        "## Acceptance criteria\n- Write the first half.\n- Write the second half.\n"
    )
    split_plan = (
        "## Proposed split\n\n"
        "### First half\n"
        f"- ac-1: `{first_names}` writes the first half, read from `lib/x.py`.\n"
        "Depends on: none\nEstimate: 150\n\n"
        "### Second half\n"
        "- ac-1: `lib/b.py` writes the second half.\n"
        "Depends on: part 1\nEstimate: 150\n"
    )
    flow = DesignSplitFlow(tmp_path / "split", issue_body=parent_body)

    outcome = flow.plan("500", "ac=met", estimated(300, split_plan))
    if expected is None:
        assert outcome == "waiting-max-size"
        assert flow.actions.issues == {}
        return
    assert outcome == "auto-split"
    locks = tuple(
        set(parse_gate_lines(body, "owner/repo").touches) for _, body, _ in flow.actions.issues.values()
    )
    assert locks == expected


PARENT_4874 = """Risk: high
Plan first: yes
Depends on: none
Touches: lib/qa_fixture_db.py, tests/test_qa_fixture_db.py

<!-- factory-intelligence-v1:P05-03 -->

## Goal
A tester should be able to inspect persisted outcomes and repeat a journey using only disposable project data.

## Context & Anchors
Factory Intelligence / P05-03 / Developer environment parity. Keep scratch database proof scoped to the test lane. Preserve the scratch journey's prohibition on opening live dispatcher state.

## Acceptance criteria
- An isolated fixture supports baseline snapshot, scoped read queries, aggregate before/after comparison and restore. Repeating a write journey after reset gives identical results.
- Two lanes cannot see each other's changes. Missing isolation, a production target or a stale run handle refuses access. Stored evidence contains only approved fields.

## Out of scope
- Production snapshots, unrestricted SQL consoles or shared credentials.
"""

SPLIT_4874 = """## Proposed split

### Lane-local fixture handle that refuses unisolated, production and stale access
- ac-1: `lib/qa_fixture_db.py` `claim` returns a lane handle whose every use refuses (`FixtureRefused`) when isolation is missing (db outside the lane root, a symlink escape, a symlinked root or a missing lane marker), when the target is production (`$ORCH_DB`, `$ORCH_STATE_DIR`, `default_orch_db`, `~/.local/state/factory`, `/srv/orch`), or when the run handle is stale (the lane was re-claimed for another run). Proof: `env -u ORCH_DB -u ORCH_STATE_DIR python -m pytest -q tests/test_qa_fixture_db.py -k "refuses or stale"`.
- ac-2: Two lanes claimed on separate roots cannot open or see each other's database through their handles. Proof: `test_two_lanes_do_not_see_each_other` (handle and open level).
Estimate: 190
Depends on: none

### Snapshot, scoped reads, aggregate comparison, restore and approved-field evidence
- ac-1: Through a lane handle, a tester can snapshot a baseline, run scoped read-only queries (no raw SQL), compare aggregate before/after per table and restore the baseline. A write journey repeated after a restore gives identical aggregates. Proof: `test_snapshot_restore_round_trip`, `test_scoped_reads_filter_and_reject_unknown_identifiers`, `test_reads_cannot_write`, `test_compare_reports_only_changed_tables`, `test_write_journey_repeats_identically_after_reset`.
- ac-2: A write and a restore in one lane leave the other lane's aggregates unchanged. Proof: `test_two_lanes_do_not_see_each_other` (data level).
- ac-3: Stored evidence contains only the approved fields (`lane`, `run_id`, per-table `before_rows`/`after_rows`/`changed`), never row values or paths, and writing extra fields is refused. Proof: `test_evidence_has_only_approved_fields`.
Estimate: 250
Depends on: part 1
"""


SPLIT_4874_WITH_PATHS = SPLIT_4874 + "Touches: lib/qa_fixture_db.py, tests/test_qa_fixture_db.py\n"


def test_4874_replay_part_without_write_paths_parks_before_filing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    flow = DesignSplitFlow(tmp_path / "missing", issue_body=PARENT_4874)
    assert flow.plan("500", "ac=met", estimated(440, SPLIT_4874)) == "waiting-max-size"
    assert flow.actions.issues == {}
    assert flow.state()["workflow_state"] == "waiting-max"
    assert "missing-write-paths: part 2" in capsys.readouterr().err

    corrected = DesignSplitFlow(tmp_path / "corrected", issue_body=PARENT_4874)
    assert corrected.plan("500", "ac=met", estimated(440, SPLIT_4874_WITH_PATHS)) == "auto-split"
    assert list(corrected.actions.issues) == [300, 301]


@pytest.mark.parametrize("source", ["issue", "brief"])
def test_4874_replay_child_carries_goal_exclusions_and_write_set(tmp_path: Path, source: str) -> None:
    parent = parse_intake(PARENT_4874, ())
    parent_touches = {"lib/qa_fixture_db.py", "tests/test_qa_fixture_db.py"}
    if source == "issue":
        flow = DesignSplitFlow(tmp_path / "split", issue_body=PARENT_4874)
    else:
        flow = DesignSplitFlow(tmp_path / "split", issue_body=None)
        flow.brief_body = _child_feeder_brief(flow.factory, 1117, "Fixture", PARENT_4874)

    assert flow.plan("500", "ac=met", estimated(440, SPLIT_4874_WITH_PATHS)) == "auto-split"
    assert list(flow.actions.issues) == [300, 301]
    locks = []
    for (_, body, _), part in zip(flow.actions.issues.values(), split_parts(SPLIT_4874_WITH_PATHS)):
        child = parse_intake(body, ("factory:ready",))
        assert child.defects == (), body
        assert child.criteria == part.criteria
        assert child.goal == parent.goal
        assert child.out_of_scope == parent.out_of_scope
        touches = set(parse_gate_lines(body, "owner/repo").touches)
        assert touches <= parent_touches
        locks.append(touches)
    assert locks == [parent_touches, parent_touches]


def _split_locks(tmp_path: Path, parent_body: str, split_plan: str) -> tuple[set[str], ...]:
    flow = DesignSplitFlow(tmp_path / "split", issue_body=parent_body)
    assert flow.plan("500", "ac=met", estimated(300, split_plan)) == "auto-split"
    return tuple(
        set(parse_gate_lines(body, "owner/repo").touches) for _, body, _ in flow.actions.issues.values()
    )


def _two_part_plan(first: str, second: str) -> str:
    return (
        "## Proposed split\n\n"
        f"### First half\n{first}\nDepends on: none\nEstimate: 150\n\n"
        f"### Second half\n{second}\nDepends on: part 1\nEstimate: 150\n"
    )


@pytest.mark.parametrize("touches", ["", "Touches: lib/dispatch/\n"], ids=["no-paths", "scoped-paths"])
def test_high_risk_split_children_carry_parent_conflicts(tmp_path: Path, touches: str) -> None:
    from tests.test_split_child_risk import HIGH_BODY, IMPL_SPLIT_PLAN, RiskSplitFlow

    parent = "Conflicts with: #41, other/repo#7\n" + touches + HIGH_BODY
    flow = RiskSplitFlow(tmp_path, issue_body=parent)
    assert flow.plan("500", "ac=met", estimated(300, IMPL_SPLIT_PLAN)) == "auto-split"
    assert list(flow.actions.issues) == [300, 301]
    for number, part, path in zip((300, 301), split_parts(IMPL_SPLIT_PLAN), ("qa.py", "plan.py"), strict=True):
        _, body, labels = flow.actions.issues[number]
        gates = parse_gate_lines(body, "owner/repo")
        assert gates.conflicts_with == {github_ref("owner/repo", 41), github_ref("other/repo", 7)}
        assert gates.touches == ({f"lib/dispatch/{path}"} if touches else set())
        assert gates.blocked_by == (set() if number == 300 else {github_ref("owner/repo", 300)})
        child = parse_intake(body, labels)
        assert child.risk == "high"
        assert child.criteria == part.criteria


def test_split_drops_parent_own_issue_and_pr_from_conflicts(tmp_path: Path) -> None:
    parent = "Conflicts with: #1117, Owner/Repo#42, other/repo#42, #500, https://github.com/Other/Repo/issues/1117\n"
    flow = DesignSplitFlow(tmp_path, issue_body=parent)
    assert flow.plan("500", "ac=met", estimated(300, SPLIT_BODY)) == "auto-split"
    assert list(flow.actions.issues) == [300, 301]
    for _, body, _ in flow.actions.issues.values():
        assert parse_gate_lines(body, "owner/repo").conflicts_with == {
            github_ref("owner/repo", 500),
            github_ref("other/repo", 42),
            github_ref("other/repo", 1117),
        }


def test_validation_and_filing_render_the_same_child_contract(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    flow = DesignSplitFlow(tmp_path, issue_body="Conflicts with: #41\n" + PARENT_4874)
    flow.actions = RecordingActions()
    flow.dispatcher.review_actions = flow.actions
    render = dispatch_plan._render_split_child
    rendered = set()

    def record(*args, **kwargs):
        title, body = render(*args, **kwargs)
        if 300 not in kwargs["depends_on"]:
            rendered.add(body)
        return title, body

    monkeypatch.setattr(dispatch_plan, "_render_split_child", record)
    plan = SPLIT_4874_WITH_PATHS + "Goal: Restore the fixture.\n"
    assert flow.plan("500", "ac=met", estimated(440, plan)) == "auto-split"
    first, second = (body for _, body, _ in flow.actions.issues.values())
    assert all("Conflicts with: #41\n" in body for body in (first, second))
    assert parse_intake(second, ()).goal == ("Restore the fixture.",)
    assert "Depends on: #300\n" in second
    assert rendered == {first, second.replace("Depends on: #300\n", "Depends on: #9999999\n")}


@pytest.mark.parametrize(
    ("field", "replacement", "defect"),
    [
        ("Ship both halves.", "Ship one half.", "goal"),
        ("Other changes.", "All changes.", "out of scope"),
        ("lib/a.py", "lib/b.py", "write paths"),
        ("#41", "#99", "conflicts"),
    ],
)
def test_changed_child_contract_parks_before_filing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    field: str,
    replacement: str,
    defect: str,
) -> None:
    parent = "Conflicts with: #41\nTouches: lib/\n\n## Goal\nShip both halves.\n\n## Out of scope\n- Other changes.\n"
    flow = DesignSplitFlow(tmp_path, issue_body=parent)
    plan = _two_part_plan("- ac-1: Write A.\nTouches: lib/a.py", "- ac-2: Write B.\nTouches: lib/b.py")
    render = dispatch_plan._render_split_child

    def changed(*args, **kwargs):
        title, body = render(*args, **kwargs)
        return title, body.replace(field, replacement)

    monkeypatch.setattr(dispatch_plan, "_render_split_child", changed)
    assert flow.plan("500", "ac=met", estimated(300, plan)) == "waiting-max-size"
    assert flow.actions.issues == {}
    assert f"contract-mismatch: {defect}" in capsys.readouterr().err


def test_legacy_parent_without_touches_goal_or_exclusions_renders_unchanged_child(tmp_path: Path) -> None:
    flow = DesignSplitFlow(tmp_path, issue_body="Risk: high\nPlan first: yes\nDepends on: none\n")
    plan = _two_part_plan("- ac-1: Write A.", "- ac-2: Write B.")
    assert flow.plan("500", "ac=met", estimated(300, plan)) == "auto-split"
    assert [body for _, body, _ in flow.actions.issues.values()] == [
        "Split from #1117 (plan https://github.com/owner/repo/pull/42#issuecomment-500).\n\n"
        "Risk: high\nPlan first: no\nDepends on: none\nConflicts with: none\n\n"
        "## Acceptance criteria\n\n- ac-1: Write A.\n\nEstimate: 150\n\n<!-- orch-split plan=500 part=1 -->",
        "Split from #1117 (plan https://github.com/owner/repo/pull/42#issuecomment-500).\n\n"
        "Risk: high\nPlan first: no\nDepends on: #300\nConflicts with: none\n\n"
        "## Acceptance criteria\n\n- ac-2: Write B.\n\nEstimate: 150\n\n<!-- orch-split plan=500 part=2 -->",
    ]


@pytest.mark.parametrize(
    ("parent", "paths", "outside"),
    [
        ("lib/a.py, lib/b.py", "lib/a.py, lib/c.py", "lib/c.py"),
        ("lib/", "docs/x.md", "docs/x.md"),
        ("lib/", "lib/a.py", None),
    ],
)
def test_part_touches_outside_parent_touches_is_rejected(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], parent: str, paths: str, outside: str | None
) -> None:
    flow = DesignSplitFlow(tmp_path, issue_body=f"Touches: {parent}\n")
    plan = _two_part_plan(f"- ac-1: Write A.\nTouches: {paths}", "- ac-2: Write B.\nTouches: lib/b.py")
    outcome = flow.plan("500", "ac=met", estimated(300, plan))
    if outside is None:
        assert outcome == "auto-split"
        assert list(flow.actions.issues) == [300, 301]
        assert parse_gate_lines(flow.actions.issues[300][1], "owner/repo").touches == {"lib/a.py"}
    else:
        assert outcome == "waiting-max-size"
        assert flow.actions.issues == {}
        assert flow.state()["workflow_state"] == "waiting-max"
        assert f"unverified-write-path: {outside}" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("parent_touches", "first", "expected_first"),
    [
        (
            "lib/a.py, lib/b.py",
            "Scope: Write lib/a.py. Read-only anchor: lib/b.py.\n- ac-1: Write the first half.",
            {"lib/a.py"},
        ),
        ("bin/orch, lib/b.py", "- ac-1: Update bin/orch.", {"bin/orch"}),
        ("lib/a.py, lib/b.py", "- ac-1: Update lib/a.py using lib/b.py.sample for reference.", {"lib/a.py"}),
        (
            "lib/a.py, lib/b.py",
            "Scope: Write lib/a.py. Read-only anchors: lib/c.py, lib/b.py.\n- ac-1: Write the first half.",
            {"lib/a.py"},
        ),
        ("lib/a.py, lib/b.py", "- ac-1: Update lib/a.py using lib/b.py as a read-only anchor.", {"lib/a.py"}),
        ("lib/a.py, lib/b.py", "- ac-1: Update lib/a.py, read from lib/c.py and lib/b.py.", {"lib/a.py"}),
        ("docs/reference.md, lib/b.py", "- ac-1: Update docs/reference.md.", {"docs/reference.md"}),
        ("lib/anchors.py, lib/b.py", "- ac-1: Rename lib/anchors.py.", {"lib/anchors.py"}),
        (
            "lib/a.py, lib/b.py",
            "Scope: Write lib/a.py. The read-only anchor for this part is lib/b.py.\n- ac-1: Write the first half.",
            {"lib/a.py"},
        ),
        (
            "lib/a.py, lib/b.py",
            "Scope: Write lib/a.py and the read-only anchor for this part is lib/b.py.\n- ac-1: Write the first half.",
            {"lib/a.py"},
        ),
        ("lib/a.py, lib/b.py", "- ac-1: Update lib/a.py to support read-only queries.", {"lib/a.py"}),
        ("lib/a.py, lib/b.py", "- ac-1: Add read-only queries to lib/a.py.", {"lib/a.py"}),
        ("lib/a.py, lib/b.py", "- ac-1: Update lib/a.py from the read-only file lib/b.py.", {"lib/a.py"}),
    ],
    ids=[
        "scope-anchor", "extensionless", "filename-prefix", "anchor-list", "trailing-anchor",
        "read-from-list", "marker-word-in-path", "marker-word-in-filename", "anchor-is-path",
        "write-then-anchor-is-path", "read-only-noun-after-write", "read-only-noun-before-write",
        "read-only-file",
    ],
)
def test_prose_write_set_is_exact_and_skips_read_only_anchors(
    tmp_path: Path, parent_touches: str, first: str, expected_first: set[str]
) -> None:
    parent_body = (
        f"Risk: low\nPlan first: yes\nDepends on: none\nTouches: {parent_touches}\n\n"
        "## Acceptance criteria\n- Write the first half.\n- Write the second half.\n"
    )
    locks = _split_locks(tmp_path, parent_body, _two_part_plan(first, "- ac-1: `lib/b.py` writes the second half."))
    assert locks == (expected_first, {"lib/b.py"})


def test_inherited_goal_does_not_repeat_parent_gate_lines(tmp_path: Path) -> None:
    parent_body = (
        "Risk: low\nPlan first: yes\nDepends on: none\n\n"
        "## Goal\nShip both halves.\n\nTouches: lib/a.py, lib/b.py\n\n"
        "## Acceptance criteria\n- Write the first half.\n- Write the second half.\n\n"
        "## Out of scope\n- Touches: lib/c.py\n- Anything else.\n"
    )
    plan = _two_part_plan(
        "- ac-1: Write the first half.\nTouches: lib/a.py", "- ac-1: Write the second half.\nTouches: lib/b.py"
    )
    assert _split_locks(tmp_path, parent_body, plan) == ({"lib/a.py"}, {"lib/b.py"})


MAPPED_PARENT = (
    "Risk: high\nPlan first: yes\nDepends on: none\n\n"
    "## Goal\nPin and keep notes.\n\n"
    "## Acceptance criteria\n"
    "- Pins a note (req: pin).\n"
    "- Persists pinned notes (req: persist, proof: persist-test).\n"
)
PIN = "- ac-1: Pins a note (req: pin)."
PERSIST = "- ac-2: Persists pinned notes (req: persist, proof: persist-test)."
MAPPED_SPLIT = _two_part_plan(PIN, PERSIST)


def _mapped_flow(tmp_path: Path, parent: str = MAPPED_PARENT, *, fail_at: int = 0) -> DesignSplitFlow:
    flow = DesignSplitFlow(tmp_path, issue_body=parent, fail_at=fail_at)
    flow.actions = RecordingActions()
    flow.actions.fail_at = fail_at
    flow.dispatcher.review_actions = flow.actions
    return flow


def _no_tracker_writes(flow: DesignSplitFlow) -> None:
    assert not {"file_issue", "comment_once", "close_pull"} & set(flow.actions.called)
    assert flow.actions.issues == {}
    assert flow.actions.pr_comments == []
    assert flow.actions.pulls_closed == []
    assert size_wakes(flow) == []


def test_chain_split_gives_prerequisites_their_own_proof_and_the_checker_the_full_pair(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    schema = "ac-1: lib/pair/schema.py rejects incomplete records in test_schema_rejects_unpaired (req: pair)."
    refusal = "ac-1: lib/pair/refusal.py builds a refusal from a record in test_refusal_shape (req: pair)."
    pair = "ac-1: lib/pair/check.py passes the end-to-end pair check (req: pair, proof: pair-e2e)."
    parent = f"Risk: high\nPlan first: yes\nDepends on: none\n\n## Acceptance criteria\n- {pair}\n"
    split = (
        "## Proposed split\n\n"
        f"### Schema\n- {schema}\nDepends on: none\nEstimate: 100\n\n"
        f"### Refusal builder\n- {refusal}\nDepends on: part 1\nEstimate: 100\n\n"
        f"### Pair checker\n- {pair}\nDepends on: part 1, 2\nEstimate: 100\n"
    )
    dropped = _mapped_flow(tmp_path / "dropped", parent)
    missing = split.replace(", proof: pair-e2e", "")
    assert dropped.plan("500", "ac=met", estimated(300, missing)) == "queued-plan-gap"
    assert "requirement-lost: pair (proof dropped: pair-e2e)" in capsys.readouterr().err
    _no_tracker_writes(dropped)

    flow = _mapped_flow(tmp_path / "complete", parent)
    assert flow.plan("500", "ac=met", estimated(300, split)) == "auto-split"
    assert list(flow.actions.issues) == [300, 301, 302]
    for number, criterion, depends, proofs in (
        (300, schema, "none", ()),
        (301, refusal, "#300", ()),
        (302, pair, "#300, #301", ("pair-e2e",)),
    ):
        title, body, _ = flow.actions.issues[number]
        child = parse_intake(body, ())
        assert child.criteria == (criterion,)
        assert child.depends_on == depends
        assert child.risk == "high"
        assert required(body) == (Required("ac-1", "review"),)
        assert claims_from_child(title, body) == (Claim(title, "pair", proofs, "ac-1"),)
        assert ("pair-e2e" in body) == (number == 302)
        assert ("end-to-end pair check" in body) == (number == 302)


def test_mapped_split_missing_requirement_is_corrected_then_files_once(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    flow = _mapped_flow(tmp_path)

    dropped = _two_part_plan(PIN, "- ac-2: Persists pinned notes.")
    assert flow.plan("500", "ac=met", estimated(300, dropped)) == "queued-plan-gap"

    assert flow.state()["workflow_state"] == "planning"
    _no_tracker_writes(flow)
    assert "auto-split rejected: requirement-lost: persist (missing)" in capsys.readouterr().err
    second = flow.claim("plan")
    assert json.loads(second.request.detail)["unmapped"] == "requirement persist"
    task = render_brief(second, bot="claude-bot", factory_root=FACTORY_ROOT, context=None)
    assert "The first plan's split does not carry requirement `persist` as the ticket maps it." in task

    flow.queue.finish(second.id, owner="claude", handoff_comment_id="600")
    corrected = plan_header("ac=met", 2) + estimated(300, MAPPED_SPLIT)
    assert flow.say("600", corrected, "claude-login") == "auto-split"
    assert list(flow.actions.issues) == [300, 301]
    assert flow.actions.creates == 2
    flow.poll()
    assert flow.actions.creates == 2
    assert len([text for text in flow.actions.pr_comments if has_marker(text, split_link_marker("600"))]) == 1


_CORRECTION = re.compile(r"does not carry requirement (?P<id>.+?) as the ticket maps it\.")
_CORRECTION_REF = re.compile(
    r"does not carry the requirement whose ID begins (?P<prefix>.+?) "
    r"\((?P<length>\d+) characters, SHA-256 `(?P<digest>[0-9a-f]{16})`\) as the ticket maps it\."
)


@pytest.mark.parametrize(
    "requirement",
    ["progress/mobile", "`progress  mobile`", "``a`b``", "`" + "x" * 129 + "`", "`a\tb`"],
    ids=["slash", "double-space", "backtick", "long", "tab"],
)
def test_the_round_2_correction_names_the_lost_id_so_a_replay_files_once(
    tmp_path: Path, requirement: str
) -> None:
    flow = _mapped_flow(tmp_path, MAPPED_PARENT.replace("req: persist,", f"req: {requirement},"))
    dropped = _two_part_plan(PIN, "- ac-2: Persists pinned notes.")
    assert flow.plan("500", "ac=met", estimated(300, dropped)) == "queued-plan-gap"

    _no_tracker_writes(flow)
    second = flow.claim("plan")
    lost = json.loads(second.request.detail)["unmapped"].removeprefix("requirement ")
    task = render_brief(second, bot="claude-bot", factory_root=FACTORY_ROOT, context=None)
    if (named := _CORRECTION.search(task)) is not None:
        quoted = named["id"]
    else:
        ref = _CORRECTION_REF.search(task)
        assert ref is not None, task
        assert int(ref["length"]) == len(lost)
        assert ref["digest"] == hashlib.sha256(lost.encode()).hexdigest()[:16]
        quoted = requirement
    assert (named is not None) == (lost.isprintable() and len(lost) <= 128)

    flow.queue.finish(second.id, owner="claude", handoff_comment_id="600")
    corrected = MAPPED_SPLIT.replace("req: persist,", f"req: {quoted},")
    assert flow.say("600", plan_header("ac=met", 2) + estimated(300, corrected), "claude-login") == "auto-split"
    assert flow.actions.creates == 2
    flow.poll()
    assert flow.actions.creates == 2


@pytest.mark.parametrize(
    ("second", "lost"),
    [
        ("- ac-2: Persists pinned notes (req: persist).", "persist (proof dropped: persist-test)"),
        (PERSIST + "\n- ac-3: Archives notes (req: archive).", "archive (unknown)"),
    ],
    ids=["downgraded", "unknown"],
)
def test_mapped_split_downgraded_or_unknown_requirement_is_a_plan_gap(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], second: str, lost: str
) -> None:
    flow = _mapped_flow(tmp_path)

    assert flow.plan("500", "ac=met", estimated(300, _two_part_plan(PIN, second))) == "queued-plan-gap"

    _no_tracker_writes(flow)
    assert f"requirement-lost: {lost}" in capsys.readouterr().err
    assert json.loads(flow.claim("plan").request.detail)["unmapped"] == f"requirement {lost.split()[0]}"


def test_a_second_plan_that_still_loses_a_requirement_is_stuck(tmp_path: Path) -> None:
    flow = _mapped_flow(tmp_path)
    dropped = estimated(300, _two_part_plan(PIN, "- ac-2: Persists pinned notes."))
    assert flow.plan("500", "ac=met", dropped) == "queued-plan-gap"

    flow.finish_with("600")
    assert flow.say("600", plan_header("ac=met", 2) + dropped, "claude-login") == "stuck-plan-gaps"

    assert flow.state()["workflow_state"] == "stuck"
    _no_tracker_writes(flow)


LEGACY_PARENT = (
    "Risk: high\nPlan first: yes\nDepends on: none\n\n"
    "## Acceptance criteria\n- Pins a note.\n- Persists pinned notes.\n"
)


@pytest.mark.parametrize(
    "plan",
    [_two_part_plan("- ac-1: Pins a note.", "- ac-2: Persists pinned notes."), MAPPED_SPLIT],
    ids=["untagged", "stray-tags"],
)
def test_legacy_unmapped_split_keeps_existing_outcomes(tmp_path: Path, plan: str) -> None:
    flow = _mapped_flow(tmp_path, LEGACY_PARENT)
    assert flow.plan("500", "ac=met", estimated(300, plan)) == "auto-split"
    assert list(flow.actions.issues) == [300, 301]


def _lineage_rows(flow: DesignSplitFlow) -> list[tuple[str, int, int, int]]:
    with flow.queue.connect() as connection:
        rows = connection.execute(
            "SELECT repo, child_issue, parent_issue, parent_pr FROM split_lineage ORDER BY repo, child_issue"
        )
        return [tuple(row) for row in rows]


def test_auto_split_records_trusted_lineage(tmp_path: Path) -> None:
    flow = _mapped_flow(tmp_path)
    assert flow.plan("500", "ac=met", estimated(300, MAPPED_SPLIT)) == "auto-split"
    assert _lineage_rows(flow) == [("owner/repo", 300, 1117, 42), ("owner/repo", 301, 1117, 42)]
    with flow.queue.connect() as connection:
        assert dispatch_plan.read_split_ancestors(connection, "owner/repo", 301) == (
            dispatch_plan.SplitAncestor(1117, 42),
        )


def test_nested_split_ancestors_stay_in_the_same_repo(tmp_path: Path) -> None:
    flow = _mapped_flow(tmp_path)
    assert flow.plan("500", "ac=met", estimated(300, MAPPED_SPLIT)) == "auto-split"
    with flow.queue.connect() as connection:
        connection.executemany(
            "INSERT INTO split_lineage (repo, child_issue, parent_issue, parent_pr) VALUES (?, ?, ?, ?)",
            [("owner/repo", 401, 301, 350), ("other/repo", 301, 99, 100)],
        )
        assert dispatch_plan.read_split_ancestors(connection, "Owner/Repo", 401) == (
            dispatch_plan.SplitAncestor(301, 350),
            dispatch_plan.SplitAncestor(1117, 42),
        )
        assert dispatch_plan.read_split_ancestors(connection, "other/repo", 301) == (
            dispatch_plan.SplitAncestor(99, 100),
        )
        assert dispatch_plan.read_split_ancestors(connection, "other/repo", 401) == ()


def test_read_split_ancestors_without_table_is_empty() -> None:
    with sqlite3.connect(":memory:") as connection:
        connection.execute("PRAGMA query_only = ON")
        assert dispatch_plan.read_split_ancestors(connection, "owner/repo", 301) == ()


def test_split_replay_ignores_edited_split_from_prose(tmp_path: Path) -> None:
    flow = _mapped_flow(tmp_path)
    flow.actions.crash_after_create = True
    with pytest.raises(SystemExit, match="crash after the issue was created"):
        flow.plan("500", "ac=met", estimated(300, MAPPED_SPLIT))
    title, body, labels = flow.actions.issues[300]
    assert "Split from #1117" in body
    flow.actions.issues[300] = title, body.replace("Split from #1117", "Split from #9"), labels
    flow.actions.crash_after_create = False
    flow.poll()
    assert flow.actions.creates == 2
    assert _lineage_rows(flow) == [("owner/repo", 300, 1117, 42), ("owner/repo", 301, 1117, 42)]


def test_mapped_split_partial_filing_does_not_duplicate_children(tmp_path: Path) -> None:
    flow = _mapped_flow(tmp_path, fail_at=2)

    assert flow.plan("500", "ac=met", estimated(300, MAPPED_SPLIT)) == "auto-split"
    assert list(flow.actions.issues) == [300]
    assert flow.state()["workflow_state"] == "plan-check"
    assert _lineage_rows(flow) == [("owner/repo", 300, 1117, 42)]

    flow.poll()
    assert list(flow.actions.issues) == [300, 301]
    assert flow.actions.creates == 2
    flow.poll()
    assert flow.actions.creates == 2
    assert len(flow.links()) == 1
    assert _lineage_rows(flow) == [("owner/repo", 300, 1117, 42), ("owner/repo", 301, 1117, 42)]


PRIORITY_TIERS = ("priority:p0", "priority:p1", "priority:p2", "priority:p3")


class LabeledSplitActions(FlakyCreates):
    def __init__(self, parent_labels: dict[int, tuple[str, ...]], fail_at: int = 0) -> None:
        super().__init__(fail_at)
        self.parent_labels = parent_labels
        self.label_reads: list[int] = []
        self.fail_label_read = False

    def issue_labels(self, ticket: TrackedTicket, number: int) -> tuple[str, ...]:
        del ticket
        if self.fail_label_read:
            self.fail_label_read = False
            raise RuntimeError("transient label read failure")
        self.label_reads.append(number)
        return self.parent_labels.get(number, ())

    def read_followup_issue(self, repo: str, number: int) -> SimpleNamespace:
        del repo, number
        return SimpleNamespace(author="grok-login", title="", body="An original ticket.\n")


class LabeledSplitFlow(SplitFlow):
    def __init__(
        self,
        tmp_path: Path,
        *,
        parent_number: int = 4874,
        parent_labels: tuple[str, ...] = (),
        priority_labels: tuple[str, ...] | None = PRIORITY_TIERS,
        intake_label: str | None = "factory:ready",
        tickets: str = "github",
        fail_at: int = 0,
        register_project: bool = True,
    ) -> None:
        self.parent_number = parent_number
        super().__init__(tmp_path, fail_at=fail_at, tickets=tickets, intake_label=intake_label)
        self.actions = LabeledSplitActions({parent_number: parent_labels}, fail_at=fail_at)
        self.dispatcher.review_actions = self.actions
        if register_project:
            intake = (
                Intake(linear_state="In Progress", priority_from_linear=True)
                if tickets == "linear"
                else Intake(label=intake_label, priority_labels=priority_labels or ())
            )
            self.dispatcher.wake_routes["owner/repo"] = Project(
                "owner/repo",
                linear_project_ids=frozenset({"lin-1"}) if tickets == "linear" else frozenset(),
                intake=intake,
            )

    def snapshot(self) -> TrackedTicket:
        source = "AUT-42" if self.factory.tickets == "linear" else f"#{self.parent_number}"
        return replace(super().snapshot(), source_issue=source)


def test_4874_split_replay_carries_intake_effective_priority_and_cohort_only(
    tmp_path: Path,
) -> None:
    forbidden = (
        "approved",
        "ok",
        "orch:state/planning",
        "orch:state/abandoned",
        "factory:stop",
        "stop",
        "human-hold",
        "factory:hold",
        "bug",
        "urgent",
        "enhancement",
    )
    flow = LabeledSplitFlow(
        tmp_path / "replay",
        parent_number=4874,
        parent_labels=("factory:ready", "priority:p2", "priority:p1", "factory:v2", *forbidden),
    )

    assert flow.plan("500", "ac=met", estimated(300, SPLIT_BODY)) == "auto-split"

    assert list(flow.actions.issues) == [300, 301]
    assert flow.actions.label_reads == [4874]
    for _, _, labels in flow.actions.issues.values():
        assert labels == ("factory:ready", "priority:p1", "factory:v2")
        assert not (set(labels) & set(forbidden))
        assert "priority:p2" not in labels

    custom = LabeledSplitFlow(
        tmp_path / "custom",
        parent_number=4874,
        intake_label="custom:ready",
        priority_labels=("priority:p0", "priority:p1", "priority:p2"),
        parent_labels=("Custom:Ready", "Priority:P1", "Factory:V2"),
    )
    assert custom.plan("500", "ac=met", estimated(300, SPLIT_BODY)) == "auto-split"
    for _, _, labels in custom.actions.issues.values():
        assert labels == ("custom:ready", "priority:p1", "factory:v2")

    overlap = LabeledSplitFlow(
        tmp_path / "overlap",
        parent_number=4874,
        intake_label="priority:p1",
        priority_labels=("priority:p1", "priority:p2"),
        parent_labels=("Priority:P1", "Factory:V2"),
    )
    assert overlap.plan("500", "ac=met", estimated(300, SPLIT_BODY)) == "auto-split"
    for _, _, labels in overlap.actions.issues.values():
        assert labels == ("priority:p1", "factory:v2")


def test_split_reentry_after_interrupted_filing_and_changed_operator_priority(
    tmp_path: Path,
) -> None:
    flow = LabeledSplitFlow(
        tmp_path / "reentry",
        parent_number=4874,
        parent_labels=("factory:ready", "priority:p1", "factory:v2"),
        fail_at=2,
    )

    assert flow.plan("500", "ac=met", estimated(300, SPLIT_BODY)) == "auto-split"
    assert list(flow.actions.issues) == [300]
    assert flow.actions.issues[300][2] == ("factory:ready", "priority:p1", "factory:v2")
    assert flow.state()["workflow_state"] == "plan-check"

    title_1, body_1, _ = flow.actions.issues[300]
    flow.actions.issues[300] = (title_1, body_1, ("factory:ready", "priority:p0", "factory:v2"))
    flow.actions.parent_labels[4874] = ("factory:ready", "priority:p2", "factory:v2")

    flow.poll()
    assert flow.actions.creates == 2
    assert list(flow.actions.issues) == [300, 301]
    assert flow.actions.issues[300][2] == ("factory:ready", "priority:p0", "factory:v2")
    assert flow.actions.issues[301][2] == ("factory:ready", "priority:p2", "factory:v2")
    assert flow.state()["workflow_state"] == "abandoned"

    flow.poll()
    assert flow.actions.creates == 2


def test_split_transient_parent_label_read_failure_retries_before_filing(
    tmp_path: Path,
) -> None:
    flow = LabeledSplitFlow(
        tmp_path,
        parent_number=4874,
        parent_labels=("factory:ready", "priority:p1", "factory:v2"),
    )
    flow.actions.fail_label_read = True

    assert flow.plan("500", "ac=met", estimated(300, SPLIT_BODY)) == "auto-split"
    assert flow.actions.issues == {}
    assert flow.state()["workflow_state"] == "plan-check"

    flow.poll()
    assert list(flow.actions.issues) == [300, 301]
    for _, _, labels in flow.actions.issues.values():
        assert labels == ("factory:ready", "priority:p1", "factory:v2")
    assert flow.state()["workflow_state"] == "abandoned"


def test_split_without_parent_tier_carries_only_intake_and_present_cohort(
    tmp_path: Path,
) -> None:
    with_cohort = LabeledSplitFlow(
        tmp_path / "with-cohort",
        parent_number=4874,
        parent_labels=("factory:ready", "factory:v2", "bug"),
    )
    assert with_cohort.plan("500", "ac=met", estimated(300, SPLIT_BODY)) == "auto-split"
    for _, _, labels in with_cohort.actions.issues.values():
        assert labels == ("factory:ready", "factory:v2")

    plain = LabeledSplitFlow(
        tmp_path / "plain",
        parent_number=4874,
        parent_labels=("factory:ready", "bug"),
    )
    assert plain.plan("500", "ac=met", estimated(300, SPLIT_BODY)) == "auto-split"
    for _, _, labels in plain.actions.issues.values():
        assert labels == ("factory:ready",)


def test_split_on_nonparticipating_project_adds_no_priority_or_cohort_labels(
    tmp_path: Path,
) -> None:
    unconfigured = LabeledSplitFlow(
        tmp_path / "no-priority-config",
        parent_number=1117,
        priority_labels=(),
        parent_labels=("factory:ready", "priority:p1", "bug", "human-hold"),
    )
    assert unconfigured.plan("500", "ac=met", estimated(300, SPLIT_BODY)) == "auto-split"
    for _, _, labels in unconfigured.actions.issues.values():
        assert labels == ("factory:ready",)

    unregistered = LabeledSplitFlow(
        tmp_path / "unregistered",
        parent_number=1117,
        parent_labels=("factory:ready", "priority:p1", "bug"),
        register_project=False,
    )
    assert unregistered.plan("500", "ac=met", estimated(300, SPLIT_BODY)) == "auto-split"
    for _, _, labels in unregistered.actions.issues.values():
        assert labels == ("factory:ready",)


def test_linear_split_behavior_is_unchanged(tmp_path: Path) -> None:
    flow = LabeledSplitFlow(
        tmp_path,
        tickets="linear",
        intake_label=None,
        parent_labels=("factory:ready", "priority:p1", "factory:v2"),
    )

    assert flow.plan("500", "ac=met", estimated(300, SPLIT_BODY)) == "waiting-max-size"
    assert flow.actions.issues == {}
    assert flow.actions.label_reads == []
    assert flow.state()["workflow_state"] == "waiting-max"


def test_split_replay_through_real_github_actions_reads_live_labels_and_avoids_relabels(
    tmp_path: Path,
) -> None:
    parent_labels = ["factory:ready", "priority:p1", "priority:p3", "factory:v2", "human-hold", "orch:state/planning"]
    filed: dict[int, dict[str, object]] = {}
    calls: list[tuple[str, ...]] = []
    fail_second_create = [True]
    next_number = [5013]

    def runner(argv: tuple[str, ...] | list[str], timeout: float) -> GhResult:
        del timeout
        raw_args = tuple(argv[argv.index("api") + 1 :])
        calls.append(raw_args)
        api_args = raw_args[2:] if raw_args[:1] == ("--cache",) else raw_args
        if api_args == ("user",):
            return GhResult(0, json.dumps({"login": "maxharris1"}), "")
        if api_args == ("--paginate", "repos/owner/repo/issues/4874/labels?per_page=100"):
            return GhResult(0, json.dumps([{"name": name} for name in parent_labels]), "")
        if len(api_args) == 2 and api_args[0] == "--paginate" and api_args[1].startswith("repos/owner/repo/issues?state=all&since="):
            return GhResult(0, json.dumps(list(filed.values())), "")
        if api_args[:3] == ("-X", "POST", "repos/owner/repo/issues"):
            if fail_second_create[0] and len(filed) == 1:
                fail_second_create[0] = False
                return GhResult(1, "", "gh: HTTP 502")
            fields: dict[str, list[str]] = {}
            for index, part in enumerate(api_args):
                if part == "-f" and index + 1 < len(api_args):
                    key, _, value = api_args[index + 1].partition("=")
                    fields.setdefault(key, []).append(value)
            number = next_number[0]
            next_number[0] += 1
            filed[number] = {
                "number": number,
                "title": fields["title"][0],
                "body": fields["body"][0],
                "labels": [{"name": name} for name in fields.get("labels[]", [])],
                "user": {"login": "maxharris1"},
            }
            return GhResult(0, json.dumps({"number": number}), "")
        if api_args == ("--paginate", "repos/owner/repo/issues/42/comments?per_page=100"):
            return GhResult(0, "[]", "")
        if api_args[:3] == ("-X", "POST", "repos/owner/repo/issues/42/comments"):
            return GhResult(0, json.dumps({"id": 900}), "")
        if api_args == ("repos/owner/repo/pulls/42",):
            return GhResult(0, json.dumps({"state": "open", "merged": False}), "")
        if api_args[:3] == ("-X", "PATCH", "repos/owner/repo/pulls/42"):
            return GhResult(0, json.dumps({"state": "closed"}), "")
        if api_args == ("--paginate", "repos/owner/repo/issues/42/labels?per_page=100"):
            return GhResult(0, "[]", "")
        if api_args[:3] == ("-X", "POST", "repos/owner/repo/issues/42/labels"):
            return GhResult(0, "[]", "")
        raise AssertionError(f"unexpected gh call: {api_args}")

    actions = GitHubReviewActions(runner=runner, cache_ttl="60s")
    flow = LabeledSplitFlow(tmp_path, parent_number=4874)
    flow.dispatcher.review_actions = actions

    assert flow.plan("500", "ac=met", estimated(300, SPLIT_BODY)) == "auto-split"
    assert list(filed) == [5013]
    assert [item["name"] for item in filed[5013]["labels"]] == ["factory:ready", "priority:p1", "factory:v2"]
    assert flow.state()["workflow_state"] == "plan-check"

    filed[5013]["labels"] = [{"name": "factory:ready"}, {"name": "priority:p0"}, {"name": "factory:v2"}]
    parent_labels[:] = ["factory:ready", "priority:p2", "factory:v2"]

    flow.poll()
    assert list(filed) == [5013, 5014]
    assert [item["name"] for item in filed[5013]["labels"]] == ["factory:ready", "priority:p0", "factory:v2"]
    assert [item["name"] for item in filed[5014]["labels"]] == ["factory:ready", "priority:p2", "factory:v2"]
    assert flow.state()["workflow_state"] == "abandoned"

    issue_posts = [call for call in calls if call[:3] == ("-X", "POST", "repos/owner/repo/issues")]
    assert len(issue_posts) == 3
    child_label_writes = [
        call for call in calls
        if any(f"/issues/{n}/labels" in arg for n in (5013, 5014, 4874) for arg in call)
        and "-X" in call
    ]
    assert child_label_writes == []
    label_reads = [call for call in calls if any("issues/4874/labels" in arg for arg in call)]
    assert len(label_reads) == 2
    assert all("--cache" not in call for call in label_reads)

    created = actions.file_repo_issue(
        "owner/repo",
        "Dedup check",
        "body\n\n<!-- dedup-marker -->",
        ("factory:ready", "Factory:Ready", "priority:p1", "PRIORITY:P1", "factory:v2"),
        "<!-- dedup-marker -->",
        10_000.0,
    )
    assert [item["name"] for item in filed[created]["labels"]] == ["factory:ready", "priority:p1", "factory:v2"]


class QaPathSplitFlow(SplitFlow):
    def __init__(
        self,
        tmp_path: Path,
        *,
        issue_body: str | None,
        qa_plan_obj: QaPlan | None = None,
        brief_body: str | None = None,
        qa_paths: tuple[str, ...] = ("lib/dashboard_static/**",),
        qa_verify: str | None = "verify-factory",
    ) -> None:
        self.parent_body = issue_body
        self.qa_plan = qa_plan_obj
        self.brief_body = brief_body
        super().__init__(tmp_path)
        if qa_verify is not None or qa_paths:
            self.factory = replace(
                self.factory,
                qa=replace(qa_config(gate="block", paths=qa_paths), verify=qa_verify),
            )
        self.actions = RecordingActions()
        self.dispatcher.review_actions = self.actions

    def snapshot(self) -> TrackedTicket:
        ticket = super().snapshot()
        brief_comment = ticket.brief_comment
        assert brief_comment is not None
        body = brief_comment.body if self.brief_body is None else self.brief_body
        if self.qa_plan is not None:
            body = f"{body}\n\n" + "\n".join(self.qa_plan.render()) + "\n"
        return replace(
            ticket,
            brief_comment=replace(brief_comment, body=body),
            issue_body=self.parent_body,
        )


def test_qa_split_refuses_ui_part_without_qa_criterion_and_recovers_on_round_2(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    parent_body = (
        "Risk: high\nPlan first: yes\nDepends on: none\n"
        f"Features: {REPLAY_JOURNEY}\n"
        "Touches: lib/dashboard_static/js/a.js, lib/dashboard_static/js/x.js\n\n"
        "## Acceptance criteria\n"
        f"- qa({REPLAY_JOURNEY}): {REPLAY_TEXT}\n"
        "- Render x widget in `lib/dashboard_static/js/x.js`.\n"
    )
    plan_obj = _qa_plan(
        (Journey(REPLAY_JOURNEY),),
        (QaCheck("ac-1", (REPLAY_JOURNEY,), REPLAY_TEXT),),
    )
    flow = QaPathSplitFlow(tmp_path, issue_body=parent_body, qa_plan_obj=plan_obj)
    bad_split = (
        "## Proposed split\n\n"
        "### Replay lane\n"
        f"- ac-1: qa({REPLAY_JOURNEY}): {REPLAY_TEXT}\n"
        "Touches: lib/dashboard_static/js/a.js\n"
        "Depends on: none\nEstimate: 150\n\n"
        "### X widget\n"
        "- ac-2: Render x widget in `lib/dashboard_static/js/x.js`.\n"
        "Touches: lib/dashboard_static/js/x.js\n"
        "Depends on: part 1\nEstimate: 150\n"
    )

    assert flow.plan("500", "ac=met", estimated(300, bad_split)) == "queued-plan-gap"
    assert flow.state()["workflow_state"] == "planning"
    _no_tracker_writes(flow)
    assert "auto-split rejected: qa-missing: part 2 touches qa paths and has no qa criterion" in capsys.readouterr().err

    second = flow.claim("plan")
    assert json.loads(second.request.detail)["unmapped"] == "qa-split 2"
    brief = render_brief(second, bot="claude-bot", factory_root=FACTORY_ROOT, context=None)
    assert "The first plan's split was refused: part 2 touches qa paths and has no qa criterion." in brief

    flow.queue.finish(second.id, owner="claude", handoff_comment_id="600")
    fixed_split = (
        "## Proposed split\n\n"
        "### Replay lane\n"
        f"- ac-1: qa({REPLAY_JOURNEY}): {REPLAY_TEXT}\n"
        "Touches: lib/dashboard_static/js/a.js\n"
        "Depends on: none\nEstimate: 150\n\n"
        "### X widget\n"
        "- ac-2: qa: Open the drawer, select lane 1, and verify the x widget renders.\n"
        "Touches: lib/dashboard_static/js/x.js\n"
        "Depends on: part 1\nEstimate: 150\n"
    )
    assert flow.say("600", plan_header("ac=met", 2) + estimated(300, fixed_split), "claude-login") == "auto-split"
    assert list(flow.actions.issues) == [300, 301]
    _, second_body, _ = flow.actions.issues[301]
    assert f"Features: {REPLAY_JOURNEY}\n" in second_body
    assert parse_intake(second_body, ("factory:ready",)).defects == ()


def test_qa_split_refuses_prose_ui_parts_names_all_offenders_and_sticks_on_round_2(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    parent_body = (
        "Risk: high\nPlan first: yes\nDepends on: none\n"
        f"Features: {REPLAY_JOURNEY}\n\n"
        "## Acceptance criteria\n"
        f"- qa({REPLAY_JOURNEY}): {REPLAY_TEXT}\n"
        "- Update `lib/dashboard_static/js/x.js`.\n"
        "- Update `lib/dashboard_static/js/y.js`.\n"
    )
    plan_obj = _qa_plan(
        (Journey(REPLAY_JOURNEY),),
        (QaCheck("ac-1", (REPLAY_JOURNEY,), REPLAY_TEXT),),
    )
    flow = QaPathSplitFlow(tmp_path, issue_body=parent_body, qa_plan_obj=plan_obj)
    bad_split = (
        "## Proposed split\n\n"
        "### Replay lane\n"
        f"- ac-1: qa({REPLAY_JOURNEY}): {REPLAY_TEXT}\n"
        "Depends on: none\nEstimate: 120\n\n"
        "### X widget\n"
        "- ac-2: Update `lib/dashboard_static/js/x.js`.\n"
        "Depends on: part 1\nEstimate: 100\n\n"
        "### Y widget\n"
        "- ac-3: Update `lib/dashboard_static/js/y.js`.\n"
        "Depends on: part 2\nEstimate: 100\n"
    )

    assert flow.plan("500", "ac=met", estimated(320, bad_split)) == "queued-plan-gap"
    _no_tracker_writes(flow)
    err = capsys.readouterr().err
    expected_reasons = (
        "part 2 touches qa paths and has no qa criterion; "
        "part 3 touches qa paths and has no qa criterion"
    )
    assert f"auto-split rejected: qa-missing: {expected_reasons}" in err

    second = flow.claim("plan")
    assert json.loads(second.request.detail)["unmapped"] == "qa-split 2,3"
    brief = render_brief(second, bot="claude-bot", factory_root=FACTORY_ROOT, context=None)
    assert f"The first plan's split was refused: {expected_reasons}." in brief

    flow.queue.finish(second.id, owner="claude", handoff_comment_id="600")
    assert flow.say("600", plan_header("ac=met", 2) + estimated(320, bad_split), "claude-login") == "stuck-plan-gaps"
    assert flow.state()["workflow_state"] == "stuck"
    _no_tracker_writes(flow)


def test_qa_split_accepts_direct_ui_part_with_qa_and_body_from_brief_comment(tmp_path: Path) -> None:
    ticket_body = (
        "Risk: high\nPlan first: yes\nDepends on: none\n"
        f"Features: {REPLAY_JOURNEY}\n\n"
        "## Acceptance criteria\n"
        f"- qa({REPLAY_JOURNEY}): {REPLAY_TEXT}\n"
        "- Render x widget in `lib/dashboard_static/js/x.js`.\n"
    )
    brief_body = (
        "<!-- orch:v1 kind=brief from=grok-bot role=orchestrator risk=high -->\n"
        "**Brief for #42: Replay**\n\n"
        "### Ticket\n"
        "```\n"
        f"{ticket_body}"
        "```\n"
    )
    plan_obj = _qa_plan(
        (Journey(REPLAY_JOURNEY),),
        (QaCheck("ac-1", (REPLAY_JOURNEY,), REPLAY_TEXT),),
    )
    flow = QaPathSplitFlow(tmp_path, issue_body=None, brief_body=brief_body, qa_plan_obj=plan_obj)
    split_plan = (
        "## Proposed split\n\n"
        "### Replay lane\n"
        f"- ac-1: qa({REPLAY_JOURNEY}): {REPLAY_TEXT}\n"
        "Depends on: none\nEstimate: 150\n\n"
        "### X widget\n"
        "- ac-2: qa: Open the drawer for `lib/dashboard_static/js/x.js` and verify the x widget renders.\n"
        "Depends on: part 1\nEstimate: 150\n"
    )

    assert flow.plan("500", "ac=met", estimated(300, split_plan)) == "auto-split"
    assert list(flow.actions.issues) == [300, 301]
    _, second_body, _ = flow.actions.issues[301]
    assert f"Features: {REPLAY_JOURNEY}\n" in second_body
    assert parse_intake(second_body, ("factory:ready",)).defects == ()


def test_qa_split_exempts_non_qa_paths_and_read_only_mentions(tmp_path: Path) -> None:
    parent_body = (
        "Risk: high\nPlan first: yes\nDepends on: none\n"
        f"Features: {REPLAY_JOURNEY}\n\n"
        "## Acceptance criteria\n"
        f"- qa({REPLAY_JOURNEY}): {REPLAY_TEXT}\n"
        "- Emit counters in `lib/telemetry.py` and `tests/test_telemetry.py`.\n"
    )
    plan_obj = _qa_plan(
        (Journey(REPLAY_JOURNEY),),
        (QaCheck("ac-1", (REPLAY_JOURNEY,), REPLAY_TEXT),),
    )
    flow = QaPathSplitFlow(tmp_path, issue_body=parent_body, qa_plan_obj=plan_obj)
    split_plan = (
        "## Proposed split\n\n"
        "### Replay lane\n"
        f"- ac-1: qa({REPLAY_JOURNEY}): {REPLAY_TEXT}\n"
        "Touches: lib/dashboard_static/js/a.js\n"
        "Depends on: none\nEstimate: 150\n\n"
        "### Telemetry\n"
        "- ac-2: Emit counters in `lib/telemetry.py` and `tests/test_telemetry.py`.\n"
        "Touches: lib/telemetry.py, tests/test_telemetry.py\n"
        "Depends on: part 1\nEstimate: 150\n"
    )

    assert flow.plan("500", "ac=met", estimated(300, split_plan)) == "auto-split"
    assert list(flow.actions.issues) == [300, 301]
    _, second_body, _ = flow.actions.issues[301]
    assert "Features:" not in second_body
    assert parse_intake(second_body, ("factory:ready",)).defects == ()

    dir_parts = split_parts(
        "## Proposed split\n\n"
        "### UI dir\n"
        "- ac-1: Update dashboard assets.\n"
        "Touches: lib/dashboard_static/\n"
        "Estimate: 100\n\n"
        "### Read only\n"
        "- ac-2: Read from `lib/dashboard_static/js/x.js` and update `lib/telemetry.py`.\n"
        "Estimate: 100\n"
    )
    assert missing_qa_parts(dir_parts, ("lib/dashboard_static/**",)) == (1,)
    assert missing_qa_parts(dir_parts, ()) == ()


def test_qa_split_brief_rule_and_unmapped_validation() -> None:
    from lib.brief.common import _unmapped_ok
    from tests.regenerate_brief_snapshots import _job

    with_qa_brief = (
        "**Brief for #42: Dashboard**\n\n"
        + "\n".join(
            _qa_plan(
                (Journey(REPLAY_JOURNEY),),
                (QaCheck("ac-1", (REPLAY_JOURNEY,), REPLAY_TEXT),),
            ).render()
        )
        + "\n"
    )
    qa_no_checks_brief = (
        "**Brief for #42: Dashboard**\n\n"
        + "\n".join(_qa_plan((Journey(REPLAY_JOURNEY),), ()).render())
        + "\n"
    )
    plain_brief = "**Brief for #42: Backend**\n\n### Ticket\n```\n## Acceptance criteria\n- ac-1: Done.\n```\n"

    def render_plan(brief_text: str, extra: dict[str, object] | None = None) -> str:
        detail: dict[str, object] = {"brief_text": brief_text, "brief_url": "https://github.com/o/r/pull/42#issuecomment-1"}
        if extra:
            detail.update(extra)
        return render_brief(
            _job("plan", "claude", 1, None, detail),
            bot="claude-bot",
            context=None,
            factory_root=FACTORY_ROOT,
        )

    qa_rendered = render_plan(with_qa_brief)
    assert "Every part whose write set matches `qa.paths` must carry at least one `qa:` criterion" in qa_rendered
    assert "one of the parent's `qa:` criteria" in qa_rendered
    assert "standalone `qa:` criterion" in qa_rendered
    assert "where to go, what to do and what must be seen, drivable with the journey's fixtures" in qa_rendered

    assert "Every part whose write set matches `qa.paths`" not in render_plan(plain_brief)
    assert "Every part whose write set matches `qa.paths`" not in render_plan(qa_no_checks_brief)

    assert _unmapped_ok("qa-split 2")
    assert _unmapped_ok("qa-split 1,2,10")
    for bad in ("qa-split ", "qa-split 0", "qa-split 2,0", "qa-split 2, 3", "qa-split 2; rm -rf", "qa-split 2\n"):
        assert not _unmapped_ok(bad), bad
        round2 = render_plan(with_qa_brief, {"plan_round": 2, "unmapped": bad})
        assert "The first plan's split was refused:" not in round2


def test_qa_split_leaves_non_features_zero_qa_and_no_verify_parents_unchanged(tmp_path: Path) -> None:
    split_plan = (
        "## Proposed split\n\n"
        "### Part 1\n"
        "- ac-1: First change in `lib/dashboard_static/js/a.js`.\n"
        "Depends on: none\nEstimate: 150\n\n"
        "### Part 2\n"
        "- ac-2: Second change in `lib/dashboard_static/js/x.js`.\n"
        "Depends on: part 1\nEstimate: 150\n"
    )

    no_features = QaPathSplitFlow(
        tmp_path / "no-features",
        issue_body=(
            "Risk: high\nPlan first: yes\nDepends on: none\n\n"
            "## Acceptance criteria\n- First.\n- Second.\n"
        ),
    )
    assert no_features.plan("500", "ac=met", estimated(300, split_plan)) == "auto-split"
    assert list(no_features.actions.issues) == [300, 301]

    zero_qa = QaPathSplitFlow(
        tmp_path / "zero-qa",
        issue_body=(
            "Risk: high\nPlan first: yes\nDepends on: none\n"
            f"Features: {REPLAY_JOURNEY}\n\n"
            "## Acceptance criteria\n- First.\n- Second.\n"
        ),
        qa_plan_obj=_qa_plan((Journey(REPLAY_JOURNEY),), ()),
    )
    assert zero_qa.plan("500", "ac=met", estimated(300, split_plan)) == "auto-split"
    assert list(zero_qa.actions.issues) == [300, 301]

    no_verify_parent = (
        "Risk: high\nPlan first: yes\nDepends on: none\n"
        f"Features: {REPLAY_JOURNEY}\n\n"
        "## Acceptance criteria\n"
        f"- qa({REPLAY_JOURNEY}): {REPLAY_TEXT}\n"
        "- Second change in `lib/dashboard_static/js/x.js`.\n"
    )
    no_verify_split = (
        "## Proposed split\n\n"
        "### Part 1\n"
        f"- ac-1: qa({REPLAY_JOURNEY}): {REPLAY_TEXT}\n"
        "Depends on: none\nEstimate: 150\n\n"
        "### Part 2\n"
        "- ac-2: Second change in `lib/dashboard_static/js/x.js`.\n"
        "Depends on: part 1\nEstimate: 150\n"
    )
    no_verify = QaPathSplitFlow(
        tmp_path / "no-verify",
        issue_body=no_verify_parent,
        qa_plan_obj=_qa_plan((Journey(REPLAY_JOURNEY),), (QaCheck("ac-1", (REPLAY_JOURNEY,), REPLAY_TEXT),)),
        qa_verify=None,
    )
    assert no_verify.plan("500", "ac=met", estimated(300, no_verify_split)) == "auto-split"
    assert list(no_verify.actions.issues) == [300, 301]


def test_qa_split_refuses_part_naming_qa_path_only_in_goal(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    parent_body = (
        "Risk: high\nPlan first: yes\nDepends on: none\n"
        f"Features: {REPLAY_JOURNEY}\n\n"
        "## Acceptance criteria\n"
        f"- qa({REPLAY_JOURNEY}): {REPLAY_TEXT}\n"
        "- Update the drawer.\n"
    )
    plan_obj = _qa_plan(
        (Journey(REPLAY_JOURNEY),),
        (QaCheck("ac-1", (REPLAY_JOURNEY,), REPLAY_TEXT),),
    )
    flow = QaPathSplitFlow(tmp_path / "goal-write", issue_body=parent_body, qa_plan_obj=plan_obj)
    bad_split = _two_part_plan(
        f"- ac-1: qa({REPLAY_JOURNEY}): {REPLAY_TEXT}",
        "Goal: Update lib/dashboard_static/js/x.js.\n- ac-2: Update the drawer.",
    )

    assert flow.plan("500", "ac=met", estimated(300, bad_split)) == "queued-plan-gap"
    _no_tracker_writes(flow)
    assert "auto-split rejected: qa-missing: part 2 touches qa paths and has no qa criterion" in capsys.readouterr().err
    second = flow.claim("plan")
    assert json.loads(second.request.detail)["unmapped"] == "qa-split 2"

    ro_flow = QaPathSplitFlow(tmp_path / "goal-readonly", issue_body=parent_body, qa_plan_obj=plan_obj)
    ro_split = _two_part_plan(
        f"- ac-1: qa({REPLAY_JOURNEY}): {REPLAY_TEXT}",
        "Goal: Read from lib/dashboard_static/js/x.js and update lib/telemetry.py.\n- ac-2: Emit telemetry.",
    )
    assert ro_flow.plan("500", "ac=met", estimated(300, ro_split)) == "auto-split"
    assert list(ro_flow.actions.issues) == [300, 301]


def test_qa_split_checks_missing_qa_parts_before_unowned_while_preserving_ownership(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    parent_body = (
        "Risk: high\nPlan first: yes\nDepends on: none\n"
        f"Features: {REPLAY_JOURNEY}\n\n"
        "## Acceptance criteria\n"
        f"- qa({REPLAY_JOURNEY}): {REPLAY_TEXT}\n"
        "- Update the drawer.\n"
    )
    plan_obj = _qa_plan(
        (Journey(REPLAY_JOURNEY),),
        (QaCheck("ac-1", (REPLAY_JOURNEY,), REPLAY_TEXT),),
    )

    flow = QaPathSplitFlow(tmp_path / "both-broken", issue_body=parent_body, qa_plan_obj=plan_obj)
    untagged_ui = _two_part_plan(
        f"- ac-1: {REPLAY_TEXT}",
        "- ac-2: Update the drawer.\nTouches: lib/dashboard_static/js/x.js",
    )
    assert flow.plan("500", "ac=met", estimated(300, untagged_ui)) == "queued-plan-gap"
    _no_tracker_writes(flow)
    assert "auto-split rejected: qa-missing: part 2 touches qa paths and has no qa criterion" in capsys.readouterr().err
    second = flow.claim("plan")
    assert json.loads(second.request.detail)["unmapped"] == "qa-split 2"

    unowned_flow = QaPathSplitFlow(tmp_path / "only-unowned", issue_body=parent_body, qa_plan_obj=plan_obj)
    unowned_only = _two_part_plan(
        f"- ac-1: {REPLAY_TEXT}",
        "- ac-2: Emit counters in `lib/telemetry.py`.\nTouches: lib/telemetry.py",
    )
    assert unowned_flow.plan("500", "ac=met", estimated(300, unowned_only)) == "waiting-max-size"
    assert unowned_flow.state()["workflow_state"] == "waiting-max"
    assert unowned_flow.actions.issues == {}
    assert f"qa-unowned: ac-1 [{REPLAY_JOURNEY}]: {REPLAY_TEXT}" in capsys.readouterr().err


def test_qa_split_brief_rule_matches_intake_fallback_for_formatted_criteria_heading(tmp_path: Path) -> None:
    from lib.evidence.criteria import numbered
    from lib.factory_md import parse_factory_context
    from lib.feeder.template import IntakeIssue, _brief
    from lib.journeys import qa_plan
    from tests.regenerate_brief_snapshots import FACTORY_MD, _job

    body_fmt = (
        "Risk: high\nPlan first: yes\nDepends on: none\n"
        f"Features: {REPLAY_JOURNEY}\n\n"
        "## **Acceptance criteria**\n"
        f"- qa({REPLAY_JOURNEY}): {REPLAY_TEXT}\n"
        "- Update `lib/dashboard_static/js/x.js`.\n"
    )
    intake = parse_intake(body_fmt, ())
    assert len(intake.qa_criteria) == 1
    assert intake.defects == ()
    qp = qa_plan("verify-factory", "a" * 40, intake.journeys, ((c.id, c.text) for c in numbered(body_fmt)))
    assert qp.checks == ()

    ctx, _ = parse_factory_context(FACTORY_MD)
    issue = IntakeIssue(
        repo="owner/repo",
        tracker="github",
        key="42",
        title="Drawer replay",
        body=body_fmt,
        labels=("factory:ready",),
        created_at=0.0,
        applied_by="maxharris1",
        url="https://github.com/owner/repo/issues/42",
    )
    brief_text = _brief(
        issue,
        ctx,
        number=42,
        branch="factory/issue-42",
        base="dev",
        risk="high",
        state="planning",
        visible=False,
        template=intake,
        qa=qp,
    )
    rendered = render_brief(
        _job("plan", "claude", 1, None, {"brief_text": brief_text, "brief_url": "https://github.com/o/r/pull/42#issuecomment-1"}),
        bot="claude-bot",
        context=None,
        factory_root=FACTORY_ROOT,
    )
    assert "Every part whose write set matches `qa.paths` must carry at least one `qa:` criterion" in rendered

    flow = QaPathSplitFlow(tmp_path, issue_body=body_fmt, qa_plan_obj=qp)
    split = _two_part_plan(
        f"- ac-1: qa({REPLAY_JOURNEY}): {REPLAY_TEXT}",
        "- ac-2: Update `lib/dashboard_static/js/x.js`.",
    )
    assert flow.plan("500", "ac=met", estimated(300, split)) == "queued-plan-gap"

    body_no_qa = body_fmt.replace(f"- qa({REPLAY_JOURNEY}): {REPLAY_TEXT}", f"- {REPLAY_TEXT}")
    intake_no_qa = parse_intake(body_no_qa, ())
    qp_no_qa = qa_plan("verify-factory", "a" * 40, intake_no_qa.journeys, ())
    brief_no_qa = _brief(
        replace(issue, body=body_no_qa),
        ctx,
        number=42,
        branch="factory/issue-42",
        base="dev",
        risk="high",
        state="planning",
        visible=False,
        template=intake_no_qa,
        qa=qp_no_qa,
    )
    rendered_no_qa = render_brief(
        _job("plan", "claude", 1, None, {"brief_text": brief_no_qa, "brief_url": "https://github.com/o/r/pull/42#issuecomment-1"}),
        bot="claude-bot",
        context=None,
        factory_root=FACTORY_ROOT,
    )
    assert "Every part whose write set matches `qa.paths`" not in rendered_no_qa


def test_non_qa_parent_retains_write_set_without_goal_inference(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    parent_body = (
        "Risk: high\nPlan first: yes\nDepends on: none\n"
        "Touches: lib/telemetry.py, tests/test_telemetry.py\n\n"
        "## Acceptance criteria\n"
        "- Count jobs.\n"
        "- Check job counts.\n"
    )
    goal_only_plan = _two_part_plan(
        "- ac-1: Count jobs.\nTouches: lib/telemetry.py",
        "Goal: Update tests/test_telemetry.py.\n- ac-2: Check job counts.",
    )

    flow = DesignSplitFlow(tmp_path / "no-features-missing", issue_body=parent_body)
    assert flow.plan("500", "ac=met", estimated(300, goal_only_plan)) == "waiting-max-size"
    assert flow.actions.issues == {}
    assert "missing-write-paths: part 2" in capsys.readouterr().err

    extra_goal_plan = _two_part_plan(
        "- ac-1: Count jobs.\nTouches: lib/telemetry.py",
        "Goal: Update lib/telemetry.py.\n- ac-2: Check job counts in tests/test_telemetry.py.",
    )
    extra_flow = DesignSplitFlow(tmp_path / "no-features-extra-goal", issue_body=parent_body)
    assert extra_flow.plan("500", "ac=met", estimated(300, extra_goal_plan)) == "auto-split"
    assert list(extra_flow.actions.issues) == [300, 301]
    _, second_body, _ = extra_flow.actions.issues[301]
    assert parse_gate_lines(second_body, "owner/repo").touches == frozenset({"tests/test_telemetry.py"})

    zero_qa_body = (
        "Risk: high\nPlan first: yes\nDepends on: none\n"
        f"Features: {REPLAY_JOURNEY}\n"
        "Touches: lib/telemetry.py, tests/test_telemetry.py\n\n"
        "## Acceptance criteria\n"
        "- Count jobs.\n"
        "- Check job counts.\n"
    )
    zero_qa_flow = QaPathSplitFlow(
        tmp_path / "zero-qa-missing",
        issue_body=zero_qa_body,
        qa_plan_obj=_qa_plan((Journey(REPLAY_JOURNEY),), ()),
    )
    assert zero_qa_flow.plan("500", "ac=met", estimated(300, goal_only_plan)) == "waiting-max-size"
    assert zero_qa_flow.actions.issues == {}
    assert "missing-write-paths: part 2" in capsys.readouterr().err

    parts = split_parts(goal_only_plan)
    _, direct_body = split_issue(
        "42",
        "https://github.com/owner/repo/pull/42#issuecomment-500",
        "500",
        2,
        parts[1],
        "high",
        (300,),
        touches=("lib/telemetry.py", "tests/test_telemetry.py"),
    )
    assert parse_gate_lines(direct_body, "owner/repo").touches == frozenset()

    qa_touches_parent = (
        "Risk: high\nPlan first: yes\nDepends on: none\n"
        f"Features: {REPLAY_JOURNEY}\n"
        "Touches: lib/dashboard_static/**, lib/telemetry.py\n\n"
        "## Acceptance criteria\n"
        f"- qa({REPLAY_JOURNEY}): {REPLAY_TEXT}\n"
        "- Emit counters in `lib/telemetry.py`.\n"
    )
    qa_touches_flow = QaPathSplitFlow(
        tmp_path / "qa-touches-goal",
        issue_body=qa_touches_parent,
        qa_plan_obj=_qa_plan((Journey(REPLAY_JOURNEY),), (QaCheck("ac-1", (REPLAY_JOURNEY,), REPLAY_TEXT),)),
    )
    qa_goal_split = _two_part_plan(
        f"- ac-1: qa({REPLAY_JOURNEY}): {REPLAY_TEXT}\nTouches: lib/dashboard_static/js/a.js",
        "Goal: Update lib/dashboard_static/js/x.js.\n- ac-2: Emit counters in `lib/telemetry.py`.",
    )
    assert qa_touches_flow.plan("500", "ac=met", estimated(300, qa_goal_split)) == "queued-plan-gap"
    _no_tracker_writes(qa_touches_flow)
    assert "auto-split rejected: qa-missing: part 2 touches qa paths and has no qa criterion" in capsys.readouterr().err
    second = qa_touches_flow.claim("plan")
    assert json.loads(second.request.detail)["unmapped"] == "qa-split 2"
