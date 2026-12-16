from __future__ import annotations

import json
import re
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from lib import cli, linear_upload, qa_charter, qa_cloud, qa_evidence, qa_exploration, qa_lane_investigation
from lib.brief.qa import AFTER_SCREENSHOT
from lib.dispatch import qa as dispatch_qa
from lib.factory_md import load_factory_md
from lib.handoff import parse_comment
from lib.orch_yml import load_orch_yml
from lib.qa_cloud import Detail, ExplorationBinding, decide, exploration_status
from lib.qa_run_detail import LANE_FILES_MAX, OBSERVED_LIMIT, next_evidence_expiry, read_qa_run_detail
from lib.qa_runners import Runner
from lib.qa_storage import RESULT_NAME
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

_RUN_ID = "a" * 32
_UNTRUSTED_CASES = [
    ("revision", "eligible", "stale measurement (revision)"),
    ("runner", "eligible", "stale measurement (runner)"),
    ("attempt", "eligible", "stale measurement (attempt)"),
    ("missing-measurement", "eligible", "no post-boot receipt"),
    ("missing-receipt", "eligible", "no post-boot receipt"),
    ("proof-changed", "eligible", "required proof changed during exploration"),
    ("malformed-record", "offered", "malformed exploration record"),
    ("missing-record", "offered", "no exploration record"),
    ("foreign-run", "offered", "record is for another run, lane or commit"),
    ("out-of-scope-probe", "reset-confirmed", "dropped: 1 out-of-charter"),
    ("artifact-outside-exploration", "offered", "artifact outside exploration"),
    ("old-bundle-without-receipt", "eligible", "no post-boot receipt"),
]


def _enqueue_run(fx: _RuntimeHarness, **kwargs) -> dict:
    detail = fx.enqueue(run_id=_RUN_ID, **kwargs)
    with fx.worker.queue.connect() as conn:
        conn.execute(
            "INSERT INTO qa_runs (run_id, repo, ticket_id, head, round, scope, runner, arm, job_id, state, started_at) "
            "SELECT ?, repo, ticket_id, head, 1, ?, ?, ?, id, 'queued', created_at FROM jobs",
            (_RUN_ID, detail["scope"], detail["runner"], detail["arm"]),
        )
    return detail


def _report_run(fx: _RuntimeHarness, header: dict) -> None:
    with fx.worker.queue.connect() as conn:
        conn.execute(
            "UPDATE qa_runs SET state = 'reported', result = ?, cause = ?, "
            "comment_id = (SELECT handoff_comment_id FROM jobs WHERE id = qa_runs.job_id) WHERE run_id = ?",
            (header["result"], header.get("cause"), _RUN_ID),
        )


def _run_detail(root: Path) -> dict:
    with closing(sqlite3.connect(root / "orch.db")) as conn:
        detail = read_qa_run_detail(conn, _RUN_ID, evidence_root=(root / "evidence").resolve())
    assert detail is not None
    return detail


