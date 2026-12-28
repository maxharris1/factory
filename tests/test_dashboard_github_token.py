"""GitHub refusing the token must not end the dashboard session (it only blocks GitHub calls)."""
from pathlib import Path

import pytest

from tests.dashboard_test_support import needs_node
from tests.test_dashboard_http import (  # noqa: F401
    IDENTITIES, MAX_TOKEN, Client, _start_persistent, _stop_server, actions_site, advance_clock, comment,
    fake_github, server_module, session_store, site,
)
from tests.test_dashboard_session_cookies import COMMENT, _ask, _signed_in
from tests.test_dashboard_inbox import (  # noqa: F401
    ACT_URL, HEAD_OK, SESSION, SIGN_IN_BUTTON, _now, _sole, _waiting, seeded,
)

REFUSED = (502, {"error": "github", "github_status": 401})


@pytest.fixture
def boot(actions_site: Path, fake_github, session_store: Path):
    running = []

    def start(client: Client | None = None) -> Client:
        while running:
            _stop_server(*running.pop())
        running.append(_start_persistent(actions_site, fake_github, session_store))
        client = client or Client(0)
        client.port, client.server = running[-1][0].server_address[1], running[-1][0]
        return client

    yield start
    while running:
        _stop_server(*running.pop())


def _github_calls(fake) -> list[str]:
    return [call for call in fake.calls if not call.startswith("POST /login")]


def test_a_revoked_token_blocks_github_but_keeps_the_session_through_restart_and_renewal(
    boot, fake_github, monkeypatch, advance_clock
) -> None:
    client = boot()
    assert client.sign_in(fake_github, MAX_TOKEN) == "signed-in"
    monkeypatch.delitem(IDENTITIES, MAX_TOKEN)
    assert comment(client) == REFUSED
    assert client.session()["signed_in"] is True

    asked = len(_github_calls(fake_github))
    assert comment(client) == REFUSED
    assert len(_github_calls(fake_github)) == asked  # a dropped token is never sent again

    advance_clock(2 * 86400)
    assert client.session()["signed_in"] is True  # renewed and written without a token
    boot(client)
    assert client.session()["signed_in"] is True
    assert comment(client) == REFUSED
    assert len(_github_calls(fake_github)) == asked

    monkeypatch.setitem(IDENTITIES, MAX_TOKEN, (200, {"login": "maxharris1", "type": "User"}))
    assert client.sign_in(fake_github, MAX_TOKEN) == "signed-in"
    assert comment(client)[0] == 201


def test_one_401_that_github_does_not_repeat_changes_nothing(boot, fake_github) -> None:
    client = boot()
    assert client.sign_in(fake_github, MAX_TOKEN) == "signed-in"
    fake_github.fail = 401
    assert comment(client) == (REFUSED[0], REFUSED[1] | {"retry": True})
    fake_github.fail = None
    assert comment(client)[0] == 201


@needs_node
@pytest.mark.parametrize("retry", [False, True])
def test_the_inbox_offers_a_sign_in_only_when_github_refused_the_token_twice(
    tmp_path: Path, seeded: dict, retry: bool
) -> None:
    snapshot = _sole(seeded, _waiting(seeded["tickets"][0], "awaiting-ok", comment_id=None, actions=("ok",)))
    body = REFUSED[1] | ({"retry": True} if retry else {})
    out = _now(tmp_path, snapshot, SESSION | HEAD_OK | {ACT_URL: {"status": 502, "body": body}}, "ok", [])
    toast = out["html"]["in-toast"]
    assert (SIGN_IN_BUTTON in toast) is not retry
    assert ("GitHub refused the comment (HTTP 401). Nothing was posted." in toast) is retry


def _stored_token(client: Client) -> str | None:
    session_id, key = server_module._parse_session_cookie(client.cookies["factory_session"])
    stored = client.server.actions.store.load(session_id, key)
    return stored and stored[1]


def test_a_refused_token_is_gone_from_the_store_and_a_restart_does_not_send_it_again(
    boot, fake_github, monkeypatch
) -> None:
    client = boot()
    assert client.sign_in(fake_github, MAX_TOKEN) == "signed-in"
    monkeypatch.delitem(IDENTITIES, MAX_TOKEN)
    assert comment(client) == REFUSED
    assert _stored_token(client) == ""
    asked = len(_github_calls(fake_github))
    boot(client)
    assert client.session()["signed_in"] is True
    assert comment(client) == REFUSED
    assert len(_github_calls(fake_github)) == asked


def _during_the_second_ask(client: Client, monkeypatch, happens) -> None:
    def user(token: str) -> dict:
        happens(client.server.actions)
        raise server_module.GitHubError(401)

    monkeypatch.setattr(client.server.actions.github, "user", user)


