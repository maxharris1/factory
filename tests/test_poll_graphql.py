import json
import re
from collections import Counter
from collections.abc import Callable
from dataclasses import replace

import pytest

from lib.dispatch.types import CIChange, FailedCheck, TicketRef, TrackedTicket, ci_fresh
from lib.github_actions import CheckFacts, GhResult, GitHubAdapterError, GitHubReviewActions, check_facts_from_rollup
from lib.orch_yml import LinearConfig, OrchConfig, Project
from lib.poll.graphql import PULL_KEYS, SNAPSHOT_FIELDS, fetch_snapshots, parse_pull
from lib.poll_source import HTTPResult, LivePollSource
from tests.test_github_actions import (
    CHECKS, CONTEXTS, HEAD, REPO, RETARGET_AT, STATUS, WORKFLOW_RUNS, adapter, pr_workflow_runs, served, status_page,
)
from tests.test_live_poll import FakeGh, linear_issue
from tests.test_poll_tracked_read_cost import REPO as WIDGETS
from tests.test_poll_tracked_read_cost import FULL_READ, NO_READ, SNAPSHOT_READ, GitHub, Poller, Pull, add_comment, push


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
        "annotations": {"totalCount": 2},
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
        "annotations": {"totalCount": 0},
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
                "output": {"title": None, "summary": None, "annotations_count": 0},
                "app": {"id": 123}, "check_suite": {"id": 72},
            },
            {
                "id": 8, "name": "tests", "status": "completed", "conclusion": "success",
                "started_at": "2026-12-11T12:00:00Z", "completed_at": "2026-12-11T12:01:00Z",
                "details_url": "https://github.com/o/r/actions/runs/7/job/8",
                "output": {"title": "Tests passed", "summary": "42 passed", "annotations_count": 2},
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
    pytest.param("run", "annotations", None, id="null-annotations"),
    pytest.param("run", "annotations", [], id="invalid-annotations"),
    pytest.param("run", "annotations", {}, id="missing-annotation-count"),
    pytest.param("annotations", "totalCount", None, id="null-annotation-count"),
    pytest.param("annotations", "totalCount", True, id="boolean-annotation-count"),
    pytest.param("annotations", "totalCount", "1", id="string-annotation-count"),
    pytest.param("annotations", "totalCount", -1, id="negative-annotation-count"),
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
        "annotations": run["annotations"],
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
        "annotations": {"totalCount": annotations},
        "checkSuite": {"databaseId": suite, "app": {"databaseId": app}},
    }
    return rest, node


def _status(name, state):
    rest = {"context": name, "state": state, "created_at": "2026-12-11T12:02:00Z", "description": name}
    return rest, _context(name, state.upper())


def _github_state(runs=(), statuses=(), state="pending"):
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
    checks, status, commit = _github_state(runs, statuses, state)
    rest = _rest(checks, status)[0].ci_status("owner/repo", HEAD)
    actions, gh = adapter()

    via = actions.ci_status("owner/repo", HEAD, facts=check_facts_from_rollup(HEAD, commit))

    _assert_same(via, rest)
    assert gh.keys() == []


def test_31_statuses_on_two_rest_pages_judge_like_the_rollup():
    nodes = [{**_context(name, "SUCCESS"), "createdAt": "2026-12-11T12:05:00Z"} for name in CONTEXTS]
    nodes[-1]["createdAt"] = "2026-12-11T11:00:00Z"
    pages = status_page(31, CONTEXTS[:30]) + status_page(31, CONTEXTS[30:], c31="2026-12-11T11:00:00Z")
    rest_actions, _ = _rest(GhResult(0, json.dumps({"total_count": 0, "check_runs": []}), ""), GhResult(0, pages, ""))
    rest = rest_actions.ci_status("owner/repo", HEAD)
    via = adapter()[0].ci_status("owner/repo", HEAD, facts=check_facts_from_rollup(HEAD, _commit(*nodes)))

    _assert_same(via, rest)
    for result in (via, rest):
        fresh = ci_fresh(result, (CIChange("retarget", RETARGET_AT),), ())
        assert (fresh.status, fresh.pending) == ("pending", ("c31 (stale after retarget)",))


