"""Environment a job's harness needs for an unattended run (#105).

Keyed by the job's harness (its queue recipient), never by a binary name:
orch passes the bot's own command through unchanged and only adds these
variables. Claude print mode stops background tasks a while after its last
turn, which killed a fix job's test run before it pushed; a ceiling of 0
lifts that. Claude reads it only in print mode.

Every harness also gets cpu_cap_env (#1221): test runners default to one
worker per host CPU, and the cap contains that. It is a constant in code,
not a machines.yml knob.

harness_environ keeps Max's approver gh profile out of every run's environment
(#122). readable_gh_profile asks the operating system
whether this account can read that profile, whatever the switch says.
"""

from __future__ import annotations

import os
import posixpath
import shlex
import stat
import subprocess
import sys
from collections.abc import Callable, Iterable, Mapping
from pathlib import Path
from types import MappingProxyType
from typing import TYPE_CHECKING

from lib import harnesses
from lib.github_app_token import TOKEN_VARIABLES
from lib.harnesses import AccountIsolation
from lib.harnesses.claude import CLAUDE_BG_WAIT_ENV, CLAUDE_SECURE_STORAGE_ENV  # noqa: F401

if TYPE_CHECKING:
    from lib.orch_yml import Approvals

CPU_CAP = 4
HEAD_CHECK_CPUS = 8
HEAD_CHECK_WORKERS = 4
TEST_WORKERS = 2

SHARED_CACHE_ENV = "FACTORY_SHARED_CACHE"
SHARED_CACHE_DEFAULT = "/srv/factory-cache"
SHARED_CACHE_DARWIN = "/Users/Shared/factory-cache"
SHARED_CACHES = MappingProxyType(
    {
        "PLAYWRIGHT_BROWSERS_PATH": "ms-playwright",
        "npm_config_cache": "npm",
        "DENO_DIR": "deno",
        "UV_CACHE_DIR": "uv",
        "NODE_COMPILE_CACHE": "node-compile",
    }
)
# Node names each folder in its compile cache for one uid, so only the top is shared.
_PER_USER_INSIDE = frozenset({"NODE_COMPILE_CACHE"})
_CASE_INSENSITIVE = frozenset({"npm_config_cache"})
NEVER_INDEX = ".metadata_never_index"

_BY_HARNESS = {
    driver.name: dict(driver.extra_env())
    for driver in harnesses.all_drivers()
    if driver.extra_env()
}

ACCOUNT_ISOLATION = MappingProxyType(
    {
        driver.name: isolation
        for driver in harnesses.all_drivers()
        if (isolation := driver.account_isolation()) is not None
    }
)


def cpu_cap_env(cap: int = CPU_CAP) -> dict[str, str]:
    """Vitest 1 and 2 default a pool's minimum to host CPUs - 1 and refuse a
    maximum below it, so each maximum goes with a minimum of 1."""
    workers = str(max(min(TEST_WORKERS, cap - 1), 1))
    return {
        "ORCH_CPU_CAP": str(cap),
        "PYTEST_XDIST_AUTO_NUM_WORKERS": workers,
        "VITEST_MAX_THREADS": workers,
        "VITEST_MAX_FORKS": workers,
        "VITEST_MIN_THREADS": "1",
        "VITEST_MIN_FORKS": "1",
    }


def head_check_env(environ: Mapping[str, str]) -> dict[str, str]:
    """Worker counts for a head check, for runners that count the host's CPUs
    instead of the window's and for macOS, which has no window. Two overlapping
    checks then fill the window once. VITEST_MAX_WORKERS (Vitest 4) is left alone:
    it counts the window itself, and 4 workers made a lone check half again as slow. A count the caller already
    set stays, a harness's own cap included, and with it that Vitest pool's other
    bound: Vitest refuses a maximum below the minimum."""
    workers = str(HEAD_CHECK_WORKERS)
    caps = {} if "ORCH_CPU_CAP" in environ else {"ORCH_CPU_CAP": str(HEAD_CHECK_CPUS)}
    if "PYTEST_XDIST_AUTO_NUM_WORKERS" not in environ:
        caps["PYTEST_XDIST_AUTO_NUM_WORKERS"] = workers
    for pool in ("THREADS", "FORKS"):
        most, least = f"VITEST_MAX_{pool}", f"VITEST_MIN_{pool}"
        if most not in environ and least not in environ:
            caps |= {most: workers, least: "1"}
    return caps


