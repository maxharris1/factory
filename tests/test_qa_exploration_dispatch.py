from __future__ import annotations

import copy
import io
import json
import tarfile
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path

import pytest
import yaml

from lib import qa_capabilities as caps, qa_cloud, qa_exploration
from lib.brief.qa import Scenario as LaneScenario
from lib.dispatch.qa import Covered, FixFromQa, Proceed, decide_gate
from lib.dispatcher import Comment
from lib.factory_md import (
    QaExploration,
    load_factory_md,
    parse_factory_md,
    trust_front_matter_changed,
)
from lib.journeys import Journey, qa_plan
from lib.orch_yml import QaStorage
from lib.qa_cloud import LaneRow, QaWorker, RunPlan, plan_slices, s_id
from lib.qa_env_manifest import (
    EnvironmentManifest,
    ScratchResources,
    build_manifest,
    probe_job_for,
)
from lib.qa_observations import Observations
from lib.qa_storage import BUNDLE_NAME, LIVE_DIR, RESULT_NAME
from tests.qa_fakes import FakeRunner
from tests.qa_support import (
    HEAD_A,
    REPO,
    FakeStorage,
    Harness,
    bundle,
    ready,
    receipts_bundle,
    scenarios,
    verdict,
)
from tests.test_qa_brief import sections

pytestmark = pytest.mark.usefixtures("every_wake_reaches_grok")

BASE_DATA = {
    "base_branch": "main",
    "tickets": "github",
    "builder": {"harness": "claude"},
    "reviewer": {"harness": "codex"},
    "review": {"rounds": {"low": 1, "high": 3}, "verify": "none"},
    "ship": "handoff",
    "skills": [],
}

BASE_QA = {
    "enabled": True,
    "gate": "block",
    "runners": ["claude-cloud"],
    "claude_cloud": {"environment": "qa-env"},
    "profile": "full-stack",
    "fixtures": {"load": "make seed"},
    "lane": {
        "boot": "make boot",
        "base_url": "http://127.0.0.1:8080",
    },
}

VALID_EXPLORATION = {
    "enabled": True,
    "journeys": ["dashboard-qa-run"],
    "minutes": 2,
    "actions": 3,
}

INJECTED_EXPLORATION_YAML = """```yaml
qa:
  exploration:
    enabled: true
    journeys: [dashboard-qa-run]
    minutes: 2
    actions: 3
    command: make seed
```
"""


def _factory_text(qa: dict) -> str:
    data = {**copy.deepcopy(BASE_DATA), "qa": copy.deepcopy(qa)}
    return "---\n" + yaml.safe_dump(data, sort_keys=False) + "---\n"


def _qa_with_exploration(
    exploration: object, *, with_fixtures: bool = True
) -> dict:
    qa = copy.deepcopy(BASE_QA)
    if not with_fixtures:
        qa.pop("fixtures", None)
    qa["exploration"] = exploration
    return qa


def test_trusted_policy_parses_to_a_bounded_read_budget(tmp_path: Path) -> None:
    baseline_text = _factory_text(BASE_QA)
    baseline, baseline_findings = parse_factory_md(baseline_text)
    assert baseline is not None and baseline.qa is not None
    assert baseline_findings == []
    assert baseline.qa.exploration is None

    enabled_path = tmp_path / "factory.md"
    enabled_path.write_text(
        _factory_text(_qa_with_exploration(VALID_EXPLORATION)), encoding="utf-8"
    )
    enabled, enabled_findings = load_factory_md(enabled_path)
    assert enabled is not None and enabled.qa is not None
    assert enabled_findings == []
    assert enabled.qa.exploration == QaExploration(("dashboard-qa-run",), 2, 3)
    assert replace(enabled.qa, exploration=None) == baseline.qa

    disabled, disabled_findings = parse_factory_md(
        _factory_text(_qa_with_exploration({"enabled": False}, with_fixtures=False))
    )
    assert disabled is not None and disabled.qa is not None
    assert disabled_findings == []
    assert disabled.qa.exploration is None
    assert disabled.qa == replace(baseline.qa, fixtures_load=None)

    disabled_full, disabled_full_findings = parse_factory_md(
        _factory_text(_qa_with_exploration({**VALID_EXPLORATION, "enabled": False}))
    )
    assert disabled_full is not None and disabled_full.qa is not None
    assert disabled_full_findings == []
    assert disabled_full.qa.exploration is None
    assert disabled_full.qa == baseline.qa

    assert trust_front_matter_changed(
        baseline_text, enabled_path.read_text(encoding="utf-8")
    )


