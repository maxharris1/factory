import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
CHECK = ROOT / "model" / "check.sh"
EXPORT = ROOT / "model" / "export_transitions.py"
FIRST_STEP = re.search(r'echo "(1/\d+ phase 1 model)', CHECK.read_text()).group(1)

FLAKY = """#!/bin/sh
echo "$*" >> "{log}"
{before}case " $* " in
  *" {verb} "*)
    n=$(cat "{count}" 2>/dev/null || echo 0)
    n=$((n + 1))
    echo "$n" > "{count}"
    if [ "$n" -le 2 ]; then
      echo "The requested URL returned error: 429" >&2
      exit {code}
    fi
    {on_success}
    ;;
esac
exit 0
"""

LAUNCHER = "#!/bin/sh\nexit 3\n"


def write_tool(path: Path, text: str) -> None:
    path.write_text(text, encoding="utf-8")
    path.chmod(0o755)


def sandbox(tmp_path: Path) -> tuple[Path, dict[str, str]]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    write_tool(bin_dir / "sleep", "#!/bin/sh\nexit 0\n")
    write_tool(bin_dir / "java", """#!/bin/sh\necho '<<"TRANSITION", "intake", "planning">>'\n""")
    env = {
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "HOME": str(tmp_path / "home"),
        "XDG_CACHE_HOME": str(tmp_path / "cache"),
        "TRANSITIONS_JSON": str(tmp_path / "transitions.json"),
    }
    return bin_dir, env


def run_check(env: dict[str, str], *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["sh", str(CHECK), *args],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )


def test_statechart_fetch_survives_github_rate_limit(tmp_path: Path) -> None:
    bin_dir, env = sandbox(tmp_path)
    log = tmp_path / "git.log"
    count = tmp_path / "fetches"
    on_checkout = (
        'if [ "$3" = checkout ]; then\n'
        '  mkdir -p "$2/pstack/skills/statechart/scripts"\n'
        f"  printf '{LAUNCHER}' > \"$2/pstack/skills/statechart/scripts/statechart\"\n"
        '  chmod +x "$2/pstack/skills/statechart/scripts/statechart"\n'
        "fi\n"
    )
    write_tool(
        bin_dir / "git",
        FLAKY.format(
            log=log,
            count=count,
            verb="fetch",
            code=128,
            on_success="",
            before=on_checkout,
        ),
    )
    env["TLA2TOOLS"] = str(tmp_path / "tla2tools.jar")
    env["STATECHART_NO_VENDORED"] = "1"

    result = run_check(env)

    assert count.read_text().strip() == "3"
    assert FIRST_STEP in result.stdout, result.stderr
    assert "exited 3, expected 0" in result.stderr


def test_tlc_jar_download_survives_github_rate_limit(tmp_path: Path) -> None:
    bin_dir, env = sandbox(tmp_path)
    log = tmp_path / "curl.log"
    count = tmp_path / "downloads"
    write_tool(
        bin_dir / "curl",
        FLAKY.format(
            log=log,
            count=count,
            verb="-fsSL",
            code=22,
            on_success='shift 2; echo jar > "$1"',
            before="",
        ),
    )
    env["STATECHART"] = str(tmp_path / "statechart")

    result = run_check(env)

    assert count.read_text().strip() == "3"
    assert "429" in result.stderr
    assert "FAILED" in result.stdout + result.stderr


FAKE_STATECHART = """#!/bin/sh
while [ $# -gt 0 ]; do
  case $1 in
    --config) cfg=$(basename "$2"); shift 2 ;;
    --view) view=$2; shift 2 ;;
    --out) out=$2; shift 2 ;;
    *) shift ;;
  esac
done
if [ -n "${{STATECHART_VIEW_LOG_DIR:-}}" ]; then
  printf '%s\\n' "$view" >> "$STATECHART_VIEW_LOG_DIR/$cfg"
fi
chart={chart}
breaks() {{
  printf '## %s breaks\\nThe shortest path has 2 steps:\\n0. intake\\n' "$1" > "$out/report.md"
  printf '%s\\n' "$2" >> "$out/report.md"
  exit 1
}}
case $cfg in
  Orchestrator.cfg)
    printf '## Rules that hold\\nT1KindGo, T1PDecided, Phase1T9Off, RepeatDecided, HandoffCountsApprovedRound, ReopenHoldOnlyAtWork, ShipNeedsCoveredQa, QaResultFromRun, QaRunsInReview, VisualHoldNeedsOk, RebaseDecided, RebaseReturns, UpdateDecided, RebaseSpendsNoRound, UpdateSpendsNoRound, RebaseKeepsExtra, RebaseReviewsAtR, RepeatCountsStoppedRound, ConvergenceDecided, StalledStops, ContinueNeverCaps, CiAtReviewedHead, ReadyRecordsGreen, ParkKeepsCi, ShipNeedsGreenCi, PendingReviewNeedsKey, StartBeforeCiDecided, ResumeKeepsCi, GrantKeepsGate, RedCountedOnce, EngineDecided, EngineEscalatesConvergence, EngineScopedToStops, {stack_rules}\\n' > "$out/report.md" ;;
  OrchestratorAll.cfg)
    printf '## Rules that hold\\nT9Decided, RepeatDecided, RebaseDecided, RebaseReturns, UpdateDecided, RebaseSpendsNoRound, UpdateSpendsNoRound, RebaseKeepsExtra, RebaseReviewsAtR, RepeatCountsStoppedRound, QaRunsInReview, VisualHoldNeedsOk, ConvergenceDecided, StalledStops, ContinueNeverCaps, CiAtReviewedHead, ReadyRecordsGreen, ParkKeepsCi, ShipNeedsGreenCi, PendingReviewNeedsKey, StartBeforeCiDecided, ResumeKeepsCi, GrantKeepsGate, RedCountedOnce, EngineDecided, EngineEscalatesConvergence, EngineScopedToStops, {stack_rules}\\n' > "$out/report.md" ;;
  chart.cfg) grep -v ': post-merge$' "$chart" > "$out/chart.mmd" ;;
  chart-all.cfg) cp "$chart" "$out/chart.mmd" ;;
  omit-t1.cfg) breaks T1KindGo '{t1_steps}' ;;
  omit-t1p.cfg)
    breaks T1PDecided '1. brief and acceptance criteria posted: questions
2. kind=go, queue plan: planning' ;;
  omit-ship-guard.cfg) breaks ShipPinnedToCoveredHead '1. ship = merge: merged' ;;
  omit-qa-guard.cfg) {qa_guard} ;;
  omit-trb.cfg) {trb} ;;
  omit-stack-guard.cfg) {omit_stack_guard} ;;
  omit-hold-guard.cfg) {omit_hold_guard} ;;
  omit-tst.cfg) {omit_tst} ;;
  omit-stack-round.cfg) {omit_stack_round} ;;
  omit-stall.cfg) {omit_stall} ;;
  omit-tu.cfg) {omit_tu} ;;
  omit-ci-guard.cfg) {omit_ci_guard} ;;
  omit-visual-guard.cfg) {omit_visual_guard} ;;
  Convergence.cfg) {convergence} ;;
  CiResume.cfg) {ci_resume} ;;
  OrchestratorLiveness.cfg) {liveness} ;;
  no-fairness.cfg) {no_fairness} ;;
  external-wait.cfg) {external_wait} ;;
esac
exit 0
"""

