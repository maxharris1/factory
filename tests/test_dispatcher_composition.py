from __future__ import annotations

import ast
import dataclasses
import inspect
import json
from collections.abc import Callable, Sequence
from pathlib import Path

import pytest

from lib import job_detail
from lib.dispatch import holds, qa, review
from lib.dispatch.holds import HoldCoordinator, HoldPort
from lib.dispatch.qa import QaCoordinator, QaPort
from lib.dispatch.review import ReviewCoordinator, ReviewPort
from lib.dispatcher import Dispatcher
from lib.update_check import HeadDiff
from tests.qa_support import HEAD_A, Harness, qa_config, qa_report, ready, scenarios, verdict
from tests.test_dispatcher import VERDICT
from tests.test_first_cap_grant import rows
from tests.test_round_grant import fix_keys
from tests.test_ship_hold import (
    HEAD as HOLD_HEAD,
    approve as hold_approve,
    grok_jobs as hold_grok_jobs,
    ok as hold_ok,
    ready as hold_ready,
    setup as hold_setup,
    snapshot as hold_snapshot,
)
from tests.test_t3_convergence import ConvergingFlow

ROUNDS = pytest.mark.parametrize("auto_extra_rounds", [0, 2])
CAP_LINE = (
    "orch poll: engine owner/repo 42 site=cap subject=revise-3 rule=first-cap-grant"
    " outcome=escalated reason=convergence-owns-cap"
)


class EngineFlow(ConvergingFlow):
    def __init__(self, tmp_path: Path, auto_extra_rounds: int, cap: int = 3) -> None:
        super().__init__(tmp_path, "convergence")
        self.factory = dataclasses.replace(
            self.factory, rule_engine="on", auto_extra_rounds=auto_extra_rounds, rounds_high=cap
        )

    def revise_with(self, round_text: str, ids: Sequence[str], repeat: str | None = None) -> str:
        assert repeat is None
        body = VERDICT.format(round=round_text, head=self.head, verdict="REVISE", risk="high")
        body += "".join(f"- [blocking] {rule_id}: still open.\n" for rule_id in ids)
        return self.post(f"revise-{round_text.split('/')[0]}", body, "codex-login")


def new_low(tmp_path: Path, auto_extra_rounds: int) -> tuple[EngineFlow, str]:
    flow = EngineFlow(tmp_path, auto_extra_rounds)
    return flow, flow.falling_to_round_three()


def carried(tmp_path: Path, auto_extra_rounds: int) -> tuple[EngineFlow, str]:
    flow = EngineFlow(tmp_path, auto_extra_rounds)
    assert flow.go("go-1") == "queued-build"
    flow.finish("claude")
    flow.review(1)
    assert flow.revise_with("1/3", ["f-1", "f-2"]) == "queued-review-fix"
    flow.finish("claude")
    flow.review(2)
    return flow, flow.revise_with("2/3", ["f-1", "f-3"])


def stalled(tmp_path: Path, auto_extra_rounds: int) -> tuple[EngineFlow, str]:
    flow = EngineFlow(tmp_path, auto_extra_rounds, cap=4)
    assert flow.go("go-1") == "queued-build"
    flow.finish("claude")
    for number in (1, 2):
        flow.review(number, cap=4)
        assert flow.revise_with(f"{number}/4", flow.fresh(2)) == "queued-review-fix"
        flow.finish("claude")
    flow.review(3, cap=4)
    return flow, flow.revise_with("3/4", flow.fresh(2))


SCENARIOS: dict[str, Callable[[Path, int], tuple[EngineFlow, str]]] = {
    "new-low": new_low,
    "carried": carried,
    "stalled": stalled,
}


def grok_jobs(flow: EngineFlow) -> list[tuple[str, str, str]]:
    with flow.queue.connect() as connection:
        found = connection.execute(
            "SELECT action, source_comment_id, detail FROM jobs WHERE recipient = 'grok' ORDER BY created_at, id"
        ).fetchall()
    return [(row["action"], row["source_comment_id"], json.loads(row["detail"])["detail"]) for row in found]


def observed(flow: EngineFlow, result: str) -> tuple:
    state = flow.state()
    with flow.queue.connect() as connection:
        engine = connection.execute(
            "SELECT site, subject, outcome, reason FROM engine_decisions ORDER BY decided_at, subject"
        ).fetchall()
        bodies = connection.execute("SELECT body FROM auto_extra_comments ORDER BY created_at, comment_id").fetchall()
    return (
        result,
        state["workflow_state"],
        state["review_round"],
        state["cap_extra"],
        [tuple(row) for row in engine],
        [str(row["body"]) for row in bodies],
        list(flow.actions.posted),
        grok_jobs(flow),
    )


