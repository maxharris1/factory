"""An open live-run stream ends with its session, and only with it."""
import contextlib
import json
import time
from pathlib import Path

import pytest

from tests.test_cloud_telemetry import _install_session_clock, _new_host, s3  # noqa: F401
from tests.test_dashboard_http import (  # noqa: F401
    END, MAX_TOKEN, Client, _append, _direct_env, _frames, _get_stream, _jsonl, _open_stream, _record, _sse,
    actions_site, advance_clock, fake_github, job_stream, live_stream, replay_root, serve_actions, server_module,
    session_store, site,
)
from tests.test_dashboard_telemetry import ParityRun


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


@pytest.mark.parametrize("harness", ["claude", "cursor"])
def test_cloud_uploads_stream_the_events_of_a_local_run(
    tmp_path: Path, monkeypatch, s3, actions_site, serve_actions, fake_github, harness: str,  # noqa: F811
) -> None:
    from tests.test_dashboard_direct import state

    where = state(tmp_path)
    monkeypatch.setenv("ORCH_STATE_DIR", str(where.root))
    monkeypatch.setattr(server_module, "REPLAY_POLL_SECONDS", 0.02)
    clock = _install_session_clock(monkeypatch)
    run = ParityRun(harness, tmp_path, s3)
    with contextlib.ExitStack() as stack:
        host = _new_host(stack, where.root, run.bot)
        assert host.db == where.db
        client = serve_actions(direct=server_module.load_config(
            _direct_env(actions_site, where.db, DASHBOARD_REPLAY_ROOT=str(host.root)), process_user="x")[3])
        assert client.sign_in(fake_github, MAX_TOKEN) == "signed-in"
        run.start(host, "local", host)

        def written() -> int:
            return len((host.root / run.bot / "local" / "stream.jsonl").read_text().splitlines())

        run.feed(0)
        early = written()
        first = {}
        for job in ("local", "job"):
            with _open_stream(client, job) as stream:
                first[job] = [stream.frame() for _ in range(early)]
        assert first["job"] == first["local"]

        clock.advance(5)
        run.feed(1)
        late = written() - early
        assert early > 0 and late > 0
        last = {"Last-Event-ID": first["job"][-1]["id"]}
        with _open_stream(client, "local", **last) as local, _open_stream(client, "job", **last) as cloud:
            rest = [local.frame() for _ in range(late)]
            assert [cloud.frame() for _ in range(late)] == rest
            run.finish(0, "finished")
            for stream in (local, cloud):
                assert (stream.frame(), stream.frame()) == (END, None)

        whole = [*first["job"], *rest]
        assert [int(frame["id"]) for frame in whole] == list(range(1, early + late + 1))
        assert {"thinking", "assistant", "tool_start", "tool_end", "plan", "subagent"} == {
            json.loads(frame["data"])["kind"] for frame in whole}
        for headers, frames in (({}, whole), (last, rest), ({"Last-Event-ID": whole[-1]["id"]}, [])):
            replies = [_get_stream(client, job, **headers) for job in ("local", "job")]
            assert [status for status, _, _ in replies] == [200, 200]
            assert replies[0][2] == replies[1][2]
            assert _frames(replies[1][2]) == [*frames, END]
