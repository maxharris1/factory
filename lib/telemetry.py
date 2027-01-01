"""Per-job CLI telemetry: the harness's event stream, summarized (issue #93).

`orch job run` (lib/commands/job_run.py, lib/job_run.py) runs the harness
with its stdout on a pipe and hands the pipe to a `Session` here:

* `stream_flags` adds the fixed stream flags to the bot's own command:
  Claude Code (`claude -p ...`) gets `--output-format stream-json --verbose`
  and Codex (`codex exec ...`) gets `--json`. So do the bots' wrappers:
  claude-bot's `claude-harness -p ...` (#264) and codex-bot's
  `<wrapper> exec ...` (#151, right after its `exec`). A command that
  already picks an output format, or that is neither, is run as given.
  Nothing from a job row reaches the argv; the flags are constants. Each
  run logs one line, `telemetry: stream flags added|skipped (<reason>)`.
  With full telemetry, `thought_flags` also asks a streaming Claude Code
  or Codex command for readable thoughts (`--thinking-display summarized`,
  `-c model_reasoning_summary="auto"`) unless the command sets that itself.
  A remote run gets the same argv, and its stream comes back to this
  process over the follower, so its summary lands in the box's table.
* Every stdout line is appended to `<state dir>/events.jsonl` (mode 600, in
  a mode-700 directory) on the box that runs `orch job run`: the waiter's
  job directory ($ORCH_JOB_STATE_DIR), else `telemetry-<bot>/<job-id>`
  beside orch.db. The file is
  capped at MAX_LOG_BYTES: a write that would pass the cap first renames it
  to `events.jsonl.1` (replacing an older one), so at most two files are
  kept. The raw log never leaves the machine. Lines that are not JSON
  objects are also copied to this process's stdout (the waiter's run.log),
  as before; JSON events are not, so run.log stays small. One exception
  keeps a remote run's handoff (#87): the marker line that decides
  the CLI's final message (Claude Code's `result`, Codex's last
  `agent_message`) by lib/handoff_marker.py's rule is copied there, so the
  waiter on the box reads the same marker text mode would have given it.
  It is copied at the CLI's end event (`result`,
  `turn.completed`), else when the stream ends, and only once.
* Each JSON event updates a `Summary`: turns, tool calls by type, files
  touched, commands run, the last test run's pass and fail counts, tokens
  in (of which cached) and out (`tokens_unknown` 1 while the CLI has
  reported no usage, so the dashboard shows "no data", not 0, #264), cost
  when the CLI reports it, the last
  activity and the CLI's own exit reason, plus the last RECENT_STEPS steps
  (tool calls and commands with their status, and errors). A step is its
  time, kind, status and a fixed label (`command`, the harness's tool name,
  `edit <n> files`, the error kind) and the exit reason is a fixed label too:
  no command line, tool argument, pattern, path, query or error message is
  stored in these fields (#100 r10, Max: "Hide those fields in the job modal instead").
  File paths are counted. `skill_reads` (#505) names
  the pinned skill files the run read (`SkillReads`), each relative to the
  placed device's skills tree and kept only when skills/skills.lock lists
  it, so the column holds names from that closed set alone, in counters
  mode too. NULL when the run has no known skills tree or skills.lock
  cannot be read. `suite_wait_seconds` sums the waits bin/suite-slot
  reported in the run's finished shell calls, NULL when it reported none.
* The live run (#147, `LiveRun`) records the agent's task-list text,
  its current and last finished task, and its
  sub-agents' description and type. Never a prompt, a result, a summary or
  assistant text. `live_activity` prefers the live run's current task,
  else a fixed activity label with parsed test counts or a scrubbed path
  verified inside the local job checkout. Unverified paths, including
  remote paths, are omitted. `ORCH_TELEMETRY=counters` keeps the r10
  behaviour: the live run is never read and these five columns stay NULL.
* `Session.flush` writes the summary to the `job_telemetry` table in
  orch.db. `orch job run` calls it right after each job heartbeat (every
  ~15 seconds), so on that path `job_telemetry.updated_at` moves with
  `jobs.last_activity_at` (`last_seen` reads it, for the stale and health
  checks of #91 and #92). A change to live activity, the plan, sub-agents
  or attention also writes, at most once every two seconds, and a change
  that arrived during that window is written when the window ends even if
  the stream goes quiet. `Session.finish` writes once more when the harness
  exits, with the exit status and reason, and a delayed live write cannot
  replace that final row. Attention also carries `paused`, which
  `set_paused` changes and writes through the same two-second window.
* Subscription usage readings (lib/usage_readings.py, #151): the 5-hour
  and 7-day used fraction and reset time only. Claude's come from the
  `get_usage` probe at the job's start (lib/usage_probe.py, `add_usage`)
  and from each `rate_limit_event` in the stream (`parse_rate_limit_event`);
  a box Codex run's come from its own session rollout, found by the
  `thread.started` thread id and read on each flush
  (lib/codex_rollout.py); a remote one's once when the run ends
  (`add_rollout`). The other accounts signed in on the placed device are
  read on the same passes (lib/usage_probe.py) and kept apart, one bucket
  per account. Each account's readings are stored in the same transaction
  as the telemetry row, per account and device; only the device's own
  login also writes `usage_readings`.
* Tokens are the harness's own session total, cached input and helper
  agents included (#1015); the first source present wins. Claude: the sum
  over every model in the `result` event's `modelUsage`, else that event's
  `usage`, else the sum of each assistant message's usage until a result
  comes. Codex: the sum of the last `total_token_usage` of the job's own
  rollout and of each helper agent's, else the sum of each
  `turn.completed` usage; once a rollout total is in, a later turn no
  longer changes the count.
* The one value the session writes outside `job_telemetry`: the model
  Claude Code's first `system` `init` event names goes to
  `job_exposure.model` (lib/exposure.py, F-01b #1079), replacing whatever
  F-01a recorded at the job's start when it differs. A missing or malformed
  report leaves the row as it is.

Secrets: the only free text that goes into the table is the harness's tool
names (as tool call counts and step labels), the live run's texts (each
with an absolute path and the rest of the text after it cut to `[path]`,
and capped at TASK_TEXT_LIMIT) and verified relative activity paths. They are
scrubbed first (`Scrubber`): the values of the
harness's environment variables whose names look secret, and always its
ORCH_JOB_PROOF and ORCH_WORKER_TAG, are replaced,
whatever their length and however the text quotes or escapes them (each
value is matched against the text as written and as read after up to three
rounds of shell unquoting (bash's `$'...'` and `$"..."` too) or JSON, Python
and C string-escape decoding, with
quote and backslash characters ignored, so a shell-quoted
`'walrus'"'"'harbor'` and the JSON `"walrus\\u00e9harbor"` go like the plain
value; each line of a multi-line value is matched on its own), keeping
only boolean flag values such as `1` or `true` and the XDG_SESSION_* and
DESKTOP_SESSION descriptors; then
the dashboard's `redact` removes token-shaped strings, auth headers, key
assignments, URLs and email addresses, and only then is the text cut to one
short label; a text longer than SCRUB_LIMIT is hidden whole. A remote
run's tool names come from the worker, so its scrubber also learns the
harness's own environment there (after the login profile): the
start prints it as one report line before the harness (lib/remote.py
WORKER_ENV_MARK), which is never logged or copied. An API-key account's
key is in that report too; a box run's scrubber learns it from `orch job run`
before it enters the harness's environment. The profile's own stdout
goes to stderr, so the report starts the stream; text before the mark on
its line is kept, the report itself never. Until a whole report is read
the scrubber is blind and every tool name and live run text is stored as
`[redacted-env]`. Assistant text and tool output are never stored in the table. In full
telemetry mode, a private, normalized stream.jsonl beside events.jsonl
stores replay events (assistant, thinking, tool_start, tool_end, plan,
subagent, error, browser, steer), with a sequence and timestamp. Text previews are scrubbed before
being clipped to 4096 UTF-8 bytes; an assistant message is scrubbed whole and then clipped at 32 KiB
instead, and a clipped one says `cut: true`. One longer than a line the stream reads (1 Mi characters) once
its long whitespace runs are squeezed (`Scrubber.squeeze`, which never changes the scrubbed text) is hidden
whole. A browser event's URL keeps only its
scheme, host, port and path (`scrub_url`). Prompts, raw tool arguments and the
worker environment report are excluded. Like the raw log it is capped at
20 MiB per generation with one backup; only its directory is stored in the
table. lib/job_cleanup.py expires stream.jsonl and stream.jsonl.1 once the
run has been finished 14 days (ORCH_REPLAY_RETENTION_DAYS), except while
its job or wake is still active. The dashboard
(lib/dashboard_telemetry.py) shows only summaries and step labels.

ORCH_REPLAY_ROOT is an opt-in publication root for the normalized stream
(#3056). When it is set, stream.jsonl and its backup go to
`<root>/<bot>/<job-id>/` and never to the state dir. The root must be the
same string as the dashboard's DASHBOARD_REPLAY_ROOT: absolute, normalized,
free of symlinks, not $HOME or above it, and not holding the state dir. It
must be owned by root or the bot and not group or other writable. The bot
directory must exist, be owned by the bot and have mode 0750. Its group is
the publication group. The job directory is made 0750 in that group, or
reused when it already matches. Each generation is created 0600, must be a
single-link regular file, takes the publication group and only then
becomes 0640. Rotation repeats the file checks. A failed check turns replay
off for the run with one log line and stores replay_dir NULL. There is no
fallback to the state dir. The raw events.jsonl is never published.

Counters are clamped to 0..MAX_COUNT and a cost must be finite, so every
value fits a SQLite INTEGER and standard JSON. A telemetry failure (an
unwritable log, a locked database, a malformed or deeply nested event) is
one log line and never stops the job, its heartbeat or its cleanup.
`ORCH_TELEMETRY=off` turns it off: the command then runs exactly as before.
"""

from __future__ import annotations

import hashlib
import itertools
import json
import math
import os
import posixpath
import pwd
import re
import shlex
import sqlite3
import stat
import sys
import threading
import time
import urllib.parse
from collections import Counter, deque
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from contextlib import closing
from pathlib import Path
from typing import IO, Any, Literal, NamedTuple, TypeVar

from lib.handoff_marker import marker_line
from lib.job_token import PROOF_ENV
from lib.remote import TAG_ENV, WORKER_ENV_END, WORKER_ENV_MARK
from lib.codex_rollout import THREAD_ID
from lib.codex_rollout import latest as rollout_latest
from lib.codex_rollout import default_home as codex_home
from lib import account_doctor, exposure, harnesses, lane_limit, suite_slot
from lib.harnesses import StreamFlags
from lib.job_state import PROVIDER_OUTAGE, SIGNED_OUT, USAGE_LIMIT, record_job_event
from lib.machines_yml import DEFAULT_ORCH_HOST, default_account
from lib.usage_readings import parse_codex, parse_rate_limit_event, store
from lib.pricing import (  # noqa: F401
    DEFAULT_PRICING,
    effective_cost_usd,
    estimate_cost_usd,
    reported_cost,
    resolve_cost,
)
from lib.pstack_pin import ROOT as FACTORY_CHECKOUT
from lib.pstack_pin import Pin, load_pin

TABLE = "job_telemetry"
STATE_DIR_ENV = "ORCH_JOB_STATE_DIR"
TELEMETRY_ENV = "ORCH_TELEMETRY"
RAW_LOG_NAME = "events.jsonl"
REPLAY_LOG_NAME = "stream.jsonl"
REPLAY_ROOT_ENV = "ORCH_REPLAY_ROOT"
PREVIEW_BYTES = 4096
ASSISTANT_TEXT_BYTES = 32 * 1024
MAX_LOG_BYTES = 20 * 1024 * 1024
MAX_LINE_BYTES = 1024 * 1024
ASSISTANT_SCAN_CHARS = MAX_LINE_BYTES
RECENT_STEPS = 20
MAX_TOOL_TYPES = 40
LABEL_LIMIT = 40
TASK_TEXT_LIMIT = 120
ACTIVITY_LIMIT = 100
EVENT_FLUSH_SECONDS = 2.0
PLAN_ITEMS = 12
SUBAGENTS = 8
MAX_TRACKED = 200
SCRUB_LIMIT = 16 * 1024
HIDDEN = "[redacted-env]"
SCAN_BYTES = 64 * 1024
MAX_COUNT = 2**53 - 1

HARNESS_BY_BOT = {
    "cursor-bot": "cursor",
    **{driver.bot_user: driver.name for driver in harnesses.all_drivers()},
}
_OFF = frozenset({"0", "off", "no", "false"})
COUNTERS_ONLY = "counters"

Log = Callable[[str], None]
Connect = Callable[[], sqlite3.Connection]
Guard = Callable[[sqlite3.Connection], None]
Cancel = Callable[[], None]
Schedule = Callable[[float, Callable[[], None]], Cancel]

STREAM_COLUMNS = ("live_activity", "attention", "replay_dir")
USAGE_COLUMNS = ("tokens_in", "tokens_cached", "tokens_out", "tokens_unknown", "cost_usd", "cost_estimated")
COLUMNS = (
    "job_id",
    "bot",
    "harness",
    "repo",
    "started_at",
    "updated_at",
    "last_event_at",
    "finished_at",
    "elapsed_seconds",
    "events",
    "turns",
    "tool_calls",
    "files_touched",
    "commands",
    "test_runs",
    "tests_passed",
    "tests_failed",
    "tokens_in",
    "tokens_cached",
    "tokens_out",
    "cost_usd",
    "exit_code",
    "exit_reason",
    "steps",
    "plan",
    "current_task",
    "last_finished",
    "subagents",
    "tokens_unknown",
    "slot_hours_lost",
    "skill_reads",
    "suite_wait_seconds",
    "cost_estimated",
    "account",
    *STREAM_COLUMNS,
    "parent_job_id",
    "explicit_usage",
    "has_browser",
)
LIVE_RUN_COLUMNS = ("plan", "current_task", "last_finished", "subagents")
ADDED_COLUMNS = {
    **dict.fromkeys(LIVE_RUN_COLUMNS, "TEXT"),
    "tokens_unknown": "INTEGER",
    "slot_hours_lost": "REAL",
    "skill_reads": "TEXT",
    "suite_wait_seconds": "INTEGER",
    "cost_estimated": "INTEGER",
    "account": "TEXT",
    **dict.fromkeys(STREAM_COLUMNS, "TEXT"),
    "parent_job_id": "TEXT",
    "explicit_usage": "TEXT",
    "has_browser": "INTEGER",
}

DDL = f"""
CREATE TABLE IF NOT EXISTS {TABLE} (
    job_id TEXT PRIMARY KEY,
    bot TEXT NOT NULL,
    harness TEXT NOT NULL,
    repo TEXT NOT NULL,
    started_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    last_event_at REAL,
    finished_at REAL,
    elapsed_seconds REAL NOT NULL,
    events INTEGER NOT NULL,
    turns INTEGER NOT NULL,
    tool_calls TEXT NOT NULL,
    files_touched INTEGER NOT NULL,
    commands INTEGER NOT NULL,
    test_runs INTEGER NOT NULL,
    tests_passed INTEGER,
    tests_failed INTEGER,
    tokens_in INTEGER NOT NULL,
    tokens_cached INTEGER NOT NULL,
    tokens_out INTEGER NOT NULL,
    cost_usd REAL,
    exit_code INTEGER,
    exit_reason TEXT,
    steps TEXT NOT NULL,
    plan TEXT,
    current_task TEXT,
    last_finished TEXT,
    subagents TEXT,
    tokens_unknown INTEGER,
    slot_hours_lost REAL,
    skill_reads TEXT,
    suite_wait_seconds INTEGER,
    cost_estimated INTEGER,
    account TEXT,
    live_activity TEXT,
    attention TEXT,
    replay_dir TEXT,
    parent_job_id TEXT,
    explicit_usage TEXT,
    has_browser INTEGER
)
"""
INDEX = f"CREATE INDEX IF NOT EXISTS {TABLE}_updated ON {TABLE} (updated_at)"


def owner_job(columns: Collection[str], alias: str) -> str:
    """The SQL for the job a telemetry row's spend belongs to."""
    if "parent_job_id" in columns:
        return f"COALESCE({alias}.parent_job_id, {alias}.job_id)"
    return f"{alias}.job_id"


def reconcile_usage(row: dict[str, Any], explicit: str | None) -> dict[str, Any]:
    if row["tokens_unknown"] == 0 or explicit is None:
        return dict(row)
    bundle = json.loads(explicit)
    return {**row, **{name: bundle[name] for name in USAGE_COLUMNS}}


def ensure_table(connection: sqlite3.Connection) -> None:
    """Create the table, or add the newer columns (#147, #264) to an older one.

    Two runners can migrate one database at once: the one that loses the
    race gets `duplicate column name`, which means the column is there."""
    connection.execute(DDL)
    connection.execute(INDEX)
    present = {row[1] for row in connection.execute(f"PRAGMA table_info({TABLE})")}
    for name, kind in ADDED_COLUMNS.items():
        if name in present:
            continue
        try:
            connection.execute(f"ALTER TABLE {TABLE} ADD COLUMN {name} {kind}")
        except sqlite3.OperationalError as exc:
            if "duplicate column name" not in str(exc):
                raise


def last_seen(connection: sqlite3.Connection, job_id: str) -> float | None:
    """When the job's runner last wrote its telemetry summary, or None.

    None when there is no row or no table (an older database, or a job run
    with telemetry off). For liveness checks (#91, #92): the summary is
    written right after each heartbeat while the harness runs.
    """
    try:
        row = connection.execute(
            f"SELECT updated_at FROM {TABLE} WHERE job_id = ?", (job_id,)
        ).fetchone()
    except sqlite3.OperationalError:
        return None
    if row is None or row[0] is None:
        return None
    return float(row[0])


# --- the harness argv ---------------------------------------------------------


STREAM_REASONS = (
    "claude",
    "claude wrapper",
    "codex",
    "codex wrapper",
    "cursor",
    "cursor wrapper",
    "gemini",
    "gemini wrapper",
    "empty command",
    "not print mode",
    "output format already set",
    "json already set",
    "no exec subcommand",
    "wrapper does not pass harness options",
    "not a known harness",
)


def stream_flags(command: Sequence[str], bot_harness: str | None = None) -> StreamFlags:
    """The command with its stream flags added, the harness it names, and why.

    Delegates per-harness flag injection to the registered ``HarnessDriver``
    in ``lib.harnesses``. Unregistered harnesses and non-matching commands are
    returned unchanged with a fixed reason.
    """
    argv = list(command)
    if not argv:
        return StreamFlags(argv, None, False, "empty command")
    name = os.path.basename(argv[0])
    driver = harnesses.driver_for_command(name, bot_harness)
    if driver is None:
        return StreamFlags(argv, None, False, "not a known harness")
    return driver.stream_flags(argv, bot_harness)


def harness_argv(
    command: Sequence[str], bot_harness: str | None = None
) -> tuple[list[str], str | None]:
    """`stream_flags`' argv and harness."""
    flags = stream_flags(command, bot_harness)
    return flags.argv, flags.harness


def thought_flags(command: Sequence[str], harness: str) -> list[str]:
    driver = harnesses.driver_for_command(os.path.basename(command[0]), harness) if command else None
    request = getattr(driver, "thought_flags", None)
    return request(command) if callable(request) else list(command)


def stream_flags_line(flags: StreamFlags) -> str:
    """The one plain line each job logs about its stream flags (#264)."""
    return f"telemetry: stream flags {'added' if flags.added else 'skipped'} ({flags.reason})"


def enabled(environ: Mapping[str, str]) -> bool:
    return environ.get(TELEMETRY_ENV, "").strip().lower() not in _OFF


def text_enabled(environ: Mapping[str, str]) -> bool:
    """False for ORCH_TELEMETRY=counters: counters only, no live run text (#100 r10)."""
    return environ.get(TELEMETRY_ENV, "").strip().lower() != COUNTERS_ONLY


def state_dir(job_id: str, bot: str, database: Path, environ: Mapping[str, str]) -> Path:
    """Where the job's raw log goes: $ORCH_JOB_STATE_DIR (the waiter sets it to
    the job's own directory), else `telemetry-<bot>/<job-id>` beside orch.db
    (both mode 700: one directory per bot user)."""
    explicit = environ.get(STATE_DIR_ENV)
    if explicit:
        return Path(explicit)
    return Path(database).absolute().parent / f"telemetry-{bot}" / job_id


class ReplayTarget(NamedTuple):
    directory: Path
    shared_root: str | None = None
    refused: str | None = None


_REPLAY_NAME = re.compile(r"[A-Za-z0-9_-][A-Za-z0-9._-]{0,63}")
HARNESS_SESSION_ID = re.compile(r"[A-Za-z0-9._:-]{1,128}")
SCENARIO_ID = re.compile(r"(?:s|qa)-[1-9][0-9]{0,29}")
SCENARIO_PHASES = frozenset({"start", "end"})
_SCENARIO_RECEIPT = re.compile(r"(?<![\w-])(s-[1-9][0-9]{0,29})/(?:after-screenshot\.png|pass-test-output\.txt)(?![\w.-])")
_T = TypeVar("_T")
STEER_EVENT = "orch_steer"


def harness_session_id(harness: str, event: Mapping[str, object]) -> str | None:
    match harness:
        case "cursor" if event.get("type") == "system" and event.get("subtype") == "init":
            value = event.get("session_id")
        case "gemini" if event.get("event") == "init" and isinstance(event.get("init"), dict):
            value = event.get("conversation_id")
        case _:
            return None
    return value if isinstance(value, str) and HARNESS_SESSION_ID.fullmatch(value) else None


def _replay_root_refusal(root: str, private_dir: Path, environ: Mapping[str, str]) -> str | None:
    if not root.startswith("/") or "\\" in root or "\0" in root:
        return "replay root is not an absolute path"
    if any(part in ("", ".", "..") for part in root[1:].split("/")):
        return "replay root is not a normalized path"
    try:
        home = Path(environ.get("HOME") or pwd.getpwuid(os.geteuid()).pw_dir).resolve()
        private = Path(private_dir).resolve()
    except (OSError, RuntimeError, ValueError, KeyError):
        return "replay root cannot be checked against the home directory"
    path = Path(root)
    if path == home or path in home.parents:
        return "replay root is $HOME or above it"
    if private.is_relative_to(path):
        return "replay root holds the private state dir"
    return None


def replay_target(job_id: str, bot: str, private_dir: Path, environ: Mapping[str, str]) -> ReplayTarget:
    root = environ.get(REPLAY_ROOT_ENV, "")
    if not root:
        return ReplayTarget(Path(private_dir))
    refused = _replay_root_refusal(root, private_dir, environ)
    if refused is None and not all(_REPLAY_NAME.fullmatch(name) for name in (bot, job_id)):
        refused = "replay root needs a plain bot and job id"
    return ReplayTarget(Path(root, bot, job_id), root, refused)


def _reader_may(info: os.stat_result, gid: int, bits: int) -> bool:
    granted = info.st_mode >> 3 if info.st_gid == gid else info.st_mode
    return granted & bits == bits


def _check_job_dir(fd: int, gid: int, name: str) -> None:
    info = os.fstat(fd)
    if info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) & ~stat.S_ISGID != 0o750 or info.st_gid != gid:
        raise OSError(f"replay {name} directory must be owned by this user with mode 0750 and the bot directory's group")


def _make_subdir(name: str, dir_fd: int) -> bool:
    old_umask = os.umask(0o027)
    try:
        os.mkdir(name, 0o750, dir_fd=dir_fd)
        return True
    except FileExistsError:
        return False
    finally:
        os.umask(old_umask)


def _shared_job_dir(root: str, directory: Path, subdirs: tuple[str, ...] = ()) -> int:
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    euid = os.geteuid()
    fds = [os.open("/", flags)]
    try:
        for part in Path(root).parts[1:]:
            fds.append(os.open(part, flags, dir_fd=fds[-1]))
        path = [os.fstat(fd) for fd in fds]
        info = path[-1]
        if info.st_uid not in (0, euid) or info.st_mode & 0o022:
            raise OSError("replay root must be owned by root or this user and not group or other writable")
        fds.append(os.open(directory.parent.name, flags, dir_fd=fds[-1]))
        info = os.fstat(fds[-1])
        if info.st_uid != euid or stat.S_IMODE(info.st_mode) & ~stat.S_ISGID != 0o750:
            raise OSError("replay bot directory must be owned by this user with mode 0750")
        gid = info.st_gid
        if not all(_reader_may(component, gid, 0o5) for component in path):
            raise OSError("replay root and each of its parents must be readable and searchable "
                          "by the bot directory's group or others")
        try:
            os.mkdir(directory.name, 0o750, dir_fd=fds[-1])
        except FileExistsError:
            pass
        fds.append(os.open(directory.name, flags, dir_fd=fds[-1]))
        _check_job_dir(fds[-1], gid, "job")
        for sub in subdirs:
            made = _make_subdir(sub, fds[-1])
            fds.append(os.open(sub, flags, dir_fd=fds[-1]))
            if made and os.fstat(fds[-1]).st_gid != gid:
                os.fchown(fds[-1], -1, gid)
            _check_job_dir(fds[-1], gid, sub)
        return gid
    finally:
        for fd in fds:
            os.close(fd)


def _publish_fd(fd: int, gid: int, *, truncate: bool = False) -> None:
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.geteuid():
        raise OSError("replay file must be a single-link regular file owned by this user")
    os.fchmod(fd, 0o600)
    if info.st_gid != gid:
        os.fchown(fd, -1, gid)
    if truncate:
        os.ftruncate(fd, 0)
    os.fchmod(fd, 0o640)


# --- scrubbing ------------------------------------------------------------------

_SECRET_NAME = re.compile(
    r"(?i)(token|secret|passw|pwd|key|auth|credential|cookie|session|webhook|private|signature)"
)
_NOT_SECRET_NAME = re.compile(r"XDG_SESSION_\w+|DESKTOP_SESSION")
# #100 r8: what orch itself hands a run, under names that do not read as
# secret: the run's completion proof (#96) and a remote start's worker tag.
_RUN_SECRETS = frozenset({PROOF_ENV, TAG_ENV})
_FLAG_VALUES = frozenset({"0", "1", "true", "false", "yes", "no", "on", "off"})
_QUOTING = frozenset("'\"\\")
_SPACE_RUN = re.compile(r"\s+")
_LINE_BREAK = re.compile(r"\r\n|[\r\n]")
_HSPACE = re.compile(r"[^\S\r\n]+")
MESSAGE_MAX_INDENT = 32
_ESCAPES = {
    "n": "\n", "t": "\t", "r": "\r", "b": "\b", "f": "\f", "v": "\v", "a": "\a", "e": "\x1b", "E": "\x1b",
    "/": "/", "\\": "\\", "'": "'", '"': '"',
}
_HEX_WIDTH = {"x": 2, "u": 4, "U": 8}
_OCTAL = frozenset("01234567")
_HEX = frozenset("0123456789abcdefABCDEF")
_DECODE_ROUNDS = 3

Reading = list[tuple[str, int, int]]


def _escape(reading: Reading, at: int) -> tuple[str, int] | None:
    """The character the escape after a backslash, from reading[at], stands
    for and where it ends; None when it is not a string escape."""
    kind = reading[at][0]
    if kind in _ESCAPES:
        return _ESCAPES[kind], at + 1
    if kind in _OCTAL:
        end = at + 1
        while end < min(at + 3, len(reading)) and reading[end][0] in _OCTAL:
            end += 1
        return chr(int("".join(char for char, _, _ in reading[at:end]), 8)), end
    width = _HEX_WIDTH.get(kind)
    digits = "".join(char for char, _, _ in reading[at + 1 : at + 1 + (width or 0)])
    if width is None or len(digits) < width or not set(digits) <= _HEX:
        return None
    code, end = int(digits, 16), at + 1 + width
    if 0xD800 <= code < 0xDC00 and end + 1 < len(reading) and reading[end][0] == "\\":
        low = _escape(reading, end + 1)
        if low is not None and 0xDC00 <= ord(low[0]) < 0xE000:
            return chr(0x10000 + ((code - 0xD800) << 10) + ord(low[0]) - 0xDC00), low[1]
    return (chr(code), end) if code <= 0x10FFFF else None


def _unescape(reading: Reading) -> Reading:
    """`reading` with JSON, Python and C string escapes (`\\t`, `\\u00e9`,
    surrogate pairs, `\\x41`, octal) decoded."""
    out: Reading = []
    index = 0
    while index < len(reading):
        char, start, _ = reading[index]
        escape = _escape(reading, index + 1) if char == "\\" and index + 1 < len(reading) else None
        if escape is None:
            out.append(reading[index])
            index += 1
        else:
            out.append((escape[0], start, reading[escape[1] - 1][2]))
            index = escape[1]
    return out


def _unshell(reading: Reading) -> Reading:
    """`reading` as the shell reads its words: quotes dropped, single-quoted
    text literal, and backslash escapes read as the character they escape.
    Bash's `$'...'` keeps its escapes for a later `_unescape` round, and
    `$"..."` reads as `"..."`."""
    out: Reading = []
    quote = None
    index = 0
    while index < len(reading):
        char, start, _ = reading[index]
        escaped = index + 1 < len(reading) and (quote is None or reading[index + 1][0] in '"\\$`')
        if quote is None and char == "$" and index + 1 < len(reading) and reading[index + 1][0] in "'\"":
            quote = "$'" if reading[index + 1][0] == "'" else '"'
            index += 2
            continue
        if quote == "$'":
            if char == "\\" and index + 1 < len(reading):
                out += reading[index : index + 2]
                index += 2
                continue
            if char == "'":
                quote = None
            else:
                out.append(reading[index])
        elif quote == "'":
            if char == "'":
                quote = None
            else:
                out.append(reading[index])
        elif char == "\\" and escaped:
            out.append((reading[index + 1][0], start, reading[index + 1][2]))
            index += 1
        elif char == quote:
            quote = None
        elif quote is None and char in "'\"":
            quote = char
        else:
            out.append(reading[index])
        index += 1
    return out


