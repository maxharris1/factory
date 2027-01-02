"""The QA worker and lane coordinator (#784): a fixed program, never a model session.

`orch qa-worker` calls QaWorker.tick on a timer. A tick claims queued `qa`
jobs under the per-runner lane cap, then advances every run: launch reserved
lanes, grant extra lanes while the cap has room, read results, apply the swarm
rules, and post one `kind=qa` comment when the run is decided. See docs/SPEC.md
section 4.2.2.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import shutil
import sqlite3
import stat
import struct
import tempfile
import threading
import time
import uuid
import zlib
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import Future
from contextlib import nullcontext, suppress
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from functools import partial
from pathlib import Path, PurePosixPath
from queue import Empty, SimpleQueue
from typing import IO, Any, Literal, NamedTuple, Protocol, TypedDict, cast, get_args

from lib import (
    attention,
    device_pool,
    epoch,
    job_detail,
    lane_limit,
    live_settings,
    qa_capabilities as caps,
    qa_charter,
    qa_checkout_stall,
    qa_exploration,
    qa_lane_investigation,
    telemetry,
    usage_readings,
)
from lib.browser_stream import FrameStore
from lib.brief.qa import (
    AFTER_SCREENSHOT, PASS_OUTPUT, SCENARIO_MARKER_CAP, LaneFacts, PostBoot, Scenario, pack_ids, render_qa_brief,
)
from lib.cloud_telemetry import CloudRunFollower
from lib.dispatch.constants import ORCHESTRATOR
from lib.dispatch.qa import lane_policy_event, record_runner_moved, record_stale
from lib.dispatch.schema import ensure_qa_lanes
from lib.dispatch.types import ForeignTicketError
from lib.factory_md import QA_RUNNERS, FactoryConfig, QaConfig, QaLane, QaLanePrerequisites
from lib.health import LOADED_VERSION
from lib.job_state import has_job_events, record_job_event
from lib.linear_upload import UPLOAD_CAP_BYTES, LinearClient, LinearError, render, subset
from lib.machines_yml import MachinesConfig, load_machines_yml, orch_host
from lib.orch_yml import QaStorage
from lib.queue import QA_RECIPIENT, Job, SQLiteJobQueue, claim_order, job_from_row
from lib.qa_attribution import ScenarioResult, failure_match, observation_digest, scenario_result
from lib.qa_audit import AskedScenario, Gap, GapKind, LaneEvidence, audit, canonical_path
from lib.qa_env_manifest import EnvironmentManifest, scope_for_lane, valid_scratch_path
from lib.qa_evidence import (
    CLOSED_STATES, MANIFEST_NAME, Arrival, EvidenceRefused, PendingBundle, collect, judge_arrivals, lane_dir,
    record_evidence_dir, recycle, run_dir, stored, verdict_checkpoint,
)
from lib.qa_lane_profiles import LaneSelection, ReasonCode, policy_identity
from lib.qa_lane_progress import (
    BRIEF_REFUSED, CHECKS_RECEIPT_KEYS, CONFIRMED_STOP_REPLY_CLASSES, POLL_MISSED, Attempt, BuildRole,
    CheckoutChecks, ChecksState, ClosingStatus, FinalOutcome, HeartbeatOffer, HeartbeatRead, LaneProgress,
    LaunchFailureClass, Milestone, ObservationRecord, ProgressRecorder, ProviderState, ReadTally,
    StartupOffer, StopReply, UnresolvedCause, diagnose, fold_read, last_evidence_at, provider_state, start_class,
    startup_evidence,
)
from lib.qa_runner_policy import MIXED_POLICY_SCHEME, mixed_lane, parse_assignment_record
from lib.qa_runners import (
    AccountState, AccountStateReader, ActivityEntry, ForecastFull, Lane, Launched, LaunchFailed, Runner,
    RunnerOutage, UsageLimit, keeping_uncertain, pools, submission_uncertain,
)
from lib.qa_runners._claude_cloud_exec import _sanitize_error_text
from lib.qa_runners.claude_cloud import (
    RUNNER_NAME as CLAUDE_CLOUD_RUNNER, BriefTooLarge, ClaudeCloudRunner, ProjectSetupFailure, check_brief,
    launch_failure_class, project_setup_failure, unresolved_cause as claude_unresolved_cause,
)
from lib.qa_runners.cursor_cloud import (
    RUNNER_NAME as CURSOR_CLOUD_RUNNER, LocalCursorRefusal, activity_text as cursor_activity_text,
)
from lib.qa_runners.gemini_trial import (
    NEON_LOW, PROVIDER as GEMINI_TRIAL_RUNNER, GeminiTrialRunner, stop_profile, teardown_refusal,
)
from lib.qa_storage import (
    BUNDLE_NAME, CHECKPOINT_IMAGE_CAP, CHECKPOINT_NOTE_CAP, CHECKS_PHASE, HEARTBEAT_CAP, HEARTBEAT_DIR, LIVE_DIR,
    RESULT_NAME, STARTUP_DIR, STARTUP_PHASES, STARTUP_RECEIPT_CAP, UPLOAD_LAUNCH_ALLOWANCE, Heartbeat, LaneLinks,
    Storage, StorageError, StoredObject, UploadLink, lane_prefix, links_for_lane, pack_key, parse_heartbeat, run_prefix,
)
from lib.role_context import KnowledgeContext, read_knowledge
from lib.write_gate import WriteGate

SliceKind = Literal["head", "regression", "base-check"]
Result = Literal["PASS", "PARTIAL", "FAIL", "BLOCKED"]
Cause = Literal["product", "drift"]
MoveReason = Literal[
    "unconfigured",
    "unregistered",
    "circuit-open",
    "backoff",
    "paused",
    "shared-account-limit",
    "capacity",
    "launch-outage",
    "launch-usage-limit",
    "trial-refused",
]
UnservedReason = Literal[
    "unconfigured",
    "unregistered",
    "circuit-open",
    "backoff",
    "paused",
    "shared-account-limit",
    "capacity",
    "launch-outage",
    "launch-usage-limit",
    "trial-refused",
    "low-disk",
    "placement",
]
MOVE_REASONS: frozenset[str] = frozenset(get_args(MoveReason))
UNSERVED_REASONS: frozenset[str] = frozenset(get_args(UnservedReason))
PERMANENT_UNSERVED_REASONS: frozenset[str] = frozenset({"unconfigured", "unregistered", "trial-refused"})
_UNSET = object()

OPEN = ("launching", "running")
REPLAY_FINISHED = -1
GAPS = ("gap", "timed-out")
FINAL_INTAKE = ("timeout-final-intake", "timeout-no-result-intake", "ended-final-intake")
TIMEOUT_STOP_UNCONFIRMED_PREFIX = "timeout-stop-unconfirmed:"
UNRESOLVED_PRIOR = "launch-unresolved:prior"
LANE_DRIFT = "lane-policy-drift"
UNRESOLVED_LAUNCH_PAUSE = "launch-unresolved"
FALLBACK_METHODS = ("fallback-playwright", "fallback-control-ui")
SCENARIO_RESULTS = ("verified", "failed", "inconclusive", "needs-human")
LANE_STATUSES = ("PASS", "ISSUES", "BLOCKED")
BACKOFF_SECONDS = 300
STOP_RETRY_BUDGET = 5
CIRCUIT_THRESHOLD = 5
CIRCUIT_BACKOFF_SECONDS = 3600
BUCKET_BACKOFF_SECONDS = 900
BUCKET_DELETES_PER_TICK = 20
DEFAULT_MAX_CLOUD_LANES = 10
LOCAL_DOCKER_RUNNER = "local-docker"
CHECKOUT_STALL_SHADOW_ENV = "ORCH_QA_CHECKOUT_STALL_SHADOW"
CHECKOUT_STALL_ENFORCE_ENV = "ORCH_QA_CHECKOUT_STALL_ENFORCE"
CHECKOUT_STALL_STOP_UNCONFIRMED_PREFIX = "checkout-stall-stop-unconfirmed:"
CHECKOUT_STALL_EVENT = "qa-checkout-stall"
CHECKOUT_STALL_POLICY = qa_checkout_stall.StallPolicy(stale_after=60.0)
_HEALTHY_HEARTBEAT_READ = ReadTally(listed=True)
ExplorationStage = Literal["requested", "eligible", "offered", "executed", "reset-confirmed"]
_POST_BOOT_RUNNERS = frozenset({"claude-cloud", "cursor-cloud"})
_MEASUREMENT_RECORD = "exploration/measurement.json"
_RECEIPT_CAPABILITIES = frozenset({caps.APP_SERVICES, caps.FIXTURES, caps.DATASTORE, caps.BROWSER, caps.ARTIFACTS})
_LOCAL_DOCKER_TELEMETRY_COMMAND = ("claude", "-p", "--output-format", "stream-json", "--verbose")
TELEMETRY_FINISH_TIMEOUT = 0.5
TELEMETRY_POLL_TIMEOUT = 0.2
TELEMETRY_POLL_INTERVAL = 1
# The wait for a read in progress, the last read and the reader's stop each get TELEMETRY_FINISH_TIMEOUT;
# the rest is for the final write.
FOLLOWER_FINISH_LIMIT = 3 * TELEMETRY_FINISH_TIMEOUT + TELEMETRY_POLL_TIMEOUT
TELEMETRY_DB_TIMEOUT = 0.15
_TELEMETRY_DB_MARGIN = 0.05
_TELEMETRY_JOIN_MARGIN = 0.02
_TELEMETRY_FINISH_DB_RESERVE = 0.18
BROWSER_INGEST_TIMEOUT = 0.1
BROWSER_META_CAP = 64 * 1024
_CAPTURE_FRAME = re.compile(r"(\d{1,12})\.jpg")
_CAPTURE_SCENARIO = re.compile(r"(\d{1,12})\.scenario\.json")
GIB = 2**30
LINEAR_ATTEMPTS = 3


GateScope = Literal["project", "runner", "account", "none"]


class RequeueGate(TypedDict):
    scope: GateScope
    until: float | None


class _Refusal(NamedTuple):
    reason: MoveReason
    gate: RequeueGate | None = None


_FORECAST_REFUSAL = _Refusal("paused", RequeueGate(scope="account", until=None))
# The reason on a launching lane that gave its runner slot back until the usage forecast has room.
FORECAST_WAIT = "forecast-wait"

PoolWait = Literal["signed-out", "forecast-full"]
_POOL_WAITS: Mapping[PoolWait, str] = {
    "signed-out": "claude: no signed-in unpaused QA account",
    "forecast-full": "claude: every QA account's usage forecast is full until its reset",
}


@dataclass(frozen=True)
class RequeueDecision:
    recorded_at: float
    stage: Literal["launch"]
    primary: str
    reasons: Mapping[str, MoveReason]
    gates: Mapping[str, RequeueGate]


class _TrialRefused(Exception):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class _TrialStopPending(Exception):
    pass


_TRIAL_ATTEMPT = re.compile(rf"{re.escape(GEMINI_TRIAL_RUNNER)}-[0-9a-f]{{24}}")
_TRIAL_CODE = re.compile(r"[a-z][a-z0-9-]*(,[a-z][a-z0-9-]*)*")


def _redact_trial(text: str) -> str:
    return _TRIAL_ATTEMPT.sub(f"{GEMINI_TRIAL_RUNNER}-<attempt>", text)


def _launch_error_name(exc: Exception) -> str:
    return RunnerOutage.__name__ if isinstance(exc, RunnerOutage) else type(exc).__name__


def _trial_failure(exc: Exception) -> str:
    code = str(exc)
    if isinstance(exc, LaunchFailed) and len(code) <= 80 and _TRIAL_CODE.fullmatch(code):
        return code
    return type(exc).__name__


def _utc(at: float) -> str:
    return datetime.fromtimestamp(at, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _safe_log_detail(exc: Exception, *, max_len: int = 240) -> str:
    return _sanitize_error_text(_redact_trial(str(exc)), max_len=max_len)


class _LogProc(Protocol):
    stdout: IO[bytes] | None

    def poll(self) -> int | None: ...
    def terminate(self) -> None: ...
    def kill(self) -> None: ...
    def wait(self, timeout: float | None = None) -> int: ...


def _proc_running(proc: _LogProc) -> bool:
    try:
        return proc.poll() is None
    except Exception:
        return False


def _wait_proc(proc: _LogProc, timeout: float) -> None:
    if timeout <= 0:
        return
    try:
        proc.wait(timeout=timeout)
    except Exception:
        pass


def _proc_returncode(proc: _LogProc, *, wait_timeout: float = 0.0) -> int | None:
    try:
        code = proc.poll()
        if code is None and wait_timeout > 0:
            _wait_proc(proc, wait_timeout)
            code = proc.poll()
        return code
    except Exception:
        return None


def _terminate_proc(proc: _LogProc, *, deadline: float) -> None:
    try:
        proc.terminate()
    except Exception:
        pass
    _wait_proc(proc, min(0.15, max(0.0, deadline - time.monotonic())))
    if _proc_running(proc):
        try:
            proc.kill()
        except Exception:
            pass
        _wait_proc(proc, min(0.1, max(0.0, deadline - time.monotonic())))


def _close_stream(stream: IO[bytes] | None) -> None:
    if stream is None:
        return
    try:
        stream.close()
    except Exception:
        pass


def _cleanup_proc(proc: _LogProc, stream: IO[bytes] | None = None) -> None:
    _close_stream(stream)
    if _proc_running(proc):
        _terminate_proc(proc, deadline=time.monotonic() + TELEMETRY_FINISH_TIMEOUT)


def _connect_bounded(queue: SQLiteJobQueue, *, deadline: float | None = None) -> sqlite3.Connection:
    budget = (
        TELEMETRY_DB_TIMEOUT
        if deadline is None
        else min(TELEMETRY_DB_TIMEOUT, max(0.0, deadline - time.monotonic() - _TELEMETRY_DB_MARGIN))
    )
    connection = queue.connect()
    try:
        connection.execute(f"PRAGMA busy_timeout = {int(budget * 1000)}")
    except Exception:
        connection.close()
        raise
    return connection


def _finalize_telemetry_on_connection(
    connection: sqlite3.Connection,
    lane_id: str,
    parent_job_id: str,
    *,
    exit_code: int | None = None,
    reason: str | None = None,
) -> bool:
    has_table = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
        (telemetry.TABLE,),
    ).fetchone()
    if has_table is None:
        return False
    existing = connection.execute(
        f"SELECT started_at, updated_at, attention FROM {telemetry.TABLE}"
        " WHERE job_id = ? AND parent_job_id = ? AND finished_at IS NULL",
        (lane_id, parent_job_id),
    ).fetchone()
    if existing is None:
        return False
    at = max(time.time(), float(existing["updated_at"]))
    elapsed = max(0.0, at - float(existing["started_at"]))
    connection.execute(
        f"UPDATE {telemetry.TABLE}"
        " SET updated_at = ?, finished_at = ?, elapsed_seconds = ?,"
        " exit_code = ?, exit_reason = ?, attention = ?"
        " WHERE job_id = ? AND parent_job_id = ? AND finished_at IS NULL",
        (
            at,
            at,
            elapsed,
            exit_code,
            telemetry.exit_reason(exit_code, reason),
            telemetry.clear_stuck_attention(existing["attention"]),
            lane_id,
            parent_job_id,
        ),
    )
    return True


def _close_session_logs(session: telemetry.Session) -> None:
    if session.raw_log is not None:
        try:
            session.raw_log.close()
        except Exception:
            pass
    if session.replay is not None:
        try:
            session.replay.close()
        except Exception:
            pass


class _ObservedStream:
    def __init__(self, raw: IO[bytes], on_error: Callable[[Exception], None]) -> None:
        self._raw = raw
        self._on_error = on_error

    def readline(self, size: int = -1) -> bytes:
        try:
            return self._raw.readline(size)
        except Exception as exc:
            self._on_error(exc)
            raise

    def close(self) -> None:
        self._raw.close()


class _CaptureRefused(OSError):
    pass


def _read_capture(dir_fd: int, name: str, cap: int) -> tuple[bytes, float]:
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=dir_fd)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise _CaptureRefused(f"{name} is not a regular file")
        if info.st_nlink != 1:
            raise _CaptureRefused(f"{name} has {info.st_nlink} links")
        if info.st_size > cap:
            raise _CaptureRefused(f"{name} is over {cap} bytes")
        chunks: list[bytes] = []
        size = 0
        while chunk := os.read(fd, min(1 << 20, cap + 1 - size)):
            chunks.append(chunk)
            size += len(chunk)
            if size > cap:
                raise _CaptureRefused(f"{name} is over {cap} bytes")
        return b"".join(chunks), info.st_mtime
    finally:
        os.close(fd)


class _Frame:
    def __init__(self, meta: object, mtime: float) -> None:
        meta = meta if isinstance(meta, dict) else {}
        ts, url, title, action = (meta.get(key) for key in ("ts", "url", "title", "action"))
        self.ts = float(ts) if isinstance(ts, int | float) and not isinstance(ts, bool) else mtime
        self.url = url if isinstance(url, str) else ""
        self.title = title if isinstance(title, str) else ""
        self.action = action if isinstance(action, str) and action else "frame"
        self.key_moment = meta.get("key_moment") is True
        self.detail = next(
            (text for key in ("detail", "error") if isinstance(text := meta.get(key), str) and text.strip()), None)


class _BrowserCapture:
    """Frames a local-docker lane's browser writes as `<n>.jpg`, each renamed into place, with an optional `<n>.json`."""

    def __init__(self, directory: Path, store: FrameStore, warn: Callable[[str, str], None]) -> None:
        self.directory = directory
        self.store = store
        self.warn = warn
        self.seen: set[str] = set()

    def ingest(
        self,
        record: Callable[[str, str, str, bool, str | None], None],
        deadline: float,
        scenario: Callable[[object, object], None],
    ) -> None:
        try:
            dir_fd = os.open(self.directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
        except OSError as exc:
            self.warn("browser-dir", f"browser capture dir unreadable: {type(exc).__name__}: {exc.strerror or exc}")
            return
        try:
            with os.scandir(dir_fd) as entries:
                names = {entry.name for entry in entries}
            fresh = sorted(
                (int(match[1]), pattern is _CAPTURE_FRAME, match[0])
                for name in names - self.seen
                for pattern in (_CAPTURE_SCENARIO, _CAPTURE_FRAME)
                if (match := pattern.fullmatch(name))
            )
            for _, is_frame, name in fresh:
                if time.monotonic() >= deadline:
                    return
                if not is_frame:
                    self.seen.add(name)
                    self._marker(dir_fd, name, scenario)
                elif self.store.available:
                    self.seen.add(name)
                    self._one(dir_fd, name, names, record)
        except OSError as exc:
            self.warn("browser-dir", f"browser capture dir unreadable: {type(exc).__name__}: {exc.strerror or exc}")
        finally:
            os.close(dir_fd)

    def _marker(self, dir_fd: int, name: str, scenario: Callable[[object, object], None]) -> None:
        try:
            marker = json.loads(_read_capture(dir_fd, name, SCENARIO_MARKER_CAP)[0])
        except (OSError, ValueError) as exc:
            self.warn("scenario-marker", f"scenario marker skipped: {type(exc).__name__}")
            return
        if isinstance(marker, dict):
            scenario(marker.get("id"), marker.get("phase"))

    def _one(
        self, dir_fd: int, name: str, names: set[str], record: Callable[[str, str, str, bool, str | None], None],
    ) -> None:
        try:
            data, mtime = _read_capture(dir_fd, name, self.store.cap)
        except OSError as exc:
            self.warn("browser-frame", f"browser frame refused: {type(exc).__name__}: {exc.strerror or exc}")
            return
        meta: object = None
        sidecar = name.removesuffix(".jpg") + ".json"
        if sidecar in names:
            try:
                meta = json.loads(_read_capture(dir_fd, sidecar, BROWSER_META_CAP)[0])
            except (OSError, ValueError) as exc:
                self.warn("browser-meta", f"browser frame metadata skipped: {type(exc).__name__}")
        frame = _Frame(meta, mtime)
        action = self.store.scrub(frame.action, telemetry.TASK_TEXT_LIMIT)
        detail = telemetry.scrub_browser_detail(self.store.scrub, frame.detail)
        frame_id = self.store.add(data, frame.ts, frame.url, frame.title, action, frame.key_moment, detail)
        if frame_id is not None:
            record(frame_id, frame.url, action, frame.key_moment, detail)


class _LocalLaneTelemetry:
    def __init__(
        self,
        *,
        lane_id: str,
        parent_job_id: str,
        lane_no: int,
        run_id: str,
        log: Callable[[str], None],
        scenarios: tuple[str, ...] = (),
    ) -> None:
        self.lane_id = lane_id
        self.parent_job_id = parent_job_id
        self.lane_no = lane_no
        self.run_id = run_id
        self.scenarios = scenarios
        self._log = log
        self._state_lock = threading.Lock()
        self._ready = threading.Event()
        self._cancel_scan = threading.Event()
        self._session: telemetry.Session | None = None
        self._proc: _LogProc | None = None
        self._thread: threading.Thread | None = None
        self._poll_thread: threading.Thread | None = None
        self._started = False
        self._startup_failed = False
        self._finished = False
        self._finish_pending = False
        self._stopping = False
        self._warned: set[str] = set()
        self._warn_lock = threading.Lock()
        self._deadline_local = threading.local()
        self._capture_dir: Path | None = None
        self._replay_target: telemetry.ReplayTarget | None = None
        self._browser: _BrowserCapture | None = None

    @property
    def finish_pending(self) -> bool:
        return self._finish_pending

    @property
    def startup_failed(self) -> bool:
        with self._state_lock:
            return self._startup_failed

    def _warn(self, key: str, detail: str, *, ignore_if_stopping: bool = False) -> None:
        with self._warn_lock:
            if ignore_if_stopping and self._stopping:
                return
            if key in self._warned:
                return
            self._warned.add(key)
        self._log(" ".join(f"qa lane {self.lane_no} of {self.run_id}: telemetry {detail}".split()))

    def _report_proc_exit(self, proc: _LogProc, *, wait_timeout: float = 0.0) -> None:
        code = _proc_returncode(proc, wait_timeout=wait_timeout)
        if code is not None and code != 0:
            self._warn("stream-exit", f"log stream exited with code {code}", ignore_if_stopping=True)

    def _bounded_connect(self, queue: SQLiteJobQueue) -> Callable[[], sqlite3.Connection]:
        def connect() -> sqlite3.Connection:
            return _connect_bounded(queue, deadline=getattr(self._deadline_local, "deadline", None))

        return connect

    def start(
        self,
        *,
        queue: SQLiteJobQueue,
        repo: str,
        open_log_stream: Callable[[str], _LogProc],
        agent_id: str,
        environ: Mapping[str, str],
        capture_dir: Path | None = None,
    ) -> bool:
        with self._state_lock:
            if self._started or self._finished:
                return not self._startup_failed and not self._finished
            self._started = True
        session_env = {key: value for key, value in environ.items() if key != telemetry.STATE_DIR_ENV}
        if not telemetry.enabled(session_env):
            with self._state_lock:
                self._startup_failed = True
            self._ready.set()
            return False
        if capture_dir is not None:
            try:
                state = telemetry.state_dir(self.lane_id, QA_RECIPIENT, queue.path, session_env)
                self._replay_target = telemetry.replay_target(self.lane_id, QA_RECIPIENT, state, session_env)
                self._capture_dir = capture_dir
            except Exception as exc:
                self._warn("browser", f"browser capture off: {type(exc).__name__}: {_safe_log_detail(exc)}")

        def _run() -> None:
            try:
                with self._state_lock:
                    if self._finished:
                        return
                try:
                    proc = open_log_stream(agent_id)
                except Exception as exc:
                    self._warn("stream", f"log stream failed: {type(exc).__name__}: {_safe_log_detail(exc)}")
                    with self._state_lock:
                        self._startup_failed = True
                    return
                stream = getattr(proc, "stdout", None)
                if stream is None:
                    self._warn("stream", "log stream failed: missing stdout")
                    _cleanup_proc(proc)
                    with self._state_lock:
                        self._startup_failed = True
                    return
                with self._state_lock:
                    if self._finished:
                        aborted = True
                    else:
                        self._proc = proc
                        aborted = False
                if aborted:
                    _cleanup_proc(proc, stream)
                    return
                try:
                    session = telemetry.start_session(
                        connect=self._bounded_connect(queue),
                        database=queue.path,
                        job_id=self.lane_id,
                        parent_job_id=self.parent_job_id,
                        bot="qa",
                        repo=repo,
                        command=_LOCAL_DOCKER_TELEMETRY_COMMAND,
                        log=self._log,
                        environ=session_env,
                        observe_only=True,
                        defer_replay_truncate=True,
                        cancel_replay_scan=self._cancel_scan,
                    )
                except Exception as exc:
                    self._warn("start", f"start failed: {type(exc).__name__}: {_safe_log_detail(exc)}")
                    with self._state_lock:
                        self._proc = None
                        self._startup_failed = True
                    _cleanup_proc(proc, stream)
                    return
                if session is None:
                    with self._state_lock:
                        self._proc = None
                        self._startup_failed = True
                    _cleanup_proc(proc, stream)
                    return
                session.stdout = None
                session.watch_scenario_receipts(self.scenarios)
                with self._state_lock:
                    if self._finished:
                        self._proc = None
                        aborted = True
                    else:
                        self._session = session
                        aborted = False
                if aborted:
                    _cleanup_proc(proc, stream)
                    _close_session_logs(session)
                    return
                self._ready.set()
                observed = _ObservedStream(
                    stream,
                    lambda exc: self._warn(
                        "consume",
                        f"stream read failed: {type(exc).__name__}: {_safe_log_detail(exc)}",
                        ignore_if_stopping=True,
                    ),
                )
                try:
                    session.consume(observed)
                except Exception as exc:
                    self._warn(
                        "consume",
                        f"stream read failed: {type(exc).__name__}: {_safe_log_detail(exc)}",
                        ignore_if_stopping=True,
                    )
                finally:
                    _close_stream(stream)
                    if not self._stopping:
                        self._report_proc_exit(proc, wait_timeout=0.05)
            finally:
                self._ready.set()

        try:
            thread = threading.Thread(target=_run, name=f"qa-telemetry-{self.lane_id[:12]}", daemon=True)
            with self._state_lock:
                self._thread = thread
            thread.start()
        except Exception as exc:
            with self._state_lock:
                self._thread = None
                self._startup_failed = True
            self._ready.set()
            self._warn("thread", f"reader start failed: {type(exc).__name__}: {_safe_log_detail(exc)}")
            return False
        return True

    def poll(self) -> None:
        with self._state_lock:
            if self._finished:
                return
            session, proc = self._session, self._proc
        if session is None:
            return
        if proc is not None:
            self._report_proc_exit(proc)
        self._ingest_browser(session, time.monotonic() + BROWSER_INGEST_TIMEOUT)
        if self._poll_thread is not None and self._poll_thread.is_alive():
            return
        deadline = time.monotonic() + TELEMETRY_POLL_TIMEOUT

        def _do_flush() -> None:
            self._deadline_local.deadline = deadline
            try:
                session.flush()
            except Exception as exc:
                self._warn("flush", f"flush failed: {type(exc).__name__}: {_safe_log_detail(exc)}")
            finally:
                self._deadline_local.deadline = None

        try:
            op = threading.Thread(target=_do_flush, name=f"qa-telemetry-poll-{self.lane_id[:12]}", daemon=True)
            op.start()
        except Exception as exc:
            self._warn("flush", f"flush failed: {type(exc).__name__}: {_safe_log_detail(exc)}")
            return
        op.join(timeout=max(0.0, deadline - time.monotonic() - _TELEMETRY_JOIN_MARGIN))
        if op.is_alive():
            self._poll_thread = op
            self._warn("flush-timeout", f"flush timed out after {TELEMETRY_POLL_TIMEOUT:.1f}s")
        else:
            self._poll_thread = None

    def _ingest_browser(self, session: telemetry.Session, deadline: float) -> None:
        try:
            if self._browser is None:
                if self._capture_dir is None or self._replay_target is None or session.replay is None:
                    return
                store = FrameStore(self._replay_target, session.scrub,
                                   lambda line: self._warn("browser-store", line))
                self._browser = _BrowserCapture(self._capture_dir, store, self._warn)
            self._browser.ingest(session.record_browser_frame, deadline, session.record_scenario)
        except Exception as exc:
            self._warn("browser", f"browser capture failed: {type(exc).__name__}: {_safe_log_detail(exc)}")

    def finish(self, exit_code: int | None = None, *, deadline: float | None = None) -> bool:
        with self._state_lock:
            if self._finished:
                return False
            has_started = self._started
        if not has_started:
            with self._state_lock:
                self._finished = True
            return False
        deadline = time.monotonic() + TELEMETRY_FINISH_TIMEOUT if deadline is None else deadline
        reader_deadline = deadline - _TELEMETRY_FINISH_DB_RESERVE
        if not self._ready.is_set():
            wait_budget = min(0.05, max(0.0, reader_deadline - time.monotonic()))
            if wait_budget > 0:
                self._ready.wait(timeout=wait_budget)
        with self._state_lock:
            if self._finished:
                return False
            self._finished = True
            session, proc, thread = self._session, self._proc, self._thread
            self._session = None
            self._proc = None
            self._thread = None
            startup_pending = not self._ready.is_set()
        if startup_pending:
            self._cancel_scan.set()
            with self._warn_lock:
                self._stopping = True
            if proc is not None and _proc_running(proc):
                _terminate_proc(proc, deadline=reader_deadline)
            self._warn(
                "start-timeout",
                f"startup still active after {TELEMETRY_FINISH_TIMEOUT:.1f}s; finishing anyway",
            )
            return False
        if session is None:
            return False
        self._ingest_browser(session, min(time.monotonic() + BROWSER_INGEST_TIMEOUT, reader_deadline))
        if self._browser is not None:
            self._browser.store.close()
        session.request_finish()
        if thread is not None and thread.is_alive():
            remaining = max(0.0, reader_deadline - time.monotonic())
            if proc is not None and _proc_running(proc):
                thread.join(timeout=min(0.05, remaining))
            else:
                thread.join(timeout=remaining)
        log_exit_code: int | None = None
        with self._warn_lock:
            if proc is not None:
                code = _proc_returncode(proc)
                if code is not None and code != 0 and "stream-exit" not in self._warned:
                    self._warned.add("stream-exit")
                    log_exit_code = code
            self._stopping = True
        if log_exit_code is not None:
            self._log(
                " ".join(
                    f"qa lane {self.lane_no} of {self.run_id}: telemetry log stream exited with code {log_exit_code}".split()
                )
            )
        if proc is not None and _proc_running(proc):
            _terminate_proc(proc, deadline=reader_deadline)
        if thread is not None and thread.is_alive():
            self._cancel_scan.set()
            thread.join(timeout=max(0.0, reader_deadline - time.monotonic()))
            if thread.is_alive():
                self._warn(
                    "finish-timeout",
                    f"stream reader still active after {TELEMETRY_FINISH_TIMEOUT:.1f}s; finishing anyway",
                )
        completed = [False]

        def _do_finish() -> None:
            self._deadline_local.deadline = deadline
            try:
                session.finish(exit_code)
                completed[0] = True
            except Exception as exc:
                self._warn("finish", f"finish failed: {type(exc).__name__}: {_safe_log_detail(exc)}")
            finally:
                self._deadline_local.deadline = None
                _close_session_logs(session)

        try:
            op = threading.Thread(target=_do_finish, name=f"qa-telemetry-finish-{self.lane_id[:12]}", daemon=True)
            op.start()
        except Exception as exc:
            self._warn("finish", f"finish failed: {type(exc).__name__}: {_safe_log_detail(exc)}")
            _close_session_logs(session)
            return False
        op.join(timeout=max(0.0, deadline - time.monotonic() - _TELEMETRY_JOIN_MARGIN))
        if op.is_alive():
            self._finish_pending = True
            self._warn("finish-write-timeout", f"finish timed out after {TELEMETRY_FINISH_TIMEOUT:.1f}s")
            return False
        return completed[0] and session.final_written


_LANE_EXIT: Mapping[str, tuple[int, str | None]] = {
    "reported": (0, None),
    "gap": (1, "failed"),
    "timed-out": (124, "timed out"),
    "cancelled": (143, "cancelled"),
    "dropped": (143, "cancelled"),
}


def _correct_exit_on_connection(connection: sqlite3.Connection, lane_id: str, parent_job_id: str, state: str) -> None:
    """Match a finished row's exit to the lane's end state: a close that failed to commit may have written another."""
    exit_code, reason = _LANE_EXIT[state]
    connection.execute(
        f"UPDATE {telemetry.TABLE} SET exit_code = ?, exit_reason = ?, updated_at = MAX(updated_at, ?)"
        " WHERE job_id = ? AND parent_job_id = ? AND finished_at IS NOT NULL AND exit_code != ?",
        (exit_code, telemetry.exit_reason(exit_code, reason), time.time(), lane_id, parent_job_id, exit_code),
    )


@dataclass
class _CloudLane:
    row: LaneRow
    follower: CloudRunFollower
    poll_lock: threading.Lock = field(default_factory=threading.Lock)
    poll_thread: threading.Thread | None = None
    warned: bool = False


_WORDS = {
    "verified": "Verified",
    "failed": "Failed",
    "drift": "Drift",
    "inconclusive": "Inconclusive",
    "needs-human": "Needs human",
}
_ON_BASE = ("regression", "base-check")
_GAP_PHRASES: dict[GapKind, str] = {
    "lane-commit": "the result names another commit",
    "lane-method": "the result names another method",
    "scenario-missing": "no lane reported it",
    "artifact-missing": "a receipt it relies on is not in the evidence",
    "artifact-mismatch": "a receipt does not match its listed hash or size",
    "evidence-malformed": "the result or manifest is malformed",
}


@dataclass(frozen=True)
class ExplorationBinding:
    commit: str
    run_id: str
    lane_id: str
    lane_no: int
    attempt: int
    runner: str
    kind: str


@dataclass(frozen=True)
class ExplorationStatus:
    stage: ExplorationStage
    reason: str | None
    record: qa_exploration.Exploration | None = None


@dataclass(frozen=True)
class Slice:
    index: int
    kind: SliceKind
    ids: tuple[str, ...]


@dataclass(frozen=True)
class LaneRow:
    lane_id: str
    run_id: str
    job_id: str
    slice: int
    kind: SliceKind
    lane_no: int
    scenarios: tuple[str, ...]
    commit: str
    base_commit: str
    runner: str
    agent_id: str | None
    agent_url: str | None
    state: str
    attempt: int
    reason: str | None
    result: dict | None
    started_at: float
    launch_called_at: float | None
    pack_keys: tuple[str, ...] | None
    finished_at: float | None = None
    setup_failure: str | None = None

    @classmethod
    def of(cls, row: sqlite3.Row) -> LaneRow:
        return cls(
            lane_id=row["lane_id"],
            run_id=row["run_id"],
            job_id=row["job_id"],
            slice=row["slice"],
            kind=row["kind"],
            lane_no=row["lane_no"],
            scenarios=tuple(json.loads(row["scenarios"])),
            commit=row["commit_sha"],
            base_commit=row["base_commit"],
            runner=row["runner"],
            agent_id=row["agent_id"],
            agent_url=row["agent_url"],
            state=row["state"],
            attempt=row["attempt"],
            reason=row["reason"],
            result=None if row["result"] is None else json.loads(row["result"]),
            started_at=row["started_at"],
            launch_called_at=row["launch_called_at"],
            pack_keys=None if row["pack_keys"] is None else tuple(json.loads(row["pack_keys"])),
            finished_at=row["finished_at"],
            setup_failure=row["setup_failure"] if "setup_failure" in row.keys() else None,
        )


@dataclass(frozen=True)
class Assignment:
    selected: str
    fallbacks: tuple[str, ...] = ()
    assignment_id: str | None = None
    policy_version: str | None = None
    model: str | None = None
    mixed_lane: tuple[str, str, tuple[tuple[str, str], ...]] | None = None
    refusal: str | None = None

    @property
    def order(self) -> tuple[str, ...]:
        return tuple(dict.fromkeys((self.selected, *self.fallbacks)))

    @property
    def mixed(self) -> bool:
        return self.policy_version is not None and self.policy_version.startswith(MIXED_POLICY_SCHEME)

    @classmethod
    def of(cls, raw: object) -> Assignment | None:
        if not isinstance(raw, Mapping):
            return None
        selected_entry = raw.get("selected")
        selected = selected_entry.get("runner") if isinstance(selected_entry, Mapping) else None
        if not isinstance(selected, str) or not selected:
            return None
        fallbacks: list[str] = []
        for entry in raw.get("fallbacks") or ():
            runner = entry.get("runner") if isinstance(entry, Mapping) else None
            if isinstance(runner, str) and runner and runner != selected and runner not in fallbacks:
                fallbacks.append(runner)
        assignment_id = raw.get("assignment_id")
        policy_version = raw.get("policy_version")
        model = selected_entry.get("model")
        lane = refusal = None
        if isinstance(policy_version, str) and policy_version.startswith(MIXED_POLICY_SCHEME):
            try:
                parsed = parse_assignment_record(raw)
            except ValueError as exc:
                refusal = f"mixed assignment record is invalid: {exc}"
            else:
                lane = mixed_lane(parsed)
        return cls(
            selected=selected,
            fallbacks=tuple(fallbacks),
            assignment_id=assignment_id if isinstance(assignment_id, str) and assignment_id else None,
            policy_version=policy_version if isinstance(policy_version, str) and policy_version else None,
            model=model if isinstance(model, str) and model else None,
            mixed_lane=lane,
            refusal=refusal,
        )


@dataclass(frozen=True)
class TrialApproval:
    profile: str
    proof: object
    runner: str = GEMINI_TRIAL_RUNNER
    model: str = NEON_LOW

    def __post_init__(self) -> None:
        if self.runner != GEMINI_TRIAL_RUNNER:
            raise ValueError(f"trial runner must be {GEMINI_TRIAL_RUNNER!r}, not {self.runner!r}")
        if self.model != NEON_LOW:
            raise ValueError(f"trial model must be {NEON_LOW!r}, not {self.model!r}")


@dataclass(frozen=True)
class Detail:
    head: str
    scope: str
    runner: str
    arm: str
    run_id: str
    pr: int
    ids: tuple[str, ...]
    live: Mapping[str, Mapping]
    regression: tuple[str, ...]
    new: tuple[str, ...]
    base_commit: str | None = None
    design_refs: tuple[str, ...] = ()
    knowledge: KnowledgeContext | None = None
    exploration: object = None
    assignment: Assignment | None = None

    @classmethod
    def of(cls, raw: Mapping) -> Detail:
        base_commit = raw.get("base_commit")
        return cls(
            head=raw["head"],
            scope=raw["scope"],
            runner=raw["runner"],
            arm=raw["arm"],
            run_id=raw["run_id"],
            pr=int(raw["pr_number"]),
            ids=tuple(raw["scenarios"]),
            live={item["id"]: item for item in raw["live"]},
            regression=tuple(raw.get("regression") or ()),
            new=tuple(raw.get("new") or ()),
            base_commit=base_commit if isinstance(base_commit, str) and base_commit else None,
            design_refs=tuple(ref for ref in raw.get("design_refs") or () if isinstance(ref, str) and ref),
            knowledge=read_knowledge(raw.get("knowledge")),
            exploration=raw.get("exploration"),
            assignment=Assignment.of(raw.get("assignment")),
        )


_PinCause = Literal["recorded", "unbound", "invalid_record", "policy_drift", "unknown_lane"]


@dataclass(frozen=True)
class _LanePin:
    lane: QaLane
    cause: _PinCause | Literal["lane_drift"]
    record: dict[str, str | bool]
    verify_digest: str | None


def _verify_digest(verify: str | None) -> str:
    return hashlib.sha256(json.dumps(verify).encode()).hexdigest()[:16]


def _valid_lane_record(qa: QaConfig, record: Any) -> bool:
    try:
        expected = LaneSelection(qa.lane, None, record["default"], record["reason"], record["policy"]).audit_record()
        well_formed = record == {**expected, "lane": record["lane"]}
    except (KeyError, TypeError, ValueError):
        return False
    return well_formed and (record["reason"] == "variant_selected") is not record["default"]


def _matching_lane(lanes: Sequence[QaLane], record: Mapping) -> QaLane | None:
    for lane in lanes:
        selection = LaneSelection(lane, None, record["default"], record["reason"], record["policy"])
        if selection.audit_record() == record:
            return lane
    return None


def _pin_lane(qa: QaConfig, detail: Mapping, *, pinned: dict | None, started: bool) -> _LanePin | None:
    if pinned is None and "lane_policy" not in detail and qa.lane_profiles == ():
        return None
    identity = policy_identity(qa)
    verify = _verify_digest(qa.verify)

    def default(
        cause: Literal["unbound", "invalid_record", "policy_drift", "unknown_lane", "lane_drift"], reason: ReasonCode,
        *, verify_digest: str | None = verify,
    ) -> _LanePin:
        record = LaneSelection(qa.lane, None, True, reason, identity).audit_record()
        return _LanePin(qa.lane, cause, record, verify_digest)

    if pinned is not None:
        record = {"schema": "qa-lane-audit/v1", **pinned}
        cause = record.pop("cause", None)
        # Older events bind the verifier only through the full policy.
        saved = record.pop("verify", verify if record.get("policy") == identity else None)
        if saved == verify and cause in get_args(_PinCause) and _valid_lane_record(qa, record):
            lanes = (qa.lane, *(profile.lane for profile in qa.lane_profiles))
            lane = _matching_lane(lanes, record)
            if lane is not None and (record["default"] or cause == "recorded"):
                return _LanePin(lane, cause, record, verify)
        return default("lane_drift", "invalid_policy", verify_digest=saved)
    if started or "lane_policy" not in detail:
        return default("unbound", "missing_binding")
    record = detail["lane_policy"]
    if not _valid_lane_record(qa, record):
        return default("invalid_record", "untrusted_binding")
    if record["policy"] != identity:
        return default("policy_drift", "invalid_policy")
    lanes = (qa.lane,) if record["default"] else tuple(profile.lane for profile in qa.lane_profiles)
    lane = _matching_lane(lanes, record)
    if lane is not None:
        return _LanePin(lane, "recorded", record, verify)
    return default("invalid_record" if record["default"] else "unknown_lane", "untrusted_binding")


@dataclass(frozen=True)
class RunPlan:
    repo: str
    ticket: str
    detail: Detail
    factory: FactoryConfig
    qa: QaConfig
    evidence_root: Path
    base_commit: str
    slices: tuple[Slice, ...]
    lane_pin: _LanePin | None = None

    @property
    def lane_drift(self) -> bool:
        return self.lane_pin is not None and self.lane_pin.cause == "lane_drift"

    def rejection(self, row: LaneRow, result: object) -> str | None:
        if self.lane_pin is None or not self.lane_drift:
            return rejection(row, result, self.qa.verify)
        # Running agents received the original skill before the restart.
        method = result.get("method") if isinstance(result, dict) else None
        verify = method if isinstance(method, str) and _verify_digest(method) == self.lane_pin.verify_digest else None
        return rejection(row, result, verify)

    @property
    def ordered_primary(self) -> str | None:
        if self.detail.assignment is not None or self.detail.arm != "primary" or self.qa.shootout:
            return None
        return self.qa.runners[0].name if len(self.qa.runners) > 1 else None


def _deadline(plan: RunPlan, row: LaneRow) -> float:
    return row.started_at + plan.qa.timeout_minutes * 60


def _upload_window_shortfall(row: LaneRow, accepted_at: float) -> str | None:
    if row.launch_called_at is None or (launch := accepted_at - row.launch_called_at) <= UPLOAD_LAUNCH_ALLOWANCE:
        return None
    return (
        f"lane {row.lane_no} ({row.lane_id}): launch {math.ceil(launch)}s exceeds the {UPLOAD_LAUNCH_ALLOWANCE}s "
        f"upload allowance; uploads may expire up to {math.ceil(launch - UPLOAD_LAUNCH_ALLOWANCE)}s before the deadline"
    )


@dataclass(frozen=True)
class _DeadlineVersion:
    modified: float
    etag_hash: str

    def detail(self, lane_id: str, name: str) -> str:
        return f"({lane_id}) {name} {self.modified} {self.etag_hash}"


def _deadline_evidence(
    listed: list[dict[str, Arrival]], deadline: float, unconfirmed: set[str],
    changed: dict[str, _DeadlineVersion], pending: dict[str, _DeadlineVersion],
) -> str:
    parts = []
    for name, label in ((RESULT_NAME, "result"), (BUNDLE_NAME, "bundle")):
        if not listed or name in pending:
            parts.append(f"{label}=unreadable")
            continue
        first = listed[0][name]
        if name in changed:
            state = "identity-changed"
            modified = changed[name].modified
        else:
            state = "unreadable" if first.state == "timely" and name in unconfirmed else first.state
            modified = first.version.modified.timestamp() if first.version is not None else None
        if modified is not None:
            state += f" {round(modified - deadline):+d}s"
        parts.append(f"{label}={state}")
    return "; ".join(parts)


@dataclass(frozen=True)
class Decision:
    result: Result
    table: tuple[tuple[str, str, str], ...]
    findings: tuple[str, ...]
    gaps: tuple[str, ...]

    @property
    def cause(self) -> Cause | None:
        if self.result != "FAIL":
            return None
        return "product" if any(word == "Failed" for _, _, word in self.table) else "drift"


@dataclass(frozen=True)
class Stale:
    start: str
    head: str


def s_id(qa_id: str) -> str:
    return "s-" + qa_id.removeprefix("qa-")


def qa_id(scenario_id: str) -> str:
    return "qa-" + scenario_id.removeprefix("s-")


def save_name(phrase: str) -> str | None:
    name = re.sub(r"[^a-z0-9._-]+", "-", phrase.strip().lower()).strip("-.")[:96]
    if not name:
        return None
    return name if "." in name else f"{name}.png"


def plan_slices(ids: Sequence[str], regression: Sequence[str], lanes: int) -> tuple[Slice, ...]:
    if not ids:
        return ()
    rerun = tuple(item for item in ids if item in set(regression))
    with_regression = bool(rerun) and lanes >= 2
    count = min(lanes - with_regression, len(ids))
    size, extra = divmod(len(ids), count)
    slices: list[Slice] = []
    start = 0
    for index in range(count):
        end = start + size + (index < extra)
        slices.append(Slice(index, "head", tuple(ids[start:end])))
        start = end
    if with_regression:
        slices.append(Slice(count, "regression", rerun))
    return tuple(slices)


def rejection(lane: LaneRow, result: object, verify: str | None) -> str | None:
    if not isinstance(result, dict):
        return "not-an-object"
    expected = {
        "run_id": lane.run_id,
        "lane": lane.lane_no,
        "kind": lane.kind,
        "commit": lane.commit,
        "base_commit": lane.base_commit,
    }
    for key, value in expected.items():
        if type(result.get(key)) is not type(value) or result.get(key) != value:
            return f"wrong-{key.replace('_', '-')}"
    if result.get("method") not in (*((verify,) if verify else ()), *FALLBACK_METHODS):
        return "wrong-method"
    if result.get("status") not in LANE_STATUSES:
        return "wrong-status"
    scenarios = result.get("scenarios")
    if not isinstance(scenarios, list) or not all(isinstance(item, dict) for item in scenarios):
        return "wrong-scenarios"
    if sorted(str(item.get("id")) for item in scenarios) != sorted(s_id(item) for item in lane.scenarios):
        return "wrong-scenarios"
    if any(item.get("result") not in SCENARIO_RESULTS for item in scenarios):
        return "wrong-scenario-result"
    causes = get_args(Cause) if result["method"] == verify else ("product",)
    if any((item.get("cause") in causes) != (item["result"] == "failed") for item in scenarios):
        return "wrong-cause"
    return None


_DRIFT = ("none", "advisory", "beyond-tolerance")


def visual_claims(result: dict, detail: Detail, manifest: Mapping) -> dict:
    mismatched = {canonical_path(e["path"]) for e in _manifest_entries(manifest.get("mismatches"))}
    collected = {
        canonical_path(e["path"]): (e.get("sha256"), e.get("size"))
        for e in _manifest_entries(manifest.get("files"))
        if canonical_path(e["path"]) not in mismatched
    }
    scenarios = []
    for item in result["scenarios"]:
        target = detail.live.get(qa_id(item["id"]), {}).get("target")
        stored = {k: v for k, v in item.items() if k != "visual"}
        if target is not None:
            stored["visual"] = _visual(item, target, collected)
        scenarios.append(stored)
    return {**result, "scenarios": scenarios}


def _manifest_entries(raw: object) -> list[Mapping]:
    if not isinstance(raw, list):
        return []
    return [e for e in raw if isinstance(e, dict) and isinstance(e.get("path"), str)]


def _screenshot_backed(item: Mapping, collected: Mapping[str, tuple[object, object]]) -> bool:
    path = f"{item['id']}/{AFTER_SCREENSHOT}"
    receipts = [
        (e.get("sha256"), e.get("size"))
        for e in _manifest_entries(item.get("artifacts"))
        if canonical_path(e["path"]) == path
    ]
    if path not in collected:
        return False
    size = collected[path][1]
    return type(size) is int and size > 0 and receipts == [collected[path]]


def _visual(item: Mapping, target: Mapping, collected: Mapping[str, tuple[object, object]]) -> dict:
    claim = item.get("visual")
    name = f"{target['board']}/{target['state']}"
    compared = (
        "unavailable" not in target
        and _screenshot_backed(item, collected)
        and isinstance(claim, dict)
        and claim.get("target") == name
        and claim.get("comparison") == "compared"
        and claim.get("drift") in _DRIFT
    )
    drift = claim["drift"] if compared else "none"
    if drift == "beyond-tolerance" and target.get("fidelity") == "directional":
        drift = "advisory"
    return {"target": name, "comparison": "compared" if compared else "unavailable", "drift": drift}


def newest(rows: Sequence[LaneRow]) -> dict[int, LaneRow]:
    latest: dict[int, LaneRow] = {}
    for row in sorted(rows, key=lambda item: (item.slice, item.attempt)):
        latest[row.slice] = row
    return latest


@dataclass(frozen=True)
class _LaneResult:
    lane: int
    app: ScenarioResult
    contradictory: bool = False

    @property
    def outcome(self) -> str:
        return "drift" if self.app.cause == "drift" else self.app.result


def _results(rows: Sequence[LaneRow]) -> tuple[dict[str, _LaneResult], dict[str, _LaneResult]]:
    head: dict[str, _LaneResult] = {}
    base: dict[str, _LaneResult] = {}
    for row in rows:
        if row.state != "reported" or row.result is None:
            continue
        target = base if row.kind in _ON_BASE else head
        for item in row.result["scenarios"]:
            key = qa_id(item["id"])
            result = _LaneResult(row.lane_no, scenario_result(item))
            previous = target.get(key)
            if previous is None:
                target[key] = result
            elif previous.app != result.app:
                if row.kind in _ON_BASE and result.outcome in _UNRESOLVED_BASE:
                    target[key] = result
                elif row.kind in _ON_BASE and previous.outcome in _UNRESOLVED_BASE:
                    continue
                elif "failed" in (previous.outcome, result.outcome):
                    failure = previous if previous.outcome == "failed" else result
                    target[key] = replace(failure, contradictory=True)
    return head, base


def owed_base_check(rows: Sequence[LaneRow], new: Sequence[str]) -> tuple[str, ...]:
    latest = newest(rows).values()
    if any(row.kind == "base-check" for row in latest) or any(row.state != "reported" for row in latest):
        return ()
    head, base = _results(list(latest))
    return tuple(
        item for item, result in head.items() if result.outcome == "failed" and item not in base and item not in new
    )


def head_lanes(rows: Sequence[LaneRow]) -> list[LaneRow]:
    return [row for row in newest(rows).values() if row.kind == "head" and row.state == "reported"]


def unsigned_pack(rows: Sequence[LaneRow], detail: Detail) -> str | None:
    for row in head_lanes(rows):
        for pack in pack_ids(tuple(_scenario(detail.live[item]) for item in row.scenarios)):
            if pack_key(pack) not in (row.pack_keys or ()):
                return pack
    return None


_UNRESOLVED_BASE = {
    "inconclusive": "inconclusive at the base commit",
    "needs-human": "needs human at the base commit",
    "drift": "drift at the base commit",
    "unverified": "unverified at the base commit",
}


def _unresolved_base_reason(outcome: str | None, *, unverified: bool) -> str:
    if outcome in _UNRESOLVED_BASE:
        return _UNRESOLVED_BASE[outcome]
    if unverified:
        return "unverified at the base commit"
    return "no base result"


def _base_failure_finding(label: str, head: _LaneResult, base: _LaneResult) -> str:
    match = failure_match(head.app, base.app)
    if head.contradictory:
        reason = "contradictory head results"
    elif base.contradictory:
        reason = "contradictory base results"
    elif match == "same":
        return f"- [follow-up] {label}: failed at the head commit and also on the base commit"
    elif match == "different":
        reason = (
            f"different observations: head lane {head.lane} obs-{observation_digest(head.app.observed)}, "
            f"base lane {base.lane} obs-{observation_digest(base.app.observed)}. Reproduce each"
        )
    elif not head.app.observed:
        reason = "head observation missing"
    elif not base.app.observed:
        reason = "base observation missing"
    else:
        reason = "incomparable product failures"
    return f"- [base-unresolved] {label}: failed at the head commit; base comparison unresolved ({reason})"


def decide(rows: Sequence[LaneRow], detail: Detail) -> Decision:
    latest = list(newest(rows).values())
    gaps: list[str] = [] if detail.ids else ["no scenarios"]
    unverified: set[str] = set()
    base_unverified: set[str] = set()
    for row in latest:
        if row.state in GAPS:
            gap = f"lane {row.lane_no} ({row.kind}): {row.state}, {row.reason}"
            if row.reason and row.reason.startswith("launch-unresolved:"):
                source = "an earlier launch" if row.reason == UNRESOLVED_PRIOR else row.runner
                gap += f" ({source} may have started an agent; it was not confirmed stopped)"
            if row.reason in ("handover-ended", "handover-timeout"):
                missing = ("result uploaded, evidence bundle missing" if row.result is not None
                           else "verdict checkpoint uploaded, result missing")
                gap += f" ({missing})"
                if row.kind == "head":
                    unverified.update(row.scenarios)
                elif row.kind in _ON_BASE:
                    base_unverified.update(row.scenarios)
            gaps.append(gap)
        elif row.state == "reported" and row.result is not None and row.result["status"] == "BLOCKED":
            gaps.append(f"lane {row.lane_no} ({row.kind}): reported BLOCKED")
    current, base = _results(latest)
    head = {key: result.outcome for key, result in current.items()}
    gaps.extend(f"{item}: inconclusive at the head commit" for item in detail.ids if head.get(item) == "inconclusive")
    gaps.extend(f"{item}: not run at the head commit" for item in detail.ids if item not in head and item not in unverified)
    table = tuple(
        (item, str(detail.live.get(item, {}).get("criterion", "")),
         _WORDS.get(head.get(item, ""), "Unverified" if item in unverified else "Not run"))
        for item in detail.ids
    )
    findings: list[str] = []
    for item, criterion, word in table:
        if word != "Failed":
            continue
        previous = base.get(item)
        outcome = previous.outcome if previous else None
        if item in detail.new:
            findings.append(
                f"- [blocking] {item} ({criterion}): failed at the head commit on a journey new in this pull request"
            )
        elif previous and outcome == "failed":
            findings.append(_base_failure_finding(f"{item} ({criterion})", current[item], previous))
        elif outcome == "verified":
            findings.append(
                f"- [blocking] {item} ({criterion}): failed at the head commit and not on the base commit"
            )
        else:
            reason = _unresolved_base_reason(outcome, unverified=item in base_unverified)
            findings.append(
                f"- [unresolved] {item} ({criterion}): failed at the head commit; base comparison unresolved ({reason})"
            )
            gaps.append(f"{item}: base comparison unresolved ({reason})")
    findings.extend(
        f"- [drift] {item} ({criterion}): the verify skill or its map no longer matches the app; "
        "maintain-verification-skill owns it, not a product change"
        for item, criterion, word in table
        if word == "Drift"
    )
    if gaps:
        result: Result = "BLOCKED"
    elif findings:
        result = "FAIL"
    elif any(word == "Needs human" for _, _, word in table):
        result = "PARTIAL"
    else:
        result = "PASS"
    return Decision(result, table, tuple(findings), tuple(gaps))


def asked(detail: Detail) -> tuple[AskedScenario, ...]:
    return tuple(
        AskedScenario(id=sid, after=f"{sid}/{AFTER_SCREENSHOT}", pass_output=f"{sid}/{PASS_OUTPUT}")
        for sid in map(s_id, detail.ids)
    )


def receipts(plan: RunPlan, rows: Sequence[LaneRow]) -> tuple[LaneEvidence, ...]:
    return tuple(
        LaneEvidence(
            lane=row.lane_no,
            commit=row.commit,
            method=row.result["method"],
            result=row.result,
            manifest=_manifest(lane_dir(plan.evidence_root, plan.repo, plan.ticket, row.run_id, row.lane_no)),
        )
        for row in newest(rows).values()
        if row.state == "reported" and row.result is not None
    )


def _manifest(folder: Path) -> Mapping:
    try:
        return json.loads((folder / MANIFEST_NAME).read_bytes())
    except (OSError, ValueError):
        return {}


def audited(
    decision: Decision, verdict: Literal["clean"] | tuple[Gap, ...], start: str, head: str
) -> Decision | Stale:
    if verdict == "clean":
        return decision
    if any(gap.kind == "head-moved" for gap in verdict):
        return Stale(start, head)
    lines = (f"{_where(gap)}{gap.kind}, {_GAP_PHRASES[gap.kind]}" for gap in verdict)
    return replace(decision, result="BLOCKED", gaps=decision.gaps + tuple(dict.fromkeys(lines)))


def _where(gap: Gap) -> str:
    lane = None if gap.lane is None else f"lane {gap.lane}"
    if gap.scenario is None:
        return "" if lane is None else f"{lane}: "
    return f"{qa_id(gap.scenario)}: " if lane is None else f"{qa_id(gap.scenario)} ({lane}): "


def _assignment_receipt_line(
    detail: Detail,
    *,
    runner: str,
    accepted_runner: str | None,
    move_reason: str | None,
    unconfirmed: bool,
) -> str | None:
    if detail.assignment is None:
        return None
    assigned = detail.assignment.selected
    reason = move_reason if move_reason in MOVE_REASONS else None
    if accepted_runner is None:
        accepted = "acceptance unconfirmed" if unconfirmed else "accepted none"
        if runner != assigned:
            suffix = f"attempted {runner}; moved: {reason}" if reason else f"attempted {runner}"
            return f"Runner: assigned {assigned}, {accepted} ({suffix})"
        return f"Runner: assigned {assigned}, {accepted}"
    if accepted_runner == assigned:
        return f"Runner: assigned {assigned}, accepted {accepted_runner}"
    if reason:
        return f"Runner: assigned {assigned}, accepted {accepted_runner} (moved: {reason})"
    return f"Runner: assigned {assigned}, accepted {accepted_runner}"


def render_comment(
    plan: RunPlan | None,
    detail: Detail,
    decision: Decision,
    *,
    runner: str,
    attempt: int,
    lanes: Sequence[tuple[LaneRow, str]],
    evidence_url: str | None = None,
    exploration: Sequence[str] = (),
    accepted_runner: str | None | object = _UNSET,
    move_reason: str | None = None,
    unconfirmed: bool = False,
) -> str:
    fields = [
        "kind=qa", f"from={ORCHESTRATOR}", "role=qa", f"head={detail.head}", f"result={decision.result}",
        *((f"cause={decision.cause}",) if decision.cause else ()),
        f"scope={detail.scope}",
    ]
    launched = {row.slice for row, _ in lanes if row.kind != "base-check"}
    if launched:
        fields.append(f"lanes={len(launched)}")
    if plan is not None:
        fields.append(f"env={plan.qa.profile}")
    fields.extend((f"runner={runner}", f"arm={detail.arm}", f"attempt={attempt}"))
    parts = [f"<!-- orch:v1 {' '.join(fields)} -->", f"## QA result: {decision.result}"]
    resolved_accepted = (
        next((row.runner for row, _ in lanes if row.agent_id), None)
        if accepted_runner is _UNSET
        else accepted_runner
    )
    receipt_line = _assignment_receipt_line(
        detail,
        runner=runner,
        accepted_runner=resolved_accepted if isinstance(resolved_accepted, str) else None,
        move_reason=move_reason,
        unconfirmed=unconfirmed,
    )
    if receipt_line is not None:
        parts.append(receipt_line)
    if decision.table:
        parts.append(scenario_table(decision.table))
    if human := [f"- {item} ({criterion})" for item, criterion, word in decision.table if word == "Needs human"]:
        parts.append("Needs a human check:\n" + "\n".join(human))
    audited_lines = _audited_evidence_lines(detail, lanes)
    if audited_lines:
        parts.append("Audited evidence:\n" + "\n".join(audited_lines))
    if decision.findings:
        parts.append("Findings:\n" + "\n".join(decision.findings))
    if decision.gaps:
        parts.append("Gaps:\n" + "\n".join(f"- {gap}" for gap in decision.gaps))
    if lanes:
        parts.append(
            "Lanes:\n"
            + "\n".join(
                f"- lane {row.lane_no} ({row.kind}): {_redact_trial(str(row.agent_url))} {info}" for row, info in lanes
            )
        )
    parts.extend(exploration)
    if evidence_url:
        parts.append(f"Evidence: {evidence_url}")
    parts.append(f"<!-- qa-run {detail.run_id} -->")
    return "\n\n".join(parts) + "\n"


def _audited_evidence_lines(detail: Detail, lanes: Sequence[tuple[LaneRow, str]]) -> tuple[str, ...]:
    by_id: dict[str, Mapping] = {}
    for row, _ in lanes:
        if row.kind != "head" or row.result is None:
            continue
        for item in row.result.get("scenarios") or ():
            if isinstance(item, Mapping) and isinstance(item.get("id"), str):
                by_id[qa_id(item["id"])] = item
    lines: list[str] = []
    for item in detail.ids:
        entry = by_id.get(item)
        if entry is None:
            continue
        observed = " ".join(str(entry.get("observed") or "").split())
        if len(observed) > 240:
            observed = observed[:239].rstrip() + "…"
        receipts_list = [
            Path(str(art["path"])).name
            for art in entry.get("artifacts") or ()
            if isinstance(art, Mapping) and art.get("path")
        ]
        if not observed and not receipts_list:
            continue
        criterion = str(detail.live.get(item, {}).get("criterion", ""))
        label = f"{item} ({criterion})" if criterion else item
        summary = observed or "verified"
        if receipts_list:
            summary += f" (receipts: {', '.join(receipts_list)})"
        lines.append(f"- {label}: {summary}")
    return tuple(lines)


def scenario_table(table: Sequence[tuple[str, str, str]]) -> str:
    if not table:
        return ""
    return "| Scenario | Criterion | Result |\n| --- | --- | --- |\n" + "\n".join(
        f"| {item} | {criterion} | {word} |" for item, criterion, word in table
    )


Post = Callable[[str, int, str, str], str]
MachinesSource = Callable[[], MachinesConfig | None]


def latest_machines(path: Path, loaded: MachinesConfig | None) -> MachinesSource:
    key, config = live_settings.file_key(path), loaded

    def machines() -> MachinesConfig | None:
        nonlocal key, config
        found = live_settings.file_key(path)
        if found != key:
            key = found
            try:
                fresh, findings = load_machines_yml(path)
            except OSError:
                fresh, findings = None, []
            if fresh is not None and not any(item.severity == "error" for item in findings):
                config = fresh
        return config

    return machines


def placement_machines(connection: sqlite3.Connection, machines: MachinesConfig | None) -> MachinesConfig | None:
    live = live_settings.peek(connection)
    return live.placement_config(machines) if live is not None and machines is not None else machines


def _qa_costs(connection: sqlite3.Connection, account: str, repo: str, now: float) -> dict[str, usage_readings.Cost]:
    return {
        window: usage_readings.estimate(
            connection, account=account, harness="claude", action="qa", project=repo, window=window, now=now
        )
        for window in usage_readings.WINDOWS
    }


def _commit_usage(connection: sqlite3.Connection, lane_id: str, account: str, repo: str, now: float) -> None:
    costs = _qa_costs(connection, account, repo, now)
    usage_readings.record_job_start(
        connection,
        job_id=lane_id,
        kind="qa",
        account=account,
        harness="claude",
        action="qa",
        project=repo,
        started_at=now,
        estimate={window: cost.value for window, cost in costs.items()},
        expected_seconds=usage_readings.expected_seconds(costs),
    )


def read_account_states(
    connection: sqlite3.Connection,
    machines: MachinesConfig | None,
    accounts: Sequence[str],
    now: float,
    project: str | None = None,
) -> dict[str, AccountState]:
    config = placement_machines(connection, machines)
    loads = device_pool.account_loads(connection, config, now)
    states: dict[str, AccountState] = {}
    for account in accounts:
        declared = None if config is None else config.account(account)
        if declared is None:
            paused = config is not None
            signed_in = (account, orch_host(config)) not in loads.signed_out
        else:
            paused = declared.paused
            signed_in = account in loads.signed_in_on(config, config.orch_host, declared.harness)
        states[account] = AccountState(
            score=loads.score_of(account),
            paused=paused,
            signed_in=signed_in,
            limited=account in loads.held,
            running=loads.running.get(account, 0),
            recent_placements=loads.recent_placements.get(account, 0),
            last_placed_at=loads.last_placed_at.get(account, (0.0, 0)),
            admissible=project is None
            or device_pool.forecast(loads, account, _qa_costs(connection, account, project, now), now).admissible,
        )
    return states


def db_account_reader(queue: SQLiteJobQueue, machines: MachinesSource) -> AccountStateReader:
    def read(accounts: Sequence[str], project: str | None = None) -> dict[str, AccountState]:
        with queue.connect() as connection:
            return read_account_states(connection, machines(), accounts, queue.now(), project)

    return read


def recipient_serving(machines: MachinesSource) -> Callable[[sqlite3.Connection, str], frozenset[str] | None]:
    def serving(connection: sqlite3.Connection, recipient: str) -> frozenset[str] | None:
        config = placement_machines(connection, machines())
        return None if config is None else config.serving(recipient)

    return serving


def serving_accounts_for(runners: Mapping[str, Runner]) -> dict[str, dict[str, frozenset[str]]]:
    return {
        name: by_environment
        for name, runner in runners.items()
        if isinstance(runner, ClaudeCloudRunner) and (by_environment := pools(runner.config.environments))
    }


@dataclass
class LaneStream:
    replay: telemetry.Replay | None
    written: set[str]
    followed: bool = False
    has_browser: bool = False
    recorded: bool = False
    frames: FrameStore | None = None
    settled: set[str] = field(default_factory=set)
    waited: set[str] = field(default_factory=set)


_ACTIVE_QA_JOB = (
    "recipient = ? AND (state = 'running' "
    "OR id IN (SELECT job_id FROM qa_lanes WHERE state IN ('launching', 'running')))"
)


class _ProgressDefault:
    pass


_AUTO_PROGRESS = _ProgressDefault()


def qa_replay_target(
    lane_id: str, state: Path, env: Mapping[str, str], *, progress_only: bool,
) -> telemetry.ReplayTarget:
    target = telemetry.replay_target(lane_id, QA_RECIPIENT, state, env)
    if not progress_only or target.refused or not target.shared_root:
        return target
    root = Path(target.shared_root)
    try:
        parent_mode = root.parent.lstat().st_mode
        if not stat.S_ISDIR(parent_mode) or parent_mode & stat.S_IWOTH:
            return target._replace(refused="unsafe progress directory")
        for path in (root, root / QA_RECIPIENT):
            mode = path.lstat().st_mode
            if not stat.S_ISDIR(mode) or mode & 0o022:
                return target._replace(refused="unsafe progress directory")
    except OSError:
        return target._replace(refused="progress directory unavailable")
    return target


_LiveResult = tuple[list[Milestone], bool]
_Close = tuple[str, str]
_ClosingListing = frozenset[str] | Literal["incomplete", "failed"]


class _LiveKeys(NamedTuple):
    sids: dict[str, str]
    pairs: dict[str, dict[str, str]]
    startup: dict[str, str]

    def names(self) -> frozenset[str]:
        return frozenset(key for halves in self.pairs.values() for key in halves.values()).union(self.startup.values())

    def restricted(self, names: frozenset[str]) -> _LiveKeys:
        pairs = {
            sid: {kind: key for kind, key in halves.items() if key in names}
            for sid, halves in self.pairs.items()
        }
        return _LiveKeys(self.sids, pairs, {phase: key for phase, key in self.startup.items() if key in names})


@dataclass
class _FinalProbe:
    future: Future[_LiveResult] = field(default_factory=Future)
    seen: list[Milestone] = field(default_factory=list)
    listing: _LiveKeys | Literal["incomplete", "failed"] = "incomplete"
    completed_at: float | None = None
    tally: ReadTally | None = None
    reached: Milestone | None = None
    prior_unknown: bool = False
    refused: bool = False
    in_time: bool = False


def _mixed_target(
    assignment: Assignment | None, runner: str
) -> tuple[str, str, tuple[tuple[str, str], ...]] | None:
    """The mixed record's launch profile when ``runner`` is its selected runner."""
    if assignment is None or runner != assignment.selected:
        return None
    return assignment.mixed_lane


def _environment(qa: QaConfig, runner: str, assignment: Assignment | None) -> str | None:
    mixed = _mixed_target(assignment, runner)
    if mixed is not None:
        return mixed[0]
    return next((item.environment for item in qa.runners if item.name == runner), None)


@dataclass
class QaWorker:
    queue: SQLiteJobQueue
    runners: Mapping[str, Runner]
    factory: Callable[[str], FactoryConfig]
    base_commit: Callable[[str, str, str], str]
    post: Post
    storage: Callable[[str], Storage] | None = None
    head: Callable[[str, int], str] | None = None
    max_cloud_lanes: int = DEFAULT_MAX_CLOUD_LANES
    shares_usage_with: Mapping[str, str] = field(default_factory=dict)
    serving: Mapping[str, Mapping[str, frozenset[str]]] = field(default_factory=dict)
    recipient_serving: Callable[[sqlite3.Connection, str], frozenset[str] | None] = lambda connection, recipient: None
    log: Callable[[str], None] = lambda line: None
    evidence: Mapping[str, QaStorage] = field(default_factory=dict)
    free_bytes: Callable[[Path], int] = lambda path: shutil.disk_usage(path).free
    linear: LinearClient | None = None
    gate: WriteGate | None = None
    upload_cap: int = UPLOAD_CAP_BYTES
    place: Callable[[sqlite3.Connection, str, str], bool] = lambda connection, job_id, repo: True
    pool_machines: MachinesSource | None = field(default=None, repr=False)
    _plans: dict[str, RunPlan] = field(default_factory=dict)
    _telemetry: dict[str, _LocalLaneTelemetry] = field(default_factory=dict, repr=False)
    _telemetry_failed: set[str] = field(default_factory=set)
    _followers: dict[str, _CloudLane] = field(default_factory=dict, init=False, repr=False)
    _followers_lock: threading.Lock = field(default_factory=threading.Lock, init=False, repr=False)
    _followed_done: set[str] = field(default_factory=set, init=False, repr=False)
    _low_disk: set[str] = field(default_factory=set)
    _skips_logged: set[tuple[str, str]] = field(default_factory=set)
    _no_linear_logged: set[str] = field(default_factory=set)
    _bucket_retry_at: dict[str, float] = field(default_factory=dict)
    _stop_retry_at: dict[str, float] = field(default_factory=dict, init=False, repr=False)
    environ: Mapping[str, str] = field(default_factory=lambda: os.environ, repr=False)
    _streams: dict[str, LaneStream] = field(default_factory=dict, repr=False)
    _checkpointed: set[str] = field(default_factory=set, repr=False)
    _late_probes: dict[str, _FinalProbe] = field(default_factory=dict, repr=False)
    _closing_listing: dict[str, _ClosingListing] = field(default_factory=dict, repr=False)
    _settled_startup: dict[str, set[str]] = field(default_factory=dict, repr=False)
    _stream_lock: threading.Lock = field(default_factory=threading.Lock, init=False, repr=False)
    _replay_locks: dict[str, threading.Lock] = field(default_factory=dict, init=False, repr=False)
    _owed_polls: SimpleQueue[LaneRow] = field(default_factory=SimpleQueue, repr=False)
    _poll_gap: tuple[float, int] | None = field(default=None, init=False, repr=False)
    _replay_notes: dict[str, str] = field(default_factory=dict)
    _telemetry_ready: bool = False
    environment_manifest: Callable[[RunPlan, LaneRow, str], EnvironmentManifest | None] | None = None
    progress: ProgressRecorder | _ProgressDefault | None = _AUTO_PROGRESS
    _progress_lock: threading.Lock = field(default_factory=threading.Lock, init=False, repr=False)
    _closing: dict[str, float] = field(default_factory=dict, init=False, repr=False)
    _closing_lock: threading.Lock = field(default_factory=threading.Lock, init=False, repr=False)
    _progress_errors: dict[str, bool] = field(default_factory=dict, init=False, repr=False)
    _usage_limited_until: dict[str, float] = field(default_factory=dict, init=False, repr=False)
    trial: TrialApproval | None = None
    _trial_refused: dict[str, str] = field(default_factory=dict, init=False, repr=False)
    version: str | None = LOADED_VERSION
    _build_observed: set[str] = field(default_factory=set, init=False, repr=False)
    _heartbeat_reads: dict[tuple[str, int], ObservationRecord] = field(default_factory=dict, init=False, repr=False)
    _incomplete_heartbeat_progress: set[tuple[str, int]] = field(default_factory=set, init=False, repr=False)
    _incomplete_milestone_progress: dict[tuple[str, int], Milestone] = field(
        default_factory=dict, init=False, repr=False,
    )
    _stall_shadow_state: dict[tuple[str, int], tuple[str, str] | None] = field(
        default_factory=dict, init=False, repr=False,
    )

    def __post_init__(self) -> None:
        if self.progress is _AUTO_PROGRESS:
            self.progress = ProgressRecorder(self.queue.path.parent / "qa-progress")
        with self.queue.connect() as connection:
            ensure_qa_lanes(connection)

    def _note_progress_error(self, row: LaneRow, exc: Exception, *, persist: bool = True) -> None:
        if row.lane_id not in self._progress_errors:
            self._progress_errors[row.lane_id] = False
            self.log(f"qa progress: {type(exc).__name__}")
        if not persist or self._progress_errors[row.lane_id] or not isinstance(self.progress, ProgressRecorder):
            return
        try:
            with _connect_bounded(self.queue) as connection:
                recorded = record_job_event(connection, row.job_id, "qa-progress-error", row.lane_id, self.queue.now())
            self._progress_errors[row.lane_id] = recorded
        except sqlite3.Error:
            self.log("qa progress: could not persist retention error")

    def _attribute_build(self, row: LaneRow, role: BuildRole) -> None:
        recorder = self.progress
        if row.runner == LOCAL_DOCKER_RUNNER or not isinstance(recorder, ProgressRecorder):
            return
        with self._progress_lock:
            try:
                recorder.attribute_build(Attempt(row.lane_id, row.run_id, row.attempt, row.runner), self.version, role)
            except Exception as exc:
                self._note_progress_error(row, exc)

    def _withdraw_build(self, row: LaneRow) -> None:
        recorder = self.progress
        if row.runner == LOCAL_DOCKER_RUNNER or not isinstance(recorder, ProgressRecorder):
            return
        with self._progress_lock:
            try:
                recorder.withdraw_build(Attempt(row.lane_id, row.run_id, row.attempt, row.runner))
            except Exception as exc:
                self._note_progress_error(row, exc)

    def _read_stop_reply(self, row: LaneRow) -> StopReply | None:
        if (
            row.runner == LOCAL_DOCKER_RUNNER
            or self.progress is None
            or isinstance(self.progress, _ProgressDefault)
            or not row.agent_id
        ):
            return None
        reader = getattr(self.runners.get(row.runner), "stop_reply", None)
        if not callable(reader):
            return None
        try:
            reply = reader(row.agent_id)
        except Exception as exc:
            with self._progress_lock:
                self._note_progress_error(row, exc, persist=False)
            return None
        return reply if isinstance(reply, StopReply) else None

    def _has_confirmed_stop_reply(self, row: LaneRow) -> bool:
        reader = getattr(self.runners[row.runner], "stop_reply", None)
        if not callable(reader):
            return True
        try:
            reply = reader(row.agent_id)
        except Exception:
            return False
        return isinstance(reply, StopReply) and reply.reply_class in CONFIRMED_STOP_REPLY_CLASSES

    def _record_stop_reply(self, row: LaneRow, before: StopReply | None, after: StopReply | None) -> None:
        if after is None:
            return
        repeat = after == before
        reply = after if repeat else StopReply(after.reply_class, self.queue.now())
        self._progress(row, stop_reply=reply, stop_reply_repeat=repeat)

    def _progress_locked(
        self, recorder: ProgressRecorder, row: LaneRow, milestone: Milestone | None = None,
        now: float | None = None, *, unavailable: bool = False, pool_member: str | None = None,
        stop_reply: StopReply | None = None, stop_reply_repeat: bool = False,
        launch_failure: LaunchFailureClass | None = None, unresolved_cause: UnresolvedCause | None = None,
        provider: ProviderState | None = None,
        heartbeat: Heartbeat | None = None, startup_offer: StartupOffer | None = None,
        checks: ChecksState | None = None, checks_receipt: CheckoutChecks | None = None,
    ) -> LaneProgress | None:
        attempt = Attempt(row.lane_id, row.run_id, row.attempt, row.runner)
        if milestone is not None and now is None:
            now = self.queue.now()
        try:
            collecting = self._streams_activity(row.runner)
            observable = (
                collecting and not self._progress_only() and hasattr(self.runners.get(row.runner), "activity")
            )
            observer = "available" if collecting else "unavailable"
            if stop_reply is not None:
                result = recorder.record_stop_reply(
                    attempt, stop_reply, repeat=stop_reply_repeat, activity_observable=observable,
                    observer=observer, launch_called_at=row.launch_called_at,
                    started_at=row.started_at, agent_id=row.agent_id,
                )
            elif startup_offer is not None:
                result = recorder.record_startup_offer(
                    attempt, startup_offer, activity_observable=observable, observer=observer,
                    launch_called_at=row.launch_called_at, started_at=row.started_at, agent_id=row.agent_id,
                )
            elif checks is not None:
                result = recorder.record_checks(attempt, checks, checks_receipt, activity_observable=observable)
            elif heartbeat is not None:
                result = recorder.record_heartbeat(
                    attempt, heartbeat, activity_observable=observable, observer=observer,
                    launch_called_at=row.launch_called_at, started_at=row.started_at, agent_id=row.agent_id,
                )
            elif provider is not None:
                result = recorder.record_provider_state(
                    attempt, provider, activity_observable=observable, observer=observer,
                    launch_called_at=row.launch_called_at, started_at=row.started_at, agent_id=row.agent_id,
                )
            elif unavailable or (milestone is None and not collecting):
                result = recorder.mark_unavailable(
                    attempt, activity_observable=observable, launch_called_at=row.launch_called_at,
                    started_at=row.started_at, agent_id=row.agent_id,
                )
            elif milestone is None:
                result = recorder.load(
                    attempt, activity_observable=observable, observer=observer,
                    launch_called_at=row.launch_called_at,
                    started_at=row.started_at, agent_id=row.agent_id,
                )
            else:
                result = recorder.record(
                    attempt, milestone, now, activity_observable=observable, observer=observer,
                    launch_called_at=row.launch_called_at, started_at=row.started_at, agent_id=row.agent_id,
                    pool_member=pool_member, launch_failure=launch_failure, unresolved_cause=unresolved_cause,
                )
            if not isinstance(result, LaneProgress):
                raise TypeError(f"expected LaneProgress, got {type(result).__name__}")
            if milestone is not None:
                key = (row.lane_id, row.attempt)
                pending = self._incomplete_milestone_progress.get(key)
                if pending is not None and result.reached is not None and result.reached >= pending:
                    self._incomplete_milestone_progress.pop(key, None)
            return result
        except Exception as exc:
            if milestone is not None:
                key = (row.lane_id, row.attempt)
                previous = self._incomplete_milestone_progress.get(key)
                if previous is None or milestone > previous:
                    self._incomplete_milestone_progress[key] = milestone
            self._note_progress_error(row, exc)
            return None

    def _progress(
        self, row: LaneRow, milestone: Milestone | None = None, now: float | None = None,
        *, unavailable: bool = False, pool_member: str | None = None,
        stop_reply: StopReply | None = None, stop_reply_repeat: bool = False,
        launch_failure: LaunchFailureClass | None = None, unresolved_cause: UnresolvedCause | None = None,
        provider: ProviderState | None = None,
        heartbeat: Heartbeat | None = None, startup_offer: StartupOffer | None = None,
        checks: ChecksState | None = None, checks_receipt: CheckoutChecks | None = None,
    ) -> LaneProgress | None:
        recorder = self.progress
        if row.runner == LOCAL_DOCKER_RUNNER or recorder is None or isinstance(recorder, _ProgressDefault):
            return None
        with self._progress_lock:
            return self._progress_locked(
                recorder, row, milestone, now, unavailable=unavailable, pool_member=pool_member,
                stop_reply=stop_reply, stop_reply_repeat=stop_reply_repeat,
                launch_failure=launch_failure, unresolved_cause=unresolved_cause, provider=provider,
                heartbeat=heartbeat, startup_offer=startup_offer, checks=checks, checks_receipt=checks_receipt,
            )

    def _load_observation(self, row: LaneRow) -> ObservationRecord | None:
        if self._progress_only() and isinstance(self.progress, ProgressRecorder):
            with self._progress_lock:
                try:
                    attempt = Attempt(row.lane_id, row.run_id, row.attempt, row.runner)
                    return self.progress.load_observation(attempt, strict=True)
                except Exception as exc:
                    self._note_progress_error(row, exc)
        return None

    def _log_stall(self, row: LaneRow) -> None:
        progress = self._progress(row)
        if progress is None or progress.reached is None:
            return
        diagnosis = diagnose(progress)
        intervals = " ".join(
            f"{name}={value:.1f}s" if isinstance(value, float) else f"{name}={value}"
            for name, value in diagnosis.intervals.items()
        )
        evidence = last_evidence_at(progress)
        intervals += f" start={start_class(progress)} last_evidence={'unknown' if evidence is None else _utc(evidence)}"
        observation = self._load_observation(row)
        intervals += f" {_checks_summary(progress, self._plans.get(row.run_id))}"
        intervals += f" evidence={startup_evidence(progress, observation)} startup={progress.startup_offer}"
        self.log(
            f"qa lane {row.lane_no} of {row.run_id} attempt {row.attempt}: stalled at {diagnosis.stage}; {intervals}"
        )

    def tick(self) -> None:
        self._reconcile_terminal_telemetry()
        self._recycle()
        try:
            self._post_linear()
        except Exception as exc:
            self.log(f"qa linear: {type(exc).__name__}")
        if not self.runners or self.storage is None or self.head is None:
            return
        waiting: Counter[str] = Counter()
        self._charge_running_lanes()
        try:
            waiting = self._claim()
        except Exception as exc:
            self.log(f"qa claim: {type(exc).__name__}: {_redact_trial(str(exc))}")
        pending: list[tuple[Job, RunPlan, list[tuple[LaneRow, _Close | None]]]] = []
        for job in self._active_jobs():
            try:
                final = self._advance(job, waiting)
                if final:
                    pending.append((job, *final))
                    continue
                if self._job_state(job.id) == "running":
                    self.queue.heartbeat(job.id, owner=QA_RECIPIENT)
            except Exception as exc:
                self.log(f"qa run {job.id}: {type(exc).__name__}: {_redact_trial(str(exc))}")
        if not pending:
            return
        closing = [row.lane_id for _, _, rows in pending for row, close in rows if close]
        with self._closing_lock:
            observed_at = self.queue.now()
            self._closing.update(dict.fromkeys(closing, observed_at))
        try:
            self._observe_final([(row, plan.repo) for _, plan, rows in pending for row, _ in rows], observed_at)
            for job, plan, rows in pending:
                try:
                    for row, close in rows:
                        if close:
                            self._close(row, *close, now=observed_at)
                    self._settle_lanes(job, plan)
                    if self._job_state(job.id) == "running":
                        self.queue.heartbeat(job.id, owner=QA_RECIPIENT)
                except Exception as exc:
                    self.log(f"qa run {job.id}: {type(exc).__name__}: {_redact_trial(str(exc))}")
        finally:
            with self._closing_lock:
                for lane in closing:
                    self._closing.pop(lane, None)

    def _recycle(self) -> None:
        for repo, entry in self.evidence.items():
            budget = entry.evidence_budget_gib
            try:
                with self.queue.connect() as connection:
                    report = recycle(
                        connection,
                        root=entry.evidence_root,
                        repo=repo,
                        now=self.queue.now(),
                        budget_bytes=None if budget is None else budget * GIB,
                        retention=entry.lifecycle_days * 86400.0,
                    )
            except Exception as exc:
                self.log(f"qa recycle {repo}: {type(exc).__name__}: {exc}")
                continue
            for path in report.removed:
                self.log(f"qa recycle {repo}: removed run {PurePosixPath(path).name} for the budget")
            if report.deleted:
                self.log(f"qa recycle {repo}: deleted {len(report.deleted)} files")
            for run_id, reason in report.skipped:
                if (run_id, reason) not in self._skips_logged:
                    self._skips_logged.add((run_id, reason))
                    self.log(f"qa recycle {repo}: skipped run {run_id}: {reason}")

    def _check_retention(self, run_id: str, now: float) -> bool:
        recorder = self.progress
        if not isinstance(recorder, ProgressRecorder):
            return True
        incomplete = []
        with self.queue.connect() as connection:
            lanes = connection.execute(
                """
                SELECT lane_id, lane_no, attempt, runner, job_id, EXISTS (
                    SELECT 1 FROM job_events e
                    WHERE e.job_id = l.job_id AND e.event = 'qa-progress-error' AND e.detail = l.lane_id
                ) FROM qa_lanes l
                WHERE run_id = ? AND runner IN (?, ?) AND agent_id IS NOT NULL
                """,
                (run_id, CLAUDE_CLOUD_RUNNER, CURSOR_CLOUD_RUNNER),
            ).fetchall()
        for lane_id, lane_no, number, runner, job_id, failed in lanes:
            attempt = Attempt(lane_id, run_id, number, runner)
            try:
                with self._progress_lock:
                    retained = (
                        not failed
                        and lane_id not in self._progress_errors
                        and recorder.retention(attempt) == "complete"
                    )
            except Exception:
                retained = False
            if not retained:
                detail = f"lane {lane_no} attempt {number}"
                self.log(f"qa retention: run {run_id} {detail} incomplete")
                incomplete.append((job_id, detail))
        if incomplete:
            with self.queue.connect() as connection:
                for job_id, detail in incomplete:
                    record_job_event(connection, job_id, "qa-retention-incomplete", detail, now)
        return not incomplete

    def sweep_bucket(self) -> None:
        if self.storage is None:
            return
        closed = ", ".join(f"'{state}'" for state in CLOSED_STATES)
        open_lanes = ", ".join(f"'{state}'" for state in OPEN)
        for repo in self.evidence:
            now = self.queue.now()
            if now < self._bucket_retry_at.get(repo, 0):
                continue
            run_id = None
            try:
                with self.queue.connect() as connection:
                    rows = connection.execute(
                        f"""
                        SELECT r.run_id, j.repo FROM qa_runs r JOIN jobs j ON j.id = r.job_id
                        WHERE r.repo = ? AND r.bucket_deleted_at IS NULL AND j.state NOT IN ('queued', 'running')
                            AND NOT EXISTS (
                                SELECT 1 FROM qa_lanes l WHERE l.run_id = r.run_id AND l.state IN ({open_lanes})
                            )
                            AND EXISTS (
                                SELECT 1 FROM ticket_state s
                                WHERE lower(s.repo) = r.repo AND s.ticket_id = r.ticket_id
                                    AND s.workflow_state IN ({closed})
                            )
                        ORDER BY r.started_at, r.rowid LIMIT ?
                        """,
                        (repo, BUCKET_DELETES_PER_TICK),
                    ).fetchall()
                for run_id, job_repo in rows:
                    try:
                        retained = self._check_retention(run_id, now)
                    except sqlite3.Error:
                        retained = False
                        self.log(f"qa retention: run {run_id} incomplete, database unavailable")
                    for row in self._lanes(run_id):
                        self._finish_follower(row, row.state, adopt=False)
                    count = self.storage(repo).delete_prefix(run_prefix(job_repo, run_id))
                    with self.queue.connect() as connection:
                        connection.execute(
                            "UPDATE qa_runs SET bucket_deleted_at = ? WHERE run_id = ?", (self.queue.now(), run_id)
                        )
                    if retained:
                        self.log(f"qa bucket {repo}: deleted run {run_id} ({count} objects)")
                    else:
                        self.log(f"qa bucket {repo}: removed {count} objects for run {run_id}, retention incomplete")
            except Exception as exc:
                text = str(exc) if isinstance(exc, StorageError) else type(exc).__name__
                where = "" if run_id is None else f"run {run_id} "
                self.log(f"qa bucket {repo}: {where}delete failed: {text}")
                self._bucket_retry_at[repo] = now + BUCKET_BACKOFF_SECONDS

    def _disk_low(self, repo: str) -> bool:
        entry = self.evidence.get(repo)
        if entry is None or entry.min_free_gib is None:
            return False
        root = entry.evidence_root
        try:
            root.mkdir(parents=True, exist_ok=True)
            free = self.free_bytes(root)
        except OSError as exc:
            reason = f"cannot read free space ({exc.strerror or exc})"
        else:
            if free >= entry.min_free_gib * GIB:
                if repo in self._low_disk:
                    self._low_disk.discard(repo)
                    self.log(f"qa claim resumed for {repo}: {root}")
                return False
            reason = f"has {free // GIB} GiB free, below {entry.min_free_gib} GiB"
        if repo not in self._low_disk:
            self._low_disk.add(repo)
            self.log(f"qa claim paused for {repo}: {root} {reason}")
        return True

    def _charge_running_lanes(self) -> None:
        """Charge lanes an older worker accepted without a usage row, before anything picks an account."""
        served = getattr(self.runners.get(CLAUDE_CLOUD_RUNNER), "served_account", None)
        if not callable(served):
            return
        with self.queue.connect() as connection:
            usage_readings.ensure_history_tables(connection)
            rows = [
                LaneRow.of(row)
                for row in connection.execute(
                    "SELECT * FROM qa_lanes WHERE runner = ? AND state = 'running' AND agent_id IS NOT NULL"
                    f" AND lane_id NOT IN (SELECT job_id FROM {usage_readings.JOBS_TABLE} WHERE kind = 'qa')",
                    (CLAUDE_CLOUD_RUNNER,),
                )
            ]
        jobs = {job.id: job for job in self._active_jobs()} if rows else {}
        for row in rows:
            if (job := jobs.get(row.job_id)) is None:
                continue
            try:
                plan = self._plan(job)
                environment = _environment(plan.qa, row.runner, plan.detail.assignment)
                account = served(row.lane_id, row.agent_id, environment)
                if account is not None:
                    with self.queue.connect() as connection:
                        _commit_usage(connection, row.lane_id, account, job.request.repo, row.started_at)
            except Exception as exc:
                self.log(f"qa usage {row.lane_id}: {type(exc).__name__}")

    def _claim(self) -> Counter[str]:
        now = self.queue.now()
        waiting: Counter[str] = Counter()
        low: dict[str, bool] = {}
        with self.queue.connect() as connection:
            jobs = [
                job_from_row(
                    connection.execute("SELECT * FROM jobs WHERE id = ?", (candidate.id,)).fetchone(),
                    connection,
                )
                for candidate in claim_order(connection, QA_RECIPIENT, now=now)
            ]
        for job in jobs:
            raw = json.loads(job.request.detail or "{}")
            if "live" not in raw:
                self._fail_old(job)
                continue
            assignment = Assignment.of(raw.get("assignment"))
            if assignment is not None and assignment.refusal is not None:
                self._unplanned(job, ValueError(assignment.refusal), now)
                continue
            if assignment is not None and raw.get("arm", "primary") == "primary":
                self._claim_assigned(job, assignment, low, waiting, now)
                continue
            runner = raw["runner"]
            if runner not in self.runners or runner == GEMINI_TRIAL_RUNNER:
                continue
            repo = job.request.repo.lower()
            if repo not in low:
                low[repo] = self._disk_low(repo)
            if low[repo]:
                self._restart_wait(job)
                continue
            recipient = self.shares_usage_with.get(runner)
            with self.queue.connect() as connection:
                backed_off = _backoff_gate(connection, repo, runner, now) is not None or (
                    recipient is not None and self._usage_limited_until.get(recipient, 0.0) > now
                )
                try_backup = (
                    backed_off and raw.get("arm") == "primary" and "assignment" not in raw
                    and _circuit_open(connection, repo, runner)
                )
            if backed_off:
                try:
                    self._storage(job)
                except ValueError as exc:
                    self._unplanned(job, exc, now)
                    continue
                if try_backup and self._claim_ordered_backup(job, runner, waiting):
                    continue
                self._restart_wait(job)
                continue
            try:
                plan = self._plan(job)
            except Exception as exc:
                self._unplanned(job, exc, now)
                continue
            with self.queue.connect() as connection:
                reason = self._yields(connection, job.id, runner, plan.qa, now)
                if reason is None and plan.slices:
                    pool = self._pool_unavailable(connection, runner, plan.qa, now, repo)
                    reason = None if pool is None else _POOL_WAITS[pool]
                if reason is not None:
                    _restart_wait(connection, job.id, now)
                    if _note_yield(connection, job, reason, now):
                        self.log(f"qa job {job.id}: waits, {reason}")
                    continue
            if self._open_count(runner) >= self.max_cloud_lanes:
                waiting[runner] += 1
                self._restart_wait(job)
                continue
            with self.queue.connect() as connection:
                connection.execute("BEGIN IMMEDIATE")
                if _open_count(connection, runner) >= self.max_cloud_lanes:
                    waiting[runner] += 1
                    _restart_wait(connection, job.id, now)
                elif not self.place(connection, job.id, job.request.repo):
                    _restart_wait(connection, job.id, now)
                elif _take(connection, job.id, now) and plan.slices:
                    _reserve(connection, job, plan, plan.slices[0], runner, attempt=1, now=now)
                connection.commit()
        return waiting

    def _claim_ordered_backup(self, job: Job, primary: str, waiting: Counter[str]) -> bool:
        """Route an unstarted primary only during this project's circuit cooldown."""
        try:
            plan = self._plan(job)
        except Exception:
            # A temporary plan lookup failure during backoff must leave the job queued.
            return False
        order = tuple(item.name for item in plan.qa.runners)
        if (
            plan.qa.shootout or plan.qa.allocation is not None or not plan.slices
            or len(order) != 2 or order[0] != primary or LOCAL_DOCKER_RUNNER in order
        ):
            return False
        backup = order[1]
        with self.queue.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            now = self.queue.now()
            if connection.execute("SELECT 1 FROM qa_lanes WHERE run_id = ?", (plan.detail.run_id,)).fetchone():
                return False
            # Planning can outlast backoff. Let the next ordinary claim probe the primary.
            spent = self._spent_recipients(connection, now)
            if self._ineligible_reason(connection, job, primary, plan.qa, now, spent=spent) != "circuit-open":
                return False
            reason = self._ineligible_reason(connection, job, backup, plan.qa, now, spent=spent)
            if reason == "capacity":
                waiting[backup] += 1
            if reason or not self.place(connection, job.id, job.request.repo) or not _take(connection, job.id, now):
                return False
            _reserve(connection, job, plan, plan.slices[0], backup, attempt=1, now=now)
            record_runner_moved(connection, plan.detail.run_id, backup)
            _record_runner_moved_event(
                connection, job, assigned=primary, from_runner=primary, to_runner=backup,
                reason="circuit-open", stage="claim", now=now, attempt=job.request.attempt, lane=1,
            )
            connection.commit()
        self.log(f"qa job {job.id}: moved {primary} -> {backup} (circuit-open)")
        return True

    def _claim_assigned(
        self,
        job: Job,
        assignment: Assignment,
        low: dict[str, bool],
        waiting: Counter[str],
        now: float,
    ) -> None:
        repo = job.request.repo.lower()
        if repo not in low:
            low[repo] = self._disk_low(repo)
        if low[repo]:
            with self.queue.connect() as connection:
                connection.execute("BEGIN IMMEDIATE")
                _restart_wait(connection, job.id, now)
                noted = _record_unserved_event(
                    connection, job, assigned=assignment.selected, stage="claim", now=now, reason="low-disk"
                )
                connection.commit()
            if noted:
                self.log(f"qa job {job.id}: unserved (assigned {assignment.selected}, low-disk)")
            return
        with self.queue.connect() as connection:
            pre_spent = self._spent_recipients(connection, now)
            pre_reasons: dict[str, MoveReason] = {}
            for candidate in assignment.order:
                reason = self._pre_plan_ineligible_reason(connection, job, candidate, now, spent=pre_spent)
                if reason is None:
                    pre_reasons.clear()
                    break
                pre_reasons[candidate] = reason
        if pre_reasons and any(reason not in PERMANENT_UNSERVED_REASONS for reason in pre_reasons.values()):
            try:
                self._storage(job)
            except ValueError as exc:
                self._unplanned(job, exc, now)
                return
            noted_unserved_pre: str | None = None
            with self.queue.connect() as connection:
                connection.execute("BEGIN IMMEDIATE")
                _restart_wait(connection, job.id, now)
                if _record_unserved_event(
                    connection, job, assigned=assignment.selected, stage="claim", now=now, reasons=pre_reasons
                ):
                    noted_unserved_pre = _format_unserved_reasons(pre_reasons)
                connection.commit()
            if noted_unserved_pre is not None:
                self.log(f"qa job {job.id}: unserved (assigned {assignment.selected}, {noted_unserved_pre})")
            return
        try:
            plan = self._plan(job)
        except Exception as exc:
            if not isinstance(exc, ValueError):
                with self.queue.connect() as connection:
                    spent = self._spent_recipients(connection, now)
                    selected_reason = self._pre_plan_ineligible_reason(
                        connection, job, assignment.selected, now, spent=spent
                    )
                if selected_reason is not None and selected_reason not in PERMANENT_UNSERVED_REASONS:
                    try:
                        self._storage(job)
                    except ValueError as storage_exc:
                        self._unplanned(job, storage_exc, now)
                        return
                    with self.queue.connect() as connection:
                        connection.execute("BEGIN IMMEDIATE")
                        _restart_wait(connection, job.id, now)
                        noted = _record_unserved_event(
                            connection, job, assigned=assignment.selected, stage="claim", now=now,
                            reasons={assignment.selected: selected_reason},
                        )
                        connection.commit()
                    if noted:
                        self.log(f"qa job {job.id}: unserved (assigned {assignment.selected}, {selected_reason})")
                    return
            self._unplanned(job, exc, now)
            return
        candidates = (assignment.selected,) if plan.qa.shootout else assignment.order
        noted_unserved: str | None = None
        moved_log: tuple[str, MoveReason] | None = None
        with self.queue.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            spent = self._spent_recipients(connection, now)
            reasons: dict[str, MoveReason] = {}
            chosen: str | None = None
            for candidate in candidates:
                ineligible = self._ineligible_reason(
                    connection, job, candidate, plan.qa, now, spent=spent, assignment=assignment
                )
                if ineligible is None:
                    chosen = candidate
                    break
                reasons[candidate] = ineligible
                if candidate == assignment.selected and ineligible == "paused" and self._pool_unavailable(
                    connection, candidate, plan.qa, now, repo, assignment
                ) == "forecast-full":
                    break
            if chosen is None:
                for candidate, reason in reasons.items():
                    if reason == "capacity":
                        waiting[candidate] += 1
                if any(reason not in PERMANENT_UNSERVED_REASONS for reason in reasons.values()):
                    _restart_wait(connection, job.id, now)
                if _record_unserved_event(
                    connection, job, assigned=assignment.selected, stage="claim", now=now, reasons=reasons
                ):
                    noted_unserved = _format_unserved_reasons(reasons)
            elif not self.place(connection, job.id, job.request.repo):
                _restart_wait(connection, job.id, now)
                if _record_unserved_event(
                    connection, job, assigned=assignment.selected, stage="claim", now=now, reason="placement"
                ):
                    noted_unserved = "placement"
            elif _take(connection, job.id, now) and plan.slices:
                _reserve(connection, job, plan, plan.slices[0], chosen, attempt=1, now=now)
                if chosen != assignment.selected:
                    move_reason = reasons[assignment.selected]
                    record_runner_moved(connection, plan.detail.run_id, chosen)
                    _record_runner_moved_event(
                        connection,
                        job,
                        assigned=assignment.selected,
                        from_runner=assignment.selected,
                        to_runner=chosen,
                        reason=move_reason,
                        stage="claim",
                        now=now,
                    )
                    moved_log = (chosen, move_reason)
            connection.commit()
        if moved_log is not None:
            self.log(f"qa job {job.id}: moved {assignment.selected} -> {moved_log[0]} ({moved_log[1]})")
        elif noted_unserved is not None:
            self.log(f"qa job {job.id}: unserved (assigned {assignment.selected}, {noted_unserved})")

    def _grant(self, job: Job, plan: RunPlan, waiting: Counter[str]) -> None:
        rows = self._lanes(plan.detail.run_id)
        if not any(row.agent_id for row in rows):
            return
        runner = rows[0].runner
        with self.queue.connect() as connection:
            if self._paused(connection, runner, plan.qa, self.queue.now(), plan.detail.assignment) is not None:
                return
        taken = {row.slice for row in rows}
        for item in plan.slices:
            if item.index in taken:
                continue
            with self.queue.connect() as connection:
                connection.execute("BEGIN IMMEDIATE")
                room = self.max_cloud_lanes - _open_count(connection, runner) - waiting[runner]
                if room > 0:
                    _reserve(connection, job, plan, item, runner, attempt=1, now=self.queue.now())
                connection.commit()
            if room <= 0:
                break

    def _advance(self, job: Job, waiting: Counter[str]) -> tuple[RunPlan, list[tuple[LaneRow, _Close | None]]] | None:
        detail = Detail.of(json.loads(job.request.detail or "{}"))
        # An earlier job's launch in this cycle can outlast this job's cancellation.
        job = replace(job, state=self._job_state(job.id))
        if job.state != "running" or self._run_cancelled(detail.run_id):
            self._cancel(job, detail)
            return
        plan = self._plan(job)
        # An adopted lane must be charged before another lane picks an account.
        for row in sorted(self._lanes(detail.run_id), key=lambda row: row.launch_called_at is None):
            if row.state == "launching" and self._launch(job, plan, row, waiting) == "requeued":
                return
        self._grant(job, plan, waiting)
        pending: list[tuple[LaneRow, _Close | None]] = []
        for row in self._lanes(detail.run_id):
            if row.state == "running":
                if (
                    _unconfirmed_timeout_stop(row.reason) is None
                    and _unconfirmed_checkout_stall_stop(row.reason) is None
                    and row.reason != "timeout-no-result-intake"
                ):
                    self._owe_activity(row)
                self._watch(plan, row, pending)
        if pending:
            return plan, pending
        self._settle_lanes(job, plan)

    def _settle_lanes(self, job: Job, plan: RunPlan) -> None:
        detail = plan.detail
        rows = self._lanes(detail.run_id)
        if any(row.state in OPEN for row in rows):
            return
        gapped = any(row.state in GAPS for row in newest(rows).values())
        if not gapped and len({row.slice for row in rows}) < len(plan.slices):
            return
        owed = () if gapped else owed_base_check(rows, detail.new)
        if owed:
            base_check = Slice(max(row.slice for row in rows) + 1, "base-check", owed)
            with self.queue.connect() as connection:
                connection.execute("BEGIN IMMEDIATE")
                _reserve(connection, job, plan, base_check, rows[-1].runner, attempt=1, now=self.queue.now())
                connection.commit()
            return
        self._finish(job, plan, rows)

    def _await_forecast(self, row: LaneRow) -> None:
        with self.queue.connect() as connection:
            connection.execute(
                "UPDATE qa_lanes SET reason = ?, launch_called_at = NULL WHERE lane_id = ? AND state = 'launching'",
                (FORECAST_WAIT, row.lane_id),
            )

    def _launch(
        self, job: Job, plan: RunPlan, row: LaneRow, waiting: Counter[str],
    ) -> Literal["launched", "gap", "requeued", "deferred"]:
        if plan.lane_drift:
            reason = LANE_DRIFT if row.launch_called_at is None else f"launch-unresolved:{LANE_DRIFT}"
            self._close(row, "gap", reason)
            return "gap"
        first = row.slice == 0 and row.attempt == 1 and row.kind != "base-check" and not any(
            other.agent_id for other in self._lanes(row.run_id)
        )
        runner = row.runner
        replayed = row.launch_called_at is not None
        recovered = replayed and runner != LOCAL_DOCKER_RUNNER
        may_have_sent = recovered and runner != GEMINI_TRIAL_RUNNER
        with self.queue.connect() as connection:
            if self._yields(connection, job.id, runner, plan.qa, self.queue.now(), plan.detail.assignment) is not None:
                return "deferred"
            # A prior launch may already have a remote receipt. Always let its runner reconcile.
            pool = None if replayed else self._pool_unavailable(
                connection, runner, plan.qa, self.queue.now(), job.request.repo, plan.detail.assignment,
            )
        if first and pool == "forecast-full":
            full = ForecastFull("every QA account's usage forecast is full")
            self._requeue(job, plan, runner, full, [], refusals={runner: _FORECAST_REFUSAL})
            return "requeued"
        if pool == "forecast-full":
            self._await_forecast(row)
            return "deferred"
        if first and pool == "signed-out":
            return "deferred"
        with self.queue.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            if row.reason == FORECAST_WAIT and (
                self.max_cloud_lanes - _open_count(connection, runner) <= waiting[runner]
            ):
                return "deferred"
            # Checked before launch intent is stored, so an interrupted check never looks like a submitted lane.
            prior = None if recovered else _unresolved_prior_launch(connection, job, plan.detail, self.queue.now())
            if not recovered and prior is None:
                row = replace(row, launch_called_at=self.queue.now(), reason=None)
                connection.execute(
                    "UPDATE qa_lanes SET launch_called_at = ?, reason = NULL WHERE lane_id = ?",
                    (row.launch_called_at, row.lane_id),
                )
            connection.commit()
        if prior is not None:
            self.log(f"qa lane {row.lane_no} of {row.run_id}: {UNRESOLVED_PRIOR} on {runner} (prior on {prior})")
            self._close(row, "gap", UNRESOLVED_PRIOR)
            return "gap"
        limited: list[str] = []
        launch_refusals: dict[str, _Refusal] = {}
        build_role: BuildRole = "adopt" if recovered else "launch"
        while True:
            if first:
                with self.queue.connect() as connection:
                    persistent_spent = self._spent_recipients(connection, self.queue.now())
                    unusable, refusal = self._pre_launch_unusable(
                        connection, job, plan, runner, self.queue.now(), spent=persistent_spent
                    )
                # A replayed launch may already have an agent; moving it off an unusable runner would orphan it.
                if may_have_sent:
                    unusable = None
                elif replayed and unusable in ("backoff", "circuit-open", "shared-account-limit"):
                    holds = self._may_hold_agent(row, runner)
                    if holds is None:
                        return "deferred"
                    if holds:
                        unusable = None
                if unusable is not None:
                    launch_refusals[runner] = refusal or _Refusal(unusable)
                    recipient = self.shares_usage_with.get(runner)
                    # A backoff from this account's usage refusal must requeue as UsageLimit so the job yields.
                    usage_backoff = unusable == "backoff" and recipient is not None and (
                        recipient in persistent_spent or self._usage_limited_until.get(recipient, 0.0) > self.queue.now()
                    )
                    if usage_backoff and runner not in limited:
                        limited.append(runner)
                    spent = persistent_spent | frozenset(self.shares_usage_with[name] for name in limited)
                    moved, skipped = self._move_to_next(job, plan, row, runner, unusable, spent)
                    if moved is None:
                        unusable_exc: Exception = (
                            UsageLimit("shared account limit")
                            if unusable == "shared-account-limit" or usage_backoff
                            else RunnerOutage(f"runner {unusable}")
                        )
                        self._requeue(
                            job, plan, runner, unusable_exc, limited,
                            refusals={**skipped, **launch_refusals}, spent=spent,
                        )
                        return "requeued"
                    self.log(f"qa lane {row.lane_no} of {row.run_id}: {runner} {unusable}; moving to {moved.runner}")
                    row = moved
                    runner = row.runner
                    build_role = "launch"
                    replayed = recovered = may_have_sent = False
                    continue
            try:
                with keeping_uncertain(may_have_sent):
                    lane, links, startup_omitted = self._lane(plan, row, runner)
                    adapter = self.runners[runner]
                self._attribute_build(row, build_role)
                launched = self._trial_launch(plan, row, lane) if self._is_trial(runner) else adapter.launch(lane)
            except _TrialRefused as exc:
                self._withdraw_build(row)
                code = exc.code
                self._trial_refused[job.id] = code
                self.log(f"qa lane {row.lane_no} of {row.run_id}: {runner} trial-refused ({code})")
                if not first:
                    self._close(replace(row, launch_called_at=None), "gap", f"trial-refused:{code}")
                    return "gap"
                launch_refusals[runner] = _Refusal("trial-refused")
                spent = frozenset(self.shares_usage_with[name] for name in limited)
                moved, skipped = self._move_to_next(job, plan, row, runner, "trial-refused", spent)
                if moved is None:
                    self._requeue(
                        job, plan, runner, LaunchFailed(code), limited,
                        refusals={**skipped, **launch_refusals}, spent=spent,
                    )
                    return "requeued"
                row = moved
                runner = row.runner
                build_role = "launch"
                replayed = recovered = may_have_sent = False
                continue
            except _TrialStopPending:
                return "deferred"
            except BriefTooLarge as exc:
                self._withdraw_build(row)
                self.log(
                    f"qa lane {row.lane_no} of {row.run_id} attempt {row.attempt}: "
                    f"brief refused before launch on {runner}: {exc}"
                )
                with self.queue.connect() as connection:
                    connection.execute("UPDATE qa_lanes SET launch_called_at = NULL WHERE lane_id = ?", (row.lane_id,))
                self._close(replace(row, launch_called_at=None), "gap", BRIEF_REFUSED)
                return "gap"
            except ForecastFull as exc:
                self._withdraw_build(row)
                if not first:
                    self._await_forecast(row)
                    return "deferred"
                self._requeue(
                    job, plan, runner, exc, limited, refusals={**launch_refusals, runner: _FORECAST_REFUSAL},
                    spent=frozenset(self.shares_usage_with[name] for name in limited),
                )
                return "requeued"
            except (RunnerOutage, UsageLimit) as exc:
                error = _launch_error_name(exc)
                unresolved = submission_uncertain(exc) and not self._is_trial(runner)
                if not first or unresolved:
                    outcome = "launch-unresolved" if unresolved else "launch-failed"
                    self.log(
                        f"qa lane {row.lane_no} of {row.run_id}: {outcome} on {runner}: "
                        f"{error}: {_safe_log_detail(exc)}"
                    )
                    self._progress(
                        row, Milestone.LAUNCH_CALLED, row.launch_called_at,
                        unresolved_cause=(
                            claude_unresolved_cause(exc) if unresolved and runner == CLAUDE_CLOUD_RUNNER else None
                        ),
                    )
                    self._close(row, "gap", f"{outcome}:{error}")
                    return "gap"
                now = self.queue.now()
                with self.queue.connect() as connection:
                    connection.execute("BEGIN IMMEDIATE")
                    _back_off(connection, runner, now + BACKOFF_SECONDS)
                    local_refusal = runner == CURSOR_CLOUD_RUNNER and isinstance(exc, LocalCursorRefusal)
                    if isinstance(exc, RunnerOutage) and not local_refusal:
                        _runner_failed(connection, job.request.repo, runner, error, now)
                    gate = _backoff_gate(connection, job.request.repo, runner, now) if plan.ordered_primary else None
                launch_reason: MoveReason = "launch-usage-limit" if isinstance(exc, UsageLimit) else "launch-outage"
                launch_refusals[runner] = _Refusal(launch_reason, gate)
                if isinstance(exc, UsageLimit) and runner in self.shares_usage_with:
                    limited.append(runner)
                    recipient = self.shares_usage_with[runner]
                    self._usage_limited_until[recipient] = max(
                        self._usage_limited_until.get(recipient, 0.0), now + BACKOFF_SECONDS
                    )
                spent = frozenset(self.shares_usage_with[name] for name in limited)
                moved, skipped = self._move_to_next(
                    job, plan, row, runner, launch_reason, spent, attributed=not submission_uncertain(exc)
                )
                if moved is None:
                    self._requeue(
                        job, plan, runner, exc, limited,
                        refusals={**skipped, **launch_refusals}, spent=spent,
                    )
                    return "requeued"
                self.log(
                    f"qa lane {row.lane_no} of {row.run_id}: {runner} {error} "
                    f"({_safe_log_detail(exc)}); moving to {moved.runner}"
                )
                row = moved
                runner = row.runner
                build_role = "launch"
                replayed = recovered = may_have_sent = False
                continue
            except Exception as exc:
                self.log(
                    f"qa lane {row.lane_no} of {row.run_id}: launch failed on {runner}: "
                    f"{type(exc).__name__}: {_safe_log_detail(exc)}"
                )
                self._progress(
                    row, Milestone.LAUNCH_CALLED, row.launch_called_at, launch_failure=launch_failure_class(exc),
                )
                self._close(
                    row, "gap", f"launch-failed:{type(exc).__name__}",
                    setup_failure=None if replayed else project_setup_failure(exc),
                )
                return "gap"
            break
        with self.queue.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            accepted_at = self.queue.now()
            updated = connection.execute(
                """
                UPDATE qa_lanes SET agent_id = ?, agent_url = ?, state = 'running', started_at = ?, pack_keys = ?,
                    activity_polls = ?
                WHERE lane_id = ? AND state = 'launching'
                """,
                (
                    launched.agent_id, launched.url, accepted_at, _keys(links),
                    0 if self._streams_activity(runner) else None, row.lane_id,
                ),
            ).rowcount
            if updated == 1 and launched.served_account is not None:
                _commit_usage(connection, row.lane_id, launched.served_account, job.request.repo, accepted_at)
            shortfall = _upload_window_shortfall(row, accepted_at) if updated == 1 else None
            if shortfall is not None:
                record_job_event(connection, row.job_id, "qa-upload-window-short", shortfall, accepted_at)
            connection.commit()
        if shortfall is not None:
            self.log(f"qa lane {row.lane_no} of {row.run_id}: {shortfall}")
        if updated == 1:
            row = replace(
                row, agent_id=launched.agent_id, agent_url=launched.url, state="running", started_at=accepted_at,
            )
            self._progress(row, Milestone.RUNNER_ACCEPTED, accepted_at, pool_member=launched.served_by)
            self._start_telemetry(plan, row)
            self._attach_follower(plan.repo, row, links)
            adopted = recovered if launched.adopted is None else launched.adopted
            if recovered and not adopted:
                self._attribute_build(row, "launch")
            startup = "unknown" if adopted else _startup_observation(runner, links, omitted_for_cap=startup_omitted)
            if not adopted and _checks_participating(plan, runner) and not _has_checks_link(links):
                self._progress(row, checks="not-offered")
            self._progress(row, startup_offer=startup)
            offer = "unknown" if adopted else _heartbeat_offer(runner, links)
            self._save_observation(row, lambda recorder, attempt: recorder.record_heartbeat_offer(attempt, offer))
            if startup == "omitted:argument-cap":
                self.log(
                    f"qa lane {row.lane_no} of {row.run_id} attempt {row.attempt}: startup receipts omitted by design "
                    "(argument-cap); startup milestones are not expected"
                )
        return "launched"

    def _pre_launch_unusable(
        self, connection: sqlite3.Connection, job: Job, plan: RunPlan, runner: str, now: float, *,
        spent: frozenset[str],
    ) -> tuple[MoveReason | None, _Refusal | None]:
        """A refusal an earlier launch recorded this cycle must stop later launches: every claimable job
        is reserved before any launches."""
        assignment = plan.detail.assignment
        if assignment is not None:
            if not self._configured(plan.qa, runner, assignment):
                return "unconfigured", None
            return self._pre_plan_ineligible_reason(connection, job, runner, now, spent=spent), None
        if (gate := _backoff_gate(connection, job.request.repo, runner, now)) is not None:
            repo = job.request.repo
            routing_reason: MoveReason = "circuit-open" if _circuit_open(connection, repo, runner) else "backoff"
            return routing_reason, _Refusal(_backoff_reason(connection, repo, runner, gate), gate)
        recipient = self.shares_usage_with.get(runner)
        if recipient is not None and (until := self._usage_limited_until.get(recipient, 0.0)) > now:
            return "shared-account-limit", _Refusal("shared-account-limit", RequeueGate(scope="account", until=until))
        return None, None

    def _may_hold_agent(self, row: LaneRow, runner: str) -> bool | None:
        """None when the trial's attempt records cannot be read yet."""
        if not self._is_trial(runner) or runner not in self.runners:
            return True
        try:
            return cast(GeminiTrialRunner, self.runners[runner]).attempt_id_for_lane(row.lane_id) is not None
        except Exception:
            return None

    def _is_trial(self, runner: str) -> bool:
        return self.trial is not None and runner == self.trial.runner

    def _configured(self, qa: QaConfig, runner: str, assignment: Assignment | None = None) -> bool:
        if assignment is not None and assignment.mixed and runner == assignment.selected:
            if assignment.mixed_lane is None:
                return False
        return (
            any(item.name == runner for item in qa.runners)
            or self._is_trial(runner)
            or (runner != GEMINI_TRIAL_RUNNER and _mixed_target(assignment, runner) is not None)
        )

    def _trial_launch(self, plan: RunPlan, row: LaneRow, lane: Lane) -> Launched:
        trial = self.trial
        assert trial is not None
        runner = self.runners[trial.runner]
        assignment = plan.detail.assignment
        if assignment is None or assignment.selected != trial.runner:
            raise _TrialRefused("not-selected")
        if assignment.model != trial.model:
            raise _TrialRefused("model-mismatch")
        if len(plan.slices) != 1 or row.slice != 0 or row.attempt != 1 or row.kind == "base-check":
            raise _TrialRefused("lane-shape")
        try:
            invocation = runner.invocation(lane)
        except (LaunchFailed, ValueError) as exc:
            raise _TrialRefused(_trial_failure(exc)) from exc
        if stop_profile(invocation)["digest"] != trial.profile:
            raise _TrialRefused("profile-unapproved")
        if (refusal := teardown_refusal(trial.proof, invocation)) is not None:
            raise _TrialRefused(refusal)
        try:
            return runner.launch(lane)
        except (LaunchFailed, ValueError) as exc:
            raise _TrialRefused(_trial_failure(exc)) from exc
        except Exception:
            try:
                agent_id = cast(GeminiTrialRunner, runner).attempt_id_for_lane(row.lane_id)
            except Exception:
                raise _TrialStopPending from None
            if agent_id is not None and not self._trial_stopped(row, agent_id):
                raise _TrialStopPending from None
            raise

    def _trial_stopped(self, row: LaneRow, agent_id: str) -> bool:
        with self.queue.connect() as connection:
            attempts, _, confirmed = _stop_history(connection, row.job_id, row.lane_id)
        try:
            self.runners[row.runner].stop(agent_id)
        except Exception as exc:
            self._record_stop_unconfirmed(row, exc, repo=self._plans[row.run_id].repo, attempts=attempts + 1)
            return False
        if attempts and not confirmed:
            with self.queue.connect() as connection:
                record_job_event(
                    connection, row.job_id, "qa-stop-confirmed", f"lane {row.lane_no} ({row.lane_id}): trial",
                    self.queue.now(),
                )
        return True

    def _reportable(self, row: LaneRow) -> bool:
        if row.runner != GEMINI_TRIAL_RUNNER:
            return True
        if not self._trial_stopped(row, row.agent_id):
            return False
        result = cast(GeminiTrialRunner, self.runners[row.runner]).collect_result(row.agent_id)
        if result.reported_model == NEON_LOW and not result.refusals:
            return True
        self._drop(row, "model-unverified", stop=False)
        return False

    def _lane_inputs(
        self, plan: RunPlan, row: LaneRow, runner: str, exploration: qa_exploration.Config | None
    ) -> tuple[tuple[Scenario, ...], EnvironmentManifest | None, qa_exploration.Offer | qa_exploration.Unavailable]:
        manifest = (
            self.environment_manifest(plan, row, runner)
            if self.environment_manifest is not None and not self._is_trial(runner) else None
        )
        if manifest is not None:
            manifest = scope_for_lane(
                manifest, lane=row.lane_id, run_id=row.run_id, runner=runner, origin="dispatched",
                env=self.environ, queue_db=self.queue.path,
            )
        scenarios = tuple(_scenario(plan.detail.live[item]) for item in row.scenarios)
        offer = qa_exploration.offer(
            exploration, scenarios, manifest, plan.qa, kind=row.kind, attempt=row.attempt
        )
        return scenarios, manifest, offer

    def _post_boot_eligible(
        self,
        plan: RunPlan,
        row: LaneRow,
        runner: str,
        config: qa_exploration.Config | None,
        scenarios: tuple[Scenario, ...],
    ) -> bool:
        return (
            self.environment_manifest is None
            and plan.qa.exploration is not None
            and post_boot_skip(
                config,
                scenarios,
                lane_id=row.lane_id,
                kind=row.kind,
                attempt=row.attempt,
                runner=runner,
                timeout_minutes=plan.qa.timeout_minutes,
                reset=plan.qa.fixtures_load,
            )
            is None
        )

    def _post_boot(
        self,
        plan: RunPlan,
        row: LaneRow,
        runner: str,
        config: qa_exploration.Config | None,
        scenarios: tuple[Scenario, ...],
    ) -> PostBoot | None:
        if not self._post_boot_eligible(plan, row, runner, config, scenarios):
            return None
        assert config is not None
        request = json.dumps({
            "kind": row.kind,
            "exploration": plan.detail.exploration,
            "live": [plan.detail.live[item] for item in row.scenarios],
        })
        return PostBoot(
            revision=plan.detail.head,
            run_id=row.run_id,
            lane_id=row.lane_id,
            lane_no=row.lane_no,
            attempt=row.attempt,
            runner=runner,
            deadline_epoch=self.queue.now() + plan.qa.timeout_minutes * 60,
            timeout_minutes=min(config.minutes, plan.qa.timeout_minutes - qa_exploration.HANDOVER_MARGIN_MINUTES),
            request=request,
        )

    def _brief_with_post_boot(
        self, facts: LaneFacts, runner: str, plan: RunPlan, row: LaneRow, exploration: qa_exploration.Config | None,
    ) -> str:
        # render_qa_brief accepts only QA_RUNNERS and gives every runner the same bytes.
        brief_runner = CLAUDE_CLOUD_RUNNER if self._is_trial(runner) else runner
        try:
            scope = self._post_boot(plan, row, runner, exploration, facts.scenarios)
            if scope is not None:
                return render_qa_brief(replace(facts, post_boot=scope), brief_runner)
        except Exception as exc:
            self.log(f"qa post-boot {row.run_id} lane {row.lane_no}: dropped: {type(exc).__name__}")
        return render_qa_brief(facts, brief_runner)

    def _lane_brief(
        self, facts: LaneFacts, runner: str, plan: RunPlan, row: LaneRow, exploration: qa_exploration.Config | None,
        offer: qa_exploration.Offer | qa_exploration.Unavailable,
    ) -> str:
        brief = self._brief_with_post_boot(facts, runner, plan, row, exploration)
        if isinstance(offer, qa_exploration.Offer):
            brief = qa_exploration.with_exploration(
                brief, qa_exploration.brief_section(offer, plan.qa.timeout_minutes)
            )
        return brief

    def _lane(self, plan: RunPlan, row: LaneRow, runner: str) -> tuple[Lane, LaneLinks, bool]:
        exploration = qa_exploration.config(plan.detail.exploration)
        scenarios, manifest, offer = self._lane_inputs(plan, row, runner, exploration)
        include_checks = _checks_participating(plan, runner)
        env = self._environ()
        cloud = runner in (CLAUDE_CLOUD_RUNNER, CURSOR_CLOUD_RUNNER)
        where = f"qa lane {row.lane_no} of {row.run_id} attempt {row.attempt}"

        def mint(include_telemetry: bool) -> LaneLinks:
            return links_for_lane(
                row.run_id, row.lane_no, pack_ids(scenarios), plan.qa.timeout_minutes * 60,
                storage=self.storage(plan.repo), repo=plan.repo,
                scenario_ids=() if runner == LOCAL_DOCKER_RUNNER else [s.id for s in scenarios],
                include_startup=runner != LOCAL_DOCKER_RUNNER,
                include_checks=include_checks,
                attempt=row.attempt if cloud else None,
                include_heartbeat=runner == CLAUDE_CLOUD_RUNNER,
                include_telemetry=include_telemetry,
            )

        if cloud and telemetry.enabled(env):
            try:
                links = mint(True)
            except Exception as exc:
                self.log(f"{where}: telemetry link not signed ({type(exc).__name__})")
                links = mint(False)
        else:
            links = mint(False)
        facts = LaneFacts(
            repo=plan.repo,
            pr=plan.detail.pr,
            run_id=row.run_id,
            commit=plan.detail.head,
            base_commit=plan.base_commit,
            lane=row.lane_no,
            kind=row.kind,
            scenarios=scenarios,
            lane_config=plan.qa.lane,
            verify=plan.qa.verify,
            evidence=plan.qa.evidence,
            links=links,
            design_refs=plan.detail.design_refs,
            environment_manifest=manifest.lane_view() if manifest is not None else None,
            knowledge=plan.detail.knowledge,
            lane_policy=plan.lane_pin.record if plan.lane_pin is not None else None,
            attempt=row.attempt,
            lane_id=row.lane_id,
            telemetry_counters_only=not telemetry.text_enabled(env),
        )
        assignment = plan.detail.assignment
        params: tuple[tuple[str, str], ...] = ()
        mixed = _mixed_target(assignment, runner)
        if mixed is not None:
            environment, model, params = mixed
        elif self.trial is not None and runner == self.trial.runner:
            environment, model = runner, self.trial.model
        else:
            config = next(item for item in plan.qa.runners if item.name == runner)
            environment, model = config.environment, config.model
        try:
            brief = self._lane_brief(facts, runner, plan, row, exploration, offer)
        except Exception as exc:
            if links.telemetry is None:
                raise
            self.log(f"{where}: brief without telemetry ({type(exc).__name__})")
            links = replace(links, telemetry=None)
            facts = replace(facts, links=links)
            brief = self._lane_brief(facts, runner, plan, row, exploration, offer)
        startup_omitted = False
        if runner == CLAUDE_CLOUD_RUNNER:
            without_telemetry = replace(links, telemetry=None)
            without_checks = replace(
                without_telemetry, startup=tuple(s for s in links.startup if s.phase != CHECKS_PHASE)
            )
            for smaller in (
                *((without_telemetry,) if links.telemetry else ()),
                *((without_checks,) if include_checks else ()),
                replace(without_checks, heartbeat=None),
                replace(without_checks, heartbeat=None, startup=()),
            ):
                try:
                    check_brief(brief)
                    break
                except BriefTooLarge:
                    if links.startup and not smaller.startup:
                        startup_omitted = True
                    links = smaller
                    facts = replace(facts, links=links)
                    brief = self._lane_brief(facts, runner, plan, row, exploration, offer)
        smaller_brief = None
        if runner == CURSOR_CLOUD_RUNNER and links.telemetry is not None:
            smaller_brief = self._lane_brief(
                replace(facts, links=replace(links, telemetry=None)), runner, plan, row, exploration, offer
            )
        # Personal Cursor tests commits[0], so a base comparison must name the base there.
        tested = row.commit if runner == CURSOR_CLOUD_RUNNER else facts.commit
        return Lane(
            lane_id=row.lane_id,
            brief=brief,
            repo=facts.repo,
            base_ref=plan.factory.base_branch,
            environment_name=environment,
            model=model,
            commits=tuple(dict.fromkeys(sha for sha in (tested, facts.base_commit) if sha)),
            model_params=params,
            smaller_brief=smaller_brief,
        ), links, startup_omitted

    def _watch(self, plan: RunPlan, row: LaneRow, pending: list[tuple[LaneRow, _Close | None]]) -> None:
        if row.lane_id not in self._build_observed:
            self._build_observed.add(row.lane_id)
            self._attribute_build(row, "observe")
        trigger = row.reason
        if trigger != "ended-final-intake":
            unconfirmed = _unconfirmed_timeout_stop(trigger)
            stall_stop = _unconfirmed_checkout_stall_stop(trigger)
            if stall_stop is not None:
                self._watch_checkout_stall_stop(plan, row, stall_stop, pending, first=False)
                return
            if unconfirmed is not None or trigger in FINAL_INTAKE or self.queue.now() >= _deadline(plan, row):
                self._watch_timeout(plan, row, unconfirmed, pending)
                return
        try:
            if trigger not in FINAL_INTAKE:
                try:
                    found = self._intake(plan, row)
                except StorageError:
                    if self._ended(row) and self._release(row):
                        self._mark_final_intake(row, "ended-final-intake")
                    raise
                if self._settle_intake(plan, row, found, release=True):
                    return
                if not self._ended(row):
                    if self._check_checkout_stall(plan, row, pending):
                        return
                    self._poll_telemetry(plan, row)
                    return
                if not self._release(row):
                    return
                trigger = "ended-final-intake"
                self._mark_final_intake(row, trigger)

            found = self._intake(plan, row, deadline=self.queue.now() >= _deadline(plan, row))
            if self._settle_intake(plan, row, found, release=False):
                return
            result = found.result if isinstance(found, PendingBundle) else None
            observed = result is not None or verdict_checkpoint(
                row.run_id, row.lane_no, row.commit, storage=self.storage(plan.repo), repo=plan.repo,
                deadline=_deadline(plan, row),
            )
            if observed and result is None:
                self._progress(row, Milestone.CHECKPOINT)
            if not observed:
                self._read_heartbeat(row, plan.repo)
            if not observed and self._observes_final_checkpoint(row.runner) and self._streams_activity(row.runner):
                pending.append((row, ("gap", "ended-without-result")))
                return
            self._close(row, "gap", "handover-ended" if observed else "ended-without-result", result=result)
        except StorageError as exc:
            self.log(f"qa lane {row.lane_no} of {row.run_id}: StorageError: {exc}")
        except EvidenceRefused as exc:
            self.log(f"qa lane {row.lane_no} of {row.run_id}: evidence refused: {exc}")
            self._drop(row, "evidence-refused", stop=trigger not in FINAL_INTAKE)

    def _stop_at_timeout(self, row: LaneRow, previous: str | None) -> bool:
        repo = self._plans[row.run_id].repo
        if previous is not None:
            return self._retry_timeout_stop(repo, row, previous)
        self._finish_telemetry(row)
        self._mark_timeout_stop_unconfirmed(row, "unread")
        self._note_provider_state(row)
        before = self._read_stop_reply(row)
        try:
            self.runners[row.runner].stop(row.agent_id)
        except Exception as exc:
            self._record_stop_reply(row, before, self._read_stop_reply(row))
            self._record_stop_unconfirmed(row, exc, repo=repo, attempts=1)
            return False
        self._record_stop_reply(row, before, self._read_stop_reply(row))
        return True

    def _pending_checks(self, recorder: ProgressRecorder, row: LaneRow) -> LaneProgress | None:
        try:
            progress = recorder.load(Attempt(row.lane_id, row.run_id, row.attempt, row.runner))
        except Exception as exc:
            self._note_progress_error(row, exc)
            return None
        if progress.checks in ("recorded", "not-offered") or progress.startup_offer in (
            "omitted:argument-cap", "not-offered",
        ):
            return None
        return progress

    def _checks_read(
        self, row: LaneRow, repo: str,
    ) -> tuple[ProgressRecorder, Callable[[], tuple[ChecksState, CheckoutChecks | None]]] | None:
        plan = self._plans.get(row.run_id)
        recorder, storage = self.progress, self.storage
        if plan is None or not _checks_participating(plan, row.runner):
            return None
        if storage is None or not isinstance(recorder, ProgressRecorder):
            return None
        with self._progress_lock:
            if self._pending_checks(recorder, row) is None:
                return None
        return recorder, lambda: _fetch_checks(storage, repo, row, plan.qa.lane.prerequisites)

    def _read_checks(self, row: LaneRow, repo: str) -> None:
        read = self._checks_read(row, repo)
        if read is None:
            return
        recorder, fetch = read
        with self._closing_lock:
            if self._closed_at(row) is not None:
                return
        state, receipt = fetch()
        with self._closing_lock:
            if self._closed_at(row) is None:
                self._save_checks(recorder, row, state, receipt)

    def _start_final_checks(self, row: LaneRow, repo: str, deadline: float) -> Callable[[], None] | None:
        read = self._checks_read(row, repo)
        if read is None:
            return None
        recorder, fetch = read
        future: Future[tuple[ChecksState, CheckoutChecks | None]] = Future()

        def finish() -> None:
            result = fetch()
            future.set_result(result if time.monotonic() <= deadline else ("unavailable", None))

        try:
            threading.Thread(target=finish, daemon=True).start()
        except RuntimeError:
            future.set_result(("unavailable", None))

        def save() -> None:
            try:
                state, receipt = future.result(timeout=max(0.0, deadline - time.monotonic()))
            except TimeoutError:
                state, receipt = "unavailable", None
            self._save_checks(recorder, row, state, receipt)

        return save

    def _save_checks(
        self, recorder: ProgressRecorder, row: LaneRow, state: ChecksState, receipt: CheckoutChecks | None,
    ) -> None:
        with self._progress_lock:
            current = self._pending_checks(recorder, row)
            if current is None or current.checks == state:
                return
            if current.checks == "malformed" and state != "recorded":
                return
            if state == "absent" and current.startup_offer != "requested":
                return
            self._progress_locked(recorder, row, checks=state, checks_receipt=receipt)

    def _read_heartbeat(self, row: LaneRow, repo: str, *, streaming: bool = False) -> None:
        if row.runner != CLAUDE_CLOUD_RUNNER:
            return
        if not streaming and _in_final_intake(row.reason) and self._final_cutoff(row, self.queue.now()) is not None:
            return
        key = f"{lane_prefix(repo, row.run_id, row.lane_no)}{HEARTBEAT_DIR}attempt-{row.attempt}.txt"
        heartbeat = None
        try:
            data = _fetch(self.storage(repo), key, HEARTBEAT_CAP)
        except Exception:
            outcome: HeartbeatRead = "read-failed"
        else:
            heartbeat = parse_heartbeat(data, run_id=row.run_id, lane=row.lane_no, attempt=row.attempt)
            outcome = "absent" if data is None else "rejected" if heartbeat is None else "valid"
        with self._closing_lock if streaming else nullcontext():
            if streaming and self._closed_at(row) is not None:
                return
            self._save_heartbeat_read(row, outcome, heartbeat)

    def _save_heartbeat_read(
        self, row: LaneRow, outcome: HeartbeatRead, heartbeat: Heartbeat | None,
    ) -> None:
        recorder = self.progress
        if row.runner == LOCAL_DOCKER_RUNNER or recorder is None or isinstance(recorder, _ProgressDefault):
            return
        attempt = Attempt(row.lane_id, row.run_id, row.attempt, row.runner)
        key = (row.lane_id, row.attempt)
        with self._progress_lock:
            now = self.queue.now()
            if heartbeat is not None:
                if self._progress_locked(recorder, row, heartbeat=heartbeat) is None:
                    self._incomplete_heartbeat_progress.add(key)
                else:
                    self._incomplete_heartbeat_progress.discard(key)
            if self._progress_only() and isinstance(recorder, ProgressRecorder):
                try:
                    self._record_heartbeat_read(recorder, attempt, now, outcome)
                except Exception as exc:
                    self._note_progress_error(row, exc)

    def _record_heartbeat_read(
        self, recorder: ProgressRecorder, attempt: Attempt, now: float, outcome: HeartbeatRead,
    ) -> None:
        recorder.record_heartbeat_read(attempt, now, outcome)
        read: ReadTally | Literal["poll-missed"] = (
            _HEALTHY_HEARTBEAT_READ if outcome in ("valid", "absent") else POLL_MISSED
        )
        key = (attempt.lane_id, attempt.attempt)
        previous = self._heartbeat_reads.get(key)
        self._heartbeat_reads[key] = fold_read(
            ObservationRecord(attempt) if previous is None else previous, now, read,
        )

    def _clear_checkout_stall_state(self, row: LaneRow) -> None:
        key = (row.lane_id, row.attempt)
        with self._progress_lock:
            self._heartbeat_reads.pop(key, None)
            self._incomplete_heartbeat_progress.discard(key)
            self._incomplete_milestone_progress.pop(key, None)
        self._stall_shadow_state.pop(key, None)

    def _stall_policy_enabled(self, env_name: str, plan: RunPlan, row: LaneRow) -> bool:
        raw = self._environ().get(env_name)
        if not raw or row.runner != CHECKOUT_STALL_POLICY.runner or not self._progress_only():
            return False
        projects = {item.strip().lower() for item in raw.split(",") if item.strip()}
        return plan.repo.lower() in projects

    def _stall_shadowed(self, plan: RunPlan, row: LaneRow) -> bool:
        return self._stall_policy_enabled(CHECKOUT_STALL_SHADOW_ENV, plan, row)

    def _stall_enforced(self, plan: RunPlan, row: LaneRow) -> bool:
        return self._stall_policy_enabled(CHECKOUT_STALL_ENFORCE_ENV, plan, row)

    def _checkout_stall_input(self, plan: RunPlan, row: LaneRow) -> qa_checkout_stall.StallInput | None:
        recorder = self.progress
        if not isinstance(recorder, ProgressRecorder):
            return None
        attempt = Attempt(row.lane_id, row.run_id, row.attempt, row.runner)
        key = (row.lane_id, row.attempt)
        with self._progress_lock:
            if key in self._incomplete_heartbeat_progress or key in self._incomplete_milestone_progress:
                return None
            try:
                record = recorder.load_observation(attempt, strict=True)
                heartbeat = recorder.load_heartbeat(attempt)
            except Exception as exc:
                self._note_progress_error(row, exc)
                return None
            heartbeat_record = self._heartbeat_reads.get(key)
            progress = self._progress_locked(recorder, row)
            cutoff = self.queue.now()
        if progress is None:
            return None
        try:
            with self.queue.connect() as connection:
                latest_row = connection.execute(
                    "SELECT MAX(attempt) FROM qa_lanes WHERE run_id = ? AND lane_no = ?",
                    (row.run_id, row.lane_no),
                ).fetchone()
        except sqlite3.Error as exc:
            self.log(
                f"qa lane {row.lane_no} of {row.run_id}: {CHECKOUT_STALL_EVENT} input unread: {type(exc).__name__}"
            )
            return None
        latest_attempt = None if latest_row is None else latest_row[0]
        if latest_attempt is None:
            return None
        return qa_checkout_stall.StallInput(
            project=plan.repo,
            progress=progress,
            record=record,
            heartbeat=heartbeat,
            startup=progress.startup_offer,
            latest_attempt=int(latest_attempt),
            lane_active=row.state in OPEN,
            cutoff=cutoff,
            heartbeat_record=heartbeat_record,
        )

    def _record_checkout_stall_event(
        self, row: LaneRow, decision_kind: str, reason: str, observed: float | None, cutoff: float,
    ) -> None:
        pair = (decision_kind, reason)
        key = (row.lane_id, row.attempt)
        if key in self._stall_shadow_state and self._stall_shadow_state[key] == pair:
            return
        try:
            with self.queue.connect() as connection:
                if key not in self._stall_shadow_state:
                    self._stall_shadow_state[key] = _last_checkout_stall_shadow(
                        connection, row.job_id, row.lane_id, row.attempt,
                    )
                    if self._stall_shadow_state[key] == pair:
                        return
                observed_text = "unknown" if observed is None else f"{int(observed)}s"
                detail = (
                    f"lane {row.lane_no} ({row.lane_id}) attempt {row.attempt}: "
                    f"{decision_kind}:{reason} observed={observed_text}"
                )
                record_job_event(connection, row.job_id, CHECKOUT_STALL_EVENT, detail, cutoff)
            self._stall_shadow_state[key] = pair
            self.log(detail)
        except sqlite3.Error as exc:
            self.log(
                f"qa lane {row.lane_no} of {row.run_id}: {CHECKOUT_STALL_EVENT} not recorded: {type(exc).__name__}"
            )

    def _evaluate_and_record_checkout_stall(
        self, plan: RunPlan, row: LaneRow,
    ) -> qa_checkout_stall.StallDecision | None:
        item = self._checkout_stall_input(plan, row)
        if item is None:
            return None
        decision = qa_checkout_stall.evaluate(item, CHECKOUT_STALL_POLICY)
        self._record_checkout_stall_event(row, decision.decision, decision.reason, decision.observed, item.cutoff)
        return decision

    def _check_checkout_stall(
        self, plan: RunPlan, row: LaneRow, pending: list[tuple[LaneRow, _Close | None]],
    ) -> bool:
        enforced = self._stall_enforced(plan, row)
        if not enforced and not self._stall_shadowed(plan, row):
            return False
        item = self._checkout_stall_input(plan, row)
        if item is None:
            return False
        decision = qa_checkout_stall.evaluate(item, CHECKOUT_STALL_POLICY)
        if not enforced or decision.decision != "candidate":
            self._record_checkout_stall_event(row, decision.decision, decision.reason, decision.observed, item.cutoff)
            return False
        outcome = self._probe_checkout_stall(plan, row, item, decision)
        if outcome == "settled":
            return True
        if isinstance(outcome, tuple):
            _, refreshed = outcome
            observed_s = str(0 if refreshed.observed is None else int(refreshed.observed))
            self._watch_checkout_stall_stop(plan, row, observed_s, pending, first=True)
            return True
        return False

    def _probe_checkout_stall(
        self,
        plan: RunPlan,
        row: LaneRow,
        item: qa_checkout_stall.StallInput,
        decision: qa_checkout_stall.StallDecision,
    ) -> Literal["suppressed", "inconclusive", "settled"] | tuple[Literal["candidate"], qa_checkout_stall.StallDecision]:
        if self.head is None:
            return "inconclusive"
        try:
            current = self.head(plan.repo, plan.detail.pr)
        except Exception as exc:
            self.log(
                f"qa lane {row.lane_no} of {row.run_id}: checkout-stall head check failed: {type(exc).__name__}"
            )
            return "inconclusive"
        if not isinstance(current, str) or not current:
            return "inconclusive"
        if current != plan.detail.head:
            self._record_checkout_stall_event(row, "suppressed", "head-changed", decision.observed, item.cutoff)
            return "suppressed"

        if not self._poll_progress(row, plan.repo):
            self._evaluate_and_record_checkout_stall(plan, row)
            return "inconclusive"

        self._read_heartbeat(row, plan.repo)

        try:
            if verdict_checkpoint(
                row.run_id, row.lane_no, row.commit, storage=self.storage(plan.repo), repo=plan.repo,
                deadline=_deadline(plan, row),
            ):
                self._progress(row, Milestone.CHECKPOINT)
                self._evaluate_and_record_checkout_stall(plan, row)
                return "suppressed"
        except (StorageError, EvidenceRefused) as exc:
            self.log(
                f"qa lane {row.lane_no} of {row.run_id}: checkout-stall checkpoint probe inconclusive: "
                f"{type(exc).__name__}: {exc}"
            )
            return "inconclusive"

        try:
            found = self._intake(plan, row)
        except (StorageError, EvidenceRefused) as exc:
            self.log(
                f"qa lane {row.lane_no} of {row.run_id}: checkout-stall intake probe inconclusive: "
                f"{type(exc).__name__}: {exc}"
            )
            return "inconclusive"
        if found is not None:
            if self._settle_intake(plan, row, found, release=True):
                return "settled"
            self._evaluate_and_record_checkout_stall(plan, row)
            return "suppressed"

        if self.queue.now() >= _deadline(plan, row):
            return "inconclusive"
        refreshed = self._evaluate_and_record_checkout_stall(plan, row)
        if refreshed is None:
            return "inconclusive"
        if refreshed.decision == "candidate":
            return ("candidate", refreshed)
        return "inconclusive" if refreshed.decision == "abstain" else "suppressed"

    def _stop_for_checkout_stall(self, row: LaneRow, observed_s: str) -> bool:
        repo = self._plans[row.run_id].repo
        self._finish_telemetry(row)
        self._mark_checkout_stall_stop_unconfirmed(row, observed_s)
        self._note_provider_state(row)
        before = self._read_stop_reply(row)
        try:
            self.runners[row.runner].stop(row.agent_id)
        except Exception as exc:
            self._record_stop_reply(row, before, self._read_stop_reply(row))
            self._record_stop_unconfirmed(row, exc, repo=repo, attempts=1)
            return False
        self._record_stop_reply(row, before, self._read_stop_reply(row))
        if not self._has_confirmed_stop_reply(row):
            self._record_stop_unconfirmed(row, RuntimeError("stop-reply-unconfirmed"), repo=repo, attempts=1)
            return False
        detail = f"lane {row.lane_no} ({row.lane_id}): checkout-stall"
        with self.queue.connect() as connection:
            record_job_event(connection, row.job_id, "qa-stop-confirmed", detail, self.queue.now())
        return True

    def _mark_checkout_stall_stop_unconfirmed(self, row: LaneRow, observed_s: str) -> None:
        with self.queue.connect() as connection:
            connection.execute(
                "UPDATE qa_lanes SET reason = ? WHERE lane_id = ? AND state = 'running'",
                (f"{CHECKOUT_STALL_STOP_UNCONFIRMED_PREFIX}{observed_s}", row.lane_id),
            )

    def _watch_checkout_stall_stop(
        self,
        plan: RunPlan,
        row: LaneRow,
        observed_s: str,
        pending: list[tuple[LaneRow, _Close | None]],
        *,
        first: bool,
    ) -> None:
        observed_s, _, at_deadline = observed_s.partition(":")
        stopped = (
            self._stop_for_checkout_stall(row, observed_s)
            if first
            else self._retry_timeout_stop(plan.repo, row, "checkout-stall")
        )
        if not stopped:
            if not at_deadline and self.queue.now() >= _deadline(plan, row):
                self._keep_checkout_stall_deadline_evidence(plan, row, observed_s)
            return
        if at_deadline:
            self._reconcile_timeout(plan, row, at_deadline, row.result)
            return
        row = replace(row, reason=f"{CHECKOUT_STALL_STOP_UNCONFIRMED_PREFIX}{observed_s}")
        observed, partial = self._observe_deadline(plan, row)
        if observed == "no-result":
            observed = self._observe_deadline_checkpoint(plan, row)
        if observed in ("no-result", "empty"):
            self._read_heartbeat(row, plan.repo)
        if observed in ("unread", "no-result"):
            return
        if observed == "empty" or observed.partition(":")[0] == "refused":
            close: _Close = ("gap", f"checkout-stall:checkout-without-boot observed={observed_s}s")
            if observed == "empty" and self.queue.now() >= _deadline(plan, row):
                close = ("timed-out", "no-result-in-time")
            if self._observes_final_checkpoint(row.runner) and self._streams_activity(row.runner):
                pending.append((row, close))
                return
            self._close(row, *close)
            return
        self._reconcile_timeout(plan, row, observed, partial)

    def _keep_checkout_stall_deadline_evidence(self, plan: RunPlan, row: LaneRow, observed_s: str) -> None:
        observed, partial = self._observe_deadline(plan, row)
        if observed == "no-result":
            observed = self._observe_deadline_checkpoint(plan, row)
        if observed not in ("bundle", "handover"):
            return
        with self.queue.connect() as connection:
            connection.execute(
                "UPDATE qa_lanes SET reason = ?, result = ? WHERE lane_id = ? AND state = 'running'",
                (
                    f"{CHECKOUT_STALL_STOP_UNCONFIRMED_PREFIX}{observed_s}:{observed}",
                    None if partial is None else json.dumps(partial, sort_keys=True),
                    row.lane_id,
                ),
            )

    def _note_provider_state(self, row: LaneRow) -> None:
        if row.runner == LOCAL_DOCKER_RUNNER:
            return
        reading = self._read_provider_state(row)
        if reading is not None:
            self._progress(row, provider=reading)
        seen = "unknown" if reading is None else f"{reading.state} at {_utc(reading.observed_at)}"
        self.log(
            f"qa lane {row.lane_no} of {row.run_id} attempt {row.attempt}: last provider state before timeout: {seen}"
        )

    def _read_provider_state(self, row: LaneRow) -> ProviderState | None:
        reader = getattr(self.runners.get(row.runner), "provider_state", None)
        if not callable(reader) or not row.agent_id:
            return None
        try:
            raw = reader(row.agent_id)
        except Exception as exc:
            self.log(f"qa lane {row.lane_no} of {row.run_id}: provider state unread: {type(exc).__name__}")
            return None
        if not isinstance(raw, tuple) or len(raw) != 2:
            return None
        reading = provider_state(*raw)
        if reading is None or reading.observed_at > self.queue.now():
            return None
        return reading

    def _retry_timeout_stop(self, repo: str, row: LaneRow, observed: str) -> bool:
        now = self.queue.now()
        if now < self._stop_retry_at.get(row.lane_id, 0):
            return False
        with self.queue.connect() as connection:
            attempts, last, confirmed = _stop_history(connection, row.job_id, row.lane_id)
        self._stop_retry_at.pop(row.lane_id, None)
        if confirmed:
            return True
        if attempts >= STOP_RETRY_BUDGET and now < last + BACKOFF_SECONDS:
            self._stop_retry_at[row.lane_id] = last + BACKOFF_SECONDS
            return False
        before = self._read_stop_reply(row)
        try:
            self.runners[row.runner].stop(row.agent_id)
        except Exception as exc:
            self._record_stop_reply(row, before, self._read_stop_reply(row))
            self._record_stop_unconfirmed(row, exc, repo=repo, attempts=attempts + 1)
            return False
        self._record_stop_reply(row, before, self._read_stop_reply(row))
        if _unconfirmed_checkout_stall_stop(row.reason) is not None and not self._has_confirmed_stop_reply(row):
            self._record_stop_unconfirmed(
                row, RuntimeError("stop-reply-unconfirmed"), repo=repo, attempts=attempts + 1,
            )
            return False
        detail = f"lane {row.lane_no} ({row.lane_id}): {observed}"
        with self.queue.connect() as connection:
            now = self.queue.now()
            record_job_event(connection, row.job_id, "qa-stop-confirmed", detail, now)
            if attempts >= STOP_RETRY_BUDGET:
                _sync_runner_attention(connection, repo, row.runner, now)
        return True

    def _watch_timeout(
        self, plan: RunPlan, row: LaneRow, previous: str | None, pending: list[tuple[LaneRow, _Close | None]]
    ) -> None:
        stopped = row.reason in FINAL_INTAKE or self._stop_at_timeout(row, previous)
        if previous is not None and previous not in ("unread", "no-result"):
            if stopped:
                self._reconcile_timeout(plan, row, previous, row.result)
            return

        if stopped and row.reason != "timeout-no-result-intake":
            self._mark_final_intake(row, "timeout-no-result-intake")
        observed, partial = self._observe_deadline(plan, row)
        if observed == "no-result":
            observed = self._observe_deadline_checkpoint(plan, row)
        if observed in ("no-result", "empty"):
            self._read_heartbeat(row, plan.repo)

        if not stopped:
            self._mark_timeout_stop_unconfirmed(row, observed, result=partial)
        elif observed in ("unread", "no-result"):
            return
        if observed == "empty" and self._observes_final_checkpoint(row.runner):
            if self._streams_activity(row.runner):
                pending.append((row, ("timed-out", "no-result-in-time") if stopped else None))
                return
            self._progress(row, unavailable=True)
        if stopped:
            self._reconcile_timeout(plan, row, observed, partial)

    def _observe_deadline(self, plan: RunPlan, row: LaneRow) -> tuple[str, dict | None]:
        try:
            found = self._intake(plan, row, deadline=True)
        except StorageError as exc:
            self.log(f"qa lane {row.lane_no} of {row.run_id}: StorageError: {exc}")
            return "unread", None
        except EvidenceRefused as exc:
            self.log(f"qa lane {row.lane_no} of {row.run_id}: evidence refused: {exc}")
            return "refused", None
        if found is not None:
            is_pending = isinstance(found, PendingBundle)
            result = found.result if is_pending else found
            if not is_pending:
                with self.queue.connect() as connection:
                    record_evidence_dir(
                        connection, row.run_id, run_dir(plan.evidence_root, plan.repo, plan.ticket, row.run_id)
                    )
            reason = plan.rejection(row, result)
            if is_pending or reason is not None:
                self._progress(row, Milestone.CHECKPOINT)
            if reason is not None:
                return f"refused:{reason}", None
            if is_pending:
                return "handover", result
            self._progress(row, Milestone.BUNDLE)
            return "bundle", None
        return "no-result", None

    def _observe_deadline_checkpoint(self, plan: RunPlan, row: LaneRow) -> str:
        try:
            if verdict_checkpoint(
                row.run_id, row.lane_no, row.commit, storage=self.storage(plan.repo), repo=plan.repo,
                deadline=_deadline(plan, row),
            ):
                self._progress(row, Milestone.CHECKPOINT)
                return "handover"
            return "empty"
        except StorageError as exc:
            self.log(f"qa lane {row.lane_no} of {row.run_id}: StorageError: {exc}")
            return "no-result"
        except EvidenceRefused as exc:
            self.log(f"qa lane {row.lane_no} of {row.run_id}: evidence refused: {exc}")
            return "refused"

    def _reconcile_timeout(self, plan: RunPlan, row: LaneRow, observed: str, partial: dict | None) -> None:
        kind, _, detail = observed.partition(":")
        if kind == "bundle":
            folder = lane_dir(plan.evidence_root, plan.repo, plan.ticket, row.run_id, row.lane_no)
            result = stored(folder)
            manifest = json.loads((folder / MANIFEST_NAME).read_bytes())
            if self._reportable(row):
                self._close(row, "reported", None, result=visual_claims(result, plan.detail, manifest))
        elif kind == "handover":
            self._close(row, "timed-out", "handover-timeout", result=partial)
        elif kind == "refused":
            self._drop(row, detail or "evidence-refused", stop=False)
        else:
            self._close(row, "timed-out", "no-result-in-time")

    def _record_stop_unconfirmed(self, row: LaneRow, exc: Exception, *, repo: str, attempts: int) -> None:
        detail = f"lane {row.lane_no} ({row.lane_id}): {type(exc).__name__}"
        self.log(
            f"qa lane {row.lane_no} of {row.run_id}: stop unconfirmed: "
            f"{type(exc).__name__}: {_safe_log_detail(exc)}"
        )
        with self.queue.connect() as connection:
            now = self.queue.now()
            record_job_event(connection, row.job_id, "qa-stop-unconfirmed", detail, now)
            if attempts >= STOP_RETRY_BUDGET:
                _sync_runner_attention(connection, repo, row.runner, now)

    def _mark_timeout_stop_unconfirmed(
        self, row: LaneRow, observed: str, *, result: dict | None = None
    ) -> None:
        with self.queue.connect() as connection:
            connection.execute(
                "UPDATE qa_lanes SET reason = ?, result = CASE WHEN ? THEN result ELSE ? END "
                "WHERE lane_id = ? AND state = 'running'",
                (
                    f"{TIMEOUT_STOP_UNCONFIRMED_PREFIX}{observed}",
                    observed == "unread",
                    None if result is None else json.dumps(result, sort_keys=True),
                    row.lane_id,
                ),
            )

    def _progress_only(self) -> bool:
        env = self._environ()
        root = env.get("ORCH_QA_PROGRESS_ROOT")
        return bool(root) and root == env.get(telemetry.REPLAY_ROOT_ENV)

    def _streams_activity(self, runner: str) -> bool:
        if self._progress_only():
            return self._gets_checkpoints(runner)
        return bool(self.environ.get(telemetry.REPLAY_ROOT_ENV)) and (
            hasattr(self.runners.get(runner), "activity") or self._gets_checkpoints(runner)
        )

    def _gets_checkpoints(self, runner: str) -> bool:
        return runner != LOCAL_DOCKER_RUNNER and self.storage is not None

    def _observes_final_checkpoint(self, runner: str) -> bool:
        return self.progress is not None and self._gets_checkpoints(runner)

    def _final_cutoff(self, row: LaneRow, observed_at: float) -> float | None:
        """A private probe can reach disk before the lane close commits."""
        observation = self._load_observation(row)
        final = observation.final if observation else None
        if final is not None and not final.allows_retry(observed_at):
            return final.at
        return None

    def _observe_final(self, pending: list[tuple[LaneRow, str]], observed_at: float) -> None:
        deadline = time.monotonic() + TELEMETRY_FINISH_TIMEOUT
        probes: dict[str, tuple[threading.Thread, _FinalProbe]] = {}
        private = self._progress_only()

        def probe(row: LaneRow, repo: str, final: _FinalProbe) -> None:
            def seen_in_time(milestone: Milestone) -> None:
                if time.monotonic() <= deadline:
                    final.seen.append(milestone)

            observation: _LiveResult = ([], True)
            try:
                target = qa_replay_target(row.lane_id, self.queue.path.parent, self.environ, progress_only=private)
                if target.refused is not None or not target.shared_root:
                    final.refused = True
                    return
                receipts_only = not private and hasattr(self.runners.get(row.runner), "activity")
                if not private and not receipts_only and self._live_follower(row) is None:
                    with self._stream_lock:
                        current = self._streams.get(row.lane_id)
                        if current is None or (
                            current.replay is not None and current.replay.log.path.parent != target.directory
                        ):
                            stream = self._open_stream(row, target)
                            if stream is None:
                                return
                            if stream.replay is not None:
                                stream.replay.log.close()
                try:
                    reached = self._reached(row, strict=True)
                except Exception:
                    reached, final.prior_unknown = None, True
                if private and reached is not None and reached >= Milestone.CHECKPOINT:
                    observation = ([Milestone.CHECKPOINT], False)
                    return
                final.reached, final.tally = reached, ReadTally()
                storage = self.storage(repo)
                keys = _live_keys(row, repo, storage)
                final.tally.listed = True
                if time.monotonic() <= deadline:
                    final.listing = keys
                observation = self._live_milestones(
                    row, storage, keys, reached, include_checkpoints=not receipts_only,
                    seed_activity=False, seen=seen_in_time, tally=final.tally,
                )
            except Exception:
                if final.tally is not None and final.tally.listed:
                    final.tally.fetch_failed += 1
                return
            finally:
                if final.listing == "incomplete" and time.monotonic() <= deadline:
                    final.listing = "failed"
                final.completed_at = self.queue.now()
                final.in_time = time.monotonic() <= deadline
                final.future.set_result(observation)

        started: list[tuple[LaneRow, bool]] = []
        checks: dict[str, Callable[[], None]] = {}
        for row, repo in pending:
            if row.lane_id not in self._closing and self._closed_at(row) is not None:
                continue
            history = self._load_observation(row)
            if history is not None and history.final is not None and not history.final.allows_retry(observed_at):
                continue
            if private and history is None and _in_final_intake(row.reason):
                continue
            started.append((row, history is not None))
            if save := self._start_final_checks(row, repo, deadline):
                checks[row.lane_id] = save
            try:
                final = _FinalProbe()
                thread = threading.Thread(target=probe, args=(row, repo, final), daemon=True)
                thread.start()
            except Exception:
                continue
            probes[row.lane_id] = thread, final
        for row, writable in started:
            milestones, failed = [], True
            outcome: FinalOutcome | None = "not-read"
            self._late_probes.pop(row.lane_id, None)
            if found := probes.get(row.lane_id):
                thread, final = found
                thread.join(timeout=max(0.0, deadline - time.monotonic()))
                listing = final.listing
                self._closing_listing[row.lane_id] = listing.names() if isinstance(listing, _LiveKeys) else listing
                if thread.is_alive() or not final.in_time or listing == "incomplete":
                    if isinstance(listing, _LiveKeys):
                        milestones = final.seen[-1:]
                    self._late_probes[row.lane_id] = final
                    outcome = "unfinished"
                else:
                    milestones, failed = final.future.result()
                    outcome = None if final.refused else _final_outcome(final, milestones)
            else:
                self._closing_listing[row.lane_id] = "failed"
            if not milestones and not failed:
                milestones = [Milestone.RUNNER_ACCEPTED]
            self._record_milestones(row, milestones, failed, observed_at)
            # A final marker stops later probes, so the checks outcome is saved before it.
            if save := checks.get(row.lane_id):
                save()
            if writable and outcome is not None:
                self._save_observation(
                    row, lambda recorder, attempt: recorder.record_final(attempt, observed_at, outcome),
                )

    def _record_milestones_locked(
        self, recorder: ProgressRecorder, row: LaneRow, milestones: list[Milestone], failed: bool,
    ) -> None:
        for milestone in milestones:
            self._progress_locked(recorder, row, milestone)
            if milestone == Milestone.CHECKPOINT:
                self._checkpointed.add(row.lane_id)
        if failed:
            self._progress_locked(recorder, row, unavailable=True)

    def _record_milestones(
        self, row: LaneRow, milestones: list[Milestone], failed: bool, now: float | None = None,
    ) -> None:
        for milestone in milestones:
            self._progress(row, milestone, now)
            if milestone == Milestone.CHECKPOINT:
                self._checkpointed.add(row.lane_id)
        if failed:
            self._progress(row, unavailable=True)

    def _record_read(
        self, row: LaneRow, repo: str, milestones: list[Milestone], failed: bool,
        keys: _LiveKeys | None = None, seen_at: float | None = None,
    ) -> None:
        with self._closing_lock:
            closed_at = self._closed_at(row)
            if closed_at is None and row.state in OPEN:
                self._record_milestones(row, milestones, failed, seen_at)
                return
            listing = self._closing_listing.get(row.lane_id, "unrecorded")
        if not milestones:
            return
        if seen_at is None:
            seen_at = self.queue.now()
        proven: list[Milestone] = []
        closing: ClosingStatus
        if milestones == [Milestone.FIRST_ACTIVITY] and closed_at is not None and seen_at < closed_at:
            self._record_milestones(row, milestones, False, seen_at)
            return
        if isinstance(listing, str):
            closing = listing
        elif keys is None or closed_at is None:
            closing = "unrecorded"
        else:
            closing = "absent"
            names = keys.names()
            if names <= listing:
                proven = [m for m in milestones if m != Milestone.FIRST_ACTIVITY]
            elif not names.isdisjoint(listing):
                proven, _ = self._live_milestones(
                    row, self.storage(repo), keys.restricted(listing), self._reached(row), seed_activity=False,
                )
        self._record_milestones(row, proven, False, closed_at)
        for milestone in milestones:
            if milestone not in proven:
                self._record_late(row, milestone, seen_at, closing)

    def _record_late(self, row: LaneRow, milestone: Milestone, seen_at: float, closing: ClosingStatus) -> None:
        recorder = self.progress
        if recorder is None or isinstance(recorder, _ProgressDefault):
            return
        attempt = Attempt(row.lane_id, row.run_id, row.attempt, row.runner)
        with self._progress_lock:
            try:
                recorder.record_late(attempt, milestone, seen_at, closing)
            except Exception as exc:
                self._note_progress_error(row, exc)

    def _closed_at(self, row: LaneRow) -> float | None:
        if row.state not in OPEN:
            return row.finished_at
        if row.lane_id in self._closing:
            return self._closing[row.lane_id]
        with self.queue.connect() as connection:
            found = connection.execute(
                "SELECT state, finished_at, reason FROM qa_lanes WHERE lane_id = ?", (row.lane_id,)
            ).fetchone()
        if found is None:
            return None
        if found["state"] not in OPEN:
            return found["finished_at"]
        if _in_final_intake(found["reason"]):
            return self._final_cutoff(row, self.queue.now())
        return None

    def _live_milestones(
        self, row: LaneRow, storage: Storage, keys: _LiveKeys, reached: Milestone | None, *,
        include_checkpoints: bool = True, seed_activity: bool = True,
        seen: Callable[[Milestone], None] | None = None, settled: set[str] | None = None,
        tally: ReadTally | None = None,
    ) -> _LiveResult:
        sids, pairs, startup = keys
        failed = False
        for sid, halves in pairs.items() if include_checkpoints else ():
            for kind, key in halves.items():
                try:
                    data = _fetch(storage, key, CHECKPOINT_NOTE_CAP if kind == "json" else CHECKPOINT_IMAGE_CAP)
                except (StorageError, ValueError):
                    data = None
                if data is None:
                    if tally is not None:
                        tally.fetch_failed += 1
                    failed = True
                    continue
                valid = _checkpoint_note(data, sids, sid) is not None if kind == "json" else _png_ok(data)
                if valid:
                    if tally is not None:
                        tally.receipts += 1
                    return [Milestone.CHECKPOINT], False
                if tally is not None:
                    tally.rejected += 1
        milestones, startup_failed = _startup_milestones(
            row, storage, startup, reached, settled, seed_activity=seed_activity, seen=seen, tally=tally,
        )
        return milestones, failed or startup_failed

    def _owe_activity(self, row: LaneRow) -> None:
        if self._streams_activity(row.runner):
            self._owed_polls.put(row)

    def _take_owed(self) -> list[LaneRow]:
        rows: list[LaneRow] = []
        while True:
            try:
                rows.append(self._owed_polls.get_nowait())
            except Empty:
                return rows

    def stream_activity(self) -> None:
        if not self.environ.get(telemetry.REPLAY_ROOT_ENV):
            return
        open_lanes = ", ".join(f"'{state}'" for state in OPEN)
        taken = self._take_owed()
        recorded = 0
        stage = "telemetry-table"
        try:
            if not self._telemetry_ready:
                with self.queue.connect() as connection:
                    telemetry.ensure_table(connection)
                self._telemetry_ready = True
            with self.queue.connect() as connection:
                while True:
                    stage = "record-owed"
                    taken += self._take_owed()
                    connection.executemany(
                        """
                        UPDATE qa_lanes SET activity_polls = COALESCE(activity_polls, 0) + ?
                        WHERE lane_id = ? AND COALESCE(activity_polls, 0) >= 0
                        """,
                        [(count, lane) for lane, count in Counter(row.lane_id for row in taken[recorded:]).items()],
                    )
                    connection.commit()
                    recorded = len(taken)
                    stage = "read-owed"
                    owed = connection.execute(
                        f"""
                        SELECT l.*, j.repo AS repo, r.bucket_deleted_at FROM qa_lanes l JOIN jobs j ON j.id = l.job_id
                        LEFT JOIN qa_runs r ON r.run_id = l.run_id
                        WHERE l.activity_polls > 0 OR (l.activity_polls = 0 AND l.state NOT IN ({open_lanes}))
                        ORDER BY l.started_at, l.lane_id
                        """
                    ).fetchall()
                    if self._owed_polls.empty():
                        break
        except Exception as exc:
            for row in taken[recorded:]:
                self._owed_polls.put(row)
            self._miss_poll(stage, exc, taken)
            return
        if self._poll_gap is not None:
            since, missed = self._poll_gap
            self._poll_gap = None
            self.log(
                f"qa activity streams: polls resumed at {_utc(self.queue.now())} "
                f"after {missed} missed since {_utc(since)}"
            )
        for item in owed:
            self._drain(
                LaneRow.of(item), item["repo"], item["activity_polls"], swept=item["bucket_deleted_at"] is not None,
            )

    def _miss_poll(self, stage: str, exc: Exception, unobserved: list[LaneRow]) -> None:
        now = self.queue.now()
        attempts = {row.lane_id: row for row in unobserved}
        for row in attempts.values():
            if self._final_cutoff(row, now) is not None:
                continue
            self._note_read(row, POLL_MISSED)
            self._progress(row, unavailable=True)
        if self._poll_gap is not None:
            since, missed = self._poll_gap
            self._poll_gap = (since, missed + 1)
            return
        self._poll_gap = (now, 1)
        failure = " ".join(filter(None, (type(exc).__name__, getattr(exc, "sqlite_errorname", None))))
        scope = f"{len(attempts)} attempt{'s' * (len(attempts) != 1)}" if attempts else "attempt unknown"
        self.log(f"qa activity streams: poll missed at {_utc(now)} (stage {stage}, {failure}); {scope} unobserved")

    def _drain(self, row: LaneRow, repo: str, owed: int, swept: bool) -> None:
        closed = row.state not in OPEN
        activity: Callable[[str], list[ActivityEntry]] | None = getattr(
            self.runners.get(row.runner), "activity", None
        )
        target = qa_replay_target(
            row.lane_id, self.queue.path.parent, self.environ, progress_only=self._progress_only(),
        )
        times = max(owed, 1) if closed else owed
        try:
            if swept:
                polled, whole = times, True
            elif target.refused is not None or not self._streams_activity(row.runner):
                if target.refused is not None:
                    self._note(row, f"replay log off ({target.refused})")
                self._progress(row, unavailable=True)
                polled, whole = times, True
            else:
                polled, whole = self._poll(row, repo, target, activity, times)
                if not closed:
                    self._read_heartbeat(row, repo, streaming=True)
                    self._read_checks(row, repo)
            finish = closed and polled > 0 and whole
            leave_exit = finish and (self._progress_only() or self._handed_over(row))
            if finish:
                self._end_stream(row)
            with self.queue.connect() as connection:
                if finish:
                    if not leave_exit:
                        connection.execute(
                            f"""
                            UPDATE {telemetry.TABLE} SET
                                finished_at = COALESCE((SELECT finished_at FROM qa_lanes WHERE lane_id = ?), ?),
                                updated_at = ?
                            WHERE job_id = ? AND parent_job_id = ? AND finished_at IS NULL
                            """,
                            (row.lane_id, self.queue.now(), self.queue.now(), row.lane_id, row.job_id),
                        )
                    connection.execute(
                        "UPDATE qa_lanes SET activity_polls = ? WHERE lane_id = ?", (REPLAY_FINISHED, row.lane_id)
                    )
                elif polled:
                    connection.execute(
                        "UPDATE qa_lanes SET activity_polls = MAX(activity_polls - ?, 0) WHERE lane_id = ?",
                        (polled, row.lane_id),
                    )
        except Exception as exc:
            self._progress(row, unavailable=True)
            self.log(
                f"qa lane {row.lane_no} of {row.run_id}: activity stream: "
                f"{type(exc).__name__}: {_stream_error(row, exc)}"
            )

    def _poll(
        self, row: LaneRow, repo: str, target: telemetry.ReplayTarget,
        activity: Callable[[str], list[ActivityEntry]] | None, times: int,
    ) -> tuple[int, bool]:
        private = self._progress_only()
        if late := self._late_probes.get(row.lane_id):
            if late.future.done():
                del self._late_probes[row.lane_id]
                prior, failed = late.future.result()
                listed = late.listing if isinstance(late.listing, _LiveKeys) else None
                self._record_read(row, repo, prior, failed, listed, late.completed_at)
                if private and Milestone.CHECKPOINT in prior:
                    return times, True
            elif private:
                return times, False
        if private:
            return times, self._poll_progress(row, repo)
        if follower := self._live_follower(row):
            return self._poll_stream(row, repo, target, activity, times, follower)
        lock = self._replay_lock(row)
        if not lock.acquire(timeout=TELEMETRY_POLL_TIMEOUT):
            return 0, False
        try:
            return self._poll_stream(row, repo, target, activity, times, self._live_follower(row))
        finally:
            lock.release()

    def _cloud_lane(self, row: LaneRow) -> _CloudLane | None:
        with self._followers_lock:
            return self._followers.get(row.lane_id)

    def _live_follower(self, row: LaneRow) -> CloudRunFollower | None:
        lane = self._cloud_lane(row)
        return lane.follower if lane is not None and lane.follower.has_session else None

    def _replay_lock(self, row: LaneRow) -> threading.Lock:
        return self._replay_locks.setdefault(row.lane_id, threading.Lock())

    def _hand_over(self, row: LaneRow) -> None:
        """A `LaneStream` row counts replay records in `events`; the follower's session counts transcript events.

        A row that is already final keeps its count: no later write would restore it."""
        with self._stream_lock:
            stream = self._streams.get(row.lane_id)
            if stream is not None:
                self._close_stream(stream)
                stream.replay = stream.frames = None
                stream.followed = True
        with self.queue.connect() as connection:
            telemetry.ensure_table(connection)
            connection.execute(
                f"UPDATE {telemetry.TABLE} SET harness = ?,"
                " events = CASE WHEN finished_at IS NULL THEN 0 ELSE events END"
                " WHERE job_id = ? AND parent_job_id = ? AND harness = ?",
                (_cloud_harness(row), row.lane_id, row.job_id, row.runner),
            )
        lane = self._cloud_lane(row)
        if lane is not None:
            lane.follower.flush()

    def _handed_over(self, row: LaneRow) -> bool:
        """Whether a follower ever opened its session on this lane, in this worker or an earlier one."""
        with self.queue.connect() as connection:
            telemetry.ensure_table(connection)
            stored = connection.execute(
                f"SELECT harness FROM {telemetry.TABLE} WHERE job_id = ? AND parent_job_id = ?",
                (row.lane_id, row.job_id),
            ).fetchone()
        return stored is not None and stored[0] == _cloud_harness(row) != row.runner

    def _mark_browser(self, row: LaneRow) -> None:
        with self.queue.connect() as connection:
            connection.execute(
                f"UPDATE {telemetry.TABLE} SET has_browser = 1 WHERE job_id = ? AND parent_job_id = ?",
                (row.lane_id, row.job_id),
            )

    def _poll_stream(
        self, row: LaneRow, repo: str, target: telemetry.ReplayTarget,
        activity: Callable[[str], list[ActivityEntry]] | None, times: int, follower: CloudRunFollower | None,
    ) -> tuple[int, bool]:
        with self._stream_lock:
            stream = self._streams.get(row.lane_id)
            if stream is None or (stream.replay is None and self._appends_late_checkpoints(row)):
                followed = stream is not None and stream.followed
                stream = self._open_stream(row, target, followed=followed or follower is not None)
            if stream is None:
                self._progress(row, unavailable=True)
                return 0, False
            self._streams[row.lane_id] = stream
        if stream.followed and stream.has_browser:
            self._mark_browser(row)
            stream.has_browser = False
        replay = None if stream.followed or follower is not None else stream.replay
        first_activity_at = None
        if replay is not None and activity is not None and not stream.recorded:
            with self.queue.connect() as connection:
                _upsert_lane_telemetry(connection, row, repo, replay, self.queue.now())
            stream.recorded = True
        if activity is not None:
            for polled in range(1, times + 1):
                try:
                    entries = activity(row.agent_id)
                except Exception as exc:
                    self._progress(row, unavailable=True)
                    self.log(
                        f"qa lane {row.lane_no} of {row.run_id}: activity stream: "
                        f"{type(exc).__name__}: {_stream_error(row, exc)}"
                    )
                    continue
                for entry in entries:
                    key = _entry_key(row.lane_id, entry.id)
                    if key in stream.written:
                        continue
                    observed_at = self.queue.now()
                    if replay is not None:
                        replay.emit(observed_at, entry.kind, text=replay.preview(entry.text), id=key)
                        if not replay.log.available:
                            self._progress(row, unavailable=True)
                            self._end_stream(row)
                            return polled, False
                    stream.written.add(key)
                    if first_activity_at is None:
                        first_activity_at = observed_at
        if self._gets_checkpoints(row.runner):
            if not self._checkpoints(row, repo, target, stream, first_activity_at, follower):
                return times, False
        elif first_activity_at is not None:
            self._progress(row, Milestone.FIRST_ACTIVITY, first_activity_at)
        if replay is not None and activity is not None:
            with self.queue.connect() as connection:
                _upsert_lane_telemetry(connection, row, repo, replay, self.queue.now())
        return times, True

    def _reached(self, row: LaneRow, *, strict: bool = False) -> Milestone | None:
        if row.lane_id in self._checkpointed:
            return Milestone.CHECKPOINT
        recorder = self.progress
        if recorder is None or isinstance(recorder, _ProgressDefault):
            return None
        attempt = Attempt(row.lane_id, row.run_id, row.attempt, row.runner)
        if strict:
            return recorder.load_reached(attempt)
        try:
            return recorder.load(attempt).reached
        except Exception:
            return None

    def _note_read(self, row: LaneRow, read: ReadTally | Literal["poll-missed"]) -> None:
        # Sampled under the lock so concurrent writers fold in clock order.
        self._save_observation(
            row, lambda recorder, attempt: recorder.fold_observation(attempt, self.queue.now(), read),
        )

    def _note_intake(self, row: LaneRow, read: ReadTally, *, verified: bool) -> None:
        # Before checkpoint the progress poll owns each tick's read; after it, the poll stops and intake owns it.
        reached = self._reached(row)
        if verified or (reached is not None and reached >= Milestone.CHECKPOINT):
            self._note_read(row, read)

    def _save_observation(
        self, row: LaneRow, save: Callable[[ProgressRecorder, Attempt], object],
    ) -> None:
        recorder = self.progress
        if not self._progress_only() or row.runner == LOCAL_DOCKER_RUNNER or not isinstance(recorder, ProgressRecorder):
            return
        with self._progress_lock:
            try:
                save(recorder, Attempt(row.lane_id, row.run_id, row.attempt, row.runner))
            except Exception as exc:
                self._note_progress_error(row, exc)

    def _poll_progress(self, row: LaneRow, repo: str) -> bool:
        reached = self._reached(row)
        if reached is not None and reached >= Milestone.CHECKPOINT:
            return True
        keys = None
        tally = ReadTally()
        try:
            storage = self.storage(repo)
            keys = _live_keys(row, repo, storage)
            tally.listed = True
            milestones, failed = self._live_milestones(
                row, storage, keys, reached, seed_activity=row.state in OPEN,
                settled=self._settled_startup.setdefault(row.lane_id, set()), tally=tally,
            )
        except Exception:
            if tally.listed:
                tally.fetch_failed += 1
            milestones, failed = [], True
        self._record_progress_poll(row, repo, tally, milestones, failed, keys)
        if failed:
            self._note(row, "checkpoints unavailable")
            return row.state not in OPEN
        return True

    def _record_progress_poll(
        self, row: LaneRow, repo: str, tally: ReadTally, milestones: list[Milestone], failed: bool,
        keys: _LiveKeys | None,
    ) -> None:
        if isinstance(self.progress, ProgressRecorder) and self._progress_only() and row.runner != LOCAL_DOCKER_RUNNER:
            with self._closing_lock:
                if self._closed_at(row) is None and row.state in OPEN:
                    def save(recorder: ProgressRecorder, attempt: Attempt) -> None:
                        try:
                            recorder.fold_observation(attempt, self.queue.now(), tally)
                        except Exception as exc:
                            self._note_progress_error(row, exc)
                        self._record_milestones_locked(recorder, row, milestones, failed)

                    self._save_observation(row, save)
                    return
        self._note_read(row, tally)
        self._record_read(row, repo, milestones, failed, keys)

    def _checkpoints(
        self, row: LaneRow, repo: str, target: telemetry.ReplayTarget, stream: LaneStream, first_activity_at: float | None,
        follower: CloudRunFollower | None,
    ) -> bool:
        where = f"qa lane {row.lane_no} of {row.run_id}"
        storage = self.storage(repo)
        try:
            keys = _live_keys(row, repo, storage)
            sids, pairs, startup = keys
        except (StorageError, ValueError) as exc:
            if first_activity_at is not None:
                self._record_read(row, repo, [Milestone.FIRST_ACTIVITY], False, seen_at=first_activity_at)
            self._progress(row, unavailable=True)
            self._note(row, f"checkpoints: {type(exc).__name__}: {_stream_error(row, exc)}")
            return False
        confirmed = False
        failed = False
        closed = row.state not in OPEN
        replay = None if follower is not None else stream.replay
        reached = self._reached(row)
        if follower is None and replay is None and reached is not None and reached >= Milestone.CHECKPOINT:
            pairs = {}

        def fetch(key: str, cap: int) -> bytes | None:
            nonlocal failed
            try:
                data = _fetch(storage, key, cap)
            except (StorageError, ValueError):
                failed = True
                raise
            if data is None:
                failed = True
            return data

        def wait(key: str) -> bool:
            if closed or key in stream.waited:
                return False
            stream.waited.add(key)
            return True

        def emit(replay: telemetry.Replay, kind: str, **fields: object) -> bool:
            replay.emit(self.queue.now(), kind, **fields)
            if not replay.log.available:
                self._progress(row, unavailable=True)
                self._end_stream(row)
                return False
            stream.written.add(str(fields["id"]))
            return True

        browser = False
        activity = None
        for sid, halves in pairs.items():
            pending = {kind: key for kind, key in halves.items() if key not in stream.settled}
            if not pending or (len(halves) == 1 and wait(next(iter(halves.values())))):
                continue
            frame_key = checkpoint_key(row.lane_id, sid, "frame")
            note_key = checkpoint_key(row.lane_id, sid, "note")
            image = None
            if "png" in pending and frame_key not in stream.written:
                try:
                    image = fetch(pending["png"], CHECKPOINT_IMAGE_CAP)
                except (StorageError, ValueError) as exc:
                    if wait(pending["png"]):
                        continue
                    self.log(f"{where}: checkpoint image for {sid} skipped ({_stream_error(row, exc)})")
                else:
                    if image is not None and not _png_ok(image):
                        image = None
                        self.log(f"{where}: checkpoint image for {sid} skipped (not a PNG)")
            checkpoint = None
            if "json" in pending and not {sid, note_key} <= stream.written:
                with suppress(StorageError, ValueError):
                    checkpoint = _checkpoint_note(fetch(pending["json"], CHECKPOINT_NOTE_CAP), sids, sid)
                if checkpoint is None:
                    self.log(f"{where}: checkpoint note for {sid} skipped")
            if not confirmed and (checkpoint is not None or image is not None):
                self._record_read(row, repo, [Milestone.CHECKPOINT], False, keys)
                confirmed = True
            if replay is None:
                if follower is not None and (
                    _relay_checkpoint(follower, stream, sid, frame_key, note_key, checkpoint, image)
                    or not wait(next(iter(pending.values())))
                ):
                    stream.settled.update(pending.values())
                continue
            if checkpoint is not None and sid not in stream.written:
                if not emit(replay, "scenario", id=sid, phase="end", result=checkpoint[0]):
                    return False
            if image is not None:
                if stream.frames is None:
                    stream.frames = FrameStore(
                        target, replay.scrub, lambda line: self._note(row, line), resume=True
                    )
                frame_id = stream.frames.add(
                    image, self.queue.now(), url="", title=sid, action="checkpoint", key_moment=True
                )
                if frame_id is not None:
                    if not emit(
                        replay, "browser", frame_id=frame_id, url="", action="checkpoint", key_moment=True,
                        scenario=sid, id=frame_key,
                    ):
                        return False
                    browser = True
            if checkpoint is not None and note_key not in stream.written:
                text = replay.scrub(checkpoint[1], CHECKPOINT_NOTE_TEXT)
                if not emit(replay, "assistant", text=text, scenario=sid, id=note_key):
                    return False
                activity = text[:LIVE_ACTIVITY_LIMIT]
            stream.settled.update(pending.values())
        if not confirmed:
            if first_activity_at is not None:
                self._record_read(row, repo, [Milestone.FIRST_ACTIVITY], False, seen_at=first_activity_at)
            pending_startup = {phase: key for phase, key in startup.items() if key not in stream.settled}
            if pending_startup:
                milestones, startup_failed = _startup_milestones(
                    row, storage, pending_startup, self._reached(row), stream.settled, seed_activity=not closed,
                )
                self._record_read(row, repo, milestones, failed or startup_failed, keys)
            elif failed:
                self._progress(row, unavailable=True)
        if stream.followed:
            if browser:
                self._mark_browser(row)
        elif replay is not None and (browser or activity is not None):
            with self.queue.connect() as connection:
                _upsert_lane_telemetry(
                    connection, row, repo, replay, self.queue.now(), activity=activity, browser=browser
                )
        return True

    def _note(self, row: LaneRow, line: str) -> None:
        if self._replay_notes.get(row.lane_id) != line:
            self._replay_notes[row.lane_id] = line
            self.log(f"qa lane {row.lane_no} of {row.run_id}: {line}")

    def _appends_late_checkpoints(self, row: LaneRow) -> bool:
        return (
            row.state not in OPEN and self._live_follower(row) is None and telemetry.text_enabled(self._environ())
        )

    def _open_stream(
        self, row: LaneRow, target: telemetry.ReplayTarget, *, followed: bool = False,
    ) -> LaneStream | None:
        path = target.directory / telemetry.REPLAY_LOG_NAME
        followed = followed or self._handed_over(row)
        if followed and not self._appends_late_checkpoints(row):
            return LaneStream(None, _logged(path).ids, followed=True)
        log = telemetry.EventLog(
            path, log=lambda _: self._note(row, "replay log off"), shared_root=target.shared_root, whole_lines=True
        )
        if not log.available:
            return None
        self._replay_notes.pop(row.lane_id, None)
        replay = telemetry.Replay(log, telemetry.Scrubber(self.environ))
        try:
            logged = _logged(path)
        except Exception:
            log.close()
            raise
        replay.seq = logged.seq
        return LaneStream(replay, logged.ids, followed=followed, has_browser=logged.has_browser)

    @staticmethod
    def _close_stream(stream: LaneStream) -> None:
        if stream.replay is not None:
            stream.replay.log.close()
        if stream.frames is not None:
            stream.frames.close()

    def _end_stream(self, row: LaneRow) -> None:
        self._replay_notes.pop(row.lane_id, None)
        self._checkpointed.discard(row.lane_id)
        self._late_probes.pop(row.lane_id, None)
        self._closing_listing.pop(row.lane_id, None)
        self._settled_startup.pop(row.lane_id, None)
        self._clear_checkout_stall_state(row)
        with self._stream_lock:
            stream = self._streams.pop(row.lane_id, None)
        if stream is not None:
            self._close_stream(stream)

    def _mark_final_intake(self, row: LaneRow, trigger: str) -> None:
        with self.queue.connect() as connection:
            connection.execute(
                "UPDATE qa_lanes SET reason = ? WHERE lane_id = ? AND state = 'running'",
                (trigger, row.lane_id),
            )

    def _settle_intake(
        self, plan: RunPlan, row: LaneRow, found: dict | PendingBundle | None, *, release: bool
    ) -> bool:
        if found is None:
            return False
        pending = isinstance(found, PendingBundle)
        result = found.result if pending else found
        if not pending:
            with self.queue.connect() as connection:
                record_evidence_dir(connection, row.run_id, run_dir(plan.evidence_root, plan.repo, plan.ticket, row.run_id))
        reason = plan.rejection(row, result)
        if pending or reason is not None:
            self._progress(row, Milestone.CHECKPOINT)
        if reason is not None:
            self._drop(row, reason, stop=release)
            return True
        if pending:
            return False
        self._progress(row, Milestone.BUNDLE)
        if release and not self._release(row, exit_code=0):
            return True
        if not self._reportable(row):
            return True
        folder = lane_dir(plan.evidence_root, plan.repo, plan.ticket, row.run_id, row.lane_no)
        manifest = json.loads((folder / MANIFEST_NAME).read_bytes())
        self._close(row, "reported", None, result=visual_claims(result, plan.detail, manifest))
        return True

    def _ended(self, row: LaneRow) -> bool:
        if row.runner == GEMINI_TRIAL_RUNNER:
            with self.queue.connect() as connection:
                attempts, _, confirmed = _stop_history(connection, row.job_id, row.lane_id)
            if attempts and not confirmed:
                return True
        return self.runners[row.runner].status(row.agent_id) == "ended"

    def _release(self, row: LaneRow, *, exit_code: int | None = None) -> bool:
        self._finish_telemetry(row, exit_code=exit_code)
        if row.runner == GEMINI_TRIAL_RUNNER:
            return self._trial_stopped(row, row.agent_id)
        try:
            self.runners[row.runner].stop(row.agent_id)
        except Exception as exc:
            self.log(f"qa lane {row.lane_no} of {row.run_id}: stop failed: {type(exc).__name__}")
        return True

    def _pin_deadline_versions(
        self, row: LaneRow, versions: dict[str, _DeadlineVersion]
    ) -> dict[str, _DeadlineVersion]:
        marker = f"({row.lane_id}) "
        pins: dict[str, _DeadlineVersion] = {}
        recorded: set[str] = set()
        try:
            with self.queue.connect() as connection:
                connection.execute("BEGIN IMMEDIATE")
                for event, detail in connection.execute(
                    """SELECT event, detail FROM job_events
                       WHERE job_id = ? AND event IN ('qa-deadline-version', 'qa-deadline-version-pending')
                         AND instr(detail, ?) = 1
                       ORDER BY id""",
                    (row.job_id, marker),
                ):
                    name, modified, etag_hash = detail.removeprefix(marker).split()
                    pins.setdefault(name, _DeadlineVersion(float(modified), etag_hash))
                    if event == "qa-deadline-version":
                        recorded.add(name)
                for name, version in versions.items():
                    if name in recorded:
                        continue
                    first = pins.setdefault(name, version)
                    detail = first.detail(row.lane_id, name)
                    if not record_job_event(connection, row.job_id, "qa-deadline-version", detail, self.queue.now()):
                        raise StorageError("deadline version not recorded")
        except (sqlite3.Error, ValueError) as exc:
            raise StorageError("deadline version unavailable") from exc
        return pins

    def _intake(self, plan: RunPlan, row: LaneRow, *, deadline: bool = False) -> dict | PendingBundle | None:
        folder = lane_dir(plan.evidence_root, plan.repo, plan.ticket, row.run_id, row.lane_no)
        if folder.exists():
            return stored(folder)
        storage = self.storage(plan.repo)
        result_at: float | None = None
        parsed_result: dict | None = None
        listed: list[dict[str, Arrival]] = []
        unconfirmed: set[str] = set()
        pins: dict[str, _DeadlineVersion] = {}
        pending: dict[str, _DeadlineVersion] = {}
        changed: dict[str, _DeadlineVersion] = {}
        read: ReadTally | None = None

        def timely_versions() -> dict[str, StoredObject]:
            nonlocal pins, pending
            prefix = lane_prefix(plan.repo, row.run_id, row.lane_no)
            arrivals = judge_arrivals(storage.list_objects(prefix), prefix, _deadline(plan, row))
            timely = {
                name: arrival.version for name, arrival in arrivals.items()
                if arrival.state == "timely" and arrival.version is not None
            }
            versions = {
                name: _DeadlineVersion(obj.modified.timestamp(), hashlib.sha256(obj.etag.encode()).hexdigest())
                for name, obj in timely.items()
            }
            pending = {name: version for name, version in versions.items() if name not in pins}
            if not listed or pending:
                pins = self._pin_deadline_versions(row, versions)
                pending.clear()
            listed.append(arrivals)
            for name, pin in pins.items():
                if versions.get(name) != pin:
                    changed[name] = pin
            return {name: obj for name, obj in timely.items() if name not in changed}

        def observed_result(result: dict) -> None:
            nonlocal result_at, parsed_result
            result_at = self.queue.now()
            parsed_result = result
            if deadline and plan.rejection(row, result) is None:
                # A crash during bundle collection must leave the deadline result recoverable.
                with self.queue.connect() as connection:
                    connection.execute(
                        "UPDATE qa_lanes SET result = ? WHERE lane_id = ? AND state = 'running'",
                        (json.dumps(result, sort_keys=True), row.lane_id),
                    )

        def before_deadline() -> None:
            # Only a read that finished before the deadline proves the object was stored by it.
            if self.queue.now() >= _deadline(plan, row):
                raise StorageError("intake crossed the deadline")

        try:
            found = collect(
                row.run_id, row.lane_no, storage=storage, repo=plan.repo, ticket=plan.ticket,
                root=plan.evidence_root, on_result=observed_result,
                versions=timely_versions() if deadline else None, confirm=timely_versions if deadline else None,
                check_read=None if deadline else before_deadline,
            )
            read = ReadTally(listed=True, receipts=int(found is not None))
            if deadline and found is None and row.result is not None:
                return PendingBundle(row.result)
            return found
        except (EvidenceRefused, StorageError) as exc:
            if isinstance(exc, EvidenceRefused):
                read = ReadTally(listed=True, rejected=1)
            else:
                read = ReadTally(listed=result_at is not None, fetch_failed=int(result_at is not None))
            if result_at is not None:
                self._progress(row, Milestone.CHECKPOINT, result_at)
            if deadline and isinstance(exc, StorageError):
                version_changed = len(listed) > 1 and listed[0] != listed[-1]
                unconfirmed.update((BUNDLE_NAME,) if result_at is not None else (RESULT_NAME, BUNDLE_NAME))
                if listed and not pending:
                    # A version that vanished before its fetch shows only in a fresh listing.
                    with suppress(StorageError):
                        timely_versions()
                rejected = parsed_result is not None and plan.rejection(row, parsed_result) is not None
                if version_changed or rejected:
                    self.log(f"qa lane {row.lane_no} of {row.run_id}: StorageError: {exc}")
                    partial = parsed_result if parsed_result is not None else row.result
                    return PendingBundle(partial) if partial is not None else None
            elif (
                result_at is None and isinstance(exc, EvidenceRefused)
                and self.progress is not None
                and self._gets_checkpoints(row.runner)
            ):
                with suppress(EvidenceRefused, StorageError):
                    if verdict_checkpoint(
                        row.run_id, row.lane_no, row.commit, storage=storage, repo=plan.repo,
                        deadline=_deadline(plan, row),
                    ):
                        self._progress(row, Milestone.CHECKPOINT)
            raise
        finally:
            if read is not None:
                self._note_intake(row, read, verified=result_at is not None)
            if deadline:
                evidence = _deadline_evidence(listed, _deadline(plan, row), unconfirmed, changed, pending)
                detail = f"lane {row.lane_no} ({row.lane_id}): {evidence}"
                try:
                    with self.queue.connect() as connection:
                        record_job_event(connection, row.job_id, "qa-deadline-evidence", detail, self.queue.now())
                        # A later listing may already contain a replacement when pinning recovers.
                        for name, version in pending.items():
                            record_job_event(
                                connection, row.job_id, "qa-deadline-version-pending",
                                version.detail(row.lane_id, name), self.queue.now(),
                            )
                except sqlite3.Error as error:
                    self.log(f"qa lane {row.lane_no} of {row.run_id}: qa-deadline-evidence not recorded: {error}")

    def _drop(self, row: LaneRow, reason: str, *, stop: bool = True) -> None:
        self._finish_telemetry(row)
        if row.runner == GEMINI_TRIAL_RUNNER:
            if not self._trial_stopped(row, row.agent_id):
                return
        elif stop:
            self.runners[row.runner].stop(row.agent_id)
        if row.attempt == 2:
            self._close(row, "gap", f"dropped-twice:{reason}")
            return
        self._finish_follower(row, "dropped")
        self._attribute_build(row, "close")
        with self.queue.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            _set_state(
                connection, row.lane_id, "dropped", reason, self.queue.now(), streams=self._streams_activity(row.runner)
            )
            self._match_exit(connection, row, "dropped")
            if row.runner == LOCAL_DOCKER_RUNNER:
                try:
                    _finalize_telemetry_on_connection(connection, row.lane_id, row.job_id, exit_code=None)
                except Exception:
                    pass
            _relaunch(connection, row, self.queue.now())
            connection.commit()
        self._clear_checkout_stall_state(row)
        self._log_stall(row)

    def _exploration_blocks(self, plan: RunPlan, rows: Sequence[LaneRow]) -> tuple[str, ...]:
        config = qa_exploration.config(plan.detail.exploration)
        if config is None:
            return ()
        reset = _exploration_reset(plan.detail.exploration)
        disabled_in_factory = plan.qa.exploration is None or not (
            plan.qa.fixtures_load and plan.qa.fixtures_load.strip()
        )
        blocks = []
        for row in head_lanes(rows):
            try:
                folder = lane_dir(plan.evidence_root, plan.repo, plan.ticket, row.run_id, row.lane_no)
                if self.environment_manifest is not None:
                    _, _, offer = self._lane_inputs(plan, row, row.runner, config)
                    if not isinstance(offer, qa_exploration.Offer):
                        continue
                    record: qa_exploration.Exploration | qa_exploration.Refused = qa_exploration.read(
                        folder, offer, run_id=row.run_id, lane=row.lane_no, commit=row.commit
                    )
                else:
                    measurement = _read_measurement(folder)
                    raw_record = qa_exploration._load_record(folder)
                    measurement_path = folder / _MEASUREMENT_RECORD
                    has_measurement_path = (
                        (folder / "exploration").is_symlink()
                        or measurement_path.is_symlink()
                        or measurement_path.exists()
                    )
                    if (
                        disabled_in_factory
                        and measurement is None
                        and not has_measurement_path
                        and raw_record == qa_exploration.Refused("no exploration record")
                    ):
                        continue
                    scenarios = tuple(_scenario(plan.detail.live[item]) for item in row.scenarios)
                    root = folder.resolve()
                    binding = ExplorationBinding(
                        commit=row.commit,
                        run_id=row.run_id,
                        lane_id=row.lane_id,
                        lane_no=row.lane_no,
                        attempt=row.attempt,
                        runner=row.runner,
                        kind=row.kind,
                    )
                    status = exploration_status(
                        config,
                        scenarios,
                        binding=binding,
                        timeout_minutes=plan.qa.timeout_minutes,
                        reset=reset,
                        measurement=measurement,
                        record=raw_record,
                        resolve_artifact=lambda item, f=folder, r=root: qa_exploration._artifact(f, r, item),
                        read_artifact=lambda path, f=folder, r=root: _read_exploration_artifact(f, r, path),
                    )
                    if status is None or status.stage == "requested":
                        continue
                    record = (
                        status.record
                        if status.record is not None
                        else qa_exploration.Refused(status.reason or "no post-boot receipt")
                    )
                blocks.append(qa_exploration.render(record, lane=row.lane_no))
            except Exception as exc:
                self.log(f"qa exploration {row.run_id} lane {row.lane_no}: {type(exc).__name__}")
        return tuple(blocks)

    def _unresolved_claude_launch(self, rows: Sequence[LaneRow], runner: str) -> bool:
        if runner != CLAUDE_CLOUD_RUNNER or not rows or not isinstance(self.progress, ProgressRecorder):
            return False
        recorder = self.progress
        for row in rows:
            if (
                row.runner != CLAUDE_CLOUD_RUNNER
                or row.state != "gap"
                or row.reason != "launch-unresolved:RunnerOutage"
                or row.agent_id is not None
                or row.launch_called_at is None
                or row.setup_failure is not None
            ):
                return False
            attempt = Attempt(row.lane_id, row.run_id, row.attempt, row.runner)
            with self._progress_lock:
                if (row.lane_id, row.attempt) in self._incomplete_milestone_progress:
                    return False
                try:
                    saved = recorder.load(attempt)
                    late = recorder.load_late(attempt)
                    late_file = (recorder.root / "late" / recorder.path_for(attempt).name).exists()
                except Exception:
                    return False
            if (
                saved.reached != Milestone.LAUNCH_CALLED
                or set(saved.observed) != {Milestone.LAUNCH_CALLED}
                or saved.observed.get(Milestone.LAUNCH_CALLED) != row.launch_called_at
                or saved.launch_failure is not None
                or saved.stop is not None
                or saved.heartbeat_at is not None
                or saved.uploads
                or saved.provider is not None
                or late
                or late_file
            ):
                return False
        return True

    def _project_pause_tag(self, rows: Sequence[LaneRow], runner: str) -> str | None:
        if (setup := _setup_failure(rows, runner)) is not None:
            return setup
        return UNRESOLVED_LAUNCH_PAUSE if self._unresolved_claude_launch(rows, runner) else None

    def _finish(self, job: Job, plan: RunPlan, rows: Sequence[LaneRow]) -> None:
        detail = plan.detail
        decision = decide(rows, detail)
        latest = [row for row in newest(rows).values() if row.agent_id]
        lanes = [(row, self._describe(row)) for row in latest]
        evidence = receipts(plan, rows)
        current = self.head(job.request.repo, detail.pr)
        verdict = audit(evidence, asked(detail), start_commit=detail.head, current_head=current)
        outcome = audited(decision, verdict, detail.head, current)
        if isinstance(outcome, Stale):
            self._stale(job, detail, outcome)
            return
        for gap in () if verdict == "clean" else verdict:
            self.log(f"qa audit {detail.run_id}: {gap.detail}")
        accepted_runner = next((row.runner for row in rows if row.agent_id), None)
        runner = accepted_runner or (rows[0].runner if rows else detail.runner)
        move_reason: str | None = None
        if detail.assignment is not None and runner != detail.assignment.selected:
            with self.queue.connect() as connection:
                move_reason = _last_move_reason(connection, job.id, runner)
        storage_entry = self.evidence.get(job.request.repo.lower()) or self.evidence.get(job.request.repo)
        evidence_url = (
            f"{storage_entry.evidence_url.rstrip('/')}/qa/runs/{detail.run_id}"
            if storage_entry is not None and storage_entry.evidence_url
            else None
        )
        body = render_comment(
            plan, detail, outcome, runner=runner, attempt=job.request.attempt, lanes=lanes, evidence_url=evidence_url,
            exploration=self._exploration_blocks(plan, rows),
            accepted_runner=accepted_runner, move_reason=move_reason,
            unconfirmed=any(
                (row.reason or "").startswith("launch-unresolved:") and row.reason != UNRESOLVED_PRIOR for row in rows
            ),
        )
        if self._foreign(job.request.repo, job.request.ticket_id):
            self.queue.finish(job.id, owner=QA_RECIPIENT, handoff_comment_id=None)
            self._plans.pop(detail.run_id, None)
            return
        comment_id = self.post(job.request.repo, detail.pr, body, f"<!-- qa-run {detail.run_id} -->")
        if plan.factory.tickets == "linear":
            self._ledger(plan, rows)
        self.queue.finish(job.id, owner=QA_RECIPIENT, handoff_comment_id=str(comment_id))
        with self.queue.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            if outcome.result == "BLOCKED":
                if not _refused_before_launch(rows):
                    _runner_failed(
                        connection, job.request.repo, runner, _launch_error(rows), self.queue.now(),
                        setup_failure=self._project_pause_tag(rows, runner),
                    )
            else:
                _runner_recovered(connection, job.request.repo, runner, self.queue.now())
        self._plans.pop(detail.run_id, None)

    def _ledger(self, plan: RunPlan, rows: Sequence[LaneRow]) -> None:
        state, reason = "pending", None
        if plan.detail.arm != "primary":
            state, reason = "skipped", "shootout-arm"
        elif (pack := unsigned_pack(rows, plan.detail)) is not None:
            state, reason = "skipped", f"pack-not-signed: {pack}"
        with self.queue.connect() as connection:
            connection.execute(
                "INSERT OR IGNORE INTO qa_linear (run_id, repo, ticket_id, state, reason, updated_at)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                (plan.detail.run_id, plan.repo, plan.ticket, state, reason, self.queue.now()),
            )

    def _post_linear(self) -> None:
        with self.queue.connect() as connection:
            pending = connection.execute(
                """
                SELECT l.run_id, l.repo, l.ticket_id, r.state, r.result, r.comment_id, j.id AS job_id, j.detail
                FROM qa_linear l JOIN qa_runs r ON r.run_id = l.run_id JOIN jobs j ON j.id = r.job_id
                WHERE l.state = 'pending' ORDER BY l.updated_at, l.run_id
                """
            ).fetchall()
        for row in pending:
            try:
                self._post_one(row)
            except Exception as exc:
                failure = f"{type(exc).__name__}: {exc}" if isinstance(exc, LinearError) else type(exc).__name__
                self.log(f"qa linear {row['run_id']}: {failure}")
                with self.queue.connect() as connection:
                    connection.execute(
                        "UPDATE qa_linear SET attempts = attempts + 1, reason = ?, updated_at = ?,"
                        " state = CASE WHEN attempts + 1 >= ? THEN 'failed' ELSE state END"
                        " WHERE run_id = ? AND state = 'pending'",
                        (failure, self.queue.now(), LINEAR_ATTEMPTS, row["run_id"]),
                    )

    def _post_one(self, row: sqlite3.Row) -> None:
        run_id, repo, ticket = row["run_id"], row["repo"], row["ticket_id"]
        if row["state"] in ("cancelled", "stale"):
            self._settle(run_id, "skipped", None, f"run-{row['state']}")
            return
        if row["state"] != "reported":
            return
        if self.linear is None:
            if run_id not in self._no_linear_logged:
                self._no_linear_logged.add(run_id)
                self.log(f"qa linear {run_id}: no Linear client, left pending")
            return
        if self._foreign(repo, ticket):
            self._settle(run_id, "skipped", None, "not-ours")
            return
        issue = self.linear.issue_id(ticket)
        comment_id = self.linear.find_comment(issue, f"QA run {run_id}")
        if comment_id is None:
            with self.queue.connect() as connection:
                detail = Detail.of(json.loads(job_detail.load_row(connection, row["job_id"], row["detail"])))
            rows = self._lanes(run_id)
            root = self.evidence[repo.lower()].evidence_root.resolve()
            chosen = subset(
                [(lane.lane_no, lane_dir(root, repo, ticket, run_id, lane.lane_no)) for lane in head_lanes(rows)],
                self.upload_cap,
            )
            assets = [
                (pick, self.linear.upload(pick.file, PurePosixPath(pick.path).name, pick.content_type, pick.size))
                for pick in chosen.uploads
            ]
            body = render(
                run_id=run_id, result=row["result"], head=detail.head, table=scenario_table(decide(rows, detail).table),
                assets=assets, chosen=chosen,
                report=f"https://github.com/{repo}/pull/{detail.pr}#issuecomment-{row['comment_id']}",
            )
            comment_id = self.linear.comment(issue, body)
        self._settle(run_id, "posted", comment_id, None)

    def _foreign(self, repo: str, ticket: str) -> bool:
        """The ticket left this Factory while the run went on. The gate has logged it."""
        try:
            if self.gate is not None:
                self.gate.ticket(repo, ticket, letting_go=True)
        except ForeignTicketError:
            return True
        return False

    def _settle(self, run_id: str, state: str, comment_id: str | None, reason: str | None) -> None:
        with self.queue.connect() as connection:
            connection.execute(
                "UPDATE qa_linear SET state = ?, comment_id = ?, reason = ?, updated_at = ?"
                " WHERE run_id = ? AND state = 'pending'",
                (state, comment_id, reason, self.queue.now(), run_id),
            )

    def _stale(self, job: Job, detail: Detail, stale: Stale) -> None:
        self.log(f"qa run {detail.run_id}: head moved from {stale.start[:12]} to {stale.head[:12]}")
        with self.queue.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            record_stale(connection, detail.run_id, self.queue.now())
            connection.commit()
        self.queue.finish(job.id, owner=QA_RECIPIENT, handoff_comment_id=None)
        self._plans.pop(detail.run_id, None)

    def _describe(self, row: LaneRow) -> str:
        try:
            info = self.runners[row.runner].describe(row.agent_id)
        except Exception as exc:
            return f"(machine unknown: {type(exc).__name__})"
        return f"(machine {info.machine}, agent {info.version})"

    def _cancel(self, job: Job, detail: Detail) -> None:
        for row in self._lanes(detail.run_id):
            if row.state in OPEN and self._stopped(job, row):
                self._close(row, "cancelled", None)
        if job.state == "running":
            self.queue.finish(job.id, owner=QA_RECIPIENT, handoff_comment_id=None)
        self._plans.pop(detail.run_id, None)

    def _stopped(self, job: Job, row: LaneRow) -> bool:
        if row.agent_id is None and row.launch_called_at is None:
            return True
        if row.runner not in self.runners:
            self.log(f"qa lane {row.lane_id}: runner {row.runner} is not registered; cleanup kept")
            return False
        if (
            _unconfirmed_timeout_stop(row.reason) is not None
            or _unconfirmed_checkout_stall_stop(row.reason) is not None
        ):
            return self._retry_timeout_stop(job.request.repo, row, "cancelled")
        runner = self.runners[row.runner]
        try:
            agent_id = row.agent_id
            if agent_id is None and row.runner == GEMINI_TRIAL_RUNNER:
                agent_id = cast(GeminiTrialRunner, runner).attempt_id_for_lane(row.lane_id)
                if agent_id is None:
                    return True
            if agent_id is None:
                plan = self._plan(job)
                recover = getattr(runner, "recover", None)
                if plan.lane_drift and recover is None:
                    self._close(row, "gap", f"launch-unresolved:{LANE_DRIFT}")
                    return False
                lane, links, _ = self._lane(plan, row, row.runner)
                # launch() can start a lane that was never sent, so a runner that can look one up does that instead.
                try:
                    launched = recover(lane) if recover is not None else runner.launch(lane)
                except BriefTooLarge:
                    return True
                if launched is None:
                    return True
                agent_id = launched.agent_id
                with self.queue.connect() as connection:
                    connection.execute(
                        "UPDATE qa_lanes SET agent_id = ?, agent_url = ?, pack_keys = ?"
                        " WHERE lane_id = ? AND agent_id IS NULL",
                        (agent_id, launched.url, _keys(links), row.lane_id),
                    )
            self._finish_telemetry(row)
            runner.stop(agent_id)
        except Exception as exc:
            called_at = row.launch_called_at
            if row.agent_id is None and submission_uncertain(exc) and called_at is not None:
                # Save the first cause before the deadline: a later replay sees only the marker this send left.
                if row.runner == CLAUDE_CLOUD_RUNNER:
                    self._progress(
                        row, Milestone.LAUNCH_CALLED, called_at, unresolved_cause=claude_unresolved_cause(exc),
                    )
                if self.queue.now() >= called_at + job.request.timeout_seconds:
                    self.log(f"qa lane {row.lane_id}: launch-unresolved on {row.runner}; not confirmed stopped")
                    self._close(row, "gap", f"launch-unresolved:{type(exc).__name__}")
                    return False
            self.log(f"qa lane {row.lane_id}: stop failed: {type(exc).__name__}; retrying")
            return False
        return True

    def _requeue(
        self,
        job: Job,
        plan: RunPlan,
        runner: str,
        exc: Exception,
        limited: Sequence[str],
        *,
        refusals: Mapping[str, _Refusal],
        spent: frozenset[str] = frozenset(),
    ) -> None:
        now = self.queue.now()
        causes = [f"{name}:{UsageLimit.__name__}" for name in limited if name != runner]
        assignment = plan.detail.assignment
        initial_runner = assignment.selected if assignment is not None else plan.detail.runner
        primary = assignment.selected if assignment is not None else plan.ordered_primary
        noted_unserved: str | None = None
        with self.queue.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute("DELETE FROM qa_lanes WHERE run_id = ? AND agent_id IS NULL", (plan.detail.run_id,))
            _discard_unreserved_pin(connection, job.id, plan.detail.run_id)
            record_runner_moved(connection, plan.detail.run_id, initial_runner)
            changed = connection.execute(
                "UPDATE jobs SET state = 'queued', last_activity_at = ? WHERE id = ? AND state = 'running'",
                (now, job.id),
            ).rowcount
            if changed:
                connection.execute(
                    """
                    INSERT INTO job_events (
                        job_id, repo, ticket_id, action, recipient, event, detail, recorded_at
                    ) VALUES (?, ?, ?, ?, ?, 'qa-requeued', ?, ?)
                    """,
                    (
                        job.id, job.request.repo.lower(), job.request.ticket_id, job.request.action,
                        QA_RECIPIENT, ",".join([*causes, f"{runner}:{_launch_error_name(exc)}"]), now,
                    ),
                )
                unserved_reasons = {name: refusal.reason for name, refusal in refusals.items()}
                gates = None
                if assignment is not None:
                    all_spent = spent | self._spent_recipients(connection, now)
                    for candidate in assignment.order:
                        if candidate in unserved_reasons:
                            continue
                        ineligible = self._ineligible_reason(
                            connection, job, candidate, plan.qa, now, spent=all_spent, assignment=assignment
                        )
                        if ineligible is not None:
                            unserved_reasons[candidate] = ineligible
                elif primary is not None:
                    gates = {
                        name: refusal.gate or RequeueGate(scope="none", until=None)
                        for name, refusal in refusals.items()
                    }
                if primary is not None and _record_unserved_event(
                    connection, job, assigned=primary, stage="launch", now=now, reasons=unserved_reasons, gates=gates
                ):
                    noted_unserved = _format_unserved_reasons(unserved_reasons, gates)
            connection.commit()
        if changed:
            self.log(f"qa job {job.id}: requeued {runner}: {_launch_error_name(exc)}: {_safe_log_detail(exc)}")
            if noted_unserved is not None:
                self.log(f"qa job {job.id}: unserved (assigned {primary}, {noted_unserved})")
        self._plans.pop(plan.detail.run_id, None)

    def _move_to_next(
        self,
        job: Job,
        plan: RunPlan,
        row: LaneRow,
        from_runner: str,
        reason: MoveReason,
        spent: frozenset[str],
        *,
        attributed: bool = True,
    ) -> tuple[LaneRow | None, dict[str, _Refusal]]:
        skipped: dict[str, _Refusal] = {}
        if plan.detail.arm != "primary" or plan.qa.shootout:
            return None, skipped
        assignment = plan.detail.assignment
        if assignment is not None:
            order = assignment.order
            following = order[order.index(from_runner) + 1 :] if from_runner in order else ()
        else:
            names = tuple(item.name for item in plan.qa.runners)
            following = names[names.index(from_runner) + 1 :] if from_runner in names else ()
        if not following:
            return None, skipped
        with self.queue.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            now = self.queue.now()
            all_spent = spent | self._spent_recipients(connection, now)
            chosen: str | None = None
            for candidate in following:
                if assignment is not None:
                    ineligible = self._ineligible_reason(
                        connection, job, candidate, plan.qa, now, spent=all_spent, assignment=assignment
                    )
                    skip = _Refusal(ineligible) if ineligible is not None else None
                else:
                    skip = self._unweighted_skip(connection, job, candidate, plan.qa, now, all_spent)
                if skip is not None:
                    skipped[candidate] = skip
                    continue
                chosen = candidate
                break
            moved = False
            if chosen is not None:
                moved = connection.execute(
                    "UPDATE qa_lanes SET runner = ?, launch_called_at = ? WHERE lane_id = ? AND state = 'launching'",
                    (chosen, now, row.lane_id),
                ).rowcount == 1
                if moved:
                    record_runner_moved(connection, row.run_id, chosen)
                    ordered = assignment is None
                    # An ordered move after a possibly accepted launch has no known cause to record.
                    if attributed or not ordered:
                        _record_runner_moved_event(
                            connection,
                            job,
                            assigned=plan.detail.runner if assignment is None else assignment.selected,
                            from_runner=from_runner,
                            to_runner=chosen,
                            reason=reason,
                            stage="launch",
                            now=now,
                            attempt=job.request.attempt if ordered else None,
                            lane=row.lane_no if ordered else None,
                        )
            connection.commit()
        return (replace(row, runner=chosen, launch_called_at=now) if moved and chosen is not None else None), skipped

    def _unweighted_skip(
        self, connection: sqlite3.Connection, job: Job, runner: str, qa: QaConfig, now: float, spent: frozenset[str]
    ) -> _Refusal | None:
        if runner not in self.runners:
            return _Refusal("unregistered")
        recipient = self.shares_usage_with.get(runner)
        if recipient is not None and recipient in spent:
            until = self._usage_limited_until.get(recipient, 0.0)
            return _Refusal("shared-account-limit", RequeueGate(scope="account", until=until if until > now else None))
        gate = _backoff_gate(connection, job.request.repo, runner, now)
        if gate is not None:
            return _Refusal(_backoff_reason(connection, job.request.repo, runner, gate), gate)
        limit = self._paused(connection, runner, qa, now)
        if limit is not None:
            return _Refusal("paused", RequeueGate(scope="account", until=limit.until))
        if self._pool_unavailable(connection, runner, qa, now, job.request.repo) is not None:
            return _Refusal("paused", RequeueGate(scope="account", until=None))
        if recipient is not None and self._behind_queued(connection, job.id, recipient, now):
            return _Refusal("shared-account-limit", RequeueGate(scope="account", until=None))
        if _open_count(connection, runner) >= self.max_cloud_lanes:
            return _Refusal("capacity")
        return None

    def _spent_recipients(self, connection: sqlite3.Connection, now: float) -> frozenset[str]:
        if not self.shares_usage_with:
            return frozenset()
        backed_off = {
            row[0]
            for row in connection.execute(
                "SELECT runner FROM qa_runner_backoff WHERE until > ?", (now,)
            ).fetchall()
            if row[0] in self.shares_usage_with
        }
        if not backed_off:
            return frozenset()
        spent: set[str] = {
            self.shares_usage_with[name]
            for name in backed_off
            if self._usage_limited_until.get(self.shares_usage_with[name], 0.0) > now
        }
        rows = connection.execute(
            """
            SELECT event, detail FROM job_events
            WHERE event IN ('qa-requeued', 'qa-runner-moved') AND recorded_at > ?
            """,
            (now - BACKOFF_SECONDS,),
        ).fetchall()
        for row in rows:
            if row["event"] == "qa-requeued":
                for entry in row["detail"].split(","):
                    name, _, cause = entry.partition(":")
                    if cause == UsageLimit.__name__ and name in backed_off:
                        spent.add(self.shares_usage_with[name])
            else:
                try:
                    payload = json.loads(row["detail"])
                except json.JSONDecodeError:
                    continue
                # Ordered moves spend a shared account only through the in-memory limit and qa-requeued.
                if (
                    isinstance(payload, Mapping)
                    and payload.get("policy") != "ordered"
                    and payload.get("reason") == "launch-usage-limit"
                    and payload.get("from") in backed_off
                ):
                    spent.add(self.shares_usage_with[payload["from"]])
        return frozenset(spent)

    def _pre_plan_ineligible_reason(
        self,
        connection: sqlite3.Connection,
        job: Job,
        runner: str,
        now: float,
        *,
        spent: frozenset[str] = frozenset(),
    ) -> MoveReason | None:
        if runner not in self.runners:
            return "unregistered"
        if _backoff_gate(connection, job.request.repo, runner, now) is not None:
            return "circuit-open" if _circuit_open(connection, job.request.repo, runner) else "backoff"
        recipient = self.shares_usage_with.get(runner)
        if recipient is not None and recipient in spent:
            return "shared-account-limit"
        return None

    def _ineligible_reason(
        self,
        connection: sqlite3.Connection,
        job: Job,
        runner: str,
        qa: QaConfig,
        now: float,
        *,
        spent: frozenset[str] = frozenset(),
        assignment: Assignment | None = None,
    ) -> MoveReason | None:
        if not self._configured(qa, runner, assignment):
            return "unconfigured"
        if self._is_trial(runner) and job.id in self._trial_refused:
            return "trial-refused"
        pre = self._pre_plan_ineligible_reason(connection, job, runner, now, spent=spent)
        if pre is not None:
            return pre
        if self._paused(connection, runner, qa, now, assignment) is not None:
            return "paused"
        if self._pool_unavailable(connection, runner, qa, now, job.request.repo, assignment) is not None:
            return "paused"
        recipient = self.shares_usage_with.get(runner)
        if recipient is not None and self._behind_queued(connection, job.id, recipient, now):
            return "shared-account-limit"
        if _open_count(connection, runner) >= (1 if self._is_trial(runner) else self.max_cloud_lanes):
            return "capacity"
        return None

    def _pool_unavailable(
        self, connection: sqlite3.Connection, runner: str, qa: QaConfig, now: float, repo: str,
        assignment: Assignment | None = None,
    ) -> PoolWait | None:
        """Consult the launcher's live login holds and usage forecast before reserving fresh pooled work."""
        if runner != CLAUDE_CLOUD_RUNNER or self.pool_machines is None:
            return None
        accounts = self.serving.get(runner, {}).get(_environment(qa, runner, assignment))
        if not accounts:
            return None
        states = read_account_states(connection, self.pool_machines(), sorted(accounts), now, repo).values()
        if all(state.paused or not state.signed_in for state in states):
            return "signed-out"
        if any(state.eligible and state.admissible for state in states):
            return None
        # Other usage holds already have their own expiry and backoff accounting.
        return "forecast-full" if any(state.paced for state in states) else None

    def _paused(
        self, connection: sqlite3.Connection, runner: str, qa: QaConfig, now: float,
        assignment: Assignment | None = None,
    ) -> lane_limit.LaneLimit | None:
        recipient = self.shares_usage_with.get(runner)
        if recipient is None:
            return None
        mixed = _mixed_target(assignment, runner)
        environment = (
            mixed[0] if mixed is not None
            else next((item.environment for item in qa.runners if item.name == runner), None)
        )
        return lane_limit.recipient_paused(connection, recipient, now, self.serving.get(runner, {}).get(environment))

    def _yields(
        self, connection: sqlite3.Connection, job_id: str, runner: str, qa: QaConfig, now: float,
        assignment: Assignment | None = None,
    ) -> str | None:
        recipient = self.shares_usage_with.get(runner)
        if recipient is None:
            return None
        limit = self._paused(connection, runner, qa, now, assignment)
        if limit is not None:
            return f"{recipient}: {lane_limit.label(limit)}"
        if self._behind_queued(connection, job_id, recipient, now):
            return f"behind queued {recipient} jobs"
        return None

    def _behind_queued(self, connection: sqlite3.Connection, job_id: str, recipient: str, now: float) -> bool:
        if recipient not in self._owed(connection, job_id):
            return False
        serving = self.recipient_serving(connection, recipient)
        return bool(claim_order(connection, recipient, now=now, serving=serving))

    def _owed(self, connection: sqlite3.Connection, job_id: str) -> set[str]:
        rows = connection.execute(
            "SELECT detail FROM job_events WHERE job_id = ? AND event = 'qa-requeued'", (job_id,)
        ).fetchall()
        return {
            self.shares_usage_with[name]
            for row in rows
            for name, _, cause in (entry.partition(":") for entry in row["detail"].split(","))
            if cause == UsageLimit.__name__ and name in self.shares_usage_with
        }

    def _plan(self, job: Job) -> RunPlan:
        raw = json.loads(job.request.detail or "{}")
        detail = Detail.of(raw)
        plan = self._plans.get(detail.run_id)
        if plan is not None and (job.state != "queued" or plan.lane_pin is None):
            return plan
        factory = self.factory(job.request.repo)
        if factory.qa is None:
            raise ValueError("factory.md has no qa block")
        with self.queue.connect() as connection:
            first = connection.execute(
                "SELECT base_commit FROM qa_lanes WHERE run_id = ? ORDER BY lane_no LIMIT 1", (detail.run_id,)
            ).fetchone()
            pinned = lane_policy_event(connection, job.id)
            if first is None and pinned is not None:
                # Earlier workers left the event behind on a refused first launch.
                _discard_unreserved_pin(connection, job.id, detail.run_id)
                pinned = None
            pin = _pin_lane(factory.qa, raw, pinned=pinned, started=first is not None)
            if first is not None and pinned is None and pin is not None:
                _record_lane_policy(connection, job.id, pin, self.queue.now())
        if plan is not None and plan.factory == factory and plan.detail == detail and plan.lane_pin == pin:
            return plan
        qa = replace(
            factory.qa, timeout_minutes=job.request.timeout_seconds // 60, lane=pin.lane if pin else factory.qa.lane,
        )
        entry = self._storage(job)
        base = (
            first["base_commit"]
            if first is not None
            else detail.base_commit or self.base_commit(job.request.repo, factory.base_branch, detail.head)
        )
        plan = RunPlan(
            repo=job.request.repo,
            ticket=job.request.ticket_id,
            detail=detail,
            factory=factory,
            qa=qa,
            evidence_root=entry.evidence_root.resolve(),
            base_commit=base,
            slices=plan_slices(detail.ids, detail.regression, qa.lanes),
            lane_pin=pin,
        )
        self._plans[detail.run_id] = plan
        return plan

    def _storage(self, job: Job) -> QaStorage:
        entry = self.evidence.get(job.request.repo.lower())
        if entry is None:
            raise ValueError("orch.yml has no projects[].qa_storage for this repo")
        return entry

    def _unplanned(self, job: Job, exc: Exception, now: float) -> None:
        reason = f"no plan for {job.request.repo}: {type(exc).__name__}: {exc}"
        with self.queue.connect() as connection:
            _fail_unplanned(connection, job.id, reason, now)
        self.log(f"qa job {job.id}: failed, {reason}")

    def _environ(self) -> Mapping[str, str]:
        return os.environ if self.environ is None else self.environ

    def _log_stream_opener(self, row: LaneRow) -> Callable[[str], _LogProc] | None:
        if row.runner != LOCAL_DOCKER_RUNNER or not row.agent_id:
            return None
        if not self._environ().get(telemetry.REPLAY_ROOT_ENV) or self._progress_only():
            return None
        opener = getattr(self.runners.get(row.runner), "open_log_stream", None)
        return opener if callable(opener) else None

    def _capture_dir(self, row: LaneRow) -> Path | None:
        locate = getattr(self.runners.get(row.runner), "browser_capture_dir", None)
        if not callable(locate):
            return None
        try:
            return locate(row.agent_id)
        except Exception as exc:
            self.log(f"qa lane {row.lane_no} of {row.run_id}: browser capture off: {type(exc).__name__}")
            return None

    def _start_telemetry(self, plan: RunPlan, row: LaneRow) -> _LocalLaneTelemetry | None:
        existing = self._telemetry.get(row.lane_id)
        if existing is not None:
            if existing.startup_failed:
                self._telemetry.pop(row.lane_id, None)
                self._telemetry_failed.add(row.lane_id)
                return None
            return existing
        if row.lane_id in self._telemetry_failed:
            return None
        opener = self._log_stream_opener(row)
        if opener is None or not row.agent_id:
            return None
        entry = _LocalLaneTelemetry(
            lane_id=row.lane_id,
            parent_job_id=row.job_id,
            lane_no=row.lane_no,
            run_id=row.run_id,
            log=self.log,
            scenarios=tuple(map(s_id, row.scenarios)),
        )
        if entry.start(
            queue=self.queue,
            repo=plan.repo,
            open_log_stream=opener,
            agent_id=row.agent_id,
            environ=self._environ(),
            capture_dir=self._capture_dir(row),
        ):
            self._telemetry[row.lane_id] = entry
            return entry
        self._telemetry_failed.add(row.lane_id)
        return None

    def _poll_telemetry(self, plan: RunPlan, row: LaneRow) -> None:
        entry = self._start_telemetry(plan, row)
        if entry is not None:
            entry.poll()
        lane = self._attach_follower(plan.repo, row)
        if lane is not None:
            self._poll_follower(lane)

    def poll_followers(self) -> None:
        """Read the new telemetry batches of every followed cloud lane; safe beside a running `tick`."""
        with self._followers_lock:
            lanes = list(self._followers.values())
        for lane in lanes:
            self._poll_follower(lane)

    def _follows(self, row: LaneRow) -> bool:
        return (
            row.runner in (CLAUDE_CLOUD_RUNNER, CURSOR_CLOUD_RUNNER)
            and self.storage is not None
            and bool(row.agent_id)
            and telemetry.enabled(self._environ())
        )

    def _log_follower(self, row: LaneRow, stage: str, exc: Exception) -> None:
        self.log(
            f"qa lane {row.lane_no} of {row.run_id}: telemetry follower {stage} failed ({type(exc).__name__})"
        )

    def _attach_follower(self, repo: str, row: LaneRow, links: LaneLinks | None = None) -> _CloudLane | None:
        lane = self._cloud_lane(row)
        if lane is not None or row.lane_id in self._followed_done or not self._follows(row):
            return lane
        try:
            follower = CloudRunFollower(
                self.storage(repo),
                connect=self.queue.connect,
                database=self.queue.path,
                job_id=row.lane_id,
                parent_job_id=row.job_id,
                attempt=row.attempt,
                bot=QA_RECIPIENT,
                repo=repo,
                harness=_cloud_harness(row),
                artifact_prefix=lane_prefix(repo, row.run_id, row.lane_no),
                log=self.log,
                environ=self._environ(),
                upload_links=() if links is None else _upload_links(links),
                background=False,
                scenarios=tuple(map(s_id, row.scenarios)),
                defer_session_until_batch=True,
                on_session_start=partial(self._hand_over, row),
                activity_text=cursor_activity_text if row.runner == CURSOR_CLOUD_RUNNER else str,
            )
            for pack in () if links is None else links.packs:
                follower.learn_url(pack.url)
            if follower.start():
                lane = _CloudLane(row, follower)
                with self._followers_lock:
                    self._followers[row.lane_id] = lane
        except Exception as exc:
            self._log_follower(row, "start", exc)
        if lane is None:
            self._followed_done.add(row.lane_id)
        return lane

    def _poll_follower(self, lane: _CloudLane) -> None:
        row, deadline = lane.row, time.monotonic() + TELEMETRY_POLL_TIMEOUT

        def warn(exc: Exception) -> None:
            if not lane.warned:
                lane.warned = True
                self._log_follower(row, "poll", exc)

        def poll() -> None:
            lock = None if lane.follower.has_session else self._replay_lock(row)
            if lock is not None and not lock.acquire(timeout=TELEMETRY_POLL_TIMEOUT):
                return
            try:
                lane.follower.poll_once()
            except Exception as exc:
                warn(exc)
            finally:
                if lock is not None:
                    lock.release()

        if not lane.poll_lock.acquire(timeout=TELEMETRY_POLL_TIMEOUT):
            return
        try:
            if lane.poll_thread is not None and lane.poll_thread.is_alive():
                warn(TimeoutError())
                return
            thread = threading.Thread(target=poll, name=f"qa-follower-{row.lane_id[:12]}", daemon=True)
            thread.start()
            lane.poll_thread = thread
            thread.join(max(0.0, deadline - time.monotonic()))
        except Exception as exc:
            warn(exc)
        finally:
            lane.poll_lock.release()

    def _finish_follower(self, row: LaneRow, state: str, *, adopt: bool = True) -> None:
        if adopt and self._cloud_lane(row) is None:
            self._adopt_closing(row)
        with self._followers_lock:
            lane = self._followers.pop(row.lane_id, None)
        if lane is None:
            return
        self._followed_done.add(row.lane_id)
        failures: list[Exception] = []

        def finish() -> None:
            lock = None if lane.follower.has_session else self._replay_lock(row)
            try:
                if lock is not None and not lock.acquire(timeout=TELEMETRY_FINISH_TIMEOUT):
                    lock = None
                    if not lane.follower.has_session:
                        lane.follower.close(timeout=TELEMETRY_FINISH_TIMEOUT)
                        if not lane.warned:
                            failures.append(TimeoutError())
                        return
                written = lane.follower.finish(*_LANE_EXIT[state], timeout=TELEMETRY_FINISH_TIMEOUT)
                if not written and lane.follower.has_session:
                    failures.append(RuntimeError())
            except Exception as exc:
                failures.append(exc)
            finally:
                if lock is not None:
                    lock.release()

        thread = threading.Thread(target=finish, name=f"qa-follower-finish-{row.lane_id[:12]}", daemon=True)
        try:
            thread.start()
            thread.join(FOLLOWER_FINISH_LIMIT)
            if thread.is_alive():
                raise TimeoutError
            if failures:
                raise failures[0]
        except Exception as exc:
            self._log_follower(row, "finish", exc)

    def _adopt_closing(self, row: LaneRow) -> None:
        """Follow a lane that ends before this worker ever polled it; the caller's row can predate its agent."""
        try:
            with _connect_bounded(self.queue) as connection:
                current = connection.execute(
                    "SELECT l.*, j.repo AS job_repo FROM qa_lanes l JOIN jobs j ON j.id = l.job_id WHERE l.lane_id = ?",
                    (row.lane_id,),
                ).fetchone()
        except Exception as exc:
            self._log_follower(row, "start", exc)
            return
        if current is not None:
            self._attach_follower(current["job_repo"], LaneRow.of(current))

    def _match_exit(self, connection: sqlite3.Connection, row: LaneRow, state: str) -> None:
        if row.runner not in (CLAUDE_CLOUD_RUNNER, CURSOR_CLOUD_RUNNER):
            return
        try:
            _correct_exit_on_connection(connection, row.lane_id, row.job_id, state)
        except Exception:
            pass

    def _finalize_persisted_telemetry(
        self,
        row: LaneRow,
        *,
        exit_code: int | None = None,
        deadline: float | None = None,
    ) -> None:
        deadline = time.monotonic() + TELEMETRY_FINISH_TIMEOUT if deadline is None else deadline
        if deadline - time.monotonic() <= _TELEMETRY_DB_MARGIN:
            return
        try:
            with _connect_bounded(self.queue, deadline=deadline) as connection:
                has_table = connection.execute(
                    "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
                    (telemetry.TABLE,),
                ).fetchone()
                if has_table is None:
                    return
                pending = connection.execute(
                    f"SELECT 1 FROM {telemetry.TABLE}"
                    " WHERE job_id = ? AND parent_job_id = ? AND finished_at IS NULL",
                    (row.lane_id, row.job_id),
                ).fetchone()
                if pending is None:
                    return
                connection.execute("BEGIN IMMEDIATE")
                _finalize_telemetry_on_connection(connection, row.lane_id, row.job_id, exit_code=exit_code)
                connection.commit()
        except Exception as exc:
            self.log(
                " ".join(
                    f"qa lane {row.lane_no} of {row.run_id}: telemetry finish failed: "
                    f"{type(exc).__name__}: {_safe_log_detail(exc)}".split()
                )
            )

    def _reconcile_terminal_telemetry(self) -> None:
        deadline = time.monotonic() + TELEMETRY_POLL_TIMEOUT
        try:
            with _connect_bounded(self.queue, deadline=deadline) as connection:
                has_table = connection.execute(
                    "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
                    (telemetry.TABLE,),
                ).fetchone()
                if has_table is None:
                    return
                final_reasons = ", ".join(f"'{reason}'" for reason in FINAL_INTAKE)
                exits = " ".join(f"WHEN '{state}' THEN {code}" for state, (code, _) in _LANE_EXIT.items())
                exit_of_state = f"CASE l.state {exits} END"
                rows = connection.execute(
                    f"SELECT t.job_id, t.parent_job_id, t.finished_at, l.state, l.runner FROM {telemetry.TABLE} t"
                    " JOIN qa_lanes l ON l.lane_id = t.job_id AND l.job_id = t.parent_job_id"
                    " WHERE (t.finished_at IS NULL AND l.runner = ?"
                    " AND (l.state NOT IN ('launching', 'running')"
                    f" OR l.reason IN ({final_reasons})"
                    " OR l.reason LIKE 'timeout-stop-unconfirmed:%'))"
                    f" OR (l.runner IN (?, ?) AND {exit_of_state} IS NOT NULL"
                    f" AND (t.finished_at IS NULL OR t.exit_code != {exit_of_state})"
                    " AND (l.activity_polls IS NULL OR l.activity_polls = ?))",
                    (LOCAL_DOCKER_RUNNER, CLAUDE_CLOUD_RUNNER, CURSOR_CLOUD_RUNNER, REPLAY_FINISHED),
                ).fetchall()
                with self._followers_lock:
                    followed = set(self._followers)
                stale = [
                    item for item in rows
                    if item["job_id"] not in self._telemetry and item["job_id"] not in followed
                ]
                if not stale:
                    return
                connection.execute("BEGIN IMMEDIATE")
                for item in stale:
                    if item["finished_at"] is not None:
                        _correct_exit_on_connection(
                            connection, item["job_id"], item["parent_job_id"], item["state"],
                        )
                        continue
                    if item["runner"] == LOCAL_DOCKER_RUNNER:
                        exit_code, reason = (0 if item["state"] == "reported" else None), None
                    else:
                        exit_code, reason = _LANE_EXIT[item["state"]]
                    _finalize_telemetry_on_connection(
                        connection, item["job_id"], item["parent_job_id"], exit_code=exit_code, reason=reason,
                    )
                connection.commit()
        except Exception as exc:
            self.log(
                " ".join(
                    f"qa telemetry reconcile failed: {type(exc).__name__}: {_safe_log_detail(exc)}".split()
                )
            )

    def _finish_telemetry(self, row: LaneRow, *, exit_code: int | None = None) -> None:
        self._telemetry_failed.discard(row.lane_id)
        deadline = time.monotonic() + TELEMETRY_FINISH_TIMEOUT
        entry = self._telemetry.pop(row.lane_id, None)
        if entry is not None:
            if entry.finish(exit_code, deadline=deadline) or entry.finish_pending:
                return
        if row.runner == LOCAL_DOCKER_RUNNER:
            self._finalize_persisted_telemetry(row, exit_code=exit_code, deadline=deadline)

    def _close(
        self, row: LaneRow, state: str, reason: str | None, *, result: dict | None = None, now: float | None = None,
        setup_failure: ProjectSetupFailure | None = None,
    ) -> None:
        exit_code = 0 if state == "reported" else None
        self._finish_telemetry(row, exit_code=exit_code)
        self._finish_follower(row, state)
        if row.launch_called_at is not None or row.agent_id is not None:
            self._attribute_build(row, "close")
        with self.queue.connect() as connection:
            _set_state(
                connection, row.lane_id, state, reason, self.queue.now() if now is None else now, result=result,
                streams=self._streams_activity(row.runner), setup_failure=setup_failure,
            )
            self._match_exit(connection, row, state)
            if row.runner == LOCAL_DOCKER_RUNNER:
                try:
                    _finalize_telemetry_on_connection(connection, row.lane_id, row.job_id, exit_code=exit_code)
                except Exception:
                    pass
        self._clear_checkout_stall_state(row)
        if state in GAPS:
            self._log_stall(row)

    def _lanes(self, run_id: str) -> list[LaneRow]:
        with self.queue.connect() as connection:
            return [
                LaneRow.of(row)
                for row in connection.execute(
                    "SELECT * FROM qa_lanes WHERE run_id = ? ORDER BY lane_no", (run_id,)
                )
            ]

    def _open_count(self, runner: str) -> int:
        with self.queue.connect() as connection:
            return _open_count(connection, runner)

    def _restart_wait(self, job: Job) -> None:
        with self.queue.connect() as connection:
            _restart_wait(connection, job.id, self.queue.now())

    def _job_state(self, job_id: str) -> str:
        with self.queue.connect() as connection:
            return connection.execute("SELECT state FROM jobs WHERE id = ?", (job_id,)).fetchone()["state"]

    def _run_cancelled(self, run_id: str) -> bool:
        with self.queue.connect() as connection:
            row = connection.execute("SELECT state FROM qa_runs WHERE run_id = ?", (run_id,)).fetchone()
        return row is not None and row["state"] in ("cancelled", "stale")

    def _active_jobs(self) -> list[Job]:
        with self.queue.connect() as connection:
            return [
                job_from_row(row, connection)
                for row in connection.execute(
                    f"SELECT * FROM jobs WHERE {_ACTIVE_QA_JOB} ORDER BY NOT EXISTS ("
                    "SELECT 1 FROM qa_lanes WHERE job_id = jobs.id AND state = 'launching'"
                    " AND launch_called_at IS NOT NULL), created_at, id",
                    (QA_RECIPIENT,),
                )
            ]

    def has_active_work(self) -> bool:
        """Whether a QA job is running or has a lane launching or running."""
        with self.queue.connect() as connection:
            return connection.execute(
                f"SELECT 1 FROM jobs WHERE {_ACTIVE_QA_JOB} LIMIT 1", (QA_RECIPIENT,)
            ).fetchone() is not None

    def _fail_old(self, job: Job) -> None:
        with self.queue.connect() as connection:
            taken = _take(connection, job.id, self.queue.now())
        if taken:
            self.log(f"qa job {job.id}: qa-detail-old")
            self.queue.finish(job.id, owner=QA_RECIPIENT, handoff_comment_id=None)


_CHECKPOINT_KEY = re.compile(r"([A-Za-z0-9._-]+)\.(png|json)")
CHECKPOINT_NOTE_TEXT = 400
LIVE_ACTIVITY_LIMIT = 120
_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
_PNG_CHANNELS = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}
_ADAM7 = ((0, 0, 8, 8), (4, 0, 8, 8), (0, 4, 4, 8), (2, 0, 4, 4), (0, 2, 2, 4), (1, 0, 2, 2), (0, 1, 1, 2))


