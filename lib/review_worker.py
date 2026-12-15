from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from decimal import Decimal
import json
import math
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from typing import TYPE_CHECKING, Any, Literal
import uuid

from lib import harnesses
from lib.eval_prompt_cost import ProviderUsage
from lib.experiment_shadow import ModelDescriptor
from lib.harness_env import ApproverProfileExposed, harness_env, harness_environ
from lib.process_tree import RUN_TAG_ENV, Process, ProcessesUnknown, Tree, processes
from lib.review_calibration import VERDICTS
from lib.reviewer_trial import Assessment, ReviewAdapter, ReviewRequest
from lib.schema import MODEL_TOKEN

if TYPE_CHECKING:
    from lib.orch_yml import Approvals

HarnessName = Literal["claude", "codex"]
UsageCoverage = Literal["complete", "partial", "missing"]
CostCoverage = Literal["reported", "missing"]

_DEFAULT_COMMANDS: dict[HarnessName, tuple[str, ...]] = {"claude": ("claude",), "codex": ("codex",)}
REQUIRED_FLAGS: dict[HarnessName, dict[str, str]] = {
    "claude": {
        "model": "--model",
        "cost_ceiling": "--max-budget-usd",
        "schema": "--json-schema",
        "no_tools": "--tools",
        "no_mcp": "--strict-mcp-config",
        "no_persistence": "--no-session-persistence",
        "no_slash": "--disable-slash-commands",
        "no_settings": "--setting-sources",
        "stream": "--output-format",
    },
    "codex": {
        "model": "--model",
        "cost_ceiling": "--max-budget-usd",
        "schema": "--output-schema",
        "sandbox": "--sandbox",
        "cwd": "--cd",
        "stream": "--json",
        "no_repo": "--skip-git-repo-check",
    },
}
_ENV_ALLOWLIST = frozenset({"PATH", "LANG", "TERM", "TZ", "HOME"})
_DISPOSITION_KEYS = frozenset({"verdict", "summary", "findings"})
_POLL_INTERVAL_SECONDS = 0.02
_TRACK_INTERVAL_SECONDS = 0.25
_MAX_OUTPUT_BYTES = 4 * 1024 * 1024
_READ_CHUNK_BYTES = 65536
_PROMPT_HEADER = (
    "Review the frozen payload below using no external tools, files, or trackers. "
    "Respond only with a JSON object matching the required schema "
    '({"verdict": "approve" | "block", "summary": string, "findings": string[]}).\n\n'
)

REVIEW_RESPONSE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["verdict", "summary", "findings"],
    "properties": {
        "verdict": {"type": "string", "enum": ["approve", "block"]},
        "summary": {"type": "string"},
        "findings": {"type": "array", "items": {"type": "string"}},
    },
}


@dataclass(frozen=True)
class ReviewWorkerConfig:
    harness: HarnessName
    model: ModelDescriptor
    max_cost_usd: float | None = None
    command: tuple[str, ...] | None = None
    account_home: str | None = None
    approvals: Approvals | None = None
    timeout_seconds: float = 120.0
    reviewed: bool = False
    isolated: bool = False
    kill_grace_seconds: float = 2.0


@dataclass(frozen=True)
class Disposition:
    verdict: Literal["approve", "block"]
    summary: str
    findings: tuple[str, ...] = ()


@dataclass(frozen=True)
class WorkerObservation:
    harness: HarnessName
    model_id: str
    disposition: Disposition
    elapsed_ms: float
    usage: ProviderUsage | None
    usage_coverage: UsageCoverage
    cost_usd: float | None
    cost_coverage: CostCoverage


@dataclass(frozen=True)
class BoundReport:
    enforced: tuple[str, ...]
    unmet: tuple[str, ...]
    reason: str | None = None