def test_nothing_reported_facts_are_unreported_pending():
    actions, gh = adapter()
    facts = check_facts_from_rollup(HEAD, {"oid": HEAD, "statusCheckRollup": None})

    via = actions.ci_status("owner/repo", HEAD, facts=facts)

    assert (via.status, via.reported, via.observation_complete) == ("pending", False, True)
    assert gh.keys() == []


def test_commit_status_failure_needs_no_rest_read():
    checks, status, commit = _github_state([_run(8)], [_status("lint", "failure")], "failure")
    actions, gh = adapter()

    via = actions.ci_status("owner/repo", HEAD, facts=check_facts_from_rollup(HEAD, commit))

    assert via.failed == (FailedCheck("commit status", cause="code"),)
    assert gh.keys() == []


ANNOTATIONS_8 = ("--paginate", f"{REPO}/check-runs/8/annotations?per_page=100")


def test_rollup_failure_annotation_identifies_runner_loss_like_rest():
    checks, status, commit = _github_state([_run(8, conclusion="failure", annotations=1)])
    lost = {"annotation_level": "failure", "message": "The runner has received a shutdown signal."}
    extra = [(WORKFLOW_RUNS, pr_workflow_runs(7)), (ANNOTATIONS_8, GhResult(0, json.dumps([lost]), ""))]
    rest = _rest(checks, status, *extra)[0].ci_status("owner/repo", HEAD)
    facts = check_facts_from_rollup(HEAD, commit)
    actions, gh = _rest(checks, status, *extra)

    via = actions._judge("owner/repo", HEAD, list(facts.runs), facts.combined, ())

    assert via.failed == rest.failed == (
        FailedCheck("tests", run_id="7", job_id="8", run_url="https://github.com/owner/repo/actions/runs/7",
                    cause="infra", signal="runner lost"),
    )
    assert gh.keys() == [WORKFLOW_RUNS, ANNOTATIONS_8]


def test_a_failed_run_in_facts_reads_rest_for_its_failure_texts():
    checks, status, commit = _github_state([_run(8, "macos", conclusion="failure", annotations=3)])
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
    checks, status, commit = _github_state(runs)
    rest = _rest(checks, status)[0].ci_status("owner/repo", HEAD)
    actions, gh = _rest(checks, status)

    via = actions.ci_status("owner/repo", HEAD, facts=check_facts_from_rollup(HEAD, commit))

    _assert_same(via, rest)
    assert via.status == "success"
    assert gh.keys() == [CHECKS, STATUS]


def test_facts_for_another_head_read_rest():
    checks, status, _ = _github_state([_run(8)])
    rest = _rest(checks, status)[0].ci_status("owner/repo", HEAD)
    actions, gh = _rest(checks, status)

    facts = CheckFacts("0" * 40, (), {"total_count": 0, "state": "pending", "statuses": []})

    via = actions.ci_status("owner/repo", HEAD, facts=facts)

    _assert_same(via, rest)
    assert via.status == "success"
    assert gh.keys() == [CHECKS, STATUS]


BASE = "2b954628a960aaef81d7b2d4521929579f3541e6"


def _payload(**overrides):
    payload = {
        "number": 12, "state": "OPEN", "isDraft": False, "updatedAt": "2026-12-11T12:03:00Z",
        "title": "Add snapshots", "body": "", "url": "https://github.com/owner/repo/pull/12",
        "headRefName": "feature", "headRefOid": HEAD, "headRepository": {"nameWithOwner": "owner/repo"},
        "baseRefName": "main", "baseRefOid": BASE,
        "mergeable": "MERGEABLE", "mergeStateStatus": "CLEAN",
        "additions": 95, "deletions": 3, "changedFiles": 2, "closedAt": None,
        "commitCount": {"totalCount": 4},
        "labels": {"totalCount": 2, "pageInfo": {"hasNextPage": False}, "nodes": [{"name": "risk"}, {"name": "hold"}]},
        "comments": {"totalCount": 1, "nodes": [{"databaseId": 5, "updatedAt": "2026-12-11T12:04:00Z"}]},
        "reviews": {"totalCount": 0},
        "commits": {"nodes": [{"commit": _commit(_action())}]},
    }
    return payload | overrides


