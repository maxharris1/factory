#!/usr/bin/env python3
import base64
import contextlib
import importlib.util
import json
import os
import re
import shutil
import sqlite3
import struct
import sys
import threading
import time
import zlib
from datetime import date, timedelta
from html import escape
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from lib import cloud_dev, dashboard_cli, item_owner, steer_control, telemetry, usage_readings, wait_brief  # noqa: E402
from lib.dashboard import EVALS, wait_key, write_snapshot_pages  # noqa: E402
from lib.dashboard_evals import collect_weekly  # noqa: E402
from lib.device_pool import SLOTS_TABLE, DevicePool  # noqa: E402
from lib.dispatch.schema import StateSchema  # noqa: E402
from lib.dispatcher import Dispatcher  # noqa: E402
from lib.feeder import ensure_tables as ensure_feeder_tables  # noqa: E402
from lib.github_actions import GhResult  # noqa: E402
from lib.job_state import RUN_DIED, record_job_event  # noqa: E402
from lib.machines_yml import Device, MachinesConfig, load_machines_yml  # noqa: E402
from lib.orch_yml import LinearConfig, OrchConfig, Project  # noqa: E402
from lib.poll.http import HTTPResult  # noqa: E402
from lib.poll.source import LivePollSource  # noqa: E402
from lib.qa_proof_placement import JOB_CAPABILITIES, measure_host_capabilities  # noqa: E402
from lib.queue import JobRequest, SQLiteJobQueue  # noqa: E402
from lib.remote import Exchanged  # noqa: E402
from lib.role_context import KnowledgeContext, KnowledgeFact, knowledge_record  # noqa: E402

REPO = "maxharris1/factory"
JOBS = (("1", "build", "claude"), ("2", "review", "codex"), ("3", "plan", "claude"))
TICKETS = (
    ("4", "fixing", 1, None, ("intake", "questions", "building", "review", "fixing")),
    ("5", "merged", 1, None, ("intake", "questions", "building", "review", "ship", "merged")),
    ("6", "stuck", 0, "the build never went green", ("intake", "questions", "building", "stuck")),
)
KNOWLEDGE_FACTS = (
    (f"{REPO}@{'5d498649' * 5}:factory.md#L70", "trusted-fallback", "PRs target main and titles name their issue."),
    ("claim:qa-lane-retired-claim", "retrieved", "QA evidence links stay on the ticket."),
)
TITLES = {"4": "Show the live run on the ticket page", "5": "Publish QA evidence for each lane",
          "6": "Retry the build on a fresh worker"}
WEEKS = (
    {"max-interventions": 14, "first-pass-approve-rate": 0.62, "cycle-time-p50-hours": 1.4,
     "cycle-time-p90-hours": 5.25, "productive-cost-usd": 412.37, "wasted-cost-usd": 38.915},
    {"max-interventions": 21, "first-pass-approve-rate": 0.6, "cycle-time-p50-hours": 1.9,
     "cycle-time-p90-hours": 7.1, "productive-cost-usd": 388.004, "wasted-cost-usd": 51.2},
    {"max-interventions": 9, "first-pass-approve-rate": 0.58, "cycle-time-p50-hours": 2.3,
     "cycle-time-p90-hours": 9.8, "productive-cost-usd": 290.5, "wasted-cost-usd": 12.125},
    {"max-interventions": 30, "first-pass-approve-rate": 0.55, "cycle-time-p50-hours": 3.1,
     "cycle-time-p90-hours": 11.4, "productive-cost-usd": 175.06, "wasted-cost-usd": 64.47},
    {"max-interventions": 17, "first-pass-approve-rate": 0.51, "cycle-time-p50-hours": 2.6,
     "cycle-time-p90-hours": 8.2, "productive-cost-usd": 120.0, "wasted-cost-usd": 22.335},
)
DIGEST = {
    "failure_causes": [], "conflict_files": [], "overruled_reasons": [],
    "decisions": {"another_round": 0, "overrule": 0, "split": 0},
    "qa_by_runner": [
        {"runner": "cursor-cloud", "passed": 6, "failed": 1, "blocked": 0, "cancelled": 1,
         "lanes": 12, "lane_hours": 4.25, "queue_wait_hours": 0.75},
        {"runner": "local", "passed": 2, "failed": 0, "blocked": 0, "cancelled": 0},
    ],
    "account_totals": [],
}


def _score(value, covered: int, total: int, label: str = "measured") -> dict:
    return {"value": value, "label": "unavailable" if value is None else label, "covered": covered, "total": total}


def _score_row(outcomes: int, rates: tuple, counts: tuple, cost: float, rounds: float, hours: float) -> dict:
    jobs = outcomes + 2
    return {
        "project": "all", "period": "all", "outcomes": outcomes,
        "verified_delivery": _score(rates[0], outcomes - 1, outcomes),
        "first_review_approve": _score(rates[1], 4, outcomes), "escape_rate": _score(rates[2], 4, outcomes),
        "escalations": _score(counts[0], outcomes, outcomes), "tokens_measured": _score(counts[1], 6, jobs),
        "tokens_estimated": _score(counts[2], 2, jobs, "estimated"), "cost_usd_measured": _score(cost, 6, jobs),
        "cost_usd_estimated": _score(None, 0, jobs),
        "rounds": {**_score(rounds, outcomes, outcomes), "p50": rounds, "p90": rounds + 1},
        "cycle_hours": {**_score(hours, outcomes, outcomes), "p50": hours, "p90": hours * 3},
    }


RELEASE_ROWS = (
    _score_row(8, (0.875, 0.5, 0.125), (2, 48200, 9100), 3.42, 1.5, 18.5),
    _score_row(7, (0.75, 0.5, 0.25), (3, 49500, 8700), 3.63, 2.0, 22.0),
)


def _delta(field: str, part: str = "value") -> float | None:
    now, before = (row[field][part] for row in RELEASE_ROWS)
    return None if now is None or before is None else round(now - before, 4)


RELEASE_COMPARISON = {
    "project": "all", "assessment": "improved",
    "sample": {"current": {"outcomes": 8, "settled": 6}, "baseline": {"outcomes": 7, "settled": 5}},
    "delta": {
        **{field: _delta(field) for field in RELEASE_ROWS[0] if isinstance(RELEASE_ROWS[0][field], dict)},
        "rounds_p90": _delta("rounds", "p90"), "cycle_hours_p90": _delta("cycle_hours", "p90"),
    },
}


def _cohort(delivered: int, approved: int, cost: float, tokens: int, *, failed: int = 0, escapes: int = 0,
            measured: int | None = None, escalations: int = 0) -> dict:
    outcomes = delivered + failed
    measured = outcomes if measured is None else measured

    def rate(part: int, whole: int) -> dict:
        return _score(round(part / whole, 4) if whole else None, whole, whole)

    def spread(value: float) -> dict:
        value = value if delivered else None
        return {**_score(value, delivered, delivered), "p50": value, "p90": value}

    return {
        "project": "all", "period": "all", "outcomes": outcomes,
        "verified_delivery": rate(delivered, outcomes), "first_review_approve": rate(approved, delivered),
        "escape_rate": rate(escapes, delivered), "escalations": _score(escalations, outcomes, outcomes),
        "rounds": spread(1.5), "cycle_hours": spread(20.0),
        "tokens_measured": _score(tokens * measured, measured, outcomes),
        "cost_usd_measured": _score(round(cost * measured, 6), measured, outcomes),
        "tokens_estimated": _score(300 * outcomes, outcomes, outcomes, "estimated"),
        "cost_usd_estimated": _score(None, 0, outcomes),
    }


OUTCOME_BASELINE = _cohort(4, 2, 1.0, 1500, escalations=4)
OUTCOME_COHORTS = {
    "smaller": _cohort(2, 2, 1.5, 2000, escalations=2),
    "repeated": _cohort(4, 4, 1.5, 2000, escalations=4),
    "failed-work": _cohort(2, 1, 1.0, 1500, failed=2, escalations=4),
    "zero-deliveries": _cohort(0, 0, 0.5, 500, failed=2),
    "partial-coverage": _cohort(4, 4, 0.5, 500, measured=3, escalations=4),
    "worse-escapes": _cohort(4, 2, 1.0, 1500, escapes=1, escalations=4),
    "savings": _cohort(4, 3, 0.75, 1000, escalations=4),
}
REPORT_OUTCOMES_PREFIX = "/report-outcomes"
ORDER_PACK = ROOT / "tests" / "fixtures" / "dashboard_inbox_order" / "status.json"
ORDER_POLL_SECONDS = 20
ORDER_PREFIX = "/inbox-order"
REPOS_PACK = ROOT / "tests" / "fixtures" / "dashboard_inbox_repos" / "status.json"
REPOS_PREFIX = "/inbox-repos"
REPOS_EMPTY_PREFIX = "/inbox-repos-empty"
TREE_PACK = ROOT / "tests" / "fixtures" / "dashboard_tree" / "status.json"
TREE_EMPTY_PACK = ROOT / "tests" / "fixtures" / "dashboard_tree" / "empty.json"
TREE_PREFIX = "/tickets-tree"
TREE_EMPTY_PREFIX = "/tickets-tree-empty"
INBOX_BRIEFS_PREFIX = "/inbox-briefs"
INBOX_CAPABILITY_PREFIX = "/inbox-capability"
CAPABILITY_DEVICE = Device("qa-host", 2, {"claude": "claude-bot"}, ssh_alias="qa-host")
CAPABILITY_HELD, CAPABILITY_FREE = "301", "302"
INBOX_LINEAR_BRANCH_PREFIX = "/inbox-linear-branch"
LINEAR_BRANCH_TICKET = "FAC-311"
LINEAR_BRANCH_BROKEN, LINEAR_BRANCH_FIXED = "Max/Team/FAC-311..Fix", "Max/Team/FAC-311-Fix"
LINEAR_BRANCH_GO = "<!-- orch:v1 kind=go from=grok-bot role=orchestrator state=building risk=low -->\nGo.\n"
LINEAR_BRANCH_FACTORY = """---
base_branch: main
tickets: linear
builder: {harness: claude}
reviewer: {harness: codex}
review: {rounds: {low: 1, high: 3}, verify: none}
ship: handoff
skills: []
---
"""
TICKET_QA_PREFIX = "/ticket-qa"
INBOX_BRIEFS_READY = {
    "201": {
        "tldr": "Build #201 hit a transient CI migration flake after passing unit checks.",
        "decision_prompt": "Requeue the build on a fresh worker or close the branch.",
        "why_it_matters": "Requeueing unblocks downstream schema work without losing the PR.",
        "recommended": {
            "kind": "action",
            "id": "retry",
            "reason": "Runner timed out once; requeueing on a fresh worker is low-risk.",
        },
        "choices": [],
        "action_context": {
            "retry": "Requeues the failed build on a fresh worker.",
            "close": "Closes PR #201 and drops the migration branch.",
            "hand_off": "Moves #201 out of automation for manual review.",
        },
        "confidence": "high",
    },
    "202": {
        "tldr": "Builder #202 asks whether wait briefs should live in SQLite or Redis.",
        "decision_prompt": "Pick the storage backend for wait briefs.",
        "why_it_matters": "The choice determines deployment dependencies and cache lifetime.",
        "recommended": {
            "kind": "choice",
            "id": "SQLite local",
            "reason": "Keeps wait briefs zero-dependency inside orch.db.",
        },
        "choices": [
            {
                "label": "SQLite local",
                "detail": "Stores wait briefs inside orch.db alongside queue state.",
                "reply_text": "Use SQLite in orch.db for wait briefs.",
                "is_default": True,
            },
            {
                "label": "Redis cache",
                "detail": "Adds an external Redis store with a 24-hour TTL.",
                "reply_text": "Use Redis for wait briefs with a 24h TTL.",
                "is_default": False,
            },
        ],
        "action_context": {
            "answer": "Posts a custom answer to resume the builder.",
            "close": "Closes #202 without answering the question.",
            "hand_off": "Hands #202 off to a human owner.",
        },
        "confidence": "high",
    },
    "203": {
        "tldr": "Ticket #203 paused after an ambiguous schema migration warning.",
        "decision_prompt": "Decide whether to retry, hand off, or close #203.",
        "why_it_matters": "Both retrying and handing off carry trade-offs without clear evidence.",
        "recommended": None,
        "choices": [],
        "action_context": {},
        "confidence": "low",
    },
}
INBOX_BRIEFS_POLLED = {
    "tldr": "Builder #204 asks whether retry backoff should cap at 60s or 300s.",
    "decision_prompt": "Pick the retry backoff ceiling for transient worker errors.",
    "why_it_matters": "A 60s cap recovers faster while 300s reduces API pressure during outages.",
    "recommended": {
        "kind": "choice",
        "id": "Cap at 60s",
        "reason": "Keeps short flakes fast without stalling the queue.",
    },
    "choices": [
        {
            "label": "Cap at 60s",
            "detail": "Bounds exponential retry backoff at 60 seconds.",
            "reply_text": "Cap retry backoff at 60 seconds.",
            "is_default": True,
        },
        {
            "label": "Cap at 300s",
            "detail": "Allows longer backoff up to 5 minutes during rate limits.",
            "reply_text": "Cap retry backoff at 300 seconds.",
            "is_default": False,
        },
    ],
    "action_context": {
        "answer": "Posts a custom backoff policy to resume #204.",
    },
    "confidence": "medium",
}
STUCK_BRIEF = {
    "tldr": "Build #6 never went green, and the last run stopped with the suite still red.",
    "decision_prompt": "Requeue the build, hand it off, or close #6.",
    "why_it_matters": "Nothing downstream moves until #6 has a green build.",
    "recommended": {
        "kind": "action",
        "id": "retry",
        "reason": "The last run's transcript shows one flaky suite; a fresh run is cheap.",
    },
    "choices": [],
    "action_context": {"retry": "Requeues the build of #6 on a fresh worker."},
    "confidence": "medium",
}
STUCK_TRANSCRIPT = (
    {"kind": "assistant", "text": "Running the suite for #6."},
    {"kind": "tool_start", "title": "pytest", "status": "running"},
    {"kind": "tool_end", "title": "pytest", "status": "error", "output_preview": "2 failed, 41 passed"},
)
TICKET_QA_TICKETS = (
    ("101", "review", 1, None, ("intake", "building", "review")),
    ("102", "fixing", 1, None, ("intake", "building", "review", "fixing")),
    ("103", "review", 1, None, ("intake", "building", "review")),
    ("104", "stuck", 1, "qa failed twice", ("intake", "building", "stuck")),
    ("105", "merged", 1, None, ("intake", "building", "review", "ship", "merged")),
    ("106", "review", 0, None, ("intake", "review")),
    ("107", "review", 0, None, ("intake", "review")),
    ("108", "waiting-external", 1, None,
     ("intake", "questions", "building", "review", "ship", "waiting-external", "updating", "waiting-external")),
)
DRAWER_REVIEW = "9000000004"
IN_FLIGHT = (("building", "build", "claude", "9000000003"),
             ("review", "review", "codex", DRAWER_REVIEW),
             ("fixing", "fix", "claude", None))