def cpu_window(allowed: Iterable[int], cap: int, tag: str) -> frozenset[int] | None:
    """cap consecutive CPUs of allowed, starting where the run's tag points,
    so concurrent runs spread across the host; None when allowed fits the cap."""
    cpus = sorted(allowed)
    if len(cpus) <= cap:
        return None
    start = int(tag[:8], 16) % len(cpus)
    return frozenset(cpus[(start + i) % len(cpus)] for i in range(cap))


def head_check_window(allowed: Iterable[int], cap: int = HEAD_CHECK_CPUS) -> frozenset[int] | None:
    """The same cap CPUs for every head check on this host, so checks that
    overlap share them instead of queueing or adding up to the whole host;
    None when allowed fits the cap, as it does inside a harness's own window."""
    cpus = sorted(allowed)
    return None if len(cpus) <= cap else frozenset(cpus[-cap:])


def shared_cache_root(environ: Mapping[str, str], platform: str = sys.platform) -> str:
    if environ.get(SHARED_CACHE_ENV):
        return environ[SHARED_CACHE_ENV]
    return SHARED_CACHE_DARWIN if platform == "darwin" else SHARED_CACHE_DEFAULT


# Every local macOS account is in staff. An inherited ACL entry, unlike the
# setgid bit, grants the group writes whatever umask or mode a tool uses.
_MAC_GROUP = "staff"
_MAC_WRITE = "delete,readattr,writeattr,readextattr,writeextattr,readsecurity"
_MAC_FILE_ACL = f"group:{_MAC_GROUP} allow read,write,append,{_MAC_WRITE}"
_MAC_DIR_ACL = (
    f"group:{_MAC_GROUP} allow list,search,add_file,add_subdirectory,delete_child,{_MAC_WRITE},directory_inherit",
    f"{_MAC_FILE_ACL},file_inherit,directory_inherit,only_inherit",
)
# Reads `ls -lde` and prints the type and path of each entry whose ACL does not
# give staff, before any deny, every right above. $root starts each path.
MAC_UNSHARED_AWK = " ".join(f"""
function lacks(scope, rights,   n, i, right) {{
  n = split(rights, right, ",");
  for (i = 1; i <= n; i++) if (got[scope, right[i]] != "allow") return 1;
  return 0
}}
function report() {{
  if (path == "") return;
  if (type == "d" ? lacks("self", on_dir) || lacks("dirs", on_dir) || lacks("files", to_file) : lacks("self", on_file)) print type path
}}
function see(scope,   i) {{
  for (i = 1; i <= count; i++)
    if (!((scope, rights[i]) in got) && (kind == "deny" || $2 == "group:{_MAC_GROUP}")) got[scope, rights[i]] = kind
}}
BEGIN {{
  root = ENVIRON["root"];
  on_file = "read,write,append,{_MAC_WRITE}";
  to_file = "list,add_file,add_subdirectory,{_MAC_WRITE}";
  on_dir = to_file ",search,delete_child"
}}
/^ [0-9]+: / {{
  kind = $(NF - 1); count = split($NF, rights, ","); flags = "," $NF ",";
  if (flags !~ /,only_inherit,/) see("self");
  if (kind == "allow" && flags ~ /,limit_inherit,/) next;
  if (flags ~ /,directory_inherit,/) see("dirs");
  if (flags ~ /,file_inherit,/) see("files");
  next
}}
{{ report(); split("", got); type = substr($0, 1, 1); at = index($0, root); path = at ? substr($0, at) : "" }}
END {{ report() }}
""".split())
# $0 is the cache folder. A tool may link inside its cache, as uv does, and to files
# deep in it that it only reads. Any other link sends writes where nothing is checked.
_MAC_UNWRITABLE_SH = (
    'root=$0; cd -P -- "$0" 2>/dev/null && root=$PWD; for p; do if [ -L "$p" ]; then '
    'if [ -d "$p" ]; then cd -P -- "$p" 2>/dev/null && case $PWD in ("$root"|"$root"/*) continue ;; esac; '
    'else case ${p#"$0"/} in (_cacache/index-*|_cacache/content-*) ;; (*/*/*) continue ;; esac; fi; '
    "printf '%s is a link\\n' \"$p\"; exit 1; fi; "
    '{ [ -w "$p" ] && { [ ! -d "$p" ] || [ -x "$p" ]; }; } || [ ! -e "$p" ] || '
    "{ printf '%s is not writable\\n' \"$p\"; exit 1; }; done"
)
# $1 is a cache folder and $2 the find option that limits its depth, if any.
# `+a# 0` puts a grant before any deny and, unlike `+a`, never merges it into an unrelated entry.
_MAC_SHARE_SH = (
    '_orch_unshared() { /usr/bin/find "$1" $2 "(" -type d -o -type f ")" -user "$EUID" -exec /bin/ls -lde {} + '
    f'2>/dev/null | root="$1" LC_ALL=C /usr/bin/awk {shlex.quote(MAC_UNSHARED_AWK)}; }}; '
    '_orch_each() { local kind="$1"; shift; printf "%s\\n" "$l" | LC_ALL=C sed -n "s/^$kind//p" | '
    "LC_ALL=C tr '\\n' '\\0' | /usr/bin/xargs -0 \"$@\"; } >/dev/null 2>&1; "
    "_orch_share_cache() { local l; "
    "[ ! -L \"$1\" ] || { printf '%s is a link' \"$1\"; return 0; }; "
    '[ -e "$1" ] || mkdir "$1" 2>/dev/null; '
    "[ -d \"$1\" ] || { printf '%s is not writable' \"$1\"; return 0; }; "
    'l=$(_orch_unshared "$1" "$2"); if [ -n "$l" ]; then '
    f"_orch_each - /bin/chmod +a# 0 {shlex.quote(_MAC_FILE_ACL)}; "
    f"_orch_each d /usr/bin/chgrp {_MAC_GROUP}; _orch_each d /bin/chmod g+rwxs; "
    f"_orch_each d /bin/chmod +a# 0 {shlex.quote(_MAC_DIR_ACL[1])}; "
    f"_orch_each d /bin/chmod +a# 0 {shlex.quote(_MAC_DIR_ACL[0])}; "
    'l=$(_orch_unshared "$1" "$2" | LC_ALL=C sed -n "s/^d//p"); '
    "[ -z \"$l\" ] || { printf '%s cannot be shared' \"${l%%[[:cntrl:]]*}\"; return 0; }; fi; "
    'l=$(/usr/bin/find "$1" $2 "(" -type d -o -type f -o -type l ! -path "*/node_modules/*" ")" '
    f'-exec /bin/sh -c {shlex.quote(_MAC_UNWRITABLE_SH)} "$1" {{}} + 2>/dev/null); '
    "printf %s \"${l%%[[:cntrl:]]*}\"; }; "
)


