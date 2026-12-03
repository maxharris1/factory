from __future__ import annotations

import ast
import dataclasses
import inspect
import json
import re
import types
import typing
from collections.abc import Callable, Iterable, Sequence
from pathlib import Path

import pytest

from lib import job_detail
from lib.dispatch import eval_log, followups, holds, inbox, linear_states, plan, qa, retry, review, schema, ship
from lib.dispatch.eval_log import EvalLog, EvalLogPort
from lib.dispatch.followups import Followups, FollowupsPort
from lib.dispatch.holds import HoldCoordinator, HoldPort
from lib.dispatch.inbox import InboxCoordinator, InboxPort
from lib.dispatch.linear_states import LinearStates, LinearStatesPort
from lib.dispatch.plan import PlanCoordinator, PlanPort
from lib.dispatch.qa import QaCoordinator, QaPort
from lib.dispatch.retry import RetryCoordinator, RetryPort
from lib.dispatch.review import ReviewCoordinator, ReviewPort
from lib.dispatch.schema import StateSchema
from lib.dispatch.ship import ShipCoordinator, ShipPort
from lib.dispatcher import Dispatcher
from lib.update_check import HeadDiff
from tests.qa_support import HEAD_A, Harness, qa_config, qa_report, ready, scenarios, verdict
from tests.spec_docs import spec_files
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
    assert (result, state, round_number, cap_extra, engine, grok) == (
        "queued-review-fix",
        "fixing",
        3,
        1,
        [("cap", "revise-3", "granted", None)],
        [],
    )
    [notice] = posted
    assert notice.startswith("Extra round 1: this round cut the open blocking findings to a new low")
    assert bodies == [notice]
    [row] = rows(flow)
    assert (row["rule"], row["notice_status"], row["head"]) == ("convergence-cap-grant", None, flow.head)
    assert (row["prior_blocking_count"], row["current_blocking_count"]) == (2, 1)

    flow.dispatcher.review.apply_engine_grants(flow.snapshot())
    assert flow.actions.posted == [notice]
    assert flow.state()["cap_extra"] == 1
    assert rows(flow) == [row]


@pytest.mark.parametrize("legacy_null_finding_ids", [False, True])
def test_a_later_convergence_cap_grant_keeps_prior_blocking_count_when_earlier_verdict_is_removed(
    tmp_path: Path, legacy_null_finding_ids: bool
) -> None:
    flow, result = new_low(tmp_path, 0)
    assert result == "queued-review-fix"
    flow.finish("claude")
    flow.review(4, cap=4)
    if legacy_null_finding_ids:
        with flow.queue.connect() as connection:
            connection.execute("UPDATE review_events SET finding_ids = NULL WHERE comment_id = 'revise-3'")
            connection.commit()
    flow.comments = [item for item in flow.comments if item.id != "revise-3"]

    assert flow.revise_with("4/4", flow.fresh(1)) == "queued-review-fix"

    recorded = [
        (row["subject"], row["prior_blocking_count"], row["current_blocking_count"])
        for row in rows(flow)
    ]
    assert recorded == [("revise-3", 2, 1), ("revise-4", 1, 1)]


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


def init_assigned_attributes(coordinator: ast.ClassDef) -> set[str]:
    init = next(
        node for node in coordinator.body if isinstance(node, ast.FunctionDef) and node.name == "__init__"
    )
    assigned: set[str] = set()
    for node in ast.walk(init):
        if isinstance(node, ast.Assign):
            targets = node.targets
        elif isinstance(node, ast.AnnAssign):
            targets = [node.target]
        else:
            continue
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


@dataclasses.dataclass(frozen=True)
class CollaboratorCase:
    attr: str
    module: types.ModuleType
    cls: type
    port_cls: type
    params: tuple[str, ...]
    own_state: frozenset[str] = frozenset()
    extra_classes: frozenset[str] = frozenset()


