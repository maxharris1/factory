"""Rehearse the reviewer pilot offline on a disposable synthetic fixture with local Claude and Codex doubles.

Nothing here reaches a provider, tracker or live queue, and nothing it reports counts as live readiness.
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
from collections import Counter
from collections.abc import Callable, Iterator, Sequence
from contextlib import closing, contextmanager
from dataclasses import dataclass, replace
from pathlib import Path

if __name__ == "__main__":
    sys.dont_write_bytecode = True
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from lib import epoch, review_worker, reviewer_pilot
from lib.experiment_shadow import ModelDescriptor
from lib.experiment_spec import UNPINNED_VERSION_TOKENS, AssignmentSubject
from lib.reviewer_trial import Assessment, ReviewAdapter, ReviewRequest
from scripts.route_trial_report import parse_spec

PROJECT = "maxharris1/factory"
MODELS = {"claude": "claude-opus-4-6", "codex": "gpt-5"}
MAX_COST_USD = 0.5
SALT = "rehearsal-14"
BEFORE, START, AFTER = "2026-12-01T11:59:00Z", "2026-12-01T12:00:00Z", "2026-12-01T12:01:00Z"
TICKETS = {"7": ("billing", "codex"), "8": ("billing", "codex"), "9": ("cart", "claude"),
           "10": ("calibration-control", "codex")}
CALIBRATION = ("10",)
_GIT_ENV = {"GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull, "GIT_AUTHOR_NAME": "Rehearsal",
            "GIT_AUTHOR_EMAIL": "rehearsal@example.org", "GIT_COMMITTER_NAME": "Rehearsal",
            "GIT_COMMITTER_EMAIL": "rehearsal@example.org", "GIT_AUTHOR_DATE": "2026-11-30T12:00:00Z",
            "GIT_COMMITTER_DATE": "2026-11-30T12:00:00Z"}

_DOUBLE = r"""
import json, os, sys
config, args = json.loads(sys.argv[1]), sys.argv[2:]
if "--help" in args:
    print(config["help"])
    sys.exit(0)
prompt = sys.stdin.read()
if not prompt.startswith(config["header"]):
    sys.exit("prompt is not the worker prompt")
model = args[args.index("--model" if "--model" in args else "-m") + 1]
disposition = {"verdict": config["verdict"], "summary": "local double", "findings": []}
if config["harness"] == "claude":
    schema = json.loads(args[args.index("--json-schema") + 1])
    if schema["properties"]["verdict"]["enum"] != ["approve", "block"] or args[args.index("--tools") + 1] != "":
        sys.exit("claude argv breaks the review contract")
    events = [{"type": "system", "subtype": "init", "model": model, "tools": []},
              {"type": "result", "subtype": "success", "is_error": False, "structured_output": disposition,
               "usage": {"input_tokens": len(prompt), "output_tokens": 1}, "total_cost_usd": 0.1}]
else:
    with open(args[args.index("--output-schema") + 1], encoding="utf-8") as stream:
        schema = json.load(stream)
    if schema["required"] != ["verdict", "summary", "findings"] or args[args.index("-s") + 1] != "read-only":
        sys.exit("codex argv breaks the review contract")
    if os.path.realpath(args[args.index("-C") + 1]) != os.path.realpath(os.getcwd()):
        sys.exit("codex ran outside its scratch directory")
    events = [{"type": "turn.started", "model": model},
              {"type": "item.completed", "item": {"type": "agent_message", "text": json.dumps(disposition)}},
              {"type": "turn.completed", "usage": {"input_tokens": len(prompt), "cached_input_tokens": 0,
                                                   "output_tokens": 1}}]
