from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from contextlib import closing
from dataclasses import replace
from email.message import Message
import errno
import hashlib
import io
import json
import logging
import os
from pathlib import Path
import socket
import sqlite3
import time
import traceback
from typing import Any
import urllib.error
import urllib.request

import pytest

from lib import qa_runners
from lib.machines_yml import MachinesConfig
from lib.qa_runners import cursor_cloud
from lib.qa_runners import (
    ActivityEntry, AgentInfo, Lane, LaunchError, LaunchFailed, Launched, RunnerOutage, UsageLimit, submission_uncertain,
)
from lib.qa_runners.cursor_cloud import (
    API_VERSION,
    DEFAULT_API_BASE,
    DEFAULT_KEY_ENV,
    DEFAULT_WORK_ROOT,
    KEY_ENV_VAR,
    RUNNER_NAME,
    WORK_ROOT_ENV,
    CursorCloudConfig,
    CursorCloudRunner,
    MeteredApiLaunchDisabled,
)
from tests.cursor_api_fake import (
    CursorApiFake,
    RECORDED_ENV_ID,
    RECORDED_INVALID_API_KEY_RESPONSE,
    RECORDED_UNKNOWN_ENV_RESPONSE,
)
from tests.test_qa_cloud import Lab, _Crash, _assignment_events, _enqueue_assigned, _set_backoff


from tests.loopback import port_of, reserved_port


def _make_runner(
    api_base: str,
    *,
    env: dict[str, str] | None = None,
    key_env: str = DEFAULT_KEY_ENV,
    timeout_seconds: float = 2.0,
    work_root: Path | None = None,
) -> CursorCloudRunner:
    config = CursorCloudConfig(
        api_base=api_base,
        key_env=key_env,
        timeout_seconds=timeout_seconds,
        **({"work_root": work_root} if work_root is not None else {}),
    )
    environ = {key_env: "test-cursor-key"} if env is None else env
    return CursorCloudRunner(config, environ=environ)


def test_cursor_cloud_is_registered() -> None:
    assert RUNNER_NAME in qa_runners.registered()
    assert isinstance(qa_runners.create(RUNNER_NAME), CursorCloudRunner)


def test_api_launch_permission_rejects_a_truthy_string() -> None:
    with pytest.raises(LaunchFailed, match="allow_new_api_launches"):
        CursorCloudRunner(allow_new_api_launches="false")


def test_ping_succeeds_and_returns_api_version() -> None:
    with CursorApiFake(expected_key="valid-key-123") as fake:
        runner = _make_runner(fake.base_url, env={DEFAULT_KEY_ENV: "valid-key-123"})
        assert runner.ping() == API_VERSION
        assert len(fake.requests) == 1
        req = fake.requests[0]
        assert req.method == "GET"
        assert req.path == "/v1/environments"
        assert req.header("Authorization") == "Bearer valid-key-123"
        assert req.header("Accept") == "application/json"


def test_config_from_env_reads_key_env_and_work_root_and_ignores_api_base() -> None:
    default_cfg = CursorCloudConfig.from_env({})
    assert default_cfg.api_base == DEFAULT_API_BASE
    assert default_cfg.key_env == DEFAULT_KEY_ENV
    assert default_cfg.work_root == DEFAULT_WORK_ROOT

    custom_cfg = CursorCloudConfig.from_env(
        {
            KEY_ENV_VAR: "CUSTOM_CURSOR_KEY",
            WORK_ROOT_ENV: "/tmp/custom-cursor-work",
            "ORCH_QA_CURSOR_API_BASE": "http://127.0.0.1:9999",
            "CURSOR_API_BASE": "https://evil.example.com",
            "API_BASE": "https://evil.example.com",
        }
    )
    assert custom_cfg.api_base == DEFAULT_API_BASE
    assert custom_cfg.key_env == "CUSTOM_CURSOR_KEY"
    assert custom_cfg.work_root == Path("/tmp/custom-cursor-work")


@pytest.mark.parametrize(
    ("raw_base", "expected"),
    [
        ("https://api.cursor.com/", "https://api.cursor.com"),
        ("https://api.cursor.com///", "https://api.cursor.com"),
        ("http://127.0.0.1:8080/", "http://127.0.0.1:8080"),
        ("http://localhost:8080/", "http://localhost:8080"),
        ("http://[::1]:8080/", "http://[::1]:8080"),
    ],
)
def test_config_accepts_valid_api_base_and_strips_trailing_slash(raw_base: str, expected: str) -> None:
    cfg = CursorCloudConfig(api_base=raw_base)
    assert cfg.api_base == expected


@pytest.mark.parametrize(
    "bad_base",
    [
        "http://api.cursor.com",
        "http://example.com:8080",
        "http://127.0.0.2:8080",
        "ftp://api.cursor.com",
        "file:///etc/passwd",
        "https://",
        "https://user:pass@api.cursor.com",
        "https://@api.cursor.com",
        "https://api.cursor.com?foo=bar",
        "https://api.cursor.com#frag",
        "https://api.cursor.com/path?x=1",
        "https://api.cursor.com\r\n",
        "https://api.cursor.com ",
        "https://api.cursor.com:notaport",
    ],
)
def test_config_rejects_invalid_api_base(bad_base: str) -> None:
    with pytest.raises(LaunchFailed):
        CursorCloudConfig(api_base=bad_base)


@pytest.mark.parametrize("bad_key_env", ["", "123_KEY", "BAD-KEY", "BAD KEY", "KEY\n"])
def test_config_rejects_invalid_key_env(bad_key_env: str) -> None:
    with pytest.raises(LaunchFailed):
        CursorCloudConfig(key_env=bad_key_env)


@pytest.mark.parametrize("bad_timeout", [0, -1.0, float("nan"), float("inf"), True, False])
def test_config_rejects_non_positive_timeout(bad_timeout: float) -> None:
    with pytest.raises(LaunchFailed):
        CursorCloudConfig(timeout_seconds=bad_timeout)
    with pytest.raises(LaunchFailed):
        CursorCloudConfig(launch_timeout_seconds=bad_timeout)


def test_ping_maps_429_to_usage_limit() -> None:
    with CursorApiFake() as fake:
        fake.queue_response(429, {"error": {"code": "rate_limited", "message": "Slow down"}})
        runner = _make_runner(fake.base_url)
        with pytest.raises(UsageLimit) as exc_info:
            runner.ping()
        assert isinstance(exc_info.value, LaunchError)


@pytest.mark.parametrize("status", [500, 502, 503])
def test_ping_maps_5xx_to_runner_outage(status: int) -> None:
    with CursorApiFake() as fake:
        fake.queue_response(status, {"error": {"code": "internal_error", "message": "Temporary failure"}})
        runner = _make_runner(fake.base_url)
        with pytest.raises(RunnerOutage) as exc_info:
            runner.ping()
        assert isinstance(exc_info.value, LaunchError)


@pytest.mark.parametrize(
    "body",
    [
        {"error": {"code": "limit", "message": "Monthly usage limit reached"}},
        {"error": {"code": "quota_exceeded", "message": "Workspace quota exhausted"}},
        {"code": "rate_limit", "message": "Please retry later"},
        {"error": {"code": "bad_request", "message": "Rate limit exceeded for account"}},
        "Too many requests for this organization",
    ],
)
def test_ping_maps_400_usage_messages_to_usage_limit(body: str | Mapping[str, Any]) -> None:
    with CursorApiFake() as fake:
        fake.queue_response(400, body)
        runner = _make_runner(fake.base_url)
        with pytest.raises(UsageLimit) as exc_info:
            runner.ping()
        assert isinstance(exc_info.value, LaunchError)


def test_ping_maps_closed_port_to_runner_outage() -> None:
    with reserved_port() as sock:
        runner = _make_runner(f"http://127.0.0.1:{port_of(sock)}")
        with pytest.raises(RunnerOutage) as exc_info:
            runner.ping()
        assert isinstance(exc_info.value, LaunchError)


def test_ping_maps_socket_timeout_to_runner_outage() -> None:
    with CursorApiFake() as fake:
        fake.queue_delay(5.0, status=200, body={"items": []})
        runner = _make_runner(fake.base_url, timeout_seconds=0.1)
        started = time.monotonic()
        with pytest.raises(RunnerOutage) as exc_info:
            runner.ping()
        elapsed = time.monotonic() - started
        assert isinstance(exc_info.value, LaunchError)
        assert elapsed < 2.0


