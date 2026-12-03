import base64
import json
import subprocess
import threading
from dataclasses import replace
from email.utils import formatdate
from typing import Literal

import pytest

from lib.dispatch.cycle_clock import CycleClock
from lib.dispatcher import TicketRef
from lib.github_actions import GhResult, GitHubAdapterError
from lib.poll_source import (
    BACKOFF_SECONDS,
    MAX_POLL_INTERVAL_SECONDS,
    RATE_PAUSE_REMAINING,
    LivePollSource,
    Pacing,
    PollSourceError,
    QuotaDeferred,
    RATE_RESET_GRACE_SECONDS,
    RateWindow,
    pace,
)
from tests.test_live_poll import FACTORY, FakeGh, config

WALL = 1_800_000_000.0
SHA = "a" * 40
CORE_NEARLY_FULL = {
    "X_RateLimit_Limit": 5000,
    "X_RateLimit_Remaining": 4655,
    "X_RateLimit_Reset": int(WALL + 2927),
}
FACTORY_BODY = json.dumps(
    {
        "encoding": "base64",
        "content": base64.b64encode(
            FACTORY.format(tickets="github", ship="merge").encode()
        ).decode(),
    }
)


def response(status: int, body: str = "{}", **headers: object) -> GhResult:
    reason = {200: "OK", 304: "Not Modified", 403: "Forbidden", 429: "Too Many Requests"}[status]
    lines = [f"HTTP/2.0 {status} {reason}"]
    lines += [f"{name.replace('_', '-')}: {value}" for name, value in headers.items()]
    stdout = "\r\n".join(lines) + "\r\n\r\n" + body
    if status == 200:
        return GhResult(0, stdout, "")
    if status == 304:
        return GhResult(1, stdout, "gh: HTTP 304")
    return GhResult(1, stdout, f"gh: API rate limit exceeded (HTTP {status})")


def limited(status: int = 403, **headers: object) -> GhResult:
    return response(
        status,
        '{"message": "API rate limit exceeded"}',
        **{"X-RateLimit-Limit": 5000, "X-RateLimit-Remaining": 0, **headers},
    )


def secondary(**headers: object) -> GhResult:
    return response(403, '{"message": "You have exceeded a secondary rate limit"}', **headers)


class Quota:
    def __init__(self) -> None:
        self.mono = 1_000.0
        self.wall = WALL
        self.factory: list[GhResult] = []
        self.checks: list[GhResult] = []
        self.probe: GhResult = GhResult(1, "", "gh: HTTP 500")
        self.calls: list[list[str]] = []
        self.lines: list[str] = []
        self.source = LivePollSource(
            config(),
            gh_runner=self.run,
            clock=lambda: self.mono,
            wall=lambda: self.wall,
            sleep=lambda seconds: None,
        )
        self.source.warning_sink = self.lines.append

    def run(self, argv, timeout):
        del timeout
        call = list(argv)
        self.calls.append(call)
        if "rate_limit" in call:
            return self.probe
        if any("/contents/factory.md" in part for part in call):
            return self.factory.pop(0)
        if any("/check-runs" in part for part in call):
            return self.checks.pop(0)
        if "graphql" in call:
            return GhResult(
                0,
                json.dumps({"data": {"repository": {"p7": {"state": "OPEN"}}}}),
                "",
            )
        return GhResult(0, "[]", "")

    def read_factory(self) -> None:
        self.source.factory_context(config().projects[0])

    def comments(self) -> None:
        self.source.github.list_comments("acme/widgets", "7")

    def reads(self) -> int:
        return sum("rate_limit" not in call for call in self.calls)

    def hit_limit(self, result: GhResult) -> None:
        self.factory.append(result)
        with pytest.raises(PollSourceError):
            self.read_factory()

    def hit_checks(self, result: GhResult) -> None:
        self.checks.append(result)
        with pytest.raises(GitHubAdapterError):
            self.source.github.ci_status("o/r", SHA)


@pytest.mark.parametrize("remaining", [0, RATE_PAUSE_REMAINING])
@pytest.mark.parametrize("status", [403, 429])
def test_rate_limit_pauses_every_read_until_the_reset_not_300s(status, remaining) -> None:
    quota = Quota()
    quota.hit_limit(
        limited(status, X_RateLimit_Remaining=remaining, X_RateLimit_Reset=int(WALL + 900))
    )
    reads = quota.reads()

    quota.mono += BACKOFF_SECONDS + 1
    with pytest.raises(QuotaDeferred):
        quota.comments()
    quota.mono = 1_000.0 + 900 + RATE_RESET_GRACE_SECONDS - 0.1
    with pytest.raises(QuotaDeferred):
        quota.comments()
    assert quota.reads() == reads

    quota.mono = 1_000.0 + 900 + RATE_RESET_GRACE_SECONDS
    quota.wall = WALL + 900 + RATE_RESET_GRACE_SECONDS
    quota.comments()
    assert quota.reads() == reads + 1


def test_wall_clock_jump_does_not_lift_the_pause() -> None:
    quota = Quota()
    quota.hit_limit(limited(X_RateLimit_Reset=int(WALL + 900)))

    quota.wall += 3600
    quota.mono += 10
    with pytest.raises(QuotaDeferred):
        quota.comments()


def test_retry_after_wins_over_the_reset_header() -> None:
    quota = Quota()
    quota.hit_limit(
        limited(X_RateLimit_Remaining=1000, X_RateLimit_Reset=int(WALL + 900), Retry_After=120)
    )

    quota.mono += 119
    with pytest.raises(QuotaDeferred):
        quota.comments()
    quota.mono += 1
    quota.comments()


def test_retry_after_on_a_secondary_403_with_core_nearly_full() -> None:
    quota = Quota()
    quota.hit_checks(secondary(**CORE_NEARLY_FULL, Retry_After=90))

    quota.mono += 89
    with pytest.raises(QuotaDeferred):
        quota.comments()
    quota.mono += 1
    quota.comments()
    assert quota.lines[0].endswith("(retry-after)")


@pytest.mark.parametrize("remaining", [0, RATE_PAUSE_REMAINING])
def test_retry_after_on_an_exhausted_core_wins_over_the_reset(remaining) -> None:
    quota = Quota()
    quota.hit_limit(
        limited(X_RateLimit_Remaining=remaining, X_RateLimit_Reset=int(WALL + 900), Retry_After=30)
    )

    assert "paused 0m30s" in quota.lines[0]
    assert quota.lines[0].endswith("(retry-after)")
    quota.mono += 29
    quota.wall += 29
    with pytest.raises(QuotaDeferred):
        quota.comments()
    quota.mono += 1
    quota.wall += 1
    assert quota.source.pacing(30.0, 1, 0.0).reason != "pause"
    quota.comments()