@pytest.mark.parametrize(
    ("overrides", "expected"),
    [
        ({"state": "OPEN"}, {"state": "open", "merged": False}),
        ({"state": "CLOSED"}, {"state": "closed", "merged": False}),
        ({"state": "MERGED"}, {"state": "closed", "merged": True}),
        ({"mergeable": "MERGEABLE"}, {"mergeable": True}),
        ({"mergeable": "CONFLICTING"}, {"mergeable": False}),
        ({"mergeable": "UNKNOWN"}, {"mergeable": None}),
        ({"mergeStateStatus": "BEHIND"}, {"mergeable_state": "behind"}),
        ({"mergeStateStatus": "BLOCKED"}, {"mergeable_state": "blocked"}),
        ({"mergeStateStatus": "CLEAN"}, {"mergeable_state": "clean"}),
        ({"mergeStateStatus": "DIRTY"}, {"mergeable_state": "dirty"}),
        ({"mergeStateStatus": "DRAFT"}, {"mergeable_state": "draft"}),
        ({"mergeStateStatus": "HAS_HOOKS"}, {"mergeable_state": "has_hooks"}),
        ({"mergeStateStatus": "UNKNOWN"}, {"mergeable_state": "unknown"}),
        ({"mergeStateStatus": "UNSTABLE"}, {"mergeable_state": "unstable"}),
    ],
)
def test_maps_each_enum(overrides, expected):
    pull = parse_pull("12", _payload(**overrides)).pull

    assert {key: pull[key] for key in expected} == expected


def test_parses_a_full_payload():
    payload = _payload()

    snapshot = parse_pull("12", payload)

    assert snapshot.number == "12"
    assert snapshot.pull == {
        "number": 12, "state": "open", "merged": False, "draft": False,
        "title": "Add snapshots", "body": None, "html_url": "https://github.com/owner/repo/pull/12",
        "head": {"ref": "feature", "sha": HEAD, "repo": {"full_name": "owner/repo"}}, "base": {"ref": "main", "sha": BASE},
        "mergeable": True, "mergeable_state": "clean",
        "additions": 95, "deletions": 3, "changed_files": 2, "commits": 4, "closed_at": None,
    }
    assert snapshot.pull.keys() == PULL_KEYS
    assert snapshot.labels == ("hold", "risk")
    assert snapshot.checks == check_facts_from_rollup(HEAD, _commit(_action()))
    assert snapshot.fingerprint == json.dumps(payload, sort_keys=True, separators=(",", ":"))


def test_a_new_comment_changes_the_fingerprint():
    comments = {"totalCount": 2, "nodes": [
        {"databaseId": 5, "updatedAt": "2026-12-11T12:04:00Z"},
        {"databaseId": 6, "updatedAt": "2026-12-11T12:05:00Z"},
    ]}

    assert parse_pull("12", _payload(comments=comments)).fingerprint != parse_pull("12", _payload()).fingerprint


def _truncated_contexts():
    commit = _commit(_action())
    commit["statusCheckRollup"]["contexts"]["pageInfo"]["hasNextPage"] = True
    return {"nodes": [{"commit": commit}]}


def _unknown_conclusion():
    return {"nodes": [{"commit": _commit(_action() | {"conclusion": "EXPLODED"})}]}


@pytest.mark.parametrize(
    "overrides",
    [
        pytest.param({"state": "DRAFTED"}, id="unknown-state"),
        pytest.param({"mergeable": "MAYBE"}, id="unknown-mergeable"),
        pytest.param({"mergeStateStatus": "STALLED"}, id="unknown-merge-state"),
        pytest.param(
            {"labels": {"totalCount": 101, "pageInfo": {"hasNextPage": True}, "nodes": [{"name": "risk"}]}},
            id="truncated-labels",
        ),
        pytest.param({"commits": _truncated_contexts()}, id="truncated-contexts"),
        pytest.param({"headRefOid": "0" * 40}, id="wrong-head"),
        pytest.param({"commits": {"nodes": []}}, id="no-last-commit"),
        pytest.param({"commits": {"nodes": [None]}}, id="null-last-commit-node"),
        pytest.param({"commits": {"nodes": [{"commit": None}]}}, id="null-last-commit"),
        pytest.param({"commits": {"nodes": [{}]}}, id="last-commit-missing"),
        pytest.param({"commits": {"nodes": None}}, id="null-commit-nodes"),
        pytest.param({"commits": None}, id="null-commits"),
        pytest.param({"commits": _unknown_conclusion()}, id="unknown-conclusion"),
    ],
)
def test_unmappable_pull_is_none(overrides):
    assert parse_pull("12", _payload(**overrides)) is None


