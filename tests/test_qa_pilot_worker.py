from __future__ import annotations

import hashlib
import io
import json
import os
import re
import shlex
import sqlite3
import tarfile
import time
from collections.abc import Callable
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from lib import cli, qa_exploration, qa_fixture_db, qa_lane_measure
from lib.brief import BriefError, render_qa_brief
from lib.brief.qa import POST_BOOT_HEADING, RECEIPTS, PostBoot
from lib.commands import qa as qa_command
from lib.dispatch.schema import StateSchema
from lib.factory_md import load_factory_md
from lib.handoff import parse_comment
from lib.orch_yml import load_orch_yml
from lib.qa_cloud import Detail, LaneRow, decide, s_id
from lib.journeys import Journey
from lib.qa_lane_measure import LaneBinding, LaneProbes, LaneTarget, ScratchOwner, _parse_proc_stat_started
from lib.qa_runners import Runner, UsageLimit
from lib.qa_runners.claude_cloud import BotSshTarget, ClaudeCloudConfig, ClaudeCloudRunner
from lib.qa_runners.cursor_cloud import DEFAULT_KEY_ENV, CursorCloudConfig, CursorCloudRunner
from lib.qa_storage import BUNDLE_NAME, RESULT_NAME, VERDICT_NAME, lane_prefix
from lib.queue import JobRequest, SQLiteJobQueue
from tests.cursor_api_fake import CursorApiFake
from tests.qa_fakes import FakeRunner
from tests.qa_support import HEAD_A, FakeStorage, Harness, ready
from tests.qa_support import REPO as QA_REPO
from tests.regenerate_brief_snapshots import BASE_COMMIT, HEAD, QA_CASES, QA_FACTS, QA_SNAPSHOTS, UPLOADS
from tests.test_factory_md import VALID, write_factory
from tests.test_qa_brief import MANIFEST, _telemetry_receiver, run_brief_block, sections
from tests.test_qa_claude_cloud import _CannedOpTransport, _requests
from tests.test_qa_exploration_dispatch import _brief_and_issue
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
    worker: Path, pilot: PostBoot, page: _RowsPage, seed: bool, attempt: int, remaining: int, expected: str,
) -> None:
    if seed:
        _seed(worker.parent)
    scope = replace(pilot, attempt=attempt, deadline_epoch=time.time() + remaining)
    record = _run(worker, _lane_command(worker, scope))
    assert record["error"] is None
    assert record["offer"] == expected
    assert (record["investigation"] is not None) == (expected == "offered")
    receipt = record["receipt"]
    if remaining < (EXPLORE["minutes"] + qa_exploration.HANDOVER_MARGIN_MINUTES) * 60:
        assert receipt is None
        assert page.visited == []
        return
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
    brief = render_qa_brief(replace(PILOT, post_boot=pilot), pilot.runner)
    with _telemetry_receiver() as (url, hits):
        done = run_brief_block(
            brief, "Hand-over", worker.parent, {f"/tmp/swarm-{PILOT.pr}": worker.parent, UPLOADS: url},
            errexit=False, shell="sh", timeout=30,
        )
    assert done.stdout.splitlines()[-1] == "Hand-over complete", done.stdout
    [bundle] = [hit.body for hit in hits if hit.key == PILOT.links.bundle.key]
    with tarfile.open(fileobj=io.BytesIO(bundle)) as archive:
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


_REPO = "owner/repo"
_DISPATCH_EXPLORE = {
    "minutes": 2,
    "actions": 1,
    "action": "read",
    "consequences": [],
    "fixtures": [],
    "scenarios": ["qa-1"],
    "reset": "make seed",
}


def _pack_folder(folder: Path) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as archive:
        for path in sorted(folder.rglob("*")):
            if path.is_file():
                rel = path.relative_to(folder).as_posix()
                archive.add(path, arcname=f"./{rel}")
    return buf.getvalue()


