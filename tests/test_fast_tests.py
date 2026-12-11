import subprocess
import sys
from pathlib import Path

from lib.factory_md import load_factory_md
from tests.conftest import FAST_TEST_FILES

ROOT = Path(__file__).resolve().parents[1]


def _collected(*args: str) -> list[str]:
    result = subprocess.run(
        [sys.executable, "-m", "pytest", "--collect-only", "-q", "-p", "no:cacheprovider", *args],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    return [line for line in result.stdout.splitlines() if "::" in line]


def test_every_fast_test_file_exists() -> None:
    missing = sorted(name for name in FAST_TEST_FILES if not (ROOT / "tests" / name).is_file())
    assert missing == []


def test_fast_selects_the_listed_files_and_no_other() -> None:
    collected = _collected(
        "-m", "fast",
        "tests/test_spec_approved_ready.py",
        "tests/golden/test_shell_golden.py",
        "tests/test_pr_title.py",
    )
    assert collected, "a listed file has fast tests"
    prefixes = ("tests/test_spec_approved_ready.py::", "tests/golden/test_shell_golden.py::")
    assert all(node.startswith(prefixes) for node in collected)
    assert any(node.startswith("tests/golden/test_shell_golden.py::") for node in collected)


def test_pre_ready_runs_the_fast_tests_alongside_the_eval_report_check() -> None:
    config, findings = load_factory_md(ROOT / "factory.md")
    assert config is not None and config.pre_ready is not None, findings
    command = config.pre_ready.command
    assert "scripts/check_invariants.py --check-prose" in command
    assert "tests/test_eval_report.py" in command
    assert '"$ORCH_PYTHON" scripts/run_fast_tests.py' in command


def test_run_fast_tests_script_collects_only_fast_test_files() -> None:
    result = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "run_fast_tests.py"), "--collect-only"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    collected = [line for line in result.stdout.splitlines() if "::" in line]
    assert collected
    files = {line.split("::", 1)[0] for line in collected}
    assert files == {f"tests/{name}" for name in FAST_TEST_FILES}
