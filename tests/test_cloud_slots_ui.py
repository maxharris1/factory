"""Tests for the separate Cloud dev working box on Floor and cloud badges on Tickets & Story."""

from __future__ import annotations

import copy
import json
import re
import sqlite3
from pathlib import Path

from lib import cloud_dev
from lib.dashboard import collect_snapshot, render_static_assets, tickets_json
from lib.dashboard_page import render_pages
from lib.dashboard_pages import slots
from lib.queue import JobRequest, SQLiteJobQueue
from tests.dashboard_test_support import (
    POLL_HARNESS,
    _inner,
    _snapshot,
    _with_shipped,
    needs_node,
    run_harness,
)
from tests.test_dashboard_floor import FLOOR_PAGE, _run_page, _work
from tests.test_dashboard_story import QUEUED, RUNNING, STORY_HARNESS, STORY_IDS, _query

NOW = 1765001000.0


def _cloud_chunk(work: str) -> str:
    """The Cloud box, which is the first row of Working now."""
    rows = re.findall(r'<div class="fl-dev[^"]*"[^>]*data-device="([^"]+)"', work)
    assert rows[0] == "cloud" and rows[1] not in ("grok-wakes", "ci", "qa"), rows
    return work.split('id="fl-cloud"', 1)[1].split('<div class="fl-dev', 1)[0]


