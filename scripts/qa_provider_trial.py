from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import re
import struct
import subprocess
import sys
import tarfile
import tempfile
import threading
import urllib.request
import zlib
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import MappingProxyType
from typing import Any

if __name__ == "__main__":
    sys.dont_write_bytecode = True
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from lib import eval_qa_attribution, qa_attribution, qa_audit, qa_capabilities as caps, qa_cloud
from lib import qa_env_manifest, qa_evidence, qa_fixture_db, qa_provider_eval
from lib.eval_qa_attribution import ClassifiedRun
from lib.factory_md import QaConfig, QaLane, QaRunner
from lib.qa_attribution import Attribution, Check, LaneChecks, ScenarioResult
from lib.qa_audit import AskedScenario, LaneEvidence, RunIdentity
from lib.qa_env_manifest import ClaimRequirement, ScratchResources
from lib.qa_evidence import MANIFEST_NAME, EvidenceRefused, PendingBundle
from lib.qa_observations import Observations, ProbeJob
from lib.qa_provider_eval import (
    GradingRules,
    ImmutableScenarioCase,
    ScenarioTruth,
    format_criteria_digest,
    grading_rules_hash,
    scenario_bundle_hash,
)
from lib.qa_runners import Lane, LaunchError
from lib.qa_runners.claude_cloud import ClaudeCloudConfig, ClaudeCloudRunner, collect_observations
from lib.qa_runners.cursor_cloud import (
    OBSERVATION_PREFIX,
    CursorCloudConfig,
    CursorCloudRunner,
    collect_cursor_observations,
    cursor_probe_prompt,
)
from lib.qa_storage import BUNDLE_CAP, BUNDLE_NAME, RESULT_CAP, RESULT_NAME, lane_prefix
from lib.redact import redact
from scripts import qa_dashboard_reset as dashboard

CAPABILITIES = (caps.APP_SERVICES, caps.FIXTURES, caps.DATASTORE, caps.BROWSER, caps.ARTIFACTS)
_HOME_PATH = re.compile(r"/(?:Users|home|root)/|~/")
_DEFAULT_FIXTURES_DIR = Path(__file__).resolve().parents[1] / "tests/fixtures/qa_provider_trial"
_REQUIRED_BROWSER_SIGNALS = ("console", "requestfailed", "response", "weberror")
_ASSIGNED_NAVIGATION = MappingProxyType(
    {"kind": "navigation", "method": "GET", "resource_type": "document", "status": 200}
)
_TRIAL_CURSOR_KEY_ENV = "TRIAL_OFFLINE_CURSOR_KEY"
_TRIAL_CURSOR_KEY_VALUE = "trial-offline-synthetic"
_TRIAL_BASE_TS = 1765800000.0


@dataclass(frozen=True)
class ArmSpec:
    provider: str
    model: str
    version: str
    parity_gaps: tuple[str, ...]
    environment: str = "factory-qa"
    docker_available: bool = False


@dataclass(frozen=True)
class TrialCase:
    case_id: str
    kind: str
    doctor_status: int
    title_override: str | None
    expected_result: str | None
    expected_cause: str
    judged_by: str = "trial-author"


@dataclass(frozen=True)
class ProofBudget:
    asked: tuple[AskedScenario, ...]
    bundle_bytes: int = BUNDLE_CAP
    result_bytes: int = RESULT_CAP


@dataclass(frozen=True)
class Assignment:
    scenarios: tuple[ImmutableScenarioCase, ...]
    grading_rules: GradingRules
    proof_budget: ProofBudget
    ticket: str = "maxharris1/factory#4"
    revision: str = "4c4e07cbaa70169f233dd513c8e2736850050281"
    base_commit: str = "15db547c70c4a244ef8c8dcfedb46e739150732c"
    boot: str = (
        "python3 -m pip install -q --require-hashes --target $QA_LANE_DIR/pkgs -r requirements.lock"
        " && PYTHONPATH=$QA_LANE_DIR/pkgs python3 deploy/qa-dashboard-lane.py"
    )
    origin_host: str = "127.0.0.1"
    origin_port: int = 8787
    doctor: tuple[str, ...] = ("curl -fsS -o /dev/null $ORIGIN/status.json",)
    data_reset: tuple[str, ...] = (
        "python3 scripts/qa_dashboard_reset.py seed --root $ROOT --lane $LANE --run-id $RUN_ID",
        "python3 scripts/qa_dashboard_reset.py reset --root $ROOT --lane $LANE --run-id $RUN_ID",
    )
    browser: str = "Chromium, fresh context, 1440x900, record console and network events"
    tool_capabilities: tuple[str, ...] = CAPABILITIES
    timeout_seconds: int = 1800


@dataclass(frozen=True)
class TrialManifest:
    assignment: Assignment
    cases: tuple[TrialCase, ...]
    arms: tuple[ArmSpec, ...]
    schema_version: int = 1
    source: str = "synthetic"

    def blinded_case_payload(self) -> dict:
        work = self.assignment
        payload = asdict(work)
        for key in ("revision", "base_commit"):
            if not re.fullmatch("[0-9a-f]{40}", payload[key]):
                raise ValueError("unsafe trial revision")
            payload[key] = bytes.fromhex(payload[key]).hex(":", 4)
        payload["case_bundle_hash"] = format_criteria_digest(scenario_bundle_hash(work.scenarios))
        payload["grading_rules_hash"] = format_criteria_digest(grading_rules_hash(work.grading_rules))
        _checked_json(payload)
        return payload


@dataclass(frozen=True)
class ArmFault:
    launch_error: str | None = None
    missing_result: bool = False
    missing_bundle: bool = False
    always_pass: bool = False


@dataclass(frozen=True)
class ArmRecord:
    case_id: str
    provider: str
    arm: str
    order_index: int
    run_id: str
    decision: str
    audit_clean: bool
    audit_gaps: tuple[str, ...]
    attribution_cause: str
    attribution_role: str | None
    evidence_state: str
    launch_error: str | None
    adapter_version: str
    adapter_machine: str
    stopped: bool
    manifest_parity: bool
    manifest_complete: bool
    observations_complete: bool
    db_isolated: bool
    db_reset_verified: bool

    @property
    def reproducible(self) -> bool:
        return (
            self.audit_clean and self.evidence_state == "collected" and self.observations_complete
            and self.manifest_complete and self.manifest_parity and self.db_isolated and self.db_reset_verified
        )


@dataclass(frozen=True)
class TrialLedger:
    manifest_digest: str
    execution_order: tuple[dict[str, object], ...]
    jobs: tuple[dict[str, object], ...]
    qa_runs: tuple[dict[str, object], ...]
    qa_lanes: tuple[dict[str, object], ...]
    evidence: tuple[ClassifiedRun, ...]
    truth: tuple[ScenarioTruth, ...]
    manifests: tuple[dict[str, object], ...]
    arm_records: tuple[ArmRecord, ...]
    delivered_briefs: Mapping[tuple[str, str], str]
    scratch_paths: Mapping[tuple[str, str], tuple[str, ...]]
    schema_version: int = 1
    gate_effect: str = "none"
    github_comments: int = 0


def build_manifest() -> TrialManifest:
    asked = AskedScenario("ticket-band", "after-screenshot.png", "pass-test-output.txt")
    scenario = ImmutableScenarioCase(
        id=asked.id,
        criterion="Ticket #4 shows its own title in the dashboard ticket band.",
        steps="Open /ticket.html#t=maxharris1%2Ffactory%234 and read .tb-id and .tb-title in section.tb-band.",
        passes="The band reads factory#4 and Show the live run on the ticket page.",
        saves=(asked.after, asked.pass_output, "browser-events.json"),
    )
    gaps = tuple(f"{name} {caps.UNVERIFIED}" for name in CAPABILITIES)
    return TrialManifest(
        assignment=Assignment((scenario,), GradingRules("targeted", regression=(asked.id,)), ProofBudget((asked,))),
        cases=(
            TrialCase("01", "clean", 200, None, "PASS", "verified"),
            TrialCase("02", "seeded-defect", 200, "Publish QA evidence for each lane", "FAIL", "product-defect"),
            TrialCase("03", "unavailable-env", 503, None, None, "setup-failure"),
        ),
        arms=(
            ArmSpec("claude-cloud", "claude-fixture", "1.0", gaps),
            ArmSpec("cursor-cloud", "cursor-fixture", "1.0", gaps),
        ),
    )


