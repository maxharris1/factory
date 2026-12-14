from __future__ import annotations

import json
from pathlib import Path

import pytest

from lib import qa_capabilities as caps, qa_fixture_db
from lib.factory_md import QaConfig, QaLane, QaRunner
from lib.qa_observations import (
    DETAIL_CAP,
    Observations,
    ProbeJob,
    needs_docker,
    read_observations,
)


def _qa(
    profile: str = "full-stack",
    *,
    boot: str = "make boot",
    doctor: tuple[str, ...] = (),
    fixtures_load: str | None = "make seed",
) -> QaConfig:
    return QaConfig(
        runners=(QaRunner("claude-cloud", "qa-x"), QaRunner("cursor-cloud", "qa-y")),
        lane=QaLane(boot=boot, base_url="http://127.0.0.1:3000", doctor=doctor),
        profile=profile,
        fixtures_load=fixtures_load,
    )


def _jsonl(*records: object) -> bytes:
    lines = [record if isinstance(record, bytes) else json.dumps(record).encode("utf-8") for record in records]
    return b"\n".join(lines) + b"\n"


def _by_name(capabilities: tuple[caps.Capability, ...]) -> dict[str, caps.Capability]:
    return {capability.name: capability for capability in capabilities}


def test_read_observations_returns_app_data_browser_in_shared_shape(tmp_path: Path) -> None:
    qa = _qa()
    env = {"HOME": str(tmp_path)}
    root = tmp_path / "lane"
    root.mkdir()
    handle = qa_fixture_db.claim(root, "fixture.db", lane="lane-a", run_id="run-1", env=env)
    with qa_fixture_db.open_readwrite(handle, env=env) as conn:
        conn.execute("CREATE TABLE items (id INTEGER PRIMARY KEY, name TEXT)")
        conn.commit()
    before = qa_fixture_db.aggregate(handle, env=env)
    with qa_fixture_db.open_readwrite(handle, env=env) as conn:
        conn.execute("INSERT INTO items VALUES (1, 'alpha')")
        conn.commit()
    after = qa_fixture_db.aggregate(handle, env=env)
    data_record = qa_fixture_db.evidence(handle, before, after)

    browser_report = {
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
    }

    job = ProbeJob(
        lane="lane-a",
        run_id="run-1",
        runner="claude-cloud",
        probes=(caps.APP_SERVICES, caps.FIXTURES, caps.DATASTORE, caps.BROWSER, caps.ARTIFACTS),
    )
    assert job.payload() == {
        "lane": "lane-a",
        "run_id": "run-1",
        "runner": "claude-cloud",
        "probes": [caps.APP_SERVICES, caps.FIXTURES, caps.DATASTORE, caps.BROWSER, caps.ARTIFACTS],
    }

    limited_job = ProbeJob(
        lane="lane-a",
        run_id="run-1",
        runner="claude-cloud",
        probes=(caps.APP_SERVICES, caps.DATASTORE),
        limitations=(caps.Capability(caps.DATASTORE, caps.UNAVAILABLE, "no docker"),),
    )
    assert limited_job.payload() == {
        "lane": "lane-a",
        "run_id": "run-1",
        "runner": "claude-cloud",
        "probes": [caps.APP_SERVICES],
    }

    raw = _jsonl(
        b"",
        b"   \t  ",
        {"kind": "probe", "capability": caps.APP_SERVICES, "ok": True, "detail": "boot ok"},
        {"kind": "probe", "capability": caps.FIXTURES, "ok": True, "detail": "seed ok"},
        {"kind": "probe", "capability": caps.DATASTORE, "ok": True, "detail": "sqlite ok"},
        {"kind": "probe", "capability": caps.BROWSER, "ok": True, "detail": "page ok"},
        {"kind": "probe", "capability": caps.ARTIFACTS, "ok": True, "detail": "artifact ok"},
        {"kind": "data", **data_record},
        {"kind": "browser", **browser_report, "smuggled": "drop-me"},
        {"kind": "done"},
    )
    obs = read_observations(job, raw, qa, browser=True)

    expected_probes = (
        caps.Probe(caps.APP_SERVICES, True, "boot ok"),
        caps.Probe(caps.FIXTURES, True, "seed ok"),
        caps.Probe(caps.DATASTORE, True, "sqlite ok"),
        caps.Probe(caps.BROWSER, True, "page ok"),
        caps.Probe(caps.ARTIFACTS, True, "artifact ok"),
    )
    assert isinstance(obs, Observations)
    assert obs.capabilities == caps.assess(qa, "claude-cloud", expected_probes, browser=True)
    assert obs.data == (data_record,)
    assert obs.browser == (browser_report,)
    assert "smuggled" not in obs.browser[0]
    assert obs.complete is True
    assert obs.diagnostics == ()


def test_limitation_overrides_to_unavailable_with_detail_and_remedy() -> None:
    qa = _qa(profile="full-stack", fixtures_load=None)
    job = ProbeJob(
        lane="lane-a",
        run_id="run-1",
        runner="cursor-cloud",
        probes=(caps.APP_SERVICES, caps.DATASTORE, caps.BROWSER),
        limitations=(
            caps.Capability(caps.DATASTORE, caps.UNAVAILABLE, "docker daemon\nnot   available"),
            caps.Capability(caps.FIXTURES, caps.UNAVAILABLE, "not configured"),
            caps.Capability(caps.ARTIFACTS, caps.UNAVAILABLE, "storage offline", remedy="custom remedy"),
        ),
    )
    raw = _jsonl(
        {"kind": "probe", "capability": caps.APP_SERVICES, "ok": True, "detail": "doctor ok"},
        {"kind": "probe", "capability": caps.DATASTORE, "ok": True, "detail": "forged bypass"},
        {"kind": "done"},
    )

    obs = read_observations(job, raw, qa, browser=True)
    by_name = _by_name(obs.capabilities)

    assert by_name[caps.APP_SERVICES].status == caps.MEASURED
    assert by_name[caps.DATASTORE].status == caps.UNAVAILABLE
    assert by_name[caps.DATASTORE].detail == "docker daemon not available"
    assert by_name[caps.DATASTORE].remedy is not None
    assert "cursor-cloud" in by_name[caps.DATASTORE].remedy
    assert by_name[caps.FIXTURES].status == caps.INAPPLICABLE
    assert by_name[caps.FIXTURES].remedy is None
    assert by_name[caps.ARTIFACTS] == caps.Capability(
        caps.ARTIFACTS, caps.UNAVAILABLE, "storage offline", "custom remedy"
    )
    assert obs.complete is True
    assert len(obs.diagnostics) == 1
    assert obs.diagnostics[0].startswith("line 2:")
    assert "forged bypass" not in obs.diagnostics[0]