def test_fresh_headers_at_the_floor_after_a_retry_after_pause_until_the_reset() -> None:
    quota = Quota()
    quota.hit_limit(limited(X_RateLimit_Reset=int(WALL + 900), Retry_After=30))
    quota.mono += 30
    quota.wall += 30
    quota.factory.append(
        response(
            200,
            FACTORY_BODY,
            X_RateLimit_Limit=5000,
            X_RateLimit_Remaining=RATE_PAUSE_REMAINING,
            X_RateLimit_Reset=int(WALL + 900),
        )
    )
    quota.read_factory()

    with pytest.raises(QuotaDeferred, match="at the floor"):
        quota.comments()
    assert quota.source.pacing(30.0, 1, 0.0).reason == "pause"


def test_a_response_sent_before_a_retry_after_keeps_its_override() -> None:
    quota = Quota()
    sent, observed = threading.Event(), threading.Event()
    run = quota.run

    def held(argv, timeout):
        result = run(argv, timeout)
        if any("/contents/factory.md" in part for part in argv):
            sent.set()
            assert observed.wait(5), "the retry-after 403 was never processed"
        return result

    quota.source.gh_runner = held
    quota.factory.append(
        response(
            200,
            FACTORY_BODY,
            X_RateLimit_Limit=5000,
            X_RateLimit_Remaining=1,
            X_RateLimit_Reset=int(WALL + 900),
        )
    )
    stale = threading.Thread(target=quota.read_factory)
    stale.start()
    assert sent.wait(5), "the stale read never went out"
    quota.hit_checks(limited(X_RateLimit_Reset=int(WALL + 900), Retry_After=30))
    observed.set()
    stale.join(5)
    assert not stale.is_alive()

    quota.mono += 30
    quota.wall += 30
    quota.comments()


def test_secondary_403_with_core_nearly_full_resumes_within_minutes() -> None:
    quota = Quota()
    quota.hit_checks(secondary(**CORE_NEARLY_FULL))
    calls = len(quota.calls)

    quota.mono += 59
    quota.wall += 59
    with pytest.raises(QuotaDeferred):
        quota.comments()
    assert len(quota.calls) == calls
    quota.mono += 1
    quota.wall += 1
    quota.comments()
    assert len(quota.calls) == calls + 1

    assert len(quota.lines) == 1
    line = quota.lines[0]
    assert "core 4655/5000 left" in line
    assert "paused 1m00s" in line
    assert line.endswith("(secondary)")
    assert "(reset)" not in line


def test_repeated_secondary_hits_double_the_wait_up_to_the_cap() -> None:
    quota = Quota()

    def deferred_for() -> float:
        quota.hit_checks(secondary(**CORE_NEARLY_FULL))
        waited = 0.0
        while True:
            try:
                quota.comments()
            except QuotaDeferred:
                quota.mono += 1
                waited += 1
            else:
                return waited

    assert [deferred_for() for _ in range(5)] == [60, 120, 240, 300, 300]
    quota.mono += 300
    assert deferred_for() == 60


def test_secondary_403_without_rate_headers_backs_off_briefly() -> None:
    quota = Quota()
    quota.hit_checks(secondary())

    assert any("rate_limit" in call for call in quota.calls)
    quota.mono += 59
    with pytest.raises(QuotaDeferred):
        quota.comments()
    quota.mono += 1
    quota.comments()
    assert quota.lines[0].endswith("(secondary)")


def test_no_reset_header_and_no_probe_falls_back_to_300s() -> None:
    quota = Quota()
    quota.hit_limit(response(429, '{"message": "rate limited"}'))

    assert any("rate_limit" in call for call in quota.calls)
    quota.mono += BACKOFF_SECONDS - 1
    with pytest.raises(QuotaDeferred):
        quota.comments()
    quota.mono += 1
    quota.comments()


def test_probe_supplies_the_reset_when_the_response_has_none() -> None:
    quota = Quota()
    quota.probe = GhResult(
        0,
        json.dumps(
            {"resources": {"core": {"limit": 5000, "remaining": 0, "reset": int(WALL + 600)}}}
        ),
        "",
    )
    quota.hit_limit(response(429, '{"message": "rate limited"}'))

    quota.mono += 600 + RATE_RESET_GRACE_SECONDS - 1
    with pytest.raises(QuotaDeferred):
        quota.comments()
    quota.mono += 1
    quota.wall += 600 + RATE_RESET_GRACE_SECONDS
    quota.comments()
    assert "core 0/5000 left" in quota.lines[0]


def test_paused_adapter_read_never_reaches_the_runner() -> None:
    quota = Quota()
    quota.hit_limit(limited(X_RateLimit_Reset=int(WALL + 900)))
    calls = len(quota.calls)

    for _ in range(3):
        with pytest.raises(QuotaDeferred):
            quota.comments()

    assert len(quota.calls) == calls


def test_one_throttle_line_per_episode() -> None:
    quota = Quota()
    quota.hit_limit(limited(X_RateLimit_Reset=int(WALL + 900)))
    for _ in range(10):
        with pytest.raises(QuotaDeferred):
            quota.comments()
    quota.mono += 905
    quota.wall += 905
    quota.hit_limit(limited(X_RateLimit_Reset=int(quota.wall + 60)))

    assert len(quota.lines) == 1
    line = quota.lines[0]
    assert line.startswith("github throttle: HTTP 403 rate limit on GET contents/factory.md")
    assert "core 0/5000 left" in line
    assert "paused 15m05s" in line
    assert line.endswith("(reset)")

    quota.mono += 65
    quota.wall += 65
    quota.comments()
    quota.hit_limit(limited(X_RateLimit_Reset=int(quota.wall + 900)))
    assert len(quota.lines) == 2


