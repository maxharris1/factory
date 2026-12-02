from __future__ import annotations

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
DOC = ROOT / "docs" / "plans" / "qa-cloud-lane-measurements.md"

FENCE = re.compile(r"^```(\w*)\n(.*?)^```", re.M | re.S)
HEADING = re.compile(r"^(#{1,6}) (.+)$", re.M)


def sections() -> dict[str, str]:
    text = DOC.read_text(encoding="utf-8")
    found: dict[str, str] = {}
    path: list[str] = []
    marks = list(HEADING.finditer(text))
    for mark, following in zip(marks, [*marks[1:], None]):
        depth = len(mark.group(1))
        path = [*path[: depth - 1], mark.group(2).strip()]
        end = following.start() if following else len(text)
        found[" / ".join(path)] = text[mark.end():end]
    return found


def fences(body: str) -> list[tuple[str, str, int]]:
    return [(m.group(1), m.group(2), m.start()) for m in FENCE.finditer(body)]


def under(heading: str) -> dict[str, str]:
    return {name: body for name, body in sections().items() if heading in name.split(" / ")}


def test_every_reported_exit_code_follows_the_command_that_produced_it() -> None:
    broken = []
    for name, body in sections().items():
        exit_line = re.search(r"^- Exit code: `(\d+)`.*$", body, re.M)
        if not exit_line:
            continue
        commands = [code for lang, code, start in fences(body) if lang == "bash" and start < exit_line.start()]
        if not commands:
            broken.append((name, "no bash block before the exit code"))
        elif exit_line.group(1) == "124" and not any("timeout" in code for code in commands):
            broken.append((name, "exit 124 reported without the timeout that produced it"))
    assert broken == []


def test_the_inventory_invocation_is_given_with_its_prompt() -> None:
    commands = [code for body in under("Connectors").values() for lang, code, _ in fences(body) if lang == "bash"]
    inventory = [code for code in commands if "--cloud session_" in code and "-p \"" in code]
    assert inventory, "the Connectors section shows the claude -p ... --cloud <session-id> inventory command"
    assert all(re.search(r'-p "[^"]{20,}"', code) for code in inventory), "the prompt is in the command"


REST_CALLS = {
    "named-environment launch": lambda code: "-X POST" in code and '"env"' in code,
    "explicit-repo launch": lambda code: "-X POST" in code and '"repos"' in code,
    "status read": lambda code: "-X POST" not in code and re.search(r"/v1/agents/[^/\s'\"]+['\"]?\s*$", code.strip()),
    "cancel": lambda code: "-X POST" in code and "/cancel" in code,
}


@pytest.mark.parametrize("call", REST_CALLS)
def test_each_cursor_rest_call_has_its_command_and_what_came_back(call: str) -> None:
    bodies = under("Scripted launch: Cursor")
    assert not any("still owed" in body.lower() for body in bodies.values())
    matching = [
        body for body in bodies.values()
        if any(lang == "bash" and "api.cursor.com/v1/agents" in code and REST_CALLS[call](code) for lang, code, _ in fences(body))
    ]
    assert matching, f"no bash block with the {call} curl command"
    assert any(re.search(r"HTTP `?\d{3}", body) for body in matching), f"no HTTP status recorded for the {call}"


def test_connector_free_launch_is_observed_or_marked_unverified() -> None:
    [body] = [body for name, body in sections().items() if name.endswith("/ Account connectors")]
    observed = any("ListConnectors" in code for _, code, _ in fences(body))
    assert observed or "unverified" in body, "a ListConnectors result from a fresh session, or an unverified label with the failing step"


CAPTURED_STATUS = re.compile(r"^HTTP \d{3} in [\d.]+s$")


def rest_calls() -> dict[str, str]:
    return {
        name: body for name, body in under("REST API, authenticated (2026-11-28)").items()
        if re.match(r"\d+\. ", name.split(" / ")[-1])
    }