def _seed_cloud_and_local_db(tmp_path: Path) -> Path:
    db = tmp_path / "orch.db"
    q = SQLiteJobQueue(db, clock=lambda: NOW - 120)
    # 1. Enqueue and claim a cloud dev build job.
    cloud_build = q.enqueue(
        JobRequest(
            repo="maxharris1/factory",
            ticket_id="7610",
            action="build",
            recipient="claude",
            source_comment_id="c-cloud-1",
            timeout_seconds=1800,
            head="a" * 40,
            detail=json.dumps(
                {
                    "action": "build",
                    "source_issue": 7610,
                    "pr_number": 7611,
                    "venue": {"venue": "cloud", "reason": "ticket-override-cloud"},
                }
            ),
        ),
        dedupe_key="k-cloud-build",
    )
    claimed = q.claim("claude", venue="cloud")
    assert claimed is not None and claimed.id == cloud_build.id

    # 2. Enqueue a queued cloud dev plan job.
    q.enqueue(
        JobRequest(
            repo="maxharris1/Cleffy",
            ticket_id="88",
            action="plan",
            recipient="claude",
            source_comment_id="c-cloud-2",
            timeout_seconds=1800,
            detail=json.dumps(
                {
                    "action": "plan",
                    "venue": {"venue": "cloud", "reason": "weighted-draw-cloud"},
                }
            ),
        ),
        dedupe_key="k-cloud-plan",
    )

    with sqlite3.connect(db) as conn:
        cloud_dev.ensure_tables(conn)
        conn.execute(
            """
            INSERT INTO cloud_dev_runs (
                job_id, repo, ticket_id, action, recipient, runner, environment,
                lane_id, base_ref, agent_id, agent_url, state, artifact_prefix,
                boot_app, boot_reason, started_at, updated_at
            ) VALUES (?, 'maxharris1/factory', '7610', 'build', 'claude', 'claude-cloud',
                      'factory-qa', 'dev-7610', 'main', 'ag-1', 'https://claude.ai/code/1',
                      'launched', 'dev/factory/j1/', 1, 'ui-self-verification-required', ?, ?)
            """,
            (cloud_build.id, NOW - 90, NOW - 10),
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS ticket_state (
                repo TEXT NOT NULL,
                ticket_id TEXT NOT NULL,
                workflow_state TEXT NOT NULL,
                stuck INTEGER NOT NULL DEFAULT 0,
                updated_at REAL NOT NULL,
                PRIMARY KEY (repo, ticket_id)
            )
            """
        )
        conn.execute(
            "INSERT OR REPLACE INTO ticket_state VALUES ('maxharris1/factory', '7610', 'building', 0, ?)",
            (NOW - 90,),
        )
        conn.execute(
            "INSERT OR REPLACE INTO ticket_state VALUES ('maxharris1/Cleffy', '88', 'planning', 0, ?)",
            (NOW - 40,),
        )
        conn.commit()
    return db


def test_collect_snapshot_separates_cloud_dev_jobs_from_local_box(tmp_path: Path) -> None:
    db = _seed_cloud_and_local_db(tmp_path)
    machines = tmp_path / "machines.yml"
    machines.write_text(
        """
devices:
  - name: pc
    local: true
    slot_max: 4
    harnesses: {claude: claude-bot, codex: codex-bot}
""",
        encoding="utf-8",
    )
    snap = collect_snapshot(db, tmp_path / "missing.log", now=NOW, machines_path=machines)

    # Cloud dev job must NOT pollute local box running/held counts or device assignment.
    assert snap["slots"]["box"]["running"] == 0
    assert snap["slots"]["held"] == {}
    assert len(snap["running"]) == 1
    run_row = snap["running"][0]
    assert run_row["device"] is None
    assert run_row["venue"] == "cloud"
    assert run_row["cloud_runner"] == "claude-cloud"
    assert run_row["elapsed_seconds"] == 90

    # Queued cloud dev job carries venue="cloud" and never shows a local NoWaiter alarm.
    assert len(snap["queued"]) == 1
    assert snap["queued"][0]["venue"] == "cloud"
    assert "no_waiter" not in snap["queued"][0]

    # Top-level cloud_dev summary exposes cap, active/queued counts, and runners (no private agent_url).
    assert snap["cloud_dev"] == {
        "cap": cloud_dev.DEFAULT_MAX_CONCURRENT,
        "runners": ["claude-cloud"],
        "active": 1,
        "queued": 1,
    }
    assert "https://claude.ai/code/1" not in json.dumps(snap)

    # lane_devices excludes cloud dev jobs from local machines AND from grok-wakes.
    devices, wakes = slots.lane_devices(snap)
    assert wakes == []
    assert all(len(d["jobs"]) == 0 for d in devices)
    cloud = slots.cloud_dev_lane(snap)
    assert cloud is not None
    assert (cloud["used"], cloud["slot_max"], cloud["queued"]) == (1, 4, 1)
    assert cloud["runners"] == ["claude-cloud"]


@needs_node
def test_floor_cloud_working_box_visibility_and_ssr_js_parity(tmp_path: Path) -> None:
    # 1. Default 0% cloud share + zero cloud jobs -> #fl-cloud is STILL visible in STANDBY mode (no idle tile inflation).
    base = _snapshot(tmp_path)
    base_ssr = _work(render_pages(base)[FLOOR_PAGE])
    base_js = _run_page(tmp_path / "base", base, "floor", ["fl-work"])["html"]["fl-work"]
    for work in (base_ssr, base_js):
        assert 'id="fl-cloud"' in work
        assert 'data-device="cloud"' in work
        assert '<span class="chip muted">STANDBY</span>' in work
        assert "<span>0 / 4 slots</span>" in work
        assert 'href="accounts.html#mc-venue"' in work
        cloud_chunk = _cloud_chunk(work)
        assert 'class="tile ' not in cloud_chunk

    # 2. Setting a per-ticket Cloud override, fleet dev role > 0%, or per-repo dev role > 0%
    #    activates the Cloud box with dashed idle slots; qa=100% alone keeps it in STANDBY.
    qa_only = copy.deepcopy(base)
    qa_only["venue_editor"] = {
        "version": 1,
        "policy": "cloud-first-local-fallback",
        "roles": {"plan": 0, "build": 0, "fix": None, "review": 0, "qa": 100},
        "repos": {},
        "ticket_overrides": [],
    }
    assert slots.cloud_dev_lane(qa_only)["enabled"] is False

    fleet_dialed = copy.deepcopy(qa_only)
    fleet_dialed["venue_editor"]["roles"]["build"] = 25
    assert slots.cloud_dev_lane(fleet_dialed)["enabled"] is True

    repo_dialed = copy.deepcopy(qa_only)
    repo_dialed["venue_editor"]["repos"] = {"maxharris1/factory": {"roles": {"plan": 50}}}
    assert slots.cloud_dev_lane(repo_dialed)["enabled"] is True

    dialed = copy.deepcopy(qa_only)
    dialed["venue_editor"]["ticket_overrides"] = [
        {"repo": "maxharris1/factory", "ticket_id": "7610", "override": "cloud"}
    ]
    dialed["cloud_dev"] = {"cap": 4, "runners": ["claude-cloud"], "active": 0, "queued": 0}
    dialed_ssr = _work(render_pages(dialed)[FLOOR_PAGE])
    dialed_js = _run_page(tmp_path / "dialed", dialed, "floor", ["fl-work"])["html"]["fl-work"]
    for work in (dialed_ssr, dialed_js):
        assert 'id="fl-cloud"' in work
        assert 'data-device="cloud"' in work
        assert "<span>0 / 4 slots</span>" in work
        assert work.index('id="fl-cloud"') < work.index('id="fl-ci"')
        cloud_chunk = _cloud_chunk(work)
        assert cloud_chunk.count('class="tile empty free"') == 4

    # 3. Live running cloud dev job renders inside #fl-cloud (NOT pc, NOT grok-wakes) with cloud badge & SSR/JS parity!
    live = copy.deepcopy(dialed)
    cloud_job = {
        **copy.deepcopy(base["running"][0]),
        "job": "cld12345",
        "repo": "maxharris1/factory",
        "ticket_id": "7610",
        "action": "build",
        "recipient": "claude",
        "device": None,
        "venue": "cloud",
        "cloud_runner": "claude-cloud",
    }
    live["running"].append(cloud_job)
    live["cloud_dev"] = {"cap": 4, "runners": ["claude-cloud"], "active": 1, "queued": 1}
    live["queued"].append(
        {
            "job": "cldq0001",
            "repo": "maxharris1/Cleffy",
            "ticket_id": "88",
            "action": "plan",
            "recipient": "claude",
            "round": None,
            "age_seconds": 30,
            "venue": "cloud",
        }
    )
    live_ssr = _work(render_pages(live)[FLOOR_PAGE])
    live_js = _run_page(tmp_path / "live", live, "floor", ["fl-work"])["html"]["fl-work"]
    for work in (live_ssr, live_js):
        assert 'data-device="grok-wakes"' not in work
        assert "<span>1 / 4 slots · 1 queued</span>" in work
        assert '<span class="chip fl-cloud-chip">CLOUD</span>' in work
        assert '<span class="chip cloud-chip">☁ cloud</span>' in work
        cloud_chunk = _cloud_chunk(work)
        assert cloud_chunk.count('<a class="tile ') == 1
        assert cloud_chunk.count('class="tile empty free"') == 3
        assert 'class="tile claude cloud' in cloud_chunk


@needs_node
def test_tickets_board_table_and_story_render_cloud_badges_with_parity(tmp_path: Path) -> None:
    snap = _with_shipped(_snapshot(tmp_path / "tickets_snap"))
    tickets_by_key = {(t["repo"].lower(), str(t["ticket_id"])): t for t in snap["tickets"]}
    run_rec = next(
        r for r in snap["running"]
        if r.get("recipient") != "qa" and (r["repo"].lower(), str(r["ticket_id"])) in tickets_by_key
    )
    run_key = (run_rec["repo"].lower(), str(run_rec["ticket_id"]))
    q_rec = next(
        r for r in snap["queued"]
        if r.get("recipient") != "qa"
        and (r["repo"].lower(), str(r["ticket_id"])) in tickets_by_key
        and (r["repo"].lower(), str(r["ticket_id"])) != run_key
    )
    run_rec["venue"] = "cloud"
    run_rec["device"] = None
    run_rec["cloud_runner"] = "claude-cloud"
    q_rec["venue"] = "cloud"

    run_ticket = tickets_by_key[run_key]
    q_ticket = tickets_by_key[(q_rec["repo"].lower(), str(q_rec["ticket_id"]))]

    ssr_main = render_pages(snap)["tickets.html"]
    script = render_static_assets(snap)["app.js"]
    out = run_harness(
        tmp_path / "tickets",
        POLL_HARNESS,
        script,
        snap,
        "tickets",
        ["mc-tk-body"],
        [],
        "",
        tickets_json(snap),
    )
    ssr_body = _inner(ssr_main, "mc-tk-body")
    js_body = out["html"]["mc-tk-body"]

    for body in (ssr_body, js_body):
        assert body.count('<span class="mc-tk-cloud">☁ cloud</span>') == 2
        assert f"{run_ticket['state']} · {run_rec['recipient']} in ☁ cloud" in body
        assert f"{q_ticket['state']} · queued (☁ cloud)" in body

    # Ticket story header band + run head show cloud markers for running & queued cloud jobs.
    story_snap = _with_shipped(_snapshot(tmp_path / "story_snap"))
    run_repo, run_tid = RUNNING.split("#", 1)
    for row in story_snap["running"]:
        if row["repo"].lower() == run_repo.lower() and str(row["ticket_id"]) == run_tid:
            row["venue"] = "cloud"
            row["device"] = None
            row["cloud_runner"] = "claude-cloud"
            if isinstance(row.get("telemetry"), dict):
                row["telemetry"]["has_stream"] = False
    q_repo, q_tid = QUEUED.split("#", 1)
    for row in story_snap["queued"]:
        if row["repo"].lower() == q_repo.lower() and str(row["ticket_id"]) == q_tid:
            row["venue"] = "cloud"

    story_script = render_static_assets(story_snap)["app.js"]
    running_out = run_harness(
        tmp_path / "story_running",
        STORY_HARNESS,
        story_script,
        story_snap,
        "story",
        STORY_IDS,
        [["settle", None]],
        _query(RUNNING),
        tickets_json(story_snap),
        {"/api/session": {"status": 200, "body": {"signed_in": True, "login": "max", "csrf": "x", "replay": True}}},
    )
    running_html = running_out["html"]["storyview"]
    assert '<span class="chip tb-cloud">☁ cloud</span>' in running_html
    assert "☁ cloud (claude-cloud)" in running_html
    assert "Running in cloud — live transcript is not streamed locally." in running_html

    queued_out = run_harness(
        tmp_path / "story_queued",
        STORY_HARNESS,
        story_script,
        story_snap,
        "story",
        STORY_IDS,
        [["settle", None]],
        _query(QUEUED),
        tickets_json(story_snap),
        {"/api/session": {"status": 200, "body": {"signed_in": True, "login": "max", "csrf": "x", "replay": True}}},
    )
    queued_html = queued_out["html"]["storyview"]
    assert '<span class="chip tb-cloud">☁ cloud</span>' in queued_html
    assert "Queued for cloud — waiting for a cloud slot." in queued_html
    assert "Running in cloud" not in queued_html


@needs_node
def test_cloud_box_respects_local_only_killswitch_int_parity_css_order_and_qa_guard(tmp_path: Path) -> None:
    base = _snapshot(tmp_path)

    # 1. Fleet policy="local-only" puts #fl-cloud in PAUSED standby even when dev roles > 0 (both SSR & JS).
    fleet_local = copy.deepcopy(base)
    fleet_local["venue_editor"] = {
        "version": 1,
        "policy": "local-only",
        "roles": {"plan": 50, "build": 50, "fix": None, "review": 0, "qa": 100},
        "repos": {},
        "ticket_overrides": [],
    }
    assert slots.cloud_dev_lane(fleet_local)["enabled"] is False
    assert slots.cloud_dev_lane(fleet_local)["paused_local"] is True
    for work in (
        _work(render_pages(fleet_local)[FLOOR_PAGE]),
        _run_page(tmp_path / "fl_local", fleet_local, "floor", ["fl-work"])["html"]["fl-work"],
    ):
        assert '<span class="chip muted">PAUSED</span>' in work
        assert 'class="tile empty free"' not in _cloud_chunk(work)

    # 2. Per-repo policy="local-only" keeps #fl-cloud in STANDBY even when repo role > 0.
    repo_local = copy.deepcopy(base)
    repo_local["venue_editor"] = {
        "version": 1,
        "policy": "cloud-first-local-fallback",
        "roles": {"plan": 0, "build": 0, "fix": None, "review": 0, "qa": 100},
        "repos": {"maxharris1/factory": {"policy": "local-only", "roles": {"plan": 50}}},
        "ticket_overrides": [],
    }
    assert slots.cloud_dev_lane(repo_local)["enabled"] is False
    assert '<span class="chip muted">STANDBY</span>' in _run_page(tmp_path / "repo_local", repo_local, "floor", ["fl-work"])["html"]["fl-work"]

    # 3. Fleet policy="local-only" + repo overriding policy to cloud-first inherits fleet role > 0 -> activates #fl-cloud.
    repo_unlock = copy.deepcopy(fleet_local)
    repo_unlock["venue_editor"]["repos"] = {"maxharris1/factory": {"policy": "cloud-first-local-fallback", "roles": {}}}
    assert slots.cloud_dev_lane(repo_unlock)["enabled"] is True
    assert '<span class="chip fl-cloud-chip">CLOUD</span>' in _run_page(tmp_path / "repo_unlock", repo_unlock, "floor", ["fl-work"])["html"]["fl-work"]

    # 4. Explicit per-ticket override="cloud" beats fleet policy="local-only".
    ticket_unlock = copy.deepcopy(fleet_local)
    ticket_unlock["venue_editor"]["ticket_overrides"] = [
        {"repo": "maxharris1/factory", "ticket_id": "7610", "override": "cloud"}
    ]
    assert slots.cloud_dev_lane(ticket_unlock)["enabled"] is True
    assert '<span class="chip fl-cloud-chip">CLOUD</span>' in _run_page(tmp_path / "tk_unlock", ticket_unlock, "floor", ["fl-work"])["html"]["fl-work"]

    # 5. Non-integer shares / caps behave identically in SSR & JS (strict safe ints).
    bad_nums = copy.deepcopy(base)
    bad_nums["venue_editor"] = {
        "version": 1,
        "policy": "cloud-first-local-fallback",
        "roles": {"plan": 0.5, "build": 0, "fix": None, "review": 0, "qa": 100},
        "repos": {},
        "ticket_overrides": [],
    }
    assert slots.cloud_dev_lane(bad_nums)["enabled"] is False
    assert '<span class="chip muted">STANDBY</span>' in _run_page(tmp_path / "bad_share", bad_nums, "floor", ["fl-work"])["html"]["fl-work"]

    bad_cap = copy.deepcopy(ticket_unlock)
    bad_cap["cloud_dev"] = {"cap": 2.9, "runners": [], "active": 0, "queued": 0}
    assert slots.cloud_dev_lane(bad_cap)["slot_max"] == 4
    assert "<span>0 / 4 slots</span>" in _work(render_pages(bad_cap)[FLOOR_PAGE])
    assert "<span>0 / 4 slots</span>" in _run_page(tmp_path / "bad_cap", bad_cap, "floor", ["fl-work"])["html"]["fl-work"]

    # 6. .tile.cloud appears before .tile.bad in slots.css so error borders win on stale/dead/overdue cloud tiles.
    css = slots.CSS
    assert css.index(".tile.cloud{") < css.index(".tile.bad{")

    # 7. Synthetic recipient="qa" with venue="cloud" is never mis-badged as cloud dev in _slot.
    qa_row = {**copy.deepcopy(base["running"][0]), "recipient": "qa", "venue": "cloud", "device": None}
    assert "cloud-chip" not in slots._slot(qa_row)
    assert " cloud" not in slots._slot(qa_row).split(">", 1)[0]