def test_ping_maps_recorded_400_and_401_to_launch_failed() -> None:
    with CursorApiFake() as fake:
        fake.queue_response(400, RECORDED_UNKNOWN_ENV_RESPONSE)
        fake.queue_response(401, RECORDED_INVALID_API_KEY_RESPONSE)
        runner = _make_runner(fake.base_url)

        with pytest.raises(LaunchFailed) as first_exc:
            runner.ping()
        assert isinstance(first_exc.value, LaunchError)
        assert "validation_error" in str(first_exc.value)

        with pytest.raises(LaunchFailed) as second_exc:
            runner.ping()
        assert isinstance(second_exc.value, LaunchError)
        assert "Invalid User API Key" in str(second_exc.value)


@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
def test_ping_refuses_redirects_without_following(status: int) -> None:
    with CursorApiFake() as first, CursorApiFake() as second:
        first.queue_redirect(status, f"{second.base_url}/v1/environments")
        runner = _make_runner(first.base_url)
        with pytest.raises(LaunchFailed) as exc_info:
            runner.ping()
        assert isinstance(exc_info.value, LaunchError)
        assert len(first.requests) == 1
        assert second.requests == []


@pytest.mark.parametrize("body", ["<html>bad gateway</html>", "[]"])
def test_ping_rejects_malformed_or_non_object_json_response(body: str) -> None:
    with CursorApiFake() as fake:
        fake.queue_response(200, body)
        runner = _make_runner(fake.base_url)
        with pytest.raises(LaunchFailed) as exc_info:
            runner.ping()
        assert isinstance(exc_info.value, LaunchError)


def _capture_error(call: Callable[[], object]) -> LaunchError:
    try:
        call()
    except LaunchError as exc:
        return exc
    pytest.fail("expected the call to raise LaunchError")


def test_failed_call_leaks_no_key_or_authorization_header(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
) -> None:
    sentinel = "crsr-sentinel-secret-9f8e7d6c5b4a"
    caplog.set_level(logging.DEBUG)

    with CursorApiFake() as primary, CursorApiFake() as redirect_target:
        primary.queue_response(401, RECORDED_INVALID_API_KEY_RESPONSE)
        primary.queue_response(
            401,
            {
                "code": "unauthorized",
                "message": f"Rejected Authorization: Bearer {sentinel} for request",
            },
        )
        primary.queue_response(503, {"error": {"code": "unavailable", "message": "Backend down"}})
        primary.queue_response(429, {"error": {"code": "rate_limit", "message": "Limit hit"}})
        primary.queue_redirect(302, f"{redirect_target.base_url}/steal")
        primary.queue_redirect(307, f"{redirect_target.base_url}/steal-307")

        runner = _make_runner(primary.base_url, env={DEFAULT_KEY_ENV: sentinel}, work_root=tmp_path)
        with reserved_port() as closed_sock:
            closed_runner = _make_runner(
                f"http://127.0.0.1:{port_of(closed_sock)}", env={DEFAULT_KEY_ENV: sentinel},
            )

            primary.queue_response(
                401,
                {"code": "unauthorized", "message": f"Rejected Authorization: Bearer {sentinel}"},
            )
            primary.queue_redirect(302, f"{redirect_target.base_url}/steal-activity")
            primary.queue_response(
                400,
                {"error": {"code": "usage_limit_exceeded", "message": f"Rejected Authorization: Bearer {sentinel}"}},
            )

            scenarios: list[tuple[Callable[[], object], type[LaunchError]]] = [
                (runner.ping, LaunchFailed),
                (runner.ping, LaunchFailed),
                (runner.ping, RunnerOutage),
                (runner.ping, UsageLimit),
                (runner.ping, LaunchFailed),
                (runner.ping, LaunchFailed),
                (closed_runner.ping, RunnerOutage),
                (lambda: runner.activity("bc-1"), LaunchFailed),
                (lambda: runner.activity("bc-1"), LaunchFailed),
                (lambda: runner.launch(_lane()), UsageLimit),
            ]

            for call, expected_exc in scenarios:
                exc = _capture_error(call)
                assert isinstance(exc, expected_exc)
                captured = capsys.readouterr()
                surfaces = (
                    str(exc),
                    repr(exc),
                    "".join(traceback.format_exception(exc)),
                    caplog.text,
                    captured.out,
                    captured.err,
                )
                for surface in surfaces:
                    assert sentinel not in surface
                    assert "authorization" not in surface.lower()

            assert len(primary.requests) == 9
            for recorded in primary.requests:
                assert recorded.header("Authorization") == f"Bearer {sentinel}"
            assert redirect_target.requests == []


def test_key_is_read_at_call_time() -> None:
    key_first = "crsr-first-call-key-1111"
    key_second = "crsr-second-call-key-2222"
    env = {"MY_CURSOR_KEY": key_first}

    with CursorApiFake() as fake:
        runner = _make_runner(fake.base_url, env=env, key_env="MY_CURSOR_KEY")
        assert runner.ping() == API_VERSION

        env["MY_CURSOR_KEY"] = key_second
        assert runner.ping() == API_VERSION

        assert [req.header("Authorization") for req in fake.requests] == [
            f"Bearer {key_first}",
            f"Bearer {key_second}",
        ]

        for secret in (key_first, key_second):
            assert secret not in repr(runner.__dict__)
            assert secret not in repr(runner.config)

        del env["MY_CURSOR_KEY"]
        with pytest.raises(LaunchFailed) as missing_exc:
            runner.ping()
        assert "MY_CURSOR_KEY" in str(missing_exc.value)
        assert key_first not in str(missing_exc.value)
        assert key_second not in str(missing_exc.value)
        assert "authorization" not in str(missing_exc.value).lower()

        bad_secret = "crsr-injected\r\nX-Evil: 1"
        env["MY_CURSOR_KEY"] = bad_secret
        with pytest.raises(LaunchFailed) as invalid_exc:
            runner.ping()
        assert "MY_CURSOR_KEY" in str(invalid_exc.value)
        assert "crsr-injected" not in str(invalid_exc.value)
        assert "X-Evil" not in str(invalid_exc.value)


BRIEF = "Drive the PR live. SECRET-BRIEF-TEXT-7731"


def _lane(**overrides: Any) -> Lane:
    fields: dict[str, Any] = {
        "lane_id": "run-1:slice-1:1",
        "brief": BRIEF,
        "repo": "maxharris1/factory",
        "base_ref": "main",
        "environment_name": "factory",
        "model": "composer-2",
    }
    fields.update(overrides)
    return Lane(**fields)


def _launch_posts(fake: CursorApiFake) -> list[Any]:
    return [r for r in fake.requests if r.method == "POST" and r.path == "/v1/agents"]


def _worker_cursor(
    monkeypatch: pytest.MonkeyPatch, root: Path, fake: CursorApiFake, *,
    path: str = "host", key: str | None = DEFAULT_KEY_ENV, limited: bool = False,
) -> CursorCloudRunner:
    monkeypatch.setenv(WORK_ROOT_ENV, str(root))
    if key and key != DEFAULT_KEY_ENV:
        monkeypatch.setenv(KEY_ENV_VAR, key)
    else:
        monkeypatch.delenv(KEY_ENV_VAR, raising=False)
    if key:
        monkeypatch.setenv(key, "test-cursor-key")
    else:
        monkeypatch.delenv(DEFAULT_KEY_ENV, raising=False)

    def states(accounts: Sequence[str]) -> dict[str, qa_runners.AccountState]:
        return {name: qa_runners.AccountState(limited=limited, score=0 if limited else 1) for name in accounts}

    if path == "registry":
        runner = qa_runners.create(RUNNER_NAME, states)
    else:
        runner = qa_runners.create_for_host(RUNNER_NAME, MachinesConfig() if path == "host" else None, states)
    assert isinstance(runner, CursorCloudRunner)
    runner.config = replace(runner.config, api_base=fake.base_url)
    return runner


@pytest.mark.parametrize("path", ["host", "no-machines", "registry"])
@pytest.mark.parametrize("key", [DEFAULT_KEY_ENV, "CUSTOM_CURSOR_KEY", None])
@pytest.mark.parametrize("model", ["grok-4", "composer-2", None])
def test_worker_created_cursor_runner_refuses_new_api_launches_before_and_after_cap_reset(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, path: str, key: str | None, model: str | None,
) -> None:
    params = (("reasoning", "high"),) if model == "grok-4" else ()
    for limited in (True, False):
        with CursorApiFake() as fake:
            if limited:
                fake.queue_response(400, {"code": "usage_limit_exceeded"})
            runner = _worker_cursor(monkeypatch, tmp_path, fake, path=path, key=key, limited=limited)
            lane = _lane(lane_id=f"fresh-{limited}", model=model, model_params=params)
            for call, kind in (
                (lambda: runner.launch(lane), MeteredApiLaunchDisabled),
                (runner.ping, RunnerOutage),
                (lambda: runner.recover(lane), RunnerOutage),
            ):
                error = _capture_error(call)
                assert type(error) is kind
                assert [(r.method, r.path) for r in fake.requests] == []
                assert not submission_uncertain(error)
                reason = str(error)
                assert reason == cursor_cloud.METERED_API_LAUNCH_DISABLED_REASON
                assert 0 < len(reason) <= cursor_cloud._MAX_ERROR_DETAIL_CHARS
                assert "test-cursor-key" not in reason and "authorization" not in reason.lower()
                assert not cursor_cloud._USAGE_PATTERN.search(reason)
            assert not list((tmp_path / "lanes").glob("*.json"))


