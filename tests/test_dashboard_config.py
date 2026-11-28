from pathlib import Path

import pytest

from lib.dashboard_config import is_approver, is_bot_login, parse_dashboard
from lib.load import Finding
from tests.test_dashboard_push import BASE_ORCH, TARGET, run_orch


def _parse(push: dict) -> tuple[object, list[str]]:
    findings: list[Finding] = []
    config = parse_dashboard({"push": push}, findings)
    return config, [item.message for item in findings if item.severity == "error"]


@pytest.mark.parametrize("budget", [1, 5])
def test_qa_budget_gib_is_a_positive_integer_on_an_ssh_push(budget: int) -> None:
    config, errors = _parse({"transport": "ssh", "host": TARGET, "qa_budget_gib": budget})
    assert errors == []
    assert config.push.qa_budget_gib == budget


def test_qa_budget_gib_is_unset_by_default() -> None:
    config, _ = _parse({"transport": "ssh", "host": TARGET})
    assert config.push.qa_budget_gib is None


@pytest.mark.parametrize("budget", [0, -1, 1.5, "5", True, False])
def test_qa_budget_gib_refuses_anything_but_a_positive_integer(budget: object) -> None:
    config, errors = _parse({"transport": "ssh", "host": TARGET, "qa_budget_gib": budget})
    assert config is None
    assert errors == ["dashboard.push.qa_budget_gib must be a positive integer"]


def test_qa_budget_gib_is_only_for_ssh() -> None:
    config, errors = _parse({"transport": "none", "qa_budget_gib": 5})
    assert config is None
    assert errors == ["dashboard.push.qa_budget_gib is only for transport ssh"]


def test_check_config_accepts_a_qa_budget(tmp_path: Path) -> None:
    path = tmp_path / "orch.yml"
    push = f"dashboard:\n  push:\n    transport: ssh\n    host: {TARGET}\n    qa_budget_gib: 5\n"
    path.write_text(BASE_ORCH + push, encoding="utf-8")
    result = run_orch("check-config", "--orch", str(path))
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize(
    "push, message",
    [
        *[
            (f"transport: ssh\n    host: {TARGET}\n    qa_budget_gib: {budget}\n", "qa_budget_gib must be a positive integer")
            for budget in ("0", "-1", "1.5", '"5"', "true")
        ],
        ("transport: none\n    qa_budget_gib: 5\n", "qa_budget_gib is only for transport ssh"),
    ],
)
def test_check_config_refuses_a_bad_qa_budget(tmp_path: Path, push: str, message: str) -> None:
    path = tmp_path / "orch.yml"
    path.write_text(BASE_ORCH + f"dashboard:\n  push:\n    {push}", encoding="utf-8")
    result = run_orch("check-config", "--orch", str(path))
    assert result.returncode != 0
    assert f"dashboard.push.{message}" in result.stdout + result.stderr


@pytest.mark.parametrize(
    ("login", "expected"),
    [
        ("claude-bot", True),
        ("grok", True),
        ("CLAUDE-BOT", True),
        ("dependabot[bot]", True),
        ("max[BOT]", True),
        ("maxharris1", False),
        ("MaxHarris1", False),
    ],
)
def test_is_bot_login_matches_known_bots_and_bot_suffix_case_insensitively(
    login: str, expected: bool
) -> None:
    assert is_bot_login(login) is expected


@pytest.mark.parametrize(
    ("login", "approver"),
    [
        ("maxharris1", "maxharris1"),
        ("MaxHarris1", "maxharris1"),
        ("maxharris1", "MaxHarris1"),
    ],
)
def test_is_approver_accepts_the_configured_human_login_case_insensitively(
    login: str, approver: str
) -> None:
    assert is_approver(login, approver) is True


@pytest.mark.parametrize(
    ("login", "approver"),
    [
        ("someone-else", "maxharris1"),
        ("claude-bot", "maxharris1"),
        ("grok", "maxharris1"),
        ("CLAUDE-BOT", "maxharris1"),
        ("max[bot]", "max"),
        ("max[BOT]", "max"),
        ("max[bot]", "max[bot]"),
        ("max[BOT]", "max[BOT]"),
        ("claude-bot", "claude-bot"),
        ("CLAUDE-BOT", "claude-bot"),
        ("grok", "grok"),
        ("", "maxharris1"),
        ("maxharris1", ""),
        (" maxharris1", "maxharris1"),
        ("maxharris1", "maxharris1 "),
        (None, "maxharris1"),
        ("maxharris1", None),
        (123, "maxharris1"),
        ("maxharris1", 123),
        ("ß", "ss"),
        ("ss", "ß"),
    ],
)
def test_is_approver_refuses_bots_mismatches_and_invalid_inputs(
    login: object, approver: object
) -> None:
    assert is_approver(login, approver) is False
