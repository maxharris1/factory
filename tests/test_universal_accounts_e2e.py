"""End-to-end unit and UI integration tests for universal multi-account provisioning (Phases 2-4)."""

from __future__ import annotations

import copy
import json
import os
import stat
from pathlib import Path

import pytest

from lib import account_doctor, account_signin, github_app_token, harnesses, machines_yml, orch_yml, signin_relay
from lib.dashboard import render_static_assets
from lib.dashboard_pages import accounts as mc_accounts
from tests import dashboard_test_support as live_editor
from tests import dashboard_test_support as legacy
from tests.dashboard_test_support import _snapshot, needs_node, run_harness
from tests.test_dashboard_machine import SIGNED_IN as MC_SIGNED_IN, _card, _rich_snapshot, _run_machine
from tests.test_dashboard_mc_accounts import (
    SETTLE,
    SIGNED_IN,
    _add_ctl,
    _add_snapshot,
    _device,
    _drive_add,
    _drive_signin,
    _signin_button,
    _signin_posts,
    _signin_snapshot,
    _signin_start,
    _signin_view,
    _with,
)


# --- 1. Driver SignInSpec + Cursor & Gemini sign-in parsing + localhost callback security ---


def test_all_four_drivers_declare_signin_specs_and_parse_urls() -> None:
    specs = {h: harnesses.signin_spec_for(h) for h in ("claude", "codex", "cursor", "gemini")}
    assert specs["claude"] is not None and specs["claude"].flow == "paste_code"
    assert specs["codex"] is not None and specs["codex"].flow == "device_approval"
    assert specs["cursor"] is not None and specs["cursor"].flow == "device_approval"
    assert specs["gemini"] is not None and specs["gemini"].flow == "localhost_callback"

    cursor_prompt = account_signin.parse_output(
        "cursor",
        b"Open https://cursor.com/loginDeepControl?challenge=abc123 in your browser\n",
    )
    assert cursor_prompt is not None
    assert cursor_prompt.url == "https://cursor.com/loginDeepControl?challenge=abc123"
    assert cursor_prompt.code is None

    gemini_url = (
        "https://accounts.google.com/o/oauth2/v2/auth?"
        "client_id=123&redirect_uri=http%3A%2F%2F127.0.0.1%3A43210%2Foauth2callback&state=xyz"
    )
    gemini_prompt = account_signin.parse_output("gemini", f"Please visit:\n{gemini_url}\n".encode())
    assert gemini_prompt is not None
    assert gemini_prompt.url == gemini_url
    assert account_signin.callback_port(gemini_url) == 43210


def test_validate_callback_url_accepts_localhost_and_rejects_unsafe_urls() -> None:
    good = "http://127.0.0.1:43210/oauth2callback?code=4/abc&state=xyz"
    assert account_signin.validate_callback_url(good.encode("ascii"), expected_port=43210) == good
    assert account_signin.validate_callback_url(good.encode("ascii"), expected_port=9999) is None
    assert (
        account_signin.validate_callback_url(b"http://localhost:8080/cb?code=1")
        == "http://localhost:8080/cb?code=1"
    )

    for bad in (
        b"",
        b"https://127.0.0.1:43210/cb?code=1",
        b"http://evil.example:43210/cb?code=1",
        b"http://127.0.0.2:43210/cb?code=1",
        b"http://127.0.0.1:80/cb?code=1",
        b"http://127.0.0.1:43210/cb?code=1#frag",
        b"http://user@127.0.0.1:43210/cb?code=1",
        b"http://127.0.0.1:43210/cb?code=1\nwhoami",
    ):
        assert account_signin.validate_callback_url(bad) is None, bad

    script = account_signin.callback_script(good)
    assert "curl -fsS --max-time 15" in script
    with pytest.raises(ValueError):
        account_signin.callback_script("https://evil.example/cb")


# --- 2. Schema validation + batched doctor for api_key and endpoint accounts ---