@pytest.mark.parametrize(("outcome", "expected"), [("verified", "PASS"), ("failed", "FAIL")])
def test_advisory_artifacts_leave_required_outcomes_unchanged(
    tmp_path: Path, server: str, page: _RowsPage, outcome: str, expected: str,
) -> None:
    def collect(root: Path, *, advisory: bool) -> dict:
        root.mkdir()
        with pytest.MonkeyPatch.context() as patch:
            fx = _RuntimeHarness(root, patch, server, page)
            detail = _enqueue_run(fx)
            fx.worker.tick()
            [head] = fx.rows()
            folder = root / "worker-1"
            result, files = fx.write_result(head, folder, outcome=outcome)
            if advisory:
                [launched] = fx.runners[head.runner].launched
                fx.seed_lane(head.lane_id)
                _run_delivered_command(launched.brief, folder)
                (folder / "exploration" / AFTER_SCREENSHOT).write_bytes(b"optional screenshot")

            required = {"result.json": result, **files}
            for path, content in required.items():
                assert (folder / path).read_bytes() == content
            header, body = _finish_mandatory_result(fx, detail, head, folder, expected)
            _report_run(fx, header)

        rows = fx.rows()
        decision = decide(rows, Detail.of(detail))
        assert decision.cause == header.get("cause")
        for row in rows:
            assert row.attempt == 1
            assert qa_cloud.rejection(row, row.result, fx.factory.qa.verify) is None
        run = _run_detail(root)
        with fx.worker.queue.connect() as conn:
            status = dispatch_qa._status(conn, fx.repo, run["ticket_id"], detail["head"])
            evidence_dir, visual = conn.execute("SELECT evidence_dir, visual FROM qa_runs").fetchone()
        gate = dispatch_qa.decide_gate("APPROVE", status)
        checked = dispatch_qa.decide_gate("APPROVE", status, checked=True)
        if expected == "PASS":
            assert isinstance(gate, dispatch_qa.CheckEvidence)
            assert isinstance(checked, dispatch_qa.Proceed)
        else:
            assert isinstance(gate, dispatch_qa.FixFromQa)
            assert checked == gate

        run_folder = Path(evidence_dir)
        lanes = [(row.lane_no, run_folder / f"lane-{row.lane_no}") for row in rows]
        screenshots = qa_evidence.visual_evidence_files(run_folder)
        uploads = tuple(pick.name for pick in linear_upload.subset(lanes).uploads)
        assert visual == 1
        assert screenshots == uploads == tuple(f"lane-{n}/s-1/{AFTER_SCREENSHOT}" for n, _ in lanes)

        [block] = [part for part in body.split("\n\n") if part.startswith(_ADVISORY)]
        exploration = run["evidence"].pop("exploratory")
        if advisory:
            assert "`selection-rapid-switch`" in block
            [finding] = exploration["findings"]
            assert finding["probe"] == "selection-rapid-switch"
            assert (run_folder / "lane-1/exploration" / AFTER_SCREENSHOT).is_file()
        else:
            assert block == f"{_ADVISORY} no post-boot receipt"
            assert exploration["findings"] == []

        run.pop("started_at")
        for lane in run["lanes"]:
            for key in ("lane", "started_at", "finished_at", "elapsed_seconds"):
                lane.pop(key)
            lane["checkpoint_keys"] = sorted(lane["checkpoint_keys"].values())
            lane["files"] = [item for item in lane["files"] if not item["path"].startswith("exploration/")]
        return {
            "required": required,
            "stored": {path: (run_folder / "lane-1" / path).read_bytes() for path in required},
            "report": body.replace(block, ""),
            "decision": decision,
            "gate": gate,
            "run": run,
        }

    baseline = collect(tmp_path / "required", advisory=False)
    assert collect(tmp_path / "with-advisory", advisory=True) == baseline


@pytest.mark.parametrize(("case", "stage", "expected"), _UNTRUSTED_CASES, ids=[item[0] for item in _UNTRUSTED_CASES])
def test_untrusted_exploration_inputs_cannot_add_findings(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    server: str,
    page: _RowsPage,
    case: str,
    stage: str,
    expected: str,
) -> None:
    _, control_header = _no_pilot_baseline(tmp_path, server, page)
    fx = _RuntimeHarness(tmp_path, monkeypatch, server, page)
    detail = _enqueue_run(fx)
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
    elif case == "missing-record":
        record_path.unlink()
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

    _report_run(fx, fields)
    run = _run_detail(tmp_path)
    assert run["verdict"] == control_header["result"]
    assert [scenario["result"] for scenario in run["scenarios"]] == ["verified"]
    assert run["evidence"]["scenarios"][0]["current_proof"] is True
    assert run["evidence"]["environment"]["manifest"] is None
    exp = run["evidence"]["exploratory"]
    assert exp["findings"] == []
    [summary] = exp["lanes"]
    assert summary["finding_count"] == 0
    assert summary["stage"] == stage
    if case == "out-of-scope-probe":
        assert summary["status"] == "recorded"
    else:
        missing = case in {"missing-measurement", "missing-receipt", "missing-record", "old-bundle-without-receipt"}
        assert summary["status"] == ("unavailable" if missing else "refused")
        assert summary["unavailable_reason"] == expected


