"""#784/#785: the QA worker and lane coordinator, driven tick by tick with fake, claude-cloud and cursor-cloud runners."""

from __future__ import annotations

import contextlib
import errno
import fcntl
import hashlib
import io
import json
import os
import re
import shlex
import shutil
import signal
import socket
import sqlite3
import stat
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import urllib.error
import urllib.request
from collections import Counter
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import closing
from dataclasses import asdict, replace
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import MappingProxyType
from typing import Any, NoReturn, get_args

import pytest

from lib import account_doctor
from lib import queue as queue_module
from lib import browser_stream
from lib.browser_stream import FRAME_CAP, FrameStore
from lib import cli
from lib import device_pool
from lib import lane_limit
from lib import qa_checkout_stall
from lib import qa_cloud
from lib import qa_lane_progress
from lib import qa_provider_eval
from lib import telemetry
from lib import usage_readings
from lib.commands import qa as qa_command
from lib.brief.qa import SCENARIO_MARKER_TEMP, WORKTREE
from lib.dispatch import qa as qa_dispatch
from lib.dispatch.schema import ensure_qa_lanes
from lib.factory_md import QA_RUNNERS, QaAllocation, QaMix, QaRunner
from lib.handoff import parse_comment
from lib.linear_upload import HttpLinear, LinearClient
from lib.machines_yml import DEFAULT_ORCH_HOST, Device, MachinesConfig
from lib.markdown_items import MARKDOWN
from lib.orch_yml import QaStorage, load_orch_yml
from lib.qa_audit import Gap, GapKind
from lib.qa_cloud import (
    BACKOFF_SECONDS, CIRCUIT_BACKOFF_SECONDS, CIRCUIT_THRESHOLD, MOVE_REASONS, STOP_RETRY_BUDGET, TELEMETRY_FINISH_TIMEOUT, TELEMETRY_POLL_TIMEOUT, UNSERVED_REASONS, Decision, Detail, LaneRow, QaWorker, SCENARIO_MARKER_CAP, Stale, _BrowserCapture, _LocalLaneTelemetry,
    Assignment, TrialApproval, _POST_BOOT_RUNNERS, audited, decide, newest, reconcile_assignments,
    plan_slices, qa_id, render_comment, s_id, save_name, _checkpoint_pairs, _deadline, _live_keys, _safe_log_detail,
    _startup_receipt,
)
from lib.qa_evidence import (
    MANIFEST_NAME, Arrival, collect, judge_arrivals, lane_dir, record_evidence_dir, run_dir, verdict_checkpoint,
)
from lib.qa_lane_diagnosis import build_diagnosis, load_observations_from_db, load_progress, render_text, report_to_dict
from lib.qa_lane_progress import Milestone, diagnose
from lib.qa_mixed_policy import resolve_activation
from lib.qa_runner_policy import decide_qa_runner
from lib.qa_runners import ActivityEntry, AgentInfo, AgentStatus, Lane, Launched, LaunchFailed, RunnerOutage, UsageLimit
from lib.qa_runners import claude_cloud, uncertain_submission
from lib.qa_runners.claude_cloud import ClaudeCloudConfig, ClaudeCloudRunner
from lib.qa_runners.cursor_cloud import DEFAULT_KEY_ENV, CursorCloudConfig, CursorCloudRunner
from lib.qa_runners import registered
from lib.qa_runners.gemini_trial import (
    NEON_LOW, PROVIDER as GEMINI_TRIAL, GeminiTrialRunner, Invocation, PollResult, TrialWorkspace, WorkerHandle,
    build_invocation, stop_profile, stop_runtime,
)
from lib.remote import Exchanged
from tests.qa_fakes import FakeRunner
from tests.test_qa_gemini_trial import FakeTransport, _stop_proof, trial_env  # noqa: F401
from tests.test_qa_mixed_policy import OPT_IN as MIXED_OPT_IN, QA as MIXED_QA, save_mix
from tests.test_qa_runner_policy import NOW as MIXED_NOW, QUALIFIED, READERS, WORKERS
from tests.test_qa_brief import _clone_without_remotes, _git, brief_block, free_port, recording_env, run_script
from tests.test_qa_storage import _storage as _s3_storage
from lib.poll_source import HTTPResult
from lib.qa_storage import (
    BUNDLE_NAME, HEARTBEAT_ENTRIES, LIVE_DIR, RESULT_NAME, STARTUP_DIR, STARTUP_PHASES, STARTUP_RECEIPT_CAP, UPLOAD_LAUNCH_ALLOWANCE,
    VERDICT_NAME, StorageError, StoredObject, UploadLink, lane_prefix, links_for_lane,
)
from lib.queue import QA_FALLBACK_TIMEOUT_SECONDS, JobRequest, SQLiteJobQueue, job_from_row
from lib.dispatcher import Comment
from tests.cursor_api_fake import RECORDED_ENV_ID, CursorApiFake
from tests.test_dispatcher import FakeSource
from tests.qa_support import (
    HEAD_A,
    HEAD_B,
    REPO,
    SIGNATURE,
    STORE,
    FakeStorage,
    bundle,
    Harness,
    Thread,
    qa_config,
    qa_report,
    ready,
    receipts_bundle,
    scenarios,
    verdict,
)

pytestmark = pytest.mark.usefixtures("every_wake_reaches_grok")

BASE = "d" * 40
NO_COMMENTS = HTTPResult(200, json.dumps(
    {"data": {"issue": {"comments": {"nodes": [], "pageInfo": {"hasNextPage": False, "endCursor": None}}}}}
))
GIB = 2**30
_BRIEF_IDS = re.compile(r'"id": "(s-[0-9]+)"')
_GIT_ENV = {
    **os.environ,
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_AUTHOR_NAME": "QA",
    "GIT_AUTHOR_EMAIL": "qa@example.invalid",
    "GIT_COMMITTER_NAME": "QA",
    "GIT_COMMITTER_EMAIL": "qa@example.invalid",
}
_ACTIVE_CLAUDE_BACKEND: Path | None = None
_CURSOR_APIS: list[CursorApiFake] | None = None

_FAKE_CLAUDE_SH_TEMPLATE = """#!/bin/sh
set -eu
state="{state}"
if [ "${{1:-}}" = "--version" ]; then
    echo "2.1.323 (Claude Code)"
    exit 0
fi
mode=""
for arg in "$@"; do
    if [ "$arg" = "-p" ]; then
        mode="stop"
        break
    fi
done
if [ "$mode" = "stop" ]; then
    sid=""
    prev=""
    for arg in "$@"; do
        if [ "$prev" = "--cloud" ]; then
            sid="$arg"
            break
        fi
        prev="$arg"
    done
    if [ -f "$state/next_stop_err" ]; then
        cat "$state/next_stop_err" >&2
        rm -f "$state/next_stop_err"
        exit 1
    fi
    if [ -f "$state/next_stop_stderr" ]; then
        cat "$state/next_stop_stderr" >&2
        rm -f "$state/next_stop_stderr"
    fi
    printf '%s\\n' "$sid" >> "$state/stopped.log"
    printf '{{"ok":true,"session_id":"%s","url":"https://claude.ai/code/%s?from=cli&m=0"}}\\n' "$sid" "$sid"
    exit 0
fi
printf 'launch\\n' >> "$state/launch_calls.log"
if [ ! -t 1 ]; then
    echo "Error: --cloud requires an interactive terminal." >&2
    exit 1
fi
prev=""
for arg in "$@"; do
    if [ "$prev" = "--environment" ]; then
        case "$arg" in
            ccpool_*) ;;
            *)
                printf '%s\\n' "--environment expects a self-hosted environment id (ccpool_...), got \\"$arg\\"" >&2
                exit 1
                ;;
        esac
    fi
    prev="$arg"
done
if [ -f "$state/next_launch_out" ]; then
    cat "$state/next_launch_out"
    rm -f "$state/next_launch_out"
    exit 1
fi
if [ -f "$state/next_launch_err" ]; then
    cat "$state/next_launch_err" >&2
    rm -f "$state/next_launch_err"
    exit 1
fi
n=0
if [ -f "$state/counter" ]; then
    n="$(cat "$state/counter")"
fi
n=$((n + 1))
printf '%s\\n' "$n" > "$state/counter"
sid="session_qa_${{n}}"
printf 'Created cloud session: QA lane %s\\n' "$n"
printf 'View: https://claude.ai/code/%s?from=cli&m=0\\n' "$sid"
printf 'Resume with: claude --teleport %s\\n' "$sid"
"""


@pytest.fixture(scope="module")
def _claude_cli_assets(tmp_path_factory: pytest.TempPathFactory) -> Path:
    base = tmp_path_factory.mktemp("qa-claude-cli")
    source = base / "source"
    subprocess.run(["git", "init", "-b", "main", str(source)], env=_GIT_ENV, check=True, capture_output=True, text=True)
    (source / "README.md").write_text("base\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=source, env=_GIT_ENV, check=True, capture_output=True, text=True)
    subprocess.run(["git", "commit", "-m", "base"], cwd=source, env=_GIT_ENV, check=True, capture_output=True, text=True)
    return source


@pytest.fixture(params=["fake", "claude-cloud", "cursor-cloud"], autouse=True)
def _qa_runner_backend(
    request: pytest.FixtureRequest,
    monkeypatch: pytest.MonkeyPatch,
    _claude_cli_assets: Path,
) -> Iterator[str]:
    yield from _use_runner_backend(request.param, monkeypatch, _claude_cli_assets)


def _use_runner_backend(runner: str, monkeypatch: pytest.MonkeyPatch, assets: Path) -> Iterator[str]:
    module = __import__(__name__, fromlist=["_ACTIVE_CLAUDE_BACKEND"])
    monkeypatch.setattr(module, "_ACTIVE_CLAUDE_BACKEND", assets if runner == "claude-cloud" else None)
    apis: list[CursorApiFake] | None = [] if runner == "cursor-cloud" else None
    monkeypatch.setattr(module, "_CURSOR_APIS", apis)
    yield runner
    for api in apis or ():
        api.close()


def _backend() -> str:
    if _CURSOR_APIS is not None:
        return "cursor-cloud"
    return "claude-cloud" if _ACTIVE_CLAUDE_BACKEND is not None else "fake"


class ClaudeCloudCliAdapter:
    """Drives the real ClaudeCloudRunner against a fake `claude` CLI executable on PATH."""

    def __init__(
        self,
        tmp_path: Path,
        source: Path,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self.name = "claude-cloud"
        self.launched: list[Lane] = []
        self.launch_errors: list[BaseException] = []
        self.stop_errors: list[Exception] = []
        self.stop_calls: list[str] = []
        self._state = tmp_path / "claude-cli-state"
        self._state.mkdir(parents=True, exist_ok=True)
        bin_dir = tmp_path / "claude-bin"
        bin_dir.mkdir(parents=True, exist_ok=True)
        exe = bin_dir / "claude"
        exe.write_text(_FAKE_CLAUDE_SH_TEMPLATE.format(state=str(self._state)), encoding="utf-8")
        exe.chmod(0o755)
        self._config_dir = tmp_path / "claude-qa-config"
        self._config_dir.mkdir(parents=True, exist_ok=True)
        self._work_root = tmp_path / "claude-work"
        env = {
            **_GIT_ENV,
            "PATH": f"{bin_dir}:{os.environ.get('PATH', '/usr/bin:/bin')}",
        }
        runner_kwargs: dict[str, Any] = {
            "home": tmp_path / "claude-home",
            "environ": env,
        }
        if clock is not None:
            runner_kwargs["clock"] = clock
        self._runner = ClaudeCloudRunner(
            ClaudeCloudConfig(
                config_dir=self._config_dir,
                work_root=self._work_root,
                repo_cache_root=tmp_path / "claude-repos",
                claude_binary="claude",
                repo_url_template=str(source),
                environments={"full-stack": "ccpool_full_stack"},
            ),
            **runner_kwargs,
        )

    @property
    def stopped(self) -> list[str]:
        log = self._state / "stopped.log"
        if not log.exists():
            return []
        return [line.strip() for line in log.read_text(encoding="utf-8").splitlines() if line.strip()]

    @property
    def agents(self) -> dict[str, AgentStatus]:
        sessions_dir = self._work_root / "sessions"
        if not sessions_dir.exists():
            return {}
        result: dict[str, AgentStatus] = {}
        for marker in sorted(sessions_dir.glob("*.json")):
            data = json.loads(marker.read_text(encoding="utf-8"))
            result[str(data["agent_id"])] = "ended" if data.get("state") == "ended" else "running"
        return result

    def launch(self, lane: Lane) -> Launched:
        already_launched = self._runner._saved_lane(lane.lane_id) is not None
        if not already_launched and self.launch_errors:
            err = self.launch_errors.pop(0)
            if isinstance(err, UsageLimit):
                (self._state / "next_launch_err").write_text(
                    "Error: You've hit your usage limit. Try again later.\n", encoding="utf-8"
                )
            elif isinstance(err, RunnerOutage):
                (self._state / "next_launch_err").write_text(
                    f"Error: 503 Service Unavailable - connection reset by peer: {err}\n", encoding="utf-8"
                )
            elif isinstance(err, LaunchFailed):
                (self._state / "next_launch_err").write_text(
                    f"Error: launch refused: {err}\n", encoding="utf-8"
                )
            else:
                raise err
        launched = self._runner.launch(replace(lane, commits=()))
        if not already_launched:
            self.launched.append(lane)
        return launched

    def status(self, agent_id: str) -> AgentStatus:
        return self._runner.status(agent_id)

    def stop(self, agent_id: str) -> None:
        self.stop_calls.append(agent_id)
        if self.stop_errors:
            self.stop_errors.pop(0)
            (self._state / "next_stop_err").write_text(
                "Error: ECONNRESET connection reset by peer\n", encoding="utf-8"
            )
        self._runner.stop(agent_id)

    def set_stop_reply(
        self,
        agent_id: str,
        reply_class: qa_lane_progress.StopReplyClass,
        *,
        extra: str = "",
    ) -> None:
        err_path = self._state / "next_stop_err"
        stderr_path = self._state / "next_stop_stderr"
        if reply_class == "acknowledged":
            err_path.unlink(missing_ok=True)
            if extra:
                stderr_path.write_text(f"{extra}\n", encoding="utf-8")
            else:
                stderr_path.unlink(missing_ok=True)
            return
        templates = {
            "already-ended": f"Error: session {agent_id} has already ended",
            "missing-session": f"Error: session {agent_id} not found",
            "refused": "Error: stop refused: permission denied",
            "unknown": "Error: ECONNRESET connection reset by peer",
        }
        if reply_class not in templates:
            raise AssertionError(f"unexpected reply_class: {reply_class}")
        stderr_path.unlink(missing_ok=True)
        suffix = f" {extra}" if extra else ""
        err_path.write_text(f"{templates[reply_class]}{suffix}\n", encoding="utf-8")

    def stop_reply(self, agent_id: str) -> qa_lane_progress.StopReply | None:
        return self._runner.stop_reply(agent_id)

    def end(self, agent_id: str) -> None:
        # Claude Code 2.1.322 has no non-interactive cloud status CLI command (#780),
        # so the runner's status() reads the persisted session marker (and real
        # silent remote exits rely on qa.timeout_minutes). The coordinator's
        # ended-without-result tests simulate an ended state via the marker.
        marker = self._runner._session_marker(agent_id)
        data = json.loads(marker.read_text(encoding="utf-8")) if marker.exists() else {"agent_id": agent_id}
        data["state"] = "ended"
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")

    def describe(self, agent_id: str) -> AgentInfo:
        return self._runner.describe(agent_id)

    def ping(self) -> str:
        return self._runner.ping()


class CursorCloudApiAdapter:
    def __init__(self, name: str, work_root: Path, api: CursorApiFake) -> None:
        self.name = name
        self.launched: list[Lane] = []
        self.launch_errors: list[BaseException] = []
        self.stop_errors: list[Exception] = []
        self.stop_calls: list[str] = []
        self.stopped: list[str] = []
        self._api = api
        self._by_lane: dict[str, Launched] = {}
        self._runner = CursorCloudRunner(
            CursorCloudConfig(api_base=api.base_url, work_root=work_root),
            environ={DEFAULT_KEY_ENV: "test-cursor-key"},
        )

    @property
    def agents(self) -> dict[str, AgentStatus]:
        return {launched.agent_id: self._runner.status(launched.agent_id) for launched in self._by_lane.values()}

    def launch(self, lane: Lane) -> Launched:
        already_launched = lane.lane_id in self._by_lane
        if not already_launched and self.name == "claude-cloud":
            claude_cloud.check_brief(lane.brief)
        if not already_launched and self.launch_errors:
            err = self.launch_errors.pop(0)
            if isinstance(err, UsageLimit):
                self._api.queue_response(429, {"error": {"code": "rate_limited", "message": str(err)}})
            elif isinstance(err, RunnerOutage):
                self._api.queue_response(503, {"error": {"code": "unavailable", "message": str(err)}})
            elif isinstance(err, LaunchFailed):
                self._api.queue_response(400, {"error": {"code": "validation_error", "message": str(err)}})
            else:
                raise err
        launched = self._runner.launch(lane)
        if not already_launched:
            self._by_lane[lane.lane_id] = launched
            self.launched.append(lane)
        return launched

    def status(self, agent_id: str) -> AgentStatus:
        return self._runner.status(agent_id)

    def stop(self, agent_id: str) -> None:
        if self.stop_errors:
            self.stop_errors.pop(0)
            self._api.queue_response(503, {"error": {"code": "unavailable", "message": "connection reset"}})
        cancelled = self._api.cancel_statuses.count(200)
        self._runner.stop(agent_id)
        if self._api.cancel_statuses.count(200) > cancelled:
            self.stopped.append(agent_id)

    def end(self, agent_id: str) -> None:
        self._api.set_run_status(agent_id, "FINISHED")

    def describe(self, agent_id: str) -> AgentInfo:
        return self._runner.describe(agent_id)

    def ping(self) -> str:
        return self._runner.ping()


RunnerDouble = FakeRunner | ClaudeCloudCliAdapter | CursorCloudApiAdapter


class ClaudeCapFake(FakeRunner):
    """Refuses an oversized fresh brief after adopting, as ClaudeCloudRunner.launch does."""

    def launch(self, lane: Lane) -> Launched:
        if lane.lane_id not in self._by_lane:
            claude_cloud.check_brief(lane.brief)
        return super().launch(lane)


def _runner_double(name: str, tmp_path: Path) -> RunnerDouble:
    if _CURSOR_APIS is not None:
        api = CursorApiFake()
        _CURSOR_APIS.append(api)
        return CursorCloudApiAdapter(name, tmp_path / f"{name}-work", api)
    if name == "claude-cloud" and _ACTIVE_CLAUDE_BACKEND is not None:
        return ClaudeCloudCliAdapter(tmp_path, _ACTIVE_CLAUDE_BACKEND)
    return ClaudeCapFake(name) if name == "claude-cloud" else FakeRunner(name)


def live(count: int, packs: dict[str, str | None] | None = None) -> list[dict]:
    packs = packs or {}
    return [
        {
            "id": f"qa-{n}",
            "criterion": f"ac-{n}",
            "steps": f"Open page {n} with pack demo.",
            "passes": "the page shows its title",
            "pack": packs.get(f"qa-{n}", "demo"),
            "saves": ["after screenshot"],
        }
        for n in range(1, count + 1)
    ]


class LabObjects(dict[str, bytes]):
    def __init__(self, lab: Lab) -> None:
        super().__init__()
        self.lab = lab
        self.versions: dict[str, StoredObject] = {}

    def __setitem__(self, key: str, data: bytes) -> None:
        super().__setitem__(key, data)
        self.versions[key] = StoredObject(
            key, datetime.fromtimestamp(self.lab.run.now[0], timezone.utc), hashlib.sha256(data).hexdigest()[:16]
        )


class LabStorage(FakeStorage):
    def __init__(self, lab: Lab) -> None:
        super().__init__()
        self.lab = lab
        self.objects = LabObjects(lab)

    def stamp(self, key: str, at: float) -> None:
        versions = self.objects.versions
        versions[key] = replace(versions[key], modified=datetime.fromtimestamp(at, timezone.utc))

    def list_objects(self, prefix: str) -> list[StoredObject]:
        if self.fail:
            raise self.fail.pop(0)
        if prefix + RESULT_NAME not in self.objects:
            self._upload(prefix.rstrip("/"))
        return [self.objects.versions[key] for key in self.objects if key.startswith(prefix)]

    def fetch(self, key: str, dest: Path, max_bytes: int) -> bool:
        folder = key.rsplit("/", 1)[0]
        if f"/{LIVE_DIR}" not in key and f"{folder}/{RESULT_NAME}" not in self.objects:
            self._upload(folder)
        return super().fetch(key, dest, max_bytes)

    def _upload(self, folder: str) -> None:
        _, _, run_id, lane = folder.split("/")
        with self.lab.run.queue.connect() as connection:
            found = connection.execute(
                "SELECT * FROM qa_lanes WHERE run_id = ? AND lane_no = ?", (run_id, int(lane.removeprefix("lane-")))
            ).fetchone()
        if found is None or found["agent_id"] is None:
            return
        row = LaneRow.of(found)
        result = self.lab.report(row)
        if result is None:
            return
        key = (row.slice, row.attempt)
        data, artifacts = receipts_bundle(
            [s_id(item) for item in row.scenarios],
            omit=self.lab.omitted.get(key, ()),
            corrupt=self.lab.corrupt.get(key, ()),
            empty=self.lab.empty.get(key, ()),
        )
        result["artifacts"] = artifacts
        for item in result["scenarios"]:
            item["artifacts"] = [entry for entry in artifacts if entry["path"].startswith(f"{item['id']}/")]
        if key in self.lab.receipted:
            self.lab.receipted[key](result)
        self.objects[f"{folder}/{RESULT_NAME}"] = json.dumps(result).encode()
        if key not in self.lab.unbundled:
            self.objects[f"{folder}/{BUNDLE_NAME}"] = b"not a tar.gz" if key in self.lab.malformed_bundle else data


class Lab:
    def __init__(
        self,
        tmp_path: Path,
        *,
        lanes: int = 3,
        runners: tuple[str, ...] = ("claude-cloud",),
        allocation: QaAllocation | None = None,
        cap: int = 10,
        shootout: bool = False,
        shares_usage_with: dict[str, str] | None = None,
        linear: LinearClient | None = None,
        gate: str = "report",
        timeout_minutes: int = 5,
    ):
        qa = replace(qa_config(gate=gate, shootout=shootout), lanes=lanes, timeout_minutes=timeout_minutes)
        qa = replace(
            qa, runners=tuple(item for name in runners for item in qa.runners if item.name == name),
            allocation=allocation,
        )
        self.run = Harness(tmp_path, qa)
        self.backend = _backend()
        self.fakes: dict[str, RunnerDouble] = {
            name: _runner_double(name, tmp_path) for name in ("claude-cloud", "cursor-cloud")
        }
        self.head_outcome: dict[str, str] = {}
        self.base_outcome: dict[str, str] = {}
        self.head_observed: dict[str, str] = {}
        self.base_observed: dict[str, str] = {}
        self.broken: dict[tuple[int, int], Callable[[dict], None]] = {}
        self.silent: set[tuple[int, int]] = set()
        self.unbundled: set[tuple[int, int]] = set()
        self.malformed_bundle: set[tuple[int, int]] = set()
        self.omitted: dict[tuple[int, int], set[str]] = {}
        self.receipted: dict[tuple[int, int], Callable[[dict], None]] = {}
        self.corrupt: dict[tuple[int, int], set[str]] = {}
        self.empty: dict[tuple[int, int], set[str]] = {}
        self.current_head = HEAD_A
        self.posted: dict[str, tuple[int, str]] = {}
        self.storage = LabStorage(self)
        self.root = (tmp_path / "evidence").resolve()
        self.evidence = evidence(self.root)
        self.logs: list[str] = []
        self.cap = cap
        self.shares_usage_with = shares_usage_with or {}
        self.linear = linear or HttpLinear("lab-linear-key", post=lambda *_: NO_COMMENTS)
        self.worker = self.new_worker()

    def new_worker(self) -> QaWorker:
        return QaWorker(
            self.run.queue,
            runners=self.fakes,
            factory=lambda repo: self.run.thread.base.factory,
            base_commit=lambda repo, branch, head: BASE,
            post=self.post,
            storage=lambda repo: self.storage,
            max_cloud_lanes=self.cap,
            shares_usage_with=self.shares_usage_with,
            log=self.logs.append,
            evidence=self.evidence,
            head=lambda repo, pr: self.current_head,
            linear=self.linear,
        )

    def post(self, repo: str, pr: int, body: str, marker: str) -> str:
        for comment_id, (_, posted) in self.posted.items():
            if marker in posted:
                return comment_id
        comment_id = f"qa-comment-{len(self.posted) + 1}"
        self.posted[comment_id] = (pr, body)
        return comment_id

    def report(self, row: LaneRow) -> dict | None:
        if (row.slice, row.attempt) in self.silent:
            return None
        outcomes = self.base_outcome if row.kind != "head" else self.head_outcome
        observations = self.base_observed if row.kind != "head" else self.head_observed
        result = {
            "run_id": row.run_id,
            "lane": row.lane_no,
            "kind": row.kind,
            "commit": row.commit,
            "base_commit": row.base_commit,
            "method": "fallback-playwright",
            "status": "ISSUES" if any(outcomes.get(item) == "failed" for item in row.scenarios) else "PASS",
            "scenarios": [
                scenario(s_id(item), outcomes.get(item, "verified"), observations.get(item)) for item in row.scenarios
            ],
        }
        if (row.slice, row.attempt) in self.broken:
            self.broken[(row.slice, row.attempt)](result)
        return result

    def enqueue(self, *, ids: int = 5, regression: tuple[str, ...] = (), new: tuple[str, ...] = (), ticket: str = "784",
                runner: str = "claude-cloud", arm: str = "primary",
                packs: dict[str, str | None] | None = None, repo: str = REPO,
                targets: dict[str, dict] | None = None, timeout_seconds: int = 300, pad: str = "",
                head: str = HEAD_A, assignment: dict | None = None, run_id: str | None = None) -> str:
        run_id = run_id or f"run-{ticket}-{runner}"
        items = [{**item, "target": (targets or {}).get(item["id"])} for item in live(ids, packs)]
        if pad:
            items[0]["passes"] += pad
        detail = {
            "action": "qa", "head": head, "scope": "full", "runner": runner, "arm": arm,
            "scenarios": [f"qa-{n}" for n in range(1, ids + 1)], "live": items,
            "regression": list(regression), "new": list(new), "run_id": run_id, "pr_number": "833",
        }
        if assignment is not None:
            detail["assignment"] = assignment
        job = self.run.queue.enqueue(
            JobRequest(
                repo=repo, ticket_id=ticket, action="qa", recipient="qa", source_comment_id=f"c-{ticket}",
                timeout_seconds=timeout_seconds, head=head, detail=json.dumps(detail),
            ),
            dedupe_key=f"qa:{ticket}:{runner}:{arm}:{run_id}",
        )
        return job.id

    def tick(self, count: int = 1) -> None:
        for _ in range(count):
            self.worker.tick()
            self.run.now[0] += 30

    def lanes(self) -> list[tuple]:
        return self.run.rows("SELECT slice, kind, attempt, state, reason, runner FROM qa_lanes ORDER BY slice, attempt")

    def launched(self) -> list:
        return [lane for fake in self.fakes.values() for lane in fake.launched]

    def agent_id(self, n: int) -> str:
        return {
            "fake": f"claude-cloud-{n}",
            "claude-cloud": f"session_qa_{n}",
            "cursor-cloud": f"bc-00000000-0000-4000-8000-{n:012d}",
        }[self.backend]

    def expected_describe(self) -> str:
        return {
            "fake": "(machine fake-4cpu-16gb, agent fake-1.0)",
            "claude-cloud": "(machine unknown, agent claude-2.1.323)",
            "cursor-cloud": f"(machine {RECORDED_ENV_ID}, agent cursor-api-v1)",
        }[self.backend]

    def only_comment(self) -> str:
        assert len(self.posted) == 1, self.posted
        return next(iter(self.posted.values()))[1]

    def header(self) -> dict[str, str]:
        return parse_comment(self.only_comment()).as_dict()


def scenario(sid: str, outcome: str, observed: str | None = None) -> dict:
    entry = {"id": sid, "criterion": "ac-1", "result": outcome}
    if outcome == "failed":
        entry["cause"] = "product"
    if observed is not None:
        entry["observed"] = observed
    return entry


def assert_no_signed_link(lab: Lab) -> None:
    texts = [*lab.logs, *(body for _, body in lab.posted.values())]
    texts += [str(value) for row in lab.run.rows("SELECT reason, result FROM qa_lanes") for value in row]
    assert [text for text in texts if SIGNATURE in text] == []


def _lifetimes(signed: Sequence[tuple[str, str, int]]) -> set[tuple[str, int]]:
    return {(kind, expires) for kind, _, expires in signed}


def _signed_for(timeout: int, *, downloads: bool = True) -> set[tuple[str, int]]:
    return {("upload", timeout + UPLOAD_LAUNCH_ALLOWANCE), *((("download", timeout),) if downloads else ())}


def brief_ids(brief: str) -> set[str]:
    return set(_BRIEF_IDS.findall(brief.split("## Scenarios are fixed", 1)[1].split("## One repeat", 1)[0]))


@pytest.mark.parametrize("lanes", [1, 2, 3])
def test_five_scenarios_open_at_most_qa_lanes(tmp_path: Path, lanes: int) -> None:
    lab = Lab(tmp_path, lanes=lanes)
    lab.enqueue(ids=5)
    lab.tick(4)

    assert len(lab.launched()) == lanes
    assert {row[0] for row in lab.lanes()} == set(range(lanes))
    assert lab.header()["result"] == "PASS"
    assert lab.header()["lanes"] == str(lanes)



def test_has_active_work_while_a_run_is_claimed_until_it_finishes(tmp_path: Path) -> None:
    lab = Lab(tmp_path, lanes=2)
    lab.enqueue(ids=3)
    assert lab.worker.has_active_work() is False

    lab.tick()
    assert lab.worker.has_active_work() is True

    lab.tick(4)
    assert lab.header()["result"] == "PASS"
    assert lab.worker.has_active_work() is False


def test_each_brief_names_only_its_own_slice(tmp_path: Path) -> None:
    lab = Lab(tmp_path, lanes=3)
    lab.enqueue(ids=5)
    lab.tick(4)

    slices = [brief_ids(lane.brief) for lane in lab.launched()]
    assert sorted(len(item) for item in slices) == [1, 2, 2]
    assert set().union(*slices) == {f"s-{n}" for n in range(1, 6)}
    assert sum(len(item) for item in slices) == 5
    for lane in lab.launched():
        assert f"Test commit `{HEAD_A}`" in lane.brief


def test_regression_lane_brief_names_the_base_commit(tmp_path: Path) -> None:
    lab = Lab(tmp_path, lanes=3)
    lab.enqueue(ids=5, regression=("qa-2",))
    lab.tick(4)

    briefs = {frozenset(brief_ids(lane.brief)): lane.brief for lane in lab.launched()}
    regression = briefs[frozenset({"s-2"})]
    assert f"Test commit `{BASE}`" in regression
    assert "the base commit of pull request #833, not its head" in regression
    heads = [brief for ids, brief in briefs.items() if ids != {"s-2"}]
    assert len(heads) == 2 and all(f"Test commit `{HEAD_A}`" in brief for brief in heads)
    assert [row[1] for row in lab.lanes()] == ["head", "head", "regression"]


def _brief_section(brief: str, heading: str) -> str:
    return brief.split(f"\n## {heading}\n", 1)[1].split("\n## ", 1)[0]


@pytest.mark.parametrize("runner", ["claude-cloud", "cursor-cloud"])
def test_lane_brief_carries_scenario_markers_and_keeps_the_result_shape(tmp_path: Path, runner: str) -> None:
    lab = Lab(tmp_path, lanes=1, runners=(runner,))
    lab.enqueue(ids=2, runner=runner)
    lab.tick(4)

    [lane] = lab.launched()
    evidence = _brief_section(lane.brief, "Evidence")
    for phrase in (
        "When `QA_BROWSER_CAPTURE_DIR` is set", "`$QA_BROWSER_CAPTURE_DIR/<n>.scenario.json`",
        '`{"id": "<scenario id>", "phase": "start"}`', '`"end"`',
        f"under {SCENARIO_MARKER_CAP} bytes", f"to `{SCENARIO_MARKER_TEMP}` in that folder",
        "close it, then rename it to `<n>.scenario.json`", "When the variable is unset, write no marker",
    ):
        assert phrase in evidence
    assert all(telemetry.SCENARIO_ID.fullmatch(scenario_id) for scenario_id in brief_ids(lane.brief))

    result = _brief_section(lane.brief, "Result file")
    assert "scenario.json" not in result and "QA_BROWSER_CAPTURE_DIR" not in result
    skeleton = json.loads(result.split("```\n", 1)[1].split("\n```", 1)[0])
    assert list(skeleton) == [
        "run_id", "lane", "kind", "commit", "base_commit", "method", "status", "boot_seconds", "doctor",
        "cpus", "memory", "scenarios",
    ]
    assert [list(scenario) for scenario in skeleton["scenarios"]] == [
        ["id", "criterion", "result", "cause", "repeats", "artifacts", "observed", "findings"],
    ] * 2
    assert {artifact["path"].split("/", 1)[1] for scenario in skeleton["scenarios"]
            for artifact in scenario["artifacts"]} == {"after-screenshot.png", "pass-test-output.txt"}
    assert lab.header()["result"] == "PASS"


def test_qa_and_s_ids_round_trip() -> None:
    assert s_id("qa-12") == "s-12"
    assert qa_id(s_id("qa-12")) == "qa-12"
    assert save_name("after screenshot") == "after-screenshot.png"
    assert save_name("trace.zip") == "trace.zip"
    assert plan_slices([], (), 3) == ()
    assert [item.ids for item in plan_slices(["qa-1", "qa-2"], ("qa-1",), 1)] == [("qa-1", "qa-2")]


def test_result_without_commit_is_dropped_and_relaunched_once(tmp_path: Path) -> None:
    lab = Lab(tmp_path, lanes=1)
    lab.enqueue(ids=2)
    lab.broken[(0, 1)] = lambda result: result.pop("commit")
    lab.tick(4)

    assert lab.lanes() == [
        (0, "head", 1, "dropped", "wrong-commit", "claude-cloud"),
        (0, "head", 2, "reported", None, "claude-cloud"),
    ]
    assert len(lab.launched()) == 2
    assert lab.header()["result"] == "PASS"
    prefix = "qa/factory/run-784-claude-cloud/"
    assert sorted(set(lab.storage.fetched)) == [
        f"{prefix}lane-{n}/{name}" for n in (1, 2) for name in (BUNDLE_NAME, RESULT_NAME)
    ]
    folder = run_dir(lab.root, REPO, "784", "run-784-claude-cloud")
    assert sorted(item.name for item in folder.iterdir()) == ["lane-1", "lane-2"]
    assert [line for line in lab.logs if "already stored" in line] == []


def test_every_lane_row_has_its_own_lane_number(tmp_path: Path) -> None:
    lab = Lab(tmp_path, lanes=2)
    lab.enqueue(ids=3)
    lab.broken[(0, 1)] = lambda result: result.pop("commit")
    lab.head_outcome["qa-3"] = "failed"
    lab.tick(10)

    assert lab.run.rows("SELECT slice, attempt, kind, lane_no, state FROM qa_lanes ORDER BY lane_no") == [
        (0, 1, "head", 1, "dropped"),
        (1, 1, "head", 2, "reported"),
        (0, 2, "head", 3, "reported"),
        (2, 1, "base-check", 4, "reported"),
    ]
    assert [lane.brief.split("\n", 1)[0] for lane in lab.launched()] == [
        f"# QA lane {n} brief" for n in (1, 2, 3, 4)
    ]
    assert lab.header()["result"] == "FAIL"
    assert "lane 4 (base-check)" in lab.only_comment()


def test_lane_brief_carries_signed_links(tmp_path: Path) -> None:
    lab = Lab(tmp_path, lanes=2)
    lab.enqueue(ids=4, packs={"qa-1": "demo", "qa-2": "demo", "qa-3": "other", "qa-4": None})
    lab.tick(4)

    lane_nos = dict(lab.run.rows("SELECT lane_id, lane_no FROM qa_lanes"))
    packs = {1: {"demo"}, 2: {"other"}}
    assert len(lab.launched()) == 2
    for lane in lab.launched():
        n = lane_nos[lane.lane_id]
        prefix = f"{STORE}/qa/factory/run-784-claude-cloud/lane-{n}/"
        assert f"{prefix}result.json?up={SIGNATURE}" in lane.brief
        assert f"{prefix}bundle.tar.gz?up={SIGNATURE}" in lane.brief
        assert f"{prefix}{VERDICT_NAME}?up={SIGNATURE}" in lane.brief
        uploads = set(re.findall(rf"{re.escape(STORE)}/qa/[^?]+\?up=", lane.brief))
        checkpoints = {f"{LIVE_DIR}{sid}{ext}" for sid in brief_ids(lane.brief) for ext in (".png", ".json")}
        startup = {f"{STARTUP_DIR}{phase}.json" for phase in STARTUP_PHASES}
        heartbeat = f"{LIVE_DIR}heartbeat/attempt-1.txt"
        assert uploads == {
            f"{prefix}{name}?up="
            for name in (RESULT_NAME, BUNDLE_NAME, VERDICT_NAME, heartbeat, *checkpoints, *startup)
        }
        downloads = re.findall(rf"{re.escape(STORE)}/packs/([^?]+)\?down={SIGNATURE}", lane.brief)
        assert sorted(downloads) == sorted(packs[n])
        assert SIGNATURE not in repr(lane)
    assert _lifetimes(lab.storage.signed) == _signed_for(5 * 60)
    assert lab.header()["result"] == "PASS"
    assert all(SIGNATURE not in line for line in lab.logs)
    assert all(SIGNATURE not in body for _, body in lab.posted.values())


def test_links_for_lane_signs_startup_receipts_only_on_request() -> None:
    storage = FakeStorage()
    plain = links_for_lane("run-1", 2, ["demo"], 600, storage=storage, repo=REPO, scenario_ids=["s-1"])
    assert plain.startup == ()
    assert not any(STARTUP_DIR in key for _, key, _ in storage.signed)

    storage = FakeStorage()
    links = links_for_lane("run-1", 2, ["demo"], 600, storage=storage, repo=REPO, include_startup=True)
    prefix = "qa/factory/run-1/lane-2/"
    assert [s.phase for s in links.startup] == list(STARTUP_PHASES)
    assert [s.link.key for s in links.startup] == [f"{prefix}live/startup/{phase}.json" for phase in STARTUP_PHASES]
    assert {(s.link.max_bytes, s.link.expires_s) for s in links.startup} == {(STARTUP_RECEIPT_CAP, 600 + UPLOAD_LAUNCH_ALLOWANCE)}
    assert SIGNATURE not in repr(links)

    for bad in ({"run_id": "../x"}, {"lane": 0}):
        storage = FakeStorage()
        with pytest.raises(ValueError):
            links_for_lane(**{"run_id": "run-1", "lane": 2, **bad}, pack_ids=[], timeout=600, storage=storage,
                           repo=REPO, include_startup=True)
        assert storage.signed == []


_RECEIPT = re.compile(
    r"printf (?:'%s\\n' '(\{[^']*\})'|'(\{[^']*\})\\n' \"\$1\") > /tmp/swarm-833/startup-[0-9]+/([a-z-]+)\.json"
)


def _receipts(brief: str) -> dict[str, dict]:
    return {
        phase: json.loads(fixed or fmt.replace('"%s"', '"ok"'))
        for fixed, fmt, phase in _RECEIPT.findall(brief)
    }


@pytest.mark.parametrize("runner", ["claude-cloud", "cursor-cloud"])
def test_cloud_lanes_get_startup_receipts_naming_their_attempt(tmp_path: Path, runner: str) -> None:
    lab = Lab(tmp_path, lanes=1, runners=(runner,))
    lab.enqueue(ids=2, runner=runner)
    lab.broken[(0, 1)] = lambda result: result.pop("commit")
    lab.tick(6)

    first, retry = lab.launched()
    for lane, attempt in ((first, 1), (retry, 2)):
        receipts = _receipts(lane.brief)
        assert sorted(receipts) == sorted(STARTUP_PHASES)
        assert {(r["run_id"], r["lane"], r["attempt"], r["commit"]) for r in receipts.values()} == {
            (f"run-784-{runner}", 1 if attempt == 1 else 2, attempt, HEAD_A)
        }
        assert lane.brief.count("--max-time 10") == len(STARTUP_PHASES)
    assert [row[2] for row in lab.lanes()] == [1, 2]


_STARTUP_STAGES = {
    "checkout-start": Milestone.CHECKOUT_STARTED, "checkout": Milestone.CHECKOUT_DONE,
    "boot": Milestone.BOOT_STARTED, "ready": Milestone.APP_READY,
    "doctor-failed": Milestone.DOCTOR_FAILED, "doctor-passed": Milestone.DOCTOR_PASSED,
}


_REFUSED = {"phase": "boot", "outcome": "refused"}


@pytest.mark.parametrize("_qa_runner_backend", ["fake"], indirect=True)
@pytest.mark.parametrize("phase,base,change", [
    *(("doctor-passed", {"phase": "doctor", "outcome": "passed"}, change) for change in (
        {"schema": 2}, {"schema": "1"}, {"schema": True}, {"run_id": "other"}, {"lane": True},
        {"attempt": True}, {"attempt": 0}, {"commit": HEAD_A}, {"phase": "ready"}, {"outcome": "failed"},
        {"private": "receipt-canary"},
    )),
    *(("boot", _REFUSED, change) for change in (
        {"run_id": "other"}, {"lane": 2}, {"attempt": 2}, {"commit": HEAD_A}, {"outcome": "stopped"},
        {"outcome": ["refused"]}, {"outcome": None}, {"private": "receipt-canary"}, {"attempt": True}, {"attempt": "1"},
    )),
    *((phase, {"phase": step, "outcome": "refused"}, {}) for phase, step in (
        ("checkout-start", "checkout-start"), ("checkout", "checkout"), ("ready", "ready"),
        ("doctor-failed", "doctor"), ("doctor-passed", "doctor"),
    )),
])
def test_startup_receipt_validator(phase: str, base: dict, change: dict) -> None:
    row = _lane_row(slice_no=0, kind="base-check", lane_no=1, scenarios=("qa-1",))
    valid = dict(schema=1, run_id=row.run_id, lane=1, attempt=1, commit=BASE)
    refused = json.dumps(valid | _REFUSED).encode()
    assert _startup_receipt(refused, row, "boot") == Milestone.BOOT_REFUSED
    assert _startup_receipt(refused.ljust(STARTUP_RECEIPT_CAP), row, "boot") == Milestone.BOOT_REFUSED
    assert _startup_receipt(refused.ljust(STARTUP_RECEIPT_CAP + 1), row, "boot") is None
    assert _startup_receipt(refused[:-1] + b', "outcome": "refused"}', row, "boot") is None
    assert _startup_receipt(json.dumps(valid | _REFUSED | {"outcome": "ok"}).encode(), row, "boot") == (
        Milestone.BOOT_STARTED
    )
    assert _startup_receipt(json.dumps(valid | base | change).encode(), row, phase) is None


@pytest.mark.parametrize("_qa_runner_backend", ["fake"], indirect=True)
def test_startup_receipt_validator_bad_data(tmp_path: Path, replay_root: Path) -> None:
    lab, row, receipts = _startup_lab(tmp_path, replay_root, "claude-cloud", False)
    raw = receipts["ready"]
    assert _startup_receipt(raw.ljust(512), row, "ready") == Milestone.APP_READY
    assert _startup_receipt(b'{"lane":2,' + raw[1:], row, "ready") is None
    extra = json.dumps(json.loads(raw) | {"private": STREAM_SECRET}).encode()
    missing = json.loads(raw)
    del missing["commit"]
    for data in (None, b"{", b"[]", b"\xff", raw.ljust(513), json.dumps(missing).encode(), extra):
        assert _startup_receipt(data, row, "ready") is None
    for phase in STARTUP_PHASES:
        lab.storage.objects[_first_live_key(row.runner, f"startup/{phase}.json")] = extra
    for _ in range(2):
        lab.worker.stream_activity()
        lab.tick()
    assert _saved_startup(lab, row).reached == Milestone.RUNNER_ACCEPTED
    assert lab.lanes()[0][3] == "running"
    assert STREAM_SECRET not in str(lab.logs)
    assert sum(STARTUP_DIR in k for k in lab.storage.fetched) == len(STARTUP_PHASES)


@pytest.mark.parametrize("_qa_runner_backend", ["fake"], indirect=True)
def test_live_keys_one_listing() -> None:
    row = _lane_row(slice_no=0, kind="head", lane_no=1, scenarios=("qa-1",))
    prefix = lane_prefix(REPO, row.run_id, 1)
    startup = {phase: f"{prefix}{STARTUP_DIR}{phase}.json" for phase in STARTUP_PHASES}
    pair = {"png": prefix + "live/qa-1.png", "json": prefix + "live/s-1.json"}
    storage = FakeStorage(dict.fromkeys([*startup.values(), *pair.values(), prefix + "live/startup/x.json"], b""))
    sids, pairs, receipts = _live_keys(row, REPO, storage)
    assert storage.listed == [prefix + LIVE_DIR]
    assert receipts == startup and pairs == {"s-1": pair}
    assert _checkpoint_pairs(row, REPO, storage) == (sids, pairs)


def _startup_lab(
    tmp_path: Path, root: Path, runner: str, private: bool, *, lanes: int = 1,
) -> tuple[Lab, LaneRow, dict[str, bytes]]:
    lab = Lab(tmp_path, lanes=lanes, runners=(runner,))
    lab.worker.environ = {telemetry.REPLAY_ROOT_ENV: str(root)}
    if private:
        lab.worker.environ["ORCH_QA_PROGRESS_ROOT"] = str(root)
    if private or runner == "cursor-cloud":
        lab.fakes[runner].activity = Activity()
    lab.enqueue(ids=lanes, runner=runner)
    lab.silent.update((i, 1) for i in range(lanes))
    lab.tick()
    rows = lab.worker._lanes(f"run-784-{runner}")
    assert len(rows) == lanes
    row = rows[0]
    return lab, row, {k: json.dumps(v).encode() for k, v in _receipts(lab.launched()[0].brief).items()}


def _saved_startup(lab: Lab, row: LaneRow) -> qa_lane_progress.LaneProgress:
    recorder = qa_lane_progress.ProgressRecorder(lab.run.queue.path.parent / "qa-progress")
    return recorder.load(qa_lane_progress.Attempt(row.lane_id, row.run_id, row.attempt, row.runner))


def _observation(lab: Lab, row: LaneRow) -> qa_lane_progress.ObservationRecord:
    recorder = qa_lane_progress.ProgressRecorder(lab.run.queue.path.parent / "qa-progress")
    return recorder.load_observation(qa_lane_progress.Attempt(row.lane_id, row.run_id, row.attempt, row.runner))


def _private_poll(lab: Lab, at: float) -> None:
    _poll_at(lab, at)
    lab.worker.stream_activity()


def _after_checkout(tmp_path: Path, root: Path, *, lanes: int = 1) -> tuple[Lab, LaneRow, dict[str, bytes]]:
    lab, row, receipts = _startup_lab(tmp_path, root, _backend(), private=True, lanes=lanes)
    lab.storage.objects[_first_live_key(row.runner, "startup/checkout.json")] = receipts["checkout"]
    _private_poll(lab, row.started_at + 34)
    assert _saved_startup(lab, row).reached == Milestone.CHECKOUT_DONE
    return lab, row, receipts


@pytest.mark.parametrize("_qa_runner_backend", ["claude-cloud", "cursor-cloud"], indirect=True)
@pytest.mark.parametrize("boot", ["missing", "wrong-attempt", "corrupt", "oversized", "valid", "read-error"])
def test_poll_reads_missing_vs_invalid_boot_receipt(tmp_path: Path, replay_root: Path, boot: str) -> None:
    lab, row, receipts = _after_checkout(tmp_path, replay_root)
    before = _saved_startup(lab, row)
    key = _first_live_key(row.runner, "startup/boot.json")
    if boot != "missing":
        lab.storage.objects[key] = {
            "wrong-attempt": json.dumps(json.loads(receipts["boot"]) | {"attempt": row.attempt + 1}).encode(),
            "corrupt": b"{not json" + STREAM_SECRET.encode(),
            "oversized": receipts["boot"].ljust(STARTUP_RECEIPT_CAP + 1),
        }.get(boot, receipts["boot"])
    _poll_at(lab, row.started_at + 65)
    if boot == "read-error":
        lab.storage.fail.append(StorageError(STREAM_SECRET))
    lab.worker.stream_activity()
    saved = _saved_startup(lab, row)
    record = _observation(lab, row)
    kind = {"missing": "listed-empty", "valid": "receipt", "read-error": "fetch-failed"}.get(boot, "rejected")
    assert record.counts == Counter(["receipt", kind])
    if boot == "read-error":
        assert record.gaps == (qa_lane_progress.Gap(row.started_at + 65, "fetch-failed", 1, None, None),)
    else:
        assert record.gaps == () and saved.observer == "available"
        if boot == "valid":
            assert saved.reached == Milestone.BOOT_STARTED
        else:
            assert diagnose(saved).stage == "checkout-without-boot"
            assert saved.observed == before.observed
    [path] = (tmp_path / "qa-progress" / "observation").glob("*.json")
    assert path.name == f"{row.lane_id}-{row.attempt}.json"
    raw = path.read_text()
    assert row.agent_id and not any(value in raw for value in (STREAM_SECRET, row.commit, row.agent_id, "boot"))
    assert STREAM_SECRET not in str(lab.logs)


def _miss_database_poll(lab: Lab, at: float) -> None:
    def locked(connection: sqlite3.Connection) -> None:
        raise sqlite3.OperationalError(STREAM_SECRET)

    _restart(lab)
    _poll_at(lab, at)
    with pytest.MonkeyPatch.context() as fault:
        fault.setattr(telemetry, "ensure_table", locked)
        lab.worker.stream_activity()


def _fail_listing(lab: Lab, row: LaneRow, fault: pytest.MonkeyPatch) -> None:
    list_keys = lab.storage.list_keys
    target = lane_prefix(REPO, row.run_id, row.lane_no) + LIVE_DIR

    def unavailable(prefix: str) -> list[str]:
        if prefix == target:
            raise StorageError(STREAM_SECRET)
        return list_keys(prefix)

    fault.setattr(lab.storage, "list_keys", unavailable)


@pytest.mark.parametrize("_qa_runner_backend", ["claude-cloud", "cursor-cloud"], indirect=True)
@pytest.mark.parametrize("case", ["single-list", "every-list", "single-fetch", "missed-db-poll", "empty-control"])
def test_private_observation_gap_cases(tmp_path: Path, replay_root: Path, case: str) -> None:
    lab, row, receipts = _after_checkout(tmp_path, replay_root)
    start = row.started_at
    if case == "missed-db-poll":
        _miss_database_poll(lab, start + 65)
    elif case == "single-fetch":
        key = _first_live_key(row.runner, "startup/boot.json")
        lab.storage.objects[key] = receipts["boot"]
        _poll_at(lab, start + 65)
        with pytest.MonkeyPatch.context() as fault:
            fault.setattr(lab.storage, "fetch", lambda *args: False)
            lab.worker.stream_activity()
        del lab.storage.objects[key]
    else:
        with pytest.MonkeyPatch.context() as fault:
            if case != "empty-control":
                _fail_listing(lab, row, fault)
            _private_poll(lab, start + 65)
            if case == "every-list":
                for offset in range(95, 300, 30):
                    _private_poll(lab, start + offset)
    if case != "every-list":
        _private_poll(lab, start + 95)
    record = _observation(lab, row)
    assert record.last_healthy_at == start + (34 if case == "every-list" else 95)
    assert STREAM_SECRET not in str(lab.logs)
    if case == "empty-control":
        assert record.gaps == () and record.first_gap_at is None
        assert record.counts == {"receipt": 1, "listed-empty": 2}
        return
    assert record.first_gap_at == start + 65
    [gap] = record.gaps
    assert gap.cause == {"single-fetch": "fetch-failed", "missed-db-poll": "poll-missed"}.get(case, "list-failed")
    assert gap.opened_at == start + 65
    if case == "every-list":
        assert gap.misses == 8 and gap.closed_at is None
    else:
        assert (gap.misses, gap.closed_at, gap.closed_by) == (1, start + 95, "listed-empty")
    assert _saved_startup(lab, row).observer == "unavailable"


@pytest.mark.parametrize("_qa_runner_backend", ["claude-cloud", "cursor-cloud"], indirect=True)
@pytest.mark.parametrize("fail_boot", [True, False])
def test_private_observation_same_poll_failure(tmp_path: Path, replay_root: Path, fail_boot: bool) -> None:
    lab, row, receipts = _after_checkout(tmp_path, replay_root)
    for phase in ("boot", "ready"):
        lab.storage.objects[_first_live_key(row.runner, f"startup/{phase}.json")] = receipts[phase]
    _poll_at(lab, row.started_at + 65)
    if fail_boot:
        lab.storage.fail.append(StorageError(STREAM_SECRET))
    lab.worker.stream_activity()
    saved = _saved_startup(lab, row)
    assert (saved.reached, saved.observer) == (Milestone.APP_READY, "available")
    record = _observation(lab, row)
    if fail_boot:
        assert record.counts == {"receipt": 2, "fetch-failed": 1}
        assert record.gaps == (qa_lane_progress.Gap(row.started_at + 65, "fetch-failed", 1, None, None),)
        assert record.last_healthy_at == row.started_at + 34
    else:
        assert record.counts == {"receipt": 3} and record.gaps == ()
        assert record.last_healthy_at == row.started_at + 65


@pytest.mark.parametrize("_qa_runner_backend", ["claude-cloud", "cursor-cloud"], indirect=True)
@pytest.mark.parametrize("legacy", [False, True])
def test_private_observation_first_miss(tmp_path: Path, replay_root: Path, legacy: bool) -> None:
    lab, row, _ = _startup_lab(tmp_path, replay_root, _backend(), private=True)
    lab.worker._miss_poll("read-owed", sqlite3.OperationalError(STREAM_SECRET), [])
    assert not (tmp_path / "qa-progress" / "observation").exists()
    if legacy:
        lab.worker._progress(row, unavailable=True)
    _miss_database_poll(lab, row.started_at + 65)
    record = _observation(lab, row)
    assert record.first_gap_at == ("unknown:not-recorded" if legacy else row.started_at + 65)
    assert record.gaps == (qa_lane_progress.Gap(row.started_at + 65, "poll-missed", 1, None, None),)


@pytest.mark.parametrize("_qa_runner_backend", ["claude-cloud", "cursor-cloud"], indirect=True)
@pytest.mark.parametrize("rebuild", [True, False])
@pytest.mark.parametrize("boundary", ["boot", "checkpoint"])
def test_private_observation_recovery(tmp_path: Path, replay_root: Path, rebuild: bool, boundary: str) -> None:
    from tests.test_qa_cloud_checkpoints import note, png

    lab, row, receipts = _after_checkout(tmp_path, replay_root, lanes=2)
    _, sibling = lab.worker._lanes(row.run_id)
    start = row.started_at
    before = _saved_startup(lab, row)
    with pytest.MonkeyPatch.context() as fault:
        _fail_listing(lab, row, fault)
        _private_poll(lab, start + 65)
    _poll_at(lab, start + 80)
    assert _observation(lab, row).gaps[-1].closed_at is None
    if rebuild:
        _restart(lab)
    if boundary == "boot":
        lab.storage.objects[_first_live_key(row.runner, "startup/boot.json")] = receipts["boot"]
        milestone = Milestone.BOOT_STARTED
    else:
        lab.storage.objects[_first_live_key(row.runner, "s-1.json")] = note("s-1", STREAM_SECRET)
        lab.storage.objects[_first_live_key(row.runner, "s-1.png")] = png()
        milestone = Milestone.CHECKPOINT
    _private_poll(lab, start + 95)
    recovered = _observation(lab, row)
    assert recovered.gaps == (qa_lane_progress.Gap(start + 65, "list-failed", 1, start + 95, "receipt"),)
    assert recovered.last_healthy_at == start + 95
    saved = _saved_startup(lab, row)
    assert saved.observed == {**before.observed, milestone: start + 95}
    assert saved.observer == "unavailable"
    other = _observation(lab, sibling)
    assert other.gaps == () and other.first_gap_at is None and other.last_healthy_at == start + 95
    if boundary == "checkpoint":
        _miss_database_poll(lab, start + 125)
        _private_poll(lab, start + 155)
        assert _observation(lab, row).gaps[-1] == qa_lane_progress.Gap(
            start + 125, "poll-missed", 1, start + 155, "listed-empty",
        )
    else:
        with pytest.MonkeyPatch.context() as fault:
            _fail_listing(lab, row, fault)
            _private_poll(lab, start + 125)
        assert _observation(lab, sibling).gaps == ()
    again = _observation(lab, row)
    assert again.first_gap_at == start + 65 and again.gaps[:-1] == recovered.gaps
    assert again.gaps[-1].opened_at == start + 125
    assert (again.gaps[-1].closed_at is None) == (boundary == "boot")


@pytest.mark.parametrize("_qa_runner_backend", ["claude-cloud", "cursor-cloud"], indirect=True)
@pytest.mark.parametrize("timeout", [False, True])
def test_observation_failure_cannot_change_verdict(tmp_path: Path, replay_root: Path, timeout: bool) -> None:
    def broken(*args: object) -> None:
        raise OSError(STREAM_SECRET)

    results = []
    for fail in (False, True):
        root = tmp_path / str(fail)
        root.mkdir()
        lab, row, _ = _startup_lab(root, replay_root, _backend(), private=True)
        with pytest.MonkeyPatch.context() as fault:
            if fail:
                fault.setattr(qa_lane_progress.ProgressRecorder, "fold_observation", broken)
            lab.worker.stream_activity()
            if not timeout:
                lab.silent.clear()
            _private_poll(lab, row.started_at + (300 if timeout else 65))
        [lane] = lab.worker._lanes(row.run_id)
        assert lab.header()["result"] == ("BLOCKED" if timeout else "PASS")
        assert lane.state == ("timed-out" if timeout else "reported")
        if timeout:
            assert lane.finished_at == row.started_at + 300
        results.append((lane.state, lane.reason, lane.result, lane.finished_at, _saved_startup(lab, row).observed))
        assert ("qa progress: OSError" in lab.logs) == fail
        assert STREAM_SECRET not in str(lab.logs)
        _assert_private_startup(lab, row.runner, replay_root)
    assert results[0] == results[1]


def _assert_private_startup(lab: Lab, runner: str, replay_root: Path) -> None:
    activity = getattr(lab.fakes[runner], "activity", None)
    assert isinstance(activity, Activity) and activity.calls == 0
    assert lane_telemetry(lab) == []
    assert not list(replay_root.rglob(telemetry.REPLAY_LOG_NAME))


@pytest.mark.parametrize("_qa_runner_backend", ["fake"], indirect=True)
@pytest.mark.parametrize("private", [True, False])
@pytest.mark.parametrize("failure", [StorageError, ValueError, None])
def test_startup_fetch_failure_keeps_prior_boundary(
    tmp_path: Path, replay_root: Path, private: bool, failure: type[Exception] | None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    lab, row, receipts = _startup_lab(tmp_path, replay_root, "claude-cloud", private)
    for phase in ("checkout-start", "boot"):
        lab.storage.objects[_first_live_key(row.runner, f"startup/{phase}.json")] = receipts[phase]
    fetch = lab.storage.fetch

    def unavailable(key: str, dest: Path, cap: int) -> bool:
        if key.endswith("/boot.json"):
            if failure:
                raise failure(STREAM_SECRET)
            return False
        return fetch(key, dest, cap)

    with monkeypatch.context() as transport:
        transport.setattr(lab.storage, "fetch", unavailable)
        lab.worker.stream_activity()
    saved = _saved_startup(lab, row)
    assert (diagnose(saved).stage, saved.observer) == ("checkout-in-progress", "unavailable")
    assert lab.lanes()[0][3] == "running" and STREAM_SECRET not in str(lab.logs)
    lab.tick()
    lab.worker.stream_activity()
    assert diagnose(_saved_startup(lab, row)).stage == "boot-without-ready"


@pytest.mark.parametrize("_qa_runner_backend", ["fake"], indirect=True)
@pytest.mark.parametrize("private", [True, False], ids=["private", "full"])
@pytest.mark.parametrize("poll", ["first", "after-boot", "timeout", "cursor"])
def test_startup_and_checkpoint_in_one_poll(
    tmp_path: Path, replay_root: Path, private: bool, poll: str,
) -> None:
    from tests.test_qa_cloud_checkpoints import note, png

    runner = "cursor-cloud" if poll == "cursor" else "claude-cloud"
    lab, row, receipts = _startup_lab(tmp_path, replay_root, runner, private)
    if poll == "after-boot":
        lab.storage.objects[_first_live_key(runner, "startup/boot.json")] = receipts["boot"]
        lab.worker.stream_activity()
        lab.tick()
    if poll == "cursor":
        lab.fakes[runner].activity.say("checking the page")
    before = _saved_startup(lab, row)
    phase = "ready" if poll == "after-boot" else "doctor-passed"
    lab.storage.objects[_first_live_key(runner, f"startup/{phase}.json")] = receipts[phase]
    lab.storage.objects[_first_live_key(runner, "s-1.json")] = note("s-1", "visible")
    lab.storage.objects[_first_live_key(runner, "s-1.png")] = png()
    if poll == "timeout":
        _poll_at(lab, row.started_at + 300)
    else:
        lab.worker.stream_activity()
    saved = _saved_startup(lab, row)
    intervals = diagnose(saved).intervals
    if poll == "after-boot":
        assert intervals["boot"] == "unknown:implied"
        assert intervals["activity→checkpoint"] == 30.0
    else:
        assert intervals["activity→checkpoint"] == (
            "unknown:implied" if saved.activity_observable else "unknown:not-observable"
        )
    assert saved.observed == {**before.observed, Milestone.CHECKPOINT: lab.run.now[0]}


@pytest.mark.parametrize("_qa_runner_backend", ["fake"], indirect=True)
@pytest.mark.parametrize("private", [True, False], ids=["private", "full"])
@pytest.mark.parametrize("boundary", ["ready", "checkpoint"])
@pytest.mark.parametrize("failure", [StorageError, ValueError])
def test_superseded_fetch_failure_keeps_observer_available(
    tmp_path: Path, replay_root: Path, private: bool, boundary: str, failure: type[Exception],
) -> None:
    from tests.test_qa_cloud_checkpoints import note, png

    lab, row, receipts = _startup_lab(tmp_path, replay_root, "claude-cloud", private)
    lab.storage.objects[_first_live_key(row.runner, "startup/checkout-start.json")] = receipts["checkout-start"]
    if boundary == "ready":
        lab.storage.objects[_first_live_key(row.runner, "startup/ready.json")] = receipts["ready"]
    else:
        lab.storage.objects[_first_live_key(row.runner, "s-1.json")] = note("s-1", "visible")
        lab.storage.objects[_first_live_key(row.runner, "s-1.png")] = png()
    fetch = lab.storage.fetch

    def unavailable(key: str, dest: Path, cap: int) -> bool:
        if key.endswith(("/checkout-start.json", "/s-1.json")):
            raise failure("503")
        return fetch(key, dest, cap)

    lab.storage.fetch = unavailable
    lab.worker.stream_activity()
    saved = _saved_startup(lab, row)
    assert saved.reached == (Milestone.APP_READY if boundary == "ready" else Milestone.CHECKPOINT)
    assert saved.observer == "available"
    if private:
        record = _observation(lab, row)
        assert record.counts == {"fetch-failed": 1, "receipt": 1}
        assert record.gaps[-1].cause == "fetch-failed" and record.gaps[-1].closed_at is None
    else:
        assert not (tmp_path / "qa-progress" / "observation").exists()
    assert not any("checkpoints unavailable" in line for line in lab.logs)
    if boundary == "ready":
        assert diagnose(saved).intervals["doctor"] == "unknown:not-reached"


@pytest.mark.parametrize("_qa_runner_backend", ["claude-cloud", "cursor-cloud"], indirect=True)
@pytest.mark.parametrize("private", [True, False], ids=["private", "full"])
@pytest.mark.parametrize("stop,stage", [
    (None, "accepted-without-checkpoint"), ("checkout-start", "checkout-in-progress"),
    ("checkout", "checkout-without-boot"), ("boot", "boot-without-ready"),
    ("ready", "ready-without-doctor"), ("doctor-failed", "doctor-failed"),
])
def test_startup_interrupts_show_last_boundary(
    tmp_path: Path, replay_root: Path, private: bool, stop: str | None, stage: str,
) -> None:
    runner = _backend()
    lab, row, receipts = _startup_lab(tmp_path, replay_root, runner, private)
    phases = STARTUP_PHASES[:STARTUP_PHASES.index(stop) + 1] if stop else ()
    for phase in phases:
        if phase in ("ready", "doctor-failed") or phase == stop == "checkout":
            lab.worker.stream_activity()
            lab.tick()
        lab.storage.objects[_first_live_key(runner, f"startup/{phase}.json")] = receipts[phase]
    lab.worker.stream_activity()
    before = _saved_startup(lab, row)
    if not private and runner == "cursor-cloud" and not stop:
        stage = "accepted-without-activity"
    assert diagnose(before).stage == stage
    lab.worker._end_stream(row)
    env = lab.worker.environ
    lab.worker = lab.new_worker()
    lab.worker.environ = env
    _poll_at(lab, row.started_at + 300)
    saved = _saved_startup(lab, row)
    result = diagnose(saved)
    assert result.stage == stage and saved.observed == before.observed
    assert sum(STARTUP_DIR in key for key in lab.storage.fetched) == len(phases)
    assert lab.lanes()[0][3:5] == ("timed-out", "no-result-in-time")
    assert any(f"stalled at {stage};" in line for line in lab.logs)
    assert lab.header()["result"] == "BLOCKED"
    if not stop:
        assert set(saved.observed) == {Milestone.LAUNCH_CALLED, Milestone.RUNNER_ACCEPTED}
        assert all(result.intervals[k] == "unknown:not-reported" for k in ("checkout", "boot", "doctor"))
    else:
        assert result.intervals["accept→activity"] == 30.0
        if "checkout" in phases:
            assert result.intervals["checkout"] == (30.0 if stop == "checkout" else "unknown:implied")
        if "ready" in phases:
            assert result.intervals["boot"] == 30.0
        if "doctor-failed" in phases:
            assert result.intervals["doctor"] == 30.0
    if private:
        _assert_private_startup(lab, runner, replay_root)
    else:
        assert stream_records(replay_root, lab) == []


def _end_lane(lab: Lab, row: LaneRow, runner: str, end: str) -> None:
    if end == "timeout":
        _poll_at(lab, row.started_at + 300)
    else:
        lab.fakes[runner].end(lab.agent_id(1))
        lab.tick()


_CLOSES = {"timeout": ("timed-out", "no-result-in-time"), "ended": ("gap", "ended-without-result")}


@pytest.mark.parametrize("_qa_runner_backend", ["claude-cloud", "cursor-cloud"], indirect=True)
@pytest.mark.parametrize("private", [True, False], ids=["private", "full"])
@pytest.mark.parametrize("end", ["timeout", "ended"])
@pytest.mark.parametrize("stop,stage", [
    (None, "accepted-without-checkpoint"), ("checkout-start", "checkout-in-progress"),
    ("checkout", "checkout-without-boot"), ("boot", "boot-without-ready"),
    ("ready", "ready-without-doctor"), ("doctor-failed", "doctor-failed"),
])
def test_final_observation_reads_late_receipts(
    tmp_path: Path, replay_root: Path, private: bool, end: str, stop: str | None, stage: str,
) -> None:
    runner = _backend()
    lab, row, receipts = _startup_lab(tmp_path, replay_root, runner, private)
    lab.worker.stream_activity()
    phases = STARTUP_PHASES[:STARTUP_PHASES.index(stop) + 1] if stop else ()
    for phase in phases:
        lab.storage.objects[_first_live_key(runner, f"startup/{phase}.json")] = receipts[phase]
    lab.worker._end_stream(row)
    env = lab.worker.environ
    lab.worker = lab.new_worker()
    lab.worker.environ = env
    _end_lane(lab, row, runner, end)

    saved = _saved_startup(lab, row)
    result = diagnose(saved)
    if not private and runner == "cursor-cloud" and not stop:
        stage = "accepted-without-activity"
    assert result.stage == stage
    assert any(f"stalled at {stage};" in line for line in lab.logs)
    assert lab.lanes()[0][3:5] == _CLOSES[end]
    assert lab.header()["result"] == "BLOCKED"
    if not stop:
        assert set(saved.observed) == {Milestone.LAUNCH_CALLED, Milestone.RUNNER_ACCEPTED}
        assert all(result.intervals[k] == "unknown:not-reported" for k in ("checkout", "boot", "doctor"))
    else:
        assert saved.observed[_STARTUP_STAGES[stop]] == lab.run.now[0] - (30 if end == "ended" else 0)
        crossed = {"checkout": "checkout", "ready": "boot", "doctor-failed": "doctor"}
        assert all(result.intervals[crossed[p]] == "unknown:implied" for p in phases if p in crossed)
    if private:
        _assert_private_startup(lab, runner, replay_root)
    else:
        assert stream_records(replay_root, lab) == []


@pytest.mark.parametrize("_qa_runner_backend", ["claude-cloud", "cursor-cloud"], indirect=True)
@pytest.mark.parametrize("private", [True, False], ids=["private", "full"])
@pytest.mark.parametrize("end", ["timeout", "ended"])
def test_final_observation_abandons_a_hanging_listing(
    tmp_path: Path, replay_root: Path, private: bool, end: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    runner = _backend()
    lab, row, receipts = _startup_lab(tmp_path, replay_root, runner, private)
    lab.storage.objects[_first_live_key(runner, "startup/checkout-start.json")] = receipts["checkout-start"]
    lab.worker.stream_activity()
    lab.storage.objects[_first_live_key(runner, "startup/ready.json")] = receipts["ready"]
    _end_with_hanging_listing(lab, row, end, monkeypatch)
    saved = _saved_startup(lab, row)
    assert (diagnose(saved).stage, saved.observer) == ("checkout-in-progress", "unavailable")
    assert lab.lanes()[0][3:5] == _CLOSES[end]


def _end_with_hanging_listing(
    lab: Lab, row: LaneRow, end: str, monkeypatch: pytest.MonkeyPatch, *, release_delay: float = 0,
) -> None:
    from lib import qa_cloud

    entered = threading.Event()
    release = threading.Event()
    listing = lab.storage.list_keys

    def hang(prefix: str) -> list[str]:
        entered.set()
        release.wait(5)
        return listing(prefix)

    monkeypatch.setattr(qa_cloud, "TELEMETRY_FINISH_TIMEOUT", 0.05)
    monkeypatch.setattr(lab.storage, "list_keys", hang)
    try:
        began = time.monotonic()
        _end_lane(lab, row, row.runner, end)
        assert time.monotonic() - began < 1
        assert entered.is_set()
        lab.run.now[0] += release_delay
    finally:
        release.set()


@pytest.mark.parametrize("_qa_runner_backend", ["claude-cloud", "cursor-cloud"], indirect=True)
@pytest.mark.parametrize("private", [True, False], ids=["private", "full"])
@pytest.mark.parametrize("end", ["timeout", "ended"])
@pytest.mark.parametrize("case,stage,observer", [
    ("receipts", "ready-without-doctor", "available"),
    ("hang", "accepted-observer-unavailable", "unavailable"),
    ("partial", "checkout-without-boot", "unavailable"),
    ("wrong-attempt", "checkout-without-boot", "available"),
    ("corrupt", "checkout-without-boot", "available"),
])
def test_final_observation_without_prior_poll(
    tmp_path: Path, replay_root: Path, private: bool, end: str, case: str, stage: str, observer: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runner = _backend()
    lab, row, receipts = _startup_lab(tmp_path, replay_root, runner, private)
    if case == "wrong-attempt":
        for phase in ("boot", "ready"):
            receipts[phase] = json.dumps(json.loads(receipts[phase]) | {"attempt": 2}).encode()
    elif case == "corrupt":
        receipts["boot"] += b"x"
        receipts["ready"] = b"{"
    for phase in ("checkout-start", "checkout", "boot", "ready"):
        lab.storage.objects[_first_live_key(runner, f"startup/{phase}.json")] = receipts[phase]

    if case == "partial":
        fetch = lab.storage.fetch

        def unavailable(key: str, dest: Path, cap: int) -> bool:
            if key.endswith(("/boot.json", "/ready.json")):
                raise StorageError(STREAM_SECRET)
            return fetch(key, dest, cap)

        monkeypatch.setattr(lab.storage, "fetch", unavailable)

    if case == "hang":
        _end_with_hanging_listing(lab, row, end, monkeypatch)
    else:
        _end_lane(lab, row, runner, end)

    saved = _saved_startup(lab, row)
    result = diagnose(saved)
    assert (result.stage, saved.observer) == (stage, observer)
    assert Milestone.FIRST_ACTIVITY not in saved.observed
    observable = observer == "available" and runner == "cursor-cloud" and not private
    assert result.intervals["accept→activity"] == ("unknown:implied" if observable else "unknown:not-observable")
    if case == "hang":
        assert set(saved.observed) == {Milestone.LAUNCH_CALLED, Milestone.RUNNER_ACCEPTED}
    assert STREAM_SECRET not in str(lab.logs)
    assert lab.lanes()[0][3:5] == _CLOSES[end]
    assert lab.header()["result"] == "BLOCKED"
    if private:
        _assert_private_startup(lab, runner, replay_root)


@pytest.mark.parametrize("_qa_runner_backend", ["claude-cloud", "cursor-cloud"], indirect=True)
@pytest.mark.parametrize("end", ["timeout", "ended"])
@pytest.mark.parametrize("close", ["empty", "list-failed", "valid-boot"])
def test_closing_probe_after_gaps(tmp_path: Path, replay_root: Path, end: str, close: str) -> None:
    lab, row, receipts = _after_checkout(tmp_path, replay_root)
    start = row.started_at
    _miss_database_poll(lab, start + 65)
    _private_poll(lab, start + 95)
    with pytest.MonkeyPatch.context() as fault:
        _fail_listing(lab, row, fault)
        _private_poll(lab, start + 125)
    _private_poll(lab, start + 155)
    before, observed = _observation(lab, row), _saved_startup(lab, row).observed
    assert before.gaps == (
        qa_lane_progress.Gap(start + 65, "poll-missed", 1, start + 95, "listed-empty"),
        qa_lane_progress.Gap(start + 125, "list-failed", 1, start + 155, "listed-empty"),
    )
    assert before.final is None
    if close == "valid-boot":
        lab.storage.objects[_first_live_key(row.runner, "startup/boot.json")] = receipts["boot"]
    with pytest.MonkeyPatch.context() as fault:
        if close == "list-failed":
            _fail_listing(lab, row, fault)
        _end_lane(lab, row, row.runner, end)
    closed_at = lab.run.now[0] - (30 if end == "ended" else 0)

    record = _observation(lab, row)
    outcome = {"empty": "no-new-receipt", "list-failed": "list-failed", "valid-boot": "new-receipt"}[close]
    assert record.final == qa_lane_progress.FinalProbe(closed_at, outcome)
    assert replace(record, final=None) == before
    assert lab.lanes()[0][3:5] == _CLOSES[end]
    assert lab.header()["result"] == "BLOCKED"
    [lane] = lab.worker._lanes(row.run_id)
    if end == "timeout":
        assert lane.finished_at == start + 300
    saved = _saved_startup(lab, row)
    if close == "valid-boot":
        assert saved.reached == Milestone.BOOT_STARTED
    else:
        assert diagnose(saved).stage == "checkout-without-boot"
        assert saved.observed == observed
    assert STREAM_SECRET not in str(lab.logs)


@pytest.mark.parametrize("_qa_runner_backend", ["claude-cloud", "cursor-cloud"], indirect=True)
@pytest.mark.parametrize("boot", ["missing", "wrong-attempt", "corrupt", "valid", "read-error"])
def test_closing_probe_missing_vs_invalid_boot_receipt(
    tmp_path: Path, replay_root: Path, boot: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    lab, row, receipts = _after_checkout(tmp_path, replay_root)
    before = _saved_startup(lab, row)
    key = _first_live_key(row.runner, "startup/boot.json")
    if boot != "missing":
        lab.storage.objects[key] = {
            "wrong-attempt": json.dumps(json.loads(receipts["boot"]) | {"attempt": row.attempt + 1}).encode(),
            "corrupt": b"{not json" + STREAM_SECRET.encode(),
        }.get(boot, receipts["boot"])
    if boot == "read-error":
        fetch = lab.storage.fetch

        def unavailable(name: str, dest: Path, cap: int) -> bool:
            if name == key:
                raise StorageError(STREAM_SECRET)
            return fetch(name, dest, cap)

        monkeypatch.setattr(lab.storage, "fetch", unavailable)
    _end_lane(lab, row, row.runner, "timeout")

    record = _observation(lab, row)
    outcome = {"missing": "no-new-receipt", "valid": "new-receipt", "read-error": "fetch-failed"}.get(boot, "rejected")
    assert record.final == qa_lane_progress.FinalProbe(row.started_at + 300, outcome)
    assert record.gaps == ()
    saved = _saved_startup(lab, row)
    if boot == "valid":
        assert saved.reached == Milestone.BOOT_STARTED
    elif boot == "read-error":
        assert saved.observer == "unavailable"
    else:
        assert (diagnose(saved).stage, saved.observer) == ("checkout-without-boot", "available")
        assert saved.observed == before.observed
    [path] = (tmp_path / "qa-progress" / "observation").glob("*.json")
    assert path.name == f"{row.lane_id}-{row.attempt}.json"
    raw = path.read_text()
    assert row.agent_id and not any(value in raw for value in (STREAM_SECRET, row.agent_id, "boot"))
    assert STREAM_SECRET not in str(lab.logs)


@pytest.mark.parametrize("_qa_runner_backend", ["claude-cloud", "cursor-cloud"], indirect=True)
@pytest.mark.parametrize("case", ["reported", "checkpointed", "hang", "full"])
def test_closing_probe_unknown_or_unattempted(
    tmp_path: Path, replay_root: Path, case: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tests.test_qa_cloud_checkpoints import note, png

    lab, row, _ = _startup_lab(tmp_path, replay_root, _backend(), private=case != "full")
    start = row.started_at
    if case == "full":
        _end_lane(lab, row, row.runner, "timeout")
        assert lab.lanes()[0][3:5] == _CLOSES["timeout"]
        assert not (tmp_path / "qa-progress" / "observation").exists()
        return
    if case == "reported":
        lab.worker.stream_activity()
        lab.silent.clear()
        _private_poll(lab, start + 65)
        assert lab.lanes()[0][3] == "reported"
        assert _observation(lab, row).final is None
        return
    if case == "checkpointed":
        lab.storage.objects[_first_live_key(row.runner, "s-1.json")] = note("s-1", STREAM_SECRET)
        lab.storage.objects[_first_live_key(row.runner, "s-1.png")] = png()
        _private_poll(lab, start + 65)
        assert _saved_startup(lab, row).reached == Milestone.CHECKPOINT
        before = _observation(lab, row)
        _end_lane(lab, row, row.runner, "timeout")
        record = _observation(lab, row)
        assert record.final == qa_lane_progress.FinalProbe(start + 300, "not-read")
        assert record.counts == before.counts | {"listed-empty": before.counts.get("listed-empty", 0) + 1}
        assert (record.gaps, record.last_healthy_at) == (before.gaps, start + 300)
        return
    lab.worker.stream_activity()
    _end_with_hanging_listing(lab, row, "timeout", monkeypatch)
    assert _observation(lab, row).final == qa_lane_progress.FinalProbe(start + 300, "unfinished")
    lab.worker._late_probes[row.lane_id].future.result(timeout=5)
    _private_poll(lab, start + 330)
    assert _observation(lab, row).final == qa_lane_progress.FinalProbe(start + 300, "unfinished")


@pytest.mark.parametrize("_qa_runner_backend", ["claude-cloud", "cursor-cloud"], indirect=True)
@pytest.mark.parametrize("end", ["timeout", "ended"])
def test_closing_probe_record_failure_keeps_verdict(tmp_path: Path, replay_root: Path, end: str) -> None:
    def broken(*args: object) -> None:
        raise OSError(STREAM_SECRET)

    results = []
    for fail in (False, True):
        root = tmp_path / str(fail)
        root.mkdir()
        lab, row, receipts = _after_checkout(root, replay_root)
        lab.storage.objects[_first_live_key(row.runner, "startup/boot.json")] = receipts["boot"]
        with pytest.MonkeyPatch.context() as fault:
            if fail:
                fault.setattr(qa_lane_progress.ProgressRecorder, "record_final", broken)
            _end_lane(lab, row, row.runner, end)
        [lane] = lab.worker._lanes(row.run_id)
        assert lab.header()["result"] == "BLOCKED"
        assert (_observation(lab, row).final is None) == fail
        assert ("qa progress: OSError" in lab.logs) == fail
        assert STREAM_SECRET not in str(lab.logs)
        results.append((lane.state, lane.reason, lane.result, lane.finished_at, _saved_startup(lab, row).observed))
    assert results[0] == results[1]


@pytest.mark.parametrize("_qa_runner_backend", ["claude-cloud", "cursor-cloud"], indirect=True)
@pytest.mark.parametrize("boot_delay", [0.65, 0.0])
def test_closing_probe_cutoff_holds_across_lanes(
    tmp_path: Path, replay_root: Path, boot_delay: float, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from lib import qa_cloud

    lab, first, _ = _after_checkout(tmp_path, replay_root, lanes=2)
    second = lab.worker._lanes(first.run_id)[1]
    [brief] = [lane.brief for lane in lab.launched() if lane.lane_id == second.lane_id]
    boot = lane_prefix(REPO, second.run_id, second.lane_no) + LIVE_DIR + "startup/boot.json"
    lab.storage.objects[boot] = json.dumps(_receipts(brief)["boot"]).encode()
    fetch = lab.storage.fetch
    record_final = qa_lane_progress.ProgressRecorder.record_final

    def slow_fetch(key: str, dest: Path, cap: int) -> bool:
        if key == boot:
            time.sleep(boot_delay)
        return fetch(key, dest, cap)

    def slow_record(self: qa_lane_progress.ProgressRecorder, attempt: qa_lane_progress.Attempt, *args: Any) -> Any:
        if attempt.lane_id == first.lane_id:
            time.sleep(0.95)
        return record_final(self, attempt, *args)

    monkeypatch.setattr(qa_cloud, "TELEMETRY_FINISH_TIMEOUT", 0.5)
    monkeypatch.setattr(lab.storage, "fetch", slow_fetch)
    monkeypatch.setattr(qa_lane_progress.ProgressRecorder, "record_final", slow_record)
    _poll_at(lab, second.started_at + 300)

    saved = _saved_startup(lab, second)
    final = _observation(lab, second).final
    if boot_delay:
        assert second.lane_id in lab.worker._late_probes
        assert (saved.reached, saved.observer) == (Milestone.RUNNER_ACCEPTED, "unavailable")
        assert final == qa_lane_progress.FinalProbe(second.started_at + 300, "unfinished")
    else:
        assert second.lane_id not in lab.worker._late_probes
        assert (saved.reached, saved.observer) == (Milestone.BOOT_STARTED, "available")
        assert final == qa_lane_progress.FinalProbe(second.started_at + 300, "new-receipt")
    assert {lane.state for lane in lab.worker._lanes(first.run_id)} == {"timed-out"}


def _gapped_history(lab: Lab, row: LaneRow) -> qa_lane_progress.ObservationRecord:
    start = row.started_at
    _miss_database_poll(lab, start + 65)
    _private_poll(lab, start + 95)
    _miss_database_poll(lab, start + 125)
    _private_poll(lab, start + 155)
    record = _observation(lab, row)
    assert [gap.cause for gap in record.gaps] == ["poll-missed", "poll-missed"]
    return record


def _fail_read_once(fault: pytest.MonkeyPatch, path: Path, *, off_main: bool = False) -> list[Path]:
    read_text = Path.read_text
    failed: list[Path] = []

    def flaky(self: Path, *args: Any, **kwargs: Any) -> str:
        if self == path and not failed and (not off_main or threading.current_thread() is not threading.main_thread()):
            failed.append(self)
            raise OSError(STREAM_SECRET)
        return read_text(self, *args, **kwargs)

    fault.setattr(Path, "read_text", flaky)
    return failed


@pytest.mark.parametrize("_qa_runner_backend", ["claude-cloud", "cursor-cloud"], indirect=True)
@pytest.mark.parametrize("unreadable", [True, False])
def test_closing_probe_keeps_history_it_cannot_read(tmp_path: Path, replay_root: Path, unreadable: bool) -> None:
    lab, row, receipts = _after_checkout(tmp_path, replay_root)
    before = _gapped_history(lab, row)
    lab.storage.objects[_first_live_key(row.runner, "startup/boot.json")] = receipts["boot"]
    recorder = qa_lane_progress.ProgressRecorder(lab.run.queue.path.parent / "qa-progress")
    path = recorder.observation_path(qa_lane_progress.Attempt(row.lane_id, row.run_id, row.attempt, row.runner))
    with pytest.MonkeyPatch.context() as fault:
        failed = _fail_read_once(fault, path) if unreadable else []
        _end_lane(lab, row, row.runner, "timeout")
    assert bool(failed) == unreadable
    record = _observation(lab, row)
    assert replace(record, final=None) == before
    assert record.final == (None if unreadable else qa_lane_progress.FinalProbe(row.started_at + 300, "new-receipt"))
    assert _saved_startup(lab, row).reached == Milestone.BOOT_STARTED
    assert lab.lanes()[0][3:5] == _CLOSES["timeout"]
    assert STREAM_SECRET not in str(lab.logs)


@pytest.mark.parametrize("_qa_runner_backend", ["claude-cloud", "cursor-cloud"], indirect=True)
@pytest.mark.parametrize("unreadable", [True, False])
@pytest.mark.parametrize("boot", ["kept", "missing"])
def test_closing_probe_unknown_prior_milestone(
    tmp_path: Path, replay_root: Path, unreadable: bool, boot: str,
) -> None:
    lab, row, receipts = _after_checkout(tmp_path, replay_root)
    if boot == "kept":
        lab.storage.objects[_first_live_key(row.runner, "startup/boot.json")] = receipts["boot"]
    before = _gapped_history(lab, row)
    booted_at = _saved_startup(lab, row).observed.get(Milestone.BOOT_STARTED)
    assert (booted_at is not None) == (boot == "kept")
    recorder = qa_lane_progress.ProgressRecorder(lab.run.queue.path.parent / "qa-progress")
    path = recorder.path_for(qa_lane_progress.Attempt(row.lane_id, row.run_id, row.attempt, row.runner))
    with pytest.MonkeyPatch.context() as fault:
        failed = _fail_read_once(fault, path, off_main=True) if unreadable else []
        _end_lane(lab, row, row.runner, "timeout")
    assert bool(failed) == unreadable
    record = _observation(lab, row)
    assert replace(record, final=None) == before
    outcome = "receipt-prior-unknown" if unreadable else "no-new-receipt"
    assert record.final == qa_lane_progress.FinalProbe(row.started_at + 300, outcome)
    assert _saved_startup(lab, row).observed.get(Milestone.BOOT_STARTED) == booted_at
    assert lab.lanes()[0][3:5] == _CLOSES["timeout"]
    assert STREAM_SECRET not in str(lab.logs)


def _restart(lab: Lab) -> None:
    env = lab.worker.environ
    lab.worker = lab.new_worker()
    lab.worker.environ = env


def _at_checkpoint(
    tmp_path: Path, root: Path, *, lanes: int = 1, private: bool = True,
) -> tuple[Lab, LaneRow]:
    from tests.test_qa_cloud_checkpoints import note, png

    lab, row, receipts = _startup_lab(tmp_path, root, _backend(), private=private, lanes=lanes)
    lab.storage.objects[_first_live_key(row.runner, "startup/checkout.json")] = receipts["checkout"]
    _private_poll(lab, row.started_at + 30)
    lab.storage.objects[_first_live_key(row.runner, "s-1.json")] = note("s-1", STREAM_SECRET)
    lab.storage.objects[_first_live_key(row.runner, "s-1.png")] = png()
    _private_poll(lab, row.started_at + 60)
    if private:
        assert _saved_startup(lab, row).reached == Milestone.CHECKPOINT
    return lab, row


def _intake_calls(lab: Lab, fault: pytest.MonkeyPatch) -> list[tuple[str, str]]:
    calls: list[tuple[str, str]] = []
    for name in ("fetch", "list_objects", "list_keys"):
        method = getattr(lab.storage, name)

        def logged(key: str, *args: Any, _name: str = name, _method: Callable[..., Any] = method) -> Any:
            calls.append((_name, key))
            return _method(key, *args)

        fault.setattr(lab.storage, name, logged)
    return calls


def _fold_off(fault: pytest.MonkeyPatch) -> None:
    fault.setattr(QaWorker, "_note_intake", lambda *args, **kwargs: None)


@pytest.mark.parametrize("_qa_runner_backend", ["claude-cloud", "cursor-cloud"], indirect=True)
def test_private_intake_reads_after_checkpoint(tmp_path: Path, replay_root: Path) -> None:
    runs = {}
    for fold in (True, False):
        root = tmp_path / str(fold)
        root.mkdir()
        lab, row = _at_checkpoint(root, replay_root)
        before = _observation(lab, row)
        assert before.last_healthy_at == row.started_at + 60
        with pytest.MonkeyPatch.context() as fault:
            if not fold:
                _fold_off(fault)
            calls = _intake_calls(lab, fault)
            for offset in range(90, 211, 30):
                _private_poll(lab, row.started_at + offset)
        assert lab.lanes()[0][3] == "running"
        runs[fold] = (row.started_at, before, _observation(lab, row), calls)
    start, before, record, calls = runs[True]
    _, control_before, control, control_calls = runs[False]
    result = lane_prefix(REPO, f"run-784-{_backend()}", 1) + RESULT_NAME
    assert calls == control_calls and calls.count(("fetch", result)) == 5
    assert (record.last_healthy_at, record.gaps, record.first_gap_at) == (start + 210, (), None)
    assert record.counts == before.counts | {"listed-empty": before.counts.get("listed-empty", 0) + 5}
    assert control == control_before and control.last_healthy_at == start + 60


@pytest.mark.parametrize("_qa_runner_backend", ["claude-cloud", "cursor-cloud"], indirect=True)
def test_private_intake_failures_stay_blind(tmp_path: Path, replay_root: Path) -> None:
    lab, row = _at_checkpoint(tmp_path, replay_root)
    start = row.started_at
    beating = row.runner == "claude-cloud"
    if beating:
        lab.storage.objects[_heartbeat_key(row)] = _heartbeat_body(row, f"{int(start) + 5} started")
    valid = []
    for offset in range(90, 211, 30):
        lab.storage.fail.append(StorageError("storage down"))
        _private_poll(lab, start + offset)
        if beating:
            valid.append(_heartbeat_record(lab, row).counts.get("valid", 0))
    assert not lab.storage.fail
    record = _observation(lab, row)
    assert record.gaps == (qa_lane_progress.Gap(start + 90, "list-failed", 5, None, None),)
    assert record.last_healthy_at == start + 60
    assert valid == ([valid[0] + n for n in range(5)] if beating else [])
    assert lab.lanes()[0][3] == "running"


@pytest.mark.parametrize("_qa_runner_backend", ["claude-cloud", "cursor-cloud"], indirect=True)
@pytest.mark.parametrize("outcome,expected", [
    ("absent", "listed-empty"), ("pending", "receipt"), ("result-error", "list-failed"),
    ("bundle-error", "fetch-failed"), ("stored", None), ("cached", "listed-empty"),
])
def test_private_intake_read_classes(tmp_path: Path, replay_root: Path, outcome: str, expected: str | None) -> None:
    lab, row = _at_checkpoint(tmp_path, replay_root)
    start = row.started_at
    prefix = lane_prefix(REPO, row.run_id, row.lane_no)
    before = _observation(lab, row)
    at = start + 90
    if outcome in ("pending", "bundle-error"):
        lab.silent.clear()
        lab.unbundled.add((0, 1))
    elif outcome == "result-error":
        lab.storage.fail.append(StorageError("storage down"))
    elif outcome in ("stored", "cached"):
        lab.silent.clear()
        report = lab.report(row)
        lab.silent.add((0, 1))
        if outcome == "stored":
            folder = lane_dir(lab.root, REPO, "784", row.run_id, row.lane_no)
            folder.mkdir(parents=True)
            (folder / RESULT_NAME).write_text(json.dumps(report))
            (folder / MANIFEST_NAME).write_text(json.dumps({"mismatches": []}))
        else:
            with lab.run.queue.connect() as connection:
                connection.execute("UPDATE qa_lanes SET result = ? WHERE lane_id = ?", (json.dumps(report), row.lane_id))
            at = start + 300
    with pytest.MonkeyPatch.context() as fault:
        if outcome == "bundle-error":
            fetch = lab.storage.fetch

            def unreadable(key: str, dest: Path, cap: int) -> bool:
                if key.endswith(BUNDLE_NAME):
                    raise StorageError("storage down")
                return fetch(key, dest, cap)

            lab.unbundled.clear()
            fault.setattr(lab.storage, "fetch", unreadable)
        calls = _intake_calls(lab, fault)
        _poll_at(lab, at)
    record = _observation(lab, row)
    if expected is None:
        assert record == before
        assert ("fetch", prefix + RESULT_NAME) not in calls
        return
    if expected in ("list-failed", "fetch-failed"):
        assert record.gaps == (qa_lane_progress.Gap(at, expected, 1, None, None),)
        assert record.last_healthy_at == start + 60
    else:
        assert record.gaps == () and record.last_healthy_at == at
    assert record.counts == before.counts | {expected: before.counts.get(expected, 0) + 1}


def _checkpoint_watch(lab: Lab, row: LaneRow, at: float) -> dict[str, Any]:
    from lib.qa_stage_budget import parse_policy
    from lib.qa_stage_watch import classify, load_watch_inputs

    policy = parse_policy({"name": "experimental", "version": 1, "entries": [{
        "project": REPO, "provider": row.runner, "stage": ["CHECKPOINT", "BUNDLE"], "lane_role": row.kind,
        "stratum": "first", "shadow_seconds": 120,
    }]})
    snapshot = lab.run.queue.path.parent / "snapshot.db"
    with closing(sqlite3.connect(lab.run.queue.path)) as live, closing(sqlite3.connect(snapshot)) as frozen:
        live.backup(frozen)
        frozen.execute(
            "INSERT INTO qa_runs (run_id, repo, ticket_id, head, round, scope, runner, arm, job_id, state, started_at)"
            " VALUES (?, ?, '784', ?, 1, 'full', ?, 'primary', ?, 'running', ?)",
            (row.run_id, REPO, HEAD_A, row.runner, row.job_id, row.started_at),
        )
        frozen.commit()
    until = datetime.fromtimestamp(at, tz=timezone.utc)
    inputs = load_watch_inputs(
        project=REPO, db=snapshot, progress=lab.run.queue.path.parent / "qa-progress",
        cutoff=until, snapshot_at=until, policy=policy,
    )
    [report] = classify(inputs, stale_after=60).report()["rows"]
    return report


@pytest.mark.parametrize("_qa_runner_backend", ["claude-cloud", "cursor-cloud"], indirect=True)
@pytest.mark.parametrize("case", ["empty", "pending", "bundle-error", "failures", "no-intake"])
def test_private_stage_watch_after_checkpoint(tmp_path: Path, replay_root: Path, case: str) -> None:
    def run(fold: bool) -> tuple:
        root = tmp_path / str(fold)
        root.mkdir()
        lab, row = _at_checkpoint(root, replay_root)
        start = row.started_at
        before = _observation(lab, row)
        if row.runner == "claude-cloud":
            lab.storage.objects[_heartbeat_key(row)] = _heartbeat_body(row, f"{int(start) + 5} started")
        if case in ("pending", "bundle-error"):
            lab.silent.clear()
            lab.unbundled.add((0, 1))
        with pytest.MonkeyPatch.context() as fault:
            if not fold:
                _fold_off(fault)
            if case == "bundle-error":
                fetch = lab.storage.fetch

                def unreadable(key: str, dest: Path, cap: int) -> bool:
                    if key.endswith(BUNDLE_NAME):
                        raise StorageError("storage down")
                    return fetch(key, dest, cap)

                lab.unbundled.clear()
                fault.setattr(lab.storage, "fetch", unreadable)
            calls = _intake_calls(lab, fault)
            for offset in range(90, 211, 30):
                if case == "failures":
                    lab.storage.fail.append(StorageError("storage down"))
                _private_poll(lab, start + offset)
        assert lab.lanes()[0][3] == "running"
        with pytest.MonkeyPatch.context() as fault:
            watched = _intake_calls(lab, fault)
            report = _checkpoint_watch(lab, row, start + 210)
        assert watched == []
        return calls, report, before, _observation(lab, row), row

    calls, report, before, record, row = run(case != "no-intake")
    start = row.started_at
    if case != "no-intake":
        assert calls == run(False)[0]
    assert (report["boundary"], report["entered_at"], report["age"]) == ("CHECKPOINT", start + 60, 150)
    assert (report["budget_stage"], report["budget_seconds"]) == (
        ("CHECKPOINT>BUNDLE", 120) if case in ("empty", "pending") else (None, None)
    )
    expected = {
        "empty": ("visible", "overdue", "observed-wait-over-budget", "result"),
        "pending": ("visible", "overdue", "observed-wait-over-budget", "result"),
        "bundle-error": ("unobserved", "unobserved", "observer-gap", "bundle-unreadable"),
        "failures": ("unobserved", "unobserved", "observer-gap", "result-unreadable"),
        "no-intake": ("unobserved", "unobserved", "stale-reads", "no-read"),
    }[case]
    assert (report["visibility"], report["status"], report["reason"], report["checked"]) == expected
    if case in ("empty", "pending"):
        kind = "listed-empty" if case == "empty" else "receipt"
        assert report["observed_age"] == 150
        assert record.counts == before.counts | {kind: before.counts.get(kind, 0) + 5}
    elif case == "no-intake":
        assert record == before
    assert not [leak for leak in (row.lane_id, "run-784", "storage down") if leak in json.dumps(report)]


def _unreadable_result(lab: Lab, row: LaneRow, fault: pytest.MonkeyPatch) -> None:
    fetch = lab.storage.fetch
    key = lane_prefix(REPO, row.run_id, row.lane_no) + RESULT_NAME

    def refuse(name: str, dest: Path, cap: int) -> bool:
        if name == key:
            raise StorageError("storage down")
        return fetch(name, dest, cap)

    fault.setattr(lab.storage, "fetch", refuse)


def _clock(lab: Lab, row: LaneRow, at: float, record: qa_lane_progress.ObservationRecord | None = None) -> Any:
    from lib import qa_stage_clock

    record = _observation(lab, row) if record is None else record
    return qa_stage_clock.stage_clock(_saved_startup(lab, row), record, project=REPO, cutoff=at, stale_after=60)


@pytest.mark.parametrize("_qa_runner_backend", ["claude-cloud", "cursor-cloud"], indirect=True)
@pytest.mark.parametrize("case", ["empty", "pending", "bundle", "ended", "wrong-commit", "control"])
def test_private_intake_recovery_through_restart(
    tmp_path: Path, replay_root: Path, case: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    lab, row = _at_checkpoint(tmp_path, replay_root, lanes=2)
    _, sibling = lab.worker._lanes(row.run_id)
    start = row.started_at
    with pytest.MonkeyPatch.context() as fault:
        if case == "control":
            _fold_off(fault)
        with pytest.MonkeyPatch.context() as outage:
            _unreadable_result(lab, row, outage)
            for offset in (90, 120):
                _private_poll(lab, start + offset)
        _restart(lab)
        if case == "pending":
            lab.silent.discard((0, 1))
            lab.unbundled.add((0, 1))
        elif case == "wrong-commit":
            lab.silent.discard((0, 1))
            lab.broken[(0, 1)] = lambda result: result.update(commit="0" * 40)
        for offset in range(150, 211, 30):
            if offset == 180 and case == "bundle":
                lab.silent.discard((0, 1))
            _private_poll(lab, start + offset)
    record = _observation(lab, row)
    assert _saved_startup(lab, row).observed[Milestone.CHECKPOINT] == start + 60
    other = _observation(lab, sibling)
    assert other.gaps == () and other.first_gap_at is None and "list-failed" not in other.counts
    if case == "control":
        assert (record.gaps, record.last_healthy_at) == ((), start + 60)
        clock = _clock(lab, row, start + 210)
        assert (clock.state, clock.visibility, clock.blind, clock.uncertain) == ("waiting", "unobserved", 150, ("stale",))
        return
    closer = "receipt" if case in ("pending", "wrong-commit") else "listed-empty"
    assert record.gaps == (qa_lane_progress.Gap(start + 90, "list-failed", 2, start + 150, closer),)
    if case == "bundle":
        clock = _clock(lab, row, start + 210)
        assert (clock.state, clock.boundary, clock.entered_at) == ("handed-over", Milestone.BUNDLE, start + 180)
        return
    if case == "wrong-commit":
        retry = next(lane for lane in lab.worker._lanes(row.run_id) if lane.slice == row.slice and lane.attempt == 2)
        fresh = _observation(lab, retry)
        assert fresh.gaps == () and fresh.first_gap_at is None and "list-failed" not in fresh.counts
        return
    if case == "ended":
        monkeypatch.setattr(lab.fakes[row.runner], "provider_state", lambda agent_id: ("finished", start + 240), raising=False)
        _private_poll(lab, start + 300)
        clock = _clock(lab, row, start + 300)
        assert (clock.state, clock.boundary, clock.entered_at) == ("ended", Milestone.CHECKPOINT, start + 60)
        return
    assert record.last_healthy_at == start + 210
    clock = _clock(lab, row, start + 210)
    assert (clock.state, clock.boundary, clock.entered_at) == ("waiting", Milestone.CHECKPOINT, start + 60)
    assert (clock.waiting, clock.blind, clock.observed, clock.visibility) == (150, 60, 90, "recovered")
    if case == "pending":
        assert record.counts["receipt"] >= 3
        return
    legacy = _clock(lab, row, start + 210, replace(record, first_gap_at="unknown:not-recorded"))
    assert (legacy.visibility, legacy.uncertain) == ("unknown", ("missing",))


@pytest.mark.parametrize("_qa_runner_backend", ["claude-cloud", "cursor-cloud"], indirect=True)
@pytest.mark.parametrize("case", ["normal", "deadline", "timeout", "refused"])
def test_private_intake_decisions_unchanged_when_diagnostic_fails(
    tmp_path: Path, replay_root: Path, case: str,
) -> None:
    def broken(*args: object) -> None:
        raise OSError(STREAM_SECRET)

    def run(arm: str, fold: bool) -> tuple:
        root = tmp_path / f"{arm}-{fold}"
        root.mkdir()
        lab, row = _at_checkpoint(root, replay_root, private=arm != "full")
        start = row.started_at
        with pytest.MonkeyPatch.context() as fault:
            if not fold:
                _fold_off(fault)
            if arm == "raising":
                fault.setattr(qa_lane_progress.ProgressRecorder, "fold_observation", broken)
            calls = _intake_calls(lab, fault)
            _private_poll(lab, start + 90)
            if case == "normal":
                lab.silent.clear()
                lab.unbundled.add((0, 1))
                _private_poll(lab, start + 120)
                lab.unbundled.clear()
                del lab.storage.objects[lane_prefix(REPO, row.run_id, row.lane_no) + RESULT_NAME]
                _private_poll(lab, start + 150)
            elif case == "deadline":
                lab.silent.clear()
                lab.unbundled.add((0, 1))
                _private_poll(lab, start + 240)
                _private_poll(lab, start + 300)
                _private_poll(lab, start + 330)
            elif case == "timeout":
                _private_poll(lab, start + 300)
            else:
                lab.silent.clear()
                lab.broken[(0, 1)] = lambda result: result.update(commit="0" * 40)
                for offset in (120, 150, 180):
                    _private_poll(lab, start + offset)
        lanes = lab.run.rows(
            "SELECT state, reason, result, finished_at - ?, attempt FROM qa_lanes ORDER BY slice, attempt", start,
        )
        events = [
            (event, detail.replace(row.lane_id, "<lane>")) for event, detail in
            lab.run.rows("SELECT event, detail FROM job_events WHERE event LIKE 'qa-deadline-%' ORDER BY id")
        ]
        assert lab.posted, lanes
        assert ("qa progress: OSError" in lab.logs) == (arm == "raising" and fold)
        assert STREAM_SECRET not in str(lab.logs)
        assert (root / "qa-progress" / "observation").exists() == (arm != "full")
        if arm == "fold":
            assert (_observation(lab, row).last_healthy_at > start + 60) == fold
        return calls, lanes, lab.header()["result"], events

    for arm in ("fold", "raising", "full"):
        assert run(arm, True) == run(arm, False)


@pytest.mark.parametrize("_qa_runner_backend", ["claude-cloud", "cursor-cloud"], indirect=True)
@pytest.mark.parametrize("writer", ["missed-poll", "progress-poll"])
def test_concurrent_observation_writers_stay_chronological(
    tmp_path: Path, replay_root: Path, writer: str,
) -> None:
    if writer == "missed-poll":
        lab, row = _at_checkpoint(tmp_path, replay_root, lanes=2)
        intake = qa_lane_progress.ReadTally(listed=True)
    else:
        lab, row, _ = _after_checkout(tmp_path, replay_root)
        intake = qa_lane_progress.ReadTally(listed=True, receipts=1)
    save = QaWorker._save_observation
    raced: list[float] = []

    def locked(connection: sqlite3.Connection) -> None:
        raise sqlite3.OperationalError("database is locked")

    def interleaved(worker: QaWorker, lane: LaneRow, write: Callable[..., object]) -> None:
        if not raced and lane.lane_id == row.lane_id:
            lab.run.now[0] += 0.02
            raced.append(lab.run.now[0])
            worker._note_intake(row, intake, verified=writer == "progress-poll")
        save(worker, lane, write)

    start = row.started_at
    if writer == "missed-poll":
        _restart(lab)
    _poll_at(lab, start + (90 if writer == "missed-poll" else 64))
    with pytest.MonkeyPatch.context() as race:
        if writer == "missed-poll":
            race.setattr(telemetry, "ensure_table", locked)
        race.setattr(QaWorker, "_save_observation", interleaved)
        lab.worker.stream_activity()
    assert raced
    record = _observation(lab, row)
    if writer == "missed-poll":
        assert record.gaps == (qa_lane_progress.Gap(raced[0], "poll-missed", 1, None, None),)
        for offset in (120, 150, 180):
            _private_poll(lab, start + offset)
        record = _observation(lab, row)
        assert record.gaps == (qa_lane_progress.Gap(raced[0], "poll-missed", 1, start + 120, "listed-empty"),)
        assert record.last_healthy_at == start + 180
        at = start + 180
    else:
        assert record.gaps == () and record.last_healthy_at == raced[0]
        at = raced[0]
    assert "contradictory" not in _clock(lab, row, at).uncertain


def _put_progress(lab: Lab, runner: str, receipts: dict[str, bytes], artifact: str) -> Milestone:
    from tests.test_qa_cloud_checkpoints import note, png

    if artifact == "receipt":
        lab.storage.objects[_first_live_key(runner, "startup/doctor-passed.json")] = receipts["doctor-passed"]
        return Milestone.DOCTOR_PASSED
    lab.storage.objects[_first_live_key(runner, "s-1.png")] = png()
    if artifact == "complete":
        lab.storage.objects[_first_live_key(runner, "s-1.json")] = note("s-1", "visible")
    return Milestone.CHECKPOINT


def _assert_checkout_timeout(lab: Lab, row: LaneRow) -> None:
    diagnosis = diagnose(_saved_startup(lab, row))
    assert diagnosis.stage == "checkout-without-boot"
    db = lab.run.queue.path
    until = datetime.fromtimestamp(row.started_at + 421, timezone.utc)
    report = build_diagnosis(
        load_observations_from_db(db, repo=REPO, until=until), load_progress(db.parent / "qa-progress"),
        repo=REPO, since=datetime.fromtimestamp(row.started_at - 1, timezone.utc), until=until,
    )
    summary = report.runners[row.runner]
    assert summary.stage_counts == {diagnosis.stage: 1}
    assert summary.stage_lost_seconds == {diagnosis.stage: 300}
    first = summary.time_to_first_evidence
    assert (first.total_attempts, first.sample_size, first.unknown_counts) == (1, 0, {"unknown:not-reached": 1})
    for name, value in diagnosis.intervals.items():
        sample = summary.intervals[name]
        assert sample.total_attempts == 1
        if isinstance(value, float):
            assert (sample.sample_size, sample.total_seconds) == (1, value)
        else:
            assert (sample.sample_size, sample.unknown_counts) == (0, {value: 1})
    output = json.dumps([report_to_dict(report), lab.logs])
    for private in (STREAM_SECRET, row.lane_id, row.agent_id, _first_live_key(row.runner, "")):
        assert private not in output


@pytest.mark.parametrize("_qa_runner_backend", ["claude-cloud", "cursor-cloud"], indirect=True)
@pytest.mark.parametrize("private", [True, False], ids=["private", "full"])
@pytest.mark.parametrize("restart", [False, True], ids=["continuous", "restart"])
@pytest.mark.parametrize("artifact", ["partial", "complete", "receipt"])
def test_progress_first_visible_after_close_stays_out_of_window(
    tmp_path: Path, replay_root: Path, private: bool, restart: bool, artifact: str,
) -> None:
    runner = _backend()
    lab, row, receipts = _startup_lab(tmp_path, replay_root, runner, private)
    with lab.run.queue.connect() as connection:
        connection.execute(
            "INSERT INTO qa_runs (run_id, repo, ticket_id, head, round, scope, runner, arm, job_id, state, started_at)"
            " VALUES (?, ?, '784', ?, 1, 'full', ?, 'primary', ?, 'running', ?)",
            (row.run_id, REPO, HEAD_A, runner, row.job_id, row.started_at),
        )
    checkout = _first_live_key(runner, "startup/checkout.json")
    lab.storage.objects[checkout] = receipts["checkout"]
    lab.worker.stream_activity()
    del lab.storage.objects[checkout]
    _end_lane(lab, row, runner, "timeout")
    before = _saved_startup(lab, row)
    assert before.observed[Milestone.CHECKOUT_DONE] == row.started_at + 30
    assert lab.lanes()[0][3:5] == _CLOSES["timeout"]
    recorder = qa_lane_progress.ProgressRecorder(lab.run.queue.path.parent / "qa-progress")
    main = recorder.path_for(before.attempt)
    original = main.read_bytes()
    lab.run.now[0] = row.started_at + 315
    milestone = _put_progress(lab, runner, receipts, artifact)
    if restart:
        _restart(lab)
    lab.run.now[0] = row.started_at + 360
    lab.worker.stream_activity()
    saved = _saved_startup(lab, row)
    assert saved.observed == before.observed
    assert saved.reached == before.reached
    _assert_checkout_timeout(lab, row)
    assert recorder.load_late(before.attempt) == {
        milestone: qa_lane_progress.LateObservation(row.started_at + 360, "unrecorded" if restart else "absent"),
    }
    late = main.parent / "late" / main.name
    first = late.read_bytes()
    for value in (STREAM_SECRET, row.lane_id, row.agent_id, _first_live_key(runner, "")):
        assert value.encode() not in first
    if private:
        _assert_private_startup(lab, runner, replay_root)
    elif artifact != "receipt":
        kinds = {record["kind"] for record in stream_records(replay_root, lab)}
        assert "browser" in kinds and ("scenario" in kinds) == (artifact == "complete")
    lab.run.now[0] = row.started_at + 420
    lab.worker.stream_activity()
    assert main.read_bytes() == original and late.read_bytes() == first


@pytest.mark.parametrize("_qa_runner_backend", ["claude-cloud", "cursor-cloud"], indirect=True)
@pytest.mark.parametrize("private", [True, False], ids=["private", "full"])
@pytest.mark.parametrize("closing", ["incomplete", "failed"])
def test_delayed_listing_after_close_is_late(
    tmp_path: Path, replay_root: Path, private: bool, closing: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    runner = _backend()
    lab, row, receipts = _startup_lab(tmp_path, replay_root, runner, private)
    lab.worker.stream_activity()
    _put_progress(lab, runner, receipts, "receipt")

    def broken(prefix: str) -> list[str]:
        raise StorageError(STREAM_SECRET)

    with monkeypatch.context() as transport:
        if closing == "incomplete":
            _end_with_hanging_listing(lab, row, "timeout", transport, release_delay=15)
        else:
            transport.setattr(lab.storage, "list_keys", broken)
            _end_lane(lab, row, runner, "timeout")
    for probe in lab.worker._late_probes.values():
        probe.future.result(2)
    before = _saved_startup(lab, row)
    assert diagnose(before).stage == "accepted-observer-unavailable"
    lab.run.now[0] = row.started_at + 360
    lab.worker.stream_activity()
    assert _saved_startup(lab, row) == before
    recorder = qa_lane_progress.ProgressRecorder(lab.run.queue.path.parent / "qa-progress")
    seen = 315 if closing == "incomplete" else 360
    assert recorder.load_late(before.attempt) == {
        Milestone.DOCTOR_PASSED: qa_lane_progress.LateObservation(row.started_at + seen, closing),
    }
    assert STREAM_SECRET not in str(lab.logs)


@pytest.mark.parametrize("_qa_runner_backend", ["claude-cloud", "cursor-cloud"], indirect=True)
@pytest.mark.parametrize("private", [True, False], ids=["private", "full"])
def test_mixed_listing_credits_only_proven_progress(
    tmp_path: Path, replay_root: Path, private: bool, monkeypatch: pytest.MonkeyPatch,
) -> None:
    runner = _backend()
    lab, row, receipts = _startup_lab(tmp_path, replay_root, runner, private)
    lab.worker.stream_activity()
    ready = _first_live_key(runner, "startup/ready.json")
    lab.storage.objects[ready] = receipts["ready"]
    fetch = lab.storage.fetch

    def unavailable(key: str, dest: Path, cap: int) -> bool:
        return False if key == ready else fetch(key, dest, cap)

    with monkeypatch.context() as transport:
        transport.setattr(lab.storage, "fetch", unavailable)
        _end_lane(lab, row, runner, "timeout")
    assert _saved_startup(lab, row).reached == Milestone.RUNNER_ACCEPTED
    lab.run.now[0] = row.started_at + 315
    _put_progress(lab, runner, receipts, "complete")
    lab.run.now[0] = row.started_at + 360
    listings = len(lab.storage.listed)
    lab.worker.stream_activity()
    assert len(lab.storage.listed) == listings + 1
    saved = _saved_startup(lab, row)
    assert saved.reached == Milestone.APP_READY
    assert saved.observed[Milestone.APP_READY] == row.started_at + 300
    recorder = qa_lane_progress.ProgressRecorder(lab.run.queue.path.parent / "qa-progress")
    assert recorder.load_late(saved.attempt) == {
        Milestone.CHECKPOINT: qa_lane_progress.LateObservation(row.started_at + 360, "absent"),
    }


def _timeout_during_fetch(lab: Lab, row: LaneRow, monkeypatch: pytest.MonkeyPatch) -> None:
    from lib import qa_cloud

    held = []
    release = threading.Event()
    fetch = lab.storage.fetch
    joins = []
    join = threading.Thread.join

    def hold(key: str, dest: Path, cap: int) -> bool:
        if key.endswith("/ready.json"):
            held.append(threading.current_thread())
            release.wait(5)
        return fetch(key, dest, cap)

    def timed_join(thread: threading.Thread, timeout: float | None = None) -> None:
        joins.append((thread, timeout))
        join(thread, timeout)

    with monkeypatch.context() as transport:
        transport.setattr(qa_cloud, "TELEMETRY_FINISH_TIMEOUT", 0.05)
        transport.setattr(threading.Thread, "join", timed_join)
        transport.setattr(lab.storage, "fetch", hold)
        try:
            began = time.monotonic()
            _end_lane(lab, row, row.runner, "timeout")
            assert time.monotonic() - began < 1
            [timeout] = [duration for thread, duration in joins if thread in held]
            assert 0 < timeout <= 0.05
            assert lab.fakes[row.runner].stopped == [lab.agent_id(1)]
            lab.run.now[0] = row.started_at + 315
        finally:
            release.set()
    for probe in lab.worker._late_probes.values():
        probe.future.result(2)


@pytest.mark.parametrize("_qa_runner_backend", ["claude-cloud", "cursor-cloud"], indirect=True)
@pytest.mark.parametrize("private", [True, False], ids=["private", "full"])
def test_delayed_fetch_after_close_is_proven_in_window(
    tmp_path: Path, replay_root: Path, private: bool, monkeypatch: pytest.MonkeyPatch,
) -> None:
    runner = _backend()
    lab, row, receipts = _startup_lab(tmp_path, replay_root, runner, private)
    lab.storage.objects[_first_live_key(runner, "startup/boot.json")] = receipts["boot"]
    lab.worker.stream_activity()
    lab.storage.objects[_first_live_key(runner, "startup/ready.json")] = receipts["ready"]
    _timeout_during_fetch(lab, row, monkeypatch)
    assert _saved_startup(lab, row).reached == Milestone.BOOT_STARTED
    lab.run.now[0] = row.started_at + 360
    lab.worker.stream_activity()
    saved = _saved_startup(lab, row)
    assert saved.observed[Milestone.APP_READY] == row.started_at + 300
    assert diagnose(saved).intervals["boot"] == 270
    assert not qa_lane_progress.ProgressRecorder(lab.run.queue.path.parent / "qa-progress").load_late(saved.attempt)


@pytest.mark.parametrize("_qa_runner_backend", ["claude-cloud", "cursor-cloud"], indirect=True)
@pytest.mark.parametrize("private", [True, False], ids=["private", "full"])
@pytest.mark.parametrize("artifact", ["partial", "complete", "receipt"])
def test_late_evidence_leaves_close_path_untouched(
    tmp_path: Path, replay_root: Path, private: bool, artifact: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    runner = _backend()
    results = []
    for case in ("baseline", artifact):
        root = replay_root / case
        (root / "qa").mkdir(parents=True)
        root.chmod(0o755)
        (root / "qa").chmod(0o750)
        lab, row, receipts = _startup_lab(tmp_path / case, root, runner, private)
        lab.worker.stream_activity()
        lab.storage.objects[_first_live_key(runner, "startup/ready.json")] = receipts["ready"]
        _timeout_during_fetch(lab, row, monkeypatch)
        if case != "baseline":
            milestone = _put_progress(lab, runner, receipts, case)
        lab.run.now[0] = row.started_at + 360
        lab.worker.stream_activity()
        lab.tick()
        [closed] = lab.worker._lanes(row.run_id)
        assert closed.finished_at == row.started_at + 300 and closed.result is None
        assert lab.lanes() == [(0, "head", 1, *_CLOSES["timeout"], runner)]
        assert lab.fakes[runner].stopped == [lab.agent_id(1)]
        assert len(lab.launched()) == 1 and lab.header()["result"] == "BLOCKED"
        launches = [replace(lane, lane_id="", brief="") for lane in lab.launched()]
        results.append((lab.lanes(), launches, lab.fakes[runner].stopped, lab.header()["result"]))
        saved = _saved_startup(lab, row)
        assert saved.reached == Milestone.APP_READY
        assert saved.observed[Milestone.APP_READY] == closed.finished_at
        if case != "baseline":
            recorder = qa_lane_progress.ProgressRecorder(lab.run.queue.path.parent / "qa-progress")
            assert recorder.load_late(saved.attempt) == {
                milestone: qa_lane_progress.LateObservation(row.started_at + 360, "absent"),
            }
    assert results[0] == results[1]


def _end_at(lab: Lab, row: LaneRow, runner: str, end: str, at: float) -> None:
    if end == "timeout":
        _poll_at(lab, row.started_at + 300)
    else:
        lab.run.now[0] = row.started_at + at
        lab.fakes[runner].end(lab.agent_id(1))
        lab.worker.tick()


@pytest.mark.parametrize("_qa_runner_backend", ["claude-cloud", "cursor-cloud"], indirect=True)
@pytest.mark.parametrize("private", [True, False], ids=["private", "full"])
@pytest.mark.parametrize("end", ["timeout", "ended"])
def test_final_observation_keeps_validated_boundary_at_deadline(
    tmp_path: Path, replay_root: Path, private: bool, end: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from lib import qa_cloud

    runner = _backend()
    lab, row, receipts = _startup_lab(tmp_path, replay_root, runner, private)
    lab.worker.stream_activity()
    _restart(lab)
    for phase in ("checkout-start", "checkout"):
        lab.storage.objects[_first_live_key(runner, f"startup/{phase}.json")] = receipts[phase]
    held = threading.Event()
    release = threading.Event()
    fetch = lab.storage.fetch

    def hold(key: str, dest: Path, cap: int) -> bool:
        if key.endswith("/checkout.json"):
            held.set()
            release.wait(5)
        return fetch(key, dest, cap)

    class DeadlineAtHold(threading.Thread):
        def join(self, timeout: float | None = None) -> None:
            if self.name.endswith("(probe)"):
                held.wait(5)
                timeout = 0
            super().join(timeout)

    monkeypatch.setattr(qa_cloud.threading, "Thread", DeadlineAtHold)
    monkeypatch.setattr(qa_cloud, "TELEMETRY_FINISH_TIMEOUT", 30)
    monkeypatch.setattr(lab.storage, "fetch", hold)
    try:
        _end_at(lab, row, runner, end, 45)
    finally:
        release.set()
    assert held.is_set()
    saved = _saved_startup(lab, row)
    assert (diagnose(saved).stage, saved.observer) == ("checkout-in-progress", "unavailable")
    assert any("stalled at checkout-in-progress;" in line for line in lab.logs)
    assert lab.lanes()[0][3:5] == _CLOSES[end]


@pytest.mark.parametrize("_qa_runner_backend", ["claude-cloud", "cursor-cloud"], indirect=True)
@pytest.mark.parametrize("end", ["timeout", "ended"])
def test_late_private_probe_keeps_its_observation_time(
    tmp_path: Path, replay_root: Path, end: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from lib import qa_cloud

    runner = _backend()
    lab, row, receipts = _startup_lab(tmp_path, replay_root, runner, True)
    lab.run.now[0] = row.started_at + 30
    lab.storage.objects[_first_live_key(runner, "startup/boot.json")] = receipts["boot"]
    lab.worker.stream_activity()
    _restart(lab)
    lab.storage.objects[_first_live_key(runner, "startup/ready.json")] = receipts["ready"]
    release = threading.Event()
    fetch = lab.storage.fetch

    def hold(key: str, dest: Path, cap: int) -> bool:
        if key.endswith("/ready.json"):
            release.wait(5)
        return fetch(key, dest, cap)

    monkeypatch.setattr(qa_cloud, "TELEMETRY_FINISH_TIMEOUT", 0.05)
    monkeypatch.setattr(lab.storage, "fetch", hold)
    try:
        _end_at(lab, row, runner, end, 45)
        closed_at = lab.run.now[0]
        late = lab.worker._late_probes[row.lane_id]
        lab.run.now[0] = closed_at + 1
    finally:
        release.set()
    assert Milestone.APP_READY in late.future.result(2)[0]

    def broken(key: str, dest: Path, cap: int) -> bool:
        raise StorageError("503")

    monkeypatch.setattr(lab.storage, "fetch", broken)
    lab.run.now[0] = closed_at + 60
    lab.worker.stream_activity()
    saved = _saved_startup(lab, row)
    assert saved.reached == Milestone.APP_READY
    assert diagnose(saved).intervals["boot"] == closed_at - (row.started_at + 30)


@pytest.mark.parametrize("_qa_runner_backend", ["claude-cloud", "cursor-cloud"], indirect=True)
@pytest.mark.parametrize("private", [True, False], ids=["private", "full"])
@pytest.mark.parametrize("end", ["timeout", "ended"])
@pytest.mark.parametrize("live_boot", [False, True], ids=["boot-at-close", "boot-live"])
def test_startup_read_after_close_excludes_post_close_delay(
    tmp_path: Path, replay_root: Path, private: bool, end: str, live_boot: bool, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from lib import qa_cloud

    runner = _backend()
    lab, row, receipts = _startup_lab(tmp_path, replay_root, runner, private)
    if live_boot:
        lab.run.now[0] = row.started_at + 30
        lab.storage.objects[_first_live_key(runner, "startup/boot.json")] = receipts["boot"]
    lab.worker.stream_activity()
    _restart(lab)
    for phase in ("boot", "ready"):
        lab.storage.objects[_first_live_key(runner, f"startup/{phase}.json")] = receipts[phase]
    release = threading.Event()
    fetch = lab.storage.fetch

    def hold(key: str, dest: Path, cap: int) -> bool:
        if key.endswith("/ready.json"):
            release.wait(5)
        return fetch(key, dest, cap)

    monkeypatch.setattr(qa_cloud, "TELEMETRY_FINISH_TIMEOUT", 0.05)
    monkeypatch.setattr(lab.storage, "fetch", hold)
    try:
        _end_at(lab, row, runner, end, 45)
        closed_at = lab.run.now[0]
        assert lab.lanes()[0][3:5] == _CLOSES[end]
        lab.run.now[0] = closed_at + 1
    finally:
        release.set()
    monkeypatch.setattr(lab.storage, "fetch", fetch)
    for probe in lab.worker._late_probes.values():
        probe.future.result(2)
    lab.run.now[0] = closed_at + 60
    lab.worker.stream_activity()

    saved = _saved_startup(lab, row)
    assert saved.reached == Milestone.APP_READY
    assert saved.observed[Milestone.APP_READY] == closed_at
    boot = diagnose(saved).intervals["boot"]
    assert boot == (closed_at - (row.started_at + 30) if live_boot else "unknown:implied")


@pytest.mark.parametrize("_qa_runner_backend", ["claude-cloud", "cursor-cloud"], indirect=True)
@pytest.mark.parametrize("private", [True, False], ids=["private", "full"])
@pytest.mark.parametrize("end,at", [("timeout", 300), ("ended", 45)])
def test_startup_read_spanning_close_is_stamped_at_closure(
    tmp_path: Path, replay_root: Path, private: bool, end: str, at: float, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from lib import qa_cloud

    runner = _backend()
    lab, row, receipts = _startup_lab(tmp_path, replay_root, runner, private)
    closes = row.started_at + at
    _poll_at(lab, closes - 15)
    for phase in ("boot", "ready"):
        lab.storage.objects[_first_live_key(runner, f"startup/{phase}.json")] = receipts[phase]
    held = threading.Event()
    release = threading.Event()
    fetch = lab.storage.fetch

    def hold(key: str, dest: Path, cap: int) -> bool:
        if key.endswith("/ready.json"):
            held.set()
            release.wait(5)
        return fetch(key, dest, cap)

    monkeypatch.setattr(qa_cloud, "TELEMETRY_FINISH_TIMEOUT", 0.05)
    monkeypatch.setattr(lab.storage, "fetch", hold)
    lab.run.now[0] = closes - 1
    poll = threading.Thread(target=lab.worker.stream_activity)
    try:
        poll.start()
        assert held.wait(5)
        _end_at(lab, row, runner, end, at)
        assert lab.run.now[0] == closes and lab.lanes()[0][3:5] == _CLOSES[end]
        lab.run.now[0] = closes + 3
    finally:
        release.set()
        poll.join(5)
    lab.run.now[0] = closes + 15
    lab.worker.stream_activity()

    saved = _saved_startup(lab, row)
    assert saved.reached >= Milestone.APP_READY
    assert saved.observed[Milestone.APP_READY] == closes
    assert diagnose(saved).intervals["boot"] == "unknown:implied"


class _ContendedLock:
    def __init__(self, lock: threading.Lock, on_contended: Callable[[], None]) -> None:
        self.lock = lock
        self.on_contended = on_contended
        self.owner: threading.Thread | None = None
        self.contended = False

    def __enter__(self) -> None:
        if not self.lock.acquire(blocking=False):
            if threading.current_thread() is threading.main_thread():
                self.contended = True
                self.on_contended()
            assert self.lock.acquire(timeout=5)
        self.owner = threading.current_thread()

    def __exit__(self, *_: object) -> None:
        self.owner = None
        self.lock.release()


@pytest.mark.parametrize("_qa_runner_backend", ["claude-cloud", "cursor-cloud"], indirect=True)
@pytest.mark.parametrize("private", [True, False], ids=["private", "full"])
@pytest.mark.parametrize("end,at", [("timeout", 300), ("ended", 45)])
@pytest.mark.parametrize("delay", [0.0, 0.25], ids=["zero-delay", "lock-wait"])
def test_startup_ready_polled_before_closure_stays_inside_lane_lifetime(
    tmp_path: Path, replay_root: Path, private: bool, end: str, at: float, delay: float,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runner = _backend()
    lab, row, receipts = _startup_lab(tmp_path, replay_root, runner, private)
    closes = row.started_at + at
    lab.run.now[0] = row.started_at + 30
    lab.storage.objects[_first_live_key(runner, "startup/boot.json")] = receipts["boot"]
    lab.worker.stream_activity()
    activity_before = _saved_startup(lab, row).observed.get(Milestone.FIRST_ACTIVITY)
    _restart(lab)
    _poll_at(lab, closes - 15)
    lab.storage.objects[_first_live_key(runner, "startup/ready.json")] = receipts["ready"]

    poll = threading.Thread(target=lab.worker.stream_activity)
    paused = threading.Event()
    release = threading.Event()
    closed_at = lab.worker._closed_at

    def pause(found: LaneRow) -> float | None:
        if threading.current_thread() is poll and not paused.is_set():
            paused.set()
            assert release.wait(5)
        return closed_at(found)

    def contended() -> None:
        lab.run.now[0] += delay
        release.set()

    lock = _ContendedLock(lab.worker._closing_lock, contended)
    monkeypatch.setattr(lab.worker, "_closing_lock", lock)
    monkeypatch.setattr(lab.worker, "_closed_at", pause)

    def unlocked(read: Callable[..., Any]) -> Callable[..., Any]:
        def checked(*args: Any) -> Any:
            assert lock.owner is not threading.current_thread()
            return read(*args)
        return checked

    monkeypatch.setattr(lab.storage, "list_keys", unlocked(lab.storage.list_keys))
    monkeypatch.setattr(lab.storage, "fetch", unlocked(lab.storage.fetch))
    if (activity := getattr(lab.fakes[runner], "activity", None)) is not None:
        monkeypatch.setattr(lab.fakes[runner], "activity", unlocked(activity))

    lab.run.now[0] = closes - 1
    try:
        poll.start()
        assert paused.wait(5)
        began = time.monotonic()
        _end_at(lab, row, runner, end, at)
        assert time.monotonic() - began < 5
    finally:
        release.set()
        poll.join(5)
    assert not poll.is_alive() and lock.contended

    [closed] = lab.worker._lanes(row.run_id)
    saved = _saved_startup(lab, row)
    assert saved.observed[Milestone.APP_READY] <= closed.finished_at
    assert (closed.started_at, closed.finished_at) == (row.started_at, closes + delay)
    assert lab.lanes()[0][2:5] == (1, *_CLOSES[end]) and len(lab.launched()) == 1
    assert lab.header()["result"] == "BLOCKED"
    assert saved.observed.get(Milestone.FIRST_ACTIVITY) == activity_before
    boot = saved.observed[Milestone.APP_READY] - saved.observed[Milestone.BOOT_STARTED]
    assert diagnose(saved).intervals["boot"] == boot == at - 30 + delay


@pytest.mark.parametrize("_qa_runner_backend", ["cursor-cloud"], indirect=True)
@pytest.mark.parametrize("end", ["timeout", "ended"])
def test_replayed_checkpoint_after_close_leaves_activity_interval_unknown(
    tmp_path: Path, replay_root: Path, end: str,
) -> None:
    from tests.test_qa_cloud_checkpoints import note

    lab, row, receipts = _startup_lab(tmp_path, replay_root, "cursor-cloud", False)
    lab.worker.stream_activity()
    _restart(lab)
    lab.storage.objects[_first_live_key(row.runner, "startup/doctor-passed.json")] = receipts["doctor-passed"]
    lab.storage.objects[_first_live_key(row.runner, "s-1.json")] = note("s-1", "visible")
    _end_at(lab, row, row.runner, end, 45)
    assert lab.lanes()[0][3:5] == _CLOSES[end]
    lab.run.now[0] += 60
    lab.worker.stream_activity()
    saved = _saved_startup(lab, row)
    assert saved.reached == Milestone.CHECKPOINT
    assert saved.observed[Milestone.CHECKPOINT] == lab.run.now[0] - 60
    assert diagnose(saved).intervals["activity→checkpoint"] == "unknown:implied"
    assert [r["id"] for r in stream_records(replay_root, lab) if r.get("kind") == "scenario"] == ["s-1"]


@pytest.mark.parametrize("_qa_runner_backend", ["fake"], indirect=True)
@pytest.mark.parametrize("private", [True, False])
def test_startup_ready_at_timeout(tmp_path: Path, replay_root: Path, private: bool) -> None:
    lab, row, receipts = _startup_lab(tmp_path, replay_root, "claude-cloud", private)
    lab.worker.stream_activity()
    lab.storage.objects[_first_live_key(row.runner, "startup/ready.json")] = receipts["ready"]
    _poll_at(lab, row.started_at + 300)
    assert diagnose(_saved_startup(lab, row)).stage == "ready-without-doctor"
    assert lab.header()["result"] == "BLOCKED"


def _sweep_startup_run(lab: Lab, row: LaneRow) -> None:
    with lab.run.queue.connect() as connection:
        connection.execute(
            "INSERT INTO qa_runs (run_id, repo, ticket_id, head, round, scope, runner, arm, job_id, state, started_at)"
            " VALUES (?, ?, '784', ?, 1, 'full', ?, 'primary', ?, 'reported', ?)",
            (row.run_id, REPO.lower(), HEAD_A, row.runner, row.job_id, row.started_at),
        )
    ticket_state(lab, "784", "merged")
    assert run_objects(lab, row.run_id)
    lab.worker.sweep_bucket()
    assert not run_objects(lab, row.run_id)
    assert bucket_deleted(lab) == {row.run_id: True}


@pytest.mark.parametrize("_qa_runner_backend", ["fake"], indirect=True)
@pytest.mark.parametrize("private", [True, False], ids=["private", "full"])
def test_startup_facts_survive_timeout_sweep_and_restart(
    tmp_path: Path, replay_root: Path, private: bool, monkeypatch: pytest.MonkeyPatch,
) -> None:
    lab, row, receipts = _startup_lab(tmp_path, replay_root, "claude-cloud", private)
    assert _saved_startup(lab, row).startup_offer == "requested"
    lab.storage.objects[_first_live_key(row.runner, "startup/boot.json")] = receipts["boot"]
    lab.worker.stream_activity()
    lab.storage.objects[_first_live_key(row.runner, "startup/ready.json")] = receipts["ready"]
    lab.storage.objects[_heartbeat_key(row)] = _heartbeat_body(row, f"{int(row.started_at) + 5} started")
    deadline = row.started_at + 300
    _poll_at(lab, deadline)
    assert lab.lanes()[0][3:5] == _CLOSES["timeout"]
    before = _saved_startup(lab, row)
    assert before.observed[Milestone.BOOT_STARTED] == row.started_at + 30
    assert before.observed[Milestone.APP_READY] == deadline
    if private:
        heartbeat = _heartbeat_record(lab, row)
        final = _observation(lab, row).final
        assert heartbeat.last_read == qa_lane_progress.HeartbeatLastRead(deadline, "valid")
        assert final == qa_lane_progress.FinalProbe(deadline, "new-receipt")
    _sweep_startup_run(lab, row)
    assert not any("qa retention:" in line for line in lab.logs)

    def unexpected_read(*args: object, **kwargs: object) -> NoReturn:
        pytest.fail("read storage after prefix deletion")

    for method in ("list_keys", "list_objects", "fetch"):
        monkeypatch.setattr(lab.storage, method, unexpected_read)
    _restart(lab)
    lab.run.now[0] = deadline + 60
    lab.worker.stream_activity()
    assert lab.run.rows("SELECT activity_polls FROM qa_lanes") == [(qa_cloud.REPLAY_FINISHED,)]
    saved = _saved_startup(lab, row)
    assert saved.observed == before.observed
    assert saved.startup_offer == "requested"
    if private:
        assert _heartbeat_record(lab, row) == heartbeat
        assert _observation(lab, row).final == final
    lab.worker._log_stall(row)
    assert lab.logs[-1].endswith(" evidence=confirmed startup=requested")


@pytest.mark.parametrize("_qa_runner_backend", ["fake"], indirect=True)
@pytest.mark.parametrize("failed", [False, True], ids=["empty", "unreadable"])
def test_startup_absence_from_saved_final_probe(
    tmp_path: Path, replay_root: Path, failed: bool, monkeypatch: pytest.MonkeyPatch,
) -> None:
    lab, row, _ = _heartbeat_lab(tmp_path, replay_root)
    if failed:
        def unavailable(prefix: str) -> NoReturn:
            raise StorageError(STREAM_SECRET)

        monkeypatch.setattr(lab.storage, "list_keys", unavailable)
    _poll_at(lab, row.started_at + 300)
    _restart(lab)
    lab.worker._log_stall(row)
    expected = "unreadable" if failed else "read-empty"
    assert lab.logs[-1].endswith(f" evidence={expected} startup=requested")
    assert STREAM_SECRET not in str(lab.logs)


@pytest.mark.parametrize("_qa_runner_backend", ["fake"], indirect=True)
@pytest.mark.parametrize("private", [True, False], ids=["private", "full"])
def test_startup_absence_faults_stay_distinct_through_worker(
    tmp_path: Path, replay_root: Path, private: bool, monkeypatch: pytest.MonkeyPatch,
) -> None:
    cases: tuple[tuple[str, str, str], ...] = (
        ("control", "confirmed", "requested"),
        ("read-empty", "read-empty", "requested"),
        ("not-offered", "not-offered", "not-offered"),
        ("omitted", "omitted", "omitted:argument-cap"),
        ("malformed", "rejected", "requested"),
        ("wrong-attempt", "rejected", "requested"),
        ("oversized", "rejected", "requested"),
        ("interrupted", "interrupted", "requested"),
        ("list-failed", "unreadable", "requested"),
        ("startup-fetch-failed", "unreadable", "requested"),
    )
    observed_evidence: dict[str, str] = {}

    for case, expected_private, expected_offer in cases:
        case_dir = tmp_path / case
        case_replay = replay_root / case
        case_replay.mkdir(mode=0o755)
        (case_replay / "qa").mkdir(mode=0o750)
        release: threading.Event | None = None

        with monkeypatch.context() as fault:
            if case == "not-offered":
                orig_links = qa_cloud.links_for_lane

                def without_startup(*args: Any, **kwargs: Any) -> Any:
                    return orig_links(*args, **{**kwargs, "include_startup": False})

                fault.setattr(qa_cloud, "links_for_lane", without_startup)
                lab, row, _ = _startup_lab(case_dir, case_replay, "claude-cloud", private)
                assert _receipts(lab.launched()[0].brief) == {}
            elif case == "omitted":
                lab = _signed_lab(case_dir)
                lab.worker.environ = {telemetry.REPLAY_ROOT_ENV: str(case_replay)}
                if private:
                    lab.worker.environ["ORCH_QA_PROGRESS_ROOT"] = str(case_replay)
                    lab.fakes["claude-cloud"].activity = Activity()
                lab.enqueue(ids=37)
                lab.silent.add((0, 1))
                lab.tick()
                assert _receipts(lab.launched()[0].brief) == {}
                [row] = lab.worker._lanes("run-784-claude-cloud")
            else:
                lab, row, receipts = _startup_lab(case_dir, case_replay, "claude-cloud", private)
                ready_key = _first_live_key(row.runner, "startup/ready.json")
                if case == "control":
                    lab.storage.objects[ready_key] = receipts["ready"]
                elif case == "malformed":
                    lab.storage.objects[ready_key] = b"{"
                elif case == "wrong-attempt":
                    wrong = json.loads(receipts["ready"]) | {"attempt": row.attempt + 1}
                    lab.storage.objects[ready_key] = json.dumps(wrong).encode()
                elif case == "oversized":
                    lab.storage.objects[ready_key] = receipts["ready"].ljust(STARTUP_RECEIPT_CAP + 1)
                elif case == "interrupted":
                    release = threading.Event()
                    orig_list = lab.storage.list_keys

                    def blocked_list(prefix: str, *, _wait: threading.Event = release, _orig: Any = orig_list) -> list[str]:
                        _wait.wait(5)
                        return _orig(prefix)

                    fault.setattr(qa_cloud, "TELEMETRY_FINISH_TIMEOUT", 0)
                    fault.setattr(lab.storage, "list_keys", blocked_list)
                elif case == "list-failed":
                    def unavailable_list(prefix: str) -> NoReturn:
                        raise StorageError(STREAM_SECRET)

                    fault.setattr(lab.storage, "list_keys", unavailable_list)
                elif case == "startup-fetch-failed":
                    lab.storage.objects[ready_key] = receipts["ready"]
                    orig_fetch = lab.storage.fetch

                    def failing_startup_fetch(
                        key: str, dest: Path, cap: int, *, _target: str = ready_key, _orig: Any = orig_fetch,
                    ) -> bool:
                        if key == _target:
                            raise StorageError(f"fetch {key}: HTTP 503")
                        return _orig(key, dest, cap)

                    fault.setattr(lab.storage, "fetch", failing_startup_fetch)

            try:
                _poll_at(lab, row.started_at + 300)
            finally:
                if release is not None:
                    release.set()

        _restart(lab)
        lab.worker._log_stall(row)
        stall = lab.logs[-1]
        match = re.search(r" evidence=([^\s]+) startup=([^\s]+)$", stall)
        assert match is not None, (case, stall)
        evidence_value, offer_value = match.group(1), match.group(2)
        observed_evidence[case] = evidence_value

        assert offer_value == expected_offer, (case, stall)
        assert lab.lanes()[0][3:5] == _CLOSES["timeout"], (case, lab.lanes())
        assert lab.header()["result"] == "BLOCKED", case
        if case == "not-offered":
            assert not any("omitted by design (argument-cap)" in line for line in lab.logs)
        saved = _saved_startup(lab, row)
        if case == "control":
            assert evidence_value == "confirmed", stall
            assert saved.reached == Milestone.APP_READY
            assert Milestone.APP_READY in saved.observed
            assert qa_lane_progress.start_class(saved) == "started-then-stalled"
        else:
            assert saved.reached == Milestone.RUNNER_ACCEPTED, (case, saved)
            assert not qa_lane_progress._STARTUP_MILESTONES.intersection(saved.observed), (case, saved.observed)
            assert qa_lane_progress.start_class(saved) == "start-unconfirmed", (case, saved)
            assert " start=start-unconfirmed " in stall, (case, stall)
            if private:
                assert evidence_value == expected_private, (case, stall)
            else:
                expected_full = expected_private if case in ("omitted", "not-offered") else "unknown"
                assert evidence_value == expected_full, (case, stall)
                assert evidence_value in {"unknown", "omitted", "not-offered"}, (case, stall)
                assert evidence_value not in {"read-empty", "confirmed"}, (case, stall)

    if private:
        assert set(observed_evidence.values()) == {
            "confirmed", "read-empty", "not-offered", "omitted", "rejected", "interrupted", "unreadable",
        }


@pytest.mark.parametrize("_qa_runner_backend", ["fake"], indirect=True)
@pytest.mark.parametrize("private", [True, False], ids=["private", "full"])
def test_startup_fault_sentinels_stay_private_and_keep_verdict_artifacts_and_deletion(
    tmp_path: Path, replay_root: Path, private: bool, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tests.test_qa_cloud_checkpoints import note, png

    timeline_keys = (
        qa_lane_progress.SERIALIZED_KEYS
        | qa_lane_progress.START_KEYS
        | qa_lane_progress.STOP_KEYS
        | {"pool_member", "launch_failure"}
    )
    observation_keys = qa_lane_progress.OBSERVATION_KEYS | {"final"}
    heartbeat_keys = qa_lane_progress.HEARTBEAT_KEYS
    build_keys = qa_lane_progress.BUILD_KEYS
    late_keys = {milestone.name for milestone in Milestone}

    def run_variant(variant: str) -> tuple[str, list[tuple], dict[str, str], list[str]]:
        variant_dir = tmp_path / variant
        variant_replay = replay_root / variant
        variant_replay.mkdir(mode=0o755)
        (variant_replay / "qa").mkdir(mode=0o750)
        lab, row, receipts = _startup_lab(variant_dir, variant_replay, "claude-cloud", private)

        if variant == "faulty":
            wrong_attempt = json.loads(receipts["boot"]) | {
                "attempt": row.attempt + 1,
                "extra": f"{_CANARY}:{STREAM_SECRET}",
            }
            lab.storage.objects[_first_live_key(row.runner, "startup/boot.json")] = json.dumps(wrong_attempt).encode()
            lab.storage.objects[_first_live_key(row.runner, "startup/checkout.json")] = (
                f"{{{_CANARY} {STREAM_SECRET}".encode()
            )
            lab.storage.objects[_first_live_key(row.runner, "startup/checkout-start.json")] = (
                f"{_CANARY}-{STREAM_SECRET}-".encode() + b"x" * STARTUP_RECEIPT_CAP
            )
            ready_key = _first_live_key(row.runner, "startup/ready.json")
            lab.storage.objects[ready_key] = receipts["ready"]
            lab.storage.objects[_first_live_key(row.runner, f"startup/{_CANARY}.json")] = (
                f"{_CANARY} {STREAM_SECRET}".encode()
            )
            orig_fetch = lab.storage.fetch

            def failing_ready_fetch(key: str, dest: Path, cap: int) -> bool:
                if key == ready_key:
                    raise StorageError(
                        f"fetch {key}: https://store.example/{_CANARY}?sig={SIGNATURE} {tmp_path} {STREAM_SECRET}"
                    )
                return orig_fetch(key, dest, cap)

            with monkeypatch.context() as transport:
                transport.setattr(lab.storage, "fetch", failing_ready_fetch)
                lab.worker.stream_activity()
            if private:
                assert _observation(lab, row).counts == Counter({"rejected": 3, "fetch-failed": 1})

            lab.storage.objects[_first_live_key(row.runner, "s-1.json")] = note("s-1", f"{_CANARY} {STREAM_SECRET}")
            lab.storage.objects[_first_live_key(row.runner, "s-1.png")] = png()
            _private_poll(lab, row.started_at + 30)
            assert _saved_startup(lab, row).reached == Milestone.CHECKPOINT
        else:
            lab.worker.stream_activity()

        lab.silent.discard((0, 1))
        lab.tick(2)

        folder = lane_dir(lab.root, REPO, "784", row.run_id, 1)
        manifest_raw = (folder / MANIFEST_NAME).read_text()
        manifest = json.loads(manifest_raw)
        assert manifest["mismatches"] == []
        assert "startup" not in manifest_raw
        assert _CANARY not in manifest_raw and STREAM_SECRET not in manifest_raw
        file_hashes = {item["path"]: item["sha256"] for item in manifest["files"]}

        _sweep_startup_run(lab, row)
        retention_lines = [line for line in lab.logs if "qa retention:" in line]

        progress_root = lab.run.queue.path.parent / "qa-progress"
        progress_files = sorted(path for path in progress_root.rglob("*") if path.is_file())
        assert progress_files
        for path in progress_files:
            raw = path.read_text(encoding="utf-8")
            payload = json.loads(raw)
            assert isinstance(payload, dict), path
            parts = path.relative_to(progress_root).parts
            if len(parts) == 1:
                assert set(payload) <= timeline_keys, (path, set(payload) - timeline_keys)
            elif parts[0] == "observation":
                assert set(payload) <= observation_keys, (path, set(payload) - observation_keys)
                assert set(payload["counts"]) <= qa_lane_progress.OBSERVATION_COUNT_KEYS
                assert all(set(gap) == qa_lane_progress.OBSERVATION_GAP_KEYS for gap in payload["gaps"])
                if isinstance(payload["quiet"], list):
                    assert all(set(item) == qa_lane_progress.OBSERVATION_QUIET_KEYS for item in payload["quiet"])
                if "final" in payload:
                    assert set(payload["final"]) == qa_lane_progress.OBSERVATION_FINAL_KEYS
            elif parts[0] == "heartbeat":
                assert set(payload) <= heartbeat_keys, (path, set(payload) - heartbeat_keys)
                assert set(payload["counts"]) <= qa_lane_progress.HEARTBEAT_COUNT_KEYS
                if payload["last_read"] is not None:
                    assert set(payload["last_read"]) == qa_lane_progress.HEARTBEAT_LAST_READ_KEYS
            elif parts[0] == "build":
                assert set(payload) <= build_keys, (path, set(payload) - build_keys)
            elif parts[0] == "late":
                assert set(payload) <= late_keys, (path, set(payload) - late_keys)
            else:
                pytest.fail(f"unexpected progress artifact: {path}")
            for forbidden in (
                _CANARY, STREAM_SECRET, SIGNATURE, "http", "store.example",
                STARTUP_DIR, LIVE_DIR, "ready.json", "boot.json", "s-1.json", str(tmp_path),
            ):
                assert forbidden not in raw, (path, forbidden)

        assert_no_signed_link(lab)
        surfaces = [
            *lab.logs,
            *(str(value) for (value,) in lab.run.rows("SELECT detail FROM job_events") if value is not None),
            *(
                str(value)
                for row_vals in lab.run.rows("SELECT reason, result FROM qa_lanes")
                for value in row_vals
                if value is not None
            ),
            *(body for _, body in lab.posted.values()),
        ]
        for forbidden in (_CANARY, STREAM_SECRET, SIGNATURE, "https://store.example", str(tmp_path)):
            assert [text for text in surfaces if forbidden in text] == [], (variant, forbidden)

        return lab.header()["result"], lab.lanes(), file_hashes, retention_lines

    control_header, control_lanes, control_hashes, control_retention = run_variant("control")
    faulty_header, faulty_lanes, faulty_hashes, faulty_retention = run_variant("faulty")

    assert control_header == faulty_header == "PASS"
    assert control_lanes == faulty_lanes
    assert control_hashes == faulty_hashes and control_hashes
    assert control_retention == faulty_retention == []


@pytest.mark.parametrize("_qa_runner_backend", ["fake"], indirect=True)
def test_repeated_finalization_across_restart_keeps_first_final(
    tmp_path: Path, replay_root: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    lab, row, receipts = _heartbeat_lab(tmp_path, replay_root)
    lab.storage.objects[_first_live_key(row.runner, "startup/ready.json")] = receipts["ready"]
    deadline = row.started_at + 300
    lab.run.now[0] = deadline
    lab.worker._observe_final([(row, REPO)], deadline)
    before = _saved_startup(lab, row)
    assert before.reached == Milestone.APP_READY
    final = qa_lane_progress.FinalProbe(deadline, "new-receipt")
    assert _observation(lab, row).final == final
    _restart(lab)
    lab.worker._observe_final([(row, REPO)], deadline - 10)
    assert _observation(lab, row).final == final
    lab.run.now[0] = deadline + 10
    with monkeypatch.context() as fault:
        fault.setattr(qa_cloud, "TELEMETRY_FINISH_TIMEOUT", 0)
        lab.worker._observe_final([(row, REPO)], deadline + 10)
    assert _saved_startup(lab, row) == before
    assert row.lane_id not in lab.worker._late_probes
    assert _observation(lab, row).final == final
    milestone = _put_progress(lab, row.runner, receipts, "receipt")
    lab.worker.tick()
    assert lab.lanes()[0][3:5] == _CLOSES["timeout"]
    lab.worker._save_observation(
        row, lambda recorder, attempt: recorder.record_heartbeat_read(attempt, deadline - 5, "read-failed"),
    )
    assert _heartbeat_record(lab, row).last_read == qa_lane_progress.HeartbeatLastRead(deadline + 10, "absent")
    lab.worker._progress(row, Milestone.BOOT_STARTED, deadline - 5)
    lab.run.now[0] = deadline + 30
    _restart(lab)
    lab.worker.stream_activity()
    recorder = qa_lane_progress.ProgressRecorder(tmp_path / "qa-progress")
    assert recorder.load_late(before.attempt) == {
        milestone: qa_lane_progress.LateObservation(deadline + 30, "unrecorded"),
    }
    lab.worker._observe_final([(row, REPO)], deadline - 1)
    assert _saved_startup(lab, row).observed == before.observed
    assert _observation(lab, row).final == final
    other = replace(row, attempt=row.attempt + 1)
    assert _saved_startup(lab, other).startup_offer == "unknown"
    assert not _saved_startup(lab, other).observed
    assert _observation(lab, other).final is None
    assert _heartbeat_record(lab, other).last_read is None


@pytest.mark.parametrize("_qa_runner_backend", ["fake"], indirect=True)
@pytest.mark.parametrize("retry", ["receipt", "timeout", "owed-poll", "missed-poll", "heartbeat"])
def test_confirmed_final_survives_failed_close(
    tmp_path: Path, replay_root: Path, retry: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    lab, row, receipts = _heartbeat_lab(tmp_path, replay_root)
    deadline = row.started_at + 300

    def locked(*args: object, **kwargs: object) -> NoReturn:
        raise sqlite3.OperationalError("locked")

    with monkeypatch.context() as fault:
        fault.setattr(lab.worker, "_close", locked)
        _poll_at(lab, deadline)
    assert lab.lanes()[0][3:5] == ("running", "timeout-no-result-intake")
    final = qa_lane_progress.FinalProbe(deadline, "no-new-receipt")
    assert _observation(lab, row).final == final
    before = _saved_startup(lab, row)
    assert diagnose(before).stage == "accepted-without-checkpoint"
    if retry in ("receipt", "owed-poll"):
        lab.storage.objects[_first_live_key(row.runner, "startup/ready.json")] = receipts["ready"]
    elif retry == "heartbeat":
        lab.storage.objects[_heartbeat_key(row)] = _heartbeat_body(row, f"{int(deadline) + 5} started")
    elif retry == "timeout":
        monkeypatch.setattr(qa_cloud, "TELEMETRY_FINISH_TIMEOUT", 0)
    if retry in ("owed-poll", "missed-poll"):
        lab.run.now[0] = deadline + 5
        if retry == "missed-poll":
            monkeypatch.setattr(telemetry, "ensure_table", locked)
        lab.worker.stream_activity()
    _restart(lab)
    _poll_at(lab, deadline + 10)
    assert lab.lanes()[0][3:5] == _CLOSES["timeout"]
    assert _observation(lab, row).final == final
    assert _saved_startup(lab, row) == before
    assert _heartbeat_record(lab, row).last_read == qa_lane_progress.HeartbeatLastRead(deadline, "absent")
    assert any("stalled at accepted-without-checkpoint" in line and "evidence=read-empty" in line for line in lab.logs)
    if retry in ("receipt", "owed-poll"):
        lab.worker.stream_activity()
        assert Milestone.APP_READY in lab.worker.progress.load_late(before.attempt)


@pytest.mark.parametrize("_qa_runner_backend", ["fake"], indirect=True)
def test_unfinished_final_allows_only_same_or_later_retry(tmp_path: Path, replay_root: Path) -> None:
    lab, row, receipts = _heartbeat_lab(tmp_path, replay_root)
    deadline = row.started_at + 300
    lab.worker.progress.record_final(_saved_startup(lab, row).attempt, deadline, "unfinished")
    _restart(lab)
    lab.storage.objects[_first_live_key(row.runner, "startup/ready.json")] = receipts["ready"]
    lab.worker._observe_final([(row, REPO)], deadline - 1)
    assert Milestone.APP_READY not in _saved_startup(lab, row).observed
    _poll_at(lab, deadline)
    assert _saved_startup(lab, row).observed[Milestone.APP_READY] == deadline
    assert _observation(lab, row).final == qa_lane_progress.FinalProbe(deadline, "new-receipt")


@pytest.mark.parametrize("_qa_runner_backend", ["fake"], indirect=True)
@pytest.mark.parametrize("private", [True, False], ids=["private", "full"])
def test_closed_stream_ignores_delayed_heartbeat(tmp_path: Path, replay_root: Path, private: bool) -> None:
    lab, row, _ = _startup_lab(tmp_path, replay_root, "claude-cloud", private)
    deadline = row.started_at + 300
    _poll_at(lab, deadline)
    before = _heartbeat_record(lab, row)
    assert qa_lane_progress.start_class(_saved_startup(lab, row)) == "start-unconfirmed"
    lab.storage.objects[_heartbeat_key(row)] = _heartbeat_body(row, f"{int(deadline) + 15} started")
    lab.run.now[0] = deadline + 30
    lab.worker.stream_activity()
    assert _heartbeat_record(lab, row) == before
    assert qa_lane_progress.start_class(_saved_startup(lab, row)) == "start-unconfirmed"


@pytest.mark.parametrize("_qa_runner_backend", ["fake"], indirect=True)
def test_heartbeat_read_spanning_close_keeps_final_read(
    tmp_path: Path, replay_root: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    lab, row, _ = _heartbeat_lab(tmp_path, replay_root)
    deadline = row.started_at + 300
    fetch = lab.storage.fetch

    def delayed(key: str, dest: Path, cap: int) -> bool:
        if key == _heartbeat_key(row):
            monkeypatch.setattr(lab.storage, "fetch", fetch)
            _poll_at(lab, deadline)
            lab.run.now[0] = deadline + 30
            lab.storage.objects[key] = _heartbeat_body(row, f"{int(deadline) + 15} started")
        return fetch(key, dest, cap)

    monkeypatch.setattr(lab.storage, "fetch", delayed)
    lab.worker.stream_activity()
    assert lab.lanes()[0][3:5] == _CLOSES["timeout"]
    assert _heartbeat_record(lab, row).last_read == qa_lane_progress.HeartbeatLastRead(deadline, "absent")
    assert qa_lane_progress.start_class(_saved_startup(lab, row)) == "start-unconfirmed"


@pytest.mark.parametrize("_qa_runner_backend", ["fake"], indirect=True)
@pytest.mark.parametrize("failure", [
    "write", "write-local", "offer", "heartbeat", "milestone", "corrupt", "missing", "check",
])
def test_sweep_reports_incomplete_retention_and_still_deletes(
    tmp_path: Path, replay_root: Path, failure: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    write = qa_lane_progress.ProgressRecorder._write

    def fail_write(path: Path, payload: dict[str, object]) -> Path:
        if (
            (failure.startswith("write") and "final" in payload)
            or (failure == "offer" and "startup_offer" in payload)
            or (failure == "heartbeat" and payload.get("last_read") is not None)
            or (failure == "milestone" and payload.get("reached") == "APP_READY")
        ):
            raise OSError(f"{STREAM_SECRET} {path}")
        return write(path, payload)

    def unreadable(attempt: qa_lane_progress.Attempt) -> NoReturn:
        raise OSError(STREAM_SECRET)

    monkeypatch.setattr(qa_lane_progress.ProgressRecorder, "_write", staticmethod(fail_write))
    lab, row, receipts = _heartbeat_lab(tmp_path, replay_root)
    lab.storage.objects[_first_live_key(row.runner, "startup/ready.json")] = receipts["ready"]
    recorder = lab.worker.progress
    _poll_at(lab, row.started_at + 300)
    assert lab.header()["result"] == "BLOCKED"
    assert (_observation(lab, row).final is None) == failure.startswith("write")
    if failure in ("corrupt", "missing"):
        attempt = _saved_startup(lab, row).attempt
        if failure == "corrupt":
            recorder.observation_path(attempt).write_text(STREAM_SECRET)
        else:
            recorder.path_for(attempt).unlink()
    if failure == "check":
        monkeypatch.setattr(recorder, "retention", unreadable)
    elif failure != "write-local":
        _restart(lab)
    _sweep_startup_run(lab, row)
    assert [line for line in lab.logs if line.startswith("qa retention:")] == [
        f"qa retention: run {row.run_id} lane 1 attempt 1 incomplete",
    ]
    assert lab.run.rows(
        "SELECT detail FROM job_events WHERE job_id = ? AND event = 'qa-retention-incomplete'", row.job_id,
    ) == [("lane 1 attempt 1",)]
    assert not any("deleted run" in line or STREAM_SECRET in line or str(tmp_path) in line for line in lab.logs)


@pytest.mark.parametrize("refused", [False, True], ids=["doctor", "boot-refused"])
def test_startup_receipts_are_not_checkpoints_or_results(
    tmp_path: Path, replay_root: Path, refused: bool, monkeypatch: pytest.MonkeyPatch,
) -> None:
    lab = Lab(tmp_path, lanes=1)
    lab.worker.environ = {telemetry.REPLAY_ROOT_ENV: str(replay_root)}
    lab.enqueue(ids=2)
    lab.silent.add((0, 1))
    lab.tick()
    prefix = "qa/factory/run-784-claude-cloud/lane-1/"
    brief = lab.launched()[0].brief
    receipts = _receipts(brief)
    receipts["boot"]["outcome"] = "refused"
    stored = ("checkout-start", "checkout", "boot") if refused else ("ready", "doctor-passed")
    for phase in stored:
        lab.storage.objects[f"{prefix}{STARTUP_DIR}{phase}.json"] = json.dumps(receipts[phase]).encode()
    fetches: list[tuple[str, int]] = []
    fetch = lab.storage.fetch

    def recording(key: str, dest: Path, cap: int) -> bool:
        fetches.append((key, cap))
        return fetch(key, dest, cap)

    monkeypatch.setattr(lab.storage, "fetch", recording)
    [row] = lab.worker._lanes("run-784-claude-cloud")
    for _ in range(2):
        fetches.clear()
        lab.worker.stream_activity()
        startup = [(key, cap) for key, cap in fetches if STARTUP_DIR in key]
        assert len(startup) == len({key for key, _ in startup}) <= len(stored)
        assert {cap for _, cap in startup} <= {STARTUP_RECEIPT_CAP}
    assert diagnose(_saved_startup(lab, row)).stage == ("boot-refused" if refused else "doctor-without-checkpoint")
    lab.fakes["claude-cloud"].end(lab.agent_id(1))
    lab.tick(2)

    assert [row[3:5] for row in lab.lanes()] == [("gap", "ended-without-result")]
    assert lab.header()["result"] == "BLOCKED"
    assert _checkpoint_pairs(row, REPO, lab.storage)[1] == {}
    assert STARTUP_PHASES == ("checkout-start", "checkout", "boot", "ready", "doctor-failed", "doctor-passed")
    assert brief.count("--max-time 10") == len(STARTUP_PHASES)
    if refused:
        logs = "\n".join(lab.logs)
        assert "stalled at boot-refused;" in logs
        for leaked in ('"refused"', '"outcome"', '"phase"', json.dumps(receipts["boot"]), row.commit):
            assert leaked not in logs


@pytest.mark.parametrize("_qa_runner_backend", ["fake"], indirect=True)
@pytest.mark.parametrize("private", [True, False], ids=["private", "full"])
@pytest.mark.parametrize("refused", [True, False], ids=["refused", "checkout-only"])
def test_startup_milestones_poll_twice_keeps_one_refusal(
    tmp_path: Path, replay_root: Path, private: bool, refused: bool,
) -> None:
    lab, row, receipts = _startup_lab(tmp_path, replay_root, "claude-cloud", private)
    for phase in ("checkout-start", "checkout"):
        lab.storage.objects[_first_live_key(row.runner, f"startup/{phase}.json")] = receipts[phase]
    boot = _first_live_key(row.runner, "startup/boot.json")
    if refused:
        lab.storage.objects[boot] = json.dumps(json.loads(receipts["boot"]) | {"outcome": "refused"}).encode()
    lab.worker.stream_activity()
    path = qa_lane_progress.ProgressRecorder(lab.run.queue.path.parent / "qa-progress").path_for(
        qa_lane_progress.Attempt(row.lane_id, row.run_id, row.attempt, row.runner)
    )
    first = path.read_bytes()
    lab.worker.stream_activity()
    lab.tick()
    saved = _saved_startup(lab, row)
    assert path.read_bytes() == first
    diagnosis = diagnose(saved)
    assert diagnosis.intervals["boot"] == "unknown:not-reached"
    assert Milestone.BOOT_STARTED not in saved.observed
    if not refused:
        assert diagnosis.stage == "checkout-without-boot"
        assert Milestone.BOOT_REFUSED not in saved.observed
        return
    assert diagnosis.stage == "boot-refused"
    assert json.loads(first)["observed"].keys() >= {"BOOT_REFUSED"}

    stale = json.loads(receipts["boot"]) | {"outcome": "refused", "attempt": row.attempt + 1}
    lab.storage.objects[boot] = json.dumps(stale).encode()
    lab.worker.stream_activity()
    lab.tick()
    assert path.read_bytes() == first

    lab.storage.objects[boot] = receipts["boot"]
    lab.worker.stream_activity()
    booted = _saved_startup(lab, row)
    assert diagnose(booted).stage == "boot-without-ready"
    assert booted.observed[Milestone.BOOT_REFUSED] == saved.observed[Milestone.BOOT_REFUSED]
    lab.storage.objects[_first_live_key(row.runner, "startup/ready.json")] = receipts["ready"]
    lab.tick()
    lab.worker.stream_activity()
    assert isinstance(diagnose(_saved_startup(lab, row)).intervals["boot"], float)


@pytest.mark.parametrize("_qa_runner_backend", ["claude-cloud", "cursor-cloud"], indirect=True)
@pytest.mark.parametrize("private", [True, False], ids=["private", "full"])
@pytest.mark.parametrize("storage_format", ["fake", "s3"])
def test_oversized_startup_receipt_settles_once_without_poisoning_observer(
    tmp_path: Path, replay_root: Path, private: bool, storage_format: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    runner = _backend()
    oversized = (STREAM_SECRET + "x" * STARTUP_RECEIPT_CAP).encode()
    assert len(oversized) > STARTUP_RECEIPT_CAP

    def patch_s3_oversized(lab: Lab) -> None:
        if storage_format != "s3":
            return
        fetch = lab.storage.fetch

        def s3_fetch(key: str, dest: Path, cap: int) -> bool:
            data = lab.storage.objects.get(key)
            if data is not None and len(data) > cap:
                lab.storage.fetched.append(key)
                raise StorageError(f"fetch {key}: more than {cap} bytes")
            return fetch(key, dest, cap)

        monkeypatch.setattr(lab.storage, "fetch", s3_fetch)

    lab, row, receipts = _startup_lab(tmp_path / "settle", replay_root, runner, private)
    patch_s3_oversized(lab)
    start_key = _first_live_key(runner, "startup/checkout-start.json")
    lab.storage.objects[start_key] = oversized
    for _ in range(2):
        lab.worker.stream_activity()
        lab.tick()
    saved = _saved_startup(lab, row)
    assert (saved.reached, saved.observer) == (Milestone.RUNNER_ACCEPTED, "available")
    assert lab.storage.fetched.count(start_key) == 1
    assert lab.lanes()[0][3] == "running"
    assert STREAM_SECRET not in str(lab.logs)
    assert not any("checkpoints unavailable" in line for line in lab.logs)

    ready_key = _first_live_key(runner, "startup/ready.json")
    lab.storage.objects[ready_key] = receipts["ready"]
    lab.worker.stream_activity()
    saved = _saved_startup(lab, row)
    assert (saved.reached, saved.observer) == (Milestone.APP_READY, "available")
    assert lab.storage.fetched.count(start_key) == 1

    doctor_key = _first_live_key(runner, "startup/doctor-passed.json")
    lab.storage.objects[doctor_key] = oversized
    _end_lane(lab, row, runner, "timeout")
    saved = _saved_startup(lab, row)
    assert (diagnose(saved).stage, saved.observer) == ("ready-without-doctor", "available")
    assert lab.header()["result"] == "BLOCKED"

    lab2, row2, receipts2 = _startup_lab(tmp_path / "transient", replay_root, runner, private)
    patch_s3_oversized(lab2)
    checkout_key = _first_live_key(runner, "startup/checkout.json")
    boot_key = _first_live_key(runner, "startup/boot.json")
    lab2.storage.objects[checkout_key] = receipts2["checkout"]
    lab2.storage.objects[boot_key] = oversized
    base_fetch = lab2.storage.fetch

    def transient_503(key: str, dest: Path, cap: int) -> bool:
        if key == checkout_key:
            lab2.storage.fetched.append(key)
            raise StorageError(f"fetch {key}: HTTP 503")
        return base_fetch(key, dest, cap)

    with monkeypatch.context() as transport:
        transport.setattr(lab2.storage, "fetch", transient_503)
        lab2.worker.stream_activity()
    saved2 = _saved_startup(lab2, row2)
    assert (saved2.reached, saved2.observer) == (Milestone.RUNNER_ACCEPTED, "unavailable")
    assert lab2.storage.fetched.count(boot_key) == 1

    lab2.tick()
    lab2.worker.stream_activity()
    saved2 = _saved_startup(lab2, row2)
    assert saved2.reached == Milestone.CHECKOUT_DONE
    assert lab2.storage.fetched.count(boot_key) == 1
    assert lab2.storage.fetched.count(checkout_key) == 2


@pytest.mark.parametrize("_qa_runner_backend", ["claude-cloud", "cursor-cloud"], indirect=True)
@pytest.mark.parametrize("private", [True, False], ids=["private", "full"])
def test_relaunch_attempt_isolates_wrong_attempt_startup_receipts(
    tmp_path: Path, replay_root: Path, private: bool,
) -> None:
    runner = _backend()

    def setup_relaunched(root: Path) -> tuple[Lab, LaneRow, LaneRow, dict[str, bytes], dict[str, bytes]]:
        lab = Lab(root, lanes=1, runners=(runner,))
        lab.worker.environ = {telemetry.REPLAY_ROOT_ENV: str(replay_root)}
        if private:
            lab.worker.environ["ORCH_QA_PROGRESS_ROOT"] = str(replay_root)
        if private or runner == "cursor-cloud":
            lab.fakes[runner].activity = Activity()
        lab.enqueue(ids=1, runner=runner)
        lab.silent.update({(0, 1), (0, 2)})
        lab.tick()
        [row1] = lab.worker._lanes(f"run-784-{runner}")
        receipts1 = {k: json.dumps(v).encode() for k, v in _receipts(lab.launched()[0].brief).items()}
        for phase in ("checkout-start", "checkout", "boot", "ready", "doctor-passed"):
            lab.storage.objects[_first_live_key(runner, f"startup/{phase}.json")] = receipts1[phase]
        lab.worker.stream_activity()
        assert _saved_startup(lab, row1).reached == Milestone.DOCTOR_PASSED

        lab.broken[(0, 1)] = lambda result: result.pop("commit")
        lab.silent.discard((0, 1))
        lab.tick(3)
        lanes = lab.worker._lanes(f"run-784-{runner}")
        assert len(lanes) == 2 and len(lab.launched()) == 2
        row1_after, row2 = lanes
        assert (row1_after.state, row2.state) == ("dropped", "running")
        assert row2.lane_id != row1.lane_id and (row2.lane_no, row2.attempt) == (2, 2)
        receipts2 = {k: json.dumps(v).encode() for k, v in _receipts(lab.launched()[1].brief).items()}
        return lab, row1_after, row2, receipts1, receipts2

    def plant_bad_attempt2_receipts(
        lab: Lab, row2: LaneRow, receipts1: dict[str, bytes], receipts2: dict[str, bytes],
    ) -> list[str]:
        prefix2 = lane_prefix(REPO, row2.run_id, row2.lane_no) + STARTUP_DIR
        bad = {
            "checkout-start": receipts1["checkout-start"],
            "checkout": json.dumps(json.loads(receipts2["checkout"]) | {"attempt": 1}).encode(),
            "boot": json.dumps(json.loads(receipts2["boot"]) | {"lane": 1}).encode(),
            "ready": json.dumps(json.loads(receipts2["ready"]) | {"commit": BASE}).encode(),
        }
        keys: list[str] = []
        for phase, payload in bad.items():
            key = f"{prefix2}{phase}.json"
            lab.storage.objects[key] = payload
            keys.append(key)
        return keys

    lab, row1, row2, receipts1, receipts2 = setup_relaunched(tmp_path / "recover")
    bad_keys = plant_bad_attempt2_receipts(lab, row2, receipts1, receipts2)
    for _ in range(2):
        lab.worker.stream_activity()
        lab.tick()
    saved1, saved2 = _saved_startup(lab, row1), _saved_startup(lab, row2)
    assert Milestone.DOCTOR_PASSED in saved1.observed and saved1.reached == Milestone.CHECKPOINT
    assert (saved2.reached, saved2.observer) == (Milestone.RUNNER_ACCEPTED, "available")
    assert Milestone.DOCTOR_PASSED not in saved2.observed and Milestone.CHECKPOINT not in saved2.observed
    assert [lab.storage.fetched.count(key) for key in bad_keys] == [1] * len(bad_keys)
    progress_dir = lab.run.queue.path.parent / "qa-progress"
    assert (progress_dir / f"{row1.lane_id}-1.json").exists()
    assert (progress_dir / f"{row2.lane_id}-2.json").exists()

    doctor2_key = lane_prefix(REPO, row2.run_id, row2.lane_no) + STARTUP_DIR + "doctor-passed.json"
    lab.storage.objects[doctor2_key] = receipts2["doctor-passed"]
    lab.worker.stream_activity()
    assert (_saved_startup(lab, row2).reached, _saved_startup(lab, row2).observer) == (
        Milestone.DOCTOR_PASSED, "available"
    )
    lab.silent.discard((0, 2))
    lab.tick(2)
    assert [row[2:4] for row in lab.lanes()] == [(1, "dropped"), (2, "reported")]
    assert lab.header()["result"] == "PASS"
    manifest = json.loads((lane_dir(lab.root, REPO, "784", row2.run_id, row2.lane_no) / MANIFEST_NAME).read_text())
    assert manifest["mismatches"] == [] and "startup" not in json.dumps(manifest)

    stall_lab, _, stall_row2, stall_r1, stall_r2 = setup_relaunched(tmp_path / "stall")
    plant_bad_attempt2_receipts(stall_lab, stall_row2, stall_r1, stall_r2)
    stall_lab.worker.stream_activity()
    _poll_at(stall_lab, stall_row2.started_at + 300)
    stalled = _saved_startup(stall_lab, stall_row2)
    expected_stage = (
        "accepted-without-activity" if (not private and runner == "cursor-cloud") else "accepted-without-checkpoint"
    )
    assert (diagnose(stalled).stage, stalled.observer) == (expected_stage, "available")
    assert stall_lab.header()["result"] == "BLOCKED"


@pytest.mark.parametrize("_qa_runner_backend", ["claude-cloud", "cursor-cloud"], indirect=True)
@pytest.mark.parametrize("private", [True, False], ids=["private", "full"])
@pytest.mark.parametrize("case,expected_header", [
    ("PASS", "PASS"),
    ("ISSUES", "FAIL"),
    ("BLOCKED", "BLOCKED"),
    ("ended-without-result", "BLOCKED"),
])
def test_startup_receipts_preserve_deterministic_verdict_parity(
    tmp_path: Path, replay_root: Path, private: bool, case: str, expected_header: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    runner = _backend()

    def run_variant(variant: str) -> tuple[str, list[tuple], qa_lane_progress.LaneProgress]:
        lab, row, receipts = _startup_lab(tmp_path / variant, replay_root, runner, private)
        if case == "ISSUES":
            lab.head_outcome["qa-1"] = "failed"
            lab.base_outcome["qa-1"] = "verified"
            lab.broken[(0, 1)] = lambda result: result.__setitem__("status", "ISSUES")
        elif case == "BLOCKED":
            lab.head_outcome["qa-1"] = "blocked"
            lab.broken[(0, 1)] = lambda result: result.__setitem__("status", "BLOCKED")

        if variant == "receipts":
            for phase in ("checkout-start", "checkout", "boot", "ready", "doctor-passed"):
                lab.storage.objects[_first_live_key(runner, f"startup/{phase}.json")] = receipts[phase]
            lab.worker.stream_activity()
        elif variant == "faulty":
            oversized = b"x" * (STARTUP_RECEIPT_CAP + 1)
            lab.storage.objects[_first_live_key(runner, "startup/checkout-start.json")] = oversized
            lab.storage.objects[_first_live_key(runner, "startup/checkout.json")] = b"{"
            lab.storage.objects[_first_live_key(runner, "startup/ready.json")] = receipts["ready"]
            fetch = lab.storage.fetch

            def flaky_ready(key: str, dest: Path, cap: int) -> bool:
                if key.endswith("/ready.json"):
                    raise StorageError(f"fetch {key}: HTTP 503")
                return fetch(key, dest, cap)

            with monkeypatch.context() as transport:
                transport.setattr(lab.storage, "fetch", flaky_ready)
                lab.worker.stream_activity()
            lab.tick()
            lab.worker.stream_activity()
        else:
            lab.worker.stream_activity()

        if case == "ended-without-result":
            _end_lane(lab, row, runner, "ended")
        else:
            lab.silent.discard((0, 1))
            lab.tick(6 if case == "ISSUES" else 2)
            folder = lane_dir(lab.root, REPO, "784", row.run_id, 1)
            manifest = json.loads((folder / MANIFEST_NAME).read_text())
            assert manifest["mismatches"] == [] and "startup" not in json.dumps(manifest)

        return lab.header()["result"], lab.lanes(), _saved_startup(lab, row)

    legacy_header, legacy_lanes, legacy_progress = run_variant("legacy")
    receipts_header, receipts_lanes, receipts_progress = run_variant("receipts")
    faulty_header, faulty_lanes, faulty_progress = run_variant("faulty")

    assert legacy_header == receipts_header == faulty_header == expected_header
    assert legacy_lanes == receipts_lanes == faulty_lanes
    assert all(diagnose(legacy_progress).intervals[k] == "unknown:not-reported" for k in ("checkout", "boot", "doctor"))
    if case == "ended-without-result":
        assert receipts_progress.reached == Milestone.DOCTOR_PASSED
        assert faulty_progress.reached == Milestone.APP_READY
        assert legacy_progress.reached == Milestone.RUNNER_ACCEPTED


_HTTP_SERVER = (
    "import http.server, sys\n"
    "server = http.server.HTTPServer((sys.argv[2], int(sys.argv[1])), http.server.SimpleHTTPRequestHandler)\n"
    "print('ready', flush=True)\n"
    "server.serve_forever()\n"
)


def _startup_brief(tmp_path: Path, runner: str, boot: str, url: str, *, ids: int = 1) -> str:
    lab = Lab(tmp_path / "lab", lanes=1, runners=(runner,))
    if ids > 1:
        s3 = _s3_storage(endpoint="https://store.example")
        lab.storage.sign_upload = s3.sign_upload
        lab.storage.sign_download = s3.sign_download
    base = lab.run.thread.base.factory
    lane = replace(base.qa.lane, boot=boot, base_url=url, doctor=(f"curl -qfsS -o /dev/null {url}",), recover=None)
    factory = replace(base, qa=replace(base.qa, lane=lane))
    lab.worker.factory = lambda repo: factory
    lab.enqueue(ids=ids, runner=runner)
    lab.tick()
    [launched] = lab.launched()
    assert bool(_receipts(launched.brief)) is (ids == 1 or runner == "cursor-cloud")
    return launched.brief


def _run_lane_block(
    brief: str, section: str, tmp_path: Path, index: int = 0, *, pass_fds: tuple[int, ...] = (),
) -> subprocess.CompletedProcess[str]:
    (tmp_path / "wt").mkdir(exist_ok=True)
    paths = {"/tmp/swarm-833": tmp_path / "swarm", WORKTREE: tmp_path / "wt"}
    return run_script(
        brief_block(brief, section, index), tmp_path / "wt", paths, env=recording_env(tmp_path), pass_fds=pass_fds,
    )


def _kill(pid_file: Path) -> None:
    if pid_file.exists():
        with contextlib.suppress(ProcessLookupError, ValueError):
            os.kill(int(pid_file.read_text().split()[0]), signal.SIGTERM)


def _posted(tmp_path: Path) -> list[str]:
    return (tmp_path / "posted").read_text().splitlines() if (tmp_path / "posted").exists() else []


def _python_server(port: int, host: str = "127.0.0.1") -> str:
    return f"{shlex.quote(sys.executable)} -c {shlex.quote(_HTTP_SERVER)} {port} {host}"


def _bound_boot_socket() -> socket.socket:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        fd_above_shell_redirects = fcntl.fcntl(sock, fcntl.F_DUPFD_CLOEXEC, 10)
        return socket.socket(fileno=fd_above_shell_redirects)


_BOUND_HTTP_SERVER = (
    "import http.server, socket, sys\n"
    "sock = socket.socket(fileno=int(sys.argv[1]))\n"
    "server = http.server.HTTPServer(sock.getsockname(), http.server.SimpleHTTPRequestHandler, bind_and_activate=False)\n"
    "server.socket.close()\n"
    "server.socket = sock\n"
    "server.server_activate()\n"
    "server.serve_forever()\n"
)


def _reserved_port() -> socket.socket:
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    return sock


@contextlib.contextmanager
def _stranger(
    port: int | socket.socket = 0, handler: type[BaseHTTPRequestHandler] = BaseHTTPRequestHandler,
) -> Iterator[int]:
    if isinstance(port, socket.socket):
        server = ThreadingHTTPServer(port.getsockname(), handler, bind_and_activate=False)
        server.socket.close()
        server.socket = port
        server.server_activate()
    else:
        server = ThreadingHTTPServer(("127.0.0.1", port), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield server.server_address[1]
    finally:
        server.shutdown()
        server.server_close()


_LANES = {"signed": 1, "receipts dropped": 35}


@pytest.mark.parametrize("lane", sorted(_LANES))
@pytest.mark.parametrize("runner", ["claude-cloud", "cursor-cloud"])
@pytest.mark.parametrize("service", ["long-lived", "finite"])
def test_cloud_boot_reaches_doctor_and_reuses_its_healthy_instance(
    tmp_path: Path, runner: str, service: str, lane: str,
) -> None:
    counter, pid = tmp_path / "boots", tmp_path / "server.pid"
    try:
        with _bound_boot_socket() as sock:
            port = sock.getsockname()[1]
            url = f"http://127.0.0.1:{port}/"
            server = shlex.join([sys.executable, "-c", _BOUND_HTTP_SERVER, str(sock.fileno())])
            boot = _service_boot(service, port, counter, pid, server=server)
            brief = _startup_brief(tmp_path, runner, boot, url, ids=_LANES[lane])
            booted = _run_lane_block(brief, "Boot", tmp_path, pass_fds=(sock.fileno(),))
        assert booted.returncode == 0, booted.stderr
        assert re.search(r"^boot_seconds=\d+$", booted.stdout, re.M)
        doctor = _run_lane_block(brief, "Health check", tmp_path)
        assert doctor.returncode == 0, doctor.stderr
        if lane == "signed":
            passed = _run_lane_block(brief, "Health check", tmp_path, 1)
            assert passed.returncode == 0, passed.stderr
        with urllib.request.urlopen(url, timeout=5) as response:
            assert response.status == 200

        replayed = _run_lane_block(brief, "Boot", tmp_path)
        assert replayed.returncode == 0 and "reused" in replayed.stdout, replayed.stderr
        assert counter.read_text() == "booted\n"
        posted = ["boot", "ready", "doctor-passed"] if lane == "signed" else ["boot", "ready"]
        assert _posted(tmp_path) == (posted if lane == "signed" or runner == "cursor-cloud" else [])
        assert brief.index("\n## Health check\n") < brief.index('"id": "s-1"')
    finally:
        _kill(pid)


@pytest.mark.parametrize("lane", sorted(_LANES))
@pytest.mark.parametrize("runner", ["claude-cloud", "cursor-cloud"])
def test_unrelated_listener_cannot_satisfy_cloud_boot(tmp_path: Path, runner: str, lane: str) -> None:
    counter = tmp_path / "boots"
    with _stranger() as port:
        brief = _startup_brief(
            tmp_path, runner, f"echo booted >> {counter}; echo ready", f"http://127.0.0.1:{port}/", ids=_LANES[lane],
        )
        booted = _run_lane_block(brief, "Boot", tmp_path)

    has_receipts = lane == "signed" or runner == "cursor-cloud"
    assert booted.returncode != 0
    assert "did not start already answers" in booted.stderr
    assert not counter.exists() and _posted(tmp_path) == (["boot"] if has_receipts else [])
    if has_receipts:
        posted = (tmp_path / "posted.boot.json").read_bytes()
        assert len(posted) <= STARTUP_RECEIPT_CAP
        payload = json.loads(posted)
        assert payload["phase"] == "boot" and payload["outcome"] == "refused"
    assert not (tmp_path / "swarm" / "startup-1" / "owner").exists()


@pytest.mark.parametrize("lane", sorted(_LANES))
def test_listener_that_binds_during_boot_cannot_satisfy_readiness(tmp_path: Path, lane: str) -> None:
    reserved, pid = _reserved_port(), tmp_path / "boot.pid"
    port = reserved.getsockname()[1]
    url = f"http://127.0.0.1:{port}/"
    brief = _startup_brief(tmp_path, "claude-cloud", f"echo $$ > {pid}; exec sleep 15", url, ids=_LANES[lane])
    (tmp_path / "wt").mkdir()
    paths = {"/tmp/swarm-833": tmp_path / "swarm", WORKTREE: tmp_path / "wt"}
    script = brief_block(brief, "Boot")
    for old, new in paths.items():
        script = script.replace(old, str(new))
    try:
        boot = subprocess.Popen(
            ["bash", "-c", script], cwd=tmp_path / "wt", env=recording_env(tmp_path), text=True,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        for _ in range(100):
            if pid.exists() and pid.read_text().strip():
                break
            time.sleep(0.05)
        with _stranger(reserved):
            out, err = boot.communicate(timeout=30)
    finally:
        reserved.close()
        _kill(pid)

    assert boot.returncode != 0 and "did not start" in err, (out, err)
    assert "boot_seconds" not in out
    assert not (tmp_path / "swarm" / "startup-1" / "owner").exists()
    assert _posted(tmp_path) == (["boot"] if lane == "signed" else [])


@pytest.mark.parametrize("lane", sorted(_LANES))
def test_replayed_boot_never_reuses_a_listener_the_lane_did_not_start(tmp_path: Path, lane: str) -> None:
    port, counter, pid = free_port(), tmp_path / "boots", tmp_path / "server.pid"
    url = f"http://127.0.0.1:{port}/"
    boot = f"echo booted >> {counter}; echo $$ > {pid}; exec {_python_server(port)}"
    brief = _startup_brief(tmp_path, "claude-cloud", boot, url, ids=_LANES[lane])
    try:
        booted = _run_lane_block(brief, "Boot", tmp_path)
        assert booted.returncode == 0, booted.stderr
    finally:
        _kill(pid)
    for _ in range(50):
        with contextlib.suppress(OSError), socket.create_connection(("127.0.0.1", port), timeout=0.2):
            time.sleep(0.1)
            continue
        break
    with _stranger(port):
        replayed = _run_lane_block(brief, "Boot", tmp_path)

    assert replayed.returncode != 0 and "reused" not in replayed.stdout, replayed.stdout
    assert "did not start already answers" in replayed.stderr
    assert counter.read_text() == "booted\n"
    owner = tmp_path / "swarm" / "startup-1" / "owner"
    assert not (owner.exists() and bool(owner.read_text().strip()))


class _HealthyStranger(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"stranger")

    def log_message(self, *args: object) -> None:
        pass


@pytest.fixture
def reserved_stranger() -> Iterator[socket.socket]:
    with _reserved_port() as sock:
        try:
            socket.create_server(("127.0.0.2", sock.getsockname()[1])).close()
        except OSError:
            pytest.skip("127.0.0.2 is not a local address here")
        yield sock


def _listening(host: str, port: int) -> None:
    for _ in range(100):
        with contextlib.suppress(OSError), socket.create_connection((host, port), timeout=0.2):
            return
        time.sleep(0.05)
    raise AssertionError(f"nothing listens on {host}:{port}")


@pytest.mark.parametrize("lane", sorted(_LANES))
@pytest.mark.parametrize("runner", ["claude-cloud", "cursor-cloud"])
def test_lane_listener_on_another_address_cannot_vouch_for_a_stranger(
    tmp_path: Path, runner: str, lane: str, reserved_stranger: socket.socket,
) -> None:
    port, pid = reserved_stranger.getsockname()[1], tmp_path / "server.pid"
    url = f"http://127.0.0.1:{port}/"
    boot = f"echo $$ > {pid}; exec {_python_server(port, '127.0.0.2')}"
    brief = _startup_brief(tmp_path, runner, boot, url, ids=_LANES[lane])
    (tmp_path / "wt").mkdir()
    script = brief_block(brief, "Boot")
    for old, new in {"/tmp/swarm-833": tmp_path / "swarm", WORKTREE: tmp_path / "wt"}.items():
        script = script.replace(old, str(new))
    try:
        boot_run = subprocess.Popen(
            ["bash", "-c", script], cwd=tmp_path / "wt", env=recording_env(tmp_path), text=True,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        _listening("127.0.0.2", port)
        with _stranger(reserved_stranger, _HealthyStranger):
            out, err = boot_run.communicate(timeout=30)
    finally:
        _kill(pid)

    assert boot_run.returncode != 0 and "did not start" in err, (out, err)
    assert "boot_seconds" not in out
    assert not (tmp_path / "swarm" / "startup-1" / "owner").exists()
    assert _posted(tmp_path) == (["boot"] if lane == "signed" or runner == "cursor-cloud" else [])


@pytest.mark.parametrize("lane", sorted(_LANES))
@pytest.mark.parametrize("runner", ["claude-cloud", "cursor-cloud"])
def test_replay_never_reuses_when_a_stranger_answers_in_front_of_the_lane(
    tmp_path: Path, runner: str, lane: str, reserved_stranger: socket.socket,
) -> None:
    port, pid = reserved_stranger.getsockname()[1], tmp_path / "server.pid"
    url = f"http://127.0.0.1:{port}/"
    boot = f"{_python_server(port, '127.0.0.2')} </dev/null >/dev/null 2>&1 & echo $! > {pid}"
    brief = _startup_brief(tmp_path, runner, boot, url, ids=_LANES[lane])
    try:
        booted = _run_lane_block(brief, "Boot", tmp_path)
        assert booted.returncode == 0, booted.stderr
        _listening("127.0.0.2", port)
        with _stranger(reserved_stranger, _HealthyStranger):
            replayed = _run_lane_block(brief, "Boot", tmp_path)
    finally:
        _kill(pid)

    assert replayed.returncode != 0 and "reused" not in replayed.stdout, replayed.stdout
    assert "did not start already answers" in replayed.stderr
    owner = tmp_path / "swarm" / "startup-1" / "owner"
    assert not (owner.exists() and bool(owner.read_text().strip()))


_CANARY = "qa-canary-7d1e0b"
_STARTUP_RECEIPTS = ("checkout-start", "checkout", "boot", "ready", "doctor-passed")


class _Store:
    def __init__(self, url: str) -> None:
        self.url = url
        self.uploads: list[str] = []
        self.refused: list[str] = []
        self.on_post: Callable[[str], int | None] | None = None


def _form_fields(content_type: str, body: bytes) -> dict[str, bytes]:
    boundary = b"--" + content_type.split("boundary=", 1)[1].strip('"').encode()
    fields = {}
    for part in body.split(boundary)[1:-1]:
        head, _, value = part.removeprefix(b"\r\n").partition(b"\r\n\r\n")
        fields[re.search(rb'name="([^"]+)"', head)[1].decode()] = value.removesuffix(b"\r\n")
    return fields


@contextlib.contextmanager
def _upload_store(storage: LabStorage) -> Iterator[_Store]:
    caps: dict[str, int] = {}
    sign = storage.sign_upload

    def capped(key: str, max_bytes: int, expires_s: int) -> Any:
        caps[key] = max_bytes
        return sign(key, max_bytes, expires_s)

    storage.sign_upload = capped
    lock = threading.Lock()

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_POST(self) -> None:
            key, _, query = self.path.removeprefix("/").partition("?")
            fields = _form_fields(self.headers["Content-Type"], self.rfile.read(int(self.headers["Content-Length"])))
            override = store.on_post(key) if store.on_post is not None else None
            if override is not None:
                with lock:
                    store.refused.append(key)
                with contextlib.suppress(BrokenPipeError, ConnectionResetError):
                    self.send_response(override)
                    self.send_header("Content-Length", "0")
                    self.send_header("Connection", "close")
                    self.end_headers()
                return
            ok = (
                query == f"up={SIGNATURE}" and fields.get("key") == key.encode()
                and fields.get("policy") == SIGNATURE.encode() and "file" in fields and len(fields["file"]) <= caps[key]
            )
            with lock:
                if ok:
                    storage.objects[key] = fields["file"]
                (store.uploads if ok else store.refused).append(key)
            self.send_response(204 if ok else 403)
            self.send_header("Content-Length", "0")
            self.send_header("Connection", "close")
            self.end_headers()

        def log_message(self, *args: object) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    store = _Store(f"http://127.0.0.1:{server.server_port}")
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield store
    finally:
        server.shutdown()
        server.server_close()


class _Attempt:
    def __init__(
        self, tmp_path: Path, runner: str, boot: str, url: str, stack: contextlib.ExitStack,
        *, environ: dict[str, str] | None = None,
    ) -> None:
        self.tmp = tmp_path
        self.clone, self.sha = _clone_without_remotes(tmp_path, tag_pr=True)
        self.lab = Lab(tmp_path / "lab", lanes=1, runners=(runner,))
        assert type(self.lab.fakes[runner]) is (
            ClaudeCloudCliAdapter if runner == "claude-cloud" else CursorCloudApiAdapter
        )
        if environ is not None:
            self.lab.worker.environ = environ
            if "ORCH_QA_PROGRESS_ROOT" in environ or runner == "cursor-cloud":
                self.lab.fakes[runner].activity = Activity()
        base = self.lab.run.thread.base.factory
        lane = replace(base.qa.lane, boot=boot, base_url=url, doctor=(f"curl -qfsS -o /dev/null {url}",), recover=None)
        factory = replace(base, qa=replace(base.qa, lane=lane))
        self.lab.worker.factory = lambda repo: factory
        self.lab.current_head = self.sha
        self.lab.silent.add((0, 1))
        self.store = stack.enter_context(_upload_store(self.lab.storage))
        self.lab.enqueue(ids=1, runner=runner, head=self.sha)
        self.lab.tick()
        [launched] = self.lab.launched()
        self.brief = launched.brief
        self.run_id = f"run-784-{runner}"
        self.prefix = lane_prefix(REPO, self.run_id, 1)
        self.swarm, self.wt = tmp_path / "swarm", tmp_path / "wt"
        self.env = {**_GIT_ENV, "QA_SECRET_CANARY": _CANARY}

    def run(
        self, section: str, index: int = 0, *, cwd: Path | None = None,
        rewrite: Callable[[str], str] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        block = brief_block(self.brief, section, index).replace(STORE, self.store.url)
        if rewrite is not None:
            block = rewrite(block)
        return run_script(block, cwd or self.wt, {"/tmp/swarm-833": self.swarm, WORKTREE: self.wt}, env=self.env)

    def startup(self) -> None:
        for section, index, cwd in (
            ("Exact commit", 0, self.clone), ("Boot", 0, None), ("Health check", 0, None), ("Health check", 1, None),
        ):
            done = self.run(section, index, cwd=cwd)
            assert done.returncode == 0, (section, done.stderr)

    def first_scenario_and_verdict(self, url: str) -> None:
        from tests.test_qa_cloud_checkpoints import png

        with urllib.request.urlopen(url, timeout=5) as response:
            assert response.status == 200
        scenario = self.swarm / "worker-1" / "s-1"
        scenario.mkdir(parents=True)
        (scenario / "after-screenshot.png").write_bytes(png())
        (scenario / "pass-test-output.txt").write_text(f"GET {url} answered 200\n")
        (self.swarm / "checkpoint-1-s-1.json").write_text(
            json.dumps({"scenario": "s-1", "result": "verified", "note": "the page answered"})
        )
        for section in ("Evidence", "Verdict checkpoint"):
            done = self.run(section)
            assert done.returncode == 0, (section, done.stderr)

    def hand_over(self) -> None:
        worker = self.swarm / "worker-1"
        artifacts = [
            {"path": path, "sha256": hashlib.sha256(data).hexdigest(), "size": len(data)}
            for path in ("s-1/after-screenshot.png", "s-1/pass-test-output.txt")
            for data in [(worker / path).read_bytes()]
        ]
        (worker / RESULT_NAME).write_text(json.dumps({
            "run_id": self.run_id, "lane": 1, "kind": "head", "commit": self.sha, "base_commit": BASE,
            "method": "fallback-playwright", "status": "PASS", "artifacts": artifacts,
            "scenarios": [{**scenario("s-1", "verified"), "artifacts": artifacts}],
        }))
        done = self.run("Hand-over")
        assert done.returncode == 0, done.stderr

    def packed_bundle(self) -> bytes:
        state = re.search(r"\( s=/tmp/swarm-833/(handover-1-[0-9a-f]{12});", brief_block(self.brief, "Hand-over"))
        assert state is not None
        [bundle] = self.swarm.glob("handover-1-*/bundle-1.tar.gz")
        assert bundle == self.swarm / state[1] / "bundle-1.tar.gz"
        return bundle.read_bytes()

    def startup_uploads(self) -> list[str]:
        return [key.removeprefix(self.prefix + STARTUP_DIR) for key in self.store.uploads if STARTUP_DIR in key]

    def assert_startup_receipts(self) -> None:
        assert self.lab.run.rows("SELECT lane_no, attempt, commit_sha FROM qa_lanes") == [(1, 1, self.sha)]
        assert self.startup_uploads() == [f"{phase}.json" for phase in _STARTUP_RECEIPTS]
        for phase in _STARTUP_RECEIPTS:
            raw = self.lab.storage.objects[f"{self.prefix}{STARTUP_DIR}{phase}.json"]
            assert len(raw) <= STARTUP_RECEIPT_CAP
            assert not any(leak in raw.decode() for leak in (SIGNATURE, _CANARY, str(self.tmp), "http"))
            step, outcome = ("doctor", "passed") if phase == "doctor-passed" else (phase, "ok")
            assert json.loads(raw) == {
                "schema": 1, "run_id": self.run_id, "lane": 1, "attempt": 1, "commit": self.sha,
                "phase": step, "outcome": outcome,
            }

    def lane_row(self) -> LaneRow:
        with self.lab.run.queue.connect() as connection:
            return LaneRow.of(connection.execute("SELECT * FROM qa_lanes").fetchone())


@pytest.fixture
def attempt(tmp_path: Path, _qa_runner_backend: str) -> Iterator[Callable[..., _Attempt]]:
    with contextlib.ExitStack() as stack:
        yield lambda boot, url, **kwargs: _Attempt(tmp_path, _qa_runner_backend, boot, url, stack, **kwargs)


def _service_boot(service: str, port: int, counter: Path, pid: Path, *, server: str | None = None) -> str:
    url = f"http://127.0.0.1:{port}/"
    server = server or _python_server(port)
    return f"echo booted >> {counter}; " + (
        f"echo $$ > {pid}; exec {server}" if service == "long-lived" else
        f"{server} </dev/null >/dev/null 2>&1 & echo $! > {pid}; "
        f"until curl -qs -o /dev/null {url}; do sleep 0.2; done"
    )


@pytest.mark.parametrize("_qa_runner_backend", ["claude-cloud", "cursor-cloud"], indirect=True)
@pytest.mark.parametrize("service", ["long-lived", "finite"])
def test_launch_contract_carries_one_signed_attempt_from_checkout_to_bundle(
    tmp_path: Path, attempt: Callable[[str, str], _Attempt], service: str,
) -> None:
    port, counter, pid = free_port(), tmp_path / "boots", tmp_path / "server.pid"
    url = f"http://127.0.0.1:{port}/"
    lane = attempt(_service_boot(service, port, counter, pid), url)
    lab = lane.lab
    try:
        lane.startup()
        assert _git("rev-parse", "HEAD", cwd=lane.wt) == lane.sha
        replayed = lane.run("Boot")
        assert replayed.returncode == 0 and "reused" in replayed.stdout, replayed.stderr
        assert counter.read_text() == "booted\n"
        lane.assert_startup_receipts()
        row = lane.lane_row()
        assert {
            name: _startup_receipt(json.dumps(payload).encode(), row, name)
            for name, payload in _receipts(lane.brief).items()
        } == _STARTUP_STAGES

        lab.tick()
        assert [row[3] for row in lab.lanes()] == ["running"] and lab.posted == {}
        assert _checkpoint_pairs(lane.lane_row(), REPO, lab.storage)[1] == {}

        lane.first_scenario_and_verdict(url)
        lane.hand_over()
    finally:
        _kill(pid)

    after = [key.removeprefix(lane.prefix) for key in lane.store.uploads if STARTUP_DIR not in key]
    heartbeat = "live/heartbeat/attempt-1.txt"
    assert (heartbeat in after) is (_backend() == "claude-cloud")
    assert [key for key in after if key != heartbeat] == [
        "live/s-1.png", "live/s-1.json", VERDICT_NAME, RESULT_NAME, BUNDLE_NAME
    ]
    assert lane.store.refused == []
    assert verdict_checkpoint(lane.run_id, 1, lane.sha, storage=lab.storage, repo=REPO) is True
    lab.tick(2)

    assert [row[3] for row in lab.lanes()] == ["reported"]
    assert lab.header()["result"] == "PASS"
    startup = lane.swarm / "startup-1"
    assert sorted(p.name for p in startup.iterdir()) == sorted(
        ["boot.log", "owner", *(f"{phase}.json" for phase in _STARTUP_RECEIPTS)]
    )
    uploaded = lab.storage.objects[lane.prefix + BUNDLE_NAME]
    assert uploaded == lane.packed_bundle()
    with tarfile.open(fileobj=io.BytesIO(uploaded), mode="r:gz") as tar:
        assert sorted(tar.getnames()) == [
            ".", "./result.json", "./s-1", "./s-1/after-screenshot.png", "./s-1/pass-test-output.txt",
        ]
    folder = lane_dir(lab.root, REPO, "784", lane.run_id, 1)
    manifest = json.loads((folder / MANIFEST_NAME).read_text())
    assert manifest["mismatches"] == [] and manifest["commit"] == lane.sha
    assert [item["path"] for item in manifest["files"]] == [
        RESULT_NAME, "s-1/after-screenshot.png", "s-1/pass-test-output.txt",
    ]
    assert "startup" not in json.dumps(manifest)
    assert_no_signed_link(lab)
    assert not any(_CANARY in text for text in [*lab.logs, *(body for _, body in lab.posted.values())])


@pytest.mark.parametrize("_qa_runner_backend", ["claude-cloud", "cursor-cloud"], indirect=True)
@pytest.mark.parametrize("stop_after", ["doctor", "verdict"])
def test_launch_contract_stays_blocked_without_the_final_handoff(
    tmp_path: Path, attempt: Callable[[str, str], _Attempt], _qa_runner_backend: str, stop_after: str,
) -> None:
    port, counter, pid = free_port(), tmp_path / "boots", tmp_path / "server.pid"
    url = f"http://127.0.0.1:{port}/"
    lane = attempt(_service_boot("long-lived", port, counter, pid), url)
    lab = lane.lab
    try:
        lane.startup()
        if stop_after == "verdict":
            lane.first_scenario_and_verdict(url)
    finally:
        _kill(pid)
    lane.assert_startup_receipts()
    assert not any(key.endswith((RESULT_NAME, BUNDLE_NAME)) for key in lab.storage.objects)
    lab.fakes[_qa_runner_backend].end(lab.agent_id(1))
    lab.tick(2)

    reason = "handover-ended" if stop_after == "verdict" else "ended-without-result"
    assert [row[3:5] for row in lab.lanes()] == [("gap", reason)]
    assert lab.run.rows("SELECT result FROM qa_lanes") == [(None,)]
    assert lab.header()["result"] == "BLOCKED"
    assert not lane_dir(lab.root, REPO, "784", lane.run_id, 1).exists()
    if stop_after == "doctor":
        assert _checkpoint_pairs(lane.lane_row(), REPO, lab.storage)[1] == {}
    assert_no_signed_link(lab)


@pytest.mark.parametrize("_qa_runner_backend", ["claude-cloud", "cursor-cloud"], indirect=True)
def test_launch_contract_refuses_readiness_from_an_unrelated_listener(
    tmp_path: Path, replay_root: Path, attempt: Callable[..., _Attempt], _qa_runner_backend: str,
) -> None:
    counter = tmp_path / "boots"
    env = {telemetry.REPLAY_ROOT_ENV: str(replay_root), "ORCH_QA_PROGRESS_ROOT": str(replay_root)}
    with _stranger(0, _HealthyStranger) as port:
        url = f"http://127.0.0.1:{port}/"
        lane = attempt(f"echo booted >> {counter}; echo ready", url, environ=env)
        lab = lane.lab
        exact = lane.run("Exact commit", cwd=lane.clone)
        assert exact.returncode == 0, exact.stderr
        booted = lane.run("Boot")
        with urllib.request.urlopen(url, timeout=5) as response:
            assert response.status == 200 and response.read() == b"stranger"

    assert booted.returncode != 0 and "did not start already answers" in booted.stderr
    assert not counter.exists() and not (lane.swarm / "startup-1" / "owner").exists()
    assert lane.startup_uploads() == ["checkout-start.json", "checkout.json", "boot.json"]
    raw_boot = lab.storage.objects[f"{lane.prefix}{STARTUP_DIR}boot.json"]
    assert len(raw_boot) <= STARTUP_RECEIPT_CAP
    assert json.loads(raw_boot) == {
        "schema": 1, "run_id": lane.run_id, "lane": 1, "attempt": 1, "commit": lane.sha,
        "phase": "boot", "outcome": "refused",
    }

    row = lane.lane_row()
    lab.worker.stream_activity()
    saved = _saved_startup(lab, row)
    assert diagnose(saved).stage == "boot-refused"
    assert Milestone.BOOT_REFUSED in saved.observed
    assert Milestone.BOOT_STARTED not in saved.observed and Milestone.APP_READY not in saved.observed
    lab.fakes[_qa_runner_backend].end(lab.agent_id(1))
    lab.tick(2)

    assert [r[3:5] for r in lab.lanes()] == [("gap", "ended-without-result")]
    assert lab.run.rows("SELECT result FROM qa_lanes") == [(None,)]
    assert lab.header()["result"] == "BLOCKED"
    assert _checkpoint_pairs(lane.lane_row(), REPO, lab.storage)[1] == {}
    assert not lane_dir(lab.root, REPO, "784", lane.run_id, 1).exists()
    _assert_private_startup(lab, _qa_runner_backend, replay_root)

    logs = "\n".join(lab.logs)
    assert "stalled at boot-refused;" in logs
    progress_path = qa_lane_progress.ProgressRecorder(lab.run.queue.path.parent / "qa-progress").path_for(
        qa_lane_progress.Attempt(row.lane_id, row.run_id, row.attempt, row.runner)
    )
    progress_text = progress_path.read_text()
    for text in (logs, progress_text):
        for leaked in ('"refused"', '"phase"', lane.sha, str(port), url, _CANARY, SIGNATURE):
            assert leaked not in text
    assert_no_signed_link(lab)


@pytest.mark.parametrize("_qa_runner_backend", ["claude-cloud", "cursor-cloud"], indirect=True)
def test_boot_refusal_positive_controls(
    tmp_path: Path, replay_root: Path, attempt: Callable[..., _Attempt], _qa_runner_backend: str,
) -> None:
    port, counter, pid = free_port(), tmp_path / "boots", tmp_path / "server.pid"
    url = f"http://127.0.0.1:{port}/"
    env = {telemetry.REPLAY_ROOT_ENV: str(replay_root), "ORCH_QA_PROGRESS_ROOT": str(replay_root)}
    lane = attempt(_service_boot("long-lived", port, counter, pid), url, environ=env)
    lab = lane.lab
    try:
        lane.startup()
        raw_boot = lab.storage.objects[f"{lane.prefix}{STARTUP_DIR}boot.json"]
        assert json.loads(raw_boot)["outcome"] == "ok"
        lab.worker.stream_activity()
        saved = _saved_startup(lab, lane.lane_row())
        assert saved.reached == Milestone.DOCTOR_PASSED and Milestone.BOOT_REFUSED not in saved.observed
        assert diagnose(saved).stage == "doctor-without-checkpoint"

        uploads_before = list(lane.store.uploads)
        replayed = lane.run("Boot")
        assert replayed.returncode == 0 and "reused" in replayed.stdout, replayed.stderr
        assert lane.store.uploads == uploads_before
        assert counter.read_text() == "booted\n"
        assert json.loads(lab.storage.objects[f"{lane.prefix}{STARTUP_DIR}boot.json"])["outcome"] == "ok"
        _assert_private_startup(lab, _qa_runner_backend, replay_root)
    finally:
        _kill(pid)


@pytest.mark.parametrize("_qa_runner_backend", ["claude-cloud", "cursor-cloud"], indirect=True)
@pytest.mark.parametrize("case", [
    "stopped",
    "refusal dropped",
    "boot, later dropped",
    "refused",
    "wrong attempt",
    "wrong revision",
    "wrong lane",
    "malformed outcome",
    "malformed extra key",
    "conflicting",
])
def test_boot_refusal_is_distinguishable_from_silence_after_checkout(
    tmp_path: Path, replay_root: Path, attempt: Callable[..., _Attempt], _qa_runner_backend: str, case: str,
) -> None:
    lane_boots = case in ("stopped", "boot, later dropped", "conflicting")
    stranger = contextlib.nullcontext() if lane_boots else _stranger(0, _HealthyStranger)
    with stranger as held_port:
        _boot_refusal_case(tmp_path, replay_root, attempt, _qa_runner_backend, case, held_port or free_port())


def _boot_refusal_case(
    tmp_path: Path, replay_root: Path, attempt: Callable[..., _Attempt], _qa_runner_backend: str, case: str, port: int,
) -> None:
    counter, pid = tmp_path / "boots", tmp_path / "server.pid"
    url = f"http://127.0.0.1:{port}/"
    env = {telemetry.REPLAY_ROOT_ENV: str(replay_root), "ORCH_QA_PROGRESS_ROOT": str(replay_root)}
    boot_cmd = (
        _service_boot("long-lived", port, counter, pid)
        if case in ("boot, later dropped", "conflicting")
        else f"echo booted >> {counter}; echo ready"
    )
    lane = attempt(boot_cmd, url, environ=env)
    lab = lane.lab
    try:
        if case == "refusal dropped":
            lane.store.on_post = lambda key: 403 if key.endswith("/startup/boot.json") else None
        elif case == "boot, later dropped":
            lane.store.on_post = (
                lambda key: 403
                if STARTUP_DIR in key and not key.endswith(("/startup/checkout-start.json", "/startup/checkout.json"))
                else None
            )
        elif case == "conflicting":
            lane.store.on_post = lambda key: 403 if key.endswith("/startup/ready.json") else None

        exact = lane.run("Exact commit", cwd=lane.clone)
        assert exact.returncode == 0, exact.stderr

        if case == "stopped":
            expected_stage = "checkout-without-boot"
        elif case == "boot, later dropped":
            booted = lane.run("Boot")
            assert booted.returncode == 0, booted.stderr
            assert counter.read_text() == "booted\n"
            with urllib.request.urlopen(url, timeout=5) as response:
                assert response.status == 200
            assert lane.startup_uploads() == ["checkout-start.json", "checkout.json"]
            expected_stage = "checkout-without-boot"
        elif case == "conflicting":
            booted = lane.run("Boot")
            assert booted.returncode == 0, booted.stderr
            lab.worker.stream_activity()
            before_conflict = _saved_startup(lab, lane.lane_row())
            assert Milestone.BOOT_STARTED in before_conflict.observed
            _kill(pid)
            for _ in range(50):
                with contextlib.suppress(OSError), socket.create_connection(("127.0.0.1", port), timeout=0.2):
                    time.sleep(0.1)
                    continue
                break
            (lane.swarm / "startup-1" / "owner").unlink()
            with _stranger(port, _HealthyStranger):
                refused = lane.run("Boot")
            assert refused.returncode == 1 and "did not start already answers" in refused.stderr
            assert json.loads(lab.storage.objects[f"{lane.prefix}{STARTUP_DIR}boot.json"])["outcome"] == "refused"
            expected_stage = "boot-without-ready"
        else:
            rewrites: dict[str, Callable[[str], str]] = {
                "wrong attempt": lambda block: block.replace('"attempt":1', '"attempt":2'),
                "wrong revision": lambda block: block.replace(lane.sha, BASE),
                "wrong lane": lambda block: block.replace('"lane":1', '"lane":2'),
                "malformed outcome": lambda block: block.replace("boot_receipt refused", "boot_receipt Refused"),
                "malformed extra key": lambda block: block.replace('"outcome":"%s"}', '"outcome":"%s","extra":1}'),
            }
            booted = lane.run("Boot", rewrite=rewrites.get(case))
            with urllib.request.urlopen(url, timeout=5) as response:
                assert response.status == 200
            assert booted.returncode == 1 and "did not start already answers" in booted.stderr
            assert not counter.exists() and not (lane.swarm / "startup-1" / "owner").exists()
            expected_uploads = (
                ["checkout-start.json", "checkout.json"]
                if case == "refusal dropped"
                else ["checkout-start.json", "checkout.json", "boot.json"]
            )
            assert lane.startup_uploads() == expected_uploads
            expected_stage = "boot-refused" if case == "refused" else "checkout-without-boot"

        row = lane.lane_row()
        lab.worker.stream_activity()
        lab.tick()
        lab.worker.stream_activity()
        progress_dir = lab.run.queue.path.parent / "qa-progress"
        attempt_key = qa_lane_progress.Attempt(row.lane_id, row.run_id, row.attempt, row.runner)
        reconstructed = qa_lane_progress.ProgressRecorder(progress_dir).load(attempt_key)
        diagnosis = diagnose(reconstructed)
        assert diagnosis.stage == expected_stage
        if case == "conflicting":
            assert Milestone.BOOT_STARTED in reconstructed.observed and Milestone.BOOT_REFUSED not in reconstructed.observed
        else:
            assert diagnosis.intervals["boot"] == "unknown:not-reached"
            assert Milestone.BOOT_STARTED not in reconstructed.observed
            assert (Milestone.BOOT_REFUSED in reconstructed.observed) is (case == "refused")

        progress_path = qa_lane_progress.ProgressRecorder(progress_dir).path_for(attempt_key)
        snapshot = progress_path.read_bytes()
        observed_before = set(json.loads(snapshot)["observed"])
        for _ in range(2):
            lab.worker.stream_activity()
            lab.tick()
            assert progress_path.read_bytes() == snapshot
            assert set(json.loads(progress_path.read_bytes())["observed"]) == observed_before
        _assert_private_startup(lab, _qa_runner_backend, replay_root)
    finally:
        _kill(pid)


@pytest.mark.parametrize("_qa_runner_backend", ["claude-cloud", "cursor-cloud"], indirect=True)
@pytest.mark.parametrize("private", [True, False], ids=["private", "full"])
def test_startup_fault_injection_preserves_handover_budget_evidence_and_pass_verdict(
    tmp_path: Path, replay_root: Path, attempt: Callable[[str, str], _Attempt],
    private: bool, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from lib import qa_cloud

    runner = _backend()
    port, counter, pid = free_port(), tmp_path / "boots", tmp_path / "server.pid"
    url = f"http://127.0.0.1:{port}/"
    env = {telemetry.REPLAY_ROOT_ENV: str(replay_root)}
    if private:
        env["ORCH_QA_PROGRESS_ROOT"] = str(replay_root)
    lane = attempt(_service_boot("long-lived", port, counter, pid), url, environ=env)
    lab = lane.lab
    assert lane.brief.count("--connect-timeout 5 --max-time 10") == len(STARTUP_PHASES)

    stalled = threading.Event()
    release_stall = threading.Event()

    def inject_post_faults(key: str) -> int | None:
        if key.endswith("/startup/checkout-start.json"):
            return 403
        if key.endswith("/startup/boot.json"):
            return 500
        if key.endswith("/startup/ready.json"):
            stalled.set()
            release_stall.wait(5)
            return 504
        return None

    lane.store.on_post = inject_post_faults
    try:
        assert lane.run("Exact commit", cwd=lane.clone).returncode == 0
        boot = lane.run("Boot", rewrite=lambda block: block.replace("--max-time 10", "--max-time 1"))
        assert boot.returncode == 0, boot.stderr
        assert stalled.is_set()
        release_stall.set()
        assert lane.run("Health check", 0).returncode == 0
        assert lane.run("Health check", 1).returncode == 0
        assert lane.startup_uploads() == ["checkout.json", "doctor-passed.json"]
        refused = {k.removeprefix(lane.prefix + STARTUP_DIR) for k in lane.store.refused}
        assert {"boot.json", "checkout-start.json"} <= refused
        assert f"{lane.prefix}{STARTUP_DIR}ready.json" not in lab.storage.objects
        lab.worker.stream_activity()
        row = lane.lane_row()
        assert (_saved_startup(lab, row).reached, _saved_startup(lab, row).observer) == (
            Milestone.DOCTOR_PASSED, "available"
        )
        lane.first_scenario_and_verdict(url)
        lane.hand_over()
    finally:
        release_stall.set()
        _kill(pid)

    lab.tick(2)
    assert [row[3] for row in lab.lanes()] == ["reported"]
    assert lab.header()["result"] == "PASS"
    uploaded = lab.storage.objects[lane.prefix + BUNDLE_NAME]
    assert uploaded == lane.packed_bundle()
    with tarfile.open(fileobj=io.BytesIO(uploaded), mode="r:gz") as tar:
        assert sorted(tar.getnames()) == [
            ".", "./result.json", "./s-1", "./s-1/after-screenshot.png", "./s-1/pass-test-output.txt",
        ]
        tar_hashes = {
            member.name.removeprefix("./"): hashlib.sha256(tar.extractfile(member).read()).hexdigest()
            for member in tar.getmembers() if member.isfile()
        }
    worker_dir = lane.swarm / "worker-1"
    assert tar_hashes == {
        path: hashlib.sha256((worker_dir / path).read_bytes()).hexdigest()
        for path in (RESULT_NAME, "s-1/after-screenshot.png", "s-1/pass-test-output.txt")
    }
    folder = lane_dir(lab.root, REPO, "784", lane.run_id, 1)
    manifest = json.loads((folder / MANIFEST_NAME).read_text())
    assert manifest["mismatches"] == [] and manifest["commit"] == lane.sha
    assert {item["path"]: item["sha256"] for item in manifest["files"]} == {
        path: hashlib.sha256((folder / path).read_bytes()).hexdigest()
        for path in (RESULT_NAME, "s-1/after-screenshot.png", "s-1/pass-test-output.txt")
    }
    assert "startup" not in json.dumps(manifest)
    assert_no_signed_link(lab)
    assert not any(_CANARY in text for text in [*lab.logs, *(body for _, body in lab.posted.values())])

    wlab = Lab(tmp_path / "worker", lanes=1, runners=(runner,))
    wlab.worker.environ = {telemetry.REPLAY_ROOT_ENV: str(replay_root)}
    if private:
        wlab.worker.environ["ORCH_QA_PROGRESS_ROOT"] = str(replay_root)
    if private or runner == "cursor-cloud":
        wlab.fakes[runner].activity = Activity()
    wlab.silent.add((0, 1))
    wlab.enqueue(ids=1, ticket="784", runner=runner)
    wlab.enqueue(ids=1, ticket="785", runner=runner)
    wlab.tick()
    [row_ok] = wlab.worker._lanes(f"run-784-{runner}")
    [row_hang] = wlab.worker._lanes(f"run-785-{runner}")
    receipts_ok = {k: json.dumps(v).encode() for k, v in _receipts(wlab.launched()[0].brief).items()}
    ok_prefix = lane_prefix(REPO, row_ok.run_id, 1) + STARTUP_DIR
    wlab.storage.objects[f"{ok_prefix}checkout.json"] = b"{"
    wlab.storage.objects[f"{ok_prefix}boot.json"] = (STREAM_SECRET + "x" * STARTUP_RECEIPT_CAP).encode()
    wlab.storage.objects[f"{ok_prefix}ready.json"] = receipts_ok["ready"]

    base_list = wlab.storage.list_keys
    base_fetch = wlab.storage.fetch

    def failing_list(prefix: str) -> list[str]:
        raise StorageError(f"list {prefix}: HTTP 503")

    def failing_record(*args: object, **kwargs: object) -> object:
        raise OSError("progress disk full")

    with monkeypatch.context() as fault1:
        fault1.setattr(wlab.storage, "list_keys", failing_list)
        fault1.setattr(wlab.worker.progress, "record", failing_record)
        fault1.setattr(wlab.worker.progress, "mark_unavailable", failing_record)
        wlab.worker.stream_activity()
    assert any("qa progress: OSError" in line for line in wlab.logs)
    assert wlab.worker._lanes(row_ok.run_id)[0].state == "running"

    def failing_fetch(key: str, dest: Path, cap: int) -> bool:
        if key == f"{ok_prefix}ready.json":
            raise StorageError(f"fetch {key}: HTTP 503")
        return base_fetch(key, dest, cap)

    wlab.tick()
    with monkeypatch.context() as fault2:
        fault2.setattr(wlab.storage, "fetch", failing_fetch)
        wlab.worker.stream_activity()
    assert wlab.worker._lanes(row_ok.run_id)[0].state == "running"
    assert len(wlab.launched()) == 2

    hang_entered = threading.Event()
    hang_release = threading.Event()
    hang_prefix = lane_prefix(REPO, row_hang.run_id, 1)

    def hang_sibling(prefix: str) -> list[str]:
        if prefix.startswith(hang_prefix):
            hang_entered.set()
            hang_release.wait(5)
        return base_list(prefix)

    orig_report = wlab.report
    wlab.report = lambda row: None if row.run_id == row_hang.run_id else orig_report(row)
    wlab.silent.discard((0, 1))
    monkeypatch.setattr(qa_cloud, "TELEMETRY_FINISH_TIMEOUT", 0.05)
    monkeypatch.setattr(wlab.storage, "list_keys", hang_sibling)
    wlab.fakes[runner].end(row_hang.agent_id)
    wlab.run.now[0] = row_ok.started_at + 290
    try:
        began = time.monotonic()
        wlab.worker.tick()
        assert time.monotonic() - began < 1.0
        assert hang_entered.is_set()
        wlab.run.now[0] = row_ok.started_at + 295
        wlab.worker.tick()
    finally:
        hang_release.set()

    assert len(wlab.launched()) == 2
    assert [(r.attempt, r.state, r.reason) for r in wlab.worker._lanes(row_ok.run_id)] == [(1, "reported", None)]
    assert [(r.attempt, r.state, r.reason) for r in wlab.worker._lanes(row_hang.run_id)] == [
        (1, "gap", "ended-without-result")
    ]
    ok_comments = [body for _, body in wlab.posted.values() if row_ok.run_id in body]
    assert len(ok_comments) == 1 and parse_comment(ok_comments[0]).as_dict()["result"] == "PASS"
    ok_folder = lane_dir(wlab.root, REPO, "784", row_ok.run_id, 1)
    ok_manifest = json.loads((ok_folder / MANIFEST_NAME).read_text())
    assert ok_manifest["mismatches"] == [] and "startup" not in json.dumps(ok_manifest)
    ok_bundle = wlab.storage.objects[lane_prefix(REPO, row_ok.run_id, 1) + BUNDLE_NAME]
    with tarfile.open(fileobj=io.BytesIO(ok_bundle), mode="r:gz") as tar:
        tar_files = [member.name.removeprefix("./") for member in tar.getmembers() if member.isfile()]
        assert tar_files and not any("startup" in name for name in tar.getnames())
    assert {item["path"]: item["sha256"] for item in ok_manifest["files"]} == {
        item["path"]: hashlib.sha256((ok_folder / item["path"]).read_bytes()).hexdigest()
        for item in ok_manifest["files"]
    }
    assert set(tar_files) <= {item["path"] for item in ok_manifest["files"]}
    assert_no_signed_link(wlab)
    assert STREAM_SECRET not in str(wlab.logs)


def _signed_lab(tmp_path: Path, runner: str = "claude-cloud", *, lanes: int = 1, gate: str = "report") -> Lab:
    lab = Lab(tmp_path, lanes=lanes, runners=(runner,), gate=gate)
    s3 = _s3_storage(endpoint="https://store.example")
    lab.storage.sign_upload = s3.sign_upload
    lab.storage.sign_download = s3.sign_download
    return lab


_LANE_KEY = re.compile(r"qa/factory/run-784-(?:claude|cursor)-cloud/lane-1/([^\s'\"?]+)")


def _required_content(brief: str) -> tuple[set[str], set[str], list[str]]:
    keys = [key for key in _LANE_KEY.findall(brief) if not key.startswith("live/startup/")]
    return brief_ids(brief), set(re.findall(r"\bac-[0-9]+\b", brief)), sorted(keys)


def _assert_carries_every_required_item(brief: str, ids: int) -> None:
    scenario_ids, criteria, keys = _required_content(brief)
    assert scenario_ids == {s_id(f"qa-{n}") for n in range(1, ids + 1)}
    assert criteria == {f"ac-{n}" for n in range(1, ids + 1)}
    checkpoints = [f"live/{s_id(f'qa-{n}')}.{ext}" for n in range(1, ids + 1) for ext in ("json", "png")]
    assert keys == sorted(["bundle.tar.gz", "result.json", "verdict.json", *checkpoints])


def test_long_cloud_lane_brief_fits_one_launch_argument(tmp_path: Path) -> None:
    lab = _signed_lab(tmp_path)
    lab.enqueue(ids=37)
    lab.tick()

    [lane] = lab.launched()
    assert len(lane.brief.encode()) <= 131071
    assert _receipts(lane.brief) == {} and "--max-time 10" not in lane.brief
    _assert_carries_every_required_item(lane.brief, 37)


def _refusal_lines(lab: Lab) -> list[str]:
    return [line for line in lab.logs if "refused" in line or "startup" in line]


def _assert_redacted(lab: Lab, tmp_path: Path) -> None:
    assert_no_signed_link(lab)
    secrets = [str(tmp_path), "https://", "store.example", "the page shows its title"]
    secrets += [value for value in os.environ.values() if len(value) >= 8]
    assert [line for line in _refusal_lines(lab) if any(secret in line for secret in secrets)] == []


@pytest.mark.parametrize("size", [131071, 131072, 131073])
def test_brief_cap_replay_refuses_when_still_too_large(tmp_path: Path, size: int) -> None:
    probe = _signed_lab(tmp_path / "probe")
    probe.enqueue(ids=37)
    probe.tick()
    pad_bytes = size - len(probe.launched()[0].brief.encode())
    pad = "é" * (pad_bytes // 2) + "a" * (pad_bytes % 2)

    lab = _signed_lab(tmp_path / "run")
    lab.enqueue(ids=37, pad=pad)
    lab.tick()

    if size == 131071:
        [lane] = lab.launched()
        assert len(lane.brief.encode()) == size and pad in lane.brief
        _assert_carries_every_required_item(lane.brief, 37)
        return
    assert lab.launched() == []
    assert lab.lanes() == [(0, "head", 1, "gap", "launch-failed:BriefTooLarge", "claude-cloud")]
    assert lab.run.rows("SELECT launch_called_at, agent_id FROM qa_lanes") == [(None, None)]
    assert [(p["reached"], p["observed"]) for p in load_progress(lab.run.queue.path.parent / "qa-progress")] == [
        (None, {})
    ]
    assert _refusal_lines(lab) == [
        f"qa lane 1 of run-784-claude-cloud attempt 1: brief refused before launch on claude-cloud: "
        f"brief is {size} bytes; one claude launch argument holds at most 131071"
    ]
    lab.tick(2)
    assert lab.launched() == []
    assert lab.header()["result"] != "PASS"
    assert lab.run.rows("SELECT * FROM qa_runner_backoff") == []
    assert lab.run.rows("SELECT * FROM qa_runner_failures") == []
    assert lab.run.rows("SELECT event FROM job_events WHERE event = 'qa-runner-moved'") == []
    _assert_redacted(lab, tmp_path)


def test_brief_cap_replay_38_scenarios_never_launches(tmp_path: Path) -> None:
    lab = _signed_lab(tmp_path)
    lab.enqueue(ids=38)
    lab.tick(3)

    assert lab.launched() == []
    assert [row[3:] for row in lab.lanes()] == [("gap", "launch-failed:BriefTooLarge", "claude-cloud")]
    assert lab.header()["result"] != "PASS"
    assert lab.run.rows("SELECT * FROM qa_runner_failures") == []


def test_brief_cap_replay_38_scenarios_never_reaches_the_helper(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.test_qa_claude_cloud import _bot_transport, _requests, _ssh_runner

    transport, _state = _bot_transport(tmp_path / "helper")
    dispatch = transport.exchange

    def lose_every_reply(argv: Sequence[str], *, timeout: float, input: bytes = b"") -> Exchanged:
        dispatch(argv, timeout=timeout, input=input)
        return Exchanged(255, b"", "Connection closed")

    monkeypatch.setattr(transport, "exchange", lose_every_reply)
    lab = _signed_lab(tmp_path / "lab", gate="block")
    lab.fakes["claude-cloud"] = _ssh_runner(
        tmp_path / "helper", transport, environments={"full-stack": "ccpool_full_stack"}
    )
    lab.worker = lab.new_worker()
    lab.enqueue(ids=38)
    lab.tick(14)

    assert _requests(transport, "launch") == []
    assert [row[3:] for row in lab.lanes()] == [("gap", "launch-failed:BriefTooLarge", "claude-cloud")]
    assert lab.run.rows("SELECT * FROM qa_runner_failures") == []
    assert lab.run.rows("SELECT * FROM qa_runner_backoff") == []
    assert lab.run.rows("SELECT event FROM job_events WHERE event = 'qa-requeued'") == []


def test_brief_visibility_replay_cursor_keeps_startup_receipts(tmp_path: Path) -> None:
    briefs = {}
    for runner in ("claude-cloud", "cursor-cloud"):
        lab = _signed_lab(tmp_path / runner, runner)
        qa = lab.run.thread.base.factory.qa
        lab.enqueue(ids=37, runner=runner)
        lab.tick()
        [lane] = lab.launched()
        briefs[runner] = lane.brief
        assert lab.run.thread.base.factory.qa == qa

    assert _receipts(briefs["claude-cloud"]) == {}
    assert sorted(_receipts(briefs["cursor-cloud"])) == sorted(STARTUP_PHASES)
    assert _required_content(briefs["claude-cloud"]) == _required_content(briefs["cursor-cloud"])
    _assert_carries_every_required_item(briefs["cursor-cloud"], 37)


def test_brief_visibility_replay_omission_differs_from_missing_milestone(tmp_path: Path) -> None:
    stalls = {}
    for ids in (37, 2):
        lab = _signed_lab(tmp_path / str(ids))
        lab.enqueue(ids=ids)
        lab.silent.add((0, 1))
        lab.tick()
        receipts = _receipts(lab.launched()[0].brief)
        assert sorted(receipts) == ([] if ids == 37 else sorted(STARTUP_PHASES))
        lab.fakes["claude-cloud"].end(lab.agent_id(1))
        lab.tick(2)
        assert [row[3:5] for row in lab.lanes()] == [("gap", "ended-without-result")]
        stalls[ids] = _refusal_lines(lab)
        if ids == 37:
            _restart(lab)
            [row] = lab.worker._lanes("run-784-claude-cloud")
            lab.worker._log_stall(row)
            assert lab.logs[-1].endswith(" evidence=omitted startup=omitted:argument-cap")
        _assert_redacted(lab, tmp_path)

    omitted, [requested] = stalls[37], stalls[2]
    assert omitted[0] == (
        "qa lane 1 of run-784-claude-cloud attempt 1: startup receipts omitted by design (argument-cap); "
        "startup milestones are not expected"
    )
    [omitted_stall] = omitted[1:]
    assert omitted_stall.endswith(" startup=omitted:argument-cap")
    assert requested.endswith(" startup=requested")
    assert omitted_stall.removesuffix(" startup=omitted:argument-cap").split(";")[0] == (
        requested.removesuffix(" startup=requested").split(";")[0]
    )


def _crash_after_launch(lab: Lab) -> None:
    fake = lab.fakes["claude-cloud"]
    launch = fake.launch

    def launch_then_crash(lane):
        launch(lane)
        raise SystemExit("worker killed")

    fake.launch = launch_then_crash
    with pytest.raises(SystemExit):
        lab.tick()
    fake.launch = launch


def _restart_with_longer_boot(lab: Lab) -> None:
    base = lab.run.thread.base.factory
    lane = replace(base.qa.lane, boot=f"{base.qa.lane.boot}\ntrue")
    factory = replace(base, qa=replace(base.qa, lane=lane))
    lab.worker = lab.new_worker()
    lab.worker.factory = lambda repo: factory


@pytest.mark.parametrize("ids", [34, 37])
def test_recovery_adopts_a_launched_session_whose_fresh_render_no_longer_fits(tmp_path: Path, ids: int) -> None:
    probe = _signed_lab(tmp_path / "probe")
    probe.enqueue(ids=ids)
    probe.tick()
    [unpadded] = probe.launched()
    lab = _signed_lab(tmp_path / "run")
    lab.enqueue(ids=ids, pad="x" * (131071 - len(unpadded.brief.encode())))
    lab.silent.add((0, 1))
    _crash_after_launch(lab)
    [original] = lab.launched()
    assert len(original.brief.encode()) == 131071
    assert bool(_receipts(original.brief)) is (ids == 34)

    _restart_with_longer_boot(lab)
    lab.tick()

    assert lab.run.rows("SELECT state, agent_id, launch_called_at IS NOT NULL FROM qa_lanes") == [
        ("running", lab.agent_id(1), 1)
    ]
    assert lab.launched() == [original]
    lab.tick(13)
    assert lab.fakes["claude-cloud"].stopped == [lab.agent_id(1)]
    assert [row[3] for row in lab.lanes()] == ["timed-out"]
    assert not [line for line in lab.logs if "refused" in line or "omitted by design" in line]
    stalls = [line for line in lab.logs if " startup=" in line]
    assert stalls and all(line.endswith(" startup=unknown") for line in stalls)
    _assert_redacted(lab, tmp_path)


@pytest.mark.parametrize("ids", [34, 37])
def test_restart_after_a_crash_before_launch_reports_the_fresh_send(tmp_path: Path, ids: int) -> None:
    lab = _signed_lab(tmp_path)
    lab.enqueue(ids=ids)
    lab.silent.add((0, 1))

    def crash(*_args):
        raise SystemExit("worker killed")

    lab.worker._lane = crash
    with pytest.raises(SystemExit):
        lab.tick()
    assert lab.launched() == []
    assert lab.run.rows("SELECT launch_called_at IS NOT NULL FROM qa_lanes") == [(1,)]

    lab.fakes["claude-cloud"] = _runner_double("claude-cloud", tmp_path / "restarted")
    lab.worker = lab.new_worker()
    lab.tick(14)

    [lane] = lab.launched()
    sent = "requested" if ids == 34 else "omitted:argument-cap"
    assert bool(_receipts(lane.brief)) is (ids == 34)
    stalls = [line for line in lab.logs if " startup=" in line]
    assert stalls and all(line.endswith(f" startup={sent}") for line in stalls)
    omitted = [line for line in lab.logs if "omitted by design" in line]
    assert len(omitted) == (ids == 37)
    _assert_redacted(lab, tmp_path)


def test_cancel_after_a_crash_before_an_oversized_launch_frees_the_lane(tmp_path: Path) -> None:
    lab = _signed_lab(tmp_path, gate="block")
    lab.run.post("r1", ready(HEAD_A, body=scenarios(*(f"qa-{n}" for n in range(1, 39)), pack="demo")), head=HEAD_A)
    lab.run.poll()

    def crash(*_args):
        raise SystemExit("worker killed")

    lab.worker._lane = crash
    with pytest.raises(SystemExit):
        lab.tick()
    assert lab.run.rows("SELECT state, launch_called_at IS NOT NULL FROM qa_lanes") == [("launching", 1)]

    _cancel_by_new_head(lab)
    lab.worker = lab.new_worker()
    lab.tick(4)

    assert lab.launched() == []
    assert [line for line in lab.logs if "stop failed" in line] == []
    assert lab.run.rows("SELECT state FROM qa_lanes") == [("cancelled",)]


def test_brief_refusal_beside_a_real_outage_charges_the_outage(tmp_path: Path) -> None:
    lab = _signed_lab(tmp_path, lanes=3)
    lab.enqueue(ids=38, regression=tuple(f"qa-{n}" for n in range(1, 39)))
    lab.tick()
    lab.fakes["claude-cloud"].launch_errors.append(RunnerOutage("upstream 503"))
    lab.tick(4)

    reasons = {row[1]: row[4] for row in lab.lanes() if row[3] in ("gap", "timed-out")}
    assert "launch-failed:BriefTooLarge" in reasons.values() and "launch-failed:RunnerOutage" in reasons.values()
    assert lab.run.rows("SELECT failures, last_error FROM qa_runner_failures") == [(1, "RunnerOutage")]


def test_second_miss_makes_the_run_blocked(tmp_path: Path) -> None:
    lab = Lab(tmp_path, lanes=1)
    lab.enqueue(ids=2)
    lab.broken[(0, 1)] = lambda result: result.pop("commit")
    lab.broken[(0, 2)] = lambda result: result.update(method="by-hand")
    lab.tick(4)

    assert [row[3:5] for row in lab.lanes()] == [("dropped", "wrong-commit"), ("gap", "dropped-twice:wrong-method")]
    assert len(lab.launched()) == 2
    assert lab.header()["result"] == "BLOCKED"


def doctor_failed(result: dict) -> None:
    result.update(status="BLOCKED", doctor="verify-live doctor: exit 1, the app answered 502 on /health")
    for item in result["scenarios"]:
        item["result"] = "inconclusive"


def test_lane_whose_doctor_failed_reports_blocked_and_no_finding(tmp_path: Path) -> None:
    lab = Lab(tmp_path, lanes=1)
    lab.enqueue(ids=2)
    lab.broken[(0, 1)] = doctor_failed
    lab.tick(4)

    comment = lab.only_comment()
    assert [row[1:5] for row in lab.lanes()] == [("head", 1, "reported", None)]
    assert len(lab.launched()) == 1
    assert lab.header()["result"] == "BLOCKED" and "cause" not in lab.header()
    assert "lane 1 (head): reported BLOCKED" in comment
    assert "[blocking]" not in comment


def test_ingest_stores_only_the_visual_claims_the_lane_can_back(tmp_path: Path) -> None:
    target = {
        "board": "Desk", "state": "idle", "fidelity": "directional", "viewport": [1024, 768],
        "surface": {"x": 0, "y": 0, "width": 1024, "height": 768},
        "assets": [{"role": "still", "version": "abcd", "path": "design/Desk.png"}],
    }
    lab = Lab(tmp_path, lanes=1)
    lab.enqueue(ids=3, targets={"qa-1": target, "qa-2": {"board": "Gone", "state": "idle", "unavailable": []}})

    def claim(result: dict) -> None:
        for item in result["scenarios"]:
            item["visual"] = {"target": "Desk/idle", "comparison": "compared", "drift": "beyond-tolerance"}

    lab.broken[(0, 1)] = claim
    lab.tick(4)

    stored = json.loads(lab.run.rows("SELECT result FROM qa_lanes")[0][0])
    assert {item["id"]: item.get("visual") for item in stored["scenarios"]} == {
        "s-1": {"target": "Desk/idle", "comparison": "compared", "drift": "advisory"},
        "s-2": {"target": "Gone/idle", "comparison": "unavailable", "drift": "none"},
        "s-3": None,
    }
    assert lab.header()["result"] == "PASS"


def _phone_target() -> dict:
    return {
        "board": "QaLanePhone", "state": "idle", "fidelity": "directional", "viewport": [390, 844],
        "surface": {"x": 10, "y": 10, "width": 390, "height": 844},
        "assets": [{"role": "still", "version": "abcd", "path": "design/QaLanePhone.png"}],
    }


def _claim_phone_comparison(target: str | None) -> Callable[[dict], None]:
    def claim(result: dict) -> None:
        visual = {"comparison": "compared", "drift": "advisory"}
        result["scenarios"][0]["visual"] = visual if target is None else {"target": target, **visual}
    return claim


def _stored_visual(lab: Lab) -> dict:
    [(result,)] = lab.run.rows("SELECT result FROM qa_lanes")
    return json.loads(result)["scenarios"][0]["visual"]


UNCOMPARED = {"target": "QaLanePhone/idle", "comparison": "unavailable", "drift": "none"}


@pytest.mark.parametrize("outcome, verdict", [("verified", "BLOCKED"), ("needs-human", "PARTIAL")])
def test_ingest_never_credits_a_comparison_without_its_collected_screenshot(
    tmp_path: Path, outcome: str, verdict: str
) -> None:
    lab = Lab(tmp_path, lanes=1)
    lab.enqueue(ids=1, targets={"qa-1": _phone_target()})
    lab.head_outcome["qa-1"] = outcome
    lab.broken[(0, 1)] = _claim_phone_comparison("QaLanePhone/idle")
    lab.omitted[(0, 1)] = {"s-1/after-screenshot.png"}
    lab.tick(4)

    assert _stored_visual(lab) == UNCOMPARED
    assert lab.header()["result"] == verdict


def _scenario_receipt_only(change: Callable[[dict], None]) -> Callable[[dict], None]:
    def receipted(result: dict) -> None:
        result["artifacts"] = []
        [shot] = [a for a in result["scenarios"][0]["artifacts"] if a["path"] == "s-1/after-screenshot.png"]
        change({"result": result, "shot": shot})
    return receipted


@pytest.mark.parametrize("change", [
    lambda ctx: ctx["shot"].update(sha256="0" * 64),
    lambda ctx: ctx["shot"].update(size=0),
    lambda ctx: ctx["result"]["scenarios"][0]["artifacts"].remove(ctx["shot"]),
], ids=["wrong-sha256", "wrong-size", "no-scenario-receipt"])
@pytest.mark.parametrize("outcome, verdict", [("verified", "PASS"), ("needs-human", "PARTIAL")])
def test_ingest_credits_a_comparison_only_with_a_screenshot_matching_its_receipt(
    tmp_path: Path, change: Callable[[dict], None], outcome: str, verdict: str
) -> None:
    lab = Lab(tmp_path, lanes=1)
    lab.enqueue(ids=1, targets={"qa-1": _phone_target()})
    lab.head_outcome["qa-1"] = outcome
    lab.broken[(0, 1)] = _claim_phone_comparison("QaLanePhone/idle")
    lab.receipted[(0, 1)] = _scenario_receipt_only(change)
    lab.tick(4)

    assert _stored_visual(lab) == UNCOMPARED
    [(result,)] = lab.run.rows("SELECT result FROM qa_lanes")
    assert json.loads(result)["scenarios"][0]["result"] == outcome
    assert lab.header()["result"] == verdict


@pytest.mark.parametrize("scenario_only", [True, False], ids=["scenario-receipt", "both-receipts"])
@pytest.mark.parametrize("outcome, verdict", [("verified", "PASS"), ("needs-human", "PARTIAL")])
def test_ingest_never_credits_a_comparison_with_an_empty_screenshot(
    tmp_path: Path, scenario_only: bool, outcome: str, verdict: str
) -> None:
    lab = Lab(tmp_path, lanes=1)
    lab.enqueue(ids=1, targets={"qa-1": _phone_target()})
    lab.head_outcome["qa-1"] = outcome
    lab.broken[(0, 1)] = _claim_phone_comparison("QaLanePhone/idle")
    lab.empty[(0, 1)] = {"s-1/after-screenshot.png"}
    if scenario_only:
        lab.receipted[(0, 1)] = _scenario_receipt_only(lambda ctx: None)
    lab.tick(4)

    assert _stored_visual(lab) == UNCOMPARED
    [(result,)] = lab.run.rows("SELECT result FROM qa_lanes")
    assert json.loads(result)["scenarios"][0]["result"] == outcome
    assert lab.header()["result"] == verdict


def test_ingest_credits_a_comparison_backed_by_its_scenario_receipt(tmp_path: Path) -> None:
    lab = Lab(tmp_path, lanes=1)
    lab.enqueue(ids=1, targets={"qa-1": _phone_target()})
    lab.broken[(0, 1)] = _claim_phone_comparison("QaLanePhone/idle")
    lab.receipted[(0, 1)] = _scenario_receipt_only(lambda ctx: None)
    lab.tick(4)

    assert _stored_visual(lab) == {**UNCOMPARED, "comparison": "compared", "drift": "advisory"}
    assert lab.header()["result"] == "PASS"


@pytest.mark.parametrize("named", ["Desktop/idle", None])
def test_ingest_never_credits_a_comparison_against_another_reference(tmp_path: Path, named: str | None) -> None:
    lab = Lab(tmp_path, lanes=1)
    lab.enqueue(ids=1, targets={"qa-1": _phone_target()})
    lab.broken[(0, 1)] = _claim_phone_comparison(named)
    lab.tick(4)

    assert _stored_visual(lab) == UNCOMPARED
    assert lab.header()["result"] == "PASS"


def test_lane_ended_without_result_is_blocked(tmp_path: Path) -> None:
    lab = Lab(tmp_path, lanes=1)
    lab.enqueue(ids=2)
    lab.silent.add((0, 1))
    lab.tick()
    lab.fakes["claude-cloud"].end(lab.agent_id(1))
    lab.tick(2)

    assert [row[3:5] for row in lab.lanes()] == [("gap", "ended-without-result")]
    assert len(lab.launched()) == 1
    assert lab.header()["result"] == "BLOCKED"
    assert "lane 1 (head): gap, ended-without-result" in lab.only_comment()


def test_lane_past_timeout_is_stopped_and_blocked(tmp_path: Path) -> None:
    lab = Lab(tmp_path, lanes=1)
    lab.enqueue(ids=2)
    lab.silent.add((0, 1))
    lab.tick(9)
    assert lab.posted == {}
    lab.tick(3)

    assert [row[3:5] for row in lab.lanes()] == [("timed-out", "no-result-in-time")]
    assert lab.fakes["claude-cloud"].stopped == [lab.agent_id(1)]
    assert lab.header()["result"] == "BLOCKED"


def test_result_waits_for_a_later_bundle_without_relaunching(tmp_path: Path) -> None:
    lab = Lab(tmp_path, lanes=1)
    lab.enqueue(ids=1)
    lab.unbundled.add((0, 1))
    lab.tick(3)

    assert [row[3:5] for row in lab.lanes()] == [("running", None)]
    assert len(lab.launched()) == 1
    assert not lab.fakes["claude-cloud"].stopped
    assert lab.posted == {}

    prefix = "qa/factory/run-784-claude-cloud/lane-1/"
    lab.storage.objects[prefix + BUNDLE_NAME], _ = receipts_bundle(["s-1"])
    lab.worker = lab.new_worker()
    lab.tick(2)

    assert [row[3:5] for row in lab.lanes()] == [("reported", None)]
    assert lab.header()["result"] == "PASS"


@pytest.mark.parametrize("ended", [False, True])
def test_result_alone_closes_as_incomplete_handover(tmp_path: Path, ended: bool) -> None:
    lab = Lab(tmp_path, lanes=1)
    lab.enqueue(ids=1)
    lab.unbundled.add((0, 1))
    lab.tick()
    if ended:
        lab.fakes["claude-cloud"].end(lab.agent_id(1))
    else:
        lab.run.now[0] += 300
    lab.tick(2)

    state, reason = ("gap", "handover-ended") if ended else ("timed-out", "handover-timeout")
    assert [row[3:5] for row in lab.lanes()] == [(state, reason)]
    result = json.loads(lab.run.rows("SELECT result FROM qa_lanes")[0][0])
    assert result["status"] == "PASS"
    assert result["scenarios"][0]["result"] == "verified"
    assert len(lab.launched()) == 1
    assert lab.header()["result"] == "BLOCKED"
    assert "| Unverified |" in lab.only_comment()
    assert "result uploaded, evidence bundle missing" in lab.only_comment()
    assert reason in lab.only_comment()


@pytest.mark.parametrize("stop", ["ended", "timeout-boundary", "timeout-late", "timeout-hidden-timely"])
def test_final_intake_collects_uploads_that_arrive_during_stop(tmp_path: Path, stop: str) -> None:
    lab = Lab(tmp_path, lanes=1, gate="block")
    lab.enqueue(ids=1)
    lab.silent.add((0, 1))
    start = lab.run.now[0]
    lab.worker.tick()
    fake = lab.fakes["claude-cloud"]
    halt = fake.stop
    prefix = "qa/factory/run-784-claude-cloud/lane-1/"

    def upload_on_stop(agent_id: str) -> None:
        if stop == "timeout-late":
            lab.run.now[0] = start + 330
        halt(agent_id)
        _upload_pass_bundle(lab, prefix, at=start + 290 if stop == "timeout-hidden-timely" else None)

    fake.stop = upload_on_stop
    if stop == "ended":
        fake.end(lab.agent_id(1))
    else:
        lab.run.now[0] = start + 300
    lab.tick(2)

    if stop == "timeout-late":
        assert lab.run.rows("SELECT state, reason, result FROM qa_lanes") == [
            ("timed-out", "no-result-in-time", None)
        ]
        assert lab.header()["result"] == "BLOCKED"
    else:
        assert [row[3:5] for row in lab.lanes()] == [("reported", None)]
        assert lab.header()["result"] == "PASS"
    assert _deadline_events(lab) == {
        "ended": [],
        "timeout-boundary": ["result=timely +0s; bundle=timely +0s"],
        "timeout-late": ["result=late +30s; bundle=late +30s"],
        "timeout-hidden-timely": ["result=timely -10s; bundle=timely -10s"],
    }[stop]
    assert len(lab.launched()) == 1


@pytest.mark.parametrize("ended", [False, True])
def test_verdict_checkpoint_alone_closes_as_incomplete_handover(tmp_path: Path, ended: bool) -> None:
    lab = Lab(tmp_path, lanes=1)
    lab.enqueue(ids=1)
    lab.silent.add((0, 1))
    lab.tick()
    prefix = "qa/factory/run-784-claude-cloud/lane-1/"
    lab.storage.objects[prefix + VERDICT_NAME] = json.dumps(
        {"run_id": "run-784-claude-cloud", "lane": 1, "commit": HEAD_A}
    ).encode()
    lab.worker = lab.new_worker()
    if ended:
        lab.fakes["claude-cloud"].end(lab.agent_id(1))
    else:
        lab.run.now[0] += 300
    lab.tick(2)

    state, reason = ("gap", "handover-ended") if ended else ("timed-out", "handover-timeout")
    assert [row[3:5] for row in lab.lanes()] == [(state, reason)]
    assert lab.run.rows("SELECT result FROM qa_lanes") == [(None,)]
    assert len(lab.launched()) == 1
    assert lab.header()["result"] == "BLOCKED"
    assert "| Unverified |" in lab.only_comment()
    assert "verdict checkpoint uploaded, result missing" in lab.only_comment()
    assert reason in lab.only_comment()


def _set_timeout_minutes(lab: Lab, minutes: int) -> None:
    base = lab.run.thread.base
    lab.run.thread.base = replace(
        base, factory=replace(base.factory, qa=replace(base.factory.qa, timeout_minutes=minutes))
    )


def _poll_at(lab: Lab, now: float) -> None:
    lab.run.now[0] = now
    lab.worker.tick()


@pytest.mark.parametrize("before, after", [(60, 30), (30, 60)])
@pytest.mark.parametrize("restart", [False, True])
def test_assigned_timeout_survives_a_setting_change_and_restart(
    tmp_path: Path, before: int, after: int, restart: bool
) -> None:
    lab = Lab(tmp_path, lanes=2, cap=1, gate="block", timeout_minutes=before)
    lab.run.post("r1", ready(HEAD_A, body=scenarios("qa-1", "qa-2")), head=HEAD_A)
    lab.run.poll()
    assert lab.run.rows("SELECT timeout_seconds FROM jobs WHERE action = 'qa'") == [(before * 60,)]
    lab.silent.add((1, 1))
    lab.tick()
    assert len(lab.launched()) == 1

    _set_timeout_minutes(lab, after)
    if restart:
        lab.worker = lab.new_worker()
    lab.tick(3)
    assert len(lab.launched()) == 2
    assert _lifetimes(lab.storage.signed) == _signed_for(before * 60, downloads=False)

    [(started,)] = lab.run.rows("SELECT started_at FROM qa_lanes WHERE slice = 1")
    if restart:
        lab.worker = lab.new_worker()
    _poll_at(lab, started + before * 60 - 1)
    assert lab.run.rows("SELECT state FROM qa_lanes WHERE slice = 1") == [("running",)]
    _poll_at(lab, started + before * 60)
    lab.tick(2)
    assert lab.run.rows("SELECT started_at, state, reason FROM qa_lanes WHERE slice = 1") == [
        (started, "timed-out", "no-result-in-time")
    ]

    lab.run.post("r2", ready(HEAD_B, "2/3", body=scenarios("qa-1")), head=HEAD_B)
    lab.run.poll()
    assert lab.run.rows("SELECT timeout_seconds FROM jobs WHERE action = 'qa' AND head = ?", HEAD_B) == [
        (after * 60,)
    ]
    lab.current_head = HEAD_B
    signed = len(lab.storage.signed)
    lab.tick()
    assert len(lab.launched()) == 3
    assert _lifetimes(lab.storage.signed[signed:]) == _signed_for(after * 60, downloads=False)


def test_staggered_lanes_keep_their_deadlines_and_outcomes_through_a_restart(tmp_path: Path) -> None:
    lab = Lab(tmp_path, lanes=1, timeout_minutes=60)
    lab.silent.add((0, 1))
    for at, ticket in ((1000.0, "1"), (1300.0, "2"), (1600.0, "3")):
        lab.run.now[0] = at
        lab.enqueue(ids=1, ticket=ticket, timeout_seconds=3600)
        lab.worker.tick()

    def lane(ticket: str) -> list[tuple]:
        return lab.run.rows(
            "SELECT started_at, state, reason FROM qa_lanes WHERE run_id = ?", f"run-{ticket}-claude-cloud"
        )

    assert [lane(t)[0][:2] for t in "123"] == [(1000.0, "running"), (1300.0, "running"), (1600.0, "running")]
    [(first,)] = lab.run.rows("SELECT agent_id FROM qa_lanes WHERE run_id = 'run-1-claude-cloud'")
    fake = lab.fakes["claude-cloud"]
    stop = fake.stop

    def deliver_on_stop(agent_id: str) -> None:
        if agent_id == first:
            lab.silent.clear()
            lab.storage._upload("qa/factory/run-1-claude-cloud/lane-1")
            lab.silent.add((0, 1))
        stop(agent_id)

    fake.stop = deliver_on_stop
    lab.storage.objects["qa/factory/run-2-claude-cloud/lane-1/" + VERDICT_NAME] = json.dumps(
        {"run_id": "run-2-claude-cloud", "lane": 1, "commit": HEAD_A}
    ).encode()

    _poll_at(lab, 3399.0)
    _set_timeout_minutes(lab, 30)
    lab.worker = lab.new_worker()
    _poll_at(lab, 3400.0)
    _poll_at(lab, 4599.0)
    assert [lane(t)[0][1] for t in "123"] == ["running", "running", "running"]
    assert lab.posted == {}

    _poll_at(lab, 4600.0)
    _poll_at(lab, 4899.0)
    assert [lane(t)[0][1:] for t in "123"] == [("reported", None), ("running", None), ("running", None)]
    _poll_at(lab, 4900.0)
    _poll_at(lab, 5199.0)
    assert [lane(t)[0][1:] for t in "23"] == [("timed-out", "handover-timeout"), ("running", None)]

    _poll_at(lab, 5500.0)
    _poll_at(lab, 5530.0)
    stopped = list(fake.stopped)
    lab.worker = lab.new_worker()
    _poll_at(lab, 7000.0)
    _poll_at(lab, 7030.0)

    assert [lane(t) for t in "123"] == [
        [(1000.0, "reported", None)],
        [(1300.0, "timed-out", "handover-timeout")],
        [(1600.0, "timed-out", "no-result-in-time")],
    ]
    assert fake.stopped == stopped
    assert len(stopped) == 3
    results = sorted(parse_comment(body).as_dict()["result"] for _, body in lab.posted.values())
    assert results == ["BLOCKED", "BLOCKED", "PASS"]


def _run_out_the_budget(lab: Lab, job_id: str, started: float, budget: int, posts: list[str]) -> None:
    for at in (started + 60, started + budget - 1):
        _poll_at(lab, at)
        lab.run.dispatcher.reconcile_jobs()
        assert [row[3] for row in lab.lanes()] == ["running"]
        assert lab.run.rows("SELECT state FROM jobs WHERE id = ?", job_id) == [("running",)]
    _poll_at(lab, started + budget)
    lab.tick()
    assert [row[3:5] for row in lab.lanes()] == [("timed-out", "no-result-in-time")]
    assert lab.header()["result"] == "BLOCKED"
    finished = lab.run.rows("SELECT state, finished_at, handoff_comment_id FROM jobs WHERE id = ?", job_id)
    assert finished == [("done", finished[0][1], "qa-comment-1")] and finished[0][1] is not None
    for _ in range(4):
        lab.run.dispatcher.reconcile_jobs()
        lab.tick()
    assert len(posts) == 1
    assert lab.run.rows("SELECT state, finished_at, handoff_comment_id FROM jobs WHERE id = ?", job_id) == finished


def _counting_posts(lab: Lab) -> list[str]:
    posts: list[str] = []
    post = lab.post
    lab.worker.post = lambda repo, pr, body, marker: posts.append(marker) or post(repo, pr, body, marker)
    return posts


@pytest.mark.parametrize("stored", [0, -60, 10, 3630, 7260, 999999, "bad", 1800.5])
def test_an_invalid_stored_qa_budget_reads_as_the_longest_allowed(tmp_path: Path, stored: object) -> None:
    lab = Lab(tmp_path, lanes=1, gate="block", timeout_minutes=30)
    job_id = lab.enqueue(ids=1, timeout_seconds=1800)
    with lab.run.queue.connect() as connection:
        connection.execute("UPDATE jobs SET timeout_seconds = ? WHERE id = ?", (stored, job_id))
        row = connection.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
        assert job_from_row(row, connection).request.timeout_seconds == QA_FALLBACK_TIMEOUT_SECONDS
    posts = _counting_posts(lab)
    lab.silent.add((0, 1))
    lab.tick()

    assert _lifetimes(lab.storage.signed) == _signed_for(QA_FALLBACK_TIMEOUT_SECONDS)
    [(started,)] = lab.run.rows("SELECT started_at FROM qa_lanes")
    _run_out_the_budget(lab, job_id, started, QA_FALLBACK_TIMEOUT_SECONDS, posts)


@pytest.mark.parametrize("stored", [10, "bad"])
@pytest.mark.parametrize("sweep_first", [True, False])
def test_a_budget_corrupted_after_launch_never_expires_the_job_early(
    tmp_path: Path, stored: object, sweep_first: bool
) -> None:
    lab = Lab(tmp_path, lanes=1, gate="block", timeout_minutes=30)
    job_id = lab.enqueue(ids=1, timeout_seconds=1800)
    lab.silent.add((0, 1))
    lab.tick()
    assert len(lab.launched()) == 1
    [(started,)] = lab.run.rows("SELECT started_at FROM qa_lanes")
    with lab.run.queue.connect() as connection:
        connection.execute("UPDATE jobs SET timeout_seconds = ? WHERE id = ?", (stored, job_id))

    lab.worker = lab.new_worker()
    posts = _counting_posts(lab)
    lab.run.now[0] = started + 60
    if sweep_first:
        lab.run.dispatcher.reconcile_jobs()
    lab.worker.tick()
    lab.run.dispatcher.reconcile_jobs()
    assert lab.run.rows("SELECT state FROM jobs WHERE id = ?", job_id) == [("running",)]
    assert [row[3] for row in lab.lanes()] == ["running"]
    assert lab.posted == {}
    _run_out_the_budget(lab, job_id, started, QA_FALLBACK_TIMEOUT_SECONDS, posts)


def test_wrong_checkpoint_is_refused_not_counted_as_a_verdict(tmp_path: Path) -> None:
    lab = Lab(tmp_path, lanes=1)
    lab.enqueue(ids=1)
    lab.silent.add((0, 1))
    lab.tick()
    prefix = "qa/factory/run-784-claude-cloud/lane-1/"
    lab.storage.objects[prefix + VERDICT_NAME] = json.dumps(
        {"run_id": "run-784-claude-cloud", "lane": 1, "commit": HEAD_B}
    ).encode()
    lab.run.now[0] += 300
    lab.tick(3)

    assert [row[3:5] for row in lab.lanes()] == [("dropped", "evidence-refused"), ("reported", None)]
    assert lab.header()["result"] == "PASS"


def test_unbundled_invalid_result_is_not_accepted(tmp_path: Path) -> None:
    lab = Lab(tmp_path, lanes=1)
    lab.enqueue(ids=1)
    lab.unbundled.add((0, 1))
    lab.broken[(0, 1)] = lambda result: result.update(method="by-hand")
    lab.tick(4)

    assert [row[3:5] for row in lab.lanes()] == [("dropped", "wrong-method"), ("reported", None)]
    assert lab.run.rows("SELECT result FROM qa_lanes WHERE attempt = 1") == [(None,)]
    assert lab.header()["result"] == "PASS"


@pytest.mark.parametrize("ended", [False, True])
def test_final_intake_storage_error_retries_after_restart(tmp_path: Path, ended: bool) -> None:
    lab = Lab(tmp_path, lanes=1)
    lab.enqueue(ids=1)
    lab.silent.add((0, 1))
    lab.tick()
    fake = lab.fakes["claude-cloud"]
    fetch = lab.storage.fetch
    stop = fake.stop
    stopped = []

    def record_stop(agent_id: str) -> None:
        stopped.append(agent_id)
        stop(agent_id)

    def unavailable_marker(key: str, dest: Path, max_bytes: int) -> bool:
        if key.endswith(VERDICT_NAME):
            raise StorageError("checkpoint fetch: HTTP 503")
        return fetch(key, dest, max_bytes)

    fake.stop = record_stop
    lab.storage.fetch = unavailable_marker
    if ended:
        fake.end(lab.agent_id(1))
    else:
        lab.run.now[0] += 300
    lab.tick()

    assert [row[3] for row in lab.lanes()] == ["running"]
    assert stopped == [lab.agent_id(1)]
    assert not lab.posted
    assert sum("StorageError: checkpoint fetch: HTTP 503" in line for line in lab.logs) == 1

    prefix = "qa/factory/run-784-claude-cloud/lane-1/"
    lab.storage.objects[prefix + VERDICT_NAME] = json.dumps(
        {"run_id": "run-784-claude-cloud", "lane": 1, "commit": HEAD_A}
    ).encode()
    [(started,)] = lab.run.rows("SELECT started_at FROM qa_lanes")
    lab.storage.stamp(prefix + VERDICT_NAME, started + 60)
    lab.storage.fetch = fetch
    lab.worker = lab.new_worker()
    lab.run.now[0] += 300
    lab.tick()

    state, reason = ("gap", "handover-ended") if ended else ("timed-out", "handover-timeout")
    assert [row[3:5] for row in lab.lanes()] == [(state, reason)]
    assert stopped == [lab.agent_id(1)]
    assert lab.header()["result"] == "BLOCKED"


def test_ended_lane_with_failed_initial_fetch_keeps_ended_reason(tmp_path: Path) -> None:
    lab = Lab(tmp_path, lanes=1)
    lab.enqueue(ids=1)
    lab.silent.add((0, 1))
    lab.tick()
    lab.fakes["claude-cloud"].end(lab.agent_id(1))
    lab.storage.fail.append(StorageError("result fetch: HTTP 503"))
    lab.tick()

    assert [row[3] for row in lab.lanes()] == ["running"]
    assert not lab.posted
    lab.worker = lab.new_worker()
    lab.run.now[0] += 300
    lab.tick()

    assert [row[3:5] for row in lab.lanes()] == [("gap", "ended-without-result")]
    assert lab.header()["result"] == "BLOCKED"


def test_reported_and_ended_lanes_release_their_agent(tmp_path: Path) -> None:
    lab = Lab(tmp_path, lanes=2)
    fake = lab.fakes["claude-cloud"]
    stop = fake.stop
    stop_calls: list[str] = []

    def record_stop(agent_id: str) -> None:
        stop_calls.append(agent_id)
        stop(agent_id)

    fake.stop = record_stop
    lab.enqueue(ids=2)
    lab.silent.add((1, 1))
    lab.tick(2)
    fake.end(lab.agent_id(2))
    lab.tick(2)

    assert [row[3:5] for row in lab.lanes()] == [("reported", None), ("gap", "ended-without-result")]
    assert sorted(set(stop_calls)) == sorted([lab.agent_id(1), lab.agent_id(2)])


def test_a_failed_release_is_logged_and_the_lane_still_reports(tmp_path: Path) -> None:
    lab = Lab(tmp_path, lanes=1)
    lab.fakes["claude-cloud"].stop_errors.append(RunnerOutage("docker daemon unavailable"))
    lab.enqueue(ids=2)
    lab.tick(2)

    assert [row[3:5] for row in lab.lanes()] == [("reported", None)]
    assert [line for line in lab.logs if "stop failed: RunnerOutage" in line]
    assert lab.header()["result"] == "PASS"


def test_lane_carries_the_commits_it_tests(tmp_path: Path) -> None:
    lab = Lab(tmp_path, lanes=1)
    lab.enqueue(ids=2)
    lab.tick()

    assert [lane.commits for lane in lab.launched()] == [(HEAD_A, BASE)]


def test_failed_scenario_starts_exactly_one_base_check_lane(tmp_path: Path) -> None:
    lab = Lab(tmp_path, lanes=2)
    lab.enqueue(ids=3)
    lab.head_outcome["qa-3"] = "failed"
    lab.tick(8)

    base_checks = [row for row in lab.lanes() if row[1] == "base-check"]
    assert base_checks == [(2, "base-check", 1, "reported", None, "claude-cloud")]
    brief = lab.launched()[-1].brief
    assert brief_ids(brief) == {"s-3"} and f"Test commit `{BASE}`" in brief
    assert len(lab.launched()) == 3


BELOW_VIEWPORT = "panel starts below the viewport, visible on scroll"
ZERO_HEIGHT = "panel has zero height after scrolling"


@pytest.mark.parametrize("base", [ZERO_HEIGHT, BELOW_VIEWPORT], ids=["different", "same"])
def test_base_failure_needs_the_same_observation_to_be_a_follow_up(tmp_path: Path, base: str) -> None:
    lab = Lab(tmp_path, lanes=1)
    lab.enqueue(ids=2)
    lab.head_outcome["qa-2"] = lab.base_outcome["qa-2"] = "failed"
    lab.head_observed["qa-2"] = BELOW_VIEWPORT
    lab.base_observed["qa-2"] = base
    lab.tick(5)

    decision, rendered = _decided_comment(lab)
    assert lab.only_comment() == rendered
    assert lab.header()["result"] == "FAIL"
    assert "[blocking]" not in rendered
    if base == BELOW_VIEWPORT:
        assert decision.findings == (
            "- [follow-up] qa-2 (ac-2): failed at the head commit and also on the base commit",
        )
    else:
        assert "[follow-up]" not in rendered
        assert decision.findings == (
            "- [base-unresolved] qa-2 (ac-2): failed at the head commit; base comparison unresolved "
            "(different observations: head lane 1 obs-dc3d00228c8f, base lane 2 obs-45514baac308. Reproduce each)",
        )


@pytest.mark.parametrize("base", [ZERO_HEIGHT, BELOW_VIEWPORT, None], ids=["different", "same", "legacy"])
def test_unresolved_base_failure_keeps_the_normal_fail_gate(tmp_path: Path, base: str | None) -> None:
    lab = Lab(tmp_path, lanes=1, gate="block")
    lab.head_outcome["qa-2"] = lab.base_outcome["qa-2"] = "failed"
    if base is not None:
        lab.head_observed["qa-2"] = BELOW_VIEWPORT
        lab.base_observed["qa-2"] = base
    run = lab.run
    run.post("r1", ready(HEAD_A, body=scenarios("qa-1", "qa-2")), head=HEAD_A)
    run.poll()
    run.finish("codex", "v1")
    run.post("v1", verdict(HEAD_A, "APPROVE"))
    run.poll()
    lab.tick(6)
    body = lab.only_comment()
    assert "result=FAIL cause=product" in body
    assert "| qa-2 | ac-1 | Failed |" in body
    assert ("[follow-up]" in body) == (base == BELOW_VIEWPORT)
    assert ("[base-unresolved]" in body) == (base != BELOW_VIEWPORT)
    assert qa_dispatch._finding_claims_match(MARKDOWN.parse(body), {"qa-2"})
    assert qa_dispatch._tagged(body, "blocking") == ()
    run.post("qa-comment-1", body)
    run.poll(4)

    assert run.actions.handoffs == []
    assert run.rows("SELECT head, source_comment_id FROM jobs WHERE action = 'fix'") == [(HEAD_A, "v1")]
    assert run.rows("SELECT workflow_state, review_round FROM ticket_state") == [("fixing", 1)]
    assert run.rows("SELECT result, cause FROM qa_runs") == [("FAIL", "product")]
    assert run.rows("SELECT COUNT(*) FROM jobs WHERE action = 'qa-failed'") == [(0,)]
    assert len(run.qa_jobs()) == 1
    assert len(lab.launched()) == 2
    assert [row[1:3] for row in lab.lanes()] == [("head", 1), ("base-check", 1)]


def test_failure_passing_on_base_is_blocking(tmp_path: Path) -> None:
    lab = Lab(tmp_path, lanes=1)
    lab.enqueue(ids=2)
    lab.head_outcome["qa-2"] = "failed"
    lab.head_observed["qa-2"] = BELOW_VIEWPORT
    lab.base_observed["qa-2"] = "panel visible on load"
    lab.tick(5)

    comment = lab.only_comment()
    assert (lab.header()["result"], lab.header()["cause"]) == ("FAIL", "product")
    assert "- [blocking] qa-2 (ac-2): failed at the head commit and not on the base commit" in comment
    assert "| qa-2 | ac-2 | Failed |" in comment and "| qa-1 | ac-1 | Verified |" in comment


def test_failure_on_a_new_journey_is_blocking_with_no_base_check(tmp_path: Path) -> None:
    lab = Lab(tmp_path, lanes=1)
    lab.enqueue(ids=2, new=("qa-2",))
    lab.head_outcome["qa-2"] = "failed"
    lab.base_outcome["qa-2"] = "failed"
    lab.tick(5)

    assert [row[1] for row in lab.lanes()] == ["head"]
    assert (lab.header()["result"], lab.header()["cause"]) == ("FAIL", "product")
    assert "- [blocking] qa-2 (ac-2): failed at the head commit on a journey new in this pull request" in (
        lab.only_comment()
    )
    assert "[follow-up]" not in lab.only_comment()


def test_timed_out_base_check_keeps_head_failure_and_withholds_regression_claim(tmp_path: Path) -> None:
    lab = Lab(tmp_path, lanes=1)
    lab.enqueue(ids=2)
    lab.head_outcome["qa-2"] = "failed"
    lab.silent.add((1, 1))
    lab.tick(4)
    lab.run.now[0] += 300
    lab.tick(2)

    decision, expected = _decided_comment(lab)
    comment = lab.only_comment()
    assert comment == expected
    assert decision.result == "BLOCKED"
    assert decision.cause is None
    assert lab.header()["result"] == "BLOCKED"
    assert "cause" not in lab.header()
    assert decision.table == (("qa-1", "ac-1", "Verified"), ("qa-2", "ac-2", "Failed"))
    assert "| qa-1 | ac-1 | Verified |" in comment and "| qa-2 | ac-2 | Failed |" in comment
    assert "lane 2 (base-check): timed-out, no-result-in-time" in decision.gaps
    assert "- lane 2 (base-check): timed-out, no-result-in-time" in comment
    finding = "- [unresolved] qa-2 (ac-2): failed at the head commit; base comparison unresolved (no base result)"
    assert decision.findings == (finding,)
    assert finding in comment
    assert "not on the base commit" not in comment
    assert all("not on the base commit" not in item for item in decision.findings)
    assert "[blocking]" not in comment
    assert "[follow-up]" not in comment


@pytest.mark.parametrize(
    ("case", "reason"),
    [
        ("inconclusive", "inconclusive at the base commit"),
        ("needs-human", "needs human at the base commit"),
        ("drift", "drift at the base commit"),
        ("unverified-verified", "unverified at the base commit"),
        ("unverified-failed", "unverified at the base commit"),
    ],
)
def test_unresolved_base_outcomes_never_attribute_or_turn_head_green(
    tmp_path: Path, case: str, reason: str
) -> None:
    lab = Lab(tmp_path, lanes=1)
    lab.enqueue(ids=2)
    lab.head_outcome["qa-2"] = "failed"
    if case in ("inconclusive", "needs-human"):
        lab.base_outcome["qa-2"] = case
        lab.tick(5)
    elif case == "drift":
        with_verify(lab)
        lab.broken[(1, 1)] = drifted(0)
        lab.tick(5)
    else:
        lab.base_outcome["qa-2"] = "verified" if case == "unverified-verified" else "failed"
        lab.unbundled.add((1, 1))
        lab.tick(4)
        lab.run.now[0] += 300
        lab.tick(2)

    decision, expected = _decided_comment(lab)
    comment = lab.only_comment()
    assert comment == expected
    assert decision.result == "BLOCKED"
    assert decision.result not in ("PASS", "PARTIAL")
    assert decision.cause is None
    assert lab.header()["result"] == "BLOCKED"
    assert ("qa-2", "ac-2", "Failed") in decision.table
    assert "| qa-2 | ac-2 | Failed |" in comment
    finding = f"- [unresolved] qa-2 (ac-2): failed at the head commit; base comparison unresolved ({reason})"
    assert decision.findings == (finding,)
    assert finding in comment
    assert f"qa-2: base comparison unresolved ({reason})" in decision.gaps
    assert "not on the base commit" not in comment
    assert "also on the base commit" not in comment
    assert "[blocking]" not in comment
    assert "[follow-up]" not in comment
    assert "[drift]" not in comment


def _lane_row(
    *,
    slice_no: int,
    kind: str,
    lane_no: int,
    scenarios: tuple[str, ...],
    state: str = "reported",
    reason: str | None = None,
    result: dict | None = None,
) -> LaneRow:
    return LaneRow(
        lane_id=f"lane-{lane_no}",
        run_id="run-5897",
        job_id="job-5897",
        slice=slice_no,
        kind=kind,
        lane_no=lane_no,
        scenarios=scenarios,
        commit=HEAD_A if kind == "head" else BASE,
        base_commit=BASE,
        runner="claude-cloud",
        agent_id=f"agent-{lane_no}",
        agent_url=f"https://example.invalid/lane-{lane_no}",
        state=state,
        attempt=1,
        reason=reason,
        result=result,
        started_at=1000.0,
        launch_called_at=1000.0,
        pack_keys=None,
    )


def _detail(ids: tuple[str, ...], *, new: tuple[str, ...] = ()) -> Detail:
    return Detail(
        head=HEAD_A,
        scope="full",
        runner="claude-cloud",
        arm="primary",
        run_id="run-5897",
        pr=833,
        ids=ids,
        live={item: {"id": item, "criterion": f"ac-{item.removeprefix('qa-')}"} for item in ids},
        regression=(),
        new=new,
        base_commit=BASE,
    )


@pytest.mark.parametrize(
    ("base_rows", "reason"),
    [
        ((), "no base result"),
        (
            (
                _lane_row(
                    slice_no=1,
                    kind="base-check",
                    lane_no=2,
                    scenarios=("qa-2",),
                    state="gap",
                    reason="handover-ended",
                    result=None,
                ),
            ),
            "unverified at the base commit",
        ),
        (
            (
                _lane_row(
                    slice_no=1,
                    kind="base-check",
                    lane_no=2,
                    scenarios=("qa-2",),
                    state="reported",
                    result={"status": "PASS", "scenarios": [{"id": "s-2", "result": "unverified"}]},
                ),
            ),
            "unverified at the base commit",
        ),
    ],
    ids=["missing-base", "checkpoint-only-unverified", "reported-unverified"],
)
def test_decide_missing_and_unverified_base_inputs_stay_blocked_and_unresolved(
    base_rows: tuple[LaneRow, ...], reason: str
) -> None:
    head = _lane_row(
        slice_no=0,
        kind="head",
        lane_no=1,
        scenarios=("qa-1", "qa-2"),
        result={
            "status": "ISSUES",
            "scenarios": [scenario("s-1", "verified"), scenario("s-2", "failed")],
        },
    )
    decision = decide((head, *base_rows), _detail(("qa-1", "qa-2")))

    assert decision.result == "BLOCKED"
    assert decision.cause is None
    assert decision.table == (("qa-1", "ac-1", "Verified"), ("qa-2", "ac-2", "Failed"))
    assert decision.findings == (
        f"- [unresolved] qa-2 (ac-2): failed at the head commit; base comparison unresolved ({reason})",
    )
    assert f"qa-2: base comparison unresolved ({reason})" in decision.gaps
    assert all("[blocking]" not in item and "[follow-up]" not in item for item in decision.findings)


def test_decide_base_failures_use_the_attribution_rule() -> None:
    def lane(number: int, entry: dict) -> LaneRow:
        return _lane_row(
            slice_no=number - 1, kind="head" if number == 1 else "base-check", lane_no=number,
            scenarios=("qa-2",), result={"status": "ISSUES", "scenarios": [entry]},
        )

    failed = scenario("s-2", "failed")
    private = "runner-123 /private/path https://example.invalid/session"
    head = lane(1, {**failed, "observed": private})
    matching = lane(2, {**failed, "observed": " ", "findings": [{"observed": f" {private} "}]})
    different = lane(3, {**failed, "observed": ZERO_HEIGHT})
    detail = _detail(("qa-2",))
    assert decide((head, matching), detail).findings == (
        "- [follow-up] qa-2 (ac-2): failed at the head commit and also on the base commit",
    )
    for rows, reason in (
        ((lane(1, failed), matching), "head observation missing"),
        ((head, lane(2, failed)), "base observation missing"),
        ((head, lane(2, {**failed, "observed": 123})), "base observation missing"),
        ((head, lane(2, {**failed, "observed": private, "cause": None})), "incomparable product failures"),
        ((head, replace(different, kind="head", commit=HEAD_A), matching), "contradictory head results"),
        ((head, matching, different), "contradictory base results"),
        ((head, different, replace(matching, slice=3)), "contradictory base results"),
        ((head, matching, lane(3, scenario("s-2", "verified"))), "contradictory base results"),
    ):
        decision = decide(rows, detail)
        assert (decision.result, decision.cause, decision.gaps) == ("FAIL", "product", ())
        assert decision.findings == (
            f"- [base-unresolved] qa-2 (ac-2): failed at the head commit; base comparison unresolved ({reason})",
        )

    drift = lane(3, {**failed, "cause": "drift"})
    for rows in ((head, matching, drift), (head, drift, replace(matching, slice=3))):
        decision = decide(rows, detail)
        assert decision.result == "BLOCKED"
        assert decision.gaps == ("qa-2: base comparison unresolved (drift at the base commit)",)

    retry = replace(different, slice=matching.slice, attempt=2)
    decision = decide((head, retry, matching), detail)
    assert decision.findings == (
        "- [base-unresolved] qa-2 (ac-2): failed at the head commit; base comparison unresolved "
        f"(different observations: head lane 1 obs-{hashlib.sha256(private.encode()).hexdigest()[:12]}, "
        "base lane 3 obs-45514baac308. Reproduce each)",
    )


def test_mixed_report_uses_each_scenarios_own_base_comparison(tmp_path: Path) -> None:
    resolved = Lab(tmp_path / "resolved", lanes=1)
    resolved.enqueue(ids=4, new=("qa-3",))
    resolved.head_outcome.update({"qa-1": "failed", "qa-2": "failed", "qa-3": "failed"})
    resolved.base_outcome.update({"qa-1": "verified", "qa-2": "failed"})
    resolved.head_observed["qa-2"] = resolved.base_observed["qa-2"] = BELOW_VIEWPORT
    resolved.tick(6)

    resolved_decision, resolved_expected = _decided_comment(resolved)
    resolved_comment = resolved.only_comment()
    assert resolved_comment == resolved_expected
    assert (resolved_decision.result, resolved_decision.cause) == ("FAIL", "product")
    assert resolved_decision.gaps == ()
    assert resolved_decision.findings == (
        "- [blocking] qa-1 (ac-1): failed at the head commit and not on the base commit",
        "- [follow-up] qa-2 (ac-2): failed at the head commit and also on the base commit",
        "- [blocking] qa-3 (ac-3): failed at the head commit on a journey new in this pull request",
    )
    assert brief_ids(resolved.launched()[-1].brief) == {"s-1", "s-2"}

    mixed = Lab(tmp_path / "mixed", lanes=1)
    mixed.enqueue(ids=5, new=("qa-3",))
    mixed.head_outcome.update(dict.fromkeys(("qa-1", "qa-2", "qa-3", "qa-4", "qa-5"), "failed"))
    mixed.base_outcome.update({"qa-1": "verified", "qa-2": "failed", "qa-4": "inconclusive", "qa-5": "failed"})
    mixed.head_observed["qa-2"] = mixed.base_observed["qa-2"] = BELOW_VIEWPORT
    mixed.head_observed["qa-5"] = BELOW_VIEWPORT
    mixed.base_observed["qa-5"] = ZERO_HEIGHT
    mixed.tick(6)

    mixed_decision, mixed_expected = _decided_comment(mixed)
    mixed_comment = mixed.only_comment()
    assert mixed_comment == mixed_expected
    assert mixed_decision.result == "BLOCKED"
    assert mixed_decision.cause is None
    assert mixed_decision.findings == (
        "- [blocking] qa-1 (ac-1): failed at the head commit and not on the base commit",
        "- [follow-up] qa-2 (ac-2): failed at the head commit and also on the base commit",
        "- [blocking] qa-3 (ac-3): failed at the head commit on a journey new in this pull request",
        "- [unresolved] qa-4 (ac-4): failed at the head commit; base comparison unresolved (inconclusive at the base commit)",
        "- [base-unresolved] qa-5 (ac-5): failed at the head commit; base comparison unresolved "
        "(different observations: head lane 1 obs-dc3d00228c8f, base lane 2 obs-45514baac308. Reproduce each)",
    )
    assert mixed_decision.gaps == ("qa-4: base comparison unresolved (inconclusive at the base commit)",)
    for finding in mixed_decision.findings:
        assert finding in mixed_comment


NEW_JOURNEY_BRIEF = Comment(
    id="brief",
    author="maxharris1",
    created_at=1,
    body=(
        "<!-- orch:v1 kind=brief from=grok-bot role=orchestrator -->\n"
        "### QA journeys\n- Verify skill: `verify-cleffy`\n- Base: `" + BASE + "`\n- `new:bulk-export`\n\n"
        "### QA criteria\n- ac-1 [bulk-export]: export works\n"
    ),
)
NEW_JOURNEY_ISSUE = "## Acceptance criteria\n- qa(bulk-export): export works\n"


def test_a_new_journey_failing_at_head_and_base_wakes_the_builder(tmp_path: Path) -> None:
    lab = Lab(tmp_path)
    lab.run.thread.base = replace(lab.run.thread.base, brief_comment=NEW_JOURNEY_BRIEF, issue_body=NEW_JOURNEY_ISSUE)
    lab.head_outcome["qa-1"] = "failed"
    lab.base_outcome["qa-1"] = "failed"
    lab.run.post("r1", ready(HEAD_A), head=HEAD_A)
    lab.run.poll()
    lab.run.finish("codex", "v1")
    lab.run.post("v1", verdict(HEAD_A, "APPROVE"))
    lab.run.poll()
    [job] = lab.run.qa_jobs()
    assert (job["regression"], job["new"]) == ([], ["qa-1"])
    lab.tick(12)
    lab.run.post("q1", lab.only_comment())
    lab.run.poll(12)

    assert [row[1] for row in lab.lanes()] == ["head"]
    assert lab.run.rows("SELECT COUNT(*) FROM jobs WHERE action = 'qa-failed'") == [(1,)]


def test_env_retry_keeps_the_scenarios_its_first_attempt_ran(tmp_path: Path) -> None:
    lab = Lab(tmp_path, gate="block")
    body = [NEW_JOURNEY_ISSUE]
    lab.run.thread.base = replace(
        lab.run.thread.base, brief_comment=NEW_JOURNEY_BRIEF, issue_body=NEW_JOURNEY_ISSUE,
        read_issue_body=lambda: body[0],
    )
    lab.run.post("r1", ready(HEAD_A), head=HEAD_A)
    lab.run.poll()
    lab.run.finish("codex", "v1")
    lab.run.post("v1", verdict(HEAD_A, "APPROVE"))
    lab.run.poll()
    lab.run.post("q1", qa_report(HEAD_A, "BLOCKED"))
    lab.run.finish("qa", "q1")
    body[0] = "## Acceptance criteria\n- export works\n"
    lab.run.poll(2)

    first, retry = lab.run.qa_jobs()
    assert retry["scenarios"] == first["scenarios"] == ["qa-1"]
    assert retry["live"] == first["live"] != []
    assert (retry["regression"], retry["new"]) == (first["regression"], first["new"])
    lab.tick(4)
    assert all(row[4] != "launch-failed:KeyError" for row in lab.lanes())


def with_verify(lab: Lab, verify: str = "verify-live") -> None:
    factory = lab.run.thread.base.factory
    lab.run.thread.base = replace(
        lab.run.thread.base, factory=replace(factory, qa=replace(factory.qa, verify=verify))
    )


def drifted(index: int = 0, method: str = "verify-live") -> Callable[[dict], None]:
    def change(result: dict) -> None:
        result.update(status="ISSUES", doctor="PASS", method=method)
        result["scenarios"][index].update(result="failed", cause="drift")

    return change


def test_drift_failure_is_a_drift_finding_with_no_base_check(tmp_path: Path) -> None:
    lab = Lab(tmp_path, lanes=1)
    with_verify(lab)
    lab.enqueue(ids=2)
    lab.broken[(0, 1)] = drifted(1)
    lab.tick(5)

    comment = lab.only_comment()
    assert (lab.header()["result"], lab.header()["cause"]) == ("FAIL", "drift")
    assert (
        "- [drift] qa-2 (ac-2): the verify skill or its map no longer matches the app; "
        "maintain-verification-skill owns it, not a product change"
    ) in comment
    assert "| qa-2 | ac-2 | Drift |" in comment and "| qa-1 | ac-1 | Verified |" in comment
    assert "[blocking]" not in comment
    assert [row[1] for row in lab.lanes()] == ["head"]


def test_a_product_failure_beside_drift_makes_the_cause_product(tmp_path: Path) -> None:
    lab = Lab(tmp_path, lanes=1)
    with_verify(lab)
    lab.enqueue(ids=2)
    lab.head_outcome["qa-2"] = "failed"
    lab.broken[(0, 1)] = drifted(0)
    lab.tick(6)

    comment = lab.only_comment()
    assert (lab.header()["result"], lab.header()["cause"]) == ("FAIL", "product")
    assert "- [drift] qa-1 (ac-1)" in comment and "- [blocking] qa-2 (ac-2)" in comment
    assert [row[1] for row in lab.lanes()] == ["head", "base-check"]
    assert brief_ids(lab.launched()[-1].brief) == {"s-2"}


def _no_cause(result: dict) -> None:
    result["scenarios"][0].update(result="failed")
    result["scenarios"][0].pop("cause", None)


@pytest.mark.parametrize(
    ("verify", "broken"),
    [(None, _no_cause), ("verify-live", drifted(method="fallback-playwright"))],
    ids=["failed-with-no-cause", "drift-under-a-fallback"],
)
def test_a_failed_scenario_without_a_legal_cause_is_rejected(
    tmp_path: Path, verify: str | None, broken: Callable[[dict], None]
) -> None:
    lab = Lab(tmp_path, lanes=1)
    if verify:
        with_verify(lab, verify)
    lab.enqueue(ids=2)
    lab.broken[(0, 1)] = broken
    lab.broken[(0, 2)] = broken
    lab.tick(6)

    assert [row[3:5] for row in lab.lanes()] == [("dropped", "wrong-cause"), ("gap", "dropped-twice:wrong-cause")]
    assert lab.header()["result"] == "BLOCKED" and "cause" not in lab.header()


def test_regression_result_spares_the_base_check(tmp_path: Path) -> None:
    lab = Lab(tmp_path, lanes=2)
    lab.enqueue(ids=2, regression=("qa-1",))
    lab.head_outcome["qa-1"] = "failed"
    lab.base_outcome["qa-1"] = "failed"
    lab.head_observed["qa-1"] = lab.base_observed["qa-1"] = BELOW_VIEWPORT
    lab.tick(5)

    assert [row[1] for row in lab.lanes()] == ["head", "regression"]
    assert "- [follow-up] qa-1 (ac-1)" in lab.only_comment()


def test_cap_two_three_jobs_two_run_one_lane_each_build_claimed(tmp_path: Path) -> None:
    lab = Lab(tmp_path, lanes=3, cap=2)
    jobs = []
    for ticket in ("1", "2", "3"):
        jobs.append(lab.enqueue(ids=3, ticket=ticket))
        lab.run.now[0] += 1
    lab.silent.update({(0, 1), (1, 1), (2, 1)})
    build = lab.run.queue.enqueue(
        JobRequest(repo=REPO, ticket_id="9", action="build", recipient="claude", source_comment_id="go-9",
                   timeout_seconds=3600),
        dedupe_key="build:9",
    )
    lab.tick()
    lab.tick()

    states = dict(lab.run.rows("SELECT id, state FROM jobs WHERE action = 'qa'"))
    assert [states[job] for job in jobs] == ["running", "running", "queued"]
    assert lab.run.rows("SELECT job_id, COUNT(*) FROM qa_lanes WHERE state = 'running' GROUP BY job_id ORDER BY job_id") == sorted(
        [(jobs[0], 1), (jobs[1], 1)]
    )
    assert lab.run.rows("SELECT last_activity_at FROM jobs WHERE id = ?", jobs[2]) == [(1033.0,)]
    claimed = lab.run.queue.claim("claude")
    assert claimed is not None and claimed.id == build.id


def _ready_thread(lab: Lab) -> str:
    lab.run.post("r1", ready(HEAD_A, body=scenarios("qa-1", "qa-2", pack="demo")), head=HEAD_A)
    lab.run.poll()
    return lab.run.rows("SELECT run_id FROM qa_runs")[0][0]


@pytest.mark.parametrize("gate", ["block", "report"])
def test_ordered_circuit_claim_uses_the_configured_backup_before_launch(tmp_path: Path, gate: str) -> None:
    lab = Lab(tmp_path, lanes=1, runners=("claude-cloud", "cursor-cloud"), gate=gate)
    lab.run.post("r1", ready(HEAD_A, body=scenarios("qa-1", "qa-2", pack="demo")), head=HEAD_A)
    lab.run.poll()
    if gate == "report":
        lab.run.finish("codex", "v1")
        lab.run.post("v1", verdict(HEAD_A, "APPROVE"))
        lab.run.poll()
    [(run_id,)] = lab.run.rows("SELECT run_id FROM qa_runs")
    job_id = _qa_job_id(lab, run_id)
    _open_circuit(lab, "claude-cloud")
    until = _backoff_until(lab)
    lab.worker = lab.new_worker()
    lab.tick(4)

    assert len(lab.fakes["cursor-cloud"].launched) == 1
    assert not lab.fakes["claude-cloud"].launched
    assert lab.header()["runner"] == "cursor-cloud"
    assert _backoff_until(lab) == until
    [(detail,)] = lab.run.rows("SELECT detail FROM jobs WHERE id = ?", job_id)
    assert "assignment" not in json.loads(detail)
    assert json.loads(detail)["runner"] == "claude-cloud"
    [(event,)] = lab.run.rows(
        "SELECT detail FROM job_events WHERE job_id = ? AND event = 'qa-runner-moved'", job_id
    )
    assert json.loads(event) == {
        "assigned": "claude-cloud", "from": "claude-cloud", "to": "cursor-cloud", "reason": "circuit-open",
        "stage": "claim", "policy": "ordered", "attempt": 1, "lane": 1,
    }
    lab.run.post("q1", lab.only_comment())
    lab.run.poll(12)
    assert lab.run.rows("SELECT runner, state, result FROM qa_runs") == [("cursor-cloud", "reported", "PASS")]
    assert lab.run.rows("SELECT runner, failures FROM qa_runner_failures") == [("claude-cloud", CIRCUIT_THRESHOLD)]


@pytest.mark.parametrize("_qa_runner_backend", ["fake"], indirect=True)
@pytest.mark.parametrize("case", [
    "unregistered", "backoff", "paused", "full", "placement", "shootout", "shadow",
    "other-project", "ordinary-backoff", "no-backup", "plan-error", "allocation", "reordered",
])
def test_ordered_circuit_waits_without_an_eligible_backup(tmp_path: Path, case: str) -> None:
    runners = ("claude-cloud",) if case == "no-backup" else ("claude-cloud", "cursor-cloud")
    lab = Lab(
        tmp_path, lanes=1, runners=runners[::-1] if case == "reordered" else runners, gate="block",
        shootout=case == "shootout", shares_usage_with=BOTH,
        allocation=QaAllocation(1, (("claude-cloud", 100), ("cursor-cloud", 0))) if case == "allocation" else None,
    )
    job = lab.enqueue(ids=1, arm="challenger" if case == "shadow" else "primary")
    if case == "ordinary-backoff":
        _set_backoff(lab, "claude-cloud")
    else:
        _open_circuit(lab, "claude-cloud", "maxharris1/other" if case == "other-project" else REPO)
    if case == "unregistered":
        lab.worker.runners = {"claude-cloud": lab.worker.runners["claude-cloud"]}
    elif case == "backoff":
        _set_backoff(lab, "cursor-cloud")
    elif case == "paused":
        _pause(lab, "cursor", 600)
    elif case == "full":
        lab.worker.max_cloud_lanes = 0
    elif case == "placement":
        lab.worker.place = lambda *args: False
    elif case == "plan-error":
        def missing(repo):
            raise OSError("temporary outage")
        lab.worker.factory = missing

    lab.tick(2)
    assert lab.run.rows("SELECT state FROM jobs WHERE id = ?", job) == [("queued",)]
    assert lab.lanes() == [] and not lab.launched() and not lab.posted


@pytest.mark.parametrize("_qa_runner_backend", ["fake"], indirect=True)
def test_ordered_circuit_expires_while_planning_then_probes_primary(tmp_path: Path) -> None:
    lab = Lab(tmp_path, lanes=1, runners=("claude-cloud", "cursor-cloud"))
    job = lab.enqueue(ids=1)
    _open_circuit(lab, "claude-cloud")
    until = _backoff_until(lab)

    def slow_factory(repo):
        lab.run.now[0] = until
        return lab.run.thread.base.factory

    lab.worker.factory = slow_factory
    lab.tick()
    assert not lab.launched() and not lab.lanes()
    assert lab.run.rows("SELECT state FROM jobs WHERE id = ?", job) == [("queued",)]
    lab.tick(3)
    assert len(lab.fakes["claude-cloud"].launched) == 1
    assert not lab.fakes["cursor-cloud"].launched
    assert lab.header()["result"] == "PASS"


@pytest.mark.parametrize("_qa_runner_backend", ["fake"], indirect=True)
def test_ordered_circuit_does_not_move_accepted_work(tmp_path: Path) -> None:
    lab = Lab(tmp_path, lanes=1, runners=("claude-cloud", "cursor-cloud"))
    lab.silent.add((0, 1))
    job = lab.enqueue(ids=1)
    lab.tick()
    assert len(lab.fakes["claude-cloud"].launched) == 1
    _open_circuit(lab, "claude-cloud")
    lab.worker = lab.new_worker()
    lab.tick(2)
    assert len(lab.launched()) == 1
    assert lab.lanes()[0][-1] == "claude-cloud"
    assert not lab.posted
    # Even an inconsistent queue row must not duplicate an existing lane.
    with lab.run.queue.connect() as connection:
        connection.execute("UPDATE jobs SET state = 'queued' WHERE id = ?", (job,))
    lab.tick()
    assert len(lab.launched()) == len(lab.lanes()) == 1
    assert lab.run.rows("SELECT state FROM jobs WHERE id = ?", job) == [("queued",)]


@pytest.mark.parametrize("_qa_runner_backend", ["fake"], indirect=True)
@pytest.mark.parametrize("failure", ["launch", "timeout"])
def test_ordered_circuit_five_blocked_jobs_route_the_next_job_only(tmp_path: Path, failure: str) -> None:
    lab = Lab(tmp_path, lanes=1, runners=("claude-cloud", "cursor-cloud"))
    for n in range(CIRCUIT_THRESHOLD):
        lab.enqueue(ids=1, ticket=str(900 + n))
        if failure == "launch":
            lab.fakes["claude-cloud"].launch_errors.append(LaunchFailed("launch failed"))
        else:
            lab.silent.add((0, 1))
        lab.tick()
        lab.run.now[0] += 300
        lab.tick(2)
        assert parse_comment(list(lab.posted.values())[-1][1]).as_dict()["result"] == "BLOCKED"
    assert not lab.fakes["cursor-cloud"].launched
    lab.silent.clear()
    lab.worker = lab.new_worker()
    lab.enqueue(ids=1, ticket="999")
    lab.tick(3)
    assert len(lab.fakes["cursor-cloud"].launched) == 1
    assert parse_comment(list(lab.posted.values())[-1][1]).as_dict()["result"] == "PASS"
    assert len(lab.posted) == CIRCUIT_THRESHOLD + 1


def test_usage_limit_moves_job_to_second_runner(tmp_path: Path) -> None:
    lab = Lab(tmp_path, lanes=1, runners=("claude-cloud", "cursor-cloud"), gate="block")
    _ready_thread(lab)
    lab.fakes["claude-cloud"].launch_errors.append(UsageLimit("at limit"))
    lab.tick(3)

    assert lab.fakes["claude-cloud"].launched == []
    assert len(lab.fakes["cursor-cloud"].launched) == 1
    assert lab.header()["runner"] == "cursor-cloud"
    assert lab.run.rows("SELECT runner FROM qa_runs") == [("cursor-cloud",)]
    lab.run.post("q1", lab.only_comment())
    lab.run.poll()
    assert lab.run.rows("SELECT outcome FROM handled_comments WHERE comment_id = 'q1'") == [("qa-reported",)]
    assert lab.run.rows("SELECT state, result FROM qa_runs") == [("reported", "PASS")]


def test_single_runner_usage_limit_requeues_attempt_unchanged(tmp_path: Path) -> None:
    lab = Lab(tmp_path, lanes=1)
    job = lab.enqueue(ids=2)
    lab.fakes["claude-cloud"].launch_errors.append(UsageLimit("at limit"))
    lab.tick()

    assert lab.run.rows("SELECT state, attempt FROM jobs WHERE id = ?", job) == [("queued", 1)]
    assert lab.run.rows("SELECT event, detail FROM job_events WHERE job_id = ?", job) == [
        ("qa-requeued", "claude-cloud:UsageLimit")
    ]
    assert lab.lanes() == []
    lab.tick(5)
    assert lab.run.rows("SELECT state FROM jobs WHERE id = ?", job) == [("queued",)]
    lab.tick(6)
    assert lab.run.rows("SELECT state, attempt FROM jobs WHERE id = ?", job) == [("done", 1)]


def test_shootout_arm_usage_limit_requeues_and_never_moves(tmp_path: Path) -> None:
    lab = Lab(tmp_path, lanes=1, runners=("claude-cloud", "cursor-cloud"), shootout=True)
    job = lab.enqueue(ids=2)
    lab.fakes["claude-cloud"].launch_errors.append(UsageLimit("at limit"))
    lab.tick()

    assert lab.run.rows("SELECT state, attempt FROM jobs WHERE id = ?", job) == [("queued", 1)]
    assert lab.fakes["cursor-cloud"].launched == []
    assert _assignment_events(lab, job, "qa-unserved") == []


def test_cancelled_run_leaves_no_open_lane(tmp_path: Path) -> None:
    lab = Lab(tmp_path, lanes=2, gate="block")
    _ready_thread(lab)
    lab.silent.update({(0, 1), (1, 1)})
    lab.tick(2)
    assert [row[3] for row in lab.lanes()] == ["running", "running"]
    _cancel_by_new_head(lab)
    lab.tick()

    assert lab.run.rows("SELECT COUNT(*) FROM qa_lanes WHERE state IN ('launching', 'running')") == [(0,)]
    assert [row[3] for row in lab.lanes()] == ["cancelled", "cancelled"]
    assert sorted(lab.fakes["claude-cloud"].stopped) == sorted([lab.agent_id(1), lab.agent_id(2)])
    assert lab.run.rows("SELECT state FROM jobs WHERE action = 'qa' AND head = ?", HEAD_A) == [("failed",)]
    assert all(f"head={HEAD_A}" not in body for _, body in lab.posted.values())


@pytest.mark.parametrize(
    ("setup", "result"),
    [
        (lambda lab: None, "PASS"),
        (lambda lab: lab.head_outcome.update({"qa-1": "failed"}), "FAIL"),
        (lambda lab: lab.head_outcome.update({"qa-1": "inconclusive"}), "BLOCKED"),
    ],
)
def test_comment_header_parses_for_every_outcome(tmp_path: Path, setup: Callable, result: str) -> None:
    lab = Lab(tmp_path, lanes=2)
    lab.enqueue(ids=2)
    setup(lab)
    lab.tick(6)

    header = lab.header()
    assert header == {
        "kind": "qa", "from": "grok-bot", "role": "qa", "head": HEAD_A, "result": result, "scope": "full",
        "lanes": "2", "env": "full-stack", "runner": "claude-cloud", "arm": "primary", "attempt": "1",
        **({"cause": "product"} if result == "FAIL" else {}),
    }
    assert lab.only_comment().rstrip().endswith("<!-- qa-run run-784-claude-cloud -->")
    assert lab.expected_describe() in lab.only_comment()


def test_smoke_run_posts_blocked_with_no_scenarios(tmp_path: Path) -> None:
    lab = Lab(tmp_path, lanes=2)
    job = lab.enqueue(ids=0)
    lab.tick()

    assert lab.launched() == []
    assert "lanes" not in lab.header() and lab.header()["result"] == "BLOCKED"
    assert "- no scenarios" in lab.only_comment()
    assert lab.run.rows("SELECT state FROM jobs WHERE id = ?", job) == [("done",)]


def test_restart_mid_run_converges(tmp_path: Path) -> None:
    steady = Lab(tmp_path / "steady", lanes=3)
    steady.enqueue(ids=5)
    steady.head_outcome["qa-4"] = "failed"
    steady.tick(8)

    restarted = Lab(tmp_path / "restarted", lanes=3)
    restarted.enqueue(ids=5)
    restarted.head_outcome["qa-4"] = "failed"
    for _ in range(8):
        restarted.worker = restarted.new_worker()
        restarted.tick()

    assert len(restarted.launched()) == len(steady.launched()) == 4
    assert [row[:4] for row in restarted.lanes()] == [row[:4] for row in steady.lanes()]
    assert restarted.only_comment() == steady.only_comment()


def test_heartbeat_keeps_running_job_alive(tmp_path: Path) -> None:
    lab = Lab(tmp_path, lanes=1)
    job = lab.enqueue(ids=1)
    lab.silent.add((0, 1))
    lab.tick(3)

    assert lab.run.rows("SELECT state, last_activity_at FROM jobs WHERE id = ?", job) == [("running", 1060.0)]


def test_old_detail_without_live_is_failed_once(tmp_path: Path) -> None:
    lab = Lab(tmp_path)
    job = lab.run.queue.enqueue(
        JobRequest(repo=REPO, ticket_id="1", action="qa", recipient="qa", source_comment_id="c", timeout_seconds=300,
                   detail=json.dumps({"action": "qa", "runner": "claude-cloud"})),
        dedupe_key="qa:old",
    )
    lab.tick(2)

    assert lab.run.rows("SELECT state FROM jobs WHERE id = ?", job.id) == [("failed",)]
    assert lab.launched() == []


def test_no_secret_reaches_a_lane(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("QA_SECRET_TOKEN", "hunter2-secret-value")
    lab = Lab(tmp_path, lanes=2)
    lab.enqueue(ids=3)
    lab.tick(4)

    assert lab.launched()
    for lane in lab.launched():
        assert "hunter2-secret-value" not in repr(lane)
        assert lane.environment_name == "full-stack" and lane.base_ref == "main"


@pytest.mark.parametrize("_qa_runner_backend", ["fake"], indirect=True)
@pytest.mark.parametrize(
    "claude,cursor,app_ids,web_ids",
    [(0, 100, ("1",), ("1",)), (95, 5, ("1", "39"), ("1", "15")), (50, 50, ("1", "6"), ("1", "2"))],
    ids=["0/100", "95/5", "50/50"],
)
def test_allocation_reaches_the_assigned_provider_and_environment(
    tmp_path: Path, claude: int, cursor: int, app_ids: tuple[str, ...], web_ids: tuple[str, ...]
) -> None:
    lab = Lab(tmp_path)
    run = lab.run
    weights = (("claude-cloud", claude), ("cursor-cloud", cursor))
    projects = {}
    threads = {}
    expected = {}
    for project, tickets in (("app", app_ids), ("web", web_ids)):
        repo = f"acme/{project}"
        qa = replace(
            qa_config(gate="block"),
            runners=tuple(QaRunner(name, f"{project}-{name}", f"model-{project}-{name}") for name, _ in weights),
            allocation=QaAllocation(1, weights),
        )
        projects[repo] = replace(run.thread.base.factory, qa=qa)
        lab.evidence[repo] = lab.evidence[REPO]
        for ticket in tickets:
            decision = decide_qa_runner(qa, repo, ticket)
            assert decision is not None
            expected[repo, ticket] = decision
            thread = Thread(replace(
                run.thread.base, repo=repo, ticket_id=ticket, pr_number=ticket, factory=projects[repo]
            ))
            thread.post(
                f"ready-{project}-{ticket}", ready(HEAD_A, body=scenarios("qa-1")), at=run.now[0], head=HEAD_A
            )
            threads[repo, ticket] = thread
        assert {expected[repo, t].selected for t in tickets} == {name for name, weight in weights if weight}

    def poll() -> None:
        snapshots = tuple(thread.snapshot() for thread in threads.values())
        run.dispatcher.poll_once(FakeSource(*snapshots, github=snapshots))
        run.now[0] += 30

    poll()
    for _ in threads:
        review = run.queue.claim("codex")
        assert review is not None
        key = (review.request.repo, review.request.ticket_id)
        comment_id = f"approve-{review.id}"
        threads[key].post(comment_id, verdict(HEAD_A, "APPROVE"), at=run.now[0])
        run.queue.finish(review.id, owner="codex", handoff_comment_id=comment_id)
    poll()
    jobs = run.qa_jobs()
    poll()
    assert run.qa_jobs() == jobs
    assert len(jobs) == len(expected)
    assert sorted(run.rows("SELECT repo, ticket_id, head, runner, arm FROM qa_runs")) == sorted(
        (repo, ticket, HEAD_A, decision.selected, "primary") for (repo, ticket), decision in expected.items()
    )
    for repo, ticket, detail in run.rows("SELECT repo, ticket_id, detail FROM jobs WHERE action = 'qa'"):
        job = json.loads(detail)
        decision = expected[repo, ticket]
        assert job["runner"] == decision.selected
        assert job["assignment"] == decision.record()

    lab.worker.factory = projects.__getitem__
    lab.tick()
    launches = {lane.lane_id: (name, lane) for name, fake in lab.fakes.items() for lane in fake.launched}
    assert len(launches) == len(expected)
    for repo, ticket, lane_id in run.rows(
        "SELECT jobs.repo, jobs.ticket_id, qa_lanes.lane_id FROM qa_lanes JOIN jobs ON jobs.id = qa_lanes.job_id"
    ):
        name, lane = launches.pop(lane_id)
        decision = expected[repo, ticket]
        assert (lane.repo, name) == (repo, decision.selected)
        assert (lane.environment_name, lane.model) == (decision.environment, decision.model)
    assert not launches
    report = qa_provider_eval.export(
        db=tmp_path / "orch.db", until=datetime.fromtimestamp(run.now[0], timezone.utc), limit=10
    )
    assert len(report.jobs) == len(expected)
    for row in report.jobs:
        assert row.assignment_source == "allocation"
        assert row.assigned == row.served
        assert not row.fallback


def test_allocation_survives_a_launch_fallback(tmp_path: Path) -> None:
    lab = Lab(
        tmp_path, gate="block", lanes=1, runners=("claude-cloud", "cursor-cloud"),
        allocation=QaAllocation(1, (("claude-cloud", 100), ("cursor-cloud", 0))),
    )
    run = lab.run
    _ready_thread(lab)
    [original] = run.qa_jobs()
    lab.fakes["claude-cloud"].launch_errors.append(UsageLimit("at limit"))
    lab.tick(3)

    [job] = run.qa_jobs()
    assert job["assignment"] == original["assignment"]
    assert run.rows("SELECT runner FROM qa_runs") == [("cursor-cloud",)]
    [row] = qa_provider_eval.export(
        db=tmp_path / "orch.db", until=datetime.fromtimestamp(run.now[0], timezone.utc), limit=10
    ).jobs
    assert (row.assignment_source, row.assigned, row.served, row.fallback) == (
        "allocation", "claude-cloud", "cursor-cloud", True
    )


def test_allocation_never_moves_to_a_runner_absent_from_the_project(tmp_path: Path) -> None:
    lab = Lab(tmp_path, gate="block", lanes=1, allocation=QaAllocation(1, (("claude-cloud", 100),)))
    _ready_thread(lab)
    lab.fakes["claude-cloud"].launch_errors.append(UsageLimit("at limit"))
    lab.tick()

    [job] = lab.run.qa_jobs()
    assert job["state"] == "queued"
    assert job["assignment"]["fallbacks"] == []
    assert lab.fakes["cursor-cloud"].launched == []


def test_unregistered_assignment_waits_while_historical_job_uses_its_payload_runner(tmp_path: Path) -> None:
    lab = Lab(
        tmp_path, gate="block", lanes=1, runners=("cursor-cloud",),
        allocation=QaAllocation(1, (("cursor-cloud", 100),)),
    )
    run = lab.run
    _ready_thread(lab)
    legacy_repo = "acme/legacy"
    legacy_qa = replace(qa_config(gate="block"), lanes=1, runners=(QaRunner("claude-cloud", "full-stack", None),))
    legacy_factory = replace(run.thread.base.factory, qa=legacy_qa)
    lab.evidence[legacy_repo] = lab.evidence[REPO]
    lab.worker.factory = lambda repo: legacy_factory if repo == legacy_repo else run.thread.base.factory
    historical = lab.enqueue(ids=1, runner="claude-cloud", repo=legacy_repo)
    lab.worker.runners = {"claude-cloud": lab.fakes["claude-cloud"]}
    lab.tick()

    assert run.rows("SELECT runner FROM qa_lanes WHERE job_id = ?", historical) == [("claude-cloud",)]
    [(assigned_job_id, assigned_state)] = run.rows(
        "SELECT id, state FROM jobs WHERE action = 'qa' AND id != ?", historical
    )
    assert assigned_state == "queued"
    assert len(lab.fakes["claude-cloud"].launched) == 1
    assert lab.fakes["cursor-cloud"].launched == []
    assert [
        json.loads(detail)
        for (detail,) in run.rows("SELECT detail FROM job_events WHERE job_id = ? AND event = 'qa-unserved'", assigned_job_id)
    ] == [{"assigned": "cursor-cloud", "reasons": {"cursor-cloud": "unregistered"}, "stage": "claim"}]


def _open_circuit(lab: Lab, runner: str, repo: str = REPO) -> None:
    now = lab.run.now[0]
    with lab.run.queue.connect() as connection:
        connection.execute(
            """
            INSERT INTO qa_runner_failures (repo, runner, failures, last_error) VALUES (?, ?, ?, 'RunnerOutage')
            ON CONFLICT(repo, runner) DO UPDATE SET failures = excluded.failures, last_error = excluded.last_error
            """,
            (repo.lower(), runner, CIRCUIT_THRESHOLD),
        )
        connection.execute(
            """
            INSERT INTO qa_runner_backoff (runner, until) VALUES (?, ?)
            ON CONFLICT(runner) DO UPDATE SET until = MAX(until, excluded.until)
            """,
            (runner, now + CIRCUIT_BACKOFF_SECONDS),
        )


def _set_backoff(lab: Lab, runner: str, seconds: int = BACKOFF_SECONDS) -> None:
    now = lab.run.now[0]
    with lab.run.queue.connect() as connection:
        connection.execute(
            """
            INSERT INTO qa_runner_backoff (runner, until) VALUES (?, ?)
            ON CONFLICT(runner) DO UPDATE SET until = MAX(until, excluded.until)
            """,
            (runner, now + seconds),
        )


def _qa_job_id(lab: Lab, run_id: str) -> str:
    [(job_id,)] = lab.run.rows("SELECT job_id FROM qa_runs WHERE run_id = ?", run_id)
    return job_id


def _assignment_events(lab: Lab, job_id: str, event: str) -> list[dict]:
    return [
        json.loads(detail)
        for (detail,) in lab.run.rows(
            "SELECT detail FROM job_events WHERE job_id = ? AND event = ? ORDER BY id", job_id, event
        )
    ]


@pytest.mark.parametrize(
    ("reason", "stage"),
    [
        ("launch-outage", "launch"),
        ("launch-usage-limit", "launch"),
        ("unregistered", "claim"),
        ("unconfigured", "claim"),
        ("backoff", "claim"),
        ("circuit-open", "claim"),
        ("paused", "claim"),
        ("shared-account-limit", "claim"),
        ("capacity", "claim"),
    ],
)
def test_assigned_runner_falls_back_with_a_bounded_reason(
    tmp_path: Path, reason: str, stage: str
) -> None:
    cap = 1 if reason == "capacity" else 10
    shares = BOTH if reason in ("paused", "shared-account-limit") else {}
    lab = Lab(
        tmp_path,
        gate="block",
        lanes=1,
        cap=cap,
        runners=("claude-cloud", "cursor-cloud"),
        allocation=QaAllocation(1, (("claude-cloud", 0), ("cursor-cloud", 100))),
        shares_usage_with=shares,
    )
    run = lab.run
    blocker_job_id: str | None = None
    if reason == "capacity":
        blocker_job_id = lab.enqueue(ids=1, ticket="999", runner="cursor-cloud")
        lab.silent.add((0, 1))
        lab.tick()
        assert run.rows("SELECT state FROM jobs WHERE id = ?", blocker_job_id) == [("running",)]
        lab.silent.clear()

    run_id = _ready_thread(lab)
    [original] = [item for item in run.qa_jobs() if item["run_id"] == run_id]
    job_id = _qa_job_id(lab, run_id)
    assert original["assignment"]["selected"]["runner"] == "cursor-cloud"
    assert [item["runner"] for item in original["assignment"]["fallbacks"]] == ["claude-cloud"]

    if reason == "launch-outage":
        lab.fakes["cursor-cloud"].launch_errors.append(RunnerOutage("upstream 503"))
    elif reason == "launch-usage-limit":
        lab.fakes["cursor-cloud"].launch_errors.append(UsageLimit("rate limited"))
    elif reason == "unregistered":
        lab.worker.runners = {"claude-cloud": lab.fakes["claude-cloud"]}
    elif reason == "unconfigured":
        only_claude = replace(
            run.thread.base.factory.qa,
            runners=tuple(item for item in run.thread.base.factory.qa.runners if item.name == "claude-cloud"),
        )
        lab.worker.factory = lambda repo: replace(run.thread.base.factory, qa=only_claude)
    elif reason == "backoff":
        _set_backoff(lab, "cursor-cloud")
    elif reason == "circuit-open":
        _open_circuit(lab, "cursor-cloud")
    elif reason == "paused":
        _pause(lab, "cursor", 3600)
    elif reason == "shared-account-limit":
        pause = _pause(lab, "claude", 600)
        lab.fakes["cursor-cloud"].launch_errors.append(UsageLimit("rate limited"))
        lab.tick()
        assert run.rows("SELECT state FROM jobs WHERE id = ?", job_id) == [("queued",)]
        _build(lab, "cursor")
        run.now[0] = pause.until + 1

    lab.tick(3)

    [job] = [item for item in run.qa_jobs() if item["run_id"] == run_id]
    assert job["state"] == "done"
    assert job["assignment"] == original["assignment"]
    assert run.rows("SELECT runner FROM qa_runs WHERE job_id = ?", job_id) == [("claude-cloud",)]
    assert run.rows("SELECT runner, agent_id IS NOT NULL FROM qa_lanes WHERE job_id = ?", job_id) == [
        ("claude-cloud", 1)
    ]
    assert _assignment_events(lab, job_id, "qa-runner-moved") == [
        {
            "assigned": "cursor-cloud",
            "from": "cursor-cloud",
            "reason": reason,
            "stage": stage,
            "to": "claude-cloud",
        }
    ]
    assert reason in MOVE_REASONS
    eval_rows = [
        row
        for row in qa_provider_eval.export(
            db=tmp_path / "orch.db", until=datetime.fromtimestamp(run.now[0], timezone.utc), limit=10
        ).jobs
        if row.assignment_source == "allocation"
    ]
    assert len(eval_rows) == 1
    assert (eval_rows[0].assignment_source, eval_rows[0].assigned, eval_rows[0].served, eval_rows[0].fallback) == (
        "allocation", "cursor-cloud", "claude-cloud", True,
    )
    comment = next(body for _, body in lab.posted.values() if f"<!-- qa-run {job['run_id']} -->" in body)
    parsed = parse_comment(comment).as_dict()
    assert parsed["runner"] == "claude-cloud"
    assert parsed["result"] == "PASS"
    assert f"Runner: assigned cursor-cloud, accepted claude-cloud (moved: {reason})" in comment


@pytest.mark.parametrize(
    "case",
    [
        "shared-account-launch-limit",
        "both-paused",
        "both-at-capacity",
        "both-circuit-open",
        "single-runner-unregistered",
        "placement-blocked",
        "low-disk",
    ],
)
def test_no_eligible_runner_stays_queued_and_unserved(tmp_path: Path, case: str) -> None:
    if case == "single-runner-unregistered":
        runners = ("cursor-cloud",)
        allocation = QaAllocation(1, (("cursor-cloud", 100),))
        shares: dict[str, str] = {}
        cap = 10
    elif case == "shared-account-launch-limit":
        runners = ("claude-cloud", "cursor-cloud")
        allocation = QaAllocation(1, (("claude-cloud", 100), ("cursor-cloud", 0)))
        shares = {"claude-cloud": "claude", "cursor-cloud": "claude"}
        cap = 10
    elif case == "both-at-capacity":
        runners = ("claude-cloud", "cursor-cloud")
        allocation = QaAllocation(1, (("claude-cloud", 0), ("cursor-cloud", 100)))
        shares = {}
        cap = 1
    else:
        runners = ("claude-cloud", "cursor-cloud")
        allocation = QaAllocation(1, (("claude-cloud", 0), ("cursor-cloud", 100)))
        shares = BOTH if case in ("both-paused", "placement-blocked") else {}
        cap = 10

    lab = Lab(
        tmp_path, gate="block", lanes=1, cap=cap, runners=runners, allocation=allocation, shares_usage_with=shares
    )
    run = lab.run
    if case == "both-at-capacity":
        lab.silent.add((0, 1))
        b1 = lab.enqueue(ids=1, ticket="901", runner="claude-cloud")
        b2 = lab.enqueue(ids=1, ticket="902", runner="cursor-cloud")
        lab.tick()
        assert run.rows("SELECT state FROM jobs WHERE id IN (?, ?)", b1, b2) == [("running",), ("running",)]

    run_id = _ready_thread(lab)
    job_id = _qa_job_id(lab, run_id)

    if case == "shared-account-launch-limit":
        lab.fakes["claude-cloud"].launch_errors.append(UsageLimit("shared limit"))
        lab.tick()
        assert run.rows("SELECT state FROM jobs WHERE id = ?", job_id) == [("queued",)]
        assert lab.fakes["cursor-cloud"].launched == []
        launch_unserved = {
            "assigned": "claude-cloud",
            "reasons": {"claude-cloud": "launch-usage-limit", "cursor-cloud": "shared-account-limit"},
            "stage": "launch",
        }
        assert _assignment_events(lab, job_id, "qa-unserved") == [launch_unserved]
        assert any("unserved" in line for line in lab.logs)

        lab.tick()
        lab.worker = lab.new_worker()
        lab.tick()
        assert run.rows("SELECT state FROM jobs WHERE id = ?", job_id) == [("queued",)]
        assert lab.fakes["cursor-cloud"].launched == []
        assert _assignment_events(lab, job_id, "qa-runner-moved") == []
        assert _assignment_events(lab, job_id, "qa-unserved") == [
            launch_unserved,
            {
                "assigned": "claude-cloud",
                "reasons": {"claude-cloud": "backoff", "cursor-cloud": "shared-account-limit"},
                "stage": "claim",
            },
        ]

        run.now[0] += BACKOFF_SECONDS
        lab.tick(2)
        assert run.rows("SELECT state FROM jobs WHERE id = ?", job_id) == [("done",)]
        assert len(lab.fakes["claude-cloud"].launched) == 1
        assert lab.fakes["cursor-cloud"].launched == []
        return

    if case == "both-paused":
        _pause(lab, "claude", 3600)
        _pause(lab, "cursor", 3600)
        expected = {
            "assigned": "cursor-cloud",
            "reasons": {"claude-cloud": "paused", "cursor-cloud": "paused"},
            "stage": "claim",
        }
    elif case == "both-at-capacity":
        expected = {
            "assigned": "cursor-cloud",
            "reasons": {"claude-cloud": "capacity", "cursor-cloud": "capacity"},
            "stage": "claim",
        }
    elif case == "both-circuit-open":
        _open_circuit(lab, "claude-cloud")
        _open_circuit(lab, "cursor-cloud")
        expected = {
            "assigned": "cursor-cloud",
            "reasons": {"claude-cloud": "circuit-open", "cursor-cloud": "circuit-open"},
            "stage": "claim",
        }
    elif case == "single-runner-unregistered":
        lab.worker.runners = {"claude-cloud": lab.fakes["claude-cloud"]}
        expected = {
            "assigned": "cursor-cloud",
            "reasons": {"cursor-cloud": "unregistered"},
            "stage": "claim",
        }
    elif case == "placement-blocked":
        lab.worker.place = lambda *_: False
        expected = {"assigned": "cursor-cloud", "reason": "placement", "stage": "claim"}
    elif case == "low-disk":
        lab.evidence[REPO] = replace(lab.evidence[REPO], min_free_gib=10)
        lab.worker.free_bytes = lambda _: 1 * GIB
        expected = {"assigned": "cursor-cloud", "reason": "low-disk", "stage": "claim"}

    lab.tick(3)

    assert run.rows("SELECT state FROM jobs WHERE id = ?", job_id) == [("queued",)]
    assert run.rows("SELECT lane_id FROM qa_lanes WHERE job_id = ?", job_id) == []
    if case == "both-at-capacity":
        assert run.rows("SELECT COUNT(*) FROM qa_lanes WHERE state IN ('launching', 'running')") == [(2,)]
    else:
        assert lab.launched() == []
    events = _assignment_events(lab, job_id, "qa-unserved")
    assert events == [expected]
    for event in events:
        if "reason" in event:
            assert event["reason"] in UNSERVED_REASONS
        else:
            assert set(event["reasons"].values()) <= MOVE_REASONS
    assert sum(1 for line in lab.logs if job_id in line and "unserved" in line) == 1
    if case == "placement-blocked":
        lab.worker.place = lambda *_: True
        _pause(lab, "claude", 3600)
        _pause(lab, "cursor", 3600)
        lab.tick(2)
        assert _assignment_events(lab, job_id, "qa-unserved") == [
            expected,
            {
                "assigned": "cursor-cloud",
                "reasons": {"claude-cloud": "paused", "cursor-cloud": "paused"},
                "stage": "claim",
            },
        ]


@pytest.mark.parametrize(
    "case",
    ["restart-after-claim-move", "restart-after-launch-move", "restart-mid-run", "timeout-after-fallback"],
)
def test_worker_restart_keeps_assignment_actual_and_reason(tmp_path: Path, case: str) -> None:
    shares = BOTH if case == "restart-after-claim-move" else {}
    lab = Lab(
        tmp_path,
        gate="block",
        lanes=1,
        runners=("claude-cloud", "cursor-cloud"),
        allocation=QaAllocation(1, (("claude-cloud", 0), ("cursor-cloud", 100))),
        shares_usage_with=shares,
        timeout_minutes=5,
    )
    run = lab.run
    run_id = _ready_thread(lab)
    [original] = run.qa_jobs()
    job_id = _qa_job_id(lab, run_id)

    if case == "restart-after-claim-move":
        _pause(lab, "cursor", 3600)
        lab.fakes["claude-cloud"].launch_errors.append(_Crash("worker died after claim move"))
        with pytest.raises(_Crash):
            lab.tick()
        assert run.rows("SELECT state FROM jobs WHERE id = ?", job_id) == [("running",)]
        assert run.rows("SELECT runner, state, agent_id FROM qa_lanes WHERE job_id = ?", job_id) == [
            ("claude-cloud", "launching", None)
        ]
        lab.worker = lab.new_worker()
        lab.tick(3)
        expected_reason, expected_result = "paused", "PASS"
    elif case == "restart-after-launch-move":
        lab.fakes["cursor-cloud"].launch_errors.append(RunnerOutage("upstream 503"))
        lab.fakes["claude-cloud"].launch_errors.append(_Crash("worker died after launch move"))
        with pytest.raises(_Crash):
            lab.tick()
        assert run.rows("SELECT state FROM jobs WHERE id = ?", job_id) == [("running",)]
        assert run.rows("SELECT runner, state, agent_id FROM qa_lanes WHERE job_id = ?", job_id) == [
            ("claude-cloud", "launching", None)
        ]
        lab.worker = lab.new_worker()
        lab.tick(3)
        expected_reason, expected_result = "launch-outage", "PASS"
    elif case == "restart-mid-run":
        lab.fakes["cursor-cloud"].launch_errors.append(UsageLimit("rate limited"))
        lab.silent.add((0, 1))
        lab.tick()
        assert run.rows("SELECT runner, state, agent_id IS NOT NULL FROM qa_lanes WHERE job_id = ?", job_id) == [
            ("claude-cloud", "running", 1)
        ]
        lab.worker = lab.new_worker()
        lab.silent.clear()
        lab.tick(2)
        expected_reason, expected_result = "launch-usage-limit", "PASS"
    else:
        lab.fakes["cursor-cloud"].launch_errors.append(RunnerOutage("upstream 503"))
        lab.silent.add((0, 1))
        lab.tick()
        assert run.rows("SELECT runner, state, agent_id IS NOT NULL FROM qa_lanes WHERE job_id = ?", job_id) == [
            ("claude-cloud", "running", 1)
        ]
        lab.worker = lab.new_worker()
        run.now[0] += 360
        lab.tick(2)
        assert lab.fakes["cursor-cloud"].launched == []
        assert len(lab.fakes["claude-cloud"].launched) == 1
        expected_reason, expected_result = "launch-outage", "BLOCKED"

    [job] = run.qa_jobs()
    assert job["state"] == "done"
    assert job["assignment"] == original["assignment"]
    assert run.rows("SELECT runner FROM qa_runs WHERE job_id = ?", job_id) == [("claude-cloud",)]
    comment = lab.only_comment()
    parsed = parse_comment(comment).as_dict()
    assert parsed["result"] == expected_result
    assert parsed["runner"] == "claude-cloud"
    assert f"Runner: assigned cursor-cloud, accepted claude-cloud (moved: {expected_reason})" in comment
    [row] = qa_provider_eval.export(
        db=tmp_path / "orch.db", until=datetime.fromtimestamp(run.now[0], timezone.utc), limit=10
    ).jobs
    assert (row.assignment_source, row.assigned, row.served, row.fallback) == (
        "allocation", "cursor-cloud", "claude-cloud", True,
    )


def test_assigned_receipt_reports_unmoved_and_unaccepted_attempts(tmp_path: Path) -> None:
    lab = Lab(
        tmp_path,
        gate="block",
        lanes=1,
        runners=("claude-cloud", "cursor-cloud"),
        allocation=QaAllocation(1, (("claude-cloud", 0), ("cursor-cloud", 100))),
        shares_usage_with=BOTH,
    )
    _ready_thread(lab)
    lab.tick(3)
    assert "Runner: assigned cursor-cloud, accepted cursor-cloud\n" in lab.only_comment()

    lab2 = Lab(
        tmp_path / "unaccepted",
        gate="block",
        lanes=1,
        runners=("claude-cloud", "cursor-cloud"),
        allocation=QaAllocation(1, (("claude-cloud", 0), ("cursor-cloud", 100))),
        shares_usage_with=BOTH,
    )
    _ready_thread(lab2)
    _pause(lab2, "cursor", 3600)
    lab2.fakes["claude-cloud"].launch_errors.append(LaunchFailed("bad image"))
    lab2.tick(3)
    comment = lab2.only_comment()
    parsed = parse_comment(comment).as_dict()
    assert parsed["result"] == "BLOCKED"
    assert parsed["runner"] == "claude-cloud"
    assert "Runner: assigned cursor-cloud, accepted none (attempted claude-cloud; moved: paused)" in comment


def test_shared_account_usage_limit_blocks_sibling_across_jobs_and_allows_outage_fallback(tmp_path: Path) -> None:
    shares = {"claude-cloud": "claude", "cursor-cloud": "claude"}
    lab = Lab(
        tmp_path / "usage-limit",
        gate="block",
        lanes=1,
        runners=("claude-cloud", "cursor-cloud"),
        allocation=QaAllocation(1, (("claude-cloud", 100), ("cursor-cloud", 0))),
        shares_usage_with=shares,
    )
    run = lab.run
    run_id_1 = _ready_thread(lab)
    job_1 = _qa_job_id(lab, run_id_1)
    lab.fakes["claude-cloud"].launch_errors.append(UsageLimit("shared limit"))
    lab.tick()
    assert run.rows("SELECT state FROM jobs WHERE id = ?", job_1) == [("queued",)]

    detail_2 = {
        "action": "qa",
        "head": HEAD_A,
        "scope": "full",
        "runner": "cursor-cloud",
        "arm": "primary",
        "scenarios": ["qa-1"],
        "live": live(1),
        "regression": [],
        "new": [],
        "run_id": "run-sibling-shared-2",
        "pr_number": "834",
        "assignment": {
            "selected": {"runner": "cursor-cloud", "environment": "full-stack", "model": None},
            "fallbacks": [{"runner": "claude-cloud", "environment": "full-stack", "model": None}],
        },
    }
    job_2 = run.queue.enqueue(
        JobRequest(
            repo=REPO, ticket_id="785", action="qa", recipient="qa", source_comment_id="c-785",
            timeout_seconds=300, head=HEAD_A, detail=json.dumps(detail_2),
        ),
        dedupe_key="qa:785:cursor-cloud:primary",
    ).id
    lab.tick()
    assert run.rows("SELECT state FROM jobs WHERE id = ?", job_2) == [("queued",)]
    assert lab.fakes["cursor-cloud"].launched == []
    assert _assignment_events(lab, job_2, "qa-unserved") == [
        {
            "assigned": "cursor-cloud",
            "reasons": {"claude-cloud": "backoff", "cursor-cloud": "shared-account-limit"},
            "stage": "claim",
        }
    ]

    lab_outage = Lab(
        tmp_path / "outage",
        gate="block",
        lanes=1,
        runners=("claude-cloud", "cursor-cloud"),
        allocation=QaAllocation(1, (("claude-cloud", 100), ("cursor-cloud", 0))),
        shares_usage_with=shares,
    )
    run_outage_id = _ready_thread(lab_outage)
    job_outage = _qa_job_id(lab_outage, run_outage_id)
    lab_outage.fakes["claude-cloud"].launch_errors.append(RunnerOutage("upstream 503"))
    lab_outage.tick(3)
    assert lab_outage.run.rows("SELECT state FROM jobs WHERE id = ?", job_outage) == [("done",)]
    assert len(lab_outage.fakes["cursor-cloud"].launched) == 1
    assert "Runner: assigned claude-cloud, accepted cursor-cloud (moved: launch-outage)" in lab_outage.only_comment()


@pytest.mark.parametrize(
    "case",
    ["single-unregistered", "all-permanent-mixed", "mixed-permanent-and-transient"],
)
def test_permanent_unserved_assignment_times_out_visibly(tmp_path: Path, case: str) -> None:
    if case == "single-unregistered":
        runners = ("cursor-cloud",)
        allocation = QaAllocation(1, (("cursor-cloud", 100),))
        shares: dict[str, str] = {}
    else:
        runners = ("claude-cloud", "cursor-cloud")
        allocation = QaAllocation(1, (("claude-cloud", 0), ("cursor-cloud", 100)))
        shares = BOTH if case == "mixed-permanent-and-transient" else {}
    lab = Lab(
        tmp_path,
        gate="block",
        lanes=1,
        runners=runners,
        allocation=allocation,
        shares_usage_with=shares,
        timeout_minutes=5,
    )
    run = lab.run
    run_id = _ready_thread(lab)
    job_id = _qa_job_id(lab, run_id)
    [(initial_activity,)] = run.rows("SELECT last_activity_at FROM jobs WHERE id = ?", job_id)
    lab.worker.runners = {"claude-cloud": lab.fakes["claude-cloud"]}
    if case == "all-permanent-mixed":
        only_cursor = replace(
            run.thread.base.factory.qa,
            runners=tuple(item for item in run.thread.base.factory.qa.runners if item.name == "cursor-cloud"),
        )
        lab.worker.factory = lambda repo: replace(run.thread.base.factory, qa=only_cursor)
    elif case == "mixed-permanent-and-transient":
        pause = _pause(lab, "claude", 600)

    for step in range(15):
        lab.tick()
        if step == 1 and case != "mixed-permanent-and-transient":
            assert run.rows("SELECT state, last_activity_at FROM jobs WHERE id = ?", job_id) == [
                ("queued", initial_activity)
            ]
        run.dispatcher.reconcile_jobs()

    if case == "mixed-permanent-and-transient":
        assert run.rows("SELECT state FROM jobs WHERE id = ?", job_id) == [("queued",)]
        assert run.rows("SELECT event FROM job_events WHERE job_id = ? AND event = 'timed-out'", job_id) == []
        run.now[0] = pause.until + 1
        lab.tick(3)
        assert run.rows("SELECT state FROM jobs WHERE id = ?", job_id) == [("done",)]
        assert "Runner: assigned cursor-cloud, accepted claude-cloud (moved: unregistered)" in lab.only_comment()
        return

    [(state, last_activity)] = run.rows("SELECT state, last_activity_at FROM jobs WHERE id = ?", job_id)
    assert state == "failed"
    assert last_activity == initial_activity + 300.0
    events = [event for (event,) in run.rows("SELECT event FROM job_events WHERE job_id = ? ORDER BY id", job_id)]
    assert "qa-unserved" in events
    assert "timed-out" in events
    assert "qa-no-retry" in events


@pytest.mark.parametrize(
    "case",
    [
        "single-runner-factory-outage",
        "single-runner-base-commit-outage",
        "two-runner-fallback-factory-outage",
        "assigned-missing-storage-still-fails",
    ],
)
def test_assigned_runner_backoff_never_reads_factory_md_or_fails_on_outage(tmp_path: Path, case: str) -> None:
    if case == "two-runner-fallback-factory-outage":
        runners = ("claude-cloud", "cursor-cloud")
        allocation = QaAllocation(1, (("claude-cloud", 100), ("cursor-cloud", 0)))
        shares = BOTH
    else:
        runners = ("claude-cloud",)
        allocation = QaAllocation(1, (("claude-cloud", 100),))
        shares = {}
    lab = Lab(
        tmp_path,
        gate="block",
        lanes=1,
        runners=runners,
        allocation=allocation,
        shares_usage_with=shares,
    )
    run = lab.run
    run_id = _ready_thread(lab)
    job_id = _qa_job_id(lab, run_id)

    if case == "assigned-missing-storage-still-fails":
        _set_backoff(lab, "claude-cloud")
        lab.worker.evidence = {}
        lab.tick()
        assert run.rows("SELECT state FROM jobs WHERE id = ?", job_id) == [("failed",)]
        assert run.rows("SELECT event FROM job_events WHERE job_id = ? AND event = 'qa-no-plan'", job_id) == [
            ("qa-no-plan",)
        ]
        return

    if case == "two-runner-fallback-factory-outage":
        pause = _pause(lab, "cursor", 60)
        lab.fakes["claude-cloud"].launch_errors.append(UsageLimit("at limit"))
        lab.tick()
        assert run.rows("SELECT state FROM jobs WHERE id = ?", job_id) == [("queued",)]
        run.now[0] = pause.until + 1
        known = lab.worker.factory
        outage_until = run.now[0] + 90

        def flaky_factory(repo: str):
            if run.now[0] < outage_until:
                raise OSError("factory.md returned HTTP 503")
            return known(repo)

        lab.worker.factory = flaky_factory
        while run.now[0] < outage_until:
            lab.tick()
        run.dispatcher.reconcile_jobs()
        assert run.rows("SELECT state FROM jobs WHERE id = ?", job_id) == [("queued",)]
        assert run.rows("SELECT event FROM job_events WHERE job_id = ? AND event = 'qa-no-plan'", job_id) == []
        lab.tick(3)
        assert run.rows("SELECT state FROM jobs WHERE id = ?", job_id) == [("done",)]
        assert "Runner: assigned claude-cloud, accepted cursor-cloud (moved: backoff)" in lab.only_comment()
        return

    lab.fakes["claude-cloud"].launch_errors.append(UsageLimit("at limit"))
    lab.tick()
    assert run.rows("SELECT state FROM jobs WHERE id = ?", job_id) == [("queued",)]
    fetches: list[float] = []
    if case == "single-runner-factory-outage":
        known = lab.worker.factory

        def outage(repo: str):
            if run.now[0] < 1300:
                fetches.append(run.now[0])
                raise OSError("factory.md returned HTTP 503")
            return known(repo)

        lab.worker.factory = outage
    else:
        lab.worker = lab.new_worker()
        known_base = lab.worker.base_commit

        def base_outage(repo: str, branch: str, head: str) -> str:
            if run.now[0] < 1300:
                fetches.append(run.now[0])
                raise OSError("base fetch outage")
            return known_base(repo, branch, head)

        lab.worker.base_commit = base_outage

    while run.now[0] < 1300:
        lab.tick()
    assert fetches == []
    run.dispatcher.reconcile_jobs()
    lab.tick(2)
    assert run.rows("SELECT state FROM jobs WHERE id = ?", job_id) == [("done",)]
    assert run.rows("SELECT event FROM job_events WHERE job_id = ? AND event = 'qa-no-plan'", job_id) == []


def _enqueue_assigned(
    lab: Lab,
    ticket: str,
    selected: str,
    *fallbacks: str,
    ids: int = 1,
    head: str = HEAD_A,
    attempt: int = 1,
    model: str | None = None,
) -> str:
    run_id = f"run-{ticket}-{head[:4]}-{attempt}-{len(lab.run.qa_jobs())}"
    detail = {
        "action": "qa", "head": head, "scope": "full", "runner": selected, "arm": "primary",
        "scenarios": [f"qa-{n}" for n in range(1, ids + 1)], "live": live(ids, None),
        "regression": [], "new": [], "run_id": run_id, "pr_number": ticket,
        "assignment": {
            "assignment_id": f"assign-{ticket}",
            "policy_version": "v1",
            "selected": {"runner": selected, **({"model": model} if model else {})},
            "fallbacks": [{"runner": runner} for runner in fallbacks],
        },
    }
    return lab.run.queue.enqueue(
        JobRequest(
            repo=REPO, ticket_id=ticket, action="qa", recipient="qa", source_comment_id=f"c-{run_id}",
            timeout_seconds=300, head=head, attempt=attempt, detail=json.dumps(detail),
        ),
        dedupe_key=f"qa:{run_id}",
    ).id


def _read_only(db: Path) -> sqlite3.Connection:
    connection = sqlite3.connect(f"{db.as_uri()}?mode=ro", uri=True)
    connection.execute("PRAGMA query_only = ON")
    return connection


def _audit(lab: Lab):
    with closing(_read_only(lab.run.queue.path)) as connection:
        return reconcile_assignments(connection)


class _StartRecorder(FakeTransport):
    def __init__(self) -> None:
        super().__init__()
        self.invocations: list[Invocation] = []
        self.briefs: list[str] = []
        self.model: str | None = None

    def start(self, invocation: Invocation, nonce: str, stream_path: Path) -> WorkerHandle:
        self.invocations.append(invocation)
        self.briefs.append(invocation.stdin_path.read_text(encoding="utf-8"))
        self.starts.append(nonce)
        if self.start_error:
            raise self.start_error
        if self.model is not None:
            stream_path.write_text(json.dumps({"event": "init", "init": {"model": self.model}}) + "\n")
        return WorkerHandle("foreign" if self.wrong_nonce else nonce, "worker-1")


def _gemini_lab(
    tmp_path: Path, trial_env: dict[str, object], *, ws: TrialWorkspace | None = None, lanes: int = 1,
    approve: bool = True, wire: bool = True, profile_ws: TrialWorkspace | None = None,
    proof: Callable[[Invocation], object] = _stop_proof, attempts: Path | None = None,
) -> tuple[Lab, _StartRecorder]:
    lab = Lab(tmp_path / "lab", gate="block", lanes=lanes, runners=("claude-cloud",))
    lab.silent.add((0, 1))
    transport = _StartRecorder()
    runner = GeminiTrialRunner(
        ws or trial_env["ws"], transport, attempts or tmp_path / "attempts", clock=lambda: transport.now,
        environ=trial_env["caller_env"],
    )
    neon = Lane(lane_id="profile", brief="", repo=REPO, base_ref="main", environment_name="", model=NEON_LOW)
    if wire:
        lab.worker.runners = {**lab.fakes, GEMINI_TRIAL: runner}
    if approve:
        lab.worker.trial = TrialApproval(
            profile=stop_profile(build_invocation(profile_ws or trial_env["ws"], neon))["digest"],
            proof=proof(build_invocation(trial_env["ws"], neon)),
        )
    return lab, transport


@pytest.mark.parametrize("_qa_runner_backend", ["fake"], indirect=True)
def test_gemini_trial_starts_one_isolated_neon_low_lane(tmp_path: Path, trial_env: dict[str, object]) -> None:
    lab, transport = _gemini_lab(tmp_path, trial_env)
    job_id = _enqueue_assigned(lab, "6711", GEMINI_TRIAL, model=NEON_LOW)
    lab.tick()
    waiting = _enqueue_assigned(lab, "6712", GEMINI_TRIAL, model=NEON_LOW)
    lab.tick(3)

    assert len(transport.starts) == 1
    assert lab.run.rows("SELECT job_id, runner, state FROM qa_lanes") == [(job_id, GEMINI_TRIAL, "running")]
    [invocation] = transport.invocations
    assert invocation.argv[invocation.argv.index("--model") + 1] == NEON_LOW
    worker_root = trial_env["ws"].worker_root
    assert Path(invocation.env["HOME"]).is_relative_to(worker_root)
    assert Path(invocation.env["QA_EVIDENCE_DIR"]).is_relative_to(worker_root)
    [record] = [json.loads(path.read_text()) for path in (tmp_path / "attempts").iterdir()]
    assert (record["worker_root"], record["state"]) == (str(worker_root), "started")
    assert lab.run.rows("SELECT state FROM jobs WHERE id = ?", waiting) == [("queued",)]
    assert _assignment_events(lab, waiting, "qa-unserved")[-1]["reasons"] == {GEMINI_TRIAL: "capacity"}
    assert lab.posted == {}


def _other_profile(invocation: Invocation) -> dict[str, object]:
    without_origin = replace(invocation, env={k: v for k, v in invocation.env.items() if k != "QA_ORIGIN"})
    return _stop_proof(invocation, profile=stop_profile(without_origin))


def _unbound_workspace(lane: Lane) -> TrialWorkspace:
    raise LaunchFailed("fixture-unbound")


def _trial_workspace(ws: TrialWorkspace, tmp_path: Path, kind: str) -> object:
    if kind == "no-browser":
        return replace(ws, browser=tmp_path / "no-browser")
    if kind == "unbound":
        return _unbound_workspace
    return lambda lane: replace(ws, worker_root=Path("relative-root"))


_REFUSALS: dict[str, tuple[dict[str, object], str | None, str]] = {
    "old-worker": ({"approve": False, "wire": False}, NEON_LOW, "unconfigured"),
    "missing-capability": ({"wire": False}, NEON_LOW, "unregistered"),
    "runner-without-approval": ({"approve": False}, NEON_LOW, "unconfigured"),
    "mismatched-model": ({}, "gemini-4-neon-high", "trial-refused"),
    "missing-model": ({}, None, "trial-refused"),
    "unapproved-profile": ({"profile_ws": "no-origin"}, NEON_LOW, "trial-refused"),
    "proof-missing": ({"proof": lambda inv: None}, NEON_LOW, "trial-refused"),
    "proof-stale-schema": ({"proof": lambda inv: _stop_proof(inv, schema_version=1)}, NEON_LOW, "trial-refused"),
    "proof-stale-runtime": (
        {"proof": lambda inv: _stop_proof(inv, runtime={**stop_runtime(), "digest": "sha256:0"})},
        NEON_LOW, "trial-refused",
    ),
    "proof-refused": ({"proof": lambda inv: _stop_proof(inv, status="refused")}, NEON_LOW, "trial-refused"),
    "proof-mismatched": ({"proof": _other_profile}, NEON_LOW, "trial-refused"),
    "preflight-refused": ({"ws": "no-browser"}, NEON_LOW, "trial-refused"),
    "workspace-unbound": ({"ws": "unbound"}, NEON_LOW, "trial-refused"),
    "workspace-unclean": ({"ws": "unclean"}, NEON_LOW, "trial-refused"),
    "two-slices": ({"lanes": 2}, NEON_LOW, "trial-refused"),
}


@pytest.mark.parametrize("_qa_runner_backend", ["fake"], indirect=True)
@pytest.mark.parametrize("fallback", [True, False], ids=["fallback", "no-fallback"])
@pytest.mark.parametrize("case", [*_REFUSALS, "legacy-unassigned"])
def test_gemini_trial_refusals_move_or_requeue_without_pass(
    tmp_path: Path, trial_env: dict[str, object], case: str, fallback: bool,
) -> None:
    ws: TrialWorkspace = trial_env["ws"]
    options, model, reason = _REFUSALS.get(case, ({}, NEON_LOW, ""))
    options = {
        **options,
        **({"profile_ws": replace(ws, origin=None)} if options.get("profile_ws") else {}),
        **({"ws": _trial_workspace(ws, tmp_path, options["ws"])} if options.get("ws") else {}),
    }
    lab, transport = _gemini_lab(tmp_path, trial_env, **options)
    ids = 2 if case == "two-slices" else 1
    if case == "legacy-unassigned":
        job_id = lab.enqueue(ids=1, ticket="6711", runner=GEMINI_TRIAL)
    else:
        fallbacks = ("claude-cloud",) if fallback else ()
        job_id = _enqueue_assigned(lab, "6711", GEMINI_TRIAL, *fallbacks, ids=ids, model=model)
    lab.tick(6)

    assert transport.starts == []
    assert list((tmp_path / "attempts").iterdir()) == []
    assert lab.posted == {}
    reasons = [gap for (gap,) in lab.run.rows("SELECT reason FROM qa_lanes WHERE state IN ('gap', 'timed-out')")]
    assert [gap for gap in reasons if gap and gap.startswith("launch-failed:")] == []
    if case == "legacy-unassigned":
        assert lab.run.rows("SELECT state FROM jobs WHERE id = ?", job_id) == [("queued",)]
        assert lab.run.rows("SELECT lane_id FROM qa_lanes") == []
        return
    if fallback:
        assert lab.run.rows("SELECT DISTINCT runner FROM qa_lanes") == [("claude-cloud",)]
        assert len(lab.fakes["claude-cloud"].launched) == ids
        moved = _assignment_events(lab, job_id, "qa-runner-moved")
        assert [(event["from"], event["to"], event["reason"]) for event in moved] == [
            (GEMINI_TRIAL, "claude-cloud", reason)
        ]
        [audit] = [item for item in _audit(lab).jobs if item.job_id == job_id]
        assert (audit.assigned, audit.actual, audit.move_reason) == (GEMINI_TRIAL, "claude-cloud", reason)
        return
    events = _assignment_events(lab, job_id, "qa-unserved")
    lab.tick(6)
    assert _assignment_events(lab, job_id, "qa-unserved") == events
    assert events[-1]["reasons"] == {GEMINI_TRIAL: reason}
    assert lab.run.rows("SELECT state FROM jobs WHERE id = ?", job_id) == [("queued",)]
    assert lab.run.rows("SELECT lane_id FROM qa_lanes") == []
    [audit] = [item for item in _audit(lab).jobs if item.job_id == job_id]
    assert (audit.state, audit.unserved_reasons) == ("unserved", {GEMINI_TRIAL: reason})
    assert transport.starts == []
    assert lab.posted == {}


@pytest.mark.parametrize("_qa_runner_backend", ["fake"], indirect=True)
def test_trial_approval_admits_only_the_gemini_neon_low_runner() -> None:
    assert TrialApproval(profile="sha256:p", proof={}).model == NEON_LOW
    with pytest.raises(ValueError, match="model"):
        TrialApproval(profile="sha256:p", proof={}, model="gemini-4-neon-high")
    with pytest.raises(ValueError, match="runner"):
        TrialApproval(profile="sha256:p", proof={}, runner="claude-cloud")


@pytest.mark.parametrize("_qa_runner_backend", ["fake"], indirect=True)
@pytest.mark.parametrize("trial_model", [NEON_LOW, "gemini-4-neon-high", None])
def test_gemini_trial_never_starts_as_a_fallback(
    tmp_path: Path, trial_env: dict[str, object], trial_model: str | None,
) -> None:
    lab, transport = _gemini_lab(tmp_path, trial_env)
    job_id = _enqueue_assigned(lab, "6711", "claude-cloud", GEMINI_TRIAL, model=NEON_LOW)
    with lab.run.queue.connect() as connection:
        [(raw,)] = connection.execute("SELECT detail FROM jobs WHERE id = ?", (job_id,)).fetchall()
        detail = json.loads(raw)
        detail["assignment"]["fallbacks"] = [
            {"runner": GEMINI_TRIAL, **({"model": trial_model} if trial_model else {})}
        ]
        connection.execute("UPDATE jobs SET detail = ? WHERE id = ?", (json.dumps(detail), job_id))
    lab.fakes["claude-cloud"].launch_errors.append(RunnerOutage("upstream 503"))
    lab.tick(3)

    assert transport.starts == []
    assert list((tmp_path / "attempts").iterdir()) == []
    assert lab.run.rows("SELECT lane_id FROM qa_lanes") == []
    assert lab.run.rows("SELECT state FROM jobs WHERE id = ?", job_id) == [("queued",)]
    assert lab.posted == {}


def _crash_before_trial_launch(lab: Lab) -> None:
    def crash(*_args):
        raise SystemExit("worker killed")

    lab.worker._lane = crash
    with pytest.raises(SystemExit):
        lab.tick()
    del lab.worker._lane
    assert lab.run.rows("SELECT runner, agent_id, launch_called_at IS NOT NULL FROM qa_lanes") == [
        (GEMINI_TRIAL, None, 1)
    ]


@pytest.mark.parametrize("_qa_runner_backend", ["fake"], indirect=True)
@pytest.mark.parametrize("approved", [True, False], ids=["approved", "trial-none"])
def test_cancelling_an_unlaunched_trial_lane_never_starts_gemini(
    tmp_path: Path, trial_env: dict[str, object], approved: bool,
) -> None:
    ws: TrialWorkspace = trial_env["ws"]
    lab, transport = _gemini_lab(
        tmp_path, trial_env, lanes=2, profile_ws=replace(ws, origin=None), proof=lambda inv: None,
    )
    job_id = _enqueue_assigned(lab, "6711", GEMINI_TRIAL, ids=2, model="gemini-4-neon-high")
    _crash_before_trial_launch(lab)
    if not approved:
        lab.worker.trial = None
    with lab.run.queue.connect() as connection:
        connection.execute("UPDATE jobs SET state = 'cancelled' WHERE id = ?", (job_id,))
    lab.tick(2)

    assert transport.starts == []
    assert list((tmp_path / "attempts").iterdir()) == []
    assert lab.run.rows("SELECT state FROM qa_lanes") == [("cancelled",)]
    assert [line for line in lab.logs if "stop failed" in line] == []


@pytest.mark.parametrize("_qa_runner_backend", ["fake"], indirect=True)
def test_cancelling_a_trial_lane_stops_an_attempt_the_worker_never_recorded(
    tmp_path: Path, trial_env: dict[str, object],
) -> None:
    lab, transport = _gemini_lab(tmp_path, trial_env)
    job_id = _enqueue_assigned(lab, "6711", GEMINI_TRIAL, model=NEON_LOW)
    trial_launch = lab.worker._trial_launch

    def crash(*args):
        trial_launch(*args)
        raise SystemExit("worker killed")

    lab.worker._trial_launch = crash
    with pytest.raises(SystemExit):
        lab.tick()
    del lab.worker._trial_launch
    assert len(transport.starts) == 1
    assert lab.run.rows("SELECT agent_id FROM qa_lanes") == [(None,)]
    with lab.run.queue.connect() as connection:
        connection.execute("UPDATE jobs SET state = 'cancelled' WHERE id = ?", (job_id,))
    lab.tick(2)

    assert len(transport.starts) == 1
    assert transport.terminated == [WorkerHandle(transport.starts[0], "worker-1")]
    assert lab.run.rows("SELECT state FROM qa_lanes") == [("cancelled",)]


def _attempt_records(tmp_path: Path) -> list[dict]:
    return [json.loads(path.read_text()) for path in (tmp_path / "attempts").iterdir()]


@pytest.mark.parametrize("_qa_runner_backend", ["fake"], indirect=True)
@pytest.mark.parametrize("fallback", [True, False], ids=["fallback", "no-fallback"])
@pytest.mark.parametrize("cause", ["start-raises", "wrong-nonce", "replayed-reserved"])
def test_gemini_trial_uncertain_start_is_stopped_before_the_lane_moves(
    tmp_path: Path, trial_env: dict[str, object], cause: str, fallback: bool,
) -> None:
    lab, transport = _gemini_lab(tmp_path, trial_env)
    fallbacks = ("claude-cloud",) if fallback else ()
    job_id = _enqueue_assigned(lab, "6770", GEMINI_TRIAL, *fallbacks, model=NEON_LOW)
    if cause == "replayed-reserved":
        transport.start_error = SystemExit("worker killed")
        with pytest.raises(SystemExit):
            lab.tick()
        transport.start_error = None
        assert [record["state"] for record in _attempt_records(tmp_path)] == ["reserved"]
    elif cause == "start-raises":
        transport.start_error = OSError("lost launch response")
    else:
        transport.wrong_nonce = True
    lab.tick()

    [nonce] = transport.starts
    [record] = _attempt_records(tmp_path)
    assert record["state"] == "torn-down"
    assert transport.terminated == transport.confirmed == [WorkerHandle(nonce, None)]
    assert not trial_env["ws"].worker_root.exists()
    if fallback:
        moved = _assignment_events(lab, job_id, "qa-runner-moved")
        assert [(event["from"], event["to"], event["reason"]) for event in moved] == [
            (GEMINI_TRIAL, "claude-cloud", "launch-outage")
        ]
        assert lab.run.rows("SELECT DISTINCT runner FROM qa_lanes") == [("claude-cloud",)]
    else:
        assert _assignment_events(lab, job_id, "qa-unserved")[-1]["reasons"] == {GEMINI_TRIAL: "launch-outage"}
        assert lab.run.rows("SELECT state FROM jobs WHERE id = ?", job_id) == [("queued",)]
        assert lab.run.rows("SELECT lane_id FROM qa_lanes") == []
    assert lab.posted == {}


@pytest.mark.parametrize("_qa_runner_backend", ["fake"], indirect=True)
@pytest.mark.parametrize("site", ["intake", "deadline"])
@pytest.mark.parametrize("model", [NEON_LOW, "gemini-4-neon-high", None], ids=["neon-low", "substituted", "no-init"])
def test_gemini_trial_reports_only_a_verified_neon_low_attempt(
    tmp_path: Path, trial_env: dict[str, object], site: str, model: str | None,
) -> None:
    lab, transport = _gemini_lab(tmp_path, trial_env)
    transport.model = model
    _enqueue_assigned(lab, "6770", GEMINI_TRIAL, model=NEON_LOW)
    lab.tick()
    lab.silent.clear()
    if site == "deadline":
        [(run_id,)] = lab.run.rows("SELECT run_id FROM qa_lanes")
        lab.storage._upload(lane_prefix(REPO, run_id, 1).rstrip("/"))
        lab.run.now[0] += 3600
    lab.tick(4)

    assert len(transport.starts) == 1
    assert [record["state"] for record in _attempt_records(tmp_path)] == ["torn-down"]
    if model == NEON_LOW:
        assert lab.lanes() == [(0, "head", 1, "reported", None, GEMINI_TRIAL)]
        assert "result=PASS" in lab.only_comment()
        return
    assert [body for _, body in lab.posted.values() if "result=PASS" in body] == []
    assert lab.lanes() == [
        (0, "head", 1, "dropped", "model-unverified", GEMINI_TRIAL),
        (0, "head", 2, "gap", "trial-refused:lane-shape", GEMINI_TRIAL),
    ]


@pytest.mark.parametrize("_qa_runner_backend", ["fake"], indirect=True)
@pytest.mark.parametrize("invalid", ["malformed-bundle", "rejected-result"])
def test_gemini_trial_invalid_bundle_never_restarts_gemini(
    tmp_path: Path, trial_env: dict[str, object], invalid: str,
) -> None:
    lab, transport = _gemini_lab(tmp_path, trial_env)
    transport.model = NEON_LOW
    lab.silent.clear()
    if invalid == "malformed-bundle":
        lab.malformed_bundle.add((0, 1))
    else:
        lab.broken[(0, 1)] = lambda result: result.pop("commit")
    _enqueue_assigned(lab, "6770", GEMINI_TRIAL, model=NEON_LOW)
    lab.tick(4)

    assert len(transport.starts) == 1
    assert [record["state"] for record in _attempt_records(tmp_path)] == ["torn-down"]
    assert not trial_env["ws"].worker_root.exists()
    [first, second] = lab.lanes()
    assert first[3] == "dropped" and first[4] in ("evidence-refused", "wrong-commit")
    assert second[2:5] == (2, "gap", "trial-refused:lane-shape")
    assert [body for _, body in lab.posted.values() if "result=PASS" in body] == []


@pytest.mark.parametrize("_qa_runner_backend", ["fake"], indirect=True)
@pytest.mark.parametrize(
    "point",
    ["uncertain-start", "invalid-bundle", "deadline", "ended-no-bundle", "ended-pending-bundle", "ended-storage-error"],
)
def test_gemini_trial_unconfirmed_stop_keeps_the_cleanup_obligation(
    tmp_path: Path, trial_env: dict[str, object], point: str,
) -> None:
    lab, transport = _gemini_lab(tmp_path, trial_env)
    job_id = _enqueue_assigned(lab, "6770", GEMINI_TRIAL, model=NEON_LOW)
    transport.gone = None
    if point == "uncertain-start":
        transport.start_error = OSError("lost launch response")
    elif point == "invalid-bundle":
        lab.silent.clear()
        lab.malformed_bundle.add((0, 1))
    elif point.startswith("ended-"):
        transport.poll_state = "exited"
    if point == "ended-pending-bundle":
        lab.silent.clear()
        lab.unbundled.add((0, 1))
    elif point == "ended-storage-error":
        lab.storage.fail.extend(StorageError("listing down") for _ in range(20))
    lab.tick()
    if point == "deadline":
        lab.run.now[0] += 3600
    lab.tick(3)

    def lane() -> list[tuple]:
        return lab.run.rows("SELECT state, reason, runner FROM qa_lanes")

    def events(name: str) -> int:
        return len(lab.run.rows("SELECT 1 FROM job_events WHERE job_id = ? AND event = ?", job_id, name))

    [(state, reason, runner)] = lane()
    assert (state, runner) == ("launching" if point == "uncertain-start" else "running", GEMINI_TRIAL)
    if point == "deadline":
        assert reason.startswith("timeout-stop-unconfirmed:")
    assert events("qa-stop-unconfirmed") >= 2
    assert events("qa-stop-confirmed") == 0
    if point.startswith("ended-"):
        assert reason is None
    assert [record["state"] for record in _attempt_records(tmp_path)] == ["shutdown-unknown"]
    assert lab.posted == {}

    other, other_transport = _gemini_lab(tmp_path / "other", trial_env, attempts=tmp_path / "attempts")
    other_job = _enqueue_assigned(other, "6771", GEMINI_TRIAL, model=NEON_LOW)
    other.tick(2)
    assert other_transport.starts == []
    assert _assignment_events(other, other_job, "qa-unserved")[0]["reasons"] == {GEMINI_TRIAL: "launch-outage"}

    transport.gone = True
    lab.storage.fail.clear()
    lab.tick(3)
    assert len(transport.starts) == 1
    assert events("qa-stop-confirmed") == 1
    assert [record["state"] for record in _attempt_records(tmp_path)] == ["torn-down"]
    assert not trial_env["ws"].worker_root.exists()
    if point == "uncertain-start":
        assert lane() == []
        assert _assignment_events(lab, job_id, "qa-unserved")[0]["reasons"] == {GEMINI_TRIAL: "launch-outage"}
    elif point == "invalid-bundle":
        assert [row[3:5] for row in lab.lanes()] == [
            ("dropped", "evidence-refused"), ("gap", "trial-refused:lane-shape"),
        ]
    elif point == "deadline":
        assert lane() == [("timed-out", "no-result-in-time", GEMINI_TRIAL)]
    else:
        reason = "handover-ended" if point == "ended-pending-bundle" else "ended-without-result"
        assert lane() == [("gap", reason, GEMINI_TRIAL)]


@pytest.mark.parametrize("_qa_runner_backend", ["fake"], indirect=True)
@pytest.mark.parametrize("fallback", [True, False], ids=["fallback", "no-fallback"])
def test_gemini_trial_uncertain_start_is_stopped_before_the_lane_moves_while_records_are_busy(
    tmp_path: Path, trial_env: dict[str, object], fallback: bool,
) -> None:
    lab, transport = _gemini_lab(tmp_path, trial_env)
    fallbacks = ("claude-cloud",) if fallback else ()
    _enqueue_assigned(lab, "6770", GEMINI_TRIAL, *fallbacks, model=NEON_LOW)
    transport.start_error = OSError("lost launch response")
    transport.gone = None
    lab.tick()
    assert [record["state"] for record in _attempt_records(tmp_path)] == ["shutdown-unknown"]

    fd = os.open(tmp_path / "attempts", os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        lab.tick()
    finally:
        os.close(fd)

    def lanes() -> list[tuple]:
        return lab.run.rows("SELECT state, runner FROM qa_lanes")

    assert lanes() == [("launching", GEMINI_TRIAL)]
    transport.gone = True
    lab.tick(3)
    assert [record["state"] for record in _attempt_records(tmp_path)] == ["torn-down"]
    assert not trial_env["ws"].worker_root.exists()
    if fallback:
        assert lanes() == [("running", "claude-cloud")]
    else:
        assert lanes() == []
        assert lab.run.rows("SELECT state FROM jobs") == [("queued",)]


@pytest.mark.parametrize("_qa_runner_backend", ["fake"], indirect=True)
def test_gemini_trial_capability_is_not_advertised(tmp_path: Path, trial_env: dict[str, object]) -> None:
    assert GEMINI_TRIAL not in registered()
    assert GEMINI_TRIAL not in QA_RUNNERS
    assert GEMINI_TRIAL not in _POST_BOOT_RUNNERS

    lab, transport = _gemini_lab(tmp_path, trial_env)
    manifests: list[str] = []
    lab.worker.environment_manifest = lambda plan, row, runner: manifests.append(runner)
    _enqueue_assigned(lab, "6711", GEMINI_TRIAL, model=NEON_LOW)
    lab.tick(2)
    [brief] = transport.briefs
    assert manifests == []
    assert "## Environment manifest" not in brief
    assert "lane-investigate" not in brief
    assert "exploration" not in brief.lower()

    idle, idle_transport = _gemini_lab(tmp_path / "idle", trial_env, approve=False)
    _enqueue_assigned(idle, "6713", GEMINI_TRIAL, "claude-cloud", model=NEON_LOW)
    idle.tick(3)
    assert idle_transport.starts == []
    assert len(idle.fakes["claude-cloud"].launched) == 1


class _UncertainStart(_StartRecorder):
    def start(self, invocation: Invocation, nonce: str, stream_path: Path) -> WorkerHandle:
        self.starts.append(nonce)
        raise RuntimeError(f"provider body {{'account_id': '{_ACCOUNT_SENTINEL}'}} {_STREAM_SENTINEL}")


class _NamedHandle(_StartRecorder):
    def start(self, invocation: Invocation, nonce: str, stream_path: Path) -> WorkerHandle:
        super().start(invocation, nonce, stream_path)
        return WorkerHandle(nonce, _HANDLE_SENTINEL)

    def poll(self, handle: WorkerHandle) -> PollResult:
        return super().poll(replace(handle, handle_id="worker-1"))


_ACCOUNT_SENTINEL = "acct-6671-sentinel"
_STREAM_SENTINEL = "STREAM SENTINEL 6671"
_HANDLE_SENTINEL = "handle-6671-sentinel"


def _audit_by_id(lab: Lab) -> dict[str, Any]:
    return {job.job_id: job for job in _audit(lab).jobs}


def _diagnosis(lab: Lab):
    until = datetime.fromtimestamp(lab.run.now[0] + 1, timezone.utc)
    return build_diagnosis(
        load_observations_from_db(lab.run.queue.path, repo=REPO, until=until), repo=REPO,
        since=datetime.fromtimestamp(0, timezone.utc), until=until,
    )


@pytest.mark.parametrize("_qa_runner_backend", ["fake"], indirect=True)
def test_gemini_trial_assignments_reconcile_actual_versus_assigned(
    tmp_path: Path, trial_env: dict[str, object],
) -> None:
    lab, transport = _gemini_lab(tmp_path, trial_env)
    run = lab.run
    lab.silent.clear()
    legacy_served = _enqueue_assigned(lab, "1", "claude-cloud")
    legacy_moved = _enqueue_assigned(lab, "2", "cursor-cloud", "claude-cloud")
    lab.tick(8)
    assert run.rows("SELECT state FROM jobs WHERE id IN (?, ?)", legacy_served, legacy_moved) == [
        ("done",), ("done",)
    ]
    legacy = _audit_by_id(lab)

    lab.silent.add((0, 1))
    served = _enqueue_assigned(lab, "3", GEMINI_TRIAL, model=NEON_LOW)
    lab.tick()
    active = _audit_by_id(lab)[served]
    assert (active.state, active.assigned, active.actual, active.move_reason) == (
        "active", GEMINI_TRIAL, GEMINI_TRIAL, None
    )
    with run.queue.connect() as connection:
        connection.execute("UPDATE jobs SET state = 'cancelled' WHERE id = ?", (served,))
    lab.tick(2)
    assert run.rows("SELECT state FROM qa_lanes WHERE job_id = ?", served) == [("cancelled",)]

    moved = _enqueue_assigned(lab, "4", GEMINI_TRIAL, "claude-cloud", model="gemini-4-neon-high")
    lab.tick(2)
    unavailable = _enqueue_assigned(lab, "5", GEMINI_TRIAL, model="gemini-4-neon-high")
    lab.tick(2)

    db = run.queue.path
    before = db.read_bytes()
    report = _audit(lab)
    export = qa_provider_eval.export(db=db, until=datetime.fromtimestamp(run.now[0], timezone.utc), limit=50)
    _diagnosis(lab)
    assert db.read_bytes() == before

    by_id = {job.job_id: job for job in report.jobs}
    assert len(transport.starts) == 1
    assert (by_id[served].state, by_id[served].assigned, by_id[served].actual) == (
        "terminal", GEMINI_TRIAL, GEMINI_TRIAL
    )
    assert (by_id[moved].assigned, by_id[moved].actual, by_id[moved].move_reason) == (
        GEMINI_TRIAL, "claude-cloud", "trial-refused"
    )
    assert (by_id[unavailable].state, by_id[unavailable].actual, by_id[unavailable].unserved_reasons) == (
        "unserved", None, {GEMINI_TRIAL: "trial-refused"}
    )
    assert {job_id: by_id[job_id] for job_id in legacy} == legacy
    assert (legacy[legacy_moved].actual, legacy[legacy_moved].move_reason) == ("claude-cloud", "unconfigured")
    assert (report.total, report.terminal, report.active, report.unserved) == (5, 3, 1, 1)
    assert report.reconciled is True
    assert export.reconciled is True
    assert export.assigned["unknown"] == 3
    assert GEMINI_TRIAL not in qa_provider_eval.render(export)


_LEGACY_LANES = {
    "claude-cloud": ("session_01AbCdEf", "https://claude.ai/code/session_01AbCdEf"),
    "cursor-cloud": (
        "bc-00000000-0000-4000-8000-000000000001",
        "https://cursor.com/agents?id=bc-00000000-0000-4000-8000-000000000001",
    ),
    "local-docker": ("orch-qa-lane-1", "docker://local/orch-qa-lane-1"),
}


@pytest.mark.parametrize("runner", sorted(_LEGACY_LANES))
@pytest.mark.parametrize("assigned", [None, "claude-cloud"], ids=["unassigned", "assigned"])
def test_legacy_assignment_records_round_trip_unchanged(runner: str, assigned: str | None) -> None:
    fallbacks = (runner,) if assigned and runner != assigned else ()
    raw = {
        "action": "qa", "head": HEAD_A, "scope": "full", "runner": runner, "arm": "primary",
        "scenarios": ["qa-1"], "live": [{"id": "qa-1", "criterion": "ac-1"}], "regression": [], "new": [],
        "run_id": "run-5897", "pr_number": "833",
        **({"assignment": {
            "assignment_id": "assign-1", "policy_version": "v1", "selected": {"runner": assigned},
            "fallbacks": [{"runner": name} for name in fallbacks],
        }} if assigned else {}),
    }
    detail = Detail.of(raw)
    assert detail.assignment == (
        Assignment(assigned, fallbacks, "assign-1", "v1", None) if assigned else None
    )
    assert (detail.runner, detail.run_id, detail.pr, detail.ids) == (runner, "run-5897", 833, ("qa-1",))

    agent_id, url = _LEGACY_LANES[runner]
    row = replace(
        _lane_row(slice_no=0, kind="head", lane_no=1, scenarios=("qa-1",), state="running"),
        runner=runner, agent_id=agent_id, agent_url=url,
    )
    detail = replace(detail, live={"qa-1": {"id": "qa-1", "criterion": "ac-1"}})
    receipt = f"Runner: assigned {assigned}, accepted {runner}\n\n" if assigned else ""
    assert render_comment(
        None, detail, decide([row], detail), runner=runner, attempt=1, lanes=[(row, "running")]
    ) == (
        f"<!-- orch:v1 kind=qa from=grok-bot role=qa head={HEAD_A} result=BLOCKED scope=full lanes=1 "
        f"runner={runner} arm=primary attempt=1 -->\n\n## QA result: BLOCKED\n\n{receipt}"
        "| Scenario | Criterion | Result |\n| --- | --- | --- |\n| qa-1 | ac-1 | Not run |\n\n"
        "Gaps:\n- qa-1: not run at the head commit\n\n"
        f"Lanes:\n- lane 1 (head): {url} running\n\n<!-- qa-run run-5897 -->\n"
    )


def _public_surfaces(lab: Lab) -> dict[str, str]:
    with lab.run.queue.connect() as connection:
        job = job_from_row(connection.execute("SELECT * FROM jobs WHERE action = 'qa'").fetchone(), connection)
        rows = [LaneRow.of(row) for row in connection.execute("SELECT * FROM qa_lanes ORDER BY lane_no")]
    plan = lab.worker._plan(job)
    comment = render_comment(
        plan, plan.detail, decide(rows, plan.detail), runner=GEMINI_TRIAL, attempt=1,
        lanes=[(row, row.state) for row in rows],
    )
    diagnosis = _diagnosis(lab)
    export = qa_provider_eval.export(
        db=lab.run.queue.path, until=datetime.fromtimestamp(lab.run.now[0], timezone.utc), limit=50,
    )
    return {
        "comment": comment,
        "posted": "\n".join(body for _, body in lab.posted.values()),
        "logs": "\n".join(lab.logs),
        "events": "\n".join(str(detail) for (detail,) in lab.run.rows("SELECT detail FROM job_events")),
        "reasons": "\n".join(str(reason) for (reason,) in lab.run.rows("SELECT reason FROM qa_lanes")),
        "audit": json.dumps([asdict(job) for job in _audit(lab).jobs]),
        "export": qa_provider_eval.render(export),
        "diagnosis": render_text(diagnosis) + json.dumps(report_to_dict(diagnosis)),
    }


@pytest.mark.parametrize("_qa_runner_backend", ["fake"], indirect=True)
@pytest.mark.parametrize("case", ["start-uncertain", "adopted-running", "workspace-free-text"])
def test_gemini_trial_public_output_is_redacted(
    tmp_path: Path, trial_env: dict[str, object], case: str,
) -> None:
    ws: TrialWorkspace = trial_env["ws"]
    if case == "workspace-free-text":
        def leaky(lane: Lane) -> TrialWorkspace:
            raise LaunchFailed(f"provider body {{'account_id': '{_ACCOUNT_SENTINEL}'}} {_STREAM_SENTINEL}")

        lab, transport = _gemini_lab(tmp_path, trial_env, ws=leaky)
    else:
        lab, transport = _gemini_lab(tmp_path, trial_env)
    recorder = (_UncertainStart if case == "start-uncertain" else _NamedHandle)()
    trial = lab.worker.runners[GEMINI_TRIAL]
    trial.transport = recorder
    recorder.now = transport.now
    trial.clock = lambda: recorder.now
    job_id = _enqueue_assigned(lab, "6671", GEMINI_TRIAL, model=NEON_LOW)

    if case == "adopted-running":
        trial_launch = lab.worker._trial_launch

        def crash(*args):
            trial_launch(*args)
            raise SystemExit("worker killed")

        lab.worker._trial_launch = crash
        with pytest.raises(SystemExit):
            lab.tick()
        del lab.worker._trial_launch
    lab.tick(3)

    surfaces = _public_surfaces(lab)
    private = (
        *recorder.starts, _HANDLE_SENTINEL, _ACCOUNT_SENTINEL, _STREAM_SENTINEL,
        str(ws.worker_root), str(tmp_path / "attempts"),
    )
    assert bool(recorder.starts) == (case != "workspace-free-text")
    for name, surface in surfaces.items():
        for secret in private:
            assert secret not in surface, f"{secret!r} leaked into {name}"
    assert GEMINI_TRIAL in surfaces["comment"]
    if case == "adopted-running":
        assert lab.run.rows("SELECT runner, state FROM qa_lanes") == [(GEMINI_TRIAL, "running")]
        assert "local-trial://gemini-trial-<attempt>" in surfaces["comment"]
    if case == "start-uncertain":
        assert "attempt-uncertain: gemini-trial-<attempt>" in surfaces["logs"]
    if case == "workspace-free-text":
        assert "trial-refused (LaunchFailed)" in surfaces["logs"]
        assert _assignment_events(lab, job_id, "qa-unserved")[-1]["reasons"] == {GEMINI_TRIAL: "trial-refused"}


def _trial_row(lab: Lab) -> LaneRow:
    with lab.run.queue.connect() as connection:
        found = connection.execute("SELECT * FROM qa_lanes WHERE attempt = 1").fetchone()
    return LaneRow.of(found)


def _trial_receipt(lab: Lab, row: LaneRow, phase: str) -> None:
    receipt = {
        "schema": 1, "run_id": row.run_id, "lane": row.lane_no, "attempt": row.attempt,
        "commit": row.commit, "phase": phase, "outcome": "ok",
    }
    key = lane_prefix(REPO, row.run_id, row.lane_no) + STARTUP_DIR + f"{phase}.json"
    lab.storage.objects[key] = json.dumps(receipt).encode()


def _trial_checkpoint(lab: Lab, row: LaneRow) -> None:
    from tests.test_qa_cloud_checkpoints import note, png

    prefix = lane_prefix(REPO, row.run_id, row.lane_no) + LIVE_DIR
    lab.storage.objects[prefix + "s-1.json"] = note("s-1", "visible")
    lab.storage.objects[prefix + "s-1.png"] = png()


def _trial_thread(lab: Lab, model: str = NEON_LOW) -> str:
    job_id = _qa_job_id(lab, _ready_thread(lab))
    with lab.run.queue.connect() as connection:
        [(raw,)] = connection.execute("SELECT detail FROM jobs WHERE id = ?", (job_id,)).fetchall()
        detail = json.loads(raw)
        detail["assignment"] = {
            "assignment_id": "assign-6771", "policy_version": "v1",
            "selected": {"runner": GEMINI_TRIAL, "model": model}, "fallbacks": [],
        }
        connection.execute("UPDATE jobs SET detail = ? WHERE id = ?", (json.dumps(detail), job_id))
    return job_id


def _restart_trial(lab: Lab, trial_env: dict[str, object], transport: _StartRecorder, attempts: Path) -> None:
    environ, trial = lab.worker.environ, lab.worker.trial
    lab.worker = lab.new_worker()
    lab.worker.environ = environ
    lab.worker.trial = trial
    lab.worker.runners = {**lab.fakes, GEMINI_TRIAL: GeminiTrialRunner(
        trial_env["ws"], transport, attempts, clock=lambda: transport.now, environ=trial_env["caller_env"],
    )}


@pytest.mark.parametrize("_qa_runner_backend", ["fake"], indirect=True)
def test_gemini_trial_lane_reports_through_the_real_handoff(
    tmp_path: Path, trial_env: dict[str, object], replay_root: Path,
) -> None:
    lab, transport = _gemini_lab(tmp_path, trial_env)
    transport.model = NEON_LOW
    lab.worker.environ = {telemetry.REPLAY_ROOT_ENV: str(replay_root)}
    job_id = _trial_thread(lab)
    lab.tick()
    row = _trial_row(lab)
    assert _saved_startup(lab, row).reached == Milestone.RUNNER_ACCEPTED
    _trial_receipt(lab, row, "checkout")
    lab.tick()
    lab.worker.stream_activity()
    assert _saved_startup(lab, row).reached == Milestone.CHECKOUT_DONE
    _trial_checkpoint(lab, row)
    lab.tick()
    lab.worker.stream_activity()
    assert _saved_startup(lab, row).reached == Milestone.CHECKPOINT
    lab.silent.clear()
    lab.tick(3)

    assert lab.lanes() == [(0, "head", 1, "reported", None, GEMINI_TRIAL)]
    assert len(transport.starts) == 1
    assert [record["state"] for record in _attempt_records(tmp_path)] == ["torn-down"]
    assert not trial_env["ws"].worker_root.exists()
    body = lab.only_comment()
    assert "## QA result: PASS" in body
    assert f"Runner: assigned {GEMINI_TRIAL}, accepted {GEMINI_TRIAL}" in body
    assert "| qa-1 | ac-1 | Verified |\n| qa-2 | ac-1 | Verified |" in body
    assert "- qa-1 (ac-1): verified (receipts: after-screenshot.png, pass-test-output.txt)" in body
    assert f"agent {NEON_LOW})" in body
    assert parse_comment(body).as_dict()["runner"] == GEMINI_TRIAL
    with lab.run.queue.connect() as connection:
        connection.execute("UPDATE qa_runs SET runner = ?", (GEMINI_TRIAL,))
    lab.run.post("q1", body)
    lab.run.poll(3)
    assert lab.run.rows("SELECT outcome FROM handled_comments WHERE comment_id = 'q1'") == [("qa-unmatched",)]
    assert lab.run.rows("SELECT state, result FROM qa_runs") == [("queued", None)]
    _set_assignment(lab, job_id, _mixed_record(tmp_path, GEMINI_TRIAL))
    lab.run.post("q2", body)
    lab.run.poll(3)
    assert lab.run.rows("SELECT outcome FROM handled_comments WHERE comment_id = 'q2'") == [("qa-reported",)]
    assert lab.run.rows("SELECT state, result FROM qa_runs") == [("reported", "PASS")]
    surfaces = "\n".join([body, *lab.logs, *(str(d) for (d,) in lab.run.rows("SELECT detail FROM job_events"))])
    for private in (*transport.starts, str(trial_env["ws"].worker_root), str(tmp_path / "attempts")):
        assert private not in surfaces


@pytest.mark.parametrize("_qa_runner_backend", ["fake"], indirect=True)
@pytest.mark.parametrize("case", ["transport-kept", "lost-unconfirmed", "lost-confirmed", "checkpoint-then-restart"])
def test_gemini_trial_worker_reconstructs_mid_attempt(
    tmp_path: Path, trial_env: dict[str, object], replay_root: Path, case: str,
) -> None:
    lab, transport = _gemini_lab(tmp_path, trial_env)
    transport.model = NEON_LOW
    lab.worker.environ = {telemetry.REPLAY_ROOT_ENV: str(replay_root)}
    job_id = _enqueue_assigned(lab, "6771", GEMINI_TRIAL, model=NEON_LOW)
    lab.tick()
    row = _trial_row(lab)
    deadline = row.started_at + 5 * 60
    if case == "checkpoint-then-restart":
        _trial_checkpoint(lab, row)
        lab.tick()
        lab.worker.stream_activity()
    if case == "transport-kept":
        after = transport
    else:
        after = _StartRecorder()
        after.gone = None if case == "lost-unconfirmed" else True
    _restart_trial(lab, trial_env, after, tmp_path / "attempts")

    def events(name: str) -> int:
        return len(lab.run.rows("SELECT 1 FROM job_events WHERE job_id = ? AND event = ?", job_id, name))

    if case == "transport-kept":
        lab.silent.clear()
        lab.tick(3)
        assert lab.lanes() == [(0, "head", 1, "reported", None, GEMINI_TRIAL)]
        assert _trial_row(lab).started_at == row.started_at
        assert "result=PASS" in lab.only_comment()
        assert len(transport.starts) == 1
        assert [record["state"] for record in _attempt_records(tmp_path)] == ["torn-down"]
        return

    lab.tick()
    assert any("status-unknown" in line for line in lab.logs)
    _poll_at(lab, deadline - 1)
    assert lab.run.rows("SELECT state FROM qa_lanes") == [("running",)]
    _poll_at(lab, deadline + 1)
    lab.tick(2)
    assert (len(transport.starts), after.starts) == (1, [])
    if case == "lost-unconfirmed":
        [(state, reason)] = lab.run.rows("SELECT state, reason FROM qa_lanes")
        assert (state, reason.startswith("timeout-stop-unconfirmed:")) == ("running", True)
        assert events("qa-stop-unconfirmed") >= 1 and events("qa-stop-confirmed") == 0
        assert [record["state"] for record in _attempt_records(tmp_path)] == ["shutdown-unknown"]
        assert lab.posted == {}
        other, other_transport = _gemini_lab(tmp_path / "other", trial_env, attempts=tmp_path / "attempts")
        other_job = _enqueue_assigned(other, "6772", GEMINI_TRIAL, model=NEON_LOW)
        other.tick(2)
        assert other_transport.starts == []
        assert _assignment_events(other, other_job, "qa-unserved")[0]["reasons"] == {GEMINI_TRIAL: "launch-outage"}
        after.gone = True
        lab.tick(2)
        assert events("qa-stop-confirmed") == 1
    assert lab.run.rows("SELECT state, reason FROM qa_lanes") == [("timed-out", "no-result-in-time")]
    assert [record["state"] for record in _attempt_records(tmp_path)] == ["torn-down"]
    assert not trial_env["ws"].worker_root.exists()
    assert "result=BLOCKED" in lab.only_comment()
    stage = "checkpoint-without-bundle" if case == "checkpoint-then-restart" else "accepted-without-checkpoint"
    assert diagnose(_saved_startup(lab, row)).stage == stage


_MIXED_TICKETS = {"cursor-cloud": "1", GEMINI_TRIAL: "2", "claude-cloud": "3"}


def _mixed_record(tmp_path: Path, runner: str, **selected: object) -> dict:
    record = resolve_activation(
        repo="Org/Repo", ticket=_MIXED_TICKETS[runner], qa=MIXED_QA,
        saved_mix=save_mix(tmp_path / f"mix-{len(list(tmp_path.glob('mix-*')))}.db"), opt_in=MIXED_OPT_IN,
        readiness=QUALIFIED, readers=READERS, workers=WORKERS, now=MIXED_NOW,
    ).assignment_record
    assert record is not None and record["selected"]["runner"] == runner
    record["selected"].update(selected)
    return record


def _set_assignment(lab: Lab, job_id: str, record: dict) -> None:
    with lab.run.queue.connect() as connection:
        [(raw,)] = connection.execute("SELECT detail FROM jobs WHERE id = ?", (job_id,)).fetchall()
        detail = {**json.loads(raw), "runner": record["selected"]["runner"], "assignment": record}
        connection.execute("UPDATE jobs SET detail = ? WHERE id = ?", (json.dumps(detail), job_id))
        connection.execute("UPDATE qa_runs SET runner = ? WHERE job_id = ?", (record["selected"]["runner"], job_id))


def _mixed_thread(lab: Lab, record: dict) -> str:
    job_id = _qa_job_id(lab, _ready_thread(lab))
    _set_assignment(lab, job_id, record)
    return job_id


def _assigned_job(lab: Lab, job_id: str) -> dict:
    [(raw,)] = lab.run.rows("SELECT detail FROM jobs WHERE id = ?", job_id)
    return json.loads(raw)["assignment"]


@pytest.mark.parametrize(
    ("_qa_runner_backend", "runner", "selected", "expected"),
    [
        ("cursor-cloud", "cursor-cloud", {}, ("web", "grok-4.7-xhigh", (("effort", "high"),))),
        ("claude-cloud", "claude-cloud", {"environment": "full-stack"}, ("full-stack", "claude-opus-5-5", ())),
        ("fake", GEMINI_TRIAL, {}, ("ci", NEON_LOW, ())),
    ],
    indirect=["_qa_runner_backend"],
    ids=["cursor-sent", "claude-omitted", "gemini-pinned"],
)
def test_activate_1_mixed_lane_launches_exact_profile(
    tmp_path: Path, trial_env: dict[str, object], runner: str, selected: dict, expected: tuple,
) -> None:
    if runner == GEMINI_TRIAL:
        lab, transport = _gemini_lab(tmp_path, trial_env)
        transport.model = NEON_LOW
    else:
        lab = Lab(tmp_path, gate="block", lanes=1, runners=(runner,))
        lab.silent.add((0, 1))
    record = _mixed_record(tmp_path, runner, **selected)
    job_id = _mixed_thread(lab, record)
    lab.tick()

    if runner == GEMINI_TRIAL:
        [invocation] = transport.invocations
        assert invocation.argv[invocation.argv.index("--model") + 1] == NEON_LOW
    else:
        [lane] = lab.launched()
        assert (lane.environment_name, lane.model, lane.model_params) == expected
        assert lane.model != next(item.model for item in lab.run.thread.base.factory.qa.runners if item.name == runner)
    if runner == "cursor-cloud":
        [create] = [r for r in lab.fakes[runner]._api.requests if (r.method, r.path) == ("POST", "/v1/agents")]
        assert create.json_body["model"] == {"id": "grok-4.7-xhigh", "params": [{"id": "effort", "value": "high"}]}
    assert lab.run.rows("SELECT runner, agent_id IS NOT NULL FROM qa_lanes WHERE job_id = ?", job_id) == [(runner, 1)]
    lab.silent.clear()
    lab.tick(3)

    assert lab.run.rows("SELECT state FROM jobs WHERE id = ?", job_id) == [("done",)]
    assert lab.run.rows("SELECT runner FROM qa_runs WHERE job_id = ?", job_id) == [(runner,)]
    assert _assignment_events(lab, job_id, "qa-runner-moved") == []
    assert _assigned_job(lab, job_id) == record
    assert f"Runner: assigned {runner}, accepted {runner}\n" in lab.only_comment()


@pytest.mark.parametrize("_qa_runner_backend", ["fake"], indirect=True)
def test_activate_1_malformed_mixed_record_fails_unplanned_and_spares_other_jobs(tmp_path: Path) -> None:
    lab = Lab(tmp_path, gate="block", lanes=1, runners=("claude-cloud", "cursor-cloud"))
    malformed = _mixed_record(tmp_path, "claude-cloud", environment="full-stack")
    malformed["draw"] = "not-hex"
    refused = _enqueue_assigned(lab, "6891", "cursor-cloud")
    _set_assignment(lab, refused, malformed)
    legacy = _enqueue_assigned(lab, "6893", "claude-cloud")
    lab.tick()

    assert lab.run.rows("SELECT job_id, runner FROM qa_lanes") == [(legacy, "claude-cloud")]
    assert [lane.model_params for lane in lab.launched()] == [()]
    assert lab.run.rows(
        "SELECT j.state, e.detail FROM jobs j JOIN job_events e ON e.job_id = j.id "
        "WHERE j.id = ? AND e.event = 'qa-no-plan'", refused,
    ) == [("failed", f"no plan for {REPO}: ValueError: mixed assignment record is invalid: "
                     "draw must be 16 hex digits")]


@pytest.mark.parametrize("_qa_runner_backend", ["fake"], indirect=True)
@pytest.mark.parametrize("fallback", [True, False], ids=["moves", "unserved"])
def test_activate_2_unexpressible_mixed_profile_moves_or_is_unserved(tmp_path: Path, fallback: bool) -> None:
    lab = Lab(tmp_path, gate="block", lanes=1, runners=("claude-cloud", "cursor-cloud"))
    record = _mixed_record(tmp_path, "claude-cloud", environment="full-stack", effort="high", effort_kind="sent")
    assert [entry["runner"] for entry in record["fallbacks"]][:1] == ["cursor-cloud"]
    if not fallback:
        record["fallbacks"] = []
    job_id = _mixed_thread(lab, record)
    lab.tick(3)

    assert lab.run.rows("SELECT 1 FROM job_events WHERE job_id = ? AND event = 'qa-no-plan'", job_id) == []
    assert lab.fakes["claude-cloud"].launched == []
    assert _assigned_job(lab, job_id) == record
    if fallback:
        assert _assignment_events(lab, job_id, "qa-runner-moved") == [{
            "assigned": "claude-cloud", "from": "claude-cloud", "reason": "unconfigured", "stage": "claim",
            "to": "cursor-cloud",
        }]
        assert len(lab.fakes["cursor-cloud"].launched) == 1
        return
    assert lab.launched() == []
    assert _assignment_events(lab, job_id, "qa-unserved")[-1] == {
        "assigned": "claude-cloud", "stage": "claim", "reasons": {"claude-cloud": "unconfigured"},
    }


def test_activate_1_moved_mixed_lane_persists_assigned_and_actual(tmp_path: Path) -> None:
    lab = Lab(tmp_path, gate="block", lanes=1, runners=("cursor-cloud", "claude-cloud"))
    record = _mixed_record(tmp_path, "cursor-cloud")
    job_id = _mixed_thread(lab, record)
    lab.fakes["cursor-cloud"].launch_errors.append(UsageLimit("rate limited"))
    lab.tick(3)

    assert lab.run.rows("SELECT state FROM jobs WHERE id = ?", job_id) == [("done",)]
    assert lab.run.rows("SELECT runner FROM qa_runs WHERE job_id = ?", job_id) == [("claude-cloud",)]
    assert _assignment_events(lab, job_id, "qa-runner-moved") == [{
        "assigned": "cursor-cloud", "from": "cursor-cloud", "reason": "launch-usage-limit", "stage": "launch",
        "to": "claude-cloud",
    }]
    assert _assigned_job(lab, job_id) == record
    assert lab.fakes["cursor-cloud"].launched == []
    [lane] = lab.fakes["claude-cloud"].launched
    assert (lane.environment_name, lane.model, lane.model_params) == ("full-stack", None, ())
    assert "Runner: assigned cursor-cloud, accepted claude-cloud (moved: launch-usage-limit)" in lab.only_comment()


@pytest.mark.parametrize("case", ["crash-before-launch", "mid-run"])
def test_activate_1_rebuilt_worker_keeps_mixed_assignment(tmp_path: Path, case: str) -> None:
    lab = Lab(tmp_path, gate="block", lanes=1, runners=("cursor-cloud", "claude-cloud"))
    record = _mixed_record(tmp_path, "cursor-cloud")
    job_id = _mixed_thread(lab, record)
    if case == "crash-before-launch":
        lab.fakes["cursor-cloud"].launch_errors.append(_Crash("worker died mid-launch"))
        with pytest.raises(_Crash):
            lab.tick()
        assert lab.run.rows("SELECT runner, state, agent_id FROM qa_lanes WHERE job_id = ?", job_id) == [
            ("cursor-cloud", "launching", None)
        ]
        assert lab.launched() == []
    else:
        lab.silent.add((0, 1))
        lab.tick()
        assert len(lab.launched()) == 1
    lab.worker = lab.new_worker()
    lab.silent.clear()
    lab.tick(3)

    [lane] = lab.launched()
    assert (lane.environment_name, lane.model, lane.model_params) == ("web", "grok-4.7-xhigh", (("effort", "high"),))
    assert lab.run.rows("SELECT state FROM jobs WHERE id = ?", job_id) == [("done",)]
    assert lab.run.rows("SELECT runner FROM qa_runs WHERE job_id = ?", job_id) == [("cursor-cloud",)]
    assert _assignment_events(lab, job_id, "qa-runner-moved") == []
    assert _assigned_job(lab, job_id) == record
    assert "Runner: assigned cursor-cloud, accepted cursor-cloud\n" in lab.only_comment()


@pytest.mark.parametrize("_qa_runner_backend", ["fake"], indirect=True)
@pytest.mark.parametrize(
    ("configured", "ticket", "runner", "expected"),
    [
        ("claude-cloud", "1", "cursor-cloud", ("web", "grok-4.7-xhigh", (("effort", "high"),))),
        ("cursor-cloud", "6", "claude-cloud", ("ci", "claude-opus-5-5", ())),
    ],
    ids=["cursor-on-claude-project", "claude-on-cursor-project"],
)
def test_activate_1_mixed_lane_launches_runner_absent_from_legacy_list(
    tmp_path: Path, configured: str, ticket: str, runner: str, expected: tuple,
) -> None:
    lab = Lab(tmp_path, gate="block", lanes=1, runners=(configured,))
    qa = replace(
        MIXED_QA, runners=tuple(item for item in MIXED_QA.runners if item.name == configured),
        mix=QaMix(7, (("claude-cloud", "ci"), ("cursor-cloud", "web"), ("gemini-cloud", "ci"))),
    )
    record = resolve_activation(
        repo=REPO, ticket=ticket, qa=qa, saved_mix=save_mix(tmp_path / "mix.db"), opt_in=MIXED_OPT_IN,
        readiness=QUALIFIED, readers=READERS, workers=WORKERS, now=MIXED_NOW,
    ).assignment_record
    assert record is not None and record["selected"]["runner"] == runner
    job_id = _enqueue_assigned(lab, ticket, runner, configured)
    _set_assignment(lab, job_id, record)
    lab.tick(3)

    [lane] = lab.fakes[runner].launched
    assert (lane.environment_name, lane.model, lane.model_params) == expected
    assert lab.fakes[configured].launched == []
    assert lab.run.rows("SELECT state FROM jobs WHERE id = ?", job_id) == [("done",)]
    assert lab.run.rows("SELECT runner FROM qa_lanes WHERE job_id = ?", job_id) == [(runner,)]
    assert _assignment_events(lab, job_id, "qa-runner-moved") == []
    assert _assignment_events(lab, job_id, "qa-unserved") == []
    assert f"Runner: assigned {runner}, accepted {runner}\n" in lab.only_comment()


@pytest.mark.parametrize("_qa_runner_backend", ["fake"], indirect=True)
def test_activate_1_unlisted_mixed_lane_still_moves_to_configured_fallback(tmp_path: Path) -> None:
    lab = Lab(tmp_path, gate="block", lanes=1, runners=("claude-cloud",))
    qa = replace(
        MIXED_QA, runners=MIXED_QA.runners[1:],
        mix=QaMix(7, (("claude-cloud", "ci"), ("cursor-cloud", "web"), ("gemini-cloud", "ci"))),
    )
    record = resolve_activation(
        repo=REPO, ticket="1", qa=qa, saved_mix=save_mix(tmp_path / "mix.db"), opt_in=MIXED_OPT_IN,
        readiness=QUALIFIED, readers=READERS, workers=WORKERS, now=MIXED_NOW,
    ).assignment_record
    assert record is not None and record["selected"]["runner"] == "cursor-cloud"
    job_id = _enqueue_assigned(lab, "1", "cursor-cloud", "claude-cloud")
    _set_assignment(lab, job_id, record)
    lab.fakes["cursor-cloud"].launch_errors.append(UsageLimit("rate limited"))
    lab.tick(3)

    assert lab.fakes["cursor-cloud"].launched == []
    [lane] = lab.fakes["claude-cloud"].launched
    assert lane.model_params == ()
    assert lab.run.rows("SELECT state FROM jobs WHERE id = ?", job_id) == [("done",)]
    assert _assignment_events(lab, job_id, "qa-runner-moved") == [{
        "assigned": "cursor-cloud", "from": "cursor-cloud", "reason": "launch-usage-limit", "stage": "launch",
        "to": "claude-cloud",
    }]


@pytest.mark.parametrize("_qa_runner_backend", ["fake"], indirect=True)
@pytest.mark.parametrize("approved", [False, True], ids=["unapproved-moves", "approved-launches"])
def test_activate_1_mixed_record_keeps_trial_behind_approval(
    tmp_path: Path, trial_env: dict[str, object], approved: bool,
) -> None:
    lab, transport = _gemini_lab(tmp_path, trial_env, approve=approved)
    lab.silent.clear()
    qa = replace(
        MIXED_QA, runners=MIXED_QA.runners[1:],
        mix=QaMix(7, (("claude-cloud", "ci"), ("cursor-cloud", "web"), ("gemini-cloud", "ci"))),
    )
    record = resolve_activation(
        repo=REPO, ticket="3", qa=qa, saved_mix=save_mix(tmp_path / "mix.db"), opt_in=MIXED_OPT_IN,
        readiness=QUALIFIED, readers=READERS, workers=WORKERS, now=MIXED_NOW,
    ).assignment_record
    assert record is not None and record["selected"]["runner"] == GEMINI_TRIAL
    job_id = _enqueue_assigned(lab, "3", GEMINI_TRIAL, "claude-cloud", model=NEON_LOW)
    _set_assignment(lab, job_id, record)
    lab.tick(3)

    if approved:
        assert len(transport.starts) == 1
        assert lab.fakes["claude-cloud"].launched == []
        assert _assignment_events(lab, job_id, "qa-runner-moved") == []
        return
    assert transport.starts == []
    assert len(lab.fakes["claude-cloud"].launched) == 1
    assert lab.run.rows("SELECT state FROM jobs WHERE id = ?", job_id) == [("done",)]
    assert _assignment_events(lab, job_id, "qa-runner-moved") == [{
        "assigned": GEMINI_TRIAL, "from": GEMINI_TRIAL, "reason": "unconfigured", "stage": "claim",
        "to": "claude-cloud",
    }]
    assert "Runner: assigned gemini-trial, accepted claude-cloud (moved: unconfigured)" in lab.only_comment()



def _capability_loss_lab(tmp_path: Path, trial_env: dict[str, object], case: str) -> tuple[Lab, _StartRecorder | None]:
    if case.startswith("gemini-"):
        lab, transport = _gemini_lab(
            tmp_path, trial_env, approve=case != "gemini-unapproved",
            proof=_other_profile if case == "gemini-trial-refused" else _stop_proof,
        )
        lab.silent.clear()
        return lab, transport
    return Lab(tmp_path, gate="block", lanes=1, runners=("cursor-cloud", "claude-cloud")), None


@pytest.mark.parametrize("_qa_runner_backend", ["fake"], indirect=True)
@pytest.mark.parametrize(
    ("case", "assigned", "deviation"),
    [
        ("gemini-unapproved", GEMINI_TRIAL, ("claim", "unconfigured")),
        ("gemini-trial-refused", GEMINI_TRIAL, ("launch", "trial-refused")),
        ("gemini-circuit-after-claim", GEMINI_TRIAL, ("launch", "circuit-open")),
        ("gemini-circuit-after-launch-mark", GEMINI_TRIAL, ("launch", "circuit-open")),
        ("gemini-circuit-attempt-lookup-busy", GEMINI_TRIAL, ("launch", "circuit-open")),
        ("cursor-circuit-open", "cursor-cloud", ("claim", "circuit-open")),
        ("cursor-unregistered", "cursor-cloud", ("claim", "unregistered")),
        ("no-runner-left", "cursor-cloud", None),
    ],
)
def test_activate_2_capability_loss_records_deviation_never_assigned_pass(
    tmp_path: Path, trial_env: dict[str, object], case: str, assigned: str, deviation: tuple[str, str] | None,
) -> None:
    lab, transport = _capability_loss_lab(tmp_path, trial_env, case)
    record = _mixed_record(tmp_path, assigned)
    job_id = _mixed_thread(lab, record)
    if case == "gemini-circuit-after-claim":
        transport.model = NEON_LOW
        lab.worker._claim()
        assert lab.run.rows("SELECT runner, state, launch_called_at, agent_id FROM qa_lanes") == [
            (GEMINI_TRIAL, "launching", None, None)
        ]
        _open_circuit(lab, GEMINI_TRIAL)
        _restart_trial(lab, trial_env, transport, tmp_path / "attempts")
    elif case == "gemini-circuit-after-launch-mark":
        transport.model = NEON_LOW
        lab.worker._claim()
        _open_circuit(lab, GEMINI_TRIAL)

        def crash(*_args: object, **_kwargs: object) -> NoReturn:
            raise SystemExit("worker killed between the launch mark and the move")

        lab.worker._move_to_next = crash  # type: ignore[method-assign]
        with pytest.raises(SystemExit):
            lab.tick()
        [(marked,)] = lab.run.rows("SELECT launch_called_at FROM qa_lanes")
        assert marked is not None and transport.starts == []
        _restart_trial(lab, trial_env, transport, tmp_path / "attempts")
        assert lab.worker.runners[GEMINI_TRIAL].attempt_id_for_lane(_trial_row(lab).lane_id) is None
    elif case == "gemini-circuit-attempt-lookup-busy":
        transport.model = NEON_LOW
        lab.worker._claim()
        _crash_before_trial_launch(lab)
        assert transport.starts == [] and list((tmp_path / "attempts").iterdir()) == []
        _open_circuit(lab, GEMINI_TRIAL)
        lock = os.open(tmp_path / "attempts", os.O_RDONLY | os.O_DIRECTORY)
        try:
            fcntl.flock(lock, fcntl.LOCK_EX)
            _restart_trial(lab, trial_env, transport, tmp_path / "attempts")
            build = lab.worker._lane

            def release_then_build(*args: object) -> object:
                fcntl.flock(lock, fcntl.LOCK_UN)
                return build(*args)

            lab.worker._lane = release_then_build  # type: ignore[method-assign]
            lab.tick()
            assert transport.starts == []
            assert lab.run.rows("SELECT runner, state FROM qa_lanes") == [(GEMINI_TRIAL, "launching")]
        finally:
            os.close(lock)
        del lab.worker._lane
    elif case == "cursor-circuit-open":
        _open_circuit(lab, "cursor-cloud")
    elif case == "cursor-unregistered":
        lab.worker = lab.new_worker()
        lab.worker.runners = {"claude-cloud": lab.fakes["claude-cloud"]}
    elif case == "no-runner-left":
        _open_circuit(lab, "cursor-cloud")
        _open_circuit(lab, "claude-cloud")
    lab.tick(3)

    if transport is not None:
        assert transport.starts == []
    assert _assigned_job(lab, job_id) == record
    headers = [parse_comment(body).as_dict() for _, body in lab.posted.values()]
    assert [h for h in headers if (h["runner"], h["result"]) == (assigned, "PASS")] == []
    if deviation is None:
        assert _assignment_events(lab, job_id, "qa-unserved") == [{
            "assigned": "cursor-cloud", "stage": "claim",
            "reasons": {"claude-cloud": "circuit-open", "cursor-cloud": "circuit-open"},
        }]
        assert _assignment_events(lab, job_id, "qa-runner-moved") == []
        assert lab.launched() == []
        assert lab.posted == {}
        assert lab.run.rows("SELECT runner, state FROM qa_runs WHERE job_id = ?", job_id) == [(assigned, "queued")]
        return
    stage, reason = deviation
    assert _assignment_events(lab, job_id, "qa-runner-moved") == [
        {"assigned": assigned, "from": assigned, "reason": reason, "stage": stage, "to": "claude-cloud"}
    ]
    assert [name for name, fake in lab.fakes.items() for _ in fake.launched] == ["claude-cloud"]
    assert lab.run.rows("SELECT runner, state FROM qa_runs WHERE job_id = ?", job_id) == [("claude-cloud", "queued")]
    assert [h["runner"] for h in headers] == ["claude-cloud"]
    assert f"Runner: assigned {assigned}, accepted claude-cloud (moved: {reason})" in lab.only_comment()


@pytest.mark.parametrize("_qa_runner_backend", ["fake"], indirect=True)
def test_activate_2_replayed_started_trial_adopts_through_open_circuit(
    tmp_path: Path, trial_env: dict[str, object],
) -> None:
    lab, transport = _capability_loss_lab(tmp_path, trial_env, "gemini-circuit-after-launch-mark")
    job_id = _mixed_thread(lab, _mixed_record(tmp_path, GEMINI_TRIAL))
    transport.model = NEON_LOW
    trial = lab.worker.runners[GEMINI_TRIAL]
    start = trial.launch

    def started_then_killed(lane: Lane) -> NoReturn:
        start(lane)
        raise SystemExit("worker killed after the trial started")

    trial.launch = started_then_killed  # type: ignore[method-assign]
    with pytest.raises(SystemExit):
        lab.tick()
    assert len(transport.starts) == 1
    assert lab.run.rows("SELECT agent_id FROM qa_lanes") == [(None,)]
    _open_circuit(lab, GEMINI_TRIAL)
    _restart_trial(lab, trial_env, transport, tmp_path / "attempts")
    lab.tick(3)

    assert len(transport.starts) == 1
    assert _assignment_events(lab, job_id, "qa-runner-moved") == []
    assert lab.launched() == []
    [row] = lab.run.rows("SELECT runner, agent_id FROM qa_lanes")
    assert row[0] == GEMINI_TRIAL and row[1] is not None


def _stopped_state(lab: Lab) -> tuple[object, ...]:
    return (
        lab.run.rows("SELECT * FROM qa_lanes ORDER BY rowid"),
        lab.run.rows("SELECT * FROM qa_runs ORDER BY rowid"),
        lab.run.rows("SELECT id, state FROM jobs ORDER BY rowid"),
        lab.run.rows("SELECT job_id, event, detail FROM job_events ORDER BY id"),
        dict(lab.posted),
    )


@pytest.mark.parametrize("_qa_runner_backend", ["fake"], indirect=True)
@pytest.mark.parametrize("stop", ["blocked", "cancelled"])
@pytest.mark.parametrize("runner", ["cursor-cloud", GEMINI_TRIAL])
def test_activate_2_blocked_or_stopped_mixed_run_stays_stopped(
    tmp_path: Path, trial_env: dict[str, object], runner: str, stop: str,
) -> None:
    if runner == GEMINI_TRIAL:
        lab, transport = _gemini_lab(tmp_path, trial_env)
        transport.model = NEON_LOW
    else:
        lab, transport = Lab(tmp_path, gate="block", lanes=1, runners=("cursor-cloud", "claude-cloud")), None
        lab.silent.add((0, 1))
    job_id = _mixed_thread(lab, _mixed_record(tmp_path, runner))
    lab.tick()
    starts = len(transport.starts) if transport else len(lab.launched())
    assert starts == 1
    if stop == "blocked":
        _poll_at(lab, _trial_row(lab).started_at + 5 * 60 + 1)
        lab.tick(2)
        assert lab.header()["result"] == "BLOCKED"
        assert lab.header()["runner"] == runner
    else:
        _cancel_by_new_head(lab)
        lab.tick()
        assert [row[3] for row in lab.lanes()] == ["cancelled"]
        assert lab.posted == {}
    assert lab.run.rows("SELECT state FROM jobs WHERE id = ?", job_id) == [("done" if stop == "blocked" else "failed",)]
    before = _stopped_state(lab)

    _open_circuit(lab, runner)
    lab.worker = lab.new_worker()
    lab.worker.runners = {name: fake for name, fake in lab.fakes.items() if name != runner}
    lab.worker.trial = None
    lab.tick(3)

    assert _stopped_state(lab) == before
    assert (len(transport.starts) if transport else len(lab.launched())) == starts
    assert _assignment_events(lab, job_id, "qa-runner-moved") == []
    assert _assignment_events(lab, job_id, "qa-unserved") == []


def _trial_outcome(
    tmp_path: Path, trial_env: dict[str, object], replay_root: Path, case: str,
) -> tuple[object, ...]:
    lab, transport = _gemini_lab(tmp_path, trial_env)
    transport.model = NEON_LOW
    lab.worker.environ = {telemetry.REPLAY_ROOT_ENV: str(replay_root)}
    if case == "observer-unavailable":
        lab.worker.environ["ORCH_QA_PROGRESS_ROOT"] = str(replay_root)
    if case == "start-raises":
        transport.start_error = OSError("lost launch response")
    if case == "invalid-evidence":
        lab.silent.clear()
        lab.malformed_bundle.add((0, 1))
    job_id = _trial_thread(lab, "gemini-4-neon-high" if case == "mismatched-model" else NEON_LOW)
    lab.tick()
    if case == "checkpoint-timeout":
        _trial_checkpoint(lab, _trial_row(lab))
        lab.tick()
    lab.worker.stream_activity()
    if case.endswith("-timeout") or case == "observer-unavailable":
        _poll_at(lab, _trial_row(lab).started_at + 5 * 60 + 1)
    lab.tick(3)
    lab.worker.stream_activity()

    db = lab.run.queue.path
    until = datetime.fromtimestamp(lab.run.now[0] + 1, timezone.utc)
    progress = load_progress(db.parent / "qa-progress")
    report = build_diagnosis(
        load_observations_from_db(db, repo=REPO, until=until), progress,
        repo=REPO, since=datetime.fromtimestamp(0, timezone.utc), until=until,
    )
    summary = report.runners.get(GEMINI_TRIAL)
    unserved = _assignment_events(lab, job_id, "qa-unserved")
    assert [body for _, body in lab.posted.values() if "result=PASS" in body] == []
    return (
        tuple(row[3:5] for row in lab.lanes()),
        tuple(record["reached"] for record in progress),
        summary and (summary.stage_counts, summary.attempt_outcomes),
        unserved[0]["reasons"] if unserved else None,
        tuple(record["state"] for record in _attempt_records(tmp_path)),
        len(transport.starts),
    )


_TIMED_OUT = (("timed-out", "no-result-in-time"),)
_TRIAL_OUTCOMES: dict[str, tuple[object, ...]] = {
    "accepted-timeout": (
        _TIMED_OUT, ("RUNNER_ACCEPTED",), ({"accepted-without-checkpoint": 1}, {"no-result": 1}), None,
        ("torn-down",), 1,
    ),
    "checkpoint-timeout": (
        _TIMED_OUT, ("CHECKPOINT",), ({"checkpoint-without-bundle": 1}, {"no-result": 1}), None, ("torn-down",), 1,
    ),
    "observer-unavailable": (
        _TIMED_OUT, ("RUNNER_ACCEPTED",), ({"accepted-observer-unavailable": 1}, {"no-result": 1}), None,
        ("torn-down",), 1,
    ),
    "mismatched-model": ((), (), None, {GEMINI_TRIAL: "trial-refused"}, (), 0),
    "start-raises": ((), (), None, {GEMINI_TRIAL: "launch-outage"}, ("torn-down",), 1),
    "invalid-evidence": (
        (("dropped", "evidence-refused"), ("gap", "trial-refused:lane-shape")), ("CHECKPOINT",),
        ({"checkpoint-without-bundle": 1, "unobserved": 1}, {"failed": 2}), None, ("torn-down",), 1,
    ),
}


@pytest.mark.parametrize("_qa_runner_backend", ["fake"], indirect=True)
def test_gemini_trial_lane_outcomes_stay_distinct(
    tmp_path: Path, trial_env: dict[str, object], replay_root: Path,
) -> None:
    seen = {}
    for case in _TRIAL_OUTCOMES:
        if case == "observer-unavailable":
            replay_root.chmod(0o770)
        try:
            seen[case] = _trial_outcome(tmp_path / case, trial_env, replay_root, case)
        finally:
            replay_root.chmod(0o755)
    assert seen == _TRIAL_OUTCOMES
    assert len({repr(outcome) for outcome in seen.values()}) == len(seen)


@pytest.mark.parametrize("_qa_runner_backend", ["fake"], indirect=True)
def test_worker_and_read_only_audit_reconcile_every_assigned_job(tmp_path: Path) -> None:
    lab = Lab(tmp_path, gate="block", lanes=1, runners=("claude-cloud", "cursor-cloud"))
    run = lab.run
    timed_out = _enqueue_assigned(lab, "4", "gemini-cloud")

    served = _enqueue_assigned(lab, "1", "claude-cloud", "cursor-cloud", ids=2)
    lab.broken[(0, 1)] = lambda result: result.pop("commit")
    lab.head_outcome["qa-2"] = "failed"
    lab.tick(10)
    lab.broken.clear()
    lab.head_outcome.clear()
    run.dispatcher.reconcile_jobs()

    moved = _enqueue_assigned(lab, "2", "claude-cloud", "cursor-cloud")
    lab.fakes["claude-cloud"].launch_errors.append(UsageLimit("at limit"))
    lab.tick(4)

    zero_slice = _enqueue_assigned(lab, "3", "cursor-cloud", ids=0)
    lab.tick(3)

    env_retry = _enqueue_assigned(lab, "1", "claude-cloud", attempt=2)
    resumed = _enqueue_assigned(lab, "1", "claude-cloud")
    new_head = _enqueue_assigned(lab, "1", "claude-cloud", head=HEAD_B)
    _set_backoff(lab, "claude-cloud")
    active = _enqueue_assigned(lab, "5", "cursor-cloud")
    lab.silent.add((0, 1))
    lab.tick(2)
    with run.queue.connect() as connection:
        connection.execute(
            """
            INSERT INTO qa_runs (
                run_id, repo, ticket_id, head, patch_id, round, scope, runner, arm,
                state, result, reason, started_at, finished_at
            ) VALUES ('no-run', ?, '6', ?, NULL, 1, 'none', 'claude-cloud', 'primary', 'reported', 'PASS', 'docs', ?, ?)
            """,
            (REPO.lower(), HEAD_A, run.now[0], run.now[0]),
        )
    db = run.queue.path
    before = db.read_bytes()

    report = _audit(lab)

    assert db.read_bytes() == before
    assert run.rows("SELECT state FROM jobs WHERE id = ?", timed_out) == [("failed",)]
    assert run.rows("SELECT state FROM jobs WHERE id = ?", zero_slice) == [("done",)]
    by_id = {job.job_id: job for job in report.jobs}
    assert {job_id: (job.state, job.kind, job.lane_count) for job_id, job in by_id.items()} == {
        timed_out: ("terminal", "new", 0),
        served: ("terminal", "new", 3),
        moved: ("terminal", "new", 1),
        zero_slice: ("terminal", "new", 0),
        env_retry: ("unserved", "retry", 0),
        resumed: ("unserved", "retry", 0),
        new_head: ("unserved", "new", 0),
        active: ("active", "new", 1),
    }
    assert (by_id[served].actual, by_id[served].move_reason) == ("claude-cloud", None)
    assert (by_id[moved].assigned, by_id[moved].actual, by_id[moved].move_reason) == (
        "claude-cloud", "cursor-cloud", "launch-usage-limit"
    )
    assert by_id[new_head].unserved_reasons == {"claude-cloud": "backoff"}
    assert (report.total, report.terminal, report.active, report.unserved, report.unreconciled) == (8, 4, 1, 3, 0)
    assert (report.new_assignments, report.retries, report.no_lane_jobs) == (6, 2, 5)
    assert (report.head_lanes, report.regression_lanes, report.base_check_lanes, report.lane_retries) == (4, 0, 1, 1)
    assert report.reconciled is True

    export = qa_provider_eval.export(db=db, until=datetime.fromtimestamp(run.now[0], timezone.utc), limit=50)
    assert export.reconciled is True
    assert (len(export.jobs), export.zero_lane_jobs) == (report.total, report.no_lane_jobs)
    assert export.attempts == {
        "head": report.head_lanes, "base": report.regression_lanes + report.base_check_lanes
    }
    assert sum(group["attempts"] for group in export.lane_health if group["kind"] == "base-check") == (
        report.base_check_lanes
    )
    assert sum(group["retries"] for group in export.lane_health) == report.lane_retries
    assert db.read_bytes() == before


def test_reconcile_assignments_flags_unreconciled_and_plan_outage_records_unserved(tmp_path: Path) -> None:
    lab = Lab(tmp_path, gate="block", lanes=1, runners=("claude-cloud", "cursor-cloud"))
    job_id = _enqueue_assigned(lab, "1", "claude-cloud", "cursor-cloud")

    [never_claimed] = _audit(lab).jobs
    assert (never_claimed.job_id, never_claimed.state, never_claimed.kind) == (job_id, "unreconciled", "new")
    assert _audit(lab).reconciled is False

    _set_backoff(lab, "claude-cloud")

    def outage(repo: str):
        raise OSError("factory.md returned HTTP 503")

    lab.worker.factory = outage
    lab.tick()

    assert lab.run.rows("SELECT state FROM jobs WHERE id = ?", job_id) == [("queued",)]
    assert _assignment_events(lab, job_id, "qa-unserved") == [
        {"assigned": "claude-cloud", "reasons": {"claude-cloud": "backoff"}, "stage": "claim"}
    ]
    report = _audit(lab)
    [job] = report.jobs
    assert (job.state, job.unserved_reasons, job.lane_count) == ("unserved", {"claude-cloud": "backoff"}, 0)
    assert report.reconciled is True


def test_no_runner_registered_claims_nothing(tmp_path: Path) -> None:
    lab = Lab(tmp_path)
    job = lab.enqueue(ids=1)
    worker = lab.new_worker()
    worker.runners = {}
    worker.tick()

    assert lab.run.rows("SELECT state FROM jobs WHERE id = ?", job) == [("queued",)]


def test_failed_first_launch_of_a_multi_lane_run_posts_blocked(tmp_path: Path) -> None:
    lab = Lab(tmp_path, lanes=3)
    job = lab.enqueue(ids=5)
    lab.fakes["claude-cloud"].launch_errors.append(LaunchFailed("bad image"))
    lab.tick(3)

    assert lab.launched() == []
    assert lab.header()["result"] == "BLOCKED" and "lanes" not in lab.header()
    assert "lane 1 (head): gap, launch-failed:LaunchFailed" in lab.only_comment()
    assert lab.run.rows("SELECT state FROM jobs WHERE id = ?", job) == [("done",)]


def test_a_run_that_errors_every_tick_stops_its_heartbeat(tmp_path: Path) -> None:
    lab = Lab(tmp_path, lanes=1)
    job = lab.enqueue(ids=1)
    lab.tick()
    claimed_at = lab.run.rows("SELECT last_activity_at FROM jobs WHERE id = ?", job)

    lab.storage.fail.extend(RuntimeError("store down") for _ in range(3))
    lab.tick(3)

    assert lab.run.rows("SELECT last_activity_at FROM jobs WHERE id = ?", job) == claimed_at


def test_a_failed_fallback_requeues_and_restores_the_run_runner(tmp_path: Path) -> None:
    lab = Lab(tmp_path, lanes=1, runners=("claude-cloud", "cursor-cloud"), gate="block")
    _ready_thread(lab)
    lab.fakes["claude-cloud"].launch_errors.append(UsageLimit("at limit"))
    lab.fakes["cursor-cloud"].launch_errors.append(RunnerOutage("down"))
    lab.tick()

    assert lab.run.rows("SELECT state, attempt FROM jobs WHERE action = 'qa'") == [("queued", 1)]
    assert lab.run.rows("SELECT runner FROM qa_runs") == [("claude-cloud",)]
    assert lab.run.rows("SELECT detail FROM job_events WHERE event = 'qa-requeued'") == [("cursor-cloud:RunnerOutage",)]
    assert lab.lanes() == []
    assert lab.posted == {}


def test_usage_limit_requeue_outlasts_the_backoff_and_retries(tmp_path: Path) -> None:
    lab = Lab(tmp_path, lanes=1)
    job = lab.enqueue(ids=2)
    lab.fakes["claude-cloud"].launch_errors.append(UsageLimit("at limit"))
    lab.tick()
    while lab.run.now[0] < 1300:
        lab.tick()
    lab.run.dispatcher.reconcile_jobs()
    assert lab.run.rows("SELECT state, attempt FROM jobs WHERE id = ?", job) == [("queued", 1)]

    lab.tick()
    assert lab.run.rows("SELECT state, attempt FROM jobs WHERE id = ?", job) == [("done", 1)]
    assert len(lab.launched()) == 1
    assert lab.run.rows("SELECT event FROM job_events WHERE job_id = ? AND event = 'qa-no-retry'", job) == []


def test_a_restarted_worker_keeps_the_runner_backoff(tmp_path: Path) -> None:
    lab = Lab(tmp_path, lanes=1)
    job = lab.enqueue(ids=2)
    fake = lab.fakes["claude-cloud"]
    launch = fake.launch
    called_at: list[float] = []

    def timed_launch(lane):
        called_at.append(lab.run.now[0])
        return launch(lane)

    fake.launch = timed_launch
    fake.launch_errors.append(UsageLimit("at limit"))
    while lab.run.now[0] < 1300:
        lab.worker = lab.new_worker()
        lab.tick()
    assert called_at == [1000.0]

    lab.run.dispatcher.reconcile_jobs()
    lab.worker = lab.new_worker()
    lab.tick()
    assert lab.run.rows("SELECT state, attempt FROM jobs WHERE id = ?", job) == [("done", 1)]
    assert len(fake.launched) == 1


def test_a_runner_backoff_restarts_the_wait_while_the_base_fetch_fails(tmp_path: Path) -> None:
    lab = Lab(tmp_path, lanes=1)
    job = lab.enqueue(ids=2)
    lab.fakes["claude-cloud"].launch_errors.append(UsageLimit("at limit"))
    lab.tick()
    lab.worker = lab.new_worker()
    fetches: list[float] = []

    def unreachable(repo: str, branch: str, head: str) -> str:
        fetches.append(lab.run.now[0])
        raise OSError("base fetch outage")

    lab.worker.base_commit = unreachable
    while lab.run.now[0] < 1300:
        lab.tick()
    lab.run.dispatcher.reconcile_jobs()

    assert lab.run.rows("SELECT state FROM jobs WHERE id = ?", job) == [("queued",)]
    assert fetches == []


def test_a_runner_backoff_never_reads_factory_md(tmp_path: Path) -> None:
    lab = Lab(tmp_path, lanes=1)
    job = lab.enqueue(ids=2)
    lab.fakes["claude-cloud"].launch_errors.append(UsageLimit("at limit"))
    lab.tick()
    assert lab.run.rows("SELECT state FROM jobs WHERE id = ?", job) == [("queued",)]
    known = lab.worker.factory
    fetches: list[float] = []

    def outage(repo: str):
        if lab.run.now[0] < 1300:
            fetches.append(lab.run.now[0])
            raise OSError("factory.md returned HTTP 503")
        return known(repo)

    lab.worker.factory = outage
    while lab.run.now[0] < 1300:
        lab.tick()
    assert fetches == []
    lab.run.dispatcher.reconcile_jobs()
    lab.tick()

    assert lab.run.rows("SELECT state FROM jobs WHERE id = ?", job) == [("done",)]
    assert lab.run.rows("SELECT event FROM job_events WHERE job_id = ? AND event = 'qa-no-plan'", job) == []


CIRCUIT_OPEN = "qa-runner-circuit-open"


def _probe(lab: Lab, *errors: Exception) -> float:
    lab.fakes["claude-cloud"].launch_errors.extend(errors)
    until = lab.run.rows("SELECT MAX(until) FROM qa_runner_backoff")[0][0]
    lab.run.now[0] = max(lab.run.now[0], until or 0)
    at = lab.run.now[0]
    lab.tick()
    return at


def _outages(lab: Lab, count: int) -> float:
    at = lab.run.now[0]
    for _ in range(count):
        at = _probe(lab, RunnerOutage("down"))
    return at


def _circuit_flags(lab: Lab) -> list[tuple]:
    return lab.run.rows(
        "SELECT repo, ticket_id, detail, raised_at FROM needs_attention WHERE reason = ?", CIRCUIT_OPEN
    )


def _backoff_until(lab: Lab) -> float:
    return lab.run.rows("SELECT until FROM qa_runner_backoff WHERE runner = 'claude-cloud'")[0][0]


def test_five_consecutive_outages_open_the_runner_circuit(tmp_path: Path) -> None:
    lab = Lab(tmp_path, lanes=1)
    lab.enqueue(ids=2)
    at = _outages(lab, 4)
    assert _circuit_flags(lab) == []
    assert _backoff_until(lab) == at + BACKOFF_SECONDS

    at = _outages(lab, 1)
    [(repo, runner, detail, _)] = _circuit_flags(lab)
    assert (repo, runner) == (REPO, "claude-cloud")
    assert "claude-cloud failed 5 consecutive" in detail and "RunnerOutage" in detail
    assert _backoff_until(lab) == at + CIRCUIT_BACKOFF_SECONDS


def test_blocked_runs_count_toward_the_runner_circuit(tmp_path: Path) -> None:
    lab = Lab(tmp_path, lanes=1)
    for n in range(5):
        lab.enqueue(ids=2, ticket=str(900 + n))
        lab.fakes["claude-cloud"].launch_errors.append(LaunchFailed("bad image"))
        lab.tick(3)
        assert parse_comment(list(lab.posted.values())[-1][1]).as_dict()["result"] == "BLOCKED"
        if n == 3:
            assert lab.run.rows("SELECT failures, last_error FROM qa_runner_failures") == [(4, "LaunchFailed")]
            assert _circuit_flags(lab) == []

    [(_, _, detail, _)] = _circuit_flags(lab)
    assert "5 consecutive" in detail and "LaunchFailed" in detail


class _SetupLab(Lab):
    healthy = "maxharris1/healthy"

    def __init__(self, tmp_path: Path, case: str):
        super().__init__(tmp_path, lanes=1, runners=("claude-cloud", "cursor-cloud"))
        self.evidence[self.healthy] = self.evidence[REPO]
        self.case = case
        self.claude = self.fakes["claude-cloud"]
        assert isinstance(self.claude, ClaudeCloudCliAdapter)
        base = self.run.thread.base.factory
        self.projects = {self.healthy: base, REPO: base}
        if case == "environment-unmapped":
            primary, backup = base.qa.runners
            qa = replace(base.qa, runners=(replace(primary, environment="qa-unmapped"), backup))
            self.projects[REPO] = replace(base, qa=qa)
        elif case == "base-missing":
            self.projects[REPO] = replace(base, base_branch="no-such-base")
        self.worker.factory = self.projects.__getitem__

    def restart(self) -> None:
        self.worker = self.new_worker()
        self.worker.factory = self.projects.__getitem__

    def cli_calls(self) -> int:
        log = self.claude._state / "launch_calls.log"
        return len(log.read_text(encoding="utf-8").splitlines()) if log.exists() else 0

    def fail_setup(self, number: int) -> float:
        from tests.test_qa_claude_cloud import MEASURED_780_TRANSCRIPT, PACKED_TRUST_PROMPT

        job = self.enqueue(ids=1, ticket=str(900 + number))
        calls = self.cli_calls()
        prompt = self.case in ("workspace-refused", "possible-session")
        if prompt:
            reply = PACKED_TRUST_PROMPT + (MEASURED_780_TRANSCRIPT if self.case == "possible-session" else "")
            (self.claude._state / "next_launch_out").write_text(reply, encoding="utf-8")
        before = len(self.posted)
        self.worker.tick()
        assert self.run.rows("SELECT runner, reason FROM qa_lanes WHERE job_id = ?", job) == [
            ("claude-cloud", "launch-failed:LaunchFailed")
        ]
        assert len(self.posted) == before + 1
        assert parse_comment(list(self.posted.values())[-1][1]).as_dict()["result"] == "BLOCKED"
        assert self.cli_calls() == calls + int(prompt)
        return self.run.now[0]

    def launch_healthy(self, ticket: str) -> None:
        job = self.enqueue(ids=1, ticket=ticket, repo=self.healthy)
        calls = self.cli_calls()
        self.worker.tick()
        assert self.cli_calls() == calls + 1
        assert self.run.rows("SELECT runner, agent_id IS NOT NULL FROM qa_lanes WHERE job_id = ?", job) == [
            ("claude-cloud", 1)
        ]
        assert _assignment_events(self, job, "qa-runner-moved") == []

    def assert_paused(self, failures: int, until: float) -> None:
        assert self.run.rows("SELECT * FROM qa_runner_backoff WHERE runner = 'claude-cloud'") == []
        assert self.run.rows(
            "SELECT repo, runner, failures, setup_failure, paused_until FROM qa_runner_failures"
        ) == [(REPO, "claude-cloud", failures, self.case, until)]
        assert self.run.rows("SELECT COUNT(*) FROM qa_lanes WHERE setup_failure = ?", self.case) == [(failures,)]
        [(repo, runner, detail, _)] = _circuit_flags(self)
        assert (repo, runner) == (REPO, "claude-cloud")
        assert self.case in detail

    def fail_first_four(self) -> None:
        for n in range(1, 5):
            self.fail_setup(n)
        assert _circuit_flags(self) == []

    def open_circuit(self) -> float:
        self.fail_first_four()
        until = self.fail_setup(5) + 3600
        self.restart()
        return until

    def assert_waiting(self, job: str, at: float) -> None:
        _poll_at(self, at)
        assert self.run.rows("SELECT state FROM jobs WHERE id = ?", job) == [("queued",)]
        assert self.run.rows("SELECT runner FROM qa_lanes WHERE job_id = ?", job) == []
        assert _assignment_events(self, job, "qa-runner-moved") == []


@pytest.mark.parametrize("_qa_runner_backend", [pytest.param("claude-cloud", id=pytest.HIDDEN_PARAM)], indirect=True)
@pytest.mark.parametrize("case", ["environment-unmapped", "base-missing", "workspace-refused"])
def test_setup_failure_keeps_healthy_project_launching(tmp_path: Path, case: str) -> None:
    lab = _SetupLab(tmp_path, case)
    lab.fail_first_four()
    lab.launch_healthy("911")
    lab.tick()

    until = lab.fail_setup(5) + 3600
    lab.launch_healthy("912")
    lab.assert_paused(5, until)
    lab.restart()
    lab.tick()
    lab.run.now[0] = until - 1
    lab.launch_healthy("913")
    lab.assert_paused(5, until)
    _poll_at(lab, until)
    lab.launch_healthy("914")
    assert [lane.repo for lane in lab.claude.launched] == [lab.healthy] * 4
    assert lab.fakes["cursor-cloud"].launched == []
    assert lab.cli_calls() == (5 if case == "workspace-refused" else 0) + 4


@pytest.mark.parametrize("_qa_runner_backend", ["claude-cloud"], indirect=True)
def test_setup_failure_recovers_after_correction(tmp_path: Path) -> None:
    lab = _SetupLab(tmp_path, "environment-unmapped")
    until = lab.open_circuit()
    _set_backoff(lab, "cursor-cloud", 3600)
    lab.projects[REPO] = lab.projects[lab.healthy]
    job = lab.enqueue(ids=1, ticket="906")
    lab.assert_waiting(job, until - 1)
    lab.assert_paused(5, until)
    assert lab.cli_calls() == 0

    _poll_at(lab, until)
    assert [lane.repo for lane in lab.claude.launched] == [REPO]
    lab.tick()
    assert lab.cli_calls() == 1
    assert parse_comment(list(lab.posted.values())[-1][1]).as_dict()["result"] == "PASS"
    assert lab.run.rows("SELECT * FROM qa_runner_failures") == []
    assert _circuit_flags(lab) == []


@pytest.mark.parametrize("_qa_runner_backend", ["claude-cloud"], indirect=True)
def test_setup_failure_reopens_bounded_after_expiry(tmp_path: Path) -> None:
    lab = _SetupLab(tmp_path, "base-missing")
    until = lab.open_circuit()
    _set_backoff(lab, "cursor-cloud", 7200)
    job = lab.enqueue(ids=1, ticket="906")
    lab.assert_waiting(job, until - 1)
    lab.assert_paused(5, until)
    _poll_at(lab, until)
    assert lab.run.rows("SELECT runner, setup_failure FROM qa_lanes WHERE job_id = ?", job) == [
        ("claude-cloud", "base-missing")
    ]
    lab.assert_paused(6, until + 3600)
    lab.restart()
    retry = lab.enqueue(ids=1, ticket="907")
    lab.assert_waiting(retry, until + 3599)
    assert lab.cli_calls() == 0
    lab.launch_healthy("911")
    _poll_at(lab, until + 3600)
    lab.assert_paused(7, until + 7200)


@pytest.mark.parametrize("_qa_runner_backend", ["claude-cloud"], indirect=True, ids=["setup_failure-claude-cloud"])
def test_setup_paused_primary_keeps_ordered_backup(tmp_path: Path) -> None:
    lab = _SetupLab(tmp_path, "environment-unmapped")
    until = lab.open_circuit()
    _set_backoff(lab, "cursor-cloud", 60)
    eligible = lab.run.now[0] + 60
    job = lab.enqueue(ids=1, ticket="906")
    lab.assert_waiting(job, eligible - 1)
    lab.run.now[0] = eligible
    lab.launch_healthy("911")
    lab.tick()
    assert [lane.repo for lane in lab.claude.launched] == [lab.healthy]
    assert [lane.repo for lane in lab.fakes["cursor-cloud"].launched] == [REPO]
    [move] = _assignment_events(lab, job, "qa-runner-moved")
    assert (move["reason"], move["stage"]) == ("circuit-open", "claim")
    lab.assert_paused(5, until)


@pytest.mark.parametrize("_qa_runner_backend", ["claude-cloud"], indirect=True)
def test_setup_failure_with_possible_session_keeps_shared_backoff(tmp_path: Path) -> None:
    lab = _SetupLab(tmp_path, "possible-session")
    until = lab.open_circuit()
    assert _backoff_until(lab) == until
    assert lab.run.rows("SELECT failures, setup_failure, paused_until FROM qa_runner_failures") == [(5, None, None)]
    assert lab.run.rows("SELECT setup_failure FROM qa_lanes") == [(None,)] * 5
    job = lab.enqueue(ids=1, ticket="911", repo=lab.healthy)
    lab.assert_waiting(job, until - 1)
    assert lab.cli_calls() == 5
    _poll_at(lab, until)
    assert [lane.repo for lane in lab.claude.launched] == [lab.healthy]
    assert lab.cli_calls() == 6


def _setup_error() -> LaunchFailed:
    return claude_cloud._project_setup(
        LaunchFailed("unmapped environment private-pool-42"), claude_cloud.ProjectSetupFailure.ENVIRONMENT_UNMAPPED
    )


def _setup_streak(
    lab: Lab, count: int = CIRCUIT_THRESHOLD, error: Callable[[], Exception] = _setup_error
) -> float:
    at = lab.run.now[0]
    for n in range(count):
        lab.enqueue(ids=1, ticket=str(900 + n))
        before = len(lab.posted)
        at = _probe(lab, error())
        assert len(lab.posted) == before + 1
        assert parse_comment(list(lab.posted.values())[-1][1]).as_dict()["result"] == "BLOCKED"
    return at


@pytest.mark.parametrize("_qa_runner_backend", ["fake"], indirect=True)
@pytest.mark.parametrize("prior", [0, 4], ids=["prior-0", "prior-4"])
def test_unweighted_ordered_requeue_records_backup_decision(tmp_path: Path, prior: int) -> None:
    primary, backup = "cursor-cloud", "claude-cloud"
    lab = Lab(tmp_path, lanes=1, runners=(primary, backup))
    _setup_streak(lab, prior)
    lab.enqueue(ids=1, ticket="910", runner=primary)
    lab.fakes[primary].launch_errors.append(UsageLimit("private limit detail"))
    at = _probe(lab, _setup_error())
    until = at + CIRCUIT_BACKOFF_SECONDS
    assert lab.run.rows("SELECT runner, failures, paused_until FROM qa_runner_failures") == [
        (backup, prior + 1, until if prior else None)
    ]

    job = lab.enqueue(ids=1, ticket="911", runner=primary)
    lab.fakes[primary].launch_errors.append(UsageLimit("private limit detail"))
    refused_at = _probe(lab)
    if prior:
        assert lab.run.rows("SELECT state, attempt FROM jobs WHERE id = ?", job) == [("queued", 1)]
        assert lab.launched() == []
        assert lab.run.rows("SELECT detail FROM job_events WHERE job_id = ? AND event = 'qa-requeued'", job) == [
            ("cursor-cloud:UsageLimit",)
        ]
        reasons = {primary: "launch-usage-limit", backup: "circuit-open"}
        gates = {
            primary: {"scope": "runner", "until": refused_at + BACKOFF_SECONDS},
            backup: {"scope": "project", "until": until},
        }
        assert _assignment_events(lab, job, "qa-unserved") == [
            {"assigned": primary, "stage": "launch", "reasons": reasons, "gates": gates}
        ]
        lab.worker = lab.new_worker()
        lab.fakes[primary].launch_errors.append(UsageLimit("private limit detail"))
        _poll_at(lab, until)
        assert lab.run.rows("SELECT * FROM qa_runner_failures") == []
        with lab.run.queue.connect() as connection:
            assert qa_cloud.requeue_decisions(connection, job) == (
                qa_cloud.RequeueDecision(refused_at, "launch", primary, reasons, gates),
            )
    else:
        assert _assignment_events(lab, job, "qa-unserved") == []
    assert lab.run.rows("SELECT state, attempt FROM jobs WHERE id = ?", job) == [("done", 1)]
    assert [lane.repo for lane in lab.fakes[backup].launched] == [REPO]
    assert lab.fakes[primary].launched == []
    assert parse_comment(list(lab.posted.values())[-1][1]).as_dict()["result"] == "PASS"


@pytest.mark.parametrize("_qa_runner_backend", ["fake"], indirect=True)
def test_unweighted_ordered_requeue_preserves_unknown_account_reset(tmp_path: Path) -> None:
    primary, backup = "cursor-cloud", "claude-cloud"
    shares = {primary: "shared", backup: "shared"}
    lab = Lab(tmp_path, lanes=1, runners=(primary, backup), shares_usage_with=shares)
    lab.enqueue(ids=1, ticket="910", runner=backup)
    _probe(lab, UsageLimit("private limit detail"))
    lab.worker = lab.new_worker()
    job = lab.enqueue(ids=1, ticket="911", runner=primary)
    lab.fakes[primary].launch_errors.append(RunnerOutage("down"))
    lab.tick()
    with lab.run.queue.connect() as connection:
        decision, = qa_cloud.requeue_decisions(connection, job)
    assert decision.reasons == {primary: "launch-outage", backup: "shared-account-limit"}
    assert decision.gates[backup] == {"scope": "account", "until": None}


SIX_TICKETS = tuple(str(940 + n) for n in range(6))
WEIGHTED = {
    "selected": {"runner": "cursor-cloud", "environment": "full-stack", "model": None},
    "fallbacks": [{"runner": "claude-cloud", "environment": "full-stack", "model": None}],
}


def _six_jobs(lab: Lab, **kwargs: Any) -> list[str]:
    jobs = []
    for ticket in SIX_TICKETS:
        jobs.append(lab.enqueue(ids=1, ticket=ticket, runner=ORDERED_PRIMARY, **kwargs))
        lab.run.now[0] += 1
    return jobs


def _adapter_calls(lab: Lab, runner: str, refuse: dict[str, bool] | None = None) -> list[str]:
    fake = lab.fakes[runner]
    launch = fake.launch
    calls: list[str] = []

    def counted(lane: Lane) -> Launched:
        calls.append(lane.lane_id)
        if refuse is not None and refuse["usage"]:
            raise UsageLimit("rate limited")
        return launch(lane)

    fake.launch = counted  # type: ignore[method-assign]
    return calls


def _calls_at(lab: Lab, calls: list[str], start: float, offsets: Sequence[int], restart_before: int) -> list[int]:
    seen = []
    for offset in offsets:
        if offset == restart_before:
            lab.worker = lab.new_worker()
        before = len(calls)
        _poll_at(lab, start + offset)
        seen.append(len(calls) - before)
    return seen


def _assert_recoverable(lab: Lab, jobs: list[str]) -> None:
    assert lab.run.rows("SELECT state, attempt FROM jobs WHERE action = 'qa' ORDER BY created_at") == [
        ("queued", 1)
    ] * len(jobs)
    assert lab.run.rows("SELECT COUNT(*) FROM qa_lanes") == [(0,)]
    assert lab.run.rows("SELECT * FROM qa_runner_failures") == []
    assert not lab.posted


@pytest.mark.parametrize("_qa_runner_backend", ["fake"], indirect=True)
def test_usage_refusal_stops_same_cycle_primary_calls_with_a_paused_backup(tmp_path: Path) -> None:
    lab = Lab(tmp_path, lanes=1, runners=(ORDERED_PRIMARY, ORDERED_BACKUP), shares_usage_with=BOTH)
    jobs = _six_jobs(lab)
    _pause(lab, "claude", 3600)
    primary = _adapter_calls(lab, ORDERED_PRIMARY, {"usage": True})
    backup = _adapter_calls(lab, ORDERED_BACKUP)

    seen = _calls_at(lab, primary, lab.run.now[0], (0, 15, 299, 301, 602), restart_before=301)

    assert seen == [1, 0, 0, 1, 1]
    assert backup == []
    _assert_recoverable(lab, jobs)


@pytest.mark.parametrize("_qa_runner_backend", ["fake"], indirect=True)
@pytest.mark.parametrize("error", [UsageLimit, RunnerOutage])
def test_same_cycle_jobs_record_the_primary_refusal_cause(tmp_path: Path, error: type[Exception]) -> None:
    lab = Lab(tmp_path, lanes=1, runners=(ORDERED_PRIMARY, ORDERED_BACKUP), shares_usage_with=BOTH)
    jobs = _six_jobs(lab)
    _pause(lab, "claude", 3600)
    lab.fakes[ORDERED_PRIMARY].launch_errors.append(error("refused"))

    _poll_at(lab, lab.run.now[0])
    lab.worker = lab.new_worker()

    assert lab.run.rows(
        "SELECT detail FROM job_events WHERE event = 'qa-requeued' ORDER BY job_id"
    ) == [(f"{ORDERED_PRIMARY}:{error.__name__}",)] * len(jobs)
    with lab.run.queue.connect() as connection:
        owed = [lab.worker._owed(connection, job) for job in jobs]
    assert owed == [{"cursor"} if error is UsageLimit else set()] * len(jobs)


@pytest.mark.parametrize("_qa_runner_backend", ["fake"], indirect=True)
def test_jobs_requeued_for_backup_capacity_keep_the_primary_account_spent(tmp_path: Path) -> None:
    lab = Lab(tmp_path, lanes=1, cap=2, runners=(ORDERED_PRIMARY, ORDERED_BACKUP), shares_usage_with=BOTH)
    lab.silent.update({(0, 1), (1, 1)})
    lab.enqueue(ids=1, ticket="939", runner=ORDERED_BACKUP)
    lab.tick()
    _six_jobs(lab)
    lab.fakes[ORDERED_PRIMARY].launch_errors.append(UsageLimit("refused"))

    _poll_at(lab, lab.run.now[0])
    lab.worker = lab.new_worker()

    assert lab.run.rows("SELECT runner, state, COUNT(*) FROM qa_lanes GROUP BY runner, state") == [
        (ORDERED_BACKUP, "running", 2)
    ]
    requeued = lab.run.rows("SELECT job_id, detail FROM job_events WHERE event = 'qa-requeued'")
    assert {detail for _, detail in requeued} == {f"{ORDERED_PRIMARY}:UsageLimit"}
    with lab.run.queue.connect() as connection:
        assert all(lab.worker._owed(connection, job) == {"cursor"} for job, _ in requeued)
        assert lab.worker._spent_recipients(connection, lab.run.now[0]) == {"cursor"}


@pytest.mark.parametrize("_qa_runner_backend", ["fake"], indirect=True)
@pytest.mark.parametrize("cap", [10, 4])
def test_usage_refusal_moves_same_cycle_jobs_once_to_an_eligible_backup(tmp_path: Path, cap: int) -> None:
    lab = Lab(tmp_path, lanes=1, cap=cap, runners=(ORDERED_PRIMARY, ORDERED_BACKUP), shares_usage_with=BOTH)
    jobs = _six_jobs(lab)
    lab.silent.add((0, 1))
    primary = _adapter_calls(lab, ORDERED_PRIMARY, {"usage": True})
    backup = _adapter_calls(lab, ORDERED_BACKUP)

    _poll_at(lab, lab.run.now[0])

    started = min(cap, len(jobs))
    assert len(primary) == 1
    assert len(backup) == len(set(backup)) == started
    assert lab.run.rows("SELECT runner, state, COUNT(*) FROM qa_lanes GROUP BY runner, state") == [
        (ORDERED_BACKUP, "running", started)
    ]
    assert lab.run.rows("SELECT state, COUNT(*) FROM jobs WHERE action = 'qa' GROUP BY state ORDER BY state") == [
        (state, count) for state, count in (("queued", len(jobs) - started), ("running", started)) if count
    ]
    assert lab.run.rows("SELECT * FROM qa_runner_failures") == []


@pytest.mark.parametrize("_qa_runner_backend", ["fake"], indirect=True)
@pytest.mark.parametrize("case", ["healthy", "restored"])
def test_a_healthy_primary_accepts_all_six_jobs_in_parallel(tmp_path: Path, case: str) -> None:
    lab = Lab(tmp_path, lanes=1, runners=(ORDERED_PRIMARY, ORDERED_BACKUP), shares_usage_with=BOTH)
    jobs = _six_jobs(lab)
    lab.silent.add((0, 1))
    refuse = {"usage": case == "restored"}
    primary = _adapter_calls(lab, ORDERED_PRIMARY, refuse)
    backup = _adapter_calls(lab, ORDERED_BACKUP)
    start = lab.run.now[0]
    if case == "restored":
        _pause(lab, "claude", 3600)
        _poll_at(lab, start)
        _assert_recoverable(lab, jobs)
        refuse["usage"] = False
        start += BACKOFF_SECONDS + 1
    accepted = len(primary)

    _poll_at(lab, start)

    assert len(primary) - accepted == len(set(primary[accepted:])) == len(jobs)
    assert backup == []
    assert lab.run.rows("SELECT runner, state, COUNT(*) FROM qa_lanes GROUP BY runner, state") == [
        (ORDERED_PRIMARY, "running", len(jobs))
    ]


@pytest.mark.parametrize("_qa_runner_backend", ["fake"], indirect=True)
@pytest.mark.parametrize("assigned", [False, True], ids=["ordered", "weighted"])
@pytest.mark.parametrize("restart", [False, True], ids=["same-worker", "restart"])
def test_uncertain_submission_reconciles_on_its_runner_under_a_shared_account_limit(
    tmp_path: Path, assigned: bool, restart: bool
) -> None:
    shares = {ORDERED_PRIMARY: "shared", ORDERED_BACKUP: "shared"}
    lab = Lab(tmp_path, lanes=1, runners=(ORDERED_BACKUP, ORDERED_PRIMARY), shares_usage_with=shares)
    held = lab.enqueue(ids=1, ticket="950", runner=ORDERED_PRIMARY, assignment=WEIGHTED if assigned else None)
    lab.silent.add((0, 1))
    lab.tick()
    [(agent_id,)] = lab.run.rows("SELECT agent_id FROM qa_lanes WHERE job_id = ?", held)
    refused = lab.enqueue(ids=1, ticket="951", runner=ORDERED_BACKUP)
    lab.fakes[ORDERED_BACKUP].launch_errors.append(UsageLimit("rate limited"))
    lab.tick()
    assert lab.run.rows("SELECT state FROM jobs WHERE id = ?", refused) == [("queued",)]
    with lab.run.queue.connect() as connection:
        connection.execute(
            "UPDATE qa_lanes SET agent_id = NULL, agent_url = NULL, state = 'launching' WHERE job_id = ?", (held,)
        )
    if restart:
        lab.worker = lab.new_worker()
    calls = _adapter_calls(lab, ORDERED_PRIMARY)

    lab.tick()

    assert len(calls) == 1
    assert len(lab.fakes[ORDERED_PRIMARY].launched) == 1
    assert lab.fakes[ORDERED_BACKUP].launched == []
    assert lab.run.rows("SELECT runner, state, agent_id FROM qa_lanes WHERE job_id = ?", held) == [
        (ORDERED_PRIMARY, "running", agent_id)
    ]
    assert _assignment_events(lab, held, "qa-runner-moved") == []
    assert lab.run.rows("SELECT state, attempt FROM jobs WHERE id = ?", held) == [("running", 1)]
    assert lab.run.rows("SELECT * FROM qa_runner_failures") == []


@pytest.mark.parametrize("_qa_runner_backend", ["fake"], indirect=True)
def test_shared_account_refusal_holds_a_sibling_reserved_in_the_same_cycle(tmp_path: Path) -> None:
    shares = {ORDERED_PRIMARY: "shared", ORDERED_BACKUP: "shared"}
    lab = Lab(tmp_path, lanes=1, runners=(ORDERED_PRIMARY, ORDERED_BACKUP), shares_usage_with=shares)
    refused = lab.enqueue(ids=1, ticket="960", runner=ORDERED_PRIMARY)
    lab.run.now[0] += 1
    sibling = lab.enqueue(ids=1, ticket="961", runner=ORDERED_BACKUP)
    primary = _adapter_calls(lab, ORDERED_PRIMARY, {"usage": True})
    backup = _adapter_calls(lab, ORDERED_BACKUP)

    seen = _calls_at(lab, primary, lab.run.now[0], (0, 15, 299), restart_before=-1)

    assert seen == [1, 0, 0]
    assert backup == []
    assert lab.run.rows("SELECT state, attempt FROM jobs WHERE id IN (?, ?) ORDER BY created_at", refused, sibling) == [
        ("queued", 1), ("queued", 1)
    ]
    assert lab.run.rows("SELECT COUNT(*) FROM job_events WHERE job_id = ? AND event = 'qa-requeued'", sibling) == [
        (1,)
    ]
    assert lab.run.rows("SELECT COUNT(*) FROM qa_lanes") == [(0,)]
    assert lab.run.rows("SELECT * FROM qa_runner_failures") == []


@pytest.mark.parametrize("_qa_runner_backend", ["fake"], indirect=True)
def test_usage_refusal_leaves_a_job_on_another_runner_alone(tmp_path: Path) -> None:
    lab = Lab(tmp_path, lanes=1, runners=(ORDERED_PRIMARY, ORDERED_BACKUP), shares_usage_with=BOTH)
    jobs = _six_jobs(lab)
    other = lab.enqueue(ids=1, ticket="970", runner=ORDERED_BACKUP)
    lab.silent.add((0, 1))
    primary = _adapter_calls(lab, ORDERED_PRIMARY, {"usage": True})
    backup = _adapter_calls(lab, ORDERED_BACKUP)

    _poll_at(lab, lab.run.now[0])

    assert len(primary) == 1
    assert len(backup) == len(set(backup)) == len(jobs) + 1
    assert lab.run.rows("SELECT runner, state FROM qa_lanes WHERE job_id = ?", other) == [(ORDERED_BACKUP, "running")]
    assert _assignment_events(lab, other, "qa-runner-moved") == []


@pytest.mark.parametrize("_qa_runner_backend", ["fake"], indirect=True)
def test_a_reservation_cancelled_mid_cycle_closes_without_an_adapter_call(tmp_path: Path) -> None:
    lab = Lab(tmp_path, lanes=1, runners=(ORDERED_PRIMARY, ORDERED_BACKUP))
    jobs = _six_jobs(lab)
    fake = lab.fakes[ORDERED_PRIMARY]
    launch = fake.launch
    calls: list[str] = []

    def cancel_then_launch(lane: Lane) -> Launched:
        calls.append(lane.lane_id)
        if len(calls) == 1:
            with lab.run.queue.connect() as connection:
                connection.execute("UPDATE jobs SET state = 'cancelled' WHERE id = ?", (jobs[2],))
        return launch(lane)

    fake.launch = cancel_then_launch  # type: ignore[method-assign]

    _poll_at(lab, lab.run.now[0])

    assert len(calls) == len(set(calls)) == len(jobs) - 1
    assert lab.run.rows("SELECT state, agent_id FROM qa_lanes WHERE job_id = ?", jobs[2]) == [("cancelled", None)]
    assert lab.run.rows("SELECT state FROM jobs WHERE id = ?", jobs[2]) == [("cancelled",)]
    assert lab.fakes[ORDERED_BACKUP].launched == []


@pytest.mark.parametrize("_qa_runner_backend", ["fake"], indirect=True)
def test_unweighted_ordered_requeue_reads_only_bounded_launch_history() -> None:
    runner = "cursor-cloud"
    legacy = {"assigned": runner, "stage": "launch", "reasons": {runner: "launch-outage"}}
    payloads = [
        legacy,
        {**legacy, "stage": "claim"},
        {**legacy, "reasons": {runner: "private error"}},
        {**legacy, "gates": {runner: {"scope": "private account"}}},
        {**legacy, "gates": {runner: {"scope": "runner", "until": True}}},
        {**legacy, "gates": {runner: {"scope": "runner", "until": "private detail"}}},
        {**legacy, "gates": {runner: {"scope": "runner"}}},
    ]
    with closing(sqlite3.connect(":memory:")) as connection:
        connection.execute("CREATE TABLE job_events (id INTEGER PRIMARY KEY, job_id, event, recorded_at, detail)")
        connection.executemany(
            "INSERT INTO job_events VALUES (?, 'job', 'qa-unserved', ?, ?)",
            [(i, 100 - i, json.dumps(payload)) for i, payload in enumerate(payloads)],
        )
        history = qa_cloud.requeue_decisions(connection, "job")
    assert [(item.recorded_at, item.gates[runner]) for item in history] == [
        (100, {"scope": "none", "until": None}),
        (94, {"scope": "runner", "until": None}),
    ]


ORDERED_PRIMARY, ORDERED_BACKUP = "cursor-cloud", "claude-cloud"
PRIVATE = "private acct-7002 https://provider.invalid/raw"


def _ordered_lab(tmp_path: Path, **kwargs: Any) -> Lab:
    return Lab(tmp_path, lanes=1, runners=(ORDERED_PRIMARY, ORDERED_BACKUP), gate="block", **kwargs)


def _backup_snapshot(lab: Lab, job: str) -> dict[str, object]:
    run = lab.run
    return {
        "job": run.rows("SELECT state, attempt, last_activity_at, finished_at FROM jobs WHERE id = ?", job),
        "lanes": run.rows(
            "SELECT runner, attempt, state, reason, launch_called_at, started_at, finished_at "
            "FROM qa_lanes WHERE job_id = ? ORDER BY lane_no", job,
        ),
        "runs": run.qa_runs(),
        "gate": run.dispatcher.qa.gate(run.thread.snapshot(), "APPROVE", HEAD_A),
        "backoff": run.rows("SELECT runner, until FROM qa_runner_backoff ORDER BY runner"),
        "failures": run.rows(
            "SELECT runner, failures, last_error, setup_failure, paused_until FROM qa_runner_failures ORDER BY runner"
        ),
    }


def _backup_trace(tmp_path: Path, case: str, *, diagnostics: bool) -> dict[str, object]:
    primary, backup = ORDERED_PRIMARY, ORDERED_BACKUP
    allocation = QaAllocation(1, ((primary, 100), (backup, 0))) if case == "weighted" else None
    lab = _ordered_lab(tmp_path, allocation=allocation)
    run = lab.run
    until = None
    if case in ("ordered-paused", "weighted", "cancelled"):
        until = _setup_streak(lab) + CIRCUIT_BACKOFF_SECONDS
        lab.posted.clear()
    run_id = _ready_thread(lab)
    job = _qa_job_id(lab, run_id)
    start = run.now[0]
    retry = start + BACKOFF_SECONDS
    errors = lab.fakes[primary].launch_errors
    if case == "ambiguous":
        errors.append(uncertain_submission(RunnerOutage(PRIVATE)))
    elif case == "launch-failed":
        errors.append(LaunchFailed(PRIVATE))
    elif case != "accepted":
        errors.extend(UsageLimit(PRIVATE) for _ in range(3 if until is not None else 1))

    calls: list[tuple[str, float]] = []
    launch = FakeRunner.launch

    def timed_launch(runner: FakeRunner, lane: Lane) -> Launched:
        assert run.rows("SELECT state, attempt FROM jobs WHERE id = ?", job) == [("running", 1)]
        calls.append((runner.name, run.now[0]))
        return launch(runner, lane)

    with pytest.MonkeyPatch.context() as patch:
        if not diagnostics:
            patch.setattr(qa_cloud.RunPlan, "ordered_primary", None)
        patch.setattr(FakeRunner, "launch", timed_launch)
        lab.tick()
        states = [_backup_snapshot(lab, job)]
        if until is not None:
            assert run.rows("SELECT state, attempt FROM jobs WHERE id = ?", job) == [("queued", 1)]
            assert not lab.posted
            if case == "cancelled":
                _cancel_by_new_head(lab)
            lab.worker = lab.new_worker()
            for at in (retry - 1, retry, until):
                _poll_at(lab, at)
                states.append(_backup_snapshot(lab, job))

    if case == "cancelled":
        assert calls == [(primary, start)]
        assert run.rows("SELECT state FROM jobs WHERE id = ?", job) == [("cancelled",)]
        assert not lab.posted
        report = None
    else:
        if until is not None:
            assert calls == [(primary, start), (primary, retry), (primary, until), (backup, until)]
        elif case in ("accepted", "ambiguous", "launch-failed"):
            assert calls == [(primary, start)]
        else:
            assert calls == [(primary, start), (backup, start)]
        assert lab.header()["result"] == ("BLOCKED" if case in ("ambiguous", "launch-failed") else "PASS")
        report = lab.only_comment().replace(run_id, "<run>")
        run.post("qa-comment-1", lab.only_comment())
        run.poll()
        states.append(_backup_snapshot(lab, job))
        assert states[-1]["gate"] == (
            qa_dispatch.RetryQa() if case in ("ambiguous", "launch-failed") else qa_dispatch.Proceed()
        )

    events = run.rows("SELECT event, detail, recorded_at FROM job_events WHERE job_id = ? ORDER BY id", job)
    unserved = [json.loads(detail) for event, detail, _ in events if event == "qa-unserved"]
    if case == "weighted":
        assert [item["stage"] for item in unserved] == ["launch", "claim", "launch"]
        assert all("gates" not in item for item in unserved)
    elif diagnostics and until is not None:
        assert unserved == [{
            "assigned": primary, "stage": "launch",
            "reasons": {primary: "launch-usage-limit", backup: "circuit-open"},
            "gates": {primary: {"scope": "runner", "until": retry}, backup: {"scope": "project", "until": until}},
        }]
        events = [row for row in events if row[0] != "qa-unserved"]
    else:
        assert unserved == []
    if case == "ambiguous":
        assert _assignment_events(lab, job, "qa-runner-moved") == []
    return {"launches": calls, "states": states, "report": report, "events": events}


@pytest.mark.parametrize("_qa_runner_backend", ["fake"], indirect=True)
@pytest.mark.parametrize("case", [
    "ordered-paused", "ordered-immediate", "weighted", "accepted", "cancelled", "ambiguous", "launch-failed",
])
def test_backup_diagnostics_do_not_change_behaviour(tmp_path: Path, case: str) -> None:
    control = _backup_trace(tmp_path / "control", case, diagnostics=False)
    assert _backup_trace(tmp_path / "observed", case, diagnostics=True) == control


@pytest.mark.parametrize("_qa_runner_backend", ["fake"], indirect=True)
def test_backup_diagnostics_are_bounded_and_redacted(tmp_path: Path) -> None:
    primary, backup = ORDERED_PRIMARY, ORDERED_BACKUP
    lab = _ordered_lab(tmp_path, shares_usage_with={primary: "private-pool", backup: "private-pool"})
    job = lab.enqueue(ids=1, runner=primary)
    until = lab.run.now[0] + BACKOFF_SECONDS
    message = f"token=private-value https://provider.invalid/raw?sig={SIGNATURE}"
    lab.fakes[primary].launch_errors.append(UsageLimit(message))
    lab.tick()

    [(raw,)] = lab.run.rows("SELECT detail FROM job_events WHERE job_id = ? AND event = 'qa-unserved'", job)
    assert len(raw.encode()) <= 512
    assert json.loads(raw) == {
        "assigned": primary, "stage": "launch",
        "reasons": {primary: "launch-usage-limit", backup: "shared-account-limit"},
        "gates": {primary: {"scope": "runner", "until": until}, backup: {"scope": "account", "until": until}},
    }
    _assert_no_private_detail(lab)
    assert_no_signed_link(lab)
    assert not any("private" in line or "provider.invalid" in line for line in lab.logs)


@pytest.mark.parametrize("_qa_runner_backend", ["fake"], indirect=True)
@pytest.mark.parametrize(("case", "reason", "scope"), [
    ("project-setup-pause", "circuit-open", "project"),
    ("runner-circuit", "circuit-open", "runner"),
    ("global-backoff", "backoff", "runner"),
    ("expired-project-pause", "backoff", "runner"),
    ("capacity", "capacity", "none"),
    ("shared-usage", "shared-account-limit", "account"),
    ("shared-usage-paused", "paused", "account"),
])
def test_unweighted_ordered_requeue_distinguishes_backup_causes(
    tmp_path: Path, case: str, reason: str, scope: str
) -> None:
    primary, backup = ORDERED_PRIMARY, ORDERED_BACKUP
    shares = {primary: "shared", backup: "shared"} if case == "shared-usage" else BOTH
    lab = _ordered_lab(tmp_path, cap=1, shares_usage_with=shares)
    if case == "project-setup-pause":
        until = _setup_streak(lab) + CIRCUIT_BACKOFF_SECONDS
    elif case == "runner-circuit":
        _open_circuit(lab, backup)
        until = lab.run.now[0] + CIRCUIT_BACKOFF_SECONDS
    elif case in ("global-backoff", "expired-project-pause"):
        if case == "expired-project-pause":
            lab.run.now[0] = _setup_streak(lab) + CIRCUIT_BACKOFF_SECONDS
        _set_backoff(lab, backup)
        until = lab.run.now[0] + BACKOFF_SECONDS
    elif case == "capacity":
        lab.silent.add((0, 1))
        lab.enqueue(ids=1, ticket="910", runner=backup)
        lab.tick()
        until = None
    elif case == "shared-usage-paused":
        until = _pause(lab, "claude", 3600).until
    else:
        until = lab.run.now[0] + BACKOFF_SECONDS

    job = lab.enqueue(ids=1, ticket="911", runner=primary)
    at = lab.run.now[0]
    lab.fakes[primary].launch_errors.append(UsageLimit())
    lab.tick()
    reasons = {primary: "launch-usage-limit", backup: reason}
    gates = {primary: {"scope": "runner", "until": at + BACKOFF_SECONDS}, backup: {"scope": scope, "until": until}}
    assert _assignment_events(lab, job, "qa-unserved") == [
        {"assigned": primary, "stage": "launch", "reasons": reasons, "gates": gates}
    ]
    with lab.run.queue.connect() as connection:
        assert qa_cloud.requeue_decisions(connection, job) == (
            qa_cloud.RequeueDecision(at, "launch", primary, reasons, gates),
        )


@pytest.mark.parametrize("_qa_runner_backend", ["fake"], indirect=True)
def test_unweighted_ordered_requeue_expired_setup_does_not_change_usage_accounting(tmp_path: Path) -> None:
    primary, backup = "claude-cloud", "cursor-cloud"
    lab = Lab(tmp_path, lanes=1, runners=(primary, backup), shares_usage_with=BOTH)
    lab.run.now[0] = _setup_streak(lab) + CIRCUIT_BACKOFF_SECONDS
    _set_backoff(lab, backup)
    lab.enqueue(ids=1, ticket="910", runner=primary)
    lab.run.now[0] += 1
    second = lab.enqueue(ids=1, ticket="911", runner=primary)
    lab.fakes[primary].launch_errors.append(UsageLimit())
    lab.tick()
    assert lab.run.rows("SELECT detail FROM job_events WHERE job_id = ? AND event = 'qa-requeued'", second) == [
        ("claude-cloud:RunnerOutage",)
    ]
    with lab.run.queue.connect() as connection:
        assert lab.worker._owed(connection, second) == set()
        decision, = qa_cloud.requeue_decisions(connection, second)
    assert decision.reasons[primary] == "backoff"


@pytest.mark.parametrize("_qa_runner_backend", ["fake"], indirect=True)
def test_project_setup_pause_leaves_second_project_backup_eligible(tmp_path: Path) -> None:
    lab = _ordered_lab(tmp_path)
    other = "maxharris1/other"
    lab.evidence[other] = lab.evidence[REPO]
    until = _setup_streak(lab) + CIRCUIT_BACKOFF_SECONDS
    moved = lab.enqueue(ids=1, ticket="910", runner=ORDERED_PRIMARY, repo=other)
    lab.fakes[ORDERED_PRIMARY].launch_errors.append(UsageLimit())
    lab.tick()
    assert [lane.repo for lane in lab.fakes[ORDERED_BACKUP].launched] == [other]
    assert parse_comment(list(lab.posted.values())[-1][1]).as_dict()["result"] == "PASS"
    assert _assignment_events(lab, moved, "qa-unserved") == []
    assert _assignment_events(lab, moved, "qa-runner-moved") == [_ordered_move("launch-usage-limit")]

    held = lab.enqueue(ids=1, ticket="911", runner=ORDERED_PRIMARY)
    lab.fakes[ORDERED_PRIMARY].launch_errors.append(UsageLimit())
    _probe(lab)
    assert lab.run.rows("SELECT state FROM jobs WHERE id = ?", held) == [("queued",)]
    decision, = _assignment_events(lab, held, "qa-unserved")
    assert decision["gates"][ORDERED_BACKUP] == {"scope": "project", "until": until}


@pytest.mark.parametrize("_qa_runner_backend", ["fake"], indirect=True)
def test_unweighted_ordered_requeue_suppresses_unchanged_repeats_and_records_changes(tmp_path: Path) -> None:
    primary, backup = ORDERED_PRIMARY, ORDERED_BACKUP
    lab = _ordered_lab(tmp_path, cap=1)
    until = _setup_streak(lab) + CIRCUIT_BACKOFF_SECONDS
    job = lab.enqueue(ids=1, ticket="911", runner=primary)
    start = lab.run.now[0]
    for poll in range(10):
        if poll == 5:
            lab.worker = lab.new_worker()
        lab.fakes[primary].launch_errors.append(UsageLimit())
        _poll_at(lab, start + poll * BACKOFF_SECONDS)
    assert lab.run.rows("SELECT detail FROM job_events WHERE job_id = ? AND event = 'qa-requeued'", job) == [
        ("cursor-cloud:UsageLimit",)
    ] * 10
    assert len(_assignment_events(lab, job, "qa-unserved")) == 1
    assert sum(job in line and "unserved" in line for line in lab.logs) == 1

    other = "maxharris1/other"
    lab.evidence[other] = lab.evidence[REPO]
    lab.silent.add((0, 1))
    lab.enqueue(ids=1, ticket="912", runner=backup, repo=other, timeout_seconds=1800)
    lab.tick()
    lab.fakes[primary].launch_errors.append(UsageLimit())
    _poll_at(lab, until)
    lab.silent.clear()
    lab.tick()
    lab.run.now[0] = until + BACKOFF_SECONDS
    _set_backoff(lab, backup)
    lab.fakes[primary].launch_errors.append(UsageLimit())
    lab.tick()
    with lab.run.queue.connect() as connection:
        history = qa_cloud.requeue_decisions(connection, job)
    assert [(d.recorded_at, d.reasons[backup], d.gates[backup]) for d in history] == [
        (start, "circuit-open", {"scope": "project", "until": until}),
        (until, "capacity", {"scope": "none", "until": None}),
        (until + BACKOFF_SECONDS, "backoff", {"scope": "runner", "until": until + 2 * BACKOFF_SECONDS}),
    ]


@pytest.mark.parametrize("_qa_runner_backend", ["fake"], indirect=True)
def test_unweighted_ordered_requeue_records_scope_and_reason_changes_independently(tmp_path: Path) -> None:
    primary, backup = ORDERED_PRIMARY, ORDERED_BACKUP
    lab = _ordered_lab(tmp_path)
    until = _setup_streak(lab) + CIRCUIT_BACKOFF_SECONDS
    job = lab.enqueue(ids=1, runner=primary)
    lab.fakes[primary].launch_errors.extend([UsageLimit(), UsageLimit(), RunnerOutage()])
    lab.tick()
    with lab.run.queue.connect() as connection:
        qa_cloud._runner_failed(connection, REPO, backup, "RunnerOutage", until)
    _poll_at(lab, until)
    _poll_at(lab, until + BACKOFF_SECONDS)
    with lab.run.queue.connect() as connection:
        history = qa_cloud.requeue_decisions(connection, job)
    assert [(d.reasons[primary], d.reasons[backup], d.gates[backup]["scope"]) for d in history] == [
        ("launch-usage-limit", "circuit-open", "project"),
        ("launch-usage-limit", "circuit-open", "runner"),
        ("launch-outage", "circuit-open", "runner"),
    ]


@pytest.mark.parametrize("_qa_runner_backend", ["fake"], indirect=True)
def test_unweighted_ordered_requeue_restarts_history_after_each_move(tmp_path: Path) -> None:
    lab = _ordered_lab(tmp_path, shares_usage_with=BOTH)
    job = lab.enqueue(ids=1, runner=ORDERED_PRIMARY)
    for _ in range(2):
        lab.fakes[ORDERED_PRIMARY].launch_errors.append(UsageLimit())
        _probe(lab, RunnerOutage())
    assert _assignment_events(lab, job, "qa-runner-moved") == [_ordered_move("launch-usage-limit")] * 2
    assert len(_assignment_events(lab, job, "qa-unserved")) == 2
    with lab.run.queue.connect() as connection:
        assert qa_cloud._last_move_reason(connection, job, ORDERED_BACKUP) is None


@pytest.mark.parametrize("_qa_runner_backend", ["fake"], indirect=True)
def test_unweighted_ordered_requeue_preserves_existing_events_and_readers(tmp_path: Path) -> None:
    from scripts import qa_routing_explain

    primary, backup = ORDERED_PRIMARY, ORDERED_BACKUP
    lab = _ordered_lab(tmp_path, shares_usage_with={primary: "shared", backup: "shared"})
    for ticket, assignment in (("910", None), ("911", WEIGHTED)):
        job = lab.enqueue(ids=1, ticket=ticket, runner=primary, assignment=assignment)
        for _ in range(2):
            lab.fakes[primary].launch_errors.append(UsageLimit())
            _probe(lab)
        lab.worker = lab.new_worker()
        assert lab.run.rows("SELECT detail FROM job_events WHERE job_id = ? AND event = 'qa-requeued'", job) == [
            ("cursor-cloud:UsageLimit",)
        ] * 2
        assert _assignment_events(lab, job, "qa-runner-moved") == []
        events = _assignment_events(lab, job, "qa-unserved")
        with lab.run.queue.connect() as connection:
            assert lab.worker._spent_recipients(connection, lab.run.now[0]) == {"shared"}
            assert lab.worker._owed(connection, job) == {"shared"}
            assert qa_cloud._last_move_reason(connection, job, backup) is None
            snapshot = qa_routing_explain._latest(connection, REPO, ticket)
            recorded = qa_routing_explain._recorded(connection, snapshot, None)
        if assignment is None:
            assert len(events) == 1
            assert recorded is None and _audit(lab).jobs == ()
            _probe(lab)
        else:
            assert len(events) == 2 and events[0] == events[1] and "gates" not in events[0]
            assert recorded["state"] == _audit_by_id(lab)[job].state == "unserved"


def _ordered_move(reason: str, *, attempt: int = 1, lane: int = 1, assigned: str = ORDERED_PRIMARY,
                  source: str = ORDERED_PRIMARY, to: str = ORDERED_BACKUP, stage: str = "launch") -> dict:
    return {
        "assigned": assigned, "from": source, "to": to, "reason": reason, "stage": stage,
        "policy": "ordered", "attempt": attempt, "lane": lane,
    }


def _assert_no_private_detail(lab: Lab) -> None:
    for (detail,) in lab.run.rows("SELECT detail FROM job_events"):
        assert "private" not in detail and "https://" not in detail and "agent" not in detail
    for (detail,) in lab.run.rows("SELECT detail FROM job_events WHERE event = 'qa-runner-moved'"):
        assert set(json.loads(detail)) <= {"assigned", "from", "to", "reason", "stage", "policy", "attempt", "lane"}


@pytest.mark.parametrize("_qa_runner_backend", ["fake"], indirect=True)
@pytest.mark.parametrize("backup", ["accepts", "refuses"])
@pytest.mark.parametrize("primary", ["normal", "usage", "outage"])
def test_ordered_launch_move_records_each_committed_move(tmp_path: Path, primary: str, backup: str) -> None:
    lab = _ordered_lab(tmp_path)
    run_id = _ready_thread(lab)
    job_id = _qa_job_id(lab, run_id)
    if primary == "usage":
        lab.fakes[ORDERED_PRIMARY].launch_errors.append(UsageLimit(PRIVATE))
    elif primary == "outage":
        lab.fakes[ORDERED_PRIMARY].launch_errors.append(RunnerOutage(PRIVATE))
    if backup == "refuses":
        lab.fakes[ORDERED_BACKUP].launch_errors.append(LaunchFailed(f"workspace refused {PRIVATE}"))
    lab.tick(3)

    moved = _assignment_events(lab, job_id, "qa-runner-moved")
    if primary == "normal":
        assert moved == []
        assert len(lab.fakes[ORDERED_PRIMARY].launched) == 1 and lab.fakes[ORDERED_BACKUP].launched == []
        assert lab.run.rows("SELECT runner FROM qa_runs") == [(ORDERED_PRIMARY,)]
        return
    reason = "launch-usage-limit" if primary == "usage" else "launch-outage"
    [(attempt,)] = lab.run.rows("SELECT attempt FROM jobs WHERE id = ?", job_id)
    [(lane_no,)] = lab.run.rows("SELECT lane_no FROM qa_lanes WHERE job_id = ?", job_id)
    assert moved == [_ordered_move(reason, attempt=attempt, lane=lane_no)]
    assert lab.fakes[ORDERED_PRIMARY].launched == []
    assert lab.run.rows("SELECT runner FROM qa_runs") == [(ORDERED_BACKUP,)]
    [(detail,)] = lab.run.rows("SELECT detail FROM jobs WHERE id = ?", job_id)
    assert json.loads(detail)["runner"] == ORDERED_PRIMARY
    if backup == "refuses":
        assert lab.fakes[ORDERED_BACKUP].launched == []
        assert lab.run.rows("SELECT runner, state, agent_id FROM qa_lanes WHERE job_id = ?", job_id) == [
            (ORDERED_BACKUP, "gap", None)
        ]
        assert lab.header()["result"] == "BLOCKED"
    else:
        assert len(lab.fakes[ORDERED_BACKUP].launched) == 1
        assert lab.header()["result"] == "PASS"
    _assert_no_private_detail(lab)


@pytest.mark.parametrize("_qa_runner_backend", ["fake"], indirect=True)
def test_ordered_launch_move_skipped_backup_is_not_a_move(tmp_path: Path) -> None:
    lab = _ordered_lab(tmp_path)
    job_id = lab.enqueue(ids=1, runner=ORDERED_PRIMARY)
    _set_backoff(lab, ORDERED_BACKUP)
    lab.fakes[ORDERED_PRIMARY].launch_errors.append(UsageLimit(PRIVATE))
    lab.tick()

    assert lab.run.rows("SELECT state FROM jobs WHERE id = ?", job_id) == [("queued",)]
    assert _assignment_events(lab, job_id, "qa-runner-moved") == []
    [unserved] = _assignment_events(lab, job_id, "qa-unserved")
    assert unserved["reasons"] == {ORDERED_PRIMARY: "launch-usage-limit", ORDERED_BACKUP: "backoff"}
    assert lab.launched() == []
    _assert_no_private_detail(lab)


@pytest.mark.parametrize("_qa_runner_backend", ["fake"], indirect=True)
@pytest.mark.parametrize("cancel", [False, True], ids=["restart", "cancel-then-restart"])
def test_ordered_launch_move_survives_worker_reconstruction(tmp_path: Path, cancel: bool) -> None:
    lab = _ordered_lab(tmp_path)
    run_id = _ready_thread(lab)
    job_id = _qa_job_id(lab, run_id)
    lab.fakes[ORDERED_PRIMARY].launch_errors.append(RunnerOutage(PRIVATE))
    lab.fakes[ORDERED_BACKUP].launch_errors.append(_Crash("worker died after the move committed"))
    with pytest.raises(_Crash):
        lab.tick()
    print("\n".join(lab.logs))
    assert _assignment_events(lab, job_id, "qa-runner-moved") == [_ordered_move("launch-outage")]
    assert lab.run.rows("SELECT runner, state, agent_id FROM qa_lanes WHERE job_id = ?", job_id) == [
        (ORDERED_BACKUP, "launching", None)
    ]
    if cancel:
        with lab.run.queue.connect() as connection:
            connection.execute("UPDATE jobs SET state = 'cancelled' WHERE id = ?", (job_id,))
    lab.worker = lab.new_worker()
    lab.tick(3)

    print("\n".join(lab.logs))
    assert _assignment_events(lab, job_id, "qa-runner-moved") == [_ordered_move("launch-outage")]
    assert lab.fakes[ORDERED_PRIMARY].launched == []
    if cancel:
        assert lab.fakes[ORDERED_BACKUP].stopped == [f"{ORDERED_BACKUP}-1"]
        assert lab.run.rows("SELECT runner, state FROM qa_lanes WHERE job_id = ?", job_id) == [
            (ORDERED_BACKUP, "cancelled")
        ]
    else:
        assert len(lab.fakes[ORDERED_BACKUP].launched) == 1
        assert lab.header()["result"] == "PASS"
    _assert_no_private_detail(lab)


@pytest.mark.parametrize("_qa_runner_backend", ["fake"], indirect=True)
def test_ordered_launch_move_chain_and_later_lane(tmp_path: Path) -> None:
    third = "local-docker"
    lab = Lab(tmp_path, lanes=2, cap=1, runners=(ORDERED_PRIMARY, ORDERED_BACKUP), gate="block")
    base = lab.run.thread.base.factory
    chained = replace(base, qa=replace(base.qa, runners=(*base.qa.runners, QaRunner(third, "playwright:latest"))))
    lab.fakes[third] = FakeRunner(third)
    lab.worker = lab.new_worker()
    lab.worker.factory = lambda repo: chained
    job_id = lab.enqueue(ids=2, runner=ORDERED_PRIMARY)
    lab.fakes[ORDERED_PRIMARY].launch_errors.append(RunnerOutage(PRIVATE))
    lab.fakes[ORDERED_BACKUP].launch_errors.append(UsageLimit(PRIVATE))
    lab.silent.add((0, 1))
    lab.tick()

    assert _assignment_events(lab, job_id, "qa-runner-moved") == [
        _ordered_move("launch-outage"),
        _ordered_move("launch-usage-limit", source=ORDERED_BACKUP, to=third),
    ]
    assert len(lab.fakes[third].launched) == 1
    lab.fakes[third].launch_errors.append(RunnerOutage(PRIVATE))
    lab.silent.clear()
    lab.tick(4)

    assert len(_assignment_events(lab, job_id, "qa-runner-moved")) == 2
    assert len(lab.fakes[third].launched) == 1
    assert lab.fakes[ORDERED_PRIMARY].launched == lab.fakes[ORDERED_BACKUP].launched == []
    assert ("gap", "launch-failed:RunnerOutage", third) in [row[3:] for row in lab.lanes()]
    _assert_no_private_detail(lab)


@pytest.mark.parametrize("_qa_runner_backend", ["fake"], indirect=True)
@pytest.mark.parametrize("case", ["accepted", "generic-failure", "submitted-then-crash"])
def test_ordered_launch_never_moves_ambiguous_or_accepted(tmp_path: Path, case: str) -> None:
    lab = _ordered_lab(tmp_path)
    job_id = lab.enqueue(ids=1, runner=ORDERED_PRIMARY)
    fake = lab.fakes[ORDERED_PRIMARY]
    if case == "generic-failure":
        fake.launch_errors.append(LaunchFailed(PRIVATE))
    elif case == "submitted-then-crash":
        submit = fake.launch

        def crash(lane: Lane) -> Launched:
            submit(lane)
            raise _Crash("worker died after the provider accepted")

        fake.launch = crash
        with pytest.raises(_Crash):
            lab.tick()
        del fake.launch
        lab.worker = lab.new_worker()
    lab.tick(3)

    assert _assignment_events(lab, job_id, "qa-runner-moved") == []
    assert lab.fakes[ORDERED_BACKUP].launched == []
    assert len(fake.launched) == (0 if case == "generic-failure" else 1)
    assert [row[-1] for row in lab.lanes()] == [ORDERED_PRIMARY]
    _assert_no_private_detail(lab)


class _LostReplyOpener:
    def __init__(self, fake: FakeRunner, reply: str) -> None:
        self.fake, self.reply, self.posts = fake, reply, 0

    def open(self, req: urllib.request.Request, timeout: float | None = None) -> Any:
        assert req.get_method() == "POST" and req.full_url.endswith("/v1/agents")
        self.posts += 1
        if self.reply == "503":
            raise urllib.error.HTTPError(req.full_url, 503, "unavailable", {}, io.BytesIO(b"{}"))  # type: ignore[arg-type]
        agent_id = f"bc-{self.reply}-{self.posts}"
        self.fake.agents[agent_id] = "running"
        body = {
            "invalid-json": b"<html>bad gateway</html>",
            "ok": json.dumps({"agent": {"id": agent_id, "url": f"https://agents.invalid/{agent_id}"}}).encode(),
        }.get(self.reply)
        response = io.BytesIO(body or b"")
        response.status = 201  # type: ignore[attr-defined]
        if body is None:
            def read(_size: int = -1) -> bytes:
                raise TimeoutError("timed out")

            response.read = read  # type: ignore[method-assign]
        return response


def _cursor_launch_through(lab: Lab, tmp_path: Path, opener: Any) -> None:
    cursor = CursorCloudRunner(
        CursorCloudConfig(work_root=tmp_path / "cursor-work"), environ={DEFAULT_KEY_ENV: "test-cursor-key"}
    )
    cursor._opener = opener  # type: ignore[assignment]
    lab.fakes[ORDERED_PRIMARY].launch = cursor.launch  # type: ignore[method-assign]


@pytest.mark.parametrize("_qa_runner_backend", ["fake"], indirect=True)
@pytest.mark.parametrize("recovery", ["same-worker", "new-worker", "crash-before-close"])
@pytest.mark.parametrize("gate", ["report", "block"])
def test_lost_cursor_reply_holds_the_lane_without_a_backup(tmp_path: Path, gate: str, recovery: str) -> None:
    lab = Lab(tmp_path, lanes=1, runners=(ORDERED_PRIMARY, ORDERED_BACKUP), gate=gate)
    job_id = lab.enqueue(ids=1, runner=ORDERED_PRIMARY)
    opener = _LostReplyOpener(lab.fakes[ORDERED_PRIMARY], "lost-after-201")
    _cursor_launch_through(lab, tmp_path, opener)
    if recovery == "crash-before-close":
        def crash(*_args: Any, **_kwargs: Any) -> None:
            raise _Crash("worker died before closing the lane")

        lab.worker._close = crash  # type: ignore[method-assign]
        with pytest.raises(_Crash):
            lab.tick()
        assert lab.run.rows(
            "SELECT state, launch_called_at IS NOT NULL, agent_id FROM qa_lanes WHERE job_id = ?", job_id
        ) == [("launching", 1, None)]
        lab.worker = lab.new_worker()
    else:
        lab.tick()
        if recovery == "new-worker":
            lab.worker = lab.new_worker()
    lab.tick(3)

    assert opener.posts == 1
    assert lab.fakes[ORDERED_BACKUP].launched == []
    assert lab.run.rows("SELECT runner, state, reason FROM qa_lanes WHERE job_id = ?", job_id) == [
        (ORDERED_PRIMARY, "gap", "launch-unresolved:RunnerOutage")
    ]
    comment = lab.only_comment()
    assert lab.header()["result"] == "BLOCKED"
    assert "PASS" not in comment and "ISSUES" not in comment
    assert _assignment_events(lab, job_id, "qa-runner-moved") == []
    assert lab.run.rows("SELECT runner, failures, last_error, setup_failure, paused_until FROM qa_runner_failures") == [
        (ORDERED_PRIMARY, 1, "launch-unresolved:RunnerOutage", None, None)
    ]
    logs = "\n".join(lab.logs)
    for text in (comment, logs):
        assert "launch-unresolved" in text
        assert "UsageLimit" not in text
    _assert_never_claims_stopped(comment, logs)
    _assert_no_private_detail(lab)


NOT_CONFIRMED_STOPPED = "not confirmed stopped"


def _assert_never_claims_stopped(comment: str, logs: str) -> None:
    assert NOT_CONFIRMED_STOPPED in comment
    for text in (comment, logs):
        assert "stopped" not in text.lower().replace(NOT_CONFIRMED_STOPPED, "")


def _blocked_comments(lab: Lab) -> list[str]:
    return [body for _, body in lab.posted.values() if parse_comment(body).as_dict()["result"] == "BLOCKED"]


@pytest.mark.parametrize("_qa_runner_backend", ["fake"], indirect=True)
@pytest.mark.parametrize("reply", ["lost-after-201", "invalid-json"])
def test_unreadable_cursor_reply_reaches_a_bounded_environment_stop(tmp_path: Path, reply: str) -> None:
    lab = _ordered_lab(tmp_path)
    opener = _LostReplyOpener(lab.fakes[ORDERED_PRIMARY], reply)
    _cursor_launch_through(lab, tmp_path, opener)
    lanes = "SELECT runner, state, reason FROM qa_lanes WHERE job_id = ?"

    first = lab.enqueue(ids=1, runner=ORDERED_PRIMARY)
    lab.tick(3)
    assert lab.run.rows(lanes, first) == [(ORDERED_PRIMARY, "gap", "launch-unresolved:RunnerOutage")]
    assert len(_blocked_comments(lab)) == 1
    assert qa_dispatch.decide_gate("APPROVE", qa_dispatch.EnvFailed(1)) == qa_dispatch.RetryQa()

    retry = lab.enqueue(ids=1, runner=ORDERED_PRIMARY, run_id="run-784-retry")
    lab.tick(3)
    assert lab.run.rows(lanes, retry) == [(ORDERED_PRIMARY, "gap", "launch-unresolved:prior")]
    assert opener.posts == 1
    assert lab.fakes[ORDERED_BACKUP].launched == []
    blocked = _blocked_comments(lab)
    assert len(blocked) == 2
    assert qa_dispatch.decide_gate("APPROVE", qa_dispatch.EnvFailed(len(blocked))) == qa_dispatch.ParkQa()
    assert lab.run.rows("SELECT runner, failures FROM qa_runner_failures") == [(ORDERED_PRIMARY, 1)]
    for comment in blocked:
        _assert_never_claims_stopped(comment, "\n".join(lab.logs))

    [(called_at,)] = lab.run.rows("SELECT launch_called_at FROM qa_lanes WHERE job_id = ?", first)
    lab.run.now[0] = called_at + lab.run.thread.base.factory.qa.timeout_minutes * 60 + 1
    opener.reply = "ok"
    later = lab.enqueue(ids=1, runner=ORDERED_PRIMARY, run_id="run-784-later")
    lab.tick(3)
    assert opener.posts == 2
    assert lab.run.rows(lanes, later) == [(ORDERED_PRIMARY, "reported", None)]
    assert lab.fakes[ORDERED_BACKUP].launched == []
    _assert_no_private_detail(lab)


def _unresolved_first_run(lab: Lab, tmp_path: Path, **kwargs: Any) -> tuple[_LostReplyOpener, str]:
    opener = _LostReplyOpener(lab.fakes[ORDERED_PRIMARY], "invalid-json")
    _cursor_launch_through(lab, tmp_path, opener)
    first = lab.enqueue(ids=1, runner=ORDERED_PRIMARY, **kwargs)
    lab.tick(3)
    assert lab.run.rows("SELECT reason FROM qa_lanes WHERE job_id = ?", first) == [("launch-unresolved:RunnerOutage",)]
    assert opener.posts == 1
    return opener, first


@pytest.mark.parametrize("_qa_runner_backend", ["fake"], indirect=True)
def test_unresolved_cursor_hold_covers_a_retry_claimed_on_the_backup(tmp_path: Path) -> None:
    lab = _ordered_lab(tmp_path)
    with lab.run.queue.connect() as connection:
        for _ in range(qa_cloud.CIRCUIT_THRESHOLD - 1):
            qa_cloud._runner_failed(connection, REPO, ORDERED_PRIMARY, "RunnerOutage", lab.run.now[0])
    opener, _ = _unresolved_first_run(lab, tmp_path)
    with lab.run.queue.connect() as connection:
        assert qa_cloud._circuit_open(connection, REPO, ORDERED_PRIMARY)

    retry = lab.enqueue(ids=1, runner=ORDERED_PRIMARY, run_id="run-784-retry")
    lab.tick(3)

    assert lab.run.rows("SELECT state, reason FROM qa_lanes WHERE job_id = ?", retry) == [
        ("gap", "launch-unresolved:prior")
    ]
    assert opener.posts == 1
    assert lab.fakes[ORDERED_BACKUP].launched == []
    assert [parse_comment(body).as_dict()["result"] for _, body in lab.posted.values()] == ["BLOCKED", "BLOCKED"]


@pytest.mark.parametrize("_qa_runner_backend", ["fake"], indirect=True)
@pytest.mark.parametrize("cancel", [False, True])
def test_an_interrupted_hold_check_never_resubmits_after_restart(tmp_path: Path, cancel: bool) -> None:
    lab = _ordered_lab(tmp_path)
    opener, _ = _unresolved_first_run(lab, tmp_path)
    check = qa_cloud._unresolved_cursor_launch

    def crash(*_args: Any) -> bool:
        raise _Crash("worker died inside the hold check")

    retry = lab.enqueue(ids=1, runner=ORDERED_PRIMARY, run_id="run-784-retry")
    qa_cloud._unresolved_cursor_launch = crash  # type: ignore[assignment]
    try:
        with pytest.raises(_Crash):
            lab.tick()
    finally:
        qa_cloud._unresolved_cursor_launch = check  # type: ignore[assignment]
    assert lab.run.rows("SELECT state, launch_called_at FROM qa_lanes WHERE job_id = ?", retry) == [
        ("launching", None)
    ]
    if cancel:
        with lab.run.queue.connect() as connection:
            connection.execute("UPDATE jobs SET state = 'cancelled' WHERE id = ?", (retry,))
    opener.reply = "ok"
    lab.worker = lab.new_worker()
    lab.tick(2)

    assert opener.posts == 1
    assert lab.fakes[ORDERED_BACKUP].launched == []
    assert lab.run.rows("SELECT state, reason FROM qa_lanes WHERE job_id = ?", retry) == [
        ("cancelled", None) if cancel else ("gap", "launch-unresolved:prior")
    ]


@pytest.mark.parametrize("_qa_runner_backend", ["fake"], indirect=True)
@pytest.mark.parametrize(("elapsed", "held"), [(1799, True), (1801, False)])
def test_unresolved_cursor_hold_lasts_the_prior_jobs_own_timeout(tmp_path: Path, elapsed: int, held: bool) -> None:
    lab = _ordered_lab(tmp_path)
    opener, first = _unresolved_first_run(lab, tmp_path, timeout_seconds=1800)
    [(called_at,)] = lab.run.rows("SELECT launch_called_at FROM qa_lanes WHERE job_id = ?", first)
    lab.run.now[0] = called_at + elapsed
    opener.reply = "ok"

    retry = lab.enqueue(ids=1, runner=ORDERED_PRIMARY, run_id="run-784-retry", timeout_seconds=300)
    lab.tick(3)

    assert opener.posts == (1 if held else 2)
    assert lab.fakes[ORDERED_BACKUP].launched == []
    [(runner, reason)] = lab.run.rows("SELECT runner, reason FROM qa_lanes WHERE job_id = ?", retry)
    assert runner == ORDERED_PRIMARY
    assert (reason == "launch-unresolved:prior") is held


@pytest.mark.parametrize("_qa_runner_backend", ["fake"], indirect=True)
@pytest.mark.parametrize("runners", [("claude-cloud", "cursor-cloud"), ("cursor-cloud", "claude-cloud")])
def test_unresolved_cursor_arm_never_holds_the_parallel_shootout_arm(tmp_path: Path, runners: tuple[str, str]) -> None:
    lab = Lab(tmp_path, lanes=2, runners=runners, shootout=True, gate="report")
    opener = _LostReplyOpener(lab.fakes["cursor-cloud"], "invalid-json")
    _cursor_launch_through(lab, tmp_path, opener)
    lab.run.post("r1", ready(HEAD_A, body=scenarios("qa-1", "qa-2")), head=HEAD_A)
    lab.run.poll()
    lab.run.finish("codex", "v1")
    lab.run.post("v1", verdict(HEAD_A, "APPROVE"))
    lab.run.poll(2)
    lab.tick(5)

    lanes = lab.run.rows("SELECT runner, state, reason FROM qa_lanes ORDER BY runner, lane_no")
    assert [lane for lane in lanes if lane[0] == "claude-cloud"] == [("claude-cloud", "reported", None)] * 2
    assert len(lab.fakes["claude-cloud"].launched) == 2
    assert ("cursor-cloud", "gap", "launch-unresolved:RunnerOutage") in lanes
    assert all(reason != qa_cloud.UNRESOLVED_PRIOR for _, _, reason in lanes)

    posts = opener.posts
    [(ticket, arm)] = lab.run.rows("SELECT ticket_id, arm FROM qa_runs WHERE runner = 'cursor-cloud'")
    retry = lab.enqueue(ids=1, ticket=ticket, runner="cursor-cloud", arm=arm, run_id="run-cursor-retry")
    lab.tick(3)
    assert lab.run.rows("SELECT state, reason FROM qa_lanes WHERE job_id = ?", retry) == [
        ("gap", qa_cloud.UNRESOLVED_PRIOR)
    ]
    assert opener.posts == posts


@pytest.mark.parametrize("_qa_runner_backend", ["fake"], indirect=True)
def test_completed_cursor_reply_is_adopted_after_a_crash(tmp_path: Path) -> None:
    lab = _ordered_lab(tmp_path)
    job_id = lab.enqueue(ids=1, runner=ORDERED_PRIMARY)
    opener = _LostReplyOpener(lab.fakes[ORDERED_PRIMARY], "ok")
    _cursor_launch_through(lab, tmp_path, opener)
    fake = lab.fakes[ORDERED_PRIMARY]
    submit = fake.launch

    def crash(lane: Lane) -> Launched:
        submit(lane)
        raise _Crash("worker died after the receipt was written")

    fake.launch = crash  # type: ignore[method-assign]
    lab.silent.add((0, 1))
    with pytest.raises(_Crash):
        lab.tick()
    assert lab.run.rows(
        "SELECT state, launch_called_at IS NOT NULL, agent_id FROM qa_lanes WHERE job_id = ?", job_id
    ) == [("launching", 1, None)]
    fake.launch = submit  # type: ignore[method-assign]
    lab.worker = lab.new_worker()
    lab.tick()

    assert lab.run.rows("SELECT runner, state, agent_id FROM qa_lanes WHERE job_id = ?", job_id) == [
        (ORDERED_PRIMARY, "running", "bc-ok-1")
    ]
    assert opener.posts == 1
    assert lab.fakes[ORDERED_BACKUP].launched == []
    assert _assignment_events(lab, job_id, "qa-runner-moved") == []


@pytest.mark.parametrize("_qa_runner_backend", ["fake"], indirect=True)
def test_ordered_launch_cursor_503_is_attributed_as_an_outage_move(tmp_path: Path) -> None:
    lab = _ordered_lab(tmp_path)
    job_id = lab.enqueue(ids=1, runner=ORDERED_PRIMARY)
    opener = _LostReplyOpener(lab.fakes[ORDERED_PRIMARY], "503")
    _cursor_launch_through(lab, tmp_path, opener)
    lab.tick(3)

    assert opener.posts == 1
    assert len(lab.fakes[ORDERED_BACKUP].launched) == 1
    assert lab.header()["result"] == "PASS"
    assert _assignment_events(lab, job_id, "qa-runner-moved") == [_ordered_move("launch-outage")]
    _assert_no_private_detail(lab)


class _RefusingCursorOpener:
    def __init__(self, refusal: str) -> None:
        self.refusal, self.requests = refusal, []

    def open(self, req: urllib.request.Request, timeout: float | None = None) -> Any:
        self.requests.append((req.get_method(), req.full_url))
        if self.refusal == "usage-limit":
            body = b'{"error":{"code":"usage_limit_exceeded","message":"quota exhausted"}}'
            raise urllib.error.HTTPError(req.full_url, 400, "Bad Request", {}, io.BytesIO(body))  # type: ignore[arg-type]
        raise urllib.error.URLError(ConnectionRefusedError(errno.ECONNREFUSED, "Connection refused"))


@pytest.mark.parametrize("_qa_runner_backend", ["fake"], indirect=True)
@pytest.mark.parametrize("cancel", [False, True], ids=["finish", "cancel"])
@pytest.mark.parametrize("refusal", ["usage-limit", "conn-refused"])
def test_definite_cursor_refusal_falls_back_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, refusal: str, cancel: bool
) -> None:
    lab = _ordered_lab(tmp_path)
    job_id = lab.enqueue(ids=1, runner=ORDERED_PRIMARY, assignment=WEIGHTED)
    opener = _RefusingCursorOpener(refusal)
    _cursor_launch_through(lab, tmp_path, opener)
    with lab.run.queue.connect() as connection:
        connection.execute(
            "INSERT INTO qa_runner_failures (repo, runner, failures, last_error) VALUES (?, ?, 1, 'RunnerOutage')",
            (REPO.lower(), ORDERED_BACKUP),
        )
    settled: list[tuple[str, str]] = []
    for name in ("_runner_failed", "_runner_recovered"):
        real = getattr(qa_cloud, name)

        def record(connection: Any, repo: str, runner: str, *args: Any, _real: Any = real, _name: str = name,
                   **kwargs: Any) -> None:
            settled.append((_name, runner))
            _real(connection, repo, runner, *args, **kwargs)

        monkeypatch.setattr(qa_cloud, name, record)
    reason = "launch-usage-limit" if refusal == "usage-limit" else "launch-outage"
    failed = [("_runner_failed", ORDERED_PRIMARY)] if refusal == "conn-refused" else []
    if cancel:
        lab.silent.add((0, 1))
        lab.tick()
        assert lab.run.rows("SELECT runner, state FROM qa_lanes WHERE job_id = ?", job_id) == [
            (ORDERED_BACKUP, "running")
        ]
        with lab.run.queue.connect() as connection:
            connection.execute("UPDATE jobs SET state = 'cancelled' WHERE id = ?", (job_id,))
    lab.tick(4)

    assert [(method, url.endswith("/v1/agents")) for method, url in opener.requests] == [("POST", True)]
    assert len(lab.fakes[ORDERED_BACKUP].launched) == 1
    assert _assignment_events(lab, job_id, "qa-runner-moved") == [{
        "assigned": ORDERED_PRIMARY, "from": ORDERED_PRIMARY, "to": ORDERED_BACKUP, "reason": reason, "stage": "launch",
    }]
    assert lab.fakes[ORDERED_PRIMARY].stopped == []
    if cancel:
        assert lab.fakes[ORDERED_BACKUP].stopped == [f"{ORDERED_BACKUP}-1"]
        assert lab.run.rows("SELECT runner, state FROM qa_lanes WHERE job_id = ?", job_id) == [
            (ORDERED_BACKUP, "cancelled")
        ]
        assert lab.posted == {}
        assert settled == failed
    else:
        comment = lab.only_comment()
        assert lab.header()["result"] == "PASS" and lab.header()["runner"] == ORDERED_BACKUP
        assert f"Runner: assigned {ORDERED_PRIMARY}, accepted {ORDERED_BACKUP} (moved: {reason})" in comment
        assert len([key for key in lab.storage.fetched if key.endswith(BUNDLE_NAME)]) == 1
        assert settled == [*failed, ("_runner_recovered", ORDERED_BACKUP)]
        assert lab.run.rows("SELECT runner, failures, last_error FROM qa_runner_failures") == (
            [(ORDERED_PRIMARY, 1, "RunnerOutage")] if refusal == "conn-refused" else []
        )
    _assert_no_private_detail(lab)


@pytest.mark.parametrize("_qa_runner_backend", ["fake"], indirect=True)
@pytest.mark.parametrize("gate", ["report", "block"])
@pytest.mark.parametrize("case", ["lost-after-201", "missing-agent-url", "invalid-json", "receipt-write-failed"])
def test_unresolved_cursor_launch_never_starts_backup_or_passes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, gate: str, case: str
) -> None:
    lab = Lab(tmp_path, lanes=1, runners=(ORDERED_PRIMARY, ORDERED_BACKUP), gate=gate)
    job_id = lab.enqueue(ids=1, runner=ORDERED_PRIMARY)
    fake = lab.fakes[ORDERED_PRIMARY]
    cursor_work = tmp_path / "cursor-work"
    cursor = CursorCloudRunner(
        CursorCloudConfig(work_root=cursor_work), environ={DEFAULT_KEY_ENV: "test-cursor-key"}
    )
    posts = 0

    class _UnresolvedOpener:
        def open(self, req: urllib.request.Request, timeout: float | None = None) -> Any:
            nonlocal posts
            assert req.get_method() == "POST" and req.full_url.endswith("/v1/agents")
            posts += 1
            fake.agents["bc-created"] = "running"
            if case == "lost-after-201":
                response = io.BytesIO()
                response.status = 201  # type: ignore[attr-defined]

                def read(_size: int = -1) -> bytes:
                    raise TimeoutError("timed out")

                response.read = read  # type: ignore[method-assign]
                return response
            bodies = {
                "missing-agent-url": b'{"agent":{"id":"bc-created"}}',
                "invalid-json": b"<html>bad gateway</html>",
                "receipt-write-failed": b'{"agent":{"id":"bc-created","url":"https://cursor.com/agents/bc-created"}}',
            }
            response = io.BytesIO(bodies[case])
            response.status = 201  # type: ignore[attr-defined]
            return response

    if case == "receipt-write-failed":
        real_replace = os.replace

        def fail_final_receipt_replace(src: str | os.PathLike[str], dst: str | os.PathLike[str]) -> None:
            if Path(dst).is_relative_to(cursor_work) and posts == 1:
                raise OSError(errno.ENOSPC, "disk full")
            real_replace(src, dst)

        monkeypatch.setattr(os, "replace", fail_final_receipt_replace)

    cursor._opener = _UnresolvedOpener()  # type: ignore[assignment]
    fake.launch = cursor.launch  # type: ignore[method-assign]
    lab.tick(3)

    assert posts == 1
    assert fake.agents["bc-created"] == "running"
    assert lab.fakes[ORDERED_BACKUP].launched == []
    assert lab.header()["result"] == "BLOCKED"
    assert _assignment_events(lab, job_id, "qa-runner-moved") == []
    _assert_no_private_detail(lab)


@contextlib.contextmanager
def _tls_alert_endpoint() -> Iterator[str]:
    """Loopback endpoint that answers the ClientHello with a fatal handshake_failure alert."""
    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.bind(("127.0.0.1", 0))
    server.listen(4)

    def serve() -> None:
        while True:
            try:
                peer, _ = server.accept()
            except OSError:
                return
            with peer:
                peer.recv(4096)
                peer.sendall(b"\x15\x03\x03\x00\x02\x02\x28")

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    try:
        yield f"https://127.0.0.1:{server.getsockname()[1]}"
    finally:
        server.close()
        thread.join(timeout=5)


@pytest.mark.parametrize("_qa_runner_backend", ["fake"], indirect=True)
@pytest.mark.parametrize("setup", ["refused", "tls-alert", "cert-unverified"])
def test_ordered_launch_refused_cursor_connection_is_attributed_as_an_outage_move(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, setup: str
) -> None:
    import http.client
    import ssl

    lab = _ordered_lab(tmp_path)
    job_id = lab.enqueue(ids=1, runner=ORDERED_PRIMARY)
    endpoint: contextlib.AbstractContextManager[str]
    if setup == "refused":
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as closed:
            closed.bind(("127.0.0.1", 0))
            endpoint = contextlib.nullcontext(f"http://127.0.0.1:{closed.getsockname()[1]}")
    elif setup == "tls-alert":
        endpoint = _tls_alert_endpoint()
    else:
        def unverified(self: http.client.HTTPSConnection) -> None:
            raise ssl.SSLCertVerificationError(1, "certificate verify failed: self-signed certificate")

        monkeypatch.setattr(http.client.HTTPSConnection, "connect", unverified)
        endpoint = contextlib.nullcontext("https://127.0.0.1:9")
    with endpoint as api_base:
        _run_ordered_cursor_launch(lab, tmp_path, api_base)

    assert _assignment_events(lab, job_id, "qa-runner-moved") == [_ordered_move("launch-outage")]
    assert lab.fakes[ORDERED_BACKUP].launched == []
    assert lab.run.rows("SELECT runner, state, agent_id FROM qa_lanes WHERE job_id = ?", job_id) == [
        (ORDERED_BACKUP, "gap", None)
    ]
    _assert_no_private_detail(lab)


def _run_ordered_cursor_launch(lab: Lab, tmp_path: Path, api_base: str) -> None:
    cursor = CursorCloudRunner(
        CursorCloudConfig(api_base=api_base, work_root=tmp_path / "cursor-work"),
        environ={DEFAULT_KEY_ENV: "test-cursor-key"},
    )
    lab.fakes[ORDERED_PRIMARY].launch = cursor.launch  # type: ignore[method-assign]
    lab.fakes[ORDERED_BACKUP].launch_errors.append(LaunchFailed(f"workspace refused {PRIVATE}"))
    lab.tick(3)


@pytest.mark.parametrize("_qa_runner_backend", ["fake"], indirect=True)
@pytest.mark.parametrize("lost", ["closed", "timed-out"])
def test_ordered_chain_lost_claude_helper_reply_is_not_attributed_as_a_move(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, lost: str
) -> None:
    from tests.test_qa_claude_cloud import _bot_transport, _calls, _ssh_runner

    third = "local-docker"
    lab = _ordered_lab(tmp_path / "lab")
    base = lab.run.thread.base.factory
    chained = replace(base, qa=replace(base.qa, runners=(*base.qa.runners, QaRunner(third, "playwright:latest"))))
    lab.fakes[third] = FakeRunner(third)
    lab.worker = lab.new_worker()
    lab.worker.factory = lambda repo: chained
    job_id = lab.enqueue(ids=1, runner=ORDERED_PRIMARY)
    lab.fakes[ORDERED_PRIMARY].launch_errors.append(UsageLimit(PRIVATE))
    transport, bot_state = _bot_transport(tmp_path)
    dispatch = transport.exchange
    lost_reply = (
        Exchanged(255, b"", "Connection closed") if lost == "closed"
        else Exchanged(255, b"", "timed out after 255 seconds", timed_out=True)
    )
    dropped: list[Exchanged] = []

    def _lose_the_first_launch_reply(argv: Sequence[str], *, timeout: float, input: bytes = b"") -> Exchanged:
        reply = dispatch(argv, timeout=timeout, input=input)
        if json.loads(input)["op"] == "launch" and not dropped:
            dropped.append(reply)
            return lost_reply
        return reply

    monkeypatch.setattr(transport, "exchange", _lose_the_first_launch_reply)
    lab.fakes[ORDERED_BACKUP].launch = (  # type: ignore[method-assign]
        lambda lane: _ssh_runner(tmp_path, transport, environments={"full-stack": "ccpool_full_stack"}).launch(
            replace(lane, base_ref="main", commits=())
        )
    )
    lab.tick(3)

    assert b"session_" in dropped[0].stdout
    assert _assignment_events(lab, job_id, "qa-runner-moved") == [_ordered_move("launch-usage-limit")]
    assert len([call for call in _calls(bot_state) if "-p" not in call["argv"]]) == 1
    _assert_no_private_detail(lab)


@pytest.mark.parametrize("_qa_runner_backend", ["fake"], indirect=True)
def test_ordered_launch_move_keeps_policy_readers_unchanged(tmp_path: Path) -> None:
    lab = _ordered_lab(tmp_path, shares_usage_with=BOTH)
    run_id = _ready_thread(lab)
    job_id = _qa_job_id(lab, run_id)
    lab.fakes[ORDERED_PRIMARY].launch_errors.append(UsageLimit(PRIVATE))
    refused_at = lab.run.now[0]
    lab.tick(3)
    assert _assignment_events(lab, job_id, "qa-runner-moved") == [_ordered_move("launch-usage-limit")]
    assert lab.run.rows("SELECT runner, until FROM qa_runner_backoff") == [
        (ORDERED_PRIMARY, refused_at + BACKOFF_SECONDS)
    ]
    assert lab.run.rows("SELECT * FROM qa_runner_failures") == []
    assert lab.header()["runner"] == ORDERED_BACKUP
    assert "moved" not in lab.only_comment()

    worker = lab.new_worker()
    with lab.run.queue.connect() as connection:
        now = lab.run.now[0]
        with_row = worker._spent_recipients(connection, now)
        connection.execute("SAVEPOINT probe")
        connection.execute("DELETE FROM job_events WHERE event = 'qa-runner-moved'")
        without_row = worker._spent_recipients(connection, now)
        connection.execute("ROLLBACK TO probe")
        assert with_row == without_row == frozenset()
        assert reconcile_assignments(connection).jobs == ()


@pytest.mark.parametrize("_qa_runner_backend", ["fake"], indirect=True)
def test_spent_recipients_still_counts_legacy_and_weighted_moves(tmp_path: Path) -> None:
    lab = _ordered_lab(tmp_path, shares_usage_with=BOTH)
    job_id = lab.enqueue(ids=1, runner=ORDERED_PRIMARY)
    _set_backoff(lab, ORDERED_PRIMARY)
    legacy = {"assigned": ORDERED_PRIMARY, "from": ORDERED_PRIMARY, "reason": "launch-usage-limit",
              "stage": "launch", "to": ORDERED_BACKUP}
    with lab.run.queue.connect() as connection:
        connection.execute(
            "INSERT INTO job_events (job_id, repo, ticket_id, action, recipient, event, detail, recorded_at)"
            " VALUES (?, ?, '784', 'qa', 'qa', 'qa-runner-moved', ?, ?)",
            (job_id, REPO.lower(), json.dumps(legacy), lab.run.now[0]),
        )
        assert lab.worker._spent_recipients(connection, lab.run.now[0]) == frozenset({"cursor"})
        connection.execute(
            "UPDATE job_events SET detail = ? WHERE event = 'qa-runner-moved'",
            (json.dumps(_ordered_move("launch-usage-limit")),),
        )
        assert lab.worker._spent_recipients(connection, lab.run.now[0]) == frozenset()


@pytest.mark.parametrize("_qa_runner_backend", ["fake"], indirect=True)
def test_tagged_setup_streak_pauses_only_the_project(tmp_path: Path) -> None:
    lab = Lab(tmp_path, lanes=1)
    other = "maxharris1/other"
    lab.evidence[other] = lab.evidence[REPO]
    until = _setup_streak(lab) + CIRCUIT_BACKOFF_SECONDS
    lab.enqueue(ids=1, ticket="911", repo=other)
    job = lab.enqueue(ids=1, ticket="912")
    lab.tick()
    assert [lane.repo for lane in lab.fakes["claude-cloud"].launched] == [other]
    assert lab.run.rows("SELECT * FROM qa_runner_backoff") == []
    assert lab.run.rows("SELECT repo, runner, failures, paused_until FROM qa_runner_failures") == [
        (REPO, "claude-cloud", CIRCUIT_THRESHOLD, until)
    ]
    assert len(_circuit_flags(lab)) == 1

    lab.worker = lab.new_worker()
    _poll_at(lab, until - 1)
    assert lab.run.rows("SELECT state FROM jobs WHERE id = ?", job) == [("queued",)]
    assert len(lab.launched()) == 1
    _poll_at(lab, until)
    assert [lane.repo for lane in lab.launched()] == [other, REPO]
    assert parse_comment(list(lab.posted.values())[-1][1]).as_dict()["result"] == "PASS"
    assert lab.run.rows("SELECT * FROM qa_runner_failures") == []
    assert _circuit_flags(lab) == []


@pytest.mark.parametrize("_qa_runner_backend", ["fake"], indirect=True)
def test_setup_pause_routes_only_the_affected_project_to_its_backup(tmp_path: Path) -> None:
    lab = Lab(tmp_path, lanes=1, runners=("claude-cloud", "cursor-cloud"))
    other = "maxharris1/other"
    lab.evidence[other] = lab.evidence[REPO]
    _setup_streak(lab)
    lab.worker = lab.new_worker()
    lab.enqueue(ids=1, ticket="911", repo=other)
    lab.enqueue(ids=1, ticket="912")
    lab.tick()
    assert [lane.repo for lane in lab.fakes["claude-cloud"].launched] == [other]
    assert [lane.repo for lane in lab.fakes["cursor-cloud"].launched] == [REPO]
    assert len(_circuit_flags(lab)) == 1


@pytest.mark.parametrize("_qa_runner_backend", ["fake"], indirect=True)
def test_setup_streak_with_a_sibling_timeout_pauses_the_runner(tmp_path: Path) -> None:
    lab = Lab(tmp_path, lanes=2)
    _setup_streak(lab, CIRCUIT_THRESHOLD - 1)
    job = lab.enqueue(ids=2)
    lab.silent.add((0, 1))
    lab.tick()
    _probe(lab, _setup_error())
    at = lab.run.now[0] + 300
    _poll_at(lab, at)
    assert lab.run.rows("SELECT state, setup_failure FROM qa_lanes WHERE job_id = ? ORDER BY slice", job) == [
        ("timed-out", None), ("gap", "environment-unmapped")
    ]
    assert _backoff_until(lab) == at + CIRCUIT_BACKOFF_SECONDS


@pytest.mark.parametrize("_qa_runner_backend", ["fake"], indirect=True)
def test_setup_pause_keeps_a_pending_stop_visible_without_identifiers(tmp_path: Path) -> None:
    lab = Lab(tmp_path, lanes=1)
    lab.enqueue(ids=1)
    lab.silent.add((0, 1))
    lab.tick()
    lab.run.now[0] += 300
    lab.fakes["claude-cloud"].stop_errors.extend(ConnectionError("reset") for _ in range(STOP_RETRY_BUDGET))
    lab.tick(STOP_RETRY_BUDGET)
    assert "run-784-claude-cloud" in _circuit_flags(lab)[0][2]

    _setup_streak(lab)
    [(_, _, detail, _)] = _circuit_flags(lab)
    assert "environment-unmapped" in detail and "unconfirmed stop" in detail
    assert REPO not in detail and "claude-cloud" not in detail and "784" not in detail


@pytest.mark.parametrize("_qa_runner_backend", ["fake"], indirect=True)
@pytest.mark.parametrize("case", ["tagged", "untagged-last", "outage-first"])
def test_setup_streak_scope(tmp_path: Path, case: str) -> None:
    lab = Lab(tmp_path, lanes=1)
    if case == "outage-first":
        lab.enqueue(ids=1)
        _outages(lab, 1)
        _probe(lab, _setup_error())
        at = _setup_streak(lab, CIRCUIT_THRESHOLD - 2)
    else:
        _setup_streak(lab, CIRCUIT_THRESHOLD - 1)
        lab.enqueue(ids=1)
        error = LaunchFailed("missing base private-branch")
        if case == "tagged":
            error = claude_cloud._project_setup(error, claude_cloud.ProjectSetupFailure.BASE_MISSING)
        at = _probe(lab, error)

    until = at + CIRCUIT_BACKOFF_SECONDS
    [(failures, tag, pause)] = lab.run.rows("SELECT failures, setup_failure, paused_until FROM qa_runner_failures")
    assert failures == CIRCUIT_THRESHOLD
    [(_, _, detail, _)] = _circuit_flags(lab)
    if case == "tagged":
        assert (tag, pause) == ("base-missing", until)
        assert "base-missing" in detail
        assert lab.run.rows("SELECT * FROM qa_runner_backoff") == []
    else:
        assert (tag, pause) == (None, None)
        assert _backoff_until(lab) == until
        assert "5 consecutive" in detail and "LaunchFailed" in detail


@pytest.mark.parametrize("_qa_runner_backend", ["fake"], indirect=True)
@pytest.mark.parametrize("case", ["legacy-streak", "null-streak", "legacy-lane", "null-lane", "overlap"])
def test_setup_pause_worker_overlap_and_redaction(tmp_path: Path, case: str) -> None:
    lab = Lab(tmp_path, lanes=1)
    _setup_streak(lab, CIRCUIT_THRESHOLD - 1)
    lab.enqueue(ids=1)

    def unavailable(*args: object) -> str:
        raise ConnectionError("retry report after restart")

    lab.worker.post = unavailable
    _probe(lab, _setup_error())
    assert lab.run.rows("SELECT failures FROM qa_runner_failures") == [(CIRCUIT_THRESHOLD - 1,)]
    with lab.run.queue.connect() as connection:
        if case == "legacy-streak":
            connection.execute("ALTER TABLE qa_runner_failures DROP COLUMN setup_failure")
            connection.execute("ALTER TABLE qa_runner_failures DROP COLUMN paused_until")
        elif case == "null-streak":
            connection.execute("UPDATE qa_runner_failures SET setup_failure = NULL")
        elif case == "legacy-lane":
            connection.execute("ALTER TABLE qa_lanes DROP COLUMN setup_failure")
        elif case == "null-lane":
            connection.execute("UPDATE qa_lanes SET setup_failure = NULL")

    lab.worker = lab.new_worker()
    at = lab.run.now[0]
    lab.tick()
    if case != "overlap":
        assert _backoff_until(lab) == at + CIRCUIT_BACKOFF_SECONDS
        assert lab.run.rows("SELECT setup_failure, paused_until FROM qa_runner_failures") == [(None, None)]
        return

    [(repo, runner, detail, _)] = _circuit_flags(lab)
    assert (repo, runner) == (REPO, "claude-cloud")
    assert detail == (
        "QA launches for this project are paused on this runner after repeated project setup failures "
        "(environment-unmapped). Fix the project's QA setup. A passing run clears the pause."
    )
    _set_backoff(lab, runner)
    until = _backoff_until(lab)
    assert until < lab.run.rows("SELECT paused_until FROM qa_runner_failures")[0][0]
    other = "maxharris1/other"
    lab.evidence[other] = lab.evidence[REPO]
    job = lab.enqueue(ids=1, ticket="911", repo=other)
    _poll_at(lab, until - 1)
    assert lab.run.rows("SELECT state FROM jobs WHERE id = ?", job) == [("queued",)]
    assert not lab.launched()
    _poll_at(lab, until)
    assert [lane.repo for lane in lab.launched()] == [other]


OTHER = "maxharris1/other"
AMBIGUOUS_RUNNER_ERRORS = (
    "second-account-refusal", "possible-session-refusal", "possible-session-reply", "no-reply",
    "message-text-of-environment-unmapped", "message-text-of-base-missing", "message-text-of-workspace-refused",
)


def _two_projects(tmp_path: Path, **kwargs: Any) -> Lab:
    lab = Lab(tmp_path, **kwargs)
    lab.evidence[OTHER] = lab.evidence[REPO]
    return lab


def _assert_runner_wide(lab: Lab, at: float) -> None:
    until = at + CIRCUIT_BACKOFF_SECONDS
    assert lab.run.rows("SELECT repo, failures, setup_failure, paused_until FROM qa_runner_failures") == [
        (REPO, CIRCUIT_THRESHOLD, None, None)
    ]
    assert _backoff_until(lab) == until
    [(_, _, detail, _)] = _circuit_flags(lab)
    assert f"{CIRCUIT_THRESHOLD} consecutive" in detail
    job = lab.enqueue(ids=1, ticket="911", repo=OTHER)
    lab.worker = lab.new_worker()
    _poll_at(lab, until - 1)
    assert lab.run.rows("SELECT state FROM jobs WHERE id = ?", job) == [("queued",)]
    assert [lane for lane in lab.launched() if lane.repo == OTHER] == []
    _poll_at(lab, until)
    assert [lane.repo for lane in lab.launched() if lane.repo == OTHER] == [OTHER]


def _sent_lane_then_setup_failure(lab: Lab, case: str) -> float:
    fake = lab.fakes["claude-cloud"]
    launch = fake.launch

    def second_lane_fails(lane: Lane) -> Launched:
        if lane.brief.startswith("# QA lane 2 brief"):
            raise _setup_error()
        return launch(lane)

    fake.launch = second_lane_fails
    if case == "relaunched-after-send":
        lab.broken[(0, 1)] = lambda result: result.pop("commit")
    at = lab.run.now[0]
    for n in range(CIRCUIT_THRESHOLD):
        job = lab.enqueue(ids=2, ticket=str(900 + n))
        before = len(lab.posted)
        for _ in range(10):
            at = lab.run.now[0]
            lab.tick()
            if len(lab.posted) > before:
                break
        assert parse_comment(list(lab.posted.values())[-1][1]).as_dict()["result"] == "BLOCKED"
        sent = "reported" if case == "sent-sibling" else "dropped"
        assert lab.run.rows(
            "SELECT state, agent_id IS NOT NULL, setup_failure FROM qa_lanes WHERE job_id = ? ORDER BY lane_no", job
        ) == [(sent, True, None), ("gap", False, "environment-unmapped")]
    return at


def _replayed_launch_then_setup_failure(lab: Lab) -> float:
    _setup_streak(lab, CIRCUIT_THRESHOLD - 1)
    job = lab.enqueue(ids=1)
    fake = lab.fakes["claude-cloud"]
    launch = fake.launch

    def crash_during_send(lane: Lane) -> Launched:
        raise SystemExit("worker killed")

    fake.launch = crash_during_send
    with pytest.raises(SystemExit):
        lab.tick()
    fake.launch = launch
    lab.worker = lab.new_worker()
    at = _probe(lab, _setup_error())
    assert lab.run.rows("SELECT state, agent_id, setup_failure FROM qa_lanes WHERE job_id = ?", job) == [
        ("gap", None, None)
    ]
    return at


@pytest.mark.parametrize("_qa_runner_backend", ["fake"], indirect=True)
@pytest.mark.parametrize(
    "case", [*AMBIGUOUS_RUNNER_ERRORS, "sent-sibling", "relaunched-after-send", "replayed-after-crash"]
)
def test_setup_failure_ambiguous_stays_runner_wide(tmp_path: Path, _claude_cli_assets: Path, case: str) -> None:
    lab = _two_projects(tmp_path, lanes=2 if case == "sent-sibling" else 1)
    if case == "replayed-after-crash":
        at = _replayed_launch_then_setup_failure(lab)
    elif case in AMBIGUOUS_RUNNER_ERRORS:
        (tmp_path / "runner").mkdir()
        error = _ambiguous_launch(case, tmp_path / "runner", _claude_cli_assets)
        assert claude_cloud.project_setup_failure(error) is None
        at = _setup_streak(lab, error=lambda: error)
    else:
        at = _sent_lane_then_setup_failure(lab, case)
    _assert_runner_wide(lab, at)


@pytest.mark.parametrize("_qa_runner_backend", ["fake"], indirect=True)
@pytest.mark.parametrize("last", [RunnerOutage("down"), LaunchFailed("bad image")], ids=["outage", "untagged"])
def test_mixed_setup_and_outage_streak_stays_runner_wide(tmp_path: Path, last: Exception) -> None:
    lab = _two_projects(tmp_path, lanes=1)
    _setup_streak(lab, CIRCUIT_THRESHOLD - 1)
    assert lab.run.rows("SELECT setup_failure FROM qa_runner_failures") == [("environment-unmapped",)]
    lab.enqueue(ids=1)
    at = _probe(lab, last)
    _assert_runner_wide(lab, at)


@pytest.mark.parametrize("_qa_runner_backend", ["fake"], indirect=True)
def test_legacy_failure_row_without_setup_column_stays_runner_wide(tmp_path: Path) -> None:
    lab = _two_projects(tmp_path, lanes=1)
    with lab.run.queue.connect() as connection:
        connection.execute("ALTER TABLE qa_runner_failures DROP COLUMN setup_failure")
        connection.execute("ALTER TABLE qa_runner_failures DROP COLUMN paused_until")
        connection.execute("ALTER TABLE qa_lanes DROP COLUMN setup_failure")
        connection.execute(
            "INSERT INTO qa_runner_failures (repo, runner, failures, last_error) VALUES (?, 'claude-cloud', ?, ?)",
            (REPO, CIRCUIT_THRESHOLD - 1, "LaunchFailed"),
        )
    lab.worker = lab.new_worker()
    lab.enqueue(ids=1)
    at = _probe(lab, _setup_error())
    assert lab.run.rows("SELECT setup_failure FROM qa_lanes") == [("environment-unmapped",)]
    _assert_runner_wide(lab, at)


@pytest.mark.parametrize("_qa_runner_backend", ["fake"], indirect=True)
def test_usage_limit_and_outage_backoff_unchanged(tmp_path: Path) -> None:
    lab = _two_projects(tmp_path, lanes=1, shares_usage_with={"claude-cloud": "claude"})
    _setup_streak(lab)
    [project_pause] = lab.run.rows("SELECT repo, failures, setup_failure, paused_until FROM qa_runner_failures")
    job = lab.enqueue(ids=1, ticket="911", repo=OTHER)

    at = _probe(lab, UsageLimit("at limit"))
    assert _backoff_until(lab) == at + BACKOFF_SECONDS
    assert lab.worker._usage_limited_until == {"claude": at + BACKOFF_SECONDS}
    assert lab.run.rows("SELECT state, attempt FROM jobs WHERE id = ?", job) == [("queued", 1)]
    assert lab.run.rows("SELECT event, detail FROM job_events WHERE job_id = ? AND event = 'qa-requeued'", job) == [
        ("qa-requeued", "claude-cloud:UsageLimit")
    ]
    assert lab.run.rows("SELECT repo, failures, setup_failure, paused_until FROM qa_runner_failures") == [
        project_pause
    ]

    at = _probe(lab, RunnerOutage("down"))
    assert _backoff_until(lab) == at + BACKOFF_SECONDS
    assert sorted(lab.run.rows("SELECT repo, failures, setup_failure, paused_until FROM qa_runner_failures")) == [
        project_pause, (OTHER, 1, None, None)
    ]


@pytest.mark.parametrize("_qa_runner_backend", ["fake"], indirect=True)
def test_setup_failure_makes_no_extra_launch_or_retry(tmp_path: Path, _claude_cli_assets: Path) -> None:
    lab = Lab(tmp_path, lanes=1)
    fake = lab.fakes["claude-cloud"]
    launch = fake.launch
    calls: list[str] = []

    def counted(lane: Lane) -> Launched:
        calls.append(lane.lane_id)
        return launch(lane)

    fake.launch = counted
    (tmp_path / "runner").mkdir()
    no_reply = _ambiguous_launch("no-reply", tmp_path / "runner", _claude_cli_assets)

    _setup_streak(lab)
    [(paused_until,)] = lab.run.rows("SELECT paused_until FROM qa_runner_failures")
    job = lab.enqueue(ids=1, ticket="920")
    _poll_at(lab, paused_until - 1)
    assert lab.run.rows("SELECT state FROM jobs WHERE id = ?", job) == [("queued",)]
    assert len(calls) == CIRCUIT_THRESHOLD
    fake.launch_errors.append(no_reply)
    _poll_at(lab, paused_until)
    assert len(calls) == CIRCUIT_THRESHOLD + 1
    lab.run.now[0] += 30
    for n in range(CIRCUIT_THRESHOLD - 1):
        lab.enqueue(ids=1, ticket=str(930 + n))
        _probe(lab, no_reply)

    jobs = 2 * CIRCUIT_THRESHOLD
    assert len(calls) == len(set(calls)) == jobs
    assert len(lab.posted) == jobs
    assert lab.run.rows("SELECT state, attempt, COUNT(*) FROM jobs GROUP BY state, attempt") == [("done", 1, jobs)]
    assert lab.run.rows("SELECT COUNT(*) FROM qa_lanes WHERE attempt = 2") == [(0,)]
    assert fake.stopped == []
    assert lab.run.rows(
        "SELECT event FROM job_events WHERE event IN ('qa-requeued', 'qa-no-retry')"
    ) == []


def test_a_failing_run_resets_the_runner_failure_count(tmp_path: Path) -> None:
    lab = Lab(tmp_path, lanes=1)
    lab.enqueue(ids=2)
    _outages(lab, 4)
    lab.head_outcome["qa-1"] = "failed"
    _probe(lab)
    lab.tick(3)
    assert lab.header()["result"] == "FAIL"
    assert lab.run.rows("SELECT * FROM qa_runner_failures") == []

    lab.enqueue(ids=2, ticket="785")
    _outages(lab, 4)
    assert _circuit_flags(lab) == []


def test_runner_failures_are_counted_per_repo(tmp_path: Path) -> None:
    lab = Lab(tmp_path, lanes=1)
    lab.evidence["maxharris1/other"] = lab.evidence[REPO]
    first = lab.enqueue(ids=2)
    _outages(lab, 4)
    lab.run.queue.cancel(first, "probe the other repo")
    lab.enqueue(ids=2, ticket="785", repo="maxharris1/other")
    _outages(lab, 4)

    assert lab.run.rows("SELECT repo, failures FROM qa_runner_failures ORDER BY repo") == [
        (REPO, 4), ("maxharris1/other", 4)
    ]
    assert _circuit_flags(lab) == []


def test_failures_while_the_runner_circuit_is_open_update_one_attention_row(tmp_path: Path) -> None:
    lab = Lab(tmp_path, lanes=1)
    lab.enqueue(ids=2)
    fake = lab.fakes["claude-cloud"]
    launch = fake.launch
    called_at: list[float] = []

    def timed_launch(lane):
        called_at.append(lab.run.now[0])
        return launch(lane)

    fake.launch = timed_launch
    opened = _outages(lab, 5)
    [(_, _, _, raised_at)] = _circuit_flags(lab)
    while lab.run.now[0] < opened + CIRCUIT_BACKOFF_SECONDS:
        lab.tick()
    assert called_at[-1] == opened

    at = _outages(lab, 1)
    assert called_at[-1] == at == opened + CIRCUIT_BACKOFF_SECONDS
    [(_, _, detail, still_raised_at)] = _circuit_flags(lab)
    assert still_raised_at == raised_at and "6 consecutive" in detail
    assert _backoff_until(lab) == at + CIRCUIT_BACKOFF_SECONDS


def test_a_passing_probe_closes_the_runner_circuit(tmp_path: Path) -> None:
    lab = Lab(tmp_path, lanes=1)
    lab.enqueue(ids=2)
    _outages(lab, 5)
    assert len(_circuit_flags(lab)) == 1

    _probe(lab)
    assert lab.header()["result"] == "PASS"
    assert _circuit_flags(lab) == []
    assert lab.run.rows("SELECT * FROM qa_runner_failures") == []

    lab.enqueue(ids=2, ticket="785")
    at = _outages(lab, 4)
    assert _circuit_flags(lab) == []
    assert _backoff_until(lab) == at + BACKOFF_SECONDS


def test_failover_skips_a_fallback_runner_whose_circuit_is_open(tmp_path: Path) -> None:
    lab = Lab(tmp_path, lanes=1, runners=("claude-cloud", "cursor-cloud"), gate="block")
    _ready_thread(lab)
    fallback = lab.fakes["cursor-cloud"]
    launch = fallback.launch
    called_at: list[float] = []

    def timed_launch(lane):
        called_at.append(lab.run.now[0])
        return launch(lane)

    fallback.launch = timed_launch

    def primary_at_limit() -> None:
        lab.fakes["claude-cloud"].launch_errors.append(UsageLimit("at limit"))
        until = lab.run.rows("SELECT until FROM qa_runner_backoff WHERE runner = 'claude-cloud'")
        lab.run.now[0] = max(lab.run.now[0], until[0][0] if until else 0)
        lab.tick()

    for _ in range(5):
        fallback.launch_errors.append(RunnerOutage("down"))
        primary_at_limit()
    opened = called_at[-1]
    assert len(called_at) == 5 and "5 consecutive" in _circuit_flags(lab)[0][2]

    primary_at_limit()
    assert lab.run.now[0] - 30 == opened + BACKOFF_SECONDS
    assert called_at[-1] == opened
    assert "5 consecutive" in _circuit_flags(lab)[0][2]


def _cancel_by_new_head(lab: Lab) -> None:
    lab.run.thread.head = HEAD_B
    lab.run.poll()


def test_cancel_pending_bundle_does_not_report_or_relaunch(tmp_path: Path) -> None:
    lab = Lab(tmp_path, lanes=1, gate="block")
    _ready_thread(lab)
    lab.unbundled.add((0, 1))
    lab.tick(2)
    assert [row[3] for row in lab.lanes()] == ["running"]
    _cancel_by_new_head(lab)
    lab.tick()

    assert [row[3] for row in lab.lanes()] == ["cancelled"]
    assert lab.fakes["claude-cloud"].stopped == [lab.agent_id(1)]
    assert not lab.posted


def test_cancel_keeps_a_lane_open_until_its_stop_succeeds(tmp_path: Path) -> None:
    lab = Lab(tmp_path, lanes=1, gate="block")
    _ready_thread(lab)
    lab.silent.add((0, 1))
    lab.tick(2)
    _cancel_by_new_head(lab)
    lab.fakes["claude-cloud"].stop_errors.append(ConnectionError("reset"))
    lab.tick()

    assert [row[3] for row in lab.lanes()] == ["running"]
    assert lab.run.rows("SELECT state FROM jobs WHERE action = 'qa' AND head = ?", HEAD_A) == [("failed",)]

    lab.tick()
    assert [row[3] for row in lab.lanes()] == ["cancelled"]
    assert lab.fakes["claude-cloud"].stopped == [lab.agent_id(1)]
    assert lab.fakes["claude-cloud"].agents == {lab.agent_id(1): "ended"}


def _cursor_lab(tmp_path: Path, api: CursorApiFake) -> Lab:
    lab = Lab(tmp_path, lanes=2, runners=("cursor-cloud",), gate="block")
    lab.fakes["cursor-cloud"] = CursorCloudRunner(
        CursorCloudConfig(api_base=api.base_url, work_root=tmp_path / "cursor-work"),
        environ={DEFAULT_KEY_ENV: "test-cursor-key"},
    )
    lab.worker = lab.new_worker()
    return lab


def _lane_agent(lab: Lab, slice_: int) -> str:
    return lab.run.rows("SELECT agent_id FROM qa_lanes WHERE slice = ?", slice_)[0][0]


def test_a_deleted_cursor_agent_closes_its_lane_and_the_sibling_reports(tmp_path: Path) -> None:
    with CursorApiFake() as api:
        lab = _cursor_lab(tmp_path, api)
        _ready_thread(lab)
        lab.silent.update({(0, 1), (1, 1)})
        lab.tick(2)
        assert [row[3] for row in lab.lanes()] == ["running", "running"]
        api.delete_agent(_lane_agent(lab, 0))
        lab.silent.discard((1, 1))
        lab.tick()

        assert [row[3:5] for row in lab.lanes()] == [("gap", "ended-without-result"), ("reported", None)]


def test_cancel_closes_a_lane_whose_cursor_agent_is_gone(tmp_path: Path) -> None:
    with CursorApiFake() as api:
        lab = _cursor_lab(tmp_path, api)
        _ready_thread(lab)
        lab.silent.update({(0, 1), (1, 1)})
        lab.tick(2)
        api.delete_agent(_lane_agent(lab, 0))
        _cancel_by_new_head(lab)
        lab.tick()

        assert [row[3] for row in lab.lanes()] == ["cancelled", "cancelled"]
        assert api.cancel_statuses == [200]


def test_cancel_stops_an_agent_launched_before_a_crash_saved_its_id(tmp_path: Path) -> None:
    lab = Lab(tmp_path, lanes=1, gate="block")
    _ready_thread(lab)
    fake = lab.fakes["claude-cloud"]
    launch = fake.launch

    def launch_then_crash(lane):
        launch(lane)
        raise SystemExit("worker killed")

    fake.launch = launch_then_crash
    with pytest.raises(SystemExit):
        lab.tick()
    fake.launch = launch
    assert [(row[3], row[1]) for row in lab.lanes()] == [("launching", "head")]

    _cancel_by_new_head(lab)
    lab.worker = lab.new_worker()
    lab.tick()

    assert [row[3] for row in lab.lanes()] == ["cancelled"]
    assert fake.stopped == [lab.agent_id(1)]
    assert len(fake.launched) == 1


def test_cancel_by_merge_only_ready_stops_old_lane_and_launches_new_head(tmp_path: Path) -> None:
    lab = Lab(tmp_path, lanes=1, gate="block")
    old_run = _ready_thread(lab)
    lab.silent.add((0, 1))
    lab.tick(2)
    assert [row[3] for row in lab.lanes()] == ["running"]

    lab.run.post("r2", ready(HEAD_B, "2/3"), head=HEAD_B)
    lab.run.poll()
    lab.tick()

    [(new_run,)] = lab.run.rows("SELECT run_id FROM qa_runs WHERE head = ?", HEAD_B)
    assert lab.run.rows("SELECT state FROM qa_lanes WHERE run_id = ?", old_run) == [("cancelled",)]
    assert lab.run.rows("SELECT state FROM qa_lanes WHERE run_id = ?", new_run) == [("running",)]
    assert lab.fakes["claude-cloud"].stopped == [lab.agent_id(1)]
    assert lab.run.rows("SELECT state FROM jobs WHERE action = 'qa' AND head = ?", HEAD_A) == [("failed",)]
    assert lab.run.rows("SELECT state FROM jobs WHERE action = 'qa' AND head = ?", HEAD_B) == [("running",)]


def test_a_restarted_worker_adopts_an_agent_launched_before_a_crash_saved_its_id(tmp_path: Path) -> None:
    lab = Lab(tmp_path, lanes=1)
    lab.enqueue(ids=2)
    fake = lab.fakes["claude-cloud"]
    launch = fake.launch

    def launch_then_crash(lane):
        launch(lane)
        raise SystemExit("worker killed")

    fake.launch = launch_then_crash
    with pytest.raises(SystemExit):
        lab.tick()
    fake.launch = launch
    lab.silent.add((0, 1))
    lab.worker = lab.new_worker()
    lab.tick()

    assert lab.run.rows("SELECT state, agent_id FROM qa_lanes") == [("running", lab.agent_id(1))]
    assert len(fake.launched) == 1

    lab.silent.clear()
    lab.tick()
    assert lab.header()["result"] == "PASS"
    assert len(fake.launched) == 1


SHARED = {"claude-cloud": "claude"}


def _build(lab: Lab, recipient: str = "claude") -> str:
    return lab.run.queue.enqueue(
        JobRequest(repo=REPO, ticket_id="9", action="build", recipient=recipient, source_comment_id="go-9",
                   timeout_seconds=3600),
        dedupe_key=f"build:9:{recipient}",
    ).id


def _pause(lab: Lab, recipient: str, seconds: int) -> lane_limit.LaneLimit:
    now = lab.run.now[0]
    with lab.run.queue.connect() as connection:
        limit = lane_limit.record(connection, job_id=_build(lab, recipient), harness=recipient,
                                  bot=f"{recipient}-bot", account=f"{recipient}-default",
                                  limit=lane_limit.UsageLimit(int(now) + seconds), now=now)
    assert limit is not None
    return limit


def _paused_pair(lab: Lab) -> tuple[str, str, lane_limit.LaneLimit]:
    held = lab.enqueue(ids=2, ticket="1", runner="claude-cloud")
    free = lab.enqueue(ids=2, ticket="2", runner="cursor-cloud")
    limit = _pause(lab, "claude", 3600)
    lab.silent.add((0, 1))
    lab.tick(3)
    return held, free, limit


def test_paused_recipient_holds_its_sharing_runner_and_not_another(tmp_path: Path) -> None:
    lab = Lab(tmp_path, lanes=1, runners=("claude-cloud", "cursor-cloud"), shares_usage_with=SHARED)
    held, free, limit = _paused_pair(lab)

    last_tick = lab.run.now[0] - 30
    assert lab.run.rows("SELECT state, last_activity_at FROM jobs WHERE id = ?", held) == [("queued", last_tick)]
    assert lab.run.rows("SELECT event, detail FROM job_events WHERE job_id = ?", held) == [
        ("qa-yielded", f"claude: {lane_limit.label(limit)}")
    ]
    assert lab.run.rows("SELECT state FROM jobs WHERE id = ?", free) == [("running",)]
    assert lab.fakes["claude-cloud"].launched == []
    assert len(lab.fakes["cursor-cloud"].launched) == 1


def test_waiting_job_is_claimed_when_the_pause_ends(tmp_path: Path) -> None:
    lab = Lab(tmp_path, lanes=1, runners=("claude-cloud", "cursor-cloud"), shares_usage_with=SHARED)
    held, _, limit = _paused_pair(lab)
    lab.run.now[0] = limit.until + 1
    lab.tick()

    assert lab.run.rows("SELECT state FROM jobs WHERE id = ?", held) == [("running",)]
    assert len(lab.fakes["claude-cloud"].launched) == 1


def test_paused_recipient_grants_no_extra_lane(tmp_path: Path) -> None:
    lab = Lab(tmp_path, lanes=3, shares_usage_with=SHARED)
    lab.enqueue(ids=5)
    lab.silent.add((0, 1))
    fake = lab.fakes["claude-cloud"]
    launch = fake.launch
    paused: list[lane_limit.LaneLimit] = []

    def launch_then_pause(lane):
        launched = launch(lane)
        paused.append(_pause(lab, "claude", 90))
        return launched

    fake.launch = launch_then_pause
    lab.tick()
    fake.launch = launch
    assert len(lab.fakes["claude-cloud"].launched) == 1

    limit = paused[0]
    lab.tick(2)
    assert len(lab.fakes["claude-cloud"].launched) == 1
    assert [row[3] for row in lab.lanes()] == ["running"]

    lab.run.now[0] = limit.until
    lab.tick(2)
    assert len(lab.fakes["claude-cloud"].launched) == 3


def test_sharing_runner_usage_limit_requeues_behind_recipient_builds(tmp_path: Path) -> None:
    lab = Lab(tmp_path, lanes=1, shares_usage_with=SHARED)
    job = lab.enqueue(ids=2)
    lab.fakes["claude-cloud"].launch_errors.append(UsageLimit("at limit"))
    lab.tick()
    assert lab.run.rows("SELECT state, attempt FROM jobs WHERE id = ?", job) == [("queued", 1)]

    build = _build(lab)
    while lab.run.now[0] < 1400:
        lab.tick()
    lab.run.dispatcher.reconcile_jobs()
    assert lab.run.rows("SELECT state, attempt FROM jobs WHERE id = ?", job) == [("queued", 1)]
    assert lab.run.rows("SELECT detail FROM job_events WHERE job_id = ? AND event = 'qa-yielded'", job) == [
        ("behind queued claude jobs",)
    ]
    assert lab.fakes["claude-cloud"].launched == []

    claimed = lab.run.queue.claim("claude")
    assert claimed is not None and claimed.id == build
    lab.tick()
    assert lab.run.rows("SELECT state, attempt FROM jobs WHERE id = ?", job) == [("done", 1)]
    assert len(lab.fakes["claude-cloud"].launched) == 1


@pytest.mark.parametrize(
    ("shares", "moved"),
    [
        ({"claude-cloud": "claude", "cursor-cloud": "claude"}, False),
        ({"claude-cloud": "claude", "cursor-cloud": "cursor"}, True),
    ],
)
def test_usage_limit_falls_back_only_to_another_account(
    tmp_path: Path, shares: dict[str, str], moved: bool
) -> None:
    lab = Lab(tmp_path, lanes=1, runners=("claude-cloud", "cursor-cloud"), shares_usage_with=shares)
    job = lab.enqueue(ids=2)
    lab.fakes["claude-cloud"].launch_errors.append(UsageLimit("at limit"))
    lab.tick()

    assert len(lab.fakes["cursor-cloud"].launched) == int(moved)
    assert lab.run.rows("SELECT state, attempt FROM jobs WHERE id = ?", job) == [("done" if moved else "queued", 1)]


BOTH = {"claude-cloud": "claude", "cursor-cloud": "cursor"}


@pytest.mark.parametrize("restart", [False, True], ids=["queue", "queue-restart"])
def test_usage_limit_before_a_failed_fallback_still_waits_behind_recipient_builds(
    tmp_path: Path, restart: bool
) -> None:
    lab = Lab(tmp_path, lanes=1, runners=("claude-cloud", "cursor-cloud"), shares_usage_with=BOTH)
    job = lab.enqueue(ids=2)
    lab.fakes["claude-cloud"].launch_errors.append(UsageLimit("at limit"))
    lab.fakes["cursor-cloud"].launch_errors.append(RunnerOutage("down"))
    lab.tick()
    assert lab.run.rows("SELECT event FROM job_events WHERE job_id = ? ORDER BY id", job) == [
        ("qa-runner-moved",), ("qa-requeued",), ("qa-unserved",)
    ]
    assert _assignment_events(lab, job, "qa-runner-moved") == [_ordered_move(
        "launch-usage-limit", assigned="claude-cloud", source="claude-cloud", to="cursor-cloud"
    )]
    assert lab.run.rows("SELECT detail FROM job_events WHERE job_id = ? AND event = 'qa-requeued'", job) == [
        ("claude-cloud:UsageLimit,cursor-cloud:RunnerOutage",)
    ]
    assert _assignment_events(lab, job, "qa-unserved")[0]["reasons"] == {
        "claude-cloud": "launch-usage-limit", "cursor-cloud": "launch-outage"
    }

    build = _build(lab)
    lab.run.now[0] = 1301
    if restart:
        lab.worker = lab.new_worker()
    lab.tick()
    assert lab.run.rows("SELECT state, attempt FROM jobs WHERE id = ?", job) == [("queued", 1)]
    assert lab.run.rows("SELECT detail FROM job_events WHERE job_id = ? AND event = 'qa-yielded'", job) == [
        ("behind queued claude jobs",)
    ]
    assert lab.launched() == []

    claimed = lab.run.queue.claim("claude")
    assert claimed is not None and claimed.id == build
    lab.tick()
    assert lab.run.rows("SELECT state, attempt FROM jobs WHERE id = ?", job) == [("done", 1)]
    assert len(lab.fakes["claude-cloud"].launched) == 1


@pytest.mark.parametrize("error", [RunnerOutage("down"), UsageLimit("at limit")], ids=["outage", "usage-limit"])
def test_a_runner_whose_account_is_paused_is_not_a_fallback(tmp_path: Path, error: Exception) -> None:
    lab = Lab(tmp_path, lanes=1, runners=("claude-cloud", "cursor-cloud"), shares_usage_with=BOTH)
    job = lab.enqueue(ids=2)
    limit = _pause(lab, "cursor", 3600)
    lab.fakes["claude-cloud"].launch_errors.append(error)
    lab.tick()

    assert lab.launched() == []
    assert lab.run.rows("SELECT state, attempt FROM jobs WHERE id = ?", job) == [("queued", 1)]
    assert lab.run.rows("SELECT detail FROM job_events WHERE job_id = ? AND event = 'qa-requeued'", job) == [
        (f"claude-cloud:{type(error).__name__}",)
    ]
    decision, = _assignment_events(lab, job, "qa-unserved")
    assert decision["reasons"]["cursor-cloud"] == "paused"
    assert decision["gates"]["cursor-cloud"] == {"scope": "account", "until": limit.until}


@pytest.mark.parametrize(
    ("setup", "result"),
    [
        (lambda lab: lab.head_outcome.update({"qa-2": "failed"}), "FAIL"),
        (lambda lab: lab.broken.update({(0, 1): lambda result: result.pop("commit")}), "PASS"),
    ],
    ids=["base-check", "retry"],
)
def test_paused_account_launches_no_new_lane_until_the_pause_ends(
    tmp_path: Path, setup: Callable, result: str
) -> None:
    lab = Lab(tmp_path, lanes=1, shares_usage_with=SHARED)
    job = lab.enqueue(ids=2)
    setup(lab)
    lab.silent.add((0, 1))
    lab.tick()
    assert len(lab.fakes["claude-cloud"].launched) == 1

    limit = _pause(lab, "claude", 3600)
    lab.silent.clear()
    lab.tick(3)
    assert len(lab.fakes["claude-cloud"].launched) == 1
    assert lab.run.rows("SELECT state FROM jobs WHERE id = ?", job) == [("running",)]
    assert lab.posted == {}

    lab.run.now[0] = limit.until
    lab.tick()
    assert len(lab.fakes["claude-cloud"].launched) == 2
    assert lab.run.rows("SELECT state FROM jobs WHERE id = ?", job) == [("done",)]
    assert lab.header()["result"] == result


class _Crash(BaseException):
    pass


OWED_ORDERS = [
    pytest.param(("claude-cloud", "cursor-cloud"), RunnerOutage("down"), "cursor", id="fallback-limited"),
    pytest.param(("cursor-cloud", "claude-cloud"), RunnerOutage("down"), "claude", id="reversed-fallback-limited"),
    pytest.param(("claude-cloud", "cursor-cloud"), UsageLimit("at limit"), "cursor", id="both-limited"),
]


@pytest.mark.parametrize("restart", [False, True], ids=["queue", "queue-restart"])
@pytest.mark.parametrize(("order", "first_error", "owed"), OWED_ORDERS)
def test_a_limited_fallback_is_not_launched_until_its_recipient_jobs_are_claimed(
    tmp_path: Path, order: tuple[str, str], first_error: Exception, owed: str, restart: bool
) -> None:
    original, fallback = order
    lab = Lab(tmp_path, lanes=1, runners=order, shares_usage_with=BOTH)
    job = lab.enqueue(ids=2, runner=original)
    lab.fakes[original].launch_errors.append(first_error)
    lab.fakes[fallback].launch_errors.append(UsageLimit("at limit"))
    lab.tick()
    assert lab.run.rows("SELECT state, attempt FROM jobs WHERE id = ?", job) == [("queued", 1)]

    build = _build(lab, owed)
    lab.run.now[0] = 1301
    if restart:
        lab.worker = lab.new_worker()
    lab.fakes[original].launch_errors.append(RunnerOutage("down"))
    lab.tick()
    assert lab.launched() == []
    assert lab.run.rows("SELECT state, attempt FROM jobs WHERE id = ?", job) == [("queued", 1)]
    assert lab.run.rows("SELECT state FROM jobs WHERE id = ?", build) == [("queued",)]

    lab.run.now[0] = 1700
    if restart:
        lab.worker = lab.new_worker()
    lab.fakes[original].launch_errors.append(RunnerOutage("down"))
    lab.tick()
    assert lab.launched() == []
    assert lab.run.rows("SELECT state, attempt FROM jobs WHERE id = ?", job) == [("queued", 1)]

    claimed = lab.run.queue.claim(owed)
    assert claimed is not None and claimed.id == build
    lab.run.now[0] = 2100
    lab.fakes[original].launch_errors.append(RunnerOutage("down"))
    lab.tick()
    assert lab.run.rows("SELECT state, attempt FROM jobs WHERE id = ?", job) == [("done", 1)]
    assert len(lab.fakes[fallback].launched) == 1
    assert lab.fakes[original].launched == []


def test_a_lane_moved_to_a_limited_fallback_before_a_crash_waits_after_restart(tmp_path: Path) -> None:
    lab = Lab(tmp_path, lanes=1, runners=("claude-cloud", "cursor-cloud"), shares_usage_with=BOTH)
    job = lab.enqueue(ids=2)
    lab.fakes["claude-cloud"].launch_errors.append(RunnerOutage("down"))
    lab.fakes["cursor-cloud"].launch_errors.append(UsageLimit("at limit"))
    lab.tick()

    lab.run.now[0] = 1301
    lab.fakes["claude-cloud"].launch_errors.append(RunnerOutage("down"))
    lab.fakes["cursor-cloud"].launch_errors.append(_Crash())
    with pytest.raises(_Crash):
        lab.worker.tick()
    assert [row[5] for row in lab.lanes()] == ["cursor-cloud"]

    build = _build(lab, "cursor")
    lab.worker = lab.new_worker()
    lab.tick(2)
    assert lab.launched() == []
    assert lab.run.rows("SELECT state FROM jobs WHERE id = ?", job) == [("running",)]

    claimed = lab.run.queue.claim("cursor")
    assert claimed is not None and claimed.id == build
    lab.tick()
    assert lab.run.rows("SELECT state, attempt FROM jobs WHERE id = ?", job) == [("done", 1)]
    assert len(lab.fakes["cursor-cloud"].launched) == 1


def test_a_launch_records_exactly_the_pack_keys_it_signed(tmp_path: Path) -> None:
    lab = Lab(tmp_path, lanes=3)
    lab.enqueue(ids=3, packs={"qa-1": "demo", "qa-2": "other", "qa-3": None})
    lab.tick(4)

    recorded = dict(lab.run.rows("SELECT slice, pack_keys FROM qa_lanes"))
    assert {n: json.loads(keys) for n, keys in recorded.items()} == {
        0: ["packs/demo"], 1: ["packs/other"], 2: [],
    }
    signed = {key for kind, key, _ in lab.storage.signed if kind == "download"}
    assert signed == {"packs/demo", "packs/other"}


def test_a_lane_written_before_pack_keys_existed_reads_null(tmp_path: Path) -> None:
    connection = sqlite3.connect(tmp_path / "old.db")
    ensure_qa_lanes(connection)
    connection.execute("ALTER TABLE qa_lanes DROP COLUMN pack_keys")
    connection.execute(
        "INSERT INTO qa_lanes (lane_id, run_id, job_id, slice, kind, lane_no, scenarios, commit_sha, base_commit,"
        " runner, agent_id, state, attempt, started_at)"
        " VALUES ('lane-1', 'run', 'job', 0, 'head', 1, '[]', ?, ?, 'r', 'agent-1', 'reported', 1, 0)",
        (HEAD_A, BASE),
    )
    connection.commit()

    ensure_qa_lanes(connection)

    assert connection.execute("SELECT agent_id, pack_keys FROM qa_lanes").fetchall() == [("agent-1", None)]


def test_a_lanes_table_capped_at_lane_three_is_widened_and_keeps_its_rows(tmp_path: Path) -> None:
    connection = sqlite3.connect(tmp_path / "old.db")
    ensure_qa_lanes(connection)
    old = connection.execute("SELECT sql FROM sqlite_master WHERE name = 'qa_lanes'").fetchone()[0]
    connection.execute("DROP TABLE qa_lanes")
    connection.execute(old.replace("BETWEEN 1 AND 8", "BETWEEN 1 AND 3"))
    insert = (
        "INSERT INTO qa_lanes (lane_id, run_id, job_id, slice, kind, lane_no, scenarios, commit_sha, base_commit,"
        " runner, state, attempt, started_at) VALUES (?, 'run', 'job', ?, 'head', ?, '[]', ?, ?, 'r', 'reported', 1, 0)"
    )
    connection.execute(insert, ("lane-3", 2, 3, HEAD_A, BASE))
    connection.commit()

    ensure_qa_lanes(connection)
    connection.execute(insert, ("lane-4", 3, 4, HEAD_A, BASE))

    assert connection.execute("SELECT lane_id, lane_no FROM qa_lanes ORDER BY lane_no").fetchall() == [
        ("lane-3", 3), ("lane-4", 4),
    ]


def evidence(root: Path, **gib: int) -> dict[str, QaStorage]:
    return {REPO.lower(): QaStorage("factory-qa", "us-east-1", None, "QA_KEY", "QA_SECRET", root, **gib)}


def test_worker_recycles_each_tick(tmp_path: Path) -> None:
    lab = Lab(tmp_path)
    root = (tmp_path / "evidence").resolve()
    folder = run_dir(root, REPO, "41", "run-41")
    (folder / "lane-1").mkdir(parents=True)
    with open(folder / "lane-1" / "video.webm", "wb") as video:
        video.truncate(2 * GIB)
    with lab.run.queue.connect() as connection:
        connection.execute(
            "INSERT INTO qa_runs (run_id, repo, ticket_id, head, round, scope, runner, arm, job_id, state, started_at)"
            " VALUES ('run-41', ?, '41', ?, 1, 'full', 'claude-cloud', 'primary', 'job-41', 'reported', 1.0)",
            (REPO.lower(), HEAD_A),
        )
        record_evidence_dir(connection, "run-41", folder)
        connection.execute("INSERT INTO ticket_state (repo, ticket_id, workflow_state) VALUES (?, '41', 'merged')", (REPO,))
    lines: list[str] = []
    worker = lab.new_worker()
    worker.runners = {}
    worker.evidence = evidence(root, evidence_budget_gib=1)
    worker.log = lines.append
    worker.tick()

    assert not folder.exists()
    assert lines == [f"qa recycle {REPO.lower()}: removed run run-41 for the budget"]


def closed_run(lab: Lab, *, run_id: str, ticket: str, repo: str, runner: str = "claude-cloud") -> Path:
    job_id = lab.enqueue(ticket=ticket, runner=runner, repo=repo)
    folder = run_dir(lab.root, REPO, ticket, run_id)
    (folder / "lane-1").mkdir(parents=True)
    (folder / "lane-1" / MANIFEST_NAME).write_text("{}")
    with lab.run.queue.connect() as connection:
        connection.execute(
            "INSERT INTO qa_runs (run_id, repo, ticket_id, head, round, scope, runner, arm, job_id, state, started_at)"
            " VALUES (?, ?, ?, ?, 1, 'full', ?, 'primary', ?, 'reported', 1.0)",
            (run_id, REPO.lower(), ticket, HEAD_A, runner, job_id),
        )
        record_evidence_dir(connection, run_id, folder)
        connection.execute("UPDATE jobs SET state = 'done' WHERE id = ?", (job_id,))
    name = repo.split("/")[-1]
    for item in (RESULT_NAME, BUNDLE_NAME):
        lab.storage.objects[f"qa/{name}/{run_id}/lane-1/{item}"] = b"x"
    return folder / "lane-1" / MANIFEST_NAME


def ticket_state(lab: Lab, ticket: str, state: str) -> None:
    with lab.run.queue.connect() as connection:
        connection.execute(
            "INSERT INTO ticket_state (repo, ticket_id, workflow_state) VALUES (?, ?, ?)", (REPO, ticket, state)
        )


def bucket_deleted(lab: Lab) -> dict[str, bool]:
    return {run_id: at is not None for run_id, at in lab.run.rows("SELECT run_id, bucket_deleted_at FROM qa_runs")}


@pytest.mark.parametrize("state", ["merged", "done", "abandoned"])
def test_ac2_closed_ticket_runs_leave_the_bucket(tmp_path: Path, state: str) -> None:
    lab = Lab(tmp_path)
    lab.worker.runners = {}
    manifests = [
        closed_run(lab, run_id="run-41-a", ticket="41", repo="MaxHarris1/Factory"),
        closed_run(lab, run_id="run-41-b", ticket="41", repo="MaxHarris1/Factory", runner="cursor-cloud"),
        closed_run(lab, run_id="run-42", ticket="42", repo=REPO),
    ]
    lab.storage.objects["packs/p1"] = b"pack"
    ticket_state(lab, "41", state)
    ticket_state(lab, "42", "building")
    lab.worker.sweep_bucket()

    assert sorted(lab.storage.objects) == [
        "packs/p1", f"qa/factory/run-42/lane-1/{BUNDLE_NAME}", f"qa/factory/run-42/lane-1/{RESULT_NAME}",
    ]
    assert all(path.exists() for path in manifests)
    assert bucket_deleted(lab) == {"run-41-a": True, "run-41-b": True, "run-42": False}
    assert [line for line in lab.logs if line.startswith("qa bucket")] == [
        f"qa bucket {REPO.lower()}: deleted run run-41-a (2 objects)",
        f"qa bucket {REPO.lower()}: deleted run run-41-b (2 objects)",
    ]

    listed = list(lab.storage.listed)
    lab.worker.sweep_bucket()
    assert lab.storage.listed == listed


def test_ac2_failed_bucket_delete_is_logged_and_never_blocks(tmp_path: Path) -> None:
    lab = Lab(tmp_path)
    lab.worker.runners = {}
    closed_run(lab, run_id="run-41", ticket="41", repo=REPO)
    ticket_state(lab, "41", "merged")
    objects = dict(lab.storage.objects)
    lab.storage.delete_fail = [StorageError("delete qa/factory/run-41/: HTTP 403"),
                               ConnectionError(f"{STORE}/x?sig={SIGNATURE}")]

    def bucket_lines() -> list[str]:
        return [line for line in lab.logs if line.startswith("qa bucket")]

    lab.worker.sweep_bucket()
    assert bucket_lines() == [f"qa bucket {REPO.lower()}: run run-41 delete failed: delete qa/factory/run-41/: HTTP 403"]
    assert lab.storage.objects == objects
    assert bucket_deleted(lab) == {"run-41": False}

    lab.worker.sweep_bucket()
    assert len(lab.storage.delete_fail) == 1
    assert len(bucket_lines()) == 1

    lab.run.now[0] += 900
    lab.worker.sweep_bucket()
    assert bucket_lines()[1:] == [f"qa bucket {REPO.lower()}: run run-41 delete failed: ConnectionError"]
    assert [line for line in lab.logs if SIGNATURE in line or STORE in line] == []
    assert lab.storage.objects == objects

    lab.run.now[0] += 900
    lab.worker.sweep_bucket()
    assert bucket_lines()[2:] == [f"qa bucket {REPO.lower()}: deleted run run-41 (2 objects)"]
    assert lab.storage.objects == {}
    assert bucket_deleted(lab) == {"run-41": True}


def run_cleanup_row(lab: Lab) -> list[tuple]:
    return lab.run.rows(
        "SELECT s.workflow_state, r.state, j.state, r.bucket_deleted_at FROM qa_runs r"
        " JOIN jobs j ON j.id = r.job_id JOIN ticket_state s ON s.ticket_id = r.ticket_id"
    )


def run_objects(lab: Lab, run: str) -> list[str]:
    return [key for key in lab.storage.objects if f"/{run}/" in key]


def test_ac2_an_abandoned_tickets_finished_run_leaves_the_bucket(tmp_path: Path) -> None:
    lab = Lab(tmp_path, lanes=1, gate="block")
    run = _ready_thread(lab)
    lab.silent.add((0, 1))
    lab.tick(2)
    lab.run.poll()
    lab.run.thread.base = replace(lab.run.thread.base, closed=True)
    lab.run.poll()
    lab.silent.clear()
    lab.tick(2)
    lab.run.post("q1", lab.only_comment())
    for _ in range(3):
        lab.run.poll()
        lab.worker.sweep_bucket()
        lab.tick()

    assert [row[:3] for row in run_cleanup_row(lab)] == [("abandoned", "running", "done")]
    assert run_cleanup_row(lab)[0][3] is not None
    assert run_objects(lab, run) == []


def test_ac2_a_run_is_swept_only_after_its_lanes_stop(tmp_path: Path) -> None:
    lab = Lab(tmp_path, lanes=1, gate="block")
    run = _ready_thread(lab)
    lab.silent.add((0, 1))
    lab.tick(2)
    _cancel_by_new_head(lab)
    lab.run.dispatcher.record_terminal(REPO, lab.run.thread.base.ticket_id, "merged")
    lab.fakes["claude-cloud"].stop_errors.append(ConnectionError("reset"))
    lab.tick()
    lab.worker.sweep_bucket()

    assert lab.run.rows("SELECT state, bucket_deleted_at FROM qa_runs WHERE run_id = ?", run) == [("cancelled", None)]
    assert [row[3] for row in lab.lanes()] == ["running"]

    lab.silent.clear()
    lab.storage._upload(f"qa/factory/{run}/lane-1")
    assert run_objects(lab, run) != []
    for _ in range(3):
        lab.tick()
        lab.worker.sweep_bucket()

    assert [row[3] for row in lab.lanes()] == ["cancelled"]
    assert run_objects(lab, run) == []
    assert lab.run.rows("SELECT bucket_deleted_at IS NOT NULL FROM qa_runs WHERE run_id = ?", run) == [(1,)]


def test_ac2_a_slow_bucket_sweep_never_fails_a_new_qa_job(tmp_path: Path) -> None:
    lab = Lab(tmp_path, lanes=1, gate="block")
    for n in range(20):
        closed_run(lab, run_id=f"run-old-{n}", ticket=f"old-{n}", repo=REPO)
        ticket_state(lab, f"old-{n}", "merged")
    run = _ready_thread(lab)
    delete_prefix = lab.storage.delete_prefix
    deleting: list[str] = []

    def slow_delete(prefix: str) -> int:
        count = delete_prefix(prefix)
        lab.run.now[0] += 15
        if not deleting:
            deleting.append(prefix)
            lab.worker.tick()
            deleting.clear()
        lab.run.dispatcher.reconcile_jobs()
        return count

    lab.storage.delete_prefix = slow_delete
    lab.worker.tick()
    lab.run.dispatcher.reconcile_jobs()
    lab.worker.sweep_bucket()

    assert len(lab.launched()) == 1
    assert [key for key in lab.storage.objects if "/run-old-" in key] == []
    assert lab.run.rows("SELECT j.state, r.reason FROM qa_runs r JOIN jobs j ON j.id = r.job_id WHERE r.run_id = ?", run) \
        == [("done", None)]


@pytest.mark.parametrize("unreadable", [False, True])
def test_low_disk_claims_nothing_and_logs_once(tmp_path: Path, unreadable: bool) -> None:
    lab = Lab(tmp_path, lanes=1)
    root = (tmp_path / "evidence").resolve()
    free = [1 * GIB]

    def free_bytes(path: Path) -> int:
        assert path == root
        if unreadable and free[0] < 5 * GIB:
            raise PermissionError(13, "Permission denied")
        return free[0]

    lines: list[str] = []
    lab.worker.evidence = evidence(root, min_free_gib=5)
    lab.worker.free_bytes = free_bytes
    lab.worker.log = lines.append
    job = lab.enqueue(ids=1)
    lab.silent.add((0, 1))
    lab.tick(2)

    assert lab.run.rows("SELECT state FROM jobs WHERE id = ?", job) == [("queued",)]
    assert lab.lanes() == []
    paused = [line for line in lines if line.startswith("qa claim paused")]
    assert len(paused) == 1 and str(root) in paused[0]
    if unreadable:
        assert "Permission denied" in paused[0]
    else:
        assert "1 GiB free, below 5 GiB" in paused[0]

    free[0] = 10 * GIB
    lab.tick()

    assert lab.run.rows("SELECT state FROM jobs WHERE id = ?", job) == [("running",)]
    assert len(lab.lanes()) == 1
    assert [line for line in lines if line.startswith("qa claim")] == [
        paused[0], f"qa claim resumed for {REPO.lower()}: {root}",
    ]


def test_a_low_floor_project_on_the_same_root_keeps_the_other_paused(tmp_path: Path) -> None:
    lab = Lab(tmp_path, lanes=1)
    root = (tmp_path / "evidence").resolve()
    other = "owner/other"
    lines: list[str] = []
    lab.worker.evidence = {
        **evidence(root, min_free_gib=5),
        other: QaStorage("factory-qa", "us-east-1", None, "QA_KEY", "QA_SECRET", root, min_free_gib=1),
    }
    lab.worker.free_bytes = lambda path: 2 * GIB
    lab.worker.log = lines.append
    with lab.worker.queue.connect() as connection:
        connection.execute("INSERT INTO qa_runner_backoff (runner, until) VALUES ('claude-cloud', 1e300)")
    jobs = [lab.enqueue(ids=1, ticket="784"), lab.enqueue(ids=1, ticket="785", repo=other)]
    lab.tick(3)

    assert [lab.run.rows("SELECT state FROM jobs WHERE id = ?", job) for job in jobs] == [[("queued",)]] * 2
    assert [line for line in lines if line.startswith("qa claim")] == [
        f"qa claim paused for {REPO.lower()}: {root} has 2 GiB free, below 5 GiB",
    ]


def test_accepted_result_records_evidence_dir(tmp_path: Path) -> None:
    lab = Lab(tmp_path, lanes=2, gate="block")
    root = (tmp_path / "evidence").resolve()
    root.mkdir()
    (tmp_path / "linked").symlink_to(root, target_is_directory=True)
    lab.worker.evidence = evidence(tmp_path / "linked")
    run_id = _ready_thread(lab)
    lab.tick(3)

    assert [row[3] for row in lab.lanes()] == ["reported", "reported"]
    ticket = lab.run.rows("SELECT ticket_id FROM qa_runs WHERE run_id = ?", run_id)[0][0]
    assert lab.run.rows("SELECT evidence_dir FROM qa_runs WHERE run_id = ?", run_id) == [
        (str(run_dir(root, REPO, ticket, run_id)),)
    ]


def test_rejected_results_stay_in_reach_of_recycle(tmp_path: Path) -> None:
    lab = Lab(tmp_path, lanes=1, gate="block")
    run_id = _ready_thread(lab)
    lab.broken[(0, 1)] = lambda result: result.pop("commit")
    lab.broken[(0, 2)] = lambda result: result.update(commit=BASE)
    lab.tick(4)

    assert [row[3:5] for row in lab.lanes()] == [("dropped", "wrong-commit"), ("gap", "dropped-twice:wrong-commit")]
    assert lab.header()["result"] == "BLOCKED"
    lab.run.post("q1", lab.only_comment())
    lab.run.poll()
    ticket = lab.run.rows("SELECT ticket_id FROM qa_runs WHERE run_id = ?", run_id)[0][0]
    folder = run_dir(lab.root, REPO, ticket, run_id)
    assert len(list(folder.iterdir())) == 2
    with lab.run.queue.connect() as connection:
        connection.execute(
            "INSERT INTO ticket_state (repo, ticket_id, workflow_state) VALUES (?, ?, 'merged')"
            " ON CONFLICT (repo, ticket_id) DO UPDATE SET workflow_state = 'merged'",
            (REPO, ticket),
        )
    lab.worker.evidence = evidence(lab.root, evidence_budget_gib=0)
    lab.tick()

    assert not folder.exists()


def test_qa_worker_gets_each_project_storage(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    orch = tmp_path / "orch.yml"
    orch.write_text(
        "poll_seconds: 30\n"
        "trusted_logins:\n  maxharris1: [grok-bot]\n"
        "projects:\n"
        "  - repo: Owner/Repo\n"
        "    qa_storage:\n"
        "      bucket: factory-qa-owner\n      region: us-east-1\n"
        "      access_key_env: QA_S3_KEY_ID\n      secret_key_env: QA_S3_SECRET\n"
        "      evidence_root: /srv/factory/qa-evidence\n"
        "      evidence_url: https://dash.test\n"
        "      evidence_budget_gib: 40\n      min_free_gib: 5\n"
        "  - repo: owner/other\n",
        encoding="utf-8",
    )
    config, findings = load_orch_yml(orch)
    assert findings == []

    monkeypatch.setattr(qa_command, "LivePollSource", _NoPollSource)
    worker = cli._qa_runtime(Lab(tmp_path).run.queue.path, config)

    assert worker.evidence == {"owner/repo": config.projects[0].qa_storage}
    assert worker.evidence["owner/repo"].evidence_budget_gib == 40


class _NoPollSource:
    def __init__(self, config: object) -> None:
        pass

    def review_actions_by_repo(self) -> dict:
        return {}


@pytest.mark.parametrize("over_ssh", [True, False])
def test_qa_worker_builds_claude_cloud_from_machines_yml(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, over_ssh: bool
) -> None:
    from tests.test_qa_claude_cloud import SSH_VERSION, _assert_one_ssh_version, _bot_machines, _host_env

    transport = _host_env(tmp_path, monkeypatch)
    machines = _bot_machines() if over_ssh else None
    monkeypatch.setattr(qa_command, "_machines_config", lambda path, *, required: machines)
    monkeypatch.setattr(qa_command, "LivePollSource", _NoPollSource)
    orch = tmp_path / "orch.yml"
    orch.write_text("poll_seconds: 30\ntrusted_logins:\n  maxharris1: [grok-bot]\nprojects:\n  - repo: owner/repo\n")
    config, findings = load_orch_yml(orch)
    assert findings == []

    worker = cli._qa_runtime(Lab(tmp_path).run.queue.path, config)

    if over_ssh:
        assert worker.runners["claude-cloud"].ping() == SSH_VERSION
        _assert_one_ssh_version(transport)
    else:
        assert worker.runners["claude-cloud"].ping() == "2.1.323"
        assert transport.calls == []


def test_reported_lane_evidence_is_stored(tmp_path: Path) -> None:
    lab = Lab(tmp_path, lanes=2)
    lab.enqueue(ids=3)
    lab.tick(4)

    assert lab.header()["result"] == "PASS"
    folder = run_dir(lab.root, REPO, "784", "run-784-claude-cloud")
    for n, ids in ((1, ["s-1", "s-2"]), (2, ["s-3"])):
        assert sorted(item.name for item in (folder / f"lane-{n}").iterdir()) == ["manifest.json", RESULT_NAME, *ids]
        assert sorted(item.name for item in (folder / f"lane-{n}" / ids[0]).iterdir()) == [
            "after-screenshot.png", "pass-test-output.txt",
        ]
        prefix = f"qa/factory/run-784-claude-cloud/lane-{n}/"
        assert {prefix + RESULT_NAME, prefix + BUNDLE_NAME} <= set(lab.storage.fetched)
    assert_no_signed_link(lab)


def test_refused_evidence_drops_and_relaunches_once(tmp_path: Path) -> None:
    lab = Lab(tmp_path, lanes=1)
    lab.enqueue(ids=2)
    lab.malformed_bundle.add((0, 1))
    lab.tick(4)

    assert lab.lanes() == [
        (0, "head", 1, "dropped", "evidence-refused", "claude-cloud"),
        (0, "head", 2, "reported", None, "claude-cloud"),
    ]
    assert lab.fakes["claude-cloud"].stopped == [lab.agent_id(1), lab.agent_id(2)]
    assert "qa lane 1 of run-784-claude-cloud: evidence refused: bundle.tar.gz is not a readable tar.gz (ReadError)" in lab.logs
    assert lab.header()["result"] == "PASS"
    assert_no_signed_link(lab)


def test_evidence_refused_twice_is_a_gap(tmp_path: Path) -> None:
    lab = Lab(tmp_path, lanes=1)
    lab.enqueue(ids=2)
    lab.malformed_bundle.update({(0, 1), (0, 2)})
    lab.tick(4)

    assert [row[3:5] for row in lab.lanes()] == [
        ("dropped", "evidence-refused"), ("gap", "dropped-twice:evidence-refused"),
    ]
    assert lab.header()["result"] == "BLOCKED"
    assert "lane 2 (head): gap, dropped-twice:evidence-refused" in lab.only_comment()
    assert_no_signed_link(lab)


def test_storage_error_waits_and_retries(tmp_path: Path) -> None:
    lab = Lab(tmp_path, lanes=1)
    job = lab.enqueue(ids=1)
    outage = "fetch qa/factory/run-784-claude-cloud/lane-1/result.json: HTTP 503"
    lab.storage.fail.append(StorageError(outage))
    lab.tick()
    lab.fakes["claude-cloud"].end(lab.agent_id(1))
    lab.storage.fail.append(StorageError(outage))
    lab.tick()

    assert [row[3] for row in lab.lanes()] == ["running"]
    assert lab.run.rows("SELECT state, last_activity_at FROM jobs WHERE id = ?", job) == [("running", 1030.0)]
    assert [line for line in lab.logs if "StorageError" in line] == [
        f"qa lane 1 of run-784-claude-cloud: StorageError: {outage}"
    ] * 2

    lab.tick()
    assert lab.lanes() == [(0, "head", 1, "reported", None, "claude-cloud")]
    assert lab.header()["result"] == "PASS"
    assert_no_signed_link(lab)


def test_restarted_worker_reads_stored_evidence(tmp_path: Path) -> None:
    lab = Lab(tmp_path, lanes=1)
    lab.enqueue(ids=2)
    lab.silent.add((0, 1))
    lab.tick()
    lab.silent.clear()
    collect("run-784-claude-cloud", 1, storage=lab.storage, repo=REPO, ticket="784", root=lab.root)
    lab.worker = lab.new_worker()
    lab.tick()

    assert lab.lanes() == [(0, "head", 1, "reported", None, "claude-cloud")]
    assert lab.storage.fetched.count(f"qa/factory/run-784-claude-cloud/lane-1/{BUNDLE_NAME}") == 1
    assert lab.header()["result"] == "PASS"
    assert_no_signed_link(lab)


def test_a_repo_without_qa_storage_fails_its_job(tmp_path: Path) -> None:
    lab = Lab(tmp_path, lanes=1)
    lab.worker.evidence = {}
    job = lab.enqueue(ids=1)
    lab.tick()

    reason = f"no plan for {REPO}: ValueError: orch.yml has no projects[].qa_storage for this repo"
    assert lab.run.rows("SELECT state FROM jobs WHERE id = ?", job) == [("failed",)]
    assert lab.run.rows("SELECT detail FROM job_events WHERE job_id = ? AND event = 'qa-no-plan'", job) == [(reason,)]
    assert lab.launched() == []
    assert f"qa job {job}: failed, {reason}" in lab.logs


UNKNOWN_REPO = "maxharris1/unknown-repo"


def _unknown_repo_lab(tmp_path: Path) -> Lab:
    lab = Lab(tmp_path, lanes=1)
    known = lab.worker.factory

    def factory(repo: str):
        if repo == UNKNOWN_REPO:
            raise KeyError(repo)
        return known(repo)

    lab.worker.factory = factory
    return lab


def test_a_queued_job_whose_plan_raises_fails_with_the_reason(tmp_path: Path) -> None:
    lab = _unknown_repo_lab(tmp_path)
    job = lab.enqueue(ids=1, repo=UNKNOWN_REPO)
    lab.tick()

    assert lab.run.rows("SELECT state FROM jobs WHERE id = ?", job) == [("failed",)]
    [(detail,)] = lab.run.rows("SELECT detail FROM job_events WHERE job_id = ? AND event = 'qa-no-plan'", job)
    assert UNKNOWN_REPO in detail and "KeyError" in detail
    assert job not in {item.id for item in lab.run.queue.outstanding()}
    assert lab.lanes() == []
    assert lab.launched() == []
    [(stamped, finished)] = lab.run.rows("SELECT last_activity_at, finished_at FROM jobs WHERE id = ?", job)
    assert stamped == finished

    lab.tick(2)

    assert lab.run.rows("SELECT last_activity_at FROM jobs WHERE id = ?", job) == [(stamped,)]
    assert len([line for line in lab.logs if "no plan" in line]) == 1


def test_a_no_plan_job_on_a_backed_off_runner_fails_instead_of_waiting(tmp_path: Path) -> None:
    lab = _unknown_repo_lab(tmp_path)
    with lab.worker.queue.connect() as connection:
        connection.execute("INSERT INTO qa_runner_backoff (runner, until) VALUES ('claude-cloud', 1e300)")
    job = lab.enqueue(ids=1, repo=UNKNOWN_REPO)
    lab.tick()

    [(state, stamped)] = lab.run.rows("SELECT state, last_activity_at FROM jobs WHERE id = ?", job)
    assert state == "failed"
    lab.tick(2)
    assert lab.run.rows("SELECT state, last_activity_at FROM jobs WHERE id = ?", job) == [("failed", stamped)]


def test_verified_without_after_screenshot_posts_blocked_naming_it(tmp_path: Path) -> None:
    lab = Lab(tmp_path, lanes=1)
    lab.enqueue(ids=2)
    lab.omitted[(0, 1)] = {"s-2/after-screenshot.png"}
    lab.tick(4)

    comment = lab.only_comment()
    assert lab.header()["result"] == "BLOCKED"
    assert "| qa-2 | ac-2 | Verified |" in comment
    gaps = comment.split("Gaps:\n", 1)[1].split("\n\n", 1)[0].splitlines()
    assert any(line.startswith("- qa-2 (lane 1): artifact-missing") for line in gaps)
    assert all("qa-1" not in line for line in gaps)
    assert "s-2/after-screenshot.png" not in comment
    assert any(line.startswith("qa audit run-784-claude-cloud: ") and "s-2/after-screenshot.png" in line
               for line in lab.logs)


def _stale_run(lab: Lab) -> str:
    run_id = _ready_thread(lab)
    lab.current_head = HEAD_B
    lab.tick(4)
    return run_id


def _wakes(lab: Lab) -> list[tuple]:
    return [
        (recipient, json.loads(detail)["from"], json.loads(detail)["to"])
        for recipient, detail in lab.run.rows("SELECT recipient, detail FROM jobs WHERE action = 'qa-head-moved'")
    ]


def test_head_moved_posts_nothing_marks_stale_without_waking_grok(tmp_path: Path) -> None:
    lab = Lab(tmp_path, lanes=2, gate="block")
    run_id = _stale_run(lab)

    assert lab.posted == {}
    assert lab.run.rows("SELECT state, reason FROM qa_runs WHERE run_id = ?", run_id) == [("stale", "head-moved")]
    assert _wakes(lab) == []
    assert lab.run.rows("SELECT state FROM jobs WHERE action = 'qa'") == [("failed",)]
    assert f"qa run {run_id}: head moved from {HEAD_A[:12]} to {HEAD_B[:12]}" in lab.logs

    lab.run.poll()
    assert _wakes(lab) == []
    assert lab.run.rows("SELECT state, reason FROM qa_runs WHERE run_id = ?", run_id) == [("stale", "head-moved")]
    qa_job = lab.run.rows("SELECT id FROM jobs WHERE action = 'qa'")[0][0]
    assert lab.run.rows("SELECT event FROM job_events WHERE job_id = ? AND event = 'qa-no-retry'", qa_job) == [
        ("qa-no-retry",)
    ]


def test_head_moved_while_lanes_are_described_posts_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    lab = Lab(tmp_path, lanes=2, gate="block")
    run_id = _ready_thread(lab)
    runner = lab.fakes["claude-cloud"]
    describe = runner.describe

    def push_then_describe(agent_id: str):
        lab.current_head = HEAD_B
        return describe(agent_id)

    monkeypatch.setattr(runner, "describe", push_then_describe)
    lab.tick(4)

    assert lab.posted == {}
    assert lab.run.rows("SELECT state, reason FROM qa_runs WHERE run_id = ?", run_id) == [("stale", "head-moved")]
    assert _wakes(lab) == []


def test_head_moved_replay_queues_no_wake(tmp_path: Path) -> None:
    lab = Lab(tmp_path, lanes=2, gate="block")
    _stale_run(lab)
    with lab.run.queue.connect() as connection:
        connection.execute("UPDATE jobs SET state = 'running' WHERE action = 'qa'")
    lab.current_head = HEAD_A
    lab.worker = lab.new_worker()
    lab.tick()

    assert _wakes(lab) == []
    assert lab.posted == {}
    assert lab.run.rows("SELECT state FROM jobs WHERE action = 'qa'") != [("running",)]


def _decided_comment(lab: Lab) -> tuple[Decision, str]:
    with lab.run.queue.connect() as connection:
        job = job_from_row(connection.execute("SELECT * FROM jobs WHERE action = 'qa'").fetchone(), connection)
        rows = [LaneRow.of(row) for row in connection.execute("SELECT * FROM qa_lanes ORDER BY lane_no")]
    plan = lab.worker._plan(job)
    decision = decide(rows, plan.detail)
    lanes = [(row, lab.expected_describe()) for row in newest(rows).values()]
    return decision, render_comment(plan, plan.detail, decision, runner="claude-cloud", attempt=1, lanes=lanes)


@pytest.mark.parametrize(("failed", "result"), [((), "PASS"), (("qa-2",), "FAIL")])
def test_clean_audit_posts_exactly_the_decision(tmp_path: Path, failed: tuple[str, ...], result: str) -> None:
    lab = Lab(tmp_path, lanes=2)
    lab.enqueue(ids=3)
    lab.head_outcome.update(dict.fromkeys(failed, "failed"))
    lab.tick(6)

    decision, expected = _decided_comment(lab)
    assert decision.result == result
    assert lab.only_comment() == expected
    assert [line for line in lab.logs if line.startswith("qa audit")] == []


@pytest.mark.parametrize(
    ("outcomes", "result", "human"),
    [
        ({"qa-1": "needs-human", "qa-2": "needs-human", "qa-3": "needs-human"}, "PARTIAL",
         ["qa-1 (ac-1)", "qa-2 (ac-2)", "qa-3 (ac-3)"]),
        ({"qa-2": "needs-human"}, "PARTIAL", ["qa-2 (ac-2)"]),
        ({}, "PASS", []),
        ({"qa-1": "needs-human", "qa-2": "failed"}, "FAIL", ["qa-1 (ac-1)"]),
    ],
    ids=["all-needs-human", "mixed", "all-verified", "needs-human-and-failed"],
)
def test_needs_human_scenarios_make_a_partial_result_that_names_them(
    tmp_path: Path, outcomes: dict[str, str], result: str, human: list[str]
) -> None:
    lab = Lab(tmp_path, lanes=2)
    lab.enqueue(ids=3)
    lab.head_outcome.update(outcomes)
    lab.tick(6)

    decision, expected = _decided_comment(lab)
    body = lab.only_comment()
    assert (decision.result, body) == (result, expected)
    assert lab.header()["result"] == result
    assert f"## QA result: {result}" in body
    section = body.partition("Needs a human check:\n")[2].partition("\n\n")[0]
    assert section.splitlines() == [f"- {item}" for item in human]


def test_mismatch_on_a_failed_scenarios_artifact_stays_fail(tmp_path: Path) -> None:
    lab = Lab(tmp_path, lanes=1)
    lab.enqueue(ids=2)
    lab.head_outcome["qa-1"] = "failed"
    lab.corrupt[(0, 1)] = {"s-1/after-screenshot.png"}
    lab.tick(5)

    head = json.loads(lab.run.rows("SELECT result FROM qa_lanes WHERE kind = 'head'")[0][0])
    assert {"path": "s-1/after-screenshot.png", "reason": "sha256"} in head["mismatches"]
    assert lab.header()["result"] == "FAIL"
    assert "- [blocking] qa-1 (ac-1)" in lab.only_comment()
    assert "Gaps:" not in lab.only_comment()


def test_mismatch_spelled_with_a_dot_prefix_blocks_a_verified_scenario(tmp_path: Path) -> None:
    lab = Lab(tmp_path, lanes=1)
    lab.enqueue(ids=1)
    upload = lab.storage._upload

    def respelled_upload(folder: str) -> None:
        upload(folder)
        key = f"{folder}/{RESULT_NAME}"
        result = json.loads(lab.storage.objects[key])
        entry = result["artifacts"][0]
        entry["path"] = "./" + entry["path"]
        entry["sha256"] = "0" * 64
        lab.storage.objects[key] = json.dumps(result).encode()

    lab.storage._upload = respelled_upload
    lab.tick(4)

    head = json.loads(lab.run.rows("SELECT result FROM qa_lanes")[0][0])
    assert {"path": "s-1/after-screenshot.png", "reason": "sha256"} in head["mismatches"]
    assert lab.header()["result"] == "BLOCKED"
    gaps = lab.only_comment().split("Gaps:\n", 1)[1].split("\n\n", 1)[0].splitlines()
    assert any(line.startswith("- qa-1 (lane 1): artifact-mismatch") for line in gaps)


@pytest.mark.parametrize(("bundled", "reason"), [(False, "missing"), (True, "sha256")])
def test_mismatch_on_a_respelled_supplemental_artifact_blocks_a_verified_scenario(
    tmp_path: Path, bundled: bool, reason: str
) -> None:
    lab = Lab(tmp_path, lanes=1)
    lab.enqueue(ids=1)
    upload = lab.storage._upload
    trace = b"trace bytes"

    def upload_with_trace(folder: str) -> None:
        upload(folder)
        key = f"{folder}/{RESULT_NAME}"
        result = json.loads(lab.storage.objects[key])
        for artifacts in (result["artifacts"], result["scenarios"][0]["artifacts"]):
            artifacts.append({"path": "./s-1//trace.zip", "sha256": "0" * 64, "size": len(trace)})
        lab.storage.objects[key] = json.dumps(result).encode()
        if bundled:
            source = tarfile.open(fileobj=io.BytesIO(lab.storage.objects[f"{folder}/{BUNDLE_NAME}"]), mode="r:gz")
            members = [(info, source.extractfile(info).read()) for info in source.getmembers()]
            info = tarfile.TarInfo("s-1/trace.zip")
            info.size = len(trace)
            lab.storage.objects[f"{folder}/{BUNDLE_NAME}"] = bundle(*members, (info, trace))

    lab.storage._upload = upload_with_trace
    lab.tick(4)

    head = json.loads(lab.run.rows("SELECT result FROM qa_lanes")[0][0])
    assert {"path": "s-1/trace.zip", "reason": reason} in head["mismatches"]
    assert lab.header()["result"] == "BLOCKED"
    gaps = lab.only_comment().split("Gaps:\n", 1)[1].split("\n\n", 1)[0].splitlines()
    assert any(line.startswith("- qa-1 (lane 1): artifact-mismatch") for line in gaps)


@pytest.mark.parametrize("result", ["PASS", "FAIL", "BLOCKED"])
@pytest.mark.parametrize("kind", [*get_args(GapKind), "clean"])
def test_audited_never_yields_pass(result: str, kind: str) -> None:
    decision = Decision(result, (("qa-1", "ac-1", "Verified"),), (), ())
    verdict = "clean" if kind == "clean" else (Gap(kind, "s-1", 1, "lane wrote ../../etc/passwd"),)
    outcome = audited(decision, verdict, HEAD_A, HEAD_B)

    if kind == "clean":
        assert outcome == decision
    elif kind == "head-moved":
        assert outcome == Stale(HEAD_A, HEAD_B)
    else:
        assert outcome.result == "BLOCKED"
        assert [line.split(",", 1)[0] for line in outcome.gaps] == [f"qa-1 (lane 1): {kind}"]
        assert "passwd" not in "".join(outcome.gaps)


def test_audit_gap_lines_name_only_kind_scenario_and_lane() -> None:
    decision = Decision("PASS", (), (), ("lane 3 (head): reported BLOCKED",))
    verdict = (
        Gap("artifact-missing", "s-2", 1, "one"),
        Gap("artifact-missing", "s-2", 1, "two"),
        Gap("lane-method", None, 2, "three"),
        Gap("scenario-missing", "s-4", None, "four"),
        Gap("evidence-malformed", None, None, "five"),
    )

    assert audited(decision, verdict, HEAD_A, HEAD_A).gaps == (
        "lane 3 (head): reported BLOCKED",
        "qa-2 (lane 1): artifact-missing, a receipt it relies on is not in the evidence",
        "lane 2: lane-method, the result names another method",
        "qa-4: scenario-missing, no lane reported it",
        "evidence-malformed, the result or manifest is malformed",
    )


def test_qa_cloud_imports_qa_audit() -> None:
    root = Path(__file__).resolve().parents[1]
    assert "from lib.qa_audit import" in (root / "lib" / "qa_cloud.py").read_text(encoding="utf-8")


def test_requeue_and_launch_failures_log_sanitized_causes_without_links(tmp_path: Path) -> None:
    lab = Lab(tmp_path, lanes=1)
    lines: list[str] = []
    lab.worker.log = lines.append

    lab.fakes["claude-cloud"].launch_errors.append(
        RunnerOutage("timed out at https://storage.googleapis.com/qa/signed?X-Amz-Signature=SECRET sk-ant-xyz")
    )
    job = lab.enqueue(ids=1)
    lab.tick()

    requeued = [line for line in lines if f"qa job {job}: requeued claude-cloud: RunnerOutage: " in line]
    assert len(requeued) == 1
    assert "SECRET" not in requeued[0]
    assert "sk-ant-xyz" not in requeued[0]
    assert "https://" not in requeued[0]
    assert lab.run.rows("SELECT detail FROM job_events WHERE job_id = ? AND event = 'qa-requeued'", job) == [
        ("claude-cloud:RunnerOutage",)
    ]

    lab.fakes["claude-cloud"].launch_errors.append(
        LaunchFailed("workspace trust not accepted https://example.com/secret?sig=abc")
    )
    lab.tick(11)

    failed = [line for line in lines if "launch failed on claude-cloud: LaunchFailed: " in line]
    assert len(failed) == 1
    assert "sig=abc" not in failed[0]
    assert "https://" not in failed[0]


def test_runner_failover_logs_sanitized_cause(tmp_path: Path) -> None:
    lab = Lab(tmp_path, lanes=1, runners=("claude-cloud", "cursor-cloud"))
    lines: list[str] = []
    lab.worker.log = lines.append

    lab.fakes["claude-cloud"].launch_errors.append(
        RunnerOutage("helper timed out https://storage.googleapis.com/qa?sig=NOPE")
    )
    lab.enqueue(ids=1)
    lab.tick()

    moved = [line for line in lines if "claude-cloud RunnerOutage (" in line and "); moving to cursor-cloud" in line]
    assert len(moved) == 1
    assert "NOPE" not in moved[0]
    assert "https://" not in moved[0]


@pytest.mark.parametrize(
    "raw, leaked",
    [
        ("Authorization: Basic dXNlcjpmYWtlLXBhc3N3b3Jk", "dXNlcjpmYWtlLXBhc3N3b3Jk"),
        ("Cookie: session=fake-cookie-value", "fake-cookie-value"),
        ("Set-Cookie: session=fake-set-cookie-value; HttpOnly", "fake-set-cookie-value"),
        ("login failed password=fake-password-value", "fake-password-value"),
        ('{"api_key": "fake-api-key-value"}', "fake-api-key-value"),
        ('{"token": "fake-json-token-value"}', "fake-json-token-value"),
        ('{"secret": "fake-json-secret-value"}', "fake-json-secret-value"),
        (
            "-----BEGIN RSA PRIVATE KEY-----\nMIIFakePrivateKeyOnlyForTests\n-----END RSA PRIVATE KEY-----",
            "MIIFakePrivateKeyOnlyForTests",
        ),
        ("auth ghp_FakeGitHubPatValueForTests", "ghp_FakeGitHubPatValueForTests"),
        ("auth gho_FakeGitHubOauthValueForTests", "gho_FakeGitHubOauthValueForTests"),
        ("auth github_pat_FakeFineGrainedValue12", "github_pat_FakeFineGrainedValue12"),
        ("clone ssh://user:fake-ssh-pass@host.example/repo.git", "fake-ssh-pass"),
        ("fetch ftp://user:fake-ftp-pass@host.example/file", "fake-ftp-pass"),
    ],
)
def test_safe_log_detail_redacts_each_secret_pattern(raw: str, leaked: str) -> None:
    assert leaked not in _safe_log_detail(Exception(raw))


def test_requeue_log_redacts_authorization_and_credential_urls(tmp_path: Path) -> None:
    lab = Lab(tmp_path, lanes=1)
    lines: list[str] = []
    lab.worker.log = lines.append

    lab.fakes["claude-cloud"].launch_errors.append(
        RunnerOutage(
            "timed out Authorization: Basic dXNlcjpmYWtlLXBhc3N3b3Jk "
            "ssh://user:fake-ssh-pass@host.example/repo.git"
        )
    )
    job = lab.enqueue(ids=1)
    lab.tick()

    requeued = [line for line in lines if f"qa job {job}: requeued claude-cloud: RunnerOutage: " in line]
    assert len(requeued) == 1
    assert "dXNlcjpmYWtlLXBhc3N3b3Jk" not in requeued[0]
    assert "fake-ssh-pass" not in requeued[0]


SSH_REPO_DIAGNOSTIC = (
    "fatal: could not read ssh://git@git.example.test/acme/widgets.git "
    "or git@git.example.test:acme/widgets.git; x-api-key: dummy-api-key-0000"
)


def _assert_log_redacted(line: str) -> None:
    assert "<url>" in line
    assert "<redacted>" in line
    for leak in ("git.example.test", "acme/widgets", "dummy-api-key-0000"):
        assert leak not in line


def test_worker_logs_redact_ssh_repository_urls_and_api_keys(tmp_path: Path) -> None:
    lab = Lab(tmp_path, lanes=1)
    lines: list[str] = []
    lab.worker.log = lines.append

    lab.fakes["claude-cloud"].launch_errors.append(RunnerOutage(SSH_REPO_DIAGNOSTIC))
    job = lab.enqueue(ids=1)
    lab.tick()
    requeued = [line for line in lines if f"qa job {job}: requeued claude-cloud" in line]
    assert len(requeued) == 1
    _assert_log_redacted(requeued[0])

    lab.fakes["claude-cloud"].launch_errors.append(LaunchFailed(SSH_REPO_DIAGNOSTIC))
    lab.tick(11)
    failed = [line for line in lines if "launch failed on claude-cloud: LaunchFailed: " in line]
    assert len(failed) == 1
    _assert_log_redacted(failed[0])


def test_failover_log_redacts_ssh_repository_urls_and_api_keys(tmp_path: Path) -> None:
    lab = Lab(tmp_path, lanes=1, runners=("claude-cloud", "cursor-cloud"))
    lines: list[str] = []
    lab.worker.log = lines.append

    lab.fakes["claude-cloud"].launch_errors.append(RunnerOutage(SSH_REPO_DIAGNOSTIC))
    lab.enqueue(ids=1)
    lab.tick()

    moved = [line for line in lines if "; moving to cursor-cloud" in line]
    assert len(moved) == 1
    _assert_log_redacted(moved[0])


def _git_repo_with_regression(tmp_path: Path) -> tuple[Path, str, str]:
    repo_dir = tmp_path / "local-repo"
    subprocess.run(["git", "init", "-b", "main", str(repo_dir)], env=_GIT_ENV, check=True, capture_output=True)
    (repo_dir / "app.py").write_text("ok\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo_dir, env=_GIT_ENV, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "passing main"], cwd=repo_dir, env=_GIT_ENV, check=True, capture_output=True)
    m0 = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=repo_dir, env=_GIT_ENV, check=True, capture_output=True, text=True
    ).stdout.strip()
    subprocess.run(["git", "checkout", "-b", "pr"], cwd=repo_dir, env=_GIT_ENV, check=True, capture_output=True)
    (repo_dir / "app.py").write_text("broken\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo_dir, env=_GIT_ENV, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "breaking pr"], cwd=repo_dir, env=_GIT_ENV, check=True, capture_output=True)
    h1 = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=repo_dir, env=_GIT_ENV, check=True, capture_output=True, text=True
    ).stdout.strip()
    return repo_dir, m0, h1


def _run_post_merge_claim(tmp_path: Path, *, use_qa_diff: bool) -> tuple[Lab, str, str]:
    from lib.update_check import head_diff, merge_base

    repo_dir, m0, h1 = _git_repo_with_regression(tmp_path)
    gitdir = repo_dir / ".git"
    class _CommitLab(Lab):
        def report(self, row: LaneRow) -> dict | None:
            content = subprocess.run(
                ["git", "show", f"{row.commit}:app.py"],
                cwd=repo_dir,
                env=_GIT_ENV,
                check=True,
                capture_output=True,
                text=True,
            ).stdout
            outcome = "verified" if content == "ok\n" else "failed"
            return {
                "run_id": row.run_id,
                "lane": row.lane_no,
                "kind": row.kind,
                "commit": row.commit,
                "base_commit": row.base_commit,
                "method": "fallback-playwright",
                "status": "PASS" if outcome == "verified" else "ISSUES",
                "scenarios": [scenario(s_id(item), outcome) for item in row.scenarios],
            }

    lab = _CommitLab(tmp_path, lanes=1, gate="report")
    lab.run.thread.base = replace(
        lab.run.thread.base,
        factory=replace(lab.run.thread.base.factory, ship="after:maxharris1"),
        **({} if use_qa_diff else {"pr_base_sha": m0}),
    )
    lab.run.dispatcher.qa.qa_diff = (
        (lambda repo, branch, since, head: head_diff(gitdir, since, head, f"refs/heads/{branch}"))
        if use_qa_diff
        else None
    )
    lab.worker.base_commit = lambda repo, branch, head: merge_base(gitdir, head, f"refs/heads/{branch}")
    lab.run.post("r1", ready(h1, body=scenarios("qa-1")), head=h1)
    lab.run.poll()
    review = lab.run.queue.claim("codex")
    assert review is not None
    lab.run.queue.finish(review.id, owner="codex", handoff_comment_id="v1")
    lab.run.post("v1", verdict(h1, "APPROVE"))
    lab.run.poll()

    subprocess.run(["git", "checkout", "main"], cwd=repo_dir, env=_GIT_ENV, check=True, capture_output=True)
    subprocess.run(["git", "merge", "--ff-only", "pr"], cwd=repo_dir, env=_GIT_ENV, check=True, capture_output=True)
    lab.current_head = h1
    lab.run.dispatcher.record_terminal(REPO, lab.run.thread.base.ticket_id, "merged", lab.run.thread.snapshot())
    for _ in range(8):
        lab.tick()
        if lab.posted:
            break
    return lab, m0, h1


def test_a_post_merge_claim_distinguishes_a_regression(tmp_path: Path) -> None:
    lab, m0, h1 = _run_post_merge_claim(tmp_path, use_qa_diff=True)

    assert lab.run.rows("SELECT kind, commit_sha FROM qa_lanes ORDER BY lane_no") == [
        ("head", h1),
        ("base-check", m0),
    ]
    comment = lab.only_comment()
    assert "[blocking]" in comment
    assert "[follow-up]" not in comment


def test_post_merge_claim_falls_back_to_pr_base_sha_without_qa_diff(tmp_path: Path) -> None:
    lab, m0, h1 = _run_post_merge_claim(tmp_path, use_qa_diff=False)

    assert lab.run.rows("SELECT kind, commit_sha FROM qa_lanes ORDER BY lane_no") == [
        ("head", h1),
        ("base-check", m0),
    ]
    comment = lab.only_comment()
    assert "[blocking]" in comment
    assert "[follow-up]" not in comment


def test_qa_retry_preserves_persisted_base_commit(tmp_path: Path) -> None:
    from lib.update_check import HeadDiff

    run = Harness(
        tmp_path,
        qa_config(gate="block"),
        qa_diff=lambda repo, branch, since, head: HeadDiff("1" * 40, (("app.py", 2),), base_commit=BASE),
    )
    run.post("r1", ready(HEAD_A, body=scenarios("qa-1")), head=HEAD_A)
    run.poll()
    assert run.qa_jobs()[0]["base_commit"] == BASE
    run.post("q1", qa_report(HEAD_A, "BLOCKED"))
    run.poll()
    approve = run.post("v1", verdict(HEAD_A, "APPROVE"))

    run.dispatcher.qa.retry(run.thread.snapshot(), approve, HEAD_A)

    assert [job["base_commit"] for job in run.qa_jobs()] == [BASE, BASE]


STREAM_SECRET = "walrus-harbor-7731"


@pytest.fixture
def replay_root() -> Iterator[Path]:
    base = Path(tempfile.mkdtemp(prefix="qa-replay-", dir="/tmp")).resolve()
    base.chmod(0o755)
    root = base / "replay"
    root.mkdir(mode=0o755)
    root.chmod(0o755)
    (root / "qa").mkdir()
    (root / "qa").chmod(0o750)
    yield root
    shutil.rmtree(base)


class Activity:
    def __init__(self) -> None:
        self.entries: list[ActivityEntry] = []
        self.calls = 0
        self.error: Exception | None = None

    def say(self, *texts: str) -> None:
        for text in texts:
            self.entries.append(ActivityEntry(f"msg-{len(self.entries) + 1}", "assistant", text))

    def __call__(self, agent_id: str) -> list[ActivityEntry]:
        self.calls += 1
        if self.error is not None:
            raise self.error
        return list(self.entries)


def streaming_lab(tmp_path: Path, root: object | None, activity: Activity) -> Lab:
    lab = Lab(tmp_path, lanes=1)
    lab.fakes["claude-cloud"].activity = activity
    environ = {"HOME": str(tmp_path / "home"), "CURSOR_API_KEY": STREAM_SECRET}
    if root is not None:
        environ[telemetry.REPLAY_ROOT_ENV] = str(root)
    make = lab.new_worker

    def new_worker() -> QaWorker:
        worker = make()
        worker.environ = environ
        return worker

    def tick(count: int = 1) -> None:
        for _ in range(count):
            lab.worker.tick()
            lab.worker.stream_activity()
            lab.run.now[0] += 30

    lab.new_worker = new_worker
    lab.worker = new_worker()
    lab.tick = tick
    return lab


def lane_id(lab: Lab) -> str:
    return lab.run.rows("SELECT lane_id FROM qa_lanes")[0][0]


def stream_records(root: Path, lab: Lab) -> list[dict]:
    path = root / "qa" / lane_id(lab) / telemetry.REPLAY_LOG_NAME
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def lane_telemetry(lab: Lab) -> list[tuple]:
    if not lab.run.rows("SELECT name FROM sqlite_master WHERE name = ?", telemetry.TABLE):
        return []
    return lab.run.rows(f"SELECT job_id, bot, replay_dir, parent_job_id, finished_at FROM {telemetry.TABLE}")


@pytest.mark.parametrize("_qa_runner_backend", ["fake"], indirect=True)
@pytest.mark.parametrize(
    "case,stage",
    [
        ("early", "checkpoint-without-bundle"),
        ("pair", "checkpoint-without-bundle"),
        ("json", "checkpoint-without-bundle"),
        ("png", "checkpoint-without-bundle"),
        ("verdict", "checkpoint-without-bundle"),
        ("result", "checkpoint-without-bundle"),
        ("empty", "accepted-without-checkpoint"),
        ("invalid", "accepted-without-checkpoint"),
        ("unset", "accepted-observer-unavailable"),
        ("refused", "accepted-observer-unavailable"),
        ("unreadable", "accepted-observer-unavailable"),
        ("list-error", "accepted-observer-unavailable"),
        ("fetch-error", "accepted-observer-unavailable"),
    ],
)
def test_timeout_observation(tmp_path: Path, replay_root: Path, case: str, stage: str) -> None:
    from tests.test_qa_cloud_checkpoints import live_key, note, png

    lab = Lab(tmp_path, lanes=1)
    lab.worker.environ = {telemetry.REPLAY_ROOT_ENV: str(replay_root)}
    job = lab.enqueue(ids=1)
    lab.silent.add((0, 1))
    start = lab.run.now[0]
    with lab.run.queue.connect() as connection:
        connection.execute(
            "INSERT INTO qa_runs (run_id, repo, ticket_id, head, round, scope, runner, arm, job_id, state, started_at)"
            " VALUES ('run-784-claude-cloud', ?, '784', ?, 1, 'full', 'claude-cloud', 'primary', ?, 'running', ?)",
            (REPO, HEAD_A, job, start),
        )
    lab.tick()
    objects = lab.storage.objects
    raw = f"private session {STREAM_SECRET} {tmp_path}"
    if case != "early":
        lab.worker.stream_activity()
    if case not in ("empty", "invalid", "png", "verdict", "result"):
        objects[live_key("s-1.json")] = note("s-1", raw)
    if case in ("early", "pair", "png"):
        objects[live_key("s-1.png")] = png()
    if case == "early":
        lab.worker.stream_activity()
        objects.clear()
    if case == "invalid":
        objects[live_key("s-1.png")] = b"not a png"
        objects[live_key("s-2.json")] = note("s-2", raw)
    if case == "verdict":
        objects["qa/factory/run-784-claude-cloud/lane-1/" + VERDICT_NAME] = json.dumps(
            {"run_id": "run-784-claude-cloud", "lane": 1, "commit": HEAD_A}
        ).encode()
    if case == "result":
        lab.silent.clear()
        lab.unbundled.add((0, 1))

    lab.worker = lab.new_worker()
    root = {"unset": "", "refused": "relative", "unreadable": str(replay_root / "missing")}
    lab.worker.environ = {telemetry.REPLAY_ROOT_ENV: root.get(case, str(replay_root))}
    if case == "list-error":
        def fail_list(prefix: str) -> list[str]:
            raise StorageError(raw)

        lab.storage.list_keys = fail_list
    if case == "fetch-error":
        fetch = lab.storage.fetch

        def fail_fetch(key: str, dest: Path, cap: int) -> bool:
            if LIVE_DIR in key:
                raise StorageError(raw)
            return fetch(key, dest, cap)

        lab.storage.fetch = fail_fetch

    _poll_at(lab, start + 300)
    reason = "handover-timeout" if case in ("verdict", "result") else "no-result-in-time"
    assert lab.lanes() == [(0, "head", 1, "timed-out", reason, "claude-cloud")]
    assert lab.header()["result"] == "BLOCKED"
    assert lab.fakes["claude-cloud"].stopped == [lab.agent_id(1)]
    [stall] = [line for line in lab.logs if "stalled at" in line]
    assert f"stalled at {stage};" in stall
    db = lab.run.queue.path
    [saved] = load_progress(db.parent / "qa-progress")
    assert saved["observer"] == ("unavailable" if "unavailable" in stage else "available")
    assert saved["reached"] == ("CHECKPOINT" if stage == "checkpoint-without-bundle" else "RUNNER_ACCEPTED")
    if case == "early":
        assert saved["observed"]["CHECKPOINT"] == start + 30

    lab.worker = lab.new_worker()
    lab.worker.environ = {telemetry.REPLAY_ROOT_ENV: root.get(case, str(replay_root))}
    lab.worker.stream_activity()
    progress = load_progress(db.parent / "qa-progress")
    assert progress == [saved]
    until = datetime.fromtimestamp(start + 301, timezone.utc)
    report = build_diagnosis(
        load_observations_from_db(db, repo=REPO, until=until), progress,
        repo=REPO, since=datetime.fromtimestamp(start - 1, timezone.utc), until=until,
    )
    assert report.runners["claude-cloud"].stage_counts == {stage: 1}
    published = json.dumps([lab.logs, progress, report_to_dict(report), lab.only_comment()])
    for canary in ("private session", STREAM_SECRET, str(tmp_path), str(replay_root)):
        assert canary not in published


@pytest.mark.parametrize("_qa_runner_backend", ["claude-cloud"], indirect=True)
def test_launch_failure_class_is_recorded_on_the_failing_attempt(tmp_path: Path) -> None:
    lab = Lab(tmp_path, lanes=1)
    lab.enqueue(ids=1)
    link = "https://private.invalid/workspace/session_private?brief=private-text"
    lab.fakes["claude-cloud"].launch_errors.append(LaunchFailed(f"bad image {link} token=private-token"))
    lab.tick()

    [saved] = load_progress(lab.run.queue.path.parent / "qa-progress")
    assert saved["reached"] == "LAUNCH_CALLED"
    assert lab.run.rows("SELECT agent_id, state, reason FROM qa_lanes") == [(None, "gap", "launch-failed:LaunchFailed")]
    assert not lab.launched()
    assert saved.get("launch_failure") == "cli-rejected"
    assert "cli-rejected" not in str(lab.logs)
    for canary in ("private.invalid", "/workspace", "session_private", "private-text", "private-token"):
        assert canary not in json.dumps([saved, lab.logs, lab.posted])


@pytest.mark.parametrize("_qa_runner_backend", ["claude-cloud"], indirect=True)
@pytest.mark.parametrize(
    "case,stage,reason",
    [
        ("silent", "accepted-without-checkpoint", "no-result-in-time"),
        ("already-ended", "accepted-without-checkpoint", "no-result-in-time"),
        ("interrupted", "checkpoint-without-bundle", "no-result-in-time"),
        ("verdict-only", "checkpoint-without-bundle", "handover-timeout"),
        ("result-only", "checkpoint-without-bundle", "handover-timeout"),
    ],
)
def test_cloud_timeout_evidence_after_restart(
    tmp_path: Path, replay_root: Path, case: str, stage: str, reason: str,
) -> None:
    from tests.test_qa_cloud_checkpoints import live_key, note

    lab = Lab(tmp_path, lanes=1)
    env = {telemetry.REPLAY_ROOT_ENV: str(replay_root), "ORCH_QA_PROGRESS_ROOT": str(replay_root)}
    lab.worker.environ = env
    lab.enqueue(ids=2)
    lab.silent.add((0, 1))
    start = lab.run.now[0]
    lab.tick()
    runner = lab.fakes["claude-cloud"]
    agent = lab.agent_id(1)
    if case in ("already-ended", "interrupted"):
        (tmp_path / "claude-cli-state/next_stop_err").write_text(f"Error: session {agent} has already ended")
    if case == "interrupted":
        lab.storage.objects[live_key("s-1.json")] = note("s-1", STREAM_SECRET)
    lab.worker.stream_activity()
    lab.storage.objects.clear()
    if case == "verdict-only":
        lab.storage.objects["qa/factory/run-784-claude-cloud/lane-1/" + VERDICT_NAME] = json.dumps(
            {"run_id": "run-784-claude-cloud", "lane": 1, "commit": HEAD_A}
        ).encode()
    if case == "result-only":
        lab.silent.clear()
        lab.unbundled.add((0, 1))

    lab.worker = lab.new_worker()
    lab.worker.environ = env
    assert runner.status(agent) == "running"
    _poll_at(lab, start + 300)
    assert runner.status(agent) == "ended"
    assert lab.run.rows("SELECT state, reason, result IS NOT NULL FROM qa_lanes") == [
        ("timed-out", reason, case == "result-only")
    ]
    [saved] = load_progress(lab.run.queue.path.parent / "qa-progress")
    assert saved["observer"] == "available"
    if case == "interrupted":
        assert saved["observed"]["CHECKPOINT"] == start + 30
    assert any(f"stalled at {stage};" in line for line in lab.logs)
    assert lab.header()["result"] == "BLOCKED"
    assert STREAM_SECRET not in json.dumps([lab.logs, saved, lab.only_comment()])


@pytest.mark.parametrize("_qa_runner_backend", ["fake"], indirect=True)
@pytest.mark.parametrize("runner", ["claude-cloud", "cursor-cloud"])
@pytest.mark.parametrize("progress_only", [True, False], ids=["progress", "replay"])
@pytest.mark.parametrize("failure", ["list", "fetch", "vanished"])
def test_failed_checkpoint_poll_before_empty_timeout(
    tmp_path: Path, replay_root: Path, runner: str, progress_only: bool, failure: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    lab = Lab(tmp_path, lanes=1, runners=(runner,))
    env = {telemetry.REPLAY_ROOT_ENV: str(replay_root)}
    if progress_only:
        env["ORCH_QA_PROGRESS_ROOT"] = str(replay_root)
    lab.worker.environ = env
    lab.enqueue(ids=1, runner=runner)
    lab.silent.add((0, 1))
    start = lab.run.now[0]
    lab.tick()

    def list_keys(prefix: str) -> list[str]:
        if failure == "list":
            raise StorageError("list failed")
        return [prefix + "s-1.json", prefix + "s-1.png"]

    with monkeypatch.context() as transport:
        transport.setattr(lab.storage, "list_keys", list_keys)
        if failure == "fetch":
            transport.setattr(lab.storage, "fail", [StorageError("fetch failed")] * 2)
        lab.worker.stream_activity()

    lab.worker = lab.new_worker()
    lab.worker.environ = env
    _poll_at(lab, start + 300)
    [saved] = load_progress(lab.run.queue.path.parent / "qa-progress")
    assert (saved["reached"], saved["observer"]) == ("RUNNER_ACCEPTED", "unavailable")
    if progress_only:
        [row] = lab.worker._lanes(f"run-784-{runner}")
        record = _observation(lab, row)
        assert record.first_gap_at == start + 30
        assert record.gaps[-1].cause == ("list-failed" if failure == "list" else "fetch-failed")
    else:
        assert not (tmp_path / "qa-progress" / "observation").exists()
    assert any("stalled at accepted-observer-unavailable" in line for line in lab.logs)
    assert [row[3:5] for row in lab.lanes()] == [("timed-out", "no-result-in-time")]
    assert lab.header()["result"] == "BLOCKED"


@pytest.mark.parametrize("_qa_runner_backend", ["fake"], indirect=True)
def test_timeout_observation_during_older_stream_poll(tmp_path: Path, replay_root: Path) -> None:
    from tests.test_qa_cloud_checkpoints import live_key, png

    lab = Lab(tmp_path, lanes=1)
    lab.worker.environ = {telemetry.REPLAY_ROOT_ENV: str(replay_root)}
    lab.enqueue(ids=1)
    lab.silent.add((0, 1))
    start = lab.run.now[0]
    lab.tick()
    entered = threading.Event()
    release = threading.Event()
    list_keys = lab.storage.list_keys

    def first_list(prefix: str) -> list[str]:
        keys = list_keys(prefix)
        lab.storage.list_keys = list_keys
        entered.set()
        release.wait(5)
        return keys

    lab.storage.list_keys = first_list
    stream = threading.Thread(target=lab.worker.stream_activity)
    stream.start()
    try:
        assert entered.wait(2)
        lab.storage.objects[live_key("s-1.png")] = png()
        _poll_at(lab, start + 300)
        assert any("stalled at checkpoint-without-bundle" in line for line in lab.logs)
    finally:
        release.set()
        stream.join(2)
    lab.worker.stream_activity()
    assert [r["kind"] for r in stream_records(replay_root, lab)] == ["browser"]
    assert lab.run.rows("SELECT activity_polls FROM qa_lanes") == [(-1,)]


@pytest.mark.parametrize("_qa_runner_backend", ["fake"], indirect=True)
def test_timeout_observation_does_not_block_other_intake(tmp_path: Path, replay_root: Path) -> None:
    lab = Lab(tmp_path, lanes=2)
    lab.worker.environ = {telemetry.REPLAY_ROOT_ENV: str(replay_root)}
    lab.enqueue(ids=2)
    lab.silent.update({(0, 1), (1, 1)})
    start = lab.run.now[0]
    lab.tick()
    lab.silent.remove((1, 1))
    entered = threading.Event()
    release = threading.Event()
    done = threading.Event()

    def slow_list(prefix: str) -> list[str]:
        entered.set()
        release.wait(5)
        done.set()
        raise StorageError("private session")

    lab.storage.list_keys = slow_list
    try:
        _poll_at(lab, start + 300)
        assert entered.is_set() and not done.is_set()
        assert [row[3:5] for row in lab.lanes()] == [("timed-out", "no-result-in-time"), ("reported", None)]
        assert any("stalled at accepted-observer-unavailable" in line for line in lab.logs)
        assert lab.header()["result"] == "BLOCKED"
    finally:
        release.set()
        if entered.is_set():
            assert done.wait(2)


@pytest.mark.parametrize("_qa_runner_backend", ["fake"], indirect=True)
@pytest.mark.parametrize("mode", ["default", "private", "override", "symlink"])
def test_worker_service_replay_root(tmp_path: Path, replay_root: Path, mode: str) -> None:
    state = replay_root.parent / "state"
    if mode != "default":
        state.mkdir(mode=0o700 if mode == "private" else 0o750)
    config = tmp_path / "empty"
    config.touch(mode=0o600)
    orch = tmp_path / ".local/bin/orch"
    orch.parent.mkdir(parents=True)
    orch.write_text(
        '#!/bin/sh\nprintf "%s\\n" "$ORCH_REPLAY_ROOT" "$ORCH_QA_PROGRESS_ROOT" > "$HOME/root"\n'
        'touch "$ORCH_STATE_DIR/qa-worker.stopped"\n'
    )
    orch.chmod(0o700)
    env = {
        "HOME": str(tmp_path), "ORCH_STATE_DIR": str(state), "ORCH_QA_CLOUD_ENV_FILE": str(config),
        "PATH": os.environ["PATH"], "ORCH_QA_WORKER_POLL_SEC": "0.05",
    }
    default = state / "qa-replay"
    if mode == "override":
        env["ORCH_REPLAY_ROOT"] = str(replay_root)
    if mode == "symlink":
        default.symlink_to(tmp_path)
    service = Path(__file__).resolve().parents[1] / "deploy/qa-worker-service.sh"
    subprocess.run(["bash", service, "_supervise", state], env=env, check=True, timeout=10, umask=0o002)
    if mode == "default":
        assert stat.S_IMODE(state.stat().st_mode) == 0o775
    root, progress_root = (tmp_path / "root").read_text().splitlines()
    if mode == "symlink":
        assert not root and not (tmp_path / "qa").exists()
        return
    assert root == str(replay_root if mode == "override" else default)
    assert Path(root).stat().st_uid == os.geteuid()
    from tests.test_qa_cloud_checkpoints import live_key, note, png

    env = {telemetry.REPLAY_ROOT_ENV: root, "ORCH_QA_PROGRESS_ROOT": progress_root}
    lab = Lab(tmp_path, lanes=1)
    lab.worker.environ = env
    lab.enqueue(ids=1)
    lab.silent.add((0, 1))
    start = lab.run.now[0]
    lab.tick()
    lab.storage.objects[live_key("s-1.json")] = note("s-1", "private session")
    lab.storage.objects[live_key("s-1.png")] = png()
    lab.worker.stream_activity()
    [saved] = load_progress(lab.run.queue.path.parent / "qa-progress")
    assert saved["reached"] == "CHECKPOINT" and saved["observer"] == "available"
    if mode == "override":
        assert {event["kind"] for event in stream_records(replay_root, lab)} == {"scenario", "browser", "assistant"}
        return
    fetched = len(lab.storage.fetched)
    lab.worker.stream_activity()
    assert len(lab.storage.fetched) == fetched

    lab.worker = lab.new_worker()
    lab.worker.environ = env
    _poll_at(lab, start + 300)
    [saved] = load_progress(lab.run.queue.path.parent / "qa-progress")
    assert (saved["reached"], saved["observer"]) == ("CHECKPOINT", "available")
    assert any("stalled at checkpoint-without-bundle;" in line for line in lab.logs)
    assert [row[3:5] for row in lab.lanes()] == [("timed-out", "no-result-in-time")]
    lab.worker.stream_activity()
    assert lab.storage.fetched.count(live_key("s-1.json")) == 1
    assert lane_telemetry(lab) == []
    assert [path.relative_to(default) for path in default.rglob("*")] == [Path("qa")]
    assert stat.S_IMODE((default / "qa").stat().st_mode) == 0o750


@pytest.mark.parametrize("_qa_runner_backend", ["claude-cloud"], indirect=True)
def test_private_progress_beside_healthy_lane(tmp_path: Path, replay_root: Path) -> None:
    from tests.test_qa_cloud_checkpoints import live_key, note

    replay_root.parent.chmod(0o700)
    env = {telemetry.REPLAY_ROOT_ENV: str(replay_root), "ORCH_QA_PROGRESS_ROOT": str(replay_root)}
    lab = Lab(tmp_path, lanes=2)
    lab.worker.environ = env
    lab.enqueue(ids=2)
    lab.silent.update({(0, 1), (1, 1)})
    start = lab.run.now[0]
    lab.tick()
    lab.storage.objects[live_key("s-1.json")] = note("s-1", "private session")
    lab.worker.stream_activity()
    lab.silent.remove((1, 1))

    lab.worker = lab.new_worker()
    lab.worker.environ = env
    _poll_at(lab, start + 300)
    assert [row[3:5] for row in lab.lanes()] == [("timed-out", "no-result-in-time"), ("reported", None)]
    assert lab.run.rows("SELECT finished_at - started_at FROM qa_lanes WHERE state = 'timed-out'") == [(300,)]
    [stall] = [line for line in lab.logs if "stalled at" in line]
    assert "stalled at checkpoint-without-bundle;" in stall
    assert lab.header()["result"] == "BLOCKED"
    lab.worker.stream_activity()
    assert lane_telemetry(lab) == []
    assert [path.relative_to(replay_root) for path in replay_root.rglob("*")] == [Path("qa")]


def _first_live_key(runner: str, name: str) -> str:
    return lane_prefix(REPO, f"run-784-{runner}", 1) + LIVE_DIR + name


@pytest.mark.parametrize("_qa_runner_backend", ["claude-cloud", "cursor-cloud"], indirect=True)
@pytest.mark.parametrize("case", ["silent", "missing-root", "refused", "collection-error"])
def test_private_mode_boundary(tmp_path: Path, replay_root: Path, case: str) -> None:
    runner = _backend()
    lab = Lab(tmp_path, lanes=1, runners=(runner,))
    root = replay_root / "missing" if case == "missing-root" else replay_root
    if case == "refused":
        replay_root.chmod(0o770)
    lab.worker.environ = {telemetry.REPLAY_ROOT_ENV: str(root), "ORCH_QA_PROGRESS_ROOT": str(root)}
    adapter = lab.fakes[runner]
    activity = Activity()
    activity.say(STREAM_SECRET)
    adapter.activity = adapter._runner.activity if isinstance(adapter, CursorCloudApiAdapter) else activity
    lab.enqueue(ids=1, runner=runner)
    lab.silent.add((0, 1))
    start = lab.run.now[0]
    lab.tick()
    if isinstance(adapter, CursorCloudApiAdapter):
        adapter._api.set_conversation(lab.agent_id(1), [
            {"id": "msg-1", "type": "assistant_message", "text": STREAM_SECRET},
        ])
    if case == "collection-error":
        def fail_list(prefix: str) -> list[str]:
            raise StorageError(STREAM_SECRET)

        lab.storage.list_keys = fail_list
    lab.worker.stream_activity()
    _poll_at(lab, start + 300)
    lab.worker.stream_activity()

    [saved] = load_progress(lab.run.queue.path.parent / "qa-progress")
    assert saved["reached"] == "RUNNER_ACCEPTED"
    assert saved["observer"] == ("available" if case == "silent" else "unavailable")
    stage = "accepted-without-checkpoint" if case == "silent" else "accepted-observer-unavailable"
    assert any(f"stalled at {stage};" in line for line in lab.logs)
    if case == "missing-root":
        assert any("replay log off (progress directory unavailable)" in line for line in lab.logs)
    if case == "refused":
        assert any("replay log off (unsafe progress directory)" in line for line in lab.logs)
    if case in ("missing-root", "refused"):
        assert not (tmp_path / "qa-progress" / "observation").exists()
    if case == "collection-error":
        assert any("checkpoints unavailable" in line for line in lab.logs)
    assert activity.calls == 0
    if isinstance(adapter, CursorCloudApiAdapter):
        assert not any(request.path.endswith("/conversation") for request in adapter._api.requests)
    assert STREAM_SECRET not in json.dumps([saved, lab.logs, lab.only_comment()])
    assert list(replay_root.rglob("*")) == [replay_root / "qa"]
    assert lane_telemetry(lab) == []


@pytest.mark.parametrize("_qa_runner_backend", ["claude-cloud", "cursor-cloud"], indirect=True)
def test_private_checkpoint_pair_parity(tmp_path: Path, replay_root: Path) -> None:
    from tests.test_qa_cloud_checkpoints import note, png

    replay_root.parent.chmod(0o775)
    runner = _backend()
    lab = Lab(tmp_path, lanes=2, runners=(runner,))
    env = {telemetry.REPLAY_ROOT_ENV: str(replay_root), "ORCH_QA_PROGRESS_ROOT": str(replay_root)}
    lab.worker.environ = env
    lab.enqueue(ids=2, runner=runner)
    lab.silent.update({(0, 1), (1, 1)})
    start = lab.run.now[0]
    lab.tick()
    key = _first_live_key(runner, "s-1.json")
    lab.storage.objects[key] = note("s-1", STREAM_SECRET)
    lab.storage.objects[_first_live_key(runner, "s-1.png")] = png()
    lab.worker.stream_activity()
    lab.tick()
    lab.worker.stream_activity()

    progress = lab.run.queue.path.parent / "qa-progress"
    [(first,), (silent,)] = lab.run.rows("SELECT lane_id FROM qa_lanes ORDER BY lane_no")
    saved = {item["lane_id"]: item for item in load_progress(progress)}
    assert saved[first]["observer"] == "available"
    assert saved[first]["reached"] == "CHECKPOINT"
    assert saved[first]["observed"]["CHECKPOINT"] == start + 30
    assert saved[silent]["reached"] == "RUNNER_ACCEPTED"
    assert lab.storage.fetched.count(key) == 1

    lab.storage.objects.clear()
    lab.worker = lab.new_worker()
    lab.worker.environ = env
    _poll_at(lab, start + 300)
    assert lab.run.rows("SELECT state FROM qa_lanes WHERE lane_id = ?", silent) == [("running",)]
    _poll_at(lab, start + 330)
    lab.worker.stream_activity()
    after = {item["lane_id"]: item for item in load_progress(progress)}
    assert after[first]["observed"]["CHECKPOINT"] == saved[first]["observed"]["CHECKPOINT"]
    assert after[silent]["observer"] == "available"
    assert lab.run.rows("SELECT state, reason, finished_at - started_at FROM qa_lanes WHERE lane_id = ?", silent) == [
        ("timed-out", "no-result-in-time", 300)
    ]
    assert any("lane 2 " in line and "stalled at accepted-without-checkpoint;" in line for line in lab.logs)
    assert STREAM_SECRET not in json.dumps([saved, after, lab.logs, lab.only_comment()])
    assert list(replay_root.rglob("*")) == [replay_root / "qa"]
    assert lane_telemetry(lab) == []


@pytest.mark.parametrize("_qa_runner_backend", ["claude-cloud", "cursor-cloud"], indirect=True)
def test_private_checkpoint_first_seen_at_timeout_is_read_once(tmp_path: Path, replay_root: Path) -> None:
    from tests.test_qa_cloud_checkpoints import note

    replay_root.parent.chmod(0o700)
    runner = _backend()
    lab = Lab(tmp_path, lanes=1, runners=(runner,))
    lab.worker.environ = {telemetry.REPLAY_ROOT_ENV: str(replay_root), "ORCH_QA_PROGRESS_ROOT": str(replay_root)}
    lab.enqueue(ids=1, runner=runner)
    lab.silent.add((0, 1))
    start = lab.run.now[0]
    lab.tick()
    key = _first_live_key(runner, "s-1.json")
    lab.storage.objects[key] = note("s-1", "private session")
    _poll_at(lab, start + 300)
    assert [row[3:5] for row in lab.lanes()] == [("timed-out", "no-result-in-time")]
    assert any("stalled at checkpoint-without-bundle;" in line for line in lab.logs)
    lab.worker.stream_activity()
    assert lab.storage.fetched.count(key) == 1
    [row] = lab.worker._lanes(f"run-784-{runner}")
    record = _observation(lab, row)
    assert (record.counts, record.gaps, record.last_healthy_at) == ({}, (), None)
    assert record.final == qa_lane_progress.FinalProbe(start + 300, "new-receipt")
    assert lane_telemetry(lab) == []


@pytest.mark.parametrize("_qa_runner_backend", ["claude-cloud", "cursor-cloud"], indirect=True)
@pytest.mark.parametrize("ancestor", [0o700, 0o750])
@pytest.mark.parametrize("probe", ["late", "retry", "startup"])
def test_late_private_timeout_checkpoint_is_saved_after_restart(
    tmp_path: Path, replay_root: Path, ancestor: int, probe: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from lib import qa_cloud
    from tests.test_qa_cloud_checkpoints import note

    replay_root.parent.chmod(ancestor)
    env = {telemetry.REPLAY_ROOT_ENV: str(replay_root), "ORCH_QA_PROGRESS_ROOT": str(replay_root)}
    runner = _backend()
    lab = Lab(tmp_path, lanes=1, runners=(runner,))
    lab.worker.environ = env
    lab.enqueue(ids=1, runner=runner)
    lab.silent.add((0, 1))
    start = lab.run.now[0]
    lab.tick()
    lab.worker.stream_activity()

    lab.worker = lab.new_worker()
    lab.worker.environ = env
    key = _first_live_key(runner, "s-1.json")
    if probe == "startup":
        held = _first_live_key(runner, "startup/ready.json")
        lab.storage.objects[held] = json.dumps(_receipts(lab.launched()[0].brief)["ready"]).encode()
    else:
        held = key
        lab.storage.objects[key] = note("s-1", "private session")
    entered = threading.Event()
    duplicate = threading.Event()
    release = threading.Event()
    fetch = lab.storage.fetch

    def held_fetch(name: str, dest: Path, max_bytes: int) -> bool:
        if name == held and not release.is_set():
            if entered.is_set():
                duplicate.set()
                raise StorageError("503")
            entered.set()
            release.wait(5)
            if probe == "retry":
                raise OSError("interrupted")
        return fetch(name, dest, max_bytes)

    threads: list[threading.Thread] = []

    class Tracked(threading.Thread):
        def start(self) -> None:
            threads.append(self)
            super().start()

    monkeypatch.setattr(qa_cloud.threading, "Thread", Tracked)
    monkeypatch.setattr(qa_cloud, "TELEMETRY_FINISH_TIMEOUT", 0.05)
    lab.storage.fetch = held_fetch
    try:
        _poll_at(lab, start + 300)
        assert entered.wait(2)
        lab.worker.stream_activity()
        assert not duplicate.is_set()
        assert lab.run.rows("SELECT activity_polls FROM qa_lanes") == [(0,)]
    finally:
        release.set()
    for thread in threads:
        thread.join(2)
    assert [row[3:5] for row in lab.lanes()] == [("timed-out", "no-result-in-time")]
    [before_drain] = load_progress(lab.run.queue.path.parent / "qa-progress")
    assert (before_drain["reached"], before_drain["observer"]) == ("RUNNER_ACCEPTED", "unavailable")
    if probe == "startup":
        lab.storage.objects[key] = note("s-1", "private session")
    lab.worker.stream_activity()
    [saved] = load_progress(lab.run.queue.path.parent / "qa-progress")
    expected = "APP_READY" if probe == "startup" else "CHECKPOINT"
    assert saved["reached"] == expected
    assert set(saved["observed"]) == {"LAUNCH_CALLED", "RUNNER_ACCEPTED", expected}
    assert saved["observed"][expected] == start + 300
    if probe == "startup":
        recorder = qa_lane_progress.ProgressRecorder(lab.run.queue.path.parent / "qa-progress")
        attempt = qa_lane_progress.Attempt(saved["lane_id"], saved["run_id"], 1, runner)
        assert recorder.load_late(attempt)[Milestone.CHECKPOINT].closing == "absent"
    assert lab.storage.fetched.count(key) == 1
    assert lab.run.rows("SELECT activity_polls FROM qa_lanes") == [(-1,)]
    assert lane_telemetry(lab) == []
    assert [path.relative_to(replay_root) for path in replay_root.rglob("*")] == [Path("qa")]


def test_lane_activity_is_appended_once_across_ticks_and_a_restart(tmp_path: Path, replay_root: Path) -> None:
    activity = Activity()
    lab = streaming_lab(tmp_path, replay_root, activity)
    lab.enqueue(ids=1)
    lab.silent.add((0, 1))
    activity.say("opening the page", "the title shows")
    lab.tick()
    activity.say("saving the screenshot")
    lab.tick(2)
    lab.worker = lab.new_worker()
    activity.say("uploading the bundle")
    lab.tick(2)

    records = stream_records(replay_root, lab)
    assert [(r["seq"], r["kind"], r["text"]) for r in records] == [
        (1, "assistant", "opening the page"),
        (2, "assistant", "the title shows"),
        (3, "assistant", "saving the screenshot"),
        (4, "assistant", "uploading the bundle"),
    ]
    assert activity.calls == 5


def test_lane_activity_is_scrubbed_before_it_is_written(tmp_path: Path, replay_root: Path) -> None:
    activity = Activity()
    lab = streaming_lab(tmp_path, replay_root, activity)
    lab.enqueue(ids=1)
    lab.silent.add((0, 1))
    activity.say(f"logged in with {STREAM_SECRET} on the page")
    lab.tick()

    path = replay_root / "qa" / lane_id(lab) / telemetry.REPLAY_LOG_NAME
    assert STREAM_SECRET not in path.read_text(encoding="utf-8")
    assert stream_records(replay_root, lab)[0]["text"] == "logged in with [redacted-env] on the page"


def test_a_streaming_worker_repr_holds_no_environment_value(tmp_path: Path, replay_root: Path) -> None:
    activity = Activity()
    lab = streaming_lab(tmp_path, replay_root, activity)
    lab.enqueue(ids=1)
    lab.silent.add((0, 1))
    activity.say("opening the page")
    lab.tick()

    assert lab.worker._streams
    assert STREAM_SECRET not in repr(lab.worker)


def test_no_stream_or_row_without_a_replay_root(tmp_path: Path, replay_root: Path) -> None:
    activity = Activity()
    lab = streaming_lab(tmp_path, None, activity)
    lab.enqueue(ids=1)
    lab.silent.add((0, 1))
    activity.say("opening the page")
    lab.tick(2)

    assert activity.calls == 0
    assert list((replay_root / "qa").iterdir()) == []
    assert lane_telemetry(lab) == []


def test_lane_row_carries_the_replay_dir_and_finishes_with_the_lane(tmp_path: Path, replay_root: Path) -> None:
    activity = Activity()
    lab = streaming_lab(tmp_path, replay_root, activity)
    job = lab.enqueue(ids=1)
    lab.silent.add((0, 1))
    activity.say("opening the page")
    lab.tick()
    lane = lane_id(lab)

    assert lane_telemetry(lab) == [(lane, "qa", str(replay_root / "qa" / lane), job, None)]

    lab.silent.clear()
    lab.tick()

    finished = lab.run.rows("SELECT finished_at FROM qa_lanes")[0][0]
    assert lab.lanes()[0][3] == "reported"
    assert lane_telemetry(lab) == [(lane, "qa", str(replay_root / "qa" / lane), job, finished)]


@pytest.mark.parametrize("refusal", ["relative", "missing bot dir"])
def test_a_refused_replay_root_is_one_log_line_and_no_stream(
    tmp_path: Path, replay_root: Path, refusal: str
) -> None:
    activity = Activity()
    if refusal == "missing bot dir":
        (replay_root / "qa").rmdir()
        root: object = replay_root
    else:
        root = "relative/replay"
    lab = streaming_lab(tmp_path, root, activity)
    lab.enqueue(ids=1)
    lab.silent.add((0, 1))
    activity.say("opening the page")
    lab.tick(3)

    off = [line for line in lab.logs if "replay log off" in line]
    assert len(off) == 1, lab.logs
    assert not (replay_root / "qa" / lane_id(lab)).exists()
    assert lane_telemetry(lab) == []
    assert lab.lanes()[0][3] == "running"


def test_an_activity_error_leaves_the_lane_outcome_and_heartbeat_unchanged(
    tmp_path: Path, replay_root: Path
) -> None:
    plain = Lab(tmp_path / "plain", lanes=1)
    plain_job = plain.enqueue(ids=1)
    plain.silent.add((0, 1))
    plain.tick(2)

    activity = Activity()
    activity.error = RuntimeError("conversation fetch broke")
    broken = streaming_lab(tmp_path / "broken", replay_root, activity)
    broken_job = broken.enqueue(ids=1)
    broken.silent.add((0, 1))
    broken.tick(2)

    heartbeat = "SELECT state, last_activity_at FROM jobs WHERE id = ?"
    assert broken.run.rows(heartbeat, broken_job) == plain.run.rows(heartbeat, plain_job)
    assert [line for line in broken.logs if "activity stream" in line] == [
        "qa lane 1 of run-784-claude-cloud: activity stream: RuntimeError: conversation fetch broke"
    ] * 2

    plain.silent.clear()
    broken.silent.clear()
    plain.tick(2)
    broken.tick(2)

    assert broken.lanes() == plain.lanes()
    assert broken.only_comment() == plain.only_comment()


def test_distinct_entry_ids_that_scrub_alike_are_both_written(tmp_path: Path, replay_root: Path) -> None:
    activity = Activity()
    lab = streaming_lab(tmp_path, replay_root, activity)
    lab.enqueue(ids=1)
    lab.silent.add((0, 1))
    first, second = "36d6f6b4-d169-49ab-a245-659c4e3d689e", "9a675890-c7e5-4dc8-ad07-237351597b70"
    activity.entries = [ActivityEntry(first, "assistant", "first"), ActivityEntry(second, "assistant", "second")]
    lab.tick(2)
    lab.worker = lab.new_worker()
    lab.tick()

    records = stream_records(replay_root, lab)
    assert [(r["seq"], r["text"]) for r in records] == [(1, "first"), (2, "second")]
    raw = (replay_root / "qa" / lane_id(lab) / telemetry.REPLAY_LOG_NAME).read_text(encoding="utf-8")
    assert first not in raw and second not in raw


def fail_writes(monkeypatch: pytest.MonkeyPatch, *, short: int | None = None) -> Callable[[], None]:
    real = os.write
    state = {"on": True, "short": short}

    def write(fd: int, data: bytes) -> int:
        if not state["on"]:
            return real(fd, data)
        if state["short"] is not None:
            count, state["short"] = state["short"], None
            return real(fd, bytes(data)[:count])
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(telemetry.os, "write", write)
    return lambda: state.update(on=False)


def test_a_failed_write_does_not_stop_later_ticks_from_appending(
    tmp_path: Path, replay_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    activity = Activity()
    lab = streaming_lab(tmp_path, replay_root, activity)
    lab.enqueue(ids=1)
    lab.silent.add((0, 1))
    activity.say("first")
    lab.tick()
    activity.say("second")
    recover = fail_writes(monkeypatch)
    lab.tick()
    recover()
    activity.say("third")
    lab.tick(2)

    assert [(r["seq"], r["text"]) for r in stream_records(replay_root, lab)] == [
        (1, "first"), (2, "second"), (3, "third"),
    ]
    assert activity.calls == 4


def test_a_torn_write_is_repaired_before_a_restarted_worker_appends(
    tmp_path: Path, replay_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    activity = Activity()
    lab = streaming_lab(tmp_path, replay_root, activity)
    lab.enqueue(ids=1)
    lab.silent.add((0, 1))
    activity.say("first")
    lab.tick()
    activity.say("second")
    recover = fail_writes(monkeypatch, short=16)
    lab.tick()
    recover()
    lab.worker = lab.new_worker()
    activity.say("third")
    lab.tick(2)

    assert [(r["seq"], r["text"]) for r in stream_records(replay_root, lab)] == [
        (1, "first"), (2, "second"), (3, "third"),
    ]


def test_lane_telemetry_finishes_after_the_qa_job_is_done(tmp_path: Path, replay_root: Path) -> None:
    activity = Activity()
    lab = streaming_lab(tmp_path, replay_root, activity)
    job = lab.enqueue(ids=1)
    lab.silent.add((0, 1))
    activity.say("opening the page")
    lab.tick()
    with sqlite3.connect(lab.run.queue.path) as connection:
        connection.execute(
            f"CREATE TRIGGER block BEFORE UPDATE OF finished_at ON {telemetry.TABLE} "
            "BEGIN SELECT RAISE(FAIL, 'blocked'); END"
        )
    lab.silent.clear()
    lab.tick(2)
    lane = lane_id(lab)
    finished = lab.run.rows("SELECT finished_at FROM qa_lanes")[0][0]
    assert lab.run.rows("SELECT state FROM jobs WHERE id = ?", job) == [("done",)]
    assert lab.lanes()[0][3] == "reported"
    assert not lab.worker._streams
    with sqlite3.connect(lab.run.queue.path) as connection:
        connection.execute("DROP TRIGGER block")
    lab.tick()

    assert lane_telemetry(lab) == [(lane, "qa", str(replay_root / "qa" / lane), job, finished)]


def test_a_written_replay_stays_discoverable_when_its_first_row_write_fails(
    tmp_path: Path, replay_root: Path
) -> None:
    activity = Activity()
    lab = streaming_lab(tmp_path, replay_root, activity)
    job = lab.enqueue(ids=1)
    activity.say("final evidence")
    with sqlite3.connect(lab.run.queue.path) as connection:
        telemetry.ensure_table(connection)
        connection.execute(
            f"CREATE TRIGGER transient BEFORE INSERT ON {telemetry.TABLE} BEGIN SELECT RAISE(FAIL, 'busy'); END"
        )
    lab.tick()
    assert lab.lanes()[0][3] == "reported"
    with sqlite3.connect(lab.run.queue.path) as connection:
        connection.execute("DROP TRIGGER transient")
    lab.tick(2)
    lab.worker = lab.new_worker()
    lab.tick(2)

    lane = lane_id(lab)
    finished = lab.run.rows("SELECT finished_at FROM qa_lanes")[0][0]
    assert lab.run.rows("SELECT state FROM jobs WHERE id = ?", job) == [("done",)]
    assert [r["text"] for r in stream_records(replay_root, lab)] == ["final evidence"]
    assert lane_telemetry(lab) == [(lane, "qa", str(replay_root / "qa" / lane), job, finished)]


@pytest.mark.parametrize("replay", [False, True])
def test_a_failing_telemetry_table_does_not_stop_qa_startup(
    tmp_path: Path, replay_root: Path, monkeypatch: pytest.MonkeyPatch, replay: bool
) -> None:
    def full(connection: sqlite3.Connection) -> None:
        raise sqlite3.OperationalError("database or disk is full")

    monkeypatch.setattr(telemetry, "ensure_table", full)
    activity = Activity()
    lab = streaming_lab(tmp_path, replay_root if replay else None, activity)
    job = lab.enqueue(ids=1)
    lab.tick(2)

    assert lab.lanes()[0][3] == "reported"
    assert lab.run.rows("SELECT state FROM jobs WHERE id = ?", job) == [("done",)]
    streams = [line for line in lab.logs if "qa activity" in line]
    assert len(streams) == replay
    assert all("(stage telemetry-table, OperationalError)" in line for line in streams)
    assert not any("disk is full" in line for line in lab.logs)


def test_a_slow_failing_activity_poll_does_not_move_the_lane_watch_or_heartbeat(
    tmp_path: Path, replay_root: Path
) -> None:
    plain = Lab(tmp_path / "plain", lanes=1)
    slow = streaming_lab(tmp_path / "slow", replay_root, Activity())
    calls: list[float] = []

    def slow_fetch(agent_id: str) -> list[ActivityEntry]:
        calls.append(slow.run.now[0])
        slow.run.now[0] += 10
        raise TimeoutError("conversation fetch timed out")

    slow.fakes["claude-cloud"].activity = slow_fetch
    heartbeat = "SELECT state, last_activity_at FROM jobs WHERE id = ?"
    jobs, seen = {}, {}
    for name, lab in (("plain", plain), ("slow", slow)):
        jobs[name] = lab.enqueue(ids=1)
        lab.silent.add((0, 1))
        lab.worker.tick()
        started = lab.run.rows("SELECT started_at FROM qa_lanes")[0][0]
        lab.run.now[0] = started + 280
        seen[name] = []
        while lab.run.rows("SELECT state FROM jobs WHERE id = ?", jobs[name]) == [("running",)]:
            if lab.run.now[0] >= started + 309:
                _upload_pass_bundle(lab, "qa/factory/run-784-claude-cloud/lane-1/", at=started + 299)
            lab.worker.tick()
            seen[name].append((lab.run.now[0] - started, lab.lanes()[0][3], lab.run.rows(heartbeat, jobs[name])))
            lab.run.now[0] += 15

    assert seen["slow"] == seen["plain"]
    assert [(at, state) for at, state, _ in seen["slow"]] == [(280, "running"), (295, "running"), (310, "reported")]
    assert calls == []
    assert slow.header()["result"] == plain.header()["result"] == "PASS"

    slow.worker.stream_activity()
    assert len(calls) == len(seen["slow"]) + 1
    assert [line for line in slow.logs if "activity stream" in line] == [
        "qa lane 1 of run-784-claude-cloud: activity stream: TimeoutError: conversation fetch timed out"
    ] * len(calls)


def test_every_running_tick_polls_even_while_an_earlier_poll_is_running(tmp_path: Path, replay_root: Path) -> None:
    activity = Activity()
    lab = streaming_lab(tmp_path, replay_root, activity)
    lab.enqueue(ids=1)
    lab.silent.add((0, 1))
    calls: list[float] = []

    def held(agent_id: str) -> list[ActivityEntry]:
        calls.append(lab.run.now[0])
        if len(calls) == 1:
            for _ in range(3):
                lab.run.now[0] += 15
                lab.worker.tick()
        return activity(agent_id)

    lab.fakes["claude-cloud"].activity = held
    lab.worker.tick()
    lab.worker.stream_activity()
    lab.worker.stream_activity()

    assert len(calls) == 4
    assert lab.lanes()[0][3] == "running"


@pytest.mark.parametrize("silent_first", [True, False])
def test_a_pending_poll_survives_a_worker_restart(
    tmp_path: Path, replay_root: Path, silent_first: bool
) -> None:
    activity = Activity()
    lab = streaming_lab(tmp_path, replay_root, activity)
    job = lab.enqueue(ids=1)
    expected = ["final message"]
    if silent_first:
        lab.silent.add((0, 1))
        activity.say("start")
        lab.tick()
        lab.silent.clear()
        expected = ["start", "final message"]
    activity.say("final message")
    lab.worker.tick()
    assert lab.lanes()[0][3] == "reported"
    lab.worker = lab.new_worker()
    lab.tick(2)

    lane = lane_id(lab)
    finished = lab.run.rows("SELECT finished_at FROM qa_lanes")[0][0]
    assert [r["text"] for r in stream_records(replay_root, lab)] == expected
    assert lane_telemetry(lab) == [(lane, "qa", str(replay_root / "qa" / lane), job, finished)]


def test_a_locked_telemetry_table_keeps_the_pending_poll(
    tmp_path: Path, replay_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = telemetry.ensure_table
    locked = [True]

    def ensure_table(connection: sqlite3.Connection) -> None:
        if locked[0]:
            raise sqlite3.OperationalError("database is locked")
        real(connection)

    monkeypatch.setattr(telemetry, "ensure_table", ensure_table)
    activity = Activity()
    lab = streaming_lab(tmp_path, replay_root, activity)
    job = lab.enqueue(ids=1)
    activity.say("final evidence")
    lab.tick()
    assert lab.lanes()[0][3] == "reported"
    locked[0] = False
    lab.tick(2)

    lane = lane_id(lab)
    finished = lab.run.rows("SELECT finished_at FROM qa_lanes")[0][0]
    assert [r["text"] for r in stream_records(replay_root, lab)] == ["final evidence"]
    assert lane_telemetry(lab) == [(lane, "qa", str(replay_root / "qa" / lane), job, finished)]
    missed, resumed = [line for line in lab.logs if "qa activity" in line]
    assert re.fullmatch(
        r"qa activity streams: poll missed at \S+Z \(stage telemetry-table, OperationalError\); 1 attempt unobserved",
        missed,
    )
    assert re.fullmatch(r"qa activity streams: polls resumed at \S+Z after 1 missed since \S+Z", resumed)


@pytest.mark.parametrize("closes_at", ["connect", "read"])
def test_a_poll_owed_while_recovery_starts_is_made_before_the_replay_finishes(
    tmp_path: Path, replay_root: Path, monkeypatch: pytest.MonkeyPatch, closes_at: str
) -> None:
    activity = Activity()
    lab = streaming_lab(tmp_path, replay_root, activity)

    def evidence_on_second_call(agent_id: str) -> list[ActivityEntry]:
        if activity.calls == 1:
            activity.say("final evidence")
        return activity(agent_id)

    lab.fakes["claude-cloud"].activity = evidence_on_second_call
    lab.enqueue(ids=1)
    lab.silent.add((0, 1))
    lab.worker.tick()
    monkeypatch.setattr(queue_module, "BUSY_TIMEOUT_SECONDS", 0.02)
    with closing(sqlite3.connect(lab.run.queue.path, timeout=0.02, isolation_level=None)) as holder:
        holder.execute("BEGIN IMMEDIATE")
        lab.worker.stream_activity()
        lab.worker.stream_activity()
        holder.rollback()
    monkeypatch.undo()
    assert activity.calls == 0

    connect = lab.run.queue._connect
    paused, resume = threading.Event(), threading.Event()

    def pause() -> None:
        paused.set()
        assert resume.wait(10)

    def pausing_connect() -> sqlite3.Connection:
        if closes_at == "connect" and not paused.is_set():
            pause()
        connection = connect()
        if closes_at == "read":
            connection.set_trace_callback(
                lambda statement: statement.lstrip().startswith("SELECT l.*") and not paused.is_set() and pause()
            )
        return connection

    lab.run.queue._connect = pausing_connect
    recovery = threading.Thread(target=lab.worker.stream_activity)
    recovery.start()
    assert paused.wait(10)
    lab.silent.clear()
    lab.worker.tick()
    assert lab.lanes()[0][3] == "reported"
    resume.set()
    recovery.join(10)
    lab.run.queue._connect = connect
    lab.worker.stream_activity()
    lab.worker.stream_activity()

    assert activity.calls == 2
    assert [r["text"] for r in stream_records(replay_root, lab)] == ["final evidence"]
    assert lab.run.rows("SELECT activity_polls FROM qa_lanes") == [(-1,)]


def test_a_replay_finishes_only_after_a_poll_that_started_after_the_lane_closed(
    tmp_path: Path, replay_root: Path
) -> None:
    activity = Activity()
    lab = streaming_lab(tmp_path, replay_root, activity)
    lab.enqueue(ids=1)
    lab.silent.add((0, 1))
    activity.say("first")
    lab.tick()

    def closes_during_poll(agent_id: str) -> list[ActivityEntry]:
        seen = activity(agent_id)
        lab.fakes["claude-cloud"].activity = activity
        activity.say("final")
        lab.silent.clear()
        lab.worker.tick()
        return seen

    lab.fakes["claude-cloud"].activity = closes_during_poll
    lab.worker.tick()
    lab.worker.stream_activity()
    assert lab.lanes()[0][3] == "reported"
    assert [r["text"] for r in stream_records(replay_root, lab)] == ["first"]
    assert [row[4] for row in lane_telemetry(lab)] == [None]

    lab.worker.stream_activity()
    finished = lab.run.rows("SELECT finished_at FROM qa_lanes")[0][0]
    assert [r["text"] for r in stream_records(replay_root, lab)] == ["first", "final"]
    assert [row[4] for row in lane_telemetry(lab)] == [finished]


def test_owing_a_poll_does_not_wait_on_the_database_before_the_lane_watch(tmp_path: Path, replay_root: Path) -> None:
    plain = Lab(tmp_path / "plain", lanes=1)
    activity = Activity()
    owed = streaming_lab(tmp_path / "owed", replay_root, activity)
    activity.say("the title shows")
    seen = {}
    for name, lab in (("plain", plain), ("owed", owed)):
        job = lab.enqueue(ids=1)
        lab.silent.add((0, 1))
        lab.worker.tick()
        started = lab.run.rows("SELECT started_at FROM qa_lanes")[0][0]
        connect = lab.run.queue._connect

        def contended(connect: Callable[[], sqlite3.Connection] = connect, lab: Lab = lab) -> sqlite3.Connection:
            connection = connect()

            def wait_for_the_lock(statement: str) -> None:
                if statement.lstrip().upper().startswith(("UPDATE", "INSERT", "DELETE", "BEGIN IMMEDIATE")):
                    lab.run.now[0] += 2

            connection.set_trace_callback(wait_for_the_lock)
            return connection

        lab.run.queue._connect = contended
        lab.run.now[0] = started + 299
        seen[name] = []
        for tick in range(3):
            lab.worker.tick()
            seen[name].append((lab.lanes()[0][3], lab.run.rows("SELECT state FROM jobs WHERE id = ?", job)))
            if tick == 0:
                _upload_pass_bundle(lab, "qa/factory/run-784-claude-cloud/lane-1/", at=started + 300)

    assert seen["owed"] == seen["plain"]
    assert seen["owed"][0] == ("running", [("running",)])
    assert owed.header()["result"] == plain.header()["result"] == "PASS"
    assert activity.calls == 0

    owed.worker.stream_activity()
    assert activity.calls == 3
    assert [r["text"] for r in stream_records(replay_root, owed)] == ["the title shows"]
    assert [row[4] for row in lane_telemetry(owed)] == [owed.run.rows("SELECT finished_at FROM qa_lanes")[0][0]]


def test_a_lane_running_before_streaming_was_enabled_is_polled_and_finished_when_it_closes_on_its_first_tick(
    tmp_path: Path, replay_root: Path
) -> None:
    activity = Activity()
    lab = streaming_lab(tmp_path, None, activity)
    lab.enqueue(ids=1)
    lab.silent.add((0, 1))
    lab.tick()
    assert lab.run.rows("SELECT state, activity_polls FROM qa_lanes") == [("running", None)]

    lab.worker.environ[telemetry.REPLAY_ROOT_ENV] = str(replay_root)
    lab.worker = lab.new_worker()
    activity.say("last evidence")
    lab.silent.clear()
    lab.tick(3)

    assert lab.lanes()[0][3] == "reported"
    assert activity.calls == 1
    assert [r["text"] for r in stream_records(replay_root, lab)] == ["last evidence"]
    finished = lab.run.rows("SELECT finished_at FROM qa_lanes")[0][0]
    assert [(row[0], row[4]) for row in lane_telemetry(lab)] == [(lane_id(lab), finished)]


def test_a_lane_running_before_streaming_was_enabled_keeps_its_poll_when_the_worker_restarts_after_it_closes(
    tmp_path: Path, replay_root: Path
) -> None:
    activity = Activity()
    lab = streaming_lab(tmp_path, None, activity)
    lab.enqueue(ids=1)
    lab.silent.add((0, 1))
    lab.tick()
    assert lab.run.rows("SELECT state, activity_polls FROM qa_lanes") == [("running", None)]

    lab.worker.environ[telemetry.REPLAY_ROOT_ENV] = str(replay_root)
    lab.worker = lab.new_worker()
    activity.say("last evidence")
    lab.silent.clear()
    lab.worker.tick()
    assert lab.lanes()[0][3] == "reported"
    lab.worker = lab.new_worker()
    lab.tick(3)

    assert activity.calls == 1
    assert [r["text"] for r in stream_records(replay_root, lab)] == ["last evidence"]
    finished = lab.run.rows("SELECT finished_at FROM qa_lanes")[0][0]
    assert [(row[0], row[4]) for row in lane_telemetry(lab)] == [(lane_id(lab), finished)]


def test_a_poll_owed_after_a_replay_finished_does_not_reopen_it(tmp_path: Path, replay_root: Path) -> None:
    activity = Activity()
    lab = streaming_lab(tmp_path, replay_root, activity)
    lab.enqueue(ids=1)
    lab.silent.add((0, 1))
    activity.say("first")
    lab.tick()
    row = lab.worker._lanes(lab.run.rows("SELECT run_id FROM qa_lanes")[0][0])[0]
    lab.silent.clear()
    lab.tick(2)
    assert lab.lanes()[0][3] == "reported"
    calls = activity.calls
    finished = lane_telemetry(lab)

    lab.worker._owe_activity(row)
    activity.say("after the end")
    lab.tick(2)

    assert activity.calls == calls
    assert [r["text"] for r in stream_records(replay_root, lab)] == ["first"]
    assert lane_telemetry(lab) == finished


def _wait_until(predicate: Callable[[], bool], *, timeout: float = 2.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.01)
    assert predicate()


def _rotating_log_text(path: Path) -> str:
    # The writer rotates with os.replace and then reopens, so the path is briefly absent.
    try:
        return path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return ""


def _claude_stream_lines(*events: dict) -> bytes:
    return b"".join((json.dumps(event) + "\n").encode("utf-8") for event in events)


class _FakeLogProc:
    def __init__(
        self,
        stdout: object,
        *,
        on_terminate: Callable[[], None] | None = None,
        ignore_signals: bool = False,
        already_exited: bool = False,
    ) -> None:
        self.stdout = stdout
        self._on_terminate = on_terminate
        self._ignore_signals = ignore_signals
        self.returncode: int | None = 0 if already_exited else None
        self.terminated = 0
        self.killed = 0

    def poll(self) -> int | None:
        return self.returncode

    def terminate(self) -> None:
        self.terminated += 1
        if not self._ignore_signals:
            self.returncode = -15
            if self._on_terminate is not None:
                self._on_terminate()

    def kill(self) -> None:
        self.killed += 1
        if not self._ignore_signals:
            self.returncode = -9
            if self._on_terminate is not None:
                self._on_terminate()

    def wait(self, timeout: float | None = None) -> int:
        if self.returncode is not None:
            return self.returncode
        if timeout is not None:
            time.sleep(timeout)
            raise subprocess.TimeoutExpired(["docker", "logs", "-f"], timeout)
        return 0


class _BlockingStream:
    def __init__(self, release: threading.Event, *, initial: bytes = b"") -> None:
        self._release = release
        self._initial = io.BytesIO(initial)
        self.closed = False

    def readline(self, limit: int = -1) -> bytes:
        chunk = self._initial.readline(limit)
        if chunk:
            return chunk
        self._release.wait(timeout=5.0)
        return b""

    def close(self) -> None:
        self.closed = True


class _ExplodingStream:
    def __init__(self, lines: list[bytes], error: Exception) -> None:
        self._lines = list(lines)
        self._error = error
        self.closed = False

    def readline(self, limit: int = -1) -> bytes:
        if self._lines:
            return self._lines.pop(0)
        raise self._error

    def close(self) -> None:
        self.closed = True


class _FakeLocalDockerRunner(FakeRunner):
    def __init__(
        self,
        stream_factory: Callable[[str], object],
        *,
        on_stop: Callable[[str], None] | None = None,
    ) -> None:
        super().__init__("local-docker")
        self._stream_factory = stream_factory
        self._on_stop = on_stop
        self.open_log_stream_calls: list[str] = []

    def open_log_stream(self, agent_id: str) -> object:
        self.open_log_stream_calls.append(agent_id)
        return self._stream_factory(agent_id)

    def stop(self, agent_id: str) -> None:
        if self._on_stop is not None:
            self._on_stop(agent_id)
        super().stop(agent_id)


class _LocalDockerLab(Lab):
    def __init__(
        self,
        tmp_path: Path,
        runner: _FakeLocalDockerRunner,
        *,
        environ: Mapping[str, str],
        lanes: int = 1,
    ) -> None:
        self._local_runner = runner
        self._worker_environ = dict(environ)
        super().__init__(tmp_path, lanes=lanes)
        qa = replace(
            self.run.thread.base.factory.qa,
            runners=(QaRunner("local-docker", "playwright:latest"),),
        )
        self.run.thread.base = replace(
            self.run.thread.base,
            factory=replace(self.run.thread.base.factory, qa=qa),
        )
        self.fakes = {"local-docker": runner}
        self.worker = self.new_worker()

    def new_worker(self) -> QaWorker:
        return QaWorker(
            self.run.queue,
            runners=self.fakes,
            factory=lambda repo: self.run.thread.base.factory,
            base_commit=lambda repo, branch, head: BASE,
            post=self.post,
            storage=lambda repo: self.storage,
            max_cloud_lanes=self.cap,
            shares_usage_with=self.shares_usage_with,
            log=self.logs.append,
            evidence=self.evidence,
            head=lambda repo, pr: self.current_head,
            linear=self.linear,
            environ=self._worker_environ,
        )

    def telemetry_row(self, lane_id: str) -> dict | None:
        with self.run.queue.connect() as connection:
            try:
                row = connection.execute(
                    f"SELECT * FROM {telemetry.TABLE} WHERE job_id = ?", (lane_id,)
                ).fetchone()
            except sqlite3.OperationalError:
                return None
        return None if row is None else dict(row)

    def lane_id(self) -> str:
        rows = self.run.rows("SELECT lane_id FROM qa_lanes ORDER BY lane_no")
        assert rows
        return str(rows[0][0])


@pytest.fixture
def _local_docker_replay_root() -> Iterator[Path]:
    base = Path(tempfile.mkdtemp(prefix="qa-replay-", dir="/tmp")).resolve()
    base.chmod(0o755)
    root = base / "replay"
    root.mkdir()
    root.chmod(0o755)
    qa_dir = root / "qa"
    qa_dir.mkdir()
    qa_dir.chmod(0o750)
    try:
        yield root
    finally:
        shutil.rmtree(base)


def _skip_non_fake_local_docker() -> None:
    if _backend() != "fake":
        pytest.skip("local-docker telemetry does not vary by cloud backend")


def test_local_docker_lane_gets_no_startup_receipts(tmp_path: Path, _local_docker_replay_root: Path) -> None:
    _skip_non_fake_local_docker()
    runner = _FakeLocalDockerRunner(lambda agent_id: _FakeLogProc(io.BytesIO(b"")))
    lab = _LocalDockerLab(tmp_path, runner, environ={telemetry.REPLAY_ROOT_ENV: str(_local_docker_replay_root)})
    lab.enqueue(ids=1, runner="local-docker")
    lab.tick()

    [lane] = runner.launched
    assert _receipts(lane.brief) == {} and "--max-time 10" not in lane.brief
    assert not any(STARTUP_DIR in key for _, key, _ in lab.storage.signed)


def test_local_docker_telemetry_streams_live_scrubbed_replay_and_finalizes_before_stop(
    tmp_path: Path,
    _local_docker_replay_root: Path,
) -> None:
    _skip_non_fake_local_docker()
    r_fd, w_fd = os.pipe()
    reader = os.fdopen(r_fd, "rb", buffering=0)
    writer = os.fdopen(w_fd, "wb", buffering=0)
    stop_snapshots: list[dict | None] = []
    secret = "super-secret-qa-token-xyz"
    state_dir = tmp_path / "shared-worker-state"

    def close_writer() -> None:
        if not writer.closed:
            writer.close()

    proc = _FakeLogProc(reader, on_terminate=close_writer)
    lab: _LocalDockerLab

    def on_stop(agent_id: str) -> None:
        stop_snapshots.append(lab.telemetry_row(lab.lane_id()))

    runner = _FakeLocalDockerRunner(lambda agent_id: proc, on_stop=on_stop)
    lab = _LocalDockerLab(
        tmp_path,
        runner,
        environ={
            telemetry.REPLAY_ROOT_ENV: str(_local_docker_replay_root),
            telemetry.STATE_DIR_ENV: str(state_dir),
            "QA_API_TOKEN": secret,
        },
    )
    lab.silent.add((0, 1))
    job_id = lab.enqueue(ids=1, runner="local-docker")

    try:
        lab.tick()
        lane_id = lab.lane_id()
        writer.write(
            _claude_stream_lines(
                {"type": "system", "subtype": "init", "model": "claude-sonnet-4-6"},
                {
                    "type": "assistant",
                    "message": {
                        "id": "msg_1",
                        "role": "assistant",
                        "content": [{"type": "text", "text": f"Testing login with {secret}"}],
                        "usage": {"input_tokens": 120, "cache_read_input_tokens": 20, "output_tokens": 45},
                    },
                },
                {
                    "type": "assistant",
                    "message": {
                        "id": "msg_2",
                        "role": "assistant",
                        "content": [
                            {"type": "tool_use", "id": "tu_1", "name": "Bash", "input": {"command": "pytest"}}
                        ],
                    },
                },
                {
                    "type": "user",
                    "message": {
                        "role": "user",
                        "content": [{"type": "tool_result", "tool_use_id": "tu_1", "content": "2 passed", "is_error": False}],
                    },
                },
            )
        )
        stream_path = _local_docker_replay_root / "qa" / lane_id / telemetry.REPLAY_LOG_NAME
        _wait_until(lambda: stream_path.exists() and len(stream_path.read_text(encoding="utf-8").splitlines()) >= 3)
        lab.tick()

        live_row = lab.telemetry_row(lane_id)
        assert live_row is not None
        assert live_row["job_id"] == lane_id
        assert live_row["parent_job_id"] == job_id
        assert live_row["bot"] == "qa"
        assert live_row["harness"] == "claude"
        assert live_row["replay_dir"] == str((_local_docker_replay_root / "qa" / lane_id).resolve())
        assert live_row["events"] >= 4
        assert live_row["turns"] >= 1
        assert live_row["finished_at"] is None
        assert not (state_dir / telemetry.RAW_LOG_NAME).exists()

        replay_text = stream_path.read_text(encoding="utf-8")
        assert secret not in replay_text
        assert telemetry.HIDDEN in replay_text
        replay_kinds = [json.loads(line)["kind"] for line in replay_text.splitlines()]
        assert "assistant" in replay_kinds
        assert "tool_start" in replay_kinds
        assert "tool_end" in replay_kinds

        writer.write(
            _claude_stream_lines(
                {
                    "type": "result",
                    "subtype": "success",
                    "is_error": False,
                    "result": "Verified.",
                    "usage": {"input_tokens": 200, "cache_read_input_tokens": 50, "output_tokens": 80},
                }
            )
        )
        writer.close()
        lab.silent.discard((0, 1))
        lab.tick(2)

        assert lab.header()["result"] == "PASS"
        assert len(stop_snapshots) == 1
        assert stop_snapshots[0] is not None
        assert stop_snapshots[0]["finished_at"] is not None
        assert not [
            line for line in lab.logs if "exited with code" in line or "stream read failed" in line
        ]
        assert stop_snapshots[0]["exit_code"] == 0
        final_row = lab.telemetry_row(lane_id)
        assert final_row is not None
        assert final_row["finished_at"] is not None
        assert final_row["tokens_in"] == 250
    finally:
        close_writer()


def test_local_docker_telemetry_survives_worker_restart_via_watch_adoption(
    tmp_path: Path,
    _local_docker_replay_root: Path,
) -> None:
    _skip_non_fake_local_docker()
    stop_snapshots: list[dict | None] = []
    open_pipes: list[object] = []

    def make_proc(agent_id: str) -> _FakeLogProc:
        r_fd, w_fd = os.pipe()
        reader = os.fdopen(r_fd, "rb", buffering=0)
        writer = os.fdopen(w_fd, "wb", buffering=0)
        open_pipes.append(writer)
        writer.write(
            _claude_stream_lines(
                {"type": "system", "subtype": "init", "model": "claude-sonnet-4-6"},
                {
                    "type": "assistant",
                    "message": {
                        "id": "msg_adopt",
                        "role": "assistant",
                        "content": [{"type": "text", "text": "Adopted after restart"}],
                    },
                },
            )
        )
        return _FakeLogProc(reader, on_terminate=lambda: (not writer.closed) and writer.close())

    lab: _LocalDockerLab

    def on_stop(agent_id: str) -> None:
        stop_snapshots.append(lab.telemetry_row(lab.lane_id()))

    runner = _FakeLocalDockerRunner(make_proc, on_stop=on_stop)
    lab = _LocalDockerLab(
        tmp_path,
        runner,
        environ={telemetry.REPLAY_ROOT_ENV: str(_local_docker_replay_root)},
    )
    lab.silent.add((0, 1))
    job_id = lab.enqueue(ids=1, runner="local-docker")

    try:
        lab.tick()
        lane_id = lab.lane_id()
        _wait_until(lambda: len(runner.open_log_stream_calls) == 1 and len(open_pipes) == 1)
        first_entry = lab.worker._telemetry[lane_id]
        open_pipes[0].close()
        assert first_entry._thread is not None
        first_entry._thread.join(timeout=2.0)

        restarted = lab.new_worker()
        lab.worker = restarted
        lab.tick()

        _wait_until(lambda: len(runner.open_log_stream_calls) == 2)
        stream_path = _local_docker_replay_root / "qa" / lane_id / telemetry.REPLAY_LOG_NAME
        _wait_until(lambda: stream_path.exists() and "Adopted after restart" in stream_path.read_text(encoding="utf-8"))
        lab.tick()

        live_row = lab.telemetry_row(lane_id)
        assert live_row is not None
        assert live_row["parent_job_id"] == job_id
        assert live_row["finished_at"] is None

        lab.silent.discard((0, 1))
        lab.tick(2)

        assert lab.header()["result"] == "PASS"
        assert len(stop_snapshots) == 1
        assert stop_snapshots[0] is not None
        assert stop_snapshots[0]["finished_at"] is not None
        assert not [
            line for line in lab.logs if "exited with code" in line or "stream read failed" in line
        ]
    finally:
        for pipe in open_pipes:
            if not pipe.closed:
                pipe.close()


@pytest.mark.parametrize("error", [RunnerOutage("docker daemon offline"), RuntimeError("unexpected log failure")])
def test_local_docker_telemetry_open_log_stream_error_is_non_fatal_and_logged_once(
    tmp_path: Path,
    _local_docker_replay_root: Path,
    error: Exception,
) -> None:
    _skip_non_fake_local_docker()

    def failing_stream(agent_id: str) -> object:
        raise error

    runner = _FakeLocalDockerRunner(failing_stream)
    lab = _LocalDockerLab(
        tmp_path,
        runner,
        environ={telemetry.REPLAY_ROOT_ENV: str(_local_docker_replay_root)},
    )
    lab.silent.add((0, 1))
    lab.enqueue(ids=1, runner="local-docker")

    lab.tick(3)
    lab.silent.discard((0, 1))
    lab.tick(2)

    assert lab.header()["result"] == "PASS"
    assert len(runner.open_log_stream_calls) == 1
    telemetry_errors = [line for line in lab.logs if "telemetry" in line and "log stream failed" in line]
    assert len(telemetry_errors) == 1


def test_local_docker_telemetry_start_session_error_is_non_fatal(
    tmp_path: Path,
    _local_docker_replay_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _skip_non_fake_local_docker()

    def broken_start(**kwargs: object) -> object:
        raise RuntimeError("start_session exploded")

    monkeypatch.setattr(telemetry, "start_session", broken_start)
    proc = _FakeLogProc(io.BytesIO(b""))
    runner = _FakeLocalDockerRunner(lambda agent_id: proc)
    lab = _LocalDockerLab(
        tmp_path,
        runner,
        environ={telemetry.REPLAY_ROOT_ENV: str(_local_docker_replay_root)},
    )
    lab.silent.add((0, 1))
    lab.enqueue(ids=1, runner="local-docker")

    lab.tick(2)
    lab.silent.discard((0, 1))
    lab.tick(2)

    assert lab.header()["result"] == "PASS"
    assert len(runner.open_log_stream_calls) == 1
    assert proc.terminated == 1
    start_errors = [line for line in lab.logs if "telemetry" in line and "start failed" in line]
    assert len(start_errors) == 1


def test_local_docker_telemetry_flush_finish_and_stream_errors_are_non_fatal(
    tmp_path: Path,
    _local_docker_replay_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _skip_non_fake_local_docker()
    original_start = telemetry.start_session

    def flaky_start(**kwargs: object) -> telemetry.Session | None:
        session = original_start(**kwargs)
        assert session is not None

        def fail_flush() -> None:
            raise RuntimeError("flush exploded")

        def fail_finish(code: int | None) -> None:
            raise RuntimeError("finish exploded")

        monkeypatch.setattr(session, "flush", fail_flush)
        monkeypatch.setattr(session, "finish", fail_finish)
        return session

    monkeypatch.setattr(telemetry, "start_session", flaky_start)
    stream = _ExplodingStream([b"{not valid json\n", b"plain line\n"], RuntimeError("stream readline broke"))
    runner = _FakeLocalDockerRunner(lambda agent_id: _FakeLogProc(stream, already_exited=True))
    lab = _LocalDockerLab(
        tmp_path,
        runner,
        environ={telemetry.REPLAY_ROOT_ENV: str(_local_docker_replay_root)},
    )
    lab.silent.add((0, 1))
    lab.enqueue(ids=1, runner="local-docker")

    lab.tick(2)
    _wait_until(lambda: stream.closed)
    lab.tick()
    lab.silent.discard((0, 1))
    lab.tick(2)

    assert lab.header()["result"] == "PASS"
    assert len([line for line in lab.logs if "stream read failed" in line]) == 1
    assert len([line for line in lab.logs if "flush failed" in line]) == 1
    assert len([line for line in lab.logs if "finish failed" in line]) == 1


@pytest.mark.parametrize("refused_kind", ["relative", "home", "missing-bot-dir"])
def test_local_docker_telemetry_refused_replay_root_is_non_fatal(
    tmp_path: Path,
    refused_kind: str,
) -> None:
    _skip_non_fake_local_docker()
    if refused_kind == "relative":
        refused_root = "relative/replay"
    elif refused_kind == "home":
        refused_root = str(Path.home())
    else:
        missing = tmp_path / "missing-qa-subdir"
        missing.mkdir()
        refused_root = str(missing)
    payload = _claude_stream_lines(
        {
            "type": "assistant",
            "message": {"id": "msg_ref", "role": "assistant", "content": [{"type": "text", "text": "Running check"}]},
        }
    )
    runner = _FakeLocalDockerRunner(lambda agent_id: _FakeLogProc(io.BytesIO(payload), already_exited=True))
    lab = _LocalDockerLab(
        tmp_path,
        runner,
        environ={telemetry.REPLAY_ROOT_ENV: refused_root},
    )
    lab.enqueue(ids=1, runner="local-docker")
    lab.tick(3)

    assert lab.header()["result"] == "PASS"
    lane_id = lab.lane_id()
    row = lab.telemetry_row(lane_id)
    assert row is not None
    assert row["replay_dir"] is None
    assert row["finished_at"] is not None
    assert not (Path(refused_root) / "qa" / lane_id / telemetry.REPLAY_LOG_NAME).exists()
    assert len([line for line in lab.logs if "telemetry: replay log off" in line]) == 1


def test_local_docker_telemetry_hung_stream_finalization_is_bounded_and_non_fatal(
    tmp_path: Path,
    _local_docker_replay_root: Path,
) -> None:
    _skip_non_fake_local_docker()
    release = threading.Event()
    stop_snapshots: list[dict | None] = []
    proc = _FakeLogProc(
        _BlockingStream(
            release,
            initial=_claude_stream_lines(
                {
                    "type": "assistant",
                    "message": {"id": "msg_hung", "role": "assistant", "content": [{"type": "text", "text": "Working"}]},
                }
            ),
        ),
        ignore_signals=True,
    )
    lab: _LocalDockerLab

    def on_stop(agent_id: str) -> None:
        stop_snapshots.append(lab.telemetry_row(lab.lane_id()))

    runner = _FakeLocalDockerRunner(lambda agent_id: proc, on_stop=on_stop)
    lab = _LocalDockerLab(
        tmp_path,
        runner,
        environ={telemetry.REPLAY_ROOT_ENV: str(_local_docker_replay_root)},
    )
    lab.silent.add((0, 1))
    lab.enqueue(ids=1, runner="local-docker")

    try:
        lab.tick()
        lab.silent.discard((0, 1))
        started = time.monotonic()
        lab.tick(2)
        elapsed = time.monotonic() - started

        assert elapsed < 2.0
        assert lab.header()["result"] == "PASS"
        assert proc.terminated >= 1
        assert proc.killed >= 1
        assert len(stop_snapshots) == 1
        assert stop_snapshots[0] is not None
        assert stop_snapshots[0]["finished_at"] is not None
        assert not [
            line for line in lab.logs if "exited with code" in line or "stream read failed" in line
        ]
        assert len([line for line in lab.logs if "still active" in line]) == 1
    finally:
        release.set()


@pytest.mark.parametrize("stop_mode", ["timeout", "cancel", "drop"])
def test_local_docker_telemetry_finalizes_before_stop_on_timeout_and_cancel(
    tmp_path: Path,
    _local_docker_replay_root: Path,
    stop_mode: str,
) -> None:
    _skip_non_fake_local_docker()
    r_fd, w_fd = os.pipe()
    reader = os.fdopen(r_fd, "rb", buffering=0)
    writer = os.fdopen(w_fd, "wb", buffering=0)
    stop_snapshots: list[dict | None] = []

    def close_writer() -> None:
        if not writer.closed:
            writer.close()

    proc = _FakeLogProc(reader, on_terminate=close_writer)
    lab: _LocalDockerLab

    def on_stop(agent_id: str) -> None:
        stop_snapshots.append(lab.telemetry_row(lab.lane_id()))

    runner = _FakeLocalDockerRunner(lambda agent_id: proc, on_stop=on_stop)
    lab = _LocalDockerLab(
        tmp_path,
        runner,
        environ={telemetry.REPLAY_ROOT_ENV: str(_local_docker_replay_root)},
    )
    lab.silent.add((0, 1))
    job_id = lab.enqueue(ids=1, runner="local-docker")

    try:
        lab.tick()
        lane_id = lab.lane_id()
        writer.write(
            _claude_stream_lines(
                {
                    "type": "assistant",
                    "message": {"id": "msg_stop", "role": "assistant", "content": [{"type": "text", "text": "Running"}]},
                }
            )
        )
        stream_path = _local_docker_replay_root / "qa" / lane_id / telemetry.REPLAY_LOG_NAME
        _wait_until(lambda: stream_path.exists() and stream_path.stat().st_size > 0)

        if stop_mode == "timeout":
            lab.run.now[0] += 400
            lab.tick()
        elif stop_mode == "cancel":
            with lab.run.queue.connect() as connection:
                connection.execute("UPDATE jobs SET state = 'failed' WHERE id = ?", (job_id,))
            lab.tick()
        else:
            lab.broken[(0, 1)] = lambda result: result.update(commit="0" * 40)
            lab.silent.discard((0, 1))
            lab.tick()

        assert len(stop_snapshots) == 1
        assert stop_snapshots[0] is not None
        assert stop_snapshots[0]["finished_at"] is not None
        assert not [
            line for line in lab.logs if "exited with code" in line or "stream read failed" in line
        ]
    finally:
        close_writer()


def test_local_docker_telemetry_missing_stdout_pipe_is_non_fatal(
    tmp_path: Path,
    _local_docker_replay_root: Path,
) -> None:
    _skip_non_fake_local_docker()
    proc = _FakeLogProc(None)
    runner = _FakeLocalDockerRunner(lambda agent_id: proc)
    lab = _LocalDockerLab(
        tmp_path,
        runner,
        environ={telemetry.REPLAY_ROOT_ENV: str(_local_docker_replay_root)},
    )
    lab.silent.add((0, 1))
    lab.enqueue(ids=1, runner="local-docker")

    lab.tick(2)
    lab.silent.discard((0, 1))
    lab.tick(2)

    assert lab.header()["result"] == "PASS"
    assert proc.terminated == 1
    assert len([line for line in lab.logs if "missing stdout" in line]) == 1


class _CapturingDockerRunner(_FakeLocalDockerRunner):
    def __init__(self, capture: Path | Callable[[str], Path], **kwargs: object) -> None:
        super().__init__(lambda agent_id: _FakeLogProc(_BlockingStream(threading.Event())), **kwargs)
        self._capture = capture

    def browser_capture_dir(self, agent_id: str) -> Path:
        return self._capture(agent_id) if callable(self._capture) else self._capture


def _browser_lab(tmp_path: Path, replay_root: Path, runner: _FakeLocalDockerRunner, **environ: str) -> _LocalDockerLab:
    lab = _LocalDockerLab(tmp_path, runner, environ={telemetry.REPLAY_ROOT_ENV: str(replay_root), **environ})
    lab.silent.add((0, 1))
    lab.enqueue(ids=1, runner="local-docker")
    return lab


def _published(replay_root: Path, lane_id: str) -> tuple[dict[str, bytes], list[dict], list[dict]]:
    job = replay_root / "qa" / lane_id
    frames = job / "browser" / "frames"
    timeline = job / "browser" / "timeline.jsonl"
    stream = job / telemetry.REPLAY_LOG_NAME
    return (
        {path.name: path.read_bytes() for path in sorted(frames.glob("*.jpg"))} if frames.is_dir() else {},
        [json.loads(line) for line in timeline.read_text().splitlines()] if timeline.exists() else [],
        [event for event in (json.loads(line) for line in stream.read_text().splitlines()) if event["kind"] == "browser"]
        if stream.exists() else [],
    )


def test_local_docker_browser_capture_publishes_deduplicated_scrubbed_frames_live_and_before_stop(
    tmp_path: Path,
    _local_docker_replay_root: Path,
) -> None:
    _skip_non_fake_local_docker()
    secret = "super-secret-browser-token-xyz"
    capture = tmp_path / "browser-capture"
    capture.mkdir()
    (capture / "1.jpg").write_bytes(b"\xff\xd8first")
    (capture / "1.json").write_text(json.dumps({
        "ts": 1700000000.5, "url": f"https://host.example/login?token={secret}", "title": f"Login {secret}",
        "action": f"click {secret}", "key_moment": True,
    }))
    (capture / "2.jpg").write_bytes(b"\xff\xd8first")
    at_stop: list[tuple[dict[str, bytes], list[dict], list[dict]]] = []
    lab: _LocalDockerLab

    def on_stop(agent_id: str) -> None:
        at_stop.append(_published(_local_docker_replay_root, lab.lane_id()))
        shutil.rmtree(capture)

    runner = _CapturingDockerRunner(capture, on_stop=on_stop)
    lab = _browser_lab(tmp_path, _local_docker_replay_root, runner, QA_API_TOKEN=secret)
    lab.tick()
    lane_id = lab.lane_id()

    def live() -> bool:
        lab.tick()
        return bool(_published(_local_docker_replay_root, lane_id)[1])

    _wait_until(live)
    frames, timeline, events = _published(_local_docker_replay_root, lane_id)
    assert frames == {"000001.jpg": b"\xff\xd8first"}
    assert [(item["frame_id"], item["key_moment"]) for item in timeline] == [("000001", True)]
    assert timeline[0]["ts"] == 1700000000.5
    assert [(item["frame_id"], item["action"]) for item in events] == [("000001", timeline[0]["action"])]

    (capture / "3.jpg").write_bytes(b"\xff\xd8second")
    lab.silent.discard((0, 1))
    lab.tick(2)

    assert lab.header()["result"] == "PASS"
    assert len(at_stop) == 1
    frames, timeline, events = at_stop[0]
    assert frames == {"000001.jpg": b"\xff\xd8first", "000002.jpg": b"\xff\xd8second"}
    assert [(item["frame_id"], item["action"], item["key_moment"]) for item in timeline] == [
        ("000001", timeline[0]["action"], True), ("000002", "frame", False),
    ]
    assert [(item["frame_id"], item["action"], item["key_moment"]) for item in events] == [
        (item["frame_id"], item["action"], item["key_moment"]) for item in timeline
    ]
    published = json.dumps([timeline, events])
    assert secret not in published and telemetry.HIDDEN in timeline[0]["action"]
    assert lab.telemetry_row(lane_id)["has_browser"] == 1
    assert not [line for line in lab.logs if "browser" in line]


def test_local_docker_browser_capture_refuses_symlinks_links_oversized_and_special_files(
    tmp_path: Path,
    _local_docker_replay_root: Path,
) -> None:
    _skip_non_fake_local_docker()
    capture = tmp_path / "browser-capture"
    capture.mkdir()
    outside = tmp_path / "outside.jpg"
    outside.write_bytes(b"\xff\xd8outside")
    (capture / "1.jpg").symlink_to(outside)
    (capture / "2.jpg").write_bytes(b"\xff\xd8linked")
    os.link(capture / "2.jpg", tmp_path / "second-link.jpg")
    with open(capture / "3.jpg", "wb") as handle:
        handle.truncate(FRAME_CAP + 1)
    os.mkfifo(capture / "4.jpg")
    (capture / "5.jpg").write_bytes(b"\xff\xd8kept")
    (capture / "5.json").write_text("{not json")
    (capture / "6.jpg").write_bytes(b"\xff\xd8also kept")
    (capture / "6.json").symlink_to(tmp_path / "outside.json")
    (tmp_path / "outside.json").write_text(json.dumps({"action": "from outside", "key_moment": True}))

    lab = _browser_lab(tmp_path, _local_docker_replay_root, _CapturingDockerRunner(capture))
    lab.tick()
    lane_id = lab.lane_id()

    def ingested() -> bool:
        lab.tick()
        return len(_published(_local_docker_replay_root, lane_id)[1]) == 2

    _wait_until(ingested)
    lab.silent.discard((0, 1))
    lab.tick(2)

    frames, timeline, _ = _published(_local_docker_replay_root, lane_id)
    assert frames == {"000001.jpg": b"\xff\xd8kept", "000002.jpg": b"\xff\xd8also kept"}
    assert [(item["action"], item["key_moment"]) for item in timeline] == [("frame", False), ("frame", False)]
    assert lab.header()["result"] == "PASS"
    assert len([line for line in lab.logs if "browser frame refused" in line]) == 1
    assert len([line for line in lab.logs if "browser frame metadata skipped" in line]) == 1


@pytest.mark.parametrize("fault", ["missing-dir", "locator-raises", "store-blocked", "record-raises"])
def test_local_docker_browser_capture_errors_never_fail_or_delay_the_lane(
    tmp_path: Path,
    _local_docker_replay_root: Path,
    monkeypatch: pytest.MonkeyPatch,
    fault: str,
) -> None:
    _skip_non_fake_local_docker()
    capture = tmp_path / "browser-capture"
    capture.mkdir()
    (capture / "1.jpg").write_bytes(b"\xff\xd8frame")

    def locate(agent_id: str) -> Path:
        if fault == "locator-raises":
            raise OSError("no such lane")
        return tmp_path / "gone" if fault == "missing-dir" else capture

    if fault == "record-raises":
        def explode(*args: object) -> None:
            raise RuntimeError("browser broke")

        monkeypatch.setattr(telemetry.Session, "record_browser_frame", explode)
    if fault == "store-blocked":
        def blocked(fd: int, gid: int, *, truncate: bool = False) -> None:
            raise PermissionError(errno.EACCES, "Permission denied")

        monkeypatch.setattr(browser_stream, "_publish_fd", blocked)
    lab = _browser_lab(tmp_path, _local_docker_replay_root, _CapturingDockerRunner(locate))
    started = time.monotonic()
    lab.tick(4)
    lab.silent.discard((0, 1))
    lab.tick(2)

    assert lab.header()["result"] == "PASS"
    assert time.monotonic() - started < 5
    browser_lines = [line for line in lab.logs if "browser" in line]
    assert len(browser_lines) == 1, browser_lines


def test_browser_capture_ingest_stops_at_its_deadline_and_resumes(tmp_path: Path) -> None:
    capture = tmp_path / "capture"
    capture.mkdir()
    for n, body in enumerate((b"a", b"b", b"c"), start=1):
        (capture / f"{n}.jpg").write_bytes(b"\xff\xd8" + body)
    store = FrameStore(telemetry.ReplayTarget(tmp_path / "job"), telemetry.Scrubber({}), lambda line: None)
    warned: list[str] = []
    reader = _BrowserCapture(capture, store, lambda key, detail: warned.append(detail))
    recorded: list[tuple[str, str, str, bool]] = []

    reader.ingest(lambda *frame: recorded.append(frame), 0.0, lambda *marker: None)
    assert recorded == []
    reader.ingest(lambda *frame: recorded.append(frame), time.monotonic() + 5, lambda *marker: None)
    reader.ingest(lambda *frame: recorded.append(frame), time.monotonic() + 5, lambda *marker: None)

    assert [frame[0] for frame in recorded] == ["000001", "000002", "000003"]
    assert warned == []


def _scenario_session(tmp_path: Path, *, text: bool = True) -> telemetry.Session:
    ticks = iter(range(2000, 100000))
    return telemetry.Session(
        connect=lambda: sqlite3.connect(tmp_path / "orch.db"), job_id="lane-scenario-1", bot="qa",
        repo="acme/widgets", harness="claude", flags=telemetry.stream_flags(["claude"]),
        raw_log=telemetry.EventLog(tmp_path / "state" / "events.jsonl", log=lambda line: None),
        scrub=telemetry.Scrubber({}), log=lambda line: None, stdout=io.BytesIO(),
        clock=lambda: float(next(ticks)), text=text,
    )


def _stream(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


def _write_marker(capture: Path, n: int, body: object) -> None:
    (capture / f"{n}.scenario.json").write_text(body if isinstance(body, str) else json.dumps(body))


def test_record_scenario_emits_closed_shape_and_ignores_invalid(tmp_path: Path) -> None:
    session = _scenario_session(tmp_path)
    for scenario_id, phase in [
        ("s-1", "start"), ("qa-2", "end"), ("s-0", "start"), ("s-1x", "end"), ("s-01", "start"),
        ("x-1", "start"), ("s-1", "pause"), ("s-1", "START"), (None, "start"), ("s-1", None),
        (1, "start"), ("s-" + "1" * 31, "start"), ("s-1\n", "start"), ("s-1", "start"),
    ]:
        session.record_scenario(scenario_id, phase)
    session.finish(0)

    records = [event for event in _stream(tmp_path / "state" / telemetry.REPLAY_LOG_NAME)
               if event["kind"] == "scenario"]
    assert [(event["id"], event["phase"]) for event in records] == [("s-1", "start"), ("qa-2", "end")]
    assert all(set(event) == {"seq", "ts", "kind", "id", "phase"} for event in records)
    assert records[0]["seq"] < records[1]["seq"]


def test_record_scenario_writes_nothing_without_a_replay_log(tmp_path: Path) -> None:
    session = _scenario_session(tmp_path, text=False)
    session.record_scenario("s-1", "start")
    session.finish(0)

    assert session.replay is None
    assert not (tmp_path / "state" / telemetry.REPLAY_LOG_NAME).exists()


def test_scenario_markers_ingest_in_order_once(tmp_path: Path) -> None:
    capture = tmp_path / "capture"
    capture.mkdir()
    _write_marker(capture, 1, {"id": "s-1", "phase": "start"})
    (capture / "2.jpg").write_bytes(b"\xff\xd8frame")
    _write_marker(capture, 3, {"id": "s-1", "phase": "end"})
    _write_marker(capture, 10, {"id": "s-1", "phase": "end"})
    session = _scenario_session(tmp_path)
    store = FrameStore(telemetry.ReplayTarget(tmp_path / "job"), session.scrub, lambda line: None)
    warned: list[str] = []
    reader = _BrowserCapture(capture, store, lambda key, detail: warned.append(detail))

    reader.ingest(session.record_browser_frame, time.monotonic() + 5, session.record_scenario)
    _write_marker(capture, 11, {"id": "s-1", "phase": "start"})
    _write_marker(capture, 12, {"id": "qa-2", "phase": "start"})
    reader.ingest(session.record_browser_frame, time.monotonic() + 5, session.record_scenario)
    session.finish(0)

    events = [(event["kind"], event.get("id"), event.get("phase"))
              for event in _stream(tmp_path / "state" / telemetry.REPLAY_LOG_NAME)
              if event["kind"] in {"scenario", "browser"}]
    assert events == [
        ("scenario", "s-1", "start"), ("browser", None, None), ("scenario", "s-1", "end"),
        ("scenario", "qa-2", "start"),
    ]
    assert warned == []


def test_scenario_marker_published_as_the_brief_says_records_despite_a_poll_mid_write(tmp_path: Path) -> None:
    capture = tmp_path / "capture"
    capture.mkdir()
    session = _scenario_session(tmp_path)
    store = FrameStore(telemetry.ReplayTarget(tmp_path / "job"), session.scrub, lambda line: None)
    warned: list[str] = []
    reader = _BrowserCapture(capture, store, lambda key, detail: warned.append(detail))

    with (capture / SCENARIO_MARKER_TEMP).open("w") as marker:
        reader.ingest(session.record_browser_frame, time.monotonic() + 5, session.record_scenario)
        json.dump({"id": "s-1", "phase": "start"}, marker)
    (capture / SCENARIO_MARKER_TEMP).rename(capture / "1.scenario.json")
    reader.ingest(session.record_browser_frame, time.monotonic() + 5, session.record_scenario)
    session.finish(0)

    events = [(event["id"], event["phase"]) for event in _stream(tmp_path / "state" / telemetry.REPLAY_LOG_NAME)
              if event["kind"] == "scenario"]
    assert events == [("s-1", "start")]
    assert warned == []


def test_scenario_markers_refuse_invalid_symlink_and_oversize(tmp_path: Path) -> None:
    capture = tmp_path / "capture"
    capture.mkdir()
    _write_marker(capture, 1, {"id": "s-0", "phase": "start"})
    _write_marker(capture, 2, {"id": "s-1", "phase": "pause"})
    _write_marker(capture, 3, "{not json")
    _write_marker(capture, 4, [{"id": "s-1", "phase": "start"}])
    _write_marker(capture, 5, {"id": "s-1", "phase": "start", "pad": "x" * SCENARIO_MARKER_CAP})
    outside = tmp_path / "outside.json"
    outside.write_text(json.dumps({"id": "s-1", "phase": "end"}))
    (capture / "6.scenario.json").symlink_to(outside)
    _write_marker(capture, 7, {"id": "s-2", "phase": "end"})
    os.link(capture / "7.scenario.json", tmp_path / "linked.json")
    (capture / "8.jpg").write_bytes(b"\xff\xd8frame")
    _write_marker(capture, 9, {"id": "s-3", "phase": "start"})
    session = _scenario_session(tmp_path)
    store = FrameStore(telemetry.ReplayTarget(tmp_path / "job"), session.scrub, lambda line: None)
    warned: list[str] = []
    reader = _BrowserCapture(capture, store, lambda key, detail: warned.append(key))

    reader.ingest(session.record_browser_frame, time.monotonic() + 5, session.record_scenario)
    session.finish(0)

    events = [(event["kind"], event.get("id"), event.get("phase"))
              for event in _stream(tmp_path / "state" / telemetry.REPLAY_LOG_NAME)
              if event["kind"] in {"scenario", "browser"}]
    assert events == [("browser", None, None), ("scenario", "s-3", "start")]
    assert warned == ["scenario-marker"] * 4


def _adopted_session(tmp_path: Path) -> telemetry.Session:
    return telemetry.Session(
        connect=lambda: sqlite3.connect(tmp_path / "orch.db"), job_id="lane-scenario-1", bot="qa",
        repo="acme/widgets", harness="claude", flags=telemetry.stream_flags(["claude"]),
        raw_log=telemetry.EventLog(tmp_path / "state" / "events.jsonl", log=lambda line: None),
        scrub=telemetry.Scrubber({}), log=lambda line: None, stdout=io.BytesIO(),
        observe_only=True, defer_replay_truncate=True,
    )


def _assistant(message_id: str, text: str) -> dict:
    return {"type": "assistant", "message": {"id": message_id, "role": "assistant",
                                             "content": [{"type": "text", "text": text}]}}


_START = ("s-1", "start")


@pytest.mark.parametrize("markers_first", [False, True])
@pytest.mark.parametrize(("prior_events", "adopted_log"), [
    pytest.param([_START, "msg_a"], ("msg_a",), id="a-only"),
    pytest.param([_START, "msg_a"], ("msg_a", "msg_b"), id="a-plus-b"),
    pytest.param(["msg_a", _START], ("msg_a",), id="trailing-marker"),
    pytest.param([_START], (), id="empty-log"),
])
@pytest.mark.parametrize("end_before_catch_up", [False, True])
def test_scenario_markers_stay_once_only_when_a_running_lane_is_adopted(
    tmp_path: Path, markers_first: bool, prior_events: list, adopted_log: tuple[str, ...],
    end_before_catch_up: bool,
) -> None:
    first = _adopted_session(tmp_path)
    for event in prior_events:
        if isinstance(event, tuple):
            first.record_scenario(*event)
        else:
            first.consume(io.BytesIO(_claude_stream_lines(_assistant(event, event))))
    first.replay.close()

    adopted = _adopted_session(tmp_path)
    if markers_first:
        adopted.record_scenario("s-1", "start")
    if end_before_catch_up:
        adopted.record_scenario("s-1", "end")
    if adopted_log:
        adopted.consume(io.BytesIO(_claude_stream_lines(*(_assistant(key, key) for key in adopted_log))))
    adopted.record_scenario("s-1", "start")
    adopted.record_scenario("s-1", "end")
    adopted.record_scenario("s-1", "end")
    adopted.finish(0)

    records = _stream(tmp_path / "state" / telemetry.REPLAY_LOG_NAME)
    assert [(event["id"], event["phase"]) for event in records if event["kind"] == "scenario"] == [
        ("s-1", "start"), ("s-1", "end"),
    ]
    assert [event["kind"] for event in records].count("assistant") == len(adopted_log)
    assert [event["seq"] for event in records] == list(range(1, len(records) + 1))


@pytest.mark.parametrize("mode", ["full", telemetry.COUNTERS_ONLY])
def test_local_docker_lane_streams_scenario_markers_unless_counters_only(
    tmp_path: Path,
    _local_docker_replay_root: Path,
    mode: str,
) -> None:
    _skip_non_fake_local_docker()
    capture = tmp_path / "browser-capture"
    capture.mkdir()
    _write_marker(capture, 1, {"id": "s-1", "phase": "start"})
    _write_marker(capture, 2, {"id": "s-1", "phase": "end"})
    _write_marker(capture, 3, {"id": "s-1", "phase": "end"})
    environ = {} if mode == "full" else {telemetry.TELEMETRY_ENV: mode}
    lab = _browser_lab(tmp_path, _local_docker_replay_root, _CapturingDockerRunner(capture), **environ)
    lab.tick()
    stream = _local_docker_replay_root / "qa" / lab.lane_id() / telemetry.REPLAY_LOG_NAME

    def scenarios() -> list[tuple[str, str]]:
        return [(event["id"], event["phase"]) for event in _stream(stream) if event["kind"] == "scenario"]

    if mode == "full":
        def live() -> bool:
            lab.tick()
            return len(scenarios()) == 2

        _wait_until(live)
    lab.tick(2)
    lab.silent.discard((0, 1))
    lab.tick(2)

    assert lab.header()["result"] == "PASS"
    assert scenarios() == ([("s-1", "start"), ("s-1", "end")] if mode == "full" else [])
    if mode != "full":
        assert not stream.exists()
    assert not [line for line in lab.logs if "scenario" in line or "browser" in line]


def _tool_use(message: str, call_id: str, name: str, **tool_input: str) -> dict:
    return {
        "type": "assistant",
        "message": {
            "id": message, "role": "assistant",
            "content": [{"type": "tool_use", "id": call_id, "name": name, "input": tool_input}],
        },
    }


def test_receipt_write_emits_end_once_for_each_asked_scenario(tmp_path: Path) -> None:
    session = _scenario_session(tmp_path)
    session.watch_scenario_receipts(("s-1", "s-2", "s-3", "s-4"))
    session.record_scenario("s-2", "end")
    session.consume(io.BytesIO(_claude_stream_lines(
        _tool_use("m1", "t1", "Write", file_path="/tmp/swarm-42/worker-1/s-1/pass-test-output.txt", content="ok"),
        _tool_use("m2", "t2", "Bash", command="npx playwright screenshot http://app /tmp/swarm-42/worker-1/s-1/after-screenshot.png"),
        _tool_use("m3", "t3", "Bash", command="cp shot.png /tmp/swarm-42/worker-1/s-9/after-screenshot.png"),
        _tool_use("m3b", "t3b", "Bash", command="npx playwright screenshot http://app /tmp/swarm-42/worker-1/s-4/after-screenshot.png"),
        _tool_use("m4", "t4", "Write", file_path="/tmp/swarm-42/worker-1/s-2/pass-test-output.txt", content="ok"),
        _tool_use("m5", "t5", "Write", file_path="/tmp/swarm-42/worker-1/s-3/notes.txt", content="ok"),
        _tool_use("m6", "t6", "Write", file_path="/tmp/swarm-42/worker-1/s-31/pass-test-output.txt", content="ok"),
        _tool_use("m7", "t7", "Read", file_path="/tmp/swarm-42/worker-1/s-3/pass-test-output.txt"),
    )))
    session.record_scenario("s-1", "end")
    session.finish(0)

    records = [event for event in _stream(tmp_path / "state" / telemetry.REPLAY_LOG_NAME)
               if event["kind"] == "scenario"]
    assert [(event["id"], event["phase"]) for event in records] == [("s-2", "end"), ("s-1", "end"), ("s-4", "end")]
    assert all(set(event) == {"seq", "ts", "kind", "id", "phase"} for event in records)
    assert "swarm" not in json.dumps(records)


def test_receipt_write_emits_nothing_when_no_scenario_is_watched(tmp_path: Path) -> None:
    session = _scenario_session(tmp_path)
    session.consume(io.BytesIO(_claude_stream_lines(
        _tool_use("m1", "t1", "Write", file_path="/tmp/swarm-42/worker-1/s-1/pass-test-output.txt", content="ok"),
    )))
    session.finish(0)

    assert not [event for event in _stream(tmp_path / "state" / telemetry.REPLAY_LOG_NAME)
                if event["kind"] == "scenario"]


def test_local_docker_lane_emits_end_when_an_asked_receipt_is_written(
    tmp_path: Path, _local_docker_replay_root: Path,
) -> None:
    _skip_non_fake_local_docker()
    lines = _claude_stream_lines(
        _tool_use("m1", "t1", "Bash", command="cp shot.png /tmp/swarm-42/worker-1/s-9/after-screenshot.png"),
        _tool_use("m2", "t2", "Write", file_path="/tmp/swarm-42/worker-1/s-1/pass-test-output.txt", content="ok"),
        _tool_use("m3", "t3", "Bash", command="cp shot.png /tmp/swarm-42/worker-1/s-1/after-screenshot.png"),
    )
    runner = _FakeLocalDockerRunner(lambda agent_id: _FakeLogProc(io.BytesIO(lines), already_exited=True))
    lab = _browser_lab(tmp_path, _local_docker_replay_root, runner)
    lab.tick()
    stream = _local_docker_replay_root / "qa" / lab.lane_id() / telemetry.REPLAY_LOG_NAME

    def scenarios() -> list[dict]:
        return [event for event in _stream(stream) if event["kind"] == "scenario"]

    _wait_until(lambda: bool(scenarios()))
    lab.silent.discard((0, 1))
    lab.tick(2)

    assert lab.header()["result"] == "PASS"
    assert [(event["id"], event["phase"]) for event in scenarios()] == [("s-1", "end")]
    assert "swarm" not in json.dumps(scenarios())


@pytest.mark.parametrize("_qa_runner_backend", ["fake"], indirect=True)
def test_local_docker_private_progress_does_not_stream(tmp_path: Path, replay_root: Path) -> None:
    runner = _FakeLocalDockerRunner(lambda agent_id: _FakeLogProc(io.BytesIO(b""), already_exited=True))
    env = {telemetry.REPLAY_ROOT_ENV: str(replay_root), "ORCH_QA_PROGRESS_ROOT": str(replay_root)}
    lab = _LocalDockerLab(tmp_path, runner, environ=env)
    lab.enqueue(ids=1, runner="local-docker")
    lab.tick(3)
    lab.worker.stream_activity()

    assert lab.header()["result"] == "PASS"
    assert runner.open_log_stream_calls == []
    assert lane_telemetry(lab) == []
    assert list(replay_root.rglob("*")) == [replay_root / "qa"]
    assert not (lab.run.queue.path.parent / "qa-progress").exists()


def test_local_docker_telemetry_noop_when_replay_root_unset(tmp_path: Path) -> None:
    _skip_non_fake_local_docker()
    runner = _FakeLocalDockerRunner(lambda agent_id: _FakeLogProc(io.BytesIO(b""), already_exited=True))
    lab = _LocalDockerLab(tmp_path, runner, environ={})
    lab.enqueue(ids=1, runner="local-docker")
    lab.tick(3)

    assert lab.header()["result"] == "PASS"
    assert runner.open_log_stream_calls == []
    assert lab.telemetry_row(lab.lane_id()) is None


def test_local_docker_telemetry_poll_and_finish_are_bounded_under_db_contention(
    tmp_path: Path,
    _local_docker_replay_root: Path,
) -> None:
    _skip_non_fake_local_docker()
    queue = SQLiteJobQueue(tmp_path / "contended.db", clock=time.time)
    logs: list[str] = []
    entry = _LocalLaneTelemetry(
        lane_id="lane-contended-1",
        parent_job_id="job-contended-1",
        lane_no=1,
        run_id="run-contended-1",
        log=logs.append,
    )
    entry.start(
        queue=queue,
        repo=REPO,
        open_log_stream=lambda agent_id: _FakeLogProc(io.BytesIO(b""), already_exited=True),
        agent_id="local-docker-1",
        environ={telemetry.REPLAY_ROOT_ENV: str(_local_docker_replay_root)},
    )
    assert entry._thread is not None
    entry._thread.join(timeout=2.0)

    def _run_under_write_lock(action: Callable[[], None], hold_seconds: float = 1.5) -> float:
        locked = threading.Event()
        release = threading.Event()

        def hold_lock() -> None:
            conn = sqlite3.connect(queue.path, timeout=30)
            try:
                conn.execute("BEGIN IMMEDIATE")
                locked.set()
                release.wait(timeout=hold_seconds)
            finally:
                conn.rollback()
                conn.close()

        holder = threading.Thread(target=hold_lock, daemon=True)
        holder.start()
        assert locked.wait(timeout=2.0)
        try:
            started = time.monotonic()
            action()
            return time.monotonic() - started
        finally:
            release.set()
            holder.join(timeout=3.0)

    poll_elapsed = _run_under_write_lock(entry.poll)
    assert poll_elapsed < TELEMETRY_FINISH_TIMEOUT

    finish_elapsed = _run_under_write_lock(lambda: entry.finish(0))
    assert finish_elapsed < TELEMETRY_FINISH_TIMEOUT

    def _unused_factory(repo: str) -> object:
        raise AssertionError(repo)

    worker = QaWorker(
        queue,
        runners={},
        factory=_unused_factory,
        base_commit=lambda repo, branch, head: BASE,
        post=lambda repo, pr, body, tag: "1",
        log=logs.append,
    )
    persisted_row = LaneRow(
        lane_id="lane-contended-1",
        run_id="run-contended-1",
        job_id="job-contended-1",
        slice=0,
        kind="head",
        lane_no=1,
        scenarios=("s1",),
        commit=HEAD_A,
        base_commit=BASE,
        runner="local-docker",
        agent_id="local-docker-1",
        agent_url=None,
        state="running",
        attempt=1,
        reason=None,
        result=None,
        started_at=0.0,
        launch_called_at=0.0,
        pack_keys=None,
    )
    fallback_elapsed = _run_under_write_lock(lambda: worker._finish_telemetry(persisted_row))
    assert fallback_elapsed < TELEMETRY_FINISH_TIMEOUT


@pytest.mark.parametrize("stop_mode", ["timeout", "cancel"])
def test_local_docker_telemetry_restarted_worker_finalizes_before_stop(
    tmp_path: Path,
    _local_docker_replay_root: Path,
    stop_mode: str,
) -> None:
    _skip_non_fake_local_docker()
    r_fd, w_fd = os.pipe()
    reader = os.fdopen(r_fd, "rb", buffering=0)
    writer = os.fdopen(w_fd, "wb", buffering=0)
    stop_snapshots: list[dict | None] = []

    def close_writer() -> None:
        if not writer.closed:
            writer.close()

    proc = _FakeLogProc(reader, on_terminate=close_writer)
    lab: _LocalDockerLab

    def on_stop(agent_id: str) -> None:
        stop_snapshots.append(lab.telemetry_row(lab.lane_id()))

    runner = _FakeLocalDockerRunner(lambda agent_id: proc, on_stop=on_stop)
    lab = _LocalDockerLab(
        tmp_path,
        runner,
        environ={telemetry.REPLAY_ROOT_ENV: str(_local_docker_replay_root)},
    )
    lab.silent.add((0, 1))
    job_id = lab.enqueue(ids=1, runner="local-docker")

    try:
        lab.tick()
        lane_id = lab.lane_id()
        writer.write(
            _claude_stream_lines(
                {
                    "type": "assistant",
                    "message": {"id": "msg_r", "role": "assistant", "content": [{"type": "text", "text": "Alive"}]},
                }
            )
        )
        stream_path = _local_docker_replay_root / "qa" / lane_id / telemetry.REPLAY_LOG_NAME
        _wait_until(lambda: stream_path.exists() and stream_path.stat().st_size > 0)
        lab.tick()
        live = lab.telemetry_row(lane_id)
        assert live is not None and live["finished_at"] is None
        prior_replay = stream_path.read_bytes()

        first_entry = lab.worker._telemetry[lane_id]
        close_writer()
        assert first_entry._thread is not None
        first_entry._thread.join(timeout=2.0)

        lab.worker = lab.new_worker()
        if stop_mode == "timeout":
            lab.run.now[0] += 400
            lab.tick()
        else:
            with lab.run.queue.connect() as connection:
                connection.execute("UPDATE jobs SET state = 'cancelled' WHERE id = ?", (job_id,))
            lab.tick()

        assert len(runner.open_log_stream_calls) == 1
        assert len(stop_snapshots) == 1
        assert stop_snapshots[0] is not None
        assert stop_snapshots[0]["finished_at"] is not None
        assert not [
            line for line in lab.logs if "exited with code" in line or "stream read failed" in line
        ]
        final_row = lab.telemetry_row(lane_id)
        assert final_row is not None
        assert final_row["finished_at"] is not None
        assert final_row["events"] == live["events"]
        assert stream_path.read_bytes() == prior_replay
    finally:
        close_writer()


@pytest.mark.parametrize("failure_mode", ["open_outage", "missing_stdout", "start_session_error"])
def test_local_docker_telemetry_failed_adoption_preserves_replay_and_finalizes(
    tmp_path: Path,
    _local_docker_replay_root: Path,
    monkeypatch: pytest.MonkeyPatch,
    failure_mode: str,
) -> None:
    _skip_non_fake_local_docker()
    r_fd, w_fd = os.pipe()
    reader = os.fdopen(r_fd, "rb", buffering=0)
    writer = os.fdopen(w_fd, "wb", buffering=0)
    stop_snapshots: list[dict | None] = []
    calls = 0

    def close_writer() -> None:
        if not writer.closed:
            writer.close()

    first_proc = _FakeLogProc(reader, on_terminate=close_writer)
    second_proc = _FakeLogProc(io.BytesIO(b"")) if failure_mode == "start_session_error" else _FakeLogProc(None)

    def stream_factory(agent_id: str) -> object:
        nonlocal calls
        calls += 1
        if calls == 1:
            return first_proc
        if failure_mode == "open_outage":
            raise RunnerOutage("docker daemon offline")
        return second_proc

    lab: _LocalDockerLab

    def on_stop(agent_id: str) -> None:
        stop_snapshots.append(lab.telemetry_row(lab.lane_id()))

    runner = _FakeLocalDockerRunner(stream_factory, on_stop=on_stop)
    lab = _LocalDockerLab(
        tmp_path,
        runner,
        environ={telemetry.REPLAY_ROOT_ENV: str(_local_docker_replay_root)},
    )
    lab.silent.add((0, 1))
    lab.enqueue(ids=1, runner="local-docker")

    try:
        lab.tick()
        lane_id = lab.lane_id()
        writer.write(
            _claude_stream_lines(
                {
                    "type": "assistant",
                    "message": {
                        "id": "msg_keep",
                        "role": "assistant",
                        "content": [{"type": "text", "text": "Keep this replay"}],
                    },
                }
            )
        )
        stream_path = _local_docker_replay_root / "qa" / lane_id / telemetry.REPLAY_LOG_NAME
        _wait_until(lambda: stream_path.exists() and stream_path.stat().st_size > 0)
        lab.tick()
        prior_bytes = stream_path.read_bytes()
        assert len(prior_bytes) > 0
        live = lab.telemetry_row(lane_id)
        assert live is not None and live["finished_at"] is None

        first_entry = lab.worker._telemetry[lane_id]
        close_writer()
        assert first_entry._thread is not None
        first_entry._thread.join(timeout=2.0)

        lab.worker = lab.new_worker()
        if failure_mode == "start_session_error":
            def broken_start(**kwargs: object) -> object:
                raise RuntimeError("start_session exploded")

            monkeypatch.setattr(telemetry, "start_session", broken_start)

        lab.tick()
        assert stream_path.read_bytes() == prior_bytes

        lab.silent.discard((0, 1))
        lab.tick(2)

        assert lab.header()["result"] == "PASS"
        assert stream_path.read_bytes() == prior_bytes
        assert len(stop_snapshots) == 1
        assert stop_snapshots[0] is not None
        assert stop_snapshots[0]["finished_at"] is not None
        assert not [
            line for line in lab.logs if "exited with code" in line or "stream read failed" in line
        ]
        assert stop_snapshots[0]["exit_code"] == 0
        final_row = lab.telemetry_row(lane_id)
        assert final_row is not None
        assert final_row["finished_at"] is not None
    finally:
        close_writer()


@pytest.mark.parametrize("error_mode", ["nonzero_exit", "eio"])
def test_local_docker_telemetry_stream_exit_and_io_errors_log_once(
    tmp_path: Path,
    _local_docker_replay_root: Path,
    error_mode: str,
) -> None:
    _skip_non_fake_local_docker()
    procs: list[subprocess.Popen[bytes]] = []

    def stream_factory(agent_id: str) -> object:
        if error_mode == "nonzero_exit":
            proc = subprocess.Popen(
                [sys.executable, "-c", "import sys; sys.exit(1)"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
            )
            procs.append(proc)
            return proc
        stream = _ExplodingStream([], OSError(errno.EIO, "Input/output error"))
        return _FakeLogProc(stream, already_exited=True)

    runner = _FakeLocalDockerRunner(stream_factory)
    lab = _LocalDockerLab(
        tmp_path,
        runner,
        environ={telemetry.REPLAY_ROOT_ENV: str(_local_docker_replay_root)},
    )
    lab.silent.add((0, 1))
    lab.enqueue(ids=1, runner="local-docker")

    try:
        lab.tick()
        lane_id = lab.lane_id()
        entry = lab.worker._telemetry[lane_id]
        assert entry._thread is not None
        entry._thread.join(timeout=2.0)
        lab.tick()
        lab.silent.discard((0, 1))
        lab.tick(2)

        assert lab.header()["result"] == "PASS"
        if error_mode == "nonzero_exit":
            matches = [line for line in lab.logs if "telemetry" in line and "exited with code 1" in line]
        else:
            matches = [line for line in lab.logs if "telemetry" in line and "stream read failed" in line]
        assert len(matches) == 1
    finally:
        for proc in procs:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=2.0)


@pytest.mark.parametrize("event_kind", ["auth_failure", "full_usage", "usage_limit"])
def test_local_docker_telemetry_does_not_affect_worker_placement(
    tmp_path: Path,
    _local_docker_replay_root: Path,
    event_kind: str,
) -> None:
    _skip_non_fake_local_docker()
    now = time.time()
    if event_kind == "auth_failure":
        event = {
            "type": "assistant",
            "error": account_doctor.AUTHENTICATION_FAILED,
            "message": {
                "id": "msg_auth",
                "role": "assistant",
                "content": [{"type": "text", "text": "Invalid API key"}],
            },
        }
    elif event_kind == "full_usage":
        event = {
            "type": "rate_limit_event",
            "rate_limit_info": {
                "unifiedWindows": {
                    "five_hour": {"utilization": 1.0, "resetsAt": int(now + 3600)},
                    "seven_day": {"utilization": 1.0, "resetsAt": int(now + 86400)},
                }
            },
        }
    else:
        event = {
            "type": "result",
            "subtype": "error_during_execution",
            "is_error": True,
            "result": "You've hit your limit · resets 5pm (UTC)",
        }

    payload = _claude_stream_lines(event)
    runner = _FakeLocalDockerRunner(lambda agent_id: _FakeLogProc(io.BytesIO(payload), already_exited=True))
    lab = _LocalDockerLab(
        tmp_path,
        runner,
        environ={telemetry.REPLAY_ROOT_ENV: str(_local_docker_replay_root)},
    )
    machines = MachinesConfig(
        devices=(
            Device(
                name=DEFAULT_ORCH_HOST,
                slot_max=2,
                harnesses=MappingProxyType({"claude": "claude-bot"}),
                tailscale_name=f"{DEFAULT_ORCH_HOST}.example.ts.net",
                enabled=True,
                drain=False,
                workdir_root="/home/work",
                placeholders=(),
            ),
        )
    )

    def current_choice() -> tuple[str, Device] | None:
        with lab.run.queue.connect() as connection:
            loads = device_pool.account_loads(connection, machines, time.time())
        return device_pool.choose_pair(machines, "claude", {}, device_pool.Blocked(), loads)

    before = current_choice()
    assert before is not None and before[0] == "claude-default"

    lab.silent.add((0, 1))
    lab.enqueue(ids=1, runner="local-docker")
    lab.tick()
    lane_id = lab.lane_id()
    entry = lab.worker._telemetry[lane_id]
    assert entry._thread is not None
    entry._thread.join(timeout=2.0)
    lab.tick()
    lab.silent.discard((0, 1))
    lab.tick(2)

    assert lab.header()["result"] == "PASS"
    after = current_choice()
    assert after == before
    with lab.run.queue.connect() as connection:
        assert account_doctor.held(connection) == frozenset()
        assert (usage_readings.stored(connection) or []) == []
        assert lane_limit.account_limits(connection, time.time()) == {}
    row = lab.telemetry_row(lane_id)
    assert row is not None
    assert row["account"] is None
    if event_kind == "usage_limit":
        assert lane_limit.USAGE_LIMIT_REASON not in (row["exit_reason"] or "")


def test_local_docker_telemetry_slow_replay_write_does_not_stall_poll_finish_or_intake(
    tmp_path: Path,
    _local_docker_replay_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _skip_non_fake_local_docker()
    original_write = telemetry.EventLog.write
    write_entered = threading.Event()
    release_write = threading.Event()

    def slow_replay_write(self: telemetry.EventLog, data: bytes) -> bool:
        if self.records and not write_entered.is_set():
            write_entered.set()
            release_write.wait(timeout=1.1)
        return original_write(self, data)

    monkeypatch.setattr(telemetry.EventLog, "write", slow_replay_write)

    read_event = _claude_stream_lines(
        {
            "type": "assistant",
            "message": {
                "id": "msg_read",
                "role": "assistant",
                "content": [{"type": "tool_use", "id": "tu_r1", "name": "Read", "input": {"file_path": "/app/a.py"}}],
            },
        }
    )
    queue = SQLiteJobQueue(tmp_path / "slow-replay.db", clock=time.time)
    logs: list[str] = []
    r_fd, w_fd = os.pipe()
    reader = os.fdopen(r_fd, "rb", buffering=0)
    writer = os.fdopen(w_fd, "wb", buffering=0)

    def close_writer() -> None:
        if not writer.closed:
            writer.close()

    entry = _LocalLaneTelemetry(
        lane_id="lane-slow-replay-1",
        parent_job_id="job-slow-replay-1",
        lane_no=1,
        run_id="run-slow-replay-1",
        log=logs.append,
    )
    try:
        assert entry.start(
            queue=queue,
            repo=REPO,
            open_log_stream=lambda agent_id: _FakeLogProc(reader, on_terminate=close_writer),
            agent_id="local-docker-1",
            environ={telemetry.REPLAY_ROOT_ENV: str(_local_docker_replay_root)},
        )
        writer.write(read_event)
        assert write_entered.wait(timeout=2.0)

        poll_started = time.monotonic()
        entry.poll()
        poll_elapsed = time.monotonic() - poll_started
        assert poll_elapsed < TELEMETRY_POLL_TIMEOUT + 0.05

        finish_started = time.monotonic()
        entry.finish(0)
        finish_elapsed = time.monotonic() - finish_started
        assert finish_elapsed < TELEMETRY_FINISH_TIMEOUT + 0.05
    finally:
        release_write.set()
        close_writer()

    write_entered.clear()
    release_write.clear()
    r2_fd, w2_fd = os.pipe()
    reader2 = os.fdopen(r2_fd, "rb", buffering=0)
    writer2 = os.fdopen(w2_fd, "wb", buffering=0)

    def close_writer2() -> None:
        if not writer2.closed:
            writer2.close()

    runner = _FakeLocalDockerRunner(lambda agent_id: _FakeLogProc(reader2, on_terminate=close_writer2))
    lab = _LocalDockerLab(
        tmp_path / "intake",
        runner,
        environ={telemetry.REPLAY_ROOT_ENV: str(_local_docker_replay_root)},
    )
    lab.silent.add((0, 1))
    lab.enqueue(ids=1, runner="local-docker")
    try:
        lab.tick()
        writer2.write(read_event)
        assert write_entered.wait(timeout=2.0)
        lab.silent.discard((0, 1))
        fetch_at: list[float] = []
        original_intake = lab.worker._intake

        def timed_intake(plan: object, row: LaneRow) -> object:
            fetch_at.append(time.monotonic())
            return original_intake(plan, row)

        monkeypatch.setattr(lab.worker, "_intake", timed_intake)
        tick_started = time.monotonic()
        lab.tick()
        assert fetch_at
        assert fetch_at[0] - tick_started < 0.35
        release_write.set()
        lab.tick()
        assert lab.header()["result"] == "PASS"
    finally:
        release_write.set()
        close_writer2()


def test_local_docker_telemetry_unset_replay_skips_write_lock_under_db_contention(
    tmp_path: Path,
) -> None:
    _skip_non_fake_local_docker()
    runner = _FakeLocalDockerRunner(lambda agent_id: _FakeLogProc(io.BytesIO(b""), already_exited=True))
    lab = _LocalDockerLab(tmp_path, runner, environ={})
    lab.silent.add((0, 1))
    lab.enqueue(ids=1, runner="local-docker")
    lab.tick()
    lane_row = lab.worker._lanes(lab.worker._plans[next(iter(lab.worker._plans))].detail.run_id)[0]

    locked = threading.Event()
    release = threading.Event()

    def hold_lock() -> None:
        conn = sqlite3.connect(lab.run.queue.path, timeout=30)
        try:
            conn.execute("BEGIN IMMEDIATE")
            locked.set()
            release.wait(timeout=0.65)
        finally:
            conn.rollback()
            conn.close()

    holder = threading.Thread(target=hold_lock, daemon=True)
    holder.start()
    assert locked.wait(timeout=2.0)
    try:
        started = time.monotonic()
        lab.worker._release(lane_row, exit_code=0)
        lab.worker._finish_telemetry(lane_row)
        elapsed = time.monotonic() - started
    finally:
        release.set()
        holder.join(timeout=2.0)

    assert elapsed < 0.1
    assert not [line for line in lab.logs if "telemetry" in line]


@pytest.mark.parametrize("mode", ["restart_cancel", "restart_timeout", "normal_pass"])
def test_local_docker_telemetry_reconciles_terminal_lanes_after_db_contention(
    tmp_path: Path,
    _local_docker_replay_root: Path,
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
) -> None:
    _skip_non_fake_local_docker()
    r_fd, w_fd = os.pipe()
    reader = os.fdopen(r_fd, "rb", buffering=0)
    writer = os.fdopen(w_fd, "wb", buffering=0)

    def close_writer() -> None:
        if not writer.closed:
            writer.close()

    proc = _FakeLogProc(reader, on_terminate=close_writer)
    runner = _FakeLocalDockerRunner(lambda agent_id: proc)
    lab = _LocalDockerLab(
        tmp_path,
        runner,
        environ={telemetry.REPLAY_ROOT_ENV: str(_local_docker_replay_root)},
    )
    lab.silent.add((0, 1))
    job_id = lab.enqueue(ids=1, runner="local-docker")

    lock_thread: threading.Thread | None = None
    lock_release = threading.Event()
    lock_started = False

    try:
        lab.tick()
        lane_id = lab.lane_id()
        writer.write(
            _claude_stream_lines(
                {
                    "type": "assistant",
                    "message": {
                        "id": "msg_reconcile",
                        "role": "assistant",
                        "content": [{"type": "text", "text": "Alive before contention"}],
                        "usage": {"input_tokens": 50, "output_tokens": 10},
                    },
                }
            )
        )
        stream_path = _local_docker_replay_root / "qa" / lane_id / telemetry.REPLAY_LOG_NAME
        _wait_until(lambda: stream_path.exists() and stream_path.stat().st_size > 0)
        lab.tick()
        live = lab.telemetry_row(lane_id)
        assert live is not None and live["finished_at"] is None

        if mode in ("restart_cancel", "restart_timeout"):
            first_entry = lab.worker._telemetry[lane_id]
            close_writer()
            assert first_entry._thread is not None
            first_entry._thread.join(timeout=2.0)
            lab.worker = lab.new_worker()

        original_finish = lab.worker._finish_telemetry

        def contended_finish(row: LaneRow, *, exit_code: int | None = None) -> None:
            nonlocal lock_thread, lock_started
            if not lock_started:
                lock_started = True
                locked = threading.Event()

                def hold_lock() -> None:
                    conn = sqlite3.connect(lab.run.queue.path, timeout=30)
                    try:
                        conn.execute("BEGIN IMMEDIATE")
                        locked.set()
                        lock_release.wait(timeout=0.65)
                    finally:
                        conn.rollback()
                        conn.close()

                lock_thread = threading.Thread(target=hold_lock, daemon=True)
                lock_thread.start()
                assert locked.wait(timeout=2.0)
            original_finish(row, exit_code=exit_code)

        monkeypatch.setattr(lab.worker, "_finish_telemetry", contended_finish)

        if mode == "restart_cancel":
            with lab.run.queue.connect() as connection:
                connection.execute("UPDATE jobs SET state = 'cancelled' WHERE id = ?", (job_id,))
            lab.tick(5)
        elif mode == "restart_timeout":
            lab.run.now[0] += 400
            lab.tick(5)
        else:
            lab.silent.discard((0, 1))
            lab.tick(5)

        if lock_thread is not None:
            lock_thread.join(timeout=2.0)
        lab.tick(2)

        final_row = lab.telemetry_row(lane_id)
        assert final_row is not None
        assert final_row["finished_at"] is not None
        assert final_row["events"] == live["events"]
        if mode == "normal_pass":
            assert lab.header()["result"] == "PASS"
            assert final_row["exit_code"] == 0
    finally:
        lock_release.set()
        if lock_thread is not None:
            lock_thread.join(timeout=2.0)
        close_writer()


def test_local_docker_telemetry_tick_reconciles_orphaned_terminal_lane(
    tmp_path: Path,
    _local_docker_replay_root: Path,
) -> None:
    _skip_non_fake_local_docker()
    r_fd, w_fd = os.pipe()
    reader = os.fdopen(r_fd, "rb", buffering=0)
    writer = os.fdopen(w_fd, "wb", buffering=0)

    def close_writer() -> None:
        if not writer.closed:
            writer.close()

    runner = _FakeLocalDockerRunner(lambda agent_id: _FakeLogProc(reader, on_terminate=close_writer))
    lab = _LocalDockerLab(
        tmp_path,
        runner,
        environ={telemetry.REPLAY_ROOT_ENV: str(_local_docker_replay_root)},
    )
    lab.silent.add((0, 1))
    job_id = lab.enqueue(ids=1, runner="local-docker")

    try:
        lab.tick()
        lane_id = lab.lane_id()
        writer.write(
            _claude_stream_lines(
                {
                    "type": "assistant",
                    "message": {
                        "id": "msg_orphan",
                        "role": "assistant",
                        "content": [{"type": "text", "text": "Before crash"}],
                        "usage": {"input_tokens": 42, "output_tokens": 8},
                    },
                }
            )
        )
        stream_path = _local_docker_replay_root / "qa" / lane_id / telemetry.REPLAY_LOG_NAME
        _wait_until(lambda: stream_path.exists() and stream_path.stat().st_size > 0)
        lab.tick()
        first_entry = lab.worker._telemetry[lane_id]
        close_writer()
        assert first_entry._thread is not None
        first_entry._thread.join(timeout=2.0)

        with lab.run.queue.connect() as connection:
            connection.execute(
                "UPDATE qa_lanes SET state = 'reported', finished_at = ? WHERE lane_id = ?",
                (lab.run.now[0], lane_id),
            )
            connection.execute("UPDATE jobs SET state = 'done' WHERE id = ?", (job_id,))

        lab.worker = lab.new_worker()
        lab.tick()

        final_row = lab.telemetry_row(lane_id)
        assert final_row is not None
        assert final_row["finished_at"] is not None
        assert final_row["exit_code"] == 0
        assert final_row["events"] == 1
    finally:
        close_writer()


@pytest.mark.parametrize("mode", ["partial_exit_1", "partial_eio", "empty_exit_1"])
def test_local_docker_telemetry_incomplete_adoption_preserves_replay_and_counters(
    tmp_path: Path,
    _local_docker_replay_root: Path,
    mode: str,
) -> None:
    _skip_non_fake_local_docker()
    event_1 = {"type": "system", "subtype": "init", "model": "claude-sonnet-4-6"}
    event_2 = {
        "type": "assistant",
        "message": {
            "id": "msg_a1",
            "role": "assistant",
            "content": [{"type": "text", "text": "First historical action"}],
            "usage": {"input_tokens": 143, "output_tokens": 20},
        },
    }
    event_3 = {
        "type": "assistant",
        "message": {
            "id": "msg_a2",
            "role": "assistant",
            "content": [{"type": "text", "text": "Second historical action"}],
            "usage": {"input_tokens": 86, "output_tokens": 30},
        },
    }

    r_fd, w_fd = os.pipe()
    reader = os.fdopen(r_fd, "rb", buffering=0)
    writer = os.fdopen(w_fd, "wb", buffering=0)
    stop_snapshots: list[dict | None] = []
    procs: list[subprocess.Popen[bytes]] = []
    calls = 0

    def close_writer() -> None:
        if not writer.closed:
            writer.close()

    first_proc = _FakeLogProc(reader, on_terminate=close_writer)

    def stream_factory(agent_id: str) -> object:
        nonlocal calls
        calls += 1
        if calls == 1:
            return first_proc
        if mode == "partial_exit_1":
            partial = _claude_stream_lines(event_1, event_2)
            proc = subprocess.Popen(
                [sys.executable, "-c", f"import sys; sys.stdout.buffer.write({partial!r}); sys.stdout.buffer.flush(); sys.exit(1)"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
            )
            procs.append(proc)
            return proc
        if mode == "partial_eio":
            lines = [
                _claude_stream_lines(event_1),
                _claude_stream_lines(event_2),
            ]
            return _FakeLogProc(_ExplodingStream(lines, OSError(errno.EIO, "Input/output error")), already_exited=True)
        proc = subprocess.Popen(
            [sys.executable, "-c", "import sys; sys.exit(1)"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
        procs.append(proc)
        return proc

    lab: _LocalDockerLab

    def on_stop(agent_id: str) -> None:
        stop_snapshots.append(lab.telemetry_row(lab.lane_id()))

    runner = _FakeLocalDockerRunner(stream_factory, on_stop=on_stop)
    lab = _LocalDockerLab(
        tmp_path,
        runner,
        environ={telemetry.REPLAY_ROOT_ENV: str(_local_docker_replay_root)},
    )
    lab.silent.add((0, 1))
    lab.enqueue(ids=1, runner="local-docker")

    try:
        lab.tick()
        lane_id = lab.lane_id()
        writer.write(_claude_stream_lines(event_1, event_2, event_3))
        stream_path = _local_docker_replay_root / "qa" / lane_id / telemetry.REPLAY_LOG_NAME
        _wait_until(
            lambda: stream_path.exists()
            and "Second historical action" in stream_path.read_text(encoding="utf-8")
        )
        lab.tick()
        before_row = lab.telemetry_row(lane_id)
        assert before_row is not None
        assert before_row["events"] == 3
        assert before_row["tokens_in"] == 229
        assert before_row["finished_at"] is None
        prior_replay = stream_path.read_bytes()

        first_entry = lab.worker._telemetry[lane_id]
        close_writer()
        assert first_entry._thread is not None
        first_entry._thread.join(timeout=2.0)

        lab.worker = lab.new_worker()
        lab.tick()
        adopted = lab.worker._telemetry[lane_id]
        assert adopted._thread is not None
        adopted._thread.join(timeout=2.0)
        lab.tick()

        assert stream_path.read_bytes() == prior_replay
        mid_row = lab.telemetry_row(lane_id)
        assert mid_row is not None
        assert mid_row["events"] == 3
        assert mid_row["tokens_in"] == 229

        lab.silent.discard((0, 1))
        lab.tick(2)

        assert lab.header()["result"] == "PASS"
        assert len(stop_snapshots) == 1
        assert stop_snapshots[0] is not None
        assert stop_snapshots[0]["finished_at"] is not None
        assert stop_snapshots[0]["events"] == 3
        assert stop_snapshots[0]["tokens_in"] == 229
        assert stream_path.read_bytes() == prior_replay
        final_row = lab.telemetry_row(lane_id)
        assert final_row is not None
        assert final_row["finished_at"] is not None
        assert final_row["events"] == 3
        assert final_row["tokens_in"] == 229
    finally:
        close_writer()
        for proc in procs:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=2.0)


def test_local_docker_telemetry_complete_adoption_replaces_and_appends_new_events(
    tmp_path: Path,
    _local_docker_replay_root: Path,
) -> None:
    _skip_non_fake_local_docker()
    event_1 = {"type": "system", "subtype": "init", "model": "claude-sonnet-4-6"}
    event_2 = {
        "type": "assistant",
        "message": {
            "id": "msg_c1",
            "role": "assistant",
            "content": [{"type": "text", "text": "Historical one"}],
            "usage": {"input_tokens": 143, "output_tokens": 20},
        },
    }
    event_3 = {
        "type": "assistant",
        "message": {
            "id": "msg_c2",
            "role": "assistant",
            "content": [{"type": "text", "text": "Historical two"}],
            "usage": {"input_tokens": 86, "output_tokens": 30},
        },
    }
    event_4 = {
        "type": "assistant",
        "message": {
            "id": "msg_c3",
            "role": "assistant",
            "content": [{"type": "text", "text": "Post-restart action"}],
            "usage": {"input_tokens": 50, "output_tokens": 15},
        },
    }

    r_fd, w_fd = os.pipe()
    reader = os.fdopen(r_fd, "rb", buffering=0)
    writer = os.fdopen(w_fd, "wb", buffering=0)
    calls = 0

    def close_writer() -> None:
        if not writer.closed:
            writer.close()

    def stream_factory(agent_id: str) -> object:
        nonlocal calls
        calls += 1
        if calls == 1:
            return _FakeLogProc(reader, on_terminate=close_writer)
        full = _claude_stream_lines(event_1, event_2, event_3, event_4)
        return _FakeLogProc(io.BytesIO(full), already_exited=True)

    runner = _FakeLocalDockerRunner(stream_factory)
    lab = _LocalDockerLab(
        tmp_path,
        runner,
        environ={telemetry.REPLAY_ROOT_ENV: str(_local_docker_replay_root)},
    )
    lab.silent.add((0, 1))
    lab.enqueue(ids=1, runner="local-docker")

    try:
        lab.tick()
        lane_id = lab.lane_id()
        writer.write(_claude_stream_lines(event_1, event_2, event_3))
        stream_path = _local_docker_replay_root / "qa" / lane_id / telemetry.REPLAY_LOG_NAME
        _wait_until(
            lambda: stream_path.exists() and "Historical two" in stream_path.read_text(encoding="utf-8")
        )
        lab.tick()
        first_entry = lab.worker._telemetry[lane_id]
        close_writer()
        assert first_entry._thread is not None
        first_entry._thread.join(timeout=2.0)

        lab.worker = lab.new_worker()
        lab.tick()
        adopted = lab.worker._telemetry[lane_id]
        assert adopted._thread is not None
        adopted._thread.join(timeout=2.0)
        lab.tick()

        replay_text = stream_path.read_text(encoding="utf-8")
        assert "Historical one" in replay_text
        assert "Historical two" in replay_text
        assert "Post-restart action" in replay_text
        assert len(replay_text.splitlines()) == 3
        live_row = lab.telemetry_row(lane_id)
        assert live_row is not None
        assert live_row["events"] == 4
        assert live_row["tokens_in"] == 279

        lab.silent.discard((0, 1))
        lab.tick(2)
        assert lab.header()["result"] == "PASS"
        final_row = lab.telemetry_row(lane_id)
        assert final_row is not None
        assert final_row["finished_at"] is not None
        assert final_row["events"] == 4
        assert final_row["tokens_in"] == 279
    finally:
        close_writer()


def test_local_docker_telemetry_poll_transaction_does_not_wait_on_replay_io_or_stall_intake(
    tmp_path: Path,
    _local_docker_replay_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _skip_non_fake_local_docker()
    action_1 = {
        "type": "assistant",
        "message": {
            "id": "msg_f1_1",
            "role": "assistant",
            "content": [{"type": "text", "text": "First action"}],
        },
    }
    action_2 = {
        "type": "assistant",
        "message": {
            "id": "msg_f1_2",
            "role": "assistant",
            "content": [{"type": "text", "text": "Second action"}],
        },
    }

    r_fd, w_fd = os.pipe()
    reader = os.fdopen(r_fd, "rb", buffering=0)
    writer = os.fdopen(w_fd, "wb", buffering=0)

    def close_writer() -> None:
        if not writer.closed:
            writer.close()

    runner = _FakeLocalDockerRunner(lambda agent_id: _FakeLogProc(reader, on_terminate=close_writer))
    lab = _LocalDockerLab(
        tmp_path,
        runner,
        environ={telemetry.REPLAY_ROOT_ENV: str(_local_docker_replay_root)},
    )
    lab.silent.add((0, 1))
    lab.enqueue(ids=1, runner="local-docker")

    original_last_seen = telemetry.last_seen
    original_write = telemetry.EventLog.write
    pause_last_seen = threading.Event()
    last_seen_entered = threading.Event()
    release_last_seen = threading.Event()
    arm_slow_write = threading.Event()
    slow_write_entered = threading.Event()
    release_slow_write = threading.Event()

    def paused_last_seen(connection: sqlite3.Connection, job_id: str) -> float | None:
        if pause_last_seen.is_set() and not last_seen_entered.is_set():
            last_seen_entered.set()
            release_last_seen.wait(timeout=3.0)
        return original_last_seen(connection, job_id)

    def slow_replay_write(self: telemetry.EventLog, data: bytes) -> bool:
        if self.records and arm_slow_write.is_set() and not slow_write_entered.is_set():
            slow_write_entered.set()
            release_slow_write.wait(timeout=1.2)
        return original_write(self, data)

    monkeypatch.setattr(telemetry, "last_seen", paused_last_seen)
    monkeypatch.setattr(telemetry.EventLog, "write", slow_replay_write)

    try:
        lab.tick()
        lane_id = lab.lane_id()
        writer.write(_claude_stream_lines(action_1))
        stream_path = _local_docker_replay_root / "qa" / lane_id / telemetry.REPLAY_LOG_NAME
        _wait_until(lambda: stream_path.exists() and "First action" in stream_path.read_text(encoding="utf-8"))
        lab.tick()
        first_row = lab.telemetry_row(lane_id)
        assert first_row is not None
        assert first_row["events"] == 1

        pause_last_seen.set()
        poll_caller = threading.Thread(target=lab.worker._telemetry[lane_id].poll, daemon=True)
        poll_caller.start()
        assert last_seen_entered.wait(timeout=2.0)

        arm_slow_write.set()
        writer.write(_claude_stream_lines(action_2))
        assert slow_write_entered.wait(timeout=2.0)

        release_last_seen.set()
        poll_caller.join(timeout=2.0)
        assert not poll_caller.is_alive()

        lab.silent.discard((0, 1))
        intake_started = time.monotonic()
        lab.tick()
        intake_elapsed = time.monotonic() - intake_started
        assert intake_elapsed < 0.75
        assert lab.header()["result"] == "PASS"
    finally:
        release_last_seen.set()
        release_slow_write.set()
        close_writer()


@pytest.mark.parametrize("target_phase", ["poll", "finish"])
def test_local_docker_telemetry_thread_start_failure_is_contained_on_poll_and_finish(
    tmp_path: Path,
    _local_docker_replay_root: Path,
    monkeypatch: pytest.MonkeyPatch,
    target_phase: str,
) -> None:
    _skip_non_fake_local_docker()
    action_1 = {
        "type": "assistant",
        "message": {
            "id": "msg_thr_1",
            "role": "assistant",
            "content": [{"type": "text", "text": "Action before thread exhaustion"}],
        },
    }

    r_fd, w_fd = os.pipe()
    reader = os.fdopen(r_fd, "rb", buffering=0)
    writer = os.fdopen(w_fd, "wb", buffering=0)

    def close_writer() -> None:
        if not writer.closed:
            writer.close()

    stopped: list[str] = []
    stop_snapshots: list[dict | None] = []
    lab: _LocalDockerLab

    def on_stop(agent_id: str) -> None:
        stopped.append(agent_id)
        stop_snapshots.append(lab.telemetry_row(lab.lane_id()))

    runner = _FakeLocalDockerRunner(
        lambda agent_id: _FakeLogProc(reader, on_terminate=close_writer),
        on_stop=on_stop,
    )
    lab = _LocalDockerLab(
        tmp_path,
        runner,
        environ={telemetry.REPLAY_ROOT_ENV: str(_local_docker_replay_root)},
    )
    lab.silent.add((0, 1))
    lab.enqueue(ids=1, runner="local-docker")

    original_start = threading.Thread.start
    injected = [False]
    prefix = f"qa-telemetry-{target_phase}-"

    def fail_target_thread_start(self: threading.Thread) -> None:
        if self.name.startswith(prefix) and not injected[0]:
            injected[0] = True
            raise RuntimeError("can't start new thread")
        original_start(self)

    try:
        lab.tick()
        lane_id = lab.lane_id()
        writer.write(_claude_stream_lines(action_1))
        stream_path = _local_docker_replay_root / "qa" / lane_id / telemetry.REPLAY_LOG_NAME
        _wait_until(
            lambda: stream_path.exists() and "Action before thread exhaustion" in stream_path.read_text(encoding="utf-8")
        )
        lab.tick()

        monkeypatch.setattr(threading.Thread, "start", fail_target_thread_start)
        if target_phase == "poll":
            lab.tick()
            assert injected[0]
            assert not any("qa run " in line and "RuntimeError" in line for line in lab.logs)
            assert any("telemetry flush failed: RuntimeError" in line for line in lab.logs)
            lab.silent.discard((0, 1))
            lab.tick()
            assert lab.header()["result"] == "PASS"
            assert len(stopped) == 1
        else:
            lab.silent.discard((0, 1))
            lab.tick()
            assert injected[0]
            assert not any("qa run " in line and "RuntimeError" in line for line in lab.logs)
            assert any("telemetry finish failed: RuntimeError" in line for line in lab.logs)
            assert len(stopped) == 1
            assert stop_snapshots[0] is not None
            assert stop_snapshots[0]["finished_at"] is not None
            assert lab.header()["result"] == "PASS"
            final_row = lab.telemetry_row(lane_id)
            assert final_row is not None
            assert final_row["finished_at"] is not None
    finally:
        close_writer()


@pytest.mark.parametrize("mode", ["exit_1", "eio", "complete"])
def test_local_docker_telemetry_incomplete_delta_adoption_preserves_complete_snapshot(
    tmp_path: Path,
    _local_docker_replay_root: Path,
    mode: str,
) -> None:
    _skip_non_fake_local_docker()
    delta_event = {
        "type": "assistant",
        "delta": True,
        "message": {
            "id": "msg_delta_1",
            "role": "assistant",
            "content": [{"type": "text", "text": "begin"}],
        },
    }
    complete_event = {
        "type": "assistant",
        "message": {
            "id": "msg_delta_1",
            "role": "assistant",
            "content": [{"type": "text", "text": "begin and end of the message"}],
        },
    }
    followup_event = {
        "type": "assistant",
        "message": {
            "id": "msg_delta_2",
            "role": "assistant",
            "content": [{"type": "text", "text": "post restart follow-up"}],
        },
    }

    r_fd, w_fd = os.pipe()
    reader = os.fdopen(r_fd, "rb", buffering=0)
    writer = os.fdopen(w_fd, "wb", buffering=0)
    procs: list[subprocess.Popen[bytes]] = []
    calls = 0

    def close_writer() -> None:
        if not writer.closed:
            writer.close()

    def stream_factory(agent_id: str) -> object:
        nonlocal calls
        calls += 1
        if calls == 1:
            return _FakeLogProc(reader, on_terminate=close_writer)
        if mode == "complete":
            full = _claude_stream_lines(delta_event, complete_event, followup_event)
            return _FakeLogProc(io.BytesIO(full), already_exited=True)
        partial = _claude_stream_lines(delta_event)
        if mode == "exit_1":
            proc = subprocess.Popen(
                [sys.executable, "-c", f"import sys; sys.stdout.buffer.write({partial!r}); sys.stdout.buffer.flush(); sys.exit(1)"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
            )
            procs.append(proc)
            return proc
        return _FakeLogProc(_ExplodingStream([partial], OSError(errno.EIO, "Input/output error")), already_exited=True)

    runner = _FakeLocalDockerRunner(stream_factory)
    lab = _LocalDockerLab(
        tmp_path,
        runner,
        environ={telemetry.REPLAY_ROOT_ENV: str(_local_docker_replay_root)},
    )
    lab.silent.add((0, 1))
    lab.enqueue(ids=1, runner="local-docker")

    try:
        lab.tick()
        lane_id = lab.lane_id()
        writer.write(_claude_stream_lines(delta_event, complete_event))
        stream_path = _local_docker_replay_root / "qa" / lane_id / telemetry.REPLAY_LOG_NAME
        _wait_until(
            lambda: stream_path.exists()
            and "begin and end of the message" in stream_path.read_text(encoding="utf-8")
        )
        lab.tick()
        before_row = lab.telemetry_row(lane_id)
        assert before_row is not None
        assert before_row["events"] == 2
        prior_replay = stream_path.read_bytes()

        first_entry = lab.worker._telemetry[lane_id]
        close_writer()
        assert first_entry._thread is not None
        first_entry._thread.join(timeout=2.0)

        lab.worker = lab.new_worker()
        lab.tick()
        adopted = lab.worker._telemetry[lane_id]
        assert adopted._thread is not None
        adopted._thread.join(timeout=2.0)
        lab.tick()

        lab.silent.discard((0, 1))
        lab.tick(2)
        assert lab.header()["result"] == "PASS"

        records = [json.loads(line) for line in stream_path.read_text(encoding="utf-8").splitlines()]
        final_row = lab.telemetry_row(lane_id)
        assert final_row is not None
        assert final_row["finished_at"] is not None
        if mode == "complete":
            assert [rec["text"] for rec in records] == ["begin and end of the message", "post restart follow-up"]
            assert final_row["events"] == 3
        else:
            assert len(records) == 1
            assert records[0]["text"] == "begin and end of the message"
            assert stream_path.read_bytes() == prior_replay
            assert final_row["events"] == 2
    finally:
        close_writer()
        for proc in procs:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=2.0)


@pytest.mark.parametrize("mode", ["exit_1", "eio", "complete"])
def test_local_docker_telemetry_rotated_adoption_requires_full_history_before_cutover(
    tmp_path: Path,
    _local_docker_replay_root: Path,
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
) -> None:
    _skip_non_fake_local_docker()
    monkeypatch.setattr(telemetry, "MAX_LOG_BYTES", 180)
    events = [
        {
            "type": "assistant",
            "message": {
                "id": f"msg_rot_{index:02d}",
                "role": "assistant",
                "content": [{"type": "text", "text": f"act-{index:02d}"}],
            },
        }
        for index in range(13)
    ]

    r_fd, w_fd = os.pipe()
    reader = os.fdopen(r_fd, "rb", buffering=0)
    writer = os.fdopen(w_fd, "wb", buffering=0)
    procs: list[subprocess.Popen[bytes]] = []
    calls = 0

    def close_writer() -> None:
        if not writer.closed:
            writer.close()

    def stream_factory(agent_id: str) -> object:
        nonlocal calls
        calls += 1
        if calls == 1:
            return _FakeLogProc(reader, on_terminate=close_writer)
        if mode == "complete":
            return _FakeLogProc(io.BytesIO(_claude_stream_lines(*events[:13])), already_exited=True)
        partial = _claude_stream_lines(*events[:5])
        if mode == "exit_1":
            proc = subprocess.Popen(
                [sys.executable, "-c", f"import sys; sys.stdout.buffer.write({partial!r}); sys.stdout.buffer.flush(); sys.exit(1)"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
            )
            procs.append(proc)
            return proc
        return _FakeLogProc(
            _ExplodingStream([_claude_stream_lines(item) for item in events[:5]], OSError(errno.EIO, "Input/output error")),
            already_exited=True,
        )

    runner = _FakeLocalDockerRunner(stream_factory)
    lab = _LocalDockerLab(
        tmp_path,
        runner,
        environ={telemetry.REPLAY_ROOT_ENV: str(_local_docker_replay_root)},
    )
    lab.silent.add((0, 1))
    lab.enqueue(ids=1, runner="local-docker")

    def read_generations(stream_path: Path) -> list[str]:
        rotated = stream_path.with_name(stream_path.name + ".1")
        texts: list[str] = []
        for path in (rotated, stream_path):
            if path.exists():
                for line in path.read_text(encoding="utf-8").splitlines():
                    texts.append(json.loads(line)["text"])
        return texts

    try:
        lab.tick()
        lane_id = lab.lane_id()
        writer.write(_claude_stream_lines(*events[:12]))
        stream_path = _local_docker_replay_root / "qa" / lane_id / telemetry.REPLAY_LOG_NAME
        _wait_until(lambda: "act-11" in _rotating_log_text(stream_path))
        lab.tick()
        before_row = lab.telemetry_row(lane_id)
        assert before_row is not None
        assert before_row["events"] == 12
        prior_texts = read_generations(stream_path)
        assert prior_texts[-1] == "act-11"
        assert len(prior_texts) < 12

        first_entry = lab.worker._telemetry[lane_id]
        close_writer()
        assert first_entry._thread is not None
        first_entry._thread.join(timeout=2.0)

        lab.worker = lab.new_worker()
        lab.tick()
        adopted = lab.worker._telemetry[lane_id]
        assert adopted._thread is not None
        adopted._thread.join(timeout=2.0)
        lab.tick()

        lab.silent.discard((0, 1))
        lab.tick(2)
        assert lab.header()["result"] == "PASS"

        after_texts = read_generations(stream_path)
        final_row = lab.telemetry_row(lane_id)
        assert final_row is not None
        assert final_row["finished_at"] is not None
        if mode == "complete":
            assert after_texts[-1] == "act-12"
            assert final_row["events"] == 13
        else:
            assert after_texts == prior_texts
            assert final_row["events"] == 12
    finally:
        close_writer()
        for proc in procs:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=2.0)


def test_local_docker_telemetry_healthy_restart_preserves_started_at_and_elapsed(
    tmp_path: Path,
    _local_docker_replay_root: Path,
) -> None:
    _skip_non_fake_local_docker()
    action_1 = {
        "type": "assistant",
        "message": {
            "id": "msg_life_1",
            "role": "assistant",
            "content": [{"type": "text", "text": "Lifetime action"}],
        },
    }

    r_fd, w_fd = os.pipe()
    reader = os.fdopen(r_fd, "rb", buffering=0)
    writer = os.fdopen(w_fd, "wb", buffering=0)
    calls = 0

    def close_writer() -> None:
        if not writer.closed:
            writer.close()

    def stream_factory(agent_id: str) -> object:
        nonlocal calls
        calls += 1
        if calls == 1:
            return _FakeLogProc(reader, on_terminate=close_writer)
        return _FakeLogProc(io.BytesIO(_claude_stream_lines(action_1)), already_exited=True)

    runner = _FakeLocalDockerRunner(stream_factory)
    lab = _LocalDockerLab(
        tmp_path,
        runner,
        environ={telemetry.REPLAY_ROOT_ENV: str(_local_docker_replay_root)},
    )
    lab.silent.add((0, 1))
    lab.enqueue(ids=1, runner="local-docker")

    try:
        lab.tick()
        lane_id = lab.lane_id()
        writer.write(_claude_stream_lines(action_1))
        stream_path = _local_docker_replay_root / "qa" / lane_id / telemetry.REPLAY_LOG_NAME
        _wait_until(lambda: stream_path.exists() and "Lifetime action" in stream_path.read_text(encoding="utf-8"))
        lab.tick()
        before_row = lab.telemetry_row(lane_id)
        assert before_row is not None
        original_started_at = before_row["started_at"]

        first_entry = lab.worker._telemetry[lane_id]
        close_writer()
        assert first_entry._thread is not None
        first_entry._thread.join(timeout=2.0)

        time.sleep(0.35)
        lab.worker = lab.new_worker()
        lab.tick()
        adopted = lab.worker._telemetry[lane_id]
        assert adopted._thread is not None
        adopted._thread.join(timeout=2.0)
        lab.tick()
        lab.tick()

        mid_row = lab.telemetry_row(lane_id)
        assert mid_row is not None
        assert mid_row["started_at"] == pytest.approx(original_started_at, abs=0.01)
        assert mid_row["elapsed_seconds"] >= 0.35

        lab.silent.discard((0, 1))
        lab.tick()
        assert lab.header()["result"] == "PASS"

        final_row = lab.telemetry_row(lane_id)
        assert final_row is not None
        assert final_row["finished_at"] is not None
        assert final_row["started_at"] == pytest.approx(original_started_at, abs=0.01)
        assert final_row["elapsed_seconds"] >= 0.35
    finally:
        close_writer()


def test_local_docker_telemetry_healthy_adoption_publishes_authoritative_final_usage(
    tmp_path: Path,
    _local_docker_replay_root: Path,
) -> None:
    _skip_non_fake_local_docker()
    fixture = Path(__file__).resolve().parent / "fixtures" / "telemetry" / "claude_stream.jsonl"
    raw_lines = fixture.read_bytes().splitlines(keepends=True)
    assert len(raw_lines) == 12
    prefix = b"".join(raw_lines[:11])
    full = b"".join(raw_lines)

    r_fd, w_fd = os.pipe()
    reader = os.fdopen(r_fd, "rb", buffering=0)
    writer = os.fdopen(w_fd, "wb", buffering=0)
    calls = 0

    def close_writer() -> None:
        if not writer.closed:
            writer.close()

    def stream_factory(agent_id: str) -> object:
        nonlocal calls
        calls += 1
        if calls == 1:
            return _FakeLogProc(reader, on_terminate=close_writer)
        return _FakeLogProc(io.BytesIO(full), already_exited=True)

    runner = _FakeLocalDockerRunner(stream_factory)
    lab = _LocalDockerLab(
        tmp_path,
        runner,
        environ={telemetry.REPLAY_ROOT_ENV: str(_local_docker_replay_root)},
    )
    lab.silent.add((0, 1))
    lab.enqueue(ids=1, runner="local-docker")

    try:
        lab.tick()
        lane_id = lab.lane_id()
        writer.write(prefix)
        stream_path = _local_docker_replay_root / "qa" / lane_id / telemetry.REPLAY_LOG_NAME
        _wait_until(
            lambda: stream_path.exists()
            and "Done; one test still fails." in stream_path.read_text(encoding="utf-8")
        )
        lab.tick()
        before_row = lab.telemetry_row(lane_id)
        assert before_row is not None
        assert [
            before_row["events"],
            before_row["turns"],
            before_row["tokens_in"],
            before_row["tokens_cached"],
            before_row["tokens_out"],
        ] == [11, 5, 6860, 6400, 295]

        first_entry = lab.worker._telemetry[lane_id]
        close_writer()
        assert first_entry._thread is not None
        first_entry._thread.join(timeout=2.0)

        lab.worker = lab.new_worker()
        lab.tick()
        adopted = lab.worker._telemetry[lane_id]
        assert adopted._thread is not None
        adopted._thread.join(timeout=2.0)
        lab.tick()

        adopted_row = lab.telemetry_row(lane_id)
        assert adopted_row is not None
        assert [
            adopted_row["events"],
            adopted_row["turns"],
            adopted_row["tokens_in"],
            adopted_row["tokens_cached"],
            adopted_row["tokens_out"],
        ] == [12, 6, 5460, 5000, 300]

        lab.silent.discard((0, 1))
        lab.tick(2)
        assert lab.header()["result"] == "PASS"
        final_row = lab.telemetry_row(lane_id)
        assert final_row is not None
        assert final_row["finished_at"] is not None
        assert [
            final_row["events"],
            final_row["turns"],
            final_row["tokens_in"],
            final_row["tokens_cached"],
            final_row["tokens_out"],
        ] == [12, 6, 5460, 5000, 300]
    finally:
        close_writer()


def test_local_docker_telemetry_healthy_adoption_resumes_after_scrubber_change(
    tmp_path: Path,
    _local_docker_replay_root: Path,
) -> None:
    _skip_non_fake_local_docker()
    secret_a = "alpha harbor phrase"
    secret_b = "beta orchard phrase"
    event_1 = {
        "type": "assistant",
        "message": {
            "id": "msg_scrub_1",
            "role": "assistant",
            "content": [{"type": "text", "text": f"Check tokens {secret_a} and {secret_b}"}],
            "usage": {"input_tokens": 50, "output_tokens": 10},
        },
    }
    event_2 = {
        "type": "assistant",
        "message": {
            "id": "msg_scrub_2",
            "role": "assistant",
            "content": [{"type": "text", "text": f"Post-restart scrubbed action {secret_b}"}],
            "usage": {"input_tokens": 25, "output_tokens": 5},
        },
    }

    r_fd, w_fd = os.pipe()
    reader = os.fdopen(r_fd, "rb", buffering=0)
    writer = os.fdopen(w_fd, "wb", buffering=0)
    calls = 0

    def close_writer() -> None:
        if not writer.closed:
            writer.close()

    def stream_factory(agent_id: str) -> object:
        nonlocal calls
        calls += 1
        if calls == 1:
            return _FakeLogProc(reader, on_terminate=close_writer)
        return _FakeLogProc(io.BytesIO(_claude_stream_lines(event_1, event_2)), already_exited=True)

    runner = _FakeLocalDockerRunner(stream_factory)
    lab = _LocalDockerLab(
        tmp_path,
        runner,
        environ={
            telemetry.REPLAY_ROOT_ENV: str(_local_docker_replay_root),
            "QA_SYNTHETIC_TOKEN": secret_a,
        },
    )
    lab.silent.add((0, 1))
    lab.enqueue(ids=1, runner="local-docker")

    try:
        lab.tick()
        lane_id = lab.lane_id()
        writer.write(_claude_stream_lines(event_1))
        stream_path = _local_docker_replay_root / "qa" / lane_id / telemetry.REPLAY_LOG_NAME
        _wait_until(lambda: stream_path.exists() and stream_path.stat().st_size > 0)
        lab.tick()
        before_row = lab.telemetry_row(lane_id)
        assert before_row is not None
        assert before_row["events"] == 1
        prior_text = stream_path.read_text(encoding="utf-8")
        assert secret_a not in prior_text
        assert secret_b in prior_text

        first_entry = lab.worker._telemetry[lane_id]
        close_writer()
        assert first_entry._thread is not None
        first_entry._thread.join(timeout=2.0)

        lab._worker_environ["QA_SYNTHETIC_TOKEN"] = secret_b
        lab.worker = lab.new_worker()
        lab.tick()
        adopted = lab.worker._telemetry[lane_id]
        assert adopted._thread is not None
        adopted._thread.join(timeout=2.0)
        lab.tick()

        replay_text = stream_path.read_text(encoding="utf-8")
        replay_lines = replay_text.splitlines()
        assert len(replay_lines) == 2
        assert replay_lines[0] == prior_text.splitlines()[0]
        assert secret_a not in replay_text
        assert secret_b not in replay_lines[1]
        assert "Post-restart scrubbed action" in replay_lines[1]
        adopted_row = lab.telemetry_row(lane_id)
        assert adopted_row is not None
        assert adopted_row["events"] == 2
        assert adopted_row["tokens_in"] == 75

        lab.silent.discard((0, 1))
        lab.tick(2)
        assert lab.header()["result"] == "PASS"
        final_row = lab.telemetry_row(lane_id)
        assert final_row is not None
        assert final_row["finished_at"] is not None
        assert final_row["events"] == 2
    finally:
        close_writer()


@pytest.mark.parametrize("mode", ["large_replay_scan", "slow_open_log_stream"])
def test_local_docker_telemetry_adoption_startup_and_large_replay_scan_do_not_delay_other_lane_intake(
    tmp_path: Path,
    _local_docker_replay_root: Path,
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
) -> None:
    _skip_non_fake_local_docker()
    pipes: dict[str, tuple[io.BufferedReader, io.BufferedWriter]] = {}
    open_gate = threading.Event()
    intake_at: dict[str, float] = {}
    restarted_phase = [False]
    lane_agents: dict[str, str] = {}

    def close_pipes() -> None:
        for _, writer in pipes.values():
            if not writer.closed:
                writer.close()

    def stream_factory(agent_id: str) -> object:
        if restarted_phase[0]:
            if mode == "slow_open_log_stream" and agent_id == lane_agents["lane_1"]:
                open_gate.wait(timeout=3.0)
            return _FakeLogProc(io.BytesIO(b""), already_exited=True)
        r_fd, w_fd = os.pipe()
        reader = os.fdopen(r_fd, "rb", buffering=0)
        writer = os.fdopen(w_fd, "wb", buffering=0)
        pipes[agent_id] = (reader, writer)
        return _FakeLogProc(reader, on_terminate=lambda w=writer: (not w.closed) and w.close())

    runner = _FakeLocalDockerRunner(stream_factory)
    lab = _LocalDockerLab(
        tmp_path,
        runner,
        environ={telemetry.REPLAY_ROOT_ENV: str(_local_docker_replay_root)},
        lanes=2,
    )
    lab.silent.add((0, 1))
    lab.silent.add((1, 1))
    lab.enqueue(ids=2, runner="local-docker")

    try:
        lab.tick()
        lab.tick()
        lanes = lab.run.rows("SELECT lane_id, lane_no, agent_id FROM qa_lanes ORDER BY lane_no")
        assert len(lanes) == 2
        lane_1_id, _, lane_1_agent = lanes[0]
        lane_2_id, _, lane_2_agent = lanes[1]
        lane_agents["lane_1"] = str(lane_1_agent)
        lane_agents["lane_2"] = str(lane_2_agent)

        for lane_id in (str(lane_1_id), str(lane_2_id)):
            entry = lab.worker._telemetry[lane_id]
            _wait_until(lambda e=entry: e._ready.is_set() if hasattr(e, "_ready") else True)
        close_pipes()
        for lane_id in (str(lane_1_id), str(lane_2_id)):
            entry = lab.worker._telemetry[lane_id]
            assert entry._thread is not None
            entry._thread.join(timeout=2.0)

        if mode == "large_replay_scan":
            lane_1_dir = _local_docker_replay_root / "qa" / str(lane_1_id)
            lane_1_dir.mkdir(parents=True, exist_ok=True)
            stream_path = lane_1_dir / telemetry.REPLAY_LOG_NAME
            payload = "".join(
                f'{{"seq":{i},"ts":1700000000.0,"kind":"assistant","text":"x"}}\n'
                for i in range(1, 160_001)
            ).encode("utf-8")
            assert len(payload) < telemetry.MAX_LOG_BYTES
            stream_path.write_bytes(payload)

        restarted_phase[0] = True
        lab.silent.discard((1, 1))
        lab.worker = lab.new_worker()

        original_intake = lab.worker._intake
        tick_started = [0.0]

        def timed_intake(plan: RunPlan, row: LaneRow) -> dict | PendingBundle | None:
            if row.lane_id == str(lane_2_id) and row.lane_id not in intake_at:
                intake_at[row.lane_id] = time.monotonic() - tick_started[0]
                open_gate.set()
            return original_intake(plan, row)

        monkeypatch.setattr(lab.worker, "_intake", timed_intake)

        tick_started[0] = time.monotonic()
        lab.tick()
        tick_elapsed = time.monotonic() - tick_started[0]

        assert str(lane_2_id) in intake_at
        assert intake_at[str(lane_2_id)] < 0.25, f"lane 2 intake delayed by {intake_at[str(lane_2_id)]:.3f}s"
        assert tick_elapsed < 0.5, f"tick delayed by {tick_elapsed:.3f}s"

        lab.silent.discard((0, 1))
        lab.tick(2)
        assert lab.header()["result"] == "PASS"
    finally:
        open_gate.set()
        close_pipes()


@pytest.mark.parametrize("variant", ["stale_poll_during_feed", "stale_poll_same_clock_paused"])
def test_local_docker_telemetry_older_live_snapshot_does_not_overwrite_newer_activity(
    tmp_path: Path,
    _local_docker_replay_root: Path,
    monkeypatch: pytest.MonkeyPatch,
    variant: str,
) -> None:
    _skip_non_fake_local_docker()
    event_1 = {
        "type": "assistant",
        "message": {
            "id": "msg_race_1",
            "role": "assistant",
            "content": [{"type": "text", "text": "First activity"}],
            "usage": {"input_tokens": 1, "output_tokens": 1},
        },
    }
    event_2 = {
        "type": "assistant",
        "message": {
            "id": "msg_race_2",
            "role": "assistant",
            "content": [{"type": "tool_use", "id": "tu_r1", "name": "Read", "input": {"file_path": "/app/a.py"}}],
            "usage": {"input_tokens": 2, "output_tokens": 1},
        },
    }
    event_3 = {
        "type": "assistant",
        "message": {
            "id": "msg_race_3",
            "role": "assistant",
            "content": [{"type": "text", "text": "Third activity"}],
            "usage": {"input_tokens": 3, "output_tokens": 1},
        },
    }

    r_fd, w_fd = os.pipe()
    reader = os.fdopen(r_fd, "rb", buffering=0)
    writer = os.fdopen(w_fd, "wb", buffering=0)

    def close_writer() -> None:
        if not writer.closed:
            writer.close()

    runner = _FakeLocalDockerRunner(lambda agent_id: _FakeLogProc(reader, on_terminate=close_writer))
    lab = _LocalDockerLab(
        tmp_path,
        runner,
        environ={telemetry.REPLAY_ROOT_ENV: str(_local_docker_replay_root)},
    )
    lab.silent.add((0, 1))
    lab.enqueue(ids=1, runner="local-docker")

    pause_poll_write_tx = threading.Event()
    poll_write_tx_entered = threading.Event()
    release_poll_write_tx = threading.Event()
    pause_feed_event_3 = threading.Event()
    feed_event_3_entered = threading.Event()
    release_feed_event_3 = threading.Event()

    original_write_tx = telemetry.Session._write_tx
    original_feed = telemetry.Summary.feed

    def hooked_write_tx(self: telemetry.Session, *args: object, **kwargs: object) -> object:
        if not kwargs.get("finished") and not kwargs.get("event") and pause_poll_write_tx.is_set() and not poll_write_tx_entered.is_set():
            poll_write_tx_entered.set()
            release_poll_write_tx.wait(timeout=3.0)
        return original_write_tx(self, *args, **kwargs)

    def hooked_feed(self: telemetry.Summary, event: dict, now: float) -> None:
        msg = event.get("message")
        if (
            isinstance(msg, dict)
            and msg.get("id") == "msg_race_3"
            and pause_feed_event_3.is_set()
            and not feed_event_3_entered.is_set()
        ):
            feed_event_3_entered.set()
            release_feed_event_3.wait(timeout=3.0)
        original_feed(self, event, now)

    monkeypatch.setattr(telemetry.Session, "_write_tx", hooked_write_tx)
    monkeypatch.setattr(telemetry.Summary, "feed", hooked_feed)

    try:
        lab.tick()
        lane_id = lab.lane_id()
        writer.write(_claude_stream_lines(event_1))
        stream_path = _local_docker_replay_root / "qa" / lane_id / telemetry.REPLAY_LOG_NAME
        _wait_until(lambda: stream_path.exists() and "First activity" in stream_path.read_text(encoding="utf-8"))
        lab.tick()
        row_1 = lab.telemetry_row(lane_id)
        assert row_1 is not None
        assert row_1["events"] == 1

        entry = lab.worker._telemetry[lane_id]
        session = entry._session
        assert session is not None
        if variant == "stale_poll_same_clock_paused":
            frozen = float(row_1["updated_at"])
            session.clock = lambda: frozen

        pause_poll_write_tx.set()
        stale_poll = threading.Thread(target=session.flush, daemon=True)
        stale_poll.start()
        assert poll_write_tx_entered.wait(timeout=2.0)

        if variant == "stale_poll_during_feed":
            writer.write(_claude_stream_lines(event_2))
            _wait_until(
                lambda: (r := lab.telemetry_row(lane_id)) is not None and r["events"] == 2
            )
            row_2 = lab.telemetry_row(lane_id)
            assert row_2 is not None
            assert row_2["turns"] == 2
            assert row_2["tokens_in"] == 3
            assert json.loads(row_2["tool_calls"]) == {"Read": 1}
        else:
            session.set_paused(True)
            session.flush()
            _wait_until(
                lambda: (r := lab.telemetry_row(lane_id)) is not None and json.loads(r["attention"])["paused"] is True
            )

        pause_feed_event_3.set()
        writer.write(_claude_stream_lines(event_3))
        assert feed_event_3_entered.wait(timeout=2.0)

        release_poll_write_tx.set()
        stale_poll.join(timeout=2.0)
        assert not stale_poll.is_alive()

        after_stale = lab.telemetry_row(lane_id)
        assert after_stale is not None
        if variant == "stale_poll_during_feed":
            assert after_stale["events"] == 2
            assert after_stale["turns"] == 2
            assert after_stale["tokens_in"] == 3
            assert json.loads(after_stale["tool_calls"]) == {"Read": 1}
        else:
            assert json.loads(after_stale["attention"])["paused"] is True

        release_feed_event_3.set()
        _wait_until(lambda: "Third activity" in stream_path.read_text(encoding="utf-8"))
        lab.silent.discard((0, 1))
        lab.tick(2)
        assert lab.header()["result"] == "PASS"
    finally:
        release_poll_write_tx.set()
        release_feed_event_3.set()
        close_writer()


def test_local_docker_telemetry_healthy_adoption_preserves_prior_redaction_when_rotated(
    tmp_path: Path,
    _local_docker_replay_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _skip_non_fake_local_docker()
    monkeypatch.setattr(telemetry, "MAX_LOG_BYTES", 220)
    phrase_a = "alpha harbor phrase"
    phrase_b = "beta orchard phrase"
    events = [
        {
            "type": "assistant",
            "message": {
                "id": f"msg_rot_scrub_{index:02d}",
                "role": "assistant",
                "content": [{"type": "text", "text": f"step-{index:02d} {phrase_a}"}],
            },
        }
        for index in range(6)
    ]
    post_restart = {
        "type": "assistant",
        "message": {
            "id": "msg_rot_scrub_post",
            "role": "assistant",
            "content": [{"type": "text", "text": f"post-restart {phrase_b}"}],
        },
    }

    r_fd, w_fd = os.pipe()
    reader = os.fdopen(r_fd, "rb", buffering=0)
    writer = os.fdopen(w_fd, "wb", buffering=0)
    calls = 0

    def close_writer() -> None:
        if not writer.closed:
            writer.close()

    def stream_factory(agent_id: str) -> object:
        nonlocal calls
        calls += 1
        if calls == 1:
            return _FakeLogProc(reader, on_terminate=close_writer)
        return _FakeLogProc(io.BytesIO(_claude_stream_lines(*events, post_restart)), already_exited=True)

    runner = _FakeLocalDockerRunner(stream_factory)
    lab = _LocalDockerLab(
        tmp_path,
        runner,
        environ={
            telemetry.REPLAY_ROOT_ENV: str(_local_docker_replay_root),
            "QA_SYNTHETIC_TOKEN": phrase_a,
        },
    )
    lab.silent.add((0, 1))
    lab.enqueue(ids=1, runner="local-docker")

    try:
        lab.tick()
        lane_id = lab.lane_id()
        writer.write(_claude_stream_lines(*events))
        stream_path = _local_docker_replay_root / "qa" / lane_id / telemetry.REPLAY_LOG_NAME
        rotated_path = stream_path.with_name(stream_path.name + ".1")
        _wait_until(
            lambda: rotated_path.exists() and "step-05" in _rotating_log_text(stream_path)
        )
        lab.tick()
        before_combined = _rotating_log_text(rotated_path) + _rotating_log_text(stream_path)
        assert phrase_a not in before_combined

        first_entry = lab.worker._telemetry[lane_id]
        close_writer()
        assert first_entry._thread is not None
        first_entry._thread.join(timeout=2.0)

        lab._worker_environ["QA_SYNTHETIC_TOKEN"] = phrase_b
        lab.worker = lab.new_worker()
        lab.tick()
        adopted = lab.worker._telemetry[lane_id]
        assert adopted._thread is not None
        adopted._thread.join(timeout=2.0)
        lab.tick()

        lab.silent.discard((0, 1))
        lab.tick(2)
        assert lab.header()["result"] == "PASS"

        after_combined = _rotating_log_text(rotated_path) + _rotating_log_text(stream_path)
        assert phrase_a not in after_combined
        assert phrase_b not in after_combined
        assert "post-restart" in after_combined
        final_row = lab.telemetry_row(lane_id)
        assert final_row is not None
        assert final_row["events"] == len(events) + 1
    finally:
        close_writer()


def test_local_docker_telemetry_healthy_adoption_preserves_prior_redaction_across_multiple_restarts(
    tmp_path: Path,
    _local_docker_replay_root: Path,
) -> None:
    _skip_non_fake_local_docker()
    phrase_a = "first harbor phrase"
    phrase_b = "second orchard phrase"
    phrase_c = "third meadow phrase"
    event_1 = {
        "type": "assistant",
        "message": {
            "id": "msg_multi_1",
            "role": "assistant",
            "content": [{"type": "text", "text": f"first action {phrase_a}"}],
        },
    }
    event_2 = {
        "type": "assistant",
        "message": {
            "id": "msg_multi_2",
            "role": "assistant",
            "content": [{"type": "text", "text": f"second action {phrase_b}"}],
        },
    }
    event_3 = {
        "type": "assistant",
        "message": {
            "id": "msg_multi_3",
            "role": "assistant",
            "content": [{"type": "text", "text": f"third action {phrase_c}"}],
        },
    }

    r_fd, w_fd = os.pipe()
    reader = os.fdopen(r_fd, "rb", buffering=0)
    writer = os.fdopen(w_fd, "wb", buffering=0)
    calls = 0

    def close_writer() -> None:
        if not writer.closed:
            writer.close()

    def stream_factory(agent_id: str) -> object:
        nonlocal calls
        calls += 1
        if calls == 1:
            return _FakeLogProc(reader, on_terminate=close_writer)
        if calls == 2:
            return _FakeLogProc(io.BytesIO(_claude_stream_lines(event_1, event_2)), already_exited=True)
        return _FakeLogProc(io.BytesIO(_claude_stream_lines(event_1, event_2, event_3)), already_exited=True)

    runner = _FakeLocalDockerRunner(stream_factory)
    lab = _LocalDockerLab(
        tmp_path,
        runner,
        environ={
            telemetry.REPLAY_ROOT_ENV: str(_local_docker_replay_root),
            "QA_SYNTHETIC_TOKEN": phrase_a,
        },
    )
    lab.silent.add((0, 1))
    lab.enqueue(ids=1, runner="local-docker")

    try:
        lab.tick()
        lane_id = lab.lane_id()
        writer.write(_claude_stream_lines(event_1))
        stream_path = _local_docker_replay_root / "qa" / lane_id / telemetry.REPLAY_LOG_NAME
        _wait_until(lambda: stream_path.exists() and "first action" in stream_path.read_text(encoding="utf-8"))
        lab.tick()
        first_entry = lab.worker._telemetry[lane_id]
        close_writer()
        assert first_entry._thread is not None
        first_entry._thread.join(timeout=2.0)

        lab._worker_environ["QA_SYNTHETIC_TOKEN"] = phrase_b
        lab.worker = lab.new_worker()
        lab.tick()
        second_entry = lab.worker._telemetry[lane_id]
        assert second_entry._thread is not None
        second_entry._thread.join(timeout=2.0)
        lab.tick()

        lab._worker_environ["QA_SYNTHETIC_TOKEN"] = phrase_c
        lab.worker = lab.new_worker()
        lab.tick()
        third_entry = lab.worker._telemetry[lane_id]
        assert third_entry._thread is not None
        third_entry._thread.join(timeout=2.0)
        lab.tick()

        lab.silent.discard((0, 1))
        lab.tick(2)
        assert lab.header()["result"] == "PASS"

        replay_text = stream_path.read_text(encoding="utf-8")
        assert len(replay_text.splitlines()) == 3
        assert phrase_a not in replay_text
        assert phrase_b not in replay_text
        assert phrase_c not in replay_text
        assert "first action" in replay_text
        assert "second action" in replay_text
        assert "third action" in replay_text
    finally:
        close_writer()


@pytest.mark.parametrize(
    "case",
    [
        "contiguous_resume",
        "contiguous_resume_append",
        "non_contiguous_resume",
        "non_contiguous_resume_append",
        "rotated_only_resume",
        "missing_trailing_newline",
    ],
)
def test_local_docker_telemetry_event_log_cutover_preserves_redacted_prefix_across_all_paths(
    tmp_path: Path,
    case: str,
) -> None:
    _skip_non_fake_local_docker()
    phrase = "synthetic-previously-hidden-phrase-999"
    stream_path = tmp_path / "qa" / "lane-1" / telemetry.REPLAY_LOG_NAME
    rotated_path = stream_path.with_name(stream_path.name + ".1")
    stream_path.parent.mkdir(parents=True, exist_ok=True)

    prior_rec_1 = json.dumps({"seq": 1, "ts": 10.0, "kind": "assistant", "text": "seen [redacted-env]"}) + "\n"
    prior_rec_2 = json.dumps({"seq": 2, "ts": 11.0, "kind": "tool_end", "status": "ok"}) + "\n"
    prior_rec_3 = json.dumps({"seq": 3, "ts": 12.0, "kind": "assistant", "text": "after gap [redacted-env]"}) + "\n"

    if case == "contiguous_resume":
        stream_path.write_text(prior_rec_1, encoding="utf-8")
        writes = [
            json.dumps({"seq": 1, "ts": 20.0, "kind": "assistant", "text": f"seen {phrase}"}).encode() + b"\n",
            json.dumps({"seq": 2, "ts": 21.0, "kind": "assistant", "text": "new action"}).encode() + b"\n",
        ]
        expected_seqs = [1, 2]
    elif case == "contiguous_resume_append":
        stream_path.write_text(prior_rec_1 + prior_rec_2, encoding="utf-8")
        writes = [
            json.dumps({"seq": 1, "ts": 20.0, "kind": "assistant", "text": f"seen {phrase}"}).encode() + b"\n",
            json.dumps({"seq": 2, "ts": 21.0, "kind": "tool_end", "status": "error"}).encode() + b"\n",
            json.dumps({"seq": 3, "ts": 22.0, "kind": "assistant", "text": "new action"}).encode() + b"\n",
        ]
        expected_seqs = [1, 2, 3]
    elif case == "non_contiguous_resume":
        stream_path.write_text(prior_rec_1 + prior_rec_3, encoding="utf-8")
        writes = [
            json.dumps({"seq": 1, "ts": 20.0, "kind": "assistant", "text": f"seen {phrase}"}).encode() + b"\n",
            json.dumps({"seq": 3, "ts": 21.0, "kind": "assistant", "text": f"after gap {phrase}"}).encode() + b"\n",
            json.dumps({"seq": 4, "ts": 22.0, "kind": "assistant", "text": "new action"}).encode() + b"\n",
        ]
        expected_seqs = [1, 3, 4]
    elif case == "non_contiguous_resume_append":
        stream_path.write_text(prior_rec_1 + prior_rec_3, encoding="utf-8")
        writes = [
            json.dumps({"seq": 1, "ts": 20.0, "kind": "assistant", "text": f"seen {phrase}"}).encode() + b"\n",
            json.dumps({"seq": 2, "ts": 21.0, "kind": "assistant", "text": "middle"}).encode() + b"\n",
            json.dumps({"seq": 4, "ts": 22.0, "kind": "assistant", "text": "new action"}).encode() + b"\n",
        ]
        expected_seqs = [1, 3, 4]
    elif case == "rotated_only_resume":
        rotated_path.write_text(prior_rec_1, encoding="utf-8")
        stream_path.write_text("", encoding="utf-8")
        writes = [
            json.dumps({"seq": 1, "ts": 20.0, "kind": "assistant", "text": f"seen {phrase}"}).encode() + b"\n",
            json.dumps({"seq": 2, "ts": 21.0, "kind": "assistant", "text": "new action"}).encode() + b"\n",
        ]
        expected_seqs = [1, 2]
    else:
        stream_path.write_text(prior_rec_1.rstrip("\n"), encoding="utf-8")
        writes = [
            json.dumps({"seq": 1, "ts": 20.0, "kind": "assistant", "text": f"seen {phrase}"}).encode() + b"\n",
            json.dumps({"seq": 2, "ts": 21.0, "kind": "assistant", "text": "new action"}).encode() + b"\n",
        ]
        expected_seqs = [1, 2]

    logs: list[str] = []
    event_log = telemetry.EventLog(stream_path, log=logs.append, records=True, defer_truncate=True)
    try:
        for payload in writes:
            assert event_log.write(payload)
        assert not event_log.pending_reset
    finally:
        event_log.close()

    combined = (
        (rotated_path.read_text(encoding="utf-8") if rotated_path.exists() else "")
        + stream_path.read_text(encoding="utf-8")
    )
    assert phrase not in combined
    records = [json.loads(line) for line in combined.splitlines()]
    assert [rec["seq"] for rec in records] == expected_seqs
    assert records[-1]["text"] == "new action"
    assert not logs


@pytest.mark.parametrize("with_post_restart_updates", [True, False])
def test_local_docker_telemetry_healthy_adoption_preserves_plan_subagent_and_live_column_redaction(
    tmp_path: Path,
    _local_docker_replay_root: Path,
    with_post_restart_updates: bool,
) -> None:
    _skip_non_fake_local_docker()
    secret_a = "alpha harbor phrase"
    secret_b = "beta orchard phrase"
    event_1 = {
        "type": "assistant",
        "message": {
            "id": "msg_live_scrub_1",
            "role": "assistant",
            "content": [
                {
                    "type": "tool_use",
                    "id": "tu_todo_1",
                    "name": "TodoWrite",
                    "input": {
                        "todos": [
                            {
                                "content": f"rotate key {secret_a} and check {secret_b}",
                                "activeForm": f"rotating {secret_a}",
                                "status": "in_progress",
                            }
                        ]
                    },
                }
            ],
            "usage": {"input_tokens": 50, "output_tokens": 10},
        },
    }
    event_2 = {
        "type": "assistant",
        "message": {
            "id": "msg_live_scrub_2",
            "role": "assistant",
            "content": [
                {
                    "type": "tool_use",
                    "id": "tu_task_1",
                    "name": "Task",
                    "input": {
                        "subagent_type": f"agent {secret_a}",
                        "description": f"probe {secret_a}",
                    },
                }
            ],
            "usage": {"input_tokens": 40, "output_tokens": 8},
        },
    }
    event_3 = {
        "type": "assistant",
        "message": {
            "id": "msg_live_scrub_3",
            "role": "assistant",
            "content": [
                {
                    "type": "tool_use",
                    "id": "tu_todo_2",
                    "name": "TodoWrite",
                    "input": {
                        "todos": [
                            {
                                "content": f"rotate key {secret_a} and check {secret_b}",
                                "activeForm": f"rotating {secret_a}",
                                "status": "completed",
                            },
                            {
                                "content": f"verify {secret_b}",
                                "activeForm": f"verifying {secret_b}",
                                "status": "in_progress",
                            },
                        ]
                    },
                }
            ],
            "usage": {"input_tokens": 30, "output_tokens": 6},
        },
    }
    event_4 = {
        "type": "assistant",
        "message": {
            "id": "msg_live_scrub_4",
            "role": "assistant",
            "content": [
                {
                    "type": "tool_use",
                    "id": "tu_task_2",
                    "name": "Task",
                    "input": {
                        "subagent_type": "explorer",
                        "description": f"check {secret_b}",
                    },
                }
            ],
            "usage": {"input_tokens": 20, "output_tokens": 4},
        },
    }

    r_fd, w_fd = os.pipe()
    reader = os.fdopen(r_fd, "rb", buffering=0)
    writer = os.fdopen(w_fd, "wb", buffering=0)
    calls = 0

    def close_writer() -> None:
        if not writer.closed:
            writer.close()

    def stream_factory(agent_id: str) -> object:
        nonlocal calls
        calls += 1
        if calls == 1:
            return _FakeLogProc(reader, on_terminate=close_writer)
        replayed = (event_1, event_2, event_3, event_4) if with_post_restart_updates else (event_1, event_2)
        return _FakeLogProc(io.BytesIO(_claude_stream_lines(*replayed)), already_exited=True)

    runner = _FakeLocalDockerRunner(stream_factory)
    lab = _LocalDockerLab(
        tmp_path,
        runner,
        environ={
            telemetry.REPLAY_ROOT_ENV: str(_local_docker_replay_root),
            "QA_SYNTHETIC_TOKEN": secret_a,
        },
    )
    lab.silent.add((0, 1))
    lab.enqueue(ids=1, runner="local-docker")

    try:
        lab.tick()
        lane_id = lab.lane_id()
        writer.write(_claude_stream_lines(event_1, event_2))
        stream_path = _local_docker_replay_root / "qa" / lane_id / telemetry.REPLAY_LOG_NAME
        _wait_until(lambda: stream_path.exists() and len(stream_path.read_text(encoding="utf-8").splitlines()) == 4)
        lab.tick()
        before_row = lab.telemetry_row(lane_id)
        assert before_row is not None
        assert before_row["events"] == 2
        prior_text = stream_path.read_text(encoding="utf-8")
        assert secret_a not in prior_text
        assert secret_a not in (before_row["plan"] or "")
        assert secret_a not in (before_row["current_task"] or "")
        assert secret_a not in (before_row["live_activity"] or "")
        assert secret_a not in (before_row["subagents"] or "")

        first_entry = lab.worker._telemetry[lane_id]
        close_writer()
        assert first_entry._thread is not None
        first_entry._thread.join(timeout=2.0)

        lab._worker_environ["QA_SYNTHETIC_TOKEN"] = secret_b
        lab.worker = lab.new_worker()
        lab.tick()
        adopted = lab.worker._telemetry[lane_id]
        assert adopted._thread is not None
        adopted._thread.join(timeout=2.0)
        lab.tick()

        replay_text = stream_path.read_text(encoding="utf-8")
        replay_lines = replay_text.splitlines()
        prior_lines = prior_text.splitlines()
        assert replay_lines[:4] == prior_lines
        assert secret_a not in replay_text

        adopted_row = lab.telemetry_row(lane_id)
        assert adopted_row is not None
        for col in ("plan", "current_task", "last_finished", "subagents", "live_activity"):
            val = adopted_row[col] or ""
            assert secret_a not in val, f"{col} leaked secret_a: {val!r}"
            assert secret_b not in val, f"{col} leaked secret_b: {val!r}"

        if with_post_restart_updates:
            assert len(replay_lines) == 8
            plan_rec = json.loads(replay_lines[5])
            assert plan_rec["kind"] == "plan"
            assert plan_rec["plan"] == [
                {"text": "rotate key [redacted-env] and check [redacted-env]", "status": "done"},
                {"text": "verify [redacted-env]", "status": "in_progress"},
            ]
            sub_rec = json.loads(replay_lines[7])
            assert sub_rec["kind"] == "subagent"
            assert [item["kind"] for item in sub_rec["subagents"]] == ["agent [redacted-env]", "explorer"]
            assert [item["description"] for item in sub_rec["subagents"]] == [
                "probe [redacted-env]",
                "check [redacted-env]",
            ]
            assert adopted_row["last_finished"] == "rotate key [redacted-env] and check [redacted-env]"
            assert adopted_row["current_task"] == "verifying [redacted-env]"
        else:
            assert len(replay_lines) == 4
            assert json.loads(adopted_row["plan"]) == [
                {"text": "rotate key [redacted-env] and check [redacted-env]", "status": "in_progress"}
            ]
            assert adopted_row["current_task"] == "rotating [redacted-env]"
            assert adopted_row["live_activity"] == "rotating [redacted-env]"

        lab.silent.discard((0, 1))
        lab.tick(2)
        assert lab.header()["result"] == "PASS"
        final_row = lab.telemetry_row(lane_id)
        assert final_row is not None
        assert final_row["finished_at"] is not None
        for col in ("plan", "current_task", "last_finished", "subagents", "live_activity"):
            val = final_row[col] or ""
            assert secret_a not in val, f"final {col} leaked secret_a: {val!r}"
            assert secret_b not in val, f"final {col} leaked secret_b: {val!r}"
    finally:
        close_writer()


def test_local_docker_telemetry_healthy_adoption_preserves_active_form_tool_name_and_task_lifecycle_redaction(
    tmp_path: Path,
    _local_docker_replay_root: Path,
) -> None:
    _skip_non_fake_local_docker()
    secret_a = "cobalt harbor phrase"
    secret_b = "amber orchard phrase"
    event_1 = {
        "type": "assistant",
        "message": {
            "id": "msg_edge_1",
            "role": "assistant",
            "content": [
                {
                    "type": "tool_use",
                    "id": "tu_custom_1",
                    "name": f"mcp_{secret_a}",
                    "input": {},
                },
                {
                    "type": "tool_use",
                    "id": "tu_tc_1",
                    "name": "TaskCreate",
                    "input": {
                        "subject": "plain subject",
                        "activeForm": f"active only {secret_a}",
                    },
                },
            ],
        },
    }
    event_2 = {
        "type": "user",
        "message": {
            "role": "user",
            "content": [
                {"type": "tool_result", "tool_use_id": "tu_tc_1", "content": "Task #1 created successfully"},
            ],
        },
    }
    event_3 = {
        "type": "assistant",
        "message": {
            "id": "msg_edge_3",
            "role": "assistant",
            "content": [
                {
                    "type": "tool_use",
                    "id": "tu_tu_1",
                    "name": "TaskUpdate",
                    "input": {"taskId": "1", "status": "in_progress"},
                }
            ],
        },
    }
    event_4 = {
        "type": "user",
        "message": {
            "role": "user",
            "content": [
                {"type": "tool_result", "tool_use_id": "tu_custom_1", "content": "ok"},
            ],
        },
    }

    r_fd, w_fd = os.pipe()
    reader = os.fdopen(r_fd, "rb", buffering=0)
    writer = os.fdopen(w_fd, "wb", buffering=0)
    calls = 0

    def close_writer() -> None:
        if not writer.closed:
            writer.close()

    def stream_factory(agent_id: str) -> object:
        nonlocal calls
        calls += 1
        if calls == 1:
            return _FakeLogProc(reader, on_terminate=close_writer)
        return _FakeLogProc(io.BytesIO(_claude_stream_lines(event_1, event_2, event_3, event_4)), already_exited=True)

    runner = _FakeLocalDockerRunner(stream_factory)
    lab = _LocalDockerLab(
        tmp_path,
        runner,
        environ={
            telemetry.REPLAY_ROOT_ENV: str(_local_docker_replay_root),
            "QA_SYNTHETIC_TOKEN": secret_a,
        },
    )
    lab.silent.add((0, 1))
    lab.enqueue(ids=1, runner="local-docker")

    try:
        lab.tick()
        lane_id = lab.lane_id()
        writer.write(_claude_stream_lines(event_1, event_2, event_3))
        stream_path = _local_docker_replay_root / "qa" / lane_id / telemetry.REPLAY_LOG_NAME
        _wait_until(lambda: stream_path.exists() and len(stream_path.read_text(encoding="utf-8").splitlines()) >= 5)
        lab.tick()
        before_row = lab.telemetry_row(lane_id)
        assert before_row is not None
        assert before_row["events"] == 3
        assert before_row["current_task"] == "active only [redacted-env]"
        assert secret_a not in (before_row["tool_calls"] or "")
        assert secret_a not in (before_row["steps"] or "")

        first_entry = lab.worker._telemetry[lane_id]
        close_writer()
        assert first_entry._thread is not None
        first_entry._thread.join(timeout=2.0)

        lab._worker_environ["QA_SYNTHETIC_TOKEN"] = secret_b
        lab.worker = lab.new_worker()
        lab.tick()
        adopted = lab.worker._telemetry[lane_id]
        assert adopted._thread is not None
        adopted._thread.join(timeout=2.0)
        lab.tick()

        replay_text = stream_path.read_text(encoding="utf-8")
        assert secret_a not in replay_text
        adopted_row = lab.telemetry_row(lane_id)
        assert adopted_row is not None
        assert adopted_row["current_task"] == "active only [redacted-env]"
        assert adopted_row["live_activity"] == "active only [redacted-env]"
        assert secret_a not in (adopted_row["tool_calls"] or "")
        assert secret_a not in (adopted_row["steps"] or "")

        lab.silent.discard((0, 1))
        lab.tick(2)
        assert lab.header()["result"] == "PASS"
    finally:
        close_writer()


def test_local_docker_telemetry_healthy_adoption_preserves_live_redaction_across_multiple_restarts_and_whole_values(
    tmp_path: Path,
    _local_docker_replay_root: Path,
) -> None:
    _skip_non_fake_local_docker()
    secret_a = "first harbor phrase"
    secret_b = "second orchard phrase"
    secret_c = "third meadow phrase"
    event_1 = {
        "type": "assistant",
        "message": {
            "id": "msg_mlive_1",
            "role": "assistant",
            "content": [
                {
                    "type": "tool_use",
                    "id": "tu_ml_1",
                    "name": "TodoWrite",
                    "input": {
                        "todos": [
                            {"content": secret_a, "activeForm": f"doing {secret_a}", "status": "in_progress"},
                        ]
                    },
                },
                {
                    "type": "tool_use",
                    "id": "tu_ms_1",
                    "name": "Task",
                    "input": {"subagent_type": "explorer", "description": secret_a},
                },
            ],
        },
    }
    event_2 = {
        "type": "assistant",
        "message": {
            "id": "msg_mlive_2",
            "role": "assistant",
            "content": [
                {
                    "type": "tool_use",
                    "id": "tu_ml_2",
                    "name": "TodoWrite",
                    "input": {
                        "todos": [
                            {"content": secret_a, "status": "completed"},
                            {"content": f"step {secret_b}", "activeForm": f"running {secret_b}", "status": "in_progress"},
                        ]
                    },
                },
                {
                    "type": "tool_use",
                    "id": "tu_ms_2",
                    "name": "Task",
                    "input": {"subagent_type": "explorer", "description": f"scan {secret_b}"},
                },
            ],
        },
    }
    event_3 = {
        "type": "assistant",
        "message": {
            "id": "msg_mlive_3",
            "role": "assistant",
            "content": [
                {
                    "type": "tool_use",
                    "id": "tu_ml_3",
                    "name": "TodoWrite",
                    "input": {
                        "todos": [
                            {"content": secret_a, "status": "completed"},
                            {"content": f"step {secret_b}", "status": "completed"},
                            {"content": f"finish {secret_c}", "activeForm": f"finishing {secret_c}", "status": "in_progress"},
                        ]
                    },
                },
                {
                    "type": "tool_use",
                    "id": "tu_ms_3",
                    "name": "Task",
                    "input": {"subagent_type": "explorer", "description": f"audit {secret_c}"},
                },
            ],
        },
    }

    r_fd, w_fd = os.pipe()
    reader = os.fdopen(r_fd, "rb", buffering=0)
    writer = os.fdopen(w_fd, "wb", buffering=0)
    calls = 0

    def close_writer() -> None:
        if not writer.closed:
            writer.close()

    def stream_factory(agent_id: str) -> object:
        nonlocal calls
        calls += 1
        if calls == 1:
            return _FakeLogProc(reader, on_terminate=close_writer)
        if calls == 2:
            return _FakeLogProc(io.BytesIO(_claude_stream_lines(event_1, event_2)), already_exited=True)
        return _FakeLogProc(io.BytesIO(_claude_stream_lines(event_1, event_2, event_3)), already_exited=True)

    runner = _FakeLocalDockerRunner(stream_factory)
    lab = _LocalDockerLab(
        tmp_path,
        runner,
        environ={
            telemetry.REPLAY_ROOT_ENV: str(_local_docker_replay_root),
            "QA_SYNTHETIC_TOKEN": secret_a,
        },
    )
    lab.silent.add((0, 1))
    lab.enqueue(ids=1, runner="local-docker")

    try:
        lab.tick()
        lane_id = lab.lane_id()
        writer.write(_claude_stream_lines(event_1))
        stream_path = _local_docker_replay_root / "qa" / lane_id / telemetry.REPLAY_LOG_NAME
        _wait_until(lambda: stream_path.exists() and len(stream_path.read_text(encoding="utf-8").splitlines()) == 4)
        lab.tick()
        first_entry = lab.worker._telemetry[lane_id]
        close_writer()
        assert first_entry._thread is not None
        first_entry._thread.join(timeout=2.0)

        lab._worker_environ["QA_SYNTHETIC_TOKEN"] = secret_b
        lab.worker = lab.new_worker()
        lab.tick()
        second_entry = lab.worker._telemetry[lane_id]
        assert second_entry._thread is not None
        second_entry._thread.join(timeout=2.0)
        lab.tick()

        lab._worker_environ["QA_SYNTHETIC_TOKEN"] = secret_c
        lab.worker = lab.new_worker()
        lab.tick()
        third_entry = lab.worker._telemetry[lane_id]
        assert third_entry._thread is not None
        third_entry._thread.join(timeout=2.0)
        lab.tick()

        lab.silent.discard((0, 1))
        lab.tick(2)
        assert lab.header()["result"] == "PASS"

        replay_text = stream_path.read_text(encoding="utf-8")
        final_row = lab.telemetry_row(lane_id)
        assert final_row is not None
        for secret in (secret_a, secret_b, secret_c):
            assert secret not in replay_text
            for col in ("plan", "current_task", "last_finished", "subagents", "live_activity"):
                assert secret not in (final_row[col] or "")
        assert json.loads(final_row["plan"]) == [
            {"text": "[redacted-env]", "status": "done"},
            {"text": "step [redacted-env]", "status": "done"},
            {"text": "finish [redacted-env]", "status": "in_progress"},
        ]
        assert final_row["last_finished"] == "step [redacted-env]"
        assert final_row["current_task"] == "finishing [redacted-env]"
    finally:
        close_writer()


def test_local_docker_telemetry_healthy_adoption_preserves_plan_and_subagent_redaction_when_rotated(
    tmp_path: Path,
    _local_docker_replay_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _skip_non_fake_local_docker()
    monkeypatch.setattr(telemetry, "MAX_LOG_BYTES", 450)
    secret_a = "rotated harbor phrase"
    secret_b = "rotated orchard phrase"
    event_1 = {
        "type": "assistant",
        "message": {
            "id": "msg_rot_live_1",
            "role": "assistant",
            "content": [
                {
                    "type": "tool_use",
                    "id": "tu_rot_todo_1",
                    "name": "TodoWrite",
                    "input": {
                        "todos": [
                            {
                                "content": f"rotate key {secret_a}",
                                "activeForm": f"rotating {secret_a}",
                                "status": "in_progress",
                            }
                        ]
                    },
                }
            ],
        },
    }
    event_2 = {
        "type": "assistant",
        "message": {
            "id": "msg_rot_live_2",
            "role": "assistant",
            "content": [
                {
                    "type": "tool_use",
                    "id": "tu_rot_task_1",
                    "name": "Task",
                    "input": {
                        "subagent_type": f"agent {secret_a}",
                        "description": f"probe {secret_a}",
                    },
                }
            ],
        },
    }
    event_3 = {
        "type": "assistant",
        "message": {
            "id": "msg_rot_live_3",
            "role": "assistant",
            "content": [
                {
                    "type": "tool_use",
                    "id": "tu_rot_todo_2",
                    "name": "TodoWrite",
                    "input": {
                        "todos": [
                            {
                                "content": f"rotate key {secret_a}",
                                "activeForm": f"rotating {secret_a}",
                                "status": "completed",
                            },
                            {
                                "content": f"verify {secret_b}",
                                "activeForm": f"verifying {secret_b}",
                                "status": "in_progress",
                            },
                        ]
                    },
                }
            ],
        },
    }
    event_4 = {
        "type": "assistant",
        "message": {
            "id": "msg_rot_live_4",
            "role": "assistant",
            "content": [
                {
                    "type": "tool_use",
                    "id": "tu_rot_task_2",
                    "name": "Task",
                    "input": {
                        "subagent_type": "explorer",
                        "description": f"check {secret_b}",
                    },
                }
            ],
        },
    }

    r_fd, w_fd = os.pipe()
    reader = os.fdopen(r_fd, "rb", buffering=0)
    writer = os.fdopen(w_fd, "wb", buffering=0)
    calls = 0

    def close_writer() -> None:
        if not writer.closed:
            writer.close()

    def stream_factory(agent_id: str) -> object:
        nonlocal calls
        calls += 1
        if calls == 1:
            return _FakeLogProc(reader, on_terminate=close_writer)
        return _FakeLogProc(io.BytesIO(_claude_stream_lines(event_1, event_2, event_3, event_4)), already_exited=True)

    runner = _FakeLocalDockerRunner(stream_factory)
    lab = _LocalDockerLab(
        tmp_path,
        runner,
        environ={
            telemetry.REPLAY_ROOT_ENV: str(_local_docker_replay_root),
            "QA_SYNTHETIC_TOKEN": secret_a,
        },
    )
    lab.silent.add((0, 1))
    lab.enqueue(ids=1, runner="local-docker")

    try:
        lab.tick()
        lane_id = lab.lane_id()
        writer.write(_claude_stream_lines(event_1, event_2))
        stream_path = _local_docker_replay_root / "qa" / lane_id / telemetry.REPLAY_LOG_NAME
        rotated_path = stream_path.with_name(stream_path.name + ".1")
        _wait_until(
            lambda: rotated_path.exists() and '"kind": "subagent"' in _rotating_log_text(stream_path)
        )
        lab.tick()
        assert '"kind": "plan"' in rotated_path.read_text(encoding="utf-8")
        assert secret_a not in (rotated_path.read_text(encoding="utf-8") + stream_path.read_text(encoding="utf-8"))

        first_entry = lab.worker._telemetry[lane_id]
        close_writer()
        assert first_entry._thread is not None
        first_entry._thread.join(timeout=2.0)

        lab._worker_environ["QA_SYNTHETIC_TOKEN"] = secret_b
        lab.worker = lab.new_worker()
        lab.tick()
        adopted = lab.worker._telemetry[lane_id]
        assert adopted._thread is not None
        adopted._thread.join(timeout=2.0)
        lab.tick()

        lab.silent.discard((0, 1))
        lab.tick(2)
        assert lab.header()["result"] == "PASS"

        combined = (
            (rotated_path.read_text(encoding="utf-8") if rotated_path.exists() else "")
            + stream_path.read_text(encoding="utf-8")
        )
        assert secret_a not in combined
        assert secret_b not in combined
        assert "verify [redacted-env]" in combined
        assert "check [redacted-env]" in combined
        final_row = lab.telemetry_row(lane_id)
        assert final_row is not None
        assert final_row["events"] == 4
        for col in ("plan", "current_task", "last_finished", "subagents", "live_activity"):
            val = final_row[col] or ""
            assert secret_a not in val, f"{col} leaked secret_a: {val!r}"
            assert secret_b not in val, f"{col} leaked secret_b: {val!r}"
        assert final_row["last_finished"] == "rotate key [redacted-env]"
        assert final_row["current_task"] == "verifying [redacted-env]"
    finally:
        close_writer()


def test_local_docker_telemetry_healthy_adoption_db_behind_replay_and_non_adoption_truncates(
    tmp_path: Path,
    _local_docker_replay_root: Path,
) -> None:
    _skip_non_fake_local_docker()
    secret_a1 = "quartz harbor phrase"
    secret_a2 = "basalt canyon phrase"
    secret_b = "cedar orchard phrase"
    event_1 = {
        "type": "assistant",
        "message": {
            "id": "msg_behind_1",
            "role": "assistant",
            "content": [
                {
                    "type": "tool_use",
                    "id": "tu_behind_todo_1",
                    "name": "TodoWrite",
                    "input": {
                        "todos": [
                            {
                                "content": "plain task",
                                "activeForm": f"working {secret_a1}",
                                "status": "in_progress",
                            }
                        ]
                    },
                }
            ],
        },
    }
    event_2 = {
        "type": "assistant",
        "message": {
            "id": "msg_behind_2",
            "role": "assistant",
            "content": [
                {
                    "type": "tool_use",
                    "id": "tu_behind_task_1",
                    "name": "Task",
                    "input": {
                        "subagent_type": "explorer",
                        "description": f"inspect {secret_a2}",
                    },
                }
            ],
        },
    }
    event_3 = {
        "type": "assistant",
        "message": {
            "id": "msg_behind_3",
            "role": "assistant",
            "content": [
                {
                    "type": "tool_use",
                    "id": "tu_behind_task_2",
                    "name": "Task",
                    "input": {
                        "subagent_type": "explorer",
                        "description": f"follow {secret_b}",
                    },
                }
            ],
        },
    }

    r_fd, w_fd = os.pipe()
    reader = os.fdopen(r_fd, "rb", buffering=0)
    writer = os.fdopen(w_fd, "wb", buffering=0)
    calls = 0

    def close_writer() -> None:
        if not writer.closed:
            writer.close()

    def stream_factory(agent_id: str) -> object:
        nonlocal calls
        calls += 1
        if calls == 1:
            return _FakeLogProc(reader, on_terminate=close_writer)
        return _FakeLogProc(io.BytesIO(_claude_stream_lines(event_1, event_2, event_3)), already_exited=True)

    runner = _FakeLocalDockerRunner(stream_factory)
    lab = _LocalDockerLab(
        tmp_path,
        runner,
        environ={
            telemetry.REPLAY_ROOT_ENV: str(_local_docker_replay_root),
            "QA_SYNTHETIC_TOKEN_1": secret_a1,
            "QA_SYNTHETIC_TOKEN_2": secret_a2,
        },
    )
    lab.silent.add((0, 1))
    lab.enqueue(ids=1, runner="local-docker")

    try:
        lab.tick()
        lane_id = lab.lane_id()
        writer.write(_claude_stream_lines(event_1))
        stream_path = _local_docker_replay_root / "qa" / lane_id / telemetry.REPLAY_LOG_NAME
        _wait_until(lambda: stream_path.exists() and len(stream_path.read_text(encoding="utf-8").splitlines()) == 2)
        lab.tick()
        before_row = lab.telemetry_row(lane_id)
        assert before_row is not None
        assert before_row["events"] == 1
        assert before_row["current_task"] == "working [redacted-env]"
        assert secret_a1 not in stream_path.read_text(encoding="utf-8")

        writer.write(_claude_stream_lines(event_2))
        _wait_until(lambda: len(stream_path.read_text(encoding="utf-8").splitlines()) == 4)
        first_entry = lab.worker._telemetry[lane_id]
        close_writer()
        assert first_entry._thread is not None
        first_entry._thread.join(timeout=2.0)

        db_before_restart = lab.telemetry_row(lane_id)
        assert db_before_restart is not None
        assert db_before_restart["events"] == 1

        lab._worker_environ.pop("QA_SYNTHETIC_TOKEN_1", None)
        lab._worker_environ.pop("QA_SYNTHETIC_TOKEN_2", None)
        lab._worker_environ["QA_SYNTHETIC_TOKEN"] = secret_b
        lab.worker = lab.new_worker()
        lab.tick()
        adopted = lab.worker._telemetry[lane_id]
        assert adopted._thread is not None
        adopted._thread.join(timeout=2.0)
        lab.tick()

        lab.silent.discard((0, 1))
        lab.tick(2)
        assert lab.header()["result"] == "PASS"

        replay_text = stream_path.read_text(encoding="utf-8")
        final_row = lab.telemetry_row(lane_id)
        assert final_row is not None
        assert final_row["events"] == 3
        for secret in (secret_a1, secret_a2, secret_b):
            assert secret not in replay_text
            for col in ("plan", "current_task", "last_finished", "subagents", "live_activity"):
                assert secret not in (final_row[col] or "")
        assert final_row["current_task"] == "working [redacted-env]"
        assert final_row["live_activity"] == "working [redacted-env]"
        assert [item["description"] for item in json.loads(final_row["subagents"])] == [
            "inspect [redacted-env]",
            "follow [redacted-env]",
        ]
    finally:
        close_writer()

    non_adopt_dir = tmp_path / "non-adopt"
    non_adopt_db = non_adopt_dir / "orch.db"
    non_adopt_dir.mkdir(parents=True, exist_ok=True)
    prior_stream = non_adopt_dir / telemetry.REPLAY_LOG_NAME
    prior_stream.write_text(
        json.dumps({"seq": 1, "ts": 1.0, "kind": "assistant", "text": "prior [redacted-env]"}) + "\n"
        + json.dumps({"seq": 2, "ts": 2.0, "kind": "assistant", "text": "stale second line"}) + "\n",
        encoding="utf-8",
    )
    with sqlite3.connect(non_adopt_db) as conn:
        telemetry.ensure_table(conn)
        conn.execute(
            "INSERT INTO job_telemetry (job_id, bot, harness, repo, started_at, updated_at, elapsed_seconds, "
            "events, turns, tool_calls, files_touched, commands, test_runs, tokens_in, tokens_cached, tokens_out, "
            "steps, current_task) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            ("job-non-adopt", "qa", "claude", REPO, 1.0, 2.0, 1.0, 1, 1, "{}", 0, 0, 0, 0, 0, 0, "[]", "working [redacted-env]"),
        )
    logs: list[str] = []
    raw_log = telemetry.EventLog(non_adopt_dir / telemetry.RAW_LOG_NAME, log=logs.append)
    session = telemetry.Session(
        connect=lambda: sqlite3.connect(non_adopt_db),
        job_id="job-non-adopt",
        bot="qa",
        repo=REPO,
        harness="claude",
        flags=telemetry.StreamFlags(["claude"], "claude", True, "claude"),
        raw_log=raw_log,
        scrub=telemetry.Scrubber({}),
        log=logs.append,
        defer_replay_truncate=False,
    )
    assert session._prior_redaction_loaded is True
    session.consume(io.BytesIO(_claude_stream_lines(event_1)))
    session.finish(0)
    lines = [json.loads(line) for line in prior_stream.read_text(encoding="utf-8").splitlines()]
    assert [rec["seq"] for rec in lines] == [1, 2]
    assert all("stale second line" not in json.dumps(rec) for rec in lines)
    with sqlite3.connect(non_adopt_db) as conn:
        current_task = conn.execute(
            "SELECT current_task FROM job_telemetry WHERE job_id = ?", ("job-non-adopt",)
        ).fetchone()[0]
    assert current_task == f"working {secret_a1}"


def test_render_comment_includes_audited_evidence_and_optional_evidence_url(tmp_path: Path) -> None:
    lab = Lab(tmp_path, lanes=1)
    lab.enqueue(ids=2)
    lab.tick(5)

    comment = lab.only_comment()
    assert "Audited evidence:" in comment
    assert "- qa-1 (ac-1):" in comment
    assert "after-screenshot.png" in comment
    assert "pass-test-output.txt" in comment
    assert "Evidence: https://" not in comment

    with lab.run.queue.connect() as connection:
        job = job_from_row(connection.execute("SELECT * FROM jobs WHERE action = 'qa'").fetchone(), connection)
        rows = [LaneRow.of(row) for row in connection.execute("SELECT * FROM qa_lanes ORDER BY lane_no")]
    plan = lab.worker._plan(job)
    decision = decide(rows, plan.detail)
    lanes = [(row, lab.expected_describe()) for row in newest(rows).values()]
    with_url = render_comment(
        plan,
        plan.detail,
        decision,
        runner="claude-cloud",
        attempt=1,
        lanes=lanes,
        evidence_url=f"https://dashboard.example/qa/runs/{plan.detail.run_id}",
    )
    assert f"Evidence: https://dashboard.example/qa/runs/{plan.detail.run_id}" in with_url


def _upload_pass_bundle(lab: Lab, prefix: str, *, at: float | None = None) -> None:
    lab.silent.clear()
    lab.unbundled.clear()
    late_data, late_artifacts = receipts_bundle(["s-1"])
    late_result = {
        "run_id": "run-784-claude-cloud",
        "lane": 1,
        "kind": "head",
        "commit": HEAD_A,
        "base_commit": BASE,
        "method": "fallback-playwright",
        "status": "PASS",
        "scenarios": [{**scenario("s-1", "verified"), "artifacts": late_artifacts}],
        "artifacts": late_artifacts,
    }
    lab.storage.objects[prefix + RESULT_NAME] = json.dumps(late_result).encode()
    lab.storage.objects[prefix + BUNDLE_NAME] = late_data
    if at is not None:
        lab.storage.stamp(prefix + RESULT_NAME, at)
        lab.storage.stamp(prefix + BUNDLE_NAME, at)


@pytest.mark.parametrize("_qa_runner_backend", ["fake"], indirect=True)
def test_judge_arrivals_by_exact_version() -> None:
    prefix = "qa/factory/run-1/lane-1/"
    result = StoredObject(prefix + RESULT_NAME, datetime.fromtimestamp(1799, timezone.utc), "a")
    bundle = StoredObject(prefix + BUNDLE_NAME, datetime.fromtimestamp(1800, timezone.utc), "b")
    late = replace(result, modified=datetime.fromtimestamp(1801, timezone.utc))
    other = replace(bundle, key="qa/factory/run-1/lane-2/" + BUNDLE_NAME)

    assert judge_arrivals([result, bundle], prefix, 1800) == {
        RESULT_NAME: Arrival("timely", result), BUNDLE_NAME: Arrival("timely", bundle)
    }
    assert judge_arrivals([late, other], prefix, 1800) == {
        RESULT_NAME: Arrival("late", late), BUNDLE_NAME: Arrival("missing", None)
    }
    with pytest.raises(StorageError, match="bad response"):
        judge_arrivals([result, late], prefix, 1800)


@pytest.mark.parametrize("_qa_runner_backend", ["fake"], indirect=True)
def test_s3_listing_reports_version_etag() -> None:
    prefix = "qa/factory/run-1/lane-1/"

    def listing(tag: str) -> list[StoredObject]:
        xml = (
            f'<ListBucketResult xmlns="urn:s3"><Contents><Key>{prefix}{RESULT_NAME}</Key>'
            f'<LastModified>2026-10-01T12:00:00Z</LastModified>{tag}</Contents></ListBucketResult>'
        )
        return _s3_storage(lambda request, timeout: io.BytesIO(xml.encode())).list_objects(prefix)

    assert listing('<ETag>"abc-2"</ETag>') == [
        StoredObject(prefix + RESULT_NAME, datetime(2026, 10, 1, 12, tzinfo=timezone.utc), '"abc-2"')
    ]
    for missing in ("", "<ETag> </ETag>"):
        with pytest.raises(StorageError, match="bad response"):
            judge_arrivals(listing(missing), prefix, 1800)


@pytest.mark.parametrize("_qa_runner_backend", ["claude-cloud"], indirect=True)
@pytest.mark.parametrize("stop_error", [False, True], ids=["stopped", "unconfirmed"])
@pytest.mark.parametrize("restart", [False, True], ids=["continuous", "reconstructed"])
@pytest.mark.parametrize("arrival", [1799, 1801])
def test_deadline_version_time_boundary(tmp_path: Path, arrival: int, restart: bool, stop_error: bool) -> None:
    lab = Lab(tmp_path, lanes=1, gate="block", timeout_minutes=30)
    lab.enqueue(ids=1, timeout_seconds=1800)
    lab.silent.add((0, 1))
    lab.worker.tick()
    [(started,)] = lab.run.rows("SELECT started_at FROM qa_lanes")
    _poll_at(lab, started + 1790)
    assert not lab.storage.objects and not lab.posted

    prefix = "qa/factory/run-784-claude-cloud/lane-1/"
    lab.run.now[0] = started + arrival
    _upload_pass_bundle(lab, prefix)
    lab.storage.fetched.clear()
    if stop_error:
        lab.fakes["claude-cloud"].stop_errors.append(ConnectionError("reset"))
    if restart:
        lab.worker = lab.new_worker()
    posts = _counting_posts(lab)
    _poll_at(lab, started + 1830)
    assert lab.run.now[0] == started + 1830
    assert {obj.modified.timestamp() for obj in lab.storage.list_objects(prefix)} == {started + arrival}
    assert bool(posts) == (not stop_error)
    lab.run.now[0] += 30
    lab.tick()

    if arrival == 1799:
        assert lab.header()["result"] == "PASS"
        assert [row[3:5] for row in lab.lanes()] == [("reported", None)]
        assert prefix + BUNDLE_NAME in lab.storage.fetched
    else:
        assert lab.header()["result"] == "BLOCKED"
        assert lab.run.rows("SELECT state, reason, result FROM qa_lanes") == [
            ("timed-out", "no-result-in-time", None)
        ]
        assert prefix + RESULT_NAME not in lab.storage.fetched
    assert len(lab.launched()) == len(posts) == 1
    assert lab.run.rows("SELECT timeout_seconds FROM jobs WHERE action = 'qa'") == [(1800,)]
    assert lab.run.thread.base.factory.qa.gate == "block"


@pytest.mark.parametrize("_qa_runner_backend", ["fake"], indirect=True)
def test_deadline_version_time_preserves_result_with_late_bundle(tmp_path: Path) -> None:
    lab = Lab(tmp_path, lanes=1, gate="block", timeout_minutes=30)
    lab.enqueue(ids=1, timeout_seconds=1800)
    lab.silent.add((0, 1))
    start = lab.run.now[0]
    lab.worker.tick()
    prefix = "qa/factory/run-784-claude-cloud/lane-1/"
    lab.run.now[0] = start + 1801
    _upload_pass_bundle(lab, prefix)
    lab.storage.stamp(prefix + RESULT_NAME, start + 1799)
    lab.worker = lab.new_worker()
    _poll_at(lab, start + 1830)

    assert lab.header()["result"] == "BLOCKED"
    assert [row[3:5] for row in lab.lanes()] == [("timed-out", "handover-timeout")]
    [(saved,)] = lab.run.rows("SELECT result FROM qa_lanes")
    assert json.loads(saved) == json.loads(lab.storage.objects[prefix + RESULT_NAME])
    assert prefix + BUNDLE_NAME not in lab.storage.fetched
    assert len(lab.launched()) == 1


@pytest.mark.parametrize("_qa_runner_backend", ["fake"], indirect=True)
@pytest.mark.parametrize("component", [RESULT_NAME, BUNDLE_NAME])
@pytest.mark.parametrize("change", ["etag", "modified"])
def test_collect_refuses_a_version_changed_after_listing(tmp_path: Path, component: str, change: str) -> None:
    lab = Lab(tmp_path, lanes=1, gate="block")
    lab.enqueue(ids=1)
    lab.silent.add((0, 1))
    start = lab.run.now[0]
    lab.worker.tick()
    prefix = "qa/factory/run-784-claude-cloud/lane-1/"
    lab.run.now[0] = start + 299
    _upload_pass_bundle(lab, prefix)
    fetch = lab.storage.fetch

    def overwrite(key: str, dest: Path, max_bytes: int) -> bool:
        if key == prefix + component:
            if change == "etag":
                lab.storage.objects[key] += b" " if component == RESULT_NAME else b"\0"
                lab.storage.stamp(key, start + 299)
            else:
                lab.storage.stamp(key, start + 300)
        return fetch(key, dest, max_bytes)

    lab.storage.fetch = overwrite
    _poll_at(lab, start + 330)

    assert any("version changed" in line for line in lab.logs)
    assert lab.header()["result"] == "BLOCKED"
    assert not lane_dir(lab.root, REPO, "784", "run-784-claude-cloud", 1).exists()
    [(saved,)] = lab.run.rows("SELECT result FROM qa_lanes")
    if component == RESULT_NAME:
        assert saved is None
    else:
        assert json.loads(saved) == json.loads(lab.storage.objects[prefix + RESULT_NAME])
    assert len(lab.launched()) == 1


@pytest.mark.parametrize("_qa_runner_backend", ["fake"], indirect=True)
@pytest.mark.parametrize("partial", [False, True], ids=["bundle", "partial"])
@pytest.mark.parametrize("interrupt", ["after-collect", "before-close"])
def test_ordinary_timeout_recovers_deadline_evidence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, partial: bool, interrupt: str
) -> None:
    lab = Lab(tmp_path, lanes=1, gate="block")
    lab.enqueue(ids=1)
    lab.silent.add((0, 1))
    start = lab.run.now[0]
    lab.worker.tick()
    lab.silent.clear()
    if partial:
        lab.unbundled.add((0, 1))
        lab.head_outcome["s-1"] = "inconclusive"

    def crash(*args, **kwargs) -> None:
        if interrupt == "after-collect":
            collect(*args, **kwargs)
        raise RuntimeError("interrupted deadline intake")

    with monkeypatch.context() as patch:
        if interrupt == "after-collect":
            patch.setattr("lib.qa_cloud.collect", crash)
        else:
            patch.setattr(lab.worker, "_close", crash)
        _poll_at(lab, start + 300)
    assert any("interrupted deadline intake" in line for line in lab.logs)
    assert not lab.posted
    prefix = "qa/factory/run-784-claude-cloud/lane-1/"
    original = json.loads(lab.storage.objects[prefix + RESULT_NAME])
    lab.storage.objects.clear()
    lab.storage.fetched.clear()
    lab.run.now[0] += 30
    if partial:
        _upload_pass_bundle(lab, prefix)
    else:
        lab.silent.add((0, 1))
    lab.worker = lab.new_worker()
    posts = _counting_posts(lab)
    lab.tick(2)

    expected = ("timed-out", "handover-timeout") if partial else ("reported", None)
    assert [row[3:5] for row in lab.lanes()] == [expected]
    assert lab.header()["result"] == ("BLOCKED" if partial else "PASS")
    if partial:
        assert json.loads(lab.run.rows("SELECT result FROM qa_lanes")[0][0]) == original
    assert not lab.storage.fetched
    assert len(lab.launched()) == len(posts) == 1
    assert lab.fakes["claude-cloud"].stopped == [lab.agent_id(1)]


@pytest.mark.parametrize("_qa_runner_backend", ["fake"], indirect=True)
@pytest.mark.parametrize("restart", [False, True], ids=["continuous", "restart"])
@pytest.mark.parametrize("fault", ["listing", RESULT_NAME, BUNDLE_NAME, "bundle-confirm"])
@pytest.mark.parametrize(
    "stop_errors, read_errors", [(0, 1), (1, 2), (2, 1)], ids=["ordinary", "stop-first", "read-first"]
)
def test_timely_pair_recovers_after_transient_read_fault(
    tmp_path: Path, restart: bool, fault: str, stop_errors: int, read_errors: int
) -> None:
    lab = Lab(tmp_path, lanes=1, gate="block")
    lab.enqueue(ids=1)
    lab.silent.add((0, 1))
    start = lab.run.now[0]
    lab.worker.tick()
    posts = _counting_posts(lab)
    prefix = "qa/factory/run-784-claude-cloud/lane-1/"
    _upload_pass_bundle(lab, prefix, at=start + 299)
    fake = lab.fakes["claude-cloud"]
    fake.stop_errors.extend(ConnectionError("reset") for _ in range(stop_errors))
    fetch = lab.storage.fetch

    def flaky_fetch(key: str, dest: Path, max_bytes: int) -> bool:
        if key == prefix + fault:
            raise StorageError("HTTP 503")
        if key == prefix + BUNDLE_NAME and fault == "bundle-confirm":
            lab.storage.fail.append(StorageError("HTTP 503"))
        return fetch(key, dest, max_bytes)

    lab.run.now[0] = start + 300
    for tick in range(max(stop_errors, read_errors)):
        lab.storage.fetch = flaky_fetch if tick < read_errors else fetch
        if fault == "listing" and tick < read_errors:
            lab.storage.fail.append(StorageError("HTTP 503"))
        lab.tick()
        if tick >= stop_errors:
            reason = "timeout-no-result-intake"
        else:
            reason = "timeout-stop-unconfirmed:" + ("unread" if tick < read_errors else "bundle")
        assert [row[3:5] for row in lab.lanes()] == [("running", reason)]
        assert not posts
        if restart:
            post = lab.worker.post
            lab.worker = lab.new_worker()
            lab.worker.post = post

    lab.storage.fetch = fetch
    lab.tick(2)
    assert [row[3:5] for row in lab.lanes()] == [("reported", None)]
    assert lab.header()["result"] == "PASS"
    assert lane_dir(lab.root, REPO, "784", "run-784-claude-cloud", 1).is_dir()
    assert len(lab.launched()) == len(posts) == 1
    assert fake.stopped == [lab.agent_id(1)]


@pytest.mark.parametrize("_qa_runner_backend", ["fake"], indirect=True)
@pytest.mark.parametrize("restart", [False, True], ids=["continuous", "restart"])
@pytest.mark.parametrize(
    "fault", [RESULT_NAME, VERDICT_NAME, BUNDLE_NAME, None], ids=["result", "verdict", "bundle", "readable-empty"]
)
def test_ordinary_timeout_storage_fault_excludes_late_pass(
    tmp_path: Path, fault: str | None, restart: bool
) -> None:
    lab = Lab(tmp_path, lanes=1, gate="block")
    lab.enqueue(ids=1)
    lab.silent.add((0, 1))
    start = lab.run.now[0]
    lab.worker.tick()
    posts = _counting_posts(lab)

    prefix = "qa/factory/run-784-claude-cloud/lane-1/"
    if fault == BUNDLE_NAME:
        lab.silent.clear()
        lab.unbundled.add((0, 1))
        lab.head_outcome["s-1"] = "inconclusive"
    if fault in (RESULT_NAME, BUNDLE_NAME):
        lab.storage.objects[prefix + fault] = b"unreadable"

    fetch = lab.storage.fetch
    failed = False
    verdict_reads: list[float] = []

    def fail_once(key: str, dest: Path, max_bytes: int) -> bool:
        nonlocal failed
        if key == prefix + VERDICT_NAME:
            verdict_reads.append(lab.run.now[0])
        if fault and key == prefix + fault and not failed:
            failed = True
            lab.storage.objects.pop(key, None)
            raise StorageError("HTTP 503")
        return fetch(key, dest, max_bytes)

    lab.storage.fetch = fail_once
    _poll_at(lab, start + 300)
    assert failed == (fault is not None)
    if fault == VERDICT_NAME:
        assert verdict_reads == [start + 300]
    if fault is not None:
        assert [row[3] for row in lab.lanes()] == ["running"]
        assert not posts
    deadline_result = lab.storage.objects.get(prefix + RESULT_NAME)
    assert (deadline_result is not None) == (fault == BUNDLE_NAME)
    assert prefix + BUNDLE_NAME not in lab.storage.objects

    lab.run.now[0] += 30
    _upload_pass_bundle(lab, prefix)
    if fault == VERDICT_NAME:
        lab.storage.objects[prefix + VERDICT_NAME] = json.dumps(
            {"run_id": "run-784-claude-cloud", "lane": 1, "commit": HEAD_A}
        ).encode()
        lab.storage.stamp(prefix + VERDICT_NAME, start + 299)
    if restart:
        post = lab.worker.post
        lab.worker = lab.new_worker()
        lab.worker.post = post
    lab.tick(2)

    assert lab.header()["result"] == "BLOCKED"
    if fault == VERDICT_NAME:
        assert verdict_reads == [start + 300, start + 330]
    reason = "handover-timeout" if deadline_result or fault == VERDICT_NAME else "no-result-in-time"
    assert [row[3:5] for row in lab.lanes()] == [("timed-out", reason)]
    [(saved,)] = lab.run.rows("SELECT result FROM qa_lanes")
    if deadline_result:
        assert json.loads(saved) == json.loads(deadline_result)
    else:
        assert saved is None
    assert not lane_dir(lab.root, REPO, "784", "run-784-claude-cloud", 1).exists()
    assert len(lab.launched()) == 1
    assert lab.fakes["claude-cloud"].stopped == [lab.agent_id(1)]
    assert len(posts) == 1


@pytest.mark.parametrize("_qa_runner_backend", ["fake"], indirect=True)
@pytest.mark.parametrize("restart", [False, True], ids=["continuous", "restart"])
@pytest.mark.parametrize("stop", ["ordinary", "unconfirmed"])
@pytest.mark.parametrize("case", ["timely", "empty", "incomplete"])
def test_readable_store_timeout_controls(tmp_path: Path, case: str, stop: str, restart: bool) -> None:
    lab = Lab(tmp_path, lanes=2, gate="block")
    lab.enqueue(ids=2)
    lab.silent.add((0, 1))
    start = lab.run.now[0]
    lab.worker.tick()
    lab.worker.tick()
    posts = _counting_posts(lab)
    healthy = "SELECT state, reason, result FROM qa_lanes WHERE lane_no = 2"
    [adjacent] = lab.run.rows(healthy)
    assert adjacent[:2] == ("reported", None)

    prefix = "qa/factory/run-784-claude-cloud/lane-1/"
    if case == "timely":
        _upload_pass_bundle(lab, prefix, at=start + 299)
    elif case == "incomplete":
        lab.silent.clear()
        lab.unbundled.add((0, 1))
    fake = lab.fakes["claude-cloud"]
    assert fake.stopped == [lab.agent_id(2)]
    if stop == "unconfirmed":
        fake.stop_errors.append(ConnectionError("reset"))
    _poll_at(lab, start + 300)
    lane = {"timely": ("reported", None), "empty": ("timed-out", "no-result-in-time")}.get(
        case, ("timed-out", "handover-timeout")
    )
    if stop == "unconfirmed":
        suffix = {"timely": "bundle", "empty": "empty", "incomplete": "handover"}[case]
        assert lab.lanes()[0][3:5] == ("running", f"timeout-stop-unconfirmed:{suffix}")
    else:
        assert lab.lanes()[0][3:5] == lane
    observed = {
        "timely": "result=timely -1s; bundle=timely -1s",
        "empty": "result=missing; bundle=missing",
        "incomplete": "result=timely +0s; bundle=missing",
    }[case]
    assert _deadline_events(lab) == [observed]
    deadline_result = lab.storage.objects.get(prefix + RESULT_NAME)
    assert (deadline_result is not None) == (case != "empty")

    lab.run.now[0] += 30
    if case != "timely":
        _upload_pass_bundle(lab, prefix)
    if restart:
        post = lab.worker.post
        lab.worker = lab.new_worker()
        lab.worker.post = post
    lab.tick(2)

    assert [row[3:5] for row in lab.lanes()] == [lane, ("reported", None)]
    assert lab.header()["result"] == ("PASS" if case == "timely" else "BLOCKED")
    [(saved,)] = lab.run.rows("SELECT result FROM qa_lanes WHERE lane_no = 1")
    if case == "empty":
        assert saved is None
    else:
        assert json.loads(saved).items() >= json.loads(deadline_result).items()
    assert lane_dir(lab.root, REPO, "784", "run-784-claude-cloud", 1).exists() == (case == "timely")
    assert lab.run.rows(healthy) == [adjacent]
    assert len(lab.launched()) == 2
    assert fake.stopped == [lab.agent_id(2), lab.agent_id(1)]
    assert len(posts) == 1
    assert _deadline_events(lab) == [observed]


@contextlib.contextmanager
def _competing_writer(lab: Lab, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    with monkeypatch.context() as patch, closing(sqlite3.connect(lab.run.queue.path)) as writer:
        patch.setattr("lib.queue.BUSY_TIMEOUT_SECONDS", 0.05)
        writer.execute("BEGIN IMMEDIATE")
        try:
            yield
        finally:
            writer.rollback()


def _deadline_events(lab: Lab) -> list[str]:
    return [
        detail.split(": ", 1)[1]
        for (detail,) in lab.run.rows("SELECT detail FROM job_events WHERE event = 'qa-deadline-evidence' ORDER BY id")
    ]


def _timely_deadline_pair(lab: Lab) -> tuple[float, str]:
    lab.enqueue(ids=1)
    lab.silent.add((0, 1))
    start = lab.run.now[0]
    lab.worker.tick()
    prefix = "qa/factory/run-784-claude-cloud/lane-1/"
    _upload_pass_bundle(lab, prefix, at=start + 299)
    return start, prefix


@pytest.mark.parametrize("_qa_runner_backend", ["fake"], indirect=True)
def test_deadline_pin_waits_for_wal_writer(tmp_path: Path) -> None:
    lab = Lab(tmp_path, lanes=1, gate="block")
    start, _ = _timely_deadline_pair(lab)
    list_objects = lab.storage.list_objects
    with closing(sqlite3.connect(lab.run.queue.path, check_same_thread=False)) as writer:
        release = threading.Timer(0.15, writer.commit)

        def list_during_write(prefix: str) -> list[StoredObject]:
            lab.storage.list_objects = list_objects
            objects = list_objects(prefix)
            writer.execute("BEGIN IMMEDIATE")
            writer.execute("UPDATE jobs SET last_activity_at = last_activity_at + 1")
            release.start()
            return objects

        lab.storage.list_objects = list_during_write
        _poll_at(lab, start + 300)
        release.join()

    assert _deadline_events(lab) == ["result=timely -1s; bundle=timely -1s"]
    assert lab.header()["result"] == "PASS"
    assert lab.run.rows("SELECT count(*) FROM job_events WHERE event = 'qa-deadline-version'") == [(2,)]


@pytest.mark.parametrize("_qa_runner_backend", ["fake"], indirect=True)
def test_deadline_pin_failure_cannot_adopt_replacement(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from lib import qa_cloud

    lab = Lab(tmp_path, lanes=1, gate="block")
    start, prefix = _timely_deadline_pair(lab)
    key = prefix + RESULT_NAME
    passing = lab.storage.objects[key]
    original = json.loads(passing)
    original["status"] = "ISSUES"
    original["scenarios"][0].update(scenario("s-1", "failed"))
    lab.storage.objects[key] = json.dumps(original).encode()
    lab.storage.stamp(key, start + 299)
    record = qa_cloud.record_job_event

    def fail_first_pin(connection: sqlite3.Connection, job_id: str, event: str, detail: str, now: float) -> bool:
        if event == "qa-deadline-version":
            monkeypatch.setattr(qa_cloud, "record_job_event", record)
            lab.storage.objects[key] = passing
            lab.storage.stamp(key, start + 299)
            raise sqlite3.OperationalError("pin failed")
        return record(connection, job_id, event, detail, now)

    monkeypatch.setattr(qa_cloud, "record_job_event", fail_first_pin)
    lab.storage.fetched.clear()
    _poll_at(lab, start + 300)
    assert not lab.storage.fetched
    assert not lab.posted
    lab.worker = lab.new_worker()
    _poll_at(lab, start + 330)
    assert lab.header()["result"] == "BLOCKED"
    assert key not in lab.storage.fetched
    assert _deadline_events(lab) == [
        "result=unreadable; bundle=unreadable", "result=identity-changed -1s; bundle=timely -1s",
    ]


@pytest.mark.parametrize("_qa_runner_backend", ["fake"], indirect=True)
def test_deadline_pin_failure_when_bundle_appears_during_confirmation(tmp_path: Path) -> None:
    lab = Lab(tmp_path, lanes=1, gate="block")
    start, prefix = _timely_deadline_pair(lab)
    bundle = prefix + BUNDLE_NAME
    list_objects = lab.storage.list_objects

    def result_only(key: str) -> list[StoredObject]:
        lab.storage.list_objects = list_objects
        return [obj for obj in list_objects(key) if obj.key != bundle]

    lab.storage.list_objects = result_only
    with lab.run.queue.connect() as connection:
        connection.execute("""
            CREATE TRIGGER fail_bundle BEFORE INSERT ON job_events
            WHEN NEW.event = 'qa-deadline-version' AND NEW.detail LIKE '%bundle.tar.gz%'
            BEGIN SELECT RAISE(ABORT, 'pin failed'); END
        """)
    _poll_at(lab, start + 300)
    assert not lab.posted
    assert _deadline_events(lab) == ["result=unreadable -1s; bundle=unreadable"]
    with lab.run.queue.connect() as connection:
        connection.execute("DROP TRIGGER fail_bundle")
    lab.storage.objects[bundle] += b"\0"
    lab.storage.stamp(bundle, start + 299)
    _poll_at(lab, start + 330)
    assert lab.header()["result"] == "BLOCKED"
    assert bundle not in lab.storage.fetched


@pytest.mark.parametrize("_qa_runner_backend", ["fake"], indirect=True)
@pytest.mark.parametrize("listing", ["missing", "late"])
def test_deadline_pin_read_failure_is_unreadable(tmp_path: Path, listing: str) -> None:
    from lib.job_state import record_job_event

    lab = Lab(tmp_path, lanes=1, gate="block")
    lab.enqueue(ids=1)
    lab.silent.add((0, 1))
    start = lab.run.now[0]
    lab.worker.tick()
    if listing == "late":
        _upload_pass_bundle(lab, "qa/factory/run-784-claude-cloud/lane-1/", at=start + 301)
    [(job_id, lane_id)] = lab.run.rows("SELECT job_id, lane_id FROM qa_lanes")
    with lab.run.queue.connect() as connection:
        assert record_job_event(connection, job_id, "qa-deadline-version", f"({lane_id}) malformed", start)
    _poll_at(lab, start + 330)
    assert [row[3:5] for row in lab.lanes()] == [("running", "timeout-no-result-intake")]
    assert _deadline_events(lab) == ["result=unreadable; bundle=unreadable"]


@pytest.mark.parametrize("_qa_runner_backend", ["fake"], indirect=True)
@pytest.mark.parametrize("replaced", [False, True], ids=["unchanged", "replaced"])
def test_deadline_version_write_failure_retries_before_fetch(tmp_path: Path, replaced: bool) -> None:
    lab = Lab(tmp_path, lanes=1, gate="block")
    start, prefix = _timely_deadline_pair(lab)
    key = prefix + RESULT_NAME
    versions = lab.storage.objects.versions
    versions[key] = replace(versions[key], etag=prefix + SIGNATURE)
    lab.storage.fetched.clear()
    with lab.run.queue.connect() as connection:
        connection.execute("""
            CREATE TRIGGER fail_pin BEFORE INSERT ON job_events WHEN NEW.event = 'qa-deadline-version'
            BEGIN SELECT RAISE(ABORT, 'pin failed'); END
        """)
    _poll_at(lab, start + 300)
    assert not lab.storage.fetched
    assert not lab.posted
    assert [row[3:5] for row in lab.lanes()] == [("running", "timeout-no-result-intake")]
    pending = lab.run.rows("SELECT detail FROM job_events WHERE event = 'qa-deadline-version-pending'")
    assert len(pending) == 2
    assert all("qa/" not in detail and SIGNATURE not in detail for (detail,) in pending)
    with lab.run.queue.connect() as connection:
        connection.execute("DROP TRIGGER fail_pin")
    if replaced:
        lab.storage.objects[key] += b" "
        lab.storage.stamp(key, start + 299)
    lab.worker = lab.new_worker()
    _poll_at(lab, start + 330)
    assert lab.header()["result"] == ("BLOCKED" if replaced else "PASS")
    if replaced:
        assert key not in lab.storage.fetched
    pins = lab.run.rows("SELECT detail FROM job_events WHERE event = 'qa-deadline-version'")
    assert len(pins) == 2
    assert all("qa/" not in detail and SIGNATURE not in detail for (detail,) in pins)
    assert len(lab.launched()) == 1
    assert lab.fakes["claude-cloud"].stopped == [lab.agent_id(1)]


@pytest.mark.parametrize("_qa_runner_backend", ["fake"], indirect=True)
def test_deadline_bundle_replaced_during_result_confirmation_is_never_fetched(tmp_path: Path) -> None:
    lab = Lab(tmp_path, lanes=1, gate="block")
    start, prefix = _timely_deadline_pair(lab)
    bundle = prefix + BUNDLE_NAME
    fetch = lab.storage.fetch

    def replace_bundle(key: str, dest: Path, max_bytes: int) -> bool:
        if key == prefix + RESULT_NAME:
            lab.storage.objects[bundle] += b"\0"
            lab.storage.stamp(bundle, start + 299)
        return fetch(key, dest, max_bytes)

    lab.storage.fetch = replace_bundle
    lab.storage.fetched.clear()
    _poll_at(lab, start + 300)
    assert bundle not in lab.storage.fetched
    assert lab.header()["result"] == "BLOCKED"
    assert [row[3:5] for row in lab.lanes()] == [("timed-out", "handover-timeout")]
    assert _deadline_events(lab) == ["result=timely -1s; bundle=identity-changed -1s"]


@pytest.mark.parametrize("_qa_runner_backend", ["fake"], indirect=True)
def test_replaced_deadline_result_after_unconfirmed_stop_and_failed_fetch(tmp_path: Path) -> None:
    lab = Lab(tmp_path, lanes=1, gate="block")
    start, prefix = _timely_deadline_pair(lab)
    fake = lab.fakes["claude-cloud"]
    fake.stop_errors.append(ConnectionError("reset"))
    key = prefix + RESULT_NAME
    fetch = lab.storage.fetch

    def unavailable_result(name: str, dest: Path, max_bytes: int) -> bool:
        if name == key:
            raise StorageError("HTTP 503")
        return fetch(name, dest, max_bytes)

    lab.storage.fetch = unavailable_result
    _poll_at(lab, start + 300)
    assert [row[3:5] for row in lab.lanes()] == [("running", "timeout-stop-unconfirmed:unread")]
    lab.storage.fetch = fetch
    lab.storage.fetched.clear()
    lab.storage.objects[key] += b" "
    lab.storage.stamp(key, start + 299)
    lab.worker = lab.new_worker()
    _poll_at(lab, start + 330)
    assert key not in lab.storage.fetched
    assert lab.header()["result"] == "BLOCKED"
    assert lab.run.rows("SELECT state, reason, result FROM qa_lanes") == [("timed-out", "no-result-in-time", None)]
    assert _deadline_events(lab) == [
        "result=unreadable -1s; bundle=unreadable -1s", "result=identity-changed -1s; bundle=timely -1s",
    ]
    assert len(lab.launched()) == 1
    assert fake.stopped == [lab.agent_id(1)]


@pytest.mark.parametrize("_qa_runner_backend", ["fake"], indirect=True)
@pytest.mark.parametrize("restart", [False, True], ids=["continuous", "restart"])
@pytest.mark.parametrize("change", ["timely", "late", "time-only"])
@pytest.mark.parametrize("component", [RESULT_NAME, BUNDLE_NAME])
def test_replaced_deadline_version_cannot_inherit_timely_status(
    tmp_path: Path, component: str, change: str, restart: bool
) -> None:
    lab = Lab(tmp_path, lanes=1, gate="block")
    start, prefix = _timely_deadline_pair(lab)
    original = json.loads(lab.storage.objects[prefix + RESULT_NAME])
    fetch = lab.storage.fetch

    def unavailable_bundle(key: str, dest: Path, max_bytes: int) -> bool:
        if key == prefix + BUNDLE_NAME:
            raise StorageError("HTTP 503")
        return fetch(key, dest, max_bytes)

    lab.storage.fetch = unavailable_bundle
    _poll_at(lab, start + 300)
    assert [row[3:5] for row in lab.lanes()] == [("running", "timeout-no-result-intake")]
    assert json.loads(lab.run.rows("SELECT result FROM qa_lanes")[0][0]) == original
    assert not lab.posted

    lab.storage.fetch = fetch
    lab.storage.fetched.clear()
    key = prefix + component
    if change != "time-only":
        if component == RESULT_NAME:
            lab.storage.objects[key] = json.dumps({**original, "summary": "replacement"}).encode()
        else:
            lab.storage.objects[key] += b"\0"
    lab.storage.stamp(key, start + {"timely": 299, "late": 330, "time-only": 298}[change])
    objects = dict(lab.storage.objects)
    if restart:
        lab.worker = lab.new_worker()
    posts = _counting_posts(lab)
    lab.run.now[0] = start + 330
    lab.tick(2)

    assert lab.header()["result"] == "BLOCKED"
    assert [row[3:5] for row in lab.lanes()] == [("timed-out", "handover-timeout")]
    assert json.loads(lab.run.rows("SELECT result FROM qa_lanes")[0][0]) == original
    assert key not in lab.storage.fetched
    assert lab.storage.objects == objects
    assert not lane_dir(lab.root, REPO, "784", "run-784-claude-cloud", 1).exists()
    changed = (
        "result=identity-changed -1s; bundle=timely -1s" if component == RESULT_NAME
        else "result=timely -1s; bundle=identity-changed -1s"
    )
    assert _deadline_events(lab) == ["result=timely -1s; bundle=unreadable -1s", changed]
    assert len(lab.launched()) == len(posts) == 1
    assert lab.fakes["claude-cloud"].stopped == [lab.agent_id(1)]


@pytest.mark.parametrize("_qa_runner_backend", ["fake"], indirect=True)
@pytest.mark.parametrize("restart", [False, True], ids=["continuous", "restart"])
@pytest.mark.parametrize("arrival", [250, 330, None], ids=["timely", "late", "unattested"])
def test_ended_lane_after_deadline_judges_version_age(tmp_path: Path, arrival: int | None, restart: bool) -> None:
    lab = Lab(tmp_path, lanes=1, gate="block")
    lab.enqueue(ids=1)
    lab.silent.add((0, 1))
    start = lab.run.now[0]
    lab.worker.tick()
    fake = lab.fakes["claude-cloud"]
    fake.end(lab.agent_id(1))
    lab.storage.fail.append(StorageError("HTTP 503"))
    _poll_at(lab, start + 60)
    assert [row[3:5] for row in lab.lanes()] == [("running", "ended-final-intake")]
    assert not lab.posted

    prefix = "qa/factory/run-784-claude-cloud/lane-1/"
    _upload_pass_bundle(lab, prefix, at=start + (arrival or 250))
    if arrival is None:
        versions = lab.storage.objects.versions
        versions[prefix + BUNDLE_NAME] = replace(versions[prefix + BUNDLE_NAME], etag="")
    lab.storage.fetched.clear()
    if restart:
        lab.worker = lab.new_worker()
    posts = _counting_posts(lab)
    lab.run.now[0] = start + 330
    lab.tick(2)

    if arrival is None:
        assert not lab.storage.fetched
        assert [row[3:5] for row in lab.lanes()] == [("running", "ended-final-intake")]
        assert _deadline_events(lab) == ["result=unreadable; bundle=unreadable"] * 2
    elif arrival == 250:
        assert lab.header()["result"] == "PASS"
        assert [row[3:5] for row in lab.lanes()] == [("reported", None)]
        assert _deadline_events(lab) == ["result=timely -50s; bundle=timely -50s"]
    else:
        assert lab.header()["result"] == "BLOCKED"
        assert [row[3:5] for row in lab.lanes()] == [("gap", "ended-without-result")]
        assert _deadline_events(lab) == ["result=late +30s; bundle=late +30s"]
    assert len(lab.launched()) == 1
    assert len(posts) == (0 if arrival is None else 1)
    assert not fake.stopped


@pytest.mark.parametrize("_qa_runner_backend", ["claude-cloud"], indirect=True)
@pytest.mark.parametrize("restart", [False, True], ids=["continuous", "restart"])
@pytest.mark.parametrize(
    "column, events",
    [
        ("offset_poll", ["result=late +10s; bundle=late +10s"]),
        ("only_expiry", ["result=late +30s; bundle=late +30s"]),
        ("free", ["result=missing; bundle=missing"]),
        ("late7", ["result=unreadable; bundle=unreadable", "result=late +7s; bundle=late +7s"]),
        ("through_deadline", ["result=timely -30s; bundle=timely -30s"]),
    ],
)
def test_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, column: str, events: list[str], restart: bool
) -> None:
    lab = Lab(tmp_path, lanes=1, gate="block", timeout_minutes=30)
    lab.enqueue(ids=1, timeout_seconds=1800)
    lab.silent.add((0, 1))
    posts: list[str] = []
    post = lab.post
    lab.post = lambda repo, pr, body, marker: posts.append(marker) or post(repo, pr, body, marker)
    lab.worker = lab.new_worker()
    lab.worker.tick()
    [(started,)] = lab.run.rows("SELECT started_at FROM qa_lanes")
    prefix = "qa/factory/run-784-claude-cloud/lane-1/"

    if column == "through_deadline":
        _poll_at(lab, started + 1760)
        lab.run.now[0] = started + 1770
        _upload_pass_bundle(lab, prefix)
        with _competing_writer(lab, monkeypatch):
            _poll_at(lab, started + 1800)
        assert not lane_dir(lab.root, REPO, "784", "run-784-claude-cloud", 1).exists()
        assert not posts
    else:
        _poll_at(lab, started + 1790)
        assert not lab.storage.objects
        if column == "only_expiry":
            with _competing_writer(lab, monkeypatch):
                _poll_at(lab, started + 1800)
        elif column in ("free", "late7"):
            if column == "late7":
                lab.storage.fail.append(StorageError("HTTP 503"))
            _poll_at(lab, started + 1800)
        lab.run.now[0] = started + {"offset_poll": 1810, "only_expiry": 1830}.get(column, 1807)
        _upload_pass_bundle(lab, prefix)
    if restart:
        lab.worker = lab.new_worker()
    _poll_at(lab, max(lab.run.now[0], started + (1830 if column == "through_deadline" else 1820)))
    if column == "through_deadline":
        assert posts and lab.run.now[0] == started + 1830
    lab.run.now[0] += 30
    lab.tick(2)

    if column == "through_deadline":
        assert lab.header()["result"] == "PASS"
        assert [row[3:5] for row in lab.lanes()] == [("reported", None)]
    else:
        assert lab.header()["result"] == "BLOCKED"
        assert lab.run.rows("SELECT state, reason, result FROM qa_lanes") == [
            ("timed-out", "no-result-in-time", None)
        ]
        assert not lane_dir(lab.root, REPO, "784", "run-784-claude-cloud", 1).exists()
    assert _deadline_events(lab) == events
    assert any("database is locked" in line for line in lab.logs) == (column in ("only_expiry", "through_deadline"))
    assert len(lab.launched()) == len(posts) == 1
    assert lab.run.rows("SELECT timeout_seconds FROM jobs WHERE action = 'qa'") == [(1800,)]
    assert lab.run.thread.base.factory.qa.gate == "block"


@pytest.mark.parametrize("_qa_runner_backend", ["fake"], indirect=True)
@pytest.mark.parametrize(
    "state",
    [
        "missing", "late", "unreadable", "identity-changed", "vanished",
        "fetch-result-503", "confirm-list-503", "confirm-bad-etag", "vanished-relist-503",
    ],
)
def test_deadline_evidence_diagnostics(tmp_path: Path, state: str) -> None:
    lab = Lab(tmp_path, lanes=1, gate="block")
    lab.enqueue(ids=1)
    lab.silent.add((0, 1))
    start = lab.run.now[0]
    lab.worker.tick()
    prefix = "qa/factory/run-784-claude-cloud/lane-1/"
    if state == "late":
        lab.run.now[0] = start + 310
        _upload_pass_bundle(lab, prefix)
    elif state == "unreadable":
        lab.storage.fail.append(StorageError("HTTP 503"))
    elif state != "missing":
        lab.run.now[0] = start + 299
        _upload_pass_bundle(lab, prefix)
        fetch = lab.storage.fetch
        list_objects = lab.storage.list_objects
        listings: list[str] = []

        def overwrite(key: str, dest: Path, max_bytes: int) -> bool:
            if key == prefix + RESULT_NAME and state == "fetch-result-503":
                raise StorageError("HTTP 503")
            if key == prefix + BUNDLE_NAME and state in ("vanished", "vanished-relist-503"):
                lab.storage.objects.pop(key)
            elif key == prefix + BUNDLE_NAME and state == "identity-changed":
                lab.storage.objects[key] += b"\0"
                lab.storage.stamp(key, start + 299)
            return fetch(key, dest, max_bytes)

        def relist(listed_prefix: str) -> list[StoredObject]:
            listings.append(listed_prefix)
            objects = list_objects(listed_prefix)
            if len(listings) == 2 and state == "confirm-list-503":
                raise StorageError("HTTP 503")
            if len(listings) == 2 and state == "confirm-bad-etag":
                return [replace(obj, etag="") for obj in objects]
            if len(listings) == 3 and state == "vanished-relist-503":
                raise StorageError("HTTP 503")
            return objects

        lab.storage.fetch = overwrite
        lab.storage.list_objects = relist
    _poll_at(lab, start + 330)
    lab.tick(3)

    unreadable = "result=unreadable -1s; bundle=unreadable -1s"
    missing = "result=missing; bundle=missing"
    timely = "result=timely -1s; bundle=timely -1s"
    changed = "result=timely -1s; bundle=identity-changed -1s"
    expected = {
        "missing": [missing],
        "late": ["result=late +10s; bundle=late +10s"],
        "unreadable": ["result=unreadable; bundle=unreadable", missing],
        "identity-changed": [changed],
        "vanished": [changed, changed],
        "fetch-result-503": [unreadable] * 4,
        "confirm-list-503": [unreadable, timely],
        "confirm-bad-etag": [unreadable, timely],
        "vanished-relist-503": ["result=timely -1s; bundle=unreadable -1s", changed],
    }[state]
    events = lab.run.rows("SELECT detail FROM job_events WHERE event = 'qa-deadline-evidence' ORDER BY id")
    [(lane_id,)] = lab.run.rows("SELECT lane_id FROM qa_lanes")
    assert events == [(f"lane 1 ({lane_id}): {event}",) for event in expected]
    assert all("qa/" not in event and SIGNATURE not in event for (event,) in events)
    if state == "fetch-result-503":
        assert not lab.posted
        assert [row[3:5] for row in lab.lanes()] == [("running", "timeout-no-result-intake")]
    else:
        assert lab.header()["result"] == ("PASS" if expected[-1] == timely else "BLOCKED")
    assert len(lab.launched()) == 1


@pytest.mark.parametrize("_qa_runner_backend", ["fake"], indirect=True)
def test_locked_deadline_evidence_write_keeps_the_refusal_and_retries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lab = Lab(tmp_path, lanes=1, gate="block")
    lab.enqueue(ids=1)
    lab.silent.add((0, 1))
    start = lab.run.now[0]
    lab.worker.tick()
    prefix = "qa/factory/run-784-claude-cloud/lane-1/"
    lab.run.now[0] = start + 299
    _upload_pass_bundle(lab, prefix)
    lab.storage.objects[prefix + BUNDLE_NAME] = b"not a tarball"
    from lib import qa_cloud

    record = qa_cloud.record_job_event

    def record_while_locked(connection: sqlite3.Connection, job_id: int, event: str, *args: object) -> None:
        if event != "qa-deadline-evidence":
            return record(connection, job_id, event, *args)
        with closing(sqlite3.connect(lab.run.queue.path)) as writer:
            writer.execute("BEGIN IMMEDIATE")
            try:
                return record(connection, job_id, event, *args)
            finally:
                writer.rollback()

    with monkeypatch.context() as patch:
        patch.setattr("lib.queue.BUSY_TIMEOUT_SECONDS", 0.05)
        patch.setattr(qa_cloud, "record_job_event", record_while_locked)
        _poll_at(lab, start + 300)
    lab.tick(3)

    assert [row[3:5] for row in lab.lanes()] == [("dropped", "evidence-refused"), ("reported", None)]
    assert lab.header()["result"] == "PASS"
    assert len(lab.launched()) == 2
    assert any("qa-deadline-evidence" in line and "database is locked" in line for line in lab.logs)


@pytest.mark.parametrize("_qa_runner_backend", ["fake"], indirect=True)
def test_ordinary_timeout_restarts_with_unread_deadline_evidence(tmp_path: Path) -> None:
    lab = Lab(tmp_path, lanes=1)
    lab.enqueue(ids=1)
    lab.silent.add((0, 1))
    start = lab.run.now[0]
    lab.worker.tick()

    lab.storage.fail.append(StorageError("result unavailable"))
    lab.storage.fetched.clear()
    _poll_at(lab, start + 300)
    assert lab.fakes["claude-cloud"].stopped == [lab.agent_id(1)]
    assert not lab.storage.fetched
    assert not lab.posted

    prefix = "qa/factory/run-784-claude-cloud/lane-1/"
    lab.run.now[0] += 30
    _upload_pass_bundle(lab, prefix)
    lab.worker = lab.new_worker()
    lab.worker.tick()

    assert _deadline_events(lab) == ["result=unreadable; bundle=unreadable", "result=late +30s; bundle=late +30s"]
    assert lab.storage.fetched == [prefix + VERDICT_NAME, prefix + "live/heartbeat/attempt-1.txt"]
    assert [row[3:5] for row in lab.lanes()] == [("timed-out", "no-result-in-time")]
    assert lab.header()["result"] == "BLOCKED"


@pytest.mark.parametrize("case", ["bundle", "partial", "verdict", "empty"])
def test_unconfirmed_timeout_stop_keeps_deadline_evidence(tmp_path: Path, case: str) -> None:
    lab = Lab(tmp_path, lanes=1)
    job = lab.enqueue(ids=1)
    lab.silent.add((0, 1))
    lab.worker.tick()
    assert [row[3:5] for row in lab.lanes()] == [("running", None)]

    prefix = "qa/factory/run-784-claude-cloud/lane-1/"
    if case == "bundle":
        lab.silent.clear()
    elif case == "partial":
        lab.silent.clear()
        lab.unbundled.add((0, 1))
    elif case == "verdict":
        lab.storage.objects[prefix + VERDICT_NAME] = json.dumps(
            {"run_id": "run-784-claude-cloud", "lane": 1, "commit": HEAD_A}
        ).encode()

    fake = lab.fakes["claude-cloud"]
    fake.stop_errors.extend(ConnectionError(f"reset-{n}") for n in range(3))
    heartbeat_before = lab.run.rows("SELECT last_activity_at FROM jobs WHERE id = ?", job)[0][0]
    lab.run.now[0] += 300
    lab.tick()

    expected_suffix = {"bundle": "bundle", "partial": "handover", "verdict": "handover", "empty": "empty"}[case]
    assert [row[3:5] for row in lab.lanes()] == [("running", f"timeout-stop-unconfirmed:{expected_suffix}")]
    assert lab.worker._open_count("claude-cloud") == 1
    assert lab.posted == {}
    assert len(lab.launched()) == 1
    heartbeat_after_deadline = lab.run.rows("SELECT last_activity_at FROM jobs WHERE id = ?", job)[0][0]
    assert heartbeat_after_deadline > heartbeat_before

    if case == "bundle":
        lab.storage.objects.clear()
        lab.silent.add((0, 1))
    else:
        _upload_pass_bundle(lab, prefix)

    lab.worker = lab.new_worker()
    lab.tick(2)

    assert [row[3:5] for row in lab.lanes()] == [("running", f"timeout-stop-unconfirmed:{expected_suffix}")]
    assert lab.worker._open_count("claude-cloud") == 1
    assert lab.posted == {}
    assert len(lab.launched()) == 1
    unconfirmed_events = lab.run.rows(
        "SELECT detail FROM job_events WHERE job_id = ? AND event = 'qa-stop-unconfirmed'", job
    )
    assert len(unconfirmed_events) == 3
    assert all("lane 1 (" in detail for (detail,) in unconfirmed_events)

    lab.worker = lab.new_worker()
    lab.tick()

    assert lab.worker._open_count("claude-cloud") == 0
    assert len(lab.launched()) == 1
    assert fake.stopped == [lab.agent_id(1)]
    confirmed_events = lab.run.rows(
        "SELECT detail FROM job_events WHERE job_id = ? AND event = 'qa-stop-confirmed'", job
    )
    assert len(confirmed_events) == 1
    assert confirmed_events[0][0].endswith(f": {expected_suffix}")

    evidence_folder = lane_dir(lab.root, REPO, "784", "run-784-claude-cloud", 1)
    if case == "bundle":
        assert [row[3:5] for row in lab.lanes()] == [("reported", None)]
        assert lab.header()["result"] == "PASS"
        assert evidence_folder.exists()
    elif case == "partial":
        assert [row[3:5] for row in lab.lanes()] == [("timed-out", "handover-timeout")]
        saved_result = json.loads(lab.run.rows("SELECT result FROM qa_lanes")[0][0])
        assert saved_result["status"] == "PASS"
        assert saved_result["scenarios"][0]["result"] == "verified"
        assert lab.header()["result"] == "BLOCKED"
        assert "result uploaded, evidence bundle missing" in lab.only_comment()
        assert not evidence_folder.exists()
    elif case == "verdict":
        assert [row[3:5] for row in lab.lanes()] == [("timed-out", "handover-timeout")]
        assert lab.run.rows("SELECT result FROM qa_lanes") == [(None,)]
        assert lab.header()["result"] == "BLOCKED"
        assert "verdict checkpoint uploaded, result missing" in lab.only_comment()
        assert not evidence_folder.exists()
    else:
        assert [row[3:5] for row in lab.lanes()] == [("timed-out", "no-result-in-time")]
        assert lab.run.rows("SELECT result FROM qa_lanes") == [(None,)]
        assert lab.header()["result"] == "BLOCKED"
        assert not evidence_folder.exists()


@pytest.mark.parametrize("_qa_runner_backend", ["fake"], indirect=True)
def test_stop_retry_budget_flags_attention_and_reconciles_once(tmp_path: Path) -> None:
    lab = Lab(tmp_path, lanes=2, runners=("claude-cloud", "cursor-cloud"), gate="block")
    job = lab.enqueue(ids=2)
    lab.silent.add((0, 1))
    lab.tick()
    fake = lab.fakes["claude-cloud"]
    fake.stop_errors.append(ConnectionError("reset"))
    lab.run.now[0] += 300
    lab.tick()
    assert [row[3:5] for row in lab.lanes()] == [
        ("running", "timeout-stop-unconfirmed:empty"), ("reported", None),
    ]
    assert fake.stopped == [lab.agent_id(2)]

    fake.stop_errors.extend(ConnectionError("reset") for _ in range(5))
    lab.tick(2)
    lab.worker = lab.new_worker()
    lab.tick()
    assert _circuit_flags(lab) == []
    fifth = lab.run.now[0]
    lab.tick()
    [(repo, runner, detail, raised)] = _circuit_flags(lab)
    assert (repo, runner, raised) == (REPO, "claude-cloud", fifth)
    assert "run-784-claude-cloud" in detail and "lane 1" in detail and "5 unconfirmed stops" in detail
    assert "capacity" in detail and "300s" in detail
    assert lab.run.rows("SELECT * FROM qa_runner_backoff") == []

    lab.worker = lab.new_worker()
    posts = _counting_posts(lab)
    lab.tick(3)
    sixth = fifth + BACKOFF_SECONDS
    _poll_at(lab, sixth - 1)
    assert len(fake.stop_errors) == 1
    assert lab.run.rows("SELECT state, last_activity_at FROM jobs WHERE id = ?", job) == [("running", sixth - 1)]
    _poll_at(lab, sixth)
    assert not fake.stop_errors
    _poll_at(lab, sixth + BACKOFF_SECONDS - 1)
    assert _circuit_flags(lab)[0][3] == fifth
    assert lab.worker._open_count("claude-cloud") == 1
    assert not posts and not lab.posted

    _poll_at(lab, sixth + BACKOFF_SECONDS)
    lab.tick(3)
    assert _circuit_flags(lab) == []
    assert lab.worker._open_count("claude-cloud") == 0
    assert lab.lanes()[0][3:5] == ("timed-out", "no-result-in-time")
    assert fake.stopped == [lab.agent_id(2), lab.agent_id(1)]
    assert lab.run.rows(
        "SELECT event, COUNT(*) FROM job_events WHERE job_id = ? AND event LIKE 'qa-stop-%' GROUP BY event ORDER BY event",
        job,
    ) == [("qa-stop-confirmed", 1), ("qa-stop-unconfirmed", 6)]
    assert len(lab.launched()) == 2
    assert len(posts) == 1 and lab.header()["result"] == "BLOCKED"


@pytest.mark.parametrize("_qa_runner_backend", ["fake"], indirect=True)
def test_stop_retry_budget_is_per_lane_and_survives_a_healthy_run(tmp_path: Path) -> None:
    lab = Lab(tmp_path, lanes=2)
    lab.enqueue(ids=2)
    lab.silent.update({(0, 1), (1, 1)})
    lab.tick(2)
    lab.run.now[0] += 300
    fake = lab.fakes["claude-cloud"]
    fake.stop_errors.extend(ConnectionError("reset") for _ in range(10))
    lab.tick(4)
    assert _circuit_flags(lab) == []
    lab.tick()
    assert len(_circuit_flags(lab)) == 1
    lab.silent.clear()
    lab.enqueue(ids=1, ticket="785")
    lab.tick(2)
    assert lab.header()["result"] == "PASS"
    assert lab.worker._open_count("claude-cloud") == 2
    assert len(_circuit_flags(lab)) == 1

    fake.stop_errors.append(ConnectionError("reset"))
    lab.run.now[0] += BACKOFF_SECONDS
    lab.tick()
    assert lab.worker._open_count("claude-cloud") == 1
    assert "lane 1" in _circuit_flags(lab)[0][2]
    lab.run.now[0] += BACKOFF_SECONDS
    lab.tick()
    assert _circuit_flags(lab) == []
    assert len(lab.posted) == 2


@pytest.mark.parametrize("_qa_runner_backend", ["fake"], indirect=True)
def test_stop_retry_budget_replays_confirmation_after_interrupted_close(tmp_path: Path) -> None:
    lab = Lab(tmp_path, lanes=1)
    lab.enqueue(ids=1)
    lab.silent.add((0, 1))
    lab.tick()
    fake = lab.fakes["claude-cloud"]
    fake.stop_errors.extend(ConnectionError("reset") for _ in range(5))
    lab.run.now[0] += 300
    lab.tick(5)
    with lab.run.queue.connect() as connection:
        connection.execute(
            "CREATE TRIGGER interrupt_close BEFORE UPDATE OF state ON qa_lanes "
            "BEGIN SELECT RAISE(FAIL, 'interrupted'); END"
        )
    lab.run.now[0] += BACKOFF_SECONDS
    lab.tick()
    assert fake.stopped == [lab.agent_id(1)]
    assert lab.lanes()[0][3] == "running"
    assert not lab.posted
    with lab.run.queue.connect() as connection:
        connection.execute("DROP TRIGGER interrupt_close")
    fake.stop_errors.append(ConnectionError("unexpected second stop"))
    lab.worker = lab.new_worker()
    lab.tick(2)
    assert len(fake.stop_errors) == 1
    assert lab.run.rows("SELECT COUNT(*) FROM job_events WHERE event = 'qa-stop-confirmed'") == [(1,)]
    assert lab.lanes()[0][3:5] == ("timed-out", "no-result-in-time")
    assert lab.header()["result"] == "BLOCKED"


@pytest.mark.parametrize("_qa_runner_backend", ["fake"], indirect=True)
def test_stop_retry_budget_on_cancellation_preserves_launch_circuit(tmp_path: Path) -> None:
    lab = Lab(tmp_path, lanes=1, gate="block")
    _ready_thread(lab)
    lab.silent.add((0, 1))
    lab.tick()
    lab.run.now[0] += 300
    fake = lab.fakes["claude-cloud"]
    fake.stop_errors.extend(ConnectionError("reset") for _ in range(5))
    lab.tick(5)
    assert len(_circuit_flags(lab)) == 1
    _open_circuit(lab, "claude-cloud")
    _cancel_by_new_head(lab)
    lab.tick()
    assert lab.worker._open_count("claude-cloud") == 1
    lab.run.now[0] += BACKOFF_SECONDS
    lab.tick(2)
    assert [row[3] for row in lab.lanes()] == ["cancelled"]
    assert fake.stopped == [lab.agent_id(1)]
    assert not lab.posted
    assert "5 consecutive" in _circuit_flags(lab)[0][2]


@pytest.mark.parametrize("_qa_runner_backend", ["fake"], indirect=True)
def test_unconfirmed_timeout_stop_defers_refused_relaunch(tmp_path: Path) -> None:
    lab = Lab(tmp_path, lanes=1)
    lab.enqueue(ids=1)
    lab.silent.add((0, 1))
    lab.worker.tick()

    lab.silent.clear()
    lab.malformed_bundle.add((0, 1))
    fake = lab.fakes["claude-cloud"]
    fake.stop_errors.extend(ConnectionError("reset") for _ in range(2))
    lab.run.now[0] += 300
    lab.tick()

    assert [row[3:5] for row in lab.lanes()] == [("running", "timeout-stop-unconfirmed:refused")]
    assert len(lab.launched()) == 1
    assert lab.worker._open_count("claude-cloud") == 1
    assert lab.posted == {}

    lab.worker = lab.new_worker()
    lab.tick()
    assert [row[3:5] for row in lab.lanes()] == [("running", "timeout-stop-unconfirmed:refused")]
    assert len(lab.launched()) == 1

    lab.worker = lab.new_worker()
    lab.tick()
    assert [row[3:5] for row in lab.lanes()] == [
        ("dropped", "evidence-refused"),
        ("launching", None),
    ]
    assert fake.stopped == [lab.agent_id(1)]


@pytest.mark.parametrize("_qa_runner_backend", ["fake"], indirect=True)
def test_unconfirmed_timeout_stop_retries_unread_storage_fault(tmp_path: Path) -> None:
    lab = Lab(tmp_path, lanes=1)
    lab.enqueue(ids=1)
    lab.silent.add((0, 1))
    lab.tick()

    fake = lab.fakes["claude-cloud"]
    fake.stop_errors.extend(ConnectionError("reset") for _ in range(2))
    lab.storage.fail.append(StorageError("HTTP 503"))
    lab.run.now[0] += 300
    lab.tick()

    assert [row[3:5] for row in lab.lanes()] == [("running", "timeout-stop-unconfirmed:unread")]
    assert lab.posted == {}

    lab.worker = lab.new_worker()
    lab.tick()
    assert [row[3:5] for row in lab.lanes()] == [("running", "timeout-stop-unconfirmed:empty")]

    _upload_pass_bundle(lab, "qa/factory/run-784-claude-cloud/lane-1/")

    lab.worker = lab.new_worker()
    lab.tick()
    assert [row[3:5] for row in lab.lanes()] == [("timed-out", "no-result-in-time")]
    assert lab.header()["result"] == "BLOCKED"
    assert not lane_dir(lab.root, REPO, "784", "run-784-claude-cloud", 1).exists()


@pytest.mark.parametrize("_qa_runner_backend", ["fake"], indirect=True)
@pytest.mark.parametrize("runner", ["claude-cloud", "cursor-cloud"])
def test_unconfirmed_timeout_stop_observes_private_milestone_without_closing(
    tmp_path: Path, replay_root: Path, runner: str
) -> None:
    from tests.test_qa_cloud_checkpoints import note

    lab = Lab(tmp_path, lanes=1, runners=(runner,))
    env = {telemetry.REPLAY_ROOT_ENV: str(replay_root), "ORCH_QA_PROGRESS_ROOT": str(replay_root)}
    lab.worker.environ = env
    lab.enqueue(ids=1, runner=runner)
    lab.silent.add((0, 1))
    start = lab.run.now[0]
    lab.tick()

    fake = lab.fakes[runner]
    fake.stop_errors.extend(ConnectionError("reset") for _ in range(2))
    lab.run.now[0] = start + 300
    lab.tick()

    assert [row[3:5] for row in lab.lanes()] == [("running", "timeout-stop-unconfirmed:empty")]
    assert lab.worker._open_count(runner) == 1
    assert any(prefix.endswith(LIVE_DIR) for prefix in lab.storage.listed)
    assert lab.posted == {}
    [saved] = load_progress(lab.run.queue.path.parent / "qa-progress")
    assert saved["reached"] == "RUNNER_ACCEPTED"
    assert saved["observer"] == "available"

    lab.storage.objects[_first_live_key(runner, "s-1.json")] = note("s-1", "late checkpoint")
    lab.worker = lab.new_worker()
    lab.worker.environ = env
    lab.tick()
    lab.worker.stream_activity()
    assert [row[3:5] for row in lab.lanes()] == [("running", "timeout-stop-unconfirmed:empty")]

    lab.tick()
    assert [row[3:5] for row in lab.lanes()] == [("timed-out", "no-result-in-time")]
    assert lab.header()["result"] == "BLOCKED"
    assert any("stalled at accepted-without-checkpoint;" in line for line in lab.logs)


@pytest.mark.parametrize("_qa_runner_backend", ["fake"], indirect=True)
@pytest.mark.parametrize(
    ("fault", "stop_errors", "verdict_fail_on_confirm"),
    [
        ("verdict", 2, False),
        ("verdict", 1, False),
        ("verdict", 1, True),
        ("verdict-present", 2, False),
        ("result", 2, False),
        ("result", 1, False),
    ],
)
def test_unconfirmed_timeout_stop_storage_fault_excludes_late_pass(
    tmp_path: Path, fault: str, stop_errors: int, verdict_fail_on_confirm: bool
) -> None:
    lab = Lab(tmp_path, lanes=1)
    lab.enqueue(ids=1)
    lab.silent.add((0, 1))
    lab.tick()

    prefix = "qa/factory/run-784-claude-cloud/lane-1/"
    fake = lab.fakes["claude-cloud"]
    fake.stop_errors.extend(ConnectionError(f"reset-{n}") for n in range(stop_errors))

    orig_fetch = lab.storage.fetch
    verdict_failures = 2 if verdict_fail_on_confirm else 1
    result_failures = 1 if fault == "result" else 0
    if fault == "result":
        lab.storage.objects[prefix + RESULT_NAME] = b"unreadable"

    def flaky_fetch(key: str, dest: Path, max_bytes: int) -> bool:
        nonlocal verdict_failures, result_failures
        if key.endswith(RESULT_NAME) and result_failures > 0:
            result_failures -= 1
            raise StorageError("HTTP 503")
        if key.endswith(VERDICT_NAME) and fault in ("verdict", "verdict-present") and verdict_failures > 0:
            verdict_failures -= 1
            raise StorageError("HTTP 503")
        return orig_fetch(key, dest, max_bytes)

    lab.storage.fetch = flaky_fetch  # type: ignore[method-assign]
    lab.run.now[0] += 300
    lab.tick()

    expected_initial = "timeout-stop-unconfirmed:unread" if fault == "result" else "timeout-stop-unconfirmed:no-result"
    assert [row[3:5] for row in lab.lanes()] == [("running", expected_initial)]
    assert lab.posted == {}

    if fault == "verdict-present":
        lab.storage.objects[prefix + VERDICT_NAME] = json.dumps(
            {"run_id": "run-784-claude-cloud", "lane": 1, "commit": HEAD_A}
        ).encode()
        [(started,)] = lab.run.rows("SELECT started_at FROM qa_lanes")
        lab.storage.stamp(prefix + VERDICT_NAME, started + 60)
    _upload_pass_bundle(lab, prefix)

    lab.worker = lab.new_worker()
    lab.tick()

    if stop_errors == 2:
        expected_retry = "timeout-stop-unconfirmed:handover" if fault == "verdict-present" else "timeout-stop-unconfirmed:empty"
        assert [row[3:5] for row in lab.lanes()] == [("running", expected_retry)]
        assert lab.posted == {}
        lab.tick()
    elif verdict_fail_on_confirm:
        assert [row[3:5] for row in lab.lanes()] == [("running", "timeout-no-result-intake")]
        assert fake.stopped == [lab.agent_id(1)]
        assert lab.posted == {}
        lab.worker = lab.new_worker()
        lab.tick()

    if fault == "verdict-present":
        assert [row[3:5] for row in lab.lanes()] == [("timed-out", "handover-timeout")]
        assert "verdict checkpoint uploaded, result missing" in lab.only_comment()
    else:
        assert [row[3:5] for row in lab.lanes()] == [("timed-out", "no-result-in-time")]
    assert lab.header()["result"] == "BLOCKED"
    assert fake.stopped == [lab.agent_id(1)]
    assert not lane_dir(lab.root, REPO, "784", "run-784-claude-cloud", 1).exists()


@pytest.mark.parametrize("_qa_runner_backend", ["fake"], indirect=True)
def test_unconfirmed_timeout_stop_owes_first_timeout_poll_only(tmp_path: Path, replay_root: Path) -> None:
    activity = Activity()
    lab = streaming_lab(tmp_path, replay_root, activity)
    lab.enqueue(ids=1)
    lab.silent.add((0, 1))
    lab.worker.tick()
    started = lab.run.rows("SELECT started_at FROM qa_lanes")[0][0]

    fake = lab.fakes["claude-cloud"]
    fake.stop_errors.extend(ConnectionError(f"reset-{n}") for n in range(2))
    lab.run.now[0] = started + 300
    lab.worker.tick()
    assert [row[3:5] for row in lab.lanes()] == [("running", "timeout-stop-unconfirmed:empty")]

    lab.worker.stream_activity()
    assert activity.calls == 2

    lab.worker.tick()
    assert [row[3:5] for row in lab.lanes()] == [("running", "timeout-stop-unconfirmed:empty")]
    lab.worker.stream_activity()
    assert activity.calls == 2


@pytest.mark.parametrize("_qa_runner_backend", ["fake"], indirect=True)
@pytest.mark.parametrize("restart", [False, True], ids=["continuous", "restart"])
@pytest.mark.parametrize(
    ("variant", "stop_errors"),
    [
        ("partial", 2),
        ("partial-verdict", 2),
        ("partial-late-bundle", 2),
        ("partial-late-bundle", 1),
        ("rejected-result", 2),
    ],
)
def test_unconfirmed_timeout_stop_bundle_storage_fault_preserves_result(
    tmp_path: Path, variant: str, stop_errors: int, restart: bool
) -> None:
    lab = Lab(tmp_path, lanes=1, gate="block")
    lab.enqueue(ids=1)
    lab.silent.add((0, 1))
    lab.worker.tick()

    prefix = "qa/factory/run-784-claude-cloud/lane-1/"
    lab.silent.clear()
    lab.unbundled.add((0, 1))
    lab.storage.objects[prefix + BUNDLE_NAME] = b"unreadable"
    if variant == "partial-verdict":
        lab.storage.objects[prefix + VERDICT_NAME] = json.dumps(
            {"run_id": "run-784-claude-cloud", "lane": 1, "commit": HEAD_A}
        ).encode()
    elif variant == "partial-late-bundle":
        lab.head_outcome["s-1"] = "inconclusive"
    elif variant == "rejected-result":
        lab.broken[(0, 1)] = lambda result: result.__setitem__("commit", "0" * 40)

    fake = lab.fakes["claude-cloud"]
    fake.stop_errors.extend(ConnectionError(f"reset-{n}") for n in range(stop_errors))

    orig_fetch = lab.storage.fetch
    bundle_failures = 1

    def flaky_fetch(key: str, dest: Path, max_bytes: int) -> bool:
        nonlocal bundle_failures
        if key.endswith(BUNDLE_NAME) and bundle_failures > 0:
            bundle_failures -= 1
            lab.storage.objects.pop(key)
            raise StorageError("HTTP 503")
        return orig_fetch(key, dest, max_bytes)

    lab.storage.fetch = flaky_fetch  # type: ignore[method-assign]
    lab.run.now[0] += 300
    lab.tick()

    deadline_result = json.loads(lab.storage.objects[prefix + RESULT_NAME])
    assert bundle_failures == 0
    lab.storage.fetch = orig_fetch  # type: ignore[method-assign]
    if variant == "partial-late-bundle":
        _upload_pass_bundle(lab, prefix)

    if variant == "rejected-result":
        assert [row[3:5] for row in lab.lanes()] == [("running", "timeout-stop-unconfirmed:refused:wrong-commit")]
        assert lab.posted == {}
        for _ in range(stop_errors):
            if restart:
                lab.worker = lab.new_worker()
            lab.tick()
        assert [row[3:5] for row in lab.lanes()] == [
            ("dropped", "wrong-commit"),
            ("launching", None),
        ]
        assert fake.stopped == [lab.agent_id(1)]
        return

    assert [row[3:5] for row in lab.lanes()] == [("running", "timeout-stop-unconfirmed:unread")]
    assert json.loads(lab.run.rows("SELECT result FROM qa_lanes")[0][0]) == deadline_result
    assert lab.posted == {}

    if stop_errors == 2:
        if restart:
            lab.worker = lab.new_worker()
        lab.tick()
        assert [row[3:5] for row in lab.lanes()] == [("running", "timeout-stop-unconfirmed:handover")]
        assert json.loads(lab.run.rows("SELECT result FROM qa_lanes")[0][0]) == deadline_result
        assert lab.posted == {}

    if restart:
        lab.worker = lab.new_worker()
    lab.tick()

    assert [row[3:5] for row in lab.lanes()] == [("timed-out", "handover-timeout")]
    assert json.loads(lab.run.rows("SELECT result FROM qa_lanes")[0][0]) == deadline_result
    assert lab.header()["result"] == "BLOCKED"
    assert "result uploaded, evidence bundle missing" in lab.only_comment()
    assert "verdict checkpoint uploaded, result missing" not in lab.only_comment()
    assert fake.stopped == [lab.agent_id(1)]
    assert not lane_dir(lab.root, REPO, "784", "run-784-claude-cloud", 1).exists()


@pytest.mark.parametrize("_qa_runner_backend", ["fake"], indirect=True)
@pytest.mark.parametrize("case", ["normal", "transient", "superseded", "healthy", "replay-fault"])
def test_timeout_stop_parity(
    tmp_path: Path, replay_root: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    def _normal_timeout(case_dir: Path) -> tuple[list[tuple[str, str | None]], str]:
        base = Lab(case_dir, lanes=1)
        base_job = base.enqueue(ids=2)
        base.silent.add((0, 1))
        base.tick(9)
        assert base.posted == {}
        base.tick(3)
        assert [row[3:5] for row in base.lanes()] == [("timed-out", "no-result-in-time")]
        assert base.fakes["claude-cloud"].stopped == [base.agent_id(1)]
        assert base.worker._open_count("claude-cloud") == 0
        assert len(base.launched()) == 1
        assert len(base.posted) == 1
        assert base.header()["result"] == "BLOCKED"
        assert base.run.rows("SELECT event FROM job_events WHERE job_id = ? AND event LIKE 'qa-stop-%'", base_job) == []
        assert _circuit_flags(base) == []
        return [row[3:5] for row in base.lanes()], base.only_comment()

    if case == "normal":
        _normal_timeout(tmp_path)
        return

    if case == "transient":
        expected_lanes, expected_comment = _normal_timeout(tmp_path / "baseline")
        lab = Lab(tmp_path / "transient", lanes=1)
        job = lab.enqueue(ids=2)
        lab.silent.add((0, 1))
        lab.tick()
        fake = lab.fakes["claude-cloud"]
        fake.stop_errors.append(ConnectionError("reset"))
        lab.run.now[0] += 300
        lab.tick()

        assert [row[3:5] for row in lab.lanes()] == [("running", "timeout-stop-unconfirmed:empty")]
        assert lab.worker._open_count("claude-cloud") == 1
        assert fake.stopped == []
        assert lab.posted == {}
        assert len(lab.launched()) == 1
        assert _circuit_flags(lab) == []

        lab.tick()
        assert [row[3:5] for row in lab.lanes()] == expected_lanes
        assert lab.only_comment() == expected_comment
        assert lab.worker._open_count("claude-cloud") == 0
        assert fake.stopped == [lab.agent_id(1)]
        assert len(lab.launched()) == 1
        assert len(lab.posted) == 1
        assert lab.header()["result"] == "BLOCKED"
        assert lab.run.rows(
            "SELECT event, COUNT(*) FROM job_events WHERE job_id = ? AND event LIKE 'qa-stop-%' GROUP BY event ORDER BY event",
            job,
        ) == [("qa-stop-confirmed", 1), ("qa-stop-unconfirmed", 1)]
        assert _circuit_flags(lab) == []
        return

    if case == "superseded":
        lab = Lab(tmp_path, lanes=1, cap=1, gate="block")
        old_run = _ready_thread(lab)
        [(old_job,)] = lab.run.rows("SELECT id FROM jobs WHERE action = 'qa' AND head = ?", HEAD_A)
        lab.silent.add((0, 1))
        lab.tick()
        assert [row[3:5] for row in lab.lanes()] == [("running", None)]

        fake = lab.fakes["claude-cloud"]
        fake.stop_errors.extend(ConnectionError(f"reset-{n}") for n in range(2))
        lab.run.now[0] += 300
        lab.tick()
        assert lab.run.rows("SELECT state, reason FROM qa_lanes WHERE run_id = ?", old_run) == [
            ("running", "timeout-stop-unconfirmed:empty")
        ]
        assert lab.worker._open_count("claude-cloud") == 1
        assert lab.posted == {}

        lab.run.post("r2", ready(HEAD_B, "2/3", body=scenarios("qa-1", "qa-2", pack="demo")), head=HEAD_B)
        lab.run.poll()
        lab.current_head = HEAD_B
        lab.silent.clear()

        lab.tick()
        assert lab.run.rows("SELECT state, reason FROM qa_lanes WHERE run_id = ?", old_run) == [
            ("running", "timeout-stop-unconfirmed:empty")
        ]
        assert lab.worker._open_count("claude-cloud") == 1
        assert len(lab.launched()) == 1
        assert lab.run.rows("SELECT state FROM jobs WHERE action = 'qa' AND head = ?", HEAD_A) == [("failed",)]
        assert lab.run.rows("SELECT state FROM jobs WHERE action = 'qa' AND head = ?", HEAD_B) == [("queued",)]
        assert lab.posted == {}

        lab.tick()
        assert lab.run.rows("SELECT state, reason FROM qa_lanes WHERE run_id = ?", old_run) == [("cancelled", None)]
        assert fake.stopped == [lab.agent_id(1)]
        assert lab.posted == {}
        [(confirmed,)] = lab.run.rows(
            "SELECT detail FROM job_events WHERE job_id = ? AND event = 'qa-stop-confirmed'", old_job
        )
        assert confirmed.endswith(": cancelled")

        lab.tick(2)
        [(new_run,)] = lab.run.rows("SELECT run_id FROM qa_runs WHERE head = ?", HEAD_B)
        assert lab.run.rows("SELECT state, reason FROM qa_lanes WHERE run_id = ?", new_run) == [("reported", None)]
        assert [lane.commits[0] for lane in lab.launched()] == [HEAD_A, HEAD_B]
        assert len(lab.posted) == 1
        assert lab.header()["head"] == HEAD_B
        assert lab.header()["result"] == "PASS"
        assert lab.worker._open_count("claude-cloud") == 0
        assert _circuit_flags(lab) == []
        return

    if case == "healthy":
        lab = Lab(tmp_path, lanes=1)
        job = lab.enqueue(ids=2)
        lab.tick(2)
        assert [row[3:5] for row in lab.lanes()] == [("reported", None)]
        assert lab.worker._open_count("claude-cloud") == 0
        assert len(lab.launched()) == 1
        assert lab.fakes["claude-cloud"].stopped == [lab.agent_id(1)]
        assert len(lab.posted) == 1
        assert lab.header()["result"] == "PASS"
        assert lab.run.rows("SELECT event FROM job_events WHERE job_id = ? AND event LIKE 'qa-stop-%'", job) == []
        assert _circuit_flags(lab) == []
        return

    def _fail_list(prefix: str) -> list[str]:
        raise StorageError("replay unavailable")

    baseline = Lab(tmp_path / "baseline", lanes=1)
    baseline.worker.environ = {telemetry.REPLAY_ROOT_ENV: str(replay_root)}
    baseline.enqueue(ids=2)
    baseline.silent.add((0, 1))
    baseline.tick()
    baseline.storage.fail.append(StorageError("HTTP 503"))
    monkeypatch.setattr(baseline.storage, "list_keys", _fail_list)
    baseline.run.now[0] += 300
    baseline.tick()
    assert [row[3:5] for row in baseline.lanes()] == [("running", "timeout-no-result-intake")]
    assert baseline.fakes["claude-cloud"].stopped == [baseline.agent_id(1)]
    assert baseline.posted == {}
    baseline.tick()
    assert [row[3:5] for row in baseline.lanes()] == [("timed-out", "no-result-in-time")]
    assert baseline.header()["result"] == "BLOCKED"
    [saved_base] = load_progress(baseline.run.queue.path.parent / "qa-progress")
    assert (saved_base["reached"], saved_base["observer"]) == ("RUNNER_ACCEPTED", "unavailable")
    assert any("stalled at accepted-observer-unavailable;" in line for line in baseline.logs)

    for child in (replay_root / "qa").iterdir():
        if child.is_dir():
            shutil.rmtree(child)
        else:
            child.unlink()

    lab = Lab(tmp_path / "faulted", lanes=1)
    lab.worker.environ = {telemetry.REPLAY_ROOT_ENV: str(replay_root)}
    job = lab.enqueue(ids=2)
    lab.silent.add((0, 1))
    lab.tick()
    fake = lab.fakes["claude-cloud"]
    fake.stop_errors.extend(ConnectionError(f"reset-{n}") for n in range(2))
    lab.storage.fail.append(StorageError("HTTP 503"))
    monkeypatch.setattr(lab.storage, "list_keys", _fail_list)
    lab.run.now[0] += 300
    lab.tick()

    assert [row[3:5] for row in lab.lanes()] == [("running", "timeout-stop-unconfirmed:unread")]
    assert lab.worker._open_count("claude-cloud") == 1
    assert fake.stopped == []
    assert lab.posted == {}

    lab.tick()
    assert [row[3:5] for row in lab.lanes()] == [("running", "timeout-stop-unconfirmed:empty")]
    assert lab.worker._open_count("claude-cloud") == 1
    assert fake.stopped == []
    assert lab.posted == {}
    [saved_during] = load_progress(lab.run.queue.path.parent / "qa-progress")
    assert (saved_during["reached"], saved_during["observer"]) == ("RUNNER_ACCEPTED", "unavailable")

    lab.tick()
    assert [row[3:5] for row in lab.lanes()] == [row[3:5] for row in baseline.lanes()]
    assert lab.only_comment() == baseline.only_comment()
    assert lab.header()["result"] == "BLOCKED"
    assert lab.worker._open_count("claude-cloud") == 0
    assert fake.stopped == [lab.agent_id(1)]
    assert len(lab.launched()) == 1
    [saved_after] = load_progress(lab.run.queue.path.parent / "qa-progress")
    assert (saved_after["reached"], saved_after["observer"]) == (saved_base["reached"], saved_base["observer"])
    assert any("stalled at accepted-observer-unavailable;" in line for line in lab.logs)
    assert lab.run.rows(
        "SELECT event, COUNT(*) FROM job_events WHERE job_id = ? AND event LIKE 'qa-stop-%' GROUP BY event ORDER BY event",
        job,
    ) == [("qa-stop-confirmed", 1), ("qa-stop-unconfirmed", 2)]
    assert _circuit_flags(lab) == []


_SYNTHETIC_POOL_KEY = b"\x5a" * 32


def _wrap_launch_served_by(fake: Any, served_by: Any) -> None:
    orig_launch = fake.launch

    def launch(lane: Lane) -> Launched:
        launched = orig_launch(lane)
        return replace(launched, served_by=served_by)

    fake.launch = launch


@pytest.mark.parametrize("_qa_runner_backend", ["fake"], indirect=True)
def test_pool_member_reaches_progress_without_leaking(tmp_path: Path, replay_root: Path) -> None:
    from tests.test_qa_cloud_checkpoints import note, png

    labels = claude_cloud._pool_labels(
        _SYNTHETIC_POOL_KEY,
        REPO,
        "staging",
        ["syn-member-a", "syn-member-b"],
    )
    label = labels["syn-member-a"]
    other_label = labels["syn-member-b"]
    sentinels = (
        "syn-member-a",
        "syn-member-b",
        "prov-raw-77",
        "/syn/home/a/.claude",
        "https://syn.invalid/a",
        "SYN-TRANSCRIPT",
        _SYNTHETIC_POOL_KEY.hex(),
    )

    lab = Lab(tmp_path, lanes=1, runners=("claude-cloud",))
    lab.worker.environ = {telemetry.REPLAY_ROOT_ENV: str(replay_root)}
    fake = lab.fakes["claude-cloud"]
    assert isinstance(fake, FakeRunner)
    _wrap_launch_served_by(fake, label)

    lab.enqueue(ids=1, runner="claude-cloud")
    lab.silent.add((0, 1))
    lab.tick()

    [(run_id,)] = lab.run.rows("SELECT run_id FROM qa_lanes")
    checkpoint_prefix = lane_prefix(REPO, run_id, 1) + "live/qa-1"
    sentinel_blob = " ".join(sentinels)
    lab.storage.objects[checkpoint_prefix + ".png"] = png()
    lab.storage.objects[checkpoint_prefix + ".json"] = note("qa-1", sentinel_blob)
    lab.worker.stream_activity()

    lab.run.now[0] += 300
    lab.tick()

    qa_lane_rows = lab.run.rows("SELECT * FROM qa_lanes")
    assert len(qa_lane_rows) == 1
    [(attempt_no, agent_id, agent_url)] = lab.run.rows("SELECT attempt, agent_id, agent_url FROM qa_lanes")
    assert attempt_no == 1
    assert any("stalled at" in line for line in lab.logs)

    progress_dir = lab.run.queue.path.parent / "qa-progress"
    progress_files = sorted(progress_dir.glob("*.json"))
    assert len(progress_files) == 1
    progress_raw = json.loads(progress_files[0].read_text(encoding="utf-8"))
    assert progress_raw["pool_member"] == label

    other_progress_text = json.dumps({k: v for k, v in progress_raw.items() if k != "pool_member"}, sort_keys=True)
    qa_lanes_text = json.dumps(qa_lane_rows)
    posted_text = json.dumps(lab.posted, sort_keys=True)
    header_text = json.dumps(lab.header(), sort_keys=True)
    brief_text = "\n".join(lane.brief for lane in lab.launched())
    telemetry_rows = lane_telemetry(lab)
    assert len(telemetry_rows) == 1
    telemetry_text = json.dumps(telemetry_rows)

    [(started_at,)] = lab.run.rows("SELECT MIN(started_at) FROM qa_lanes")
    lanes = lab.run.rows(
        "SELECT lane_id, kind, slice, commit_sha, runner, started_at, finished_at, state, reason, activity_polls "
        "FROM qa_lanes"
    )
    observations = [
        {
            "lane_id": lid, "repo": REPO, "pr": 833, "kind": kind, "slice": lane_slice, "head": head,
            "runner": runner, "started_at": s_at, "finished_at": f_at, "at": f_at,
            "state": state, "reason": reason, "activity_polls": polls,
        }
        for lid, kind, lane_slice, head, runner, s_at, f_at, state, reason, polls in lanes
    ]
    diagnosis = build_diagnosis(
        observations,
        load_progress(progress_dir),
        repo=REPO,
        since=datetime.fromtimestamp(started_at - 3600, timezone.utc),
        until=datetime.fromtimestamp(lab.run.now[0] + 1, timezone.utc),
    )
    assert diagnosis.runners["claude-cloud"].stage_counts == {"checkpoint-without-bundle": 1}
    diagnosis_text = render_text(diagnosis) + "\n" + json.dumps(report_to_dict(diagnosis), sort_keys=True)
    logs_text = "\n".join(lab.logs)

    forbidden_everywhere = (label, other_label, *sentinels)
    surfaces = {
        "other_progress_fields": other_progress_text,
        "logs": logs_text,
        "qa_lanes": qa_lanes_text,
        "posted": posted_text,
        "header": header_text,
        "brief": brief_text,
        "telemetry": telemetry_text,
        "diagnosis": diagnosis_text,
    }
    for surface_name, text in surfaces.items():
        for token in forbidden_everywhere:
            assert token not in text, f"{token!r} leaked into {surface_name}"

    progress_bytes = progress_files[0].read_bytes()
    assert _SYNTHETIC_POOL_KEY not in progress_bytes
    for token in (agent_id, agent_url, *sentinels):
        assert token not in progress_bytes.decode("utf-8")
        assert token not in logs_text
        assert token not in diagnosis_text
        assert token not in telemetry_text


def _pool_member_snapshot(lab: Lab) -> dict[str, object]:
    return {
        "qa_lanes": lab.run.rows(
            """
            SELECT slice, kind, lane_no, scenarios, commit_sha, base_commit, runner,
                   agent_id, agent_url, state, attempt, reason, result,
                   started_at, finished_at, launch_called_at, pack_keys, activity_polls
            FROM qa_lanes
            ORDER BY slice, attempt
            """
        ),
        "qa_runs": lab.run.rows("SELECT state, runner, result, cause, reason FROM qa_runs ORDER BY rowid"),
        "jobs": lab.run.rows("SELECT state, attempt FROM jobs ORDER BY rowid"),
        "moves": lab.run.rows("SELECT event, detail FROM job_events WHERE event = 'qa-runner-moved' ORDER BY rowid"),
        "launched": {
            name: [
                (lane.repo, lane.base_ref, lane.environment_name, lane.model, lane.commits, lane.brief)
                for lane in fake.launched
            ]
            for name, fake in sorted(lab.fakes.items())
        },
        "stopped": {name: list(fake.stopped) for name, fake in sorted(lab.fakes.items())},
        "posted": [(pr, body) for _, (pr, body) in sorted(lab.posted.items())],
        "result": lab.header()["result"],
    }


def _drive_pool_member_flows(
    tmp_path: Path,
    served_by: object,
    *,
    monkeypatch: pytest.MonkeyPatch,
    raise_sanitizer: bool = False,
) -> tuple[dict[str, object], list[str], dict[str, object], list[str], dict[str, object], list[str]]:
    def _setup(lab: Lab) -> None:
        fake = lab.fakes["claude-cloud"]
        assert isinstance(fake, FakeRunner)
        _wrap_launch_served_by(fake, served_by)

    with monkeypatch.context() as patch:
        if raise_sanitizer:
            def _boom(_value: object) -> None:
                raise RuntimeError("pool member sanitizer failed /syn/home/a/.claude")

            patch.setattr(qa_lane_progress, "_sanitize_pool_member", _boom)

        lab_timeout = Lab(tmp_path / "timeout", lanes=1)
        _setup(lab_timeout)
        lab_timeout.enqueue(ids=2)
        lab_timeout.silent.add((0, 1))
        lab_timeout.tick(9)
        assert lab_timeout.posted == {}
        lab_timeout.tick(3)
        timeout_snap = _pool_member_snapshot(lab_timeout)

        lab_pass = Lab(tmp_path / "pass", lanes=1)
        _setup(lab_pass)
        lab_pass.enqueue(ids=1)
        lab_pass.tick(2)
        pass_snap = _pool_member_snapshot(lab_pass)

        lab_retry = Lab(tmp_path / "retry", lanes=1, runners=("claude-cloud", "cursor-cloud"))
        _setup(lab_retry)
        lab_retry.enqueue(ids=1)
        lab_retry.broken[(0, 1)] = lambda result: result.pop("commit")
        lab_retry.tick(3)
        retry_snap = _pool_member_snapshot(lab_retry)

    return timeout_snap, lab_timeout.logs, pass_snap, lab_pass.logs, retry_snap, lab_retry.logs


@pytest.mark.parametrize("_qa_runner_backend", ["fake"], indirect=True)
@pytest.mark.parametrize(
    ("case", "served_by", "raise_sanitizer"),
    [
        ("valid", "VALID", False),
        ("path", "/syn/home/a/.claude", False),
        ("url", "https://syn.invalid/a", False),
        ("none", None, False),
        ("raise", "VALID", True),
    ],
)
def test_pool_member_failure_is_inert(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    case: str,
    served_by: object,
    raise_sanitizer: bool,
) -> None:
    valid_label = claude_cloud._pool_labels(
        _SYNTHETIC_POOL_KEY,
        REPO,
        "staging",
        ["syn-member-a", "syn-member-b"],
    )["syn-member-a"]
    actual_served_by = valid_label if served_by == "VALID" else served_by

    base_timeout, base_timeout_logs, base_pass, base_pass_logs, base_retry, base_retry_logs = (
        _drive_pool_member_flows(tmp_path / "baseline", None, monkeypatch=monkeypatch)
    )
    got_timeout, got_timeout_logs, got_pass, got_pass_logs, got_retry, got_retry_logs = (
        _drive_pool_member_flows(
            tmp_path / case,
            actual_served_by,
            monkeypatch=monkeypatch,
            raise_sanitizer=raise_sanitizer,
        )
    )

    assert base_timeout["result"] == "BLOCKED"
    assert base_pass["result"] == "PASS"
    assert base_retry["result"] == "PASS"
    assert len(base_retry["qa_lanes"]) == 2

    assert got_timeout == base_timeout
    assert got_pass == base_pass
    assert got_retry == base_retry

    if raise_sanitizer:
        assert got_pass_logs == [*base_pass_logs, "qa progress: RuntimeError"]
        assert [line for line in got_timeout_logs if line.startswith("qa progress:")] == ["qa progress: RuntimeError"]
        assert [line for line in got_timeout_logs if not line.startswith("qa progress:")] == [
            line for line in base_timeout_logs if "stalled at" not in line
        ]
        assert [line for line in got_retry_logs if line.startswith("qa progress:")] == [
            "qa progress: RuntimeError",
            "qa progress: RuntimeError",
        ]
        assert all("/syn/home/a/.claude" not in line for line in (*got_timeout_logs, *got_pass_logs, *got_retry_logs))
    else:
        assert got_timeout_logs == base_timeout_logs
        assert got_pass_logs == base_pass_logs
        assert got_retry_logs == base_retry_logs


class ExpiringStorage(LabStorage):
    def __init__(self, lab: Lab) -> None:
        super().__init__(lab)
        self.grants: dict[str, tuple[str, int, float, int]] = {}
        self.accepted_uploads: list[str] = []

    def sign_upload(self, key: str, max_bytes: int, expires_s: int) -> UploadLink:
        link = super().sign_upload(key, max_bytes, expires_s)
        token = f"grant{len(self.grants):04d}x"
        self.grants[token] = (key, max_bytes, self.lab.run.now[0], expires_s)
        return replace(link, url=f"{link.url}&t={token}")

    def post(self, url: str, data: bytes) -> bool:
        grant = self.grants.get(url.rpartition("&t=")[2])
        if grant is None:
            return False
        key, cap, signed_at, expires_s = grant
        when = self.lab.run.now[0]
        if len(data) > cap or when > signed_at + expires_s:
            return False
        self.objects[key] = data
        self.accepted_uploads.append(key)
        return True


def _brief_upload_urls(brief: str) -> dict[str, str]:
    found = re.findall(rf"({re.escape(STORE)}/(qa/[^?'\s]+)\?up=[^'\s]+)", brief)
    return {key: url for url, key in found}


def _delay_launch(lab: Lab, runner: str, *delays: int, crash_once: bool = False) -> None:
    fake = lab.fakes[runner]
    launch = fake.launch
    pending = list(delays)
    crashed: list[str] = []

    def delayed(lane: Lane) -> Launched:
        lab.run.now[0] += pending.pop(0) if pending else 0
        launched = launch(lane)
        if crash_once and not crashed:
            crashed.append(lane.lane_id)
            raise SystemExit("worker killed")
        return launched

    fake.launch = delayed


def _pass_pair(run_id: str, lane: int) -> tuple[bytes, bytes]:
    data, artifacts = receipts_bundle(["s-1"])
    result = {
        "run_id": run_id, "lane": lane, "kind": "head", "commit": HEAD_A, "base_commit": BASE,
        "method": "fallback-playwright", "status": "PASS",
        "scenarios": [{**scenario("s-1", "verified"), "artifacts": artifacts}], "artifacts": artifacts,
    }
    return json.dumps(result).encode(), data


def _post_lane_evidence(storage: ExpiringStorage, urls: Mapping[str, str], run_id: str, lane: int) -> list[bool]:
    from tests.test_qa_cloud_checkpoints import note, png

    prefix = lane_prefix(REPO, run_id, lane)
    result, data = _pass_pair(run_id, lane)
    verdict_marker = json.dumps({"run_id": run_id, "lane": lane, "commit": HEAD_A}).encode()
    uploads = {
        f"{LIVE_DIR}s-1.png": png(), f"{LIVE_DIR}s-1.json": note("s-1", "title shown"),
        VERDICT_NAME: verdict_marker, RESULT_NAME: result, BUNDLE_NAME: data,
    }
    return [storage.post(urls[prefix + name], body) for name, body in uploads.items()]


def _shortfall_events(lab: Lab) -> list[tuple[str, str]]:
    return lab.run.rows(
        "SELECT ticket_id, detail FROM job_events WHERE event = 'qa-upload-window-short' ORDER BY id"
    )


def _launch_lane(lab: Lab, *, crash: bool) -> None:
    if crash:
        with pytest.raises(SystemExit):
            lab.worker.tick()
        assert lab.run.rows("SELECT state FROM qa_lanes") == [("launching",)]
        lab.worker = lab.new_worker()
    lab.worker.tick()


@pytest.mark.parametrize("_qa_runner_backend", ["fake"], indirect=True)
@pytest.mark.parametrize("mode", ["continuous", "reconstructed-after-accept", "crash-mid-launch"])
@pytest.mark.parametrize("delay", [0, 14, 90])
@pytest.mark.parametrize("runner", ["claude-cloud", "cursor-cloud"])
def test_signed_uploads_survive_launch_delay_at_deadline_minus_5s(
    tmp_path: Path, runner: str, delay: int, mode: str
) -> None:
    lab = Lab(tmp_path, lanes=1, runners=(runner,), gate="block", timeout_minutes=30)
    lab.storage = storage = ExpiringStorage(lab)
    lab.enqueue(ids=1, runner=runner, timeout_seconds=1800)
    lab.silent.add((0, 1))
    crash = mode == "crash-mid-launch"
    _delay_launch(lab, runner, *((delay, delay) if crash else (delay,)), crash_once=crash)
    _launch_lane(lab, crash=crash)
    if mode == "reconstructed-after-accept":
        lab.worker = lab.new_worker()
    posts = _counting_posts(lab)

    [(started, called)] = lab.run.rows("SELECT started_at, launch_called_at FROM qa_lanes")
    assert started - called == delay * (2 if crash else 1)
    [lane] = lab.fakes[runner].launched
    urls = _brief_upload_urls(lane.brief)
    run_id = f"run-784-{runner}"
    lab.run.now[0] = started + 1795
    assert _post_lane_evidence(storage, urls, run_id, 1) == [True] * 5
    assert verdict_checkpoint(run_id, 1, HEAD_A, storage=storage, repo=REPO) is True

    _poll_at(lab, started + 1796)
    lab.tick(2)

    assert Counter(storage.accepted_uploads) == Counter(
        {lane_prefix(REPO, run_id, 1) + name: 1
         for name in (f"{LIVE_DIR}s-1.png", f"{LIVE_DIR}s-1.json", VERDICT_NAME, RESULT_NAME, BUNDLE_NAME)}
    )
    assert [row[3:5] for row in lab.lanes()] == [("reported", None)]
    assert lab.header()["result"] == "PASS"
    assert len(posts) == 1 and len(lab.launched()) == 1
    assert _shortfall_events(lab) == []
    lab.run.now[0] = called + 1800 + UPLOAD_LAUNCH_ALLOWANCE + 1
    assert storage.post(urls[lane_prefix(REPO, run_id, 1) + RESULT_NAME], b"{}") is False


def _assert_no_upload_link(lab: Lab) -> None:
    texts = [*lab.logs, *(body for _, body in lab.posted.values())]
    texts += [detail for (detail,) in lab.run.rows("SELECT detail FROM job_events")]
    assert [text for text in texts if any(leak in text for leak in (SIGNATURE, STORE, "?up=", "&t=grant"))] == []


@pytest.mark.parametrize("_qa_runner_backend", ["fake"], indirect=True)
@pytest.mark.parametrize("recovered", [False, True], ids=["continuous", "recovered"])
@pytest.mark.parametrize("runner", ["claude-cloud", "cursor-cloud"])
def test_launch_past_allowance_records_redacted_shortfall_and_keeps_deadline(
    tmp_path: Path, runner: str, recovered: bool
) -> None:
    lab = Lab(tmp_path, lanes=1, runners=(runner,), gate="block", timeout_minutes=30)
    lab.storage = storage = ExpiringStorage(lab)
    lab.enqueue(ids=1, runner=runner, timeout_seconds=1800)
    lab.silent.add((0, 1))
    _delay_launch(lab, runner, UPLOAD_LAUNCH_ALLOWANCE + 60, crash_once=recovered)
    _launch_lane(lab, crash=recovered)

    [(lane_id, started, called)] = lab.run.rows("SELECT lane_id, started_at, launch_called_at FROM qa_lanes")
    assert started - called == 360
    detail = (
        f"lane 1 ({lane_id}): launch 360s exceeds the 300s upload allowance; "
        "uploads may expire up to 60s before the deadline"
    )
    assert [event for _, event in _shortfall_events(lab)] == [detail]
    assert [line for line in lab.logs if "upload allowance" in line] == [f"qa lane 1 of run-784-{runner}: {detail}"]

    [lane] = lab.fakes[runner].launched
    lab.run.now[0] = started + 1795
    assert storage.post(_brief_upload_urls(lane.brief)[lane_prefix(REPO, f"run-784-{runner}", 1) + RESULT_NAME],
                        b"{}") is False
    _poll_at(lab, started + 1799)
    assert lab.run.rows("SELECT state FROM qa_lanes") == [("running",)]
    _poll_at(lab, started + 1800)
    lab.tick(2)
    assert lab.run.rows("SELECT started_at, state, reason FROM qa_lanes") == [
        (started, "timed-out", "no-result-in-time")
    ]
    assert lab.header()["result"] == "BLOCKED"
    assert len(_shortfall_events(lab)) == 1
    _assert_no_upload_link(lab)


@pytest.mark.parametrize("_qa_runner_backend", ["fake"], indirect=True)
@pytest.mark.parametrize("runner", ["claude-cloud", "cursor-cloud"])
def test_replacement_attempt_gets_fresh_window_without_inheriting_shortfall_or_evidence(
    tmp_path: Path, runner: str
) -> None:
    lab = Lab(tmp_path, lanes=1, runners=(runner,), gate="block", timeout_minutes=30)
    lab.storage = storage = ExpiringStorage(lab)
    lab.enqueue(ids=1, runner=runner, timeout_seconds=1800)
    lab.broken[(0, 1)] = lambda result: result.pop("commit")
    lab.silent.add((0, 2))
    _delay_launch(lab, runner, UPLOAD_LAUNCH_ALLOWANCE + 60, 14)
    lab.tick(3)

    rows = lab.run.rows(
        "SELECT attempt, lane_no, lane_id, state, reason, started_at, launch_called_at FROM qa_lanes ORDER BY attempt"
    )
    assert [row[:2] + row[3:5] for row in rows] == [(1, 1, "dropped", "wrong-commit"), (2, 2, "running", None)]
    (_, _, first_id, *_), (_, _, second_id, _, _, started, called) = rows
    assert first_id != second_id and started - called == 14
    assert [event.split(":", 1)[0] for _, event in _shortfall_events(lab)] == [f"lane 1 ({first_id})"]

    first, second = lab.fakes[runner].launched
    run_id = f"run-784-{runner}"
    urls = _brief_upload_urls(second.brief)
    assert set(urls) & set(_brief_upload_urls(first.brief)) == set()
    assert all(key.startswith(lane_prefix(REPO, run_id, 2)) for key in urls)
    posts = _counting_posts(lab)
    lab.run.now[0] = started + 1795
    assert _post_lane_evidence(storage, urls, run_id, 2) == [True] * 5
    _poll_at(lab, started + 1796)
    lab.tick(2)

    assert [row[3:5] for row in lab.lanes()] == [("dropped", "wrong-commit"), ("reported", None)]
    assert lab.header()["result"] == "PASS"
    assert len(posts) == 1
    assert all(key.startswith(lane_prefix(REPO, run_id, 2)) for key in storage.accepted_uploads)
    assert len(_shortfall_events(lab)) == 1
    _assert_no_upload_link(lab)


@pytest.mark.parametrize("_qa_runner_backend", ["fake"], indirect=True)
def test_runner_fallback_after_slow_outage_signs_a_fresh_window(tmp_path: Path) -> None:
    lab = Lab(tmp_path, lanes=1, runners=("claude-cloud", "cursor-cloud"), gate="block", timeout_minutes=30)
    lab.storage = storage = ExpiringStorage(lab)
    lab.enqueue(ids=1, timeout_seconds=1800)
    lab.silent.add((0, 1))
    lab.fakes["claude-cloud"].launch_errors.append(RunnerOutage("provider down"))
    _delay_launch(lab, "claude-cloud", UPLOAD_LAUNCH_ALLOWANCE + 60)
    _delay_launch(lab, "cursor-cloud", 14)
    lab.worker.tick()

    [(runner, started, called)] = lab.run.rows("SELECT runner, started_at, launch_called_at FROM qa_lanes")
    assert (runner, started - called) == ("cursor-cloud", 14)
    assert _shortfall_events(lab) == []
    [lane] = lab.fakes["cursor-cloud"].launched
    run_id = "run-784-claude-cloud"
    lab.run.now[0] = started + 1795
    assert _post_lane_evidence(storage, _brief_upload_urls(lane.brief), run_id, 1) == [True] * 5
    _poll_at(lab, started + 1796)
    lab.tick(2)

    assert [row[3:6] for row in lab.lanes()] == [("reported", None, "cursor-cloud")]
    assert lab.header()["result"] == "PASS"
    _assert_no_upload_link(lab)


def _silent_expiring_lane(
    tmp_path: Path, runner: str, delay: int = 0
) -> tuple[Lab, ExpiringStorage, float, str, dict[str, str]]:
    lab = Lab(tmp_path, lanes=1, runners=(runner,), gate="block", timeout_minutes=30)
    lab.storage = storage = ExpiringStorage(lab)
    lab.enqueue(ids=1, runner=runner, timeout_seconds=1800)
    lab.silent.add((0, 1))
    _delay_launch(lab, runner, delay)
    lab.worker.tick()
    [(started, called)] = lab.run.rows("SELECT started_at, launch_called_at FROM qa_lanes")
    assert started - called == delay
    [lane] = lab.fakes[runner].launched
    run_id = f"run-784-{runner}"
    prefix = lane_prefix(REPO, run_id, 1)
    return lab, storage, started, run_id, {
        name: url for key, url in _brief_upload_urls(lane.brief).items()
        if (name := key.removeprefix(prefix)) != key
    }


@pytest.mark.parametrize("_qa_runner_backend", ["fake"], indirect=True)
@pytest.mark.parametrize("runner", ["claude-cloud", "cursor-cloud"])
@pytest.mark.parametrize(
    "arrival, next_poll, fault",
    [
        pytest.param(1801, 1830, None, id="late-missed-poll"),
        pytest.param(1801, 1830, "list-503", id="late-after-unreadable-listing"),
        pytest.param(1795, 2000, None, id="timely-collected-late"),
        pytest.param(1795, 2000, "restart", id="timely-collected-late-restart"),
        pytest.param(1795, 1830, "missing-etag", id="unattested-timely"),
        pytest.param(1801, 1830, "missing-etag", id="unattested-late"),
    ],
)
def test_the_widened_upload_window_never_turns_a_late_object_into_a_timely_pass(
    tmp_path: Path, runner: str, arrival: int, next_poll: int, fault: str | None
) -> None:
    lab, storage, started, run_id, urls = _silent_expiring_lane(tmp_path, runner, delay=14)
    _poll_at(lab, started + 1770)
    result, data = _pass_pair(run_id, 1)
    lab.run.now[0] = started + arrival
    assert storage.post(urls[RESULT_NAME], result)
    assert storage.post(urls[BUNDLE_NAME], data)
    if fault == "list-503":
        storage.fail.append(StorageError("HTTP 503"))
    elif fault == "restart":
        lab.worker = lab.new_worker()
    elif fault == "missing-etag":
        key = lane_prefix(REPO, run_id, 1) + RESULT_NAME
        versions = storage.objects.versions
        versions[key] = replace(versions[key], etag="")

    posts = _counting_posts(lab)
    _poll_at(lab, started + next_poll)
    lab.tick(2)

    unreadable = "result=unreadable; bundle=unreadable"
    if fault == "missing-etag":
        assert not lab.posted
        assert [row[3:5] for row in lab.lanes()] == [("running", "timeout-no-result-intake")]
        assert _deadline_events(lab) == [unreadable] * 3
    elif arrival == 1795:
        assert lab.header()["result"] == "PASS"
        assert [row[3:5] for row in lab.lanes()] == [("reported", None)]
        assert _deadline_events(lab) == ["result=timely -5s; bundle=timely -5s"]
    else:
        assert lab.header()["result"] == "BLOCKED"
        assert [row[3:5] for row in lab.lanes()] == [("timed-out", "no-result-in-time")]
        late = "result=late +1s; bundle=late +1s"
        assert _deadline_events(lab) == ([unreadable, late] if fault == "list-503" else [late])
    assert len(posts) == (0 if fault == "missing-etag" else 1)
    assert len(lab.launched()) == 1
    _assert_no_upload_link(lab)


@pytest.mark.parametrize("_qa_runner_backend", ["fake"], indirect=True)
@pytest.mark.parametrize("runner", ["claude-cloud", "cursor-cloud"])
def test_intake_that_crosses_the_deadline_does_not_publish_a_late_bundle(tmp_path: Path, runner: str) -> None:
    lab, storage, started, run_id, urls = _silent_expiring_lane(tmp_path, runner)
    result, data = _pass_pair(run_id, 1)
    lab.run.now[0] = started + 1795
    assert storage.post(urls[RESULT_NAME], result)
    fetch = storage.fetch

    def crossing(key: str, dest: Path, max_bytes: int) -> bool:
        found = fetch(key, dest, max_bytes)
        if key.endswith(RESULT_NAME) and lab.run.now[0] < started + 1801:
            lab.run.now[0] = started + 1801
            assert storage.post(urls[BUNDLE_NAME], data)
        return found

    storage.fetch = crossing
    _poll_at(lab, started + 1799)
    lab.tick(2)

    assert [row[3:5] for row in lab.lanes()] == [("timed-out", "handover-timeout")]
    assert lab.header()["result"] == "BLOCKED"
    assert len(lab.launched()) == 1
    [(evidence,)] = lab.run.rows("SELECT detail FROM job_events WHERE event = 'qa-deadline-evidence'")
    assert evidence.endswith("result=timely -5s; bundle=late +1s")


@pytest.mark.parametrize("_qa_runner_backend", ["fake"], indirect=True)
@pytest.mark.parametrize("commit", [HEAD_A, HEAD_B], ids=["same-commit", "other-commit"])
@pytest.mark.parametrize("runner", ["claude-cloud", "cursor-cloud"])
def test_a_verdict_marker_stored_after_the_deadline_does_not_grade_or_retry(
    tmp_path: Path, runner: str, commit: str
) -> None:
    lab, storage, started, run_id, urls = _silent_expiring_lane(tmp_path, runner)
    lab.run.now[0] = started + 1801
    assert storage.post(urls[VERDICT_NAME], json.dumps({"run_id": run_id, "lane": 1, "commit": commit}).encode())
    _poll_at(lab, started + 1830)
    lab.tick(2)

    assert [row[3:5] for row in lab.lanes()] == [("timed-out", "no-result-in-time")]
    assert len(lab.launched()) == 1


@pytest.mark.parametrize("_qa_runner_backend", ["fake"], indirect=True)
@pytest.mark.parametrize("runner", ["claude-cloud", "cursor-cloud"])
def test_a_verdict_marker_stored_by_the_deadline_still_marks_a_handover(tmp_path: Path, runner: str) -> None:
    lab, storage, started, run_id, urls = _silent_expiring_lane(tmp_path, runner)
    lab.run.now[0] = started + 1795
    assert storage.post(urls[VERDICT_NAME], json.dumps({"run_id": run_id, "lane": 1, "commit": HEAD_A}).encode())
    _poll_at(lab, started + 1830)
    lab.tick(2)

    assert [row[3:5] for row in lab.lanes()] == [("timed-out", "handover-timeout")]
    assert len(lab.launched()) == 1


def _normalized_job_events(lab: Lab) -> list[tuple[str, str]]:
    lane_ids = [
        lane_id
        for (lane_id,) in lab.run.rows("SELECT lane_id FROM qa_lanes ORDER BY slice, attempt, rowid")
    ]
    events: list[tuple[str, str]] = []
    for event, detail in lab.run.rows("SELECT event, detail FROM job_events ORDER BY rowid"):
        normalized = str(detail)
        for index, lane_id in enumerate(lane_ids, start=1):
            normalized = normalized.replace(lane_id, f"<lane-{index}>")
        events.append((str(event), normalized))
    return events


def _stop_control_snapshot(lab: Lab, adapter: ClaudeCloudCliAdapter, agent_id: str) -> dict[str, object]:
    return {
        "qa_lanes": lab.run.rows(
            """
            SELECT slice, kind, attempt, state, reason, runner, launch_called_at, started_at, finished_at, result
            FROM qa_lanes
            ORDER BY slice, attempt
            """
        ),
        "jobs": lab.run.rows("SELECT state, handoff_comment_id FROM jobs ORDER BY rowid"),
        "job_events": _normalized_job_events(lab),
        "attention": _circuit_flags(lab),
        "stop_calls": list(adapter.stop_calls),
        "agent_status": adapter.status(agent_id),
        "launched": [
            (lane.repo, lane.base_ref, lane.environment_name, lane.model, lane.commits, lane.brief)
            for lane in adapter.launched
        ],
        "posted": [
            (comment_id, pr, body, parse_comment(body).as_dict())
            for comment_id, (pr, body) in sorted(lab.posted.items())
        ],
    }


def _operational_logs(logs: Sequence[str]) -> list[str]:
    return [line for line in logs if not line.startswith("qa progress:") and "stalled at " not in line]


def _drive_stop_reply_control(
    tmp_path: Path,
    reply_class: qa_lane_progress.StopReplyClass,
    *,
    progress_enabled: bool,
    restart: bool,
) -> dict[str, object]:
    lab = Lab(tmp_path, lanes=1, runners=("claude-cloud",), gate="block")
    if not progress_enabled:
        lab.worker = replace(lab.worker, progress=None)
    adapter = lab.fakes["claude-cloud"]
    assert isinstance(adapter, ClaudeCloudCliAdapter)
    lab.enqueue(ids=1, runner="claude-cloud")
    lab.silent.add((0, 1))
    lab.tick()

    [(lane_id, run_id, attempt_no, runner_name, agent_id, started_at)] = lab.run.rows(
        "SELECT lane_id, run_id, attempt, runner, agent_id, started_at FROM qa_lanes"
    )
    deadline = float(started_at) + 5 * 60
    adapter.set_stop_reply(agent_id, reply_class)

    _poll_at(lab, deadline - 1)
    before_deadline = _stop_control_snapshot(lab, adapter, agent_id)
    before_stopped = list(adapter.stopped)
    progress_dir = lab.run.queue.path.parent / "qa-progress"
    if progress_enabled:
        recorder = qa_lane_progress.ProgressRecorder(progress_dir)
        before_stop_obs = recorder.load(
            qa_lane_progress.Attempt(lane_id, run_id, attempt_no, runner_name)
        ).stop
    else:
        assert not progress_dir.exists()
        before_stop_obs = None

    _poll_at(lab, deadline)
    at_deadline = _stop_control_snapshot(lab, adapter, agent_id)

    if restart:
        lab.worker = lab.new_worker()
        if not progress_enabled:
            lab.worker = replace(lab.worker, progress=None)

    if reply_class not in qa_lane_progress.CONFIRMED_STOP_REPLY_CLASSES:
        adapter.set_stop_reply(agent_id, "acknowledged")
    _poll_at(lab, deadline + 30)
    after_recovery = _stop_control_snapshot(lab, adapter, agent_id)

    return {
        "deadline": deadline,
        "before_deadline": before_deadline,
        "before_stopped": before_stopped,
        "before_stop_obs": before_stop_obs,
        "at_deadline": at_deadline,
        "after_recovery": after_recovery,
        "op_logs": _operational_logs(lab.logs),
    }


@pytest.mark.parametrize("_qa_runner_backend", ["claude-cloud"], indirect=True)
@pytest.mark.parametrize("reply_class", qa_lane_progress.STOP_REPLY_CLASSES)
@pytest.mark.parametrize("restart", [False, True], ids=["continuous", "restarted"])
def test_stop_reply_class_matches_control_deadline_and_outcome(
    tmp_path: Path,
    reply_class: qa_lane_progress.StopReplyClass,
    restart: bool,
) -> None:
    recorded = _drive_stop_reply_control(tmp_path / "recorded", reply_class, progress_enabled=True, restart=restart)
    control = _drive_stop_reply_control(tmp_path / "control", reply_class, progress_enabled=False, restart=restart)

    deadline = recorded["deadline"]
    assert deadline == control["deadline"]
    assert recorded["before_deadline"] == control["before_deadline"]
    assert recorded["before_stopped"] == []
    assert control["before_stopped"] == []
    assert recorded["before_stop_obs"] is None
    before_row = recorded["before_deadline"]["qa_lanes"][0]
    assert before_row[3:5] == ("running", None)
    assert before_row[8] is None
    assert recorded["before_deadline"]["stop_calls"] == []

    assert recorded["at_deadline"] == control["at_deadline"]
    at_row = recorded["at_deadline"]["qa_lanes"][0]
    at_events = recorded["at_deadline"]["job_events"]
    assert any(event == "qa-deadline-evidence" for event, _ in at_events)
    if reply_class in qa_lane_progress.CONFIRMED_STOP_REPLY_CLASSES:
        assert at_row[3:5] == ("timed-out", "no-result-in-time")
        assert at_row[8] == deadline
        assert recorded["at_deadline"]["agent_status"] == "ended"
        assert recorded["at_deadline"]["jobs"] == [("done", "qa-comment-1")]
        assert recorded["at_deadline"]["posted"][0][3]["result"] == "BLOCKED"
    else:
        assert at_row[3] == "running"
        assert str(at_row[4]).startswith("timeout-stop-unconfirmed:")
        assert at_row[8] is None
        assert recorded["at_deadline"]["agent_status"] == "running"
        assert sum(1 for event, _ in at_events if event == "qa-stop-unconfirmed") == 1
        assert recorded["at_deadline"]["posted"] == []

    assert recorded["after_recovery"] == control["after_recovery"]
    after_row = recorded["after_recovery"]["qa_lanes"][0]
    assert after_row[3:5] == ("timed-out", "no-result-in-time")
    assert after_row[8] == (
        deadline if reply_class in qa_lane_progress.CONFIRMED_STOP_REPLY_CLASSES else deadline + 30
    )
    assert recorded["after_recovery"]["agent_status"] == "ended"
    assert recorded["after_recovery"]["attention"] == []
    assert recorded["after_recovery"]["jobs"] == [("done", "qa-comment-1")]
    assert recorded["after_recovery"]["posted"][0][3]["result"] == "BLOCKED"
    if reply_class not in qa_lane_progress.CONFIRMED_STOP_REPLY_CLASSES:
        after_events = recorded["after_recovery"]["job_events"]
        assert sum(1 for event, _ in after_events if event == "qa-stop-unconfirmed") == 1
        assert sum(1 for event, _ in after_events if event == "qa-stop-confirmed") == 1
        assert len(recorded["after_recovery"]["stop_calls"]) == 2
    assert recorded["op_logs"] == control["op_logs"]


@pytest.mark.parametrize("_qa_runner_backend", ["claude-cloud"], indirect=True)
def test_stop_reply_classes_share_decisions_and_budget_attention(tmp_path: Path) -> None:
    confirmed_runs = {
        cls: _drive_stop_reply_control(tmp_path / f"confirmed-{cls}", cls, progress_enabled=True, restart=False)
        for cls in sorted(qa_lane_progress.CONFIRMED_STOP_REPLY_CLASSES)
    }
    ack_control = _drive_stop_reply_control(
        tmp_path / "ack-control", "acknowledged", progress_enabled=False, restart=False
    )
    for cls, run in confirmed_runs.items():
        assert run["before_deadline"] == ack_control["before_deadline"], cls
        assert run["at_deadline"] == ack_control["at_deadline"], cls
        assert run["after_recovery"] == ack_control["after_recovery"], cls

    def _drive_budget(case_dir: Path, cls: qa_lane_progress.StopReplyClass, *, progress_enabled: bool) -> dict[str, object]:
        lab = Lab(case_dir, lanes=1, runners=("claude-cloud",), gate="block")
        if not progress_enabled:
            lab.worker = replace(lab.worker, progress=None)
        adapter = lab.fakes["claude-cloud"]
        assert isinstance(adapter, ClaudeCloudCliAdapter)
        lab.enqueue(ids=1, runner="claude-cloud")
        lab.silent.add((0, 1))
        lab.tick()
        [(agent_id, started_at)] = lab.run.rows("SELECT agent_id, started_at FROM qa_lanes")
        deadline = float(started_at) + 5 * 60

        for step in range(STOP_RETRY_BUDGET):
            adapter.set_stop_reply(agent_id, cls)
            _poll_at(lab, deadline + step * 30)
        at_budget = _stop_control_snapshot(lab, adapter, agent_id)
        fifth_at = deadline + (STOP_RETRY_BUDGET - 1) * 30

        adapter.set_stop_reply(agent_id, "acknowledged")
        _poll_at(lab, fifth_at + BACKOFF_SECONDS - 1)
        during_backoff = _stop_control_snapshot(lab, adapter, agent_id)

        _poll_at(lab, fifth_at + BACKOFF_SECONDS)
        after_recover = _stop_control_snapshot(lab, adapter, agent_id)
        return {
            "at_budget": at_budget,
            "during_backoff": during_backoff,
            "after_recover": after_recover,
            "op_logs": _operational_logs(lab.logs),
        }

    unconfirmed_decisions: dict[str, dict[str, object]] = {}
    for cls in ("refused", "unknown"):
        recorded = _drive_budget(tmp_path / f"budget-{cls}-rec", cls, progress_enabled=True)
        control = _drive_budget(tmp_path / f"budget-{cls}-ctl", cls, progress_enabled=False)
        assert recorded == control
        assert len(recorded["at_budget"]["attention"]) == 1
        assert "5 unconfirmed stops" in recorded["at_budget"]["attention"][0][2]
        assert len(recorded["during_backoff"]["stop_calls"]) == STOP_RETRY_BUDGET
        assert recorded["after_recover"]["attention"] == []
        assert recorded["after_recover"]["qa_lanes"][0][3:5] == ("timed-out", "no-result-in-time")
        assert recorded["after_recover"]["posted"][0][3]["result"] == "BLOCKED"
        unconfirmed_decisions[cls] = {
            stage: {k: v for k, v in recorded[stage].items() if k != "job_events"}
            for stage in ("at_budget", "during_backoff", "after_recover")
        }
    assert unconfirmed_decisions["refused"] == unconfirmed_decisions["unknown"]


@pytest.mark.parametrize("_qa_runner_backend", ["fake"], indirect=True)
@pytest.mark.parametrize("case", ["success", "unregistered", "limit", "outage", "refused", "malformed"])
def test_launch_attribution_leaves_routing_and_public_output_unchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str,
) -> None:
    from unittest.mock import Mock

    lab = Lab(tmp_path, lanes=1, gate="block", allocation=QaAllocation(1, (("claude-cloud", 100),)))
    runner = lab.fakes["claude-cloud"]
    launch = Mock(wraps=runner.launch)
    monkeypatch.setattr(runner, "launch", launch)
    job = _qa_job_id(lab, _ready_thread(lab))
    start = lab.run.now[0]
    if case == "unregistered":
        lab.worker.runners = {"cursor-cloud": lab.fakes["cursor-cloud"]}
    elif case == "limit":
        runner.launch_errors.append(UsageLimit("at limit"))
    elif case == "outage":
        runner.launch_errors.append(RunnerOutage("unavailable"))
    elif case == "refused":
        runner.launch_errors.append(LaunchFailed("refused"))
    elif case == "malformed":
        with pytest.raises(LaunchFailed) as caught:
            claude_cloud.parse_launch_output("incomplete")
        runner.launch_errors.append(caught.value)
    lab.tick(3)

    assert launch.call_count == (0 if case == "unregistered" else 1)
    assert lab.run.rows("SELECT runner, until FROM qa_runner_backoff") == (
        [("claude-cloud", start + BACKOFF_SECONDS)] if case in ("limit", "outage") else []
    )
    failures = {"outage": "RunnerOutage", "refused": "LaunchFailed", "malformed": "LaunchFailed"}
    assert lab.run.rows("SELECT failures, last_error FROM qa_runner_failures") == (
        [(1, failures[case])] if case in failures else []
    )
    if case in ("unregistered", "limit", "outage"):
        assert lab.run.rows("SELECT state, attempt FROM jobs WHERE id = ?", job) == [("queued", 1)]
        assert lab.lanes() == [] and not lab.posted
        if case == "unregistered":
            [(detail,)] = lab.run.rows("SELECT detail FROM job_events WHERE event = 'qa-unserved'")
            assert json.loads(detail)["reasons"] == {"claude-cloud": "unregistered"}
        else:
            assert lab.run.rows("SELECT detail FROM job_events WHERE event = 'qa-requeued'") == [
                ("claude-cloud:UsageLimit" if case == "limit" else "claude-cloud:RunnerOutage",)
            ]
    elif case == "success":
        assert lab.header()["result"] == "PASS"
        assert len(lab.launched()) == 1
        [saved] = load_progress(lab.run.queue.path.parent / "qa-progress")
        assert "launch_failure" not in saved
    else:
        assert lab.header()["result"] == "BLOCKED"
        assert lab.lanes() == [(0, "head", 1, "gap", "launch-failed:LaunchFailed", "claude-cloud")]
        assert "lane 1 (head): gap, launch-failed:LaunchFailed" in lab.only_comment()
        assert "no-reply" not in lab.only_comment()


@pytest.mark.parametrize("_qa_runner_backend", ["fake"], indirect=True)
@pytest.mark.parametrize(
    "case",
    ["config", "checkout", "workspace-refused", "cli-rejected", "no-reply", "unknown",
     "reported", "cancelled", "brief", "timeout", "retry"],
)
def test_private_diagnosis_reconstructs_launch_attribution_from_the_worker(tmp_path: Path, case: str) -> None:
    lab = Lab(tmp_path, lanes=1, gate="block")
    start = lab.run.now[0]
    run_id = _ready_thread(lab)
    canaries = ("private-message", "/private/work", "https://secret.invalid", "session_private",
                "sk-ant-synthetic-secret", "private-brief")
    errors = lab.fakes["claude-cloud"].launch_errors
    failure = None
    if case == "brief":
        errors.append(claude_cloud.BriefTooLarge("oversized brief"))
    elif case in ("timeout", "cancelled"):
        lab.silent.add((0, 1))
    elif case == "retry":
        lab.broken[(0, 1)] = lambda result: result.pop("commit")
    elif case != "reported":
        failure = qa_lane_progress.LaunchFailureClass(case)
        error = LaunchFailed(" ".join(canaries))
        if case != "unknown":
            claude_cloud._attributed(error, failure)
        errors.append(error)
    lab.tick()
    lab.worker = lab.new_worker()
    if case == "cancelled":
        _cancel_by_new_head(lab)
    elif case == "retry":
        with pytest.raises(LaunchFailed) as caught:
            claude_cloud.parse_launch_output("incomplete")
        errors.append(caught.value)
        failure = qa_lane_progress.LaunchFailureClass.NO_REPLY
    lab.tick(11 if case == "timeout" else 3)

    db = lab.run.queue.path
    until = datetime.fromtimestamp(lab.run.now[0], timezone.utc)
    progress = load_progress(db.parent / "qa-progress")
    report = build_diagnosis(
        load_observations_from_db(db, repo=REPO, until=until), progress, repo=REPO,
        since=datetime.fromtimestamp(start - 1, timezone.utc), until=until,
    )
    assert report.reconciliation.reconciled
    runner = report.runners["claude-cloud"]
    counts = runner.launch_failures
    assert counts.reconciled and counts.total == int(failure is not None)
    if failure is not None:
        attempt = 2 if case == "retry" else 1
        assert [(p["run_id"], p["attempt"], p["launch_failure"]) for p in progress if "launch_failure" in p] == [
            (run_id, attempt, failure.value)
        ]
        assert runner.attempt_outcomes == {"failed": attempt}
        assert counts.by_class[failure] == counts.by_phase[qa_lane_progress.LAUNCH_FAILURE_PHASE[failure]] == 1
        assert lab.header()["result"] == "BLOCKED"
        assert f"lane {attempt} (head): gap, launch-failed:LaunchFailed" in lab.only_comment()
        assert failure.value not in lab.only_comment()
    else:
        assert all("launch_failure" not in p for p in progress)
        outcome = {"reported": "product", "cancelled": "cancelled", "brief": "failed", "timeout": "no-result"}[case]
        assert runner.attempt_outcomes == {outcome: 1}
        if case == "timeout":
            assert lab.lanes()[0][4] == "no-result-in-time"
            assert runner.stage_counts == {"accepted-observer-unavailable": 1}
    outputs = json.dumps([progress, report_to_dict(report), render_text(report), lab.posted])
    for canary in canaries:
        assert canary not in outputs
    assert "sk-ant-synthetic-secret" not in str(lab.logs)
    assert "https://secret.invalid" not in str(lab.logs)


def _setup_adapter(tmp_path: Path, source: Path, **config: object) -> ClaudeCloudCliAdapter:
    adapter = ClaudeCloudCliAdapter(tmp_path, source)
    adapter._runner.config = replace(adapter._runner.config, **config)
    return adapter


def _setup_lane(environment: str = "full-stack", base_ref: str = "main") -> Lane:
    from tests.test_qa_claude_cloud import _lane

    return _lane(environment=environment, base_ref=base_ref)


def _launch_error(launch: Callable[[], object]) -> LaunchFailed | RunnerOutage:
    with pytest.raises((LaunchFailed, RunnerOutage)) as caught:
        launch()
    return caught.value


def _confirmed_setup_failure(case: str, tmp_path: Path, source: Path) -> tuple[LaunchFailed, Path]:
    from tests.test_qa_claude_cloud import PACKED_TRUST_PROMPT

    adapter = _setup_adapter(tmp_path, source, **({"environments": {}} if case.endswith("empty-table") else {}))
    lane = {
        "environment-unmapped": _setup_lane(environment="qa-unmapped"),
        "environment-unmapped-empty-table": _setup_lane(),
        "base-missing": _setup_lane(base_ref="no-such-base"),
        "base-missing-status-like-ref": _setup_lane(base_ref="fix/http503"),
        "workspace-refused": _setup_lane(),
        "workspace-refused-padded": _setup_lane(),
        "workspace-refused-read-boundary": _setup_lane(),
    }[case]
    if case.startswith("workspace-refused"):
        pad = " " * {"workspace-refused-padded": 3850, "workspace-refused-read-boundary": 3876}.get(case, 0)
        (adapter._state / "next_launch_out").write_text(pad + PACKED_TRUST_PROMPT, encoding="utf-8")
    exc = _launch_error(lambda: adapter.launch(lane))
    assert isinstance(exc, LaunchFailed)
    return exc, adapter._state / "launch_calls.log"


@pytest.mark.parametrize("_qa_runner_backend", ["claude-cloud"], indirect=True)
@pytest.mark.parametrize("case,failure_class,provider_calls", [
    ("environment-unmapped", "config", 0),
    ("environment-unmapped-empty-table", "config", 0),
    ("base-missing", "checkout", 0),
    ("base-missing-status-like-ref", "checkout", 0),
    ("workspace-refused", "workspace-refused", 1),
    ("workspace-refused-padded", "workspace-refused", 1),
    ("workspace-refused-read-boundary", "workspace-refused", 1),
])
def test_project_setup_tag_confirmed(
    tmp_path: Path, _claude_cli_assets: Path, case: str, failure_class: str, provider_calls: int
) -> None:
    exc, launch_log = _confirmed_setup_failure(case, tmp_path, _claude_cli_assets)

    tag = case.removesuffix("-empty-table").removesuffix("-status-like-ref").removesuffix("-padded").removesuffix("-read-boundary")
    assert claude_cloud.project_setup_failure(exc) == claude_cloud.ProjectSetupFailure(tag)
    assert claude_cloud.launch_failure_class(exc) == failure_class
    calls = launch_log.read_text(encoding="utf-8").splitlines() if launch_log.exists() else []
    assert len(calls) == provider_calls


@pytest.mark.parametrize("_qa_runner_backend", ["claude-cloud"], indirect=True)
def test_project_setup_tag_empty_table_still_serves_direct_ids(tmp_path: Path, _claude_cli_assets: Path) -> None:
    adapter = _setup_adapter(tmp_path, _claude_cli_assets, environments={})

    launched = adapter.launch(_setup_lane(environment="ccpool_qa"))

    assert launched.agent_id


def _canned_base_fetch(stderr: str) -> Callable[..., subprocess.CompletedProcess[str]]:
    def run(argv: Sequence[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if "fetch" in argv and any(str(arg).startswith("+refs/heads/") for arg in argv):
            return subprocess.CompletedProcess(list(argv), 128, "", stderr)
        return claude_cloud._default_run(argv, **kwargs)

    return run


def _ambiguous_launch(case: str, tmp_path: Path, source: Path) -> LaunchFailed | RunnerOutage:
    from unittest import mock

    from tests.qa_fakes import FakeRunner
    from tests.test_qa_claude_cloud import (
        MEASURED_780_TRANSCRIPT, PACKED_TRUST_PROMPT, _FakeTransport, _pool, _reply, _runner, _ssh_runner,
    )

    def pty_runner(*outputs: subprocess.CompletedProcess[str], **kwargs: Any) -> ClaudeCloudRunner:
        runner, _ = _runner(tmp_path, source=source, run_pty=mock.Mock(side_effect=list(outputs)), **kwargs)
        return runner

    def git_runner(stderr: str) -> ClaudeCloudRunner:
        runner, _ = _runner(tmp_path, source=source, run=_canned_base_fetch(stderr))
        return runner

    if case == "second-account-refusal":
        (tmp_path / "a").mkdir()
        (tmp_path / "b").mkdir()
        runner = pty_runner(
            subprocess.CompletedProcess([], 1, "usage limit reached", ""),
            subprocess.CompletedProcess([], 0, PACKED_TRUST_PROMPT, ""),
            environments=_pool(acct_a=tmp_path / "a", acct_b=tmp_path / "b"),
        )
        return _launch_error(lambda: runner.launch(_setup_lane(environment="qa-pool")))
    if case == "possible-session-refusal":
        runner = pty_runner(subprocess.CompletedProcess([], 0, PACKED_TRUST_PROMPT + MEASURED_780_TRANSCRIPT, ""))
        return _launch_error(lambda: runner.launch(_setup_lane(environment="qa-prod")))
    if case.startswith("possible-session-banner"):
        adapter = _setup_adapter(tmp_path, source)
        pad = " " * {"possible-session-banner": 0, "possible-session-banner-cut": 3850, "possible-session-banner-cut-mid-word": 3860}[case]
        banner = pad + PACKED_TRUST_PROMPT + MEASURED_780_TRANSCRIPT.split("View:")[0]
        (adapter._state / "next_launch_out").write_text(banner, encoding="utf-8")
        return _launch_error(lambda: adapter.launch(_setup_lane()))
    if case == "possible-session-queued-after-prompt":
        adapter = _setup_adapter(tmp_path, source)
        queued = " " * 3876 + PACKED_TRUST_PROMPT + MEASURED_780_TRANSCRIPT
        (adapter._state / "next_launch_out").write_text(queued, encoding="utf-8")
        return _launch_error(lambda: adapter.launch(_setup_lane()))
    if case == "possible-session-reply":
        reply = _reply("trust_prompt", output=PACKED_TRUST_PROMPT, session_id="session_private")
        remote = _ssh_runner(tmp_path, _FakeTransport(reply=reply))
        return _launch_error(lambda: remote.launch(_setup_lane(environment="qa-prod")))
    if case == "no-reply":
        runner = pty_runner(subprocess.CompletedProcess([], 0, "", ""))
        return _launch_error(lambda: runner.launch(_setup_lane(environment="qa-prod")))
    if case == "outage-status-like-ref":
        runner = git_runner("fatal: couldn't find remote ref refs/heads/fix/http503\nerror: 503 Service Unavailable")
        return _launch_error(lambda: runner.launch(_setup_lane(environment="qa-prod", base_ref="fix/http503")))
    if case in ("access-denied", "transport", "outage"):
        stderr = {
            "access-denied": "fatal: couldn't find remote ref refs/heads/main\n"
            "remote: Permission to acme/widgets.git denied.\nfatal: The requested URL returned error: 403",
            "transport": "fatal: couldn't find remote ref refs/heads/main\n"
            "fatal: unable to access 'https://github.com/acme/widgets/': Could not resolve host: github.com",
            "outage": "fatal: couldn't find remote ref refs/heads/main\nerror: 503 Service Unavailable",
        }[case]
        runner = git_runner(stderr)
        return _launch_error(lambda: runner.launch(_setup_lane(environment="qa-prod")))
    if case.startswith("message-text-of-"):
        tagged, _ = _confirmed_setup_failure(case.removeprefix("message-text-of-"), tmp_path, source)
        assert claude_cloud.project_setup_failure(tagged) is not None
        return LaunchFailed(str(tagged))
    if case == "message-text-fake-runner":
        fake = FakeRunner("claude-cloud")
        fake.launch_errors.append(LaunchFailed("fatal: couldn't find remote ref refs/heads/x"))
        return _launch_error(lambda: fake.launch(_setup_lane()))

    adapter, lane = {
        "cli-rejected": (_setup_adapter(tmp_path, source), _setup_lane()),
        "git-missing": (_setup_adapter(tmp_path, source, git_binary=str(tmp_path / "no-git")), _setup_lane()),
        "mapping-target-malformed": (
            _setup_adapter(tmp_path, source, environments={"qa-bad": "relative/dir"}), _setup_lane(environment="qa-bad")
        ),
        "mapping-target-blank": (
            _setup_adapter(tmp_path, source, environments=ClaudeCloudConfig.from_env(
                {claude_cloud.ENVIRONMENTS_ENV: "full-stack=ccpool_qa,qa-bad="}
            ).environments),
            _setup_lane(environment="qa-bad"),
        ),
    }[case]
    if case == "cli-rejected":
        adapter.launch_errors.append(LaunchFailed("rejected"))
    return _launch_error(lambda: adapter.launch(lane))


@pytest.mark.parametrize("_qa_runner_backend", ["claude-cloud"], indirect=True)
@pytest.mark.parametrize("case,error,failure_class", [
    ("second-account-refusal", LaunchFailed, "unknown"),
    ("possible-session-refusal", LaunchFailed, "unknown"),
    ("possible-session-banner", LaunchFailed, "unknown"),
    ("possible-session-banner-cut", LaunchFailed, "unknown"),
    ("possible-session-banner-cut-mid-word", LaunchFailed, "unknown"),
    ("possible-session-queued-after-prompt", LaunchFailed, "unknown"),
    ("possible-session-reply", LaunchFailed, "unknown"),
    ("cli-rejected", LaunchFailed, "cli-rejected"),
    ("no-reply", LaunchFailed, "no-reply"),
    ("git-missing", LaunchFailed, "checkout"),
    ("access-denied", LaunchFailed, "checkout"),
    ("transport", RunnerOutage, "unknown"),
    ("outage", RunnerOutage, "unknown"),
    ("outage-status-like-ref", RunnerOutage, "unknown"),
    ("mapping-target-malformed", LaunchFailed, "config"),
    ("mapping-target-blank", LaunchFailed, "config"),
    ("message-text-of-environment-unmapped", LaunchFailed, "unknown"),
    ("message-text-of-base-missing", LaunchFailed, "unknown"),
    ("message-text-of-workspace-refused", LaunchFailed, "unknown"),
    ("message-text-fake-runner", LaunchFailed, "unknown"),
])
def test_project_setup_tag_absent_when_ambiguous(
    tmp_path: Path, _claude_cli_assets: Path, case: str, error: type[Exception], failure_class: str
) -> None:
    exc = _ambiguous_launch(case, tmp_path, _claude_cli_assets)

    assert type(exc) is error
    assert claude_cloud.launch_failure_class(exc) == failure_class
    assert claude_cloud.project_setup_failure(exc) is None


def _drive_timeout_provider_state(lab: Lab, runner: str, *, ended_marker: bool = False) -> tuple[object, list[str]]:
    lab.enqueue(ids=1, runner=runner)
    lab.silent.add((0, 1))
    lab.tick()
    [(lane_id, run_id, attempt_no, agent_id, started_at)] = lab.run.rows(
        "SELECT lane_id, run_id, attempt, agent_id, started_at FROM qa_lanes"
    )
    deadline = float(started_at) + 5 * 60
    _poll_at(lab, deadline - 1)
    if ended_marker:
        lab.fakes[runner].end(agent_id)
    _poll_at(lab, deadline)
    assert [row[3:5] for row in lab.lanes()] == [("timed-out", "no-result-in-time")]
    progress_dir = lab.run.queue.path.parent / "qa-progress"
    loaded = qa_lane_progress.ProgressRecorder(progress_dir).load(
        qa_lane_progress.Attempt(lane_id, run_id, attempt_no, runner)
    )
    saved = [item for item in load_progress(progress_dir) if item["lane_id"] == lane_id]
    lines = [line for line in lab.logs if "last provider state before timeout" in line]
    return (loaded.provider, saved), lines


@pytest.mark.parametrize("_qa_runner_backend", ["fake"], indirect=True)
def test_timeout_stores_and_logs_last_provider_state_from_runner(tmp_path: Path) -> None:
    lab = Lab(tmp_path, lanes=1, runners=("claude-cloud",), gate="block")
    seen_at = lab.run.now[0] + 120
    lab.fakes["claude-cloud"].provider_state = lambda agent_id: ("running", seen_at)

    (provider, saved), lines = _drive_timeout_provider_state(lab, "claude-cloud")

    assert provider == qa_lane_progress.ProviderState("running", seen_at)
    assert [(item["provider_state"], item["provider_state_at"]) for item in saved] == [("running", seen_at)]
    assert lines == [f"qa lane 1 of run-784-claude-cloud attempt 1: last provider state before timeout: running at "
                     f"{datetime.fromtimestamp(seen_at, timezone.utc):%Y-%m-%dT%H:%M:%SZ}"]


@pytest.mark.parametrize("_qa_runner_backend", ["claude-cloud"], indirect=True)
@pytest.mark.parametrize("ended_marker", [False, True], ids=["running-marker", "ended-marker"])
def test_timeout_never_reports_claude_cloud_session_marker_as_provider_state(
    tmp_path: Path, ended_marker: bool
) -> None:
    lab = Lab(tmp_path, lanes=1, runners=("claude-cloud",), gate="block")
    adapter = lab.fakes["claude-cloud"]
    assert isinstance(adapter, ClaudeCloudCliAdapter)

    (provider, saved), lines = _drive_timeout_provider_state(lab, "claude-cloud", ended_marker=ended_marker)

    assert provider is None
    assert all("provider_state" not in item and "provider_state_at" not in item for item in saved)
    assert lines == ["qa lane 1 of run-784-claude-cloud attempt 1: last provider state before timeout: unknown"]


@pytest.mark.parametrize("_qa_runner_backend", ["fake"], indirect=True)
@pytest.mark.parametrize("state", [
    "https://claude.ai/code/session_qa_1?from=cli",
    "/home/qa/.claude/sessions/session_qa_1.json",
    "session_qa_1",
    "running session_qa_1",
])
def test_timeout_provider_state_carrying_identifiers_is_unknown(tmp_path: Path, state: str) -> None:
    lab = Lab(tmp_path, lanes=1, runners=("claude-cloud",), gate="block")
    seen_at = lab.run.now[0] + 120
    lab.fakes["claude-cloud"].provider_state = lambda agent_id: (state, seen_at)

    (provider, saved), lines = _drive_timeout_provider_state(lab, "claude-cloud")

    assert provider is None
    assert all("provider_state" not in item for item in saved)
    assert lines == ["qa lane 1 of run-784-claude-cloud attempt 1: last provider state before timeout: unknown"]
    dumped = json.dumps([saved, lab.logs])
    assert "session_qa_1" not in dumped
    assert "claude.ai/code" not in dumped


def _heartbeat_key(row: LaneRow) -> str:
    return lane_prefix(REPO, row.run_id, row.lane_no) + LIVE_DIR + f"heartbeat/attempt-{row.attempt}.txt"


def _heartbeat_body(row: LaneRow, *entries: str, attempt: int | None = None) -> bytes:
    header = f"qa-heartbeat 1 {row.run_id} {row.lane_no} {row.attempt if attempt is None else attempt}\n"
    return (header + "".join(f"{entry}\n" for entry in entries)).encode()


def _heartbeat_lab(
    tmp_path: Path, replay_root: Path, *, provider: str | None = None,
) -> tuple[Lab, LaneRow, dict[str, bytes]]:
    lab, row, receipts = _startup_lab(tmp_path, replay_root, "claude-cloud", private=True)
    if provider is not None:
        lab.fakes["claude-cloud"].provider_state = lambda agent_id: (provider, row.started_at + 60)
    return lab, row, receipts


def _time_out(lab: Lab, row: LaneRow) -> qa_lane_progress.LaneProgress:
    _private_poll(lab, row.started_at + 5 * 60)
    assert [item[3:5] for item in lab.lanes()][-1] == ("timed-out", "no-result-in-time")
    return _saved_startup(lab, row)


@pytest.mark.parametrize("_qa_runner_backend", ["fake"], indirect=True)
def test_claude_cloud_lane_signs_a_heartbeat_link_for_its_attempt(tmp_path: Path, replay_root: Path) -> None:
    lab, row, _ = _heartbeat_lab(tmp_path, replay_root)

    [lane] = lab.launched()

    assert ("upload", _heartbeat_key(row), 5 * 60 + UPLOAD_LAUNCH_ALLOWANCE) in lab.storage.signed
    assert _heartbeat_key(row).endswith("/live/heartbeat/attempt-1.txt")
    assert f"qa-heartbeat 1 {row.run_id} {row.lane_no} 1" in lane.brief


@pytest.mark.parametrize("_qa_runner_backend", ["fake"], indirect=True)
def test_heartbeat_upload_attempts_reach_lane_progress(tmp_path: Path, replay_root: Path) -> None:
    lab, row, _ = _heartbeat_lab(tmp_path, replay_root)
    t = int(row.started_at)
    lab.storage.objects[_heartbeat_key(row)] = _heartbeat_body(
        row, f"{t + 5} started", f"{t + 6} checkout-start ok", f"{t + 9} checkout ok", f"{t + 12} boot network",
        f"{t + 40} checkpoint server", f"{t + 50} bundle too-large", f"{t + 51} result ok",
    )

    _private_poll(lab, row.started_at + 60)
    saved = _saved_startup(lab, row)

    assert saved.heartbeat_at == t + 51
    assert {target: (upload.at, upload.outcome) for target, upload in saved.uploads.items()} == {
        "checkout-start": (t + 6, "ok"), "checkout": (t + 9, "ok"), "boot": (t + 12, "network"),
        "checkpoint": (t + 40, "server"), "bundle": (t + 50, "too-large"), "result": (t + 51, "ok"),
    }
    assert "ready" not in saved.uploads and "doctor-passed" not in saved.uploads
    assert saved.reached == Milestone.RUNNER_ACCEPTED
    assert qa_lane_progress.start_class(saved) == "started-then-stalled"


@pytest.mark.parametrize("_qa_runner_backend", ["fake"], indirect=True)
@pytest.mark.parametrize("channel", ["missing", "fetch-fails", "oversized", "other-attempt"])
def test_lost_heartbeat_channel_stays_unknown_without_inferring_non_start(
    tmp_path: Path, replay_root: Path, channel: str,
) -> None:
    lab, row, _ = _heartbeat_lab(tmp_path, replay_root)
    t = int(row.started_at)
    if channel == "fetch-fails":
        lab.storage.objects[_heartbeat_key(row)] = _heartbeat_body(row, f"{t + 5} started")
        fetch = lab.storage.fetch

        def refuse(key: str, dest: Path, cap: int) -> bool:
            if key == _heartbeat_key(row):
                raise StorageError(STREAM_SECRET)
            return fetch(key, dest, cap)

        lab.storage.fetch = refuse
    elif channel == "oversized":
        lab.storage.objects[_heartbeat_key(row)] = _heartbeat_body(
            row, *(f"{t + n} boot network" for n in range(HEARTBEAT_ENTRIES + 1))
        )
    elif channel == "other-attempt":
        lab.storage.objects[_heartbeat_key(row)] = _heartbeat_body(row, f"{t + 5} started", attempt=2)

    saved = _time_out(lab, row)

    assert (saved.heartbeat_at, dict(saved.uploads), saved.provider) == (None, {}, None)
    assert qa_lane_progress.start_class(saved) == "start-unconfirmed"
    assert STREAM_SECRET not in "\n".join(lab.logs)


@pytest.mark.parametrize("_qa_runner_backend", ["fake"], indirect=True)
@pytest.mark.parametrize("case,provider,expected", [
    ("heartbeat-then-lost", "not-started", "started-then-stalled"),
    ("failed-first-upload", "not-started", "started-then-stalled"),
    ("no-evidence", None, "start-unconfirmed"),
    ("no-evidence-provider-running", "running", "start-unconfirmed"),
    ("provider-confirms-non-start", "not-started", "never-started"),
])
def test_claude_cloud_start_class_from_heartbeat_and_provider(
    tmp_path: Path, replay_root: Path, case: str, provider: str | None, expected: str,
) -> None:
    lab, row, _ = _heartbeat_lab(tmp_path, replay_root, provider=provider)
    t = int(row.started_at)
    key = _heartbeat_key(row)
    if case == "heartbeat-then-lost":
        lab.storage.objects[key] = _heartbeat_body(row, f"{t + 5} started")
        _private_poll(lab, row.started_at + 60)
        del lab.storage.objects[key]
    elif case == "failed-first-upload":
        lab.storage.objects[key] = _heartbeat_body(row, f"{t + 5} started", f"{t + 6} checkout-start denied")

    saved = _time_out(lab, row)

    assert qa_lane_progress.start_class(saved) == expected
    assert diagnose(saved).stage == "accepted-without-checkpoint"
    if case in ("heartbeat-then-lost", "failed-first-upload"):
        assert saved.provider == qa_lane_progress.ProviderState("not-started", row.started_at + 60)


@pytest.mark.parametrize("_qa_runner_backend", ["fake"], indirect=True)
@pytest.mark.parametrize("beat", [False, True], ids=["no-heartbeat", "heartbeat"])
def test_heartbeat_does_not_change_a_lane_that_reached_a_checkpoint(
    tmp_path: Path, replay_root: Path, beat: bool,
) -> None:
    from tests.test_qa_cloud_checkpoints import note

    lab, row, _ = _heartbeat_lab(tmp_path, replay_root)
    t = int(row.started_at)
    lab.storage.objects[_first_live_key(row.runner, "s-1.json")] = note("s-1", "visible")
    if beat:
        lab.storage.objects[_heartbeat_key(row)] = _heartbeat_body(
            row, f"{t + 5} started", f"{t + 30} checkpoint ok", f"{t + 31} boot rejected")

    _private_poll(lab, row.started_at + 60)
    saved = _saved_startup(lab, row)

    assert (saved.reached, diagnose(saved).stage) == (Milestone.CHECKPOINT, "checkpoint-without-bundle")
    assert diagnose(saved).intervals == {
        "launch→accept": 0.0, "accept→activity": "unknown:not-observable",
        "activity→checkpoint": "unknown:not-observable", "checkpoint→bundle": "unknown:not-reached",
        "checkout": "unknown:not-reported", "boot": "unknown:not-reported", "doctor": "unknown:not-reported",
    }
    assert qa_lane_progress.start_class(saved) == "started"
    assert len(saved.uploads) == (2 if beat else 0)


@pytest.mark.parametrize("_qa_runner_backend", ["fake"], indirect=True)
def test_heartbeat_facts_survive_a_worker_restart(tmp_path: Path, replay_root: Path) -> None:
    lab, row, _ = _heartbeat_lab(tmp_path, replay_root)
    t = int(row.started_at)
    lab.storage.objects[_heartbeat_key(row)] = _heartbeat_body(row, f"{t + 5} started", f"{t + 12} boot expired")
    _private_poll(lab, row.started_at + 60)
    del lab.storage.objects[_heartbeat_key(row)]

    lab.worker = lab.new_worker()
    lab.worker.environ = {telemetry.REPLAY_ROOT_ENV: str(replay_root), "ORCH_QA_PROGRESS_ROOT": str(replay_root)}
    saved = _time_out(lab, row)

    assert saved.heartbeat_at == t + 12
    assert saved.uploads == {"boot": qa_lane_progress.Upload(t + 12, "expired")}
    assert qa_lane_progress.start_class(saved) == "started-then-stalled"


@pytest.mark.parametrize("_qa_runner_backend", ["fake"], indirect=True)
@pytest.mark.parametrize("entry", [
    "{t} boot https://bucket.example/qa/live/startup/boot.json?X-Amz-Signature=qa-canary-token",
    "{t} /home/qa/.claude/sessions/session_qa_canary.json ok",
    "{t} session_qa_canary started",
    "{t} boot ok qa-canary-token",
    "{t} result denied",
])
def test_heartbeat_identifiers_stay_out_of_progress_and_logs(tmp_path: Path, replay_root: Path, entry: str) -> None:
    lab, row, _ = _heartbeat_lab(tmp_path, replay_root)
    t = int(row.started_at)
    lab.storage.objects[_heartbeat_key(row)] = _heartbeat_body(row, f"{t + 5} started", entry.format(t=t + 6))
    fetch = lab.storage.fetch
    leaked = "https://bucket.example/qa/live/heartbeat?X-Amz-Signature=qa-canary-token /home/qa session_qa_canary"

    def leaky(key: str, dest: Path, cap: int) -> bool:
        if key == _heartbeat_key(row) and lab.run.now[0] >= row.started_at + 5 * 60:
            raise StorageError(leaked)
        return fetch(key, dest, cap)

    lab.storage.fetch = leaky
    _private_poll(lab, row.started_at + 60)
    saved = _time_out(lab, row)

    saved_files = sorted((lab.run.queue.path.parent / "qa-progress").rglob("*.json"))
    assert saved_files
    dumped = "\n".join([*(path.read_text() for path in saved_files), *lab.logs])
    for canary in ("bucket.example", "X-Amz-Signature", "qa-canary-token", "/home/qa", "session_qa_canary"):
        assert canary not in dumped
    if entry.endswith("result denied"):
        assert saved.uploads == {"result": qa_lane_progress.Upload(t + 6, "denied")}
    else:
        assert (saved.heartbeat_at, dict(saved.uploads)) == (None, {})


@pytest.mark.parametrize("_qa_runner_backend", ["claude-cloud"], indirect=True)
@pytest.mark.parametrize("case", ["lost-boot", "lost-after-checkout", "success"])
def test_rendered_startup_upload_attempts_reach_lane_progress(
    tmp_path: Path, replay_root: Path, attempt: Callable[..., _Attempt], case: str,
) -> None:
    port, counter, pid = free_port(), tmp_path / "boots", tmp_path / "server.pid"
    url = f"http://127.0.0.1:{port}/"
    env = {telemetry.REPLAY_ROOT_ENV: str(replay_root), "ORCH_QA_PROGRESS_ROOT": str(replay_root)}
    lane = attempt(_service_boot("finite", port, counter, pid), url, environ=env)
    lost = {"lost-boot": {"boot"}, "lost-after-checkout": {"boot", "ready", "doctor-passed"}, "success": set()}[case]
    lane.store.on_post = lambda key: 403 if any(key.endswith(f"/startup/{phase}.json") for phase in lost) else None
    try:
        lane.startup()
        assert counter.read_text() == "booted\n"
        lane.lab.tick()
        lane.lab.worker.stream_activity()
    finally:
        _kill(pid)

    saved = _saved_startup(lane.lab, lane.lane_row())

    assert {target: upload.outcome for target, upload in saved.uploads.items()} == {
        phase: "denied" if phase in lost else "ok"
        for phase in ("checkout-start", "checkout", "boot", "ready", "doctor-passed")
    }
    assert saved.heartbeat_at is not None
    assert qa_lane_progress.start_class(saved) == "started-then-stalled"
    progress = "\n".join(path.read_text() for path in (lane.lab.run.queue.path.parent / "qa-progress").rglob("*.json"))
    for leaked in (lane.store.url, STORE, SIGNATURE, str(tmp_path), _CANARY, "policy"):
        assert leaked not in progress


@pytest.mark.parametrize("_qa_runner_backend", ["claude-cloud"], indirect=True)
@pytest.mark.parametrize("streams", [False, True], ids=["no-replay-root", "private-progress"])
@pytest.mark.parametrize("entries,expected", [
    (("{t} started", "{t} checkout-start denied"), "started-then-stalled"),
    ((), "start-unconfirmed"),
])
def test_ended_claude_cloud_lane_reads_its_heartbeat_before_closing(
    tmp_path: Path, replay_root: Path, streams: bool, entries: tuple[str, ...], expected: str,
) -> None:
    lab = Lab(tmp_path, lanes=1, runners=("claude-cloud",))
    lab.worker.environ = (
        {telemetry.REPLAY_ROOT_ENV: str(replay_root), "ORCH_QA_PROGRESS_ROOT": str(replay_root)} if streams else {}
    )
    lab.enqueue(ids=1, runner="claude-cloud")
    lab.silent.add((0, 1))
    lab.tick()
    [row] = lab.worker._lanes("run-784-claude-cloud")
    t = int(row.started_at)
    if entries:
        lab.storage.objects[_heartbeat_key(row)] = _heartbeat_body(row, *(entry.format(t=t + 5) for entry in entries))
    lab.fakes["claude-cloud"].end(row.agent_id)
    lab.tick()
    if streams:
        lab.worker.stream_activity()

    assert [item[3:5] for item in lab.lanes()] == [("gap", "ended-without-result")]
    saved = _saved_startup(lab, row)
    assert qa_lane_progress.start_class(saved) == expected
    assert saved.heartbeat_at == (t + 5 if entries else None)


@pytest.mark.parametrize("_qa_runner_backend", ["fake"], indirect=True)
@pytest.mark.parametrize("case", ["timeout", "pass"])
def test_heartbeat_and_provider_facts_preserve_deadline_routing_and_verdict(
    tmp_path: Path, replay_root: Path, case: str,
) -> None:
    def run_variant(variant: str) -> tuple[tuple, str]:
        facts = variant == "facts"
        lab, row, _ = _heartbeat_lab(tmp_path / variant, replay_root, provider="not-started" if facts else None)
        t = int(row.started_at)
        if facts:
            lab.storage.objects[_heartbeat_key(row)] = _heartbeat_body(
                row, f"{t + 5} started", f"{t + 6} checkout-start ok", f"{t + 9} boot network",
            )
        _private_poll(lab, row.started_at + 60)
        with lab.run.queue.connect() as connection:
            job = job_from_row(connection.execute("SELECT * FROM jobs WHERE action = 'qa'").fetchone(), connection)
        deadline = _deadline(lab.worker._plan(job), row)
        if case == "timeout":
            _time_out(lab, row)
        else:
            lab.silent.discard((0, 1))
            lab.tick(2)
        launched = [name for name, fake in lab.fakes.items() for _ in fake.launched]
        observed = (deadline, launched, lab.lanes(), lab.header()["result"])
        return observed, qa_lane_progress.start_class(_saved_startup(lab, row))

    bare, bare_start = run_variant("bare")
    facts, facts_start = run_variant("facts")

    assert facts == bare
    assert bare[0] == 1000.0 + 5 * 60 and bare[1] == ["claude-cloud"]
    assert (bare[2][0][3:5], bare[3]) == (
        (("timed-out", "no-result-in-time"), "BLOCKED") if case == "timeout" else (("reported", None), "PASS")
    )
    assert (bare_start, facts_start) == (
        ("start-unconfirmed", "started-then-stalled") if case == "timeout" else ("started", "started")
    )


def _heartbeat_record(lab: Lab, row: LaneRow) -> qa_lane_progress.HeartbeatRecord:
    recorder = qa_lane_progress.ProgressRecorder(lab.run.queue.path.parent / "qa-progress")
    return recorder.load_heartbeat(qa_lane_progress.Attempt(row.lane_id, row.run_id, row.attempt, row.runner))



def _private_env(root: Path) -> dict[str, str]:
    return {telemetry.REPLAY_ROOT_ENV: str(root), "ORCH_QA_PROGRESS_ROOT": str(root)}


def _private_signed_lab(tmp_path: Path, root: Path, runner: str = "claude-cloud") -> Lab:
    lab = _signed_lab(tmp_path, runner)
    sign = lab.storage.sign_upload

    def recorded(key: str, max_bytes: int, expires_s: int):
        lab.storage.signed.append(("upload", key, expires_s))
        return sign(key, max_bytes, expires_s)

    lab.storage.sign_upload = recorded
    lab.worker.environ = _private_env(root)
    lab.fakes[runner].activity = Activity()
    return lab


def _launch_for_offer(tmp_path: Path, root: Path, case: str) -> tuple[Lab, LaneRow]:
    runner = "cursor-cloud" if case == "unsupported-runner" else "claude-cloud"
    ids = 37 if case == "both-omitted" else 1
    pad = ""
    if case == "heartbeat-alone-omitted":
        probe = _private_signed_lab(tmp_path / "probe", root)
        probe.enqueue(ids=ids)
        probe.tick()
        [unpadded] = probe.launched()
        assert "qa-heartbeat 1" in unpadded.brief
        pad = "x" * (131072 - len(unpadded.brief.encode()))
    lab = _private_signed_lab(tmp_path / "run", root, runner)
    lab.enqueue(ids=ids, runner=runner, pad=pad)
    lab.silent.add((0, 1))
    if case == "adopted":
        _crash_after_launch(lab)
        _restart_with_longer_boot(lab)
        lab.worker.environ = _private_env(root)
    lab.tick()
    [row] = lab.worker._lanes(f"run-784-{runner}")
    return lab, row


@pytest.mark.parametrize("_qa_runner_backend", ["fake"], indirect=True)
@pytest.mark.parametrize("case,offer,startup", [
    ("requested", "requested", "requested"),
    ("heartbeat-alone-omitted", "omitted:brief-size", "requested"),
    ("both-omitted", "omitted:brief-size", "omitted:argument-cap"),
    ("unsupported-runner", "not-offered", "requested"),
    ("adopted", "unknown", "unknown"),
    ("legacy", "unknown", "requested"),
])
def test_heartbeat_offer_follows_the_final_brief(
    tmp_path: Path, replay_root: Path, case: str, offer: str, startup: str,
) -> None:
    lab, row = _launch_for_offer(tmp_path, replay_root, case)
    [lane] = lab.launched()
    if case in ("requested", "heartbeat-alone-omitted", "both-omitted"):
        assert ("qa-heartbeat 1" in lane.brief) is (offer == "requested")
    if case == "heartbeat-alone-omitted":
        assert ("upload", _heartbeat_key(row), 5 * 60 + UPLOAD_LAUNCH_ALLOWANCE) in lab.storage.signed
        assert _receipts(lane.brief)
    if case == "legacy":
        recorder = qa_lane_progress.ProgressRecorder(lab.run.queue.path.parent / "qa-progress")
        recorder.heartbeat_path(_heartbeat_record(lab, row).attempt).unlink()
        _private_poll(lab, row.started_at + 34)

    record = _heartbeat_record(lab, row)
    saved = _saved_startup(lab, row)
    assert (record.offer, saved.startup_offer) == (offer, startup)
    assert dict(record.counts) == ({"absent": 1} if case == "legacy" else {})
    progress = lab.run.queue.path.parent / "qa-progress"
    shutil.rmtree(progress / "heartbeat")
    without = _saved_startup(lab, row)
    assert (qa_lane_progress.start_class(saved), diagnose(saved).stage) == (
        qa_lane_progress.start_class(without), diagnose(without).stage
    )


def _variant_root(replay_root: Path, name: str) -> Path:
    root = replay_root.parent / name
    root.mkdir(mode=0o755)
    root.chmod(0o755)
    (root / "qa").mkdir()
    (root / "qa").chmod(0o750)
    return root


def _refuse_heartbeat(lab: Lab, row: LaneRow) -> None:
    fetch = lab.storage.fetch

    def refuse(key: str, dest: Path, cap: int) -> bool:
        if key == _heartbeat_key(row):
            raise StorageError(STREAM_SECRET)
        return fetch(key, dest, cap)

    lab.storage.fetch = refuse


@pytest.mark.parametrize("_qa_runner_backend", ["fake"], indirect=True)
def test_heartbeat_channel_distinguishes_each_read_after_a_healthy_checkout(
    tmp_path: Path, replay_root: Path,
) -> None:
    def run(case: str) -> tuple[str, qa_lane_progress.HeartbeatRecord, qa_lane_progress.LaneProgress, tuple, tuple]:
        lab, row, receipts = _heartbeat_lab(tmp_path / case, _variant_root(replay_root, case))
        t = int(row.started_at)
        lab.storage.objects[_first_live_key(row.runner, "startup/checkout.json")] = receipts["checkout"]
        if case == "read-failed":
            _refuse_heartbeat(lab, row)
        elif case == "malformed":
            lab.storage.objects[_heartbeat_key(row)] = b"qa-heartbeat 1 not a header\n"
        elif case == "wrong-attempt":
            lab.storage.objects[_heartbeat_key(row)] = _heartbeat_body(row, f"{t + 5} started", attempt=2)
        elif case == "valid":
            lab.storage.objects[_heartbeat_key(row)] = _heartbeat_body(row, f"{t + 5} started")
        before = qa_lane_progress.heartbeat_channel(_heartbeat_record(lab, row))
        _private_poll(lab, row.started_at + 34)
        saved = _saved_startup(lab, row)
        observation = _observation(lab, row)
        startup = (saved.reached, diagnose(saved).stage, saved.observer, replace(observation, attempt=None))
        _time_out(lab, row)
        assert STREAM_SECRET not in "\n".join(lab.logs)
        return before, _heartbeat_record(lab, row), saved, startup, (lab.lanes(), lab.header()["result"])

    cases = ["absent", "read-failed", "malformed", "wrong-attempt", "valid"]
    runs = {case: run(case) for case in cases}

    assert {case: before for case, (before, *_) in runs.items()} == dict.fromkeys(cases, "no-read")
    channels = {case: qa_lane_progress.heartbeat_channel(record) for case, (_, record, *_) in runs.items()}
    assert channels == {
        "absent": "absent", "read-failed": "read-failed", "malformed": "rejected", "wrong-attempt": "rejected",
        "valid": "valid",
    }
    for case in ("malformed", "wrong-attempt"):
        _, record, saved, *_ = runs[case]
        assert (record.counts.get("valid", 0), record.first_seen_at) == (0, None)
        assert (saved.heartbeat_at, dict(saved.uploads)) == (None, {})
    startups = [startup for _, _, _, startup, _ in runs.values()]
    assert startups == [startups[0]] * len(cases)
    assert startups[0][:3] == (Milestone.CHECKOUT_DONE, "checkout-without-boot", "available")
    outcomes = [outcome for *_, outcome in runs.values()]
    assert outcomes == [outcomes[0]] * len(cases)
    assert [item[3:5] for item in outcomes[0][0]] == [("timed-out", "no-result-in-time")]
    assert outcomes[0][1] == "BLOCKED"


@pytest.mark.parametrize("_qa_runner_backend", ["fake"], indirect=True)
def test_late_heartbeat_keeps_first_worker_sight_and_survives_errors_and_restart(
    tmp_path: Path, replay_root: Path,
) -> None:
    lab, row, receipts = _heartbeat_lab(tmp_path, replay_root)
    t = row.started_at
    lab.storage.objects[_first_live_key(row.runner, "startup/checkout.json")] = receipts["checkout"]

    _private_poll(lab, t + 34)
    missed = _heartbeat_record(lab, row)
    assert (qa_lane_progress.heartbeat_channel(missed), missed.first_miss_at) == ("absent", t + 34)

    lab.storage.objects[_heartbeat_key(row)] = _heartbeat_body(row, f"{int(t) + 30} started")
    _private_poll(lab, t + 140)
    seen = _heartbeat_record(lab, row)
    assert (seen.first_miss_at, seen.first_seen_at, _saved_startup(lab, row).heartbeat_at) == (t + 34, t + 140, t + 30)

    _private_poll(lab, t + 170)
    assert (_heartbeat_record(lab, row).first_seen_at, _heartbeat_record(lab, row).counts["valid"]) == (t + 140, 2)

    _refuse_heartbeat(lab, row)
    _private_poll(lab, t + 200)
    failed = _heartbeat_record(lab, row)
    retained = (failed.first_miss_at, failed.first_seen_at, failed.counts["valid"], _saved_startup(lab, row).heartbeat_at)
    assert failed.last_read == qa_lane_progress.HeartbeatLastRead(t + 200, "read-failed")
    assert retained == (t + 34, t + 140, 2, t + 30)

    lab.worker = lab.new_worker()
    lab.worker.environ = _private_env(replay_root)
    _private_poll(lab, t + 230)
    restarted = _heartbeat_record(lab, row)
    assert (
        restarted.first_miss_at, restarted.first_seen_at, restarted.counts["valid"],
        _saved_startup(lab, row).heartbeat_at,
    ) == retained
    assert (restarted.offer, restarted.counts["read-failed"]) == ("requested", 2)

    path = qa_lane_progress.ProgressRecorder(lab.run.queue.path.parent / "qa-progress").heartbeat_path(restarted.attempt)
    first = path.read_bytes()
    lab.worker._read_heartbeat(replace(row, attempt=2), REPO)
    second = _heartbeat_record(lab, replace(row, attempt=2))
    assert (second.offer, dict(second.counts), second.first_seen_at) == ("unknown", {"absent": 1}, None)
    assert path.read_bytes() == first


@pytest.mark.parametrize("_qa_runner_backend", ["fake"], indirect=True)
def test_heartbeat_diagnostics_never_change_storage_launch_deadline_stop_routing_or_result(
    tmp_path: Path, replay_root: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    recorder = qa_lane_progress.ProgressRecorder

    def run(variant: str) -> tuple[str, Lab, Path]:
        with monkeypatch.context() as patch:
            if variant == "absent":
                patch.setattr(recorder, "record_heartbeat_offer", lambda *_: None)
                patch.setattr(recorder, "record_heartbeat_read", lambda *_: None)
            elif variant == "failing":
                def fail(*_):
                    raise OSError(STREAM_SECRET)

                patch.setattr(recorder, "record_heartbeat_offer", fail)
                patch.setattr(recorder, "record_heartbeat_read", fail)
            root = _variant_root(replay_root, variant)
            lab, row, _ = _heartbeat_lab(tmp_path / variant, root)
            t = int(row.started_at)
            lab.storage.objects[_heartbeat_key(row)] = body = _heartbeat_body(
                row, f"{t + 5} started", f"{t + 9} checkout ok")
            _private_poll(lab, row.started_at + 60)
            with lab.run.queue.connect() as connection:
                job = job_from_row(connection.execute("SELECT * FROM jobs WHERE action = 'qa'").fetchone(), connection)
            deadline = _deadline(lab.worker._plan(job), row)
            _time_out(lab, row)
        progress = lab.run.queue.path.parent / "qa-progress"
        observed = {
            "storage": (lab.storage.signed, lab.storage.fetched, lab.storage.listed),
            "launches": len(lab.launched()),
            "deadline": deadline,
            "stopped": lab.fakes["claude-cloud"].stopped,
            "lanes": lab.lanes(),
            "result": lab.header()["result"],
            "posted": lab.posted,
            "replay": {str(p.relative_to(root)): p.read_bytes().decode() for p in root.rglob("*") if p.is_file()},
            "progress": {p.name: p.read_text() for p in progress.glob("*.json")},
            "loaded": load_progress(progress),
            "files": sorted(
                str(p.relative_to(progress)) for p in progress.rglob("*") if not {"heartbeat", "build"} & set(p.parts)
            ),
        }
        dumped = json.dumps(observed, default=str, sort_keys=True).replace(row.lane_id, "<lane>")
        return dumped, lab, progress / "heartbeat", body.decode().splitlines()

    runs = {variant: run(variant) for variant in ("present", "absent", "failing")}

    assert runs["present"][0] == runs["absent"][0] == runs["failing"][0]
    assert '"launches": 1' in runs["present"][0] and '"result": "BLOCKED"' in runs["present"][0]
    assert [variant for variant, (_, _, beat, _) in runs.items() if beat.exists()] == ["present"]
    [record] = runs["present"][2].glob("*.json")
    assert set(json.loads(record.read_text())) == qa_lane_progress.HEARTBEAT_KEYS
    failing_logs = runs["failing"][1].logs
    assert [line for line in failing_logs if line.startswith("qa progress:")] == ["qa progress: OSError"]
    texts = [record.read_text(), *(line for _, lab, _, _ in runs.values() for line in lab.logs)]
    for canary in (STREAM_SECRET, "store.example", "X-Amz-Signature", str(tmp_path), *runs["present"][3]):
        assert not [text for text in texts if canary in text], canary


_BUILD_A = "0a1b2c3d4e5f"
_BUILD_B = "f5e4d3c2b1a0"


def _build_rows(lab: Lab) -> list[LaneRow]:
    with lab.run.queue.connect() as connection:
        return [LaneRow.of(row) for row in connection.execute("SELECT * FROM qa_lanes ORDER BY slice, attempt")]


def _build_record(lab: Lab, row: LaneRow) -> tuple[str, str | None, str | None] | None:
    attempt = qa_lane_progress.Attempt(row.lane_id, row.run_id, row.attempt, row.runner)
    record = qa_lane_progress.ProgressRecorder(lab.run.queue.path.parent / "qa-progress").load_build(attempt)
    return None if record is None else (record.launched_by, record.observed_by, record.closed_by)


def _build_path(lab: Lab, row: LaneRow) -> Path:
    attempt = qa_lane_progress.Attempt(row.lane_id, row.run_id, row.attempt, row.runner)
    return qa_lane_progress.ProgressRecorder(lab.run.queue.path.parent / "qa-progress").build_path(attempt)


def test_build_attribution_names_the_loaded_process_not_the_checkout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from lib import checkout_sha, health

    lab = Lab(tmp_path, lanes=1)
    lab.worker.version = _BUILD_A
    lab.enqueue(ids=2)
    lab.silent.add((0, 1))
    lab.tick()
    [row] = _build_rows(lab)
    assert row.state == "running"

    consulted: list[str] = []

    def moved_checkout(*args: object, **kwargs: object) -> str:
        consulted.append("checkout_sha")
        return _BUILD_B + "0" * 28

    monkeypatch.setattr(checkout_sha, "checkout_sha", moved_checkout)
    monkeypatch.setattr(health, "checkout_sha", moved_checkout)
    monkeypatch.setattr(health, "STARTED_SHA", _BUILD_B + "0" * 28)
    monkeypatch.setattr(health, "LOADED_VERSION", _BUILD_B)
    git_calls: list[object] = []
    popen = subprocess.Popen

    class CountingPopen(popen):  # type: ignore[misc, valid-type]
        def __init__(self, args: Any, *rest: Any, **kwargs: Any) -> None:
            argv = [args] if isinstance(args, (str, bytes, os.PathLike)) else list(args)
            if argv and Path(os.fsdecode(argv[0])).name == "git":
                git_calls.append(args)
            super().__init__(args, *rest, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", CountingPopen)
    lab.tick(4)

    [row] = _build_rows(lab)
    assert row.state == "running" and row.commit == HEAD_A
    assert _build_record(lab, row) == (_BUILD_A, _BUILD_A, None)
    assert git_calls == [] and consulted == []

    lab.silent.clear()
    lab.tick()
    [row] = _build_rows(lab)
    assert row.state == "reported"
    assert _build_record(lab, row) == (_BUILD_A, _BUILD_A, _BUILD_A)
    assert git_calls == [] and consulted == []


@pytest.mark.parametrize("case", ["launched", "legacy", "missing-version"])
def test_build_attribution_survives_adoption(tmp_path: Path, case: str) -> None:
    lab = Lab(tmp_path, lanes=1)
    lab.worker.version = None if case == "missing-version" else _BUILD_A
    lab.enqueue(ids=2)
    lab.silent.add((0, 1))
    lab.tick(2)
    [row] = _build_rows(lab)
    launcher = "unknown" if case == "missing-version" else _BUILD_A
    assert _build_record(lab, row) == (launcher, launcher, None)
    if case == "legacy":
        _build_path(lab, row).unlink()
        launcher = "unknown"

    lab.worker = lab.new_worker()
    lab.worker.version = _BUILD_B
    lab.tick()
    assert _build_record(lab, row) == (launcher, _BUILD_B, None)
    lab.silent.clear()
    lab.tick()

    [row] = _build_rows(lab)
    assert row.state == "reported"
    assert _build_record(lab, row) == (launcher, _BUILD_B, _BUILD_B)


@pytest.mark.parametrize("case", ["adopted", "legacy", "relaunched"])
def test_build_attribution_replayed_launch_keeps_launcher(tmp_path: Path, case: str) -> None:
    lab = Lab(tmp_path, lanes=1)
    lab.worker.version = _BUILD_A
    lab.enqueue(ids=2)
    _crash_after_launch(lab)
    [row] = _build_rows(lab)
    assert row.state == "launching" and row.agent_id is None
    assert _build_record(lab, row) == (_BUILD_A, None, None)
    if case == "legacy":
        _build_path(lab, row).unlink()
    double = lab.fakes["claude-cloud"]
    if case == "relaunched":
        launch = double.launch
        double.launch = lambda lane: replace(launch(lane), adopted=False)  # type: ignore[method-assign]

    lab.worker = lab.new_worker()
    lab.worker.version = _BUILD_B
    lab.tick(2)

    [row] = _build_rows(lab)
    assert row.state == "reported"
    launcher = {"adopted": _BUILD_A, "legacy": "unknown", "relaunched": _BUILD_B}[case]
    assert _build_record(lab, row) == (launcher, _BUILD_B, _BUILD_B)


def test_build_attribution_new_attempt_by_b_is_separate(tmp_path: Path) -> None:
    lab = Lab(tmp_path, lanes=1)
    lab.worker.version = _BUILD_A
    lab.enqueue(ids=2)
    lab.silent.add((0, 1))
    lab.tick()

    lab.worker = lab.new_worker()
    lab.worker.version = _BUILD_B
    lab.silent.clear()
    lab.broken[(0, 1)] = lambda result: result.pop("commit")
    lab.tick()
    first, second = _build_rows(lab)
    assert (first.state, first.reason, second.attempt) == ("dropped", "wrong-commit", 2)
    closed = _build_path(lab, first).read_bytes()
    lab.tick(3)

    first, second = _build_rows(lab)
    assert (first.state, second.state) == ("dropped", "reported")
    assert _build_path(lab, first).read_bytes() == closed
    assert _build_record(lab, first) == (_BUILD_A, _BUILD_B, _BUILD_B)
    assert _build_record(lab, second) == (_BUILD_B, _BUILD_B, _BUILD_B)


@pytest.mark.parametrize(
    "version", [None, "", "A" * 12, "a" * 40, "0a1b2c3d4e5", socket.gethostname(), "user@acct", 0xA1B2C3D4E5F6],
    ids=["none", "empty", "upper", "full-sha", "short", "hostname", "account", "int"],
)
def test_build_attribution_rejects_malformed_versions(tmp_path: Path, version: object) -> None:
    import getpass

    lab = Lab(tmp_path, lanes=1)
    lab.worker.version = version  # type: ignore[assignment]
    lab.enqueue(ids=2)
    lab.broken[(0, 1)] = lambda result: result.pop("commit")
    lab.tick(4)

    rows = _build_rows(lab)
    assert [row.state for row in rows] == ["dropped", "reported"]
    private = {str(Path.home()), socket.gethostname(), getpass.getuser(), str(tmp_path)}
    for row in rows:
        assert _build_record(lab, row) == ("unknown", "unknown", "unknown")
        stored = json.loads(_build_path(lab, row).read_text())
        assert stored == {
            "schema": 1, "lane_id": row.lane_id, "run_id": row.run_id, "attempt": row.attempt, "runner": row.runner,
            "launched_by": "unknown", "observed_by": "unknown", "closed_by": "unknown",
        }
        assert not [value for value in stored.values() for text in private if text in str(value)]


def _attribution_flow(tmp_path: Path, mode: str) -> dict[str, object]:
    calls: list[tuple] = []
    linear = HttpLinear("lab-linear-key", post=lambda *args: calls.append(args) or NO_COMMENTS)
    lab = Lab(tmp_path, lanes=2, linear=linear)
    lab.worker.version = _BUILD_A
    job_id = lab.enqueue(ids=3)
    lab.broken[(0, 1)] = lambda result: result.pop("commit")
    lab.silent.add((1, 1))
    transitions = []
    with pytest.MonkeyPatch.context() as patch:
        if mode == "off":
            patch.setattr(QaWorker, "_attribute_build", lambda self, row, role: None)
        elif mode == "failing":
            def unwritable(self: object, attempt: object, version: object, role: object) -> None:
                raise OSError("disk full")

            patch.setattr(qa_lane_progress.ProgressRecorder, "attribute_build", unwritable)
        workers = [lab.worker]
        for tick in range(16):
            if tick == 3:
                lab.worker = lab.new_worker()
                workers.append(lab.worker)
                lab.worker.version = _BUILD_B
            lab.tick()
            transitions.append(lab.lanes())
    progress = lab.run.queue.path.parent / "qa-progress"
    names = {row.lane_id: f"slice{row.slice}-attempt{row.attempt}" for row in _build_rows(lab)}
    files = sorted(
        re.sub("[0-9a-f]{32}", lambda found: names[found[0]], str(path.relative_to(tmp_path)))
        for root in (lab.root, progress) for path in root.rglob("*")
        if path.is_file() and progress / "build" not in path.parents
    )
    build = progress / "build"
    return {
        "transitions": transitions,
        "job": lab.run.rows("SELECT state FROM jobs WHERE id = ?", job_id),
        "posted": list(lab.posted.values()),
        "linear": calls,
        "files": files,
        "progress": sorted(
            json.dumps({**record, "lane_id": names[record["lane_id"]]}, sort_keys=True)
            for record in load_progress(progress)
        ),
        "logs": lab.logs,
        "builds": sorted(path.name for path in build.iterdir()) if build.is_dir() else [],
        "rows": len(_build_rows(lab)),
        "errors": [sorted(names[lane_id] for lane_id in worker._progress_errors) for worker in workers],
    }


def test_build_attribution_failure_leaves_qa_unchanged(tmp_path: Path) -> None:
    runs = {mode: _attribution_flow(tmp_path / mode, mode) for mode in ("off", "healthy", "failing")}

    assert runs["off"]["files"] and runs["off"]["progress"]
    for key in ("transitions", "job", "posted", "linear", "files", "progress"):
        assert runs["healthy"][key] == runs["off"][key] == runs["failing"][key], key
    assert runs["off"]["logs"] == runs["healthy"]["logs"]
    failing_logs = runs["failing"]["logs"]
    assert isinstance(failing_logs, list)
    assert [line for line in failing_logs if line != "qa progress: OSError"] == runs["off"]["logs"]
    assert runs["failing"]["errors"] == [["slice0-attempt1", "slice0-attempt2", "slice1-attempt1"], ["slice1-attempt1"]]
    assert failing_logs.count("qa progress: OSError") == 4
    assert runs["off"]["builds"] == runs["failing"]["builds"] == []
    assert len(runs["healthy"]["builds"]) == runs["healthy"]["rows"]  # type: ignore[arg-type]


def _build_files(lab: Lab) -> list[str]:
    build = lab.run.queue.path.parent / "qa-progress" / "build"
    return sorted(path.name for path in build.iterdir()) if build.is_dir() else []


@pytest.mark.parametrize("ids", [37, 38])
def test_build_attribution_never_claims_a_brief_refused_launch(tmp_path: Path, ids: int) -> None:
    lab = _signed_lab(tmp_path)
    lab.worker.version = _BUILD_A
    lab.enqueue(ids=ids)
    lab.tick(3)

    [row] = _build_rows(lab)
    if ids == 37:
        assert len(lab.launched()) == 1
        assert _build_record(lab, row) is not None and _build_record(lab, row)[0] == _BUILD_A
        return
    assert lab.launched() == []
    assert (row.state, row.reason, row.launch_called_at, row.agent_id) == (
        "gap", "launch-failed:BriefTooLarge", None, None,
    )
    assert _build_files(lab) == []


@pytest.mark.parametrize("_qa_runner_backend", ["fake"], indirect=True)
@pytest.mark.parametrize("fallback", [True, False], ids=["fallback", "no-fallback"])
def test_build_attribution_never_claims_a_trial_refused_launch(
    tmp_path: Path, trial_env: dict[str, object], fallback: bool,
) -> None:
    lab, transport = _gemini_lab(tmp_path, trial_env)
    lab.worker.version = _BUILD_A
    fallbacks = ("claude-cloud",) if fallback else ()
    _enqueue_assigned(lab, "6711", GEMINI_TRIAL, *fallbacks, model="gemini-4-neon-high")
    lab.tick(6)

    assert transport.starts == []
    if not fallback:
        assert lab.run.rows("SELECT lane_id FROM qa_lanes") == []
        assert _build_files(lab) == []
        return
    [row] = _build_rows(lab)
    assert row.runner == "claude-cloud" and len(lab.fakes["claude-cloud"].launched) == 1
    assert _build_files(lab) == [_build_path(lab, row).name]
    assert _build_record(lab, row) == (_BUILD_A, _BUILD_A, None)


@pytest.mark.parametrize("ids", [37, 38])
def test_build_attribution_recovered_brief_refusal_withdraws_the_stamp(tmp_path: Path, ids: int) -> None:
    lab = _signed_lab(tmp_path)
    lab.worker.version = _BUILD_A
    lab.enqueue(ids=ids)
    fake = lab.fakes["claude-cloud"]
    launch = fake.launch

    def crash(_lane):
        raise SystemExit("worker killed")

    fake.launch = crash
    with pytest.raises(SystemExit):
        lab.tick()
    fake.launch = launch
    [row] = _build_rows(lab)
    assert row.launch_called_at is not None and _build_record(lab, row) == (_BUILD_A, None, None)

    lab.worker = lab.new_worker()
    lab.worker.version = _BUILD_B
    lab.tick(3)

    [row] = _build_rows(lab)
    if ids == 37:
        assert len(lab.launched()) == 1
        assert _build_record(lab, row) == (_BUILD_B, _BUILD_B, _BUILD_B)
        return
    assert lab.launched() == []
    assert (row.state, row.reason, row.launch_called_at, row.agent_id) == ("gap", "launch-failed:BriefTooLarge", None, None)
    assert _build_files(lab) == []


@pytest.mark.parametrize("_qa_runner_backend", ["fake"], indirect=True)
def test_build_attribution_never_claims_a_retry_trial_refusal(tmp_path: Path, trial_env: dict[str, object]) -> None:
    lab, transport = _gemini_lab(tmp_path, trial_env)
    lab.worker.version = _BUILD_A
    transport.model = NEON_LOW
    lab.silent.clear()
    lab.broken[(0, 1)] = lambda result: result.pop("commit")
    _enqueue_assigned(lab, "6770", GEMINI_TRIAL, model=NEON_LOW)
    lab.tick(4)

    assert len(transport.starts) == 1
    assert lab.lanes() == [
        (0, "head", 1, "dropped", "wrong-commit", GEMINI_TRIAL),
        (0, "head", 2, "gap", "trial-refused:lane-shape", GEMINI_TRIAL),
    ]
    first, second = _build_rows(lab)
    assert second.agent_id is None and second.launch_called_at is not None
    assert _build_record(lab, first) == (_BUILD_A, _BUILD_A, _BUILD_A)
    assert _build_files(lab) == [_build_path(lab, first).name]


def _checkout_stall_lab(
    tmp_path: Path,
    root: Path,
    *,
    runner: str = "claude-cloud",
    shadow: str | None = None,
    enforce: str | None = None,
    timeout_minutes: int = 20,
) -> tuple[Lab, LaneRow, dict[str, bytes]]:
    lab = Lab(tmp_path, lanes=1, runners=(runner,), timeout_minutes=timeout_minutes)
    env = _private_env(root)
    if shadow is not None:
        env["ORCH_QA_CHECKOUT_STALL_SHADOW"] = shadow
    if enforce is not None:
        env["ORCH_QA_CHECKOUT_STALL_ENFORCE"] = enforce
    lab.worker.environ = env
    lab.fakes[runner].activity = Activity()
    lab.enqueue(ids=1, runner=runner, timeout_seconds=timeout_minutes * 60)
    lab.silent.add((0, 1))
    lab.tick()
    [row] = lab.worker._lanes(f"run-784-{runner}")
    receipts = {key: json.dumps(value).encode() for key, value in _receipts(lab.launched()[0].brief).items()}
    return lab, row, receipts


def _checkout_stall_events(lab: Lab, job_id: str) -> list[str]:
    return [
        str(detail)
        for (detail,) in lab.run.rows(
            "SELECT detail FROM job_events WHERE job_id = ? AND event = 'qa-checkout-stall' ORDER BY id",
            job_id,
        )
    ]


def _stall_pair(detail: str) -> tuple[str, str]:
    pair = detail.split(": ", 1)[1].split(" ", 1)[0]
    decision, _, reason = pair.partition(":")
    return decision, reason


def _collapse(pairs: Sequence[tuple[str, str]]) -> list[tuple[str, str]]:
    collapsed: list[tuple[str, str]] = []
    for pair in pairs:
        if not collapsed or collapsed[-1] != pair:
            collapsed.append(pair)
    return collapsed


@pytest.mark.parametrize("_qa_runner_backend", ["fake"], indirect=True)
def test_checkout_stall_shadow_reaches_candidate_at_900_observed_seconds(
    tmp_path: Path, replay_root: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    lab, row, receipts = _checkout_stall_lab(tmp_path, replay_root, shadow=REPO.upper())
    captured: list[tuple[qa_checkout_stall.StallInput, qa_checkout_stall.StallPolicy, qa_checkout_stall.StallDecision]] = []
    real_evaluate = qa_checkout_stall.evaluate

    def spy_evaluate(
        item: qa_checkout_stall.StallInput, policy: qa_checkout_stall.StallPolicy,
    ) -> qa_checkout_stall.StallDecision:
        result = real_evaluate(item, policy)
        captured.append((item, policy, result))
        return result

    monkeypatch.setattr(qa_checkout_stall, "evaluate", spy_evaluate)

    checkout_at = row.started_at + 34
    lab.storage.objects[_first_live_key(row.runner, "startup/checkout.json")] = receipts["checkout"]
    _private_poll(lab, checkout_at)
    assert _saved_startup(lab, row).reached == Milestone.CHECKOUT_DONE
    assert _heartbeat_record(lab, row).offer == "requested"

    for elapsed in range(15, 886, 15):
        _private_poll(lab, checkout_at + elapsed)

    _poll_at(lab, checkout_at + 899)
    events_899 = _checkout_stall_events(lab, row.job_id)
    assert [_stall_pair(detail) for detail in events_899] == [
        ("abstain", "no-verified-checkout"),
        ("wait", "below-threshold"),
    ]
    input_899, policy_899, decision_899 = captured[-1]
    assert input_899.cutoff == checkout_at + 899
    assert (decision_899.decision, decision_899.reason) == ("wait", "below-threshold")
    assert real_evaluate(input_899, policy_899) == qa_checkout_stall.StallDecision(
        "wait", "below-threshold", checkout_at, 899.0, None,
    )
    assert input_899.progress == _saved_startup(lab, row)
    assert input_899.record == _observation(lab, row)
    assert input_899.heartbeat == _heartbeat_record(lab, row)
    assert input_899.heartbeat_record is not None
    assert input_899.heartbeat_record.counts["listed-empty"] == 60
    lab.worker.stream_activity()

    _poll_at(lab, checkout_at + 900)
    events_900 = _checkout_stall_events(lab, row.job_id)
    assert [_stall_pair(detail) for detail in events_900] == [
        ("abstain", "no-verified-checkout"),
        ("wait", "below-threshold"),
        ("candidate", "threshold-met"),
    ]
    assert events_900[-1] == (
        f"lane {row.lane_no} ({row.lane_id}) attempt {row.attempt}: candidate:threshold-met observed=900s"
    )
    assert events_900[-1] in lab.logs
    input_900, policy_900, decision_900 = captured[-1]
    assert input_900.cutoff == checkout_at + 900
    assert (decision_900.decision, decision_900.reason) == ("candidate", "threshold-met")
    assert real_evaluate(input_900, policy_900) == qa_checkout_stall.StallDecision(
        "candidate", "threshold-met", checkout_at, 900.0, checkout_at + 900,
    )
    assert input_900.progress == _saved_startup(lab, row)
    assert input_900.record == _observation(lab, row)
    assert input_900.heartbeat == _heartbeat_record(lab, row)
    assert input_900.heartbeat_record is not None
    assert input_900.heartbeat_record.counts["listed-empty"] == 61
    assert lab.fakes["claude-cloud"].stopped == []


@pytest.mark.parametrize("_qa_runner_backend", ["fake"], indirect=True)
@pytest.mark.parametrize("case", ["unset", "other-repo", "cursor-cloud", "shadow"])
def test_checkout_stall_shadow_scope_never_acts(
    tmp_path: Path, replay_root: Path, monkeypatch: pytest.MonkeyPatch, case: str,
) -> None:
    def run(variant: str, runner: str) -> tuple[float, list[tuple], str, list[str], list[tuple[str, str]], list[str]]:
        shadow = {
            "unset": None,
            "other-repo": "other/repo",
            "cursor-cloud": REPO,
            "shadow": f"other/repo, {REPO}",
        }[variant]
        root = _variant_root(replay_root, f"{case}-{variant}")
        lab, row, receipts = _checkout_stall_lab(tmp_path / f"{case}-{variant}", root, runner=runner, shadow=shadow)
        with lab.run.queue.connect() as connection:
            job = job_from_row(connection.execute("SELECT * FROM jobs WHERE action = 'qa'").fetchone(), connection)
        plan = lab.worker._plan(job)
        expected_deadline = row.started_at + 20 * 60
        assert _deadline(plan, row) == expected_deadline

        seen: list[tuple[str, str]] = []
        real_evaluate = qa_checkout_stall.evaluate

        def spy_evaluate(
            item: qa_checkout_stall.StallInput, policy: qa_checkout_stall.StallPolicy,
        ) -> qa_checkout_stall.StallDecision:
            result = real_evaluate(item, policy)
            seen.append((result.decision, result.reason))
            return result

        with monkeypatch.context() as patch:
            patch.setattr(qa_checkout_stall, "evaluate", spy_evaluate)
            checkout_at = row.started_at + 34
            lab.storage.objects[_first_live_key(row.runner, "startup/checkout.json")] = receipts["checkout"]
            _private_poll(lab, checkout_at)
            for elapsed in range(15, 931, 15):
                _private_poll(lab, checkout_at + elapsed)
                assert lab.fakes[runner].stopped == []
                assert [item[3] for item in lab.lanes()] == ["running"]
                assert _deadline(plan, row) == expected_deadline

            for restart_at in (checkout_at + 945, checkout_at + 960):
                env = dict(lab.worker.environ)
                lab.worker = lab.new_worker()
                lab.worker.environ = env
                _poll_at(lab, restart_at)
                assert lab.fakes[runner].stopped == []
                assert [item[3] for item in lab.lanes()] == ["running"]
                assert _deadline(plan, row) == expected_deadline

            _private_poll(lab, expected_deadline)
        assert lab.fakes[runner].stopped == [row.agent_id]
        assert (row.lane_id, row.attempt) not in lab.worker._heartbeat_reads
        return expected_deadline, lab.lanes(), lab.header()["result"], _checkout_stall_events(lab, row.job_id), seen, lab.logs

    runner = "cursor-cloud" if case == "cursor-cloud" else "claude-cloud"
    baseline = run("unset", runner)
    result = baseline if case == "unset" else run(case, runner)

    assert result[:3] == baseline[:3]
    assert [item[3:5] for item in result[1]] == [("timed-out", "no-result-in-time")]
    assert result[2] == "BLOCKED"

    events, seen, logs = result[3], result[4], result[5]
    if case == "shadow":
        pairs = [_stall_pair(detail) for detail in events]
        assert pairs == _collapse(seen)
        assert pairs == [
            ("abstain", "no-verified-checkout"),
            ("wait", "below-threshold"),
            ("candidate", "threshold-met"),
            ("abstain", "liveness-unmonitored"),
        ]
        assert all(left != right for left, right in zip(pairs, pairs[1:]))
        for detail in events:
            assert detail in logs
            assert REPO not in detail and "ORCH_QA_CHECKOUT_STALL_SHADOW" not in detail
    else:
        assert events == []
        assert seen == []


@pytest.mark.parametrize("_qa_runner_backend", ["fake"], indirect=True)
@pytest.mark.parametrize(
    ("case", "expected_final"),
    [
        ("heartbeat-upload", ("defeated", "in-flight-result")),
        ("heartbeat-liveness", ("wait", "liveness-current")),
        ("boot-receipt", ("defeated", "progressed")),
        ("heartbeat-pre-checkout", ("candidate", "threshold-met")),
    ],
)
def test_checkout_stall_shadow_concurrent_stream_updates_stay_atomic(
    tmp_path: Path,
    replay_root: Path,
    monkeypatch: pytest.MonkeyPatch,
    case: str,
    expected_final: tuple[str, str],
) -> None:
    class _PauseOnRelease:
        def __init__(self, lock: threading.Lock) -> None:
            self._lock = lock
            self.arm = False
            self.paused = threading.Event()
            self.resume = threading.Event()
            self.acquires = 0

        def __enter__(self) -> None:
            self._lock.acquire()
            self.acquires += 1

        def __exit__(self, *exc: object) -> None:
            should_pause = self.arm
            if should_pause:
                self.arm = False
            self._lock.release()
            if should_pause:
                self.paused.set()
                assert self.resume.wait(timeout=5)

    lab, row, receipts = _checkout_stall_lab(tmp_path, replay_root, shadow=REPO)
    checkout_at = row.started_at + 34
    lab.storage.objects[_first_live_key(row.runner, "startup/checkout.json")] = receipts["checkout"]
    _private_poll(lab, checkout_at)
    for elapsed in range(45, 856, 45):
        _private_poll(lab, checkout_at + elapsed)
    _poll_at(lab, checkout_at + 899)
    assert _stall_pair(_checkout_stall_events(lab, row.job_id)[-1]) == ("wait", "below-threshold")

    if case == "boot-receipt":
        orig_list_keys = lab.storage.list_keys
        lab.storage.list_keys = lambda prefix: (_ for _ in ()).throw(StorageError("transient"))
        lab.run.now[0] = checkout_at + 901
        lab.worker.stream_activity()
        lab.storage.list_keys = orig_list_keys
        _poll_at(lab, checkout_at + 914)
        expected_gap = ("abstain", "observer-gap")
    else:
        lab.storage.objects[_heartbeat_key(row)] = b"malformed heartbeat\n"
        lab.run.now[0] = checkout_at + 901
        lab.worker.stream_activity()
        _poll_at(lab, checkout_at + 914)
        expected_gap = ("abstain", "liveness-unmonitored")
    assert _stall_pair(_checkout_stall_events(lab, row.job_id)[-1]) == expected_gap

    if case == "heartbeat-upload":
        lab.storage.objects[_heartbeat_key(row)] = _heartbeat_body(row, f"{int(checkout_at + 915)} boot network")
    elif case == "heartbeat-liveness":
        lab.storage.objects[_heartbeat_key(row)] = _heartbeat_body(row, f"{int(checkout_at + 915)} started")
    elif case == "boot-receipt":
        lab.storage.objects[_first_live_key(row.runner, "startup/boot.json")] = receipts["boot"]
    else:
        lab.storage.objects[_heartbeat_key(row)] = _heartbeat_body(
            row, f"{int(row.started_at + 5)} started", f"{int(checkout_at - 1)} checkout ok",
        )

    proxy = _PauseOnRelease(lab.worker._progress_lock)
    lab.worker._progress_lock = proxy  # type: ignore[assignment]
    arm_active = True
    if case == "boot-receipt":
        real_fold = qa_lane_progress.ProgressRecorder.fold_observation

        def armed_fold(
            self: qa_lane_progress.ProgressRecorder, attempt: qa_lane_progress.Attempt, now: float, read: Any,
        ) -> qa_lane_progress.ObservationRecord:
            if arm_active and attempt.lane_id == row.lane_id:
                proxy.arm = True
            return real_fold(self, attempt, now, read)

        monkeypatch.setattr(qa_lane_progress.ProgressRecorder, "fold_observation", armed_fold)
    else:
        real_read = qa_lane_progress.ProgressRecorder.record_heartbeat_read

        def armed_read(
            self: qa_lane_progress.ProgressRecorder,
            attempt: qa_lane_progress.Attempt,
            now: float,
            outcome: qa_lane_progress.HeartbeatRead,
        ) -> qa_lane_progress.HeartbeatRecord:
            if arm_active and attempt.lane_id == row.lane_id:
                proxy.arm = True
            return real_read(self, attempt, now, outcome)

        monkeypatch.setattr(qa_lane_progress.ProgressRecorder, "record_heartbeat_read", armed_read)

    lab.run.now[0] = checkout_at + 916
    errors: list[BaseException] = []

    def run_stream() -> None:
        try:
            lab.worker.stream_activity()
        except BaseException as exc:
            errors.append(exc)

    stream_thread = threading.Thread(target=run_stream, daemon=True)
    stream_thread.start()
    try:
        assert proxy.paused.wait(timeout=5)
        arm_active = False
        before_acquires = proxy.acquires
        lab.worker.tick()
        tick_acquires = proxy.acquires - before_acquires
    finally:
        proxy.resume.set()
        stream_thread.join(timeout=5)
    assert not stream_thread.is_alive()
    assert not errors
    lab.worker.tick()

    events = _checkout_stall_events(lab, row.job_id)
    assert [_stall_pair(detail) for detail in events] == [
        ("abstain", "no-verified-checkout"),
        ("wait", "below-threshold"),
        expected_gap,
        expected_final,
    ]
    assert tick_acquires == 1
    if case == "heartbeat-pre-checkout":
        assert events[-1].endswith("candidate:threshold-met observed=901s")


def _fail_replace_on(monkeypatch: pytest.MonkeyPatch, target: Path, *, on_call: int = 1) -> list[int]:
    real_replace = os.replace
    calls = [0]

    def fail_once(src: Any, dst: Any) -> None:
        if Path(dst) == target:
            calls[0] += 1
            if calls[0] == on_call:
                raise OSError(f"injected replace failure on call {on_call}")
        real_replace(src, dst)

    monkeypatch.setattr(os, "replace", fail_once)
    return calls


@pytest.mark.parametrize("_qa_runner_backend", ["fake"], indirect=True)
@pytest.mark.parametrize("case", ["heartbeat", "checkout-receipt", "observation-write-error"])
def test_progress_write_failure_preserves_independent_diagnostic_writes(
    tmp_path: Path, replay_root: Path, monkeypatch: pytest.MonkeyPatch, case: str,
) -> None:
    lab, row, receipts = _heartbeat_lab(tmp_path, replay_root)
    attempt = qa_lane_progress.Attempt(row.lane_id, row.run_id, row.attempt, row.runner)
    assert isinstance(lab.worker.progress, qa_lane_progress.ProgressRecorder)
    progress_path = lab.worker.progress.path_for(attempt)
    observation_path = lab.worker.progress.observation_path(attempt)
    if case == "heartbeat":
        lab.storage.objects[_heartbeat_key(row)] = _heartbeat_body(row, f"{int(row.started_at) + 5} started")
        target = progress_path
    else:
        lab.storage.objects[_first_live_key(row.runner, "startup/checkout.json")] = receipts["checkout"]
        target = observation_path if case == "observation-write-error" else progress_path

    calls = _fail_replace_on(monkeypatch, target)
    _private_poll(lab, row.started_at + 34)
    assert calls[0] >= 1

    if case == "heartbeat":
        hb_34 = _heartbeat_record(lab, row)
        assert hb_34.first_seen_at == row.started_at + 34
        assert hb_34.last_read == qa_lane_progress.HeartbeatLastRead(row.started_at + 34, "valid")
        assert dict(hb_34.counts) == {"valid": 1}
        assert _saved_startup(lab, row).heartbeat_at is None
    elif case == "checkout-receipt":
        obs_34 = _observation(lab, row)
        assert obs_34.first_read_at == row.started_at + 34
        assert dict(obs_34.counts) == {"receipt": 1}
        assert _saved_startup(lab, row).reached == Milestone.CHECKOUT_DONE
    else:
        assert _saved_startup(lab, row).reached == Milestone.CHECKOUT_DONE
        assert not observation_path.exists()

    _private_poll(lab, row.started_at + 64)

    if case == "heartbeat":
        hb_64 = _heartbeat_record(lab, row)
        assert hb_64.first_seen_at == row.started_at + 34
        assert hb_64.last_read == qa_lane_progress.HeartbeatLastRead(row.started_at + 64, "valid")
        assert dict(hb_64.counts) == {"valid": 2}
        assert _saved_startup(lab, row).heartbeat_at == int(row.started_at) + 5
    elif case == "checkout-receipt":
        obs_64 = _observation(lab, row)
        assert obs_64.first_read_at == row.started_at + 34
        assert dict(obs_64.counts) == {"receipt": 1, "listed-empty": 1}
    else:
        obs_64 = _observation(lab, row)
        assert obs_64.first_read_at == row.started_at + 64
        assert dict(obs_64.counts) == {"listed-empty": 1}
    assert _checkout_stall_events(lab, row.job_id) == []


@pytest.mark.parametrize("_qa_runner_backend", ["fake"], indirect=True)
@pytest.mark.parametrize("case", ["heartbeat-upload", "heartbeat-pre-checkout", "boot-receipt"])
def test_checkout_stall_shadow_incomplete_progress_write_never_qualifies_candidate(
    tmp_path: Path, replay_root: Path, monkeypatch: pytest.MonkeyPatch, case: str,
) -> None:
    lab, row, receipts = _checkout_stall_lab(tmp_path, replay_root, shadow=REPO)
    attempt = qa_lane_progress.Attempt(row.lane_id, row.run_id, row.attempt, row.runner)
    assert isinstance(lab.worker.progress, qa_lane_progress.ProgressRecorder)
    progress_path = lab.worker.progress.path_for(attempt)
    checkout_at = row.started_at + 34
    lab.storage.objects[_first_live_key(row.runner, "startup/checkout.json")] = receipts["checkout"]
    _private_poll(lab, checkout_at)
    for elapsed in range(45, 856, 45):
        _private_poll(lab, checkout_at + elapsed)
    _poll_at(lab, checkout_at + 899)
    assert _stall_pair(_checkout_stall_events(lab, row.job_id)[-1]) == ("wait", "below-threshold")

    if case == "boot-receipt":
        orig_list_keys = lab.storage.list_keys
        lab.storage.list_keys = lambda prefix: (_ for _ in ()).throw(StorageError("transient"))
        lab.run.now[0] = checkout_at + 901
        lab.worker.stream_activity()
        lab.storage.list_keys = orig_list_keys
        _poll_at(lab, checkout_at + 914)
        expected_gap = ("abstain", "observer-gap")
        lab.storage.objects[_first_live_key(row.runner, "startup/boot.json")] = receipts["boot"]
    else:
        lab.storage.objects[_heartbeat_key(row)] = b"malformed heartbeat\n"
        lab.run.now[0] = checkout_at + 901
        lab.worker.stream_activity()
        _poll_at(lab, checkout_at + 914)
        expected_gap = ("abstain", "liveness-unmonitored")
        if case == "heartbeat-upload":
            lab.storage.objects[_heartbeat_key(row)] = _heartbeat_body(row, f"{int(checkout_at + 915)} boot network")
        else:
            lab.storage.objects[_heartbeat_key(row)] = _heartbeat_body(
                row, f"{int(row.started_at + 5)} started", f"{int(checkout_at - 1)} checkout ok",
            )
    assert _stall_pair(_checkout_stall_events(lab, row.job_id)[-1]) == expected_gap

    calls = _fail_replace_on(monkeypatch, progress_path)
    lab.run.now[0] = checkout_at + 916
    lab.worker.stream_activity()
    lab.worker.tick()
    assert calls[0] == 1

    if case == "boot-receipt":
        assert _observation(lab, row).last_healthy_at == checkout_at + 916
        assert _observation(lab, row).counts["receipt"] == 2
        assert _saved_startup(lab, row).reached == Milestone.CHECKOUT_DONE
    else:
        assert _heartbeat_record(lab, row).last_read == qa_lane_progress.HeartbeatLastRead(checkout_at + 916, "valid")
        assert _saved_startup(lab, row).heartbeat_at is None
    assert [_stall_pair(detail) for detail in _checkout_stall_events(lab, row.job_id)] == [
        ("abstain", "no-verified-checkout"),
        ("wait", "below-threshold"),
        expected_gap,
    ]

    lab.run.now[0] = checkout_at + 946
    lab.worker.stream_activity()
    lab.worker.tick()
    pairs = [_stall_pair(detail) for detail in _checkout_stall_events(lab, row.job_id)]
    if case == "heartbeat-upload":
        assert pairs == [
            ("abstain", "no-verified-checkout"),
            ("wait", "below-threshold"),
            expected_gap,
            ("defeated", "in-flight-result"),
        ]
    elif case == "heartbeat-pre-checkout":
        assert pairs == [
            ("abstain", "no-verified-checkout"),
            ("wait", "below-threshold"),
            expected_gap,
            ("candidate", "threshold-met"),
        ]
    else:
        assert _observation(lab, row).last_healthy_at == checkout_at + 946
        assert pairs == [
            ("abstain", "no-verified-checkout"),
            ("wait", "below-threshold"),
            expected_gap,
        ]
        lab.storage.objects[_first_live_key(row.runner, "startup/ready.json")] = receipts["ready"]
        lab.run.now[0] = checkout_at + 960
        lab.worker.stream_activity()
        lab.worker.tick()
        assert [_stall_pair(detail) for detail in _checkout_stall_events(lab, row.job_id)] == [
            ("abstain", "no-verified-checkout"),
            ("wait", "below-threshold"),
            expected_gap,
            ("defeated", "progressed"),
        ]


@pytest.mark.parametrize("_qa_runner_backend", ["fake"], indirect=True)
@pytest.mark.parametrize("case", ["checkout-start-failed", "first-activity-failed"])
def test_checkout_stall_shadow_retires_superseded_milestone_failure(
    tmp_path: Path, replay_root: Path, monkeypatch: pytest.MonkeyPatch, case: str,
) -> None:
    lab, row, receipts = _checkout_stall_lab(tmp_path, replay_root, shadow=REPO)
    attempt = qa_lane_progress.Attempt(row.lane_id, row.run_id, row.attempt, row.runner)
    assert isinstance(lab.worker.progress, qa_lane_progress.ProgressRecorder)
    progress_path = lab.worker.progress.path_for(attempt)

    if case == "checkout-start-failed":
        lab.storage.objects[_first_live_key(row.runner, "startup/checkout-start.json")] = receipts["checkout-start"]
        calls = _fail_replace_on(monkeypatch, progress_path, on_call=2)
        _private_poll(lab, row.started_at + 34)
        assert calls[0] == 2
        assert _saved_startup(lab, row).reached == Milestone.FIRST_ACTIVITY
        checkout_at = row.started_at + 64
        lab.storage.objects[_first_live_key(row.runner, "startup/checkout.json")] = receipts["checkout"]
        _private_poll(lab, checkout_at)
    else:
        checkout_at = row.started_at + 34
        lab.storage.objects[_first_live_key(row.runner, "startup/checkout.json")] = receipts["checkout"]
        calls = _fail_replace_on(monkeypatch, progress_path, on_call=1)
        _private_poll(lab, checkout_at)
        assert calls[0] == 2

    saved_checkout = _saved_startup(lab, row)
    assert saved_checkout.reached == Milestone.CHECKOUT_DONE
    assert saved_checkout.observed[Milestone.CHECKOUT_DONE] == checkout_at

    for elapsed in range(30, 871, 30):
        _private_poll(lab, checkout_at + elapsed)
    _private_poll(lab, checkout_at + 899)
    assert [_stall_pair(detail) for detail in _checkout_stall_events(lab, row.job_id)] == [
        ("abstain", "no-verified-checkout"),
        ("wait", "below-threshold"),
    ]
    _private_poll(lab, checkout_at + 900)
    _private_poll(lab, checkout_at + 930)
    events = _checkout_stall_events(lab, row.job_id)
    assert [_stall_pair(detail) for detail in events] == [
        ("abstain", "no-verified-checkout"),
        ("wait", "below-threshold"),
        ("candidate", "threshold-met"),
    ]
    assert events[-1].endswith("candidate:threshold-met observed=900s")


def _drive_to_checkout_stall_899(lab: Lab, row: LaneRow, receipts: dict[str, bytes]) -> float:
    checkout_at = row.started_at + 34
    lab.storage.objects[_first_live_key(row.runner, "startup/checkout.json")] = receipts["checkout"]
    _private_poll(lab, checkout_at)
    assert _saved_startup(lab, row).reached == Milestone.CHECKOUT_DONE
    for elapsed in range(15, 886, 15):
        _private_poll(lab, checkout_at + elapsed)
    _poll_at(lab, checkout_at + 899)
    lab.worker.stream_activity()
    return checkout_at


@pytest.mark.parametrize("_qa_runner_backend", ["fake"], indirect=True)
def test_checkout_stall_enforced_tick_stops_once_and_settles_blocked(
    tmp_path: Path, replay_root: Path,
) -> None:
    lab, row, receipts = _checkout_stall_lab(tmp_path, replay_root, enforce=REPO.upper())
    head_calls = 0
    orig_head = lab.worker.head
    assert orig_head is not None

    def counted_head(repo: str, pr: int) -> str:
        nonlocal head_calls
        head_calls += 1
        return orig_head(repo, pr)

    lab.worker.head = counted_head

    checkout_at = _drive_to_checkout_stall_899(lab, row, receipts)
    assert lab.fakes["claude-cloud"].stopped == []
    assert [item[3:5] for item in lab.lanes()] == [("running", None)]
    assert head_calls == 0

    listed_before = len(lab.storage.listed)
    fetched_before = len(lab.storage.fetched)

    _poll_at(lab, checkout_at + 900)

    prefix = lane_prefix(REPO, row.run_id, row.lane_no)
    new_listed = lab.storage.listed[listed_before:]
    new_fetched = lab.storage.fetched[fetched_before:]
    assert head_calls == 2
    assert new_listed.count(prefix + LIVE_DIR) == 2
    assert new_fetched.count(_heartbeat_key(row)) == 2
    assert new_fetched.count(prefix + VERDICT_NAME) == 2
    assert new_fetched.count(prefix + RESULT_NAME) == 2

    assert lab.fakes["claude-cloud"].stopped == [row.agent_id]
    assert [item[3:5] for item in lab.lanes()] == [
        ("gap", "checkout-stall:checkout-without-boot observed=900s"),
    ]
    assert len(lab.lanes()) == 1
    assert lab.worker._open_count("claude-cloud") == 0
    assert lab.header()["result"] == "BLOCKED"
    assert len(lab.posted) == 1

    confirmed = lab.run.rows(
        "SELECT detail FROM job_events WHERE job_id = ? AND event = 'qa-stop-confirmed'",
        row.job_id,
    )
    assert confirmed == [(f"lane {row.lane_no} ({row.lane_id}): checkout-stall",)]
    assert _checkout_stall_events(lab, row.job_id)[-1] == (
        f"lane {row.lane_no} ({row.lane_id}) attempt {row.attempt}: candidate:threshold-met observed=900s"
    )

    stall_logs = [line for line in lab.logs if "stalled at checkout-without-boot;" in line]
    assert len(stall_logs) == 1
    assert "launch→accept=0.0s" in stall_logs[0]
    assert "accept→activity=34.0s" in stall_logs[0]
    assert "startup=requested" in stall_logs[0]
    assert "evidence=confirmed" in stall_logs[0]
    saved = _saved_startup(lab, row)
    assert saved.reached == Milestone.CHECKOUT_DONE
    assert saved.observed[Milestone.CHECKOUT_DONE] == checkout_at

    _poll_at(lab, checkout_at + 915)
    _poll_at(lab, row.started_at + 20 * 60)
    assert lab.fakes["claude-cloud"].stopped == [row.agent_id]
    assert len(lab.lanes()) == 1
    assert len(lab.posted) == 1


@pytest.mark.parametrize("_qa_runner_backend", ["fake"], indirect=True)
@pytest.mark.parametrize(
    "case",
    [
        "new-heartbeat",
        "boot-receipt",
        "live-checkpoint",
        "verdict-checkpoint",
        "pending-upload",
        "pending-bundle",
        "on-time-bundle",
        "changed-head",
        "storage-error-progress",
        "storage-error-checkpoint",
        "evidence-refused",
        "heartbeat-read-failed",
        "unreadable-head",
    ],
)
def test_checkout_stall_final_probe_suppresses_or_defers(
    tmp_path: Path, replay_root: Path, monkeypatch: pytest.MonkeyPatch, case: str,
) -> None:
    lab, row, receipts = _checkout_stall_lab(tmp_path, replay_root, enforce=REPO)
    checkout_at = _drive_to_checkout_stall_899(lab, row, receipts)
    prefix = lane_prefix(REPO, row.run_id, row.lane_no)
    deadline = row.started_at + 20 * 60

    orig_fetch = lab.storage.fetch
    orig_list_keys = lab.storage.list_keys
    probe_hit = False

    with monkeypatch.context() as patch:
        if case == "new-heartbeat":
            lab.storage.objects[_heartbeat_key(row)] = _heartbeat_body(row, f"{int(checkout_at + 895)} started")
        elif case == "boot-receipt":
            lab.storage.objects[_first_live_key(row.runner, "startup/boot.json")] = receipts["boot"]
        elif case == "live-checkpoint":
            lab.storage.objects[prefix + LIVE_DIR + "s-1.json"] = json.dumps(
                {"result": "verified", "note": "step reached"}
            ).encode()
        elif case == "verdict-checkpoint":
            lab.storage.objects[prefix + VERDICT_NAME] = json.dumps(
                {"run_id": row.run_id, "lane": row.lane_no, "commit": HEAD_A}
            ).encode()
        elif case == "pending-upload":
            lab.storage.objects[_heartbeat_key(row)] = _heartbeat_body(row, f"{int(checkout_at + 50)} boot network")
        elif case in ("pending-bundle", "on-time-bundle"):
            result_fetches = 0

            def race_fetch(key: str, dest: Path, max_bytes: int) -> bool:
                nonlocal result_fetches
                if key == prefix + RESULT_NAME:
                    result_fetches += 1
                    if result_fetches == 2:
                        _upload_pass_bundle(lab, prefix, at=checkout_at + 900)
                        if case == "pending-bundle":
                            lab.storage.objects.pop(prefix + BUNDLE_NAME, None)
                return orig_fetch(key, dest, max_bytes)

            patch.setattr(lab.storage, "fetch", race_fetch)
        elif case == "changed-head":
            lab.current_head = HEAD_B
        elif case == "storage-error-progress":
            def fail_list_keys(p: str) -> list[str]:
                nonlocal probe_hit
                if not probe_hit and p == prefix + LIVE_DIR:
                    probe_hit = True
                    raise StorageError("live-list-down")
                return orig_list_keys(p)

            patch.setattr(lab.storage, "list_keys", fail_list_keys)
        elif case == "storage-error-checkpoint":
            def fail_verdict_fetch(key: str, dest: Path, max_bytes: int) -> bool:
                nonlocal probe_hit
                if not probe_hit and key == prefix + VERDICT_NAME:
                    probe_hit = True
                    raise StorageError("verdict-down")
                return orig_fetch(key, dest, max_bytes)

            patch.setattr(lab.storage, "fetch", fail_verdict_fetch)
        elif case == "evidence-refused":
            lab.storage.objects[prefix + VERDICT_NAME] = json.dumps(
                {"run_id": row.run_id, "lane": row.lane_no, "commit": HEAD_B}
            ).encode()

            def track_verdict_fetch(key: str, dest: Path, max_bytes: int) -> bool:
                nonlocal probe_hit
                if key == prefix + VERDICT_NAME:
                    probe_hit = True
                return orig_fetch(key, dest, max_bytes)

            patch.setattr(lab.storage, "fetch", track_verdict_fetch)
        elif case == "heartbeat-read-failed":
            def fail_hb_fetch(key: str, dest: Path, max_bytes: int) -> bool:
                nonlocal probe_hit
                if not probe_hit and key == _heartbeat_key(row):
                    probe_hit = True
                    raise StorageError("heartbeat-down")
                return orig_fetch(key, dest, max_bytes)

            patch.setattr(lab.storage, "fetch", fail_hb_fetch)
        elif case == "unreadable-head":
            def fail_head(repo: str, pr: int) -> str:
                nonlocal probe_hit
                probe_hit = True
                raise RuntimeError("gh unavailable")

            patch.setattr(lab.worker, "head", fail_head)

        _poll_at(lab, checkout_at + 900)

    if case == "on-time-bundle":
        assert [item[3:5] for item in lab.lanes()] == [("reported", None)]
        assert lab.header()["result"] == "PASS"
        assert lab.fakes["claude-cloud"].stopped == [row.agent_id]
        assert len(lab.lanes()) == 1
        return

    assert lab.fakes["claude-cloud"].stopped == []
    assert [item[3:5] for item in lab.lanes()] == [("running", None)]
    assert lab.posted == {}
    if case in (
        "storage-error-progress",
        "storage-error-checkpoint",
        "evidence-refused",
        "heartbeat-read-failed",
        "unreadable-head",
    ):
        assert probe_hit

    expected_pair = {
        "new-heartbeat": ("wait", "liveness-current"),
        "boot-receipt": ("defeated", "progressed"),
        "live-checkpoint": ("defeated", "progressed"),
        "verdict-checkpoint": ("defeated", "progressed"),
        "pending-upload": ("defeated", "in-flight-result"),
        "pending-bundle": ("defeated", "progressed"),
        "changed-head": ("suppressed", "head-changed"),
        "storage-error-progress": ("abstain", "observer-gap"),
        "heartbeat-read-failed": ("abstain", "liveness-unmonitored"),
    }.get(case)
    if expected_pair is not None:
        assert _stall_pair(_checkout_stall_events(lab, row.job_id)[-1]) == expected_pair

    _private_poll(lab, deadline)

    assert lab.fakes["claude-cloud"].stopped == [row.agent_id]
    if case == "changed-head":
        assert [item[3:5] for item in lab.lanes()] == [("timed-out", "no-result-in-time")]
        assert lab.posted == {}
        assert f"qa run {row.run_id}: head moved from {HEAD_A[:12]} to {HEAD_B[:12]}" in lab.logs
        assert lab.run.rows("SELECT state FROM jobs WHERE id = ?", row.job_id) == [("failed",)]
    elif case in ("verdict-checkpoint", "pending-bundle"):
        assert [item[3:5] for item in lab.lanes()] == [("timed-out", "handover-timeout")]
        assert lab.header()["result"] == "BLOCKED"
    elif case == "evidence-refused":
        assert [item[3:5] for item in lab.lanes()] == [
            ("dropped", "evidence-refused"),
            ("launching", None),
        ]
    else:
        assert [item[3:5] for item in lab.lanes()] == [("timed-out", "no-result-in-time")]
        assert lab.header()["result"] == "BLOCKED"
        deadline_events = lab.run.rows(
            "SELECT detail FROM job_events WHERE job_id = ? AND event = 'qa-deadline-evidence'",
            row.job_id,
        )
        assert len(deadline_events) == 1


@pytest.mark.parametrize("_qa_runner_backend", ["fake"], indirect=True)
def test_checkout_stall_unconfirmed_stop_holds_lane(
    tmp_path: Path, replay_root: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    lab, row, receipts = _checkout_stall_lab(tmp_path / "recover", _variant_root(replay_root, "recover"), enforce=REPO)
    checkout_at = _drive_to_checkout_stall_899(lab, row, receipts)
    fake = lab.fakes["claude-cloud"]
    fake.stop_errors.append(ConnectionError("stop-unavailable"))

    drop_calls: list[tuple[str, str]] = []
    real_drop = lab.worker._drop

    def spy_drop(target: LaneRow, reason: str, *, stop: bool = True) -> None:
        drop_calls.append((target.lane_id, reason))
        real_drop(target, reason, stop=stop)

    monkeypatch.setattr(lab.worker, "_drop", spy_drop)

    _poll_at(lab, checkout_at + 900)

    assert [item[3:5] for item in lab.lanes()] == [("running", "checkout-stall-stop-unconfirmed:900")]
    assert lab.worker._open_count("claude-cloud") == 1
    assert lab.posted == {}
    assert len(lab.lanes()) == 1
    assert fake.stopped == []
    assert drop_calls == []
    unconfirmed = lab.run.rows(
        "SELECT detail FROM job_events WHERE job_id = ? AND event = 'qa-stop-unconfirmed'",
        row.job_id,
    )
    assert len(unconfirmed) == 1

    probe_calls = 0
    orig_probe = lab.worker._probe_checkout_stall

    def spy_probe(*args: Any, **kwargs: Any) -> Any:
        nonlocal probe_calls
        probe_calls += 1
        return orig_probe(*args, **kwargs)

    monkeypatch.setattr(lab.worker, "_probe_checkout_stall", spy_probe)

    _poll_at(lab, checkout_at + 915)

    assert probe_calls == 0
    assert drop_calls == []
    assert fake.stopped == [row.agent_id]
    assert [item[3:5] for item in lab.lanes()] == [
        ("gap", "checkout-stall:checkout-without-boot observed=900s"),
    ]
    assert len(lab.lanes()) == 1
    assert lab.worker._open_count("claude-cloud") == 0
    assert lab.header()["result"] == "BLOCKED"
    confirmed = lab.run.rows(
        "SELECT detail FROM job_events WHERE job_id = ? AND event = 'qa-stop-confirmed'",
        row.job_id,
    )
    assert confirmed == [(f"lane {row.lane_no} ({row.lane_id}): checkout-stall",)]

    lab2, row2, receipts2 = _checkout_stall_lab(
        tmp_path / "handover", _variant_root(replay_root, "handover"), enforce=REPO,
    )
    checkout_at2 = _drive_to_checkout_stall_899(lab2, row2, receipts2)
    fake2 = lab2.fakes["claude-cloud"]
    fake2.stop_errors.extend(ConnectionError(f"stop-down-{n}") for n in range(STOP_RETRY_BUDGET))

    for offset in (900, 915, 930, 945, 960):
        _poll_at(lab2, checkout_at2 + offset)
    assert [item[3:5] for item in lab2.lanes()] == [("running", "checkout-stall-stop-unconfirmed:900")]
    assert len(lab2.run.rows(
        "SELECT detail FROM job_events WHERE job_id = ? AND event = 'qa-stop-unconfirmed'",
        row2.job_id,
    )) == STOP_RETRY_BUDGET
    assert lab2.worker._open_count("claude-cloud") == 1

    deadline2 = row2.started_at + 20 * 60
    assert deadline2 < checkout_at2 + 960 + BACKOFF_SECONDS
    _poll_at(lab2, deadline2)
    assert [item[3:5] for item in lab2.lanes()] == [("running", "checkout-stall-stop-unconfirmed:900")]
    assert fake2.stopped == []
    assert len(lab2.run.rows(
        "SELECT detail FROM job_events WHERE job_id = ? AND event = 'qa-stop-unconfirmed'",
        row2.job_id,
    )) == STOP_RETRY_BUDGET

    _poll_at(lab2, checkout_at2 + 960 + BACKOFF_SECONDS)
    assert fake2.stopped == [row2.agent_id]
    assert [item[3:5] for item in lab2.lanes()] == [("timed-out", "no-result-in-time")]
    assert len(lab2.lanes()) == 1
    assert lab2.header()["result"] == "BLOCKED"

    for variant, expected_lane in (
        ("refused-checkpoint", ("gap", "checkout-stall:checkout-without-boot observed=900s")),
        ("refused-result", ("gap", "checkout-stall:checkout-without-boot observed=900s")),
        ("valid-handover", ("timed-out", "handover-timeout")),
    ):
        case_lab, case_row, case_receipts = _checkout_stall_lab(
            tmp_path / variant, _variant_root(replay_root, variant), enforce=REPO,
        )
        case_checkout = _drive_to_checkout_stall_899(case_lab, case_row, case_receipts)
        case_fake = case_lab.fakes["claude-cloud"]
        case_fake.stop_errors.append(ConnectionError("stop-unavailable"))
        case_drops: list[tuple[str, str]] = []
        real_case_drop = case_lab.worker._drop

        def spy_case_drop(
            target: LaneRow, reason: str, *, stop: bool = True,
            _drops: list[tuple[str, str]] = case_drops, _real: Any = real_case_drop,
        ) -> None:
            _drops.append((target.lane_id, reason))
            _real(target, reason, stop=stop)

        monkeypatch.setattr(case_lab.worker, "_drop", spy_case_drop)

        _poll_at(case_lab, case_checkout + 900)
        assert [item[3:5] for item in case_lab.lanes()] == [("running", "checkout-stall-stop-unconfirmed:900")]
        case_prefix = lane_prefix(REPO, case_row.run_id, case_row.lane_no)
        if variant == "refused-checkpoint":
            case_lab.storage.objects[case_prefix + VERDICT_NAME] = json.dumps(
                {"run_id": case_row.run_id, "lane": case_row.lane_no, "commit": HEAD_B}
            ).encode()
        elif variant == "refused-result":
            case_lab.storage.objects[case_prefix + RESULT_NAME] = json.dumps(
                {
                    "run_id": case_row.run_id,
                    "lane": case_row.lane_no,
                    "kind": case_row.kind,
                    "commit": HEAD_B,
                    "base_commit": BASE,
                    "method": "fallback-playwright",
                    "status": "PASS",
                    "scenarios": [scenario("s-1", "verified")],
                    "artifacts": [],
                }
            ).encode()
            case_lab.storage.stamp(case_prefix + RESULT_NAME, case_checkout + 910)
        else:
            case_lab.storage.objects[case_prefix + VERDICT_NAME] = json.dumps(
                {"run_id": case_row.run_id, "lane": case_row.lane_no, "commit": HEAD_A}
            ).encode()

        _poll_at(case_lab, case_checkout + 915)
        assert case_drops == []
        assert case_fake.stopped == [case_row.agent_id]
        assert [item[3:5] for item in case_lab.lanes()] == [expected_lane]
        assert len(case_lab.lanes()) == 1
        assert case_lab.worker._open_count("claude-cloud") == 0
        assert case_lab.header()["result"] == "BLOCKED"


_STALL_GAP = ("gap", "checkout-stall:checkout-without-boot observed=900s")
_STALL_HELD = ("running", "checkout-stall-stop-unconfirmed:900")


def _restart_worker(lab: Lab) -> None:
    env = dict(lab.worker.environ)
    lab.worker = lab.new_worker()
    lab.worker.environ = env


def _stop_events(lab: Lab, row: LaneRow, event: str) -> list[str]:
    return [str(detail) for (detail,) in lab.run.rows(
        "SELECT detail FROM job_events WHERE job_id = ? AND event = ? ORDER BY id", row.job_id, event,
    )]


def _assert_one_attempt(lab: Lab, row: LaneRow, expected: tuple[str, str]) -> None:
    assert [item[3:5] for item in lab.lanes()] == [expected]
    assert [lane.lane_id for lane in lab.launched()] == [row.lane_id]
    assert lab.run.rows("SELECT id FROM jobs WHERE action = 'qa'") == [(row.job_id,)]


def _assert_stall_held(lab: Lab, row: LaneRow) -> None:
    _assert_one_attempt(lab, row, _STALL_HELD)
    assert lab.worker._open_count("claude-cloud") == 1
    assert _stop_events(lab, row, "qa-stop-confirmed") == []
    assert lab.posted == {}


def _assert_stall_blocked(lab: Lab, row: LaneRow) -> None:
    _assert_one_attempt(lab, row, _STALL_GAP)
    assert lab.worker._open_count("claude-cloud") == 0
    assert _stop_events(lab, row, "qa-stop-confirmed") == [f"lane {row.lane_no} ({row.lane_id}): checkout-stall"]
    assert lab.header()["result"] == "BLOCKED"


@pytest.mark.parametrize("_qa_runner_backend", ["fake"], indirect=True)
@pytest.mark.parametrize("boundary", ["detected", "marked", "mid-budget", "backoff", "confirmed"])
def test_checkout_stall_reconstructs_across_restart(
    tmp_path: Path, replay_root: Path, monkeypatch: pytest.MonkeyPatch, boundary: str,
) -> None:
    lab, row, receipts = _checkout_stall_lab(tmp_path, replay_root, enforce=REPO, timeout_minutes=40)
    checkout_at = _drive_to_checkout_stall_899(lab, row, receipts)
    fake = lab.fakes["claude-cloud"]
    stop_calls: list[float] = []
    real_stop = fake.stop

    def counted_stop(agent_id: str) -> None:
        stop_calls.append(lab.run.now[0] - checkout_at)
        real_stop(agent_id)

    monkeypatch.setattr(fake, "stop", counted_stop)

    probes: list[float] = []
    real_probe = QaWorker._probe_checkout_stall

    def counted_probe(self: QaWorker, *args: Any) -> Any:
        probes.append(lab.run.now[0] - checkout_at)
        return real_probe(self, *args)

    monkeypatch.setattr(QaWorker, "_probe_checkout_stall", counted_probe)

    def killed(*_args: object) -> None:
        raise SystemExit("worker killed")

    if boundary == "detected":
        with monkeypatch.context() as patch:
            patch.setattr(lab.worker, "_stop_for_checkout_stall", killed)
            with pytest.raises(SystemExit):
                _poll_at(lab, checkout_at + 900)
        _restart_worker(lab)
        _poll_at(lab, checkout_at + 915)
        _assert_one_attempt(lab, row, ("running", None))
        assert _stall_pair(_checkout_stall_events(lab, row.job_id)[-1]) == ("abstain", "liveness-unmonitored")
        assert stop_calls == []
        _private_poll(lab, row.started_at + 40 * 60)
        _assert_one_attempt(lab, row, ("timed-out", "no-result-in-time"))
        assert fake.stopped == [row.agent_id]
        assert probes == [900]
        assert lab.header()["result"] == "BLOCKED"
        return

    if boundary == "marked":
        with monkeypatch.context() as patch:
            patch.setattr(fake, "stop", killed)
            with pytest.raises(SystemExit):
                _poll_at(lab, checkout_at + 900)
        _assert_stall_held(lab, row)
        assert _stop_events(lab, row, "qa-stop-unconfirmed") == []
        _restart_worker(lab)
        _poll_at(lab, checkout_at + 915)
        expected_stops = [915]
    elif boundary == "confirmed":
        real_fetch = lab.storage.fetch

        def down_after_stop(key: str, dest: Path, max_bytes: int) -> bool:
            if fake.stopped:
                raise StorageError("result-down")
            return real_fetch(key, dest, max_bytes)

        with monkeypatch.context() as patch:
            patch.setattr(lab.storage, "fetch", down_after_stop)
            _poll_at(lab, checkout_at + 900)
            _restart_worker(lab)
            _poll_at(lab, checkout_at + 915)
        _assert_one_attempt(lab, row, _STALL_HELD)
        assert lab.worker._open_count("claude-cloud") == 1
        assert len(_stop_events(lab, row, "qa-stop-confirmed")) == 1
        _restart_worker(lab)
        _poll_at(lab, checkout_at + 930)
        expected_stops = [900]
    else:
        failures = 2 if boundary == "mid-budget" else STOP_RETRY_BUDGET
        fake.stop_errors.extend(ConnectionError("stop-down") for _ in range(failures))
        offsets = [900 + 15 * n for n in range(failures)]
        for offset in offsets:
            _poll_at(lab, checkout_at + offset)
            _restart_worker(lab)
        _assert_stall_held(lab, row)
        assert len(_stop_events(lab, row, "qa-stop-unconfirmed")) == failures
        if boundary == "mid-budget":
            assert _circuit_flags(lab) == []
            retry_at = offsets[-1] + 15
        else:
            [(_, _, flagged, _)] = _circuit_flags(lab)
            assert f"{row.run_id} lane {row.lane_no} holds capacity after {STOP_RETRY_BUDGET} unconfirmed stops" in flagged
            retry_at = offsets[-1] + BACKOFF_SECONDS
            for offset in (offsets[-1] + 15, retry_at - 1):
                _poll_at(lab, checkout_at + offset)
                _restart_worker(lab)
                _assert_stall_held(lab, row)
                assert stop_calls == offsets
        _poll_at(lab, checkout_at + retry_at)
        expected_stops = [*offsets, retry_at]

    _assert_stall_blocked(lab, row)
    assert _circuit_flags(lab) == []
    _restart_worker(lab)
    _poll_at(lab, row.started_at + 40 * 60)
    _assert_stall_blocked(lab, row)
    assert stop_calls == expected_stops
    assert fake.stopped == [row.agent_id]
    assert probes == [900]
    assert len(lab.posted) == 1


@pytest.mark.parametrize(
    ("_qa_runner_backend", "case"),
    [
        ("fake", "acknowledged-reply"),
        ("fake", "provider-running"),
        ("fake", "provider-stopping"),
        ("fake", "provider-unknown"),
        ("fake", "provider-finished"),
        ("fake", "local-exit"),
        ("claude-cloud", "local-exit"),
        ("claude-cloud", "local-exit-before-stop"),
        ("claude-cloud", "confirmed-stop"),
    ],
    indirect=["_qa_runner_backend"],
)
def test_checkout_stall_acknowledged_or_local_exit_is_not_termination(
    tmp_path: Path, replay_root: Path, monkeypatch: pytest.MonkeyPatch, _qa_runner_backend: str, case: str,
) -> None:
    lab, row, receipts = _checkout_stall_lab(tmp_path, replay_root, enforce=REPO)
    checkout_at = _drive_to_checkout_stall_899(lab, row, receipts)
    fake = lab.fakes["claude-cloud"]
    deadline = row.started_at + 20 * 60

    if case == "confirmed-stop":
        _poll_at(lab, checkout_at + 900)
        _restart_worker(lab)
        _poll_at(lab, checkout_at + 915)
        _assert_stall_blocked(lab, row)
        assert fake.stopped == [row.agent_id]
        saved = _saved_startup(lab, row).stop
        assert saved is not None and saved.reply_class == "acknowledged"
        written = json.dumps([lab.logs, lab.lanes(), list(lab.posted.values()), lab.run.rows(
            "SELECT event, detail FROM job_events WHERE job_id = ?", row.job_id,
        )])
        assert "terminated" not in written
        return

    if case == "local-exit-before-stop":
        real_head = lab.worker.head

        def exit_during_probe(repo: str, pr: int) -> str:
            fake.end(row.agent_id)
            return real_head(repo, pr)

        monkeypatch.setattr(lab.worker, "head", exit_during_probe)
    else:
        fake.stop_errors.extend(ConnectionError("stop-down") for _ in range(1 if _qa_runner_backend == "claude-cloud" else STOP_RETRY_BUDGET))
        if case == "acknowledged-reply":
            reply = qa_lane_progress.StopReply("acknowledged", checkout_at + 900)
            monkeypatch.setattr(fake, "stop_reply", lambda _agent_id: reply, raising=False)
        elif case.startswith("provider-"):
            state = case.removeprefix("provider-")
            seen_at = checkout_at + 900
            monkeypatch.setattr(fake, "provider_state", lambda _agent_id: (state, seen_at), raising=False)

    _poll_at(lab, checkout_at + 900)
    _assert_stall_held(lab, row)
    if case == "local-exit":
        fake.end(row.agent_id)
    for offset in (915, 930, 945, 960, 975):
        _restart_worker(lab)
        _poll_at(lab, checkout_at + offset)
        _assert_stall_held(lab, row)
    assert fake.stopped == []
    assert len(_stop_events(lab, row, "qa-stop-unconfirmed")) == STOP_RETRY_BUDGET
    assert len(_circuit_flags(lab)) == 1
    if case == "acknowledged-reply":
        saved = _saved_startup(lab, row).stop
        assert saved is not None and saved.reply_class == "acknowledged"

    _poll_at(lab, deadline)
    _assert_stall_held(lab, row)
    assert len(_stop_events(lab, row, "qa-stop-unconfirmed")) == STOP_RETRY_BUDGET
    _poll_at(lab, checkout_at + 960 + BACKOFF_SECONDS)
    if _qa_runner_backend == "claude-cloud":
        _assert_stall_held(lab, row)
        assert len(_stop_events(lab, row, "qa-stop-unconfirmed")) == STOP_RETRY_BUDGET + 1
        return
    _assert_one_attempt(lab, row, ("timed-out", "no-result-in-time"))
    assert lab.header()["result"] == "BLOCKED"
    assert _circuit_flags(lab) == []


@pytest.mark.parametrize("_qa_runner_backend", ["fake"], indirect=True)
@pytest.mark.parametrize(
    "case", ["unset", "shadow", "enforce", "other-repo", "cursor-cloud", "BOOT_STARTED", "before-checkout"],
)
def test_checkout_stall_policy_scope(tmp_path: Path, replay_root: Path, case: str) -> None:
    runner = "cursor-cloud" if case == "cursor-cloud" else "claude-cloud"
    shadow = REPO if case == "shadow" else None
    enforce = {"unset": None, "shadow": None, "other-repo": "other/repo"}.get(case, f"other/repo, {REPO}")
    lab, row, receipts = _checkout_stall_lab(tmp_path, replay_root, runner=runner, shadow=shadow, enforce=enforce)
    lane_env = dict(lab.worker.environ)
    with lab.run.queue.connect() as connection:
        job = job_from_row(connection.execute("SELECT * FROM jobs WHERE action = 'qa'").fetchone(), connection)
    plan = lab.worker._plan(job)
    deadline = row.started_at + 20 * 60
    assert _deadline(plan, row) == deadline

    checkout_at = row.started_at + 34
    if case != "before-checkout":
        lab.storage.objects[_first_live_key(runner, "startup/checkout.json")] = receipts["checkout"]
    if case == "BOOT_STARTED":
        lab.storage.objects[_first_live_key(runner, "startup/boot.json")] = receipts["boot"]
    for elapsed in range(0, 900, 15):
        _private_poll(lab, checkout_at + elapsed)
    assert lab.fakes[runner].stopped == []
    assert [item[3:5] for item in lab.lanes()] == [("running", None)]
    _private_poll(lab, checkout_at + 900)
    _private_poll(lab, checkout_at + 915)

    if case == "enforce":
        _assert_stall_blocked(lab, row)
    else:
        assert lab.fakes[runner].stopped == []
        assert [item[3:5] for item in lab.lanes()] == [("running", None)]
        assert lab.posted == {}
        _private_poll(lab, deadline - 1)
        assert [item[3:5] for item in lab.lanes()] == [("running", None)]
    assert _deadline(plan, row) == deadline
    _private_poll(lab, deadline)

    assert lab.fakes[runner].stopped == [row.agent_id]
    _assert_one_attempt(lab, row, _STALL_GAP if case == "enforce" else ("timed-out", "no-result-in-time"))
    assert lab.header()["result"] == "BLOCKED"
    assert len(lab.posted) == 1

    events = _checkout_stall_events(lab, row.job_id)
    reached_candidate = [
        ("abstain", "no-verified-checkout"), ("wait", "below-threshold"), ("candidate", "threshold-met"),
    ]
    assert [_stall_pair(detail) for detail in events] == {
        "shadow": [*reached_candidate, ("abstain", "liveness-unmonitored")],
        "enforce": reached_candidate,
        "BOOT_STARTED": [("abstain", "no-verified-checkout"), ("defeated", "progressed")],
        "before-checkout": [("abstain", "no-verified-checkout")],
    }.get(case, [])
    written = json.dumps([events, lab.logs])
    assert "ORCH_QA_CHECKOUT_STALL" not in written
    assert all(REPO not in detail and lane_env["ORCH_QA_PROGRESS_ROOT"] not in detail for detail in events)
    assert_no_signed_link(lab)


@pytest.mark.parametrize("_qa_runner_backend", ["claude-cloud"], indirect=True)
@pytest.mark.parametrize("path", ["deadline", "cancelled"])
def test_checkout_stall_unread_stop_holds_past_deadline_and_cancel(
    tmp_path: Path, replay_root: Path, monkeypatch: pytest.MonkeyPatch, path: str,
) -> None:
    lab, row, receipts = _checkout_stall_lab(tmp_path, replay_root, enforce=REPO)
    fake = lab.fakes["claude-cloud"]
    real_head = lab.worker.head

    def exit_during_probe(repo: str, pr: int) -> str:
        fake.end(row.agent_id)
        return real_head(repo, pr)

    monkeypatch.setattr(lab.worker, "head", exit_during_probe)
    checkout_at = _drive_to_checkout_stall_899(lab, row, receipts)
    _poll_at(lab, checkout_at + 900)
    _assert_stall_held(lab, row)
    deadline = row.started_at + 20 * 60
    if path == "deadline":
        key = lane_prefix(REPO, row.run_id, row.lane_no) + VERDICT_NAME
        lab.storage.objects[key] = json.dumps({"run_id": row.run_id, "lane": row.lane_no, "commit": HEAD_B}).encode()
        lab.storage.stamp(key, deadline - 1)
    else:
        with lab.run.queue.connect() as connection:
            connection.execute("UPDATE jobs SET state = 'cancelled' WHERE id = ?", (row.job_id,))

    for at in (deadline, deadline + 15, deadline + BACKOFF_SECONDS):
        _restart_worker(lab)
        _poll_at(lab, at)
        _assert_stall_held(lab, row)
    assert lab.worker._open_count("claude-cloud") == 1


@pytest.mark.parametrize("_qa_runner_backend", ["claude-cloud"], indirect=True)
@pytest.mark.parametrize("boundary", ["acknowledged-at-deadline", "confirmed-before-deadline"])
def test_checkout_stall_refused_evidence_at_deadline_never_relaunches(
    tmp_path: Path, replay_root: Path, monkeypatch: pytest.MonkeyPatch, boundary: str,
) -> None:
    lab, row, receipts = _checkout_stall_lab(tmp_path, replay_root, enforce=REPO)
    fake = lab.fakes["claude-cloud"]
    checkout_at = _drive_to_checkout_stall_899(lab, row, receipts)
    deadline = row.started_at + 20 * 60
    drops: list[str] = []
    real_drop = QaWorker._drop

    def counted_drop(self: QaWorker, target: LaneRow, reason: str, *, stop: bool = True) -> None:
        drops.append(reason)
        real_drop(self, target, reason, stop=stop)

    monkeypatch.setattr(QaWorker, "_drop", counted_drop)

    if boundary == "acknowledged-at-deadline":
        with monkeypatch.context() as patch:
            patch.setattr(fake, "stop_reply", lambda _agent_id: None)
            _poll_at(lab, checkout_at + 900)
        _assert_stall_held(lab, row)
    else:
        real_fetch = lab.storage.fetch

        def down_after_stop(key: str, dest: Path, max_bytes: int) -> bool:
            if fake.stopped:
                raise StorageError("result-down")
            return real_fetch(key, dest, max_bytes)

        with monkeypatch.context() as patch:
            patch.setattr(lab.storage, "fetch", down_after_stop)
            _poll_at(lab, checkout_at + 900)
        _assert_one_attempt(lab, row, _STALL_HELD)
        assert len(_stop_events(lab, row, "qa-stop-confirmed")) == 1

    key = lane_prefix(REPO, row.run_id, row.lane_no) + VERDICT_NAME
    lab.storage.objects[key] = json.dumps({"run_id": row.run_id, "lane": row.lane_no, "commit": HEAD_B}).encode()
    lab.storage.stamp(key, deadline - 1)

    for at in (deadline, deadline + 15, deadline + 30):
        _restart_worker(lab)
        _poll_at(lab, at)
        _assert_stall_blocked(lab, row)
    saved = _saved_startup(lab, row).stop
    assert saved is not None and saved.reply_class == "acknowledged"
    assert drops == []
    assert len(lab.posted) == 1


def _guide_decision_query() -> str:
    guide = (Path(__file__).resolve().parents[1] / "knowledge-base/OPERATIONS.md").read_text(encoding="utf-8")
    section = guide.split("### Enable early checkout-stall failure", 1)[1]
    listing = section.split("lane attempt's decisions in order", 1)[1]
    return listing.split('sqlite3 -readonly snapshot.db "', 1)[1].split('"', 1)[0]


@pytest.mark.parametrize("_qa_runner_backend", ["fake"], indirect=True)
@pytest.mark.parametrize("write", ["recorded", "candidate-lost"])
def test_checkout_stall_guide_query_keeps_attempt_and_lost_write_is_logged(
    tmp_path: Path, replay_root: Path, write: str,
) -> None:
    lab, row, receipts = _checkout_stall_lab(tmp_path, replay_root, shadow=REPO)
    if write == "candidate-lost":
        with lab.run.queue.connect() as connection:
            connection.execute(
                "CREATE TRIGGER lose_candidate BEFORE INSERT ON job_events "
                "WHEN NEW.event = 'qa-checkout-stall' AND NEW.detail LIKE '%candidate:%' "
                "BEGIN SELECT RAISE(ABORT, 'lost'); END"
            )
    checkout_at = row.started_at + 34
    lab.storage.objects[_first_live_key(row.runner, "startup/checkout.json")] = receipts["checkout"]
    for elapsed in range(0, 901, 15):
        _private_poll(lab, checkout_at + elapsed)

    listed = lab.run.rows(_guide_decision_query())
    assert {(job_id, lane_id, attempt, runner) for job_id, lane_id, attempt, runner, *_ in listed} == {
        (row.job_id, row.lane_id, row.attempt, "claude-cloud"),
    }
    decisions = [decision.split(" ", 1)[0] for *_, decision in listed]
    lost = [line for line in lab.logs if "qa-checkout-stall not recorded" in line]
    if write == "recorded":
        assert decisions == ["abstain:no-verified-checkout", "wait:below-threshold", "candidate:threshold-met"]
        assert lost == []
    else:
        assert decisions == ["abstain:no-verified-checkout", "wait:below-threshold"]
        assert lost == [f"qa lane {row.lane_no} of {row.run_id}: qa-checkout-stall not recorded: IntegrityError"]