QA_RUN = {"run_id": "0123456789abcdef" * 2, "runner": "cursor-cloud", "comment_id": "9000000005",
          "evidence_dir": "/srv/qa-evidence-private/qa-lane"}
QA_SCENARIOS = {"qa-1": "verified", "qa-2": "needs-human"}
STALE_CURSOR_USED = 0.64
STALE_CURSOR_AGE_SECONDS = usage_readings.STALE_SECONDS + 3600
STALE_CURSOR_RESET_SECONDS = 4 * 86400
AUTH_LOGIN = "qa-approver"
AUTH_TOKEN = "gho_QaLaneApproverToken"
AUTH_USER_CODE = "QALN-0001"
DRAWER_JOBS = ("live", "missing", "none")
DRAWER_REPLAY = "replay"
DRAWER_THOUGHTS_TICKET = "10"
DRAWER_THOUGHTS = (
    {"kind": "thinking", "text": "Claude weighs the smallest fix first.", "duration_ms": 1234},
    {"kind": "thinking", "text": "Codex plans the regression test.", "duration_ms": 2000},
    {"kind": "thinking", "text": "Cursor checks who calls the parser.", "duration_ms": 3000},
    {"kind": "thinking", "text": None, "duration_ms": None},
)
DRAWER_TWINS = {"twin_local": "11", "twin_cloud": "12"}
DRAWER_PAUSED = "none"
DRAWER_PAUSED_ATTENTION = {"quiet_seconds": 0, "stuck": False, "looping": False, "tests_failing": False, "paused": True}
DRAWER_REPLAY_STEER = {"kind": "steer", "actor": "qa-approver", "op": "pause", "text": None, "status": "queued",
                       "pinned_to_pr": False}
DRAWER_TELEMETRY = {
    "live": {"test_runs": 2, "tests_passed": 48, "tests_failed": 1, "cost_usd": 0.42, "tokens_in": 184000,
             "tokens_cached": 152720, "tokens_out": 9400, "commands": 7, "files_touched": 4,
             "tool_calls": json.dumps({"Bash": 20, "Read": 9})},
    DRAWER_REPLAY: {"test_runs": 1, "tests_passed": 3, "tests_failed": 0, "cost_usd": 0.31, "tokens_in": 96000,
                    "tokens_cached": 68160, "tokens_out": 4100, "commands": 5, "files_touched": 2,
                    "tool_calls": json.dumps({"Bash": 12}), "subagents": json.dumps(
                        [{"kind": "explore", "description": "Map the replay", "status": "finished"}])},
}
DRAWER_PREFIX = "/session-drawer"
LANE_COOKIE = "qa_lane"
COMMENT_PATH = re.compile(r"/repos/([\w.-]+/[\w.-]+)/issues/(\d+)/comments")
PULL_PATH = re.compile(r"/repos/([\w.-]+/[\w.-]+)/pulls/(\d+)")
ASK_PATH = re.compile(r"/repos/([\w.-]+/[\w.-]+)/issues/comments/(\d+)")
INBOX_ACTS_PREFIX = "/inbox-acts"
INBOX_ACTS_PASSED = "203"
INBOX_ACTS_PASS_NOTE = "Driver: check the schema migration before retrying."
INBOX_ACTS_ASKS = {
    "9202": ("202", "## Questions\n1. Which storage engine should cache wait briefs?\n"),
    "9204": ("204", "## Questions\n1. Should retry backoff cap at 60s or 300s?\n"),
}
DRAWER_CSP = "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; base-uri 'none'; frame-ancestors 'none'"
DRAWER_IGNORED = "qa-lane-ignored"
DRAWER_REPLAY_BROWSER = (
    {"kind": "browser", "frame_id": "000001", "url": f"http://127.0.0.1/{DRAWER_IGNORED}/replay-1",
     "action": "navigate", "key_moment": True},
    {"kind": "browser", "frame_id": "000002", "url": f"http://127.0.0.1/{DRAWER_IGNORED}/replay-2",
     "action": "click", "key_moment": True},
)
DRAWER_QA_RUN = "4444444444444444" * 2
DRAWER_QA_LIVE_RUN = "4444444444444445" * 2
DRAWER_QA_CLOUD_RUN = "4444444444444446" * 2
DRAWER_QA_NOTE_RUN = "4444444444444447" * 2
DRAWER_QA_COMMENT = "9000000044"
DRAWER_QA_LANES = {"live": "aaaa4444bbbb4444" * 2, "done": "cccc4444dddd4444" * 2, "cloud": "eeee4444ffff4444" * 2,
                   "note": "eeee4444aaaa4444" * 2}
DRAWER_QA_LIVE_COMMENT = "9000000045"
DRAWER_QA_LIVE_SCENARIOS = tuple(
    {"id": qa, "criterion": f"ac-{n}", "steps": f"Open the run view and check criterion {n}.",
     "passes": f"Criterion {n} reads as the brief says."}
    for n, qa in enumerate(QA_SCENARIOS, start=1)
)
DRAWER_QA_CLOUD_SCENARIOS = json.dumps([f"qa-{n}" for n in range(1, 5)])
DRAWER_QA_AGENT_URLS = {"done": "https://cursor.com/agents?id=bc-qa-drawer-done",
                        "cloud": "https://claude.ai/code/session_qa-drawer-cloud",
                        "note": "https://claude.ai/code/session_qa-drawer-note"}
DRAWER_QA_LIVE_TRANSCRIPT = (
    (0.0, {"kind": "assistant", "text": "Checking QA lane live stream."}),
    (1.0, {"kind": "browser", "frame_id": "000001", "url": f"http://127.0.0.1/{DRAWER_IGNORED}/qa-live-1",
           "action": "navigate", "key_moment": True}),
    (2.0, {"kind": "browser", "frame_id": "000002", "url": f"http://127.0.0.1/{DRAWER_IGNORED}/qa-live-2",
           "action": "click", "key_moment": True}),
)
DRAWER_QA_NOTE_TRANSCRIPT = (
    (0.0, {"kind": "scenario", "id": "s-1", "phase": "end", "result": "inconclusive"}),
    (1.0, {"kind": "assistant", "text": "The page never loaded, so there is no screenshot.", "scenario": "s-1"}),
)
DRAWER_QA_DONE_TRANSCRIPT = (
    (0.0, {"kind": "assistant", "text": "Finished QA lane replay stream."}),
    (1.0, {"kind": "browser", "frame_id": "000001", "url": f"http://127.0.0.1/{DRAWER_IGNORED}/qa-done-1",
           "action": "navigate", "key_moment": True}),
)
DRAWER_FRAME = base64.b64decode(
    "/9j/4AAQSkZJRgABAgAAAQABAAD/2wBDAAg+Pkk+SVVVVVVVVWRdZGhoaGRkZGRoaGhwcHCDg4NwcHBoaHBwfHyDg4+Tj4eH"
    "g4eTk5ubm7q6srLZ2eD/////xABMAAEBAAAAAAAAAAAAAAAAAAAABwEBAQAAAAAAAAAAAAAAAAAAAgQQAQAAAAAAAAAAAAAA"
    "AAAAAAARAQAAAAAAAAAAAAAAAAAAAAD/wAARCAAKABADASIAAhEAAxEA/9oADAMBAAIRAxEAPwCQgKBf/9k="
)


def _grey_frame(level: int) -> bytes:
    # DRAWER_FRAME's scan opens with the luma DC: Huffman code 10 (size 7), then 7 value bits that set its grey.
    # JPEG writes a negative value v as v + 127, so level - 128 must lie in -127..-64 or 64..127.
    value = level - 128
    bits = value if value > 0 else value + 127
    scan = DRAWER_FRAME.rindex(b"\x90\x80")
    return DRAWER_FRAME[:scan] + bytes((0b10 << 6 | bits >> 1, (bits & 1) << 7)) + DRAWER_FRAME[scan + 2:]


HELD_TICKET = "7"
NO_PR_TICKET = "6"
HELD_QA_RUN = "7777777777777777" * 2
HELD_BLOCKED_RUN = "7777666677776666" * 2
HELD_BLOCKED_LANE = "7777555577775555" * 2
DRAWER_QA_CHECKPOINT_RUN = "7777888877778888" * 2
DRAWER_QA_CHECKPOINT_LANE = "7777eeee7777ffff" * 2
HELD_QA_JOB_COMMENT = "9000000077"
HELD_BLOCKED_JOB_COMMENT = "9000000076"
HELD_APPROVE_COMMENT = "9000000070"
HELD_HEAD = "7a" * 20
HELD_BASE = "7b" * 20
HELD_OLD_HEAD = "7c" * 20
HELD_LANES = {"head": "7777aaaa7777bbbb" * 2, "base-check": "7777cccc7777dddd" * 2}
HELD_AGENT_URL = "https://cursor.com/agents?id=bc-qa-held-base"
HELD_SCENARIOS = tuple(
    {"id": f"qa-{n}", "criterion": f"ac-{n}", "steps": f"Open the run view and check criterion {n}.",
     "passes": f"Criterion {n} reads as the brief says."}
    for n in range(1, 5)
)
HELD_REPORT = {"scenarios": [
    {"id": "s-1", "result": "verified"},
    {"id": "s-2", "result": "failed", "repeats": 2,
     "observed": "The sign-off bar stayed disabled after the run loaded.",
     "findings": [{"tag": "[blocking]", "steps": "Open the run view, then click Merge OK.",
                   "expected": "The button posts the OK.", "observed": "The button stays disabled."}]},
    {"id": "s-3", "result": "verified"},
    {"id": "s-4", "result": "needs-human", "observed": "The chart colours need a person to judge contrast."},
]}
HELD_BASE_REPORT = {"scenarios": [{"id": "s-2", "result": "verified"}]}
HELD_MISSING = "qa-4/recycled.png"
HELD_MISMATCH = {"path": "qa-4/pass-test-output.txt", "reason": "sha256"}
HELD_LANE_FRAMES = {f"00000{n}": _grey_frame(level) for n, level in enumerate((34, 64, 192, 248), 1)}
HELD_LANE_TRANSCRIPT = tuple(
    (offset, record) for offset, record in enumerate((
        {"kind": "assistant", "text": "Running the held ticket's QA scenarios."},
        *(record for n in range(1, 5) for record in (
            {"kind": "scenario", "id": f"qa-{n}", "phase": "start"},
            {"kind": "browser", "frame_id": f"00000{n}", "url": f"http://127.0.0.1/{DRAWER_IGNORED}/held-{n}",
             "action": "navigate", "key_moment": True},
            {"kind": "scenario", "id": f"qa-{n}", "phase": "end"},
        )),
    ))
)
QA_TWIN_SCENARIOS = {"qa-1": "verified", "qa-2": "verified"}
QA_TWIN_HEAD = "13" * 20
DRAWER_QA_TWINS = {
    "local": {"ticket": "13", "run": "1313131313131313" * 2, "lane": "1313aaaa1313bbbb" * 2, "comment": "9000000130",
              "runner": "local-docker", "agent_url": None},
    "cloud": {"ticket": "14", "run": "1414141414141414" * 2, "lane": "1414aaaa1414bbbb" * 2, "comment": "9000000140",
              "runner": "claude-cloud", "agent_url": "https://claude.ai/code/session_qa-twin-cloud"},
}
QA_TWIN_TELEMETRY = {"cost_usd": 0.57, "tokens_in": 210000, "tokens_cached": 168000, "tokens_out": 7300, "turns": 11,
                  "commands": 6, "files_touched": 3, "tool_calls": json.dumps({"Bash": 14, "Read": 5})}
DRAWER_BURST = 40
DRAWER_HEARTBEAT_SECONDS = 15.0
PARKED_HEAD = "8a" * 20
PARKED_MOVED_HEAD = "8b" * 20
PARKED_QUESTION = {"8": "9000000080", "9": "9000000090"}
PARKED_BLOCKED = "No lane could boot the dashboard."
PARKED_RUNS = {
    "8": (("8888888888888880" * 2, "reported", "BLOCKED", PARKED_BLOCKED),
          ("8888888888888888" * 2, "cancelled", None, "job-failed")),
    "9": (("9999999999999990" * 2, "cancelled", None, "job-cancelled"),
          ("9999999999999999" * 2, "reported", "BLOCKED", PARKED_BLOCKED)),
}
DRAWER_PLAN = (("Read the drawer", "done"), ("Render tool cards", "in_progress"), ("Write the tests", "pending"))
DRAWER_TRANSCRIPT = (
    (0.0, {"kind": "assistant", "text": "Reading the drawer code."}),
    (1.0, {"kind": "plan", "plan": [{"text": text, "status": status} for text, status in DRAWER_PLAN]}),
    (2.0, {"kind": "tool_start", "title": "pytest", "status": "running"}),
    (3.0, {"kind": "browser", "frame_id": "000001", "url": f"http://127.0.0.1/{DRAWER_IGNORED}",
           "action": "navigate", "key_moment": True}),
    (4.5, {"kind": "tool_end", "title": "pytest", "status": "ok", "output_preview": "3 passed in 0.41s"}),
    (5.0, {"kind": "subagent", "subagents": [
        {"kind": "explore", "description": "Map the stream writers", "status": "running"},
        {"kind": "review", "description": "Read the diff", "status": "finished"}]}),
    (6.0, {"kind": "tool_start", "title": "deploy", "status": "running"}),
    (7.0, {"kind": "tool_end", "title": "deploy", "status": "error", "output_preview": "exit 1: deploy refused"}),
    (8.0, {"kind": "steer", "actor": "qa-approver", "op": "nudge", "text": "Run the drawer tests again.",
           "status": "applied", "pinned_to_pr": True}),
    (9.0, {"kind": "error", "title": "Rate limited, retrying", "status": "error"}),
    (10.0, {"kind": "browser", "frame_id": "000002", "url": f"http://127.0.0.1/{DRAWER_IGNORED}/form",
            "action": "click", "key_moment": True}),
    (11.0, {"kind": "browser", "frame_id": "000003", "url": f"http://127.0.0.1/{DRAWER_IGNORED}/form",
            "action": "scroll", "key_moment": False}),
    (12.0, {"kind": "browser", "frame_id": "000004", "url": f"http://127.0.0.1/{DRAWER_IGNORED}/err",
            "action": "error", "key_moment": True}),
)


