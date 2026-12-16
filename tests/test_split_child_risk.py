from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from pathlib import Path

import pytest

from lib.dispatch.plan import _child_risk, _parent_contract, _render_split_child
from lib.dispatch.types import TrackedTicket
from lib.factory_md import HoldConfig
from lib.feeder import parse_intake
from lib.feeder.template import BODY_LIMIT
from lib.followups import SLICE_SECTIONS, SplitPart
from lib.intake_risk import INTAKE_RISK_TABLE, stored_risk
from tests.test_dispatch_split import LabeledSplitFlow
from tests.test_dispatcher import factory, ticket
from tests.test_plan_size import estimated, size_wakes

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
        read_issue_body: Callable[[], str | None] | None = None,
        fail_at: int = 0,
    ) -> None:
        self.risk = risk
        self.issue_body = issue_body
        self.read_issue_body = read_issue_body
        super().__init__(tmp_path, parent_labels=parent_labels, fail_at=fail_at)

    def snapshot(self) -> TrackedTicket:
        return replace(
            super().snapshot(),
            risk=self.risk,
            issue_body=self.issue_body,
            read_issue_body=self.read_issue_body,
        )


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


@pytest.mark.parametrize(
    ("cached_body", "refreshed_body", "expected_risk"),
    [
        (HIGH_BODY, LOW_BODY, "low"),
        (LOW_BODY, HIGH_BODY, "high"),
    ],
    ids=["high-to-low", "low-to-high"],
)
def test_split_retry_refreshes_stale_source_body_once_for_validation_and_filing(
    tmp_path: Path,
    cached_body: str,
    refreshed_body: str,
    expected_risk: str,
) -> None:
    current = [cached_body]
    reads = [0]

    def read_body() -> str:
        reads[0] += 1
        return current[0]

    flow = RiskSplitFlow(tmp_path, risk="low", issue_body=cached_body, read_issue_body=read_body)
    flow.actions.fail_label_read = True

    assert flow.plan("500", "ac=met", estimated(300, IMPL_SPLIT_PLAN)) == "auto-split"
    assert flow.actions.issues == {}
    assert flow.state()["workflow_state"] == "plan-check"

    current[0] = refreshed_body
    reads[0] = 0
    flow.poll()

    assert reads[0] == 1
    assert flow.actions.label_reads == [4874]
    assert list(flow.actions.issues) == [300, 301]
    for _, filed_body, labels in flow.actions.issues.values():
        assert f"Risk: {expected_risk}\n" in filed_body
        assert parse_intake(filed_body, labels).risk == expected_risk
    assert flow.state()["workflow_state"] == "abandoned"


def test_split_transient_source_body_read_failure_retries_without_filing_stale_risk(tmp_path: Path) -> None:
    responses: list[str | None] = [None, HIGH_BODY]
    flow = RiskSplitFlow(tmp_path, risk="low", issue_body=LOW_BODY)
    flow.read_issue_body = lambda: responses.pop(0)

    assert flow.plan("500", "ac=met", estimated(300, IMPL_SPLIT_PLAN)) == "auto-split"
    assert flow.actions.issues == {}
    assert flow.state()["workflow_state"] == "plan-check"

    flow.poll()

    assert list(flow.actions.issues) == [300, 301]
    for _, filed_body, labels in flow.actions.issues.values():
        assert "Risk: high\n" in filed_body
        assert parse_intake(filed_body, labels).risk == "high"
    assert flow.state()["workflow_state"] == "abandoned"


def test_split_partial_filing_retry_uses_refreshed_source_body_for_new_child(tmp_path: Path) -> None:
    current = [LOW_BODY]
    flow = RiskSplitFlow(
        tmp_path,
        risk="low",
        issue_body=LOW_BODY,
        read_issue_body=lambda: current[0],
        fail_at=2,
    )

    assert flow.plan("500", "ac=met", estimated(300, IMPL_SPLIT_PLAN)) == "auto-split"
    assert list(flow.actions.issues) == [300]
    assert parse_intake(flow.actions.issues[300][1], flow.actions.issues[300][2]).risk == "low"
    assert flow.state()["workflow_state"] == "plan-check"

    current[0] = HIGH_BODY
    flow.poll()

    assert list(flow.actions.issues) == [300, 301]
    assert parse_intake(flow.actions.issues[300][1], flow.actions.issues[300][2]).risk == "low"
    assert "Risk: high\n" in flow.actions.issues[301][1]
    assert parse_intake(flow.actions.issues[301][1], flow.actions.issues[301][2]).risk == "high"
    assert flow.state()["workflow_state"] == "abandoned"


def test_split_rejects_before_filing_when_label_or_refreshed_body_pushes_child_over_feeder_limit(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    sections = "".join(f"\n## {heading}\n\nSee #42.\n" for heading in SLICE_SECTIONS)
    low_body = LOW_BODY + sections
    high_body = HIGH_BODY + sections
    plan = IMPL_SPLIT_PLAN.replace("### Gate\n", "### Gate\nGoal: " + "g" * 19596 + "\n")

    labeled = RiskSplitFlow(
        tmp_path / "label-high",
        risk="low",
        issue_body=low_body,
        parent_labels=("factory:ready", "risk:high"),
    )
    assert labeled.plan("500", "ac=met", estimated(300, plan)) == "waiting-max-size"
    assert labeled.actions.issues == {}
    assert labeled.actions.label_reads == [4874]
    assert labeled.state()["workflow_state"] == "waiting-max"
    assert len(size_wakes(labeled)) == 1
    assert f"too-long: 20141 characters, the feeder cuts at {BODY_LIMIT}" in capsys.readouterr().err

    refreshed = RiskSplitFlow(
        tmp_path / "refreshed-high",
        risk="low",
        issue_body=low_body,
        read_issue_body=lambda: high_body,
    )
    assert refreshed.plan("500", "ac=met", estimated(300, plan)) == "waiting-max-size"
    assert refreshed.actions.issues == {}
    assert refreshed.actions.label_reads == [4874]
    assert refreshed.state()["workflow_state"] == "waiting-max"
    assert len(size_wakes(refreshed)) == 1
    assert f"too-long: 20141 characters, the feeder cuts at {BODY_LIMIT}" in capsys.readouterr().err

    low_control = RiskSplitFlow(
        tmp_path / "low-control",
        risk="low",
        issue_body=low_body,
        parent_labels=("factory:ready",),
    )
    assert low_control.plan("500", "ac=met", estimated(300, plan)) == "auto-split"
    assert list(low_control.actions.issues) == [300, 301]
    assert len(low_control.actions.issues[300][1]) == BODY_LIMIT - 1
