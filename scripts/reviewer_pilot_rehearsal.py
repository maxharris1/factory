"""Rehearse the reviewer pilot offline on a disposable synthetic fixture with local Claude and Codex doubles.

Nothing here reaches a provider, tracker or live queue, and nothing it reports counts as live readiness.
"""
from __future__ import annotations

import argparse
import json
import ntpath
import os
import posixpath
import re
import sqlite3
import subprocess
import sys
import tempfile
from collections import Counter
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import closing, contextmanager
from dataclasses import dataclass, replace
from pathlib import Path

if __name__ == "__main__":
    sys.dont_write_bytecode = True
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from lib import epoch, redact, review_worker, reviewer_pilot
from lib.experiment_shadow import ModelDescriptor
from lib.experiment_spec import UNPINNED_VERSION_TOKENS, AssignmentSubject
from lib.reviewer_trial import Assessment, ReviewAdapter, ReviewRequest
from scripts import reviewer_pilot_preflight, route_trial_report
from scripts.route_trial_report import parse_spec

PROJECT = "maxharris1/factory"
MODELS = {"claude": "claude-opus-4-6", "codex": "gpt-5"}
MAX_COST_USD = 0.5
SALT = "rehearsal-90"
BEFORE, START, AFTER = "2026-12-01T11:59:00Z", "2026-12-01T12:00:00Z", "2026-12-01T12:01:00Z"
SHIPPED, JUDGED = "2026-12-02T12:00:00Z", "2026-12-03T12:00:00Z"
_DOUBLE_MODES = ("ok", "timeout", "malformed_stream", "empty_stream")
_SIMULATED_MARKERS = {
    "simulated": True, "source": "offline-synthetic-rehearsal",
    "live_readiness": False, "applied": False, "gate_effect": "none",
}
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_SHA256_JSON_FIELD = re.compile(r'("[A-Za-z0-9_]*_sha256"\s*:\s*)"[0-9a-f]{64}"')
_ABS_PATH_RE = re.compile(
    r"(?:^|[\s\"'=:(\[,{;<`])[\\/]"
    r"|(?<![A-Za-z0-9_])[A-Za-z]:[\\/]"
    r"|(?i:file://)|reviewer-pilot-rehearsal-|rehearsal-worker-"
)
_RAW_PAYLOAD_RE = re.compile(r"diff --git |^@@ |Price item \d+|stale proof", re.MULTILINE)
TICKETS = {"7": ("billing", "codex"), "8": ("billing", "codex"), "9": ("cart", "claude"),
           "10": ("calibration-control", "codex")}
BLINDED_RULINGS = {"7": "approve", "8": "approve", "9": "approve", "10": "approve"}
CALIBRATION = ("10",)
_GIT_ENV = {"GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull, "GIT_AUTHOR_NAME": "Rehearsal",
            "GIT_AUTHOR_EMAIL": "rehearsal@example.org", "GIT_COMMITTER_NAME": "Rehearsal",
            "GIT_COMMITTER_EMAIL": "rehearsal@example.org", "GIT_AUTHOR_DATE": "2026-11-30T12:00:00Z",
            "GIT_COMMITTER_DATE": "2026-11-30T12:00:00Z"}

_DOUBLE = r"""
import json, os, sys, time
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
mode = config.get("mode", "ok")
if mode == "timeout":
    time.sleep(5)
elif mode == "empty_stream":
    sys.exit(0)
elif mode == "malformed_stream":
    print('{"type":"system","subtype":"init"\n{malformed')
    sys.exit(0)
print("\n".join(json.dumps(event) for event in events))
"""


def double_command(harness: str, verdict: str = "approve", *, mode: str = "ok") -> tuple[str, ...]:
    """A worker command that runs the deterministic local double in place of the provider CLI."""
    if mode not in _DOUBLE_MODES:
        raise ValueError(f"unsupported local double mode: {mode}")
    config = {"harness": harness, "verdict": verdict, "mode": mode, "header": review_worker.build_review_prompt(""),
              "help": " ".join(review_worker.REQUIRED_FLAGS[harness].values())}
    return (sys.executable, "-I", "-S", "-c", _DOUBLE, json.dumps(config, sort_keys=True))


