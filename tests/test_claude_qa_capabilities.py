from __future__ import annotations

import json
import shutil
import time
from pathlib import Path

import pytest
from conftest import unguarded_env

from lib import qa_capabilities as caps, qa_fixture_db
from lib.factory_md import QaConfig, QaLane, QaRunner
from lib.qa_observations import Observations, read_observations
from lib.qa_runners import Lane, claude_cloud
from tests.test_qa_claude_cloud import _calls, _lane, _runner

LANE = "lane-claude-1"
RUN_ID = "run-claude-1"
FIXTURES = Path(__file__).parent / "fixtures" / "qa"
RECORDING = FIXTURES / "claude_cloud_complete.jsonl"
MISSING_SERVICE_RECORDING = FIXTURES / "claude_cloud_missing_service.jsonl"
INTERRUPTED_RECORDING = FIXTURES / "claude_cloud_interrupted.jsonl"
ALL_PROBES = [caps.APP_SERVICES, caps.FIXTURES, caps.DATASTORE, caps.BROWSER, caps.ARTIFACTS]
LIVE = unguarded_env()
LIVE_CLAUDE = shutil.which(
    LIVE.get(claude_cloud.BINARY_ENV, claude_cloud.DEFAULT_BINARY),
    path=LIVE.get("PATH"),
)


def _qa(boot: str = "make boot", *, profile: str = "full-stack", seed: str | None = "make seed") -> QaConfig:
    return QaConfig(
        runners=(QaRunner("claude-cloud", "qa-x"),),
        lane=QaLane(boot=boot, base_url="http://127.0.0.1:3000"),
        profile=profile,
        fixtures_load=seed,
    )


def _synthetic_job(payload: dict[str, object]) -> bytes:
    probes = payload["probes"]
    assert isinstance(probes, list)
    lines = []
    for line in RECORDING.read_bytes().splitlines(keepends=True):
        record = json.loads(line)
        if record["kind"] != "probe" or record["capability"] in probes:
            lines.append(line)
    return b"".join(lines)


@pytest.mark.parametrize(
    ("qa", "browser", "probes", "limited"),
    [
        (_qa(), True, ALL_PROBES, ()),
        (
            _qa("docker compose up"),
            True,
            [caps.FIXTURES, caps.BROWSER, caps.ARTIFACTS],
            (caps.APP_SERVICES, caps.DATASTORE),
        ),
        (_qa("docker compose up", profile="none", seed=None), False, [caps.ARTIFACTS], ()),
    ],
    ids=["docker-free", "docker-required", "artifacts-only"],
)
def test_probe_job_passes_only_available_probes(
    qa: QaConfig, browser: bool, probes: list[str], limited: tuple[str, ...]
) -> None:
    job = claude_cloud.claude_probe_job(qa, LANE, RUN_ID, browser=browser)
    assert job.probes == tuple(probes)
    assert job.limitations == tuple(
        caps.Capability(name, caps.UNAVAILABLE, claude_cloud.CLAUDE_CLOUD_LIMITS[name]) for name in limited
    )
    assert job.payload() == {"lane": LANE, "run_id": RUN_ID, "runner": "claude-cloud", "probes": probes}


def test_unsupported_capability_reports_its_limitation() -> None:
    qa = _qa("docker compose up")
    job = claude_cloud.claude_probe_job(qa, LANE, RUN_ID, browser=True)
    forged = b'{"kind":"probe","capability":"app services","ok":true}\n'
    obs = read_observations(job, forged + _synthetic_job(job.payload()), qa, browser=True)

    assert obs.diagnostics == ("line 1: unrequested probe capability",)
    by_name = {cap.name: cap for cap in obs.capabilities}
    for name in (caps.APP_SERVICES, caps.DATASTORE):
        cap = by_name[name]
        assert cap.status == caps.UNAVAILABLE
        assert cap.detail == claude_cloud.CLAUDE_CLOUD_LIMITS[name]
        assert "skips Docker commands" in cap.detail
        assert "private daemon" in cap.detail
        assert cap.remedy and "claude-cloud" in cap.remedy
    for name in (caps.FIXTURES, caps.BROWSER, caps.ARTIFACTS):
        assert by_name[name].status == caps.MEASURED