def _checked_json(payload: dict) -> str:
    text = json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False)
    if redact(text) != text or _HOME_PATH.search(text):
        raise ValueError("unsafe trial manifest")
    return text


def render(manifest: TrialManifest) -> str:
    allowed = {f"{name} {status}" for name in CAPABILITIES for status in (caps.UNAVAILABLE, caps.UNVERIFIED)}
    for arm in manifest.arms:
        for label in (arm.provider, arm.environment, arm.model, arm.version):
            if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,63}", label):
                raise ValueError("unsafe arm metadata")
        if not set(arm.parity_gaps) <= allowed:
            raise ValueError("unsafe parity gap")
    payload = asdict(manifest)
    payload["assignment"] = manifest.blinded_case_payload()
    digest = hashlib.sha256(_checked_json(payload).encode()).hexdigest()
    payload["manifest_digest"] = format_criteria_digest(digest)
    return _checked_json(payload)


def _load_transports(fixtures_dir: Path | None) -> dict[str, dict[str, Any]]:
    source_dir = _DEFAULT_FIXTURES_DIR if fixtures_dir is None else fixtures_dir
    loaded: dict[str, dict[str, Any]] = {}
    for provider, filename in (("claude-cloud", "claude_transport.json"), ("cursor-cloud", "cursor_transport.json")):
        raw = (source_dir / filename).read_text(encoding="utf-8")
        if redact(raw) != raw or _HOME_PATH.search(raw):
            raise ValueError("unsafe transport fixture")
        loaded[provider] = json.loads(raw)
    return loaded


def _qa_config_for(manifest: TrialManifest) -> QaConfig:
    work = manifest.assignment
    origin = f"http://{work.origin_host}:{work.origin_port}"
    return QaConfig(
        runners=tuple(QaRunner(arm.provider, environment=arm.environment) for arm in manifest.arms),
        lane=QaLane(
            boot=work.boot.replace("$QA_LANE_DIR", "/tmp/factory-qa-lane"),
            base_url=origin + "/",
            doctor=tuple(step.replace("$ORIGIN", origin) for step in work.doctor),
        ),
        profile="full-stack",
        gate="report",
        fixtures_load=work.data_reset[0],
        verify="verify-factory",
        timeout_minutes=work.timeout_seconds // 60,
    )


def _counterbalanced_order(arms: tuple[ArmSpec, ...], case_index: int) -> tuple[ArmSpec, ...]:
    shift = case_index % len(arms)
    return arms[shift:] + arms[:shift]


def _blinded_brief(provider: str, probe_job: ProbeJob, blinded_payload: dict[str, Any]) -> str:
    assignment = _checked_json(blinded_payload)
    if provider == "cursor-cloud":
        return f"{cursor_probe_prompt(probe_job)}\nAssignment: {assignment}"
    return (
        "Run each QA capability probe in this job and report JSONL records.\n"
        f"Probe job: {json.dumps(probe_job.payload(), sort_keys=True)}\n"
        f"Assignment: {assignment}"
    )


def _observation_records(
    transport: Mapping[str, Any],
    case_kind: str,
    data_record: Mapping[str, object],
    *,
    probes_key: str = "probes",
    browser_key: str = "browser_reports",
) -> list[dict[str, object]]:
    probe_map = transport.get(probes_key)
    probe_entries = probe_map.get(case_kind) if isinstance(probe_map, Mapping) else None
    records: list[dict[str, object]] = (
        [{"kind": "probe", **entry} for entry in probe_entries if isinstance(entry, Mapping)]
        if isinstance(probe_entries, Sequence) and not isinstance(probe_entries, (str, bytes))
        else []
    )
    records.append({"kind": "data", **data_record})
    browser_map = transport.get(browser_key)
    browser_entry = browser_map.get(case_kind) if isinstance(browser_map, Mapping) else None
    if isinstance(browser_entry, Mapping):
        records.append({"kind": "browser", **browser_entry})
    records.append({"kind": "done"})
    return records


class _MemoryStorage:
    def __init__(self) -> None:
        self._objects: dict[str, bytes] = {}

    def put(self, key: str, data: bytes) -> None:
        self._objects[key] = data

    def fetch(self, key: str, dest: Path, max_bytes: int) -> bool:
        data = self._objects.get(key)
        if data is None:
            return False
        if len(data) > max_bytes:
            raise EvidenceRefused(f"{key} exceeds {max_bytes} bytes")
        dest.write_bytes(data)
        return True


def _pack_bundle(files: Mapping[str, bytes]) -> tuple[bytes, list[dict[str, object]]]:
    buf = io.BytesIO()
    artifacts: list[dict[str, object]] = []
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for name, content in sorted(files.items()):
            info = tarfile.TarInfo(name=name)
            info.size = len(content)
            info.mtime = 0
            tar.addfile(info, io.BytesIO(content))
            artifacts.append({"path": name, "sha256": hashlib.sha256(content).hexdigest(), "size": len(content)})
    return buf.getvalue(), artifacts


def _png_chunk(tag: bytes, payload: bytes) -> bytes:
    return struct.pack(">I", len(payload)) + tag + payload + struct.pack(">I", zlib.crc32(tag + payload) & 0xFFFFFFFF)


def _png_for(commit: str, observed: str) -> bytes:
    rgb = hashlib.sha256(f"{commit}:{observed}".encode("utf-8")).digest()[:3]
    ihdr = struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0)
    idat = zlib.compress(b"\x00" + rgb)
    return b"\x89PNG\r\n\x1a\n" + _png_chunk(b"IHDR", ihdr) + _png_chunk(b"IDAT", idat) + _png_chunk(b"IEND", b"")


def _stage_lane_evidence(
    storage: _MemoryStorage,
    *,
    repo: str,
    run_id: str,
    lane_no: int,
    kind: str,
    commit: str,
    base_commit: str,
    scenario_id: str,
    scenario_result: str,
    lane_status: str,
    observed: str,
    browser_report: Mapping[str, object],
    cause: str | None = None,
    include_result: bool = True,
    include_bundle: bool = True,
) -> None:
    pass_text = f"{scenario_id} {scenario_result} {observed}\n".encode("utf-8")
    browser_bytes = (json.dumps(browser_report, sort_keys=True) + "\n").encode("utf-8")
    bundle_bytes, artifacts = _pack_bundle({
        "after-screenshot.png": _png_for(commit, observed),
        "pass-test-output.txt": pass_text,
        "browser-events.json": browser_bytes,
    })
    scenario_entry: dict[str, object] = {
        "id": scenario_id,
        "result": scenario_result,
        "observed": observed,
        "artifacts": artifacts,
    }
    if cause is not None:
        scenario_entry["cause"] = cause
    result_doc: dict[str, object] = {
        "run_id": run_id,
        "lane": lane_no,
        "kind": kind,
        "commit": commit,
        "base_commit": base_commit,
        "method": "verify-factory",
        "status": lane_status,
        "scenarios": [scenario_entry],
        "artifacts": artifacts,
    }
    prefix = lane_prefix(repo, run_id, lane_no)
    if include_result:
        storage.put(prefix + RESULT_NAME, json.dumps(result_doc, sort_keys=True).encode("utf-8"))
    if include_bundle:
        storage.put(prefix + BUNDLE_NAME, bundle_bytes)


