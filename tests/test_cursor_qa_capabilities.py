from __future__ import annotations

import json
import math
from pathlib import Path
import time
from typing import Any

import pytest
from conftest import unguarded_env

from lib import qa_capabilities as caps, qa_fixture_db
from lib.factory_md import QaConfig, QaLane, QaRunner
from lib.qa_observations import Observations, ProbeJob, read_observations
from lib.qa_runners import ActivityEntry, Lane
from lib.qa_runners import cursor_cloud
from lib.qa_runners.cursor_cloud import CursorCloudConfig, CursorCloudRunner
from tests.cursor_api_fake import CursorApiFake

LANE = "lane-cursor-1"
RUN_ID = "run-cursor-1"
KEY = "test-cursor-key"
FIXTURES = Path(__file__).parent / "fixtures" / "qa"
RECORDING = FIXTURES / "cursor_cloud_complete.json"
INTERRUPTED_RECORDING = FIXTURES / "cursor_cloud_interrupted.json"
NEXT_STEP = "inspect the agent conversation and re-run the lane"
LIVE = unguarded_env()
ALL_PROBES = [caps.APP_SERVICES, caps.FIXTURES, caps.DATASTORE, caps.BROWSER, caps.ARTIFACTS]


def _qa(
    boot: str = "make boot",
    *,
    profile: str = "full-stack",
    seed: str | None = "make seed",
    doctor: tuple[str, ...] = (),
) -> QaConfig:
    return QaConfig(
        runners=(QaRunner("cursor-cloud", "qa-x"),),
        lane=QaLane(boot=boot, base_url="http://127.0.0.1:3000", doctor=doctor),
        profile=profile,
        fixtures_load=seed,
    )


def _runner(fake: CursorApiFake, work_root: Path) -> CursorCloudRunner:
    config = CursorCloudConfig(api_base=fake.base_url, timeout_seconds=2.0, work_root=work_root)
    return CursorCloudRunner(config, environ={"CURSOR_API_KEY": KEY})


def _launch(fake: CursorApiFake, tmp_path: Path, job: ProbeJob) -> tuple[CursorCloudRunner, str]:
    runner = _runner(fake, tmp_path / "runner")
    lane = Lane(
        lane_id=f"{RUN_ID}:{LANE}:1",
        brief=cursor_cloud.cursor_probe_prompt(job),
        repo="maxharris1/factory",
        base_ref="main",
        environment_name="factory",
        model=None,
    )
    return runner, runner.launch(lane).agent_id


def _run(fake: CursorApiFake, tmp_path: Path, job: ProbeJob, messages: list[Any]) -> list[ActivityEntry]:
    runner, agent_id = _launch(fake, tmp_path, job)
    fake.set_conversation(agent_id, messages)
    return runner.activity(agent_id)


def _assistant(text: str) -> ActivityEntry:
    return ActivityEntry("m", "assistant", text)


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
        (
            _qa(doctor=("FOO=1 docker ps",), seed="docker compose run seed"),
            False,
            [caps.FIXTURES, caps.ARTIFACTS],
            (caps.APP_SERVICES, caps.DATASTORE),
        ),
        (_qa(profile="none", seed=None), False, [caps.ARTIFACTS], ()),
    ],
    ids=["docker-free", "docker-boot", "docker-doctor-seed", "artifacts-only"],
)
def test_probe_job_passes_only_available_probes(
    qa: QaConfig, browser: bool, probes: list[str], limited: tuple[str, ...]
) -> None:
    job = cursor_cloud.cursor_probe_job(qa, LANE, RUN_ID, browser=browser)
    assert job.probes == tuple(probes)
    assert job.limitations == tuple(
        caps.Capability(name, caps.UNAVAILABLE, cursor_cloud.CURSOR_CLOUD_LIMITS[name]) for name in limited
    )
    assert job.payload() == {"lane": LANE, "run_id": RUN_ID, "runner": "cursor-cloud", "probes": probes}


