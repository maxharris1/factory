"""lib/max_actions.py and the comments deploy/factory-dashboard-http.py posts
for those actions (#822). The server is one standard-library file and keeps
its own copy of the action table; these tests hold the two together and
replay the server's bodies through the real dispatcher as maxharris1."""

import ast
import importlib.util
from datetime import datetime, timezone
from pathlib import Path

import pytest

from lib.dashboard import collect_snapshot
from lib.dispatch.verdict.repeat import STOP_OPTIONS
from lib.dispatcher import Dispatcher
from lib.handoff import parse_comment
from lib.max_actions import ACTIONS, applicable, may_hand_off, wait_of
from lib.orch_yml import Approvals
from lib.queue import SQLiteJobQueue
from tests.test_dashboard import NOW, add_job, add_ticket, make_db
from tests.test_dispatcher import (
    QUESTIONS,
    RETRY_HEAD,
    TRUSTED_LOGINS,
    FakeGrokDelivery,
    FakeReviewActions,
    RaisingGrokDelivery,
    comment,
    fail_twice_through_t6,
    handled_outcome,
    job_count,
    seed_builder_job,
    seed_review_job,
    seed_state,
    ticket,
    ticket_row,
    workflow_state,
)
from tests.test_repeat import (
    MAX,
    assert_rereviewed,
    capped_stop,
    decisions,
    repeat_stop,
    stalled_stop,
    unsat_stop,
    work,
)

ROOT = Path(__file__).resolve().parents[1]
SERVER_PATH = ROOT / "deploy" / "factory-dashboard-http.py"
spec = importlib.util.spec_from_file_location("factory_dashboard_http_actions", SERVER_PATH)
assert spec is not None and spec.loader is not None
server = importlib.util.module_from_spec(spec)
spec.loader.exec_module(server)

HEAD = "a" * 40
AT = datetime(2026, 11, 18, 20, 4, tzinfo=timezone.utc)


PAUSED_BUILD = {"paused_action": "build"}


@pytest.mark.parametrize("state,stuck,facts,paused,actions", [
    ("awaiting-ok", False, {"approve_comment_id": "5"}, {}, ["ok", "close", "hand-off"]),
    ("waiting-max", False, {"parked_outcome": "waiting-max-size", "question_id": "7"}, PAUSED_BUILD,
     ["approve-plan", "split", "close", "hand-off"]),
    ("waiting-max", False, {"parked_outcome": "waiting-max-repeat"}, {"paused_action": "fix"},
     ["another-round", "overrule", "split-stop", "close", "hand-off"]),
    ("waiting-max", False, {"parked_outcome": "waiting-max-repeat"}, {"paused_action": "fix", "running": True},
     ["another-round", "close"]),
    ("waiting-max", False, {"parked_outcome": "waiting-max-unsat"}, {"paused_action": "review"},
     ["another-round", "split-stop", "close", "hand-off"]),
    ("waiting-max", False, {"parked_outcome": "waiting-max-unsat"}, {"paused_action": "review", "running": True},
     ["another-round", "close"]),
    ("waiting-max", False, {"question_id": "7"}, PAUSED_BUILD, ["answer", "close", "hand-off"]),
    ("waiting-max", False, {"question_id": "7"}, {"paused_action": "clarify"}, ["answer", "close"]),
    ("waiting-max", False, {"question_id": "7"}, {}, ["answer", "close"]),
    ("capped", False, {}, {}, ["another-round", "overrule", "split-stop", "close", "hand-off"]),
    ("capped", False, {}, {"running": True}, ["another-round", "close"]),
    ("blocked", False, {}, {}, ["resume", "close", "hand-off"]),
    ("fixing", True, {"stuck_reason": "job-failed-2"}, {}, ["retry", "close", "hand-off"]),
    ("building", True, {"stuck_reason": "ci-red-3"}, {}, ["retry", "close", "hand-off"]),
    ("waiting-max", True, {"stuck_reason": "job-failed-2"}, PAUSED_BUILD, ["retry", "close", "hand-off"]),
    ("questions", True, {"stuck_reason": "job-failed-2"}, {}, ["retry", "close"]),
    ("waiting-external", False, {}, {}, ["close", "hand-off"]),
    ("awaiting-ok", False, {"approve_comment_id": "5"}, {"running": True}, ["ok", "close"]),
    ("merge-queue", False, {"approve_comment_id": "5", "queue_hold_head": HEAD}, {}, ["ok", "close"]),
    ("merge-queue", False, {"approve_comment_id": "5"}, {}, []),
    ("fixing", True, {"stuck_reason": "job-failed-2"}, {"running": True}, ["retry", "close"]),
    ("building", False, {}, {}, []),
])
def test_each_waiting_state_offers_exactly_its_actions(state, stuck, facts, paused, actions) -> None:
    running = paused.get("running", False)
    hand_off = may_hand_off(state, stuck, paused.get("paused_action"), running)
    assert applicable(wait_of(state, stuck, **facts), hand_off=hand_off, running=running) == actions


