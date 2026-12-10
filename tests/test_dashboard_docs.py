"""Regression tests for dashboard page-name and address documentation accuracy (#3523)."""

from __future__ import annotations

import ast
import copy
import re
from pathlib import Path

import pytest

from lib import cli, dashboard, health
from lib.dashboard_page import render_pages
from lib.dashboard_pages import accounts, machine, tickets
from tests.test_dashboard import NOW, seeded

ROOT = Path(__file__).resolve().parents[1]

RETIRED_PAGE_RE = re.compile(
    r"\b("
    r"Health\s+(?:tab|page|screen)"
    r"|Settings\s+(?:page|tab|screen)"
    r"|Activity\s+(?:page|tab|screen)"
    r"|Efficiency\s+(?:page|tab|screen)"
    r"|Evals?\s+(?:page|tab|screen)"
    r"|System\s+(?:page|tab|screen)"
    r"|job\s+page"
    r")\b",
    re.IGNORECASE,
)


def _snapshot_with_device(tmp_path: Path) -> dict:
    db, log = seeded(tmp_path)
    machines = tmp_path / "machines.yml"
    machines.write_text(
        "devices:\n"
        "  - name: box\n"
        "    local: true\n"
        "    harnesses: [claude]\n"
        "    slot_max: 2\n"
        "    workdir_root: /tmp/box\n",
        encoding="utf-8",
    )
    return dashboard.collect_snapshot(db, log, now=NOW, machines_path=machines)


def test_device_settings_docs_name_the_screen_that_renders_device_controls(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    """f-1: current-page docs must direct operators to the screen with device settings controls."""
    snapshot = _snapshot_with_device(tmp_path)
    machine_html = machine.main(snapshot)
    accounts_html = accounts.main(snapshot)

    for field in ("enabled", "slot_max", "drain"):
        assert f'data-field="{field}"' in machine_html, field
        assert f'data-field="{field}"' not in accounts_html, field

    assert cli.main(["--help"]) == 0
    help_text = capsys.readouterr().out
    settings_help = help_text.split("settings apply", 1)[1].split("\n\n", 1)[0]
    assert "Machine screen" in settings_help
    assert "Accounts screen" not in settings_help

    settings_doc = ast.get_docstring(ast.parse((ROOT / "lib" / "settings_apply.py").read_text(encoding="utf-8")))
    assert settings_doc is not None
    intro = settings_doc.split("\n\n", 2)[1]
    assert "Machine screen" in intro
    assert "Accounts screen" not in intro


def test_disk_alert_doc_does_not_promise_missing_machine_row(tmp_path: Path) -> None:
    """f-2: disk-alert docs must not claim a row/anchor on Machine that is not rendered."""
    db, log = seeded(tmp_path)
    store = health.HealthStore(db, devices=("box",), clock=lambda: NOW)
    store.record_disk([
        health.DiskReading("box", health.DiskKind.VHDX, 410 * health.GIB, 20 * health.GIB, 95, NOW),
    ])
    snapshot = dashboard.collect_snapshot(db, log, now=NOW)

    disk_items = [item for item in snapshot["attention"]["items"] if item["kind"] == "disk"]
    assert disk_items, "expected a disk attention item for 410 GiB VHDX reading"
    link = disk_items[0]["link"]
    assert link.startswith("health.html#disk-")
    anchor = link.split("#", 1)[1]

    machine_html = render_pages(snapshot)["machine.html"]
    doc = ast.get_docstring(ast.parse((ROOT / "lib" / "dashboard.py").read_text(encoding="utf-8")))
    assert doc is not None
    flat = " ".join(doc.split())
    if f'id="{anchor}"' not in machine_html:
        assert "row on the Machine" not in flat
    assert "Machine screen" in flat


def test_python_docstrings_name_no_retired_dashboard_pages() -> None:
    """f-3: no Python docstring in the repo may still name a retired dashboard page."""
    offenders: list[str] = []
    for root in ("lib", "tests", "scripts", "deploy"):
        for path in sorted((ROOT / root).rglob("*.py")):
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                    doc = ast.get_docstring(node)
                    if not doc:
                        continue
                    matches = RETIRED_PAGE_RE.findall(" ".join(doc.split()))
                    if matches:
                        rel = path.relative_to(ROOT)
                        lineno = getattr(node, "lineno", 1)
                        offenders.append(f"{rel}:{lineno}: {matches}")
    assert offenders == []


def test_max_actions_doc_names_only_actual_consumers_of_ticket_actions(tmp_path: Path) -> None:
    """f-4: max_actions docs must name only real consumers of ticket row `actions`."""
    db, log = seeded(tmp_path)
    base = dashboard.collect_snapshot(db, log, now=NOW)
    assert base["tickets"], "seeded snapshot must include tickets"

    empty = copy.deepcopy(base)
    filled = copy.deepcopy(base)
    for row in empty["tickets"]:
        row["actions"] = []
    for row in filled["tickets"]:
        row["actions"] = ["answer", "go", "hand-off"]

    assert tickets.render_main(empty) == tickets.render_main(filled)
    tickets_js = (ROOT / "lib" / "dashboard_static" / "js" / "tickets.js").read_text(encoding="utf-8")
    assert ".actions" not in tickets_js
    inbox_js = (ROOT / "lib" / "dashboard_static" / "js" / "inbox.js").read_text(encoding="utf-8")
    assert ".actions" in inbox_js

    doc = ast.get_docstring(ast.parse((ROOT / "lib" / "max_actions.py").read_text(encoding="utf-8")))
    assert doc is not None
    sentence = next(
        part for part in re.split(r"\.(?:\s+|$)", " ".join(doc.split()))
        if "`actions`" in part
    )
    assert "Inbox" in sentence
    assert "deploy/factory-dashboard-http.py" in sentence
    assert "Tickets" not in sentence