QA_GUARD_BREAKS = "breaks ShipNeedsCoveredQa '1. ship = merge, QA covers the head: merged'"
TRB_BREAKS = "breaks RebaseDecided '1. ready, CI green: review'"
STACK_RULES = "NoShipIntoParent, StackHeldStartsNoJob, StackDecided, StackSpendsNoRound"
PROBE_RULES = ("EarlierRevises", "RebaseReviewGetsNoRound")
PROBE_HOLDS = f"printf '## Rules that hold\\n{', '.join(PROBE_RULES)}\\n' > \"$out/report.md\""
CI_PROBE_RULES = ("ShipOnlyOnGreenHead", "GateCountsRedHeads", "ThirdRedStops")
CI_PROBE_HOLDS = f"printf '## Rules that hold\\n{', '.join(CI_PROBE_RULES)}\\n' > \"$out/report.md\""
LIVENESS_HOLDS = "printf '## Rules that hold\\nNoSilentStall, WaitingHasEscape\\n' > \"$out/report.md\""
NO_FAIRNESS_BREAKS = "breaks NoSilentStall '1. intake'"
BREAK_FIXTURES = {
    "omit-stack-guard": ("NoShipIntoParent", "ship = merge, QA covers the head", "merged"),
    "omit-hold-guard": (
        "StackHeldStartsNoJob",
        "parent closed unmerged or the retarget fails, needs attention",
        "ship",
    ),
    "omit-tst": ("StackDecided", "APPROVE on the current head", "ship"),
    "omit-stack-round": (
        "StackSpendsNoRound",
        "parent merged, retarget rebase, one scoped review",
        "review",
    ),
    "omit-stall": (
        "StalledStops",
        "REVISE at the cap, still converging, one more round",
        "fixing",
    ),
    "omit-tu": (
        "UpdateDecided",
        "PR waiting on an approver conflicts with base, update-from-main queued",
        "updating",
    ),
    "omit-ci-guard": ("ShipNeedsGreenCi", "APPROVE on the current head", "ship"),
    "omit-visual-guard": ("VisualHoldNeedsOk", "ship = merge, QA covers the head", "merged"),
}


def fixture_breaks(**override: str) -> dict[str, str]:
    cases = {
        name.replace("-", "_"): f"breaks {rule} '1. {label}: {end}'"
        for name, (rule, label, end) in BREAK_FIXTURES.items()
    }
    cases["convergence"] = PROBE_HOLDS
    cases["ci_resume"] = CI_PROBE_HOLDS
    cases["liveness"] = LIVENESS_HOLDS
    cases["no_fairness"] = NO_FAIRNESS_BREAKS
    cases["external_wait"] = "breaks ExternalWaitEnds '1. waiting-external, 0 declined'"
    cases.update(override)
    return {"stack_rules": STACK_RULES, **cases}


@pytest.mark.parametrize(
    ("t1_steps", "passes"),
    [
        ("1. brief and acceptance criteria posted: questions", True),
        (
            "1. brief and acceptance criteria posted: questions\n"
            "2. kind=go, queue plan: planning",
            False,
        ),
    ],
    ids=["ends-in-questions", "ends-elsewhere"],
)
def test_check_sh_fails_when_the_break_trace_ends_elsewhere(
    tmp_path: Path,
    t1_steps: str,
    passes: bool,
) -> None:
    _bin_dir, env = sandbox(tmp_path)
    fake = tmp_path / "statechart"
    write_tool(
        fake,
        FAKE_STATECHART.format(
            chart=ROOT / "model" / "chart.mmd",
            t1_steps=t1_steps,
            qa_guard=QA_GUARD_BREAKS,
            trb=TRB_BREAKS,
            **fixture_breaks(),
        ),
    )
    env["STATECHART"] = str(fake)
    env["TLA2TOOLS"] = str(tmp_path / "tla2tools.jar")

    result = run_check(env)

    if passes:
        assert result.returncode == 0, result.stderr
        assert "20/23 model transitions export" in result.stdout
        assert "statechart ok" in result.stdout
        assert json.loads((tmp_path / "transitions.json").read_text())["transitions"] == [["intake", "planning"]]
    else:
        assert result.returncode != 0
        assert "omit-t1 counterexample did not end in questions" in result.stderr


