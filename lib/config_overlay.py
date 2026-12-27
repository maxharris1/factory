"""Host-local overlays for orch.yml and machines.yml (issue #107).

A gitignored `<stem>.local.yml` beside the base file (orch.local.yml next
to orch.yml, machines.local.yml next to machines.yml) holds the values one
host sets by hand: a Linear project id, trusted_linear_users, the webhook's
public_url, a device's slot_max or enabled. It is deep-merged into the
parsed base before validation, so the checkout itself stays clean and
`git pull` never conflicts:

* mappings merge key by key, recursively;
* top-level `projects` merge by `repo` and `devices` by `name`: an entry
  whose key matches overrides that entry's fields, any other is appended;
* every other list, and every scalar, replaces the base value.

The overlay sits beside the base file rather than in a user's home: the
poller and each bot's waiter run as different users and must read the
same config. ORCH_NO_LOCAL_OVERLAY=1 turns overlays off (the test suite
sets it). `overlay_keys` names what an overlay sets, never its values, for
`orch check-config`, which also warns about uncommitted edits to a tracked
base file (self-deploy holds the box when upstream changes the same lines)
and with --digest prints a hash of each effective config to compare hosts.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import tempfile
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path

import yaml

from lib.config_home import local_enabled, overlay_of
from lib.load import Finding, load_yaml

GIT_TIMEOUT = 10
KEYED_LISTS = {"projects": "repo", "devices": "name", "accounts": "id"}
OPAQUE = frozenset({"trusted_logins", "trusted_linear_users", "linear_assignees", "base_branches"})
SPELLINGS = {"linear_project_id": "linear_project_ids", "linear_project_ids": "linear_project_id"}


TEMPLATE_KEY = "template"


def template_findings(path: Path, data: dict, *, allowed: bool = False) -> list[Finding]:
    """Refuse a file marked `template: true` (the checkout's neutral orch.yml
    or machines.yml): it holds nobody's settings. The mark itself is dropped."""
    mark = data.pop(TEMPLATE_KEY, False)
    if not isinstance(mark, bool):
        return [Finding("error", "template must be true or false")]
    if not mark or allowed:
        return []
    name = Path(path).name
    return [Finding("error", f"this file is only a template; put your own settings in "
                             f"~/.config/factory/{name} (orch config init, or orch config move "
                             "on an install that already had settings)")]


class OverlayError(ValueError):
    """An overlay whose shape cannot be merged."""


def overlay_path(path: Path) -> Path:
    """orch.yml -> orch.local.yml, in the same directory."""
    return overlay_of(Path(path))


def overlay_enabled(environ: Mapping[str, str] = os.environ) -> bool:
    return local_enabled(environ)


def read_overlay(path: Path) -> tuple[dict | None, list[Finding]]:
    """The parsed overlay for base file `path`; (None, []) when there is none."""
    local = overlay_path(path)
    if not overlay_enabled() or not local.is_file():
        return None, []
    try:
        data = load_yaml(local.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError) as exc:
        return None, [Finding("error", f"{local.name}: cannot read: {type(exc).__name__}")]
    except yaml.YAMLError as exc:
        text = " ".join(line.strip() for line in str(exc).splitlines() if line.strip())
        return None, [Finding("error", f"{local.name}: invalid YAML: {text or 'invalid YAML'}")]
    if data is None:
        return {}, []
    if not isinstance(data, dict):
        return None, [Finding("error", f"{local.name}: an overlay must be a mapping")]
    try:
        _check_keyed(data)
    except OverlayError as exc:
        return None, [Finding("error", f"{local.name}: {exc}")]
    return data, []


def entry_keys(path: Path, section: str) -> dict[str, frozenset[str]]:
    data, _ = read_overlay(path)
    keys: dict[str, frozenset[str]] = {}
    for entry in (data or {}).get(section) or ():
        ident = entry[KEYED_LISTS[section]]
        keys[ident] = keys.get(ident, frozenset()) | entry.keys()
    return keys


def apply_overlay(path: Path, data: dict) -> tuple[dict | None, list[Finding]]:
    """`data` (the parsed base of `path`) with its overlay merged in.

    (None, findings) when the overlay is malformed; the findings name it."""
    overlay, findings = read_overlay(path)
    if findings:
        return None, findings
    if overlay is None:
        return data, []
    return merge(data, overlay), []


def merge(base: dict, overlay: dict) -> dict:
    """A new mapping: `overlay` deep-merged into `base` (neither is changed)."""
    _check_keyed(overlay)
    return _merge_mapping(base, overlay, top=True)


