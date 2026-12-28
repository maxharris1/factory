"""An open live-run stream ends with its session, and only with it."""
import time
from pathlib import Path

import pytest

from tests.test_dashboard_http import (  # noqa: F401
    MAX_TOKEN, Client, _append, _jsonl, _open_stream, _record, _sse, actions_site, advance_clock, fake_github,
    job_stream, live_stream, replay_root, serve_actions, server_module, session_store, site,
)


def _other(client: Client, github) -> Client:
    other = Client(client.port)
    assert other.sign_in(github, MAX_TOKEN) == "signed-in"
    return other


def _sign_out(client: Client, other: Client, github) -> None:
    assert client.post("/api/signout", {}) == (200, {})


def _sign_out_all_elsewhere(client: Client, other: Client, github) -> None:
    assert other.post("/api/signout", {"all": True}) == (200, {})


def _sign_in_again(client: Client, other: Client, github) -> None:
    assert client.sign_in(github, MAX_TOKEN) == "signed-in"


@pytest.mark.parametrize("persistent", [True, False])
@pytest.mark.parametrize("end", [_sign_out, _sign_out_all_elsewhere, _sign_in_again])
def test_a_stream_ends_when_its_session_does(
    live_stream, fake_github, session_store: Path, end, persistent: bool
) -> None:
    client = live_stream.start(session_store=session_store if persistent else None)
    other = _other(client, fake_github)
    with _open_stream(client) as stream:
        assert stream.ids(5) == [1, 2, 3, 4, 5]
        end(client, other, fake_github)
        time.sleep(0.2)  # ten times the poll interval
        _append(live_stream.dir / "stream.jsonl", _jsonl(_record(6)))
        assert stream.frame() is None


def test_a_stream_outlives_another_sign_out_the_memory_cap_and_a_renewal(
    live_stream, fake_github, session_store: Path, advance_clock
) -> None:
    client = live_stream.start(session_store=session_store)
    other, actions = _other(client, fake_github), client.server.actions
    live = live_stream.dir / "stream.jsonl"
    with _open_stream(client) as stream:
        assert stream.ids(5) == [1, 2, 3, 4, 5]
        with actions.lock:  # as the cap does: its file stays
            del actions.sessions[client.cookies["factory_session"].partition(".")[0]]
        assert other.post("/api/signout", {}) == (200, {})
        time.sleep(0.2)
        _append(live, _jsonl(_record(6)))
        assert stream.frame() == _sse(_record(6))

        advance_clock(2 * 86400)
        before = actions.sessions[client.cookies["factory_session"].partition(".")[0]].wall_expires_at
        assert client.session()["signed_in"] is True
        assert actions.sessions[client.cookies["factory_session"].partition(".")[0]].wall_expires_at > before
        _other(client, fake_github)
        time.sleep(0.2)
        _append(live, _jsonl(_record(7)))
        assert stream.frame() == _sse(_record(7))


def test_a_stream_neither_reads_nor_renews_its_session_on_every_check(
    live_stream, fake_github, session_store: Path, advance_clock, monkeypatch
) -> None:
    client = live_stream.start(session_store=session_store)
    other, calls = _other(client, fake_github), []
    with _open_stream(client) as stream:
        assert stream.ids(5) == [1, 2, 3, 4, 5]
        advance_clock(2 * 86400)  # renewal is due
        for name in ("load", "save"):
            real = getattr(server_module.SessionStore, name)
            monkeypatch.setattr(server_module.SessionStore, name,
                                lambda *args, _name=name, _real=real, **kw: calls.append(_name) or _real(*args, **kw))
        client.server.actions.sessions.clear()
        time.sleep(0.3)
        assert calls == []
        client.server.actions.sign_out(other.cookies["factory_session"].partition(".")[0])
        time.sleep(0.3)
        assert calls == ["load"]
        _append(live_stream.dir / "stream.jsonl", _jsonl(_record(6)))
        assert stream.frame() == _sse(_record(6))
