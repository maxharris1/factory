from __future__ import annotations

import json
from pathlib import Path

import pytest

from lib import qa_capabilities as caps, qa_fixture_db
from lib.factory_md import QaConfig, QaLane, QaRunner
from lib.qa_observations import Observations, read_observations
from lib.qa_runners import claude_cloud

LANE = "lane-claude-1"
RUN_ID = "run-claude-1"
RECORDING = Path(__file__).parent / "fixtures" / "qa" / "claude_cloud_complete.jsonl"
ALL_PROBES = [caps.APP_SERVICES, caps.FIXTURES, caps.DATASTORE, caps.BROWSER, caps.ARTIFACTS]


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
        assert "Docker" in cap.detail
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
