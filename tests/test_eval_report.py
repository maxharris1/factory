import ast
import hashlib
import json
import os
import re
import shutil
import socket
import sqlite3
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from lib.dispatch.verdict.repeat import STOP_OPTIONS
from lib.eval_report import (
    CHART_TRANSITIONS,
    NO_RATIO,
    EvalError,
    Metrics,
    ModelScorecardRow,
    _scorecard_comparison,
    build_metrics,
    build_report,
    percentile,
    render,
    render_metrics_json,
    shipped,
)
from lib.schema import AUT0_REPO
from lib.factory_md import load_factory_md
from lib.handoff import STATES, parse_comment
from lib.orch_yml import load_orch_yml

ROOT = Path(__file__).resolve().parents[1]
WEEK = ROOT / "tests" / "fixtures" / "eval" / "week"

# Section 4.1 stateDiagram names, mapped to lib.handoff.STATES.
SPEC_STATE = {
    "Intake": "intake",
    "Refused": "refused",
    "Questions": "questions",
    "WaitingOnMax": "waiting-max",
    "Planning": "planning",
    "PlanCheck": "plan-check",
    "Building": "building",
    "Review": "review",
    "Fixing": "fixing",
    "Capped": "capped",
    "Blocked": "blocked",
    "Ship": "ship",
    "Merged": "merged",
    "HandedOff": "handed-off",
    "MergeQueue": "merge-queue",
    "Updating": "updating",
    "WaitingExternal": "waiting-external",
    "AwaitingOk": "awaiting-ok",
    "PostMerge": "post-merge",
    "Done": "done",
    "Stuck": "stuck",
    "Abandoned": "abandoned",
    "HandedOffExternally": "handed-off-externally",
}

EXPECTED = """\
weekly eval report
runs: 5
skipped dispatcher.log lines: 0

time in each state
intake 70
questions 70
building 340
review 130
ship 30
merged 35
post-merge 0
done 0
stuck 0
qa 0

open states
none

wasted agent wakes
count: 2
2026-11-03T15:04:30Z maxharris1/Cleffy 12 claude-bot fix
2026-11-03T15:08:00Z maxharris1/Cleffy 12 grok-bot nobody

review rounds per PR
maxharris1/Cleffy 9 0
maxharris1/Cleffy 12 1
maxharris1/Cleffy 15 0
maxharris1/tracy-harris-coaching 3 0
maxharris1/tracy-harris-coaching 4 2

stuck jobs
maxharris1/Cleffy 9

rule breaks the model finds
2026-11-03T15:08:00Z maxharris1/Cleffy 12 ship-unpinned approval head does not match covered head

chart mismatches
maxharris1/Cleffy 15 post-merge-in-phase-1
maxharris1/tracy-harris-coaching 3 illegal-transition review qa
maxharris1/tracy-harris-coaching 3 unknown-state qa
maxharris1/tracy-harris-coaching 4 round-over-cap low 2 1

bot-to-bot messages vs scripted handoffs
maxharris1/Cleffy 2026-W45 manual=0 scripted=6
maxharris1/tracy-harris-coaching 2026-W45 manual=0 scripted=1
token savings: not measured (no per-message token count in the input)
"""

WINDOW = """\
weekly eval report
runs: 1
skipped dispatcher.log lines: 0

time in each state
intake 10
questions 10
building 100
stuck 0

open states
none

wasted agent wakes
count: 0

review rounds per PR
maxharris1/Cleffy 9 0

stuck jobs
maxharris1/Cleffy 9

rule breaks the model finds
none

chart mismatches
none

bot-to-bot messages vs scripted handoffs
maxharris1/Cleffy 2026-W45 manual=0 scripted=1
token savings: not measured (no per-message token count in the input)
"""

MIN_FACTORY = """\
---
base_branch: main
tickets: github
builder:
  harness: claude
reviewer:
  harness: codex
review:
  rounds:
    low: 1
    high: 3
  verify: none
ship: merge
skills: []
---
"""

MIN_ORCH = """\
poll_seconds: 60
projects:
  - repo: maxharris1/Cleffy
"""


def run(args: list[str], cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(ROOT / "bin" / "orch"), *args],
        cwd=cwd or ROOT,
        text=True,
        capture_output=True,
        check=False,
    )


def write_bundle(
    root: Path,
    log: str,
    comments: dict[str, str] | None = None,
    *,
    factory: str = MIN_FACTORY,
    orch: str = MIN_ORCH,
) -> None:
    root.mkdir(parents=True, exist_ok=True)
    (root / "orch.yml").write_text(orch, encoding="utf-8")
    factory_path = root / "projects" / "maxharris1" / "Cleffy" / "factory.md"
    factory_path.parent.mkdir(parents=True)
    factory_path.write_text(factory, encoding="utf-8")
    (root / "dispatcher.log").write_text(log, encoding="utf-8")
    for relative, text in (comments or {}).items():
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")


def test_fixture_report_covers_every_f1_14_measure() -> None:
    orch, orch_findings = load_orch_yml(WEEK / "orch.yml")
    assert orch is not None
    assert not any(item.severity == "error" for item in orch_findings)
    tracy, tracy_findings = load_factory_md(
        WEEK / "projects" / "maxharris1" / "tracy-harris-coaching" / "factory.md"
    )
    assert tracy is not None and tracy.rounds_low == 1
    assert not any(item.severity == "error" for item in tracy_findings)
    ready = sorted((WEEK / "comments" / "cleffy-12").glob("ready*.txt"))
    assert len(ready) == 2
    verdict = parse_comment(
        (WEEK / "comments" / "cleffy-12" / "verdict.txt").read_text(encoding="utf-8")
    ).as_dict()
    assert verdict["kind"] == "verdict"
    assert verdict["round"] == "1/1"
    stuck = parse_comment(
        (WEEK / "comments" / "cleffy-9" / "stuck.txt").read_text(encoding="utf-8")
    ).as_dict()
    assert stuck["kind"] == "stuck"
    text = render(build_report(WEEK).report)
    assert text == EXPECTED
    for heading in (
        "time in each state",
        "wasted agent wakes",
        "review rounds per PR",
        "stuck jobs",
        "rule breaks the model finds",
    ):
        assert heading in text


SPEC_EDGE = re.compile(r"  (\[\*\]|[A-Za-z]+) --> (\[\*\]|[A-Za-z]+)(?:: .+)?")
MMD_EDGE = re.compile(r"  s(\d+) --> s(\d+): .+")


def spec_edges(spec: str) -> set[tuple[str, str]]:
    start = spec.index("stateDiagram-v2")
    block = spec[start : spec.index("```", start)]
    found: set[tuple[str, str]] = set()
    for line in block.splitlines():
        if "-->" not in line:
            continue
        match = SPEC_EDGE.fullmatch(line)
        assert match is not None, f"unparsed section 4.1 edge: {line!r}"
        src, dst = match.groups()
        if src == "[*]" or dst == "[*]":
            continue
        found.add((SPEC_STATE[src], SPEC_STATE[dst]))
    return found


def mmd_edges(text: str) -> set[tuple[str, str]]:
    names: dict[str, str] = {}
    edges: set[tuple[str, str]] = set()
    for line in text.splitlines():
        state = re.fullmatch(r"  s(\d+): (.+)", line)
        if state:
            names[state.group(1)] = state.group(2)
            continue
        if "-->" not in line or line.startswith("  [*] -->"):
            continue
        edge = MMD_EDGE.fullmatch(line)
        assert edge is not None, f"unparsed chart.mmd edge: {line!r}"
        pair = (names[edge.group(1)], names[edge.group(2)])
        assert pair not in edges, f"chart.mmd draws {pair} twice"
        edges.add(pair)
    return edges


def test_chart_edges_reference_valid_states() -> None:
    assert set(SPEC_STATE.values()) == set(STATES)
    for src, dst in CHART_TRANSITIONS:
        assert src in STATES
        assert dst in STATES


def test_chart_mmd_edges_match_transitions() -> None:
    text = (ROOT / "model" / "chart.mmd").read_text(encoding="utf-8")
    assert mmd_edges(text) == CHART_TRANSITIONS


def test_t2_self_loops_are_charted() -> None:
    tla = (ROOT / "model" / "Orchestrator.tla").read_text(encoding="utf-8")
    start = tla.index("T2CiRed ==")
    action = tla[start : tla.index("\n\n", start)]
    assert "state' = state" in action
    looped = re.search(r"state \\in \{([^}]*)\}", action)
    assert looped is not None
    states = re.findall(r'"([a-z-]+)"', looped.group(1))
    assert states == ["building", "fixing"]
    chart = mmd_edges((ROOT / "model" / "chart.mmd").read_text(encoding="utf-8"))
    for state in states:
        assert (state, state) in CHART_TRANSITIONS
        assert (state, state) in chart


REBASE_FROM = ("review", "awaiting-ok", "capped", "handed-off", "merge-queue", "waiting-external")


def test_rebase_edges_are_charted() -> None:
    text = (ROOT / "model" / "chart.mmd").read_text(encoding="utf-8")
    chart = mmd_edges(text)
    for state in REBASE_FROM:
        assert (state, "fixing") in CHART_TRANSITIONS
        assert (state, "fixing") in chart
    assert text.count("trusted kind=rebase, rebase-only fix") == len(REBASE_FROM)


def test_rebase_return_edges_are_charted() -> None:
    text = (ROOT / "model" / "chart.mmd").read_text(encoding="utf-8")
    chart = mmd_edges(text)
    for state in set(REBASE_FROM) - {"review"}:
        assert ("fixing", state) in CHART_TRANSITIONS
        assert ("fixing", state) in chart
    assert text.count("rebase changed nothing or retarget carried, approval restored") == 4
    assert text.count("rebase done, back to capped") == 1
    assert ("stuck", "updating") not in CHART_TRANSITIONS


def test_convergence_labels_are_charted() -> None:
    text = (ROOT / "model" / "chart.mmd").read_text(encoding="utf-8")
    names = dict(re.findall(r"^  s(\d+): (.+)$", text, re.MULTILINE))
    for label, dst in (
        ("REVISE at the cap, still converging, one more round", "fixing"),
        ("REVISE with a second flat round, stalled", "capped"),
    ):
        drawn = [
            (names[a], names[b])
            for a, b, rest in re.findall(r"^  s(\d+) --> s(\d+): (.+)$", text, re.MULTILINE)
            if label in rest
        ]
        assert drawn == [("review", dst)]


def test_start_before_ci_labels_are_charted() -> None:
    text = (ROOT / "model" / "chart.mmd").read_text(encoding="utf-8")
    names = dict(re.findall(r"^  s(\d+): (.+)$", text, re.MULTILINE))
    for label, want in (
        ("ready, CI pending, start_before_ci", [("building", "review"), ("fixing", "review")]),
        ("REVISE on red CI, CI fix", [("review", "fixing")]),
        ("3rd red CI at a verdict", [("review", "stuck")]),
    ):
        drawn = [
            (names[a], names[b])
            for a, b, rest in re.findall(r"^  s(\d+) --> s(\d+): (.+)$", text, re.MULTILINE)
            if label in rest
        ]
        assert drawn == want


def test_qa_park_is_charted_from_review() -> None:
    text = (ROOT / "model" / "chart.mmd").read_text(encoding="utf-8")
    names = dict(re.findall(r"^  s(\d+): (.+)$", text, re.MULTILINE))
    for label, want in (
        ("QA environment fails twice at one head", [("review", "waiting-max")]),
        ("answer, QA runs again at the same head", [("waiting-max", "review")]),
    ):
        drawn = [
            (names[a], names[b])
            for a, b, rest in re.findall(r"^  s(\d+) --> s(\d+): (.+)$", text, re.MULTILINE)
            if label in rest
        ]
        assert drawn == want
    assert ("ship", "waiting-max") not in CHART_TRANSITIONS
    assert ("waiting-max", "ship") not in CHART_TRANSITIONS


def test_qa_fail_labels_are_charted() -> None:
    text = (ROOT / "model" / "chart.mmd").read_text(encoding="utf-8")
    names = dict(re.findall(r"^  s(\d+): (.+)$", text, re.MULTILINE))
    for label, want in (
        ("APPROVE with QA FAIL, fix round", [("review", "fixing")]),
        ("APPROVE with QA FAIL at the cap", [("review", "capped")]),
        ("QA drift FAIL", [("review", "waiting-max")]),
    ):
        drawn = [
            (names[a], names[b])
            for a, b, rest in re.findall(r"^  s(\d+) --> s(\d+): (.+)$", text, re.MULTILINE)
            if label in rest
        ]
        assert drawn == want


def test_visual_hold_labels_are_charted() -> None:
    text = (ROOT / "model" / "chart.mmd").read_text(encoding="utf-8")
    names = dict(re.findall(r"^  s(\d+): (.+)$", text, re.MULTILINE))
    for label, want in (
        ("QA PASS with visual evidence, held for an approver's OK", [("ship", "awaiting-ok")]),
        ("approver removes a label-only hold", [("awaiting-ok", "merged")]),
    ):
        drawn = [
            (names[a], names[b])
            for a, b, rest in re.findall(r"^  s(\d+) --> s(\d+): (.+)$", text, re.MULTILINE)
            if label in rest
        ]
        assert drawn == want


def test_waiting_external_update_edges_are_charted() -> None:
    text = (ROOT / "model" / "chart.mmd").read_text(encoding="utf-8")
    for edge in (("waiting-external", "updating"), ("updating", "waiting-external")):
        assert edge in CHART_TRANSITIONS
        assert edge in mmd_edges(text)
    names = dict(re.findall(r"^  s(\d+): (.+)$", text, re.MULTILINE))
    for label, want in (
        (
            "PR waiting on an approver conflicts with base, update-from-main queued",
            [("waiting-external", "updating")],
        ),
        (
            "trivial update, approval carried, back to waiting on an approver",
            [("updating", "waiting-external")],
        ),
        (
            "update fails once, back to the queue state",
            [("updating", "merge-queue"), ("updating", "waiting-external")],
        ),
    ):
        drawn = sorted(
            (names[a], names[b])
            for a, b, rest in re.findall(r"^  s(\d+) --> s(\d+): (.+)$", text, re.MULTILINE)
            if label in rest
        )
        assert drawn == want