def _mac_depth(name: str) -> str:
    return "-maxdepth 0" if name in _PER_USER_INSIDE else ""


def _repair_and_find_problem(name: str, path: str, platform: str) -> str:
    if platform == "darwin":
        script = _MAC_SHARE_SH + '_orch_share_cache "$1" "$2"'
        return subprocess.run(
            ["/bin/bash", "-c", script, "bash", path, _mac_depth(name)],
            stdout=subprocess.PIPE, text=True, errors="surrogateescape", check=False,
        ).stdout
    return "" if not os.path.lexists(path) or _usable_dir(path) else f"{path} is not writable"


def _usable_dir(path: str) -> bool:
    return os.path.isdir(path) and os.access(path, os.W_OK | os.X_OK)


def _overridden(name: str, environ: Mapping[str, str]) -> bool:
    if name in environ:
        return True
    return name in _CASE_INSENSITIVE and any(key.lower() == name for key in environ)


def _unset_sh(name: str) -> str:
    test = f'[ -z "${{{name}+x}}" ] && '
    if name in _CASE_INSENSITIVE:
        program = f'BEGIN {{ for (k in ENVIRON) if (tolower(k) == "{name}") exit 1 }}'
        test += f"awk {shlex.quote(program)} && "
    return test


def shared_cache_env(
    environ: Mapping[str, str], log: Callable[[str], None], platform: str = sys.platform
) -> dict[str, str]:
    configured = shared_cache_root(environ, platform)
    if not os.path.isdir(configured):
        return {}
    root = os.path.realpath(configured)
    if not _usable_dir(root):
        log(f"shared cache: {root} is not writable; using per-user caches")
        return {}
    env = {}
    for name, sub in SHARED_CACHES.items():
        if _overridden(name, environ):
            continue
        path = os.path.join(root, sub)
        if problem := _repair_and_find_problem(name, path, platform):
            log(f"shared cache: {problem}; {name} left unset, using the per-user cache")
        else:
            env[name] = path
    return env


