#!/usr/bin/env bash
set -euo pipefail
umask 077

usage() {
    echo "usage: deploy/qa-benchmark.sh {run|status}" >&2
    echo "       deploy/qa-benchmark.sh units {plan|upgrade|rollback} STAGE" >&2
}

if [[ $# -eq 3 && $1 == units && $2 =~ ^(plan|upgrade|rollback)$ && -n $3 ]]; then
    deploy="$(cd -P -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
    exec env -i PATH="$PATH" LANG=C.UTF-8 python3 -I - \
        "$2" "$3" "$deploy" "${HOME:?}/.config" "$HOME/.local/share" \
        "${XDG_CONFIG_HOME:-}" "${XDG_DATA_HOME:-}" "${XDG_RUNTIME_DIR:-}" <<'PY'
import configparser
import os
import re
import shlex
import sys
from pathlib import Path

action, root, deploy, *live = sys.argv[1:]
stage = Path(root).resolve()
units = stage / "systemd/user"
backup = stage / "previous"
service = "factory-qa-benchmark.service"
timer = "factory-qa-benchmark.timer"


def inventory(directory):
    if directory.is_symlink() or not directory.is_dir():
        sys.exit("expected a staged directory")
    files = {}
    for path in directory.iterdir():
        if path.is_symlink() or not path.is_file() or path.suffix not in (".service", ".timer"):
            sys.exit("stage only regular service and timer files without links or drop-ins")
        files[path.name] = path.read_bytes()
    return files


def runs_benchmark(command):
    if "qa-benchmark.sh" not in command and "qa_benchmark.py" not in command:
        return False
    args = shlex.split(command)
    if Path(args[0]).name == "env":
        args.pop(0)
        while args and (args[0] == "-i" or "=" in args[0]):
            args.pop(0)
    if args and Path(args[0]).name in ("sh", "bash", "python", "python3"):
        args.pop(0)
        if args[:1] == ["-I"]:
            args.pop(0)
    if len(args) < 2 or args[1] != "run" or Path(args[0]).name not in ("qa-benchmark.sh", "qa_benchmark.py"):
        sys.exit("ambiguous benchmark command")
    return True


def benchmark_pair(files):
    services = []
    targets = {}
    for name, data in files.items():
        unit = configparser.ConfigParser(interpolation=None, delimiters=("=",))
        unit.optionxform = str
        unit.read_string(data.decode())
        if unit.defaults() or any(
            "\n" in value for section in unit.values() for value in section.values()
        ):
            sys.exit("expected plain single-line unit directives")
        if name.endswith(".timer"):
            target = unit["Timer"].get("Unit", Path(name).stem + ".service")
            if not re.fullmatch(r"[\w.-]+\.service", target):
                sys.exit("expected a literal service target")
            targets[name] = target
        elif runs_benchmark(unit["Service"].get("ExecStart", "")):
            services.append(name)
    timers = [name for name, target in targets.items() if target in services]
    if len(services) != 1 or len(timers) != 1:
        sys.exit("expected exactly one offline benchmark service and one timer targeting it")
    return {name: files[name] for name in services + timers}


def migrate():
    live_dirs = {(Path(path) / "systemd/user").resolve() for path in live if path}
    if units in live_dirs or units.parent.is_symlink():
        sys.exit("use a detached staging copy outside the user configuration")
    current = inventory(units)
    maintained = {name: (Path(deploy) / name).read_bytes() for name in (service, timer)}
    outgoing = benchmark_pair(current)
    if action == "rollback":
        if outgoing != maintained:
            sys.exit("maintained units have changed")
        incoming = inventory(backup)
        if len(incoming) != 2:
            sys.exit("expected only the previous service and timer")
    else:
        if os.path.lexists(backup):
            sys.exit("previous backup already exists")
        incoming = maintained

    if current.keys() & incoming.keys():
        sys.exit("refusing to overwrite an existing unit")
    remaining = {name: data for name, data in current.items() if name not in outgoing}
    if benchmark_pair({**remaining, **incoming}) != incoming:
        sys.exit("unexpected benchmark timer target")
    print(" + ".join(sorted(outgoing)), "->", " + ".join(sorted(incoming)))
    if action == "plan":
        return

    if action == "upgrade":
        backup.mkdir(mode=0o700)
        for name in outgoing:
            os.link(units / name, backup / name)
        for name, data in incoming.items():
            with (units / name).open("xb") as dest:
                dest.write(data)
    else:
        for name in incoming:
            os.link(backup / name, units / name)
    for name in outgoing:
        (units / name).unlink()
    if action == "rollback":
        for name in incoming:
            (backup / name).unlink()
        backup.rmdir()


try:
    migrate()
except (OSError, configparser.Error, KeyError, ValueError):
    sys.exit("cannot migrate staged units, check the snapshot and retry in a fresh stage")
PY
fi

if [[ $# -ne 1 ]]; then
    usage
    exit 2
fi
SUBCOMMAND="$1"
case "$SUBCOMMAND" in
    run | status) ;;
    -h | --help) usage; exit 0 ;;
    *) usage; exit 2 ;;
esac

CALLER_HOME="${HOME:-}"
RUN_PATH="${PATH:-/usr/bin:/bin}"
TMP_BASE_RAW="${TMPDIR:-/tmp}"
CALLER_STATE_DIR="${ORCH_STATE_DIR:-}"
CALLER_REPO="${ORCH_QA_BENCHMARK_REPO:-}"
CALLER_PYTHON="${ORCH_QA_BENCHMARK_PYTHON:-}"
TIMEOUT="${ORCH_QA_BENCHMARK_TIMEOUT:-30m}"
CALLER_NOW="${ORCH_QA_BENCHMARK_NOW:-}"
CALLER_ORCH_DB="${ORCH_DB:-}"
CALLER_XDG_STATE="${XDG_STATE_HOME:-}"
CALLER_XDG_CONFIG="${XDG_CONFIG_HOME:-}"
INTERNAL_LOCKED="${_QA_BENCHMARK_LOCKED:-}"

IFS=$' \t\n'
for env_name in $(compgen -e); do
    case "$env_name" in
        PATH | LANG) ;;
        *) unset "$env_name" 2>/dev/null || true ;;
    esac