INVALID_EXPLORATION_CASES = [
    pytest.param(
        _qa_with_exploration({**VALID_EXPLORATION, "minutes": 3}),
        "qa.exploration.minutes must be an integer from 1 to 2",
        id="minutes-over-cap",
    ),
    pytest.param(
        _qa_with_exploration({**VALID_EXPLORATION, "minutes": 0}),
        "qa.exploration.minutes must be an integer from 1 to 2",
        id="minutes-zero",
    ),
    pytest.param(
        _qa_with_exploration({**VALID_EXPLORATION, "minutes": True}),
        "qa.exploration.minutes must be an integer from 1 to 2",
        id="minutes-bool",
    ),
    pytest.param(
        _qa_with_exploration(
            {k: v for k, v in VALID_EXPLORATION.items() if k != "minutes"}
        ),
        "qa.exploration.minutes must be an integer from 1 to 2",
        id="minutes-missing",
    ),
    pytest.param(
        _qa_with_exploration({**VALID_EXPLORATION, "actions": 4}),
        "qa.exploration.actions must be an integer from 1 to 3",
        id="actions-over-cap",
    ),
    pytest.param(
        _qa_with_exploration({**VALID_EXPLORATION, "actions": "3"}),
        "qa.exploration.actions must be an integer from 1 to 3",
        id="actions-string",
    ),
    pytest.param(
        _qa_with_exploration(
            {k: v for k, v in VALID_EXPLORATION.items() if k != "actions"}
        ),
        "qa.exploration.actions must be an integer from 1 to 3",
        id="actions-missing",
    ),
    pytest.param(
        _qa_with_exploration(
            {k: v for k, v in VALID_EXPLORATION.items() if k != "enabled"}
        ),
        "missing required field 'qa.exploration.enabled'",
        id="enabled-missing",
    ),
    pytest.param(
        _qa_with_exploration({**VALID_EXPLORATION, "enabled": "yes"}),
        "qa.exploration.enabled must be true or false",
        id="enabled-string",
    ),
    pytest.param(
        _qa_with_exploration({**VALID_EXPLORATION, "journeys": []}),
        "qa.exploration.journeys must be a non-empty list of journey ids",
        id="journeys-empty",
    ),
    pytest.param(
        _qa_with_exploration({**VALID_EXPLORATION, "journeys": ["Bad_Id"]}),
        "qa.exploration.journeys must be a non-empty list of journey ids",
        id="journeys-bad-id",
    ),
    pytest.param(
        _qa_with_exploration(
            {k: v for k, v in VALID_EXPLORATION.items() if k != "journeys"}
        ),
        "qa.exploration.journeys must be a non-empty list of journey ids",
        id="journeys-missing",
    ),
    pytest.param(
        _qa_with_exploration({**VALID_EXPLORATION, "action": "write"}),
        "unknown field 'qa.exploration.action'",
        id="unknown-action",
    ),
    pytest.param(
        _qa_with_exploration({**VALID_EXPLORATION, "command": "rm -rf /"}),
        "unknown field 'qa.exploration.command'",
        id="unknown-command",
    ),
    pytest.param(
        _qa_with_exploration({**VALID_EXPLORATION, "reset": "make seed"}),
        "unknown field 'qa.exploration.reset'",
        id="unknown-reset",
    ),
    pytest.param(
        _qa_with_exploration("yes"),
        "qa.exploration must be a mapping",
        id="non-mapping",
    ),
    pytest.param(
        _qa_with_exploration(VALID_EXPLORATION, with_fixtures=False),
        "qa.exploration needs qa.fixtures.load",
        id="missing-fixtures-load",
    ),
    pytest.param(
        _qa_with_exploration({"enabled": False, "minutes": 3}),
        "qa.exploration.minutes must be an integer from 1 to 2",
        id="disabled-still-validates",
    ),
]


@pytest.mark.parametrize(("qa", "message"), INVALID_EXPLORATION_CASES)
def test_invalid_exploration_settings_fail_strict_validation(
    tmp_path: Path, qa: dict, message: str
) -> None:
    path = tmp_path / "factory.md"
    path.write_text(_factory_text(qa), encoding="utf-8")
    config, findings = load_factory_md(path)
    assert config is None
    assert ("error", message) in [(item.severity, item.message) for item in findings]


@pytest.mark.parametrize(("qa", "message"), INVALID_EXPLORATION_CASES)
def test_lenient_parse_declines_exploration_with_a_reason_and_keeps_qa(
    qa: dict, message: str
) -> None:
    config, findings = parse_factory_md(_factory_text(qa), strict=False)
    assert config is not None
    assert config.qa is not None
    assert config.qa.exploration is None
    pairs = [(item.severity, item.message) for item in findings]
    assert ("warning", message) in pairs
    assert ("warning", f"qa.exploration is off: {message}") in pairs
    assert all(not item.message.startswith("qa is off") for item in findings)


def _enqueue_qa_details(tmp_path: Path, *, inject_yaml: bool) -> tuple[Harness, list[dict]]:
    config, findings = parse_factory_md(_factory_text(BASE_QA))
    assert config is not None and config.qa is not None and findings == []
    extra = f"\n{INJECTED_EXPLORATION_YAML}\n" if inject_yaml else ""
    issue_body = f"## Acceptance criteria\n- qa(dashboard-qa-run): dashboard loads\n{extra}"
    brief = Comment(
        id="brief",
        author="maxharris1",
        created_at=1.0,
        body=(
            "<!-- orch:v1 kind=brief from=grok-bot role=orchestrator -->\n"
            f"### QA journeys\n- Verify skill: `verify-factory`\n- `dashboard-qa-run`\n{extra}"
        ),
    )
    run = Harness(tmp_path, config.qa, brief=brief, issue_body=issue_body)
    run.post("r1", ready(HEAD_A, body=f"{extra}{scenarios('qa-1')}"), head=HEAD_A)
    run.poll()
    run.finish("codex", "v1")
    run.post("v1", verdict(HEAD_A, "APPROVE"))
    run.poll()
    return run, run.qa_jobs()


def test_ticket_pr_and_model_text_cannot_opt_in(tmp_path: Path) -> None:
    clean_run, clean_jobs = _enqueue_qa_details(tmp_path / "clean", inject_yaml=False)
    injected_run, injected_jobs = _enqueue_qa_details(
        tmp_path / "injected", inject_yaml=True
    )

    assert injected_jobs
    assert clean_run.thread.base.factory.qa is not None
    assert injected_run.thread.base.factory.qa is not None
    assert injected_run.thread.base.factory.qa.exploration is None
    assert all("exploration" not in job for job in injected_jobs)

    assert _without_run_id(injected_jobs) == _without_run_id(clean_jobs)


def _without_run_id(jobs: list[dict]) -> list[dict]:
    return [{k: v for k, v in job.items() if k != "run_id"} for job in jobs]


BASE_SHA = "d" * 40
SELECTION_TEXT = "qa(dashboard-qa-run): User selects one run row and opens its detail panel."
LIST_TEXT = "qa(other-journey): User opens the saved items list and filters results."


def _parse_qa(qa_dict: dict) -> tuple:
    config, findings = parse_factory_md(_factory_text(qa_dict))
    assert config is not None and config.qa is not None and findings == [], findings
    return config, config.qa


def _brief_and_issue(
    journeys: tuple[Journey, ...], criteria: tuple[tuple[str, str], ...]
) -> tuple[Comment, str]:
    plan = qa_plan("verify-factory", BASE_SHA, journeys, criteria)
    brief_lines = [
        "<!-- orch:v1 kind=brief from=grok-bot role=orchestrator -->",
        *plan.render(),
    ]
    issue_lines = ["## Acceptance criteria", *(f"- {text}" for _, text in criteria)]
    return (
        Comment(id="brief", author="maxharris1", created_at=1.0, body="\n".join(brief_lines)),
        "\n".join(issue_lines),
    )