def test_machines_yml_validates_auth_mode_endpoint_and_sharding(tmp_path: Path) -> None:
    good_yml = tmp_path / "good.yml"
    good_yml.write_text(
        "orch_host: box\n"
        "accounts:\n"
        "  - {id: claude-api, harness: claude, auth_mode: api_key, placement: all, signed_in_on: [box], max_jobs: 2}\n"
        "  - {id: codex-ollama, harness: codex, auth_mode: endpoint, endpoint: 'http://127.0.0.1:11434/v1', "
        "endpoint_scope: local, placement: shard, shard_count: 2, signed_in_on: [box], max_jobs: 2}\n"
        "devices:\n"
        "  - name: box\n"
        "    local: true\n"
        "    slot_max: 2\n"
        "    harnesses: {claude: claude-bot, codex: codex-bot}\n"
        "    home: /home/{bot}\n",
        encoding="utf-8",
    )
    cfg, findings = machines_yml.load_machines_yml(good_yml)
    assert cfg is not None
    assert [f for f in findings if f.severity == "error"] == []
    assert cfg.account("claude-api").auth_mode == "api_key"
    assert cfg.account("claude-api").placement == "all"
    ollama = cfg.account("codex-ollama")
    assert ollama.auth_mode == "endpoint"
    assert ollama.endpoint == "http://127.0.0.1:11434/v1"
    assert ollama.placement == "shard" and ollama.shard_count == 2

    # Rejects embedded credentials in endpoint URL.
    bad_yml = tmp_path / "bad.yml"
    bad_yml.write_text(
        "orch_host: box\n"
        "accounts:\n"
        "  - {id: bad-ep, harness: codex, auth_mode: endpoint, endpoint: 'http://user:pass@127.0.0.1:11434/v1', "
        "signed_in_on: [box]}\n"
        "devices:\n"
        "  - name: box\n"
        "    local: true\n"
        "    slot_max: 2\n"
        "    harnesses: {codex: codex-bot}\n"
        "    home: /home/{bot}\n",
        encoding="utf-8",
    )
    _, bad_findings = machines_yml.load_machines_yml(bad_yml)
    assert any(f.severity == "error" for f in bad_findings)


def test_doctor_status_script_probes_api_key_and_endpoint_accounts() -> None:
    script = account_doctor.status_script(
        "codex",
        [
            "/home/codex-bot/.factory-accounts/codex-key",
            "/home/codex-bot/.factory-accounts/codex-ep",
        ],
        modes=[
            ("api_key", None),
            ("endpoint", "http://127.0.0.1:11434/v1"),
        ],
    )
    assert "test -s " in script
    assert "http://127.0.0.1:11434/v1" in script
    assert "/models" in script
    # Verify parsers for both new auth modes.
    api_ok = account_doctor.parse_api_key("codex-key", "pc", "codex", 0, b"ORCH-API-KEY-OK\n")
    assert api_ok.logged_in is True and api_ok.auth_method == "api_key"
    api_bad = account_doctor.parse_api_key("codex-key", "pc", "codex", 1, b"")
    assert api_bad.logged_in is False
    ep_ok = account_doctor.parse_endpoint("codex-ep", "pc", "codex", 0, b'{"status":"ok"}\n')
    assert ep_ok.logged_in is True and ep_ok.auth_method == "endpoint"


# --- 3. GitHub App default_app fallback and zero-SSH bootstrap_gh_script ---


