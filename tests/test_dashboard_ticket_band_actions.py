from __future__ import annotations

import copy
import re
import time
from pathlib import Path

import pytest

from lib import dashboard_cli
from lib.dashboard import render_pages, render_static_assets, tickets_json
from tests.dashboard_test_support import needs_node, run_harness
from tests.test_dashboard_story import RUNNING, STORY_HARNESS, STORY_IDS, _fixture, _patched, _query, _text
from tests.test_verify_factory_skill import _lane

HELD_ADDRESS = "maxharris1/factory#7"
HEAD_SHA = "a" * 40
MOVED_SHA = "b" * 40

BAND_HARNESS = _patched(STORY_HARNESS, [
    ("    if (path === '/api/settings') steps.push({post: JSON.parse(opts.body), method: opts.method, csrf: opts.headers['X-Factory-CSRF']});\n"
     "    if (path !== '/api/session') asks.push(url);\n"
     "    const answer = (evalsAnswer || {})[path] ||\n"
     "      (path === '/api/session' ? {status: 200, body: {signed_in: true, login: 'max', csrf: 'x'}} : {status: 404, body: {error: 'not-found'}});",
     "    if (opts && opts.method === 'POST') {\n"
     "      steps.push({path, post: JSON.parse(opts.body), method: opts.method, csrf: opts.headers['X-Factory-CSRF']});\n"
     "    }\n"
     "    if (path !== '/api/session') asks.push(url);\n"
     "    const raw = (evalsAnswer || {})[path];\n"
     "    const answer = Array.isArray(raw) ? (raw.length > 1 ? raw.shift() : raw[0]) : (raw ||\n"
     "      (path === '/api/session' ? {status: 200, body: {signed_in: true, login: 'max', csrf: 'x'}} : {status: 404, body: {error: 'not-found'}}));"),
    ("      if (!node) throw new Error('nothing to click: ' + JSON.stringify(arg));\n"
     "      steps.push({click: arg, prevented: fire(node, 'click').defaultPrevented});",
     "      if (!node) throw new Error('nothing to click: ' + JSON.stringify(arg));\n"
     "      if (node.disabled) { steps.push({click: arg, disabled: true}); continue; }\n"
     "      steps.push({click: arg, prevented: fire(node, 'click').defaultPrevented});"),
    ("    } else if (kind === 'settle') {",
     "    } else if (kind === 'type') {\n"
     "      const node = pick(arg.target);\n"
     "      if (!node) throw new Error('nothing to type: ' + JSON.stringify(arg.target));\n"
     "      node.value = arg.text;\n"
     "      fire(node, 'input');\n"
     "    } else if (kind === 'settle') {"),
])


def _held_snapshot(tmp_path: Path) -> dict:
    run = tmp_path / "run"
    lane = _lane()
    queue = lane.seed(run, time.time())
    lane.seed_held_qa(queue, run, time.time())
    config, job_states, poll_seconds, orch = dashboard_cli.load_config(None, "qa-lane")
    snapshot = dashboard_cli.collect(
        run / "orch.db", now=time.time(), evals_dir=run / "evals",
        refresh_seconds=config.refresh_seconds, job_states=job_states, poll_seconds=poll_seconds, orch=orch,
    )
    held = next(row for row in snapshot["tickets"] if row["ticket_id"] == "7")
    assert "".join(held["asked_head_parts"]) == lane.HELD_HEAD
    held["asked_head_parts"] = [HEAD_SHA]
    return snapshot


def _run_band(
    tmp_path: Path, snapshot: dict, query: str, actions: list | None = None, api: dict | None = None
) -> dict:
    assert 'data-page="story"' in render_pages(snapshot)["ticket.html"]
    script = render_static_assets(snapshot)["app.js"]
    out = run_harness(tmp_path, BAND_HARNESS, script, snapshot, "story", STORY_IDS, actions or [],
                      query, tickets_json(snapshot), api)
    assert out["tickets"] >= 1
    return out


def _band_html(markup: str) -> str:
    return markup.split('<section class="tk-view"', 1)[0]