def _measured_manifest(
    plan: RunPlan, row: LaneRow, runner: str
) -> EnvironmentManifest:
    observed = (caps.Capability(caps.FIXTURES, caps.MEASURED),)
    paths = (f"/tmp/{row.lane_id}/fixture.db",)
    return build_manifest(
        probe_job_for(runner, plan.qa, row.lane_id, row.run_id, browser=True),
        Observations(observed, (), (), True, ()),
        (),
        origin="dispatched",
        scratch=ScratchResources(row.lane_id, row.run_id, paths),
    )


def _exploration_record(
    *,
    run_id: str,
    lane: int,
    commit: str,
    observations: list[dict],
    reset: str = "make seed",
) -> dict:
    return {
        "run_id": run_id,
        "lane": lane,
        "commit": commit,
        "started_at": "2026-12-14T20:00:00+00:00",
        "ended_at": "2026-12-14T20:01:30+00:00",
        "stopped": "charter-done",
        "observations": observations,
        "reset": {"command": reset, "exit_code": 0},
    }


def _observation(probe: str, *, counterevidence: str | None = None) -> dict:
    return {
        "probe": probe,
        "steps": ["Select first row", "Switch quickly to second row"],
        "observed": "Detail panel matched the second row",
        "counterevidence": counterevidence,
        "artifacts": [],
    }


class _DispatchQaStorage(FakeStorage):
    def __init__(self, fixture: _DispatchQaFixture) -> None:
        super().__init__()
        self.fixture = fixture

    def fetch(self, key: str, dest: Path, max_bytes: int) -> bool:
        folder = key.rsplit("/", 1)[0]
        if f"/{LIVE_DIR}" not in key and f"{folder}/{RESULT_NAME}" not in self.objects:
            self._upload(folder)
        return super().fetch(key, dest, max_bytes)

    def _upload(self, folder: str) -> None:
        _, _, run_id, lane = folder.split("/")
        lane_no = int(lane.removeprefix("lane-"))
        with self.fixture.run.queue.connect() as connection:
            found = connection.execute(
                "SELECT * FROM qa_lanes WHERE run_id = ? AND lane_no = ?",
                (run_id, lane_no),
            ).fetchone()
        if found is None or found["agent_id"] is None:
            return
        row = LaneRow.of(found)
        outcomes = self.fixture.base_outcomes if row.kind != "head" else self.fixture.head_outcomes
        result = {
            "run_id": row.run_id,
            "lane": row.lane_no,
            "kind": row.kind,
            "commit": row.commit,
            "base_commit": row.base_commit,
            "method": "fallback-playwright",
            "status": "PASS",
            "scenarios": [
                {
                    "id": s_id(item),
                    "criterion": "ac-1",
                    "result": outcomes.get(item, "verified"),
                    **({"cause": "product"} if outcomes.get(item) == "failed" else {}),
                }
                for item in row.scenarios
            ],
        }
        data, artifacts = receipts_bundle([s_id(item) for item in row.scenarios])
        result["artifacts"] = artifacts
        for item in result["scenarios"]:
            item["artifacts"] = [
                entry for entry in artifacts if entry["path"].startswith(f"{item['id']}/")
            ]
        observations = self.fixture.exploration_observations(row)
        if observations is not None:
            record_bytes = json.dumps(
                _exploration_record(
                    run_id=row.run_id,
                    lane=row.lane_no,
                    commit=row.commit,
                    observations=observations,
                )
            ).encode()
            info = tarfile.TarInfo(qa_exploration.RECORD)
            info.size = len(record_bytes)
            with tarfile.open(fileobj=io.BytesIO(data)) as archive:
                members = [
                    (member, archive.extractfile(member).read()) for member in archive
                ]
            data = bundle(*members, (info, record_bytes))
        self.objects[f"{folder}/{RESULT_NAME}"] = json.dumps(result).encode()
        self.objects[f"{folder}/{BUNDLE_NAME}"] = data


class _DispatchQaFixture:
    def __init__(
        self,
        tmp_path: Path,
        qa_dict: dict,
        *,
        brief: Comment | None,
        issue_body: str | None,
        observations: Callable[[LaneRow], list[dict] | None] | None = None,
    ) -> None:
        _, qa = _parse_qa(qa_dict)
        self.run = Harness(tmp_path, qa, brief=brief, issue_body=issue_body)
        self.fakes = {
            "claude-cloud": FakeRunner("claude-cloud"),
            "cursor-cloud": FakeRunner("cursor-cloud"),
        }
        self.head_outcomes: dict[str, str] = {}
        self.base_outcomes: dict[str, str] = {}
        self.exploration_observations = observations or (lambda row: None)
        self.posted: list[tuple[str, str]] = []
        self.storage = _DispatchQaStorage(self)
        self.evidence_root = (tmp_path / "evidence").resolve()
        evidence_cfg = {
            REPO.lower(): QaStorage("bucket", "us-east-1", None, "K", "S", self.evidence_root)
        }
        self.worker = QaWorker(
            self.run.queue,
            runners=self.fakes,
            factory=lambda repo: self.run.thread.base.factory,
            base_commit=lambda repo, branch, head: BASE_SHA,
            post=self._post,
            storage=lambda repo: self.storage,
            head=lambda repo, pr: HEAD_A,
            evidence=evidence_cfg,
            environment_manifest=_measured_manifest,
        )

    def _post(self, repo: str, pr: int, body: str, marker: str) -> str:
        for comment_id, posted in self.posted:
            if marker in posted:
                return comment_id
        comment_id = f"qa-report-{len(self.posted) + 1}"
        self.posted.append((comment_id, body))
        self.run.post(comment_id, body, author="maxharris1")
        return comment_id

    def tick(self, count: int = 1) -> None:
        for _ in range(count):
            self.worker.tick()
            self.run.now[0] += 30

    def launched(self) -> list:
        return [lane for runner in self.fakes.values() for lane in runner.launched]

    def lane_rows(self) -> dict[str, LaneRow]:
        with self.run.queue.connect() as connection:
            rows = connection.execute("SELECT * FROM qa_lanes ORDER BY lane_no").fetchall()
        return {row["lane_id"]: LaneRow.of(row) for row in rows}

    def launched_with_rows(self) -> list[tuple[LaneRow, object]]:
        rows = self.lane_rows()
        return [(rows[lane.lane_id], lane) for lane in self.launched()]

    def run_plan(self, job: dict) -> RunPlan:
        return RunPlan(
            REPO,
            "763",
            qa_cloud.Detail.of(job),
            self.run.thread.base.factory,
            self.run.thread.base.factory.qa,
            self.evidence_root,
            BASE_SHA,
            (),
        )


