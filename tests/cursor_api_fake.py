from __future__ import annotations

from collections import deque
from collections.abc import Mapping
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import threading
from typing import Any

RECORDED_ENVIRONMENTS_RESPONSE: dict[str, Any] = {
    "items": [
        {
            "id": "b41b4e68-e28a-11f1-8120-06b44be262b7",
            "owner": "personal",
            "repos": [{"url": "https://github.com/maxharris1/nsa-case-navigator"}],
            "createdAt": "2026-11-17T13:27:58.023Z",
            "updatedAt": "2026-11-17T13:27:58.023Z",
        },
        {
            "id": "0e477120-dca1-11f1-8120-06b44be262b7",
            "owner": "personal",
            "repos": [{"url": "https://github.com/maxharris1/factory"}],
            "createdAt": "2026-11-10T00:52:51.259Z",
            "updatedAt": "2026-11-10T00:52:51.259Z",
        },
        {
            "id": "fccad849-d7d4-11f1-ba91-f63b1661ac50",
            "owner": "personal",
            "repos": [{"url": "https://github.com/aut0-code/aut0-infrastructure"}],
            "createdAt": "2026-11-03T22:21:59.936Z",
            "updatedAt": "2026-11-03T22:21:59.936Z",
        },
        {
            "id": "962bdb84-d16d-11f1-89ee-7aa6f0729b11",
            "owner": "personal",
            "repos": [{"url": "https://github.com/maxharris1/tracy-harris-coaching"}],
            "createdAt": "2026-10-26T18:46:42.627Z",
            "updatedAt": "2026-10-26T18:46:42.627Z",
        },
        {
            "id": "a1dc709d-a8af-11f1-b532-320a589b8025",
            "name": "maxharris1/cleffy",
            "owner": "personal",
            "repos": [{"url": "https://github.com/maxharris1/cleffy"}],
            "createdAt": "2026-09-04T22:26:11.349Z",
            "updatedAt": "2026-09-05T12:34:44.308Z",
        },
        {
            "id": "d4e3fbc8-a797-11f1-a7d1-d6b4613131ce",
            "owner": "personal",
            "repos": [{"url": "https://github.com/maxharris1/Cleffy"}],
            "repoFile": {
                "url": "https://github.com/maxharris1/Cleffy",
                "path": ".cursor/environment.json",
            },
            "createdAt": "2026-09-03T13:03:17.832Z",
            "updatedAt": "2026-09-03T13:03:17.832Z",
        },
        {
            "id": "00cfc2a7-a44f-11f1-a7d1-d6b4613131ce",
            "owner": "personal",
            "repos": [{"url": "https://github.com/maxharris1/sheet_music_scribbler"}],
            "repoFile": {
                "url": "https://github.com/maxharris1/sheet_music_scribbler",
                "path": ".cursor/environment.json",
            },
            "createdAt": "2026-08-30T08:44:24.811Z",
            "updatedAt": "2026-08-30T08:44:24.811Z",
        },
        {
            "id": "62b40b33-80a9-11f1-ba66-0e7d0216e441",
            "owner": "personal",
            "repos": [{"url": "https://github.com/aut0-code/aut0"}],
            "repoFile": {
                "url": "https://github.com/aut0-code/aut0",
                "path": ".cursor/environment.json",
            },
            "createdAt": "2026-07-16T00:00:41.895Z",
            "updatedAt": "2026-08-11T22:04:18.283Z",
        },
        {
            "id": "b87242fd-7036-11f1-8cbf-12b154d6cb29",
            "name": "aut0-code/aut0",
            "owner": "personal",
            "repos": [{"url": "https://github.com/aut0-code/aut0"}],
            "repoFile": {
                "url": "https://github.com/aut0-code/aut0",
                "path": ".cursor/environment.json",
            },
            "createdAt": "2026-06-25T01:39:35.019Z",
            "updatedAt": "2026-06-25T17:48:10.499Z",
        },
        {
            "id": "62209c3b-6f19-11f1-8cbf-12b154d6cb29",
            "owner": "personal",
            "repos": [],
            "createdAt": "2026-06-23T15:37:03.633Z",
            "updatedAt": "2026-06-23T15:37:03.633Z",
        },
    ]
}

RECORDED_INVALID_API_KEY_RESPONSE: dict[str, str] = {
    "code": "error",
    "message": "Invalid User API Key",
}

RECORDED_UNKNOWN_ENV_RESPONSE: dict[str, dict[str, str]] = {
    "error": {
        "code": "validation_error",
        "message": (
            'No cloud environment named "factory" was found. To select an environment '
            "that has no saved name, pass its id as env.id. GET /v1/environments lists "
            "your environments and their ids."
        ),
    }
}


@dataclass(frozen=True)
class RecordedRequest:
    method: str
    path: str
    headers: Mapping[str, str]
    body_bytes: bytes
    json_body: Any

    def header(self, name: str) -> str | None:
        target = name.lower()
        for key, value in self.headers.items():
            if key.lower() == target:
                return value
        return None


