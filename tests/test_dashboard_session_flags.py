from pathlib import Path

import pytest

from tests.test_dashboard_http import (  # noqa: F401
    MAX_TOKEN, NO_LIVE_ROUTES, Client, _direct_env, actions_site, fake_github, serve_actions, server_module, site,
)

LIVE_ROUTES = {"direct": True, "replay": True, "qa_detail": True}
JOB = "0123456789abcdef" * 2
LIVE_PATHS = {"replay": f"/api/jobs/{JOB}/stream", "qa_detail": f"/api/qa/runs/{JOB}"}


@pytest.fixture
def serve_direct(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, actions_site: Path, serve_actions):
    from tests.test_dashboard_direct import state

    where = state(tmp_path)
    monkeypatch.setenv("ORCH_STATE_DIR", str(where.root))

    def start(replay: bool = True) -> Client:
        extra = {}
        if replay:
            (tmp_path / "replays").mkdir(exist_ok=True)
            extra["DASHBOARD_REPLAY_ROOT"] = str(tmp_path / "replays")
        direct = server_module.load_config(_direct_env(actions_site, where.db, **extra), process_user="x")[3]
        return serve_actions(direct=direct)

    return start


def _routed(client: Client) -> dict[str, bool]:
    return {flag: client.raw("GET", path)[0] != 404 for flag, path in LIVE_PATHS.items()}


def test_a_signed_out_direct_session_says_every_live_route_is_served(serve_direct) -> None:
    client = serve_direct()
    assert client.session() == {"signed_in": False, "account_signin": False, **LIVE_ROUTES}
    assert _routed(client) == {"replay": True, "qa_detail": True}


def test_a_direct_server_without_a_replay_root_does_not_offer_replay(serve_direct) -> None:
    client = serve_direct(replay=False)
    assert client.session() == {"signed_in": False, "account_signin": False,
                                "direct": True, "replay": False, "qa_detail": True}
    assert _routed(client) == {"replay": False, "qa_detail": True}


def test_a_pushed_snapshot_session_says_no_live_route_is_served(serve_actions, fake_github) -> None:
    client = serve_actions()
    assert client.session() == {"signed_in": False, "account_signin": False, **NO_LIVE_ROUTES}
    assert _routed(client) == {"replay": False, "qa_detail": False}
    assert client.sign_in(fake_github, MAX_TOKEN) == "signed-in"
    assert client.session() == {"signed_in": True, "login": "maxharris1", "csrf": client.csrf,
                                "account_signin": False, "steer": False, **NO_LIVE_ROUTES}


def test_a_signed_in_direct_session_keeps_its_keys_and_adds_the_flags(serve_direct, fake_github) -> None:
    client = serve_direct()
    assert client.sign_in(fake_github, MAX_TOKEN) == "signed-in"
    assert client.session() == {"signed_in": True, "login": "maxharris1", "csrf": client.csrf,
                                "account_signin": False, "steer": False, **LIVE_ROUTES}