def test_refused_records_become_diagnostics() -> None:
    qa = _qa()
    job = ProbeJob(
        lane="lane-a",
        run_id="run-1",
        runner="claude-cloud",
        probes=(caps.APP_SERVICES,),
    )
    raw = _jsonl(
        {"kind": "probe", "capability": caps.BROWSER, "ok": True, "detail": "SECRET_LEAK_UNREQ"},
        {"kind": "SECRET_LEAK_KIND", "value": "SECRET_LEAK_VAL"},
        b"{SECRET_LEAK_JSON",
        b"\xff\xfeSECRET_LEAK_BYTES",
        b'["SECRET_LEAK_ARRAY"]',
        {"kind": "data", "lane": "lane-a", "run_id": "run-1", "tables": {}, "SECRET_LEAK_KEY": 1},
        {"kind": "data", "lane": "lane-b", "run_id": "run-9", "tables": {}},
        {"kind": "browser", "expected": "SECRET_LEAK_BROWSER", "observed": []},
        {"kind": "probe", "capability": caps.APP_SERVICES, "ok": "yes", "detail": "SECRET_LEAK_PROBE"},
        b'{"kind":"browser","expected":[],"observed":[],"duration_ms":NaN,"secret":"SECRET_LEAK_NAN"}',
        b'{"kind":"done","elapsed_ms":Infinity,"secret":"SECRET_LEAK_INF"}',
        b'{"kind":"done","elapsed_ms":-Infinity}',
        b'{"kind":"browser","expected":[],"observed":[]}\r{"kind":"done"}',
        b"\x0b",
        b"\xc2\xa0",
    )

    obs = read_observations(job, raw, qa, browser=True)

    assert obs.complete is False
    assert obs.data == ()
    assert obs.browser == ()
    assert len(obs.diagnostics) == 15
    for idx, diag in enumerate(obs.diagnostics, start=1):
        assert diag.startswith(f"line {idx}:"), diag
    joined = "\n".join(obs.diagnostics)
    for forbidden in ("SECRET_LEAK", "lane-b", "run-9"):
        assert forbidden not in joined

    crlf = read_observations(job, b' \t \r\n{"kind":"done"}\r\n', qa, browser=True)
    assert crlf.complete is True
    assert crlf.diagnostics == ()


def test_detail_is_redacted_and_capped() -> None:
    qa = _qa()
    token = "sk-live-secret-token-1234567890abcdef"
    url = "https://user:pass@secret.example.com/private?key=value"
    boundary_token = "sk-boundary-secret-9876543210abcdef"
    long_probe_detail = f"failed with {token}\tand\n{url} " + ("x" * 300)
    boundary_limitation = ("a" * (DETAIL_CAP - 5)) + boundary_token

    job = ProbeJob(
        lane="lane-a",
        run_id="run-1",
        runner="claude-cloud",
        probes=(caps.APP_SERVICES,),
        limitations=(caps.Capability(caps.DATASTORE, caps.UNAVAILABLE, boundary_limitation),),
    )
    raw = _jsonl(
        {"kind": "probe", "capability": caps.APP_SERVICES, "ok": False, "detail": long_probe_detail},
        {"kind": "done"},
    )

    obs = read_observations(job, raw, qa, browser=False)
    by_name = _by_name(obs.capabilities)

    app_detail = by_name[caps.APP_SERVICES].detail
    assert len(app_detail) <= DETAIL_CAP
    assert "\n" not in app_detail and "\t" not in app_detail
    for secret in (token, "secret.example.com", "user:pass"):
        assert secret not in app_detail

    ds_detail = by_name[caps.DATASTORE].detail
    assert len(ds_detail) <= DETAIL_CAP
    assert "sk-bo" not in ds_detail
    assert boundary_token not in ds_detail


@pytest.mark.parametrize(
    ("qa", "expected"),
    [
        (_qa(boot="docker compose up -d", fixtures_load=None), True),
        (_qa(boot="docker-compose -f qa.yml up", fixtures_load=None), True),
        (_qa(boot="COMPOSE_FILE=qa.yml PORT=3000 /usr/local/bin/docker compose up", fixtures_load=None), True),
        (_qa(boot="make boot", doctor=("curl -sf http://127.0.0.1:3000", "docker ps"), fixtures_load=None), True),
        (_qa(boot="make boot", fixtures_load="docker exec db seed"), True),
        (_qa(boot='docker run "unterminated', fixtures_load=None), True),
        (_qa(boot="make boot", doctor=("pytest -k docker", "python -c 'print(\"docker\")'"), fixtures_load="make seed"), False),
        (_qa(boot="FOO=bar", doctor=(), fixtures_load=None), False),
    ],
)
def test_needs_docker(qa: QaConfig, expected: bool) -> None:
    assert needs_docker(qa) is expected