def _stream_error(row: LaneRow, exc: Exception) -> str:
    if row.state == "timed-out":
        return "unavailable"
    if isinstance(exc, (StorageError, ValueError)):
        status = re.fullmatch(r"(list|fetch) qa/.*: ((?:HTTP )?[0-9]{3})", str(exc))
        return f"{status[1]} qa/: {status[2]}" if status else "unavailable"
    return _safe_log_detail(exc)


_STARTUP_RECEIPT_PHASES: Mapping[str, tuple[str, Mapping[str, Milestone]]] = {
    "checkout-start": ("checkout-start", {"ok": Milestone.CHECKOUT_STARTED}),
    "checkout": ("checkout", {"ok": Milestone.CHECKOUT_DONE}),
    "boot": ("boot", {"ok": Milestone.BOOT_STARTED, "refused": Milestone.BOOT_REFUSED}),
    "ready": ("ready", {"ok": Milestone.APP_READY}),
    "doctor-failed": ("doctor", {"failed": Milestone.DOCTOR_FAILED}),
    "doctor-passed": ("doctor", {"passed": Milestone.DOCTOR_PASSED}),
}


def _receipt_object(data: bytes | None, row: LaneRow, step: str, fields: frozenset[str]) -> dict | None:
    if not data or len(data) > STARTUP_RECEIPT_CAP:
        return None
    identity = {
        "schema": 1, "run_id": row.run_id, "lane": row.lane_no, "attempt": row.attempt,
        "commit": row.commit, "phase": step,
    }
    expected = identity.keys() | fields
    try:
        payload = json.loads(
            data.decode("utf-8"), object_pairs_hook=lambda pairs: dict(pairs) if len(pairs) == len(expected) else None,
        )
    except (ValueError, RecursionError):
        return None
    if not isinstance(payload, dict) or payload.keys() != expected or type(payload["outcome"]) is not str:
        return None
    if any(type(payload[k]) is not int for k in ("schema", "lane", "attempt")):
        return None
    return payload if all(payload[k] == v for k, v in identity.items()) else None