def test_the_server_knows_exactly_the_action_names() -> None:
    assert set(server.ACTIONS) == set(ACTIONS)


def test_the_server_binds_the_same_actions_to_a_head() -> None:
    assert {name for name, item in server.ACTIONS.items() if item.head_bound} == {
        name for name, item in ACTIONS.items() if item.head_bound
    }


GO = {"kind": "go", "from": "approver", "role": "approver", "state": "building"}
ANSWERS = {"kind": "answers", "from": "approver", "role": "approver"}
CLOSE = {**ANSWERS, "state": "abandoned"}


def body(action: str, words: str = "Ship it.", *, repo: str = "owner/repo",
         ticket_id: str = "42", number: int = 42, head: str | None = None,
         plan_comment_id: str | None = None) -> str:
    spec = server.ACTIONS[action]
    facts = server.ActFacts(repo, ticket_id, number, head, plan_comment_id,
                            server.words_block(words, AT, spec.option))
    return spec.body(facts)


@pytest.mark.parametrize("action,fields", [
    ("ok", {"kind": "ok", "head": HEAD}),
    ("approve-plan", GO),
    ("split", CLOSE),
    ("another-round", GO),
    ("overrule", GO),
    ("split-stop", CLOSE),
    ("answer", ANSWERS),
    ("retry", {"kind": "retry", "from": "approver", "role": "approver"}),
    ("resume", GO),
    ("close", CLOSE),
    ("hand-off", {**ANSWERS, "state": "handed-off"}),
])
def test_each_body_parses_to_its_header(action: str, fields: dict) -> None:
    assert parse_comment(body(action, head=HEAD, plan_comment_id="9")).as_dict() == fields


STOP_FOR_WHY = {
    "repeat-stop": ("repeat",),
    "capped": ("capped", "stalled"),
    "unsat": ("unsat",),
}


def test_each_server_option_matches_the_action_label_and_stop_options() -> None:
    assert {name for name, spec in server.ACTIONS.items() if spec.option is not None} == {
        "overrule", "split-stop",
    }
    for name, spec in server.ACTIONS.items():
        if spec.option is None:
            continue
        assert spec.option == ACTIONS[name].label
        for why in ACTIONS[name].applies:
            for stop in STOP_FOR_WHY[why]:
                assert spec.option in {option.name for option in STOP_OPTIONS[stop]}


def test_the_server_reaches_the_dispatcher_database_only_through_direct_mode() -> None:
    tree = ast.parse(SERVER_PATH.read_text(encoding="utf-8"))
    owners = {id(node): owner.name for owner in ast.walk(tree) if isinstance(owner, ast.ClassDef)
              for node in ast.walk(owner)}
    imports = [
        (owners.get(id(node)), module)
        for node in ast.walk(tree)
        if isinstance(node, (ast.Import, ast.ImportFrom))
        for module in ([alias.name for alias in node.names] if isinstance(node, ast.Import)
                       else [f"{node.module}.{alias.name}" for alias in node.names])
    ]
    assert not [module for _, module in imports if module.split(".")[0] == "sqlite3"]
    assert [(owner, module) for owner, module in imports if module.split(".")[0] == "lib"] == [
        ("DirectSource", "lib.dashboard_direct"),
    ]


