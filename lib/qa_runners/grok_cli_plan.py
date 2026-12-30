from __future__ import annotations

import json
import math
import os
import re
import stat
import subprocess
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType
from typing import TypeGuard

from lib.qa_runners import Lane
from lib.qa_trial_profiles import ALIAS, PIN, PROVIDER_DEFAULT, environment_fingerprint
from lib.qa_trial_readiness import DEFAULT_MAX_AGE_SECONDS

__all__ = [
    "APPROVED_GIT_CONFIG_VARS",
    "CheckoutSpec",
    "ChildProfile",
    "Gate",
    "LISTING_ROW_KEYS",
    "LaunchPlan",
    "LaunchTarget",
    "MeasuredCheckout",
    "PROOF_KEYS",
    "PROVIDER",
    "PinRequest",
    "Refusal",
    "SUPPORTED_CLI_PARAMS",
    "child_env",
    "inspect_checkout",
    "parse_proof_json",
    "plan",
]

PROVIDER = "grok-cli"
PROOF_KEYS: frozenset[str] = frozenset(
    {
        "account",
        "observed_at",
        "personal",
        "cloud_eligible",
        "substitution_blocked",
        "paid_credits_blocked",
        "topups_blocked",
        "overages_blocked",
        "spend_blocked_until",
        "max_billable_seconds",
        "listing",
    }
)
LISTING_ROW_KEYS: frozenset[str] = frozenset({"model", "kind", "available", "included", "efforts", "speeds"})
SUPPORTED_CLI_PARAMS: frozenset[str] = frozenset({"effort", "speed"})
APPROVED_GIT_CONFIG_VARS: frozenset[str] = frozenset(
    {"GIT_CONFIG_GLOBAL", "XDG_CONFIG_HOME", "GIT_CONFIG_SYSTEM"}
)

_VALID_KINDS: frozenset[str] = frozenset({PIN, ALIAS, PROVIDER_DEFAULT})
_AUTO_SEGMENTS: frozenset[str] = frozenset({"auto", "default", "latest"})
_GROK_PIN_RE = re.compile(r"\Agrok-[a-z0-9]+(?:[._-][a-z0-9]+)*\Z")
_PARAM_VALUE_RE = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9._:-]{0,63}\Z")
_API_KEY_OVERRIDE_RE = re.compile(
    r"(?:^|_)API_?KEY(?:$|_)|^(?:XAI|GROK|CURSOR)_.*(?:KEY|TOKEN)",
    re.IGNORECASE,
)
_GIT_CONFIG_KEY_RE = re.compile(
    r"core\.(?:repositoryformatversion|filemode|bare|logallrefupdates|ignorecase|precomposeunicode"
    r"|fsmonitor|hookspath|commitgraph)"
    r"|extensions\.worktreeconfig|remote\.origin\.(?:url|fetch)"
    r"|branch\..+\.(?:remote|merge)|user\.(?:name|email)"
)
_PROTECTION_GATES: tuple[tuple[str, str], ...] = (
    ("personal", "not-personal"),
    ("cloud_eligible", "cloud-ineligible"),
    ("substitution_blocked", "substitution-risk"),
    ("paid_credits_blocked", "spend-unprotected"),
    ("topups_blocked", "spend-unprotected"),
    ("overages_blocked", "spend-unprotected"),
)


@dataclass(frozen=True)
class PinRequest:
    model: str | None
    effort: str | None = None
    speed: str | None = None


@dataclass(frozen=True)
class LaunchTarget:
    lane_id: str
    brief: str = field(repr=False)
    repo: str
    base_ref: str
    account: str
    environment_name: str
    approved: frozenset[str]
    cli_params: frozenset[str] = frozenset()
    smaller_brief: str | None = field(default=None, repr=False)


@dataclass(frozen=True)
class CheckoutSpec:
    checkout_dir: Path | str
    trusted_base: str
    head: str
    environment_name: str


@dataclass(frozen=True)
class MeasuredCheckout:
    cwd: str
    branch: str
    head: str
    trusted_base: str


@dataclass(frozen=True)
class ChildProfile:
    home: Path | str
    grok_home: Path | str
    approved_git_config: Mapping[str, Path | str] = MappingProxyType({})


