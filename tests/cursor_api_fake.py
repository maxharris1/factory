from __future__ import annotations

from collections import deque
from collections.abc import Mapping
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import re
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


RECORDED_ENV_ID = "0e477120-dca1-11f1-8120-06b44be262b7"
RECORDED_TIMESTAMP = "2026-11-29T01:07:47.901Z"
RECORDED_RUN_NOT_CANCELLABLE_RESPONSE: dict[str, dict[str, str]] = {
    "error": {"code": "run_not_cancellable", "message": "Run is already finished"}
}
ALIVE_RUN_STATUSES = frozenset({"CREATING", "RUNNING", "WAITING_FOR_BACKGROUND_WORK"})
_NOT_FOUND: dict[str, dict[str, str]] = {"error": {"code": "not_found", "message": "Not found"}}
_AGENT_PATH = re.compile(r"\A/v1/agents/(?P<agent>[^/]+)\Z")
_CONVERSATION_PATH = re.compile(r"\A/v0/agents/(?P<agent>[^/]+)/conversation\Z")
_RUN_PATH = re.compile(r"\A/v1/agents/(?P<agent>[^/]+)/runs/(?P<run>[^/]+)(?P<cancel>/cancel)?\Z")


@dataclass
class _FakeAgent:
    id: str
    repos: list[dict[str, str]]
    run_id: str | None
    run_status: str = "RUNNING"
    messages: list[Any] = field(default_factory=list)

    def url(self) -> str:
        return f"https://cursor.com/agents/{self.id}"

    def agent_body(self) -> dict[str, Any]:
        body: dict[str, Any] = {
            "id": self.id,
            "name": "QA lane",
            "status": "ACTIVE",
            "env": {"type": "cloud", "id": RECORDED_ENV_ID},
            "repos": [{"url": repo["url"]} for repo in self.repos],
            "workOnCurrentBranch": False,
            "autoCreatePR": False,
            "openAsCursorGithubApp": False,
            "skipReviewerRequest": False,
            "url": self.url(),
            "createdAt": RECORDED_TIMESTAMP,
            "updatedAt": RECORDED_TIMESTAMP,
        }
        if self.run_id is not None:
            body["latestRunId"] = self.run_id
        return body

    def run_body(self) -> dict[str, Any]:
        return {
            "id": self.run_id,
            "agentId": self.id,
            "status": self.run_status,
            "createdAt": RECORDED_TIMESTAMP,
            "updatedAt": RECORDED_TIMESTAMP,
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
        self._failures: dict[tuple[str, str], ScriptedResponse] = {}
        self._agents: dict[str, _FakeAgent] = {}
        self._minted = 0
        self.cancel_statuses: list[int] = []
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

    def create_agent(self, *, with_run: bool = True, repos: list[dict[str, str]] | None = None) -> str:
        with self._lock:
            return self._create_agent_locked(repos or [], with_run=with_run).id

    def latest_run_id(self, agent_id: str) -> str | None:
        with self._lock:
            return self._agents[agent_id].run_id

    def set_run_status(self, agent_id: str, status: str) -> None:
        with self._lock:
            self._agents[agent_id].run_status = status

    def set_conversation(self, agent_id: str, messages: list[Any]) -> None:
        with self._lock:
            self._agents[agent_id].messages = list(messages)

    def delete_agent(self, agent_id: str) -> None:
        with self._lock:
            del self._agents[agent_id]

    def fail_next(self, method: str, path: str, status: int, body: Mapping[str, Any] | str | None = None) -> None:
        with self._lock:
            self._failures[(method, path)] = ScriptedResponse(status=status, body=body)

    def _create_agent_locked(self, repos: list[dict[str, str]], *, with_run: bool) -> _FakeAgent:
        self._minted += 1
        suffix = f"00000000-0000-4000-8000-{self._minted:012d}"
        agent = _FakeAgent(id=f"bc-{suffix}", repos=repos, run_id=f"run-{suffix}" if with_run else None)
        self._agents[agent.id] = agent
        return agent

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
            failure = self._failures.pop((recorded.method, recorded.path), None)
            if failure is not None:
                return failure
        if not self._is_authorized(recorded.header("Authorization")):
            return ScriptedResponse(status=401, body=RECORDED_INVALID_API_KEY_RESPONSE)
        if recorded.method == "GET" and recorded.path == "/v1/environments":
            return ScriptedResponse(status=200, body=RECORDED_ENVIRONMENTS_RESPONSE)
        with self._lock:
            return self._agent_route(recorded)

    def _agent_route(self, recorded: RecordedRequest) -> ScriptedResponse:
        if recorded.method == "POST" and recorded.path == "/v1/agents":
            body = recorded.json_body if isinstance(recorded.json_body, dict) else {}
            repos = body.get("repos") if isinstance(body.get("repos"), list) else []
            agent = self._create_agent_locked(repos, with_run=True)
            launched = {**agent.agent_body(), "env": {"type": "cloud"}, "repos": repos}
            launched.pop("skipReviewerRequest")
            return ScriptedResponse(status=201, body={"agent": launched, "run": agent.run_body()})
        agent_match = _AGENT_PATH.match(recorded.path)
        if recorded.method == "GET" and agent_match:
            agent = self._agents.get(agent_match["agent"])
            if agent is not None:
                return ScriptedResponse(status=200, body=agent.agent_body())
        conversation_match = _CONVERSATION_PATH.match(recorded.path)
        if recorded.method == "GET" and conversation_match:
            agent = self._agents.get(conversation_match["agent"])
            if agent is not None:
                return ScriptedResponse(status=200, body={"id": agent.id, "messages": list(agent.messages)})
        run_match = _RUN_PATH.match(recorded.path)
        if run_match:
            agent = self._agents.get(run_match["agent"])
            if agent is not None and agent.run_id == run_match["run"]:
                if recorded.method == "GET" and not run_match["cancel"]:
                    return ScriptedResponse(status=200, body=agent.run_body())
                if recorded.method == "POST" and run_match["cancel"]:
                    return self._cancel_locked(agent)
        return ScriptedResponse(status=404, body=_NOT_FOUND)

    def _cancel_locked(self, agent: _FakeAgent) -> ScriptedResponse:
        if agent.run_status in ALIVE_RUN_STATUSES:
            agent.run_status = "CANCELLED"
            self.cancel_statuses.append(200)
            return ScriptedResponse(status=200, body={"id": agent.run_id})
        self.cancel_statuses.append(409)
        return ScriptedResponse(status=409, body=RECORDED_RUN_NOT_CANCELLABLE_RESPONSE)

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