def _labels(**overrides):
    return {"totalCount": 2, "pageInfo": {"hasNextPage": False}, "nodes": [{"name": "risk"}, {"name": "hold"}]} | overrides


@pytest.mark.parametrize(
    "labels",
    [
        pytest.param(_labels(nodes=[{"name": "risk"}]), id="fewer-nodes-than-count"),
        pytest.param(_labels(totalCount=None), id="no-count"),
        pytest.param(_labels(nodes=[{"name": "risk"}, None]), id="null-node"),
        pytest.param(_labels(nodes=[{"name": "risk"}, {}]), id="node-without-name"),
        pytest.param(_labels(nodes=[{"name": "risk"}, {"name": None}]), id="null-name"),
        pytest.param(_labels(nodes=None), id="null-nodes"),
        pytest.param(_labels(pageInfo=None), id="null-page-info"),
        pytest.param(None, id="null-labels"),
    ],
)
def test_truncated_labels_are_none(labels):
    assert parse_pull("12", _payload(labels=labels)) is None


_MERGEABLE_NAMES = {True: "MERGEABLE", False: "CONFLICTING", None: "UNKNOWN"}


class BatchGh(FakeGh):
    def __init__(self):
        super().__init__("")
        self.broken: set[str] = set()
        self.nulls: set[str] = set()
        self.down: GhResult | None = None

    def __call__(self, argv, timeout):
        query = next((part for part in argv if part.startswith("query=")), "")
        if not query.endswith(f"fragment pull on PullRequest {{ {SNAPSHOT_FIELDS} }}"):
            return super().__call__(argv, timeout)
        self.calls.append(list(argv))
        if self.down is not None:
            return self.down
        aliases = re.findall(r"(p[0-9]+): pullRequest", query)
        repository = {alias: None if alias in self.nulls else self._node(alias[1:]) for alias in aliases}
        document = {"data": {"repository": repository}}
        if self.broken:
            document["errors"] = [{"type": "FORBIDDEN", "path": ["repository", alias]} for alias in sorted(self.broken)]
        return GhResult(1 if self.broken else 0, json.dumps(document), "")

    def _rest(self, endpoint):
        result = FakeGh.__call__(self, ["api", f"repos/acme/widgets/{endpoint}"], 1)
        self.calls.pop()
        return json.loads(result.stdout)

    def _node(self, number):
        pull = self._rest(f"pulls/{number}")
        sha = pull["head"]["sha"]
        labels = self._rest(f"issues/{number}/labels?per_page=100")
        comments = self._rest(f"issues/{number}/comments?per_page=100")
        runs = self._rest(f"commits/{sha}/check-runs?per_page=100")["check_runs"]
        statuses = self._rest(f"commits/{sha}/status?per_page=100").get("statuses", [])
        contexts = [
            {
                "__typename": "CheckRun", "databaseId": index + 1, "name": run["name"],
                "status": run["status"].upper(), "conclusion": run["conclusion"] and run["conclusion"].upper(),
                "startedAt": run.get("started_at"), "completedAt": run.get("completed_at"),
                "detailsUrl": run.get("details_url"), "title": None, "summary": None,
                "annotations": {"totalCount": (run.get("output") or {}).get("annotations_count", 0)},
                "checkSuite": {"databaseId": index + 100, "app": {"databaseId": index + 200}},
            }
            for index, run in enumerate(runs)
        ] + [
            {"__typename": "StatusContext", "context": status["context"],
             "state": status["state"].upper(), "createdAt": status["created_at"]}
            for status in statuses
        ]
        return {
            "number": pull["number"],
            "state": "MERGED" if pull["merged"] else pull["state"].upper(),
            "isDraft": pull["draft"], "updatedAt": pull["updated_at"],
            "title": pull["title"], "body": pull["body"] or "", "url": pull["html_url"],
            "headRefName": pull["head"]["ref"], "headRefOid": sha,
            "headRepository": (repo := pull["head"].get("repo")) and {"nameWithOwner": repo["full_name"]},
            "baseRefName": pull["base"]["ref"], "baseRefOid": pull["base"]["sha"],
            "mergeable": _MERGEABLE_NAMES[pull["mergeable"]],
            "mergeStateStatus": pull["mergeable_state"].upper(),
            "additions": pull["additions"], "deletions": pull["deletions"],
            "changedFiles": pull["changed_files"], "closedAt": pull["closed_at"],
            "commitCount": {"totalCount": pull["commits"]},
            "labels": {"totalCount": len(labels), "pageInfo": {"hasNextPage": False},
                       "nodes": [{"name": label["name"]} for label in labels]},
            "comments": {"totalCount": len(comments),
                         "nodes": [{"databaseId": c["id"], "updatedAt": c["updated_at"]} for c in comments]},
            "reviews": {"totalCount": 0},
            "commits": {"nodes": [{"commit": {"oid": sha, "statusCheckRollup": {"contexts": {
                "totalCount": len(contexts), "pageInfo": {"hasNextPage": False}, "nodes": contexts,
            }}}}]},
        }