def test_github_app_default_app_fallback_and_bootstrap_script(tmp_path: Path) -> None:
    key = tmp_path / "app.pem"
    key.write_text("-----BEGIN RSA PRIVATE KEY-----\ntest\n-----END RSA PRIVATE KEY-----\n", encoding="utf-8")
    orch_path = tmp_path / "orch.yml"
    orch_path.write_text(
        "poll_seconds: 60\n"
        "projects:\n"
        "  - repo: acme/app\n"
        "    factory_ref: main\n"
        "approver_logins: [alice]\n"
        "trusted_logins:\n"
        "  alice: [claude-bot]\n"
        "  claude-bot[bot]: [claude-bot]\n"
        "github_app:\n"
        "  enabled: true\n"
        "  default_app: claude-bot\n"
        "  apps:\n"
        "    claude-bot:\n"
        "      bot_login: claude-bot[bot]\n"
        "      app_id: 12345\n"
        "      installations:\n"
        "        acme: 67890\n"
        f"      private_key_file: {key}\n",
        encoding="utf-8",
    )
    cfg, findings = orch_yml.load_orch_yml(orch_path)
    assert cfg is not None
    assert [f for f in findings if f.severity == "error"] == []
    assert cfg.github_app is not None
    assert cfg.github_app.default_app == "claude-bot"
    # Any new bot falls back to default_app seamlessly.
    assert cfg.github_app.app_for("cursor-bot").app_id == 12345
    assert cfg.github_app.app_for("gemini-bot").app_id == 12345

    boot_script = github_app_token.bootstrap_gh_script("/srv/factory", "/home/cursor-bot/.config/factory/app-tokens")
    assert "/srv/factory/deploy/app-token-service.sh" in boot_script
    assert "install-harness" in boot_script
    assert "/home/cursor-bot/.config/factory/app-tokens" in boot_script
    eff = github_app_token.effective_apps(cfg.github_app, ("claude-bot", "cursor-bot", "gemini-bot"))
    assert {app.bot for app in eff} == {"claude-bot", "cursor-bot", "gemini-bot"}


# --- 4. Mission Control UI Node tests (accounts.html & machine.html) ---


@pytest.fixture(scope="module")
def mc_base(tmp_path_factory: pytest.TempPathFactory) -> dict:
    return _snapshot(tmp_path_factory.mktemp("universal_mc"))


@needs_node
def test_accounts_ui_gemini_localhost_callback_and_cursor_device_approval(tmp_path: Path, mc_base: dict) -> None:
    # Gemini localhost_callback flow: displays Google OAuth link + callback paste input, posts /api/accounts/signin/callback.
    gem_snap = _signin_snapshot(mc_base, "gemini", single=True)
    gem_snap["accounts"][0]["signed_in_on"][0]["signin_flow"] = "localhost_callback"
    gem_url = "https://accounts.google.com/o/oauth2/v2/auth?client_id=1&redirect_uri=http%3A%2F%2F127.0.0.1%3A43210%2Fcb"
    cb_input = {"attr": {"data-field": "signin-callback"}}
    out = _drive_signin(
        tmp_path / "gemini",
        gem_snap,
        [
            ["click", _signin_button()],
            legacy.TICK,
            ["snap", "awaiting"],
            ["focus", {"pick": cb_input, "props": {"value": "http://127.0.0.1:43210/cb?code=ok"}}],
            ["click", {"attr": {"data-op": "signin-callback"}}],
            ["snap", "sent"],
            legacy.TICK,
        ],
        [
            legacy.START,
            legacy._view(state="awaiting-callback", url=gem_url, expires_at=legacy.LOADED_AT + 601),
            ("POST", "/api/accounts/signin/callback", 202, {}),
            legacy._view(state="verifying", result="ok"),
        ],
    )
    awaiting = legacy._snap(out, "awaiting")
    assert 'data-field="signin-callback"' in awaiting
    assert "accounts.google.com" in awaiting
    assert "callback sent" in legacy._snap(out, "sent")
    assert (
        "POST",
        "/api/accounts/signin/callback",
        {"id": legacy.SIGNIN_ID, "url": "http://127.0.0.1:43210/cb?code=ok"},
    ) in legacy._requests(out)

    # Cursor device_approval flow: displays cursor.com browser approval link without code box.
    cur_snap = _signin_snapshot(mc_base, "cursor", single=True)
    cur_snap["accounts"][0]["signed_in_on"][0]["signin_flow"] = "device_approval"
    cur_url = "https://cursor.com/loginDeepControl?challenge=xyz"
    cur_out = _drive_signin(
        tmp_path / "cursor",
        cur_snap,
        [["click", _signin_button()], legacy.TICK, ["snap", "waiting"]],
        [
            legacy.START,
            legacy._view(state="awaiting-approval", url=cur_url, expires_at=legacy.LOADED_AT + 601),
        ],
    )
    waiting = legacy._snap(cur_out, "waiting")
    assert f'href="{cur_url}"' in waiting
    assert 'data-field="signin-code"' not in waiting
    assert 'data-field="signin-callback"' not in waiting


