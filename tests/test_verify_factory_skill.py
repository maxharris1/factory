from __future__ import annotations

import importlib.util
import inspect
import json
import os
import re
import sqlite3
import subprocess
import sys
import threading
import time
from dataclasses import replace
from datetime import date, datetime
from pathlib import Path
from urllib.parse import urlsplit

import yaml

from lib import cli, dashboard, dashboard_evals, dashboard_page
from lib.brief import render_qa_brief
from lib.commands import common as commands_common
from lib.dashboard_pages import inbox
from lib.dashboard_pages.backlog import backlog_model
from lib.factory_md import load_factory_md
from lib.item_owner import NOTE_LIMIT
from lib.journeys import load_feature_map, map_ids, match_pr_surface, parse_source_paths, skill_dir
from lib.load import split_front_matter
from lib.pstack_pin import ROOT, load_pin, verify_pin
from lib.queue import JobRequest, SQLiteJobQueue
from tests.regenerate_brief_snapshots import QA_FACTS
from tests.test_dashboard_inbox import (
    ACT_URL,
    CLOSE_HELD,
    LET_DRIVER,
    NOTE_BAR,
    OPEN_BULK,
    PASS_URL,
    QUEUED,
    SESSION,
    SIGNED_OUT,
    SNAP,
    _bulk,
    _card_snaps,
    _drawn,
    _flow,
    _ids,
    _pick,
    _results,
)
from tests.dashboard_test_support import _snapshot, needs_node
from tests.test_dashboard_inbox_keys import CURRENT as KEYS_CURRENT
from tests.test_dashboard_inbox_keys import SETTLE as KEYS_SETTLE
from tests.test_dashboard_inbox_keys import _currents
from tests.test_dashboard_inbox_keys import _run as _keys_run

SKILL_ROOT = ROOT / "skills" / "factory" / "verify-factory"
SKILL_MD = SKILL_ROOT / "SKILL.md"
FEATURES_DIR = SKILL_ROOT / "features"
RAIL_ASSETS = {"lib/dashboard_static/js/run_rail.js", "lib/dashboard_static/css/run_rail.css"}
EXPECTED_JOURNEYS = frozenset({
    "dashboard-mission-control",
    "dashboard-backlog-gates",
    "dashboard-inbox-acts",
    "dashboard-inbox-order",
    "dashboard-inbox-repos",
    "dashboard-session-drawer",
    "cli-scratch-db",
})
EXPECTED_PINNED = frozenset({
    "verify-factory/SKILL.md",
    "verify-factory/features/README.md",
    "verify-factory/features/cli-scratch-db.md",
    "verify-factory/features/dashboard-backlog-gates.md",
    "verify-factory/features/dashboard-inbox-acts.md",
    "verify-factory/features/dashboard-inbox-order.md",
    "verify-factory/features/dashboard-inbox-repos.md",
    "verify-factory/features/dashboard-mission-control.md",
    "verify-factory/features/dashboard-session-drawer.md",
})


def _headings(text: str, level: int) -> list[str]:
    marker, inside, found = "#" * level + " ", False, []
    for line in text.splitlines():
        if line.startswith("```"):
            inside = not inside
        elif not inside and line.startswith(marker):
            found.append(line[len(marker):].strip())
    return found


def _intro_paragraph(text: str) -> str:
    lines = text.splitlines()
    h1_index = next(i for i, line in enumerate(lines) if line.startswith("# "))
    h2_index = next(i for i, line in enumerate(lines[h1_index + 1:], start=h1_index + 1) if line.startswith("## "))
    return "\n".join(line.strip() for line in lines[h1_index + 1:h2_index] if line.strip())


def test_verify_factory_skill_frontmatter_and_sections() -> None:
    raw, body = split_front_matter(SKILL_MD.read_text(encoding="utf-8"))
    front = yaml.safe_load(raw)
    assert front["name"] == "verify-factory"
    assert isinstance(front["description"], str) and front["description"].strip()
    assert _headings(body, 2) == ["Launch", "Doctor", "Drive", "Evidence", "Cleanup"]


def test_verify_factory_skill_enforces_scratch_db_and_lane_rules() -> None:
    text = SKILL_MD.read_text(encoding="utf-8")
    for token in (
        "deploy/qa-dashboard-lane.py",
        "QA_LANE_DIR",
        "QA_LANE_PORT",
        "QA_LANE_PACK",
        "ORCH_DB",
        "ORCH_STATE_DIR",
        "bin/orch init-db",
        "/status.json",
        "/tickets.json",
        "/evals.json",
        "/api/session",
        "link-text",
        "LIVE",
    ):
        assert token in text, token
    lower = text.lower()
    assert "never open a live `orch.db`" in lower
    assert "never kill by process name" in lower


def test_verify_factory_feature_map_and_journeys() -> None:
    readme = (FEATURES_DIR / "README.md").read_text(encoding="utf-8")
    links = re.findall(r"\]\(\./([^)]+)\)", readme)
    assert links
    assert len(links) == len(set(links))
    linked_files = {FEATURES_DIR / rel for rel in links}
    actual_journeys = {path for path in FEATURES_DIR.glob("*.md") if path.name != "README.md"}
    assert linked_files == actual_journeys
    for path in sorted(actual_journeys):
        assert path.is_file()
        text = path.read_text(encoding="utf-8")
        assert len(_headings(text, 1)) == 1
        assert _intro_paragraph(text)
        assert _headings(text, 2) == [
            "Sub-features",
            "How to get to it (user POV)",
            "Driving it with verify-factory",
            "Gotchas",
            "Source paths",
        ]
        source_paths = parse_source_paths(text)
        assert source_paths, f"missing source paths in {path.name}"
        bullets = [line for line in _section(text, "Source paths").splitlines() if line.startswith("- ")]
        assert len(bullets) == len(set(bullets)), f"duplicate source paths in {path.name}"
        for seeded in source_paths:
            assert (ROOT / seeded).is_file(), f"seeded source path does not exist: {seeded}"


def test_verify_factory_docs_name_only_final_addresses_and_existing_paths() -> None:
    docs = [SKILL_MD, *sorted(FEATURES_DIR.glob("*.md"))]
    for doc in docs:
        for line in doc.read_text(encoding="utf-8").splitlines():
            for page in re.findall(r"[\w-]+\.html", line):
                redirect = page == "story.html" and "ticket.html" in line
                assert page in dashboard_page.PAGES or redirect, f"{doc.name} names {page}: {line}"
            for path in re.findall(r"(?<![\w/.-])(?:bin|deploy|lib|scripts|skills|tests)/[\w/.-]*\w\.\w+", line):
                assert (ROOT / path).exists(), f"{doc.name} names a missing path {path}"


def test_verify_factory_journeys_and_brief_discovery() -> None:
    skill_paths = tuple(sorted(path.relative_to(ROOT).as_posix() for path in ROOT.rglob("verify-factory/SKILL.md")))
    assert skill_paths == ("skills/factory/verify-factory/SKILL.md",)
    assert skill_dir(skill_paths, "verify-factory") == "skills/factory/verify-factory"
    assert map_ids(path.name for path in FEATURES_DIR.iterdir()) == EXPECTED_JOURNEYS
    brief = render_qa_brief(replace(QA_FACTS, verify="verify-factory"), "claude-cloud")
    assert "git ls-files '*/verify-factory/SKILL.md'" in brief
    assert '"method": "verify-factory"' in brief


def test_every_journey_url_is_on_the_origin_the_qa_brief_permits() -> None:
    config, _findings = load_factory_md(ROOT / "factory.md")
    assert config is not None and config.qa is not None
    brief = render_qa_brief(replace(QA_FACTS, verify="verify-factory", lane_config=config.qa.lane), "claude-cloud")
    permitted = re.search(r"Give input only through the UI at `([^`]+)`", brief).group(1)
    origin = urlsplit(permitted)._replace(path="", query="", fragment="")
    for path in sorted(FEATURES_DIR.glob("*.md")):
        text = re.sub(r"\$\{[A-Z_]+:-([^}]*)\}", r"\1", path.read_text(encoding="utf-8"))
        for url in re.findall(r"https?://[^\s`)'\"]+", text):
            assert urlsplit(url)._replace(path="", query="", fragment="") == origin, (path.name, url)


def test_every_browser_journey_proof_handles_the_session_404_and_the_favicon() -> None:
    proofs = {
        path.name: re.search(r"^- \*\*Proof\.\*\*.*$", path.read_text(encoding="utf-8"), re.M)
        for path in sorted(FEATURES_DIR.glob("dashboard-*.md"))
    }
    assert proofs
    for name, proof in proofs.items():
        assert proof is not None, name
        text = proof.group(0)
        shared_check = (
            "the recipe and `/favicon.ico` route in `Browser-error check` in `../SKILL.md`" in text
            and "browser_errors.py --origin" in text
            and "--read-only" in text
        )
        by_eye = "`GET /api/session -> 404`" in text and "`GET /favicon.ico -> 404`" in text
        assert shared_check or by_eye, name


def test_verify_factory_is_pinned_in_skills_lock() -> None:
    assert verify_pin(ROOT) == []
    factory_hashes = load_pin(ROOT).factory_hashes()
    assert EXPECTED_PINNED <= set(factory_hashes)


def _section(text: str, heading: str) -> str:
    lines, inside, collecting, captured = text.splitlines(), False, False, []
    for line in lines:
        if line.startswith("```"):
            inside = not inside
        elif not inside and line.startswith("## "):
            if collecting:
                break
            if line[3:].strip() == heading:
                collecting = True
                continue
        if collecting:
            captured.append(line)
    assert captured, f"missing section: {heading}"
    return "\n".join(captured)


def _bash_blocks(text: str) -> list[str]:
    return [match.group(1) for match in re.finditer(r"```bash\n(.*?)```", text, flags=re.DOTALL)]


def _orch_commands(text: str) -> list[str]:
    commands: list[str] = []
    for block in _bash_blocks(text):
        joined = re.sub(r"\\\n\s*", " ", block)
        for line in joined.splitlines():
            stripped = line.strip()
            if "python3 bin/orch " in stripped and "<subcommand>" not in stripped:
                commands.append(stripped)
    without_fences = re.sub(r"```.*?```", "", text, flags=re.DOTALL)
    for match in re.finditer(r"`([^`]+)`", without_fences):
        cmd = match.group(1).strip()
        if "python3 bin/orch " in cmd and "<subcommand>" not in cmd:
            commands.append(cmd)
    return commands


def _lane():
    spec = importlib.util.spec_from_file_location("qa_dashboard_lane", ROOT / "deploy" / "qa-dashboard-lane.py")
    assert spec is not None and spec.loader is not None
    lane = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(lane)
    return lane


def _seed_scratch_lane(lane_dir: Path) -> Path:
    lane = _lane()
    run_dir = lane_dir / "run"
    db, evals = run_dir / "orch.db", run_dir / "evals"
    evals.mkdir(parents=True)
    lane.write_weeks(evals, date.today())
    now = time.time()
    clock = [now]
    queue = SQLiteJobQueue(db, clock=lambda: clock[0])
    lane.seed_tickets(queue, clock, now)
    for ticket, action, recipient in lane.JOBS:
        request = JobRequest(
            repo=lane.REPO,
            ticket_id=ticket,
            action=action,
            recipient=recipient,
            source_comment_id=f"qa-{ticket}",
            timeout_seconds=600,
        )
        queue.enqueue(request, dedupe_key=f"qa-lane-{ticket}")
    return db


def _write_python_shim(shim_dir: Path, log_path: Path, body: str) -> None:
    shim_dir.mkdir(parents=True, exist_ok=True)
    shim = shim_dir / "python3"
    shim.write_text(
        "#!/bin/sh\n"
        f'printf "%s\\t%s\\n" "${{PYTHONPATH:-}}" "$*" >> "{log_path}"\n'
        f"{body}\n",
        encoding="utf-8",
    )
    shim.chmod(0o755)


