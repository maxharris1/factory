"""Read-only transport for the operator route probe."""

from __future__ import annotations

import http.client
import ipaddress
import re
import ssl
from dataclasses import InitVar, dataclass, field
from datetime import UTC, datetime
from typing import Literal
from urllib.parse import urlsplit

Vantage = Literal["remote", "local"]
Outcome = Literal["http_response", "redirect_refused", "oversize_body", "timeout", "tls_error", "transport_error"]
HttpClass = Literal[
    "none", "http_2xx", "http_3xx", "http_401", "http_403", "http_4xx", "http_503", "http_5xx", "http_other",
]

BODY_CAP = 1024 * 1024
_HEADERS = (("Accept", "application/json"), ("User-Agent", "factory-route-probe"), ("Connection", "close"))
_SHARED_NETWORK = ipaddress.ip_network("100.64.0.0/10")
_LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
_DNS_NAME = re.compile(rf"(?=.{{1,253}}\Z){_LABEL}(?:\.{_LABEL})*", re.ASCII)
_AUTHORITY = re.compile(r"(?:\[[0-9A-Fa-f:.]+\]|[0-9A-Za-z.-]+)(?::[0-9]+)?")
_FORBIDDEN = re.compile(r"[%@?#\\\s]")
_EXACT_CLASSES: dict[int, HttpClass] = {401: "http_401", 403: "http_403", 503: "http_503"}
_CLASSES: dict[int, HttpClass] = {2: "http_2xx", 3: "http_3xx", 4: "http_4xx", 5: "http_5xx"}
_INTERIM_CAP = 10
_APPROVAL = object()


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


def fetch(origin: Origin, *, timeout: float) -> Probe:
    """Send one fixed GET. `timeout` bounds each socket operation, not the whole probe."""
    if type(origin) is not Origin:
        raise TypeError("fetch() needs an approved Origin")
    observed_at = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")

    def probe(outcome: Outcome, http_class: HttpClass = "none", body: bytes = b"") -> Probe:
        return Probe(origin.vantage, outcome, http_class, observed_at, body)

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
        if http_class == "http_3xx":
            return probe("redirect_refused", http_class)
        body = response.read(BODY_CAP + 1)
        if len(body) > BODY_CAP:
            return probe("oversize_body", http_class)
        return probe("http_response", http_class, body)
    except TimeoutError:
        return probe("timeout")
    except ssl.SSLError:
        return probe("tls_error")
    except (OSError, http.client.HTTPException):
        return probe("transport_error")
    finally:
        connection.close()