def test_adapter_fixture_returns_app_data_browser_observations(tmp_path: Path) -> None:
    qa = _qa()
    job = claude_cloud.claude_probe_job(qa, LANE, RUN_ID, browser=True)
    obs = read_observations(job, _synthetic_job(job.payload()), qa, browser=True)

    env = {"HOME": str(tmp_path)}
    root = tmp_path / "lane"
    root.mkdir()
    handle = qa_fixture_db.claim(root, "fixture.db", lane=LANE, run_id=RUN_ID, env=env)
    with qa_fixture_db.open_readwrite(handle, env=env) as conn:
        conn.execute("CREATE TABLE items (id INTEGER PRIMARY KEY)")
        conn.commit()
        before = qa_fixture_db.aggregate(handle, env=env)
        conn.execute("INSERT INTO items VALUES (1)")
        conn.commit()
    after = qa_fixture_db.aggregate(handle, env=env)

    assert isinstance(obs, Observations)
    assert {cap.name: cap.status for cap in obs.capabilities} == dict.fromkeys(ALL_PROBES, caps.MEASURED)
    assert obs.data == (qa_fixture_db.evidence(handle, before, after),)
    assert obs.browser == (
        {
            "action": "click",
            "expected": [{"kind": "response", "method": "POST", "status": 201}],
            "observed": [{"kind": "response", "method": "POST", "resource_type": "fetch", "status": 201, "at_ms": 42}],
            "instrumentation": {
                "response": caps.MEASURED,
                "requestfailed": caps.MEASURED,
                "console": caps.MEASURED,
                "weberror": caps.UNAVAILABLE,
            },
            "truncated": False,
            "duration_ms": 120,
            "viewport": {"width": 1280, "height": 720},
            "geometry": {"x": 10, "y": 20, "width": 80, "height": 30},
        },
    )
    assert obs.complete is True
    assert obs.diagnostics == ()


def _stop_calls(state_dir: Path, agent_id: str) -> list[dict]:
    return [
        call
        for call in _calls(state_dir)
        if "-p" in call["argv"] and "--cloud" in call["argv"] and agent_id in call["argv"]
    ]


def test_missing_service_is_unavailable_with_redacted_detail_remedy_and_cleanup(tmp_path: Path) -> None:
    runner, state_dir = _runner(tmp_path)
    launched = runner.launch(_lane(LANE))
    qa = _qa()
    job = claude_cloud.claude_probe_job(qa, LANE, RUN_ID, browser=True)
    chunks = iter([MISSING_SERVICE_RECORDING.read_bytes(), None])

    obs = claude_cloud.collect_observations(
        runner, launched.agent_id, job, qa, lambda: next(chunks, None), browser=True
    )

    by_name = {cap.name: cap for cap in obs.capabilities}
    for name in (caps.APP_SERVICES, caps.FIXTURES, caps.BROWSER):
        cap = by_name[name]
        assert cap.status == caps.UNAVAILABLE
        assert cap.remedy and "claude-cloud" in cap.remedy
    assert "sk-proj-" not in by_name[caps.APP_SERVICES].detail
    assert "supersecret" not in by_name[caps.APP_SERVICES].detail
    assert "db.internal" not in by_name[caps.APP_SERVICES].detail
    assert "[redacted" in by_name[caps.APP_SERVICES].detail
    assert "[redacted-url]" in by_name[caps.APP_SERVICES].detail
    for name in (caps.DATASTORE, caps.ARTIFACTS):
        assert by_name[name].status == caps.MEASURED
    assert obs.complete is True
    assert obs.diagnostics == ()
    assert len(_stop_calls(state_dir, launched.agent_id)) == 1
    assert runner.status(launched.agent_id) == "ended"


