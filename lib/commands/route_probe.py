"""Read-only operator probe of the approved remote and local routes."""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import http.client
import ipaddress
import json
import os
import re
import ssl
import stat
import sys
import tempfile
import warnings
from collections.abc import Callable, Sequence
from dataclasses import InitVar, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal, NoReturn, get_args
from urllib.parse import urlsplit

from lib.config_overlay import effective, overlay_enabled, overlay_path, read_overlay
from lib.orch_yml import load_orch_yml

Vantage = Literal["remote", "local"]
Outcome = Literal["http_response", "redirect_refused", "oversize_body", "timeout", "tls_error", "transport_error"]
HttpClass = Literal[
    "none", "http_200", "http_2xx", "http_3xx", "http_401", "http_403", "http_4xx", "http_503", "http_5xx", "http_other",
]
ServerSignal = Literal["none", "dashboard_server", "proxy_or_other"]
Classification = Literal[
    "valid_read", "auth_challenge", "service_unavailable", "timeout", "tls_error", "transport_error",
    "redirect_refused", "oversize_body", "invalid_payload", "unexpected_http",
]
Freshness = Literal["fresh", "stale", "unknown"]
PollerHealth = Literal["ok", "late", "stale", "unknown", "none"]
RemoteAvailability = Literal["available", "auth_gated", "stale", "unavailable", "unverified"]
LocalHealth = Literal["fresh", "stale", "auth_gated", "unavailable", "unverified"]
Diagnosis = Literal[
    "both_vantages_healthy",
    "remote_only_healthy",
    "remote_503_local_auth_challenge",
    "remote_503_local_stale_health",
    "remote_503_local_fresh",
    "remote_503_local_unverified",
    "remote_timeout_local_auth_challenge",
    "remote_tls_error_local_auth_challenge",
    "remote_unavailable_local_auth_challenge",
    "remote_unavailable_local_stale_health",
    "remote_unavailable_local_fresh",
    "remote_unavailable_local_unavailable",
    "remote_unavailable_local_unverified",
    "stale_health",
    "remote_healthy_local_auth_challenge",
    "remote_healthy_local_degraded",
    "remote_auth_gated",
    "remote_auth_gated_local_unavailable",
    "local_auth_only_remote_unverified",
    "local_only_unavailable_remote_unverified",
    "local_only_remote_unverified",
    "both_vantages_unverified",
    "remote_unverified",
]
NextAction = Literal[
    "none",
    "use_authenticated_fallback",
    "use_authenticated_fallback_and_inspect_proxy",
    "stop_do_not_resubmit_use_authenticated_fallback",
    "stop_do_not_resubmit_inspect_host",
    "probe_remote_or_use_authenticated_fallback",
    "inspect_tls_or_proxy_config",
    "inspect_local_service",
]

STALE_AFTER_SECONDS = 180
FUTURE_SKEW_SECONDS = 30
_SNAPSHOT_SCHEMA = "factory-dashboard/v1"
_UTC_STAMP = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", re.ASCII)
BODY_CAP = 1024 * 1024
CONFIG_CAP = 64 * 1024
_HEADERS = (("Accept", "application/json"), ("User-Agent", "factory-route-probe"), ("Connection", "close"))
_SHARED_NETWORK = ipaddress.ip_network("100.64.0.0/10")
_LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
_DNS_NAME = re.compile(rf"(?=.{{1,253}}\Z){_LABEL}(?:\.{_LABEL})*", re.ASCII)
_AUTHORITY = re.compile(r"(?:\[[0-9A-Fa-f:.]+\]|[0-9A-Za-z.-]+)(?::[0-9]+)?")
_FORBIDDEN = re.compile(r"[%@?#\\\s]")
_EXACT_CLASSES: dict[int, HttpClass] = {200: "http_200", 401: "http_401", 403: "http_403", 503: "http_503"}
_CLASSES: dict[int, HttpClass] = {2: "http_2xx", 3: "http_3xx", 4: "http_4xx", 5: "http_5xx"}
_INTERIM_CAP = 10
_APPROVAL = object()
_VANTAGES: tuple[Vantage, ...] = ("remote", "local")
_NONCHARACTERS = "\ufdd0-\ufdef" + "".join(chr(plane << 16 | low) for plane in range(17) for low in (0xFFFE, 0xFFFF))
_ENV_FORBIDDEN = re.compile(f"[\r\x85\u2028\u2029{_NONCHARACTERS}]")
_ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
# A value systemd's env-file.c ends on its own line. Once a bare character starts the value,
# it reads a quote as a literal character.
_ENV_VALUE = re.compile(
    r"""[ \t]*(?:(?:'[^']*'|"(?:[^"\\]|\\.)*")[ \t]*)*(?:(?:[^ \t'"\\]|\\.)(?:[^\\]|\\.)*)?"""
)
_ENV_ADDRESS = re.compile(r"""(["']?)([0-9.]*)\1""")
_PORT = re.compile(r"[0-9]{1,5}")
_TIMEOUT = 5.0
_LABELS = (
    "usage", "no_origin", "ambiguous_origin", "config_unreadable", "config_invalid", "origin_refused",
    "interrupted", "internal",
)