def _batch_gh(**pull):
    gh = BatchGh()
    gh.pull = {
        "number": 12, "state": "open", "merged": False, "draft": False,
        "title": "Add snapshots", "body": "Fixes #4744", "html_url": "https://github.com/acme/widgets/pull/12",
        "head": {"ref": "feature", "sha": gh.head, "label": "acme:feature", "repo": {"full_name": "acme/widgets"}},
        "base": {"ref": "main", "sha": BASE, "label": "acme:main"},
        "mergeable": True, "mergeable_state": "clean",
        "additions": 95, "deletions": 3, "changed_files": 2, "commits": 4, "closed_at": None,
        "updated_at": "2026-12-11T12:03:00Z",
    } | pull
    gh.issues = [{"number": 12, "labels": [{"name": "risk"}, {"name": "hold"}]}]
    gh.comments = [{"id": 5, "updated_at": "2026-12-11T12:04:00Z", "body": "hi"}]
    return gh, GitHubReviewActions(gh)


def _graphql_calls(gh):
    return [call for call in gh.calls if "graphql" in call]


CLOSED_AT = "2026-12-11T13:00:00Z"


@pytest.mark.parametrize("pull", [
    pytest.param({}, id="open"),
    pytest.param({"state": "closed", "closed_at": CLOSED_AT}, id="closed"),
    pytest.param({"state": "closed", "merged": True, "closed_at": CLOSED_AT, "mergeable": None}, id="merged"),
    pytest.param({"draft": True, "mergeable_state": "draft", "body": None}, id="draft"),
    pytest.param({"mergeable": False, "mergeable_state": "dirty"}, id="conflicting"),
    pytest.param({"mergeable": None, "mergeable_state": "unknown"}, id="mergeable-unknown"),
])
def test_snapshot_round_trips_the_rest_pull(pull):
    gh, actions = _batch_gh(**pull)
    rest = gh._rest("pulls/12")

    snapshot = fetch_snapshots(actions, "acme/widgets", ["12"])["12"]

    expected = {key: rest[key] for key in PULL_KEYS}
    expected["head"] = {name: rest["head"][name] for name in ("ref", "sha", "repo")}
    expected["base"] = {"ref": rest["base"]["ref"], "sha": rest["base"]["sha"]}
    assert snapshot.pull == expected
    assert snapshot.labels == actions.pull_labels("acme/widgets", "12")
    assert snapshot.checks.head == gh.head


def test_120_numbers_take_two_graphql_calls():
    gh, actions = _batch_gh()
    numbers = [str(n) for n in range(1, 121)]

    snapshots = fetch_snapshots(actions, "acme/widgets", [*numbers, "7"])

    calls = _graphql_calls(gh)
    assert [len(re.findall(r"p[0-9]+: pullRequest", " ".join(call))) for call in calls] == [100, 20]
    assert list(snapshots) == numbers