@pytest.mark.parametrize(
    ("qa_guard", "message"),
    [
        (
            "printf '## Rules that hold\\nShipNeedsCoveredQa\\n' > \"$out/report.md\"",
            "omit-qa-guard exited 0, expected 1",
        ),
        (
            "breaks ShipNeedsCoveredQa '1. ship = merge, QA covers the head: handed-off'",
            "omit-qa-guard counterexample did not end in merged",
        ),
    ],
    ids=["holds", "ends-elsewhere"],
)
def test_check_sh_fails_when_the_qa_guard_fixture_does_not_break(
    tmp_path: Path,
    qa_guard: str,
    message: str,
) -> None:
    _bin_dir, env = sandbox(tmp_path)
    fake = tmp_path / "statechart"
    write_tool(
        fake,
        FAKE_STATECHART.format(
            chart=ROOT / "model" / "chart.mmd",
            t1_steps="1. brief and acceptance criteria posted: questions",
            qa_guard=qa_guard,
            trb=TRB_BREAKS,
            **fixture_breaks(),
        ),
    )
    env["STATECHART"] = str(fake)
    env["TLA2TOOLS"] = str(tmp_path / "tla2tools.jar")

    result = run_check(env)

    assert result.returncode != 0
    assert message in result.stderr


@pytest.mark.parametrize(
    ("trb", "message"),
    [
        (
            "printf '## Rules that hold\\nRebaseDecided\\n' > \"$out/report.md\"",
            "omit-trb exited 0, expected 1",
        ),
        (
            "breaks RebaseDecided '1. ready, CI green: building'",
            "omit-trb counterexample did not end in review",
        ),
    ],
    ids=["holds", "ends-elsewhere"],
)
def test_check_sh_fails_when_the_trb_fixture_does_not_break(
    tmp_path: Path,
    trb: str,
    message: str,
) -> None:
    _bin_dir, env = sandbox(tmp_path)
    fake = tmp_path / "statechart"
    write_tool(
        fake,
        FAKE_STATECHART.format(
            chart=ROOT / "model" / "chart.mmd",
            t1_steps="1. brief and acceptance criteria posted: questions",
            qa_guard=QA_GUARD_BREAKS,
            trb=trb,
            **fixture_breaks(),
        ),
    )
    env["STATECHART"] = str(fake)
    env["TLA2TOOLS"] = str(tmp_path / "tla2tools.jar")

    result = run_check(env)

    assert result.returncode != 0
    assert message in result.stderr


@pytest.mark.parametrize("fixture", sorted(BREAK_FIXTURES))
@pytest.mark.parametrize("how", ["holds", "ends-elsewhere"])
def test_check_sh_fails_when_a_break_fixture_does_not_break(
    tmp_path: Path,
    fixture: str,
    how: str,
) -> None:
    rule, label, end = BREAK_FIXTURES[fixture]
    if how == "holds":
        case = f"printf '## Rules that hold\\n{rule}\\n' > \"$out/report.md\""
        message = f"{fixture} exited 0, expected 1"
    else:
        case = f"breaks {rule} '1. {label}: building'"
        message = f"{fixture} counterexample did not end in {end}"
    _bin_dir, env = sandbox(tmp_path)
    fake = tmp_path / "statechart"
    write_tool(
        fake,
        FAKE_STATECHART.format(
            chart=ROOT / "model" / "chart.mmd",
            t1_steps="1. brief and acceptance criteria posted: questions",
            qa_guard=QA_GUARD_BREAKS,
            trb=TRB_BREAKS,
            **fixture_breaks(**{fixture.replace("-", "_"): case}),
        ),
    )
    env["STATECHART"] = str(fake)
    env["TLA2TOOLS"] = str(tmp_path / "tla2tools.jar")

    result = run_check(env)

    assert result.returncode != 0
    assert message in result.stderr


@pytest.mark.parametrize(
    "rule",
    [
        "ConvergenceDecided",
        "StalledStops",
        "ContinueNeverCaps",
        "CiAtReviewedHead",
        "ReadyRecordsGreen",
        "ParkKeepsCi",
        "ShipNeedsGreenCi",
        "PendingReviewNeedsKey",
        "StartBeforeCiDecided",
        "ResumeKeepsCi",
        "GrantKeepsGate",
        "RedCountedOnce",
        "VisualHoldNeedsOk",
        "EngineDecided",
        "EngineEscalatesConvergence",
        "EngineScopedToStops",
        "UpdateDecided",
        "RebaseReturns",
    ],
)
@pytest.mark.parametrize(
    ("report", "marker"),
    [("phase 1", "T1KindGo"), ("T9-enabled", "T9Decided")],
    ids=["phase-1", "t9-enabled"],
)
def test_check_sh_fails_when_a_report_leaves_out_a_checked_rule(
    tmp_path: Path,
    rule: str,
    report: str,
    marker: str,
) -> None:
    _bin_dir, env = sandbox(tmp_path)
    text = FAKE_STATECHART.format(
        chart=ROOT / "model" / "chart.mmd",
        t1_steps="1. brief and acceptance criteria posted: questions",
        qa_guard=QA_GUARD_BREAKS,
        trb=TRB_BREAKS,
        **fixture_breaks(),
    )
    fake = tmp_path / "statechart"
    write_tool(
        fake,
        "\n".join(
            line.replace(f"{rule}, ", "") if marker in line else line
            for line in text.split("\n")
        ),
    )
    env["STATECHART"] = str(fake)
    env["TLA2TOOLS"] = str(tmp_path / "tla2tools.jar")

    result = run_check(env)

    assert result.returncode != 0
    assert f"{report} report did not check {rule}" in result.stderr


