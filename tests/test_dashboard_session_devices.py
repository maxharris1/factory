"""A session belongs to its cookie, not to an address, and "Sign out all devices" ends every one."""
import errno
import json
import os
import threading
from pathlib import Path

import pytest

from tests.dashboard_test_support import needs_node, settings_run
from tests.test_dashboard_http import (  # noqa: F401
    HAS_TCP_TABLE, LISTED, MAX_TOKEN, OTHER_LISTED, OWN, Client, _start_persistent, _stop_server, _via, actions_site,
    advance_clock, fake_github, serve_actions, server_module, session_store, site, tailnet_proxy,
)
from tests.test_dashboard_machine import SIGNED_IN, _machine_harness, _rich_snapshot, base  # noqa: F401

# Written by the server before sessions stopped naming an address: SessionStore.save(client_ip=...).
OLD_ID, OLD_KEY = "main-session", b"\x42" * 32
OLD_FILES = {
    LISTED: {
        "client_ip": "100.64.0.7", "created_ns": 1766500000000000000,
        "ct": "Vo5XZz4KYv2fTQOU-_ire2OeyZwUsz-Liu8GKG-eFa-X4HYdyc2OyCOfNIGNIdbawjQJFLb755Besj86lJZmVcTDDN7dBwmW",
        "expires_at": 4102444800, "login": "maxharris1", "salt": "QwpneVNiSrkBKZJK_07Ltw",
        "tag": "LOnikmqI0K3FS6gTmrqBk0oSV7sOCcwJGFXsv4ws2lg", "v": 1,
    },
    OWN: {
        "client_ip": "100.101.102.103", "created_ns": 1766500000000000000,
        "ct": "NSnyhA8A8BFtQHIPTQHhUibm6os5HR6zUgEZ5AeAEbHJ8TMhOtjXALc4ioFTaWMvRUqof7HCuxXS1WvMTyHthDZWN5pDPBmd",
        "expires_at": 4102444800, "login": "maxharris1", "salt": "NiC2cxo-n0XGT7yBkQ8YvA",
        "tag": "Gfi96RquNFZlsaJoEBkm9syAvad2QM0ET7aVwruBXPw", "v": 1,
    },
}


def _signed_in(client: Client, address: str | None = None) -> bool:
    status, data = client.raw("GET", "/api/session", headers=_via(address) if address else None)
    assert status == 200
    return json.loads(data)["signed_in"]


@pytest.mark.skipif(not HAS_TCP_TABLE, reason="needs /proc/net/tcp")
@pytest.mark.parametrize("written_from", OLD_FILES)
def test_a_session_file_that_names_an_address_opens_from_any_listed_one(
    tailnet_proxy, session_store: Path, written_from: str
) -> None:
    stored = session_store / f"{server_module._session_slot(OLD_ID)}.json"
    stored.write_text(json.dumps(OLD_FILES[written_from]), encoding="utf-8")
    device = tailnet_proxy()
    device.cookies["factory_session"] = f"{OLD_ID}.{server_module._b64e(OLD_KEY)}"
    assert device.raw("GET", "/", headers=_via("100.64.0.9"))[0] == 401
    assert _signed_in(device, OTHER_LISTED) and _signed_in(device, LISTED)


def test_a_new_session_file_names_no_address_and_keeps_the_key_older_servers_need(
    serve_actions, fake_github, session_store: Path, advance_clock
) -> None:
    client = serve_actions(session_store=session_store)
    assert client.sign_in(fake_github, MAX_TOKEN) == "signed-in"
    (stored,) = session_store.iterdir()
    first = json.loads(stored.read_text(encoding="utf-8"))
    advance_clock(2 * 86400)
    assert _signed_in(client)
    renewed = json.loads(stored.read_text(encoding="utf-8"))
    assert renewed["expires_at"] > first["expires_at"]
    for envelope in (first, renewed):
        assert envelope.keys() == OLD_FILES[LISTED].keys()
        assert (envelope["v"], envelope["client_ip"]) == (1, "")


def test_a_session_ends_after_90_unused_days_and_not_before(
    serve_actions, fake_github, session_store: Path, advance_clock
) -> None:
    client = serve_actions(session_store=session_store)
    assert client.sign_in(fake_github, MAX_TOKEN) == "signed-in"
    for _ in range(2):
        advance_clock(89 * 86400)
        assert _signed_in(client)
    advance_clock(90 * 86400 + 1)
    assert not _signed_in(client)


def test_sign_out_all_ends_sessions_that_exist_only_on_disk(
    actions_site: Path, fake_github, session_store: Path
) -> None:
    phone, laptop = Client(0), Client(0)
    server, thread = _start_persistent(actions_site, fake_github, session_store)
    try:
        for client in (phone, laptop):
            client.port = server.server_address[1]
            assert client.sign_in(fake_github, MAX_TOKEN) == "signed-in"
    finally:
        _stop_server(server, thread)
    for expected in (True, False):
        server, thread = _start_persistent(actions_site, fake_github, session_store)
        try:
            laptop.port = phone.port = server.server_address[1]
            if expected:
                assert server.actions.sessions == {}
                assert laptop.post("/api/signout", {"all": True}) == (200, {})
                assert list(session_store.iterdir()) == []
            assert not _signed_in(phone)
        finally:
            _stop_server(server, thread)


