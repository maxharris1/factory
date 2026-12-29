from __future__ import annotations

import json
import math
import os
import re
import stat
import tempfile
import threading
import time
from collections import Counter, deque
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import quote

from lib import exposure, telemetry
from lib.browser_stream import FrameStore
from lib.qa_storage import Storage, StorageError, UploadLink
from lib.redact import SECRET_NAME

BATCH_VERSION = 1
BATCH_MAX_BYTES = 512 * 1024
BATCH_MAX_EVENTS = 4096
SUPPORTED_HARNESSES = frozenset({"claude", "cursor"})
BATCH_SOURCES = frozenset({"transcript", "transcript+hooks", "missing"})

_SEGMENT = r"(?:[A-Za-z0-9._-]+/)"
_BATCH_KEY = re.compile(rf"({_SEGMENT}*telemetry/a([1-9][0-9]*)/)" r"([0-9]{10})-([0-9]{10})\.jsonl")


def _positive(value: object) -> bool:
    return type(value) is int and value >= 1


def telemetry_prefix(artifact_prefix: str, attempt: int) -> str:
    if not _positive(attempt) or ".." in artifact_prefix or not re.fullmatch(_SEGMENT + "+", artifact_prefix):
        raise ValueError("invalid artifact prefix or attempt")
    return f"{artifact_prefix}telemetry/a{attempt}/"


def batch_key(prefix: str, first_seq: int, last_seq: int) -> str:
    if type(first_seq) is not int or type(last_seq) is not int or not 0 <= first_seq <= last_seq < 10**10:
        raise ValueError("invalid batch sequence range")
    return f"{prefix}{first_seq:010d}-{last_seq:010d}.jsonl"


def parse_batch_key(key: str, *, expected_prefix: str | None = None) -> tuple[int, int, int] | None:
    match = _BATCH_KEY.fullmatch(key)
    if not match or ".." in key or (expected_prefix is not None and match[1] != expected_prefix):
        return None
    try:
        attempt, first, last = map(int, match.groups()[1:])
    except ValueError:
        return None
    return (attempt, first, last) if first <= last else None


@dataclass(frozen=True)
class BatchHeader:
    v: int
    job_id: str
    attempt: int
    harness: str
    source: str
    batch: int
    first_seq: int
    last_seq: int
    final: bool
    model: str | None = field(default=None, repr=False)
    dropped: int = 0
    turns: int | None = None


@dataclass(frozen=True)
class BatchEvent:
    seq: int
    event: dict[str, Any] = field(repr=False)


@dataclass(frozen=True)
class ParsedBatch:
    key: str
    header: BatchHeader
    events: tuple[BatchEvent, ...]


@dataclass(frozen=True)
class BatchRefusal:
    key: str = field(repr=False)
    reason: str


def _validate_json(value: Any, depth: int = 0) -> None:
    if depth > 128:
        raise ValueError("excessive nesting")
    if isinstance(value, dict):
        for name, item in value.items():
            name.encode()
            _validate_json(item, depth + 1)
    elif isinstance(value, list):
        for item in value:
            _validate_json(item, depth + 1)
    elif isinstance(value, str):
        value.encode()
    elif isinstance(value, float) and not math.isfinite(value):
        raise ValueError("nonfinite number")


def _valid_header(h: BatchHeader) -> bool:
    return (
        type(h.v) is int and h.v == BATCH_VERSION
        and isinstance(h.job_id, str) and _positive(h.attempt)
        and isinstance(h.harness, str) and h.harness in SUPPORTED_HARNESSES
        and isinstance(h.source, str) and h.source in BATCH_SOURCES
        and _positive(h.batch)
        and type(h.first_seq) is int and type(h.last_seq) is int and 0 <= h.first_seq <= h.last_seq
        and isinstance(h.final, bool)
        and (h.model is None or isinstance(h.model, str) and 0 < len(h.model) <= 128)
        and type(h.dropped) is int and h.dropped >= 0
        and (h.turns is None or type(h.turns) is int and 0 <= h.turns <= 1_000_000)
    )


