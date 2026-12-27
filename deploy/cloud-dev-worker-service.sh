#!/usr/bin/env bash
# Run `orch cloud-dev-worker` under a restart supervisor, on a host without a
# systemd user session (for example WSL). A small supervisor loop owns the
# worker and starts it again whenever it exits or is killed.
#
#   cloud-dev-worker-service.sh start               start unless running; clears a stop
#   cloud-dev-worker-service.sh stop                stop the supervisor and its worker,
#                                                   and hold them stopped
#   cloud-dev-worker-service.sh restart             stop, then start; clears a stop
#   cloud-dev-worker-service.sh restart --unless-held
#                                                   the same, but exit 3 and change
#                                                   nothing if held stopped
#   cloud-dev-worker-service.sh ensure              start unless running or held stopped
#   cloud-dev-worker-service.sh status              exit 0 if running, 3 if not
#   cloud-dev-worker-service.sh install-autostart   enable autostart (see below)
#   cloud-dev-worker-service.sh remove-autostart    disable it
#
# On a host retired as the orch host (~/.config/factory/orch-retired),
# start, restart and ensure do nothing and exit 79; stop and status still
# work, and a running supervisor exits once its worker exits.
#
# start, restart and ensure exit 78 on a bad QA cloud env file.
#
# Autostart: install-autostart writes ~/.config/factory/cloud-dev-worker-autostart,
# which records the choice. When `crontab` exists it also installs an
# @reboot line and a 5-minute `ensure` watchdog, tagged
# "# factory-cloud-dev-worker" and replaced, never duplicated, on every run.
# Only lines that end in that tag are replaced or removed. Cron is what starts
# the worker. The cron lines use the default state directory and log there,
# whatever ORCH_STATE_DIR was at install time. ORCH_CRONTAB names the crontab
# command (default: crontab on PATH). If the current crontab cannot be read
# (anything but "no crontab for <user>"), install-autostart and
# remove-autostart change nothing and exit 1.
set -euo pipefail

usage() {
    echo "usage: cloud-dev-worker-service.sh {start|stop|restart [--unless-held]|ensure|status|install-autostart|remove-autostart}" >&2
    exit 2
}

COMMAND="${1:-}"
RESTART_MODE=""
if [[ "$COMMAND" == restart ]]; then
    RESTART_MODE="${2:-}"
    [[ -z "$RESTART_MODE" || "$RESTART_MODE" == --unless-held ]] || usage
fi

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SELF="${HERE}/$(basename "${BASH_SOURCE[0]}")"
CONTAIN="${HERE}/contain.sh"
# shellcheck source=deploy/host-pidns.sh
. "${HERE}/host-pidns.sh"

