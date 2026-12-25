from __future__ import annotations

import json
import logging
import subprocess
import traceback
from collections.abc import Callable
from dataclasses import dataclass, replace
from email.utils import formatdate
from pathlib import Path

import pytest

from lib import cli
from lib.commands import qa as qa_command
from lib.dispatch import ci_board
from lib.dispatch.cycle_clock import CycleClock
from lib.dispatch.schema import StateSchema
from lib.github_actions import GhResult, GitHubAdapterError
from lib.github_http import GitHubHttp
from lib.poll_source import (
    SECONDARY_BACKOFF_SECONDS,
    GhCacheExpiries,
    LivePollSource,
    RateWindow,
    RetryablePollSourceError,
    _BudgetSpent,
)
from lib.queue import SQLiteJobQueue
from tests.test_github_actions import pr
from tests.test_github_http import (
    JSON,
    SENTINEL,
    FakeGh,
    Reply,
    Server,
    client,
    refused,
    server,
    unresolvable,
)
from tests.test_live_poll import TOKEN_SENTINEL, _reads_app_world, config

WALL = 1_800_000_000.0
MONO = 1_000.0
REPO = "acme/widgets"
SHA = "b" * 40
PULL = "repos/acme/widgets/pulls/12"
PULL_BODY = json.dumps({"head": {"sha": SHA}})
RUNNERS = "repos/acme/widgets/actions/runners?per_page=100"
RESET = int(WALL + 900)
RATE = json.dumps({"resources": {"core": {"limit": 5000, "remaining": 4000, "reset": RESET}}})
UNRESOLVED = "error connecting to api.github.com\ncheck your internet connection or https://githubstatus.com\n"
REASONS = {401: "Unauthorized", 403: "Forbidden", 404: "Not Found", 422: "Unprocessable Entity",
           429: "Too Many Requests", 500: "Internal Server Error", 502: "Bad Gateway"}

class Forks:
    def __init__(self, prints: Callable[[list[str], float], GhResult] = lambda argv, timeout: GhResult(0, "{}", "")):
        self.prints = prints
        self.calls: list[list[str]] = []
        self.timeouts: list[float] = []

    def __call__(self, argv, timeout: float) -> GhResult:
        self.calls.append(list(argv))
        self.timeouts.append(timeout)
        return self.prints(list(argv), timeout)


def poller(
    gh_runner: Callable[..., GhResult],
    http: GitHubHttp | None,
    *,
    source_config=None,
    environ=None,
    timeout: float = 5.0,
    gh_cache: GhCacheExpiries | None = None,
    wall: Callable[[], float] = lambda: WALL,
    clock: Callable[[], float] = lambda: MONO,
) -> tuple[LivePollSource, list[str]]:
    source = LivePollSource(
        source_config or config(),
        environ={} if environ is None else environ,
        gh_runner=gh_runner,
        clock=clock,
        wall=wall,
        sleep=lambda seconds: None,
        gh_call_timeout_seconds=timeout,
        gh_cache=gh_cache,
        github_http=http,
    )
    lines: list[str] = []
    source.warning_sink = lines.append
    source.cycle_clock = CycleClock(wall=wall, monotonic=lambda: MONO)
    source.cycle_clock.start()
    return source, lines


def calls_line(source: LivePollSource) -> str:
    return source.cycle_clock.end().partition("; github ")[2]


def test_rest_reads_and_the_rate_probe_are_served_without_forking_gh(server: Server) -> None:
    server.script(f"/{PULL}", Reply(body=PULL_BODY))
    server.script("/rate_limit", Reply(body=RATE))
    forks = Forks()
    source, _ = poller(forks, client(server.port))

    assert json.loads(source._gh_call(PULL)) == {"head": {"sha": SHA}}
    assert source.github.pull_head(REPO, "12") == SHA
    source._probe_rate_window(None)

    assert server.paths() == [f"/{PULL}", f"/{PULL}", "/rate_limit"]
    assert source._rate_windows == {None: RateWindow(5000, 4000, RESET)}
    assert forks.calls == []


def test_a_read_without_include_sets_the_end_lines_core_from_githubs_headers(server: Server) -> None:
    rate = (("X-RateLimit-Limit", "5000"), ("X-RateLimit-Remaining", "4321"), ("X-RateLimit-Reset", str(RESET)))
    server.script(f"/{PULL}", Reply(body=PULL_BODY, headers=(("Content-Type", JSON), *rate)))
    source, _ = poller(Forks(), client(server.port))

    assert source.github.pull_head(REPO, "12") == SHA

    assert source.cycle_clock.end().endswith("; core 4321/5000 resets 15m")


