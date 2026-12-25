"""A stale cookie beside the live one must neither hide it nor survive a sign-out."""
import base64
import http.client
import json
import threading
from pathlib import Path

import pytest

from tests.test_dashboard_http import (  # noqa: F401
    IDENTITIES, MAX_TOKEN, OAUTH_VIA_APP_TOKEN, REPO, Client, _start_persistent, _stop_server, actions_site,
    advance_clock, fake_github, server_module, session_store, site,
)


COMMENT = {"repo": REPO, "kind": "issue", "number": 12, "body": "Please rebase."}
REFUSED = (502, {"error": "github", "github_status": 401})


def _ask(port: int, method: str, path: str, sessions: list[str], csrf: str = "", flows: list[str] | None = None,
         payload: dict | None = None):
    pairs = [f"factory_session={value}" for value in sessions] + [f"factory_flow={value}" for value in flows or []]
    headers = {"Cookie": "; ".join(pairs), "Content-Type": "application/json",
               "Origin": f"http://127.0.0.1:{port}", "X-Factory-CSRF": csrf}
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        connection.request(method, path, body=json.dumps(payload or {}) if method == "POST" else None, headers=headers)
        reply = connection.getresponse()
        body = json.loads(reply.read())
        return reply.status, body, [value for key, value in reply.getheaders() if key.lower() == "set-cookie"]
    finally:
        connection.close()


def _signed_in(port: int, sessions: list[str]) -> bool:
    return _ask(port, "GET", "/api/session", sessions)[1]["signed_in"]


def _sign_in(port: int, github) -> str:
    client = Client(port)
    assert client.sign_in(github, MAX_TOKEN) == "signed-in"
    return client.cookies["factory_session"]


def _cleared_paths(cookies: list[str]) -> set[str]:
    return {path for path in ("/", "/api") for value in cookies
            if value.startswith("factory_session=;") and f"Path={path};" in value and "Max-Age=0" in value}


@pytest.fixture
def port(actions_site: Path, fake_github, session_store: Path):
    server, thread = _start_persistent(actions_site, fake_github, session_store)
    yield server.server_address[1]
    _stop_server(server, thread)


STALE = {
    "memory-mode": lambda n: f"old{n}",
    "broken-key": lambda n: f"old{n}.AAAA",
    "unknown-session": lambda n: f"old{n}." + base64.urlsafe_b64encode(bytes([n]) * 32).decode().rstrip("="),
}


@pytest.mark.parametrize("count", [1, 23])
@pytest.mark.parametrize("shape", STALE)
def test_stale_cookies_in_front_do_not_hide_the_live_session(
    actions_site: Path, fake_github, session_store: Path, shape: str, count: int
) -> None:
    server, thread = _start_persistent(actions_site, fake_github, session_store)
    try:
        live = _sign_in(server.server_address[1], fake_github)
        sent = [STALE[shape](n) for n in range(count)] + [live]
        assert _signed_in(server.server_address[1], sent)
    finally:
        _stop_server(server, thread)
    server, thread = _start_persistent(actions_site, fake_github, session_store)
    try:
        assert _signed_in(server.server_address[1], sent)
        assert not _signed_in(server.server_address[1], sent[:-1])
    finally:
        _stop_server(server, thread)


@pytest.mark.parametrize("before,after", [(True, False), (False, True)])
def test_signing_in_after_auth_reads_was_toggled_leaves_one_cookie(
    actions_site: Path, fake_github, session_store: Path, before: bool, after: bool
) -> None:
    paths = {True: "/", False: "/api"}
    jar: dict[str, str] = {}  # path -> value, as the browser keeps them; both paths are sent to /api

    def keep(cookies: list[str]) -> None:
        for value in cookies:
            if value.startswith("factory_session="):
                path = "/api" if "Path=/api;" in value else "/"
                jar.pop(path, None)
                if "Max-Age=0" not in value:
                    jar[path] = value.split(";")[0].partition("=")[2]

    server, thread = _start_persistent(actions_site, fake_github, session_store, require_auth_reads=before)
    try:
        keep(_grant(server.server_address[1], fake_github, [])[2])
    finally:
        _stop_server(server, thread)
    assert set(jar) == {paths[before]}
    old = jar[paths[before]]
    server, thread = _start_persistent(actions_site, fake_github, session_store, require_auth_reads=after)
    try:
        port = server.server_address[1]
        assert _signed_in(port, [old])
        keep(_grant(port, fake_github, [old])[2])
        assert set(jar) == {paths[after]}
        assert _signed_in(port, [jar[paths[after]]]) and not _signed_in(port, [old])
    finally:
        _stop_server(server, thread)