@pytest.mark.parametrize("actions", [1, 2], ids=["actions-1", "actions-2"])
def test_repeated_intake_counts_each_probe_once(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    server: str,
    page: _RowsPage,
    actions: int,
) -> None:
    artifact = "exploration/selection-rapid-switch.json"

    def mutate(folder: Path) -> None:
        record_path = folder / qa_exploration.RECORD
        record = json.loads(record_path.read_bytes())
        obs = record["observations"][0]
        assert obs["artifacts"] == [artifact]
        duplicated = {**obs, "artifacts": [artifact, artifact]}
        record["observations"] = [duplicated, dict(duplicated)]
        record_path.write_text(json.dumps(record), encoding="utf-8")

    _, _, block = _restart_and_collect(
        tmp_path,
        monkeypatch,
        server,
        page,
        exploration={**_DISPATCH_EXPLORE, "actions": actions},
        mutate=mutate,
    )
    assert block.count("`selection-rapid-switch`") == 1
    assert "stopped: charter-done" in block
    assert "action-budget" not in block
    assert "dropped: 1 out-of-charter, 0 over-budget" in block
    assert block.count(f"`{artifact}`") == 1
    assert "reset confirmed" in block

    for _ in range(2):
        exp = _run_detail(tmp_path)["evidence"]["exploratory"]
        [summary] = exp["lanes"]
        assert summary["status"] == "recorded"
        assert summary["reset_confirmed"] is True
        assert summary["stopped"] == "charter-done"
        assert summary["finding_count"] == 1
        [finding] = exp["findings"]
        assert finding["probe"] == "selection-rapid-switch"
        assert finding["advisory"] is True
        [link] = finding["artifacts"]
        assert link["path"] == artifact
        assert link["url"] == f"/qa/runs/{_RUN_ID}/lane-1/{artifact}"
        assert link["status"] == "available"
        assert link["current_proof"] is False


@pytest.mark.parametrize(
    ("file", "damage", "stage", "reason"),
    [
        ("measurement.json", "sha256", "eligible", "exploration receipt failed integrity check (sha256)"),
        ("measurement.json", "expired", "eligible", "exploration receipt expired"),
        ("measurement.json", "symlink", "eligible", "no post-boot receipt"),
        ("exploration.json", "expired", "offered", "exploration record expired"),
        ("exploration.json", "symlink", "offered", "malformed exploration record"),
        ("selection-rapid-switch.json", "sha256", "offered", "missing probe evidence"),
        ("selection-rapid-switch.json", "expired", "offered", "missing probe evidence"),
        ("selection-rapid-switch.json", "symlink", "offered", "missing probe evidence"),
    ],
)
def test_run_detail_rechecks_exploration_evidence_after_collection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, server: str, page: _RowsPage,
    file: str, damage: str, stage: str, reason: str,
) -> None:
    _restart_and_collect(tmp_path, monkeypatch, server, page)
    [manifest_path] = (tmp_path / "evidence").rglob("lane-1/manifest.json")
    path = f"exploration/{file}"
    if damage == "symlink":
        source = manifest_path.parent / path
        outside = source.rename(tmp_path / file)
        source.symlink_to(outside)
    else:
        manifest = json.loads(manifest_path.read_bytes())
        if damage == "expired":
            next(item for item in manifest["files"] if item["path"] == path)["expires_at"] = 1
        else:
            manifest["mismatches"].append({"path": path, "reason": damage})
        manifest["files"][:0] = [{"path": f"before-{n}"} for n in range(LANE_FILES_MAX)]
        manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
        if damage == "expired":
            with closing(sqlite3.connect(tmp_path / "orch.db")) as conn:
                assert next_evidence_expiry(conn, _RUN_ID, evidence_root=tmp_path / "evidence", now=0) == 1

    exp = _run_detail(tmp_path)["evidence"]["exploratory"]
    assert exp["findings"] == []
    [summary] = exp["lanes"]
    assert (summary["stage"], summary["unavailable_reason"]) == (stage, reason)