done
export PATH="$RUN_PATH"
export LANG="C.UTF-8"

resolve_path() {
    local target="$1"
    local suffix=""
    local base
    [[ -n "$target" ]] || return 1
    while [[ "$target" != "/" && ! -d "$target" ]]; do
        base="$(basename -- "$target")"
        if [[ -n "$suffix" ]]; then
            suffix="${base}/${suffix}"
        else
            suffix="$base"
        fi
        target="$(dirname -- "$target")"
    done
    local resolved
    resolved="$(cd -P -- "$target" 2>/dev/null && pwd -P)" || return 1
    if [[ -n "$suffix" ]]; then
        if [[ "$resolved" == "/" ]]; then
            printf '/%s\n' "$suffix"
        else
            printf '%s/%s\n' "$resolved" "$suffix"
        fi
    else
        printf '%s\n' "$resolved"
    fi
}

is_same_or_under() {
    local candidate="$1"
    local root="$2"
    [[ "$candidate" == "$root" || "$candidate" == "${root}/"* ]]
}

paths_overlap() {
    is_same_or_under "$1" "$2" || is_same_or_under "$2" "$1"
}

run_git() {
    env -i \
        "HOME=${SCRATCH_HOME}" \
        "TMPDIR=${SCRATCH_DIR}" \
        "PATH=${RUN_PATH}" \
        "LANG=C.UTF-8" \
        "GIT_CONFIG_NOSYSTEM=1" \
        "GIT_CONFIG_GLOBAL=/dev/null" \
        "GIT_TERMINAL_PROMPT=0" \
        git "$@" 8>&-
}

