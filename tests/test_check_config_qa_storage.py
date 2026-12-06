from pathlib import Path

import pytest

from lib import cli
from lib.commands.common import _runtime_config
from lib.orch_yml import QaStorage, load_orch_yml

ROOT = Path(__file__).resolve().parents[1]

ORCH = """\
poll_seconds: 30
projects:
  - repo: owner/repo
trusted_logins:
  maxharris1: [grok-bot]
"""

ENTRY = """\
projects:
  - repo: owner/repo
    qa_storage:
      bucket: factory-qa-owner
      region: us-east-1
      access_key_env: QA_S3_KEY_ID
      secret_key_env: QA_S3_SECRET
      evidence_root: /srv/factory/qa-evidence
      evidence_url: https://dash.example.ts.net
"""
NO_EVIDENCE_URL = ENTRY.replace("      evidence_url: https://dash.example.ts.net\n", "")


@pytest.fixture(autouse=True)
def overlay_on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ORCH_NO_LOCAL_OVERLAY", raising=False)


def qa_factory_md(tmp_path: Path) -> Path:
    text = (ROOT / "examples/cleffy/factory.md").read_text(encoding="utf-8")
    assert "qa:\n  enabled: false\n" in text
    text = text.replace("qa:\n  enabled: false\n", "qa:\n  enabled: true\n", 1)
    path = tmp_path / "factory.md"
    path.write_text(text, encoding="utf-8")
    return path


def write_orch(tmp_path: Path, local: str | None = None) -> Path:
    orch = tmp_path / "orch.yml"
    orch.write_text(ORCH, encoding="utf-8")
    if local is not None:
        (tmp_path / "orch.local.yml").write_text(local, encoding="utf-8")
    return orch