MAX_TRUST = {
    **TRUSTED_LOGINS,
    "github": {**TRUSTED_LOGINS["github"], "maxharris1": frozenset({"grok-bot"})},
}


def max_dispatcher(tmp_path: Path, delivery: FakeGrokDelivery | None = None):
    path = tmp_path / "d.db"
    queue = SQLiteJobQueue(path, clock=lambda: 100.0)
    dispatcher = Dispatcher(path, queue, trusted_logins=MAX_TRUST,
                            review_actions=FakeReviewActions(),
                            grok_delivery=delivery or FakeGrokDelivery(),
                            approvals=Approvals(logins=frozenset({"maxharris1"})))
    return dispatcher, queue


def test_max_closing_from_the_dashboard_abandons_the_ticket(tmp_path: Path) -> None:
    dispatcher, queue = max_dispatcher(tmp_path)
    seed_builder_job(queue)

    dispatcher.process(ticket(comment("close-1", body("close", "Not worth it."),
                                      author="maxharris1", created_at=9)))

    assert (workflow_state(queue), handled_outcome(queue, "close-1")) == (
        "abandoned", "abandoned")


def test_max_handing_off_from_the_dashboard_parks_a_capped_ticket(tmp_path: Path) -> None:
    dispatcher, queue = max_dispatcher(tmp_path)
    seed_state(queue, state="capped")

    dispatcher.process(ticket(comment("hand-off-1", body("hand-off", "I'll QA it myself."),
                                      author="maxharris1", created_at=9)))

    assert (workflow_state(queue), handled_outcome(queue, "hand-off-1")) == (
        "handed-off", "handed-off")


def test_max_splitting_from_the_dashboard_abandons_the_ticket(tmp_path: Path) -> None:
    dispatcher, queue = max_dispatcher(tmp_path)
    seed_builder_job(queue)

    dispatcher.process(ticket(comment("split-1", body("split", plan_comment_id="9"),
                                      author="maxharris1", created_at=9)))

    assert workflow_state(queue) == "abandoned"


def test_max_answering_from_the_dashboard_resumes_a_waiting_question(tmp_path: Path) -> None:
    dispatcher, queue = max_dispatcher(tmp_path)
    seed_review_job(dispatcher, queue, HEAD)
    question = comment("questions-1", QUESTIONS, author="claude-login", created_at=1)
    dispatcher.process(ticket(question, head=HEAD))
    assert workflow_state(queue) == "waiting-max"

    answer = comment("answer-1", body("answer", "Use the house font."),
                     author="maxharris1", created_at=2)
    dispatcher.process(ticket(question, answer, head=HEAD))

    assert handled_outcome(queue, "answer-1") == "resumed-review"
    assert job_count(queue, "review") == 2


def test_max_requeueing_from_the_dashboard_retries_a_failed_job(tmp_path: Path) -> None:
    dispatcher, queue = max_dispatcher(tmp_path, RaisingGrokDelivery(RuntimeError("down")))
    seed_state(queue, state="fixing")
    fail_twice_through_t6(dispatcher, queue, action="fix", head=RETRY_HEAD)
    assert ticket_row(queue)["stuck_reason"] == "job-failed-2"

    retry = comment("retry-1", body("retry", "The runner was down."),
                    author="maxharris1", created_at=50)
    dispatcher.process(ticket(retry, head=RETRY_HEAD))

    assert handled_outcome(queue, "retry-1") == "queued-retry-fix"
    assert (ticket_row(queue)["stuck"], workflow_state(queue)) == (0, "fixing")