run_with_timeout() {
    local limit="$1"
    shift
    if command -v timeout >/dev/null 2>&1; then
        env -i \
            "HOME=${SCRATCH_HOME}" \
            "TMPDIR=${SCRATCH_DIR}" \
            "PATH=${RUN_PATH}" \
            "LANG=C.UTF-8" \
            timeout --kill-after=30s "$limit" "$@" 8>&-
    elif command -v gtimeout >/dev/null 2>&1; then
        env -i \
            "HOME=${SCRATCH_HOME}" \
            "TMPDIR=${SCRATCH_DIR}" \
            "PATH=${RUN_PATH}" \
            "LANG=C.UTF-8" \
            gtimeout --kill-after=30s "$limit" "$@" 8>&-
    elif command -v perl >/dev/null 2>&1; then
        env -i \
            "HOME=${SCRATCH_HOME}" \
            "TMPDIR=${SCRATCH_DIR}" \
            "PATH=${RUN_PATH}" \
            "LANG=C.UTF-8" \
            "LC_ALL=C" \
            perl -MPOSIX=:sys_wait_h -MTime::HiRes=time,sleep -e '
            my ($spec, @cmd) = @ARGV;
            my $secs;
            if ($spec =~ /\A(\d+(?:\.\d+)?)([smhd]?)\z/) {
                my ($n, $u) = ($1, $2);
                my %mult = ("" => 1, s => 1, m => 60, h => 3600, d => 86400);
                $secs = $n * $mult{$u};
            } else {
                die "qa-benchmark: invalid timeout $spec\n";
            }
            my $pid = fork();
            die "fork failed: $!\n" unless defined $pid;
            if ($pid == 0) {
                setpgrp(0, 0);
                exec @cmd;
                exit 127;
            }
            my $deadline = time() + $secs;
            while (1) {
                my $done = waitpid($pid, WNOHANG);
                if ($done > 0) {
                    exit(($? & 127) ? 128 + ($? & 127) : ($? >> 8));
                }
                last if time() >= $deadline;
                my $rem = $deadline - time();
                sleep($rem < 0.05 ? $rem : 0.05) if $rem > 0;
            }
            kill("-TERM", $pid);
            my $kill_at = time() + 30;
            while (time() < $kill_at) {
                my $done = waitpid($pid, WNOHANG);
                exit 124 if $done > 0;
                sleep(0.05);
            }
            kill("-KILL", $pid);
            waitpid($pid, 0);
            exit 124;
        ' -- "$limit" "$@" 8>&-
    else
        echo "qa-benchmark: timeout(1) is required" >&2
        return 1
    fi
}

HELPER_PYTHON="$(command -v python3 2>/dev/null || true)"
if [[ -z "$HELPER_PYTHON" || ! -x "$HELPER_PYTHON" ]]; then
    echo "qa-benchmark: python3 is required" >&2
    exit 1
fi

run_state_helper() {
    env -i \
        "PATH=${RUN_PATH}" \
        "LANG=C.UTF-8" \
        "$HELPER_PYTHON" -I - "$@" "$SCRIPT_DIR/../scripts" 8>&- 9>&- <<'PY'
import fcntl
import json
import math
import os
import re
import secrets
import struct
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

sys.dont_write_bytecode = True
sys.path.insert(0, sys.argv.pop())
from qa_benchmark import format_revision, is_passing_report, parse_utc

MAX_RETAINED_RUNS = 120
MAX_FRESH_SECONDS = 7 * 3600
MAX_FUTURE_SKEW_SECONDS = 60
UNSAFE_RE = re.compile(r"/|run-\d+-|agent_id|hostname|gh[po]_|github_pat_|sk-ant-")
STAMP_SEQ_RE = re.compile(r"^(\d{8}T\d{6}Z)-(\d+)-")


def resolve_now(raw):
    if not raw:
        return datetime.now(timezone.utc)
    dt = parse_utc(raw)
    if dt is None:
        sys.stderr.write("qa-benchmark: invalid ORCH_QA_BENCHMARK_NOW\n")
        raise SystemExit(2)
    return dt


def format_utc(dt):
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def reject_constant(token):
    raise ValueError(f"invalid JSON constant: {token}")


def serialize_json(payload):
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False)