def local_double(
    harness: str,
    verdict: str = "approve",
    *,
    mode: str = "ok",
    available: bool = True,
    reviewed: bool = True,
    isolated: bool = True,
    timeout: float = 30.0,
) -> ReviewAdapter:
    """A ReviewAdapter running review_worker's prompt, env, argv, schema and stream parser around the double."""
    command = double_command(harness, verdict, mode=mode)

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
            try:
                stdout = subprocess.run(
                    argv, input=review_worker.build_review_prompt(request.payload).encode(), cwd=cwd, env=env,
                    stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=timeout, check=True,
                ).stdout
            except subprocess.TimeoutExpired as exc:
                raise TimeoutError(f"{harness} local double timed out") from exc
        parse = review_worker.parse_claude_stream if harness == "claude" else review_worker.parse_codex_stream
        disposition, usage, _, cost_usd, _ = parse(stdout, request.model_id)
        return Assessment(request.model_id, disposition.verdict, cost_usd=cost_usd, usage=usage)

    return ReviewAdapter(harness, ModelDescriptor(MODELS[harness], available=available), review,
                         max_cost_usd=MAX_COST_USD, reviewed=reviewed, isolated=isolated)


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


def _ledger_events(directory: Path) -> list[dict]:
    return [json.loads(line) for line in (directory / "ledger.jsonl").read_bytes().splitlines()]


def _recorded_verdicts(events: Sequence[dict]) -> list[str]:
    return [
        str(row["record"]["verdict"]) for row in events
        if isinstance(row.get("record"), dict) and row["record"].get("verdict")
    ]


def _blinded_rulings(plan: reviewer_pilot.PilotPlan) -> dict[str, str]:
    return {ticket: BLINDED_RULINGS[ticket] for _, (ticket, _) in plan.primary_by_case.items()}


def _derive_disposition(primary_label: str, ruling: str) -> tuple[str, bool]:
    if primary_label == ruling:
        return "correct", False
    if primary_label == "approve" and ruling == "block":
        return "false-approval", True
    if primary_label == "block" and ruling == "approve":
        return "false-block", False
    raise ValueError(f"unsupported verdict pair: {primary_label!r}, {ruling!r}")


def _synthetic_outcomes(
    fixture: Fixture, plan: reviewer_pilot.PilotPlan, events: Sequence[dict],
) -> tuple[dict, dict[str, tuple[dict, dict]]]:
    secondary = {
        row["case_id"]: row["record"]["verdict"]
        for row in events if row.get("event") == "settle" and isinstance(row.get("record"), dict)
    }
    rulings = _blinded_rulings(plan)
    rows, post_ship, judgments = [], [], {}
    for case_id, (ticket, primary_harness) in sorted(plan.primary_by_case.items(), key=lambda item: int(item[1][0])):
        route = f"{primary_harness}/{MODELS[primary_harness]}"
        scope = {"project": PROJECT, "role": "reviewer", "risk": "low", "task_class": "feature", "work_key": ticket}
        primary_verdict = "revise" if ticket == "8" and secondary.get(case_id) == "approve" else "approve"
        primary_label = "block" if primary_verdict == "revise" else "approve"
        ruling = rulings[ticket]
        disp, material_miss = _derive_disposition(primary_label, ruling)
        rows.extend([
            {**scope, "attempt": 1, "at": START, "assigned_route": route, "status": "assigned",
             "attempt_id": f"a-{ticket}", "model_version": "rehearsal-m1", "prompt_version": "rehearsal-p1",
             "builder_family": "google"},
            {**scope, "attempt": 1, "at": AFTER, "assigned_route": route, "executed_route": route,
             "status": "complete", "cost_usd": 0.1, "first_review_verdict": primary_verdict,
             "reviewed_head": fixture.head},
        ])
        post_ship.append({
            "project": PROJECT, "work_key": ticket, "source": "clean-shipped", "shipped_at": SHIPPED,
            "reviewed_head": fixture.head,
        })
        export_label = {"case_id": case_id, "family": "xai", "blinded": True, "verdict": ruling,
                        "disposition": disp, "material_miss": material_miss}
        judgments[ticket] = (export_label, {**export_label, "judged_at": JUDGED, "reviewed_head": fixture.head})
    return {"rows": rows, "post_ship": post_ship}, judgments