COLLABORATORS = [
    CollaboratorCase("review", review, ReviewCoordinator, ReviewPort, ("queue", "connect", "port")),
    CollaboratorCase("inbox", inbox, InboxCoordinator, InboxPort, ("queue", "connect", "port")),
    CollaboratorCase("eval_log", eval_log, EvalLog, EvalLogPort, ("state_path", "connect", "port")),
    CollaboratorCase("followups", followups, Followups, FollowupsPort, ("queue", "connect", "port")),
    CollaboratorCase(
        "linear_states",
        linear_states,
        LinearStates,
        LinearStatesPort,
        ("queue", "connect", "log", "port"),
        frozenset({"fresh"}),
    ),
    CollaboratorCase(
        "ship",
        ship,
        ShipCoordinator,
        ShipPort,
        ("queue", "connect", "port"),
        extra_classes=frozenset({"ReviewShipper"}),
    ),
    CollaboratorCase("plan", plan, PlanCoordinator, PlanPort, ("queue", "connect", "log", "port")),
    CollaboratorCase("retry", retry, RetryCoordinator, RetryPort, ("queue", "connect", "devices", "port")),
]


@pytest.mark.parametrize("case", COLLABORATORS, ids=lambda case: case.attr)
def test_collaborator_reaches_the_dispatcher_only_through_its_port(
    tmp_path: Path, case: CollaboratorCase
) -> None:
    dispatcher = EngineFlow(tmp_path, 0).dispatcher
    collaborator = getattr(dispatcher, case.attr)
    assert type(collaborator) is case.cls
    assert collaborator.port is dispatcher
    assert case.cls not in Dispatcher.__mro__
    assert [base for base in Dispatcher.__mro__ if base.__module__ == case.module.__name__] == []
    assert isinstance(dispatcher, case.port_cls)

    signature = inspect.signature(case.cls.__init__, eval_str=True)
    fields = list(signature.parameters.values())[1:]
    assert [field.name for field in fields] == list(case.params)
    assert [field.kind for field in fields] == [inspect.Parameter.KEYWORD_ONLY] * len(fields)
    assert all(field.annotation is not inspect.Parameter.empty for field in fields)
    assert signature.parameters["port"].annotation is case.port_cls

    assert case.module.__file__ is not None
    tree = ast.parse(Path(case.module.__file__).read_text())
    classes = {node.name: node for node in tree.body if isinstance(node, ast.ClassDef)}
    assert {case.port_cls.__name__, case.cls.__name__} <= set(classes)
    assert [name for name in classes if name.endswith("Mixin")] == []
    coordinator = classes[case.cls.__name__]
    methods = {node.name for node in coordinator.body if isinstance(node, ast.FunctionDef)}
    declared = port_members(classes[case.port_cls.__name__])
    assert case.own_state <= init_assigned_attributes(coordinator)
    assert self_attributes(coordinator) - {field.name for field in fields} - methods - case.own_state == set()
    assert self_attributes(coordinator, "self.port") == declared
    allowed = {classes[case.port_cls.__name__], coordinator, *(classes[name] for name in case.extra_classes)}
    outside = [node for node in tree.body if node not in allowed]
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


def test_the_ship_port_hands_the_coordinator_the_dispatchers_holds_and_qa(tmp_path: Path) -> None:
    dispatcher, _, _ = hold_setup(tmp_path)
    assert typing.get_type_hints(ShipPort)["holds"] is HoldCoordinator
    assert typing.get_type_hints(ShipPort)["qa"] is QaCoordinator
    assert dispatcher.ship.port.holds is dispatcher.holds
    assert dispatcher.ship.port.qa is dispatcher.qa


def test_the_retry_port_hands_the_coordinator_the_dispatchers_holds_and_qa(tmp_path: Path) -> None:
    dispatcher, _, _ = hold_setup(tmp_path)
    hints = typing.get_type_hints(RetryPort, localns=vars(holds))
    assert hints["holds"] is HoldCoordinator
    assert hints["qa"] is QaCoordinator
    assert dispatcher.retry.port.holds is dispatcher.holds
    assert dispatcher.retry.port.qa is dispatcher.qa