def parse_batch(
    key: str, raw: bytes, *, expected_job_id: str, expected_attempt: int,
    expected_harness: str | None = None, expected_prefix: str | None = None, max_bytes: int = BATCH_MAX_BYTES,
) -> ParsedBatch | BatchRefusal:
    if len(raw) > max_bytes:
        return BatchRefusal(key, "batch_too_large")
    if not raw:
        return BatchRefusal(key, "empty_payload")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return BatchRefusal(key, "invalid_utf8")

    parts = parse_batch_key(key, expected_prefix=expected_prefix)
    if parts is None:
        return BatchRefusal(key, "invalid_key")
    attempt, first, last = parts
    if not _positive(expected_attempt) or attempt != expected_attempt:
        return BatchRefusal(key, "key_attempt_mismatch")

    head, *lines = text.removesuffix("\n").split("\n", BATCH_MAX_EVENTS + 1)
    if not head.strip() or any(not line.strip() for line in lines):
        return BatchRefusal(key, "invalid_header")
    try:
        fields = json.loads(head)
        header = BatchHeader(**fields)
        _validate_json(header.model)
    except (ValueError, TypeError, RecursionError):
        return BatchRefusal(key, "invalid_header")
    if not _valid_header(header) or ("turns" in fields and header.turns is None):
        return BatchRefusal(key, "invalid_header")
    if header.job_id != expected_job_id:
        return BatchRefusal(key, "job_id_mismatch")
    if header.attempt != expected_attempt:
        return BatchRefusal(key, "attempt_mismatch")
    if expected_harness is not None and header.harness != expected_harness:
        return BatchRefusal(key, "harness_mismatch")
    if (first, last) != (header.first_seq, header.last_seq):
        return BatchRefusal(key, "key_seq_mismatch")
    if len(lines) > BATCH_MAX_EVENTS:
        return BatchRefusal(key, "too_many_events")

    events = []
    for seq, line in enumerate(lines, first):
        try:
            item = BatchEvent(**json.loads(line))
            _validate_json(item.event)
        except (ValueError, TypeError, RecursionError):
            return BatchRefusal(key, "invalid_event")
        if not _positive(item.seq) or not isinstance(item.event, dict):
            return BatchRefusal(key, "invalid_event")
        if item.seq != seq:
            return BatchRefusal(key, "header_seq_mismatch")
        events.append(item)
    if events and events[-1].seq != last:
        return BatchRefusal(key, "header_seq_mismatch")
    if not events and (first or last or not (header.final or header.source == "missing")):
        return BatchRefusal(key, "header_seq_mismatch")
    return ParsedBatch(key, header, tuple(events))


@dataclass(frozen=True)
class FinalDrain:
    events: tuple[BatchEvent, ...]
    skipped: tuple[tuple[int, int], ...]


class SeqBuffer:
    def __init__(self) -> None:
        self.next_seq = 1
        self._pending: dict[int, BatchEvent] = {}

    def push(self, events: Iterable[BatchEvent]) -> list[BatchEvent]:
        for item in events:
            if not _positive(item.seq):
                raise ValueError("invalid event sequence")
            if item.seq >= self.next_seq:
                self._pending.setdefault(item.seq, item)
        ready = []
        while self.next_seq in self._pending:
            ready.append(self._pending.pop(self.next_seq))
            self.next_seq += 1
        return ready

    def drain_final(self) -> FinalDrain:
        skipped = []
        events = []
        for seq in sorted(self._pending):
            if self.next_seq < seq:
                skipped.append((self.next_seq, seq - 1))
            events.append(self._pending.pop(seq))
            self.next_seq = seq + 1
        return FinalDrain(tuple(events), tuple(skipped))


MIN_LEARNED_VALUE_LEN = 8
SENSITIVE_FORM_FIELDS = frozenset({
    "policy", "x-amz-signature", "x-amz-credential", "x-amz-security-token", "signature", "awsaccesskeyid",
})
_SECRET_NAME = re.compile(SECRET_NAME, re.IGNORECASE)
_FORM_ASSIGNMENT = re.compile(
    r"""(?i)\b((?:x-amz-(?:signature|credential|security-token)|awsaccesskeyid|signature)(?:\\?["'])?\s*[:=]\s*"""
    r"""|policy(?:\s*=\s*|\\?["']\s*:\s*))"""
    r"""(?:\\"[^"\n]*"?|"(?:[^"\\\n]|\\.)*"?|'(?:[^'\\\n]|\\.)*'?|(?:\[redacted(?:-env)?\]|[^\s'"&,;}\])])+)"""
)