class ProbeRefusal(Exception):
    """A refusal code. It never carries the refused value."""


@dataclass(frozen=True)
class Origin:
    """Only `approved_origin()` can build one."""

    vantage: Vantage
    scheme: str
    host: str
    port: int
    approval: InitVar[object] = None

    def __post_init__(self, approval: object) -> None:
        ip = _ip(self.host)
        if self.vantage == "remote":
            named = ip is not None or _DNS_NAME.fullmatch(self.host)
            approved = self.scheme == "https" and named and 1 <= self.port <= 65535
        elif self.vantage == "local":
            near = ip is not None and (ip.is_loopback or ip in _SHARED_NETWORK)
            approved = self.scheme == "http" and near and 1024 <= self.port <= 65535
        else:
            approved = False
        if approval is not _APPROVAL or not approved:
            raise ProbeRefusal("origin_refused")


@dataclass(frozen=True)
class Probe:
    vantage: Vantage
    outcome: Outcome
    http_class: HttpClass
    observed_at: str
    body: bytes = field(default=b"", repr=False)
    server_signal: ServerSignal = "none"


@dataclass(frozen=True)
class ProbeResult:
    vantage: Vantage
    outcome: Classification
    http_class: HttpClass
    server_signal: ServerSignal
    observed_at: str
    snapshot_at: str | None = None
    freshness: Freshness = "unknown"
    freshness_age_seconds: int | None = None
    poller_health: PollerHealth = "none"


@dataclass(frozen=True)
class PairDiagnosis:
    remote_availability: RemoteAvailability
    local_health: LocalHealth
    diagnosis: Diagnosis
    next_action: NextAction


