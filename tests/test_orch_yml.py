from dataclasses import replace
from pathlib import Path
import urllib.request
from urllib.parse import urlsplit

import pytest

from lib.orch_yml import (
    DEFAULT_JOB_TIMEOUT_MINUTES,
    POLL_SECONDS,
    ChangeClassifierSettings,
    DriverInbox,
    SecurityScanSettings,
    WaitBriefConfig,
    load_approvals,
    load_orch_yml,
    resolve_job_timeout,
)

ROOT = Path(__file__).resolve().parents[1]


def test_repo_orch_yml_lists_projects_and_polls_github_every_30_seconds(
    tmp_path: Path,
) -> None:
    configured = tmp_path / "orch.yml"
    configured.write_text(
        (ROOT / "orch.yml").read_text(encoding="utf-8").replace(
            "REPLACE_WITH_LINEAR_PROJECT_ID",
            "test-linear-project-id",
        ),
        encoding="utf-8",
    )
    config, findings = load_orch_yml(configured)
    assert findings == []
    assert config is not None
    assert config.poll_seconds == 30
    assert POLL_SECONDS == 60
    assert config.job_timeout is None
    assert config.linear is not None
    assert config.linear.api_key_env == "LINEAR_API_KEY"
    assert config.grok is not None
    assert config.grok.webhook_url_env == "FACTORY_WEBHOOK_URL"
    assert config.grok.webhook_key_env == "FACTORY_WEBHOOK_KEY"
    assert config.grok.webhook_auth_env == "FACTORY_WEBHOOK_AUTH"
    assert config.trusted_logins == {
        "maxharris1": frozenset(
            {"grok-bot", "claude-bot", "codex-bot", "cursor-bot", "gemini-bot"}
        )
    }
    assert config.trusted_linear_users == {}
    assert [project.repo for project in config.projects] == [
        "aut0-code/aut0",
        "maxharris1/Cleffy",
        "maxharris1/tracy-harris-coaching",
        "maxharris1/factory",
        "maxharris1/coo",
    ]
    assert config.projects[0].job_timeout == 150
    assert resolve_job_timeout(config, "aut0-code/aut0") == 150
    for project in config.projects[1:3]:
        assert project.job_timeout is None
        assert resolve_job_timeout(config, project.repo) == DEFAULT_JOB_TIMEOUT_MINUTES == 60
    assert config.projects[3].job_timeout == 120
    assert resolve_job_timeout(config, "maxharris1/factory") == 120
    assert config.projects[0].factory_ref == "dev"
    assert config.projects[0].linear_project_ids == frozenset({"test-linear-project-id"})
    assert config.projects[0].linear_ready_for_review is True
    assert config.projects[0].grok_bot == "offer-brief-project"


def test_placeholder_linear_project_id_is_rejected() -> None:
    config, findings = load_orch_yml(ROOT / "orch.yml")

    assert config is None
    assert any(
        "linear_project_id must be a project id" in finding.message
        for finding in findings
    )


def test_placeholder_linear_project_id_can_be_allowed_for_validation() -> None:
    config, findings = load_orch_yml(
        ROOT / "orch.yml",
        allow_placeholders=True,
    )

    assert [finding.message for finding in findings] == [
        "accepted placeholder projects[0].linear_project_id"
    ]
    assert config is not None
    assert (
        config.projects[0].linear_project_ids
        == frozenset({"REPLACE_WITH_LINEAR_PROJECT_ID"})
    )


def test_minimal_example_has_no_extra_required_fields() -> None:
    config, findings = load_orch_yml(ROOT / "config/orch.example.yml")
    assert findings == []
    assert config is not None
    assert config.poll_seconds == 30
    assert config.job_timeout is None
    assert config.projects[0].repo == "owner/name"
    assert config.projects[0].job_timeout is None
    assert config.projects[0].linear_ready_for_review is False
    assert resolve_job_timeout(config, "owner/name") == 60


def test_grok_webhook_auth_env_defaults_and_can_be_renamed(tmp_path: Path) -> None:
    path = tmp_path / "orch.yml"
    base = """
poll_seconds: 60
grok:
  webhook_url_env: FACTORY_WEBHOOK_URL
  webhook_key_env: FACTORY_WEBHOOK_KEY
projects:
  - repo: acme/widgets
""".strip()
    path.write_text(base + "\n", encoding="utf-8")
    config, findings = load_orch_yml(path)
    assert findings == []
    assert config is not None and config.grok is not None
    assert config.grok.webhook_auth_env == "FACTORY_WEBHOOK_AUTH"

    path.write_text(
        base.replace(
            "grok:\n",
            "grok:\n  webhook_auth_env: OTHER_WEBHOOK_AUTH\n",
        )
        + "\n",
        encoding="utf-8",
    )
    config, findings = load_orch_yml(path)
    assert findings == []
    assert config is not None and config.grok is not None
    assert config.grok.webhook_auth_env == "OTHER_WEBHOOK_AUTH"


CLAUDE_BLOCK = """claude:
  fire_url_env: FACTORY_CLAUDE_FIRE_URL
  fire_token_env: FACTORY_CLAUDE_FIRE_TOKEN
"""


def _driver_config(tmp_path: Path, extra: str):
    path = tmp_path / "orch.yml"
    path.write_text(
        "poll_seconds: 60\n" + extra + "projects:\n  - repo: acme/widgets\n",
        encoding="utf-8",
    )
    return load_orch_yml(path)


def test_driver_claude_reads_the_claude_block(tmp_path: Path) -> None:
    config, findings = _driver_config(tmp_path, "driver: claude\n" + CLAUDE_BLOCK)
    assert findings == []
    assert config is not None and config.claude is not None
    assert config.driver == "claude"
    assert config.claude.fire_url_env == "FACTORY_CLAUDE_FIRE_URL"
    assert config.claude.fire_token_env == "FACTORY_CLAUDE_FIRE_TOKEN"


@pytest.mark.parametrize(
    ("extra", "message"),
    [
        ("driver: codex\n" + CLAUDE_BLOCK, "driver must be grok, claude or pull"),
        ("driver: claude\n", "driver: claude requires a claude block"),
        (
            "claude:\n  fire_url_env: FACTORY_CLAUDE_FIRE_URL\n",
            "claude.fire_token_env must be an environment variable name",
        ),
    ],
    ids=["unknown-driver", "claude-without-block", "claude-without-token"],
)
def test_check_config_refuses_a_bad_driver(
    tmp_path: Path, extra: str, message: str
) -> None:
    config, findings = _driver_config(tmp_path, extra)
    assert config is None
    assert [(f.severity, f.message) for f in findings] == [("error", message)]


def test_project_timeout_overrides_file_and_default(tmp_path: Path) -> None:
    path = tmp_path / "orch.yml"
    path.write_text(
        """
poll_seconds: 60
job_timeout: 120
projects:
  - repo: acme/widgets
    job_timeout: 15
  - repo: acme/other
""".strip()
        + "\n",
        encoding="utf-8",
    )
    config, findings = load_orch_yml(path)
    assert findings == []
    assert config is not None
    assert resolve_job_timeout(config, "acme/widgets") == 15
    assert resolve_job_timeout(config, "acme/other") == 120


def test_project_timeout_overrides_the_60_minute_default(tmp_path: Path) -> None:
    path = tmp_path / "orch.yml"
    path.write_text(
        """
poll_seconds: 60
projects:
  - repo: acme/widgets
    job_timeout: 30
  - repo: acme/other
""".strip()
        + "\n",
        encoding="utf-8",
    )
    config, findings = load_orch_yml(path)
    assert findings == []
    assert config is not None
    assert resolve_job_timeout(config, "acme/widgets") == 30
    assert resolve_job_timeout(config, "acme/other") == 60




