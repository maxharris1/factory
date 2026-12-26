#!/usr/bin/env bash
# Cut 8090 over to factory-dashboard-http.py, check it is live, restart it.
#
#   dashboard-http-service.sh install   copy the app and unit, write the
#                                       BindPaths drop-in, move 8090 from
#                                       factory-dashboard.service, if it is
#                                       installed, to the HTTP unit; revert if
#                                       it does not go live
#   dashboard-http-service.sh status    is factory-dashboard-http.py the live
#                                       8090 server
#   dashboard-http-service.sh verify    check liveness, installed release and
#                                       running process without changing them
#   dashboard-http-service.sh restart   restart the HTTP unit and wait for
#                                       status; never a cutover
#   dashboard-http-service.sh rollback  move 8090 back to
#                                       factory-dashboard.service and check
#                                       python3 -m http.server answers
#   dashboard-http-service.sh refresh-preview <sha256>
#                                       say whether replacing the live
#                                       handler with the approved build is
#                                       possible; never changes anything
#   dashboard-http-service.sh refresh <sha256>
#                                       replace only the live handler, restart
#                                       HTTP and verify, restoring on failure
#
# Exit codes: 0 live, or for rollback the static server answers; 1 cutover
# failed and reverted, a systemctl call failed, or rollback refused; 3 not
# live, or for rollback the units switched but the static server is not
# confirmed; 78 the env file is incomplete; 2 usage. verify returns 0 for a
# current or pinned release, 3 if not live, 4 for drift and 5 if unknown.
# refresh-preview returns 0 when the last line is "would refresh" or "no-op"
# and 3 with "refused:" and "next:" lines otherwise. The approved build is
# DASHBOARD_RELEASE_APP, else the app beside this script, and must have the
# given sha256. DASHBOARD_LIB_DIR must not end in a symlink, and the unit's
# ExecStart and main process must each run the app in it as the script with
# the unit's interpreter, named by an absolute path to the same file, and only
# value-less options (-I, -B, ...) and no other arguments. That interpreter
# must compile the approved build, print its sha256 and exit 0, which only
# Python running the probe does; its warnings go to stderr, not the
# comparison. A release pin must be the approved build. The preview only
# reads files, asks systemctl is-active, is-enabled and show, compiles the
# approved build with the unit's interpreter (-I -S -B, so no site hooks or
# bytecode) without running it, and sends anonymous GETs to the live address:
# / for the Server header and one QA run detail path, whose status it only
# reports. It says "no-op" only when verify reports the approved build current
# and the app did not change meanwhile.
# refresh returns 0 for a verified update or no-op, 3 for refusal before
# writing (including a held lock on DASHBOARD_LIB_DIR), 1 for failure before
# replacement or after successful recovery, and 6 if recovery failed. To
# reinstall an approved previous build, set DASHBOARD_RELEASE_APP to the saved
# .previous file and supply its sha256. Recovery rotates .previous only after
# verification and does not require the QA detail route, which older handlers
# may lack.
#
# Live means factory-dashboard-http.service is active, factory-dashboard.service
# is not, and the tailnet address answers with Server: factory-dashboard.
# The env file is parsed as systemd 255 parses an EnvironmentFile. Only
# TAILNET_IP, DASHBOARD_PORT, the path keys and DASHBOARD_GITHUB_CLIENT_ID
# are used. Only the address and the paths (in the drop-in) leave it.
# install refuses (exit 78)
# before changing anything if a required key is missing, a path is unsafe,
# DASHBOARD_SESSION_STORE is not a directory of mode 0700 owned by
# factory-dash, only one of DASHBOARD_DB_PATH and DASHBOARD_FACTORY_DIR is
# set, DASHBOARD_QA_EVIDENCE_DIR is set without both of those, a direct
# mode file, checkout or directory is missing, or that evidence directory
# is a symlink, not a directory, missing group read or group execute,
# world-writable, or a group other than cursor-bot or factory-dash. It also
# refuses DASHBOARD_REPLAY_ROOT set without both direct mode keys, or a replay
# root that is missing, has a symlink or non-directory component, is not
# readable and searchable by factory-dash at every level, is group- or
# world-writable, overlaps DASHBOARD_DIR, or is a home directory or above one.
# It adds a missing factory-dash before checking that owner.
# DASHBOARD_STEER_SPOOL must name an existing directory with no world access.
# install binds it read-write and exits 78 for a symlink, unsafe path or mode.
# restart refuses (exit 3) unless the HTTP unit is enabled and
# factory-dashboard.service is inactive or failed.
# Overrides: DASHBOARD_SYSTEMCTL, DASHBOARD_ENV_FILE, DASHBOARD_PROBE_ADDR,
# DASHBOARD_START_WAIT (seconds, default 15), DASHBOARD_UNIT_DIR,
# DASHBOARD_LIB_DIR.
set -euo pipefail

HTTP_UNIT=factory-dashboard-http.service
STATIC_UNIT=factory-dashboard.service
SYSTEMCTL="${DASHBOARD_SYSTEMCTL:-systemctl}"
ENV_FILE="${DASHBOARD_ENV_FILE:-/etc/factory-dashboard/http.env}"
START_WAIT="${DASHBOARD_START_WAIT:-15}"
UNIT_DIR="${DASHBOARD_UNIT_DIR:-/etc/systemd/system}"
LIB_DIR="${DASHBOARD_LIB_DIR:-/usr/local/lib/factory-dashboard}"
SOURCE_DIR="$(dirname "$0")"
APP=factory-dashboard-http.py

