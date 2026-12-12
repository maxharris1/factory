import contextlib
import json
import sqlite3
import threading
from pathlib import Path

import pytest

from lib import dashboard_direct, settings_apply
from lib.dispatch import qa as dispatch_qa
from tests.test_dashboard_http import (  # noqa: F401
    MAX_TOKEN, NOT_FOUND, QA_DETAIL_RUN, Client, _forge, _qa_detail_get, actions_site, change,
    fake_github, get, qa_detail, serve_actions, server_module, site, spool,
)

RULING = {"ruling": "wrong", "reason": "line one\nline two"}
SETTINGS_CHANGE = {"device": "box", "field": "slot_max", "expect": 6, "value": 4}


def _rule(client: Client, run_id: str = QA_DETAIL_RUN, payload: dict | None = None, **headers):
    return client.post(f"/api/qa/runs/{run_id}/ruling", RULING if payload is None else payload, **headers)


def _queued(answer: tuple) -> bool:
    status, body = answer
    return status == 202 and body.keys() == {"queued", "id"} and body["queued"] is True


def _spooled(spool: Path) -> list[Path]:
    return sorted(spool.iterdir())


def test_an_approver_ruling_answers_202_and_spools_one_qa_ruling_request(qa_detail, spool: Path) -> None:
    client = qa_detail.start(spool=spool)
    status, body = _rule(client)
    assert status == 202 and body == {"queued": True, "id": json.loads(_spooled(spool)[0].read_bytes())["id"]}

    [written] = _spooled(spool)
    assert written.suffix == ".json" and written.stem == body["id"]
    request = json.loads(written.read_bytes())
    assert {key: request[key] for key in ("target", "run_id", "actor", "ruling", "reason")} == {
        "target": "qa-ruling", "run_id": QA_DETAIL_RUN, "actor": "maxharris1",
        "ruling": "wrong", "reason": "line one\nline two",
    }
    parsed = settings_apply.parse_request(written.read_bytes(), written.stem)
    assert (parsed.run_id, parsed.actor, parsed.ruling, parsed.reason) == (
        QA_DETAIL_RUN, "maxharris1", "wrong", "line one\nline two")


def test_a_right_ruling_without_a_reason_spools_no_reason(qa_detail, spool: Path) -> None:
    client = qa_detail.start(spool=spool)
    assert _queued(_rule(client, payload={"ruling": "right"}))
    [written] = _spooled(spool)
    request = json.loads(written.read_bytes())
    assert request["ruling"] == "right" and "reason" not in request


@pytest.mark.parametrize(("payload", "error"), [
    ({}, "bad-keys"),
    ({"reason": "why"}, "bad-keys"),
    ({"ruling": "wrong", "run_id": "f" * 32}, "bad-keys"),
    ({"ruling": "maybe"}, "bad-ruling"),
    ({"ruling": None}, "bad-ruling"),
    ({"ruling": "wrong", "reason": 7}, "bad-reason"),
    ({"ruling": "wrong", "reason": "x" * 2001}, "bad-reason"),
    ({"ruling": "wrong", "reason": "\ud800"}, "bad-reason"),
])
def test_a_bad_ruling_body_is_400_and_writes_nothing(qa_detail, spool: Path, payload: dict, error: str) -> None:
    client = qa_detail.start(spool=spool)
    assert _rule(client, payload=payload) == (400, {"error": error})
    assert _spooled(spool) == []


def test_a_reason_of_2000_characters_is_accepted(qa_detail, spool: Path) -> None:
    client = qa_detail.start(spool=spool)
    assert _queued(_rule(client, payload={"ruling": "wrong", "reason": "x" * 2000}))
    [written] = _spooled(spool)
    assert json.loads(written.read_bytes())["reason"] == "x" * 2000


def test_a_ruling_needs_the_settings_gate_and_writes_nothing(qa_detail, spool: Path) -> None:
    approver = qa_detail.start(spool=spool)
    anonymous = qa_detail.start(spool=spool, sign_in=False)
    unlisted = qa_detail.start(spool=spool, sign_in=False, clients=("100.64.0.9",))
    other = qa_detail.start(spool=spool, sign_in=False)
    _forge(other, "someone-else")

    cases = [
        (approver, {"X-Factory-CSRF": None}, (403, {"error": "csrf"})),
        (approver, {"X-Factory-CSRF": "wrong"}, (403, {"error": "csrf"})),
        (anonymous, {}, (401, {"error": "no-session"})),
        (other, {}, (403, {"error": "not-approver"})),
        (unlisted, {}, (404, {"error": "not-found"})),
    ]
    for client, headers, refused in cases:
        assert _rule(client, **headers) == refused, (headers, refused)
        assert client.post("/api/settings", SETTINGS_CHANGE, **headers) == refused, (headers, refused)
        assert _spooled(spool) == []
    assert qa_detail.calls["read_qa_run_detail"] == 0


