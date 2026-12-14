from __future__ import annotations

import json
from collections import defaultdict
from types import SimpleNamespace

import pytest

from lib import qa_browser_evidence as browser


class Context:
    def __init__(self, *unsupported):
        self.listeners = defaultdict(list)
        self.unsupported = unsupported

    def on(self, event, callback):
        if event in self.unsupported:
            raise NotImplementedError(event)
        self.listeners[event].append(callback)

    def remove_listener(self, event, callback):
        self.listeners[event].remove(callback)

    def emit(self, event, payload):
        for callback in self.listeners[event]:
            callback(payload)


@pytest.fixture
def page():
    return SimpleNamespace(
        context=Context(),
        viewport_size={"width": 1280, "height": 720},
        locator=lambda selector: SimpleNamespace(
            bounding_box=lambda *, timeout: {"x": -2.5, "y": 10, "width": 80, "height": 35}
        ),
    )


def test_navigation_and_failed_request_record_expected_and_observed(page, monkeypatch):
    now = 100.0
    monkeypatch.setattr(browser, "monotonic", lambda: now)
    expected = [
        {"kind": "navigation", "method": "GET", "status": 200},
        {"kind": "response", "method": "POST", "status": 201},
    ]
    with browser.capture_action(page, "navigate", expected=expected, selector="#save") as report:
        now += 0.25
        document = SimpleNamespace(method="GET", resource_type="document", is_navigation_request=lambda: True)
        page.context.emit("response", SimpleNamespace(request=document, status=200))
        now += 0.125
        page.context.emit("requestfailed", SimpleNamespace(method="POST", resource_type="fetch"))
        page.context.emit("console", SimpleNamespace(type="warning"))
        page.context.emit("weberror", SimpleNamespace(error=SimpleNamespace(name="TypeError")))
        now += 0.125

    assert report["action"] == "navigate"
    assert report["expected"] == expected
    assert report["observed"] == [
        {"kind": "navigation", "method": "GET", "resource_type": "document", "status": 200, "at_ms": 250},
        {"kind": "requestfailed", "method": "POST", "resource_type": "fetch", "at_ms": 375},
        {"kind": "console", "level": "warning", "at_ms": 375},
        {"kind": "pageerror", "name": "TypeError", "at_ms": 375},
    ]
    assert report["duration_ms"] == 500
    assert report["viewport"] == {"width": 1280, "height": 720}
    assert report["geometry"] == {"x": -2.5, "y": 10, "width": 80, "height": 35}
    assert not report["truncated"]
    assert not any(page.context.listeners.values())


def test_missing_instrumentation_is_distinct_from_quiet_listeners(page):
    page.context = Context("requestfailed", "weberror")
    page.viewport_size = None
    with browser.capture_action(page, "click") as partial:
        pass
    with browser.capture_action(object(), "click") as missing:
        pass

    assert partial["observed"] == missing["observed"] == []
    assert partial["instrumentation"] == {
        "response": "measured", "console": "measured", "requestfailed": "unavailable", "weberror": "unavailable"
    }
    assert set(missing["instrumentation"].values()) == {"unavailable"}
    assert partial["viewport"] is partial["geometry"] is None


def test_only_permitted_metadata_from_the_isolated_context_reaches_json(page):
    private = {
        "url": "https://user:private@fixture.invalid/private?key=private#private",
        "headers": {"Cookie": "private"},
        "body": "private",
        "text": "private",
    }
    other = SimpleNamespace(context=Context())
    request = SimpleNamespace(method="GET", resource_type="xhr", is_navigation_request=lambda: False, **private)
    page.viewport_size.update(private)
    with browser.capture_action(page, "click", expected=[{"kind": "response", "status": 200, **private}]) as report:
        with browser.capture_action(other, "reload") as unrelated:
            other.context.emit("response", SimpleNamespace(request=request, status=403))
        page.context.emit("response", SimpleNamespace(request=request, status=503, **private))
        page.context.emit("console", SimpleNamespace(type="error", **private))
        page.context.emit("weberror", SimpleNamespace(error=SimpleNamespace(name="private", message="private")))
        page.context.emit("requestfailed", SimpleNamespace(method="private", resource_type="private", **private))

    assert "private" not in json.dumps(report, allow_nan=False)
    assert report["expected"] == [{"kind": "response", "status": 200}]
    assert [event["kind"] for event in report["observed"]] == ["response", "console", "pageerror", "requestfailed"]
    assert report["observed"][0]["status"] == 503
    assert [event["status"] for event in unrelated["observed"]] == [403]