def test_the_state_schema_is_a_collaborator_that_calls_nothing_on_the_dispatcher(tmp_path: Path) -> None:
    dispatcher = EngineFlow(tmp_path, 0).dispatcher
    assert type(dispatcher.schema) is StateSchema
    assert StateSchema not in Dispatcher.__mro__
    assert [base for base in Dispatcher.__mro__ if base.__module__ == schema.__name__] == []
    assert dispatcher.schema.connect == dispatcher._connect
    assert dispatcher.schema.state_path == dispatcher.state_path

    signature = inspect.signature(StateSchema.__init__, eval_str=True)
    fields = list(signature.parameters.values())[1:]
    assert [field.name for field in fields] == ["state_path", "connect"]
    assert [field.kind for field in fields] == [inspect.Parameter.KEYWORD_ONLY] * 2
    assert all(field.annotation is not inspect.Parameter.empty for field in fields)

    tree = ast.parse(Path(schema.__file__).read_text())
    classes = {node.name: node for node in tree.body if isinstance(node, ast.ClassDef)}
    assert set(classes) == {"StateSchema"}
    methods = {node.name for node in classes["StateSchema"].body if isinstance(node, ast.FunctionDef)}
    assert self_attributes(classes["StateSchema"]) - {field.name for field in fields} - methods == set()

    dispatcher.schema.initialize()
    dispatcher.schema.initialize()
    with dispatcher.queue.connect() as connection:
        assert connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'ticket_state'"
        ).fetchone() is not None


def test_an_approve_ships_once_through_its_ship_intent(tmp_path: Path) -> None:
    dispatcher, queue, actions = hold_setup(tmp_path)
    hold_ready(dispatcher, queue, HOLD_HEAD)
    approved = hold_snapshot(hold_approve())

    dispatcher.process(approved)

    assert actions.merges == [(True, HOLD_HEAD)]
    assert dispatcher.ship.intent(approved, "approve-1") == (HOLD_HEAD, "merge", "completed")
    assert dispatcher.ship.replay_intent(
        approved, hold_approve(), HOLD_HEAD, "merge", (HOLD_HEAD, "merge", "completed")
    ) == (True, "ship-already-completed-merge")
    dispatcher.process(approved)
    assert actions.merges == [(True, HOLD_HEAD)]


def test_dispatcher_base_count() -> None:
    assert len(Dispatcher.__bases__) <= 12


def test_dispatcher_public_names_match_the_snapshot() -> None:
    assert {name for name in dir(Dispatcher) if not name.startswith("_")} == {
        "active_job_tickets",
        "clear_attention",
        "cycle_clock",
        "flag_attention",
        "gate_count",
        "grok_wake_skip",
        "is_stuck",
        "poll_once",
        "process",
        "reconcile_jobs",
        "record_poll_deferral",
        "record_poll_error",
        "record_poll_exception",
        "record_terminal",
        "unpolled_linear_tickets",
        "wake_grok_once",
        "watch_cycle",
    }


REPO_ROOT = Path(__file__).resolve().parent.parent
FENCED_CODE = re.compile(r"^```.*?^```[ \t]*$", re.MULTILINE | re.DOTALL)
PRIVATE_REF = re.compile(r"`(_[A-Za-z][A-Za-z0-9_]*)`")
MIXIN_REF = re.compile(r"`([A-Za-z][A-Za-z0-9_]*Mixin)`")
DECISION_LOG = "SPEC-decisions-2026-11-10.md"


def python_names(paths: Iterable[Path]) -> set[str]:
    names: set[str] = set()
    for path in paths:
        tree = ast.parse(path.read_text())
        for node in ast.walk(tree):
            if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                names.add(node.name)
            elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
                names.add(node.id)
            elif isinstance(node, ast.Attribute) and isinstance(node.ctx, ast.Store):
                names.add(node.attr)
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    names.add(alias.asname or alias.name.split(".")[0])
            elif isinstance(node, ast.ImportFrom):
                for alias in node.names:
                    if alias.name != "*":
                        names.add(alias.asname or alias.name)
    return names