say() { printf '%s dashboard-http-service: %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$*"; }

unit_state() {
    local state
    state="$("$SYSTEMCTL" is-active "$1" 2>/dev/null || true)"
    printf '%s\n' "${state:-unknown}"
}

# A port of parse_env_file_internal and load_env_file_push from systemd 255
# src/basic/env-file.c, so the value is the one the unit really gets.
env_value() {
    python3 -I -c '
import sys

NEWLINE, WHITESPACE, SHELL_NEED_ESCAPE = "\n\r", " \t\n\r", "\"\\`$"
VALUE_STATES = {"PRE_VALUE", "VALUE", "VALUE_ESCAPE", "SINGLE_QUOTE_VALUE",
                "DOUBLE_QUOTE_VALUE", "DOUBLE_QUOTE_VALUE_ESCAPE"}


def utf8(raw):
    text = raw.encode("latin-1").decode("utf-8")
    if any(0xFDD0 <= ord(c) <= 0xFDEF or ord(c) & 0xFFFE == 0xFFFE for c in text):
        raise ValueError("noncharacter")
    return text


def parse(data):
    env = {}
    state, key, value, key_ws, value_ws = "PRE_KEY", "", "", None, None

    def push(chomp):
        k = key if key_ws is None else key[:key_ws]
        v = value if not chomp or value_ws is None else value[:value_ws]
        env[utf8(k)] = utf8(v)

    if b"\0" in data:
        raise ValueError("NUL byte")
    for c in data.decode("latin-1"):
        if state == "PRE_KEY":
            if c in "#;":
                state = "COMMENT"
            elif c not in WHITESPACE:
                state, key, key_ws = "KEY", c, None
        elif state == "KEY":
            if c in NEWLINE:
                state, key = "PRE_KEY", ""
            elif c == "=":
                state, value, value_ws = "PRE_VALUE", "", None
            else:
                if c not in WHITESPACE:
                    key_ws = None
                elif key_ws is None:
                    key_ws = len(key)
                key += c
        elif state == "PRE_VALUE":
            if c in NEWLINE:
                push(False)
                state = "PRE_KEY"
            elif c == "\x27":
                state = "SINGLE_QUOTE_VALUE"
            elif c == "\"":
                state = "DOUBLE_QUOTE_VALUE"
            elif c == "\\":
                state = "VALUE_ESCAPE"
            elif c not in WHITESPACE:
                state, value = "VALUE", value + c
        elif state == "VALUE":
            if c in NEWLINE:
                push(True)
                state = "PRE_KEY"
            elif c == "\\":
                state, value_ws = "VALUE_ESCAPE", None
            else:
                if c not in WHITESPACE:
                    value_ws = None
                elif value_ws is None:
                    value_ws = len(value)
                value += c
        elif state == "VALUE_ESCAPE":
            state = "VALUE"
            if c not in NEWLINE:
                value += c
        elif state == "SINGLE_QUOTE_VALUE":
            if c == "\x27":
                state = "PRE_VALUE"
            else:
                value += c
        elif state == "DOUBLE_QUOTE_VALUE":
            if c == "\"":
                state = "PRE_VALUE"
            elif c == "\\":
                state = "DOUBLE_QUOTE_VALUE_ESCAPE"
            else:
                value += c
        elif state == "DOUBLE_QUOTE_VALUE_ESCAPE":
            state = "DOUBLE_QUOTE_VALUE"
            if c in SHELL_NEED_ESCAPE:
                value += c
            elif c != "\n":
                value += "\\" + c
        elif state == "COMMENT":
            if c == "\\":
                state = "COMMENT_ESCAPE"
            elif c in NEWLINE:
                state = "PRE_KEY"
        elif state == "COMMENT_ESCAPE":
            state = "PRE_KEY" if c in NEWLINE else "COMMENT"
    if state in VALUE_STATES:
        push(state == "VALUE")
    return env


try:
    with open(sys.argv[1], "rb") as f:
        env = parse(f.read())
except (OSError, ValueError):
    sys.exit(1)
if env.get(sys.argv[2]):
    sys.stdout.buffer.write(f"{env[sys.argv[2]]}\n".encode())
' "$ENV_FILE" "$1" 2>/dev/null
}

env_addr() {
    local ip port
    ip="$(env_value TAILNET_IP)" && port="$(env_value DASHBOARD_PORT)" || return 1
    if [[ -n "$ip" && -n "$port" ]]; then
        printf '%s:%s\n' "$ip" "$port"
    fi
}

probe_addr() {
    if [[ -n "${DASHBOARD_PROBE_ADDR:-}" ]]; then
        printf '%s\n' "$DASHBOARD_PROBE_ADDR"
        return
    fi
    env_addr || true
}

# http.client, not urllib, so a redirect or error status still counts.
server_header() {
    python3 -I -c '
import http.client, sys
try:
    conn = http.client.HTTPConnection(sys.argv[1], timeout=3)
    conn.request("GET", "/")
    print(conn.getresponse().getheader("Server", ""))
except (OSError, http.client.HTTPException, ValueError):
    sys.exit(1)
' "$1" 2>/dev/null
}

live_reason() {
    local state addr header product
    state="$(unit_state "$HTTP_UNIT")"
    if [[ "$state" != active ]]; then
        echo "${HTTP_UNIT} is ${state}"
        return
    fi
    if [[ "$(unit_state "$STATIC_UNIT")" == active ]]; then
        echo "${STATIC_UNIT} is active"
        return
    fi
    addr="$(probe_addr)"
    if [[ -z "$addr" ]]; then
        echo "cannot read TAILNET_IP and DASHBOARD_PORT from ${ENV_FILE}; run as root or set DASHBOARD_PROBE_ADDR"
        return
    fi
    if ! header="$(server_header "$addr")"; then
        echo "nothing answers at ${addr}"
        return
    fi
    read -r product _ <<<"$header" || true
    [[ "${product:-}" == factory-dashboard ]] ||
        echo "${addr} answers Server: ${header:-(none)}, not factory-dashboard"
}

# Whether systemd has a file for the unit in any of its directories.
unit_known() {
    local enabled
    [[ ! -e "${UNIT_DIR}/$1" ]] || return 0
    enabled="$("$SYSTEMCTL" is-enabled "$1" 2>/dev/null || true)"
    [[ -n "$enabled" && "$enabled" != not-found ]]
}

wait_live() {
    local deadline=$((SECONDS + START_WAIT))
    while ((SECONDS < deadline)) && [[ -n "$(live_reason)" ]]; do
        sleep 0.5
    done
}

response_status() {
    python3 -I -c '
import http.client, sys
try:
    conn = http.client.HTTPConnection(sys.argv[1], timeout=3)
    conn.request("GET", sys.argv[2])
    print(conn.getresponse().status)
except (OSError, http.client.HTTPException, ValueError):
    sys.exit(1)
' "$1" "$2" 2>/dev/null
}

static_reason() {
    local state addr header product
    state="$(unit_state "$STATIC_UNIT")"
    if [[ "$state" != active ]]; then
        echo "${STATIC_UNIT} is ${state}"
        return
    fi
    if [[ "$(unit_state "$HTTP_UNIT")" == active ]]; then
        echo "${HTTP_UNIT} is active"
        return
    fi
    addr="$(probe_addr)"
    if [[ -z "$addr" ]]; then
        echo "cannot read TAILNET_IP and DASHBOARD_PORT from ${ENV_FILE}; run as root or set DASHBOARD_PROBE_ADDR"
        return
    fi
    if ! header="$(server_header "$addr")"; then
        echo "nothing answers at ${addr}"
        return
    fi
    read -r product _ <<<"$header" || true
    if [[ "${product%%/*}" != SimpleHTTP ]]; then
        echo "${addr} answers Server: ${header:-(none)}, not SimpleHTTP"
        return
    fi
    [[ "$(response_status "$addr" /api/session)" != 200 ]] ||
        echo "${addr} answers 200 on /api/session, so Settings is not read-only"
}

wait_static() {
    local deadline=$((SECONDS + START_WAIT))
    while ((SECONDS < deadline)) && [[ -n "$(static_reason)" ]]; do
        sleep 0.5
    done
}

status() {
    local reason
    reason="$(live_reason)"
    if [[ -n "$reason" ]]; then
        echo "not live: ${reason}"
        return 3
    fi
    echo "live: factory-dashboard-http.py serves $(probe_addr)"
}

verify() {
    local reason
    reason="$(live_reason)"
    if [[ -n "$reason" ]]; then
        echo "not live: ${reason}"
        echo "next: check systemctl status ${HTTP_UNIT} and the tailnet listener before verifying release"
        return 3
    fi
    echo "responsive: ${APP} serves $(probe_addr)"
    python3 -IB -c '
import hashlib
import os
import re
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

systemctl, unit, installed, source = sys.argv[1:]
app = Path(installed)


def verdict(code, state, detail, step=None):
    print(f"release: {state}: {detail}")
    if step:
        print(f"next: {step}")
    sys.exit(code)


def metadata(path, label):
    if not path.is_file():
        raise ValueError
    fields = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        key, sep, value = line.partition("=")
        if not sep or key not in ("sha256", label) or key in fields or not value.isprintable():
            raise ValueError
        fields[key] = value
    digest = fields.get("sha256", "")
    if not re.fullmatch("[0-9a-fA-F]{64}", digest):
        raise ValueError
    return digest.lower(), fields.get(label)


def read_pin():
    if "DASHBOARD_RELEASE_PIN_FILE" in os.environ:
        return metadata(Path(os.environ["DASHBOARD_RELEASE_PIN_FILE"]), "reason")
    path = app.with_name("release-pin")
    try:
        path.lstat()
    except FileNotFoundError:
        return None, None
    return metadata(path, "reason")


def digest(path):
    if not path.is_file():
        raise ValueError
    return hashlib.sha256(path.read_bytes()).hexdigest()


def installed_version():
    info = app.stat()
    return info.st_dev, info.st_ino, info.st_mtime_ns, info.st_ctime_ns


def process_predates(value, changed_ns):
    match = re.fullmatch(r"@?([0-9]+)(?:\.([0-9]+))?", value)
    if match:
        seconds, fraction = match.groups()
        start = int(seconds)
    else:
        utc = datetime.strptime(value, "%a %Y-%m-%d %H:%M:%S UTC").replace(tzinfo=timezone.utc)
        start, fraction = int(utc.timestamp()), None
    if start <= 0:
        raise ValueError
    if not fraction:
        return changed_ns // 10**9 > start
    return changed_ns > start * 10**9 + int(fraction[:9].ljust(9, "0"))


def check_process(changed_ns, match):
    try:
        output = subprocess.check_output(
            [systemctl, "show", "--no-pager", "--timestamp=unix", "-p", "MainPID",
             "-p", "ExecMainStartTimestamp", unit], stderr=subprocess.DEVNULL, text=True)
        fields = dict(line.split("=", 1) for line in output.splitlines())
        pid = int(fields["MainPID"])
        stale = process_predates(fields["ExecMainStartTimestamp"], changed_ns)
        if pid <= 0:
            raise ValueError
    except (OSError, subprocess.CalledProcessError, KeyError, ValueError, OverflowError):
        verdict(5, "unknown", f"{match}, but process freshness is unverified (PID or start time unavailable)",
                f"check systemctl show -p MainPID -p ExecMainStartTimestamp {unit} and rerun verify")

    proc = Path(os.environ.get("DASHBOARD_PROC_DIR") or "/proc")
    try:
        args = (proc / str(pid) / "cmdline").read_bytes().split(b"\0")
        if not any(args):
            raise ValueError
    except (OSError, ValueError):
        verdict(5, "unknown", f"{match}, but process freshness is unverified for pid {pid}",
                f"rerun verify with access to /proc/{pid}/cmdline")

    target = os.path.realpath(installed)
    step = f"inspect systemctl status {unit} and its ExecStart before approving a restart"
    if not any(arg.startswith(b"/") and os.path.realpath(os.fsdecode(arg)) == target for arg in args):
        verdict(4, "drift", f"{match}, but pid {pid} cmdline does not reference the installed app", step)
    if stale:
        verdict(4, "drift", f"{match}, but pid {pid} predates the installed app", step)
    return pid


try:
    if "DASHBOARD_RELEASE_META" in os.environ:
        trusted, _ = metadata(Path(os.environ["DASHBOARD_RELEASE_META"]), "release")
    else:
        trusted = digest(Path(source))
except (OSError, ValueError):
    trusted = None

try:
    pin, reason = read_pin()
except (OSError, ValueError):
    verdict(5, "unknown", "release pin missing, unreadable or invalid",
            "verify the pin file and its sha256 against the intended release")
if pin:
    print(f"release pin: {pin}")

try:
    version = installed_version()
    _, _, mtime_ns, ctime_ns = version
    actual = digest(app)
except (OSError, ValueError):
    verdict(5, "unknown", "installed app missing or unreadable",
            "check DASHBOARD_LIB_DIR and read access to the installed app")

expected = pin or trusted
if not expected:
    verdict(5, "unknown", "release metadata absent, unreadable or invalid",
            "run verify from a trusted checkout or set DASHBOARD_RELEASE_APP or DASHBOARD_RELEASE_META")
if actual != expected:
    if pin:
        verdict(4, "drift", f"installed app {actual[:12]} differs from pinned {pin[:12]}",
                "compare the installed script with the pinned release and confirm the intended pin")
    verdict(4, "drift", f"installed app {actual[:12]} differs from trusted release {trusted[:12]}",
            "diff the trusted and installed scripts before approving dashboard-http-service.sh install "
            "as root (restart does not copy an updated handler)")

match = "on-disk app matches " + ("pin" if pin else "trusted release")
pid = check_process(max(mtime_ns, ctime_ns), match)
try:
    if installed_version() != version:
        raise ValueError
except (OSError, ValueError):
    verdict(5, "unknown", "installed app changed during verification", "rerun verify after deployment finishes")
if pin and pin != trusted:
    note = f" (reason: {reason})" if reason else ""
    comparison = f"differs from trusted {trusted[:12]}" if trusted else "trusted release unavailable"
    verdict(0, "pinned", f"installed and running {pin[:12]}{note}, {comparison}",
            "inspect the pin and trusted diff before approving pin removal and installation")
note = " (pin matches current trusted release)" if pin else ""
verdict(0, "verified current", f"installed app and running process (pid {pid}) match trusted release {actual[:12]}{note}")
' "$SYSTEMCTL" "$HTTP_UNIT" "${LIB_DIR}/${APP}" "${DASHBOARD_RELEASE_APP:-${SOURCE_DIR}/${APP}}"
}

cutover_reason() {
    local enabled static
    enabled="$("$SYSTEMCTL" is-enabled "$HTTP_UNIT" 2>/dev/null || true)"
    if [[ "$enabled" != enabled ]]; then
        echo "it is ${enabled:-not enabled}. Starting it would stop ${STATIC_UNIT} through Conflicts= and take over 8090"
        return
    fi
    static="$(unit_state "$STATIC_UNIT")"
    [[ "$static" == inactive || "$static" == failed ]] ||
        echo "${STATIC_UNIT} is ${static}. Restarting would stop it through Conflicts= and take over 8090"
}

restart() {
    local reason
    reason="$(cutover_reason)"
    if [[ -n "$reason" ]]; then
        echo "dashboard-http-service: refusing to restart ${HTTP_UNIT}: ${reason}, which is a cutover; run dashboard-http-service.sh install with Max's go instead." >&2
        return 3
    fi
    say "restarting ${HTTP_UNIT}"
    if ! "$SYSTEMCTL" restart "$HTTP_UNIT"; then
        say "systemctl restart ${HTTP_UNIT} failed" >&2
        status || true
        return 1
    fi
    wait_live
    status
}

refuse() {
    echo "dashboard-http-service: refusing to install: $*" >&2
}

sha256_of() {
    local out
    out="$(sha256sum -- "$1" 2>/dev/null)" || return 1
    printf '%s\n' "${out%% *}"
}

preview_refuse() {
    echo "refused: $1: $2"
    echo "next: $3"
}

# The canonical path of directory $1, unless its last component is a symlink,
# "." or "..".
real_dir() {
    local dir parent
    dir="$(realpath -e -- "$1" 2>/dev/null)" && [[ -d "$dir" ]] &&
        parent="$(realpath -e -- "$(dirname -- "$1")" 2>/dev/null)" &&
        [[ "$dir" == "${parent%/}/$(basename -- "$1")" ]] && printf '%s\n' "$dir"
}

# Whether argv $3... is interpreter $2 running script $1: $2 by an absolute
# path to the same file, options that take no value, then $1 as the absolute
# last argument.
runs_handler() {
    local target="$1" interp="$2"
    (($# > 3)) && [[ "$3" == /* && "$(realpath -e -- "$3" 2>/dev/null)" == "$(realpath -e -- "$interp")" ]] ||
        return 1
    shift 3
    while (($# > 1)) && [[ "$1" =~ ^-[BEIOPSsu]+$ ]]; do
        shift
    done
    (($# == 1)) && [[ "$1" == /* && "$(realpath -m -- "$1")" == "$target" ]]
}

running_handler_pid() {
    local pid argv
    pid="$("$SYSTEMCTL" show --no-pager -p MainPID "$HTTP_UNIT" 2>/dev/null | sed -n 's/^MainPID=//p')" || pid=
    echo "${pid:-unknown}"
    [[ "$pid" =~ ^[1-9][0-9]*$ ]] &&
        mapfile -d '' -t argv <"${DASHBOARD_PROC_DIR:-/proc}/${pid}/cmdline" 2>/dev/null &&
        runs_handler "$1" "$2" "${argv[@]}"
}

QA_DETAIL_PATH=/api/qa/runs/00000000000000000000000000000000

refresh_preflight() {
    local approved="$1" source lib dest unit_file interp reason addr out code release digest installed
    local target pid pin current now same argv db client_id
    source="${DASHBOARD_RELEASE_APP:-${SOURCE_DIR}/${APP}}"
    unit_file="${UNIT_DIR}/${HTTP_UNIT}"

    if [[ -L "$source" || ! -f "$source" ]]; then
        preview_refuse "approved source" "${source} is not a regular file" \
            "set DASHBOARD_RELEASE_APP to the approved build"
        return 3
    fi
    if ! digest="$(sha256_of "$source")"; then
        preview_refuse "approved source" "cannot read ${source}" "rerun with read access to ${source}"
        return 3
    fi
    if [[ "$digest" != "$approved" ]]; then
        preview_refuse "approved source" "${source} is ${digest:0:12}, not the approved ${approved:0:12}" \
            "check out the approved build or name its sha256"
        return 3
    fi
    echo "preview: approved source ${source} is ${approved:0:12}"

    lib="$(real_dir "$LIB_DIR")" || lib=
    dest="${lib}/${APP}"
    if [[ -z "$lib" || -L "$dest" || ! -f "$dest" ]]; then
        preview_refuse destination "${LIB_DIR}/${APP} is not a regular file in a real directory" \
            "check DASHBOARD_LIB_DIR; a first deployment is dashboard-http-service.sh install"
        return 3
    fi
    if ! installed="$(sha256_of "$dest")"; then
        preview_refuse destination "cannot read ${dest}" "rerun with read access to ${dest}"
        return 3
    fi
    if ! PF_OWNER_MODE="$(stat -c '%u:%g:%04a' -- "$dest")"; then
        preview_refuse destination "cannot stat ${dest}" "check DASHBOARD_LIB_DIR"
        return 3
    fi
    echo "preview: destination ${dest} keeps owner ${PF_OWNER_MODE%:*} mode ${PF_OWNER_MODE##*:}"

    if [[ ! -w "$lib" ]]; then
        preview_refuse privileges "uid ${EUID} cannot write ${lib}" \
            "rerun as the account that owns ${lib}"
        return 3
    fi
    if [[ ! -O "$dest" ]] && ((EUID != 0)); then
        preview_refuse privileges "uid ${EUID} does not own ${dest} and is not root" \
            "rerun as the account that owns ${dest}"
        return 3
    fi
    echo "preview: privileges uid ${EUID} can replace ${dest}"

    if ! db="$(env_value DASHBOARD_DB_PATH)" || ! client_id="$(env_value DASHBOARD_GITHUB_CLIENT_ID)"; then
        preview_refuse environment "cannot read or parse ${ENV_FILE}" "check the service environment file and permissions"
        return 3
    fi
    PF_REQUIRE_DETAIL=
    if [[ -n "$db" && -n "$client_id" ]]; then
        PF_REQUIRE_DETAIL=1
    fi

    reason="$(live_reason)"
    [[ -n "$reason" ]] || reason="$(cutover_reason)"
    if [[ -n "$reason" ]]; then
        preview_refuse "active service" "${HTTP_UNIT}: ${reason}" \
            "check dashboard-http-service.sh status; a cutover is dashboard-http-service.sh install"
        return 3
    fi
    addr="$(probe_addr)"
    echo "preview: active service ${HTTP_UNIT} is enabled and serves ${addr}"

    if [[ ! -f "$unit_file" ]]; then
        preview_refuse runtime "${unit_file} does not exist" "check DASHBOARD_UNIT_DIR"
        return 3
    fi
    interp="$(sed -n 's/^ExecStart=\([^ ]*\).*/\1/p' "$unit_file" | tail -n 1)"
    if [[ "$interp" != /* || ! -f "$interp" || ! -x "$interp" ]]; then
        preview_refuse runtime "ExecStart= in ${unit_file} names ${interp:-nothing}, not an executable" \
            "check the installed unit"
        return 3
    fi
    code=0
    out="$("$interp" -I -S -B -c '
import hashlib, sys
with open(sys.argv[1], "rb") as f:
    data = f.read()
compile(data, sys.argv[1], "exec")
print("compiled", hashlib.sha256(data).hexdigest())
' "$source")" || code=$?
    if ((code != 0)) || [[ "$out" != "compiled ${approved}" ]]; then
        preview_refuse runtime "${interp} did not compile ${source}: exit ${code}${out:+, ${out##*$'\n'}}" \
            "approve a build that ${interp} can run"
        return 3
    fi
    echo "preview: runtime ${interp} compiles the approved source"

    target="$(realpath -e -- "$dest")"
    read -ra argv < <(sed -n 's/^ExecStart=//p' "$unit_file" | tail -n 1)
    if ! runs_handler "$target" "$interp" "${argv[@]}"; then
        preview_refuse destination "ExecStart= in ${unit_file} does not run ${dest} with ${interp}" \
            "check the installed unit and DASHBOARD_LIB_DIR"
        return 3
    fi
    if ! pid="$(running_handler_pid "$target" "$interp")"; then
        preview_refuse destination "${HTTP_UNIT} main pid ${pid:-unknown} does not run ${dest} with ${interp}" \
            "check systemctl status ${HTTP_UNIT} and DASHBOARD_LIB_DIR"
        return 3
    fi
    echo "preview: handler ${dest} is what ExecStart and pid ${pid} run"

    code=0
    out="$(unset DASHBOARD_RELEASE_META; DASHBOARD_RELEASE_APP="$source" verify)" || code=$?
    release="$(sed -n 's/^release: //p' <<<"$out")"
    now="$(sha256_of "$dest")" || now=
    if [[ "$now" != "$installed" ]]; then
        preview_refuse identity "${dest} changed during the preview" \
            "rerun dashboard-http-service.sh refresh-preview after deployment finishes"
        return 3
    fi
    case "${code}:${release}" in
        "0:verified current: "*" match trusted release ${approved:0:12}"*) current=1 ;;
        "4:drift: installed app ${installed:0:12} differs from trusted release ${approved:0:12}") current= ;;
        "4:drift: installed app ${installed:0:12} differs from pinned ${approved:0:12}")
            pin="$(sed -n 's/^release pin: //p' <<<"$out")"
            if [[ "$pin" != "$approved" ]]; then
                preview_refuse identity "release pin ${pin:0:12} is not the approved ${approved:0:12}" \
                    "dashboard-http-service.sh verify"
                return 3
            fi
            current=
            ;;
        "4:drift: on-disk app matches "*)
            preview_refuse identity "${release#drift: }" "dashboard-http-service.sh restart"
            return 3
            ;;
        *)
            preview_refuse identity "${release:-${out##*$'\n'}}" "dashboard-http-service.sh verify"
            return 3
            ;;
    esac
    [[ "$installed" == "$approved" ]] && same=1 || same=
    if [[ "$current" != "$same" ]]; then
        preview_refuse identity "verify saw ${release#*: } but ${dest} is ${installed:0:12}" \
            "rerun dashboard-http-service.sh refresh-preview after deployment finishes"
        return 3
    fi

    case "$(response_status "$addr" "$QA_DETAIL_PATH")" in
        401 | 403) echo "preview: qa detail: present (denied without a session)" ;;
        404) echo "preview: qa detail: route absent (older handler, direct mode off or GitHub actions off)" ;;
        *) echo "preview: qa detail: broken or unreachable" ;;
    esac
    PF_SOURCE="$source"
    PF_LIB="$lib"
    PF_DEST="$dest"
    PF_INSTALLED="$installed"
    PF_INTERP="$interp"
    PF_ADDR="$addr"
    PF_CURRENT="$current"
}

refresh_preview() {
    refresh_preflight "$1" || return
    if [[ -n "$PF_CURRENT" ]]; then
        echo "no-op: verified current ${1:0:12}"
    else
        echo "would refresh: installed ${PF_INSTALLED:0:12} -> approved ${1:0:12}"
    fi
}

handler_matches() {
    [[ -f "$1" && ! -L "$1" && "$(stat -c '%u:%g:%04a' -- "$1")" == "$PF_OWNER_MODE" &&
        "$(sha256_of "$1")" == "$2" ]]
}

stage_file() {
    local -n file="$1"
    local source="$2" expected="$3" owner="${PF_OWNER_MODE%:*}"
    file="$(mktemp "${PF_LIB}/.${APP}.$1.XXXXXX")" || return 1
    [[ -f "$source" && ! -L "$source" ]] || return 1
    cat -- "$source" >"$file" && [[ "$(sha256_of "$file")" == "$expected" ]] || return 1
    if [[ "$(stat -c '%u:%g' -- "$file")" != "$owner" ]]; then
        chown -- "$owner" "$file" || return 1
    fi
    chmod -- "${PF_OWNER_MODE##*:}" "$file" &&
        [[ "$(stat -c '%u:%g:%04a' -- "$file")" == "$PF_OWNER_MODE" ]]
}

verify_release_digest() {
    local expected="$1" out pid
    printf 'sha256=%s\n' "$expected" >"$meta" || return 1
    out="$(
        export DASHBOARD_RELEASE_META="$meta"
        if [[ "$expected" == "$PF_INSTALLED" ]]; then
            export DASHBOARD_RELEASE_PIN_FILE="$meta"
        fi
        verify
    )" || return 1
    pid="$(running_handler_pid "$PF_DEST" "$PF_INTERP")" &&
        [[ "$out" == *$'\nrelease: verified current: '*"(pid ${pid}) match trusted release ${expected:0:12}"* ]] &&
        handler_matches "$PF_DEST" "$expected"
}

restart_and_verify() {
    local expected="$1"
    step=swap
    reason="installed handler does not match ${expected:0:12} or its original permissions"
    handler_matches "$PF_DEST" "$expected" || return 1
    step=restart
    reason="$(cutover_reason)"
    [[ -z "$reason" ]] || return 1
    reason="systemctl restart ${HTTP_UNIT} failed"
    "$SYSTEMCTL" restart "$HTTP_UNIT" || return 1
    step=postcheck
    wait_live
    reason="$(live_reason)"
    [[ -z "$reason" ]] || return 1
    reason="cannot verify running handler ${expected:0:12}"
    verify_release_digest "$expected" || return 1
    if [[ "$expected" != "$PF_INSTALLED" && -n "$PF_REQUIRE_DETAIL" ]]; then
        reason="anonymous QA detail probe did not return 401 or 403"
        case "$(response_status "$PF_ADDR" "$QA_DETAIL_PATH")" in
            401 | 403) ;;
            *) return 1 ;;
        esac
    fi
}

restore_previous() {
    local disk
    echo "refresh failed at $step: $reason" >&2
    step=swap
    reason="cannot restore ${backup}"
    if stage_file restored "$backup" "$PF_INSTALLED" &&
        mv -fT -- "$restored" "$PF_DEST" &&
        restart_and_verify "$PF_INSTALLED"; then
        echo "restored previous handler ${PF_INSTALLED:0:12}; HTTP service live" >&2
        return 1
    fi
    disk="$(sha256_of "$PF_DEST")" || disk=unknown
    echo "RECOVERY FAILED at restore-${step}: ${reason}; on disk ${disk:0:12}," \
        "${HTTP_UNIT} $(unit_state "$HTTP_UNIT"); next: inspect ${backup} and systemctl status ${HTTP_UNIT}" >&2
    copy=  # Keep the reported backup if it is the staged copy.
    return 6
}

fail_before_swap() {
    local step="$1" reason="$2" matched="${3:-}"
    echo "refresh failed at ${step}: ${reason}" >&2
    if [[ "$matched" != no ]] && { [[ "$matched" == yes ]] || handler_matches "$PF_DEST" "$PF_INSTALLED"; }; then
        echo "previous handler ${PF_INSTALLED:0:12} unchanged; ${HTTP_UNIT} not restarted" >&2
    else
        echo "refresh skipped replacement; ${HTTP_UNIT} not restarted" >&2
    fi
}

refresh() (
    local approved="$1" previous backup staged= copy= restored= meta= step reason lock= lock_dir
    if lock_dir="$(real_dir "$LIB_DIR")" && { exec {lock}<"$lock_dir"; } 2>/dev/null; then
        if ! flock -n "$lock"; then
            preview_refuse lock "another refresh is running on ${lock_dir}" \
                "wait for it to finish, then rerun refresh"
            return 3
        fi
    fi
    refresh_preflight "$approved" || return
    if [[ -z "$lock" ]]; then
        preview_refuse lock "cannot lock ${PF_LIB}" "check read access to ${PF_LIB} and rerun refresh"
        return 3
    fi
    if [[ -n "$PF_CURRENT" ]]; then
        echo "no-op: verified current ${approved:0:12}"
        return 0
    fi
    if [[ ! "$START_WAIT" =~ ^(0|[1-9][0-9]*)$ ]]; then
        preview_refuse restart "invalid DASHBOARD_START_WAIT" "use a whole number of seconds"
        return 3
    fi
    previous="${PF_DEST}.previous"
    if [[ -L "$previous" || ( -e "$previous" && ! -f "$previous" ) ]]; then
        preview_refuse backup "${previous} is not a regular file" "check the previous handler path"
        return 3
    fi

    trap 'rm -f -- "$staged" "$copy" "$restored" "$meta"' EXIT
    if ! stage_file staged "$PF_SOURCE" "$approved" ||
        ! meta="$(mktemp "${TMPDIR:-/tmp}/dashboard-release.XXXXXX")"; then
        fail_before_swap stage "cannot prepare approved handler"
        return 1
    fi
    if ! stage_file copy "$PF_DEST" "$PF_INSTALLED"; then
        fail_before_swap backup "cannot copy ${PF_DEST}"
        return 1
    fi
    backup="$previous"
    if [[ "$PF_SOURCE" -ef "$previous" ]]; then
        backup="$copy"
        PF_REQUIRE_DETAIL=
    elif ! mv -fT -- "$copy" "$backup" || ! handler_matches "$backup" "$PF_INSTALLED"; then
        fail_before_swap backup "cannot save ${backup}"
        return 1
    fi
    if ! handler_matches "$PF_DEST" "$PF_INSTALLED"; then
        fail_before_swap swap "${PF_DEST} changed during staging" no
        return 1
    fi
    if ! mv -fT -- "$staged" "$PF_DEST"; then
        step=swap
        reason="cannot replace ${PF_DEST}"
        if handler_matches "$PF_DEST" "$PF_INSTALLED"; then
            fail_before_swap "$step" "$reason" yes
            return 1
        fi
    elif restart_and_verify "$approved"; then
        if [[ "$backup" == "$previous" ]] || mv -fT -- "$backup" "$previous"; then
            echo "refreshed: ${PF_INSTALLED:0:12} -> ${approved:0:12}; previous saved at ${previous}; verified current"
            return 0
        fi
        step=backup
        reason="cannot save ${previous}"
    fi
    restore_previous
)

placeholder() {
    case "$1" in
        TAILNET_IP) echo '<tailscale ip -4>' ;;
        DASHBOARD_DIR) echo '<pushed dashboard directory>' ;;
        DASHBOARD_PORT) echo 8090 ;;
    esac
}

# Systemd reads ':' in a Bind*Paths= value as src:dst and '%' as a specifier,
# and a newline would start a new unit line. LC_ALL=C so [A-Za-z] matches only
# ASCII letters.
safe_path() {
    local LC_ALL=C
    [[ "$1" =~ ^(/[A-Za-z0-9._@+-]+)+$ && "$1/" != */./* && "$1/" != */../* ]]
}

session_store_problem() {
    python3 -I -c '
import os, stat, sys
try:
    info = os.lstat(sys.argv[1])
except FileNotFoundError:
    sys.exit("does not exist")
except OSError:
    sys.exit("cannot be checked; run as root")
if stat.S_ISLNK(info.st_mode):
    sys.exit("is a symlink")
if not stat.S_ISDIR(info.st_mode):
    sys.exit("is not a directory")
if stat.S_IMODE(info.st_mode) != 0o700:
    sys.exit(f"has mode {stat.S_IMODE(info.st_mode):04o}, not 0700")
if sys.argv[2] and info.st_uid != int(sys.argv[2]):
    sys.exit("is not owned by factory-dash")
' "$1" "$2" 2>&1
}

qa_evidence_dir_problem() {
    python3 -I -c '
import os, stat, sys
try:
    info = os.lstat(sys.argv[1])
except FileNotFoundError:
    sys.exit("does not exist")
except OSError:
    sys.exit("cannot be checked; run as root")
if stat.S_ISLNK(info.st_mode):
    sys.exit("is a symlink")
if not stat.S_ISDIR(info.st_mode):
    sys.exit("is not a directory")
mode = stat.S_IMODE(info.st_mode)
if not (mode & stat.S_IRGRP) or not (mode & stat.S_IXGRP):
    sys.exit(f"has mode {mode:04o}, which lacks group read or group execute")
if mode & stat.S_IWOTH:
    sys.exit(f"has mode {mode:04o}, which is world-writable")
gids = [int(text) for text in (sys.argv[3], sys.argv[5]) if text.isdigit()]
if info.st_gid not in gids:
    sys.exit(f"is not group {sys.argv[2]} or {sys.argv[4]}")
' "$1" "$2" "$3" "$4" "$5" 2>&1
}

replay_root_problem() {
    python3 -I -c '
import os, stat, sys
root, dashboard, home, gid = sys.argv[1:]
prefix = "/"
for part in [""] + root.split("/")[1:]:
    prefix = os.path.join(prefix, part)
    try:
        info = os.lstat(prefix)
    except FileNotFoundError:
        sys.exit("does not exist")
    except OSError:
        sys.exit("cannot be checked; run as root")
    if stat.S_ISLNK(info.st_mode):
        sys.exit("has a symlink component")
    if not stat.S_ISDIR(info.st_mode):
        sys.exit("is not a directory")
    granted = info.st_mode >> 3 if gid.isdigit() and info.st_gid == int(gid) else info.st_mode
    if granted & 0o5 != 0o5:
        sys.exit("is not readable and searchable by factory-dash at every level")
if info.st_mode & 0o022:
    sys.exit("is group- or world-writable")
dashboard = os.path.realpath(dashboard)
if os.path.commonpath([root, dashboard]) in (root, dashboard):
    sys.exit("overlaps DASHBOARD_DIR")
for path in ("/home", "/root", "/run/user", home):
    if path and os.path.commonpath([root, os.path.realpath(path)]) == root:
        sys.exit("is a home directory or above one")
' "$1" "$2" "$3" "$4" 2>&1
}

paths_conf() {
    local key value bind problem missing=()
    if [[ ! -e "$ENV_FILE" ]]; then
        refuse "${ENV_FILE} does not exist. Create it (owner root, group factory-dash, mode 0640) with:"
        for key in TAILNET_IP DASHBOARD_DIR DASHBOARD_PORT; do
            echo "  ${key}=$(placeholder "$key")" >&2
        done
        return 78
    fi
    if [[ ! -r "$ENV_FILE" ]]; then
        refuse "cannot read ${ENV_FILE}; run as root"
        return 78
    fi
    for key in TAILNET_IP DASHBOARD_DIR DASHBOARD_PORT; do
        if ! value="$(env_value "$key")"; then
            refuse "cannot parse ${ENV_FILE} as a systemd EnvironmentFile"
            return 78
        fi
        [[ -n "$value" ]] || missing+=("$key")
    done
    if ((${#missing[@]})); then
        refuse "${ENV_FILE} lacks these lines:"
        for key in "${missing[@]}"; do
            echo "  ${key}=$(placeholder "$key")" >&2
        done
        return 78
    fi
    echo "[Service]"
    for key in DASHBOARD_DIR DASHBOARD_SETTINGS_SPOOL DASHBOARD_SIGNIN_RELAY DASHBOARD_ACTIONS_AUDIT DASHBOARD_SESSION_STORE DASHBOARD_STEER_SPOOL; do
        value="$(env_value "$key")"
        [[ -n "$value" ]] || continue
        bind="$value"
        [[ "$key" != DASHBOARD_ACTIONS_AUDIT ]] || bind="$(dirname "$value")"
        if ! safe_path "$value" || ! safe_path "$bind"; then
            refuse "${key} in ${ENV_FILE} must be an absolute path below / of only letters, digits and . _ @ + - with no . or .. part"
            return 78
        fi
        case "$key" in
            DASHBOARD_DIR)
                if [[ ! -d "$value" ]]; then
                    refuse "${key} in ${ENV_FILE} is not a directory"
                    return 78
                fi
                echo "BindReadOnlyPaths=${bind}"
                ;;
            DASHBOARD_STEER_SPOOL)
                if [[ "$(LC_ALL=C stat -c '%F:%a' -- "$value" 2>/dev/null)" != directory:*0 ]]; then
                    refuse "${key} in ${ENV_FILE} must be an existing non-symlink directory with no world access"
                    return 78
                fi
                echo "BindPaths=${bind}"
                ;;
            DASHBOARD_SESSION_STORE)
                problem="$(session_store_problem "$value" "$(getent passwd factory-dash | cut -d: -f3 || true)")"
                if [[ -n "$problem" ]]; then
                    refuse "${key} in ${ENV_FILE} ${problem}. Create it as a directory owned by factory-dash with mode 0700"
                    return 78
                fi
                echo "BindPaths=${bind}"
                ;;
            *) echo "BindPaths=${bind}" ;;
        esac
    done
    direct_binds
}

direct_binds() {
    local db factory key value bind problem
    local -a bound=("$(env_value DASHBOARD_DIR)")
    db="$(env_value DASHBOARD_DB_PATH)"
    factory="$(env_value DASHBOARD_FACTORY_DIR)"
    if [[ ( -z "$db" || -z "$factory" ) && ( -n "$db" || -n "$factory" ) ]]; then
        refuse "DASHBOARD_DB_PATH and DASHBOARD_FACTORY_DIR in ${ENV_FILE} go together: set both or neither"
        return 78
    fi
    if [[ -z "$db" && -z "$factory" ]]; then
        for key in DASHBOARD_QA_EVIDENCE_DIR DASHBOARD_REPLAY_ROOT; do
            if [[ -n "$(env_value "$key")" ]]; then
                refuse "${key} in ${ENV_FILE} requires DASHBOARD_DB_PATH and DASHBOARD_FACTORY_DIR"
                return 78
            fi
        done
        return 0
    fi
    for key in DASHBOARD_DB_PATH DASHBOARD_FACTORY_DIR ORCH_POLL_LOG ORCH_STATE_DIR DASHBOARD_QA_EVIDENCE_DIR DASHBOARD_REPLAY_ROOT; do
        value="$(env_value "$key")"
        [[ -n "$value" ]] || continue
        bind="$value"
        case "$key" in DASHBOARD_DB_PATH | ORCH_POLL_LOG) bind="$(dirname "$value")" ;; esac
        if ! safe_path "$value" || ! safe_path "$bind"; then
            refuse "${key} in ${ENV_FILE} must be an absolute path below / of only letters, digits and . _ @ + - with no . or .. part"
            return 78
        fi
        problem=""
        case "$key" in
            DASHBOARD_DB_PATH) [[ -f "$value" ]] || problem="is not a file" ;;
            DASHBOARD_FACTORY_DIR) [[ -f "${value}/lib/dashboard_direct.py" ]] || problem="is not a factory checkout with lib/dashboard_direct.py" ;;
            ORCH_POLL_LOG) [[ -d "$bind" ]] || problem="is not in an existing directory" ;;
            ORCH_STATE_DIR) [[ -d "$value" ]] || problem="is not a directory" ;;
            DASHBOARD_QA_EVIDENCE_DIR)
                problem="$(qa_evidence_dir_problem "$value" \
                    cursor-bot "$(getent group cursor-bot | cut -d: -f3 || true)" \
                    factory-dash "$(getent group factory-dash | cut -d: -f3 || true)")"
                ;;
            DASHBOARD_REPLAY_ROOT)
                problem="$(replay_root_problem "$value" "$(env_value DASHBOARD_DIR)" \
                    "$(getent passwd factory-dash | cut -d: -f6 || true)" \
                    "$(getent group factory-dash | cut -d: -f3 || true)")"
                ;;
        esac
        if [[ -n "$problem" ]]; then
            refuse "${key} in ${ENV_FILE} ${problem}"
            return 78
        fi
        [[ " ${bound[*]} " != *" ${bind} "* ]] || continue
        bound+=("$bind")
        echo "BindReadOnlyPaths=${bind}"
    done
}

install_service() {
    local conf dashboard_dir signin_relay drop_in tmp reason static=
    conf="$(paths_conf)" || return
    dashboard_dir="$(env_value DASHBOARD_DIR)"
    signin_relay="$(env_value DASHBOARD_SIGNIN_RELAY)"

    if [[ -z "$(getent passwd factory-dash || true)" ]]; then
        say "adding system user factory-dash"
        useradd --system --no-create-home --shell /usr/sbin/nologin factory-dash
        conf="$(paths_conf)" || return
    fi
    chmod g+rx "$dashboard_dir"
    if [[ -n "$signin_relay" && -d "$signin_relay" ]]; then
        chmod g+s "$signin_relay"
    fi

    drop_in="${UNIT_DIR}/${HTTP_UNIT}.d"
    mkdir -p "$LIB_DIR" "$drop_in"
    install -m 0644 "${SOURCE_DIR}/${APP}" "${LIB_DIR}/${APP}"
    install -m 0644 "${SOURCE_DIR}/${HTTP_UNIT}" "${UNIT_DIR}/${HTTP_UNIT}"
    tmp="$(mktemp "${drop_in}/.paths.conf.XXXXXX")"
    printf '%s\n' "$conf" >"$tmp"
    chmod 0644 "$tmp"
    mv -f "$tmp" "${drop_in}/paths.conf"

    if unit_known "$STATIC_UNIT"; then
        static=1
        say "moving 8090 from ${STATIC_UNIT} to ${HTTP_UNIT}"
    else
        say "starting ${HTTP_UNIT} on 8090; ${STATIC_UNIT} is not installed"
    fi
    if ! "$SYSTEMCTL" daemon-reload; then
        reason="systemctl daemon-reload failed"
    elif [[ -n "$static" ]] && ! "$SYSTEMCTL" disable "$STATIC_UNIT"; then
        reason="systemctl disable ${STATIC_UNIT} failed"
    elif ! "$SYSTEMCTL" enable "$HTTP_UNIT"; then
        reason="systemctl enable ${HTTP_UNIT} failed"
    elif ! "$SYSTEMCTL" restart "$HTTP_UNIT"; then
        reason="systemctl restart ${HTTP_UNIT} failed"
    else
        wait_live
        reason="$(live_reason)"
    fi
    if [[ -z "$reason" ]]; then
        status
        return
    fi
    if [[ -n "$static" ]]; then
        say "cutover failed: ${reason}; reverting to ${STATIC_UNIT}" >&2
    else
        say "install failed: ${reason}; stopping ${HTTP_UNIT}, so nothing serves 8090" >&2
    fi
    "$SYSTEMCTL" disable --now "$HTTP_UNIT" || true
    if [[ -n "$static" ]] && ! "$SYSTEMCTL" enable --now "$STATIC_UNIT"; then
        say "systemctl enable --now ${STATIC_UNIT} failed; 8090 may be down" >&2
    fi
    if command -v journalctl >/dev/null; then
        journalctl -u "$HTTP_UNIT" -n 50 --no-pager >&2 || true
    fi
    return 1
}

rollback() {
    local reason
    if [[ ! -e "${UNIT_DIR}/${STATIC_UNIT}" ]]; then
        echo "dashboard-http-service: refusing to roll back: ${UNIT_DIR}/${STATIC_UNIT} does not exist, so nothing would serve 8090" >&2
        return 1
    fi
    if ! "$SYSTEMCTL" enable --now "$STATIC_UNIT"; then
        say "systemctl enable --now ${STATIC_UNIT} failed; ${HTTP_UNIT} still serves 8090" >&2
        return 1
    fi
    if ! "$SYSTEMCTL" disable --now "$HTTP_UNIT"; then
        say "systemctl disable --now ${HTTP_UNIT} failed; ${STATIC_UNIT} is up but ${HTTP_UNIT} is still enabled" >&2
        return 1
    fi
    wait_static
    reason="$(static_reason)"
    if [[ -n "$reason" ]]; then
        echo "not rolled back: ${reason}"
        return 3
    fi
    echo "rolled back: python3 -m http.server serves $(probe_addr); Settings is read-only"
}

usage() {
    echo "usage: $(basename "$0") {install|status|verify|restart|rollback|refresh-preview <sha256>|refresh <sha256>}" >&2
    exit 2
}

case "${1:-}" in
    install) install_service ;;
    status) status ;;
    verify) verify ;;
    restart) restart ;;
    rollback) rollback ;;
    refresh-preview | refresh)
        [[ $# -eq 2 && "$2" =~ ^[0-9a-fA-F]{64}$ ]] || usage
        if [[ "$1" == refresh ]]; then
            refresh "${2,,}"
        else
            refresh_preview "${2,,}"
        fi
        ;;
    *) usage ;;
esac