def _unquote(reading: Reading) -> Reading:
    """`reading` without quote characters, so an escape split by quoting (`\\''t`) reads whole."""
    return [item for item in reading if item[0] not in "'\""]


def _readings(text: str) -> list[Reading]:
    """`text` as written, and as read after each mix of up to _DECODE_ROUNDS
    rounds of string-escape decoding, shell unquoting and dropping quotes:
    one (character, start, end) per character read, with the run of `text`
    it came from."""
    written: Reading = [(char, index, index + 1) for index, char in enumerate(text)]
    readings, frontier, seen = [written], [written], {text}
    for _ in range(_DECODE_ROUNDS):
        decoded = []
        for reading in frontier:
            for step in (_unescape, _unshell, _unquote):
                read = step(reading)
                key = "".join(char for char, _, _ in read)
                if key not in seen:
                    seen.add(key)
                    decoded.append(read)
        readings += decoded
        frontier = decoded
    return readings


def _extract_hidden_spans(candidate: str, target: str, *, prefix_only: bool = False) -> list[str]:
    if HIDDEN not in target:
        return []
    parts = target.split(HIDDEN)
    if len(parts) > 9 or any(not part for part in parts[1:-1]):
        return []
    if not candidate.startswith(parts[0]):
        return []
    pos = len(parts[0])
    if prefix_only:
        end_limit = len(candidate)
        anchors = parts[1:] if parts[-1] else parts[1:-1]
    else:
        tail = parts[-1]
        if tail:
            if not candidate.endswith(tail):
                return []
            end_limit = len(candidate) - len(tail)
        else:
            end_limit = len(candidate)
        if end_limit < pos:
            return []
        anchors = parts[1:-1]
    spans: list[str] = []
    for anchor in anchors:
        found = candidate.find(anchor, pos, end_limit)
        if found < 0 or candidate.find(anchor, found + 1, end_limit) >= 0:
            return []
        spans.append(candidate[pos:found])
        pos = found + len(anchor)
    if not prefix_only:
        spans.append(candidate[pos:end_limit])
    return [
        stripped
        for span in spans
        if (stripped := span.strip()) and "[redacted" not in stripped and "[path]" not in stripped
    ]


class Scrubber:
    """One short, secret-free line from any text that may leave the machine.

    A blind scrubber does not yet know the environment the text comes from
    (a remote worker's, until `learn`), so it hides every text whole."""

    def __init__(self, environ: Mapping[str, str], *, blind: bool = False):
        from lib.redact import redact

        self._redact = redact
        self._values: list[str] = []
        self.space_run = 0
        self._prior_redacted: dict[tuple[str, int, bool], str] = {}
        self.learn(environ)
        self.blind = blind

    def learn(self, environ: Mapping[str, str]) -> None:
        """Also replace the secret values of `environ`, and stop being blind."""
        values = {
            value.strip()
            for name, value in environ.items()
            if value.strip()
            and (
                name in _RUN_SECRETS
                or (
                    value.strip().lower() not in _FLAG_VALUES
                    and _SECRET_NAME.search(name)
                    and not _NOT_SECRET_NAME.fullmatch(name)
                )
            )
        }
        lines = {line.strip() for value in values for line in value.splitlines() if line.strip()}
        bare = {"".join(char for char in value if char not in _QUOTING) for value in values | lines}
        self._set_values(bare | set(self._values))
        self.blind = False

    def _add_redacted_values(self, values: Collection[str]) -> bool:
        cleaned = {
            stripped
            for value in values
            if isinstance(value, str)
            and (stripped := value.strip())
            and stripped.lower() not in _FLAG_VALUES
        }
        if not cleaned:
            return False
        lines = {line.strip() for value in cleaned for line in value.splitlines() if line.strip()}
        bare = {
            item
            for value in cleaned | lines
            if (item := "".join(char for char in value if char not in _QUOTING))
            and item.lower() not in _FLAG_VALUES
        }
        if not bare:
            return False
        existing = set(self._values)
        if bare <= existing:
            return False
        self._set_values(existing | bare)
        return True

    def _set_values(self, values: Collection[str]) -> None:
        self._values = sorted(values, key=len, reverse=True)
        self.space_run = max((len(run) for value in self._values for run in _SPACE_RUN.findall(value)), default=0)

    def squeeze(self, text: str) -> str:
        """`text` with each whitespace run longer than any a secret holds cut to its first `space_run + 1` and
        last `space_run` characters: no secret spans the run either way, and scrubbing reads every run as one space."""
        keep = self.space_run
        return _SPACE_RUN.sub(
            lambda run: run[0] if len(run[0]) <= 2 * keep + 1 else run[0][: keep + 1] + run[0][len(run[0]) - keep :],
            text,
        )

    def _squeeze_hrun(self, run: str, front: int) -> str:
        keep = self.space_run
        return run if len(run) <= front + keep else run[:front] + (run[len(run) - keep :] if keep else "")

    def _squeeze_message_run(self, run: str, *, at_line_start: bool) -> str:
        keep, indent_front = self.space_run, max(self.space_run + 1, MESSAGE_MAX_INDENT)
        if "\n" not in run and "\r" not in run:
            return self._squeeze_hrun(run, indent_front if at_line_start else keep + 1)
        last_nl = max(run.rfind("\n"), run.rfind("\r"))
        lead, rest = run[: last_nl + 1], run[last_nl + 1 :]
        s_after = self._squeeze_hrun(rest, indent_front)
        if keep == 0:
            breaks = min(len(_LINE_BREAK.findall(lead)), 2)
            return ("\n" * (breaks - 1) + "\r" if not rest and lead.endswith("\r") else "\n" * breaks) + s_after
        if len(lead) <= 2 * keep + 1:
            return lead + s_after
        prefix, tail = lead[: keep + 1], lead[-keep:]
        mid = "\n" if len(_LINE_BREAK.findall(prefix + tail)) < min(len(_LINE_BREAK.findall(lead)), 2) else ""
        return prefix + mid + tail + s_after

    def squeeze_message(self, text: str, *, at_line_start: bool = True) -> str:
        """`squeeze` for assistant messages: bounds padding runs while keeping line breaks, blank lines and indent."""
        return _SPACE_RUN.sub(lambda m: self._squeeze_message_run(m[0], at_line_start=at_line_start and m.start() == 0), text)

    def _h_extends(self, hrun: str, tail: str, front: int) -> bool:
        keep = self.space_run
        return hrun.startswith(tail) or (
            len(tail) == front + keep and len(hrun) > len(tail)
            and hrun.startswith(tail[:front]) and (not keep or tail[front:] in hrun[front + 1 :])
        )

    def _run_extends_squeezed(self, run: str, tail: str, *, at_line_start: bool) -> bool:
        keep, indent_front = self.space_run, max(self.space_run + 1, MESSAGE_MAX_INDENT)
        if "\n" not in tail and "\r" not in tail:
            m = _LINE_BREAK.search(run)
            return self._h_extends(run[: m.start() if m else len(run)], tail, indent_front if at_line_start else keep + 1)
        if "\n" not in run and "\r" not in run:
            return False
        t_last = max(tail.rfind("\n"), tail.rfind("\r"))
        t_before, t_after = tail[: t_last + 1], tail[t_last + 1 :]
        target_nls, breaks_iter = min(len(_LINE_BREAK.findall(t_before)), 2), _LINE_BREAK.finditer(run)
        first_break = next(breaks_iter)
        if keep == 0:
            start = 0 if target_nls == 1 else first_break.end()
            if not t_after:
                return ("\r" if t_before.endswith("\r") else "\n") in run[start:]
            return re.search(r"(?:\r\n|[\r\n])" + re.escape(t_after), run[start:]) is not None
        if not run.startswith(t_before[: min(len(t_before), keep + 1)]):
            return False
        def after_ok(end: int) -> bool:
            m = _LINE_BREAK.search(run, end) if t_after else None
            return not t_after or self._h_extends(run[end : m.start() if m else len(run)], t_after, indent_front)
        if len(t_before) <= 2 * keep + 1 and run.startswith(t_before) and after_ok(len(t_before)):
            return True
        if len(t_before) < 2 * keep + 1 or len(run) <= 2 * keep + 1:
            return False
        suffix_k, second_break = t_before[-keep:], next(breaks_iter, None)
        if target_nls == 1:
            hi = second_break.start() if second_break else len(run)
            return any(
                2 * keep + 1 < end <= hi and run.endswith(suffix_k, 0, end) and after_ok(end)
                for end in (first_break.start() + 1, first_break.end())
            )
        if second_break is None:
            return False
        min_end, pos = max(2 * keep + 2, second_break.start() + 1), max(second_break.start() + 1 - keep, keep + 1)
        while (idx := run.find(suffix_k, pos)) >= 0:
            if idx + keep >= min_end and after_ok(idx + keep):
                return True
            pos = idx + 1
        return False

    def _scrub_core(self, text: str, limit: int, *, preserve_lines: bool = False) -> str:
        if self.blind or len(text) > max(limit, SCRUB_LIMIT):
            return HIDDEN
        cut = self._cut(text)
        return _clip(self._redact(_normalize_message(cut) if preserve_lines else " ".join(cut.split())), limit)

    def _format_core(self, text: str, limit: int, cut_paths: bool, *, preserve_lines: bool = False) -> str:
        scrubbed = self._scrub_core(text, limit, preserve_lines=preserve_lines)
        return cut_host_paths(scrubbed) if cut_paths else scrubbed

    def __call__(self, value: object, limit: int = LABEL_LIMIT) -> str:
        text = str(value)
        override = self._prior_redacted.get((text, limit, False))
        return self._scrub_core(text if override is None else override, limit)

    def scrub_message(self, value: object, limit: int = ASSISTANT_SCAN_CHARS) -> str:
        return self._scrub_core(str(value), limit, preserve_lines=True)

    def scrub_live(self, value: object, limit: int = TASK_TEXT_LIMIT) -> str:
        text = str(value)
        override = self._prior_redacted.get((text, limit, True))
        return self._format_core(text if override is None else override, limit, True)

    def learn_prior_redaction(
        self,
        raw: str,
        prior: str,
        *,
        limit: int = TASK_TEXT_LIMIT,
        cut_paths: bool = True,
        store_override: bool = True,
        preserve_lines: bool = False,
    ) -> bool:
        if not raw or HIDDEN not in prior:
            return False
        target = self._format_core(prior, limit, cut_paths, preserve_lines=preserve_lines)
        learned = False
        if target != HIDDEN and HIDDEN in target:
            clipped = target.endswith("…")
            match_target = target[:-1] if clipped else target
            cand_base = self._scrub_core(raw, SCRUB_LIMIT if clipped else limit, preserve_lines=preserve_lines)
            cand = cut_host_paths(cand_base) if (cut_paths and "[path]" in match_target) else cand_base
            learned = self._add_redacted_values(_extract_hidden_spans(cand, match_target, prefix_only=clipped))
        if store_override:
            current = self._format_core(raw, limit, cut_paths, preserve_lines=preserve_lines)
            if current != target:
                key = (raw, limit, cut_paths)
                if self._prior_redacted.get(key) != target:
                    self._prior_redacted[key] = target
                    _drop_oldest(self._prior_redacted, MAX_TRACKED * 4)
                    learned = True
        return learned

    def _cut(self, text: str) -> str:
        """Replace every run of `text` that reads as a secret, as written or
        decoded (`_readings`) and with quoting ignored, together with the
        quoting around it: `'walrus'"'"'harbor'` and the JSON
        `"walrus\\u00e9harbor"` go as surely as `walrus'harbor`. A secret made
        only of quoting (`\\`) reads as the empty string, so it takes every
        run of quoting with it."""
        if not self._values:
            return text
        hidden = [False] * len(text)
        for reading in _readings(text):
            kept = [(start, end) for char, start, end in reading if char not in _QUOTING]
            bare = "".join(char for char, _, _ in reading if char not in _QUOTING)
            for secret in self._values:
                found = bare.find(secret)
                while found >= 0:
                    after = found + len(secret)
                    first = kept[found - 1][1] if found else 0
                    last = kept[after][0] if after < len(kept) else len(text)
                    hidden[first:last] = [True] * (last - first)
                    found = bare.find(secret, max(after, found + 1))
        return "".join(
            "[redacted-env]" if gone else "".join(char for char, _ in run)
            for gone, run in itertools.groupby(zip(text, hidden), key=lambda pair: pair[1])
        )


def _normalize_message(text: str) -> str:
    """Keep Markdown line breaks, single blank lines and bounded leading indent while collapsing inline runs."""
    lines: list[str] = []
    blank = False
    for raw in _LINE_BREAK.split(text):
        stripped = raw.rstrip()
        if not stripped:
            blank = blank or bool(lines)
            continue
        if blank:
            lines.append("")
            blank = False
        body = stripped.lstrip()
        indent = "".join("    " if ch == "\t" else " " for ch in stripped[: len(stripped) - len(body)])[:MESSAGE_MAX_INDENT]
        lines.append(indent + _HSPACE.sub(" ", body))
    return "\n".join(lines)


def _clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


_WEB_SCHEMES = frozenset({"http", "https", "ws", "wss"})


def scrub_url(scrub: Scrubber, url: str) -> str:
    """The host and the path are scrubbed apart: `redact` would hide a whole URL."""
    if scrub.blind:
        return HIDDEN
    try:
        parts = urllib.parse.urlsplit(url)
        port = parts.port
    except ValueError:
        return HIDDEN
    scheme = parts.scheme.lower()
    if scheme in _WEB_SCHEMES:
        host = parts.hostname or ""
        host = f"[{host}]" if ":" in host else host
        place = scrub(host, TASK_TEXT_LIMIT) + ("" if port is None else f":{port}")
        text = f"{scheme}://{place}" + (scrub(parts.path, TASK_TEXT_LIMIT) if parts.path else "")
    elif scheme == "about":
        text = f"about:{scrub(parts.path, TASK_TEXT_LIMIT)}"
    elif scheme:
        text = f"{scheme}:"
    else:
        return HIDDEN
    return _clip(text, TASK_TEXT_LIMIT)


BROWSER_DETAIL_LIMIT = 240
_CONTROL_CHARS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]")
_URL_QUERY = re.compile(r"(\bhttps?://[^\s?#'\"<>]*)[?#][^\s'\"<>]*", re.IGNORECASE)


def scrub_browser_detail(scrub: Scrubber, value: object) -> str | None:
    if not isinstance(value, str) or scrub.blind:
        return None
    text = scrub(value[: SCRUB_LIMIT + 1], SCRUB_LIMIT)
    text = scrub(_URL_QUERY.sub(r"\1", _CONTROL_CHARS.sub("", text)), SCRUB_LIMIT)
    text = " ".join(cut_host_paths(text).split())
    return _clip(text, BROWSER_DETAIL_LIMIT) if text else None


def worker_environ(line: bytes) -> dict[str, str] | None:
    """The environment a remote start reported (lib/remote.py WORKER_ENV_MARK),
    or None when `line` is not a whole report."""
    try:
        data = bytes.fromhex(line[len(WORKER_ENV_MARK) :].decode("ascii").strip())
    except ValueError:
        return None
    entries = data.split(b"\0")
    if entries[-2:] != [WORKER_ENV_END.encode(), b""]:
        return None
    pairs = (entry.decode("utf-8", errors="replace").partition("=") for entry in entries[:-2])
    return {name: value for name, _, value in pairs}


def clear_stuck_attention(raw: object) -> object:
    if not isinstance(raw, str):
        return raw
    try:
        data = json.loads(raw)
    except ValueError:
        return raw
    if not isinstance(data, dict):
        return raw
    data["stuck"] = False
    return json.dumps(data)


def _recompute_attention(
    raw: object,
    *,
    now: float,
    last_event_at: float | None,
    started_at: float | None,
    finished: bool,
) -> object:
    if not isinstance(raw, str):
        return raw
    try:
        data = json.loads(raw)
    except ValueError:
        return raw
    if not isinstance(data, dict):
        return raw
    last = last_event_at if last_event_at is not None else started_at
    quiet = _int(now - last) if last is not None and math.isfinite(now - last) else None
    data["quiet_seconds"] = quiet
    data["stuck"] = not finished and quiet is not None and quiet >= 90
    return json.dumps(data)


def _tool_call_total(raw: object) -> int:
    if isinstance(raw, int):
        return raw
    if not isinstance(raw, str):
        return 0
    try:
        parsed = json.loads(raw)
    except ValueError:
        return 0
    return sum(v for v in parsed.values() if isinstance(v, int)) if isinstance(parsed, dict) else 0


def _activity_reached(
    data: Mapping[str, Any],
    stored: Sequence[Any],
    *,
    totals_authoritative: bool,
    peaks: tuple[int, int, int, int],
) -> bool:
    if int(data["events"] or 0) < int(stored[7] or 0):
        return False
    if _tool_call_total(data["tool_calls"]) < _tool_call_total(stored[9]):
        return False
    if totals_authoritative:
        return True
    peak_turns, peak_in, peak_cached, peak_out = peaks
    return (
        max(int(data["turns"] or 0), peak_turns) >= int(stored[8] or 0)
        and max(int(data["tokens_in"] or 0), peak_in) >= int(stored[10] or 0)
        and max(int(data["tokens_cached"] or 0), peak_cached) >= int(stored[11] or 0)
        and max(int(data["tokens_out"] or 0), peak_out) >= int(stored[12] or 0)
    )


# --- the raw log -------------------------------------------------------------------


_HIDDEN_BYTES = HIDDEN.encode()
_MAX_PRIOR_REDACTED = 2000


class _PriorReplay(NamedTuple):
    lines: int
    total_bytes: int
    records: int
    first_seq: int
    last_seq: int
    contiguous: bool
    digest: bytes
    last_token: bytes
    current_ends_newline: bool
    redacted: dict[int, dict[str, Any]]
    open_call_ids: dict[int, str]
    scenarios: dict[int, tuple[str, str]]


class PriorScenarios(NamedTuple):
    """Scenario records an adopted run's replay already holds, by seq, and the last seq it holds."""

    slots: dict[int, tuple[str, str]]
    last_seq: int


class _PriorRow(NamedTuple):
    events: int
    plan: list[dict[str, Any]]
    current_task: str
    last_finished: str
    subagents: list[dict[str, Any]]
    live_activity: str
    steps: list[dict[str, Any]]


def _parse_json_list(raw: object) -> list[dict[str, Any]]:
    if not isinstance(raw, str) or not raw:
        return []
    try:
        parsed = json.loads(raw)
    except ValueError:
        return []
    return [item for item in parsed if isinstance(item, dict)] if isinstance(parsed, list) else []


def _parse_prior_row(row: Sequence[Any]) -> _PriorRow | None:
    events = row[1]
    if isinstance(events, bool) or not isinstance(events, int) or events <= 0:
        return None
    return _PriorRow(
        events=events,
        plan=_parse_json_list(row[2]),
        current_task=row[3] if isinstance(row[3], str) else "",
        last_finished=row[4] if isinstance(row[4], str) else "",
        subagents=_parse_json_list(row[5]),
        live_activity=row[6] if isinstance(row[6], str) else "",
        steps=_parse_json_list(row[7]),
    )


def _extract_prior_redacted(parsed: dict[str, Any]) -> tuple[str, dict[str, Any]] | None:
    kind = parsed.get("kind")
    if kind == "plan":
        plan = parsed.get("plan")
        if isinstance(plan, list) and any(
            isinstance(item, dict) and isinstance(item.get("text"), str) and HIDDEN in item["text"]
            for item in plan
        ):
            return "live", {"kind": "plan", "plan": plan}
        return None
    if kind == "subagent":
        rows = {
            column: value
            for column in ("subagents", "updates")
            if isinstance(value := parsed.get(column), list)
        }
        if any(
            isinstance(item, dict)
            and (
                (isinstance(item.get("kind"), str) and HIDDEN in item["kind"])
                or (isinstance(item.get("description"), str) and HIDDEN in item["description"])
            )
            for column in rows.values()
            for item in column
        ):
            return "live", {"kind": "subagent", **rows}
        return None
    if kind in ("tool_start", "tool_end", "error"):
        title = parsed.get("title")
        output_preview = parsed.get("output_preview")
        call_id = parsed.get("call_id")
        has_title = isinstance(title, str) and HIDDEN in title
        has_output = isinstance(output_preview, str) and HIDDEN in output_preview
        has_call_id = isinstance(call_id, str) and HIDDEN in call_id
        if has_title or has_output or has_call_id:
            return "other", {
                "kind": kind,
                "title": title if isinstance(title, str) else None,
                "output_preview": output_preview if isinstance(output_preview, str) else None,
                "call_id": call_id if isinstance(call_id, str) else None,
            }
        return None
    if kind in ("assistant", "thinking"):
        text = parsed.get("text")
        if isinstance(text, str) and HIDDEN in text:
            return "other", {"kind": kind, "text": text}
    return None


class _WriteSnapshot(NamedTuple):
    at: float
    data: dict[str, Any]
    last_event_at: float | None
    replay_pending: bool
    cutover: bool
    totals_authoritative: bool
    peaks: tuple[int, int, int, int]
    state_version: int
    snap_seq: int
    buckets: list[tuple[str, bool, list[Reading]]]
    model: str | None


def _parse_replay_dict(raw: bytes) -> tuple[int, bytes, dict[str, Any]] | None:
    try:
        parsed = json.loads(raw)
    except (ValueError, RecursionError):
        return None
    if not isinstance(parsed, dict):
        return None
    seq = parsed.get("seq")
    if isinstance(seq, bool) or not isinstance(seq, int) or seq <= 0:
        return None
    kind = parsed.get("kind")
    kind_str = kind if isinstance(kind, str) else ""
    status = parsed.get("status") if kind_str in ("tool_start", "tool_end", "error") else ""
    status_str = status if isinstance(status, str) else ""
    return seq, f"{seq}\0{kind_str}\0{status_str}\n".encode("utf-8", errors="replace"), parsed


def _parse_replay_record(raw: bytes) -> tuple[int, bytes] | None:
    parsed = _parse_replay_dict(raw)
    return None if parsed is None else (parsed[0], parsed[1])


def _prior_replay_nonempty(rotated: Path, size: int) -> bool:
    if size > 0:
        return True
    try:
        info = os.lstat(rotated)
    except OSError:
        return False
    return stat.S_ISREG(info.st_mode) and info.st_uid == os.geteuid() and info.st_size > 0


def _scan_fd_into(fd: int, state: dict[str, Any], *, cancel: threading.Event | None = None) -> bool:
    os.lseek(fd, 0, os.SEEK_SET)
    buf = b""
    while True:
        if cancel is not None and cancel.is_set():
            return False
        chunk = os.read(fd, 65536)
        if not chunk:
            break
        state["total_bytes"] += len(chunk)
        buf += chunk
        while True:
            idx = buf.find(b"\n")
            if idx < 0:
                break
            line = buf[:idx]
            buf = buf[idx + 1 :]
            state["lines"] += 1
            _record_prior_line(line, state)
    if cancel is not None and cancel.is_set():
        return False
    state["ends_newline"] = not buf
    if buf:
        state["lines"] += 1
        _record_prior_line(buf, state)
    return True


def _record_prior_line(line: bytes, state: dict[str, Any]) -> None:
    parsed_info = _parse_replay_dict(line)
    if parsed_info is None:
        return
    seq, token, parsed = parsed_info
    if state["records"] == 0:
        state["first_seq"] = seq
    elif seq != state["last_seq"] + 1:
        state["contiguous"] = False
    state["last_seq"] = seq
    state["last_token"] = token
    state["records"] += 1
    state["hash"].update(token)
    kind = parsed.get("kind")
    if kind == "scenario" and isinstance(parsed.get("id"), str) and isinstance(parsed.get("phase"), str):
        state["scenarios"][seq] = (parsed["id"], parsed["phase"])
    call_id = parsed.get("call_id")
    if isinstance(call_id, str) and call_id:
        if kind == "tool_start":
            state["open_calls"].setdefault(call_id, deque()).append(seq)
        elif kind == "tool_end":
            seqs = state["open_calls"].get(call_id)
            if seqs:
                seqs.popleft()
                if not seqs:
                    del state["open_calls"][call_id]
    if _HIDDEN_BYTES in line:
        extracted = _extract_prior_redacted(parsed)
        if extracted is not None:
            bucket, record = extracted
            if bucket == "live":
                live_map = state["redacted_live"]
                live_map[seq] = record
                _drop_oldest(live_map, _MAX_PRIOR_REDACTED)
            else:
                other_map = state["redacted_other"]
                if seq in other_map or len(other_map) < _MAX_PRIOR_REDACTED:
                    other_map[seq] = record