def walked(states: tuple[str, ...], now: float) -> dict[str, float]:
    return {state: now - 50 - 100 * (len(states) - 1 - index) for index, state in enumerate(states)}


def png(rgb: tuple[int, int, int], width: int = 64, height: int = 40) -> bytes:
    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))

    rows = b"".join(b"\x00" + bytes(rgb) * width for _ in range(height))
    header = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + chunk(b"IDAT", zlib.compress(rows)) + chunk(b"IEND", b"")


def write_qa_evidence(
    root: Path, ticket: str = "5", run_id: str = QA_RUN["run_id"], scenarios: dict[str, str] = QA_SCENARIOS,
) -> Path:
    """Write a run folder at <root>/<owner>/<name>/<ticket>/<run_id>, as DirectEvidence serves it."""
    folder = root / REPO / ticket / run_id
    lane = folder / "lane-1"
    for sid, rgb in zip(scenarios, ((158, 206, 106), (224, 175, 104))):
        (lane / sid).mkdir(parents=True)
        (lane / sid / "shot.png").write_bytes(png(rgb))
    (lane / "result.json").write_text(json.dumps(
        {"scenarios": [{"id": sid, "result": result} for sid, result in scenarios.items()]}))
    (lane / "manifest.json").write_text(json.dumps({"files": [{"path": f"{sid}/shot.png"} for sid in scenarios]}))
    return folder


def seed_tickets(queue: SQLiteJobQueue, clock: list[float], now: float, evidence: Path | None = None) -> None:
    StateSchema(state_path=queue.path, connect=queue.connect).initialize()
    with queue.connect() as connection:
        ensure_feeder_tables(connection)
        for ticket, state, review_round, stuck_reason, states in TICKETS:
            at = walked(states, now)
            connection.execute(
                "INSERT INTO tracked_tickets (repo, ticket_id, tracker, tracked_at) VALUES (?, ?, 'github', ?)",
                (REPO, ticket, at["intake"]),
            )
            connection.execute(
                "INSERT INTO ticket_state (repo, ticket_id, gate_count, stuck, workflow_state, review_round, "
                "stuck_reason) VALUES (?, ?, 0, ?, ?, ?, ?)",
                (REPO, ticket, int(stuck_reason is not None), state, review_round, stuck_reason),
            )
            connection.executemany(
                "INSERT INTO ticket_transitions (repo, ticket_id, from_state, to_state, at, source) "
                "VALUES (?, ?, ?, ?, ?, 'poller')",
                [(REPO, ticket, before, after, at[after]) for before, after in zip((None, *states), states)],
            )
            connection.execute(
                "INSERT INTO feeder_items (repo, issue, tracker, title, harness, state, risk, issue_created_at, "
                "first_seen_at, seen_at, ticket_id) VALUES (?, ?, 'github', ?, 'claude', 'fed', 'low', ?, ?, ?, ?)",
                (REPO.lower(), ticket, TITLES[ticket], at["intake"], at["intake"], at["intake"], ticket),
            )
        merged = walked(TICKETS[1][4], now)["merged"]
        connection.executemany(
            "INSERT INTO deploy_events (repo, new_sha, deployed_at) VALUES (?, ?, ?)",
            [(REPO, "a" * 40, merged - 60), (REPO, "b" * 40, merged + 40)],
        )
        connection.execute(
            "INSERT INTO feeder_items (repo, issue, tracker, title, harness, state, risk, bug, issue_created_at, "
            "first_seen_at, seen_at) VALUES (?, '7', 'github', 'fix: keep QA evidence links after #5', 'claude', "
            "'closed', 'low', 1, ?, ?, ?)",
            (REPO.lower(), merged + 20, merged + 20, merged + 20),
        )
        connection.execute(
            "INSERT INTO feeder_main_fix (marker, repo, base, state, issue, last_head, filed_at, title, body) "
            "VALUES ('qa-lane-main-fix', ?, 'main', 'closed', 8, ?, ?, 'Main is red', 'Broken after #5.')",
            (REPO, "0" * 40, merged + 30),
        )
    at = walked(TICKETS[0][4], now)
    for state, action, recipient, handoff in IN_FLIGHT:
        clock[0] = at[state] + 5
        queue.enqueue(JobRequest(
            repo=REPO, ticket_id="4", action=action, recipient=recipient,
            source_comment_id=f"qa-4-{action}", timeout_seconds=600, detail='{"round": "1/2"}',
        ), dedupe_key=f"qa-lane-4-{action}")
        job = queue.claim(recipient)
        if handoff is not None:
            clock[0] = at[state] + 80
            queue.finish(job.id, owner=recipient, handoff_comment_id=handoff)
    seed_qa_job(queue, clock, walked(TICKETS[1][4], now)["ship"], evidence)
    clock[0] = now


def qa_knowledge() -> dict[str, object]:
    facts = tuple(
        KnowledgeFact(ref_id=ref, reason=reason, snippet=snippet, links=(ref,),
                      bytes=len(f"{snippet} ({ref})".encode()))
        for ref, reason, snippet in KNOWLEDGE_FACTS
    )
    return knowledge_record(KnowledgeContext(facts=facts, fallback="no-index", bytes=sum(f.bytes for f in facts)))


def seed_qa_job(queue: SQLiteJobQueue, clock: list[float], at: float, evidence: Path | None = None) -> None:
    clock[0] = at + 5
    queue.enqueue(JobRequest(
        repo=REPO, ticket_id="5", action="qa", recipient="qa", source_comment_id="qa-5-qa", timeout_seconds=600,
        detail=json.dumps({"knowledge": qa_knowledge()}),
    ), dedupe_key="qa-lane-5-qa")
    job = queue.claim("qa")
    clock[0] = at + 80
    queue.finish(job.id, owner="qa", handoff_comment_id=QA_RUN["comment_id"])
    with queue.connect() as connection:
        connection.execute(
            "INSERT INTO qa_runs (run_id, repo, ticket_id, head, round, scope, runner, arm, job_id, state, result, "
            "comment_id, started_at, finished_at, evidence_dir) "
            "VALUES (?, ?, '5', 'qa-lane-head', 1, 'full', ?, 'primary', ?, 'reported', 'PASS', ?, ?, ?, ?)",
            (QA_RUN["run_id"], REPO, QA_RUN["runner"], job.id, QA_RUN["comment_id"], at + 5, at + 80,
             str(evidence) if evidence else QA_RUN["evidence_dir"]),
        )
        connection.execute(
            "INSERT INTO qa_lanes (lane_id, run_id, job_id, slice, kind, lane_no, scenarios, commit_sha, base_commit, "
            "runner, agent_url, state, attempt, result, started_at, finished_at) "
            "VALUES ('qa-lane-5-0', ?, ?, 0, 'head', 1, ?, 'c', 'b', ?, NULL, 'reported', 1, ?, ?, ?)",
            (QA_RUN["run_id"], job.id, json.dumps(list(QA_SCENARIOS)), QA_RUN["runner"],
             json.dumps({"scenarios": [{"id": "s-" + k.removeprefix("qa-"), "result": v} for k, v in QA_SCENARIOS.items()]}),
             at + 10, at + 75),
        )


def seed_finished_build(queue: SQLiteJobQueue, clock: list[float], ticket: str, at: float, handoff: str | None) -> str:
    now = clock[0]
    clock[0] = at + 5
    queue.enqueue(JobRequest(
        repo=REPO, ticket_id=ticket, action="build", recipient="claude", source_comment_id=f"qa-{ticket}-build",
        timeout_seconds=600,
    ), dedupe_key=f"qa-lane-{ticket}-build")
    job = queue.claim("claude")
    clock[0] = at + 80
    queue.finish(job.id, owner="claude", handoff_comment_id=handoff)
    clock[0] = now
    return job.id


def seed_stuck_run(queue: SQLiteJobQueue, clock: list[float], run: Path, now: float) -> None:
    ticket, state, _, reason, states = TICKETS[2]
    at = walked(states, now)["building"]
    job_id = seed_finished_build(queue, clock, ticket, at, None)
    replay = run / "replay" / job_id
    replay.mkdir(parents=True)
    (replay / "stream.jsonl").write_text("".join(
        json.dumps({"seq": seq, "ts": at + 5 + seq, **record}) + "\n" for seq, record in enumerate(STUCK_TRANSCRIPT, 1)
    ), encoding="utf-8")
    with queue.connect() as connection:
        record_job_event(connection, job_id, RUN_DIED, "", at + 80)
        telemetry.ensure_table(connection)
        insert_telemetry(connection, job_id, "claude", at + 80, replay, finished_at=at + 80)
        wait_brief.ensure_table(connection)
        connection.execute(
            "INSERT INTO wait_briefs (repo, ticket_id, wait_key, status, input_json, brief_json, created_at, "
            "updated_at) VALUES (?, ?, ?, 'ready', '{}', ?, ?, ?)",
            (REPO, ticket, wait_key(state, {"why": "stuck", "comment_id": None, "detail": reason}),
             json.dumps(STUCK_BRIEF), now - 60, now - 30),
        )


def seed_usage(queue: SQLiteJobQueue, now: float) -> None:
    reading = usage_readings.Reading(
        "seven_day",
        STALE_CURSOR_USED,
        int(now + STALE_CURSOR_RESET_SECONDS),
        now - STALE_CURSOR_AGE_SECONDS,
    )
    with queue.connect() as connection:
        usage_readings.store(
            connection,
            harness="cursor",
            bot="cursor-bot",
            device=usage_readings.EXTERNAL_DEVICE,
            job_id="qa-lane-usage",
            readings=[reading],
            account="cursor-default",
            source=usage_readings.SOURCES["cursor"],
        )


def seed_drawer_jobs(queue: SQLiteJobQueue, run: Path, now: float) -> dict[str, str]:
    replay = run / "replay"
    jobs = {name: queue.claim(recipient).id for name, (_, _, recipient) in zip(DRAWER_JOBS, JOBS)}
    queue.enqueue(JobRequest(
        repo=REPO, ticket_id="4", action="qa", recipient="qa", source_comment_id="qa-4-live-qa",
        timeout_seconds=600, detail=json.dumps({"live": list(DRAWER_QA_LIVE_SCENARIOS)}),
    ), dedupe_key="qa-lane-4-live-qa")
    live_qa = queue.claim("qa").id
    queue.enqueue(JobRequest(
        repo=REPO, ticket_id=DRAWER_THOUGHTS_TICKET, action="build", recipient="claude",
        source_comment_id="qa-10-thoughts", timeout_seconds=600,
    ), dedupe_key="qa-lane-10-thoughts")
    jobs["thoughts"] = queue.claim("claude").id
    for name, ticket in DRAWER_TWINS.items():
        venue = name.removeprefix("twin_")
        queue.enqueue(JobRequest(
            repo=REPO, ticket_id=ticket, action="build", recipient="claude", source_comment_id=f"qa-{ticket}-twin",
            timeout_seconds=600, detail=json.dumps({"venue": venue}),
        ), dedupe_key=f"qa-lane-{ticket}-twin")
        jobs[name] = queue.claim("claude", venue=venue).id
    queue.finish(live_qa, owner="qa", handoff_comment_id=DRAWER_QA_LIVE_COMMENT)
    pool = DevicePool(queue, load_machines_yml(ROOT / "machines.yml", allow_template=True)[0])
    with queue.connect() as connection:
        connection.executemany(
            f"INSERT INTO {SLOTS_TABLE} (job_id, device, harness, os_user, placed_at) VALUES (?, ?, ?, ?, ?)",
            [(jobs[name], pool.config.orch_host, "claude", "claude-bot", now) for name in ("live", "twin_local")],
        )
        cloud_dev.ensure_tables(connection)
        connection.execute(
            "INSERT INTO cloud_dev_runs (job_id, repo, ticket_id, action, recipient, runner, environment, state, "
            "artifact_prefix, started_at, updated_at) "
            "VALUES (?, ?, ?, 'build', 'claude', 'claude-cloud', 'factory-qa', 'launched', ?, ?, ?)",
            (jobs["twin_cloud"], REPO, DRAWER_TWINS["twin_cloud"], cloud_dev.dev_prefix(REPO, jobs["twin_cloud"]),
             now, now),
        )
    pool.record_steer(jobs["live"], True, "ok")
    with sqlite3.connect(queue.path) as connection:
        connection.execute(
            "INSERT INTO ticket_sources (repo, ticket_id, source, pr_number) VALUES (?, ?, ?, NULL)",
            (REPO, NO_PR_TICKET, f"#{NO_PR_TICKET}"),
        )
        telemetry.ensure_table(connection)
        for name, (_, _, recipient) in zip(DRAWER_JOBS, JOBS):
            directory = replay / jobs[name]
            if name != "none":
                directory.mkdir(parents=True)
            if name == "live":
                write_live_frames(directory)
            insert_telemetry(connection, jobs[name], recipient, now, None if name == "none" else directory,
                             attention=DRAWER_PAUSED_ATTENTION if name == DRAWER_PAUSED else None,
                             **DRAWER_TELEMETRY.get(name, {}))
        insert_telemetry(connection, jobs["thoughts"], "claude", now, replay / jobs["thoughts"])
        for name in DRAWER_TWINS:
            write_live_frames(replay / jobs[name])
            insert_telemetry(connection, jobs[name], "claude", now, replay / jobs[name], **DRAWER_TELEMETRY["live"])
        jobs[DRAWER_REPLAY] = connection.execute(
            "SELECT id FROM jobs WHERE repo = ? AND ticket_id = '4' AND action = 'build' AND state = 'done'", (REPO,),
        ).fetchone()[0]
        directory = replay / jobs[DRAWER_REPLAY]
        frames = directory / "browser" / "frames"
        frames.mkdir(parents=True)
        for record in DRAWER_REPLAY_BROWSER:
            (frames / f"{record['frame_id']}.jpg").write_bytes(DRAWER_FRAME)
        insert_telemetry(connection, jobs[DRAWER_REPLAY], "claude", now, directory, finished_at=now - 30,
                         **DRAWER_TELEMETRY[DRAWER_REPLAY])
        seed_drawer_qa_lanes(connection, run, replay, now, live_qa)
    (run / "drawer.json").write_text(json.dumps(jobs), encoding="utf-8")
    for name in ("live", *DRAWER_TWINS):
        for offset, record in DRAWER_TRANSCRIPT:
            emit(run, {"ts": now - 30 + offset, **record}, name=name)
    for record in DRAWER_THOUGHTS:
        emit(run, record, name="thoughts")
    for _ in range(3):
        emit(run, name=DRAWER_REPLAY)
    emit(run, DRAWER_REPLAY_STEER, name=DRAWER_REPLAY)
    for offset, record in enumerate(DRAWER_REPLAY_BROWSER, 1):
        emit(run, {"ts": now - 40 + offset, **record}, name=DRAWER_REPLAY)
    return jobs


