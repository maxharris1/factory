import json
import os
import re
import subprocess
import sys
import time
from dataclasses import replace
from pathlib import Path
from urllib.parse import urlsplit

import pytest

from lib.brief import render_brief, render_qa_brief
from lib.factory_md import load_factory_md
from lib.journeys import Journey, QaCheck, QaPlan, load_feature_map
from scripts.verify_dashboard import DASHBOARD_READY, FAILED_QA_CELL, boot, by_text, chrome, doctor, lane_env, preflight
from tests.dashboard_test_support import CHROME, needs_chrome
from tests.regenerate_brief_snapshots import QA_FACTS, _job

ROOT = Path(__file__).resolve().parents[1]
SKILL = ROOT / "skills/factory/verify-factory"
FEATURES = SKILL / "features"
RUN = "dashboard-qa-run"
GUIDE = (FEATURES / f"{RUN}.md").read_text()


def command(adopt):
    blocks = re.findall(r"```bash\n(.*?)```", GUIDE, re.S)
    matches = [block for block in blocks if "scripts/verify_dashboard.py" in block
               and ("--adopt-url" in block) == adopt]
    assert len(matches) == 1, "Expected one runnable example for this lane"
    return matches[0].strip()


def run_example(out, lane=None, **env):
    script = command(lane is not None)
    if CHROME:
        env.setdefault("CHROME_BIN", CHROME)
    if lane:
        root, url = lane
        env.update(QA_LANE_DIR=str(root), QA_LANE_PORT=str(urlsplit(url).port))
    start = time.monotonic()
    result = subprocess.run(
        ["bash", "-exc", script], cwd=ROOT, capture_output=True, text=True, timeout=480,
        env={**os.environ, "PATH": f"{Path(sys.executable).parent}:{os.environ['PATH']}",
             "EVIDENCE": str(out), **env},
    )
    output = out / "pass-test-output.txt"
    assert output.is_file(), result.stderr
    report = json.loads(output.read_text())
    print(result.stderr.strip(), ">", output, "exit", result.returncode, f"{time.monotonic() - start:.2f}s")
    assert result.returncode == report.get("exit_code", 0), report
    return report


@pytest.fixture
def lane(tmp_path):
    root = tmp_path / "lane"
    with boot(root, lane_env(root), 120) as url:
        before = preflight(url, 10)
        yield root, url
        assert preflight(url, 10) == before


def check_proof(report, out):
    assert report["ok"] and report["stage"] == "journey", report
    assert report["time_to_first_proof_seconds"] > 0
    assert [report[key] for key in ("selected_scenario_id", "proof_scenario_id", "proof_criterion_id")] == [
        "qa-2", "qa-2", "ac-2"]
    assert report["revision"] == subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
    assert report["tested_revision"]
    assert Path(report["screenshot"]) == out / "after-screenshot.png"
    assert Path(report["browser_events"]) == out / "browser-events.json"
    assert json.loads(Path(report["browser_events"]).read_text()) == []
    for name in ("after-screenshot.png", "qa-phone.png"):
        assert (out / name).read_bytes().startswith(b"\x89PNG")
    print({k: v for k, v in report.items() if k != "layout"}, out / "qa-phone.png")


@needs_chrome
def test_local_example(tmp_path_factory):
    out = tmp_path_factory.mktemp("builder")
    check_proof(run_example(out), out)


@needs_chrome
def test_prebooted_example(tmp_path_factory, lane):
    out = tmp_path_factory.mktemp("verifier")
    report = run_example(out, lane)
    assert report["url"] == lane[1]
    assert report["live_job"] == preflight(lane[1], 10)["live_job"]
    check_proof(report, out)