def _scan_prior_replay(
    rotated: Path,
    fd: int,
    *,
    cancel: threading.Event | None = None,
) -> _PriorReplay | None:
    state: dict[str, Any] = {
        "lines": 0,
        "total_bytes": 0,
        "records": 0,
        "first_seq": 0,
        "last_seq": 0,
        "contiguous": True,
        "hash": hashlib.sha256(),
        "last_token": b"",
        "ends_newline": True,
        "redacted_other": {},
        "redacted_live": {},
        "open_calls": {},
        "scenarios": {},
    }
    try:
        rot_fd = os.open(rotated, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except OSError:
        rot_fd = -1
    if rot_fd >= 0:
        try:
            info = os.fstat(rot_fd)
            if stat.S_ISREG(info.st_mode) and info.st_uid == os.geteuid():
                if not _scan_fd_into(rot_fd, state, cancel=cancel):
                    return None
        except OSError:
            pass
        finally:
            os.close(rot_fd)
    if not _scan_fd_into(fd, state, cancel=cancel):
        return None
    return _PriorReplay(
        lines=state["lines"],
        total_bytes=state["total_bytes"],
        records=state["records"],
        first_seq=state["first_seq"],
        last_seq=state["last_seq"],
        contiguous=state["contiguous"],
        digest=state["hash"].digest(),
        last_token=state["last_token"],
        current_ends_newline=state["ends_newline"],
        redacted={**state["redacted_other"], **state["redacted_live"]},
        open_call_ids={seq: cid for cid, seqs in state["open_calls"].items() for seq in seqs},
        scenarios=state["scenarios"],
    )


class EventLog:
    """Private event log with one older generation. Records start a fresh run."""

    def __init__(
        self, path: Path, *, max_bytes: int = MAX_LOG_BYTES, log: Log, records: bool = False,
        shared_root: str | None = None, whole_lines: bool = False, defer_truncate: bool = False,
        cancel_scan: threading.Event | None = None,
    ):
        self.path = path
        self.records = records
        self.shared_root = shared_root
        self._pending_reset = records and defer_truncate
        self._prior_scanned = not self._pending_reset
        self._prior_scenarios = PriorScenarios({}, 0)
        self._cancel_scan = cancel_scan or threading.Event()
        self._staged_prev: list[bytes] = []
        self._staged_curr: list[bytes] = []
        self._staged_curr_bytes = 0
        self._staged_count = 0
        self._prior: _PriorReplay | None = None
        self._match_next_seq = 0
        self._staged_hash = hashlib.sha256()
        self._gid = -1
        self.available = False
        self.max_bytes = max_bytes
        self.log = log
        self._fd = -1
        self._size = 0
        try:
            if shared_root is None:
                path.parent.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                path.parent.mkdir(mode=0o700, exist_ok=True)
            else:
                self._gid = _shared_job_dir(shared_root, path.parent)
            if records and not self._pending_reset:
                self.rotated.unlink(missing_ok=True)
            self._fd = self._open()
            self._size = os.fstat(self._fd).st_size
            if whole_lines and self._size:
                self._drop_torn_tail()
            if self._pending_reset and not _prior_replay_nonempty(self.rotated, self._size):
                self._pending_reset = False
                self._prior_scanned = True
            self.available = True
        except OSError as exc:
            self._fail(exc)

    def cancel_scan(self) -> None:
        self._cancel_scan.set()

    @property
    def pending_reset(self) -> bool:
        return self._pending_reset

    @property
    def rotated(self) -> Path:
        return self.path.with_name(self.path.name + ".1")

    def _open(self, *, truncate: bool | None = None) -> int:
        shared = self.shared_root is not None
        if truncate is None:
            truncate = self.records and not self._pending_reset
        access = os.O_RDWR if self.records and not truncate else os.O_WRONLY
        mode = (0 if shared or not truncate else os.O_TRUNC) if self.records else os.O_APPEND
        fd = os.open(self.path, access | os.O_CREAT | mode | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
        try:
            if shared:
                _publish_fd(fd, self._gid, truncate=truncate)
            else:
                os.fchmod(fd, 0o600)
        except OSError:
            os.close(fd)
            raise
        return fd

    def _drop_torn_tail(self) -> None:
        fd = os.open(self.path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
        try:
            data = os.pread(fd, self._size, 0)
        finally:
            os.close(fd)
        whole = data.rfind(b"\n") + 1
        if whole < self._size:
            os.ftruncate(self._fd, whole)
            self._size = whole

    def _write_raw(self, data: bytes) -> None:
        if self._size and self._size + len(data) > self.max_bytes:
            os.close(self._fd)
            self._fd = -1
            os.replace(self.path, self.rotated)
            self._fd = self._open(truncate=True)
            self._size = 0
        view = memoryview(data)
        while view:
            written = os.write(self._fd, view)
            if not written:
                raise OSError("short event log write")
            view = view[written:]
        self._size += len(data)

    def _ensure_prior_scanned(self) -> bool:
        if self._prior_scanned:
            return True
        prior = _scan_prior_replay(self.rotated, self._fd, cancel=self._cancel_scan)
        if prior is None:
            return False
        self._prior_scanned = True
        self._prior_scenarios = PriorScenarios(prior.scenarios, prior.last_seq if prior.records else 0)
        if prior.lines == 0 and prior.total_bytes == 0:
            self._pending_reset = False
        else:
            self._prior = prior
            self._match_next_seq = prior.first_seq
        return True

    def load_prior_state(self) -> tuple[dict[int, dict[str, Any]], dict[int, str]]:
        if not self._pending_reset or self._fd < 0:
            return {}, {}
        try:
            if not self._ensure_prior_scanned():
                return {}, {}
        except OSError as exc:
            self._fail(exc)
            return {}, {}
        if self._prior is None:
            return {}, {}
        return dict(self._prior.redacted), dict(self._prior.open_call_ids)

    def load_prior_redacted(self) -> dict[int, dict[str, Any]]:
        return self.load_prior_state()[0]

    def prior_scenarios(self) -> PriorScenarios | None:
        """Scenario markers an adopted run's log already holds; None while the scan is cancelled."""
        if self._pending_reset and self._fd >= 0:
            try:
                if not self._ensure_prior_scanned():
                    return None
            except OSError as exc:
                self._fail(exc)
        return self._prior_scenarios

    def _stage_and_check_caught_up(self, data: bytes) -> str:
        self._staged_count += 1
        prior = self._prior
        if prior is None:
            return "resume_append"
        if prior.records > 0:
            parsed = _parse_replay_record(data)
            if parsed is None:
                return "pending"
            seq, token = parsed
            if prior.contiguous:
                if seq == self._match_next_seq and seq <= prior.last_seq:
                    self._staged_hash.update(token)
                    self._match_next_seq += 1
                    if self._match_next_seq > prior.last_seq and self._staged_hash.digest() == prior.digest:
                        return "resume"
            elif seq == prior.last_seq and token == prior.last_token and self._staged_count >= prior.records:
                return "resume"
            if seq > prior.last_seq and self._staged_count > prior.records:
                return "resume_append"
            return "pending"
        if self._staged_curr_bytes and self._staged_curr_bytes + len(data) > self.max_bytes:
            self._staged_prev = self._staged_curr
            self._staged_curr = [data]
            self._staged_curr_bytes = len(data)
        else:
            self._staged_curr.append(data)
            self._staged_curr_bytes += len(data)
        return "replace" if self._staged_count >= prior.lines else "pending"

    def _resume_existing(self) -> None:
        prior = self._prior
        self._staged_prev = []
        self._staged_curr = []
        self._staged_curr_bytes = 0
        self._staged_count = 0
        self._prior = None
        end = os.lseek(self._fd, 0, os.SEEK_END)
        self._size = end
        if end > 0 and prior is not None and not prior.current_ends_newline:
            written = os.write(self._fd, b"\n")
            if written != 1:
                raise OSError("short event log write")
            self._size += 1
        self._pending_reset = False

    def _commit_staged(self) -> None:
        prev = self._staged_prev
        curr = self._staged_curr
        self._staged_prev = []
        self._staged_curr = []
        self._staged_curr_bytes = 0
        self._staged_count = 0
        self._prior = None
        self.rotated.unlink(missing_ok=True)
        os.ftruncate(self._fd, 0)
        os.lseek(self._fd, 0, os.SEEK_SET)
        self._size = 0
        for item in prev:
            self._write_raw(item)
        for item in curr:
            self._write_raw(item)
        self._pending_reset = False

    def write(self, data: bytes) -> bool:
        if self._fd < 0 or not data or (self.records and len(data) > self.max_bytes):
            return False
        try:
            if self._pending_reset:
                if not self._ensure_prior_scanned():
                    return False
                if self._pending_reset:
                    action = self._stage_and_check_caught_up(data)
                    if action == "resume":
                        self._resume_existing()
                    elif action == "resume_append":
                        self._resume_existing()
                        self._write_raw(data)
                    elif action == "replace":
                        self._commit_staged()
                    return True
            self._write_raw(data)
            return True
        except OSError as exc:
            if self._fd >= 0 and not self._pending_reset:
                try:
                    os.ftruncate(self._fd, self._size)
                except OSError:
                    pass
            self._fail(exc)
            return False

    def close(self) -> None:
        if self._fd >= 0:
            try:
                os.close(self._fd)
            except OSError:
                pass
            self._fd = -1

    def _fail(self, exc: OSError) -> None:
        self.available = False
        self.close()
        name = "replay" if self.records or self.shared_root is not None else "raw event"
        self.log(f"telemetry: {name} log off ({type(exc).__name__}: {exc.strerror or exc})")


class Replay:
    def __init__(self, log: EventLog, scrub: Scrubber, *, defer_io: bool = False):
        self.log = log
        self.scrub = scrub
        self.seq = 0
        self.pending: dict[str, str | None] = {}
        self.thinking_pending: dict[str, tuple[float | None, str | None, int | None]] = {}
        self._thinking_closed: dict[str, None] = {}
        self._overflowed = False
        self._space_run = scrub.space_run
        self._defer_io = defer_io
        self._outbox_lock = threading.Lock()
        self._outbox: deque[bytes] = deque()
        self._io_lock = threading.Lock()
        self._closed = False
        self._on_emit: Callable[[int, str, str], None] | None = None
        self.already_logged: Callable[[str], bool] | None = None
        self._scenario_slots: dict[int, tuple[str, str]] = {}
        self._catchup_seq = 0
        self._held_scenarios: list[tuple[str, str]] = []

    def load_prior_state(self) -> tuple[dict[int, dict[str, Any]], dict[int, str]]:
        if not self.log.available or not self.log.pending_reset:
            return {}, {}
        return self._read_log(self.log.load_prior_state, ({}, {}))

    def prior_scenarios(self) -> PriorScenarios | None:
        if not self.log.available:
            return PriorScenarios({}, 0)
        return self._read_log(self.log.prior_scenarios, None)

    def adopt_scenarios(self, prior: PriorScenarios) -> None:
        """Re-emit prior scenario records at their own seqs so catch-up matches; hold new ones until past it."""
        self._scenario_slots = {seq: pair for seq, pair in prior.slots.items() if seq > self.seq}
        self._catchup_seq = prior.last_seq

    def scenario(self, now: float, scenario_id: str, phase: str) -> None:
        self._fill_scenario_slots(now)
        if self.seq < self._catchup_seq:
            self._held_scenarios.append((scenario_id, phase))
        else:
            self.emit(now, "scenario", id=scenario_id, phase=phase)

    def _read_log(self, read: Callable[[], _T], closed_result: _T) -> _T:
        if not self._defer_io:
            return read()
        result = closed_result
        with self._io_lock:
            try:
                with self._outbox_lock:
                    closed = self._closed
                if not closed:
                    result = read()
            finally:
                with self._outbox_lock:
                    should_close = self._closed
                if should_close:
                    self.log.close()
        if self._closed and self._io_lock.acquire(blocking=False):
            try:
                self.log.close()
            finally:
                self._io_lock.release()
        return result

    def load_prior_redacted(self) -> dict[int, dict[str, Any]]:
        return self.load_prior_state()[0]

    def preview(self, value: str) -> str:
        text = self.scrub(value, SCRUB_LIMIT)
        return text.encode("utf-8", errors="replace")[:PREVIEW_BYTES].decode("utf-8", errors="ignore")

    def assistant_text(self, value: str) -> dict[str, Any]:
        """The whole message is scrubbed before it is cut: a secret across the cut is still matched whole."""
        value = self.scrub.squeeze_message(value)
        if len(value) > ASSISTANT_SCAN_CHARS:
            return {"text": HIDDEN, "cut": True}
        data = self.scrub.scrub_message(value, ASSISTANT_SCAN_CHARS).encode("utf-8", errors="replace")
        if len(data) <= ASSISTANT_TEXT_BYTES:
            return {"text": data.decode("utf-8")}
        return {"text": data[:ASSISTANT_TEXT_BYTES].decode("utf-8", errors="ignore"), "cut": True}

    def emit(self, now: float, kind: str, **fields: Any) -> int | None:
        self._fill_scenario_slots(now)
        seq = self._emit_one(now, kind, **fields)
        self._fill_scenario_slots(now)
        if self._held_scenarios and self.seq >= self._catchup_seq:
            held, self._held_scenarios = self._held_scenarios, []
            for scenario_id, phase in held:
                self._fill_scenario_slots(now)
                self._emit_one(now, "scenario", id=scenario_id, phase=phase)
        return seq

    def _fill_scenario_slots(self, now: float) -> None:
        while (pair := self._scenario_slots.pop(self.seq + 1, None)) is not None:
            if self._emit_one(now, "scenario", id=pair[0], phase=pair[1]) is None:
                return

    def _emit_one(self, now: float, kind: str, **fields: Any) -> int | None:
        if not self.log.available:
            return None
        data = {"seq": self.seq + 1, "ts": now, "kind": kind, **fields}
        payload = (json.dumps(data, ensure_ascii=False) + "\n").encode("utf-8", errors="replace")
        if self.log.records and len(payload) > self.log.max_bytes:
            return None
        if not self._defer_io:
            if self.log.write(payload):
                self.seq += 1
                return self.seq
            return None
        self.seq += 1
        with self._outbox_lock:
            if not self._closed:
                self._outbox.append(payload)
        return self.seq

    def drain(self, *, timeout: float | None = None) -> None:
        if not self._defer_io:
            return
        acquired = (
            self._io_lock.acquire()
            if timeout is None
            else self._io_lock.acquire(timeout=max(0.0, timeout))
        )
        if not acquired:
            return
        try:
            while True:
                with self._outbox_lock:
                    if self._closed or not self._outbox:
                        if self._closed:
                            self._outbox.clear()
                        break
                    payload = self._outbox.popleft()
                if not self.log.available:
                    with self._outbox_lock:
                        self._outbox.clear()
                    break
                self.log.write(payload)
        finally:
            with self._outbox_lock:
                should_close = self._closed
            if should_close:
                self.log.close()
            self._io_lock.release()
        if self._closed and self._io_lock.acquire(blocking=False):
            try:
                self.log.close()
            finally:
                self._io_lock.release()

    def close(self) -> None:
        self.log.cancel_scan()
        if not self._defer_io:
            self.log.close()
            return
        with self._outbox_lock:
            self._closed = True
            self._outbox.clear()
        if self._io_lock.acquire(blocking=False):
            try:
                self.log.close()
            finally:
                self._io_lock.release()

    def assistant(self, now: float, key: str, text: str, *, done: bool, snapshot: bool = False) -> None:
        self._check_space_run()
        if key in self.pending or text:
            before = self.pending.get(key, "")
            if snapshot and before is not None and self._extends(before, text):
                before = ""
            if key not in self.pending and len(self.pending) >= MAX_TRACKED:
                self.pending.clear()
                self._overflowed = True
            self.pending[key] = (
                None if self._overflowed or self.scrub.blind or before is None
                else self._squeeze_onto(before, text)
            )
        if done:
            self.flush(now, key)

    def thinking(
        self,
        now: float,
        key: str,
        text: str,
        *,
        done: bool,
        started: bool = False,
        snapshot: bool = False,
        reopen: bool = False,
        duration_ms: int | None = None,
    ) -> None:
        """A phase flushed before it finished stays closed until its terminal update; `reopen` starts a new one."""
        if key in self._thinking_closed:
            if done or not reopen:
                if done:
                    del self._thinking_closed[key]
                return
            del self._thinking_closed[key]
        if key not in self.thinking_pending and len(self.thinking_pending) >= MAX_TRACKED:
            self.flush_thinking(now, next(iter(self.thinking_pending)))
        started_at, before, _ = self.thinking_pending.get(key, (None, "", None))
        if started and started_at is None:
            started_at = now
        if snapshot and before is not None:
            before = ""
        joined = None if before is None else before + text
        if joined is not None and (len(joined) > SCRUB_LIMIT or (self.scrub.blind and joined.strip())):
            joined = None
        self.thinking_pending[key] = (started_at, joined, duration_ms)
        if done:
            self.flush_thinking(now, key, close=False)

    def flush_thinking(self, now: float, key: str | None = None, *, close: bool = True) -> None:
        for ident in tuple(self.thinking_pending) if key is None else (key,):
            if ident not in self.thinking_pending:
                continue
            started, text, duration_ms = self.thinking_pending.pop(ident)
            if close:
                if len(self._thinking_closed) >= MAX_TRACKED:
                    del self._thinking_closed[next(iter(self._thinking_closed))]
                self._thinking_closed[ident] = None
            if duration_ms is None and started is not None:
                duration_ms = max(0, round((now - started) * 1000))
            seq = self.emit(
                now,
                "thinking",
                text=HIDDEN if text is None else self.preview(text) if text.strip() else None,
                duration_ms=duration_ms,
            )
            if seq is not None and text is not None and self._on_emit is not None:
                self._on_emit(seq, "thinking", text)

    @property
    def has_pending(self) -> bool:
        return bool(self.pending or self.thinking_pending)

    def clear_pending(self) -> None:
        self.pending.clear()
        self.thinking_pending.clear()
        self._thinking_closed.clear()

    def _extends(self, before: str, text: str) -> bool:
        """Whether `text` starts with the message squeezed into `before`."""
        if not before:
            return True
        head = before.rstrip()
        if head and not self.scrub.squeeze_message(text).startswith(head):
            return False
        tail = before[len(head) :]
        if not tail:
            return True
        pos = len(head)
        run = ""
        for match in _SPACE_RUN.finditer(text):
            if match.start() >= pos:
                if match.start() == pos:
                    run = match[0]
                break
            pos += len(match[0]) - len(self.scrub._squeeze_message_run(match[0], at_line_start=match.start() == 0))
        return run.startswith(tail) or self.scrub._run_extends_squeezed(run, tail, at_line_start=not head)

    def _squeeze_onto(self, before: str, text: str) -> str:
        """`squeeze_message(before + text)`, rescanning only the whitespace that ends the already squeezed `before`."""
        head = before.rstrip()
        return (head + self.scrub.squeeze_message(before[len(head) :] + text, at_line_start=not head))[: ASSISTANT_SCAN_CHARS + 1]

    def _check_space_run(self) -> None:
        """A pending message was squeezed for the secrets known then; a longer whitespace run in a new one hides it."""
        if self.scrub.space_run != self._space_run:
            self._space_run = self.scrub.space_run
            self.pending = dict.fromkeys(self.pending)

    def invalidate_pending(self) -> None:
        self.pending = dict.fromkeys(self.pending)
        self.thinking_pending = {
            key: (started, None, duration_ms) for key, (started, _, duration_ms) in self.thinking_pending.items()
        }

    def flush(self, now: float, key: str | None = None) -> None:
        self._check_space_run()
        if key is None:
            self.flush_thinking(now)
        for ident in tuple(self.pending) if key is None else (key,):
            if ident not in self.pending:
                continue
            text = self.pending.pop(ident)
            if text is not None and self.already_logged is not None and self.already_logged(text):
                continue
            seq = self.emit(now, "assistant", **({"text": HIDDEN} if text is None else self.assistant_text(text)))
            if seq is not None and text is not None and self._on_emit is not None:
                self._on_emit(seq, "assistant", text)


# --- parsing: one summary from either CLI's events ------------------------------------

_EDIT_TOOLS = frozenset({"Edit", "Write", "MultiEdit", "NotebookEdit"})
_GEMINI_USAGE_KEYS = ("input_tokens", "cache_read_tokens", "output_tokens")
_AGY_ERROR_STATES = frozenset({"ERROR", "FAILED", "CANCELLED", "CANCELED", "DENIED"})
_AGY_READ_TOOLS = frozenset({"read_file", "view_file"})
_AGY_READ_PATH_KEYS = ("Path", "AbsolutePath", "file_path", "path")
_AGY_EDIT_PATH_KEYS = ("TargetFile", "Path", "AbsolutePath", "file_path", "path")
_AGY_NATIVE_TOOL = re.compile(r"[a-z]+(?:_[a-z]+)*")
_AGY_COMMAND_OUTPUT = re.compile(
    r"\A(?:The tool's output was truncated(?:[^\r\n]*\r?\n){1,4}Here is a preview[^\r\n]*:(?:\r?\n)+)?"
    r"(?:(?:Created|Completed) At:[^\r\n]*\r?\n)*"
    r"Command exited with code (?P<code>-?\d+)\."
    r"(?:\s*\Z|[ \t]*(?:\r?\n)+(?:No output from the command\.?\s*\Z|Command output:(?:[ \t]*\r?\n(?P<body>.*)|\s*\Z)))",
    re.DOTALL,
)
_CLAUDE_REASONS = {
    "success": "success",
    "error_max_turns": "max turns reached",
    "error_during_execution": "error during execution",
}
_TEST_COMMAND = re.compile(
    r"(?:^|[\s/;&|('\"])(?:pytest|py\.test|unittest|tox|nox|jest|vitest|mocha|rspec|phpunit"
    r"|go test|cargo test|(?:npm|yarn|pnpm|bun)(?: run)? test|make (?:test|check))\b"
)
_COUNTS_LINE = re.compile(r"\b\d+ (?:passed|failed)\b")
_PASSED = re.compile(r"\b(\d+) passed\b")
_FAILED = re.compile(r"\b(\d+) (?:failed|errors?)\b")
_CARGO = re.compile(r"test result: \w+\. (\d+) passed; (\d+) failed")


def count_tests(command: str, output: str) -> tuple[int, int] | None:
    """(passed, failed) from a test command's output, or None when not a test
    run or no counts were printed. pytest, jest/vitest and cargo forms."""
    if not _TEST_COMMAND.search(command):
        return None
    text = output[-SCAN_BYTES:]
    cargo = _CARGO.findall(text)
    if cargo:
        return sum(int(p) for p, _ in cargo), sum(int(f) for _, f in cargo)
    for line in reversed(text.splitlines()):
        if _COUNTS_LINE.search(line):
            passed = sum(int(n) for n in _PASSED.findall(line))
            failed = sum(int(n) for n in _FAILED.findall(line))
            return passed, failed
    return None


def _int(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0
    if isinstance(value, float) and not math.isfinite(value):
        return 0
    return min(MAX_COUNT, max(0, int(value)))


def _maybe_int(value: int | None) -> int | None:
    return None if value is None else _int(value)


def _text_of(content: object) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(
            block["text"]
            for block in content
            if isinstance(block, dict) and block.get("type") == "text" and isinstance(block.get("text"), str)
        )
    return ""


def _command_text(command: object) -> str:
    if isinstance(command, list):
        return shlex.join(str(part) for part in command)
    return str(command or "")


# --- the live run: what the agent says it is doing (#147) ---------------------------

# Claude Code's sub-agent tool; it was `Task` before 2.1, when it ran in the foreground.
_SUBAGENT_TOOLS = frozenset({"Agent", "Task"})
_TASK_EVENTS = frozenset({"task_started", "task_progress", "task_notification"})
_TASK_CREATED = re.compile(r"\bTask #([\w-]{1,40}) created successfully")
_PLAN_STATUS = {"pending": "pending", "in_progress": "in_progress", "completed": "done"}
_SUBAGENT_END = {"completed": "finished", "failed": "failed", "stopped": "failed"}
_CURSOR_PLAN_STATUS = {**_PLAN_STATUS, "unspecified": "pending", "cancelled": "cancelled",
                       0: "pending", 1: "pending", 2: "in_progress", 3: "done", 4: "cancelled"}
_CURSOR_PLAN_TOOLS = frozenset({"updateTodosToolCall", "todoToolCall", "todoWriteToolCall", "createPlanToolCall"})
_CODEX_AGENT_STATUS = {
    "pending_init": "running", "running": "running", "completed": "finished", "shutdown": "finished",
    "errored": "failed", "interrupted": "failed", "not_found": "failed",
}
_RELATIVE_PATH = re.compile(r"""[(\['"`]*(?!-)[\w.-]+(?:[/\\][\w.-]+)*[/\\]?[.,;:!?)\]'"`]*""")


def _is_path(token: str) -> bool:
    return bool(re.search(r"[/\\]", token)) and bool(token.strip("/\\")) and not _RELATIVE_PATH.fullmatch(token)


def cut_host_paths(text: str) -> str:
    """Every word with a slash is a path unless it reads as a plain relative one
    (`lib/x.py`, `../y`, `and/or`) or is only slashes (`a / b`). A shell word
    joined by escaped spaces (`/\\ my\\ dir/x`) is judged as it unescapes. Where
    a path ends cannot be told from text (quotes, spaces, escapes), so
    everything from the first such word to the end goes."""
    for shell_word in re.finditer(r"(?:\\[\s\S]?|[^\s\\])+", text):
        if _is_path(re.sub(r"\\([\s\S])", r"\1", shell_word.group())):
            return text[: shell_word.start()] + "[path]"
        for word in re.finditer(r"\S+", shell_word.group()):
            if _is_path(word.group()):
                return text[: shell_word.start() + word.start()] + "[path]"
    return text


def _str(value: object) -> str | None:
    """A non-blank string as given, kept just long enough for the scrubber to
    hide an overlong one whole; None for anything else."""
    if not isinstance(value, str) or not value.strip():
        return None
    return value[: SCRUB_LIMIT + 1]


def _first_str(mapping: Mapping[str, object], keys: Sequence[str]) -> str | None:
    for key in keys:
        value = _str(mapping.get(key))
        if value is not None:
            return value
    return None


def _agy_command_output(raw: str) -> tuple[bool, str]:
    match = _AGY_COMMAND_OUTPUT.match(raw)
    if match is None:
        return False, raw
    return int(match.group("code")) != 0, match.group("body") or ""


def _drop_oldest(mapping: dict, limit: int) -> None:
    while len(mapping) > limit:
        del mapping[next(iter(mapping))]


class _CursorTodo(NamedTuple):
    ident: str | None
    text: str | None
    status: str | None
    default_pending: bool


class _CursorPlanChange(NamedTuple):
    todos: list[_CursorTodo] | None
    merge: bool


class _CursorPlanUpdate(NamedTuple):
    started: _CursorPlanChange
    completed: _CursorPlanChange | None


class LiveRun:
    """The agent's plan, current and last finished task, and sub-agents.

    Only these texts are ever read from the stream: a task-list item's text
    and active form, and a sub-agent's description and type. Never a prompt,
    a result, a summary or a TaskCreate description. They stay in memory as
    given; `row` scrubs each one, then cuts every path and what follows it to `[path]`."""

    def __init__(self) -> None:
        self.plan: list[dict] = []
        self.last_done: str | None = None
        self.subagents: dict[str, dict] = {}
        self._spawned = 0
        self._tasks: dict[str, str] = {}  # a stream task id -> the sub-agent's tool_use id
        self._creating: dict[str, dict] = {}  # a TaskCreate call -> its item, until its id comes back
        self._agy_boundaries: dict[str, tuple[str | None, str | None]] = {}
        self._collab_states: dict[str, tuple[bool, dict[str, str]]] = {}
        self._cursor_base: tuple[list[dict], str | None] = ([], None)
        self._cursor_updates: dict[str, _CursorPlanUpdate] = {}

    # -- Claude Code --

    def tool_use(self, name: str, call_id: str, data: dict, now: float) -> None:
        if name == "TodoWrite":
            self._todo_write(data.get("todos"))
        elif name == "TaskCreate":
            self._task_create(call_id, data)
        elif name == "TaskUpdate":
            self._task_update(data)
        elif name in _SUBAGENT_TOOLS:
            self._subagent(call_id, name, data, now)

    def tool_result(self, call_id: str, error: bool, output: str, now: float) -> None:
        item = self._creating.pop(call_id, None)
        if item is not None:
            found = None if error else _TASK_CREATED.search(output)
            if found is not None:
                item["id"] = found.group(1)
            elif error:
                self._drop(item)
            return
        agent = self.subagents.get(call_id)
        if agent is None:
            return
        if error:
            self._end(agent, "failed", now)
        elif not agent["background"]:  # a background call's result only says it launched
            self._end(agent, "finished", now)

    def task_event(self, subtype: str, event: dict, now: float) -> None:
        """A `system` task event, for a sub-agent this run started. Tasks that
        are not sub-agents (background shells, monitors) are not in the map."""
        call_id = event.get("tool_use_id")
        task_id = event.get("task_id")
        task_id = task_id if isinstance(task_id, str) else None
        if not isinstance(call_id, str) or call_id not in self.subagents:
            call_id = self._tasks.get(task_id) if task_id else None
        agent = self.subagents.get(call_id) if call_id else None
        if agent is None:
            return
        if task_id:  # a cloud run has no task_started, so any event may be the one that links them
            self._tasks[task_id] = call_id
            _drop_oldest(self._tasks, MAX_TRACKED)
        if subtype == "task_started":
            backgrounded = event.get("is_backgrounded")
            if isinstance(backgrounded, bool):
                agent["background"] = backgrounded
            self._resume(agent)
        elif subtype == "task_progress":
            if agent["background"]:
                self._resume(agent)
        else:
            status = event.get("status")
            end = _SUBAGENT_END.get(status) if isinstance(status, str) else None
            if end is not None:
                self._end(agent, end, now)

    def _todo_write(self, todos: object) -> None:
        if not isinstance(todos, list):
            return
        items = []
        for todo in todos[:MAX_TRACKED]:
            if not isinstance(todo, dict):
                continue
            text = _str(todo.get("content"))
            status = todo.get("status")
            status = _PLAN_STATUS.get(status) if isinstance(status, str) else None
            if text is not None and status is not None:
                items.append({"text": text, "active": _str(todo.get("activeForm")), "status": status})
        self._replace(items)

    def _task_create(self, call_id: str, data: dict) -> None:
        subject = _str(data.get("subject"))
        if subject is None or len(self.plan) >= MAX_TRACKED:
            return
        item = {"text": subject, "active": _str(data.get("activeForm")), "status": "pending", "id": None}
        self.plan.append(item)
        self._creating[call_id] = item
        _drop_oldest(self._creating, MAX_TRACKED)

    def _task_update(self, data: dict) -> None:
        ident = data.get("taskId")
        if isinstance(ident, bool) or not isinstance(ident, (str, int)):
            return
        item = next((item for item in self.plan if item.get("id") == str(ident)), None)
        if item is None:
            return
        status = data.get("status")
        if status == "deleted":
            self._drop(item)
            return
        item["text"] = _str(data.get("subject")) or item["text"]
        item["active"] = _str(data.get("activeForm")) or item["active"]
        mapped = _PLAN_STATUS.get(status) if isinstance(status, str) else None
        if mapped is not None:
            if mapped == "done" and item["status"] != "done":
                self.last_done = item["text"]
            item["status"] = mapped

    def _drop(self, item: dict) -> None:
        self.plan = [kept for kept in self.plan if kept is not item]

    def _subagent(self, call_id: str, name: str, data: dict, now: float) -> None:
        background = data.get("run_in_background")
        if not isinstance(background, bool):
            background = name == "Agent"  # Claude Code 2.1 runs sub-agents in the background by default
        self._remember_subagent(call_id, {
            "kind": _str(data.get("subagent_type")) or "general-purpose",
            "description": _str(data.get("description")) or "",
            "status": "running",
            "started_at": now,
            "finished_at": None,
            "background": background,
        })

    def _remember_subagent(self, ident: str, agent: dict) -> None:
        self._spawned += 1
        agent["id"] = self._spawned
        self.subagents[ident] = agent
        if len(self.subagents) > MAX_TRACKED:
            done = next((key for key, agent in self.subagents.items() if agent["status"] != "running"), None)
            del self.subagents[done if done is not None else next(iter(self.subagents))]

    @staticmethod
    def _end(agent: dict, status: str, now: float) -> None:
        agent["status"] = status
        agent["finished_at"] = now

    @staticmethod
    def _resume(agent: dict) -> None:
        agent["status"] = "running"
        agent["finished_at"] = None

    @staticmethod
    def _parse_cursor_todos(todos: object, *, merge: bool) -> _CursorPlanChange:
        if not isinstance(todos, list):
            return _CursorPlanChange(None, merge)
        entries = []
        for todo in todos[:MAX_TRACKED]:
            if not isinstance(todo, dict):
                continue
            raw = todo.get("status")
            if isinstance(raw, str):
                raw = raw.lower().removeprefix("todo_status_")
            status = _CURSOR_PLAN_STATUS.get(raw) if type(raw) in (str, int) else None
            entries.append(_CursorTodo(_str(todo.get("id")), _str(todo.get("content")), status, raw is None))
        return _CursorPlanChange(entries, merge)

    def cursor_plan_started(self, call_id: str, args: dict) -> None:
        change = self._parse_cursor_todos(args.get("todos"), merge=args.get("merge") is True)
        self._cursor_updates[call_id] = _CursorPlanUpdate(change, None)
        self._cursor_replay()

    def cursor_plan_finished(self, call_id: str, args: dict, todos: object, *, error: bool, first_event: bool) -> None:
        update = self._cursor_updates.get(call_id)
        if update is None and not first_event:
            return
        if error:
            self._cursor_updates.pop(call_id, None)
        else:
            if isinstance(todos, list) and (todos or not isinstance(args.get("todos"), list)):
                change = self._parse_cursor_todos(todos, merge=False)
            elif isinstance(args.get("todos"), list):
                change = self._parse_cursor_todos(args["todos"], merge=args.get("merge") is True)
            else:
                change = update.started if update is not None else _CursorPlanChange(None, False)
            self._cursor_updates[call_id] = _CursorPlanUpdate(update.started if update is not None else change, change)
        self._cursor_replay()

    def _cursor_replay(self) -> None:
        while len(self._cursor_updates) > MAX_TRACKED:
            oldest_pending = next(key for key, update in self._cursor_updates.items() if update.completed is None)
            del self._cursor_updates[oldest_pending]
        if self._cursor_updates:
            latest = next(reversed(self._cursor_updates))
            update = self._cursor_updates[latest]
            if update.completed is not None:
                self._cursor_updates[latest] = _CursorPlanUpdate(update.completed, update.completed)
        newest_accepted_call = next((key for key in reversed(self._cursor_updates)
                                     if self._cursor_updates[key].completed is not None), None)
        self.plan, self.last_done = self._cursor_base
        while self._cursor_updates:
            first = next(iter(self._cursor_updates))
            update = self._cursor_updates[first]
            may_become_authoritative = first == newest_accepted_call and update.started != update.completed
            if update.completed is None or may_become_authoritative:
                break
            self._cursor_apply(update.started)
            del self._cursor_updates[first]
        self._cursor_base = self.plan, self.last_done
        for update in self._cursor_updates.values():
            self._cursor_apply(update.started)

    def _cursor_apply(self, update: _CursorPlanChange) -> None:
        if update.todos is None:
            return
        items = self.plan.copy() if update.merge else []
        for ident, text, status, default_pending in update.todos:
            index = next((i for i, item in enumerate(items) if ident and item.get("id") == ident), None)
            prior = items[index] if index is not None else {}
            text = text or prior.get("text")
            status = status or prior.get("status") or ("pending" if default_pending else None)
            if status == "cancelled":
                if index is not None:
                    del items[index]
                continue
            if text is None or status is None:
                continue
            item = {"text": text, "status": status, "id": ident, "active": None}
            if index is not None:
                items[index] = item
            elif len(items) < MAX_TRACKED:
                items.append(item)
        self._replace(items)

    def agy_task_boundary(self, call_id: str, params: dict) -> None:
        name = _str(params.get("TaskName"))
        active = _str(params.get("TaskStatus"))
        current = next((item for item in self.plan if item["status"] == "in_progress"), None)
        if call_id in self._agy_boundaries:
            previous_name, previous_active = self._agy_boundaries[call_id]
            if (call_id == next(reversed(self._agy_boundaries)) and previous_name == name
                    and previous_active is None and active not in (None, "%SAME%") and current is not None):
                current["active"] = active
                self._agy_boundaries[call_id] = (name, active)
            return
        if name is None and params:
            return
        self._agy_boundaries[call_id] = (name, active)
        _drop_oldest(self._agy_boundaries, MAX_TRACKED)
        if current is not None and name in (current["text"], "%SAME%"):
            if active not in (None, "%SAME%"):
                current["active"] = active
            return
        if current is not None:
            current["status"] = "done"
            self.last_done = current["text"]
        if name and name != "%SAME%":
            if active == "%SAME%":
                active = current["active"] if current is not None else None
            self.plan = self.plan[-(MAX_TRACKED - 1):] + [
                {"text": name, "active": active, "status": "in_progress"}
            ]

    # -- Codex --

    def codex_todo(self, entries: object) -> None:
        """A `todo_list` item's whole list. Codex has no in-progress state:
        the first item not completed is the one in progress."""
        if not isinstance(entries, list):
            return
        items, started = [], False
        for entry in entries[:MAX_TRACKED]:
            text = _str(entry.get("text")) if isinstance(entry, dict) else None
            if text is None:
                continue
            done = entry.get("completed") is True
            status = "done" if done else "pending" if started else "in_progress"
            started = started or not done
            items.append({"text": text, "active": None, "status": status})
        self._replace(items)

    def codex_collab(self, ident: str, item: dict, now: float, *, done: bool) -> None:
        finished, seen = self._collab_states.get(ident, (False, {}))
        if finished:
            return
        self._collab_states[ident] = (done, seen)
        _drop_oldest(self._collab_states, MAX_TRACKED)
        raw_states = item.get("agents_states")
        states = dict(itertools.islice(raw_states.items(), MAX_TRACKED)) if isinstance(raw_states, dict) else {}
        receivers = item.get("receiver_thread_ids")
        tool = item.get("tool")
        closing = tool == "close_agent"
        closed = closing and done and item.get("status") == "completed" and not item.get("error")
        spawning = tool == "spawn_agent" and item.get("status") != "failed"
        if isinstance(receivers, list) and (spawning or closed):
            for receiver in receivers[:MAX_TRACKED]:
                if isinstance(receiver, str):
                    if closed and not isinstance(states.get(receiver), dict):
                        states[receiver] = {}
                    elif spawning:
                        states.setdefault(receiver, {"status": "running"})
        for receiver, state in itertools.islice(states.items(), MAX_TRACKED):
            if not isinstance(receiver, str) or not isinstance(state, dict):
                continue
            raw = state.get("status")
            status = _CODEX_AGENT_STATUS.get(raw) if isinstance(raw, str) else None
            agent = self.subagents.get(receiver)
            if closed and status in (None, "running"):
                status = agent["status"] if agent is not None and agent["status"] != "running" else "finished"
            if closing and status == "running" and agent is not None and agent["status"] != "running":
                continue
            if status is None or seen.get(receiver) == status:
                continue
            seen[receiver] = status
            _drop_oldest(seen, MAX_TRACKED)
            if agent is None:
                agent = {"kind": "general-purpose", "description": "", "status": "running",
                         "started_at": now, "finished_at": None, "background": True}
                self._remember_subagent(receiver, agent)
            if agent["status"] != status:
                if status == "running":
                    self._resume(agent)
                else:
                    self._end(agent, status, now)

    def _replace(self, items: list[dict]) -> None:
        """A new whole list; its last item newly done is the last finished task.
        Items with the same text are told apart by how many of them are done."""
        before = Counter(item["text"] for item in self.plan if item["status"] == "done")
        seen: Counter[str] = Counter()
        for item in items:
            if item["status"] == "done":
                seen[item["text"]] += 1
                if seen[item["text"]] > before[item["text"]]:
                    self.last_done = item["text"]
        self.plan = items

    # -- out --

    def current_task_raw(self) -> str | None:
        current = next((item for item in self.plan if item["status"] == "in_progress"), None)
        if current is not None:
            return current["active"] or current["text"]
        running = [agent for agent in self.subagents.values() if agent["status"] == "running"]
        return running[-1]["description"] if running else None

    def raw_replay_state(self) -> dict[str, tuple[Any, ...]]:
        return {
            "plan": tuple((item["text"], item["status"]) for item in self._window()),
            "subagents": tuple(
                (agent["kind"], agent["description"], agent["status"], agent["started_at"], agent["finished_at"])
                for agent in self._kept_subagents()
            ),
        }

    def row(self, scrub: Callable[..., str]) -> dict[str, Any]:
        text = _live_text(scrub)
        current_task = self.current_task_raw()
        return {
            "plan": json.dumps([{"text": text(item["text"]), "status": item["status"]} for item in self._window()]),
            "current_task": text(current_task),
            "last_finished": text(self.last_done),
            "subagents": json.dumps(self.subagent_rows(scrub, self._kept_subagents())),
        }

    @staticmethod
    def subagent_rows(scrub: Callable[..., str], agents: Iterable[dict]) -> list[dict[str, Any]]:
        text = _live_text(scrub)
        return [
            {
                "id": agent["id"],
                "kind": text(agent["kind"], LABEL_LIMIT),
                "description": text(agent["description"]),
                "status": agent["status"],
                "started_at": agent["started_at"],
                "finished_at": agent["finished_at"],
            }
            for agent in agents
        ]

    def _window(self) -> list[dict]:
        """PLAN_ITEMS items: from up to two before the one in progress, else the first."""
        at = next((index for index, item in enumerate(self.plan) if item["status"] == "in_progress"), 0)
        start = max(0, min(at - 2, len(self.plan) - PLAN_ITEMS))
        return self.plan[start : start + PLAN_ITEMS]

    def _kept_subagents(self) -> list[dict]:
        """Up to SUBAGENTS, in the order they started: the newest running ones,
        then the most recently finished."""
        agents = list(self.subagents.values())
        kept = [agent for agent in agents if agent["status"] == "running"][-SUBAGENTS:]
        ended = sorted((agent for agent in agents if agent["status"] != "running"), key=lambda agent: agent["finished_at"])
        room = SUBAGENTS - len(kept)
        chosen = {id(agent) for agent in kept + (ended[len(ended) - room :] if room else [])}
        return [agent for agent in agents if id(agent) in chosen]


def _live_text(scrub: Callable[..., str]) -> Callable[..., str]:
    scrub_live = getattr(scrub, "scrub_live", None)
    if callable(scrub_live):
        def text(value: str | None, limit: int = TASK_TEXT_LIMIT) -> str:
            return scrub_live(value, limit) if value else ""
    else:
        def text(value: str | None, limit: int = TASK_TEXT_LIMIT) -> str:
            return cut_host_paths(scrub(value, limit)) if value else ""
    return text


_SHELLS = frozenset({"sh", "bash", "zsh", "dash"})
_VALUED_OPTIONS = {
    "cat": frozenset(),
    "more": frozenset(),
    "head": frozenset({"-n", "-c", "--lines", "--bytes"}),
    "tail": frozenset({"-n", "-c", "-s", "--lines", "--bytes", "--pid", "--sleep-interval", "--max-unchanged-stats"}),
    "nl": frozenset({"-b", "-d", "-f", "-h", "-i", "-l", "-n", "-s", "-v", "-w"}),
    "less": frozenset({"-b", "-h", "-j", "-k", "-o", "-O", "-p", "-P", "-t", "-T", "-x", "-y", "-z"}),
    "bat": frozenset({"-l", "-r", "-H", "-m", "--language", "--line-range", "--highlight-line", "--style", "--theme", "--map-syntax"}),
    "sed": frozenset({"-e", "-f", "-l", "--expression", "--file", "--line-length"}),
    "awk": frozenset({"-f", "-v", "-F", "--file", "--assign", "--field-separator"}),
}
_PROGRAM_OPTIONS = {
    "sed": frozenset({"-e", "-f", "--expression", "--file"}),
    "awk": frozenset({"-f", "--file"}),
}
_NUMBER_OPTIONS = {"sed": frozenset({"-l"})}
_SHELL_WORDS = frozenset({"if", "then", "elif", "else", "while", "until", "do", "{", "}", "!"})
_ALWAYS_OK_VERBS = frozenset({"true", ":", "echo", "printf", "pwd", "set", "export", "unset"})
_SILENT_VERBS = frozenset({"test", "[", "[[", "cd", "true", "false", "set", "export", "unset", "exit", "return", ":"})
_OPERATORS = ";&|()<>\n"
_NOT_A_PATH = re.compile(r"[$*?\[`~]")
_ASSIGNMENT = re.compile(r"[A-Za-z_]\w*=")
_SYNTAX_ERROR = re.compile(r"(?:^|:)\s*(?:syntax error|parse error)\b", re.IGNORECASE)
_CD_ERROR = re.compile(r"(?:^|:)\s*cd:")
_SHELL_EXEC_ERRORS = ("not found", "permission denied", "cannot execute", "no such file", "is a directory")
_OPTION_ERROR = re.compile(
    r"\b(?:(?:illegal|invalid|unknown|unrecognized|bad|ambiguous)\s+option"
    r"|unexpected\s+argument"
    r"|(?:option\s+)?requires\s+an?\s+argument"
    r"|(?:doesn't|does\s+not)\s+allow\s+an?\s+argument"
    r"|(?:invalid|illegal)\s+(?:argument|number|line|byte|count|context)"
    r"|missing\s+(?:argument|operand)"
    r"|extra\s+operand"
    r"|too\s+many\s+arguments)\b",
    re.IGNORECASE,
)
_CLI_ERROR_PHRASE = re.compile(
    r"\b(?:no\s+such\s+file"
    r"|permission\s+denied"
    r"|is\s+a\s+directory"
    r"|not\s+a\s+directory"
    r"|(?:cannot|can't|failed\s+to|could\s+not)\s+(?:open|read|access|stat|execute)"
    r"|read\s+error"
    r"|input/output\s+error"
    r"|file\s+name\s+too\s+long"
    r"|too\s+many\s+levels\s+of\s+symbolic\s+links"
    r"|operation\s+not\s+permitted"
    r"|bad\s+file\s+descriptor"
    r"|broken\s+pipe"
    r"|not\s+found"
    r"|syntax\s+error"
    r"|parse\s+error"
    r"|unterminated"
    r"|(?:unknown|invalid)\s+command"
    r"|bad\s+flag"
    r"|extra\s+characters"
    r"|expression\s+#\d+"
    r"|fatal:)\b",
    re.IGNORECASE,
)
_BSD_LONG_OPT_ERROR = re.compile(r"\b(?:illegal|invalid|unknown)\s+option\s+--\s+-(?:\s|$)", re.IGNORECASE)
_EXIT_CODE_LINE = re.compile(r"Exit code -?\d+")
_HELP_HINT = re.compile(
    r"(?:Try ['`\"].*--help['\"] for more information\.?|For more information, try ['`\"]--help['\"]\.?)"
)
_CLAP_TIP = re.compile(r"tip:\s+(?:to pass|a similar argument)", re.IGNORECASE)


def _is_cli_error_message(message: str) -> bool:
    return bool(_OPTION_ERROR.search(message) or _CLI_ERROR_PHRASE.search(message))


def _simple_commands(script: str) -> list[tuple[str, list[str], list[str]]]:
    lexer = shlex.shlex(script, posix=True, punctuation_chars=_OPERATORS)
    lexer.whitespace, lexer.whitespace_split, lexer.commenters = " \t\r", True, ""
    commands: list[tuple[str, list[str], list[str]]] = [("always", [], [])]
    redirect: str | None = None
    for token in lexer:
        if redirect is not None:
            if "&" not in redirect and "<<" not in redirect and not token.startswith("#") and not any(
                word.startswith("#") for word in commands[-1][1]
            ):
                commands[-1][2].append(token)
            redirect = None
        elif token and not token.strip(_OPERATORS):
            if "<" in token or ">" in token:
                redirect = token
            else:
                operator = token.strip("\n")
                commands.append((operator if operator in ("&&", "||") else "always", [], []))
        else:
            commands[-1][1].append(token)
    return [
        (joined, list(itertools.takewhile(lambda word: not word.startswith("#"), words)), redirects)
        for joined, words, redirects in commands
    ]


def _read_operands(verb: str, args: list[str]) -> list[str]:
    valued, program = _VALUED_OPTIONS[verb], _PROGRAM_OPTIONS.get(verb, frozenset())
    numbered = _NUMBER_OPTIONS.get(verb, frozenset())
    operands: list[str] = []
    programmed = False
    at_word = 0
    while at_word < len(args):
        arg, at_word = args[at_word], at_word + 1
        if arg == "--":
            operands.extend(args[at_word:])
            break
        elif not arg.startswith("-"):
            operands.append(arg)
        else:
            if arg.startswith("--"):
                name, attached, _ = arg.partition("=")
                options, takes_next = [name], not attached and name in valued
            else:
                options = [f"-{letter}" for letter in arg[1:]]
                at = next((index for index, option in enumerate(options) if option in valued), len(options))
                options, takes_next = options[: at + 1], at == len(options) - 1
            programmed |= any(option in program for option in options)
            value = "".join(args[at_word : at_word + 1])
            if takes_next and (options[-1] not in numbered or value.isdigit()):
                at_word += 1
    return operands[1:] if program and not programmed else operands


def _error_lines(output: str) -> list[tuple[str, str]]:
    """Each output line as a program name and its message, for lines shaped
    like `cat: <path>: No such file` or `[bat error]: '<path>' ...`."""
    lines = []
    for line in output.splitlines():
        name, colon, message = line.partition(":")
        if colon:
            lines.append((posixpath.basename(name.strip().strip("[]").removesuffix(" error")), message))
    return lines


_MAX_CONTENT_PROBE_BYTES = 65536


def _resolved_path(operand: str, base: str | None) -> str | None:
    if _NOT_A_PATH.search(operand) or not (base or posixpath.isabs(operand)):
        return None
    return posixpath.normpath(posixpath.join(base or "", operand))


def _nonempty_lines(text: str) -> tuple[str, ...]:
    return tuple(line for line in text.splitlines() if line.strip())


def _file_content_lines(path: str, *, allow_truncated: bool = False) -> tuple[str, ...] | None:
    try:
        with open(path, encoding="utf-8", errors="replace") as handle:
            text = handle.read(_MAX_CONTENT_PROBE_BYTES + 1)
    except OSError:
        return None
    if len(text) > _MAX_CONTENT_PROBE_BYTES:
        if not allow_truncated:
            return None
        text = text[:_MAX_CONTENT_PROBE_BYTES]
    return _nonempty_lines(text)


def _echo_lines(step: _Step) -> tuple[str, ...] | None:
    if step.verb != "echo" or step.redirects:
        return None
    if step.args and step.args[0].startswith("-") and len(step.args[0]) > 1:
        return None
    if any(_NOT_A_PATH.search(arg) for arg in step.args):
        return None
    return _nonempty_lines(" ".join(step.args))


def _is_plain_read(step: _Step) -> bool:
    if step.redirects:
        return False
    extra = _non_operand_args(step)
    if step.verb == "cat":
        return all(arg in ("--", "-u") for arg in extra)
    if step.verb in ("head", "tail"):
        return len(step.reads) == 1 and not any(
            arg.startswith(("--bytes", "--verbose"))
            or (arg.startswith("-") and not arg.startswith("--") and any(flag in arg[1:] for flag in "cv"))
            for arg in extra
        )
    if step.verb in ("more", "less"):
        return not extra
    return False


def _plain_read_paths(step: _Step, operands: Sequence[str]) -> list[str] | None:
    if not _is_plain_read(step):
        return None
    paths: list[str] = []
    for operand in operands:
        path = _resolved_path(operand, step.base)
        if path is None:
            return None
        paths.append(path)
    return paths


def _consume_lines(residual: Counter[str], lines: Sequence[str]) -> None:
    for line in lines:
        count = residual.get(line)
        if count is None:
            continue
        if count <= 1:
            del residual[line]
        else:
            residual[line] = count - 1


def _file_in_residual(file_lines: tuple[str, ...], residual: Counter[str]) -> bool:
    if not file_lines:
        return False
    candidates = tuple(line for line in file_lines if any(ch.isalnum() for ch in line)) or file_lines
    return any(line in residual for line in candidates)


class _Step(NamedTuple):
    joined: str
    verb: str | None
    args: tuple[str, ...]
    redirects: tuple[str, ...]
    reads: tuple[tuple[str, str], ...]
    found: dict[str, str | None]
    inner: tuple[_Step, ...]
    inner_errexit: bool = False
    base: str | None = None


class _ChainContext(NamedTuple):
    errors: tuple[tuple[str, str], ...]
    output: str
    all_reads: dict[str, set[str]]
    verb_counts: Counter[str]
    cd_targets: frozenset[str]
    content_lines: tuple[str, ...]
    verbs: frozenset[str]
    usage_verbs: frozenset[str]


class _RunLedger:
    def __init__(self) -> None:
        self.certain_reads: set[str] = set()
        self.certain_lines: list[str] = []
        self.certain_read_paths: list[str] = []
        self.unknown_certain_stdout: bool = False
        self.uncertain_branches: list[set[str]] = []
        self._active_branch: set[str] | None = None

    def new_branch(self) -> None:
        self._active_branch = None

    def record_read(self, rels: set[str], *, uncertain: bool) -> None:
        if not rels:
            return
        if not uncertain:
            self.certain_reads |= rels
            return
        if self._active_branch is None:
            self._active_branch = set()
            self.uncertain_branches.append(self._active_branch)
        self._active_branch |= rels

    def record_stdout(
        self,
        *,
        uncertain: bool,
        lines: Sequence[str] | None = None,
        read_paths: Sequence[str] | None = None,
    ) -> None:
        if uncertain:
            if self._active_branch is None:
                self._active_branch = set()
                self.uncertain_branches.append(self._active_branch)
            return
        if lines is not None:
            self.certain_lines.extend(lines)
        elif read_paths is not None:
            self.certain_read_paths.extend(read_paths)
        else:
            self.unknown_certain_stdout = True

    def resolved(self, *, content_lines: Sequence[str], root: str) -> set[str]:
        reads = set(self.certain_reads)
        if not content_lines or not self.uncertain_branches:
            return reads
        residual = Counter(content_lines)
        _consume_lines(residual, self.certain_lines)
        unknown_certain = self.unknown_certain_stdout
        for path in self.certain_read_paths:
            lines = _file_content_lines(path)
            if lines is None:
                unknown_certain = True
            else:
                _consume_lines(residual, lines)
        if not residual:
            return reads
        matched: set[str] = set()
        for branch in self.uncertain_branches:
            for rel in branch:
                if rel in reads or rel in matched:
                    continue
                lines = _file_content_lines(posixpath.join(root, rel), allow_truncated=True)
                if lines is not None and _file_in_residual(lines, residual):
                    matched.add(rel)
        if matched:
            return reads | matched
        if not unknown_certain and len(self.uncertain_branches) == 1:
            reads |= self.uncertain_branches[0]
        return reads


def _found(steps: Sequence[_Step]) -> set[str]:
    return {rel for step in steps for rel in [*step.found, *_found(step.inner)]}


def _cd_target(args: Sequence[str]) -> str | None:
    for index, arg in enumerate(args):
        if arg == "--":
            return args[index + 1] if index + 1 < len(args) else None
        if arg in ("-L", "-P"):
            continue
        return None if arg == "-" else arg
    return None


def _shell_c_script(args: Sequence[str]) -> tuple[str, bool] | None:
    has_c = False
    errexit = False
    index = 0
    while index < len(args):
        arg = args[index]
        if arg == "--":
            index += 1
            break
        if arg in ("-", "+") or not arg.startswith(("-", "+")):
            break
        if arg.startswith("--"):
            index += 2 if arg in ("--rcfile", "--init-file") else 1
            continue
        sign = arg[0]
        flags = arg[1:]
        index += 1
        pos = 0
        while pos < len(flags):
            flag = flags[pos]
            pos += 1
            if flag == "e":
                errexit = sign == "-"
            elif flag == "c" and sign == "-":
                has_c = True
            elif flag in ("o", "O"):
                opt = flags[pos:]
                if not opt:
                    if index < len(args):
                        opt = args[index]
                        index += 1
                else:
                    pos = len(flags)
                if flag == "o" and opt == "errexit":
                    errexit = sign == "-"
    if not has_c or index >= len(args):
        return None
    return args[index], errexit


def _set_errexit(args: Sequence[str], current: bool) -> bool:
    errexit = current
    index = 0
    while index < len(args):
        arg = args[index]
        if arg in ("--", "-", "+") or not arg.startswith(("-", "+")):
            break
        sign = arg[0]
        flags = arg[1:]
        index += 1
        pos = 0
        while pos < len(flags):
            flag = flags[pos]
            pos += 1
            if flag == "e":
                errexit = sign == "-"
            elif flag == "o":
                opt = flags[pos:]
                if not opt:
                    if index < len(args):
                        opt = args[index]
                        index += 1
                else:
                    pos = len(flags)
                if opt == "errexit":
                    errexit = sign == "-"
    return errexit


def _exit_ok(args: Sequence[str]) -> bool | None:
    if not args:
        return None
    arg = args[1] if args[0] == "--" and len(args) > 1 else args[0]
    try:
        return int(arg) == 0
    except ValueError:
        return None


def _is_silent_step(step: _Step) -> bool:
    if step.verb is None or step.verb in _SILENT_VERBS:
        return True
    if step.verb in ("grep", "egrep", "fgrep", "rg"):
        for arg in step.args:
            if arg == "--":
                break
            if arg in ("-q", "--quiet", "--silent") or (
                arg.startswith("-") and not arg.startswith("--") and "q" in arg[1:]
            ):
                return True
    if step.verb == "cmp":
        for arg in step.args:
            if arg == "--":
                break
            if arg in ("-s", "--quiet", "--silent") or (
                arg.startswith("-") and not arg.startswith("--") and "s" in arg[1:]
            ):
                return True
    return False


def _has_syntax_error(errors: Sequence[tuple[str, str]]) -> bool:
    return any(program in _SHELLS and _SYNTAX_ERROR.search(message) for program, message in errors)


def _arg_matches_error(arg: str, message: str) -> bool:
    if arg == "--":
        return False
    if arg.startswith("--"):
        if arg in message:
            return True
        name, eq, value = arg.partition("=")
        if eq and (name in message or (value and value in message)):
            return True
        bare = name[2:]
        if bare and _OPTION_ERROR.search(message) and re.search(rf"(?<![\w-]){re.escape(bare)}(?![\w-])", message):
            return True
        return bool(_BSD_LONG_OPT_ERROR.search(message))
    if arg.startswith("-") and len(arg) > 1:
        for flag in arg[1:]:
            if f"'{flag}'" in message or f"`{flag}'" in message:
                return True
            if re.search(rf"\boption\s+--\s+{re.escape(flag)}(?:\s|$)", message, re.IGNORECASE):
                return True
            if re.search(rf"(?:^|[\s'\"`])-{re.escape(flag)}(?:$|[\s'\"`:,])", message):
                return True
        return bool(re.search(rf"(?:^|[\s'\"`]){re.escape(arg)}(?:$|[\s'\"`:,])", message))
    return arg in message


def _non_operand_args(step: _Step) -> tuple[str, ...]:
    remaining = Counter(operand for _, operand in step.reads)
    kept: list[str] = []
    for arg in reversed(step.args):
        if remaining[arg]:
            remaining[arg] -= 1
        else:
            kept.append(arg)
    kept.reverse()
    return tuple(kept)


def _is_diagnostic_line(
    raw_line: str,
    verbs: frozenset[str],
    all_reads: dict[str, set[str]],
    all_redirects: frozenset[str],
) -> bool:
    stripped = raw_line.strip()
    if not stripped:
        return True
    if _EXIT_CODE_LINE.fullmatch(stripped) or _HELP_HINT.fullmatch(stripped) or _CLAP_TIP.match(stripped):
        return True
    name, colon, message = raw_line.partition(":")
    if not colon:
        return False
    program = posixpath.basename(name.strip().strip("[]").removesuffix(" error"))
    lower_prog = program.lower()
    if lower_prog == "usage":
        words = message.strip().split()
        return bool(words) and posixpath.basename(words[0]) in (verbs | _SHELLS)
    if lower_prog == "error":
        return bool(_OPTION_ERROR.search(message))
    if program in _SHELLS:
        return bool(
            _SYNTAX_ERROR.search(message)
            or _CD_ERROR.search(message)
            or _is_cli_error_message(message)
            or any(phrase in message.lower() for phrase in _SHELL_EXEC_ERRORS)
            or any(target in message for target in all_redirects)
            or any(re.search(rf"(?:^|:)\s*{re.escape(verb)}:", message) for verb in verbs)
        )
    if program in verbs:
        known = all_reads.get(program, frozenset())
        if any(operand in message for operand in known):
            return True
        if _is_cli_error_message(message):
            return True
    return False


def _chain_context(steps: Sequence[_Step], errors: list[tuple[str, str]], output: str) -> _ChainContext:
    all_reads: dict[str, set[str]] = {}
    all_redirects: set[str] = set()
    verb_counts: Counter[str] = Counter()
    cd_targets: set[str] = set()

    def walk(items: Sequence[_Step]) -> None:
        for step in items:
            all_redirects.update(step.redirects)
            if step.verb:
                verb_counts[step.verb] += 1
                if step.verb == "cd":
                    target = _cd_target(step.args)
                    if target is not None:
                        cd_targets.add(target)
            for verb, operand in step.reads:
                all_reads.setdefault(verb, set()).add(operand)
            if step.inner:
                walk(step.inner)

    walk(steps)
    verbs = frozenset(verb_counts)
    usage_verbs = frozenset(
        posixpath.basename(words[0])
        for program, message in errors
        if program.lower() == "usage" and (words := message.strip().split())
    )
    redirects = frozenset(all_redirects)
    content_lines = tuple(
        line
        for line in output.splitlines()
        if not _is_diagnostic_line(line, verbs, all_reads, redirects)
    )
    return _ChainContext(
        tuple(errors),
        output,
        all_reads,
        verb_counts,
        frozenset(cd_targets),
        content_lines,
        verbs,
        usage_verbs,
    )


def _failed_operands(step: _Step, ctx: _ChainContext) -> set[str]:
    return {
        operand
        for verb, operand in step.reads
        for program, message in ctx.errors
        if program == verb and operand in message
    }


def _step_failed_before_read(step: _Step, ctx: _ChainContext) -> bool:
    verb_pattern = (
        re.compile(rf"(?:^|[\s:/]){re.escape(step.verb)}(?:$|[\s:])")
        if step.verb and step.verb != "cd"
        else None
    )
    for program, message in ctx.errors:
        if program in _SHELLS:
            if any(target in message for target in step.redirects):
                return True
            if (
                verb_pattern is not None
                and not _CD_ERROR.search(message)
                and verb_pattern.search(message)
                and any(phrase in message.lower() for phrase in _SHELL_EXEC_ERRORS)
            ):
                return True
    flag_args = tuple(arg for arg in step.args if arg.startswith("-") and arg != "--")
    if step.verb and flag_args and (not ctx.usage_verbs or step.verb in ctx.usage_verbs):
        for program, message in ctx.errors:
            if program.lower() == "error" and _OPTION_ERROR.search(message):
                if any(_arg_matches_error(arg, message) for arg in flag_args):
                    return True
    if step.reads and step.verb:
        known = ctx.all_reads.get(step.verb, frozenset())
        shared = ctx.verb_counts[step.verb] > 1
        non_operands = _non_operand_args(step)
        for program, message in ctx.errors:
            if program == step.verb and not any(operand in message for operand in known) and _is_cli_error_message(message):
                if not shared or any(_arg_matches_error(arg, message) for arg in non_operands):
                    return True
    return False


def _non_read_ok(step: _Step, ctx: _ChainContext) -> bool | None:
    if _step_failed_before_read(step, ctx):
        return False
    if step.verb == "false":
        return False
    if step.verb == "exit":
        return _exit_ok(step.args)
    if step.verb == "cd":
        target = _cd_target(step.args)
        for program, message in ctx.errors:
            if program in _SHELLS and _CD_ERROR.search(message):
                if target is not None:
                    if target in message:
                        return False
                elif not any(other in message for other in ctx.cd_targets):
                    return False
        return True
    if step.verb is None:
        return None
    shared = ctx.verb_counts[step.verb] > 1
    builtin_err = (
        re.compile(rf"(?:^|:)\s*{re.escape(step.verb)}:")
        if step.verb in _ALWAYS_OK_VERBS
        else None
    )
    for program, message in ctx.errors:
        if program == step.verb:
            if shared:
                if any(_arg_matches_error(arg, message) for arg in step.args):
                    return False
            elif any(_arg_matches_error(arg, message) for arg in step.args) or _is_cli_error_message(message):
                return False
        elif builtin_err is not None and program in _SHELLS and builtin_err.search(message):
            return False
    if step.verb in _ALWAYS_OK_VERBS:
        return True
    return None


def _step_has_observed_error(step: _Step, ctx: _ChainContext) -> bool:
    if _step_failed_before_read(step, ctx):
        return True
    if step.inner:
        return any(_step_has_observed_error(child, ctx) for child in step.inner)
    if step.reads:
        return bool(_failed_operands(step, ctx))
    if step.verb in (None, "false", "exit"):
        return False
    return _non_read_ok(step, ctx) is False


def _group_has_observed_error(group: tuple[_Step, ...], ctx: _ChainContext) -> bool:
    return any(_step_has_observed_error(step, ctx) for step in group)


def _groups(steps: Sequence[_Step]) -> list[tuple[_Step, ...]]:
    groups: list[list[_Step]] = []
    for step in steps:
        if not groups or step.joined == "always":
            groups.append([step])
        else:
            groups[-1].append(step)
    return [tuple(group) for group in groups]


class _ShellState(NamedTuple):
    ok: bool
    errexit: bool


class _GroupAdvance(NamedTuple):
    early_fail: bool
    early_succeed: bool
    states: set[_ShellState]


def _advance_group(group: tuple[_Step, ...], states: set[_ShellState], ctx: _ChainContext) -> _GroupAdvance:
    early_fail = False
    early_succeed = False
    cur: set[_ShellState] = set()
    for index, step in enumerate(group):
        is_last = index == len(group) - 1
        failed_before = _step_failed_before_read(step, ctx)
        if index == 0:
            incoming = states
        else:
            incoming = cur
            cur = set()
        for state in incoming:
            if index > 0:
                should_run = (step.joined == "&&" and state.ok) or (step.joined == "||" and not state.ok)
                if not should_run:
                    cur.add(state)
                    continue
            if step.verb == "exit" and not failed_before:
                ex = _exit_ok(step.args)
                if ex is None:
                    ex = state.ok
                if ex:
                    early_succeed = True
                else:
                    early_fail = True
                continue
            can_fail, can_succeed = _step_outcomes(step, ctx)
            next_errexit = (
                _set_errexit(step.args, state.errexit)
                if step.verb == "set" and not failed_before and can_succeed
                else state.errexit
            )
            if can_fail:
                if is_last and state.errexit:
                    early_fail = True
                else:
                    cur.add(_ShellState(False, state.errexit))
            if can_succeed:
                cur.add(_ShellState(True, next_errexit))
        if not cur:
            break
    return _GroupAdvance(early_fail, early_succeed, cur)


def _groups_outcomes(
    groups: Sequence[tuple[_Step, ...]], start: int, initial_states: set[_ShellState], ctx: _ChainContext
) -> tuple[bool, bool]:
    states = set(initial_states)
    early_fail = False
    early_succeed = False
    for group in groups[start:]:
        if not states:
            break
        adv = _advance_group(group, states, ctx)
        early_fail |= adv.early_fail
        early_succeed |= adv.early_succeed
        states = adv.states
    can_fail = early_fail or any(not state.ok for state in states)
    can_succeed = early_succeed or any(state.ok for state in states)
    return can_fail, can_succeed


def _group_dp(
    group: tuple[_Step, ...],
    ctx: _ChainContext,
    *,
    errexit: bool,
    prev_ok: bool | None,
    target_early: bool,
) -> tuple[bool, list[bool]]:
    errexit_at: list[bool] = []
    cur_e = errexit
    for step in group:
        if step.verb == "set" and not _step_failed_before_read(step, ctx):
            cur_e = _set_errexit(step.args, cur_e)
        errexit_at.append(cur_e)
    if_true, if_false = (False, False) if target_early else (False, True)
    cannot_succeed = [False] * len(group)
    ran_can = False
    for index in range(len(group) - 1, -1, -1):
        step = group[index]
        is_last = index == len(group) - 1
        failed_before = _step_failed_before_read(step, ctx)
        if step.verb == "exit" and not failed_before:
            ex = _exit_ok(step.args)
            if ex is None:
                if index == 0:
                    ran_can = prev_ok is not True
                else:
                    ran_can = step.joined == "||"
            else:
                ran_can = not ex
        else:
            step_if_true = if_true
            step_if_false = True if (is_last and errexit_at[index]) else if_false
            cannot_succeed[index] = not step_if_true
            can_fail, can_succeed = _step_outcomes(step, ctx)
            ran_can = (can_succeed and step_if_true) or (can_fail and step_if_false)
        if index > 0:
            if step.joined == "&&":
                if_true = ran_can
            elif step.joined == "||":
                if_false = ran_can
    return ran_can, cannot_succeed


def _chain_outcomes(steps: Sequence[_Step], ctx: _ChainContext, *, errexit: bool = False) -> tuple[bool, bool]:
    if not steps:
        return False, True
    if _has_syntax_error(ctx.errors) and not any(step.inner for step in steps):
        return True, False
    return _groups_outcomes(_groups(steps), 0, {_ShellState(True, errexit)}, ctx)


def _step_outcomes(step: _Step, ctx: _ChainContext) -> tuple[bool, bool]:
    failed_before = _step_failed_before_read(step, ctx)
    if step.inner:
        return (True, False) if failed_before else _chain_outcomes(step.inner, ctx, errexit=step.inner_errexit)
    if step.reads:
        has_err = failed_before or bool(_failed_operands(step, ctx))
        return has_err, not has_err
    ok = _non_read_ok(step, ctx)
    return ok is not True, ok is not False


class SkillReads:
    """The skills-lock files under one skills tree that a run read, by their path in the tree.

    Fed the harness's own tool calls: Claude's Read and Skill, Gemini's
    read_file and view_file, and the file operands of read commands (cat,
    sed, head ...) in shell tools. A `test -f`, `ls` or `grep` is not a read.
    A call's files count only once its result arrives. A rejected tool call,
    failed file read, refused Skill, syntax-error shell call, or failed shell
    call with no output or no step that can explain its non-zero exit loads
    nothing. A failed shell call drops steps that failed before reading
    (redirects, missing commands, invalid options), operands named in its
    output, and steps behind a failed `&&` or succeeded `||`."""

    def __init__(self, root: str, locked: frozenset[str]):
        self.root = posixpath.normpath(root)
        self.locked = locked
        self.skills = {
            posixpath.basename(posixpath.dirname(rel)): rel
            for rel in sorted(locked)
            if posixpath.basename(rel) == "SKILL.md"
        }
        self.read: set[str] = set()
        self.pending: dict[str, tuple[_Step, ...]] = {}

    @classmethod
    def pinned(cls, root: str, pin: Pin) -> SkillReads:
        trees = (("pstack", pin.files), ("factory", pin.factory), ("cursor-team-kit", pin.kit))
        return cls(root, frozenset(f"{tree}/{rel}" for tree, rows in trees for rel, _ in rows))

    def file_read(self, call_id: str, path: str | None) -> None:
        if not path:
            return
        found: dict[str, str | None] = {}
        self._path(found, path, None)
        self._started(call_id, (_Step("always", None, (), (), (), dict.fromkeys(found), ()),))

    def claude_tool(self, call_id: str, name: str, data: dict) -> None:
        if name == "Read":
            self.file_read(call_id, _str(data.get("file_path")))
            return
        if name == "Bash":
            self.command(call_id, _command_text(data.get("command")))
            return
        found: dict[str, str | None] = {}
        if name == "Skill":
            rel = self.skills.get((_str(data.get("skill")) or "").rpartition(":")[2])
            if rel is not None:
                found[rel] = None
        self._started(call_id, (_Step("always", None, (), (), (), found, ()),))

    def command(self, call_id: str, text: str) -> None:
        try:
            steps = self._script(text, None)
        except ValueError:
            return
        self._started(call_id, steps)

    def finished(self, call_id: str, error: bool, output: str) -> None:
        steps = self.pending.pop(call_id, ())
        if not error:
            self.read |= _found(steps)
        elif output.strip():
            ctx = _chain_context(steps, _error_lines(output), output)
            if not ctx.content_lines:
                return
            ledger = _RunLedger()
            self._chain(steps, ctx, must_fail=True, ledger=ledger)
            self.read |= ledger.resolved(content_lines=ctx.content_lines, root=self.root)

    def row(self) -> str:
        return json.dumps(sorted(self.read))

    def _chain(
        self,
        steps: Sequence[_Step],
        ctx: _ChainContext,
        *,
        must_fail: bool,
        errexit: bool = False,
        ledger: _RunLedger,
        inherited_uncertain: bool = False,
    ) -> bool | None:
        if not steps:
            return None
        if _has_syntax_error(ctx.errors) and not any(step.inner for step in steps):
            return False
        groups = _groups(steps)
        if must_fail:
            can_fail, _ = _chain_outcomes(steps, ctx, errexit=errexit)
            if not can_fail:
                return False
        states: set[_ShellState] = {_ShellState(True, errexit)}
        group_uncertain = inherited_uncertain
        prev_ok: bool | None = True
        cur_errexit = errexit
        ok: bool | None = None
        for group_index, group in enumerate(groups):
            adv = _advance_group(group, states, ctx)
            is_last_group = group_index == len(groups) - 1
            suffix_can_fail = (
                False
                if is_last_group
                else _groups_outcomes(groups, group_index + 1, adv.states, ctx)[0]
            )
            group_must_fail = must_fail and not suffix_can_fail
            if group_must_fail:
                _, cannot_succeed = _group_dp(
                    group,
                    ctx,
                    errexit=cur_errexit,
                    prev_ok=prev_ok,
                    target_early=not is_last_group,
                )
            else:
                cannot_succeed = [False] * len(group)
            if group_uncertain:
                ledger.new_branch()
            ok = None
            branch_join: str | None = None
            exited = False
            exit_status: bool | None = None
            for index, step in enumerate(group):
                if index == 0:
                    step_uncertain = group_uncertain
                elif step.joined == "&&":
                    if ok is False:
                        continue
                    if ok is True:
                        step_uncertain = group_uncertain
                    else:
                        step_uncertain = True
                        if branch_join != "&&":
                            ledger.new_branch()
                        branch_join = "&&"
                elif step.joined == "||":
                    if ok is True:
                        continue
                    if ok is False:
                        step_uncertain = group_uncertain
                    else:
                        step_uncertain = True
                        ledger.new_branch()
                        branch_join = "||"
                else:
                    step_uncertain = group_uncertain

                failed_before = _step_failed_before_read(step, ctx)
                if step.verb == "exit" and not failed_before:
                    step_ok = _exit_ok(step.args)
                    if step_ok is None:
                        step_ok = prev_ok if index == 0 else (True if step.joined == "&&" else False)
                    if index == 0 or ok is not None:
                        exited = True
                        exit_status = step_ok
                        break
                    group_uncertain = True
                    ok = False if step.joined == "&&" else True
                    continue

                if step.inner:
                    step_ok = (
                        False
                        if failed_before
                        else self._chain(
                            step.inner,
                            ctx,
                            must_fail=cannot_succeed[index],
                            errexit=step.inner_errexit,
                            ledger=ledger,
                            inherited_uncertain=step_uncertain,
                        )
                    )
                elif step.reads:
                    if failed_before:
                        step_ok = False
                    else:
                        failed_ops = _failed_operands(step, ctx)
                        if failed_ops:
                            step_ok = False
                            kept = {
                                rel
                                for rel, operand in step.found.items()
                                if operand is not None and operand not in ctx.output
                            }
                            ledger.record_read(kept, uncertain=step_uncertain)
                            succeeded_ops = [operand for _, operand in step.reads if operand not in failed_ops]
                            if succeeded_ops:
                                read_paths = None if step_uncertain else _plain_read_paths(step, succeeded_ops)
                                ledger.record_stdout(uncertain=step_uncertain, read_paths=read_paths)
                        elif cannot_succeed[index]:
                            step_ok = False
                        else:
                            step_ok = True
                            kept = {
                                rel
                                for rel, operand in step.found.items()
                                if operand is not None and operand not in ctx.output
                            }
                            ledger.record_read(kept, uncertain=step_uncertain)
                            read_paths = (
                                None
                                if step_uncertain
                                else _plain_read_paths(step, [operand for _, operand in step.reads])
                            )
                            ledger.record_stdout(uncertain=step_uncertain, read_paths=read_paths)
                else:
                    step_ok = _non_read_ok(step, ctx)
                    if step_ok is None and cannot_succeed[index]:
                        step_ok = False
                    if step.verb == "set" and step_ok is True and not step_uncertain:
                        cur_errexit = _set_errexit(step.args, cur_errexit)
                    if not failed_before and step_ok is not False and not _is_silent_step(step):
                        lines = None if step_uncertain else _echo_lines(step)
                        ledger.record_stdout(uncertain=step_uncertain, lines=lines)

                if index == 0:
                    ok = step_ok
                elif step.joined == "&&":
                    ok = step_ok if ok is True else (False if step_ok is False else None)
                elif step.joined == "||":
                    ok = step_ok if ok is False else (True if step_ok is True else None)
                else:
                    ok = step_ok

            if exited:
                return exit_status
            if not adv.states:
                if adv.early_fail and not adv.early_succeed:
                    return False
                if adv.early_succeed and not adv.early_fail:
                    return True
                return None
            if group_must_fail and not is_last_group:
                return False
            if adv.early_fail or adv.early_succeed:
                if not any(_group_has_observed_error(later, ctx) for later in groups[group_index + 1 :]):
                    group_uncertain = True
            states = adv.states
            prev_ok = ok
            next_errexits = {state.errexit for state in adv.states}
            if len(next_errexits) == 1:
                cur_errexit = next(iter(next_errexits))
        return ok

    def _started(self, call_id: str, steps: tuple[_Step, ...]) -> None:
        if _found(steps):
            self.pending[call_id] = steps

    def _path(self, found: dict[str, str | None], operand: str, base: str | None) -> None:
        path = _resolved_path(operand, base)
        if path is None:
            return
        rel = path[len(self.root) + 1 :]
        if path.startswith(self.root + "/") and rel in self.locked:
            found[rel] = operand

    def _script(self, script: str, base: str | None) -> tuple[_Step, ...]:
        steps: list[_Step] = []
        for joined, words, redirects in _simple_commands(script):
            words = list(itertools.dropwhile(lambda word: word in _SHELL_WORDS, words))
            if words or redirects:
                step, base = self._step_from_words(joined, words, redirects, base)
                steps.append(step)
        return tuple(steps)

    def _step_from_words(
        self, joined: str, words: list[str], redirects: list[str], base: str | None
    ) -> tuple[_Step, str | None]:
        words = list(itertools.dropwhile(lambda word: word in _SHELL_WORDS or _ASSIGNMENT.match(word), words))
        if not words:
            return _Step(joined, None, (), tuple(redirects), (), {}, ()), base
        verb, args = posixpath.basename(words[0]), words[1:]
        if verb == "cd":
            target = _cd_target(args)
            next_base = None if target is None else _resolved_path(target, base)
            return _Step(joined, verb, tuple(args), tuple(redirects), (), {}, ()), next_base
        if verb in _SHELLS:
            parsed = _shell_c_script(args)
            if parsed is not None:
                inner_script, inner_errexit = parsed
                inner = self._script(inner_script, base)
                return _Step(joined, verb, tuple(args), tuple(redirects), (), {}, inner, inner_errexit), base
        if verb in _VALUED_OPTIONS:
            reads: list[tuple[str, str]] = []
            found: dict[str, str | None] = {}
            for operand in _read_operands(verb, args):
                reads.append((verb, operand))
                self._path(found, operand, base)
            return _Step(joined, verb, tuple(args), tuple(redirects), tuple(reads), found, (), base=base), base
        return _Step(joined, verb, tuple(args), tuple(redirects), (), {}, ()), base


def skill_reads(root: str | None, log: Log) -> SkillReads | None:
    if root is None:
        return None
    try:
        return SkillReads.pinned(root, load_pin(FACTORY_CHECKOUT))
    except (OSError, ValueError, UnicodeError) as exc:
        log(f"telemetry: skill reads not recorded (skills.lock: {type(exc).__name__})")
        return None


_ACTIVITY_PATH = re.compile(r"[A-Za-z0-9_./-]+")
_COMMAND_NAME = re.compile(r"[A-Za-z0-9_.+-]+")
_ENV_VALUED_SHORT = frozenset("uCSaP")
_ENV_VALUED_LONG = frozenset({"--unset", "--chdir", "--split-string", "--argv0"})
_ENV_SPLIT = ("-S", "--split-string")


def _activity_path(root: Path | None, value: object, scrub: Callable[..., str]) -> str | None:
    if root is None or not isinstance(value, str) or not _ACTIVITY_PATH.fullmatch(value):
        return None
    path = Path(value)
    if ".." in path.parts or not root.is_absolute():
        return None
    try:
        canonical = root.resolve(strict=True)
        if not canonical.is_dir():
            return None
        if path.is_absolute():
            if not path.is_relative_to(root) and not path.is_relative_to(canonical):
                return None
        else:
            path = root / path
        missing: list[str] = []
        while True:
            try:
                path.lstat()
            except FileNotFoundError:
                if path == path.parent:
                    return None
                missing.append(path.name)
                path = path.parent
            else:
                break
        relative = path.resolve(strict=True).joinpath(*reversed(missing)).relative_to(canonical).as_posix()
    except (OSError, ValueError, RuntimeError):
        return None
    if relative == "." or not _ACTIVITY_PATH.fullmatch(relative):
        return None
    return relative if scrub(relative, SCRUB_LIMIT) == relative else None


def _remote_activity_path(root: str, value: object) -> str | None:
    """A path in a checkout on another machine, judged by its text alone."""
    root = root.rstrip("/")
    if not root.startswith("/") or not isinstance(value, str) or not _ACTIVITY_PATH.fullmatch(value):
        return None
    if value.startswith("/"):
        if not value.startswith(root + "/"):
            return None
        value = value[len(root) + 1 :]
    parts = [part for part in value.split("/") if part not in ("", ".")]
    if not parts or ".." in parts:
        return None
    return "/".join(parts)


_ENV_VARIABLE = re.compile(r"[A-Za-z_]\w*", re.ASCII)


class _Expanded(str):
    """An `env -S` word holding a ${VARIABLE}, kept as its unexpanded text.

    `prefix` is its text before the first expansion, the part env's own parsing can rely on."""

    prefix: str

    def __new__(cls, text: str, prefix: str) -> "_Expanded":
        word = super().__new__(cls, text)
        word.prefix = prefix
        return word


_ENV_ESCAPES = {"f": "\f", "n": "\n", "r": "\r", "t": "\t", "v": "\v", "#": "#", "$": "$", "\\": "\\", '"': '"', "'": "'"}


def _env_split(value: str) -> list[str] | None:
    """The words `env -S value` makes, or None where env would fail.

    A word with a ${VARIABLE} in it comes back as an _Expanded of its unexpanded text."""
    words: list[str] = []
    word: list[str] = []
    started = False
    prefix: str | None = None
    quote = ""

    def close() -> None:
        nonlocal started, prefix
        if started:
            text = "".join(word)
            words.append(text if prefix is None else _Expanded(text, prefix))
            word.clear()
            started = False
            prefix = None

    chars = iter(value)
    for char in chars:
        if quote == "'":
            if char == "'":
                quote = ""
            elif char == "\\":
                escaped = next(chars, None)
                if escaped is None:
                    return None
                word.extend(escaped if escaped in "\\'" else char + escaped)
            else:
                word.append(char)
            continue
        if char == "\\":
            escaped = next(chars, None)
            if escaped == "c" and not quote:
                break
            if escaped == "_" and not quote:
                close()
            elif escaped == "_":
                word.append(" ")
            elif escaped in _ENV_ESCAPES:
                word.append(_ENV_ESCAPES[escaped])
                started = True
            else:
                return None
        elif char == "$":
            if next(chars, None) != "{":
                return None
            name = ""
            for char in chars:
                if char == "}":
                    break
                name += char
            else:
                return None
            if not _ENV_VARIABLE.fullmatch(name):
                return None
            if prefix is None:
                prefix = "".join(word)
            word.append("${" + name + "}")
            started = True
        elif quote:
            if char == '"':
                quote = ""
            else:
                word.append(char)
        elif char in "'\"":
            quote = char
            started = True
        elif char in " \t\n\r\v\f":
            close()
        elif char == "#" and not started:
            break
        else:
            word.append(char)
            started = True
    if quote:
        return None
    close()
    return words


def _expansion_is_a_value(word: _Expanded) -> bool:
    """Whether env reads the ${VARIABLE} in `word` only as an assignment or option value, never as a split string."""
    if _ASSIGNMENT.match(word.prefix):
        return True
    if word.prefix.startswith("--"):
        option, equals, _ = word.prefix.partition("=")
        return bool(equals) and option in _ENV_VALUED_LONG and option not in _ENV_SPLIT
    if word.prefix.startswith("-"):
        for flag in word.prefix[1:]:
            if flag in _ENV_VALUED_SHORT:
                return flag != "S"
    return False


def _env_command(args: list[str]) -> list[str] | None:
    """The command `env <args>` runs, with -S/--split-string values split back in.

    None where an `env -S` ${VARIABLE} could change which command that is."""
    args = list(args)
    while args:
        word = args.pop(0)
        if isinstance(word, _Expanded) and not _expansion_is_a_value(word):
            return None
        if word == "--":
            break
        if _ASSIGNMENT.match(word) or word == "-":
            continue
        if word.startswith("--"):
            option, equals, value = word.partition("=")
            if option in _ENV_VALUED_LONG and not equals:
                if not args:
                    return None
                value = args.pop(0)
            if option in _ENV_SPLIT:
                split = None if isinstance(value, _Expanded) else _env_split(value)
                if split is None:
                    return None
                args[:0] = split
            continue
        if not word.startswith("-"):
            args.insert(0, word)
            break
        for index, flag in enumerate(word[1:], start=2):
            if flag in _ENV_VALUED_SHORT:
                value = word[index:]
                if not value:
                    if not args:
                        return None
                    value = args.pop(0)
                if flag == "S":
                    split = None if isinstance(value, _Expanded) else _env_split(value)
                    if split is None:
                        return None
                    args[:0] = split
                break
    command = list(itertools.dropwhile(lambda word: _ASSIGNMENT.match(word), args))
    return None if command and isinstance(command[0], _Expanded) else command


def _command_name(command: str) -> str | None:
    try:
        commands = _simple_commands(command)
    except ValueError:
        return None
    for _, words, _ in commands:
        words = list(itertools.dropwhile(lambda word: word in _SHELL_WORDS or _ASSIGNMENT.match(word), words))
        if words and posixpath.basename(words[0]) == "env":
            words = _env_command(words[1:])
            if words is None:
                return None
        if not words:
            continue
        verb = posixpath.basename(words[0])
        if verb in _SHELLS:
            parsed = _shell_c_script(words[1:])
            if parsed is not None:
                script = next(index for index, word in enumerate(words) if word is parsed[0])
                if any(isinstance(word, _Expanded) for word in words[1 : script + 1]):
                    return None
                return _command_name(parsed[0])
        return verb
    return None


_REDACTED_ONLY = re.compile(r"\[(?:redacted(?:-[a-z-]+)?|path)\]")


class _OpenCall(NamedTuple):
    step: dict
    command: str | None
    identity: bytes
    replay_call_id: str = ""
    raw_call_id: str = ""
    replay_call_seq: int = 0
    replay_call_id_pinned: bool = False
    detail: str | None = None
    detailed: bool = True


def _normalize_raw_call_id(raw_call_id: object) -> str:
    if isinstance(raw_call_id, str):
        return raw_call_id
    if isinstance(raw_call_id, int) and not isinstance(raw_call_id, bool):
        return str(raw_call_id)
    return ""


def _call_identity(operation: object, operands: object) -> bytes:
    return hashlib.sha256(json.dumps([operation, operands], sort_keys=True).encode()).digest()


class Summary:
    """Everything the dashboard shows of one run, from its events.

    text=False (ORCH_TELEMETRY=counters) keeps the counters only: no live
    run text is read into memory or stored, and its columns stay NULL."""

    def __init__(
        self, harness: str, scrub: Callable[..., str], *, text: bool = True, skills: SkillReads | None = None,
        checkout_root: Path | None = None, replay: Replay | None = None,
    ):
        self.harness = harness
        self.replay = replay
        self.receipt_scenarios: frozenset[str] = frozenset()
        self.receipt_ends: list[str] = []
        self._replay_live = {"plan": "[]", "subagents": "[]"}
        self._replay_agents: dict[int, tuple[str, float | None]] = {}  # each sub-agent's state as replay last sent it
        self.scrub = scrub
        self.live = LiveRun() if text else None
        self.checkout_root = checkout_root
        self.remote_checkout_root: str | None = None
        self._activity: tuple[dict, str] | None = None
        self.skills = skills
        self.events = 0
        self.turns = 0
        self.tool_calls: Counter[str] = Counter()
        self._files: set[str] = set()  # for the count only; never stored
        self.files_touched = 0
        self.commands = 0
        self.test_runs = 0
        self.tests_passed: int | None = None
        self.tests_failed: int | None = None
        self.suite_wait_seconds: int | None = None
        self.tokens_in = 0
        self.tokens_cached = 0
        self.tokens_cache_write = 0
        self.tokens_out = 0
        self.usage_seen = False
        self.cost_usd: float | None = None
        self.last_event_at: float | None = None
        self.cli_reason: str | None = None
        self.steps: deque[dict] = deque(maxlen=RECENT_STEPS)
        self._open: dict[str, _OpenCall] = {}
        self._replay_call_seq = 0
        self._seen_items: set[str] = set()
        self._last_failure: bytes | None = None
        self._failure_streak = 0
        self._tests_failing = False
        self._messages: dict[str, tuple[int, int, int]] = {}
        self._step_usage: dict[str, tuple[int, int, int]] = {}
        self._totals = False
        self._last_total_by_thread: dict[str, dict] = {}
        self.thread_id: str | None = None
        self.harness_session_id: str | None = None
        self.model: str | None = None
        self.paused = False
        self._version = 0
        self._peak_turns = 0
        self._peak_tokens_in = 0
        self._peak_tokens_cached = 0
        self._peak_tokens_out = 0
        self._prior_replay: dict[int, dict[str, Any]] = {}
        self._prior_replay_max_seq = 0
        self._prior_open_calls: dict[int, str] = {}
        self._prior_open_calls_max_seq = 0
        self._prior_row: _PriorRow | None = None
        self._raw_tool_labels: dict[str, str] = {}

    def set_prior_redaction(
        self,
        prior_replay: dict[int, dict[str, Any]],
        prior_row: _PriorRow | None,
        prior_open_calls: dict[int, str] | None = None,
    ) -> None:
        self._prior_replay = dict(prior_replay)
        self._prior_replay_max_seq = max(self._prior_replay, default=0)
        self._prior_open_calls = dict(prior_open_calls) if prior_open_calls else {}
        self._prior_open_calls_max_seq = max(self._prior_open_calls, default=0)
        self._prior_row = prior_row
        if self.replay is not None:
            self.replay._on_emit = self._align_prior_assistant if self._prior_replay else None

    def _maybe_finish_prior_redaction(self) -> None:
        if not self._prior_replay and self._prior_row is None:
            self._raw_tool_labels.clear()
            if self.replay is not None:
                self.replay._on_emit = None

    def _prune_prior_replay(self, seq: int) -> None:
        if self._prior_replay and seq >= self._prior_replay_max_seq:
            self._prior_replay.clear()
        if self._prior_open_calls and seq >= self._prior_open_calls_max_seq:
            self._prior_open_calls.clear()
        self._maybe_finish_prior_redaction()

    def _refresh_replay_live(self, live: Mapping[str, Any], *, skip: Collection[str] = ()) -> None:
        for column in ("plan", "subagents"):
            if column not in skip and self._replay_live[column] != "[]":
                self._replay_live[column] = live[column]

    def _rescrub_accumulated(self) -> None:
        raw_labels = self._raw_tool_labels
        rebuilt: Counter[str] = Counter()
        new_raw_labels: dict[str, str] = {}
        for key, count in self.tool_calls.items():
            if key == "other":
                rebuilt[key] += count
                continue
            raw = raw_labels.get(key, key)
            new_key = self.scrub(raw) or "unknown"
            if new_key not in rebuilt and len(rebuilt) >= MAX_TOOL_TYPES:
                new_key = "other"
            rebuilt[new_key] += count
            if key in raw_labels and new_key != "other":
                new_raw_labels[new_key] = raw
        self.tool_calls = rebuilt
        seen_steps: set[int] = set()
        for step in itertools.chain(self.steps, (entry.step for entry in self._open.values())):
            ident = id(step)
            if ident in seen_steps:
                continue
            seen_steps.add(ident)
            if step.get("kind") == "tool" and isinstance(step.get("label"), str):
                old_label = step["label"]
                raw = raw_labels.get(old_label, old_label)
                new_label = self.scrub(raw) or "unknown"
                step["label"] = new_label
                if old_label in raw_labels and new_label != "other":
                    new_raw_labels[new_label] = raw
        if self._prior_replay or self._prior_row is not None:
            self._raw_tool_labels = new_raw_labels
        if self._activity is not None:
            act_step, act_text = self._activity
            scrubbed = self.scrub(act_text, ACTIVITY_LIMIT)
            if scrubbed != act_text and HIDDEN in scrubbed:
                self._activity = (act_step, scrubbed)
        if not getattr(self.scrub, "blind", False):
            for open_key, entry in list(self._open.items()):
                if entry.replay_call_id_pinned or not entry.raw_call_id:
                    continue
                cleaned = cut_host_paths(self.scrub(entry.raw_call_id, LABEL_LIMIT))
                if cleaned == entry.replay_call_id or (
                    entry.replay_call_seq > 0 and entry.replay_call_id == f"{cleaned}-{entry.replay_call_seq}"
                ):
                    continue
                fallback = f"call-{entry.replay_call_seq}" if entry.replay_call_seq > 0 else "call-1"
                candidate = fallback if not cleaned or _REDACTED_ONLY.fullmatch(cleaned) else cleaned
                other_active = {
                    other.replay_call_id
                    for other_key, other in self._open.items()
                    if other_key != open_key and other.replay_call_id
                }
                if candidate in other_active:
                    if candidate != fallback:
                        candidate = f"{candidate}-{entry.replay_call_seq}"
                    while candidate in other_active:
                        self._replay_call_seq += 1
                        candidate = f"call-{self._replay_call_seq}"
                self._open[open_key] = entry._replace(replay_call_id=candidate)

    def _learn_prior_call_id(self, raw_call_id: str, prior_call_id: str, call_seq: int) -> bool:
        if not raw_call_id or HIDDEN not in prior_call_id:
            return False
        learn = getattr(self.scrub, "learn_prior_redaction", None)
        if not callable(learn):
            return False
        if learn(raw_call_id, prior_call_id, limit=LABEL_LIMIT, cut_paths=True, store_override=False):
            return True
        suffix = f"-{call_seq}"
        if call_seq > 0 and prior_call_id.endswith(suffix) and not raw_call_id.endswith(suffix):
            stripped = prior_call_id[: -len(suffix)]
            if HIDDEN in stripped:
                return bool(learn(raw_call_id, stripped, limit=LABEL_LIMIT, cut_paths=True, store_override=False))
        return False

    def _align_prior_assistant(self, seq: int, kind: str, raw_text: str) -> None:
        prior_rec = self._prior_replay.pop(seq, None)
        if prior_rec is not None and prior_rec.get("kind") == kind:
            prior_text = prior_rec.get("text")
            learn = getattr(self.scrub, "learn_prior_redaction", None)
            if (
                callable(learn)
                and isinstance(prior_text, str)
                and HIDDEN in prior_text
                and len(raw_text.encode("utf-8", errors="replace")) <= PREVIEW_BYTES
            ):
                preserve_lines = kind == "assistant" and ("\n" in prior_text or "\n" not in raw_text)
                if learn(raw_text, prior_text, limit=SCRUB_LIMIT, cut_paths=False, store_override=False, preserve_lines=preserve_lines):
                    self._rescrub_accumulated()
        self._prune_prior_replay(seq)

    def _align_prior_step_record(
        self,
        seq: int,
        expected_kind: str,
        label: str,
        *,
        raw_call_id: str = "",
        call_seq: int = 0,
    ) -> None:
        prior_rec = self._prior_replay.pop(seq, None)
        if prior_rec is not None and prior_rec.get("kind") == expected_kind:
            learn = getattr(self.scrub, "learn_prior_redaction", None)
            if callable(learn):
                learned = False
                prior_title = prior_rec.get("title")
                if isinstance(prior_title, str) and HIDDEN in prior_title:
                    raw_label = self._raw_tool_labels.get(label, label)
                    learned |= bool(learn(raw_label, prior_title, limit=LABEL_LIMIT, cut_paths=False))
                prior_call_id = prior_rec.get("call_id")
                if expected_kind == "tool_start" and isinstance(prior_call_id, str) and HIDDEN in prior_call_id:
                    learned |= self._learn_prior_call_id(raw_call_id, prior_call_id, call_seq)
                if learned:
                    self._rescrub_accumulated()
        self._prune_prior_replay(seq)

    def _align_prior_finished_record(
        self,
        seq: int,
        label: str,
        output: str,
        *,
        raw_call_id: str = "",
        call_seq: int = 0,
    ) -> None:
        prior_rec = self._prior_replay.pop(seq, None)
        if prior_rec is not None and prior_rec.get("kind") == "tool_end":
            learn = getattr(self.scrub, "learn_prior_redaction", None)
            if callable(learn):
                learned = False
                prior_title = prior_rec.get("title")
                if isinstance(prior_title, str) and HIDDEN in prior_title:
                    raw_label = self._raw_tool_labels.get(label, label)
                    learned |= bool(learn(raw_label, prior_title, limit=LABEL_LIMIT, cut_paths=False))
                prior_output = prior_rec.get("output_preview")
                if (
                    isinstance(prior_output, str)
                    and HIDDEN in prior_output
                    and len(output.encode("utf-8", errors="replace")) <= PREVIEW_BYTES
                ):
                    learned |= bool(
                        learn(output, prior_output, limit=SCRUB_LIMIT, cut_paths=False, store_override=False)
                    )
                prior_call_id = prior_rec.get("call_id")
                if isinstance(prior_call_id, str) and HIDDEN in prior_call_id:
                    learned |= self._learn_prior_call_id(raw_call_id, prior_call_id, call_seq)
                if learned:
                    self._rescrub_accumulated()
        self._prune_prior_replay(seq)

    def _align_prior_plan(self, prior_plan: Sequence[Any]) -> bool:
        if self.live is None:
            return False
        learn = getattr(self.scrub, "learn_prior_redaction", None)
        if not callable(learn):
            return False
        window = self.live._window()
        if len(window) != len(prior_plan):
            return False
        learned = False
        for raw_item, prior_item in zip(window, prior_plan):
            if (
                isinstance(prior_item, dict)
                and prior_item.get("status") == raw_item.get("status")
                and isinstance(prior_item.get("text"), str)
                and HIDDEN in prior_item["text"]
            ):
                learned |= bool(learn(raw_item["text"], prior_item["text"], limit=TASK_TEXT_LIMIT, cut_paths=True))
        return learned

    def _align_prior_subagents(self, prior_subagents: Sequence[Any]) -> bool:
        """Learn what a prior run hid in sub-agent rows: by stable id, else by rail position."""
        if self.live is None:
            return False
        learn = getattr(self.scrub, "learn_prior_redaction", None)
        if not callable(learn):
            return False
        by_id = {agent["id"]: agent for agent in self.live.subagents.values()}
        kept = self.live._kept_subagents()
        if all(isinstance(prior, dict) and isinstance(prior.get("id"), int) for prior in prior_subagents):
            pairs = [(by_id.get(prior["id"]), prior) for prior in prior_subagents]
        elif len(kept) == len(prior_subagents):
            pairs = list(zip(kept, prior_subagents))
        else:
            return False
        learned = False
        for raw_agent, prior_agent in pairs:
            if (
                raw_agent is None
                or not isinstance(prior_agent, dict)
                or prior_agent.get("status") != raw_agent.get("status")
            ):
                continue
            prior_kind = prior_agent.get("kind")
            if isinstance(prior_kind, str) and HIDDEN in prior_kind and raw_agent.get("kind"):
                learned |= bool(learn(raw_agent["kind"], prior_kind, limit=LABEL_LIMIT, cut_paths=True))
            prior_desc = prior_agent.get("description")
            if isinstance(prior_desc, str) and HIDDEN in prior_desc and raw_agent.get("description"):
                learned |= bool(learn(raw_agent["description"], prior_desc, limit=TASK_TEXT_LIMIT, cut_paths=True))
        return learned

    def _align_prior_live_record(self, seq: int, replay_kind: str) -> bool:
        prior_rec = self._prior_replay.pop(seq, None)
        learned = False
        if prior_rec is not None and prior_rec.get("kind") == replay_kind:
            if replay_kind == "plan":
                prior_plan = prior_rec.get("plan")
                if isinstance(prior_plan, list):
                    learned = self._align_prior_plan(prior_plan)
            elif replay_kind == "subagent":
                for column in ("subagents", "updates"):
                    prior_subagents = prior_rec.get(column)
                    if isinstance(prior_subagents, list):
                        learned |= self._align_prior_subagents(prior_subagents)
            if learned:
                self._rescrub_accumulated()
        self._prune_prior_replay(seq)
        return learned

    def _align_prior_row(self, prior_row: _PriorRow) -> bool:
        learn = getattr(self.scrub, "learn_prior_redaction", None)
        if not callable(learn):
            return False
        learned = False
        if prior_row.plan:
            learned |= self._align_prior_plan(prior_row.plan)
        if prior_row.subagents:
            learned |= self._align_prior_subagents(prior_row.subagents)
        raw_current = self.live.current_task_raw() if self.live is not None else None
        if HIDDEN in prior_row.current_task and raw_current:
            learned |= bool(learn(raw_current, prior_row.current_task, limit=TASK_TEXT_LIMIT, cut_paths=True))
        if self.live is not None and HIDDEN in prior_row.last_finished and self.live.last_done:
            learned |= bool(learn(self.live.last_done, prior_row.last_finished, limit=TASK_TEXT_LIMIT, cut_paths=True))
        if HIDDEN in prior_row.live_activity:
            if raw_current:
                learned |= bool(
                    learn(
                        raw_current,
                        prior_row.live_activity,
                        limit=ACTIVITY_LIMIT,
                        cut_paths=True,
                        store_override=False,
                    )
                )
            elif self._activity is not None:
                learned |= bool(
                    learn(
                        self._activity[1],
                        prior_row.live_activity,
                        limit=ACTIVITY_LIMIT,
                        cut_paths=False,
                        store_override=False,
                    )
                )
        if prior_row.steps and len(self.steps) == len(prior_row.steps):
            for raw_step, prior_step in zip(self.steps, prior_row.steps):
                if (
                    raw_step.get("kind") == prior_step.get("kind")
                    and isinstance(prior_step.get("label"), str)
                    and HIDDEN in prior_step["label"]
                    and isinstance(raw_step.get("label"), str)
                ):
                    raw_label = self._raw_tool_labels.get(raw_step["label"], raw_step["label"])
                    learned |= bool(learn(raw_label, prior_step["label"], limit=LABEL_LIMIT, cut_paths=False))
        return learned

    # -- shared --

    def _update_peaks(self) -> None:
        if self.turns > self._peak_turns:
            self._peak_turns = self.turns
        if self.tokens_in > self._peak_tokens_in:
            self._peak_tokens_in = self.tokens_in
        if self.tokens_cached > self._peak_tokens_cached:
            self._peak_tokens_cached = self.tokens_cached
        if self.tokens_out > self._peak_tokens_out:
            self._peak_tokens_out = self.tokens_out

    def set_paused(self, paused: bool) -> bool:
        changed = self.paused != bool(paused)
        self.paused = bool(paused)
        if changed:
            self._version += 1
        return changed

    def record_steer(
        self, actor: str, op: str, text: str | None, status: str, pinned_to_pr: bool = False,
        *, now: float | None = None,
    ) -> None:
        if self.replay is None:
            return
        self.replay.emit(
            time.time() if now is None else now, "steer",
            actor=self.scrub(actor), op=self.scrub(op),
            text=None if text is None else self.replay.preview(text),
            status=self.scrub(status), pinned_to_pr=bool(pinned_to_pr),
        )

    def feed(self, event: dict, now: float) -> None:
        if event.get("type") == STEER_EVENT:
            return
        self.events += 1
        self._version += 1
        self.last_event_at = now
        if (session_id := harness_session_id(self.harness, event)) is not None:
            self.harness_session_id = session_id
        own = harnesses.find(self.harness)
        tracking_prior = bool(self._prior_replay or self._prior_row is not None)
        before_raw = (
            self.live.raw_replay_state()
            if tracking_prior and self.replay is not None and self.live is not None
            else None
        )
        for driver in sorted(harnesses.all_drivers(), key=lambda driver: driver is not own):
            kind = driver.event_kind(event)
            if isinstance(kind, str) and driver.handles_event(kind):
                driver.parse_event(self, kind, event, now)
                self._update_peaks()
                if self.replay is not None and self.live is not None:
                    live = self.live.row(self.scrub)
                    if before_raw is not None:
                        after_raw = self.live.raw_replay_state()
                        for column in ("plan", "subagents"):
                            if after_raw[column] == before_raw[column] and self._replay_live[column] != "[]":
                                self._replay_live[column] = live[column]
                    dirty = {
                        column for column in ("plan", "subagents") if live[column] != self._replay_live[column]
                    }
                    updates = self._off_rail_updates()
                    if updates:
                        dirty.add("subagents")
                    for column, replay_kind in (("plan", "plan"), ("subagents", "subagent")):
                        if column in dirty:
                            fields = {column: json.loads(live[column])}
                            if column == "subagents":
                                if updates:
                                    fields["updates"] = self.live.subagent_rows(self.scrub, updates)
                                self._sent_subagents(updates)
                            seq = self.replay.emit(now, replay_kind, **fields)
                            self._replay_live[column] = live[column]
                            dirty.discard(column)
                            if (
                                seq is not None
                                and self._prior_replay
                                and self._align_prior_live_record(seq, replay_kind)
                            ):
                                live = self.live.row(self.scrub)
                                self._refresh_replay_live(live, skip=dirty)
                break
        if self._prior_row is not None:
            if self.events == self._prior_row.events:
                prior_row = self._prior_row
                self._prior_row = None
                if self._align_prior_row(prior_row):
                    self._rescrub_accumulated()
                    if self.live is not None:
                        self._refresh_replay_live(self.live.row(self.scrub))
                self._maybe_finish_prior_redaction()
            elif self.events > self._prior_row.events:
                self._prior_row = None
                self._maybe_finish_prior_redaction()

    def _off_rail_updates(self) -> list[dict]:
        """Sub-agents outside the rail snapshot whose state changed since replay last sent them."""
        kept = {agent["id"] for agent in self.live._kept_subagents()}
        return [
            agent for agent in self.live.subagents.values()
            if agent["id"] not in kept and self._replay_agents.get(agent["id"]) != (agent["status"], agent["finished_at"])
        ]

    def _sent_subagents(self, updates: list[dict]) -> None:
        tracked = {agent["id"]: agent for agent in self.live.subagents.values()}
        self._replay_agents = {ident: state for ident, state in self._replay_agents.items() if ident in tracked}
        for agent in [*self.live._kept_subagents(), *updates]:
            self._replay_agents[agent["id"]] = (agent["status"], agent["finished_at"])

    def _tool(self, name: str) -> str:
        """Count a call of the harness's tool `name`; its label for the step."""
        key = self.scrub(name) or "unknown"
        if key not in self.tool_calls and len(self.tool_calls) >= MAX_TOOL_TYPES:
            key = "other"
        if (self._prior_replay or self._prior_row is not None) and key != "other":
            self._raw_tool_labels[key] = name
        self.tool_calls[key] += 1
        return key

    def _allocate_replay_call_id(self, raw_call_id: object) -> tuple[str, str, int, bool]:
        self._replay_call_seq += 1
        seq = self._replay_call_seq
        raw = _normalize_raw_call_id(raw_call_id)
        prior_id: str | None = None
        if self.replay is not None and self.replay.log.available:
            next_seq = self.replay.seq + 1
            if self._prior_open_calls:
                prior_id = self._prior_open_calls.pop(next_seq, None)
                if next_seq >= self._prior_open_calls_max_seq:
                    self._prior_open_calls.clear()
            if prior_id is None and self._prior_replay:
                prior_rec = self._prior_replay.get(next_seq)
                if prior_rec is not None and prior_rec.get("kind") == "tool_start":
                    cid = prior_rec.get("call_id")
                    if isinstance(cid, str) and cid:
                        prior_id = cid
        if prior_id is not None:
            return prior_id, raw, seq, True
        fallback = f"call-{seq}"
        opaque = False
        if getattr(self.scrub, "blind", False) or not raw.strip():
            candidate = fallback
            opaque = True
        else:
            cleaned = cut_host_paths(self.scrub(raw, LABEL_LIMIT))
            if not cleaned or _REDACTED_ONLY.fullmatch(cleaned):
                candidate = fallback
                opaque = True
            else:
                candidate = cleaned
        active = {entry.replay_call_id for entry in self._open.values() if entry.replay_call_id}
        if candidate in active:
            if candidate != fallback:
                candidate = f"{candidate}-{seq}"
            while candidate in active:
                self._replay_call_seq += 1
                candidate = f"call-{self._replay_call_seq}"
                opaque = True
        return candidate, raw, seq, opaque

    def _step(
        self,
        now: float,
        kind: str,
        label: str,
        status: str,
        *,
        call_id: str | None = None,
        raw_call_id: str = "",
        call_seq: int = 0,
        detail: str | None = None,
    ) -> dict:
        """A step is its kind, status and a fixed label: never text from its arguments."""
        step = {"at": now, "kind": kind, "status": status, "label": label}
        self.steps.append(step)
        if self.replay is not None:
            replay_kind = "error" if kind == "error" else "tool_start"
            fields: dict[str, Any] = {"title": self.replay.preview(label), "status": status}
            if replay_kind == "tool_start":
                if call_id is not None:
                    fields["call_id"] = call_id
                fields["detail"] = detail
            seq = self.replay.emit(now, replay_kind, **fields)
            if seq is not None and self._prior_replay:
                self._align_prior_step_record(
                    seq, replay_kind, label, raw_call_id=raw_call_id, call_seq=call_seq
                )
        return step

    def _record_activity(self, step: dict, verb: str, path: object = None) -> None:
        if self.live is None:
            return
        relative = _activity_path(self.checkout_root, path, self.scrub)
        self._activity = (step, f"{verb} {relative}" if relative else verb)

    def _command_activity(self, step: dict, command: str) -> None:
        self._record_activity(step, "Running tests" if _TEST_COMMAND.search(command) else "Running command")

    def _unscrubbed_detail(self, text: str | None) -> str | None:
        if text is None or getattr(self.scrub, "blind", False):
            return None
        return text[:ACTIVITY_LIMIT] if cut_host_paths(self.scrub(text, SCRUB_LIMIT)) == text else None

    def _path_detail(self, path: object, more: int = 0) -> str | None:
        if self.checkout_root is not None:
            relative = _activity_path(self.checkout_root, path, self.scrub)
        elif self.remote_checkout_root is not None:
            relative = _remote_activity_path(self.remote_checkout_root, path)
        else:
            relative = None
        relative = self._unscrubbed_detail(relative)
        if relative is None or not more:
            return relative
        suffix = f" (+{more} more)"
        return relative[: ACTIVITY_LIMIT - len(suffix)] + suffix

    def _command_detail(self, command: str) -> str | None:
        if _TEST_COMMAND.search(command):
            return self._unscrubbed_detail("Running tests")
        name = _command_name(command)
        return self._unscrubbed_detail(name) if name is not None and _COMMAND_NAME.fullmatch(name) else None

    def _touch(self, path: object) -> bool:
        if not isinstance(path, str) or not path:
            return False
        if path not in self._files:
            self._files.add(path)
            self.files_touched += 1
        return True

    def _new_call(self, call_id: str, identity: bytes) -> bool:
        entry = self._open.get(call_id)
        if call_id in self._seen_items and (entry is None or entry.identity == identity):
            return False
        self._seen_items.add(call_id)
        return True

    def _finished(self, call_id: str, error: bool, output: str, now: float, *, ran: bool = True) -> None:
        if self.skills is not None:
            self.skills.finished(call_id, error, output if ran else "")
        entry = self._open.pop(call_id, None)
        if entry is None:
            return
        step, command, identity, replay_call_id, raw_call_id, call_seq, _, detail, detailed = entry
        step["status"] = "error" if error else "ok"
        counts = None if command is None else self._tests(command, output, ran=ran)
        if self.replay is not None:
            if counts is not None and detailed:
                passed, failed = map(_int, counts)
                detail = self._unscrubbed_detail(f"{passed} passed" + (f", {failed} failed" if failed else ""))
            elif getattr(self.scrub, "blind", False):
                detail = None
            seq = self.replay.emit(
                now,
                "tool_end",
                title=self.replay.preview(step["label"]),
                status=step["status"],
                output_preview=self.replay.preview(output),
                call_id=replay_call_id,
                detail=detail,
            )
            if seq is not None and self._prior_replay:
                self._align_prior_finished_record(
                    seq, step["label"], output, raw_call_id=raw_call_id, call_seq=call_seq
                )
        if error:
            self._failure_streak = self._failure_streak + 1 if identity == self._last_failure else 1
            self._last_failure = identity
        else:
            self._failure_streak = 0
            self._last_failure = None
        if command is not None:
            if ran and counts is not None and self._activity is not None and self._activity[0] is step:
                passed, failed = map(_int, counts)
                details = f"{passed} passed" + (f", {failed} failed" if failed else "")
                self._record_activity(step, f"Running tests ({details})")
            waited = suite_slot.waited(command, output)
            if waited is not None:
                self.suite_wait_seconds = (self.suite_wait_seconds or 0) + waited

    def _tests(self, command: str, output: str, *, ran: bool) -> tuple[int, int] | None:
        if not _TEST_COMMAND.search(command):
            return None
        self.test_runs += 1
        counts = count_tests(command, output)
        if ran:
            self._tests_failing = counts is not None and counts[1] > 0
        if counts is not None:
            self.tests_passed, self.tests_failed = counts
        return counts

    def _record_usage(
        self, bucket: dict[str, tuple[int, int, int]], key: str, totals: tuple[int, int, int]
    ) -> None:
        self.usage_seen = True
        bucket[key] = totals
        self.tokens_in = sum(item[0] for item in bucket.values())
        self.tokens_cached = sum(item[1] for item in bucket.values())
        self.tokens_out = sum(item[2] for item in bucket.values())

    def _error(self, now: float, reason: str) -> None:
        self._step(now, "error", reason, "error")
        self.cli_reason = reason

    # -- Claude Code: --output-format stream-json --

    def _claude(self, kind: str, event: dict, now: float) -> None:
        message = event.get("message")
        if self.replay is not None and kind in ("user", "result"):
            self.replay.flush(now, "assistant")
        if kind == "result":
            self._claude_result(event, now)
            return
        if kind == "system":
            subtype = event.get("subtype")
            if subtype == "init" and self.model is None:
                self.model = exposure.reported_model(event.get("model"))
            if self.live is not None and isinstance(subtype, str) and subtype in _TASK_EVENTS:
                self.live.task_event(subtype, event, now)
            return
        if not isinstance(message, dict):
            return
        content = message.get("content")
        blocks = content if isinstance(content, list) else []
        if kind == "assistant":
            ident = str(message.get("id") or f"anon-{self.events}")
            if ident not in self._messages and not self._totals:
                self.turns += 1
            usage = message.get("usage")
            parsed = self._usage_with_cache_write(usage) if isinstance(usage, dict) and not self._totals else None
            if parsed is not None:
                self._record_usage(self._messages, ident, parsed[0])
            else:
                self._messages.setdefault(ident, (0, 0, 0))
            if self.replay is not None:
                thoughts = [
                    block.get("thinking") if block.get("type") == "thinking" else ""
                    for block in blocks
                    if isinstance(block, dict) and block.get("type") in ("thinking", "redacted_thinking")
                ]
                if thoughts:
                    self.replay.flush(now, "assistant")
                reported = event.get("thinking_duration_ms")
                timed = len(thoughts) == 1 and type(reported) is int and reported >= 0
                for at, thought in enumerate(thoughts):
                    self.replay.thinking(
                        now, f"{ident}:thinking:{at}", thought if isinstance(thought, str) else "", done=True,
                        duration_ms=reported if timed else None,
                    )
                text = "".join(block["text"] for block in blocks
                               if isinstance(block, dict) and block.get("type") == "text"
                               and isinstance(block.get("text"), str))
                delta = event.get("delta") is True
                self.replay.assistant(now, "assistant", text, done=not delta, snapshot=not delta)
            for block in blocks:
                if isinstance(block, dict) and block.get("type") == "tool_use":
                    self._claude_tool(block, now)
            return
        for block in blocks:  # user: tool results
            if isinstance(block, dict) and block.get("type") == "tool_result":
                call_id = str(block.get("tool_use_id"))
                error = bool(block.get("is_error"))
                output = _text_of(block.get("content"))
                self._finished(call_id, error, output, now)
                if self.live is not None:
                    self.live.tool_result(call_id, error, output, now)

    _CLAUDE_USAGE_KEYS = (
        "input_tokens",
        "cache_creation_input_tokens",
        "cache_read_input_tokens",
        "output_tokens",
    )
    _CURSOR_USAGE_KEYS = (
        "inputTokens",
        "cacheWriteTokens",
        "cacheReadTokens",
        "cacheCreationInputTokens",
        "cacheReadInputTokens",
        "outputTokens",
    )

    @classmethod
    def _usage_with_cache_write(cls, usage: dict) -> tuple[tuple[int, int, int], int] | None:
        if any(key in usage for key in cls._CLAUDE_USAGE_KEYS):
            cached = _int(usage.get("cache_read_input_tokens"))
            cache_write = _int(usage.get("cache_creation_input_tokens"))
            total_in = _int(usage.get("input_tokens")) + cache_write + cached
            return (total_in, cached, _int(usage.get("output_tokens"))), cache_write
        if any(key in usage for key in cls._CURSOR_USAGE_KEYS):
            cached = _int(usage.get("cacheReadTokens") or usage.get("cacheReadInputTokens"))
            cache_write = _int(usage.get("cacheWriteTokens") or usage.get("cacheCreationInputTokens"))
            total_in = _int(usage.get("inputTokens")) + cache_write + cached
            return (total_in, cached, _int(usage.get("outputTokens"))), cache_write
        return None

    @classmethod
    def _claude_usage(cls, usage: dict) -> tuple[int, int, int]:
        parsed = cls._usage_with_cache_write(usage)
        return (0, 0, 0) if parsed is None else parsed[0]

    def _claude_tool(self, block: dict, now: float) -> None:
        name = str(block.get("name") or "unknown")
        call_id = str(block.get("id") or f"call-{self.events}")
        data = block.get("input") if isinstance(block.get("input"), dict) else {}
        identity = _call_identity(name, data)
        if not self._new_call(call_id, identity):
            return
        replay_call_id, raw_id, call_seq, pinned = self._allocate_replay_call_id(block.get("id"))
        label = self._tool(name)
        command: str | None = None
        if name == "Bash":
            command = _command_text(data.get("command"))
            self.commands += 1
            detail = self._command_detail(command)
            step = self._step(
                now, "command", "command", "running",
                call_id=replay_call_id, raw_call_id=raw_id, call_seq=call_seq, detail=detail,
            )
            self._command_activity(step, command)
            self._note_receipts(command)
        else:
            path = data.get("file_path") or data.get("notebook_path")
            if name in _EDIT_TOOLS:
                self._touch(path)
                self._note_receipts(path)
            detail = self._path_detail(path) if name in _EDIT_TOOLS or name == "Read" else None
            step = self._step(
                now, "tool", label, "running",
                call_id=replay_call_id, raw_call_id=raw_id, call_seq=call_seq, detail=detail,
            )
            if name in _EDIT_TOOLS:
                self._record_activity(step, "Editing", path)
            elif name == "Read":
                self._record_activity(step, "Reading", path)
        self._open[call_id] = _OpenCall(step, command, identity, replay_call_id, raw_id, call_seq, pinned, detail)
        if self.skills is not None:
            self.skills.claude_tool(call_id, name, data)
        if self.live is not None:
            self.live.tool_use(name, call_id, data, now)

    def _note_receipts(self, text: object) -> None:
        if self.receipt_scenarios and isinstance(text, str):
            self.receipt_ends.extend(
                scenario_id for scenario_id in _SCENARIO_RECEIPT.findall(text) if scenario_id in self.receipt_scenarios
            )

    @staticmethod
    def _claude_models(models: object) -> tuple[int, int, int] | None:
        """The session total in a result's `modelUsage`: every model, helper agents included."""
        if not isinstance(models, dict):
            return None
        totals = [usage for usage in models.values() if isinstance(usage, dict)]
        if not totals:
            return None
        cached = sum(_int(usage.get("cacheReadInputTokens")) for usage in totals)
        total_in = cached + sum(
            _int(usage.get("inputTokens")) + _int(usage.get("cacheCreationInputTokens")) for usage in totals
        )
        return total_in, cached, sum(_int(usage.get("outputTokens")) for usage in totals)

    def _claude_result(self, event: dict, now: float) -> None:
        self._totals = True
        if "num_turns" in event:
            self.turns = _int(event.get("num_turns"))
        usage = event.get("usage")
        models = event.get("modelUsage")
        totals = self._claude_models(models)
        if totals is not None:
            self.tokens_cache_write = sum(
                _int(item.get("cacheCreationInputTokens"))
                for item in models.values()
                if isinstance(item, dict)
            )
        elif isinstance(usage, dict):
            parsed = self._usage_with_cache_write(usage)
            if parsed is not None:
                totals, self.tokens_cache_write = parsed
        if totals is not None:
            self.usage_seen = True
            self.tokens_in, self.tokens_cached, self.tokens_out = totals
        cost = reported_cost(event.get("total_cost_usd"))
        if cost is None:
            cost = reported_cost(event.get("cost_usd"))
        if cost is not None:
            self.cost_usd = cost
        subtype = event.get("subtype")
        reason = _CLAUDE_REASONS.get(subtype) if isinstance(subtype, str) else None
        if reason is None:
            reason = "error" if isinstance(subtype, str) and subtype.startswith("error") else "finished"
        if event.get("is_error") and reason == "success":
            reason = "error"
        self.cli_reason = reason
        if reason != "success":
            self._step(now, "error", reason, "error")

    def _cursor(self, kind: str, event: dict, now: float) -> None:
        if kind == "thinking":
            if self.replay is not None:
                self.replay.flush(now, "assistant")
                done = event.get("subtype") == "completed"
                text = event.get("text")
                self.replay.thinking(
                    now, "cursor-thinking", text if isinstance(text, str) else "", done=done, started=not done,
                    reopen=True,
                )
            return
        if self.replay is not None:
            self.replay.flush_thinking(now)
        if kind == "tool_call":
            if self.replay is not None:
                self.replay.flush(now, "assistant")
            self._cursor_tool_call(event, now)
            return
        self._claude(kind, event, now)

    def _cursor_tool_call(self, event: dict, now: float) -> None:
        subtype = event.get("subtype")
        call_id = str(event.get("call_id") or f"cursor-call-{self.events}")
        payload = event.get("tool_call")
        if not isinstance(payload, dict) or not payload:
            return
        tool_key, body = next(iter(payload.items()))
        if not isinstance(body, dict):
            body = {}
        args = body.get("args") if isinstance(body.get("args"), dict) else {}
        plan_call = tool_key in _CURSOR_PLAN_TOOLS
        first_plan_event = plan_call and call_id not in self._seen_items and subtype in ("started", "completed")
        if plan_call and not first_plan_event and (subtype == "started" or call_id not in self._open):
            return
        if first_plan_event:
            self._seen_items.add(call_id)
            if self.live is not None and subtype == "started":
                self.live.cursor_plan_started(call_id, args)
        if subtype == "started" or first_plan_event:
            identity = _call_identity(tool_key, args)
            if not plan_call and not self._new_call(call_id, identity):
                return
            replay_call_id, raw_id, call_seq, pinned = self._allocate_replay_call_id(event.get("call_id"))
            lower = tool_key.lower()
            if "shell" in lower or "terminal" in lower or "bash" in lower:
                command = _command_text(args.get("command"))
                self._tool("shell")
                self.commands += 1
                detailed = not lower.startswith("mcp")
                detail = self._command_detail(command) if detailed else None
                step = self._step(
                    now, "command", "command", "running",
                    call_id=replay_call_id, raw_call_id=raw_id, call_seq=call_seq, detail=detail,
                )
                self._open[call_id] = _OpenCall(
                    step, command, identity, replay_call_id, raw_id, call_seq, pinned, detail, detailed
                )
                self._command_activity(step, command)
                if self.skills is not None:
                    self.skills.command(call_id, command)
            else:
                label = self._tool(tool_key.removesuffix("ToolCall") or tool_key)
                path = args.get("path") or args.get("file_path") or args.get("filePath")
                edit = not plan_call and any(word in lower for word in ("write", "edit", "delete", "patch"))
                file_tool = (edit or "read" in lower) and not lower.startswith("mcp")
                detail = self._path_detail(path) if file_tool else None
                step = self._step(
                    now, "tool", label, "running",
                    call_id=replay_call_id, raw_call_id=raw_id, call_seq=call_seq, detail=detail,
                )
                if edit:
                    self._touch(path)
                    self._record_activity(step, "Editing", path)
                elif "read" in lower:
                    self._record_activity(step, "Reading", path)
                    if self.skills is not None:
                        self.skills.file_read(call_id, _str(path))
                self._open[call_id] = _OpenCall(step, None, identity, replay_call_id, raw_id, call_seq, pinned, detail)
        if subtype == "completed":
            result = body.get("result")
            error = False
            output = ""
            if isinstance(result, dict):
                error = "error" in result or bool(result.get("isError")) or (plan_call and "rejected" in result)
                success = result.get("success")
                if isinstance(success, dict):
                    exit_code = success.get("exitCode")
                    if isinstance(exit_code, int) and exit_code != 0:
                        error = True
                    output = _text_of(success.get("stdout") or success.get("content") or "")
                elif isinstance(result.get("error"), dict):
                    output = _text_of(result["error"].get("message") or "")
            if plan_call and self.live is not None:
                success = result.get("success") if isinstance(result, dict) else None
                todos = success.get("todos") if isinstance(success, dict) else None
                self.live.cursor_plan_finished(call_id, args, todos, error=error, first_event=first_plan_event)
            self._finished(call_id, error, output, now)

    @staticmethod
    def _agy_usage(usage: object) -> tuple[int, int, int] | None:
        if not isinstance(usage, dict):
            return None
        has_number = any(
            not isinstance(value, bool)
            and isinstance(value, (int, float))
            and (not isinstance(value, float) or math.isfinite(value))
            for key in _GEMINI_USAGE_KEYS
            if (value := usage.get(key)) is not None
        )
        if not has_number:
            return None
        cached = _int(usage.get("cache_read_tokens"))
        return _int(usage.get("input_tokens")) + cached, cached, _int(usage.get("output_tokens"))

    def _gemini(self, kind: str, event: dict, now: float) -> None:
        payload = event.get(kind)
        if not isinstance(payload, dict):
            return
        if kind == "init":
            if self.model is None:
                self.model = exposure.reported_model(payload.get("model"))
        elif kind == "step_update":
            self._agy_step(payload, now)
        elif kind == "result":
            if self.replay is not None:
                self.replay.flush(now)
            self._totals = True
            totals = self._agy_usage(payload.get("usage"))
            if totals is not None and (any(totals) or not self.usage_seen):
                self.usage_seen = True
                self.tokens_in, self.tokens_cached, self.tokens_out = totals
            if payload.get("status") == "SUCCESS":
                self.cli_reason = "success"
            else:
                self.cli_reason = "error"
                self._step(now, "error", "error", "error")

    def _agy_step(self, step: dict, now: float) -> None:
        step_index = step.get("step_index")
        has_step_index = (isinstance(step_index, int) and not isinstance(step_index, bool)) or (
            isinstance(step_index, str) and bool(step_index.strip())
        )
        call_id = f"agy-step-{step_index}" if has_step_index else f"agy-step-anon-{self.events}"
        state = step.get("state")
        done = state == "DONE"
        failed_state = isinstance(state, str) and state.upper() in _AGY_ERROR_STATES
        terminal = done or failed_state
        if terminal and not self._totals:
            totals = self._agy_usage(step.get("usage"))
            if totals is not None:
                self._record_usage(self._step_usage, call_id, totals)
        step_type = step.get("step_type")
        if step_type in ("thinking", "thought", "reasoning"):
            if call_id not in self._seen_items:
                if terminal:
                    self._seen_items.add(call_id)
                if self.replay is not None:
                    delta = step.get("text_delta")
                    self.replay.thinking(
                        now, call_id, delta if isinstance(delta, str) else "", done=terminal, started=not terminal
                    )
            return
        if self.replay is not None:
            self.replay.flush_thinking(now)
        if step_type == "agent_response":
            if self.replay is not None and call_id not in self._seen_items:
                delta = step.get("text_delta")
                self.replay.assistant(now, call_id, delta if isinstance(delta, str) else "", done=terminal)
            if done and call_id not in self._seen_items:
                self._seen_items.add(call_id)
                self.turns += 1
            return
        if step_type != "tool":
            return
        info = step.get("tool_info") if isinstance(step.get("tool_info"), dict) else {}
        name = str(step.get("tool_name") or info.get("name") or "unknown")
        params = info.get("parameters")
        if (self.live is not None and name.removeprefix("default_api:") == "task_boundary"
                and isinstance(params, dict) and (params or done) and not failed_state
                and not (info.get("error") or info.get("is_error") or info.get("isError"))):
            self.live.agy_task_boundary(call_id, params)
        if call_id not in self._seen_items:
            self._seen_items.add(call_id)
            self._agy_tool(call_id, name, info, now, raw_call_id=call_id if has_step_index else None)
        if terminal:
            raw_output = _text_of(info.get("output"))
            entry = self._open.get(call_id)
            is_command = entry is not None and entry.command is not None
            wrapper_error, output = _agy_command_output(raw_output) if is_command else (False, raw_output)
            exit_code = info.get("exit_code")
            if exit_code is None:
                exit_code = info.get("exitCode")
            bad_exit = isinstance(exit_code, int) and not isinstance(exit_code, bool) and exit_code != 0
            tool_rejected = (
                failed_state
                or bool(info.get("error"))
                or ((bool(info.get("is_error")) or bool(info.get("isError"))) and not (wrapper_error or bad_exit))
            )
            error = tool_rejected or bad_exit or wrapper_error
            self._finished(call_id, error, output, now, ran=not tool_rejected)

    def _agy_tool(
        self, call_id: str, name: str, info: dict, now: float, *, raw_call_id: object = None
    ) -> None:
        params = info.get("parameters") if isinstance(info.get("parameters"), dict) else {}
        replay_call_id, raw_id, call_seq, pinned = self._allocate_replay_call_id(raw_call_id)
        lower = name.lower()
        bare = lower.removeprefix("default_api:")
        native = _AGY_NATIVE_TOOL.fullmatch(bare) is not None and not bare.startswith("mcp")
        command: str | None = None
        if any(word in lower for word in ("shell", "bash", "terminal", "run_command")):
            command = _command_text(params.get("CommandLine") or params.get("command"))
            self._tool(name)
            self.commands += 1
            if self.skills is not None:
                self.skills.command(call_id, command)
            detail = self._command_detail(command) if native else None
            step = self._step(
                now, "command", "command", "running",
                call_id=replay_call_id, raw_call_id=raw_id, call_seq=call_seq, detail=detail,
            )
            self._command_activity(step, command)
        else:
            label = self._tool(name)
            edit = any(word in lower for word in ("write", "edit", "replace", "patch"))
            read = bare in _AGY_READ_TOOLS
            if edit:
                path = _first_str(params, _AGY_EDIT_PATH_KEYS)
                self._touch(path)
            elif read:
                path = _first_str(params, _AGY_READ_PATH_KEYS)
            detail = self._path_detail(path) if (edit or read) and native else None
            step = self._step(
                now, "tool", label, "running",
                call_id=replay_call_id, raw_call_id=raw_id, call_seq=call_seq, detail=detail,
            )
            if edit:
                self._record_activity(step, "Editing", path)
            elif read:
                self._record_activity(step, "Reading", path)
                if self.skills is not None:
                    self.skills.file_read(call_id, path)
        self._open[call_id] = _OpenCall(
            step, command, _call_identity(name, params), replay_call_id, raw_id, call_seq, pinned, detail, native
        )

    # -- Codex: codex exec --json --

    def _codex(self, kind: str, event: dict, now: float) -> None:
        if kind == "thread.started":
            thread_id = event.get("thread_id")
            if isinstance(thread_id, str) and THREAD_ID.fullmatch(thread_id):
                self.thread_id = thread_id
        elif kind == "turn.started":
            self.turns += 1
        elif kind == "turn.completed":
            usage = event.get("usage")
            if isinstance(usage, dict) and not self._totals:
                self.usage_seen = True
                self.tokens_in += _int(usage.get("input_tokens"))
                self.tokens_cached += _int(usage.get("cached_input_tokens"))
                self.tokens_out += _int(usage.get("output_tokens"))
            self.cli_reason = "completed"
        elif kind == "turn.failed":
            self._error(now, "turn failed")
        elif kind == "error":
            self._error(now, "error")
        elif kind in ("item.started", "item.updated", "item.completed"):
            item = event.get("item")
            if isinstance(item, dict):
                self._codex_item(item, now, started=kind == "item.started", done=kind == "item.completed")

    def codex_total(self, totals: object) -> None:
        if not isinstance(totals, dict):
            return
        for thread, total in totals.items():
            if isinstance(thread, str) and isinstance(total, dict):
                self._last_total_by_thread[thread] = total
        if not self._last_total_by_thread:
            return
        self._totals = True
        self.usage_seen = True
        kept = self._last_total_by_thread.values()
        self.tokens_in = sum(_int(total.get("input_tokens")) for total in kept)
        self.tokens_cached = sum(_int(total.get("cached_input_tokens")) for total in kept)
        self.tokens_out = sum(_int(total.get("output_tokens")) for total in kept)
        self._version += 1
        self._update_peaks()

    def _codex_item(self, item: dict, now: float, *, started: bool, done: bool) -> None:
        item_type = item.get("type")
        ident = str(item.get("id") or f"item-{self.events}")
        if self.live is not None:
            if item_type == "todo_list":
                self.live.codex_todo(item.get("items"))
            elif item_type == "collab_tool_call":
                self.live.codex_collab(ident, item, now, done=done)
        if item_type == "agent_message":
            if done and ident not in self._seen_items:
                self._seen_items.add(ident)
                if self.replay is not None and isinstance(item.get("text"), str):
                    seq = self.replay.emit(now, "assistant", **self.replay.assistant_text(item["text"]))
                    if seq is not None and self._prior_replay:
                        self._align_prior_assistant(seq, "assistant", item["text"])
            return
        if item_type == "reasoning":
            if ident not in self._seen_items:
                if done:
                    self._seen_items.add(ident)
                if self.replay is not None:
                    text = item.get("text")
                    self.replay.thinking(
                        now, ident, text if isinstance(text, str) else "", done=done, started=started, snapshot=True
                    )
            return
        if ident not in self._seen_items:
            self._seen_items.add(ident)
            self._codex_start(ident, item_type, item, now)
        if not done or ident not in self._open:
            return
        status = item.get("status")
        if item_type == "command_execution":
            code = item.get("exit_code")
            error = status == "failed" or (isinstance(code, int) and code != 0)
            self._finished(ident, error, _text_of(item.get("aggregated_output")), now)
        else:
            result = item.get("result")
            output = _text_of(result.get("content")) if item_type == "mcp_tool_call" and isinstance(result, dict) else ""
            self._finished(ident, status == "failed" or bool(item.get("error")), output, now)

    def _codex_start(self, ident: str, item_type: object, item: dict, now: float) -> None:
        if item_type == "error":
            self._step(now, "error", "error", "error")
            return
        if item_type not in ("command_execution", "file_change", "mcp_tool_call", "web_search"):
            return
        replay_call_id, raw_id, call_seq, pinned = self._allocate_replay_call_id(item.get("id"))
        command: str | None = None
        detail: str | None = None
        if item_type == "command_execution":
            self._tool("shell")
            command = _command_text(item.get("command"))
            self.commands += 1
            if self.skills is not None:
                self.skills.command(ident, command)
            detail = self._command_detail(command)
            step = self._step(
                now, "command", "command", "running",
                call_id=replay_call_id, raw_call_id=raw_id, call_seq=call_seq, detail=detail,
            )
            self._command_activity(step, command)
            operands = item.get("command")
        elif item_type == "file_change":
            self._tool("file_change")
            changes = item.get("changes") if isinstance(item.get("changes"), list) else []
            count = sum(self._touch(change.get("path")) for change in changes if isinstance(change, dict))
            first = changes[0].get("path") if changes and isinstance(changes[0], dict) else None
            detail = self._path_detail(first, more=len(changes) - 1)
            step = self._step(
                now, "tool", f"edit {count} file{'' if count == 1 else 's'}", "running",
                call_id=replay_call_id, raw_call_id=raw_id, call_seq=call_seq, detail=detail,
            )
            self._record_activity(step, "Editing", first if len(changes) == 1 else None)
            operands = changes
        elif item_type == "mcp_tool_call":
            label = self._tool(f"mcp:{item.get('server')}.{item.get('tool')}")
            step = self._step(
                now, "tool", label, "running",
                call_id=replay_call_id, raw_call_id=raw_id, call_seq=call_seq,
            )
            operands = [item.get("server"), item.get("tool"), item.get("arguments")]
        else:
            step = self._step(
                now, "tool", self._tool("web_search"), "running",
                call_id=replay_call_id, raw_call_id=raw_id, call_seq=call_seq,
            )
            operands = item.get("query")
        self._open[ident] = _OpenCall(
            step, command, _call_identity(item_type, operands), replay_call_id, raw_id, call_seq, pinned, detail
        )

    def row(self, *, now: float | None = None, started_at: float | None = None, finished: bool = False) -> dict[str, Any]:
        tokens_in = _int(self.tokens_in)
        tokens_cached = _int(self.tokens_cached)
        tokens_cache_write = _int(self.tokens_cache_write)
        tokens_out = _int(self.tokens_out)
        tokens_unknown = 0 if self.usage_seen else 1
        cost = resolve_cost(
            self.harness,
            self.cost_usd,
            tokens_unknown=tokens_unknown,
            tokens_in=tokens_in,
            tokens_cached=tokens_cached,
            tokens_out=tokens_out,
            tokens_cache_write=tokens_cache_write,
        )
        live, activity, attention = self._published(now=now, started_at=started_at, finished=finished)
        return {
            "events": _int(self.events),
            "turns": _int(self.turns),
            "tool_calls": json.dumps(dict(self.tool_calls.most_common()), sort_keys=False),
            "files_touched": _int(self.files_touched),
            "commands": _int(self.commands),
            "test_runs": _int(self.test_runs),
            "tests_passed": _maybe_int(self.tests_passed),
            "tests_failed": _maybe_int(self.tests_failed),
            "suite_wait_seconds": _maybe_int(self.suite_wait_seconds),
            "tokens_in": tokens_in,
            "tokens_cached": tokens_cached,
            "tokens_out": tokens_out,
            "tokens_unknown": tokens_unknown,
            "cost_usd": cost.cost_usd,
            "cost_estimated": cost.flag,
            "last_event_at": self.last_event_at,
            "steps": json.dumps(list(self.steps)),
            "skill_reads": None if self.skills is None else self.skills.row(),
            **dict.fromkeys(STREAM_COLUMNS),
            "live_activity": activity,
            "attention": attention,
            **live,
        }

    def published_live(self, *, now: float, started_at: float | None) -> tuple:
        """The four values an event flush publishes: activity, plan, sub-agents, attention."""
        live, activity, attention = self._published(now=now, started_at=started_at, finished=False)
        return (activity, live["plan"], live["subagents"], attention)

    def _published(
        self, *, now: float | None, started_at: float | None, finished: bool
    ) -> tuple[dict, str | None, str]:
        live = dict.fromkeys(LIVE_RUN_COLUMNS) if self.live is None else self.live.row(self.scrub)
        activity = live["current_task"] or (self._activity[1] if self._activity is not None else None)
        if activity:
            traversal = re.search(r"\S*(?<![\w.])\.\.[/\\]\S*", activity)
            if traversal:
                activity = activity[:traversal.start()] + "[path]"
            line = "".join(char if char.isprintable() else " " for char in activity)
            activity = _clip(" ".join(line.split()), ACTIVITY_LIMIT) or None
        last = self.last_event_at if self.last_event_at is not None else started_at
        quiet = None
        if now is not None and last is not None and math.isfinite(now - last):
            quiet = _int(now - last)
        attention = json.dumps({
            "quiet_seconds": quiet,
            "stuck": not finished and quiet is not None and quiet >= 90,
            "looping": self._failure_streak >= 3,
            "tests_failing": self._tests_failing,
            "paused": self.paused,
        })
        return live, activity, attention


def exit_reason(code: int | None, cli_reason: str | None) -> str:
    """The run's end: what the CLI reported, then how the process ended."""
    if code is None:
        status = "runner error"
    elif code == 0:
        status = "exit 0"
    elif code == 127:
        status = "could not start (exit 127)"
    elif 128 < code < 160:
        status = f"killed by signal {code - 128}"
    else:
        status = f"exit {code}"
    return f"{cli_reason}; {status}" if cli_reason else status


# The CLI's own end of a run: the line goes out then (and at the end of the
# stream otherwise), so a process left holding the pipe cannot keep it back.
def _is_end_event(event: dict) -> bool:
    return any(
        isinstance(kind := driver.event_kind(event), str) and kind in driver.end_events
        for driver in harnesses.all_drivers()
    )


def final_message(event: dict, harness: str | None = None) -> str | None:
    """The CLI's final answer text in this event, or None."""
    own = harnesses.find(harness)
    if own is not None and own.handles_event(own.event_kind(event)):
        return own.handoff_marker(event)
    for driver in sorted(harnesses.all_drivers(), key=lambda driver: driver is not own):
        text = driver.handoff_marker(event)
        if text is not None:
            return text
    return None


# --- the session: one run's tee, summary and table row ------------------------------


def _arm_timer(delay: float, callback: Callable[[], None]) -> Cancel:
    timer = threading.Timer(delay, callback)
    timer.daemon = True
    timer.start()
    return timer.cancel


class Session:
    def __init__(
        self,
        *,
        connect: Connect,
        job_id: str,
        bot: str,
        repo: str,
        harness: str,
        flags: StreamFlags,
        raw_log: EventLog | None,
        scrub: Scrubber,
        log: Log,
        stdout: IO[bytes] | None = None,
        clock: Callable[[], float] = time.time,
        monotonic: Callable[[], float] = time.monotonic,
        schedule: Schedule | None = None,
        worker_env: bool = False,
        device: str = DEFAULT_ORCH_HOST,
        account: str | None = None,
        own_login: bool = True,
        rollout_home: str | None = None,
        text: bool = True,
        guard: Guard | None = None,
        skills: SkillReads | None = None,
        replay_target: ReplayTarget | None = None,
        parent_job_id: str | None = None,
        observe_only: bool = False,
        defer_replay_truncate: bool = False,
        cancel_replay_scan: threading.Event | None = None,
    ):
        self.connect = connect
        self.parent_job_id = parent_job_id
        self.observe_only = observe_only
        self._preserve_prior = defer_replay_truncate
        self._prior_redaction_loaded = not defer_replay_truncate
        self._cancel_scan = cancel_replay_scan
        self._adopted_cutover = False
        self._read_error = False
        self._finish_requested = False
        self._final_written = False
        self._state_version = 0
        self._next_snap_seq = 0
        self._publish_lock = threading.Lock()
        self._published_snap_seq = 0
        self._published_version = -1
        self.guard = guard
        self.device = device
        self.account = None if observe_only else (account or default_account(harness))
        self.rollout_home = rollout_home  # a box Codex run's CODEX_HOME (#151)
        self.usage: dict[str, dict[str, Reading]] = {} if observe_only else {self.account: {}}
        self._own_login: dict[str, bool] = {} if observe_only else {self.account: own_login}
        self.job_id = job_id
        self.bot = bot
        self.repo = repo
        self.harness = harness
        self.flags = flags
        self.raw_log = raw_log
        self.scrub = scrub
        self.log = log
        self.stdout = stdout
        self.clock = clock
        self.monotonic = monotonic
        self._schedule = _arm_timer if schedule is None else schedule
        self._last_event_publish_at: float | None = None
        self._event_inflight = False
        self._event_dirty = False
        self._cancel_event_flush: Cancel | None = None
        self._event_flush_token: object | None = None
        self.replay = None
        if text and raw_log is not None:
            target = replay_target or ReplayTarget(raw_log.path.parent)
            if target.refused is not None:
                log(f"telemetry: replay log off ({target.refused})")
            else:
                replay_log = EventLog(target.directory / REPLAY_LOG_NAME, log=log, records=True,
                                      max_bytes=min(raw_log.max_bytes, MAX_LOG_BYTES), shared_root=target.shared_root,
                                      defer_truncate=defer_replay_truncate, cancel_scan=cancel_replay_scan)
                if replay_log.available:
                    self.replay = Replay(replay_log, scrub, defer_io=True)
        self.summary = Summary(harness, scrub, text=text, skills=skills, replay=self.replay)
        self.started_at = clock()
        self._started = monotonic()
        self._lock = threading.Lock()
        self._finished = False
        self._slot_hours_lost: float | None = None
        self._finish_reason: str | None = None
        self._warned: set[str] = set()
        self._final: str | None = None  # the run's last final message (#87 handoff line)
        self._final_sent = True
        self._streaming = False
        self._worker_env = worker_env  # a remote start's environment report is still to come
        self._remote = worker_env
        self._limit: lane_limit.UsageLimit | None = None
        self._limit_recorded = False
        self._signout = False
        self._signout_recorded = False
        self._has_browser = False
        self._scenarios: set[tuple[str, str]] = set()
        self._prior_scenarios_loaded = False

    def request_finish(self) -> None:
        self._finish_requested = True

    @property
    def final_written(self) -> bool:
        return self._final_written

    # Runs on the reader thread until the command's stdout closes.
    def consume(
        self, stream: IO[bytes], *, on_steer_budget: Callable[[Literal["pause", "resume"]], None] | None = None
    ) -> None:
        """With on_steer_budget, a placed run's `orch_steer` lines are applied, not fed."""
        read_error = False
        try:
            read_error = self._consume(stream, on_steer_budget)
        finally:
            if read_error:
                self.abandon_stream()
            else:
                self._flush_replay()
            self._send_handoff()  # a stream that ended without the CLI's end event

    def abandon_stream(self) -> None:
        """The stream broke off: keep a half-streamed message out of the replay log."""
        with self._lock:
            self._read_error = True
            if self.replay is not None:
                if self._preserve_prior and self.replay.log.pending_reset:
                    self.replay.clear_pending()
                else:
                    self.replay.invalidate_pending()

    def _drain_replay(self, *, timeout: float | None = None) -> None:
        replay = self.replay
        if replay is None:
            return
        try:
            replay.drain(timeout=timeout)
        except Exception as exc:
            self._warn("replay", f"telemetry: replay flush skipped ({type(exc).__name__})")

    def _flush_replay(self, *, drain_timeout: float | None = None) -> None:
        try:
            self._drain_replay(timeout=drain_timeout)
            flushed = False
            with self._lock:
                if self.replay is not None and self.replay.has_pending:
                    if not (self._preserve_prior and (self._read_error or self.replay.log.pending_reset)):
                        self.replay.flush(self.clock())
                        flushed = True
            if flushed:
                self._drain_replay(timeout=drain_timeout)
        except Exception as exc:
            self._warn("replay", f"telemetry: replay flush skipped ({type(exc).__name__})")

    def _prepare_prior_redaction(self) -> None:
        self._prior_redaction_loaded = True
        if self._finish_requested or (self._cancel_scan is not None and self._cancel_scan.is_set()):
            return
        prior_replay: dict[int, dict[str, Any]] = {}
        prior_open_calls: dict[int, str] = {}
        if self.replay is not None and self.replay.log.pending_reset:
            try:
                prior_replay, prior_open_calls = self.replay.load_prior_state()
            except Exception:
                prior_replay, prior_open_calls = {}, {}
            try:
                self._load_prior_scenarios(self.replay)
            except Exception:
                pass
        prior_row: _PriorRow | None = None
        if not self._finish_requested and (self._cancel_scan is None or not self._cancel_scan.is_set()):
            try:
                with closing(self.connect()) as connection:
                    row = connection.execute(
                        f"SELECT parent_job_id, events, plan, current_task, last_finished, "
                        f"subagents, live_activity, steps FROM {TABLE} WHERE job_id = ?",
                        (self.job_id,),
                    ).fetchone()
            except Exception:
                row = None
            if row is not None and row[0] == self.parent_job_id:
                if any(isinstance(val, str) and HIDDEN in val for val in row[2:]):
                    prior_row = _parse_prior_row(row)
        if prior_replay or prior_open_calls or prior_row is not None:
            with self._lock:
                self.summary.set_prior_redaction(prior_replay, prior_row, prior_open_calls)

    def _consume(
        self, stream: IO[bytes], on_steer_budget: Callable[[Literal["pause", "resume"]], None] | None
    ) -> bool:
        self._streaming = False
        skipping = False
        event_line = False
        dropping = False
        while True:
            try:
                chunk = stream.readline(MAX_LINE_BYTES)
            except (OSError, ValueError):
                return True
            if not chunk:
                return False
            complete = chunk.endswith(b"\n")
            if dropping:  # the rest of an oversized environment report: never kept
                dropping = not complete
                continue
            at = chunk.find(WORKER_ENV_MARK.encode() + b" ") if self._worker_env else -1
            if at >= 0:  # text before the mark on its line is kept; the report never is
                if self.raw_log is not None:
                    self.raw_log.write(chunk[:at])
                self._passthrough(chunk[:at])
                self._worker_env = False
                self._learn(chunk[at:] if complete else b"")
                dropping = not complete
                continue
            if self.raw_log is not None:
                self.raw_log.write(chunk)
            if skipping:
                if not event_line:
                    self._passthrough(chunk)
                skipping = not complete
                continue
            if not complete and len(chunk) >= MAX_LINE_BYTES:
                event_line = chunk.lstrip().startswith(b"{")
                if event_line and self.replay is not None:
                    with self._lock:
                        self.replay.invalidate_pending()
                if not event_line:
                    self._passthrough(chunk)
                skipping = True
                continue
            try:
                event = json.loads(chunk)
            except (ValueError, RecursionError):
                event = None
            if not isinstance(event, dict):
                if chunk.lstrip().startswith(b"{") and self.replay is not None:
                    with self._lock:
                        self.replay.invalidate_pending()
                if not self.observe_only and (self._limit is None or self._limit.outage):
                    self._limit = lane_limit.detect_line(
                        self.harness, chunk.decode("utf-8", errors="replace"), self.clock(), remote=self._remote
                    ) or self._limit
                    if self._limit is not None and not self._limit.outage:
                        with self._lock:
                            self._state_version += 1
                        self.flush()
                self._passthrough(chunk)
                continue
            if not self._prior_redaction_loaded:
                self._prepare_prior_redaction()
            if on_steer_budget is not None and event.get("type") == STEER_EVENT:
                self._apply_steer_event(event, on_steer_budget)
                continue
            now = self.clock()
            changed = False
            with self._lock:
                try:
                    before = self.summary.published_live(now=now, started_at=self.started_at)
                    self.summary.feed(event, now)
                    changed = self.summary.published_live(now=now, started_at=self.started_at) != before
                except Exception as exc:  # a malformed event never stops the tee
                    if self.replay is not None:
                        self.replay.invalidate_pending()
                    self._warn("parse", f"telemetry: skipped an event ({type(exc).__name__})")
                receipt_ends, self.summary.receipt_ends = self.summary.receipt_ends, []
            self._drain_replay()
            for scenario_id in receipt_ends:
                self.record_scenario(scenario_id, "end")
            immediate = False
            if not self.observe_only:
                if self._limit is None or self._limit.outage:
                    found = lane_limit.detect(self.harness, event, self.clock(), remote=self._remote)
                    if found is not None or lane_limit.ends_turn(self.harness, event):
                        self._limit = found
                    immediate = found is not None and not found.outage
                if not self._signout and account_doctor.detect_signout(self.harness, event):
                    self._signout = True
                    immediate = True
                if immediate:
                    with self._lock:
                        self._state_version += 1
            if not self._finish_requested:
                if immediate:
                    self.flush()
                elif changed:
                    self._coalesce_live_flush()
            if not self.observe_only and self.harness == "claude":
                self.add_usage(parse_rate_limit_event(event, self.clock()))
            try:
                message = final_message(event, self.harness)
            except Exception:
                message = None
            delta = message is not None and event.get("delta") is True
            if message is not None:
                self._final = (self._final or "") + message if delta and self._streaming else message
                self._final_sent = False
            self._streaming = delta
            if _is_end_event(event):
                self._send_handoff()

    def _learn(self, line: bytes) -> None:
        """Scrub with the remote worker's own environment (#100 r5); a report
        that cannot be read leaves the scrubber blind."""
        environ = worker_environ(line)
        if environ is None:
            self._warn("worker-env", "telemetry: unreadable worker environment report; tool names hidden")
            return
        self.learn(environ)

    def learn(self, environ: Mapping[str, str]) -> None:
        with self._lock:
            self.scrub.learn(environ)

    def flush(self) -> None:
        """Write the summary so far.

        Heartbeats, usage limits and sign-outs call this and publish
        immediately. A live change still inside the two-second window is
        published here too. A finished session keeps its final row.
        """
        if self._finish_requested:
            return
        with self._lock:
            if self._finished or self._finish_requested:
                return
            self._disarm_event_flush()
        self._write(None, finished=False)

    def set_paused(self, paused: bool) -> None:
        """Publish the pause flag through the two-second live window when it changes."""
        with self._lock:
            if self._finished:
                return
            changed = self.summary.set_paused(paused)
        if changed:
            self._coalesce_live_flush()

    @property
    def harness_session_id(self) -> str | None:
        with self._lock:
            return self.summary.harness_session_id

    def record_steer(self, actor: str, op: str, text: str | None, status: str, pinned_to_pr: bool = False) -> None:
        """Add one steer record to the replay log; the table row is unchanged."""
        with self._lock:
            self.summary.record_steer(actor, op, text, status, pinned_to_pr, now=self.clock())
        self._drain_replay()

    def _apply_steer_event(
        self, event: dict[str, Any], on_budget: Callable[[Literal["pause", "resume"]], None]
    ) -> None:
        budget, paused = event.get("budget"), event.get("paused")
        if budget == "pause" or budget == "resume":
            try:
                on_budget(budget)
            except Exception as exc:
                self._warn("steer-budget", f"telemetry: steer budget skipped ({type(exc).__name__})")
        actor, op, status, text = (event.get(key) for key in ("actor", "op", "status", "text"))
        if isinstance(actor, str) and isinstance(op, str) and isinstance(status, str) and (
            text is None or isinstance(text, str)
        ):
            self.record_steer(actor, op, text, status, event.get("pinned_to_pr") is True)
        if type(paused) is bool:
            self.set_paused(paused)

    def wall_clock(self, seconds: float) -> None:
        """#199: the run was stopped past its budget after `seconds` holding its slot."""
        with self._lock:
            self._slot_hours_lost = max(0.0, seconds) / 3600
            self._state_version += 1

    def finish(self, code: int | None, reason: str | None = None) -> None:
        """Write the final summary with the exit status. Never raises.

        `reason` replaces the end the CLI reported in `exit_reason`."""
        self._finish_requested = True
        with self._lock:
            if self._finished:
                return
            self._finished = True
            self._finish_reason = None if reason is None else self.scrub(reason)
            self._disarm_event_flush()
        try:
            self._flush_replay(drain_timeout=0.03 if self.observe_only else None)
            status = self._write(code, finished=True)
            self._final_written = status != "failed"
        finally:
            if self.raw_log is not None:
                self.raw_log.close()
            if self.replay is not None:
                self.replay.close()

    def row(self, code: int | None, *, finished: bool, now: float | None = None) -> dict[str, Any]:
        with self._lock:
            return self._locked_row(code, finished=finished, now=now)

    def _locked_row(self, code: int | None, *, finished: bool, now: float | None = None) -> dict[str, Any]:
        if now is None:
            now = self.clock()
        data = self.summary.row(now=now, started_at=self.started_at, finished=finished)
        cli_reason = self._finish_reason or self.summary.cli_reason
        data["replay_dir"] = (
            str(self.replay.log.path.parent.absolute())
            if self.replay is not None and self.replay.log.available else None
        )
        data["has_browser"] = 1 if self._has_browser else None
        lost = self._slot_hours_lost
        if lost is not None:
            cli_reason = f"wall-clock ({lost:.2f} slot-hours lost)"
        elif self._limit is not None:
            cli_reason = lane_limit.OUTAGE_REASON if self._limit.outage else lane_limit.USAGE_LIMIT_REASON
        data.update(
            {
                "job_id": self.job_id,
                "bot": self.bot,
                "account": self.account,
                "harness": self.harness,
                "repo": self.repo,
                "started_at": self.started_at,
                "updated_at": now,
                "finished_at": now if finished else None,
                "elapsed_seconds": max(0.0, self.monotonic() - self._started),
                "exit_code": code if finished else None,
                "exit_reason": exit_reason(code, cli_reason) if finished else None,
                "slot_hours_lost": lost,
                "parent_job_id": self.parent_job_id,
                "explicit_usage": None,
            }
        )
        return data

    def _snapshot_for_write(
        self,
        code: int | None,
        *,
        finished: bool,
        event: bool,
        published: float | None = None,
    ) -> _WriteSnapshot | None:
        if self._final_row_stands(finished=finished):
            return None
        if event and self._event_publish_delay() is not None:
            return None
        at = self.clock()
        if published is not None and published > at:
            at = published
        data = self._locked_row(code, finished=finished, now=at)
        last_event_at = self.summary.last_event_at
        replay_pending = self.replay is not None and self.replay.log.pending_reset
        cutover = self._adopted_cutover
        totals_authoritative = self.summary._totals
        peaks = (
            self.summary._peak_turns,
            self.summary._peak_tokens_in,
            self.summary._peak_tokens_cached,
            self.summary._peak_tokens_out,
        )
        state_version = self._state_version + self.summary._version
        self._next_snap_seq += 1
        snap_seq = self._next_snap_seq
        buckets = [
            (account, self._own_login[account], list(windows.values()))
            for account, windows in self.usage.items()
        ]
        model = self.summary.model
        if event:
            self._event_dirty = False
        return _WriteSnapshot(
            at=at,
            data=data,
            last_event_at=last_event_at,
            replay_pending=replay_pending,
            cutover=cutover,
            totals_authoritative=totals_authoritative,
            peaks=peaks,
            state_version=state_version,
            snap_seq=snap_seq,
            buckets=buckets,
            model=model,
        )

    def _finalize_stored_row(
        self,
        connection: sqlite3.Connection,
        stored: Sequence[Any],
        *,
        at: float,
        code: int | None,
    ) -> None:
        self._record_limit(connection, finished=True)
        if stored[5] is not None:
            return
        final_at = max(float(at), float(stored[4]))
        elapsed = max(0.0, final_at - float(stored[3]))
        connection.execute(
            f"UPDATE {TABLE}"
            " SET updated_at = ?, finished_at = ?, elapsed_seconds = ?,"
            " exit_code = ?, exit_reason = ?, attention = ?"
            " WHERE job_id = ? AND finished_at IS NULL",
            (
                final_at,
                final_at,
                elapsed,
                code,
                exit_reason(code, self._finish_reason),
                clear_stuck_attention(stored[6]),
                self.job_id,
            ),
        )

    def _write_tx(
        self,
        connection: sqlite3.Connection,
        code: int | None,
        *,
        finished: bool,
        event: bool,
        snap: _WriteSnapshot,
    ) -> tuple[str, str | None, bool, bool, float | None, bool, str | None, str | None, tuple[tuple[int, int], tuple[int, int]] | None]:
        at = snap.at
        data = snap.data
        last_event_at = snap.last_event_at
        replay_pending = snap.replay_pending
        cutover = snap.cutover
        totals_authoritative = snap.totals_authoritative
        peaks = snap.peaks
        state_version = snap.state_version
        snap_seq = snap.snap_seq
        buckets = snap.buckets
        model = snap.model
        marks = ", ".join("?" for _ in COLUMNS)
        connection.execute("BEGIN IMMEDIATE")
        if self.guard is not None:
            self.guard(connection)
        ensure_table(connection)
        stored = connection.execute(
            f"SELECT parent_job_id, explicit_usage, harness, started_at, updated_at, finished_at, "
            f"attention, events, turns, tool_calls, tokens_in, tokens_cached, tokens_out, "
            f"elapsed_seconds "
            f"FROM {TABLE} WHERE job_id = ?",
            (self.job_id,),
        ).fetchone()
        if stored is not None and stored[0] != self.parent_job_id:
            return ("refused", stored[0] or "a worker", False, False, None, False, None, model, None)
        if (
            (stored is not None and self.observe_only and stored[5] is not None)
            or self._final_row_stands(finished=finished)
        ):
            return ("skipped", None, False, False, None, False, None, model, None)
        if event and self._event_publish_delay() is not None:
            return ("skipped", None, True, False, None, False, None, model, None)
        explicit = None if stored is None else stored[1]
        published = last_seen(connection, self.job_id)
        refreshed = False
        acquire = getattr(self._lock, "acquire", None)
        if callable(acquire) and acquire(blocking=False):
            try:
                fresh = self._snapshot_for_write(code, finished=finished, event=event, published=published)
            finally:
                self._lock.release()
            if fresh is None:
                restore_dirty = event and not self._final_row_stands(finished=finished)
                return ("skipped", None, restore_dirty, False, None, False, None, model, None)
            at = fresh.at
            data = fresh.data
            last_event_at = fresh.last_event_at
            replay_pending = fresh.replay_pending
            cutover = fresh.cutover
            totals_authoritative = fresh.totals_authoritative
            peaks = fresh.peaks
            state_version = fresh.state_version
            snap_seq = fresh.snap_seq
            buckets = fresh.buckets
            model = fresh.model
            refreshed = True
        data = reconcile_usage(data, explicit)
        if stored is not None and self.parent_job_id is not None and self.harness == "other":
            data["harness"] = stored[2]
        data["explicit_usage"] = explicit
        with self._publish_lock:
            superseded_in_session = (
                self._published_snap_seq > snap_seq or self._published_version > state_version
            )
        regresses_stored = stored is not None and not _activity_reached(
            data, stored, totals_authoritative=totals_authoritative, peaks=peaks
        )
        stale_same_activity = (
            not refreshed
            and stored is not None
            and published is not None
            and published > at
            and int(data["events"] or 0) <= int(stored[7] or 0)
            and _tool_call_total(data["tool_calls"]) <= _tool_call_total(stored[9])
            and not totals_authoritative
        )
        superseded = not refreshed and (superseded_in_session or regresses_stored or stale_same_activity)
        if superseded and not finished:
            return ("skipped", None, False, False, None, False, None, model, None)
        at_changed = False
        if not refreshed and published is not None and published > at:
            at = published
            at_changed = True
            data["updated_at"] = at
            if finished:
                data["finished_at"] = at
            if stored is not None and stored[13] is not None:
                data["elapsed_seconds"] = max(float(data["elapsed_seconds"]), float(stored[13]))
        adopted_started_at: float | None = None
        start_changed = False
        if stored is not None and self._preserve_prior and stored[3] is not None:
            prior_start = float(stored[3])
            if prior_start < float(data["started_at"]):
                data["started_at"] = prior_start
                data["elapsed_seconds"] = max(float(data["elapsed_seconds"]), max(0.0, float(at) - prior_start))
                adopted_started_at = prior_start
                start_changed = True
            elif prior_start > float(data["started_at"]):
                data["started_at"] = prior_start
                adopted_started_at = prior_start
                start_changed = True
        if at_changed or start_changed:
            data["attention"] = _recompute_attention(
                data["attention"],
                now=at,
                last_event_at=last_event_at,
                started_at=data["started_at"],
                finished=finished,
            )
        became_cutover = False
        if stored is not None and self._preserve_prior and not cutover:
            caught_up = not replay_pending and _activity_reached(
                data, stored, totals_authoritative=totals_authoritative, peaks=peaks
            )
            if not caught_up:
                if not finished:
                    return ("skipped", None, False, False, adopted_started_at, False, None, model, None)
                self._finalize_stored_row(connection, stored, at=at, code=code)
                return ("published", None, False, False, adopted_started_at, False, None, model, None)
            became_cutover = True
        elif stored is None and self._preserve_prior and not replay_pending:
            became_cutover = True
        if superseded and finished and stored is not None:
            self._finalize_stored_row(connection, stored, at=at, code=code)
            return ("published", None, False, False, adopted_started_at, False, None, model, None)
        connection.execute(
            f"INSERT OR REPLACE INTO {TABLE} ({', '.join(COLUMNS)}) VALUES ({marks})",
            tuple(data[name] for name in COLUMNS),
        )
        was = None
        if not self.observe_only:
            for account, own_login, readings in buckets:
                store(
                    connection,
                    harness=self.harness,
                    bot=self.bot,
                    device=self.device,
                    job_id=self.job_id,
                    readings=readings,
                    account=account,
                    own_login=own_login,
                    now=at,
                )
            self._record_limit(connection, finished=finished)
            self._record_signout(connection)
            was = None if model is None else exposure.replace_model(connection, self.job_id, model)
        with self._publish_lock:
            prev_pub = (self._published_snap_seq, self._published_version)
            if snap_seq > self._published_snap_seq:
                self._published_snap_seq = snap_seq
            if state_version > self._published_version:
                self._published_version = state_version
            new_pub = (self._published_snap_seq, self._published_version)
        return ("published", None, False, became_cutover, adopted_started_at, event, was, model, (prev_pub, new_pub))

    def _write(self, code: int | None, *, finished: bool, event: bool = False) -> str:
        cleared = False
        pub_prev: tuple[int, int] | None = None
        pub_new: tuple[int, int] | None = None
        try:
            self._read_rollout()
            with closing(self.connect()) as connection:
                with self._lock:
                    snap = self._snapshot_for_write(code, finished=finished, event=event)
                    if snap is None:
                        return "skipped"
                    if event:
                        cleared = True
                with connection:
                    (
                        status, refused_owner, restore_dirty, became_cutover,
                        adopted_started_at, published_event, was, model, pub_transition,
                    ) = self._write_tx(connection, code, finished=finished, event=event, snap=snap)
                    if pub_transition is not None:
                        pub_prev, pub_new = pub_transition
                pub_prev = None
            if status == "refused":
                self._warn("parent", f"telemetry: run {self.job_id} belongs to {refused_owner}, not written")
                if event:
                    with self._lock:
                        self._last_event_publish_at = self.monotonic()
                return "refused"
            if status == "skipped":
                if cleared and restore_dirty:
                    with self._lock:
                        self._event_dirty = True
                return "skipped"
            if became_cutover or adopted_started_at is not None or published_event:
                with self._lock:
                    if became_cutover:
                        self._adopted_cutover = True
                    if adopted_started_at is not None and adopted_started_at != self.started_at:
                        if adopted_started_at < self.started_at:
                            self._started -= self.started_at - adopted_started_at
                        self.started_at = adopted_started_at
                    if published_event:
                        self._last_event_publish_at = self.monotonic()
            if was is not None:
                self._warn("model", f"exposure: model {model} from the harness's report (was {was})")
            return "published"
        except Exception as exc:  # telemetry never stops the heartbeat or the job's cleanup
            if pub_prev is not None and pub_new is not None:
                with self._publish_lock:
                    if (self._published_snap_seq, self._published_version) == pub_new:
                        self._published_snap_seq, self._published_version = pub_prev
            if cleared:
                with self._lock:
                    self._event_dirty = True
            self._warn("write", f"telemetry: summary not written ({type(exc).__name__}: {exc})")
            return "failed"

    def _event_publish_delay(self) -> float | None:
        last = self._last_event_publish_at
        if last is None:
            return None
        delay = EVENT_FLUSH_SECONDS - (self.monotonic() - last)
        if delay <= 0:
            return None
        return delay

    def _final_row_stands(self, *, finished: bool) -> bool:
        return (self._finished or self._finish_requested) and not finished

    def _disarm_event_flush(self) -> None:
        self._event_flush_token = None
        cancel = self._cancel_event_flush
        self._cancel_event_flush = None
        if cancel is None:
            return
        try:
            cancel()
        except Exception as exc:
            self._warn("event-flush-cancel", f"telemetry: event flush cancel failed ({type(exc).__name__}: {exc})")

    def _arm_event_timer(self, delay: float) -> None:
        token = object()

        def fire(token: object = token) -> None:
            try:
                with self._lock:
                    if self._finished or self._event_flush_token is not token:
                        return
                    if self._event_inflight:
                        self._disarm_event_flush()
                        return
                    remaining = self._event_publish_delay()
                    if remaining is not None:
                        self._arm_event_timer(remaining)
                        return
                    self._disarm_event_flush()
                    self._event_inflight = True
                self._finish_event_write()
            except Exception as exc:
                self._warn("event-flush", f"telemetry: event flush skipped ({type(exc).__name__}: {exc})")

        self._disarm_event_flush()
        self._event_flush_token = token
        try:
            self._cancel_event_flush = self._schedule(delay, fire)
        except Exception:
            self._event_flush_token = None
            self._cancel_event_flush = None
            raise

    def _dispatch_event_write(self) -> bool:
        if self._finished or self._event_inflight:
            return False
        delay = self._event_publish_delay()
        if delay is not None:
            if self._cancel_event_flush is None:
                self._arm_event_timer(delay)
            return False
        self._disarm_event_flush()
        self._event_inflight = True
        return True

    def _finish_event_write(self) -> None:
        while True:
            status = "failed"
            try:
                status = self._write(None, finished=False, event=True)
            finally:
                with self._lock:
                    self._event_inflight = False
                    follow = (
                        status in ("published", "skipped")
                        and not self._finished
                        and self._event_dirty
                        and self._dispatch_event_write()
                    )
            if not follow:
                return

    def _coalesce_live_flush(self) -> None:
        try:
            with self._lock:
                if self._finished:
                    return
                self._event_dirty = True
                publish = self._dispatch_event_write()
            if publish:
                self._finish_event_write()
        except Exception as exc:
            self._warn("event-flush", f"telemetry: event flush skipped ({type(exc).__name__}: {exc})")

    def _record_limit(self, connection: sqlite3.Connection, *, finished: bool) -> None:
        if self.observe_only or self._limit is None or self._limit_recorded:
            return
        if self._limit.outage and not finished:
            return  # a later turn may still recover from it
        now = self.clock()
        held = lane_limit.record(
            connection,
            job_id=self.job_id,
            harness=self.harness,
            bot=self.bot,
            account=self.account,
            limit=self._limit,
            now=now,
        )
        if held is not None:
            event = PROVIDER_OUTAGE if self._limit.outage else USAGE_LIMIT
            record_job_event(connection, self.job_id, event, lane_limit.event_detail(held), now)
        self._limit_recorded = True

    def _record_signout(self, connection: sqlite3.Connection) -> None:
        if self.observe_only or not self._signout or self._signout_recorded:
            return
        now = self.clock()
        account = self.account or default_account(self.harness)
        account_doctor.hold(connection, account, self.device, "runtime", account_doctor.AUTHENTICATION_FAILED, now)
        record_job_event(
            connection,
            self.job_id,
            SIGNED_OUT,
            f"{account}@{self.device}: {account_doctor.AUTHENTICATION_FAILED}; pair held",
            now,
        )
        self._signout_recorded = True

    def record_browser_frame(
        self, frame_id: object, url: str, action: object, key_moment: bool, detail: str | None = None,
    ) -> None:
        """`has_browser` is on the row from the next flush on."""
        try:
            with self._lock:
                if self._finished:
                    return
                first = not self._has_browser
                self._has_browser = True
                if first:
                    self._state_version += 1
                if self.replay is not None:
                    fields: dict[str, Any] = {
                        "frame_id": self.scrub(frame_id), "url": scrub_url(self.scrub, url),
                        "action": self.scrub(action), "key_moment": bool(key_moment),
                    }
                    if scrubbed := scrub_browser_detail(self.scrub, detail):
                        fields["detail"] = scrubbed
                    self.replay.emit(self.clock(), "browser", **fields)
            self._drain_replay()
            if first:
                self._coalesce_live_flush()
        except Exception as exc:
            self._warn("browser", f"telemetry: browser frame skipped ({type(exc).__name__})")

    def record_scenario(self, scenario_id: object, phase: object) -> None:
        """Add one scenario start or end to the replay log, once per id and phase; anything else is dropped."""
        try:
            if not (
                isinstance(scenario_id, str) and SCENARIO_ID.fullmatch(scenario_id)
                and isinstance(phase, str) and phase in SCENARIO_PHASES
            ):
                return
            replay = self.replay
            if replay is None or not self._load_prior_scenarios(replay):
                return
            with self._lock:
                if self._finished or (scenario_id, phase) in self._scenarios:
                    return
                self._scenarios.add((scenario_id, phase))
                replay.scenario(self.clock(), scenario_id, phase)
            self._drain_replay()
        except Exception as exc:
            self._warn("scenario", f"telemetry: scenario marker skipped ({type(exc).__name__})")

    def watch_scenario_receipts(self, scenario_ids: Collection[str]) -> None:
        with self._lock:
            self.summary.receipt_scenarios = frozenset(scenario_ids)

    def _load_prior_scenarios(self, replay: Replay) -> bool:
        if self._prior_scenarios_loaded:
            return True
        prior = replay.prior_scenarios()
        if prior is None:
            return False
        with self._lock:
            if not self._prior_scenarios_loaded:
                self._scenarios.update(prior.slots.values())
                replay.adopt_scenarios(prior)
                self._prior_scenarios_loaded = True
        return True

    def add_usage(self, readings: list[Reading], account: str | None = None, own_login: bool = False) -> None:
        """Keep each window's newest reading per account; the next flush stores them (#151)."""
        if self.observe_only:
            return
        account = account or self.account
        with self._lock:
            windows = self.usage.setdefault(account, {})
            self._own_login.setdefault(account, own_login)
            for reading in readings:
                kept = windows.get(reading.window)
                if kept is None or reading.observed_at >= kept.observed_at:
                    windows[reading.window] = reading
                    self._state_version += 1

    def add_rollout(self, found: object, account: str | None = None, own_login: bool = False) -> None:
        """One Codex rollout read (lib/codex_rollout.py `latest` or `newest`):
        its rate limits as account's readings and, for the placed account,
        each rollout's session token total; the next flush stores both."""
        try:
            self.add_usage(parse_codex(found, self.clock()), account, own_login)
            if account in (None, self.account):
                with self._lock:
                    self.summary.codex_total(found.get("totals") if isinstance(found, dict) else None)
        except Exception as exc:
            self._warn("rollout", f"telemetry: rollout not read ({type(exc).__name__})")

    def _read_rollout(self) -> None:
        if self.harness != "codex" or self.rollout_home is None:
            return
        with self._lock:
            thread_id = self.summary.thread_id
        if thread_id is not None:
            self.add_rollout(rollout_latest(self.rollout_home, thread_id))

    def _send_handoff(self) -> None:
        """Copy the final message's ORCH-HANDOFF line to stdout, once (#87)."""
        if self._final_sent:
            return
        self._final_sent = True
        line = marker_line(self._final)
        if line is not None:
            self._passthrough(line.encode("utf-8", errors="replace") + b"\n")

    def _passthrough(self, chunk: bytes) -> None:
        if self.stdout is None:
            return
        try:
            self.stdout.write(chunk)
            self.stdout.flush()
        except (OSError, ValueError):
            pass

    def _warn(self, key: str, message: str) -> None:
        if key not in self._warned:
            self._warned.add(key)
            self.log(" ".join(message.split()))


def start_session(
    *,
    connect: Connect,
    database: Path,
    job_id: str,
    bot: str,
    repo: str,
    command: Sequence[str],
    log: Log,
    environ: Mapping[str, str] | None = None,
    stdout: IO[bytes] | None = None,
    max_log_bytes: int = MAX_LOG_BYTES,
    worker_env: bool = False,
    device: str = DEFAULT_ORCH_HOST,
    account: str | None = None,
    own_login: bool = True,
    guard: Guard | None = None,
    skills_root: str | None = None,
    parent_job_id: str | None = None,
    observe_only: bool = False,
    defer_replay_truncate: bool = False,
    cancel_replay_scan: threading.Event | None = None,
) -> Session | None:
    """A session for one `orch job run`, or None when ORCH_TELEMETRY is off.

    worker_env: the command runs on a remote device, whose start reports
    the harness's environment first (lib/remote.py `start_script`); until
    that report is read, every text is hidden.

    account: the usage account the placed device's login uses;
    None is the harness's default account.

    guard: runs in each summary write's transaction and refuses it by
    raising.

    skills_root: the placed device's skills tree, for `skill_reads` (#505).

    parent_job_id: the job whose attempt this run is."""
    env = os.environ if environ is None else environ
    if not enabled(env):
        return None
    try:
        flags = stream_flags(command, HARNESS_BY_BOT.get(bot))
        harness = flags.harness or HARNESS_BY_BOT.get(bot, "other")
        if text_enabled(env):
            flags = flags._replace(argv=thought_flags(flags.argv, harness))
        scrub = Scrubber(env, blind=worker_env)
        state = state_dir(job_id, bot, database, env)
        raw = EventLog(state / RAW_LOG_NAME, max_bytes=max_log_bytes, log=log)
        replay = replay_target(job_id, bot, state, env)
    except Exception as exc:  # telemetry never stops a job: run the command as given
        log(f"telemetry: off for this run ({type(exc).__name__})")
        return None
    log(stream_flags_line(flags))
    return Session(
        connect=connect,
        job_id=job_id,
        bot=bot,
        repo=repo,
        harness=harness,
        flags=flags,
        raw_log=raw,
        scrub=scrub,
        log=log,
        stdout=stdout if stdout is not None else getattr(sys.stdout, "buffer", None),
        worker_env=worker_env,
        device=device,
        account=account,
        own_login=own_login,
        rollout_home=codex_home(dict(env)) if harness == "codex" and not worker_env else None,
        text=text_enabled(env),
        guard=guard,
        skills=skill_reads(skills_root, log),
        replay_target=replay,
        parent_job_id=parent_job_id,
        observe_only=observe_only,
        defer_replay_truncate=defer_replay_truncate,
        cancel_replay_scan=cancel_replay_scan,
    )
