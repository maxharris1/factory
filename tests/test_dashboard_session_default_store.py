from pathlib import Path

import pytest

from tests.test_dashboard_http import (  # noqa: F401
    MAX_TOKEN, Client, _start_persistent, _stop_server, actions_site, fake_github, server_module, site,
)

ROOT = Path(__file__).resolve().parent.parent
ENV = {"DASHBOARD_GITHUB_CLIENT_ID": "Ov23liTESTCLIENT", "DASHBOARD_APPROVER": "maxharris1",
       "DASHBOARD_ACTION_CLIENTS": "100.64.0.2"}


def _config(env: dict[str, str]):
    return server_module.check_actions(ENV | env, "100.64.0.1", "factory-dash")


def _folder(path: Path) -> Path:
    path.mkdir(mode=0o700)
    return path


def test_a_restart_keeps_the_sign_in_with_only_the_units_state_directory(
    actions_site: Path, fake_github, tmp_path: Path
) -> None:
    config = _config({"STATE_DIRECTORY": str(_folder(tmp_path / "state"))})
    keep = {"session_seconds": config.session_seconds}
    server, thread = _start_persistent(actions_site, fake_github, config.session_store, **keep)
    client = Client(server.server_address[1])
    try:
        assert client.sign_in(fake_github, MAX_TOKEN) == "signed-in"
    finally:
        _stop_server(server, thread)
    server, thread = _start_persistent(actions_site, fake_github, config.session_store, **keep)
    client.port = server.server_address[1]
    try:
        assert client.session()["signed_in"] is True
        assert client.post("/api/comment", {"repo": "maxharris1/widgets", "kind": "issue", "number": 12,
                                            "body": "Still me."})[0] == 201
    finally:
        _stop_server(server, thread)


def test_the_state_directory_is_only_the_default(tmp_path: Path) -> None:
    unit, chosen = _folder(tmp_path / "unit"), _folder(tmp_path / "chosen")
    default = _config({"STATE_DIRECTORY": str(unit)})
    assert (default.session_store, default.session_seconds) == (unit, 90 * 86400)
    assert _config({"STATE_DIRECTORY": str(unit), "DASHBOARD_SESSION_STORE": str(chosen)}).session_store == chosen
    assert _config({}).session_store is None
    assert server_module.check_actions({"STATE_DIRECTORY": str(unit)}, "100.64.0.1", "factory-dash") is None


def test_a_state_directory_others_can_read_is_refused(tmp_path: Path) -> None:
    folder = _folder(tmp_path / "state")
    folder.chmod(0o755)
    with pytest.raises(server_module.ConfigError, match="mode 0700"):
        _config({"STATE_DIRECTORY": str(folder)})


def test_the_unit_gives_the_server_a_private_state_directory() -> None:
    unit = (ROOT / "deploy" / "factory-dashboard-http.service").read_text(encoding="utf-8").splitlines()
    assert {"StateDirectory=factory-dashboard-sessions", "StateDirectoryMode=0700"} <= set(unit)