def write_live_frames(directory: Path) -> None:
    frames = directory / "browser" / "frames"
    frames.mkdir(parents=True)
    for _, record in DRAWER_TRANSCRIPT:
        if record["kind"] == "browser":
            (frames / f"{record['frame_id']}.jpg").write_bytes(DRAWER_FRAME)


def _write_lane_stream(
    directory: Path, start_ts: float, records: tuple[tuple[float, dict], ...], images: dict[str, bytes] | None = None
) -> None:
    frames = directory / "browser" / "frames"
    frames.mkdir(parents=True, exist_ok=True)
    lines = []
    for seq, (offset, record) in enumerate(records, 1):
        if record["kind"] == "browser":
            frame_id = record["frame_id"]
            (frames / f"{frame_id}.jpg").write_bytes((images or {}).get(frame_id, DRAWER_FRAME))
        lines.append(json.dumps({"seq": seq, "ts": start_ts + offset, **record}))
    (directory / "stream.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")


def seed_drawer_qa_lanes(
    connection: sqlite3.Connection, run: Path, replay: Path, now: float, live_qa: str
) -> None:
    qa_ev = write_qa_evidence(evidence_root(run), ticket="4", run_id=DRAWER_QA_RUN)
    scenario_list = json.dumps(list(QA_SCENARIOS))
    scenario_result = json.dumps(
        {"scenarios": [{"id": "s-" + k.removeprefix("qa-"), "result": v} for k, v in QA_SCENARIOS.items()]}
    )
    connection.executemany(
        "INSERT INTO qa_runs (run_id, repo, ticket_id, head, round, scope, runner, arm, job_id, state, result, "
        "comment_id, started_at, finished_at, evidence_dir) "
        "VALUES (?, ?, '4', ?, 1, 'full', ?, 'primary', ?, ?, ?, ?, ?, ?, ?)",
        [
            (DRAWER_QA_RUN, REPO, "qa-drawer-head", "cursor-cloud", "qa-drawer-job-4-done", "reported", "PASS",
             DRAWER_QA_COMMENT, now - 90, now - 15, str(qa_ev)),
            (DRAWER_QA_LIVE_RUN, REPO, "qa-drawer-head", "local-docker", live_qa, "running", None,
             None, now - 50, None, None),
            (DRAWER_QA_CLOUD_RUN, REPO, "qa-drawer-head", "claude-cloud", "qa-drawer-job-4-cloud", "running", None,
             None, now - 40, None, None),
            (DRAWER_QA_NOTE_RUN, REPO, "qa-drawer-note-head", "claude-cloud", "qa-drawer-job-4-note", "running", None,
             None, now - 40, None, None),
        ],
    )
    connection.executemany(
        "INSERT INTO qa_lanes (lane_id, run_id, job_id, slice, kind, lane_no, scenarios, commit_sha, base_commit, "
        "runner, agent_url, state, attempt, result, started_at, finished_at) "
        "VALUES (?, ?, ?, 0, 'head', ?, ?, 'c', 'b', ?, ?, ?, 1, ?, ?, ?)",
        [
            (DRAWER_QA_LANES["done"], DRAWER_QA_RUN, "qa-drawer-job-4-done", 1, scenario_list, "cursor-cloud",
             DRAWER_QA_AGENT_URLS["done"], "reported", scenario_result, now - 85, now - 20),
            (DRAWER_QA_LANES["live"], DRAWER_QA_LIVE_RUN, "qa-drawer-job-4-live", 2, scenario_list, "local-docker",
             None, "running", None, now - 45, None),
            (DRAWER_QA_LANES["cloud"], DRAWER_QA_CLOUD_RUN, "qa-drawer-job-4-cloud", 3, DRAWER_QA_CLOUD_SCENARIOS,
             "claude-cloud", DRAWER_QA_AGENT_URLS["cloud"], "running", None, now - 35, None),
            (DRAWER_QA_LANES["note"], DRAWER_QA_NOTE_RUN, "qa-drawer-job-4-note", 4, DRAWER_QA_CLOUD_SCENARIOS,
             "claude-cloud", DRAWER_QA_AGENT_URLS["note"], "running", None, now - 35, None),
        ],
    )
    for key, runner, finished_at, records in (
        ("done", "cursor-cloud", now - 20, DRAWER_QA_DONE_TRANSCRIPT),
        ("live", "local-docker", None, DRAWER_QA_LIVE_TRANSCRIPT),
        ("note", "claude-cloud", None, DRAWER_QA_NOTE_TRANSCRIPT),
    ):
        lane_id = DRAWER_QA_LANES[key]
        directory = replay / lane_id
        _write_lane_stream(directory, now - 30, records)
        insert_telemetry(connection, lane_id, runner, now, directory, finished_at=finished_at)


def write_held_evidence(root: Path) -> Path:
    folder = root / REPO / HELD_TICKET / HELD_QA_RUN
    lane = folder / "lane-1"
    written = []
    for n, scenario in enumerate(HELD_SCENARIOS):
        sid = scenario["id"]
        (lane / sid).mkdir(parents=True)
        files = {"after-screenshot.png": png((40 * n, 120, 200)),
                 "pass-test-output.txt": f"{scenario['passes']}\n".encode()}
        if sid == "qa-2":
            files |= {"video.webm": b"\x1aE\xdf\xa3held-qa-2", "trace.zip": b"PK\x05\x06" + bytes(18)}
        for name, data in files.items():
            (lane / sid / name).write_bytes(data)
            written.append({"path": f"{sid}/{name}", "size": len(data)})
    (lane / "result.json").write_text(json.dumps(HELD_REPORT))
    (lane / "manifest.json").write_text(json.dumps({"files": [*written, {"path": HELD_MISSING, "size": 2048}],
                                                    "mismatches": [HELD_MISMATCH]}))
    return folder


def seed_checkpoint_qa(connection: sqlite3.Connection, run: Path, now: float, job: str, scenarios: str) -> None:
    connection.execute(
        "INSERT INTO qa_runs (run_id, repo, ticket_id, head, round, scope, runner, arm, job_id, state, started_at) "
        "VALUES (?, ?, ?, ?, 1, 'full', 'claude-cloud', 'primary', ?, 'running', ?)",
        (DRAWER_QA_CHECKPOINT_RUN, REPO, HELD_TICKET, HELD_HEAD, job, now - 60),
    )
    connection.execute(
        "INSERT INTO qa_lanes (lane_id, run_id, job_id, slice, kind, lane_no, scenarios, commit_sha, base_commit, "
        "runner, agent_url, state, attempt, started_at) "
        "VALUES (?, ?, ?, 0, 'head', 1, ?, ?, ?, 'claude-cloud', ?, 'running', 1, ?)",
        (DRAWER_QA_CHECKPOINT_LANE, DRAWER_QA_CHECKPOINT_RUN, job, scenarios, HELD_HEAD, HELD_BASE,
         "https://claude.ai/code/session_qa-drawer-checkpoints", now - 55),
    )
    directory = run / "replay" / DRAWER_QA_CHECKPOINT_LANE
    (directory / "browser" / "frames").mkdir(parents=True)
    for _ in range(2):
        emit_checkpoint(run, connection=connection)
    insert_telemetry(connection, DRAWER_QA_CHECKPOINT_LANE, "claude-cloud", now, directory, has_browser=True)


def emit_checkpoint(run: Path, *, connection: sqlite3.Connection | None = None) -> str:
    frames = run / "replay" / DRAWER_QA_CHECKPOINT_LANE / "browser" / "frames"
    n = len(list(frames.glob("*.jpg"))) + 1
    if n > len(HELD_SCENARIOS):
        return "no scenario left"
    sid, frame_id = f"s-{n}", f"{n:06d}"
    if n == 2:
        result, note = "failed", HELD_REPORT["scenarios"][1]["observed"]
    else:
        result, note = "verified", HELD_SCENARIOS[n - 1]["passes"]
    (frames / f"{frame_id}.jpg").write_bytes(HELD_LANE_FRAMES[frame_id])
    append(run, DRAWER_QA_CHECKPOINT_LANE, {"kind": "scenario", "id": sid, "phase": "end", "result": result}, connection=connection)
    append(run, DRAWER_QA_CHECKPOINT_LANE, {
        "kind": "browser", "frame_id": frame_id, "url": "", "action": "checkpoint", "key_moment": True, "scenario": sid,
    }, connection=connection)
    append(run, DRAWER_QA_CHECKPOINT_LANE, {"kind": "assistant", "text": note, "scenario": sid}, connection=connection)
    return f"checkpoint qa-{n}"


def seed_held_qa(queue: SQLiteJobQueue, run: Path, now: float) -> str:
    states = ("intake", "building", "review", "ship", "awaiting-ok")
    at = walked(states, now)
    with queue.connect() as connection:
        connection.execute(
            "INSERT INTO tracked_tickets (repo, ticket_id, tracker, tracked_at) VALUES (?, ?, 'github', ?)",
            (REPO, HELD_TICKET, at["intake"]),
        )
        connection.execute(
            "INSERT INTO ticket_state (repo, ticket_id, gate_count, stuck, workflow_state, review_round) "
            "VALUES (?, ?, 0, 0, 'awaiting-ok', 1)",
            (REPO, HELD_TICKET),
        )
        connection.executemany(
            "INSERT INTO ticket_transitions (repo, ticket_id, from_state, to_state, at, source) "
            "VALUES (?, ?, ?, ?, ?, 'poller')",
            [(REPO, HELD_TICKET, before, after, at[after]) for before, after in zip((None, *states), states)],
        )
        connection.execute(
            "INSERT INTO ticket_sources (repo, ticket_id, source, pr_number) VALUES (?, ?, '#7', '7')",
            (REPO, HELD_TICKET),
        )
        connection.execute(
            "INSERT INTO ship_holds (repo, ticket_id, head, approver, reasons, approve_comment_id, held_at) "
            "VALUES (?, ?, ?, ?, 'visual-qa-review', ?, ?)",
            (REPO, HELD_TICKET, HELD_HEAD, AUTH_LOGIN, HELD_APPROVE_COMMENT, at["awaiting-ok"]),
        )
    blocked_started, blocked_finished = at["review"] + 5, at["review"] + 35
    queue.enqueue(JobRequest(
        repo=REPO, ticket_id=HELD_TICKET, action="qa", recipient="qa", source_comment_id="qa-7-qa-blocked",
        timeout_seconds=600, detail=json.dumps({
            "pr_number": 7, "base_commit": HELD_BASE, "runner": "cursor-cloud", "live": list(HELD_SCENARIOS),
        }),
    ), dedupe_key="qa-lane-7-qa-blocked")
    blocked_job = queue.claim("qa")
    queue.finish(blocked_job.id, owner="qa", handoff_comment_id=HELD_BLOCKED_JOB_COMMENT)
    queue.enqueue(JobRequest(
        repo=REPO, ticket_id=HELD_TICKET, action="qa", recipient="qa", source_comment_id="qa-7-qa",
        timeout_seconds=600, detail=json.dumps({
            "pr_number": 7, "base_commit": HELD_BASE, "live": list(HELD_SCENARIOS), "new": ["qa-3"],
            "not_live": [{"criterion": "ac-5", "reason": "Needs a real GitHub merge, which the lane cannot do."}],
        }),
    ), dedupe_key="qa-lane-7-qa")
    job = queue.claim("qa")
    queue.finish(job.id, owner="qa", handoff_comment_id=HELD_QA_JOB_COMMENT)
    started, finished = at["ship"] + 5, at["awaiting-ok"] - 5
    scenarios = json.dumps([scenario["id"] for scenario in HELD_SCENARIOS])
    with queue.connect() as connection:
        connection.execute(
            "UPDATE jobs SET created_at = ?, last_activity_at = ?, finished_at = ? WHERE id = ?",
            (blocked_started, blocked_finished, blocked_finished, blocked_job.id),
        )
        connection.execute(
            "INSERT INTO qa_runs (run_id, repo, ticket_id, head, round, scope, runner, arm, job_id, state, result, "
            "comment_id, started_at, finished_at) "
            "VALUES (?, ?, ?, ?, 1, 'full', 'claude-cloud', 'primary', ?, 'reported', 'BLOCKED', ?, ?, ?)",
            (HELD_BLOCKED_RUN, REPO, HELD_TICKET, HELD_OLD_HEAD, blocked_job.id, HELD_BLOCKED_JOB_COMMENT,
             blocked_started, blocked_finished),
        )
        connection.execute(
            "INSERT INTO qa_lanes (lane_id, run_id, job_id, slice, kind, lane_no, scenarios, commit_sha, base_commit, "
            "runner, agent_url, state, attempt, reason, setup_failure, started_at, finished_at) "
            "VALUES (?, ?, ?, 0, 'head', 1, ?, ?, ?, 'claude-cloud', NULL, 'gap', 1, "
            "'launch-failed:LaunchFailed', 'workspace-refused', ?, ?)",
            (HELD_BLOCKED_LANE, HELD_BLOCKED_RUN, blocked_job.id, scenarios, HELD_OLD_HEAD, HELD_BASE,
             blocked_started + 5, blocked_finished),
        )
        connection.execute(
            "INSERT INTO job_events (job_id, repo, ticket_id, action, recipient, event, detail, recorded_at) "
            "VALUES (?, ?, ?, 'qa', 'qa', 'qa-runner-moved', ?, ?)",
            (blocked_job.id, REPO, HELD_TICKET, json.dumps({
                "assigned": "cursor-cloud",
                "from": "cursor-cloud",
                "to": "claude-cloud",
                "reason": "launch-usage-limit",
                "stage": "launch",
                "policy": "ordered",
                "attempt": 1,
                "lane": 1,
            }), blocked_started + 5),
        )
        seed_checkpoint_qa(connection, run, now, job.id, scenarios)
        connection.execute(
            "INSERT INTO qa_runs (run_id, repo, ticket_id, head, round, scope, runner, arm, job_id, state, result, "
            "comment_id, started_at, finished_at, evidence_dir) "
            "VALUES (?, ?, ?, ?, 1, 'full', 'local-docker', 'primary', ?, 'reported', 'FAIL', ?, ?, ?, ?)",
            (HELD_QA_RUN, REPO, HELD_TICKET, HELD_HEAD, job.id, HELD_QA_JOB_COMMENT, started, finished,
             str(write_held_evidence(evidence_root(run)))),
        )
        connection.executemany(
            "INSERT INTO qa_lanes (lane_id, run_id, job_id, slice, kind, lane_no, scenarios, commit_sha, base_commit, "
            "runner, agent_url, state, attempt, result, started_at, finished_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'reported', 1, ?, ?, ?)",
            [
                (HELD_LANES["head"], HELD_QA_RUN, job.id, 0, "head", 1, scenarios, HELD_HEAD, HELD_BASE,
                 "local-docker", None, json.dumps(HELD_REPORT), started + 5, finished - 5),
                (HELD_LANES["base-check"], HELD_QA_RUN, job.id, 1, "base-check", 2, json.dumps(["qa-2"]), HELD_BASE,
                 HELD_BASE, "cursor-cloud", HELD_AGENT_URL, json.dumps(HELD_BASE_REPORT), started + 5, finished - 5),
            ],
        )
        directory = run / "replay" / HELD_LANES["head"]
        _write_lane_stream(directory, started + 5, HELD_LANE_TRANSCRIPT, HELD_LANE_FRAMES)
        insert_telemetry(connection, HELD_LANES["head"], "local-docker", now, directory, finished_at=finished - 5,
                         has_browser=True)
    return HELD_QA_RUN