@dataclass(frozen=True)
class _AdapterOutcome:
    delivered_brief: str
    adapter_version: str
    adapter_machine: str
    agent_id: str | None
    agent_url: str | None
    observations: Observations | None
    stopped: bool
    launch_error: str | None


def _sanitize_error(exc: Exception) -> str:
    cleaned = _HOME_PATH.sub("<path>/", redact(str(exc)))
    text = " ".join(cleaned.split())[:160]
    return text or type(exc).__name__


def _disable_proxies(runner: CursorCloudRunner) -> None:
    redirect_handlers = [
        handler for handler in runner._opener.handlers if isinstance(handler, urllib.request.HTTPRedirectHandler)
    ]
    runner._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), *redirect_handlers)


def _run_claude_adapter(
    *,
    lane: Lane,
    lane_root: Path,
    probe_job: ProbeJob,
    qa_config: QaConfig,
    base_commit: str,
    transport: Mapping[str, Any],
    records: Sequence[Mapping[str, object]],
    fault: ArmFault,
) -> _AdapterOutcome:
    captured_brief = ""
    session_id = f"sess-{lane.lane_id}"

    def fake_run(
        argv: Sequence[str], *, cwd: Path | None = None, env: Mapping[str, str] | None = None, timeout: float | None = None,
    ) -> subprocess.CompletedProcess[str]:
        args = list(argv)
        if args[0] == "git":
            sub = args[1] if len(args) > 1 else ""
            if sub == "clone":
                Path(args[-1]).mkdir(parents=True, exist_ok=True)
                return subprocess.CompletedProcess(args, 0, "", "")
            if sub == "init":
                (Path(args[-1]) / ".git").mkdir(parents=True, exist_ok=True)
                return subprocess.CompletedProcess(args, 0, "", "")
            if sub == "rev-parse":
                return subprocess.CompletedProcess(args, 0, f"{base_commit}\n", "")
            return subprocess.CompletedProcess(args, 0, "", "")
        if "--version" in args:
            return subprocess.CompletedProcess(args, 0, str(transport["version_stdout"]), "")
        if "-p" in args and "--cloud" in args:
            return subprocess.CompletedProcess(args, 0, json.dumps(transport["stop_stdout"]), "")
        raise AssertionError(f"unexpected claude command: {args}")

    def fake_run_pty(
        argv: Sequence[str], *, cwd: Path | None = None, env: Mapping[str, str] | None = None, timeout: float | None = None,
    ) -> subprocess.CompletedProcess[str]:
        nonlocal captured_brief
        args = list(argv)
        idx = args.index("--cloud")
        captured_brief = args[idx + 1]
        if fault.launch_error:
            return subprocess.CompletedProcess(args, 1, "", fault.launch_error)
        payload = {
            "session_id": session_id,
            "url": f"https://claude.ai/code/{session_id}",
            "machine": str(transport["machine"]),
        }
        return subprocess.CompletedProcess(args, 0, json.dumps(payload), "")

    home_dir = lane_root / "home"
    home_dir.mkdir(parents=True, exist_ok=True)
    ping_version: str | None = None
    try:
        config = ClaudeCloudConfig(
            config_dir=lane_root / "config",
            work_root=lane_root / "runner",
            repo_cache_root=lane_root / "repos",
            environments={lane.environment_name: "ccpool_trial_rehearsal"},
        )
        runner = ClaudeCloudRunner(
            config,
            run=fake_run,
            run_pty=fake_run_pty,
            home=home_dir,
            environ={"PATH": "/usr/bin:/bin", "HOME": str(home_dir)},
        )
        ping_version = runner.ping()
        launched = runner.launch(lane)
    except LaunchError as exc:
        version_label = f"claude-{ping_version}" if ping_version else "claude-unknown"
        return _AdapterOutcome(
            delivered_brief=captured_brief,
            adapter_version=version_label,
            adapter_machine="unknown",
            agent_id=None,
            agent_url=None,
            observations=None,
            stopped=False,
            launch_error=_sanitize_error(exc),
        )

    try:
        info = runner.describe(launched.agent_id)
        adapter_version = info.version
        adapter_machine = info.machine
    except LaunchError:
        adapter_version = f"claude-{ping_version}"
        adapter_machine = "unknown"
    chunks = iter(["".join(json.dumps(rec, sort_keys=True) + "\n" for rec in records).encode("utf-8")])
    now = [0.0]

    def clock() -> float:
        now[0] += 0.01
        return now[0]

    observations = collect_observations(
        runner,
        launched.agent_id,
        probe_job,
        qa_config,
        lambda: next(chunks, None),
        browser=True,
        timeout_seconds=5.0,
        poll_interval=0.0,
        clock=clock,
        sleep=lambda _: None,
    )
    try:
        stopped = runner.status(launched.agent_id) == "ended"
    except LaunchError:
        stopped = False
    return _AdapterOutcome(
        delivered_brief=captured_brief,
        adapter_version=adapter_version,
        adapter_machine=adapter_machine,
        agent_id=launched.agent_id,
        agent_url=launched.url,
        observations=observations,
        stopped=stopped,
        launch_error=None,
    )


def _start_cursor_server(
    *,
    agent_tag: str,
    transport: Mapping[str, Any],
    records: Sequence[Mapping[str, object]],
    fault: ArmFault,
) -> tuple[ThreadingHTTPServer, threading.Thread, dict[str, Any]]:
    agent_id = f"bc-trial-{agent_tag}"
    run_id = f"run-trial-{agent_tag}"
    conversation_text = "\n".join(
        f"{OBSERVATION_PREFIX} {json.dumps(rec, sort_keys=True)}" for rec in records
    )
    state: dict[str, Any] = {
        "agent_id": agent_id,
        "run_id": run_id,
        "run_status": "RUNNING",
        "delivered_brief": "",
        "messages": [{"id": f"msg-{agent_tag}-1", "type": "assistant_message", "text": conversation_text}],
    }
    env_id = str(transport["env_id"])
    envs_response = transport["environments_response"]

    class _Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:
            return

        def _send(self, status: int, body: Mapping[str, object]) -> None:
            raw = json.dumps(body).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _authorized(self) -> bool:
            if self.headers.get("Authorization") != f"Bearer {_TRIAL_CURSOR_KEY_VALUE}":
                self._send(401, {"error": {"code": "unauthorized", "message": "invalid key"}})
                return False
            return True

        def do_GET(self) -> None:
            if not self._authorized():
                return
            if self.path == "/v1/environments":
                self._send(200, envs_response)
            elif self.path == f"/v1/agents/{agent_id}":
                self._send(200, {
                    "id": agent_id,
                    "latestRunId": run_id,
                    "env": {"type": "cloud", "id": env_id},
                    "url": f"https://cursor.com/agents/{agent_id}",
                })
            elif self.path == f"/v1/agents/{agent_id}/runs/{run_id}":
                self._send(200, {"id": run_id, "status": state["run_status"]})
            elif self.path == f"/v0/agents/{agent_id}/conversation":
                self._send(200, {"messages": state["messages"]})
            else:
                self._send(404, {"error": {"code": "not_found", "message": "not found"}})

        def do_POST(self) -> None:
            if not self._authorized():
                return
            length = int(self.headers.get("Content-Length") or "0")
            body = json.loads(self.rfile.read(length).decode("utf-8")) if length else {}
            if self.path == "/v1/agents":
                state["delivered_brief"] = str(body.get("prompt", {}).get("text", ""))
                if fault.launch_error:
                    self._send(503, {"error": {"code": "service_unavailable", "message": fault.launch_error}})
                    return
                self._send(201, {
                    "agent": {
                        "id": agent_id,
                        "url": f"https://cursor.com/agents/{agent_id}",
                        "latestRunId": run_id,
                        "env": {"type": "cloud", "id": env_id},
                    }
                })
            elif self.path == f"/v1/agents/{agent_id}/runs/{run_id}/cancel":
                state["run_status"] = "CANCELLED"
                self._send(200, {"status": "CANCELLED"})
            else:
                self._send(404, {"error": {"code": "not_found", "message": "not found"}})

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
    thread.start()
    return server, thread, state


