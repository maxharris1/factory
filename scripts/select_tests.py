#!/usr/bin/env python3
"""Diff-aware pytest file selector for fast PR CI gating.

Maps changed files between `--base` and `--head` (or explicit `--changed` paths)
to the impacted test files via:
1. Full-suite fallback on shared test harness / dependency / workflow infra edits.
2. Direct test file edits and helper-file reverse imports.
3. Static AST transitive reverse-import graph across `lib/`, `scripts/`, `tests/`.
4. Explicit path rules for static assets, deploy scripts, skills, bots, and models.
5. High fan-in promotion to `ALL` once selected test files exceed `--max-files`.

Prints `ALL` on stdout when the full suite should run, or one repo-relative test
file path per line otherwise.
"""

from __future__ import annotations

import argparse
import ast
import subprocess
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

ALWAYS_INCLUDE: tuple[str, ...] = (
    "tests/test_factory_md.py",
    "tests/test_orch_yml.py",
    "tests/test_machines_yml.py",
    "tests/test_router_skills.py",
    "tests/test_brief_snapshot.py",
    "tests/test_brief_wording.py",
    "tests/test_spec_approved_ready.py",
    "tests/test_fast_tests.py",
    "tests/test_repo_invariants.py",
    "tests/test_ci_workflow.py",
    "tests/golden/test_shell_golden.py",
)

FULL_SUITE_PATHS: frozenset[str] = frozenset({
    "pytest.ini",
    "requirements.txt",
    "requirements-dev.txt",
    ".github/workflows/ci.yml",
    "scripts/select_tests.py",
    "scripts/shard_files.py",
    "tests/conftest.py",
    "tests/child_reaper.py",
    "tests/procs.py",
    "tests/shm_temp.py",
    "tests/signal_guard.py",
    "tests/shard.py",
    "tests/quarantine.py",
    "tests/quarantine.txt",
    "tests/fake_gh.py",
    "tests/fake_runner.py",
    "tests/fake_ssh.py",
    "tests/subreaper.py",
})

# Package dir -> facade module that re-exports it. The facade is a test hub
# (> HUB_TEST_THRESHOLD importers), so the graph walk would skip it; an edit
# under the package seeds the facade so its tests still run.
FACADE_PACKAGES: dict[str, str] = {
    "lib/poll/": "lib.poll_source",
}


def _module_name(rel: str) -> str | None:
    if not rel.endswith(".py"):
        return None
    mod = rel[:-3].replace("/", ".")
    if mod.endswith(".__init__"):
        return mod[:-9]
    return mod


def _parse_imports(path: Path) -> set[str]:
    try:
        tree = ast.parse(path.read_text(encoding="utf-8", errors="ignore"), filename=str(path))
    except SyntaxError:
        return set()
    mods: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                mods.add(alias.name)
        elif isinstance(node, ast.ImportFrom) and node.module:
            mods.add(node.module)
            for alias in node.names:
                if alias.name != "*":
                    mods.add(f"{node.module}.{alias.name}")
    return mods


def _build_reverse_graph(root: Path) -> tuple[dict[str, set[str]], dict[str, set[str]], list[str]]:
    """Return (rev_mod_imports, mod_to_tests, all_test_files)."""
    all_tests: list[str] = []
    mod_to_tests: dict[str, set[str]] = defaultdict(set)
    rev_mod: dict[str, set[str]] = defaultdict(set)
    known_mods: set[str] = set()

    py_files: list[tuple[str, Path]] = []
    for folder in ("lib", "scripts", "tests"):
        base = root / folder
        if not base.is_dir():
            continue
        for p in sorted(base.rglob("*.py")):
            rel = p.relative_to(root).as_posix()
            mod = _module_name(rel)
            if mod:
                known_mods.add(mod)
            py_files.append((rel, p))

    for rel, path in py_files:
        is_test = rel.startswith("tests/") and path.name.startswith("test_")
        if is_test:
            all_tests.append(rel)
        src_mod = _module_name(rel)
        imports = _parse_imports(path)
        resolved: set[str] = set()
        for imp in imports:
            cur = imp
            while cur:
                if cur in known_mods:
                    resolved.add(cur)
                    break
                cur, _, _ = cur.rpartition(".")
        for target in resolved:
            if is_test:
                mod_to_tests[target].add(rel)
            elif src_mod:
                rev_mod[target].add(src_mod)

    return rev_mod, mod_to_tests, sorted(all_tests)