def seed_parked_qa(queue: SQLiteJobQueue, now: float) -> dict[str, str]:
    """#8 and #9 park QA on PARKED_HEAD after two environment failures each:
    #8 ends on a run cancelled job-failed, #9 on a BLOCKED run."""
    states = ("intake", "building", "review", "waiting-max")
    at = walked(states, now)
    shown = {}
    for ticket, runs in PARKED_RUNS.items():
        with queue.connect() as connection:
            connection.execute(
                "INSERT INTO tracked_tickets (repo, ticket_id, tracker, tracked_at) VALUES (?, ?, 'github', ?)",
                (REPO, ticket, at["intake"]),
            )
            connection.execute(
                "INSERT INTO ticket_state (repo, ticket_id, gate_count, stuck, workflow_state, review_round, "
                "paused_action, paused_recipient, paused_head, paused_question_id) "
                "VALUES (?, ?, 0, 0, 'waiting-max', 1, 'qa', 'qa', ?, ?)",
                (REPO, ticket, PARKED_HEAD, PARKED_QUESTION[ticket]),
            )
            connection.executemany(
                "INSERT INTO ticket_transitions (repo, ticket_id, from_state, to_state, at, source) "
                "VALUES (?, ?, ?, ?, ?, 'poller')",
                [(REPO, ticket, before, after, at[after]) for before, after in zip((None, *states), states)],
            )
            connection.execute(
                "INSERT INTO ticket_sources (repo, ticket_id, source, pr_number) VALUES (?, ?, ?, ?)",
                (REPO, ticket, f"#{ticket}", ticket),
            )
        for n, (run_id, state, result, reason) in enumerate(runs):
            job = queue.enqueue(JobRequest(
                repo=REPO, ticket_id=ticket, action="qa", recipient="qa", source_comment_id=f"qa-{ticket}-qa-{n}",
                timeout_seconds=600, detail=json.dumps({"pr_number": int(ticket)}),
            ), dedupe_key=f"qa-lane-{ticket}-qa-{n}")
            if reason == "job-cancelled":
                queue.cancel(job.id, reason)
            else:
                job = queue.claim("qa")
                queue.finish(job.id, owner="qa", handoff_comment_id=f"9000000{ticket}{n}1" if result else None)
            started = at["review"] + 60 * (n + 1)
            with queue.connect() as connection:
                connection.execute(
                    "INSERT INTO qa_runs (run_id, repo, ticket_id, head, round, scope, runner, arm, job_id, state, "
                    "result, reason, started_at, finished_at) "
                    "VALUES (?, ?, ?, ?, 1, 'full', 'claude-cloud', 'primary', ?, ?, ?, ?, ?, ?)",
                    (run_id, REPO, ticket, PARKED_HEAD, job.id, state, result, reason, started, started + 30),
                )
        shown[ticket] = runs[-1][0]
    return shown


def seed_qa_twins(queue: SQLiteJobQueue, run: Path, now: float) -> None:
    states = ("intake", "building", "review")
    at = walked(states, now)
    live = [{**scenario, "criterion": "ac-1"} for scenario in HELD_SCENARIOS[:len(QA_TWIN_SCENARIOS)]]
    for twin in DRAWER_QA_TWINS.values():
        ticket = twin["ticket"]
        with queue.connect() as connection:
            connection.execute(
                "INSERT INTO tracked_tickets (repo, ticket_id, tracker, tracked_at) VALUES (?, ?, 'github', ?)",
                (REPO, ticket, at["intake"]),
            )
            connection.execute(
                "INSERT INTO ticket_state (repo, ticket_id, gate_count, stuck, workflow_state, review_round) "
                "VALUES (?, ?, 0, 0, 'review', 1)", (REPO, ticket),
            )
            connection.executemany(
                "INSERT INTO ticket_transitions (repo, ticket_id, from_state, to_state, at, source) "
                "VALUES (?, ?, ?, ?, ?, 'poller')",
                [(REPO, ticket, before, after, at[after]) for before, after in zip((None, *states), states)],
            )
            connection.execute(
                "INSERT INTO ticket_sources (repo, ticket_id, source, pr_number) VALUES (?, ?, ?, ?)",
                (REPO, ticket, f"#{ticket}", ticket),
            )
        queue.enqueue(JobRequest(
            repo=REPO, ticket_id=ticket, action="qa", recipient="qa", source_comment_id=f"qa-{ticket}-twin",
            timeout_seconds=600, detail=json.dumps({"pr_number": int(ticket), "live": live}),
        ), dedupe_key=f"qa-lane-{ticket}-twin")
        job = queue.claim("qa").id
        with queue.connect() as connection:
            connection.execute(
                "INSERT INTO qa_runs (run_id, repo, ticket_id, head, round, scope, runner, arm, job_id, state, "
                "started_at) VALUES (?, ?, ?, ?, 1, 'full', ?, 'primary', ?, 'running', ?)",
                (twin["run"], REPO, ticket, QA_TWIN_HEAD, twin["runner"], job, now - 50),
            )
            connection.execute(
                "INSERT INTO qa_lanes (lane_id, run_id, job_id, slice, kind, lane_no, scenarios, commit_sha, "
                "base_commit, runner, agent_url, state, attempt, started_at) "
                "VALUES (?, ?, ?, 0, 'head', 1, ?, ?, ?, ?, ?, 'running', 1, ?)",
                (twin["lane"], twin["run"], job, json.dumps(list(QA_TWIN_SCENARIOS)), QA_TWIN_HEAD, HELD_BASE,
                 twin["runner"], twin["agent_url"], now - 45),
            )
            insert_telemetry(connection, twin["lane"], "claude", now, run / "replay" / twin["lane"],
                             has_browser=True, parent_job_id=job, **QA_TWIN_TELEMETRY)
    emit_qa_twins(run)


def emit_qa_twins(run: Path) -> str:
    replay = run / "replay"
    n = len(list((replay / DRAWER_QA_TWINS["local"]["lane"] / "browser" / "frames").glob("*.jpg"))) // 2 + 1
    if n > len(QA_TWIN_SCENARIOS):
        return "no scenario left"
    sid, page, shot = f"s-{n}", f"{2 * n - 1:06d}", f"{2 * n:06d}"
    ts = time.time()
    records = (
        {"kind": "assistant", "text": f"Checking criterion {n} in the run view."},
        {"kind": "browser", "frame_id": page, "url": f"http://127.0.0.1/{DRAWER_IGNORED}/twin-{n}",
         "action": "navigate", "key_moment": True},
        {"kind": "scenario", "id": sid, "phase": "end", "result": QA_TWIN_SCENARIOS[f"qa-{n}"]},
        {"kind": "browser", "frame_id": shot, "url": "", "action": "checkpoint", "key_moment": True, "scenario": sid},
        {"kind": "assistant", "text": HELD_SCENARIOS[n - 1]["passes"], "scenario": sid},
    )
    for twin in DRAWER_QA_TWINS.values():
        frames = replay / twin["lane"] / "browser" / "frames"
        frames.mkdir(parents=True, exist_ok=True)
        for frame_id in (page, shot):
            (frames / f"{frame_id}.jpg").write_bytes(HELD_LANE_FRAMES[frame_id])
        for record in records:
            append(run, twin["lane"], {"ts": ts, **record})
    return f"twins qa-{n}"


def finish_qa_twins(run: Path) -> str:
    result = json.dumps({"status": "PASS", "scenarios": [
        {"id": "s-" + qa.removeprefix("qa-"), "result": verdict} for qa, verdict in QA_TWIN_SCENARIOS.items()]})
    queue = SQLiteJobQueue(run / "orch.db", clock=time.time)
    now = time.time()
    for twin in DRAWER_QA_TWINS.values():
        with queue.connect() as connection:
            row = connection.execute(
                "SELECT job_id FROM qa_runs WHERE run_id = ? AND state = 'running'", (twin["run"],)).fetchone()
        if row is None:
            return "no running qa twins"
        queue.finish(row[0], owner="qa", handoff_comment_id=twin["comment"])
        evidence = write_qa_evidence(evidence_root(run), twin["ticket"], twin["run"], QA_TWIN_SCENARIOS)
        with queue.connect() as connection:
            connection.execute(
                "UPDATE qa_runs SET state = 'reported', result = 'PASS', comment_id = ?, finished_at = ?, "
                "evidence_dir = ? WHERE run_id = ?", (twin["comment"], now, str(evidence), twin["run"]),
            )
            connection.execute(
                "UPDATE qa_lanes SET state = 'reported', result = ?, finished_at = ? WHERE lane_id = ?",
                (result, now, twin["lane"]),
            )
            connection.execute(
                "UPDATE job_telemetry SET finished_at = ?, updated_at = ?, exit_code = 0 WHERE job_id = ?",
                (now, now, twin["lane"]),
            )
    return "finished qa twins"


def insert_telemetry(
    connection: sqlite3.Connection, job: str, recipient: str, now: float, directory: Path | None,
    finished_at: float | None = None, attention: dict | None = None, has_browser: bool = False, **fields: object,
) -> None:
    row = {
        "job_id": job, "bot": f"{recipient}-bot", "harness": recipient, "repo": REPO,
        "started_at": now - 60, "updated_at": now, "elapsed_seconds": 60.0, "events": 0, "turns": 0,
        "tool_calls": "{}", "files_touched": 0, "commands": 0, "test_runs": 0, "tokens_in": 0,
        "tokens_cached": 0, "tokens_out": 0, "steps": "[]",
        "replay_dir": None if directory is None else str(directory), "finished_at": finished_at,
        "attention": None if attention is None else json.dumps(attention),
        "has_browser": 1 if has_browser else None,
        **fields,
    }
    connection.execute(
        f"INSERT INTO job_telemetry ({', '.join(row)}) VALUES ({', '.join('?' for _ in row)})",
        tuple(row.values()),
    )


def advance_plan(run: Path) -> int:
    return emit(run, {"kind": "plan", "plan": [{"text": text, "status": "done"} for text, _ in DRAWER_PLAN]})


def emit_browser(run: Path) -> tuple[int, str]:
    job = json.loads((run / "drawer.json").read_text())["live"]
    frames = run / "replay" / job / "browser" / "frames"
    frames.mkdir(parents=True, exist_ok=True)
    next_id = max((int(path.stem) for path in frames.glob("*.jpg") if path.stem.isdigit()), default=0) + 1
    frame_id = f"{next_id:06d}"
    (frames / f"{frame_id}.jpg").write_bytes(DRAWER_FRAME)
    seq = emit(run, {
        "kind": "browser",
        "frame_id": frame_id,
        "url": f"http://127.0.0.1/{DRAWER_IGNORED}/live-{next_id}",
        "action": "navigate",
        "key_moment": False,
    })
    return seq, frame_id


def emit(run: Path, fields: dict | None = None, name: str = "live") -> int:
    return append(run, json.loads((run / "drawer.json").read_text())[name], fields)


def emit_twins(run: Path) -> int:
    ts = time.time()
    (seq,) = {emit(run, {"ts": ts}, name=name) for name in DRAWER_TWINS}
    return seq


def append(
    run: Path,
    job: str,
    fields: dict | None = None,
    *,
    connection: sqlite3.Connection | None = None,
) -> int:
    stream = run / "replay" / job / "stream.jsonl"
    stream.parent.mkdir(parents=True, exist_ok=True)
    seq = len(stream.read_text(encoding="utf-8").splitlines()) + 1 if stream.exists() else 1
    fields = fields or {}
    narration = {} if "kind" in fields else {"kind": "assistant", "text": f"frame {seq}"}
    record = {"seq": seq, "ts": time.time(), **narration, **fields}
    with stream.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(record) + "\n")
    if connection is not None:
        connection.execute("UPDATE job_telemetry SET last_event_at = ? WHERE job_id = ?", (record["ts"], job))
    else:
        with sqlite3.connect(run / "orch.db") as owned:
            owned.execute("UPDATE job_telemetry SET last_event_at = ? WHERE job_id = ?", (record["ts"], job))
    return seq


def burst(run: Path) -> str:
    seqs = [emit(run) for _ in range(DRAWER_BURST)]
    return f"{seqs[0]}-{seqs[-1]}"


def settle_steer(run: Path, status: str) -> str:
    spool = run / "steer"
    for path in sorted(spool.iterdir()):
        if steer_control.SPOOL_NAME_PATTERN.fullmatch(path.name) is None:
            continue
        request = steer_control.parse_request(json.loads(path.read_text(encoding="utf-8")))
        path.unlink()
        record = {"kind": "steer", "actor": request.actor, "op": request.op, "text": request.text,
                  "status": status, "pinned_to_pr": request.pin_to_pr}
        if status == "rejected":
            record["reason"] = "fixture"
        seq = append(run, request.job_id, record)
        if status == "delivered" and request.op in ("pause", "resume"):
            set_paused(run, request.job_id, request.op == "pause")
        return f"{status} seq {seq}"
    return "no queued steer"


def set_paused(run: Path, job: str, paused: bool) -> None:
    with sqlite3.connect(run / "orch.db") as connection:
        (raw,) = connection.execute("SELECT attention FROM job_telemetry WHERE job_id = ?", (job,)).fetchone()
        attention = {**(json.loads(raw) if raw else DRAWER_PAUSED_ATTENTION), "paused": paused}
        connection.execute("UPDATE job_telemetry SET attention = ? WHERE job_id = ?", (json.dumps(attention), job))