def is_unsafe_text(text):
    return bool(UNSAFE_RE.search(text))


def atomic_write_json(path, payload):
    text = serialize_json(payload)
    if is_unsafe_text(text):
        raise ValueError("unsafe record output")
    parent = path.parent
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(parent))
    tmp_path = Path(tmp_name)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(str(tmp_path), str(path))
    except BaseException:
        try:
            tmp_path.unlink()
        except OSError:
            pass
        raise


def unique_keys(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate JSON key")
    return result


def read_json_dict(path):
    try:
        raw = path.read_text(encoding="utf-8")
        data = json.loads(raw, parse_constant=reject_constant, object_pairs_hook=unique_keys)
    except (OSError, ValueError, RecursionError):
        return None
    return data if isinstance(data, dict) else None


def record_epoch(record):
    if not isinstance(record, dict):
        return -math.inf
    dt = parse_utc(record.get("finished_at_utc"))
    return dt.timestamp() if dt is not None else -math.inf


def list_run_files(runs_dir):
    if not runs_dir.is_dir():
        return []
    entries = []
    for entry in runs_dir.iterdir():
        if entry.name.startswith(".") or not entry.name.endswith(".json"):
            continue
        if entry.is_file():
            entries.append(entry)
    return entries


def sorted_run_records(runs_dir):
    items = []
    for path in list_run_files(runs_dir):
        rec = read_json_dict(path)
        items.append((record_epoch(rec), path.name, path, rec))
    items.sort(key=lambda item: (item[0], item[1]), reverse=True)
    return items


def next_record_path(runs_dir, finished_dt):
    stamp = finished_dt.strftime("%Y%m%dT%H%M%SZ")
    seq = finished_dt.microsecond
    prefix = stamp + "-"
    for path in list_run_files(runs_dir):
        if not path.name.startswith(prefix):
            continue
        match = STAMP_SEQ_RE.match(path.name)
        if match is not None:
            existing = int(match.group(2))
            if existing >= seq:
                seq = existing + 1
    while True:
        candidate = runs_dir / f"{stamp}-{seq:08d}-{secrets.token_hex(4)}.json"
        if not candidate.exists():
            return candidate


def make_fallback_record(reason, started_at_utc, finished_at_utc, revision, exit_code):
    return {
        "schema_version": 1,
        "source": "offline-control-suite",
        "status": "failed",
        "started_at_utc": started_at_utc,
        "finished_at_utc": finished_at_utc,
        "revision": revision,
        "failure_reasons": [reason],
        "exit_code": exit_code,
    }


def normalize_record(stdout_path, bench_rc, started_at_utc, now_dt, revision):
    finished_default = format_utc(now_dt)

    def failure(reason):
        return make_fallback_record(reason, started_at_utc, finished_default, revision, bench_rc)

    if bench_rc == 124:
        return failure("benchmark-timeout")
    record = read_json_dict(stdout_path)
    if record is None or record.get("status") not in ("passed", "failed"):
        return failure("benchmark-unreadable")
    try:
        serialized = serialize_json(record)
    except (ValueError, RecursionError):
        return failure("benchmark-unreadable")
    if is_unsafe_text(serialized):
        return failure("benchmark-unsafe-output")
    if record["status"] == "passed":
        if bench_rc:
            return failure("benchmark-nonzero-exit")
        if not is_passing_report(record, revision):
            return failure("benchmark-inconsistent")
        return record

    record.setdefault("schema_version", 1)
    record.setdefault("source", "offline-control-suite")
    record.setdefault("started_at_utc", started_at_utc)
    if parse_utc(record.get("finished_at_utc")) is None:
        record["finished_at_utc"] = finished_default
    record.setdefault("revision", revision)
    reasons = record.get("failure_reasons")
    if not isinstance(reasons, list) or not all(isinstance(r, str) for r in reasons):
        record["failure_reasons"] = []
    return record


def is_writer_active(lock_path):
    if not lock_path.is_file():
        return False
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(str(lock_path), flags)
    except OSError:
        return False
    try:
        if sys.platform == "darwin" or sys.platform.startswith(("freebsd", "openbsd", "netbsd")):
            fmt = "qqihh"
            req = struct.pack(fmt, 0, 0, 0, fcntl.F_RDLCK, os.SEEK_SET)
            res = fcntl.fcntl(fd, fcntl.F_GETLK, req)
            lock_type = struct.unpack(fmt, res)[3]
        else:
            fmt = "hhqqi0q"
            req = struct.pack(fmt, fcntl.F_RDLCK, os.SEEK_SET, 0, 0, 0)
            res = fcntl.fcntl(fd, fcntl.F_GETLK, req)
            lock_type = struct.unpack(fmt, res)[0]
        return lock_type != fcntl.F_UNLCK
    except OSError:
        return False
    finally:
        os.close(fd)


def cmd_record(args):
    bench_dir = Path(args[0])
    stdout_path = Path(args[1])
    bench_rc = int(args[2])
    revision = format_revision(args[3])
    now_dt = resolve_now(args[4])

    pending_path = bench_dir / "pending.json"
    pending_data = read_json_dict(pending_path)
    started_at_utc = (
        pending_data["started_at_utc"]
        if pending_data is not None and parse_utc(pending_data.get("started_at_utc")) is not None
        else format_utc(now_dt)
    )
    record = normalize_record(stdout_path, bench_rc, started_at_utc, now_dt, revision)
    runs_dir = bench_dir / "runs"
    runs_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(str(runs_dir), 0o700)

    finished_dt = parse_utc(record.get("finished_at_utc")) or now_dt
    target = next_record_path(runs_dir, finished_dt)
    output = serialize_json(record)
    record["sample_file"] = target.name
    record["checkout_revision"] = revision
    atomic_write_json(target, record)
    atomic_write_json(bench_dir / "latest.json", record)

    for _, _, old_path, _ in sorted_run_records(runs_dir)[MAX_RETAINED_RUNS:]:
        try:
            old_path.unlink()
        except OSError:
            pass

    for leftover in bench_dir.glob(".pending.json.*.tmp"):
        try:
            leftover.unlink()
        except OSError:
            pass
    try:
        pending_path.unlink()
    except FileNotFoundError:
        pass
    print(output)
    return bench_rc or int(record["status"] != "passed")


def emit_status(healthy, reason, latest_status, last_success_at_utc):
    payload = {
        "healthy": healthy,
        "reason": reason,
        "latest_status": latest_status,
        "last_success_at_utc": last_success_at_utc,
    }
    print(serialize_json(payload))
    return 0 if healthy else 1


def cmd_status(args):
    bench_dir = Path(args[0])
    now_dt = resolve_now(args[1])

    if not bench_dir.is_dir():
        return emit_status(False, "never-run", None, None)

    runs = sorted_run_records(bench_dir / "runs")
    latest_path = bench_dir / "latest.json"
    latest_exists = latest_path.exists()
    latest_raw = read_json_dict(latest_path) if latest_exists else None
    latest_record = (
        latest_raw
        if latest_raw is not None and latest_raw.get("status") in ("passed", "failed")
        else None
    )

    newest_run = None
    newest_run_name = None
    newest_run_epoch = -math.inf
    last_success_at_utc = None

    for epoch, name, _, rec in runs:
        if rec is None or rec.get("status") not in ("passed", "failed"):
            continue
        if newest_run is None:
            newest_run = rec
            newest_run_name = name
            newest_run_epoch = epoch
        if rec.get("sample_file") == name and is_passing_report(rec, rec.get("checkout_revision")):
            last_success_at_utc = rec["finished_at_utc"]
            break

    newer_run_failed = (
        latest_record is not None
        and latest_record["status"] == "passed"
        and newest_run is not None
        and not is_passing_report(newest_run, newest_run.get("checkout_revision"))
        and newest_run_epoch >= record_epoch(latest_record)
    )

    latest_status = (
        "failed"
        if newer_run_failed
        else (
            latest_record["status"]
            if latest_record is not None
            else (newest_run["status"] if newest_run is not None else None)
        )
    )

    pending_exists = any(bench_dir.glob(".pending.json.*.tmp")) or (
        bench_dir / "pending.json"
    ).exists()
    if pending_exists and not is_writer_active(bench_dir / "writer.lock"):
        return emit_status(False, "interrupted", latest_status, last_success_at_utc)

    if not latest_exists and not runs:
        return emit_status(False, "never-run", None, None)
    if not latest_exists:
        return emit_status(False, "interrupted", latest_status, last_success_at_utc)
    if latest_record is None:
        return emit_status(False, "latest-failed", None, last_success_at_utc)
    if newer_run_failed or not is_passing_report(latest_record, latest_record.get("checkout_revision")):
        return emit_status(False, "latest-failed", "failed", last_success_at_utc)
    sample_file = latest_record.get("sample_file")
    if (
        not isinstance(sample_file, str)
        or not sample_file
        or "/" in sample_file
        or sample_file.startswith(".")
        or not sample_file.endswith(".json")
        or newest_run is None
        or newest_run_name != sample_file
        or newest_run != latest_record
    ):
        return emit_status(False, "interrupted", "passed", last_success_at_utc)

    finished_dt = parse_utc(latest_record.get("finished_at_utc"))
    age_seconds = (now_dt - finished_dt).total_seconds()
    if age_seconds >= MAX_FRESH_SECONDS or age_seconds < -MAX_FUTURE_SKEW_SECONDS:
        return emit_status(False, "stale", "passed", latest_record["finished_at_utc"])

    return emit_status(True, "ok", "passed", latest_record["finished_at_utc"])


def main(argv):
    action = argv[0]
    if action == "record":
        return cmd_record(argv[1:])
    if action == "status":
        return cmd_status(argv[1:])
    raise SystemExit(2)


raise SystemExit(main(sys.argv[1:]))
PY
}

