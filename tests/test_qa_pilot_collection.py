from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from lib import cli, qa_exploration
from lib.factory_md import load_factory_md
from lib.handoff import parse_comment
from lib.orch_yml import load_orch_yml
from lib.qa_cloud import Detail, decide
from lib.qa_runners import Runner
from lib.queue import job_from_row
from tests.qa_fakes import FakeRunner
from tests.regenerate_brief_snapshots import BASE_COMMIT
from tests.test_factory_md import VALID, write_factory
from tests.test_qa_pilot_worker import (
    _ADVISORY,
    _DISPATCH_EXPLORE,
    _RowsPage,
    _RuntimeHarness,
    _finish_mandatory_result,
    _no_pilot_baseline,
    _run_delivered_command,
    page as page,
    server as server,
)

_UNTRUSTED_CASES = [
    ("revision", "stale measurement (revision)"),
    ("runner", "stale measurement (runner)"),
    ("attempt", "stale measurement (attempt)"),
    ("missing-measurement", "no post-boot receipt"),
    ("missing-receipt", "no post-boot receipt"),
    ("proof-changed", "required proof changed during exploration"),
    ("malformed-record", "malformed exploration record"),
    ("foreign-run", "record is for another run, lane or commit"),
    ("out-of-scope-probe", "dropped: 1 out-of-charter"),
    ("artifact-outside-exploration", "artifact outside exploration"),
    ("old-bundle-without-receipt", "no post-boot receipt"),
]


@pytest.mark.parametrize(("case", "expected"), _UNTRUSTED_CASES, ids=[item[0] for item in _UNTRUSTED_CASES])
def test_untrusted_exploration_inputs_cannot_add_findings(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    server: str,
    page: _RowsPage,
    case: str,
    expected: str,
) -> None:
    _, control_header = _no_pilot_baseline(tmp_path, server, page)
    fx = _RuntimeHarness(tmp_path, monkeypatch, server, page)
    detail = fx.enqueue()
    fx.worker.tick()

    [lane] = fx.runners["claude-cloud"].launched
    [row] = fx.rows()
    folder = tmp_path / "worker-1"
    fx.write_result(row, folder)

    if case != "missing-measurement":
        fx.seed_lane(row.lane_id)
        _run_delivered_command(lane.brief, folder)

    measurement_path = folder / "exploration/measurement.json"
    record_path = folder / qa_exploration.RECORD

    if case in ("revision", "runner", "attempt"):
        measurement = json.loads(measurement_path.read_bytes())
        measurement["receipt"]["binding"][case] = {
            "revision": BASE_COMMIT,
            "runner": "cursor-cloud",
            "attempt": 2,
        }[case]
        measurement_path.write_text(json.dumps(measurement), encoding="utf-8")
    elif case == "missing-receipt":
        measurement = json.loads(measurement_path.read_bytes())
        measurement["receipt"] = None
        measurement_path.write_text(json.dumps(measurement), encoding="utf-8")
    elif case == "proof-changed":
        measurement = json.loads(measurement_path.read_bytes())
        measurement["investigation"]["artifacts_intact"] = False
        measurement_path.write_text(json.dumps(measurement), encoding="utf-8")
    elif case == "malformed-record":
        record_path.write_bytes(b'{"observations":')
    elif case == "foreign-run":
        record = json.loads(record_path.read_bytes())
        record["run_id"] = "qa-run-foreign"
        record_path.write_text(json.dumps(record), encoding="utf-8")
    elif case == "out-of-scope-probe":
        record = json.loads(record_path.read_bytes())
        record["observations"][0]["probe"] = "unlisted-probe"
        record_path.write_text(json.dumps(record), encoding="utf-8")
    elif case == "artifact-outside-exploration":
        record = json.loads(record_path.read_bytes())
        record["observations"][0]["artifacts"] = ["../result.json"]
        record_path.write_text(json.dumps(record), encoding="utf-8")
    elif case == "old-bundle-without-receipt":
        measurement_path.unlink()

    fields, body = _finish_mandatory_result(fx, detail, row, folder, "PASS")
    assert fields == control_header
    assert decide(fx.rows(), Detail.of(detail)).result == control_header["result"]

    [block] = [part for part in body.split("\n\n") if "Exploratory observations" in part]
    if case == "out-of-scope-probe":
        assert block.startswith(_ADVISORY)
        assert expected in block
    else:
        assert block == f"{_ADVISORY} {expected}"
    assert "`selection-rapid-switch`" not in body
    assert "`unlisted-probe`" not in body
    assert not re.search(r"^- `[^`]+`$", block, re.M)


def test_repeated_intake_counts_each_probe_once(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    server: str,
    page: _RowsPage,
) -> None:
    runners_by_name: dict[str, Runner] = {}

    def reuse_runner(name: str) -> Runner:
        return runners_by_name.setdefault(name, FakeRunner(name))

    fx = _RuntimeHarness(tmp_path, monkeypatch, server, page, make_runner=reuse_runner)
    detail = fx.enqueue(exploration={**_DISPATCH_EXPLORE, "actions": 2})
    fx.worker.tick()

    [lane] = fx.runners["claude-cloud"].launched
    [row] = fx.rows()
    folder = tmp_path / "worker-1"
    fx.write_result(row, folder)
    fx.seed_lane(row.lane_id)
    _run_delivered_command(lane.brief, folder)

    record_path = folder / qa_exploration.RECORD
    record = json.loads(record_path.read_bytes())
    obs = record["observations"][0]
    artifact = obs["artifacts"][0]
    duplicated = {**obs, "artifacts": [artifact, artifact]}
    record["observations"] = [duplicated, dict(duplicated)]
    record_path.write_text(json.dumps(record), encoding="utf-8")

    fx.upload(row, folder)
    with fx.worker.queue.connect() as conn:
        job = job_from_row(conn.execute("SELECT * FROM jobs WHERE id = ?", (row.job_id,)).fetchone(), conn)
    assert fx.worker._intake(fx.worker._plan(job), row) is not None
    assert not fx.posted

    write_factory(
        tmp_path,
        {
            **VALID,
            "qa": {
                "enabled": True,
                "profile": "none",
                "runners": ["claude-cloud"],
                "claude_cloud": {"environment": "qa-x"},
                "lane": {"boot": "python app.py", "base_url": server},
            },
        },
    )
    updated_factory, findings = load_factory_md(tmp_path / "factory.md")
    assert updated_factory is not None and findings == []
    assert updated_factory.qa is not None
    assert updated_factory.qa.exploration is None
    assert updated_factory.qa.fixtures_load is None
    fx.factory = updated_factory

    orch_cfg, orch_findings = load_orch_yml(tmp_path / "orch.yml")
    assert orch_findings == []
    restarted = cli._qa_runtime(tmp_path / "orch.db", orch_cfg)
    restarted.tick()
    restarted.tick()

    assert len(fx.posted) == 1
    _, body = fx.posted[0]
    assert parse_comment(body).as_dict()["result"] == "PASS"
    assert decide(fx.rows(), Detail.of(detail)).result == "PASS"

    [block] = [part for part in body.split("\n\n") if "Exploratory observations" in part]
    assert block.count("`selection-rapid-switch`") == 1
    assert "dropped: 1 out-of-charter" in block
    assert block.count(f"`{artifact}`") == 1
    assert "reset confirmed" in block