def _startup_receipt(data: bytes | None, row: LaneRow, phase: str) -> Milestone | None:
    if phase not in _STARTUP_RECEIPT_PHASES:
        return None
    step, outcomes = _STARTUP_RECEIPT_PHASES[phase]
    payload = _receipt_object(data, row, step, frozenset({"outcome"}))
    return outcomes.get(payload["outcome"]) if payload is not None else None


def _checks_receipt(data: bytes, row: LaneRow, declared: QaLanePrerequisites) -> CheckoutChecks | None:
    if not (declared.executables or declared.boot_files):
        return None
    payload = _receipt_object(data, row, CHECKS_PHASE, CHECKS_RECEIPT_KEYS)
    if payload is None:
        return None
    try:
        receipt = CheckoutChecks(**{key: payload[key] for key in CHECKS_RECEIPT_KEYS})
    except ValueError:
        return None
    if len(receipt.tools) != len(declared.executables) or len(receipt.files) != len(declared.boot_files):
        return None
    if (receipt.outcome == "blocked") != ("0" in receipt.tools or "0" in receipt.files):
        return None
    if (receipt.deps == "unchecked") != ("package.json" not in declared.boot_files):
        return None
    # _lane selects no required-setting check, so no lane can vouch for a boolean.
    return receipt if receipt.setting == "unknown" else None