def test_disabled_cursor_launch_with_a_prior_personal_send_stays_uncertain(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    with CursorApiFake() as fake:
        runner = _worker_cursor(monkeypatch, tmp_path, fake)
        lane = _lane(lane_id="sent-by-personal-cli")
        owner = tmp_path / "personal" / "lanes" / hashlib.sha256(lane.lane_id.encode()).hexdigest()
        owner.parent.mkdir(parents=True)
        owner.write_text('{"personal": true}')
        for call in (lambda: runner.launch(lane), lambda: runner.recover(lane)):
            error = _capture_error(call)
            assert type(error) is RunnerOutage and submission_uncertain(error)
        assert fake.requests == []


@pytest.mark.parametrize("restart", ["launching", "running"])
def test_worker_created_cursor_runner_adopts_observes_and_stops_existing_attempt_across_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, restart: str,
) -> None:
    lab = Lab(tmp_path, lanes=1, runners=(RUNNER_NAME,))
    lab.silent.add((0, 1))
    lab.enqueue(ids=1, runner=RUNNER_NAME)
    with CursorApiFake(expected_key="test-cursor-key") as fake:
        legacy = _make_runner(fake.base_url, work_root=tmp_path)
        if restart == "launching":
            def crash_after_receipt(lane: Lane) -> Launched:
                legacy.launch(lane)
                raise _Crash()

            monkeypatch.setattr(lab.fakes[RUNNER_NAME], "launch", crash_after_receipt)
            with pytest.raises(_Crash):
                lab.tick()
        else:
            lab.worker.runners = {RUNNER_NAME: legacy}
            lab.tick()
        [(lane_id, called)] = lab.run.rows("SELECT lane_id, launch_called_at FROM qa_lanes WHERE state = ?", restart)
        assert len(_launch_posts(fake)) == 1
        marker = _lane_marker(tmp_path, lane_id)
        modified = marker.stat().st_mtime_ns
        fake.clear_requests()
        runner = _worker_cursor(monkeypatch, tmp_path, fake)
        adopted = runner.launch(_lane(lane_id=lane_id))
        assert adopted.adopted is True
        agent_id = adopted.agent_id
        assert fake.requests == [] and marker.stat().st_mtime_ns == modified

        lab.worker = lab.new_worker()
        lab.worker.runners = {RUNNER_NAME: runner}
        lab.run.now[0] += 1
        lab.tick()
        assert lab.run.rows("SELECT agent_id, launch_called_at FROM qa_lanes WHERE state = 'running'") == [
            (agent_id, called)
        ]
        lab.tick()
        assert any(r.path == f"/v1/agents/{agent_id}/runs/{fake.latest_run_id(agent_id)}" for r in fake.requests)
        assert runner.status(agent_id) == "running"
        assert runner.describe(agent_id) == AgentInfo(RECORDED_ENV_ID, API_VERSION)
        fake.set_conversation(agent_id, [_assistant("msg", "still running")])
        assert runner.activity(agent_id) == [ActivityEntry("msg", "assistant", "still running")]
        lab.run.now[0] += 300
        lab.tick()
        assert fake.cancel_statuses == [200] and runner.status(agent_id) == "ended"
        assert _launch_posts(fake) == []


@pytest.mark.parametrize("receipt", [
    '{"state":"submitting"}', "{", "personal", "wrong-lane", "mixed", "duplicate", "invalid-encoding",
])
def test_worker_created_cursor_runner_preserves_unresolved_send_without_new_attempt_or_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, receipt: str,
) -> None:
    lab = Lab(tmp_path, lanes=1, runners=(RUNNER_NAME, "claude-cloud"), gate="block")
    job = lab.enqueue(ids=1, runner=RUNNER_NAME)
    lab.fakes[RUNNER_NAME].launch_errors.append(_Crash())
    with pytest.raises(_Crash):
        lab.tick()
    [(lane_id,)] = lab.run.rows("SELECT lane_id FROM qa_lanes WHERE launch_called_at IS NOT NULL")
    marker = _lane_marker(tmp_path, lane_id)
    marker.parent.mkdir()
    # The same provider can issue a bc- ID and HTTPS URL to either transport.
    fields = {"agent_id": "bc-control", "url": "https://cursor.com/agents/bc-control"}
    raw = {
        "personal": json.dumps({"binding": {"lane_id": lane_id, "account": "personal"},
                                "state": "launched", **fields}).encode(),
        "wrong-lane": json.dumps({"lane_id": "other", **fields}).encode(),
        "mixed": json.dumps({"lane_id": lane_id, "state": "submitting", **fields}).encode(),
        "duplicate": ('{"lane_id":"other",' + json.dumps({"lane_id": lane_id, **fields})[1:]).encode(),
        "invalid-encoding": bytes([255]),
    }.get(receipt, receipt.encode())
    marker.write_bytes(raw)
    with CursorApiFake() as fake:
        runner = _worker_cursor(monkeypatch, tmp_path, fake)
        with pytest.raises(RunnerOutage) as caught:
            runner.launch(_lane(lane_id=lane_id))
        assert submission_uncertain(caught.value)
        lab.worker = lab.new_worker()
        lab.worker.runners = {**lab.fakes, RUNNER_NAME: runner}
        lab.tick(3)
        assert fake.requests == [] and marker.read_bytes() == raw
    assert lab.run.rows("SELECT runner, attempt, state, reason FROM qa_lanes") == [
        (RUNNER_NAME, 1, "gap", "launch-unresolved:RunnerOutage")
    ]
    assert not lab.fakes["claude-cloud"].launched and not _assignment_events(lab, job, "qa-runner-moved")
    assert lab.header()["result"] == "BLOCKED" and "PASS" not in lab.only_comment()


@pytest.mark.parametrize("assigned", [False, True])
def test_worker_fresh_cursor_lanes_use_approved_alternative(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, assigned: bool,
) -> None:
    order = (RUNNER_NAME, "claude-cloud")
    lab = Lab(tmp_path, lanes=1, runners=order, shares_usage_with=dict.fromkeys(order, "shared"))
    lab.silent.add((0, 1))
    jobs = [
        _enqueue_assigned(lab, ticket, *order) if assigned else lab.enqueue(ids=1, runner=RUNNER_NAME, ticket=ticket)
        for ticket in ("801", "802", "803")
    ]
    with CursorApiFake() as fake:
        lab.worker.runners = {**lab.fakes, RUNNER_NAME: _worker_cursor(monkeypatch, tmp_path, fake)}
        lab.tick(3)
        assert fake.requests == []
    reasons = []
    for job in jobs:
        [move] = _assignment_events(lab, job, "qa-runner-moved")
        assert move["from"] == RUNNER_NAME and move["to"] == "claude-cloud"
        reasons.append(move["reason"])
    assert sorted(reasons) == ["backoff", "backoff", "launch-outage"]
    assert len(lab.fakes["claude-cloud"].launched) == 3
    assert not lab.worker._usage_limited_until and not lab.posted


@pytest.mark.parametrize("backup", [False, True])
def test_worker_fresh_cursor_lanes_avoid_api_calls_and_quota_storm(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, backup: bool,
) -> None:
    order = (RUNNER_NAME, "claude-cloud") if backup else (RUNNER_NAME,)
    lab = Lab(tmp_path, lanes=1, runners=order, shares_usage_with={RUNNER_NAME: "cursor"})
    if backup:
        _set_backoff(lab, "claude-cloud", seconds=3600)
        job = lab.enqueue(ids=1, runner=RUNNER_NAME)
    else:
        job = _enqueue_assigned(lab, "804", RUNNER_NAME)
    with CursorApiFake() as fake:
        lab.worker.runners = {**lab.fakes, RUNNER_NAME: _worker_cursor(monkeypatch, tmp_path, fake)}
        start = lab.run.now[0]
        for refusal in range(6):
            now = start + refusal * 300
            lab.run.now[0] = now
            lab.tick(3)
            assert lab.run.rows("SELECT * FROM qa_runner_failures") == []
            assert lab.run.rows("SELECT until FROM qa_runner_backoff WHERE runner = ?", RUNNER_NAME) == [(now + 300,)]
        assert fake.requests == []
    assert lab.run.rows("SELECT state FROM jobs WHERE id = ?", job) == [("queued",)]
    assert lab.run.rows("SELECT detail FROM job_events WHERE event = 'qa-requeued'") == [
        ("cursor-cloud:RunnerOutage",)
    ] * 6
    reasons = _assignment_events(lab, job, "qa-unserved")[0]["reasons"]
    assert reasons[RUNNER_NAME] == "launch-outage"
    if backup:
        assert reasons["claude-cloud"] == "backoff"
    assert not lab.worker._usage_limited_until and not lab.posted
    assert not lab.run.rows("SELECT 1 FROM job_events WHERE detail LIKE '%UsageLimit%' OR detail LIKE '%usage-limit%'")