class _RuntimeHarness:
    def __init__(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        server: str,
        page: _RowsPage,
        *,
        runners: tuple[str, ...] = ("claude-cloud",),
        fixtures_load: str | None = "make seed",
        exploration_enabled: bool = True,
        timeout_minutes: int | None = None,
        repo: str = _REPO,
        head: str = HEAD,
        make_runner: Callable[[str], Runner] = FakeRunner,
    ) -> None:
        self.root = tmp_path
        self.repo = repo
        self.scratch = tmp_path / "scratch"
        self.scratch.mkdir()
        qa_cfg: dict[str, object] = {
            "enabled": True,
            "profile": "none",
            "runners": list(runners),
            "lane": {"boot": "python app.py", "base_url": server},
        }
        if timeout_minutes is not None:
            qa_cfg["timeout_minutes"] = timeout_minutes
        for name in runners:
            qa_cfg[name.replace("-", "_")] = {"environment": "qa-x"}
        if fixtures_load is not None:
            qa_cfg["fixtures"] = {"load": fixtures_load}
            if exploration_enabled:
                qa_cfg["exploration"] = {"enabled": True, "journeys": ["details"], "minutes": 2, "actions": 1}
        write_factory(tmp_path, {**VALID, "qa": qa_cfg})
        factory_cfg, findings = load_factory_md(tmp_path / "factory.md")
        assert factory_cfg is not None and findings == []
        self.factory = factory_cfg

        evidence_root = (tmp_path / "evidence").resolve()
        orch_path = tmp_path / "orch.yml"
        orch_path.write_text(
            "poll_seconds: 30\n"
            "trusted_logins:\n  maxharris1: [grok-bot]\n"
            "projects:\n"
            f"  - repo: {repo}\n"
            "    factory_ref: main\n"
            "    qa_storage:\n"
            "      bucket: qa-test\n      region: us-east-1\n"
            "      access_key_env: QA_S3_KEY\n      secret_key_env: QA_S3_SECRET\n"
            f"      evidence_root: {evidence_root}\n"
            "      evidence_url: https://dash.test\n",
            encoding="utf-8",
        )
        orch_cfg, orch_findings = load_orch_yml(orch_path)
        assert orch_findings == []

        self.posted: list[tuple[str, str]] = []
        self.storage = FakeStorage()
        self.runners: dict[str, Runner] = {}

        class _Actions:
            def pull_head(_self, repo: str, pr: str) -> str:
                return head

            def post_issue_comment_once(_self, repo: str, pr: int, body: str, marker: str) -> str:
                self.posted.append((marker, body))
                return str(len(self.posted))

        class _PollSource:
            def __init__(_self, config: object) -> None:
                pass

            def review_actions_by_repo(_self) -> dict[str, _Actions]:
                return {repo.lower(): _Actions()}

            def _factory_at(_self, repo: str, ref: str):
                return self.factory

        def _make_runner(name: str, machines: object, accounts: object) -> Runner:
            runner = make_runner(name)
            self.runners[name] = runner
            return runner

        monkeypatch.setattr(qa_command, "_machines_config", lambda path, *, required: None)
        monkeypatch.setattr(qa_command, "LivePollSource", _PollSource)
        monkeypatch.setattr(qa_command.qa_runners, "create_for_host", _make_runner)
        monkeypatch.setattr(qa_command.S3Storage, "from_entry", staticmethod(lambda entry: self.storage))
        monkeypatch.setattr(qa_command, "_qa_base_commit", lambda repo, base, head: BASE_COMMIT)
        monkeypatch.setattr(qa_command, "_SCRATCH", self.scratch)
        monkeypatch.setattr(qa_command, "_probes", lambda: LaneProbes(open_page=_opener(page)))
        if not HAS_PROC_STAT:
            read_bytes = Path.read_bytes

            def read_stat(path: Path) -> bytes:
                if path in (Path("/proc/self/stat"), Path(f"/proc/{os.getpid()}/stat")):
                    return b"1 (worker) S " + b"0 " * 18 + b"1234"
                return read_bytes(path)

            monkeypatch.setattr(Path, "read_bytes", read_stat)
        monkeypatch.chdir(tmp_path)

        db_path = tmp_path / "orch.db"
        queue = SQLiteJobQueue(db_path, clock=time.time)
        StateSchema(state_path=db_path, connect=queue.connect).initialize()
        self.worker = cli._qa_runtime(db_path, orch_cfg)
        assert self.worker.environment_manifest is None

    def enqueue(
        self,
        *,
        runner: str = "claude-cloud",
        exploration: dict | None = _DISPATCH_EXPLORE,
        run_id: str = "qa-run-7",
    ) -> dict:
        detail: dict[str, object] = {
            "action": "qa",
            "head": HEAD,
            "scope": "full",
            "runner": runner,
            "arm": "primary",
            "scenarios": ["qa-1"],
            "live": [LIVE],
            "regression": [],
            "new": [],
            "run_id": run_id,
            "pr_number": "42",
        }
        if exploration is not None:
            detail["exploration"] = exploration
        self.worker.queue.enqueue(
            JobRequest(
                repo=self.repo,
                ticket_id="5842",
                action="qa",
                recipient="qa",
                source_comment_id=f"c-{run_id}",
                timeout_seconds=self.factory.qa.timeout_minutes * 60,
                head=HEAD,
                detail=json.dumps(detail),
            ),
            dedupe_key=f"qa:5842:{run_id}",
        )
        return detail

    def rows(self) -> list[LaneRow]:
        with self.worker.queue.connect() as conn:
            found = conn.execute("SELECT * FROM qa_lanes ORDER BY lane_no").fetchall()
        return [LaneRow.of(item) for item in found]

    def seed_lane(self, lane_id: str) -> Path:
        root = self.scratch / lane_id
        root.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(root / "fixture.db")) as db:
            db.execute("CREATE TABLE items (id INTEGER)")
        return root

    def write_result(self, row: LaneRow, folder: Path, *, outcome: str = "verified") -> tuple[bytes, dict[str, bytes]]:
        artifacts_meta = []
        files: dict[str, bytes] = {}
        for scenario_id in row.scenarios:
            sid = s_id(scenario_id)
            (folder / sid).mkdir(parents=True, exist_ok=True)
            for name in RECEIPTS:
                rel = f"{sid}/{name}"
                content = f"{rel}:{row.kind}\n".encode()
                (folder / rel).write_bytes(content)
                files[rel] = content
                artifacts_meta.append({
                    "path": rel,
                    "size": len(content),
                    "sha256": hashlib.sha256(content).hexdigest(),
                })
        scenario_entry: dict[str, object] = {
            "id": s_id(row.scenarios[0]),
            "criterion": "ac-1",
            "result": outcome,
            "artifacts": artifacts_meta,
        }
        if outcome == "failed":
            scenario_entry["cause"] = "product"
        result = {
            "run_id": row.run_id,
            "lane": row.lane_no,
            "kind": row.kind,
            "commit": row.commit,
            "base_commit": row.base_commit,
            "method": "fallback-playwright",
            "status": "ISSUES" if outcome == "failed" else "PASS",
            "scenarios": [scenario_entry],
            "artifacts": artifacts_meta,
        }
        raw_result = json.dumps(result).encode()
        (folder / RESULT_NAME).write_bytes(raw_result)
        return raw_result, files

    def upload(self, row: LaneRow, folder: Path, *, raw_bundle: bytes | None = None) -> None:
        prefix = lane_prefix(self.repo, row.run_id, row.lane_no)
        self.storage.objects[prefix + RESULT_NAME] = (folder / RESULT_NAME).read_bytes()
        self.storage.objects[prefix + BUNDLE_NAME] = _pack_folder(folder) if raw_bundle is None else raw_bundle