def overlay_keys(overlay: dict) -> list[str]:
    """The dotted names an overlay sets, e.g. `linear_webhook.public_url`
    or `projects[owner/name].linear_project_ids`. Names only: never a value,
    and never the keys of an OPAQUE mapping."""
    names: list[str] = []
    for key, value in overlay.items():
        field = KEYED_LISTS.get(key)
        if field is not None and isinstance(value, list):
            for item in value:
                label = f"{key}[{item[field]}]"
                rest = {k: v for k, v in item.items() if k != field}
                names.extend(_dotted(label, rest) if rest else [label])
        elif key in OPAQUE:
            names.append(str(key))
        else:
            names.extend(_dotted(str(key), value))
    return names


def describe(path: Path) -> str | None:
    """`overlay <file> sets: <names>` for check-config, or None without one."""
    overlay, findings = read_overlay(path)
    if overlay is None or findings:
        return None
    keys = overlay_keys(overlay)
    return f"overlay {overlay_path(path).name} sets: {', '.join(keys) if keys else 'nothing'}"


def effective(path: Path) -> dict | None:
    """The base with its overlay merged, before validation, or None when it
    cannot be read."""
    try:
        data = load_yaml(Path(path).read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, yaml.YAMLError):
        return None
    if not isinstance(data, dict):
        return None
    return apply_overlay(path, data)[0]


@contextmanager
def trial(path: Path, text: str) -> Iterator[Path]:
    """A scratch copy of base file `path` with `text` as its overlay, to be
    loaded and checked before the real overlay is replaced."""
    with tempfile.TemporaryDirectory() as scratch:
        copy = Path(scratch) / Path(path).name
        copy.write_bytes(Path(path).read_bytes())
        overlay_path(copy).write_bytes(text.encode("utf-8"))
        yield copy


def digest_of(data: dict) -> str:
    try:
        text = json.dumps(data, sort_keys=True, separators=(",", ":"), default=str)
    except TypeError:  # keys of several types, which every loader refuses
        text = repr(data)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def digest(path: Path) -> str | None:
    """sha256 of the effective config, or None when it cannot be read."""
    data = effective(path)
    return None if data is None else digest_of(data)


def uncommitted_edits(path: Path) -> Finding | None:
    """A warning when `path` is tracked in its git checkout and differs from HEAD."""
    path = Path(path)
    env = {key: os.environ[key] for key in ("PATH", "HOME") if key in os.environ}

    def git(*args: str) -> int:
        return subprocess.run(
            ["git", "-C", str(path.parent), *args], stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=env,
            timeout=GIT_TIMEOUT, check=False,
        ).returncode

    try:
        if (git("ls-files", "--error-unmatch", "--", path.name) != 0
                or git("diff", "--quiet", "HEAD", "--", path.name) != 1):
            return None
    except (OSError, subprocess.TimeoutExpired):
        return None
    return Finding("warning", "uncommitted edits to a tracked config file; "
                              f"move them into {overlay_path(path).name}")


def _dotted(prefix: str, value: object) -> list[str]:
    if isinstance(value, dict) and value:
        names: list[str] = []
        for key, inner in value.items():
            if key in OPAQUE:
                names.append(f"{prefix}.{key}")
            else:
                names.extend(_dotted(f"{prefix}.{key}", inner))
        return names
    return [prefix]


def _check_keyed(overlay: dict) -> None:
    for key, field in KEYED_LISTS.items():
        if key not in overlay:
            continue
        value = overlay[key]
        if not isinstance(value, list):
            raise OverlayError(f"{key} must be a list of entries keyed by {field}")
        for index, item in enumerate(value):
            if not isinstance(item, dict) or not isinstance(item.get(field), str):
                raise OverlayError(f"{key}[{index}] must be a mapping with a {field}")


def _merge_mapping(base: dict, overlay: dict, *, top: bool = False) -> dict:
    merged = dict(base)
    for key, value in overlay.items():
        held = merged.get(key)
        if top and key in KEYED_LISTS and isinstance(held, list):
            merged[key] = _merge_keyed(held, value, KEYED_LISTS[key])
        elif isinstance(held, dict) and isinstance(value, dict):
            merged[key] = _merge_mapping(held, value)
        else:
            merged[key] = value
        other = SPELLINGS.get(key)
        if other is not None and other not in overlay:
            merged.pop(other, None)
    return merged


def _merge_keyed(base: list, overlay: list, field: str) -> list:
    merged = list(base)
    for item in overlay:
        index = next(
            (i for i, entry in enumerate(merged)
             if isinstance(entry, dict) and entry.get(field) == item[field]),
            None,
        )
        if index is None:
            merged.append(item)
        else:
            merged[index] = _merge_mapping(merged[index], item)
    return merged