@pytest.mark.parametrize("everywhere", [False, True])
def test_dropping_a_token_does_not_bring_back_a_session_signed_out_meanwhile(
    boot, fake_github, session_store: Path, monkeypatch, everywhere: bool
) -> None:
    client = boot()
    assert client.sign_in(fake_github, MAX_TOKEN) == "signed-in"
    session_id = client.cookies["factory_session"].partition(".")[0]
    _during_the_second_ask(client, monkeypatch,
                           lambda actions: actions.sign_out(session_id, all_sessions=everywhere))
    fake_github.fail = 401
    assert comment(client) == REFUSED
    assert list(session_store.iterdir()) == []
    assert client.session()["signed_in"] is False
    boot(client)
    assert client.session()["signed_in"] is False


@pytest.mark.parametrize("in_memory", [True, False])
def test_dropping_a_token_leaves_a_newer_one_alone(boot, fake_github, monkeypatch, in_memory: bool) -> None:
    client = boot()
    assert client.sign_in(fake_github, MAX_TOKEN) == "signed-in"
    session_id, key = server_module._parse_session_cookie(client.cookies["factory_session"])

    def replace(actions) -> None:
        held = actions.sessions.pop(session_id)._replace(token="gho_newer")
        actions.store.save(session_id, key, login=held.login, token=held.token, csrf=held.csrf,
                           created_ns=held.created_ns, expires_at=held.wall_expires_at)
        if in_memory:
            actions.sessions[session_id] = held

    _during_the_second_ask(client, monkeypatch, replace)
    fake_github.fail = 401
    comment(client)
    assert client.session()["signed_in"] is True
    assert client.server.actions.sessions[session_id].token == _stored_token(client) == "gho_newer"


def test_a_store_that_cannot_write_keeps_the_answer_and_the_session(boot, fake_github, monkeypatch, capfd) -> None:
    client = boot()
    assert client.sign_in(fake_github, MAX_TOKEN) == "signed-in"
    monkeypatch.delitem(IDENTITIES, MAX_TOKEN)

    def full(*args, **kwargs):
        raise OSError(28, "No space left on device")

    with monkeypatch.context() as patched:
        patched.setattr(server_module.os, "rename", full)
        assert comment(client) == REFUSED
        assert "session store token drop failed" in capfd.readouterr().err
        assert client.session()["signed_in"] is True
        assert _stored_token(client) == MAX_TOKEN
    asked = len(_github_calls(fake_github))
    assert comment(client) == REFUSED  # the next refusal writes what could not be written
    assert _stored_token(client) == "" and len(_github_calls(fake_github)) == asked


def test_dropped_token_two_cookies_restart_sign_in_and_sign_out_end_to_end(
    actions_site: Path, fake_github, session_store: Path, monkeypatch
) -> None:
    """One browser over a change of DASHBOARD_REQUIRE_AUTH_READS: it holds a cookie on each path."""
    running = []

    def start(reads: bool) -> int:
        while running:
            _stop_server(*running.pop())
        running.append(_start_persistent(actions_site, fake_github, session_store, require_auth_reads=reads))
        return running[-1][0].server_address[1]

    jar: dict[str, str] = {}  # path -> factory_session value

    def ask(method: str, path: str, csrf: str = "", flows: list[str] | None = None, payload: dict | None = None):
        sent = [jar[where] for where in ("/api", "/") if where in jar]  # a browser sends the longer path first
        status, body, cookies = _ask(port, method, path, sent, csrf, flows, payload)
        for value in cookies:
            if value.startswith("factory_session="):
                where = "/api" if "Path=/api;" in value else "/"
                jar.pop(where, None)
                if "Max-Age=0" not in value:
                    jar[where] = value.split(";")[0].partition("=")[2]
        return status, body, cookies

    def sign_in() -> dict:
        fake_github.grant = MAX_TOKEN
        flow = ask("POST", "/api/signin")[2][0].split(";")[0].partition("=")[2]
        return ask("POST", "/api/signin/poll", flows=[flow])[1]

    try:
        port = start(True)
        csrf = sign_in()["csrf"]
        assert set(jar) == {"/"}
        with monkeypatch.context() as patched:
            patched.delitem(IDENTITIES, MAX_TOKEN)
            assert ask("POST", "/api/comment", csrf, payload=COMMENT)[:2] == REFUSED
            asked = len(_github_calls(fake_github))
            port = start(False)
            jar["/api"] = "old.AAAA"  # what an older server left on the other path
            assert ask("GET", "/api/session")[1]["signed_in"] is True
            assert ask("POST", "/api/comment", csrf, payload=COMMENT)[:2] == REFUSED
            assert len(_github_calls(fake_github)) == asked, "a dropped token stays dropped over a restart"

        before = dict(jar)
        answer = sign_in()
        assert answer["state"] == "signed-in" and set(jar) == {"/api"}
        assert not _signed_in(port, list(before.values()))
        assert len(list(session_store.iterdir())) == 1
        assert ask("POST", "/api/comment", answer["csrf"], payload=COMMENT)[0] == 201
        after = dict(jar)

        assert ask("POST", "/api/signout", answer["csrf"])[0] == 200
        assert jar == {} and list(session_store.iterdir()) == []
        port = start(False)
        assert not _signed_in(port, [*before.values(), *after.values()])
    finally:
        while running:
            _stop_server(*running.pop())