def _next_panel(markup: str) -> tuple[bool, str]:
    band = _band_html(markup)
    match = re.search(r'<section class="jd-panel[^"]*" data-sec="next"( hidden)?>(.*?)</section>', band, re.S)
    assert match, band
    return match.group(1) is None, match.group(2)


def _row_whens(panel_html: str) -> list[str]:
    return [_text(m) for m in re.findall(r'<span class="tb-next-when">(.*?)</span>', panel_html, re.S)]


def _buttons(panel_html: str) -> list[tuple[str, str]]:
    rows = panel_html.split('<div class="tb-controls">', 1)[0]
    return [(a, _text(label)) for a, label in re.findall(r"<button([^>]*)>(.*?)</button>", rows, re.S)]


def _any_control(panel_html: str) -> list[str]:
    return re.findall(r"<(?:button|summary|textarea|input)\b[^>]*>", panel_html)


@needs_node
def test_waiting_sentence_is_clickable_and_opens_action_rows_with_no_card_grid(tmp_path: Path) -> None:
    snap = _held_snapshot(tmp_path)
    closed = _run_band(tmp_path / "closed", snap, _query(HELD_ADDRESS))["html"]["storyview"]
    band_closed = _band_html(closed)
    say = re.search(
        r'<button class="tb-say tb-wait" type="button" data-band="next" aria-expanded="(\w+)">(.*?)</button>',
        band_closed, re.S)
    assert say, band_closed
    assert say.group(1) == "false" and _text(say.group(2)).startswith("Waiting on you")
    assert "what can happen next" in band_closed and "your call" in band_closed
    assert not _next_panel(closed)[0]

    opened = _run_band(tmp_path / "opened", snap, _query(HELD_ADDRESS), [["click", {"cls": "tb-wait"}]])["html"]["storyview"]
    band_open = _band_html(opened)
    assert 'class="tb-say tb-wait" type="button" data-band="next" aria-expanded="true"' in band_open
    assert 'class="tb-fact tb-toggle" data-band="next" type="button" aria-expanded="true"' in band_open
    is_open, panel = _next_panel(opened)
    assert is_open and 'class="jd-next"' not in panel and 'class="tb-next"' in panel
    whens = _row_whens(panel)
    assert whens and all(w.startswith("If ") for w in whens), whens
    assert [label for _, label in _buttons(panel)] == ["Merge OK", "Request changes…", "Re-run QA", "Close", "Hand off"]


@needs_node
def test_signed_out_shows_rows_and_no_buttons(tmp_path: Path) -> None:
    snap = _with_factory_hold(_held_snapshot(tmp_path))
    out = _run_band(tmp_path, snap, _query(HELD_ADDRESS), [["click", {"cls": "tb-wait"}]],
                    api={"/api/session": {"status": 200, "body": {"signed_in": False}}})["html"]["storyview"]
    is_open, panel = _next_panel(out)
    whens = _row_whens(panel)
    assert is_open and whens and all(w.startswith("If ") for w in whens), whens
    assert _any_control(panel) == []