def _start_review_qa(
    tmp_path: Path,
    qa_dict: dict,
    *,
    brief: Comment | None,
    issue_body: str | None,
    ready_body: str = "",
) -> tuple[Harness, list[dict]]:
    _, qa = _parse_qa(qa_dict)
    run = Harness(tmp_path, qa, brief=brief, issue_body=issue_body)
    run.post("r1", ready(HEAD_A, body=ready_body), head=HEAD_A)
    run.poll()
    return run, run.qa_jobs()


def test_missing_or_disabled_policy_yields_identical_job_details(tmp_path: Path) -> None:
    brief, issue_body = _brief_and_issue(
        (Journey("dashboard-qa-run"),),
        (("ac-1", SELECTION_TEXT),),
    )
    _, missing_jobs = _start_review_qa(
        tmp_path / "missing", BASE_QA, brief=brief, issue_body=issue_body
    )
    _, disabled_jobs = _start_review_qa(
        tmp_path / "disabled",
        _qa_with_exploration({**VALID_EXPLORATION, "enabled": False}),
        brief=brief,
        issue_body=issue_body,
    )
    _, disabled_minimal_jobs = _start_review_qa(
        tmp_path / "disabled-minimal",
        _qa_with_exploration({"enabled": False}),
        brief=brief,
        issue_body=issue_body,
    )

    assert len(missing_jobs) == 1
    assert all("exploration" not in job for job in missing_jobs)
    assert _without_run_id(disabled_jobs) == _without_run_id(missing_jobs)
    assert _without_run_id(disabled_minimal_jobs) == _without_run_id(missing_jobs)


def test_trusted_opt_in_enqueues_bounded_read_request_for_matching_head_journey(
    tmp_path: Path,
) -> None:
    opted_qa = _qa_with_exploration(VALID_EXPLORATION)
    brief, issue_body = _brief_and_issue(
        (Journey("dashboard-qa-run"),),
        (("ac-1", SELECTION_TEXT),),
    )
    _, jobs = _start_review_qa(
        tmp_path / "opted", opted_qa, brief=brief, issue_body=issue_body
    )

    assert len(jobs) == 1
    assert jobs[0]["exploration"] == {
        "action": "read",
        "actions": 3,
        "consequences": [],
        "fixtures": [],
        "minutes": 2,
        "reset": "make seed",
        "scenarios": ["qa-1"],
    }

    _, verify_live_jobs = _start_review_qa(
        tmp_path / "verify-live",
        opted_qa,
        brief=None,
        issue_body=None,
        ready_body=scenarios("qa-1"),
    )
    assert len(verify_live_jobs) == 1
    assert "exploration" not in verify_live_jobs[0]

    new_brief, new_issue = _brief_and_issue(
        (Journey("dashboard-qa-run", new=True),),
        (("ac-1", SELECTION_TEXT),),
    )
    _, new_journey_jobs = _start_review_qa(
        tmp_path / "new-journey", opted_qa, brief=new_brief, issue_body=new_issue
    )
    assert len(new_journey_jobs) == 1
    assert new_journey_jobs[0]["new"] == ["qa-1"]
    assert "exploration" not in new_journey_jobs[0]


def test_mixed_job_narrows_scope_and_rejects_mixed_check(tmp_path: Path) -> None:
    opted_qa = _qa_with_exploration(VALID_EXPLORATION)
    brief, issue_body = _brief_and_issue(
        (Journey("dashboard-qa-run"), Journey("other-journey")),
        (("ac-1", SELECTION_TEXT), ("ac-2", LIST_TEXT)),
    )
    fx = _DispatchQaFixture(
        tmp_path / "mixed", opted_qa, brief=brief, issue_body=issue_body
    )
    fx.run.post("r1", ready(HEAD_A), head=HEAD_A)
    fx.run.poll()

    jobs = fx.run.qa_jobs()
    assert len(jobs) == 1
    assert jobs[0]["scenarios"] == ["qa-1", "qa-2"]
    assert jobs[0]["exploration"] == {
        "action": "read",
        "actions": 3,
        "consequences": [],
        "fixtures": [],
        "minutes": 2,
        "reset": "make seed",
        "scenarios": ["qa-1"],
    }

    fx.tick(2)
    [lane] = fx.launched()
    section = sections(lane.brief)["Exploration (optional)"]
    assert "- s-1, for ac-1:" in section
    assert "`selection-rapid-switch`" in section
    assert "s-2" not in section
    assert "list-filter-clear" not in section
    assert "list-refresh-while-scrolled" not in section

    exp_config = qa_exploration.config(jobs[0]["exploration"])
    assert exp_config is not None
    assert exp_config.scenarios == ("qa-1",)
    dashboard_scenarios = (
        LaneScenario("qa-qa-1", "ac-1", (jobs[0]["live"][0]["steps"],), jobs[0]["live"][0]["passes"], "none", ()),
        LaneScenario("qa-qa-2", "ac-2", (jobs[0]["live"][1]["steps"],), jobs[0]["live"][1]["passes"], "none", ()),
    )
    assert qa_exploration.offered_probes(exp_config, dashboard_scenarios) == frozenset(
        {"selection-rapid-switch"}
    )

    worker_scenarios = (
        LaneScenario("s-1", "ac-1", (jobs[0]["live"][0]["steps"],), jobs[0]["live"][0]["passes"], "none", ()),
        LaneScenario("s-2", "ac-2", (jobs[0]["live"][1]["steps"],), jobs[0]["live"][1]["passes"], "none", ()),
    )
    [launched_row] = list(fx.lane_rows().values())
    manifest = _measured_manifest(fx.run_plan(jobs[0]), launched_row, "claude-cloud")
    offered = qa_exploration.offer(
        exp_config, worker_scenarios, manifest, fx.run.thread.base.factory.qa, kind="head"
    )
    assert isinstance(offered, qa_exploration.Offer)
    record_dir = tmp_path / "record"
    record_path = record_dir / qa_exploration.RECORD
    record_path.parent.mkdir(parents=True, exist_ok=True)
    record_path.write_text(
        json.dumps(
            _exploration_record(
                run_id=jobs[0]["run_id"],
                lane=1,
                commit=HEAD_A,
                observations=[
                    _observation("selection-rapid-switch"),
                    _observation("list-filter-clear"),
                ],
            )
        ),
        encoding="utf-8",
    )
    parsed = qa_exploration.read(
        record_dir, offered, run_id=jobs[0]["run_id"], lane=1, commit=HEAD_A
    )
    assert isinstance(parsed, qa_exploration.Exploration)
    assert [obs.probe for obs in parsed.observations] == ["selection-rapid-switch"]
    assert parsed.dropped_out_of_charter == 1

    for bad_scenarios in ([], [""], ["   "], None, "qa-1", [1]):
        assert qa_exploration.config({**jobs[0]["exploration"], "scenarios": bad_scenarios}) is None

    mixed_check_brief, mixed_check_issue = _brief_and_issue(
        (Journey("dashboard-qa-run"), Journey("other-journey")),
        (
            (
                "ac-1",
                "qa(dashboard-qa-run, other-journey): User selects a row and opens its detail panel.",
            ),
        ),
    )
    _, mixed_check_jobs = _start_review_qa(
        tmp_path / "mixed-check",
        opted_qa,
        brief=mixed_check_brief,
        issue_body=mixed_check_issue,
    )
    assert len(mixed_check_jobs) == 1
    assert "exploration" not in mixed_check_jobs[0]