def test_error_and_null_aliases_are_left_out():
    gh, actions = _batch_gh()
    gh.broken = {"p13"}
    gh.nulls = {"p14"}

    assert list(fetch_snapshots(actions, "acme/widgets", ["12", "13", "14"])) == ["12"]


@pytest.mark.parametrize("down", [
    pytest.param(GhResult(1, "", "HTTP 502"), id="http-502"),
    pytest.param(GhResult(0, json.dumps({"errors": [{"type": "RATE_LIMITED", "message": "slow down"}]}), ""),
                 id="rate-limited"),
])
def test_a_whole_query_failure_raises(down):
    gh, actions = _batch_gh()
    gh.down = down

    with pytest.raises(GitHubAdapterError):
        fetch_snapshots(actions, "acme/widgets", [str(n) for n in range(1, 121)])


def test_a_bad_number_raises_before_any_call():
    gh, actions = _batch_gh()

    with pytest.raises(GitHubAdapterError):
        fetch_snapshots(actions, "acme/widgets", ["12", "12) { x }"])
    assert gh.calls == []


def test_a_new_comment_changes_the_fingerprint_not_the_pull():
    gh, actions = _batch_gh()
    before = fetch_snapshots(actions, "acme/widgets", ["12"])["12"]
    gh.comments.append({"id": 6, "updated_at": "2026-12-11T12:05:00Z", "body": "again"})

    after = fetch_snapshots(actions, "acme/widgets", ["12"])["12"]

    assert after.fingerprint != before.fingerprint
    assert after.pull == before.pull


GADGETS = "acme/gadgets"
LINEAR_REF = TicketRef(GADGETS, "AUT-42", "linear", pr_number="22")


class GadgetsAsWidgets:
    def __init__(self, widgets: GitHub, gadgets: GitHub):
        self.widgets, self.gadgets = widgets, gadgets

    def __call__(self, argv, timeout):
        if not any(GADGETS in part or part == "name=gadgets" for part in argv):
            return self.widgets(argv, timeout)
        renamed = [part.replace(GADGETS, WIDGETS).replace("name=gadgets", "name=widgets") for part in argv]
        return self.gadgets(renamed, timeout)


def _linear_issue_transport(url, headers, body, timeout):
    issue = linear_issue()
    del issue["gitBranchName"]
    return HTTPResult(200, json.dumps({"data": {"issue": issue}}))


def _two_project_poller(widgets: GitHub, gadgets: GitHub, refs: tuple[TicketRef, ...]) -> Poller:
    poller = Poller(widgets)
    poller.refs = refs
    poller.source = LivePollSource(
        OrchConfig(
            poll_seconds=60,
            projects=(
                Project(WIDGETS, factory_ref="main"),
                Project(GADGETS, factory_ref="main", linear_project_ids=frozenset({"project-1"})),
            ),
            linear=LinearConfig("LINEAR_KEY"),
            trusted_logins={"grok-login": frozenset({"grok-bot"})},
            trusted_linear_users={"linear:user-1": frozenset({"grok-bot"})},
        ),
        environ={"LINEAR_KEY": "key"},
        gh_runner=GadgetsAsWidgets(widgets, gadgets),
        linear_transport=_linear_issue_transport,
        clock=lambda: poller.now,
        sleep=lambda seconds: None,
        deferral_sink=poller.deferrals.append,
    )
    return poller


def _cycle(poller: Poller, *githubs: GitHub) -> dict[str, TrackedTicket]:
    for github in githubs:
        github.calls.clear()
    return poller.cycle()