def test_update_exit_edges_are_charted() -> None:
    text = (ROOT / "model" / "chart.mmd").read_text(encoding="utf-8")
    chart = mmd_edges(text)
    exported = json.loads((ROOT / "model" / "transitions.json").read_text(encoding="utf-8"))
    names = dict(re.findall(r"^  s(\d+): (.+)$", text, re.MULTILINE))
    arrows = re.findall(r"^  s(\d+) --> s(\d+): (.+)$", text, re.MULTILINE)
    for edge, label in (
        (("updating", "fixing"), "update's ready on red CI, CI fix"),
        (("updating", "planning"), "trusted kind=go during an update, queue plan"),
        (("updating", "building"), "trusted kind=go during an update, queue build"),
        (("updating", "waiting-max"), "the update job asks a question"),
        (("waiting-max", "updating"), "answer, the update resumes"),
    ):
        assert edge in CHART_TRANSITIONS
        assert edge in chart
        assert list(edge) in exported["transitions"]
        assert [(names[a], names[b]) for a, b, rest in arrows if label in rest] == [edge]
    assert ("updating", "abandoned", "PR closed unmerged") in {
        (names[a], names[b], label) for a, b, label in arrows
    }


@pytest.mark.parametrize(
    ("bad", "message"),
    [
        ("  s15 --> s9", "unparsed chart.mmd edge"),
        ("  s3 --> s10: ready again", "draws .* twice"),
    ],
    ids=["chart-unlabelled", "chart-duplicate"],
)
def test_chart_edges_fail_on_an_unparsed_line(bad: str, message: str) -> None:
    text = (ROOT / "model" / "chart.mmd").read_text(encoding="utf-8")
    text = text.replace("  class s0 ", f"{bad}\n  class s0 ", 1)
    with pytest.raises(AssertionError, match=message):
        mmd_edges(text)


def test_week_window_uses_the_same_directory_shape() -> None:
    text = render(
        build_report(
            WEEK,
            since="2026-11-03T16:00:00Z",
            until="2026-11-03T16:02:00Z",
        ).report
    )
    assert text == WINDOW