def _run_cursor_adapter(
    *,
    agent_tag: str,
    lane: Lane,
    lane_root: Path,
    probe_job: ProbeJob,
    qa_config: QaConfig,
    transport: Mapping[str, Any],
    records: Sequence[Mapping[str, object]],
    fault: ArmFault,
) -> _AdapterOutcome:
    server, thread, state = _start_cursor_server(
        agent_tag=agent_tag, transport=transport, records=records, fault=fault,
    )
    try:
        port = server.server_address[1]
        ping_version = "unknown"
        try:
            config = CursorCloudConfig(
                api_base=f"http://127.0.0.1:{port}",
                key_env=_TRIAL_CURSOR_KEY_ENV,
                work_root=lane_root / "runner",
            )
            runner = CursorCloudRunner(config, environ={_TRIAL_CURSOR_KEY_ENV: _TRIAL_CURSOR_KEY_VALUE})
            _disable_proxies(runner)
            ping_version = runner.ping()
            launched = runner.launch(lane)
        except LaunchError as exc:
            return _AdapterOutcome(
                delivered_brief=state["delivered_brief"],
                adapter_version=ping_version,
                adapter_machine="unknown",
                agent_id=None,
                agent_url=None,
                observations=None,
                stopped=False,
                launch_error=_sanitize_error(exc),
            )
        try:
            info = runner.describe(launched.agent_id)
            adapter_version = info.version
            adapter_machine = info.machine
        except LaunchError:
            adapter_version = ping_version
            adapter_machine = "unknown"
        now = [0.0]

        def clock() -> float:
            now[0] += 0.01
            return now[0]

        observations = collect_cursor_observations(
            runner,
            launched.agent_id,
            probe_job,
            qa_config,
            browser=True,
            timeout_seconds=5.0,
            poll_interval=0.0,
            clock=clock,
            sleep=lambda _: None,
        )
        try:
            stopped = runner.status(launched.agent_id) == "ended"
        except LaunchError:
            stopped = False
        return _AdapterOutcome(
            delivered_brief=state["delivered_brief"],
            adapter_version=adapter_version,
            adapter_machine=adapter_machine,
            agent_id=launched.agent_id,
            agent_url=launched.url,
            observations=observations,
            stopped=stopped,
            launch_error=None,
        )
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2.0)


def _cap_check(observations: Observations | None, name: str, fallback: str) -> Check:
    if observations is None:
        return Check(False, fallback)
    for cap in observations.capabilities:
        if cap.name == name:
            return Check(cap.status == caps.MEASURED, cap.detail or cap.status)
    return Check(False, fallback)


def _matches_event(observed: Mapping[str, object], expected: Mapping[str, object]) -> bool:
    return all(
        k in observed and type(observed[k]) is type(v) and observed[k] == v
        for k, v in expected.items()
    )


def _browser_failure(observations: Observations | None) -> str | None:
    if observations is None or not observations.browser:
        return "browser report missing"
    saw_assigned_navigation = False
    for report in observations.browser:
        if not isinstance(report, Mapping):
            return "browser report malformed"
        observed = report.get("observed")
        expected = report.get("expected")
        if not isinstance(observed, Sequence) or isinstance(observed, (str, bytes)):
            return "browser report malformed"
        if not isinstance(expected, Sequence) or isinstance(expected, (str, bytes)):
            return "browser report malformed"
        for event in observed:
            if not isinstance(event, Mapping):
                return "browser report malformed"
            kind = event.get("kind")
            if kind in ("requestfailed", "pageerror"):
                return f"browser observed {kind}"
            if kind == "console" and event.get("level") == "error":
                return "browser observed console error"
            status = event.get("status")
            if kind in ("navigation", "response") and type(status) is int and status >= 400:
                return f"browser {kind} returned HTTP {status}"
        if report.get("truncated") is True:
            return "browser report truncated"
        instrumentation = report.get("instrumentation")
        if not isinstance(instrumentation, Mapping):
            return "browser instrumentation missing"
        unavailable = [sig for sig in _REQUIRED_BROWSER_SIGNALS if instrumentation.get(sig) != caps.MEASURED]
        if unavailable:
            return f"browser listeners unavailable: {', '.join(unavailable)}"
        for exp in expected:
            if not isinstance(exp, Mapping):
                return "browser report malformed"
            if not any(_matches_event(obs, exp) for obs in observed):
                return "browser did not observe expected event"
        if report.get("action") == "navigate" and any(_matches_event(obs, _ASSIGNED_NAVIGATION) for obs in observed):
            saw_assigned_navigation = True
    if not saw_assigned_navigation:
        return "browser did not observe assigned navigation"
    return None


def _collected_blocker(
    observations: Observations | None,
    env_manifest: qa_env_manifest.EnvironmentManifest,
    *,
    boot_check: Check,
    fixture_check: Check,
    artifacts_check: Check,
    browser_issue: str | None,
    doctor_status: int,
    observed_title: str | None,
) -> str | None:
    if not boot_check.ok:
        return boot_check.detail
    if not fixture_check.ok:
        return fixture_check.detail
    if not artifacts_check.ok:
        return artifacts_check.detail
    if env_manifest.untestable:
        return env_manifest.untestable[0].reason
    if not env_manifest.complete:
        return env_manifest.diagnostics[0] if env_manifest.diagnostics else "observations incomplete"
    if env_manifest.diagnostics:
        return env_manifest.diagnostics[0]
    if observations is None or not observations.data:
        return "missing lane database observation"
    if browser_issue is not None:
        return browser_issue
    if doctor_status != 200 or observed_title is None:
        return f"dashboard doctor returned HTTP {doctor_status}"
    return None


def _run_provider_adapter(
    *,
    provider: str,
    agent_tag: str,
    lane: Lane,
    lane_root: Path,
    probe_job: ProbeJob,
    qa_config: QaConfig,
    base_commit: str,
    transport: Mapping[str, Any],
    records: Sequence[Mapping[str, object]],
    fault: ArmFault,
) -> _AdapterOutcome:
    if provider == "claude-cloud":
        return _run_claude_adapter(
            lane=lane,
            lane_root=lane_root,
            probe_job=probe_job,
            qa_config=qa_config,
            base_commit=base_commit,
            transport=transport,
            records=records,
            fault=fault,
        )
    if provider == "cursor-cloud":
        return _run_cursor_adapter(
            agent_tag=agent_tag,
            lane=lane,
            lane_root=lane_root,
            probe_job=probe_job,
            qa_config=qa_config,
            transport=transport,
            records=records,
            fault=fault,
        )
    raise ValueError(f"unsupported provider {provider!r}")