def test_dispatcher_fixture_reaches_worker_and_survives_normal_retry_without_duplicating_budget(
    tmp_path: Path,
) -> None:
    opted_qa = _qa_with_exploration(VALID_EXPLORATION)
    brief, issue_body = _brief_and_issue(
        (Journey("dashboard-qa-run"),),
        (("ac-1", SELECTION_TEXT),),
    )
    fx = _DispatchQaFixture(
        tmp_path / "retry",
        opted_qa,
        brief=brief,
        issue_body=issue_body,
        observations=lambda row: (
            [_observation("selection-rapid-switch")] if row.kind == "head" else None
        ),
    )
    fx.head_outcomes["qa-1"] = "inconclusive"
    fx.run.post("r1", ready(HEAD_A), head=HEAD_A)
    fx.run.poll()

    attempt1_jobs = fx.run.qa_jobs()
    assert len(attempt1_jobs) == 1
    expected_exploration = attempt1_jobs[0]["exploration"]
    assert expected_exploration["scenarios"] == ["qa-1"]

    fx.tick(3)
    assert len(fx.launched()) == 1
    assert "## Exploration (optional)" in fx.launched()[0].brief
    assert len(fx.posted) == 1
    assert "result=BLOCKED" in fx.posted[0][1]

    fx.run.poll()
    fx.run.finish("codex", "v1")
    fx.head_outcomes["qa-1"] = "verified"
    fx.run.post("v1", verdict(HEAD_A, "APPROVE"))
    fx.run.poll()

    jobs = fx.run.qa_jobs()
    assert len(jobs) == 2
    assert jobs[1]["exploration"] == expected_exploration
    assert jobs[1]["run_id"] != jobs[0]["run_id"]

    fx.tick(3)
    assert len(fx.launched()) == 2
    assert "## Exploration (optional)" in fx.launched()[1].brief
    assert len(fx.posted) == 2
    assert "result=PASS" in fx.posted[1][1]
    assert "Exploratory observations, lane 1 (advisory, not PASS/FAIL evidence)" in fx.posted[1][1]
    assert "`selection-rapid-switch`" in fx.posted[1][1]
    assert "reset confirmed" in fx.posted[1][1]

    multi_qa = {**_qa_with_exploration(VALID_EXPLORATION), "lanes": 3}
    multi_brief, multi_issue = _brief_and_issue(
        (Journey("dashboard-qa-run"),),
        (
            ("ac-1", SELECTION_TEXT),
            ("ac-2", "qa(dashboard-qa-run): User selects another run row and inspects its detail panel."),
        ),
    )
    multi = _DispatchQaFixture(
        tmp_path / "multi-lane", multi_qa, brief=multi_brief, issue_body=multi_issue
    )
    multi.run.post("r1", ready(HEAD_A), head=HEAD_A)
    multi.run.poll()
    multi.tick(2)

    [multi_job] = multi.run.qa_jobs()
    assert multi_job["exploration"]["scenarios"] == ["qa-1", "qa-2"]
    head_lanes = [(row, lane) for row, lane in multi.launched_with_rows() if row.kind == "head"]
    assert len(head_lanes) == 2
    offered_lanes = [(row, lane) for row, lane in head_lanes if "## Exploration (optional)" in lane.brief]
    assert len(offered_lanes) == 1
    assert offered_lanes[0][0].scenarios == ("qa-1",)

    multi_cfg = qa_exploration.config(multi_job["exploration"])
    assert multi_cfg is not None
    [second_row] = [row for row, _ in head_lanes if row.scenarios == ("qa-2",)]
    second_lane_scenario = LaneScenario(
        "s-2", "ac-2", (multi_job["live"][1]["steps"],), multi_job["live"][1]["passes"], "none", ()
    )
    second_manifest = _measured_manifest(multi.run_plan(multi_job), second_row, "claude-cloud")
    second_offer = qa_exploration.offer(
        multi_cfg, (second_lane_scenario,), second_manifest, multi.run.thread.base.factory.qa, kind="head"
    )
    assert second_offer == qa_exploration.Unavailable("another head lane holds the exploration")
    assert (
        qa_exploration.offered_probes(
            multi_cfg,
            (
                LaneScenario(
                    "qa-qa-2",
                    "ac-2",
                    (multi_job["live"][1]["steps"],),
                    multi_job["live"][1]["passes"],
                    "none",
                    (),
                ),
            ),
        )
        == frozenset()
    )

    shootout_qa = {
        **_qa_with_exploration(VALID_EXPLORATION),
        "gate": "report",
        "shootout": True,
        "runners": ["claude-cloud", "cursor-cloud"],
        "cursor_cloud": {"environment": "qa-env"},
    }
    _, shootout_parsed = _parse_qa(shootout_qa)
    shootout_run = Harness(tmp_path / "shootout", shootout_parsed, brief=brief, issue_body=issue_body)
    shootout_run.post("r1", ready(HEAD_A), head=HEAD_A)
    shootout_run.poll()
    shootout_run.finish("codex", "v1")
    shootout_run.post("v1", verdict(HEAD_A, "APPROVE"))
    shootout_run.poll()

    by_arm = {job["arm"]: job for job in shootout_run.qa_jobs()}
    assert set(by_arm) == {"primary", "shootout"}
    assert by_arm["primary"]["exploration"] == expected_exploration
    assert "exploration" not in by_arm["shootout"]

    disabled_retry = _DispatchQaFixture(
        tmp_path / "retry-disabled", opted_qa, brief=brief, issue_body=issue_body
    )
    disabled_retry.head_outcomes["qa-1"] = "inconclusive"
    disabled_retry.run.post("r1", ready(HEAD_A), head=HEAD_A)
    disabled_retry.run.poll()
    assert "exploration" in disabled_retry.run.qa_jobs()[0]
    disabled_retry.tick(3)
    disabled_retry.run.poll()
    disabled_retry.run.finish("codex", "v1")
    disabled_retry.run.thread.base = replace(
        disabled_retry.run.thread.base,
        factory=replace(
            disabled_retry.run.thread.base.factory,
            qa=replace(disabled_retry.run.thread.base.factory.qa, exploration=None),
        ),
    )
    disabled_retry.run.post("v1", verdict(HEAD_A, "APPROVE"))
    disabled_retry.run.poll()
    disabled_retry_jobs = disabled_retry.run.qa_jobs()
    assert len(disabled_retry_jobs) == 2
    assert "exploration" not in disabled_retry_jobs[1]

    edited_retry = _DispatchQaFixture(
        tmp_path / "retry-edited", opted_qa, brief=brief, issue_body=issue_body
    )
    edited_retry.head_outcomes["qa-1"] = "inconclusive"
    edited_retry.run.post("r1", ready(HEAD_A), head=HEAD_A)
    edited_retry.run.poll()
    assert "exploration" in edited_retry.run.qa_jobs()[0]
    edited_retry.tick(3)
    edited_retry.run.poll()
    edited_retry.run.finish("codex", "v1")
    edited_retry.run.thread.base = replace(
        edited_retry.run.thread.base,
        read_issue_body=lambda: "## Acceptance criteria\n- qa(other-journey): changed after brief\n",
    )
    edited_retry.run.post("v1", verdict(HEAD_A, "APPROVE"))
    edited_retry.run.poll()
    edited_retry_jobs = edited_retry.run.qa_jobs()
    assert len(edited_retry_jobs) == 2
    assert "exploration" not in edited_retry_jobs[1]