@pytest.mark.parametrize("seeded", [True, False], ids=["offered", "declined"])
def test_normal_worker_renders_post_boot_and_takes_in_scoped_receipt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, server: str, page: _RowsPage, seeded: bool,
) -> None:
    fx = _RuntimeHarness(tmp_path, monkeypatch, server, page)
    detail = fx.enqueue()
    fx.worker.tick()

    [row] = fx.rows()
    [lane] = fx.runners["claude-cloud"].launched
    brief_sections = sections(lane.brief)
    names = list(brief_sections)
    assert names.count("Hand-over") == 1
    assert names[names.index("Result file") + 1:names.index("Result file") + 3] == [SECTION, "Hand-over"]
    assert "Environment manifest" not in brief_sections
    assert "Exploration (optional)" not in brief_sections

    full_cmd = _command(brief_sections[SECTION])
    assert full_cmd[:5] == ["timeout", "2m", "bin/orch", "qa", "lane-investigate"]
    flags = dict(zip(full_cmd[5::2], full_cmd[6::2], strict=True))
    assert (flags["--commit"], flags["--run"], flags["--lane"], flags["--attempt"], flags["--runner"]) == (
        HEAD, row.run_id, row.lane_id, "1", "claude-cloud",
    )

    if seeded:
        fx.seed_lane(row.lane_id)
    folder = tmp_path / "worker-1"
    raw_result, raw_files = fx.write_result(row, folder)

    argv = full_cmd[3:]
    argv[argv.index("--folder") + 1] = str(folder)
    assert cli.main(argv) == 0

    assert (folder / RESULT_NAME).read_bytes() == raw_result
    for rel, content in raw_files.items():
        assert (folder / rel).read_bytes() == content

    measurement = json.loads((folder / "exploration/measurement.json").read_bytes())
    binding = measurement["receipt"]["binding"]
    assert (
        binding["revision"], binding["run_id"], binding["lane"], binding["attempt"], binding["runner"], binding["origin"],
    ) == (HEAD, row.run_id, row.lane_id, 1, "claude-cloud", "dispatched")
    assert binding["owner"]["root"] == str(fx.scratch / row.lane_id)

    fx.upload(row, folder)
    fx.worker.tick()

    assert len(fx.posted) == 1
    _, body = fx.posted[0]
    header = parse_comment(body)
    assert header is not None
    fields = header.as_dict()
    assert fields == {
        "kind": "qa",
        "from": "grok-bot",
        "role": "qa",
        "head": HEAD,
        "result": "PASS",
        "scope": "full",
        "lanes": "1",
        "env": "none",
        "runner": "claude-cloud",
        "arm": "primary",
        "attempt": "1",
    }
    assert decide(fx.rows(), Detail.of(detail)).result == "PASS"

    prefix = lane_prefix(_REPO, row.run_id, row.lane_no)
    assert {prefix + RESULT_NAME, prefix + BUNDLE_NAME} <= set(fx.storage.fetched)

    if seeded:
        assert "Exploratory observations, lane 1 (advisory, not PASS/FAIL evidence):" in body
        assert "`selection-rapid-switch`" in body
        assert "reset confirmed" in body
    else:
        assert "Exploratory observations, lane 1 (advisory, not PASS/FAIL evidence): declined: fixture reset is not measured" in body
        assert "`selection-rapid-switch`" not in body