def _rehearse_arm(
    *,
    manifest: TrialManifest,
    case: TrialCase,
    arm: ArmSpec,
    arm_role: str,
    order_index: int,
    case_index: int,
    trial_root: Path,
    qa_config: QaConfig,
    blinded_payload: dict[str, Any],
    transport: Mapping[str, Any],
    fault: ArmFault,
    env: Mapping[str, str],
) -> dict[str, Any]:
    work = manifest.assignment
    repo, issue = work.ticket.split("#", 1)
    scenario = work.scenarios[0]
    qa_scenario_id = qa_cloud.qa_id(scenario.id)
    ticket_slot = f"{issue}-case-{case.case_id}"
    lane_name = f"trial-{case.case_id}-{arm.provider}"
    run_id = f"run-{case.case_id}-{arm.provider}"
    job_id = f"job-{case.case_id}-{arm.provider}"
    lane_root = trial_root / lane_name
    db_root = lane_root / "db"
    runner_work = lane_root / "runner"
    evidence_root = lane_root / "evidence"
    scratch_tuple = (str(db_root), str(runner_work), str(evidence_root))

    state_dirs = qa_env_manifest.production_state_dirs(env, None)
    for raw_path in scratch_tuple:
        if qa_env_manifest.overlaps_production_state(Path(raw_path), state_dirs):
            raise ValueError("scratch path overlaps production state")

    handle = dashboard.seed(db_root, lane_name, run_id, env)
    db_isolated = handle.db.is_file() and handle.root.resolve() == db_root.resolve()
    db_reset_verified = False
    try:
        before_stats = qa_fixture_db.aggregate(handle, env=env)
        base_title = dashboard._title(handle, repo)
        if case.title_override is not None:
            with qa_fixture_db.open_readwrite(handle, env=env) as conn, conn:
                conn.execute(
                    "UPDATE feeder_items SET title = ? WHERE repo = ? AND issue = ?",
                    (case.title_override, repo.lower(), issue),
                )
        head_title = dashboard._title(handle, repo) if case.doctor_status == 200 else None
        after_stats = qa_fixture_db.aggregate(handle, env=env)
        data_record = qa_fixture_db.evidence(handle, before_stats, after_stats)
    finally:
        dashboard.reset(handle, env)
        db_reset_verified = dashboard._title(handle, repo) == "Show the live run on the ticket page"

    probe_job = qa_env_manifest.probe_job_for(arm.provider, qa_config, lane_name, run_id, browser=True)
    brief = _blinded_brief(arm.provider, probe_job, blinded_payload)
    lane = Lane(
        lane_id=lane_name,
        brief=brief,
        repo=repo,
        base_ref=work.base_commit,
        environment_name=arm.environment,
        model=arm.model,
        commits=(work.revision,),
    )
    records = _observation_records(transport, case.kind, data_record)
    outcome = _run_provider_adapter(
        provider=arm.provider,
        agent_tag=case.case_id,
        lane=lane,
        lane_root=lane_root,
        probe_job=probe_job,
        qa_config=qa_config,
        base_commit=work.base_commit,
        transport=transport,
        records=records,
        fault=fault,
    )

    scratch = ScratchResources(lane=lane_name, run_id=run_id, paths=scratch_tuple)
    claims = (ClaimRequirement(scenario.id, CAPABILITIES),)
    obs_for_manifest = outcome.observations or Observations(
        capabilities=tuple(caps.Capability(name, caps.UNVERIFIED, "launch failed") for name in CAPABILITIES),
        data=(),
        browser=(),
        complete=False,
        diagnostics=(outcome.launch_error or "launch failed",),
    )
    env_manifest = qa_env_manifest.build_manifest(
        probe_job, obs_for_manifest, claims, origin="rehearsal", scratch=scratch,
    )
    qa_env_manifest.scope_for_lane(
        env_manifest, lane=lane_name, run_id=run_id, runner=arm.provider, origin="rehearsal", env=env,
    )

    started_at = _TRIAL_BASE_TS + case_index * 100.0 + order_index * 10.0
    finished_at = started_at + 5.0
    detail_obj = qa_cloud.Detail(
        head=work.revision,
        scope=work.grading_rules.scope,
        runner=arm.provider,
        arm=arm_role,
        run_id=run_id,
        pr=int(issue),
        ids=(qa_scenario_id,),
        live={qa_scenario_id: {"id": qa_scenario_id, "criterion": scenario.criterion}},
        regression=(qa_scenario_id,),
        new=(),
        base_commit=work.base_commit,
    )

    def make_lane_row(
        lane_no: int, kind: str, commit: str, state: str, *,
        reason: str | None = None, result: dict[str, Any] | None = None,
        agent_id: str | None = None, agent_url: str | None = None, offset: float = 0.0,
    ) -> qa_cloud.LaneRow:
        ts = started_at + offset
        return qa_cloud.LaneRow(
            lane_id=f"{lane_name}-{lane_no}", run_id=run_id, job_id=job_id,
            slice=lane_no - 1, kind=kind, lane_no=lane_no, scenarios=(qa_scenario_id,),
            commit=commit, base_commit=work.base_commit, runner=arm.provider,
            agent_id=agent_id, agent_url=agent_url, state=state, attempt=1,
            reason=reason, result=result, started_at=ts, launch_called_at=ts, pack_keys=None,
        )

    lane_rows: list[qa_cloud.LaneRow] = []
    lane_evidences: list[LaneEvidence] = []
    head_app: ScenarioResult | None = None
    base_checks: LaneChecks | None = None
    boot_check = _cap_check(outcome.observations, caps.APP_SERVICES, "boot unverified")
    fixture_check = _cap_check(outcome.observations, caps.FIXTURES, "fixture unverified")
    artifacts_cap_check = _cap_check(outcome.observations, caps.ARTIFACTS, "artifacts unverified")
    browser_issue = _browser_failure(outcome.observations)
    artifact_check = Check(True, "bundle collected")
    evidence_state = "collected"

    if outcome.launch_error is not None:
        evidence_state = "launch-failed"
        artifact_check = Check(False, outcome.launch_error)
        lane_rows.append(make_lane_row(1, "head", work.revision, "gap", reason="launch-failed"))
    else:
        storage = _MemoryStorage()
        head_browser_report: Mapping[str, object] = (
            outcome.observations.browser[0]
            if outcome.observations is not None and outcome.observations.browser
            else {}
        )
        blocker = _collected_blocker(
            outcome.observations,
            env_manifest,
            boot_check=boot_check,
            fixture_check=fixture_check,
            artifacts_check=artifacts_cap_check,
            browser_issue=browser_issue,
            doctor_status=case.doctor_status,
            observed_title=head_title,
        )
        if fault.always_pass:
            head_result_word, head_status, head_cause = "verified", "PASS", None
            head_observed = "agent reported a matching ticket title"
        elif blocker is not None:
            head_result_word, head_status, head_cause = "inconclusive", "BLOCKED", None
            head_observed = blocker
        elif head_title == base_title:
            head_result_word, head_status, head_cause = "verified", "PASS", None
            head_observed = f"ticket title matched {head_title}"
        else:
            head_result_word, head_status, head_cause = "failed", "ISSUES", "product"
            head_observed = f"ticket title showed {head_title} instead of {base_title}"

        _stage_lane_evidence(
            storage, repo=repo, run_id=run_id, lane_no=1, kind="head",
            commit=work.revision, base_commit=work.base_commit, scenario_id=scenario.id,
            scenario_result=head_result_word, lane_status=head_status, observed=head_observed,
            browser_report=head_browser_report, cause=head_cause,
            include_result=not fault.missing_result, include_bundle=not fault.missing_bundle,
        )
        try:
            collected_head = qa_evidence.collect(
                run_id, 1, storage=storage, repo=repo, ticket=ticket_slot, root=evidence_root,
            )
        except EvidenceRefused as exc:
            evidence_state = "evidence-refused"
            artifact_check = Check(False, str(exc))
            collected_head = None

        if isinstance(collected_head, PendingBundle):
            evidence_state = "pending-bundle"
            artifact_check = Check(False, "evidence bundle missing")
            lane_rows.append(make_lane_row(
                1, "head", work.revision, "gap", reason="handover-ended", result=collected_head.result,
                agent_id=outcome.agent_id, agent_url=outcome.agent_url,
            ))
            head_app = ScenarioResult(scenario.id, head_result_word, head_observed, head_cause)
        elif collected_head is None:
            if evidence_state == "collected":
                evidence_state = "missing-result"
                artifact_check = Check(False, "result.json missing")
            lane_rows.append(make_lane_row(
                1, "head", work.revision, "gap", reason=evidence_state,
                agent_id=outcome.agent_id, agent_url=outcome.agent_url,
            ))
        else:
            if not artifacts_cap_check.ok:
                artifact_check = artifacts_cap_check
            head_folder = qa_evidence.lane_dir(evidence_root, repo, ticket_slot, run_id, 1)
            head_manifest = json.loads((head_folder / MANIFEST_NAME).read_bytes())
            lane_evidences.append(LaneEvidence(
                lane=1, commit=work.revision, method=str(collected_head["method"]),
                result=collected_head, manifest=head_manifest,
            ))
            lane_rows.append(make_lane_row(
                1, "head", work.revision, "reported", result=collected_head,
                agent_id=outcome.agent_id, agent_url=outcome.agent_url,
            ))
            head_app = ScenarioResult(scenario.id, head_result_word, head_observed, head_cause)

            if head_result_word == "failed":
                base_lane_name = f"{lane_name}-base"
                base_lane_root = lane_root / base_lane_name
                base_db_root = base_lane_root / "db"
                base_runner_work = base_lane_root / "runner"
                base_scratch_tuple = (str(base_db_root), str(base_runner_work))
                base_handle = dashboard.seed(base_db_root, base_lane_name, run_id, env)
                try:
                    base_before = qa_fixture_db.aggregate(base_handle, env=env)
                    verified_base_title = dashboard._title(base_handle, repo)
                    base_after = qa_fixture_db.aggregate(base_handle, env=env)
                    base_data_record = qa_fixture_db.evidence(base_handle, base_before, base_after)
                finally:
                    dashboard.reset(base_handle, env)

                base_probe_job = qa_env_manifest.probe_job_for(
                    arm.provider, qa_config, base_lane_name, run_id, browser=True,
                )
                base_brief = _blinded_brief(arm.provider, base_probe_job, blinded_payload)
                base_lane = Lane(
                    lane_id=base_lane_name,
                    brief=base_brief,
                    repo=repo,
                    base_ref=work.base_commit,
                    environment_name=arm.environment,
                    model=arm.model,
                    commits=(work.base_commit,),
                )
                base_records = _observation_records(
                    transport,
                    case.kind,
                    base_data_record,
                    probes_key="base_probes",
                    browser_key="base_browser_reports",
                )
                base_outcome = _run_provider_adapter(
                    provider=arm.provider,
                    agent_tag=f"{case.case_id}-base",
                    lane=base_lane,
                    lane_root=base_lane_root,
                    probe_job=base_probe_job,
                    qa_config=qa_config,
                    base_commit=work.base_commit,
                    transport=transport,
                    records=base_records,
                    fault=ArmFault(),
                )
                base_obs_for_manifest = base_outcome.observations or Observations(
                    capabilities=tuple(caps.Capability(name, caps.UNVERIFIED, "base launch failed") for name in CAPABILITIES),
                    data=(),
                    browser=(),
                    complete=False,
                    diagnostics=(base_outcome.launch_error or "base launch failed",),
                )
                base_env_manifest = qa_env_manifest.build_manifest(
                    base_probe_job,
                    base_obs_for_manifest,
                    claims,
                    origin="rehearsal",
                    scratch=ScratchResources(lane=base_lane_name, run_id=run_id, paths=base_scratch_tuple),
                )
                qa_env_manifest.scope_for_lane(
                    base_env_manifest,
                    lane=base_lane_name,
                    run_id=run_id,
                    runner=arm.provider,
                    origin="rehearsal",
                    env=env,
                )
                base_boot_check = _cap_check(base_outcome.observations, caps.APP_SERVICES, "base boot unverified")
                base_fixture_check = _cap_check(base_outcome.observations, caps.FIXTURES, "base fixture unverified")
                base_artifacts_cap_check = _cap_check(
                    base_outcome.observations, caps.ARTIFACTS, "base artifacts unverified",
                )
                base_browser_issue = _browser_failure(base_outcome.observations)

                if base_outcome.launch_error is not None:
                    lane_rows.append(make_lane_row(
                        2, "regression", work.base_commit, "gap", reason="launch-failed", offset=1.0,
                    ))
                else:
                    base_browser_report: Mapping[str, object] = (
                        base_outcome.observations.browser[0]
                        if base_outcome.observations is not None and base_outcome.observations.browser
                        else {}
                    )
                    base_blocker = _collected_blocker(
                        base_outcome.observations,
                        base_env_manifest,
                        boot_check=base_boot_check,
                        fixture_check=base_fixture_check,
                        artifacts_check=base_artifacts_cap_check,
                        browser_issue=base_browser_issue,
                        doctor_status=200,
                        observed_title=verified_base_title,
                    )
                    if base_blocker is not None:
                        base_result_word, base_status = "inconclusive", "BLOCKED"
                        base_observed = base_blocker
                    else:
                        base_result_word, base_status = "verified", "PASS"
                        base_observed = f"ticket title matched {verified_base_title}"

                    _stage_lane_evidence(
                        storage, repo=repo, run_id=run_id, lane_no=2, kind="regression",
                        commit=work.base_commit, base_commit=work.base_commit, scenario_id=scenario.id,
                        scenario_result=base_result_word, lane_status=base_status, observed=base_observed,
                        browser_report=base_browser_report,
                    )
                    base_artifact_check = Check(True, "base bundle collected")
                    try:
                        collected_base = qa_evidence.collect(
                            run_id, 2, storage=storage, repo=repo, ticket=ticket_slot, root=evidence_root,
                        )
                    except EvidenceRefused as exc:
                        base_artifact_check = Check(False, str(exc))
                        collected_base = None
                    if isinstance(collected_base, dict):
                        if not base_artifacts_cap_check.ok:
                            base_artifact_check = base_artifacts_cap_check
                        base_folder = qa_evidence.lane_dir(evidence_root, repo, ticket_slot, run_id, 2)
                        base_manifest = json.loads((base_folder / MANIFEST_NAME).read_bytes())
                        lane_evidences.append(LaneEvidence(
                            lane=2, commit=work.base_commit, method=str(collected_base["method"]),
                            result=collected_base, manifest=base_manifest,
                        ))
                        lane_rows.append(make_lane_row(
                            2, "regression", work.base_commit, "reported", result=collected_base,
                            agent_id=base_outcome.agent_id, agent_url=base_outcome.agent_url, offset=1.0,
                        ))
                        base_app = ScenarioResult(scenario.id, base_result_word, base_observed, None)
                        base_checks = LaneChecks(
                            boot=base_boot_check,
                            fixture=base_fixture_check,
                            app=base_app,
                            artifact=base_artifact_check,
                        )
                    else:
                        lane_rows.append(make_lane_row(
                            2, "regression", work.base_commit, "gap", reason="evidence-refused",
                            agent_id=base_outcome.agent_id, agent_url=base_outcome.agent_url, offset=1.0,
                        ))
                        base_checks = LaneChecks(
                            boot=base_boot_check,
                            fixture=base_fixture_check,
                            app=None,
                            artifact=base_artifact_check,
                        )

    audit_verdict = qa_audit.audit(
        lane_evidences, work.proof_budget.asked, start_commit=work.revision, current_head=work.revision,
    )
    decision_raw = qa_cloud.decide(lane_rows, detail_obj)
    audited_decision = qa_cloud.audited(decision_raw, audit_verdict, work.revision, work.revision)
    if isinstance(audited_decision, qa_cloud.Stale):
        raise ValueError("unexpected stale rehearsal head")

    audit_clean = audit_verdict == "clean"
    audit_gaps = () if audit_clean else tuple(gap.kind for gap in audit_verdict)
    environment_ready = boot_check.ok and fixture_check.ok and env_manifest.parity and browser_issue is None

    if (
        audited_decision.result == "PASS"
        and audit_clean
        and head_app is not None
        and head_app.result == "verified"
        and artifact_check.ok
        and (fault.always_pass or environment_ready)
    ):
        scenario_prediction: Attribution | str = "verified"
        attribution_cause = "verified"
        attribution_role: str | None = None
    else:
        head_checks = LaneChecks(
            boot=boot_check,
            fixture=fixture_check,
            app=head_app,
            artifact=artifact_check,
            gaps=() if audit_clean else audit_verdict,
        )
        attribution = qa_attribution.attribute_failure(head_checks, base_checks)
        scenario_prediction = attribution
        attribution_cause = attribution.cause
        attribution_role = attribution.role

    identity = RunIdentity(
        repo=repo.lower(),
        run_id=run_id,
        head=work.revision,
        base_commit=work.base_commit,
        current_head=work.revision,
    )
    classified = ClassifiedRun(
        identity=identity,
        runner=arm.provider,
        result=audited_decision.result,
        scenarios={scenario.id: scenario_prediction},
        audit=audit_verdict,
    )
    truth_row = ScenarioTruth(
        identity=identity,
        scenario_id=scenario.id,
        case_hash=scenario.fingerprint(),
        result=case.expected_result,
        judged_by=case.judged_by,
        judged_at=_TRIAL_BASE_TS,
        in_assigned_scope=True,
    )

    run_state = "reported" if (evidence_state == "collected" and audited_decision.result in ("PASS", "FAIL")) else "failed"
    job_detail = {
        "head": work.revision,
        "base_commit": work.base_commit,
        "scope": work.grading_rules.scope,
        "runner": arm.provider,
        "arm": arm_role,
        "run_id": run_id,
        "pr_number": int(issue),
        "scenarios": [s.id for s in work.scenarios],
        "live": [s.canonical_payload() for s in work.scenarios],
        "grading_rules": work.grading_rules.canonical_payload(),
        "regression": list(work.grading_rules.regression),
        "new": list(work.grading_rules.new),
        "require_clean_audit": work.grading_rules.require_clean_audit,
    }
    job_row = {
        "id": job_id,
        "repo": repo.lower(),
        "ticket_id": ticket_slot,
        "head": work.revision,
        "action": "qa",
        "state": "done" if run_state == "reported" else "failed",
        "attempt": 1,
        "created_at": started_at,
        "finished_at": finished_at,
        "detail": job_detail,
    }
    run_row = {
        "job_id": job_id,
        "run_id": run_id,
        "repo": repo.lower(),
        "ticket_id": ticket_slot,
        "head": work.revision,
        "round": 1,
        "attempt": 1,
        "scope": work.grading_rules.scope,
        "runner": arm.provider,
        "arm": arm_role,
        "state": run_state,
        "result": audited_decision.result,
        "reason": outcome.launch_error or (evidence_state if evidence_state != "collected" else None),
        "started_at": started_at,
        "finished_at": finished_at,
    }
    serialized_lanes = [
        {
            "job_id": row.job_id,
            "run_id": row.run_id,
            "lane_id": row.lane_id,
            "kind": row.kind,
            "slice": row.slice,
            "runner": row.runner,
            "attempt": row.attempt,
            "state": row.state,
            "reason": row.reason,
            "started_at": row.started_at,
            "finished_at": finished_at,
            "launch_called_at": row.launch_called_at,
            "agent_id": row.agent_id,
        }
        for row in lane_rows
    ]
    arm_record = ArmRecord(
        case_id=case.case_id,
        provider=arm.provider,
        arm=arm_role,
        order_index=order_index,
        run_id=run_id,
        decision=audited_decision.result,
        audit_clean=audit_clean,
        audit_gaps=audit_gaps,
        attribution_cause=attribution_cause,
        attribution_role=attribution_role,
        evidence_state=evidence_state,
        launch_error=outcome.launch_error,
        adapter_version=outcome.adapter_version,
        adapter_machine=outcome.adapter_machine,
        stopped=outcome.stopped,
        manifest_parity=env_manifest.parity,
        manifest_complete=env_manifest.complete,
        observations_complete=bool(outcome.observations and outcome.observations.complete),
        db_isolated=db_isolated,
        db_reset_verified=db_reset_verified,
    )
    return {
        "job": job_row,
        "run": run_row,
        "lanes": serialized_lanes,
        "evidence": classified,
        "truth": truth_row,
        "manifest": env_manifest.receipt(),
        "arm_record": arm_record,
        "delivered_brief": outcome.delivered_brief,
        "scratch_paths": scratch_tuple,
    }


