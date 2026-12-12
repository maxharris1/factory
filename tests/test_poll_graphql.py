import json

import pytest

from lib.dispatch.types import FailedCheck
from lib.github_actions import CheckFacts, GhResult, check_facts_from_rollup
from tests.test_github_actions import CHECKS, HEAD, REPO, STATUS, WORKFLOW_RUNS, adapter, pr_workflow_runs, served


def _commit(*nodes):
    contexts = {"totalCount": len(nodes), "pageInfo": {"hasNextPage": False}, "nodes": list(nodes)}
    return {"oid": HEAD, "statusCheckRollup": {"contexts": contexts}}


def _action():
    return {
        "__typename": "CheckRun", "databaseId": 8, "name": "tests",
        "status": "COMPLETED", "conclusion": "SUCCESS",
        "startedAt": "2026-12-11T12:00:00Z", "completedAt": "2026-12-11T12:01:00Z",
        "detailsUrl": "https://github.com/o/r/actions/runs/7/job/8",
        "title": "Tests passed", "summary": "42 passed",
        "checkSuite": {"databaseId": 71, "app": {"databaseId": 15368}},
    }


def _context(name, state):
    return {"__typename": "StatusContext", "context": name, "state": state, "createdAt": "2026-12-11T12:02:00Z"}


def test_maps_rollup_to_rest_shape():
    external = {
        "__typename": "CheckRun", "databaseId": 19, "name": "preview",
        "status": "IN_PROGRESS", "conclusion": None,
        "startedAt": "2026-12-11T12:01:30Z", "completedAt": None,
        "detailsUrl": "https://example.org/preview", "title": None, "summary": None,
        "checkSuite": {"databaseId": 72, "app": {"databaseId": 123}},
    }
    commit = _commit(_action(), external, _context("lint", "SUCCESS"))
    assert check_facts_from_rollup(HEAD, commit) == CheckFacts(
        HEAD,
        (
            {
                "id": 19, "name": "preview", "status": "in_progress", "conclusion": None,
                "started_at": "2026-12-11T12:01:30Z", "completed_at": None,
                "details_url": "https://example.org/preview",
                "output": {"title": None, "summary": None},
                "app": {"id": 123}, "check_suite": {"id": 72},
            },
            {
                "id": 8, "name": "tests", "status": "completed", "conclusion": "success",
                "started_at": "2026-12-11T12:00:00Z", "completed_at": "2026-12-11T12:01:00Z",
                "details_url": "https://github.com/o/r/actions/runs/7/job/8",
                "output": {"title": "Tests passed", "summary": "42 passed"},
                "app": {"id": 15368}, "check_suite": {"id": 71},
            },
        ),
        {
            "total_count": 1, "state": "success",
            "statuses": [{"context": "lint", "state": "success", "created_at": "2026-12-11T12:02:00Z"}],
        },
    )


def test_null_rollup_gives_empty_facts():
    assert check_facts_from_rollup(HEAD, {"oid": HEAD, "statusCheckRollup": None}) == CheckFacts(
        HEAD, (), {"total_count": 0, "state": "pending", "statuses": []}
    )


@pytest.mark.parametrize(("states", "expected"), [
    ([], "pending"),
    (["SUCCESS", "SUCCESS"], "success"),
    (["PENDING", "SUCCESS"], "pending"),
    (["FAILURE", "PENDING"], "failure"),
    (["PENDING", "ERROR"], "failure"),
])
def test_combined_status(states, expected):
    names = ("preview", "lint")
    nodes = [_context(names[i], state) for i, state in enumerate(states)]
    facts = check_facts_from_rollup(HEAD, _commit(_action(), *nodes))
    assert facts.combined == {
        "total_count": len(states),
        "state": expected,
        "statuses": [
            {"context": names[i], "state": state.lower(), "created_at": "2026-12-11T12:02:00Z"}
            for i, state in enumerate(states)
        ],
    }


