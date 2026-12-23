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
from lib.dashboard_pages import accounts
from lib.queue import SQLiteJobQueue
from tests.dashboard_test_support import (
    BAR,
    POLL_HARNESS,
    _inner,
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


def _accounts_harness() -> str:
    return POLL_HARNESS.replace(
        "  fetches += 1;\n",
        "  if (String(url).startsWith('/api/')) {\n"
        "    const path = String(url).split('?')[0];\n"
        "    if (path === '/api/settings') steps.push({post: JSON.parse(opts.body), method: opts.method});\n"
        "    const answer = (evalsAnswer || {})[path] || {status: 404, body: {error: 'not-found'}};\n"
        "    return Promise.resolve({ok: answer.status >= 200 && answer.status < 300, status: answer.status, json: () => Promise.resolve(answer.body)});\n"
        "  }\n"
        "  fetches += 1;\n",
    )


def test_settings_apply_venue_save_reset_override_describe_and_approver_order(
    tmp_path: Path,
) -> None:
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

    save_id = "venue_save_req_0001"
    save_req = settings_apply.parse_request(
        _spool_body(
            save_id,
            op="save",
            expect=None,
            value={
                "policy": "cloud-first-local-fallback",
                "roles": {"plan": 100, "build": 50, "fix": None},
                "repos": {"maxharris1/Cleffy": {"roles": {"plan": 100, "build": 100}}},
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
    assert "venue.save" in settings_apply.describe(entry)
    assert "None.save" not in settings_apply.describe(entry)
    assert machines.read_text(encoding="utf-8") == machines_before

    # Replay with same request_id is idempotent.
    replay = applier.apply(save_req)
    assert replay.result == settings_apply.APPLIED
    assert replay.new == "v1"

    # Non-approver gets not-approver even with malformed repo/ticket_id (approver checked first).
    bad_actor_ov_id = "venue_bad_actor_0002"
    bad_actor_ov = settings_apply.parse_request(
        _spool_body(
            bad_actor_ov_id,
            actor="mallory",
            op="ticket-override",
            repo=123,
            ticket_id=True,
            override="cloud",
        ),
        bad_actor_ov_id,
    )
    refused = applier.apply(bad_actor_ov)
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

    # One-click per-ticket override applies and describes as venue.ticket-override.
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
    assert ov_entry.result == settings_apply.APPLIED
    assert ov_entry.new == "maxharris1/factory#7565=cloud"
    assert "venue.ticket-override" in settings_apply.describe(ov_entry)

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


def test_dashboard_http_venue_endpoint_validates_approver_spools_and_roundtrips() -> None:
    mod = _load_dashboard_http()
    spooled: list[dict] = []

    class _FakeSpool:
        def submit(self, request: dict, _applied: object, _limit: int = 0) -> None:
            request.setdefault("requested_at", "2026-12-23T05:00:00Z")
            spooled.append(dict(request))

    handler = mod.SnapshotHandler.__new__(mod.SnapshotHandler)
    handler.server = SimpleNamespace(source=None, spool=_FakeSpool())
    orig_read_status = mod.read_status
    current_status: dict = {"venue_editor": {"version": 2}, "settings": {"results": []}}
    mod.read_status = lambda _src: current_status
    try:
        approver_actions = SimpleNamespace(config=SimpleNamespace(approver="maxharris1"))
        approver_session = mod.Session(
            session_id="s-1",
            login="maxharris1",
            token="tok-dummy",
            csrf="tok",
            expires_at=9999999999.0,
        )
        other_session = mod.Session(
            session_id="s-2",
            login="otheruser",
            token="tok-other",
            csrf="tok2",
            expires_at=9999999999.0,
        )

        # Non-approver is rejected with 403 not-approver through _settings dispatcher.
        with pytest.raises(mod.ApiError) as unauth:
            handler._settings(
                approver_actions,
                other_session,
                {"target": "venue", "op": "reset", "expect": 2},
            )
        assert (unauth.value.status, unauth.value.body["error"]) == (403, "not-approver")

        # Valid save through _settings spools and round-trips through settings_apply.parse_request.
        code, body, _ = handler._settings(
            approver_actions,
            approver_session,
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
        parsed = settings_apply.parse_request(json.dumps(spooled[0]).encode("utf-8"), body["id"])
        assert isinstance(parsed, settings_apply.VenueRequest)
        assert parsed.expect == 2

        # Valid ticket-override normalizes repo and parses cleanly.
        code, body, _ = handler._settings(
            approver_actions,
            approver_session,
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
            handler._venue_settings(approver_session, {"target": "venue", "op": "reset", "expect": 1})
        assert (exc.value.status, exc.value.body["error"]) == (409, "changed")

        # Validation parity failures -> 400 (including empty {}, .. traversal, leading . or -).
        for bad_payload, expected_code in (
            ({"target": "venue", "op": "unknown"}, "bad-op"),
            ({"target": "venue", "op": "save", "expect": 2}, "bad-keys"),
            ({"target": "venue", "op": "save", "expect": True, "value": {"policy": "local-only"}}, "bad-value"),
            ({"target": "venue", "op": "save", "expect": 2, "value": {}}, "bad-shape"),
            ({"target": "venue", "op": "save", "expect": 2, "value": {"policy": "bad"}}, "unknown-policy"),
            ({"target": "venue", "op": "save", "expect": 2, "value": {"roles": {"plan": True}}}, "bad-share"),
            ({"target": "venue", "op": "save", "expect": 2, "value": {"roles": {"ops": 10}}}, "unknown-role"),
            ({"target": "venue", "op": "save", "expect": 2, "value": {"repos": {"../..": {}}}}, "bad-repo"),
            ({"target": "venue", "op": "save", "expect": 2, "value": {"repos": {".a/.b": {}}}}, "bad-repo"),
            ({"target": "venue", "op": "save", "expect": 2, "value": {"repos": {"-a/-b": {}}}}, "bad-repo"),
            ({"target": "venue", "op": "save", "expect": 2, "value": {"repos": {"a..b/c": {}}}}, "bad-repo"),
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
                    "repo": "../..",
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
                handler._venue_settings(approver_session, bad_payload)
            assert (bad_exc.value.status, bad_exc.value.body["error"]) == (400, expected_code), bad_payload

        # Missing venue_editor in snapshot -> 404 not-in-snapshot.
        current_status = {"settings": {"results": []}}
        with pytest.raises(mod.ApiError) as missing_exc:
            handler._venue_settings(approver_session, {"target": "venue", "op": "reset", "expect": None})
        assert (missing_exc.value.status, missing_exc.value.body["error"]) == (404, "not-in-snapshot")
    finally:
        mod.read_status = orig_read_status


def test_collect_snapshot_publishes_scrubbed_venue_editor_and_ssr_parity(tmp_path: Path) -> None:
    db = tmp_path / "orch.db"
    SQLiteJobQueue(db, clock=lambda: 100.0)
    planted = "ghp_" + ("A" * 36)
    venue_routing.change_settings(
        db,
        request_id="snap-save-1",
        actor="maxharris1",
        approver="maxharris1",
        action="save",
        expect=None,
        value={"name": f"rollout {planted}", "roles": {"plan": 100, "build": 40}},
        now=1765000200.0,
    )
    venue_routing.set_ticket_override(
        db,
        request_id="snap-ov-1",
        actor="maxharris1",
        approver="maxharris1",
        repo="maxharris1/factory",
        ticket_id="7565",
        override="local",
        now=1765000210.0,
    )

    snapshot = collect_snapshot(db, tmp_path / "missing.log", now=1765000300.0)
    ve = snapshot["venue_editor"]
    assert ve["version"] == 1
    assert ve["roles"]["plan"] == 100
    assert ve["roles"]["build"] == 40
    # _scrub redacts planted tokens in snapshot strings.
    assert planted not in json.dumps(ve)
    assert ve["ticket_overrides"] == [
        {
            "repo": "maxharris1/factory",
            "ticket_id": "7565",
            "override": "local",
            "updated_at": 1765000210.0,
            "actor": "maxharris1",
        }
    ]

    html = render_page(snapshot, "accounts.html")
    assert 'id="mc-venue"' in html
    assert "Where jobs run" in html
    assert "Local machines vs. Cloud" in html
    assert "Plan: all cloud · Build &amp; Fix: 40% cloud / 60% local." in html
    assert "saved 2025-12-06 05:50 UTC" in html
    assert "Active ticket overrides: maxharris1/factory#7565 (local)" in html
    routing_section = re.search(
        r'<section class="panel" id="routing".*?</section>', html, flags=re.S
    )
    assert routing_section is not None
    assert "<input" not in routing_section.group(0)
    assert "<select" not in routing_section.group(0)
    assert len(re.findall(r"<button\b", routing_section.group(0))) == 5


@needs_node
def test_accounts_venue_ssr_signed_out_parity(tmp_path: Path) -> None:
    snap = _snapshot(tmp_path)
    snap["venue_editor"] = {
        "version": 1,
        "policy": "cloud-first-local-fallback",
        "name": None,
        "roles": {"plan": 100, "build": 40, "fix": None, "review": 0, "qa": 100},
        "repos": {},
        "saved_by": "maxharris1",
        "saved_at": 1765000200.0,
        "ticket_overrides": [
            {"repo": "maxharris1/factory", "ticket_id": "7565", "override": "local", "updated_at": 1765000210.0, "actor": "maxharris1"}
        ],
        "audit": [],
    }
    script = render_static_assets(snap)["app.js"]
    out = run_harness(
        tmp_path,
        _accounts_harness(),
        script,
        snap,
        "accounts",
        [*BAR, "mc-accounts", "routing", "mc-a-scorecard", "rules"],
        [],
        "",
        tickets_json(snap),
        {"/api/session": {"status": 200, "body": {"signed_in": False}}},
    )
    ssr_venue = re.search(r'<div class="mc-a-vn" id="mc-venue">.*?</div>\s*$', _inner(accounts.main(snap), "routing"), flags=re.S)
    js_venue = re.search(r'<div class="mc-a-vn" id="mc-venue">.*?</div>\s*$', out["html"]["routing"], flags=re.S)
    assert ssr_venue is not None and js_venue is not None
    assert js_venue.group(0).strip() == ssr_venue.group(0).strip()


@needs_node
def test_accounts_venue_ui_focus_preserves_repo_qa_survives_routing_tab_and_keeps_stale_expect(
    tmp_path: Path,
) -> None:
    snap = _snapshot(tmp_path)
    snap["venue_editor"] = {
        "version": 1,
        "policy": "cloud-first-local-fallback",
        "name": None,
        "roles": {"plan": 0, "build": 0, "fix": None, "review": 0, "qa": 100},
        "repos": {
            "aut0-code/aut0": {"policy": None, "roles": {"qa": 0, "plan": 50}},
        },
        "saved_by": "maxharris1",
        "saved_at": 1765000200.0,
        "ticket_overrides": [],
        "audit": [],
    }
    # Simulate a concurrent operator bumping version to 2 while this operator has an unsaved edit.
    concurrent_snap = json.loads(json.dumps(snap))
    concurrent_snap["venue_editor"]["version"] = 2
    concurrent_snap["venue_editor"]["policy"] = "local-only"

    script = render_static_assets(snap)["app.js"]
    api = {
        "/api/session": {"status": 200, "body": {"signed_in": True, "login": "maxharris1", "csrf": "csrf-1"}},
        "/api/settings": {"status": 202, "body": {"id": "req-venue-0001"}},
    }
    actions = [
        # P0 #1: Switching Model Routing role tabs must NOT wipe #mc-venue.
        ["press", ["data-role", "plan"]],
        # P0 #2: Multi-keystroke edit (clear to "", type "2", type "25") must keep focus & never render NaN.
        ["focus", ["data-vn-role-input", "plan"]],
        ["type", ""],
        ["focused", "data-vn-role-input"],
        ["type", "2"],
        ["focused", "data-vn-role-input"],
        ["type", "25"],
        ["focused", "data-vn-role-input"],
        # P1 #4: Concurrent poll while dirty must NOT overwrite expect version (1) with 2,
        # and must preserve active input focus across the background poll redraw.
        ["poll", concurrent_snap],
        ["focused", "data-vn-role-input"],
        ["press", ["data-op", "venue-save"]],
    ]
    out = run_harness(
        tmp_path,
        _accounts_harness(),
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
    assert "NaN" not in routing_html
    # P0 #1: #mc-venue must NOT emit .re-form (keeps Model Routing .re-form count untouched).
    venue_html = routing_html.split('id="mc-venue"', 1)[1]
    assert "re-form" not in venue_html

    # Focus stayed on plan input across all three keystrokes AND across the concurrent poll.
    focused_steps = [step["focused"] for step in out["steps"] if "focused" in step]
    assert focused_steps == [["input", "plan"], ["input", "plan"], ["input", "plan"], ["input", "plan"]]

    posts = [step["post"] for step in out["steps"] if "post" in step]
    save_posts = [p for p in posts if p.get("target") == "venue" and p.get("op") == "save"]
    assert len(save_posts) == 1
    post = save_posts[0]
    # P1 #4: expect stayed at version 1 so server can reject stale write with 409 changed.
    assert post["expect"] == 1
    assert post["value"]["roles"]["plan"] == 25
    # P0 #3: untouched per-repo qa: 0 override is preserved on save.
    assert post["value"]["repos"]["aut0-code/aut0"]["roles"]["qa"] == 0
    assert post["value"]["repos"]["aut0-code/aut0"]["roles"]["plan"] == 50
    # Visible option labels stay plain English (no raw internal slugs shown as visible option text).
    assert ">cloud-first-local-fallback<" not in venue_html
    assert ">Fall back to local machines (Recommended)<" in venue_html
    assert 'data-vn-preset="plan-cloud"' in venue_html
    assert 'data-vn-range="plan"' in venue_html
    assert 'data-vn-fix-follow="1"' in venue_html


@needs_node
def test_accounts_venue_quick_presets_update_summary_and_save_payload(tmp_path: Path) -> None:
    snap = _snapshot(tmp_path)
    snap["venue_editor"] = {
        "version": None,
        "policy": "local-only",
        "name": None,
        "roles": {"plan": 0, "build": 0, "fix": None, "review": 0, "qa": 100},
        "repos": {},
        "saved_by": None,
        "saved_at": None,
        "ticket_overrides": [],
        "audit": [],
    }
    script = render_static_assets(snap)["app.js"]
    api = {
        "/api/session": {"status": 200, "body": {"signed_in": True, "login": "maxharris1", "csrf": "csrf-3"}},
        "/api/settings": {"status": 202, "body": {"id": "req-preset-1"}},
    }
    actions = [
        ["press", ["data-vn-preset", "plan-cloud"]],
        ["press", ["data-op", "venue-save"]],
    ]
    out = run_harness(
        tmp_path,
        _accounts_harness(),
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
    assert "Planning runs in the cloud (100%). Building and fixing run on your local machines." in routing_html
    posts = [step["post"] for step in out["steps"] if "post" in step]
    save_posts = [p for p in posts if p.get("target") == "venue" and p.get("op") == "save"]
    assert len(save_posts) == 1
    assert save_posts[0]["value"]["policy"] == "cloud-first-local-fallback"
    assert save_posts[0]["value"]["roles"]["plan"] == 100
    assert save_posts[0]["value"]["roles"]["build"] == 0
    assert save_posts[0]["value"]["roles"]["fix"] is None

    # Out-of-range value (999) shows an invalid-input prompt instead of negative local % and never leaks into Fix.
    bad_out = run_harness(
        tmp_path / "bad_input",
        _accounts_harness(),
        script,
        snap,
        "accounts",
        [*BAR, "mc-accounts", "routing", "mc-a-scorecard", "rules"],
        [
            ["press", ["data-vn-preset", "all-local"]],
            ["focus", ["data-vn-role-input", "plan"]],
            ["type", "999"],
        ],
        "",
        tickets_json(snap),
        api,
    )
    bad_html = bad_out["html"]["routing"]
    assert "Enter whole numbers from 0 to 100" in bad_html
    assert "-899%" not in bad_html
    assert "Invalid input" in bad_html


@needs_node
def test_story_ticket_page_one_click_venue_override_noop_and_dedicated_status_class(
    tmp_path: Path,
) -> None:
    snap = _with_shipped(_snapshot(tmp_path))
    script = render_static_assets(snap)["app.js"]
    api = {
        "/api/session": {"status": 200, "body": {"signed_in": True, "login": "maxharris1", "csrf": "csrf-2"}},
        "/api/settings": {"status": 202, "body": {"id": "req-ov-0001"}},
    }
    actions = [
        ["settle", None],
        ["click", {"attr": {"data-band": "next"}}],
        # Clicking already-active "auto" is a no-op (no POST).
        ["click", {"attr": {"data-venue-opt": "auto"}}],
        ["settle", None],
        # Clicking "cloud" posts exactly once and uses dedicated .st-venue-out (never .st-hold-out).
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
    assert 'class="st-venue-out"' in html
    posts = [step["post"] for step in out["steps"] if "post" in step]
    venue_posts = [p for p in posts if p.get("target") == "venue"]
    assert len(venue_posts) == 1
    assert venue_posts[0]["op"] == "ticket-override"
    assert venue_posts[0]["override"] == "cloud"