def test_tracked_reads_after_the_first_take_one_graphql_call_per_repo_linear_included():
    widgets = GitHub(*(Pull(number, head=sha * 40) for number, sha in ((12, "a"), (13, "b"), (14, "c"))))
    gadgets = GitHub(Pull(21, head="d" * 40), Pull(22, head="e" * 40))
    refs = (
        *(TicketRef(WIDGETS, number, "github") for number in ("12", "13", "14")),
        TicketRef(GADGETS, "21", "github"),
        LINEAR_REF,
    )
    poller = _two_project_poller(widgets, gadgets, refs)
    first = _cycle(poller, widgets, gadgets)
    gadgets.pulls["22"].check_runs[0]["status"] = "in_progress"
    gadgets.pulls["22"].check_runs[0]["conclusion"] = None
    gadgets.pulls["22"].labels = ["orch:state/reviewing"]

    second = _cycle(poller, widgets, gadgets)

    assert widgets.calls["probe", "-"] == gadgets.calls["probe", "-"] == 1
    assert [widgets.reads(number) for number in ("12", "13", "14")] == [SNAPSHOT_READ] * 3
    assert [gadgets.reads(number) for number in ("21", "22")] == [SNAPSHOT_READ] * 2
    assert first["AUT-42"].ci[first["AUT-42"].current_head].status == "success"
    assert second["AUT-42"].ci[second["AUT-42"].current_head].status == "pending"
    assert second["AUT-42"].labels == ("orch:state/reviewing",)
    assert poller.deferrals == []


def test_a_failed_chunk_of_linear_refs_alone_reads_rest_with_no_deferral():
    widgets = GitHub()
    gadgets = GitHub(Pull(22, head="e" * 40))
    poller = _two_project_poller(widgets, gadgets, (LINEAR_REF,))
    first = _cycle(poller, widgets, gadgets)
    gadgets.probe_down = True

    second = _cycle(poller, widgets, gadgets)

    assert gadgets.calls["probe", "-"] == 1
    assert gadgets.reads("22") == FULL_READ
    assert second["AUT-42"] == first["AUT-42"]
    assert poller.deferrals == []


def test_closed_refs_are_read_fresh_and_never_join_the_batch():
    widgets = GitHub()
    gadgets = GitHub(Pull(21, head="d" * 40), Pull(22, head="e" * 40))
    github_ref = TicketRef(GADGETS, "21", "github")
    poller = _two_project_poller(widgets, gadgets, (github_ref, LINEAR_REF))
    _cycle(poller, widgets, gadgets)
    poller.refs = tuple(replace(ref, closed=True) for ref in poller.refs)

    _cycle(poller, widgets, gadgets)

    assert gadgets.calls["probe", "-"] == 0
    assert [gadgets.reads(number) for number in ("21", "22")] == [FULL_READ] * 2


class TwoRepoGitHub(GitHub):
    def __init__(self, *pulls):
        super().__init__(*pulls)
        self.graphql = Counter()

    def __call__(self, argv, timeout):
        if "graphql" in argv:
            owner = next(arg.removeprefix("owner=") for arg in argv if arg.startswith("owner="))
            name = next(arg.removeprefix("name=") for arg in argv if arg.startswith("name="))
            self.graphql[f"{owner}/{name}"] += 1
        return super().__call__(
            [
                arg.replace("repos/acme/gadgets/", "repos/acme/widgets/").replace("name=gadgets", "name=widgets")
                for arg in argv
            ],
            timeout,
        )


def test_one_graphql_call_per_repo_and_no_rest_pull_check_status_or_label_reads():
    repos = {"acme/widgets": (12, 13, 14), "acme/gadgets": (20, 21)}
    refs = tuple(TicketRef(repo, str(n), "github") for repo, numbers in repos.items() for n in numbers)
    github = TwoRepoGitHub(*(Pull(n, head=f"{n:040x}") for numbers in repos.values() for n in numbers))
    source = LivePollSource(
        OrchConfig(poll_seconds=30, projects=tuple(Project(repo, factory_ref="main") for repo in repos)),
        gh_runner=github,
    )

    def cycle():
        source.begin_cycle()
        tickets = source.tracked_tickets(refs)
        source.end_cycle()
        return {(ticket.repo, ticket.ticket_id): ticket for ticket in tickets}

    cycle()
    for pull in github.pulls.values():
        add_comment(pull)
    github.calls.clear()
    github.graphql.clear()
    tickets = cycle()

    assert github.graphql == {"acme/widgets": 1, "acme/gadgets": 1}
    for ref in refs:
        assert github.reads(ref.ticket_id) == SNAPSHOT_READ
        assert [c.body for c in tickets[ref.repo, ref.ticket_id].comments] == ["first", "second"]