@needs_node
def test_merge_ok_reads_head_posts_act_and_resets_when_wait_clears(tmp_path: Path) -> None:
    snap = _held_snapshot(tmp_path)
    cleared = copy.deepcopy(snap["tickets"])
    for row in cleared:
        if row["ticket_id"] == "7":
            row.update({"wait": None, "actions": [], "state": "merge-queue"})
    acts = [["click", {"cls": "tb-wait"}], ["settle", None], ["click", {"button": "Merge OK"}], ["settle", None]]
    posted = {"status": 200, "body": {"url": "https://github.com/maxharris1/factory/pull/7#issuecomment-1"}}
    out = _run_band(tmp_path / "act", snap, _query(HELD_ADDRESS), acts, api={
        "/api/head": [{"status": 200, "body": {"head": HEAD_SHA}}, {"status": 200, "body": {"head": MOVED_SHA}}],
        "/api/act": posted})
    posts = [s for s in out["steps"] if "post" in s]
    assert [p["path"] for p in posts] == ["/api/head", "/api/act"]
    assert posts[0]["post"] == {"repo": "maxharris1/factory", "pr": 7}
    assert posts[1]["post"] == {"repo": "maxharris1/factory", "ticket_id": "7", "action": "ok",
                                "expect_state": "awaiting-ok", "expect_why": "visual-qa-review", "head": HEAD_SHA}
    _, panel = _next_panel(out["html"]["storyview"])
    assert f"Your answer is tied to head {HEAD_SHA[:12]}." in panel
    assert "Posted. The factory acts on its next poll" in panel
    assert posted["body"]["url"] in panel

    after_poll = _run_band(tmp_path / "poll", snap, _query(HELD_ADDRESS), [*acts, ["poll", {"tickets": cleared}]],
                           api={"/api/head": {"status": 200, "body": {"head": HEAD_SHA}}, "/api/act": posted})
    _, panel_after = _next_panel(after_poll["html"]["storyview"])
    assert "Posted. The factory acts on its next poll" not in panel_after and _buttons(panel_after) == []


@needs_node
def test_request_changes_requires_words_and_posts_with_head(tmp_path: Path) -> None:
    snap = _held_snapshot(tmp_path)
    out = _run_band(tmp_path, snap, _query(HELD_ADDRESS), [
        ["click", {"cls": "tb-wait"}], ["settle", None], ["click", {"button": "Request changes…"}],
        ["click", {"button": "Send"}], ["type", {"target": {"cls": "tb-ask-box"}, "text": "Fix the spacing on the footer."}],
        ["click", {"button": "Send"}], ["settle", None],
    ], api={"/api/head": {"status": 200, "body": {"head": HEAD_SHA}},
            "/api/act": {"status": 200, "body": {"url": "https://github.com/maxharris1/factory/pull/7#issuecomment-2"}}})
    assert any(s.get("click") == {"button": "Send"} and s.get("disabled") for s in out["steps"])
    posts = [s for s in out["steps"] if "post" in s]
    assert [p["path"] for p in posts] == ["/api/head", "/api/act"]
    assert posts[1]["post"]["action"] == "request-changes" and posts[1]["post"]["head"] == HEAD_SHA
    assert posts[1]["post"]["words"] == "Fix the spacing on the footer."
    _, panel = _next_panel(out["html"]["storyview"])
    assert "tb-ask-box" not in panel and "Posted. The factory acts on its next poll" in panel


@needs_node
def test_visual_qa_band_reads_qa_run_head_and_offers_the_new_one_on_head_changed(tmp_path: Path) -> None:
    snap = _held_snapshot(tmp_path)
    ticket = next(row for row in snap["tickets"] if row["ticket_id"] == "7")
    run_id = "".join(ticket["visual_qa"]["run"])
    out = _run_band(tmp_path, snap, _query(HELD_ADDRESS), [
        ["click", {"cls": "tb-wait"}], ["settle", None], ["click", {"button": "Re-run QA"}], ["settle", None],
        ["click", {"button": "Merge OK"}], ["click", {"button": "Request changes…"}],
        ["click", {"button": "Re-run QA"}], ["settle", None],
        ["click", {"button": f"Answer for {MOVED_SHA[:7]}"}], ["click", {"button": "Re-run QA"}], ["settle", None],
    ], api={
        "/api/session": {"status": 200, "body": {"signed_in": True, "login": "max", "csrf": "x", "qa_detail": True}},
        f"/api/qa/runs/{run_id}": {"status": 200, "body": {"run_id": run_id, "state": "reported",
                                                           "head_parts": [HEAD_SHA[:20], HEAD_SHA[20:]]}},
        "/api/head": {"status": 200, "body": {"head": MOVED_SHA}},
        "/api/act": [{"status": 409, "body": {"error": "head-changed", "head": MOVED_SHA}},
                     {"status": 200, "body": {"url": "https://github.com/maxharris1/factory/pull/7#issuecomment-3"}}],
    })
    posts = [s for s in out["steps"] if "post" in s]
    assert [(p["path"], p["post"]["head"]) for p in posts] == [("/api/act", HEAD_SHA), ("/api/act", MOVED_SHA)]
    assert "/api/head" not in out["asks"]
    _, panel = _next_panel(out["html"]["storyview"])
    assert "Reload" not in panel and "Posted. The factory acts on its next poll" in panel
    for label in ("Merge OK", "Request changes…", "Re-run QA"):
        assert any(s.get("click") == {"button": label} and s.get("disabled") for s in out["steps"]), label