def test_sign_out_ends_every_session_this_browser_sends_and_no_other(port: int, fake_github) -> None:
    mine, other = [_sign_in(port, fake_github) for _ in range(2)], _sign_in(port, fake_github)
    csrf = _ask(port, "GET", "/api/session", mine)[1]["csrf"]
    status, _, cookies = _ask(port, "POST", "/api/signout", mine, csrf)
    assert status == 200 and _cleared_paths(cookies) == {"/", "/api"}
    assert [_signed_in(port, [value]) for value in (*mine, other)] == [False, False, True]


def test_signing_in_replaces_the_live_session_behind_stale_cookies(port: int, fake_github) -> None:
    old = _sign_in(port, fake_github)
    fake_github.grant = MAX_TOKEN
    flow = _ask(port, "POST", "/api/signin", [])[2][0].split(";")[0].partition("=")[2]
    status, body, cookies = _ask(port, "POST", "/api/signin/poll", ["stale.AAAA", old], flows=["stale", flow])
    assert (status, body["state"]) == (200, "signed-in")
    (new,) = [value for value in cookies if value.startswith("factory_session=") and "Max-Age=0" not in value]
    assert _signed_in(port, [new.split(";")[0].partition("=")[2]])
    assert not _signed_in(port, [old])


def _grant(port: int, github, sessions: list[str]) -> tuple[int, dict, list[str]]:
    """Sign in as a browser that already sends these session cookies."""
    github.grant = MAX_TOKEN
    flow = _ask(port, "POST", "/api/signin", sessions)[2][0].split(";")[0].partition("=")[2]
    return _ask(port, "POST", "/api/signin/poll", sessions, flows=[flow])


def _set_session(cookies: list[str]) -> list[str]:
    return [value.split(";")[0].partition("=")[2] for value in cookies
            if value.startswith("factory_session=") and "Max-Age=0" not in value]


@pytest.mark.parametrize("reads", [False, True])
def test_a_wrong_author_ends_the_session_and_clears_the_cookie_on_both_paths(
    actions_site: Path, fake_github, session_store: Path, reads: bool
) -> None:
    server, thread = _start_persistent(actions_site, fake_github, session_store, require_auth_reads=reads)
    try:
        client = Client(server.server_address[1])
        assert client.sign_in(fake_github, OAUTH_VIA_APP_TOKEN) == "signed-in"
        live = client.cookies["factory_session"]
        status, body, cookies = _ask(client.port, "POST", "/api/comment", [live], client.csrf, payload=COMMENT)
        assert (status, body) == (502, {"error": "wrong-author"})
        assert _cleared_paths(cookies) == {"/", "/api"} and _set_session(cookies) == []
        assert not _signed_in(client.port, [live]) and not list(session_store.iterdir())
    finally:
        _stop_server(server, thread)


def test_signing_in_ends_every_session_the_browser_sent_in_memory_and_on_disk(
    actions_site: Path, fake_github, session_store: Path
) -> None:
    server, thread = _start_persistent(actions_site, fake_github, session_store)
    port = server.server_address[1]
    mine, other = [_sign_in(port, fake_github) for _ in range(3)], _sign_in(port, fake_github)
    try:
        status, body, cookies = _grant(port, fake_github, ["stale.AAAA", *mine])
        assert (status, body["state"]) == (200, "signed-in")
        (new,) = _set_session(cookies)
        assert _cleared_paths(cookies) == {"/"}, "never the path of the new cookie"
        assert [_signed_in(port, [value]) for value in (*mine, other, new)] == [False] * 3 + [True] * 2
    finally:
        _stop_server(server, thread)
    assert len(list(session_store.iterdir())) == 2
    server, thread = _start_persistent(actions_site, fake_github, session_store)
    try:
        port = server.server_address[1]
        assert [_signed_in(port, [value]) for value in (*mine, other, new)] == [False] * 3 + [True] * 2
    finally:
        _stop_server(server, thread)


def test_a_sign_in_that_cannot_end_an_old_session_fails_and_leaves_that_session_as_it_was(
    port: int, fake_github, session_store: Path, monkeypatch
) -> None:
    stuck, old = _sign_in(port, fake_github), _sign_in(port, fake_github)
    kept = server_module._session_slot(stuck.partition(".")[0]) + ".json"
    real_unlink = server_module.os.unlink

    def unlink(path, *args, **kwargs):
        if path == kept:
            raise OSError(30, "Read-only file system")
        return real_unlink(path, *args, **kwargs)

    monkeypatch.setattr(server_module.os, "unlink", unlink)
    status, body, cookies = _grant(port, fake_github, [stuck, old])
    assert (status, body) == (500, {"error": "session-store"})
    assert cookies == []
    assert [item.name for item in session_store.iterdir()] == [kept], "the new session is not left behind"
    assert [_signed_in(port, [value]) for value in (stuck, old)] == [True, False]