DEFAULT_STATE="${HOME}/.local/state/factory"
STATE="${ORCH_STATE_DIR:-${DEFAULT_STATE}}"
if [[ "$COMMAND" == _supervise ]]; then
    (($# >= 2)) || usage
    STATE="$2"
fi
PROC="${ORCH_PROC_DIR:-/proc}"
CONFIG="${HOME}/.config/factory"
QA_ENV="${HERE%/*}/lib/qa_env.py"
POLL_ENV="${CONFIG}/orch-poll.env"
AUTOSTART="${CONFIG}/cloud-dev-worker-autostart"
MARKER="# factory-cloud-dev-worker"
CRONTAB="${ORCH_CRONTAB:-crontab}"
RESTART_SEC="${ORCH_CLOUD_DEV_WORKER_RESTART_SEC:-5}"
RESTART_MAX="${ORCH_CLOUD_DEV_WORKER_RESTART_MAX:-60}"
STABLE_SEC="${ORCH_CLOUD_DEV_WORKER_STABLE_SEC:-30}"
START_WAIT="${ORCH_CLOUD_DEV_WORKER_START_WAIT:-15}"
STOP_WAIT="${ORCH_CLOUD_DEV_WORKER_STOP_WAIT:-60}"
POLL_SEC="${ORCH_CLOUD_DEV_WORKER_POLL_SEC:-0.5}"

export PATH="${HOME}/.local/bin${PATH:+:${PATH}}:/usr/local/bin:/usr/bin:/bin:/usr/sbin"

say() { printf '%s cloud-dev-worker-service: %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$*"; }

is_supervisor_argv() {
    local -a argv=("$@")
    local n=${#argv[@]}
    ((n >= 3)) || return 1
    [[ "${argv[n - 3]}" =~ (^|/)cloud-dev-worker-service\.sh$ &&
        "${argv[n - 2]}" == _supervise && "${argv[n - 1]}" == "$STATE" ]]
}

running_pid() {
    local pid command
    local -a argv=()
    [[ -r "$PIDFILE" ]] || return 1
    pid="$(head -n 1 "$PIDFILE" 2>/dev/null || true)"
    [[ "$pid" =~ ^[1-9][0-9]*$ ]] || return 1
    kill -0 "$pid" 2>/dev/null || return 1
    if [[ -d "$PROC" ]]; then
        [[ -r "${PROC}/${pid}/cmdline" ]] || return 1
        mapfile -d '' -t argv <"${PROC}/${pid}/cmdline" || return 1
        is_supervisor_argv "${argv[@]}" || return 1
    else
        command="$(ps -ww -p "$pid" -o command= 2>/dev/null)" || return 1
        [[ "$command" == *"cloud-dev-worker-service.sh _supervise ${STATE}" ]] || return 1
    fi
    printf '%s\n' "$pid"
}

orch_cloud_dev_worker_on_log() {
    local pid="$1" out i
    local -a argv=()
    if [[ -d "$PROC" ]]; then
        [[ -r "${PROC}/${pid}/cmdline" ]] || return 1
        mapfile -d '' -t argv <"${PROC}/${pid}/cmdline" || return 1
        out="$(readlink "${PROC}/${pid}/fd/1" 2>/dev/null)" || return 1
    else
        read -r -a argv <<<"$(ps -ww -p "$pid" -o command= 2>/dev/null)" || return 1
        command -v lsof >/dev/null 2>&1 || return 1
        out="$(lsof -a -p "$pid" -d 1 -Fn 2>/dev/null | sed -n 's/^n//p')" || return 1
    fi
    [[ "$out" == "$LOG" ]] || return 1
    for ((i = 0; i + 1 < ${#argv[@]}; i++)); do
        [[ "${argv[i]##*/}" == orch && "${argv[i + 1]}" == cloud-dev-worker ]] && return 0
    done
    return 1
}

owns_pidfile() {
    [[ "$(head -n 1 "$PIDFILE" 2>/dev/null || true)" == "$$" ]]
}

check_env() {
    python3 -I "$QA_ENV" --optional-env "$POLL_ENV" check
}

retired() {
    [[ -e "${CONFIG}/orch-retired" ]]
}

refuse_if_retired() {
    local retired="${CONFIG}/orch-retired"
    retired || return 0
    echo "cloud-dev-worker-service: refusing to $1 on a host retired as the orch host (${retired}: $(head -n 1 "$retired" 2>/dev/null || true))" >&2
    exit 79
}

use_state() {
    if [[ "${1:-}" == create ]]; then
        mkdir -p "$STATE" || return
    fi
    if [[ -d "$STATE" ]]; then
        STATE="$(cd "$STATE" && pwd -P)" || return
    fi
    PIDFILE="${STATE}/cloud-dev-worker.pid"
    LOG="${STATE}/cloud-dev-worker.log"
    STOPPED="${STATE}/cloud-dev-worker.stopped"
    SERVICE_LOCK="${STATE}/cloud-dev-worker-service.lock"
    CHILD_PIDFILE="${STATE}/cloud-dev-worker-child.pid"
}

service_lock() {
    exec 9>>"$SERVICE_LOCK"
    if command -v flock >/dev/null 2>&1; then
        flock 9
    elif command -v perl >/dev/null 2>&1; then
        LC_ALL=C perl -MFcntl=:flock -e 'open(my $fh, ">&=", 9) or die "$!\n"; flock($fh, LOCK_EX) or die "$!\n"'
    fi
}

should_run() {
    [[ -z "$stopping" && ! -e "$STOPPED" ]] && owns_pidfile
}

run_while_wanted() {
    local pid="$1"
    (
        nap=""
        trap 'kill -TERM ${nap} 2>/dev/null; exit 0' TERM
        while kill -0 "$$" 2>/dev/null && kill -0 "$pid" 2>/dev/null && should_run; do
            sleep "$POLL_SEC" &
            nap=$!
            wait "$nap" || true
        done
        kill -0 "$$" 2>/dev/null || exit 0
        kill -TERM "$pid" 2>/dev/null || true
    ) &
    pause=$!
    status=0
    wait "$pid" || status=$?
    while kill -0 "$pid" 2>/dev/null; do
        should_run || kill -TERM "$pid" 2>/dev/null || true
        status=0
        wait "$pid" || status=$?
    done
    kill -TERM "$pause" 2>/dev/null || true
    wait "$pause" || true
    pause=""
}

supervise() {
    local worker="" pause="" stable="" status delay="$RESTART_SEC"
    stopping=""
    # The launcher's service lock arrives on fd 9; the launcher holds it until
    # this pidfile appears. Closing it with `9>&-` on the launch instead leaks
    # bash 3.2's saved copy of fd 9 here, and every later command then blocks.
    exec 9>&-
    trap 'stopping=1; kill -TERM ${worker} ${pause} ${stable} 2>/dev/null || true' TERM INT HUP
    mkdir -p "$STATE"
    printf '%s\n' "$$" >"${PIDFILE}.$$"
    mv -f "${PIDFILE}.$$" "$PIDFILE"
    export ORCH_DB="${ORCH_DB:-${STATE}/orch.db}"
    export PYTHONUNBUFFERED=1
    while should_run; do
        if retired; then
            say "this host is retired as the orch host (${CONFIG}/orch-retired); exiting"
            break
        fi
        say "starting orch cloud-dev-worker"
        python3 -I "$QA_ENV" --optional-env "$POLL_ENV" exec -- "${HOME}/.local/bin/orch" cloud-dev-worker &
        worker=$!
        sleep "$STABLE_SEC" &
        stable=$!
        printf '%s\n' "$worker" >"${CHILD_PIDFILE}.$$"
        mv -f "${CHILD_PIDFILE}.$$" "$CHILD_PIDFILE"
        run_while_wanted "$worker"
        if kill -0 "$stable" 2>/dev/null; then
            kill -TERM "$stable" 2>/dev/null || true
            wait "$stable" || true
        else
            delay="$RESTART_SEC"
        fi
        stable=""
        if [[ "$(head -n 1 "$CHILD_PIDFILE" 2>/dev/null || true)" == "$worker" ]]; then
            rm -f "$CHILD_PIDFILE"
        fi
        worker=""
        should_run || break
        say "orch cloud-dev-worker exited ${status}; restarting in ${delay}s"
        sleep "$delay" &
        run_while_wanted $!
        delay="$(awk -v delay="$delay" -v max="$RESTART_MAX" 'BEGIN { delay *= 2; print (delay < max ? delay : max) }')"
    done
    if [[ -z "$stopping" && ! -e "$STOPPED" ]] && ! owns_pidfile; then
        say "${PIDFILE} no longer names this supervisor (pid $$); exiting"
    fi
    say "supervisor stopped"
    if owns_pidfile; then
        rm -f "$PIDFILE"
    fi
}

start() {
    check_env || return
    rm -f "$STOPPED"
    launch
}

launch() {
    local pid child group i
    if pid="$(running_pid)"; then
        echo "cloud dev worker supervisor already running (pid ${pid})"
        return 0
    fi
    if [[ -e "$STOPPED" ]]; then
        echo "cloud dev worker supervisor held stopped by ${STOPPED}"
        return 0
    fi
    factory_detach "$CONTAIN" cloud-dev-worker bash "$SELF" _supervise "$STATE" >>"$LOG" 2>&1 </dev/null
    child=$!
    group="$child"
    [[ "$(ps -o pgid= -p "$child" 2>/dev/null | tr -d ' ')" == "$child" ]] && group="-$child"
    trap 'stop_launch "$child" "$group"; exit 1' INT TERM HUP
    for ((i = 0; i < START_WAIT * 10; i++)); do
        if pid="$(running_pid)"; then
            trap - INT TERM HUP
            echo "started cloud dev worker supervisor (pid ${pid})"
            return 0
        fi
        if ! kill -0 "$child" 2>/dev/null; then
            stop_launch "$child" "$group"
            echo "cloud dev worker supervisor exited at startup; see ${LOG}" >&2
            return 1
        fi
        sleep 0.1
    done
    echo "cloud dev worker supervisor did not write ${PIDFILE} within ${START_WAIT}s; stopping it; see ${LOG}" >&2
    stop_launch "$child" "$group"
    return 1
}

stop_launch() {
    local target="$2" i
    kill -TERM -- "$target" 2>/dev/null || true
    for ((i = 0; i < STOP_WAIT * 10; i++)); do
        kill -0 -- "$target" 2>/dev/null || break
        sleep 0.1
    done
    kill -KILL -- "$target" 2>/dev/null || true
    wait "$1" 2>/dev/null || true
    trap - INT TERM HUP
}

stop() {
    local pid i
    : >"$STOPPED"
    if ! pid="$(running_pid)"; then
        echo "cloud dev worker supervisor is not running"
        stop_orphans
        return
    fi
    # $STOPPED makes the supervisor send its worker one SIGTERM. Signalling the supervisor
    # sends two, which can deadlock a worker started before #7702.
    for ((i = 0; i < STOP_WAIT * 10; i++)); do
        if ! kill -0 "$pid" 2>/dev/null; then
            echo "stopped cloud dev worker supervisor (pid ${pid})"
            stop_orphans
            return
        fi
        sleep 0.1
    done
    echo "cloud dev worker supervisor (pid ${pid}) did not exit within ${STOP_WAIT}s" >&2
    return 1
}

stop_orphans() {
    local pid fd candidates="" orphans="" left i
    candidates="$(head -n 1 "$CHILD_PIDFILE" 2>/dev/null || true)"
    if [[ -d "$PROC" ]]; then
        while IFS= read -r fd; do
            pid="${fd#"$PROC"/}"
            pid="${pid%%/*}"
            if [[ -O "${PROC}/${pid}" ]]; then
                candidates="${candidates} ${pid}"
            fi
        done < <(find "$PROC"/[0-9]*/fd -maxdepth 1 -lname '*.cloud-dev-worker.lock' 2>/dev/null || true)
    fi
    for pid in $candidates; do
        [[ "$pid" =~ ^[1-9][0-9]*$ && "$pid" != "$$" ]] || continue
        case " ${orphans} " in *" ${pid} "*) continue ;; esac
        orch_cloud_dev_worker_on_log "$pid" || continue
        kill -TERM "$pid" 2>/dev/null || true
        orphans="${orphans} ${pid}"
    done
    i=0
    while :; do
        left=""
        for pid in $orphans; do
            kill -0 "$pid" 2>/dev/null && left="${left} ${pid}"
        done
        [[ -n "$left" ]] && ((i++ < STOP_WAIT * 10)) || break
        sleep 0.1
    done
    for pid in $orphans; do
        case " ${left} " in
            *" ${pid} "*) echo "orphaned orch cloud-dev-worker (pid ${pid}) did not exit within ${STOP_WAIT}s" >&2 ;;
            *) echo "stopped orphaned orch cloud-dev-worker (pid ${pid})" ;;
        esac
    done
    [[ -z "$left" ]] || return 1
    rm -f "$CHILD_PIDFILE"
}

restart() {
    local held="" status=0
    [[ -e "$STOPPED" ]] && held=1
    if [[ -n "$held" && "$RESTART_MODE" == --unless-held ]]; then
        echo "cloud dev worker supervisor held stopped by ${STOPPED}"
        return 3
    fi
    check_env || return
    stop && start && return 0 || status=$?
    [[ -n "$held" ]] || rm -f "$STOPPED"
    return "$status"
}

ensure() {
    [[ -e "$STOPPED" ]] && return 0
    running_pid >/dev/null && return 0
    check_env || return
    launch
}

status() {
    local pid
    if pid="$(running_pid)"; then
        echo "running (pid ${pid})"
        return 0
    fi
    if [[ -e "$STOPPED" ]]; then
        echo "stopped (held by ${STOPPED})"
    else
        echo "not running"
    fi
    return 3
}

plain_path() {
    [[ "$1" =~ ^/[A-Za-z0-9/._-]+$ ]] || {
        echo "cloud-dev-worker-service: refusing to write ${1} into a crontab" >&2
        return 1
    }
}

crontab_without_marker() {
    local current errors status=0
    errors="$(mktemp "${TMPDIR:-/tmp}/cloud-dev-worker-service.XXXXXX")" || return 1
    current="$("$CRONTAB" -l 2>"$errors")" || status=$?
    if ((status != 0)); then
        if grep -q "no crontab for" "$errors"; then
            current=""
        else
            echo "cloud-dev-worker-service: cannot read the crontab (${CRONTAB} -l exited ${status}); changed nothing:" >&2
            cat "$errors" >&2
            rm -f "$errors"
            return 1
        fi
    fi
    rm -f "$errors"
    [[ -n "$current" ]] || return 0
    grep -v -- " ${MARKER}\$" <<<"$current" || true
}

have_crontab() {
    command -v "$CRONTAB" >/dev/null 2>&1
}

install_autostart() {
    local kept="" log="${DEFAULT_STATE}/cloud-dev-worker-service.log"
    local job="${SELF} ensure >>${log} 2>&1 ${MARKER}"
    if have_crontab; then
        plain_path "$SELF"
        plain_path "$log"
        kept="$(crontab_without_marker)" || exit 1
        mkdir -p "$DEFAULT_STATE"
    fi
    mkdir -p "$CONFIG"
    : >"$AUTOSTART"
    echo "cloud dev worker autostart on (${AUTOSTART})"
    if ! have_crontab; then
        echo "crontab not found; nothing starts the cloud dev worker until you run '${SELF} start'"
        return 0
    fi
    {
        [[ -z "$kept" ]] || printf '%s\n' "$kept"
        printf '@reboot %s\n' "$job"
        printf '*/5 * * * * %s\n' "$job"
    } | "$CRONTAB" -
    echo "installed crontab @reboot and 5-minute lines that run '${SELF} ensure'"
}

remove_autostart() {
    local kept=""
    if have_crontab; then
        kept="$(crontab_without_marker)" || exit 1
    fi
    rm -f "$AUTOSTART"
    echo "cloud dev worker autostart off"
    if have_crontab; then
        if [[ -n "$kept" ]]; then
            printf '%s\n' "$kept" | "$CRONTAB" -
        else
            "$CRONTAB" - </dev/null
        fi
        echo "removed crontab lines tagged ${MARKER}"
    fi
}

case "$COMMAND" in
    _supervise) factory_host_pidns_or_refuse _supervise && refuse_if_retired _supervise && use_state && supervise ;;
    start) factory_host_pidns_or_refuse start && refuse_if_retired start && use_state create && service_lock && refuse_if_retired start && start ;;
    stop) factory_host_pidns_or_refuse stop && use_state create && service_lock && stop ;;
    restart) factory_host_pidns_or_refuse restart && refuse_if_retired restart && use_state create && service_lock && refuse_if_retired restart && restart ;;
    ensure) factory_host_pidns_or_refuse ensure && refuse_if_retired ensure && use_state create && service_lock && refuse_if_retired ensure && ensure ;;
    status) use_state && status ;;
    install-autostart) install_autostart ;;
    remove-autostart) remove_autostart ;;
    *) usage ;;
esac