@needs_node
def test_a_push_while_words_are_typed_on_the_ticket_page_keeps_them(tmp_path: Path) -> None:
    snap = _held_snapshot(tmp_path)
    run_id = "".join(next(row for row in snap["tickets"] if row["ticket_id"] == "7")["visual_qa"]["run"])
    send = ["click", {"button": "Send"}]
    out = _run_band(tmp_path, snap, _query(HELD_ADDRESS), [
        ["click", {"cls": "tb-wait"}], ["settle", None], ["click", {"button": "Request changes…"}],
        ["type", {"target": {"cls": "tb-ask-box"}, "text": "Fix the footer."}], send, ["settle", None],
        send, ["click", {"button": "Cancel"}], ["click", {"button": f"Answer for {MOVED_SHA[:7]}"}],
        ["click", {"button": "Request changes…"}], send, ["settle", None],
    ], api={
        "/api/session": {"status": 200, "body": {"signed_in": True, "login": "max", "csrf": "x", "qa_detail": True}},
        f"/api/qa/runs/{run_id}": {"status": 200, "body": {"run_id": run_id, "state": "reported",
                                                           "head_parts": [HEAD_SHA[:20], HEAD_SHA[20:]]}},
        "/api/act": [{"status": 409, "body": {"error": "head-changed", "head": MOVED_SHA}},
                     {"status": 200, "body": {}}],
    })
    posts = [s["post"] for s in out["steps"] if "post" in s]
    assert [(post["head"], post["words"]) for post in posts] == [(HEAD_SHA, "Fix the footer."),
                                                                  (MOVED_SHA, "Fix the footer.")]
    off = [s["click"]["button"] for s in out["steps"] if s.get("disabled")]
    assert off == ["Send"], "Send waits for the new commit, and Cancel works"


@needs_node
@pytest.mark.parametrize("explicit", [False, True], ids=["watch", "selected"])
def test_only_an_explicit_qa_selection_changes_the_held_band_head(tmp_path: Path, explicit: bool) -> None:
    snap = _held_snapshot(tmp_path)
    lane = _lane()
    active, held = lane.DRAWER_QA_CHECKPOINT_RUN, lane.HELD_QA_RUN
    address = "#t=maxharris1%2Ffactory%237" + (f"&qa={active}" if explicit else "")
    out = _run_band(tmp_path, snap, address, [
        ["settle", None], ["click", {"cls": "tb-wait"}], ["settle", None],
        *([["click", {"button": f"Answer for {MOVED_SHA[:7]}"}]] if explicit else []),
        ["click", {"attr": {"data-band-act": "rerun-qa"}}], ["settle", None],
    ], api={
        "/api/session": {"status": 200, "body": {"signed_in": True, "login": "max", "csrf": "x", "qa_detail": True}},
        f"/api/qa/runs/{active}": {"status": 200, "body": {"run_id": active, "state": "running",
                                                           "head_parts": [MOVED_SHA[:20], MOVED_SHA[20:]]}},
        f"/api/qa/runs/{held}": {"status": 200, "body": {"run_id": held, "state": "reported",
                                                         "head_parts": [HEAD_SHA[:20], HEAD_SHA[20:]]}},
    })
    assert f"/api/qa/runs/{active}" in out["asks"]
    heads = [s["post"]["head"] for s in out["steps"] if s.get("path") == "/api/act"]
    assert heads == [MOVED_SHA if explicit else HEAD_SHA]


