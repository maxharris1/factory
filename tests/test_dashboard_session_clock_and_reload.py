import threading
import time
from pathlib import Path

from tests.test_dashboard_http import (  # noqa: F401
    MAX_TOKEN, Client, _start_persistent, _stop_server, actions_site, fake_github, serve_actions, server_module,
    session_store, site,
)


def test_a_wrong_clock_at_boot_does_not_end_the_session(
    actions_site: Path, fake_github, session_store: Path, monkeypatch
) -> None:
    server, thread = _start_persistent(actions_site, fake_github, session_store)
    client = Client(server.server_address[1])
    assert client.sign_in(fake_github, MAX_TOKEN) == "signed-in"
    _stop_server(server, thread)
    real, states = time.time, []
    for ahead in (400 * 86400, 0):
        monkeypatch.setattr(server_module.time, "time", lambda: real() + ahead)
        server, thread = _start_persistent(actions_site, fake_github, session_store)
        client.port = server.server_address[1]
        try:
            states.append(client.session()["signed_in"])
        finally:
            _stop_server(server, thread)
    assert states == [False, True]


def test_a_github_code_sign_in_holds_back_a_reload_until_it_ends(serve_actions, fake_github, monkeypatch) -> None:
    client = serve_actions()
    checkout = object.__new__(server_module.DirectCheckout)
    checkout.reload_sha, checkout.valid_update = None, lambda: "b" * 40
    monkeypatch.setattr(server_module, "CHECKOUT_POLL_SECONDS", 0.01)
    stop, reloaded = threading.Event(), threading.Event()

    assert client.post("/api/signin")[0] == 200
    watcher = threading.Thread(
        target=checkout.watch, args=(stop, reloaded.set), kwargs={"busy": client.server.has_active_signins})
    watcher.start()
    try:
        assert not reloaded.wait(0.3)
        fake_github.grant = MAX_TOKEN
        assert client.post("/api/signin/poll")[1]["state"] == "signed-in"
        assert reloaded.wait(5)
    finally:
        stop.set()
        watcher.join(5)


def test_an_expired_github_code_no_longer_holds_back_a_reload(serve_actions, fake_github) -> None:
    fake_github.expires_in = 0
    client = serve_actions()
    assert client.post("/api/signin")[0] == 200
    assert not client.server.has_active_signins()