def _check_unavailable_adapter(
    root: Path, inputs: dict, plan: reviewer_pilot.PilotPlan, adapters: Sequence[ReviewAdapter], selected: int,
) -> tuple[bool, dict]:
    directory = root / "neg-unavailable"
    plan.pin(directory)
    ledger = directory / "ledger.jsonl"
    header = ledger.read_bytes()
    unrev_calls: list[tuple[str, str]] = []
    unrev_adapters = tuple(_observed(replace(adapter, reviewed=False), unrev_calls) for adapter in adapters)
    unrev = reviewer_pilot.run(**inputs, directory=directory, adapters=unrev_adapters, launch=True,
                               capacity=lambda: True)
    unrev_reserved = ledger.read_bytes() != header

    unavail_calls: list[tuple[str, str]] = []
    unavail_adapters = tuple(
        _observed(replace(adapter, model=replace(adapter.model, available=False)), unavail_calls)
        for adapter in adapters
    )
    unavail = reviewer_pilot.run(**inputs, directory=directory, adapters=unavail_adapters, launch=True,
                                 capacity=lambda: True)
    events = _ledger_events(directory)
    verdicts = _recorded_verdicts(events)
    event_names = [row["event"] for row in events]
    passed = (
        unrev["skips"].get("isolation_required") == selected
        and not unrev_reserved
        and unavail["skips"].get("model_unavailable") == selected
        and event_names == ["pin", *(["reserve", "release"] * selected)]
        and unrev["completed"] == unavail["completed"] == 0
        and unavail["spent_usd"] == 0.0
        and not unrev_calls and not unavail_calls and not verdicts
    )
    return passed, {
        "outcome": "refused", "reason": "model_unavailable", "isolation_reason": "isolation_required",
        "model_unavailable_skips": unavail["skips"].get("model_unavailable", 0),
        "isolation_required_skips": unrev["skips"].get("isolation_required", 0),
        "ledger_events": event_names, "completed": unrev["completed"] + unavail["completed"],
        "spent_usd": unavail["spent_usd"], "adapter_calls": len(unrev_calls) + len(unavail_calls),
        "recorded_verdicts": len(verdicts), "synthesized_judgment": bool(verdicts),
        "synthesized_approval": "approve" in verdicts,
    }


def _check_changed_inputs(
    root: Path, inputs: dict, plan: reviewer_pilot.PilotPlan, adapters: Sequence[ReviewAdapter],
) -> tuple[bool, dict]:
    calls: list[tuple[str, str]] = []
    observed = tuple(_observed(adapter, calls) for adapter in adapters)

    mutated_history = root / "neg-changed-history.jsonl"
    records = [json.loads(line) for line in inputs["history"].read_text(encoding="utf-8").splitlines()]
    mutated_history.write_text("".join(json.dumps(row) + "\n" for row in records), encoding="utf-8")
    history_inputs = {**inputs, "history": mutated_history}
    dir_history = root / "neg-changed-history"
    reviewer_pilot.preview(**history_inputs).pin(dir_history)
    history_header = (dir_history / "ledger.jsonl").read_bytes()
    records[0]["opted_in"] = False
    mutated_history.write_text("".join(json.dumps(row) + "\n" for row in records), encoding="utf-8")
    history_error = None
    try:
        reviewer_pilot.run(**history_inputs, directory=dir_history, adapters=observed, launch=True,
                           capacity=lambda: True)
    except ValueError as exc:
        if "ledger does not match pinned plan" in str(exc):
            history_error = "ledger_plan_mismatch"
    history_unchanged = (dir_history / "ledger.jsonl").read_bytes() == history_header

    dir_plan = root / "neg-changed-plan"
    plan.pin(dir_plan)
    plan_header = (dir_plan / "ledger.jsonl").read_bytes()
    (dir_plan / "plan.json").write_text("{}\n", encoding="utf-8")
    plan_error = None
    try:
        reviewer_pilot.run(**inputs, directory=dir_plan, adapters=observed, launch=True, capacity=lambda: True)
    except PermissionError as exc:
        if "pilot plan changed" in str(exc):
            plan_error = "pilot_plan_changed"
    plan_unchanged = (dir_plan / "ledger.jsonl").read_bytes() == plan_header

    events = _ledger_events(dir_history) + _ledger_events(dir_plan)
    reservations = sum(row.get("event") == "reserve" for row in events)
    verdicts = _recorded_verdicts(events)
    history_refused = history_error == "ledger_plan_mismatch" and history_unchanged
    plan_refused = plan_error == "pilot_plan_changed" and plan_unchanged
    passed = history_refused and plan_refused and not calls and reservations == 0 and not verdicts
    return passed, {
        "outcome": "refused", "reason": "changed_inputs",
        "history_refused": history_refused, "history_error": history_error,
        "plan_refused": plan_refused, "plan_error": plan_error,
        "adapter_calls": len(calls), "reservations": reservations, "recorded_verdicts": len(verdicts),
        "synthesized_judgment": bool(verdicts), "synthesized_approval": "approve" in verdicts,
    }


