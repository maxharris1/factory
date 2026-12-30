"""Suite-wide guard: no test may reach a real host over SSH (F2-02), or
GitHub through gh (#191).

A refusing `ssh` is put first on PATH for the whole run. It exits 255 (an
unreachable device) and touches nothing. Tests that exercise remote start
put tests/fake_ssh.py in front of it instead.

The waiter's skill preflight (lib/skill_preflight.py) is a no-op in this
process unless a test overrides `_skill_preflight`, as
tests/test_skill_preflight.py does. A waiter a test starts as its own
process runs the real preflight, so HOME is a session home holding the
pinned skills, installed as install-skills does. The waiter's login check
(account_doctor.check_login) is a no-op the same way unless a test overrides
`_login_preflight`, as tests/test_login_preflight.py does.
"""

from __future__ import annotations

import functools
import os
import shlex
import shutil
import signal
import site
import socketserver
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import pytest

from tests import procs

LIVE_STATE_ENV_PREFIXES = ("ORCH_", "FACTORY_", "LINEAR_WEBHOOK_", "XDG_")
_live_state_env: dict[str, str] = {}
# A Mac job start repairs its shared caches, so no test may find the host's.
NO_SHARED_CACHE = "/nonexistent/factory-cache"
_unguarded_env: dict[str, str] = {}

_TESTS_DIR = Path(__file__).resolve().parent

FAST_TEST_FILES: frozenset[str] = frozenset({
    "test_factory_md.py",
    "test_orch_yml.py",
    "test_machines_yml.py",
    "test_router_skills.py",
    "test_brief_snapshot.py",
    "test_brief_wording.py",
    "test_spec_approved_ready.py",
    "test_fast_tests.py",
    "test_repo_invariants.py",
    "golden/test_shell_golden.py",
})


@functools.cache
def _fast_test_key(path: Path) -> str:
    resolved = path.resolve()
    if resolved.is_relative_to(_TESTS_DIR):
        return resolved.relative_to(_TESTS_DIR).as_posix()
    return path.name


_GIT_MAINTENANCE_OFF = ("-c", "maintenance.auto=false", "-c", "gc.auto=0")
# For a shell that runs git with a PATH that skips the suite shim.
GIT_MAINTENANCE_OFF_ENV = {
    "GIT_CONFIG_COUNT": "2",
    "GIT_CONFIG_KEY_0": "maintenance.auto", "GIT_CONFIG_VALUE_0": "false",
    "GIT_CONFIG_KEY_1": "gc.auto", "GIT_CONFIG_VALUE_1": "0",
}
_GIT_OPTIONS_WITH_VALUE = frozenset({
    "-c", "-C", "--git-dir", "--work-tree", "--namespace", "--super-prefix", "--config-env",
    "--attr-source",
})
# An xdist worker inherits the controller's shim through this and PATH.
_GIT_SHIM_ENV = "PYTEST_GIT_MAINTENANCE_SHIM"
_REAL_POPEN = subprocess.Popen
_REAL_WHICH = shutil.which
_REAL_GIT: Path | None = None
_GIT_SHIM_DIR: Path | None = None
_OWNS_GIT_SHIM = False


def _resolved(executable: str, env) -> Path | None:
    if not os.path.dirname(executable):
        found = _REAL_WHICH(executable, path=os.pathsep.join(os.get_exec_path(env)))
        if found is None:
            return None
        executable = found
    try:
        return Path(executable).resolve()
    except OSError:
        return None


def git_with_maintenance_off(args, env=None, executable=None):
    if isinstance(args, (str, bytes, os.PathLike)) or not args or _REAL_GIT is None:
        return args
    if _resolved(os.fsdecode(executable if executable is not None else args[0]), env) != _REAL_GIT:
        return args
    rest = list(args[1:])
    index = 0
    while index < len(rest):
        arg = os.fsdecode(rest[index])
        if arg in _GIT_OPTIONS_WITH_VALUE:
            index += 2
            continue
        if arg.startswith("-"):
            index += 1
            continue
        break
    if index < len(rest) and os.fsdecode(rest[index]) == "config":
        return args
    return [args[0], *_GIT_MAINTENANCE_OFF, *rest]


