"""Tests for CDW-04: Mission Control live venue routing dials and per-ticket override."""

from __future__ import annotations

import importlib.util
import json
import re
import sqlite3
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import pytest

from lib import settings_apply, venue_routing
from lib.dashboard import collect_snapshot, render_static_assets, tickets_json
from lib.dashboard_page import render_page
from lib.queue import SQLiteJobQueue
from tests.dashboard_test_support import (
    BAR,
    POLL_HARNESS,
    _snapshot,
    _with_shipped,
    needs_node,
    run_harness,
)
from tests.test_dashboard_story import RUNNING, STORY_HARNESS, STORY_IDS, _query

ROOT = Path(__file__).resolve().parents[1]
SERVER_PATH = ROOT / "deploy" / "factory-dashboard-http.py"


def _load_dashboard_http():
    spec = importlib.util.spec_from_file_location("factory_dashboard_http_cdw04", SERVER_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _spool_body(req_id: str, **fields: object) -> bytes:
    payload = {
        "id": req_id,
        "actor": "maxharris1",
        "requested_at": "2026-12-23T05:00:00Z",
        "target": "venue",
        **fields,
    }
    return json.dumps(payload).encode("utf-8")


def test_settings_apply_venue_save_reset_override_and_idempotency(tmp_path: Path) -> None:
    db = tmp_path / "orch.db"
    SQLiteJobQueue(db, clock=lambda: 100.0)
    machines = tmp_path / "machines.yml"
    machines_before = "# untouched\norch_host: pc\n"
    machines.write_text(machines_before, encoding="utf-8")

    applier = settings_apply.Applier(
        machines=machines,
        state_dir=tmp_path / "state",
        deploy=tmp_path / "deploy",
        approver="maxharris1",
        environ={},
        restart=(),
        pending=(),
        claims=lambda: pytest.fail("venue settings must never take the claim lock"),
        db=db,
        clock=lambda: 200.0,
    )

    # Save fleet & per-repo venue settings without touching machines.yml.
    save_id = "venue_save_req_0001"
    save_req = settings_apply.parse_request(
        _spool_body(
            save_id,
            op="save",
            expect=None,
            value={
                "policy": "cloud-first-local-fallback",
                "roles": {"plan": 100, "build": 50, "fix": None},
                "repos": {
                    "maxharris1/Cleffy": {"roles": {"plan": 100, "build": 100}},
                },
            },
        ),
        save_id,
    )
    entry = applier.apply(save_req)
    assert entry.target == "venue"
    assert entry.field == "save"
    assert entry.result == settings_apply.APPLIED
    assert entry.previous == "defaults"
    assert entry.new == "v1"
    assert entry.error is None
    assert machines.read_text(encoding="utf-8") == machines_before

    # Replay with same request_id is idempotent.
    replay = applier.apply(save_req)
    assert replay.result == settings_apply.APPLIED
    assert replay.new == "v1"

    # Non-approver is refused.
    bad_actor_id = "venue_bad_actor_0002"
    bad_actor_req = settings_apply.parse_request(
        _spool_body(bad_actor_id, actor="mallory", op="reset", expect=1),
        bad_actor_id,
    )
    refused = applier.apply(bad_actor_req)
    assert refused.result == settings_apply.REFUSED
    assert refused.error == "not-approver"

    # Stale expect is refused with changed.
    stale_id = "venue_stale_exp_0003"
    stale_req = settings_apply.parse_request(
        _spool_body(stale_id, op="reset", expect=None),
        stale_id,
    )
    stale = applier.apply(stale_req)
    assert stale.result == settings_apply.REFUSED
    assert stale.error == "changed"

    # One-click per-ticket override applies and clears cleanly.
    ov_id = "venue_ticket_ov_0004"
    ov_req = settings_apply.parse_request(
        _spool_body(
            ov_id,
            op="ticket-override",
            repo="maxharris1/factory",
            ticket_id="7565",
            override="cloud",
        ),
        ov_id,
    )
    ov_entry = applier.apply(ov_req)
    assert ov_entry.target == "venue"
    assert ov_entry.field == "ticket-override"
    assert ov_entry.result == settings_apply.APPLIED
    assert ov_entry.new == "maxharris1/factory#7565=cloud"

    with closing(sqlite3.connect(db)) as conn:
        assert venue_routing.read_ticket_override(conn, "maxharris1/factory", "7565") == "cloud"

    # Reset back to defaults.
    reset_id = "venue_reset_req_0005"
    reset_req = settings_apply.parse_request(
        _spool_body(reset_id, op="reset", expect=1),
        reset_id,
    )
    reset_entry = applier.apply(reset_req)
    assert reset_entry.result == settings_apply.APPLIED
    assert reset_entry.previous == "v1"
    assert reset_entry.new == "defaults"
    assert machines.read_text(encoding="utf-8") == machines_before


def test_parse_request_rejects_bad_venue_envelopes() -> None:
    req_id = "venue_bad_env_00001"
    with pytest.raises(settings_apply.BadRequest, match="bad-op"):
        settings_apply.parse_request(_spool_body(req_id, op="nope", expect=None), req_id)
    with pytest.raises(settings_apply.BadRequest, match="bad-keys"):
        settings_apply.parse_request(_spool_body(req_id, op="save", expect=None), req_id)
    with pytest.raises(settings_apply.BadRequest, match="bad-keys"):
        settings_apply.parse_request(
            _spool_body(req_id, op="ticket-override", repo="a/b", ticket_id="1"), req_id
        )


def test_dashboard_http_venue_endpoint_validates_spools_and_roundtrips(tmp_path: Path) -> None:
    mod = _load_dashboard_http()
    status_file = tmp_path / "status.json"
    status_file.write_text(
        json.dumps({"venue_editor": {"version": 2}, "settings": {"results": []}}),
        encoding="utf-8",
    )

    spooled: list[dict] = []

    class _FakeSpool:
        def submit(self, request: dict, _applied: object, _limit: int = 0) -> None:
            request.setdefault("requested_at", "2026-12-23T05:00:00Z")
            spooled.append(dict(request))

    handler = mod.SnapshotHandler.__new__(mod.SnapshotHandler)
    handler.server = SimpleNamespace(
        source=None,
        spool=_FakeSpool(),
    )
    # Use a direct mock read_status via monkeypatching module helper on a clean namespace.
    orig_read_status = mod.read_status
    current_status: dict = {"venue_editor": {"version": 2}, "settings": {"results": []}}
    mod.read_status = lambda _src: current_status
    try:
        session = mod.Session(
            session_id="s-1",
            login="maxharris1",
            token="tok-dummy",
            csrf="tok",
            expires_at=9999999999.0,
        )

        # Valid save spools and parses cleanly through settings_apply.parse_request.
        code, body, _ = handler._venue_settings(
            session,
            {
                "target": "venue",
                "op": "save",
                "expect": 2,
                "value": {
                    "policy": "local-first-cloud-overflow",
                    "roles": {"plan": 50, "build": 25, "fix": None},
                    "repos": {"maxharris1/factory": {"roles": {"plan": 100}}},
                },
            },
        )
        assert code == 202
        assert len(spooled) == 1
        req_id = body["id"]
        parsed = settings_apply.parse_request(json.dumps(spooled[0]).encode("utf-8"), req_id)
        assert isinstance(parsed, settings_apply.VenueRequest)
        assert parsed.expect == 2

        # Valid ticket-override normalizes repo and parses cleanly.
        code, body, _ = handler._venue_settings(
            session,
            {
                "target": "venue",
                "op": "ticket-override",
                "repo": "maxharris1/Cleffy",
                "ticket_id": "42",
                "override": "cloud",
            },
        )
        assert code == 202
        parsed_ov = settings_apply.parse_request(json.dumps(spooled[-1]).encode("utf-8"), body["id"])
        assert isinstance(parsed_ov, settings_apply.VenueOverrideRequest)
        assert parsed_ov.repo == "maxharris1/cleffy"
        assert parsed_ov.override == "cloud"

        # Version mismatch -> 409 changed.
        with pytest.raises(mod.ApiError) as exc:
            handler._venue_settings(session, {"target": "venue", "op": "reset", "expect": 1})
        assert (exc.value.status, exc.value.body["error"]) == (409, "changed")

        # Validation failures -> 400.
        for bad_payload, expected_code in (
            ({"target": "venue", "op": "unknown"}, "bad-op"),
            ({"target": "venue", "op": "save", "expect": 2}, "bad-keys"),
            ({"target": "venue", "op": "save", "expect": True, "value": {}}, "bad-value"),
            ({"target": "venue", "op": "save", "expect": 2, "value": {"policy": "bad"}}, "unknown-policy"),
            ({"target": "venue", "op": "save", "expect": 2, "value": {"roles": {"plan": True}}}, "bad-share"),
            ({"target": "venue", "op": "save", "expect": 2, "value": {"roles": {"ops": 10}}}, "unknown-role"),
            (
                {
                    "target": "venue",
                    "op": "save",
                    "expect": 2,
                    "value": {"repos": {"a/b": {}, "A/B": {}}},
                },
                "bad-repo",
            ),
            (
                {
                    "target": "venue",
                    "op": "ticket-override",
                    "repo": "badrepo",
                    "ticket_id": "1",
                    "override": "cloud",
                },
                "bad-repo",
            ),
            (
                {
                    "target": "venue",
                    "op": "ticket-override",
                    "repo": "maxharris1/factory",
                    "ticket_id": "1",
                    "override": "hybrid",
                },
                "unknown-override",
            ),
        ):
            with pytest.raises(mod.ApiError) as bad_exc:
                handler._venue_settings(session, bad_payload)
            assert (bad_exc.value.status, bad_exc.value.body["error"]) == (400, expected_code), bad_payload

        # Missing venue_editor in snapshot -> 404 not-in-snapshot.
        current_status = {"settings": {"results": []}}
        with pytest.raises(mod.ApiError) as missing_exc:
            handler._venue_settings(session, {"target": "venue", "op": "reset", "expect": None})
        assert (missing_exc.value.status, missing_exc.value.body["error"]) == (404, "not-in-snapshot")
    finally:
        mod.read_status = orig_read_status


def test_collect_snapshot_publishes_venue_editor_and_accounts_ssr_stays_readonly(
    tmp_path: Path,
) -> None:
    db = tmp_path / "orch.db"
    SQLiteJobQueue(db, clock=lambda: 100.0)
    venue_routing.change_settings(
        db,
        request_id="snap-save-1",
        actor="maxharris1",
        approver="maxharris1",
        action="save",
        expect=None,
        value={"roles": {"plan": 100, "build": 40}},
        now=101.0,
    )
    venue_routing.set_ticket_override(
        db,
        request_id="snap-ov-1",
        actor="maxharris1",
        approver="maxharris1",
        repo="maxharris1/factory",
        ticket_id="7565",
        override="local",
        now=102.0,
    )

    snapshot = collect_snapshot(db, tmp_path / "missing.log", now=200.0)
    ve = snapshot["venue_editor"]
    assert ve["version"] == 1
    assert ve["roles"]["plan"] == 100
    assert ve["roles"]["build"] == 40
    assert ve["ticket_overrides"] == [
        {
            "repo": "maxharris1/factory",
            "ticket_id": "7565",
            "override": "local",
            "updated_at": 102.0,
            "actor": "maxharris1",
        }
    ]

    html = render_page(snapshot, "accounts.html")
    assert 'id="mc-venue"' in html
    assert "Execution venue: local vs. cloud" in html
    assert "100% cloud" in html
    # SSR routing panel keeps zero form inputs and exact 5 role buttons.
    routing_section = re.search(
        r'<section class="panel" id="routing".*?</section>', html, flags=re.S
    )
    assert routing_section is not None
    assert "<input" not in routing_section.group(0)
    assert "<select" not in routing_section.group(0)
    assert len(re.findall(r"<button\b", routing_section.group(0))) == 5


@needs_node
def test_accounts_venue_ui_hydrates_and_posts_save_when_signed_in(tmp_path: Path) -> None:
    snap = _snapshot(tmp_path)
    script = render_static_assets(snap)["app.js"]
    harness = POLL_HARNESS.replace(
        "  fetches += 1;\n",
        "  if (String(url).startsWith('/api/')) {\n"
        "    const path = String(url).split('?')[0];\n"
        "    if (path === '/api/settings') steps.push({post: JSON.parse(opts.body), method: opts.method});\n"
        "    const answer = (evalsAnswer || {})[path] || {status: 404, body: {error: 'not-found'}};\n"
        "    return Promise.resolve({ok: answer.status >= 200 && answer.status < 300, status: answer.status, json: () => Promise.resolve(answer.body)});\n"
        "  }\n"
        "  fetches += 1;\n",
    )
    api = {
        "/api/session": {"status": 200, "body": {"signed_in": True, "login": "maxharris1", "csrf": "csrf-1"}},
        "/api/settings": {"status": 202, "body": {"id": "req-venue-0001"}},
    }
    actions = [
        ["focus", ["data-vn-role-input", "plan"]],
        ["type", "80"],
        ["press", ["data-op", "venue-save"]],
    ]
    out = run_harness(
        tmp_path,
        harness,
        script,
        snap,
        "accounts",
        [*BAR, "mc-accounts", "routing", "mc-a-scorecard", "rules"],
        actions,
        "",
        tickets_json(snap),
        api,
    )
    routing_html = out["html"]["routing"]
    assert 'id="mc-venue"' in routing_html
    assert 'data-vn-role-input="plan"' in routing_html
    assert 'data-vn-repo="maxharris1/factory"' in routing_html
    assert 'data-vn-repo="maxharris1/cleffy"' in routing_html
    posts = [step["post"] for step in out["steps"] if "post" in step]
    assert any(
        p.get("target") == "venue" and p.get("op") == "save" and p["value"]["roles"]["plan"] == 80
        for p in posts
    ), posts


@needs_node
def test_story_ticket_page_renders_and_posts_one_click_venue_override(tmp_path: Path) -> None:
    snap = _with_shipped(_snapshot(tmp_path))
    script = render_static_assets(snap)["app.js"]
    api = {
        "/api/session": {"status": 200, "body": {"signed_in": True, "login": "maxharris1", "csrf": "csrf-2"}},
        "/api/settings": {"status": 202, "body": {"id": "req-ov-0001"}},
    }
    actions = [
        ["settle", None],
        ["click", {"attr": {"data-band": "next"}}],
        ["click", {"attr": {"data-venue-opt": "cloud"}}],
        ["settle", None],
    ]
    out = run_harness(
        tmp_path,
        STORY_HARNESS,
        script,
        snap,
        "story",
        STORY_IDS,
        actions,
        _query(RUNNING),
        tickets_json(snap),
        api,
    )
    html = out["html"]["storyview"]
    assert 'data-venue-opt="auto"' in html
    assert 'data-venue-opt="local"' in html
    assert 'data-venue-opt="cloud"' in html
    posts = [step["post"] for step in out["steps"] if "post" in step]
    assert any(
        p.get("target") == "venue"
        and p.get("op") == "ticket-override"
        and p.get("override") == "cloud"
        for p in posts
    ), posts
