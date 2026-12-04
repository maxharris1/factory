"""Private orch_host secret vault and SSH stdin fan-out for API-key and endpoint accounts.

Secrets never enter machines.yml, status.json, audit logs, or SSH argv.
Authoritative copies live under ``<state_dir>/account-secrets/<account>.secret``
(mode 0600 on orch_host) and are pushed over SSH stdin into
``<account_home>/secret`` (mode 0600) on each target worker device.
"""

from __future__ import annotations

import os
import posixpath
import shlex
import stat
import tempfile
from collections.abc import Mapping, Sequence
from pathlib import Path
from types import MappingProxyType

from lib import account_doctor
from lib.machines_yml import ACCOUNT_ID, Device, MachinesConfig
from lib.remote import _UNTRACE, ByteTransport, _login

VAULT_ENV = "ORCH_ACCOUNT_VAULT"
SECRET_FILE = "secret"
MAX_SECRET_BYTES = 4096
PUSH_TIMEOUT_SECONDS = 30.0

SECRET_ENV_BY_HARNESS: Mapping[str, str] = MappingProxyType({
    "claude": "ANTHROPIC_API_KEY",
    "codex": "OPENAI_API_KEY",
    "cursor": "CURSOR_API_KEY",
    "gemini": "GEMINI_API_KEY",
})

BASE_URL_ENV_BY_HARNESS: Mapping[str, str] = MappingProxyType({
    "claude": "ANTHROPIC_BASE_URL",
    "codex": "OPENAI_BASE_URL",
    "cursor": "OPENAI_BASE_URL",
    "gemini": "GOOGLE_GEMINI_BASE_URL",
})


class VaultError(ValueError):
    """Invalid secret or account id; message never includes secret material."""


def vault_root_of(environ: Mapping[str, str] | None = None) -> Path:
    env = os.environ if environ is None else environ
    if env.get(VAULT_ENV):
        return Path(env[VAULT_ENV]).expanduser()
    home = env.get("HOME") or str(Path.home())
    state = env.get("ORCH_STATE_DIR") or f"{home}/.local/state/factory"
    return Path(state) / "account-secrets"


def secret_path(vault_root: Path, account_id: str) -> Path:
    if not isinstance(account_id, str) or ACCOUNT_ID.fullmatch(account_id) is None:
        raise VaultError("invalid account id")
    return vault_root / f"{account_id}.{SECRET_FILE}"


def validate_secret(raw: bytes) -> bytes:
    cleaned = raw.strip()
    if not cleaned or len(cleaned) > MAX_SECRET_BYTES:
        raise VaultError("secret must be 1-4096 bytes")
    if any(b < 0x20 or b == 0x7F for b in cleaned):
        raise VaultError("secret must not contain control characters or newlines")
    return cleaned


def store_secret(vault_root: Path, account_id: str, raw: bytes) -> Path:
    """Persist secret atomically at mode 0600 inside a mode 0700 vault_root."""
    data = validate_secret(raw)
    vault_root.mkdir(parents=True, exist_ok=True)
    os.chmod(vault_root, 0o700)
    target = secret_path(vault_root, account_id)
    fd, tmp = tempfile.mkstemp(dir=vault_root, prefix=f".{target.name}.")
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, target)
    except BaseException:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
        raise
    return target


def read_secret(vault_root: Path, account_id: str) -> bytes | None:
    target = secret_path(vault_root, account_id)
    try:
        info = os.lstat(target)
    except FileNotFoundError:
        return None
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
        return None
    try:
        data = target.read_bytes()
    except OSError:
        return None
    return data if 0 < len(data) <= MAX_SECRET_BYTES else None


def delete_secret(vault_root: Path, account_id: str) -> bool:
    target = secret_path(vault_root, account_id)
    try:
        target.unlink()
        return True
    except FileNotFoundError:
        return False


def remote_secret_path(account_home: str) -> str:
    return posixpath.join(account_home, SECRET_FILE)