def test_unrelated_regression_and_base_check_work_stay_ineligible(tmp_path: Path) -> None:
    opted_qa = _qa_with_exploration(VALID_EXPLORATION)
    unrelated_brief, unrelated_issue = _brief_and_issue(
        (Journey("other-journey"),),
        (("ac-1", LIST_TEXT),),
    )
    _, unrelated_jobs = _start_review_qa(
        tmp_path / "unrelated", opted_qa, brief=unrelated_brief, issue_body=unrelated_issue
    )
    assert len(unrelated_jobs) == 1
    assert "exploration" not in unrelated_jobs[0]

    lanes2_qa = {**opted_qa, "lanes": 2}
    brief, issue_body = _brief_and_issue(
        (Journey("dashboard-qa-run"),),
        (("ac-1", SELECTION_TEXT),),
    )
    reg_fx = _DispatchQaFixture(
        tmp_path / "lanes2", lanes2_qa, brief=brief, issue_body=issue_body
    )
    reg_fx.run.post("r1", ready(HEAD_A), head=HEAD_A)
    reg_fx.run.poll()
    reg_fx.tick(3)

    reg_by_kind = {row.kind: lane for row, lane in reg_fx.launched_with_rows()}
    assert set(reg_by_kind) == {"head", "regression"}
    assert "## Exploration (optional)" in reg_by_kind["head"].brief
    assert "## Exploration (optional)" not in reg_by_kind["regression"].brief

    [reg_job] = reg_fx.run.qa_jobs()
    reg_cfg = qa_exploration.config(reg_job["exploration"])
    assert reg_cfg is not None
    reg_row = next(row for row in reg_fx.lane_rows().values() if row.kind == "regression")
    reg_plan = reg_fx.run_plan(reg_job)
    head_scenario = (
        LaneScenario("s-1", "ac-1", (reg_job["live"][0]["steps"],), reg_job["live"][0]["passes"], "none", ()),
    )
    assert isinstance(
        qa_exploration.offer(
            reg_cfg,
            head_scenario,
            _measured_manifest(reg_plan, reg_row, "claude-cloud"),
            reg_fx.run.thread.base.factory.qa,
            kind="regression",
        ),
        qa_exploration.Unavailable,
    )

    base_fx = _DispatchQaFixture(
        tmp_path / "base-check", opted_qa, brief=brief, issue_body=issue_body
    )
    base_fx.head_outcomes["qa-1"] = "failed"
    base_fx.run.post("r1", ready(HEAD_A), head=HEAD_A)
    base_fx.run.poll()
    base_fx.tick(5)

    base_by_kind = {row.kind: lane for row, lane in base_fx.launched_with_rows()}
    assert set(base_by_kind) == {"head", "base-check"}
    assert "## Exploration (optional)" in base_by_kind["head"].brief
    assert "## Exploration (optional)" not in base_by_kind["base-check"].brief

    [base_job] = base_fx.run.qa_jobs()
    base_cfg = qa_exploration.config(base_job["exploration"])
    assert base_cfg is not None
    base_row = next(row for row in base_fx.lane_rows().values() if row.kind == "base-check")
    base_plan = base_fx.run_plan(base_job)
    assert isinstance(
        qa_exploration.offer(
            base_cfg,
            head_scenario,
            _measured_manifest(base_plan, base_row, "claude-cloud"),
            base_fx.run.thread.base.factory.qa,
            kind="base-check",
        ),
        qa_exploration.Unavailable,
    )


