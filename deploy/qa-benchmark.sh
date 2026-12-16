#!/usr/bin/env bash
set -euo pipefail

usage() {
    echo "usage: deploy/qa-benchmark.sh run" >&2
}

if [[ $# -ne 1 ]]; then
    usage
    exit 2
fi
case "$1" in
    run) ;;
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
CALLER_ORCH_DB="${ORCH_DB:-}"
CALLER_XDG_STATE="${XDG_STATE_HOME:-}"
CALLER_XDG_CONFIG="${XDG_CONFIG_HOME:-}"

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

acquire_lock_nb() {
    if command -v flock >/dev/null 2>&1; then
        env -i "PATH=${RUN_PATH}" "LANG=C.UTF-8" flock -n -E 75 9
    elif command -v perl >/dev/null 2>&1; then
        env -i "PATH=${RUN_PATH}" "LANG=C.UTF-8" "LC_ALL=C" perl -MFcntl=:flock -e '
            open(my $fh, ">&=", 9) or exit 2;
            flock($fh, LOCK_EX | LOCK_NB) or exit 75;
        '
    else
        echo "qa-benchmark: flock(1) is required" >&2
        return 2
    fi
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
        git "$@"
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
            timeout --kill-after=30s "$limit" "$@"
    elif command -v gtimeout >/dev/null 2>&1; then
        env -i \
            "HOME=${SCRATCH_HOME}" \
            "TMPDIR=${SCRATCH_DIR}" \
            "PATH=${RUN_PATH}" \
            "LANG=C.UTF-8" \
            gtimeout --kill-after=30s "$limit" "$@"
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
        ' -- "$limit" "$@"
    else
        echo "qa-benchmark: timeout(1) is required" >&2
        return 1
    fi
}

SCRIPT_DIR="$(cd -P -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
REPO_ROOT="${CALLER_REPO:-$(cd -P -- "${SCRIPT_DIR}/.." && pwd -P)}"
if [[ -z "$CALLER_STATE_DIR" && -z "$CALLER_HOME" ]]; then
    echo "qa-benchmark: HOME or ORCH_STATE_DIR is required" >&2
    exit 1
fi
STATE_DIR="${CALLER_STATE_DIR:-${CALLER_HOME}/.local/state/factory}"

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

LOCK_DIR="${STATE_DIR}/qa-benchmark"
LOCK_FILE="${LOCK_DIR}/lock"
mkdir -p "$STATE_DIR"
mkdir -m 0700 -p "$LOCK_DIR"
chmod 0700 "$LOCK_DIR"
exec 9>>"$LOCK_FILE"

lock_rc=0
acquire_lock_nb || lock_rc=$?
if [[ "$lock_rc" -eq 75 ]]; then
    printf 'skipped: run in progress\n'
    exit 0
elif [[ "$lock_rc" -ne 0 ]]; then
    exit "$lock_rc"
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

status=0
(
    cd -- "$CLONE_DIR"
    run_with_timeout "$TIMEOUT" \
        env -i \
            "HOME=${SCRATCH_HOME}" \
            "TMPDIR=${SCRATCH_DIR}" \
            "PATH=${VENV_BIN}:/usr/bin:/bin" \
            "LANG=C.UTF-8" \
            "$PYTHON_BIN" -I scripts/qa_benchmark.py run --format json
) || status=$?
exit "$status"