@pytest.mark.parametrize(
    ("probe", "message"),
    [
        *(
            (
                f"printf '## Rules that hold\\n{other}\\n' > \"$out/report.md\"",
                f"convergence probe did not check {rule}",
            )
            for rule, other in zip(PROBE_RULES, reversed(PROBE_RULES))
        ),
        (
            "breaks EarlierRevises '1. approver''s go names Overrule the finding, review at the same round: review'",
            "convergence probe exited 1, expected 0",
        ),
    ],
    ids=["no-earlier-revises", "no-rebase-review-rule", "breaks"],
)
def test_check_sh_fails_when_the_convergence_probe_does_not_hold(
    tmp_path: Path,
    probe: str,
    message: str,
) -> None:
    _bin_dir, env = sandbox(tmp_path)
    fake = tmp_path / "statechart"
    write_tool(
        fake,
        FAKE_STATECHART.format(
            chart=ROOT / "model" / "chart.mmd",
            t1_steps="1. brief and acceptance criteria posted: questions",
            qa_guard=QA_GUARD_BREAKS,
            trb=TRB_BREAKS,
            **fixture_breaks(convergence=probe),
        ),
    )
    env["STATECHART"] = str(fake)
    env["TLA2TOOLS"] = str(tmp_path / "tla2tools.jar")

    result = run_check(env)

    assert result.returncode != 0
    assert message in result.stderr


@pytest.mark.parametrize(
    ("probe", "message"),
    [
        *(
            (
                f"printf '## Rules that hold\\n{', '.join(r for r in CI_PROBE_RULES if r != rule)}\\n' > \"$out/report.md\"",
                f"CI resume probe did not check {rule}",
            )
            for rule in CI_PROBE_RULES
        ),
        (
            "breaks ShipOnlyOnGreenHead '1. approver''s go, fresh review at the same round: review\n2. APPROVE on the current head: ship'",
            "CI resume probe exited 1, expected 0",
        ),
    ],
    ids=[*(f"no-{rule}" for rule in CI_PROBE_RULES), "breaks"],
)
def test_check_sh_fails_when_the_ci_resume_probe_does_not_hold(
    tmp_path: Path,
    probe: str,
    message: str,
) -> None:
    _bin_dir, env = sandbox(tmp_path)
    fake = tmp_path / "statechart"
    write_tool(
        fake,
        FAKE_STATECHART.format(
            chart=ROOT / "model" / "chart.mmd",
            t1_steps="1. brief and acceptance criteria posted: questions",
            qa_guard=QA_GUARD_BREAKS,
            trb=TRB_BREAKS,
            **fixture_breaks(ci_resume=probe),
        ),
    )
    env["STATECHART"] = str(fake)
    env["TLA2TOOLS"] = str(tmp_path / "tla2tools.jar")

    result = run_check(env)

    assert result.returncode != 0
    assert message in result.stderr


CONTINUE = "REVISE at the cap, still converging, one more round"
STALLED = "REVISE with a second flat round, stalled"


@pytest.mark.parametrize(
    ("label", "name"),
    [
        (CONTINUE, "Continue"),
        (STALLED, "Stalled"),
        ("ready, CI pending, start_before_ci", "the pending-CI ready"),
        ("REVISE on red CI, CI fix", "the red-CI REVISE"),
        ("3rd red CI at a verdict", "the 3rd red CI at a verdict"),
        ("APPROVE with QA FAIL, fix round", "the QA FAIL fix round"),
        ("APPROVE with QA FAIL at the cap", "the QA FAIL cap"),
        ("QA drift FAIL", "the QA drift park"),
        ("QA PASS with visual evidence, held for an approver's OK", "the visual QA hold"),
        ("PR waiting on an approver conflicts with base", "the waiting-external update"),
        ("trivial update, approval carried, back to waiting on an approver", "the update's return to waiting-external"),
        ("rebase changed nothing or retarget carried, approval restored", "the rebase return to awaiting-ok"),
        ("rebase done, back to capped", "the rebase return to capped"),
    ],
    ids=[
        "continue", "stalled", "pending-ready", "red-revise", "third-red", "qa-fail-fix", "qa-fail-cap", "qa-drift",
        "visual-hold", "waiting-external-update", "update-return", "rebase-return", "rebase-capped",
    ],
)
def test_check_sh_fails_when_the_chart_leaves_out_a_convergence_label(
    tmp_path: Path,
    label: str,
    name: str,
) -> None:
    _bin_dir, env = sandbox(tmp_path)
    text = (ROOT / "model" / "chart.mmd").read_text(encoding="utf-8")
    assert label in text
    chart = tmp_path / "chart.mmd"
    chart.write_text(text.replace(label, "REVISE"), encoding="utf-8")
    fake = tmp_path / "statechart"
    write_tool(
        fake,
        FAKE_STATECHART.format(
            chart=chart,
            t1_steps="1. brief and acceptance criteria posted: questions",
            qa_guard=QA_GUARD_BREAKS,
            trb=TRB_BREAKS,
            **fixture_breaks(),
        ),
    )
    env["STATECHART"] = str(fake)
    env["TLA2TOOLS"] = str(tmp_path / "tla2tools.jar")

    result = run_check(env)

    assert result.returncode != 0
    assert f"chart is missing {name}" in result.stderr


