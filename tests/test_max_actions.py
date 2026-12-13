"""lib/max_actions.py and the comments deploy/factory-dashboard-http.py posts
for those actions (#822). The server is one standard-library file and keeps
its own copy of the action table; these tests hold the two together and
replay the server's bodies through the real dispatcher as maxharris1."""

import ast
import importlib.util
import json
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from lib.approver_commands import SlashQaWaive, parse_slash_qa_waive
from lib.dashboard import collect_snapshot
from lib.device_pool import DevicePool
from lib.dispatch import decisions as dispatch_decisions
from lib.dispatch.verdict.repeat import STOP_OPTIONS
from lib.dispatcher import Dispatcher
from lib.handoff import parse_comment
from lib.dashboard_pages.common import github_comment_href
from lib.max_actions import (
    ACTIONS, Wait, applicable, may_hand_off, public_comment_id, ticket_wait, ticket_waits, wait_facts, wait_of,
)
from lib.orch_yml import Approvals
from lib.queue import SLOTS_TABLE, STOPPED_BY_APPROVER, JobRequest, SQLiteJobQueue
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
    UNSAT,
    assert_rereviewed,
    capped_stop,
    decisions,
    repeat_stop,
    stalled_stop,
    unsat_stop,
    work,
)
from tests.test_dispatcher import GO as GO_COMMENT
from tests.test_plan_size import SizeFlow, estimated
from tests.test_remote_start import config_of, machines_file
from tests.test_rounds_and_caps import HEADS
from tests.test_unsatisfiable_criterion import park_with_ready_starts_review, revise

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
     ["change-criterion", "another-round", "split-stop", "close", "hand-off"]),
    ("waiting-max", False, {"parked_outcome": "waiting-max-unsat"}, {"paused_action": "review", "running": True},
     ["another-round", "close"]),
    ("waiting-max", False, {"question_id": "7"}, PAUSED_BUILD, ["answer", "close", "hand-off"]),
    ("waiting-max", False, {"question_id": "7", "qa_parked": True}, {"paused_action": "qa"},
     ["answer", "waive-qa", "close", "hand-off"]),
    ("waiting-max", False, {"question_id": "7", "qa_parked": True}, {"paused_action": "qa", "running": True},
     ["answer", "waive-qa", "close"]),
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
    } == {"ok", "request-changes", "rerun-qa", "waive-qa"}


def test_the_server_binds_the_same_actions_to_a_stop() -> None:
    assert {name for name, item in server.ACTIONS.items() if item.stop_bound} == {
        name for name, item in ACTIONS.items() if item.stop_bound
    } == {"change-criterion"}


def test_the_server_requires_words_for_the_same_actions() -> None:
    assert {name for name, item in server.ACTIONS.items() if item.default is None} == {
        name for name, item in ACTIONS.items() if item.needs_words
    }


GO = {"kind": "go", "from": "approver", "role": "approver", "state": "building"}
ANSWERS = {"kind": "answers", "from": "approver", "role": "approver"}
CLOSE = {**ANSWERS, "state": "abandoned"}


def test_the_server_requires_words_for_exactly_three_actions() -> None:
    assert {name for name, item in server.ACTIONS.items() if item.default is None} == {
        "answer", "change-criterion", "request-changes",
    }


def test_the_server_and_dispatcher_share_the_default_label() -> None:
    assert server.DEFAULT_WORDS == dispatch_decisions._DEFAULT_WORDS


PROSE = "**Default wording** is fine. Overrule the finding."


def test_the_dispatcher_decodes_only_the_servers_default_block() -> None:
    block = server.default_block("Run one more round.", AT)
    go = "<!-- orch:v1 kind=go from=approver role=approver -->\n\n"
    stop = "**Stop**\nhttps://github.com/owner/repo/pull/42#issuecomment-7\n"

    assert dispatch_decisions.unquoted(block, defaults=True) == "Run one more round."
    assert dispatch_decisions.unquoted(PROSE, defaults=True) == PROSE
    assert dispatch_decisions.explicit_choice(f"{go}**Option**\nSplit\n\n{block}") == ("Split", "Run one more round.")
    assert dispatch_decisions.explicit_choice(f"{go}**Option**\nSplit\n\n{PROSE}") == ("Split", PROSE)
    assert dispatch_decisions.chosen_stop(f"{go}**Option**\nSplit\n{block}{stop}") is None
    assert dispatch_decisions.chosen_stop(f"{go}**Option**\nSplit\n{PROSE}\n{stop}") == "7"


def body(action: str, words: str | None = "Ship it.", *, repo: str = "owner/repo",
         ticket_id: str = "42", number: int = 42, head: str | None = None,
         plan_comment_id: str | None = None, why: str | None = None) -> str:
    spec = server.ACTIONS[action]
    block = server.default_block(spec.default, AT) if words is None else server.words_block(words, AT)
    facts = server.ActFacts(repo, ticket_id, number, head, plan_comment_id, block, why)
    return spec.body(facts)


