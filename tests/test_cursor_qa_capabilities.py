from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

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
RECORDING = Path(__file__).parent / "fixtures" / "qa" / "cursor_cloud_complete.json"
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


def _run(fake: CursorApiFake, tmp_path: Path, job: ProbeJob, messages: list[Any]) -> list[ActivityEntry]:
    runner = _runner(fake, tmp_path / "runner")
    lane = Lane(
        lane_id=f"{RUN_ID}:{LANE}:1",
        brief=cursor_cloud.cursor_probe_prompt(job),
        repo="maxharris1/factory",
        base_ref="main",
        environment_name="factory",
        model=None,
    )
    launched = runner.launch(lane)
    fake.set_conversation(launched.agent_id, messages)
    return runner.activity(launched.agent_id)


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
