"""Executable repo invariants converted from unstructured agent-facing prose."""

from __future__ import annotations

import ast
import importlib
import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from lib.markdown_fences import non_fenced_lines
from lib.pr_title import validate_factory_pr_title
from scripts import check_invariants as inv

ROOT = Path(__file__).resolve().parents[1]


def test_dashboard_facade_boundary_holds() -> None:
    assert inv.check_dashboard_facade_boundary(ROOT) == []


def test_dashboard_facade_boundary_catches_direct_import(tmp_path: Path) -> None:
    (tmp_path / "lib").mkdir()
    (tmp_path / "lib" / "dashboard.py").write_text(
        "from lib.dashboard_pages import qa_evidence\n", encoding="utf-8"
    )
    errors = inv.check_dashboard_facade_boundary(tmp_path)
    assert len(errors) == 1 and "lib.dashboard_pages" in errors[0]


def test_dispatch_isolation_holds_across_entire_package() -> None:
    assert inv.check_dispatch_isolation(ROOT) == []


def test_dispatch_isolation_catches_cross_mixin_and_subprocess(tmp_path: Path) -> None:
    dispatch = tmp_path / "lib" / "dispatch"
    dispatch.mkdir(parents=True)
    (dispatch / "ready.py").write_text(
        "import subprocess\nfrom lib.dispatch.jobs import JobsMixin\nfrom lib.dispatcher import Dispatcher\n",
        encoding="utf-8",
    )
    errors = inv.check_dispatch_isolation(tmp_path)
    joined = "\n".join(errors)
    assert "lib.dispatcher" in joined
    assert "subprocess" in joined
    assert "sibling mixin" in joined


def test_dispatch_isolation_catches_dashboard_imports(tmp_path: Path) -> None:
    dispatch = tmp_path / "lib" / "dispatch"
    dispatch.mkdir(parents=True)
    (dispatch / "errors_text.py").write_text(
        "from lib.dashboard import redact\nfrom lib.dashboard_page import PAGES\n",
        encoding="utf-8",
    )
    errors = inv.check_dispatch_isolation(tmp_path)
    joined = "\n".join(errors)
    assert "lib.dashboard" in joined
    assert "lib.dashboard_page" in joined


def test_redact_is_a_zero_internal_dependency_leaf() -> None:
    imports = inv._runtime_imports(ROOT / "lib" / "redact.py")
    assert not any(mod == "lib" or mod.startswith("lib.") for mod in imports), sorted(imports)


def test_no_secret_literals_in_tracked_configs() -> None:
    assert inv.check_no_secret_literals(ROOT) == []


def test_secret_literal_scanner_catches_leaked_token(tmp_path: Path) -> None:
    (tmp_path / "orch.yml").write_text("token: ghp_1234567890abcdefghij123456\n", encoding="utf-8")
    errors = inv.check_no_secret_literals(tmp_path)
    assert len(errors) == 1 and "GitHub token" in errors[0]


def test_test_isolation_guard_present() -> None:
    assert inv.check_test_isolation(ROOT) == []


def test_git_maintenance_disable_holds_for_repo() -> None:
    assert inv.check_git_maintenance_disabled(ROOT) == []


def test_git_config_list_omits_suite_maintenance_keys(tmp_path: Path) -> None:
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    listed = subprocess.check_output(
        ["git", "config", "--name-only", "--list"], cwd=tmp_path, text=True,
    ).splitlines()
    assert "maintenance" + ".auto" not in listed
    assert "gc.auto" not in listed


def _system_git() -> str:
    return subprocess.run(["sh", "-c", "command -v git"], capture_output=True, text=True,
                          env={"PATH": "/usr/local/bin:/usr/bin:/bin"}).stdout.strip()


def test_git_commands_except_config_disable_auto_maintenance(tmp_path: Path) -> None:
    from conftest import git_with_maintenance_off

    rewritten = git_with_maintenance_off([_system_git(), "commit", "-qm", "fixture"])
    assert rewritten[1:5] == ["-c", "maintenance" + ".auto=false", "-c", "gc.auto=0"]
    assert git_with_maintenance_off(["git", "config", "--list"]) == ["git", "config", "--list"]
    fake = tmp_path / "git"
    fake.write_text("#!/bin/sh\n", encoding="utf-8")
    fake.chmod(0o755)
    assert git_with_maintenance_off([str(fake), "clone", "dest"]) == [str(fake), "clone", "dest"]
    assert git_with_maintenance_off(["git", "clone", "dest"], {"PATH": str(tmp_path)}) == [
        "git", "clone", "dest",
    ]


_PROBE = ["-c", "alias.probe=!echo \"$(git config --get gc.auto)\"; echo \"$GIT_CONFIG_PARAMETERS\"",
          "probe"]


def _probe(argv: list[str], **kwargs) -> tuple[str, int]:
    out = subprocess.run([*argv, *_PROBE], capture_output=True, text=True, **kwargs).stdout
    return out.split("\n", 1)[0], out.count("'gc.auto'")


def test_every_route_to_the_real_git_disables_auto_maintenance_once(tmp_path: Path) -> None:
    real = _system_git()
    routes = {
        "bare": (["git"], {}),
        "absolute": ([real], {}),
        "stripped PATH": (["git"], {"env": {"PATH": os.path.dirname(real)}}),
        "no PATH": (["git"], {"env": {}}),
        "shell": (["sh", "-c", 'git "$@"', "sh"], {}),
    }
    seen = {name: _probe(argv, cwd=tmp_path, **kwargs) for name, (argv, kwargs) in routes.items()}
    assert seen == dict.fromkeys(routes, ("0", 1))


def test_git_auto_maintenance_fixture_runs_git_as_written(
    tmp_path: Path, git_auto_maintenance: None,
) -> None:
    assert _probe(["git"], cwd=tmp_path) == ("", 0)
    assert _probe(["sh", "-c", 'git "$@"', "sh"], cwd=tmp_path) == ("", 0)


def test_suite_git_guard_leaves_non_git_popen_alone(monkeypatch: pytest.MonkeyPatch) -> None:
    import shutil

    true = shutil.which("true")
    assert true is not None
    monkeypatch.setattr(shutil, "which", lambda name: None)
    assert subprocess.run(["true"]).returncode == 0
    assert subprocess.run(Path(true)).returncode == 0


def test_git_maintenance_lint_catches_a_local_patch(tmp_path: Path) -> None:
    tests = tmp_path / "tests"
    tests.mkdir()
    (tests / "conftest.py").write_text("ORCH_DB = 1\n", encoding="utf-8")
    token = "maintenance" + ".auto"
    (tests / "test_cleanup.py").write_text(
        f'subprocess.run(["git", "-c", "{token}=false", "commit"])\n',
        encoding="utf-8",
    )
    errors = inv.check_git_maintenance_disabled(tmp_path)
    joined = "\n".join(errors)
    assert "tests/conftest.py: disable git auto-maintenance" in joined
    assert "tests/test_cleanup.py: git auto-maintenance is already disabled" in joined


def test_handoff_and_route_request_contracts_are_frozen() -> None:
    assert inv.check_handoff_and_route_contract(ROOT) == []