def test_replayed_headers_do_not_overwrite_a_newer_window() -> None:
    quota = Quota()
    reset = int(WALL + 600)
    quota.factory.append(
        response(
            200,
            FACTORY_BODY,
            X_RateLimit_Limit=5000,
            X_RateLimit_Remaining=70,
            X_RateLimit_Reset=reset,
        )
    )
    quota.read_factory()
    quota.source.begin_cycle()
    quota.factory.append(
        response(
            200,
            FACTORY_BODY,
            X_RateLimit_Limit=5000,
            X_RateLimit_Remaining=4900,
            X_RateLimit_Reset=reset,
        )
    )
    quota.read_factory()
    quota.source.begin_cycle()
    quota.factory.append(
        response(
            200,
            FACTORY_BODY,
            X_RateLimit_Limit=5000,
            X_RateLimit_Remaining=4999,
            X_RateLimit_Reset=reset - 3600,
        )
    )
    quota.read_factory()
    quota.source.begin_cycle()

    quota.hit_limit(response(403, '{"message": "API rate limit exceeded"}'))

    assert "core 70/5000 left" in quota.lines[0]
    assert quota.lines[0].endswith("(secondary)")
    quota.mono += 59
    with pytest.raises(QuotaDeferred):
        quota.comments()
    quota.mono += 1
    quota.comments()


def test_replayed_headers_keep_an_exhausted_window_paused_until_the_reset() -> None:
    quota = Quota()
    reset = int(WALL + 600)
    quota.factory.append(
        response(
            200,
            FACTORY_BODY,
            X_RateLimit_Limit=5000,
            X_RateLimit_Remaining=4900,
            X_RateLimit_Reset=reset,
        )
    )
    quota.read_factory()
    quota.source.begin_cycle()
    quota.factory.append(
        response(
            200,
            FACTORY_BODY,
            X_RateLimit_Limit=5000,
            X_RateLimit_Remaining=4999,
            X_RateLimit_Reset=reset - 3600,
        )
    )
    quota.read_factory()
    quota.source.begin_cycle()

    quota.hit_limit(limited(X_RateLimit_Reset=reset))

    assert "core 0/5000 left" in quota.lines[0]
    assert quota.lines[0].endswith("(reset)")
    quota.mono += 600 + RATE_RESET_GRACE_SECONDS - 1
    with pytest.raises(QuotaDeferred):
        quota.comments()


def test_replayed_rate_limit_response_cannot_shorten_the_pause() -> None:
    quota = Quota()
    reset = int(WALL + 900)
    quota.factory.append(
        response(
            200,
            FACTORY_BODY,
            X_RateLimit_Limit=5000,
            X_RateLimit_Remaining=0,
            X_RateLimit_Reset=reset,
        )
    )
    quota.read_factory()
    quota.source.begin_cycle()

    quota.hit_limit(limited(429, X_RateLimit_Remaining=1, X_RateLimit_Reset=reset))

    quota.mono += BACKOFF_SECONDS
    with pytest.raises(QuotaDeferred):
        quota.comments()
    quota.mono = 1_000.0 + 900 + RATE_RESET_GRACE_SECONDS - 0.1
    with pytest.raises(QuotaDeferred):
        quota.comments()
    quota.mono = 1_000.0 + 900 + RATE_RESET_GRACE_SECONDS
    quota.wall = WALL + 900 + RATE_RESET_GRACE_SECONDS
    quota.comments()


def test_quota_pause_is_a_deferral_not_a_cycle_error() -> None:
    quota = Quota()
    deferrals: list[str] = []
    errors: list[tuple[str, str, str]] = []
    quota.source.deferral_sink = deferrals.append
    quota.source.error_sink = lambda *error: errors.append(error)
    quota.hit_limit(limited(X_RateLimit_Reset=int(WALL + 900)))
    quota.source.begin_cycle()
    errors.clear()

    assert quota.source.github_candidates("orch:state/") == ()
    quota.source.end_cycle()

    assert errors == []
    assert any("github quota" in line for line in deferrals)


def window(remaining: int, reset_in: float) -> RateWindow:
    return RateWindow(5000, remaining, WALL + reset_in)


@pytest.mark.parametrize(
    ("window", "billed", "expected"),
    [
        pytest.param(window(4000, 1800), 30, Pacing(30.0, False, "normal"), id="normal"),
        pytest.param(
            window(1500, 1800), 60, Pacing(1800 * 60 / 1450 - 5, False, "stretch"), id="stretch"
        ),
        pytest.param(
            window(900, 1800), 30, Pacing(1800 * 30 / 850 - 5, True, "shed"), id="shed"
        ),
        pytest.param(
            window(RATE_PAUSE_REMAINING, 1800), 30, Pacing(120.0, True, "pause"), id="pause"
        ),
        pytest.param(window(10, -1), 30, Pacing(30.0, False, "normal"), id="reset-past"),
        pytest.param(window(200, 3000), 200, Pacing(120.0, True, "shed"), id="clamp"),
        pytest.param(None, 30, Pacing(30.0, False, "normal"), id="no-window"),
    ],
)
def test_pace(window: RateWindow | None, billed: int, expected: Pacing) -> None:
    got = pace(window, WALL, 30.0, billed, 5.0)

    assert got.interval_seconds == pytest.approx(expected.interval_seconds)
    assert (got.shed_low_priority, got.reason) == (expected.shed_low_priority, expected.reason)
    assert 30.0 <= got.interval_seconds <= MAX_POLL_INTERVAL_SECONDS


def seen(quota: Quota, remaining: int, reset_in: float = 900, etag: str | None = None) -> None:
    headers: dict[str, object] = {
        "X_RateLimit_Limit": 5000,
        "X_RateLimit_Remaining": remaining,
        "X_RateLimit_Reset": int(WALL + reset_in),
    }
    if etag is not None:
        headers["ETag"] = etag
    quota.factory.append(response(200, FACTORY_BODY, **headers))
    quota.read_factory()


def test_reads_pause_at_the_floor_until_the_reset() -> None:
    quota = Quota()
    seen(quota, RATE_PAUSE_REMAINING)
    reads = quota.reads()

    for _ in range(3):
        with pytest.raises(QuotaDeferred):
            quota.comments()

    assert quota.reads() == reads
    assert len(quota.lines) == 1
    assert quota.lines[0].startswith(f"github throttle: core {RATE_PAUSE_REMAINING}/5000 left;")
    assert "paused 15m00s" in quota.lines[0]
    quota.wall += 900
    quota.comments()
    assert quota.reads() == reads + 1


def test_shedding_skips_low_priority_reads_and_keeps_tracked_reads() -> None:
    quota = Quota()
    seen(quota, 900)
    clock = CycleClock()
    quota.source.cycle_clock = clock
    clock.start()
    reads = quota.reads()

    with clock.phase("github-candidates"), pytest.raises(QuotaDeferred):
        quota.comments()
    assert quota.reads() == reads

    with clock.phase("tracked-read"):
        quota.comments()
    assert quota.reads() == reads + 1


