from __future__ import annotations

import ast
import json
import os
import re
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from lib import qa_env
from lib.qa_env import (
    DEFAULT_ENV_REL,
    DEFAULT_STATE_REL,
    ENV_FILE_VAR,
    EX_CONFIG,
    MAX_ENV_BYTES,
    EnvFileError,
    build_child_env,
    default_env_path,
    default_orch_db,
    load_env_file,
    parse_env_text,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
QA_ENV_SCRIPT = REPO_ROOT / "lib" / "qa_env.py"


def _write_env(path: Path, content: str | bytes, mode: int = 0o600) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(content, bytes):
        path.write_bytes(content)
    else:
        path.write_text(content, encoding="utf-8")
    os.chmod(path, mode)
    return path


def _clean_base_env(home: Path, extra: dict[str, str] | None = None) -> dict[str, str]:
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(home),
    }
    if extra:
        env.update(extra)
    return env


def _run_cli(
    args: list[str],
    *,
    home: Path,
    extra_env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-I", str(QA_ENV_SCRIPT), *args],
        env=_clean_base_env(home, extra_env),
        capture_output=True,
        text=True,
        check=False,
        timeout=15,
    )


def _assert_no_secret_leak(
    proc: subprocess.CompletedProcess[str],
    *secrets: str,
) -> None:
    assert proc.stdout == ""
    for secret in secrets:
        assert secret not in proc.stdout
        assert secret not in proc.stderr


def test_public_constants_match_contract() -> None:
    assert EX_CONFIG == 78
    assert ENV_FILE_VAR == "ORCH_QA_CLOUD_ENV_FILE"
    assert DEFAULT_ENV_REL == Path(".config") / "factory" / "qa-cloud.env"
    assert DEFAULT_STATE_REL == Path(".local") / "state" / "factory"
    assert MAX_ENV_BYTES == 1024 * 1024


def test_default_env_path_and_orch_db_helpers(tmp_path: Path) -> None:
    home = tmp_path / "home"
    custom = tmp_path / "custom.env"
    state_dir = tmp_path / "state"

    assert default_env_path({"HOME": str(home)}) == home / DEFAULT_ENV_REL
    assert default_env_path({"HOME": str(home), ENV_FILE_VAR: ""}) == home / DEFAULT_ENV_REL
    assert default_env_path({"HOME": str(home), ENV_FILE_VAR: str(custom)}) == custom
    assert default_env_path({"HOME": str(home), ENV_FILE_VAR: "~/override.env"}) == (
        home / "override.env"
    )

    assert default_orch_db({"HOME": str(home)}) == str(home / DEFAULT_STATE_REL / "orch.db")
    assert default_orch_db({"HOME": str(home), "ORCH_STATE_DIR": ""}) == str(
        home / DEFAULT_STATE_REL / "orch.db"
    )
    assert default_orch_db({"HOME": str(home), "ORCH_STATE_DIR": str(state_dir)}) == str(
        state_dir / "orch.db"
    )


def test_check_valid_0600_file_exits_zero_silently(tmp_path: Path) -> None:
    env_file = _write_env(tmp_path / "qa-cloud.env", "API_TOKEN=top_secret_val\n", 0o600)

    proc = _run_cli(["check", "--env-file", str(env_file)], home=tmp_path)

    assert proc.returncode == 0
    assert proc.stdout == ""
    assert proc.stderr == ""