def test_operations_guide_documents_cursor_api_refusal_and_readonly_zero_launch_check(tmp_path: Path) -> None:
    guide = (Path(__file__).parents[1] / "knowledge-base/OPERATIONS.md").read_text()
    section = guide.split("## Cursor QA metered API launch refusal")[1].split("\n## ")[0]
    for term in ("RunnerOutage", "launch-outage", "cap reset", "REST", "launch-unresolved", "read-only",
                 "ORCH_QA_CURSOR_WORK_ROOT", "job_events"):
        assert term in section
    query = section.split("```sql\n")[1].split("```")[0]
    db = tmp_path / "snapshot.db"
    with closing(sqlite3.connect(db, isolation_level=None)) as fixture:
        fixture.execute("CREATE TABLE qa_lanes (runner, agent_id, launch_called_at, started_at)")
        fixture.executemany("INSERT INTO qa_lanes VALUES (?, ?, ?, ?)", [
            (RUNNER_NAME, "old", 99, 101), (RUNNER_NAME, None, 101, 101), ("claude-cloud", "other", 101, 101),
        ])
        with closing(sqlite3.connect(f"{db.as_uri()}?mode=ro", uri=True)) as snapshot:
            assert snapshot.execute(query, {"DEPLOY_TS": 100}).fetchone() == (0,)
            fixture.execute("INSERT INTO qa_lanes VALUES ('cursor-cloud', 'new', 100, 101)")
            assert snapshot.execute(query, {"DEPLOY_TS": 100}).fetchone() == (1,)


@pytest.mark.parametrize("nested", [False, True], ids=["top-level", "nested"])
@pytest.mark.parametrize(
    "message",
    [None, "Monthly spending cap reached", "Monthly usage limit reached"],
    ids=["missing", "neutral", "original"],
)
def test_launch_usage_limit_code(tmp_path: Path, nested: bool, message: str | None) -> None:
    error = {"code": "usage_limit_exceeded"}
    if message is not None:
        error["message"] = message
    with CursorApiFake() as fake:
        fake.queue_response(400, {"error": error} if nested else error)
        runner = _make_runner(fake.base_url, work_root=tmp_path)
        with pytest.raises(UsageLimit):
            runner.launch(_lane())
        assert [(req.method, req.path) for req in fake.requests] == [("POST", "/v1/agents")]


@pytest.mark.parametrize(
    ("status", "body", "expected"),
    [
        (500, {"code": "usage_limit_exceeded"}, RunnerOutage),
        (503, {"error": {"code": "usage_limit_exceeded", "message": "Monthly usage limit reached"}}, RunnerOutage),
        (404, {"error": {"code": "usage_limit_exceeded"}}, LaunchFailed),
        (401, {"code": "usage_limit_exceeded"}, LaunchFailed),
        (401, RECORDED_INVALID_API_KEY_RESPONSE, LaunchFailed),
        (400, RECORDED_UNKNOWN_ENV_RESPONSE, LaunchFailed),
        (400, {"code": "unknown"}, LaunchFailed),
        (400, {"error": {"code": "usage_limit_exceeded_extra"}}, LaunchFailed),
        (400, {"message": "Unexpected usage_limit_exceeded"}, LaunchFailed),
        (400, "Received usage_limit_exceeded", LaunchFailed),
        (400, '{"code":"usage_limit_exceeded"', LaunchFailed),
    ],
)
def test_launch_other_errors(
    tmp_path: Path, status: int, body: str | Mapping[str, Any], expected: type[LaunchError]
) -> None:
    with CursorApiFake() as fake:
        fake.queue_response(status, body)
        runner = _make_runner(fake.base_url, work_root=tmp_path)
        with pytest.raises(expected):
            runner.launch(_lane())
        assert len(fake.requests) == 1


def test_launch_timeout_after_submission_stays_an_outage(tmp_path: Path) -> None:
    with CursorApiFake() as fake:
        fake.queue_delay(5.0, status=400, body={"code": "usage_limit_exceeded"})
        config = CursorCloudConfig(api_base=fake.base_url, work_root=tmp_path, launch_timeout_seconds=0.5)
        runner = CursorCloudRunner(config, environ={DEFAULT_KEY_ENV: "test-cursor-key"})
        with pytest.raises(RunnerOutage) as lost:
            runner.launch(_lane())
        assert type(lost.value) is RunnerOutage and submission_uncertain(lost.value)
        assert [(req.method, req.path) for req in fake.requests] == [("POST", "/v1/agents")]
        fake.queue_response(503, {"error": {"message": "unavailable"}})
        with pytest.raises(RunnerOutage) as unavailable:
            runner.launch(_lane(lane_id="run-1:slice-2:1"))
        assert not submission_uncertain(unavailable.value)
    with reserved_port() as sock:
        closed_url = f"http://127.0.0.1:{port_of(sock)}"
        with pytest.raises(RunnerOutage) as unreachable:
            _make_runner(closed_url).ping()
        assert not submission_uncertain(unreachable.value)
        with pytest.raises(RunnerOutage) as refused:
            _make_runner(closed_url, work_root=tmp_path / "refused").launch(_lane())
        assert type(refused.value) is RunnerOutage and not submission_uncertain(refused.value)


@pytest.mark.parametrize("stage", ["connect", "getresponse"])
def test_launch_tls_failure_is_definite_only_before_the_request_is_sent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stage: str
) -> None:
    import http.client
    import ssl

    sent: list[str] = []
    monkeypatch.setattr(http.client.HTTPSConnection, "connect", lambda self: None)

    def send(self: http.client.HTTPSConnection, data: bytes) -> None:
        self.connect()
        sent.append("send")

    monkeypatch.setattr(http.client.HTTPSConnection, "send", send)

    def tls_failure(self: http.client.HTTPSConnection, *args: Any, **kwargs: Any) -> None:
        raise ssl.SSLError(1, "[SSL: SSLV3_ALERT_HANDSHAKE_FAILURE] sslv3 alert handshake failure")

    monkeypatch.setattr(http.client.HTTPSConnection, stage, tls_failure)
    with pytest.raises(RunnerOutage) as caught:
        _make_runner("https://127.0.0.1:9", work_root=tmp_path).launch(_lane())
    assert type(caught.value) is RunnerOutage
    assert submission_uncertain(caught.value) is (stage == "getresponse")
    assert bool(sent) is (stage == "getresponse")


def test_usage_code_after_acceptance_preserves_the_agent(tmp_path: Path) -> None:
    with CursorApiFake() as fake:
        runner = _make_runner(fake.base_url, work_root=tmp_path)
        launched = runner.launch(_lane())
        fake.queue_response(400, {"error": {"code": "usage_limit_exceeded"}})
        with pytest.raises(LaunchFailed):
            runner.status(launched.agent_id)
        assert runner.launch(_lane()) == launched
        assert [(req.method, req.path) for req in fake.requests] == [
            ("POST", "/v1/agents"),
            ("GET", f"/v1/agents/{launched.agent_id}"),
        ]


def test_launch_sends_brief_repo_base_ref_model_and_no_pr(tmp_path: Path) -> None:
    with CursorApiFake(expected_key="k-1") as fake:
        runner = _make_runner(fake.base_url, env={DEFAULT_KEY_ENV: "k-1"}, work_root=tmp_path)
        launched = runner.launch(_lane())

        [req] = fake.requests
        assert req.method == "POST"
        assert req.path == "/v1/agents"
        assert req.header("Authorization") == "Bearer k-1"
        assert req.json_body == {
            "prompt": {"text": BRIEF},
            "repos": [{"url": "https://github.com/maxharris1/factory", "startingRef": "main"}],
            "autoCreatePR": False,
            "model": {"id": "composer-2"},
        }
        agent_id = "bc-00000000-0000-4000-8000-000000000001"
        assert launched == Launched(agent_id, f"https://cursor.com/agents/{agent_id}")


def test_launch_omits_model_when_unset(tmp_path: Path) -> None:
    with CursorApiFake() as fake:
        runner = _make_runner(fake.base_url, work_root=tmp_path)
        runner.launch(_lane(model=None))
        [req] = fake.requests
        assert "model" not in req.json_body
        assert "env" not in req.json_body