def _restart_and_collect(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    server: str,
    page: _RowsPage,
    *,
    exploration: dict[str, object] | None = None,
    live: list[dict[str, object]] | None = None,
    mutate: object = None,
    deliver: bool = True,
) -> tuple[dict[str, object], str, str | None]:
    runners_by_name: dict[str, Runner] = {}

    def reuse_runner(name: str) -> Runner:
        return runners_by_name.setdefault(name, FakeRunner(name))

    fx = _RuntimeHarness(tmp_path, monkeypatch, server, page, make_runner=reuse_runner)
    enqueue_kwargs: dict[str, object] = {}
    if exploration is not None:
        enqueue_kwargs["exploration"] = exploration
    detail = _enqueue_run(fx, **enqueue_kwargs)
    if live is not None:
        detail["live"] = live
        with fx.worker.queue.connect() as conn:
            job_id = conn.execute("SELECT id FROM jobs").fetchone()[0]
            conn.execute("UPDATE jobs SET detail = ? WHERE id = ?", (json.dumps(detail), job_id))
            conn.commit()
    fx.worker.tick()

    [lane] = fx.runners["claude-cloud"].launched
    [row] = fx.rows()
    folder = tmp_path / "worker-1"
    fx.write_result(row, folder)
    if deliver:
        fx.seed_lane(row.lane_id)
        _run_delivered_command(lane.brief, folder)

    if callable(mutate):
        mutate(folder)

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
    header = parse_comment(body).as_dict()
    _report_run(fx, header)
    assert header["result"] == "PASS"
    assert decide(fx.rows(), Detail.of(detail)).result == "PASS"
    blocks = [part for part in body.split("\n\n") if "Exploratory observations" in part]
    assert len(blocks) <= 1
    return header, body, blocks[0] if blocks else None


def _rewrite_json(path: Path, change: object) -> None:
    data = json.loads(path.read_bytes())
    change(data)
    path.write_text(json.dumps(data), encoding="utf-8")


def _damage_after_collection(root: Path, path: str) -> None:
    [manifest_path] = (root / "evidence").rglob("lane-1/manifest.json")
    _rewrite_json(manifest_path, lambda manifest: manifest["mismatches"].append({"path": path, "reason": "sha256"}))


def _unconfirm_reset(folder: Path) -> None:
    _rewrite_json(folder / "exploration/measurement.json", lambda m: m["investigation"].update(reset_verified=False))
    _rewrite_json(folder / qa_exploration.RECORD, lambda r: r["reset"].update(verified=False))


_STAGE_CASES = {
    "requested-write-action": (
        "requested", "only read exploration is supported", {"exploration": {**_DISPATCH_EXPLORE, "action": "write"}},
    ),
    "requested-budget": (
        "requested", "budget exceeds half the lane timeout", {"exploration": {**_DISPATCH_EXPLORE, "minutes": 31}},
    ),
    "eligible-interrupted": ("eligible", "no post-boot receipt", {"deliver": False}),
    "eligible-proof-changed": (
        "eligible",
        "required proof changed during exploration",
        {"mutate": lambda folder: _rewrite_json(
            folder / "exploration/measurement.json", lambda m: m["investigation"].update(artifacts_intact=False),
        )},
    ),
    "offered-no-record": (
        "offered", "no exploration record", {"mutate": lambda folder: (folder / qa_exploration.RECORD).unlink()},
    ),
    "offered-record-tampered": ("offered", "exploration record failed integrity check (sha256)", {}),
    "executed-reset-unconfirmed": ("executed", "reset unconfirmed", {"mutate": _unconfirm_reset}),
    "reset-confirmed": ("reset-confirmed", None, {}),
}


@pytest.mark.parametrize("case", list(_STAGE_CASES))
def test_restarted_worker_reports_each_exploration_stage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, server: str, page: _RowsPage, case: str,
) -> None:
    stage, reason, kwargs = _STAGE_CASES[case]
    deliver = stage != "requested"
    _, _, block = _restart_and_collect(
        tmp_path, monkeypatch, server, page, **{"deliver": deliver, **kwargs},
    )
    if case == "offered-record-tampered":
        assert block is not None and "reset confirmed" in block
        _damage_after_collection(tmp_path, qa_exploration.RECORD)
    elif stage == "requested" or case == "eligible-interrupted":
        assert block is None
    elif stage in ("eligible", "offered"):
        assert block == f"{_ADVISORY} {reason}"
    else:
        assert block is not None and block.startswith(_ADVISORY)
        assert ("reset unconfirmed" if reason else "reset confirmed") in block

    first = _run_detail(tmp_path)
    assert first["verdict"] == "PASS"
    exp = first["evidence"]["exploratory"]
    assert (exp["advisory"], exp["affects_verdict"]) == (True, False)
    [summary] = exp["lanes"]
    assert (summary["stage"], summary["stage_reason"]) == (stage, reason)
    if stage in ("executed", "reset-confirmed"):
        assert summary["status"] == "recorded"
        assert summary["reset_confirmed"] is (stage == "reset-confirmed")
        [finding] = exp["findings"]
        assert finding["probe"] == "selection-rapid-switch"
        assert all(link["current_proof"] is False for link in finding["artifacts"])
    else:
        assert summary["unavailable_reason"] == reason
        assert (summary["status"] == "skipped") is (stage == "requested")
        assert exp["findings"] == []
    assert _run_detail(tmp_path)["evidence"]["exploratory"] == exp