def test_each_authenticated_cursor_call_shows_the_command_that_ran_and_its_captured_output() -> None:
    calls = rest_calls()
    assert len(calls) >= 4
    broken = []
    for name, body in calls.items():
        blocks = fences(body)
        command = next((i for i, (lang, code, _) in enumerate(blocks) if lang == "bash" and "curl" in code and "api.cursor.com" in code), None)
        if command is None:
            broken.append((name, "no curl command"))
            continue
        output = [code for lang, code, _ in blocks[command + 1:] if lang == "text"]
        if not output or not CAPTURED_STATUS.match(output[0].rstrip("\n").splitlines()[-1]):
            broken.append((name, "no captured output ending in the -w status line"))
    assert broken == []


def test_the_cursor_section_does_not_present_reconstructed_commands_or_unrecorded_results() -> None:
    admissions = re.compile(r"reconstructed|not recorded|not copied", re.I)
    found = [name for name, body in under("Scripted launch: Cursor").items() if admissions.search(body)]
    assert found == []


def test_cursor_timing_summary_restricts_0_2_to_0_7_range_to_authenticated_calls() -> None:
    [summary] = [
        body for name, body in sections().items() if name.endswith("/ What the calls establish")
    ]
    assert "every other authenticated call 0.2s to 0.7s" in summary
    assert "0.057" in summary


def test_781_claude_cloud_allowlist_and_end_to_end_measurements_are_recorded() -> None:
    claude = under("Claude cloud (2026-11-28)")
    [allowlist] = [body for name, body in claude.items() if name.endswith("/ Allowlist")]
    [e2e] = [body for name, body in claude.items() if name.endswith("/ End to end")]
    assert "`hosts_needed`: `storage.googleapis.com`" in allowlist
    assert "`hosts_denied`: none" in allowlist
    assert "session_01Fy3jwQXZ3WUpiYre2CZZbN" in e2e
    assert "86.3s" in e2e
    assert "`PASS`" in e2e


def test_781_cursor_cloud_allowlist_and_end_to_end_measurements_are_recorded() -> None:
    cursor = under("Cursor cloud (2026-11-30)")
    [allowlist] = [body for name, body in cursor.items() if name.endswith("/ Allowlist")]
    [e2e] = [body for name, body in cursor.items() if name.endswith("/ End to end")]
    assert "`hosts_needed`: `registry.npmjs.org`, `storage.googleapis.com`" in allowlist
    assert "`hosts_denied`: `clients2.google.com`, `www.google.com`, `www.gstatic.com`" in allowlist
    assert "bc-d3c96e9b-b3c9-456e-9694-000c158b0184" in e2e
    assert "336.2s" in e2e
    assert "`PASS`" in e2e


def test_781_claude_cloud_lookup_survives_second_runner_subsection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    original = DOC.read_text(encoding="utf-8")
    extra = (
        "\n\n### Cursor cloud (future)\n\n"
        "#### Allowlist\n\n- `hosts_needed`: `storage.googleapis.com`\n\n"
        "#### End to end\n\n- **Lane result:** `PASS`\n"
    )
    monkeypatch.setattr(Path, "read_text", lambda self, *a, **kw: original + extra if self == DOC else Path.read_bytes(self).decode("utf-8"))
    test_781_claude_cloud_allowlist_and_end_to_end_measurements_are_recorded()


def test_the_opening_names_every_781_runner_record_the_file_holds() -> None:
    text = DOC.read_text(encoding="utf-8")
    opening = text[: text.index("\n## ")]
    lane = "Full lane in an allowlist-only environment (#781)"
    records = [
        re.match(r"(\w+) cloud \((\d{4}-\d{2}-\d{2})\)$", name.split(" / ")[-1])
        for name in under(lane)
        if name.split(" / ")[-2] == lane
    ]
    assert len(records) >= 2 and all(records)
    missing = [
        record.group(0) for record in records
        if f"`{record.group(1).lower()}-cloud`" not in opening or record.group(2) not in opening
    ]
    assert missing == []
    assert "half of #781" not in opening