@dataclass(frozen=True)
class LaunchPlan:
    lane: Lane
    account: str
    observed_at: int
    environment_fingerprint: str
    cwd: str
    branch: str
    head: str
    trusted_base: str
    env: tuple[tuple[str, str], ...]
    spend_start_before: int | None = None


@dataclass(frozen=True)
class Refusal:
    code: str
    field: str | None = None


Gate = Callable[[LaunchPlan], Refusal | None]


class _DuplicateKeyError(ValueError):
    pass


def _unique(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise _DuplicateKeyError("duplicate key")
        result[key] = value
    return result


def parse_proof_json(raw: str) -> dict[str, object] | Refusal:
    if not isinstance(raw, str):
        return Refusal("invalid-proof", "proof")
    try:
        parsed = json.loads(raw, object_pairs_hook=_unique)
    except _DuplicateKeyError:
        return Refusal("contradictory", "proof")
    except (ValueError, RecursionError):
        return Refusal("invalid-proof", "proof")
    if not isinstance(parsed, dict):
        return Refusal("invalid-proof", "proof")
    return parsed


def _non_empty_str(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _valid_param_values(value: object) -> bool:
    return isinstance(value, (list, tuple)) and all(
        isinstance(item, str) and bool(_PARAM_VALUE_RE.fullmatch(item)) for item in value
    )


def _target_issue(target: object) -> Refusal | None:
    if not isinstance(target, LaunchTarget):
        return Refusal("invalid-target", "target")
    for name in ("lane_id", "brief", "repo", "base_ref", "account", "environment_name"):
        if not _non_empty_str(getattr(target, name)):
            return Refusal("invalid-target", name)
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]*/(?!\.{1,2}$)[A-Za-z0-9_.-]+", target.repo):
        return Refusal("invalid-target", "repo")
    if not isinstance(target.approved, (frozenset, set)) or not all(
        isinstance(item, str) for item in target.approved
    ):
        return Refusal("invalid-target", "approved")
    if not isinstance(target.cli_params, (frozenset, set)) or not (
        target.cli_params <= SUPPORTED_CLI_PARAMS
    ):
        return Refusal("invalid-target", "cli_params")
    return None


@dataclass(frozen=True)
class _ListingRow:
    model: str
    kind: str
    available: bool
    included: bool
    efforts: frozenset[str]
    speeds: frozenset[str]


@dataclass(frozen=True)
class _ValidatedProof:
    observed_at: int
    listing_by_name: dict[str, _ListingRow]
    spend_start_before: int | None


def _parse_listing_row(row: object) -> _ListingRow | None:
    if not isinstance(row, Mapping) or set(row) != LISTING_ROW_KEYS:
        return None
    model = row["model"]
    kind = row["kind"]
    available = row["available"]
    included = row["included"]
    efforts = row["efforts"]
    speeds = row["speeds"]
    if not (
        _non_empty_str(model)
        and isinstance(kind, str)
        and kind in _VALID_KINDS
        and type(available) is bool
        and type(included) is bool
        and _valid_param_values(efforts)
        and _valid_param_values(speeds)
    ):
        return None
    return _ListingRow(
        model=model,
        kind=kind,
        available=available,
        included=included,
        efforts=frozenset(efforts),
        speeds=frozenset(speeds),
    )


def _proof_issue(
    proof: object,
    target: LaunchTarget,
    now: int | float,
    saved_account: str | None = None,
) -> _ValidatedProof | Refusal:
    if type(now) not in (int, float) or not math.isfinite(now):
        return Refusal("invalid-proof", "now")
    if not isinstance(proof, Mapping) or not proof:
        return Refusal("invalid-proof", "proof")
    if set(proof) - PROOF_KEYS:
        return Refusal("invalid-proof", "proof")
    if "account" not in proof or not _non_empty_str(proof["account"]):
        return Refusal("invalid-proof", "account")
    if "observed_at" not in proof:
        return Refusal("invalid-proof", "observed_at")
    listing = proof.get("listing")
    if "listing" not in proof or not isinstance(listing, (list, tuple)):
        return Refusal("invalid-proof", "listing")
    parsed_rows: list[_ListingRow] = []
    for raw_row in listing:
        parsed = _parse_listing_row(raw_row)
        if parsed is None:
            return Refusal("invalid-proof", "listing")
        parsed_rows.append(parsed)

    if proof["account"] != target.account:
        return Refusal("wrong-account", "account")

    observed_at = proof["observed_at"]
    if type(observed_at) is not int or not (0 <= now - observed_at <= DEFAULT_MAX_AGE_SECONDS):
        return Refusal("stale", "observed_at")

    for field_name, code in _PROTECTION_GATES:
        if proof.get(field_name) is not True:
            return Refusal(code, field_name)

    # A temporary block must cover the whole hosted billing window, including
    # startup and settlement. A local process timeout cannot establish that bound.
    start_before = None
    if "spend_blocked_until" in proof or "max_billable_seconds" in proof:
        until = proof.get("spend_blocked_until")
        bound = proof.get("max_billable_seconds")
        if type(until) is not int or not 0 < until <= 253402300799:
            return Refusal("invalid-proof", "spend_blocked_until")
        if type(bound) is not int or bound <= 0:
            return Refusal("invalid-proof", "max_billable_seconds")
        start_before = until - bound
        # The cutoff bars new sends. The account that already sent must stay recoverable.
        if now >= start_before and target.account != saved_account:
            return Refusal("spend-unprotected", "spend_blocked_until")

    by_name: dict[str, _ListingRow] = {}
    for row in parsed_rows:
        if row.model in by_name:
            return Refusal("contradictory", "listing")
        if row.included and row.kind != PIN:
            return Refusal("contradictory", "listing")
        by_name[row.model] = row
    return _ValidatedProof(observed_at=observed_at, listing_by_name=by_name, spend_start_before=start_before)


def _pin_issue(
    request: object,
    listing_by_name: Mapping[str, _ListingRow],
    target: LaunchTarget,
) -> tuple[str, tuple[tuple[str, str], ...]] | Refusal:
    if not isinstance(request, PinRequest):
        return Refusal("missing-pin", "model")
    model = request.model
    if not isinstance(model, str) or not model.strip():
        return Refusal("missing-pin", "model")
    segments = set(re.split(r"[^a-z0-9]+", model.lower()))
    if segments & _AUTO_SEGMENTS:
        return Refusal("auto", "model")
    if not model.startswith("grok-"):
        return Refusal("non-grok", "model")
    if not _GROK_PIN_RE.fullmatch(model) or "unknown" in segments:
        return Refusal("unknown", "model")
    if model not in target.approved or model not in listing_by_name:
        return Refusal("unknown", "model")

    row = listing_by_name[model]
    if row.kind != PIN:
        return Refusal("substituted", "model")
    if not (row.available and row.included):
        return Refusal("not-included", "model")

    params: list[tuple[str, str]] = []
    for param_name, requested, supported in (
        ("effort", request.effort, row.efforts),
        ("speed", request.speed, row.speeds),
    ):
        if requested is None:
            continue
        if (
            param_name not in target.cli_params
            or not isinstance(requested, str)
            or requested not in supported
        ):
            return Refusal("unrepresentable", param_name)
        params.append((param_name, requested))
    return model, tuple(sorted(params))


def _git(root: Path, *args: str) -> str | None:
    try:
        result = subprocess.run(
            [
                "git", "-c", "core.fsmonitor=false", "-c", "core.hooksPath=/dev/null",
                "-c", "core.commitGraph=false", "-c", "core.ignoreCase=false", *args,
            ],
            cwd=root,
            env={
                "PATH": "/usr/bin:/bin",
                "GIT_CONFIG_NOSYSTEM": "1",
                "GIT_CONFIG_GLOBAL": os.devnull,
                "GIT_TERMINAL_PROMPT": "0",
                "GIT_OPTIONAL_LOCKS": "0",
                "GIT_NO_LAZY_FETCH": "1",
                "GIT_NO_REPLACE_OBJECTS": "1",
                "GIT_GRAFT_FILE": os.devnull,
                "GIT_CEILING_DIRECTORIES": str(root.parent),
                "GIT_ALLOW_PROTOCOL": "file:https:ssh" if args[0] == "ls-remote" else "",
            },
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=10,
            check=True,
        )
        return result.stdout.decode().removesuffix("\n")
    except (OSError, subprocess.SubprocessError, UnicodeDecodeError):
        return None


def _matches_repo(url: str, repo: str) -> bool:
    if re.search(r"[\s?#\\]", url):
        return False
    path = url.removesuffix("/").removesuffix(".git")
    if path.startswith(("/", "file:///")):
        return path.endswith("/" + repo)
    host = r"[A-Za-z0-9][A-Za-z0-9.-]*"
    ssh = rf"(?:[A-Za-z0-9_.-]+@)?{host}"
    prefix = rf"(?:https://{host}(?::[0-9]+)?/|ssh://{ssh}(?::[0-9]+)?/|{ssh}:)"
    return bool(re.fullmatch(prefix + re.escape(repo), path))


def _valid_branch(name: str) -> bool:
    return (
        len(name) <= 128 and name != "HEAD" and name.lower() != "unknown"
        and bool(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/-]*", name))
        and "//" not in name and ".." not in name and not name.endswith(("/", "."))
        and not any(part.startswith(".") or part.endswith(".lock") for part in name.split("/"))
    )


def _worktree_issue(root: Path, repo: str) -> Refusal | None:
    if (
        _git(root, "rev-parse", "--is-inside-work-tree") != "true"
        or _git(root, "rev-parse", "--show-toplevel") != str(root)
    ):
        return Refusal("checkout-unsafe", "checkout_dir")
    origin = _git(root, "config", "--local", "--get-all", "remote.origin.url")
    if (
        not origin or not _matches_repo(origin, repo)
        or _git(root, "remote", "get-url", "--all", "origin") != origin
    ):
        return Refusal("wrong-repo", "repo")
    keys = _git(root, "config", "--null", "--name-only", "--no-includes", "--list")
    if keys is None or any(key and not _GIT_CONFIG_KEY_RE.fullmatch(key) for key in keys.split("\0")):
        return Refusal("checkout-unsafe", "checkout_dir")
    # A gitlink can make status run a child Git with the nested checkout's own filters.
    index = _git(root, "ls-files", "--stage", "-v", "-z")
    if index is None or any(
        entry and not entry.startswith(("H 100644 ", "H 100755 ", "H 120000 ")) for entry in index.split("\0")
    ):
        return Refusal("checkout-unsafe", "checkout_dir")
    status = _git(
        root, "status", "--porcelain=v1", "--untracked-files=all", "--ignored=no", "--ignore-submodules=dirty"
    )
    if status is None:
        return Refusal("checkout-unsafe", "checkout_dir")
    if status:
        return Refusal("checkout-dirty", "checkout_dir")
    return None


def checkout_spec_issue(checkout: object) -> Refusal | None:
    """Return the refusal that the checkout's own fields earn, without reading the directory."""
    if checkout is None:
        return Refusal("missing-checkout", "checkout")
    if not isinstance(checkout, CheckoutSpec):
        return Refusal("invalid-checkout", "checkout")
    if not _non_empty_str(checkout.environment_name):
        return Refusal("environment-mismatch", "environment_name")
    for name in ("trusted_base", "head"):
        revision = getattr(checkout, name)
        if not isinstance(revision, str) or not re.fullmatch(r"[0-9a-f]{40}", revision):
            return Refusal("invalid-checkout", name)
    if not isinstance(checkout.checkout_dir, (Path, str)) or not checkout.checkout_dir:
        return Refusal("checkout-missing", "checkout_dir")
    return None


def _visible_ref(root: Path, repo: str, ref: str, env: Mapping[str, str] | None) -> str | None:
    # Only a host-approved Git config may be used to check a private GitHub ref.
    # Local checkout inspection stays isolated from user settings and custom helpers.
    if not env or "GIT_CONFIG_GLOBAL" not in env:
        return _git(root, "ls-remote", "--", "origin", ref)
    origin = _git(root, "config", "--local", "--get-all", "remote.origin.url")
    if not origin or origin.removesuffix(".git") != f"https://github.com/{repo}":
        return _git(root, "ls-remote", "--", "origin", ref)
    path = env["GIT_CONFIG_GLOBAL"]
    if _resolve_approved_git_config("GIT_CONFIG_GLOBAL", Path(path), path, root) != path:
        return None
    isolated = dict(env, GIT_ALLOW_PROTOCOL="https", GIT_TERMINAL_PROMPT="0")
    def read(*args: str) -> str:
        proc = subprocess.run(
            ["git", "-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false", "ls-remote", *args],
            cwd=root, env=isolated, stdin=subprocess.DEVNULL, capture_output=True, check=True, timeout=15,
        )
        return proc.stdout.decode().removesuffix("\n")
    try:
        if read("--get-url", "origin") != origin:
            return None
        return read("--", "origin", ref)
    except (OSError, UnicodeDecodeError, subprocess.SubprocessError):
        return None


def inspect_checkout(
    checkout: object, target: LaunchTarget, expected_fingerprint: str, *,
    profile: ChildProfile | None = None, environ: Mapping[str, str] | None = None,
) -> MeasuredCheckout | Refusal:
    issue = checkout_spec_issue(checkout)
    if issue is not None:
        return issue
    assert isinstance(checkout, CheckoutSpec)
    if (
        checkout.environment_name != target.environment_name
        or environment_fingerprint(PROVIDER, checkout.environment_name) != expected_fingerprint
    ):
        return Refusal("environment-mismatch", "environment_name")
    try:
        root = Path(checkout.checkout_dir).resolve(strict=True)
        if not root.is_dir():
            return Refusal("checkout-missing", "checkout_dir")
    except (OSError, ValueError, RuntimeError):
        return Refusal("checkout-missing", "checkout_dir")

    issue = _worktree_issue(root, target.repo)
    if issue is not None:
        return issue
    ref = _git(root, "symbolic-ref", "-q", "HEAD")
    if not ref or not ref.startswith("refs/heads/"):
        return Refusal("checkout-detached", "branch")
    branch = ref.removeprefix("refs/heads/")
    if not _valid_branch(branch) or branch in {"main", "master", target.base_ref.removeprefix("refs/heads/")}:
        return Refusal("checkout-non-disposable", "branch")

    for name in ("trusted_base", "head"):
        if _git(root, "cat-file", "-e", getattr(checkout, name) + "^{commit}") is None:
            return Refusal("missing-commit", name)
    head = _git(root, "rev-parse", "--verify", "HEAD^{commit}")
    if head != checkout.head:
        return Refusal("checkout-mismatched", "head")
    if _git(root, "merge-base", "--is-ancestor", checkout.trusted_base, "HEAD") is None:
        return Refusal("checkout-base-mismatch", "trusted_base")
    approved_env = None
    if isinstance(profile, ChildProfile) and profile.approved_git_config:
        env = child_env(profile, environ, checkout_cwd=root)
        if isinstance(env, Refusal):
            return env
        approved_env = dict(env)
    published = _visible_ref(root, target.repo, ref, approved_env)
    if published == "":
        return Refusal("checkout-unpublished", "branch")
    if published != f"{head}\t{ref}":
        return Refusal("checkout-stale", "head")
    if _git(root, "rev-parse", "--verify", f"refs/remotes/origin/{branch}^{{commit}}") != head:
        return Refusal("checkout-stale", "head")
    return MeasuredCheckout(str(root), branch, head, checkout.trusted_base)


def _is_encodable_str(value: object) -> TypeGuard[str]:
    if not isinstance(value, str):
        return False
    try:
        value.encode("utf-8")
        os.fsencode(value)
    except UnicodeEncodeError:
        return False
    return True


def _clean_abs_path(value: object) -> Path | None:
    if not isinstance(value, (Path, str)):
        return None
    raw = os.fspath(value)
    if not raw or not _is_encodable_str(raw) or any(ch in raw for ch in ("\x00", "\n", "\r")):
        return None
    path = Path(raw)
    if not path.is_absolute() or ".." in path.parts or path == Path("/"):
        return None
    return path


def _paths_overlap(left: Path, right: Path) -> bool:
    return left.is_relative_to(right) or right.is_relative_to(left)


def _validate_isolated_dir(value: object, field_name: str) -> Path | Refusal:
    path = _clean_abs_path(value)
    if path is None:
        return Refusal("profile-not-isolated", field_name)
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        st = None
    except OSError:
        return Refusal("profile-not-isolated", field_name)
    if st is not None and (stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode)):
        return Refusal("profile-not-isolated", field_name)
    try:
        resolved = path.resolve(strict=False)
    except (OSError, RuntimeError, ValueError):
        return Refusal("profile-not-isolated", field_name)
    if resolved == Path("/"):
        return Refusal("profile-not-isolated", field_name)
    return resolved