def test_an_unchanged_main_ci_read_sends_its_etag_and_is_not_billed(server: Server) -> None:
    runs = "/repos/acme/widgets/actions/runs?branch=main&event=push&status=completed&per_page=100&page=1"
    jobs = "/repos/acme/widgets/actions/runs/7/jobs?filter=latest&per_page=100&page=1"
    run = {"id": 7, "workflow_id": 1, "head_sha": SHA, "conclusion": "failure", "run_attempt": 1,
           "updated_at": "2026-12-25T00:00:00Z"}
    server.script(
        runs,
        Reply(body=json.dumps({"workflow_runs": [run]}), headers=(("Content-Type", JSON), ("ETag", 'W/"a"'))),
        Reply(status=304),
    )
    server.script(jobs, Reply(body=json.dumps({"jobs": [{"id": 71, "name": "test", "conclusion": "failure"}]})))
    source, _ = poller(Forks(), client(server.port))

    first = source.github.base_checks(REPO, "main")
    source.cycle_clock.end()
    source.cycle_clock.start()
    second = source.github.base_checks(REPO, "main")

    assert first == second and first["test"].conclusion == "failure"
    assert server.paths() == [runs, jobs, runs]
    assert server.header(2, "If-None-Match") == ['W/"a"']
    assert source.cycle_clock.billed_calls == 0


def test_a_graphql_quota_leaves_the_core_quota_alone(server: Server) -> None:
    rate = (("X-RateLimit-Limit", "5000"), ("X-RateLimit-Reset", str(RESET)))
    core = (("Content-Type", JSON), ("X-RateLimit-Resource", "core"), ("X-RateLimit-Remaining", "3999"), *rate)
    graphql = (("Content-Type", JSON), ("X-RateLimit-Resource", "graphql"), ("X-RateLimit-Remaining", "40"), *rate)
    server.script(f"/{PULL}", Reply(body=PULL_BODY, headers=core))
    server.script("/graphql", Reply(body='{"data":{"repository":{"p12":{"state":"OPEN"}}}}', headers=graphql))
    source, _ = poller(Forks(), client(server.port))

    source._gh_call(PULL)
    assert source.github.pull_states(REPO, ["12"]) == {"12": "OPEN"}
    assert json.loads(source._gh_call(PULL, fresh=True)) == {"head": {"sha": SHA}}

    assert server.paths() == [f"/{PULL}", "/graphql", f"/{PULL}"]
    assert source.cycle_clock.end().endswith("; core 3999/5000 resets 15m")


def refused_after(now: list[float], seconds: float):
    def connect(timeout: float):
        now[0] += seconds
        raise ConnectionRefusedError
    return connect


def test_a_failed_http_attempt_leaves_the_gh_fork_only_the_rest_of_the_read_timeout(server: Server) -> None:
    now = [MONO]
    forks = Forks()
    source, _ = poller(forks, client(server.port, connect=refused_after(now, 0.4)), timeout=0.6, clock=lambda: now[0])

    source._gh_call(PULL)

    assert forks.timeouts == [pytest.approx(0.2)]


def test_a_failed_http_attempt_and_a_gh_fork_cannot_outlast_the_tracked_read_budget(server: Server) -> None:
    now = [MONO]

    def slow_gh(argv: list[str], timeout: float) -> GhResult:
        now[0] += min(0.4, timeout)
        if timeout < 0.4:
            raise subprocess.TimeoutExpired(argv, timeout)
        return GhResult(0, PULL_BODY, "")

    forks = Forks(slow_gh)
    source, _ = poller(forks, client(server.port, connect=refused_after(now, 0.4)), clock=lambda: now[0])
    source._read_budget.deadline = MONO + 0.6

    with pytest.raises(_BudgetSpent):
        source._gh_call(PULL)
    assert forks.timeouts and max(forks.timeouts) <= 0.2 + 1e-9


def test_the_rate_probe_fork_gets_only_the_rest_of_the_read_timeout(server: Server) -> None:
    now = [MONO]
    forks = Forks(lambda argv, timeout: GhResult(0, RATE, ""))
    source, _ = poller(forks, client(server.port, connect=refused_after(now, 0.4)), timeout=0.6, clock=lambda: now[0])

    source._probe_rate_window(None)

    assert forks.timeouts == [pytest.approx(0.2)]
    assert source._rate_windows == {None: RateWindow(5000, 4000, RESET)}


