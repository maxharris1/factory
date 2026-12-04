import json
import re
from pathlib import Path


PLAN = Path(__file__).resolve().parents[1] / "docs/plans/live-steering-cli-measurements.md"


def test_claude_same_process_recommendation_matches_trace():
    doc = PLAN.read_text(encoding="utf-8")
    trace = doc.split("\nPID 8586,", 1)[1].split("```text\n", 1)[1].split("\n```", 1)[0]
    expected = []
    request_id = None
    for line in trace.splitlines():
        direction, payload = line.split(" ", 1)
        frame = json.loads(payload)
        kind = frame["type"]
        if (direction, kind) == (">", "control_request"):
            request_id = frame["request_id"]
            expected.extend([kind, frame["request"]["subtype"]])
        elif (direction, kind) == ("<", "control_response"):
            assert frame["response"]["request_id"] == request_id
            expected.extend([kind, frame["response"]["subtype"]])
        elif (direction, kind) == (">", "user") and request_id is not None:
            expected.append(kind)
        elif (direction, kind) == ("<", "result"):
            expected.extend([f"result_index:{frame['result_index']}", frame["terminal_reason"]])

    table = doc.split("## Phase 2 adapter recommendation", 1)[1]
    row = next(line for line in table.splitlines() if line.startswith("| Claude Code |"))
    steering_path = row.split("|")[2]
    labels = re.findall(r"`([^`]+)`", steering_path)
    documented = [label for label in labels if label in expected or label.startswith("result_index:")]
    assert documented == expected