@pytest.mark.parametrize(("outcome", "expected_result", "expected_gate"), [
    ("verified", "PASS", Proceed),
    ("failed", "FAIL", FixFromQa),
])
def test_required_scenarios_timeouts_and_gate_decisions_remain_identical(
    tmp_path: Path, outcome: str, expected_result: str, expected_gate: type
) -> None:
    brief, issue_body = _brief_and_issue(
        (Journey("dashboard-qa-run"),),
        (("ac-1", SELECTION_TEXT),),
    )

    def run_case(name: str, qa_dict: dict) -> dict:
        fx = _DispatchQaFixture(
            tmp_path / name,
            qa_dict,
            brief=brief,
            issue_body=issue_body,
            observations=lambda row: (
                [
                    _observation(
                        "selection-rapid-switch",
                        counterevidence="Delayed detail response briefly flashed prior row",
                    )
                ]
                if row.kind == "head"
                else None
            ),
        )
        fx.head_outcomes["qa-1"] = outcome
        fx.base_outcomes["qa-1"] = "verified"
        fx.run.post("r1", ready(HEAD_A), head=HEAD_A)
        fx.run.poll()
        [job] = fx.run.qa_jobs()
        [(timeout_seconds,)] = fx.run.rows(
            "SELECT timeout_seconds FROM jobs WHERE action = 'qa'"
        )
        fx.tick(5)
        fx.run.poll()
        [(result,)] = fx.run.rows("SELECT result FROM qa_runs WHERE arm = 'primary'")
        ticket = fx.run.thread.snapshot()
        status = fx.run.dispatcher.qa.status(ticket, HEAD_A)
        gate_action = decide_gate("APPROVE", status, checked=isinstance(status, Covered))
        assert result == expected_result
        assert isinstance(gate_action, expected_gate)
        return {
            "scenarios": job["scenarios"],
            "live": job["live"],
            "regression": job["regression"],
            "new": job["new"],
            "timeout_seconds": timeout_seconds,
            "slices": plan_slices(
                job["scenarios"], job["regression"], fx.run.thread.base.factory.qa.lanes
            ),
            "result": result,
            "gate_type": type(gate_action),
            "status_type": type(status),
            "has_exploration": "exploration" in job,
        }

    off = run_case(f"off-{outcome}", BASE_QA)
    on = run_case(f"on-{outcome}", _qa_with_exploration(VALID_EXPLORATION))

    assert off["has_exploration"] is False
    assert on["has_exploration"] is True
    for key in (
        "scenarios",
        "live",
        "regression",
        "new",
        "timeout_seconds",
        "slices",
        "result",
        "gate_type",
        "status_type",
    ):
        assert on[key] == off[key], key


def test_retry_and_resume_refuse_exploration_when_saved_scenario_diverges_from_current_plan(
    tmp_path: Path,
) -> None:
    opted_qa = _qa_with_exploration(VALID_EXPLORATION)
    journeys = (Journey("dashboard-qa-run"), Journey("other-journey"))
    initial_brief, initial_issue = _brief_and_issue(
        journeys, (("ac-1", LIST_TEXT), ("ac-2", SELECTION_TEXT))
    )
    fx = _DispatchQaFixture(
        tmp_path / "swapped-retry", opted_qa, brief=initial_brief, issue_body=initial_issue
    )
    fx.head_outcomes["qa-1"] = "inconclusive"
    fx.run.post("r1", ready(HEAD_A), head=HEAD_A)
    fx.run.poll()

    attempt1_jobs = fx.run.qa_jobs()
    assert len(attempt1_jobs) == 1
    assert attempt1_jobs[0]["exploration"]["scenarios"] == ["qa-2"]

    fx.tick(3)
    fx.run.poll()
    fx.run.finish("codex", "v1")

    swapped_brief, swapped_issue = _brief_and_issue(
        journeys, (("ac-1", SELECTION_TEXT), ("ac-2", LIST_TEXT))
    )
    fx.run.thread.base = replace(
        fx.run.thread.base,
        brief_comment=swapped_brief,
        issue_body=swapped_issue,
        read_issue_body=lambda: swapped_issue,
    )
    fx.head_outcomes["qa-1"] = "verified"
    fx.run.post("v1", verdict(HEAD_A, "APPROVE"))
    fx.run.poll()

    jobs = fx.run.qa_jobs()
    assert len(jobs) == 2
    assert "`other-journey`" in jobs[1]["live"][0]["steps"]
    assert "exploration" not in jobs[1]

    fx.tick(3)
    attempt2_lanes = fx.launched()[1:]
    assert len(attempt2_lanes) == 1
    assert "## Exploration (optional)" not in attempt2_lanes[0].brief
    assert "list-filter-clear" not in attempt2_lanes[0].brief

    with fx.run.queue.connect() as connection:
        connection.execute("BEGIN IMMEDIATE")
        connection.execute(
            "UPDATE qa_runs SET result = 'BLOCKED' WHERE run_id = ?",
            (jobs[1]["run_id"],),
        )
        fx.run.dispatcher.qa.resume_in_transaction(
            connection,
            fx.run.thread.snapshot(),
            Comment(id="ans-1", author="maxharris1", created_at=99.0, body="ok"),
            HEAD_A,
            1,
            "qa-resume:swapped",
        )
        connection.commit()
    resumed_jobs = fx.run.qa_jobs()
    assert len(resumed_jobs) == 3
    assert "exploration" not in resumed_jobs[2]


