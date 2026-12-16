from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest

from lib.dispatch.plan import _child_risk, _parent_contract, _render_split_child
from lib.dispatch.types import TrackedTicket
from lib.factory_md import HoldConfig
from lib.feeder import parse_intake
from lib.followups import SplitPart
from lib.intake_risk import INTAKE_RISK_TABLE, stored_risk
from tests.test_dispatch_split import LabeledSplitFlow
from tests.test_dispatcher import factory, ticket
from tests.test_plan_size import estimated

PLAN_URL = "https://github.com/owner/repo/pull/42#issuecomment-500"

HIGH_BODY = (
    "Risk: high\n"
    "Plan first: yes\n"
    "Depends on: none\n\n"
    "## Acceptance criteria\n"
    "- Gate honors the check.\n"
    "- Worker honors the check.\n"
)

LOW_BODY = (
    "Risk: low\n"
    "Plan first: yes\n"
    "Depends on: none\n\n"
    "## Acceptance criteria\n"
    "- Gate honors the check.\n"
    "- Worker honors the check.\n"
)

MISSING_RISK_BODY = (
    "Plan first: yes\n"
    "Depends on: none\n\n"
    "## Acceptance criteria\n"
    "- Gate honors the check.\n"
    "- Worker honors the check.\n"
)

IMPL_SPLIT_PLAN = (
    "## Plan\n"
    "- ac-1: Gate honors it.\n"
    "- ac-2: Worker honors it.\n\n"
    "## Proposed split\n\n"
    "### Gate\n"
    "- ac-1: review: lib/dispatch/qa.py honors it.\n\n"
    "Estimate: 140\n\n"
    "### Worker\n"
    "- ac-2: review: lib/dispatch/plan.py honors it.\n\n"
    "Estimate: 160\n"
)


class RiskSplitFlow(LabeledSplitFlow):
    def __init__(
        self,
        tmp_path: Path,
        *,
        risk: str = "low",
        issue_body: str | None = None,
        parent_labels: tuple[str, ...] = ("factory:ready",),
    ) -> None:
        self.risk = risk
        self.issue_body = issue_body
        super().__init__(tmp_path, parent_labels=parent_labels)

    def snapshot(self) -> TrackedTicket:
        return replace(super().snapshot(), risk=self.risk, issue_body=self.issue_body)


def _render(
    parent: TrackedTicket,
    part: SplitPart,
    *,
    number: int = 1,
    parent_labels: tuple[str, ...] = (),
) -> str:
    _, body = _render_split_child(
        parent,
        contract=_parent_contract(parent),
        plan_url=PLAN_URL,
        comment_id="500",
        number=number,
        part=part,
        depends_on=(),
        journeys=(),
        design_refs=(),
        parent_labels=parent_labels,
    )
    return body


def test_stale_low_registration_with_high_body_files_high_impl_child(tmp_path: Path) -> None:
    parent = replace(ticket(risk="low"), issue_body=HIGH_BODY)
    part = SplitPart("Gate", ("ac-1: review: lib/dispatch/qa.py honors it",), None, None)

    assert _child_risk(parent, part) == "high"
    body = _render(parent, part)
    assert "Risk: high\n" in body
    assert parse_intake(body, ("factory:ready",)).risk == "high"

    flow = RiskSplitFlow(tmp_path, risk="low", issue_body=HIGH_BODY)
    assert flow.plan("500", "ac=met", estimated(300, IMPL_SPLIT_PLAN)) == "auto-split"
    assert list(flow.actions.issues) == [300, 301]
    for _, filed_body, labels in flow.actions.issues.values():
        assert "Risk: high\n" in filed_body
        assert parse_intake(filed_body, labels).risk == "high"


def test_stale_low_registration_with_risk_high_label_files_high_impl_child(tmp_path: Path) -> None:
    parent = replace(ticket(risk="low"), issue_body=LOW_BODY)
    part = SplitPart("Gate", ("ac-1: review: lib/dispatch/qa.py honors it",), None, None)

    assert _child_risk(parent, part, parent_labels=("risk:high",)) == "high"
    body = _render(parent, part, parent_labels=("risk:high",))
    assert "Risk: high\n" in body
    assert parse_intake(body, ("factory:ready",)).risk == "high"

    flow = RiskSplitFlow(
        tmp_path,
        risk="low",
        issue_body=LOW_BODY,
        parent_labels=("factory:ready", "risk:high"),
    )
    assert flow.plan("500", "ac=met", estimated(300, IMPL_SPLIT_PLAN)) == "auto-split"
    assert list(flow.actions.issues) == [300, 301]
    assert flow.actions.label_reads == [4874]
    for _, filed_body, labels in flow.actions.issues.values():
        assert labels == ("factory:ready",)
        assert "Risk: high\n" in filed_body
        assert parse_intake(filed_body, labels).risk == "high"