def test_probe_prompt_sends_only_supported_probes(tmp_path: Path) -> None:
    job = cursor_cloud.cursor_probe_job(_qa("docker compose up"), LANE, RUN_ID, browser=True)
    prompt = cursor_cloud.cursor_probe_prompt(job)

    assert json.dumps(job.payload(), sort_keys=True) in prompt
    assert 'qa-observation: {"kind":"done"}' in prompt
    with CursorApiFake(expected_key=KEY) as fake:
        _run(fake, tmp_path, job, [])
        [post] = [r for r in fake.requests if r.method == "POST" and r.path == "/v1/agents"]
    sent = post.json_body["prompt"]["text"]
    assert sent == prompt
    assert caps.APP_SERVICES not in sent
    assert caps.DATASTORE not in sent


def test_recorded_run_reports_boot_browser_and_data_in_common_shape(tmp_path: Path) -> None:
    qa = _qa()
    job = cursor_cloud.cursor_probe_job(qa, LANE, RUN_ID, browser=True)
    with CursorApiFake(expected_key=KEY) as fake:
        entries = _run(fake, tmp_path, job, json.loads(RECORDING.read_text()))
    obs = read_observations(job, cursor_cloud.cursor_observation_lines(entries), qa, browser=True)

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
    assert obs.capabilities == (
        caps.Capability(caps.APP_SERVICES, caps.MEASURED, "health check passed"),
        caps.Capability(caps.FIXTURES, caps.MEASURED, "seed records readable"),
        caps.Capability(caps.DATASTORE, caps.MEASURED, "lane SQLite database ready"),
        caps.Capability(caps.BROWSER, caps.MEASURED, "browser events captured"),
        caps.Capability(caps.ARTIFACTS, caps.MEASURED, "evidence written"),
    )
    assert obs.data == (qa_fixture_db.evidence(handle, before, after),)
    [report] = obs.browser
    assert "smuggled" not in report
    assert report["action"] == "click"
    assert report["observed"] == [
        {"kind": "response", "method": "POST", "resource_type": "fetch", "status": 201, "at_ms": 42}
    ]
    assert obs.complete is True
    assert obs.diagnostics == ()


def test_unsupported_tool_is_explicitly_unavailable_and_refuses_forged_probe(tmp_path: Path) -> None:
    qa = _qa("docker compose up")
    job = cursor_cloud.cursor_probe_job(qa, LANE, RUN_ID, browser=True)
    messages = json.loads(RECORDING.read_text())
    messages.append(
        {
            "id": "m-7",
            "type": "assistant_message",
            "text": 'qa-observation: {"kind":"probe","capability":"artifacts","ok":false,'
            '"detail":"upload sent Bearer sk-planted-123 and got 403"}',
        }
    )
    with CursorApiFake(expected_key=KEY) as fake:
        entries = _run(fake, tmp_path, job, messages)
    obs = read_observations(job, cursor_cloud.cursor_observation_lines(entries), qa, browser=True)

    assert obs.diagnostics == ("line 1: unrequested probe capability", "line 3: unrequested probe capability")
    by_name = {cap.name: cap for cap in obs.capabilities}
    for name in (caps.APP_SERVICES, caps.DATASTORE):
        assert by_name[name].status == caps.UNAVAILABLE
        assert by_name[name].detail == cursor_cloud.CURSOR_CLOUD_LIMITS[name]
        assert by_name[name].remedy and "cursor-cloud" in by_name[name].remedy
    assert by_name[caps.FIXTURES].status == caps.MEASURED
    assert by_name[caps.BROWSER].status == caps.MEASURED
    artifacts = by_name[caps.ARTIFACTS]
    assert artifacts.status == caps.UNAVAILABLE
    assert "sk-planted-123" not in artifacts.detail
    assert artifacts.detail == "upload sent <redacted> and got 403"
    assert artifacts.remedy and "cursor-cloud" in artifacts.remedy


def test_observation_lines_ignore_chatter_keep_malformed_and_cap() -> None:
    entries = [
        _assistant("plain chatter\nsee the qa-observation: protocol mid-line"),
        _assistant('qa-observation: {"kind":"done"}\nqa-observation:\nqa-observation: {not json'),
    ]
    raw = cursor_cloud.cursor_observation_lines(entries)
    assert raw == b'{"kind":"done"}\nqa-observation:\n{not json\n'

    job = cursor_cloud.cursor_probe_job(_qa(profile="none", seed=None), LANE, RUN_ID, browser=False)
    obs = read_observations(job, raw, _qa(profile="none", seed=None), browser=False)
    assert obs.complete is True
    assert obs.diagnostics == ("line 2: malformed JSON", "line 3: malformed JSON")

    assert cursor_cloud.cursor_observation_lines(entries, max_lines=1) == b'{"kind":"done"}\n'
    assert cursor_cloud.cursor_observation_lines([_assistant("no observations")]) == b""
    with pytest.raises(ValueError):
        cursor_cloud.cursor_observation_lines(entries, max_lines=0)