def test_poll_seconds_must_be_30_or_60(tmp_path: Path) -> None:
    path = tmp_path / "orch.yml"
    path.write_text("poll_seconds: 45\nprojects:\n  - repo: acme/widgets\n", encoding="utf-8")
    config, findings = load_orch_yml(path)
    assert config is None
    assert any("poll_seconds must be 30 or 60" in finding.message for finding in findings)


def test_unknown_field_is_not_required_and_is_refused(tmp_path: Path) -> None:
    path = tmp_path / "orch.yml"
    path.write_text(
        "poll_seconds: 60\nlog_path: /tmp/orch.log\nprojects:\n  - repo: acme/widgets\n",
        encoding="utf-8",
    )
    config, findings = load_orch_yml(path)
    assert config is None
    assert any("unknown field 'log_path'" in finding.message for finding in findings)


def test_linear_project_requires_api_key_env_name(tmp_path: Path) -> None:
    path = tmp_path / "orch.yml"
    path.write_text(
        "poll_seconds: 60\nprojects:\n  - repo: acme/widgets\n"
        "    factory_ref: main\n"
        "    linear_project_id: project-1\n",
        encoding="utf-8",
    )

    config, findings = load_orch_yml(path)

    assert config is None
    assert any(
        "linear.api_key_env is required" in finding.message
        for finding in findings
    )


def test_trust_maps_accept_github_app_login_and_prefix_linear_id(
    tmp_path: Path,
) -> None:
    path = tmp_path / "orch.yml"
    path.write_text(
        """
poll_seconds: 60
trusted_logins:
  factory-app[bot]: [claude-bot, codex-bot]
trusted_linear_users:
  8f7b-user-id: [grok-bot]
projects:
  - repo: acme/widgets
    factory_ref: main
""".strip()
        + "\n",
        encoding="utf-8",
    )

    config, findings = load_orch_yml(path)

    assert findings == []
    assert config is not None
    assert config.trusted_logins == {
        "factory-app[bot]": frozenset({"claude-bot", "codex-bot"})
    }
    assert config.trusted_linear_users == {
        "linear:8f7b-user-id": frozenset({"grok-bot"})
    }


def test_duplicate_repos_are_case_insensitive(tmp_path: Path) -> None:
    path = tmp_path / "orch.yml"
    path.write_text(
        """
poll_seconds: 60
projects:
  - repo: Acme/Widgets
    job_timeout: 15
  - repo: acme/widgets
    job_timeout: 30
""".strip()
        + "\n",
        encoding="utf-8",
    )
    config, findings = load_orch_yml(path)
    assert config is None
    assert any("duplicate project" in finding.message for finding in findings)


def test_timeout_lookup_is_case_insensitive(tmp_path: Path) -> None:
    path = tmp_path / "orch.yml"
    path.write_text(
        """
poll_seconds: 60
projects:
  - repo: Acme/Widgets
    job_timeout: 15
""".strip()
        + "\n",
        encoding="utf-8",
    )
    config, findings = load_orch_yml(path)
    assert findings == []
    assert config is not None
    assert resolve_job_timeout(config, "acme/widgets") == 15
    assert resolve_job_timeout(config, "ACME/WIDGETS") == 15


def test_job_timeout_must_be_a_positive_integer(tmp_path: Path) -> None:
    path = tmp_path / "orch.yml"
    path.write_text(
        "poll_seconds: 60\njob_timeout: 0\nprojects:\n  - repo: acme/widgets\n",
        encoding="utf-8",
    )
    config, findings = load_orch_yml(path)
    assert config is None
    assert any("job_timeout must be a positive integer" in finding.message for finding in findings)


WEBHOOK_BASE = """
poll_seconds: 60
linear:
  api_key_env: LINEAR_KEY
projects:
  - repo: acme/widgets
    factory_ref: main
    linear_project_id: project-1
""".lstrip()


def _webhook_config(tmp_path: Path, section: str):
    path = tmp_path / "orch.yml"
    path.write_text(WEBHOOK_BASE + section, encoding="utf-8")
    return load_orch_yml(path)


def test_no_linear_webhook_is_configured_by_default() -> None:
    for name in ("orch.yml", "config/orch.example.yml"):
        config, _findings = load_orch_yml(ROOT / name, allow_placeholders=True)
        assert config is not None
        assert config.linear_webhook is None


def test_linear_webhook_section_parses_bind_secret_path_and_defaults(
    tmp_path: Path,
) -> None:
    config, findings = _webhook_config(
        tmp_path,
        "linear_webhook:\n"
        "  bind: 127.0.0.1:8787\n"
        "  secret_file: /home/box/.config/factory/linear-webhook.secret\n",
    )

    assert findings == []
    assert config is not None and config.linear_webhook is not None
    webhook = config.linear_webhook
    assert (webhook.host, webhook.port) == ("127.0.0.1", 8787)
    assert webhook.secret_file == Path(
        "/home/box/.config/factory/linear-webhook.secret"
    )
    assert webhook.path == "/linear-webhook"
    assert webhook.reconcile_seconds == 900
    assert webhook.tunnel_alert_minutes == 30