def _inherited_abs_path(raw: object) -> Path | None | Refusal:
    if not _is_encodable_str(raw) or any(ch in raw for ch in ("\x00", "\n", "\r")):
        return Refusal("invalid-environ", "environ")
    if not raw:
        return None
    path = Path(raw)
    if not path.is_absolute():
        return None
    try:
        return path.resolve(strict=False)
    except (OSError, RuntimeError, ValueError):
        return None


def _resolve_approved_git_config(
    var: str,
    approved_path: Path,
    raw_env_value: object,
    cwd_path: Path | None,
) -> str | None | Refusal:
    if not _is_encodable_str(raw_env_value) or any(ch in raw_env_value for ch in ("\x00", "\n", "\r")):
        return Refusal("invalid-environ", "environ")
    env_path = _clean_abs_path(raw_env_value)
    if env_path is None:
        return None
    try:
        if env_path.is_symlink() or approved_path.is_symlink():
            return None
        resolved_env = env_path.resolve(strict=True)
        resolved_approved = approved_path.resolve(strict=True)
    except (OSError, RuntimeError, ValueError):
        return None
    if resolved_env != resolved_approved or resolved_env == Path("/"):
        return None
    if cwd_path is not None and _paths_overlap(resolved_env, cwd_path):
        return None
    try:
        st = os.stat(resolved_env)
    except OSError:
        return None
    if var == "XDG_CONFIG_HOME":
        if not stat.S_ISDIR(st.st_mode):
            return None
    elif not stat.S_ISREG(st.st_mode):
        return None
    return str(resolved_env)


