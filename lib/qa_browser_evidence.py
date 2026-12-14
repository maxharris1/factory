from __future__ import annotations

from collections.abc import Iterator, Mapping, Sequence
from contextlib import ExitStack, contextmanager
from functools import partial
from time import monotonic
from typing import Any

from lib.qa_capabilities import MEASURED, UNAVAILABLE

MAX_EVENTS = 100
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


def _dimensions(page: Any, selector: str | None = None) -> dict | None:
    try:
        if selector is None:
            rect = page.viewport_size
            fields = ("width", "height")
        else:
            rect = page.locator(selector).bounding_box(timeout=500)
            fields = ("x", "y", "width", "height")
        if not rect:
            return None
        dimensions = {key: rect[key] for key in fields}
    except Exception:
        return None
    if all(type(value) in (int, float) and abs(value) <= 10**7 for value in dimensions.values()):
        return dimensions
    return None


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
        for signal in ("response", "requestfailed", "console", "weberror"):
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