print("\n".join(json.dumps(event) for event in events))
"""


def double_command(harness: str, verdict: str = "approve") -> tuple[str, ...]:
    """A worker command that runs the deterministic local double in place of the provider CLI."""
    config = {"harness": harness, "verdict": verdict, "header": review_worker.build_review_prompt(""),
              "help": " ".join(review_worker.REQUIRED_FLAGS[harness].values())}
    return (sys.executable, "-I", "-S", "-c", _DOUBLE, json.dumps(config, sort_keys=True))


def local_double(harness: str, verdict: str = "approve") -> ReviewAdapter:
    """A ReviewAdapter running review_worker's prompt, env, argv, schema and stream parser around the double."""
    command = double_command(harness, verdict)

    def review(request: ReviewRequest) -> Assessment:
        with tempfile.TemporaryDirectory(prefix="rehearsal-worker-") as scratch:
            cwd, tmp = Path(scratch, "cwd"), Path(scratch, "tmp")
            cwd.mkdir(0o700)
            tmp.mkdir(0o700)
            env = review_worker.build_worker_env(harness, tmp, base_env={})
            if harness == "claude":
                argv = review_worker.build_claude_argv(command, request.model_id, request.max_cost_usd)
            else:
                schema = Path(scratch, "schema.json")
                schema.write_text(json.dumps(review_worker.REVIEW_RESPONSE_SCHEMA, sort_keys=True), encoding="utf-8")
                argv = review_worker.build_codex_argv(command, request.model_id, cwd, schema, request.max_cost_usd)
            stdout = subprocess.run(
                argv, input=review_worker.build_review_prompt(request.payload).encode(), cwd=cwd, env=env,
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=30, check=True,
            ).stdout
        parse = review_worker.parse_claude_stream if harness == "claude" else review_worker.parse_codex_stream
        disposition, usage, _, cost_usd, _ = parse(stdout, request.model_id)
        return Assessment(request.model_id, disposition.verdict, cost_usd=cost_usd, usage=usage)

    return ReviewAdapter(harness, ModelDescriptor(MODELS[harness]), review, max_cost_usd=MAX_COST_USD,
                         reviewed=True, isolated=True)


def _pin(route: str) -> dict:
    return {"route": route, "model_version": "rehearsal-m1", "prompt_version": "rehearsal-p1",
            "pinned_since": "2026-10-01"}


def _spec() -> dict:
    artifact = {"name": "reviewer-route", "version": "v1", "ref": "config/orch.yml@rehearsal", "sha256": "a" * 64}
    return {
        "project": PROJECT, "role": "reviewer", "risk": "low", "work_type": "feature",
        "decision_date": "2027-03-01", "minimum_gain": 0.1, "independent_units": 30, "maturity_days": 7,
        "max_interval_width": 0.5, "min_version_age_days": 14,
        "safety": {"max_escape_rate": 0.0, "max_material_misses": 0},
        "rollback": {"target": f"codex/{MODELS['codex']}", "procedure": "route every reviewer job to the incumbent"},
        "incumbent": _pin(f"codex/{MODELS['codex']}"),
        "challengers": [{**_pin(f"claude/{MODELS['claude']}"), "tier": "established"}],
        "salt": "rehearsal", "simulation_units": 1000,
        "shadow_experiment": {
            "schema_version": 1, "experiment_id": "reviewer-pilot-rehearsal", "mode": "shadow",
            "description": "Offline synthetic rehearsal of the Claude and Codex reviewer comparison.",
            "baseline": artifact, "treatment": {**artifact, "version": "v2", "sha256": "b" * 64},
            "eligibility": {"include_repos": [PROJECT], "exclude_repos": [], "risks": ["low"],
                            "ticket_types": ["feature"], "harnesses": ["claude", "codex", "gemini"],
                            "roles": ["builder"]},
            "allocation_unit": "initiative",
            "sample_rule": {"sample_rate": 0.2, "treatment_share": 0.5, "salt": SALT, "min_units_per_arm": 10},
            "primary_outcome": {"metric": "first_review_approval_rate", "direction": "higher",
                                "minimum_effect": 0.05, "maturity_window_hours": 72, "unit": "rate"},
            "safety_metrics": [{"metric": "escaped_defect_rate", "comparator": "max_increase", "threshold": 0.0,
                                "required": True}],
            "limits": {"max_units": 40, "max_duration_days": 14, "max_budget_usd": 25.0, "max_shadow_samples": 100},
            "stop_conditions": [{"name": "escaped-defect", "metric": "escaped_defect_rate", "comparator": "gt",
                                 "threshold": 0.02, "action": "rollback"}],
            "rollback": {"target": artifact, "procedure": "Set mode to off and restore the baseline route."},
        },
    }