def shared_cache_sh() -> str:
    usable = '[ -d "{0}" ] && [ -w "{0}" ] && [ -x "{0}" ]'
    exports = "".join(
        _unset_sh(name)
        + f'{{ p="$r"/{shlex.quote(sub)}; '
        f'if [ -n "$mac" ]; then l=$(_orch_share_cache "$p" {shlex.quote(_mac_depth(name))}); '
        f'elif {{ [ ! -e "$p" ] && [ ! -L "$p" ]; }} || {{ {usable.format("$p")}; }}; then l=; else l="$p is not writable"; fi; '
        f'if [ -z "$l" ]; then export {name}="$p"; else '
        f'echo "orch: shared cache: $l; {name} left unset, using the per-user cache" >&2; fi; }}; '
        for name, sub in SHARED_CACHES.items()
    )
    return (
        _MAC_SHARE_SH
        + "_orch_shared_cache() { "
        f'local l mac= p r="${{{SHARED_CACHE_ENV}:-}}"; '
        '[ "$(uname -s 2>/dev/null)" != Darwin ] || mac=1; '
        f'[ -n "$r" ] || {{ [ -n "$mac" ] '
        f"&& r={shlex.quote(SHARED_CACHE_DARWIN)} || r={shlex.quote(SHARED_CACHE_DEFAULT)}; }}; "
        'case "$r" in /*) ;; *) r="$(env pwd -P)/$r" ;; esac; '
        'r=$(CDPATH= cd -P -- "$r" 2>/dev/null && pwd -P) || return 0; '
        f"{usable.format('$r')} || "
        '{ echo "orch: shared cache: $r is not writable; using per-user caches" >&2; return 0; }; '
        f"{exports}return 0; }}; "
        "_orch_shared_cache; unset -f _orch_shared_cache _orch_share_cache _orch_unshared _orch_each; "
    )


def never_index(root: str | os.PathLike[str], platform: str = sys.platform) -> None:
    """Keep Spotlight from indexing a Mac's churning work root."""
    if platform != "darwin":
        return
    try:
        os.makedirs(root, exist_ok=True)
        Path(root, NEVER_INDEX).touch()
    except OSError:
        pass


def account_home_env(harness: str, home: str | None = None) -> dict[str, str]:
    """Environment overrides that bind harness to the isolated account at home."""
    if home is None:
        return {}
    isolation = _isolation(harness)
    if isolation.mode == "isolated_home":
        env = {
            "HOME": home,
            "XDG_CONFIG_HOME": posixpath.join(home, ".config"),
            "XDG_DATA_HOME": posixpath.join(home, ".local", "share"),
            "XDG_STATE_HOME": posixpath.join(home, ".local", "state"),
            "XDG_CACHE_HOME": posixpath.join(home, ".cache"),
        }
        if isolation.config_dir_subpath:
            env[isolation.home] = posixpath.join(home, isolation.config_dir_subpath)
        return env
    return {isolation.home: home}


def harness_env(harness: str, home: str | None = None) -> dict[str, str]:
    driver = harnesses.find(harness)
    extra = dict(driver.extra_env()) if driver is not None else _BY_HARNESS.get(harness, {})
    env = {**cpu_cap_env(), **extra}
    if home is not None:
        env.update(account_home_env(harness, home))
    return env


def account_tokens(harness: str, home: str | None = None) -> tuple[str, ...]:
    return () if home is None else _isolation(harness).tokens


def account_unset(harness: str, home: str | None = None) -> tuple[str, ...]:
    """All env vars to unset on a remote device when running from an isolated account home."""
    if home is None:
        return ()
    tokens = _isolation(harness).tokens
    driver = harnesses.find(harness)
    extra = driver.dropped_account_env() if driver is not None else ()
    seen: list[str] = list(tokens)
    for name in extra:
        if name not in seen:
            seen.append(name)
    return tuple(seen)


def account_environ(base: Mapping[str, str], harness: str, home: str | None) -> dict[str, str]:
    """base as the account at home sees it; None is the device's own login."""
    dropped = set(account_unset(harness, home))
    env = {name: value for name, value in base.items() if name not in dropped}
    if home is not None:
        env.update(account_home_env(harness, home))
    return env


def _isolation(harness: str) -> AccountIsolation:
    driver = harnesses.find(harness)
    if driver is not None:
        isolation = driver.account_isolation()
        if isolation is not None:
            return isolation
    if harness in ACCOUNT_ISOLATION:
        return ACCOUNT_ISOLATION[harness]
    raise ValueError(f"harness {harness!r} cannot run from an account folder")