@ROUNDS
def test_a_new_low_at_the_cap_spends_a_round(tmp_path: Path, auto_extra_rounds: int) -> None:
    flow, result = new_low(tmp_path, auto_extra_rounds)
    result, state, round_number, cap_extra, engine, bodies, posted, grok = observed(flow, result)
    assert (result, state, round_number, cap_extra, engine, grok) == ("queued-review-fix", "fixing", 3, 1, [], [])
    [notice] = posted
    assert notice.startswith("Extra round 1: this round cut the open blocking findings to a new low")
    assert bodies == [notice]


@ROUNDS
def test_a_carried_blocker_repeats_and_the_engine_grants_the_first_repeat(
    tmp_path: Path, auto_extra_rounds: int
) -> None:
    result, state, _, cap_extra, engine, bodies, posted, grok = observed(*carried(tmp_path, auto_extra_rounds))
    assert (result, state, cap_extra, engine, bodies, grok) == (
        "waiting-max-repeat",
        "fixing",
        0,
        [("repeat", "revise-2", "granted", None)],
        [],
        [],
    )
    [notice] = posted
    assert "<!-- orch-engine site=repeat subject=revise-2 -->" in notice.splitlines()


@ROUNDS
def test_two_flat_rounds_stall_below_the_cap(tmp_path: Path, auto_extra_rounds: int) -> None:
    result, state, round_number, cap_extra, _, bodies, posted, grok = observed(*stalled(tmp_path, auto_extra_rounds))
    assert (result, state, round_number, cap_extra, bodies, posted) == ("capped-review", "capped", 3, 0, [], [])
    [(action, subject, detail)] = grok
    assert (action, subject) == ("capped", "revise-3")
    assert detail.startswith("review not converging")


@ROUNDS
def test_a_stalled_cap_logs_convergence_owns_cap_and_grants_nothing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], auto_extra_rounds: int
) -> None:
    flow, _ = stalled(tmp_path, auto_extra_rounds)
    [row] = [row for row in rows(flow) if row["site"] == "cap"]
    assert (row["subject"], row["outcome"], row["reason"], row["header"], row["notice_status"]) == (
        "revise-3",
        "escalated",
        "convergence-owns-cap",
        None,
        None,
    )
    assert CAP_LINE in capsys.readouterr().out.splitlines()
    assert [notice for notice in flow.actions.posted if "orch-engine site=cap" in notice] == []
    assert [key for _, key in fix_keys(flow) if ":fix:engine:" in key] == []
    assert [action for action, _, _ in grok_jobs(flow)] == ["capped"]


def test_auto_extra_rounds_does_not_change_a_convergence_stop(tmp_path: Path) -> None:
    for name, scenario in SCENARIOS.items():
        runs = []
        for auto_extra_rounds in (0, 2):
            path = tmp_path / f"{name}-{auto_extra_rounds}"
            path.mkdir()
            runs.append(observed(*scenario(path, auto_extra_rounds)))
        assert runs[0] == runs[1], name


def self_attributes(node: ast.AST, owner: str = "self") -> set[str]:
    return {
        found.attr
        for found in ast.walk(node)
        if isinstance(found, ast.Attribute) and ast.unparse(found.value) == owner
    }


def init_assigned_attributes(cls: ast.ClassDef) -> set[str]:
    init = next(node for node in cls.body if isinstance(node, ast.FunctionDef) and node.name == "__init__")
    assigned: set[str] = set()
    for node in ast.walk(init):
        targets: list[ast.AST] = []
        if isinstance(node, ast.Assign):
            targets.extend(node.targets)
        elif isinstance(node, ast.AnnAssign):
            targets.append(node.target)
        for target in targets:
            if isinstance(target, ast.Attribute) and ast.unparse(target.value) == "self":
                assigned.add(target.attr)
    return assigned


def port_members(cls: ast.ClassDef) -> set[str]:
    members: set[str] = set()
    for node in cls.body:
        if isinstance(node, ast.FunctionDef):
            members.add(node.name)
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            members.add(node.target.id)
    return members