@pytest.mark.parametrize(("tamper", "expected"), [
    ("runner", "stale measurement (runner)"),
    ("attempt", "stale measurement (attempt)"),
    ("revision", "stale measurement (revision)"),
    ("origin", "stale measurement (origin)"),
    ("missing", "no post-boot receipt"),
])
def test_post_boot_scope_follows_the_launching_runner_and_refuses_stale_receipts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, server: str, page: _RowsPage, tamper: str, expected: str,
) -> None:
    fx = _RuntimeHarness(tmp_path, monkeypatch, server, page, runners=("claude-cloud", "cursor-cloud"))
    fx.runners["claude-cloud"].launch_errors.append(UsageLimit("quota"))
    fx.enqueue()
    fx.worker.tick()

    assert fx.runners["claude-cloud"].launched == []
    [lane] = fx.runners["cursor-cloud"].launched
    [row] = fx.rows()
    assert row.runner == "cursor-cloud"

    full_cmd = _command(sections(lane.brief)[SECTION])
    flags = dict(zip(full_cmd[5::2], full_cmd[6::2], strict=True))
    assert flags["--runner"] == "cursor-cloud"

    fx.seed_lane(row.lane_id)
    folder = tmp_path / "worker-1"
    fx.write_result(row, folder)
    argv = full_cmd[3:]
    argv[argv.index("--folder") + 1] = str(folder)
    assert cli.main(argv) == 0

    measurement_path = folder / "exploration/measurement.json"
    if tamper == "missing":
        measurement_path.unlink()
    else:
        record = json.loads(measurement_path.read_bytes())
        assert record["offer"] == "offered"
        stale_value = {
            "runner": "claude-cloud",
            "attempt": 2,
            "revision": BASE_COMMIT,
            "origin": "rehearsal",
        }[tamper]
        record["receipt"]["binding"][tamper] = stale_value
        measurement_path.write_text(json.dumps(record), encoding="utf-8")

    fx.upload(row, folder)
    fx.worker.tick()

    assert len(fx.posted) == 1
    _, body = fx.posted[0]
    assert parse_comment(body).as_dict()["result"] == "PASS"
    assert f"Exploratory observations, lane 1 (advisory, not PASS/FAIL evidence): {expected}" in body
    assert "`selection-rapid-switch`" not in body


_LIMITED = {
    "launch": {
        "ok": False, "kind": "cli_error", "returncode": 1,
        "stderr": "Error: Out of extra usage. Your usage limit has been reached.",
    },
}
_SELECTION_CRITERION = "qa(details): User selects one run row and opens its detail panel."


def _cloud_runner(tmp_path: Path, helper: _CannedOpTransport, api: CursorApiFake) -> Callable[[str], Runner]:
    def make(name: str) -> Runner:
        if name == "claude-cloud":
            return ClaudeCloudRunner(
                ClaudeCloudConfig(
                    config_dir=tmp_path / "claude-qa",
                    work_root=tmp_path / "claude-work",
                    repo_cache_root=tmp_path / "claude-repos",
                    environments={"qa-x": "ccpool_qa_x_01"},
                ),
                home=tmp_path / "home",
                environ={},
                remote=lambda: BotSshTarget("pc", "pc-wsl-claude-bot", "claude-bot", str(tmp_path / "bot-work")),
                transport=helper,
            )
        if name == "cursor-cloud":
            return CursorCloudRunner(
                CursorCloudConfig(api_base=api.base_url, work_root=tmp_path / "cursor-work"),
                environ={DEFAULT_KEY_ENV: "test-cursor-key"},
            )
        return FakeRunner(name)

    return make


def _run_delivered_command(brief: str, folder: Path, *, lane: str | None = None) -> None:
    argv = _command(sections(brief)[SECTION])[3:]
    argv[argv.index("--folder") + 1] = str(folder)
    if lane is not None:
        argv[argv.index("--lane") + 1] = lane
    assert cli.main(argv) == 0


def _host_measurement(fx: _RuntimeHarness, row: LaneRow, folder: Path) -> None:
    started = _parse_proc_stat_started(Path("/proc/self/stat").read_bytes())
    owner = ScratchOwner(os.getpid(), started, str(fx.scratch / row.lane_id))
    binding = LaneBinding(row.commit, row.run_id, row.lane_id, row.attempt, row.runner, owner, "rehearsal")
    target = LaneTarget(base_url=fx.factory.qa.lane.base_url, env=os.environ)
    measured = qa_lane_measure.measure(binding, target, fx.factory.qa, probes=qa_command._probes())
    (folder / "exploration").mkdir(parents=True)
    (folder / "exploration/measurement.json").write_text(json.dumps(
        {"offer": "offered", "receipt": measured.receipt(), "error": None, "investigation": None},
    ), encoding="utf-8")