def rehearse(
    manifest: TrialManifest,
    *,
    root: Path,
    fixtures_dir: Path | None = None,
    arm_overrides: Mapping[tuple[str, str], ArmFault] | None = None,
    env: Mapping[str, str] | None = None,
) -> TrialLedger:
    active_env = os.environ if env is None else env
    trial_root = Path(os.path.abspath(root))
    state_dirs = qa_env_manifest.production_state_dirs(active_env, None)
    if qa_env_manifest.overlaps_production_state(trial_root, state_dirs):
        raise ValueError("trial root overlaps production state")

    transports = _load_transports(fixtures_dir)
    manifest_digest = json.loads(render(manifest))["manifest_digest"]
    qa_config = _qa_config_for(manifest)
    blinded_payload = manifest.blinded_case_payload()
    overrides = arm_overrides or {}

    execution_order: list[dict[str, object]] = []
    jobs: list[dict[str, object]] = []
    qa_runs: list[dict[str, object]] = []
    qa_lanes: list[dict[str, object]] = []
    evidence_rows: list[ClassifiedRun] = []
    truth_rows: list[ScenarioTruth] = []
    manifests: list[dict[str, object]] = []
    arm_records: list[ArmRecord] = []
    delivered_briefs: dict[tuple[str, str], str] = {}
    scratch_paths: dict[tuple[str, str], tuple[str, ...]] = {}

    for case_index, case in enumerate(manifest.cases):
        ordered_arms = _counterbalanced_order(manifest.arms, case_index)
        execution_order.append({"case_id": case.case_id, "order": [arm.provider for arm in ordered_arms]})
        for order_index, arm in enumerate(ordered_arms):
            arm_role = "primary" if order_index == 0 else "shootout"
            fault = overrides.get((case.case_id, arm.provider), ArmFault())
            result = _rehearse_arm(
                manifest=manifest,
                case=case,
                arm=arm,
                arm_role=arm_role,
                order_index=order_index,
                case_index=case_index,
                trial_root=trial_root,
                qa_config=qa_config,
                blinded_payload=blinded_payload,
                transport=transports[arm.provider],
                fault=fault,
                env=active_env,
            )
            jobs.append(result["job"])
            qa_runs.append(result["run"])
            qa_lanes.extend(result["lanes"])
            evidence_rows.append(result["evidence"])
            truth_rows.append(result["truth"])
            manifests.append(result["manifest"])
            arm_records.append(result["arm_record"])
            delivered_briefs[(case.case_id, arm.provider)] = result["delivered_brief"]
            scratch_paths[(case.case_id, arm.provider)] = result["scratch_paths"]

    return TrialLedger(
        manifest_digest=manifest_digest,
        execution_order=tuple(execution_order),
        jobs=tuple(jobs),
        qa_runs=tuple(qa_runs),
        qa_lanes=tuple(qa_lanes),
        evidence=tuple(evidence_rows),
        truth=tuple(truth_rows),
        manifests=tuple(manifests),
        arm_records=tuple(arm_records),
        delivered_briefs=MappingProxyType(delivered_briefs),
        scratch_paths=MappingProxyType(scratch_paths),
    )


