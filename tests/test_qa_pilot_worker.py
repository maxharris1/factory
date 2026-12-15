from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import sqlite3
import subprocess
import tarfile
import time
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from lib import cli, qa_exploration, qa_fixture_db
from lib.brief import BriefError, render_qa_brief
from lib.brief.qa import POST_BOOT_HEADING, PostBoot
from lib.commands import qa as qa_command
from lib.qa_lane_measure import LaneProbes, _parse_proc_stat_started
from tests.regenerate_brief_snapshots import BASE_COMMIT, HEAD, QA_CASES, QA_FACTS, QA_SNAPSHOTS
from tests.test_factory_md import VALID, write_factory
from tests.test_qa_brief import MANIFEST, _commands, sections
from tests.test_qa_lane_measure import (
    HAS_PROC_STAT, PROBE_ORDER, _Page, _main_document, _opener, _response, server as server,
)

REQUEST = {"scenario": 'Say "hi"\nthen wait', "minutes": 5, "nested": {"b": [1, 2], "a": None}}
SCOPE = PostBoot(
    revision=HEAD,
    run_id=QA_FACTS.run_id,
    lane_id="lane-1",
    lane_no=QA_FACTS.lane,
    attempt=2,
    runner="claude-cloud",
    deadline_epoch=1765800000.5,
    timeout_minutes=12,
    request=json.dumps(REQUEST, indent=2),
)
PILOT = replace(QA_FACTS, post_boot=SCOPE)
SECTION = "Post-boot investigation (optional)"
LIVE = {"id": "qa-1", "criterion": "ac-1", "steps": "Select a row.", "passes": "Its details appear."}
EXPLORE = {"minutes": 2, "actions": 1, "action": "read", "scenarios": ["qa-1"], "reset": "make seed"}
PROOF = b"observed details"
RESULT = json.dumps({
    "run_id": SCOPE.run_id, "lane": SCOPE.lane_no, "commit": HEAD, "kind": "head", "status": "PASS",
    "scenarios": [{"id": "s-1", "artifacts": [
        {"path": "s-1/output.txt", "size": len(PROOF), "sha256": hashlib.sha256(PROOF).hexdigest()},
    ]}],
}).encode()


def _command(section: str) -> list[str]:
    body = re.search(r"\n(`{3,})\n(.*?)\n\1", section, re.S).group(2)
    assert "\n" not in body
    return shlex.split(body)


def _lane_command(folder: Path, scope: PostBoot) -> list[str]:
    brief = render_qa_brief(replace(PILOT, post_boot=scope), scope.runner)
    argv = _command(sections(brief)[SECTION])[3:]
    argv[argv.index("--folder") + 1] = str(folder)
    return argv


def test_lane_investigate_waits_for_mandatory_result(tmp_path: Path) -> None:
    assert cli.main(_lane_command(tmp_path, SCOPE)) == 0
    record = json.loads((tmp_path / "exploration/measurement.json").read_bytes())
    assert record == {"offer": "mandatory result not written", "receipt": None, "error": None, "investigation": None}
    assert not (tmp_path / "result.json").exists()


