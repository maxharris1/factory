from __future__ import annotations

import contextlib
import json
import os
import signal
import subprocess
from collections import defaultdict
from collections.abc import Callable, Iterable, Sequence
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from lib import qa_browser_evidence, qa_capabilities as caps, qa_env, qa_fixture_db, qa_smoke
from lib.factory_md import QA_RUNNERS, QaConfig, QaLane, QaRunner
from lib.qa_cloud import Detail, LaneRow, RunPlan, decide
from lib.qa_env_manifest import (
    COMPARABLE_RECEIPT_KEYS,
    ClaimRequirement,
    EnvironmentManifest,
    OptionalProbe,
    ScratchResources,
    build_manifest,
    probe_job_for,
    scope_for_lane,
)
from lib.qa_observations import Observations, ProbeJob, read_observations
from lib.qa_runners import Lane, UsageLimit, claude_cloud, cursor_cloud
from lib.qa_runners.cursor_cloud import CursorCloudConfig, CursorCloudRunner
from lib.queue import job_from_row
from tests.conftest import sandbox_env
from tests.cursor_api_fake import CursorApiFake
from tests.test_local_qa_capabilities import (
    SEEDED_BODY,
    SUBMITTED_BODY,
    _api_get_notes,
    _api_submit,
    _boot_lane,
    _seed_notes,
)
from tests.test_qa_brief import fenced_json, sections
from tests.test_qa_claude_cloud import _lane as _claude_lane, _runner as _claude_runner
from tests.test_qa_cloud import Lab, _ready_thread, brief_ids, s_id

CURSOR_KEY = "test-cursor-parity-key"
DEFAULT_CLAIMS = (
    ClaimRequirement("seeded-note-journey", (caps.APP_SERVICES, caps.FIXTURES, caps.DATASTORE)),
    ClaimRequirement("browser-submit-journey", (caps.APP_SERVICES, caps.BROWSER)),
    ClaimRequirement("artifact-evidence", (caps.ARTIFACTS,)),
)


def _qa(boot: str = "python tests/fixtures/local_parity/app.py", *, profile: str = "full-stack") -> QaConfig:
    return QaConfig(
        runners=tuple(QaRunner(name, "qa-prod") for name in QA_RUNNERS),
        lane=QaLane(boot=boot, base_url="http://127.0.0.1:3000"),
        profile=profile,
        fixtures_load="seed notes" if profile != "none" else None,
    )


class _BrowserContext:
    def __init__(self, fail_signals: Iterable[str] = ()) -> None:
        self._listeners: dict[str, list[Callable[[object], None]]] = defaultdict(list)
        self._fail_signals = frozenset(fail_signals)

    def on(self, signal: str, callback: Callable[[object], None]) -> None:
        if signal in self._fail_signals:
            raise NotImplementedError(signal)
        self._listeners[signal].append(callback)

    def remove_listener(self, signal: str, callback: Callable[[object], None]) -> None:
        self._listeners[signal].remove(callback)

    def emit(self, signal: str, payload: object) -> None:
        for callback in list(self._listeners[signal]):
            callback(payload)


def _comparable(receipt: dict[str, object]) -> dict[str, object]:
    return {key: receipt[key] for key in COMPARABLE_RECEIPT_KEYS}


def _seeded_journey_stream(
    tmp_path: Path,
    lane_no: int,
    job: ProbeJob,
    *,
    fail_signals: Iterable[str] = (),
    probe_overrides: dict[str, tuple[bool, str]] | None = None,
    probe_sequences: dict[str, Sequence[tuple[bool, str]]] | None = None,
    omit_probes: Iterable[str] = (),
    emit_browser: bool = True,
) -> bytes:
    overrides = probe_overrides or {}
    sequences = probe_sequences or {}
    active = set(job.probes) - set(omit_probes)
    records: list[dict[str, object]] = []

    def add_probe(capability: str, ok: bool, detail: str) -> None:
        if capability not in active:
            return
        if capability in sequences:
            for seq_ok, seq_detail in sequences[capability]:
                records.append({"kind": "probe", "capability": capability, "ok": seq_ok, "detail": seq_detail})
            return
        ok, detail = overrides.get(capability, (ok, detail))
        records.append({"kind": "probe", "capability": capability, "ok": ok, "detail": detail})

    with _boot_lane(tmp_path, lane_no=lane_no, run_id=job.run_id) as booted:
        status, seeded_notes = _api_get_notes(booted.url)
        assert status == 200 and seeded_notes == [{"id": 1, "body": SEEDED_BODY}]
        add_probe(caps.APP_SERVICES, True, "fixture app responded 200")
        add_probe(caps.FIXTURES, True, "seeded note readable over API")

        baseline = qa_fixture_db.aggregate(booted.handle, env=booted.env)
        context = _BrowserContext(fail_signals=fail_signals)
        page = SimpleNamespace(context=context, viewport_size={"width": 1280, "height": 720})
        expected = [{"kind": "response", "method": "POST", "resource_type": "fetch", "status": 201}]
        with qa_browser_evidence.capture_action(page, "click", expected=expected) as browser_report:
            note_id = _api_submit(booted, SUBMITTED_BODY)
            req = SimpleNamespace(method="POST", resource_type="fetch", is_navigation_request=lambda: False)
            context.emit("response", SimpleNamespace(request=req, status=201))
        if emit_browser and caps.BROWSER in active:
            records.append({"kind": "browser", **browser_report})
            add_probe(caps.BROWSER, True, "browser events captured")

        assert qa_fixture_db.rows(booted.handle, "notes", where={"id": note_id}, env=booted.env) == [
            {"id": note_id, "body": SUBMITTED_BODY}
        ]
        first_pass = qa_fixture_db.aggregate(booted.handle, env=booted.env)
        assert first_pass != baseline
        qa_fixture_db.restore(booted.handle, env=booted.env)
        assert qa_fixture_db.aggregate(booted.handle, env=booted.env) == baseline
        assert _api_submit(booted, SUBMITTED_BODY) == note_id
        assert qa_fixture_db.aggregate(booted.handle, env=booted.env) == first_pass

        if caps.DATASTORE in active:
            records.append({"kind": "data", **qa_fixture_db.evidence(booted.handle, baseline, first_pass)})
            add_probe(caps.DATASTORE, True, "record queried, restored and replayed")
        add_probe(caps.ARTIFACTS, True, "evidence recorded")

    records.append({"kind": "done"})
    return "".join(json.dumps(record, sort_keys=True) + "\n" for record in records).encode("utf-8")