def test_pacing_reads_the_live_window() -> None:
    quota = Quota()
    seen(quota, 1500, reset_in=1800)

    assert quota.source.pacing(30.0, 60, 5.0) == pace(window(1500, 1800), WALL, 30.0, 60, 5.0)


def test_reads_without_rate_headers_spend_the_recorded_quota() -> None:
    quota = Quota()
    seen(quota, RATE_PAUSE_REMAINING + 2)
    quota.comments()
    quota.comments()
    reads = quota.reads()

    with pytest.raises(QuotaDeferred, match=f"{RATE_PAUSE_REMAINING}/5000 left"):
        quota.comments()
    assert quota.reads() == reads
    assert quota.source.pacing(30.0, 2, 5.0).reason == "pause"


def test_writes_spend_the_recorded_quota() -> None:
    quota = Quota()
    seen(quota, RATE_PAUSE_REMAINING + 1)
    quota.source.github.post_issue_comment("acme/widgets", 7, "hello")

    with pytest.raises(QuotaDeferred):
        quota.comments()


def test_paginated_reads_spend_one_unit_per_page() -> None:
    quota = Quota()
    seen(quota, 1001)
    quota.source.gh_runner = lambda argv, timeout: GhResult(0, "[]\n[]", "")
    quota.comments()

    assert quota.source.pacing(30.0, 1, 0.0) == pace(window(999, 900), WALL, 30.0, 1, 0.0)


def test_spent_quota_returns_with_the_next_reset() -> None:
    quota = Quota()
    seen(quota, RATE_PAUSE_REMAINING + 1)
    quota.comments()
    quota.wall += 900

    quota.comments()
    assert quota.source.pacing(30.0, 1, 0.0) == Pacing(30.0, False, "normal")


def test_fresh_ticket_reads_stop_at_the_floor_when_only_some_responses_carry_headers() -> None:
    left = [RATE_PAUSE_REMAINING + 15]
    fake = FakeGh(FACTORY.format(tickets="github", ship="merge"))

    def run(argv, timeout):
        left[0] -= 1
        result = fake(argv, timeout)
        if "--include" not in argv:
            return result
        headers = (
            "HTTP/2.0 200 OK\r\nX-RateLimit-Limit: 5000\r\n"
            f"X-RateLimit-Remaining: {left[0]}\r\nX-RateLimit-Reset: {int(WALL + 900)}\r\n\r\n"
        )
        return GhResult(result.returncode, headers + result.stdout, result.stderr)

    source = LivePollSource(
        config(), environ={}, gh_runner=run, wall=lambda: WALL, clock=lambda: 1000.0
    )
    for number in ("7", "8", "9", "10"):
        try:
            source.fresh_ticket(TicketRef("acme/widgets", number, "github"))
        except QuotaDeferred:
            pass

    assert left[0] >= RATE_PAUSE_REMAINING
    assert source.pacing(30.0, 1, 0.0) == pace(window(left[0], 900), WALL, 30.0, 1, 0.0)


def test_fresh_200_report_supersedes_earlier_unbilled_connection_failure() -> None:
    quota = Quota()
    seen(quota, RATE_PAUSE_REMAINING + 2)
    quota.source.begin_cycle()
    quota.source.gh_runner = lambda argv, timeout: GhResult(
        1, "", "error connecting to api.github.com", replayed=False
    )
    with pytest.raises(GitHubAdapterError):
        quota.source.github.pull_head("acme/widgets", "7")

    quota.source.gh_runner = quota.run
    quota.wall += 61
    seen(quota, RATE_PAUSE_REMAINING + 1)

    assert quota.source.pacing(30.0, 1, 0.0) == pace(
        window(RATE_PAUSE_REMAINING + 1, 900), quota.wall, 30.0, 1, 0.0
    )
    quota.comments()


def test_fresh_304_report_supersedes_earlier_unbilled_connection_failure() -> None:
    quota = Quota()
    seen(quota, RATE_PAUSE_REMAINING + 2, etag='"v1"')
    quota.source.begin_cycle()
    quota.source.gh_runner = lambda argv, timeout: GhResult(
        1, "", "error connecting to api.github.com", replayed=False
    )
    with pytest.raises(GitHubAdapterError):
        quota.source.github.pull_head("acme/widgets", "7")

    quota.source.gh_runner = quota.run
    quota.wall += 61
    quota.factory.append(
        response(
            304,
            "",
            X_RateLimit_Limit=5000,
            X_RateLimit_Remaining=RATE_PAUSE_REMAINING + 2,
            X_RateLimit_Reset=int(WALL + 900),
        )
    )
    quota.read_factory()

    quota.comments()
    quota.comments()
    with pytest.raises(QuotaDeferred):
        quota.comments()


def test_fresh_report_after_failed_write_supersedes_unbilled_write_estimate() -> None:
    quota = Quota()
    seen(quota, RATE_PAUSE_REMAINING + 2)
    quota.source.begin_cycle()
    quota.source.gh_runner = lambda argv, timeout: GhResult(
        1, "", "error connecting to api.github.com", replayed=False
    )
    with pytest.raises(GitHubAdapterError):
        quota.source.github.post_issue_comment("acme/widgets", 7, "hello")

    quota.source.gh_runner = quota.run
    quota.wall += 61
    seen(quota, RATE_PAUSE_REMAINING + 1)

    quota.comments()


def test_fresh_rate_limit_probe_after_failed_write_supersedes_unbilled_write_estimate() -> None:
    quota = Quota()
    seen(quota, RATE_PAUSE_REMAINING + 2)
    quota.source.begin_cycle()
    quota.source.gh_runner = lambda argv, timeout: GhResult(
        1, "", "error connecting to api.github.com", replayed=False
    )
    with pytest.raises(GitHubAdapterError):
        quota.source.github.post_issue_comment("acme/widgets", 7, "hello")

    quota.source.gh_runner = quota.run
    quota.probe = GhResult(
        0,
        json.dumps(
            {
                "resources": {
                    "core": {
                        "limit": 5000,
                        "remaining": RATE_PAUSE_REMAINING + 2,
                        "reset": int(WALL + 900),
                    }
                }
            }
        ),
        "",
    )
    quota.source._probe_rate_window(None)

    quota.comments()
    quota.comments()
    with pytest.raises(QuotaDeferred):
        quota.comments()