@needs_node
def test_accounts_ui_add_endpoint_shard_and_write_only_secret(tmp_path: Path, mc_base: dict) -> None:
    snap = _add_snapshot(mc_base)
    applied = live_editor._with_results(
        snap,
        {"id": "add-ep", "target": "account", "field": "add", "account": "ollama-1", "result": "applied"},
    )
    harness = live_editor._editor_harness(
        SIGNED_IN,
        [
            {"status": 202, "body": {"id": "add-ep"}},
            {"status": 202, "body": {"id": "sec-ep"}},
        ],
    ).replace("url === '/api/settings'", "(url === '/api/settings' || url === '/api/accounts/secret')")
    out = run_harness(
        tmp_path,
        harness,
        render_static_assets(snap)["app.js"],
        snap,
        "accounts",
        ["mc-accounts"],
        [
            live_editor._set(_add_ctl(**{"data-field": "id"}), value="ollama-1"),
            live_editor._set(_add_ctl(**{"data-field": "harness"}), value="codex"),
            live_editor._set(_add_ctl(**{"data-field": "max_jobs"}), value="2"),
            live_editor._set(_add_ctl(**{"data-field": "auth_mode"}), value="endpoint"),
            live_editor._set(_add_ctl(**{"data-field": "placement"}), value="shard"),
            live_editor._set(_add_ctl(**{"data-field": "endpoint"}), value="http://127.0.0.1:11434/v1"),
            live_editor._set(_add_ctl(**{"data-field": "shard_count"}), value="2"),
            live_editor._set(_add_ctl(**{"data-field": "api_key"}), value="sk-local-secret"),
            ["click", _add_ctl(**{"data-op": "add"})],
            SETTLE,
            ["read", _add_ctl(**{"data-field": "api_key"})],
            ["poll", applied],
            SETTLE,
        ],
    )
    posts = live_editor._posts(out)
    assert posts[0]["url"] == "/api/settings"
    assert posts[0]["body"] == {
        "target": "account",
        "op": "add",
        "account": "ollama-1",
        "harness": "codex",
        "max_jobs": 2,
        "signed_in_on": [],
        "auth_mode": "endpoint",
        "endpoint": "http://127.0.0.1:11434/v1",
        "endpoint_scope": "local",
        "placement": "shard",
        "shard_count": 2,
    }
    # Write-only API key was cleared immediately from the input and never sent to /api/settings.
    assert live_editor._reads(out)[0]["value"] == ""
    assert "sk-local-secret" not in json.dumps(posts[0]["body"])
    # Once add applied, accounts.js automatically pushed the secret via /api/accounts/secret.
    assert posts[1]["url"] == "/api/accounts/secret"
    assert posts[1]["body"] == {"account": "ollama-1", "secret": "sk-local-secret"}