class ApproverProfileExposed(Exception):
    """Max's approver gh profile sits where a harness run would find it."""


def harness_environ(
    environ: Mapping[str, str],
    approvals: Approvals | None,
) -> dict[str, str]:
    """The environment a harness run inherits (#122). It never names Max's
    approver gh profile once approver_gh_config_dir is set: GH_CONFIG_DIR at or inside the
    profile, or XDG_CONFIG_HOME whose gh directory is there, is dropped.
    With the app switch on, the run is refused when the profile is inside its HOME or its default
    gh directory, $HOME/.config/gh, is the profile. Symlinks and bind mounts
    count as the profile, and a gh directory holding a symlink or hard link
    to one of the profile's files counts as the profile: paths are resolved
    and stat'ed, never opened."""
    env = {name: value for name, value in environ.items() if name not in TOKEN_VARIABLES}
    if approvals is None or approvals.gh_config_dir is None:
        return env
    profile = approvals.gh_config_dir
    profile_files = _file_ids(profile)
    home = env.get("HOME") or os.path.expanduser("~")

    def exposes(gh_dir: str) -> bool:
        return _within(gh_dir, profile) or not profile_files.isdisjoint(_file_ids(gh_dir))

    if approvals.app_trust and (_within(profile, home) or exposes(os.path.join(home, ".config", "gh"))):
        raise ApproverProfileExposed(
            f"the approver gh profile {profile} is reachable from the run's HOME {home}"
        )
    if "GH_CONFIG_DIR" in env and exposes(env["GH_CONFIG_DIR"]):
        del env["GH_CONFIG_DIR"]
    if "XDG_CONFIG_HOME" in env and exposes(os.path.join(env["XDG_CONFIG_HOME"], "gh")):
        del env["XDG_CONFIG_HOME"]
    return env


# True refuses to start a waiter that can read the configured approver profile.
# Off by default.
REFUSE_READABLE_PROFILE = False


def readable_gh_profile(environ: Mapping[str, str], approvals: Approvals) -> str | None:
    """What to tell the operator when this account can read the gh credentials
    an approver may use, else None. It checks approver_gh_config_dir, or with
    none set the profile gh itself would pick, whose login it cannot know:
    hosts.yml is access-checked, never opened."""
    profile = approvals.gh_config_dir
    try:
        hosts = os.path.join(profile or _default_gh_dir(environ), "hosts.yml")
        if not os.access(hosts, os.R_OK):
            return None
    except (OSError, ValueError):
        return None
    if profile is not None:
        return (
            f"the approver gh profile {profile} is readable by this waiter's account, so a job "
            "it runs on this host can read it too: keep that profile under another account"
        )
    return (
        f"this waiter's account can read {hosts}, and approver_gh_config_dir is not set, so orch "
        "cannot tell whose login that is. If it is an approver's, a job on this host may be able "
        "to approve with it; if it is the bot's own, set approver_gh_config_dir to the approver's profile"
    )


def _default_gh_dir(environ: Mapping[str, str]) -> str:
    if environ.get("GH_CONFIG_DIR"):
        return environ["GH_CONFIG_DIR"]
    if environ.get("XDG_CONFIG_HOME"):
        return os.path.join(environ["XDG_CONFIG_HOME"], "gh")
    return os.path.join(environ.get("HOME") or os.path.expanduser("~"), ".config", "gh")


def _file_ids(directory: str | os.PathLike[str]) -> set[tuple[int, int]]:
    """(device, inode) of each regular file directly in directory, through
    symlinks. Hard links and symlinks to one file share an id."""
    try:
        entries = list(os.scandir(directory))
    except OSError:
        return set()
    ids = set()
    for entry in entries:
        try:
            info = os.stat(entry.path)
        except OSError:
            continue
        if stat.S_ISREG(info.st_mode):
            ids.add((info.st_dev, info.st_ino))
    return ids


def _within(path: str | os.PathLike[str], parent: str | os.PathLike[str]) -> bool:
    """path is parent or below it, through any symlink or bind mount."""
    resolved = Path(os.path.realpath(path))
    target = Path(os.path.realpath(parent))
    if resolved == target or target in resolved.parents:
        return True
    try:
        mark = os.stat(target)
    except OSError:
        return False
    for candidate in (resolved, *resolved.parents):
        try:
            if os.path.samestat(os.stat(candidate), mark):
                return True
        except OSError:
            continue
    return False