FAILED_BROWSER = (
    'qa-observation: {"kind":"probe","capability":"browser diagnostics","ok":false,'
    '"detail":"browser unavailable: sent Bearer sk-planted-9 and test-cursor-key, missing basic dependencies"}'
)


@pytest.mark.parametrize("keep_success", [True, False], ids=["after-success", "failure-only"])
def test_failed_probe_survives_transport_redaction(tmp_path: Path, keep_success: bool) -> None:
    qa = _qa()
    job = cursor_cloud.cursor_probe_job(qa, LANE, RUN_ID, browser=True)
    messages = json.loads(RECORDING.read_text())
    if not keep_success:
        messages = [m for m in messages if '"browser diagnostics"' not in m["text"]]
    messages[-1]["text"] = messages[-1]["text"].replace("All probes ran.", FAILED_BROWSER)
    with CursorApiFake(expected_key=KEY) as fake:
        entries = _run(fake, tmp_path, job, messages)
    obs = read_observations(job, cursor_cloud.cursor_observation_lines(entries), qa, browser=True)

    assert obs.diagnostics == ()
    assert obs.complete is True
    browser = {cap.name: cap for cap in obs.capabilities}[caps.BROWSER]
    assert browser.status == caps.UNAVAILABLE
    assert browser.detail.startswith("browser unavailable: sent <redacted> and <redacted>, missing ")
    for raw in ("sk-planted-9", KEY, "basic dependencies"):
        assert raw not in browser.detail
        assert all(raw not in entry.text for entry in entries)