def test_fresh_report_supersedes_prior_failure_while_charging_concurrent_headerless_read() -> None:
    quota = Quota()
    seen(quota, RATE_PAUSE_REMAINING + 3)
    quota.source.begin_cycle()
    quota.source.gh_runner = lambda argv, timeout: GhResult(
        1, "", "error connecting to api.github.com", replayed=False
    )
    with pytest.raises(GitHubAdapterError):
        quota.source.github.pull_head("acme/widgets", "7")

    quota.wall += 61
    quota.factory.append(
        response(
            200,
            FACTORY_BODY,
            X_RateLimit_Limit=5000,
            X_RateLimit_Remaining=RATE_PAUSE_REMAINING + 2,
            X_RateLimit_Reset=int(WALL + 900),
        )
    )

    report_sent = threading.Event()
    plain_sent = threading.Event()
    report_charged = threading.Event()
    report_observed = threading.Event()
    pull_json = json.dumps({"head": {"sha": SHA}})

    def racing_runner(argv, timeout):
        if any("/contents/factory.md" in part for part in argv):
            report_sent.set()
            assert plain_sent.wait(5), "headerless read was never sent"
            result = quota.run(argv, timeout)
            report_charged.set()
            return result
        if any("/pulls/8" in part for part in argv):
            plain_sent.set()
            assert report_charged.wait(5), "reporting read never reached the server"
            assert report_observed.wait(5), "reporting read never finished"
            return GhResult(0, pull_json, "")
        return quota.run(argv, timeout)

    quota.source.gh_runner = racing_runner
    errors: list[BaseException] = []

    def run_worker(fn) -> None:
        try:
            fn()
        except BaseException as exc:
            errors.append(exc)
            report_sent.set()
            plain_sent.set()
            report_charged.set()
            report_observed.set()

    report_thread = threading.Thread(target=run_worker, args=(quota.read_factory,))
    plain_thread = threading.Thread(
        target=run_worker, args=(lambda: quota.source.github.pull_head("acme/widgets", "8"),)
    )
    report_thread.start()
    assert report_sent.wait(5), "reporting read never started"
    plain_thread.start()
    report_thread.join(5)
    assert not report_thread.is_alive(), "reporting read hung"
    report_observed.set()
    plain_thread.join(5)
    assert not plain_thread.is_alive(), "headerless read hung"
    assert not errors, errors

    quota.source.gh_runner = quota.run
    quota.comments()
    with pytest.raises(QuotaDeferred):
        quota.comments()


def test_cycle_end_reports_core_after_304_matches_headerless_estimate() -> None:
    quota = Quota()
    clock = CycleClock(wall=lambda: quota.wall, monotonic=lambda: quota.mono)
    quota.source.cycle_clock = clock

    clock.start()
    quota.source.begin_cycle()
    seen(quota, 1200, reset_in=900, etag='"v1"')
    quota.comments()
    first_line = clock.end()
    assert first_line.endswith("; core 1199/5000 resets 15m"), first_line

    quota.wall += 61
    quota.mono += 61
    clock.start()
    quota.source.begin_cycle()
    quota.factory.append(
        response(
            304,
            "",
            X_RateLimit_Limit=5000,
            X_RateLimit_Remaining=1199,
            X_RateLimit_Reset=int(WALL + 900),
        )
    )
    quota.read_factory()
    second_line = clock.end()
    assert second_line.endswith("; core 1199/5000 resets 14m"), second_line


def test_cycle_end_reports_core_after_unchanged_304_in_next_cycle() -> None:
    quota = Quota()
    clock = CycleClock(wall=lambda: quota.wall, monotonic=lambda: quota.mono)
    quota.source.cycle_clock = clock

    clock.start()
    quota.source.begin_cycle()
    seen(quota, 1200, reset_in=900, etag='"v1"')
    first_line = clock.end()
    assert first_line.endswith("; core 1200/5000 resets 15m"), first_line

    quota.wall += 61
    quota.mono += 61
    clock.start()
    quota.source.begin_cycle()
    quota.factory.append(
        response(
            304,
            "",
            X_RateLimit_Limit=5000,
            X_RateLimit_Remaining=1200,
            X_RateLimit_Reset=int(WALL + 900),
        )
    )
    quota.read_factory()
    second_line = clock.end()
    assert second_line.endswith("; core 1200/5000 resets 14m"), second_line


def test_cycle_end_reports_core_after_unchanged_rate_limit_probe_in_next_cycle() -> None:
    quota = Quota()
    clock = CycleClock(wall=lambda: quota.wall, monotonic=lambda: quota.mono)
    quota.source.cycle_clock = clock

    clock.start()
    quota.source.begin_cycle()
    seen(quota, 1200, reset_in=900)
    first_line = clock.end()
    assert first_line.endswith("; core 1200/5000 resets 15m"), first_line

    quota.wall += 61
    quota.mono += 61
    clock.start()
    quota.source.begin_cycle()
    quota.probe = GhResult(
        0,
        json.dumps(
            {"resources": {"core": {"limit": 5000, "remaining": 1200, "reset": int(WALL + 900)}}}
        ),
        "",
    )
    quota.source._probe_rate_window(None)
    quota.source.github.pull_states("acme/widgets", ["7"])
    second_line = clock.end()
    assert second_line.endswith("; core 1200/5000 resets 14m"), second_line