class CloudEventScrubber:
    def __init__(self) -> None:
        self._values: list[str] = []

    def learn_upload_link(self, link: UploadLink) -> None:
        self.learn_form(link.url, link.fields)

    def learn_form(self, url: str, fields: Mapping[str, str]) -> None:
        secrets = {url}
        for name, value in fields.items():
            name = name.lower()
            if name in {"key", "x-amz-algorithm", "x-amz-date"}:
                continue
            if name in SENSITIVE_FORM_FIELDS or _SECRET_NAME.fullmatch(name):
                secrets.add(value)
            if name == "x-amz-credential":
                secrets.add(value.partition("/")[0])
        values = set(self._values)
        for secret in secrets:
            if len(secret) >= MIN_LEARNED_VALUE_LEN:
                values.update((secret, quote(secret, safe=""), quote(secret), secret.replace("/", r"\/")))
        self._values = sorted(values, key=lambda s: (-len(s), s))

    def learned_env(self) -> dict[str, str]:
        return {f"CLOUD_FORM_SECRET_{i}": value for i, value in enumerate(self._values)}

    def scrub_text(self, text: str) -> str:
        """A follower restarted without the links learns their values back from where `HIDDEN` stands in stored text."""
        for value in self._values:
            text = text.replace(value, telemetry.HIDDEN)
        return _FORM_ASSIGNMENT.sub(r"\1[redacted]", text)

    def scrub_event(self, event: dict[str, Any]) -> dict[str, Any]:
        def scrub(value: Any) -> Any:
            if isinstance(value, str):
                return self.scrub_text(value)
            if isinstance(value, dict):
                return {
                    k: "[redacted]" if isinstance(v, str) and k.lower() in SENSITIVE_FORM_FIELDS else scrub(v)
                    for k, v in value.items()
                }
            if isinstance(value, list):
                return [scrub(item) for item in value]
            return value

        return scrub(event)


_HARNESS_COMMANDS = {
    "claude": ("claude", "-p", "--output-format", "stream-json", "--verbose"),
    "cursor": ("cursor-agent", "-p", "--output-format", "stream-json"),
}


class _EventStream:
    def __init__(self) -> None:
        self._changed = threading.Condition()
        self._lines: deque[bytes] = deque()
        self._reader_waits = False
        self._ended = False
        self._aborted = False

    def write(self, line: bytes) -> None:
        with self._changed:
            if not self._ended:
                self._lines.append(line)
                self._reader_waits = False
                self._changed.notify_all()

    def readline(self, size: int = -1) -> bytes:
        with self._changed:
            self._reader_waits = not self._lines
            self._changed.notify_all()
            self._changed.wait_for(lambda: self._lines or self._ended)
            if self._aborted:
                raise OSError("event stream aborted")
            return self._lines.popleft() if self._lines else b""

    def wait_consumed(self) -> None:
        with self._changed:
            self._changed.wait_for(lambda: self._reader_waits or self._ended)

    def end(self) -> None:
        with self._changed:
            self._ended = True
            self._changed.notify_all()

    def abort(self) -> None:
        """End now: the reader drops unread lines and keeps a half-streamed message out of the replay log."""
        with self._changed:
            self._lines.clear()
            self._ended = self._aborted = True
            self._changed.notify_all()


CHECKPOINT_KINDS = frozenset({"scenario", "browser", "assistant"})
CHECKPOINT_NOTE_TEXT = 400


@dataclass(frozen=True)
class _SideRecord:
    kind: str
    fields: dict[str, Any]


@dataclass
class _PriorSideRecords:
    slots: dict[int, _SideRecord] = field(default_factory=dict)
    ids: set[str] = field(default_factory=set)
    has_browser: bool = False
    activity: list[str] = field(default_factory=list)


