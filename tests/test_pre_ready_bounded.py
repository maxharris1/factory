"""A head check's output, processes and wait are bounded, whatever it starts."""

from __future__ import annotations

import os
import shlex
import subprocess
import sys
import time
from pathlib import Path

import pytest

from lib.factory_md import CheckCommand
from lib.pre_ready import run
from lib.process_tree import ProcessesUnknown, processes
from tests.test_pre_ready import checkout


def _gone(pid_file: Path) -> bool:
    return int(pid_file.read_text()) not in processes(None)


def test_a_child_that_keeps_the_pipe_does_not_fail_a_good_check(tmp_path: Path) -> None:
    repo, head = checkout(tmp_path)

    started = time.monotonic()
    result = run(CheckCommand("echo fine; (sleep 8 &); exit 0", 3), repo, head, dict(os.environ))

    assert (result.outcome, result.reason, result.tail) == ("passed", "exit 0", "fine")
    assert time.monotonic() - started < 3


@pytest.mark.skipif(not os.path.isdir("/proc/self"), reason="marks are read from /proc")
def test_a_child_in_its_own_session_is_ended(tmp_path: Path) -> None:
    repo, head = checkout(tmp_path)
    pid_file = tmp_path / "child.pid"
    command = f"setsid sh -c 'echo $$ > {pid_file}; exec sleep 8' & while [ ! -s {pid_file} ]; do sleep 0.05; done; exit 0"

    result = run(CheckCommand(command, 3), repo, head, dict(os.environ))

    assert result.passed
    assert _gone(pid_file)


def test_a_child_that_drops_the_mark_is_ended_through_the_process_tree(tmp_path: Path) -> None:
    repo, head = checkout(tmp_path)
    pid_file = tmp_path / "child.pid"
    command = f"env -i setsid sh -c 'echo $$ > {pid_file}; exec /bin/sleep 8' & sleep 1.5; exit 0"

    result = run(CheckCommand(command, 5), repo, head, dict(os.environ))

    assert result.passed
    assert _gone(pid_file)


def test_endless_output_ends_at_50_mb(tmp_path: Path) -> None:
    repo, head = checkout(tmp_path)
    # Its own process, so the peak is this check's and no earlier test's.
    script = (
        "import os, resource, sys\n"
        "from pathlib import Path\n"
        "from lib.factory_md import CheckCommand\n"
        "from lib.pre_ready import run\n"
        "before = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss\n"
        "result = run(CheckCommand('yes', 4), Path(sys.argv[1]), sys.argv[2], dict(os.environ))\n"
        "print(result.outcome, result.reason, sep='|')\n"
        "print(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss - before)\n"
    )

    done = subprocess.run(
        [sys.executable, "-c", script, str(repo), head],
        cwd=Path(__file__).resolve().parents[1], capture_output=True, text=True, check=True, timeout=60,
    )

    verdict, grown = done.stdout.splitlines()
    unit = 1024 if sys.platform == "darwin" else 1
    assert verdict == "failed|output above 50 MB"
    assert int(grown) / unit < 100 * 1024


def test_the_tail_never_starts_inside_a_key(tmp_path: Path) -> None:
    repo, head = checkout(tmp_path)
    secret = tmp_path / "output.txt"
    # The kept bytes begin in the middle of the token's line.
    secret.write_text("start\nGITHUB_TOKEN=ghp_" + "Zq" * 9000 + "\nend\n", encoding="utf-8")

    result = run(CheckCommand(f"cat {shlex.quote(str(secret))}; exit 1", 10), repo, head, dict(os.environ))

    assert "Zq" not in result.tail
    assert result.tail.startswith("[pre_ready output cut to its last ")
    assert result.tail.endswith("\nend")


def test_a_neighbour_process_survives(tmp_path: Path) -> None:
    repo, head = checkout(tmp_path)
    neighbour = subprocess.Popen(["sleep", "30"], start_new_session=True)
    try:
        assert run(CheckCommand("(sleep 8 &); exit 0", 3), repo, head, dict(os.environ)).passed
        assert neighbour.poll() is None
    finally:
        neighbour.kill()
        neighbour.wait()


def test_the_outer_runs_tag_stays_beside_the_checks_own(tmp_path: Path) -> None:
    repo, head = checkout(tmp_path)

    result = run(
        CheckCommand('echo "$ORCH_RUN_TAG ${#ORCH_CHECK_TAG}"', 10),
        repo, head, {**os.environ, "ORCH_RUN_TAG": "outer"},
    )

    assert result.tail == "outer 32"


def test_an_unreadable_process_list_keeps_the_result(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, head = checkout(tmp_path)

    def denied(tag: str | None, *, tag_env: str) -> dict[int, object]:
        raise ProcessesUnknown("cannot list processes")

    monkeypatch.setattr("lib.pre_ready.processes", denied)

    assert run(CheckCommand("true", 10), repo, head, dict(os.environ)).passed
    assert capsys.readouterr().err.count("cannot list processes") == 1


def test_a_command_that_reopens_its_output_keeps_a_readable_tail(tmp_path: Path) -> None:
    repo, head = checkout(tmp_path)

    result = run(
        CheckCommand("seq 1 1000; echo again > /dev/stdout; echo last", 10), repo, head, dict(os.environ)
    )

    assert result.tail == "again\nlast"


def test_the_output_limit_does_not_wait_for_the_process_scan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, head = checkout(tmp_path)
    monkeypatch.setattr("lib.pre_ready.POLL_SECONDS", 8)

    started = time.monotonic()
    result = run(CheckCommand("sleep 0.5; head -c 60000000 /dev/zero; sleep 7", 20), repo, head, dict(os.environ))

    assert (result.outcome, result.reason) == ("failed", "output above 50 MB")
    assert time.monotonic() - started < 5


@pytest.mark.parametrize(
    ("output", "end"),
    [
        ("start\n" + "".join(f"\r{n:05d} of 9000" for n in range(9000)), "08999 of 9000"),
        ("word " * 5000 + "last", "word last"),
        ("word " * 5000 + "last\n", "word last"),
    ],
)
def test_a_tail_without_a_newline_keeps_its_end(tmp_path: Path, output: str, end: str) -> None:
    repo, head = checkout(tmp_path)
    written = tmp_path / "output.txt"
    written.write_text(output, encoding="utf-8", newline="")

    result = run(CheckCommand(f"cat {shlex.quote(str(written))}; exit 1", 10), repo, head, dict(os.environ))

    assert result.tail.startswith("[pre_ready output cut to its last ")
    assert result.tail.endswith(end)


@pytest.mark.parametrize("end", ["", "\n", "\r"])
def test_a_tail_that_is_all_one_word_is_only_the_marker(tmp_path: Path, end: str) -> None:
    repo, head = checkout(tmp_path)
    written = tmp_path / "output.txt"
    written.write_text("ghp_" + "Zq" * 9000 + end, encoding="utf-8", newline="")

    result = run(CheckCommand(f"cat {shlex.quote(str(written))}; exit 1", 10), repo, head, dict(os.environ))

    assert "Zq" not in result.tail
    assert result.tail.startswith("[pre_ready output cut to its last ")
