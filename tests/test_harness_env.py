import os
import shutil
import subprocess
from pathlib import Path

import pytest

from lib.harness_env import (
    CPU_CAP,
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
    pytest.param(_read_only_npm, lambda e: _under(e, ("npm_config_cache",)), id="read-only-subdir", marks=ROOTLESS),
    pytest.param(_npm_is_a_file, lambda e: _under(e, ("npm_config_cache",)), id="subdir-is-a-file"),
    pytest.param(_npm_uppercase_override, lambda e: _under(e, ("npm_config_cache",)), id="npm-uppercase-override"),
    pytest.param(_npm_mixed_case_override, lambda e: _under(e, ("npm_config_cache",)), id="npm-mixed-case-override"),
    pytest.param(_npm_dangling_link, lambda e: _under(e, ("npm_config_cache",)), id="dangling-subdir-link"),
    pytest.param(_relative_root, lambda e: _under(e), id="relative-root-is-absolute"),
    pytest.param(_link_then_parent, lambda e: _under(e), id="link-then-parent-root"),
    pytest.param(lambda p: _link_then_parent(p, decoy=False), lambda e: _under(e), id="link-then-parent-root-only"),
]


def _python_caches(environ: dict[str, str]) -> dict[str, str]:
    merged = {**environ, **shared_cache_env(environ)}
    return {name: merged[name] for name in SHARED_CACHES if name in merged}


def _shell_caches(environ: dict[str, str]) -> dict[str, str]:
    script = 'set -- kept; ' + shared_cache_sh() + '[ "$1" = kept ] || exit 9; env -0'
    out = subprocess.run(
        ["bash", "-c", script], env={"PATH": os.environ["PATH"], **environ},
        capture_output=True, check=True,
    ).stdout.decode()
    seen = dict(line.split("=", 1) for line in out.split("\0") if "=" in line)
    return {name: seen[name] for name in SHARED_CACHES if name in seen}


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