SCRIPT_DIR="$(cd -P -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
SCRIPT_FILE="${SCRIPT_DIR}/$(basename -- "${BASH_SOURCE[0]}")"
REPO_ROOT="${CALLER_REPO:-$(cd -P -- "${SCRIPT_DIR}/.." && pwd -P)}"
if [[ -z "$CALLER_STATE_DIR" && -z "$CALLER_HOME" ]]; then
    echo "qa-benchmark: HOME or ORCH_STATE_DIR is required" >&2
    exit 1
fi
STATE_DIR="${CALLER_STATE_DIR:-${CALLER_HOME}/.local/state/factory}"
BENCHMARK_DIR="${STATE_DIR}/qa-benchmark"

if [[ "$SUBCOMMAND" == "status" ]]; then
    run_state_helper status "$BENCHMARK_DIR" "$CALLER_NOW"
    exit $?
fi

RESOLVED_TMP_BASE="$(resolve_path "$TMP_BASE_RAW")"
FORBIDDEN_DIRS=(
    "$(resolve_path "$STATE_DIR")"
    "/srv/orch"
)
if [[ -n "$CALLER_HOME" ]]; then
    FORBIDDEN_DIRS+=(
        "$(resolve_path "${CALLER_HOME}/.local/state/factory")"
        "$(resolve_path "${CALLER_HOME}/.config")"
    )