@pytest.mark.parametrize(("source", "expected"), [
    ("failed-launch", "stale measurement (runner)"),
    ("other-lane", "stale measurement (lane, owner)"),
    ("host", "stale measurement (origin)"),
    ("control", None),
])
def test_recorded_cloud_transports_with_capacity_fallback_keep_measurements_lane_scoped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, server: str, page: _RowsPage, source: str, expected: str | None,
) -> None:
    helper = _CannedOpTransport(_LIMITED)
    with CursorApiFake() as api:
        fx = _RuntimeHarness(
            tmp_path, monkeypatch, server, page, runners=("claude-cloud", "cursor-cloud"),
            repo=QA_REPO, head=HEAD_A, make_runner=_cloud_runner(tmp_path, helper, api),
        )
        brief, issue_body = _brief_and_issue((Journey("details"),), (("ac-1", _SELECTION_CRITERION),))
        dispatch = Harness(tmp_path, replace(fx.factory.qa, gate="block"), brief=brief, issue_body=issue_body)
        fx.factory = dispatch.thread.base.factory
        dispatch.post("r1", ready(HEAD_A), head=HEAD_A)
        dispatch.poll()
        [queued] = dispatch.qa_jobs()
        assert queued["runner"] == "claude-cloud" and queued["exploration"]["scenarios"] == ["qa-1"]

        fx.worker.tick()

        [launch] = _requests(helper, "launch")
        [row] = fx.rows()
        assert (row.runner, row.lane_id, row.attempt) == ("cursor-cloud", launch["lane_id"], 1)
        [posted] = [item.json_body for item in api.requests if (item.method, item.path) == ("POST", "/v1/agents")]
        cursor_brief = posted["prompt"]["text"]
        assert "--runner claude-cloud" in launch["brief"]
        assert "--runner cursor-cloud" in cursor_brief and "claude-cloud" not in cursor_brief

        folder = tmp_path / "worker-1"
        fx.write_result(row, folder)
        if source == "other-lane":
            other = f"{row.lane_id}-other"
            fx.seed_lane(other)
            _run_delivered_command(cursor_brief, folder, lane=other)
        else:
            fx.seed_lane(row.lane_id)
            if source == "host":
                _host_measurement(fx, row, folder)
            else:
                _run_delivered_command(launch["brief"] if source == "failed-launch" else cursor_brief, folder)
        fx.upload(row, folder)
        fx.worker.tick()

    [(_, body)] = fx.posted
    fields = parse_comment(body).as_dict()
    assert (fields["result"], fields["runner"]) == ("PASS", "cursor-cloud")
    assert decide(fx.rows(), Detail.of(queued)).result == "PASS"
    if expected is None:
        assert "`selection-rapid-switch`" in body and "reset confirmed" in body
    else:
        assert f"Exploratory observations, lane 1 (advisory, not PASS/FAIL evidence): {expected}" in body
        assert "`selection-rapid-switch`" not in body


@pytest.mark.parametrize(
    "case",
    ["no-exploration", "exploration-disabled", "no-fixtures-load", "local-docker", "base-check", "replacement"],
)
def test_post_boot_only_for_opted_in_first_head_cloud_lanes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, server: str, page: _RowsPage, case: str,
) -> None:
    runner_name = "local-docker" if case == "local-docker" else "claude-cloud"
    fixtures_load = None if case == "no-fixtures-load" else "make seed"
    fx = _RuntimeHarness(
        tmp_path,
        monkeypatch,
        server,
        page,
        runners=(runner_name,),
        fixtures_load=fixtures_load,
        exploration_enabled=case != "exploration-disabled",
    )
    fx.enqueue(runner=runner_name, exploration=None if case == "no-exploration" else _DISPATCH_EXPLORE)
    fx.worker.tick()

    runner = fx.runners[runner_name]
    if case in ("no-exploration", "exploration-disabled", "no-fixtures-load", "local-docker"):
        [lane] = runner.launched
        assert POST_BOOT_HEADING not in lane.brief
        [row] = fx.rows()
        folder = tmp_path / "worker-1"
        fx.write_result(row, folder)
        fx.upload(row, folder)
        fx.worker.tick()
        assert len(fx.posted) == 1
        assert "Exploratory observations" not in fx.posted[0][1]
    elif case == "base-check":
        [head_row] = fx.rows()
        head_folder = tmp_path / "worker-1"
        fx.write_result(head_row, head_folder, outcome="failed")
        fx.upload(head_row, head_folder)
        fx.worker.tick()
        fx.worker.tick()
        assert len(runner.launched) == 2
        base_lane = runner.launched[1]
        base_row = fx.rows()[1]
        assert base_row.kind == "base-check"
        assert POST_BOOT_HEADING not in base_lane.brief
        base_folder = tmp_path / "worker-2"
        fx.write_result(base_row, base_folder, outcome="verified")
        fx.upload(base_row, base_folder)
        fx.worker.tick()
        assert len(fx.posted) == 1
        assert "Exploratory observations, lane 2" not in fx.posted[0][1]
    else:
        [first_row] = fx.rows()
        first_folder = tmp_path / "worker-1"
        fx.write_result(first_row, first_folder)
        fx.upload(first_row, first_folder, raw_bundle=b"not-a-tarball")
        fx.worker.tick()
        fx.worker.tick()
        assert len(runner.launched) == 2
        second_lane = runner.launched[1]
        second_row = fx.rows()[1]
        assert second_row.attempt == 2
        assert POST_BOOT_HEADING not in second_lane.brief
        second_folder = tmp_path / "worker-2"
        fx.write_result(second_row, second_folder)
        fx.upload(second_row, second_folder)
        fx.worker.tick()
        assert len(fx.posted) == 1
        assert "Exploratory observations" not in fx.posted[0][1]