def test_launch_sends_model_params_unchanged(tmp_path: Path) -> None:
    params = (("thinking", "enabled"), ("b", "2"), ("a", "1"))
    with CursorApiFake() as fake:
        runner = _make_runner(fake.base_url, work_root=tmp_path)
        runner.launch(_lane(model_params=params))
        [req] = _launch_posts(fake)
        assert req.json_body == {
            "prompt": {"text": BRIEF},
            "repos": [{"url": "https://github.com/maxharris1/factory", "startingRef": "main"}],
            "autoCreatePR": False,
            "model": {
                "id": "composer-2",
                "params": [
                    {"id": "thinking", "value": "enabled"},
                    {"id": "b", "value": "2"},
                    {"id": "a", "value": "1"},
                ],
            },
        }


@pytest.mark.parametrize(
    "overrides",
    [
        {"model": None, "model_params": (("effort", "high"),)},
        {"model": "", "model_params": (("effort", "high"),)},
        {"model": "   ", "model_params": (("fast", "true"),)},
        {"model": "\t\n", "model_params": (("fast", "true"),)},
        {"model_params": (("eff ort", "high"),)},
        {"model_params": (("effort\n", "high"),)},
        {"model_params": (("effort", 'hi"gh'),)},
        {"model_params": (("effort", "high\r\nX-Evil: 1"),)},
        {"model_params": (("", "high"),)},
        {"model_params": (("-effort", "high"),)},
        {"model_params": (("effort", "a" * 65),)},
        {"model_params": (("effort",),)},
        {"model_params": (("effort", "high", "extra"),)},
        {"model_params": (("effort", 3),)},
    ],
)
def test_launch_refuses_unsafe_or_orphan_model_params(tmp_path: Path, overrides: dict[str, Any]) -> None:
    with CursorApiFake() as fake:
        runner = _make_runner(fake.base_url, work_root=tmp_path)
        with pytest.raises(LaunchFailed):
            runner.launch(_lane(**overrides))
        assert _launch_posts(fake) == []


def test_launch_replays_a_lane_id(tmp_path: Path) -> None:
    with CursorApiFake() as fake:
        runner = _make_runner(fake.base_url, work_root=tmp_path)
        first = runner.launch(_lane())
        assert runner.launch(_lane()) == first
        assert _make_runner(fake.base_url, work_root=tmp_path).launch(_lane()) == first
        assert len(_launch_posts(fake)) == 1

        markers = list((tmp_path / "lanes").glob("*.json"))
        assert len(markers) == 1
        text = markers[0].read_text()
        assert "SECRET-BRIEF-TEXT" not in text
        assert "test-cursor-key" not in text
        assert first.agent_id in text


@pytest.mark.parametrize(
    "overrides",
    [
        {"repo": "maxharris1"},
        {"repo": "../factory"},
        {"repo": "max/fac/tory"},
        {"repo": "max/fac tory"},
        {"repo": "max/.."},
        {"base_ref": "-main"},
        {"base_ref": "a..b"},
        {"base_ref": ""},
        {"base_ref": "main branch"},
        {"base_ref": "x" * 129},
    ],
)
def test_launch_rejects_unsafe_repo_or_base_ref(tmp_path: Path, overrides: dict[str, str]) -> None:
    with CursorApiFake() as fake:
        runner = _make_runner(fake.base_url, work_root=tmp_path)
        with pytest.raises(LaunchFailed):
            runner.launch(_lane(**overrides))
        assert fake.requests == []


@pytest.mark.parametrize(
    ("body", "field"),
    [
        ({"agent": {"url": "https://cursor.com/agents/bc-1"}}, "agent.id"),
        ({"agent": {"id": "../x", "url": "https://cursor.com/agents/bc-1"}}, "agent.id"),
        ({"agent": {"id": "bc-1"}}, "agent.url"),
        ({"agent": {"id": "bc-1", "url": "http://cursor.com/agents/bc-1"}}, "agent.url"),
        ({"run": {}}, "agent.id"),
        ({"error": {"code": "usage_limit_exceeded"}}, "agent.id"),
    ],
)
def test_launch_rejects_a_reply_missing_agent_id_or_url(tmp_path: Path, body: dict[str, Any], field: str) -> None:
    lane = _lane()
    with CursorApiFake() as fake:
        fake.queue_response(201, body)
        runner = _make_runner(fake.base_url, work_root=tmp_path)
        with pytest.raises(RunnerOutage, match=field.replace(".", r"\.")) as caught:
            runner.launch(lane)
        assert type(caught.value) is RunnerOutage and submission_uncertain(caught.value)
        assert len(fake.requests) == 1
        assert json.loads(_lane_marker(tmp_path, lane.lane_id).read_text(encoding="utf-8")) == {
            "lane_id": lane.lane_id,
            "state": "submitting",
        }
        with pytest.raises(RunnerOutage) as replay:
            runner.launch(lane)
        assert type(replay.value) is RunnerOutage and submission_uncertain(replay.value)
        assert len(fake.requests) == 1


def _lane_marker(work_root: Path, lane_id: str) -> Path:
    stem = hashlib.sha256(lane_id.encode("utf-8")).hexdigest()[:24]
    return work_root / "lanes" / f"{stem}.json"


class _MemoryResponse(io.BytesIO):
    def __init__(self, body: bytes = b"", *, status: int = 201, read_error: Exception | None = None) -> None:
        super().__init__(body)
        self.status = status
        self._read_error = read_error

    def read(self, size: int | None = -1) -> bytes:
        if self._read_error is not None:
            raise self._read_error
        return super().read(-1 if size is None else size)


class _ScriptedOpener:
    def __init__(self, outcomes: list[Callable[[urllib.request.Request], Any]]) -> None:
        self._outcomes = list(outcomes)
        self.posts = 0

    def open(self, req: urllib.request.Request, timeout: float | None = None) -> Any:
        assert req.get_method() == "POST" and req.full_url.endswith("/v1/agents")
        self.posts += 1
        return self._outcomes.pop(0)(req)


def _http_error(url: str, status: int, body: dict[str, Any]) -> urllib.error.HTTPError:
    return urllib.error.HTTPError(
        url,
        status,
        f"HTTP {status}",
        Message(),
        io.BytesIO(json.dumps(body).encode("utf-8")),
    )


def test_lost_reply_leaves_a_pending_receipt_that_never_reposts(tmp_path: Path) -> None:
    lane = _lane()
    opener = _ScriptedOpener([lambda _req: _MemoryResponse(status=201, read_error=TimeoutError("timed out"))])
    first = _make_runner("https://api.cursor.com", work_root=tmp_path)
    second = _make_runner("https://api.cursor.com", work_root=tmp_path)
    first._opener = opener
    second._opener = opener

    for runner in (first, first, second):
        with pytest.raises(RunnerOutage) as caught:
            runner.launch(lane)
        assert type(caught.value) is RunnerOutage and submission_uncertain(caught.value)

    assert opener.posts == 1
    marker = _lane_marker(tmp_path, lane.lane_id)
    text = marker.read_text(encoding="utf-8")
    assert json.loads(text) == {"lane_id": lane.lane_id, "state": "submitting"}
    assert "SECRET-BRIEF-TEXT" not in text
    assert "test-cursor-key" not in text