# What decides a merge or an approval. The main suites for these files are past
# the hub cut below, so a change to one always selects GATE_TESTS.
GATE_PATHS = (
    "lib/approve_rule.py",
    "lib/approver_commands.py",
    "lib/commands/job.py",
    "lib/config_overlay.py",
    "lib/dispatch/",
    "lib/factory_md.py",
    "lib/github_actions.py",
    "lib/handoff.py",
    "lib/handoff_check.py",
    "lib/hold.py",
    "lib/hook_t8.py",
    "lib/orch_yml.py",
    "lib/poll/",
    "lib/rule_engine.py",
    "lib/secret_scan.py",
    "lib/update_check.py",
)
GATE_TESTS = (
    "test_dispatcher.py",
    "test_*merge_queue*.py",
    "test_*hold*.py",
    "test_*approv*.py",
    "test_verdict_recovery.py",
    "test_qa_evidence_check.py",
    "test_empty_gate_answers.py",
)

HUB_TEST_THRESHOLD = 50
SECOND_HOP_TEST_THRESHOLD = 15


def _affected_tests_for_seeds(
    seeds: set[str],
    rev_mod: dict[str, set[str]],
    mod_to_tests: dict[str, set[str]],
) -> tuple[set[str], set[str]]:
    """Expand changed modules safely without cascading through mega-hub facades.

    - Always include every test that directly imports any changed seed module.
    - Walk 1 hop to parent lib/script modules that import a seed, and include
      their direct tests (skipping `tests.*` infrastructure modules like
      `tests.conftest` and skipping mega-hub facades imported by >50 test files
      unless the hub itself was changed or is an enclosing package barrel).
    - Walk a 2nd hop only through narrow non-hub parents (<=15 direct tests)
      so two-hop leaf -> helper -> caller chains (e.g. lib.evidence.scenarios ->
      lib.dispatch.qa -> lib.qa_cloud) are caught without cascading through hubs.
    """
    tests: set[str] = set()
    affected_mods = set(seeds)
    narrow_hop1: set[str] = set()
    for mod in seeds:
        tests.update(mod_to_tests.get(mod, ()))
        for parent in rev_mod.get(mod, ()):
            if parent.startswith("tests."):
                continue
            parent_tests = mod_to_tests.get(parent, ())
            is_enclosing_pkg = mod.startswith(parent + ".")
            if is_enclosing_pkg or len(parent_tests) <= HUB_TEST_THRESHOLD:
                affected_mods.add(parent)
                tests.update(parent_tests)
            if len(parent_tests) <= SECOND_HOP_TEST_THRESHOLD:
                narrow_hop1.add(parent)
    for mid in narrow_hop1:
        for parent in rev_mod.get(mid, ()):
            if parent.startswith("tests.") or parent in affected_mods:
                continue
            parent_tests = mod_to_tests.get(parent, ())
            if len(parent_tests) <= SECOND_HOP_TEST_THRESHOLD:
                affected_mods.add(parent)
                tests.update(parent_tests)
    return tests, affected_mods


def _glob_tests(root: Path, pattern: str) -> set[str]:
    return {
        p.relative_to(root).as_posix()
        for p in (root / "tests").rglob(pattern)
        if p.is_file() and p.name.startswith("test_")
    }