def test_restart_keeps_one_bounded_counterexample_and_artifact_link(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, server: str, page: _RowsPage,
) -> None:
    artifact = "exploration/selection-rapid-switch.json"
    shown = "stale-" + "z" * 5000

    def mutate(folder: Path) -> None:
        captures = json.loads((folder / artifact).read_bytes())
        for capture in captures:
            capture["shown"] = shown
        (folder / artifact).write_text(json.dumps(captures), encoding="utf-8")
        obs = qa_lane_investigation.selection_observation(tuple(qa_charter.Capture(**c) for c in captures))
        _rewrite_json(folder / qa_exploration.RECORD, lambda record: record["observations"][0].update(
            steps=list(obs.steps), observed=obs.observed, counterevidence=obs.counterevidence,
            artifacts=list(obs.artifacts),
        ))

    _, body, block = _restart_and_collect(tmp_path, monkeypatch, server, page, mutate=mutate)
    assert block is not None
    prefix = f"shown={shown[:40]}"
    [line] = [item for item in block.splitlines() if item.startswith("  Counterevidence: ")]
    counter = line.removeprefix("  Counterevidence: ")
    assert counter.startswith("previous=") and prefix in counter
    assert len(counter) == qa_exploration.MAX_TEXT
    assert body.count(counter[:200]) == 1
    assert body.count(f"`{artifact}`") == 1

    detail = _run_detail(tmp_path)
    [finding] = detail["evidence"]["exploratory"]["findings"]
    assert len(finding["counterevidence"]) <= OBSERVED_LIMIT
    assert finding["counterevidence"].startswith(counter[:200])
    assert json.dumps(detail).count(counter[:200]) == 1
    [link] = finding["artifacts"]
    assert (link["path"], link["status"], link["current_proof"]) == (artifact, "available", False)
    assert link["url"] == f"/qa/runs/{_RUN_ID}/lane-1/{artifact}"
    for scenario in detail["evidence"]["scenarios"]:
        listed = [scenario.get(key) for key in ("before", "after", "visual")]
        listed += scenario.get("unavailable_artifacts") or []
        assert artifact not in json.dumps(listed)


@pytest.mark.parametrize(
    ("case", "stale"),
    [
        ("deleted-capture", True),
        ("null-capture", True),
        ("empty-artifacts", True),
        ("fabricated-counterevidence", False),
        ("fabricated-observed", False),
        ("fabricated-steps", False),
        ("suppressed-counterevidence", True),
        ("extra-artifact", False),
        ("mismatched-capture-pair", False),
        ("valid-stale-control", True),
    ],
)
def test_missing_or_unusable_probe_evidence_cannot_support_finding(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    server: str,
    page: _RowsPage,
    case: str,
    stale: bool,
) -> None:
    page.stale = stale

    def mutate(folder: Path) -> None:
        capture_path = folder / "exploration/selection-rapid-switch.json"
        record_path = folder / qa_exploration.RECORD
        if case == "deleted-capture":
            capture_path.unlink()
        elif case == "null-capture":
            capture_path.write_text("null", encoding="utf-8")
        elif case == "empty-artifacts":
            record = json.loads(record_path.read_bytes())
            record["observations"][0]["artifacts"] = []
            record_path.write_text(json.dumps(record), encoding="utf-8")
        elif case == "fabricated-counterevidence":
            record = json.loads(record_path.read_bytes())
            record["observations"][0]["counterevidence"] = "previous=1 requested=2 selected=2 shown=1"
            record_path.write_text(json.dumps(record), encoding="utf-8")
        elif case == "fabricated-observed":
            record = json.loads(record_path.read_bytes())
            obs = record["observations"][0]
            obs["observed"] = obs["observed"].replace("shown=2", "shown=1")
            record_path.write_text(json.dumps(record), encoding="utf-8")
        elif case == "fabricated-steps":
            record = json.loads(record_path.read_bytes())
            record["observations"][0]["steps"] = ["Select 1", "Claimed stale detail panel"]
            record_path.write_text(json.dumps(record), encoding="utf-8")
        elif case == "suppressed-counterevidence":
            record = json.loads(record_path.read_bytes())
            record["observations"][0]["counterevidence"] = None
            record_path.write_text(json.dumps(record), encoding="utf-8")
        elif case == "extra-artifact":
            (folder / "exploration/extra.json").write_text('{"ok": true}', encoding="utf-8")
            record = json.loads(record_path.read_bytes())
            record["observations"][0]["artifacts"].append("exploration/extra.json")
            record_path.write_text(json.dumps(record), encoding="utf-8")
        elif case == "mismatched-capture-pair":
            captures = json.loads(capture_path.read_bytes())
            captures[1]["requested"] = "3"
            captures[1]["selected"] = "3"
            captures[1]["shown"] = "3"
            capture_path.write_text(json.dumps(captures), encoding="utf-8")

    _, body, block = _restart_and_collect(tmp_path, monkeypatch, server, page, mutate=mutate)
    exp = _run_detail(tmp_path)["evidence"]["exploratory"]
    if case == "valid-stale-control":
        [finding] = exp["findings"]
        assert "previous=1 requested=2 selected=2 shown=1" in finding["counterevidence"]
        assert "`selection-rapid-switch`" in block
        assert "Counterevidence: previous=1 requested=2 selected=2 shown=1" in block
        assert "`exploration/selection-rapid-switch.json`" in block
    else:
        assert exp["findings"] == []
        assert exp["lanes"][0]["unavailable_reason"] == "missing probe evidence"
        assert block == f"{_ADVISORY} missing probe evidence"
        assert "Observed:" not in body
        assert "Counterevidence:" not in body
        assert "`selection-rapid-switch`" not in body