def _collect_for_adapter(
    tmp_path: Path, runner_name: str, job: ProbeJob, raw: bytes, qa: QaConfig, *, browser: bool
) -> Observations:
    if runner_name == "local-docker":
        return read_observations(job, raw, qa, browser=browser)
    if runner_name == "claude-cloud":
        runner, _ = _claude_runner(tmp_path / "claude")
        launched = runner.launch(_claude_lane(f"lane-{job.lane}"))
        chunks = iter([raw, None])
        return claude_cloud.collect_observations(
            runner, launched.agent_id, job, qa, lambda: next(chunks, None), browser=browser
        )
    if runner_name == "cursor-cloud":
        messages = [
            {"id": f"m-{idx}", "type": "assistant_message", "text": f"{cursor_cloud.OBSERVATION_PREFIX} {line}"}
            for idx, line in enumerate(raw.decode("utf-8").splitlines(), start=1)
        ]
        with CursorApiFake(expected_key=CURSOR_KEY) as fake:
            cfg = CursorCloudConfig(api_base=fake.base_url, timeout_seconds=2.0, work_root=tmp_path / "cursor")
            runner = CursorCloudRunner(cfg, environ={"CURSOR_API_KEY": CURSOR_KEY})
            lane = Lane(
                lane_id=f"{job.run_id}:{job.lane}:1",
                brief=cursor_cloud.cursor_probe_prompt(job),
                repo="maxharris1/factory",
                base_ref="main",
                environment_name="factory",
                model=None,
            )
            agent_id = runner.launch(lane).agent_id
            fake.set_conversation(agent_id, messages)
            entries = runner.activity(agent_id)
        return read_observations(job, cursor_cloud.cursor_observation_lines(entries), qa, browser=browser)
    raise AssertionError(f"unexpected runner {runner_name!r}")


def _run_adapter_manifest(
    tmp_path: Path,
    runner_name: str,
    lane_no: int,
    qa: QaConfig,
    claims: Sequence[ClaimRequirement],
    *,
    browser: bool = True,
    optional: Iterable[str] = (),
    fail_signals: Iterable[str] = (),
    probe_overrides: dict[str, tuple[bool, str]] | None = None,
    probe_sequences: dict[str, Sequence[tuple[bool, str]]] | None = None,
    omit_probes: Iterable[str] = (),
    emit_browser: bool = True,
) -> tuple[Observations, EnvironmentManifest]:
    adapter_root = tmp_path / f"{runner_name}-{lane_no}"
    adapter_root.mkdir(parents=True, exist_ok=True)
    job = probe_job_for(runner_name, qa, str(lane_no), f"run-{runner_name}-{lane_no}", browser=browser)
    raw = _seeded_journey_stream(
        adapter_root,
        lane_no,
        job,
        fail_signals=fail_signals,
        probe_overrides=probe_overrides,
        probe_sequences=probe_sequences,
        omit_probes=omit_probes,
        emit_browser=emit_browser,
    )
    obs = _collect_for_adapter(adapter_root, runner_name, job, raw, qa, browser=browser)
    return obs, build_manifest(job, obs, claims, optional=optional)


def _run_smoke_script(qa: QaConfig, cwd: Path, *, timeout: float) -> tuple[bool, str, str]:
    with subprocess.Popen(
        ["sh", "-c", qa_smoke._script(qa)],
        cwd=cwd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    ) as proc:
        try:
            stdout, _ = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGKILL)
            stdout, _ = proc.communicate()
            return False, f"smoke script timed out after {timeout:.1f}s", stdout
        finally:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGKILL)
    if proc.returncode == 0:
        return True, "smoke script passed after delayed readiness", stdout
    return False, f"smoke script exited {proc.returncode}", stdout


def test_same_seeded_journey_yields_comparable_receipts(tmp_path: Path) -> None:
    qa = _qa()
    receipts: dict[str, dict[str, object]] = {}
    for lane_no, runner_name in enumerate(QA_RUNNERS, start=1):
        obs, manifest = _run_adapter_manifest(tmp_path, runner_name, lane_no, qa, DEFAULT_CLAIMS)
        assert obs.data and obs.browser
        assert manifest.complete is True and manifest.parity is True
        assert manifest.untestable == () and manifest.missing_optional == () and manifest.diagnostics == ()
        assert {cap.name: cap.status for cap in manifest.capabilities} == dict.fromkeys(
            (caps.APP_SERVICES, caps.FIXTURES, caps.DATASTORE, caps.BROWSER, caps.ARTIFACTS), caps.MEASURED
        )
        receipt = manifest.receipt()
        json.dumps(receipt, allow_nan=False)
        receipts[runner_name] = receipt

    comparable = [_comparable(receipts[name]) for name in QA_RUNNERS]
    assert comparable[0] == comparable[1] == comparable[2]
    for field in ("runner", "lane", "run_id"):
        assert len({receipt[field] for receipt in receipts.values()}) == len(QA_RUNNERS)