def test_dashboard_css_and_script_parts_follow_served_format() -> None:
    """Replaces prose rule in lib/dashboard_pages/README.md (served CSS/SCRIPT part concatenation integrity)."""
    src = (ROOT / "lib" / "dashboard_page.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    checked_css = 0
    checked_js = 0
    for node in tree.body:
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id in ("CSS", "SCRIPT"):
                    for elt in node.value.args[0].elts:
                        assert isinstance(elt, ast.Attribute) and isinstance(elt.value, ast.Name)
                        mod = importlib.import_module(f"lib.dashboard_pages.{elt.value.id}")
                        val = getattr(mod, elt.attr)
                        assert isinstance(val, str) and val.strip(), f"{elt.value.id}.{elt.attr} is empty"
                        if target.id == "CSS":
                            if f"{elt.value.id}.{elt.attr}" != "common.CSS_BASE":
                                assert not val.startswith("\n\n"), f"{elt.value.id}.{elt.attr} opens with extra blank line"
                            checked_css += 1
                        else:
                            checked_js += 1
    assert checked_css >= 12
    assert checked_js >= 11


@pytest.mark.parametrize(
    "title",
    [
        "#115: feat(dispatch): enforce facade boundary",
        "#2864: fix: handle empty head",
        "AUT-2284: refactor(qa_lane): simplify boot",
        "#42: docs(ci)!: drop deprecated key",
    ],
)
def test_validate_factory_pr_title_accepts_valid(title: str) -> None:
    assert validate_factory_pr_title(title) is None


@pytest.mark.parametrize(
    "title",
    [
        "",
        "feat(dispatch): missing issue prefix",
        "#5565: Integrated receipt rules, window-bounded escape rescission",
        "#115: badtype(dispatch): unknown conventional type",
        "#115: feat(dispatch) missing colon",
        "#115: feat(dispatch): line1\nline2",
        "#115: feat: " + "x" * 260,
    ],
)
def test_validate_factory_pr_title_rejects_invalid(title: str) -> None:
    assert validate_factory_pr_title(title) is not None


def test_prose_hygiene_holds_for_repo() -> None:
    assert inv.check_prose_hygiene(ROOT) == []


def test_prose_hygiene_normalizes_crlf_byte_ceilings(tmp_path: Path) -> None:
    readme_lf = ("x" * 79 + "\n") * 25  # 2000 LF bytes, 2025 CRLF bytes
    (tmp_path / "README.md").write_bytes(readme_lf.replace("\n", "\r\n").encode("utf-8"))
    assert inv.check_prose_hygiene(tmp_path) == []


def test_cached_run_all_matches_direct_checks() -> None:
    assert inv.run_all(ROOT, check_prose=True) == []


def test_trust_prompt_detector_is_defined_once() -> None:
    assert inv.check_trust_prompt_detector(ROOT) == []


def test_trust_prompt_detector_lint_catches_a_second_copy(tmp_path: Path) -> None:
    copied = tmp_path / "lib" / "qa_runners"
    copied.mkdir(parents=True)
    (copied / "claude_cloud.py").write_text(
        "def _looks_like_trust_prompt(text):\n"
        "    low = text.lower()\n"
        "    return 'quick safety check' in low and 'trust this folder' in low\n",
        encoding="utf-8",
    )
    errors = inv.check_trust_prompt_detector(tmp_path)
    joined = "\n".join(errors)
    assert "trust-prompt detector copied here" in joined
    assert "_claude_cloud_exec._looks_like_trust_prompt" in joined


def test_trust_prompt_detector_lint_catches_a_second_copy_in_the_helper(tmp_path: Path) -> None:
    helper = tmp_path / "lib" / "qa_runners" / "_claude_cloud_exec.py"
    helper.parent.mkdir(parents=True)
    helper.write_text(
        "def _looks_like_trust_prompt(text):\n"
        "    return False\n"
        "\n"
        "def _looks_like_trust_prompt(text):\n"
        "    return 'trust this folder' in text.lower()\n",
        encoding="utf-8",
    )
    errors = inv.check_trust_prompt_detector(tmp_path)
    assert any(
        err.startswith("lib/qa_runners/_claude_cloud_exec.py:4:") and "copied here" in err
        for err in errors
    )
    assert inv.check_trust_prompt_detector(ROOT) == []


def test_trust_prompt_detector_lint_catches_a_bom_prefixed_copy(tmp_path: Path) -> None:
    helper = tmp_path / "lib" / "qa_runners" / "_claude_cloud_exec.py"
    helper.parent.mkdir(parents=True)
    helper.write_text("def _looks_like_trust_prompt(text):\n    return False\n", encoding="utf-8")
    probe = tmp_path / "lib" / "review_probe.py"
    probe.write_text("def _looks_like_trust_prompt(text):\n    return False\n", encoding="utf-8-sig")
    compile(probe.read_bytes(), str(probe), "exec")
    errors = inv.check_trust_prompt_detector(tmp_path)
    assert any(err.startswith("lib/review_probe.py:1:") and "copied here" in err for err in errors)


def test_trust_prompt_detector_lint_rejects_a_method_standing_in_for_the_helper(tmp_path: Path) -> None:
    helper = tmp_path / "lib" / "qa_runners" / "_claude_cloud_exec.py"
    helper.parent.mkdir(parents=True)
    helper.write_text(
        "class PromptChecks:\n"
        "    def _looks_like_trust_prompt(self, text):\n"
        "        return 'trust this folder' in text.lower()\n",
        encoding="utf-8",
    )
    errors = inv.check_trust_prompt_detector(tmp_path)
    joined = "\n".join(errors)
    assert f"{inv.TRUST_PROMPT_OWNER}: define `_looks_like_trust_prompt` here" in joined
    assert "lib/qa_runners/_claude_cloud_exec.py:2:" in joined


def test_dashboard_node_harness_lives_in_one_module() -> None:
    assert inv.check_dashboard_node_harness(ROOT) == []


def test_dashboard_node_harness_lint_catches_a_second_copy(tmp_path: Path) -> None:
    tests = tmp_path / "tests"
    tests.mkdir()
    node, click = "class Node {", "nothing to click"
    (tests / "dashboard_test_support.py").write_text(
        "HARNESS = '" + node + " " + click + "'\n"
        "def _run_page():\n"
        "    return HARNESS\n"
        "def run_harness():\n"
        "    return HARNESS\n",
        encoding="utf-8",
    )
    (tests / "test_dashboard_layout.py").write_text(
        "HARNESS = '''\n" + node + "\n"
        "  if (!node) throw new Error('" + click + ": ' + JSON.stringify(arg));\n"
        "'''\n"
        "def _run_page(tmp_path, snapshot, page, ids):\n"
        "    return HARNESS\n"
        "def run_harness(tmp_path, harness):\n"
        "    return harness\n",
        encoding="utf-8",
    )
    errors = inv.check_dashboard_node_harness(tmp_path)
    assert errors == [
        "tests/test_dashboard_layout.py:1: Node page harness copied here; "
        "import HARNESS from tests.dashboard_test_support",
        "tests/test_dashboard_layout.py:5: def _run_page copies the Node page harness; "
        "import _run_page from tests.dashboard_test_support",
        "tests/test_dashboard_layout.py:7: def run_harness copies the Node page harness; "
        "import run_harness from tests.dashboard_test_support",
    ]


def test_dashboard_node_harness_lint_ignores_a_single_marker(tmp_path: Path) -> None:
    tests = tmp_path / "tests"
    tests.mkdir()
    (tests / "test_dashboard_floor.py").write_text(
        "page = page.replace('class Node {', DRAWER_DOM, 1)\n",
        encoding="utf-8",
    )
    assert inv.check_dashboard_node_harness(tmp_path) == []


def test_moved_helper_imports_are_read() -> None:
    assert inv.check_moved_helper_imports(ROOT) == []


def test_moved_helper_import_lint_catches_an_unread_shared_rules_name(tmp_path: Path) -> None:
    dispatch = tmp_path / "lib" / "dispatch"
    dispatch.mkdir(parents=True)
    (dispatch / "rebase.py").write_text(
        "from lib.dispatch.shared_rules import parent_overlap  # noqa: F401\n",
        encoding="utf-8",
    )
    errors = inv.check_moved_helper_imports(tmp_path)
    assert errors == [
        "lib/dispatch/rebase.py:1: unused import `parent_overlap` from `lib.dispatch.shared_rules`; "
        "delete it and import `parent_overlap` from `lib.dispatch.shared_rules` where it is read"
    ]


def test_moved_helper_import_lint_allows_a_name_another_module_reads(tmp_path: Path) -> None:
    dispatch = tmp_path / "lib" / "dispatch"
    dispatch.mkdir(parents=True)
    (dispatch / "rebase.py").write_text(
        "from lib.dispatch.shared_rules import answers_rebase_review  # noqa: F401\n",
        encoding="utf-8",
    )
    (dispatch / "review.py").write_text(
        "from lib.dispatch.rebase import answers_rebase_review\n"
        "def use(connection, ticket, n):\n"
        "    return answers_rebase_review(connection, ticket, n)\n",
        encoding="utf-8",
    )
    assert inv.check_moved_helper_imports(tmp_path) == []


def test_moved_helper_import_lint_allows_a_name_read_through_a_relative_import(tmp_path: Path) -> None:
    dispatch = tmp_path / "lib" / "dispatch"
    dispatch.mkdir(parents=True)
    (dispatch / "rebase.py").write_text(
        "from lib.dispatch.shared_rules import answers_rebase_review  # noqa: F401\n", encoding="utf-8",
    )
    (dispatch / "review.py").write_text("from .rebase import answers_rebase_review\n", encoding="utf-8")
    assert inv.check_moved_helper_imports(tmp_path) == []


def test_import_nodes_finds_every_import_a_full_walk_finds() -> None:
    for path in sorted((ROOT / "lib").rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        walked = {node for node in ast.walk(tree) if isinstance(node, (ast.Import, ast.ImportFrom))}
        assert set(inv._import_nodes(tree)) == walked, path


def test_import_nodes_looks_inside_every_compound_statement() -> None:
    tree = ast.parse(
        "try:\n    import a\nexcept E:\n    import b\nelse:\n    import c\nfinally:\n    import d\n"
        "try:\n    pass\nexcept* E:\n    import e\n"
        "match x:\n    case 1:\n        import f\n"
        "async def g():\n    async with y:\n        import g\n    async for z in y:\n        pass\n    else:\n        import h\n"
        "class C:\n    while x:\n        import i\n    else:\n        import j\n"
    )
    assert {alias.name for node in inv._import_nodes(tree) for alias in node.names} == set("abcdefghij")


def test_moved_helper_import_lint_catches_an_unread_harness_symbol(tmp_path: Path) -> None:
    tests = tmp_path / "tests"
    tests.mkdir()
    (tests / "test_dashboard_layout.py").write_text(
        "from tests.dashboard_test_support import HARNESS  # noqa: F401\n",
        encoding="utf-8",
    )
    errors = inv.check_moved_helper_imports(tmp_path)
    assert errors == [
        "tests/test_dashboard_layout.py:1: unused import `HARNESS` from `tests.dashboard_test_support`; "
        "delete it and import `HARNESS` from `tests.dashboard_test_support` where it is read"
    ]


def test_moved_helper_import_lint_allows_a_name_read_as_an_attribute(tmp_path: Path) -> None:
    pages = tmp_path / "lib" / "dashboard_pages"
    pages.mkdir(parents=True)
    (pages / "mc_shell.py").write_text(
        "from lib.dashboard_pages.common import px_job_strip, PX_BOT_TINTS  # noqa: F401\n",
        encoding="utf-8",
    )
    (pages / "tickets.py").write_text(
        "from lib.dashboard_pages.common import px_strip\n"
        "def _px():\n"
        "    from lib.dashboard_pages import mc_shell\n"
        "    return mc_shell\n"
        "def row(live):\n"
        "    return px_strip(live) + _px().px_job_strip(live)\n",
        encoding="utf-8",
    )
    (pages / "ticket_detail.py").write_text(
        "from lib.dashboard_pages.tickets import _px\n"
        "def tint(row):\n"
        "    return row.get('recipient') in _px().PX_BOT_TINTS\n",
        encoding="utf-8",
    )
    assert inv.check_moved_helper_imports(tmp_path) == []


def test_moved_helper_import_lint_names_the_owner_symbol_of_an_aliased_import(tmp_path: Path) -> None:
    tests = tmp_path / "tests"
    tests.mkdir()
    (tests / "test_dashboard_tickets_board.py").write_text(
        "from tests.dashboard_test_support import BOARD_HARNESS as HARNESS  # noqa: F401\n",
        encoding="utf-8",
    )
    (tests / "test_dashboard_tickets.py").write_text(
        "from tests.dashboard_test_support import seeded as seed_db  # noqa: F401\n",
        encoding="utf-8",
    )
    assert inv.check_moved_helper_imports(tmp_path) == [
        "tests/test_dashboard_tickets.py:1: unused import `seed_db` from `tests.dashboard_test_support`; "
        "delete it and import `seeded` from `tests.dashboard_test_support` where it is read",
        "tests/test_dashboard_tickets_board.py:1: unused import `HARNESS` from `tests.dashboard_test_support`; "
        "delete it and import `BOARD_HARNESS` from `tests.dashboard_test_support` where it is read",
    ]


def test_moved_helper_import_lint_sees_a_module_helper_defined_after_its_reader(tmp_path: Path) -> None:
    pages = tmp_path / "lib" / "dashboard_pages"
    pages.mkdir(parents=True)
    (pages / "mc_shell.py").write_text(
        "from lib.dashboard_pages.common import px_state  # noqa: F401\n",
        encoding="utf-8",
    )
    (pages / "activity.py").write_text(
        "def state(live):\n"
        "    def tone():\n"
        "        return _inner().px_state(live)\n"
        "    def _inner():\n"
        "        from lib.dashboard_pages import mc_shell\n"
        "        return mc_shell\n"
        "    return _px().px_state(live), tone()\n"
        "def _px():\n"
        "    from lib.dashboard_pages import mc_shell\n"
        "    return mc_shell\n",
        encoding="utf-8",
    )
    assert inv.check_moved_helper_imports(tmp_path) == []


@pytest.mark.parametrize(
    "reader",
    [
        {
            "ticket_detail.py": "from lib.dashboard_pages.tickets import _px\n"
            "def tint(row):\n"
            "    return row.get('recipient') in _px().PX_BOT_TINTS\n",
        },
        {
            "ticket_detail.py": "import lib.dashboard_pages.tickets as tickets\n"
            "def tint(row):\n"
            "    return row.get('recipient') in tickets._px().PX_BOT_TINTS\n",
        },
        {
            "board.py": "from lib.dashboard_pages.tickets import _px  # noqa: F401\n",
            "ticket_detail.py": "from lib.dashboard_pages.board import _px\n"
            "def tint(row):\n"
            "    return row.get('recipient') in _px().PX_BOT_TINTS\n",
        },
    ],
    ids=["imported", "module-attribute", "reexported"],
)
def test_moved_helper_import_lint_follows_an_imported_module_helper(
    tmp_path: Path, reader: dict[str, str]
) -> None:
    pages = tmp_path / "lib" / "dashboard_pages"
    pages.mkdir(parents=True)
    (pages / "mc_shell.py").write_text(
        "from lib.dashboard_pages.common import PX_BOT_TINTS  # noqa: F401\n",
        encoding="utf-8",
    )
    (pages / "tickets.py").write_text(
        "def _px():\n"
        "    from lib.dashboard_pages import mc_shell\n"
        "    return mc_shell\n",
        encoding="utf-8",
    )
    for name, text in reader.items():
        (pages / name).write_text(text, encoding="utf-8")
    assert inv.check_moved_helper_imports(tmp_path) == []


def test_moved_helper_import_lint_allows_a_name_read_with_getattr(tmp_path: Path) -> None:
    pages = tmp_path / "lib" / "dashboard_pages"
    pages.mkdir(parents=True)
    (pages / "mc_shell.py").write_text(
        "from lib.dashboard_pages.common import PX_SCRIPT, PX_UNUSED  # noqa: F401\n",
        encoding="utf-8",
    )
    tests = tmp_path / "tests"
    tests.mkdir()
    (tests / "test_dashboard_pixelstrip.py").write_text(
        "from lib.dashboard_pages import mc_shell\n"
        "NAMES = ('PX_SCRIPT',)\n"
        "def test_reexport():\n"
        "    for name in NAMES:\n"
        "        getattr(mc_shell, name)\n",
        encoding="utf-8",
    )
    errors = inv.check_moved_helper_imports(tmp_path)
    assert errors == [
        "lib/dashboard_pages/mc_shell.py:1: unused import `PX_UNUSED` from `lib.dashboard_pages.common`; "
        "delete it and import `PX_UNUSED` from `lib.dashboard_pages.common` where it is read"
    ]


def test_moved_helper_import_lint_catches_an_unread_mc_shell_pixel_name(tmp_path: Path) -> None:
    pages = tmp_path / "lib" / "dashboard_pages"
    pages.mkdir(parents=True)
    (pages / "mc_shell.py").write_text(
        "from lib.dashboard_pages.common import PX_SCRIPT  # noqa: F401\n",
        encoding="utf-8",
    )
    errors = inv.check_moved_helper_imports(tmp_path)
    assert len(errors) == 1
    assert "unused import `PX_SCRIPT` from `lib.dashboard_pages.common`" in errors[0]


def test_dashboard_page_facade_may_reexport_common(tmp_path: Path) -> None:
    lib = tmp_path / "lib"
    lib.mkdir()
    (lib / "dashboard_page.py").write_text(
        "from lib.dashboard_pages.common import PX_SCRIPT  # noqa: F401\n",
        encoding="utf-8",
    )
    assert inv.check_moved_helper_imports(tmp_path) == []


def test_commonmark_fence_regex_lint_holds_and_catches_violation(tmp_path: Path) -> None:
    assert inv.check_commonmark_fence_regexes(ROOT) == []
    (tmp_path / "lib").mkdir()
    (tmp_path / "lib" / "bad.py").write_text(
        '_FENCE = re.compile(r"^[ \\t]*(`{3,}|~{3,})")\n', encoding="utf-8"
    )
    errors = inv.check_commonmark_fence_regexes(tmp_path)
    assert len(errors) == 1 and "non-CommonMark fence regex" in errors[0]


def test_non_fenced_lines_follows_commonmark_rules() -> None:
    sample = (
        "outside-1\n"
        "   ```python\n"
        "inside-backtick\n"
        "   ```still-inside-due-to-info\n"
        "   ~~~\n"
        "   ```\n"
        "outside-2\n"
        "    ```\n"
        "four-space-indented-is-NOT-fenced\n"
        "\t```\n"
        "tab-indented-is-NOT-fenced\n"
        "```inline``` still-outside\n"
        "~~~\n"
        "inside-tilde\n"
        "~~~~\n"
        "outside-3\n"
    )
    assert list(non_fenced_lines(sample)) == [
        "outside-1",
        "outside-2",
        "    ```",
        "four-space-indented-is-NOT-fenced",
        "\t```",
        "tab-indented-is-NOT-fenced",
        "```inline``` still-outside",
        "outside-3",
    ]


def test_prose_hygiene_catches_dead_factory_sections_and_bot_drift(tmp_path: Path) -> None:
    (tmp_path / "factory.md").write_text("---\nbase_branch: main\n---\n\n## Review\nDead.\n", encoding="utf-8")
    (tmp_path / "README.md").write_text("x" * 7000, encoding="utf-8")
    for bot, body in (("claude-bot", "# Claude Bot\nA\n"), ("codex-bot", "# Codex Bot\nB\n")):
        d = tmp_path / "bots" / bot
        d.mkdir(parents=True)
        (d / "SKILL.md").write_text(body, encoding="utf-8")
    errors = inv.check_prose_hygiene(tmp_path)
    joined = "\n".join(errors)
    assert "dead section `## Review`" in joined
    assert "README.md" in joined
    assert "drifted apart" in joined


def test_prose_hygiene_enforces_factory_skill_byte_ceilings(tmp_path: Path) -> None:
    qa = tmp_path / "skills" / "factory" / "factory-qa"
    qa.mkdir(parents=True)
    qa_limit = inv.FACTORY_SKILL_MAX_BYTES["factory-qa"]
    at_limit_lf = ("a" * 99 + "\n") * (qa_limit // 100) + "a" * (qa_limit % 100)
    (qa / "SKILL.md").write_bytes(at_limit_lf.replace("\n", "\r\n").encode("utf-8"))

    custom = tmp_path / "skills" / "factory" / "custom-skill"
    custom.mkdir(parents=True)
    default_limit = inv.DEFAULT_FACTORY_SKILL_MAX_BYTES
    custom_lf = ("b" * 99 + "\n") * (default_limit // 100) + "b" * (default_limit % 100)
    (custom / "SKILL.md").write_bytes(custom_lf.replace("\n", "\r\n").encode("utf-8"))
    assert inv.check_prose_hygiene(tmp_path) == []

    (qa / "SKILL.md").write_text("a" * (qa_limit + 1), encoding="utf-8")
    (custom / "SKILL.md").write_text("b" * (default_limit + 1), encoding="utf-8")
    errors = inv.check_prose_hygiene(tmp_path)
    joined = "\n".join(errors)
    assert "skills/factory/factory-qa/SKILL.md" in joined
    assert "skills/factory/custom-skill/SKILL.md" in joined


def test_prose_hygiene_guards_orchestrator_stop_matrix_drift(tmp_path: Path) -> None:
    orch = tmp_path / "skills" / "factory" / "orchestrator"
    orch.mkdir(parents=True)
    skill = orch / "SKILL.md"

    skill.write_text(
        "# orchestrator\n\n## Stalled ticket\n\nRun `orch orchestrator stop-action`.\n",
        encoding="utf-8",
    )
    assert inv.check_prose_hygiene(tmp_path) == []

    skill.write_text(
        "# orchestrator\n\n## Stalled ticket\n\nDispatch manually.\n",
        encoding="utf-8",
    )
    missing_errors = inv.check_prose_hygiene(tmp_path)
    assert any("orch orchestrator stop-action" in err for err in missing_errors)

    skill.write_text(
        "# orchestrator\n\n## Stalled ticket\n\n"
        "Run `orch orchestrator stop-action`.\n\n"
        "| Stop | GitHub | Linear |\n"
        "| --- | --- | --- |\n"
        "| `stuck` | `orch retry` | `kind=retry` |\n",
        encoding="utf-8",
    )
    matrix_errors = inv.check_prose_hygiene(tmp_path)
    assert any("matrix" in err.lower() and "orchestrator/SKILL.md" in err for err in matrix_errors)


def test_prose_hygiene_validates_factory_example_md(tmp_path: Path) -> None:
    docs = tmp_path / "docs"
    docs.mkdir()
    example = docs / "factory.example.md"
    valid_frontmatter = (
        "---\n"
        "base_branch: main\n"
        "tickets: github\n"
        "builder:\n"
        "  harness: claude\n"
        "reviewer:\n"
        "  harness: codex\n"
        "review:\n"
        "  rounds:\n"
        "    low: 1\n"
        "    high: 3\n"
        "  verify: verify-example\n"
        "ship: merge\n"
        "skills:\n"
        "  - verify-example\n"
        "---\n"
    )

    example.write_text(valid_frontmatter + "\n## Context\nPRs target `main`.\n", encoding="utf-8")
    assert inv.check_prose_hygiene(tmp_path) == []

    example.write_text(
        valid_frontmatter + "\n## Review\nDead.\n\n## Ship\nDead.\n\n## Context\nOk.\n",
        encoding="utf-8",
    )
    dead_errors = "\n".join(inv.check_prose_hygiene(tmp_path))
    assert "docs/factory.example.md" in dead_errors
    assert "dead section `## Review`" in dead_errors
    assert "dead section `## Ship`" in dead_errors

    example.write_text("---\nbase_branch: [\n---\n\n## Context\nBad yaml.\n", encoding="utf-8")
    yaml_errors = inv.check_prose_hygiene(tmp_path)
    assert any("docs/factory.example.md" in err for err in yaml_errors)

    example.write_text(
        valid_frontmatter.replace("harness: codex", "harness: claude") + "\n## Context\nSame family.\n",
        encoding="utf-8",
    )
    schema_errors = inv.check_prose_hygiene(tmp_path)
    assert any("docs/factory.example.md" in err for err in schema_errors)


def test_check_invariants_script_runs_directly_without_pythonpath() -> None:
    clean_env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    proc = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "check_invariants.py"), "--check-prose"],
        cwd=ROOT,
        env=clean_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout
    assert "OK: all repo invariants passed" in proc.stdout


def test_import_cycles_hold_for_repo() -> None:
    assert inv.check_import_cycles(ROOT) == []


def test_import_cycle_lint_catches_a_two_module_cycle(tmp_path: Path) -> None:
    lib = tmp_path / "lib"
    lib.mkdir()
    (lib / "a.py").write_text("import lib.b\n", encoding="utf-8")
    (lib / "b.py").write_text("from lib import a\n", encoding="utf-8")
    errors = inv.check_import_cycles(tmp_path)
    assert len(errors) == 1
    assert "lib.a" in errors[0] and "lib.b" in errors[0]


def test_import_cycle_lint_ignores_type_checking_function_and_ancestor_edges(tmp_path: Path) -> None:
    lib = tmp_path / "lib"
    pkg = lib / "pkg"
    pkg.mkdir(parents=True)
    (lib / "a.py").write_text("import lib.b\nimport lib.c\n", encoding="utf-8")
    (lib / "b.py").write_text(
        "from typing import TYPE_CHECKING\nif TYPE_CHECKING:\n    import lib.a\n",
        encoding="utf-8",
    )
    (lib / "c.py").write_text("def use():\n    from lib import a\n    return a\n", encoding="utf-8")
    (pkg / "__init__.py").write_text("from lib.pkg import sub\n", encoding="utf-8")
    (pkg / "sub.py").write_text("import lib.pkg\n", encoding="utf-8")
    assert inv.check_import_cycles(tmp_path) == []


def test_layer_boundaries_hold_for_repo() -> None:
    assert inv.check_layer_boundaries(ROOT) == []


def test_layer_boundary_lint_catches_forbidden_leaf_imports(tmp_path: Path) -> None:
    lib = tmp_path / "lib"
    lib.mkdir()
    (lib / "redact.py").write_text("from lib import queue\n", encoding="utf-8")
    (lib / "pr_title.py").write_text("import lib.dashboard_page\n", encoding="utf-8")
    (lib / "ticket_type.py").write_text(
        "def helper():\n    from lib.dispatch.poll import x\n    return x\n",
        encoding="utf-8",
    )
    (lib / "markdown_fences.py").write_text("from lib.commands import ops\n", encoding="utf-8")
    (lib / "types.py").write_text("import lib.dispatcher\n", encoding="utf-8")
    errors = inv.check_layer_boundaries(tmp_path)
    assert len(errors) == 5
    by_file = {err.split(":", 1)[0]: err for err in errors}
    assert "lib.queue" in by_file["lib/redact.py"]
    assert "lib.dashboard_page" in by_file["lib/pr_title.py"]
    assert "lib.dispatch.poll" in by_file["lib/ticket_type.py"]
    assert "lib.commands" in by_file["lib/markdown_fences.py"]
    assert "lib.dispatcher" in by_file["lib/types.py"]


def test_layer_boundary_lint_allows_type_checking_and_non_forbidden_imports(tmp_path: Path) -> None:
    lib = tmp_path / "lib"
    lib.mkdir()
    (lib / "redact.py").write_text(
        "from typing import TYPE_CHECKING\nif TYPE_CHECKING:\n    from lib import queue\n",
        encoding="utf-8",
    )
    (lib / "pr_title.py").write_text("from lib import handoff\n", encoding="utf-8")
    assert inv.check_layer_boundaries(tmp_path) == []


def test_dependency_manifest_holds_for_repo() -> None:
    assert inv.check_dependency_manifest(ROOT) == []


def test_dependency_manifest_lint_catches_undeclared_packages(tmp_path: Path) -> None:
    (tmp_path / "lib").mkdir()
    (tmp_path / "bin").mkdir()
    (tmp_path / "requirements.txt").write_text("PyYAML==6.0.3\n", encoding="utf-8")
    (tmp_path / "lib" / "render.py").write_text(
        "import yaml\nfrom markdown_it import MarkdownIt\n", encoding="utf-8"
    )
    (tmp_path / "bin" / "tool").write_text("#!/usr/bin/env python3\nimport requests.adapters\n", encoding="utf-8")
    errors = inv.check_dependency_manifest(tmp_path)
    assert len(errors) == 2
    joined = "\n".join(errors)
    assert "lib/render.py" in joined and "`markdown-it-py`" in joined
    assert "bin/tool" in joined and "`requests`" in joined
    assert "yaml" not in joined


def test_dependency_manifest_lint_allows_stdlib_first_party_and_canonical_names(tmp_path: Path) -> None:
    (tmp_path / "lib").mkdir()
    (tmp_path / "bin").mkdir()
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts" / "helper.py").write_text("", encoding="utf-8")
    (tmp_path / "requirements.txt").write_text(
        "# runtime\npyyaml>=6\nMarkdown_It.Py[plugins]==3.0.0  # parser\n-r extra.txt\n",
        encoding="utf-8",
    )
    (tmp_path / "lib" / "render.py").write_text(
        "from __future__ import annotations\nimport json\nimport yaml\n"
        "from markdown_it.token import Token\nfrom lib import other\nfrom scripts import helper\nfrom . import sibling\n",
        encoding="utf-8",
    )
    (tmp_path / "bin" / "notes.sh").write_text("#!/bin/sh\npython3 -c 'import requests'\n", encoding="utf-8")
    assert inv.check_dependency_manifest(tmp_path) == []


def test_gate_line_visibility_is_defined_once() -> None:
    assert inv.check_gate_line_visibility(ROOT) == []


def test_gate_line_visibility_lint_catches_the_publish_walker(tmp_path: Path) -> None:
    lib = tmp_path / "lib"
    lib.mkdir()
    (lib / "feeder_gates.py").write_text(
        "def visible_gate_entries(body):\n    return ()\n",
        encoding="utf-8",
    )
    (lib / "initiative_publish.py").write_text(
        "_HIDDEN_BLOCKS = (\"fence\", \"code_block\", \"html_block\", \"blockquote_open\")\n",
        encoding="utf-8",
    )
    errors = inv.check_gate_line_visibility(tmp_path)
    assert errors == [
        "lib/initiative_publish.py:1: gate-line visibility copied here; "
        "use `lib.feeder_gates.visible_gate_entries`"
    ]


def test_private_import_ratchet_holds_for_repo() -> None:
    assert inv.check_private_import_ratchet(ROOT) == []


def test_held_loopback_ports_hold_for_repo() -> None:
    assert inv.check_held_loopback_ports(ROOT) == []


def test_held_loopback_port_lint_catches_bind_and_close(tmp_path: Path) -> None:
    tests = tmp_path / "tests"
    tests.mkdir()
    (tests / "test_boot.py").write_text(
        "import socket\n"
        "def free_port():\n"
        "    with socket.socket() as sock:\n"
        "        sock.bind(('127.0.0.1', 0))\n"
        "        return sock.getsockname()[1]\n",
        encoding="utf-8",
    )
    (tests / "test_health.py").write_text(
        "import socket\n"
        "def test_the_linear_listener_passes_its_public_url():\n"
        "    with socket.socket() as free:\n"
        "        free.bind(('127.0.0.1', 0))\n"
        "        port = free.getsockname()[1]\n"
        "    bind = f'127.0.0.1:{port}'\n",
        encoding="utf-8",
    )
    errors = inv.check_held_loopback_ports(tmp_path)
    joined = "\n".join(errors)
    assert "free_port" in joined
    assert "bind-and-close picks a loopback port" in joined
    assert "tests.loopback.reserved_port()" in joined


def test_held_loopback_port_lint_catches_a_helper_import_in_any_test_file(tmp_path: Path) -> None:
    tests = tmp_path / "tests"
    tests.mkdir()
    (tests / "test_qa_checkout_receipt.py").write_text(
        "from tests.test_qa_brief import free_port as pick, run_script\n"
        "from tests.test_dashboard_http_service import _free_port\n"
        "from tests.loopback import reserved_port\n"
        "def test_boot():\n"
        "    run_script(pick())\n",
        encoding="utf-8",
    )
    fix = "hold the socket with tests.loopback.reserved_port() until the listener owns the port"
    assert inv.check_held_loopback_ports(tmp_path) == [
        f"tests/test_qa_checkout_receipt.py:1: `free_port` releases a loopback port; {fix}",
        f"tests/test_qa_checkout_receipt.py:2: `_free_port` releases a loopback port; {fix}",
    ]


def test_held_loopback_port_lint_catches_an_explicit_close_before_reuse(tmp_path: Path) -> None:
    tests = tmp_path / "tests"
    tests.mkdir()
    (tests / "test_boot.py").write_text(
        "import socket\n"
        "def test_rebinds():\n"
        "    s = socket.socket()\n"
        "    s.bind(('127.0.0.1', 0))\n"
        "    port = s.getsockname()[1]\n"
        "    s.close()\n"
        "    socket.socket().bind(('127.0.0.1', port))\n"
        "def test_holds():\n"
        "    s = socket.socket()\n"
        "    s.bind(('127.0.0.1', 0))\n"
        "    port = s.getsockname()[1]\n"
        "    socket.socket().connect(('127.0.0.1', port))\n"
        "    s.close()\n",
        encoding="utf-8",
    )
    errors = inv.check_held_loopback_ports(tmp_path)
    assert errors == [
        "tests/test_boot.py:6: `s.close()` releases a loopback port before it is reused; "
        "hold the socket with tests.loopback.reserved_port() until the listener owns the port"
    ]


_EXPLICIT_BIND = "s = socket.socket()\ns.bind(('127.0.0.1', 0))\n"
_CONTEXT_BIND = "with socket.socket() as s:\n    s.bind(('127.0.0.1', 0))\n"
_RESERVED = "with reserved_port() as s:\n"


def _loopback_errors(tmp_path: Path, body: str) -> list[str]:
    tests = tmp_path / "tests"
    tests.mkdir()
    (tests / "test_boot.py").write_text(
        "import contextlib, socket\ndef test_boot():\n" + textwrap.indent(body, "    ") + "\n",
        encoding="utf-8",
    )
    return inv.check_held_loopback_ports(tmp_path)


@pytest.mark.parametrize("body", [
    pytest.param(_EXPLICIT_BIND + "host, port = s.getsockname()\ns.close()\nboot(host, port)", id="tuple"),
    pytest.param(_EXPLICIT_BIND + "host, port = s.getsockname()[:2]\ns.close()\nboot(port)", id="sliced-tuple"),
    pytest.param(_EXPLICIT_BIND + "port: int = s.getsockname()[1]\ns.close()\nboot(port)", id="annotated"),
    pytest.param(_EXPLICIT_BIND + "check(port := s.getsockname()[1])\ns.close()\nboot(port)", id="walrus"),
    pytest.param(_EXPLICIT_BIND + "url = f'http://[::1]:{s.getsockname()[1]}'\ns.close()\nboot(url)", id="url"),
    pytest.param(
        _EXPLICIT_BIND + "port = s.getsockname()[1]\nurl = f'http://[::1]:{port}'\ns.close()\nboot(url)",
        id="url-from-port",
    ),
    pytest.param(
        "s = socket.socket()\ntry:\n    s.bind(('127.0.0.1', 0))\n    return s.getsockname()[1]\n"
        "finally:\n    s.close()",
        id="return-before-finally",
    ),
    pytest.param(_CONTEXT_BIND + "    host, port = s.getsockname()\nboot(port)", id="context-tuple"),
    pytest.param(_CONTEXT_BIND + "    port: int = s.getsockname()[1]\nboot(port)", id="context-annotated"),
    pytest.param(_CONTEXT_BIND + "    url = f'http://[::1]:{s.getsockname()[1]}'\nboot(url)", id="context-url"),
    pytest.param(
        _CONTEXT_BIND.replace("socket.socket()", "contextlib.closing(socket.socket())")
        + "    port = s.getsockname()[1]\nboot(port)",
        id="context-closing",
    ),
    pytest.param(_CONTEXT_BIND + "    port, = s.getsockname()[1:]\nboot(port)", id="tail-slice"),
    pytest.param(_CONTEXT_BIND + "    port = s.getsockname()[1:][0]\nboot(port)", id="tail-slice-index"),
    pytest.param(_EXPLICIT_BIND + "tail = s.getsockname()[1:]\nport = tail[0]\ns.close()\nboot(port)", id="named-tail"),
    pytest.param(_EXPLICIT_BIND + "port, host = s.getsockname()[::-1]\ns.close()\nboot(port)", id="reversed-slice"),
    pytest.param(_EXPLICIT_BIND + "*_, port = s.getsockname()\ns.close()\nboot(port)", id="starred"),
    pytest.param(_EXPLICIT_BIND + "host, *rest = s.getsockname()\ns.close()\nboot(rest[0])", id="starred-rest"),
    pytest.param(_EXPLICIT_BIND + "port, fd = s.getsockname()[1], 3\ns.close()\nboot(port)", id="port-first-in-a-tuple"),
    pytest.param(_EXPLICIT_BIND + "port = port_of(s)\ns.close()\nboot(port)", id="port-of-explicit"),
    pytest.param(_EXPLICIT_BIND + "port = loopback.port_of(s)\ns.close()\nboot(port)", id="port-of-attribute"),
    pytest.param(_CONTEXT_BIND + "    port = port_of(s)\nboot(port)", id="port-of-context"),
    pytest.param(_CONTEXT_BIND + "    return port_of(s)", id="port-of-return"),
    pytest.param(_RESERVED + "    port = port_of(s)\nboot(port)", id="reservation"),
    pytest.param(_RESERVED + "    host, port = s.getsockname()\nboot(port)", id="reservation-getsockname"),
    pytest.param(_RESERVED + "    return port_of(s)", id="reservation-return"),
    pytest.param(_RESERVED + "    port = port_of(s)\n    s.close()\n    boot(port)", id="reservation-closed-inside"),
    pytest.param(
        "with loopback.reserved_port() as s:\n    port = port_of(s)\nboot(port)", id="reservation-attribute",
    ),
    pytest.param(
        "from tests.loopback import port_of as number, reserved_port as hold\n"
        "with hold() as s:\n    port = number(s)\nboot(port)",
        id="reservation-import-alias",
    ),
    pytest.param(
        "held = reserved_port()\ns = held.__enter__()\nport = port_of(s)\nheld.__exit__(None, None, None)\nboot(port)",
        id="reservation-exit",
    ),
    pytest.param("held = reserved_port()\nwith held as s:\n    port = port_of(s)\nboot(port)", id="reservation-named"),
    pytest.param(
        "with contextlib.ExitStack() as held:\n    s = held.enter_context(reserved_port())\n    port = port_of(s)\nboot(port)",
        id="reservation-exit-stack",
    ),
    pytest.param(
        "held = contextlib.ExitStack()\ns = held.enter_context(reserved_port())\nport = port_of(s)\nheld.close()\nboot(port)",
        id="reservation-exit-stack-close",
    ),
    pytest.param(
        "with reserved_port(inheritable=True) as s:\n    port = port_of(s)\nboot(port)", id="inheritable-never-handed-over",
    ),
    pytest.param(
        "s = socket.create_server(('127.0.0.1', 0))\nport = port_of(s)\ns.close()\nboot(port)", id="create-server",
    ),
    pytest.param(_EXPLICIT_BIND + "with s:\n    port = port_of(s)\nboot(port)", id="socket-named-before-with"),
    pytest.param(_EXPLICIT_BIND + "self.port = port_of(s)\ns.close()\nboot(self.port)", id="attribute-target"),
    pytest.param(_RESERVED + "    ports.append(port_of(s))\nboot(ports[0])", id="appended"),
    pytest.param(
        _RESERVED + "    ports = [80, port_of(s)]\nports[0] = 81\nboot(ports)", id="other-element-replaced",
    ),
    pytest.param(_RESERVED + "    port = port_of(s)\nassert connect(port)", id="assertion-that-connects"),
    pytest.param(_RESERVED + "    port = port_of(s)\nif retry:\n    port = 80\nboot(port)", id="sometimes-rebound"),
])
def test_held_loopback_port_lint_catches_each_way_to_keep_a_released_port(tmp_path: Path, body: str) -> None:
    errors = _loopback_errors(tmp_path, body)
    assert len(errors) == 1
    assert "hold the socket with tests.loopback.reserved_port() until the listener owns the port" in errors[0]


@pytest.mark.parametrize("body", [
    pytest.param(_EXPLICIT_BIND + "host, port = s.getsockname()\nboot(host, port)\ns.close()", id="held"),
    pytest.param(
        _EXPLICIT_BIND + "host, port = s.getsockname()\nother = socket.socket()\nother.bind(('127.0.0.1', 0))\n"
        "other.close()\nboot(port)\ns.close()",
        id="another-socket-closed",
    ),
    pytest.param(_EXPLICIT_BIND + "host, port = s.getsockname()\ns.close()\nboot(host)", id="host-only"),
    pytest.param(_EXPLICIT_BIND + "body = fetch(s.getsockname())\ns.close()\ncheck(body)", id="client-result"),
    pytest.param(
        "s = socket.socket()\ntry:\n    s.bind(('127.0.0.1', 0))\n    return fetch(s.getsockname()[1])\n"
        "finally:\n    s.close()",
        id="client-result-before-finally",
    ),
    pytest.param(_EXPLICIT_BIND + "addr = s.getsockname()\nhost = addr[0]\ns.close()\nboot(host)", id="named-host-only"),
    pytest.param(_EXPLICIT_BIND + "host, = s.getsockname()[:1]\ns.close()\nboot(host)", id="sliced-host-only"),
    pytest.param(_EXPLICIT_BIND + "port, fd = port_of(s), 3\ns.close()\nboot(fd)", id="tuple-neighbour"),
    pytest.param(_RESERVED + "    port = port_of(s)\n    boot(port)", id="reservation-held"),
    pytest.param(_RESERVED + "    host, port = s.getsockname()\nboot(host)", id="reservation-host-only"),
    pytest.param(_RESERVED + "    body = fetch(port_of(s))\ncheck(body)", id="reservation-client-result"),
    pytest.param(_RESERVED + "    return fetch(port_of(s))", id="reservation-client-return"),
    pytest.param(_RESERVED + "    yield port_of(s)", id="reservation-yield"),
    pytest.param(_RESERVED + "    port = port_of(other)\nboot(port)", id="reservation-unrelated-socket"),
    pytest.param(
        (_RESERVED + "    port = port_of(s)\n    boot(port)\n") * 2, id="two-reservations-in-turn",
    ),
    pytest.param(
        "held = reserved_port()\ns = held.__enter__()\nport = port_of(s)\nboot(port)\nheld.__exit__(None, None, None)",
        id="reservation-held-until-exit",
    ),
    pytest.param(
        "held = reserved_port(inheritable=True)\ns = held.__enter__()\nport = port_of(s)\nboot(s.fileno())\n"
        "held.__exit__(None, None, None)\nfetch(port)",
        id="reservation-handed-to-a-child",
    ),
    pytest.param(
        _RESERVED + "    port = port_of(s)\n    log = boot(port)\nassert f'no answer on {port}' in log",
        id="reservation-asserted-text",
    ),
    pytest.param(
        _EXPLICIT_BIND + "port = port_of(s)\nif refused:\n    s.close()\n    pytest.skip('no IPv6')\nboot(port)",
        id="closed-only-to-skip",
    ),
])
def test_held_loopback_port_lint_allows_a_port_used_while_held(tmp_path: Path, body: str) -> None:
    assert _loopback_errors(tmp_path, body) == []


def test_knowledge_scope_sql_is_written_once() -> None:
    assert inv.check_knowledge_scope_sql(ROOT) == []


def test_knowledge_scope_sql_lint_catches_the_retrieval_copy(tmp_path: Path) -> None:
    copied = tmp_path / "lib"
    copied.mkdir()
    (copied / "knowledge_store.py").write_text(
        "def scope_filter_clauses(project, query):\n"
        "    return f\"{project} AND scope_kind = 'project'\"\n",
        encoding="utf-8",
    )
    (copied / "knowledge_retrieval.py").write_text(
        "def _build_candidate_query(project, query):\n"
        "    branches = [\"(d.project_id = ? AND d.scope_kind = 'project')\"]\n"
        "    if query.ticket_id is not None:\n"
        "        branches.append(\"(d.project_id = ? AND d.scope_kind = 'ticket' AND d.ticket_id = ?)\")\n"
        "    return branches\n",
        encoding="utf-8",
    )
    errors = inv.check_knowledge_scope_sql(tmp_path)
    assert any(
        err.startswith("lib/knowledge_retrieval.py:2:") and "lib.knowledge_store.scope_filter_clauses" in err
        for err in errors
    )
    assert not any("knowledge_store.py" in err for err in errors)


def _scope_sql_repo(tmp_path: Path, retrieval: str) -> list[str]:
    lib = tmp_path / "lib"
    lib.mkdir()
    (lib / "knowledge_store.py").write_text(
        "def scope_filter_clauses(project, query):\n"
        "    return f\"{project} AND scope_kind = 'project'\"\n",
        encoding="utf-8",
    )
    (lib / "knowledge_retrieval.py").write_text(retrieval, encoding="utf-8")
    return inv.check_knowledge_scope_sql(tmp_path)


def test_knowledge_scope_sql_lint_reports_a_module_level_copy_in_the_owner(tmp_path: Path) -> None:
    lib = tmp_path / "lib"
    lib.mkdir()
    (lib / "knowledge_store.py").write_text(
        "CLAUSE = \"scope_kind = 'project'\"\n"
        "def scope_filter_clauses(project, query):\n"
        "    return \"scope_kind = 'project'\"\n",
        encoding="utf-8",
    )
    errors = inv.check_knowledge_scope_sql(tmp_path)
    assert len(errors) == 1
    assert errors[0].startswith("lib/knowledge_store.py:1:")


def test_knowledge_scope_sql_lint_ignores_spacing(tmp_path: Path) -> None:
    errors = _scope_sql_repo(
        tmp_path,
        "def _build_candidate_query(project, query):\n"
        "    branches = [\"(d.project_id = ? AND d.scope_kind='project')\"]\n"
        "    branches.append(\"(d.project_id = ? AND d.scope_kind\\t=  'ticket' AND d.ticket_id = ?)\")\n"
        "    return branches\n",
    )
    assert [err.split(":")[:2] for err in errors] == [
        ["lib/knowledge_retrieval.py", "2"],
        ["lib/knowledge_retrieval.py", "3"],
    ]
    assert all("lib.knowledge_store.scope_filter_clauses" in err for err in errors)


def test_knowledge_scope_sql_lint_catches_a_branch_appended_to_the_helper(tmp_path: Path) -> None:
    errors = _scope_sql_repo(
        tmp_path,
        "from lib.knowledge_store import scope_filter_clauses\n"
        "def _build_candidate_query(project, query):\n"
        "    clauses = [expr for expr, _ in scope_filter_clauses(project, query)]\n"
        "    if query.include_global:\n"
        "        clauses.append(\"(d.project_id IS NULL AND d.scope_kind = 'global')\")\n"
        "    return clauses\n",
    )
    assert [err.split(":")[:2] for err in errors] == [["lib/knowledge_retrieval.py", "5"]]


def test_knowledge_scope_sql_lint_requires_the_helper(tmp_path: Path) -> None:
    lib = tmp_path / "lib"
    lib.mkdir()
    (lib / "knowledge_store.py").write_text(
        "def _build_read_query(project, query):\n"
        "    return \"project_id = ? AND scope_kind ='project'\"\n",
        encoding="utf-8",
    )
    errors = inv.check_knowledge_scope_sql(tmp_path)
    assert errors[0].startswith("lib/knowledge_store.py:2:")
    assert errors[-1] == (
        "lib/knowledge_store.py: define `scope_filter_clauses` here; "
        "store reads and retrieval indexes both call it"
    )


def test_read_and_retrieval_queries_share_scope_clauses() -> None:
    from lib.knowledge_claims import ClaimResolutionQuery
    from lib.knowledge_retrieval import _build_candidate_query
    from lib.knowledge_store import _build_read_query, scope_filter_clauses

    query = ClaimResolutionQuery(
        requester_repo="acme/web",
        ticket_id="12",
        subsystems=("lib/a",),
        initiative_id="init",
        owner_id="maxharris1",
        include_global=True,
    )
    bare = scope_filter_clauses("proj-alpha", query)
    qualified = scope_filter_clauses("proj-alpha", query, qualifier="d")
    assert [params for _expr, params in qualified] == [params for _expr, params in bare]
    read_sql, read_params = _build_read_query("proj-alpha", query)
    assert read_params == tuple(param for _expr, params in bare for param in params)
    for expr, _params in bare:
        assert expr in read_sql
    candidate_sql, candidate_params = _build_candidate_query('"fact"', "proj-alpha", "acme/web", query)
    assert candidate_params == ('"fact"', "acme/web", *read_params)
    for expr, _params in qualified:
        assert f"({expr})" in candidate_sql


def test_harness_list_owner_holds_for_repo() -> None:
    assert inv.check_harness_list_owner(ROOT) == []


def test_harness_list_owner_catches_a_copied_tuple(tmp_path: Path) -> None:
    lib = tmp_path / "lib"
    lib.mkdir()
    (lib / "schema.py").write_text('HARNESSES = ("claude", "codex", "cursor", "gemini")\n')
    for rel in (
        "dashboard.py",
        "dashboard_telemetry.py",
        "dashboard_usage.py",
        "role_router.py",
    ):
        (lib / rel).write_text('from lib.schema import HARNESSES\n')
    (lib / "dashboard.py").write_text(
        'from lib.schema import HARNESSES\nHARNESSES = ("claude", "codex", "cursor", "gemini")\n'
    )
    deploy = tmp_path / "deploy"
    deploy.mkdir()
    (deploy / "factory-dashboard-http.py").write_text(
        'ACCOUNT_HARNESSES = ("claude", "codex", "cursor", "gemini", "external")\n'
        'ROUTING_KNOWN_HARNESSES = ("claude", "codex", "cursor", "gemini")\n'
    )
    errors = inv.check_harness_list_owner(tmp_path)
    assert any("lib/dashboard.py" in error and "import HARNESSES from lib.schema" in error for error in errors)


def test_harness_list_owner_catches_a_drifted_server_copy(tmp_path: Path) -> None:
    lib = tmp_path / "lib"
    lib.mkdir()
    (lib / "schema.py").write_text('HARNESSES = ("claude", "codex", "cursor", "gemini")\n')
    for rel in (
        "dashboard.py",
        "dashboard_telemetry.py",
        "dashboard_usage.py",
        "role_router.py",
    ):
        (lib / rel).write_text("from lib.schema import HARNESSES\n")
    deploy = tmp_path / "deploy"
    deploy.mkdir()
    (deploy / "factory-dashboard-http.py").write_text(
        'ACCOUNT_HARNESSES = ("claude", "codex", "cursor", "gemini", "external")\n'
        'ROUTING_KNOWN_HARNESSES = ("claude", "codex", "cursor")\n'
    )
    errors = inv.check_harness_list_owner(tmp_path)
    assert any("ROUTING_KNOWN_HARNESSES drifted from lib.schema.HARNESSES" in error for error in errors)


def test_private_import_ratchet_counts_cross_module_private_names(tmp_path: Path) -> None:
    pkg = tmp_path / "lib" / "pkg"
    pkg.mkdir(parents=True)
    (tmp_path / "bin").mkdir()
    (tmp_path / "lib" / "a.py").write_text("from lib.b import _one, _two, public\n", encoding="utf-8")
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "c.py").write_text("from ._d import _three\nfrom lib.pkg.c import _self\nfrom os import _exit\n", encoding="utf-8")
    (tmp_path / "bin" / "tool").write_text("#!/usr/bin/env python3\nfrom lib.a import _four\n", encoding="utf-8")
    assert inv.check_private_import_ratchet(tmp_path, baseline=4) == []
    errors = inv.check_private_import_ratchet(tmp_path, baseline=3)
    assert len(errors) == 1
    assert "4" in errors[0] and "baseline 3" in errors[0]