def select_tests(
    changed_files: list[str],
    *,
    root: Path = ROOT,
    max_files: int = 180,
) -> list[str] | None:
    """Return sorted repo-relative test files to run, or None to signal ALL tests."""
    cleaned = [f.strip().replace("\\", "/") for f in changed_files if f.strip()]
    if not cleaned:
        return [f for f in ALWAYS_INCLUDE if (root / f).is_file()]

    for rel in cleaned:
        if rel in FULL_SUITE_PATHS:
            return None

    rev_mod, mod_to_tests, all_tests = _build_reverse_graph(root)
    all_test_set = set(all_tests)
    selected: set[str] = {f for f in ALWAYS_INCLUDE if f in all_test_set}
    seed_mods: set[str] = set()
    gate_tests = {test for pattern in GATE_TESTS for test in _glob_tests(root, pattern)}

    for rel in cleaned:
        path = root / rel
        if rel.startswith("tests/"):
            if path.name.startswith("test_") and rel in all_test_set:
                selected.add(rel)
            elif rel.startswith("tests/golden/"):
                selected.update(_glob_tests(root, "test_*golden*.py"))
                selected.update(_glob_tests(root, "test_dashboard*.py"))
            elif rel.startswith("tests/fixtures/"):
                selected.update(_glob_tests(root, "test_eval*.py"))
                selected.update(_glob_tests(root, "test_dashboard*.py"))
            else:
                mod = _module_name(rel)
                if mod:
                    seed_mods.add(mod)
            continue

        if rel.startswith("lib/dashboard_static/"):
            selected.update(_glob_tests(root, "test_dashboard*.py"))
            selected.update(_glob_tests(root, "test_*golden*.py"))
            continue

        if rel.startswith("lib/dashboard") or rel.startswith("deploy/factory-dashboard") or rel.startswith("deploy/dashboard-http") or rel.startswith("deploy/qa-dashboard"):
            selected.update(_glob_tests(root, "test_*golden*.py"))
            if rel.startswith("deploy/"):
                selected.update(_glob_tests(root, "test_dashboard_http*.py"))
                selected.update(_glob_tests(root, "test_deploy*.py"))

        if rel.startswith("deploy/"):
            if rel == "deploy/qa-dashboard-lane.py":
                selected.add("tests/test_verify_factory_skill.py")
                seed_mods.update(("tests.test_qa_dashboard_lane", "tests.test_verify_factory_skill"))
            selected.update(_glob_tests(root, "test_deploy*.py"))
            selected.update(_glob_tests(root, "test_poller_service*.py"))
            selected.update(_glob_tests(root, "test_qa_worker_service*.py"))
            selected.update(_glob_tests(root, "test_wsl_prune*.py"))
            selected.update(_glob_tests(root, "test_self_heal*.py"))
            selected.update(_glob_tests(root, "test_runner_pool_sync*.py"))
            selected.add("tests/test_dashboard_static.py")
            selected.add("tests/test_694_trail.py")
            stem = Path(rel).stem.replace("-", "_")
            if stem:
                selected.update(_glob_tests(root, f"test_*{stem}*.py"))
            continue

        if rel in ("factory.md", "orch.yml"):
            selected.update(_glob_tests(root, "test_*hold*.py"))

        if rel.startswith("skills/") or rel.startswith("bots/") or rel in ("factory.md", "orch.yml", "machines.yml", "README.md") or rel.startswith("config/"):
            for pat in ("test_brief*.py", "test_grok_skill*.py", "test_pstack*.py", "test_*skill*.py", "test_verify*.py", "test_factory_md.py", "test_orch_yml.py", "test_machines_yml.py", "test_journeys.py", "test_gemini_driver.py", "test_block_on.py"):
                selected.update(_glob_tests(root, pat))
            continue

        if rel.startswith("model/"):
            selected.update(_glob_tests(root, "test_statechart*.py"))
            selected.update(_glob_tests(root, "test_dashboard_job_flow.py"))
            continue

        if rel.startswith("bin/"):
            selected.update(_glob_tests(root, "test_cli*.py"))
            selected.update(_glob_tests(root, "test_deploy*.py"))
            selected.update(_glob_tests(root, "test_skill_probe*.py"))
            continue

        if rel.startswith("docs/"):
            continue

        if rel.startswith(".github/workflows/"):
            selected.add("tests/test_ci_workflow.py")
            selected.add("tests/test_deploy.py")
            continue

        if rel.startswith("lib/commands/") or rel in ("lib/wait.py", "lib/cli.py"):
            selected.add("tests/test_wait.py")

        if rel.startswith("lib/dispatch/"):
            selected.add("tests/test_dispatch_split.py")
            selected.add("tests/test_dispatcher_composition.py")

        if rel.startswith(GATE_PATHS):
            selected.update(gate_tests)

        for pkg_dir, facade in FACADE_PACKAGES.items():
            if rel.startswith(pkg_dir):
                seed_mods.add(facade)

        mod = _module_name(rel)
        if mod:
            seed_mods.add(mod)
            stem = Path(rel).stem
            if stem and stem != "__init__":
                selected.update(_glob_tests(root, f"test_*{stem}*.py"))
        else:
            # Unknown non-doc root file: err on the side of safety.
            return None

    if seed_mods:
        graph_tests, affected_mods = _affected_tests_for_seeds(seed_mods, rev_mod, mod_to_tests)
        selected.update(graph_tests)
        if any(m == "lib.dashboard" or m.startswith("lib.dashboard_") for m in affected_mods):
            selected.update(_glob_tests(root, "test_*golden*.py"))

    if len(selected) > max_files:
        return None
    return sorted(f for f in selected if f in all_test_set)


def _git_changed(root: Path, base: str, head: str) -> list[str]:
    result = subprocess.run(
        ["git", "diff", "--no-renames", "--name-only", f"{base}...{head}"],
        cwd=root,
        check=True,
        capture_output=True,
        text=True,
    )
    return [line.strip() for line in result.stdout.splitlines() if line.strip()]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Select affected pytest files for a git diff.")
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument("--base", help="Base git commit SHA or ref")
    parser.add_argument("--head", default="HEAD", help="Head git commit SHA or ref")
    parser.add_argument("--changed", nargs="*", help="Explicit changed file paths (skips git diff)")
    parser.add_argument("--max-files", type=int, default=180, help="Promote to ALL above this test file count")
    args = parser.parse_args(argv)

    if args.changed is not None:
        changed = args.changed
    elif args.base:
        changed = _git_changed(args.root, args.base, args.head)
    else:
        parser.error("provide either --base or --changed")

    selected = select_tests(changed, root=args.root, max_files=args.max_files)
    if selected is None:
        print("ALL")
    else:
        for rel in selected:
            print(rel)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
