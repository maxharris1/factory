"""The process-listing helpers under a sandbox that denies exec of `ps` (#5121)."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

from tests import child_reaper, procs


class _AbsentProc(Path):
    def is_dir(self) -> bool:
        return False


def _denied(*args, **kwargs):
    raise PermissionError(1, "Operation not permitted", "ps")


def test_table_is_empty_when_ps_is_denied(monkeypatch):
    monkeypatch.setattr(child_reaper, "PROC", _AbsentProc(child_reaper.PROC))
    monkeypatch.setattr(subprocess, "run", _denied)

    assert child_reaper._table() == {}


def test_processes_are_empty_when_ps_is_denied(monkeypatch):
    monkeypatch.setattr(subprocess, "run", _denied)

    assert procs.processes() == []


def test_processes_still_fail_on_a_ps_error(monkeypatch):
    false = shutil.which("false", path=procs.SYSTEM_PATH)
    monkeypatch.setattr(shutil, "which", lambda *args, **kwargs: false)

    with pytest.raises(subprocess.CalledProcessError):
        procs.processes()