def test_missing_required_service_explains_why_a_claim_cannot_be_tested(tmp_path: Path) -> None:
    docker_qa = _qa(boot="docker compose up")
    assert probe_job_for("local-docker", docker_qa, "1", "run-1", browser=True).limitations == ()
    docker_receipts: dict[str, dict[str, object]] = {}
    docker_manifests: dict[str, EnvironmentManifest] = {}
    for lane_no, runner_name in enumerate(QA_RUNNERS, start=1):
        _, manifest = _run_adapter_manifest(tmp_path / "docker", runner_name, lane_no, docker_qa, DEFAULT_CLAIMS)
        docker_manifests[runner_name] = manifest
        docker_receipts[runner_name] = manifest.receipt()

    assert docker_manifests["local-docker"].parity is True and docker_manifests["local-docker"].untestable == ()
    for cloud in ("claude-cloud", "cursor-cloud"):
        receipt = docker_receipts[cloud]
        assert docker_manifests[cloud].parity is False
        assert receipt["untestable"] == {
            "seeded-note-journey": {caps.APP_SERVICES: caps.UNAVAILABLE, caps.DATASTORE: caps.UNAVAILABLE},
            "browser-submit-journey": {caps.APP_SERVICES: caps.UNAVAILABLE},
        }
        explanations = receipt["explanations"]
        assert isinstance(explanations, dict) and "artifact-evidence" not in explanations
        for claim_name in ("seeded-note-journey", "browser-submit-journey"):
            explanation = explanations[claim_name]
            assert explanation.startswith(f"{claim_name} cannot be tested:")
            assert "Docker" in explanation and cloud in explanation
    assert _comparable(docker_receipts["claude-cloud"]) == _comparable(docker_receipts["cursor-cloud"])
    assert docker_receipts["claude-cloud"]["explanations"] != docker_receipts["cursor-cloud"]["explanations"]

    secret_detail = "boot failed against https://user:pw@db.internal/app using Bearer sk-proj-1234567890abcdef1234"
    _, failed = _run_adapter_manifest(
        tmp_path / "failed-service",
        "local-docker",
        10,
        _qa(),
        DEFAULT_CLAIMS,
        probe_overrides={caps.APP_SERVICES: (False, secret_detail)},
    )
    assert failed.parity is False
    failed_reason = failed.receipt()["explanations"]["seeded-note-journey"]
    assert failed_reason.startswith("seeded-note-journey cannot be tested:")
    assert caps.APP_SERVICES in failed_reason and caps.UNAVAILABLE in failed_reason and "local-docker" in failed_reason
    assert "[redacted-url]" in failed_reason
    for secret in ("sk-proj-", "db.internal", "user:pw"):
        assert secret not in failed_reason

    _, omitted = _run_adapter_manifest(
        tmp_path / "omitted-fixture", "local-docker", 11, _qa(), DEFAULT_CLAIMS, omit_probes=(caps.FIXTURES,)
    )
    assert omitted.parity is False
    assert omitted.receipt()["untestable"] == {"seeded-note-journey": {caps.FIXTURES: caps.UNVERIFIED}}
    omitted_reason = omitted.receipt()["explanations"]["seeded-note-journey"]
    assert "no probe has run" in omitted_reason and "local-docker" in omitted_reason


def test_missing_optional_probe_is_identified_separately(tmp_path: Path) -> None:
    qa = _qa()
    signal_receipts: dict[str, dict[str, object]] = {}
    for lane_no, runner_name in enumerate(QA_RUNNERS, start=1):
        _, manifest = _run_adapter_manifest(
            tmp_path / "missing-signal", runner_name, lane_no, qa, DEFAULT_CLAIMS, fail_signals=("weberror",)
        )
        assert manifest.untestable == () and manifest.parity is True
        assert [(p.name, p.status) for p in manifest.missing_optional] == [("browser:weberror", caps.UNAVAILABLE)]
        receipt = manifest.receipt()
        assert receipt["missing_optional"] == {"browser:weberror": caps.UNAVAILABLE}
        signal_receipts[runner_name] = receipt
    assert _comparable(signal_receipts[QA_RUNNERS[0]]) == _comparable(signal_receipts[QA_RUNNERS[1]])
    assert _comparable(signal_receipts[QA_RUNNERS[1]]) == _comparable(signal_receipts[QA_RUNNERS[2]])

    non_browser_claims = (
        ClaimRequirement("seeded-note-journey", (caps.APP_SERVICES, caps.FIXTURES, caps.DATASTORE)),
        ClaimRequirement("artifact-evidence", (caps.ARTIFACTS,)),
    )
    opt_receipts: dict[str, dict[str, object]] = {}
    for lane_no, runner_name in enumerate(QA_RUNNERS, start=1):
        _, manifest = _run_adapter_manifest(
            tmp_path / "optional-cap",
            runner_name,
            lane_no,
            qa,
            non_browser_claims,
            optional=(caps.BROWSER,),
            omit_probes=(caps.BROWSER,),
            emit_browser=False,
        )
        assert manifest.untestable == () and manifest.parity is True
        assert manifest.missing_optional == (OptionalProbe(caps.BROWSER, caps.UNVERIFIED, "no probe has run"),)
        receipt = manifest.receipt()
        assert receipt["missing_optional"] == {caps.BROWSER: caps.UNVERIFIED}
        opt_receipts[runner_name] = receipt
    assert _comparable(opt_receipts[QA_RUNNERS[0]]) == _comparable(opt_receipts[QA_RUNNERS[1]])
    assert _comparable(opt_receipts[QA_RUNNERS[1]]) == _comparable(opt_receipts[QA_RUNNERS[2]])