@pytest.mark.parametrize(("make", "stopped"), [
    (repeat_stop, 2),
    (capped_stop, 3),
    (stalled_stop, 3),
], ids=["repeat", "capped", "stalled"])
@pytest.mark.parametrize("words", [
    "f-1 is accepted.",
    "Overrule the finding: f-1 is accepted.",
], ids=["plain", "prefixed"])
def test_max_overruling_a_stop_queues_one_review_with_no_round_spent(
    tmp_path: Path, make, stopped: int, words: str
) -> None:
    flow = make(tmp_path)
    before = work(flow)

    assert_rereviewed(flow, before, stopped, body=body("overrule", words))

    assert decisions(flow)[-1]["choice"] == "Overrule the finding: f-1 is accepted."


@pytest.mark.parametrize("make", [repeat_stop, capped_stop, stalled_stop, unsat_stop],
                         ids=["repeat", "capped", "stalled", "unsat"])
@pytest.mark.parametrize("words", [
    "File smaller tickets.",
    "Split: File smaller tickets.",
], ids=["plain", "prefixed"])
def test_max_splitting_a_stop_abandons_and_records_split(tmp_path: Path, make, words: str) -> None:
    flow = make(tmp_path)

    assert flow.post("split-stop-1", body("split-stop", words), MAX) == "abandoned"

    assert flow.state()["workflow_state"] == "abandoned"
    assert decisions(flow)[-1]["choice"] == "Split: File smaller tickets."


@pytest.mark.parametrize(("make", "outcome", "prefix"), [
    (repeat_stop, "resumed-fix", "Another round"),
    (capped_stop, "queued-fix", "Another round"),
    (unsat_stop, "queued-fix", "Fix round"),
], ids=["repeat", "capped", "unsat"])
def test_max_taking_another_round_on_a_stop_records_its_option(
    tmp_path: Path, make, outcome: str, prefix: str
) -> None:
    flow = make(tmp_path)

    assert flow.post("round-1", body("another-round", "Try again."), MAX) == outcome

    assert decisions(flow)[-1]["choice"].startswith(prefix)


@pytest.mark.parametrize(("state", "paused_action", "parked", "idle_actions"), [
    ("waiting-max", "fix", "waiting-max-repeat",
     ["another-round", "overrule", "split-stop", "close", "hand-off"]),
    ("capped", None, None,
     ["another-round", "overrule", "split-stop", "close", "hand-off"]),
    ("waiting-max", "review", "waiting-max-unsat",
     ["another-round", "split-stop", "close", "hand-off"]),
], ids=["repeat-stop", "capped", "unsat"])
def test_snapshot_omits_overrule_split_and_hand_off_while_a_job_runs(
    tmp_path: Path, state: str, paused_action: str | None, parked: str | None, idle_actions: list[str]
) -> None:
    db = tmp_path / "orch.db"
    log = tmp_path / "poller.log"
    log.write_text("", encoding="utf-8")
    queue = make_db(db)
    with queue.connect() as connection:
        for ticket_id in ("1", "2"):
            add_ticket(connection, "owner/repo", ticket_id, state=state, paused_action=paused_action)
            if parked is not None:
                connection.execute(
                    "UPDATE ticket_state SET paused_question_id = ? WHERE repo = 'owner/repo' AND ticket_id = ?",
                    (f"revise-{ticket_id}", ticket_id),
                )
                connection.execute(
                    "INSERT INTO review_events (repo, ticket_id, comment_id, outcome) VALUES (?, ?, ?, ?)",
                    ("owner/repo", ticket_id, f"revise-{ticket_id}", parked),
                )
        add_job(connection, "run-2", repo="owner/repo", ticket_id="2", state="running")
        connection.commit()

    rows = {row["ticket_id"]: row["actions"] for row in collect_snapshot(db, log, now=NOW)["tickets"]}

    assert rows["1"] == idle_actions
    assert rows["2"] == ["another-round", "close"]