def _oversized_fetch(exc: Exception, key: str, cap: int) -> bool:
    return isinstance(exc, StorageError) and str(exc) in (
        f"fetch {key}: more than {cap} bytes",
        f"fetch {key}: over {cap} bytes",
    )


def _fetch_checks(
    storage: Callable[[str], Storage], repo: str, row: LaneRow, declared: QaLanePrerequisites,
) -> tuple[ChecksState, CheckoutChecks | None]:
    key = f"{lane_prefix(repo, row.run_id, row.lane_no)}{STARTUP_DIR}{CHECKS_PHASE}.json"
    try:
        data = _fetch(storage(repo), key, STARTUP_RECEIPT_CAP)
    except Exception as exc:
        if _oversized_fetch(exc, key, STARTUP_RECEIPT_CAP):
            return "malformed", None
        return "unavailable", None
    if data is None:
        return "absent", None
    receipt = _checks_receipt(data, row, declared)
    return ("recorded", receipt) if receipt is not None else ("malformed", None)


def _startup_milestones(
    row: LaneRow, storage: Storage, keys: Mapping[str, str], reached: Milestone | None, settled: set[str] | None = None,
    *, seed_activity: bool = True, seen: Callable[[Milestone], None] | None = None, tally: ReadTally | None = None,
) -> _LiveResult:
    highest = None
    failed = False
    for phase in STARTUP_PHASES:
        key = keys.get(phase)
        final = max(_STARTUP_RECEIPT_PHASES[phase][1].values())
        if (
            key is None
            or (settled is not None and key in settled)
            or (reached is not None and final <= reached)
        ):
            continue
        try:
            data = _fetch(storage, key, STARTUP_RECEIPT_CAP)
        except (StorageError, ValueError) as exc:
            if _oversized_fetch(exc, key, STARTUP_RECEIPT_CAP):
                if tally is not None:
                    tally.rejected += 1
                if settled is not None:
                    settled.add(key)
                continue
            data = None
        if data is None:
            if tally is not None:
                tally.fetch_failed += 1
            failed = True
            continue
        milestone = _startup_receipt(data, row, phase)
        awaiting_boot = milestone == Milestone.BOOT_REFUSED or (milestone is None and reached == Milestone.BOOT_REFUSED)
        if settled is not None and not awaiting_boot:
            settled.add(key)
        if milestone:
            if tally is not None:
                tally.receipts += 1
            highest = milestone
            failed = False
            if seen is not None:
                seen(milestone)
        elif tally is not None:
            tally.rejected += 1
    if highest is None:
        return [], failed
    if not seed_activity or (reached is not None and reached >= Milestone.FIRST_ACTIVITY):
        return [highest], failed
    return [Milestone.FIRST_ACTIVITY, highest], failed


