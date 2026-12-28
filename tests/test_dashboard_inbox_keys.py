"""Keyboard triage on the Inbox and its one-tap twins on a phone (#3265)."""

from __future__ import annotations

import re
from pathlib import Path

from lib.dashboard import render_pages, render_static_assets
from lib.dashboard_pages import inbox
from tests.dashboard_test_support import needs_node, run_harness
from tests.test_dashboard_inbox import (  # noqa: F401
    ACT_URL,
    COMMENT_URL,
    DRIVER_TAB,
    INBOX_HARNESS,
    NOTE_BAR,
    PASS_URL,
    PICK,
    POSTS,
    SESSION,
    SIGNED_OUT,
    SINGLE_CHOICE_Q,
    _ask,
    _groups,
    _row,
    _waiting,
    _with_flags,
    _with_rows,
    seeded,
)

KEYS_HARNESS = INBOX_HARNESS.replace(
    "  scrollIntoView() {}\n",
    "  scrollIntoView() {}\n"
    "  click() { if (!this.disabled && !this.hasAttribute('disabled')) fire(this, 'click'); }\n"
    "  querySelectorAll(selector) {\n"
    "    const one = (n, part) => { const [tag, ...cls] = part.split('.');\n"
    "      return (!tag || n.tagName === tag) && cls.every(c => n.className.split(' ').includes(c)); };\n"
    "    const hit = (n, parts) => { if (!one(n, parts[parts.length - 1])) return false;\n"
    "      let at = parts.length - 2;\n"
    "      for (let p = n.parentNode; p && at >= 0 && p !== this.parentNode; p = p.parentNode) if (one(p, parts[at])) at -= 1;\n"
    "      return at < 0; };\n"
    "    const alts = selector.split(',').map(s => s.trim().split(/\\s+/));\n"
    "    const out = [];\n"
    "    const walk = n => { n.children.forEach(c => { if (alts.some(parts => hit(c, parts))) out.push(c); walk(c); }); };\n"
    "    walk(this);\n"
    "    return out; }\n",
).replace(
    "    } else if (kind === 'posted') {",
    "    } else if (kind === 'chord') {\n"
    "      steps.push({chord: arg, prevented: fire(body, 'keydown', arg).defaultPrevented});\n"
    "    } else if (kind === 'phone') {\n"
    "      global.matchMedia = q => ({matches: /max-width/.test(q)});\n"
    "    } else if (kind === 'current') {\n"
    "      const row = find(body, n => n.tagName === 'li' && n.attrs['aria-current'] === 'true');\n"
    "      steps.push({current: row ? row.attrs['data-key'] : null});\n"
    "    } else if (kind === 'posted') {",
)
assert KEYS_HARNESS.count("querySelectorAll(selector)") == 1 and KEYS_HARNESS.count("kind === 'chord'") == 1

CURRENT = ["current", None]
SETTLE = ["settle", None]
ROW_1 = "acme/app#W-1"
ROW_2 = "acme/app#W-2"


def _run(tmp_path: Path, snapshot: dict, api: dict, steps: list, ids: list[str] | None = None) -> dict:
    return run_harness(tmp_path, KEYS_HARNESS, render_static_assets(snapshot)["app.js"], snapshot, "inbox",
                       ids or ["in-owners", "in-list", "in-card", "in-toast", "in-driver"], [SETTLE] + steps,
                       evals=api)


def _currents(out: dict) -> list[str | None]:
    return [step["current"] for step in out["steps"] if "current" in step]


def _keys(out: dict) -> list[bool]:
    return [step["prevented"] for step in out["steps"] if "key" in step or "keyon" in step or "chord" in step]


def _key(key: str) -> list:
    return [["key", key], SETTLE, CURRENT]


def _two_questions(seeded: dict) -> dict:
    template = seeded["tickets"][0]
    return _with_flags(_with_rows(seeded, [
        _waiting(template, "question", actions=("answer", "close"), ticket_id="W-1"),
        _waiting(template, "question", actions=("answer", "close"), ticket_id="W-2"),
    ]), [])


@needs_node
def test_j_and_k_walk_the_visible_rows_and_stop_at_the_ends(tmp_path: Path, seeded: dict) -> None:
    template = seeded["tickets"][0]
    snapshot = _with_rows(seeded, [
        _row(template, "1", "question", repo="acme/app", age=30),
        _row(template, "2", "stuck", repo="acme/app", age=20),
        _row(template, "3", "question", repo="other/app", age=15),
        _row(template, "4", "plan-size", repo="acme/app", age=10),
    ])
    order = [key for _, _, keys in _groups(render_pages(snapshot)["inbox.html"]) for key in keys]
    assert len(order) == 4 and len(_groups(render_pages(snapshot)["inbox.html"])) == 3
    walk = ["j", "j", "j", "j", "j", "k", "k"]
    out = _run(tmp_path / "walk", snapshot, SIGNED_OUT, [step for key in walk for step in _key(key)])
    assert _currents(out) == [order[0], order[1], order[2], order[3], order[3], order[2], order[1]]
    assert _keys(out) == [True] * len(walk)
    assert out["posts"] == []

    from_end = _run(tmp_path / "k-first", snapshot, SIGNED_OUT, _key("k"))
    assert _currents(from_end) == [order[3]]

    acme = [key for key in order if key.startswith("acme/app#")]
    chipped = _run(tmp_path / "chip", snapshot, SIGNED_OUT,
                   [["press", ["data-repo", "acme/app"]], SETTLE] + _key("j") + _key("j") + _key("j") + _key("j"))
    assert _currents(chipped) == [acme[0], acme[1], acme[2], acme[2]]


