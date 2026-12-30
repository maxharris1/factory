from __future__ import annotations

import contextlib
import dataclasses
import json
import os
import re
import shutil
import socket
import ssl
import subprocess
import sys
import threading
import traceback
import warnings
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import get_args

import pytest

from lib.commands import route_probe
from lib.commands.route_probe import (
    CONFIG_CAP, Origin, PairDiagnosis, Probe, ProbeRefusal, ProbeResult, approved_origin, diagnose_pair, fetch,
    load_config, load_http_env, load_orch, remote_availability,
)
from tests.loopback import port_of, reserved_port

OK = b"HTTP/1.0 200 OK\r\n\r\n{}"


@contextlib.contextmanager
def _server(reply: bytes, tls: ssl.SSLContext | None = None) -> Iterator[tuple[int, list[bytes]]]:
    seen: list[bytes] = []

    def answer() -> None:
        with contextlib.suppress(OSError):
            raw, _ = sock.accept()
            raw.settimeout(5)
            with raw, tls.wrap_socket(raw, server_side=True) if tls else raw as conn:
                seen.append(conn.recv(65536))
                conn.sendall(reply)

    with reserved_port() as sock:
        sock.listen()
        sock.settimeout(5)
        thread = threading.Thread(target=answer)
        thread.start()
        try:
            yield port_of(sock), seen
        finally:
            thread.join()


@contextlib.contextmanager
def _canary() -> Iterator[socket.socket]:
    with reserved_port() as sock:
        sock.listen()
        sock.setblocking(False)
        yield sock


def _untouched(canary: socket.socket) -> bool:
    try:
        canary.accept()[0].close()
    except BlockingIOError:
        return True
    return False


def _local(port: int, timeout: float = 5) -> Probe:
    return fetch(approved_origin("local", f"http://127.0.0.1:{port}"), timeout=timeout)


def _remote(port: int, timeout: float = 5) -> Probe:
    return fetch(approved_origin("remote", f"https://127.0.0.1:{port}"), timeout=timeout)


@pytest.fixture(scope="module")
def certs(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Path]:
    if shutil.which("openssl") is None:
        pytest.skip("needs the openssl CLI")
    root = tmp_path_factory.mktemp("certs")
    pems = {}
    for name, san in (("loopback", "IP:127.0.0.1"), ("mismatch", "DNS:mismatch.invalid")):
        pems[name] = root / f"{name}.pem"
        subprocess.run(
            ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2", "-subj", "/CN=route-probe-test",
             "-addext", f"subjectAltName={san}", "-keyout", str(pems[name]), "-out", str(root / "cert")],
            check=True, capture_output=True,
        )
        with pems[name].open("ab") as pem:
            pem.write((root / "cert").read_bytes())
    return pems


def _tls(pem: Path) -> ssl.SSLContext:
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(pem)
    return context