_ADVISORY = "Exploratory observations, lane 1 (advisory, not PASS/FAIL evidence):"


def _finish_mandatory_result(
    fx: _RuntimeHarness, detail: dict, row: LaneRow, folder: Path, expected: str,
) -> tuple[dict, str]:
    assert not fx.posted
    fx.upload(row, folder)
    fx.worker.tick()
    if expected == "FAIL":
        assert not fx.posted
        fx.worker.tick()
        _, base = fx.rows()
        assert base.kind == "base-check"
        base_folder = fx.root / "worker-2"
        fx.write_result(base, base_folder)
        fx.upload(base, base_folder)
        fx.worker.tick()

    [(_, body)] = fx.posted
    fields = parse_comment(body).as_dict()
    assert fields["result"] == decide(fx.rows(), Detail.of(detail)).result == expected
    return fields, body


def _no_pilot_baseline(
    tmp_path: Path, server: str, page: _RowsPage, *, runner: str = "claude-cloud",
    fixtures_load: str | None = "make seed", outcome: str = "verified",
) -> tuple[str, dict]:
    root = tmp_path / "baseline"
    root.mkdir()
    with pytest.MonkeyPatch.context() as patch:
        fx = _RuntimeHarness(
            root, patch, server, page, runners=(runner,), fixtures_load=fixtures_load, exploration_enabled=False,
        )
        detail = fx.enqueue(runner=runner, exploration=None)
        fx.worker.tick()
        [lane] = fx.runners[runner].launched
        [row] = fx.rows()
        folder = root / "worker-1"
        fx.write_result(row, folder, outcome=outcome)
        expected = "FAIL" if outcome == "failed" else "PASS"
        fields, body = _finish_mandatory_result(fx, detail, row, folder, expected)
        assert POST_BOOT_HEADING not in lane.brief
        assert "Exploratory observations" not in body
        return lane.brief, fields


@pytest.mark.parametrize(("case", "reason"), [
    ("no-pilot", None),
    ("no-capability-local-docker", None),
    ("no-capability-no-fixtures-load", None),
    ("measurement-failed", "declined: fixture reset is not measured"),
    ("lane-command-error", "declined: error: RuntimeError"),
    ("interrupted-no-receipt", "no post-boot receipt"),
    ("interrupted-tmp-only", "no post-boot receipt"),
    ("interrupted-truncated-exploration", "malformed exploration record"),
    ("post-boot-build-error", "no post-boot receipt"),
    ("post-boot-invalid-scope", "no post-boot receipt"),
])
def test_mandatory_result_survives_absent_or_failed_optional_proof(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, server: str, page: _RowsPage, case: str, reason: str | None,
) -> None:
    runner = "local-docker" if case == "no-capability-local-docker" else "claude-cloud"
    fixtures_load = None if case == "no-capability-no-fixtures-load" else "make seed"
    baseline, header = _no_pilot_baseline(tmp_path, server, page, runner=runner, fixtures_load=fixtures_load)
    fx = _RuntimeHarness(
        tmp_path, monkeypatch, server, page, runners=(runner,), fixtures_load=fixtures_load,
        exploration_enabled=case != "no-pilot",
    )

    def broken(*args, **kwargs):
        raise RuntimeError("optional step failed")

    if case == "post-boot-build-error":
        monkeypatch.setattr(fx.worker, "_post_boot", broken)
    elif case == "post-boot-invalid-scope":
        monkeypatch.setattr(fx.worker, "_post_boot", lambda *args: replace(SCOPE, timeout_minutes=0))
    elif case == "lane-command-error":
        monkeypatch.setattr(qa_command, "_investigate_lane", broken)

    detail = fx.enqueue(runner=runner)
    fx.worker.tick()
    [lane] = fx.runners[runner].launched
    [row] = fx.rows()
    folder = tmp_path / "worker-1"
    fx.write_result(row, folder)
    if reason is None or case.startswith("post-boot-"):
        assert lane.brief == baseline
    else:
        assert POST_BOOT_HEADING in lane.brief

    if case in ("measurement-failed", "lane-command-error"):
        _run_delivered_command(lane.brief, folder)
    elif case == "interrupted-tmp-only":
        (folder / "exploration").mkdir()
        (folder / "exploration/.measurement.json.0123456789abcdef.tmp").write_bytes(b'{"offer":')
    elif case == "interrupted-truncated-exploration":
        fx.seed_lane(row.lane_id)
        _run_delivered_command(lane.brief, folder)
        assert json.loads((folder / "exploration/measurement.json").read_bytes())["offer"] == "offered"
        (folder / qa_exploration.RECORD).write_bytes(b'{"observations":')

    fields, body = _finish_mandatory_result(fx, detail, row, folder, "PASS")
    assert fields == header
    blocks = [part for part in body.split("\n\n") if "Exploratory observations" in part]
    assert blocks == ([] if reason is None else [f"{_ADVISORY} {reason}"])
    assert "`selection-rapid-switch`" not in body