def _drop_token(port: int, github, monkeypatch, live: str) -> None:
    """GitHub refuses the token of this one session from now on."""
    csrf = _ask(port, "GET", "/api/session", [live])[1]["csrf"]
    with monkeypatch.context() as patched:
        patched.delitem(IDENTITIES, MAX_TOKEN)
        assert _ask(port, "POST", "/api/comment", [live], csrf, payload=COMMENT)[:2] == REFUSED


@pytest.mark.parametrize("dropped_first", [True, False])
def test_a_session_with_a_live_github_token_is_used_before_one_without(
    port: int, fake_github, monkeypatch, dropped_first: bool
) -> None:
    dropped, live = _sign_in(port, fake_github), _sign_in(port, fake_github)
    _drop_token(port, fake_github, monkeypatch, dropped)
    sent = [dropped, live] if dropped_first else [live, dropped]
    csrf = _ask(port, "GET", "/api/session", sent)[1]["csrf"]
    assert csrf == _ask(port, "GET", "/api/session", [live])[1]["csrf"]
    assert _ask(port, "POST", "/api/comment", sent, csrf, payload=COMMENT)[0] == 201
    assert _signed_in(port, [dropped, "stale.AAAA"]), "one without a token still reads"


def test_a_page_keeps_the_session_it_was_drawn_for_when_another_has_the_live_token(
    port: int, fake_github, monkeypatch
) -> None:
    dropped, live = _sign_in(port, fake_github), _sign_in(port, fake_github)
    csrf = _ask(port, "GET", "/api/session", [dropped])[1]["csrf"]
    _drop_token(port, fake_github, monkeypatch, dropped)
    assert _ask(port, "POST", "/api/comment", [dropped, live], csrf, payload=COMMENT)[:2] == REFUSED
    assert _ask(port, "POST", "/api/comment", [dropped, live], "wrong", payload=COMMENT)[:2] == (403, {"error": "csrf"})


def test_only_the_first_24_cookies_of_a_name_are_read(port: int, fake_github) -> None:
    live = _sign_in(port, fake_github)
    stale = [STALE["unknown-session"](n) for n in range(24)]
    assert _signed_in(port, [*stale[:23], live])
    assert not _signed_in(port, [*stale, live])


@pytest.mark.parametrize("path", ["/api/signout", "/api/signin/poll"])
def test_looking_up_a_session_to_end_or_replace_it_neither_renews_nor_writes_it(
    port: int, fake_github, session_store: Path, advance_clock, monkeypatch, path: str
) -> None:
    mine = [_sign_in(port, fake_github) for _ in range(2)]
    csrf = _ask(port, "GET", "/api/session", mine)[1]["csrf"]
    before = {item.name: item.read_bytes() for item in session_store.iterdir()}
    advance_clock(2 * 86400)  # renewal is due
    fake_github.grant = None  # so the poll answers pending
    flow = _ask(port, "POST", "/api/signin", [])[2][0].split(";")[0].partition("=")[2]
    saved = []
    real_save = server_module.SessionStore.save
    monkeypatch.setattr(server_module.SessionStore, "save",
                        lambda *args, **kwargs: saved.append(args[1]) or real_save(*args, **kwargs))
    status, body, cookies = _ask(port, "POST", path, mine, csrf, flows=[flow])
    assert status == 200 and saved == [] and _set_session(cookies) == []
    after = {item.name: item.read_bytes() for item in session_store.iterdir()}
    assert after == ({} if path == "/api/signout" else before)


def test_a_renewal_during_a_new_sign_in_does_not_bring_the_replaced_session_back(
    port: int, fake_github, session_store: Path, advance_clock, monkeypatch
) -> None:
    old = _sign_in(port, fake_github)
    advance_clock(2 * 86400)  # renewal is due
    real_save, late = server_module.SessionStore.save, []

    def save(*args, **kwargs):
        evicted = real_save(*args, **kwargs)
        if kwargs.get("replaces") and not late:  # its file is gone: another tab asks now
            late.append(threading.Thread(target=_signed_in, args=(port, [old])))
            late[0].start()
            late[0].join(1)
        return evicted

    monkeypatch.setattr(server_module.SessionStore, "save", save)
    assert _grant(port, fake_github, [old])[1]["state"] == "signed-in"
    late[0].join(5)
    assert not _signed_in(port, [old])
    assert len(list(session_store.iterdir())) == 1