@dataclass(frozen=True)
class Fixture:
    root: Path
    base: str
    head: str
    repair: str

    @property
    def checkout(self) -> Path:
        return self.root / "checkout"

    @property
    def private(self) -> Path:
        return self.root / "pilot"

    def inputs(self) -> dict:
        return dict(
            spec=parse_spec(_spec()), db=self.root / "snapshot.db", history=self.root / "history.jsonl",
            checkout=self.checkout, max_cost_usd=MAX_COST_USD,
            calibration=tuple(AssignmentSubject(PROJECT, ticket) for ticket in CALIBRATION),
        )

    def git(self, *args: str) -> str:
        return subprocess.run(["git", "-C", str(self.checkout), *args], check=True, capture_output=True,
                              text=True, env=_git_env()).stdout


def _git_env() -> dict[str, str]:
    return {**{k: v for k, v in os.environ.items() if not k.startswith("GIT_")}, **_GIT_ENV}


@contextmanager
def _isolated_git() -> Iterator[None]:
    """Keep the caller's Git environment and config from steering the cohort's reads of the fixture."""
    saved = os.environ.copy()
    os.environ.clear()
    os.environ.update(_git_env())
    try:
        yield
    finally:
        os.environ.clear()
        os.environ.update(saved)


def build_fixture(root: Path) -> Fixture:
    """Write the disposable checkout, snapshot and history under root."""
    (root / "checkout").mkdir(mode=0o700, parents=True)
    fixture = Fixture(root, "", "", "")
    fixture.git("init", "-q")
    fixture.git("remote", "add", "origin", f"https://github.com/{PROJECT}.git")

    def commit(text: str) -> str:
        (fixture.checkout / "price").write_text(text + "\n", encoding="utf-8")
        fixture.git("add", "price")
        fixture.git("commit", "-qm", text)
        return fixture.git("rev-parse", "HEAD").strip()

    base, ready, head, repair = map(commit, ["base", "stale", "reviewed", "repair"])
    records = []
    with closing(sqlite3.connect(root / "snapshot.db")) as db, db:
        db.executescript("""
            CREATE TABLE jobs (id TEXT PRIMARY KEY, repo, ticket_id, action, created_at, head, attempt, recipient,
                               detail);
            CREATE TABLE job_exposure (job_id TEXT PRIMARY KEY, recorded_at, harness, model);
            CREATE TABLE job_telemetry (job_id TEXT PRIMARY KEY, harness);
        """)
        for ticket, (initiative, primary) in TICKETS.items():
            for action, at, revision, attempt, harness in [
                ("build", epoch.read(BEFORE), None, 1, "gemini"), ("review", epoch.read(START), head, 1, primary),
                ("review", epoch.read(AFTER), repair, 2, "codex"),
            ]:
                job = f"{ticket}-{action}-{attempt}"
                detail = {"ticket_type": "feature"} if action == "build" else {"risk": "low", "round": "1/2"}
                db.execute("INSERT INTO jobs VALUES (?, ?, ?, ?, ?, ?, ?, 'claude', ?)",
                           (job, PROJECT, ticket, action, at, revision, attempt, json.dumps(detail)))
                db.execute("INSERT INTO job_exposure VALUES (?, ?, ?, ?)", (job, at, harness, f"{harness}-original"))
            records.append({
                "work": f"{PROJECT}#{ticket}", "opted_in": True, "private": False, "initiative_id": initiative,
                "requirements": {"ticket": f"Price item {ticket}", "criteria": ["Add tax"], "recorded_at": BEFORE},
                "events": [
                    {"kind": "ready", "head": ready, "recorded_at": BEFORE},
                    {"kind": "proof", "head": ready, "recorded_at": BEFORE, "text": "stale proof"},
                    {"kind": "proof", "head": head, "recorded_at": BEFORE, "text": "pytest"},
                    {"kind": "check", "head": head, "recorded_at": START, "text": "green"},
                    {"kind": "review-start", "head": head, "base": base, "recorded_at": START},
                ],
            })
    (root / "history.jsonl").write_text("".join(json.dumps(row) + "\n" for row in records), encoding="utf-8")
    return replace(fixture, base=base, head=head, repair=repair)