def test_exploration_status_requires_artifact_reader_for_observations(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    server: str,
    page: _RowsPage,
) -> None:
    fx = _RuntimeHarness(tmp_path, monkeypatch, server, page)
    detail = fx.enqueue()
    fx.worker.tick()
    [lane] = fx.runners["claude-cloud"].launched
    [row] = fx.rows()
    folder = tmp_path / "worker-1"
    fx.write_result(row, folder)
    fx.seed_lane(row.lane_id)
    _run_delivered_command(lane.brief, folder)

    config = qa_exploration.config(detail["exploration"])
    assert config is not None
    parsed_detail = Detail.of(detail)
    scenarios = tuple(qa_cloud._scenario(parsed_detail.live[item]) for item in row.scenarios)
    root = folder.resolve()
    binding = ExplorationBinding(
        commit=row.commit,
        run_id=row.run_id,
        lane_id=row.lane_id,
        lane_no=row.lane_no,
        attempt=row.attempt,
        runner=row.runner,
        kind=row.kind,
    )
    status = exploration_status(
        config,
        scenarios,
        binding=binding,
        timeout_minutes=fx.factory.qa.timeout_minutes,
        reset=fx.factory.qa.fixtures_load,
        measurement=qa_cloud._read_measurement(folder),
        record=qa_exploration._load_record(folder),
        resolve_artifact=lambda item: qa_exploration._artifact(folder, root, item),
        read_artifact=None,
    )
    assert status is not None
    assert status.stage == "offered"
    assert status.reason == "missing probe evidence"
    assert status.record is None


@pytest.mark.parametrize(
    "case",
    [
        "actions-zero-time-budget",
        "stopped-mismatch",
        "probe-error-with-observation",
        "reset-verified-false",
        "agreed-reset-unverified",
    ],
)
def test_measurement_and_record_must_agree_on_execution_and_reset(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    server: str,
    page: _RowsPage,
    case: str,
) -> None:
    def mutate(folder: Path) -> None:
        measurement_path = folder / "exploration/measurement.json"
        record_path = folder / qa_exploration.RECORD
        measurement = json.loads(measurement_path.read_bytes())
        record = json.loads(record_path.read_bytes())
        if case == "actions-zero-time-budget":
            measurement["investigation"]["actions"] = 0
            measurement["investigation"]["stopped"] = "time-budget"
        elif case == "stopped-mismatch":
            measurement["investigation"]["stopped"] = "time-budget"
        elif case == "probe-error-with-observation":
            measurement["investigation"]["stopped"] = "probe-error"
            record["stopped"] = "probe-error"
        elif case == "reset-verified-false":
            measurement["investigation"]["reset_verified"] = False
        elif case == "agreed-reset-unverified":
            measurement["investigation"]["reset_verified"] = False
            record["reset"]["verified"] = False
        measurement_path.write_text(json.dumps(measurement), encoding="utf-8")
        record_path.write_text(json.dumps(record), encoding="utf-8")

    _, body, block = _restart_and_collect(tmp_path, monkeypatch, server, page, mutate=mutate)
    exp = _run_detail(tmp_path)["evidence"]["exploratory"]
    if case == "agreed-reset-unverified":
        assert exp["lanes"][0]["reset_confirmed"] is False
        assert exp["lanes"][0]["status"] == "recorded"
        assert "reset unconfirmed" in block
        assert "reset confirmed" not in block
    else:
        assert exp["findings"] == []
        assert exp["lanes"][0]["unavailable_reason"] == "exploration record disagrees with measurement"
        assert block == f"{_ADVISORY} exploration record disagrees with measurement"
        assert "`selection-rapid-switch`" not in body
        assert "charter-done" not in body
        assert "reset confirmed" not in body