@needs_chrome
def test_manual_switch(tmp_path_factory, lane):
    out = tmp_path_factory.mktemp("manual")
    root, url = lane
    doctor(root, url, lane_env(root), 120)
    live = preflight(url, 10)["live_job"]
    print(f"{RUN} doctor passed at {url}")
    observations = []
    with chrome(Path(CHROME), (1440, 900), 60) as browser:
        browser.send("Page.navigate", url=url + "/session-drawer/")
        browser.click(by_text("a", "Open the Floor"), "Floor")
        browser.wait(DASHBOARD_READY, "live Floor")
        browser.click(f"""document.querySelector('a.tile[href$="&job={live}"]')""", "live job")
        browser.click(by_text("#run-thread button", "Sign in with GitHub"), "sign in")
        browser.wait("document.querySelector('#run-thread')?.innerText.includes('qa-approver')"
                     " && document.querySelector('#run-head .sd-badge')?.textContent.trim() === 'LIVE'", "qa-approver")
        browser.send("Page.navigate", url=url + "/ticket.html#t=maxharris1%2Ffactory%237")
        browser.click(by_text("a.tb-pick", FAILED_QA_CELL), "failed QA cell")
        browser.wait(DASHBOARD_READY, "live ticket")
        for n, name in [(2, "after-screenshot.png"), (4, "qa-4.png"), (2, "qa-2-return.png")]:
            if observations:
                browser.click(by_text("tr.qa-row th.qa-id", f"qa-{n}"), f"qa-{n}")
            browser.wait("document.querySelector('#qa-proof .qp-pre') !== null", "loaded proof")
            row, criterion, heading = browser.evaluate("""(() => {
                const row = document.querySelector('tr.qa-row[aria-selected=true]');
                return [row.querySelector('.qa-id').innerText, row.querySelector('.qa-ac').innerText,
                        document.querySelector('#qa-proof .qp-head .qa-h').innerText];
            })()""")
            assert (row, criterion, heading) == (f"qa-{n}", f"ac-{n}", f"qa-{n} · ac-{n}")
            (out / name).write_bytes(browser.screenshot())
            observations.append(f"{row} -> {heading} {out / name}")
        events = out / "browser-events.json"
        events.write_text(json.dumps(browser.events))
    checks = subprocess.check_output([sys.executable, SKILL / "browser_errors.py", "--origin", url, events], text=True)
    output = "\n".join([*observations, checks])
    (out / "pass-test-output.txt").write_text(output)
    print(output)


def test_unavailable_browser_preserves_manual_fallback(tmp_path):
    report = run_example(tmp_path, CHROME_BIN=str(tmp_path / "missing"))
    print(report)
    assert not report["ok"] and report["error_kind"] == "chrome_missing"
    assert "unverified" in GUIDE and "manual" in GUIDE.lower()
    assert "Open the Floor" in GUIDE and f"`{FAILED_QA_CELL}`" in GUIDE
    assert "python3 deploy/qa-dashboard-lane.py" in (SKILL / "SKILL.md").read_text()


def test_builder_and_qa_resolve_the_same_journey():
    config, _ = load_factory_md(ROOT / "factory.md")
    verify = config.qa.verify
    plan = QaPlan(verify, QA_FACTS.base_commit, (Journey(RUN),), (QaCheck("ac-1", (RUN,), "Read the proof."),))
    job = _job("build", "claude", 1, None, {
        "brief_text": "\n".join(plan.render()), "verify_skill": verify,
        "repo_skill_paths": [str((SKILL / "SKILL.md").relative_to(ROOT))],
        "proof": [{"id": "ac-1", "kind": "qa", "journeys": [RUN]}],
    })
    builder = render_brief(job, bot="claude-bot", context=None, context_note="test", factory_root="/srv/orch/factory")
    scenario = replace(QA_FACTS.scenarios[0], steps=(f"Follow {RUN}.",), pass_test="Read the proof.", pack="none")
    facts = replace(QA_FACTS, verify=verify, lane_config=config.qa.lane, scenarios=(scenario,),
                    links=replace(QA_FACTS.links, packs=()))
    qa = render_qa_brief(facts, "claude-cloud")
    assert f"with `{verify}`" in builder and f"ac-1 (qa): journeys {RUN}" in builder
    assert f"*/{verify}/SKILL.md" in qa and f"Follow {RUN}." in qa
    files = {p.name: p.read_text() for p in FEATURES.glob("*.md")}
    mapped = load_feature_map(verify, f"skills/factory/{verify}", files)
    path = next(j.path for j in mapped.journeys if j.id == RUN)
    assert (ROOT / path).read_text() == GUIDE
    assert f"(./{RUN}.md)" in files["README.md"]
    link = re.search(rf"\(features/{RUN}\.md#([^)]+)\)", (SKILL / "SKILL.md").read_text())
    assert link and link[1] in [h.lower().replace(" ", "-") for h in re.findall(r"^### (.+)$", GUIDE, re.M)]
    assert "fresh evidence" in GUIDE and "builder" in GUIDE.lower()
    cli = replace(scenario, steps=("Follow cli-scratch-db.",), pass_test="Read the scratch status.")
    unrelated = render_qa_brief(replace(facts, scenarios=(cli,)), "claude-cloud")
    for text in (unrelated, files["cli-scratch-db.md"]):
        assert RUN not in text and "verify_dashboard.py" not in text
    print(f"builder and QA -> {path}")