fi
if [[ -n "$CALLER_ORCH_DB" ]]; then
    FORBIDDEN_DIRS+=("$(resolve_path "$(dirname -- "$CALLER_ORCH_DB")")")
fi
if [[ -n "$CALLER_XDG_STATE" ]]; then
    FORBIDDEN_DIRS+=("$(resolve_path "${CALLER_XDG_STATE}/factory")")
fi
if [[ -n "$CALLER_XDG_CONFIG" ]]; then
    FORBIDDEN_DIRS+=("$(resolve_path "${CALLER_XDG_CONFIG}")")
fi

for forbidden in "${FORBIDDEN_DIRS[@]}"; do
    if is_same_or_under "$RESOLVED_TMP_BASE" "$forbidden"; then
        echo "qa-benchmark: refusing unsafe scratch directory" >&2
        exit 1
    fi
done

LOCK_FILE="${BENCHMARK_DIR}/lock"
if [[ "$INTERNAL_LOCKED" != "$$" ]] || ! ( : >&9 && : >&8 ) 2>/dev/null || [[ ! -f "${BENCHMARK_DIR}/pending.json" ]]; then
    mkdir -p "$STATE_DIR"
    mkdir -m 0700 -p "$BENCHMARK_DIR"
    chmod 0700 "$BENCHMARK_DIR"
    exec 9>>"$LOCK_FILE"
    exec env -i \
        "PATH=${RUN_PATH}" \
        "LANG=C.UTF-8" \
        "HOME=${CALLER_HOME}" \
        "TMPDIR=${TMP_BASE_RAW}" \
        "ORCH_STATE_DIR=${CALLER_STATE_DIR}" \
        "ORCH_QA_BENCHMARK_REPO=${CALLER_REPO}" \
        "ORCH_QA_BENCHMARK_PYTHON=${CALLER_PYTHON}" \
        "ORCH_QA_BENCHMARK_TIMEOUT=${TIMEOUT}" \
        "ORCH_QA_BENCHMARK_NOW=${CALLER_NOW}" \
        "ORCH_DB=${CALLER_ORCH_DB}" \
        "XDG_STATE_HOME=${CALLER_XDG_STATE}" \
        "XDG_CONFIG_HOME=${CALLER_XDG_CONFIG}" \
        "$HELPER_PYTHON" -I -c '