def _scan_prior_side_records(log: telemetry.EventLog, cancel: threading.Event) -> _PriorSideRecords:
    """The checkpoint and `LaneStream` records in a replay log. Records made from batches have no `id`."""
    prior = _PriorSideRecords()
    for path in (log.rotated, log.path):
        try:
            with open(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC), "rb") as lines:
                info = os.fstat(lines.fileno())
                if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid():
                    continue
                for line in lines:
                    if cancel.is_set():
                        return prior
                    if (parsed := telemetry._parse_replay_dict(line)) is None:
                        continue
                    seq, _, record = parsed
                    kind, ident = record.get("kind"), record.get("id")
                    prior.has_browser |= kind == "browser"
                    if not isinstance(ident, str) or not ident:
                        continue
                    if kind in ("browser", "assistant"):
                        prior.ids.add(ident)
                        if "scenario" not in record and isinstance(record.get("text"), str):
                            prior.activity.append(record["text"])
                        prior.slots[seq] = _SideRecord(
                            kind, {name: value for name, value in record.items() if name not in ("seq", "ts", "kind")})
                    elif kind == "scenario" and record.get("phase") == "end":
                        prior.ids.add(ident)
        except OSError:
            continue
    return prior


def _close_logs(session: telemetry.Session) -> None:
    for log in (session.raw_log, session.replay):
        if log is not None:
            log.close()


