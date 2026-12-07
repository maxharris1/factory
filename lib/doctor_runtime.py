"""orch doctor-runtime, kept free of PyYAML and markdown-it-py so bin/orch can run it before importing lib.cli."""

from __future__ import annotations

import argparse
import importlib
import os
import shutil
import sqlite3
import sys
from pathlib import Path

from lib.remote import REQUIRED_PYTHON_MODULES


DB_ENV = "ORCH_DB"


def doctor_runtime(argv: list[str]) -> int:
    argparse.ArgumentParser(prog="orch doctor-runtime").parse_args(argv)
    errors: list[str] = []
    for module, package in REQUIRED_PYTHON_MODULES.items():
        try:
            importlib.import_module(module)
        except Exception:
            errors.append(f"{package} ({module}) is not importable under {sys.executable}")
    expected_orch = Path.home() / ".local/bin/orch"
    orch = shutil.which("orch")
    if orch is None:
        errors.append("orch is not on PATH")
    elif Path(orch).resolve() != expected_orch.resolve():
        errors.append(f"orch on PATH is not {expected_orch}")
    configured = os.environ.get(DB_ENV)
    if not configured:
        errors.append(f"{DB_ENV} is not set")
    else:
        database = Path(configured)
        if not database.is_file():
            errors.append(f"{DB_ENV} database does not exist")
        else:
            try:
                with sqlite3.connect(database) as connection:
                    connection.execute("SELECT 1").fetchone()
                    tables = {
                        str(row[0])
                        for row in connection.execute(
                            "SELECT name FROM sqlite_master WHERE type = 'table'"
                        )
                    }
                    if not {"jobs", "handled_comments"} <= tables:
                        errors.append(
                            f"{DB_ENV} database is missing runtime tables"
                        )
            except sqlite3.Error:
                errors.append(f"{DB_ENV} database is not valid SQLite")
    for error in errors:
        print(f"orch doctor-runtime: {error}", file=sys.stderr)
    if errors:
        return 1
    print("ok")
    return 0