@pytest.mark.parametrize(
    "case",
    [
        "invalid-json",
        "non-object",
        "oversize",
        "missing-agent-id",
        "missing-agent-url",
        "receipt-write-failed",
    ],
)
def test_unreadable_success_reply_is_an_uncertain_submission(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    lane = _lane()
    secret = "crsr-receipt-secret-4242"
    bodies: dict[str, bytes] = {
        "invalid-json": b"<html>bad gateway</html>",
        "non-object": b"[]",
        "oversize": b"{" + b" " * (1024 * 1024) + b"}",
        "missing-agent-id": json.dumps({"agent": {"url": "https://cursor.com/agents/bc-1"}}).encode("utf-8"),
        "missing-agent-url": json.dumps({"agent": {"id": "bc-1"}}).encode("utf-8"),
        "receipt-write-failed": json.dumps(
            {"agent": {"id": "bc-1", "url": "https://cursor.com/agents/bc-1"}}
        ).encode("utf-8"),
    }
    opener = _ScriptedOpener([lambda _req: _MemoryResponse(bodies[case], status=201)])
    first = _make_runner("https://api.cursor.com", env={DEFAULT_KEY_ENV: secret}, work_root=tmp_path)
    second = _make_runner("https://api.cursor.com", env={DEFAULT_KEY_ENV: secret}, work_root=tmp_path)
    first._opener = opener
    second._opener = opener

    if case == "receipt-write-failed":
        real_replace = os.replace
        calls = 0

        def fail_second_replace(src: str | os.PathLike[str], dst: str | os.PathLike[str]) -> None:
            nonlocal calls
            calls += 1
            if calls == 2:
                raise OSError(errno.ENOSPC, f"disk full for Authorization: Bearer {secret}")
            real_replace(src, dst)

        monkeypatch.setattr(os, "replace", fail_second_replace)

    with pytest.raises(RunnerOutage) as initial:
        first.launch(lane)
    assert type(initial.value) is RunnerOutage and submission_uncertain(initial.value)
    assert secret not in str(initial.value)
    assert "authorization" not in str(initial.value).lower()
    assert opener.posts == 1

    marker = _lane_marker(tmp_path, lane.lane_id)
    assert json.loads(marker.read_text(encoding="utf-8")) == {"lane_id": lane.lane_id, "state": "submitting"}

    with pytest.raises(RunnerOutage) as replay:
        second.launch(lane)
    assert type(replay.value) is RunnerOutage and submission_uncertain(replay.value)
    assert opener.posts == 1
    assert json.loads(marker.read_text(encoding="utf-8")) == {"lane_id": lane.lane_id, "state": "submitting"}


def test_completed_reply_receipt_is_adopted_by_a_fresh_runner(tmp_path: Path) -> None:
    lane = _lane()
    agent_id = "bc-00000000-0000-4000-8000-000000000099"
    url = f"https://cursor.com/agents/{agent_id}"
    body = json.dumps({"agent": {"id": agent_id, "url": url}}).encode("utf-8")
    first_opener = _ScriptedOpener([lambda _req: _MemoryResponse(body, status=201)])
    second_opener = _ScriptedOpener([])

    first = _make_runner("https://api.cursor.com", work_root=tmp_path)
    first._opener = first_opener
    launched = first.launch(lane)

    assert launched == Launched(agent_id, url)
    assert launched.adopted is False
    assert first_opener.posts == 1
    assert json.loads(_lane_marker(tmp_path, lane.lane_id).read_text(encoding="utf-8")) == {
        "lane_id": lane.lane_id,
        "agent_id": agent_id,
        "url": url,
    }

    second = _make_runner("https://api.cursor.com", work_root=tmp_path)
    second._opener = second_opener
    replayed = second.launch(lane)

    assert replayed == launched
    assert replayed.adopted is True
    assert second_opener.posts == 0


@pytest.mark.parametrize(
    ("failure", "expected"),
    [
        ("400-usage-limit", UsageLimit),
        ("429", UsageLimit),
        ("400-other", LaunchFailed),
        ("503", RunnerOutage),
        ("connect-refused", RunnerOutage),
    ],
)
def test_definite_refusal_clears_the_pending_receipt(
    tmp_path: Path, failure: str, expected: type[LaunchError]
) -> None:
    lane = _lane()
    marker = _lane_marker(tmp_path, lane.lane_id)
    marker_seen_during_post: list[dict[str, object]] = []

    def refuse(req: urllib.request.Request) -> Any:
        marker_seen_during_post.append(json.loads(marker.read_text(encoding="utf-8")))
        if failure == "400-usage-limit":
            raise _http_error(req.full_url, 400, {"error": {"code": "usage_limit_exceeded"}})
        if failure == "429":
            raise _http_error(req.full_url, 429, {"error": {"code": "rate_limited", "message": "Slow down"}})
        if failure == "400-other":
            raise _http_error(req.full_url, 400, {"error": {"code": "validation_error", "message": "Bad input"}})
        if failure == "503":
            raise _http_error(req.full_url, 503, {"error": {"code": "unavailable", "message": "Try later"}})
        raise urllib.error.URLError(ConnectionRefusedError(errno.ECONNREFUSED, "Connection refused"))

    agent_id = "bc-00000000-0000-4000-8000-000000000042"
    url = f"https://cursor.com/agents/{agent_id}"
    success_body = json.dumps({"agent": {"id": agent_id, "url": url}}).encode("utf-8")

    opener = _ScriptedOpener([refuse, lambda _req: _MemoryResponse(success_body, status=201)])
    runner = _make_runner("https://api.cursor.com", work_root=tmp_path)
    runner._opener = opener

    with pytest.raises(expected) as caught:
        runner.launch(lane)
    assert type(caught.value) is expected
    assert not submission_uncertain(caught.value)
    assert marker_seen_during_post == [{"lane_id": lane.lane_id, "state": "submitting"}]
    assert not marker.exists()
    assert opener.posts == 1

    launched = runner.launch(lane)
    assert launched == Launched(agent_id, url)
    assert launched.adopted is False
    assert opener.posts == 2
    assert json.loads(marker.read_text(encoding="utf-8")) == {
        "lane_id": lane.lane_id,
        "agent_id": agent_id,
        "url": url,
    }


def test_missing_api_key_writes_no_pending_receipt(tmp_path: Path) -> None:
    lane = _lane()
    runner = _make_runner("https://api.cursor.com", env={}, work_root=tmp_path)
    with pytest.raises(LaunchFailed):
        runner.launch(lane)
    assert not _lane_marker(tmp_path, lane.lane_id).exists()


@pytest.mark.parametrize("fault", ["eio", "chmod-unreadable", "corrupt-json"])
def test_unreadable_pending_receipt_preserves_marker_and_never_reposts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    lane = _lane()
    agent_id = "bc-00000000-0000-4000-8000-000000000077"
    url = f"https://cursor.com/agents/{agent_id}"
    success_body = json.dumps({"agent": {"id": agent_id, "url": url}}).encode("utf-8")
    opener = _ScriptedOpener(
        [
            lambda _req: _MemoryResponse(status=201, read_error=TimeoutError("timed out")),
            lambda _req: _MemoryResponse(success_body, status=201),
        ]
    )
    first = _make_runner("https://api.cursor.com", work_root=tmp_path)
    second = _make_runner("https://api.cursor.com", work_root=tmp_path)
    first._opener = opener
    second._opener = opener

    with pytest.raises(RunnerOutage) as initial:
        first.launch(lane)
    assert type(initial.value) is RunnerOutage and submission_uncertain(initial.value)
    assert opener.posts == 1
    marker = _lane_marker(tmp_path, lane.lane_id)
    assert json.loads(marker.read_text(encoding="utf-8")) == {"lane_id": lane.lane_id, "state": "submitting"}

    if fault == "eio":
        real_read_text = Path.read_text

        def fail_marker_read(self: Path, *args: Any, **kwargs: Any) -> str:
            if self == marker:
                raise OSError(errno.EIO, "test")
            return real_read_text(self, *args, **kwargs)

        monkeypatch.setattr(Path, "read_text", fail_marker_read)
    elif fault == "chmod-unreadable":
        marker.chmod(0o000)
    else:
        marker.write_text("{truncated", encoding="utf-8")

    try:
        with pytest.raises(RunnerOutage) as replay:
            second.launch(lane)
        assert type(replay.value) is RunnerOutage and submission_uncertain(replay.value)
        assert opener.posts == 1
    finally:
        if fault == "chmod-unreadable":
            marker.chmod(0o600)
        monkeypatch.undo()

    if fault == "corrupt-json":
        assert marker.read_text(encoding="utf-8") == "{truncated"
    else:
        assert json.loads(marker.read_text(encoding="utf-8")) == {"lane_id": lane.lane_id, "state": "submitting"}

    other = second.launch(_lane(lane_id="run-1:slice-2:1"))
    assert other == Launched(agent_id, url)
    assert other.adopted is False
    assert opener.posts == 2


@pytest.mark.parametrize(
    "body",
    [
        b"[" * 10000 + b"]" * 10000,
        b'{"agent":' + b"[" * 10000 + b"]" * 10000 + b"}",
    ],
    ids=["nested-array", "nested-object"],
)
def test_deeply_nested_success_body_is_an_uncertain_submission_immediately(
    tmp_path: Path, body: bytes
) -> None:
    lane = _lane()
    opener = _ScriptedOpener([lambda _req: _MemoryResponse(body, status=201)])
    first = _make_runner("https://api.cursor.com", work_root=tmp_path)
    second = _make_runner("https://api.cursor.com", work_root=tmp_path)
    first._opener = opener
    second._opener = opener

    with pytest.raises(RunnerOutage) as initial:
        first.launch(lane)
    assert type(initial.value) is RunnerOutage and submission_uncertain(initial.value)
    assert opener.posts == 1
    marker = _lane_marker(tmp_path, lane.lane_id)
    assert json.loads(marker.read_text(encoding="utf-8")) == {"lane_id": lane.lane_id, "state": "submitting"}

    with pytest.raises(RunnerOutage) as replay:
        second.launch(lane)
    assert type(replay.value) is RunnerOutage and submission_uncertain(replay.value)
    assert opener.posts == 1


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        (429, UsageLimit),
        (503, RunnerOutage),
        (400, LaunchFailed),
    ],
)
def test_deeply_nested_refusal_body_preserves_http_status_and_clears_receipt(
    tmp_path: Path, status: int, expected: type[LaunchError]
) -> None:
    lane = _lane()
    marker = _lane_marker(tmp_path, lane.lane_id)
    nested = b"[" * 10000 + b"]" * 10000
    body = b'{"detail":' + nested + b"}"
    agent_id = "bc-00000000-0000-4000-8000-000000000088"
    url = f"https://cursor.com/agents/{agent_id}"
    success_body = json.dumps({"agent": {"id": agent_id, "url": url}}).encode("utf-8")

    def refuse(req: urllib.request.Request) -> Any:
        raise urllib.error.HTTPError(req.full_url, status, f"HTTP {status}", Message(), io.BytesIO(body))

    opener = _ScriptedOpener([refuse, lambda _req: _MemoryResponse(success_body, status=201)])
    runner = _make_runner("https://api.cursor.com", work_root=tmp_path)
    runner._opener = opener

    with pytest.raises(expected) as caught:
        runner.launch(lane)
    assert type(caught.value) is expected
    assert not submission_uncertain(caught.value)
    assert not marker.exists()
    assert opener.posts == 1

    launched = runner.launch(lane)
    assert launched == Launched(agent_id, url)
    assert launched.adopted is False
    assert opener.posts == 2


