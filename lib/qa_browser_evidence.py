from __future__ import annotations

from collections.abc import Iterator, Mapping, Sequence
from contextlib import ExitStack, contextmanager
from functools import partial
from time import monotonic
from typing import Any

from lib.qa_capabilities import MEASURED, UNAVAILABLE

MAX_EVENTS = 100
_SIGNALS = ("response", "requestfailed", "console", "weberror")
_BOUND = 10**7
_ACTIONS = {"navigate", "reload", "back", "forward", "click", "fill", "press", "select", "scroll", "hover", "wait"}
_KINDS = {"navigation", "response", "requestfailed", "console", "pageerror"}
_METHODS = {"GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"}
_RESOURCES = {"document", "stylesheet", "image", "media", "font", "script", "xhr", "fetch", "websocket", "manifest"}
_LEVELS = {"log", "debug", "info", "warning", "error", "assert", "trace"}
_ERRORS = {"Error", "TypeError", "RangeError", "SyntaxError", "ReferenceError", "URIError", "EvalError"}


def _allowed(value: object, choices: set[str]) -> str:
    return value if type(value) is str and value in choices else "other"


def _event(data: Mapping[str, object]) -> dict:
    kind = _allowed(data.get("kind"), _KINDS)
    event: dict = {"kind": kind}
    if kind in {"navigation", "response", "requestfailed"}:
        if "method" in data:
            event["method"] = _allowed(data["method"], _METHODS)
        if "resource_type" in data:
            event["resource_type"] = _allowed(data["resource_type"], _RESOURCES)
    status = data.get("status")
    if kind in {"navigation", "response"} and type(status) is int and 100 <= status <= 599:
        event["status"] = status
    if kind == "console" and "level" in data:
        event["level"] = _allowed(data["level"], _LEVELS)
    if kind == "pageerror" and "name" in data:
        event["name"] = _allowed(data["name"], _ERRORS)
    return event


def _observed(signal: str, payload: Any) -> dict:
    if signal == "console":
        return _event({"kind": signal, "level": payload.type})
    if signal == "weberror":
        return _event({"kind": "pageerror", "name": payload.error.name})
    request = payload.request if signal == "response" else payload
    data = {"kind": signal, "method": request.method, "resource_type": request.resource_type}
    if signal == "response":
        data["status"] = payload.status
        if request.is_navigation_request():
            data["kind"] = "navigation"
    return _event(data)


def _rect(rect: object, fields: tuple[str, ...]) -> dict[str, int | float] | None:
    if not isinstance(rect, Mapping):
        return None
    try:
        dimensions = {key: rect[key] for key in fields}
    except KeyError:
        return None
    if all(type(value) in (int, float) and abs(value) <= _BOUND for value in dimensions.values()):
        return dimensions
    return None


def _dimensions(page: Any, selector: str | None = None) -> dict[str, int | float] | None:
    try:
        if selector is None:
            rect = page.viewport_size
            fields: tuple[str, ...] = ("width", "height")
        else:
            rect = page.locator(selector).bounding_box(timeout=500)
            fields = ("x", "y", "width", "height")
    except Exception:
        return None
    return _rect(rect, fields)


def _events(value: object, field: str) -> Sequence[Mapping[str, object]]:
    if isinstance(value, (str, bytes, bytearray)) or not isinstance(value, Sequence):
        raise ValueError(f"browser report {field} must be a sequence")
    if not all(isinstance(item, Mapping) for item in value):
        raise ValueError(f"browser report {field} entries must be mappings")
    return value


def _observed_event(data: Mapping[str, object]) -> dict[str, object]:
    event = _event(data)
    at_ms = data.get("at_ms")
    if type(at_ms) is int and 0 <= at_ms <= _BOUND:
        event["at_ms"] = at_ms
    return event


def sanitize_report(report: object) -> dict[str, object]:
    if not isinstance(report, Mapping):
        raise ValueError("browser report must be a mapping")
    raw_expected = _events(report.get("expected"), "expected")
    raw_observed = _events(report.get("observed"), "observed")
    raw_inst = report.get("instrumentation", {})
    if not isinstance(raw_inst, Mapping):
        raise ValueError("browser report instrumentation must be a mapping")
    duration = report.get("duration_ms")
    return {
        "action": _allowed(report.get("action"), _ACTIONS),
        "expected": [_event(entry) for entry in raw_expected[:MAX_EVENTS]],
        "observed": [_observed_event(entry) for entry in raw_observed[:MAX_EVENTS]],
        "instrumentation": {
            signal: raw_inst[signal]
            if type(raw_inst.get(signal)) is str and raw_inst.get(signal) in (MEASURED, UNAVAILABLE)
            else UNAVAILABLE
            for signal in _SIGNALS
        },
        "truncated": (report.get("truncated") is True)
        or len(raw_expected) > MAX_EVENTS
        or len(raw_observed) > MAX_EVENTS,
        "duration_ms": duration if type(duration) is int and 0 <= duration <= _BOUND else 0,
        "viewport": _rect(report.get("viewport"), ("width", "height")),
        "geometry": _rect(report.get("geometry"), ("x", "y", "width", "height")),
    }


@contextmanager
def capture_action(
    page: Any,
    action: str,
    *,
    expected: Sequence[Mapping[str, object]] = (),
    selector: str | None = None,
) -> Iterator[dict]:
    observed: list[dict] = []
    instrumentation: dict[str, str] = {}
    report = {
        "action": _allowed(action, _ACTIONS),
        "expected": [_event(event) for event in expected[:MAX_EVENTS]],
        "observed": observed,
        "instrumentation": instrumentation,
        "truncated": len(expected) > MAX_EVENTS,
    }
    context = getattr(page, "context", None)
    active = False

    def record(signal: str, payload: Any) -> None:
        if not active:
            return
        if len(observed) >= MAX_EVENTS:
            report["truncated"] = True
            return
        try:
            event = _observed(signal, payload)
        except Exception:
            instrumentation[signal] = UNAVAILABLE
            return
        observed.append({**event, "at_ms": round((monotonic() - start) * 1000)})

    with ExitStack() as listeners:
        for signal in _SIGNALS:
            callback = partial(record, signal)
            try:
                remove = context.remove_listener
                context.on(signal, callback)
            except Exception:
                instrumentation[signal] = UNAVAILABLE
            else:
                listeners.callback(remove, signal, callback)
                instrumentation[signal] = MEASURED
        start = monotonic()
        active = True
        try:
            yield report
        finally:
            active = False
            report["duration_ms"] = round((monotonic() - start) * 1000)
            report["viewport"] = _dimensions(page)
            report["geometry"] = _dimensions(page, selector) if selector is not None else None
