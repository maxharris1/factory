from __future__ import annotations

import argparse
import errno
import os
import re
import stat
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path

EX_CONFIG = 78
ENV_FILE_VAR = "ORCH_QA_CLOUD_ENV_FILE"
DEFAULT_ENV_REL = Path(".config") / "factory" / "qa-cloud.env"
DEFAULT_STATE_REL = Path(".local") / "state" / "factory"
MAX_ENV_BYTES = 1024 * 1024

_KEY_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")

_OPEN_ERRNO_REASONS: dict[int, str] = {
    errno.ELOOP: "symlink not allowed",
    errno.EISDIR: "not a regular file",
    errno.ENXIO: "not a regular file",
    errno.EOPNOTSUPP: "not a regular file",
}


class EnvFileError(Exception):
    def __init__(self, path: Path | str, reason: str) -> None:
        self.path = Path(path)
        self.reason = reason
        super().__init__(f"{self.path}: {self.reason}")


def _home_dir(env: Mapping[str, str]) -> Path:
    return Path(env["HOME"]) if env.get("HOME") else Path.home()


def _expand_path(raw: Path | str, env: Mapping[str, str]) -> Path:
    text = os.fspath(raw)
    if text == "~":
        return _home_dir(env)
    if text.startswith("~/"):
        return _home_dir(env) / text[2:]
    return Path(text).expanduser()


def default_env_path(environ: Mapping[str, str] | None = None) -> Path:
    env = os.environ if environ is None else environ
    override = env.get(ENV_FILE_VAR)
    if override:
        return _expand_path(override, env)
    return _home_dir(env) / DEFAULT_ENV_REL


def _resolve_strict_path(env_file: Path | str | None, env: Mapping[str, str]) -> Path:
    if env_file is not None:
        return _expand_path(env_file, env)
    return default_env_path(env)


def default_orch_db(environ: Mapping[str, str] | None = None) -> str:
    env = os.environ if environ is None else environ
    state_dir = env.get("ORCH_STATE_DIR")
    if state_dir:
        return str(Path(state_dir) / "orch.db")
    return str(_home_dir(env) / DEFAULT_STATE_REL / "orch.db")


def parse_env_text(text: str, *, path: Path) -> dict[str, str]:
    if "\x00" in text:
        raise EnvFileError(path, "NUL byte not allowed")

    values: dict[str, str] = {}
    for raw_line in text.split("\n"):
        line = raw_line.rstrip("\r")
        if not line.strip() or line.lstrip().startswith("#"):
            continue

        body = line.lstrip(" \t")
        if body.startswith("export") and len(body) > 6 and body[6] in (" ", "\t"):
            body = body[6:].lstrip(" \t")

        if "=" not in body:
            raise EnvFileError(path, "invalid line syntax")

        key, raw_val = body.split("=", 1)
        if not _KEY_RE.fullmatch(key):
            raise EnvFileError(path, "invalid variable name")

        if len(raw_val) >= 2 and raw_val[0] == raw_val[-1] and raw_val[0] in ("'", '"'):
            values[key] = raw_val[1:-1]
        else:
            values[key] = raw_val

    return values


def load_env_file(
    path: Path | str,
    *,
    strict: bool = True,
    missing_ok: bool = False,
) -> dict[str, str]:
    file_path = Path(path)
    flags = (
        os.O_RDONLY
        | os.O_NOFOLLOW
        | getattr(os, "O_NONBLOCK", 0)
        | getattr(os, "O_CLOEXEC", 0)
    )
    try:
        fd = os.open(file_path, flags)
    except FileNotFoundError:
        if missing_ok:
            return {}
        raise EnvFileError(file_path, "file not found") from None
    except OSError as exc:
        reason = _OPEN_ERRNO_REASONS.get(exc.errno or 0, "cannot open file")
        raise EnvFileError(file_path, reason) from None

    try:
        try:
            info = os.fstat(fd)
        except OSError:
            raise EnvFileError(file_path, "cannot read file") from None

        if not stat.S_ISREG(info.st_mode):
            raise EnvFileError(file_path, "not a regular file")
        if info.st_uid != os.geteuid():
            raise EnvFileError(file_path, "not owned by current user")
        if strict and stat.S_IMODE(info.st_mode) != 0o600:
            raise EnvFileError(file_path, "mode must be 0600")
        if not strict and (info.st_mode & stat.S_IWOTH):
            raise EnvFileError(file_path, "file is world-writable")
        if info.st_size > MAX_ENV_BYTES:
            raise EnvFileError(file_path, "file too large")

        try:
            stream = os.fdopen(fd, "rb")
            fd = -1
            with stream:
                raw = stream.read(MAX_ENV_BYTES + 1)
        except OSError:
            raise EnvFileError(file_path, "cannot read file") from None

        if len(raw) > MAX_ENV_BYTES:
            raise EnvFileError(file_path, "file too large")
    finally:
        if fd >= 0:
            os.close(fd)

    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise EnvFileError(file_path, "invalid UTF-8") from None

    return parse_env_text(text, path=file_path)