def heartbeat(run: Path) -> None:
    with sqlite3.connect(run / "orch.db") as connection:
        connection.execute("UPDATE jobs SET last_activity_at = ? WHERE state = 'running'", (time.time(),))


def end(run: Path) -> None:
    job = json.loads((run / "drawer.json").read_text())["live"]
    with sqlite3.connect(run / "orch.db") as connection:
        connection.execute("UPDATE job_telemetry SET finished_at = ? WHERE job_id = ?", (time.time(), job))


def report_qa(run: Path) -> str:
    result = {"scenarios": [{"id": "s-" + k.removeprefix("qa-"), "result": v} for k, v in QA_SCENARIOS.items()]}
    now = time.time()
    with sqlite3.connect(run / "orch.db") as connection:
        reported = connection.execute(
            "UPDATE qa_runs SET state = 'reported', result = 'PASS', finished_at = ? "
            "WHERE run_id = ? AND state = 'running'", (now, DRAWER_QA_LIVE_RUN),
        ).rowcount
        if not reported:
            return "no running qa run"
        connection.execute(
            "UPDATE qa_lanes SET state = 'reported', result = ?, finished_at = ? WHERE lane_id = ?",
            (json.dumps(result), now, DRAWER_QA_LANES["live"]),
        )
    return f"reported {DRAWER_QA_LIVE_RUN}"


class FakeGitHub(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, comments: Path | None = None, asks: dict[str, tuple[str, str]] | None = None) -> None:
        super().__init__(("127.0.0.1", 0), FakeGitHubHandler)
        self.comments = comments
        self.asks = asks or {}
        self.heads: dict[int, str] = {}
        self.lock = threading.Lock()

    @property
    def base(self) -> str:
        return f"http://127.0.0.1:{self.server_address[1]}"

    def ask(self, repo: str, comment_id: str) -> dict | None:
        if repo != REPO or comment_id not in self.asks:
            return None
        number, body = self.asks[comment_id]
        return {"id": int(comment_id), "html_url": f"{self.base}/{repo}/issues/{number}#issuecomment-{comment_id}",
                "user": {"login": "claude-bot", "type": "User"}, "created_at": "2026-12-01T12:00:00Z", "body": body}

    def record(self, repo: str, number: int, body: str) -> dict:
        with self.lock:
            seen = self.comments.read_text(encoding="utf-8").count("\n") if self.comments.exists() else 0
            comment_id = 9300000001 + seen
            with self.comments.open("a", encoding="utf-8") as sink:
                sink.write(json.dumps({"id": comment_id, "repo": repo, "number": number, "body": body}) + "\n")
        return {"id": comment_id, "html_url": f"{self.base}/{repo}/issues/{number}#issuecomment-{comment_id}",
                "user": {"login": AUTH_LOGIN, "type": "User"}, "performed_via_github_app": None}


class FakeGitHubHandler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: object) -> None:
        pass

    def _reply(self, payload: dict, code: int = 200) -> None:
        data = json.dumps(payload).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_POST(self) -> None:
        raw = self.rfile.read(int(self.headers.get("Content-Length", "0")))
        comment = COMMENT_PATH.fullmatch(self.path)
        if comment and self.server.comments and self.headers.get("Authorization") == f"Bearer {AUTH_TOKEN}":
            self._reply(self.server.record(comment[1], int(comment[2]), json.loads(raw)["body"]), 201)
        elif self.path == "/login/device/code":
            self._reply({"device_code": "qa-lane-device", "user_code": AUTH_USER_CODE,
                         "verification_uri": "https://github.com/login/device", "interval": 1,
                         "expires_in": 900})
        elif self.path == "/login/oauth/access_token":
            self._reply({"access_token": AUTH_TOKEN, "token_type": "bearer"})
        else:
            self._reply({"message": "Not Found"}, 404)

    def do_GET(self) -> None:
        ask = ASK_PATH.fullmatch(self.path)
        if self.headers.get("Authorization") != f"Bearer {AUTH_TOKEN}":
            self._reply({"message": "Bad credentials"}, 401)
        elif self.path == "/user":
            self._reply({"login": AUTH_LOGIN, "type": "User"})
        elif ask and (comment := self.server.ask(ask[1], ask[2])) is not None:
            self._reply(comment)
        elif (pull := PULL_PATH.fullmatch(self.path)) and pull[1] == REPO and int(pull[2]) in self.server.heads:
            self._reply({"number": int(pull[2]), "head": {"sha": self.server.heads[int(pull[2])]}})
        else:
            self._reply({"message": "Not Found"}, 404)


def auth_server(
    http, run: Path, comments: Path | None = None, asks: dict[str, tuple[str, str]] | None = None,
    *, settings: bool = False, heads: dict[int, str] | None = None,
):
    settings_spool = run / "settings" if settings else None
    if settings_spool is not None:
        settings_spool.mkdir(mode=0o700, exist_ok=True)
    github = FakeGitHub(comments, asks)
    github.heads = dict(heads or {})
    threading.Thread(target=github.serve_forever, daemon=True).start()
    actions = http.ActionsConfig(
        client_id="Ov23liQALANE", approver=AUTH_LOGIN,
        clients=frozenset({http.ipaddress.IPv4Address("127.0.0.1")}),
        api_base=github.base, web_base=github.base,
        audit=run / "audit.jsonl", steer_spool=run / "steer", settings_spool=settings_spool,
    )
    direct = http.DirectConfig(run / "orch.db", ROOT, 1, run / "replay", evidence_root(run))
    for name in ("site", "replay"):
        (run / name).mkdir(exist_ok=True)
    (run / "steer").mkdir(mode=0o700, exist_ok=True)
    server = http.make_server("127.0.0.1", 0, run / "site", actions, direct)
    server.github = github
    return server


class SignInLane:
    name = prefix = ""

    def __init__(self, server):
        self.server = server

    def post(self, path: str) -> str | None:
        return None

    def control(self, handler: BaseHTTPRequestHandler, path: str) -> None:
        handler.rfile.read(int(handler.headers.get("Content-Length") or 0))
        if handler.command == "GET" and path == f"{self.prefix}/leave":
            handler.send_response(303)
            handler.send_header("Location", "/")
            handler.send_header("Set-Cookie", f"{LANE_COOKIE}=; Path=/; Max-Age=0")
            handler.send_header("Content-Length", "0")
            handler.end_headers()
            return
        if handler.command == "GET" and path in (self.prefix, f"{self.prefix}/"):
            body = self.page()
        elif handler.command == "POST" and (result := self.post(path)) is not None:
            body = self.page(result)
        else:
            handler.send_error(404)
            return
        handler.send_response(200)
        handler.send_header("Content-Type", "text/html; charset=utf-8")
        handler.send_header("Content-Length", str(len(body)))
        handler.send_header("Cache-Control", "no-store")
        handler.send_header("Content-Security-Policy", DRAWER_CSP)
        handler.send_header("Set-Cookie", f"{LANE_COOKIE}={self.name}; Path=/; HttpOnly; SameSite=Strict")
        handler.end_headers()
        handler.wfile.write(body)

    @contextlib.contextmanager
    def tracked(self, request):
        server = self.server
        with server._request_condition:
            server._reads.add(request)
        try:
            yield
        finally:
            with server._request_condition:
                server._reads.discard(request)
                server._mutations.discard(request)
                server._request_condition.notify_all()

    def mount(self, server) -> None:
        lane = self
        base = server.RequestHandlerClass

        def route(handler, method: str) -> None:
            path = urlsplit(handler.path).path
            if path == lane.prefix or path.startswith(f"{lane.prefix}/"):
                lane.control(handler, path)
                return
            if lane.name not in handler._cookies(LANE_COOKIE):
                getattr(base, method)(handler)
                return
            real, handler.server = handler.server, lane.server
            try:
                with lane.tracked(handler.connection):
                    getattr(base, method)(handler)
            finally:
                handler.server = real

        server.RequestHandlerClass = type("Handler", (base,), {
            method: lambda handler, method=method: route(handler, method)
            for method in ("do_GET", "do_HEAD", "do_POST")
        })


class SessionDrawer(SignInLane):
    name, prefix = "drawer", DRAWER_PREFIX

    def __init__(self, http, run: Path, now: float):
        self.run = run = run.resolve()
        queue = seed(run, now)
        self.jobs = seed_drawer_jobs(queue, run, now)
        self.qa_run = seed_held_qa(queue, run, now)
        self.parked = seed_parked_qa(queue, now)
        seed_qa_twins(queue, run, now)
        heartbeat(run)
        asks = {DRAWER_REVIEW: ("4", "`orch:v1 kind=verdict from=codex-bot role=reviewer verdict=REVISE`"),
                **{twin["comment"]: (twin["ticket"], "QA passed.") for twin in DRAWER_QA_TWINS.values()}}
        super().__init__(auth_server(http, run, run / "comments.jsonl", asks, settings=True,
                                     heads={int(HELD_TICKET): HELD_HEAD,
                                            **{int(ticket): PARKED_HEAD for ticket in PARKED_RUNS}}))
        self.stopped = threading.Event()
        self.controls = threading.Lock()
        threading.Thread(target=self.beat, daemon=True).start()

    def beat(self) -> None:
        while not self.stopped.wait(DRAWER_HEARTBEAT_SECONDS):
            heartbeat(self.run)

    def stop(self) -> None:
        self.stopped.set()

    def page(self, result: str = "") -> bytes:
        jobs = " ".join(f"{name}: {job}" for name, job in self.jobs.items())
        return (
            "<!doctype html><meta charset=utf-8><title>Session Drawer fixture</title>"
            "<h1>Session Drawer fixture</h1>"
            "<p>This browser now sees the sign-in lane. "
            f'<a href="/">Open the Floor</a> or <a href="{DRAWER_PREFIX}/leave">leave</a>.</p>'
            f'<p id="drawer-jobs">{escape(jobs)}</p>'
            f'<p id="drawer-qa-run">{self.qa_run}</p>'
            f'<p id="drawer-qa-blocked">{HELD_BLOCKED_RUN}</p>'
            f'<p id="drawer-qa-live-run">{DRAWER_QA_LIVE_RUN}</p>'
            f'<p id="drawer-qa-live">{DRAWER_QA_CHECKPOINT_RUN}</p>'
            + "".join(f'<p id="drawer-qa-parked-{ticket}">{run}</p>' for ticket, run in self.parked.items())
            + "".join(f'<p id="drawer-qa-twin-{name}">{twin["run"]}</p>' for name, twin in DRAWER_QA_TWINS.items()) +
            f'<form method="post" action="{DRAWER_PREFIX}/emit"><button>Emit frame</button></form>'
            f'<form method="post" action="{DRAWER_PREFIX}/emit-twins"><button>Emit to both twins</button></form>'
            f'<form method="post" action="{DRAWER_PREFIX}/deliver"><button>Deliver steer</button></form>'
            f'<form method="post" action="{DRAWER_PREFIX}/reject"><button>Reject steer</button></form>'
            f'<form method="post" action="{DRAWER_PREFIX}/browser"><button>Emit browser frame</button></form>'
            f'<form method="post" action="{DRAWER_PREFIX}/burst"><button>Emit burst</button></form>'
            f'<form method="post" action="{DRAWER_PREFIX}/plan"><button>Advance plan</button></form>'
            f'<form method="post" action="{DRAWER_PREFIX}/end"><button>End stream</button></form>'
            f'<form method="post" action="{DRAWER_PREFIX}/report-qa"><button>Report QA run</button></form>'
            f'<form method="post" action="{DRAWER_PREFIX}/checkpoint"><button>Emit checkpoint</button></form>'
            f'<form method="post" action="{DRAWER_PREFIX}/emit-qa-twins"><button>Emit to QA twins</button></form>'
            f'<form method="post" action="{DRAWER_PREFIX}/finish-qa-twins"><button>Finish QA twins</button></form>'
            f'<form method="post" action="{DRAWER_PREFIX}/move-head"><button>Move the head of #9</button></form>'
            f'<output id="drawer-result">{escape(result)}</output>'
        ).encode()

    def post(self, path: str) -> str | None:
        with self.controls:
            if path == f"{DRAWER_PREFIX}/emit":
                return f"emitted seq {emit(self.run)}"
            if path == f"{DRAWER_PREFIX}/emit-twins":
                return f"emitted seq {emit_twins(self.run)} to both"
            if path == f"{DRAWER_PREFIX}/browser":
                seq, frame_id = emit_browser(self.run)
                return f"emitted seq {seq} (frame {frame_id})"
            if path == f"{DRAWER_PREFIX}/burst":
                return f"emitted seq {burst(self.run)}"
            if path == f"{DRAWER_PREFIX}/plan":
                return f"emitted seq {advance_plan(self.run)}"
            if path == f"{DRAWER_PREFIX}/deliver":
                return settle_steer(self.run, "delivered")
            if path == f"{DRAWER_PREFIX}/reject":
                return settle_steer(self.run, "rejected")
            if path == f"{DRAWER_PREFIX}/end":
                end(self.run)
                return "ended"
            if path == f"{DRAWER_PREFIX}/report-qa":
                return report_qa(self.run)
            if path == f"{DRAWER_PREFIX}/checkpoint":
                return emit_checkpoint(self.run)
            if path == f"{DRAWER_PREFIX}/emit-qa-twins":
                return emit_qa_twins(self.run)
            if path == f"{DRAWER_PREFIX}/finish-qa-twins":
                return finish_qa_twins(self.run)
            if path == f"{DRAWER_PREFIX}/move-head":
                self.server.github.heads[9] = PARKED_MOVED_HEAD
                return f"moved #9 to {PARKED_MOVED_HEAD[:12]}"
            return None


class InboxActs(SignInLane):
    name, prefix = "inbox-acts", INBOX_ACTS_PREFIX

    def __init__(self, http, run: Path, evals: Path, now: float):
        self.run = run = run.resolve()
        run.mkdir(parents=True)
        seed_inbox_acts(run / "orch.db", evals, now)
        super().__init__(auth_server(http, run, self.comments, INBOX_ACTS_ASKS))

    @property
    def comments(self) -> Path:
        return self.run / "comments.jsonl"

    def page(self, result: str = "") -> bytes:
        audit, comments = (path.read_text(encoding="utf-8") if path.exists() else ""
                           for path in (self.run / "audit.jsonl", self.comments))
        return (
            "<!doctype html><meta charset=utf-8><title>Inbox acts fixture</title>"
            "<h1>Inbox acts fixture</h1>"
            "<p>This browser now sees the signed-in inbox lane. "
            f'<a href="/inbox.html">Open the inbox</a> or <a href="{INBOX_ACTS_PREFIX}/leave">leave</a>.</p>'
            f'<h2>Audit</h2><pre id="inbox-acts-audit">{escape(audit)}</pre>'
            f'<h2>Comments</h2><pre id="inbox-acts-comments">{escape(comments)}</pre>'
        ).encode()