def _final_outcome(final: _FinalProbe, milestones: list[Milestone]) -> FinalOutcome:
    tally, reached = final.tally, final.reached
    if tally is None:
        return "not-read"
    if not tally.listed:
        return "list-failed"
    if tally.fetch_failed:
        return "fetch-failed"
    if tally.rejected:
        return "rejected"
    if any(reached is None or milestone > reached for milestone in milestones):
        return "receipt-prior-unknown" if final.prior_unknown else "new-receipt"
    return "no-new-receipt"


def _live_keys(row: LaneRow, repo: str, storage: Storage) -> _LiveKeys:
    lane = lane_prefix(repo, row.run_id, row.lane_no)
    prefix = lane + LIVE_DIR
    phases = {f"{lane}{STARTUP_DIR}{phase}.json": phase for phase in STARTUP_PHASES}
    startup: dict[str, str] = {}
    sids = {s_id(item): s_id(item) for item in row.scenarios} | {item: s_id(item) for item in row.scenarios}
    pairs: dict[str, dict[str, str]] = {}
    for key in storage.list_keys(prefix):
        if key in phases:
            startup[phases[key]] = key
        elif (found := _CHECKPOINT_KEY.fullmatch(key.removeprefix(prefix))) and found[1] in sids:
            pairs.setdefault(sids[found[1]], {})[found[2]] = key
    return _LiveKeys(sids, pairs, startup)