def test_verify_factory_doctor_and_docs_adopt_default_lane_dir_and_pkgs(tmp_path: Path) -> None:
    skill_text = SKILL_MD.read_text(encoding="utf-8")
    doctor_blocks = _bash_blocks(_section(skill_text, "Doctor"))
    assert len(doctor_blocks) == 2
    cli_block = doctor_blocks[1]

    shim_dir = tmp_path / "shim-bin"
    log_default = tmp_path / "default.log"
    _write_python_shim(shim_dir, log_default, "exit 0")
    base_env = {k: v for k, v in os.environ.items() if k not in {"QA_LANE_DIR", "ORCH_DB", "PYTHONPATH"}}
    base_env["PATH"] = f"{shim_dir}:{os.environ['PATH']}"

    result_default = subprocess.run(
        ["bash", "-c", cli_block],
        cwd=ROOT,
        env=base_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result_default.returncode == 0, result_default.stderr
    default_calls = log_default.read_text(encoding="utf-8").splitlines()
    status_calls = [line for line in default_calls if "bin/orch status " in line]
    assert status_calls
    assert "--db /tmp/factory-qa-lane/run/orch.db" in status_calls[0], status_calls[0]
    assert "--db /run/orch.db" not in status_calls[0], status_calls[0]

    custom_lane = tmp_path / "custom-lane"
    pkgs_dir = custom_lane / "pkgs"
    pkgs_dir.mkdir(parents=True)
    log_pkgs = tmp_path / "pkgs.log"
    _write_python_shim(shim_dir, log_pkgs, "exit 0")
    pkgs_env = {**base_env, "QA_LANE_DIR": str(custom_lane)}
    result_pkgs = subprocess.run(
        ["bash", "-c", cli_block],
        cwd=ROOT,
        env=pkgs_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result_pkgs.returncode == 0, result_pkgs.stderr
    pkgs_calls = log_pkgs.read_text(encoding="utf-8").splitlines()
    assert len(pkgs_calls) >= 2
    for call in pkgs_calls:
        pypath, _args = call.split("\t", 1)
        assert str(pkgs_dir) in pypath.split(":"), call
    assert any(f"--db {custom_lane}/run/orch.db" in call for call in pkgs_calls), pkgs_calls

    unguarded_pattern = re.compile(r"(?<!\{)\$QA_LANE_DIR/(?:run|snapshot|orch\.yml)")
    for doc_path in (SKILL_MD, *sorted(FEATURES_DIR.glob("*.md"))):
        doc_text = doc_path.read_text(encoding="utf-8")
        assert not unguarded_pattern.search(doc_text), f"unguarded $QA_LANE_DIR path in {doc_path.name}"

    launch_section = _section(skill_text, "Launch")
    assert "/tmp/factory-qa-lane" in launch_section
    assert "PYTHONPATH" in launch_section
    assert "pkgs" in launch_section
    assert "without starting another instance" in launch_section.lower()

    cleanup_section = _section(skill_text, "Cleanup")
    assert '[ -n "${LANE_PID:-}" ]' in cleanup_section


def test_verify_factory_cli_commands_and_check_config_contract(tmp_path: Path) -> None:
    bad = subprocess.run(
        [sys.executable, "bin/orch", "check-config", "--db", str(tmp_path / "orch.db")],
        cwd=ROOT,
        env={k: v for k, v in os.environ.items() if k != "ORCH_DB"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert bad.returncode == 2, bad.stderr
    assert "unrecognized arguments" in bad.stderr

    seeded_lane = tmp_path / "seeded-lane"
    _seed_scratch_lane(seeded_lane)
    init_lane = tmp_path / "init-lane"
    init_lane.mkdir()
    (init_lane / "orch.yml").write_text(
        "poll_seconds: 30\n"
        "grok:\n"
        "  webhook_url_env: FACTORY_WEBHOOK_URL\n"
        "  webhook_auth_env: FACTORY_WEBHOOK_AUTH\n"
        "  webhook_key_env: FACTORY_WEBHOOK_KEY\n"
        "projects:\n"
        "  - repo: maxharris1/factory\n"
        "    factory_ref: main\n",
        encoding="utf-8",
    )

    skill_text = SKILL_MD.read_text(encoding="utf-8")
    cli_doc_text = (FEATURES_DIR / "cli-scratch-db.md").read_text(encoding="utf-8")
    commands = _orch_commands(skill_text) + _orch_commands(cli_doc_text)
    assert len(commands) >= 7, commands

    py_bin = str(Path(sys.executable).parent)
    base_env = {k: v for k, v in os.environ.items() if k != "ORCH_DB"}
    base_env["PATH"] = f"{py_bin}:{os.environ['PATH']}"

    for cmd in commands:
        lane_dir = init_lane if "bin/orch init-db" in cmd else seeded_lane
        result = subprocess.run(
            ["bash", "-c", cmd],
            cwd=ROOT,
            env={**base_env, "QA_LANE_DIR": str(lane_dir)},
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == 0, f"command failed ({result.returncode}): {cmd}\nstderr: {result.stderr}"

    drive_section = _section(skill_text, "Drive")
    assert "plus `check-config`" not in drive_section
    assert "no `--db`" in drive_section.lower() or "without `--db`" in drive_section.lower()

    how_section = _section(cli_doc_text, "How to get to it (user POV)")
    assert "check-config" in how_section
    assert "no `--db`" in how_section.lower() or "without `--db`" in how_section.lower()


def test_verify_factory_doctor_checks_fail_fast(tmp_path: Path) -> None:
    skill_text = SKILL_MD.read_text(encoding="utf-8")
    doctor_blocks = _bash_blocks(_section(skill_text, "Doctor"))
    assert len(doctor_blocks) == 2
    http_block, cli_block = doctor_blocks

    for failing_path in ("/status.json", "/tickets.json", "/evals.json"):
        script = (
            "curl() {\n"
            '  local url="${@: -1}"\n'
            f'  case "$url" in *"{failing_path}") return 22 ;; esac\n'
            "  return 0\n"
            "}\n"
            f"{http_block}\n"
        )
        result = subprocess.run(["bash", "-c", script], capture_output=True, text=True, check=False)
        assert result.returncode == 22, f"expected 22 when {failing_path} fails, got {result.returncode}"

    ok_script = f"curl() {{ return 0; }}\n{http_block}\n"
    ok_result = subprocess.run(["bash", "-c", ok_script], capture_output=True, text=True, check=False)
    assert ok_result.returncode == 0, ok_result.stderr

    for fail_subcmd in ("status", "check-config"):
        shim_dir = tmp_path / f"shim-{fail_subcmd}"
        log_path = tmp_path / f"{fail_subcmd}.log"
        _write_python_shim(
            shim_dir,
            log_path,
            f'case "$*" in *"bin/orch {fail_subcmd}"*) exit 1 ;; esac\nexit 0',
        )
        env = {k: v for k, v in os.environ.items() if k not in {"QA_LANE_DIR", "ORCH_DB"}}
        env["PATH"] = f"{shim_dir}:{os.environ['PATH']}"
        result = subprocess.run(["bash", "-c", cli_block], cwd=ROOT, env=env, capture_output=True, text=True, check=False)
        assert result.returncode != 0, f"expected non-zero when bin/orch {fail_subcmd} fails"

    shim_ok = tmp_path / "shim-ok"
    _write_python_shim(shim_ok, tmp_path / "ok.log", "exit 0")
    env_ok = {k: v for k, v in os.environ.items() if k not in {"QA_LANE_DIR", "ORCH_DB"}}
    env_ok["PATH"] = f"{shim_ok}:{os.environ['PATH']}"
    cli_ok = subprocess.run(["bash", "-c", cli_block], cwd=ROOT, env=env_ok, capture_output=True, text=True, check=False)
    assert cli_ok.returncode == 0, cli_ok.stderr


def test_verify_factory_backlog_fed_today_matches_local_day_window() -> None:
    fixture = json.loads((ROOT / "tests" / "fixtures" / "dashboard_backlog" / "status.json").read_text(encoding="utf-8"))
    expected_by_hour = (
        (0, []),
        (1, ["130"]),
        (2, ["130", "50"]),
        (12, ["130", "50"]),
    )
    for hour, expected_fed in expected_by_hour:
        epoch = datetime(2026, 6, 15, hour, 0, 0).timestamp()
        model = backlog_model({**fixture, "generated_at_epoch": epoch})
        assert [item["issue"] for item in model.fed] == expected_fed, f"hour={hour}"
        assert (
            model.counters.ready,
            model.counters.fed,
            model.counters.gated,
            model.counters.can_start,
        ) == (18, 2, 14, 2)

    doc = (FEATURES_DIR / "dashboard-backlog-gates.md").read_text(encoding="utf-8")
    assert "generated_at_epoch" in doc
    assert "since_midnight" in doc
    assert "Nothing fed today." in doc
    assert "3600" in doc and "7200" in doc
    assert "and `#bl-fed` (`Fed today`) renders fixture tickets `cleffy#130` and `cleffy#50`." not in doc


def test_verify_factory_backlog_all_filter_restores_the_rows_recorded_before_expansion() -> None:
    fixture = json.loads((ROOT / "tests" / "fixtures" / "dashboard_backlog" / "status.json").read_text(encoding="utf-8"))
    capped = [gate.key for gate in backlog_model(fixture).shown]
    expanded = [gate.key for gate in backlog_model(fixture, show_all=True).shown]
    assert (len(capped), len(expanded)) == (10, 14)

    journey = _section((FEATURES_DIR / "dashboard-backlog-gates.md").read_text(encoding="utf-8"), "Driving it with verify-factory")
    record = journey.index("as the capped baseline")
    assert record < journey.index("Click `Show all gates`")
    filters = journey[journey.index("**Project filters.**"):]
    filters = filters[:filters.index("\n")]
    assert "Note the gate rows" not in filters
    all_click = filters[filters.index('Click `[data-project=""]`'):]
    assert "renders exactly the capped baseline rows." in all_click


def _source_rel(obj: object) -> str:
    source = inspect.getsourcefile(obj)
    assert source is not None, f"could not resolve source file for {obj!r}"
    return Path(source).resolve().relative_to(ROOT).as_posix()


def test_verify_factory_source_paths_cover_documented_cli_and_dashboard_entry_points() -> None:
    files = {
        path.name: path.read_text(encoding="utf-8")
        for path in sorted(FEATURES_DIR.iterdir())
        if path.is_file()
    }
    feature_map = load_feature_map("verify-factory", "skills/factory/verify-factory", files)

    cli_text = files["cli-scratch-db.md"]
    documented_subcommands = set(
        re.findall(r"\bbin/orch\s+([a-z][a-z0-9-]*)\b", _section(cli_text, "Driving it with verify-factory"))
    )
    subcommand_handlers = {
        "check-config": cli._check_config,
        "init-db": cli._init_db,
        "status": cli.status_main,
        "trace": cli._trace,
        "harness-report": cli._harness_report,
        "dashboard": cli.dashboard_main,
    }
    assert documented_subcommands == set(subcommand_handlers)

    expected_cli_paths = {
        "bin/orch",
        "lib/cli.py",
        "deploy/qa-dashboard-lane.py",
        _source_rel(commands_common),
        _source_rel(cli.trace),
        _source_rel(cli.harness_report),
        _source_rel(dashboard),
        _source_rel(dashboard_evals),
        *(_source_rel(handler) for handler in subcommand_handlers.values()),
    }
    cli_source_paths = set(parse_source_paths(cli_text))
    assert expected_cli_paths <= cli_source_paths
    for path in sorted(expected_cli_paths):
        hit = match_pr_surface([path], feature_map=feature_map)
        assert "cli-scratch-db" in hit.source_path_journeys, path

    expected_backlog_paths = {
        "deploy/factory-dashboard-http.py",
        "deploy/qa-dashboard-lane.py",
        "lib/dashboard.py",
        "lib/dashboard_page.py",
        "lib/dashboard_pages/backlog.py",
        "lib/dashboard_pages/mc_shell.py",
        "lib/dashboard_static/js/backlog.js",
        "lib/dashboard_static/js/mc_shell.js",
        "lib/dashboard_static/js/common_tail.js",
        "lib/dashboard_static/css/backlog.css",
        "lib/dashboard_static/css/mc_shell.css",
        "tests/fixtures/dashboard_backlog/status.json",
    }
    backlog_source_paths = set(parse_source_paths(files["dashboard-backlog-gates.md"]))
    assert expected_backlog_paths <= backlog_source_paths
    for path in sorted(expected_backlog_paths):
        hit = match_pr_surface([path], feature_map=feature_map)
        assert "dashboard-backlog-gates" in hit.source_path_journeys, path

    expected_mc_shared_paths = {
        "deploy/factory-dashboard-http.py",
        "deploy/qa-dashboard-lane.py",
        "lib/dashboard.py",
        "lib/dashboard_evals.py",
        "lib/dashboard_page.py",
        "lib/dashboard_pages/mc_shell.py",
        "lib/dashboard_pages/story.py",
        "lib/dashboard_pages/tickets.py",
        "lib/dashboard_static/js/mc_shell.js",
        "lib/dashboard_static/js/story_core.js",
        "lib/dashboard_static/js/tickets.js",
        "lib/dashboard_static/js/common_tail.js",
        "lib/dashboard_static/css/mc_shell.css",
        "lib/dashboard_static/css/story.css",
        "lib/dashboard_static/css/tickets.css",
    }
    mc_source_paths = set(parse_source_paths(files["dashboard-mission-control.md"]))
    assert expected_mc_shared_paths <= mc_source_paths
    for path in sorted(expected_mc_shared_paths):
        hit = match_pr_surface([path], feature_map=feature_map)
        assert "dashboard-mission-control" in hit.source_path_journeys, path

    all_seeded = cli_source_paths | backlog_source_paths | mc_source_paths
    for qa_only in (
        "lib/dashboard_static/js/accounts.js",
        "lib/dashboard_pages/accounts.py",
        "lib/dashboard_static/css/accounts.css",
    ):
        assert qa_only not in all_seeded, qa_only



def _seeded_snapshot(lane_dir: Path) -> dict:
    lane = _lane()
    run = lane_dir / "run"
    run.mkdir(parents=True)
    lane.seed(run, time.time())
    config, job_states, poll_seconds, orch = lane.dashboard_cli.load_config(None, "qa-lane")
    return lane.dashboard_cli.collect(
        run / "orch.db", now=time.time(), evals_dir=run / "evals", refresh_seconds=config.refresh_seconds,
        job_states=job_states, poll_seconds=poll_seconds, orch=orch,
    )


def _seeded_job_ids(lane_dir: Path) -> dict[str, list[str]]:
    snapshot = _seeded_snapshot(lane_dir)
    tickets = json.loads(dashboard.tickets_json(snapshot))["tickets"]
    return {
        key.split("#")[1]: ["".join(job["job_parts"]) for visit in record["visits"] for job in visit["jobs"]]
        for key, record in tickets.items() if key in ("maxharris1/factory#4", "maxharris1/factory#5")
    }


def test_mission_control_journey_selects_by_address_and_falls_back_on_a_foreign_job(tmp_path: Path) -> None:
    doc = (FEATURES_DIR / "dashboard-mission-control.md").read_text(encoding="utf-8")
    step = _driving_step(doc, "Ticket selection.")
    for phrase in (
        "Click the oldest cell, `build r1 claude`: the address becomes `#t=maxharris1%2Ffactory%234&job=`",
        "Press the browser's Back button: the address is `#t=maxharris1%2Ffactory%234` again and only the "
        "`fix r1 claude live` cell has `aria-current=\"true\"`",
        "the `qa r1 passed` cell's link",
        "Open `/ticket.html#t=maxharris1%2Ffactory%234&job=<that id>`",
        "only the `fix r1 claude live` cell has `aria-current=\"true\"`, the run view (`#tk-view .rv`) shows "
        "`Open live transcript` for the running job, and the address still ends `&job=<that id>`",
        "the click and Back load no new document",
        "a script error here fails the journey",
    ):
        assert phrase in step, phrase
    assert {"lib/dashboard_static/js/ticket_view.js", "lib/dashboard_static/js/run_view.js"} <= set(parse_source_paths(doc))

    jobs = _seeded_job_ids(tmp_path)
    assert [len(job) for job in jobs["4"]] == [32, 32, 32]
    (foreign,) = jobs["5"]
    assert len(foreign) == 32 and foreign not in jobs["4"]


def test_mission_control_journey_checks_the_run_view_across_five_polls(tmp_path: Path) -> None:
    doc = (FEATURES_DIR / "dashboard-mission-control.md").read_text(encoding="utf-8")
    ticket = next(line for line in _section(doc, "Sub-features").splitlines()
                  if line.startswith("- `mission-control-ticket` "))
    assert "`Plan` card" in ticket and "`No plan published`" in ticket
    step = _driving_step(doc, "Ticket run view.")
    for phrase in (
        "At a 1440x900 viewport, open `/ticket.html#t=maxharris1%2Ffactory%234`",
        "`section#tk-view` holds one child, `div.rv`, and no `[data-sec=\"liverun\"]` panel",
        "no `Live run` heading",
        "`#run-head` with a harness chip `.bot`, no `.sd-badge`",
        "the thread area `#run-thread`",
        "an empty `#run-composer`",
        "its `data-px` is `patch`",
        "`data-px-key` is `job-` followed by the first 8 hex of `data-drawer-job`",
        "The right column `div.rv-side` is 320px wide",
        "`#run-rail`",
        "`Plan` card",
        "`No plan published`",
        "wait for five more `/status.json` responses",
        "`document.getElementById('tk-view')` is the kept node",
        "its only child is still the kept `div.rv`",
        "a script error here fails the journey",
    ):
        assert phrase in step, phrase
    assert "empty `#run-rail`" not in step
    assert RAIL_ASSETS <= set(parse_source_paths(doc))
    assert ".rv{display:grid;grid-template-columns:minmax(0,1fr) 320px;" in (
        ROOT / "lib" / "dashboard_static" / "css" / "run_view.css").read_text(encoding="utf-8")

    (row,) = [r for r in _seeded_snapshot(tmp_path)["running"] if r["ticket_id"] == "4"]
    assert (row["action"], row["job_state"]) == ("fix", "running")
    table = dashboard_page.px_table()
    assert table["states"][table["actions"]["fix"]]["effect"] == "patch"


INBOX_PACK = ROOT / "tests" / "fixtures" / "dashboard_inbox_order"
INBOX_ORDER = {
    "inbox-order-initial": {
        "Review stopped on a repeat": ["acme/app#R-3", "acme/app#R-1", "acme/app#R-2"],
        "A question for you": ["acme/app#4", "acme/app#78", "acme/app#2", "acme/app#1", "acme/app#8", "acme/app#9"],
        "Stopped, needs a call": ["acme/app#10", "acme/app#11"],
    },
    "inbox-order-poll": {
        "Review stopped on a repeat": ["acme/app#R-3", "acme/app#R-1", "acme/app#R-2"],
        "A question for you": ["acme/app#78", "acme/app#1", "acme/app#2", "acme/app#8", "acme/app#4", "acme/app#9"],
        "Stopped, needs a call": ["acme/app#10", "acme/app#11"],
    },
}


def _inbox_pack(tmp_path: Path) -> dict:
    return {**_snapshot(tmp_path), **json.loads((INBOX_PACK / "status.json").read_text(encoding="utf-8"))}


def _inbox_order(snapshot: dict) -> dict[str, list[str]]:
    return {kind.heading: [inbox.row_key(row) for row in rows] for kind, rows in inbox.groups(snapshot)}


def _quoted(keys: list[str]) -> str:
    return ", ".join(f"`{key}`" for key in keys)


def test_verify_factory_inbox_order_journey_shows_the_rank_on_load_and_after_a_poll(tmp_path: Path) -> None:
    doc = (FEATURES_DIR / "dashboard-inbox-order.md").read_text(encoding="utf-8")
    for feature, order in INBOX_ORDER.items():
        bullet = next(line for line in _section(doc, "Sub-features").splitlines() if f"`{feature}`" in line)
        assert _quoted(order["A question for you"]) in bullet, feature
    driving = _section(doc, "Driving it with verify-factory")
    assert "QA_LANE_PACK" not in doc
    assert _bash_blocks(driving) == []
    assert "Give no input and do not reload." in driving

    snapshot = _inbox_pack(tmp_path / "seed")
    assert _inbox_order(snapshot) == INBOX_ORDER["inbox-order-initial"]
    assert _inbox_order(_lane().order_poll(snapshot)) == INBOX_ORDER["inbox-order-poll"]

    feature_map = load_feature_map("verify-factory", "skills/factory/verify-factory", {
        path.name: path.read_text(encoding="utf-8") for path in sorted(FEATURES_DIR.iterdir()) if path.is_file()})
    for path in ("lib/dashboard_pages/inbox.py", "lib/dashboard_static/js/inbox.js", "lib/dashboard.py"):
        assert "dashboard-inbox-order" in match_pr_surface([path], feature_map=feature_map).source_path_journeys, path


@needs_node
def test_verify_factory_inbox_order_pack_keeps_passed_longest_first_and_bulk_in_shown_order(tmp_path: Path) -> None:
    snapshot = _inbox_pack(tmp_path / "seed")
    panel = _drawn(tmp_path / "passed", snapshot)["html"]["in-driver"]
    body = panel.split('<h2 class="in-pass">Passed to the driver by you</h2>', 1)[1]
    assert re.findall(r'data-key="([^"]*)"', body) == ["acme/app#21", "acme/app#20"]

    out = _bulk(tmp_path / "bulk", snapshot, SESSION, [OPEN_BULK, ["settle", None], ["snap", ["in-list", "in-card"]]])
    (opened,) = [step["snap"] for step in out["steps"] if "snap" in step]
    assert [shown.split(" ")[0] for shown in _ids(opened["in-card"])] == ["app#R-3", "app#R-1", "app#R-2"]

    doc = (FEATURES_DIR / "dashboard-inbox-order.md").read_text(encoding="utf-8")
    assert "`acme/app#21`, `acme/app#20`" in doc
    assert "`app#R-3`, `app#R-1`, `app#R-2`" in doc


def _driving_step(doc: str, title: str) -> str:
    (step,) = [line for line in _section(doc, "Driving it with verify-factory").splitlines()
               if line.startswith(f"- **{title}")]
    return step


def _row_click(key: str) -> list:
    return ["click", {"attr": {"data-key": key}}]


def _text(html: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", html)).strip()


@needs_node
def test_verify_factory_inbox_order_keys_steps_match_the_pack(tmp_path: Path) -> None:
    doc = (FEATURES_DIR / "dashboard-inbox-order.md").read_text(encoding="utf-8")
    snapshot = _inbox_pack(tmp_path / "seed")

    keys = _driving_step(doc, "Keys.")
    walk = re.search(r"press `j`, `j`, `k`, `s` on the page body\. [^:]*: ((?:`[^`]+`(?:, )?)+)\.", keys)
    assert walk, keys
    walked = _keys_run(tmp_path / "walk", snapshot, SIGNED_OUT,
                       [step for key in "jjks" for step in (["key", key], KEYS_SETTLE, KEYS_CURRENT)])
    assert _quoted(_currents(walked)) == walk.group(1)
    assert walked["posts"] == []
    cross = re.search(r"Click `([^`]+)` and press `j`: `([^`]+)`", keys)
    assert cross, keys
    crossed = _keys_run(tmp_path / "cross", snapshot, SIGNED_OUT,
                        [_row_click(cross.group(1)), KEYS_SETTLE, ["key", "j"], KEYS_SETTLE, KEYS_CURRENT])
    assert _currents(crossed) == [cross.group(2)]

    digits = _driving_step(doc, "Digit keys, `d` and the text-field guard")
    for route in ("`**/api/session`", "`**/api/act`", "`**/api/settings`", "`**/api/ask*`", "`**/inbox-order/status.json`"):
        assert route in digits, route
    assert '`actions` set to `["answer", "close", "hand-off"]`, its `wait.comment_id` set to `"C4"`' in digits
    ask = json.loads(re.search(r"`\*\*/api/ask\*` fulfills `200` with `([^`]+)`", digits).group(1))
    edited = json.loads(json.dumps(snapshot))
    (four,) = [t for t in edited["tickets"] if t["repo"] == "acme/app" and t["ticket_id"] == "4"]
    four["actions"], four["wait"]["comment_id"] = ["answer", "close", "hand-off"], "C4"
    api = SESSION | {"/api/ask?repo=acme%2Fapp&id=C4": {"status": 200, "body": ask},
                     ACT_URL: {"status": 201, "body": {"url": ask["url"]}},
                     PASS_URL: {"status": 202, "body": {"id": "qa-keys-1"}}}
    toast = ["snap", ["in-toast"]]
    out = _keys_run(tmp_path / "digits", edited, api, [
        _row_click("acme/app#4"), KEYS_SETTLE, ["snap", ["in-card"]],
        ["focus", NOTE_BAR], ["keyon", "j"], ["keyon", "2"], KEYS_SETTLE, KEYS_CURRENT, toast,
        ["key", "2"], KEYS_SETTLE, toast, ["button", "Undo"], KEYS_SETTLE,
        ["key", "4"], KEYS_SETTLE, toast, ["button", "Undo"], KEYS_SETTLE,
        ["key", "9"], KEYS_SETTLE, toast,
        ["key", "1"], KEYS_SETTLE, ["button", "Send now"], KEYS_SETTLE,
        _row_click("acme/app#78"), KEYS_SETTLE, ["focus", NOTE_BAR], ["type", "qa key note"], ["key", "d"], KEYS_SETTLE,
        ["snap", ["in-card"]]])
    snaps = [step["snap"] for step in out["steps"] if "snap" in step]
    card = snaps[0]["in-card"]
    assert re.findall(r'<button class="in-q-choice"[^>]*>([^<]*)', card) == ["sqlite", "postgres"]
    assert card.index('class="in-q-choice"') < card.index('data-act="answer"') < card.index('data-act="close"')
    options = re.search(r"before the `([^`]+)`, `([^`]+)` and `([^`]+)` options", digits)
    assert options, digits
    assert re.findall(r'<b class="in-opt-name"[^>]*>([^<]*)', card) == list(options.groups())
    assert _currents(out) == ["acme/app#4"]
    shown = [_text(snap["in-toast"]) for snap in snaps[1:5]]
    documented = re.findall(r"`((?:Answer|Close) on app#4 sends in 5 seconds\.)`", digits)
    assert shown[0] == "" and shown[3] == "" and len(documented) == 2
    for text, said in zip(shown[1:3], documented):
        assert text.startswith(said), (text, said)
    act_body, pass_body = (json.loads(body) for body in re.findall(r"recorded `/api/[a-z]+` body, `([^`]+)`", digits))
    assert [post["body"] for post in out["posts"] if post["url"] == ACT_URL] == [act_body]
    assert [post["body"] for post in out["posts"] if post["url"] == PASS_URL] == [pass_body]
    assert "Queued. Applies within about 2 minutes." in snaps[-1]["in-card"]

    skip = _driving_step(doc, "Phone Skip.")
    assert "reload `/inbox-order/inbox.html`" in skip and "Within 20 s of the load" in skip
    tap = re.search(r"tap `([^`]+)`, confirm the card shows a `Skip` button .* moves to `([^`]+)` with no `POST`", skip)
    assert tap, skip
    tapped = [["phone", None], _row_click(tap.group(1)), KEYS_SETTLE, ["button", "Skip"], KEYS_SETTLE, KEYS_CURRENT]
    on_load = _keys_run(tmp_path / "phone", snapshot, SIGNED_OUT, tapped)
    assert _currents(on_load) == [tap.group(2)] and on_load["posts"] == []
    late = _keys_run(tmp_path / "late", _lane().order_poll(snapshot), SIGNED_OUT, tapped)
    assert _currents(late) != [tap.group(2)]


INBOX_REPOS_PACK = ROOT / "tests" / "fixtures" / "dashboard_inbox_repos"


def test_verify_factory_inbox_repos_journey_covers_chips_filtering_and_empty_poll(tmp_path: Path) -> None:
    doc = (FEATURES_DIR / "dashboard-inbox-repos.md").read_text(encoding="utf-8")
    assert "QA_LANE_PACK" not in doc
    driving = _section(doc, "Driving it with verify-factory")
    assert _bash_blocks(driving) == []
    for token in (
        "/inbox-repos/inbox.html",
        "/inbox-repos-empty/inbox.html",
        "`acme/app`",
        "`Other/APP`",
        "`coo`",
        "`maxharris1/driver-only`",
        "Nothing matches these chips.",
        "Pick a row to see exactly what is asked.",
    ):
        assert token in doc, token

    snapshot = {**_snapshot(tmp_path / "seed"), **json.loads((INBOX_REPOS_PACK / "status.json").read_text(encoding="utf-8"))}
    assert [(opt.repo, opt.label) for opt in inbox.repo_chips(snapshot)] == [
        ("acme/app", "acme/app"),
        ("Other/APP", "Other/APP"),
        ("maxharris1/coo", "coo"),
    ]
    assert _inbox_order(snapshot) == {
        "A question for you": ["acme/app#1", "other/app#3"],
        "A plan to approve": ["maxharris1/coo#4"],
        "Stopped, needs a call": ["acme/app#2"],
    }
    assert inbox.yours_waiting(snapshot) == 4
    assert {kind.heading: [inbox.row_key(row) for row in rows] for kind, rows in inbox.groups(snapshot, "acme/app")} == {
        "A question for you": ["acme/app#1"],
        "Stopped, needs a call": ["acme/app#2"],
    }
    assert {kind.heading: [inbox.row_key(row) for row in rows] for kind, rows in inbox.groups(snapshot, "Other/APP")} == {
        "A question for you": ["other/app#3"],
    }

    polled = _lane().repos_empty_poll(snapshot)
    assert inbox.groups(polled, "acme/app") == []
    assert [(opt.repo, opt.label) for opt in inbox.repo_chips(polled, "acme/app")] == [
        ("Other/APP", "Other/APP"),
        ("maxharris1/coo", "coo"),
        ("acme/app", "acme/app"),
    ]
    assert "Nothing matches these chips." in inbox.inbox_main(polled, repo="acme/app")
    assert [(opt.repo, opt.label) for opt in inbox.repo_chips(polled)] == [
        ("Other/APP", "APP"),
        ("maxharris1/coo", "coo"),
    ]

    feature_map = load_feature_map("verify-factory", "skills/factory/verify-factory", {
        path.name: path.read_text(encoding="utf-8") for path in sorted(FEATURES_DIR.iterdir()) if path.is_file()})
    for path in ("lib/dashboard_pages/inbox.py", "lib/dashboard_static/js/inbox.js", "lib/dashboard_static/css/inbox.css"):
        assert "dashboard-inbox-repos" in match_pr_surface([path], feature_map=feature_map).source_path_journeys, path


@needs_node
def test_verify_factory_inbox_repos_journey_passes_a_filtered_group_to_a_routed_writer(tmp_path: Path) -> None:
    doc = (FEATURES_DIR / "dashboard-inbox-repos.md").read_text(encoding="utf-8")
    (step,) = [line for line in _section(doc, "Driving it with verify-factory").splitlines()
               if line.startswith("- **Group pass with a stubbed writer.**")]
    snapshot = {**_snapshot(tmp_path / "seed"), **json.loads((INBOX_REPOS_PACK / "status.json").read_text(encoding="utf-8"))}
    note = "qa group note"
    applied = {"id": "qa-pass-1", "target": "owner", "field": "pass", "result": "applied", "error": None}
    refused = {"id": "qa-pass-2", "target": "owner", "field": "pass", "result": "refused", "error": "not-waiting"}

    later = [int(n) for n in re.findall(r"`generated_at_epoch` becomes the lane's value plus `(\d+)`", step)]
    assert len(later) == 2 and 0 < later[0] < later[1], later

    def edited(step: int, results: list[dict]) -> dict:
        fresh = json.loads(json.dumps(snapshot))
        fresh["generated_at_epoch"] += later[step - 1]
        fresh["settings"] = dict(fresh.get("settings") or {}, results=results)
        for row in fresh["tickets"]:
            if (row["repo"], row["ticket_id"]) == ("acme/app", "1"):
                row["owner"] = {"who": "driver", "note": note}
        return fresh

    session = json.loads(re.search(r"`\*\*/api/session` fulfills `200` with `([^`]*)`", step).group(1))
    queued = [{"status": 202, "body": {"id": request_id, "requested_at": "2026-12-06T00:00:00Z"}}
              for request_id in ("qa-pass-1", "qa-pass-2")]
    out = _bulk(tmp_path / "pass", snapshot, {"/api/session": {"status": 200, "body": session}, PASS_URL: queued},
                [["click", {"attr": {"data-repo": "acme/app"}}], ["settle", None], ["snap", ["in-list"]],
                 ["run", ["A question for you", "pass"]], ["settle", None], ["snap", ["in-card"]], ["type", note],
                 ["button", "Send to all 1"], ["settle", None], ["snap", ["in-card"]],
                 ["poll", edited(1, [applied])], ["settle", None], ["snap", ["in-card"]], ["button", "Done"],
                 ["settle", None], ["run", ["Stopped, needs a call", "pass"]], ["settle", None],
                 ["snap", ["in-card"]], ["button", "Send to all 1"], ["settle", None],
                 ["poll", edited(2, [applied, refused])], ["settle", None]])
    listed, opened, sent, landed, second = [shot["snap"] for shot in out["steps"] if "snap" in shot]
    question = listed["in-list"].split('aria-label="A question for you"', 1)[1].split("</section>", 1)[0]
    assert re.findall(r'<button class="in-bulk-btn" type="button" data-run="([a-z]+)">', question) == ["pass"]
    assert "Pass 1 ticket to the driver" in opened["in-card"]
    assert [shown.split(" ")[0] for shown in _ids(opened["in-card"])] == ["app#1"]
    bodies = [post["body"] for post in out["posts"] if post["url"] == PASS_URL]
    assert json.dumps(bodies[0], separators=(", ", ": ")) in step
    assert [(body["repo"], body["ticket_id"]) for body in bodies] == [("acme/app", "1"), ("acme/app", "2")]
    assert _results(sent["in-card"]) == [QUEUED]
    assert _results(landed["in-card"]) == ["applied"]
    assert [shown.split(" ")[0] for shown in _ids(second["in-card"])] == ["app#2"]
    assert _results(out["html"]["in-card"]) == ["refused: The ticket no longer waits on you."]
    for said in (QUEUED, "Pass 1 ticket to the driver", "`app#1`", "`app#2`", "reads `applied`",
                 "`refused: The ticket no longer waits on you.`", json.dumps(applied, separators=(", ", ": ")),
                 json.dumps(refused, separators=(", ", ": "))):
        assert said in step, said


@needs_node
def test_verify_factory_inbox_repos_journey_drives_the_optional_note_bar_with_a_routed_writer(tmp_path: Path) -> None:
    doc = (FEATURES_DIR / "dashboard-inbox-repos.md").read_text(encoding="utf-8")
    assert "- `inbox-repos-note-bar` " in _section(doc, "Sub-features")
    (step,) = [line for line in _section(doc, "Driving it with verify-factory").splitlines()
               if line.startswith("- **Optional note bar with a stubbed writer.**")]
    readme = (FEATURES_DIR / "README.md").read_text(encoding="utf-8")
    (repos_row,) = [line for line in readme.splitlines() if "[Dashboard Inbox Repo Chips](./dashboard-inbox-repos.md)" in line]
    assert "optional note bar" in repos_row.lower()

    session = json.loads(re.search(r"`\*\*/api/session` fulfills `200` with `([^`]*)`", step).group(1))
    act_reply = json.loads(re.search(r"`\*\*/api/act` records each request body and fulfills `200` with `([^`]*)`", step).group(1))
    later = [int(n) for n in re.findall(r"`generated_at_epoch` becomes the lane's value plus `(\d+)`", step)]
    assert later == [2, 4], later

    snapshot = {**_snapshot(tmp_path / "seed"), **json.loads((INBOX_REPOS_PACK / "status.json").read_text(encoding="utf-8"))}
    signed_out = _flow(tmp_path / "out", snapshot, SIGNED_OUT, [_pick("1"), ["settle", None]])
    assert 'data-note="bar"' not in signed_out["html"]["in-card"]

    same_wait = json.loads(json.dumps(snapshot))
    same_wait["generated_at_epoch"] += later[0]
    new_wait = json.loads(json.dumps(snapshot))
    new_wait["generated_at_epoch"] += later[1]
    for row in new_wait["tickets"]:
        if (row["repo"], row["ticket_id"]) == ("acme/app", "1"):
            row["wait"] = {**row["wait"], "why": "stuck", "comment_id": None}

    other_pick = ["click", {"attr": {"data-key": "other/app#3"}}]
    api = {"/api/session": {"status": 200, "body": session}, ACT_URL: {"status": 200, "body": act_reply}}
    out = _flow(tmp_path / "in", snapshot, api, [
        _pick("1"), ["settle", None], SNAP,
        *CLOSE_HELD, ["button", "Send now"], ["settle", None], ["acted", None],
        _pick("2"), ["settle", None],
        ["focus", NOTE_BAR], ["type", "Superseded by acme/app#9."],
        *CLOSE_HELD,
        _pick("2"), ["settle", None], ["acted", None],
        ["focus", NOTE_BAR], ["value", None],
        ["button", "Send now"], ["settle", None], ["acted", None],
        other_pick, ["settle", None],
        ["focus", NOTE_BAR], ["type", "Check the schema first."],
        *CLOSE_HELD, ["button", "Undo"], ["settle", None], SNAP,
        ["focus", NOTE_BAR], ["value", None], ["acted", None],
        *CLOSE_HELD,
        other_pick, ["settle", None],
        ["focus", NOTE_BAR], ["value", None], ["type", "Keep this draft."],
        ["button", "Undo"], ["settle", None],
        ["focus", NOTE_BAR], ["value", None], ["acted", None],
        _pick("1"), ["settle", None],
        ["focus", NOTE_BAR], ["type", "Draft for app#1"],
        _pick("2"), ["settle", None],
        ["focus", NOTE_BAR], ["value", None], ["type", "Draft for app#2"],
        _pick("1"), ["settle", None],
        ["focus", NOTE_BAR], ["value", None],
        ["poll", same_wait], ["settle", None],
        ["focused", "data-note"], ["value", None],
        ["poll", new_wait], ["settle", None],
        ["focus", NOTE_BAR], ["value", None],
    ])

    initial_card, after_undo = _card_snaps(out)
    bars = re.findall(r'<input\b[^>]*data-note="bar"[^>]*>', initial_card["in-card"])
    assert len(bars) == 1 and 'type="text"' in bars[0], initial_card["in-card"]
    opts_end = initial_card["in-card"].index("</div>", initial_card["in-card"].index('<div class="in-opts">'))
    assert opts_end < initial_card["in-card"].index(bars[0]) < initial_card["in-card"].index('<div class="in-pass">')
    assert re.findall(r'data-key="([^"]*)" tabindex="0" aria-current="true"', after_undo["in-list"]) == ["other/app#3"]

    assert [s["acted"] for s in out["steps"] if "acted" in s] == [1, 1, 2, 2, 2]
    assert [s["value"] for s in out["steps"] if "value" in s] == [
        "", "Check the schema first.", "", "Keep this draft.", "", "Draft for app#1", "Draft for app#1", "",
    ]
    assert [s["focused"] for s in out["steps"] if "focused" in s] == [["input", "bar"]]

    bodies = [post["body"] for post in out["posts"] if post["url"] == ACT_URL]
    assert bodies == [
        {"repo": "acme/app", "ticket_id": "1", "action": "close", "expect_state": "waiting-max", "expect_why": "question"},
        {"repo": "acme/app", "ticket_id": "2", "action": "close", "expect_state": "waiting-max", "expect_why": "stuck",
         "words": "Superseded by acme/app#9."},
    ]
    for body in bodies:
        assert json.dumps(body, separators=(", ", ": ")) in step


@needs_node
def test_verify_factory_inbox_repos_journey_lets_the_driver_decide_with_the_bar_note(tmp_path: Path) -> None:
    doc = (FEATURES_DIR / "dashboard-inbox-repos.md").read_text(encoding="utf-8")
    assert "- `inbox-repos-pass-note` " in _section(doc, "Sub-features")
    (step,) = [line for line in _section(doc, "Driving it with verify-factory").splitlines()
               if line.startswith("- **Let the driver decide with the note bar.**")]
    readme = (FEATURES_DIR / "README.md").read_text(encoding="utf-8")
    (repos_row,) = [line for line in readme.splitlines() if "[Dashboard Inbox Repo Chips](./dashboard-inbox-repos.md)" in line]
    assert "let the driver decide" in repos_row.lower()

    session = json.loads(re.search(r"`\*\*/api/session` fulfills `200` with `([^`]*)`", step).group(1))
    ids = re.findall(r"\bqa-pass-note-\d\b", step)
    assert ids == ["qa-pass-note-1", "qa-pass-note-2", "qa-pass-note-3"], ids
    typed = re.search(r"type `([^`]+)` into `input\[data-note=\"bar\"\]` and click `Let the driver decide`", step).group(1)
    over = int(re.search(r"type (\d+) `x` characters", step).group(1))
    assert over == NOTE_LIMIT + 1
    shortened = re.search(r"Replace the bar's text with `([^`]+)`", step).group(1)

    snapshot = {**_snapshot(tmp_path / "seed"), **json.loads((INBOX_REPOS_PACK / "status.json").read_text(encoding="utf-8"))}
    queued = [{"status": 202, "body": {"id": request_id}} for request_id in ids]
    other_pick = ["click", {"attr": {"data-key": "other/app#3"}}]
    out = _flow(tmp_path / "in", snapshot, {"/api/session": {"status": 200, "body": session}, PASS_URL: queued}, [
        _pick("1"), ["settle", None], SNAP,
        ["button", LET_DRIVER], ["settle", None], SNAP, ["focus", NOTE_BAR], ["value", None],
        _pick("2"), ["settle", None],
        ["focus", NOTE_BAR], ["type", typed], ["button", LET_DRIVER], ["settle", None], SNAP,
        ["focus", NOTE_BAR], ["value", None],
        other_pick, ["settle", None],
        ["focus", NOTE_BAR], ["type", "x" * over], ["button", LET_DRIVER], ["settle", None], SNAP,
        ["focus", NOTE_BAR], ["value", None],
        ["type", shortened], ["button", LET_DRIVER], ["settle", None], SNAP,
        ["focus", NOTE_BAR], ["value", None],
    ])

    opened, blank_sent, typed_sent, refused, shortened_sent = [snap["in-card"] for snap in _card_snaps(out)]
    assert '<div class="in-pass">' in opened and LET_DRIVER in opened
    assert 'data-pass="note"' not in opened and "in-pass-note" not in opened
    queued_line = f'class="in-pass-out ok" role="status">{QUEUED}</p>'
    refusal = (f"Your note is {over} characters; the limit is {NOTE_LIMIT}. "
               "Shorten it, then send again. Nothing was posted.")
    for card in (blank_sent, typed_sent, shortened_sent):
        assert queued_line in card
    assert f'class="in-pass-out bad" role="status">{refusal}</p>' in refused
    assert [s["value"] for s in out["steps"] if "value" in s] == ["", "", "x" * over, ""]

    def body(ticket_id: str, why: str, note: str, repo: str = "acme/app") -> dict:
        return {"target": "owner", "op": "pass", "repo": repo, "ticket_id": ticket_id, "subject": "wait",
                "expect": {"state": "waiting-max", "why": why, "comment_id": None}, "note": note}

    bodies = [post["body"] for post in out["posts"] if post["url"] == PASS_URL]
    assert bodies == [body("1", "question", ""), body("2", "stuck", typed),
                      body("3", "question", shortened, repo="Other/APP")]
    for sent in bodies:
        assert json.dumps(sent, separators=(", ", ": ")) in step
    for said in (QUEUED, refusal, '`input[data-pass="note"]`', "`.in-pass-note`", "`#in-card .in-pass-out.bad`",
                 "1 `/api/settings` POST", "2 `/api/settings` POSTs", "3 `/api/settings` POSTs"):
        assert said in step, said


def test_verify_factory_inbox_repos_journey_presses_unblocks_others_alone_and_with_a_repo_chip(tmp_path: Path) -> None:
    doc = (FEATURES_DIR / "dashboard-inbox-repos.md").read_text(encoding="utf-8")
    (step,) = [line for line in _section(doc, "Driving it with verify-factory").splitlines()
               if line.startswith("- **Unblocks others")]
    pack = json.loads((INBOX_REPOS_PACK / "status.json").read_text(encoding="utf-8"))
    snapshot = {**_snapshot(tmp_path / "seed"), **pack}
    holds = {entry["kind"]: inbox.row_key({"repo": entry["ref"].rpartition("#")[0],
                                           "ticket_id": entry["ref"].rpartition("#")[2]})
             for item in pack["feeder"]["items"] for entry in item["blocked_by"]}
    (flagged,) = [inbox.row_key(flag) for flag in pack["driver_inbox"] if flag["reason"] == "critical-path-blocker"]
    assert holds == {"ticket": "acme/app#1", "file": "other/app#3"}
    assert flagged == "maxharris1/coo#4" and flagged not in holds.values()

    def keyed(repo: str = "", unblocks: bool = False) -> dict[str, list[str]]:
        return {kind.heading: [inbox.row_key(row) for row in rows]
                for kind, rows in inbox.groups(snapshot, repo, unblocks=unblocks)}

    assert keyed(unblocks=True) == {"A question for you": ["acme/app#1", "other/app#3"]}
    assert keyed("acme/app", unblocks=True) == {"A question for you": ["acme/app#1"]}
    assert keyed("maxharris1/coo", unblocks=True) == {}
    assert keyed("maxharris1/coo") == {"A plan to approve": ["maxharris1/coo#4"]}
    assert inbox.yours_waiting(snapshot) == 4

    order = [
        "Press the `Unblocks others` chip",
        "`acme/app#1` (ticket hold)",
        "`other/app#3` (file hold)",
        "`acme/app#2` is gone",
        "flag-only `maxharris1/coo#4` is gone",
        "Press the `acme/app` chip",
        "only `A question for you` count `1` with `acme/app#1`, so `other/app#3` is gone",
        "Press the `coo` chip",
        "`Nothing matches these chips.`",
        "Press `Unblocks others` again",
        "only `A plan to approve` count `1` with `maxharris1/coo#4`",
    ]
    at = [step.find(token) for token in order]
    assert -1 not in at, [token for token, i in zip(order, at) if i == -1]
    assert at == sorted(at)


def _boot_default_lane(tmp_path: Path) -> tuple[subprocess.Popen, list[str]]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("QA_LANE_")}
    env.update(QA_LANE_DIR=str(tmp_path), QA_LANE_PORT="0")
    lane = subprocess.Popen(
        [sys.executable, "deploy/qa-dashboard-lane.py"], cwd=ROOT, env=env,
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
    )
    lines: list[str] = []
    for line in lane.stdout:
        lines.append(line.rstrip("\n"))
        if line.startswith("ready: "):
            return lane, lines
    lane.wait(timeout=5)
    raise AssertionError(f"lane exited {lane.returncode} before ready: {lines}")


class _Browser:
    def __init__(self, port: int):
        self.port, self.cookies = port, {}

    def request(self, method: str, path: str, body: bytes | None = None, timeout: float = 5, csrf: str | None = None):
        import http.client
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=timeout)
        headers = {"Cookie": "; ".join(f"{k}={v}" for k, v in self.cookies.items())}
        if csrf is not None:
            headers["X-Factory-CSRF"] = csrf
        if body is not None:
            headers.update({"Content-Type": "application/json", "Origin": f"http://127.0.0.1:{self.port}"})
        connection.request(method, path, body=body, headers=headers)
        response = connection.getresponse()
        for value in response.headers.get_all("Set-Cookie") or []:
            name, _, rest = value.partition("=")
            self.cookies[name] = rest.split(";", 1)[0]
        return connection, response

    def status(self, path: str) -> int:
        connection, response = self.request("GET", path)
        try:
            response.read()
            return response.status
        finally:
            connection.close()

    def json(self, method: str, path: str, body: bytes | None = None) -> tuple[int, dict]:
        connection, response = self.request(method, path, body)
        try:
            return response.status, json.loads(response.read())
        finally:
            connection.close()

    def sign_in(self) -> str:
        assert self.json("POST", "/api/signin", b"{}")[0] == 200
        deadline = time.monotonic() + 10
        while (state := self.json("POST", "/api/signin/poll", b"{}")[1]["state"]) == "pending":
            assert time.monotonic() < deadline
            time.sleep(0.2)
        return state


def _sse_block(response) -> dict[str, str]:
    lines = []
    while (line := response.readline()) not in (b"\n", b""):
        if not line.startswith(b":"):
            lines.append(line.decode().removesuffix("\n"))
    return dict(line.split(": ", 1) for line in lines) if lines else _sse_block(response)


def test_the_sign_in_lane_keeps_its_running_jobs_running_however_long_the_lane_has_been_up(
    tmp_path: Path, monkeypatch,
) -> None:
    fixture = _lane()
    spec = importlib.util.spec_from_file_location("factory_dashboard_http", ROOT / "deploy" / "factory-dashboard-http.py")
    http = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(http)
    monkeypatch.setattr(fixture, "DRAWER_HEARTBEAT_SECONDS", 0.05)
    drawer = fixture.SessionDrawer(http, tmp_path / "session-drawer", time.time() - 600)
    server = drawer.server
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        browser = _Browser(server.server_address[1])
        running = browser.json("GET", "/status.json")[1]["running"]
        assert {row["job_state"] for row in running} == {"running"}
        for path in ("/", "/index.html"):
            connection, response = browser.request("GET", path)
            assert response.read().decode().count('<span class="chip warn">paused</span>') == 1, path
            connection.close()
        with sqlite3.connect(drawer.run / "orch.db") as connection:
            beat = connection.execute("SELECT MAX(last_activity_at) FROM jobs WHERE state = 'running'").fetchone()[0]
        deadline = time.time() + 5
        while time.time() < deadline:
            with sqlite3.connect(drawer.run / "orch.db") as connection:
                later = connection.execute(
                    "SELECT MIN(last_activity_at) FROM jobs WHERE state = 'running'").fetchone()[0]
            if later > beat:
                break
            time.sleep(0.05)
        assert later > beat
    finally:
        drawer.stop()
        server.shutdown()
        server.server_close()


def test_the_sign_in_lane_lets_its_approver_steer_a_running_job_and_only_a_running_job(tmp_path: Path) -> None:
    fixture = _lane()
    spec = importlib.util.spec_from_file_location("factory_dashboard_http", ROOT / "deploy" / "factory-dashboard-http.py")
    http = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(http)
    drawer = fixture.SessionDrawer(http, tmp_path / "session-drawer", time.time() - 600)
    server = drawer.server
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        browser = _Browser(server.server_address[1])
        assert browser.json("GET", "/api/session")[1].get("steer") is not True
        assert browser.sign_in() == "signed-in"
        session = browser.json("GET", "/api/session")[1]
        assert (session["login"], session["steer"]) == (fixture.AUTH_LOGIN, True)

        def steer(job: str, payload: dict) -> tuple[int, dict]:
            connection, response = browser.request(
                "POST", f"/api/jobs/{job}/steer", json.dumps(payload).encode(), csrf=session["csrf"])
            try:
                return response.status, json.loads(response.read())
            finally:
                connection.close()

        live = drawer.jobs["live"]
        status, body = steer(live, {"op": "nudge", "text": "Run the drawer tests again."})
        assert (status, body["job_id"], body["op"], body["status"]) == (202, live, "nudge", "queued")
        spooled = [json.loads(path.read_text()) for path in (drawer.run / "steer").rglob("*.json")]
        assert [(r["job_id"], r["op"], r["text"]) for r in spooled] == [(live, "nudge", "Run the drawer tests again.")]
        assert steer(live, {"op": "nudge", "text": "  "}) == (400, {"error": "bad-text"})
        assert steer(drawer.jobs[fixture.DRAWER_REPLAY], {"op": "nudge", "text": "hi"})[0] == 404
    finally:
        drawer.stop()
        server.shutdown()
        server.server_close()


def test_default_lane_boot_serves_the_session_drawer_sign_in_lane_on_its_own_origin(tmp_path: Path) -> None:
    fixture = _lane()
    lane, lines = _boot_default_lane(tmp_path)
    try:
        port = int(urlsplit(lines[-1].removeprefix("ready: ")).port)
        assert f"session drawer: http://127.0.0.1:{port}/session-drawer/" in lines
        jobs = dict(re.findall(r"(live|missing|none): (\S+)", next(line for line in lines if line.startswith("live: "))))
        assert set(jobs) == {"live", "missing", "none"}

        default = _Browser(port)
        assert default.status("/api/session") == 404
        assert default.status("/inbox-order/inbox.html") == 200
        default_running = len(default.json("GET", "/status.json")[1]["running"])

        browser = _Browser(port)
        connection, response = browser.request("GET", "/session-drawer/")
        page = response.read().decode()
        connection.close()
        assert response.status == 200
        assert all(job in page for job in jobs.values())
        assert all(f'action="/session-drawer/{verb}"' in page for verb in ("emit", "browser", "burst", "plan", "end"))
        assert browser.json("GET", "/api/session")[1]["signed_in"] is False
        assert browser.json("GET", f"/api/jobs/{jobs['live']}/stream")[0] == 401
        status, snapshot = browser.json("GET", "/status.json")
        streams = {"".join(row["job_parts"]): (row.get("telemetry") or {}).get("has_stream")
                   for row in snapshot["running"]}
        assert {name: streams[job] for name, job in jobs.items()} == {"live": True, "missing": True, "none": False}
        paused = {"".join(row["job_parts"]) for row in snapshot["running"]
                  if ((row.get("telemetry") or {}).get("attention") or {}).get("paused")}
        assert paused == {jobs[fixture.DRAWER_PAUSED]}
        for path in ("/", "/index.html"):
            connection, response = browser.request("GET", path)
            assert response.status == 200
            assert response.read().decode().count('<span class="chip warn">paused</span>') == 1, path
            connection.close()
        replay = re.search(r"\breplay: (\S+)", next(line for line in lines if line.startswith("live: "))).group(1)
        assert replay in page and replay not in streams
        visit_jobs = {
            "".join(job["job_parts"]): job
            for visit in browser.json("GET", "/tickets.json")[1]["tickets"]["maxharris1/factory#4"]["visits"]
            for job in visit["jobs"] if job.get("job_parts")
        }
        assert {k: visit_jobs[replay][k] for k in ("finished", "has_stream")} == {"finished": True, "has_stream": True}
        assert [job["action"] for job in visit_jobs.values() if job["finished"] and job["has_stream"]] == ["build"]
        assert len(default.json("GET", "/status.json")[1]["running"]) == default_running
        assert default.status("/api/session") == 404

        assert browser.sign_in() == "signed-in"
        assert browser.json("GET", f"/api/jobs/{jobs['missing']}/stream")[0] == 404
        assert browser.json("GET", f"/api/jobs/{jobs['none']}/stream")[0] == 404
        connection, response = browser.request("GET", f"/api/jobs/{jobs['live']}/stream")
        try:
            assert response.status == 200
            seeded = [json.loads(_sse_block(response)["data"]) for _ in range(13)]
            assert [(r["seq"], r["kind"]) for r in seeded] == [
                (1, "assistant"), (2, "plan"), (3, "tool_start"), (4, "browser"), (5, "tool_end"), (6, "subagent"),
                (7, "tool_start"), (8, "tool_end"), (9, "steer"), (10, "error"),
                (11, "browser"), (12, "browser"), (13, "browser")]
            assert {k: seeded[8][k] for k in ("op", "status", "pinned_to_pr")} == {
                "op": "nudge", "status": "applied", "pinned_to_pr": True}
            for frame_id in ("000001", "000002", "000003", "000004"):
                assert browser.status(f"/api/jobs/{jobs['live']}/browser/frames/{frame_id}.jpg") == 200
            assert "emitted seq 14" in _submit(browser, "/session-drawer/emit")
            assert json.loads(_sse_block(response)["data"]) | {"ts": 0} == {
                "seq": 14, "ts": 0, "kind": "assistant", "text": "frame 14"}
            assert "emitted seq 15" in _submit(browser, "/session-drawer/plan")
            plan = json.loads(_sse_block(response)["data"])
            assert (plan["seq"], plan["kind"], {step["status"] for step in plan["plan"]}) == (15, "plan", {"done"})
            assert "emitted seq 16 (frame 000005)" in _submit(browser, "/session-drawer/browser")
            shot = json.loads(_sse_block(response)["data"])
            assert (shot["seq"], shot["kind"], shot["frame_id"], shot["action"], shot["key_moment"]) == (
                16, "browser", "000005", "navigate", False)
            assert browser.status(f"/api/jobs/{jobs['live']}/browser/frames/000005.jpg") == 200
            assert "emitted seq 17-56" in _submit(browser, "/session-drawer/burst")
            burst = [json.loads(_sse_block(response)["data"]) for _ in range(40)]
            assert [(r["seq"], r["kind"], r["text"]) for r in burst] == [
                (seq, "assistant", f"frame {seq}") for seq in range(17, 57)]
            assert "ended" in _submit(browser, "/session-drawer/end")
            assert _sse_block(response) == {"event": "end", "data": "{}"}
        finally:
            connection.close()

        connection, response = browser.request("GET", f"/api/jobs/{replay}/stream")
        try:
            assert response.status == 200
            replayed = [json.loads(_sse_block(response)["data"]) for _ in range(6)]
            assert [(r["seq"], r["kind"]) for r in replayed] == [
                (1, "assistant"), (2, "assistant"), (3, "assistant"), (4, "steer"), (5, "browser"), (6, "browser")]
            assert {k: replayed[3][k] for k in fixture.DRAWER_REPLAY_STEER} == fixture.DRAWER_REPLAY_STEER
            for frame_id in ("000001", "000002"):
                assert browser.status(f"/api/jobs/{replay}/browser/frames/{frame_id}.jpg") == 200
            assert _sse_block(response) == {"event": "end", "data": "{}"}
        finally:
            connection.close()

        connection, response = browser.request("GET", "/session-drawer/leave")
        connection.close()
        assert response.status == 303
        assert browser.status("/api/session") == 404
    finally:
        lane.terminate()
        lane.wait(timeout=10)


def test_session_drawer_lane_seeds_32_hex_qa_lanes_with_evidence_streams_and_browser_frames(tmp_path: Path) -> None:
    fixture = _lane()
    lane, lines = _boot_default_lane(tmp_path)
    try:
        port = int(urlsplit(lines[-1].removeprefix("ready: ")).port)
        default = _Browser(port)
        assert [row["lane"] for row in default.json("GET", "/status.json")[1]["qa"]["lanes"]] == [None]

        browser = _Browser(port)
        connection, response = browser.request("GET", "/session-drawer/")
        connection.close()
        assert response.status == 200

        status, snapshot = browser.json("GET", "/status.json")
        assert status == 200
        qa_lanes = {
            "".join(row["lane"]): row
            for row in snapshot["qa"]["lanes"]
            if isinstance(row.get("lane"), list) and len(row["lane"]) == 2
        }
        live_lane = fixture.DRAWER_QA_LANES["live"]
        done_lane = fixture.DRAWER_QA_LANES["done"]
        cloud_lane = fixture.DRAWER_QA_LANES["cloud"]
        note_lane = fixture.DRAWER_QA_LANES["note"]
        held_head, held_base = fixture.HELD_LANES["head"], fixture.HELD_LANES["base-check"]
        assert {lane: (row["lane_no"], row["runner"], row["state"], row["has_stream"], row["agent_url"])
                for lane, row in qa_lanes.items()} == {
            live_lane: (2, "local-docker", "running", True, None),
            done_lane: (1, "cursor-cloud", "reported", True, "https://cursor.com/agents?id=bc-qa-drawer-done"),
            cloud_lane: (3, "claude-cloud", "running", False, "https://claude.ai/code/session_qa-drawer-cloud"),
            note_lane: (4, "claude-cloud", "running", True, "https://claude.ai/code/session_qa-drawer-note"),
            fixture.DRAWER_QA_CHECKPOINT_LANE: (
                1, "claude-cloud", "running", True, "https://claude.ai/code/session_qa-drawer-checkpoints"),
            held_head: (1, "local-docker", "reported", True, None),
            held_base: (2, "cursor-cloud", "reported", False, fixture.HELD_AGENT_URL),
        }

        connection, response = browser.request("GET", "/")
        lanes_html = response.read().decode()
        connection.close()
        assert response.status == 200
        for lane_id in (live_lane, done_lane, cloud_lane):
            assert f'data-drawer-job="{lane_id}"' in lanes_html
        assert 'href="ticket.html#t=maxharris1%2Ffactory%234"' in lanes_html

        connection, response = browser.request("GET", "/job.html")
        response.read()
        connection.close()
        assert (response.status, response.getheader("Location")) == (301, "tickets.html")

        connection, response = browser.request("GET", "/tickets.html")
        tickets_html = response.read().decode()
        connection.close()
        assert response.status == 200
        for lane_id in (live_lane, done_lane, cloud_lane):
            assert f'data-drawer-job="{lane_id}"' in tickets_html
        assert browser.status(f"/qa/runs/{fixture.DRAWER_QA_RUN}") == 200

        assert browser.sign_in() == "signed-in"
        status, cloud = browser.json("GET", f"/api/qa/runs/{fixture.DRAWER_QA_CLOUD_RUN}")
        assert status == 200
        assert [(lane["feed"], lane["scenarios"]) for lane in cloud["lanes"]] == [
            ("checkpoints", ["qa-1", "qa-2", "qa-3", "qa-4"])]
        connection, response = browser.request("GET", f"/api/jobs/{live_lane}/stream")
        try:
            assert response.status == 200
            frames = [json.loads(_sse_block(response)["data"]) for _ in range(3)]
            assert [(r["seq"], r["kind"]) for r in frames] == [(1, "assistant"), (2, "browser"), (3, "browser")]
            for frame_id in ("000001", "000002"):
                assert browser.status(f"/api/jobs/{live_lane}/browser/frames/{frame_id}.jpg") == 200
        finally:
            connection.close()

        connection, response = browser.request("GET", f"/api/jobs/{done_lane}/stream")
        try:
            assert response.status == 200
            replayed = [json.loads(_sse_block(response)["data"]) for _ in range(2)]
            assert [(r["seq"], r["kind"]) for r in replayed] == [(1, "assistant"), (2, "browser")]
            assert browser.status(f"/api/jobs/{done_lane}/browser/frames/000001.jpg") == 200
            assert _sse_block(response) == {"event": "end", "data": "{}"}
        finally:
            connection.close()
        assert browser.json("GET", f"/api/jobs/{cloud_lane}/stream")[0] == 404
        status, noted = browser.json("GET", f"/api/qa/runs/{fixture.DRAWER_QA_NOTE_RUN}")
        assert status == 200 and [lane["feed"] for lane in noted["lanes"]] == ["checkpoints"]
        connection, response = browser.request("GET", f"/api/jobs/{note_lane}/stream")
        try:
            assert response.status == 200
            records = [json.loads(_sse_block(response)["data"]) for _ in range(2)]
            assert [(r["kind"], r.get("result"), r.get("scenario")) for r in records] == [
                ("scenario", "inconclusive", None), ("assistant", None, "s-1")]
        finally:
            connection.close()
    finally:
        lane.terminate()
        lane.wait(timeout=10)


def _submit(browser: _Browser, action: str) -> str:
    connection, response = browser.request("POST", action, b"")
    try:
        assert response.status == 200
        return response.read().decode()
    finally:
        connection.close()


def test_session_drawer_journey_runs_on_the_configured_boot_with_ui_input_only() -> None:
    config, _findings = load_factory_md(ROOT / "factory.md")
    assert config is not None and config.qa is not None
    lane = _lane()
    doc = (FEATURES_DIR / "dashboard-session-drawer.md").read_text(encoding="utf-8")
    drive = _section(doc, "Driving it with verify-factory")
    for env in re.findall(r"\b(QA_LANE_[A-Z_]+)=", doc):
        assert env in config.qa.lane.boot, env
    for forbidden in ("python3 deploy/qa-dashboard-lane.py", "dispatchEvent", "QA_LANE_AUTH"):
        assert forbidden not in doc, forbidden
    for token in (
        lane.DRAWER_PREFIX, "Emit frame", "Emit browser frame", "Advance plan", "End stream", "emitted seq 14",
        "emitted seq 15", "emitted seq 16 (frame 000005)", "`ended`",
        "Sign in with GitHub", ".sd-say", ".sd-tool", "sd-tool-error", ".sd-error", ".sd-status", ".sd-dur",
        ".sd-preview", "`2.5s`", "`3 passed in 0.41s`", "`exit 1: deploy refused`", "`Rate limited, retrying`",
        "`Plan · 1 of 3 done`", "`Plan · 3 of 3 done`", "`Sub-agents · 2 spawned · 1 running`", lane.DRAWER_IGNORED,
        lane.AUTH_USER_CODE, "`LIVE`", "`REPLAY`", "No live transcript recorded for this run", "window.__sources",
        "readyState", "Press Escape", ".sd-backdrop", "`Close` button", "GET /api/jobs/<missing>/stream -> 404",
        "live: <job> missing: <job> none: <job> replay: <job>", "Emit burst", "emitted seq 17-56", "Jump to live",
        ".sd-jump", ".sd-body", "mouse wheel", ".sd-steer-event", "`delivered`", "`pinned to PR`", "`nudge`",
        "`pause`", "`queued`", "`PAUSED`", "`paused` chip", ".sd-badge-paused", "`Replay`",
        "button.replay[data-drawer-job=\"<replay>\"]",
        "/ticket.html#t=maxharris1%2Ffactory%234", "/story.html?ticket=maxharris1%2Ffactory%234",
        "steer: true", ".sd-steer", ".sd-steer-input", ".sd-steer-send", ".sd-steer-out", "Send nudge",
        "`error: write a message first`", "`error: reserved-body`", "POST /api/jobs/<live>/steer",
        '`{"op": "nudge", "text": "Run the drawer tests again."}`', "answers 202", "wait 3 s (two polls)",
        "ends above the top of `.sd-steer`", "Shift+Tab", "`.sd-steer` is hidden",
        ".sd-steer-toggle", "`Pause`", "`Resume`", '`aria-pressed="false"`', '`aria-pressed="true"`',
        '`{"op": "pause"}`', '`{"op": "resume"}`', '`{"op": "stop"}`', "POST /api/jobs/<none>/steer",
        "`pause queued`", "`resume queued`", "`stop queued`", "`error: job-not-running`", "times=1",
        ".sd-steer-stop", ".sd-steer-confirm", ".sd-steer-cancel", "`Confirm stop`", "`Cancel`",
        "focus is on `Cancel`", "Press Escape again", "the stream ending dropped the confirmation",
        "POST /api/jobs/<live>/steer -> 409",
        "press Shift+Tab from `Close` and confirm focus lands on `.sd-steer-stop`",
    ):
        assert token in drive, token
    sub = _section(doc, "Sub-features")
    assert all(f"- `session-drawer-{name}` " in sub for name in ("autoscroll", "paused", "steer", "pause-stop"))
    assert lane.DRAWER_JOBS == ("live", "missing", "none") and lane.DRAWER_PAUSED == "none"


def _journey_step(drive: str, name: str) -> str:
    return next(line for line in drive.splitlines() if line.startswith(f"- **{name}.**"))


def test_session_drawer_tab_order_steps_match_where_the_pin_is_enabled_and_the_browser_panel_shows() -> None:
    drive = _section((FEATURES_DIR / "dashboard-session-drawer.md").read_text(encoding="utf-8"),
                     "Driving it with verify-factory")
    browser_no_pin = ("confirm focus visits `.sd-browser-mode`, `.sd-browser-prev`, `.sd-browser-scrub`, "
                      "`.sd-steer-input`, `.sd-steer-send`, `.sd-steer-toggle` and `.sd-steer-stop` in that order")
    pin_no_browser = ("confirm focus visits `.sd-steer-input`, `.sd-steer-send`, `.sd-steer-pin input`, "
                      "`.sd-steer-toggle` and `.sd-steer-stop` in that order")
    steer, pin = _journey_step(drive, "Steer"), _journey_step(drive, "Pin to PR")
    assert any(record["kind"] == "browser" for _, record in _lane().DRAWER_TRANSCRIPT)
    assert browser_no_pin in steer and pin_no_browser not in steer
    assert "disabled `.sd-browser-next` and `.sd-steer-pin input` are skipped" in steer
    assert ("Click the `.sd-browser` summary to collapse the panel, focus `Close` and press Tab: confirm focus lands on "
            "`.sd-steer-input`, because the collapsed panel's `.sd-browser-mode`, `.sd-browser-prev` and "
            "`.sd-browser-scrub` are skipped") in steer
    assert pin_no_browser in pin and browser_no_pin not in pin and "`.sd-browser` is hidden" in pin


def test_session_drawer_journey_drives_an_expired_frame_live() -> None:
    doc = (FEATURES_DIR / "dashboard-session-drawer.md").read_text(encoding="utf-8")
    drive = _section(doc, "Driving it with verify-factory")
    route = '`page.route("**/api/jobs/<live>/browser/frames/000005.jpg", lambda route: route.fulfill(status=404), times=1)`'
    expired = _journey_step(drive, "Expired frame")
    for token in (route, "`GET /api/jobs/<live>/browser/frames/000005.jpg` answers 404", "`img.sd-browser-img` is hidden",
                  "`.sd-browser-expired` is visible and reads `Frame expired`", "`emitted seq 59`", "`frame 59`",
                  "no pageerror", "frame-expired.png"):
        assert token in expired, token
    proof = _journey_step(drive, "Proof")
    assert "routed `GET /api/jobs/<live>/browser/frames/000005.jpg -> 404`" in proof and "frame-expired.png" in proof
    assert "49 frames" in _journey_step(drive, "End turns LIVE into REPLAY")
    assert "404 cases are covered by the Node harness" not in _section(doc, "Sub-features")


def test_session_drawer_journey_drives_browser_timeline_ticks_jumps_and_scrubbing() -> None:
    lane = _lane()
    browsers = [record for _, record in lane.DRAWER_TRANSCRIPT if record["kind"] == "browser"]
    assert len(browsers) >= 4
    key_actions = {record["action"] for record in browsers if record.get("key_moment") is True}
    assert {"navigate", "click", "error"} <= key_actions
    assert any(record.get("key_moment") is False for record in browsers)
    replay_browsers = [record for record in getattr(lane, "DRAWER_REPLAY_BROWSER", ())]
    assert len(replay_browsers) >= 2 and all(record.get("key_moment") is True for record in replay_browsers)

    doc = (FEATURES_DIR / "dashboard-session-drawer.md").read_text(encoding="utf-8")
    sub = _section(doc, "Sub-features")
    browser_sub = next(line for line in sub.splitlines() if line.startswith("- `session-drawer-browser` "))
    for token in (".sd-browser-timeline", ".sd-browser-scrub", ".sd-browser-tick", ".sd-browser-prev",
                  ".sd-browser-next", "`Scrubbing`", '`aria-pressed="true"`'):
        assert token in browser_sub, token

    drive = _section(doc, "Driving it with verify-factory")
    panel = _journey_step(drive, "Browser panel")
    for token in ("000004.jpg", ".sd-browser-timeline", ".sd-browser-scrub", '`max="3"`', '`value="3"`',
                  ".sd-browser-tick", ".sd-browser-tick-navigation", ".sd-browser-tick-click",
                  ".sd-browser-tick-error", "`.sd-browser-prev`", "`.sd-browser-next`"):
        assert token in panel, token

    timeline = _journey_step(drive, "Browser timeline")
    for token in ("◀ key", "key ▶", ".sd-browser-prev", ".sd-browser-next", ".sd-browser-scrub",
                  ".sd-browser-mode", "`Scrubbing`", '`aria-pressed="true"`', "`LIVE`", '`aria-pressed="false"`',
                  "Emit browser frame", "emitted seq 16 (frame 000005)", "000003.jpg", "000005.jpg",
                  '`max="4"`', "browser-timeline.png"):
        assert token in timeline, token

    replay_step = _journey_step(drive, "Replay on the ticket page, signed in")
    for token in (".sd-browser-scrub", '`max="1"`', ".sd-browser-tick", "◀ key", "000001.jpg", "000002.jpg"):
        assert token in replay_step, token

    end_step = _journey_step(drive, "End turns LIVE into REPLAY")
    assert ".sd-browser-scrub" in end_step and "◀ key" in end_step

    proof = _journey_step(drive, "Proof")
    assert "browser-timeline.png" in proof


def test_session_drawer_journey_drives_pin_to_pr_and_the_steering_reviewer_badge() -> None:
    lane = _lane()
    doc = (FEATURES_DIR / "dashboard-session-drawer.md").read_text(encoding="utf-8")
    drive = _section(doc, "Driving it with verify-factory")
    for token in (
        ".sd-steer-pin", "`Pin to PR`", "`This ticket has no GitHub issue or PR`", "maxharris1/factory#4 · fix",
        '`{"op": "nudge", "text": "Pin this note.", "pin_to_pr": true}`', "`queued · pin failed: github (github 404)`",
        "`queued · pinned`", "`pin_url`", '`target="_blank"`', '"github_status": 401',
        "`queued · pin failed: github (github 401)`", "GET /api/session", ".sd-steer-role", "`Steering reviewer`",
        "`action` to `review`", "pin.png", "steer-reviewer.png",
    ):
        assert token in drive, token
    sub = _section(doc, "Sub-features")
    assert all(f"- `session-drawer-{name}` " in sub for name in ("pin", "reviewer"))
    assert [job[:2] for job in lane.JOBS] == [("1", "build"), ("2", "review"), ("3", "plan")]
    assert lane.TICKETS[0][:2] == ("4", "fixing")


def test_session_drawer_journey_drives_both_run_view_gates_on_the_ticket_page() -> None:
    doc = (FEATURES_DIR / "dashboard-session-drawer.md").read_text(encoding="utf-8")
    drive = _section(doc, "Driving it with verify-factory")
    signed_out, empty = _journey_step(drive, "Run view signed out"), _journey_step(drive, "Run view no stream")
    for step, job in ((signed_out, "<live>"), (empty, "<none>")):
        for token in (f"&job={job}`", "`#tk-view .rv`", "`#run-thread`", "wait 3 s (two polls)",
                      "`window.__sources` gained no entry", "no `/api/jobs/*/stream` request was made"):
            assert token in step, (job, token)
    assert "`Read-only view. Sign in with GitHub to watch the live transcript.`" in signed_out
    assert "`Sign in with GitHub` button" in signed_out and "do not sign in" in signed_out
    assert "`No live transcript recorded for this run`" in empty and "Sign in with GitHub" not in empty
    steps = [line for line in drive.splitlines() if line.startswith("- **")]
    assert steps.index(empty) == steps.index(_journey_step(drive, "No stream")) + 1
    assert steps.index(signed_out) == steps.index(_journey_step(drive, "Replay signed out")) + 1
    sub = _section(doc, "Sub-features")
    for name in ("signin", "empty"):
        (line,) = [line for line in sub.splitlines() if line.startswith(f"- `session-drawer-{name}` ")]
        assert "`#run-thread`" in line, name
    assert {"lib/dashboard_static/js/run_view.js", "lib/dashboard_static/css/run_view.css"} <= set(
        parse_source_paths(doc))


def test_session_drawer_journey_checks_crash_reason_and_retry_on_a_live_poll() -> None:
    doc = (FEATURES_DIR / "dashboard-session-drawer.md").read_text(encoding="utf-8")
    drive = _section(doc, "Driving it with verify-factory")
    step = _journey_step(drive, "Crashed build (ac-3)")
    for token in (
        "maxharris1/factory#6", "run-died", "How this run ended", ".re-card > .rv-fail",
        "The worker process crashed", "box-shadow", "--bad", "/status.json", "actions",
        "remove only `retry`", "#run-composer", "one `Requeue`", "neither `Retry` nor `Requeue`",
    ):
        assert token in step, token


def test_session_drawer_journey_exercises_run_composer_and_its_gates() -> None:
    doc = (FEATURES_DIR / "dashboard-session-drawer.md").read_text(encoding="utf-8")
    drive = _section(doc, "Driving it with verify-factory")
    for name in ("Run view signed out", "Run view final", "End turns LIVE into REPLAY"):
        assert "`#run-composer` is empty" in _journey_step(drive, name), name
    assert "&job=<replay>" in _journey_step(drive, "Run view final")
    assert "%23<n>&job=<live>" in _journey_step(drive, "Run view plan")
    assert not re.search(r"factory#\d+", _journey_step(drive, "Steer"))
    composer = _journey_step(drive, "Run view composer")
    for token in (".rv-input", "`Send`", "Write a message first", "no `POST /api/jobs/<live>/steer`",
                  "`/ok`", "reserved-body", ".rv-response", "still holds `/ok`", ".rv-pin input",
                  "disabled", "This ticket has no GitHub issue or PR", "`draft`", "4 s", "focus"):
        assert token in composer, token
    pin = _journey_step(drive, "Run view pin")
    for token in ("/status.json", ".rv-pin input", '"pin_to_pr": true', '"github_status": 401', "GET /api/session"):
        assert token in pin, token
    outcomes = _journey_step(drive, "Run view outcomes")
    for token in ("empty spool", "**Run view plan**", "Deliver steer", "Reject steer", "li.rv-steer",
                  "`delivered`", "`rejected`"):
        assert token in outcomes, token
    assert "two `POST /api/jobs/<live>/steer -> 400`" in _journey_step(drive, "Proof")
    for asset in ("js/run_steer.js", "css/run_steer.css"):
        assert f"lib/dashboard_static/{asset}" in parse_source_paths(doc)


def test_session_drawer_journey_checks_plan_progress_and_dropped_steps() -> None:
    doc = (FEATURES_DIR / "dashboard-session-drawer.md").read_text(encoding="utf-8")
    drive = _section(doc, "Driving it with verify-factory")
    assert "`No plan published`" in _journey_step(drive, "Run view no stream")
    plan = _journey_step(drive, "Run view plan")
    updates = _journey_step(drive, "Live updates")
    assert drive.index(plan) < drive.index(updates)
    for token in ("#run-rail", "Plan · 1 of 3 done", ".rr-bar", "green", "cyan", "grey", "squares"):
        assert token in plan, token
    after = updates.partition("`Advance plan`")[2]
    assert "#run-rail" in after and "Plan · 3 of 3 done" in after and "green" in after
    for token in ("`#run-head` badge `.sd-badge`", "harness chip `.bot`", "`.rr-elapsed`", "`last event <n> ago`"):
        assert token in plan, token
    scroll = _journey_step(drive, "Auto-scroll")
    assert "`#run-head`'s top has not moved" in scroll
    assert "`ran <duration>` with no `last event`" in _journey_step(drive, "End turns LIVE into REPLAY")
    dropped = _journey_step(drive, "Dropped plan")
    for token in ("fresh boot", "`End stream`", "`REPLAY`", "`plan dropped`", "struck through"):
        assert token in dropped, token
    for text, status in _lane().DRAWER_PLAN:
        assert text in plan
        if status != "done":
            assert text in dropped
    assert RAIL_ASSETS <= set(parse_source_paths(doc))


def test_session_drawer_journey_measures_a_plan_chapter_after_scrolling_to_it() -> None:
    doc = (FEATURES_DIR / "dashboard-session-drawer.md").read_text(encoding="utf-8")
    drive = _section(doc, "Driving it with verify-factory")
    jump = _journey_step(drive, "Plan chapter")
    assert drive.index(_journey_step(drive, "Auto-scroll")) < drive.index(jump)
    current = next(text for text, status in _lane().DRAWER_PLAN if status == "in_progress")
    for token in (current, "button.rr-step", "li.rv-chapter", "#run-thread", "getBoundingClientRect()",
                  "chapter.bottom <= thread.top", "chapter.top >= thread.top", "chapter.bottom <= thread.bottom"):
        assert token in jump, token


def test_session_drawer_journey_expires_a_frame_in_the_signed_in_qa_lane() -> None:
    lane = _lane()
    doc = (FEATURES_DIR / "dashboard-session-drawer.md").read_text(encoding="utf-8")
    drive = _section(doc, "Driving it with verify-factory")
    step = _journey_step(drive, "QA lane expired frame")
    assert drive.index(_journey_step(drive, "Sign in and watch live")) < drive.index(step) < drive.index(
        _journey_step(drive, "Replay signed out"))
    last = [record for _, record in lane.HELD_LANE_TRANSCRIPT if record["kind"] == "browser"][-1]
    assert last["key_moment"]
    frame = f"/api/jobs/{lane.HELD_LANES['head']}/browser/frames/{last['frame_id']}.jpg"
    url = f"/ticket.html#t=maxharris1%2Ffactory%23{lane.HELD_TICKET}&qa={lane.HELD_QA_RUN}&lane=1"
    route = f'page.route("**{frame}", lambda route: route.fulfill(status=404))'
    assert step.index(route) < step.index(url)
    for token in (f"`GET {frame}` answers 404", "`.ql-stage`", '`.ql-shot[aria-current="true"] .ql-preview`',
                  "`frame expired`", "no `img`", "zero pageerrors", "qa-lane-expired.png"):
        assert token in step, token
    proof = _journey_step(drive, "Proof")
    assert f"`GET {frame} -> 404`" in proof and "qa-lane-expired.png" in proof


def test_session_drawer_journey_drives_signed_out_qa_lanes() -> None:
    from tests.test_dashboard_run_view import NO_SESSION, SIGN_IN

    lane = _lane()
    doc = (FEATURES_DIR / "dashboard-session-drawer.md").read_text(encoding="utf-8")
    drive = _section(doc, "Driving it with verify-factory")
    for name, ticket, run, setup, notice, button in (
        ("QA lane signed out", lane.HELD_TICKET, lane.HELD_QA_RUN, "open", SIGN_IN, "one"),
        ("QA lane without sign-in", "5", lane.QA_RUN["run_id"], "skip", NO_SESSION, "no"),
    ):
        url = f"/ticket.html#t=maxharris1%2Ffactory%23{ticket}&qa={run}&lane=1"
        step = _journey_step(drive, name)
        for token in (url, f"{setup} `{lane.DRAWER_PREFIX}/`", "#tk-view .rv-notice", notice,
                      f"{button} `Sign in with GitHub` button", "two polls", "`window.__sources` is empty",
                      "no `/api/jobs/*/stream`", "no `/api/jobs/*/browser/frames/*`"):
            assert token in step, (url, token)
    feature_map = load_feature_map("verify-factory", "skills/factory/verify-factory", {
        "dashboard-session-drawer.md": doc})
    for asset in ("js/ticket_view.js", "js/qa_lane.js", "css/qa_lane.css"):
        hit = match_pr_surface([f"lib/dashboard_static/{asset}"], feature_map=feature_map)
        assert "dashboard-session-drawer" in hit.source_path_journeys, asset


def test_session_drawer_journey_checks_every_seeded_qa_proof_file_row_on_qa_4() -> None:
    lane = _lane()
    doc = (FEATURES_DIR / "dashboard-session-drawer.md").read_text(encoding="utf-8")
    drive = _section(doc, "Driving it with verify-factory")
    step = _journey_step(drive, "QA proof panel")
    missing, mismatch = lane.HELD_MISSING.split("/")[-1], lane.HELD_MISMATCH
    for token in (
        f"/ticket.html#t=maxharris1%2Ffactory%23{lane.HELD_TICKET}`", "`qa` cell", "`qa-4`", "`#qa-proof`",
        f"`{missing}`", "`recycled`", "not a link",
        "`Pass-test output`", f"`does not match the lane's report: {mismatch['reason']}`",
    ):
        assert token in step, token
    steps = [line for line in drive.splitlines() if line.startswith("- **")]
    assert steps.index(_journey_step(drive, "Sign in and watch live")) < steps.index(step) < steps.index(
        _journey_step(drive, "Replay signed out"))
    sub = _section(doc, "Sub-features")
    (line,) = [line for line in sub.splitlines() if line.startswith("- `session-drawer-qa-proof` ")]
    assert "`recycled`" in line and "`does not match the lane's report`" in line
    assert {"lib/dashboard_static/js/qa_proof.js", "lib/dashboard_static/css/qa_proof.css"} <= set(
        parse_source_paths(doc))


@needs_node
def test_session_drawer_journey_names_the_qa_4_panel_frame_and_file_rows_the_seed_renders(tmp_path: Path) -> None:
    from lib.qa_run_detail import read_qa_run_detail
    from tests.test_dashboard_qa_proof import _proofs

    lane = _lane()
    run, now = tmp_path / "run", time.time()
    lane.seed_held_qa(lane.seed(run, now), run, now)
    with sqlite3.connect(run / "orch.db") as connection:
        detail = read_qa_run_detail(connection, lane.HELD_QA_RUN, evidence_root=lane.evidence_root(run))
    (qa_4,) = [scenario for scenario in detail["scenarios"] if scenario["id"] == "qa-4"]
    (proof,) = _proofs(tmp_path / "panel", {**detail, "scenarios": [qa_4]})
    frames = [url.rsplit("/", 1)[-1] for url in re.findall(r'<a class="qp-frame" href="([^"]+)"', proof)]
    rows = re.findall(r'class="qp-file"[^>]*><span>([^<]*)</span>', proof)
    assert frames == ["after-screenshot.png"] and "after-screenshot.png" not in rows
    doc = (FEATURES_DIR / "dashboard-session-drawer.md").read_text(encoding="utf-8")
    step = _journey_step(_section(doc, "Driving it with verify-factory"), "QA proof panel")
    claim = re.search(r"its file rows `\.qp-file` are exactly (.+?)[.:;](?:\s|$)", step)
    assert claim, step
    assert re.findall(r"`([^`]+)`", claim.group(1)) == rows
    assert f"`{frames[0]}` as the frame `.qp-frame`" in step and "no `.qp-file` row" in step
    (line,) = [line for line in _section(doc, "Sub-features").splitlines()
               if line.startswith("- `session-drawer-qa-proof` ")]
    assert "`.qp-frame`" in line and "each other saved file as a row `.qp-file`" in line