@pytest.mark.parametrize("action,fields", [
    ("ok", {"kind": "ok", "head": HEAD}),
    ("approve-plan", GO),
    ("split", CLOSE),
    ("another-round", GO),
    ("change-criterion", ANSWERS),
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


RETRY = {"kind": "retry", "from": "approver", "role": "approver"}


@pytest.mark.parametrize("action,fields", [
    ("ok", {"kind": "ok", "head": HEAD}),
    ("rerun-qa", RETRY),
    ("approve-plan", GO),
    ("split", CLOSE),
    ("another-round", GO),
    ("overrule", GO),
    ("split-stop", CLOSE),
    ("retry", RETRY),
    ("resume", GO),
    ("close", CLOSE),
    ("hand-off", {**ANSWERS, "state": "handed-off"}),
])
def test_each_default_body_parses_to_its_header(action: str, fields: dict) -> None:
    assert parse_comment(body(action, None, head=HEAD, plan_comment_id="9")).as_dict() == fields


def test_the_dispatcher_decodes_defaults_on_every_default_action_and_no_text_required_answer() -> None:
    handoff_actions = {name: spec for name, spec in server.ACTIONS.items() if name != "waive-qa"}
    carries = {
        name: dispatch_decisions._carries_default(parse_comment(body(name, head=HEAD, plan_comment_id="9")))
        for name in handoff_actions
    }

    assert all(carries[name] for name, spec in handoff_actions.items() if spec.default is not None)
    assert not carries["answer"] and not carries["change-criterion"]


def test_waive_qa_body_is_a_slash_waive_for_the_head() -> None:
    default_body = body("waive-qa", None, head=HEAD)
    assert parse_slash_qa_waive(default_body) == SlashQaWaive(
        head=HEAD,
        reason=server.default_block("Waive QA.", AT).strip(),
    )
    custom_body = body("waive-qa", "Verified on staging.", head=HEAD)
    assert parse_slash_qa_waive(custom_body) == SlashQaWaive(
        head=HEAD,
        reason=server.words_block("Verified on staging.", AT).strip(),
    )


STOP_FOR_WHY = {
    "repeat-stop": ("repeat",),
    "capped": ("capped", "stalled"),
    "unsat": ("unsat",),
}


def test_each_server_option_matches_the_action_label_and_stop_options() -> None:
    assert {name for name, spec in server.ACTIONS.items() if spec.option is not None} == {
        "change-criterion", "overrule", "split-stop",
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
    for guard in tree.body:
        if isinstance(guard, ast.If) and isinstance(guard.test, ast.Name) and guard.test.id == "TYPE_CHECKING":
            owners.update({id(node): "if TYPE_CHECKING" for node in guard.body})
    imports = [
        (owners.get(id(node), "<module>"), module)
        for node in ast.walk(tree)
        if isinstance(node, (ast.Import, ast.ImportFrom))
        for module in ([alias.name for alias in node.names] if isinstance(node, ast.Import)
                       else [f"{node.module}.{alias.name}" for alias in node.names])
    ]
    assert not [module for _, module in imports if module.split(".")[0] == "sqlite3"]
    assert sorted((owner, module) for owner, module in imports if module.split(".")[0] == "lib") == [
        ("DirectCheckout", "lib.health.checkout_sha"),
        ("DirectEvidence", "lib.qa_evidence"),
        ("DirectSource", "lib.dashboard_direct"),
        ("SteerSpool", "lib.steer_control"),
        ("if TYPE_CHECKING", "lib.steer_control.SteerRequest"),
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


def test_max_approving_a_plan_with_default_wording_builds(tmp_path: Path) -> None:
    flow = SizeFlow(tmp_path)
    assert flow.plan("500", "ac=met", estimated(760)) == "waiting-max-size"

    assert flow.say("501", body("approve-plan", None), MAX) == "resumed-build"

    assert flow.state()["workflow_state"] == "building"


@pytest.mark.parametrize(("make", "outcome", "why", "choice"), [
    (repeat_stop, "resumed-fix", "repeat-stop", "Another round: Run one more round."),
    (capped_stop, "queued-fix", "capped", "Another round: Run one more round."),
    (unsat_stop, "queued-fix", "unsat", "Fix round: Run one more round."),
], ids=["repeat", "capped", "unsat"])
def test_max_taking_another_round_with_default_wording(
    tmp_path: Path, make, outcome: str, why: str, choice: str
) -> None:
    flow = make(tmp_path)

    assert flow.post("round-1", body("another-round", None, why=why), MAX) == outcome

    assert decisions(flow)[-1]["choice"] == choice


def test_max_overruling_a_stop_with_default_wording_records_the_line(tmp_path: Path) -> None:
    flow = repeat_stop(tmp_path)
    before = work(flow)

    assert flow.post("overrule-1", body("overrule", None), MAX) == "overruled-finding"

    assert work(flow) == {**before, "review": before["review"] + 1, "review_round": 1}
    assert decisions(flow)[-1]["choice"] == "Overrule the finding."


FENCE = "`" * 3


def fenced_default(text: str) -> str:
    return f"{FENCE}markdown\n{server.default_block(text, AT)}{FENCE}"


def manual(action: str, rationale: str, **facts: str) -> str:
    return body(action, **facts).partition("**Max's words**")[0] + rationale


def test_a_manual_criterion_change_that_fences_a_default_label_keeps_its_words(tmp_path: Path) -> None:
    flow = unsat_stop(tmp_path, "7001")
    fenced = f"{FENCE}markdown\n**Default wording** (Max 2026-11-18 3:04 PM ET)\n{FENCE}"
    rationale = f"AC-1 must render the attribution exactly as follows.\n\n{fenced}"

    assert flow.post("different", manual("change-criterion", rationale, plan_comment_id="7001"), MAX) == "resumed-review"

    [choice] = [decision["choice"] for decision in decisions(flow)]
    assert choice.startswith("Change the criterion: ") and choice.endswith(rationale)


PASTED_DEFAULT = "**Default wording** (Max 2026-11-18 3:04 PM ET)\n"


@pytest.mark.parametrize("pasted", [
    f"{PASTED_DEFAULT}> Run one more round.\n\n",
    PASTED_DEFAULT,
], ids=["quoted-default", "bare-header"])
def test_a_manual_criterion_change_that_pastes_a_default_block_keeps_its_words(
    tmp_path: Path, pasted: str
) -> None:
    flow = unsat_stop(tmp_path, "7001")
    rationale = f"{pasted}AC-1 must render the words Save locally."

    assert flow.post("different", manual("change-criterion", rationale, plan_comment_id="7001"), MAX) == "resumed-review"

    [choice] = [decision["choice"] for decision in decisions(flow)]
    assert choice.startswith("Change the criterion: ") and choice.endswith(rationale)


def test_an_answer_that_pastes_a_default_block_keeps_its_words() -> None:
    answer = f"{PASTED_DEFAULT}> Merge OK.\n\nUse the new flag name."

    assert dispatch_decisions.answer_text(manual("answer", answer)) == answer


def test_a_manual_overrule_that_fences_a_default_block_records_the_whole_rationale(tmp_path: Path) -> None:
    flow = repeat_stop(tmp_path)
    rationale = f"Keep handling legacy flags. The prior decision was:\n\n{fenced_default('Run one more round.')}"

    assert flow.post("overrule-1", manual("overrule", rationale), MAX) == "overruled-finding"

    assert decisions(flow)[-1]["choice"] == f"Overrule the finding: {rationale}"


def test_a_fenced_wording_block_before_the_stop_link_does_not_hide_it() -> None:
    go = "<!-- orch:v1 kind=answers from=approver role=approver -->\n\n"
    stop = "**Stop**\nhttps://github.com/owner/repo/pull/42#issuecomment-7\n"

    for label in ("**Max's words**", "**Default wording**"):
        fenced = f"{FENCE}\n{label} (Max 2026-11-18 3:04 PM ET)\n> Quoted.\n{FENCE}\n"
        assert dispatch_decisions.chosen_stop(f"{go}**Option**\nChange the criterion\n{fenced}{stop}") == "7"


@pytest.mark.parametrize(("state", "paused_action", "parked", "idle_actions"), [
    ("waiting-max", "fix", "waiting-max-repeat",
     ["another-round", "overrule", "split-stop", "close", "hand-off"]),
    ("capped", None, None,
     ["another-round", "overrule", "split-stop", "close", "hand-off"]),
    ("waiting-max", "review", "waiting-max-unsat",
     ["change-criterion", "another-round", "split-stop", "close", "hand-off"]),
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


PASTE_ANOTHER_ROUND = (
    "Decision notes:\n\n"
    "**Question**\n"
    "Is this acceptable?\n"
    "**Answer**\n"
    "Another round is unnecessary."
)
PASTE_FIX_ROUND = PASTE_ANOTHER_ROUND.replace("Another round", "Fix round")
PASTE_OVERRULE = PASTE_ANOTHER_ROUND.replace("Another round", "Overrule the finding")
PASTE_SPLIT = PASTE_ANOTHER_ROUND.replace("Another round", "Split")


@pytest.mark.parametrize(("make", "stopped"), [
    (repeat_stop, 2),
    (capped_stop, 3),
    (stalled_stop, 3),
], ids=["repeat", "capped", "stalled"])
def test_overrule_button_keeps_its_option_with_pasted_qa_rationale(
    tmp_path: Path, make, stopped: int
) -> None:
    flow = make(tmp_path)
    before = work(flow)

    assert flow.post("paste", body("overrule", PASTE_ANOTHER_ROUND), MAX) == "overruled-finding"

    assert work(flow) == {**before, "review": before["review"] + 1, "review_round": stopped - 1}
    assert decisions(flow)[-1]["choice"] == f"Overrule the finding: {PASTE_ANOTHER_ROUND}"


@pytest.mark.parametrize(("make", "words"), [
    (repeat_stop, PASTE_ANOTHER_ROUND),
    (capped_stop, PASTE_ANOTHER_ROUND),
    (stalled_stop, PASTE_ANOTHER_ROUND),
    (unsat_stop, PASTE_FIX_ROUND),
    (repeat_stop, "Splitting into smaller PRs."),
], ids=["repeat", "capped", "stalled", "unsat", "splitting-word-prefix"])
def test_split_stop_button_keeps_its_option_with_pasted_qa_rationale(
    tmp_path: Path, make, words: str
) -> None:
    flow = make(tmp_path)

    assert flow.post("paste", body("split-stop", words), MAX) == "abandoned"

    assert flow.state()["workflow_state"] == "abandoned"
    assert decisions(flow)[-1]["choice"] == f"Split: {words}"


@pytest.mark.parametrize(("make", "outcome", "prefix", "words"), [
    (repeat_stop, "resumed-fix", "Another round", PASTE_OVERRULE),
    (capped_stop, "queued-fix", "Another round", "Do not Overrule the finding, fix f-3."),
    (unsat_stop, "queued-fix", "Fix round", PASTE_SPLIT),
], ids=["repeat-paste-overrule", "capped-prose-overrule", "unsat-paste-split"])
def test_another_round_button_keeps_its_option_with_competing_rationale(
    tmp_path: Path, make, outcome: str, prefix: str, words: str
) -> None:
    flow = make(tmp_path)
    before = work(flow)

    assert flow.post("paste", body("another-round", words), MAX) == outcome

    assert work(flow)["fix"] == before["fix"] + 1
    assert work(flow)["review"] == before["review"]
    assert decisions(flow)[-1]["choice"] == f"{prefix}: {words}"


def test_overrule_button_ignores_option_header_inside_maxs_words(tmp_path: Path) -> None:
    flow = repeat_stop(tmp_path)
    before = work(flow)
    spoof = "**Option**\nAnother round\nDo not overrule."

    assert flow.post("spoof", body("overrule", spoof), MAX) == "overruled-finding"

    assert work(flow) == {**before, "review": before["review"] + 1, "review_round": 1}
    assert decisions(flow)[-1]["choice"] == f"Overrule the finding: {spoof}"


NEW_WORDING = "ac-1 now reads: the CLI exits 2 on a bad flag."


@pytest.mark.parametrize("words", [NEW_WORDING, PASTE_FIX_ROUND, PASTE_SPLIT], ids=["plain", "paste-fix", "paste-split"])
def test_changing_the_criterion_resumes_the_review_at_the_same_round_without_a_fix(
    tmp_path: Path, words: str
) -> None:
    flow = unsat_stop(tmp_path)
    before = work(flow)

    assert flow.post("criterion", body("change-criterion", words, plan_comment_id="revise-1"), MAX) == "resumed-review"

    assert flow.state()["workflow_state"] == "review"
    assert work(flow) == {**before, "review": before["review"] + 1}
    assert decisions(flow)[-1]["choice"] == f"Change the criterion: {words}"


def test_changing_the_criterion_with_empty_words_is_refused(tmp_path: Path) -> None:
    flow = unsat_stop(tmp_path)
    before = work(flow)
    empty = f"{server.ANSWERS_HEADER}\n\n**Option**\nChange the criterion\n\n**Max's words** (Max)\n>\n"

    assert flow.post("empty", empty, MAX) == "rejected-criterion-words"

    assert flow.state()["workflow_state"] == "waiting-max"
    assert work(flow) == before
    assert decisions(flow) == []


@pytest.mark.parametrize("stop", [None, "revise-0"], ids=["no-stop", "other-stop"])
def test_changing_the_criterion_without_naming_this_stop_is_refused(tmp_path: Path, stop: str | None) -> None:
    flow = unsat_stop(tmp_path)
    before = work(flow)

    assert flow.post("criterion", body("change-criterion", NEW_WORDING, plan_comment_id=stop), MAX) == (
        "rejected-criterion-stop"
    )

    assert flow.state()["workflow_state"] == "waiting-max"
    assert work(flow) == before
    assert decisions(flow) == []


def test_a_criterion_draft_for_a_resolved_stop_does_not_answer_the_next_stop(tmp_path: Path) -> None:
    flow = unsat_stop(tmp_path)
    draft = body("change-criterion", "ac-1 should allow 10 participants.", plan_comment_id="revise-1")
    assert flow.post("criterion-1", draft, MAX) == "resumed-review"
    flow.finish("codex")
    assert revise(flow, "1/3", "revise-2", " unsat=ac-2", body=UNSAT) == "waiting-max-unsat"
    before = work(flow)
    answered = decisions(flow)

    assert flow.post("criterion-again", draft, MAX) == "rejected-criterion-stop"

    assert (flow.state()["workflow_state"], flow.state()["paused_question_id"]) == ("waiting-max", "revise-2")
    assert work(flow) == before
    assert decisions(flow) == answered
    assert "revise-2" not in {row["question_id"] for row in answered}


@pytest.mark.job_bound
@pytest.mark.parametrize("resume", [
    body("change-criterion", NEW_WORDING, plan_comment_id="unsat-1"),
    GO_COMMENT.format(state="planning"),
], ids=["change-criterion", "go"])
def test_a_resumed_review_reviews_the_head_the_pr_moved_to(tmp_path: Path, resume: str) -> None:
    flow = park_with_ready_starts_review(tmp_path)
    assert flow.ready(HEADS[2]) == "ready-while-unsat"

    assert flow.post("resume", resume, MAX) == "resumed-review"

    review = flow.finish("codex")
    assert review.request.head == HEADS[2]
    fixes = work(flow)["fix"]
    assert revise(flow, "1/3", f"handoff-{review.id}") == "queued-review-fix"
    assert work(flow)["fix"] == fixes + 1


@pytest.mark.parametrize("make", [repeat_stop, capped_stop], ids=["repeat", "capped"])
def test_changing_the_criterion_off_an_unsat_stop_is_refused(tmp_path: Path, make) -> None:
    flow = make(tmp_path)
    before_state = flow.state()["workflow_state"]
    before = work(flow)

    assert flow.post("criterion", body("change-criterion", NEW_WORDING), MAX) == "rejected-criterion-state"

    assert flow.state()["workflow_state"] == before_state
    assert work(flow) == before
    assert decisions(flow) == []


def _flow_snapshot(tmp_path: Path, flow) -> dict:
    log = tmp_path / "poller.log"
    log.write_text("", encoding="utf-8")
    return collect_snapshot(flow.queue.path, log, now=flow.now[0])


def _post_from_snapshot(snapshot: dict, action: str, words: str = "Proceed.") -> str:
    row = next(item for item in snapshot["tickets"] if item["ticket_id"] == "42")
    raw = json.dumps(snapshot).encode("utf-8")
    posted: list[str] = []

    class StaleSource:
        def read(self, name: str) -> bytes | None:
            return raw if name == "status.json" else None

    class FakeActions:
        config = SimpleNamespace(approver=MAX)

        def post_as_approver(self, _session, target, posted_body: str) -> str:
            posted.append(posted_body)
            return f"https://github.com/{target.repo}/issues/{target.number}#issuecomment-999"

    handler = SimpleNamespace(server=SimpleNamespace(source=StaleSource()))
    session = server.Session("sid", MAX, "tok", "csrf", 9_999_999_999.0)
    payload = {
        "repo": row["repo"],
        "ticket_id": row["ticket_id"],
        "action": action,
        "expect_state": row["state"],
        "expect_why": row["wait"]["why"],
        "words": words,
    }
    if server.ACTIONS[action].stop_bound:
        payload["expect_comment_id"] = row["wait"]["comment_id"]
    server.SnapshotHandler._post_act(handler, FakeActions(), session, payload)
    assert len(posted) == 1
    return posted[0]


def _job_state(flow, job_id: str) -> str:
    with flow.queue.connect() as connection:
        return str(connection.execute("SELECT state FROM jobs WHERE id = ?", (job_id,)).fetchone()["state"])


@pytest.mark.parametrize(("make", "action", "expected_job", "expected_outcome"), [
    (repeat_stop, "overrule", "clarify", "rejected-overrule-state"),
    (capped_stop, "overrule", "capped", "rejected-overrule-state"),
    (repeat_stop, "split-stop", "clarify", "rejected-split-state"),
    (capped_stop, "split-stop", "capped", "rejected-split-state"),
    (unsat_stop, "split-stop", "clarify", "rejected-split-state"),
    (lambda tmp_path: unsat_stop(tmp_path, "7001"), "change-criterion", "clarify", "rejected-criterion-state"),
    (repeat_stop, "hand-off", "clarify", "rejected-handoff-state"),
], ids=["repeat-overrule", "capped-overrule", "repeat-split", "capped-split", "unsat-split", "unsat-criterion",
        "repeat-handoff"])
def test_stale_snapshot_overrule_and_split_are_refused_while_a_job_runs(
    tmp_path: Path, make, action: str, expected_job: str, expected_outcome: str
) -> None:
    flow = make(tmp_path)
    with flow.queue.connect() as connection:
        connection.execute(
            "INSERT OR IGNORE INTO tracked_tickets (repo, ticket_id, tracker, tracked_at) "
            "VALUES ('owner/repo', '42', 'github', 0)"
        )
        connection.commit()
    before_state = flow.state()["workflow_state"]
    before_work = work(flow)

    prior = _flow_snapshot(tmp_path, flow)
    prior_row = next(item for item in prior["tickets"] if item["ticket_id"] == "42")
    assert action in prior_row["actions"]

    claimed = flow.queue.claim("grok")
    assert claimed is not None and claimed.request.action == expected_job

    refreshed = _flow_snapshot(tmp_path, flow)
    refreshed_row = next(item for item in refreshed["tickets"] if item["ticket_id"] == "42")
    assert action not in refreshed_row["actions"]

    posted = _post_from_snapshot(prior, action, "Acting from prior snapshot.")
    assert flow.post("stale-act", posted, MAX) == expected_outcome

    assert flow.state()["workflow_state"] == before_state
    assert work(flow) == before_work
    assert decisions(flow) == []
    assert _job_state(flow, claimed.id) == "running"

    flow.queue.finish(claimed.id, owner="grok", handoff_comment_id=None)
    final_expected = {
        "overrule": "overruled-finding", "split-stop": "abandoned", "hand-off": "handed-off",
        "change-criterion": "resumed-review",
    }[action]
    assert flow.post("after-job", posted, MAX) == final_expected


def test_slash_go_overrule_is_refused_while_a_job_runs_and_does_not_resume_fix(tmp_path: Path) -> None:
    flow = repeat_stop(tmp_path)
    before = work(flow)
    claimed = flow.queue.claim("grok")
    assert claimed is not None

    assert flow.post("slash-overrule", "/go\nOverrule the finding: f-1 is accepted.", MAX) == "rejected-overrule-state"

    assert flow.state()["workflow_state"] == "waiting-max"
    assert work(flow) == before
    assert decisions(flow) == []
    assert _job_state(flow, claimed.id) == "running"


def test_close_remains_allowed_while_a_job_runs_on_a_stopped_review(tmp_path: Path) -> None:
    flow = repeat_stop(tmp_path)
    claimed = flow.queue.claim("grok")
    assert claimed is not None

    assert flow.post("close-while-running", body("close", "Closing instead."), MAX) == "abandoned"
    assert flow.state()["workflow_state"] == "abandoned"


@pytest.mark.parametrize(("wait", "kwargs", "expected"), [
    (
        Wait("stuck", "stop:abcd1234", STOPPED_BY_APPROVER),
        {"hand_off": True, "stopping": True},
        ["close"],
    ),
    (
        Wait("stuck", "stop:abcd1234", STOPPED_BY_APPROVER),
        {"hand_off": False, "stopping": True},
        ["close"],
    ),
    (
        Wait("stuck", "stop:abcd1234", STOPPED_BY_APPROVER),
        {"hand_off": True, "stopping": False},
        ["retry", "close", "hand-off"],
    ),
    (
        Wait("stuck", "stop:abcd1234", STOPPED_BY_APPROVER),
        {"hand_off": False, "running": True, "stopping": False},
        ["retry", "close"],
    ),
    (
        Wait("repeat-stop"),
        {"hand_off": True, "stopping": True},
        ["another-round", "close"],
    ),
    (
        Wait("capped"),
        {"hand_off": True, "stopping": True},
        ["another-round", "close"],
    ),
    (
        Wait("unsat"),
        {"hand_off": True, "stopping": True},
        ["another-round", "close"],
    ),
    (
        Wait("question"),
        {"hand_off": True, "stopping": True},
        ["answer", "close"],
    ),
], ids=[
    "stuck-stopping-hand-off-true",
    "stuck-stopping-hand-off-false",
    "stuck-not-stopping",
    "stuck-running-not-stopping",
    "repeat-stop-stopping",
    "capped-stopping",
    "unsat-stopping",
    "question-stopping",
])
def test_applicable_stopping_gates_requeue_hand_off_and_idle_actions(
    wait: Wait, kwargs: dict, expected: list[str]
) -> None:
    assert applicable(wait, **kwargs) == expected


def _build_request(repo: str = "owner/repo", ticket_id: str = "42", source: str = "go-1") -> JobRequest:
    return JobRequest(
        repo=repo,
        ticket_id=ticket_id,
        action="build",
        recipient="claude",
        source_comment_id=source,
        timeout_seconds=5400,
    )


def _snapshot_actions(db: Path, log: Path, ticket_id: str = "42", *, now: float = NOW) -> list[str]:
    snapshot = collect_snapshot(db, log, now=now)
    row = next(item for item in snapshot["tickets"] if item["ticket_id"] == ticket_id)
    return list(row["actions"])


def test_snapshot_and_wait_facts_gate_stopped_ticket_until_slot_release(tmp_path: Path) -> None:
    db = tmp_path / "orch.db"
    log = tmp_path / "poller.log"
    log.write_text("", encoding="utf-8")
    queue = make_db(db)
    with queue.connect() as connection:
        add_ticket(connection, "owner/repo", "42", state="building")
        connection.commit()

    queue.enqueue(_build_request(), dedupe_key="build:42:1")
    pool = DevicePool(queue, config_of(machines_file(tmp_path)))
    claimed = pool.claim("claude")
    assert claimed is not None
    job, _placed = claimed
    assert queue.stop(job.id, actor="max").outcome == "stopped"

    with queue.connect() as connection:
        assert wait_facts(connection)[("owner/repo", "42")]["stopping"] is not None
    assert _snapshot_actions(db, log) == ["close"]

    assert pool.release(job.id, owner="claude") is True

    with queue.connect() as connection:
        assert wait_facts(connection)[("owner/repo", "42")]["stopping"] is None
    assert _snapshot_actions(db, log) == ["retry", "close", "hand-off"]


@pytest.mark.parametrize(("handoff_comment_id", "expected_state"), [
    (None, "failed"),
    ("ready-1", "done"),
], ids=["failed", "done"])
def test_leftover_slot_on_non_cancelled_job_does_not_gate_actions(
    tmp_path: Path, handoff_comment_id: str | None, expected_state: str
) -> None:
    db = tmp_path / "orch.db"
    log = tmp_path / "poller.log"
    log.write_text("", encoding="utf-8")
    queue = make_db(db)
    with queue.connect() as connection:
        add_ticket(
            connection,
            "owner/repo",
            "42",
            state="building",
            stuck=1,
            stuck_reason="job-failed-2",
        )
        connection.commit()

    queue.enqueue(_build_request(), dedupe_key="build:42:1")
    pool = DevicePool(queue, config_of(machines_file(tmp_path)))
    claimed = pool.claim("claude")
    assert claimed is not None
    job, _placed = claimed
    queue.finish(job.id, owner="claude", handoff_comment_id=handoff_comment_id)
    assert pool.placement(job.id) is not None

    with queue.connect() as connection:
        job_state = connection.execute("SELECT state FROM jobs WHERE id = ?", (job.id,)).fetchone()["state"]
        assert job_state == expected_state
        assert wait_facts(connection)[("owner/repo", "42")]["stopping"] is None
    assert _snapshot_actions(db, log) == ["retry", "close", "hand-off"]


def test_wait_facts_and_snapshot_without_device_slots_table(tmp_path: Path) -> None:
    db = tmp_path / "orch.db"
    log = tmp_path / "poller.log"
    log.write_text("", encoding="utf-8")
    queue = make_db(db)
    with queue.connect() as connection:
        connection.execute(f"DROP TABLE IF EXISTS {SLOTS_TABLE}")
        add_ticket(
            connection,
            "owner/repo",
            "42",
            state="building",
            stuck=1,
            stuck_reason=STOPPED_BY_APPROVER,
        )
        add_job(connection, "cancelled-42", repo="owner/repo", ticket_id="42", state="cancelled")
        connection.commit()
        assert wait_facts(connection)[("owner/repo", "42")]["stopping"] is None

    assert _snapshot_actions(db, log) == ["retry", "close", "hand-off"]


def test_stale_hand_off_from_snapshot_refused_while_cancelled_slot_held_then_succeeds(
    tmp_path: Path,
) -> None:
    dispatcher, queue = max_dispatcher(tmp_path)
    log = tmp_path / "poller.log"
    log.write_text("", encoding="utf-8")
    with queue.connect() as connection:
        add_ticket(
            connection,
            "owner/repo",
            "42",
            state="building",
            stuck=1,
            stuck_reason=STOPPED_BY_APPROVER,
        )
        connection.commit()

    prior = collect_snapshot(queue.path, log, now=100.0)
    prior_row = next(item for item in prior["tickets"] if item["ticket_id"] == "42")
    assert "hand-off" in prior_row["actions"]

    queue.enqueue(_build_request(), dedupe_key="build:42:held")
    pool = DevicePool(queue, config_of(machines_file(tmp_path)))
    claimed = pool.claim("claude")
    assert claimed is not None
    job, _placed = claimed
    assert queue.stop(job.id, actor="max").outcome == "stopped"

    assert _snapshot_actions(queue.path, log, now=100.0) == ["close"]

    posted = _post_from_snapshot(prior, "hand-off", "Taking over.")
    dispatcher.process(ticket(comment("hand-off-held", posted, author="maxharris1", created_at=101)))

    assert handled_outcome(queue, "hand-off-held") == "rejected-handoff-state"
    assert workflow_state(queue) == "building"

    assert pool.release(job.id, owner="claude") is True
    assert _snapshot_actions(queue.path, log, now=100.0) == ["retry", "close", "hand-off"]

    dispatcher.process(ticket(comment("hand-off-free", posted, author="maxharris1", created_at=102)))

    assert handled_outcome(queue, "hand-off-free") == "handed-off"
    assert workflow_state(queue) == "handed-off"


UUID = "3f2a9c1e-7b4d-4e8a-9c0f-1a2b3c4d5e6f"


@pytest.mark.parametrize(("value", "expected"), [
    ("9006", "9006"), ("9" * 20, "9" * 20), (UUID, UUID),
    ("revise-1", None), ("9" * 21, None), ("", None), ("-1", None), (UUID.upper(), None),
    (UUID.replace("-", ""), None), (f"{{{UUID}}}", None), (f" {UUID}", None), (f"{UUID} ", None),
    (f"{UUID}\n", None), (9006, None), (None, None),
])
def test_public_comment_id_keeps_github_ids_and_linear_uuids(value: object, expected: str | None) -> None:
    assert public_comment_id(value) == expected


def test_a_linear_comment_uuid_gets_no_github_link() -> None:
    row = {"repo": "owner/repo", "ticket_id": "12", "source": "#12"}
    assert github_comment_href(row, "9006") is not None
    assert github_comment_href(row, UUID) is None


def _seed_waits(connection) -> None:
    repo = "owner/repo"
    add_ticket(connection, repo, "1", state="waiting-max")
    add_ticket(connection, repo, "ENG-2", tracker="linear", state="waiting-max")
    add_ticket(connection, repo, "3", state="waiting-max")
    add_ticket(connection, repo, "4", state="waiting-max", paused_action="plan")
    add_ticket(connection, repo, "5", state="capped")
    add_ticket(connection, repo, "6", state="awaiting-ok")
    add_ticket(connection, repo, "7", state="building", stuck=1, stuck_reason="build failed")
    add_ticket(connection, repo, "8", state="waiting-max", paused_action="fix")
    add_ticket(connection, repo, "9", state="building")
    connection.executemany(
        "UPDATE ticket_state SET paused_question_id = ? WHERE repo = ? AND ticket_id = ?",
        [("9006", repo, "1"), (UUID, repo, "ENG-2"), ("revise-1", repo, "3"),
         ("plan-4", repo, "4"), ("revise-8", repo, "8")],
    )
    connection.execute(
        "INSERT INTO plan_events (repo, ticket_id, comment_id, outcome) VALUES (?, '4', 'plan-4', 'waiting-max-size')",
        (repo,),
    )
    connection.executemany(
        "INSERT INTO review_events (repo, ticket_id, comment_id, outcome) VALUES (?, ?, ?, ?)",
        [(repo, "5", "7005", "capped-review"), (repo, "8", "revise-8", "waiting-max-repeat")],
    )
    connection.execute(
        "INSERT INTO ship_holds (repo, ticket_id, head, approver, reasons, approve_comment_id, held_at) "
        "VALUES (?, '6', ?, 'maxharris1', 'label', '7006', ?)",
        (repo, HEAD, NOW - 60),
    )
    add_job(connection, "run-8", repo=repo, ticket_id="8", state="running")


def test_ticket_wait_matches_the_snapshot_row(tmp_path: Path) -> None:
    db = tmp_path / "orch.db"
    log = tmp_path / "poller.log"
    log.write_text("", encoding="utf-8")
    queue = make_db(db)
    with queue.connect() as connection:
        _seed_waits(connection)
        connection.commit()

    rows = {row["ticket_id"]: row for row in collect_snapshot(db, log, now=NOW)["tickets"]}
    with queue.connect() as connection:
        derived = {ticket_id: ticket_wait(connection, "owner/repo", ticket_id) for ticket_id in rows}

    assert sorted(rows) == ["1", "3", "4", "5", "6", "7", "8", "9", "ENG-2"]
    for ticket_id, row in rows.items():
        tw = derived[ticket_id]
        assert tw is not None
        assert (tw.state, tw.wait.as_dict() if tw.wait else None, tw.actions) == (
            row["state"], row["wait"], row["actions"],
        ), ticket_id
    assert rows["ENG-2"]["wait"] == {"why": "question", "comment_id": UUID, "detail": None}
    assert rows["1"]["wait"]["comment_id"] == "9006"
    assert rows["3"]["wait"] == {"why": "question", "comment_id": None, "detail": None}
    assert rows["4"]["wait"]["why"] == "plan-size"
    assert rows["5"]["wait"] == {"why": "capped", "comment_id": "7005", "detail": None}
    assert rows["6"]["wait"] == {"why": "awaiting-ok", "comment_id": "7006", "detail": None}
    assert rows["7"]["wait"] == {"why": "stuck", "comment_id": None, "detail": "build failed"}
    assert rows["8"]["wait"]["why"] == "repeat-stop"
    assert "overrule" not in rows["8"]["actions"]
    assert rows["9"]["wait"] is None and rows["9"]["actions"] == []


def test_ticket_wait_reads_one_tracked_ticket(tmp_path: Path) -> None:
    queue = make_db(tmp_path / "orch.db")
    with queue.connect() as connection:
        add_ticket(connection, "owner/repo", "5", state="capped")
        connection.execute(
            "INSERT INTO review_events (repo, ticket_id, comment_id, outcome) "
            "VALUES ('owner/repo', '5', '7005', 'capped-review')"
        )
        connection.commit()

        found = ticket_wait(connection, "OWNER/Repo", "5")
        assert found is not None
        assert found.state == "capped"
        assert found.wait == Wait("capped", "7005")
        assert "another-round" in found.actions
        assert ticket_wait(connection, "owner/repo", "6") is None

        connection.execute("DROP TABLE ticket_state")
        assert ticket_wait(connection, "owner/repo", "5") is None


def test_ticket_wait_details_a_long_stuck_reason_as_the_snapshot_does(tmp_path: Path) -> None:
    db = tmp_path / "orch.db"
    log = tmp_path / "poller.log"
    log.write_text("", encoding="utf-8")
    queue = make_db(db, legacy_pre_check=True)
    with queue.connect() as connection:
        add_ticket(connection, "owner/repo", "95", state="stuck", stuck=1, stuck_reason="why\x07 " * 100)
        add_ticket(connection, "owner/repo", "96", state="no-such-state")
        connection.commit()

    rows = {row["ticket_id"]: row for row in collect_snapshot(db, log, now=NOW)["tickets"]}
    with queue.connect() as connection:
        derived = {ticket_id: ticket_wait(connection, "owner/repo", ticket_id) for ticket_id in rows}

    assert len(rows["95"]["wait"]["detail"]) == 200
    for ticket_id, row in rows.items():
        tw = derived[ticket_id]
        assert tw is not None
        assert (tw.state, tw.wait.as_dict() if tw.wait else None, tw.actions) == (
            row["state"], row["wait"], row["actions"],
        ), ticket_id


def test_ticket_wait_reads_one_snapshot_across_a_concurrent_commit(tmp_path: Path) -> None:
    from lib.dispatch.constants import PAUSE_CLEARS
    from lib.dispatch.transitions import write_workflow_state

    db = tmp_path / "orch.db"
    queue = make_db(db)
    with queue.connect() as connection:
        add_ticket(connection, "owner/repo", "3", state="waiting-max", paused_action="build")
        connection.execute(
            "UPDATE ticket_state SET paused_question_id = '9006' WHERE ticket_id = '3'"
        )
        connection.commit()
        before = ticket_wait(connection, "owner/repo", "3")
    assert before is not None and before.wait == Wait("question", "9006")

    with queue.connect() as reader, queue.connect() as writer:
        seen = []

        def commit_between_reads(statement: str) -> None:
            if "FROM sqlite_master" not in statement:
                return
            seen.append(statement)
            if len(seen) == 2:
                write_workflow_state(
                    writer, "owner/repo", "3", "building",
                    source="t5-answers", at=NOW, also=PAUSE_CLEARS,
                )
                writer.commit()

        reader.set_trace_callback(commit_between_reads)
        found = ticket_wait(reader, "owner/repo", "3")
        reader.set_trace_callback(None)
        after = ticket_wait(reader, "owner/repo", "3")
        assert not reader.in_transaction

    assert len(seen) >= 2
    assert found == before
    assert after is not None and (after.state, after.wait, after.actions) == ("building", None, [])


@pytest.mark.parametrize("mode", [{}, {"autocommit": True}], ids=["legacy", "autocommit"])
def test_ticket_wait_ends_its_read_so_the_next_call_sees_a_later_commit(
    tmp_path: Path, mode: dict[str, bool],
) -> None:
    import sqlite3

    from lib.dispatch.constants import PAUSE_CLEARS
    from lib.dispatch.transitions import write_workflow_state

    db = tmp_path / "orch.db"
    queue = make_db(db)
    log = tmp_path / "poller.log"
    log.write_text("", encoding="utf-8")
    with queue.connect() as connection:
        add_ticket(connection, "owner/repo", "1", state="waiting-max", paused_action="build")
        connection.commit()

    reader = sqlite3.connect(db, **mode)
    try:
        first = ticket_wait(reader, "owner/repo", "1")
        assert first is not None and first.state == "waiting-max"
        assert not reader.in_transaction
        with queue.connect() as writer:
            write_workflow_state(
                writer, "owner/repo", "1", "building",
                source="t5-answers", at=NOW, also=PAUSE_CLEARS,
            )
            writer.commit()
        second = ticket_wait(reader, "owner/repo", "1")
    finally:
        reader.close()

    row = collect_snapshot(db, log, now=NOW)["tickets"][0]
    assert second is not None
    assert (second.state, second.wait, second.actions) == (row["state"], None, row["actions"])
    assert row["state"] == "building"


def test_ticket_waits_batches_wait_facts_into_one_call(tmp_path: Path, monkeypatch) -> None:
    import lib.max_actions as max_actions

    queue = make_db(tmp_path / "orch.db")
    with queue.connect() as connection:
        add_ticket(connection, "owner/repo", "5", state="capped")
        connection.execute(
            "INSERT INTO review_events (repo, ticket_id, comment_id, outcome) "
            "VALUES ('owner/repo', '5', '7005', 'capped-review')"
        )
        add_ticket(connection, "owner/repo", "6", state="waiting-max", paused_action="build")
        connection.execute(
            "UPDATE ticket_state SET paused_question_id = '9006' WHERE repo = 'owner/repo' AND ticket_id = '6'"
        )
        add_ticket(connection, "owner/repo", "7", state="building")
        connection.commit()

        calls = 0
        real_wait_facts = max_actions.wait_facts

        def spy(conn):
            nonlocal calls
            calls += 1
            return real_wait_facts(conn)

        monkeypatch.setattr(max_actions, "wait_facts", spy)

        assert ticket_waits(connection, ()) == {}
        assert calls == 0

        assert ticket_waits(connection, {("owner/repo", "999")}) == {}
        assert calls == 0

        found = ticket_waits(connection, [("OWNER/Repo", "5"), ("owner/repo", "6"), ("owner/repo", "999")])
        assert calls == 1
        assert not connection.in_transaction
        assert set(found) == {("owner/repo", "5"), ("owner/repo", "6")}
        assert found[("owner/repo", "5")].wait == Wait("capped", "7005")
        assert found[("owner/repo", "6")].wait == Wait("question", "9006")
        assert found[("owner/repo", "5")] == ticket_wait(connection, "owner/repo", "5")
        assert found[("owner/repo", "6")] == ticket_wait(connection, "owner/repo", "6")


def test_dashboard_answer_words_give_back_each_question_and_choice() -> None:
    from lib.dispatch.questions import decisions_of

    multi_words = (
        "**Question**\nWhich store?\n\n**Answer**\nsqlite\n\n"
        "**Question**\nShip behind a flag?\n\n**Answer**\nyes\n\nKeep it small."
    )
    multi_comment = body("answer", multi_words)
    assert dispatch_decisions.answer_blocks(dispatch_decisions.answer_text(multi_comment)) == [
        ("Which store?", "sqlite"),
        ("Ship behind a flag?", "yes\n\nKeep it small."),
    ]

    single_comment = body("answer", "**Question**\nWhich store?\n\n**Answer**\npostgres")
    assert dispatch_decisions.answer_blocks(dispatch_decisions.answer_text(single_comment)) == [
        ("Which store?", "postgres"),
    ]

    asked = comment(
        "q-1",
        "<!-- orch:v1 kind=questions from=claude-bot role=builder -->\n\n"
        "1. [product] Which store?\n"
        "   - sqlite\n"
        "   - postgres\n"
        "   Default: sqlite\n"
        "2. [product] Ship behind a flag?\n"
        "   - yes\n"
        "   - no\n"
        "   Default: no\n",
        author="claude-bot",
        created_at=1,
    )
    answered = comment("a-1", multi_comment, author="maxharris1", created_at=9)
    recorded = decisions_of(asked, answered)
    assert [(d.question, set(d.options), d.choice) for d in recorded] == [
        ("Which store?", {"sqlite", "postgres"}, "sqlite"),
        ("Ship behind a flag?", {"yes", "no"}, "yes\n\nKeep it small."),
    ]


def test_wait_facts_parks_only_an_environment_failed_qa_pause(tmp_path: Path) -> None:
    from tests.qa_support import HEAD_A, REPO as QA_REPO, TICKET as QA_TICKET
    from tests.test_qa_gate_table import DRIFT_BODY, _approved_with
    from tests.test_qa_waive import _harness, _park_qa, _seed_waiver

    def read_wait(run):
        with run.queue.connect() as connection:
            facts = wait_facts(connection)
            tw = ticket_wait(connection, QA_REPO, QA_TICKET)
        return facts[(QA_REPO.lower(), QA_TICKET)], tw

    parked = _park_qa(_harness(tmp_path / "parked"))
    facts, tw = read_wait(parked)
    assert facts["qa_parked"] is not None
    assert tw is not None and tw.wait is not None and tw.wait.why == "qa-parked"
    assert tw.actions == ["answer", "waive-qa", "close", "hand-off"]

    drift = _approved_with(tmp_path / "drift", "drift", DRIFT_BODY)
    assert drift.rows("SELECT workflow_state, paused_action FROM ticket_state") == [("waiting-max", "qa")]
    drift_facts, drift_tw = read_wait(drift)
    assert drift_facts["qa_parked"] is None
    assert drift_tw is not None and drift_tw.wait is not None and drift_tw.wait.why == "question"
    assert "waive-qa" not in drift_tw.actions

    evidence = _park_qa(_harness(tmp_path / "evidence"))
    with evidence.queue.connect() as connection:
        connection.execute("UPDATE ticket_state SET paused_evidence_state = 'review'")
        connection.commit()
    ev_facts, ev_tw = read_wait(evidence)
    assert ev_facts["qa_parked"] is None
    assert ev_tw is not None and ev_tw.wait is not None and ev_tw.wait.why == "question"

    waived = _park_qa(_harness(tmp_path / "waived"))
    _seed_waiver(waived, HEAD_A)
    waived_facts, waived_tw = read_wait(waived)
    assert waived_facts["qa_parked"] is None
    assert waived_tw is not None and waived_tw.wait is not None and waived_tw.wait.why == "question"

    single_fail = _park_qa(_harness(tmp_path / "single-fail"))
    with single_fail.queue.connect() as connection:
        connection.execute("DELETE FROM qa_runs WHERE comment_id = 'q1'")
        connection.commit()
    single_facts, single_tw = read_wait(single_fail)
    assert single_facts["qa_parked"] is None
    assert single_tw is not None and single_tw.wait is not None and single_tw.wait.why == "question"

    non_qa = _park_qa(_harness(tmp_path / "non-qa"))
    with non_qa.queue.connect() as connection:
        connection.execute("UPDATE ticket_state SET paused_action = 'build'")
        connection.commit()
    non_qa_facts, non_qa_tw = read_wait(non_qa)
    assert non_qa_facts["qa_parked"] is None
    assert non_qa_tw is not None and non_qa_tw.wait is not None and non_qa_tw.wait.why == "question"

    running_qa = _park_qa(_harness(tmp_path / "running-qa"))
    with running_qa.queue.connect() as connection:
        connection.execute("UPDATE qa_runs SET state = 'running', result = NULL WHERE comment_id = 'q2'")
        connection.commit()
    running_facts, running_tw = read_wait(running_qa)
    assert running_facts["qa_parked"] is None
    assert running_tw is not None and running_tw.wait is not None and running_tw.wait.why == "question"

    legacy = _park_qa(_harness(tmp_path / "legacy"))
    with legacy.queue.connect() as connection:
        connection.execute("DROP TABLE qa_runs")
        connection.execute("DROP TABLE qa_waivers")
        connection.commit()
    legacy_facts, legacy_tw = read_wait(legacy)
    assert legacy_facts["qa_parked"] is None
    assert legacy_tw is not None and legacy_tw.wait is not None and legacy_tw.wait.why == "question"


def test_max_waiving_qa_from_the_dashboard_resumes_review(tmp_path: Path) -> None:
    from tests.qa_support import HEAD_A, HEAD_B
    from tests.test_qa_gate_table import _outcome
    from tests.test_qa_waive import _harness, _park_qa

    run = _park_qa(_harness(tmp_path / "ok"))
    run.post("w1", body("waive-qa", None, head=HEAD_A))
    run.poll()
    assert _outcome(run, "w1") == ("qa-waived",)
    assert run.rows("SELECT workflow_state FROM ticket_state") == [("review",)]
    assert run.rows("SELECT head, author, reason FROM qa_waivers") == [
        (HEAD_A, "maxharris1", server.default_block("Waive QA.", AT).strip()),
    ]

    stale = _park_qa(_harness(tmp_path / "stale"))
    stale.post("w1", body("waive-qa", None, head=HEAD_B))
    stale.poll()
    assert _outcome(stale, "w1") == ("rejected-qa-waive-other-head",)
    assert stale.rows("SELECT workflow_state FROM ticket_state") == [("waiting-max",)]
    assert stale.rows("SELECT * FROM qa_waivers") == []