def child_env_issue(profile: object, environ: object) -> Refusal | None:
    """Return the refusal that the profile and environment earn on their own, without reading any path."""
    if profile is None:
        return Refusal("missing-profile", "profile")
    if not isinstance(profile, ChildProfile):
        return Refusal("invalid-profile", "profile")
    if environ is None:
        return Refusal("missing-environ", "environ")
    if not isinstance(environ, Mapping):
        return Refusal("invalid-environ", "environ")

    env_keys: list[str] = []
    for key in environ:
        if (
            not isinstance(key, str)
            or not key
            or not _is_encodable_str(key)
            or any(ch in key for ch in ("=", "\x00", "\n", "\r"))
        ):
            return Refusal("invalid-environ", "environ")
        env_keys.append(key)

    for key in env_keys:
        if _API_KEY_OVERRIDE_RE.search(key):
            return Refusal("api-key-override", "environ")

    if not isinstance(profile.approved_git_config, Mapping):
        return Refusal("invalid-profile", "approved_git_config")

    for key in profile.approved_git_config:
        if isinstance(key, str) and _API_KEY_OVERRIDE_RE.search(key):
            return Refusal("api-key-override", "profile")

    for key, raw_path in profile.approved_git_config.items():
        if not isinstance(key, str) or key not in APPROVED_GIT_CONFIG_VARS or _clean_abs_path(raw_path) is None:
            return Refusal("invalid-profile", "approved_git_config")

    for name in ("home", "grok_home"):
        if _clean_abs_path(getattr(profile, name)) is None:
            return Refusal("profile-not-isolated", name)
    if _clean_abs_path(profile.home) == _clean_abs_path(profile.grok_home):
        return Refusal("profile-not-isolated", "grok_home")
    return None