@pytest.fixture
def worker(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    folder = tmp_path / "worker-1"
    (folder / "s-1").mkdir(parents=True)
    (folder / "s-1/output.txt").write_bytes(PROOF)
    (folder / "result.json").write_bytes(RESULT)
    monkeypatch.chdir(tmp_path)
    return folder


class _RowsPage(_Page):
    def __init__(self) -> None:
        super().__init__([_response(200)])
        self.rows = ["1", "2"]
        self.stale = False
        self.actions: list[str] = []
        self.timeouts: list[float] = []
        self.selected = ""

    def goto(self, url, *, timeout=None):
        if timeout is not None:
            self.timeouts.append(timeout)
        return super().goto(url)

    def locator(self, selector):
        assert selector == "body"
        return self

    def evaluate(self, expression, *, timeout):
        assert "data-qa-row" in expression
        self.timeouts.append(timeout)
        return self.rows

    def click(self, selector, *, no_wait_after, timeout):
        assert no_wait_after
        self.timeouts.append(timeout)
        self.selected = re.fullmatch(r'\[data-qa-row="(\d+)"\]', selector)[1]
        self.actions.append(self.selected)

    def wait_for_load_state(self, state, *, timeout):
        self.timeouts.append(timeout)
        self.actions.append(state)

    def reload(self, *, timeout):
        self.timeouts.append(timeout)
        self.actions.append("reload")
        return super().goto(self.url)

    def get_attribute(self, selector, name, *, timeout):
        self.timeouts.append(timeout)
        return {
            ('[data-qa-row][aria-selected="true"]', "data-qa-row"): self.selected,
            ("[data-qa-detail]", "data-qa-detail"): "1" if self.stale else self.selected,
        }[selector, name]


@pytest.fixture
def page() -> _RowsPage:
    return _RowsPage()


@pytest.fixture
def pilot(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, server: str, page: _RowsPage) -> PostBoot:
    write_factory(tmp_path, {**VALID, "qa": {
        "enabled": True, "profile": "none", "runners": [SCOPE.runner],
        "claude_cloud": {"environment": "qa-x"},
        "lane": {"boot": "python app.py", "base_url": server},
        "fixtures": {"load": "make seed"},
        "exploration": {"enabled": True, "journeys": ["details"], "minutes": 2, "actions": 1},
    }})
    monkeypatch.setattr(qa_command, "_SCRATCH", tmp_path)
    monkeypatch.setattr(qa_command, "_probes", lambda: LaneProbes(open_page=_opener(page)))
    if not HAS_PROC_STAT:
        read_bytes = Path.read_bytes

        def read_stat(path: Path) -> bytes:
            if path in (Path("/proc/self/stat"), Path(f"/proc/{os.getpid()}/stat")):
                return b"1 (worker) S " + b"0 " * 18 + b"1234"
            return read_bytes(path)

        monkeypatch.setattr(Path, "read_bytes", read_stat)
    request = {"kind": "head", "exploration": EXPLORE, "live": [LIVE]}
    return replace(SCOPE, attempt=1, deadline_epoch=time.time() + 3600, request=json.dumps(request))


def _seed(tmp_path: Path) -> None:
    root = tmp_path / SCOPE.lane_id
    root.mkdir()
    with closing(sqlite3.connect(root / "fixture.db")) as db:
        db.execute("CREATE TABLE items (id INTEGER)")


def _run(worker: Path, argv: list[str]) -> dict:
    assert cli.main(argv) == 0
    assert (worker / "result.json").read_bytes() == RESULT
    assert (worker / "s-1/output.txt").read_bytes() == PROOF
    return json.loads((worker / "exploration/measurement.json").read_bytes())


@pytest.mark.parametrize("request_text", [
    "{", "[]", "{}", json.dumps({"kind": "head", "exploration": EXPLORE, "live": [{}]}),
    json.dumps({"kind": "head", "exploration": EXPLORE, "live": [{**LIVE, "steps": None}]}),
])
def test_lane_investigate_declines_malformed_request(worker: Path, request_text: str) -> None:
    argv = _lane_command(worker, SCOPE)
    argv[argv.index("--request") + 1] = request_text
    assert _run(worker, argv) == {"offer": "malformed request", "receipt": None, "error": None, "investigation": None}


@pytest.mark.parametrize("change", [{"run_id": "other"}, {"lane": 2}, {"commit": BASE_COMMIT}])
def test_lane_investigate_refuses_unrelated_result(worker: Path, change: dict) -> None:
    stale = json.dumps({**json.loads(RESULT), **change}).encode()
    (worker / "result.json").write_bytes(stale)
    assert cli.main(_lane_command(worker, SCOPE)) == 0
    record = json.loads((worker / "exploration/measurement.json").read_bytes())
    assert record == {
        "offer": "mandatory result does not match lane", "receipt": None, "error": None, "investigation": None,
    }
    assert (worker / "result.json").read_bytes() == stale


def test_lane_investigate_skips_unwritable_receipt(worker: Path) -> None:
    (worker / "exploration").symlink_to(worker / "s-1", target_is_directory=True)
    assert cli.main(_lane_command(worker, SCOPE)) == 0
    assert not (worker / "s-1/measurement.json").exists()
    assert (worker / "result.json").read_bytes() == RESULT


@pytest.mark.parametrize("stale", [False, True], ids=["control", "stale"])
def test_lane_investigate_runs_bounded_selection_check_after_result(
    worker: Path, pilot: PostBoot, page: _RowsPage, stale: bool, server: str,
) -> None:
    _seed(worker.parent)
    page.stale = stale
    record = _run(worker, _lane_command(worker, pilot))
    assert record["offer"] == "offered"
    assert record["investigation"] == {
        "actions": 1, "stopped": "charter-done", "reset_verified": True, "artifacts_intact": True,
    }
    assert page.visited == [server, server, server]
    assert page.actions == ["1", "2", "networkidle", "reload"]
    assert page.timeouts == sorted(page.timeouts, reverse=True)
    assert all(0 < timeout <= EXPLORE["minutes"] * 60_000 for timeout in page.timeouts)
    charter = qa_exploration._charter(
        qa_exploration.config(EXPLORE), qa_command._scenario(LIVE), pilot.lane_id, qa_exploration.Budget(1),
    )
    offer = qa_exploration.Offer((charter,), EXPLORE["minutes"], EXPLORE["actions"], EXPLORE["reset"])
    checked = qa_exploration.read(worker, offer, run_id=pilot.run_id, lane=pilot.lane_no, commit=HEAD)
    assert isinstance(checked, qa_exploration.Exploration)
    assert checked.reset_confirmed and not checked.overrun
    observation, = checked.observations
    assert observation.probe == "selection-rapid-switch"
    assert bool(observation.counterevidence) == stale
    root = worker.parent / pilot.lane_id
    handle = qa_fixture_db.LaneHandle(pilot.lane_id, pilot.run_id, root, root / "fixture.db")
    assert qa_fixture_db.aggregate(handle) == qa_fixture_db.snapshot_aggregate(handle)


def test_lane_investigate_requires_intact_proof(worker: Path, pilot: PostBoot, page: _RowsPage) -> None:
    _seed(worker.parent)
    (worker / "s-1/output.txt").write_bytes(b"incomplete")
    assert cli.main(_lane_command(worker, pilot)) == 0
    record = json.loads((worker / "exploration/measurement.json").read_bytes())
    assert record["offer"] == "required artifact s-1/output.txt: mismatch"
    assert record["investigation"] is None
    assert not page.actions
    assert not (worker / qa_exploration.RECORD).exists()


@pytest.mark.parametrize("fault", ["missing-rows", "changed-origin"])
def test_lane_investigate_selection_probe_error_still_resets(
    worker: Path, pilot: PostBoot, page: _RowsPage, fault: str,
) -> None:
    _seed(worker.parent)
    if fault == "missing-rows":
        page.rows = []
    else:
        page.main = lambda url: _main_document(200, url if len(page.visited) == 1 else "http://localhost:9/")
    record = _run(worker, _lane_command(worker, pilot))
    assert record["investigation"] == {
        "actions": 1, "stopped": "probe-error", "reset_verified": True, "artifacts_intact": True,
    }
    assert not page.actions


@pytest.mark.parametrize("raises", [True, False], ids=["late-error", "late-return"])
def test_lane_investigate_stops_at_deadline(
    worker: Path, pilot: PostBoot, page: _RowsPage, monkeypatch: pytest.MonkeyPatch, raises: bool,
) -> None:
    _seed(worker.parent)

    def delayed_click(*args, **kwargs):
        _RowsPage.click(page, *args, **kwargs)
        monkeypatch.setattr(qa_command, "time", SimpleNamespace(monotonic=lambda: time.monotonic() + 121))
        if raises:
            raise RuntimeError("browser timeout")

    monkeypatch.setattr(page, "click", delayed_click)
    record = _run(worker, _lane_command(worker, pilot))
    assert page.actions == ["1"]
    assert record["investigation"] == {
        "actions": 1, "stopped": "time-budget", "reset_verified": True, "artifacts_intact": True,
    }


@pytest.mark.parametrize(("seed", "attempt", "remaining", "expected"), [
    (True, 1, 3600, "offered"),
    (False, 1, 3600, "fixture reset is not measured"),
    (True, 2, 3600, "replacement lane does not repeat exploration"),
    (True, 1, 60, "too little lane time for the budget and Hand-over"),
])
def test_lane_investigate_records_scoped_receipt_after_result(
    worker: Path, pilot: PostBoot, seed: bool, attempt: int, remaining: int, expected: str,
) -> None:
    if seed:
        _seed(worker.parent)
    scope = replace(pilot, attempt=attempt, deadline_epoch=time.time() + remaining)
    record = _run(worker, _lane_command(worker, scope))
    assert record["error"] is None
    assert record["offer"] == expected
    assert (record["investigation"] is not None) == (expected == "offered")
    receipt = record["receipt"]
    started = _parse_proc_stat_started(Path("/proc/self/stat").read_bytes())
    assert receipt["binding"] == {
        "revision": HEAD, "run_id": SCOPE.run_id, "lane": "lane-1", "attempt": attempt,
        "runner": "claude-cloud", "origin": "dispatched",
        "owner": {"pid": os.getpid(), "started": started, "root": str(worker.parent / "lane-1")},
    }
    assert set(receipt["capabilities"]) == set(PROBE_ORDER)
    statuses = {item["status"] for item in receipt["capabilities"].values()}
    assert statuses == ({"measured"} if seed else {"measured", "inapplicable"})


@pytest.mark.parametrize("expected", ["offered", "fixture reset is not measured", "malformed request"])
def test_lane_investigate_keeps_handover_with_and_without_offer(worker: Path, pilot: PostBoot, expected: str) -> None:
    if expected == "offered":
        _seed(worker.parent)
    if expected == "malformed request":
        pilot = SCOPE
    record = _run(worker, _lane_command(worker, pilot))
    assert record["offer"] == expected
    handover = sections(render_qa_brief(replace(PILOT, post_boot=pilot), pilot.runner))["Hand-over"]
    _, tar, _ = _commands(handover)
    bundle = worker.parent / "bundle.tar.gz"
    tar[2], tar[4] = str(bundle), str(worker)
    subprocess.run(tar, check=True)
    with tarfile.open(bundle) as archive:
        assert archive.extractfile("./result.json").read() == RESULT
        assert archive.extractfile("./s-1/output.txt").read() == PROOF
        assert json.load(archive.extractfile("./exploration/measurement.json")) == record
        for path in (qa_exploration.RECORD, "exploration/selection-rapid-switch.json"):
            assert (f"./{path}" in archive.getnames()) == (expected == "offered")


def test_lane_investigate_survives_internal_error(worker: Path, pilot: PostBoot, monkeypatch: pytest.MonkeyPatch) -> None:
    def broken() -> LaneProbes:
        raise RuntimeError("private context")

    monkeypatch.setattr(qa_command, "_probes", broken)
    record = _run(worker, _lane_command(worker, pilot))
    assert record == {
        "error": "RuntimeError", "offer": "error: RuntimeError", "receipt": None, "investigation": None,
    }


def test_post_boot_section_orders_between_result_and_handover_and_guarantees_handover() -> None:
    brief = render_qa_brief(PILOT, "claude-cloud")
    names = list(sections(brief))
    assert names[names.index("Result file") + 1:names.index("Result file") + 3] == [SECTION, "Hand-over"]
    assert brief.count(POST_BOOT_HEADING) == 1
    assert brief.count("\n## Hand-over\n") == 1
    prose = sections(brief)[SECTION].split("\n\n", 1)[0]
    for point in (
        "only after `/tmp/swarm-42/worker-1/result.json` is written",
        "from the base clone you started in, not the second worktree",
        "Never edit `result.json`, any listed artifact or the verdict checkpoint",
        "never changes a scenario verdict",
        "when `bin/orch` is missing, the command times out or it declines an offer, go straight on to Hand-over",
    ):
        assert point in prose


@pytest.mark.parametrize("runner", ["claude-cloud", "cursor-cloud"])
def test_post_boot_command_quotes_scope_and_canonical_request_for_each_runner(runner: str) -> None:
    facts = replace(PILOT, post_boot=replace(SCOPE, runner=runner))
    argv = _command(sections(render_qa_brief(facts, runner))[SECTION])
    assert argv[:5] == ["timeout", "12m", "bin/orch", "qa", "lane-investigate"]
    flags = dict(zip(argv[5::2], argv[6::2], strict=True))
    assert flags == {
        "--run": "qa-run-7",
        "--lane": "lane-1",
        "--lane-no": "1",
        "--attempt": "2",
        "--runner": runner,
        "--commit": HEAD,
        "--folder": "/tmp/swarm-42/worker-1",
        "--deadline-epoch": "1765800000.5",
        "--request": json.dumps(REQUEST, sort_keys=True, separators=(",", ":"), ensure_ascii=False),
    }
    assert json.loads(flags["--request"]) == REQUEST


@pytest.mark.parametrize(("deadline", "shown"), [(1765800000, "1765800000"), (1765800000.0, "1765800000"),
                                                 (1e12 + 0.25, "1000000000000.25")])
def test_post_boot_deadline_prints_without_exponent(deadline: float, shown: str) -> None:
    facts = replace(PILOT, post_boot=replace(SCOPE, deadline_epoch=deadline))
    argv = _command(sections(render_qa_brief(facts, "claude-cloud"))[SECTION])
    assert argv[argv.index("--deadline-epoch") + 1] == shown


def test_base_lane_records_the_base_commit() -> None:
    facts = replace(QA_CASES["regression"], post_boot=replace(SCOPE, revision=BASE_COMMIT, lane_no=2))
    argv = _command(sections(render_qa_brief(facts, "claude-cloud"))[SECTION])
    assert argv[argv.index("--commit") + 1] == BASE_COMMIT
    assert argv[argv.index("--folder") + 1] == "/tmp/swarm-42/worker-2"


BAD = {
    "not a scope": {"post_boot": {"revision": HEAD}},
    "short revision": {"revision": HEAD[:39]},
    "uppercase revision": {"revision": HEAD.upper()},
    "base revision on a head lane": {"revision": BASE_COMMIT},
    "bad run_id": {"run_id": "qa run"},
    "dot run_id": {"run_id": ".."},
    "other run_id": {"run_id": "qa-run-8"},
    "bad lane_id": {"lane_id": "lane/1"},
    "dot lane_id": {"lane_id": "."},
    "other lane_no": {"lane_no": 2},
    "bool lane_no": {"lane_no": True},
    "zero attempt": {"attempt": 0},
    "bool attempt": {"attempt": True},
    "unknown runner": {"runner": "codex-cloud"},
    "other runner": {"runner": "cursor-cloud"},
    "bool deadline": {"deadline_epoch": True},
    "zero deadline": {"deadline_epoch": 0},
    "negative deadline": {"deadline_epoch": -1.5},
    "nan deadline": {"deadline_epoch": float("nan")},
    "inf deadline": {"deadline_epoch": float("inf")},
    "string deadline": {"deadline_epoch": "1765800000"},
    "bool timeout": {"timeout_minutes": True},
    "zero timeout": {"timeout_minutes": 0},
    "long timeout": {"timeout_minutes": 121},
    "bytes request": {"request": b"{}"},
    "invalid request": {"request": "{"},
    "list request": {"request": "[]"},
    "nan request": {"request": '{"a": NaN}'},
    "nul request": {"request": '{"a": "\x00"}'},
    "surrogate request": {"request": '{"a": "\\ud800"}'},
}


@pytest.mark.parametrize("case", sorted(BAD))
def test_post_boot_validation_refuses_bad_scope(case: str) -> None:
    change = BAD[case]
    scope = change["post_boot"] if "post_boot" in change else replace(SCOPE, **change)
    with pytest.raises(BriefError):
        render_qa_brief(replace(QA_FACTS, post_boot=scope), "claude-cloud")


@pytest.mark.parametrize("case", sorted(QA_CASES))
def test_no_pilot_brief_matches_snapshots_and_preserves_callback_path(case: str) -> None:
    facts = QA_CASES[case]
    assert facts.post_boot is None
    brief = render_qa_brief(facts, "claude-cloud")
    assert brief.encode("utf-8") == (QA_SNAPSHOTS / f"{case}.txt").read_bytes()
    assert brief == render_qa_brief(facts, "cursor-cloud")
    assert POST_BOOT_HEADING not in brief


@pytest.mark.parametrize("facts", [replace(QA_FACTS, environment_manifest=MANIFEST),
                                   replace(PILOT, environment_manifest=MANIFEST)], ids=["callback", "pilot"])
def test_exploration_still_lands_before_the_one_handover(facts: object) -> None:
    exploration = "## Measured exploration\nExplore."
    brief = qa_exploration.with_exploration(render_qa_brief(facts, "claude-cloud"), exploration)
    names = list(sections(brief))
    assert names.count("Hand-over") == 1
    assert names[names.index("Hand-over") - 1] == "Measured exploration"
    assert ("Environment manifest" in names) and ((SECTION in names) == (facts.post_boot is not None))