def _observed(adapter: ReviewAdapter, requests: list[tuple[str, str]]) -> ReviewAdapter:
    def review(request: ReviewRequest) -> Assessment:
        requests.append((adapter.harness, request.payload))
        return adapter.review(request)

    return replace(adapter, review=review)


def local_doubles(fixture: Fixture) -> tuple[ReviewAdapter, ...]:
    return local_double("claude", "block"), local_double("codex", "approve")


def rehearse(root: Path, *, adapter_factory: Callable[[Fixture], Sequence[ReviewAdapter]] = local_doubles) -> dict:
    with _isolated_git():
        return _rehearse(root, adapter_factory)


def _rehearse(root: Path, adapter_factory: Callable[[Fixture], Sequence[ReviewAdapter]]) -> dict:
    fixture = build_fixture(root)
    inputs = fixture.inputs()
    plan = reviewer_pilot.preview(**inputs)
    plan.pin(fixture.private)
    pinned = json.loads(plan.canonical)
    summary = plan.summary()

    ledger = fixture.private / "ledger.jsonl"
    header = ledger.read_bytes()
    default = reviewer_pilot.run(**inputs, directory=fixture.private, launch=True, capacity=lambda: True)
    default_reserved = ledger.read_bytes() != header

    requests: list[tuple[str, str]] = []
    adapters = tuple(_observed(adapter, requests) for adapter in adapter_factory(fixture))
    result = reviewer_pilot.run(**inputs, directory=fixture.private, adapters=adapters, launch=True,
                                capacity=lambda: True)

    diff = fixture.git("diff", "--full-index", fixture.base, fixture.head)
    payloads = [json.loads(payload) for _, payload in requests]
    routes = [pinned["spec"]["incumbent"], *pinned["spec"]["challengers"]]
    calls = Counter(harness for harness, _ in requests)
    selected = summary["selected"]
    controls = {
        "one_comparison_per_unit": selected == 2 and len({b["allocation_sha256"] for b in pinned["bindings"].values()})
        == selected and sorted(row["reason"] for row in summary["exclusions"]) == ["calibration", "sibling-allocation"],
        "primaries_cover_both_paths": sorted(b["primary_harness"] for b in pinned["bindings"].values())
        == ["claude", "codex"],
        "pre_fix_patch": len(payloads) == selected and all(
            (p["base"], p["head"], p["diff"]) == (fixture.base, fixture.head, diff) for p in payloads),
        "versions_pinned": all(
            route[key].lower() not in UNPINNED_VERSION_TOKENS for route in routes
            for key in ("model_version", "prompt_version")),
        "default_enables_no_adapter": default["skips"].get("isolation_required") == selected
        and default["completed"] == 0 and not default_reserved,
        "both_adapter_paths": calls == Counter(claude=1, codex=1) and result["completed"] == selected
        and result["failed"] == result["incomplete"] == 0,
    }
    failures = sorted(name for name, passed in controls.items() if not passed)
    return {
        "schema_version": 1, "simulated": True, "source": "offline-synthetic-rehearsal",
        "live_readiness": False, "applied": False, "gate_effect": "none",
        "status": "failed" if failures else "passed", "failure_reasons": failures,
        "plan_sha256": plan.sha256, "worker_prompt_sha256": pinned["worker_prompt_sha256"],
        "pins": {route["route"]: {k: route[k] for k in ("model_version", "prompt_version")} for route in routes},
        "controls": controls,
        "counts": {
            "eligible": summary["eligible"], "selected": selected, "excluded": summary["excluded"],
            "completed": result["completed"], "failed": result["failed"], "incomplete": result["incomplete"],
            "adapter_calls": dict(sorted(calls.items())),
        },
        "exclusions": sorted(row["reason"] for row in summary["exclusions"]),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Rehearse the reviewer pilot offline with local adapter doubles.")
    parser.add_argument("action", choices=["run"])
    parser.add_argument("--format", choices=["json"], default="json")
    parser.parse_args(argv)
    with tempfile.TemporaryDirectory(prefix="reviewer-pilot-rehearsal-") as root:
        os.chmod(root, 0o700)
        report = rehearse(Path(root))
    print(json.dumps(report, sort_keys=True, indent=2))
    return 0 if report["status"] == "passed" else 1


if __name__ == "__main__":
    raise SystemExit(main())