def _release(monday: date, rows: tuple[dict, dict] = RELEASE_ROWS) -> dict:
    def window(weeks_back: int) -> dict:
        end = monday - timedelta(days=7 * weeks_back)
        return {"since": f"{end - timedelta(days=7)}T00:00:00Z", "until": f"{end}T00:00:00Z"}

    return {
        "window": window(0),
        "release_scorecard": {"version": 1, "rows": [rows[0]], "comparison": [RELEASE_COMPARISON]},
        "baseline": {"window": window(1), "release_scorecard": {"version": 1, "rows": [rows[1]]}},
    }


def seed_report_outcomes(db: Path, root: Path, now: float) -> dict[str, dict]:
    """One Report page per cohort against OUTCOME_BASELINE.

    Each weekly report keeps the default seed's saved comparison of totals,
    as reports written before per-delivery volume did, so the page must
    recompute the comparison from the two rows it shows.
    """
    config, job_states, poll_seconds, orch = dashboard_cli.load_config(None, "qa-lane")
    base = dashboard_cli.collect(
        db, now=now, evals_dir=root / "none", refresh_seconds=config.refresh_seconds,
        job_states=job_states, poll_seconds=poll_seconds, orch=orch,
    )
    today = date.today()
    monday = today - timedelta(days=today.weekday())
    snapshots = {}
    for name, cohort in OUTCOME_COHORTS.items():
        evals = root / name / "evals"
        evals.mkdir(parents=True)
        report = {"metrics": WEEKS[0], **_release(monday, (cohort, OUTCOME_BASELINE))}
        (evals / f"weekly-{monday}.json").write_text(json.dumps(report), encoding="utf-8")
        snapshots[name] = {**base, EVALS: collect_weekly(evals, now)}
    return snapshots


def write_weeks(evals: Path, today: date) -> None:
    monday = today - timedelta(days=today.weekday())
    for i, metrics in enumerate(WEEKS):
        week = (monday - timedelta(days=7 * i)).isoformat()
        report = {"metrics": metrics, "weekly_digest": DIGEST, **_release(monday)} if i == 0 else {"metrics": metrics}
        (evals / f"weekly-{week}.json").write_text(json.dumps(report), encoding="utf-8")


def order_poll(snapshot: dict) -> dict:
    tickets = [
        {**row, "urgent": True} if (row["repo"], row["ticket_id"]) == ("acme/app", "1") else row
        for row in snapshot["tickets"]
    ]
    feeder = snapshot["feeder"]
    items = [item for item in feeder["items"] if item["issue"] != "50"]
    fed = len(feeder["items"]) - len(items)
    return {
        **snapshot,
        "tickets": tickets,
        "feeder": {**feeder, "items": items, "eligible": feeder["eligible"] - fed,
                   "waiting_blocked": feeder["waiting_blocked"] - fed},
    }


def repos_empty_poll(snapshot: dict) -> dict:
    tickets = [
        {**row, "wait": None} if str(row.get("repo") or "").casefold() == "acme/app" else row
        for row in snapshot["tickets"]
    ]
    return {**snapshot, "tickets": tickets}


class MountedSite:
    def __init__(
        self,
        site: Path,
        snapshot: dict,
        prefix: str,
        poll_seconds: float | None = None,
        poll_fn=None,
        refresh_paths: tuple[str, ...] = ("inbox.html",),
    ):
        self.site, self.snapshot, self.prefix = site, snapshot, prefix
        self.poll_seconds, self.poll_fn = poll_seconds, poll_fn
        self.refresh_paths = {f"{prefix}/{name}" for name in refresh_paths}
        self.lock = threading.Lock()
        self.timer: threading.Timer | None = None
        self.publish(snapshot)

    def publish(self, snapshot: dict) -> None:
        write_snapshot_pages(self.site, {**snapshot, "generated_at_epoch": time.time()})

    def _poll(self) -> None:
        with self.lock:
            if self.timer is not threading.current_thread():
                return
            self.publish(self.poll_fn(self.snapshot))

    def load(self) -> None:
        with self.lock:
            if self.timer is not None:
                self.timer.cancel()
                self.timer = None
            self.publish(self.snapshot)
            if self.poll_fn is not None and self.poll_seconds is not None:
                self.timer = threading.Timer(self.poll_seconds, self._poll)
                self.timer.daemon = True
                self.timer.start()

    def mount(self, http, server) -> None:
        view = _Mounted(server, http.DirSource(http.open_root(self.site)))
        site, prefix = self, self.prefix

        class Handler(server.RequestHandlerClass):
            def _serve(self, *, body: bool) -> None:
                path = urlsplit(self.path).path
                if not path.startswith(f"{prefix}/"):
                    super()._serve(body=body)
                    return
                if path in site.refresh_paths and body:
                    site.load()
                self.path, real = self.path.removeprefix(prefix), self.server
                self.server = view
                try:
                    super()._serve(body=body)
                finally:
                    self.server = real

        server.RequestHandlerClass = Handler


def seed_ticket_qa(db: Path, evals: Path, now: float) -> dict:
    clock = [now]
    queue = SQLiteJobQueue(db, clock=lambda: clock[0])
    StateSchema(state_path=db, connect=queue.connect).initialize()
    with queue.connect() as connection:
        for ticket, state, review_round, stuck_reason, states in TICKET_QA_TICKETS:
            at = [now - 50 - 100 * (len(states) - 1 - index) for index in range(len(states))]
            connection.execute(
                "INSERT INTO tracked_tickets (repo, ticket_id, tracker, tracked_at) VALUES (?, ?, 'github', ?)",
                (REPO, ticket, at[0]),
            )
            connection.execute(
                "INSERT INTO ticket_state (repo, ticket_id, gate_count, stuck, workflow_state, review_round, "
                "stuck_reason) VALUES (?, ?, 0, ?, ?, ?, ?)",
                (REPO, ticket, int(stuck_reason is not None), state, review_round, stuck_reason),
            )
            connection.executemany(
                "INSERT INTO ticket_transitions (repo, ticket_id, from_state, to_state, at, source) "
                "VALUES (?, ?, ?, ?, ?, 'poller')",
                [(REPO, ticket, before, after, when) for before, after, when in zip((None, *states), states, at)],
            )
    clock[0] = now - 80
    queue.enqueue(JobRequest(
        repo=REPO, ticket_id="101", action="review", recipient="codex",
        source_comment_id="qa-101-review", timeout_seconds=600,
    ), dedupe_key="qa-ticket-101-review")
    queue.claim("codex")
    clock[0] = now - 40
    queue.enqueue(JobRequest(
        repo=REPO, ticket_id="102", action="fix", recipient="claude",
        source_comment_id="qa-102-fix", timeout_seconds=600,
    ), dedupe_key="qa-ticket-102-fix")
    ship_at = walked(TICKET_QA_TICKETS[4][4], now)["ship"]
    clock[0] = ship_at + 5
    queue.enqueue(JobRequest(
        repo=REPO, ticket_id="105", action="qa", recipient="qa",
        source_comment_id="qa-105-qa", timeout_seconds=600,
    ), dedupe_key="qa-ticket-105-qa")
    qa_job = queue.claim("qa")
    clock[0] = ship_at + 80
    queue.finish(qa_job.id, owner="qa", handoff_comment_id="9100000105")
    clock[0] = now
    ev = QA_RUN["evidence_dir"]
    runs = (
        ("1010101010101010" * 2, "101", "qa-101-h1", "full", "cursor-cloud", "qa-job-101-1", "reported", "FAIL", None,
         "9100000101", now - 400, now - 275, ev),
        ("1011101110111011" * 2, "101", "qa-101-h2", "full", "claude-cloud", "qa-job-101-2", "running", None, None,
         None, now - 95, None, None),
        ("1020102010201020" * 2, "102", "qa-102-h1", "full", "cursor-cloud", "qa-job-102-1", "reported", "PASS", None,
         "9100000102", now - 300, now - 180, ev),
        ("1030103010301030" * 2, "103", "qa-103-h1", "targeted", "claude-cloud", "qa-job-103-1", "reported", "PASS", None,
         "9100000103", now - 250, now - 160, ev),
        ("1040104010401040" * 2, "104", "qa-104-h1", "full", "cursor-cloud", "qa-job-104-1", "reported", "FAIL", None,
         "9100000104", now - 500, now - 410, ev),
        ("1050105010501050" * 2, "105", "qa-105-h1", "full", "cursor-cloud", qa_job.id, "reported", "PASS", None,
         "9100000105", now - 400, now - 100, ev),
        ("1051105110511051" * 2, "105", "qa-105-h2", "none", "cursor-cloud", None, "reported", "PASS",
         "qa-not-required", None, now - 50, now - 40, None),
        ("1060106010601060" * 2, "106", "qa-106-h1", "none", "cursor-cloud", None, "reported", "PASS",
         "qa-not-required", None, now - 300, now - 290, None),
        ("1061106110611061" * 2, "106", "qa-106-h2", "none", "claude-cloud", None, "reported", "PASS",
         "qa-no-scenarios", None, now - 200, now - 190, None),
        ("1062106210621062" * 2, "106", "qa-106-h3", "full", "cursor-cloud", "qa-job-106-3", "cancelled", None,
         "superseded", None, now - 150, None, None),
        ("1063106310631063" * 2, "106", "qa-106-h4", "full", "claude-cloud", "qa-job-106-4", "stale", None,
         "timeout", None, now - 120, None, None),
    )
    lanes = (
        ("1010101010101010" * 2, "cursor-cloud", "reported", ["qa-1", "qa-2"],
         {"scenarios": [{"id": "s-1", "result": "verified"}, {"id": "s-2", "result": "failed"}]}),
        ("1011101110111011" * 2, "claude-cloud", "running", ["qa-1"], None),
        ("1020102010201020" * 2, "cursor-cloud", "reported", ["qa-1", "qa-2"],
         {"scenarios": [{"id": "s-1", "result": "verified"}, {"id": "s-2", "result": "verified"}]}),
        ("1030103010301030" * 2, "claude-cloud", "reported", ["qa-1"],
         {"scenarios": [{"id": "s-1", "result": "verified"}]}),
        ("1040104010401040" * 2, "cursor-cloud", "reported", ["qa-1"],
         {"scenarios": [{"id": "s-1", "result": "failed"}]}),
        ("1050105010501050" * 2, "cursor-cloud", "reported", ["qa-1", "qa-2"],
         {"scenarios": [{"id": "s-1", "result": "verified"}, {"id": "s-2", "result": "verified"}]}),
    )
    with queue.connect() as connection:
        connection.executemany(
            "INSERT INTO qa_runs (run_id, repo, ticket_id, head, round, scope, runner, arm, job_id, state, result, "
            "reason, comment_id, started_at, finished_at, evidence_dir) "
            "VALUES (?, ?, ?, ?, 1, ?, ?, 'primary', ?, ?, ?, ?, ?, ?, ?, ?)",
            [(rid, REPO, tid, head, scope, runner, jid, state, result, reason, cid, started, finished, edir)
             for rid, tid, head, scope, runner, jid, state, result, reason, cid, started, finished, edir in runs],
        )
        connection.executemany(
            "INSERT INTO qa_lanes (lane_id, run_id, job_id, slice, kind, lane_no, scenarios, commit_sha, base_commit, "
            "runner, state, attempt, result, started_at, finished_at) "
            "VALUES (?, ?, 'j', 0, 'head', 1, ?, 'c', 'b', ?, ?, 1, ?, ?, ?)",
            [(f"{rid}-0-1", rid, json.dumps(asked), runner, state, None if res is None else json.dumps(res),
              now - 300, None if res is None else now - 100)
             for rid, runner, state, asked, res in lanes],
        )
    config, job_states, poll_seconds, orch = dashboard_cli.load_config(None, "qa-lane")
    return dashboard_cli.collect(
        db, now=now, evals_dir=evals, refresh_seconds=config.refresh_seconds,
        job_states=job_states, poll_seconds=poll_seconds, orch=orch,
    )


def seed_inbox_briefs(db: Path, evals: Path, now: float) -> tuple[dict, dict]:
    clock = [now]
    queue = SQLiteJobQueue(db, clock=lambda: clock[0])
    StateSchema(state_path=db, connect=queue.connect).initialize()
    tickets = (
        ("201", "stuck", 1, "CI migration check failed twice", None, None, None, ("intake", "building", "stuck")),
        ("202", "waiting-max", 0, None, "build", "9202", INBOX_ACTS_ASKS["9202"][1],
         ("intake", "building", "waiting-max")),
        ("203", "stuck", 1, "Schema migration needs manual check", None, None, None, ("intake", "building", "stuck")),
        ("204", "waiting-max", 0, None, "build", "9204", INBOX_ACTS_ASKS["9204"][1],
         ("intake", "building", "waiting-max")),
    )
    for ticket, _, _, _, _, question_id, _, states in tickets:
        if question_id:
            seed_finished_build(queue, clock, ticket, walked(states, now)["building"], question_id)
    with queue.connect() as connection:
        wait_brief.ensure_table(connection)
        for ticket, state, stuck, reason, paused_action, question_id, question_text, states in tickets:
            at = walked(states, now)
            connection.execute(
                "INSERT INTO tracked_tickets (repo, ticket_id, tracker, tracked_at) VALUES (?, ?, 'github', ?)",
                (REPO, ticket, at["intake"]),
            )
            connection.execute(
                "INSERT INTO ticket_state (repo, ticket_id, gate_count, stuck, workflow_state, review_round, "
                "stuck_reason, paused_action, paused_question_id, paused_question_text) "
                "VALUES (?, ?, 0, ?, ?, 1, ?, ?, ?, ?)",
                (REPO, ticket, stuck, state, reason, paused_action, question_id, question_text),
            )
            connection.executemany(
                "INSERT INTO ticket_transitions (repo, ticket_id, from_state, to_state, at, source) "
                "VALUES (?, ?, ?, ?, ?, 'poller')",
                [(REPO, ticket, before, after, at[after]) for before, after in zip((None, *states), states)],
            )
            wkey = wait_key(
                state,
                {"why": "stuck", "comment_id": None, "detail": reason}
                if stuck
                else {"why": "question", "comment_id": question_id, "detail": None},
            )
            brief = INBOX_BRIEFS_READY.get(ticket)
            connection.execute(
                "INSERT INTO wait_briefs (repo, ticket_id, wait_key, status, input_json, brief_json, "
                "created_at, updated_at) VALUES (?, ?, ?, ?, '{}', ?, ?, ?)",
                (REPO, ticket, wkey, "ready" if brief else "pending",
                 None if brief is None else json.dumps(brief), now - 60, now - 30),
            )
    config, job_states, poll_seconds, orch = dashboard_cli.load_config(None, "qa-lane")
    initial = dashboard_cli.collect(
        db, now=now, evals_dir=evals, refresh_seconds=config.refresh_seconds,
        job_states=job_states, poll_seconds=poll_seconds, orch=orch,
    )
    wkey_204 = wait_key("waiting-max", {"why": "question", "comment_id": "9204", "detail": None})
    with queue.connect() as connection:
        connection.execute(
            "UPDATE wait_briefs SET status = 'ready', brief_json = ?, updated_at = ? "
            "WHERE repo = ? AND ticket_id = '204' AND wait_key = ?",
            (json.dumps(INBOX_BRIEFS_POLLED), now - 10, REPO, wkey_204),
        )
    polled = dashboard_cli.collect(
        db, now=now, evals_dir=evals, refresh_seconds=config.refresh_seconds,
        job_states=job_states, poll_seconds=poll_seconds, orch=orch,
    )
    return initial, polled