def test_manifest_and_probe_job_validation() -> None:
    qa = _qa()
    with pytest.raises(ValueError, match="unknown QA runner"):
        probe_job_for("unknown-runner", qa, "1", "run-1", browser=True)

    job = probe_job_for("local-docker", qa, "1", "run-1", browser=True)
    all_measured = tuple(
        caps.Capability(name, caps.MEASURED, "ok")
        for name in (caps.APP_SERVICES, caps.FIXTURES, caps.DATASTORE, caps.BROWSER, caps.ARTIFACTS)
    )
    obs = Observations(capabilities=all_measured, data=(), browser=(), complete=True, diagnostics=())

    with pytest.raises(ValueError, match="unknown QA runner"):
        build_manifest(ProbeJob("1", "run-1", "unknown-runner", ()), obs, DEFAULT_CLAIMS)
    with pytest.raises(ValueError, match="unknown QA capability"):
        build_manifest(job, obs, (ClaimRequirement("bad-cap", ("made-up",)),))
    with pytest.raises(ValueError, match="unknown optional QA capability"):
        build_manifest(job, obs, DEFAULT_CLAIMS, optional=("made-up",))
    with pytest.raises(ValueError, match="non-empty"):
        build_manifest(job, obs, (ClaimRequirement("   ", (caps.ARTIFACTS,)),))
    with pytest.raises(ValueError, match="duplicate claim"):
        build_manifest(job, obs, (ClaimRequirement("dup", (caps.ARTIFACTS,)), ClaimRequirement("dup", (caps.BROWSER,))))
    with pytest.raises(ValueError, match="at least one capability"):
        build_manifest(job, obs, (ClaimRequirement("empty", ()),))
    with pytest.raises(ValueError, match="both optional and required"):
        build_manifest(job, obs, DEFAULT_CLAIMS, optional=(caps.BROWSER,))

    partial_obs = Observations((caps.Capability(caps.ARTIFACTS, caps.MEASURED, "ok"),), (), (), True, ())
    with pytest.raises(ValueError, match="missing from observations"):
        build_manifest(job, partial_obs, (ClaimRequirement("needs-app", (caps.APP_SERVICES,)),))

    all_ok_inst = dict.fromkeys(("response", "requestfailed", "console", "weberror"), caps.MEASURED)
    raw_obs = Observations(
        capabilities=(
            caps.Capability(caps.APP_SERVICES, caps.UNAVAILABLE, "token sk-proj-1234567890abcdef1234", "fix it"),
            caps.Capability(caps.FIXTURES, caps.INAPPLICABLE),
            caps.Capability(caps.DATASTORE, caps.MEASURED, "ok"),
            caps.Capability(caps.BROWSER, caps.MEASURED, "ok"),
            caps.Capability(caps.ARTIFACTS, caps.MEASURED, "ok"),
        ),
        data=(),
        browser=({"instrumentation": all_ok_inst}, {"instrumentation": {**all_ok_inst, "weberror": caps.UNAVAILABLE}}),
        complete=False,
        diagnostics=(),
    )
    manifest = build_manifest(job, raw_obs, (ClaimRequirement("needs-both", (caps.APP_SERVICES, caps.FIXTURES)),))
    assert manifest.receipt()["origin"] == "rehearsal"
    assert manifest.lane_view()["missing_optional"] == {"browser:weberror": caps.UNAVAILABLE}
    assert manifest.parity is False
    assert "sk-proj-" not in manifest.receipt()["explanations"]["needs-both"]
    assert manifest.receipt()["untestable"] == {
        "needs-both": {caps.APP_SERVICES: caps.UNAVAILABLE, caps.FIXTURES: caps.INAPPLICABLE}
    }
    assert manifest.receipt()["missing_optional"] == {"browser:weberror": caps.UNAVAILABLE}


@pytest.mark.parametrize(
    ("history", "failure_detail"),
    [
        (
            [(True, "browser events captured"), (False, "browser crashed after submit")],
            "browser crashed after submit",
        ),
        (
            [(False, "browser crashed before submit"), (True, "browser events captured")],
            "browser crashed before submit",
        ),
    ],
    ids=["ok-then-fail", "fail-then-ok"],
)
def test_contradictory_browser_history_never_reports_parity(
    tmp_path: Path, history: list[tuple[bool, str]], failure_detail: str
) -> None:
    qa = _qa()
    receipts: dict[str, dict[str, object]] = {}
    for lane_no, runner_name in enumerate(QA_RUNNERS, start=1):
        _, manifest = _run_adapter_manifest(
            tmp_path,
            runner_name,
            lane_no,
            qa,
            DEFAULT_CLAIMS,
            probe_sequences={caps.BROWSER: history},
        )
        receipt = manifest.receipt()
        assert manifest.parity is False
        assert receipt["capabilities"][caps.BROWSER] == caps.UNAVAILABLE
        assert receipt["untestable"] == {"browser-submit-journey": {caps.BROWSER: caps.UNAVAILABLE}}
        explanations = receipt["explanations"]
        assert isinstance(explanations, dict)
        for testable_claim in ("seeded-note-journey", "artifact-evidence"):
            assert testable_claim not in receipt["untestable"]
            assert testable_claim not in explanations
        explanation = explanations["browser-submit-journey"]
        assert explanation.startswith("browser-submit-journey cannot be tested:")
        assert failure_detail in explanation
        assert runner_name in explanation
        receipts[runner_name] = receipt

    comparable = [_comparable(receipts[name]) for name in QA_RUNNERS]
    assert comparable[0] == comparable[1] == comparable[2]