def _check_missing_judgment(
    root: Path, fixture: Fixture, inputs: dict, plan: reviewer_pilot.PilotPlan,
    outcomes: dict, judgments: dict[str, tuple[dict, dict]],
) -> tuple[bool, dict]:
    missing_case_id = next(cid for cid, (wk, _) in plan.primary_by_case.items() if wk == "8")
    kept_export = [row for ticket, (row, _) in judgments.items() if ticket != "8"]
    kept_preflight = [row for ticket, (_, row) in judgments.items() if ticket != "8"]

    export_dir = root / "neg-missing-judgment-export"
    exported = reviewer_pilot.export(
        inputs["spec"], plan=plan, directory=fixture.private, outcomes=outcomes, judgments=kept_export,
        output=export_dir,
    )
    exp_spec = json.loads((export_dir / "spec.json").read_bytes())
    exp_evidence = json.loads((export_dir / "evidence.json").read_bytes())
    trial_report = route_trial_report.build(exp_spec, exp_evidence)
    judged_ids = {row["case_id"] for row in exp_evidence["judgments"]}

    pf = reviewer_pilot_preflight.preflight(**inputs, outcomes=outcomes, judgments=kept_preflight,
                                            private=fixture.private)
    shortfall = pf["coverage"]["shortfalls"].get("missing-judgment", 0)
    reconciled = pf["reconciliation"]["exclusions"].get("missing-judgment", 0)
    synthesized_judgment = missing_case_id in judged_ids
    synthesized_approval = (
        synthesized_judgment
        or trial_report["recommendation"] not in ("withhold", "rollback")
        or pf["readiness"] != "withhold"
        or pf["decision"]["recommendation"] not in ("withhold", "rollback")
    )
    passed = (
        exported["coverage"]["disagreements"] == {"required": 1, "judged": 0}
        and not synthesized_judgment
        and trial_report["recommendation"] == "withhold"
        and "missing-evidence:independent_judgment" in trial_report["reasons"]
        and pf["readiness"] == "withhold"
        and "missing-judgment" in pf["reasons"]
        and shortfall == 1 and reconciled == 1
        and pf["decision"]["recommendation"] == "withhold"
    )
    return passed, {
        "outcome": "incomplete", "reason": "missing-judgment",
        "export_coverage": exported["coverage"], "export_judgments": len(exp_evidence["judgments"]),
        "report_recommendation": trial_report["recommendation"], "report_reasons": list(trial_report["reasons"]),
        "preflight_readiness": pf["readiness"], "preflight_reasons": list(pf["reasons"]),
        "preflight_shortfall": shortfall, "reconciliation_excluded": reconciled,
        "decision_recommendation": pf["decision"]["recommendation"],
        "synthesized_judgment": synthesized_judgment, "synthesized_approval": synthesized_approval,
    }