@needs_node
def test_non_qa_awaiting_ok_requires_review_after_head_changed(tmp_path: Path) -> None:
    snap = _held_snapshot(tmp_path)
    for row in snap["tickets"]:
        if row["ticket_id"] == "7":
            row.update({"wait": {"why": "awaiting-ok"}, "actions": ["ok", "close"]})
    out = _run_band(tmp_path, snap, _query(HELD_ADDRESS), [
        ["click", {"cls": "tb-wait"}], ["settle", None], ["click", {"button": "Merge OK"}], ["settle", None],
        ["click", {"button": "Merge OK"}], ["click", {"button": f"Answer for {MOVED_SHA[:7]}"}],
        ["click", {"button": "Merge OK"}], ["settle", None],
    ], api={
        "/api/head": {"status": 200, "body": {"head": HEAD_SHA}},
        "/api/act": [{"status": 409, "body": {"error": "head-changed", "head": MOVED_SHA}},
                     {"status": 200, "body": {"url": "https://github.com/maxharris1/factory/pull/7#issuecomment-3"}}],
    })
    posts = [s for s in out["steps"] if "post" in s]
    assert [p["path"] for p in posts] == ["/api/head", "/api/act", "/api/act"]
    assert [posts[1]["post"]["head"], posts[2]["post"]["head"]] == [HEAD_SHA, MOVED_SHA]
    assert {"click": {"button": "Merge OK"}, "disabled": True} in out["steps"]
    _, panel = _next_panel(out["html"]["storyview"])
    assert f"Your answer is tied to head {MOVED_SHA[:12]}." in panel
    assert "Posted. The factory acts on its next poll" in panel


@needs_node
def test_not_approver_refusal_shows_message_and_drops_buttons(tmp_path: Path) -> None:
    snap = _with_factory_hold(_held_snapshot(tmp_path))
    out = _run_band(tmp_path, snap, _query(HELD_ADDRESS),
                    [["click", {"cls": "tb-wait"}], ["click", {"button": "Close"}], ["settle", None]],
                    api={"/api/act": {"status": 403, "body": {"error": "not-approver"}}})
    _, panel = _next_panel(out["html"]["storyview"])
    assert "Only the factory's approver can act from the dashboard. Nothing was posted." in _text(panel)
    assert _any_control(panel) == [] and _row_whens(panel)


@needs_node
def test_session_ended_refusal_signs_out_and_leaves_only_the_sign_in_button(tmp_path: Path) -> None:
    snap = _with_factory_hold(_held_snapshot(tmp_path))
    out = _run_band(tmp_path, snap, _query(HELD_ADDRESS),
                    [["click", {"cls": "tb-wait"}], ["click", {"button": "Close"}], ["settle", None]],
                    api={"/api/act": {"status": 401, "body": {"error": "no-session"}}})
    _, panel = _next_panel(out["html"]["storyview"])
    assert "Your GitHub sign-in has ended." in _text(panel)
    assert _controls(panel) == ["Sign in with GitHub"] and _row_whens(panel)


@needs_node
def test_a_head_read_github_refuses_twice_keeps_the_page_signed_in_and_offers_a_sign_in(tmp_path: Path) -> None:
    snap = _with_factory_hold(_held_snapshot(tmp_path))
    refused = {"status": 502, "body": {"error": "github", "github_status": 401}}
    out = _run_band(tmp_path, snap, _query(HELD_ADDRESS),
                    [["click", {"cls": "tb-wait"}], ["settle", None], ["poll", {}], ["settle", None],
                     ["click", {"button": "Merge OK"}], ["click", {"button": "Close"}]],
                    api={"/api/head": refused, "/api/label/state": refused})
    _, panel = _next_panel(out["html"]["storyview"])
    text = _text(panel)
    assert "GitHub needs a new sign-in before you can answer from here." in text
    assert "GitHub needs a new sign-in before the hold can be read." in text
    assert "Sign in with GitHub" in text and "Nothing was posted" not in text and "then send" not in text
    for label in ("Merge OK", "Close"):
        assert {"click": {"button": label}, "disabled": True} in out["steps"]
    assert out["asks"].count("/api/head") == out["asks"].count("/api/label/state") == 1