def test_linear_webhook_accepts_overrides_and_expands_home(
    tmp_path: Path,
    monkeypatch,
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    config, findings = _webhook_config(
        tmp_path,
        "linear_webhook:\n"
        "  bind: '[::1]:9000'\n"
        "  path: /hooks/linear\n"
        "  secret_file: ~/.config/factory/linear-webhook.secret\n"
        "  reconcile_seconds: 600\n"
        "  tunnel_alert_minutes: 90\n",
    )

    assert findings == []
    assert config is not None and config.linear_webhook is not None
    webhook = config.linear_webhook
    assert (webhook.host, webhook.port) == ("::1", 9000)
    assert webhook.path == "/hooks/linear"
    assert webhook.secret_file == tmp_path / ".config/factory/linear-webhook.secret"
    assert webhook.reconcile_seconds == 600
    assert webhook.tunnel_alert_minutes == 90


def test_linear_webhook_public_url_is_the_funnel_url_of_its_path(tmp_path: Path) -> None:
    config, findings = _webhook_config(
        tmp_path,
        "linear_webhook:\n"
        "  bind: 127.0.0.1:8787\n"
        "  secret_file: /s\n"
        "  public_url: https://box.tail68624b.ts.net/linear-webhook\n",
    )

    assert findings == []
    assert config is not None and config.linear_webhook is not None
    assert config.linear_webhook.public_url == "https://box.tail68624b.ts.net/linear-webhook"


def test_linear_webhook_check_does_not_read_the_secret_file(tmp_path: Path) -> None:
    config, findings = _webhook_config(
        tmp_path,
        "linear_webhook:\n"
        "  bind: 127.0.0.1:8787\n"
        f"  secret_file: {tmp_path / 'absent.secret'}\n",
    )

    assert findings == []
    assert config is not None


@pytest.mark.parametrize(
    ("section", "message"),
    [
        ("linear_webhook: yes\n", "linear_webhook must be a mapping"),
        (
            "linear_webhook:\n  secret_file: /s\n",
            "linear_webhook.bind must be host:port",
        ),
        (
            "linear_webhook:\n  bind: 8787\n  secret_file: /s\n",
            "linear_webhook.bind must be host:port",
        ),
        (
            "linear_webhook:\n  bind: example.com:8787\n  secret_file: /s\n",
            "linear_webhook.bind must be host:port",
        ),
        (
            "linear_webhook:\n  bind: 127.0.0.1:70000\n  secret_file: /s\n",
            "linear_webhook.bind must be host:port",
        ),
        (
            "linear_webhook:\n  bind: 127.0.0.1:0\n  secret_file: /s\n",
            "linear_webhook.bind must be host:port",
        ),
        (
            "linear_webhook:\n  bind: 127.0.0.1:8787\n",
            "linear_webhook.secret_file must be an absolute path",
        ),
        (
            "linear_webhook:\n  bind: 127.0.0.1:8787\n  secret_file: relative.secret\n",
            "linear_webhook.secret_file must be an absolute path",
        ),
        (
            "linear_webhook:\n  bind: 127.0.0.1:8787\n  secret_file: /s\n"
            "  path: no-slash\n",
            "linear_webhook.path must be an absolute URL path",
        ),
        (
            "linear_webhook:\n  bind: 127.0.0.1:8787\n  secret_file: /s\n"
            "  path: /a?b\n",
            "linear_webhook.path must be an absolute URL path",
        ),
        (
            "linear_webhook:\n  bind: 127.0.0.1:8787\n  secret_file: /s\n"
            "  public_url: http://box.example.ts.net/linear-webhook\n",
            "linear_webhook.public_url must be an https URL whose path is linear_webhook.path",
        ),
        (
            "linear_webhook:\n  bind: 127.0.0.1:8787\n  secret_file: /s\n"
            "  public_url: https://box.example.ts.net/other\n",
            "linear_webhook.public_url must be an https URL whose path is linear_webhook.path",
        ),
        (
            "linear_webhook:\n  bind: 127.0.0.1:8787\n  secret_file: /s\n"
            "  public_url: https://user:pw@box.example.ts.net/linear-webhook\n",
            "linear_webhook.public_url must be an https URL whose path is linear_webhook.path",
        ),
        (
            "linear_webhook:\n  bind: 127.0.0.1:8787\n  secret_file: /s\n"
            "  public_url: https://box.example.ts.net/linear-webhook?k=v\n",
            "linear_webhook.public_url must be an https URL whose path is linear_webhook.path",
        ),
        (
            "linear_webhook:\n  bind: 127.0.0.1:8787\n  secret_file: /s\n"
            "  public_url: https://box.example.ts.net:99999/linear-webhook\n",
            "linear_webhook.public_url must be an https URL whose path is linear_webhook.path",
        ),
        (
            "linear_webhook:\n  bind: 127.0.0.1:8787\n  secret_file: /s\n"
            "  public_url: https://box.example.ts.net:0/linear-webhook\n",
            "linear_webhook.public_url must be an https URL whose path is linear_webhook.path",
        ),
        (
            "linear_webhook:\n  bind: 127.0.0.1:8787\n  secret_file: /s\n"
            "  reconcile_seconds: 30\n",
            "linear_webhook.reconcile_seconds must be an integer from 60 to 3600",
        ),
        (
            "linear_webhook:\n  bind: 127.0.0.1:8787\n  secret_file: /s\n"
            "  reconcile_seconds: true\n",
            "linear_webhook.reconcile_seconds must be an integer from 60 to 3600",
        ),
        (
            "linear_webhook:\n  bind: 127.0.0.1:8787\n  secret_file: /s\n"
            "  tunnel_alert_minutes: 0\n",
            "linear_webhook.tunnel_alert_minutes must be a positive integer",
        ),
        (
            "linear_webhook:\n  bind: 127.0.0.1:8787\n  secret_file: /s\n"
            "  tunnel_alert_minutes: true\n",
            "linear_webhook.tunnel_alert_minutes must be a positive integer",
        ),
        (
            "linear_webhook:\n  bind: 127.0.0.1:8787\n  secret_file: /s\n"
            "  secret: inline\n",
            "unknown field 'linear_webhook.secret'",
        ),
    ],
)
def test_linear_webhook_section_is_validated(
    tmp_path: Path,
    section: str,
    message: str,
) -> None:
    config, findings = _webhook_config(tmp_path, section)

    assert config is None
    assert message in [finding.message for finding in findings]


def test_linear_webhook_requires_a_linear_project(tmp_path: Path) -> None:
    path = tmp_path / "orch.yml"
    path.write_text(
        "poll_seconds: 60\nprojects:\n  - repo: acme/widgets\n"
        "linear_webhook:\n  bind: 127.0.0.1:8787\n  secret_file: /s\n",
        encoding="utf-8",
    )

    config, findings = load_orch_yml(path)

    assert config is None
    assert "linear_webhook requires a project with linear_project_id" in [
        finding.message for finding in findings
    ]


def test_refused_harnesses_defaults_empty_and_the_shipped_file_refuses_gemini_only(
    tmp_path: Path,
) -> None:
    path = tmp_path / "orch.yml"
    path.write_text("poll_seconds: 30\nprojects:\n  - repo: a/b\n", encoding="utf-8")
    config, findings = load_orch_yml(path)
    assert findings == [] and config is not None
    assert config.refused_harnesses == ()
    shipped, _ = load_orch_yml(ROOT / "orch.yml", allow_placeholders=True)
    assert shipped is not None
    assert shipped.refused_harnesses == ("gemini",)
    assert "cursor" not in shipped.refused_harnesses
    by_repo = {p.repo: p for p in shipped.projects}
    for repo in (
        "maxharris1/Cleffy",
        "maxharris1/tracy-harris-coaching",
        "maxharris1/factory",
        "maxharris1/coo",
    ):
        assert by_repo[repo].intake is not None
        assert by_repo[repo].intake.natural_label == "intake-clarify"


@pytest.mark.parametrize("value, message", [
    ("[unknown]", "refused_harnesses has unknown harness 'unknown'"),
    ("[cursor, cursor]", "refused_harnesses lists a harness twice"),
    ("cursor", "refused_harnesses must be a list of harness names"),
    ("[1]", "refused_harnesses must be a list of harness names"),
])
def test_refused_harnesses_is_validated(tmp_path: Path, value: str, message: str) -> None:
    path = tmp_path / "orch.yml"
    path.write_text(
        f"poll_seconds: 30\nrefused_harnesses: {value}\nprojects:\n  - repo: a/b\n",
        encoding="utf-8",
    )
    config, findings = load_orch_yml(path)
    assert config is None
    assert any(f.severity == "error" and f.message.startswith(message) for f in findings)


INBOX_BASE = """
poll_seconds: 60
projects:
  - repo: maxharris1/factory
  - repo: aut0-code/aut0
"""


def _inbox_config(tmp_path: Path, factory_keys: str = "", aut0_keys: str = ""):
    text = INBOX_BASE.replace(
        "  - repo: maxharris1/factory\n", f"  - repo: maxharris1/factory\n{factory_keys}"
    ).replace("  - repo: aut0-code/aut0\n", f"  - repo: aut0-code/aut0\n{aut0_keys}")
    path = tmp_path / "orch.yml"
    path.write_text(text, encoding="utf-8")
    return load_orch_yml(path)


def test_driver_inbox_names_one_issue_in_a_configured_project(tmp_path: Path) -> None:
    config, findings = _inbox_config(
        tmp_path,
        aut0_keys="    driver_inbox: maxharris1/factory#737\n    grok_webhook: false\n",
    )
    assert findings == []
    assert config is not None
    factory, aut0 = config.projects
    assert factory.driver_inbox is None and factory.grok_webhook is True
    assert aut0.driver_inbox == DriverInbox("maxharris1/factory", 737)
    assert aut0.grok_webhook is False


@pytest.mark.parametrize(
    "value",
    ["maxharris1/factory", "maxharris1/factory#0", "factory#3", "maxharris1/factory#x", "7"],
)
def test_check_config_refuses_a_malformed_driver_inbox(tmp_path: Path, value: str) -> None:
    config, findings = _inbox_config(tmp_path, factory_keys=f"    driver_inbox: '{value}'\n")
    assert config is None
    assert [f.message for f in findings] == [
        "projects[0].driver_inbox must be owner/name#<issue number>"
    ]


def test_check_config_refuses_a_driver_inbox_outside_the_projects(tmp_path: Path) -> None:
    config, findings = _inbox_config(tmp_path, factory_keys="    driver_inbox: someone/else#3\n")
    assert config is None
    assert [f.message for f in findings] == [
        "projects[0].driver_inbox repo someone/else is not a configured project"
    ]


def test_check_config_refuses_grok_webhook_off_without_an_inbox(tmp_path: Path) -> None:
    config, findings = _inbox_config(tmp_path, factory_keys="    grok_webhook: false\n")
    assert config is None
    assert [f.message for f in findings] == [
        "projects[0].grok_webhook: false requires driver_inbox, or its wakes go nowhere"
    ]


def test_linear_handoff_states_default_override_and_github_only_error(tmp_path: Path) -> None:
    path = tmp_path / "orch.yml"
    base = """
poll_seconds: 60
linear:
  api_key_env: LINEAR_KEY
projects:
  - repo: acme/widgets
    linear_project_id: 11111111-2222-3333-4444-555555555555
""".strip()
    path.write_text(base + "\n", encoding="utf-8")
    config, findings = load_orch_yml(path)
    assert findings == []
    assert config is not None
    assert config.projects[0].linear_handoff_states == ("Ready for Review", "In Review")

    path.write_text(base + "\n    linear_handoff_states: [QA Review]\n", encoding="utf-8")
    config, findings = load_orch_yml(path)
    assert findings == []
    assert config is not None
    assert config.projects[0].linear_handoff_states == ("QA Review",)

    path.write_text(
        base + "\n  - repo: acme/other\n    linear_handoff_states: [In Review]\n",
        encoding="utf-8",
    )
    config, findings = load_orch_yml(path)
    assert config is None
    assert [finding.message for finding in findings] == [
        "projects[1].linear_handoff_states requires linear_project_id"
    ]


_REWORK_BASE = """
poll_seconds: 60
linear:
  api_key_env: LINEAR_KEY
projects:
  - repo: acme/widgets
    linear_project_id: 11111111-2222-3333-4444-555555555555
""".strip()


def test_linear_rework_states_default_empty_and_a_list_parses(tmp_path: Path) -> None:
    path = tmp_path / "orch.yml"
    path.write_text(_REWORK_BASE + "\n", encoding="utf-8")
    config, findings = load_orch_yml(path)
    assert findings == []
    assert config is not None
    assert config.projects[0].linear_rework_states == ()

    path.write_text(
        _REWORK_BASE + "\n    linear_rework_states: [Changes Requested]\n", encoding="utf-8"
    )
    config, findings = load_orch_yml(path)
    assert findings == []
    assert config is not None
    assert config.projects[0].linear_rework_states == ("Changes Requested",)


@pytest.mark.parametrize(
    ("extra", "error"),
    [
        (
            "\n    linear_rework_states: Changes Requested\n",
            "projects[0].linear_rework_states must be a list of Linear state names",
        ),
        (
            "\n    linear_rework_states: [Changes Requested, 3]\n",
            "projects[0].linear_rework_states must be a list of Linear state names",
        ),
        (
            "\n    linear_rework_states: ['  ']\n",
            "projects[0].linear_rework_states must be a list of Linear state names",
        ),
        (
            "\n  - repo: acme/other\n    linear_rework_states: [Changes Requested]\n",
            "projects[1].linear_rework_states requires linear_project_id",
        ),
        (
            "\n    linear_rework_states: [Changes Requested, In Review]\n",
            "projects[0].linear_rework_states names a handoff state: In Review",
        ),
    ],
    ids=["string", "non-string", "blank", "github-only", "overlaps-handoff"],
)
def test_linear_rework_states_errors(tmp_path: Path, extra: str, error: str) -> None:
    path = tmp_path / "orch.yml"
    path.write_text(_REWORK_BASE + extra, encoding="utf-8")
    config, findings = load_orch_yml(path)
    assert config is None
    assert [finding.message for finding in findings] == [error]


@pytest.mark.parametrize(
    ("block", "lanes", "error"),
    [
        ("", 10, None),
        ("qa:\n  max_cloud_lanes: 2\n", 2, None),
        ("qa:\n  max_cloud_lanes: 0\n", None, "qa.max_cloud_lanes must be an integer of at least 1"),
        ("qa:\n  max_cloud_lanes: true\n", None, "qa.max_cloud_lanes must be an integer of at least 1"),
        ("qa:\n  lanes: 2\n", None, "qa.lanes"),
        ("qa: 3\n", None, "qa must be a mapping"),
    ],
)
def test_qa_max_cloud_lanes_default_and_bounds(tmp_path: Path, block: str, lanes: int | None, error: str | None) -> None:
    config, findings = _driver_config(tmp_path, block)
    if error is None:
        assert findings == []
        assert config is not None and config.qa.max_cloud_lanes == lanes
    else:
        assert config is None
        assert any(error in finding.message for finding in findings), findings


def test_qa_shares_usage_with_loads_and_defaults_empty(tmp_path: Path) -> None:
    config, findings = _driver_config(tmp_path, "")
    assert findings == []
    assert config is not None and dict(config.qa.shares_usage_with) == {}

    config, findings = _driver_config(tmp_path, "qa:\n  shares_usage_with:\n    claude-cloud: claude\n")
    assert findings == []
    assert config is not None and dict(config.qa.shares_usage_with) == {"claude-cloud": "claude"}


@pytest.mark.parametrize(
    ("block", "error"),
    [
        ("qa:\n  shares_usage_with: [claude-cloud]\n", "qa.shares_usage_with must be a mapping"),
        (
            "qa:\n  shares_usage_with:\n    gpu-cloud: claude\n",
            "qa.shares_usage_with has unknown runner 'gpu-cloud'; expected one of claude-cloud, cursor-cloud, local-docker",
        ),
    ],
)
def test_qa_shares_usage_with_refuses_an_unknown_runner(tmp_path: Path, block: str, error: str) -> None:
    config, findings = _driver_config(tmp_path, block)
    assert config is None
    assert error in [finding.message for finding in findings if finding.severity == "error"]


def test_qa_shares_usage_with_refuses_an_unknown_recipient(tmp_path: Path) -> None:
    config, findings = _driver_config(tmp_path, "qa:\n  shares_usage_with:\n    claude-cloud: grok\n")
    assert config is None
    assert "qa.shares_usage_with.claude-cloud has unknown harness 'grok'; expected one of claude, codex, cursor, gemini" in [
        finding.message for finding in findings if finding.severity == "error"
    ]


def _devices_config(tmp_path: Path, devices: str | None):
    path = tmp_path / "orch.yml"
    line = "" if devices is None else f"    devices: {devices}\n"
    path.write_text(
        "poll_seconds: 30\nprojects:\n  - repo: acme/widgets\n    job_timeout: 15\n" + line,
        encoding="utf-8",
    )
    return load_orch_yml(path)


@pytest.mark.parametrize(
    "devices, expected",
    [("[pc]", frozenset({"pc"})), ("[pc, mac]", frozenset({"pc", "mac"}))],
)
def test_project_devices_lists_the_devices_it_runs_on(
    tmp_path: Path, devices: str, expected: frozenset[str]
) -> None:
    config, findings = _devices_config(tmp_path, devices)

    assert findings == []
    assert config is not None
    assert config.projects[0].devices == expected


def test_project_without_devices_runs_on_every_device(tmp_path: Path) -> None:
    config, findings = _devices_config(tmp_path, None)
    pinned, _ = _devices_config(tmp_path, "[pc]")

    assert findings == []
    assert config is not None and pinned is not None
    assert config.projects[0].devices is None
    assert replace(pinned.projects[0], devices=None) == config.projects[0]


WAIT_BRIEF_SECTION = """\
wait_brief:
  endpoint: https://api.example.com/v1/chat/completions
  api_key_env: WAIT_BRIEF_API_KEY
  model: some-small-model
"""


def test_wait_brief_section_parses(tmp_path: Path) -> None:
    config, findings = _driver_config(tmp_path, WAIT_BRIEF_SECTION + "  timeout_seconds: 10\n")
    assert findings == []
    assert config is not None
    assert config.wait_brief == WaitBriefConfig(
        "https://api.example.com/v1/chat/completions",
        "WAIT_BRIEF_API_KEY",
        "some-small-model",
        10,
    )
    config, findings = _driver_config(tmp_path, WAIT_BRIEF_SECTION)
    assert findings == []
    assert config is not None and config.wait_brief is not None
    assert config.wait_brief.timeout_seconds == 10
    for seconds in (1, 30):
        config, findings = _driver_config(tmp_path, WAIT_BRIEF_SECTION + f"  timeout_seconds: {seconds}\n")
        assert findings == []
        assert config is not None and config.wait_brief is not None
        assert config.wait_brief.timeout_seconds == seconds


def test_wait_brief_is_off_when_the_section_is_missing(tmp_path: Path) -> None:
    for extra in ("", "wait_brief:\n"):
        config, findings = _driver_config(tmp_path, extra)
        assert findings == []
        assert config is not None
        assert config.wait_brief is None


_WAIT_BRIEF_ENDPOINT = "  endpoint: https://api.example.com/v1/chat/completions\n"
_WAIT_BRIEF_KEY_ENV = "  api_key_env: WAIT_BRIEF_API_KEY\n"
_WAIT_BRIEF_MODEL = "  model: some-small-model\n"
_HTTPS_MESSAGE = "wait_brief.endpoint must be an https URL"
_TIMEOUT_MESSAGE = "wait_brief.timeout_seconds must be an integer from 1 to 30"
_MODEL_MESSAGE = "wait_brief.model must be a model name"


@pytest.mark.parametrize(
    ("section", "message"),
    [
        (WAIT_BRIEF_SECTION + "  api_key: sk-live-abc123\n", "unknown field 'wait_brief.api_key'"),
        (
            "wait_brief:\n" + _WAIT_BRIEF_ENDPOINT + "  api_key_env: sk-ant-api03-abc123\n" + _WAIT_BRIEF_MODEL,
            "wait_brief.api_key_env must be an environment variable name",
        ),
        (
            "wait_brief:\n  endpoint: http://api.example.com/v1\n" + _WAIT_BRIEF_KEY_ENV + _WAIT_BRIEF_MODEL,
            _HTTPS_MESSAGE,
        ),
        (
            "wait_brief:\n  endpoint: https://user:pw@api.example.com/v1\n" + _WAIT_BRIEF_KEY_ENV + _WAIT_BRIEF_MODEL,
            _HTTPS_MESSAGE,
        ),
        ("wait_brief:\n" + _WAIT_BRIEF_KEY_ENV + _WAIT_BRIEF_MODEL, _HTTPS_MESSAGE),
        (WAIT_BRIEF_SECTION.replace("api.example.com", "bad host.example"), _HTTPS_MESSAGE),
        (WAIT_BRIEF_SECTION.replace("/chat/completions", "/chat completions"), _HTTPS_MESSAGE),
        (WAIT_BRIEF_SECTION.replace("api.example.com", "bad%20host.example"), _HTTPS_MESSAGE),
        (WAIT_BRIEF_SECTION + "  timeout_seconds: 0\n", _TIMEOUT_MESSAGE),
        (WAIT_BRIEF_SECTION + "  timeout_seconds: 31\n", _TIMEOUT_MESSAGE),
        (WAIT_BRIEF_SECTION + '  timeout_seconds: "10"\n', _TIMEOUT_MESSAGE),
        (WAIT_BRIEF_SECTION + "  timeout_seconds: true\n", _TIMEOUT_MESSAGE),
        ("wait_brief:\n" + _WAIT_BRIEF_ENDPOINT + _WAIT_BRIEF_KEY_ENV, _MODEL_MESSAGE),
        ("wait_brief:\n" + _WAIT_BRIEF_ENDPOINT + _WAIT_BRIEF_KEY_ENV + '  model: "a b"\n', _MODEL_MESSAGE),
        ("wait_brief: [x]\n", "wait_brief must be a mapping"),
    ],
)
def test_wait_brief_section_is_validated(tmp_path: Path, section: str, message: str) -> None:
    config, findings = _driver_config(tmp_path, section)
    assert config is None
    assert [finding.message for finding in findings] == [message]


@pytest.mark.parametrize(
    "endpoint",
    [
        "http://[::1",
        "https://[::1",
        "https://example.invalid:wrong/v1",
        "https://example.invalid:65536/v1",
        "https://example.invalid:0/v1",
    ],
)
def test_a_malformed_wait_brief_endpoint_is_a_finding(tmp_path: Path, endpoint: str) -> None:
    section = f'wait_brief:\n  endpoint: "{endpoint}"\n' + _WAIT_BRIEF_KEY_ENV + _WAIT_BRIEF_MODEL
    config, findings = _driver_config(tmp_path, section)
    assert config is None
    assert [finding.message for finding in findings] == [_HTTPS_MESSAGE]


def test_an_endpoint_with_a_valid_port_parses(tmp_path: Path) -> None:
    section = "wait_brief:\n  endpoint: https://example.invalid:8443/v1\n" + _WAIT_BRIEF_KEY_ENV + _WAIT_BRIEF_MODEL
    config, findings = _driver_config(tmp_path, section)
    assert findings == []
    assert config is not None and config.wait_brief is not None
    assert config.wait_brief.endpoint == "https://example.invalid:8443/v1"


def test_wait_brief_findings_never_echo_a_literal_key(tmp_path: Path) -> None:
    _config, findings = _driver_config(
        tmp_path,
        "wait_brief:\n" + _WAIT_BRIEF_ENDPOINT + "  api_key_env: sk-ant-api03-abc123\n"
        + _WAIT_BRIEF_MODEL + "  api_key: sk-live-abc123\n",
    )
    assert findings
    for finding in findings:
        assert "sk-ant-api03-abc123" not in finding.message
        assert "sk-live-abc123" not in finding.message


def test_wait_brief_api_key_env_is_a_secret_env_name(tmp_path: Path) -> None:
    baseline, _findings = _driver_config(tmp_path, "")
    config, _findings = _driver_config(tmp_path, WAIT_BRIEF_SECTION)
    assert baseline is not None and config is not None
    assert "WAIT_BRIEF_API_KEY" in config.secret_env_names
    assert "WAIT_BRIEF_API_KEY" not in baseline.secret_env_names
    assert config.secret_env_names == baseline.secret_env_names + ("WAIT_BRIEF_API_KEY",)


def test_shipped_files_leave_llm_blocks_off() -> None:
    for name in ("orch.yml", "config/orch.example.yml"):
        config, _findings = load_orch_yml(ROOT / name, allow_placeholders=True)
        assert config is not None
        assert config.wait_brief is None
        assert config.security_scan is None
        assert config.change_classifier is None


_SCAN_ENDPOINT = "  endpoint: https://api.example.com/v1/chat/completions\n"
_SCAN_KEY_ENV = "  api_key_env: SECURITY_SCAN_API_KEY\n"
_SCAN_MODEL = "  model: some-small-model\n"
SECURITY_SCAN_SECTION = "security_scan:\n  mode: report\n" + _SCAN_ENDPOINT + _SCAN_KEY_ENV + _SCAN_MODEL
_SCAN_MODE_MESSAGE = "security_scan.mode must be off or report"
_SCAN_HTTPS_MESSAGE = "security_scan.endpoint must be an https URL"
_SCAN_KEY_ENV_MESSAGE = "security_scan.api_key_env must be an environment variable name"
_SCAN_MODEL_MESSAGE = "security_scan.model must be a model name"
_SCAN_TIMEOUT_MESSAGE = "security_scan.timeout_seconds must be an integer from 1 to 60"


def test_security_scan_report_section_parses(tmp_path: Path) -> None:
    config, findings = _driver_config(tmp_path, SECURITY_SCAN_SECTION + "  timeout_seconds: 45\n")
    assert findings == []
    assert config is not None
    assert config.security_scan == SecurityScanSettings(
        "https://api.example.com/v1/chat/completions",
        "SECURITY_SCAN_API_KEY",
        "some-small-model",
        45,
    )
    for extra, seconds in (("", 30), ("  timeout_seconds: 1\n", 1), ("  timeout_seconds: 60\n", 60)):
        config, findings = _driver_config(tmp_path, SECURITY_SCAN_SECTION + extra)
        assert findings == []
        assert config is not None and config.security_scan is not None
        assert config.security_scan.timeout_seconds == seconds


@pytest.mark.parametrize(
    "extra",
    [
        "",
        "security_scan:\n",
        "security_scan:\n  mode: off\n",
        'security_scan:\n  mode: "off"\n',
        "security_scan:\n" + _SCAN_ENDPOINT + _SCAN_KEY_ENV + _SCAN_MODEL,
        "security_scan:\n  mode: off\n" + _SCAN_ENDPOINT + _SCAN_KEY_ENV + _SCAN_MODEL,
    ],
)
def test_security_scan_is_off_when_omitted_or_mode_off(tmp_path: Path, extra: str) -> None:
    config, findings = _driver_config(tmp_path, extra)
    assert findings == []
    assert config is not None
    assert config.security_scan is None


@pytest.mark.parametrize(
    ("section", "message"),
    [
        (SECURITY_SCAN_SECTION + "  api_key: sk-live-abc123\n", "unknown field 'security_scan.api_key'"),
        (SECURITY_SCAN_SECTION.replace("mode: report", "mode: block"), _SCAN_MODE_MESSAGE),
        (SECURITY_SCAN_SECTION.replace("mode: report", "mode: on"), _SCAN_MODE_MESSAGE),
        (SECURITY_SCAN_SECTION.replace("mode: report", "mode: 1"), _SCAN_MODE_MESSAGE),
        (SECURITY_SCAN_SECTION + "  timeout_seconds: 0\n", _SCAN_TIMEOUT_MESSAGE),
        (SECURITY_SCAN_SECTION + "  timeout_seconds: 61\n", _SCAN_TIMEOUT_MESSAGE),
        (SECURITY_SCAN_SECTION + '  timeout_seconds: "30"\n', _SCAN_TIMEOUT_MESSAGE),
        (SECURITY_SCAN_SECTION + "  timeout_seconds: true\n", _SCAN_TIMEOUT_MESSAGE),
        (SECURITY_SCAN_SECTION + "  timeout_seconds: 1.5\n", _SCAN_TIMEOUT_MESSAGE),
        (
            SECURITY_SCAN_SECTION.replace("SECURITY_SCAN_API_KEY", "sk-ant-api03-abc123"),
            _SCAN_KEY_ENV_MESSAGE,
        ),
        (SECURITY_SCAN_SECTION.replace("https://", "http://"), _SCAN_HTTPS_MESSAGE),
        (SECURITY_SCAN_SECTION.replace("https://", "https://user:pw@"), _SCAN_HTTPS_MESSAGE),
        (SECURITY_SCAN_SECTION.replace("api.example.com", "api.example.com:0"), _SCAN_HTTPS_MESSAGE),
        ("security_scan:\n  mode: report\n" + _SCAN_KEY_ENV + _SCAN_MODEL, _SCAN_HTTPS_MESSAGE),
        ("security_scan:\n  mode: report\n" + _SCAN_ENDPOINT + _SCAN_MODEL, _SCAN_KEY_ENV_MESSAGE),
        ("security_scan:\n  mode: report\n" + _SCAN_ENDPOINT + _SCAN_KEY_ENV, _SCAN_MODEL_MESSAGE),
        ("security_scan:\n  mode: off\n  endpoint: http://api.example.com/v1\n", _SCAN_HTTPS_MESSAGE),
        (SECURITY_SCAN_SECTION.replace("api.example.com", "bad host.example"), _SCAN_HTTPS_MESSAGE),
        (SECURITY_SCAN_SECTION.replace("/chat/completions", "/chat completions"), _SCAN_HTTPS_MESSAGE),
        (SECURITY_SCAN_SECTION.replace("endpoint: https://api.example.com/v1/chat/completions", 'endpoint: "https://api.example.com/v1\\tx"'), _SCAN_HTTPS_MESSAGE),
        ("security_scan:\n  mode: off\n  endpoint: https://bad host.example/v1\n", _SCAN_HTTPS_MESSAGE),
        ("security_scan:\n  mode: off\n  endpoint: https://api.example.com/v 1\n", _SCAN_HTTPS_MESSAGE),
        (SECURITY_SCAN_SECTION.replace("api.example.com", "bad%20host.example"), _SCAN_HTTPS_MESSAGE),
        (SECURITY_SCAN_SECTION.replace("api.example.com", "bad%09host.example"), _SCAN_HTTPS_MESSAGE),
        ("security_scan:\n  mode: off\n  endpoint: https://bad%20host.example/v1\n", _SCAN_HTTPS_MESSAGE),
        ("security_scan:\n  mode: off\n  api_key_env: sk-ant-api03-abc123\n", _SCAN_KEY_ENV_MESSAGE),
        ("security_scan: [x]\n", "security_scan must be a mapping"),
    ],
)
def test_security_scan_section_is_validated(tmp_path: Path, section: str, message: str) -> None:
    config, findings = _driver_config(tmp_path, section)
    assert config is None
    assert [finding.message for finding in findings] == [message]


_CLASSIFIER_BASE_URL = "  base_url: https://api.example.com/v1\n"
_CLASSIFIER_KEY_ENV = "  api_key_env: CHANGE_CLASSIFIER_API_KEY\n"
_CLASSIFIER_MODEL = "  model: some-small-model\n"
CHANGE_CLASSIFIER_SECTION = (
    "change_classifier:\n  mode: shadow\n" + _CLASSIFIER_BASE_URL + _CLASSIFIER_KEY_ENV + _CLASSIFIER_MODEL
)
_CLASSIFIER_MODE_MESSAGE = "change_classifier.mode must be off or shadow"
_CLASSIFIER_HTTPS_MESSAGE = "change_classifier.base_url must be an https URL"
_CLASSIFIER_KEY_ENV_MESSAGE = "change_classifier.api_key_env must be an environment variable name"
_CLASSIFIER_MODEL_MESSAGE = "change_classifier.model must be a model name"
_CLASSIFIER_TIMEOUT_MESSAGE = "change_classifier.timeout_seconds must be an integer from 1 to 60"


def test_change_classifier_shadow_section_parses(tmp_path: Path) -> None:
    config, findings = _driver_config(tmp_path, CHANGE_CLASSIFIER_SECTION)
    assert findings == []
    assert config is not None
    assert config.change_classifier == ChangeClassifierSettings(
        "https://api.example.com/v1", "CHANGE_CLASSIFIER_API_KEY", "some-small-model", 30
    )
    for seconds in (1, 60):
        config, findings = _driver_config(tmp_path, CHANGE_CLASSIFIER_SECTION + f"  timeout_seconds: {seconds}\n")
        assert findings == []
        assert config is not None and config.change_classifier is not None
        assert config.change_classifier.timeout_seconds == seconds


@pytest.mark.parametrize(
    "extra",
    [
        "",
        "change_classifier:\n",
        "change_classifier:\n  mode: off\n",
        'change_classifier:\n  mode: "off"\n',
        "change_classifier:\n" + _CLASSIFIER_BASE_URL + _CLASSIFIER_KEY_ENV + _CLASSIFIER_MODEL,
        "change_classifier:\n  mode: off\n" + _CLASSIFIER_BASE_URL + _CLASSIFIER_KEY_ENV + _CLASSIFIER_MODEL,
    ],
)
def test_change_classifier_is_off_when_omitted_or_mode_off(tmp_path: Path, extra: str) -> None:
    config, findings = _driver_config(tmp_path, extra)
    assert findings == []
    assert config is not None
    assert config.change_classifier is None


@pytest.mark.parametrize(
    ("section", "message"),
    [
        (CHANGE_CLASSIFIER_SECTION + "  extra: 1\n", "unknown field 'change_classifier.extra'"),
        (CHANGE_CLASSIFIER_SECTION.replace("mode: shadow", "mode: report"), _CLASSIFIER_MODE_MESSAGE),
        (CHANGE_CLASSIFIER_SECTION.replace("mode: shadow", "mode: true"), _CLASSIFIER_MODE_MESSAGE),
        (CHANGE_CLASSIFIER_SECTION.replace("https://", "http://"), _CLASSIFIER_HTTPS_MESSAGE),
        ("change_classifier:\n  mode: shadow\n" + _CLASSIFIER_KEY_ENV + _CLASSIFIER_MODEL, _CLASSIFIER_HTTPS_MESSAGE),
        (CHANGE_CLASSIFIER_SECTION.replace("CHANGE_CLASSIFIER_API_KEY", "lower-case"), _CLASSIFIER_KEY_ENV_MESSAGE),
        ("change_classifier:\n  mode: shadow\n" + _CLASSIFIER_BASE_URL + _CLASSIFIER_MODEL, _CLASSIFIER_KEY_ENV_MESSAGE),
        (CHANGE_CLASSIFIER_SECTION.replace("some-small-model", '"bad model"'), _CLASSIFIER_MODEL_MESSAGE),
        ("change_classifier:\n  mode: shadow\n" + _CLASSIFIER_BASE_URL + _CLASSIFIER_KEY_ENV, _CLASSIFIER_MODEL_MESSAGE),
        (CHANGE_CLASSIFIER_SECTION + "  timeout_seconds: 0\n", _CLASSIFIER_TIMEOUT_MESSAGE),
        (CHANGE_CLASSIFIER_SECTION + "  timeout_seconds: 61\n", _CLASSIFIER_TIMEOUT_MESSAGE),
        (CHANGE_CLASSIFIER_SECTION + '  timeout_seconds: "30"\n', _CLASSIFIER_TIMEOUT_MESSAGE),
        (CHANGE_CLASSIFIER_SECTION + "  timeout_seconds: true\n", _CLASSIFIER_TIMEOUT_MESSAGE),
        (CHANGE_CLASSIFIER_SECTION + "  timeout_seconds: 1.5\n", _CLASSIFIER_TIMEOUT_MESSAGE),
        ("change_classifier:\n  mode: off\n  base_url: http://x\n", _CLASSIFIER_HTTPS_MESSAGE),
        ("change_classifier: [1]\n", "change_classifier must be a mapping"),
    ],
)
def test_change_classifier_section_is_validated(tmp_path: Path, section: str, message: str) -> None:
    config, findings = _driver_config(tmp_path, section)
    assert config is None
    assert [finding.message for finding in findings] == [message]


def test_change_classifier_findings_never_echo_a_literal_key(tmp_path: Path) -> None:
    _config, findings = _driver_config(
        tmp_path, CHANGE_CLASSIFIER_SECTION.replace("CHANGE_CLASSIFIER_API_KEY", "sk-ant-api03-abc123")
    )
    assert findings
    for finding in findings:
        assert "sk-ant-api03-abc123" not in finding.message


def test_change_classifier_api_key_env_is_a_secret_env_name_even_when_off(tmp_path: Path) -> None:
    baseline, _findings = _driver_config(tmp_path, "")
    shadow, _findings = _driver_config(tmp_path, CHANGE_CLASSIFIER_SECTION)
    off, _findings = _driver_config(tmp_path, CHANGE_CLASSIFIER_SECTION.replace("mode: shadow", "mode: off"))
    assert baseline is not None and shadow is not None and off is not None
    assert off.change_classifier is None
    for config in (shadow, off):
        assert config.secret_env_names == baseline.secret_env_names + ("CHANGE_CLASSIFIER_API_KEY",)


def test_service_env_drops_the_change_classifier_key_when_off(tmp_path: Path) -> None:
    from lib import settings_apply

    off, _findings = _driver_config(tmp_path, CHANGE_CLASSIFIER_SECTION.replace("mode: shadow", "mode: off"))
    assert off is not None
    env = {"CHANGE_CLASSIFIER_API_KEY": "marker", "KEEP": "1"}
    assert settings_apply.scrubbed_env(env, off) == {"KEEP": "1"}


def test_the_documented_change_classifier_example_parses(tmp_path: Path) -> None:
    lines = (ROOT / "config/orch.example.yml").read_text(encoding="utf-8").splitlines()
    start = lines.index("# change_classifier:")
    block = []
    for line in lines[start:]:
        if line != "# change_classifier:" and not line.startswith("#   "):
            break
        block.append(line.removeprefix("# ") + "\n")
    config, findings = _driver_config(tmp_path, "".join(block))
    assert findings == []
    assert config is not None
    assert isinstance(config.change_classifier, ChangeClassifierSettings)


_ENDPOINT_SECTIONS = {
    "change_classifier": (CHANGE_CLASSIFIER_SECTION, "https://api.example.com/v1", "base_url", _CLASSIFIER_HTTPS_MESSAGE),
    "security_scan": (SECURITY_SCAN_SECTION, "https://api.example.com/v1/chat/completions", "endpoint", _SCAN_HTTPS_MESSAGE),
    "wait_brief": (WAIT_BRIEF_SECTION, "https://api.example.com/v1/chat/completions", "endpoint", _HTTPS_MESSAGE),
}


@pytest.mark.parametrize("field", sorted(_ENDPOINT_SECTIONS))
@pytest.mark.parametrize(
    ("endpoint", "accepted"),
    [
        ("https://bad%20host.example/v1", False),
        ("https://bad%09host.example/v1", False),
        ("https://bad%0Ahost.example/v1", False),
        ("https://bad%00host.example/v1", False),
        ("https://api.example.com%20/v1", False),
        ("https://api.example.com%3Awrong/v1", False),
        ("https://api.example.com%3A0/v1", False),
        ("https://api.example.com%3A99999/v1", False),
        ("https://api.example.com%3a8443/v1", False),
        ("https://user%40api.example.com/v1", False),
        ("https://api.example.com%2Fx/v1", False),
        ("https://api.example.com%3Fx/v1", False),
        ("https://api%2Eexample.com/v1", False),
        ("https://api.example.com:8443/v1", True),
        ("https://api.example.com/v1/a%20b", True),
    ],
)
def test_endpoint_authority_is_validated_as_the_transport_decodes_it(
    tmp_path: Path, field: str, endpoint: str, accepted: bool
) -> None:
    section, default, url_attr, message = _ENDPOINT_SECTIONS[field]
    config, findings = _driver_config(tmp_path, section.replace(default, endpoint))
    host = urllib.request.Request(endpoint).host
    assert (host == urlsplit(endpoint).netloc) is accepted
    if accepted:
        assert findings == []
        assert config is not None
        assert getattr(getattr(config, field), url_attr) == endpoint
    else:
        assert config is None
        assert [finding.message for finding in findings] == [message]


def test_security_scan_findings_never_echo_a_literal_key(tmp_path: Path) -> None:
    _config, findings = _driver_config(
        tmp_path,
        SECURITY_SCAN_SECTION.replace("SECURITY_SCAN_API_KEY", "sk-ant-api03-abc123")
        + "  api_key: sk-live-abc123\n",
    )
    assert findings
    for finding in findings:
        assert "sk-ant-api03-abc123" not in finding.message
        assert "sk-live-abc123" not in finding.message


def test_security_scan_api_key_env_is_a_secret_env_name_even_when_off(tmp_path: Path) -> None:
    baseline, _findings = _driver_config(tmp_path, "")
    config, _findings = _driver_config(tmp_path, SECURITY_SCAN_SECTION)
    off, _findings = _driver_config(tmp_path, SECURITY_SCAN_SECTION.replace("mode: report", "mode: off"))
    shared, _findings = _driver_config(
        tmp_path,
        WAIT_BRIEF_SECTION + SECURITY_SCAN_SECTION.replace("SECURITY_SCAN_API_KEY", "WAIT_BRIEF_API_KEY"),
    )
    assert baseline is not None and config is not None and off is not None and shared is not None
    assert config.secret_env_names == baseline.secret_env_names + ("SECURITY_SCAN_API_KEY",)
    assert off.security_scan is None
    assert off.secret_env_names == baseline.secret_env_names + ("SECURITY_SCAN_API_KEY",)
    assert shared.secret_env_names == baseline.secret_env_names + ("WAIT_BRIEF_API_KEY",)


def test_service_env_drops_the_security_scan_key_when_scanning_is_off(tmp_path: Path) -> None:
    from lib import settings_apply

    off, _findings = _driver_config(
        tmp_path, SECURITY_SCAN_SECTION.replace("mode: report", "mode: off").replace("SECURITY_SCAN_API_KEY", "REVIEW_SCAN_NAME")
    )
    assert off is not None
    assert settings_apply.scrubbed_env({"REVIEW_SCAN_NAME": "marker", "KEEP": "1"}, off) == {"KEEP": "1"}


def test_the_documented_security_scan_example_parses(tmp_path: Path) -> None:
    lines = (ROOT / "config/orch.example.yml").read_text(encoding="utf-8").splitlines()
    start = lines.index("# security_scan:")
    block = []
    for line in lines[start:]:
        if line != "# security_scan:" and not line.startswith("#   "):
            break
        block.append(line.removeprefix("# ") + "\n")
    config, findings = _driver_config(tmp_path, "".join(block))
    assert findings == []
    assert config is not None
    assert isinstance(config.security_scan, SecurityScanSettings)


MINIMAL = "poll_seconds: 30\nprojects:\n  - repo: acme/app\n"


@pytest.mark.parametrize("load", [load_orch_yml, load_approvals])
def test_a_template_is_refused_and_says_where_the_settings_go(tmp_path: Path, load) -> None:
    path = tmp_path / "orch.yml"
    path.write_text("template: true\n" + MINIMAL, encoding="utf-8")
    config, findings = load(path)
    assert config is None
    (finding,) = findings
    assert finding.severity == "error"
    assert "only a template" in finding.message and "~/.config/factory/orch.yml" in finding.message


def test_placeholders_do_not_let_a_template_through_but_allow_template_does(tmp_path: Path) -> None:
    path = tmp_path / "orch.yml"
    path.write_text("template: true\n" + MINIMAL, encoding="utf-8")
    assert load_orch_yml(path, allow_placeholders=True)[0] is None
    config, findings = load_orch_yml(path, allow_template=True)
    assert config is not None and findings == []


def test_an_overlay_beside_a_template_does_not_make_it_settings(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("ORCH_NO_LOCAL_OVERLAY", raising=False)
    path = tmp_path / "orch.yml"
    path.write_text("template: true\n" + MINIMAL, encoding="utf-8")
    (tmp_path / "orch.local.yml").write_text("template: false\n", encoding="utf-8")
    assert load_orch_yml(path)[0] is None


@pytest.mark.parametrize("mark, message", [
    ("false", None), ("'yes'", "template must be true or false"), ("1", "template must be true or false"),
])
def test_the_template_mark_is_a_boolean(tmp_path: Path, mark: str, message: str | None) -> None:
    path = tmp_path / "orch.yml"
    path.write_text(f"template: {mark}\n" + MINIMAL, encoding="utf-8")
    config, findings = load_orch_yml(path)
    assert [item.message for item in findings] == ([] if message is None else [message])
    assert (config is None) == (message is not None)


PLACEHOLDERS = """\
trusted_logins:
  REPLACE_WITH_YOUR_GITHUB_LOGIN: [claude-bot]
  ada: [codex-bot]
approver_logins: [REPLACE_WITH_YOUR_GITHUB_LOGIN]
poll_seconds: 30
projects:
  - repo: REPLACE_WITH_OWNER/REPLACE_WITH_REPO
"""


def test_a_placeholder_login_or_repo_is_an_error(tmp_path: Path) -> None:
    path = tmp_path / "orch.yml"
    path.write_text(PLACEHOLDERS, encoding="utf-8")
    config, findings = load_orch_yml(path)
    assert config is None
    assert {item.message for item in findings if item.severity == "error"} == {
        "trusted_logins still has a REPLACE_WITH_ value",
        "approver_logins still has a REPLACE_WITH_ value",
        "projects[0].repo must be a real repo",
    }
    approvals, findings = load_approvals(path)
    assert approvals is None
    assert "approver_logins still has a REPLACE_WITH_ value" in [item.message for item in findings]


def test_an_accepted_placeholder_login_is_trusted_by_nobody(tmp_path: Path) -> None:
    path = tmp_path / "orch.yml"
    path.write_text(PLACEHOLDERS, encoding="utf-8")
    config, findings = load_orch_yml(path, allow_placeholders=True)
    assert config is not None
    assert {item.severity for item in findings} == {"warning"}
    assert list(config.trusted_logins) == ["ada"]
    assert "REPLACE_WITH" not in repr((config.trusted_logins, config.approver_logins))


@pytest.mark.parametrize("value", ["none", "Max", "-max", "", "a" * 32, "7", "[max]", "null"])
def test_factory_owner_must_be_a_slug(tmp_path: Path, value: str) -> None:
    path = tmp_path / "orch.yml"
    path.write_text(f"{INBOX_BASE}factory_owner: {value}\n", encoding="utf-8")
    config, findings = load_orch_yml(path)
    assert config is None
    assert [f.message for f in findings] == [
        "factory_owner must be 1 to 31 lowercase letters, digits or dashes, and not 'none'"
    ]


def test_a_shared_repo_names_the_factory_that_works_in_it(tmp_path: Path) -> None:
    keys = "    shared_repo: true\n    intake: {github_assignees: [max-dev]}\n"
    config, findings = _inbox_config(tmp_path, aut0_keys=keys)
    assert config is None
    assert [f.message for f in findings] == [
        "aut0-code/aut0 has shared_repo: true; set factory_owner"
    ]
    config, findings = _inbox_config(tmp_path, aut0_keys=f"{keys}factory_owner: max\n")
    assert findings == [] and config is not None
    assert config.factory_owner == "max"
    assert [project.shared_repo for project in config.projects] == [False, True]


def test_shared_repo_is_a_boolean(tmp_path: Path) -> None:
    config, findings = _inbox_config(tmp_path, factory_keys="    shared_repo: sometimes\n")
    assert config is None
    assert [f.message for f in findings] == ["projects[0].shared_repo must be true or false"]


@pytest.mark.parametrize(
    "factory_keys,aut0_keys",
    [
        ("", "    shared_repo: true\n    driver_inbox: maxharris1/factory#7\n"),
        ("    driver_inbox: aut0-code/aut0#7\n", "    shared_repo: true\n"),
    ],
)
def test_a_shared_repo_has_no_driver_inbox(
    tmp_path: Path, factory_keys: str, aut0_keys: str
) -> None:
    config, findings = _inbox_config(
        tmp_path, factory_keys=factory_keys, aut0_keys=f"{aut0_keys}factory_owner: max\n"
    )
    assert config is None
    assert any("driver_inbox cannot be used with shared_repo: true" in f.message for f in findings)
