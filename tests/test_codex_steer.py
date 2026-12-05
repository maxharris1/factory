from pathlib import Path

import pytest

from lib.harnesses.codex_steer import (
    APP_SERVER,
    OPTION_RULES,
    AppServerLaunch,
    Refusal,
    launch,
)

WORKTREE = Path("/jobs/job-1")
DEFAULT_THREAD = {
    "cwd": "/jobs/job-1",
    "sandbox": "read-only",
    "approvalPolicy": "never",
    "ephemeral": False,
}


def _launched(*words: str) -> AppServerLaunch:
    result = launch(["/usr/local/bin/codex", *words], WORKTREE)
    assert isinstance(result, AppServerLaunch), result
    return result


ROWS = [
    pytest.param(["-c", "model_reasoning_effort=high"], ["-c", "model_reasoning_effort=high"], {}, id="effort"),
    pytest.param(["--config", 'model_provider="ollama"'], ["-c", 'model_provider="ollama"'], {}, id="config-long"),
    pytest.param(["--config=model_reasoning_effort=low"], ["-c", "model_reasoning_effort=low"], {}, id="config-equals"),
    pytest.param(["-m", "gpt-5.5"], ["-c", 'model="gpt-5.5"'], {}, id="model"),
    pytest.param(["--model", "gpt-5.5"], ["-c", 'model="gpt-5.5"'], {}, id="model-long"),
    pytest.param(["-s", "workspace-write"], [], {"sandbox": "workspace-write"}, id="sandbox"),
    pytest.param(["--sandbox", "danger-full-access"], [], {"sandbox": "danger-full-access"}, id="sandbox-long"),
    pytest.param(["-sworkspace-write"], [], {"sandbox": "workspace-write"}, id="sandbox-joined"),
    pytest.param(["-s=workspace-write"], [], {"sandbox": "workspace-write"}, id="sandbox-short-equals"),
    pytest.param(["-m=gpt-5.5"], ["-c", 'model="gpt-5.5"'], {}, id="model-short-equals"),
    pytest.param(
        ["-c=model_reasoning_effort=high"], ["-c", "model_reasoning_effort=high"], {}, id="effort-short-equals"
    ),
    pytest.param(["-C=sub/dir"], [], {"cwd": "/jobs/job-1/sub/dir"}, id="cd-short-equals"),
    pytest.param(["-a=never"], [], {"approvalPolicy": "never"}, id="approval-short-equals"),
    pytest.param(
        ["-c", 'sandbox_mode="workspace-write"'],
        ["-c", 'sandbox_mode="workspace-write"'],
        {"sandbox": "workspace-write"},
        id="sandbox-config",
    ),
    pytest.param(["--full-auto"], [], {"sandbox": "workspace-write"}, id="full-auto"),
    pytest.param(
        ["--dangerously-bypass-approvals-and-sandbox"],
        [],
        {"sandbox": "danger-full-access", "approvalPolicy": "never"},
        id="bypass",
    ),
    pytest.param(["--yolo"], [], {"sandbox": "danger-full-access", "approvalPolicy": "never"}, id="yolo"),
    pytest.param(
        ["-c", "sandbox_mode=danger-full-access"],
        ["-c", "sandbox_mode=danger-full-access"],
        {"sandbox": "danger-full-access"},
        id="sandbox-config-bare",
    ),
    pytest.param(
        ["-c", 'sandbox_mode = "workspace-write" # pinned'],
        ["-c", 'sandbox_mode = "workspace-write" # pinned'],
        {"sandbox": "workspace-write"},
        id="sandbox-config-comment",
    ),
    pytest.param(["-a", "never"], [], {"approvalPolicy": "never"}, id="approval"),
    pytest.param(["--ask-for-approval", "never"], [], {"approvalPolicy": "never"}, id="approval-long"),
    pytest.param(
        ["-c", "approval_policy='never'"],
        ["-c", "approval_policy='never'"],
        {"approvalPolicy": "never"},
        id="approval-config",
    ),
    pytest.param(["-C", "sub/dir"], [], {"cwd": "/jobs/job-1/sub/dir"}, id="cd-relative"),
    pytest.param(["--cd", "/elsewhere"], [], {"cwd": "/elsewhere"}, id="cd-absolute"),
    pytest.param(["--json"], [], {}, id="json"),
    pytest.param(["--experimental-json"], [], {}, id="experimental-json"),
    pytest.param(["--skip-git-repo-check"], [], {}, id="skip-git-repo-check"),
    pytest.param(["--color", "never"], [], {}, id="color"),
]


@pytest.mark.parametrize("option,carried,thread", ROWS)
def test_launch_maps_each_option_row(option: list[str], carried: list[str], thread: dict) -> None:
    result = _launched("exec", *option, "-")
    assert result.argv == ("/usr/local/bin/codex", *carried, *APP_SERVER)
    assert result.thread == {**DEFAULT_THREAD, **thread}
    assert result.prompt is None


def test_every_mapped_option_in_the_table_has_a_row_case() -> None:
    tested = {param.values[0][0].split("=")[0] for param in ROWS}
    mapped = {name for name, rule in OPTION_RULES.items() if rule.effect is not None}
    assert mapped <= tested


REFUSED = sorted(name for name, rule in OPTION_RULES.items() if rule.effect is None)


def test_the_refused_options_are_the_ones_with_no_app_server_form() -> None:
    assert REFUSED == sorted(
        [
            "--add-dir",
            "-p", "--profile",
            "-i", "--image",
            "-o", "--output-last-message",
            "--output-schema",
        ]
    )