def _check_nonreturn(
    root: Path, inputs: dict, plan: reviewer_pilot.PilotPlan, outcomes: dict,
) -> tuple[bool, dict]:
    directory = root / "neg-nonreturn"
    plan.pin(directory)
    faults = (local_double("claude", mode="timeout", timeout=0.25), local_double("codex", mode="malformed_stream"))
    res = reviewer_pilot.run(**inputs, directory=directory, adapters=faults, launch=True, capacity=lambda: True)
    events = _ledger_events(directory)
    settles = [row for row in events if row.get("event") == "settle"]
    timeout_event = next((row for row in settles if row.get("status") == "timed_out"), None)
    malformed_event = next((row for row in settles if row.get("status") == "error"), None)
    timeout_verdicts = _recorded_verdicts([timeout_event]) if timeout_event else []
    malformed_verdicts = _recorded_verdicts([malformed_event]) if malformed_event else []
    verdicts = _recorded_verdicts(events)

    export_dir = root / "neg-nonreturn-export"
    exported = reviewer_pilot.export(
        inputs["spec"], plan=plan, directory=directory, outcomes=outcomes, judgments=(), output=export_dir,
    )
    exp_evidence = json.loads((export_dir / "evidence.json").read_bytes())
    synthesized_judgment = bool(verdicts) or bool(exp_evidence["judgments"])
    synthesized_approval = bool(verdicts) or exported["shadow_pairs"] > 0
    passed = (
        res["incomplete"] == 1 and res["failed"] == 1 and res["completed"] == 0
        and timeout_event is not None and timeout_event.get("reason") == "timeout"
        and timeout_event.get("record") is None
        and malformed_event is not None and malformed_event.get("reason") == "candidate_error"
        and malformed_event.get("record") is None
        and not verdicts and exported["shadow_pairs"] == 0 and not exp_evidence["judgments"]
    )
    return passed, {
        "outcome": "incomplete", "reason": "nonreturn",
        "timeout": {
            "outcome": "incomplete",
            "status": timeout_event.get("status") if timeout_event else None,
            "reason": timeout_event.get("reason") if timeout_event else None,
            "incomplete": res["incomplete"],
            "completed": len(timeout_verdicts),
            "recorded_verdicts": len(timeout_verdicts),
        },
        "malformed_stream": {
            "outcome": "incomplete",
            "status": malformed_event.get("status") if malformed_event else None,
            "reason": malformed_event.get("reason") if malformed_event else None,
            "failed": res["failed"],
            "completed": len(malformed_verdicts),
            "recorded_verdicts": len(malformed_verdicts),
        },
        "completed": res["completed"], "incomplete": res["incomplete"], "failed": res["failed"],
        "recorded_verdicts": len(verdicts), "shadow_pairs": exported["shadow_pairs"],
        "export_judgments": len(exp_evidence["judgments"]),
        "synthesized_judgment": synthesized_judgment, "synthesized_approval": synthesized_approval,
    }


def _check_repeat_run(
    fixture: Fixture, inputs: dict, adapters: Sequence[ReviewAdapter],
    primary_result: dict, ledger_before: bytes, primary_events: Sequence[dict],
) -> tuple[bool, dict]:
    reservations_before = sum(row.get("event") == "reserve" for row in primary_events)
    original_reservations = len(
        {row["case_id"] for row in primary_events if row.get("event") == "reserve"}
        - {row["case_id"] for row in primary_events if row.get("event") == "release"}
    )
    repeat_calls: list[tuple[str, str]] = []
    observed = tuple(_observed(adapter, repeat_calls) for adapter in adapters)
    again = reviewer_pilot.run(**inputs, directory=fixture.private, adapters=observed, launch=True,
                               capacity=lambda: True)
    ledger_after = (fixture.private / "ledger.jsonl").read_bytes()
    events_after = _ledger_events(fixture.private)
    reservations_after = sum(row.get("event") == "reserve" for row in events_after)
    new_verdicts = _recorded_verdicts(events_after[len(primary_events):])
    duplicate_skips = again["skips"].get("duplicate_case", 0)
    new_reservations = reservations_after - reservations_before
    spent_delta = round(again["spent_usd"] - primary_result["spent_usd"], 6)
    ledger_unchanged = ledger_after == ledger_before
    passed = (
        original_reservations > 0
        and duplicate_skips == original_reservations
        and new_reservations == 0
        and ledger_unchanged
        and not repeat_calls
        and not new_verdicts
        and spent_delta == 0.0
    )
    return passed, {
        "outcome": "refused", "reason": "duplicate_case",
        "original_reservations": original_reservations, "duplicate_skips": duplicate_skips,
        "new_reservations": new_reservations,
        "extra_adapter_calls": len(repeat_calls), "ledger_unchanged": ledger_unchanged,
        "spent_usd_delta": spent_delta,
        "synthesized_judgment": bool(new_verdicts), "synthesized_approval": "approve" in new_verdicts,
    }


