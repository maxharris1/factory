from __future__ import annotations

import math

import pytest

from lib import qa_exploration

_IDENTITY = {"run_id": "run-1", "lane": 1, "commit": "abc1234"}
_ALLOWED = frozenset({"list-last-item"})
_RESET_COMMAND = "make seed"


def _observation(probe: str = "list-last-item") -> dict[str, object]:
    return {
        "probe": probe,
        "steps": ["Open the list", "Scroll to the bottom"],
        "observed": "Last item visible",
        "counterevidence": None,
        "artifacts": [],
    }


def _record(**overrides: object) -> dict[str, object]:
    return {
        **_IDENTITY,
        "started_at": "2026-12-14T10:00:00Z",
        "ended_at": "2026-12-14T10:01:00Z",
        "stopped": "charter-done",
        "observations": [_observation()],
        "reset": {"command": _RESET_COMMAND, "exit_code": 0},
        **overrides,
    }


def _parse(data: dict[str, object], *, actions: int = 4) -> qa_exploration.Exploration | qa_exploration.Refused:
    return qa_exploration.parse_record(
        data,
        **_IDENTITY,
        allowed=_ALLOWED,
        actions=actions,
        minutes=2,
        expected_reset=_RESET_COMMAND,
        resolve_artifact=lambda _item: None,
    )


@pytest.mark.parametrize(
    ("remaining_seconds", "minutes", "expected"),
    [
        ((2 + qa_exploration.HANDOVER_MARGIN_MINUTES) * 60, 2, True),
        (float((2 + qa_exploration.HANDOVER_MARGIN_MINUTES) * 60), 2, True),
        ((2 + qa_exploration.HANDOVER_MARGIN_MINUTES) * 60 + 1, 2, True),
        ((2 + qa_exploration.HANDOVER_MARGIN_MINUTES) * 60 - 1, 2, False),
        ((2 + qa_exploration.HANDOVER_MARGIN_MINUTES) * 60 - 0.5, 2, False),
        (math.nan, 2, False),
        (math.inf, 2, False),
        (-math.inf, 2, False),
        (-1, 2, False),
        (-600.0, 2, False),
        (0, 2, False),
        (600, 0, False),
        (600, -1, False),
        (600, -10, False),
        (True, 1, False),
        (False, 1, False),
        (600, True, False),
        (600, False, False),
        (600, 2.0, False),
        ("600", 2, False),
        (None, 2, False),
    ],
)
def test_has_handover_reserve_boundary_and_non_finite_inputs(
    remaining_seconds: object, minutes: object, expected: bool
) -> None:
    assert qa_exploration.has_handover_reserve(remaining_seconds, minutes) is expected


def test_parse_record_keeps_probe_error_and_refuses_crashed() -> None:
    parsed = _parse(_record(stopped="probe-error", observations=[_observation(), _observation("invented-probe")]))
    assert isinstance(parsed, qa_exploration.Exploration)
    assert parsed.stopped == "probe-error"
    assert [obs.probe for obs in parsed.observations] == ["list-last-item"]
    assert parsed.dropped_out_of_charter == 1
    assert "stopped: probe-error" in qa_exploration.render(parsed, lane=1)

    over_budget = _parse(_record(stopped="probe-error", observations=[_observation(), _observation()]), actions=1)
    assert isinstance(over_budget, qa_exploration.Exploration)
    assert over_budget.dropped_over_budget == 1
    assert over_budget.stopped == "action-budget"

    refused = _parse(_record(stopped="crashed"))
    assert refused == qa_exploration.Refused("malformed exploration record")

    offer = qa_exploration.Offer(charters=(), minutes=2, actions=4, reset=_RESET_COMMAND)
    assert "probe-error" not in qa_exploration.brief_section(offer, timeout_minutes=10)


@pytest.mark.parametrize(
    ("reset", "expected", "phrase"),
    [
        ({"command": _RESET_COMMAND, "exit_code": 0}, True, "reset confirmed"),
        ({"command": _RESET_COMMAND, "exit_code": 0, "verified": True}, True, "reset confirmed"),
        ({"command": _RESET_COMMAND, "exit_code": 0, "verified": False}, False, "reset unconfirmed"),
        ({"command": _RESET_COMMAND, "exit_code": 0, "verified": "true"}, False, "reset unconfirmed"),
        ({"command": _RESET_COMMAND, "exit_code": 0, "verified": 1}, False, "reset unconfirmed"),
        ({"command": _RESET_COMMAND, "exit_code": 0, "verified": None}, False, "reset unconfirmed"),
    ],
)
def test_reset_verified_flag_controls_confirmation_and_rendering(
    reset: dict[str, object], expected: bool, phrase: str
) -> None:
    parsed = _parse(_record(reset=reset))
    assert isinstance(parsed, qa_exploration.Exploration)
    assert parsed.reset_confirmed is expected
    assert phrase in qa_exploration.render(parsed, lane=1)