class DockerProbe:
    """Answers the poller's `docker info` probe over SSH with one exit code."""

    def __init__(self, exit_code: int):
        self.exit_code = exit_code

    def exchange(self, argv, *, timeout, input=b""):
        return Exchanged(0, (
            f"ORCH-PROOF-BEGIN\nORCH-PROOF-USER claude-bot\nORCH-PROOF-CAP 0 {self.exit_code}\nORCH-PROOF-END\n"
        ).encode(), "")


def seed_inbox_capability(db: Path, evals: Path, now: float) -> tuple[dict, dict]:
    """The snapshots before and after a host qualifies, each following a real probe and claim pass."""
    queue = SQLiteJobQueue(db, clock=lambda: now)
    StateSchema(state_path=db, connect=queue.connect).initialize()
    machines = MachinesConfig(devices=(CAPABILITY_DEVICE,))
    pool = DevicePool(queue, machines)
    for ticket, detail in ((CAPABILITY_HELD, {JOB_CAPABILITIES: {"docker": 1800}}), (CAPABILITY_FREE, {})):
        with queue.connect() as connection:
            connection.execute(
                "INSERT INTO tracked_tickets (repo, ticket_id, tracker, tracked_at) VALUES (?, ?, 'github', ?)",
                (REPO, ticket, now - 60),
            )
            connection.execute(
                "INSERT INTO ticket_state (repo, ticket_id, gate_count, workflow_state) VALUES (?, ?, 0, 'building')",
                (REPO, ticket),
            )
        queue.enqueue(JobRequest(
            repo=REPO, ticket_id=ticket, action="build", recipient="claude", source_comment_id=f"qa-{ticket}",
            timeout_seconds=600, detail=json.dumps(detail),
        ), dedupe_key=f"qa-lane-{ticket}")
    config, job_states, poll_seconds, orch = dashboard_cli.load_config(None, "qa-lane")

    def after_probe(exit_code: int) -> dict:
        measure_host_capabilities(queue.connect, DockerProbe(exit_code), machines, {"docker"}, now)
        while pool.claim("claude") is not None:
            pass
        return dashboard_cli.collect(
            db, now=now, evals_dir=evals, refresh_seconds=config.refresh_seconds,
            job_states=job_states, poll_seconds=poll_seconds, orch=orch,
        )

    return after_probe(1), after_probe(0)


class LinearTracker:
    """Answers the poller's Linear and GitHub reads for one ticket with a trusted go and no pull request."""

    def __init__(self, branch: str):
        self.branch = branch

    def linear(self, url, headers, body, timeout):
        issue = {
            "id": "qa-linear-issue", "identifier": LINEAR_BRANCH_TICKET, "gitBranchName": self.branch,
            "url": f"https://linear.app/qa/issue/{LINEAR_BRANCH_TICKET}", "project": {"id": "qa-linear-project"},
            "comments": {"pageInfo": {"hasNextPage": False}, "nodes": [
                {"id": "qa-linear-go", "body": LINEAR_BRANCH_GO, "createdAt": "2026-12-01T12:00:00Z",
                 "user": {"id": "qa-user"}},
            ]},
        }
        query = json.loads(body)["query"]
        if query.startswith("query FactoryStates"):
            state = {"identifier": LINEAR_BRANCH_TICKET, "branchName": self.branch,
                     "state": {"name": "In Progress", "type": "started"}}
            data = {"issues": {"nodes": [state]}}
        elif query.startswith("query FactoryIssue"):
            data = {"issue": issue}
        else:
            data = {"searchIssues": {"nodes": [issue], "pageInfo": {"hasNextPage": False, "endCursor": None}}}
        return HTTPResult(200, json.dumps({"data": data}))

    def github(self, argv, timeout):
        factory = {"encoding": "base64", "content": base64.b64encode(LINEAR_BRANCH_FACTORY.encode()).decode()}
        return GhResult(0, json.dumps(factory if any("/contents/factory.md" in part for part in argv) else []), "")

    def set_state(self, ticket, state: str) -> None:
        """The dispatcher's state label has no pull request to go on."""


def seed_inbox_linear_branch(db: Path, evals: Path, now: float) -> tuple[dict, dict]:
    """The snapshots before and after Linear's branch name is corrected, each following a real poll."""
    queue = SQLiteJobQueue(db, clock=lambda: now)
    tracker = LinearTracker(LINEAR_BRANCH_BROKEN)
    trusted = {"linear:qa-user": frozenset({"grok-bot"})}
    dispatcher = Dispatcher(
        db, queue, trusted_logins={"linear": trusted}, review_actions=tracker, grok_delivery=tracker,
    )
    source = LivePollSource(
        OrchConfig(
            poll_seconds=60, linear=LinearConfig("QA_LINEAR_KEY"), trusted_linear_users=trusted,
            projects=(Project(REPO, factory_ref="main", linear_project_ids=frozenset({"qa-linear-project"})),),
        ),
        environ={"QA_LINEAR_KEY": "qa-lane"}, gh_runner=tracker.github, linear_transport=tracker.linear,
        error_sink=dispatcher.record_poll_error,
    )
    config, job_states, poll_seconds, orch = dashboard_cli.load_config(None, "qa-lane")

    def after_poll(branch: str) -> dict:
        tracker.branch = branch
        dispatcher.poll_once(source)
        return dashboard_cli.collect(
            db, now=now, evals_dir=evals, refresh_seconds=config.refresh_seconds,
            job_states=job_states, poll_seconds=poll_seconds, orch=orch,
        )

    return after_poll(LINEAR_BRANCH_BROKEN), after_poll(LINEAR_BRANCH_FIXED)


def seed_inbox_acts(db: Path, evals: Path, now: float) -> None:
    seed_inbox_briefs(db, evals, now)
    with sqlite3.connect(db) as connection:
        item_owner.ensure_table(connection)
        item_owner.record_owner(
            connection, repo=REPO, ticket_id=INBOX_ACTS_PASSED, subject=item_owner.WAIT_SUBJECT, owner="driver",
            note=INBOX_ACTS_PASS_NOTE, set_by=AUTH_LOGIN, set_at=now - 20, request_id="qa-lane-pass",
            wake_job_id="qa-lane-pass-wake",
        )


class _Mounted:
    def __init__(self, server, source):
        self.server, self.source = server, source

    def __getattr__(self, name: str):
        return getattr(self.server, name)


def packed(db: Path, evals: Path, pack: Path) -> dict:
    config, job_states, poll_seconds, orch = dashboard_cli.load_config(None, "qa-lane")
    snapshot = dashboard_cli.collect(
        db, now=time.time(), evals_dir=evals, refresh_seconds=config.refresh_seconds,
        job_states=job_states, poll_seconds=poll_seconds, orch=orch,
    )
    return {**snapshot, **json.loads(pack.read_text())}


def evidence_root(run: Path) -> Path:
    return Path(os.path.realpath(run)) / "qa-evidence"


def seed(run: Path, now: float) -> SQLiteJobQueue:
    evals = run / "evals"
    evals.mkdir(parents=True)
    write_weeks(evals, date.today())
    clock = [now]
    queue = SQLiteJobQueue(run / "orch.db", clock=lambda: clock[0])
    seed_tickets(queue, clock, now, write_qa_evidence(evidence_root(run)))
    seed_stuck_run(queue, clock, run, now)
    seed_usage(queue, now)
    for ticket, action, recipient in JOBS:
        request = JobRequest(
            repo=REPO, ticket_id=ticket, action=action,
            recipient=recipient, source_comment_id=f"qa-{ticket}", timeout_seconds=600,
        )
        queue.enqueue(request, dedupe_key=f"qa-lane-{ticket}")
    return queue


def main() -> int:
    run = Path(os.environ.get("QA_LANE_DIR", "/tmp/factory-qa-lane")) / "run"
    port = int(os.environ.get("QA_LANE_PORT", "8787"))
    shutil.rmtree(run, ignore_errors=True)
    db, site, evals = run / "orch.db", run / "site", run / "evals"
    now = time.time()
    seed(run, now)
    spec = importlib.util.spec_from_file_location(
        "factory_dashboard_http", ROOT / "deploy" / "factory-dashboard-http.py"
    )
    http = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(http)
    argv = ["snapshot", "--db", str(db), "--out", str(site), "--evals-dir", str(evals)]
    pack = os.environ.get("QA_LANE_PACK")
    if pack:
        write_snapshot_pages(site, packed(db, evals, Path(pack)))
    elif dashboard_cli.main(argv) != 0:
        return 1
    poll = float(os.environ.get("QA_LANE_POLL_SECONDS", ORDER_POLL_SECONDS))
    server = http.make_server("127.0.0.1", port, site)
    server.evidence = http.DirectEvidence(http.DirectConfig(db=db, factory=ROOT, ttl=0, qa_evidence=evidence_root(run)))
    MountedSite(run / "inbox-order", packed(db, evals, ORDER_PACK), ORDER_PREFIX, poll, order_poll).mount(http, server)
    repos = packed(db, evals, REPOS_PACK)
    MountedSite(run / "inbox-repos", repos, REPOS_PREFIX).mount(http, server)
    MountedSite(run / "inbox-repos-empty", repos, REPOS_EMPTY_PREFIX, poll, repos_empty_poll).mount(http, server)
    for pack, prefix in ((TREE_PACK, TREE_PREFIX), (TREE_EMPTY_PACK, TREE_EMPTY_PREFIX)):
        MountedSite(
            run / prefix.lstrip("/"), packed(db, evals, pack), prefix, refresh_paths=("tickets.html",)
        ).mount(http, server)
    briefs_initial, briefs_polled = seed_inbox_briefs(run / "inbox-briefs.db", evals, now)
    MountedSite(run / "inbox-briefs", briefs_initial, INBOX_BRIEFS_PREFIX, poll, lambda _s: briefs_polled).mount(
        http, server
    )
    held, placed = seed_inbox_capability(run / "inbox-capability.db", evals, now)
    MountedSite(run / "inbox-capability", held, INBOX_CAPABILITY_PREFIX, poll, lambda _s: placed).mount(http, server)
    broken, fixed = seed_inbox_linear_branch(run / "inbox-linear-branch.db", evals, now)
    MountedSite(run / "inbox-linear-branch", broken, INBOX_LINEAR_BRANCH_PREFIX, poll, lambda _s: fixed).mount(
        http, server
    )
    drawer = SessionDrawer(http, run / "session-drawer", now)
    drawer.mount(server)
    InboxActs(http, run / "inbox-acts", evals, now).mount(server)
    ticket_qa = seed_ticket_qa(run / "ticket-qa.db", evals, now)
    MountedSite(
        run / "ticket-qa", ticket_qa, TICKET_QA_PREFIX, refresh_paths=("ticket.html",)
    ).mount(http, server)
    for name, snapshot in seed_report_outcomes(db, run / "report-outcomes", now).items():
        MountedSite(
            run / "report-outcomes" / name / "site", snapshot, f"{REPORT_OUTCOMES_PREFIX}/{name}",
            refresh_paths=("report.html",),
        ).mount(http, server)
    actual_port = server.server_address[1]
    print(f"inbox order: http://127.0.0.1:{actual_port}{ORDER_PREFIX}/inbox.html", flush=True)
    print(f"inbox repos: http://127.0.0.1:{actual_port}{REPOS_PREFIX}/inbox.html", flush=True)
    print(f"inbox repos empty: http://127.0.0.1:{actual_port}{REPOS_EMPTY_PREFIX}/inbox.html", flush=True)
    print(f"tickets tree: http://127.0.0.1:{actual_port}{TREE_PREFIX}/tickets.html", flush=True)
    print(f"tickets tree empty: http://127.0.0.1:{actual_port}{TREE_EMPTY_PREFIX}/tickets.html", flush=True)
    print(f"inbox briefs: http://127.0.0.1:{actual_port}{INBOX_BRIEFS_PREFIX}/inbox.html", flush=True)
    print(f"inbox capability: http://127.0.0.1:{actual_port}{INBOX_CAPABILITY_PREFIX}/inbox.html", flush=True)
    print(f"inbox linear branch: http://127.0.0.1:{actual_port}{INBOX_LINEAR_BRANCH_PREFIX}/inbox.html", flush=True)
    print(f"session drawer: http://127.0.0.1:{actual_port}{DRAWER_PREFIX}/", flush=True)
    print(f"inbox acts: http://127.0.0.1:{actual_port}{INBOX_ACTS_PREFIX}/", flush=True)
    print(" ".join(f"{name}: {job}" for name, job in drawer.jobs.items()), flush=True)
    print(f"session drawer qa run: {drawer.qa_run}", flush=True)
    print(f"session drawer qa blocked: {HELD_BLOCKED_RUN}", flush=True)
    print(" ".join(f"parked #{ticket}: {run}" for ticket, run in drawer.parked.items()), flush=True)
    print(f"ticket qa: http://127.0.0.1:{actual_port}{TICKET_QA_PREFIX}/ticket.html", flush=True)
    print(f"report outcomes: http://127.0.0.1:{actual_port}{REPORT_OUTCOMES_PREFIX}/<cohort>/report.html for "
          + ", ".join(OUTCOME_COHORTS), flush=True)
    print(f"ready: http://127.0.0.1:{actual_port}/", flush=True)
    server.serve_forever()
    return 0


if __name__ == "__main__":
    sys.exit(main())
