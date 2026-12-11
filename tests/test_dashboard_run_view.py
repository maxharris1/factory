from __future__ import annotations

from pathlib import Path

import pytest

from lib.dashboard import render_static_assets, tickets_json
from tests.dashboard_test_support import needs_node, run_harness
from tests.test_dashboard_floor import EVENT_SOURCE
from tests.test_dashboard_story import LIVE_ROW, RUNNING, STORY_HARNESS, STORY_IDS, _live_snapshot, _patched, _query
from tests.test_dashboard_ticket_view import HASH, _with_ids

SIGN_IN = "Read-only view. Sign in with GitHub to watch the live transcript."
NO_SESSION = "Read-only view. The live transcript needs a signed-in session."
NO_STREAM = "No live transcript recorded for this run"

HARNESS = _patched(STORY_HARNESS, [
    ("const steps = [];", "const steps = [];\n" + EVENT_SOURCE),
    ("    } else if (kind === 'record') {",
     "    } else if (kind === 'thread') {\n"
     "      const thread = find(ids.storyview, n => n.attrs.id === 'run-thread');\n"
     "      const button = thread && find(thread, n => n.tagName === 'button');\n"
     "      steps.push({thread: {text: thread ? thread.textContent : null, button: button ? button.textContent : null,\n"
     "        sources: sources.length}});\n"
     "    } else if (kind === 'record') {"),
])
THREAD = ["thread", None]


def _session(**body) -> dict:
    return {"/api/session": {"status": 200, "body": body}}


SIGNED_IN = _session(signed_in=True, login="max", csrf="x")


def _running(snapshot: dict) -> dict:
    return next(r for r in snapshot["running"] if f"{r['repo']}#{r['ticket_id']}" == RUNNING)


def _streamed(snapshot: dict, has_stream: bool) -> dict:
    _running(snapshot)["telemetry"]["has_stream"] = has_stream
    return snapshot


def _threads(tmp_path: Path, snapshot: dict, api: dict | None, where: str = _query(RUNNING),
             actions: list | None = None) -> tuple[list[dict], dict]:
    script = render_static_assets(snapshot)["app.js"]
    out = run_harness(tmp_path, HARNESS, script, snapshot, "story", STORY_IDS, (actions or []) + [THREAD],
                      where, tickets_json(snapshot), api)
    return [step["thread"] for step in out["steps"] if "thread" in step], out


def _no_stream_request(out: dict) -> None:
    assert not [s for s in out["steps"] if "stream" in s], "no EventSource was constructed"
    assert not [u for u in out["asks"] if "/stream" in u], "no fetch reached /api/jobs/*/stream"


@needs_node
@pytest.mark.parametrize(("api", "notice", "button"), [
    (_session(signed_in=False), SIGN_IN, "Sign in with GitHub"),
    ({"/api/session": {"status": 404, "body": {}}}, NO_SESSION, None),
])
def test_a_signed_out_run_view_shows_the_read_only_notice_and_requests_no_stream(
    tmp_path: Path, api: dict, notice: str, button: str | None,
) -> None:
    snapshot = _streamed(_live_snapshot(tmp_path, LIVE_ROW), True)
    (thread,), out = _threads(tmp_path, snapshot, api, actions=[["poll", {}]] * 3)
    assert thread == {"text": notice + (button or ""), "button": button, "sources": 0}
    _no_stream_request(out)


@needs_node
def test_a_running_job_without_a_recorded_stream_says_so_and_opens_no_event_source(tmp_path: Path) -> None:
    snapshot = _streamed(_live_snapshot(tmp_path, LIVE_ROW), False)
    (thread,), out = _threads(tmp_path, snapshot, SIGNED_IN, actions=[["poll", {}]] * 3)
    assert thread == {"text": NO_STREAM, "button": None, "sources": 0}
    _no_stream_request(out)


def _finished_job(snapshot: dict, has_stream: bool) -> str:
    row = _running(_with_ids(snapshot))
    job = next(j for v in row["flow"]["visits"] for j in v.get("jobs") or [] if j.get("finished"))
    job["has_stream"] = has_stream
    return "".join(job["job_parts"])


@needs_node
@pytest.mark.parametrize(("has_stream", "text"), [(False, NO_STREAM), (True, "")])
def test_a_finished_job_shows_the_no_stream_line_unless_it_recorded_one(
    tmp_path: Path, has_stream: bool, text: str,
) -> None:
    snapshot = _live_snapshot(tmp_path, LIVE_ROW)
    job = _finished_job(snapshot, has_stream)
    (thread,), out = _threads(tmp_path, snapshot, SIGNED_IN, HASH + "&job=" + job)
    assert thread == {"text": text, "button": None, "sources": 0}
    _no_stream_request(out)


@needs_node
@pytest.mark.parametrize(("api", "text"), [
    (SIGNED_IN, ""),
    (_session(signed_in=True, login="max", csrf="x", replay=False), NO_STREAM),
])
def test_a_server_without_replay_shows_the_no_stream_line(tmp_path: Path, api: dict, text: str) -> None:
    snapshot = _streamed(_live_snapshot(tmp_path, LIVE_ROW), True)
    (thread,), out = _threads(tmp_path, snapshot, api)
    assert thread == {"text": text, "button": None, "sources": 0}
    _no_stream_request(out)