@pytest.mark.parametrize(("target", "key", "value"), [
    pytest.param("run", "status", "NEW", id="unknown-status"),
    pytest.param("run", "conclusion", "NEW", id="unknown-conclusion"),
    pytest.param("context", "state", "NEW", id="unknown-context-state"),
    pytest.param("context", "state", "EXPECTED", id="expected-context"),
    pytest.param("page", "hasNextPage", True, id="has-next-page"),
    pytest.param("contexts", "totalCount", 3, id="short-page"),
    pytest.param("run", "checkSuite", None, id="no-check-suite"),
    pytest.param("suite", "app", None, id="no-app"),
    pytest.param("run", "databaseId", True, id="invalid-run-id"),
    pytest.param("suite", "databaseId", None, id="invalid-suite-id"),
    pytest.param("app", "databaseId", "15368", id="invalid-app-id"),
    pytest.param("context", "__typename", "Other", id="unknown-typename"),
    pytest.param("commit", "oid", "0" * 40, id="wrong-oid"),
])
def test_unmappable_rollup_is_none(target, key, value):
    run = _action()
    context = _context("lint", "SUCCESS")
    commit = _commit(run, context)
    contexts = commit["statusCheckRollup"]["contexts"]
    objects = {
        "commit": commit, "contexts": contexts, "page": contexts["pageInfo"],
        "run": run, "suite": run["checkSuite"], "app": run["checkSuite"]["app"], "context": context,
    }
    objects[target][key] = value
    assert check_facts_from_rollup(HEAD, commit) is None


def _run(run_id, name="tests", status="completed", conclusion="success", *,
         started="2026-12-11T12:00:00Z", suite=71, app=15368, details=None, annotations=0):
    completed = "2026-12-11T12:01:00Z" if status == "completed" else None
    details = details or f"https://github.com/owner/repo/actions/runs/7/job/{run_id}"
    rest = {
        "id": run_id, "name": name, "status": status, "conclusion": conclusion,
        "started_at": started, "completed_at": completed, "details_url": details,
        "output": {"title": f"{name} {conclusion}", "summary": "", "annotations_count": annotations},
        "app": {"id": app, "slug": "github-actions" if app == 15368 else "preview-app"},
        "check_suite": {"id": suite},
    }
    node = {
        "__typename": "CheckRun", "databaseId": run_id, "name": name,
        "status": status.upper(), "conclusion": conclusion and conclusion.upper(),
        "startedAt": started, "completedAt": completed, "detailsUrl": details,
        "title": f"{name} {conclusion}", "summary": "",
        "checkSuite": {"databaseId": suite, "app": {"databaseId": app}},
    }
    return rest, node


def _status(name, state):
    rest = {"context": name, "state": state, "created_at": "2026-12-11T12:02:00Z", "description": name}
    return rest, _context(name, state.upper())


def _twins(runs=(), statuses=(), state="pending"):
    """One GitHub state as a REST check-runs page, a REST combined status and a rollup commit."""
    rest_runs = sorted((rest for rest, _ in runs), key=lambda run: run["id"], reverse=True)
    checks = GhResult(0, json.dumps({"total_count": len(rest_runs), "check_runs": rest_runs}), "")
    combined = {"state": state, "total_count": len(statuses), "statuses": [rest for rest, _ in statuses]}
    status = GhResult(0, json.dumps(combined), "")
    nodes = [node for _, node in runs] + [node for _, node in statuses]
    commit = _commit(*nodes) if nodes else {"oid": HEAD, "statusCheckRollup": None}
    return checks, status, commit


def _rest(checks, status, *extra):
    actions, gh = adapter()
    gh.route(CHECKS, checks)
    gh.route(STATUS, status)
    for key, result in extra:
        gh.route(key, result)
    return actions, gh


def _assert_same(via, rest):
    assert via == rest
    assert via.checks == rest.checks
    assert via.statuses == rest.statuses


ACTIONS_9 = "https://github.com/owner/repo/actions/runs/9/job/10"
PREVIEW_URL = "https://example.org/preview"