def test_interrupted_collection_keeps_partial_evidence_marks_rest_unverified_and_stops_session(tmp_path: Path) -> None:
    runner, state_dir = _runner(tmp_path)
    launched = runner.launch(_lane(LANE))
    qa = _qa()
    job = claude_cloud.claude_probe_job(qa, LANE, RUN_ID, browser=True)
    raw = INTERRUPTED_RECORDING.read_bytes()
    split = len(raw) // 2
    chunks = iter([raw[:split], raw[split:], None])

    obs = claude_cloud.collect_observations(
        runner, launched.agent_id, job, qa, lambda: next(chunks, None), browser=True
    )

    by_name = {cap.name: cap for cap in obs.capabilities}
    assert by_name[caps.APP_SERVICES].status == caps.MEASURED
    assert by_name[caps.DATASTORE].status == caps.MEASURED
    for name in (caps.FIXTURES, caps.BROWSER, caps.ARTIFACTS):
        cap = by_name[name]
        assert cap.status == caps.UNVERIFIED
        assert cap.remedy and "claude-cloud" in cap.remedy
    assert obs.data == (
        {"lane": LANE, "run_id": RUN_ID, "tables": {"items": {"before_rows": 0, "after_rows": 1, "changed": True}}},
    )
    assert obs.complete is False
    assert any("line 4: malformed JSON" in diag for diag in obs.diagnostics)
    assert any("collection interrupted" in diag for diag in obs.diagnostics)
    assert len(_stop_calls(state_dir, launched.agent_id)) == 1
    assert runner.status(launched.agent_id) == "ended"


def test_still_running_at_deadline_is_interrupted_and_stopped(tmp_path: Path) -> None:
    runner, state_dir = _runner(tmp_path)
    launched = runner.launch(_lane(LANE))
    qa = _qa()
    job = claude_cloud.claude_probe_job(qa, LANE, RUN_ID, browser=True)
    now = [0.0]
    slept: list[float] = []

    def fake_sleep(seconds: float) -> None:
        slept.append(seconds)
        now[0] += seconds

    obs = claude_cloud.collect_observations(
        runner,
        launched.agent_id,
        job,
        qa,
        lambda: b"",
        browser=True,
        timeout_seconds=5.0,
        poll_interval=2.0,
        clock=lambda: now[0],
        sleep=fake_sleep,
    )

    assert slept == [2.0, 2.0, 1.0]
    assert obs.complete is False
    assert all(cap.status == caps.UNVERIFIED for cap in obs.capabilities)
    assert any("timed out" in diag and "5s" in diag for diag in obs.diagnostics)
    assert len(_stop_calls(state_dir, launched.agent_id)) == 1
    assert runner.status(launched.agent_id) == "ended"


def test_read_error_during_collection_keeps_partial_evidence_and_stops_session(tmp_path: Path) -> None:
    runner, state_dir = _runner(tmp_path)
    launched = runner.launch(_lane(LANE))
    qa = _qa()
    job = claude_cloud.claude_probe_job(qa, LANE, RUN_ID, browser=True)
    calls = 0

    def read_chunk() -> bytes | None:
        nonlocal calls
        calls += 1
        if calls == 1:
            return b'{"kind":"probe","capability":"app services","ok":true,"detail":"health check passed"}\n'
        raise OSError("stream reset sk-proj-11223344556677889900 https://user:secret@stream.internal/obs")

    obs = claude_cloud.collect_observations(runner, launched.agent_id, job, qa, read_chunk, browser=True)

    by_name = {cap.name: cap for cap in obs.capabilities}
    assert by_name[caps.APP_SERVICES].status == caps.MEASURED
    assert by_name[caps.ARTIFACTS].status == caps.UNVERIFIED
    assert obs.complete is False
    joined = "\n".join(obs.diagnostics)
    assert "collection interrupted" in joined
    assert "sk-proj-11223344556677889900" not in joined
    assert "user:secret" not in joined
    assert "stream.internal" not in joined
    assert len(_stop_calls(state_dir, launched.agent_id)) == 1
    assert runner.status(launched.agent_id) == "ended"