@pytest.fixture
def ambient_proxy(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[socket.socket]:
    netrc = tmp_path / ".netrc"
    netrc.write_text("machine 127.0.0.1 login canary password canary\n")
    netrc.chmod(0o600)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("NETRC", str(netrc))
    with _canary() as canary:
        for name in ("http_proxy", "https_proxy", "all_proxy"):
            monkeypatch.setenv(name, f"http://127.0.0.1:{port_of(canary)}")
            monkeypatch.setenv(name.upper(), f"http://127.0.0.1:{port_of(canary)}")
        monkeypatch.delenv("no_proxy", raising=False)
        monkeypatch.delenv("NO_PROXY", raising=False)
        yield canary


@pytest.mark.parametrize(("vantage", "url", "host", "port"), [
    ("remote", "https://status.example", "status.example", 443),
    ("remote", "https://status.example/", "status.example", 443),
    ("remote", "https://status.example:8443", "status.example", 8443),
    ("local", "http://127.0.0.1:8787", "127.0.0.1", 8787),
    ("local", "http://127.0.0.1:8787/", "127.0.0.1", 8787),
    ("local", "http://[::1]:8787", "::1", 8787),
    ("local", "http://100.64.0.0:1024", "100.64.0.0", 1024),
    ("local", "http://100.127.255.255:65535", "100.127.255.255", 65535),
])
def test_origin_accepts(vantage: str, url: str, host: str, port: int) -> None:
    origin = approved_origin(vantage, url)
    assert (origin.vantage, origin.host, origin.port) == (vantage, host, port)


@pytest.mark.parametrize(("vantage", "url"), [
    ("remote", "http://status.example"),
    ("remote", "status.example"),
    ("remote", "https://"),
    ("remote", "https://status.example/x"),
    ("remote", "https://status.example//"),
    ("remote", "https://status.example/status.json"),
    ("remote", "https://user@status.example"),
    ("remote", "https://user:canary@status.example"),
    ("remote", "https://@status.example"),
    ("remote", "https://status.example?a=1"),
    ("remote", "https://status.example/?"),
    ("remote", "https://status.example#a"),
    ("remote", "https://status.example/#"),
    ("remote", "https://status.example/%2F"),
    ("remote", "https://status%2eexample"),
    ("remote", "https://status.example:0"),
    ("remote", "https://status.example:65536"),
    ("remote", "https://status.example:"),
    ("remote", "https://status.example:x"),
    ("remote", "https://status.example\\.other.example"),
    ("remote", "https://status..example"),
    ("remote", f"https://{'a' * 64}.example"),
    ("remote", "https://[::1"),
    ("remote", "https://status.example[::1]"),
    ("remote", "https://[::1]status.example"),
    ("remote", "https://[v1.example]"),
    ("remote", "https://status.\u212aexample"),
    ("remote", " https://status.example"),
    ("remote", "https://status.example\n"),
    ("remote", "https://status.exa\tmple"),
    ("local", "https://127.0.0.1:8787"),
    ("local", "http://localhost:8787"),
    ("local", "http://8.8.8.8:8787"),
    ("local", "http://0.0.0.0:8787"),
    ("local", "http://192.168.1.1:8787"),
    ("local", "http://100.63.255.255:8787"),
    ("local", "http://100.128.0.0:8787"),
    ("local", "http://127.0.0.1"),
    ("local", "http://127.0.0.1:1023"),
    ("local", "http://127.0.0.1:65536"),
    ("local", "http://127.0.0.1:8787/x"),
    ("local", "http://user:canary@127.0.0.1:8787"),
    ("local", "http://127.0.0.1:8787?a=1"),
    ("local", "http://127.0.0.1:8787#a"),
    ("local", "http://[::1%25lo]:8787"),
    ("local", "http://dashboard.example[::1]:8787"),
    ("local", "http://[::1]dashboard.example:8787"),
    ("local", "http://[::1][::1]:8787"),
    ("other", "https://status.example"),
])
def test_origin_refusals(vantage: str, url: str) -> None:
    with pytest.raises(ProbeRefusal) as refused:
        approved_origin(vantage, url)
    assert str(refused.value) == "origin_refused"
    assert refused.value.__suppress_context__ or refused.value.__context__ is None


@pytest.mark.parametrize("fields", [
    ("remote", "http", "status.example", 443),
    ("remote", "https", "user@status.example", 443),
    ("remote", "https", "status.example/x", 443),
    ("remote", "https", "status.example", 0),
    ("local", "https", "127.0.0.1", 8787),
    ("local", "http", "8.8.8.8", 8787),
    ("local", "http", "::1%lo", 8787),
    ("local", "http", "127.0.0.1", 80),
    ("other", "https", "status.example", 443),
    ("remote", "https", "status.example", 443),
    ("local", "http", "127.0.0.1", 8787),
])
def test_origin_cannot_be_built_directly(fields: tuple[str, str, str, int]) -> None:
    with pytest.raises(ProbeRefusal, match="^origin_refused$"):
        Origin(*fields)


def test_approved_origin_cannot_be_rewritten() -> None:
    origin = approved_origin("local", "http://127.0.0.1:8787")
    with pytest.raises(ProbeRefusal, match="^origin_refused$"):
        dataclasses.replace(origin, port=8788)


def test_fetch_refuses_a_raw_url_before_connecting() -> None:
    with _canary() as canary:
        with pytest.raises(TypeError):
            fetch(f"http://127.0.0.1:{port_of(canary)}", timeout=5)
        assert _untouched(canary)


def test_fixed_request_ignores_proxy_and_netrc(ambient_proxy: socket.socket) -> None:
    with _server(OK) as (port, seen):
        assert _local(port).outcome == "http_response"
    assert _untouched(ambient_proxy)
    assert seen == [
        b"GET /status.json HTTP/1.1\r\n"
        b"Host: 127.0.0.1:%d\r\n"
        b"Accept: application/json\r\n"
        b"User-Agent: factory-route-probe\r\n"
        b"Connection: close\r\n\r\n" % port
    ]


@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
def test_redirect_not_followed(status: int) -> None:
    with _canary() as target:
        reply = f"HTTP/1.0 {status} Moved\r\nLocation: http://127.0.0.1:{port_of(target)}/status.json\r\n\r\nbody"
        with _server(reply.encode()) as (port, _):
            probe = _local(port)
        assert (probe.outcome, probe.http_class, probe.body) == ("redirect_refused", "http_3xx", b"")
        assert _untouched(target)


@pytest.mark.parametrize("interim", [100, 102, 103, 199])
@pytest.mark.parametrize(("final", "outcome", "http_class", "body"), [
    (b"302 Found\r\nLocation: /login", "redirect_refused", "http_3xx", b""),
    (b"200 OK", "http_response", "http_200", b"{}"),
])
def test_final_status_decides_after_interim(
    interim: int, final: bytes, outcome: str, http_class: str, body: bytes,
) -> None:
    hints = b"HTTP/1.1 %d Interim\r\nLink: </a>\r\n\r\n" % interim
    with _server(hints * 2 + b"HTTP/1.1 " + final + b"\r\nContent-Length: 2\r\n\r\n{}") as (port, _):
        probe = _local(port)
    assert (probe.outcome, probe.http_class, probe.body) == (outcome, http_class, body)


@pytest.mark.parametrize("reply", [
    b"HTTP/1.1 103 Early Hints\r\n\r\n",
    b"HTTP/1.1 103 Early Hints\r\n\r\n" * 100 + OK,
], ids=["no-final", "flood"])
def test_interim_replies_are_not_a_result(reply: bytes) -> None:
    with _server(reply) as (port, _):
        assert _local(port).outcome == "transport_error"


def test_strict_context_attributes() -> None:
    context = route_probe._strict_context()
    assert context.verify_mode == ssl.CERT_REQUIRED
    assert context.check_hostname is True
    assert context.minimum_version >= ssl.TLSVersion.TLSv1_2


def test_untrusted_cert_is_tls_error(certs: dict[str, Path]) -> None:
    with _server(OK, _tls(certs["loopback"])) as (port, seen):
        probe = _remote(port)
    assert (probe.outcome, probe.http_class, probe.body) == ("tls_error", "none", b"")
    assert probe.server_signal == "none"
    assert seen == []


def test_trusted_cert_reads(
    certs: dict[str, Path], monkeypatch: pytest.MonkeyPatch, ambient_proxy: socket.socket,
) -> None:
    monkeypatch.setenv("SSL_CERT_FILE", str(certs["loopback"]))
    with _server(OK, _tls(certs["loopback"])) as (port, seen):
        probe = _remote(port)
    assert (probe.outcome, probe.http_class, probe.body) == ("http_response", "http_200", b"{}")
    assert seen[0].startswith(b"GET /status.json HTTP/1.1\r\n")
    assert _untouched(ambient_proxy)


def test_hostname_mismatch_is_tls_error(certs: dict[str, Path], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SSL_CERT_FILE", str(certs["mismatch"]))
    with _server(OK, _tls(certs["mismatch"])) as (port, seen):
        assert _remote(port).outcome == "tls_error"
    assert seen == []


@pytest.mark.filterwarnings("ignore:ssl.TLSVersion:DeprecationWarning")
def test_tls_below_1_2_refused(certs: dict[str, Path], monkeypatch: pytest.MonkeyPatch) -> None:
    def pinned(context: ssl.SSLContext) -> ssl.SSLContext:
        context.set_ciphers("DEFAULT:@SECLEVEL=0")
        context.minimum_version = context.maximum_version = ssl.TLSVersion.TLSv1_1
        return context

    server = pinned(_tls(certs["loopback"]))
    with _server(OK, server) as (port, _), socket.create_connection(("127.0.0.1", port), 5) as raw:
        try:
            pinned(ssl.create_default_context(cafile=str(certs["loopback"]))).wrap_socket(
                raw, server_hostname="127.0.0.1").close()
        except ssl.SSLError:
            pytest.skip("this OpenSSL cannot offer TLS 1.1")

    monkeypatch.setenv("SSL_CERT_FILE", str(certs["loopback"]))
    with _server(OK, server) as (port, seen):
        assert _remote(port).outcome == "tls_error"
    assert seen == []


def test_plain_tcp_on_https_is_tls_error() -> None:
    with _server(OK) as (port, _):
        assert _remote(port).outcome == "tls_error"


@pytest.mark.parametrize("probe", [_local, _remote], ids=["http", "tls-handshake"])
def test_timeout_is_separate(probe) -> None:
    with _canary() as silent:
        assert probe(port_of(silent), timeout=0.3).outcome == "timeout"


@pytest.mark.parametrize("probe", [_local, _remote], ids=["http", "https"])
def test_refused_connect_is_transport_error(probe, monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*_args: object, **_kwargs: object) -> socket.socket:
        raise ConnectionRefusedError

    monkeypatch.setattr(socket, "create_connection", refuse)
    assert probe(8787).outcome == "transport_error"


def test_non_http_reply_is_transport_error() -> None:
    with _server(b"not http\r\n") as (port, _):
        assert _local(port).outcome == "transport_error"


@pytest.mark.parametrize(("status", "http_class"), [
    (200, "http_200"), (204, "http_2xx"), (400, "http_4xx"), (401, "http_401"),
    (403, "http_403"), (404, "http_4xx"), (500, "http_5xx"), (503, "http_503"), (600, "http_other"),
])
def test_http_classes(status: int, http_class: str) -> None:
    with _server(b"HTTP/1.0 %d X\r\n\r\n" % status) as (port, _):
        probe = _local(port)
    assert (probe.outcome, probe.http_class) == ("http_response", http_class)


@pytest.mark.parametrize(("status", "headers", "signal"), [
    (200, [], "none"),
    (204, [" \t"], "none"),
    (503, ["factory-dashboard "], "dashboard_server"),
    (200, ["factory-dashboard/1.2"], "dashboard_server"),
    (503, ["nginx"], "proxy_or_other"),
    (302, ["factory-dashboard-proxy"], "proxy_or_other"),
    (503, ["factory-dashboard", "factory-dashboard"], "proxy_or_other"),
    (503, ["factory-dashboard/é"], "proxy_or_other"),
    (200, ["canary"], "proxy_or_other"),
])
def test_server_signal_classification(
    status: int, headers: list[str], signal: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(route_probe, "_now", lambda: datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC))
    fields = "".join(f"Server: {value}\r\n" for value in headers)
    with _server(f"HTTP/1.0 {status} X\r\n{fields}\r\n".encode("latin-1")) as (port, _):
        probe = _local(port)
    assert probe.observed_at == "2026-01-02T03:04:05Z"
    assert probe.server_signal == signal
    assert "canary" not in repr(probe) + repr(vars(probe))


@pytest.mark.parametrize(("size", "outcome", "kept"), [
    (1024 * 1024, "http_response", 1024 * 1024),
    (1024 * 1024 + 1, "oversize_body", 0),
])
def test_body_cap(size: int, outcome: str, kept: int) -> None:
    with _server(b"HTTP/1.0 200 OK\r\nServer: factory-dashboard\r\n\r\n" + b"x" * size) as (port, _):
        probe = _local(port)
    assert (probe.outcome, len(probe.body)) == (outcome, kept)
    assert probe.server_signal == "dashboard_server"


def test_probe_repr_hides_the_body() -> None:
    with _server(b"HTTP/1.0 200 OK\r\n\r\ncanary") as (port, _):
        probe = _local(port)
    assert probe.body == b"canary"
    assert "canary" not in repr(probe)


GENERATED = "1970-01-01T00:00:01Z"
SNAPSHOT = {"schema": "factory-dashboard/v1", "generated_at": GENERATED, "generated_at_epoch": 1, "extra": "canary"}
VALID = json.dumps(SNAPSHOT).encode()


@pytest.mark.parametrize("vantage", ["remote", "local"])
def test_classify_outcomes(vantage: str) -> None:
    cases = [
        ("transport_error", "none", "none", "transport_error"),
        ("tls_error", "none", "none", "tls_error"),
        ("timeout", "none", "none", "timeout"),
        ("redirect_refused", "http_3xx", "proxy_or_other", "redirect_refused"),
        ("oversize_body", "http_200", "none", "oversize_body"),
        ("http_response", "http_401", "dashboard_server", "auth_challenge"),
        ("http_response", "http_403", "none", "auth_challenge"),
        ("http_response", "http_503", "dashboard_server", "service_unavailable"),
        ("http_response", "http_503", "proxy_or_other", "service_unavailable"),
        ("http_response", "http_200", "dashboard_server", "valid_read"),
        ("http_response", "http_200", "none", "invalid_payload"),
        *[("http_response", code, "none", "unexpected_http")
          for code in ("http_2xx", "http_4xx", "http_5xx", "http_other")],
    ]
    outcomes = set()
    for raw, code, signal, expected in cases:
        body = b"canary" if expected == "invalid_payload" else VALID
        result = route_probe.classify(Probe(vantage, raw, code, GENERATED, body, server_signal=signal))
        assert (result.vantage, result.outcome, result.http_class) == (vantage, expected, code)
        assert (result.server_signal, result.observed_at) == (signal, GENERATED)
        assert not hasattr(result, "body") and "canary" not in repr(result)
        if expected != "valid_read":
            assert (result.snapshot_at, result.freshness_age_seconds) == (None, None)
            assert (result.freshness, result.poller_health) == ("unknown", "none")
        outcomes.add(result.outcome)
    assert outcomes == set(get_args(route_probe.Classification))
    with pytest.raises(dataclasses.FrozenInstanceError):
        result.outcome = "timeout"


@pytest.mark.parametrize(("age", "state", "expected", "health"), [
    (0, "ok", "fresh", "ok"),
    (180, "late", "fresh", "late"),
    (181, "ok", "stale", "ok"),
    (-30, None, "fresh", "none"),
    (-31, "ok", "unknown", "ok"),
    (0, "stale", "stale", "stale"),
    (-31, "stale", "stale", "stale"),
    (181, "unknown", "stale", "unknown"),
    (0, "unknown", "unknown", "unknown"),
    (0, "canary", "unknown", "unknown"),
    (0, "none", "unknown", "unknown"),
])
def test_classify_utc_freshness_and_payload_validation(age: int, state: str | None, expected: str, health: str) -> None:
    observed = datetime.fromtimestamp(1 + age, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    data = dict(SNAPSHOT, generated_at_epoch=1.75)
    if state is not None:
        data["poller"] = {"health": {"state": state}}
    probe = Probe("local", "http_response", "http_200", observed, json.dumps(data).encode())
    result = route_probe.classify(probe)
    assert (result.outcome, result.snapshot_at, result.freshness_age_seconds) == ("valid_read", GENERATED, age)
    assert (result.freshness, result.poller_health) == (expected, health)
    assert "canary" not in repr(result)


def test_classify_custom_cutoff() -> None:
    probe = Probe("local", "http_response", "http_200", "1970-01-01T00:00:12Z", VALID)
    assert route_probe.classify(probe).freshness == "fresh"
    assert route_probe.classify(probe, stale_after=10).freshness == "stale"


@pytest.mark.parametrize(("field", "value"), [
    ("schema", "factory-dashboard/v2"),
    ("poller", None),
    ("poller", {"health": []}),
    ("poller", {"health": {"state": None}}),
    ("poller", {"health": {"state": 1}}),
    *(("generated_at_epoch", epoch) for epoch in (None, True, "1", 2, 0.99, 10**400)),
    *(("generated_at", stamp) for stamp in (
        None, GENERATED[:-1], GENERATED[:-1] + "z", GENERATED[:-1] + "+00:00",
        "1969-12-31T19:00:01-05:00", "1970-02-30T00:00:01Z", "1970-1-01T00:00:01Z",
    )),
])
def test_classify_invalid_field(field: str, value: object) -> None:
    body = json.dumps(SNAPSHOT | {field: value}).encode()
    result = route_probe.classify(Probe("remote", "http_response", "http_200", GENERATED, body))
    assert (result.outcome, result.freshness) == ("invalid_payload", "unknown")


@pytest.mark.parametrize("body", [
    *(json.dumps({k: v for k, v in SNAPSHOT.items() if k != key}).encode()
      for key in ("schema", "generated_at", "generated_at_epoch")),
    VALID.replace(b'"canary"', b'{"dup":0,"dup":1}'),
    VALID.replace(b'"canary"', b"NaN"),
    VALID.replace(b'"canary"', b"Infinity"),
    VALID.replace(b"canary", b"\xff"),
    pytest.param(VALID.replace(b'"canary"', b"[" * 60000 + b"]" * 60000), id="deep-nesting"),
    VALID.replace(b": 1,", b": 1e999,"),
    b"[]",
])
def test_classify_invalid_payload(body: bytes) -> None:
    result = route_probe.classify(Probe("remote", "http_response", "http_200", GENERATED, body))
    assert (result.outcome, result.freshness) == ("invalid_payload", "unknown")
    assert "canary" not in repr(result)


@pytest.mark.parametrize("field", ["outcome", "http_class", "observed_at", "server_signal", "vantage"])
def test_classify_refuses_unbounded_metadata(field: str) -> None:
    probe = Probe("remote", "http_response", "http_200", GENERATED, VALID)
    with pytest.raises(ProbeRefusal, match="^internal$"):
        route_probe.classify(dataclasses.replace(probe, **{field: "canary"}))


def _verdict(outcome: str, freshness: str) -> str:
    if outcome == "valid_read":
        return {"fresh": "available", "stale": "stale", "unknown": "unverified"}[freshness]
    return "auth_gated" if outcome == "auth_challenge" else "unavailable"


def test_remote_availability_matrix() -> None:
    def result(vantage: str, outcome: str, freshness: str = "unknown") -> ProbeResult:
        return ProbeResult(vantage, outcome, "none", "none", GENERATED, freshness=freshness)

    locals_ = [
        result("local", "auth_challenge"),
        result("local", "valid_read", "fresh"),
        result("local", "service_unavailable"),
    ]
    for outcome in get_args(route_probe.Classification):
        for freshness in get_args(route_probe.Freshness):
            remote = result("remote", outcome, freshness)
            for rows in ([remote], *([remote, local] for local in locals_), *([local, remote] for local in locals_)):
                assert remote_availability(rows) == _verdict(outcome, freshness), rows

    for rows in ([], *([local] for local in locals_)):
        assert remote_availability(rows) == "unverified", rows

    fresh = result("remote", "valid_read", "fresh")
    for rows in ([fresh, fresh], [fresh, result("remote", "service_unavailable")]):
        with pytest.raises(ProbeRefusal, match="^internal$"):
            remote_availability(rows)


def _expected_local_health(local: ProbeResult | None) -> str:
    if local is None:
        return "unverified"
    if local.outcome == "auth_challenge":
        return "auth_gated"
    if local.outcome != "valid_read":
        return "unavailable"
    return {"fresh": "fresh", "stale": "stale", "unknown": "unverified"}[local.freshness]


def _expected_pair(remote: ProbeResult | None, local: ProbeResult | None) -> PairDiagnosis:
    avail = _verdict(remote.outcome, remote.freshness) if remote is not None else "unverified"
    local_health = _expected_local_health(local)
    if avail == "unavailable":
        assert remote is not None
        if local_health == "unavailable":
            diagnosis = "remote_unavailable_local_unavailable"
        elif local_health == "auth_gated":
            diagnosis = {
                "service_unavailable": "remote_503_local_auth_challenge",
                "timeout": "remote_timeout_local_auth_challenge",
                "tls_error": "remote_tls_error_local_auth_challenge",
            }.get(remote.outcome, "remote_unavailable_local_auth_challenge")
        elif local_health == "stale":
            diagnosis = (
                "remote_503_local_stale_health"
                if remote.outcome == "service_unavailable"
                else "remote_unavailable_local_stale_health"
            )
        elif local_health == "fresh":
            diagnosis = (
                "remote_503_local_fresh"
                if remote.outcome == "service_unavailable"
                else "remote_unavailable_local_fresh"
            )
        else:
            diagnosis = (
                "remote_503_local_unverified"
                if remote.outcome == "service_unavailable"
                else "remote_unavailable_local_unverified"
            )
    elif avail == "stale" or local_health == "stale":
        diagnosis = "stale_health"
    elif avail == "available":
        if local is None:
            diagnosis = "remote_only_healthy"
        elif local_health == "fresh":
            diagnosis = "both_vantages_healthy"
        elif local_health == "auth_gated":
            diagnosis = "remote_healthy_local_auth_challenge"
        else:
            diagnosis = "remote_healthy_local_degraded"
    elif avail == "auth_gated":
        diagnosis = "remote_auth_gated_local_unavailable" if local_health == "unavailable" else "remote_auth_gated"
    elif local_health == "auth_gated":
        diagnosis = "local_auth_only_remote_unverified"
    elif local_health == "unavailable":
        diagnosis = "local_only_unavailable_remote_unverified"
    elif local_health == "fresh":
        diagnosis = "local_only_remote_unverified"
    elif remote is not None and local is None:
        diagnosis = "remote_unverified"
    else:
        diagnosis = "both_vantages_unverified"

    actions = {
        "both_vantages_healthy": "none",
        "remote_only_healthy": "none",
        "remote_503_local_auth_challenge": "stop_do_not_resubmit_use_authenticated_fallback",
        "remote_503_local_stale_health": "stop_do_not_resubmit_inspect_host",
        "remote_503_local_fresh": "use_authenticated_fallback_and_inspect_proxy",
        "remote_503_local_unverified": "stop_do_not_resubmit_use_authenticated_fallback",
        "remote_timeout_local_auth_challenge": "stop_do_not_resubmit_use_authenticated_fallback",
        "remote_tls_error_local_auth_challenge": "inspect_tls_or_proxy_config",
        "remote_unavailable_local_auth_challenge": "stop_do_not_resubmit_use_authenticated_fallback",
        "remote_unavailable_local_stale_health": "stop_do_not_resubmit_inspect_host",
        "remote_unavailable_local_fresh": "use_authenticated_fallback_and_inspect_proxy",
        "remote_unavailable_local_unavailable": "stop_do_not_resubmit_inspect_host",
        "remote_unavailable_local_unverified": "stop_do_not_resubmit_use_authenticated_fallback",
        "stale_health": "stop_do_not_resubmit_inspect_host",
        "remote_healthy_local_auth_challenge": "use_authenticated_fallback",
        "remote_healthy_local_degraded": "inspect_local_service",
        "remote_auth_gated": "use_authenticated_fallback",
        "remote_auth_gated_local_unavailable": "inspect_local_service",
        "local_auth_only_remote_unverified": "probe_remote_or_use_authenticated_fallback",
        "local_only_unavailable_remote_unverified": "stop_do_not_resubmit_inspect_host",
        "local_only_remote_unverified": "probe_remote_or_use_authenticated_fallback",
        "both_vantages_unverified": "stop_do_not_resubmit_use_authenticated_fallback",
        "remote_unverified": "stop_do_not_resubmit_use_authenticated_fallback",
    }
    return PairDiagnosis(avail, local_health, diagnosis, actions[diagnosis])


def test_diagnose_pair_matrix() -> None:
    def result(vantage: str, outcome: str, freshness: str) -> ProbeResult:
        return ProbeResult(vantage, outcome, "none", "none", GENERATED, freshness=freshness)

    remotes: list[ProbeResult | None] = [
        None,
        *(result("remote", outcome, freshness)
          for outcome in get_args(route_probe.Classification)
          for freshness in get_args(route_probe.Freshness)),
    ]
    locals_: list[ProbeResult | None] = [
        None,
        *(result("local", outcome, freshness)
          for outcome in get_args(route_probe.Classification)
          for freshness in get_args(route_probe.Freshness)),
    ]
    diagnoses, actions = set(), set()
    for remote in remotes:
        for local in locals_:
            rows = [item for item in (remote, local) if item is not None]
            expected = _expected_pair(remote, local)
            pair = diagnose_pair(rows)
            assert pair == expected, rows
            assert pair.remote_availability == remote_availability(rows)
            if remote is not None and local is not None:
                assert diagnose_pair([local, remote]) == pair
            diagnoses.add(pair.diagnosis)
            actions.add(pair.next_action)

    assert diagnoses == set(get_args(route_probe.Diagnosis))
    assert actions == set(get_args(route_probe.NextAction))
    assert diagnose_pair([]) == PairDiagnosis(
        "unverified", "unverified", "both_vantages_unverified", "stop_do_not_resubmit_use_authenticated_fallback",
    )
    with pytest.raises(dataclasses.FrozenInstanceError):
        diagnose_pair([]).diagnosis = "stale_health"

    fresh_remote = result("remote", "valid_read", "fresh")
    fresh_local = result("local", "valid_read", "fresh")
    for bad in (
        [None],
        ["remote"],
        "remote",
        [fresh_remote, fresh_remote],
        [fresh_local, fresh_local],
        [dataclasses.replace(fresh_remote, vantage="canary")],
        [dataclasses.replace(fresh_remote, outcome="canary")],
        [dataclasses.replace(fresh_local, freshness="canary")],
    ):
        with pytest.raises(ProbeRefusal, match="^internal$"):
            diagnose_pair(bad)


REMOTE = approved_origin("remote", "https://canary.example")
LOCAL = approved_origin("local", "http://100.64.0.9:8787")
LOOPBACK = approved_origin("local", "http://127.0.0.1:8787")
ORCH = b"""\
poll_seconds: 30
trusted_logins:
  maxharris1: [grok-bot]
projects:
"""
ENV = b"TAILNET_IP=100.64.0.9\n"
OTHERS = b"OTHER_ONE=canary\nOTHER_TWO=canary\n"


def _project(repo: str, url: str | None) -> bytes:
    evidence = f"      evidence_url: {url}\n" if url else ""
    return f"""\
  - repo: owner/{repo}
    qa_storage:
      bucket: factory-qa-owner
      region: us-east-1
      access_key_env: QA_S3_KEY_ID
      secret_key_env: QA_S3_SECRET
      evidence_root: /srv/factory/qa-evidence
{evidence}""".encode()


ONE_PROJECT = ORCH + _project("one", "https://canary.example")


def _source(tmp_path: Path, raw: bytes) -> Path:
    path = tmp_path / "canary-source.yml"
    path.write_bytes(raw)
    return path


def _refused(label: str, load: Callable[..., object], *args: object, **kwargs: object) -> None:
    with pytest.raises(ProbeRefusal) as refused:
        load(*args, **kwargs)
    assert refused.value.args == (label,)
    assert refused.value.__suppress_context__ or refused.value.__context__ is None
    assert label != "config_invalid" or refused.value.__context__ is None


@pytest.mark.parametrize("load", [load_config, load_orch, load_http_env])
def test_unreadable_source(load: Callable[[Path], object], tmp_path: Path) -> None:
    fifo = tmp_path / "canary-fifo"
    os.mkfifo(fifo)
    for path in (tmp_path / "canary-missing", tmp_path, fifo, Path("canary\0")):
        _refused("config_unreadable", load, path)


@pytest.mark.parametrize(("load", "raw"), [
    (load_config, b'{"remote": "https://canary.example"}'), (load_orch, ONE_PROJECT), (load_http_env, ENV),
])
def test_source_bytes(load: Callable[[Path], object], raw: bytes, tmp_path: Path) -> None:
    assert load(_source(tmp_path, raw + b"\n" * (CONFIG_CAP - len(raw))))
    for bad in (raw + b"\n" * (CONFIG_CAP + 1 - len(raw)), raw + b"\0", raw + b"#\xff"):
        _refused("config_invalid", load, _source(tmp_path, bad))


@pytest.mark.parametrize(("raw", "expected"), [
    (b'{"remote": "https://canary.example"}', {"remote": REMOTE}),
    (b'{"local": "http://100.64.0.9:8787/"}', {"local": LOCAL}),
    (b'{"local": "http://100.64.0.9:8787", "remote": "https://canary.example"}', {"remote": REMOTE, "local": LOCAL}),
    (b"{}", "no_origin"),
    (b"", "config_invalid"),
    (b"canary", "config_invalid"),
    (b'["https://canary.example"]', "config_invalid"),
    (b'{"remote": "https://canary.example", "remote": "https://canary.example"}', "config_invalid"),
    (b'{"remote": "https://canary.example", "canary": "x"}', "config_invalid"),
    (b'{"remote": ["https://canary.example"]}', "config_invalid"),
    (b'{"remote": null}', "config_invalid"),
    (b'{"remote": NaN}', "config_invalid"),
    (b'{"remote": ' + b"9" * 5000 + b"}", "config_invalid"),
    (b"[" * 60000, "config_invalid"),
    (b'{"remote": ""}', "origin_refused"),
    (b'{"remote": "http://canary.example"}', "origin_refused"),
    (b'{"remote": "https://canary.example/x"}', "origin_refused"),
    (b'{"remote": "https://user:canary@status.example"}', "origin_refused"),
    (b'{"remote": "https://canary.example", "local": "http://8.8.8.8:8787"}', "origin_refused"),
])
def test_config_loader(raw: bytes, expected: dict[str, Origin] | str, tmp_path: Path) -> None:
    path = _source(tmp_path, raw)
    if isinstance(expected, str):
        _refused(expected, load_config, path)
    else:
        assert load_config(path) == expected


@pytest.mark.parametrize(("raw", "expected"), [
    (ONE_PROJECT, {"remote": REMOTE}),
    (ONE_PROJECT + _project("two", "https://CANARY.example/") + _project("three", None), {"remote": REMOTE}),
    (ORCH + _project("one", None), "no_origin"),
    (ONE_PROJECT + _project("two", "https://other.example"), "ambiguous_origin"),
    (ORCH + _project("one", "https://canary.example/x"), "origin_refused"),
    (ORCH + _project("one", "https://canary.example//"), "origin_refused"),
    (ORCH + _project("one", "https://canary.example/?"), "origin_refused"),
    (ORCH + _project("one", "https://canary.example/#"), "origin_refused"),
    (ONE_PROJECT + _project("two", "https://canary.example//"), "origin_refused"),
    (ORCH + _project("one", "http://canary.example"), "config_invalid"),
    (ONE_PROJECT + b"      evidence_url: https://canary.example\n", "config_invalid"),
    (ONE_PROJECT + b"template: true\n", "config_invalid"),
    (ONE_PROJECT + b"canary: [\n", "config_invalid"),
    (b"", "config_invalid"),
])
def test_orch_loader(raw: bytes, expected: dict[str, Origin] | str, tmp_path: Path) -> None:
    path = _source(tmp_path, raw)
    if isinstance(expected, str):
        _refused(expected, load_orch, path)
    else:
        assert load_orch(path) == expected


@pytest.mark.usefixtures("local_overlay")
def test_orch_loader_reads_the_overlay(tmp_path: Path) -> None:
    path = _source(tmp_path, ORCH + _project("one", None))
    overlay = tmp_path / "canary-source.local.yml"
    entry = b"projects:\n  - repo: owner/one\n    qa_storage:\n      evidence_url: https://canary.example\n"
    overlay.write_bytes(entry)
    assert load_orch(path) == {"remote": REMOTE}
    repeated = entry + entry.removeprefix(b"projects:\n")
    for bad in (entry + b"#" * CONFIG_CAP, entry + b"#\xff", entry * 2, repeated, b"canary"):
        overlay.write_bytes(bad)
        _refused("config_invalid", load_orch, path)
    overlay.write_bytes(entry.replace(b".example", b".example//"))
    _refused("origin_refused", load_orch, path)
    path.write_bytes(ORCH + _project("one", "https://canary.example//"))
    overlay.write_bytes(entry)
    assert load_orch(path) == {"remote": REMOTE}
    overlay.unlink()
    overlay.symlink_to(tmp_path / "canary-missing")
    _refused("config_unreadable", load_orch, path)


@pytest.mark.usefixtures("local_overlay")
@pytest.mark.parametrize("swapped", ["canary-source.yml", "canary-source.local.yml"])
def test_orch_changed_after_the_read(swapped: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = _source(tmp_path, ONE_PROJECT)
    (tmp_path / "canary-source.local.yml").write_bytes(b"poll_seconds: 30\n")
    load_orch_yml = route_probe.load_orch_yml

    def swap(given: Path) -> object:
        new = tmp_path / "new"
        new.write_bytes(ORCH + _project("one", "https://replacement.example") + b"#" * CONFIG_CAP)
        new.replace(tmp_path / swapped)
        return load_orch_yml(given)

    monkeypatch.setattr(route_probe, "load_orch_yml", swap)
    assert load_orch(path) == {"remote": REMOTE}
    _refused("config_invalid", load_orch, path)


def test_orch_scratch_copy_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def fail(_path: Path) -> None:
        raise PermissionError("canary")

    monkeypatch.setattr(route_probe, "load_orch_yml", fail)
    _refused("config_unreadable", load_orch, _source(tmp_path, ONE_PROJECT))


@pytest.mark.parametrize(("raw", "expected"), [
    (ENV, LOCAL),
    (b"TAILNET_IP=127.0.0.1\nDASHBOARD_PORT=8787", LOOPBACK),
    (b"TAILNET_IP=\"127.0.0.1\"\nDASHBOARD_PORT='8787'\n", LOOPBACK),
    (b"  TAILNET_IP = 127.0.0.1  \n\tDASHBOARD_PORT=  8787\t\n", LOOPBACK),
    (b"TAILNET_IP=127.0.0.1\r\n\r\nDASHBOARD_PORT=8787\r\n", LOOPBACK),
    (b"# TAILNET_IP=8.8.8.8\n ; DASHBOARD_PORT=1\n\n" + ENV, LOCAL),
    (ENV + b'DASHBOARD_DIR="/a \\"canary\\" dir" \'b\' c\nNOTE=it\'s "canary\nPATHS=a\\ b\n', LOCAL),
    (b"", "no_origin"),
    (b"DASHBOARD_GITHUB_CLIENT_ID=canary\n", "no_origin"),
    (b"TAILNET_IP=\n", "no_origin"),
    (b"TAILNET_IP=''\n", "no_origin"),
    (b"NOTE=canary\\\n" + ENV, "config_invalid"),
    (b"NOTE=canary\\\r\n" + ENV, "config_invalid"),
    (b"# canary\\\n" + ENV, "config_invalid"),
    (b'NOTE="canary\n' + ENV + b'"\n', "config_invalid"),
    (b"NOTE='canary\n" + ENV + b"'\n", "config_invalid"),
    (b"NOTE='a' \"canary\n" + ENV + b'"\n', "config_invalid"),
    (b'NOTE="canary\\"\n' + ENV + b'"\n', "config_invalid"),
    (b"NOTE=canary\r" + ENV, "config_invalid"),
    ("NOTE=canary\u2028".encode() + ENV, "config_invalid"),
    (ENV * 2, "config_invalid"),
    (ENV + b"DASHBOARD_PORT=8787\n" * 2, "config_invalid"),
    (ENV + b"canary\n", "config_invalid"),
    (ENV + b"=canary\n", "config_invalid"),
    (ENV + b"NOTE=one\nNOTE_2=two\n_note=three\n", LOCAL),
    (ENV + b"NOTE=one\nNOTE=two\n", "config_invalid"),
    (ENV + b"NOTE=one\n NOTE =one\n", "config_invalid"),
    (ENV + b"DASHBOARD PORT=9090\n", "config_invalid"),
    (ENV + b"export DASHBOARD_PORT=9090\n", "config_invalid"),
    (ENV + b"2NOTE=canary\n", "config_invalid"),
    (ENV + "N\u00d6TE=canary\n".encode(), "config_invalid"),
    ("\ufeff".encode() + ENV, "config_invalid"),
    (ENV + "NOTE=caf\u00e9 \ufffd\n".encode(), LOCAL),
    (ENV + "NOTE=\uffff\n".encode(), "config_invalid"),
    (ENV + "NOTE='\ufdd0'\n".encode(), "config_invalid"),
    (ENV + "NOTE=\U0010fffe\n".encode(), "config_invalid"),
    (b"TAILNET_IP=100.64.0\\.9\n", "config_invalid"),
    (b'TAILNET_IP="100.64."0.9\n', "config_invalid"),
    (b'TAILNET_IP="100.64.0.9 "\n', "config_invalid"),
    (b"TAILNET_IP=100.64.0.9 # canary\n", "config_invalid"),
    (b"TAILNET_IP=canary.example\n", "config_invalid"),
    (b"TAILNET_IP=100.64.0.09\n", "config_invalid"),
    (b"TAILNET_IP=::1\n", "config_invalid"),
    (ENV + b"DASHBOARD_PORT=\n", "config_invalid"),
    (ENV + b"DASHBOARD_PORT=canary\n", "config_invalid"),
    (ENV + b"DASHBOARD_PORT=80.80\n", "config_invalid"),
    (ENV + b"DASHBOARD_PORT=008787\n", "config_invalid"),
    (b"TAILNET_IP=8.8.8.8\n", "origin_refused"),
    (ENV + b"DASHBOARD_PORT=1023\n", "origin_refused"),
    (ENV + b"DASHBOARD_PORT=65536\n", "origin_refused"),
])
def test_http_env_loader(raw: bytes, expected: Origin | str, tmp_path: Path) -> None:
    path = _source(tmp_path, raw)
    if isinstance(expected, str):
        _refused(expected, load_http_env, path)
    else:
        assert load_http_env(path) == {"local": expected}


@pytest.mark.parametrize("raw", [
    OTHERS + ENV + b"DASHBOARD_PORT=bad\n",
    ENV + b"DASHBOARD_PORT=008787\n" + OTHERS,
    OTHERS + b"TAILNET_IP=bad\n",
    OTHERS + b"TAILNET_IP='1' bad\n",
    OTHERS,
    b"TAILNET_IP=8.8.8.8\n" + OTHERS,
    ENV + OTHERS * 2,
    ENV + OTHERS + b"OTHER_THREE=canary\\\n",
    ENV + OTHERS + b"OTHER_THREE=canary\r#\n",
    ENV + OTHERS + b"# OTHER_THREE=canary\\\n",
    ENV + OTHERS + b"OTHER_THREE\n",
    ENV + OTHERS + b"\0",
    ENV + OTHERS + b"\xff",
    ENV + OTHERS + b"#" * CONFIG_CAP,
])
def test_http_env_refusal_keeps_no_other_setting(raw: bytes, tmp_path: Path) -> None:
    path = tmp_path / "http.env"
    path.write_bytes(raw)
    with pytest.raises(ProbeRefusal) as refused:
        load_http_env(path)
    frames = [frame for frame, _ in traceback.walk_tb(refused.value.__traceback__)]
    kept = [frame.f_locals for frame in frames if frame.f_code.co_filename == route_probe.__file__]
    assert kept
    assert "OTHER" not in repr(kept)
    assert "canary" not in repr(kept)
    assert refused.value.__context__ is None


def test_sources_conflict(tmp_path: Path) -> None:
    http_env, orch = tmp_path / "http.env", tmp_path / "orch.yml"
    http_env.write_bytes(ENV)
    orch.write_bytes(ONE_PROJECT)
    remote, local = tmp_path / "remote.json", tmp_path / "local.json"
    remote.write_text('{"remote": "https://canary.example"}')
    local.write_text('{"local": "http://100.64.0.9:8787"}')
    origins = route_probe._origins

    assert origins(config=remote, http_env=http_env) == (REMOTE, LOCAL)
    assert origins(config=local, orch=orch) == (REMOTE, LOCAL)
    assert origins(orch=orch, http_env=http_env) == (REMOTE, LOCAL)
    assert origins(http_env=http_env) == (LOCAL,)
    _refused("no_origin", origins)
    _refused("ambiguous_origin", origins, config=local, http_env=http_env)
    _refused("ambiguous_origin", origins, config=remote, orch=orch)


CLOCK = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)
FRESH = {"snapshot_at": "2026-01-02T03:04:02Z", "freshness": "fresh", "freshness_age_seconds": 3, "poller_health": "ok"}


def _snapshot_reply(age: int = 3, state: str = "ok", server: str = "factory-dashboard") -> bytes:
    generated = CLOCK - timedelta(seconds=age)
    body = json.dumps({
        "schema": "factory-dashboard/v1", "generated_at": generated.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "generated_at_epoch": generated.timestamp(), "poller": {"health": {"state": state}}, "extra": "canary",
    })
    head = f"HTTP/1.0 200 canary\r\nServer: {server}\r\nSet-Cookie: canary=canary\r\n"
    return f"{head}Location: https://canary.example/x\r\n\r\n{body}".encode()


def _status_reply(status: int, server: str = "factory-dashboard") -> bytes:
    return f"HTTP/1.0 {status} canary\r\nServer: {server}\r\n\r\ncanary".encode()


def _row(vantage: str, outcome: str, http_class: str, signal: str = "none", **read: object) -> dict[str, object]:
    return {
        "vantage": vantage, "outcome": outcome, "http_class": http_class, "server_signal": signal,
        "observed_at": "2026-01-02T03:04:05Z", "snapshot_at": None, "freshness": "unknown",
        "freshness_age_seconds": None, "poller_health": "none", **read,
    }


def _assert_report(out: str, as_json: bool, rows: list[dict[str, object]], pair: PairDiagnosis) -> None:
    summary = {
        "remote_availability": pair.remote_availability,
        "local_health": pair.local_health,
        "diagnosis": pair.diagnosis,
        "next_action": pair.next_action,
        "stale_after_seconds": 180,
    }
    if as_json:
        assert json.loads(out) == {"schema": "factory-route-probe/v3", "probes": rows, **summary}
        assert out.count("\n") == 1 and out.endswith("\n")
    else:
        assert out == "".join(
            " ".join(f"{name}={'none' if value is None else value}" for name, value in line.items()) + "\n"
            for line in (*rows, summary)
        )


def _config(tmp_path: Path, **urls: str) -> Path:
    path = tmp_path / "canary.json"
    path.write_text(json.dumps(urls))
    return path


def test_cli_options_are_closed() -> None:
    actions = route_probe._parser()._actions
    assert {name for action in actions for name in action.option_strings} == {
        "-h", "--help", "--config", "--orch", "--http-env", "--json",
    }
    assert all(action.option_strings for action in actions)


@pytest.mark.parametrize("argv", [
    ["http://127.0.0.1:{port}"],
    ["--config", "{config}", "http://127.0.0.1:{port}"],
    ["--config", "{config}", "--", "http://127.0.0.1:{port}"],
    ["--config", "{config}", "--url", "http://127.0.0.1:{port}"],
    ["--config", "{config}", "--host=127.0.0.1"],
    ["--config", "{config}", "--timeout", "1"],
    ["--config", "{config}", "--canary"],
    ["--config", "{config}", "--json=canary"],
    ["--config", "{config}", "--config", "{config}"],
    ["--conf", "{config}"],
    ["--config"],
])
def test_cli_rejects_destinations(argv: list[str], tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    with _canary() as canary:
        port = port_of(canary)
        config = _config(tmp_path, local=f"http://127.0.0.1:{port}")
        assert route_probe.main([arg.format(port=port, config=config) for arg in argv]) == 2
        assert _untouched(canary)
    assert capsys.readouterr() == ("", "route_probe: error=usage\n")


@pytest.mark.parametrize(("sources", "label"), [
    ({}, "no_origin"),
    ({"--config": None}, "config_unreadable"),
    ({"--config": b"canary"}, "config_invalid"),
    ({"--config": b'{"remote": "https://canary.example/path"}'}, "origin_refused"),
    ({"--config": b'{"remote": "https://user@canary.example"}'}, "origin_refused"),
    ({"--config": b'{"remote": "http://canary.example"}'}, "origin_refused"),
    ({"--orch": ORCH + _project("one", "https://canary.example/x")}, "origin_refused"),
    ({"--config": b'{"local": "http://100.64.0.9:8787"}', "--http-env": ENV}, "ambiguous_origin"),
])
def test_source_refusals_are_bounded(
    sources: dict[str, bytes | None], label: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(route_probe, "fetch", lambda *_args, **_kwargs: pytest.fail("fetched"))
    argv = []
    for flag, raw in sources.items():
        path = tmp_path / f"canary{flag}"
        if raw is not None:
            path.write_bytes(raw)
        argv += [flag, str(path)]
    assert route_probe.main(argv) == 2
    assert capsys.readouterr() == ("", f"route_probe: error={label}\n")


as_text_and_json = pytest.mark.parametrize("as_json", [False, True], ids=["text", "json"])


@as_text_and_json
def test_output_grammar_text_and_json(
    as_json: bool, certs: dict[str, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("SSL_CERT_FILE", str(certs["loopback"]))
    monkeypatch.setattr(route_probe, "_now", lambda: CLOCK)
    reply = _snapshot_reply(server="canary")
    with _server(reply) as (local, _), _server(reply, _tls(certs["loopback"])) as (remote, _):
        config = _config(tmp_path, local=f"http://127.0.0.1:{local}", remote=f"https://127.0.0.1:{remote}")
        assert route_probe.main(["--config", str(config), *["--json"] * as_json]) == 0
    out, err = capsys.readouterr()
    assert err == ""
    if as_json:
        rows = [_row(vantage, "valid_read", "http_200", "proxy_or_other", **FRESH) for vantage in ("remote", "local")]
        _assert_report(out, True, rows, PairDiagnosis("available", "fresh", "both_vantages_healthy", "none"))
    else:
        read = (
            "outcome=valid_read http_class=http_200 server_signal=proxy_or_other observed_at=2026-01-02T03:04:05Z "
            "snapshot_at=2026-01-02T03:04:02Z freshness=fresh freshness_age_seconds=3 poller_health=ok\n"
        )
        summary = (
            "remote_availability=available local_health=fresh diagnosis=both_vantages_healthy "
            "next_action=none stale_after_seconds=180\n"
        )
        assert out == f"vantage=remote {read}vantage=local {read}{summary}"
    for leak in ("canary", "127.0.0.1", str(tmp_path)):
        assert leak not in out


@as_text_and_json
def test_local_401_alone_cli_exits_nonzero_and_unverified(
    as_json: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(route_probe, "_now", lambda: CLOCK)
    with _server(_status_reply(401)) as (port, _):
        config = _config(tmp_path, local=f"http://127.0.0.1:{port}")
        assert route_probe.main(["--config", str(config), *["--json"] * as_json]) == 1
    out, err = capsys.readouterr()
    assert err == ""
    _assert_report(
        out,
        as_json,
        [_row("local", "auth_challenge", "http_401", "dashboard_server")],
        PairDiagnosis(
            "unverified", "auth_gated", "local_auth_only_remote_unverified",
            "probe_remote_or_use_authenticated_fallback",
        ),
    )


def test_local_fresh_read_alone_is_unverified(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(route_probe, "_now", lambda: CLOCK)
    with _server(_snapshot_reply()) as (port, _):
        assert route_probe.main(["--config", str(_config(tmp_path, local=f"http://127.0.0.1:{port}"))]) == 1
    rows = [_row("local", "valid_read", "http_200", "dashboard_server", **FRESH)]
    _assert_report(
        capsys.readouterr().out,
        False,
        rows,
        PairDiagnosis(
            "unverified", "fresh", "local_only_remote_unverified", "probe_remote_or_use_authenticated_fallback",
        ),
    )


DASHBOARD_READ = ("valid_read", "http_200", "dashboard_server")
LOCAL_READ = _row("local", *DASHBOARD_READ, **FRESH)
SILENT = b""
UNTRUSTED_TLS = object()


@as_text_and_json
@pytest.mark.parametrize(("reply", "remote", "pair"), [
    (_snapshot_reply(), _row("remote", *DASHBOARD_READ, **FRESH),
     PairDiagnosis("available", "fresh", "both_vantages_healthy", "none")),
    (_status_reply(401), _row("remote", "auth_challenge", "http_401", "dashboard_server"),
     PairDiagnosis("auth_gated", "fresh", "remote_auth_gated", "use_authenticated_fallback")),
    (_status_reply(403), _row("remote", "auth_challenge", "http_403", "dashboard_server"),
     PairDiagnosis("auth_gated", "fresh", "remote_auth_gated", "use_authenticated_fallback")),
    (_status_reply(503), _row("remote", "service_unavailable", "http_503", "dashboard_server"),
     PairDiagnosis("unavailable", "fresh", "remote_503_local_fresh", "use_authenticated_fallback_and_inspect_proxy")),
    (_status_reply(503, "canary"), _row("remote", "service_unavailable", "http_503", "proxy_or_other"),
     PairDiagnosis("unavailable", "fresh", "remote_503_local_fresh", "use_authenticated_fallback_and_inspect_proxy")),
    (_snapshot_reply(181), _row(
        "remote", *DASHBOARD_READ, snapshot_at="2026-01-02T03:01:04Z", freshness="stale", freshness_age_seconds=181,
        poller_health="ok",
    ), PairDiagnosis("stale", "fresh", "stale_health", "stop_do_not_resubmit_inspect_host")),
    (_snapshot_reply(state="stale"), _row(
        "remote", *DASHBOARD_READ, **{**FRESH, "freshness": "stale", "poller_health": "stale"},
    ), PairDiagnosis("stale", "fresh", "stale_health", "stop_do_not_resubmit_inspect_host")),
    (_snapshot_reply(-31), _row(
        "remote", *DASHBOARD_READ, snapshot_at="2026-01-02T03:04:36Z", freshness_age_seconds=-31, poller_health="ok",
    ), PairDiagnosis(
        "unverified", "fresh", "local_only_remote_unverified", "probe_remote_or_use_authenticated_fallback",
    )),
    (_snapshot_reply(), _row("remote", "tls_error", "none"),
     PairDiagnosis("unavailable", "fresh", "remote_unavailable_local_fresh",
                   "use_authenticated_fallback_and_inspect_proxy")),
    (SILENT, _row("remote", "timeout", "none"),
     PairDiagnosis("unavailable", "fresh", "remote_unavailable_local_fresh",
                   "use_authenticated_fallback_and_inspect_proxy")),
    (b"canary\r\n", _row("remote", "transport_error", "none"),
     PairDiagnosis("unavailable", "fresh", "remote_unavailable_local_fresh",
                   "use_authenticated_fallback_and_inspect_proxy")),
    (b"HTTP/1.0 204 X\r\n\r\n", _row("remote", "unexpected_http", "http_2xx"),
     PairDiagnosis("unavailable", "fresh", "remote_unavailable_local_fresh",
                   "use_authenticated_fallback_and_inspect_proxy")),
    (OK, _row("remote", "invalid_payload", "http_200"),
     PairDiagnosis("unavailable", "fresh", "remote_unavailable_local_fresh",
                   "use_authenticated_fallback_and_inspect_proxy")),
    (_status_reply(302), _row("remote", "redirect_refused", "http_3xx", "dashboard_server"),
     PairDiagnosis("unavailable", "fresh", "remote_unavailable_local_fresh",
                   "use_authenticated_fallback_and_inspect_proxy")),
    (OK + b"x" * route_probe.BODY_CAP, _row("remote", "oversize_body", "http_200"),
     PairDiagnosis("unavailable", "fresh", "remote_unavailable_local_fresh",
                   "use_authenticated_fallback_and_inspect_proxy")),
], ids=[
    "fresh", "401", "403", "dashboard-503", "proxy-503", "old-snapshot", "stale-poller", "future-snapshot",
    "untrusted-cert", "silent", "non-http", "204", "invalid-payload", "redirect", "oversize",
])
def test_cli_end_to_end_classifications_and_freshness(
    reply: bytes, remote: dict[str, object], pair: PairDiagnosis, as_json: bool, certs: dict[str, Path], tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    if remote["outcome"] == "tls_error":
        monkeypatch.delenv("SSL_CERT_FILE", raising=False)
    else:
        monkeypatch.setenv("SSL_CERT_FILE", str(certs["loopback"]))
    if reply == SILENT:
        monkeypatch.setattr(route_probe, "_TIMEOUT", 1.0)
    monkeypatch.setattr(route_probe, "_now", lambda: CLOCK)
    with contextlib.ExitStack() as stack:
        local_port, _ = stack.enter_context(_server(_snapshot_reply()))
        if reply == SILENT:
            remote_port = port_of(stack.enter_context(_canary()))
        else:
            remote_port, _ = stack.enter_context(_server(reply, _tls(certs["loopback"])))
        config = _config(tmp_path, local=f"http://127.0.0.1:{local_port}", remote=f"https://127.0.0.1:{remote_port}")
        code = route_probe.main(["--config", str(config), *["--json"] * as_json])
    out, err = capsys.readouterr()
    assert (code, err) == (0 if pair.remote_availability == "available" else 1, "")
    _assert_report(out, as_json, [remote, LOCAL_READ], pair)


def test_available_remote_with_local_401_still_fails_the_run(
    certs: dict[str, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("SSL_CERT_FILE", str(certs["loopback"]))
    monkeypatch.setattr(route_probe, "_now", lambda: CLOCK)
    with _server(_status_reply(401)) as (local, _), _server(_snapshot_reply(), _tls(certs["loopback"])) as (remote, _):
        config = _config(tmp_path, local=f"http://127.0.0.1:{local}", remote=f"https://127.0.0.1:{remote}")
        assert route_probe.main(["--config", str(config)]) == 1
    rows = [
        _row("remote", *DASHBOARD_READ, **FRESH), _row("local", "auth_challenge", "http_401", "dashboard_server"),
    ]
    _assert_report(
        capsys.readouterr().out,
        False,
        rows,
        PairDiagnosis("available", "auth_gated", "remote_healthy_local_auth_challenge", "use_authenticated_fallback"),
    )


STALE_AGE = {
    "snapshot_at": "2026-01-02T03:01:04Z", "freshness": "stale", "freshness_age_seconds": 181, "poller_health": "ok",
}
STALE_POLLER = {**FRESH, "freshness": "stale", "poller_health": "stale"}


@as_text_and_json
@pytest.mark.parametrize(("remote_reply", "local_reply", "expected_rows", "pair", "expected_code"), [
    (
        _status_reply(503, "canary"),
        _status_reply(401),
        [
            _row("remote", "service_unavailable", "http_503", "proxy_or_other"),
            _row("local", "auth_challenge", "http_401", "dashboard_server"),
        ],
        PairDiagnosis(
            "unavailable", "auth_gated", "remote_503_local_auth_challenge",
            "stop_do_not_resubmit_use_authenticated_fallback",
        ),
        1,
    ),
    (
        _status_reply(503),
        _status_reply(401),
        [
            _row("remote", "service_unavailable", "http_503", "dashboard_server"),
            _row("local", "auth_challenge", "http_401", "dashboard_server"),
        ],
        PairDiagnosis(
            "unavailable", "auth_gated", "remote_503_local_auth_challenge",
            "stop_do_not_resubmit_use_authenticated_fallback",
        ),
        1,
    ),
    (
        _status_reply(503, "canary"),
        _snapshot_reply(181),
        [
            _row("remote", "service_unavailable", "http_503", "proxy_or_other"),
            _row("local", *DASHBOARD_READ, **STALE_AGE),
        ],
        PairDiagnosis("unavailable", "stale", "remote_503_local_stale_health", "stop_do_not_resubmit_inspect_host"),
        1,
    ),
    (
        _status_reply(503),
        _snapshot_reply(state="stale"),
        [
            _row("remote", "service_unavailable", "http_503", "dashboard_server"),
            _row("local", *DASHBOARD_READ, **STALE_POLLER),
        ],
        PairDiagnosis("unavailable", "stale", "remote_503_local_stale_health", "stop_do_not_resubmit_inspect_host"),
        1,
    ),
    (
        _status_reply(503, "canary"),
        _snapshot_reply(),
        [
            _row("remote", "service_unavailable", "http_503", "proxy_or_other"),
            LOCAL_READ,
        ],
        PairDiagnosis(
            "unavailable", "fresh", "remote_503_local_fresh", "use_authenticated_fallback_and_inspect_proxy",
        ),
        1,
    ),
    (
        SILENT,
        _status_reply(401),
        [
            _row("remote", "timeout", "none"),
            _row("local", "auth_challenge", "http_401", "dashboard_server"),
        ],
        PairDiagnosis(
            "unavailable", "auth_gated", "remote_timeout_local_auth_challenge",
            "stop_do_not_resubmit_use_authenticated_fallback",
        ),
        1,
    ),
    (
        UNTRUSTED_TLS,
        _status_reply(401),
        [
            _row("remote", "tls_error", "none"),
            _row("local", "auth_challenge", "http_401", "dashboard_server"),
        ],
        PairDiagnosis(
            "unavailable", "auth_gated", "remote_tls_error_local_auth_challenge", "inspect_tls_or_proxy_config",
        ),
        1,
    ),
    (
        None,
        _status_reply(401),
        [_row("local", "auth_challenge", "http_401", "dashboard_server")],
        PairDiagnosis(
            "unverified", "auth_gated", "local_auth_only_remote_unverified",
            "probe_remote_or_use_authenticated_fallback",
        ),
        1,
    ),
    (
        _snapshot_reply(),
        _snapshot_reply(181),
        [
            _row("remote", *DASHBOARD_READ, **FRESH),
            _row("local", *DASHBOARD_READ, **STALE_AGE),
        ],
        PairDiagnosis("available", "stale", "stale_health", "stop_do_not_resubmit_inspect_host"),
        1,
    ),
    (
        _snapshot_reply(181),
        _snapshot_reply(state="stale"),
        [
            _row("remote", *DASHBOARD_READ, **STALE_AGE),
            _row("local", *DASHBOARD_READ, **STALE_POLLER),
        ],
        PairDiagnosis("stale", "stale", "stale_health", "stop_do_not_resubmit_inspect_host"),
        1,
    ),
    (
        _snapshot_reply(state="stale"),
        _status_reply(401),
        [
            _row("remote", *DASHBOARD_READ, **STALE_POLLER),
            _row("local", "auth_challenge", "http_401", "dashboard_server"),
        ],
        PairDiagnosis("stale", "auth_gated", "stale_health", "stop_do_not_resubmit_inspect_host"),
        1,
    ),
    (
        None,
        _snapshot_reply(181),
        [_row("local", *DASHBOARD_READ, **STALE_AGE)],
        PairDiagnosis("unverified", "stale", "stale_health", "stop_do_not_resubmit_inspect_host"),
        1,
    ),
    (
        _snapshot_reply(),
        _snapshot_reply(),
        [_row("remote", *DASHBOARD_READ, **FRESH), LOCAL_READ],
        PairDiagnosis("available", "fresh", "both_vantages_healthy", "none"),
        0,
    ),
    (
        _snapshot_reply(),
        None,
        [_row("remote", *DASHBOARD_READ, **FRESH)],
        PairDiagnosis("available", "unverified", "remote_only_healthy", "none"),
        0,
    ),
], ids=[
    "remote-503-proxy-local-401",
    "remote-503-dashboard-local-401",
    "remote-503-local-stale-age",
    "remote-503-local-stale-poller",
    "remote-503-local-fresh",
    "remote-timeout-local-401",
    "remote-tls-local-401",
    "remote-unprobed-local-401",
    "remote-fresh-local-stale",
    "both-stale",
    "remote-stale-local-401",
    "local-stale-alone",
    "healthy-pair",
    "remote-only-healthy",
])
def test_cli_synthetic_route_pairs(
    remote_reply: bytes | object | None,
    local_reply: bytes | None,
    expected_rows: list[dict[str, object]],
    pair: PairDiagnosis,
    expected_code: int,
    as_json: bool,
    certs: dict[str, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    if remote_reply is UNTRUSTED_TLS:
        monkeypatch.delenv("SSL_CERT_FILE", raising=False)
    else:
        monkeypatch.setenv("SSL_CERT_FILE", str(certs["loopback"]))
    if remote_reply == SILENT:
        monkeypatch.setattr(route_probe, "_TIMEOUT", 0.3)
    monkeypatch.setattr(route_probe, "_now", lambda: CLOCK)

    urls: dict[str, str] = {}
    with contextlib.ExitStack() as stack:
        if remote_reply is SILENT:
            remote_port = port_of(stack.enter_context(_canary()))
            urls["remote"] = f"https://127.0.0.1:{remote_port}"
        elif remote_reply is UNTRUSTED_TLS:
            remote_port, _ = stack.enter_context(_server(_snapshot_reply(), _tls(certs["loopback"])))
            urls["remote"] = f"https://127.0.0.1:{remote_port}"
        elif isinstance(remote_reply, bytes):
            remote_port, _ = stack.enter_context(_server(remote_reply, _tls(certs["loopback"])))
            urls["remote"] = f"https://127.0.0.1:{remote_port}"
        if local_reply is not None:
            local_port, _ = stack.enter_context(_server(local_reply))
            urls["local"] = f"http://127.0.0.1:{local_port}"
        config = _config(tmp_path, **urls)
        code = route_probe.main(["--config", str(config), *["--json"] * as_json])

    out, err = capsys.readouterr()
    assert (code, err) == (expected_code, "")
    _assert_report(out, as_json, expected_rows, pair)
    for leak in ("canary", "127.0.0.1", str(tmp_path)):
        assert leak not in out


GOOD = Probe("remote", "http_response", "http_200", "2026-01-02T03:04:05Z", b"canary")


@pytest.mark.filterwarnings("error")
def test_one_failed_vantage_fails_the_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    probes = iter([GOOD, dataclasses.replace(GOOD, vantage="local", outcome="timeout", http_class="none")])

    def warn(*_args: object, **_kwargs: object) -> Probe:
        warnings.warn("canary", stacklevel=1)
        return next(probes)

    monkeypatch.setattr(route_probe, "fetch", warn)
    config = _config(tmp_path, remote="https://canary.example", local="http://127.0.0.1:8787")
    assert route_probe.main(["--config", str(config)]) == 1
    out, err = capsys.readouterr()
    assert (len(out.splitlines()), err) == (3, "")


@pytest.mark.parametrize(("second", "label"), [
    (RuntimeError("canary"), "internal"),
    (ProbeRefusal("canary"), "internal"),
    (KeyboardInterrupt("canary"), "interrupted"),
    (dataclasses.replace(GOOD, vantage="canary"), "internal"),
    (dataclasses.replace(GOOD, outcome="canary"), "internal"),
    (dataclasses.replace(GOOD, http_class="http_2xx canary"), "internal"),
    (dataclasses.replace(GOOD, observed_at="canary"), "internal"),
    (dataclasses.replace(GOOD, observed_at=GOOD.observed_at + "\n"), "internal"),
])
def test_failures_are_bounded(
    second: Probe | BaseException, label: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    results = iter([GOOD, second])

    def result(*_args: object, **_kwargs: object) -> Probe:
        probe = next(results)
        if isinstance(probe, BaseException):
            raise probe
        return probe

    monkeypatch.setattr(route_probe, "fetch", result)
    config = _config(tmp_path, remote="https://canary.example", local="http://127.0.0.1:8787")
    assert route_probe.main(["--config", str(config)]) == 2
    assert next(results, None) is None
    assert capsys.readouterr() == ("", f"route_probe: error={label}\n")


@pytest.mark.parametrize(("field", "value"), [
    *[(field.name, "canary") for field in dataclasses.fields(ProbeResult)],
    ("observed_at", None),
    ("freshness_age_seconds", "1"),
    ("freshness_age_seconds", True),
    ("remote_availability", "canary"),
    ("pair:remote_availability", "canary"),
    ("pair:local_health", "canary"),
    ("pair:diagnosis", "canary"),
    ("pair:next_action", "canary"),
    ("pair:object", "canary"),
])
def test_unbounded_results_are_not_printed(
    field: str, value: object, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    result = ProbeResult(**_row("local", *DASHBOARD_READ, **FRESH))
    if field == "remote_availability":
        monkeypatch.setattr(route_probe, "remote_availability", lambda _results: value)
    elif field == "pair:object":
        monkeypatch.setattr(route_probe, "diagnose_pair", lambda _results: value)
    elif field.startswith("pair:"):
        base = PairDiagnosis("available", "fresh", "both_vantages_healthy", "none")
        bad_pair = dataclasses.replace(base, **{field.removeprefix("pair:"): value})
        monkeypatch.setattr(route_probe, "diagnose_pair", lambda _results: bad_pair)
    else:
        result = dataclasses.replace(result, **{field: value})
    monkeypatch.setattr(route_probe, "fetch", lambda *_args, **_kwargs: GOOD)
    monkeypatch.setattr(route_probe, "classify", lambda _probe: result)
    assert route_probe.main(["--config", str(_config(tmp_path, local="http://127.0.0.1:8787"))]) == 2
    assert capsys.readouterr() == ("", "route_probe: error=internal\n")


def _run_module(*argv: str, **kwargs: object) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-W", "error", "-m", "lib.commands.route_probe", *argv],
        cwd=Path(route_probe.__file__).parents[2], env={**os.environ, "PYTHONWARNINGS": "error"},
        text=True, stderr=subprocess.PIPE, timeout=60, **kwargs,
    )


def test_module_entrypoint_bounded_stderr(tmp_path: Path) -> None:
    ran = _run_module("--config", str(tmp_path / "canary.json"), stdout=subprocess.PIPE)
    assert (ran.returncode, ran.stdout, ran.stderr) == (2, "", "route_probe: error=config_unreadable\n")


@pytest.mark.skipif(not os.path.exists("/dev/full"), reason="needs /dev/full")
def test_module_stdout_failure_is_bounded(tmp_path: Path) -> None:
    with _server(OK) as (port, _), open("/dev/full", "w") as full:
        ran = _run_module("--config", str(_config(tmp_path, local=f"http://127.0.0.1:{port}")), stdout=full)
    assert (ran.returncode, ran.stderr) == (2, "route_probe: error=internal\n")


@pytest.mark.skipif(not os.path.exists("/dev/full"), reason="needs /dev/full")
@pytest.mark.parametrize("flag", ["-h", "--help"])
def test_module_help_write_failure_is_bounded(flag: str) -> None:
    with open("/dev/full", "w") as full:
        ran = _run_module(flag, stdout=full)
    assert (ran.returncode, ran.stderr) == (2, "route_probe: error=internal\n")


def test_module_help_to_a_closed_pipe_is_bounded() -> None:
    reader, writer = os.pipe()
    os.close(reader)
    with open(writer, "w") as broken:
        ran = _run_module("--help", stdout=broken)
    assert (ran.returncode, ran.stderr) == (2, "route_probe: error=internal\n")


def test_help_without_stdout_is_bounded(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    # Python sets sys.stdout to None when it starts with that descriptor closed.
    monkeypatch.setattr(sys, "stdout", None)
    assert route_probe.main(["--help"]) == 2
    assert capsys.readouterr().err == "route_probe: error=internal\n"


def test_module_help_still_prints() -> None:
    ran = _run_module("--help", stdout=subprocess.PIPE)
    assert (ran.returncode, ran.stderr) == (0, "")
    assert ran.stdout.startswith("usage: route_probe ") and ran.stdout.endswith("print one JSON line\n")


def test_operations_guide_separates_authenticated_fallbacks_from_service_diagnostics() -> None:
    guide = (Path(__file__).resolve().parents[1] / "knowledge-base" / "OPERATIONS.md").read_text(encoding="utf-8")
    section = guide.split("## Read a dashboard route probe\n", 1)[1].split("\n## ", 1)[0]

    for diagnosis in get_args(route_probe.Diagnosis):
        assert f"`{diagnosis}`" in section

    fallbacks_block = " ".join(
        section[section.index("**Supported authenticated fallbacks"):].split("\n**", 1)[0].split()
    )
    for diagnostic in ("dashboard-http-service.sh", "orch health", "orch status"):
        assert diagnostic not in fallbacks_block
    assert "factory-dashboard-http.py" in fallbacks_block
    assert "fresh signed-in view of the affected work" in fallbacks_block
    assert "orch trace 'owner/repo#123'" in fallbacks_block
    assert "dispatcher host" in fallbacks_block

    diagnostics_block = " ".join(
        section[section.index("**Host service diagnostics"):].split("\n**", 1)[0].split()
    )
    assert "dashboard-http-service.sh" in diagnostics_block
    assert "anonymous" in diagnostics_block
    assert "503" in diagnostics_block
    assert "orch status" in diagnostics_block
    assert "orch health" in diagnostics_block

    stop_block = " ".join(section[section.index("**When to stop without resubmitting:**"):].split())
    assert "fresh signed-in view" in stop_block
    assert "orch trace 'owner/repo#123'" in stop_block
    assert "uncertain" in stop_block