def test_delayed_readiness_after_clean_launcher_exit(tmp_path: Path) -> None:
    delayed_ws = tmp_path / "delayed-ready"
    delayed_ws.mkdir()
    qa_delayed = QaConfig(
        runners=tuple(QaRunner(name, "qa-prod") for name in QA_RUNNERS),
        lane=QaLane(
            boot="(sleep 0.5 && touch ready) >/dev/null 2>&1 &",
            base_url="http://127.0.0.1:3000",
            doctor=("test -f ready", "touch healthy"),
        ),
        profile="full-stack",
        fixtures_load="touch seeded",
    )
    ok, detail, stdout = _run_smoke_script(qa_delayed, delayed_ws, timeout=5.0)
    assert ok is True
    assert stdout.splitlines() == ["boot", "health", "seed"]
    assert (delayed_ws / "ready").is_file()
    assert (delayed_ws / "healthy").is_file()
    assert (delayed_ws / "seeded").is_file()

    _, delayed_manifest = _run_adapter_manifest(
        tmp_path / "delayed-manifest",
        "local-docker",
        1,
        qa_delayed,
        DEFAULT_CLAIMS,
        probe_overrides={caps.APP_SERVICES: (ok, detail)},
    )
    delayed_receipt = delayed_manifest.receipt()
    assert delayed_receipt["capabilities"][caps.APP_SERVICES] == caps.MEASURED
    assert delayed_manifest.untestable == ()
    assert delayed_manifest.parity is True

    never_ws = tmp_path / "never-ready"
    never_ws.mkdir()
    qa_never = QaConfig(
        runners=tuple(QaRunner(name, "qa-prod") for name in QA_RUNNERS),
        lane=QaLane(
            boot="true",
            base_url="http://127.0.0.1:3000",
            doctor=("test -f never-ready",),
        ),
        profile="full-stack",
        fixtures_load="touch seeded",
    )
    never_ok, never_detail, never_stdout = _run_smoke_script(qa_never, never_ws, timeout=0.8)
    assert never_ok is False
    never_stages = never_stdout.splitlines()
    assert "health" in never_stages
    assert "seed" not in never_stages
    assert not (never_ws / "seeded").exists()

    _, never_manifest = _run_adapter_manifest(
        tmp_path / "never-manifest",
        "local-docker",
        2,
        qa_never,
        DEFAULT_CLAIMS,
        probe_overrides={caps.APP_SERVICES: (False, never_detail)},
    )
    never_receipt = never_manifest.receipt()
    assert never_receipt["capabilities"][caps.APP_SERVICES] == caps.UNAVAILABLE
    assert never_manifest.parity is False
    assert never_receipt["untestable"] == {
        "seeded-note-journey": {caps.APP_SERVICES: caps.UNAVAILABLE},
        "browser-submit-journey": {caps.APP_SERVICES: caps.UNAVAILABLE},
    }
    explanations = never_receipt["explanations"]
    assert isinstance(explanations, dict)
    assert "artifact-evidence" not in never_receipt["untestable"]
    assert "artifact-evidence" not in explanations
    for claim_name in ("seeded-note-journey", "browser-submit-journey"):
        explanation = explanations[claim_name]
        assert explanation.startswith(f"{claim_name} cannot be tested:")
        assert caps.APP_SERVICES in explanation
        assert caps.UNAVAILABLE in explanation
        assert never_detail in explanation
        assert "local-docker" in explanation


