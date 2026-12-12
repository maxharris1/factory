import json

import pytest

from lib.change_classifier import Classification, Rejected, RejectReason, parse_classification

_STANDARD = {
    "risk_level": "low",
    "needs_human_risk": False,
    "risk_reason": "",
    "needs_human_decision": False,
    "decision_question": "",
    "ok_scope_preserved": None,
    "confidence": "medium",
}


def _reply(**changes: object) -> str:
    return json.dumps(_STANDARD | changes)


@pytest.mark.parametrize("wrapper", ["{}", "  ```json\n{}\n```\n", "```\r\n{}\r\n```"])
def test_parse_accepts_standard_classification(wrapper: str) -> None:
    assert parse_classification(wrapper.format(_reply())) == Classification(
        risk_level="low",
        needs_human_risk=False,
        risk_reason="",
        needs_human_decision=False,
        decision_question="",
        ok_scope_preserved=None,
        confidence="medium",
    )


@pytest.mark.parametrize("preserved", [True, False])
def test_parse_accepts_scope_check(preserved: bool) -> None:
    raw = _reply(ok_scope_preserved=preserved, risk_reason="Docs only", confidence="high")
    assert parse_classification(raw, scope_check=True) == Classification(
        "low", False, "Docs only", False, "", preserved, "high"
    )


def test_parse_accepts_text_at_limits() -> None:
    raw = _reply(
        risk_level="high",
        needs_human_risk=True,
        risk_reason="r" * 400,
        needs_human_decision=True,
        decision_question="q" * 300,
        confidence="low",
    )
    assert parse_classification(raw) == Classification("high", True, "r" * 400, True, "q" * 300, None, "low")


def test_parse_redacts_before_checking_lengths() -> None:
    token = "ghp_" + "a" * 410
    raw = _reply(
        needs_human_risk=True,
        risk_reason=f"Exposes {token}",
        needs_human_decision=True,
        decision_question=f"Rotate {token}?",
    )
    result = parse_classification(raw)
    assert isinstance(result, Classification)
    assert token not in repr(result)
    assert "Exposes [redacted" in result.risk_reason
    assert "Rotate [redacted" in result.decision_question


@pytest.mark.parametrize("missing", _STANDARD)
def test_parse_requires_every_key(missing: str) -> None:
    raw = json.dumps({key: value for key, value in _STANDARD.items() if key != missing})
    assert parse_classification(raw) == Rejected("missing-key")


@pytest.mark.parametrize(
    ("raw", "reason"),
    [
        ("not json", "not-json"),
        ("[]", "not-json"),
        (_reply() * 2, "not-json"),
        (f"```json\n{_reply()}\n```\n```\n{_reply()}\n```", "not-json"),
        ("\u00a0" + _reply(), "not-json"),
        (_reply(confidence=float("nan")), "not-json"),
        (_reply().replace("null", "1e999"), "not-json"),
        ('{"risk_level":"high",' + _reply()[1:], "duplicate-key"),
        (_reply(extra=True), "unknown-key"),
        (_reply(needs_human_risk=0), "wrong-type"),
        (_reply(needs_human_decision="false"), "wrong-type"),
        (_reply(risk_reason=None), "wrong-type"),
        (_reply(decision_question=[]), "wrong-type"),
        (_reply(confidence=1), "wrong-type"),
        (_reply(risk_level="medium"), "bad-enum"),
        (_reply(confidence="HIGH"), "bad-enum"),
        (_reply(risk_reason="a\nb"), "control"),
        (_reply(risk_reason="a\u0085b"), "control"),
        (_reply(decision_question="a\u202eb"), "control"),
        (_reply(risk_reason="r" * 401), "oversize"),
        (_reply(needs_human_decision=True, decision_question="q" * 301), "oversize"),
        (_reply(risk_reason="  "), "empty"),
        (_reply(decision_question="\u2003"), "empty"),
        (_reply(needs_human_risk=True), "reason-mismatch"),
        (_reply(needs_human_decision=True), "reason-mismatch"),
        (_reply(decision_question="Ship?"), "reason-mismatch"),
        (_reply(ok_scope_preserved=False), "scope-mismatch"),
    ],
)
def test_parse_rejects(raw: str, reason: RejectReason) -> None:
    assert parse_classification(raw) == Rejected(reason)


def test_parse_requires_boolean_for_scope_check() -> None:
    assert parse_classification(_reply(), scope_check=True) == Rejected("scope-mismatch")
    assert parse_classification(_reply(ok_scope_preserved=1), scope_check=True) == Rejected("wrong-type")