def child_env(
    profile: object,
    environ: object,
    *,
    checkout_cwd: Path | str | None = None,
) -> tuple[tuple[str, str], ...] | Refusal:
    issue = child_env_issue(profile, environ)
    if issue is not None:
        return issue
    assert isinstance(profile, ChildProfile) and isinstance(environ, Mapping)
    env_key_set = set(environ)
    approved_paths = {key: Path(raw_path) for key, raw_path in profile.approved_git_config.items()}

    cwd_path: Path | None = None
    if checkout_cwd is not None:
        cwd_clean = _clean_abs_path(checkout_cwd)
        if cwd_clean is None:
            return Refusal("checkout-unsafe", "checkout_dir")
        try:
            cwd_path = cwd_clean.resolve(strict=False)
        except (OSError, RuntimeError, ValueError):
            return Refusal("checkout-unsafe", "checkout_dir")

    resolved_home = _validate_isolated_dir(profile.home, "home")
    if isinstance(resolved_home, Refusal):
        return resolved_home
    resolved_grok_home = _validate_isolated_dir(profile.grok_home, "grok_home")
    if isinstance(resolved_grok_home, Refusal):
        return resolved_grok_home

    host_home = _inherited_abs_path(environ["HOME"]) if "HOME" in env_key_set else None
    if isinstance(host_home, Refusal):
        return host_home
    if host_home is not None:
        if host_home.is_relative_to(resolved_home):
            return Refusal("profile-not-isolated", "home")
        if host_home.is_relative_to(resolved_grok_home):
            return Refusal("profile-not-isolated", "grok_home")
        host_default_grok = (host_home / ".grok").resolve(strict=False)
        if _paths_overlap(resolved_home, host_default_grok):
            return Refusal("profile-not-isolated", "home")
        if _paths_overlap(resolved_grok_home, host_default_grok):
            return Refusal("profile-not-isolated", "grok_home")

    host_grok_home = _inherited_abs_path(environ["GROK_HOME"]) if "GROK_HOME" in env_key_set else None
    if isinstance(host_grok_home, Refusal):
        return host_grok_home
    if host_grok_home is not None:
        if _paths_overlap(resolved_home, host_grok_home):
            return Refusal("profile-not-isolated", "home")
        if _paths_overlap(resolved_grok_home, host_grok_home):
            return Refusal("profile-not-isolated", "grok_home")

    if cwd_path is not None:
        if _paths_overlap(resolved_home, cwd_path):
            return Refusal("profile-not-isolated", "home")
        if _paths_overlap(resolved_grok_home, cwd_path):
            return Refusal("profile-not-isolated", "grok_home")

    env: dict[str, str] = {
        "PATH": "/usr/bin:/bin",
        "HOME": str(resolved_home),
        "GROK_HOME": str(resolved_grok_home),
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_OPTIONAL_LOCKS": "0",
    }

    for var in sorted(approved_paths):
        if var not in env_key_set:
            continue
        preserved = _resolve_approved_git_config(var, approved_paths[var], environ[var], cwd_path)
        if isinstance(preserved, Refusal):
            return preserved
        if preserved is not None:
            env[var] = preserved

    # Git ignores $XDG_CONFIG_HOME/git/config if GIT_CONFIG_GLOBAL is set, so only block /etc/gitconfig here.
    if "GIT_CONFIG_SYSTEM" not in env:
        env["GIT_CONFIG_NOSYSTEM"] = "1"

    return tuple(sorted(env.items()))