def test_any_directory_can_be_the_weekly_input(tmp_path: Path) -> None:
    copied = tmp_path / "collected"
    shutil.copytree(WEEK, copied)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    assert render(build_report(copied).report) == EXPECTED
    result = run(
        ["eval-report", "--input", str(copied)],
        cwd=elsewhere,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout == EXPECTED
    assert result.stderr == ""


def test_cli_week_window_flags() -> None:
    result = run(
        [
            "eval-report",
            "--input",
            str(WEEK),
            "--since",
            "2026-11-03T16:00:00Z",
            "--until",
            "2026-11-03T16:02:00Z",
        ]
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout == WINDOW


def test_open_state_is_listed_or_measured_to_until(tmp_path: Path) -> None:
    write_bundle(
        tmp_path,
        "\n".join(
            (
                "2026-11-03T15:00:00Z repo=maxharris1/Cleffy ticket=1 enter state=intake",
                "2026-11-03T15:01:00Z repo=maxharris1/Cleffy ticket=1 enter state=questions",
                "",
            )
        ),
    )
    text = render(build_report(tmp_path).report)
    assert "intake 60\nquestions 0\n" in text
    assert "open states\nmaxharris1/Cleffy 1 questions\n" in text
    text = render(build_report(tmp_path, until="2026-11-03T15:03:00Z").report)
    assert "intake 60\nquestions 120\n" in text
    assert "open states\nnone\n" in text


def verdict(round_: str | None = None, risk: str | None = None) -> str:
    keys = "kind=verdict from=codex-bot role=reviewer"
    if round_ is not None:
        keys += f" round={round_}"
    if risk is not None:
        keys += f" risk={risk}"
    return f"<!-- orch:v1 {keys} verdict=REVISE -->\nRevise.\n"


def go(risk: str) -> str:
    return f"<!-- orch:v1 kind=go from=grok-bot role=orchestrator risk={risk} -->\nGo.\n"


def log(*lines: str) -> str:
    return "".join(f"{line}\n" for line in lines)


def row(at: str, rest: str, ticket: str = "4") -> str:
    return f"2026-11-03T{at}Z repo=maxharris1/Cleffy ticket={ticket} {rest}"


def test_verdict_without_risk_is_cap_unverified(tmp_path: Path) -> None:
    write_bundle(
        tmp_path,
        log(
            row("18:00:00", "enter state=review"),
            row("18:00:10", "comment path=comments/verdict.txt"),
            row("18:00:10", "end"),
        ),
        {"comments/verdict.txt": verdict(round_="5/5")},
    )
    text = render(build_report(tmp_path).report)
    assert "maxharris1/Cleffy 4 5\n" in text
    assert "maxharris1/Cleffy 4 cap-unverified 5\n" in text
    assert "round-over-cap" not in text


def test_unnumbered_verdicts_take_risk_from_go(tmp_path: Path) -> None:
    write_bundle(
        tmp_path,
        log(
            row("18:00:00", "comment path=comments/go.txt"),
            row("18:00:00", "enter state=review"),
            row("18:00:10", "comment path=comments/v1.txt"),
            row("18:00:10", "enter state=fixing"),
            row("18:00:20", "enter state=review"),
            row("18:00:30", "comment path=comments/v2.txt"),
            row("18:00:30", "end"),
        ),
        {
            "comments/go.txt": go("low"),
            "comments/v1.txt": verdict(),
            "comments/v2.txt": verdict(risk="high"),
        },
    )
    text = render(build_report(tmp_path).report)
    assert "maxharris1/Cleffy 4 2\n" in text
    assert "maxharris1/Cleffy 4 round-over-cap low 2 1\n" in text
    assert "maxharris1/Cleffy 4 risk-mismatch low high\n" in text
    assert "cap-unverified" not in text


def test_extra_round_after_capped_is_authorized(tmp_path: Path) -> None:
    write_bundle(
        tmp_path,
        log(
            row("18:00:00", "enter state=review"),
            row("18:00:10", "comment path=comments/v1.txt"),
            row("18:00:10", "enter state=capped"),
            row("18:01:00", "enter state=fixing"),
            row("18:02:00", "enter state=review"),
            row("18:02:10", "comment path=comments/v2.txt"),
            row("18:02:10", "end"),
        ),
        {
            "comments/v1.txt": verdict(round_="1/1", risk="low"),
            "comments/v2.txt": verdict(round_="2/1", risk="low"),
        },
    )
    text = render(build_report(tmp_path).report)
    assert "maxharris1/Cleffy 4 round-extra-authorized low 2 1\n" in text
    assert "round-over-cap" not in text


def test_round_two_without_capped_is_over_cap(tmp_path: Path) -> None:
    write_bundle(
        tmp_path,
        log(
            row("18:00:00", "enter state=review"),
            row("18:00:10", "comment path=comments/v1.txt"),
            row("18:00:10", "enter state=fixing"),
            row("18:01:00", "enter state=review"),
            row("18:01:10", "comment path=comments/v2.txt"),
            row("18:01:10", "end"),
        ),
        {
            "comments/v1.txt": verdict(round_="1/1", risk="low"),
            "comments/v2.txt": verdict(round_="2/2", risk="low"),
        },
    )
    text = render(build_report(tmp_path).report)
    assert "maxharris1/Cleffy 4 round-over-cap low 2 1\n" in text
    assert "round-extra-authorized" not in text


def test_high_risk_round_over_cap(tmp_path: Path) -> None:
    write_bundle(
        tmp_path,
        log(
            row("18:00:00", "enter state=review"),
            row("18:00:10", "comment path=comments/v3.txt"),
            row("18:00:20", "comment path=comments/v4.txt"),
            row("18:00:20", "end"),
        ),
        {
            "comments/v3.txt": verdict(round_="3/3", risk="high"),
            "comments/v4.txt": verdict(round_="4/3", risk="high"),
        },
    )
    text = render(build_report(tmp_path).report)
    assert "chart mismatches\nmaxharris1/Cleffy 4 round-over-cap high 4 3\n" in text
    assert text.count("round-over-cap") == 1


def test_rounds_fall_back_to_verdict_count(tmp_path: Path) -> None:
    write_bundle(
        tmp_path,
        log(
            row("18:00:00", "enter state=review"),
            row("18:00:10", "comment path=comments/v1.txt"),
            row("18:00:20", "comment path=comments/v2.txt"),
            row("18:00:20", "end"),
        ),
        {
            "comments/v1.txt": verdict(risk="high"),
            "comments/v2.txt": verdict(risk="high"),
        },
    )
    text = render(build_report(tmp_path).report)
    assert "review rounds per PR\nmaxharris1/Cleffy 4 2\n" in text


@pytest.mark.parametrize(
    "wake",
    ["wake role=claude-bot reason=fix wasted=yes", "wake role=grok-bot reason=nobody"],
    ids=["wasted-flag-alone", "reason-nobody-alone"],
)
def test_one_signal_alone_makes_a_wasted_wake(tmp_path: Path, wake: str) -> None:
    write_bundle(tmp_path, log(row("18:00:00", wake), row("18:00:00", "end")))
    text = render(build_report(tmp_path).report)
    assert "wasted agent wakes\ncount: 1\n" in text


def test_ticket_without_pr_is_reported_under_ticket_id(tmp_path: Path) -> None:
    write_bundle(
        tmp_path,
        log(
            row("18:00:00", "enter state=intake", ticket="ENG-42"),
            row("18:01:00", "enter state=questions", ticket="ENG-42"),
            row("18:02:00", "enter state=planning", ticket="ENG-42"),
            row("18:03:00", "wake role=grok-bot reason=nobody", ticket="ENG-42"),
            row("18:03:00", "end", ticket="ENG-42"),
            row("18:04:00", "enter state=review pr=7", ticket="9"),
            row("18:05:00", "end pr=7", ticket="9"),
        ),
    )
    text = render(build_report(tmp_path).report)
    assert "runs: 2\n" in text
    assert "2026-11-03T18:03:00Z maxharris1/Cleffy ENG-42 grok-bot nobody\n" in text
    assert "review rounds per PR\nmaxharris1/Cleffy 9 0\nmaxharris1/Cleffy ENG-42 0\n" in text


def test_row_without_ticket_is_skipped_and_counted(tmp_path: Path) -> None:
    write_bundle(
        tmp_path,
        "2026-11-03T15:00:00Z repo=maxharris1/Cleffy pr=1 enter state=intake\n",
    )
    built = build_report(tmp_path)
    assert built.report.skipped_lines == 1
    assert built.warnings == ("dispatcher.log:1: missing repo or ticket; line skipped",)


def test_torn_log_lines_are_skipped_and_counted(tmp_path: Path) -> None:
    write_bundle(
        tmp_path,
        log(
            row("09:00:05", "enter state=building"),
            row("09:00:06", "wake role=grok-bot reason=nobody"),
            "2026-11-02T0",
            "2026-11-03T09:00:06Z repo=maxharris1/Cleffy message from=a to=b",
            "9:00:07Z repo=maxharris1/Cleffy ticket=4 enter state=review",
            "      1-02T0" + row("09:00:08", "end"),
            row("09:00:09", "end"),
        ),
    )
    result = run(["eval-report", "--input", str(tmp_path)])
    assert result.returncode == 0, result.stderr
    assert "runs: 1\nskipped dispatcher.log lines: 3\n" in result.stdout
    assert "wasted agent wakes\ncount: 1\n" in result.stdout
    assert "maxharris1/Cleffy 2026-W45 manual=1 scripted=0\n" in result.stdout
    assert result.stderr.splitlines() == [
        "dispatcher.log:3: bad timestamp; line skipped",
        "dispatcher.log:5: bad timestamp; line skipped",
        "dispatcher.log:6: bad timestamp; line skipped",
    ]
    report = json.loads(run(["eval-report", "--input", str(tmp_path), "--json"]).stdout)
    assert report["skipped_lines"] == 3


def test_window_clips_state_straddling_both_ends(tmp_path: Path) -> None:
    write_bundle(
        tmp_path,
        log(row("10:00:00", "enter state=building"), row("12:00:00", "end")),
    )
    text = render(
        build_report(
            tmp_path, since="2026-11-03T11:00:00Z", until="2026-11-03T11:00:30Z"
        ).report
    )
    assert "runs: 1\n" in text
    assert "time in each state\nbuilding 30\n" in text


def test_window_clips_state_straddling_since(tmp_path: Path) -> None:
    write_bundle(
        tmp_path,
        log(
            row("10:00:00", "enter state=building"),
            row("11:00:20", "enter state=review"),
            row("11:00:30", "end"),
        ),
    )
    text = render(build_report(tmp_path, since="2026-11-03T11:00:00Z").report)
    assert "time in each state\nbuilding 20\nreview 10\n" in text


def test_repeat_handled_across_since_is_wasted(tmp_path: Path) -> None:
    write_bundle(
        tmp_path,
        log(
            row("10:00:00", "wake role=claude-bot reason=fix handled=c1"),
            row("11:00:10", "wake role=claude-bot reason=fix handled=c1"),
            row("11:00:20", "end"),
        ),
    )
    text = render(build_report(tmp_path, since="2026-11-03T11:00:00Z").report)
    assert (
        "wasted agent wakes\ncount: 1\n"
        "2026-11-03T11:00:10Z maxharris1/Cleffy 4 claude-bot fix\n"
    ) in text


def test_transition_across_since_is_checked(tmp_path: Path) -> None:
    write_bundle(
        tmp_path,
        log(
            row("10:00:00", "enter state=intake"),
            row("11:00:10", "enter state=ship"),
            row("11:00:20", "end"),
        ),
    )
    text = render(build_report(tmp_path, since="2026-11-03T11:00:00Z").report)
    assert "maxharris1/Cleffy 4 illegal-transition intake ship\n" in text


@pytest.mark.parametrize("name", ["orch.yml", "dispatcher.log", "model-findings.txt"])
def test_top_level_input_symlinked_outside_is_refused(tmp_path: Path, name: str) -> None:
    root = tmp_path / "week"
    shutil.copytree(WEEK, root)
    outside = tmp_path / "outside.txt"
    outside.write_text(
        (root / name).read_text(encoding="utf-8") + "credential-marker\n",
        encoding="utf-8",
    )
    (root / name).unlink()
    (root / name).symlink_to(outside)
    with pytest.raises(EvalError, match="leaves the input directory") as raised:
        build_report(root)
    assert "credential-marker" not in str(raised.value)


@pytest.mark.parametrize(
    ("where", "args"),
    [
        ("since", ["--since", "2026-02-30T00:00:00Z"]),
        ("until", ["--until", "2026-02-30T00:00:00Z"]),
        ("findings", []),
    ],
)
def test_impossible_date_is_bad_timestamp(
    tmp_path: Path, where: str, args: list[str]
) -> None:
    root = tmp_path / "week"
    shutil.copytree(WEEK, root)
    if where == "findings":
        path = root / "model-findings.txt"
        path.write_text(
            path.read_text(encoding="utf-8").replace("2026-11-03", "2026-02-30"),
            encoding="utf-8",
        )
    result = run(["eval-report", "--input", str(root), *args])
    assert result.returncode == 1
    assert "bad timestamp '2026-02-30T" in result.stderr
    assert result.stdout == ""


def test_impossible_log_date_is_a_skipped_line(tmp_path: Path) -> None:
    root = tmp_path / "week"
    shutil.copytree(WEEK, root)
    path = root / "dispatcher.log"
    path.write_text(
        path.read_text(encoding="utf-8").replace(
            "2026-11-03T15:00:00Z", "2026-02-30T15:00:00Z", 1
        ),
        encoding="utf-8",
    )
    result = run(["eval-report", "--input", str(root)])
    assert result.returncode == 0, result.stderr
    assert "skipped dispatcher.log lines: 1\n" in result.stdout
    assert "bad timestamp '2026-02-30T15:00:00Z'; line skipped" in result.stderr


def test_missing_model_findings_is_none_supplied(tmp_path: Path) -> None:
    root = tmp_path / "week"
    shutil.copytree(WEEK, root)
    (root / "model-findings.txt").write_text("", encoding="utf-8")
    text = render(build_report(root).report)
    assert "rule breaks the model finds\nnone\n" in text
    (root / "model-findings.txt").unlink()
    text = render(build_report(root).report)
    assert "rule breaks the model finds\nnone supplied\n" in text


def test_stuck_comment_without_the_state_is_still_a_stuck_job(tmp_path: Path) -> None:
    write_bundle(
        tmp_path,
        "\n".join(
            (
                "2026-11-03T16:00:00Z repo=maxharris1/Cleffy ticket=8 comment path=comments/stuck.txt",
                "2026-11-03T16:00:00Z repo=maxharris1/Cleffy ticket=8 end",
                "",
            )
        ),
        {
            "comments/stuck.txt": (
                "<!-- orch:v1 kind=stuck from=grok-bot role=orchestrator state=stuck -->\n"
                "Stuck.\n"
            )
        },
    )
    text = render(build_report(tmp_path).report)
    assert "stuck jobs\nmaxharris1/Cleffy 8\n" in text
    assert "maxharris1/Cleffy 8 stuck-comment-without-state\n" in text


def test_invalid_comment_is_refused(tmp_path: Path) -> None:
    write_bundle(
        tmp_path,
        "2026-11-03T15:00:00Z repo=maxharris1/Cleffy ticket=1 comment path=comments/bad.txt\n",
        {"comments/bad.txt": "not a handoff\n"},
    )
    with pytest.raises(EvalError, match="not an orch:v1 header"):
        build_report(tmp_path)


def test_comment_path_cannot_leave_the_input_directory(tmp_path: Path) -> None:
    secret = tmp_path / "secret.txt"
    secret.write_text("credential-marker", encoding="utf-8")
    root = tmp_path / "week"
    write_bundle(
        root,
        "2026-11-03T15:00:00Z repo=maxharris1/Cleffy ticket=1 comment path=comments/../../secret.txt\n",
    )
    with pytest.raises(EvalError, match="leaves the input directory") as raised:
        build_report(root)
    assert "credential-marker" not in str(raised.value)


def test_repo_missing_from_orch_yml_is_refused(tmp_path: Path) -> None:
    write_bundle(
        tmp_path,
        "2026-11-03T15:00:00Z repo=maxharris1/other ticket=1 enter state=intake\n",
    )
    with pytest.raises(EvalError, match="is not a project in orch.yml"):
        build_report(tmp_path)


def test_missing_factory_md_is_refused(tmp_path: Path) -> None:
    write_bundle(
        tmp_path,
        "2026-11-03T15:00:00Z repo=maxharris1/Cleffy ticket=1 enter state=intake\n",
        orch="poll_seconds: 60\nprojects:\n  - repo: maxharris1/Cleffy\n  - repo: maxharris1/missing\n",
    )
    log = tmp_path / "dispatcher.log"
    log.write_text(
        "2026-11-03T15:00:00Z repo=maxharris1/missing ticket=1 enter state=intake\n",
        encoding="utf-8",
    )
    with pytest.raises(EvalError, match="file not found"):
        build_report(tmp_path)


def test_since_after_until_is_refused(tmp_path: Path) -> None:
    write_bundle(
        tmp_path,
        "2026-11-03T15:00:00Z repo=maxharris1/Cleffy ticket=1 enter state=intake\n",
    )
    with pytest.raises(EvalError, match="since is after until"):
        build_report(
            tmp_path,
            since="2026-11-03T16:00:00Z",
            until="2026-11-03T15:00:00Z",
        )


def test_invalid_orch_yml_is_refused(tmp_path: Path) -> None:
    write_bundle(
        tmp_path,
        "2026-11-03T15:00:00Z repo=maxharris1/Cleffy ticket=1 enter state=intake\n",
        orch="poll_seconds: 60\nprojects: []\nextra: true\n",
    )
    with pytest.raises(EvalError, match="unknown field"):
        build_report(tmp_path)


def test_cli_refuses_a_bad_comment(tmp_path: Path) -> None:
    write_bundle(
        tmp_path,
        "2026-11-03T15:00:00Z repo=maxharris1/Cleffy ticket=1 comment path=comments/bad.txt\n",
        {"comments/bad.txt": "nope\n"},
    )
    result = run(["eval-report", "--input", str(tmp_path)])
    assert result.returncode == 1
    assert "not an orch:v1 header" in result.stderr
    assert result.stdout == ""


def test_unknown_model_warns_and_still_reports(tmp_path: Path) -> None:
    factory = MIN_FACTORY.replace(
        "reviewer:\n  harness: codex\n",
        "reviewer:\n  harness: codex\n  model: not-a-real-model\n",
    )
    write_bundle(
        tmp_path,
        "2026-11-03T15:00:00Z repo=maxharris1/Cleffy ticket=1 enter state=intake\n"
        "2026-11-03T15:00:00Z repo=maxharris1/Cleffy ticket=1 end\n",
        factory=factory,
    )
    result = run(["eval-report", "--input", str(tmp_path)])
    assert result.returncode == 0, result.stderr
    assert "warning: unknown model name 'not-a-real-model'" in result.stderr
    assert "runs: 1\n" in result.stdout


def test_report_does_not_write_or_read_a_dotenv(tmp_path: Path) -> None:
    copied = tmp_path / "week"
    shutil.copytree(WEEK, copied)
    secret = copied / ".env"
    secret.write_text("TOKEN=should-not-appear\n", encoding="utf-8")
    before = {
        path: path.read_bytes()
        for path in copied.rglob("*")
        if path.is_file() and path.name != ".env"
    }
    text = render(build_report(copied).report)
    after = {
        path: path.read_bytes()
        for path in copied.rglob("*")
        if path.is_file() and path.name != ".env"
    }
    assert before == after
    assert secret.read_text(encoding="utf-8") == "TOKEN=should-not-appear\n"
    assert "should-not-appear" not in text
    assert "TOKEN" not in text


@pytest.mark.parametrize("command", ["correct", "reflect", "maintain", "blinded-eval"])
def test_retired_self_improvement_commands_are_rejected(command: str) -> None:
    result = run([command])
    assert result.returncode == 2
    assert f"unknown command: {command}" in result.stderr
    text = render(build_report(WEEK).report)
    assert "weekly correct" not in text
    assert "blinded" not in text
    assert "daily maintain" not in text


def test_eval_report_imports_and_does_not_touch_network(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = (ROOT / "lib" / "eval_report.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    modules: set[str] = set()
    banned_defs = {"correct", "reflect", "maintain", "blinded_eval"}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                modules.add(alias.name)
        elif isinstance(node, ast.ImportFrom):
            if node.module is not None:
                modules.add(node.module)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            assert node.name not in banned_defs
    assert modules <= {
        "__future__",
        "json",
        "re",
        "sqlite3",
        "collections",
        "dataclasses",
        "datetime",
        "pathlib",
        "typing",
        "lib.epoch",
        "lib.factory_md",
        "lib.handoff",
        "lib.job_detail",
        "lib.load",
        "lib.orch_yml",
        "lib.post_ship",
        "lib.pricing",
        "lib.report_measures",
        "lib.rule_engine",
        "lib.schema",
        "lib.telemetry",
    }

    def boom(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("process or network call")

    monkeypatch.setattr(os, "system", boom)
    monkeypatch.setattr(os, "popen", boom)
    monkeypatch.setattr(subprocess, "run", boom)
    monkeypatch.setattr(subprocess, "call", boom)
    monkeypatch.setattr(subprocess, "check_call", boom)
    monkeypatch.setattr(subprocess, "check_output", boom)
    monkeypatch.setattr(subprocess, "Popen", boom)
    monkeypatch.setattr(socket, "socket", boom)
    monkeypatch.setattr(socket, "create_connection", boom)
    assert render(build_report(WEEK).report) == EXPECTED


@pytest.mark.parametrize(
    ("repo", "to_state", "expected"),
    [
        ("maxharris1/factory", "merged", True),
        ("maxharris1/factory", "done", True),
        (AUT0_REPO, "handed-off", True),
        ("maxharris1/factory", "handed-off", False),
        ("maxharris1/factory", "waiting-max", False),
    ],
)
def test_shipped_is_the_ship_rule(repo: str, to_state: str, expected: bool) -> None:
    assert shipped(repo, to_state) is expected


def test_percentile_interpolates_and_is_no_ratio_when_empty() -> None:
    assert percentile([], 0.5) is NO_RATIO
    assert percentile([10.0, 20.0], 0.5) == 15.0
    assert percentile([20.0, 10.0], 0.9) == 19.0


_REVIEW_STOP_OPTIONS = json.dumps([option.name for option in STOP_OPTIONS["capped"]])
_UNSAT_STOP_OPTIONS = json.dumps([option.name for option in STOP_OPTIONS["unsat"]])


def test_weekly_digest_ignores_builder_answers_when_counting_stops(tmp_path: Path) -> None:
    path = tmp_path / "answers.db"
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE decisions(question, options, choice, answered_at)")
        db.executemany("INSERT INTO decisions VALUES (?, ?, ?, 1)", [
            ("How should we ship this?", '["Split", "Keep together"]', "Split it into two PRs."),
            ("How should we lint tests?", "[]", "Overrule the lint rule for tests/ only."),
            ("Should we test again?", '["Another round", "Done"]', "Another round"),
            ("How should we handle lint?", '["Overrule the finding"]', "Overrule the finding: disable lint"),
            ("Who should review?", "invalid JSON", "Split"),
            ("How should we resolve this criterion?", _UNSAT_STOP_OPTIONS, "Overrule the finding"),
        ])
    digest = json.loads(render_metrics_json(build_metrics(path)))["weekly_digest"]
    assert digest["decisions"] == {"another_round": 0, "overrule": 0, "split": 0}
    assert digest["overruled_reasons"] == []


def test_weekly_digest_counts_a_lone_partial_run(tmp_path: Path) -> None:
    from tests.test_eval_qa import SINCE, UNTIL, _db, _run

    path = _db(tmp_path)
    with sqlite3.connect(path) as db:
        _run(db, "partial", result="PARTIAL")

    metrics = build_metrics(path, since=SINCE, until=UNTIL)
    assert json.loads(render_metrics_json(metrics))["weekly_digest"]["qa_by_runner"] == [
        dict(runner="codex", passed=0, failed=0, blocked=0, cancelled=0, partial=1,
             lanes=0, lane_hours=0.0, queue_wait_hours=0.0),
    ]


def test_weekly_digest_reconciles_every_outcome_by_runner(tmp_path: Path) -> None:
    from tests.test_eval_qa import _db, _run

    path = _db(tmp_path)
    with sqlite3.connect(path) as db:
        for n, (runner, state, result, scope, at) in enumerate((
            ("a", "reported", "PASS", "smoke", 100),
            ("a", "reported", "PARTIAL", "targeted", 120),
            ("a", "reported", "PARTIAL", "full", 200),
            ("a", "reported", "BLOCKED", "full", 130),
            ("b", "reported", "FAIL", "full", 110),
            ("b", "reported", "BLOCKED", "smoke", 150),
            ("b", "cancelled", None, "full", 160),
            ("a", "running", None, "full", 170),
            ("a", "reported", "PARTIAL", "none", 130),
            ("", "reported", "PARTIAL", "full", 140),
            ("b", "reported", "PARTIAL", "full", 99),
            ("b", "reported", "PARTIAL", "full", 201),
        )):
            _run(db, str(n), ticket=str(n), runner=runner, state=state, result=result, scope=scope, started_at=at)
        db.execute("UPDATE qa_runs SET result='PARTIAL' WHERE state IN ('cancelled', 'running')")
        eligible = dict(db.execute(
            "SELECT runner, count(*) FROM qa_runs WHERE started_at BETWEEN 100 AND 200 "
            "AND scope != 'none' AND runner != '' AND state IN ('reported', 'cancelled') GROUP BY runner"
        ))

    metrics = build_metrics(path, since="1970-01-01T00:01:40Z", until="1970-01-01T00:03:20Z")
    rows = json.loads(render_metrics_json(metrics))["weekly_digest"]["qa_by_runner"]
    outcomes = ("passed", "failed", "blocked", "partial", "cancelled")
    assert [{key: row[key] for key in ("runner", *outcomes)} for row in rows] == [
        dict(runner="a", passed=1, failed=0, blocked=1, partial=2, cancelled=0),
        dict(runner="b", passed=0, failed=1, blocked=1, partial=0, cancelled=1),
    ]
    assert {row["runner"]: sum(row[key] for key in outcomes) for row in rows} == eligible


def test_weekly_digest_groups_windowed_factory_records(tmp_path: Path) -> None:
    from lib import telemetry
    from tests.test_dispatcher import setup
    from tests.test_eval_metrics import _job, _telemetry
    from tests.test_eval_qa import _run

    _, queue = setup(tmp_path, now=[100.0])
    failed = _job(queue, "1", "build", "failed", state="failed")
    update = _job(queue, "2", "update-from-main", "update")
    fallback = _job(queue, "3", "review", "fallback", state="failed")
    _job(queue, "4", "plan", "unpriced", state="failed")
    later_failure = _job(queue, "6", "fix", "later", state="failed")
    outside = _job(queue, "5", "update-from-main", "outside", state="failed")
    stopped = [(event, _job(queue, event, "build", event, state="failed"))
               for event in ("dead", "device-lost", "wall-clock")]
    with sqlite3.connect(queue.path) as db:
        telemetry.ensure_table(db)
        _telemetry(db, failed, {}, tokens=(-80, 1_000_000, -20), tokens_unknown=0)
        _telemetry(db, update, {}, tokens=(2, 2, 2), tokens_unknown=1, cost_usd=0.5)
        _telemetry(db, fallback, {}, tokens=(1_000_000, 0, 0))
        _telemetry(db, later_failure, {}, tokens=(0, 0, 10_000))
        db.execute("UPDATE job_telemetry SET exit_reason='timed out' WHERE job_id=?", (fallback,))
        detail = '{"conflict_files":["a.py"],"rebase":{"overlap":["b.py","a.py"]}}'
        db.execute("UPDATE jobs SET detail=? WHERE action='update-from-main'", (detail,))
        db.execute("UPDATE jobs SET created_at=201 WHERE id=?", (outside,))
        db.executemany("UPDATE jobs SET created_at=99 WHERE id=?", [(job,) for _, job in stopped])
        db.execute("CREATE TABLE account_placements(job_id, account, placed_at)")
        db.executemany("INSERT INTO account_placements VALUES (?, ?, ?)",
                       [(failed, "current", 100), (failed, "retired", "1970-01-01T00:01:30Z")])
        db.execute("CREATE TABLE device_slots(job_id, account)")
        db.executemany("INSERT INTO device_slots VALUES (?, ?)", [(failed, "stale"), (update, "slot")])
        db.executemany(
            "INSERT INTO job_events(job_id,repo,ticket_id,action,recipient,event,detail,recorded_at) "
            "VALUES (?, 'owner/repo','1',?,'claude',?,?,?)",
            [(failed, "build", "submitted-invalid", f"handoff {n}: head {n:040x} on PR #{n} after {n}s", at)
             for n, at in [(101, 100), (102, 200), (103, 99)]]
            + [(update, "update-from-main", "conflict", "files: c.py, a.py", 110),
               (update, "update-from-main", "run-exited", "exit 0", 105),
               (failed, "build", "run-exited", "exit 0", 105),
               (later_failure, "fix", "run-died", "exit 1", 201)]
            + [(job, "build", event, "", 110) for event, job in stopped],
        )
        db.executemany(
            "INSERT INTO decisions(repo,ticket_id,answer_id,position,question,options,choice,answerer,answered_at) "
            "VALUES ('owner/repo','1',?,0,?,?,?,'max',?)",
            [(str(n), q, options, choice, at) for n, (q, options, choice, at) in enumerate((
                ("rebase-conflict:7", "[]", "Conflict: waiting on Max; files: b.py, a.py", 100),
                ("q", _REVIEW_STOP_OPTIONS, "Overrule the finding: stale head: retry later", 100),
                ("q", _REVIEW_STOP_OPTIONS, "OVERRULE the finding stale head: retry later", 200),
                ("missing fixture", _REVIEW_STOP_OPTIONS, "Overrule the finding", 120),
                ("q", _REVIEW_STOP_OPTIONS, "Another round", 110),
                ("q", _UNSAT_STOP_OPTIONS, "Split: file smaller tickets", 150),
                ("q", _REVIEW_STOP_OPTIONS, "Split", 201),
            ))],
        )
        for n, (runner, state, result, scope, at) in enumerate((
            ("a", "reported", "PASS", "smoke", 100), ("a", "reported", "BLOCKED", "full", 100),
            ("a", "cancelled", None, "full", 200), ("b", "reported", "FAIL", "targeted", 110),
            ("b", "reported", "PASS", "none", 110), ("b", "reported", "PASS", "full", 99),
        )):
            _run(db, str(n), ticket=str(n), runner=runner, state=state, result=result, scope=scope, started_at=at)

    metrics = build_metrics(queue.path, since="1970-01-01T00:01:40Z", until="1970-01-01T00:03:20Z")
    assert metrics.weekly_digest.decisions.overrule == 3
    assert json.loads(render_metrics_json(metrics))["weekly_digest"] == {
        "failure_causes": [{"cause": label, "count": count} for label, count in (
            ("submitted-invalid: head <sha> on PR #<n> after <duration>", 2), ("dead", 1), ("device-lost", 1),
            ("failed-unknown", 1), ("timed out", 1),
        )],
        "conflict_files": [{"path": "a.py", "count": 3}, {"path": "b.py", "count": 2},
                           {"path": "c.py", "count": 1}],
        "overruled_reasons": [{"cause": "stale head: retry later", "count": 2}, {"cause": "missing fixture", "count": 1}],
        "decisions": {"another_round": 1, "overrule": 3, "split": 1},
        "qa_by_runner": [
            dict(runner="a", passed=1, failed=0, blocked=1, cancelled=1, partial=0,
                 lanes=0, lane_hours=0.0, queue_wait_hours=0.0),
            dict(runner="b", passed=0, failed=1, blocked=0, cancelled=0, partial=0,
                 lanes=0, lane_hours=0.0, queue_wait_hours=0.0),
        ],
        "account_totals": [
            dict(account="current", jobs=1, tokens_in=0, tokens_cached=1_000_000, tokens_out=0, shadow_usd=0.3),
            dict(account="slot", jobs=1, tokens_in=0, tokens_cached=0, tokens_out=0, shadow_usd=0.5),
            dict(account="unknown", jobs=3, tokens_in=1_000_000, tokens_cached=0, tokens_out=10_000, shadow_usd=3.15),
        ],
    }


@pytest.mark.parametrize("upgrade", [False, True], ids=["telemetry-off", "upgrade-with-telemetry"])
def test_weekly_digest_keeps_account_after_slot_release_and_placement_pruning(tmp_path: Path, upgrade: bool) -> None:
    from dataclasses import replace

    from lib import telemetry
    from lib.device_pool import BALANCE_WINDOW_SECONDS, DevicePool
    from tests.test_device_pool import device, enqueue, make_pool
    from tests.test_eval_metrics import _telemetry

    now = [100.0]
    box = replace(device("box", 1, "claude"), accounts={"claude": "team-plan"})
    pool, queue = make_pool(tmp_path, box, now=now)
    enqueue(queue, "claude", "first")
    job, slot = pool.claim("claude")
    assert slot.account == "team-plan"
    queue.finish(job.id, owner="claude", handoff_comment_id="ready")
    assert pool.release(job.id, owner="claude")
    if upgrade:
        with queue.connect() as db:
            db.execute("ALTER TABLE jobs DROP COLUMN placed_account")
            db.execute(
                "INSERT INTO account_placements(job_id, account, harness, device, placed_at) "
                "VALUES (?, 'previous', 'claude', 'box', '1970-01-01T00:01:30Z')", (job.id,)
            )
            telemetry.ensure_table(db)
            db.execute("ALTER TABLE job_telemetry DROP COLUMN account")
            _telemetry(db, job.id, {}, tokens=(100, 20, 50), cost_usd=0.75)
        pool = DevicePool(queue, pool.config)

    now[0] += BALANCE_WINDOW_SECONDS + 1
    enqueue(queue, "claude", "next")
    assert pool.claim("claude") is not None
    with queue.connect() as db:
        assert not db.execute(
            "SELECT 1 FROM account_placements WHERE job_id=? AND account='team-plan'", (job.id,)
        ).fetchall()

    digest = build_metrics(queue.path, until="1970-01-01T00:01:40Z").weekly_digest
    [total] = digest.account_totals
    assert (total.account, total.jobs) == ("team-plan", 1)
    assert (total.tokens_in, total.tokens_cached, total.tokens_out, total.shadow_usd) == (
        (100, 20, 50, 0.75) if upgrade else (0, 0, 0, 0.0)
    )


def test_weekly_digest_keeps_measured_usage_with_its_account_on_reclaim(tmp_path: Path) -> None:
    from dataclasses import replace

    from lib import telemetry
    from lib.job_state import requeue_link_drop
    from tests.test_device_pool import device, enqueue, make_pool

    boxes = [replace(device(name, 1, "claude"), accounts={"claude": name}) for name in ("first", "second")]
    pool, queue = make_pool(tmp_path, *boxes)
    enqueue(queue, "claude", "retry")
    job, first = pool.claim("claude")
    assert first.account == "first"
    session = telemetry.Session(
        connect=queue.connect, job_id=job.id, bot=first.os_user, repo=job.request.repo,
        harness=first.harness, flags=telemetry.stream_flags(["claude"]), raw_log=None,
        account=first.account, scrub=telemetry.Scrubber({}), log=lambda _: None,
    )
    session.summary.feed({"type": "result", "usage": {"input_tokens": 500}, "total_cost_usd": 0.5}, 100.0)
    session.finish(1)
    queue.finish(job.id, owner="claude", handoff_comment_id=None)
    with queue.connect() as db:
        assert requeue_link_drop(db, job.id, now=100.0, reason="link lost") is not None

    retry, second = pool.claim("claude")
    assert retry.id == job.id and second.account == "second"
    digest = build_metrics(queue.path).weekly_digest
    assert [(row.account, row.jobs, row.tokens_in, row.shadow_usd) for row in digest.account_totals] == [
        ("first", 1, 500, 0.5)
    ]


def test_weekly_digest_groups_legacy_jobs_without_account_columns(tmp_path: Path) -> None:
    from lib import telemetry
    from tests.test_dispatcher import setup
    from tests.test_eval_metrics import _job, _telemetry

    _, queue = setup(tmp_path)
    old_job = _job(queue, "1", "build", "old", state="failed")
    with sqlite3.connect(queue.path) as db:
        telemetry.ensure_table(db)
        _telemetry(db, old_job, {}, tokens=(1_000_000, 0, 0))
        db.execute("ALTER TABLE job_telemetry DROP COLUMN account")
        db.execute("ALTER TABLE job_telemetry DROP COLUMN tokens_unknown")
        db.execute("CREATE TABLE device_slots(job_id)")
        db.execute("CREATE TABLE account_placements(job_id)")
        db.execute(
            "INSERT INTO job_events(job_id,repo,ticket_id,action,recipient,event,detail,recorded_at) "
            "VALUES (?, 'owner/repo','1','build','claude','run-exited','exit 0',200)", (old_job,)
        )
    metrics = build_metrics(queue.path)
    digest = json.loads(render_metrics_json(metrics))["weekly_digest"]
    assert digest["account_totals"] == [
        dict(account="unknown", jobs=1, tokens_in=1_000_000, tokens_cached=0, tokens_out=0, shadow_usd=3.0)
    ]
    assert digest["failure_causes"] == [{"cause": "run-exited", "count": 1}]
    assert build_metrics(queue.path, until="1970-01-01T00:03:19Z").weekly_digest.failure_causes == ()


def test_weekly_digest_with_missing_sources_and_legacy_columns(tmp_path: Path) -> None:
    path = tmp_path / "old.db"
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE decisions(choice, answered_at)")
        db.execute("INSERT INTO decisions VALUES ('Overrule', 1)")
    digest = json.loads(render_metrics_json(build_metrics(path)))["weekly_digest"]
    assert digest == {
        "failure_causes": [], "conflict_files": [],
        "overruled_reasons": [],
        "decisions": {"another_round": 0, "overrule": 0, "split": 0},
        "qa_by_runner": [], "account_totals": [],
    }


def test_weekly_digest_separates_lane_hours_from_queue_wait(tmp_path: Path) -> None:
    from tests.test_dispatcher import setup
    from tests.test_eval_qa import DAY, SINCE, UNTIL, _run

    hour = 3600.0
    _, queue = setup(tmp_path)
    with sqlite3.connect(queue.path) as db:
        _run(db, "cloud", runner="a", minutes=180, started_at=DAY)
        _run(db, "local", runner="c", minutes=60, started_at=DAY)
        _run(db, "old", runner="b", minutes=60, started_at=DAY - 7 * 24 * hour)
        db.executemany(
            "INSERT INTO qa_lanes (lane_id, run_id, job_id, slice, kind, lane_no, scenarios, commit_sha,"
            " base_commit, runner, agent_id, state, attempt, started_at, finished_at)"
            " VALUES (?, ?, 'job', ?, 'head', 1, '[]', 'h', 'b', ?, ?, ?, 1, ?, ?)",
            [
                ("overlap-1", "cloud", 1, "a", "agent-1", "reported", DAY + hour, DAY + 2 * hour),
                ("overlap-2", "cloud", 2, "a", "agent-2", "reported", DAY + 1.5 * hour, DAY + 2.5 * hour),
                ("moved", "cloud", 3, "b", "agent-3", "reported", DAY + 2.5 * hour, DAY + 4 * hour),
                ("queued", "cloud", 4, "a", None, "launching", DAY, None),
                ("outside", "old", 1, "b", "agent-4", "reported", DAY - 7 * 24 * hour, DAY - 7 * 24 * hour + hour),
            ],
        )

    def runners() -> list[dict[str, object]]:
        metrics = build_metrics(queue.path, since=SINCE, until=UNTIL)
        return json.loads(render_metrics_json(metrics))["weekly_digest"]["qa_by_runner"]

    counts = dict(passed=1, failed=0, blocked=0, cancelled=0, partial=0)
    none = dict(passed=0, failed=0, blocked=0, cancelled=0, partial=0)
    assert runners() == [
        dict(runner="a", **counts, lanes=2, lane_hours=2.0, queue_wait_hours=1.0),
        dict(runner="b", **none, lanes=1, lane_hours=1.5, queue_wait_hours=0.0),
        dict(runner="c", **counts, lanes=0, lane_hours=0.0, queue_wait_hours=0.0),
    ]
    with sqlite3.connect(queue.path) as db:
        db.execute("DROP TABLE qa_lanes")
    assert runners() == [
        dict(runner="a", **counts, lanes=0, lane_hours=0.0, queue_wait_hours=0.0),
        dict(runner="c", **counts, lanes=0, lane_hours=0.0, queue_wait_hours=0.0),
    ]


def test_weekly_digest_ranks_repeated_causes_and_paths(tmp_path: Path) -> None:
    path = tmp_path / "rankings.db"
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE decisions(question, options, choice, answered_at)")
        for name in ("f", "e", "d", "c", "b", "a", "f"):
            db.execute("INSERT INTO decisions VALUES ('q', ?, ?, 1)",
                       (_REVIEW_STOP_OPTIONS, f"Overrule the finding: reason {name}"))
            db.execute("INSERT INTO decisions VALUES ('rebase-conflict:1', '[]', ?, 1)", (f"files: {name}.py",))
        db.execute("CREATE TABLE job_events(event, detail, recorded_at)")
        gate_failure = "local_gate failed: exit 1"
        db.executemany(
            "INSERT INTO job_events VALUES ('local-gate-failed', ?, 1)",
            [(f"handoff 111: {gate_failure}",), (f"handoff 222: at {'b' * 40}: {gate_failure}",)],
        )
    digest = build_metrics(path).weekly_digest
    assert [(r.path, r.count) for r in digest.conflict_files] == [
        ("f.py", 2), ("a.py", 1), ("b.py", 1), ("c.py", 1), ("d.py", 1),
    ]
    assert [(r.cause, r.count) for r in digest.overruled_reasons] == [
        ("reason f", 2), ("reason a", 1), ("reason b", 1), ("reason c", 1), ("reason d", 1),
    ]
    assert [(r.cause, r.count) for r in digest.failure_causes] == [
        ("local-gate-failed: local_gate failed: exit 1", 2),
    ]


def _failure_counts(path: Path, **window: str) -> dict[str, int]:
    return {row.cause: row.count for row in build_metrics(path, **window).weekly_digest.failure_causes}


def test_digest_helpers_read_legacy_timestamps_on_fresh_connections(tmp_path: Path) -> None:
    from lib import eval_report

    path = tmp_path / "legacy.db"
    window = eval_report.MetricWindow(100, 100)
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE jobs(id, state, created_at, finished_at)")
        db.execute("INSERT INTO jobs VALUES ('j', 'failed', '1970-01-01 00:01:40', 100)")
        db.execute("CREATE TABLE account_placements(job_id, account, placed_at)")
        db.executemany("INSERT INTO account_placements VALUES ('j', ?, ?)", [
            ("current", 100), ("old", "1970-01-01 00:01:39"),
        ])

    with sqlite3.connect(path) as db:
        assert list(eval_report._digest_rows(db, "jobs", "id", "created_at", window)) == [("j",)]
    with sqlite3.connect(path) as db:
        assert eval_report._placed_accounts(db) == {"j": "current"}
    with sqlite3.connect(path) as db:
        assert eval_report._failed_jobs(db)["j"].created == 100
    with sqlite3.connect(path) as db:
        assert eval_report._account_totals(db, window) == (eval_report.AccountTotals("current", jobs=1),)
    with sqlite3.connect(path) as db:
        assert eval_report._weekly_digest(db, window).failure_causes == (eval_report.CauseCount("failed-unknown", 1),)


def test_digest_windows_legacy_job_and_event_timestamps(tmp_path: Path) -> None:
    from tests.test_dispatcher import setup
    from tests.test_eval_metrics import _job

    _, queue = setup(tmp_path)
    with sqlite3.connect(queue.path) as db:
        db.execute("DROP TRIGGER jobs_times_update")
    for key, stamp in (("before", "2026-11-26 22:15:57"), ("inside", "2026-11-26 22:15:58"),
                       ("after", "2026-11-26 22:15:59"), ("unreadable", "bad")):
        job = _job(queue, key, "update-from-main", key, state="failed")
        with sqlite3.connect(queue.path) as db:
            db.execute("UPDATE jobs SET created_at=?, detail=? WHERE id=?",
                       (stamp, json.dumps({"conflict_files": [key]}), job))
            if key != "inside":
                continue
            db.execute(
                "INSERT INTO job_events(job_id,repo,ticket_id,action,recipient,event,detail,recorded_at) "
                "VALUES ('older-run','owner/repo','1','fix','claude','dead','',?)", (stamp,)
            )
    bound = "2026-11-26T22:15:58Z"
    digest = build_metrics(queue.path, since=bound, until=bound).weekly_digest
    assert [(r.cause, r.count) for r in digest.failure_causes] == [("dead", 1), ("failed-unknown", 1)]
    assert [r.path for r in digest.conflict_files] == ["inside"]
    assert sum(r.jobs for r in digest.account_totals) == 1


def test_digest_groups_failure_kinds_despite_per_run_details(tmp_path: Path) -> None:
    path = tmp_path / "causes.db"
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE job_events(job_id, event, detail, recorded_at)")
        for n in (1, 2):
            db.executemany("INSERT INTO job_events VALUES (?, ?, ?, 100)", (
                (f"dead-{n}", "dead", f"runner pid {4310 + n} and its worker are gone; failed for T6"),
                ("review", "submitted-invalid", f"handoff {100 + n}: round={n}/3 is not {n + 1}/3"),
                (f"clock-{n}", "wall-clock", f"its command on pc{n} ran past its {n}-minute wall-clock "
                 f"budget; stopped with SIGTERM after {n}.0 minutes (0.0{n} slot-hours lost)"),
                (f"drop-{n}", "link-drop", f"pc{n}: no certain answer for 2 minutes; worker tag {n:032x}"),
                (f"usage-{n}", "usage-limit", f"usage limit until 2026-11-26 22:1{n} UTC"),
            ))
    assert _failure_counts(path) == {
        "dead": 2, "link-drop": 2, "submitted-invalid: round mismatch": 2,
        "usage-limit": 2, "wall-clock": 2,
    }


def test_digest_counts_a_run_failure_once_across_windows_and_requeues(tmp_path: Path) -> None:
    path = tmp_path / "occurrences.db"
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE job_events(job_id, event, detail, recorded_at)")
        db.executemany("INSERT INTO job_events VALUES (?, ?, ?, ?)", [
            ("clock", "wall-clock", "its command on box ran past its 2-minute wall-clock budget", 100),
            ("clock", "run-died", "orch job run's command on box: killed by SIGTERM", 110),
            ("retry", "run-died", "orch job run's command on pc: exit 3", 100),
            ("retry", "dead", "orch job run's command ended (orch job run's command on pc: exit 3) "
             "without orch job done and its slot is free; failed for T6", 110),
            ("retry", "requeued", "released", 120),
            ("retry", "run-died", "orch job run's command on pc: exit 4", 130),
            ("retry", "submitted-invalid", "handoff 111: wrong kind", 130),
            ("retry", "submitted-invalid", "handoff 222: wrong kind", 140),
        ])
    assert _failure_counts(path) == {
        "submitted-invalid: wrong kind": 2, "wall-clock": 1, "run-died: exit 3": 1, "run-died: exit 4": 1,
    }
    assert _failure_counts(path, since="1970-01-01T00:01:45Z") == {
        "submitted-invalid: wrong kind": 2, "run-died: exit 4": 1,
    }


@pytest.mark.parametrize("kind", ["submitted-invalid", "pre-ready-failed", "local-gate-failed"])
def test_digest_counts_a_rejected_handoff_once_when_the_job_finishes_later(tmp_path: Path, kind: str) -> None:
    from tests.test_dispatcher import setup
    from tests.test_eval_metrics import _job

    now = [100.0]
    _, queue = setup(tmp_path, now)
    job = _job(queue, "1", "build", "handoff", state="running")
    queue.record_invalid_handoff(job, owner="claude", comment_id="111", detail="rejected", event=kind)
    now[0] = 101.0
    queue.finish(job, owner="claude", handoff_comment_id=None)

    assert _failure_counts(queue.path) == {f"{kind}: rejected": 1}
    assert _failure_counts(queue.path, since="1970-01-01T00:01:41Z") == {}


@pytest.mark.parametrize("boundary", ["requeued", "released-claimed"])
def test_digest_keeps_a_later_failed_attempt_after_a_handoff_rejection(tmp_path: Path, boundary: str) -> None:
    from tests.test_dispatcher import setup
    from tests.test_eval_metrics import _job

    _, queue = setup(tmp_path)
    job = _job(queue, "1", "build", "retry", state="failed")
    with sqlite3.connect(queue.path) as db:
        db.execute("UPDATE jobs SET finished_at=101 WHERE id=?", (job,))
        db.executemany(
            "INSERT INTO job_events(job_id,repo,ticket_id,action,recipient,event,detail,recorded_at) "
            "VALUES (?, 'owner/repo','1','build','claude',?,'',100)",
            [(job, "submitted-invalid"), (job, boundary)],
        )
    assert _failure_counts(queue.path) == {"submitted-invalid": 1, "failed-unknown": 1}
    assert _failure_counts(queue.path, since="1970-01-01T00:01:41Z") == {"failed-unknown": 1}


def test_digest_windows_eventless_jobs_by_finish_time(tmp_path: Path) -> None:
    from tests.test_dispatcher import setup
    from tests.test_eval_metrics import _job

    _, queue = setup(tmp_path)
    job = _job(queue, "1", "build", "failed", state="failed")
    with sqlite3.connect(queue.path) as db:
        db.execute("UPDATE jobs SET finished_at=200 WHERE id=?", (job,))
    assert _failure_counts(queue.path, since="1970-01-01T00:03:20Z") == {"failed-unknown": 1}
    assert _failure_counts(queue.path, until="1970-01-01T00:03:19Z") == {}


def test_digest_records_real_timeout_at_finish(tmp_path: Path) -> None:
    from tests.test_dispatcher import setup
    from tests.test_eval_metrics import _job

    now = [100.0]
    dispatcher, queue = setup(tmp_path, now)
    _job(queue, "1", "build", "timeout", state="queued")
    now[0] += 3600
    dispatcher.reconcile_jobs()
    assert _failure_counts(queue.path, since="1970-01-01T01:01:40Z") == {"timed-out": 1}
    assert _failure_counts(queue.path, until="1970-01-01T01:01:39Z") == {}


def test_digest_counts_preflight_retries_and_their_run_companions(tmp_path: Path) -> None:
    path = tmp_path / "retries.db"
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE job_events(job_id, event, detail, recorded_at)")
        db.executemany("INSERT INTO job_events VALUES ('retried', ?, '', ?)", (
            ("signed-out", 100), ("run-died", 101), ("requeued-signed-out", 102),
            ("requeued-signed-out", 103),
            ("requeued-unreachable", 104), ("requeued-unstarted", 105),
            ("run-died", 106), ("requeued-early-exit", 107),
            ("usage-limit", 108), ("run-died", 109), ("requeued-usage-limit", 110),
        ))
    assert _failure_counts(path) == {
        "signed-out": 2, "device-unreachable": 1, "requeued-unstarted": 1,
        "requeued-early-exit": 1, "usage-limit": 1,
    }
    assert _failure_counts(path, since="1970-01-01T00:01:42Z")["signed-out"] == 1


def _seed_scorecard_schema(db: sqlite3.Connection) -> None:
    db.executescript(
        """
        CREATE TABLE jobs (
            id TEXT PRIMARY KEY, repo TEXT NOT NULL, ticket_id TEXT NOT NULL, action TEXT NOT NULL,
            recipient TEXT, source_comment_id TEXT, head TEXT, state TEXT NOT NULL, detail TEXT, created_at REAL NOT NULL
        );
        CREATE TABLE job_exposure (job_id TEXT PRIMARY KEY, harness TEXT, model TEXT, effort TEXT);
        CREATE TABLE job_telemetry (
            job_id TEXT PRIMARY KEY, harness TEXT, started_at REAL DEFAULT 0, elapsed_seconds REAL,
            tool_calls TEXT DEFAULT '{}', cost_usd REAL, cost_estimated INTEGER,
            tokens_unknown INTEGER, tokens_in INTEGER, tokens_cached INTEGER, tokens_out INTEGER
        );
        CREATE TABLE verdict_heads (
            repo TEXT NOT NULL, ticket_id TEXT NOT NULL, comment_id TEXT NOT NULL,
            head TEXT NOT NULL, review_round INTEGER, posted_at REAL, verdict TEXT
        );
        CREATE TABLE ship_intents (repo TEXT NOT NULL, ticket_id TEXT NOT NULL, comment_id TEXT NOT NULL);
        CREATE TABLE review_events (
            repo TEXT NOT NULL, ticket_id TEXT NOT NULL, comment_id TEXT NOT NULL, outcome TEXT NOT NULL
        );
        """
    )


def test_model_scorecard_aggregates_roles_dimensions_and_verdicts(tmp_path: Path) -> None:
    path = tmp_path / "scorecard.db"
    plan_detail = json.dumps({"routing": {"planner": "claude", "plan_model": "claude-opus-4-6", "plan_effort": "high"}})
    build_detail = json.dumps({"routing": {"builder": "claude", "builder_model": "claude-sonnet-4-6", "builder_effort": "medium"}})
    mismatched_review = json.dumps({"routing": {"reviewer": "gemini", "reviewer_model": "gemini-2.5-pro", "reviewer_effort": "low"}})
    with sqlite3.connect(path) as db:
        _seed_scorecard_schema(db)
        db.executemany(
            "INSERT INTO jobs(id, repo, ticket_id, action, recipient, state, detail, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            [
                ("p1", "Owner/Repo", "1", "plan", "claude", "done", plan_detail, 100.0),
                ("b1", "owner/repo", "1", "build", "claude", "done", "{}", 110.0),
                ("f1", "owner/repo", "1", "fix", "claude", "failed", "{}", 120.0),
                ("b2", "owner/repo", "2", "build", "claude", "done", build_detail, 130.0),
                ("r1", "owner/repo", "1", "review", "codex", "done", "{}", 140.0),
                ("r2", "owner/repo", "2", "review", "codex", "done", "{}", 150.0),
                ("r3", "owner/repo", "3", "review", "codex", "done", mismatched_review, 160.0),
                ("skip-merge", "owner/repo", "1", "fix", "claude", "done", '{"kind":"merge-only"}', 125.0),
                ("skip-queued", "owner/repo", "1", "build", "claude", "queued", "{}", 125.0),
                ("skip-running", "owner/repo", "1", "build", "claude", "running", "{}", 125.0),
                ("skip-cancelled", "owner/repo", "1", "build", "claude", "cancelled", "{}", 125.0),
                ("skip-update", "owner/repo", "1", "update-from-main", "claude", "done", "{}", 125.0),
                ("skip-before", "owner/repo", "9", "build", "claude", "done", build_detail, 99.0),
                ("skip-after", "owner/repo", "10", "build", "claude", "done", build_detail, 201.0),
            ],
        )
        db.executemany(
            "INSERT INTO job_exposure VALUES (?, ?, ?, ?)",
            [
                ("b1", "claude", "claude-sonnet-4-6", "medium"),
                ("f1", "claude", "claude-sonnet-4-6", "medium"),
                ("r1", "codex", "gpt-5.4", "xhigh"),
                ("r2", "codex", "gpt-5.4", "xhigh"),
            ],
        )
        db.executemany(
            "INSERT INTO job_telemetry(job_id, harness, elapsed_seconds, cost_usd, cost_estimated, "
            "tokens_unknown, tokens_in, tokens_cached, tokens_out) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                ("p1", "claude", 60.0, 1.25, 0, 0, 0, 0, 0),
                ("b1", "claude", 120.0, 2.0, 0, 0, 0, 0, 0),
                ("f1", "claude", 180.0, 1.0, 0, 0, 0, 0, 0),
                ("b2", "claude", 240.0, None, None, 0, 1_000_000, 0, 0),
                ("r1", "codex", 30.0, 0.5, 0, 0, 0, 0, 0),
                ("r2", "codex", 90.0, 0.5, 0, 0, 0, 0, 0),
            ],
        )
        db.executemany(
            "INSERT INTO verdict_heads VALUES (?, ?, ?, ?, ?, ?, ?)",
            [
                ("owner/repo", "1", "c1", "aaaa", 1, 145.0, "APPROVE"),
                ("owner/repo", "2", "c2", "bbbb", None, 155.0, "REVISE"),
                ("owner/repo", "2", "c3", "cccc", None, 165.0, None),
            ],
        )
        db.executemany(
            "INSERT INTO ship_intents VALUES ('owner/repo', ?, ?)",
            [("1", "c1"), ("2", "c3")],
        )
        db.execute("INSERT INTO review_events VALUES ('owner/repo', '2', 'c2', 'queued-review-fix')")

    metrics = build_metrics(path, since="1970-01-01T00:01:40Z", until="1970-01-01T00:03:20Z")
    expected = (
        ModelScorecardRow("plan", "claude", "claude-opus-4-6", "high", 1, 1, 100.0, 1.0, 0.0, 60.0, 1.25, 0.0, 0.0),
        ModelScorecardRow("build", "claude", "claude-sonnet-4-6", "medium", 3, 2, 50.0, 1.5, 33.3333, 180.0, 3.0, 333333.3333, 0.0),
        ModelScorecardRow("review", "codex", "gpt-5.4", "xhigh", 2, 2, 50.0, 1.5, 0.0, 60.0, 0.5, 0.0, 0.0),
        ModelScorecardRow("review", "codex", "unknown", "unknown", 1, 1, None, None, 0.0, None, None, None, 0.0),
    )
    assert metrics.model_scorecard == expected
    assert json.loads(render_metrics_json(metrics))["model_scorecard"] == [
        dict(
            role=r.role, harness=r.harness, model=r.model, effort=r.effort, jobs=r.jobs,
            tickets=r.tickets, r1_approve_pct=r.r1_approve_pct, avg_review_rounds=r.avg_review_rounds,
            fail_pct=r.fail_pct, median_elapsed_seconds=r.median_elapsed_seconds,
            shadow_usd_per_ticket=r.shadow_usd_per_ticket, avg_total_tokens=r.avg_total_tokens,
            exit0_fail_pct=r.exit0_fail_pct, escape_pct=r.escape_pct,
        )
        for r in expected
    ]


def test_model_scorecard_zero_division_and_legacy_schema_guards(tmp_path: Path) -> None:
    zero_db = tmp_path / "zeros.db"
    with sqlite3.connect(zero_db) as db:
        _seed_scorecard_schema(db)
        db.executemany(
            "INSERT INTO jobs(id, repo, ticket_id, action, recipient, state, detail, created_at) "
            "VALUES (?, 'owner/repo', ?, 'build', 'unknown', 'done', '{}', 100.0)",
            [("j1", "1"), ("j2", "2"), ("j3", "3")],
        )
        db.executemany(
            "INSERT INTO job_telemetry(job_id, harness, elapsed_seconds, cost_usd, cost_estimated, "
            "tokens_unknown, tokens_in, tokens_cached, tokens_out) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [("j2", "unknown", -5.0, -2.0, 0, 1, 0, 0, 0), ("j3", "unknown", None, None, None, 0, 1000, 0, 0)],
        )
    assert build_metrics(zero_db).model_scorecard == (
        ModelScorecardRow("build", "unknown", "unknown", "unknown", 3, 3, None, None, 0.0, None, None, 1000.0, 0.0),
    )

    empty_db = tmp_path / "empty.db"
    with sqlite3.connect(empty_db):
        pass
    empty_metrics = build_metrics(empty_db)
    assert empty_metrics.model_scorecard == ()
    assert json.loads(render_metrics_json(empty_metrics))["model_scorecard"] == []

    legacy_db = tmp_path / "legacy.db"
    with sqlite3.connect(legacy_db) as db:
        db.executescript(
            """
            CREATE TABLE jobs (id, repo, ticket_id, action, recipient, source_comment_id, head, state, detail, created_at);
            INSERT INTO jobs VALUES ('j1', 'owner/repo', '7', 'build', NULL, NULL, NULL, 'failed', NULL, '1970-01-01 00:01:40');
            CREATE TABLE job_exposure (job_id, model);
            INSERT INTO job_exposure VALUES ('j1', 'claude-opus-4-6');
            CREATE TABLE verdict_heads (repo, ticket_id, comment_id, head);
            INSERT INTO verdict_heads VALUES ('owner/repo', '7', 'c7', 'deadbeef');
            CREATE TABLE ship_holds (repo, ticket_id, approve_comment_id);
            INSERT INTO ship_holds VALUES ('owner/repo', '7', 'c7');
            """
        )
    assert build_metrics(legacy_db).model_scorecard == (
        ModelScorecardRow("build", "unknown", "claude-opus-4-6", "unknown", 1, 1, 100.0, 1.0, 100.0, None, None, None, 0.0),
    )


def test_model_scorecard_negative_token_guards(tmp_path: Path) -> None:
    path = tmp_path / "negative_tokens.db"
    with sqlite3.connect(path) as db:
        _seed_scorecard_schema(db)
        db.executemany(
            "INSERT INTO jobs(id, repo, ticket_id, action, recipient, state, detail, created_at) "
            "VALUES (?, 'owner/repo', ?, 'build', 'claude', 'done', '{}', 100.0)",
            [("all-neg", "1"), ("cached-gt-in", "2"), ("mixed", "3")],
        )
        db.executemany(
            "INSERT INTO job_exposure VALUES (?, 'claude', ?, 'medium')",
            [("all-neg", "model-all-neg"), ("cached-gt-in", "model-cached-gt-in"), ("mixed", "model-mixed")],
        )
        db.executemany(
            "INSERT INTO job_telemetry(job_id, harness, elapsed_seconds, cost_usd, cost_estimated, "
            "tokens_unknown, tokens_in, tokens_cached, tokens_out) VALUES (?, 'claude', 10.0, NULL, NULL, 0, ?, ?, ?)",
            [
                ("all-neg", -500, -100, -50),
                ("cached-gt-in", 200_000, 1_000_000, -50_000),
                ("mixed", -1_000_000, -200_000, 100_000),
            ],
        )
    rows = {row.model: row for row in build_metrics(path).model_scorecard}
    assert rows["model-all-neg"].shadow_usd_per_ticket is None
    assert rows["model-cached-gt-in"].shadow_usd_per_ticket == 0.3
    assert rows["model-mixed"].shadow_usd_per_ticket == 1.5


def test_model_scorecard_reads_sidecar_detail_strictly_read_only(tmp_path: Path) -> None:
    from lib import job_detail

    state_dir = tmp_path / "ro"
    state_dir.mkdir()
    path = state_dir / "orch.db"
    routing = {"routing": {"builder": "claude", "builder_model": "claude-opus-4-6", "builder_effort": "high"}}
    job_detail.write(state_dir, "j1", routing)
    stored = json.dumps({"spilled": ["routing"]})
    with sqlite3.connect(path) as db:
        _seed_scorecard_schema(db)
        db.execute(
            "INSERT INTO jobs(id, repo, ticket_id, action, recipient, state, detail, created_at) "
            "VALUES ('j1', 'owner/repo', '1', 'build', 'claude', 'done', ?, 100.0)",
            (stored,),
        )
        db.execute(
            "INSERT INTO job_telemetry(job_id, harness, elapsed_seconds, cost_usd, cost_estimated, "
            "tokens_unknown, tokens_in, tokens_cached, tokens_out) VALUES ('j1', 'claude', 42.0, 0.75, 0, 0, 0, 0, 0)"
        )

    before_sha = hashlib.sha256(path.read_bytes()).hexdigest()
    before_entries = sorted(p.relative_to(state_dir).as_posix() for p in state_dir.rglob("*"))
    path.chmod(stat.S_IRUSR)
    state_dir.chmod(stat.S_IRUSR | stat.S_IXUSR)
    try:
        payload = json.loads(render_metrics_json(build_metrics(path)))
        assert payload["model_scorecard"] == [
            dict(
                role="build", harness="claude", model="claude-opus-4-6", effort="high",
                jobs=1, tickets=1, r1_approve_pct=None, avg_review_rounds=None,
                fail_pct=0.0, median_elapsed_seconds=42.0, shadow_usd_per_ticket=0.75,
                avg_total_tokens=0.0, exit0_fail_pct=0.0, escape_pct=None,
            )
        ]
        assert hashlib.sha256(path.read_bytes()).hexdigest() == before_sha
        assert sorted(p.relative_to(state_dir).as_posix() for p in state_dir.rglob("*")) == before_entries
    finally:
        state_dir.chmod(stat.S_IRWXU)
        path.chmod(stat.S_IRUSR | stat.S_IWUSR)


def test_model_scorecard_ignores_rejected_edited_approvals_in_dispatcher_flow(tmp_path: Path) -> None:
    from dataclasses import replace

    from tests.test_dispatcher import (
        READY,
        VERDICT,
        CIResult,
        comment,
        seed_builder_job,
        setup,
        ticket,
    )

    dispatcher, queue = setup(tmp_path, now=[100.0])
    seed_builder_job(queue)
    head = "a" * 40
    dispatcher.process(
        ticket(
            comment(f"ready-{head}", READY.format(head=head), author="claude-login"),
            head=head,
            ci={head: CIResult("success")},
        )
    )
    review = queue.claim("codex")
    assert review is not None
    queue.finish(review.id, owner="codex", handoff_comment_id="verdict-clean")

    clean_revise = comment(
        "verdict-clean",
        VERDICT.format(round="1/3", head=head, verdict="REVISE", risk="high"),
        author="codex-login",
        created_at=105.0,
    )
    edited_r1 = replace(
        comment(
            "verdict-edited-r1",
            VERDICT.format(round="1/3", head=head, verdict="APPROVE", risk="high"),
            author="codex-login",
            created_at=106.0,
        ),
        edited_at=107.0,
    )
    edited_r12 = replace(
        comment(
            "verdict-edited-r12",
            VERDICT.format(round="12/3", head=head, verdict="APPROVE", risk="high"),
            author="codex-login",
            created_at=108.0,
        ),
        edited_at=109.0,
    )
    dispatcher.process(
        ticket(clean_revise, edited_r1, edited_r12, head=head, ci={head: CIResult("success")})
    )

    with queue.connect() as db:
        outcomes = dict(
            db.execute(
                "SELECT comment_id, outcome FROM handled_comments WHERE repo = 'owner/repo' AND ticket_id = '42'"
            ).fetchall()
        )
        state = db.execute(
            "SELECT workflow_state, review_round FROM ticket_state WHERE repo = 'owner/repo' AND ticket_id = '42'"
        ).fetchone()
    assert outcomes["verdict-clean"] == "queued-review-fix"
    assert outcomes["verdict-edited-r1"] == "rejected-edited"
    assert outcomes["verdict-edited-r12"] == "rejected-edited"
    assert tuple(state) == ("fixing", 1)

    rows = {(row.role, row.harness): row for row in build_metrics(queue.path).model_scorecard}
    assert (rows[("build", "claude")].r1_approve_pct, rows[("build", "claude")].avg_review_rounds) == (0.0, 1.0)
    assert (rows[("review", "codex")].r1_approve_pct, rows[("review", "codex")].avg_review_rounds) == (0.0, 1.0)


def test_model_scorecard_verdict_evidence_sources_and_rejected_filtering(tmp_path: Path) -> None:
    path = tmp_path / "verdict_evidence.db"
    with sqlite3.connect(path) as db:
        _seed_scorecard_schema(db)
        db.executescript(
            """
            CREATE TABLE ship_holds (
                repo TEXT NOT NULL, ticket_id TEXT NOT NULL, approve_comment_id TEXT NOT NULL
            );
            CREATE TABLE verdict_acceptances (
                repo TEXT NOT NULL, ticket_id TEXT NOT NULL, comment_id TEXT NOT NULL
            );
            CREATE TABLE handled_comments (
                repo TEXT NOT NULL, ticket_id TEXT NOT NULL, comment_id TEXT NOT NULL, outcome TEXT NOT NULL
            );
            """
        )
        jobs = [
            ("j-rej", "only-rejected", "m-only-rejected"),
            ("j-hold", "ship-hold", "m-approvals"),
            ("j-acc", "verdict-acceptance", "m-approvals"),
            ("j-held-base", "held-base", "m-approvals"),
            ("j-rep", "rev-repeat", "m-revises"),
            ("j-unsat", "rev-unsat", "m-revises"),
            ("j-cap", "rev-capped", "m-revises"),
            ("j-ans", "rev-answered", "m-revises"),
            ("j-null", "null-round", "m-null-round"),
        ]
        db.executemany(
            "INSERT INTO jobs(id, repo, ticket_id, action, recipient, state, detail, created_at) "
            "VALUES (?, 'owner/repo', ?, 'build', 'claude', 'done', '{}', 100.0)",
            [(job_id, ticket_id) for job_id, ticket_id, _ in jobs],
        )
        db.executemany(
            "INSERT INTO job_exposure VALUES (?, 'claude', ?, 'medium')",
            [(job_id, model) for job_id, _, model in jobs],
        )
        db.executemany(
            "INSERT INTO verdict_heads VALUES ('owner/repo', ?, ?, 'aaaa', ?, ?, ?)",
            [
                ("only-rejected", "rej-edited-approve", 1, 101.0, "APPROVE"),
                ("only-rejected", "rej-unreg-revise", 2, 102.0, "REVISE"),
                ("only-rejected", "rej-stale-approve", 3, 103.0, "APPROVE"),
                ("only-rejected", "rej-over-cap-revise", 4, 104.0, "REVISE"),
                ("ship-hold", "c-hold", 1, 105.0, "APPROVE"),
                ("verdict-acceptance", "c-acc", 1, 106.0, "APPROVE"),
                ("held-base", "c-held-base", 1, 107.0, "APPROVE"),
                ("rev-repeat", "c-rep", 1, 108.0, "REVISE"),
                ("rev-repeat", "c-blocked", 5, 109.0, "BLOCKED"),
                ("rev-unsat", "c-unsat", 1, 110.0, "REVISE"),
                ("rev-capped", "c-cap", 1, 111.0, "REVISE"),
                ("rev-answered", "c-ans", 1, 112.0, "REVISE"),
                ("null-round", "rej-before-1", None, 113.0, "REVISE"),
                ("null-round", "rej-before-2", None, 114.0, "APPROVE"),
                ("null-round", "acc-after-rej", None, 115.0, "APPROVE"),
            ],
        )
        db.execute("INSERT INTO ship_holds VALUES ('owner/repo', 'ship-hold', 'c-hold')")
        db.execute("INSERT INTO verdict_acceptances VALUES ('owner/repo', 'verdict-acceptance', 'c-acc')")
        db.execute("INSERT INTO ship_intents VALUES ('owner/repo', 'null-round', 'acc-after-rej')")
        db.executemany(
            "INSERT INTO review_events VALUES ('owner/repo', ?, ?, ?)",
            [
                ("held-base", "c-held-base", "held-base-update"),
                ("rev-repeat", "c-rep", "waiting-max-repeat"),
                ("rev-repeat", "c-blocked", "blocked-review"),
                ("rev-unsat", "c-unsat", "waiting-max-unsat"),
                ("rev-capped", "c-cap", "capped-review"),
                ("rev-answered", "c-ans", "answered-fix"),
            ],
        )
        db.executemany(
            "INSERT INTO handled_comments VALUES ('owner/repo', ?, ?, ?)",
            [
                ("only-rejected", "rej-edited-approve", "rejected-edited"),
                ("only-rejected", "rej-unreg-revise", "rejected-unregistered-verdict"),
                ("only-rejected", "rej-stale-approve", "stale-approve"),
                ("only-rejected", "rej-over-cap-revise", "rejected-over-cap"),
                ("null-round", "rej-before-1", "rejected-unregistered-verdict"),
                ("null-round", "rej-before-2", "rejected-edited"),
            ],
        )

    rows = {row.model: row for row in build_metrics(path).model_scorecard}
    assert (rows["m-only-rejected"].r1_approve_pct, rows["m-only-rejected"].avg_review_rounds) == (None, None)
    assert (rows["m-approvals"].r1_approve_pct, rows["m-approvals"].avg_review_rounds) == (100.0, 1.0)
    assert (rows["m-revises"].r1_approve_pct, rows["m-revises"].avg_review_rounds) == (0.0, 1.0)
    assert (rows["m-null-round"].r1_approve_pct, rows["m-null-round"].avg_review_rounds) == (100.0, 1.0)
    work = {row["id"]: row for row in build_metrics(path).outcome_work["outcomes"]}
    assert (work["owner/repo#null-round"]["first_decision"], work["owner/repo#null-round"]["rounds"]["value"]) == (
        "approve", 1
    )
    assert (work["owner/repo#only-rejected"]["first_decision"], work["owner/repo#only-rejected"]["rounds"]["value"]) == (
        "unknown", 0
    )

    legacy = tmp_path / "legacy_no_review_events.db"
    with sqlite3.connect(legacy) as db:
        db.executescript(
            """
            CREATE TABLE jobs (
                id TEXT PRIMARY KEY, repo TEXT NOT NULL, ticket_id TEXT NOT NULL, action TEXT NOT NULL,
                recipient TEXT, source_comment_id TEXT, head TEXT, state TEXT NOT NULL, detail TEXT,
                created_at REAL NOT NULL
            );
            CREATE TABLE verdict_heads (
                repo TEXT NOT NULL, ticket_id TEXT NOT NULL, comment_id TEXT NOT NULL,
                head TEXT NOT NULL, review_round INTEGER, posted_at TEXT, verdict TEXT
            );
            CREATE TABLE handled_comments (
                repo TEXT NOT NULL, ticket_id TEXT NOT NULL, comment_id TEXT NOT NULL, outcome TEXT NOT NULL
            );
            CREATE TABLE ship_intents (repo TEXT NOT NULL, ticket_id TEXT NOT NULL, comment_id TEXT NOT NULL);
            """
        )
        db.execute(
            "INSERT INTO jobs VALUES ('j1', 'owner/repo', '1', 'build', 'claude', NULL, NULL, 'done', '{}', 100.0)"
        )
        db.executemany(
            "INSERT INTO verdict_heads VALUES ('owner/repo', '1', ?, 'aaaa', NULL, ?, ?)",
            [
                ("rej-1", "1970-01-01 00:01:41", "REVISE"),
                ("unacc-approve", "1970-01-01 00:01:42", "APPROVE"),
                ("acc-1", "1970-01-01 00:01:43", "APPROVE"),
            ],
        )
        db.execute("INSERT INTO handled_comments VALUES ('owner/repo', '1', 'rej-1', 'rejected-unregistered-verdict')")
        db.execute("INSERT INTO ship_intents VALUES ('owner/repo', '1', 'acc-1')")

    [legacy_row] = build_metrics(legacy).model_scorecard
    assert (legacy_row.r1_approve_pct, legacy_row.avg_review_rounds) == (100.0, 1.0)


def test_model_scorecard_gemini_flash_review_excludes_stripped_routed_effort(tmp_path: Path) -> None:
    from lib import exposure
    from lib.queue import JobRequest, SQLiteJobQueue
    from lib.role_router import routing_argv_for_detail

    detail = json.dumps(
        {
            "action": "review",
            "routing": {
                "reviewer": "gemini",
                "reviewer_model": "gemini-3.8-flash",
                "reviewer_effort": "medium",
            },
        }
    )
    launched = routing_argv_for_detail(["agy", "--effort", "low"], harness="gemini", detail=detail)
    assert launched == ["agy", "--model", "gemini-3.8-flash"]
    recorded = exposure.gather(
        argv=launched,
        harness="gemini",
        brief=None,
        host="box",
        factory_root=None,
        shell=lambda _script, _args: None,
        launch_dir=None,
    )
    assert (recorded.harness, recorded.model, recorded.effort) == ("gemini", "gemini-3.8-flash", "unknown")

    queue = SQLiteJobQueue(tmp_path / "orch.db", clock=lambda: 100.0)
    job = queue.enqueue(
        JobRequest(
            repo="owner/repo",
            ticket_id="7",
            action="review",
            recipient="gemini",
            source_comment_id="ready-7",
            timeout_seconds=1800,
            detail=detail,
        ),
        dedupe_key="review:7",
    )
    claimed = queue.claim("gemini")
    assert claimed is not None and claimed.id == job.id
    with queue.connect() as db:
        exposure.ensure_table(db)
        exposure.write(db, job.id, recorded, 100.0)
    queue.finish(job.id, owner="gemini", handoff_comment_id="verdict-7")

    metrics = build_metrics(queue.path)
    assert [(r.role, r.harness, r.model, r.effort) for r in metrics.model_scorecard] == [
        ("review", "gemini", "gemini-3.8-flash", "unknown")
    ]
    payload = json.loads(render_metrics_json(metrics))["model_scorecard"]
    assert [(r["role"], r["harness"], r["model"], r["effort"]) for r in payload] == [
        ("review", "gemini", "gemini-3.8-flash", "unknown")
    ]


def test_model_scorecard_effort_matches_launcher_support(tmp_path: Path) -> None:
    path = tmp_path / "effort_support.db"
    flash_build = json.dumps(
        {"routing": {"builder": "gemini", "builder_model": "gemini-3.8-flash", "builder_effort": "medium"}}
    )
    neon_build = json.dumps(
        {"routing": {"builder": "gemini", "builder_model": "gemini-4-neon", "builder_effort": "high"}}
    )
    cursor_build = json.dumps(
        {"routing": {"builder": "cursor", "builder_model": "claude-opus-4-6", "builder_effort": "high"}}
    )
    with sqlite3.connect(path) as db:
        _seed_scorecard_schema(db)
        db.executemany(
            "INSERT INTO jobs(id, repo, ticket_id, action, recipient, state, detail, created_at) "
            "VALUES (?, 'owner/repo', ?, 'build', ?, 'done', ?, 100.0)",
            [
                ("j-flash", "1", "gemini", flash_build),
                ("j-neon", "2", "gemini", neon_build),
                ("j-neon-recorded", "3", "gemini", neon_build),
                ("j-cursor", "4", "cursor", cursor_build),
            ],
        )
        db.execute("INSERT INTO job_exposure VALUES ('j-neon-recorded', 'gemini', 'gemini-4-neon', 'unknown')")

    assert [(row.harness, row.model, row.effort, row.jobs) for row in build_metrics(path).model_scorecard] == [
        ("cursor", "claude-opus-4-6", "unknown", 1),
        ("gemini", "gemini-3.8-flash", "unknown", 1),
        ("gemini", "gemini-4-neon", "high", 1),
        ("gemini", "gemini-4-neon", "unknown", 1),
    ]


def test_model_scorecard_gemini_flash_telemetry_model_replacement_keeps_unknown_effort(tmp_path: Path) -> None:
    import io

    from lib import exposure, harnesses, telemetry
    from lib.queue import JobRequest, SQLiteJobQueue
    from lib.role_router import routing_argv_for_detail

    detail = json.dumps(
        {
            "action": "review",
            "routing": {
                "reviewer": "gemini",
                "reviewer_model": "gemini-3.8-flash",
                "reviewer_effort": "medium",
            },
        }
    )
    launched = routing_argv_for_detail(["agy", "--effort", "low", "-p", "-"], harness="gemini", detail=detail)
    assert launched == ["agy", "--model", "gemini-3.8-flash", "-p", "-"]
    recorded = exposure.gather(
        argv=launched,
        harness="gemini",
        brief=None,
        host="box",
        factory_root=None,
        shell=lambda _script, _args: None,
        launch_dir=None,
    )
    assert (recorded.harness, recorded.model, recorded.effort) == ("gemini", "gemini-3.8-flash", "unknown")

    queue = SQLiteJobQueue(tmp_path / "orch.db", clock=lambda: 100.0)
    job = queue.enqueue(
        JobRequest(
            repo="owner/repo",
            ticket_id="8",
            action="review",
            recipient="gemini",
            source_comment_id="ready-8",
            timeout_seconds=1800,
            detail=detail,
        ),
        dedupe_key="review:8",
    )
    claimed = queue.claim("gemini")
    assert claimed is not None and claimed.id == job.id
    with queue.connect() as db:
        exposure.ensure_table(db)
        exposure.write(db, job.id, recorded, 100.0)

    init_line = (ROOT / "tests" / "fixtures" / "telemetry" / "agy_stream.jsonl").read_bytes().splitlines(keepends=True)[0]
    clock = iter(range(101, 200))
    session = telemetry.Session(
        connect=queue.connect,
        job_id=job.id,
        bot="gemini-bot",
        repo="owner/repo",
        harness="gemini",
        flags=harnesses.get("gemini").stream_flags(launched),
        raw_log=None,
        scrub=telemetry.Scrubber({}),
        log=lambda _message: None,
        stdout=io.BytesIO(),
        clock=lambda: float(next(clock)),
    )
    session.consume(io.BytesIO(init_line))
    session.finish(0)
    queue.finish(job.id, owner="gemini", handoff_comment_id="verdict-8")

    with queue.connect() as db:
        final = exposure.read(db, job.id)
    assert final is not None and (final.model, final.effort) == ("gemini-3.1-pro", "unknown")

    metrics = build_metrics(queue.path)
    assert [(r.role, r.harness, r.model, r.effort) for r in metrics.model_scorecard] == [
        ("review", "gemini", "gemini-3.1-pro", "unknown")
    ]
    payload = json.loads(render_metrics_json(metrics))["model_scorecard"]
    assert [(r["role"], r["harness"], r["model"], r["effort"]) for r in payload] == [
        ("review", "gemini", "gemini-3.1-pro", "unknown")
    ]


@pytest.mark.parametrize(
    ("action", "harness", "argv", "routing", "expected"),
    [
        (
            "build",
            "claude",
            ["env", "claude", "-p", "--model", "claude-sonnet-4-6"],
            {"builder": "claude", "builder_model": "claude-opus-5-5", "builder_effort": "high"},
            ("build", "claude", "claude-sonnet-4-6", "unknown"),
        ),
        (
            "build",
            "claude",
            ["env", "claude", "-p", "--model", "claude-opus-5-5"],
            {"builder": "claude", "builder_model": "claude-opus-5-5", "builder_effort": "high"},
            ("build", "claude", "claude-opus-5-5", "unknown"),
        ),
        (
            "build",
            "claude",
            ["env", "claude", "-p"],
            {"builder": "claude", "builder_model": "claude-opus-5-5", "builder_effort": "high"},
            ("build", "claude", "unknown", "unknown"),
        ),
        (
            "review",
            "codex",
            ["env", "codex", "exec", "--model", "gpt-5.4"],
            {"reviewer": "codex", "reviewer_model": "gpt-6.2-sol", "reviewer_effort": "high"},
            ("review", "codex", "gpt-5.4", "unknown"),
        ),
        (
            "build",
            "claude",
            ["bash", "run.sh"],
            {"builder": "claude", "builder_model": "claude-opus-5-5", "builder_effort": "high"},
            ("build", "claude", "unknown", "unknown"),
        ),
        (
            "build",
            "claude",
            ["claude", "-p"],
            {"builder": "claude", "builder_model": "claude-opus-5-5", "builder_effort": "high"},
            ("build", "claude", "claude-opus-5-5", "high"),
        ),
    ],
)
def test_model_scorecard_wrapper_launch_never_backfills_unlaunched_routed_effort(
    tmp_path: Path,
    action: str,
    harness: str,
    argv: list[str],
    routing: dict[str, str],
    expected: tuple[str, str, str, str],
) -> None:
    from lib import exposure
    from lib.queue import JobRequest, SQLiteJobQueue
    from lib.role_router import routing_argv_for_detail

    detail = json.dumps({"action": action, "routing": routing})
    launched = routing_argv_for_detail(argv, harness=harness, detail=detail)
    recorded = exposure.gather(
        argv=launched,
        harness=harness,
        brief=None,
        host="box",
        factory_root=None,
        shell=lambda _script, _args: None,
        launch_dir=None,
    )

    queue = SQLiteJobQueue(tmp_path / "orch.db", clock=lambda: 100.0)
    job = queue.enqueue(
        JobRequest(
            repo="owner/repo",
            ticket_id="9",
            action=action,
            recipient=harness,
            source_comment_id="go-9",
            timeout_seconds=1800,
            detail=detail,
        ),
        dedupe_key=f"{action}:9",
    )
    claimed = queue.claim(harness)
    assert claimed is not None and claimed.id == job.id
    with queue.connect() as db:
        exposure.ensure_table(db)
        exposure.write(db, job.id, recorded, 100.0)
    queue.finish(job.id, owner=harness, handoff_comment_id="done-9")

    metrics = build_metrics(queue.path)
    assert [(r.role, r.harness, r.model, r.effort) for r in metrics.model_scorecard] == [expected]


def test_model_scorecard_legacy_exposure_without_effort_column_guards_fallback(tmp_path: Path) -> None:
    legacy = tmp_path / "legacy_no_effort.db"
    flash_review = json.dumps(
        {"action": "review", "routing": {"reviewer": "gemini", "reviewer_model": "gemini-3.8-flash", "reviewer_effort": "medium"}}
    )
    opus_build = json.dumps(
        {"action": "build", "routing": {"builder": "claude", "builder_model": "claude-opus-5-5", "builder_effort": "high"}}
    )
    with sqlite3.connect(legacy) as db:
        db.executescript(
            """
            CREATE TABLE jobs (
                id TEXT PRIMARY KEY, repo TEXT NOT NULL, ticket_id TEXT NOT NULL, action TEXT NOT NULL,
                recipient TEXT, source_comment_id TEXT, head TEXT, state TEXT NOT NULL, detail TEXT, created_at REAL NOT NULL
            );
            CREATE TABLE job_exposure (job_id TEXT PRIMARY KEY, model TEXT);
            """
        )
        db.executemany(
            "INSERT INTO jobs VALUES (?, 'owner/repo', ?, ?, ?, NULL, NULL, 'done', ?, 100.0)",
            [
                ("j-flash-pro", "1", "review", "gemini", flash_review),
                ("j-env-mismatch", "2", "build", "claude", opus_build),
                ("j-match", "3", "build", "claude", opus_build),
            ],
        )
        db.executemany(
            "INSERT INTO job_exposure VALUES (?, ?)",
            [
                ("j-flash-pro", "gemini-3.1-pro"),
                ("j-env-mismatch", "claude-sonnet-4-6"),
                ("j-match", "claude-opus-5-5"),
            ],
        )

    assert [(r.role, r.harness, r.model, r.effort) for r in build_metrics(legacy).model_scorecard] == [
        ("build", "claude", "claude-opus-5-5", "high"),
        ("build", "claude", "claude-sonnet-4-6", "unknown"),
        ("review", "gemini", "gemini-3.1-pro", "unknown"),
    ]


def test_model_scorecard_missing_exposure_fallback_matches_router_validation(tmp_path: Path) -> None:
    missing = tmp_path / "missing_exposure.db"
    plan_light = json.dumps(
        {
            "action": "plan",
            "plan_mode": "light",
            "routing": {"builder": "claude", "builder_model": "claude-opus-5-5", "builder_effort": "high"},
        }
    )
    plan_no_effort = json.dumps(
        {
            "action": "plan",
            "routing": {
                "planner": "claude",
                "plan_model": "claude-opus-4-6",
                "builder": "claude",
                "builder_model": "claude-sonnet-4-6",
                "builder_effort": "medium",
            },
        }
    )
    bad_effort = json.dumps(
        {"action": "build", "routing": {"builder": "claude", "builder_model": "claude-opus-5-5", "builder_effort": "turbo"}}
    )
    bad_model = json.dumps(
        {"action": "build", "routing": {"builder": "claude", "builder_model": "--bad model", "builder_effort": "high"}}
    )
    with sqlite3.connect(missing) as db:
        _seed_scorecard_schema(db)
        db.executemany(
            "INSERT INTO jobs(id, repo, ticket_id, action, recipient, state, detail, created_at) "
            "VALUES (?, 'owner/repo', ?, ?, 'claude', 'done', ?, 100.0)",
            [
                ("j-plan-light", "1", "plan", plan_light),
                ("j-plan-no-effort", "2", "plan", plan_no_effort),
                ("j-bad-effort", "3", "build", bad_effort),
                ("j-bad-model", "4", "build", bad_model),
            ],
        )

    assert [(r.role, r.harness, r.model, r.effort, r.jobs) for r in build_metrics(missing).model_scorecard] == [
        ("plan", "claude", "claude-opus-4-6", "unknown", 1),
        ("plan", "claude", "unknown", "unknown", 1),
        ("build", "claude", "unknown", "unknown", 2),
    ]


def test_legacy_gemini_tokens_cached_gt_in_normalized_across_metrics(tmp_path: Path) -> None:
    from lib.pricing import estimate_cost_usd

    db_path = tmp_path / "legacy_gemini.db"
    with sqlite3.connect(db_path) as db:
        _seed_scorecard_schema(db)
        db.execute("ALTER TABLE jobs ADD COLUMN placed_account TEXT")
        db.execute("ALTER TABLE job_telemetry ADD COLUMN account TEXT")
        db.execute("ALTER TABLE job_telemetry ADD COLUMN exit_code INTEGER")
        db.execute("ALTER TABLE job_telemetry ADD COLUMN parent_job_id TEXT")
        db.executemany(
            "INSERT INTO jobs(id, repo, ticket_id, action, recipient, state, detail, created_at, placed_account) "
            "VALUES (?, 'owner/repo', ?, 'review', 'gemini', 'done', '{}', 100.0, 'gemini-ultra')",
            [("j-legacy", "1"), ("j-modern", "2")],
        )
        db.executemany(
            "INSERT INTO job_telemetry(job_id, harness, account, tokens_in, tokens_cached, tokens_out, "
            "tokens_unknown, cost_usd, cost_estimated, exit_code, elapsed_seconds) "
            "VALUES (?, 'gemini', 'gemini-ultra', ?, ?, ?, 0, NULL, NULL, 0, 12.0)",
            [
                ("j-legacy", 50_000, 300_000, 10_000),
                ("j-modern", 400_000, 300_000, 20_000),
            ],
        )

    report = build_metrics(db_path)
    measures = dict(report.values)
    assert measures["tokens-input-review"] == 150_000
    assert measures["tokens-cached-review"] == 600_000
    assert measures["tokens-output-review"] == 30_000

    expected_legacy = estimate_cost_usd("gemini", tokens_in=350_000, tokens_cached=300_000, tokens_out=10_000)
    expected_modern = estimate_cost_usd("gemini", tokens_in=400_000, tokens_cached=300_000, tokens_out=20_000)
    assert expected_legacy is not None and expected_modern is not None
    expected_total = round(expected_legacy + expected_modern, 4)
    assert measures["productive-cost-usd"] == expected_total

    [acct] = report.weekly_digest.account_totals
    assert acct.tokens_in == 750_000
    assert acct.tokens_cached == 600_000
    assert acct.tokens_out == 30_000
    assert round(acct.shadow_usd, 4) == expected_total

    [sc] = report.model_scorecard
    assert sc.avg_total_tokens == (350_000 + 10_000 + 400_000 + 20_000) / 2



def _cell(value, covered, total, label="measured"):
    return {"value": value, "label": label, "covered": covered, "total": total}


def _release_row(delivered, approved, cost, tokens, *, failed=0, escapes=0, measured=None, escalations=0):
    outcomes = delivered + failed
    measured = outcomes if measured is None else measured
    row = {
        "project": "all",
        "period": "all",
        "outcomes": outcomes,
        "verified_delivery": _cell(round(delivered / outcomes, 4) if outcomes else None, outcomes, outcomes),
        "first_review_approve": _cell(round(approved / delivered, 4) if delivered else None, delivered, delivered),
        "escape_rate": _cell(round(escapes / delivered, 4) if delivered else None, delivered, delivered),
        "escalations": _cell(escalations, outcomes, outcomes),
        "tokens_measured": _cell(tokens * measured, measured, outcomes),
        "cost_usd_measured": _cell(cost * measured, measured, outcomes),
        "tokens_estimated": _cell(None, 0, outcomes, "unavailable"),
        "cost_usd_estimated": _cell(None, 0, outcomes, "unavailable"),
    }
    return Metrics(values=(), release_scorecard={"version": 1, "rows": [row]})


def test_release_comparison_compares_volume_per_delivered_outcome() -> None:
    baseline = _release_row(4, 2, 1.0, 1500)
    for current in (_release_row(2, 2, 1.5, 2000), _release_row(4, 4, 1.5, 2000)):
        [row] = _scorecard_comparison(current, baseline)
        assert row["delta"]["cost_usd_measured"] == 0.5
        assert row["delta"]["tokens_measured"] == 500
        assert row["delta"]["first_review_approve"] == 0.5
        assert row["assessment"] == "mixed"


def test_release_comparison_charges_failed_work_to_delivered_outcomes() -> None:
    baseline = _release_row(4, 2, 1.0, 1000, escalations=4)
    [row] = _scorecard_comparison(_release_row(2, 1, 1.0, 1000, failed=2, escalations=2), baseline)
    assert row["delta"]["cost_usd_measured"] == 1.0
    assert row["delta"]["tokens_measured"] == 1000
    assert row["delta"]["escalations"] == 0
    assert row["assessment"] == "regressed"


@pytest.mark.parametrize(
    "current",
    [
        _release_row(0, 0, 0.5, 500, failed=0),
        _release_row(4, 4, 0.5, 500, measured=3),
    ],
    ids=["zero-deliveries", "partial-coverage"],
)
def test_release_comparison_withholds_unit_savings_without_a_basis(current) -> None:
    [row] = _scorecard_comparison(current, _release_row(4, 2, 1.0, 1500))
    assert row["delta"]["cost_usd_measured"] is None
    assert row["delta"]["tokens_measured"] is None
    assert row["assessment"] != "improved"


@pytest.mark.parametrize(
    ("current", "assessment"),
    [
        (_release_row(4, 2, 1.0, 1500, escapes=1), "regressed"),
        (_release_row(4, 3, 0.75, 1000), "improved"),
    ],
)
def test_release_comparison_keeps_escape_regression_and_real_savings(current, assessment) -> None:
    [row] = _scorecard_comparison(current, _release_row(4, 2, 1.0, 1500))
    assert row["assessment"] == assessment