def test_recovery_restricts_to_post_boot_selected_probes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    server: str,
    page: _RowsPage,
) -> None:
    live = [{
        "id": "qa-1",
        "criterion": "ac-1",
        "steps": "Select a row from the list.",
        "passes": "Its details appear.",
        "saves": [],
        "pack": "none",
    }]

    def mutate(folder: Path) -> None:
        record_path = folder / qa_exploration.RECORD
        record = json.loads(record_path.read_bytes())
        record["observations"][0]["probe"] = "list-filter-clear"
        record["observations"][0]["observed"] = "The list failed to clear."
        record_path.write_text(json.dumps(record), encoding="utf-8")

    _, body, block = _restart_and_collect(
        tmp_path,
        monkeypatch,
        server,
        page,
        exploration={**_DISPATCH_EXPLORE, "actions": 3},
        live=live,
        mutate=mutate,
    )
    assert block.startswith(_ADVISORY)
    assert "dropped: 1 out-of-charter" in block
    assert "list-filter-clear" not in body
    assert "The list failed to clear." not in body
    assert not re.search(r"^- `[^`]+`$", block, re.M)


def test_post_boot_skips_list_only_scenario_without_selected_probe(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    server: str,
    page: _RowsPage,
) -> None:
    fx = _RuntimeHarness(tmp_path, monkeypatch, server, page)
    detail = fx.enqueue(exploration={**_DISPATCH_EXPLORE, "actions": 2})
    detail["live"] = [{
        "id": "qa-1",
        "criterion": "ac-1",
        "steps": "Scroll the list.",
        "passes": "All rows appear.",
        "saves": [],
        "pack": "none",
    }]
    with fx.worker.queue.connect() as conn:
        job_id = conn.execute("SELECT id FROM jobs").fetchone()[0]
        conn.execute("UPDATE jobs SET detail = ? WHERE id = ?", (json.dumps(detail), job_id))
        conn.commit()
    fx.worker.tick()

    [lane] = fx.runners["claude-cloud"].launched
    assert "Post-boot investigation (optional)" not in lane.brief
    [row] = fx.rows()
    folder = tmp_path / "worker-1"
    fx.write_result(row, folder)
    _, body = _finish_mandatory_result(fx, detail, row, folder, "PASS")
    assert "Exploratory observations" not in body


def test_parse_record_deduplicates_probes_before_action_budget() -> None:
    def obs(probe: str) -> dict[str, object]:
        return {
            "probe": probe,
            "steps": ["step"],
            "observed": "ok",
            "counterevidence": None,
            "artifacts": ["exploration/p.json", "exploration/p.json"],
        }

    record = {
        "run_id": "run-1",
        "lane": 1,
        "commit": "abc1234",
        "started_at": "2026-12-14T10:00:00Z",
        "ended_at": "2026-12-14T10:01:00Z",
        "stopped": "charter-done",
        "observations": [obs("p1"), obs("p1"), obs("p2")],
        "reset": {"command": "make seed", "exit_code": 0, "verified": True},
    }
    two = qa_exploration.parse_record(
        record,
        run_id="run-1",
        lane=1,
        commit="abc1234",
        allowed=frozenset({"p1", "p2"}),
        actions=2,
        minutes=2,
        expected_reset="make seed",
        resolve_artifact=lambda item: item if isinstance(item, str) else None,
        deduplicate_probes=True,
    )
    assert isinstance(two, qa_exploration.Exploration)
    assert [item.probe for item in two.observations] == ["p1", "p2"]
    assert two.observations[0].artifacts == ("exploration/p.json",)
    assert two.stopped == "charter-done"
    assert two.dropped_out_of_charter == 1
    assert two.dropped_over_budget == 0

    one = qa_exploration.parse_record(
        record,
        run_id="run-1",
        lane=1,
        commit="abc1234",
        allowed=frozenset({"p1", "p2"}),
        actions=1,
        minutes=2,
        expected_reset="make seed",
        resolve_artifact=lambda item: item if isinstance(item, str) else None,
        deduplicate_probes=True,
    )
    assert isinstance(one, qa_exploration.Exploration)
    assert [item.probe for item in one.observations] == ["p1"]
    assert one.stopped == "action-budget"
    assert one.dropped_out_of_charter == 1
    assert one.dropped_over_budget == 1