def test_120_tracked_prs_take_two_graphql_calls():
    github = GitHub(*(Pull(n, head=f"{n:040x}") for n in range(1, 121)))
    poller = Poller(github, *github.pulls)
    poller.cycle()
    for pull in github.pulls.values():
        add_comment(pull)

    tickets = poller.cycle()

    assert github.calls["probe", "-"] == 2
    assert len(tickets) == 120
    for number in github.pulls:
        assert github.reads(number) == SNAPSHOT_READ
        assert tickets[number].comments[-1].body == "second"


class OddGitHub(GitHub):
    def __init__(self, *pulls):
        super().__init__(*pulls)
        self.down: GhResult | None = None
        self.tweaks: dict[str, Callable[[dict], None]] = {}

    def _probe(self, call):
        result = super()._probe(call)
        if self.down is not None:
            return self.down
        if not self.tweaks:
            return result
        document = json.loads(result.stdout)
        for number, tweak in self.tweaks.items():
            tweak(document["data"]["repository"][f"p{number}"])
        return GhResult(result.returncode, json.dumps(document), result.stderr)


def _warm_poller():
    github = OddGitHub(Pull(12, head="a" * 40), Pull(13, head="b" * 40))
    poller = Poller(github, "12", "13")
    poller.cycle()
    poller.cycle()
    tickets = poller.cycle()
    assert set(tickets) == {"12", "13"}
    assert github.reads("12") == github.reads("13") == NO_READ
    return github, poller, tickets


@pytest.mark.parametrize("failure", ["whole-query", "rootless", "rate-limited"])
def test_a_failed_batch_reads_the_repo_in_full(failure):
    github, poller, before = _warm_poller()
    match failure:
        case "whole-query":
            github.probe_down = True
        case "rootless":
            github.errors = [{"type": "INTERNAL"}]
        case "rate-limited":
            github.down = GhResult(0, '{"errors":[{"type":"RATE_LIMITED","message":"API rate limit exceeded"}]}', "")

    assert poller.cycle() == before
    assert github.reads("12") == github.reads("13") == FULL_READ
    assert poller.deferrals == ["GitHub probe failed for acme/widgets, read in full x1"]


@pytest.mark.parametrize("failure", [
    "alias-error", "null", "truncated-labels", "truncated-contexts", "wrong-head", "unknown-enum",
])
def test_a_pr_the_batch_cannot_map_reads_in_full_alone(failure):
    github, poller, before = _warm_poller()
    match failure:
        case "alias-error":
            github.errors = [{"type": "INTERNAL", "path": ["repository", "p12", "body"]}]
        case "null":
            github.unprobed.add("12")
        case "truncated-labels":
            github.tweaks["12"] = lambda node: node["labels"]["pageInfo"].update(hasNextPage=True)
        case "truncated-contexts":
            github.pulls["12"].contexts_truncated = True
        case "wrong-head":
            github.tweaks["12"] = lambda node: node["commits"]["nodes"][0]["commit"].update(oid="0" * 40)
        case "unknown-enum":
            github.tweaks["12"] = lambda node: node.update(mergeStateStatus="NEW")

    for _ in range(2):
        assert poller.cycle() == before
        assert github.reads("12") == FULL_READ
        assert github.reads("13") == NO_READ
        assert poller.deferrals == []


@pytest.mark.parametrize("failure", ["repo", "pr"])
def test_a_snapshot_never_serves_a_later_cycle_whose_batch_fails(failure):
    pull = Pull(12, head="a" * 40)
    github = GitHub(pull)
    poller = Poller(github, "12")
    poller.cycle()
    add_comment(pull)
    before = poller.cycle()["12"]
    assert github.reads("12") == SNAPSHOT_READ
    assert before.current_head == "a" * 40

    push(pull)
    if failure == "repo":
        github.probe_down = True
    else:
        github.unprobed.add("12")
    after = poller.cycle()["12"]

    assert github.calls["probe", "-"] == 1
    assert after.current_head == "d" * 40
    assert set(after.ci) == {"d" * 40}
    assert github.reads("12") == FULL_READ