FAKE_JAVA = """#!/bin/sh
while [ $# -gt 0 ]; do
  case $1 in
    -config) cp "$2" "{cfg}"; shift 2 ;;
    *) shift ;;
  esac
done
cat "{out}"
exit {code}
"""

TLC_LINES = """TLC2 Version 2.16 of 31 December 2020
Computing initial states...
<<"TRANSITION", "review", "fixing">>
<<"TRANSITION", "intake", "planning">>
<<"TRANSITION", "review", "fixing">>
<<"TRANSITION", "review", "review">>
<<"TRANSITION", "building", "review">>
Model checking completed. No error has been found.
"""


def run_export(
    tmp_path: Path,
    tlc_out: str,
    *args: str,
    code: int = 0,
) -> tuple[subprocess.CompletedProcess[str], Path]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    out = tmp_path / "tlc.out"
    out.write_text(tlc_out, encoding="utf-8")
    write_tool(bin_dir / "java", FAKE_JAVA.format(cfg=tmp_path / "seen.cfg", out=out, code=code))
    target = tmp_path / "transitions.json"
    env = {
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "TLA2TOOLS": str(tmp_path / "tla2tools.jar"),
        "TRANSITIONS_JSON": str(target),
        "TMPDIR": str(tmp_path),
    }
    result = subprocess.run(
        ["python3", "-I", str(EXPORT), *args],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    return result, target


def test_export_transitions_sorts_dedupes_and_drops_self_loops(tmp_path: Path) -> None:
    result, target = run_export(tmp_path, TLC_LINES)

    assert result.returncode == 0, result.stderr
    cfg = (tmp_path / "seen.cfg").read_text(encoding="utf-8")
    assert "AllowPostMerge = TRUE" in cfg
    assert "Omit = {}" in cfg
    data = json.loads(target.read_text(encoding="utf-8"))
    assert data["states"] == sorted(data["states"])
    assert len(data["states"]) == 23
    assert data["transitions"] == [
        ["building", "review"],
        ["intake", "planning"],
        ["review", "fixing"],
    ]
    first = target.read_bytes()
    assert run_export(tmp_path, TLC_LINES)[0].returncode == 0
    assert target.read_bytes() == first


@pytest.mark.parametrize(
    "line",
    [
        '<<"TRANSITION", "nowhere", "review">>',
        '<<"TRANSITION", "review", "nowhere">>',
        '<<"TRANSITION", "nowhere", "nowhere">>',
    ],
    ids=["from", "to", "self-loop"],
)
def test_export_transitions_rejects_unknown_state(tmp_path: Path, line: str) -> None:
    target = tmp_path / "transitions.json"
    target.write_text("keep\n", encoding="utf-8")

    result, _ = run_export(tmp_path, TLC_LINES + line + "\n")

    assert result.returncode != 0
    assert "nowhere" in result.stderr
    assert target.read_text(encoding="utf-8") == "keep\n"


@pytest.mark.parametrize(
    ("tlc_out", "code", "message"),
    [
        (TLC_LINES + "Error: parse failed\n", 12, "exited 12"),
        ("Model checking completed. No error has been found.\n", 0, "no transitions"),
    ],
    ids=["tlc-exit", "empty"],
)
def test_export_transitions_handles_tlc_failure(
    tmp_path: Path,
    tlc_out: str,
    code: int,
    message: str,
) -> None:
    target = tmp_path / "transitions.json"
    target.write_text("keep\n", encoding="utf-8")

    result, _ = run_export(tmp_path, tlc_out, code=code)

    assert result.returncode != 0
    assert message in result.stderr
    assert target.read_text(encoding="utf-8") == "keep\n"


def test_export_transitions_check_mode(tmp_path: Path) -> None:
    assert run_export(tmp_path, TLC_LINES)[0].returncode == 0

    fresh, target = run_export(tmp_path, TLC_LINES, "--check")
    assert fresh.returncode == 0, fresh.stderr
    assert fresh.stderr == ""

    stale_text = target.read_text(encoding="utf-8").replace('"intake"', '"questions"', 1)
    target.write_text(stale_text, encoding="utf-8")
    stale, _ = run_export(tmp_path, TLC_LINES, "--check")
    assert stale.returncode == 1
    assert "model/transitions.json is stale; run bash model/check.sh" in stale.stderr
    assert target.read_text(encoding="utf-8") == stale_text

    target.unlink()
    missing, _ = run_export(tmp_path, TLC_LINES, "--check")
    assert missing.returncode == 1
    assert "model/transitions.json is missing" in missing.stderr
    assert not target.exists()


def model_states() -> set[str]:
    text = (ROOT / "model" / "Orchestrator.tla").read_text(encoding="utf-8")
    block = re.search(r"^States == \{(.*?)\}", text, re.MULTILINE | re.DOTALL).group(1)
    return set(re.findall(r'"([^"]+)"', block))


def chart_edges() -> set[tuple[str, str]]:
    text = (ROOT / "model" / "chart.mmd").read_text(encoding="utf-8")
    labels = dict(re.findall(r"^  (s\d+): (.+)$", text, re.MULTILINE))
    pairs = re.findall(r"^  (s\d+) --> (s\d+):", text, re.MULTILINE)
    return {(labels[a], labels[b]) for a, b in pairs if labels[a] != labels[b]}


def test_committed_transitions_json_matches_the_model() -> None:
    data = json.loads((ROOT / "model" / "transitions.json").read_text(encoding="utf-8"))
    assert list(data) == ["source", "config", "states", "transitions"]
    assert data["source"] == "model/Orchestrator.tla"
    assert data["config"] == "model/OrchestratorAll.cfg"
    assert data["states"] == sorted(model_states())
    assert len(data["states"]) == 23
    transitions = data["transitions"]
    for t in transitions:
        assert len(t) == 2 and set(t) <= model_states() and t[0] != t[1], t
    assert transitions == sorted(transitions)
    pairs = {tuple(t) for t in transitions}
    assert len(pairs) == len(transitions)
    edges = chart_edges()
    assert edges
    assert sorted(edges - pairs) == []


def test_chart_update_bounds_decline_from_updating() -> None:
    tla = (ROOT / "model" / "Orchestrator.tla").read_text(encoding="utf-8")
    for cfg_name in ("chart.cfg", "chart-all.cfg"):
        cfg = (ROOT / "model" / cfg_name).read_text(encoding="utf-8")
        assert re.search(r"(?m)^\s*ChartUpdate\s*$", cfg), f"{cfg_name} missing ChartUpdate"

    chart_update = re.search(r"(?ms)^ChartUpdate ==\n(.*?)(?:\n\n|\n====)", tla)
    assert chart_update is not None
    assert 'state = "updating" => counts\'.declines <= counts.declines' in chart_update.group(1)

    t8_decided = re.search(r"(?ms)^T8Decided ==\n(.*?)\n\n", tla)
    assert t8_decided is not None
    assert "T8Waiting /\\ counts.declines < 2 => ENABLED T8Decline" in t8_decided.group(1)
    assert "T8Waiting /\\ counts.declines = 2 => ENABLED T8DeclineStuck" in t8_decided.group(1)

    chart_text = (ROOT / "model" / "chart.mmd").read_text(encoding="utf-8")
    labels = dict(re.findall(r"^  (s\d+): (.+)$", chart_text, re.MULTILINE))
    arrows = {
        (labels[src], labels[dst]): label
        for src, dst, label in re.findall(r"^  (s\d+) --> (s\d+): (.+)$", chart_text, re.MULTILINE)
    }
    assert arrows[("updating", "fixing")] == "update's ready on red CI, CI fix"
    assert arrows[("updating", "stuck")] == "two failed updates (update-failed-2)"


def passing_env(tmp_path: Path, **override: str) -> dict[str, str]:
    _bin_dir, env = sandbox(tmp_path)
    fake = tmp_path / "statechart"
    write_tool(
        fake,
        FAKE_STATECHART.format(
            chart=ROOT / "model" / "chart.mmd",
            t1_steps="1. brief and acceptance criteria posted: questions",
            qa_guard=QA_GUARD_BREAKS,
            trb=TRB_BREAKS,
            **fixture_breaks(**override),
        ),
    )
    env["STATECHART"] = str(fake)
    env["TLA2TOOLS"] = str(tmp_path / "tla2tools.jar")
    return env


def test_check_sh_check_passes_when_fresh(tmp_path: Path) -> None:
    env = passing_env(tmp_path)
    target = tmp_path / "transitions.json"
    assert run_check(env).returncode == 0
    written = target.read_bytes()

    result = run_check(env, "--check")

    assert result.returncode == 0, result.stderr
    assert "20/23 model transitions export" in result.stdout
    assert "statechart ok" in result.stdout
    assert target.read_bytes() == written


@pytest.mark.parametrize("seed", ["stale", "missing"])
def test_check_sh_check_fails_without_writing(tmp_path: Path, seed: str) -> None:
    env = passing_env(tmp_path)
    target = tmp_path / "transitions.json"
    assert run_check(env).returncode == 0
    if seed == "stale":
        target.write_text(target.read_text(encoding="utf-8").replace('["intake"', '["questions"'), encoding="utf-8")
        before = target.read_bytes()
    else:
        target.unlink()

    result = run_check(env, "--check")

    assert result.returncode == 1
    assert f"model/transitions.json is {seed}" in result.stderr
    assert "statechart ok" not in result.stdout
    if seed == "stale":
        assert target.read_bytes() == before
    else:
        assert not target.exists()


def test_check_sh_write_mode_normalizes_the_file(tmp_path: Path) -> None:
    env = passing_env(tmp_path)
    target = tmp_path / "transitions.json"
    assert run_check(env).returncode == 0
    canonical = target.read_bytes()
    data = json.loads(canonical)
    messy = {
        "transitions": [["intake", "planning"], ["intake", "planning"], ["review", "review"]],
        "states": list(reversed(data["states"])),
        "config": data["config"],
        "source": data["source"],
    }
    target.write_text(json.dumps(messy, indent=4), encoding="utf-8")

    result = run_check(env)

    assert result.returncode == 0, result.stderr
    assert target.read_bytes() == canonical
    assert json.loads(canonical)["transitions"] == [["intake", "planning"]]
    assert canonical.endswith(b"]\n}\n")
    assert run_check(env, "--check").returncode == 0


@pytest.mark.parametrize(
    "args",
    [
        ["--bogus"],
        ["check"],
        ["--check", "--check"],
        ["--check", "extra"],
        ["safety", "liveness"],
        ["liveness", "liveness"],
    ],
    ids=["bogus", "no-dashes", "twice", "extra", "two-parts", "part-twice"],
)
def test_check_sh_rejects_unknown_arguments(tmp_path: Path, args: list[str]) -> None:
    env = passing_env(tmp_path)

    result = run_check(env, *args)

    assert result.returncode == 2
    assert "usage:" in result.stderr
    assert "[--check] [safety|liveness]" in result.stderr
    assert result.stdout == ""
    assert not (tmp_path / "transitions.json").exists()


def test_check_sh_runs_the_liveness_steps(tmp_path: Path) -> None:
    result = run_check(passing_env(tmp_path))

    assert result.returncode == 0, result.stderr
    assert "liveness under weak fairness" in result.stdout
    assert "fixture with no fairness" in result.stdout
    assert "fixture waiting on an external approver" in result.stdout


@pytest.mark.parametrize(
    ("liveness", "message"),
    [
        (
            "printf '## Rules that hold\\nWaitingHasEscape\\n' > \"$out/report.md\"",
            "liveness report did not check NoSilentStall",
        ),
        (
            "printf '## Rules that hold\\nNoSilentStall, WaitingHasEscape\\n"
            "## Rules not checked\\nNoSilentStall\\n' > \"$out/report.md\"",
            "liveness report has rules not checked",
        ),
        ("breaks NoSilentStall '1. intake'", "liveness exited 1, expected 0"),
    ],
    ids=["left-out", "not-checked", "breaks"],
)
def test_check_sh_fails_when_the_liveness_check_does_not_hold(
    tmp_path: Path,
    liveness: str,
    message: str,
) -> None:
    result = run_check(passing_env(tmp_path, liveness=liveness))

    assert result.returncode != 0
    assert message in result.stderr


@pytest.mark.parametrize(
    ("fixture", "case", "message"),
    [
        (
            "no-fairness",
            "printf '## Rules that hold\\nNoSilentStall\\n' > \"$out/report.md\"",
            "no-fairness exited 0, expected 1",
        ),
        (
            "external-wait",
            "printf '## Rules that hold\\nExternalWaitEnds\\n' > \"$out/report.md\"",
            "external-wait exited 0, expected 1",
        ),
        (
            "external-wait",
            "exit 2",
            "external-wait exited 2, expected 1",
        ),
        (
            "external-wait",
            "echo 'tool warning' >&2; breaks ExternalWaitEnds '1. waiting-external, 0 declined'",
            "external-wait wrote to stderr",
        ),
        (
            "external-wait",
            "breaks NoSilentStall '1. waiting-external, 0 declined'",
            "external-wait did not break ExternalWaitEnds",
        ),
        (
            "external-wait",
            "breaks ExternalWaitEnds '1. building'",
            "external-wait counterexample has no external wait",
        ),
        (
            "external-wait",
            "breaks ExternalWaitEnds '1. building\n## Other\n1. waiting-external, 0 declined'",
            "external-wait counterexample has no external wait",
        ),
    ],
    ids=[
        "no-fairness-holds",
        "external-wait-holds",
        "external-wait-exit-2",
        "external-wait-stderr",
        "external-wait-wrong-heading",
        "external-wait-no-external-wait",
        "external-wait-in-other-section",
    ],
)
def test_check_sh_fails_when_a_liveness_fixture_does_not_break(
    tmp_path: Path, fixture: str, case: str, message: str
) -> None:
    env = passing_env(tmp_path, **{fixture.replace("-", "_"): case})

    result = run_check(env, "liveness")

    assert result.returncode != 0
    assert message in result.stderr


def test_check_sh_uses_external_wait_view_only_for_step_23(tmp_path: Path) -> None:
    env = passing_env(tmp_path)
    view_dir = tmp_path / "views"
    view_dir.mkdir()
    env["STATECHART_VIEW_LOG_DIR"] = str(view_dir)

    result = run_check(env)

    assert result.returncode == 0, result.stderr
    entries = [
        (path.name, line)
        for path in sorted(view_dir.iterdir())
        for line in path.read_text(encoding="utf-8").splitlines()
    ]
    assert len(entries) == 22
    by_cfg = dict(entries)
    assert by_cfg["external-wait.cfg"] == str(ROOT / "model" / "fixtures" / "external-wait.mjs")
    ordinary_view = str(ROOT / "model" / "view.mjs")
    for cfg, used_view in entries:
        if cfg != "external-wait.cfg":
            assert used_view == ordinary_view, f"{cfg} used {used_view}"


def _node_for_statechart() -> str | None:
    node = shutil.which("node")
    if not node:
        return None
    proc = subprocess.run([node, "--version"], capture_output=True, text=True, timeout=10)
    if proc.returncode != 0:
        return None
    match = re.search(r"(\d+)\.(\d+)\.(\d+)", proc.stdout)
    if not match:
        return None
    major, minor, _patch = (int(part) for part in match.groups())
    if major > 23 or (major == 23 and minor >= 6) or (major == 22 and minor >= 18):
        return node
    return None


@pytest.mark.parametrize(
    ("view_kind", "loop_declines", "impossible_exit", "expected_loop_state", "expected_error"),
    [
        ("model", 0, False, None, "3rd decline out of waiting-external"),
        ("model", 2, False, None, "declined out of waiting-external"),
        ("fixture", 0, False, "waiting-external, 0 declined", None),
        ("fixture", 2, False, "waiting-external, 2 declined", None),
        (
            "fixture",
            0,
            True,
            None,
            "OK names the previewed SHA out of waiting-external, 0 declined",
        ),
    ],
    ids=[
        "model-view-loop-0-declines",
        "model-view-loop-2-declines",
        "fixture-view-loop-0-declines",
        "fixture-view-loop-2-declines",
        "fixture-view-impossible-exit",
    ],
)
def test_external_wait_view_separates_prior_declines(
    tmp_path: Path,
    view_kind: str,
    loop_declines: int,
    impossible_exit: bool,
    expected_loop_state: str | None,
    expected_error: str | None,
) -> None:
    node = _node_for_statechart()
    if node is None:
        pytest.skip("requires Node >=22.18 (excluding 23.0-23.5) to run vendored TypeScript")

    scripts_dir = ROOT / "skills" / "pstack" / "skills" / "statechart" / "scripts"
    view_path = (
        ROOT / "model" / "view.mjs"
        if view_kind == "model"
        else ROOT / "model" / "fixtures" / "external-wait.mjs"
    )
    driver = tmp_path / "driver.ts"
    driver.write_text(
        f"""
import {{ pathToFileURL }} from "node:url";
import {{ inspect }} from "node:util";
import {{ checkView }} from {json.dumps((scripts_dir / "frontends" / "view.ts").as_uri())};
import {{ compile }} from {json.dumps((scripts_dir / "pipeline.ts").as_uri())};

const rec = (fields: Record<string, unknown>) => ({{
  kind: "function" as const,
  printedAs: "record" as const,
  keys: Object.keys(fields),
  values: Object.values(fields),
}});

const mkState = (state: string, declines: number, start = false) => ({{
  vars: {{ state, counts: rec({{ declines }}) }},
  start,
  breaks: [],
}});

const states = new Map([
  ["w0", mkState("waiting-external", 0, true)],
  ["fix1", mkState("fixing", 1)],
  ["w2", mkState("waiting-external", 2)],
  ["stuck", mkState("stuck", 3)],
]);

const steps = [
  {{ from: "w0", to: "fix1", action: "T8Decline" }},
  {{ from: "fix1", to: "w2", action: "T4ShipAfter" }},
  {{ from: "w2", to: "stuck", action: "T8DeclineStuck" }},
];

if ({json.dumps(impossible_exit)}) {{
  states.set("w0_alt", mkState("waiting-external", 0, true));
  states.set("merged", mkState("merged", 0));
  steps.push({{ from: "w0_alt", to: "merged", action: "T8Ok" }});
}}

const loopDeclines = {loop_declines};
const bug =
  loopDeclines === 0
    ? {{ start: "w0", path: [], loop: 0, stutters: true }}
    : {{
        start: "w0",
        path: [
          {{ action: "T8Decline", state: "fix1", step: steps[0] }},
          {{ action: "T4ShipAfter", state: "w2", step: steps[1] }},
        ],
        loop: 2,
        stutters: true,
      }};

const rule = {{ kind: "property" as const, name: "ExternalWaitEnds" }};
const result = {{
  spec: {{
    module: "Orchestrator",
    folder: {json.dumps(str(ROOT / "model"))},
    variables: ["state", "counts"],
    invariants: [],
    properties: ["ExternalWaitEnds"],
    deadlock: false,
    written: [],
  }},
  graph: {{ states, steps }},
  paths: undefined,
  rules: [],
  properties: [
    {{ rule, outcome: "broken" as const, messages: undefined, bug, initialOnly: false }},
  ],
  exit: 1 as const,
  stop: undefined,
  drawing: undefined,
  states: {{ distinct: states.size, initial: 1, complete: true, cut: false }},
  messages: [],
}};

const mod = await import(pathToFileURL({json.dumps(str(view_path))}).href);
const checked = checkView(mod, inspect);
const compiled = compile(result, checked);
const chart = [...(compiled.files.get("chart.mmd") ?? [])].join("");
console.log(JSON.stringify({{ exit: compiled.exit, report: compiled.report, chart }}));
""",
        encoding="utf-8",
    )

    proc = subprocess.run(
        [node, "--disable-warning=ExperimentalWarning", str(driver)],
        capture_output=True,
        text=True,
        timeout=30,
    )

    if expected_error is not None:
        assert proc.returncode != 0
        assert f"The chart draws the step {expected_error}" in proc.stderr
        assert "but the ExternalWaitEnds loop cannot take it there." in proc.stderr
        return

    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    assert payload["exit"] == 1
    assert "## ExternalWaitEnds breaks" in payload["report"]
    assert f'The run stops in "{expected_loop_state}" forever.' in payload["report"]
    labels = dict(re.findall(r"^  (s\d+): (.+)$", payload["chart"], re.MULTILINE))
    edges = {
        (labels[src], labels[dst]): label
        for src, dst, label in re.findall(
            r"^  (s\d+) --> (s\d+): (.+)$", payload["chart"], re.MULTILINE
        )
    }
    assert edges[("waiting-external, 0 declined", "fixing")] == "declined"
    assert edges[("waiting-external, 2 declined", "stuck")] == "3rd decline"


def steps_run(stdout: str) -> list[int]:
    return [int(n) for n in re.findall(r"^(\d+)/23 ", stdout, re.M)]


@pytest.mark.parametrize("args", [["safety"], ["--check", "safety"], ["safety", "--check"]])
def test_check_sh_safety_runs_steps_1_to_20(tmp_path: Path, args: list[str]) -> None:
    env = passing_env(tmp_path, liveness="exit 1", no_fairness="exit 1", external_wait="exit 1")
    if "--check" in args:
        assert run_check(env, "safety").returncode == 0

    result = run_check(env, *args)

    assert result.returncode == 0, result.stderr
    assert steps_run(result.stdout) == list(range(1, 21))
    assert result.stdout.endswith("statechart ok\n")


def test_check_sh_liveness_runs_steps_21_to_23(tmp_path: Path) -> None:
    env = passing_env(tmp_path, convergence="exit 1", ci_resume="exit 1")

    result = run_check(env, "liveness")

    assert result.returncode == 0, result.stderr
    assert steps_run(result.stdout) == [21, 22, 23]
    assert result.stdout.endswith("statechart ok\n")
    assert not (tmp_path / "transitions.json").exists()


def test_check_sh_liveness_fails_when_the_liveness_check_breaks(tmp_path: Path) -> None:
    env = passing_env(tmp_path, liveness="breaks NoSilentStall '1. intake'")

    result = run_check(env, "liveness")

    assert result.returncode != 0
    assert "liveness exited 1, expected 0" in result.stderr
    assert "statechart ok" not in result.stdout