def _exploration_lanes(detail: dict) -> list[tuple[object, ...]]:
    return [
        (lane["lane_no"], lane["attempt"], lane["stage"], lane["stage_reason"], lane["status"], lane["finding_count"])
        for lane in detail["evidence"]["exploratory"]["lanes"]
    ]


def test_replaced_attempt_keeps_its_exploration_stage_without_counting_findings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, server: str, page: _RowsPage,
) -> None:
    runners_by_name: dict[str, Runner] = {}
    fx = _RuntimeHarness(
        tmp_path, monkeypatch, server, page, make_runner=lambda name: runners_by_name.setdefault(name, FakeRunner(name)),
    )
    _enqueue_run(fx)
    fx.worker.tick()
    [first] = fx.rows()
    [launched] = fx.runners["claude-cloud"].launched
    folder = tmp_path / "worker-1"
    fx.write_result(first, folder)
    _rewrite_json(folder / RESULT_NAME, lambda result: result.update(method="unknown"))
    fx.seed_lane(first.lane_id)
    _run_delivered_command(launched.brief, folder)
    fx.upload(first, folder)
    fx.worker.tick()

    orch_cfg, _ = load_orch_yml(tmp_path / "orch.yml")
    restarted = cli._qa_runtime(tmp_path / "orch.db", orch_cfg)
    restarted.tick()
    dropped, second = fx.rows()
    assert (dropped.state, dropped.reason, second.slice, second.attempt) == ("dropped", "wrong-method", 0, 2)
    fx.write_result(second, tmp_path / "worker-2")
    fx.upload(second, tmp_path / "worker-2")
    restarted.tick()
    restarted.tick()
    [(_, body)] = fx.posted
    _report_run(fx, parse_comment(body).as_dict())

    detail = _run_detail(tmp_path)
    assert detail["verdict"] == "PASS"
    assert _exploration_lanes(detail) == [
        (1, 1, "reset-confirmed", None, "replaced", 0),
        (2, 2, "requested", "replacement lane does not repeat exploration", "skipped", 0),
    ]
    assert detail["evidence"]["exploratory"]["findings"] == []
    assert detail["evidence"]["exploratory"]["lanes"][0]["unavailable_reason"] == "replaced after wrong-method"


def test_lane_ended_before_upload_reports_its_exploration_stage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, server: str, page: _RowsPage,
) -> None:
    runners_by_name: dict[str, Runner] = {}
    fx = _RuntimeHarness(
        tmp_path, monkeypatch, server, page, make_runner=lambda name: runners_by_name.setdefault(name, FakeRunner(name)),
    )
    _enqueue_run(fx)
    fx.worker.tick()
    [first] = fx.rows()
    fx.runners["claude-cloud"].end(first.agent_id)
    orch_cfg, _ = load_orch_yml(tmp_path / "orch.yml")
    restarted = cli._qa_runtime(tmp_path / "orch.db", orch_cfg)
    restarted.tick()
    [row] = fx.rows()
    assert (row.state, row.reason) == ("gap", "ended-without-result")

    expected = [(1, 1, "eligible", "ended-without-result", "unavailable", 0)]
    assert _exploration_lanes(_run_detail(tmp_path)) == expected
    with closing(sqlite3.connect(tmp_path / "orch.db")) as conn:
        detached = read_qa_run_detail(conn, _RUN_ID, evidence_root=None)
    assert detached is not None and _exploration_lanes(detached) == expected