def _overlap_after_external_call(
    *,
    report_kind: Literal["200", "304", "probe"] = "200",
    same_cycle: bool = False,
    concurrent_write: bool = False,
    headerless_sent_first: bool = False,
    headerless_finishes_first: bool = False,
) -> None:
    quota = Quota()
    reset = int(WALL + 900)
    remaining = RATE_PAUSE_REMAINING + (3 if report_kind == "200" else 2)
    seen(
        quota,
        remaining,
        reset_in=900,
        etag='"v1"' if report_kind == "304" else None,
    )

    remaining -= 1
    if not same_cycle:
        quota.wall += 61
        quota.source.begin_cycle()

    lock = threading.Lock()
    first_sent = threading.Event()
    second_sent = threading.Event()
    other_may_charge = threading.Event()
    report_observed = threading.Event()
    other_finished = threading.Event()
    pull_json = json.dumps({"head": {"sha": SHA}})

    def racing_runner(argv, timeout):
        nonlocal remaining
        del timeout
        if report_kind == "probe" and "rate_limit" in argv:
            if headerless_sent_first:
                second_sent.set()
            else:
                first_sent.set()
                assert second_sent.wait(5), "overlapping call was never sent"
            with lock:
                left = remaining
            other_may_charge.set()
            if headerless_finishes_first:
                assert other_finished.wait(5), "overlapping call never finished"
            return GhResult(
                0,
                json.dumps(
                    {"resources": {"core": {"limit": 5000, "remaining": left, "reset": reset}}}
                ),
                "",
            )
        if any("/contents/factory.md" in part for part in argv):
            if headerless_sent_first:
                second_sent.set()
            else:
                first_sent.set()
                assert second_sent.wait(5), "overlapping call was never sent"
            with lock:
                if report_kind == "200":
                    remaining -= 1
                left = remaining
            other_may_charge.set()
            if headerless_finishes_first:
                assert other_finished.wait(5), "overlapping call never finished"
            if report_kind == "304":
                return response(
                    304,
                    "",
                    X_RateLimit_Limit=5000,
                    X_RateLimit_Remaining=left,
                    X_RateLimit_Reset=reset,
                )
            return response(
                200,
                FACTORY_BODY,
                X_RateLimit_Limit=5000,
                X_RateLimit_Remaining=left,
                X_RateLimit_Reset=reset,
            )
        if any("/pulls/8" in part or "/issues/8/comments" in part for part in argv):
            if headerless_sent_first:
                first_sent.set()
                assert second_sent.wait(5), "reporting call was never sent"
            else:
                second_sent.set()
            assert other_may_charge.wait(5), "reporting call never reached the server"
            with lock:
                remaining -= 1
            if not headerless_finishes_first:
                assert report_observed.wait(5), "reporting call never finished"
            return GhResult(0, "{}" if concurrent_write else pull_json, "")
        if any("/pulls/9" in part for part in argv):
            with lock:
                remaining -= 1
            return GhResult(0, pull_json, "")
        raise AssertionError(f"unexpected argv {argv}")

    quota.source.gh_runner = racing_runner
    errors: list[BaseException] = []

    def run_worker(fn) -> None:
        try:
            fn()
        except BaseException as exc:
            errors.append(exc)
            first_sent.set()
            second_sent.set()
            other_may_charge.set()
            report_observed.set()
            other_finished.set()

    if report_kind == "probe":
        report_action = lambda: quota.source._probe_rate_window(None)
    elif same_cycle:
        other_project = replace(config().projects[0], repo="acme/other")
        report_action = lambda: quota.source.factory_context(other_project)
    else:
        report_action = quota.read_factory

    other_action = (
        (lambda: quota.source.github.post_issue_comment("acme/widgets", 8, "hello"))
        if concurrent_write
        else (lambda: quota.source.github.pull_head("acme/widgets", "8"))
    )
    report_thread = threading.Thread(target=run_worker, args=(report_action,))
    other_thread = threading.Thread(target=run_worker, args=(other_action,))
    first_thread, second_thread = (
        (other_thread, report_thread) if headerless_sent_first else (report_thread, other_thread)
    )
    first_thread.start()
    assert first_sent.wait(5), "first concurrent call never started"
    second_thread.start()
    if headerless_finishes_first:
        other_thread.join(5)
        assert not other_thread.is_alive(), "overlapping call hung"
        other_finished.set()
        report_thread.join(5)
        assert not report_thread.is_alive(), "reporting call hung"
    else:
        report_thread.join(5)
        assert not report_thread.is_alive(), "reporting call hung"
        report_observed.set()
        other_thread.join(5)
        assert not other_thread.is_alive(), "overlapping call hung"
    assert not errors, errors
    assert remaining == RATE_PAUSE_REMAINING

    with pytest.raises(QuotaDeferred):
        quota.source.github.pull_head("acme/widgets", "9")
    assert remaining == RATE_PAUSE_REMAINING


def test_stale_anchor_with_external_call_and_overlapping_headerless_read_defers_at_floor() -> None:
    _overlap_after_external_call()


def test_same_cycle_external_call_and_overlapping_headerless_read_defers_at_floor() -> None:
    _overlap_after_external_call(same_cycle=True)


def test_stale_anchor_304_with_external_call_and_overlapping_headerless_read_defers_at_floor() -> None:
    _overlap_after_external_call(report_kind="304")


def test_stale_anchor_probe_with_external_call_and_overlapping_headerless_read_defers_at_floor() -> None:
    _overlap_after_external_call(report_kind="probe")


def test_stale_anchor_with_external_call_and_overlapping_write_defers_at_floor() -> None:
    _overlap_after_external_call(concurrent_write=True)


def test_headerless_sent_before_reporting_read_with_external_call_defers_at_floor() -> None:
    _overlap_after_external_call(headerless_sent_first=True)


def test_headerless_finishing_before_reporting_read_with_external_call_defers_at_floor() -> None:
    _overlap_after_external_call(headerless_finishes_first=True)


def test_timed_out_reporting_read_preserves_overlapping_headerless_debit() -> None:
    quota = Quota()
    seen(quota, RATE_PAUSE_REMAINING + 2)
    other_project = replace(config().projects[0], repo="acme/other")

    report_sent = threading.Event()
    plain_finished = threading.Event()
    pull_json = json.dumps({"head": {"sha": SHA}})

    def runner(argv, timeout):
        if any("/contents/factory.md" in part for part in argv):
            report_sent.set()
            assert plain_finished.wait(5), "headerless read never finished"
            raise subprocess.TimeoutExpired(argv, timeout)
        if any("/pulls/8" in part for part in argv):
            return GhResult(0, pull_json, "")
        return quota.run(argv, timeout)

    quota.source.gh_runner = runner
    report_errors: list[BaseException] = []

    def run_report() -> None:
        try:
            quota.source.factory_context(other_project)
        except BaseException as exc:
            report_errors.append(exc)
            report_sent.set()

    report_thread = threading.Thread(target=run_report)
    report_thread.start()
    assert report_sent.wait(5), "reporting read never started"
    quota.source.github.pull_head("acme/widgets", "8")
    plain_finished.set()
    report_thread.join(5)
    assert not report_thread.is_alive(), "reporting read hung"
    assert len(report_errors) == 1 and isinstance(report_errors[0], PollSourceError)

    quota.source.gh_runner = quota.run
    quota.source.github.pull_states("acme/widgets", ["8"])
    quota.comments()
    with pytest.raises(QuotaDeferred):
        quota.comments()


def _cached_cli_response(
    argv: list[str],
    cache: dict[tuple[str, ...], tuple[float, GhResult]],
    now: float,
    key: tuple[str, ...],
    fetch,
) -> GhResult:
    if "--cache" in argv:
        hit = cache.get(key)
        if hit is not None and hit[0] > now:
            return hit[1]
    result = fetch()
    if "--cache" in argv:
        cache[key] = (now + 60.0, result)
    return result