@needs_node
def test_accounts_ui_pair_debug_drawer_and_manage_drawer_actions(tmp_path: Path, mc_base: dict) -> None:
    snap = _with(
        mc_base,
        accounts=[
            {
                "id": "cursor-2",
                "harness": "cursor",
                "auth_mode": "oauth",
                "placement": "shard",
                "shard_count": 2,
                "recommended_devices": ["box", "pc"],
                "max_jobs": 2,
                "paused": False,
                "read_only": None,
                "signed_in_on": [
                    {
                        "device": "pc",
                        "status": "signed-out",
                        "gh_status": "ok",
                        "signin_supported": True,
                        "signin_flow": "device_approval",
                        "diagnostic": {
                            "source": "doctor",
                            "updated_at": 1800000000.0,
                            "cli_version": "cursor-agent 1.2.3",
                            "fingerprint_short": "deadbeef",
                            "gh_status": "ok",
                            "detail": "not logged in",
                            "redacted_output": "cursor-agent status: signed out",
                        },
                    }
                ],
            }
        ],
        slots={"devices": [_device("box", ["cursor"]), _device("pc", ["cursor"])]},
    )
    row = {"attr": {"data-account": "cursor-2"}}
    out = _drive_add(
        tmp_path,
        snap,
        [
            ["click", {"attr": {"data-device": "pc"}, "within": row}],
            ["grab", "mc-accounts"],
            ["click", {"attr": {"data-op": "pair-smoke-probe"}, "within": row}],
            SETTLE,
            ["click", {"attr": {"data-op": "manage-account"}, "within": row}],
            ["grab", "mc-accounts"],
            ["click", {"attr": {"data-op": "rebalance"}, "within": row}],
            SETTLE,
        ],
        [
            {"status": 202, "body": {"id": "smoke-1"}},
            {"status": 202, "body": {"id": "reb-1"}},
        ],
    )
    grabs = [step["grab"] for step in out["steps"] if "grab" in step]
    assert "cursor-agent 1.2.3" in grabs[0]
    assert "fp:deadbeef" in grabs[0]
    assert "cursor-agent status: signed out" in grabs[0]
    assert "Rebalance shards (box, pc)" in grabs[1]
    posts = live_editor._posts(out)
    assert [p["body"] for p in posts] == [
        {"target": "account", "op": "smoke-probe", "account": "cursor-2", "device": "pc"},
        {
            "target": "account",
            "op": "set",
            "account": "cursor-2",
            "field": "signed_in_on",
            "expect": ["pc"],
            "value": ["box", "pc"],
        },
    ]


@needs_node
def test_machine_ui_bootstrap_button_posts_and_tracks_result(tmp_path: Path, mc_base: dict) -> None:
    snap = _rich_snapshot(mc_base)
    later = copy.deepcopy(snap)
    later["generated_at_epoch"] += 2
    later["settings"]["results"].append(
        {
            "id": "boot-1",
            "actor": "maxharris1",
            "requested_at": "2026-11-17T12:00:00Z",
            "applied_at": "2026-11-17T12:00:15Z",
            "device": "pc",
            "field": "bootstrap",
            "previous": None,
            "new": "gh+accounts ready",
            "target": "bootstrap",
            "result": "applied",
            "error": None,
            "restarted": [],
            "pending": [],
        }
    )
    out = _run_machine(
        tmp_path,
        snap,
        session=MC_SIGNED_IN,
        reply={"status": 202, "body": {"id": "boot-1"}},
        actions=[
            ["click_in", {"panel": "mc-devices", "device": "pc", "field": "bootstrap"}],
            ["poll", later],
        ],
    )
    assert [step["body"] for step in out["steps"] if "post" in step] == [{"target": "bootstrap", "device": "pc"}]
    assert "Done · gh+accounts ready" in _card(out["html"]["mc-devices"], "pc")


@needs_node
def test_pair_drawer_cursor_oauth_signin_stays_anchored_and_shows_clear_auto_approval_flow(
    tmp_path: Path, mc_base: dict
) -> None:
    snap = _signin_snapshot(mc_base, "cursor", single=True)
    snap["accounts"][0]["id"] = "cursor-ultra"
    snap["accounts"][0]["signed_in_on"][0]["signin_flow"] = "device_approval"
    later = copy.deepcopy(snap)
    later["generated_at_epoch"] += 5
    row = {"attr": {"data-account": "cursor-ultra"}}
    drawer = {"attr": {"data-pair": "cursor-ultra@pc"}}
    cursor_url = "https://cursor.com/loginDeepControl?challenge=tok123"
    out = _drive_signin(
        tmp_path,
        snap,
        [
            ["click", {"attr": {"data-device": "pc"}, "within": row}],
            ["click", {"attr": {"data-op": "pair-signin"}, "within": drawer}],
            ["snap", "accepted"],
            legacy.TICK,
            ["poll", later],
            ["snap", "waiting"],
        ],
        [
            legacy.START,
            legacy._view(
                state="awaiting-approval",
                url=cursor_url,
                expires_at="2027-01-15T12:15:00Z",
            ),
        ],
    )
    accepted = legacy._snap(out, "accepted")
    assert "Starting Cursor OAuth on pc" in accepted
    assert 'data-field="signin-code"' not in accepted
    assert legacy.REMIND not in accepted

    waiting = legacy._snap(out, "waiting")
    assert f'href="{cursor_url}" rel="noopener noreferrer" target="_blank"' in waiting
    assert "Open Cursor sign-in" in waiting
    assert "nothing to paste" in waiting
    assert "NaN" not in waiting and "left" in waiting
    assert 'data-field="signin-code"' not in waiting
    assert legacy.REMIND not in waiting
    # Sign-in card remains anchored inside the open pair drawer across snapshot polls.
    assert waiting.index('data-pair="cursor-ultra@pc"') < waiting.index('class="mc-a-signin"')