@pytest.mark.parametrize("offered", [False, True], ids=["absent", "offered"])
def test_optional_proof_cannot_change_a_failed_verdict(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, server: str, page: _RowsPage, offered: bool,
) -> None:
    _, header = _no_pilot_baseline(tmp_path, server, page, outcome="failed")
    fx = _RuntimeHarness(tmp_path, monkeypatch, server, page)
    detail = fx.enqueue()
    fx.worker.tick()
    [lane] = fx.runners["claude-cloud"].launched
    [row] = fx.rows()
    folder = tmp_path / "worker-1"
    fx.write_result(row, folder, outcome="failed")
    if offered:
        fx.seed_lane(row.lane_id)
        _run_delivered_command(lane.brief, folder)

    fields, body = _finish_mandatory_result(fx, detail, row, folder, "FAIL")
    assert fields == header
    [block] = [part for part in body.split("\n\n") if "Exploratory observations" in part]
    assert block.startswith(_ADVISORY)
    assert not re.search(r"\b(PASS|verified)\b", block.removeprefix(_ADVISORY))
    if offered:
        assert "`selection-rapid-switch`" in block and "reset confirmed" in block
    else:
        assert block == f"{_ADVISORY} no post-boot receipt"


def test_optional_step_timeout_leaves_handover_reserve(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, server: str, page: _RowsPage,
) -> None:
    fx = _RuntimeHarness(tmp_path, monkeypatch, server, page, timeout_minutes=8)
    fx.enqueue()
    fx.worker.tick()
    [lane] = fx.runners["claude-cloud"].launched
    assert lane.brief.count("## Hand-over\n") == 1
    assert lane.brief.index(POST_BOOT_HEADING) < lane.brief.index("## Hand-over\n")
    command = _command(sections(lane.brief)[SECTION])
    assert command[0] == "timeout" and command[1].endswith("m")
    minutes = int(command[1][:-1])
    assert 0 < minutes <= fx.factory.qa.timeout_minutes - qa_exploration.HANDOVER_MARGIN_MINUTES


@pytest.mark.parametrize("seeded", [True, False], ids=["seeded", "unseeded"])
def test_late_proof_preserves_handover_when_below_reserve(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, server: str, page: _RowsPage, seeded: bool,
) -> None:
    now = 1_765_800_000.0
    mono = 10_000.0

    def wall() -> float:
        return now

    def monotonic() -> float:
        return mono

    fx = _RuntimeHarness(tmp_path, monkeypatch, server, page)
    fx.worker.queue.clock = wall
    monkeypatch.setattr(qa_command, "time", SimpleNamespace(time=wall, monotonic=monotonic))
    detail = fx.enqueue()
    fx.worker.tick()

    [row] = fx.rows()
    [lane] = fx.runners["claude-cloud"].launched
    full_cmd = _command(sections(lane.brief)[SECTION])

    prefix = lane_prefix(_REPO, row.run_id, row.lane_no)
    fx.storage.objects[prefix + VERDICT_NAME] = json.dumps({
        "run_id": row.run_id, "lane": row.lane_no, "commit": row.commit, "kind": row.kind,
    }).encode()
    if seeded:
        fx.seed_lane(row.lane_id)
    folder = tmp_path / "worker-1"
    fx.write_result(row, folder)

    now = row.started_at + fx.factory.qa.timeout_minutes * 60 - 8.0
    mono += fx.factory.qa.timeout_minutes * 60 - 8.0
    orig_goto = page.goto
    stalled = False

    def slow_goto(url, *, timeout=None):
        nonlocal now, mono, stalled
        if not stalled:
            stalled = True
            now += 9.0
            mono += 9.0
            fx.worker.tick()
        return orig_goto(url, timeout=timeout)

    monkeypatch.setattr(page, "goto", slow_goto)

    argv = full_cmd[3:]
    argv[argv.index("--folder") + 1] = str(folder)
    assert cli.main(argv) == 0
    assert fx.runners["claude-cloud"].stopped == []

    if fx.runners["claude-cloud"].status(row.agent_id) == "running":
        fx.upload(row, folder)
        fx.worker.tick()

    assert len(fx.posted) == 1
    _, body = fx.posted[0]
    assert parse_comment(body).as_dict()["result"] == "PASS"
    assert decide(fx.rows(), Detail.of(detail)).result == "PASS"
    assert fx.rows()[0].state == "reported"
    assert page.visited == []
    assert full_cmd[:5] == ["timeout", "2m", "bin/orch", "qa", "lane-investigate"]
    assert (
        "Exploratory observations, lane 1 (advisory, not PASS/FAIL evidence): "
        "declined: too little lane time for the budget and Hand-over"
    ) in body