def build_child_env(
    env_file: Path | str | None = None,
    *,
    optional_env_files: Sequence[Path | str] = (),
    base_env: Mapping[str, str] | None = None,
) -> dict[str, str]:
    base = dict(os.environ if base_env is None else base_env)
    child_env = dict(base)
    for opt in optional_env_files:
        child_env.update(load_env_file(_expand_path(opt, base), strict=False, missing_ok=True))

    strict_path = _resolve_strict_path(env_file, base)
    child_env.update(load_env_file(strict_path, strict=True, missing_ok=False))
    child_env["PYTHONUNBUFFERED"] = "1"
    if not child_env.get("ORCH_DB"):
        child_env["ORCH_DB"] = default_orch_db(child_env)
    return child_env


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="qa_env",
        description="Validate or load a mode-0600 QA cloud env file without shell evaluation.",
    )
    parser.add_argument("--env-file", dest="env_file", default=None)
    parser.add_argument(
        "--optional-env",
        dest="optional_env",
        action="append",
        default=[],
    )
    subparsers = parser.add_subparsers(dest="subcommand", required=True)

    check_parser = subparsers.add_parser("check")
    check_parser.add_argument("--env-file", dest="sub_env_file", default=None)
    check_parser.add_argument(
        "--optional-env",
        dest="sub_optional_env",
        action="append",
        default=[],
    )

    exec_parser = subparsers.add_parser("exec")
    exec_parser.add_argument("--env-file", dest="sub_env_file", default=None)
    exec_parser.add_argument(
        "--optional-env",
        dest="sub_optional_env",
        action="append",
        default=[],
    )
    exec_parser.add_argument("command", nargs=argparse.REMAINDER)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    env_file = args.sub_env_file if args.sub_env_file is not None else args.env_file
    optional_env_files = [*args.optional_env, *args.sub_optional_env]

    if args.subcommand == "check":
        try:
            for opt in optional_env_files:
                load_env_file(_expand_path(opt, os.environ), strict=False, missing_ok=True)
            strict_path = _resolve_strict_path(env_file, os.environ)
            load_env_file(strict_path, strict=True, missing_ok=False)
        except EnvFileError as exc:
            print(f"qa_env: {exc}", file=sys.stderr)
            return EX_CONFIG
        return 0

    cmd = list(args.command)
    if cmd and cmd[0] == "--":
        cmd = cmd[1:]
    if not cmd:
        print(
            "usage: qa_env exec [--env-file PATH] [--optional-env PATH ...] -- COMMAND [ARG ...]",
            file=sys.stderr,
        )
        return 2

    try:
        child_env = build_child_env(env_file, optional_env_files=optional_env_files)
    except EnvFileError as exc:
        print(f"qa_env: {exc}", file=sys.stderr)
        return EX_CONFIG

    try:
        os.execvpe(cmd[0], cmd, child_env)
    except OSError as exc:
        print(
            f"qa_env: cannot exec {cmd[0]}: {exc.strerror or 'exec failed'}",
            file=sys.stderr,
        )
        return 127 if exc.errno == errno.ENOENT else 126


if __name__ == "__main__":
    raise SystemExit(main())