def test_the_review_coordinator_is_a_collaborator_that_reaches_the_dispatcher_only_through_its_port(
    tmp_path: Path,
) -> None:
    dispatcher = EngineFlow(tmp_path, 0).dispatcher
    assert type(dispatcher.review) is ReviewCoordinator
    assert dispatcher.review.port is dispatcher
    assert ReviewCoordinator not in Dispatcher.__mro__
    assert [base for base in Dispatcher.__mro__ if base.__module__ == review.__name__] == []
    assert len(Dispatcher.__bases__) == 20
    assert isinstance(dispatcher, ReviewPort)

    signature = inspect.signature(ReviewCoordinator.__init__, eval_str=True)
    fields = list(signature.parameters.values())[1:]
    assert [field.name for field in fields] == ["queue", "connect", "port"]
    assert [field.kind for field in fields] == [inspect.Parameter.KEYWORD_ONLY] * 3
    assert all(field.annotation is not inspect.Parameter.empty for field in fields)
    assert signature.parameters["port"].annotation is ReviewPort

    tree = ast.parse(Path(review.__file__).read_text())
    classes = {node.name: node for node in tree.body if isinstance(node, ast.ClassDef)}
    assert set(classes) == {"ReviewPort", "ReviewCoordinator"}
    coordinator = classes["ReviewCoordinator"]
    methods = {node.name for node in coordinator.body if isinstance(node, ast.FunctionDef)}
    declared = port_members(classes["ReviewPort"])
    assert self_attributes(coordinator) - {field.name for field in fields} - methods == set()
    assert self_attributes(coordinator, "self.port") == declared
    outside = [node for node in tree.body if node not in classes.values()]
    assert [name for node in outside for name in ast.walk(node) if isinstance(name, ast.Name) and name.id == "self"] == []


def test_the_hold_coordinator_is_a_collaborator_that_reaches_the_dispatcher_only_through_its_port(
    tmp_path: Path,
) -> None:
    dispatcher, _, _ = hold_setup(tmp_path)
    assert type(dispatcher.holds) is HoldCoordinator
    assert dispatcher.holds.port is dispatcher
    assert dispatcher.holds.queue is dispatcher.queue
    assert dispatcher.holds.approvals is dispatcher.approvals
    assert dispatcher.holds.trusted_logins is dispatcher.trusted_logins
    assert dispatcher.holds.hold_carry is dispatcher.hold_carry
    assert dispatcher.holds.moved_head is dispatcher.moved_head
    assert dispatcher.holds.log is dispatcher.log
    assert HoldCoordinator not in Dispatcher.__mro__
    assert [base for base in Dispatcher.__mro__ if base.__module__ == holds.__name__] == []
    assert len(Dispatcher.__bases__) == 20
    assert isinstance(dispatcher, HoldPort)

    expected_fields = [
        "queue",
        "connect",
        "approvals",
        "trusted_logins",
        "hold_carry",
        "moved_head",
        "log",
        "port",
    ]
    signature = inspect.signature(HoldCoordinator.__init__, eval_str=True)
    fields = list(signature.parameters.values())[1:]
    assert [field.name for field in fields] == expected_fields
    assert [field.kind for field in fields] == [inspect.Parameter.KEYWORD_ONLY] * len(expected_fields)
    assert all(field.annotation is not inspect.Parameter.empty for field in fields)
    assert signature.parameters["port"].annotation is HoldPort

    tree = ast.parse(Path(holds.__file__).read_text())
    classes = {node.name: node for node in tree.body if isinstance(node, ast.ClassDef)}
    assert set(classes) == {"HoldPort", "HoldCoordinator"}
    coordinator = classes["HoldCoordinator"]
    methods = {node.name for node in coordinator.body if isinstance(node, ast.FunctionDef)}
    init_attrs = init_assigned_attributes(coordinator)
    assert set(expected_fields) <= init_attrs
    assert self_attributes(coordinator) - init_attrs - methods == set()
    declared = port_members(classes["HoldPort"])
    assert self_attributes(coordinator, "self.port") == declared
    outside = [node for node in tree.body if node not in classes.values()]
    assert [name for node in outside for name in ast.walk(node) if isinstance(name, ast.Name) and name.id == "self"] == []