def test_rejects_free_text_and_invalid_numbers(page):
    page.viewport_size["width"] = float("inf")
    page.locator = lambda selector: SimpleNamespace(bounding_box=lambda **kwargs: {"x": "private"})
    with browser.capture_action(page, "private", selector="private", expected=[{"kind": "private"}]) as report:
        page.context.emit("console", SimpleNamespace(type="private"))
        request = SimpleNamespace(method="private", resource_type="private", is_navigation_request=lambda: False)
        page.context.emit("response", SimpleNamespace(request=request, status="private"))
    assert report["viewport"] is report["geometry"] is None
    assert "private" not in json.dumps(report, allow_nan=False)


def test_capture_is_bounded_even_with_excess_expectations(page):
    expected = [{"kind": "navigation", "status": 200, "method": "OPTIONS", "resource_type": "stylesheet"}] * 1000
    with browser.capture_action(page, "navigate", expected=expected) as report:
        request = SimpleNamespace(method="OPTIONS", resource_type="stylesheet", is_navigation_request=lambda: True)
        for _ in range(1000):
            page.context.emit("response", SimpleNamespace(request=request, status=200))

    assert len(report["expected"]) == len(report["observed"]) == browser.MAX_EVENTS
    assert report["truncated"]
    assert len(json.dumps(report).encode()) <= 32 * 1024


def test_cleanup_after_action_error_preserves_other_listeners_and_stops_late_events(page):
    existing = []
    page.context.on("console", existing.append)
    message = SimpleNamespace(type="error")
    with pytest.raises(RuntimeError, match="journey stopped"):
        with browser.capture_action(page, "click") as report:
            late = page.context.listeners["console"][-1]
            raise RuntimeError("journey stopped")

    page.context.emit("console", message)
    late(message)
    assert existing == [message]
    assert report["observed"] == []
    assert sum(map(len, page.context.listeners.values())) == 1


def test_diagnostic_failure_does_not_hide_the_action_error(page):
    def unavailable(selector):
        raise RuntimeError("private selector")

    page.locator = unavailable
    with pytest.raises(ValueError, match="action failed"):
        with browser.capture_action(page, "press", selector="#missing") as report:
            page.context.emit("response", object())
            raise ValueError("action failed")

    assert report["geometry"] is None
    assert report["instrumentation"]["response"] == "unavailable"
    assert not any(page.context.listeners.values())
    assert "private" not in json.dumps(report)


def test_sanitize_report_enforces_schema_bounds_and_truncation():
    for invalid in (
        "not-a-mapping",
        {"expected": "not-a-sequence", "observed": []},
        {"expected": [], "observed": ["not-a-mapping"]},
        {"expected": [], "observed": [], "instrumentation": "bad"},
        {"action": "click"},
    ):
        with pytest.raises(ValueError):
            browser.sanitize_report(invalid)

    excess = [{"kind": "response", "status": 200, "secret": "drop"}] * (browser.MAX_EVENTS + 5)
    sanitized = browser.sanitize_report(
        {
            "action": "click",
            "expected": excess,
            "observed": [{"kind": "console", "level": "error", "at_ms": 15, "extra": "drop"}, {"kind": "console", "at_ms": -1}],
            "instrumentation": {"response": "measured", "console": "bogus"},
            "duration_ms": 10**7 + 1,
            "viewport": {"width": 1280, "height": 720, "extra": "drop"},
            "geometry": {"x": 0, "y": 0, "width": float("nan"), "height": 10},
            "smuggled": "drop",
        }
    )

    assert set(sanitized) == {
        "action",
        "expected",
        "observed",
        "instrumentation",
        "truncated",
        "duration_ms",
        "viewport",
        "geometry",
    }
    assert len(sanitized["expected"]) == browser.MAX_EVENTS
    assert sanitized["truncated"] is True
    assert sanitized["observed"] == [{"kind": "console", "level": "error", "at_ms": 15}, {"kind": "console"}]
    assert sanitized["instrumentation"] == {
        "response": "measured",
        "requestfailed": "unavailable",
        "console": "unavailable",
        "weberror": "unavailable",
    }
    assert sanitized["duration_ms"] == 0
    assert sanitized["viewport"] == {"width": 1280, "height": 720}
    assert sanitized["geometry"] is None
    assert "drop" not in json.dumps(sanitized, allow_nan=False)