def test_missing_snapshot_refuses_restore_without_a_fixture(tmp_path: Path) -> None:
    lane_root = tmp_path / "no-snapshot-lane"
    home = tmp_path / "no-snapshot-home"
    lane_root.mkdir()
    home.mkdir()
    env = sandbox_env(home)
    handle = qa_fixture_db.claim(lane_root, "fixture.db", lane="1", run_id="run-no-snapshot", env=env)
    _seed_notes(handle, env)
    before = qa_fixture_db.aggregate(handle, env=env)
    before_bytes = handle.db.read_bytes()

    with pytest.raises(qa_fixture_db.FixtureRefused, match="no baseline") as exc_info:
        qa_fixture_db.restore(handle, env=env)

    assert list(handle.root.glob(".fixture-baseline-*")) == []
    assert sorted(p.name for p in handle.root.iterdir()) == sorted([qa_fixture_db.MARKER_NAME, "fixture.db"])
    assert qa_fixture_db.aggregate(handle, env=env) == before
    assert handle.db.read_bytes() == before_bytes

    qa = _qa()
    receipts: dict[str, dict[str, object]] = {}
    records = [
        {"kind": "probe", "capability": caps.APP_SERVICES, "ok": True, "detail": "fixture app responded 200"},
        {"kind": "probe", "capability": caps.FIXTURES, "ok": True, "detail": "seeded note readable over API"},
        {"kind": "probe", "capability": caps.DATASTORE, "ok": False, "detail": str(exc_info.value)},
        {"kind": "probe", "capability": caps.BROWSER, "ok": True, "detail": "browser events captured"},
        {"kind": "probe", "capability": caps.ARTIFACTS, "ok": True, "detail": "evidence recorded"},
        {"kind": "done"},
    ]
    raw = "".join(json.dumps(record, sort_keys=True) + "\n" for record in records).encode("utf-8")

    for lane_no, runner_name in enumerate(QA_RUNNERS, start=1):
        adapter_root = tmp_path / f"missing-snapshot-{runner_name}-{lane_no}"
        adapter_root.mkdir(parents=True, exist_ok=True)
        job = probe_job_for(runner_name, qa, str(lane_no), f"run-no-snapshot-{lane_no}", browser=True)
        obs = _collect_for_adapter(adapter_root, runner_name, job, raw, qa, browser=True)
        manifest = build_manifest(job, obs, DEFAULT_CLAIMS)
        receipt = manifest.receipt()
        assert manifest.complete is True
        assert manifest.parity is False
        assert receipt["capabilities"][caps.DATASTORE] == caps.UNAVAILABLE
        assert receipt["untestable"] == {"seeded-note-journey": {caps.DATASTORE: caps.UNAVAILABLE}}
        explanations = receipt["explanations"]
        assert isinstance(explanations, dict)
        for testable_claim in ("browser-submit-journey", "artifact-evidence"):
            assert testable_claim not in receipt["untestable"]
            assert testable_claim not in explanations
        explanation = explanations["seeded-note-journey"]
        assert explanation.startswith("seeded-note-journey cannot be tested:")
        assert "no baseline" in explanation
        assert runner_name in explanation
        receipts[runner_name] = receipt

    comparable = [_comparable(receipts[name]) for name in QA_RUNNERS]
    assert comparable[0] == comparable[1] == comparable[2]


def test_receipts_hold_no_secrets_or_production_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env_secret = "sentinel-env-secret-98765432"
    probe_secret = "probe-bearer-9988776655443322"
    url_pass = "sentinelpass123"
    url_host = "prod-db.sentinel.internal"
    sentinel_state = tmp_path / "prod-state-sentinel"
    sentinel_db = sentinel_state / "orch.db"

    monkeypatch.setenv("FACTORY_SENTINEL_SECRET", env_secret)
    monkeypatch.setenv("ORCH_DB", str(sentinel_db))
    monkeypatch.setenv("ORCH_STATE_DIR", str(sentinel_state))

    qa = _qa()
    forbidden = (
        env_secret,
        probe_secret,
        url_pass,
        url_host,
        str(sentinel_db),
        str(sentinel_state),
        str(qa_env.DEFAULT_STATE_REL),
        "/srv/orch",
    )
    failing_detail = (
        f"boot failed at https://sentinel-user:{url_pass}@{url_host}/v1/boot "
        f"with Bearer {probe_secret} and secret={env_secret}"
    )

    for lane_no, runner_name in enumerate(QA_RUNNERS, start=1):
        _, normal_manifest = _run_adapter_manifest(
            tmp_path / "normal", runner_name, lane_no, qa, DEFAULT_CLAIMS
        )
        assert normal_manifest.parity is True
        normal_serialized = json.dumps(normal_manifest.receipt(), sort_keys=True)
        for secret in forbidden:
            assert secret not in normal_serialized

        _, failed_manifest = _run_adapter_manifest(
            tmp_path / "failed",
            runner_name,
            lane_no + 10,
            qa,
            DEFAULT_CLAIMS,
            probe_overrides={caps.APP_SERVICES: (False, failing_detail)},
        )
        assert failed_manifest.parity is False
        failed_receipt = failed_manifest.receipt()
        failed_serialized = json.dumps(failed_receipt, sort_keys=True)
        for secret in forbidden:
            assert secret not in failed_serialized
        explanation = failed_receipt["explanations"]["seeded-note-journey"]
        assert "[redacted-url]" in explanation
        assert "[redacted]" in explanation

    assert not sentinel_db.exists()
    assert not sentinel_state.exists()


def _dispatched_manifest(plan: RunPlan, row: LaneRow, runner: str) -> EnvironmentManifest:
    status = caps.MEASURED if row.lane_no == 1 else caps.UNAVAILABLE
    cap = caps.Capability(caps.BROWSER, status, "private detail", f"repair on {runner}")
    obs = Observations((cap,), (), (), True, ("private diagnostic",))
    paths = tuple(f"/tmp/{row.lane_id}/{name}" for name in ("worktree", "fixture.db", "evidence"))
    return build_manifest(
        probe_job_for(runner, plan.qa, row.lane_id, row.run_id, browser=True),
        obs, (ClaimRequirement("submit", (caps.BROWSER,)),), origin="dispatched",
        scratch=ScratchResources(row.lane_id, row.run_id, paths),
    )