def _checkpoint_pairs(row: LaneRow, repo: str, storage: Storage) -> tuple[dict[str, str], dict[str, dict[str, str]]]:
    sids, pairs, _ = _live_keys(row, repo, storage)
    return sids, pairs


def _fetch(storage: Storage, key: str, cap: int) -> bytes | None:
    with tempfile.TemporaryDirectory() as scratch:
        dest = Path(scratch, "object")
        return dest.read_bytes() if storage.fetch(key, dest, cap) else None


def _checkpoint_note(data: bytes | None, sids: Mapping[str, str], sid: str) -> tuple[str, str] | None:
    try:
        note = json.loads(data) if data is not None else None
    except (ValueError, RecursionError):
        return None
    if (
        not isinstance(note, dict) or note.get("result") not in SCENARIO_RESULTS or not isinstance(note.get("note"), str)
        or ("scenario" in note and (not isinstance(note["scenario"], str) or sids.get(note["scenario"]) != sid))
    ):
        return None
    return note["result"], note["note"]


def _png_ok(data: bytes) -> bool:
    if not data.startswith(_PNG_SIGNATURE):
        return False
    chunks: list[tuple[bytes, bytes]] = []
    at = len(_PNG_SIGNATURE)
    while at < len(data):
        if at + 12 > len(data):
            return False
        length, kind = struct.unpack(">I4s", data[at:at + 8])
        end = at + 12 + length
        body = data[at + 8:end - 4]
        if end > len(data) or zlib.crc32(kind + body) != int.from_bytes(data[end - 4:end], "big"):
            return False
        chunks.append((kind, body))
        at = end
    if len(chunks) < 3 or chunks[0][0] != b"IHDR" or chunks[-1][0] != b"IEND" or len(chunks[0][1]) != 13:
        return False
    width, height, depth, color, _, _, interlace = struct.unpack(">IIBBBBB", chunks[0][1])
    channels = _PNG_CHANNELS.get(color)
    if not width or not height or channels is None or depth not in (1, 2, 4, 8, 16) or interlace > 1:
        return False
    passes = _ADAM7 if interlace else ((0, 0, 1, 1),)
    expected = 0
    for x, y, dx, dy in passes:
        columns, rows = (width - x + dx - 1) // dx, (height - y + dy - 1) // dy
        if columns and rows:
            expected += rows * (1 + (columns * channels * depth + 7) // 8)
    inflate = zlib.decompressobj()
    pending = b"".join(body for kind, body in chunks if kind == b"IDAT")
    size = 0
    try:
        while pending and size <= expected:
            size += len(inflate.decompress(pending, 1 << 20))
            pending = inflate.unconsumed_tail
    except zlib.error:
        return False
    return inflate.eof and size == expected


def _entry_key(lane_id: str, entry_id: str) -> str:
    return hashlib.sha256(f"{lane_id}\0{entry_id}".encode("utf-8", errors="replace")).hexdigest()[:32]


def checkpoint_key(lane_id: str, sid: str, half: Literal["frame", "note"]) -> str:
    return _entry_key(lane_id, f"checkpoint/{sid}/{half}")


def checkpoint_keys(lane_id: str, scenarios: Sequence[str]) -> dict[str, str]:
    return {
        checkpoint_key(lane_id, s_id(item), half): qa_id(s_id(item))
        for item in scenarios for half in ("frame", "note")
    }


def _cloud_harness(row: LaneRow) -> str:
    return row.runner.removesuffix("-cloud")


class _Logged(NamedTuple):
    seq: int
    ids: set[str]
    has_browser: bool


def _logged(path: Path) -> _Logged:
    seq, ids, has_browser = 0, set(), False
    for generation in (path.with_name(path.name + ".1"), path):
        try:
            fd = os.open(generation, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
        except FileNotFoundError:
            continue
        with os.fdopen(fd, "rb") as handle:
            for line in handle:
                try:
                    record = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(record, dict):
                    continue
                if type(record.get("seq")) is int:
                    seq = max(seq, record["seq"])
                has_browser |= record.get("kind") == "browser"
                if isinstance(record.get("id"), str) and record.get("phase") != "start":
                    ids.add(record["id"])
    return _Logged(seq, ids, has_browser)


def _relay_checkpoint(
    follower: CloudRunFollower, stream: LaneStream, sid: str, frame_key: str, note_key: str,
    checkpoint: tuple[str, str] | None, image: bytes | None,
) -> bool:
    records: list[tuple[str, str, dict[str, Any]]] = []
    if checkpoint is not None:
        records.append((sid, "scenario", {"result": checkpoint[0]}))
    if image is not None:
        records.append((frame_key, "browser", {"image": image}))
    if checkpoint is not None:
        records.append((note_key, "assistant", {"text": checkpoint[1]}))
    refused = False
    for record_id, kind, fields in records:
        if follower.record_checkpoint(record_id, kind, scenario=sid, **fields):
            stream.written.add(record_id)
        else:
            refused = True
    return not refused


def _upsert_lane_telemetry(
    connection: sqlite3.Connection, row: LaneRow, repo: str, replay: telemetry.Replay, now: float,
    *, activity: str | None = None, browser: bool = False,
) -> None:
    connection.execute(
        f"""
        INSERT INTO {telemetry.TABLE} (
            job_id, bot, harness, repo, started_at, updated_at, elapsed_seconds, events, turns, tool_calls,
            files_touched, commands, test_runs, tokens_in, tokens_cached, tokens_out, steps, replay_dir, parent_job_id,
            live_activity, has_browser
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, '{{}}', 0, 0, 0, 0, 0, 0, '[]', ?, ?, ?, ?)
        ON CONFLICT(job_id) DO UPDATE SET
            updated_at = excluded.updated_at, elapsed_seconds = excluded.elapsed_seconds,
            events = excluded.events, replay_dir = excluded.replay_dir,
            live_activity = COALESCE(excluded.live_activity, {telemetry.TABLE}.live_activity),
            has_browser = COALESCE(excluded.has_browser, {telemetry.TABLE}.has_browser)
        WHERE {telemetry.TABLE}.parent_job_id = excluded.parent_job_id
        """,
        (
            row.lane_id, QA_RECIPIENT, row.runner, repo, row.started_at, now,
            max(0.0, now - row.started_at), replay.seq, str(replay.log.path.parent.absolute()), row.job_id,
            activity, 1 if browser else None,
        ),
    )


def _read_measurement(folder: Path) -> Mapping[str, object] | None:
    exploration_dir = folder / "exploration"
    path = folder / _MEASUREMENT_RECORD
    if exploration_dir.is_symlink() or path.is_symlink() or not path.is_file():
        return None
    try:
        if path.stat().st_size > qa_exploration.RECORD_CAP:
            return None
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    return data if isinstance(data, Mapping) else None


def _exploration_reset(raw: object) -> str | None:
    if not isinstance(raw, Mapping):
        return None
    reset = raw.get("reset")
    return reset if isinstance(reset, str) and reset.strip() else None


def _exploration_artifact_path_ok(raw: object) -> bool:
    if not isinstance(raw, str) or not raw or "\x00" in raw or "\\" in raw:
        return False
    canonical = canonical_path(raw)
    pure = PurePosixPath(canonical)
    return (
        not pure.is_absolute()
        and ".." not in pure.parts
        and canonical.startswith("exploration/")
        and canonical not in (qa_exploration.RECORD, _MEASUREMENT_RECORD)
    )


def _post_boot_probes(
    config: qa_exploration.Config,
    scenarios: Sequence[Scenario],
    *,
    lane_id: str,
    attempt: int,
) -> frozenset[str]:
    offered = qa_exploration.offered_probes(config, scenarios, lane=lane_id, attempt=attempt)
    requested = frozenset(qa_lane_investigation.POST_BOOT_PROBES)
    return requested if requested <= offered else frozenset()


def _read_exploration_artifact(folder: Path, root: Path, canonical: str) -> bytes | None:
    if not _exploration_artifact_path_ok(canonical):
        return None
    pure = PurePosixPath(canonical)
    current = folder
    for part in pure.parts:
        current = current / part
        if current.is_symlink():
            return None
    try:
        resolved = current.resolve(strict=True)
        if not resolved.is_relative_to(root / "exploration"):
            return None
        info = resolved.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            return None
        if info.st_size <= 0 or info.st_size > qa_exploration.RECORD_CAP:
            return None
        return resolved.read_bytes()
    except OSError:
        return None


_SELECTION_CAPTURE_KEYS = frozenset({"previous", "requested", "selected", "shown"})


def _selection_capture_ok(payload: object, obs: qa_exploration.Observation) -> bool:
    if not isinstance(payload, list) or len(payload) != 2:
        return False
    captures: list[qa_charter.Capture] = []
    for item in payload:
        if not isinstance(item, Mapping) or set(item) != _SELECTION_CAPTURE_KEYS:
            return False
        previous = item["previous"]
        requested = item["requested"]
        selected = item["selected"]
        shown = item["shown"]
        if (
            type(previous) is not str
            or not previous.strip()
            or type(requested) is not str
            or not requested.strip()
            or previous == requested
            or type(selected) is not str
            or type(shown) is not str
        ):
            return False
        captures.append(qa_charter.Capture(previous, requested, selected, shown))
    settled, refreshed = captures
    if settled.previous != refreshed.previous or settled.requested != refreshed.requested:
        return False
    expected = qa_lane_investigation.selection_observation((settled, refreshed))
    expected_steps = tuple(qa_exploration._clean(step) for step in expected.steps)
    expected_observed = qa_exploration._clean(expected.observed)
    expected_counterevidence = (
        None if expected.counterevidence is None else qa_exploration._clean(expected.counterevidence)
    )
    return (
        obs.steps == expected_steps
        and obs.observed == expected_observed
        and obs.counterevidence == expected_counterevidence
        and obs.artifacts == expected.artifacts
    )


def _usable_probe_evidence(
    obs: qa_exploration.Observation,
    raw_artifacts: Sequence[object],
    resolve_artifact: Callable[[object], str | None],
    read_artifact: Callable[[str], bytes | None] | None,
) -> bool:
    if not raw_artifacts or not obs.artifacts:
        return False
    if any(resolve_artifact(item) is None for item in raw_artifacts):
        return False
    if read_artifact is None:
        return False
    if obs.probe == qa_lane_investigation._SELECTION:
        expected_path = f"exploration/{qa_lane_investigation._SELECTION}.json"
        if obs.artifacts != (expected_path,):
            return False
        raw = read_artifact(expected_path)
        if not raw:
            return False
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return False
        return _selection_capture_ok(payload, obs)
    for path in obs.artifacts:
        raw = read_artifact(path)
        if not raw:
            return False
        if PurePosixPath(path).suffix.lower() == ".json":
            try:
                payload = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                return False
            if not isinstance(payload, (Mapping, list)) or not payload:
                return False
    return True


def post_boot_skip(
    config: qa_exploration.Config | None,
    scenarios: Sequence[Scenario],
    *,
    lane_id: str,
    kind: str,
    attempt: int,
    runner: str,
    timeout_minutes: int,
    reset: str | None,
) -> str | None:
    if config is None:
        return "not requested"
    if config.action != "read":
        return "only read exploration is supported"
    if kind != "head":
        return f"{kind} lanes do not explore"
    if type(attempt) is not int or attempt != 1:
        return "replacement lane does not repeat exploration"
    if runner not in _POST_BOOT_RUNNERS:
        return f"{runner} does not run post-boot exploration"
    if not isinstance(reset, str) or not reset.strip():
        return "fixture reset is not configured"
    if type(timeout_minutes) is not int or config.minutes * 2 > timeout_minutes:
        return "budget exceeds half the lane timeout"
    if config.minutes + qa_exploration.HANDOVER_MARGIN_MINUTES >= timeout_minutes:
        return "budget leaves no time for the required checks and Hand-over"
    if not _post_boot_probes(config, scenarios, lane_id=lane_id, attempt=attempt):
        return "no runnable probe"
    return None


def exploration_status(
    config: qa_exploration.Config | None,
    scenarios: Sequence[Scenario],
    *,
    binding: ExplorationBinding | LaneRow,
    timeout_minutes: int,
    reset: str | None,
    measurement: Mapping[str, object] | None,
    record: Mapping[str, object] | qa_exploration.Refused,
    resolve_artifact: Callable[[object], str | None],
    read_artifact: Callable[[str], bytes | None] | None = None,
) -> ExplorationStatus | None:
    if config is None:
        return None
    skip = post_boot_skip(
        config,
        scenarios,
        lane_id=binding.lane_id,
        kind=binding.kind,
        attempt=binding.attempt,
        runner=binding.runner,
        timeout_minutes=timeout_minutes,
        reset=reset,
    )
    if skip is not None:
        return ExplorationStatus("requested", skip)
    if not isinstance(measurement, Mapping):
        return ExplorationStatus("eligible", "no post-boot receipt")
    offer_status = measurement.get("offer")
    if not isinstance(offer_status, str) or not offer_status.strip():
        return ExplorationStatus("eligible", "no post-boot receipt")
    receipt = measurement.get("receipt")
    if receipt is not None:
        if not isinstance(receipt, Mapping) or not isinstance(receipt.get("binding"), Mapping):
            return ExplorationStatus("eligible", "no post-boot receipt")
        stale = _stale_binding_fields(receipt["binding"], binding)
        if stale:
            return ExplorationStatus("eligible", f"stale measurement ({', '.join(stale)})")
    if offer_status != "offered":
        reason = " ".join(qa_exploration._clean(offer_status).split())[:240]
        return ExplorationStatus("eligible", f"declined: {reason}")
    if not isinstance(receipt, Mapping):
        return ExplorationStatus("eligible", "no post-boot receipt")
    manifest = _manifest_from_receipt(receipt, binding)
    if manifest is None:
        return ExplorationStatus("eligible", "no post-boot receipt")
    if not manifest.complete:
        return ExplorationStatus("eligible", "declined: no complete environment manifest")
    statuses = {cap.name: cap.status for cap in manifest.capabilities}
    if statuses.get(caps.FIXTURES) != caps.MEASURED:
        return ExplorationStatus("eligible", "declined: fixture reset is not measured")
    allowed = _post_boot_probes(config, scenarios, lane_id=binding.lane_id, attempt=binding.attempt)
    investigation = measurement.get("investigation")
    if (
        not isinstance(investigation, Mapping)
        or type(investigation.get("artifacts_intact")) is not bool
        or type(investigation.get("actions")) is not int
        or not (0 <= investigation["actions"] <= min(config.actions, len(allowed)))
        or type(investigation.get("stopped")) is not str
        or not investigation["stopped"].strip()
        or type(investigation.get("reset_verified")) is not bool
    ):
        return ExplorationStatus("eligible", "no post-boot receipt")
    if investigation["artifacts_intact"] is False:
        return ExplorationStatus("eligible", "required proof changed during exploration")
    if isinstance(record, qa_exploration.Refused):
        return ExplorationStatus("offered", record.reason)
    if not isinstance(record, Mapping):
        return ExplorationStatus("offered", "malformed exploration record")
    parsed = qa_exploration.parse_record(
        record,
        run_id=binding.run_id,
        lane=binding.lane_no,
        commit=binding.commit,
        allowed=allowed,
        actions=config.actions,
        minutes=config.minutes,
        expected_reset=reset,
        resolve_artifact=resolve_artifact,
        deduplicate_probes=True,
    )
    if isinstance(parsed, qa_exploration.Refused):
        return ExplorationStatus("offered", parsed.reason)
    raw_observations = record.get("observations")
    assert isinstance(raw_observations, list)
    kept_raw_artifacts: dict[str, list[object]] = {}
    for entry in raw_observations:
        if not isinstance(entry, Mapping):
            continue
        raw_artifacts = entry.get("artifacts", [])
        if isinstance(raw_artifacts, list) and any(
            not _exploration_artifact_path_ok(item) for item in raw_artifacts
        ):
            return ExplorationStatus("offered", "artifact outside exploration")
        if (
            qa_exploration._parse_observation(entry, allowed, resolve_artifact) is not None
            and isinstance(raw_artifacts, list)
            and entry["probe"] not in kept_raw_artifacts
        ):
            kept_raw_artifacts[entry["probe"]] = raw_artifacts
    inv_actions = investigation["actions"]
    inv_stopped = investigation["stopped"]
    inv_reset_verified = investigation["reset_verified"]
    raw_reset = record.get("reset")
    max_observations = inv_actions - 1 if inv_stopped == "probe-error" else inv_actions
    if (
        inv_stopped not in qa_exploration._STOPPED
        or record.get("stopped") != inv_stopped
        or parsed.stopped != inv_stopped
        or parsed.dropped_over_budget > 0
        or len(parsed.observations) > max_observations
        or not isinstance(raw_reset, Mapping)
        or type(raw_reset.get("verified")) is not bool
        or raw_reset["verified"] is not inv_reset_verified
        or parsed.reset_confirmed is not inv_reset_verified
    ):
        return ExplorationStatus("offered", "exploration record disagrees with measurement")
    for obs in parsed.observations:
        if not _usable_probe_evidence(
            obs,
            kept_raw_artifacts.get(obs.probe, ()),
            resolve_artifact,
            read_artifact,
        ):
            return ExplorationStatus("offered", "missing probe evidence")
    if parsed.reset_confirmed:
        return ExplorationStatus("reset-confirmed", None, parsed)
    return ExplorationStatus("executed", "reset unconfirmed", parsed)


def _stale_binding_fields(binding: Mapping[str, object], row: LaneRow | ExplorationBinding) -> tuple[str, ...]:
    expected = (
        ("revision", row.commit),
        ("run_id", row.run_id),
        ("lane", row.lane_id),
        ("attempt", row.attempt),
        ("runner", row.runner),
        ("origin", "dispatched"),
    )
    changed = [
        name for name, want in expected
        if type(binding.get(name)) is not type(want) or binding.get(name) != want
    ]
    owner = binding.get("owner")
    owner_ok = (
        isinstance(owner, Mapping)
        and type(owner.get("pid")) is int and owner["pid"] >= 1
        and type(owner.get("started")) is int and owner["started"] >= 0
        and valid_scratch_path(owner.get("root"), row.lane_id)
    )
    if not owner_ok:
        changed.append("owner")
    return tuple(changed)


def _manifest_from_receipt(receipt: Mapping[str, object], row: LaneRow | ExplorationBinding) -> EnvironmentManifest | None:
    raw_caps = receipt.get("capabilities")
    raw_manifest = receipt.get("manifest")
    if not isinstance(raw_caps, Mapping) or not isinstance(raw_manifest, Mapping):
        return None
    if (
        raw_manifest.get("runner") != row.runner
        or raw_manifest.get("lane") != row.lane_id
        or raw_manifest.get("run_id") != row.run_id
        or raw_manifest.get("origin") != "dispatched"
        or type(raw_manifest.get("complete")) is not bool
    ):
        return None
    capabilities: list[caps.Capability] = []
    statuses: dict[str, str] = {}
    for name, entry in raw_caps.items():
        if not isinstance(name, str) or not isinstance(entry, Mapping):
            return None
        status = entry.get("status")
        if type(status) is not str or status not in (caps.MEASURED, caps.INAPPLICABLE):
            return None
        capabilities.append(caps.Capability(name, status))
        statuses[name] = status
    if set(statuses) != _RECEIPT_CAPABILITIES or raw_manifest.get("capabilities") != statuses:
        return None
    return EnvironmentManifest(
        runner=row.runner,
        lane=row.lane_id,
        run_id=row.run_id,
        capabilities=tuple(capabilities),
        optional=(),
        untestable=(),
        complete=raw_manifest["complete"],
        diagnostics=(),
        origin="dispatched",
    )


def _scenario(item: Mapping) -> Scenario:
    named = tuple(name for name in (save_name(phrase) for phrase in item.get("saves", ())) if name)
    return Scenario(
        id=s_id(item["id"]),
        criterion=item["criterion"],
        steps=(item["steps"],),
        pass_test=item["passes"],
        pack=item.get("pack") or "none",
        save=named + tuple(name for name in (AFTER_SCREENSHOT, PASS_OUTPUT) if name not in named),
        target=item.get("target"),
    )


def _in_final_intake(reason: str | None) -> bool:
    return (
        reason in FINAL_INTAKE
        or _unconfirmed_timeout_stop(reason) is not None
        or _unconfirmed_checkout_stall_stop(reason) is not None
    )


def _unconfirmed_timeout_stop(reason: str | None) -> str | None:
    if reason is None or not reason.startswith(TIMEOUT_STOP_UNCONFIRMED_PREFIX):
        return None
    return reason.removeprefix(TIMEOUT_STOP_UNCONFIRMED_PREFIX)


def _unconfirmed_checkout_stall_stop(reason: str | None) -> str | None:
    if reason is None or not reason.startswith(CHECKOUT_STALL_STOP_UNCONFIRMED_PREFIX):
        return None
    return reason.removeprefix(CHECKOUT_STALL_STOP_UNCONFIRMED_PREFIX)


def _startup_observation(runner: str, links: LaneLinks, *, omitted_for_cap: bool = False) -> StartupOffer:
    if runner == LOCAL_DOCKER_RUNNER:
        return "not-offered"
    if links.startup:
        return "requested"
    return "omitted:argument-cap" if omitted_for_cap else "not-offered"


def _checks_participating(plan: RunPlan, runner: str) -> bool:
    required = plan.qa.lane.prerequisites
    return runner != LOCAL_DOCKER_RUNNER and bool(required.executables or required.boot_files)


def _has_checks_link(links: LaneLinks) -> bool:
    return any(link.phase == CHECKS_PHASE for link in links.startup)


def _checks_summary(progress: LaneProgress, plan: RunPlan | None) -> str:
    receipt = progress.checks_receipt
    if receipt is not None:
        return (
            f"checks=recorded outcome={receipt.outcome} tools={receipt.tools} files={receipt.files}"
            f" deps={receipt.deps} setting={receipt.setting}"
        )
    never_offered = progress.startup_offer in ("omitted:argument-cap", "not-offered") or (
        plan is not None and not _checks_participating(plan, progress.attempt.runner)
    )
    return f"checks={'not-offered' if progress.checks == 'unknown' and never_offered else progress.checks}"


def _heartbeat_offer(runner: str, links: LaneLinks) -> HeartbeatOffer:
    if links.heartbeat is not None:
        return "requested"
    return "omitted:brief-size" if runner == CLAUDE_CLOUD_RUNNER else "not-offered"


def _keys(links: LaneLinks) -> str:
    return json.dumps([link.key for link in links.packs])


def _upload_links(links: LaneLinks) -> list[UploadLink]:
    checkpoints = [link for item in links.checkpoints for link in (item.image, item.note)]
    optional = [link for link in (links.heartbeat, links.telemetry) if link is not None]
    return [links.result, links.bundle, links.verdict, *checkpoints, *(item.link for item in links.startup), *optional]


def _open_count(connection: sqlite3.Connection, runner: str) -> int:
    return connection.execute(
        "SELECT COUNT(*) FROM qa_lanes WHERE runner = ? AND state IN ('launching', 'running') AND reason IS NOT ?",
        (runner, FORECAST_WAIT),
    ).fetchone()[0]


def _backoff_gate(connection: sqlite3.Connection, repo: str, runner: str, now: float) -> RequeueGate | None:
    row = connection.execute(
        """
        SELECT scope, until FROM (
            SELECT 'runner' AS scope, until, 0 AS priority FROM qa_runner_backoff WHERE runner = ? AND until > ?
            UNION ALL
            SELECT 'project' AS scope, paused_until AS until, 1 AS priority
            FROM qa_runner_failures WHERE repo = ? AND runner = ? AND paused_until > ?
        )
        ORDER BY until DESC, priority ASC
        LIMIT 1
        """,
        (runner, now, repo.lower(), runner, now),
    ).fetchone()
    return RequeueGate(scope=row[0], until=epoch.cell(row[1])) if row is not None else None


def _circuit_open(connection: sqlite3.Connection, repo: str, runner: str) -> bool:
    row = connection.execute(
        "SELECT failures FROM qa_runner_failures WHERE repo = ? AND runner = ?", (repo.lower(), runner)
    ).fetchone()
    return row is not None and row[0] >= CIRCUIT_THRESHOLD


def _backoff_reason(
    connection: sqlite3.Connection, repo: str, runner: str, gate: RequeueGate
) -> Literal["circuit-open", "backoff"]:
    if gate["scope"] == "project":
        return "circuit-open"
    circuit = connection.execute(
        "SELECT 1 FROM qa_runner_failures WHERE repo = ? AND runner = ? AND failures >= ? AND paused_until IS NULL",
        (repo.lower(), runner, CIRCUIT_THRESHOLD),
    ).fetchone()
    return "circuit-open" if circuit else "backoff"


def _format_unserved_reasons(
    reasons: Mapping[str, MoveReason], gates: Mapping[str, RequeueGate] | None = None
) -> str:
    parts = []
    for name, reason in sorted(reasons.items()):
        part = f"{name}={reason}"
        if gates is not None:
            gate = gates[name]
            until = gate["until"] if gate["until"] is not None else "unknown"
            part += f" (scope={gate['scope']}, until={until})"
        parts.append(part)
    return ", ".join(parts)


def _record_runner_moved_event(
    connection: sqlite3.Connection,
    job: Job,
    *,
    assigned: str,
    from_runner: str,
    to_runner: str,
    reason: MoveReason,
    stage: Literal["claim", "launch"],
    now: float,
    attempt: int | None = None,
    lane: int | None = None,
) -> None:
    if reason not in MOVE_REASONS:
        raise ValueError(f"unknown move reason {reason!r}")
    data: dict[str, object] = {
        "assigned": assigned, "from": from_runner, "reason": reason, "stage": stage, "to": to_runner,
    }
    if attempt is not None and lane is not None:
        data.update(policy="ordered", attempt=attempt, lane=lane)
    payload = json.dumps(data, sort_keys=True, separators=(",", ":"))
    connection.execute(
        """
        INSERT INTO job_events (job_id, repo, ticket_id, action, recipient, event, detail, recorded_at)
        VALUES (?, ?, ?, ?, ?, 'qa-runner-moved', ?, ?)
        """,
        (job.id, job.request.repo.lower(), job.request.ticket_id, job.request.action, QA_RECIPIENT, payload, now),
    )


def _unserved_observation_key(payload: Mapping) -> tuple[object, ...]:
    scopes = {name: gate["scope"] for name, gate in payload.get("gates", {}).items()}
    return payload.get("assigned"), payload.get("stage"), payload.get("reasons"), scopes


def _record_unserved_event(
    connection: sqlite3.Connection,
    job: Job,
    *,
    assigned: str,
    stage: Literal["claim", "launch"],
    now: float,
    reasons: Mapping[str, MoveReason] | None = None,
    reason: UnservedReason | None = None,
    gates: Mapping[str, RequeueGate] | None = None,
) -> bool:
    if reason is not None:
        if reason not in UNSERVED_REASONS:
            raise ValueError(f"unknown unserved reason {reason!r}")
        data: dict[str, object] = {"assigned": assigned, "reason": reason, "stage": stage}
    else:
        checked = dict(reasons or {})
        for cause in checked.values():
            if cause not in MOVE_REASONS:
                raise ValueError(f"unknown move reason {cause!r}")
        data = {"assigned": assigned, "reasons": checked, "stage": stage}
        if gates is not None:
            data["gates"] = gates
    payload = json.dumps(data, sort_keys=True, separators=(",", ":"))
    latest = connection.execute(
        """
        SELECT event, detail FROM job_events
        WHERE job_id = ? AND (event IN ('qa-unserved', 'qa-runner-moved') OR (event = 'qa-requeued' AND ?))
        ORDER BY id DESC LIMIT 1
        """,
        (job.id, gates is None),
    ).fetchone()
    if latest is not None and latest["event"] == "qa-unserved":
        if latest["detail"] == payload:
            return False
        if gates is not None:
            previous = _bounded_unserved(latest["detail"])
            if previous is not None and _unserved_observation_key(previous) == _unserved_observation_key(data):
                return False
    connection.execute(
        """
        INSERT INTO job_events (job_id, repo, ticket_id, action, recipient, event, detail, recorded_at)
        VALUES (?, ?, ?, ?, ?, 'qa-unserved', ?, ?)
        """,
        (job.id, job.request.repo.lower(), job.request.ticket_id, job.request.action, QA_RECIPIENT, payload, now),
    )
    return True


def _last_move_reason(connection: sqlite3.Connection, job_id: str, to_runner: str) -> str | None:
    rows = connection.execute(
        """
        SELECT event, detail FROM job_events
        WHERE job_id = ? AND event IN ('qa-runner-moved', 'qa-requeued')
        ORDER BY id DESC
        """,
        (job_id,),
    ).fetchall()
    for event, detail in rows:
        if event == "qa-requeued":
            return None
        try:
            payload = json.loads(detail)
        except json.JSONDecodeError:
            continue
        if isinstance(payload, Mapping) and payload.get("to") == to_runner:
            reason = payload.get("reason")
            if isinstance(reason, str) and reason in MOVE_REASONS:
                return reason
    return None


ReconciledState = Literal["terminal", "active", "unserved", "unreconciled"]
AssignmentKind = Literal["new", "retry"]


@dataclass(frozen=True)
class ReconciledJob:
    job_id: str
    run_id: str | None
    repo: str
    ticket_id: str
    head: str | None
    assignment_id: str | None
    assigned: str
    actual: str | None
    move_reason: str | None
    state: ReconciledState
    kind: AssignmentKind
    attempt: int
    unserved_reason: str | None
    unserved_reasons: Mapping[str, str]
    head_lanes: int
    regression_lanes: int
    base_check_lanes: int
    lane_retries: int

    @property
    def lane_count(self) -> int:
        return self.head_lanes + self.regression_lanes + self.base_check_lanes


@dataclass(frozen=True)
class AssignmentReconciliation:
    jobs: tuple[ReconciledJob, ...]

    def _count(self, **match: str) -> int:
        return sum(all(getattr(job, key) == value for key, value in match.items()) for job in self.jobs)

    def _lanes(self, name: str) -> int:
        return sum(getattr(job, name) for job in self.jobs)

    @property
    def total(self) -> int:
        return len(self.jobs)

    @property
    def terminal(self) -> int:
        return self._count(state="terminal")

    @property
    def active(self) -> int:
        return self._count(state="active")

    @property
    def unserved(self) -> int:
        return self._count(state="unserved")

    @property
    def unreconciled(self) -> int:
        return self._count(state="unreconciled")

    @property
    def new_assignments(self) -> int:
        return self._count(kind="new")

    @property
    def retries(self) -> int:
        return self._count(kind="retry")

    @property
    def no_lane_jobs(self) -> int:
        return sum(job.lane_count == 0 for job in self.jobs)

    @property
    def head_lanes(self) -> int:
        return self._lanes("head_lanes")

    @property
    def regression_lanes(self) -> int:
        return self._lanes("regression_lanes")

    @property
    def base_check_lanes(self) -> int:
        return self._lanes("base_check_lanes")

    @property
    def lane_retries(self) -> int:
        return self._lanes("lane_retries")

    @property
    def reconciled(self) -> bool:
        return self.unreconciled == 0


def reconcile_assignments(connection: sqlite3.Connection) -> AssignmentReconciliation:
    tables = {name for (name,) in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    rows = connection.execute(
        "SELECT id, repo, ticket_id, head, attempt, state, detail FROM jobs WHERE action = 'qa' "
        "ORDER BY created_at, rowid"
    ).fetchall()
    seen: set[tuple[str, str, str | None]] = set()
    reconciled: list[ReconciledJob] = []
    for job_id, repo, ticket_id, head, attempt, job_state, raw_detail in rows:
        detail = json.loads(job_detail.load_row(connection, job_id, raw_detail) or "{}")
        if detail.get("arm", "primary") != "primary":
            continue
        head = head or detail.get("head")
        key = (repo.lower(), str(ticket_id), head)
        repeated = key in seen
        seen.add(key)
        assignment = Assignment.of(detail.get("assignment"))
        if assignment is None:
            continue
        lanes = (
            connection.execute(
                "SELECT kind, attempt, state, runner, agent_id FROM qa_lanes WHERE job_id = ? "
                "ORDER BY started_at, rowid",
                (job_id,),
            ).fetchall()
            if "qa_lanes" in tables
            else []
        )
        run_states = (
            {state for (state,) in connection.execute("SELECT state FROM qa_runs WHERE job_id = ?", (job_id,))}
            if "qa_runs" in tables
            else set()
        )
        unserved: Mapping | None = None
        if "job_events" in tables:
            latest = connection.execute(
                """
                SELECT event, detail FROM job_events
                WHERE job_id = ? AND event IN ('qa-unserved', 'qa-runner-moved', 'qa-requeued')
                ORDER BY id DESC LIMIT 1
                """,
                (job_id,),
            ).fetchone()
            if latest is not None and latest[0] == "qa-unserved":
                unserved = _bounded_unserved(latest[1])
        if job_state == "running" or any(lane[2] in OPEN for lane in lanes):
            state: ReconciledState = "active"
        elif job_state in ("done", "failed", "cancelled") or run_states & {"reported", "cancelled", "stale"}:
            state = "terminal"
        elif job_state == "queued" and unserved is not None:
            state = "unserved"
        else:
            state = "unreconciled"
        accepted = [lane[3] for lane in lanes if lane[4]]
        actual = accepted[-1] if accepted else None
        kinds = Counter(lane[0] for lane in lanes)
        reconciled.append(ReconciledJob(
            job_id=job_id,
            run_id=detail.get("run_id"),
            repo=repo,
            ticket_id=str(ticket_id),
            head=head,
            assignment_id=assignment.assignment_id,
            assigned=assignment.selected,
            actual=actual,
            move_reason=(
                _last_move_reason(connection, job_id, actual)
                if actual is not None and actual != assignment.selected and "job_events" in tables
                else None
            ),
            state=state,
            kind="retry" if attempt > 1 or repeated else "new",
            attempt=attempt,
            unserved_reason=unserved.get("reason") if state == "unserved" else None,
            unserved_reasons=dict(unserved.get("reasons") or {}) if state == "unserved" else {},
            head_lanes=kinds["head"],
            regression_lanes=kinds["regression"],
            base_check_lanes=kinds["base-check"],
            lane_retries=sum(lane[1] > 1 for lane in lanes),
        ))
    return AssignmentReconciliation(tuple(reconciled))


def _bounded_unserved(raw: str | None) -> Mapping | None:
    try:
        payload = json.loads(raw or "")
    except json.JSONDecodeError:
        return None
    if not isinstance(payload, Mapping):
        return None
    reason = payload.get("reason")
    if isinstance(reason, str) and reason in UNSERVED_REASONS:
        return {"reason": reason}
    reasons = payload.get("reasons")
    if not isinstance(reasons, dict) or not reasons or not all(
        isinstance(cause, str) and cause in MOVE_REASONS for cause in reasons.values()
    ):
        return None
    gates = payload.get("gates", {})
    if not isinstance(gates, dict) or not gates.keys() <= reasons.keys():
        return None
    for gate in gates.values():
        if not isinstance(gate, dict) or gate.keys() - {"scope", "until"}:
            return None
        if gate.get("scope") not in get_args(GateScope):
            return None
        until = gate.get("until")
        if until is not None and (type(until) not in (int, float) or epoch.cell(until) is None):
            return None
    return payload


def requeue_decisions(connection: sqlite3.Connection, job_id: str) -> tuple[RequeueDecision, ...]:
    rows = connection.execute(
        "SELECT recorded_at, detail FROM job_events WHERE job_id = ? AND event = 'qa-unserved' ORDER BY id",
        (job_id,),
    )
    decisions = []
    for recorded_at, raw in rows:
        payload = _bounded_unserved(raw)
        if payload is None or payload.get("stage") != "launch":
            continue
        primary = payload.get("assigned")
        reasons = payload["reasons"]
        if any(name not in (*QA_RUNNERS, GEMINI_TRIAL_RUNNER) for name in (primary, *reasons)):
            continue
        saved = payload.get("gates", {})
        gates = {}
        for name in reasons:
            gate = saved.get(name, {})
            gates[name] = RequeueGate(scope=gate.get("scope", "none"), until=gate.get("until"))
        decisions.append(RequeueDecision(recorded_at, "launch", primary, reasons, gates))
    return tuple(decisions)


def _back_off(connection: sqlite3.Connection, runner: str, until: float) -> None:
    connection.execute(
        """
        INSERT INTO qa_runner_backoff (runner, until) VALUES (?, ?)
        ON CONFLICT(runner) DO UPDATE SET until = MAX(until, excluded.until)
        """,
        (runner, until),
    )


def _launch_error(rows: Sequence[LaneRow]) -> str:
    failed = [
        row.reason for row in newest(rows).values()
        if row.state in GAPS and row.reason and row.reason != BRIEF_REFUSED
        and row.reason.startswith(("launch-failed:", "launch-unresolved:"))
    ]
    return failed[-1].removeprefix("launch-failed:") if failed else "BLOCKED"


def _refused_before_launch(rows: Sequence[LaneRow]) -> bool:
    gaps = {row.reason for row in newest(rows).values() if row.state in GAPS}
    return bool(gaps) and gaps <= {BRIEF_REFUSED, UNRESOLVED_PRIOR, LANE_DRIFT}


def _unresolved_prior_launch(connection: sqlite3.Connection, job: Job, detail: Detail, now: float) -> str | None:
    # Only an earlier run of the same arm is a retry; a parallel shootout arm runs independently.
    prior = connection.execute(
        """
        SELECT qa_lanes.runner FROM qa_lanes JOIN jobs ON jobs.id = qa_lanes.job_id
        WHERE qa_lanes.reason LIKE 'launch-unresolved:%'
            AND qa_lanes.launch_called_at IS NOT NULL AND qa_lanes.launch_called_at + jobs.timeout_seconds > ?
            AND qa_lanes.run_id != ? AND lower(jobs.repo) = ? AND jobs.ticket_id = ? AND jobs.head = ?
            AND coalesce(json_extract(jobs.detail, '$.arm'), 'primary') = ?
        LIMIT 1
        """,
        (now, detail.run_id, job.request.repo.lower(), job.request.ticket_id, job.request.head, detail.arm),
    ).fetchone()
    return None if prior is None else prior[0]


def _setup_failure(rows: Sequence[LaneRow], runner: str) -> str | None:
    if not rows or not all(
        row.state in GAPS and row.reason == "launch-failed:LaunchFailed" and row.agent_id is None
        and row.runner == runner and row.setup_failure is not None
        for row in rows
    ):
        return None
    return rows[-1].setup_failure


def _runner_failed(
    connection: sqlite3.Connection, repo: str, runner: str, error: str, now: float, *, setup_failure: str | None = None
) -> None:
    repo = repo.lower()
    failures, tag = connection.execute(
        """
        INSERT INTO qa_runner_failures (repo, runner, failures, last_error, setup_failure) VALUES (?, ?, 1, ?, ?)
        ON CONFLICT(repo, runner) DO UPDATE SET
            failures = failures + 1, last_error = excluded.last_error,
            setup_failure = CASE
                WHEN setup_failure IS NOT NULL AND excluded.setup_failure IS NOT NULL
                 AND (setup_failure = ?) = (excluded.setup_failure = ?)
                THEN excluded.setup_failure
            END,
            paused_until = NULL
        RETURNING failures, setup_failure
        """,
        (repo, runner, error, setup_failure, UNRESOLVED_LAUNCH_PAUSE, UNRESOLVED_LAUNCH_PAUSE),
    ).fetchone()
    if failures < CIRCUIT_THRESHOLD:
        return
    until = now + CIRCUIT_BACKOFF_SECONDS
    if tag is None:
        _back_off(connection, runner, until)
    else:
        connection.execute(
            "UPDATE qa_runner_failures SET paused_until = ? WHERE repo = ? AND runner = ?", (until, repo, runner)
        )
    _sync_runner_attention(connection, repo, runner, now)


def _runner_recovered(connection: sqlite3.Connection, repo: str, runner: str, now: float) -> None:
    connection.execute("DELETE FROM qa_runner_failures WHERE repo = ? AND runner = ?", (repo.lower(), runner))
    _sync_runner_attention(connection, repo, runner, now)


def _stop_history(connection: sqlite3.Connection, job_id: str, lane_id: str) -> tuple[int, float, bool]:
    attempts, last, confirmed = connection.execute(
        """
        SELECT COUNT(*) FILTER (WHERE event = 'qa-stop-unconfirmed'), MAX(recorded_at),
               MAX(event = 'qa-stop-confirmed')
        FROM job_events WHERE job_id = ? AND event IN ('qa-stop-unconfirmed', 'qa-stop-confirmed')
          AND instr(detail, ?) > 0
        """,
        (job_id, f"({lane_id})"),
    ).fetchone()
    return attempts, last or 0, bool(confirmed)


def _last_checkout_stall_shadow(
    connection: sqlite3.Connection, job_id: str, lane_id: str, attempt: int,
) -> tuple[str, str] | None:
    if not has_job_events(connection):
        return None
    marker = f"({lane_id}) attempt {attempt}: "
    row = connection.execute(
        """
        SELECT detail FROM job_events
        WHERE job_id = ? AND event = ? AND instr(detail, ?) > 0
        ORDER BY id DESC LIMIT 1
        """,
        (job_id, CHECKOUT_STALL_EVENT, marker),
    ).fetchone()
    if row is None:
        return None
    _, sep, rest = str(row[0]).partition(marker)
    if not sep:
        return None
    decision, colon, reason = rest.split(" ", 1)[0].partition(":")
    return (decision, reason) if colon else None


def _sync_runner_attention(connection: sqlite3.Connection, repo: str, runner: str, now: float) -> None:
    repo = repo.lower()
    key = (repo, runner, attention.QA_RUNNER_CIRCUIT_OPEN)
    details = []
    circuit = connection.execute(
        """
        SELECT failures, last_error, setup_failure FROM qa_runner_failures
        WHERE repo = ? AND runner = ? AND failures >= ?
        """,
        (repo, runner, CIRCUIT_THRESHOLD),
    ).fetchone()
    tag = None
    if circuit:
        failures, error, tag = circuit
        if tag == UNRESOLVED_LAUNCH_PAUSE:
            details.append(
                "QA launches for this project are paused on this runner after repeated unresolved launches "
                f"({UNRESOLVED_LAUNCH_PAUSE}). Reconcile unresolved launches before retrying. "
                "A passing run clears the pause."
            )
        elif tag is not None:
            details.append(
                "QA launches for this project are paused on this runner after repeated project setup failures "
                f"({ProjectSetupFailure(tag)}). Fix the project's QA setup. A passing run clears the pause."
            )
        else:
            details.append(
                f"{runner} failed {failures} consecutive QA runs on {repo}; last error {error}; "
                f"launches paused for {CIRCUIT_BACKOFF_SECONDS}s"
            )
    for job_id, lane_id, run_id, lane_no in connection.execute(
        """
        SELECT l.job_id, l.lane_id, l.run_id, l.lane_no FROM qa_lanes l JOIN jobs j ON j.id = l.job_id
        WHERE l.runner = ? AND l.state IN ('launching', 'running')
          AND (l.reason LIKE ? OR l.reason LIKE ?) AND lower(j.repo) = ?
        ORDER BY l.started_at, l.lane_no
        """,
        (runner, TIMEOUT_STOP_UNCONFIRMED_PREFIX + "%", CHECKOUT_STALL_STOP_UNCONFIRMED_PREFIX + "%", repo),
    ):
        attempts, _, confirmed = _stop_history(connection, job_id, lane_id)
        if attempts >= STOP_RETRY_BUDGET and not confirmed:
            if tag is not None:
                details.append("Check runner shutdown. An unconfirmed stop still holds capacity.")
                break
            details.append(
                f"{run_id} lane {lane_no} holds capacity after {attempts} unconfirmed stops. "
                f"Check {runner} shutdown. Retrying every {BACKOFF_SECONDS}s."
            )
    if details:
        attention.raise_flag(connection, key, " ".join(details), now)
    else:
        attention.clear_flag(connection, key)


def _restart_wait(connection: sqlite3.Connection, job_id: str, now: float) -> None:
    connection.execute(
        "UPDATE jobs SET last_activity_at = ? WHERE id = ? AND state = 'queued'", (now, job_id)
    )


def _fail_unplanned(connection: sqlite3.Connection, job_id: str, reason: str, now: float) -> None:
    connection.execute("BEGIN IMMEDIATE")
    if connection.execute(
        """
        UPDATE jobs SET state = 'failed', finished_at = ?, last_activity_at = ?, failure_handled = 0
        WHERE id = ? AND state = 'queued'
        """,
        (now, now, job_id),
    ).rowcount == 1:
        record_job_event(connection, job_id, "qa-no-plan", reason, now)
    connection.commit()


def _note_yield(connection: sqlite3.Connection, job: Job, reason: str, now: float) -> bool:
    return connection.execute(
        """
        INSERT INTO job_events (job_id, repo, ticket_id, action, recipient, event, detail, recorded_at)
        SELECT ?, ?, ?, ?, ?, 'qa-yielded', ?, ?
        WHERE NOT EXISTS (SELECT 1 FROM job_events WHERE job_id = ? AND event = 'qa-yielded' AND detail = ?)
        """,
        (job.id, job.request.repo.lower(), job.request.ticket_id, job.request.action, QA_RECIPIENT, reason, now,
         job.id, reason),
    ).rowcount == 1


def _discard_unreserved_pin(connection: sqlite3.Connection, job_id: str, run_id: str) -> None:
    connection.execute(
        """DELETE FROM job_events WHERE job_id = ? AND event = 'qa-lane-policy'
           AND NOT EXISTS (SELECT 1 FROM qa_lanes WHERE run_id = ?)""",
        (job_id, run_id),
    )


def _record_lane_policy(connection: sqlite3.Connection, job_id: str, pin: _LanePin, now: float) -> None:
    if not has_job_events(connection) or connection.execute(
        "SELECT 1 FROM job_events WHERE job_id = ? AND event = 'qa-lane-policy'", (job_id,)
    ).fetchone():
        return
    detail = {**pin.record, "cause": pin.cause, "verify": pin.verify_digest}
    del detail["schema"]
    record_job_event(
        connection, job_id, "qa-lane-policy", json.dumps(detail, separators=(",", ":"), sort_keys=True), now,
    )


def _take(connection: sqlite3.Connection, job_id: str, now: float) -> bool:
    return connection.execute(
        "UPDATE jobs SET state = 'running', last_activity_at = ? WHERE id = ? AND state = 'queued'",
        (now, job_id),
    ).rowcount == 1


def _reserve(
    connection: sqlite3.Connection,
    job: Job,
    plan: RunPlan,
    item: Slice,
    runner: str,
    *,
    attempt: int,
    now: float,
) -> None:
    commit = plan.base_commit if item.kind in _ON_BASE else plan.detail.head
    _insert(connection, (plan.detail.run_id, job.id, item.index, item.kind, json.dumps(list(item.ids)),
                         commit, plan.base_commit, runner), attempt=attempt, now=now)
    if plan.lane_pin is not None:
        _record_lane_policy(connection, job.id, plan.lane_pin, now)


def _relaunch(connection: sqlite3.Connection, row: LaneRow, now: float) -> None:
    _insert(connection, (row.run_id, row.job_id, row.slice, row.kind, json.dumps(list(row.scenarios)),
                         row.commit, row.base_commit, row.runner), attempt=2, now=now)


def _insert(connection: sqlite3.Connection, facts: tuple, *, attempt: int, now: float) -> None:
    connection.execute(
        """
        INSERT OR IGNORE INTO qa_lanes (
            lane_id, run_id, job_id, slice, kind, scenarios, commit_sha, base_commit,
            runner, state, attempt, started_at, lane_no
        )
        SELECT ?, ?, ?, ?, ?, ?, ?, ?, ?, 'launching', ?, ?, COALESCE(MAX(lane_no), 0) + 1
        FROM qa_lanes WHERE run_id = ?
        """,
        (uuid.uuid4().hex, *facts, attempt, now, facts[0]),
    )


def _set_state(
    connection: sqlite3.Connection,
    lane_id: str,
    state: str,
    reason: str | None,
    now: float,
    *,
    result: dict | None = None,
    streams: bool = False,
    setup_failure: ProjectSetupFailure | None = None,
) -> None:
    connection.execute(
        """
        UPDATE qa_lanes SET state = ?, reason = ?, result = ?, finished_at = ?, setup_failure = ?,
            activity_polls = CASE WHEN ? AND state = 'running' THEN COALESCE(activity_polls, 0)
                ELSE activity_polls END
        WHERE lane_id = ? AND state IN ('launching', 'running')
        """,
        (state, reason, None if result is None else json.dumps(result, sort_keys=True),
         now, setup_failure, streams, lane_id),
    )