def test_stop_failure_becomes_sanitized_diagnostic_not_silence(tmp_path: Path) -> None:
    runner, state_dir = _runner(tmp_path)
    launched = runner.launch(_lane(LANE))
    padding = "x" * 230
    (state_dir / "mode.json").write_text(
        json.dumps(
            {
                "stop_error": {
                    "text": (
                        f"stop failed {padding} "
                        "sk-proj-aabbccddeeff00112233 https://bot:topsecret@api.internal/stop"
                    ),
                    "code": 1,
                }
            }
        ),
        encoding="utf-8",
    )
    qa = _qa()
    job = claude_cloud.claude_probe_job(qa, LANE, RUN_ID, browser=True)
    chunks = iter([RECORDING.read_bytes(), None])

    obs = claude_cloud.collect_observations(
        runner, launched.agent_id, job, qa, lambda: next(chunks, None), browser=True
    )

    assert obs.complete is True
    assert {cap.name: cap.status for cap in obs.capabilities} == dict.fromkeys(ALL_PROBES, caps.MEASURED)
    joined = "\n".join(obs.diagnostics)
    assert f"cleanup failed for session {launched.agent_id}:" in joined
    assert f"claude -p stop --cloud {launched.agent_id}" in joined
    assert "sk-proj-" not in joined
    assert "topsecret" not in joined
    assert "api.internal" not in joined
    assert runner.status(launched.agent_id) == "running"


def test_session_ended_before_done_records_diagnostic_and_keeps_partial_evidence(tmp_path: Path) -> None:
    runner, state_dir = _runner(tmp_path)
    launched = runner.launch(_lane(LANE))
    runner.stop(launched.agent_id)
    qa = _qa()
    job = claude_cloud.claude_probe_job(qa, LANE, RUN_ID, browser=True)
    chunks = iter([b'{"kind":"probe","capability":"app services","ok":true,"detail":"ok"}\n', b""])

    obs = claude_cloud.collect_observations(
        runner, launched.agent_id, job, qa, lambda: next(chunks, b""), browser=True
    )

    by_name = {cap.name: cap for cap in obs.capabilities}
    assert by_name[caps.APP_SERVICES].status == caps.MEASURED
    assert by_name[caps.ARTIFACTS].status == caps.UNVERIFIED
    assert obs.complete is False
    assert any("runner session ended before done record" in diag for diag in obs.diagnostics)
    assert len(_stop_calls(state_dir, launched.agent_id)) == 1
    assert runner.status(launched.agent_id) == "ended"


def test_max_bytes_overflow_truncates_and_stops_session(tmp_path: Path) -> None:
    runner, state_dir = _runner(tmp_path)
    launched = runner.launch(_lane(LANE))
    qa = _qa()
    job = claude_cloud.claude_probe_job(qa, LANE, RUN_ID, browser=True)
    first = b'{"kind":"probe","capability":"app services","ok":true,"detail":"ok"}\n'
    second = b'{"kind":"done"}\n' + (b"x" * 64)
    chunks = iter([first, second])

    obs = claude_cloud.collect_observations(
        runner,
        launched.agent_id,
        job,
        qa,
        lambda: next(chunks, None),
        browser=True,
        max_bytes=len(first) + 20,
    )

    by_name = {cap.name: cap for cap in obs.capabilities}
    assert by_name[caps.APP_SERVICES].status == caps.MEASURED
    assert obs.complete is False
    assert any("exceeded" in diag for diag in obs.diagnostics)
    assert len(_stop_calls(state_dir, launched.agent_id)) == 1
    assert runner.status(launched.agent_id) == "ended"