def plan(
    request: PinRequest,
    proof: Mapping[str, object] | None,
    target: LaunchTarget,
    now: int | float,
    checkout: CheckoutSpec | None = None,
    profile: ChildProfile | None = None,
    environ: Mapping[str, str] | None = None,
    *,
    post_gates: Sequence[Gate] = (),
    saved_account: str | None = None,
) -> LaunchPlan | Refusal:
    target_refusal = _target_issue(target)
    if target_refusal is not None:
        return target_refusal

    validated_proof = _proof_issue(proof, target, now, saved_account)
    if isinstance(validated_proof, Refusal):
        return validated_proof

    pin_or_refusal = _pin_issue(request, validated_proof.listing_by_name, target)
    if isinstance(pin_or_refusal, Refusal):
        return pin_or_refusal

    fingerprint = environment_fingerprint(PROVIDER, target.environment_name)
    measured = inspect_checkout(checkout, target, fingerprint, profile=profile, environ=environ)
    if isinstance(measured, Refusal):
        return measured

    env_or_refusal = child_env(profile, environ, checkout_cwd=measured.cwd)
    if isinstance(env_or_refusal, Refusal):
        return env_or_refusal

    model, model_params = pin_or_refusal
    launch_plan = LaunchPlan(
        lane=Lane(
            lane_id=target.lane_id,
            brief=target.brief,
            repo=target.repo,
            base_ref=target.base_ref,
            environment_name=target.environment_name,
            model=model,
            commits=tuple(dict.fromkeys((measured.head, measured.trusted_base))),
            model_params=model_params,
            smaller_brief=target.smaller_brief,
        ),
        account=target.account,
        observed_at=validated_proof.observed_at,
        spend_start_before=validated_proof.spend_start_before,
        environment_fingerprint=fingerprint,
        cwd=measured.cwd,
        branch=measured.branch,
        head=measured.head,
        trusted_base=measured.trusted_base,
        env=env_or_refusal,
    )
    for gate in post_gates:
        refusal = gate(launch_plan)
        if refusal is not None:
            if not isinstance(refusal, Refusal):
                raise TypeError("post_gates must return Refusal or None")
            return refusal
    return launch_plan