@needs_node
def test_a_digit_clicks_the_cards_nth_control_with_choices_first(tmp_path: Path, seeded: dict) -> None:
    snapshot = _with_rows(seeded, [_waiting(seeded["tickets"][0], "question", actions=("answer", "close"))])
    api = SESSION | _ask(SINGLE_CHOICE_Q) | POSTS
    picked = [PICK, SETTLE]

    answer = _run(tmp_path / "two", snapshot, api, picked + [["key", "2"], SETTLE, ["acted", None],
                                                              ["snap", ["in-toast"]], ["button", "Send now"], SETTLE])
    toast = next(step["snap"]["in-toast"] for step in answer["steps"] if "snap" in step)
    assert "Answer on app#W-1 (PR #7) sends in 5 seconds." in toast
    assert [step["acted"] for step in answer["steps"] if "acted" in step] == [0]
    assert [post["body"]["words"] for post in answer["posts"] if post["url"] == ACT_URL] == [
        "**Question**\nWhich store?\n\n**Answer**\npostgres"]
    assert _keys(answer) == [True]

    close = _run(tmp_path / "four", snapshot, api, picked + [["key", "4"], SETTLE, ["button", "Send now"], SETTLE])
    assert [post["body"]["action"] for post in close["posts"] if post["url"] == ACT_URL] == ["close"]

    nothing = _run(tmp_path / "nine", snapshot, api, picked + [["key", "9"], SETTLE, ["timers", None]])
    assert [post for post in nothing["posts"] if post["url"] == ACT_URL] == []
    assert nothing["text"]["in-toast"] == ""

    held = SESSION | _ask(SINGLE_CHOICE_Q) | {ACT_URL: {"status": 201, "body": {"url": COMMENT_URL}, "hold": True}}
    locked = _run(tmp_path / "locked", snapshot, held, picked + [
        ["key", "2"], SETTLE, ["button", "Send now"], ["key", "1"], SETTLE, ["acted", None], ["release", None]])
    assert [step["acted"] for step in locked["steps"] if "acted" in step] == [1]
    assert [post["body"]["words"] for post in locked["posts"] if post["url"] == ACT_URL] == [
        "**Question**\nWhich store?\n\n**Answer**\npostgres"]


@needs_node
def test_a_held_digit_acts_on_one_ticket_only(tmp_path: Path, seeded: dict) -> None:
    template = seeded["tickets"][0]
    snapshot = _with_flags(_with_rows(seeded, [
        _waiting(template, "stuck", comment_id=None, actions=("retry", "close"), ticket_id=f"W-{n}") for n in (1, 2, 3)
    ]), [])
    held = [step for _ in range(4) for step in (["chord", {"key": "1", "repeat": True}], SETTLE)]
    out = _run(tmp_path, snapshot, SESSION | POSTS, [PICK, SETTLE, ["key", "1"], SETTLE, *held, CURRENT,
                                                     ["button", "Send now"], SETTLE])
    assert [(post["body"]["ticket_id"], post["body"]["action"]) for post in out["posts"]] == [("W-1", "retry")]
    assert _keys(out) == [True] * 5
    assert _currents(out) == [ROW_2]


@needs_node
def test_a_held_d_passes_once_even_when_the_pass_is_refused(tmp_path: Path, seeded: dict) -> None:
    snapshot = _with_flags(_with_rows(seeded, [
        _waiting(seeded["tickets"][0], "question", actions=("answer", "close"))]), [])
    api = SESSION | _ask(SINGLE_CHOICE_Q) | {PASS_URL: {"status": 429, "body": {"error": "busy"}}}
    held = [step for _ in range(3) for step in (["chord", {"key": "d", "repeat": True}], SETTLE)]
    out = _run(tmp_path, snapshot, api, [PICK, SETTLE, ["key", "d"], SETTLE, *held, ["posted", None], ["key", "d"], SETTLE])
    assert {"posted": 1} in out["steps"]
    assert len(out["posts"]) == 2