def test_same_cycle_cli_cache_replay_preserves_headerless_debit_at_floor() -> None:
    wall = [WALL]
    server_remaining = [RATE_PAUSE_REMAINING + 3]
    reset = int(WALL + 900)
    cache: dict[tuple[str, ...], tuple[float, GhResult]] = {}
    pull_json = json.dumps({"head": {"sha": SHA}})

    def runner(argv, timeout):
        del timeout
        if any("/contents/factory.md" in part for part in argv):
            def fetch() -> GhResult:
                server_remaining[0] -= 1
                return response(
                    200,
                    FACTORY_BODY,
                    Date=formatdate(wall[0], usegmt=True),
                    X_RateLimit_Limit=5000,
                    X_RateLimit_Remaining=server_remaining[0],
                    X_RateLimit_Reset=reset,
                )

            return _cached_cli_response(argv, cache, wall[0], ("factory.md",), fetch)
        if any("/pulls/" in part for part in argv):
            server_remaining[0] -= 1
            return GhResult(0, pull_json, "")
        raise AssertionError(f"unexpected argv {argv}")

    source = LivePollSource(config(), gh_runner=runner, wall=lambda: wall[0], clock=lambda: 1000.0)
    source.factory_context(config().projects[0])
    source.github.pull_head("acme/widgets", "7")
    assert server_remaining[0] == RATE_PAUSE_REMAINING + 1

    wall[0] += 1
    source.factory_reads()
    assert server_remaining[0] == RATE_PAUSE_REMAINING + 1

    source.github.pull_head("acme/widgets", "8")
    assert server_remaining[0] == RATE_PAUSE_REMAINING
    with pytest.raises(QuotaDeferred):
        source.github.pull_head("acme/widgets", "9")
    assert server_remaining[0] == RATE_PAUSE_REMAINING


def test_same_cycle_cli_304_cache_replay_preserves_headerless_debit_at_floor() -> None:
    wall = [WALL]
    server_remaining = [RATE_PAUSE_REMAINING + 3]
    reset = int(WALL + 900)
    cache: dict[tuple[str, ...], tuple[float, GhResult]] = {}
    pull_json = json.dumps({"head": {"sha": SHA}})

    def runner(argv, timeout):
        del timeout
        if any("/contents/factory.md" in part for part in argv):
            def fetch() -> GhResult:
                if any(part.startswith("If-None-Match:") for part in argv):
                    return response(
                        304,
                        "",
                        Date=formatdate(wall[0], usegmt=True),
                        X_RateLimit_Limit=5000,
                        X_RateLimit_Remaining=server_remaining[0],
                        X_RateLimit_Reset=reset,
                    )
                server_remaining[0] -= 1
                return response(
                    200,
                    FACTORY_BODY,
                    Date=formatdate(wall[0], usegmt=True),
                    ETag='"v1"',
                    X_RateLimit_Limit=5000,
                    X_RateLimit_Remaining=server_remaining[0],
                    X_RateLimit_Reset=reset,
                )

            return _cached_cli_response(argv, cache, wall[0], ("factory.md",), fetch)
        if any("/pulls/" in part for part in argv):
            server_remaining[0] -= 1
            return GhResult(0, pull_json, "")
        raise AssertionError(f"unexpected argv {argv}")

    source = LivePollSource(config(), gh_runner=runner, wall=lambda: wall[0], clock=lambda: 1000.0)
    source.factory_context(config().projects[0])
    assert server_remaining[0] == RATE_PAUSE_REMAINING + 2

    wall[0] += 61
    source.begin_cycle()
    source.factory_context(config().projects[0])
    source.github.pull_head("acme/widgets", "7")
    assert server_remaining[0] == RATE_PAUSE_REMAINING + 1

    wall[0] += 1
    source.factory_reads()
    assert server_remaining[0] == RATE_PAUSE_REMAINING + 1

    source.github.pull_head("acme/widgets", "8")
    assert server_remaining[0] == RATE_PAUSE_REMAINING
    with pytest.raises(QuotaDeferred):
        source.github.pull_head("acme/widgets", "9")
    assert server_remaining[0] == RATE_PAUSE_REMAINING


def test_cli_cache_replay_under_clock_skew_preserves_headerless_debit_at_floor() -> None:
    wall = [WALL]
    server_remaining = [RATE_PAUSE_REMAINING + 3]
    reset = int(WALL + 900)
    cache: dict[tuple[str, ...], tuple[float, GhResult]] = {}
    pull_json = json.dumps({"head": {"sha": SHA}})

    def runner(argv, timeout):
        del timeout
        if any("/contents/factory.md" in part for part in argv):
            def fetch() -> GhResult:
                server_remaining[0] -= 1
                return response(
                    200,
                    FACTORY_BODY,
                    Date=formatdate(wall[0] + 5, usegmt=True),
                    X_RateLimit_Limit=5000,
                    X_RateLimit_Remaining=server_remaining[0],
                    X_RateLimit_Reset=reset,
                )

            return _cached_cli_response(argv, cache, wall[0], ("factory.md",), fetch)
        if any("/pulls/" in part for part in argv):
            server_remaining[0] -= 1
            return GhResult(0, pull_json, "")
        raise AssertionError(f"unexpected argv {argv}")

    source = LivePollSource(config(), gh_runner=runner, wall=lambda: wall[0], clock=lambda: 1000.0)
    source.factory_context(config().projects[0])
    source.github.pull_head("acme/widgets", "7")
    assert server_remaining[0] == RATE_PAUSE_REMAINING + 1

    wall[0] += 4
    source.factory_reads()
    assert server_remaining[0] == RATE_PAUSE_REMAINING + 1

    source.github.pull_head("acme/widgets", "8")
    assert server_remaining[0] == RATE_PAUSE_REMAINING
    with pytest.raises(QuotaDeferred):
        source.github.pull_head("acme/widgets", "9")
    assert server_remaining[0] == RATE_PAUSE_REMAINING