def test_an_http_attempt_that_spends_the_whole_timeout_forks_no_gh(server: Server) -> None:
    now = [MONO]
    forks = Forks()
    source, _ = poller(forks, client(server.port, connect=refused_after(now, 0.6)), timeout=0.6, clock=lambda: now[0])

    with pytest.raises(RetryablePollSourceError):
        source._gh_call(PULL)
    source._probe_rate_window(None)

    assert forks.calls == []


class _Built(Exception):
    pass


def test_the_poll_runtime_reads_over_http_and_the_qa_runtime_forks_gh(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database = tmp_path / "orch.db"
    orch = tmp_path / "orch.yml"
    orch.write_text(
        "poll_seconds: 60\n"
        "grok:\n  webhook_url_env: U\n  webhook_key_env: K\n"
        "trusted_logins:\n  grok-login: [grok-bot]\n"
        "projects:\n  - repo: acme/widgets\n    factory_ref: main\n",
        encoding="utf-8",
    )
    cli._runtime(database, orch, create=True)
    _, source = cli._runtime(database, orch, create=False)
    assert isinstance(source.github_http, GitHubHttp)
    source.close()

    built: list[LivePollSource] = []

    class Recording(LivePollSource):
        def __init__(self, *args, **kwargs) -> None:
            super().__init__(*args, **kwargs)
            built.append(self)
            raise _Built

    monkeypatch.setattr(qa_command, "LivePollSource", Recording)
    with pytest.raises(_Built):
        cli._qa_runtime(database, config())
    assert [qa_source.github_http for qa_source in built] == [None]


def test_a_repeat_read_revalidates_with_its_etag_and_counts_a_304(server: Server) -> None:
    server.script(
        f"/{PULL}",
        Reply(body=PULL_BODY, headers=(("Content-Type", JSON), ("ETag", '"p1"'))),
        Reply(304, "", (("ETag", '"p1"'),)),
    )
    source, _ = poller(Forks(), client(server.port))

    first = source._gh_call(PULL)
    second = source._gh_call(PULL)

    assert first == second == PULL_BODY
    assert [server.header(i, "If-None-Match") for i in range(2)] == [[], ['"p1"']]
    assert calls_line(source) == (
        "core 1 [GET pulls/<value> 1], free 1 (304 1, cached 0), graphql 0"
    )


def test_repeat_reads_whose_etag_changes_keep_one_cache_entry(server: Server) -> None:
    now = [MONO]
    server.script(
        f"/{PULL}", *(Reply(body=PULL_BODY, headers=(("Content-Type", JSON), ("ETag", f'"p{n}"'))) for n in range(8))
    )
    http = client(server.port, clock=lambda: now[0])
    source, _ = poller(Forks(), http, clock=lambda: now[0])

    for _ in range(8):
        assert source._gh_call(PULL) == PULL_BODY
        now[0] += 61

    assert server.header(7, "If-None-Match") == ['"p6"']
    assert len(http._cache) == 1


@pytest.mark.parametrize("date_age", [None, 0, 3600], ids=["no-date", "fresh-date", "old-date"])
def test_a_replay_from_the_in_memory_cache_counts_cached_and_a_fresh_read_billed(
    server: Server, date_age: int | None
) -> None:
    dated = () if date_age is None else (("Date", formatdate(WALL - date_age, usegmt=True)),)
    server.script(f"/{PULL}", Reply(body=PULL_BODY, headers=(("Content-Type", JSON), *dated)))
    source, _ = poller(Forks(), client(server.port, clock=lambda: 0.0))

    assert source._gh_call(PULL) == source._gh_call(PULL) == PULL_BODY

    assert server.paths() == [f"/{PULL}"]
    assert calls_line(source) == "core 1 [GET pulls/<value> 1], free 1 (304 0, cached 1), graphql 0"


def test_after_a_restart_a_fresh_http_read_is_billed_though_the_gh_cache_store_holds_it(
    server: Server, tmp_path: Path
) -> None:
    server.script(f"/{RUNNERS}", Reply(body='{"runners":[]}'))
    store = tmp_path / "gh-cache.db"
    now = [WALL]

    def restarted(http: GitHubHttp | None) -> str:
        source, _ = poller(Forks(lambda argv, timeout: GhResult(0, '{"runners":[]}', "")), http,
                           gh_cache=GhCacheExpiries(store), wall=lambda: now[0])
        source.github.list_runners(REPO)
        return calls_line(source)

    assert restarted(None) == "core 1 [GET actions/runners 1], free 0 (304 0, cached 0), graphql 0"
    now[0] += 30
    assert restarted(None) == "core 0, free 1 (304 0, cached 1), graphql 0"
    assert restarted(client(server.port)) == "core 1 [GET actions/runners 1], free 0 (304 0, cached 0), graphql 0"
    assert server.paths() == [f"/{RUNNERS}"]


LABELS = "repos/acme/widgets/issues/7/labels?per_page=100"


@pytest.mark.parametrize(
    ("actions", "read_over_http"),
    [(lambda source: source.review_actions_by_repo()[REPO], False), (lambda source: source.github, True)],
    ids=["review-actions", "poller-adapter"],
)
def test_writes_fork_gh_with_todays_argv(server: Server, actions, read_over_http: bool) -> None:
    labels = json.dumps([{"name": "orch:state/intake"}])
    server.script(f"/{LABELS}", Reply(body=labels))
    forks = Forks(lambda argv, timeout: GhResult(0, labels if argv[-1].endswith("?per_page=100") else "{}", ""))
    source, _ = poller(forks, client(server.port))

    actions(source).set_state(pr(repo=REPO, ticket_id="7"), "refused")

    gh = [*source.gh, "api"]
    read = [] if read_over_http else [[*gh, "--paginate", LABELS]]
    assert forks.calls == [
        *read,
        [*gh, "-X", "POST", "repos/acme/widgets/issues/7/labels", "-f", "labels[]=orch:state/refused"],
        [*gh, "-X", "DELETE", "repos/acme/widgets/issues/7/labels/orch%3Astate%2Fintake"],
    ]
    assert server.paths() == ([f"/{LABELS}"] if read_over_http else [])


GRAPHQL_STATES = json.dumps({"data": {"repository": {"p12": {"state": "OPEN"}}}})


@pytest.mark.parametrize(
    ("environ", "read", "printed", "forked"),
    [
        ({}, lambda s: s.github.failed_run_logs(REPO, "5"), "", ["run", "view", "5", "--repo", REPO, "--log-failed"]),
        ({"GH_HOST": "github.example.com"}, lambda s: s.github.pull_states(REPO, ["12"]), GRAPHQL_STATES,
         ["api", "-X", "POST", "graphql"]),
        ({"GH_HOST": "github.example.com"}, lambda s: s._gh_call(PULL), "{}",
         ["api", "--cache", "60s", "--include", PULL]),
        ({"HTTPS_PROXY": "http://proxy.example:3128"}, lambda s: s._gh_call(PULL), "{}",
         ["api", "--cache", "60s", "--include", PULL]),
    ],
    ids=["run-view-log-failed", "graphql-gh-host", "gh-host", "https-proxy"],
)
def test_reads_http_cannot_serve_fork_gh(server: Server, environ, read, printed: str, forked: list[str]) -> None:
    forks = Forks(lambda argv, timeout: GhResult(0, printed, ""))
    source, _ = poller(forks, client(server.port, environ=environ))

    read(source)

    assert len(forks.calls) == 1
    call = forks.calls[0]
    assert call[: len(source.gh) + len(forked)] == [*source.gh, *forked]
    assert server.requests == []


@dataclass(frozen=True)
class Case:
    reply: Reply | None
    forked: Callable[[list[str], float], GhResult]
    connect: Callable | None = None
    timeout: float = 5.0
    served: bool = True


def http_case(status: int, body: str, stderr: str, *headers: tuple[str, str], content_type: str = JSON) -> Case:
    sent = (("Content-Type", content_type), *headers)
    rate = {name.lower(): value for name, value in headers if name.lower().startswith("x-ratelimit-")} or None

    def prints(argv: list[str], timeout: float) -> GhResult:
        head = ""
        if "--include" in argv:
            lines = "".join(f"{name}: {value}\r\n" for name, value in sent)
            head = f"HTTP/2.0 {status} {REASONS[status]}\r\n{lines}\r\n"
        return GhResult(1, head + body, stderr, rate_headers=rate)

    return Case(Reply(status, body, sent), prints)


def gh_times_out(argv: list[str], timeout: float) -> GhResult:
    raise subprocess.TimeoutExpired(argv, timeout)


def gh_cannot_connect(argv: list[str], timeout: float) -> GhResult:
    return GhResult(1, "", UNRESOLVED)


CASES = {
    "401": http_case(401, '{"message":"Bad credentials"}', "gh: Bad credentials (HTTP 401)\n"),
    "403-primary": http_case(
        403, '{"message":"API rate limit exceeded for installation ID 1."}',
        "gh: API rate limit exceeded for installation ID 1. (HTTP 403)\n",
        ("X-Ratelimit-Limit", "5000"), ("X-Ratelimit-Remaining", "0"), ("X-Ratelimit-Reset", str(RESET)),
    ),
    "403-primary-unmetered": http_case(
        403, '{"message":"API rate limit exceeded for installation ID 1."}',
        "gh: API rate limit exceeded for installation ID 1. (HTTP 403)\n",
    ),
    "403-primary-remaining": http_case(
        403, '{"message":"API rate limit exceeded for installation ID 1."}',
        "gh: API rate limit exceeded for installation ID 1. (HTTP 403)\n",
        ("X-Ratelimit-Limit", "5000"), ("X-Ratelimit-Remaining", "12"), ("X-Ratelimit-Reset", str(RESET)),
    ),
    "403-secondary": http_case(
        403, '{"message":"You have exceeded a secondary rate limit. Please wait."}',
        "gh: You have exceeded a secondary rate limit. Please wait. (HTTP 403)\n",
    ),
    "404": http_case(404, '{"message":"Not Found"}', "gh: Not Found (HTTP 404)\n"),
    "422": http_case(
        422, '{"message":"Validation Failed","errors":[{"message":"bad label"}]}', "gh: Validation Failed (HTTP 422)\n"
    ),
    "429": http_case(429, '{"message":"Too many requests"}', "gh: Too many requests (HTTP 429)\n", ("Retry-After", "30")),
    "500": http_case(500, '{"message":"Server Error"}', "gh: Server Error (HTTP 500)\n"),
    "502": http_case(502, "<html>Bad Gateway</html>", "gh: HTTP 502\n", content_type="text/html"),
    "timeout": Case(Reply(body="x", trickle=True), gh_times_out, timeout=0.1),
    "unresolved": Case(None, gh_cannot_connect, connect=unresolvable),
    "refused": Case(None, gh_cannot_connect, connect=refused, served=False),
}


def test_the_parity_table_covers_each_403_rate_limit_shape() -> None:
    def shape(case: Case) -> tuple[str, bool] | None:
        if case.reply is None or case.reply.status != 403:
            return None
        body = str(case.reply.body)
        kind = "primary" if "API rate limit exceeded" in body else "secondary" if "secondary rate limit" in body else None
        return kind, ("X-Ratelimit-Remaining", "0") in case.reply.headers

    shapes = {shape(case) for case in CASES.values()}
    assert {("primary", True), ("primary", False)} <= shapes
    assert any(found is not None and found[0] == "secondary" for found in shapes)


READS = {
    "adapter": lambda source: source.github.pull_head(REPO, "12"),
    "gh-call": lambda source: source._gh_call(PULL),
}


def outcome(read, source: LivePollSource) -> tuple:
    try:
        return ("returned", read(source))
    except Exception as exc:
        source._record(REPO, "12", exc)
        if isinstance(exc, GitHubAdapterError):
            return (type(exc), str(exc), exc.http_status, exc.api_message, exc.rate_limited, exc.safe_detail)
        return (type(exc), str(exc))


def observed(read, source: LivePollSource, lines: list[str]) -> tuple:
    return (
        outcome(read, source),
        source._backoffs,
        source._rate_windows,
        lines,
        source._cycle_errors,
        source.cycle_clock.end(),
    )


def gh_prints(case: Case) -> Forks:
    return Forks(lambda argv, timeout: GhResult(0, RATE, "") if argv[-1] == "rate_limit" else case.forked(argv, timeout))


@pytest.mark.parametrize("read", READS.values(), ids=READS.keys())
@pytest.mark.parametrize("case", CASES.values(), ids=CASES.keys())
def test_a_failed_read_over_http_leaves_the_poller_as_gh_would(server: Server, case: Case, read) -> None:
    if case.reply is not None:
        server.script(f"/{PULL}", case.reply)
    server.script("/rate_limit", Reply(body=RATE))
    over_http = gh_prints(case)
    http, http_lines = poller(over_http, client(server.port, connect=case.connect), timeout=case.timeout)
    forked, forked_lines = poller(gh_prints(case), None, timeout=case.timeout)

    assert observed(read, http, http_lines) == observed(read, forked, forked_lines)
    assert bool([call for call in over_http.calls if "rate_limit" not in call]) is not case.served


@pytest.mark.parametrize("case", ["401", "403-primary", "404", "500", "timeout", "unresolved", "refused"])
@pytest.mark.parametrize(("repo", "token"), [(REPO, TOKEN_SENTINEL), ("other/repo", SENTINEL)], ids=["app", "login"])
def test_no_token_reaches_any_poller_output(
    server: Server, tmp_path: Path, caplog: pytest.LogCaptureFixture, case: str, repo: str, token: str
) -> None:
    caplog.set_level(logging.DEBUG)
    environ, token_root, _ = _reads_app_world(tmp_path)
    shape = CASES[case]
    pull = f"repos/{repo}/pulls/12"
    if shape.reply is not None:
        server.script(f"/{pull}", shape.reply)
    server.script("/rate_limit", Reply(body=RATE))
    http = client(server.port, FakeGh([SENTINEL]), token_root / "claude-bot", connect=shape.connect)
    results: list[GhResult | subprocess.TimeoutExpired | None] = []
    run = http.run

    def recorded(*args) -> GhResult | None:
        try:
            results.append(run(*args))
        except subprocess.TimeoutExpired as exc:
            results.append(exc)
            raise
        return results[-1]

    http.run = recorded
    errors: list[tuple[str, ...]] = []
    source, lines = poller(
        gh_prints(shape), http, source_config=replace(config(), poller_reads_app="claude-bot"),
        environ=environ, timeout=shape.timeout,
    )
    source.error_sink = lambda *error: errors.append(error)

    seen: list[str] = []
    for read in (lambda: source.github.pull_head(repo, "12"), lambda: source._gh_call(pull)):
        try:
            seen.append(repr(read()))
        except Exception as exc:
            source._record(repo, "12", exc)
            seen.append("".join(traceback.format_exception(exc)))

    if shape.reply is not None:
        assert f"token {token}" in server.header(0, "Authorization")
    told = "\n".join([repr(results), *seen, *lines, repr(errors), source.cycle_clock.end(), caplog.text])
    assert results
    assert SENTINEL not in told and TOKEN_SENTINEL not in told


def comment(n: int) -> dict:
    return {"id": n, "user": {"login": "alice"}, "body": f"c{n}", "created_at": f"2026-01-0{n}T00:00:00Z"}


COMMENTS = "repos/acme/widgets/issues/7/comments?per_page=100"
COMMENTS_2 = "repositories/9/issues/7/comments?per_page=100&page=2"
PAGE_1 = json.dumps([comment(1)])
PAGE_2 = json.dumps([comment(2)])
NEXT = ("Link", f'<https://api.github.com/{COMMENTS_2}>; rel="next", <https://api.github.com/{COMMENTS_2}>; rel="last"')
HTML = (("Content-Type", "text/html"),)
SECOND_PAGES = {
    "both-pages": (Reply(body=PAGE_2), GhResult(0, PAGE_1[:-1] + "," + PAGE_2[1:], "")),
    "404-mid-run": (Reply(404, '{"message":"Not Found"}'),
                    GhResult(1, PAGE_1[:-1] + '{"message":"Not Found"}', "gh: Not Found (HTTP 404)\n")),
    "502-mid-run": (Reply(502, "<html>Bad Gateway</html>", HTML),
                    GhResult(1, PAGE_1[:-1] + "<html>Bad Gateway</html>", "gh: HTTP 502\n")),
}


def answering(printed: GhResult) -> Forks:
    return Forks(lambda argv, timeout: GhResult(0, RATE, "") if argv[-1] == "rate_limit" else printed)


def parity(server: Server, read, printed: GhResult) -> Forks:
    server.script("/rate_limit", Reply(body=RATE))
    over_http = answering(printed)
    http, http_lines = poller(over_http, client(server.port))
    forked, forked_lines = poller(answering(printed), None)

    assert observed(read, http, http_lines) == observed(read, forked, forked_lines)
    return over_http


@pytest.mark.parametrize(("second", "printed"), SECOND_PAGES.values(), ids=SECOND_PAGES.keys())
def test_a_paginated_read_over_http_leaves_the_poller_as_gh_would(
    server: Server, second: Reply, printed: GhResult
) -> None:
    server.script(f"/{COMMENTS}", Reply(body=PAGE_1, headers=(("Content-Type", JSON), NEXT)))
    server.script(f"/{COMMENTS_2}", second)

    over_http = parity(server, lambda source: source.github.list_comments(REPO, "7"), printed)

    assert [call for call in over_http.calls if "rate_limit" not in call] == []
    assert [path for path in server.paths() if path != "/rate_limit"] == [f"/{COMMENTS}", f"/{COMMENTS_2}"]


def test_paginated_comments_arrive_over_http(server: Server) -> None:
    server.script(f"/{COMMENTS}", Reply(body=PAGE_1, headers=(("Content-Type", JSON), NEXT)))
    server.script(f"/{COMMENTS_2}", Reply(body=PAGE_2))
    source, _ = poller(Forks(), client(server.port))

    assert [found.id for found in source.github.list_comments(REPO, "7")] == ["1", "2"]


PARTIAL = json.dumps({
    "data": {"repository": {"p12": {"state": "OPEN"}, "p13": None}},
    "errors": [{"type": "NOT_FOUND", "path": ["repository", "p13"], "message": "Could not resolve p13."}],
})
FAILED = json.dumps({"errors": [{"type": "RATE_LIMITED", "message": "API rate limit exceeded"}]})
GRAPHQL_REPLIES = {
    "data": (GRAPHQL_STATES, GhResult(0, GRAPHQL_STATES, "")),
    "partial-data": (PARTIAL, GhResult(1, PARTIAL, "gh: Could not resolve p13.\n")),
    "errors-only": (FAILED, GhResult(1, FAILED, "gh: API rate limit exceeded\n")),
}


@pytest.mark.parametrize(("body", "printed"), GRAPHQL_REPLIES.values(), ids=GRAPHQL_REPLIES.keys())
def test_a_graphql_read_over_http_leaves_the_poller_as_gh_would(server: Server, body: str, printed: GhResult) -> None:
    server.script("/graphql", Reply(body=body))

    over_http = parity(server, lambda source: source.github.pull_states(REPO, ["12", "13"]), printed)

    assert [call for call in over_http.calls if "rate_limit" not in call] == []
    assert [sent for sent in server.bodies if sent[0] == "POST"] and server.paths()[0] == "/graphql"


def test_partial_graphql_data_over_http_still_yields_the_resolved_pulls(server: Server) -> None:
    server.script("/graphql", Reply(body=PARTIAL))
    source, _ = poller(Forks(), client(server.port))

    assert source.github.pull_states(REPO, ["12", "13"]) == {"12": "OPEN"}


def test_poller_reads_app_over_http_sends_login_token_for_list_runners_and_bills_login_window(
    server: Server, tmp_path: Path
) -> None:
    environ, token_root, _ = _reads_app_world(tmp_path)
    server.script(f"/{RUNNERS}", Reply(body='{"runners":[]}'))
    server.script(f"/{PULL}", Reply(body=PULL_BODY))
    forks = Forks()
    http = client(server.port, FakeGh([SENTINEL]), token_root / "claude-bot")
    source, _ = poller(
        forks,
        http,
        source_config=replace(config(), poller_reads_app="claude-bot"),
        environ=environ,
    )
    source._rate_windows[None] = RateWindow(5000, 4000, RESET)
    source._rate_windows["acme"] = RateWindow(5000, 3000, RESET)

    assert source.github.list_runners(REPO) == ()
    assert source._rate_windows == {
        None: RateWindow(5000, 3999, RESET),
        "acme": RateWindow(5000, 3000, RESET),
    }

    assert source.github.pull_head(REPO, "12") == SHA
    assert source._rate_windows == {
        None: RateWindow(5000, 3999, RESET),
        "acme": RateWindow(5000, 2999, RESET),
    }
    assert forks.calls == []
    assert server.paths() == [f"/{RUNNERS}", f"/{PULL}"]
    assert server.header(0, "Authorization") == [f"token {SENTINEL}"]
    assert server.header(1, "Authorization") == [f"token {TOKEN_SENTINEL}"]


ABUSE_BODY = json.dumps(
    {"message": "You have triggered an abuse detection mechanism. Please wait a few minutes before you try again."}
)


def _pool_db(tmp_path: Path, clock: Callable[[], float]) -> SQLiteJobQueue:
    db_path = tmp_path / "d.db"
    queue = SQLiteJobQueue(db_path, clock=clock)
    StateSchema(state_path=db_path, connect=queue.connect).initialize()
    return queue


def _pool_state(queue: SQLiteJobQueue) -> tuple[list[dict[str, object]], list[dict[str, object]]]:
    with queue.connect() as connection:
        reads = [
            dict(row)
            for row in connection.execute("SELECT repo, read_at, ok, error FROM ci_pool_reads ORDER BY repo")
        ]
        backoffs = [
            dict(row)
            for row in connection.execute("SELECT repo, retry_at, failures FROM ci_pool_backoff ORDER BY repo")
        ]
    return reads, backoffs


@pytest.mark.parametrize(
    ("headers", "body", "expected_backoff", "retry_at"),
    [
        ((("Retry-After", "1"),), ABUSE_BODY, 1001.0, 1030.0),
        ((("Retry-After", "1"),), '{"message":"Forbidden"}', 1001.0, 1030.0),
        (
            (("X-Ratelimit-Limit", "5000"), ("X-Ratelimit-Remaining", "0"), ("X-Ratelimit-Reset", "1010")),
            '{"message":"Forbidden"}',
            1015.0,
            1030.0,
        ),
        (
            (("X-Ratelimit-Remaining", "4999"),),
            ABUSE_BODY,
            1000.0 + SECONDARY_BACKOFF_SECONDS,
            1060.0,
        ),
    ],
    ids=[
        "abuse-retry-after",
        "generic-403-retry-after",
        "generic-403-remaining-zero",
        "abuse-without-retry-after",
    ],
)
def test_rate_limited_403_runner_reads_over_http_never_enter_permission_backoff(
    server: Server,
    tmp_path: Path,
    headers: tuple[tuple[str, str], ...],
    body: str,
    expected_backoff: float,
    retry_at: float,
) -> None:
    now = [1000.0]
    server.script(
        f"/{RUNNERS}",
        Reply(403, body, (("Content-Type", JSON), *headers)),
        Reply(200, '{"runners":[]}'),
    )
    forks = Forks()
    http = client(server.port, clock=lambda: now[0])
    source, _ = poller(forks, http, wall=lambda: now[0], clock=lambda: now[0])
    queue = _pool_db(tmp_path, lambda: now[0])
    logs: list[str] = []

    ci_board.read_pool(queue.connect, [REPO], source.github.list_runners, now[0], logs.append)

    reads, backoffs = _pool_state(queue)
    assert [path for path in server.paths() if path == f"/{RUNNERS}"] == [f"/{RUNNERS}"]
    assert forks.calls == []
    assert backoffs == []
    assert len(reads) == 1
    assert reads[0]["ok"] == 0
    assert "missing administration:read" not in str(reads[0]["error"])
    assert source._backoffs == {None: expected_backoff}

    now[0] = retry_at
    ci_board.read_pool(queue.connect, [REPO], source.github.list_runners, now[0], logs.append)

    reads, backoffs = _pool_state(queue)
    assert [path for path in server.paths() if path == f"/{RUNNERS}"] == [f"/{RUNNERS}", f"/{RUNNERS}"]
    assert backoffs == []
    assert reads == [{"repo": REPO, "read_at": retry_at, "ok": 1, "error": None}]


def test_permission_403_runner_read_over_http_records_missing_permission_and_backs_off(
    server: Server, tmp_path: Path
) -> None:
    now = [1000.0]
    server.script(
        f"/{RUNNERS}",
        Reply(
            403,
            '{"message":"Must have admin rights to Repository."}',
            (("Content-Type", JSON), ("X-Ratelimit-Remaining", "4999")),
        ),
    )
    forks = Forks()
    http = client(server.port, clock=lambda: now[0])
    source, _ = poller(forks, http, wall=lambda: now[0], clock=lambda: now[0])
    queue = _pool_db(tmp_path, lambda: now[0])
    logs: list[str] = []

    ci_board.read_pool(queue.connect, [REPO], source.github.list_runners, now[0], logs.append)

    reads, backoffs = _pool_state(queue)
    assert server.paths() == [f"/{RUNNERS}"]
    assert forks.calls == []
    assert source._backoffs == {}
    assert backoffs == [{"repo": REPO, "retry_at": 1900.0, "failures": 1}]
    assert reads == [
        {
            "repo": REPO,
            "read_at": 1000.0,
            "ok": 0,
            "error": (
                "HTTP 403: missing administration:read permission for actions/runners "
                "(Must have admin rights to Repository.)"
            ),
        }
    ]