def test_exec_passes_secrets_only_in_child_env_with_unbuffered_and_default_orch_db(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    secret = "s3cr3t_token_xyz_987"
    _write_env(
        home / DEFAULT_ENV_REL,
        f"CLOUD_SECRET={secret}\nPYTHONUNBUFFERED=0\n",
        0o600,
    )
    probe = (
        "import json, os, sys; "
        "print(json.dumps({"
        "'argv': sys.argv, "
        "'secret': os.environ.get('CLOUD_SECRET'), "
        "'unbuffered': os.environ.get('PYTHONUNBUFFERED'), "
        "'orch_db': os.environ.get('ORCH_DB')"
        "}))"
    )

    proc = _run_cli(
        ["exec", "--", sys.executable, "-I", "-c", probe, "arg1"],
        home=home,
        extra_env={"PYTHONUNBUFFERED": "0"},
    )

    assert proc.returncode == 0
    assert proc.stderr == ""
    payload = json.loads(proc.stdout)
    assert payload["secret"] == secret
    assert secret not in " ".join(payload["argv"])
    assert payload["argv"][-1] == "arg1"
    assert payload["unbuffered"] == "1"
    assert payload["orch_db"] == str(home / DEFAULT_STATE_REL / "orch.db")


def test_exec_uses_orch_state_dir_for_default_orch_db(tmp_path: Path) -> None:
    home = tmp_path / "home"
    state_dir = tmp_path / "custom-state"
    env_file = _write_env(tmp_path / "qa.env", "KEY=val\n", 0o600)
    probe = "import os; print(os.environ['ORCH_DB'])"

    proc = _run_cli(
        ["--env-file", str(env_file), "exec", "--", sys.executable, "-I", "-c", probe],
        home=home,
        extra_env={"ORCH_STATE_DIR": str(state_dir)},
    )

    assert proc.returncode == 0
    assert proc.stdout.strip() == str(state_dir / "orch.db")
    assert proc.stderr == ""


def test_precedence_and_orch_db_preservation(tmp_path: Path) -> None:
    home = tmp_path / "home"
    opt1 = _write_env(
        tmp_path / "opt1.env",
        'ORCH_DB="/from/opt1/orch.db"\nSHARED=from_opt1\nOPT_ONLY=opt1_val\n',
        0o644,
    )
    opt2 = _write_env(
        tmp_path / "opt2.env",
        "export SHARED=from_opt2\nOPT2_ONLY=opt2_val\n",
        0o644,
    )
    strict = _write_env(
        tmp_path / "qa-cloud.env",
        "SHARED=from_strict\nSTRICT_ONLY=strict_val\n",
        0o600,
    )

    child = build_child_env(
        strict,
        optional_env_files=[opt1, opt2],
        base_env={
            "HOME": str(home),
            "SHARED": "from_caller",
            "CALLER_ONLY": "caller_val",
            "ORCH_DB": "/from/caller/orch.db",
        },
    )

    assert child["SHARED"] == "from_strict"
    assert child["OPT_ONLY"] == "opt1_val"
    assert child["OPT2_ONLY"] == "opt2_val"
    assert child["STRICT_ONLY"] == "strict_val"
    assert child["CALLER_ONLY"] == "caller_val"
    assert child["ORCH_DB"] == "/from/opt1/orch.db"
    assert child["PYTHONUNBUFFERED"] == "1"

    strict_with_db = _write_env(
        tmp_path / "qa-cloud-db.env",
        "ORCH_DB=/from/strict/orch.db\n",
        0o600,
    )
    child_strict_db = build_child_env(
        strict_with_db,
        optional_env_files=[opt1],
        base_env={"HOME": str(home), "ORCH_DB": "/from/caller/orch.db"},
    )
    assert child_strict_db["ORCH_DB"] == "/from/strict/orch.db"

    strict_empty_db = _write_env(tmp_path / "qa-empty-db.env", "ORCH_DB=\n", 0o600)
    child_caller_db = build_child_env(
        strict,
        base_env={"HOME": str(home), "ORCH_DB": "/from/caller/orch.db"},
    )
    assert child_caller_db["ORCH_DB"] == "/from/caller/orch.db"

    child_fallback_db = build_child_env(strict_empty_db, base_env={"HOME": str(home)})
    assert child_fallback_db["ORCH_DB"] == str(home / DEFAULT_STATE_REL / "orch.db")


def test_env_file_override_precedence_and_flag_positions(tmp_path: Path) -> None:
    home = tmp_path / "home"
    _write_env(home / DEFAULT_ENV_REL, "SOURCE=default\n", 0o600)
    env_var_file = _write_env(tmp_path / "from-var.env", "SOURCE=env_var\n", 0o600)
    cli_file = _write_env(tmp_path / "from-cli.env", "SOURCE=cli\n", 0o600)
    opt_before = _write_env(tmp_path / "opt-before.env", "OPT_A=before\nOPT_ORDER=first\n", 0o644)
    opt_after = _write_env(tmp_path / "opt-after.env", "OPT_B=after\nOPT_ORDER=second\n", 0o644)
    probe = (
        "import json, os, sys; "
        "print(json.dumps({"
        "'source': os.environ.get('SOURCE'), "
        "'opt_a': os.environ.get('OPT_A'), "
        "'opt_b': os.environ.get('OPT_B'), "
        "'opt_order': os.environ.get('OPT_ORDER'), "
        "'argv': sys.argv[1:]"
        "}))"
    )

    proc_default = _run_cli(["exec", "--", sys.executable, "-I", "-c", probe], home=home)
    assert proc_default.returncode == 0
    assert json.loads(proc_default.stdout)["source"] == "default"

    proc_var = _run_cli(
        ["exec", "--", sys.executable, "-I", "-c", probe],
        home=home,
        extra_env={ENV_FILE_VAR: str(env_var_file)},
    )
    assert proc_var.returncode == 0
    assert json.loads(proc_var.stdout)["source"] == "env_var"

    proc_before = _run_cli(
        [
            "--env-file",
            str(cli_file),
            "--optional-env",
            str(opt_before),
            "exec",
            "--optional-env",
            str(opt_after),
            "--",
            sys.executable,
            "-I",
            "-c",
            probe,
            "--env-file",
            "child-arg-not-qa-env",
        ],
        home=home,
        extra_env={ENV_FILE_VAR: str(env_var_file)},
    )
    assert proc_before.returncode == 0
    data = json.loads(proc_before.stdout)
    assert data["source"] == "cli"
    assert data["opt_a"] == "before"
    assert data["opt_b"] == "after"
    assert data["opt_order"] == "second"
    assert data["argv"] == ["--env-file", "child-arg-not-qa-env"]

    proc_check_before = _run_cli(
        ["--env-file", str(cli_file), "--optional-env", str(opt_before), "check"],
        home=home,
    )
    assert proc_check_before.returncode == 0
    assert proc_check_before.stdout == ""
    assert proc_check_before.stderr == ""

    proc_check_after = _run_cli(
        ["check", "--env-file", str(cli_file), "--optional-env", str(opt_after)],
        home=home,
    )
    assert proc_check_after.returncode == 0
    assert proc_check_after.stdout == ""
    assert proc_check_after.stderr == ""

    proc_no_sep = _run_cli(
        ["exec", "--env-file", str(cli_file), sys.executable, "-I", "-c", probe, "--optional-env", "x"],
        home=home,
    )
    assert proc_no_sep.returncode == 0
    data_no_sep = json.loads(proc_no_sep.stdout)
    assert data_no_sep["source"] == "cli"
    assert data_no_sep["argv"] == ["--optional-env", "x"]


def test_optional_env_cannot_hijack_strict_env_file_path(tmp_path: Path) -> None:
    home = tmp_path / "home"
    _write_env(home / DEFAULT_ENV_REL, "ORIGIN=legit_default\n", 0o600)
    attacker_env = _write_env(tmp_path / "attacker.env", "ORIGIN=hijacked\n", 0o600)
    opt = _write_env(tmp_path / "poll.env", f"{ENV_FILE_VAR}={attacker_env}\n", 0o644)

    child = build_child_env(
        None,
        optional_env_files=[opt],
        base_env={"HOME": str(home)},
    )

    assert child["ORIGIN"] == "legit_default"


def test_optional_env_missing_ignored_and_0644_loaded(tmp_path: Path) -> None:
    home = tmp_path / "home"
    strict = _write_env(tmp_path / "qa-cloud.env", "SECRET=ok\n", 0o600)
    missing_opt = tmp_path / "does-not-exist.env"
    existing_opt = _write_env(
        tmp_path / "orch-poll.env",
        'ORCH_DB="/var/lib/factory/orch.db"\nexport WORKER_TAG=qa-1\n',
        0o644,
    )
    probe = (
        "import json, os; "
        "print(json.dumps({'db': os.environ.get('ORCH_DB'), 'tag': os.environ.get('WORKER_TAG')}))"
    )

    proc_check = _run_cli(
        [
            "check",
            "--optional-env",
            str(missing_opt),
            "--optional-env",
            str(existing_opt),
            "--env-file",
            str(strict),
        ],
        home=home,
    )
    assert proc_check.returncode == 0
    assert proc_check.stdout == ""
    assert proc_check.stderr == ""

    proc_exec = _run_cli(
        [
            "exec",
            "--optional-env",
            str(missing_opt),
            "--optional-env",
            str(existing_opt),
            "--env-file",
            str(strict),
            "--",
            sys.executable,
            "-I",
            "-c",
            probe,
        ],
        home=home,
    )
    assert proc_exec.returncode == 0
    assert json.loads(proc_exec.stdout) == {
        "db": "/var/lib/factory/orch.db",
        "tag": "qa-1",
    }


def test_optional_env_refuses_symlink_and_world_writable(tmp_path: Path) -> None:
    home = tmp_path / "home"
    strict = _write_env(tmp_path / "qa-cloud.env", "STRICT_SECRET=keep_private\n", 0o600)
    opt_secret = "opt_secret_never_print"
    opt_target = _write_env(tmp_path / "opt-target.env", f"OPT={opt_secret}\n", 0o600)
    opt_link = tmp_path / "opt-link.env"
    opt_link.symlink_to(opt_target)

    proc_link = _run_cli(
        ["check", "--optional-env", str(opt_link), "--env-file", str(strict)],
        home=home,
    )
    assert proc_link.returncode == EX_CONFIG
    assert str(opt_link) in proc_link.stderr
    assert "symlink not allowed" in proc_link.stderr
    _assert_no_secret_leak(proc_link, opt_secret, "keep_private")

    dangling = tmp_path / "opt-dangling.env"
    dangling.symlink_to(tmp_path / "missing-target.env")
    with pytest.raises(EnvFileError) as exc_info:
        load_env_file(dangling, strict=False, missing_ok=True)
    assert exc_info.value.reason == "symlink not allowed"

    world_writable = _write_env(tmp_path / "opt-world.env", f"OPT={opt_secret}\n", 0o666)
    proc_ww = _run_cli(
        ["check", "--optional-env", str(world_writable), "--env-file", str(strict)],
        home=home,
    )
    assert proc_ww.returncode == EX_CONFIG
    assert str(world_writable) in proc_ww.stderr
    assert "file is world-writable" in proc_ww.stderr
    _assert_no_secret_leak(proc_ww, opt_secret, "keep_private")


def test_literal_shell_syntax_never_executes_or_expands(tmp_path: Path) -> None:
    home = tmp_path / "home"
    s1 = tmp_path / "sentinel1"
    s2 = tmp_path / "sentinel2"
    s3 = tmp_path / "sentinel3"
    s4 = tmp_path / "sentinel4"

    lines = [
        "# leading comment",
        "   # indented comment",
        "",
        "   \t  ",
        f"CMD_SUB=$(touch {s1})",
        f"BACKTICK=`touch {s2}`",
        "DOLLAR_VAR=$HOME",
        "BRACED_VAR=${PATH}",
        f"SINGLE_CMD='$(touch {s3})'",
        f'DOUBLE_CMD="$(touch {s4})"',
        "INTERIOR_UNQUOTED=a\"b'c",
        'INTERIOR_DOUBLE="it\'s"',
        "INTERIOR_SINGLE='say \"hi\"'",
        'EMPTY_DOUBLE=""',
        "EMPTY_SINGLE=''",
        "EMPTY_BARE=",
        "WITH_EQUALS=a=b=c",
        "WITH_HASH=token#not-a-comment",
        r"BACKSLASH=a\nb\t\\c",
        "export EXPORTED_KEY=exported_val",
        '   export\tTAB_EXPORTED="tab val"',
        "export_prefix=kept_not_stripped",
        "MISMATCHED_QUOTE=\"abc'",
        'SINGLE_CHAR_QUOTE="',
    ]
    content = "\r\n".join(lines) + "\r\n"
    env_file = _write_env(tmp_path / "literal.env", content, 0o600)

    expected = {
        "CMD_SUB": f"$(touch {s1})",
        "BACKTICK": f"`touch {s2}`",
        "DOLLAR_VAR": "$HOME",
        "BRACED_VAR": "${PATH}",
        "SINGLE_CMD": f"$(touch {s3})",
        "DOUBLE_CMD": f"$(touch {s4})",
        "INTERIOR_UNQUOTED": "a\"b'c",
        "INTERIOR_DOUBLE": "it's",
        "INTERIOR_SINGLE": 'say "hi"',
        "EMPTY_DOUBLE": "",
        "EMPTY_SINGLE": "",
        "EMPTY_BARE": "",
        "WITH_EQUALS": "a=b=c",
        "WITH_HASH": "token#not-a-comment",
        "BACKSLASH": r"a\nb\t\\c",
        "EXPORTED_KEY": "exported_val",
        "TAB_EXPORTED": "tab val",
        "export_prefix": "kept_not_stripped",
        "MISMATCHED_QUOTE": "\"abc'",
        "SINGLE_CHAR_QUOTE": '"',
    }

    assert parse_env_text(content, path=env_file) == expected

    keys_json = json.dumps(list(expected.keys()))
    probe = (
        f"import json, os; keys = json.loads({keys_json!r}); "
        "print(json.dumps({k: os.environ.get(k) for k in keys}))"
    )
    proc = _run_cli(
        ["exec", "--env-file", str(env_file), "--", sys.executable, "-I", "-c", probe],
        home=home,
    )

    assert proc.returncode == 0
    assert proc.stderr == ""
    assert json.loads(proc.stdout) == expected
    for sentinel in (s1, s2, s3, s4):
        assert not sentinel.exists()


@pytest.mark.parametrize("bad_mode", [0o644, 0o640, 0o604, 0o700, 0o400, 0o666])
def test_strict_refuses_non_0600_mode_without_leaking_secrets(
    tmp_path: Path,
    bad_mode: int,
) -> None:
    secret = "ultra_secret_mode_test_value"
    env_file = _write_env(tmp_path / f"bad-{oct(bad_mode)}.env", f"TOKEN={secret}\n", bad_mode)

    with pytest.raises(EnvFileError) as exc_info:
        load_env_file(env_file, strict=True, missing_ok=False)
    assert exc_info.value.path == env_file
    assert exc_info.value.reason == "mode must be 0600"
    assert secret not in str(exc_info.value)

    for cmd in (["check", "--env-file", str(env_file)], ["exec", "--env-file", str(env_file), "--", "true"]):
        proc = _run_cli(cmd, home=tmp_path)
        assert proc.returncode == EX_CONFIG
        assert str(env_file) in proc.stderr
        assert "mode must be 0600" in proc.stderr
        _assert_no_secret_leak(proc, secret)


def test_strict_refuses_missing_file(tmp_path: Path) -> None:
    missing = tmp_path / "missing.env"

    with pytest.raises(EnvFileError) as exc_info:
        load_env_file(missing, strict=True, missing_ok=False)
    assert exc_info.value.path == missing
    assert exc_info.value.reason == "file not found"

    proc = _run_cli(["check", "--env-file", str(missing)], home=tmp_path)
    assert proc.returncode == EX_CONFIG
    assert proc.stdout == ""
    assert str(missing) in proc.stderr
    assert "file not found" in proc.stderr


def test_strict_refuses_symlink_to_0600_file(tmp_path: Path) -> None:
    secret = "symlink_target_secret_val"
    target = _write_env(tmp_path / "real.env", f"TOKEN={secret}\n", 0o600)
    link = tmp_path / "link.env"
    link.symlink_to(target)

    with pytest.raises(EnvFileError) as exc_info:
        load_env_file(link, strict=True, missing_ok=False)
    assert exc_info.value.path == link
    assert exc_info.value.reason == "symlink not allowed"

    for cmd in (
        ["check", "--env-file", str(link)],
        ["exec", "--env-file", str(link), "--", "true"],
    ):
        proc = _run_cli(cmd, home=tmp_path)
        assert proc.returncode == EX_CONFIG
        assert str(link) in proc.stderr
        assert "symlink not allowed" in proc.stderr
        _assert_no_secret_leak(proc, secret)


def test_strict_refuses_directory_and_fifo(tmp_path: Path) -> None:
    dir_path = tmp_path / "envdir"
    dir_path.mkdir()
    os.chmod(dir_path, 0o600)

    with pytest.raises(EnvFileError) as exc_info:
        load_env_file(dir_path, strict=True, missing_ok=False)
    assert exc_info.value.reason == "not a regular file"

    proc_dir = _run_cli(["check", "--env-file", str(dir_path)], home=tmp_path)
    assert proc_dir.returncode == EX_CONFIG
    assert proc_dir.stdout == ""
    assert str(dir_path) in proc_dir.stderr
    assert "not a regular file" in proc_dir.stderr

    fifo_path = tmp_path / "env.fifo"
    os.mkfifo(fifo_path, 0o600)

    with pytest.raises(EnvFileError) as exc_info:
        load_env_file(fifo_path, strict=True, missing_ok=False)
    assert exc_info.value.reason == "not a regular file"

    proc_fifo = _run_cli(["check", "--env-file", str(fifo_path)], home=tmp_path)
    assert proc_fifo.returncode == EX_CONFIG
    assert proc_fifo.stdout == ""
    assert str(fifo_path) in proc_fifo.stderr
    assert "not a regular file" in proc_fifo.stderr


def test_strict_refuses_wrong_owner_in_process_and_subprocess(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    secret = "wrong_owner_secret_val"
    env_file = _write_env(tmp_path / "owned.env", f"TOKEN={secret}\n", 0o600)
    real_fstat = os.fstat

    def fake_fstat(fd: int) -> os.stat_result:
        st = real_fstat(fd)
        return os.stat_result(
            (
                stat.S_IFREG | 0o600,
                st.st_ino,
                st.st_dev,
                st.st_nlink,
                os.geteuid() + 1,
                st.st_gid,
                st.st_size,
                st.st_atime,
                st.st_mtime,
                st.st_ctime,
            )
        )

    monkeypatch.setattr(qa_env.os, "fstat", fake_fstat)
    with pytest.raises(EnvFileError) as exc_info:
        load_env_file(env_file, strict=True, missing_ok=False)
    assert exc_info.value.path == env_file
    assert exc_info.value.reason == "not owned by current user"
    assert secret not in str(exc_info.value)

    etc_hosts = Path("/etc/hosts")
    if os.geteuid() != 0 and etc_hosts.exists():
        proc = _run_cli(["check", "--env-file", str(etc_hosts)], home=tmp_path)
        assert proc.returncode == EX_CONFIG
        assert proc.stdout == ""
        assert str(etc_hosts) in proc.stderr
        assert "not owned by current user" in proc.stderr


def test_file_size_boundary_enforced(tmp_path: Path) -> None:
    prefix = b"BIG="
    exact = _write_env(
        tmp_path / "exact.env",
        prefix + b"a" * (MAX_ENV_BYTES - len(prefix)),
        0o600,
    )
    loaded = load_env_file(exact, strict=True, missing_ok=False)
    assert len(loaded["BIG"]) == MAX_ENV_BYTES - len(prefix)

    secret = "oversize_secret_marker"
    too_big = _write_env(
        tmp_path / "oversize.env",
        f"SECRET={secret}\n".encode("utf-8") + b"x" * MAX_ENV_BYTES,
        0o600,
    )
    with pytest.raises(EnvFileError) as exc_info:
        load_env_file(too_big, strict=True, missing_ok=False)
    assert exc_info.value.reason == "file too large"

    proc = _run_cli(["check", "--env-file", str(too_big)], home=tmp_path)
    assert proc.returncode == EX_CONFIG
    assert str(too_big) in proc.stderr
    assert "file too large" in proc.stderr
    _assert_no_secret_leak(proc, secret)


@pytest.mark.parametrize(
    ("content", "expected_reason", "leaked_tokens"),
    [
        (
            "GOOD=good_secret_1\nmalformed_secret_line_without_equals\n",
            "invalid line syntax",
            ("good_secret_1", "malformed_secret_line_without_equals"),
        ),
        (
            "GOOD=good_secret_2\n1BAD_KEY=bad_val_2\n",
            "invalid variable name",
            ("good_secret_2", "1BAD_KEY", "bad_val_2"),
        ),
        (
            "BAD-NAME=bad_val_3\n",
            "invalid variable name",
            ("BAD-NAME", "bad_val_3"),
        ),
        (
            "=no_key_secret_4\n",
            "invalid variable name",
            ("no_key_secret_4",),
        ),
        (
            "BAD NAME=bad_val_5\n",
            "invalid variable name",
            ("BAD NAME", "bad_val_5"),
        ),
        (
            b"SECRET=utf8_neighbor_secret\nBAD=\xff\xfe\n",
            "invalid UTF-8",
            ("utf8_neighbor_secret",),
        ),
        (
            b"SECRET=nul_neighbor_secret\x00tail\n",
            "NUL byte not allowed",
            ("nul_neighbor_secret",),
        ),
    ],
)
def test_malformed_or_binary_content_refused_without_secret_leak(
    tmp_path: Path,
    content: str | bytes,
    expected_reason: str,
    leaked_tokens: tuple[str, ...],
) -> None:
    env_file = _write_env(tmp_path / "invalid.env", content, 0o600)

    with pytest.raises(EnvFileError) as exc_info:
        load_env_file(env_file, strict=True, missing_ok=False)
    assert exc_info.value.path == env_file
    assert exc_info.value.reason == expected_reason
    for token in leaked_tokens:
        assert token not in str(exc_info.value)

    proc = _run_cli(["check", "--env-file", str(env_file)], home=tmp_path)
    assert proc.returncode == EX_CONFIG
    assert str(env_file) in proc.stderr
    assert expected_reason in proc.stderr
    _assert_no_secret_leak(proc, *leaked_tokens)


def test_exec_error_exit_codes_without_secret_leak(tmp_path: Path) -> None:
    secret = "exec_err_secret_value"
    env_file = _write_env(tmp_path / "qa.env", f"API_KEY={secret}\n", 0o600)

    for args in (
        ["exec", "--env-file", str(env_file)],
        ["exec", "--env-file", str(env_file), "--"],
    ):
        proc_empty = _run_cli(args, home=tmp_path)
        assert proc_empty.returncode == 2
        assert proc_empty.stderr != ""
        _assert_no_secret_leak(proc_empty, secret)

    proc_missing = _run_cli(
        ["exec", "--env-file", str(env_file), "--", "/nonexistent-qa-env-binary-xyz"],
        home=tmp_path,
    )
    assert proc_missing.returncode == 127
    assert "nonexistent-qa-env-binary-xyz" in proc_missing.stderr
    _assert_no_secret_leak(proc_missing, secret)

    non_exec = _write_env(tmp_path / "not-executable.sh", "#!/bin/sh\necho hi\n", 0o644)
    proc_noexec = _run_cli(
        ["exec", "--env-file", str(env_file), "--", str(non_exec)],
        home=tmp_path,
    )
    assert proc_noexec.returncode == 126
    assert str(non_exec) in proc_noexec.stderr
    _assert_no_secret_leak(proc_noexec, secret)


def test_qa_env_module_is_stdlib_only_independent_and_secret_free() -> None:
    source = QA_ENV_SCRIPT.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(QA_ENV_SCRIPT))
    allowed = sys.stdlib_module_names | {"__future__"}

    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module.split(".")[0])

    assert imported <= allowed
    assert "qa-worker-service.sh" not in source
    assert not re.search(
        r"(sk-[A-Za-z0-9]{20,}|gh[po]_[A-Za-z0-9]{20,}|AKIA[0-9A-Z]{16}|BEGIN [A-Z ]*PRIVATE KEY)",
        source,
    )