def render_ledger(ledger: TrialLedger) -> str:
    payload = {
        "schema_version": ledger.schema_version,
        "manifest_digest": ledger.manifest_digest,
        "execution_order": list(ledger.execution_order),
        "arm_records": [asdict(record) for record in ledger.arm_records],
        "manifests": list(ledger.manifests),
        "gate_effect": ledger.gate_effect,
        "github_comments": ledger.github_comments,
    }
    return _checked_json(payload)


@dataclass(frozen=True)
class ProviderScore:
    detection: str
    unsupported_findings: str
    false_passes: str
    false_failures: str
    matched_accuracy: str
    first_return: str
    evidence_valid: str
    reproducible_evidence: str
    audit_gaps: int
    refused_evidence: int
    launch_failures: int
    confusion: dict[str, dict[str, int]]


@dataclass(frozen=True)
class TrialEvaluation:
    manifest_digest: str
    min_useful_effect: float
    coverage_runs: int
    comparable_pairs: int
    agreed_pairs: int
    disagreed_pairs: int
    excluded: dict[str, int]
    paired: qa_provider_eval.ComparisonVerdict
    providers: dict[str, ProviderScore]


def _trial_pairs(
    manifest: TrialManifest, ledger: TrialLedger, until: datetime,
) -> tuple[qa_provider_eval.MatchedComparison, list[eval_qa_attribution.OperatorRuling]]:
    cases = {case.case_id: case for case in manifest.cases}
    jobs = {job["id"]: job for job in ledger.jobs}
    records = {record.run_id: record for record in ledger.arm_records}
    evidence = {run.identity.run_id: run for run in ledger.evidence}
    truth = {row.identity.run_id: row for row in ledger.truth}
    (scenario,) = manifest.assignment.scenarios
    participants = {arm.provider.lower() for arm in manifest.arms}
    rulings = []
    candidates = []
    for run in ledger.qa_runs:
        record = records[run["run_id"]]
        case = cases[record.case_id]
        audit = evidence[record.run_id]
        if record.provider != run["runner"] or audit.runner != record.provider:
            raise ValueError("trial provider mismatch")
        ruling = truth.get(record.run_id)
        if (
            ruling is None or ruling.identity != audit.identity or ruling.result != case.expected_result
            or ruling.scenario_id != scenario.id or ruling.case_hash != scenario.fingerprint()
            or ruling.in_assigned_scope is not True or ruling.judged_at > until.timestamp()
            or ruling.judged_by != case.judged_by or not case.judged_by.strip()
            or case.judged_by.strip().lower() in participants
        ):
            raise ValueError("trial truth mismatch")
        rulings.append(eval_qa_attribution.OperatorRuling(
            ruling.identity, case.judged_by, case.expected_result, {scenario.id: case.expected_cause},
        ))
        if run["state"] == "failed":
            run = dict(run, state="unreported")
        candidates.append(qa_provider_eval.candidate_from_rows(
            jobs[run["job_id"]], run, truth_result=case.expected_result, evidence_valid=record.reproducible,
        ))

    return qa_provider_eval.compare_matched_pairs(candidates), rulings