def test_stop_cancels_the_latest_run(tmp_path: Path) -> None:
    with CursorApiFake() as fake:
        runner = _make_runner(fake.base_url, work_root=tmp_path)
        agent_id = runner.launch(_lane()).agent_id
        run_id = fake.latest_run_id(agent_id)
        assert runner.status(agent_id) == "running"

        assert runner.stop(agent_id) is None
        cancels = [r for r in fake.requests if r.method == "POST" and r.path.endswith("/cancel")]
        assert [r.path for r in cancels] == [f"/v1/agents/{agent_id}/runs/{run_id}/cancel"]
        assert runner.status(agent_id) == "ended"


def test_second_stop_on_a_finished_agent_raises_nothing(tmp_path: Path) -> None:
    with CursorApiFake() as fake:
        runner = _make_runner(fake.base_url, work_root=tmp_path)
        agent_id = runner.launch(_lane()).agent_id
        fake.set_run_status(agent_id, "FINISHED")
        fake.clear_requests()

        assert runner.stop(agent_id) is None
        assert runner.stop(agent_id) is None
        cancels = [r for r in fake.requests if r.path.endswith("/cancel")]
        assert len(cancels) == 2
        assert fake.cancel_statuses == [409, 409]


def test_second_stop_after_a_first_stop_raises_nothing(tmp_path: Path) -> None:
    with CursorApiFake() as fake:
        runner = _make_runner(fake.base_url, work_root=tmp_path)
        agent_id = runner.launch(_lane()).agent_id
        runner.stop(agent_id)
        assert runner.stop(agent_id) is None
        assert fake.cancel_statuses == [200, 409]


def test_stop_on_an_agent_with_no_run_sends_no_cancel(tmp_path: Path) -> None:
    with CursorApiFake() as fake:
        agent_id = fake.create_agent(with_run=False)
        runner = _make_runner(fake.base_url, work_root=tmp_path)
        assert runner.stop(agent_id) is None
        assert runner.status(agent_id) == "running"
        assert not [r for r in fake.requests if r.path.endswith("/cancel")]


def test_stop_raises_on_a_409_with_another_code(tmp_path: Path) -> None:
    with CursorApiFake() as fake:
        agent_id = fake.create_agent()
        runner = _make_runner(fake.base_url, work_root=tmp_path)
        fake.queue_response(200, {"id": agent_id, "latestRunId": fake.latest_run_id(agent_id)})
        fake.queue_response(409, {"error": {"code": "conflict", "message": "Busy"}})
        with pytest.raises(LaunchFailed):
            runner.stop(agent_id)


def test_status_of_a_deleted_agent_is_ended(tmp_path: Path) -> None:
    with CursorApiFake() as fake:
        agent_id = fake.create_agent()
        runner = _make_runner(fake.base_url, work_root=tmp_path)
        fake.delete_agent(agent_id)
        assert runner.status(agent_id) == "ended"


def test_status_is_ended_when_the_run_is_gone(tmp_path: Path) -> None:
    with CursorApiFake() as fake:
        agent_id = fake.create_agent()
        runner = _make_runner(fake.base_url, work_root=tmp_path)
        fake.queue_response(200, {"id": agent_id, "latestRunId": fake.latest_run_id(agent_id)})
        fake.queue_response(404, {"error": {"code": "not_found", "message": "Run not found"}})
        assert runner.status(agent_id) == "ended"


def test_stop_on_a_deleted_agent_raises_nothing(tmp_path: Path) -> None:
    with CursorApiFake() as fake:
        agent_id = fake.create_agent()
        runner = _make_runner(fake.base_url, work_root=tmp_path)
        fake.delete_agent(agent_id)
        assert runner.stop(agent_id) is None
        assert runner.stop(agent_id) is None
        assert not [r for r in fake.requests if r.path.endswith("/cancel")]


def test_stop_raises_nothing_when_the_cancel_404s(tmp_path: Path) -> None:
    with CursorApiFake() as fake:
        agent_id = fake.create_agent()
        runner = _make_runner(fake.base_url, work_root=tmp_path)
        run_id = fake.latest_run_id(agent_id)
        fake.queue_response(200, {"id": agent_id, "latestRunId": run_id})
        fake.queue_response(404, {"error": {"code": "not_found", "message": "Run not found"}})
        assert runner.stop(agent_id) is None
        assert runner.stop(agent_id) is None


@pytest.mark.parametrize(
    ("run_status", "expected"),
    [
        ("CREATING", "running"),
        ("RUNNING", "running"),
        ("WAITING_FOR_BACKGROUND_WORK", "running"),
        ("FINISHED", "ended"),
        ("ERROR", "ended"),
        ("CANCELLED", "ended"),
        ("EXPIRED", "ended"),
        ("SOMETHING_NEW", "running"),
    ],
)
def test_status_maps_every_run_state(tmp_path: Path, run_status: str, expected: str) -> None:
    with CursorApiFake() as fake:
        agent_id = fake.create_agent()
        fake.set_run_status(agent_id, run_status)
        runner = _make_runner(fake.base_url, work_root=tmp_path)
        assert runner.status(agent_id) == expected


@pytest.mark.parametrize("method", ["status", "stop", "describe", "activity"])
@pytest.mark.parametrize("bad_id", ["../v1/environments", "bc-1/runs", "agent-1", ""])
def test_unsafe_agent_ids_never_reach_a_url(tmp_path: Path, method: str, bad_id: str) -> None:
    with CursorApiFake() as fake:
        runner = _make_runner(fake.base_url, work_root=tmp_path)
        if method == "describe":
            assert runner.describe(bad_id) == AgentInfo("unknown", API_VERSION)
        else:
            with pytest.raises(LaunchFailed):
                getattr(runner, method)(bad_id)
        assert fake.requests == []


def test_unsafe_run_id_never_reaches_a_url(tmp_path: Path) -> None:
    with CursorApiFake() as fake:
        runner = _make_runner(fake.base_url, work_root=tmp_path)
        fake.queue_response(200, {"id": "bc-1", "latestRunId": "../../environments"})
        with pytest.raises(LaunchFailed):
            runner.status("bc-1")
        assert len(fake.requests) == 1


def test_describe_returns_the_env_id(tmp_path: Path) -> None:
    with CursorApiFake() as fake:
        agent_id = fake.create_agent()
        runner = _make_runner(fake.base_url, work_root=tmp_path)
        assert runner.describe(agent_id) == AgentInfo("0e477120-dca1-11f1-8120-06b44be262b7", API_VERSION)


def test_describe_swallows_errors_to_unknown(tmp_path: Path) -> None:
    with CursorApiFake() as fake:
        runner = _make_runner(fake.base_url, work_root=tmp_path)
        assert runner.describe("bc-missing") == AgentInfo("unknown", API_VERSION)
        fake.queue_response(503, {"error": {"code": "unavailable", "message": "down"}})
        assert runner.describe("bc-missing") == AgentInfo("unknown", API_VERSION)


