#!/usr/bin/env python3
"""Export the state transitions TLC reaches in model/Orchestrator.tla as JSON."""

import argparse
import difflib
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SPEC = ROOT / "model" / "Orchestrator.tla"
CONFIG = "model/OrchestratorAll.cfg"
TRANSITION = re.compile(r'^<<"TRANSITION",\s*"([^"]+)",\s*"([^"]+)">>$')

# TLC evaluates an ACTION_CONSTRAINT on every generated step, including steps
# into states it has already seen, so each edge is printed by at least one worker.
WRAPPER_TLA = """---- MODULE TransitionExport ----
EXTENDS Orchestrator, TLC
ASSUME TLCSet(1, {})
RecordTransition ==
  IF state = state' \\/ <<state, state'>> \\in TLCGet(1) THEN TRUE
  ELSE /\\ TLCSet(1, TLCEval(TLCGet(1) \\cup {<<state, state'>>}))
       /\\ PrintT(<<"TRANSITION", state, state'>>)
====
"""

WRAPPER_CFG = """SPECIFICATION Spec
CONSTANTS
  AllowPostMerge = TRUE
  Omit = {}
ACTION_CONSTRAINT RecordTransition
CHECK_DEADLOCK FALSE
"""


class ExportError(Exception):
    pass


def parse_states(text: str) -> list[str]:
    block = re.search(r"^States\s*==\s*\{(.*?)\}", text, re.MULTILINE | re.DOTALL)
    if not block:
        raise ExportError("States == { ... } not found in the spec")
    body = re.sub(r"\\\*.*", "", block.group(1))
    states = sorted(set(re.findall(r'"([^"]+)"', body)))
    if not states:
        raise ExportError("States is empty in the spec")
    return states


def tla2tools(arg: str | None) -> str:
    jar = arg or os.environ.get("TLA2TOOLS")
    if jar:
        return jar
    cache = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache")
    default = cache / "factory-tlc" / "tla2tools-1.7.4.jar"
    if not default.is_file():
        raise ExportError(f"{default} not found; run bash model/check.sh or set TLA2TOOLS")
    return str(default)


def run_tlc(jar: str) -> str:
    with tempfile.TemporaryDirectory(prefix="export-transitions-") as scratch:
        work = Path(scratch)
        (work / "java-tmp").mkdir()
        (work / "TransitionExport.tla").write_text(WRAPPER_TLA, encoding="utf-8")
        cfg = work / "TransitionExport.cfg"
        cfg.write_text(WRAPPER_CFG, encoding="utf-8")
        cmd = [
            os.environ.get("JAVA") or "java",
            f"-Djava.io.tmpdir={work / 'java-tmp'}",
            f"-DTLA-Library={SPEC.parent}",
            "-cp",
            jar,
            "tlc2.TLC",
            "-workers",
            "auto",
            "-nowarning",
            "-metadir",
            str(work / "meta"),
            "-config",
            str(cfg),
            "TransitionExport",
        ]
        try:
            result = subprocess.run(cmd, cwd=work, capture_output=True, text=True)
        except OSError as e:
            raise ExportError(f"cannot run TLC: {e}") from e
    if result.returncode != 0:
        tail = "\n".join((result.stdout + result.stderr).strip().splitlines()[-30:])
        raise ExportError(f"TLC exited {result.returncode}:\n{tail}")
    return result.stdout


def parse_transitions(output: str, states: list[str]) -> list[list[str]]:
    pairs = {m.groups() for line in output.splitlines() if (m := TRANSITION.match(line.strip()))}
    unknown = sorted({s for pair in pairs for s in pair} - set(states))
    if unknown:
        raise ExportError(f"TLC printed states not in States: {', '.join(unknown)}")
    transitions = sorted([a, b] for a, b in pairs if a != b)
    if not transitions:
        raise ExportError("TLC printed no transitions")
    return transitions


def format_json(states: list[str], transitions: list[list[str]]) -> str:
    def rows(items: list[str]) -> str:
        return ",\n".join(f"    {item}" for item in items)

    return (
        "{\n"
        f'  "source": "model/Orchestrator.tla",\n'
        f'  "config": "{CONFIG}",\n'
        f'  "states": [\n{rows([json.dumps(s) for s in states])}\n  ],\n'
        f'  "transitions": [\n{rows([json.dumps(t) for t in transitions])}\n  ]\n'
        "}\n"
    )


def write_atomic(target: Path, text: str) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile("w", dir=target.parent, delete=False, encoding="utf-8") as f:
        f.write(text)
    try:
        os.replace(f.name, target)
    except OSError:
        os.unlink(f.name)
        raise


def check(target: Path, expected: str) -> int:
    if not target.is_file():
        print(f"model/transitions.json is missing ({target}); run bash model/check.sh", file=sys.stderr)
        return 1
    actual = target.read_text(encoding="utf-8")
    if actual == expected:
        return 0
    print("model/transitions.json is stale; run bash model/check.sh", file=sys.stderr)
    diff = difflib.unified_diff(
        actual.splitlines(keepends=True),
        expected.splitlines(keepends=True),
        fromfile=str(target),
        tofile="expected",
    )
    sys.stderr.writelines(diff)
    return 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="fail if the output file is not fresh")
    parser.add_argument("--output", type=Path)
    parser.add_argument("--tla2tools")
    args = parser.parse_args(argv)
    env_output = os.environ.get("TRANSITIONS_JSON")
    target = args.output or (Path(env_output) if env_output else ROOT / "model" / "transitions.json")
    try:
        states = parse_states(SPEC.read_text(encoding="utf-8"))
        transitions = parse_transitions(run_tlc(tla2tools(args.tla2tools)), states)
    except (ExportError, OSError) as e:
        print(f"export_transitions: {e}", file=sys.stderr)
        return 1
    expected = format_json(states, transitions)
    if args.check:
        return check(target, expected)
    write_atomic(target, expected)
    return 0


if __name__ == "__main__":
    sys.exit(main())