@pytest.mark.parametrize("persistent", [True, False])
@pytest.mark.parametrize("pause_at", ["poll_token", "user"])
def test_a_sign_in_under_way_does_not_outlive_sign_out_all(
    serve_actions, fake_github, session_store: Path, monkeypatch, pause_at: str, persistent: bool
) -> None:
    laptop = serve_actions(session_store=session_store if persistent else None)
    assert laptop.sign_in(fake_github, MAX_TOKEN) == "signed-in"
    phone, github = Client(laptop.port), laptop.server.actions.github
    assert phone.post("/api/signin")[0] == 200
    fake_github.grant = MAX_TOKEN
    paused, release, real, answers = threading.Event(), threading.Event(), getattr(github, pause_at), []

    def held(*args):
        reply = real(*args)
        paused.set()
        assert release.wait(5)
        return reply

    monkeypatch.setattr(github, pause_at, held)
    polling = threading.Thread(target=lambda: answers.append(phone.post("/api/signin/poll")))
    polling.start()
    try:
        assert paused.wait(5)
        assert laptop.post("/api/signout", {"all": True}) == (200, {})
    finally:
        release.set()
        polling.join(5)
    assert answers == [(200, {"state": "expired"})]
    assert "factory_session" not in phone.cookies
    assert laptop.server.actions.sessions == {} and list(session_store.iterdir()) == []


def test_a_sign_in_that_waits_for_its_code_does_not_outlive_sign_out_all(
    serve_actions, fake_github, monkeypatch
) -> None:
    laptop = serve_actions()
    assert laptop.sign_in(fake_github, MAX_TOKEN) == "signed-in"
    phone, github = Client(laptop.port), laptop.server.actions.github
    paused, release, real, answers = threading.Event(), threading.Event(), github.device_code, []

    def held():
        grant = real()
        paused.set()
        assert release.wait(5)
        return grant

    with monkeypatch.context() as patch:
        patch.setattr(github, "device_code", held)
        starting = threading.Thread(target=lambda: answers.append(phone.post("/api/signin")))
        starting.start()
        try:
            assert paused.wait(5)
            assert laptop.post("/api/signout", {"all": True}) == (200, {})
        finally:
            release.set()
            starting.join(5)
    assert answers == [(409, {"error": "signed-out"})]
    assert "factory_flow" not in phone.cookies and laptop.server.actions.flows == {}
    assert phone.sign_in(fake_github, MAX_TOKEN) == "signed-in"


def test_sign_out_all_cancels_a_code_that_was_not_entered_yet(serve_actions, fake_github) -> None:
    laptop = serve_actions()
    assert laptop.sign_in(fake_github, MAX_TOKEN) == "signed-in"
    phone = Client(laptop.port)
    assert phone.post("/api/signin")[0] == 200
    assert laptop.post("/api/signout", {"all": True}) == (200, {})
    fake_github.grant = MAX_TOKEN
    assert phone.post("/api/signin/poll") == (401, {"error": "no-flow"})