@dataclass(frozen=True)
class AdapterBuildResult:
    adapter: ReviewAdapter
    observations: Callable[[], tuple[WorkerObservation, ...]]
    refused: tuple[str, ...] = ()
    bounds: BoundReport | None = None


def build_review_prompt(payload: str) -> str:
    return f"{_PROMPT_HEADER}{payload}"


def build_worker_env(
    harness: HarnessName,
    scratch_dir: str | os.PathLike[str],
    *,
    base_env: Mapping[str, str] | None = None,
    account_home: str | None = None,
    approvals: Approvals | None = None,
) -> dict[str, str]:
    source = os.environ if base_env is None else base_env
    env = {k: v for k, v in source.items() if k in _ENV_ALLOWLIST or k.startswith("LC_")}
    env.update(harness_env(harness, account_home))
    env["TMPDIR"] = str(scratch_dir)
    return harness_environ(env, approvals)


def _positive_number(value: object, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value <= 0:
        raise ValueError(f"{name} must be a finite positive number")
    return float(value)


def _format_usd(amount: float) -> str:
    return format(Decimal(str(_positive_number(amount, "max_cost_usd"))), "f")


def build_claude_argv(command: Sequence[str], model_id: str, max_cost_usd: float) -> list[str]:
    schema_json = json.dumps(REVIEW_RESPONSE_SCHEMA, separators=(",", ":"), sort_keys=True)
    return [
        *command, "-p",
        "--output-format", "stream-json",
        "--verbose",
        "--model", model_id,
        "--max-budget-usd", _format_usd(max_cost_usd),
        "--json-schema", schema_json,
        "--tools", "",
        "--strict-mcp-config",
        "--no-session-persistence",
        "--disable-slash-commands",
        "--setting-sources", "",
    ]


def build_codex_argv(
    command: Sequence[str], model_id: str, cwd: str | os.PathLike[str], schema_path: str | os.PathLike[str],
    max_cost_usd: float,
) -> list[str]:
    return [
        *command, "exec",
        "--json",
        "-m", model_id,
        "--max-budget-usd", _format_usd(max_cost_usd),
        "-s", "read-only",
        "-C", str(cwd),
        "--skip-git-repo-check",
        "--output-schema", str(schema_path),
        "-c", 'approval_policy="never"',
        "-",
    ]


def _nonneg_int(raw: object) -> int | None:
    if raw is None:
        return None
    if type(raw) is not int or raw < 0:
        raise ValueError("invalid token count")
    return raw


def _finalize_usage(usage: ProviderUsage) -> tuple[ProviderUsage | None, UsageCoverage]:
    fields = (usage.tokens_in, usage.tokens_cached, usage.tokens_out)
    known = sum(value is not None for value in fields)
    if known == 0:
        return None, "missing"
    return usage, ("complete" if known == len(fields) else "partial")


def _parse_disposition(raw: object) -> Disposition:
    data = json.loads(raw) if isinstance(raw, str) else raw
    if not isinstance(data, dict) or set(data.keys()) != _DISPOSITION_KEYS:
        raise ValueError("disposition does not match review response schema")
    verdict, summary, findings = data["verdict"], data["summary"], data["findings"]
    if type(verdict) is not str or verdict not in VERDICTS:
        raise ValueError("invalid disposition verdict")
    if type(summary) is not str:
        raise ValueError("invalid disposition summary")
    if not isinstance(findings, list) or any(type(item) is not str for item in findings):
        raise ValueError("invalid disposition findings")
    return Disposition(verdict=verdict, summary=summary, findings=tuple(findings))


def _parse_jsonl(stdout: bytes) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    for line in stdout.decode("utf-8").splitlines():
        parsed = json.loads(line)
        if not isinstance(parsed, dict):
            raise ValueError("stream line is not a JSON object")
        events.append(parsed)
    return events


def _parse_claude_usage(raw: object) -> tuple[ProviderUsage | None, UsageCoverage]:
    if raw is None:
        return None, "missing"
    if not isinstance(raw, dict):
        raise ValueError("invalid claude usage object")
    base_in = _nonneg_int(raw.get("input_tokens"))
    cache_write = _nonneg_int(raw.get("cache_creation_input_tokens"))
    cache_read = _nonneg_int(raw.get("cache_read_input_tokens"))
    out = _nonneg_int(raw.get("output_tokens"))
    tokens_in = None if base_in is None else base_in + (cache_write or 0) + (cache_read or 0)
    return _finalize_usage(ProviderUsage(tokens_in, cache_read, out))


def _parse_claude_cost(raw: object) -> tuple[float | None, CostCoverage]:
    if raw is None:
        return None, "missing"
    if isinstance(raw, bool) or not isinstance(raw, (int, float)) or not math.isfinite(raw) or raw < 0:
        raise ValueError("invalid claude total_cost_usd")
    return float(raw), "reported"


def parse_claude_stream(
    stdout: bytes, expected_model_id: str,
) -> tuple[Disposition, ProviderUsage | None, UsageCoverage, float | None, CostCoverage]:
    init_seen = False
    result_event: dict[str, Any] | None = None
    for event in _parse_jsonl(stdout):
        kind = event.get("type")
        if kind == "system" and event.get("subtype") == "init":
            if event.get("model") != expected_model_id:
                raise ValueError("claude init model mismatch")
            init_seen = True
        elif kind == "assistant":
            message = event.get("message")
            if isinstance(message, dict) and message.get("model") not in (None, expected_model_id):
                raise ValueError("claude assistant model mismatch")
        elif kind == "result":
            result_event = event
    if not init_seen or result_event is None:
        raise ValueError("claude stream missing init or result event")
    subtype = result_event.get("subtype")
    if (
        result_event.get("is_error")
        or result_event.get("terminal_reason") == "aborted_streaming"
        or (subtype is not None and subtype != "success")
    ):
        raise ValueError("claude result reported an error")
    model_usage = result_event.get("modelUsage")
    if model_usage is not None and (not isinstance(model_usage, dict) or set(model_usage) != {expected_model_id}):
        raise ValueError("claude modelUsage model mismatch")

    structured = result_event.get("structured_output")
    if structured is not None:
        if not isinstance(structured, dict):
            raise ValueError("invalid claude structured_output")
        disposition = _parse_disposition(structured)
    elif isinstance(result_event.get("result"), str):
        disposition = _parse_disposition(result_event["result"])
    else:
        raise ValueError("claude result missing disposition")

    usage, usage_coverage = _parse_claude_usage(result_event.get("usage"))
    cost_usd, cost_coverage = _parse_claude_cost(result_event.get("total_cost_usd"))
    return disposition, usage, usage_coverage, cost_usd, cost_coverage


def _merge_codex_usage(turns: list[dict[str, Any]]) -> tuple[ProviderUsage | None, UsageCoverage]:
    if not turns:
        return None, "missing"
    totals: list[int | None] = [0, 0, 0]
    for raw in turns:
        for idx, key in enumerate(("input_tokens", "cached_input_tokens", "output_tokens")):
            count = _nonneg_int(raw.get(key))
            totals[idx] = None if count is None or totals[idx] is None else totals[idx] + count
    return _finalize_usage(ProviderUsage(totals[0], totals[1], totals[2]))


def parse_codex_stream(
    stdout: bytes, expected_model_id: str,
) -> tuple[Disposition, ProviderUsage | None, UsageCoverage, float | None, CostCoverage]:
    last_message: str | None = None
    completed = False
    model_seen = False
    usage_turns: list[dict[str, Any]] = []
    for event in _parse_jsonl(stdout):
        item = event.get("item")
        for source in (event, item):
            if isinstance(source, dict) and source.get("model") is not None:
                if source["model"] != expected_model_id:
                    raise ValueError("codex stream model mismatch")
                model_seen = True
        kind = event.get("type")
        if kind in ("turn.failed", "error") or event.get("is_error"):
            raise ValueError("codex stream reported an error")
        if kind == "item.completed" and isinstance(item, dict) and item.get("type") == "agent_message":
            text = item.get("text")
            if not isinstance(text, str):
                raise ValueError("codex agent_message missing text")
            last_message = text
        elif kind == "turn.completed":
            completed = True
            raw_usage = event.get("usage")
            if raw_usage is not None:
                if not isinstance(raw_usage, dict):
                    raise ValueError("invalid codex usage object")
                usage_turns.append(raw_usage)
    if not completed or last_message is None:
        raise ValueError("codex stream missing terminal completion or disposition")
    if not model_seen:
        raise ValueError("codex stream missing runtime model attestation")
    disposition = _parse_disposition(last_message)
    usage, usage_coverage = _merge_codex_usage(usage_turns)
    return disposition, usage, usage_coverage, None, "missing"


# Runs the worker as the child of a Linux child subreaper, so every orphan it leaves (detached, untagged, holding no
# pipe) is reparented here rather than to init. Once the worker exits, or on SIGTERM, it kills its children until it
# has none left, and only then exits: with the worker's status, or 128 + SIGTERM. It exits 125 without starting the
# worker where it cannot become a subreaper.
_REAPER = """\
import ctypes, os, signal, sys, time
stop = []
signal.signal(signal.SIGTERM, lambda *_: stop.append(1))
try:
    prctl = ctypes.CDLL(None, use_errno=True).prctl
except (OSError, AttributeError):
    os._exit(125)
if not sys.platform.startswith("linux") or prctl(36, 1, 0, 0, 0) != 0:
    os._exit(125)
worker = os.fork()
if worker == 0:
    signal.signal(signal.SIGTERM, signal.SIG_DFL)
    try:
        os.execv(sys.argv[1], sys.argv[1:])
    finally:
        os._exit(127)
null = os.open(os.devnull, os.O_RDWR)
os.dup2(null, 0)
os.dup2(null, 1)
me = str(os.getpid())
code = None
def children():
    for name in filter(str.isdigit, os.listdir("/proc")):
        try:
            with open("/proc/%s/stat" % name, "rb") as fh:
                stat = fh.read().decode(errors="replace")
        except OSError:
            continue
        if stat[stat.rfind(")") + 2:].split()[1] == me:
            yield int(name)
while True:
    try:
        pid, status = os.waitpid(-1, os.WNOHANG)
    except ChildProcessError:
        break
    if pid == worker:
        code = os.waitstatus_to_exitcode(status)
    if pid:
        continue
    if stop or code is not None:
        for pid in children():
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass
    time.sleep(0.02)
os._exit(128 + signal.SIGTERM if stop or code is None else code if code >= 0 else 128 - code)
"""


def _tags_readable() -> bool:
    return os.path.isdir("/proc/self")


def _pipe_holders(inodes: frozenset[int]) -> set[int]:
    marks = {f"pipe:[{inode}]" for inode in inodes}
    holders: set[int] = set()
    try:
        names = os.listdir("/proc")
    except OSError as exc:
        raise ProcessesUnknown(f"cannot list /proc: {exc}") from exc
    for name in names:
        if not name.isdigit():
            continue
        try:
            fds = os.listdir(f"/proc/{name}/fd")
        except OSError:
            continue
        for fd in fds:
            try:
                if os.readlink(f"/proc/{name}/fd/{fd}") in marks:
                    holders.add(int(name))
                    break
            except OSError:
                continue
    return holders


def _tracking_scan(pipes: frozenset[int]) -> Callable[[str | None], dict[int, Process]]:
    """A run's scan where every process holding one of its pipes counts as tagged."""
    def scan(tag: str | None) -> dict[int, Process]:
        if not _tags_readable():
            raise ProcessesUnknown("run tags are unreadable without /proc")
        listing = processes(tag)
        holders = _pipe_holders(pipes) if pipes else set()
        return {pid: replace(p, tagged=True) if pid in holders else p for pid, p in listing.items()}
    return scan


def _terminate(proc: subprocess.Popen[bytes], tree: Tree, deadline: float) -> bool:
    """End the worker's whole tree; whether its reaper contained it and a look after `deadline` at the latest found it gone.

    The reaper is asked first, since only it holds the worker's orphans: killing it first would hand them to init.
    """
    if proc.poll() is None:
        try:
            proc.send_signal(signal.SIGTERM)
        except OSError:
            pass
        try:
            proc.wait(timeout=max(deadline - time.monotonic(), _POLL_INTERVAL_SECONDS))
        except subprocess.TimeoutExpired:
            pass
    contained = proc.returncode is not None and proc.returncode >= 0
    gone = expired = False
    while not expired:
        expired = time.monotonic() >= deadline
        try:
            if not tree.kill_round():
                gone = True
                break
        except ProcessesUnknown:
            pass
        if not expired:
            time.sleep(_POLL_INTERVAL_SECONDS)
    if proc.poll() is None:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            pass
    try:
        proc.wait(timeout=max(deadline - time.monotonic(), _POLL_INTERVAL_SECONDS))
    except subprocess.TimeoutExpired:
        return False
    return gone and contained


def _run_worker(
    argv: Sequence[str], *, prompt: str, cwd: str, env: Mapping[str, str],
    cancel_event: threading.Event, timeout_seconds: float, kill_grace_seconds: float = 2.0,
) -> bytes:
    if cancel_event.is_set():
        raise InterruptedError("review worker cancelled")
    try:
        _tracking_scan(frozenset())(None)
    except ProcessesUnknown as exc:
        raise ValueError(f"review worker process tracking unavailable: {exc}") from exc
    executable = shutil.which(argv[0], path=env.get("PATH", os.defpath))
    if executable is None:
        raise FileNotFoundError(f"review worker command not found: {argv[0]}")
    if cancel_event.is_set():
        raise InterruptedError("review worker cancelled")
    tag = f"review-worker-{uuid.uuid4().hex}"
    proc = subprocess.Popen(
        [sys.executable, "-I", "-S", "-c", _REAPER, os.path.abspath(executable), *argv[1:]], cwd=cwd,
        env={**env, RUN_TAG_ENV: tag}, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL, start_new_session=True,
    )
    assert proc.stdin is not None and proc.stdout is not None
    pipes = frozenset(os.fstat(stream.fileno()).st_ino for stream in (proc.stdin, proc.stdout))
    tree = Tree(proc.pid, tag, scan=_tracking_scan(pipes), session=proc.pid)
    stdout_chunks: list[bytes] = []
    overflow = threading.Event()

    def _write_stdin() -> None:
        assert proc.stdin is not None
        try:
            proc.stdin.write(prompt.encode("utf-8"))
        except OSError:
            pass
        finally:
            try:
                proc.stdin.close()
            except OSError:
                pass

    def _read_stdout() -> None:
        assert proc.stdout is not None
        total = 0
        try:
            while chunk := proc.stdout.read(_READ_CHUNK_BYTES):
                total += len(chunk)
                if total > _MAX_OUTPUT_BYTES:
                    overflow.set()
                    return
                stdout_chunks.append(chunk)
        finally:
            try:
                proc.stdout.close()
            except OSError:
                pass

    threads = (
        threading.Thread(target=_write_stdin, daemon=True),
        threading.Thread(target=_read_stdout, daemon=True),
    )
    deadline = time.monotonic() + timeout_seconds
    next_track = 0.0
    try:
        if cancel_event.is_set():
            raise InterruptedError("review worker cancelled")
        for thread in threads:
            thread.start()
        while True:
            if time.monotonic() >= next_track:
                tree.track_if_listable()
                next_track = time.monotonic() + _TRACK_INTERVAL_SECONDS
            if cancel_event.is_set():
                raise InterruptedError("review worker cancelled")
            if overflow.is_set():
                raise ValueError("review worker output exceeded its limit")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("review worker timed out")
            try:
                proc.wait(timeout=min(_POLL_INTERVAL_SECONDS, remaining))
            except subprocess.TimeoutExpired:
                continue
            if time.monotonic() >= deadline:
                raise TimeoutError("review worker timed out")
            break
    finally:
        teardown_deadline = time.monotonic() + kill_grace_seconds
        gone = _terminate(proc, tree, teardown_deadline)
        for thread in threads:
            if thread.ident is None:
                for stream in (proc.stdin, proc.stdout):
                    stream.close()
            else:
                thread.join(timeout=max(teardown_deadline - time.monotonic(), _POLL_INTERVAL_SECONDS))
        if not gone or any(thread.is_alive() for thread in threads):
            raise ValueError("review worker processes were not confirmed gone")

    if cancel_event.is_set():
        raise InterruptedError("review worker cancelled")
    if overflow.is_set():
        raise ValueError("review worker output exceeded its limit")
    if proc.returncode != 0:
        raise ValueError(f"review worker exited with status {proc.returncode}")
    return b"".join(stdout_chunks)


def probe_worker_bounds(
    harness: HarnessName, command: Sequence[str], *, env: Mapping[str, str], cwd: str,
    timeout_seconds: float = 5.0,
) -> BoundReport:
    flags = REQUIRED_FLAGS[harness]
    args = ["exec", "--help"] if harness == "codex" else ["--help"]
    try:
        stdout = _run_worker(
            [*command, *args], prompt="", cwd=cwd, env=env,
            cancel_event=threading.Event(), timeout_seconds=timeout_seconds,
            kill_grace_seconds=min(timeout_seconds, 2.0),
        )
    except (OSError, ValueError) as exc:
        return BoundReport((), tuple(flags), f"launch_blocked: {type(exc).__name__}")
    help_text = stdout.decode("utf-8", errors="replace")
    enforced = tuple(
        name for name, flag in flags.items() if re.search(rf"(?<![\w-]){re.escape(flag)}(?![\w-])", help_text)
    )
    return BoundReport(enforced, tuple(name for name in flags if name not in enforced))


def _preflight(config: ReviewWorkerConfig) -> tuple[str, ...]:
    refused = []
    if config.isolated is not True:
        refused.append("isolation_required")
    if config.reviewed is not True:
        refused.append("unreviewed_config")
    model = config.model
    expected_family = "anthropic" if config.harness == "claude" else "openai"
    cursor = harnesses.find("cursor")
    if not isinstance(model.model_id, str) or not MODEL_TOKEN.fullmatch(model.model_id):
        refused.append("model_invalid")
    elif cursor is None or cursor.family_for_model(model.model_id) != expected_family:
        refused.append("model_family_mismatch")
    if model.paid is not False:
        refused.append("paid_provider_disabled")
    if model.available is not True:
        refused.append("model_unavailable")
    for name in ("max_cost_usd", "timeout_seconds", "kill_grace_seconds"):
        try:
            _positive_number(getattr(config, name), name)
        except (ValueError, OverflowError):
            refused.append(f"missing_limit:{name}")
    try:
        with tempfile.TemporaryDirectory(prefix="review-preflight-") as scratch:
            build_worker_env(config.harness, scratch, account_home=config.account_home, approvals=config.approvals)
    except ApproverProfileExposed:
        refused.append("approver_profile_exposed")
    except (OSError, ValueError) as exc:
        refused.append(f"launch_blocked: {type(exc).__name__}")
    return tuple(refused)


def build_review_adapter(config: ReviewWorkerConfig) -> AdapterBuildResult:
    if config.harness not in _DEFAULT_COMMANDS:
        raise ValueError(f"unsupported review harness: {config.harness!r}")
    raw_command = _DEFAULT_COMMANDS[config.harness] if config.command is None else config.command
    if isinstance(raw_command, str) or not raw_command or any(not isinstance(p, str) or not p for p in raw_command):
        raise ValueError("command must be a non-empty sequence of non-empty strings")
    command = tuple(raw_command)
    refused = _preflight(config)
    bounds = None
    if not refused:
        with tempfile.TemporaryDirectory(prefix="review-probe-") as cwd:
            env = build_worker_env(config.harness, cwd, account_home=config.account_home, approvals=config.approvals)
            bounds = probe_worker_bounds(config.harness, command, env=env, cwd=cwd)
        if bounds.reason:
            refused = (bounds.reason,)
        refused += tuple(f"unmet_bound:{name}" for name in bounds.unmet)

    lock = threading.Lock()
    recorded: list[WorkerObservation] = []

    def review(request: ReviewRequest) -> Assessment:
        if refused:
            raise PermissionError(f"review worker refused: {refused}")
        if request.model_id != config.model.model_id:
            raise ValueError("review request model mismatch")
        _positive_number(request.max_cost_usd, "max_cost_usd")
        if config.max_cost_usd is None or request.max_cost_usd > config.max_cost_usd:
            raise ValueError("review request exceeds configured cost ceiling")
        prompt = build_review_prompt(request.payload)
        started = time.monotonic()
        scratch_root = tempfile.mkdtemp(prefix="review-worker-")
        try:
            os.chmod(scratch_root, 0o700)
            cwd = os.path.join(scratch_root, "cwd")
            tmp_dir = os.path.join(scratch_root, "tmp")
            for path in (cwd, tmp_dir):
                os.mkdir(path, 0o700)
                os.chmod(path, 0o700)
            env = build_worker_env(
                config.harness, tmp_dir, account_home=config.account_home, approvals=config.approvals,
            )
            if config.harness == "claude":
                argv = build_claude_argv(command, request.model_id, request.max_cost_usd)
            else:
                schema_path = os.path.join(scratch_root, "schema.json")
                with open(schema_path, "w", encoding="utf-8") as handle:
                    json.dump(REVIEW_RESPONSE_SCHEMA, handle, sort_keys=True)
                os.chmod(schema_path, 0o600)
                argv = build_codex_argv(command, request.model_id, cwd, schema_path, request.max_cost_usd)
            stdout = _run_worker(
                argv, prompt=prompt, cwd=cwd, env=env,
                cancel_event=request.cancel_event, timeout_seconds=config.timeout_seconds,
                kill_grace_seconds=config.kill_grace_seconds,
            )
        finally:
            shutil.rmtree(scratch_root, ignore_errors=True)

        parser = parse_claude_stream if config.harness == "claude" else parse_codex_stream
        disposition, usage, usage_coverage, cost_usd, cost_coverage = parser(stdout, request.model_id)
        observation = WorkerObservation(
            harness=config.harness, model_id=request.model_id, disposition=disposition,
            elapsed_ms=(time.monotonic() - started) * 1000.0, usage=usage,
            usage_coverage=usage_coverage, cost_usd=cost_usd, cost_coverage=cost_coverage,
        )
        with lock:
            recorded.append(observation)
        return Assessment(model_id=request.model_id, verdict=disposition.verdict, cost_usd=cost_usd, usage=usage)

    def observations() -> tuple[WorkerObservation, ...]:
        with lock:
            return tuple(recorded)

    enabled = not refused
    adapter = ReviewAdapter(
        harness=config.harness, model=config.model, review=review,
        max_cost_usd=config.max_cost_usd, reviewed=enabled, isolated=enabled,
    )
    return AdapterBuildResult(adapter=adapter, observations=observations, refused=refused, bounds=bounds)