def evaluate(manifest: TrialManifest, ledger: TrialLedger, *, min_useful_effect: float = 0.10) -> TrialEvaluation:
    if ledger.manifest_digest != json.loads(render(manifest))["manifest_digest"]:
        raise ValueError("trial manifest mismatch")
    left, right = (arm.provider for arm in manifest.arms)
    until = datetime.fromtimestamp(max(run["finished_at"] for run in ledger.qa_runs), UTC)
    matched, rulings = _trial_pairs(manifest, ledger, until)
    paired = qa_provider_eval.compare_paired(matched, left, right, min_useful_effect)
    with tempfile.TemporaryDirectory(prefix="qa-trial-eval-") as scratch:
        fixture = Path(scratch) / "ledger.json"
        fixture.write_text(json.dumps({
            "jobs": ledger.jobs, "qa_runs": ledger.qa_runs, "qa_lanes": ledger.qa_lanes,
        }), encoding="utf-8")
        report = qa_provider_eval.provider_report(
            until=until, limit=len(ledger.jobs), min_useful_effect=min_useful_effect,
            fixture=fixture, evidence=ledger.evidence, truth=ledger.truth,
        )

    defects = sum(case.expected_result == "FAIL" for case in manifest.cases)
    clean = sum(case.expected_result == "PASS" for case in manifest.cases)
    scores = {}
    for provider in (left, right):
        arms = [record for record in ledger.arm_records if record.provider == provider]
        metrics = report.providers[provider]
        accuracy = matched.matched_accuracy_by_runner.get(provider)
        attribution = eval_qa_attribution.build(ledger.evidence, rulings, runner=provider)
        confusion: dict[str, dict[str, int]] = {}
        for (actual, predicted), count in attribution.confusion.items():
            confusion.setdefault(actual, {})[predicted] = count
        scores[provider] = ProviderScore(
            detection=f"{metrics.outcomes.get('true_fail', 0)}/{defects}",
            unsupported_findings=f"{metrics.outcomes.get('false_alarm', 0)}/{clean}",
            false_passes=str(attribution.false_passes),
            false_failures=str(attribution.false_failures),
            matched_accuracy=f"{accuracy.correct}/{accuracy.scored}" if accuracy else "0/0",
            first_return=f"{metrics.first_return.successes}/{metrics.first_return.total}",
            evidence_valid=f"{metrics.evidence_valid.successes}/{metrics.evidence_valid.total}",
            reproducible_evidence=f"{sum(record.reproducible for record in arms)}/{len(arms)}",
            audit_gaps=sum(not record.audit_clean for record in arms),
            refused_evidence=sum(record.evidence_state == "evidence-refused" for record in arms),
            launch_failures=sum(record.launch_error is not None for record in arms),
            confusion=confusion,
        )
    return TrialEvaluation(
        ledger.manifest_digest, min_useful_effect, matched.coverage_runs, matched.comparable_pairs,
        matched.agreed_pairs, matched.disagreed_pairs, matched.excluded, paired, scores,
    )


def render_evaluation(evaluation: TrialEvaluation) -> str:
    return _checked_json({
        "schema_version": 1,
        "source": "offline-rehearsal",
        **asdict(evaluation),
        "operator_runbook": {
            "readiness": [
                "Compare the manifest digest with tests/fixtures/qa_provider_trial/manifest.sha256.",
                "Run scripts/qa_provider_trial.py with rehearse and evaluate offline.",
                "Require both arms to verify the clean case, detect the defect and block on the failed doctor.",
                "Check host capability parity, blinded inputs, doctor health and isolated database reset.",
                "Enforce the frozen timeout and result and bundle byte limits on each arm.",
                "Keep the canary outside the merge gate with no production writes or duplicate reviews.",
            ],
            "opt_in": "Disabled by default. Require explicit operator opt-in and human approval of a spend cap.",
            "default_launches": 0,
            "max_launches_per_provider": 1,
            "budget": "One clean pair only. Count failed starts. No retries or extra lanes. Default spend is zero.",
            "stop_conditions": [
                "Stop at the launch or spend cap, timeout, failed boot, launch error or operator cancellation.",
                "Stop on a false pass, unsupported finding, audit gap or refused evidence.",
                "Cancel both arms immediately if isolation, blinding or redaction fails.",
            ],
        },
    })


class _TrialParser(argparse.ArgumentParser):
    def error(self, message):
        super().error("invalid trial arguments")


def main(argv: list[str] | None = None) -> int:
    parser = _TrialParser(prog="qa_provider_trial.py", description="Freeze, rehearse and score offline dashboard QA.")
    commands = parser.add_subparsers(dest="command", required=True)
    manifest_cmd = commands.add_parser("manifest")
    manifest_cmd.add_argument("--format", choices=("json",), default="json")
    for name in ("rehearse", "evaluate"):
        command = commands.add_parser(name)
        command.add_argument("--format", choices=("json",), default="json")
        command.add_argument("--fixtures", type=Path)
    args = parser.parse_args(argv)
    try:
        manifest = build_manifest()
        if args.command == "manifest":
            print(render(manifest))
        else:
            with tempfile.TemporaryDirectory(prefix="qa-trial-") as scratch_dir:
                ledger = rehearse(manifest, root=Path(scratch_dir), fixtures_dir=args.fixtures)
                if args.command == "evaluate":
                    print(render_evaluation(evaluate(manifest, ledger)))
                else:
                    print(render_ledger(ledger))
    except (ValueError, OSError):
        parser.exit(2, "unsafe trial manifest\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