PARITY = [
    pytest.param([_run(8)], [], "pending", id="success"),
    pytest.param(
        [_run(8), _run(9, "lint", "in_progress", None, started="2026-12-11T12:00:30Z")], [], "pending",
        id="pending",
    ),
    pytest.param([_run(8, status="queued", conclusion=None, started=None)], [], "pending", id="queued"),
    pytest.param([], [], "pending", id="nothing-reported"),
    pytest.param([], [_status("lint", "success"), _status("deploy", "pending")], "pending", id="statuses-only"),
    pytest.param(
        [_run(8), _run(9, status="in_progress", conclusion=None, started="2026-12-11T12:05:00Z")], [], "pending",
        id="same-name-rerun",
    ),
    pytest.param([_run(8, "build"), _run(10, "build", suite=72, details=ACTIONS_9)], [], "pending",
                 id="two-workflows-one-job-name"),
    pytest.param(
        [
            _run(11, "preview", suite=80, app=123, details=PREVIEW_URL),
            _run(12, "preview", "in_progress", None, started="2026-12-11T12:03:00Z",
                 suite=80, app=123, details=PREVIEW_URL),
        ],
        [], "pending", id="non-actions-app",
    ),
    pytest.param([_run(8)], [_status("lint", "failure")], "failure", id="commit-status-failure"),
]


@pytest.mark.parametrize(("runs", "statuses", "state"), PARITY)
def test_facts_judge_like_rest_with_no_rest_read(runs, statuses, state):
    checks, status, commit = _twins(runs, statuses, state)
    rest = _rest(checks, status)[0].ci_status("owner/repo", HEAD)
    actions, gh = adapter()

    via = actions.ci_status("owner/repo", HEAD, facts=check_facts_from_rollup(HEAD, commit))

    _assert_same(via, rest)
    assert gh.keys() == []


def test_nothing_reported_facts_are_unreported_pending():
    actions, gh = adapter()
    facts = check_facts_from_rollup(HEAD, {"oid": HEAD, "statusCheckRollup": None})

    via = actions.ci_status("owner/repo", HEAD, facts=facts)

    assert (via.status, via.reported, via.observation_complete) == ("pending", False, True)
    assert gh.keys() == []


def test_commit_status_failure_needs_no_rest_read():
    checks, status, commit = _twins([_run(8)], [_status("lint", "failure")], "failure")
    actions, gh = adapter()

    via = actions.ci_status("owner/repo", HEAD, facts=check_facts_from_rollup(HEAD, commit))

    assert via.failed == (FailedCheck("commit status", cause="code"),)
    assert gh.keys() == []


ANNOTATIONS_8 = ("--paginate", f"{REPO}/check-runs/8/annotations?per_page=100")


def test_a_failed_run_in_facts_reads_rest_for_its_failure_texts():
    checks, status, commit = _twins([_run(8, "macos", conclusion="failure", annotations=3)])
    extra = [(WORKFLOW_RUNS, pr_workflow_runs(7)), (ANNOTATIONS_8, served("annotations-not-acquired.json"))]
    rest_actions, rest_gh = _rest(checks, status, *extra)
    rest = rest_actions.ci_status("owner/repo", HEAD)
    actions, gh = _rest(checks, status, *extra)

    via = actions.ci_status("owner/repo", HEAD, facts=check_facts_from_rollup(HEAD, commit))

    _assert_same(via, rest)
    assert via.failed == rest.failed
    assert [(check.cause, check.signal) for check in via.failed] == [("infra", "runner not acquired")]
    assert gh.keys() == rest_gh.keys() == [CHECKS, STATUS, WORKFLOW_RUNS, ANNOTATIONS_8]


def test_a_superseded_failure_in_facts_still_reads_rest():
    runs = [
        _run(8, conclusion="failure"),
        _run(9, started="2026-12-11T12:05:00Z"),
    ]
    checks, status, commit = _twins(runs)
    rest = _rest(checks, status)[0].ci_status("owner/repo", HEAD)
    actions, gh = _rest(checks, status)

    via = actions.ci_status("owner/repo", HEAD, facts=check_facts_from_rollup(HEAD, commit))

    _assert_same(via, rest)
    assert via.status == "success"
    assert gh.keys() == [CHECKS, STATUS]


def test_facts_for_another_head_read_rest():
    checks, status, _ = _twins([_run(8)])
    rest = _rest(checks, status)[0].ci_status("owner/repo", HEAD)
    actions, gh = _rest(checks, status)

    facts = CheckFacts("0" * 40, (), {"total_count": 0, "state": "pending", "statuses": []})

    via = actions.ci_status("owner/repo", HEAD, facts=facts)

    _assert_same(via, rest)
    assert via.status == "success"
    assert gh.keys() == [CHECKS, STATUS]