def _check_adjudication(
    root: Path, fixture: Fixture, inputs: dict, plan: reviewer_pilot.PilotPlan,
    outcomes: dict, judgments: dict[str, tuple[dict, dict]],
) -> tuple[bool, bool, dict]:
    export_judgments = [row for row, _ in judgments.values()]
    preflight_judgments = [row for _, row in judgments.values()]

    export_dir = root / "adjudication-export"
    exported = reviewer_pilot.export(
        inputs["spec"], plan=plan, directory=fixture.private, outcomes=outcomes, judgments=export_judgments,
        output=export_dir,
    )
    exp_spec = json.loads((export_dir / "spec.json").read_bytes())
    exp_evidence = json.loads((export_dir / "evidence.json").read_bytes())
    trial_report = route_trial_report.build(exp_spec, exp_evidence)
    pf = reviewer_pilot_preflight.preflight(**inputs, outcomes=outcomes, judgments=preflight_judgments,
                                            private=fixture.private)

    rev_outcomes = {"rows": list(reversed(outcomes["rows"])), "post_ship": list(reversed(outcomes["post_ship"]))}
    replay_dir = root / "adjudication-export-replay"
    exported_replay = reviewer_pilot.export(
        inputs["spec"], plan=plan, directory=fixture.private, outcomes=rev_outcomes,
        judgments=list(reversed(export_judgments)), output=replay_dir,
    )
    replay_spec = json.loads((replay_dir / "spec.json").read_bytes())
    replay_evidence = json.loads((replay_dir / "evidence.json").read_bytes())
    trial_replay = route_trial_report.build(replay_spec, replay_evidence)
    pf_replay = reviewer_pilot_preflight.preflight(
        **inputs, outcomes=rev_outcomes, judgments=list(reversed(preflight_judgments)), private=fixture.private,
    )

    judged_rows = exp_evidence["judgments"]
    expected_rulings = _blinded_rulings(plan)
    primary_labels = {
        row["work_key"]: ("block" if row["first_review_verdict"] == "revise" else "approve")
        for row in outcomes["rows"]
        if row.get("status") == "complete" and row.get("first_review_verdict") in ("approve", "revise")
    }
    expected_coverage = {"agreements": {"required": 1, "judged": 1}, "disagreements": {"required": 1, "judged": 1}}
    blinded_ok = (
        len(judged_rows) == 2
        and all(
            row["family"] == "xai"
            and row["blinded"] is True
            and row["verdict"] == expected_rulings.get(row["work_key"])
            and row["work_key"] in primary_labels
            and (row["disposition"], row["material_miss"])
            == _derive_disposition(primary_labels[row["work_key"]], row["verdict"])
            for row in judged_rows
        )
        and exported["coverage"] == expected_coverage
        and exported["shadow_pairs"] == 2
    )
    replay_matches = (
        exported == exported_replay
        and exp_spec == replay_spec
        and trial_report == trial_replay
        and pf == pf_replay
    )
    funnel = pf["reconciliation"]["funnel"]
    exclusions = pf["reconciliation"]["exclusions"]
    aggregates_match = (
        pf["plan_sha256"] == exported["plan_sha256"] == plan.sha256
        and pf["coverage"]["export"] == {k: exported[k] for k in ("coverage", "intake", "shadow_pairs", "excluded")}
        and pf["coverage"]["required"] == pf["coverage"]["complete"] == pf["coverage"]["production_comparisons"] == 2
        and pf["coverage"]["report"]["rehearsal"] == trial_report["rehearsal"]
        and pf["coverage"]["report"]["identical_case"] == trial_report["identical_case"]
        and pf["coverage"]["report"]["recommendation"] == trial_report["recommendation"]
        == pf["decision"]["recommendation"] == "withhold"
        and trial_report["rehearsal"]["complete"] == 2
        and trial_report["identical_case"]["pairs"] == 2
        and funnel["candidates"] == 4 and funnel["eligible_intake"] == 2
        and funnel["independent_judgment"] == 2 and funnel["mature_outcome"] == 2
        and exclusions["calibration"] == 1 and exclusions["sibling"] == 1
        and all(count == 0 for count in pf["coverage"]["shortfalls"].values())
        and pf["readiness"] == "ready" and pf["reasons"] == []
        and pf["applied"] is False and trial_report["applied"] is False and pf["decision"]["applied"] is False
    )
    adjudication = {
        **_SIMULATED_MARKERS,
        "adjudicator_family": "xai",
        "blinded": all(row["blinded"] is True for row in judged_rows) and bool(judged_rows),
        "judged_pairs": len(judged_rows),
        "replay_matches": replay_matches,
        "aggregates_match": aggregates_match,
        "export": {
            **_SIMULATED_MARKERS,
            "plan_sha256": exported["plan_sha256"],
            "coverage": exported["coverage"],
            "intake": exported["intake"],
            "shadow_pairs": exported["shadow_pairs"],
            "excluded": exported["excluded"],
        },
        "route_trial": {
            **_SIMULATED_MARKERS,
            "spec_sha256": trial_report["spec_sha256"],
            "recommendation": trial_report["recommendation"],
            "reasons": list(trial_report["reasons"]),
            "rehearsal": trial_report["rehearsal"],
            "identical_case": trial_report["identical_case"],
        },
        "preflight": {
            **_SIMULATED_MARKERS,
            "plan_sha256": pf["plan_sha256"],
            "contract_readiness": pf["readiness"],
            "reasons": list(pf["reasons"]),
            "required": pf["coverage"]["required"],
            "complete": pf["coverage"]["complete"],
            "production_comparisons": pf["coverage"]["production_comparisons"],
            "shortfalls": pf["coverage"]["shortfalls"],
            "reconciliation": pf["reconciliation"],
            "decision_recommendation": pf["decision"]["recommendation"],
            "decision_reasons": list(pf["decision"]["reasons"]),
        },
    }
    return blinded_ok, replay_matches and aggregates_match, adjudication