class _MaintenanceOffPopen(_REAL_POPEN):
    enabled = True

    def __init__(self, args, *rest, **kwargs):
        if type(self).enabled and not rest and not kwargs.get("shell"):
            args = git_with_maintenance_off(args, kwargs.get("env"), kwargs.get("executable"))
        super().__init__(args, *rest, **kwargs)


def _path_without_shim(path: str, shim: Path) -> str:
    """Without the outbound guard's folder either, which a job has on its PATH."""
    return os.pathsep.join(
        part for part in path.split(os.pathsep)
        if part != str(shim) and not os.path.exists(os.path.join(part, "FACTORY_GUARD"))
    )


def _install_git_maintenance_shim() -> None:
    global _GIT_SHIM_DIR, _OWNS_GIT_SHIM, _REAL_GIT
    inherited = os.environ.get(_GIT_SHIM_ENV, "")
    if inherited and os.path.isfile(os.path.join(inherited, "git")):
        directory = Path(inherited)
    else:
        directory = Path(tempfile.mkdtemp(prefix="pytest-git-maintenance-"))
        _OWNS_GIT_SHIM = True
    path = _path_without_shim(os.environ.get("PATH", ""), directory)
    real = _REAL_WHICH("git", path=path) or "/usr/bin/git"
    _REAL_GIT = Path(real).resolve()
    if _OWNS_GIT_SHIM:
        script = directory / "git"
        script.write_text(
            "#!/bin/sh\n"
            "skip=0\n"
            "config=0\n"
            "for arg in \"$@\"; do\n"
            "  if [ \"$skip\" = 1 ]; then skip=0; continue; fi\n"
            "  case \"$arg\" in\n"
            "    -c|-C|--git-dir|--work-tree|--namespace|--super-prefix|--config-env|--attr-source) skip=1 ;;\n"
            "    -*) ;;\n"
            "    config) config=1; break ;;\n"
            "    *) break ;;\n"
            "  esac\n"
            "done\n"
            f"if [ \"$config\" = 1 ]; then exec {shlex.quote(real)} \"$@\"; fi\n"
            f"exec {shlex.quote(real)} -c maintenance.auto=false -c gc.auto=0 \"$@\"\n",
            encoding="utf-8",
        )
        script.chmod(script.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    os.environ["PATH"] = f"{directory}{os.pathsep}{path}"
    os.environ[_GIT_SHIM_ENV] = str(directory)
    _GIT_SHIM_DIR = directory


@pytest.fixture
def git_auto_maintenance(monkeypatch: pytest.MonkeyPatch) -> None:
    """Run git as written, for a test proving production code turns auto-maintenance off."""
    monkeypatch.setattr(_MaintenanceOffPopen, "enabled", False)
    if _GIT_SHIM_DIR is not None:
        monkeypatch.setenv("PATH", _path_without_shim(os.environ.get("PATH", ""), _GIT_SHIM_DIR))


# `shutdown()` waits for `serve_forever` to wake, 0.5 s by default, once per server a test stops.
SERVER_POLL_SECONDS = 0.02


def pytest_configure(config: pytest.Config) -> None:
    socketserver.BaseServer.serve_forever.__defaults__ = (SERVER_POLL_SECONDS,)
    _unguarded_env.update(getattr(config, "workerinput", {}).get("unguarded_env", os.environ))
    _live_state_env.update({name: os.environ.pop(name) for name in list(os.environ)
                            if name.startswith(LIVE_STATE_ENV_PREFIXES)})
    _live_state_env.setdefault("FACTORY_SHARED_CACHE", "")
    os.environ["FACTORY_SHARED_CACHE"] = NO_SHARED_CACHE
    _install_git_maintenance_shim()
    subprocess.Popen = _MaintenanceOffPopen
    config.addinivalue_line("markers", "fast: a cross-cutting test review.pre_ready runs before a ready counts (#1026)")


@pytest.hookimpl(optionalhook=True)
def pytest_configure_node(node) -> None:
    node.workerinput["unguarded_env"] = dict(_unguarded_env)


_only_files = pytest.StashKey[frozenset[str] | None]()


def _files_named(config: pytest.Config) -> frozenset[str] | None:
    """The files a command line names, None when it names anything else."""
    if config.option.pyargs:
        return None
    files = {os.path.abspath(os.path.join(config.invocation_params.dir, arg.partition("[")[0].split("::")[0]))
             for arg in config.args}
    return frozenset(files) if files and all(map(os.path.isfile, files)) else None


def pytest_ignore_collect(collection_path: Path, config: pytest.Config) -> bool | None:
    """Skip test files the command line does not name, when it names only files.

    For each file named, pytest otherwise builds a collector for every file in `tests/` again."""
    if _only_files not in config.stash:
        config.stash[_only_files] = _files_named(config)
    named = config.stash[_only_files]
    if named is None or str(collection_path) in named or collection_path.is_dir():
        return None
    return True


def unguarded_env() -> dict[str, str]:
    return dict(_unguarded_env)


@pytest.hookimpl(tryfirst=True)
def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    for item in items:
        if _fast_test_key(item.path) in FAST_TEST_FILES:
            item.add_marker(pytest.mark.fast)
        if any(
            "chrome" in str(m.kwargs.get("reason", "")).lower()
            for m in item.iter_markers("skipif")
        ):
            item.add_marker(pytest.mark.browser)


def pytest_unconfigure(config: pytest.Config) -> None:
    global _GIT_SHIM_DIR, _OWNS_GIT_SHIM, _REAL_GIT
    os.environ.update(_live_state_env)
    subprocess.Popen = _REAL_POPEN
    if _GIT_SHIM_DIR is not None:
        os.environ["PATH"] = _path_without_shim(os.environ.get("PATH", ""), _GIT_SHIM_DIR)
        if _OWNS_GIT_SHIM:
            os.environ.pop(_GIT_SHIM_ENV, None)
            shutil.rmtree(_GIT_SHIM_DIR, ignore_errors=True)
    _GIT_SHIM_DIR, _OWNS_GIT_SHIM, _REAL_GIT = None, False, None


def sandbox_env(home: Path, **extra: str) -> dict[str, str]:
    from lib.job_token import PROOF_ENV

    return {
        **{name: value for name, value in os.environ.items() if name != PROOF_ENV},
        "HOME": str(home),
        "XDG_CONFIG_HOME": str(home / ".config"),
        "XDG_STATE_HOME": str(home / ".local/state"),
        "XDG_DATA_HOME": str(home / ".local/share"),
        "XDG_CACHE_HOME": str(home / ".cache"),
        "XDG_RUNTIME_DIR": str(home / ".run"),
        "ORCH_STATE_DIR": str(home / ".local/state/factory"),
        **extra,
    }


def reap_home(home: Path) -> None:
    for sig in (signal.SIGTERM, signal.SIGKILL):
        deadline = time.monotonic() + 2
        while (pids := _homed(home)) and time.monotonic() < deadline:
            for pid in pids:
                try:
                    os.kill(pid, sig)
                except OSError:
                    pass
            time.sleep(0.1)


def _homed(home: Path) -> list[int]:
    if not Path("/proc/self").exists():
        return [proc.pid for proc in procs.processes() if procs.names(proc.command, home)]
    needle = f"HOME={home}".encode()
    found = []
    for entry in Path("/proc").iterdir():
        if entry.name.isdigit():
            try:
                environ = (entry / "environ").read_bytes()
            except OSError:
                continue
            if needle in environ.split(b"\0"):
                found.append(int(entry.name))
    return found


@pytest.fixture(autouse=True, scope="session")
def _shared_chrome(request: pytest.FixtureRequest, tmp_path_factory: pytest.TempPathFactory):
    """Reuse one headless Chrome process per worker when browser tests are selected."""
    if not any(item.get_closest_marker("browser") is not None for item in request.session.items):
        yield
        return
    from tests import dashboard_test_support

    if dashboard_test_support.CHROME is None:
        yield
        return
    with dashboard_test_support.shared_chrome_host(tmp_path_factory.mktemp("shared-chrome")):
        yield


@pytest.fixture(autouse=True, scope="session")
def _no_real_ssh(tmp_path_factory: pytest.TempPathFactory):
    guard = tmp_path_factory.mktemp("no-real-ssh")
    script = guard / "ssh"
    script.write_text(
        "#!/bin/sh\necho 'tests: real ssh is disabled' >&2\nexit 255\n",
        encoding="utf-8",
    )
    script.chmod(script.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    previous = os.environ.get("PATH", "")
    os.environ["PATH"] = f"{guard}{os.pathsep}{previous}"
    yield Path(guard)
    os.environ["PATH"] = previous


@pytest.fixture(autouse=True, scope="session")
def _no_disk_alert():
    """`orch poll` measures the test host's real / (lib/disk_wake.py)."""
    previous = os.environ.get("ORCH_DISK_ALERT_GIB")
    os.environ["ORCH_DISK_ALERT_GIB"] = "1e9"
    yield
    if previous is None:
        del os.environ["ORCH_DISK_ALERT_GIB"]
    else:
        os.environ["ORCH_DISK_ALERT_GIB"] = previous


@pytest.fixture(autouse=True, scope="session")
def _signed_in_harnesses(_no_real_ssh: Path, tmp_path_factory: pytest.TempPathFactory):
    guard = tmp_path_factory.mktemp("signed-in-harnesses")
    replies = {
        "claude": ("auth status", "printf '%s\\n' '{\"loggedIn\":true,\"authMethod\":\"claude.ai\"}'"),
        "codex": ("login status", "echo 'Logged in using ChatGPT' >&2"),
    }
    for name, (status, reply) in replies.items():
        script = guard / name
        script.write_text(
            f'#!/bin/sh\nif [ "$*" = "{status}" ]; then {reply}; exit 0; fi\n'
            f"echo 'tests: real {name} is disabled' >&2\nexit 127\n",
            encoding="utf-8",
        )
        script.chmod(script.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    previous = os.environ.get("PATH", "")
    os.environ["PATH"] = f"{guard}{os.pathsep}{previous}"
    yield guard
    os.environ["PATH"] = previous


@pytest.fixture(autouse=True, scope="session")
def _no_real_gh(_no_real_ssh: Path, tmp_path_factory: pytest.TempPathFactory):
    """No test reaches GitHub through `gh` (#191: `orch job done` reads its
    handoff comment). tests/fake_gh.py answers from $FAKE_GH_STORE and
    refuses without one; tests/handoff_store.py writes a store. The basetemp
    may be on a noexec /dev/shm, where PATH would skip the script; then it
    goes in its own directory under /tmp."""
    guard = tmp_path_factory.mktemp("no-real-gh")
    script = _write_gh(guard)
    fallback = None
    if not os.access(script, os.X_OK):
        fallback = Path(tempfile.mkdtemp(prefix="pytest-no-real-gh-", dir="/tmp"))
        guard, script = fallback, _write_gh(fallback)
    previous = os.environ.get("PATH", "")
    os.environ["PATH"] = f"{guard}{os.pathsep}{previous}"
    yield script
    os.environ["PATH"] = previous
    if fallback is not None:
        shutil.rmtree(fallback, ignore_errors=True)


def _write_gh(directory: Path) -> Path:
    script = directory / "gh"
    script.write_text(
        f'#!/bin/sh\nexec "{sys.executable}" "{Path(__file__).with_name("fake_gh.py")}" "$@"\n',
        encoding="utf-8",
    )
    script.chmod(script.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return script


@pytest.fixture(autouse=True)
def _registration_gate(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch):
    if request.node.get_closest_marker("job_bound") is None:
        from lib.dispatch.core import DispatcherBase
        from lib.dispatch.types import Registration

        monkeypatch.setattr(
            DispatcherBase,
            "_registration",
            lambda self, ticket, comment, kind: Registration.REGISTERED,
        )


@pytest.fixture(autouse=True)
def _claim_proof(monkeypatch: pytest.MonkeyPatch):
    from lib.device_pool import DevicePool
    from lib.job_token import PROOF_ENV
    from lib.queue import SQLiteJobQueue
    from tests.pool_helpers import CLAIM_HASH, CLAIM_PROOF

    def proven(claim):
        @functools.wraps(claim)
        def wrapper(self, recipient, **kwargs):
            kwargs.setdefault("token_hash", CLAIM_HASH)
            return claim(self, recipient, **kwargs)

        return wrapper

    monkeypatch.setattr(DevicePool, "claim", proven(DevicePool.claim))
    monkeypatch.setattr(SQLiteJobQueue, "claim", proven(SQLiteJobQueue.claim))
    monkeypatch.setenv(PROOF_ENV, CLAIM_PROOF)


@pytest.fixture(autouse=True)
def _end_fake_runners():
    yield
    from tests import fake_runner

    fake_runner.end_all()


@pytest.fixture(autouse=True)
def _restore_signals():
    """`orch wait` leaves SIGINT and SIGTERM ignored once it claims, and a
    process the worker starts later inherits that: a bash supervisor that
    starts with SIGTERM ignored cannot trap it, so its stop times out."""
    saved = {signum: signal.getsignal(signum) for signum in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)}
    mask = signal.pthread_sigmask(signal.SIG_BLOCK, [])
    yield
    for signum, handler in saved.items():
        signal.signal(signum, handler)
    signal.pthread_sigmask(signal.SIG_SETMASK, mask)


@pytest.fixture(autouse=True)
def _a_fake_gh_dir(tmp_path_factory: pytest.TempPathFactory):
    """Per-test directory for `_fake_gh_store`, torn down after `monkeypatch`
    undoes any test patches to `os`/`shutil` (same `_a_` ordering rule as
    `_a_ssh_control_dir`)."""
    directory = tmp_path_factory.mktemp("fake-gh")
    yield directory
    shutil.rmtree(directory, ignore_errors=True)


@pytest.fixture(autouse=True)
def _fake_gh_store(_a_fake_gh_dir: Path, monkeypatch: pytest.MonkeyPatch):
    """Each test's fake gh answers from its own store, empty until a test
    serves a comment (tests/handoff_store.py); a fake harness posts one with
    $FAKE_POST_HANDOFF."""
    store = _a_fake_gh_dir / "fake-gh.json"
    store.write_text("{}", encoding="utf-8")
    monkeypatch.setenv("FAKE_GH_STORE", str(store))
    monkeypatch.setenv("FAKE_POST_HANDOFF", str(Path(__file__).with_name("post_handoff.py")))
    monkeypatch.setenv("FAKE_GH_HANDOFFS", str(Path(__file__).with_name("fake_gh.py")))
    return store


@pytest.fixture(autouse=True, scope="session")
def _no_local_overlay():
    """No host's orch.local.yml or machines.local.yml leaks into a test (#107).
    Overlay tests clear ORCH_NO_LOCAL_OVERLAY with monkeypatch.delenv."""
    previous = os.environ.get("ORCH_NO_LOCAL_OVERLAY")
    os.environ["ORCH_NO_LOCAL_OVERLAY"] = "1"
    yield
    if previous is None:
        os.environ.pop("ORCH_NO_LOCAL_OVERLAY", None)
    else:
        os.environ["ORCH_NO_LOCAL_OVERLAY"] = previous


@pytest.fixture
def local_overlay(monkeypatch: pytest.MonkeyPatch) -> None:
    """Overlays on: the settings writer edits nothing but the overlay."""
    monkeypatch.delenv("ORCH_NO_LOCAL_OVERLAY", raising=False)


@pytest.fixture(autouse=True, scope="session")
def _no_real_db_backup(tmp_path_factory: pytest.TempPathFactory):
    """#66: `orch poll` backs up after every cycle; never to the real
    ~/.local/share/factory/backup. Tests that need a path set their own."""
    backup = tmp_path_factory.mktemp("db-backup") / "orch.db"
    previous = os.environ.get("ORCH_DB_BACKUP")
    os.environ["ORCH_DB_BACKUP"] = str(backup)
    yield backup
    if previous is None:
        os.environ.pop("ORCH_DB_BACKUP", None)
    else:
        os.environ["ORCH_DB_BACKUP"] = previous


@pytest.fixture(autouse=True)
def _0_reap_spawned_groups(request: pytest.FixtureRequest):
    """Sorts after `_0_no_leaked_processes`, so pytest tears it down first and
    the leak check runs after the loops are reaped."""
    from tests import child_reaper

    start_spawns = child_reaper.spawn_count() if child_reaper.tracking_spawns() else None
    root = request.getfixturevalue("tmp_path") if "tmp_path" in request.fixturenames else None
    yield
    if start_spawns is not None and child_reaper.spawn_count() == start_spawns:
        return
    procs.reap({request.node.stash.get(child_reaper._tag, "")}, root)


@pytest.fixture(autouse=True, scope="session")
def _sweep_spawned_groups(tmp_path_factory: pytest.TempPathFactory):
    from tests import child_reaper

    procs.sweep_stale_orphans(tmp_path_factory.getbasetemp())
    yield
    if leaked := procs.sweep(child_reaper.issued, tmp_path_factory.getbasetemp(), grace=5):
        pytest.fail(
            "orch-keeper or qa-worker `_supervise` loops outlived the session:\n"
            + "\n".join(f"pid {proc.pid} group {proc.pgid}: {proc.command[:160]}" for proc in leaked),
            pytrace=False,
        )


def _shared_chrome_pids() -> set[int]:
    mod = sys.modules.get("tests.dashboard_test_support")
    if mod is None:
        return set()
    host_pid = mod.shared_chrome_pid()
    if host_pid is None:
        return set()
    from tests import child_reaper

    table = child_reaper._table()
    return (
        {host_pid}
        | child_reaper.descendants(host_pid, table)
        | {pid for pid, (_, pgid) in table.items() if pgid == host_pid}
    )


_test_failed = pytest.StashKey[bool]()


@pytest.hookimpl(wrapper=True)
def pytest_runtest_makereport(item: pytest.Item, call: pytest.CallInfo):
    report = yield
    if report.failed:
        item.stash[_test_failed] = True
    return report


@pytest.fixture(autouse=True)
def _00_cleanup_tmp_path(request: pytest.FixtureRequest):
    """Remove passing tests' `tmp_path` after `_0_no_leaked_processes` and
    `monkeypatch` finish tearing down, so full-suite single-VM runs stay well
    within `/dev/shm` quota while background helpers (e.g. `orch-keeper`) still
    see `tmp_path` during the leak-check grace window."""
    tmp_dir = request.getfixturevalue("tmp_path") if "tmp_path" in request.fixturenames else None
    yield
    if tmp_dir is not None and not request.node.stash.get(_test_failed, False):
        shutil.rmtree(tmp_dir, ignore_errors=True)


@pytest.fixture(autouse=True)
def _0_no_leaked_processes(request: pytest.FixtureRequest, tmp_path_factory: pytest.TempPathFactory):
    """#358. pytest orders a module's autouse fixtures by name, so `_0_` is set
    up first and torn down last, after the test's own cleanup."""
    from tests import child_reaper

    if child_reaper.tracking_spawns():
        handle = child_reaper.begin_scope()
        yield
        snap = child_reaper.end_scope(handle)
        if snap is None:
            return
        before = set(snap)
    else:
        before = set(child_reaper._table())
        yield
    root = tmp_path_factory.getbasetemp()
    tag = request.node.stash.get(child_reaper._tag, "")
    _fail_on_survivors("test", before, lambda: child_reaper.leaked(before, tag, root) - _shared_chrome_pids())


def _fail_on_survivors(owner: str, before: set[int], survivors) -> None:
    if described := _stop_survivors(before, survivors):
        pytest.fail(f"{owner} left processes running:\n" + "\n".join(described), pytrace=False)


def _stop_survivors(before: set[int], survivors) -> list[str]:
    from tests import child_reaper, subreaper

    deadline = time.monotonic() + 6
    while (leftovers := survivors()) and time.monotonic() < deadline:
        time.sleep(0.1)
    if not leftovers:
        return []
    described = [subreaper._describe(pid) for pid in sorted(leftovers)]
    child_reaper.kill(leftovers, before | {os.getpid()}, child_reaper._table())
    return described


_collection_leaks = pytest.StashKey[list[str]]()
_registered_by = pytest.StashKey[dict[object, Path]]()


def _collection_leak(config: pytest.Config, before: set[int], owner: str) -> str:
    from tests import child_reaper

    root = config._tmp_path_factory.getbasetemp()
    tag = os.environ.get(child_reaper.TAG, "")
    if not (described := _stop_survivors(before, lambda: child_reaper.leaked(before, tag, root))):
        return ""
    leak = f"{owner} left processes running:\n" + "\n".join(described)
    config.stash.setdefault(_collection_leaks, []).append(leak)
    return leak


@pytest.hookimpl(wrapper=True)
def pytest_make_collect_report(collector: pytest.Collector):
    from tests import child_reaper

    lazy = child_reaper.tracking_spawns()
    handle = child_reaper.begin_scope() if lazy else None
    before = None if lazy else set(child_reaper._table())
    plugins = set(collector.config.pluginmanager.get_plugins())
    try:
        report = yield
    except BaseException as interrupted:
        snap = child_reaper.end_scope(handle) if handle is not None else before
        if snap is not None and (leak := _collection_leak(collector.config, set(snap), collector.nodeid)):
            interrupted.add_note(leak)
        raise
    finally:
        if module := collector.getparent(pytest.Module):
            registered = collector.config.stash.setdefault(_registered_by, {})
            registered.update(dict.fromkeys(collector.config.pluginmanager.get_plugins() - plugins, module.path))
    snap = child_reaper.end_scope(handle) if handle is not None else before
    if snap is not None and (leak := _collection_leak(collector.config, set(snap), collector.nodeid)):
        report.longrepr = f"{report.longrepr}\n\n{leak}" if report.failed else leak
        report.outcome = "failed"
    return report


@pytest.hookimpl(wrapper=True)
def pytest_collection(session: pytest.Session):
    from tests import child_reaper

    before = set(child_reaper._table())
    plugins = set(session.config.pluginmanager.get_plugins())
    try:
        return (yield)
    finally:
        registered = session.config.stash.get(_registered_by, {})
        added = session.config.pluginmanager.get_plugins() - plugins
        sources = {getattr(plugin, "__file__", None) or registered.get(plugin)
                   for plugin in added | registered.keys()}
        loaded = sorted({os.path.relpath(source, session.config.rootpath) for source in sources if source})
        owner = f"collection hooks in {', '.join(loaded)}" if loaded else "collection"
        if leak := _collection_leak(session.config, before, owner):
            session.ihook.pytest_collectreport(report=pytest.CollectReport("", "failed", leak, []))


_summarized = pytest.StashKey[bool]()


def pytest_terminal_summary(config: pytest.Config) -> None:
    config.stash[_summarized] = True


@pytest.hookimpl(wrapper=True)
def pytest_cmdline_main(config: pytest.Config):
    try:
        status = yield
    except BaseException as exc:
        if not _report_collection_leaks(config, exc.code if isinstance(exc, SystemExit) else exc):
            raise
        return pytest.ExitCode.TESTS_FAILED
    return pytest.ExitCode.TESTS_FAILED if _report_collection_leaks(config, status) else status


def _report_collection_leaks(config: pytest.Config, code: object) -> bool:
    if not (leaks := config.stash.get(_collection_leaks, [])):
        return False
    if not config.stash.get(_summarized, False):
        print("\n\n".join(leaks))
    return code in (pytest.ExitCode.OK, None)


_broad_fixtures: dict[pytest.FixtureDef, tuple[set[int], dict[int, str | None]]] = {}


def _started_since(before: set[int], request: pytest.FixtureRequest) -> set[int]:
    from lib.worktrees import process_start
    from tests import child_reaper
    from tests.procs import alive

    root = request.config._tmp_path_factory.getbasetemp()
    claimed = {pid for _, started in _broad_fixtures.values() for pid, start in started.items()
               if alive(pid) and process_start(pid) == start}
    return child_reaper.leaked(before, os.environ.get(child_reaper.TAG, ""), root) - claimed


@pytest.hookimpl(wrapper=True)
def pytest_fixture_setup(fixturedef: pytest.FixtureDef, request: pytest.FixtureRequest):
    if fixturedef.scope == "function":
        return (yield)
    from lib.worktrees import process_start
    from tests import child_reaper

    before = set(child_reaper._table())
    try:
        return (yield)
    finally:
        started = _started_since(before, request)
        _broad_fixtures[fixturedef] = (before, {pid: process_start(pid) for pid in started})


def pytest_fixture_post_finalizer(fixturedef: pytest.FixtureDef, request: pytest.FixtureRequest) -> None:
    if fixturedef not in _broad_fixtures:
        return
    before, _ = _broad_fixtures.pop(fixturedef)
    _fail_on_survivors(f"{fixturedef.scope}-scoped fixture {fixturedef.argname!r}", before,
                       lambda: _started_since(before, request) - _shared_chrome_pids())


_SSH_CONTROL_ROOT = "/dev/shm" if os.path.isdir("/dev/shm") and os.access("/dev/shm", os.W_OK | os.X_OK) else "/tmp"


@pytest.fixture(autouse=True)
def _a_ssh_control_dir():
    """#222: each test gets its own short ControlMaster socket directory, so
    no fake master outlives its test and a socket path stays bindable. It
    takes no monkeypatch, so a test's own patches are undone before this
    teardown runs. pytest orders same-scope autouse fixtures by name: the
    `_a_` prefix keeps this one ahead of any autouse fixture that requests
    monkeypatch (such as `_skill_preflight`), so monkeypatch is always set up
    after it and undone before its teardown."""
    directory = tempfile.mkdtemp(prefix="orch-ssh-", dir=_SSH_CONTROL_ROOT)
    previous = os.environ.get("ORCH_SSH_CONTROL_DIR")
    os.environ["ORCH_SSH_CONTROL_DIR"] = directory
    yield directory
    if previous is None:
        os.environ.pop("ORCH_SSH_CONTROL_DIR", None)
    else:
        os.environ["ORCH_SSH_CONTROL_DIR"] = previous
    shutil.rmtree(directory, ignore_errors=True)


@pytest.fixture(autouse=True)
def _skill_preflight(monkeypatch: pytest.MonkeyPatch):
    from lib import skill_preflight

    monkeypatch.setattr(skill_preflight, "preflight", lambda *args, **kwargs: None)


@pytest.fixture(autouse=True)
def _login_preflight(monkeypatch: pytest.MonkeyPatch):
    from lib import account_doctor

    monkeypatch.setattr(account_doctor, "check_login", lambda *args, **kwargs: None)


@pytest.fixture(autouse=True)
def _account_doctor_sleep(monkeypatch: pytest.MonkeyPatch):
    from lib import account_doctor

    monkeypatch.setattr(account_doctor, "_sleep", lambda _seconds: None)


@pytest.fixture(autouse=True, scope="session")
def _skills_home(tmp_path_factory: pytest.TempPathFactory):
    from lib.pstack_pin import install_skills

    home = tmp_path_factory.mktemp("skills-home")
    errors = install_skills(Path(__file__).resolve().parents[1], home, "local")
    assert errors == [], errors
    saved = {name: os.environ.get(name) for name in ("HOME", "PYTHONUSERBASE")}
    os.environ["PYTHONUSERBASE"] = site.getuserbase()  # keep user-site packages found
    os.environ["HOME"] = str(home)
    yield home
    for name, value in saved.items():
        if value is None:
            os.environ.pop(name, None)
        else:
            os.environ[name] = value


@pytest.fixture
def every_wake_reaches_grok(monkeypatch: pytest.MonkeyPatch) -> None:
    from lib.dispatcher import Dispatcher

    monkeypatch.setattr(Dispatcher, "grok_wake_skip", frozenset())