@pytest.mark.parametrize(
    ("status", "expected"),
    [(429, UsageLimit), (503, RunnerOutage), (400, LaunchFailed)],
)
@pytest.mark.parametrize("method", ["launch", "status", "stop", "activity"])
def test_calls_classify_http_errors(tmp_path: Path, method: str, status: int, expected: type[LaunchError]) -> None:
    with CursorApiFake() as fake:
        agent_id = fake.create_agent()
        runner = _make_runner(fake.base_url, work_root=tmp_path)
        fake.queue_response(status, {"error": {"code": "x", "message": "no"}})
        with pytest.raises(expected):
            if method == "launch":
                runner.launch(_lane())
            else:
                getattr(runner, method)(agent_id)


def _assistant(message_id: str, text: str) -> dict[str, str]:
    return {"id": message_id, "type": "assistant_message", "text": text}


def _user(message_id: str, text: str) -> dict[str, str]:
    return {"id": message_id, "type": "user_message", "text": text}


def test_activity_returns_assistant_entries_in_order(tmp_path: Path) -> None:
    with CursorApiFake() as fake:
        agent_id = fake.create_agent()
        fake.set_conversation(
            agent_id,
            [
                _user("m-1", BRIEF),
                _assistant("m-2", "Opening the dashboard."),
                _assistant("m-3", "The lane list renders."),
                _user("m-4", "Also check the replay."),
                _assistant("m-5", "Replay plays to the end."),
            ],
        )
        runner = _make_runner(fake.base_url, work_root=tmp_path)

        entries = runner.activity(agent_id)

        assert entries == [
            ActivityEntry("m-2", "assistant", "Opening the dashboard."),
            ActivityEntry("m-3", "assistant", "The lane list renders."),
            ActivityEntry("m-5", "assistant", "Replay plays to the end."),
        ]
        assert not {"m-1", "m-4"} & {entry.id for entry in entries}
        [req] = fake.requests
        assert (req.method, req.path) == ("GET", f"/v0/agents/{agent_id}/conversation")


def test_activity_entry_repr_hides_text() -> None:
    assert "agent output" not in repr(ActivityEntry("m-1", "assistant", "agent output"))


def test_activity_skips_unusable_items(tmp_path: Path) -> None:
    with CursorApiFake() as fake:
        agent_id = fake.create_agent()
        fake.set_conversation(
            agent_id,
            [
                {"type": "assistant_message", "text": "no id"},
                {"id": "", "type": "assistant_message", "text": "empty id"},
                {"id": 7, "type": "assistant_message", "text": "number id"},
                {"id": "m-text", "type": "assistant_message", "text": None},
                {"id": "m-tool", "type": "tool_call", "text": "ran a tool"},
                {"id": "m-untyped", "text": "no type"},
                "not a message",
                None,
                _assistant("m-ok", "kept"),
            ],
        )
        runner = _make_runner(fake.base_url, work_root=tmp_path)
        assert runner.activity(agent_id) == [ActivityEntry("m-ok", "assistant", "kept")]


def test_activity_sends_unredirected_bearer_key(tmp_path: Path) -> None:
    with CursorApiFake(expected_key="k-activity") as fake:
        agent_id = fake.create_agent()
        runner = _make_runner(fake.base_url, env={DEFAULT_KEY_ENV: "k-activity"}, work_root=tmp_path)
        assert runner.activity(agent_id) == []
        [req] = fake.requests
        assert req.header("Authorization") == "Bearer k-activity"
        assert req.header("Accept") == "application/json"


@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
def test_activity_refuses_redirects_without_following(tmp_path: Path, status: int) -> None:
    sentinel = "crsr-activity-redirect-key"
    with CursorApiFake() as first, CursorApiFake() as second:
        agent_id = second.create_agent()
        first.queue_redirect(status, f"{second.base_url}/v0/agents/{agent_id}/conversation")
        runner = _make_runner(first.base_url, env={DEFAULT_KEY_ENV: sentinel}, work_root=tmp_path)
        with pytest.raises(LaunchFailed) as exc_info:
            runner.activity(agent_id)
        assert sentinel not in str(exc_info.value)
        assert len(first.requests) == 1
        assert second.requests == []


def test_activity_redacts_key_and_tokens_in_text(tmp_path: Path) -> None:
    sentinel = "crsr-activity-secret-5e4d3c"
    with CursorApiFake() as fake:
        agent_id = fake.create_agent()
        fake.set_conversation(
            agent_id,
            [
                _assistant("m-1", f"The key is {sentinel} here."),
                _assistant("m-2", "Sent Bearer abc.def to the API."),
                _assistant("m-3", "Header was Basic Zm9v today."),
                _assistant("m-4", "Sent Bearer\n  abc.def to the API."),
                _assistant("m-5", 'Sent Bearer\n  abc.def\nqa-observation: {"kind":"x"}\nok'),
            ],
        )
        runner = _make_runner(fake.base_url, env={DEFAULT_KEY_ENV: sentinel}, work_root=tmp_path)

        entries = runner.activity(agent_id)

        assert [entry.text for entry in entries] == [
            "The key is <redacted> here.",
            "Sent <redacted> to the API.",
            "Header was <redacted> today.",
            "Sent <redacted> to the API.",
            'Sent <redacted>\nqa-observation: {"kind":"x"}\nok',
        ]
        assert sentinel not in repr([(entry.id, entry.kind, entry.text) for entry in entries])


@pytest.mark.parametrize("status", [404, 405, 501])
def test_activity_returns_empty_when_conversation_is_absent(tmp_path: Path, status: int) -> None:
    with CursorApiFake() as fake:
        runner = _make_runner(fake.base_url, work_root=tmp_path)
        fake.queue_response(status, {"error": {"code": "x", "message": "no"}})
        assert runner.activity("bc-1") == []
        assert len(fake.requests) == 1


def test_activity_of_an_unknown_agent_is_empty(tmp_path: Path) -> None:
    with CursorApiFake() as fake:
        runner = _make_runner(fake.base_url, work_root=tmp_path)
        assert runner.activity("bc-missing") == []
        assert [r.path for r in fake.requests] == ["/v0/agents/bc-missing/conversation"]


@pytest.mark.parametrize(
    "body",
    [
        "<html>bad gateway</html>",
        "[]",
        {},
        {"messages": "nope"},
        {"messages": None},
        {"messages": {"m-1": _assistant("m-1", "dict, not list")}},
        b"{" + b" " * (1024 * 1024) + b"}",
    ],
    ids=["html", "array", "empty", "string", "null", "dict", "oversize"],
)
def test_activity_returns_empty_on_unrecognized_payload(tmp_path: Path, body: Any) -> None:
    with CursorApiFake() as fake:
        runner = _make_runner(fake.base_url, work_root=tmp_path)
        fake.queue_response(200, body)
        assert runner.activity("bc-1") == []


class _EnvChangingOpener:
    def __init__(self, inner: Any, environ: dict[str, str], replacement: dict[str, str]) -> None:
        self._inner = inner
        self._environ = environ
        self._replacement = replacement

    def open(self, req: Any, timeout: float | None = None) -> Any:
        self._environ.clear()
        self._environ.update(self._replacement)
        return self._inner.open(req, timeout=timeout)


@pytest.mark.parametrize("replacement", [{}, {DEFAULT_KEY_ENV: "crsr-rotated-key"}], ids=["cleared", "rotated"])
@pytest.mark.parametrize("status", [404, 405, 501])
def test_activity_absent_ignores_key_changes_during_the_call(
    tmp_path: Path, status: int, replacement: dict[str, str]
) -> None:
    environ = {DEFAULT_KEY_ENV: "crsr-request-key"}
    with CursorApiFake() as fake:
        runner = _make_runner(fake.base_url, env=environ, work_root=tmp_path)
        runner._opener = _EnvChangingOpener(runner._opener, environ, replacement)
        fake.queue_response(status, {"error": {"code": "x", "message": "no"}})
        assert runner.activity("bc-1") == []
        assert [r.header("Authorization") for r in fake.requests] == ["Bearer crsr-request-key"]


@pytest.mark.parametrize("replacement", [{}, {DEFAULT_KEY_ENV: "crsr-rotated-key"}], ids=["cleared", "rotated"])
def test_activity_redacts_the_key_it_sent_when_the_key_changes_during_the_call(
    tmp_path: Path, replacement: dict[str, str]
) -> None:
    sent = "crsr-request-key"
    environ = {DEFAULT_KEY_ENV: sent}
    with CursorApiFake() as fake:
        agent_id = fake.create_agent()
        fake.set_conversation(agent_id, [_assistant("m-1", f"The key is {sent} here.")])
        runner = _make_runner(fake.base_url, env=environ, work_root=tmp_path)
        runner._opener = _EnvChangingOpener(runner._opener, environ, replacement)
        assert runner.activity(agent_id) == [ActivityEntry("m-1", "assistant", "The key is <redacted> here.")]