def _check_simulated_markers(block: object, name: str) -> None:
    if not isinstance(block, Mapping):
        raise ValueError(f"unsafe rehearsal output: missing {name} block")
    for key, expected in _SIMULATED_MARKERS.items():
        actual = block.get(key)
        if actual != expected or type(actual) is not type(expected):
            raise ValueError(f"unsafe rehearsal output: {name}.{key} must be {expected!r}")


def _has_abs_path(value: str) -> bool:
    stripped = value.strip()
    return (
        posixpath.isabs(stripped)
        or ntpath.isabs(stripped)
        or stripped.startswith(("/", "\\"))
        or bool(_ABS_PATH_RE.search(value))
    )


def _check_text_safe(
    value: str,
    field: str,
    forbidden_paths: Sequence[str],
    *,
    check_abs_paths: bool = True,
) -> None:
    if redact.redact(value) != value:
        raise ValueError(f"unsafe rehearsal output: redaction triggered in {field}")
    if any(path and path in value for path in forbidden_paths) or (
        check_abs_paths and _has_abs_path(value)
    ):
        raise ValueError(f"unsafe rehearsal output: filesystem path in {field}")
    if _RAW_PAYLOAD_RE.search(value):
        raise ValueError(f"unsafe rehearsal output: raw fixture payload in {field}")


def _walk_safe(value: object, path: str, key_name: str, forbidden_paths: Sequence[str]) -> None:
    if isinstance(value, Mapping):
        for key, item in value.items():
            if not isinstance(key, str):
                raise ValueError(f"unsafe rehearsal output: non-string key at {path}")
            _check_text_safe(key, f"{path}.{key}", forbidden_paths)
            _walk_safe(item, f"{path}.{key}", key, forbidden_paths)
    elif isinstance(value, (list, tuple)):
        for index, item in enumerate(value):
            _walk_safe(item, f"{path}[{index}]", "", forbidden_paths)
    elif isinstance(value, str):
        if key_name.endswith("_sha256"):
            if not _SHA256_RE.fullmatch(value):
                raise ValueError(f"unsafe rehearsal output: invalid digest in {path}")
        else:
            _check_text_safe(value, path, forbidden_paths)


