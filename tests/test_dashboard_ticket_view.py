from __future__ import annotations

import copy
from pathlib import Path

from lib.dashboard import render_pages, render_static_assets, tickets_json
from tests.dashboard_test_support import needs_node, run_harness
from tests.test_dashboard_story import (
    LIVE_ROW,
    RUNNING,
    STORY_HARNESS,
    STORY_IDS,
    _live_snapshot,
    _patched,
    _query,
)

DETACH_HARNESS = _patched(STORY_HARNESS, [
    ("  removeChild(child) { this.children = this.children.filter(c => c !== child); child.parentNode = null; return child; }",
     "  removeChild(child) { this.children = this.children.filter(c => c !== child); child.parentNode = null; settle(); return child; }"),
    ("    this.children = kids; kids.forEach(c => { c.parentNode = this; }); this._text = ''; }",
     "    this.children = kids; kids.forEach(c => { c.parentNode = this; }); this._text = ''; settle(); }"),
    ("const steps = [];",
     "const steps = [];\n"
     "let marked = null, detaches = 0, blurs = 0, ready = false;\n"
     "function settle() {\n"
     "  if (!ready) return;\n"
     "  if (marked && !marked.isConnected) detaches += 1;\n"
     "  if (focusedNode && !focusedNode.isConnected) { focusedNode = null; blurs += 1; }\n"
     "}\n"
     "function inView(pred) { return find(ids.storyview, pred); }"),
    ("    } else if (kind === 'record') {",
     "    } else if (kind === 'mark') {\n"
     "      marked = inView(n => n.attrs.id === 'tk-view');\n"
     "    } else if (kind === 'type') {\n"
     "      const input = inView(n => n.tagName === 'input');\n"
     "      input.focus();\n"
     "      input.value = arg;\n"
     "    } else if (kind === 'look') {\n"
     "      const host = inView(n => n.attrs.id === 'tk-view');\n"
     "      const input = host && find(host, n => n.tagName === 'input');\n"
     "      const at = document.activeElement;\n"
     "      steps.push({look: {same: !!host && host === marked, detaches, blurs, text: host ? host.textContent : null,\n"
     "        value: input ? input.value : null, focused: !!input && at === input}});\n"
     "    } else if (kind === 'record') {"),
    ("eval(script);", "ready = true;\neval(script);"),
])

STUB = """
  tkRegister('job', (function () {
    var host = null, n = 0;
    return {
      mount: function (h) { host = h; window.stubMounts = (window.stubMounts || 0) + 1; host.replaceChildren(el('input'), el('span')); },
      update: function () { n += 1; host.children[1].textContent = 'update ' + n; },
      unmount: function () { host = null; }
    };
  })());
"""


def _run(tmp_path: Path, snapshot: dict, actions: list, stub: bool = False) -> dict:
    assert 'data-page="story"' in render_pages(snapshot)["ticket.html"]
    script = render_static_assets(snapshot)["app.js"]
    if stub:
        script = _patched(script, [("  tkRegister('job', TK_JOB);\n", "  tkRegister('job', TK_JOB);\n" + STUB)])
        actions = actions + [["mounts", None]]
    harness = _patched(DETACH_HARNESS, [("    } else if (kind === 'mark') {",
                                       "    } else if (kind === 'mounts') {\n"
                                       "      steps.push({mounts: window.stubMounts});\n"
                                       "    } else if (kind === 'mark') {")])
    return run_harness(tmp_path, harness, script, snapshot, "story", STORY_IDS, actions, _query(RUNNING),
                       tickets_json(snapshot))


def _looks(out: dict) -> list[dict]:
    return [step["look"] for step in out["steps"] if "look" in step]


def _with_commands(snapshot: dict, commands: int) -> dict:
    running = copy.deepcopy(snapshot["running"])
    row = next(r for r in running if r["ticket_id"] == "40")
    row["telemetry"]["commands"] = commands
    return {"running": running}


@needs_node
def test_the_view_host_is_the_same_node_across_five_polls_and_its_content_updates(tmp_path: Path) -> None:
    snapshot = _live_snapshot(tmp_path, LIVE_ROW)
    actions: list = [["mark", None], ["look", None]]
    for commands in range(7, 12):
        actions += [["poll", _with_commands(snapshot, commands)], ["look", None]]
    looks = _looks(_run(tmp_path, snapshot, actions))
    assert len(looks) == 6
    assert all(look["same"] for look in looks), "every poll keeps the one #tk-view node"
    assert looks[-1]["detaches"] == 0, "no poll took #tk-view out of the page"
    texts = [look["text"] for look in looks]
    assert "Live run" in texts[0] and "6 commands" in texts[0]
    for commands, text in zip(range(7, 12), texts[1:]):
        assert f"{commands} commands" in text, text


@needs_node
def test_a_stub_view_keeps_a_typed_draft_and_focus_across_three_polls(tmp_path: Path) -> None:
    snapshot = _live_snapshot(tmp_path, LIVE_ROW)
    actions: list = [["mark", None], ["type", "half a thought"], ["look", None]]
    actions += [["poll", {}], ["look", None]] * 3
    out = _run(tmp_path, snapshot, actions, stub=True)
    looks = _looks(out)
    assert [look["value"] for look in looks] == ["half a thought"] * 4
    assert all(look["focused"] and look["same"] for look in looks)
    assert (looks[-1]["detaches"], looks[-1]["blurs"]) == (0, 0)
    counts = [int(look["text"].removeprefix("update ")) for look in looks]
    assert counts == sorted(set(counts)), "each poll calls update"
    assert out["steps"][-1] == {"mounts": 1}, "a poll updates the view and never mounts it again"
