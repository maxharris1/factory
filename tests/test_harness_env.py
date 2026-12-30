import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from lib.harness_env import (
    CPU_CAP,
    MAC_UNSHARED_AWK,
    NEVER_INDEX,
    SHARED_CACHE_ENV,
    SHARED_CACHES,
    TEST_WORKERS,
    account_environ,
    cpu_cap_env,
    cpu_window,
    harness_env,
    never_index,
    shared_cache_env,
    shared_cache_root,
    shared_cache_sh,
)

ROOT = Path(__file__).resolve().parents[1]
CAPPED = {
    "ORCH_CPU_CAP": "4",
    "PYTEST_XDIST_AUTO_NUM_WORKERS": str(TEST_WORKERS),
    "VITEST_MAX_THREADS": str(TEST_WORKERS),
    "VITEST_MAX_FORKS": str(TEST_WORKERS),
    "VITEST_MIN_THREADS": "1",
    "VITEST_MIN_FORKS": "1",
}
VITEST = os.environ.get("TEST_VITEST_MJS")
NODE = shutil.which("node")


@pytest.mark.parametrize("harness", ["claude", "codex", "cursor"])
def test_every_harness_env_carries_the_cpu_cap(harness: str) -> None:
    assert harness_env(harness).items() >= CAPPED.items()


@pytest.mark.parametrize("harness", ["claude", "codex"])
def test_an_account_home_keeps_the_cpu_cap(harness: str) -> None:
    assert harness_env(harness, "/srv/accounts/a").items() >= CAPPED.items()


@pytest.mark.parametrize(
    ("harness", "home", "tokens"),
    [
        ("claude", "CLAUDE_CONFIG_DIR", ("CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN")),
        ("codex", "CODEX_HOME", ("OPENAI_API_KEY", "CODEX_API_KEY")),
    ],
)
def test_an_account_environ_drops_its_tokens_and_names_its_home(
    harness: str, home: str, tokens: tuple[str, ...]
) -> None:
    base = {"PATH": "/usr/bin", home: "/login/home", **dict.fromkeys(tokens, "sk-test")}
    assert account_environ(base, harness, "/srv/accounts/a") == {"PATH": "/usr/bin", home: "/srv/accounts/a"}
    login = account_environ(base, harness, None)
    assert login == base and login is not base


def test_the_cap_is_four_cpus_in_code_and_runners_get_the_worker_count() -> None:
    assert CPU_CAP == 4
    assert cpu_cap_env() == CAPPED
    assert cpu_cap_env(2) == {
        "ORCH_CPU_CAP": "2",
        "PYTEST_XDIST_AUTO_NUM_WORKERS": "1",
        "VITEST_MAX_THREADS": "1",
        "VITEST_MAX_FORKS": "1",
        "VITEST_MIN_THREADS": "1",
        "VITEST_MIN_FORKS": "1",
    }


def test_the_three_runner_maxima_are_the_one_worker_count() -> None:
    assert TEST_WORKERS == 2
    assert 1 <= TEST_WORKERS < CPU_CAP
    env = cpu_cap_env()
    for name in ("PYTEST_XDIST_AUTO_NUM_WORKERS", "VITEST_MAX_THREADS", "VITEST_MAX_FORKS"):
        assert env[name] == str(TEST_WORKERS), name


@pytest.mark.parametrize(("cap", "workers"), [(1, 1), (2, 1), (3, 2), (4, TEST_WORKERS), (64, TEST_WORKERS)])
def test_the_worker_count_never_passes_the_cap_less_one(cap: int, workers: int) -> None:
    env = cpu_cap_env(cap)
    for name in ("PYTEST_XDIST_AUTO_NUM_WORKERS", "VITEST_MAX_THREADS", "VITEST_MAX_FORKS"):
        assert env[name] == str(workers), name


def test_the_cap_is_not_a_machines_yml_key() -> None:
    for path in ("machines.yml", "lib/machines_yml.py"):
        assert "cpu" not in (ROOT / path).read_text(encoding="utf-8").lower(), path