@pytest.mark.parametrize(
    ("path", "hold_paths", "expected"),
    [
        ("tests/test_a.py", (), "low"),
        ("docs/guide.md", (), "low"),
        ("tests/held/test_a.py", ("tests/held/",), "high"),
    ],
    ids=["tests-only", "docs-only", "held-tests-path"],
)
def test_stale_low_parent_tests_only_and_docs_only_parts_stay_low(
    path: str,
    hold_paths: tuple[str, ...],
    expected: str,
) -> None:
    cfg = replace(factory(), hold=HoldConfig(paths=hold_paths) if hold_paths else None)
    body_parent = replace(ticket(risk="low", factory_config=cfg), issue_body=HIGH_BODY)
    label_parent = replace(ticket(risk="low", factory_config=cfg), issue_body=LOW_BODY)
    part = SplitPart("Docs or tests", (f"ac-1: review: Update {path}.",), None, None)

    assert _child_risk(body_parent, part) == expected
    assert f"Risk: {expected}\n" in _render(body_parent, part)
    assert _child_risk(label_parent, part, parent_labels=("risk:high",)) == expected
    assert f"Risk: {expected}\n" in _render(label_parent, part, parent_labels=("risk:high",))


def test_stale_low_parent_part_with_own_high_risk_stays_high() -> None:
    parent = replace(ticket(risk="low"), issue_body=HIGH_BODY)
    part = SplitPart("Tests", ("ac-1: review: Update tests/test_a.py.",), None, None, risk="high")

    assert _child_risk(parent, part) == "high"
    body = _render(parent, part)
    assert "Risk: high\n" in body
    assert parse_intake(body, ("factory:ready",)).risk == "high"


def test_high_registration_high_body_keeps_6015_shape() -> None:
    parts = (
        SplitPart("Gate", ("ac-1: review: lib/dispatch/qa.py honors it.",), None, None),
        SplitPart("Plan", ("ac-2: review: lib/dispatch/plan.py honors it.",), None, None),
        SplitPart("Queue", ("ac-3: review: lib/queue.py honors it.",), None, None),
        SplitPart("Controls", ("ac-4: review: tests/test_controls.py covers it.",), None, None),
    )
    high_body_parent = replace(ticket(risk="high"), issue_body=HIGH_BODY)
    no_risk_parent = replace(ticket(risk="high"), issue_body=MISSING_RISK_BODY)
    low_body_parent = replace(ticket(risk="high"), issue_body=LOW_BODY)

    assert [_child_risk(high_body_parent, part) for part in parts] == ["high", "high", "high", "low"]
    assert [_child_risk(low_body_parent, part) for part in parts] == ["high", "high", "high", "low"]
    for number, part in enumerate(parts, 1):
        assert _render(high_body_parent, part, number=number) == _render(no_risk_parent, part, number=number)


@pytest.mark.parametrize(
    "issue_body",
    [LOW_BODY, MISSING_RISK_BODY, None],
    ids=["low-body", "missing-risk", "no-body"],
)
def test_low_registration_with_low_or_missing_body_risk_files_low(issue_body: str | None) -> None:
    parent = replace(ticket(risk="low"), issue_body=issue_body)
    part = SplitPart("Gate", ("ac-1: review: lib/dispatch/qa.py honors it.",), None, None)

    assert _child_risk(parent, part) == "low"
    body = _render(parent, part)
    assert "Risk: low\n" in body
    assert parse_intake(body, ("factory:ready",)).risk == "low"


def test_split_leaves_stored_intake_risk_row_unchanged(tmp_path: Path) -> None:
    flow = RiskSplitFlow(tmp_path, risk="low", issue_body=HIGH_BODY)
    with flow.queue.connect() as connection:
        connection.execute(
            f"INSERT INTO {INTAKE_RISK_TABLE} (repo, ticket_id, risk) VALUES (?, ?, ?)",
            ("owner/repo", "42", "low"),
        )
        connection.commit()

    assert flow.plan("500", "ac=met", estimated(300, IMPL_SPLIT_PLAN)) == "auto-split"
    assert list(flow.actions.issues) == [300, 301]
    for _, filed_body, labels in flow.actions.issues.values():
        assert "Risk: high\n" in filed_body
        assert parse_intake(filed_body, labels).risk == "high"

    with flow.queue.connect() as connection:
        assert stored_risk(connection, "owner/repo", "42") == "low"
    assert flow.snapshot().risk == "low"