def test_the_hold_gate_blocks_a_held_path_until_approver_ok_clears_it(tmp_path: Path) -> None:
    dispatcher, queue, actions = hold_setup(tmp_path)
    hold_ready(dispatcher, queue, HOLD_HEAD)
    actions.states.clear()

    held = hold_snapshot(hold_approve(), files=("src/view/app.tsx",))
    dispatcher.process(held)

    assert actions.merges == []
    assert actions.states == ["awaiting-ok"]
    assert dispatcher.holds.decision(held, HOLD_HEAD).blocks is True
    with queue.connect() as connection:
        row = connection.execute(
            "SELECT head, approver, reasons FROM ship_holds WHERE repo = 'owner/repo' AND ticket_id = '42'"
        ).fetchone()
    assert tuple(row) == (HOLD_HEAD, "max-login", "paths")
    [wake] = hold_grok_jobs(queue)
    assert wake["action"] == "awaiting-ok"
    assert json.loads(wake["detail"])["held_paths"] == ["src/view/app.tsx"]

    cleared = hold_snapshot(hold_approve(), hold_ok(HOLD_HEAD), files=("src/view/app.tsx",))
    assert dispatcher.holds.decision(cleared, HOLD_HEAD).blocks is False
    dispatcher.process(cleared)

    assert actions.merges == [(True, HOLD_HEAD)]


def no_diff(repo: str, base: str, since: str | None, head: str) -> HeadDiff:
    raise AssertionError("the wiring test reads no diff")


def test_the_qa_coordinator_is_a_collaborator_that_reaches_the_dispatcher_only_through_its_port(
    tmp_path: Path,
) -> None:
    dispatcher = Harness(tmp_path, None, qa_diff=no_diff).dispatcher
    assert type(dispatcher.qa) is QaCoordinator
    assert dispatcher.qa.port is dispatcher
    assert dispatcher.qa.qa_diff is no_diff
    assert QaCoordinator not in Dispatcher.__mro__
    assert [base for base in Dispatcher.__mro__ if base.__module__ == qa.__name__] == []
    assert isinstance(dispatcher, QaPort)

    signature = inspect.signature(QaCoordinator.__init__, eval_str=True)
    fields = list(signature.parameters.values())[1:]
    assert [field.name for field in fields] == ["queue", "connect", "qa_diff", "port"]
    assert [field.kind for field in fields] == [inspect.Parameter.KEYWORD_ONLY] * 4
    assert all(field.annotation is not inspect.Parameter.empty for field in fields)
    assert signature.parameters["port"].annotation is QaPort

    tree = ast.parse(Path(qa.__file__).read_text())
    classes = {node.name: node for node in tree.body if isinstance(node, ast.ClassDef)}
    coordinator = classes["QaCoordinator"]
    port = classes["QaPort"]
    methods = {node.name for node in coordinator.body if isinstance(node, ast.FunctionDef)}
    declared = {node.name for node in port.body if isinstance(node, ast.FunctionDef)}
    assert self_attributes(coordinator) - {field.name for field in fields} - methods == set()
    assert self_attributes(coordinator, "self.port") == declared
    outside = [node for node in tree.body if node not in (coordinator, port)]
    assert [name for node in outside for name in ast.walk(node) if isinstance(name, ast.Name) and name.id == "self"] == []


@pytest.mark.usefixtures("every_wake_reaches_grok")
def test_a_revise_under_a_blocking_qa_gate_queues_the_review_fix_with_the_qa_failure(tmp_path: Path) -> None:
    run = Harness(tmp_path, dataclasses.replace(qa_config(), gate="block"))
    run.post("r1", ready(HEAD_A, body=scenarios("qa-1")), head=HEAD_A)
    run.poll()
    run.finish("codex", "v1")
    run.post("q1", qa_report(HEAD_A, "FAIL", body="| qa-1 | ac-1 | Failed | https://example.test/run/1 |\n"))
    run.finish("qa", "q1")
    run.poll()
    run.post("v1", verdict(HEAD_A, "REVISE"))
    run.poll(3)

    assert run.rows("SELECT head, arm, result FROM qa_runs") == [(HEAD_A, "primary", "FAIL")]
    with run.queue.connect() as connection:
        [fix] = connection.execute(
            "SELECT id, recipient, head, source_comment_id, detail FROM jobs WHERE action = 'fix'"
        ).fetchall()
        detail = json.loads(job_detail.load_row(connection, fix["id"], fix["detail"]))
    assert (fix["recipient"], fix["head"], fix["source_comment_id"]) == ("claude", HEAD_A, "v1")
    assert detail["instruction"] == "comment:v1"
    assert detail["qa_findings"]["failed"] == ["qa-1"]
    assert run.rows("SELECT workflow_state, review_round FROM ticket_state") == [("fixing", 1)]