@pytest.mark.parametrize("option", REFUSED)
def test_launch_refuses_each_option_with_no_app_server_form(option: str) -> None:
    result = launch(["codex", "exec", "--json", option, "value", "-"], WORKTREE)
    assert result == Refusal(option, "has no app-server form")
    assert str(result) == f"steering off: {option} has no app-server form"


@pytest.mark.parametrize(
    "word,option", [("--add-dir=/state", "--add-dir"), ("-ishot.png", "-i"), ("-i=shot.png", "-i")]
)
def test_launch_refuses_a_refused_option_in_its_joined_form(word: str, option: str) -> None:
    assert launch(["codex", "exec", word, "-"], WORKTREE) == Refusal(option, "has no app-server form")


def test_launch_refuses_an_option_with_no_row() -> None:
    assert launch(["codex", "exec", "--oss", "-"], WORKTREE) == Refusal(
        "--oss", "is not an exec option steering knows"
    )


def test_launch_refuses_an_option_missing_its_value() -> None:
    assert launch(["codex", "exec", "-m"], WORKTREE) == Refusal("-m", "has no value")


def test_launch_refuses_a_value_on_a_flag() -> None:
    assert launch(["codex", "exec", "--json=yes", "-"], WORKTREE) == Refusal(
        "--json", "takes no value"
    )


@pytest.mark.parametrize(
    "argv",
    [["codex", "login"], ["codex"], ["env", "codex", "exec", "-"], []],
    ids=["other-subcommand", "bare", "wrapper", "empty"],
)
def test_launch_refuses_a_command_that_is_not_codex_exec(argv: list[str]) -> None:
    result = launch(argv, WORKTREE)
    assert isinstance(result, Refusal)
    assert result.reason == "is not a codex exec command"


def test_launch_refuses_a_second_prompt_word() -> None:
    assert launch(["codex", "exec", "one", "two"], WORKTREE) == Refusal(
        "two", "is a second prompt"
    )


def test_launch_carries_a_positional_prompt() -> None:
    assert _launched("exec", "--json", "fix the bug").prompt == "fix the bug"


def test_launch_carries_the_prompt_after_a_double_dash() -> None:
    assert _launched("exec", "--", "-not an option").prompt == "-not an option"
    assert _launched("exec", "--", "review").prompt == "review"


def test_launch_reads_the_brief_from_stdin_with_no_prompt_or_a_dash() -> None:
    assert _launched("exec").prompt is None
    assert _launched("exec", "-").prompt is None


def test_launch_takes_global_options_before_exec_and_its_alias() -> None:
    result = _launched("-c", "model_provider=openai", "e", "-m", "o4", "-")
    assert result.argv == (
        "/usr/local/bin/codex",
        "-c", "model_provider=openai",
        "-c", 'model="o4"',
        *APP_SERVER,
    )


def test_launch_keeps_routed_model_and_effort_in_order() -> None:
    result = _launched(
        "exec", "--json", "--skip-git-repo-check", "-s", "workspace-write",
        "-m", "gpt-5.5", "-c", "model_reasoning_effort=xhigh", "-",
    )
    assert result.argv == (
        "/usr/local/bin/codex",
        "-c", 'model="gpt-5.5"',
        "-c", "model_reasoning_effort=xhigh",
        "app-server", "--listen", "stdio://",
    )
    assert result.thread == {**DEFAULT_THREAD, "sandbox": "workspace-write"}


@pytest.mark.parametrize(
    "options,sandbox",
    [
        (["-s", "read-only", "-c", "sandbox_mode=workspace-write"], "read-only"),
        (["--full-auto", "-c", "sandbox_mode=danger-full-access"], "danger-full-access"),
        (["-s", "read-only", "--full-auto"], "read-only"),
        (["-s", "workspace-write", "-s", "danger-full-access"], "danger-full-access"),
        (["--yolo", "-s", "read-only"], "danger-full-access"),
    ],
    ids=["flag-beats-config", "config-beats-full-auto", "flag-beats-full-auto", "last-flag", "bypass-wins"],
)
def test_launch_resolves_the_sandbox_as_codex_sandbox_does(options: list[str], sandbox: str) -> None:
    assert _launched("exec", *options, "-").thread["sandbox"] == sandbox


@pytest.mark.parametrize(
    "option,value",
    [
        ("-a", "on-request"),
        ("--ask-for-approval", "untrusted"),
        ("-c", 'approval_policy="on-failure"'),
    ],
)
def test_launch_refuses_an_approval_policy_nothing_answers(option: str, value: str) -> None:
    result = launch(["codex", "exec", option, value, "-"], WORKTREE)
    assert isinstance(result, Refusal)
    assert result.option == option
    assert "approvals that nothing answers" in result.reason


@pytest.mark.parametrize(
    "option,value",
    [("-s", "bogus"), ("--sandbox", "readonly"), ("-c", 'sandbox_mode="full"')],
)
def test_launch_refuses_an_unknown_sandbox(option: str, value: str) -> None:
    result = launch(["codex", "exec", option, value, "-"], WORKTREE)
    assert isinstance(result, Refusal)
    assert result.option == option
    assert result.reason.startswith("names an unknown sandbox")


@pytest.mark.parametrize("subcommand", ["resume", "review", "help"])
def test_launch_refuses_an_exec_subcommand(subcommand: str) -> None:
    assert launch(["codex", "exec", "--json", subcommand, "abc"], WORKTREE) == Refusal(
        subcommand, "is an exec subcommand"
    )


def test_launch_uses_the_last_cd() -> None:
    assert _launched("exec", "-C", "a", "--cd", "b", "-").thread["cwd"] == "/jobs/job-1/b"