def test_list_runners_cli_cache_replay_preserves_headerless_debit_at_floor() -> None:
    wall = [WALL]
    server_remaining = [RATE_PAUSE_REMAINING + 3]
    reset = int(WALL + 900)
    cache: dict[tuple[str, ...], tuple[float, GhResult]] = {}
    pull_json = json.dumps({"head": {"sha": SHA}})

    def runner(argv, timeout):
        del timeout
        if any("/actions/runners" in part for part in argv):
            def fetch() -> GhResult:
                server_remaining[0] -= 1
                return response(
                    200,
                    '{"runners": []}',
                    Date=formatdate(wall[0], usegmt=True),
                    X_RateLimit_Limit=5000,
                    X_RateLimit_Remaining=server_remaining[0],
                    X_RateLimit_Reset=reset,
                )

            return _cached_cli_response(argv, cache, wall[0], ("runners",), fetch)
        if any("/pulls/" in part for part in argv):
            server_remaining[0] -= 1
            return GhResult(0, pull_json, "")
        raise AssertionError(f"unexpected argv {argv}")

    source = LivePollSource(config(), gh_runner=runner, wall=lambda: wall[0], clock=lambda: 1000.0)
    source.github.list_runners("acme/widgets")
    source.github.pull_head("acme/widgets", "7")
    assert server_remaining[0] == RATE_PAUSE_REMAINING + 1

    wall[0] += 1
    source.github.list_runners("acme/widgets")
    assert server_remaining[0] == RATE_PAUSE_REMAINING + 1

    source.github.pull_head("acme/widgets", "8")
    assert server_remaining[0] == RATE_PAUSE_REMAINING
    with pytest.raises(QuotaDeferred):
        source.github.pull_head("acme/widgets", "9")
    assert server_remaining[0] == RATE_PAUSE_REMAINING


def test_external_warm_cli_cache_replay_with_equal_remaining_preserves_debit_at_floor() -> None:
    wall = [WALL]
    server_remaining = [RATE_PAUSE_REMAINING + 3]
    reset = int(WALL + 900)
    pull_json = json.dumps({"head": {"sha": SHA}})
    external_cached = response(
        200,
        FACTORY_BODY,
        Date=formatdate(WALL, usegmt=True),
        X_RateLimit_Limit=5000,
        X_RateLimit_Remaining=RATE_PAUSE_REMAINING + 2,
        X_RateLimit_Reset=reset,
    )

    def runner(argv, timeout):
        del timeout
        if any("acme/other/contents/factory.md" in part for part in argv):
            server_remaining[0] -= 1
            return response(
                200,
                FACTORY_BODY,
                Date=formatdate(wall[0], usegmt=True),
                X_RateLimit_Limit=5000,
                X_RateLimit_Remaining=server_remaining[0],
                X_RateLimit_Reset=reset,
            )
        if any("acme/widgets/contents/factory.md" in part for part in argv):
            return external_cached
        if any("/pulls/" in part for part in argv):
            server_remaining[0] -= 1
            return GhResult(0, pull_json, "")
        raise AssertionError(f"unexpected argv {argv}")

    source = LivePollSource(config(), gh_runner=runner, wall=lambda: wall[0], clock=lambda: 1000.0)
    other_project = replace(config().projects[0], repo="acme/other")
    source.factory_context(other_project)
    source.github.pull_head("acme/widgets", "7")
    assert server_remaining[0] == RATE_PAUSE_REMAINING + 1

    wall[0] += 1
    source.factory_context(config().projects[0])
    assert server_remaining[0] == RATE_PAUSE_REMAINING + 1

    source.github.pull_head("acme/widgets", "8")
    assert server_remaining[0] == RATE_PAUSE_REMAINING
    with pytest.raises(QuotaDeferred):
        source.github.pull_head("acme/widgets", "9")
    assert server_remaining[0] == RATE_PAUSE_REMAINING


def test_concurrent_same_key_cli_cache_replay_preserves_headerless_debit_at_floor() -> None:
    wall = [WALL]
    server_remaining = [RATE_PAUSE_REMAINING + 4]
    reset = int(WALL + 900)
    pull_json = json.dumps({"head": {"sha": SHA}})
    lock = threading.Lock()
    cached_reply: list[GhResult] = []
    first_cached = threading.Event()
    second_done = threading.Event()
    runner_calls = [0]

    def runner(argv, timeout):
        del timeout
        if any("/contents/factory.md" in part for part in argv):
            with lock:
                server_remaining[0] -= 1
                left = server_remaining[0]
            return response(
                200,
                FACTORY_BODY,
                Date=formatdate(wall[0], usegmt=True),
                X_RateLimit_Limit=5000,
                X_RateLimit_Remaining=left,
                X_RateLimit_Reset=reset,
            )
        if any("/actions/runners" in part for part in argv):
            with lock:
                runner_calls[0] += 1
                call_num = runner_calls[0]
            if call_num == 1:
                with lock:
                    server_remaining[0] -= 1
                    left = server_remaining[0]
                    reply = response(
                        200,
                        '{"runners": []}',
                        Date=formatdate(wall[0], usegmt=True),
                        X_RateLimit_Limit=5000,
                        X_RateLimit_Remaining=left,
                        X_RateLimit_Reset=reset,
                    )
                    cached_reply.append(reply)
                first_cached.set()
                assert second_done.wait(5), "second list_runners replay never finished"
                return reply
            assert first_cached.wait(5), "first list_runners never populated cache"
            return cached_reply[0]
        if any("/pulls/" in part for part in argv):
            with lock:
                server_remaining[0] -= 1
            return GhResult(0, pull_json, "")
        raise AssertionError(f"unexpected argv {argv}")

    source = LivePollSource(config(), gh_runner=runner, wall=lambda: wall[0], clock=lambda: 1000.0)
    source.factory_context(config().projects[0])
    assert server_remaining[0] == RATE_PAUSE_REMAINING + 3

    errors: list[BaseException] = []

    def run_first() -> None:
        try:
            source.github.list_runners("acme/widgets")
        except BaseException as exc:
            errors.append(exc)
            first_cached.set()

    first = threading.Thread(target=run_first)
    first.start()
    assert first_cached.wait(5), "first list_runners never hit server"

    source.github.pull_head("acme/widgets", "7")
    assert server_remaining[0] == RATE_PAUSE_REMAINING + 1

    wall[0] += 1
    source.github.list_runners("acme/widgets")
    second_done.set()
    first.join(5)
    assert not first.is_alive(), "first list_runners hung"
    assert not errors, errors
    assert server_remaining[0] == RATE_PAUSE_REMAINING + 1

    source.github.pull_head("acme/widgets", "8")
    assert server_remaining[0] == RATE_PAUSE_REMAINING
    with pytest.raises(QuotaDeferred):
        source.github.pull_head("acme/widgets", "9")
    assert server_remaining[0] == RATE_PAUSE_REMAINING