def test_keyboard_interrupt_still_stops_session(tmp_path: Path) -> None:
    runner, state_dir = _runner(tmp_path)
    launched = runner.launch(_lane(LANE))
    qa = _qa()
    job = claude_cloud.claude_probe_job(qa, LANE, RUN_ID, browser=True)

    def interrupt() -> bytes | None:
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        claude_cloud.collect_observations(runner, launched.agent_id, job, qa, interrupt, browser=True)

    assert len(_stop_calls(state_dir, launched.agent_id)) == 1
    assert runner.status(launched.agent_id) == "ended"


@pytest.mark.parametrize(
    ("kwargs", "match"),
    [
        ({"timeout_seconds": -1.0}, "timeout_seconds"),
        ({"timeout_seconds": float("nan")}, "timeout_seconds"),
        ({"poll_interval": -0.1}, "poll_interval"),
        ({"max_bytes": 0}, "max_bytes"),
    ],
)
def test_invalid_collection_bounds_rejected(tmp_path: Path, kwargs: dict[str, object], match: str) -> None:
    runner, _ = _runner(tmp_path)
    qa = _qa()
    job = claude_cloud.claude_probe_job(qa, LANE, RUN_ID, browser=True)
    with pytest.raises(ValueError, match=match):
        claude_cloud.collect_observations(runner, "session_01invalid", job, qa, lambda: None, browser=True, **kwargs)


@pytest.mark.skipif(LIVE.get("ORCH_LIVE_QA_CLAUDE") != "1", reason="opt-in real lane check: ORCH_LIVE_QA_CLAUDE=1")
@pytest.mark.skipif(LIVE_CLAUDE is None, reason="needs Claude Code CLI on PATH")
def test_live_claude_lane_capabilities() -> None:
    config = claude_cloud.ClaudeCloudConfig.from_env(LIVE)
    assert config.environments, f"set {claude_cloud.ENVIRONMENTS_ENV} to an existing Claude QA environment mapping"
    env_name = LIVE.get("ORCH_LIVE_QA_CLAUDE_ENV") or next(iter(config.environments))
    assert env_name in config.environments, f"ORCH_LIVE_QA_CLAUDE_ENV={env_name!r} is not in {claude_cloud.ENVIRONMENTS_ENV}"

    obs_file = LIVE.get("ORCH_LIVE_QA_CLAUDE_OBSERVATIONS")
    chunks = iter([Path(obs_file).read_bytes(), None]) if obs_file else iter([None])

    runner = claude_cloud.ClaudeCloudRunner(config, environ=LIVE)
    assert runner.ping()

    run_id = f"live-{int(time.time())}"
    lane_id = f"live-qa-claude-{run_id}"
    qa = _qa()
    job = claude_cloud.claude_probe_job(qa, lane_id, run_id, browser=True)
    lane = Lane(
        lane_id=lane_id,
        brief=f"Run QA capability probes {json.dumps(job.payload())} and emit JSONL observations.",
        repo=LIVE.get("ORCH_LIVE_QA_REPO", "maxharris1/factory"),
        base_ref=LIVE.get("ORCH_LIVE_QA_BASE_REF", "main"),
        environment_name=env_name,
        model=None,
    )
    launched = runner.launch(lane)
    assert launched.agent_id and launched.url

    obs = claude_cloud.collect_observations(
        runner,
        launched.agent_id,
        job,
        qa,
        lambda: next(chunks, None),
        browser=True,
        timeout_seconds=10.0,
        poll_interval=0.5,
    )

    assert isinstance(obs, Observations)
    assert not any(diag.startswith("cleanup failed") for diag in obs.diagnostics)
    assert runner.status(launched.agent_id) == "ended"
    if not obs_file:
        assert obs.complete is False
        assert any("collection interrupted" in diag for diag in obs.diagnostics)