@pytest.mark.parametrize("stage", ["measurement-overrun", "reset-overrun"])
def test_optional_command_bounds_measurement_and_reset_to_handover_reserve(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, server: str, page: _RowsPage, stage: str,
) -> None:
    now = 1_765_800_000.0
    mono = 10_000.0

    def wall() -> float:
        return now

    def monotonic() -> float:
        return mono

    fx = _RuntimeHarness(tmp_path, monkeypatch, server, page)
    fx.worker.queue.clock = wall
    monkeypatch.setattr(qa_command, "time", SimpleNamespace(time=wall, monotonic=monotonic))
    detail = fx.enqueue()
    fx.worker.tick()

    [row] = fx.rows()
    [lane] = fx.runners["claude-cloud"].launched
    full_cmd = _command(sections(lane.brief)[SECTION])
    fx.seed_lane(row.lane_id)
    folder = tmp_path / "worker-1"
    fx.write_result(row, folder)

    remaining = (2 + qa_exploration.HANDOVER_MARGIN_MINUTES) * 60 + 5.0
    elapsed_before = fx.factory.qa.timeout_minutes * 60 - remaining
    now = row.started_at + elapsed_before
    mono += elapsed_before

    restore_after_overrun = False
    orig_restore = qa_fixture_db.restore

    if stage == "measurement-overrun":
        orig_goto = page.goto

        def slow_measure_goto(url, *, timeout=None):
            nonlocal now, mono
            now += 121.0
            mono += 121.0
            return orig_goto(url, timeout=timeout)

        monkeypatch.setattr(page, "goto", slow_measure_goto)
    else:
        orig_click = page.click
        in_probe = False

        def overrun_click(*args, **kwargs):
            nonlocal now, mono, in_probe
            orig_click(*args, **kwargs)
            in_probe = True
            now += 126.0
            mono += 126.0

        def track_restore(handle, *, env=None):
            nonlocal restore_after_overrun
            if in_probe:
                restore_after_overrun = True
            return orig_restore(handle, env=env)

        monkeypatch.setattr(page, "click", overrun_click)
        monkeypatch.setattr(qa_fixture_db, "restore", track_restore)

    argv = full_cmd[3:]
    argv[argv.index("--folder") + 1] = str(folder)
    assert cli.main(argv) == 0

    record = json.loads((folder / "exploration/measurement.json").read_bytes())
    if stage == "measurement-overrun":
        assert record["offer"] == "too little lane time for the budget and Hand-over"
        assert record["receipt"] is None
        assert page.actions == []
    else:
        assert record["offer"] == "offered"
        assert record["investigation"]["stopped"] == "time-budget"
        assert record["investigation"]["reset_verified"] is False
        assert not restore_after_overrun

    assert fx.runners["claude-cloud"].stopped == []
    fx.upload(row, folder)
    fx.worker.tick()
    assert len(fx.posted) == 1
    assert parse_comment(fx.posted[0][1]).as_dict()["result"] == "PASS"
    assert decide(fx.rows(), Detail.of(detail)).result == "PASS"
    assert fx.rows()[0].state == "reported"


def test_deadline_guard_interrupts_blocking_call_in_real_time() -> None:
    started = time.monotonic()
    with pytest.raises(TimeoutError):
        with qa_command._deadline_guard(started + 0.08, time.monotonic):
            time.sleep(2.0)
    assert time.monotonic() - started < 1.0


@pytest.mark.parametrize(("timeout_minutes", "exploration"), [
    (6, {"minutes": 2, "actions": 1, "action": "read", "scenarios": ["qa-1"], "reset": "make seed"}),
    (30, {"minutes": 16, "actions": 1, "action": "read", "scenarios": ["qa-1"], "reset": "make seed"}),
    (60, {"minutes": 2, "actions": 1, "action": "write", "scenarios": ["qa-1"], "reset": "make seed"}),
], ids=["budget-exceeds-reserve", "budget-exceeds-half", "write-action"])
def test_post_boot_skips_infeasible_budget_or_write_action(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, server: str, page: _RowsPage,
    timeout_minutes: int, exploration: dict,
) -> None:
    fx = _RuntimeHarness(tmp_path, monkeypatch, server, page, timeout_minutes=timeout_minutes)
    fx.enqueue(exploration=exploration)
    fx.worker.tick()

    [lane] = fx.runners["claude-cloud"].launched
    assert POST_BOOT_HEADING not in lane.brief
    [row] = fx.rows()
    folder = tmp_path / "worker-1"
    fx.write_result(row, folder)
    fx.upload(row, folder)
    fx.worker.tick()
    assert len(fx.posted) == 1
    assert "Exploratory observations" not in fx.posted[0][1]