@needs_node
def test_a_held_j_still_walks_the_rows(tmp_path: Path, seeded: dict) -> None:
    out = _run(tmp_path, _two_questions(seeded), SIGNED_OUT, [
        ["key", "j"], SETTLE, CURRENT, ["chord", {"key": "j", "repeat": True}], SETTLE, CURRENT])
    assert _currents(out) == [ROW_1, ROW_2]


@needs_node
def test_s_moves_on_without_changing_any_state(tmp_path: Path, seeded: dict) -> None:
    out = _run(tmp_path, _two_questions(seeded), SESSION | _ask(SINGLE_CHOICE_Q) | POSTS, [
        PICK, SETTLE, ["focus", NOTE_BAR], ["type", "keep this"], *_key("s"), ["card", None],
        *_key("s"), *_key("k"), ["focus", NOTE_BAR], ["value", None], ["timers", None]])
    assert _currents(out) == [ROW_2, ROW_1, ROW_1]
    assert out["posts"] == []
    assert out["text"]["in-toast"] == ""
    assert [step["value"] for step in out["steps"] if "value" in step] == ["keep this"]
    assert "title question" in next(step["card"] for step in out["steps"] if "card" in step)


@needs_node
def test_d_passes_the_row_to_the_driver_with_the_note_bar_text(tmp_path: Path, seeded: dict) -> None:
    question = _waiting(seeded["tickets"][0], "question", actions=("answer", "close"))
    snapshot = _with_flags(_with_rows(seeded, [question]), [])
    api = SESSION | _ask(SINGLE_CHOICE_Q) | {PASS_URL: {"status": 202, "body": {"id": "pass-d"}}}
    out = _run(tmp_path / "in", snapshot, api, [PICK, SETTLE, ["focus", NOTE_BAR], ["type", "hold the merge"],
                                                ["key", "d"], SETTLE])
    assert [post["body"] for post in out["posts"] if post["url"] == PASS_URL] == [{
        "target": "owner", "op": "pass", "repo": "acme/app", "ticket_id": "W-1", "subject": "wait",
        "expect": {"state": "waiting-max", "why": "question", "comment_id": "C1"}, "note": "hold the merge"}]

    signed_out = _run(tmp_path / "out", snapshot, SIGNED_OUT | _ask(SINGLE_CHOICE_Q), [PICK, SETTLE, ["key", "d"],
                                                                                         SETTLE])
    assert signed_out["posts"] == []

    driven = dict(question, owner={"who": "driver", "note": "hold"})
    driver = _with_flags(_with_rows(seeded, [driven]), [])
    on_driver = _run(tmp_path / "driver", driver, api, [DRIVER_TAB, SETTLE, PICK, SETTLE, CURRENT, ["key", "d"],
                                                        SETTLE])
    assert _currents(on_driver) == [ROW_1]
    assert on_driver["posts"] == []


@needs_node
def test_keys_are_ignored_in_a_text_field_and_with_a_modifier(tmp_path: Path, seeded: dict) -> None:
    out = _run(tmp_path, _two_questions(seeded), SESSION | _ask(SINGLE_CHOICE_Q) | POSTS, [
        PICK, SETTLE, ["focus", NOTE_BAR],
        ["keyon", "j"], ["keyon", "s"], ["keyon", "d"], ["keyon", "2"], SETTLE, CURRENT,
        ["chord", {"key": "j", "ctrlKey": True}], ["chord", {"key": "j", "metaKey": True}], SETTLE, CURRENT,
        *_key("j")])
    assert _keys(out) == [False] * 6 + [True]
    assert _currents(out) == [ROW_1, ROW_1, ROW_2]
    assert out["posts"] == []


@needs_node
def test_a_phone_has_a_tap_for_every_key_and_skip_moves_on(tmp_path: Path, seeded: dict) -> None:
    snapshot = _two_questions(seeded)
    out = _run(tmp_path / "in", snapshot, SESSION | _ask(SINGLE_CHOICE_Q) | POSTS, [
        ["phone", None], PICK, SETTLE, CURRENT, ["snap", ["in-card"]], ["button", "Skip"], SETTLE, CURRENT])
    card = next(step["snap"]["in-card"] for step in out["steps"] if "snap" in step)
    for control in ('class="in-q-choice"', 'class="in-opt" type="button" data-act="close"',
                    '>Let the driver decide</button>', '<button class="in-skip" type="button">Skip</button>'):
        assert control in card
    assert _currents(out) == [ROW_1, ROW_2]
    assert out["posts"] == []

    signed_out = _run(tmp_path / "out", snapshot, SIGNED_OUT | _ask(SINGLE_CHOICE_Q), [
        ["phone", None], PICK, SETTLE, ["button", "Skip"], SETTLE, CURRENT])
    assert _currents(signed_out) == [ROW_2]

    phone = inbox.CSS[inbox.CSS.index("@media (max-width:600px)"):]
    hidden = re.findall(r"([^{}]*)\{display:none\}", phone)
    assert hidden and not any(".in-skip" in rule for rule in hidden)
    assert ".in-skip" in phone