import fcntl, json, os, shutil, subprocess, sys, tempfile
from datetime import datetime, timezone
from pathlib import Path

bench_dir = Path(sys.argv[1])
raw_now = sys.argv[2]
exec_argv = sys.argv[3:]

if not raw_now:
    now_dt = datetime.now(timezone.utc)
else:
    text = raw_now.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        dt = None
    if dt is None or dt.tzinfo is None:
        sys.stderr.write("qa-benchmark: invalid ORCH_QA_BENCHMARK_NOW\n")
        raise SystemExit(2)
    now_dt = dt.astimezone(timezone.utc)

run_path = os.environ.get("PATH", "/usr/bin:/bin")
flock_bin = shutil.which("flock", path=run_path)
if flock_bin is not None:
    res = subprocess.run(
        [flock_bin, "-n", "-E", "75", "9"],
        env={"PATH": run_path, "LANG": "C.UTF-8"},
        pass_fds=(9,),
    )
    if res.returncode == 75:
        sys.stdout.write("skipped: run in progress\n")
        raise SystemExit(0)
    if res.returncode != 0:
        raise SystemExit(res.returncode)
else:
    try:
        fcntl.flock(9, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        sys.stdout.write("skipped: run in progress\n")
        raise SystemExit(0)
os.set_inheritable(9, True)

runs_dir = bench_dir / "runs"
bench_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
os.chmod(str(bench_dir), 0o700)
runs_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
os.chmod(str(runs_dir), 0o700)

wfd = os.open(str(bench_dir / "writer.lock"), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
if wfd != 8:
    os.dup2(wfd, 8)
    os.close(wfd)
os.fchmod(8, 0o600)
os.set_inheritable(8, True)

payload = {
    "schema_version": 1,
    "source": "offline-control-suite",
    "status": "pending",
    "started_at_utc": now_dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z"),
    "revision": None,
}
text = json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False)
fd, tmp_name = tempfile.mkstemp(prefix=".pending.json.", suffix=".tmp", dir=str(bench_dir))
tmp_path = Path(tmp_name)
try:
    os.fchmod(fd, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(text + "\n")
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(str(tmp_path), str(bench_dir / "pending.json"))
except BaseException:
    try:
        tmp_path.unlink()
    except OSError:
        pass
    raise

try:
    fcntl.lockf(8, fcntl.LOCK_EX | fcntl.LOCK_NB)
except BlockingIOError:
    sys.stdout.write("skipped: run in progress\n")
    raise SystemExit(0)

os.environ["_QA_BENCHMARK_LOCKED"] = str(os.getpid())
os.execv(exec_argv[0], exec_argv)
' "$BENCHMARK_DIR" "$CALLER_NOW" "$BASH" "$SCRIPT_FILE" "$SUBCOMMAND"
fi

if [[ -z "$CALLER_PYTHON" && -z "$CALLER_HOME" ]]; then
    echo "qa-benchmark: python interpreter not executable" >&2
    exit 1
fi
RAW_PYTHON="${CALLER_PYTHON:-${CALLER_HOME}/.local/share/factory/venv/bin/python}"
if [[ ! -x "$RAW_PYTHON" ]]; then
    echo "qa-benchmark: python interpreter not executable" >&2
    exit 1
fi
VENV_BIN="$(cd -P -- "$(dirname -- "$RAW_PYTHON")" && pwd -P)"
PYTHON_BIN="${VENV_BIN}/$(basename -- "$RAW_PYTHON")"

SCRATCH_DIR=""
cleanup() {
    if [[ -n "$SCRATCH_DIR" && -d "$SCRATCH_DIR" ]]; then
        rm -rf -- "$SCRATCH_DIR"
    fi
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

mkdir -p "$RESOLVED_TMP_BASE"
SCRATCH_DIR="$(mktemp -d "${RESOLVED_TMP_BASE}/qa-benchmark.XXXXXX")"
chmod 0700 "$SCRATCH_DIR"
SCRATCH_DIR="$(cd -P -- "$SCRATCH_DIR" && pwd -P)"

for forbidden in "${FORBIDDEN_DIRS[@]}"; do
    if paths_overlap "$SCRATCH_DIR" "$forbidden"; then
        echo "qa-benchmark: refusing unsafe scratch directory" >&2
        exit 1
    fi
done

CLONE_DIR="${SCRATCH_DIR}/repo"
SCRATCH_HOME="${SCRATCH_DIR}/home"
mkdir -m 0700 -p "$SCRATCH_HOME"

MAIN_SHA="$(run_git -C "$REPO_ROOT" rev-parse --verify --quiet "refs/heads/main^{commit}")" || {
    echo "qa-benchmark: refs/heads/main not found" >&2
    exit 1
}

run_git -c core.hooksPath=/dev/null clone --quiet --no-checkout -- "$REPO_ROOT" "$CLONE_DIR"
run_git -c core.hooksPath=/dev/null -C "$CLONE_DIR" checkout --quiet --detach "$MAIN_SHA"

BENCH_STDOUT="${SCRATCH_DIR}/benchmark.stdout"
bench_rc=0
(
    cd -- "$CLONE_DIR"
    run_with_timeout "$TIMEOUT" \
        env -i \
            "HOME=${SCRATCH_HOME}" \
            "TMPDIR=${SCRATCH_DIR}" \
            "PATH=${VENV_BIN}:/usr/bin:/bin" \
            "LANG=C.UTF-8" \
            "$PYTHON_BIN" -I scripts/qa_benchmark.py run --format json
) >"$BENCH_STDOUT" || bench_rc=$?

run_state_helper record "$BENCHMARK_DIR" "$BENCH_STDOUT" "$bench_rc" "$MAIN_SHA" "$CALLER_NOW"
