from __future__ import annotations

import json
import shutil
import sys
from dataclasses import replace
from pathlib import Path

import pytest

from lib import eval_agent_replay as ar
from scripts import agent_replay as cli

FAKE = """#!{python}
import json, os, sys, time
from pathlib import Path
if sys.argv[1:3] == ["auth", "status"]:
    print(json.dumps({{"loggedIn": {signed_in}}}))
    sys.exit(0)
prompt = sys.stdin.read()
factory = Path(sys.argv[sys.argv.index("--add-dir") + 1])
assert str(factory) in prompt and "{{{{" not in prompt
with open({log!r}, "a") as log:
    log.write(json.dumps({{"argv": sys.argv[1:], "env": sorted(os.environ), "files": sorted(os.listdir("."))}}) + "\\n")
answers = json.loads(Path({answers!r}).read_text())
skill = (factory / "skills/factory/headless-engineering/SKILL.md").read_text()
answer = answers["edited" if "EDITED" in skill else "current"]
if answer == "sleep":
    time.sleep(60)
if answer == "error":
    print(json.dumps({{"is_error": True, "usage": {{"output_tokens": 0}}, "total_cost_usd": 0}}))
    sys.exit(0)
for name, text in answer.items():
    Path(name).write_text(text)
print(json.dumps({{"is_error": False, "usage": {{"output_tokens": 9}}, "total_cost_usd": 0.25}}))
"""


def _checkout(root: Path, note: str = "") -> Path:
    for tree in ar.SKILL_TREES:
        (root / tree).mkdir(parents=True)
    skill = root / "skills/factory/headless-engineering/SKILL.md"
    skill.parent.mkdir()
    skill.write_text(f"Build it. {note}")
    brief = root / ar.BRIEF
    brief.parent.mkdir(parents=True)
    shutil.copy(ar.ROOT / ar.BRIEF, brief)
    return root


@pytest.fixture
def rig(tmp_path):
    def make(current, edited="error", *, signed_in=True, seconds=20):
        answers, log, fake = tmp_path / "answers.json", tmp_path / "log.jsonl", tmp_path / "claude"
        answers.write_text(json.dumps({"current": current, "edited": edited}))
        fake.write_text(FAKE.format(python=sys.executable, signed_in=signed_in, log=str(log), answers=str(answers)))
        fake.chmod(0o755)
        return ar.ClaudeRunner("model-pin", "high", seconds, executable=str(fake)), log

    baseline = ar.Arm("baseline", _checkout(tmp_path / "current"))
    candidate = ar.Arm("candidate", _checkout(tmp_path / "edited", "EDITED"))
    return make, baseline, candidate


@pytest.mark.parametrize("case", ar.load_cases(), ids=lambda case: case.id)
def test_each_grader_reproduces_the_failure_and_accepts_the_reference(case):
    result = ar.verify_cases([case])
    assert result["invalid"] == [], result["rows"]
    assert result["model_runs"] == 0


def test_verify_rejects_a_case_that_no_longer_reproduces():
    case = ar.load_cases(ids=["running-since"])[0]
    assert ar.verify_cases([replace(case, known_bad=case.reference)])["invalid"] == ["running-since"]
    assert ar.verify_cases([replace(case, reference=case.known_bad)])["invalid"] == ["running-since"]


def test_a_live_pair_scores_each_arm_from_its_own_skills(rig, monkeypatch):
    make, baseline, candidate = rig
    case = ar.load_cases(ids=["running-since"])[0]
    runner, log = make(dict(case.known_bad), dict(case.reference))
    for name in ("GH_TOKEN", "ANTHROPIC_API_KEY", "ORCH_DB"):
        monkeypatch.setenv(name, "synthetic")

    result = ar.run_live([case], runner, baseline, candidate, repeats=2, jobs=2, max_runs=4)

    scores = result["scores"]["development"]
    assert scores["baseline"] == {
        "assigned": 2, "product_failure": 2, "cost_usd": 0.5,
        "basic_checks": {"passed": 4, "observed": 4}, "history_checks": {"passed": 0, "observed": 4},
    }
    assert scores["candidate"]["passed"] == 2
    assert scores["candidate"]["history_checks"] == {"passed": 4, "observed": 4}
    calls = [json.loads(line) for line in log.read_text().splitlines()]
    assert len(calls) == result["model_runs"] == 4
    for call in calls:
        assert not {"GH_TOKEN", "ANTHROPIC_API_KEY", "ORCH_DB"} & set(call["env"])
        assert call["files"] == sorted(case.files)
        assert call["argv"][call["argv"].index("--model") + 1] == "model-pin"


def test_an_agent_cannot_pass_by_editing_a_sealed_test():
    case = ar.load_cases(ids=["close-reason"])[0]
    gutted = {**case.known_bad, "tests/test_export_contract.py": "def test_nothing():\n    pass\n"}
    assert ar.verify_cases([replace(case, known_bad=gutted)])["invalid"] == []


@pytest.mark.parametrize(("answer", "status"), [("error", "setup_failure"), ("sleep", "timeout")])
def test_a_run_without_a_result_stays_in_the_denominator(rig, answer, status):
    make, baseline, _ = rig
    runner, _ = make(answer, seconds=20 if answer == "error" else 2)
    result = ar.run_live(ar.load_cases(ids=["stop-vm"]), runner, baseline, None, repeats=1, jobs=1, max_runs=1)
    score = result["scores"]["holdout"]["baseline"]
    assert (score["assigned"], score[status]) == (1, 1)
    assert "passed" not in score
    assert score["history_checks"] == {"passed": 0, "observed": 0}


def test_a_signed_out_cli_reports_no_score(rig, monkeypatch, capsys):
    make, baseline, _ = rig
    runner, log = make("error", signed_in=False)
    monkeypatch.setattr(cli, "ClaudeRunner", lambda *args: runner)
    with pytest.raises(SystemExit) as stopped:
        cli.main(["run", "--model", "model-pin", "--baseline", str(baseline.checkout)])
    output = capsys.readouterr()
    assert stopped.value.code == 2
    assert "not signed in" in output.err and output.out == ""
    assert not log.exists()


def test_a_plan_is_refused_before_any_run(rig):
    make, baseline, candidate = rig
    runner, log = make("error")
    cases = ar.load_cases()
    with pytest.raises(ValueError, match="over the limit"):
        ar.run_live(cases, runner, baseline, candidate, repeats=1, jobs=1, max_runs=len(cases))
    with pytest.raises(ValueError, match="same skills"):
        ar.run_live(cases, runner, baseline, ar.Arm("candidate", baseline.checkout), repeats=1, jobs=1, max_runs=60)
    assert not log.exists()


def test_a_case_cannot_write_outside_its_workspace(tmp_path):
    text = (ar.CASES / "stop-vm.yml").read_text().replace("  vms.py: |", "  ../vms.py: |", 1)
    (tmp_path / "stop-vm.yml").write_text(text)
    with pytest.raises(ValueError, match="leaves the workspace"):
        ar.load_cases(tmp_path)
