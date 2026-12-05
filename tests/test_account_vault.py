"""Tests for lib/account_vault.py: 0600 orch_host vault, SSH stdin push, fan-out, and runtime injection."""

from __future__ import annotations

import os
import stat
from pathlib import Path

import pytest

from lib import account_vault, remote
from lib.machines_yml import load_machines_yml
from lib.remote import Exchanged


MACHINES = """\
orch_host: box
accounts:
  - id: claude-key
    harness: claude
    auth_mode: api_key
    signed_in_on: [box, pc]
    max_jobs: 2
  - id: codex-local
    harness: codex
    auth_mode: endpoint
    endpoint: http://127.0.0.1:11434/v1
    endpoint_scope: local
    signed_in_on: [pc]
    max_jobs: 2
devices:
  - name: box
    local: true
    slot_max: 2
    harnesses: {claude: claude-bot, codex: codex-bot}
    home: __BOX_HOME__
  - name: pc
    tailscale_name: pc.example.ts.net
    slot_max: 2
    harnesses: {claude: claude-bot, codex: codex-bot}
    workdir_root: /home/{bot}/work
    ssh_alias: pc-{bot}
    factory_root: /srv/factory
    home: /home/{bot}
"""


class FakeTransport:
    def __init__(self, code: int = 0) -> None:
        self.code = code
        self.calls: list[tuple[tuple[str, ...], bytes | None]] = []

    def exchange(self, argv: list[str], *, timeout: float, input: bytes | None = None) -> Exchanged:
        self.calls.append((tuple(argv), input))
        return Exchanged(self.code, b"", b"", False)


def _config(tmp_path: Path):
    box_home = tmp_path / "box-home" / "{bot}"
    path = tmp_path / "machines.yml"
    path.write_text(MACHINES.replace("__BOX_HOME__", str(box_home)), encoding="utf-8")
    cfg, findings = load_machines_yml(path)
    assert cfg is not None
    assert [f for f in findings if f.severity == "error"] == []
    return cfg


def test_vault_store_read_delete_enforces_0600_and_validates_secrets(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    secret = b"sk-test-secret-value-12345"

    stored = account_vault.store_secret(vault, "claude-key", b"  " + secret + b"  ")
    assert stat.S_IMODE(os.stat(vault).st_mode) == 0o700
    assert stat.S_IMODE(os.stat(stored).st_mode) == 0o600
    assert account_vault.read_secret(vault, "claude-key") == secret

    assert account_vault.delete_secret(vault, "claude-key") is True
    assert account_vault.read_secret(vault, "claude-key") is None
    assert account_vault.delete_secret(vault, "claude-key") is False

    for bad in (b"", b"   ", b"line1\nline2", b"has\x00null", b"x" * (account_vault.MAX_SECRET_BYTES + 1)):
        with pytest.raises(account_vault.VaultError) as exc:
            account_vault.store_secret(vault, "claude-key", bad)
        if bad.strip():
            assert bad.decode("latin1") not in str(exc.value)

    for bad_id in ("../escape", "bad id", "", "a/b"):
        with pytest.raises(account_vault.VaultError):
            account_vault.secret_path(vault, bad_id)


def test_vault_read_refuses_symlinks(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    vault.mkdir()
    outside = tmp_path / "outside.txt"
    outside.write_bytes(b"should-not-read")
    (vault / "claude-key.secret").symlink_to(outside)
    assert account_vault.read_secret(vault, "claude-key") is None


def test_push_secret_uses_stdin_never_argv_and_fanout_writes_local_and_remote(tmp_path: Path) -> None:
    cfg = _config(tmp_path)
    vault = tmp_path / "vault"
    secret = b"sk-ant-api-canary-secret-9988"
    account_vault.store_secret(vault, "claude-key", secret)
    transport = FakeTransport()

    results = account_vault.fanout_account(vault, cfg, transport, "claude-key")
    assert results == {"box": True, "pc": True}

    local_home = cfg.account_home("box", "claude", "claude-key")
    assert local_home is not None
    local_secret = Path(local_home) / account_vault.SECRET_FILE
    assert local_secret.read_bytes() == secret
    assert stat.S_IMODE(os.stat(local_secret).st_mode) == 0o600

    assert len(transport.calls) == 1
    argv, stdin_bytes = transport.calls[0]
    assert stdin_bytes == secret
    assert secret.decode() not in " ".join(argv)
    assert "chmod 600" in " ".join(argv)

    # Device fan-out only pushes accounts that actually have a stored secret.
    transport2 = FakeTransport()
    dev_results = account_vault.fanout_device(vault, cfg, transport2, "pc")
    assert dev_results == {"claude-key": True}
    assert len(transport2.calls) == 1


def test_endpoint_env_and_reset_auth_script() -> None:
    assert account_vault.endpoint_env("codex", "http://127.0.0.1:11434/v1") == {
        "OPENAI_BASE_URL": "http://127.0.0.1:11434/v1"
    }
    assert account_vault.endpoint_env("claude", "http://127.0.0.1:8080") == {
        "ANTHROPIC_BASE_URL": "http://127.0.0.1:8080"
    }
    assert account_vault.endpoint_env("gemini", "http://127.0.0.1:9000") == {
        "GOOGLE_GEMINI_BASE_URL": "http://127.0.0.1:9000"
    }
    script = account_vault.reset_auth_script("/home/claude-bot/.factory-accounts/claude-b")
    assert "/home/claude-bot/.factory-accounts/claude-b" in script
    assert ".credentials.json" in script and "auth.json" in script and "oauth_creds.json" in script


def test_remote_start_script_injects_secret_from_file_without_reporting_it() -> None:
    target = remote.RemoteTarget(
        device="pc",
        alias="pc-codex-bot",
        user="codex-bot",
        workdir_root="/home/codex-bot/work",
        job_id="job-1",
        tag="a" * 32,
    )
    base = remote.start_script(
        target,
        ["codex", "--model", "local"],
        {"OPENAI_BASE_URL": "http://127.0.0.1:11434/v1"},
        unset=("OPENAI_API_KEY",),
    )
    with_secret = remote.start_script(
        target,
        ["codex", "--model", "local"],
        {"OPENAI_BASE_URL": "http://127.0.0.1:11434/v1"},
        unset=("OPENAI_API_KEY",),
        secret_env=("OPENAI_API_KEY", "/home/codex-bot/.factory-accounts/codex-local/secret"),
    )
    assert base != with_secret
    assert "/home/codex-bot/.factory-accounts/codex-local/secret" in with_secret
    assert "IFS= read -r OPENAI_API_KEY <" in with_secret
    assert "export OPENAI_API_KEY;" in with_secret
    assert "IFS= read -r OPENAI_API_KEY" not in base