def test_no_window_when_the_host_has_at_most_the_cap() -> None:
    assert cpu_window(range(4), 4, "00000000") is None
    assert cpu_window({0, 2}, 4, "ffffffff") is None


def test_the_window_is_cap_consecutive_allowed_cpus_from_the_tag() -> None:
    allowed = [9, 1, 3, 5, 7, 11]
    assert cpu_window(allowed, 4, "00000000") == frozenset({1, 3, 5, 7})
    assert cpu_window(allowed, 4, "00000002") == frozenset({5, 7, 9, 11})
    assert cpu_window(allowed, 4, "00000004") == frozenset({9, 11, 1, 3})
    assert cpu_window(allowed, 1, "0000000b") == frozenset({11})


def test_tags_spread_windows_across_the_host() -> None:
    windows = [cpu_window(range(24), 4, f"{n:08x}") for n in range(0, 24, 4)]
    assert set().union(*windows) == set(range(24))


@pytest.mark.parametrize("cap", [1, 2, 3, CPU_CAP, 64])
def test_every_vitest_pool_maximum_has_a_minimum_of_one_at_or_below_it(cap: int) -> None:
    env = cpu_cap_env(cap)
    for pool in ("THREADS", "FORKS"):
        assert 1 == int(env[f"VITEST_MIN_{pool}"]) <= int(env[f"VITEST_MAX_{pool}"])
    assert int(env["PYTEST_XDIST_AUTO_NUM_WORKERS"]) >= 1