class CloudRunFollower:
    """Feeds one cloud run's uploaded batches to the `telemetry.Session` a local run would have.

    After a worker restart a new follower reads the batches again from the first
    one; the session's deferred replay log resumes where the old one stopped.

    `defer_session_until_batch`: nothing is written until the first valid batch
    arrives, so a run that uploads none leaves no row and no replay log.

    `on_session_start`: runs once, after the session opens and before its first event is fed.

    `activity_text`: how the runner's `activity` rewrites a message, to match one `LaneStream` already logged."""

    def __init__(
        self, storage: Storage, *, connect: telemetry.Connect, database: Path, job_id: str, attempt: int, bot: str,
        repo: str, harness: str, artifact_prefix: str, log: telemetry.Log, environ: Mapping[str, str] | None = None,
        upload_links: Iterable[UploadLink] = (), poll_interval: float = 1.0, max_batch_bytes: int = BATCH_MAX_BYTES,
        max_log_bytes: int = telemetry.MAX_LOG_BYTES, background: bool = True, parent_job_id: str | None = None,
        scenarios: Iterable[str] = (), defer_session_until_batch: bool = False,
        on_session_start: Callable[[], None] | None = None, activity_text: Callable[[str], str] = str,
    ) -> None:
        if harness not in SUPPORTED_HARNESSES:
            raise ValueError("unsupported cloud harness")
        self._prefix = telemetry_prefix(artifact_prefix, attempt)
        self._storage = storage
        self._connect = connect
        self._database = database
        self._job_id = job_id
        self._attempt = attempt
        self._bot = bot
        self._repo = repo
        self._harness = harness
        self._log = log
        self._environ = os.environ if environ is None else environ
        self._poll_interval = poll_interval
        self._max_batch_bytes = max_batch_bytes
        self._max_log_bytes = max_log_bytes
        self._background = background
        self._parent_job_id = parent_job_id
        self._scenarios = tuple(scenarios)
        self._defer_session = defer_session_until_batch
        self._on_session_start = on_session_start
        self._activity_text = activity_text
        self._scrubber = CloudEventScrubber()
        for link in upload_links:
            self._scrubber.learn_upload_link(link)
        self._buffer = SeqBuffer()
        self._seen_keys: set[str] = set()
        self._dropped = 0
        self._turns: int | None = None
        self._warned: set[str] = set()
        self._ingest_lock = threading.Lock()
        self._session_lock = threading.Lock()
        self._started = False
        self._stop = threading.Event()
        self._no_new_session = False
        self._cancel_scan = threading.Event()
        self._stream = _EventStream()
        self._session: telemetry.Session | None = None
        self._frames: FrameStore | None = None
        self._checkpoint_ids: set[str] = set()
        self._side_slots: dict[int, _SideRecord] = {}
        self._held_checkpoints: list[_SideRecord] = []
        self._consumer = threading.Thread(target=self._consume, daemon=True)

    def _warn(self, detail: str) -> None:
        if detail not in self._warned:
            self._warned.add(detail)
            self._log(f"cloud telemetry for {self._job_id}: {detail}")

    def learn_upload_link(self, link: UploadLink) -> None:
        self._learn_form(link.url, link.fields)

    def learn_url(self, url: str) -> None:
        self._learn_form(url, {})

    def _learn_form(self, url: str, fields: Mapping[str, str]) -> None:
        with self._session_lock:
            self._scrubber.learn_form(url, fields)
            if self._session is not None:
                self._session.learn(self._scrubber.learned_env())

    @property
    def has_session(self) -> bool:
        return self._session is not None

    def start(self) -> bool:
        if self._started or self._stop.is_set():
            return not self._stop.is_set()
        if not telemetry.enabled(self._environ):
            return False
        if not self._defer_session and self._open_session() is None:
            return False
        self._started = True
        try:
            if self._background:
                threading.Thread(target=self._poll_until_stopped, daemon=True).start()
        except Exception as exc:
            self._warn(f"not started ({type(exc).__name__})")
            self.close()
            return False
        return True

    def _open_session(self) -> telemetry.Session | None:
        if self._no_new_session:
            return None
        environ = {name: value for name, value in self._environ.items() if name != telemetry.STATE_DIR_ENV}
        session = None
        try:
            session = telemetry.start_session(
                connect=self._connect, database=self._database, job_id=self._job_id, bot=self._bot, repo=self._repo,
                command=_HARNESS_COMMANDS[self._harness], log=self._log,
                environ=environ | self._scrubber.learned_env(), max_log_bytes=self._max_log_bytes,
                parent_job_id=self._parent_job_id, observe_only=True, defer_replay_truncate=True,
                cancel_replay_scan=self._cancel_scan,
            )
            if session is not None:
                session.stdout = None
                session.watch_scenario_receipts(self._scenarios)
                self._adopt_prior_side_records(session)
                with self._session_lock:
                    if not self._no_new_session:
                        session.learn(self._scrubber.learned_env())
                        self._session = session
                        self._consumer.start()
        except Exception as exc:
            self._warn(f"not started ({type(exc).__name__})")
            with self._session_lock:
                self._session = None
        if self._session is None:
            self._stop.set()
            if session is not None:
                _close_logs(session)
            return None
        if self._on_session_start is not None:
            try:
                self._on_session_start()
            except Exception as exc:
                self._warn(f"session start callback failed ({type(exc).__name__})")
        return session

    def _adopt_prior_side_records(self, session: telemetry.Session) -> None:
        """Re-emit an earlier writer's side records at their own seqs, so the replay log's catch-up still matches.

        A transcript message `LaneStream` already logged is not logged again, once per logged copy."""
        replay = session.replay
        if replay is None or not replay.log.pending_reset or not session._load_prior_scenarios(replay):
            return
        prior = _scan_prior_side_records(replay.log, self._cancel_scan)
        fill_scenario_slots = replay._fill_scenario_slots

        def preview(text: str) -> str:
            return replay.preview(self._scrubber.scrub_text(text)).strip()

        logged = Counter(map(preview, prior.activity))

        def already_logged(message: str) -> bool:
            text = preview(self._activity_text(message))
            if not logged[text]:
                return False
            logged[text] -= 1
            return True

        def fill_slots(now: float) -> None:
            fill_scenario_slots(now)
            while (record := self._side_slots.pop(replay.seq + 1, None)) is not None:
                if replay._emit_one(now, record.kind, **record.fields) is None:
                    return
                fill_scenario_slots(now)
            if replay.seq >= replay._catchup_seq:
                self._release_checkpoints(replay, now)

        with session._lock:
            self._checkpoint_ids |= prior.ids
            self._side_slots = prior.slots
            session._has_browser |= prior.has_browser
            replay._fill_scenario_slots = fill_slots
            replay.already_logged = already_logged
            fill_slots(session.clock())

    def _release_checkpoints(self, replay: telemetry.Replay, now: float) -> None:
        held, self._held_checkpoints = self._held_checkpoints, []
        for record in held:
            replay._emit_one(now, record.kind, **record.fields)

    def record_checkpoint(
        self, record_id: str, kind: str, *, scenario: str, result: str | None = None, text: str | None = None,
        image: bytes | None = None,
    ) -> bool:
        """Add one lane checkpoint to the session's replay, once per `record_id` and once per scenario end.

        False means it was not recorded: no session is open, the run has ended, a field is invalid or storing it failed.
        Safe from any thread; only an unknown `kind` raises."""
        if kind not in CHECKPOINT_KINDS:
            raise ValueError("unknown checkpoint kind")
        if (session := self._session) is None:
            return False
        try:
            with session._lock:
                if self._stop.is_set() or session._finished:
                    return False
                version = session._state_version
                recorded = self._record_checkpoint(session, record_id, kind, scenario, result, text, image)
                live_changed = session._state_version != version
            session._drain_replay()
            if live_changed:
                session._coalesce_live_flush()
            return recorded
        except Exception as exc:
            self._warn(f"checkpoint skipped ({type(exc).__name__})")
            return False

    def _record_checkpoint(
        self, session: telemetry.Session, record_id: str, kind: str, scenario: str, result: str | None,
        text: str | None, image: bytes | None,
    ) -> bool:
        if not (isinstance(record_id, str) and record_id and isinstance(scenario, str)
                and telemetry.SCENARIO_ID.fullmatch(scenario)):
            return False
        if record_id in self._checkpoint_ids or (kind == "scenario" and (scenario, "end") in session._scenarios):
            return True
        replay, now = session.replay, session.clock()
        fields: dict[str, Any] = {}
        if kind == "scenario":
            fields = {"id": scenario, "phase": "end"}
            if result is not None:
                fields["result"] = session.scrub(self._scrubber.scrub_text(result))
            session._scenarios.add((scenario, "end"))
        elif kind == "browser":
            if replay is not None:
                if not isinstance(image, bytes) or not image:
                    return False
                frame_id = self._frame_store(session, replay).add(
                    image, now, url="", title=scenario, action="checkpoint", key_moment=True)
                if frame_id is None:
                    return False
                fields = {"frame_id": frame_id, "url": "", "action": "checkpoint", "key_moment": True,
                          "scenario": scenario, "id": record_id}
            if not session._has_browser:
                session._has_browser = True
                session._state_version += 1
        else:
            if not isinstance(text, str):
                return False
            if replay is not None:
                note = replay.scrub(self._scrubber.scrub_text(text), CHECKPOINT_NOTE_TEXT)
                fields = {"text": note, "scenario": scenario, "id": record_id}
                summary = session.summary
                if note and summary.live is not None and summary._activity is None:
                    summary._activity = ({}, note)
                    session._state_version += 1
        self._checkpoint_ids.add(record_id)
        if replay is not None:
            if replay.seq < replay._catchup_seq:
                self._held_checkpoints.append(_SideRecord(kind, fields))
            else:
                replay.emit(now, kind, **fields)
        return True

    def _frame_store(self, session: telemetry.Session, replay: telemetry.Replay) -> FrameStore:
        if self._frames is None:
            target = telemetry.ReplayTarget(replay.log.path.parent, replay.log.shared_root)
            self._frames = FrameStore(target, session.scrub, self._warn, resume=True)
        return self._frames

    def _close_frames(self, session: telemetry.Session) -> None:
        with session._lock:
            if self._frames is not None:
                self._frames.close()

    def _consume(self) -> None:
        session = self._session
        if session is None:
            return
        raw_log = session.raw_log
        try:
            session.consume(self._stream)
        except Exception as exc:
            self._warn(f"event reader stopped ({type(exc).__name__})")
        finally:
            self._stream.end()
            if raw_log is not None:
                raw_log.close()

    def _abort_reader(self, session: telemetry.Session, timeout: float) -> None:
        """Stop the reader mid-stream. One still busy after `timeout` keeps the unlocked raw log and closes it itself."""
        session.request_finish()
        self._cancel_scan.set()
        self._stream.abort()
        if self._consumer.ident is not None:
            self._consumer.join(timeout)
        session.abandon_stream()
        if self._consumer.is_alive():
            session.raw_log = None

    def _poll_until_stopped(self) -> None:
        while not self._stop.wait(self._poll_interval):
            self.poll_once()

    @property
    def batches_read(self) -> int:
        return len(self._seen_keys)

    def poll_once(self) -> int:
        """Ingest the batches uploaded since the last poll; returns how many events reached the session."""
        with self._ingest_lock:
            if not self._started or self._stop.is_set():
                return 0
            fed = self._ingest()
        if fed:
            self.flush()
        return fed

    def _ingest(self) -> int:
        try:
            keys = self._storage.list_keys(self._prefix)
        except Exception as exc:
            self._warn(f"batch listing failed ({type(exc).__name__})")
            return 0
        found = [
            (*span, key) for key in keys
            if key not in self._seen_keys and (span := parse_batch_key(key, expected_prefix=self._prefix))
        ]
        fed = 0
        for *_, key in sorted(found):
            batch = self._fetch(key)
            if batch is None:
                continue
            session = self._session or self._open_session()
            if session is None:
                return fed
            if batch.header.model is not None:
                with session._lock:
                    if session.summary.model is None:
                        session.summary.model = exposure.reported_model(batch.header.model)
            if batch.header.source == "missing":
                self._warn("the sandbox found no transcript")
            if batch.header.turns is not None:
                self._turns = max(self._turns or 0, batch.header.turns)
            if batch.header.dropped > self._dropped:
                self._dropped = batch.header.dropped
                self._warn(f"the sandbox dropped {self._dropped} records")
            fed += self._feed(self._buffer.push(batch.events))
        return fed

    def _fetch(self, key: str) -> ParsedBatch | None:
        try:
            with tempfile.TemporaryDirectory(prefix="cloud-telemetry-") as directory:
                path = Path(directory, "batch.jsonl")
                if not self._storage.fetch(key, path, self._max_batch_bytes):
                    return None
                raw = path.read_bytes()
        except Exception as exc:
            if isinstance(exc, StorageError) and str(exc).endswith(f"more than {self._max_batch_bytes} bytes"):
                self._seen_keys.add(key)
                self._warn(f"{key} refused: batch_too_large")
            else:
                self._warn(f"{key} not fetched ({type(exc).__name__})")
            return None
        self._seen_keys.add(key)
        batch = parse_batch(
            key, raw, expected_job_id=self._job_id, expected_attempt=self._attempt, expected_harness=self._harness,
            expected_prefix=self._prefix, max_bytes=self._max_batch_bytes,
        )
        if isinstance(batch, BatchRefusal):
            self._warn(f"{key} refused: {batch.reason}")
            return None
        return batch

    def _feed(self, events: Iterable[BatchEvent]) -> int:
        fed = 0
        for fed, item in enumerate(events, 1):
            event = self._scrubber.scrub_event(item.event)
            self._stream.write(json.dumps(event, ensure_ascii=False).encode() + b"\n")
        self._stream.wait_consumed()
        return fed

    def flush(self) -> None:
        if (session := self._session) is not None:
            session.flush()

    def _ingest_rest(self) -> None:
        with self._ingest_lock:
            self._ingest()
            if self._session is None:
                return
            rest = self._buffer.drain_final()
            for first, last in rest.skipped:
                self._warn(f"events {first}-{last} never arrived")
            self._feed(rest.events)
            self._stream.end()

    def finish(self, code: int | None, reason: str | None = None, timeout: float = 5.0) -> bool:
        """End the run: ingest what is left within `timeout`, then write the final row. True once a final row stands.
        Without a session, as when no batch ever arrived, it writes nothing.

        A reader still busy at `timeout` gets up to two more seconds to stop."""
        if not self._started or self._stop.is_set():
            return self._session is not None and self._session.final_written
        self._stop.set()
        deadline = time.monotonic() + timeout
        ingest = threading.Thread(target=self._ingest_rest, daemon=True)
        try:
            ingest.start()
            ingest.join(timeout)
        except RuntimeError as exc:
            self._warn(f"last batches not read ({type(exc).__name__})")
        with self._session_lock:
            self._no_new_session = True
            session = self._session
        if session is None:
            self._cancel_scan.set()
            if ingest.is_alive():
                self._warn(f"no batch read after {timeout:g}s")
            return False
        self._consumer.join(max(0.0, deadline - time.monotonic()))
        if self._consumer.is_alive():
            self._warn(f"events still unread after {timeout:g}s")
            self._abort_reader(session, min(timeout, 2.0))
        with session._lock:
            if self._turns is not None:
                session.summary.turns = self._turns
            if self._held_checkpoints and session.replay is not None:
                self._warn("the replay log never caught up; the newest checkpoints may be missing")
                self._release_checkpoints(session.replay, session.clock())
        session.finish(code, reason)
        self._close_frames(session)
        return session.final_written

    def close(self, timeout: float = 2.0) -> None:
        """Stop following without ending the run, as when the worker restarts."""
        with self._session_lock:
            if self._stop.is_set():
                return
            self._stop.set()
            self._no_new_session = True
            session = self._session
        if session is None:
            self._cancel_scan.set()
            return
        self._abort_reader(session, timeout)
        _close_logs(session)
        self._close_frames(session)