def test_a_ruling_is_404_without_a_spool_or_outside_direct_mode(qa_detail, serve_actions, fake_github,
                                                                spool: Path) -> None:
    no_spool = qa_detail.start()
    assert _rule(no_spool) == (404, json.loads(NOT_FOUND))
    assert change(no_spool) == (404, json.loads(NOT_FOUND))

    plain = serve_actions(spool=spool)
    assert plain.sign_in(fake_github, MAX_TOKEN) == "signed-in"
    assert _rule(plain) == (404, json.loads(NOT_FOUND))
    assert _spooled(spool) == []


def test_a_ruling_is_404_where_the_qa_detail_route_is_not_served(get) -> None:
    path = f"/api/qa/runs/{QA_DETAIL_RUN}"
    assert get(path)[0] == 404
    assert get(f"{path}/ruling", "POST")[::2] == (404, NOT_FOUND)


def test_an_unknown_or_unreported_run_is_refused_and_writes_nothing(qa_detail, spool: Path) -> None:
    client = qa_detail.start(spool=spool)
    assert _rule(client, "f" * 32) == (404, {"error": "not-found"})
    assert _rule(client, "G" * 32) == (400, {"error": "bad-run-id"})
    with contextlib.closing(sqlite3.connect(qa_detail.db)) as connection:
        connection.execute("UPDATE qa_runs SET state = 'running' WHERE run_id = ?", (QA_DETAIL_RUN,))
        connection.commit()
    assert _rule(client) == (409, {"error": "not-reported"})
    assert _spooled(spool) == []


def _detail(client: Client) -> dict:
    status, _, body = _qa_detail_get(client)
    assert status == 200, body
    return json.loads(body)


def test_a_ruling_drops_the_cached_detail(qa_detail, spool: Path) -> None:
    client = qa_detail.start(spool=spool)
    _detail(client)
    _detail(client)
    assert qa_detail.calls["read_qa_run_detail"] == 1

    assert _queued(_rule(client))
    read = qa_detail.calls["read_qa_run_detail"]
    _detail(client)
    assert qa_detail.calls["read_qa_run_detail"] == read + 1


def test_a_ruling_applied_after_a_refresh_shows_without_waiting_for_the_ttl(qa_detail, spool: Path) -> None:
    client = qa_detail.start(spool=spool)
    assert _queued(_rule(client))
    assert _detail(client)["ruling"] is None
    assert _detail(client)["ruling"] is None

    with contextlib.closing(sqlite3.connect(qa_detail.db, isolation_level=None)) as connection:
        assert dispatch_qa.rule_run(connection, QA_DETAIL_RUN, ruling="wrong", by="maxharris1",
                                    at=1_765_000_000.0, reason="line one\nline two") == (None, None)

    detail = _detail(client)
    assert (detail["ruling"], detail["ruled_by"]) == ("wrong", "maxharris1")
    assert detail == qa_detail.expected(qa_detail.evidence)


def test_a_read_that_began_before_a_ruling_does_not_refill_the_cache(qa_detail, spool: Path,
                                                                    monkeypatch) -> None:
    first = qa_detail.start(spool=spool)
    second = Client(first.port)
    second.cookies, second.csrf = dict(first.cookies), first.csrf
    returning, release = threading.Event(), threading.Event()
    real_read = dashboard_direct.QaRunDetails._read
    held = []

    def read(self, connection, run_id):
        detail = real_read(self, connection, run_id)
        if not held:
            held.append(run_id)
            returning.set()
            assert release.wait(10)
        return detail

    monkeypatch.setattr(dashboard_direct.QaRunDetails, "_read", read)
    older = threading.Thread(target=_detail, args=(first,))
    older.start()
    try:
        assert returning.wait(10)
        assert _queued(_rule(second))
        assert len(_spooled(spool)) == 1
    finally:
        release.set()
        older.join(10)
    assert not older.is_alive()

    read_count = qa_detail.calls["read_qa_run_detail"]
    _detail(second)
    assert qa_detail.calls["read_qa_run_detail"] == read_count + 1