def live_spec_text() -> str:
    index, *rest = spec_files()
    overview = index.parent / "architecture" / "overview.md"
    _, marker, live_spec = overview.read_text().partition("\n## 1. Goals\n")
    assert marker
    return "\n".join([live_spec, *(path.read_text() for path in rest if path != overview and path.name != DECISION_LOG)])


def test_live_spec_scan_covers_the_checklists_archive_but_not_the_decision_log() -> None:
    text = live_spec_text()
    assert "\n## 17. To-do checklist\n" in text
    assert "## Decisions on 2026-11-10 (ET)" not in text


def test_shipped_docs_reference_live_dispatcher_entry_points() -> None:
    lib_names = python_names((REPO_ROOT / "lib").rglob("*.py"))
    dispatch_names = python_names((REPO_ROOT / "lib/dispatch").rglob("*.py"))

    docs = {
        "docs/SPEC.md": (FENCED_CODE.sub("", live_spec_text()), lib_names),
        "lib/dispatch/README.md": (
            FENCED_CODE.sub("", (REPO_ROOT / "lib/dispatch/README.md").read_text()),
            dispatch_names,
        ),
        "README.md": (FENCED_CODE.sub("", (REPO_ROOT / "README.md").read_text()), lib_names),
    }

    owner_classes: dict[str, type] = {
        "Dispatcher": Dispatcher,
        "HoldCoordinator": HoldCoordinator,
        "QaCoordinator": QaCoordinator,
        "StateSchema": StateSchema,
        **{case.cls.__name__: case.cls for case in COLLABORATORS},
    }
    collaborator_attrs = {"holds", "qa", "schema", *(case.attr for case in COLLABORATORS)}
    attr_classes = {
        "holds": HoldCoordinator,
        **{case.attr: case.cls for case in COLLABORATORS if case.attr not in ("review", "plan")},
    }
    class_attr_ref = re.compile(rf"`({'|'.join(owner_classes)})\.([A-Za-z_][A-Za-z0-9_]*)`")
    attr_method_ref = re.compile(rf"`({'|'.join(attr_classes)})\.([A-Za-z_][A-Za-z0-9_]*)`")

    missing: list[str] = []
    for doc_name, (text, scope_names) in docs.items():
        for name in sorted(set(PRIVATE_REF.findall(text))):
            if name not in scope_names:
                missing.append(f"{doc_name}: `{name}`")
        for name in sorted(set(MIXIN_REF.findall(text))):
            if name not in dispatch_names:
                missing.append(f"{doc_name}: `{name}`")
        for cls_name, attr in sorted(set(class_attr_ref.findall(text))):
            if not (
                hasattr(owner_classes[cls_name], attr) or (cls_name == "Dispatcher" and attr in collaborator_attrs)
            ):
                missing.append(f"{doc_name}: `{cls_name}.{attr}`")
        for attr, method in sorted(set(attr_method_ref.findall(text))):
            if method != "py" and not hasattr(attr_classes[attr], method):
                missing.append(f"{doc_name}: `{attr}.{method}`")
    assert missing == []

    dispatch_readme = docs["lib/dispatch/README.md"][0]
    for case in COLLABORATORS:
        assert f"`{case.cls.__name__}`" in dispatch_readme
        assert f"`{case.port_cls.__name__}`" in dispatch_readme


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
    value_classes = {classes["NoRun"], classes["_RerunPlan"]}
    for cls_node in value_classes:
        field_names = {
            stmt.target.id
            for stmt in cls_node.body
            if isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name)
        }
        assert self_attributes(cls_node) <= field_names
    outside = [node for node in tree.body if node not in (coordinator, port, *value_classes)]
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