def _ip(host: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    try:
        return None if "%" in host else ipaddress.ip_address(host)
    except ValueError:
        return None


def approved_origin(vantage: Vantage, url: str) -> Origin:
    if _FORBIDDEN.search(url) or not url.isprintable():
        raise ProbeRefusal("origin_refused")
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        raise ProbeRefusal("origin_refused") from None
    if parts.path not in ("", "/") or not _AUTHORITY.fullmatch(parts.netloc):
        raise ProbeRefusal("origin_refused")
    if port is None:
        port = 443 if vantage == "remote" else 0
    return Origin(vantage, parts.scheme, parts.hostname or "", port, _APPROVAL)


def _read_text(path: str | Path) -> str:
    try:
        with open(path, "rb", opener=lambda name, flags: os.open(name, flags | os.O_NONBLOCK)) as source:
            if not stat.S_ISREG(os.fstat(source.fileno()).st_mode):
                raise ProbeRefusal("config_unreadable")
            raw = source.read(CONFIG_CAP + 1)
    except (OSError, ValueError):
        raise ProbeRefusal("config_unreadable") from None
    if len(raw) <= CONFIG_CAP and b"\0" not in raw:
        with contextlib.suppress(UnicodeDecodeError):
            return raw.decode("utf-8")
    # A refusal's traceback keeps this frame's locals.
    del raw
    raise ProbeRefusal("config_invalid")


def _unique_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    found = dict(pairs)
    if len(found) != len(pairs):
        raise ValueError("duplicate key")
    return found


def load_config(path: str | Path) -> dict[Vantage, Origin]:
    """Read `{"remote": url, "local": url}`, either key optional."""
    text = _read_text(path)
    try:
        data = json.loads(text, object_pairs_hook=_unique_keys)
    except (ValueError, RecursionError):
        data = None
    if not isinstance(data, dict) or data.keys() - set(_VANTAGES):
        raise ProbeRefusal("config_invalid")
    if not all(isinstance(url, str) for url in data.values()):
        raise ProbeRefusal("config_invalid")
    if not data:
        raise ProbeRefusal("no_origin")
    return {vantage: approved_origin(vantage, data[vantage]) for vantage in _VANTAGES if vantage in data}


def load_orch(path: str | Path) -> dict[Vantage, Origin]:
    """Read the one `qa_storage.evidence_url` the projects share."""
    path = Path(path)
    base, local = _read_text(path), None
    if overlay_enabled() and os.path.lexists(overlay_path(path)):
        local = _read_text(overlay_path(path))
    try:
        with tempfile.TemporaryDirectory(prefix="route-probe-") as scratch:
            copy = Path(scratch) / "orch.yml"
            copy.write_bytes(base.encode())
            if local is not None:
                overlay_path(copy).write_bytes(local.encode())
            config, findings = load_orch_yml(copy)
            data, overlay = effective(copy), read_overlay(copy)[0] or {}
    except OSError:
        raise ProbeRefusal("config_unreadable") from None
    if config is None or data is None or any(finding.severity == "error" for finding in findings):
        raise ProbeRefusal("config_invalid")
    # The merge lets a repeated overlay entry silently override the first.
    repos = [entry["repo"] for entry in overlay.get("projects", ())]
    if len(set(repos)) != len(repos):
        raise ProbeRefusal("config_invalid")
    # `config` holds a normalized evidence_url, which drops characters approved_origin() refuses.
    stores = [project.get("qa_storage", {}) for project in data["projects"]]
    origins = {approved_origin("remote", store["evidence_url"]) for store in stores if "evidence_url" in store}
    if not origins:
        raise ProbeRefusal("no_origin")
    if len(origins) > 1:
        raise ProbeRefusal("ambiguous_origin")
    return {"remote": origins.pop()}


def _env_settings(text: str) -> dict[str, str] | None:
    """Return TAILNET_IP and DASHBOARD_PORT, or None if any line is malformed or could join the next.

    It returns None, not a refusal, because a traceback would keep the other settings in this frame.
    """
    kept: dict[str, str] = {}
    seen: set[bytes] = set()
    for line in text.split("\n"):
        line = line.removesuffix("\r")
        if _ENV_FORBIDDEN.search(line):
            return None
        stripped = line.strip(" \t")
        if not stripped:
            continue
        if stripped[0] in "#;":
            if line.endswith("\\"):
                return None
            continue
        key, equals, value = line.partition("=")
        key = key.strip(" \t")
        if not _ENV_NAME.fullmatch(key) or not equals or not _ENV_VALUE.fullmatch(value):
            return None
        digest = hashlib.sha256(key.encode()).digest()
        if digest in seen:
            return None
        seen.add(digest)
        if key in ("TAILNET_IP", "DASHBOARD_PORT"):
            plain = _ENV_ADDRESS.fullmatch(value.strip(" \t"))
            if not plain:
                return None
            kept[key] = plain[2]
    return kept


def load_http_env(path: str | Path) -> dict[Vantage, Origin]:
    """Read TAILNET_IP and DASHBOARD_PORT, refusing any line systemd could join to the next."""
    kept = _env_settings(_read_text(path))
    if kept is None:
        raise ProbeRefusal("config_invalid")
    port = kept.get("DASHBOARD_PORT", "8787")
    if not _PORT.fullmatch(port):
        raise ProbeRefusal("config_invalid")
    if not kept.get("TAILNET_IP"):
        raise ProbeRefusal("no_origin")
    if _ip(kept["TAILNET_IP"]) is None:
        raise ProbeRefusal("config_invalid")
    return {"local": approved_origin("local", f"http://{kept['TAILNET_IP']}:{port}")}


def _origins(
    *, config: str | Path | None = None, orch: str | Path | None = None, http_env: str | Path | None = None,
) -> tuple[Origin, ...]:
    found: dict[Vantage, Origin] = {}
    for load, path in ((load_config, config), (load_orch, orch), (load_http_env, http_env)):
        if path is None:
            continue
        loaded = load(path)
        if found.keys() & loaded.keys():
            raise ProbeRefusal("ambiguous_origin")
        found |= loaded
    if not found:
        raise ProbeRefusal("no_origin")
    return tuple(found[vantage] for vantage in _VANTAGES if vantage in found)


class _FinalResponse(http.client.HTTPResponse):
    """`http.client` skips only 100, so it would report any other 1xx as the final status."""

    def begin(self) -> None:
        for _ in range(_INTERIM_CAP):
            super().begin()
            if self.status // 100 != 1:
                return
            self.headers = None  # type: ignore[assignment]
        raise http.client.HTTPException("too many interim responses")


def _strict_context() -> ssl.SSLContext:
    context = ssl.create_default_context()
    context.check_hostname = True
    context.verify_mode = ssl.CERT_REQUIRED
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    return context


def _now() -> datetime:
    return datetime.now(UTC)


def _server_signal(headers: http.client.HTTPMessage) -> ServerSignal:
    values = [text for value in headers.get_all("Server", []) if (text := value.strip(" \t"))]
    if not values:
        return "none"
    if len(values) == 1 and re.fullmatch(r"factory-dashboard(?:/[0-9A-Za-z._-]+)?", values[0]):
        return "dashboard_server"
    return "proxy_or_other"


def fetch(origin: Origin, *, timeout: float) -> Probe:
    """Send one fixed GET. `timeout` bounds each socket operation, not the whole probe."""
    if type(origin) is not Origin:
        raise TypeError("fetch() needs an approved Origin")
    observed_at = _now().strftime("%Y-%m-%dT%H:%M:%SZ")

    connection = (
        http.client.HTTPSConnection(origin.host, origin.port, timeout=timeout, context=_strict_context())
        if origin.scheme == "https"
        else http.client.HTTPConnection(origin.host, origin.port, timeout=timeout)
    )
    connection.response_class = _FinalResponse
    try:
        connection.putrequest("GET", "/status.json", skip_accept_encoding=True)
        for name, value in _HEADERS:
            connection.putheader(name, value)
        connection.endheaders()
        response = connection.getresponse()
        http_class = _EXACT_CLASSES.get(response.status) or _CLASSES.get(response.status // 100, "http_other")
        signal = _server_signal(response.headers)
        if http_class == "http_3xx":
            return Probe(origin.vantage, "redirect_refused", http_class, observed_at, server_signal=signal)
        body = response.read(BODY_CAP + 1)
        if len(body) > BODY_CAP:
            return Probe(origin.vantage, "oversize_body", http_class, observed_at, server_signal=signal)
        return Probe(origin.vantage, "http_response", http_class, observed_at, body, signal)
    except TimeoutError:
        return Probe(origin.vantage, "timeout", "none", observed_at)
    except ssl.SSLError:
        return Probe(origin.vantage, "tls_error", "none", observed_at)
    except (OSError, http.client.HTTPException):
        return Probe(origin.vantage, "transport_error", "none", observed_at)
    finally:
        connection.close()


def _utc(value: object) -> datetime | None:
    if isinstance(value, str) and _UTC_STAMP.fullmatch(value):
        with contextlib.suppress(ValueError):
            return datetime.fromisoformat(value)
    return None


def _reject_constant(_: str) -> NoReturn:
    raise ValueError("non-standard JSON constant")


def _snapshot(body: bytes) -> tuple[datetime, PollerHealth] | None:
    try:
        data = json.loads(body.decode("utf-8"), object_pairs_hook=_unique_keys, parse_constant=_reject_constant)
    except (ValueError, RecursionError):
        return None
    if not isinstance(data, dict) or data.get("schema") != _SNAPSHOT_SCHEMA:
        return None
    generated = _utc(data.get("generated_at"))
    epoch = data.get("generated_at_epoch")
    if generated is None or type(epoch) not in (int, float):
        return None
    second = int(generated.timestamp())
    if not second <= epoch < second + 1:
        return None

    poller = data.get("poller", {})
    if not isinstance(poller, dict):
        return None
    health = poller.get("health", {})
    if not isinstance(health, dict):
        return None
    if "state" not in health:
        return generated, "none"
    state = health["state"]
    if not isinstance(state, str):
        return None
    return generated, state if state in ("ok", "late", "stale") else "unknown"


def classify(probe: Probe, *, stale_after: int = STALE_AFTER_SECONDS) -> ProbeResult:
    observed = _utc(probe.observed_at)
    if (
        observed is None or probe.vantage not in _VANTAGES or probe.outcome not in get_args(Outcome)
        or probe.http_class not in get_args(HttpClass) or probe.server_signal not in get_args(ServerSignal)
    ):
        raise ProbeRefusal("internal")

    def result(outcome: Classification) -> ProbeResult:
        return ProbeResult(probe.vantage, outcome, probe.http_class, probe.server_signal, probe.observed_at)

    if probe.outcome != "http_response":
        return result(probe.outcome)
    if probe.http_class in ("http_401", "http_403"):
        return result("auth_challenge")
    if probe.http_class == "http_503":
        return result("service_unavailable")
    if probe.http_class != "http_200":
        return result("unexpected_http")

    snapshot = _snapshot(probe.body)
    if snapshot is None:
        return result("invalid_payload")
    generated, health = snapshot
    age = int((observed - generated).total_seconds())
    freshness: Freshness
    if health == "stale" or age > stale_after:
        freshness = "stale"
    elif age < -FUTURE_SKEW_SECONDS or health == "unknown":
        freshness = "unknown"
    else:
        freshness = "fresh"
    return ProbeResult(
        probe.vantage, "valid_read", probe.http_class, probe.server_signal, probe.observed_at,
        generated.isoformat().replace("+00:00", "Z"), freshness, age, health,
    )


def remote_availability(results: Sequence[ProbeResult]) -> RemoteAvailability:
    remote = [result for result in results if result.vantage == "remote"]
    if not remote:
        return "unverified"
    if len(remote) > 1:
        raise ProbeRefusal("internal")
    outcome, freshness = remote[0].outcome, remote[0].freshness
    if outcome == "auth_challenge":
        return "auth_gated"
    if outcome != "valid_read":
        return "unavailable"
    if freshness == "fresh":
        return "available"
    return "stale" if freshness == "stale" else "unverified"


_NEXT_ACTIONS: dict[Diagnosis, NextAction] = {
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


def _local_health(local: ProbeResult | None) -> LocalHealth:
    if local is None:
        return "unverified"
    if local.outcome == "auth_challenge":
        return "auth_gated"
    if local.outcome != "valid_read":
        return "unavailable"
    if local.freshness == "fresh":
        return "fresh"
    return "stale" if local.freshness == "stale" else "unverified"


def _pair_diagnosis(
    availability: RemoteAvailability,
    remote: ProbeResult | None,
    local_health: LocalHealth,
    local: ProbeResult | None,
) -> Diagnosis:
    if availability == "unavailable":
        if local_health == "unavailable":
            return "remote_unavailable_local_unavailable"
        outcome = remote.outcome if remote is not None else None
        if local_health == "auth_gated":
            if outcome == "service_unavailable":
                return "remote_503_local_auth_challenge"
            if outcome == "timeout":
                return "remote_timeout_local_auth_challenge"
            if outcome == "tls_error":
                return "remote_tls_error_local_auth_challenge"
            return "remote_unavailable_local_auth_challenge"
        if local_health == "stale":
            return (
                "remote_503_local_stale_health"
                if outcome == "service_unavailable"
                else "remote_unavailable_local_stale_health"
            )
        if local_health == "fresh":
            return (
                "remote_503_local_fresh"
                if outcome == "service_unavailable"
                else "remote_unavailable_local_fresh"
            )
        return (
            "remote_503_local_unverified"
            if outcome == "service_unavailable"
            else "remote_unavailable_local_unverified"
        )

    if availability == "stale" or local_health == "stale":
        return "stale_health"

    if availability == "available":
        if local is None:
            return "remote_only_healthy"
        if local_health == "fresh":
            return "both_vantages_healthy"
        if local_health == "auth_gated":
            return "remote_healthy_local_auth_challenge"
        return "remote_healthy_local_degraded"

    if availability == "auth_gated":
        if local_health == "unavailable":
            return "remote_auth_gated_local_unavailable"
        return "remote_auth_gated"

    if local_health == "auth_gated":
        return "local_auth_only_remote_unverified"
    if local_health == "unavailable":
        return "local_only_unavailable_remote_unverified"
    if local_health == "fresh":
        return "local_only_remote_unverified"
    if remote is not None and local is None:
        return "remote_unverified"
    return "both_vantages_unverified"


def diagnose_pair(results: Sequence[ProbeResult]) -> PairDiagnosis:
    if isinstance(results, (str, bytes)):
        raise ProbeRefusal("internal")
    try:
        items = tuple(results)
    except TypeError:
        raise ProbeRefusal("internal") from None
    by_vantage: dict[Vantage, ProbeResult] = {}
    for result in items:
        if (
            not isinstance(result, ProbeResult)
            or result.vantage not in _VANTAGES
            or result.vantage in by_vantage
            or result.outcome not in get_args(Classification)
            or result.freshness not in get_args(Freshness)
        ):
            raise ProbeRefusal("internal")
        by_vantage[result.vantage] = result

    availability = remote_availability(items)
    if availability not in get_args(RemoteAvailability):
        raise ProbeRefusal("internal")
    remote = by_vantage.get("remote")
    local = by_vantage.get("local")
    local_health = _local_health(local)
    diagnosis = _pair_diagnosis(availability, remote, local_health, local)
    return PairDiagnosis(availability, local_health, diagnosis, _NEXT_ACTIONS[diagnosis])


class _SafeParser(argparse.ArgumentParser):
    """argparse's own message would echo the argument it refuses."""

    def error(self, message: str) -> NoReturn:
        raise ProbeRefusal("usage")

    def print_help(self, file: object = None) -> None:
        """argparse would leave the text for Python to flush at exit, past main()'s error handling."""
        _write(self.format_help())


class _Once(argparse.Action):
    def __call__(self, parser, namespace, values, option_string=None) -> None:
        if getattr(namespace, self.dest) is not None:
            raise ProbeRefusal("usage")
        setattr(namespace, self.dest, values)


def _parser() -> argparse.ArgumentParser:
    parser = _SafeParser(prog="route_probe", description=__doc__, allow_abbrev=False)
    parser.add_argument("--config", action=_Once, metavar="PATH", help="JSON file naming the remote and local origins")
    parser.add_argument("--orch", action=_Once, metavar="PATH", help="orch.yml whose evidence_url is the remote origin")
    parser.add_argument("--http-env", action=_Once, metavar="PATH", help="dashboard env file naming the local origin")
    parser.add_argument("--json", action="store_true", help="print one JSON line")
    return parser


_FIELDS: dict[str, Callable[[object], bool]] = {
    "vantage": lambda value: value in get_args(Vantage),
    "outcome": lambda value: value in get_args(Classification),
    "http_class": lambda value: value in get_args(HttpClass),
    "server_signal": lambda value: value in get_args(ServerSignal),
    "observed_at": lambda value: _utc(value) is not None,
    "snapshot_at": lambda value: value is None or _utc(value) is not None,
    "freshness": lambda value: value in get_args(Freshness),
    "freshness_age_seconds": lambda value: value is None or type(value) is int,
    "poller_health": lambda value: value in get_args(PollerHealth),
}


_PAIR_FIELDS: dict[str, Callable[[object], bool]] = {
    "remote_availability": lambda value: value in get_args(RemoteAvailability),
    "local_health": lambda value: value in get_args(LocalHealth),
    "diagnosis": lambda value: value in get_args(Diagnosis),
    "next_action": lambda value: value in get_args(NextAction),
}


def _render(results: Sequence[ProbeResult], pair: PairDiagnosis, as_json: bool) -> str:
    rows = [{name: getattr(result, name) for name in _FIELDS} for result in results]
    bounded = all(_FIELDS[name](value) for row in rows for name, value in row.items())
    if not bounded or not isinstance(pair, PairDiagnosis):
        raise ProbeRefusal("internal")
    pair_values = {name: getattr(pair, name) for name in _PAIR_FIELDS}
    if not all(_PAIR_FIELDS[name](value) for name, value in pair_values.items()):
        raise ProbeRefusal("internal")
    summary = {**pair_values, "stale_after_seconds": STALE_AFTER_SECONDS}
    if as_json:
        return json.dumps({"schema": "factory-route-probe/v3", "probes": rows, **summary}, sort_keys=True) + "\n"
    return "".join(
        " ".join(f"{name}={'none' if value is None else value}" for name, value in line.items()) + "\n"
        for line in (*rows, summary)
    )


def _write(text: str) -> None:
    try:
        sys.stdout.write(text)
        sys.stdout.flush()
    except OSError:
        # At exit Python flushes the unwritten text again and prints its own error if that fails.
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
        raise


def main(argv: Sequence[str] | None = None) -> int:
    """Return 0 if remote is available and every vantage gave a fresh valid read, 1 if not, 2 if there is no result."""
    try:
        # A warning prints a source path.
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            args = _parser().parse_args(argv)
            origins = _origins(config=args.config, orch=args.orch, http_env=args.http_env)
            results = [classify(fetch(origin, timeout=_TIMEOUT)) for origin in origins]
            pair = diagnose_pair(results)
            _write(_render(results, pair, args.json))
        all_fresh = all((result.outcome, result.freshness) == ("valid_read", "fresh") for result in results)
        return 0 if pair.remote_availability == "available" and all_fresh else 1
    except ProbeRefusal as refusal:
        label = str(refusal) if str(refusal) in _LABELS else "internal"
    except KeyboardInterrupt:
        label = "interrupted"
    except Exception:
        label = "internal"
    sys.stderr.write(f"route_probe: error={label}\n")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