def test_a_refused_sign_out_all_can_be_tried_again(
    serve_actions, fake_github, session_store: Path, monkeypatch
) -> None:
    laptop = serve_actions(session_store=session_store)
    phone = Client(laptop.port)
    for client in (laptop, phone):
        assert client.sign_in(fake_github, MAX_TOKEN) == "signed-in"
    mine = server_module._session_slot(laptop.cookies["factory_session"].partition(".")[0])
    real = os.unlink

    def unlink(path, *args, **kwargs):
        if os.fsdecode(path) == f"{mine}.json":
            raise OSError(errno.EROFS, "Read-only file system")
        return real(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(server_module.os, "unlink", unlink)
        assert laptop.post("/api/signout", {"all": True}) == (500, {"error": "session-store"})
        assert not _signed_in(phone), "one file that stays must not keep the other devices signed in"
    assert _signed_in(laptop)
    assert laptop.post("/api/signout", {"all": True}) == (200, {})
    assert not _signed_in(laptop) and not _signed_in(phone)


def test_a_sign_out_all_that_can_remove_no_file_still_cancels_a_sign_in_under_way(
    serve_actions, fake_github, session_store: Path, monkeypatch
) -> None:
    laptop = serve_actions(session_store=session_store)
    assert laptop.sign_in(fake_github, MAX_TOKEN) == "signed-in"
    phone = Client(laptop.port)
    assert phone.post("/api/signin")[0] == 200

    def unlink(*args, **kwargs):
        raise OSError(errno.EROFS, "Read-only file system")

    with monkeypatch.context() as patch:
        patch.setattr(server_module.os, "unlink", unlink)
        assert laptop.post("/api/signout", {"all": True}) == (500, {"error": "session-store"})
    fake_github.grant = MAX_TOKEN
    assert phone.post("/api/signin/poll") == (401, {"error": "no-flow"})


# The page. Every page draws the same row (common_github.js); the Machine page stands for them.
ALL, CONFIRM, SIGN_IN = "Sign out all devices", "Confirm sign-out", "Sign in with GitHub"
QUESTION = "Sign out of this dashboard on every phone and computer, this one too?"


def _page(tmp_path: Path, base: dict, replies: list, clicks: list) -> list[dict]:
    """Per click: the auth row's text, the sign-out bodies sent so far, and the focused button."""
    harness = _machine_harness(SIGNED_IN)
    stub = "if (url === '/api/signout') return Promise.resolve({ok: true, status: 200, json: () => Promise.resolve({})});"
    assert stub in harness
    harness = harness.replace(stub, (
        "if (url === '/api/signout') { (global.sent = global.sent || []).push(JSON.parse(opts.body));\n"
        f"    const r = {json.dumps(replies)}[global.sent.length - 1];\n"
        "    if (r === 'network') return Promise.reject(new Error('network'));\n"
        "    return Promise.resolve({ok: r[0] < 300, status: r[0], json: () => Promise.resolve(r[1])}); }"))
    marker = "    } else if (kind === 'sign_out') {"
    assert marker in harness
    row = "find(ids['mc-devices'], n => n.className === 'mc-m-auth')"
    harness = harness.replace(marker, (
        "    } else if (kind === 'auth') {\n"
        "      if (arg) {\n"
        f"        const node = find({row}, n => n.tagName === 'button' && n.textContent === arg);\n"
        "        if (!node) throw new Error('no button: ' + arg);\n"
        "        fire(node, 'click');\n"
        "        await new Promise(resolve => realSetTimeout(resolve, 30));\n"
        "      }\n"
        f"      steps.push({{row: {row}.children.map(n => n.textContent), sent: [...(global.sent || [])],\n"
        "        focus: document.activeElement ? document.activeElement.textContent : null});\n") + marker)
    actions = [click if isinstance(click, list) else ["auth", click] for click in clicks]
    return settings_run(tmp_path, _rich_snapshot(base), harness, actions, None)["steps"]


@needs_node
def test_sign_out_all_asks_first_and_can_be_cancelled(tmp_path: Path, base: dict) -> None:
    closed, asked, cancelled, _, done = _page(tmp_path, base, [[200, {}]], [None, ALL, "Cancel", ALL, CONFIRM])
    assert closed["row"] == cancelled["row"] == ["signed in as maxharris1", "Sign out", ALL]
    assert asked["row"] == ["signed in as maxharris1", QUESTION, CONFIRM, "Cancel"]
    assert (asked["focus"], cancelled["focus"]) == ("Cancel", ALL)
    assert closed["sent"] == asked["sent"] == cancelled["sent"] == []
    assert (done["row"], done["sent"]) == ([SIGN_IN], [{"all": True}])


@needs_node
def test_the_question_stays_open_when_a_poll_redraws_the_page(tmp_path: Path, base: dict) -> None:
    *_, polled = _page(tmp_path, base, [], [ALL, ["poll", _rich_snapshot(base)], None])
    assert QUESTION in polled["row"]


@needs_node
@pytest.mark.parametrize("reply, said", [
    ([500, {"error": "session-store"}], "sign-out failed: the dashboard could not remove every session"),
    ([403, {"error": "csrf"}], "sign-out failed: reload the page and try again"),
    ([404, {"error": "not-found"}], "sign-out failed: not-found"),
    ("network", "sign-out failed: no answer from the dashboard"),
])
@pytest.mark.parametrize("clicks, body", [((ALL, CONFIRM), {"all": True}), (("Sign out",), {})], ids=["all", "one"])
def test_a_refused_sign_out_is_shown_and_the_page_stays_signed_in(
    tmp_path: Path, base: dict, reply, said: str, clicks: tuple, body: dict
) -> None:
    *_, refused, _ = steps = _page(tmp_path, base, [reply, [200, {}]], [*clicks, clicks[0]])
    assert refused["row"] == ["signed in as maxharris1", "Sign out", ALL, said]
    assert refused["sent"] == [body]
    assert said not in steps[-1]["row"]


@needs_node
def test_a_session_that_had_already_ended_does_not_claim_the_other_devices(tmp_path: Path, base: dict) -> None:
    ended = [401, {"error": "no-session"}]
    *_, every = _page(tmp_path / "all", base, [ended], [ALL, CONFIRM])
    assert every["row"] == [SIGN_IN, "other devices were not signed out: this session had already ended"]
    (one,) = _page(tmp_path / "one", base, [ended], ["Sign out"])
    assert one["row"] == [SIGN_IN]