def test_qa_enabled_with_no_storage_entry_is_refused(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    orch = write_orch(tmp_path)
    factory = qa_factory_md(tmp_path)

    status = cli._check_config(["--orch", str(orch), "--factory", f"owner/repo={factory}"])

    assert status == 1
    err = capsys.readouterr().err
    assert "owner/repo has no qa_storage entry" in err
    assert "orch.local.yml" in err


def test_qa_enabled_on_an_unpaired_path_asks_for_the_repo(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    orch = write_orch(tmp_path, ENTRY)
    factory = qa_factory_md(tmp_path)

    status = cli._check_config(["--orch", str(orch), "--factory", str(factory)])

    assert status == 1
    assert "--factory owner/name=PATH" in capsys.readouterr().err


def test_placeholder_mode_accepts_a_missing_storage_entry_with_a_warning(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    orch = write_orch(tmp_path)
    factory = qa_factory_md(tmp_path)

    status = cli._check_config(
        ["--orch", str(orch), "--factory", f"owner/repo={factory}", "--allow-placeholders"]
    )

    out = capsys.readouterr()
    assert status == 0, out.err
    assert "warning: accepted: qa.enabled is true but owner/repo has no qa_storage entry" in out.err


def test_placeholder_mode_accepts_an_unpaired_path_with_a_warning(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    orch = write_orch(tmp_path)
    factory = qa_factory_md(tmp_path)

    status = cli._check_config(["--orch", str(orch), "--factory", str(factory), "--allow-placeholders"])

    out = capsys.readouterr()
    assert status == 0, out.err
    assert "warning: accepted: qa.enabled is true" in out.err
    assert "--factory owner/name=PATH" in out.err


def test_a_storage_entry_without_an_evidence_url_passes_with_a_warning(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    orch = write_orch(tmp_path, NO_EVIDENCE_URL)
    factory = qa_factory_md(tmp_path)

    status = cli._check_config(["--orch", str(orch), "--factory", f"owner/repo={factory}"])

    assert status == 0
    assert "qa_storage.evidence_url is unset" in capsys.readouterr().err


def test_qa_enabled_with_a_storage_entry_passes(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    orch = write_orch(tmp_path, ENTRY)
    factory = qa_factory_md(tmp_path)

    status = cli._check_config(["--orch", str(orch), "--factory", f"owner/repo={factory}"])

    out = capsys.readouterr()
    assert status == 0, out.err
    assert out.out.splitlines()[-1] == "ok"


def test_a_paired_path_without_qa_needs_no_storage_entry(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    orch = write_orch(tmp_path)
    factory = ROOT / "examples/cleffy/factory.md"

    status = cli._check_config(["--orch", str(orch), "--factory", f"owner/repo={factory}"])

    assert status == 0, capsys.readouterr().err


def test_a_storage_entry_parses_from_the_local_overlay(tmp_path: Path) -> None:
    config, findings = load_orch_yml(write_orch(tmp_path, ENTRY))

    assert findings == []
    assert config is not None
    assert config.projects[0].qa_storage == QaStorage(
        bucket="factory-qa-owner",
        region="us-east-1",
        endpoint=None,
        access_key_env="QA_S3_KEY_ID",
        secret_key_env="QA_S3_SECRET",
        evidence_root=Path("/srv/factory/qa-evidence"),
        evidence_url="https://dash.example.ts.net",
    )


@pytest.mark.parametrize(
    ("line", "message"),
    [
        ("      access_key_env: qa-key\n", "qa_storage.access_key_env must be an environment variable name"),
        ("      evidence_root: relative/dir\n", "qa_storage.evidence_root must be an absolute path"),
        ("      endpoint: ftp://example.com\n", "qa_storage.endpoint must be an https URL"),
        ('      endpoint: "https://[::1"\n', "qa_storage.endpoint must be an https URL"),
        ("      endpoint: https://example.com:wrong\n", "qa_storage.endpoint must be an https URL"),
        ("      endpoint: https://example.com:65536\n", "qa_storage.endpoint must be an https URL"),
        ("      bucket: Bad_Bucket\n", "qa_storage.bucket must be an S3 bucket name"),
        ("      color: blue\n", "unknown field 'projects[0].qa_storage.color'"),
    ],
)
def test_a_bad_storage_entry_is_refused(tmp_path: Path, line: str, message: str) -> None:
    key = line.split(":")[0]
    lines = [item for item in ENTRY.splitlines(keepends=True) if not item.startswith(key + ":")]
    config, findings = load_orch_yml(write_orch(tmp_path, "".join(lines) + line))

    assert config is None
    assert message in [finding.message for finding in findings]


def test_a_missing_storage_field_is_refused(tmp_path: Path) -> None:
    local = ENTRY.replace("      secret_key_env: QA_S3_SECRET\n", "")

    config, findings = load_orch_yml(write_orch(tmp_path, local))

    assert config is None
    assert "missing required field 'projects[0].qa_storage.secret_key_env'" in [
        finding.message for finding in findings
    ]


def test_budget_and_floor_parse_as_gib(tmp_path: Path) -> None:
    local = ENTRY + "      evidence_budget_gib: 40\n      min_free_gib: 5\n"

    config, findings = load_orch_yml(write_orch(tmp_path, local))

    assert findings == []
    storage = config.projects[0].qa_storage
    assert (storage.evidence_budget_gib, storage.min_free_gib) == (40, 5)


def test_budget_and_floor_default_off(tmp_path: Path) -> None:
    config, _findings = load_orch_yml(write_orch(tmp_path, ENTRY))

    storage = config.projects[0].qa_storage
    assert (storage.evidence_budget_gib, storage.min_free_gib) == (None, None)


@pytest.mark.parametrize("key", ["evidence_budget_gib", "min_free_gib"])
@pytest.mark.parametrize("value", ["0", "-1", "1.5", '"5"', "true"])
def test_a_bad_budget_or_floor_is_refused(tmp_path: Path, key: str, value: str) -> None:
    config, findings = load_orch_yml(write_orch(tmp_path, ENTRY + f"      {key}: {value}\n"))

    assert config is None
    assert f"qa_storage.{key} must be a positive integer (GiB)" in [finding.message for finding in findings]


def test_an_unknown_shared_account_runner_fails_check_config(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    orch = write_orch(tmp_path, ENTRY)
    orch.write_text(ORCH + "qa:\n  shares_usage_with:\n    gpu-cloud: claude\n", encoding="utf-8")
    factory = qa_factory_md(tmp_path)

    status = cli.main(["check-config", "--orch", str(orch), "--factory", f"owner/repo={factory}"])

    assert status != 0
    assert "qa.shares_usage_with has unknown runner 'gpu-cloud'" in capsys.readouterr().err


def test_lifecycle_days_defaults_to_30(tmp_path: Path) -> None:
    config, findings = load_orch_yml(write_orch(tmp_path, ENTRY))

    assert findings == []
    assert config.projects[0].qa_storage.lifecycle_days == 30


def test_lifecycle_days_parses_as_days(tmp_path: Path) -> None:
    config, findings = load_orch_yml(write_orch(tmp_path, ENTRY + "      lifecycle_days: 7\n"))

    assert findings == []
    assert config.projects[0].qa_storage.lifecycle_days == 7


@pytest.mark.parametrize("value", ["0", "-3", '"30"', "true", "1.5"])
def test_a_bad_lifecycle_days_is_refused(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], value: str
) -> None:
    orch = write_orch(tmp_path, ENTRY + f"      lifecycle_days: {value}\n")
    message = "qa_storage.lifecycle_days must be a positive integer (days)"

    config, findings = load_orch_yml(orch)

    assert config is None
    assert message in [finding.message for finding in findings]
    assert cli.main(["check-config", "--orch", str(orch)]) == 1
    assert message in capsys.readouterr().err


def test_a_misspelled_lifecycle_days_is_refused(tmp_path: Path) -> None:
    config, findings = load_orch_yml(write_orch(tmp_path, ENTRY + "      lifecycle_dayz: 30\n"))

    assert config is None
    assert "unknown field 'projects[0].qa_storage.lifecycle_dayz'" in [finding.message for finding in findings]


def test_evidence_url_parses_without_a_trailing_slash(tmp_path: Path) -> None:
    config, findings = load_orch_yml(write_orch(tmp_path, NO_EVIDENCE_URL + "      evidence_url: https://dash.example.ts.net/\n"))

    assert findings == []
    assert config.projects[0].qa_storage.evidence_url == "https://dash.example.ts.net"


@pytest.mark.parametrize("value", ["http://dash.example", "dash.example", "https://dash.example/?a=1", "7"])
def test_a_bad_evidence_url_is_refused(tmp_path: Path, value: str) -> None:
    config, findings = load_orch_yml(write_orch(tmp_path, NO_EVIDENCE_URL + f"      evidence_url: {value}\n"))

    assert config is None
    assert "qa_storage.evidence_url must be an https URL" in [finding.message for finding in findings]


def test_the_runtime_loader_keeps_starting_on_an_overlay_written_before_evidence_url(tmp_path: Path) -> None:
    config = _runtime_config(write_orch(tmp_path, NO_EVIDENCE_URL))

    storage = config.projects[0].qa_storage
    assert (storage.bucket, storage.evidence_root, storage.evidence_url) == (
        "factory-qa-owner", Path("/srv/factory/qa-evidence"), None,
    )


@pytest.mark.parametrize(
    ("value", "origin"),
    [
        ("HTTPS://Dash.Test/", "https://dash.test"),
        ("https://dash.test:8443/factory/", "https://dash.test:8443/factory"),
    ],
)
def test_an_evidence_url_is_stored_as_its_lowercased_origin_without_a_trailing_slash(tmp_path: Path, value: str, origin: str) -> None:
    config, findings = load_orch_yml(write_orch(tmp_path, NO_EVIDENCE_URL + f"      evidence_url: {value}\n"))

    assert findings == [], findings
    assert config.projects[0].qa_storage.evidence_url == origin


def test_an_evidence_url_with_characters_a_link_cannot_carry_is_refused(tmp_path: Path) -> None:
    config, findings = load_orch_yml(write_orch(tmp_path, NO_EVIDENCE_URL + "      evidence_url: https://dash.test/qa<runs>\n"))

    assert config is None
    assert "qa_storage.evidence_url must be an https URL" in [finding.message for finding in findings]