@needs_node
def test_non_waiting_ticket_keeps_span_sentence_and_renders_rows_without_buttons(tmp_path: Path) -> None:
    snap = _fixture(tmp_path)
    out = _run_band(tmp_path, snap, _query(RUNNING), [["click", {"attr": {"data-band": "next"}}]])["html"]["storyview"]
    assert '<span class="tb-say">' in _band_html(out)
    is_open, panel = _next_panel(out)
    whens = _row_whens(panel)
    assert is_open and 'class="jd-next"' not in panel and whens and all(w.startswith("If ") for w in whens), whens
    assert _buttons(panel) == [] and any(to in panel for to in ("ship", "fixing"))


def _controls(markup: str) -> list[str]:
    return sorted(_text(label) for label in re.findall(r"<(?:button|summary)[^>]*>(.*?)</(?:button|summary)>", markup, re.S))


def _band_controls(markup: str) -> list[str]:
    _, panel = _next_panel(markup)
    band = panel.split('<div class="tb-controls">', 1)
    return _controls(band[1]) if len(band) > 1 else []


def _with_factory_hold(snap: dict) -> dict:
    snap["projects"] = [{"repo": "maxharris1/factory", "status": "ok", "tracker": "github", "hold": {
        "label": "factory:hold", "label_hash": "a1b2c3d4e5f60718"}}]
    return snap


@needs_node
@pytest.mark.parametrize("signed_in", [True, False])
@pytest.mark.parametrize(("ticket", "state", "stop"), [("4", "fixing", True), ("6", "stuck", False),
                                                       ("7", "awaiting-ok", False)])
def test_next_section_offers_the_band_controls_without_a_hero(
    tmp_path: Path, ticket: str, state: str, stop: bool, signed_in: bool
) -> None:
    snap = _with_factory_hold(_held_snapshot(tmp_path))
    assert next(t for t in snap["tickets"] if t["ticket_id"] == ticket)["state"] == state
    session = {"signed_in": True, "login": "max", "csrf": "x"} if signed_in else {"signed_in": False}
    out = _run_band(tmp_path / "run", snap, _query(f"maxharris1/factory#{ticket}"),
                    [["click", {"attr": {"data-band": "next"}}], ["settle", None]],
                    api={"/api/session": {"status": 200, "body": session},
                         "/api/label/state": {"status": 200, "body": {"on": False, "label": "factory:hold"}}})
    markup = out["html"]["storyview"]
    assert 'class="jd-hero"' not in markup
    band = _band_controls(markup)
    if not signed_in:
        assert band == [] and _any_control(_next_panel(markup)[1]) == []
        return
    assert f"Comment on PR #{ticket}…" in band and "Hold" in " ".join(band)
    assert ("Stop this job" in band) == stop


@needs_node
def test_stop_from_the_next_section_asks_to_confirm_there(tmp_path: Path) -> None:
    snap = _held_snapshot(tmp_path)
    out = _run_band(tmp_path, snap, _query("maxharris1/factory#4"),
                    [["click", {"attr": {"data-band": "next"}}], ["click", {"button": "Stop this job"}]])
    is_open, panel = _next_panel(out["html"]["storyview"])
    assert is_open and "Stop this job?" in _text(panel) and [s for s in out["steps"] if "post" in s] == []


@needs_node
def test_next_section_omits_stop_when_run_header_steers_the_live_job(tmp_path: Path) -> None:
    snap = _with_factory_hold(_held_snapshot(tmp_path))
    session = {"signed_in": True, "login": "max", "csrf": "x", "steer": True}
    out = _run_band(tmp_path, snap, _query("maxharris1/factory#4"),
                    [["click", {"attr": {"data-band": "next"}}], ["settle", None]],
                    api={"/api/session": {"status": 200, "body": session},
                         "/api/label/state": {"status": 200, "body": {"on": False, "label": "factory:hold"}}})
    band = _band_controls(out["html"]["storyview"])
    assert "Stop this job" not in band
    assert "Comment on PR #4…" in band and "Hold" in " ".join(band)