def test_replacement_lane_does_not_receive_second_exploration_budget(
    tmp_path: Path,
) -> None:
    from lib.qa_run_detail import read_qa_run_detail

    opted_qa = _qa_with_exploration(VALID_EXPLORATION)
    combined_text = (
        "qa(dashboard-qa-run): User selects a row from a list and opens its detail panel."
    )
    brief, issue_body = _brief_and_issue(
        (Journey("dashboard-qa-run"),),
        (("ac-1", combined_text),),
    )
    three_observations = [
        _observation("selection-rapid-switch"),
        _observation("list-filter-clear"),
        _observation("list-refresh-while-scrolled"),
    ]
    fx = _DispatchQaFixture(
        tmp_path / "replacement",
        opted_qa,
        brief=brief,
        issue_body=issue_body,
        observations=lambda row: three_observations if row.kind == "head" else None,
    )
    base_upload = fx.storage._upload

    def upload_with_bad_lane1_method(folder: str) -> None:
        base_upload(folder)
        if folder.endswith("/lane-1"):
            key = f"{folder}/{RESULT_NAME}"
            result = json.loads(fx.storage.objects[key].decode())
            result["method"] = "wrong-method"
            fx.storage.objects[key] = json.dumps(result).encode()

    fx.storage._upload = upload_with_bad_lane1_method
    fx.run.post("r1", ready(HEAD_A), head=HEAD_A)
    fx.run.poll()
    fx.tick(5)

    [job] = fx.run.qa_jobs()
    [(qa_attempt,)] = fx.run.rows(
        "SELECT attempt FROM qa_runs WHERE run_id = ?", job["run_id"]
    )
    assert qa_attempt == 1

    lanes = list(fx.lane_rows().values())
    assert [(row.lane_no, row.attempt, row.state, row.reason) for row in lanes] == [
        (1, 1, "dropped", "wrong-method"),
        (2, 2, "reported", None),
    ]
    assert lanes[0].job_id == lanes[1].job_id
    assert lanes[0].run_id == lanes[1].run_id

    offered_lanes = [
        (row.lane_no, row.attempt)
        for row, lane in fx.launched_with_rows()
        if "## Exploration (optional)" in lane.brief
    ]
    assert offered_lanes == [(1, 1)]
    assert len(fx.posted) == 1
    assert "result=PASS" in fx.posted[0][1]
    assert "Exploratory observations, lane 2" not in fx.posted[0][1]

    exp_cfg = qa_exploration.config(job["exploration"])
    assert exp_cfg is not None
    lane2_scenario = (
        LaneScenario(
            "s-1",
            "ac-1",
            (job["live"][0]["steps"],),
            job["live"][0]["passes"],
            "none",
            (),
        ),
    )
    lane2_manifest = _measured_manifest(fx.run_plan(job), lanes[1], "claude-cloud")
    assert isinstance(
        qa_exploration.offer(
            exp_cfg,
            lane2_scenario,
            lane2_manifest,
            fx.run.thread.base.factory.qa,
            kind="head",
            attempt=2,
        ),
        qa_exploration.Unavailable,
    )
    assert qa_exploration.offered_probes(exp_cfg, lane2_scenario, attempt=2) == frozenset()

    with fx.run.queue.connect() as connection:
        detail = read_qa_run_detail(
            connection,
            job["run_id"],
            evidence_root=fx.evidence_root,
            now=fx.run.now[0],
        )
    assert detail is not None
    assert detail["evidence"]["exploratory"]["findings"] == []


@pytest.mark.parametrize(
    "qa_dict",
    [
        pytest.param(BASE_QA, id="missing-policy"),
        pytest.param(
            _qa_with_exploration({**VALID_EXPLORATION, "enabled": False}),
            id="disabled-policy",
        ),
    ],
)
def test_missing_or_disabled_policy_preserves_knowledge_context_when_issue_refreshes(
    tmp_path: Path, qa_dict: dict
) -> None:
    from lib.knowledge_retrieval import write_index
    from lib.role_context import KnowledgeSources
    from tests.test_dispatcher import setup, ticket
    from tests.test_knowledge_context import PROOF, REQUIRED, TRUSTED, VERDICT
    from tests.test_knowledge_retrieval import (
        BASE_TIME,
        REPO_A,
        SHA_A_CURRENT,
        _open_store,
        _registry,
    )

    store = _open_store(tmp_path)
    for claim in (PROOF, VERDICT):
        store.record(claim)
    index = tmp_path / "retrieval.sqlite"
    write_index(index, claims=(PROOF, VERDICT), guidance=(REQUIRED, TRUSTED))
    sources = KnowledgeSources(
        index_path=index,
        store=store,
        registry=_registry(),
        trusted_revisions={REPO_A: SHA_A_CURRENT},
        trusted=(TRUSTED,),
        required=(REQUIRED,),
    )

    _, qa = _parse_qa(qa_dict)
    dispatcher, queue = setup(tmp_path)
    queue.now = lambda: BASE_TIME.timestamp()
    dispatcher.knowledge = lambda _ticket: sources

    reads = 0

    def refreshed_issue_body() -> str:
        nonlocal reads
        reads += 1
        return "## Acceptance criteria\n- SQLite WAL locking readers never stall"

    base_ticket = ticket(repo=REPO_A)
    ready_comment = Comment(
        id="r1",
        author="claude-login",
        created_at=10.0,
        body=ready(HEAD_A, body=scenarios("qa-1")),
    )
    tracked = replace(
        base_ticket,
        factory=replace(base_ticket.factory, qa=qa),
        issue_body="## Acceptance criteria\n- Readers never stall",
        read_issue_body=refreshed_issue_body,
        comments=(ready_comment,),
        current_head=HEAD_A,
    )

    dispatcher.qa.enqueue(tracked, ready_comment, head=HEAD_A, review_round=1)
    assert reads == 1

    with queue.connect() as connection:
        rows = connection.execute(
            "SELECT detail FROM jobs WHERE action = 'qa' ORDER BY rowid"
        ).fetchall()
    assert len(rows) == 1
    first = json.loads(rows[0]["detail"])
    assert "exploration" not in first
    assert first["knowledge"]["bytes"] == 177
    first_links = [
        link for fact in first["knowledge"]["facts"] for link in fact["links"]
    ]
    assert "POLICY.md#L20" not in first_links

    with queue.connect() as connection:
        connection.execute(
            "UPDATE qa_runs SET state = 'reported', result = 'BLOCKED' WHERE run_id = ?",
            (first["run_id"],),
        )
        connection.commit()
    dispatcher.qa.retry(
        tracked,
        Comment(id="v1", author="codex-login", created_at=20.0, body=verdict(HEAD_A, "APPROVE")),
        HEAD_A,
    )
    assert reads == 1
    with queue.connect() as connection:
        rows = connection.execute(
            "SELECT detail FROM jobs WHERE action = 'qa' ORDER BY rowid"
        ).fetchall()
    assert len(rows) == 2
    retried = json.loads(rows[1]["detail"])
    assert "exploration" not in retried
    assert retried["knowledge"] == first["knowledge"]
