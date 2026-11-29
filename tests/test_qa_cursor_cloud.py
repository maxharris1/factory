from __future__ import annotations

from collections.abc import Mapping
import logging
from pathlib import Path
import socket
import time
import traceback
from typing import Any

import pytest

from lib import qa_runners
from lib.qa_runners import LaunchError, LaunchFailed, RunnerOutage, UsageLimit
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
)
from tests.cursor_api_fake import (
    CursorApiFake,
    RECORDED_INVALID_API_KEY_RESPONSE,
    RECORDED_UNKNOWN_ENV_RESPONSE,
)


def _closed_local_base_url() -> str:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    return f"http://127.0.0.1:{port}"


def _make_runner(
    api_base: str,
    *,
    env: dict[str, str] | None = None,
    key_env: str = DEFAULT_KEY_ENV,
    timeout_seconds: float = 2.0,
) -> CursorCloudRunner:
    config = CursorCloudConfig(
        api_base=api_base,
        key_env=key_env,
        timeout_seconds=timeout_seconds,
    )
    environ = {key_env: "test-cursor-key"} if env is None else env
    return CursorCloudRunner(config, environ=environ)


def test_cursor_cloud_not_yet_registered() -> None:
    assert RUNNER_NAME not in qa_runners.registered()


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
    runner = _make_runner(_closed_local_base_url())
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


def _capture_ping_error(runner: CursorCloudRunner) -> LaunchError:
    try:
        runner.ping()
    except LaunchError as exc:
        return exc
    pytest.fail("expected ping() to raise LaunchError")


def test_failed_call_leaks_no_key_or_authorization_header(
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

        runner = _make_runner(primary.base_url, env={DEFAULT_KEY_ENV: sentinel})
        closed_runner = _make_runner(_closed_local_base_url(), env={DEFAULT_KEY_ENV: sentinel})

        scenarios: list[tuple[CursorCloudRunner, type[LaunchError]]] = [
            (runner, LaunchFailed),
            (runner, LaunchFailed),
            (runner, RunnerOutage),
            (runner, UsageLimit),
            (runner, LaunchFailed),
            (runner, LaunchFailed),
            (closed_runner, RunnerOutage),
        ]

        for target_runner, expected_exc in scenarios:
            exc = _capture_ping_error(target_runner)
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

        assert len(primary.requests) == 6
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