@pytest.mark.usefixtures("every_wake_reaches_grok")
def test_each_dispatched_lane_sees_only_its_own_manifest(tmp_path: Path) -> None:
    lab = Lab(tmp_path, lanes=2, gate="block")
    lab.worker.environ = {"ORCH_STATE_DIR": "/prod/state", "SENTINEL": "private value"}
    lab.worker.environment_manifest = _dispatched_manifest
    run_id = _ready_thread(lab)
    lab.tick(4)
    assert len(lab.launched()) == 2
    numbers = dict(lab.run.rows("SELECT lane_id, lane_no FROM qa_lanes"))
    for lane in lab.launched():
        block = sections(lane.brief)["Environment manifest"]
        assert "The factory dispatched this lane." in block
        assert all(item not in block for item in ("private", "/prod/state", *QA_RUNNERS))
        first = numbers[lane.lane_id] == 1
        assert fenced_json(block) == {
            "lane": lane.lane_id, "run_id": run_id, "origin": "dispatched", "complete": True,
            "parity": first, "capabilities": {caps.BROWSER: caps.MEASURED if first else caps.UNAVAILABLE},
            "missing_optional": {}, "untestable": {} if first else {"submit": [caps.BROWSER]},
            "scratch": [f"/tmp/{lane.lane_id}/{name}" for name in ("worktree", "fixture.db", "evidence")],
        }


_SCRATCH = ScratchResources("lane", "run", ("/tmp/lane",))


@pytest.mark.parametrize("change", [
    {"lane": "other"}, {"run_id": "old"}, {"runner": "cursor-cloud"}, {"scratch": None},
    {"scratch": replace(_SCRATCH, lane="other")}, {"scratch": replace(_SCRATCH, run_id="old")},
    *({"scratch": replace(_SCRATCH, paths=("/tmp/lane", path))} for path in (
        "relative/lane", "/tmp/lane/../other", "/tmp/lane-two", "/state/lane", "/database/lane",
    )),
])
def test_scope_for_lane_refuses_foreign_manifests(change: dict) -> None:
    job = ProbeJob("lane", "run", "local-docker", ())
    manifest = build_manifest(job, Observations((), (), (), True, ()), (), origin="dispatched", scratch=_SCRATCH)
    with pytest.raises(ValueError):
        scope_for_lane(
            replace(manifest, **change), lane="lane", run_id="run", runner=job.runner, origin="dispatched",
            env={"ORCH_STATE_DIR": "/state", "ORCH_DB": "/database/orch.db"},
        )


def test_scope_for_lane_refuses_scratch_aliasing_default_state(tmp_path: Path) -> None:
    state = tmp_path / qa_env.DEFAULT_STATE_REL
    state.mkdir(parents=True)
    alias = tmp_path / "scratch"
    alias.symlink_to(state, target_is_directory=True)
    job = ProbeJob("lane", "run", "local-docker", ())
    scratch = ScratchResources("lane", "run", (str(alias / "lane"),))
    manifest = build_manifest(job, Observations((), (), (), True, ()), (), scratch=scratch)
    with pytest.raises(ValueError):
        scope_for_lane(
            manifest, lane="lane", run_id="run", runner=job.runner, origin="rehearsal", env={"HOME": str(tmp_path)},
        )


@pytest.mark.parametrize(("variable", "value", "scratch"), [
    ("ORCH_DB", "{home}/link/orch.db", "prod/lane"),
    ("ORCH_DB", "{home}/link/orch.db", "link/lane"),
    ("ORCH_STATE_DIR", "{home}/lane/state", "lane"),
    ("ORCH_STATE_DIR", "~/prod", "prod/lane"),
    ("ORCH_DB", "~/prod/orch.db", "prod/lane"),
    ("ORCH_STATE_DIR", "{home}/other", ".local/state/factory/lane"),
    ("ORCH_STATE_DIR", "{home}/other", "process/.local/state/factory/lane"),
    ("ORCH_STATE_DIR", "{home}/other", "/srv/orch/lane"),
])
def test_scope_for_lane_refuses_production_overlap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, variable: str, value: str, scratch: str,
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "process"))
    (tmp_path / "link").mkdir()
    (tmp_path / "prod").mkdir()
    (tmp_path / "prod/orch.db").touch()
    (tmp_path / "link/orch.db").symlink_to(tmp_path / "prod/orch.db")
    env = {"HOME": str(tmp_path), variable: value.format(home=tmp_path)}
    job = ProbeJob("lane", "run", "local-docker", ())
    resources = replace(_SCRATCH, paths=(str(tmp_path / scratch),))
    manifest = build_manifest(job, Observations((), (), (), True, ()), (), scratch=resources)
    with pytest.raises(ValueError, match="overlaps production state"):
        scope_for_lane(manifest, lane="lane", run_id="run", runner=job.runner, origin="rehearsal", env=env)


@pytest.mark.parametrize("symlink", [False, True])
def test_worker_refuses_production_overlap_without_orch_db(tmp_path: Path, symlink: bool) -> None:
    state = tmp_path / "state"
    state.mkdir()
    if symlink:
        (tmp_path / "orch.db").symlink_to(state / "orch.db")
    lab = Lab(tmp_path if symlink else state, lanes=1)
    lab.worker.environ = {"HOME": str(tmp_path / "home")}

    def manifest(plan: RunPlan, row: LaneRow, runner: str) -> EnvironmentManifest:
        scratch = ScratchResources(row.lane_id, row.run_id, (str(state / row.lane_id / "fixture.db"),))
        return replace(_dispatched_manifest(plan, row, runner), scratch=scratch)

    lab.worker.environment_manifest = manifest
    lab.enqueue(ids=1)
    lab.tick(3)
    assert lab.launched() == []
    assert lab.lanes()[0][3:5] == ("gap", "launch-failed:ValueError")
    assert lab.header()["result"] == "BLOCKED"