def push_secret_script(account_home: str) -> str:
    """Device-side secret write: arrives on stdin, never argv, written mode 0600."""
    target = remote_secret_path(account_home)
    inner = (
        f"{_UNTRACE}umask 077 && d={shlex.quote(account_home)} && "
        'mkdir -p "$d" && chmod 700 "$d" && '
        f't="$d/.{SECRET_FILE}.$$" && cat >"$t" && chmod 600 "$t" && '
        f'mv -f "$t" {shlex.quote(target)}'
    )
    return _login(inner, "orch-account-secret-push", ())


def remove_secret_script(account_home: str) -> str:
    target = remote_secret_path(account_home)
    return _login(f"{_UNTRACE}rm -f -- {shlex.quote(target)}", "orch-account-secret-rm", ())


def reset_auth_script(account_home: str) -> str:
    """Safely wipe auth state inside an isolated account folder without touching symlinks or bot home."""
    # Only removes known auth files/dirs inside <account_home>; never follows symlinks.
    inner = (
        f"{_UNTRACE}d={shlex.quote(account_home)}; "
        '[ -d "$d" ] || exit 0; '
        'rm -f -- "$d/.credentials.json" "$d/auth.json" "$d/secret" '
        '"$d/.config/cursor/auth.json" "$d/.cursor/auth.json"; '
        'rm -rf -- "$d/.config/cursor" "$d/.gemini/oauth_creds.json" "$d/.gemini/google_accounts.json"; '
        "exit 0"
    )
    return _login(inner, "orch-account-reset-auth", ())


def push_secret(
    transport: ByteTransport,
    device: Device,
    harness: str,
    account_home: str,
    secret: bytes,
) -> bool:
    data = validate_secret(secret)
    if device.local:
        target = Path(account_home)
        target.mkdir(parents=True, exist_ok=True)
        os.chmod(target, 0o700)
        file_path = target / SECRET_FILE
        fd, tmp = tempfile.mkstemp(dir=target, prefix=f".{SECRET_FILE}.")
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
                handle.flush()
            os.replace(tmp, file_path)
        except BaseException:
            try:
                os.unlink(tmp)
            except FileNotFoundError:
                pass
            raise
        return True
    if account_doctor.no_ssh_path(device, harness) is not None:
        return False
    exchanged = transport.exchange(
        account_doctor.ssh_argv(device, harness, push_secret_script(account_home)),
        timeout=PUSH_TIMEOUT_SECONDS,
        input=data,
    )
    return not exchanged.timed_out and exchanged.code == 0


def fanout_account(
    vault_root: Path,
    config: MachinesConfig,
    transport: ByteTransport,
    account_id: str,
    *,
    devices: Sequence[str] | None = None,
) -> dict[str, bool]:
    """Push a vaulted secret to each declared (or selected) device for account_id."""
    account = config.account(account_id)
    if account is None:
        return {}
    secret = read_secret(vault_root, account_id)
    if secret is None:
        return {}
    targets = sorted(account.signed_in_on if devices is None else (set(devices) & account.signed_in_on))
    results: dict[str, bool] = {}
    for device_name in targets:
        device = config.device(device_name)
        if device is None:
            results[device_name] = False
            continue
        try:
            home = config.account_home(device_name, account.harness, account_id)
        except ValueError:
            results[device_name] = False
            continue
        if home is None:
            results[device_name] = False
            continue
        results[device_name] = push_secret(transport, device, account.harness, home, secret)
    return results


def fanout_device(
    vault_root: Path,
    config: MachinesConfig,
    transport: ByteTransport,
    device_name: str,
) -> dict[str, bool]:
    """Push every vaulted secret belonging to accounts declared on device_name."""
    results: dict[str, bool] = {}
    for account in config.accounts:
        if device_name not in account.signed_in_on:
            continue
        if read_secret(vault_root, account.id) is None:
            continue
        pushed = fanout_account(vault_root, config, transport, account.id, devices=(device_name,))
        if device_name in pushed:
            results[account.id] = pushed[device_name]
    return results


def endpoint_env(harness: str, endpoint: str) -> dict[str, str]:
    var = BASE_URL_ENV_BY_HARNESS.get(harness)
    return {var: endpoint} if var else {}
