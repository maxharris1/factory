from __future__ import annotations

import functools
from collections.abc import Iterator
from pathlib import Path

import pytest

from scripts import select_tests as selector
from scripts.select_tests import ALWAYS_INCLUDE, select_tests

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(scope="module", autouse=True)
def _parse_each_file_once() -> Iterator[None]:
    """Every call here reads the same checkout, and parsing all of its imports takes about 20 seconds."""
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(selector, "_parse_imports", functools.cache(selector._parse_imports))
        yield


def test_isolated_lib_module_selects_small_targeted_set() -> None:
    selected = select_tests(["lib/account_migrate.py"], root=ROOT)
    assert selected is not None
    assert "tests/test_account_migrate.py" in selected
    assert len(selected) < 40
    for core in ALWAYS_INCLUDE:
        assert core in selected


def test_dashboard_static_change_includes_dashboard_and_golden_tests() -> None:
    selected = select_tests(["lib/dashboard_static/css/accounts.css"], root=ROOT)
    assert selected is not None
    assert "tests/golden/test_shell_golden.py" in selected
    assert "tests/test_dashboard_mc_accounts.py" in selected


def test_harness_infra_change_promotes_to_full_suite() -> None:
    assert select_tests(["tests/conftest.py"], root=ROOT) is None
    assert select_tests(["pytest.ini"], root=ROOT) is None
    assert select_tests(["requirements-dev.txt"], root=ROOT) is None
    assert select_tests([".github/workflows/ci.yml"], root=ROOT) is None
    assert select_tests(["scripts/shard_files.py"], root=ROOT) is None


def test_docs_only_change_runs_only_core_fast_set() -> None:
    selected = select_tests(["docs/notes.md"], root=ROOT)
    assert selected == sorted(ALWAYS_INCLUDE)


def test_high_fan_in_core_module_promotes_above_threshold() -> None:
    assert select_tests(["lib/queue.py"], root=ROOT, max_files=180) is None


def test_transitive_import_pulls_in_indirect_test(tmp_path: Path) -> None:
    (tmp_path / "lib").mkdir()
    (tmp_path / "tests").mkdir()
    (tmp_path / "lib" / "leaf.py").write_text("X = 1\n", encoding="utf-8")
    (tmp_path / "lib" / "mid.py").write_text("from lib.leaf import X\n", encoding="utf-8")
    (tmp_path / "tests" / "test_mid.py").write_text("import lib.mid\ndef test_ok(): pass\n", encoding="utf-8")
    (tmp_path / "tests" / "test_unrelated.py").write_text("def test_ok(): pass\n", encoding="utf-8")

    selected = select_tests(["lib/leaf.py"], root=tmp_path)
    assert selected == ["tests/test_mid.py"]


def test_unknown_root_file_falls_back_to_all() -> None:
    assert select_tests(["mystery_config.bin"], root=ROOT) is None


def test_skills_change_selects_verify_factory_skill_tests() -> None:
    selected = select_tests(["skills/factory/verify-factory/features/dashboard-backlog-gates.md"], root=ROOT)
    assert selected is not None
    assert "tests/test_verify_factory_skill.py" in selected
    assert "tests/test_journeys.py" in selected
    assert "tests/test_gemini_driver.py" in selected
    assert "tests/test_block_on.py" in selected


def test_command_module_change_selects_test_wait_exec_guard() -> None:
    selected = select_tests(["lib/commands/poll.py"], root=ROOT)
    assert selected is not None
    assert "tests/test_wait.py" in selected


def test_dashboard_lane_change_selects_both_loaders_and_their_callers() -> None:
    selected = select_tests(["deploy/qa-dashboard-lane.py"], root=ROOT)
    assert selected is not None
    assert {
        "tests/test_qa_dashboard_lane.py",
        "tests/test_verify_factory_skill.py",
        "tests/test_dashboard_mc_browser.py",
        "tests/test_dashboard_http.py",
        "tests/test_dashboard_run_rail.py",
        "tests/test_dashboard_ticket_band.py",
    } <= set(selected)


def test_deploy_and_model_static_readers_are_selected() -> None:
    deploy_sel = select_tests(["deploy/factory-dashboard-http.py"], root=ROOT)
    assert deploy_sel is not None
    assert "tests/test_dashboard_static.py" in deploy_sel
    assert "tests/test_694_trail.py" in deploy_sel
    model_sel = select_tests(["model/chart.mmd"], root=ROOT)
    assert model_sel is not None
    assert "tests/test_dashboard_job_flow.py" in model_sel


def test_submodule_change_traverses_enclosing_package_barrel() -> None:
    selected = select_tests(["lib/brief/review.py"], root=ROOT)
    assert selected is not None
    assert "tests/test_followups.py" in selected


def test_dispatch_submodule_selects_split_and_composition_invariants() -> None:
    selected = select_tests(["lib/dispatch/poll.py"], root=ROOT)
    assert selected is not None
    assert "tests/test_dispatch_split.py" in selected
    assert "tests/test_dispatcher_composition.py" in selected


@pytest.mark.parametrize("changed", ["lib/dispatch/verdict/t4.py", "lib/hold.py", "lib/hook_t8.py", "lib/rule_engine.py", "lib/commands/job.py"])
def test_gate_change_selects_the_dispatcher_and_merge_queue_suites(changed: str) -> None:
    selected = select_tests([changed], root=ROOT)
    assert selected is not None
    assert "tests/test_dispatcher.py" in selected
    assert "tests/test_merge_queue.py" in selected
    assert "tests/test_hold_merge_queue.py" in selected
    assert "tests/test_ship_hold.py" in selected


@pytest.mark.parametrize("changed", ["factory.md", "orch.yml"])
def test_a_hold_config_change_selects_the_hold_suites(changed: str) -> None:
    selected = select_tests([changed], root=ROOT)
    assert selected is not None
    assert "tests/test_hold_blocks_handoff.py" in selected
    assert "tests/test_factory_hold.py" in selected


def test_two_hop_non_hub_chain_selects_downstream_caller_tests() -> None:
    selected = select_tests(["lib/evidence/scenarios.py"], root=ROOT)
    assert selected is not None
    assert "tests/test_qa_cloud.py" in selected