def test_rehearsal_manifest_is_refused_on_a_dispatched_lane(tmp_path: Path) -> None:
    lab = Lab(tmp_path, lanes=1)
    lab.worker.environment_manifest = lambda *args: replace(_dispatched_manifest(*args), origin="rehearsal")
    job = lab.enqueue(ids=1)
    lab.tick(3)
    assert lab.launched() == []
    assert lab.lanes()[0][3:5] == ("gap", "launch-failed:ValueError")
    assert lab.header()["result"] == "BLOCKED"
    assert lab.run.rows("SELECT state FROM jobs WHERE id = ?", job) == [("done",)]


def test_dispatched_manifest_preserves_qa_outcome(tmp_path: Path) -> None:
    outcomes = []
    for enabled in (False, True):
        lab = Lab(tmp_path / str(enabled), lanes=1)
        if enabled:
            lab.worker.environment_manifest = _dispatched_manifest
        job = lab.enqueue(ids=1)
        with lab.run.queue.connect() as connection:
            row = connection.execute("SELECT * FROM jobs WHERE id = ?", (job,)).fetchone()
            detail = Detail.of(json.loads(job_from_row(row, connection).request.detail))
        lab.tick(3)
        assert ("## Environment manifest" in lab.launched()[0].brief) == enabled
        rows = lab.worker._lanes(detail.run_id)
        outcomes.append((lab.lanes(), decide(rows, detail), lab.only_comment()))
    assert outcomes[0] == outcomes[1]


def _row_scoped(calls: list, plans: list | None = None) -> Callable[[RunPlan, LaneRow, str], EnvironmentManifest]:
    def manifest(plan: RunPlan, row: LaneRow, runner: str) -> EnvironmentManifest:
        calls.append((row.runner, runner))
        if plans is not None:
            plans.append(plan)
        return _dispatched_manifest(plan, row, row.runner)
    return manifest


@pytest.mark.usefixtures("every_wake_reaches_grok")
def test_runner_fallback_manifest_follows_the_row(tmp_path: Path) -> None:
    lab = Lab(tmp_path, lanes=1, runners=("claude-cloud", "cursor-cloud"), gate="block")
    calls: list = []
    plans: list = []
    lab.worker.environment_manifest = _row_scoped(calls, plans)
    lab.fakes["claude-cloud"].launch_errors.append(UsageLimit("at limit"))
    run_id = _ready_thread(lab)
    lab.tick(3)

    assert calls == [("claude-cloud", "claude-cloud"), ("cursor-cloud", "cursor-cloud")]
    assert lab.fakes["claude-cloud"].launched == []
    [lane] = lab.fakes["cursor-cloud"].launched
    [(lane_id, scenarios, head)] = lab.run.rows("SELECT lane_id, scenarios, commit_sha FROM qa_lanes")
    assert lane.lane_id == lane_id
    assert head in lane.commits
    block = fenced_json(sections(lane.brief)["Environment manifest"])
    assert (block["lane"], block["run_id"]) == (lane_id, run_id)
    assert brief_ids(lane.brief) == {s_id(item) for item in json.loads(scenarios)}
    assert lab.lanes() == [(0, "head", 1, "reported", None, "cursor-cloud")]
    assert lab.header()["result"] == "PASS"
    assert lab.header()["runner"] == "cursor-cloud"

    lab.worker = lab.new_worker()
    lab.worker.environment_manifest = _row_scoped(calls)
    [stored] = lab.worker._lanes(run_id)
    assert stored.runner == "cursor-cloud"
    _, manifest, _ = lab.worker._lane_inputs(plans[-1], stored, stored.runner, None)
    assert manifest is not None and manifest.lane == lane_id


@pytest.mark.usefixtures("every_wake_reaches_grok")
def test_runner_fallback_still_refuses_a_foreign_manifest(tmp_path: Path) -> None:
    lab = Lab(tmp_path, lanes=1, runners=("claude-cloud", "cursor-cloud"), gate="block")
    lab.worker.environment_manifest = lambda plan, row, runner: _dispatched_manifest(plan, row, "claude-cloud")
    lab.fakes["claude-cloud"].launch_errors.append(UsageLimit("at limit"))
    _ready_thread(lab)
    lab.tick(3)

    assert lab.launched() == []
    assert lab.lanes() == [(0, "head", 1, "gap", "launch-failed:ValueError", "cursor-cloud")]
    assert lab.header()["result"] == "BLOCKED"


@pytest.mark.parametrize("runners, limited", [
    (("claude-cloud",), ("claude-cloud",)),
    (("claude-cloud", "cursor-cloud"), ("claude-cloud", "cursor-cloud")),
])
def test_capacity_requeue_keeps_row_and_runner_paired(
    tmp_path: Path, runners: tuple[str, ...], limited: tuple[str, ...]
) -> None:
    lab = Lab(tmp_path, lanes=1, runners=runners, gate="block")
    calls: list = []
    lab.worker.environment_manifest = _row_scoped(calls)
    for name in limited:
        lab.fakes[name].launch_errors.append(UsageLimit("at limit"))
    _ready_thread(lab)
    lab.tick()

    assert [runner for runner, _ in calls] == list(limited)
    assert all(row_runner == runner for row_runner, runner in calls)
    assert lab.launched() == []
    assert lab.lanes() == []
    assert lab.run.rows("SELECT state FROM jobs WHERE action = 'qa'") == [("queued",)]
    assert len(lab.run.rows("SELECT detail FROM job_events WHERE event = 'qa-requeued'")) == 1