class _FakeTime:
    def __init__(self, on_sleep: Any = None) -> None:
        self.now = 100.0
        self.sleeps: list[float] = []
        self._on_sleep = on_sleep

    def clock(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds
        if self._on_sleep is not None:
            self._on_sleep()


def _assert_partial_evidence(obs: Observations) -> None:
    by_name = {cap.name: cap for cap in obs.capabilities}
    assert by_name[caps.APP_SERVICES] == caps.Capability(caps.APP_SERVICES, caps.MEASURED, "health check passed")
    fixtures = by_name[caps.FIXTURES]
    assert fixtures.status == caps.UNAVAILABLE
    assert fixtures.detail == "seed rejected <redacted> with 401"
    for name in (caps.DATASTORE, caps.BROWSER, caps.ARTIFACTS):
        assert by_name[name].status == caps.UNVERIFIED
        assert by_name[name].detail == "no probe has run"
        assert by_name[name].remedy and "cursor-cloud" in by_name[name].remedy
    assert obs.data == (
        {
            "lane": LANE,
            "run_id": RUN_ID,
            "tables": {"items": {"before_rows": 0, "after_rows": 1, "changed": True}},
        },
    )
    [report] = obs.browser
    assert report["action"] == "click"
    assert obs.diagnostics[0] == "line 4: malformed JSON"
    assert obs.complete is False
    assert not any("sk-planted" in text for text in (*obs.diagnostics, *(c.detail for c in obs.capabilities)))


@pytest.mark.parametrize(
    ("cause", "diagnostic", "sleeps", "cancels"),
    [
        ("deadline", "collection interrupted: timed out after 12s", [5.0, 5.0, 2.0], [200]),
        ("ended-without-done", "collection interrupted: Cursor run ended before done record", [5.0], [409]),
        ("agent-deleted", "collection interrupted: Cursor run ended before done record", [5.0], []),
        (
            "activity-error",
            "collection interrupted: cursor-cloud GET /v0/agents/{id}/conversation failed (HTTP 500, internal): "
            "upstream sent <redacted>",
            [5.0],
            [200],
        ),
    ],
)
def test_interrupted_collection_keeps_partial_evidence_and_cancels(
    tmp_path: Path, cause: str, diagnostic: str, sleeps: list[float], cancels: list[int]
) -> None:
    qa = _qa()
    job = cursor_cloud.cursor_probe_job(qa, LANE, RUN_ID, browser=True)
    with CursorApiFake(expected_key=KEY) as fake:
        runner, agent_id = _launch(fake, tmp_path, job)
        fake.set_conversation(agent_id, json.loads(INTERRUPTED_RECORDING.read_text()))

        def interrupt() -> None:
            if cause == "ended-without-done":
                fake.set_run_status(agent_id, "ERROR")
            elif cause == "agent-deleted":
                fake.delete_agent(agent_id)
            elif cause == "activity-error":
                fake.fail_next(
                    "GET",
                    f"/v0/agents/{agent_id}/conversation",
                    500,
                    {"error": {"code": "internal", "message": "upstream sent Bearer sk-planted-500"}},
                )

        fake_time = _FakeTime(interrupt)
        obs = cursor_cloud.collect_cursor_observations(
            runner,
            agent_id,
            job,
            qa,
            browser=True,
            timeout_seconds=12.0,
            poll_interval=5.0,
            clock=fake_time.clock,
            sleep=fake_time.sleep,
        )
        assert runner.status(agent_id) == "ended"
        assert fake.cancel_statuses == cancels

    assert fake_time.sleeps == sleeps
    _assert_partial_evidence(obs)
    [interrupted] = obs.diagnostics[1:]
    assert interrupted.startswith(diagnostic)
    assert interrupted.endswith(NEXT_STEP)


def test_completed_collection_stops_without_diagnostics(tmp_path: Path) -> None:
    qa = _qa()
    job = cursor_cloud.cursor_probe_job(qa, LANE, RUN_ID, browser=True)
    with CursorApiFake(expected_key=KEY) as fake:
        runner, agent_id = _launch(fake, tmp_path, job)
        fake.set_conversation(agent_id, json.loads(RECORDING.read_text()))
        fake.set_run_status(agent_id, "FINISHED")
        fake_time = _FakeTime()
        obs = cursor_cloud.collect_cursor_observations(
            runner, agent_id, job, qa, browser=True, clock=fake_time.clock, sleep=fake_time.sleep
        )
        assert fake.cancel_statuses == [409]

    assert fake_time.sleeps == []
    assert obs.complete is True
    assert obs.diagnostics == ()
    assert all(cap.status == caps.MEASURED for cap in obs.capabilities)


def test_stop_failure_becomes_sanitized_diagnostic(tmp_path: Path) -> None:
    qa = _qa()
    job = cursor_cloud.cursor_probe_job(qa, LANE, RUN_ID, browser=True)
    with CursorApiFake(expected_key=KEY) as fake:
        runner, agent_id = _launch(fake, tmp_path, job)
        fake.set_conversation(agent_id, json.loads(INTERRUPTED_RECORDING.read_text()))
        fake.fail_next(
            "POST",
            f"/v1/agents/{agent_id}/runs/{fake.latest_run_id(agent_id)}/cancel",
            500,
            {"error": {"code": "internal", "message": "cancel leaked Bearer sk-planted-cancel"}},
        )
        fake_time = _FakeTime()
        obs = cursor_cloud.collect_cursor_observations(
            runner, agent_id, job, qa, browser=True, timeout_seconds=0, clock=fake_time.clock, sleep=fake_time.sleep
        )
        assert runner.status(agent_id) == "running"

    _assert_partial_evidence(obs)
    timed_out, cleanup = obs.diagnostics[1:]
    assert timed_out.startswith("collection interrupted: timed out after 0s")
    assert cleanup == (
        f"cleanup failed for agent {agent_id}: cursor-cloud POST /v1/agents/{{id}}/runs/{{runId}}/cancel failed "
        "(HTTP 500, internal): cancel leaked <redacted>; cancel it from the Cursor agents dashboard"
    )


def test_keyboard_interrupt_still_cancels(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    qa = _qa()
    job = cursor_cloud.cursor_probe_job(qa, LANE, RUN_ID, browser=True)

    def interrupted(agent_id: str) -> list[ActivityEntry]:
        raise KeyboardInterrupt

    with CursorApiFake(expected_key=KEY) as fake:
        runner, agent_id = _launch(fake, tmp_path, job)
        monkeypatch.setattr(runner, "activity", interrupted)
        with pytest.raises(KeyboardInterrupt):
            cursor_cloud.collect_cursor_observations(runner, agent_id, job, qa, browser=True, sleep=lambda _: None)
        assert fake.cancel_statuses == [200]


@pytest.mark.parametrize(
    ("kwargs", "match"),
    [
        ({"timeout_seconds": -1.0}, "timeout_seconds"),
        ({"timeout_seconds": math.nan}, "timeout_seconds"),
        ({"timeout_seconds": math.inf}, "timeout_seconds"),
        ({"timeout_seconds": True}, "timeout_seconds"),
        ({"poll_interval": -0.1}, "poll_interval"),
        ({"poll_interval": math.nan}, "poll_interval"),
    ],
)
def test_invalid_collection_bounds_rejected(tmp_path: Path, kwargs: dict[str, Any], match: str) -> None:
    qa = _qa()
    job = cursor_cloud.cursor_probe_job(qa, LANE, RUN_ID, browser=True)
    with CursorApiFake(expected_key=KEY) as fake:
        runner, agent_id = _launch(fake, tmp_path, job)
        with pytest.raises(ValueError, match=match):
            cursor_cloud.collect_cursor_observations(runner, agent_id, job, qa, browser=True, **kwargs)
        assert fake.cancel_statuses == [200]
        assert runner.status(agent_id) == "ended"


def _cancel_path(fake: CursorApiFake, agent_id: str) -> str:
    return f"/v1/agents/{agent_id}/runs/{fake.latest_run_id(agent_id)}/cancel"


def test_interrupt_with_failed_cancel_carries_cleanup_note(tmp_path: Path) -> None:
    qa = _qa()
    job = cursor_cloud.cursor_probe_job(qa, LANE, RUN_ID, browser=True)

    def interrupt(_: float) -> None:
        raise KeyboardInterrupt

    with CursorApiFake(expected_key=KEY) as fake:
        runner, agent_id = _launch(fake, tmp_path, job)
        fake.set_conversation(agent_id, json.loads(INTERRUPTED_RECORDING.read_text()))
        fake.fail_next(
            "POST",
            _cancel_path(fake, agent_id),
            500,
            {"error": {"code": "internal", "message": "cancel leaked Bearer sk-planted-cancel"}},
        )
        with pytest.raises(KeyboardInterrupt) as raised:
            cursor_cloud.collect_cursor_observations(runner, agent_id, job, qa, browser=True, sleep=interrupt)
        assert runner.status(agent_id) == "running"

    assert raised.value.__notes__ == [
        f"cleanup failed for agent {agent_id}: cursor-cloud POST /v1/agents/{{id}}/runs/{{runId}}/cancel failed "
        "(HTTP 500, internal): cancel leaked <redacted>; cancel it from the Cursor agents dashboard"
    ]


@pytest.mark.parametrize("cause", ["cancel-404", "no-run"])
def test_cleanup_that_leaves_agent_running_is_reported(tmp_path: Path, cause: str) -> None:
    qa = _qa()
    job = cursor_cloud.cursor_probe_job(qa, LANE, RUN_ID, browser=True)
    with CursorApiFake(expected_key=KEY) as fake:
        if cause == "no-run":
            runner, agent_id = _runner(fake, tmp_path / "runner"), fake.create_agent(with_run=False)
        else:
            runner, agent_id = _launch(fake, tmp_path, job)
            fake.fail_next("POST", _cancel_path(fake, agent_id), 404, {"error": {"code": "not_found"}})
        fake.set_conversation(agent_id, json.loads(INTERRUPTED_RECORDING.read_text()))
        fake_time = _FakeTime()
        obs = cursor_cloud.collect_cursor_observations(
            runner, agent_id, job, qa, browser=True, timeout_seconds=0, clock=fake_time.clock, sleep=fake_time.sleep
        )
        assert runner.status(agent_id) == "running"

    _assert_partial_evidence(obs)
    assert obs.diagnostics[-1] == (
        f"cleanup failed for agent {agent_id}: the agent is still running after cancel; "
        "cancel it from the Cursor agents dashboard"
    )


def test_done_record_after_deadline_is_a_timeout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    qa = _qa()
    job = cursor_cloud.cursor_probe_job(qa, LANE, RUN_ID, browser=True)
    messages = json.loads(INTERRUPTED_RECORDING.read_text())
    with CursorApiFake(expected_key=KEY) as fake:
        runner, agent_id = _launch(fake, tmp_path, job)
        fake.set_conversation(agent_id, messages)
        fake_time = _FakeTime()
        reads = 0
        read_activity = runner.activity

        def slow_activity(agent: str) -> list[ActivityEntry]:
            nonlocal reads
            reads += 1
            fake_time.now += 2.0
            if reads == 2:
                done = {"id": "m-5", "type": "assistant_message", "text": 'qa-observation: {"kind":"done"}'}
                fake.set_conversation(agent, [*messages, done])
            return read_activity(agent)

        monkeypatch.setattr(runner, "activity", slow_activity)
        obs = cursor_cloud.collect_cursor_observations(
            runner, agent_id, job, qa, browser=True, timeout_seconds=3.0, clock=fake_time.clock, sleep=fake_time.sleep
        )

    assert reads == 2
    assert obs.complete is False
    assert obs.diagnostics[-1].startswith("collection interrupted: timed out after 3s")
    assert obs.data and obs.browser


@pytest.mark.parametrize("timeout", ["30s", "-1", "nan", "inf"])
def test_live_check_rejects_bad_timeout_before_launch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, timeout: str
) -> None:
    with CursorApiFake(expected_key=KEY) as fake:
        runner = _runner(fake, tmp_path)
        monkeypatch.setitem(globals(), "CursorCloudRunner", lambda environ: runner)
        monkeypatch.setitem(LIVE, "ORCH_LIVE_QA_CURSOR_TIMEOUT", timeout)
        with pytest.raises(ValueError, match="ORCH_LIVE_QA_CURSOR_TIMEOUT"):
            test_live_cursor_lane_capabilities()
        assert not [req for req in fake.requests if req.method == "POST"]


@pytest.mark.skipif(LIVE.get("ORCH_LIVE_QA_CURSOR") != "1", reason="opt-in real lane check: ORCH_LIVE_QA_CURSOR=1")
def test_live_cursor_lane_capabilities() -> None:
    raw_timeout = LIVE.get("ORCH_LIVE_QA_CURSOR_TIMEOUT", "30")
    try:
        timeout = float(raw_timeout)
    except ValueError:
        timeout = math.nan
    cursor_cloud.check_collection_bound(timeout, "ORCH_LIVE_QA_CURSOR_TIMEOUT")

    runner = CursorCloudRunner(environ=LIVE)
    assert runner.ping()

    run_id = f"live-{int(time.time())}"
    lane_id = f"live-qa-cursor-{run_id}"
    qa = _qa()
    job = cursor_cloud.cursor_probe_job(qa, lane_id, run_id, browser=True)
    lane = Lane(
        lane_id=lane_id,
        brief=cursor_cloud.cursor_probe_prompt(job),
        repo=LIVE.get("ORCH_LIVE_QA_REPO", "maxharris1/factory"),
        base_ref=LIVE.get("ORCH_LIVE_QA_BASE_REF", "main"),
        environment_name="factory",
        model=None,
    )
    launched = runner.launch(lane)
    assert launched.agent_id and launched.url

    obs = cursor_cloud.collect_cursor_observations(
        runner,
        launched.agent_id,
        job,
        qa,
        browser=True,
        timeout_seconds=timeout,
        poll_interval=5.0,
    )

    assert not any(diag.startswith("cleanup failed") for diag in obs.diagnostics)
    assert runner.status(launched.agent_id) == "ended"
    if obs.complete:
        assert [cap.name for cap in obs.capabilities] == ALL_PROBES
        assert {cap.status for cap in obs.capabilities} <= {caps.MEASURED, caps.UNAVAILABLE, caps.UNVERIFIED}
    else:
        assert any(diag.startswith("collection interrupted") for diag in obs.diagnostics)