@needs_node
def test_pair_drawer_allows_explicit_resignin_on_ok_primary_and_manage_drawer_survives_polls(
    tmp_path: Path, mc_base: dict
) -> None:
    snap = _with(
        mc_base,
        accounts=[
            {
                "id": "claude-max-2",
                "label": "Claude Max 2",
                "harness": "claude",
                "max_jobs": 4,
                "paused": False,
                "read_only": None,
                "signed_in_on": [
                    {
                        "device": "pc",
                        "status": "ok",
                        "signin_supported": True,
                        "signin_flow": "paste_code",
                        "primary": True,
                        "device_enabled": True,
                        "command": "ssh pc-claude-bot 'claude auth login'",
                    },
                    {
                        "device": "box",
                        "status": "signed-out",
                        "signin_supported": True,
                        "device_enabled": False,
                    },
                ],
            }
        ],
        slots={
            "devices": [
                {**_device("pc", ["claude"]), "enabled": True},
                {**_device("box", ["claude"]), "enabled": False},
            ]
        },
    )
    later = copy.deepcopy(snap)
    later["generated_at_epoch"] += 5
    row = {"attr": {"data-account": "claude-max-2"}}
    drawer = {"attr": {"data-pair": "claude-max-2@pc"}}

    # 1. Disabled device 'box' must NOT trigger an attention alert even when signed-out.
    assert 'class="mc-a-alert"' not in mc_accounts.main(snap)

    # 2. Clicking 'Re-sign in' on already-ok primary pair pc MUST post /api/accounts/signin (not skip!).
    signin_out = _drive_signin(
        tmp_path / "resignin",
        snap,
        [
            ["click", {"attr": {"data-device": "pc"}, "within": row}],
            ["snap", "drawer"],
            ["click", {"attr": {"data-op": "pair-signin"}, "within": drawer}],
            ["snap", "started"],
        ],
        [legacy.START],
    )
    drawer_html = legacy._snap(signin_out, "drawer")
    assert "Re-sign in" in drawer_html
    assert "ssh pc-claude-bot" in drawer_html
    assert 'data-op="pair-reset-auth"' not in drawer_html
    assert _signin_posts(signin_out) == [{"account": "claude-max-2", "device": "pc"}]

    # 3. Manage drawer preserves typed max_jobs across live polls, and doctor skips disabled 'box'.
    max_input = {"attr": {"data-field": "manage-max-jobs"}, "within": row}
    manage_out = _drive_add(
        tmp_path / "manage",
        snap,
        [
            ["click", {"attr": {"data-op": "doctor"}, "within": row}],
            SETTLE,
            ["click", {"attr": {"data-op": "manage-account"}, "within": row}],
            live_editor._set(max_input, value="7"),
            ["poll", later],
            ["read", max_input],
        ],
        [{"status": 202, "body": {"id": "doc-1"}}],
    )
    assert [p["body"] for p in live_editor._posts(manage_out)] == [
        {"target": "account", "op": "doctor", "account": "claude-max-2", "device": "pc"},
    ]
    assert live_editor._reads(manage_out)[0]["value"] == "7"