@pytest.mark.skipif(
    not (VITEST and NODE), reason="set TEST_VITEST_MJS to an installed vitest 1 or later vitest.mjs to run it under the env cap"
)
@pytest.mark.parametrize("pool", ["threads", "forks", "vmThreads", "vmForks"])
@pytest.mark.parametrize("cap", [1, 2, CPU_CAP])
def test_vitest_runs_under_the_env_cap_without_affinity(tmp_path: Path, pool: str, cap: int) -> None:
    (tmp_path / "cap.test.js").write_text("test('ok', () => expect(2 + 2).toBe(4));\n")
    inherited = {k: v for k, v in os.environ.items() if not k.startswith(("VITEST", "ORCH_CPU_CAP"))}
    proc = subprocess.run(
        [NODE, VITEST, "run", "cap.test.js", "--root", str(tmp_path), "--globals", "--pool", pool],
        cwd=tmp_path,
        env={**inherited, **cpu_cap_env(cap)},
        capture_output=True,
        text=True,
        timeout=120,
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "1 passed" in proc.stdout


def _usable(tmp_path: Path) -> dict[str, str]:
    root = tmp_path / "cache"
    root.mkdir()
    return {SHARED_CACHE_ENV: str(root)}


def _preset(tmp_path: Path) -> dict[str, str]:
    return {**_usable(tmp_path), "DENO_DIR": "/mine", "UV_CACHE_DIR": ""}


def _missing(tmp_path: Path) -> dict[str, str]:
    return {SHARED_CACHE_ENV: str(tmp_path / "absent")}


def _read_only_root(tmp_path: Path) -> dict[str, str]:
    environ = _usable(tmp_path)
    Path(environ[SHARED_CACHE_ENV]).chmod(0o500)
    return environ


def _read_only_npm(tmp_path: Path) -> dict[str, str]:
    environ = _usable(tmp_path)
    npm = Path(environ[SHARED_CACHE_ENV]) / "npm"
    npm.mkdir()
    npm.chmod(0o500)
    return environ


def _npm_owned_by_root(tmp_path: Path) -> dict[str, str]:
    environ = _usable(tmp_path)
    (Path(environ[SHARED_CACHE_ENV]) / "npm").symlink_to("/usr")
    return environ


def _npm_is_a_file(tmp_path: Path) -> dict[str, str]:
    environ = _usable(tmp_path)
    (Path(environ[SHARED_CACHE_ENV]) / "npm").write_text("", encoding="utf-8")
    return environ


def _npm_uppercase_override(tmp_path: Path) -> dict[str, str]:
    return {**_usable(tmp_path), "NPM_CONFIG_CACHE": str(tmp_path / "custom")}


def _npm_mixed_case_override(tmp_path: Path) -> dict[str, str]:
    return {**_usable(tmp_path), "Npm_Config_Cache": str(tmp_path / "custom")}


def _npm_dangling_link(tmp_path: Path) -> dict[str, str]:
    environ = _usable(tmp_path)
    (Path(environ[SHARED_CACHE_ENV]) / "npm").symlink_to(tmp_path / "removed-volume" / "npm")
    return environ


def _relative_root(tmp_path: Path) -> dict[str, str]:
    (tmp_path / "cache").mkdir()
    return {SHARED_CACHE_ENV: "cache"}


def _link_then_parent(tmp_path: Path, decoy: bool = True) -> dict[str, str]:
    (tmp_path / "volume" / "child").mkdir(parents=True)
    (tmp_path / "volume" / "cache").mkdir()
    if decoy:
        (tmp_path / "cache").mkdir()
    (tmp_path / "link").symlink_to(tmp_path / "volume" / "child")
    return {SHARED_CACHE_ENV: str(tmp_path / "link" / ".." / "cache")}


def _missing_then_parent(tmp_path: Path) -> dict[str, str]:
    (tmp_path / "cache").mkdir()
    return {SHARED_CACHE_ENV: str(tmp_path / "absent-volume" / ".." / "cache")}


def _file_then_parent(tmp_path: Path) -> dict[str, str]:
    (tmp_path / "cache").mkdir()
    (tmp_path / "volume").write_text("", encoding="utf-8")
    return {SHARED_CACHE_ENV: str(tmp_path / "volume" / ".." / "cache")}


def _loop_then_parent(tmp_path: Path) -> dict[str, str]:
    (tmp_path / "cache").mkdir()
    (tmp_path / "loop").symlink_to(tmp_path / "loop")
    return {SHARED_CACHE_ENV: str(tmp_path / "loop" / ".." / "cache")}


def _under(environ: dict[str, str], skip: tuple[str, ...] = ()) -> dict[str, str]:
    root = os.path.realpath(environ[SHARED_CACHE_ENV])
    return {name: os.path.join(root, sub) for name, sub in SHARED_CACHES.items() if name not in skip}


ROOTLESS = pytest.mark.skipif(os.geteuid() == 0, reason="root writes through any mode")
MAC = pytest.mark.skipif(sys.platform != "darwin", reason="needs macOS ACLs")
UNREPAIRED = pytest.mark.skipif(sys.platform == "darwin", reason="a Mac repairs a cache its user owns")
CACHE_CASES = [
    pytest.param(_usable, lambda e: _under(e), id="usable-root"),
    pytest.param(
        _preset,
        lambda e: {**_under(e, ("DENO_DIR", "UV_CACHE_DIR")), "DENO_DIR": "/mine", "UV_CACHE_DIR": ""},
        id="preset-wins",
    ),
    pytest.param(_missing, lambda e: {}, id="missing-root"),
    pytest.param(_missing_then_parent, lambda e: {}, id="missing-then-parent-root"),
    pytest.param(_file_then_parent, lambda e: {}, id="file-then-parent-root"),
    pytest.param(_loop_then_parent, lambda e: {}, id="loop-then-parent-root"),
    pytest.param(_read_only_root, lambda e: {}, id="read-only-root", marks=ROOTLESS),
    pytest.param(_read_only_npm, lambda e: _under(e, ("npm_config_cache",)), id="read-only-subdir", marks=[ROOTLESS, UNREPAIRED]),
    pytest.param(_npm_owned_by_root, lambda e: _under(e, ("npm_config_cache",)), id="another-users-subdir", marks=ROOTLESS),
    pytest.param(_npm_is_a_file, lambda e: _under(e, ("npm_config_cache",)), id="subdir-is-a-file"),
    pytest.param(_npm_uppercase_override, lambda e: _under(e, ("npm_config_cache",)), id="npm-uppercase-override"),
    pytest.param(_npm_mixed_case_override, lambda e: _under(e, ("npm_config_cache",)), id="npm-mixed-case-override"),
    pytest.param(_npm_dangling_link, lambda e: _under(e, ("npm_config_cache",)), id="dangling-subdir-link"),
    pytest.param(_relative_root, lambda e: _under(e), id="relative-root-is-absolute"),
    pytest.param(_link_then_parent, lambda e: _under(e), id="link-then-parent-root"),
    pytest.param(lambda p: _link_then_parent(p, decoy=False), lambda e: _under(e), id="link-then-parent-root-only"),
]


def _python_run(environ: dict[str, str], platform: str = sys.platform) -> tuple[dict[str, str], str]:
    lines: list[str] = []
    merged = {**environ, **shared_cache_env(environ, log=lines.append, platform=platform)}
    return {name: merged[name] for name in SHARED_CACHES if name in merged}, "\n".join(lines)


def _shell_run(environ: dict[str, str]) -> tuple[dict[str, str], str]:
    script = 'set -- kept; ' + shared_cache_sh() + '[ "$1" = kept ] || exit 9; env -0'
    out = subprocess.run(
        ["bash", "-c", script], env={"PATH": os.environ["PATH"], **environ},
        capture_output=True, check=True,
    )
    seen = dict(line.split("=", 1) for line in out.stdout.decode().split("\0") if "=" in line)
    return {name: seen[name] for name in SHARED_CACHES if name in seen}, out.stderr.decode()


def _python_run_as_mac(environ: dict[str, str]) -> tuple[dict[str, str], str]:
    return _python_run(environ, "darwin")


def _shell_run_as_mac(environ: dict[str, str]) -> tuple[dict[str, str], str]:
    fakes = Path(environ[SHARED_CACHE_ENV]).parent / "fakes"
    fakes.mkdir()
    (fakes / "uname").write_text("#!/bin/sh\necho Darwin\n", encoding="utf-8")
    (fakes / "uname").chmod(0o755)
    return _shell_run({**environ, "PATH": f"{fakes}{os.pathsep}{os.environ['PATH']}"})


def _python_caches(environ: dict[str, str]) -> dict[str, str]:
    return _python_run(environ)[0]


def _shell_caches(environ: dict[str, str]) -> dict[str, str]:
    return _shell_run(environ)[0]


@pytest.mark.parametrize("caches", [_python_caches, _shell_caches], ids=["python", "shell"])
@pytest.mark.parametrize(("arrange", "expected"), CACHE_CASES)
def test_shared_caches_follow_one_rule_in_python_and_shell(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caches, arrange, expected
) -> None:
    monkeypatch.chdir(tmp_path)
    environ = arrange(tmp_path)
    assert caches(environ) == expected(environ)


@pytest.mark.parametrize("caches", [_python_caches, _shell_caches], ids=["python", "shell"])
@pytest.mark.parametrize("decoy", [True, False], ids=["decoy", "no-decoy"])
def test_injected_caches_sit_in_the_configured_root_through_a_symlink(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caches, decoy: bool
) -> None:
    monkeypatch.chdir(tmp_path)
    environ = _link_then_parent(tmp_path, decoy)
    injected = caches(environ)
    assert set(injected) == set(SHARED_CACHES)
    for path in injected.values():
        assert Path(path).parent == (tmp_path / "volume" / "cache").resolve()


def test_shell_resolves_a_relative_root_from_an_inherited_logical_directory(tmp_path: Path) -> None:
    _link_then_parent(tmp_path)
    uv = subprocess.run(
        ["bash", "-c", shared_cache_sh() + 'printf %s "$UV_CACHE_DIR"'],
        cwd=tmp_path / "volume",
        env={"PATH": os.environ["PATH"], "PWD": str(tmp_path / "link" / ".."), SHARED_CACHE_ENV: "cache"},
        capture_output=True, text=True, check=True,
    ).stdout
    assert os.path.samefile(tmp_path / "volume" / "cache", Path(uv).parent)


BOTH = pytest.mark.parametrize("run", [_python_run, _shell_run], ids=["python", "shell"])


@BOTH
def test_usable_and_missing_caches_log_nothing(tmp_path: Path, run) -> None:
    assert run(_usable(tmp_path))[1] == ""
    assert run(_missing(tmp_path)) == ({}, "")


@ROOTLESS
@BOTH
def test_another_users_cache_is_left_for_the_users_own_with_one_log_line(tmp_path: Path, run) -> None:
    environ = _npm_owned_by_root(tmp_path)
    env, log = run(environ)
    assert env == _under(environ, ("npm_config_cache",))
    npm = os.path.join(os.path.realpath(environ[SHARED_CACHE_ENV]), "npm")
    [line] = log.splitlines()
    problem = "is a link" if sys.platform == "darwin" else "is not writable"
    assert f"{npm} {problem}" in line and "npm_config_cache" in line and "per-user cache" in line


@ROOTLESS
@BOTH
def test_an_unwritable_cache_root_is_logged_once(tmp_path: Path, run) -> None:
    environ = _read_only_root(tmp_path)
    env, log = run(environ)
    assert env == {}
    [line] = log.splitlines()
    assert f"{os.path.realpath(environ[SHARED_CACHE_ENV])} is not writable" in line


AS_MAC = pytest.mark.parametrize("run", [_python_run_as_mac, _shell_run_as_mac], ids=["python", "shell"])


@AS_MAC
def test_a_mac_never_follows_a_linked_cache_out_of_the_root(tmp_path: Path, run) -> None:
    environ = _usable(tmp_path)
    sibling = tmp_path / "sibling"
    sibling.mkdir(mode=0o700)
    (sibling / "private").write_text("mine", encoding="utf-8")
    (sibling / "private").chmod(0o600)
    before = _permissions(sibling)
    npm = Path(environ[SHARED_CACHE_ENV]) / "npm"
    npm.symlink_to(sibling)
    env, log = run(environ)
    assert env == _under(environ, ("npm_config_cache",))
    [line] = log.splitlines()
    assert f"{npm.parent.resolve() / 'npm'} is a link" in line and "npm_config_cache" in line
    assert _permissions(sibling) == before


def _permissions(directory: Path) -> str:
    flags = "-lden" if sys.platform == "darwin" else "-ldn"
    return subprocess.run(
        ["/bin/ls", flags, str(directory), *map(str, directory.iterdir())], capture_output=True, text=True, check=True
    ).stdout


@AS_MAC
@pytest.mark.parametrize(
    ("link", "target"),
    [
        pytest.param("npm/_cacache", "outside", id="npm-store"),
        pytest.param("npm/_cacache/index-v5/c9", "outside", id="npm-index-folder"),
        pytest.param("npm/_cacache/index-v5/c9/7a/entry", "outside/entry", id="npm-index-file"),
        pytest.param("npm/_cacache/tmp", "removed", id="npm-dangling"),
        pytest.param("npm/_logs", "outside", id="npm-logs"),
        pytest.param("uv/wheels-v5/pypi", "outside", id="uv-folder"),
        pytest.param("deno/dep_analysis_cache_v2", "outside/entry", id="deno-database"),
    ],
)
def test_a_mac_refuses_a_link_that_takes_writes_out_of_a_cache(tmp_path: Path, run, link: str, target: str) -> None:
    environ = _usable(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir(mode=0o700)
    (outside / "entry").write_text("mine", encoding="utf-8")
    (outside / "entry").chmod(0o600)
    before = _permissions(outside)
    path = Path(environ[SHARED_CACHE_ENV]).resolve() / link
    path.parent.mkdir(parents=True)
    path.symlink_to(tmp_path / target)
    env, log = run(environ)
    [variable] = [name for name, sub in SHARED_CACHES.items() if sub == link.split("/")[0]]
    assert env == _under(environ, (variable,))
    [line] = log.splitlines()
    assert f"{path} is a link; {variable} left unset" in line
    assert _permissions(outside) == before


@AS_MAC
def test_a_mac_keeps_caches_with_the_links_their_tools_make(tmp_path: Path, run) -> None:
    environ = _usable(tmp_path)
    root = Path(environ[SHARED_CACHE_ENV])
    (tmp_path / "package").mkdir()
    (root / "uv" / "archive-v0" / "a1").mkdir(parents=True)
    for link, target in {
        "uv/wheels-v5/pypi/pluggy/1.7.0": "../../../archive-v0/a1",
        "uv/wheels-v5/pypi/pluggy/1.6.0": "../../../archive-v0/pruned",
        "uv/environments-v2/tool/bin/python": sys.executable,
        "npm/_npx/0a1b/node_modules/local": tmp_path / "package",
        "ms-playwright/chromium-1/mac/A.framework/Versions/Current": ".",
    }.items():
        (root / link).parent.mkdir(parents=True, exist_ok=True)
        (root / link).symlink_to(target)
    assert run(environ) == (_under(environ), "")


@ROOTLESS
@UNREPAIRED
@AS_MAC
@pytest.mark.parametrize("kind", ["bucket", "file"])
def test_a_mac_checks_every_depth_of_a_cache(tmp_path: Path, run, kind: str) -> None:
    environ = _usable(tmp_path)
    bucket = Path(environ[SHARED_CACHE_ENV]) / "npm" / "_cacache" / "index-v5" / "c9" / "7a"
    bucket.mkdir(parents=True)
    (bucket / "entry").write_text("first", encoding="utf-8")
    locked = bucket if kind == "bucket" else bucket / "entry"
    locked.chmod(0o500 if kind == "bucket" else 0o400)
    env, log = run(environ)
    assert env == _under(environ, ("npm_config_cache",))
    [line] = log.splitlines()
    assert f"{locked} is not writable" in line and "npm_config_cache" in line


COMMON = "delete,readattr,writeattr,readextattr,writeextattr,readsecurity"
ON_DIR = f"list,add_file,search,add_subdirectory,delete_child,{COMMON}"
ON_FILE_FROM_DIR = f"list,add_file,add_subdirectory,{COMMON}"
ON_FILE = f"read,write,append,{COMMON}"
NEW_DIR = [
    f"group:staff allow {ON_DIR},directory_inherit",
    f"group:staff allow {ON_FILE_FROM_DIR},file_inherit,directory_inherit,only_inherit",
]
CHILD_DIR = [
    f"group:staff inherited allow {ON_DIR},directory_inherit",
    f"group:staff inherited allow {ON_FILE_FROM_DIR},file_inherit,directory_inherit",
]


@pytest.mark.parametrize(
    ("kind", "entries", "shared"),
    [
        pytest.param("d", NEW_DIR, True, id="dir"),
        pytest.param("d", CHILD_DIR, True, id="inherited-dir"),
        pytest.param("d", [*NEW_DIR, "user:max deny delete"], True, id="dir-with-an-unrelated-entry"),
        pytest.param("d", [], False, id="dir-without-acl"),
        pytest.param("d", ["group:staff allow readattr,file_inherit,directory_inherit"], False, id="dir-readattr-only"),
        pytest.param("d", NEW_DIR[:1], False, id="dir-gives-files-nothing"),
        pytest.param("d", NEW_DIR[1:], False, id="dir-itself-ungranted"),
        pytest.param("d", [e.replace("staff", "admin") for e in NEW_DIR], False, id="dir-another-group"),
        pytest.param("d", ["group:everyone deny delete", *NEW_DIR], False, id="dir-denied-first"),
        pytest.param("d", [f"{e},limit_inherit" for e in NEW_DIR], False, id="dir-inherited-one-level"),
        pytest.param("-", [f"group:staff inherited allow {ON_FILE}"], True, id="file"),
        pytest.param("-", [], False, id="file-without-acl"),
        pytest.param("-", ["group:staff inherited allow readattr"], False, id="file-readattr-only"),
    ],
)
def test_a_mac_repairs_only_entries_without_the_staff_grants(kind: str, entries: list[str], shared: bool) -> None:
    path = "/Users/Shared/factory cache/npm/a b"
    listing = "\n".join(
        [f"{kind}rwx------+ 3 codex-bot  staff  96 Dec 29 20:31 {path}", *(f" {i}: {e}" for i, e in enumerate(entries))]
    )
    found = subprocess.run(
        ["awk", MAC_UNSHARED_AWK], input=listing + "\n", capture_output=True, text=True, check=True,
        env={"PATH": os.environ["PATH"], "root": "/Users/Shared/factory cache/npm"},
    ).stdout
    assert found == ("" if shared else f"{kind}{path}\n")


@pytest.fixture
def private_umask():
    old = os.umask(0o077)
    yield
    os.umask(old)


def _write_by_inherited_acl_alone(directory: Path, file: Path) -> None:
    file.chmod(0)
    directory.chmod(0)
    with file.open("a", encoding="utf-8") as handle:
        handle.write("second")
    (directory / "made").mkdir()
    file.rename(directory / "moved")
    (directory / "moved").unlink()


@MAC
@BOTH
def test_a_mac_creates_caches_every_staff_user_can_write(tmp_path: Path, private_umask, run) -> None:
    environ = _usable(tmp_path)
    env, log = run(environ)
    assert (env, log) == (_under(environ), "")
    for path in env.values():
        info = os.stat(path)
        assert info.st_gid == 20
        assert stat.S_IMODE(info.st_mode) & 0o2070 == 0o2070
        nested = Path(path) / "_cacache" / "tmp"
        nested.mkdir(parents=True)
        (nested / "entry").write_text("first", encoding="utf-8")
        _write_by_inherited_acl_alone(nested, nested / "entry")


@MAC
@BOTH
def test_a_mac_repairs_a_cache_its_user_locked(tmp_path: Path, private_umask, run) -> None:
    environ = _usable(tmp_path)
    bucket = Path(environ[SHARED_CACHE_ENV]) / "npm" / "_cacache" / "index-v5" / "ab" / "cd"
    bucket.mkdir(parents=True)
    (bucket / "entry").write_text("first", encoding="utf-8")
    assert run(environ) == (_under(environ), "")
    _write_by_inherited_acl_alone(bucket, bucket / "entry")


@MAC
@BOTH
def test_a_mac_adds_its_grants_beside_an_inherited_acl(tmp_path: Path, private_umask, run) -> None:
    environ = _usable(tmp_path)
    root = environ[SHARED_CACHE_ENV]
    unrelated = "group:staff allow readattr,directory_inherit,file_inherit"
    subprocess.run(["/bin/chmod", "+a", unrelated, root], check=True)
    (Path(root) / "npm").mkdir()
    (Path(root) / "npm" / "old").write_text("first", encoding="utf-8")
    assert run(environ) == (_under(environ), "")
    for sub in SHARED_CACHES.values():
        child = Path(root) / sub / "child"
        child.mkdir()
        (child / "entry").write_text("first", encoding="utf-8")
        _write_by_inherited_acl_alone(child, child / "entry")
    for path in (Path(root) / "npm", Path(root) / "npm" / "old"):
        listed = _listed_acl(path)
        assert any("inherited allow readattr" in line for line in listed)
    assert run(environ) == (_under(environ), "")
    assert _listed_acl(Path(root) / "npm" / "old") == listed


def _listed_acl(path: Path) -> list[str]:
    out = subprocess.run(["/bin/ls", "-lde", str(path)], capture_output=True, text=True, check=True).stdout
    return out.splitlines()[1:]


@pytest.fixture
def lock_as_another_account():
    locked: list[Path] = []

    def lock(path: Path) -> None:
        path.mkdir(parents=True)
        os.chflags(path, stat.UF_IMMUTABLE)
        locked.append(path)

    yield lock
    for path in locked:
        os.chflags(path, 0)


@MAC
@BOTH
@pytest.mark.parametrize("locked", ["_cacache/tmp", "_cacache/index-v5/c9/7a"])
def test_a_mac_leaves_a_cache_with_a_locked_subdirectory(
    tmp_path: Path, lock_as_another_account, run, locked: str
) -> None:
    environ = _usable(tmp_path)
    assert run(environ) == (_under(environ), "")
    lock_as_another_account(Path(environ[SHARED_CACHE_ENV]) / "npm" / locked)
    env, log = run(environ)
    assert env == _under(environ, ("npm_config_cache",))
    [line] = log.splitlines()
    assert f"/npm/{locked} is not writable" in line and "npm_config_cache" in line


@MAC
@BOTH
def test_a_mac_keeps_node_compile_with_another_users_private_folder(tmp_path: Path, lock_as_another_account, run) -> None:
    environ = _usable(tmp_path)
    lock_as_another_account(Path(environ[SHARED_CACHE_ENV]) / "node-compile" / "v24.0.0-arm64-00000000-999")
    assert run(environ) == (_under(environ), "")


NPM = shutil.which("npm")


def _npm_cache(environ: dict[str, str]) -> str:
    return subprocess.run(
        [NPM, "config", "get", "cache"], env=environ, capture_output=True, text=True, check=True, timeout=60
    ).stdout.strip()


@pytest.mark.skipif(NPM is None, reason="needs npm")
@pytest.mark.parametrize("caches", [_python_caches, _shell_caches], ids=["python", "shell"])
@pytest.mark.parametrize("spelling", ["npm_config_cache", "NPM_CONFIG_CACHE", "Npm_Config_Cache", "nPm_CoNfIg_CaChE"])
def test_npm_keeps_an_override_spelled_in_any_case(tmp_path: Path, caches, spelling: str) -> None:
    (tmp_path / "shared").mkdir()
    environ = {
        "PATH": os.environ["PATH"],
        "HOME": str(tmp_path),
        "NPM_CONFIG_USERCONFIG": str(tmp_path / "npmrc"),
        "NPM_CONFIG_GLOBALCONFIG": str(tmp_path / "global-npmrc"),
        SHARED_CACHE_ENV: str(tmp_path / "shared"),
        spelling: str(tmp_path / "custom"),
    }
    injected = {**environ, **caches(environ)}
    assert _npm_cache(injected) == _npm_cache(environ) == str(tmp_path / "custom")


@pytest.mark.skipif(NPM is None, reason="needs npm")
@pytest.mark.parametrize("caches", [_python_caches, _shell_caches], ids=["python", "shell"])
def test_npm_writes_its_cache_in_the_root_a_symlink_parent_path_names(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caches
) -> None:
    monkeypatch.chdir(tmp_path)
    environ = {
        "PATH": os.environ["PATH"],
        "HOME": str(tmp_path),
        "NPM_CONFIG_USERCONFIG": str(tmp_path / "npmrc"),
        "NPM_CONFIG_GLOBALCONFIG": str(tmp_path / "global-npmrc"),
        **_link_then_parent(tmp_path, decoy=False),
    }
    injected = {**environ, **caches(environ)}
    subprocess.run([NPM, "cache", "verify"], env=injected, capture_output=True, check=True, timeout=60)
    assert (tmp_path / "volume" / "cache" / "npm").is_dir()
    assert not (tmp_path / "cache").exists()


def test_the_shared_cache_root_is_the_override_then_the_platform_default() -> None:
    assert shared_cache_root({SHARED_CACHE_ENV: "/x/cache"}, "darwin") == "/x/cache"
    assert shared_cache_root({SHARED_CACHE_ENV: ""}, "darwin") == "/Users/Shared/factory-cache"
    assert shared_cache_root({}, "linux") == "/srv/factory-cache"


def test_never_index_marks_a_mac_work_root(tmp_path: Path) -> None:
    never_index(tmp_path, "darwin")
    assert (tmp_path / NEVER_INDEX).is_file()


def test_never_index_leaves_other_platforms_alone(tmp_path: Path) -> None:
    never_index(tmp_path, "linux")
    assert not (tmp_path / NEVER_INDEX).exists()


def test_never_index_keeps_an_existing_marker(tmp_path: Path) -> None:
    (tmp_path / NEVER_INDEX).write_text("kept", encoding="utf-8")
    never_index(tmp_path, "darwin")
    assert (tmp_path / NEVER_INDEX).read_text(encoding="utf-8") == "kept"


@ROOTLESS
def test_never_index_on_an_unwritable_root_does_not_raise(tmp_path: Path) -> None:
    tmp_path.chmod(0o500)
    try:
        never_index(tmp_path, "darwin")
    finally:
        tmp_path.chmod(0o700)
    assert not (tmp_path / NEVER_INDEX).exists()