@dataclass(frozen=True)
class ScriptedResponse:
    status: int = 200
    body: bytes | str | Mapping[str, Any] | list[Any] | None = None
    headers: Mapping[str, str] = field(default_factory=dict)
    delay_seconds: float = 0.0


def _encode_body(
    body: bytes | str | Mapping[str, Any] | list[Any] | None,
) -> tuple[bytes, str]:
    if body is None:
        return b"", "application/json"
    if isinstance(body, bytes):
        return body, "application/octet-stream"
    if isinstance(body, str):
        return body.encode("utf-8"), "text/plain; charset=utf-8"
    return json.dumps(body).encode("utf-8"), "application/json"


class _QuietThreadingHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True

    def handle_error(self, request: Any, client_address: Any) -> None:
        return


class CursorApiFake:
    def __init__(self, *, expected_key: str | None = None) -> None:
        self._expected_key = expected_key
        self._lock = threading.Lock()
        self._requests: list[RecordedRequest] = []
        self._queue: deque[ScriptedResponse] = deque()
        self._stop_event = threading.Event()
        self._server = _QuietThreadingHTTPServer(("127.0.0.1", 0), self._make_handler())
        self._thread = threading.Thread(
            target=self._server.serve_forever,
            kwargs={"poll_interval": 0.01},
            daemon=True,
        )
        self._closed = False
        self._thread.start()

    @property
    def port(self) -> int:
        return int(self._server.server_address[1])

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    @property
    def requests(self) -> list[RecordedRequest]:
        with self._lock:
            return list(self._requests)

    def clear_requests(self) -> None:
        with self._lock:
            self._requests.clear()

    def queue_response(
        self,
        status: int,
        body: bytes | str | Mapping[str, Any] | list[Any] | None = None,
        *,
        headers: Mapping[str, str] | None = None,
        delay_seconds: float = 0.0,
    ) -> None:
        with self._lock:
            self._queue.append(
                ScriptedResponse(
                    status=status,
                    body=body,
                    headers=dict(headers or {}),
                    delay_seconds=delay_seconds,
                )
            )

    def queue_redirect(
        self,
        status: int,
        location: str,
        *,
        body: bytes | str | Mapping[str, Any] | None = None,
    ) -> None:
        self.queue_response(status, body, headers={"Location": location})

    def queue_delay(
        self,
        delay_seconds: float,
        *,
        status: int = 200,
        body: bytes | str | Mapping[str, Any] | None = None,
    ) -> None:
        self.queue_response(status, body, delay_seconds=delay_seconds)

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._stop_event.set()
        self._server.shutdown()
        self._thread.join(timeout=5.0)
        self._server.server_close()

    def __enter__(self) -> CursorApiFake:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    def _is_authorized(self, auth_header: str | None) -> bool:
        if not auth_header:
            return False
        if self._expected_key is not None:
            return auth_header == f"Bearer {self._expected_key}"
        scheme, _, token = auth_header.partition(" ")
        return scheme.lower() in {"bearer", "basic"} and bool(token.strip())

    def _next_response(self, recorded: RecordedRequest) -> ScriptedResponse:
        with self._lock:
            self._requests.append(recorded)
            if self._queue:
                return self._queue.popleft()
        if not self._is_authorized(recorded.header("Authorization")):
            return ScriptedResponse(status=401, body=RECORDED_INVALID_API_KEY_RESPONSE)
        if recorded.method == "GET" and recorded.path == "/v1/environments":
            return ScriptedResponse(status=200, body=RECORDED_ENVIRONMENTS_RESPONSE)
        return ScriptedResponse(status=404, body={"error": {"code": "not_found", "message": "Not found"}})

    def _make_handler(self) -> type[BaseHTTPRequestHandler]:
        fake = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: Any) -> None:
                return

            def _handle(self) -> None:
                length_raw = self.headers.get("Content-Length", "0")
                length = int(length_raw) if length_raw.isdigit() else 0
                body_bytes = self.rfile.read(length) if length > 0 else b""
                json_body: Any = None
                if body_bytes:
                    try:
                        json_body = json.loads(body_bytes.decode("utf-8"))
                    except (UnicodeDecodeError, ValueError):
                        json_body = None
                recorded = RecordedRequest(
                    method=self.command,
                    path=self.path,
                    headers=dict(self.headers.items()),
                    body_bytes=body_bytes,
                    json_body=json_body,
                )
                response = fake._next_response(recorded)
                if response.delay_seconds > 0 and fake._stop_event.wait(response.delay_seconds):
                    return
                payload, default_content_type = _encode_body(response.body)
                try:
                    self.send_response(response.status)
                    has_content_type = any(k.lower() == "content-type" for k in response.headers)
                    if not has_content_type:
                        self.send_header("Content-Type", default_content_type)
                    for key, value in response.headers.items():
                        self.send_header(key, value)
                    self.send_header("Content-Length", str(len(payload)))
                    self.send_header("Connection", "close")
                    self.end_headers()
                    if payload:
                        self.wfile.write(payload)
                except (BrokenPipeError, ConnectionResetError, OSError):
                    return

            do_GET = _handle
            do_POST = _handle
            do_PUT = _handle
            do_DELETE = _handle
            do_PATCH = _handle

        return Handler