def validate_report(report: Mapping[str, object], *, forbidden_paths: Sequence[str] = ()) -> str:
    """Enforce simulated-output markers, redaction, and no path/payload leaks before emitting JSON."""
    _check_simulated_markers(report, "report")
    adjudication = report.get("adjudication")
    _check_simulated_markers(adjudication, "adjudication")
    assert isinstance(adjudication, Mapping)
    for sub in ("export", "route_trial", "preflight"):
        _check_simulated_markers(adjudication.get(sub), f"adjudication.{sub}")
    _walk_safe(report, "report", "", forbidden_paths)
    text = json.dumps(report, sort_keys=True, indent=2, allow_nan=False)
    sanitized = _SHA256_JSON_FIELD.sub(r'\1"' + "0" * 64 + '"', text)
    _check_text_safe(sanitized, "json", forbidden_paths, check_abs_paths=False)
    return text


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
    raw_adapters = tuple(adapter_factory(fixture))
    adapters = tuple(_observed(adapter, requests) for adapter in raw_adapters)
    result = reviewer_pilot.run(**inputs, directory=fixture.private, adapters=adapters, launch=True,
                                capacity=lambda: True)
    primary_ledger = ledger.read_bytes()
    primary_events = _ledger_events(fixture.private)
    complete_adapters = tuple(
        ({a.harness: a for a in local_doubles(fixture)} | {a.harness: a for a in raw_adapters}).values()
    )
    outcomes, judgments = _synthetic_outcomes(fixture, plan, primary_events)

    unavailable_ok, unavailable_outcome = _check_unavailable_adapter(
        root, inputs, plan, complete_adapters, summary["selected"],
    )
    changed_ok, changed_outcome = _check_changed_inputs(root, inputs, plan, complete_adapters)
    missing_ok, missing_outcome = _check_missing_judgment(root, fixture, inputs, plan, outcomes, judgments)
    nonreturn_ok, nonreturn_outcome = _check_nonreturn(root, inputs, plan, outcomes)
    repeat_ok, repeat_outcome = _check_repeat_run(fixture, inputs, raw_adapters, result, primary_ledger, primary_events)
    blinded_ok, replay_ok, adjudication = _check_adjudication(root, fixture, inputs, plan, outcomes, judgments)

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
        "unavailable_adapter": unavailable_ok,
        "changed_inputs": changed_ok,
        "missing_judgment": missing_ok,
        "nonreturn": nonreturn_ok,
        "repeat_run": repeat_ok,
        "blinded_adjudication": blinded_ok,
        "adjudication_replay": replay_ok,
    }
    negative_outcomes = {
        "unavailable_adapter": unavailable_outcome,
        "changed_inputs": changed_outcome,
        "missing_judgment": missing_outcome,
        "nonreturn": nonreturn_outcome,
        "repeat_run": repeat_outcome,
    }
    failures = sorted(name for name, passed in controls.items() if not passed)
    report = {
        "schema_version": 1, **_SIMULATED_MARKERS,
        "status": "failed" if failures else "passed", "failure_reasons": failures,
        "plan_sha256": plan.sha256, "worker_prompt_sha256": pinned["worker_prompt_sha256"],
        "pins": {route["route"]: {k: route[k] for k in ("model_version", "prompt_version")} for route in routes},
        "controls": controls,
        "negative_outcomes": negative_outcomes,
        "adjudication": adjudication,
        "counts": {
            "eligible": summary["eligible"], "selected": selected, "excluded": summary["excluded"],
            "completed": result["completed"], "failed": result["failed"], "incomplete": result["incomplete"],
            "adapter_calls": dict(sorted(calls.items())),
        },
        "exclusions": sorted(row["reason"] for row in summary["exclusions"]),
    }
    validate_report(report, forbidden_paths=(str(root),))
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Rehearse the reviewer pilot offline with local adapter doubles.")
    parser.add_argument("action", choices=["run"])
    parser.add_argument("--format", choices=["json"], default="json")
    parser.parse_args(argv)
    with tempfile.TemporaryDirectory(prefix="reviewer-pilot-rehearsal-") as root:
        os.chmod(root, 0o700)
        try:
            report = rehearse(Path(root))
            text = validate_report(report, forbidden_paths=(root,))
        except ValueError as exc:
            print(redact.redact(str(exc)), file=sys.stderr)
            return 2
    print(text)
    return 0 if report["status"] == "passed" else 1


if __name__ == "__main__":
    raise SystemExit(main())
