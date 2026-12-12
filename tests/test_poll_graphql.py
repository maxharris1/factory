import pytest

from lib.github_actions import CheckFacts, check_facts_from_rollup
from tests.test_github_actions import HEAD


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
