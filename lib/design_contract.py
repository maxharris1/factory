"""Versioned visual targets for each approved board state (#4884, P06-03).

An exported still is a canvas, not the viewport: the board's surface sits
inside it at some scale. The viewport comes from the source's `$preview`
size and the manifest's `surface` places it in the still.
"""

from __future__ import annotations

import hashlib
import json
import os
import posixpath
import re
import stat
import struct
import subprocess
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Literal
from urllib.parse import parse_qsl, urlsplit

Fidelity = Literal["exact", "adaptive", "directional"]
GapKind = Literal[
    "missing", "inaccessible", "conflicting-version", "unapproved", "private-link", "invalid"
]


@dataclass(frozen=True)
class Constraints:
    tolerance_px: int | None
    reflow: bool
    advisory: bool


MODES: Mapping[str, Constraints] = {
    "exact": Constraints(tolerance_px=2, reflow=False, advisory=False),
    "adaptive": Constraints(tolerance_px=8, reflow=True, advisory=False),
    "directional": Constraints(tolerance_px=None, reflow=True, advisory=True),
}

_PREVIEW = re.compile(r'"\$preview"\s*:\s*\{\s*"width"\s*:\s*(\d+)\s*,\s*"height"\s*:\s*(\d+)')
_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
_PIN = re.compile(r"[0-9a-f]{4,40}")
_SIGNED_KEYS = frozenset({
    "x-amz-signature", "x-amz-credential", "x-amz-security-token", "x-goog-signature",
    "x-goog-credential", "signature", "sig", "token", "access_token", "googleaccessid", "se", "sv",
})
# A link runs from its scheme, or from a scheme-relative `//`, to the next whitespace.
_LINK = re.compile(r"(?:\b[A-Za-z][A-Za-z0-9+.-]*:|(?<![\w/.~-]))//\S+")
# Any word carrying a signing parameter, so a link split by a space still loses its signature.
_SIGNED_WORD = re.compile(
    r"\S*[?&#;](?:%s)=\S*" % "|".join(re.escape(k) for k in sorted(_SIGNED_KEYS)), re.IGNORECASE
)
# A link in prose ends where the next character, after any closing punctuation, cannot continue a URL.
_LINK_END = r"(?=[.,;:!?)\]}'\"*]*(?:[^A-Za-z0-9\-._~:/?#\[\]@!$&'()*+,;=%]|$))"


@dataclass(frozen=True)
class Rect:
    x: int
    y: int
    width: int
    height: int


@dataclass(frozen=True)
class Asset:
    role: str
    version: str
    path: str | None = None
    url: str | None = None


@dataclass(frozen=True)
class Target:
    board: str
    state: str
    revision: str
    fidelity: Fidelity
    constraints: Constraints
    viewport: tuple[int, int]
    image: tuple[int, int]
    surface: Rect
    scale: float
    sample_fields: tuple[str, ...]
    invariants: tuple[str, ...]
    assets: tuple[Asset, ...]


@dataclass(frozen=True)
class Gap:
    kind: GapKind
    board: str
    state: str | None
    role: str | None
    detail: str


@dataclass(frozen=True)
class Resolution:
    targets: tuple[Target, ...]
    gaps: tuple[Gap, ...]
    withheld: frozenset[str] = field(default=frozenset(), repr=False, compare=False)

    def record(self) -> dict:
        """The persisted form, with every private or signed link scrubbed out."""
        return {
            "targets": [
                {
                    **_scrub({k: v for k, v in asdict(t).items() if k != "assets"}, self.withheld),
                    "assets": [_asset_record(a, self.withheld) for a in t.assets],
                }
                for t in self.targets
            ],
            "gaps": _scrub([asdict(g) for g in self.gaps], self.withheld),
        }


def _split(url: str):
    try:
        return urlsplit(url)
    except ValueError:
        return None


def is_private_link(url: str, private: bool = False) -> bool:
    """A link Python cannot parse counts as private, so it is never kept."""
    parts = _split(url)
    if private or parts is None or parts.username or parts.password:
        return True
    params = parse_qsl(parts.query, keep_blank_values=True) + parse_qsl(parts.fragment, keep_blank_values=True)
    return any(key.lower() in _SIGNED_KEYS for key, _ in params)


def blob_version(data: bytes) -> str:
    """Git's blob id for `data`, so a version matches `git hash-object`."""
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


def png_size(data: bytes) -> tuple[int, int] | None:
    if len(data) < 24 or not data.startswith(_PNG_SIGNATURE) or data[12:16] != b"IHDR":
        return None
    return struct.unpack(">II", data[16:24])


def preview_size(source: str) -> tuple[int, int] | None:
    found = _PREVIEW.search(source)
    return (int(found[1]), int(found[2])) if found else None


def _asset_record(asset: Asset, withheld: frozenset[str]) -> dict:
    """An asset's url and path are matched whole, so a private link never rewrites part of another."""
    record = {}
    for key, value in asdict(asset).items():
        if value is None:
            continue
        if key in ("url", "path"):
            private = value in withheld or _scrub_text(value, frozenset()) != value
            record[key] = "<private link>" if private else value
        else:
            record[key] = _scrub_text(value, withheld)
    return record


def _scrub_text(text: str, withheld: frozenset[str], *, every_link: bool = False) -> str:
    for link in sorted(withheld, key=len, reverse=True):
        text = re.sub(re.escape(link) + _LINK_END, "<private link>", text)
    text = _LINK.sub(
        lambda m: "<link>" if every_link else "<private link>" if is_private_link(m[0]) else m[0], text
    )
    return _SIGNED_WORD.sub("<private link>", text)


def _scrub(value: object, withheld: frozenset[str]) -> object:
    if isinstance(value, str):
        return _scrub_text(value, withheld)
    if isinstance(value, Mapping):
        return {k: _scrub(v, withheld) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_scrub(v, withheld) for v in value]
    return value


def _is_link(value: str) -> bool:
    parts = _split(value)
    return parts is None or bool(parts.netloc)


def _asset_specs(boards: list[Mapping]) -> list[Mapping]:
    return [
        spec
        for board in boards
        if isinstance(assets := board.get("assets"), Mapping)
        for spec in assets.values()
        if isinstance(spec, Mapping)
    ]


def _reference(spec: Mapping, root: Path) -> str | Path | None:
    """What an asset spec points at: a link, or the resolved file however its path is spelled."""
    if spec.get("url"):
        return str(spec["url"])
    rel = str(spec.get("path") or "")
    if not rel or _is_link(rel):
        return rel or None
    try:
        return (root / rel).resolve()
    except (OSError, RuntimeError):
        return None


def _withheld(specs: list[Mapping], root: Path) -> frozenset[str]:
    """Links flagged private anywhere in the manifest, or signed, are private everywhere."""
    found = {
        ref for spec in specs
        if isinstance(ref := _reference(spec, root), str)
        and is_private_link(ref, spec.get("private") is True)
    }
    found.update(str(spec["path"]) for spec in specs if spec.get("path") and is_private_link(str(spec["path"])))
    return frozenset(found)


def _pins_agree(ref: str | Path, pins: set[str]) -> bool:
    if isinstance(ref, str):
        return len(pins) <= 1
    return all(a.startswith(b) or b.startswith(a) for a in pins for b in pins)


def _version_conflicts(specs: list[Mapping], root: Path) -> frozenset[str | Path]:
    """References two specs pin at versions that cannot both hold."""
    pins: dict[str | Path, set[str]] = {}
    for spec in specs:
        ref = _reference(spec, root)
        if ref is not None and spec.get("version"):
            version = str(spec["version"]).strip()
            pins.setdefault(ref, set()).add(version if isinstance(ref, str) else version.lower())
    return frozenset(ref for ref, found in pins.items() if not _pins_agree(ref, found))


class _Board:
    def __init__(
        self, spec: Mapping, root: Path, conflicts: frozenset[str | Path], withheld: frozenset[str]
    ) -> None:
        self.spec = spec
        self.name = str(spec.get("board") or "?")
        self.root = root
        self.conflicts = conflicts
        self.withheld = withheld
        self.gaps: list[Gap] = []
        self.assets: dict[str, Asset] = {}
        self.data: dict[str, bytes] = {}

    def gap(self, kind: GapKind, detail: str, *, state: str | None = None, role: str | None = None) -> None:
        self.gaps.append(Gap(kind, self.name, state, role, _scrub_text(detail, self.withheld, every_link=True)))

    def load_assets(self) -> None:
        approved_board = self.spec.get("approved") is True
        for role, spec in (self.spec.get("assets") or {}).items():
            required = spec.get("required", role in ("source", "still"))
            if not (approved_board and spec.get("approved", True) is True):
                self.gap("unapproved", f"{role} is not an approved reference", role=role)
            elif spec.get("url"):
                self._link(role, spec, required)
            elif spec.get("path"):
                self._file(role, spec)
            else:
                self.gap("invalid", f"{role} names neither a path nor a url", role=role)
        for role in ("source", "still"):
            if role not in (self.spec.get("assets") or {}):
                self.gap("missing", f"no {role} asset is declared", role=role)

    def _link(self, role: str, spec: Mapping, required: bool) -> None:
        url = str(spec["url"])
        if url in self.withheld:
            self.gap("private-link", f"{role} is a private or signed link and is not kept", role=role)
        elif url in self.conflicts:
            self.gap("conflicting-version", f"{role} link is declared at more than one version", role=role)
        elif required:
            self.gap("inaccessible", f"{role} is a link; a required asset must be a local file", role=role)
        else:
            self.assets[role] = Asset(role, str(spec.get("version") or ""), url=url)

    def _file(self, role: str, spec: Mapping) -> None:
        rel = str(spec["path"])
        if rel in self.withheld:
            self.gap("private-link", f"{role} path is a private or signed link and is not kept", role=role)
            return
        if _is_link(rel):
            self.gap("invalid", f"{role} path is a link, not a file under the design root", role=role)
            return
        path = _reference(spec, self.root)
        if path is None:
            self.gap("inaccessible", f"{rel} cannot be resolved", role=role)
            return
        if not path.is_relative_to(self.root):
            self.gap("inaccessible", f"{rel} is outside the design root", role=role)
            return
        try:
            if not stat.S_ISREG(path.stat().st_mode):
                self.gap("missing", f"{rel} is not a file", role=role)
                return
            data = path.read_bytes()
        except (FileNotFoundError, NotADirectoryError):
            self.gap("missing", f"{rel} does not exist", role=role)
            return
        except OSError as exc:
            self.gap("inaccessible", f"{rel} cannot be read ({exc.strerror})", role=role)
            return
        actual = blob_version(data)
        declared = str(spec.get("version") or "").strip().lower()
        if path in self.conflicts:
            self.gap("conflicting-version", f"{rel} is declared at more than one version", role=role)
        elif declared and not _PIN.fullmatch(declared):
            self.gap("invalid", f"{rel} version {declared!r} is not a git blob id of 4 to 40 hex digits", role=role)
        elif declared and not actual.startswith(declared):
            self.gap("conflicting-version", f"{rel} is declared {declared} but is {actual}", role=role)
        else:
            self.assets[role] = Asset(role, actual, path=rel)
            self.data[role] = data

    def geometry(self) -> tuple[tuple[int, int], tuple[int, int], Rect, float] | None:
        if "source" not in self.data or "still" not in self.data:
            return None
        viewport = preview_size(self.data["source"].decode("utf-8", "replace"))
        image = png_size(self.data["still"])
        if viewport is None or min(viewport) <= 0:
            self.gap("invalid", "source declares no positive $preview width and height", role="source")
            viewport = None
        if image is None:
            self.gap("invalid", "still is not a PNG", role="still")
        box = self.spec.get("surface")
        if not isinstance(box, Mapping):
            self.gap("invalid", "no surface places the viewport inside the still", role="still")
            return None
        if viewport is None or image is None:
            return None
        try:
            surface = Rect(*(int(box[k]) for k in ("x", "y", "width", "height")))
        except (KeyError, TypeError, ValueError, OverflowError):
            self.gap("invalid", "surface needs integer x, y, width and height", role="still")
            return None
        if (
            min(surface.x, surface.y) < 0
            or surface.width <= 0
            or surface.height <= 0
            or surface.x + surface.width > image[0]
            or surface.y + surface.height > image[1]
        ):
            self.gap("invalid", f"surface {surface} does not fit the {image[0]}x{image[1]} still", role="still")
            return None
        return viewport, image, surface, surface.width / viewport[0]

    def targets(self) -> list[Target]:
        self.load_assets()
        placed = self.geometry()
        revision = str(self.spec.get("revision") or "")
        found: list[Target] = []
        for state in self.spec.get("states") or ():
            name = str(state.get("state") or "?")
            fidelity = state.get("fidelity")
            state_revision = str(state.get("revision") or revision)
            if fidelity not in MODES:
                self.gap("invalid", f"fidelity {fidelity!r} is not one of {sorted(MODES)}", state=name)
            elif not state_revision:
                self.gap("invalid", "no source revision", state=name)
            elif placed is not None:
                viewport, image, surface, scale = placed
                found.append(Target(
                    board=self.name,
                    state=name,
                    revision=state_revision,
                    fidelity=fidelity,
                    constraints=MODES[fidelity],
                    viewport=viewport,
                    image=image,
                    surface=surface,
                    scale=round(scale, 4),
                    sample_fields=tuple(str(f) for f in state.get("sample_fields") or ()),
                    invariants=tuple(str(i) for i in state.get("invariants") or ()),
                    assets=tuple(self.assets.values()),
                ))
        return found


def resolve(manifest: Mapping, root: Path) -> Resolution:
    root = root.resolve()
    boards = [b for b in manifest.get("boards") or () if isinstance(b, Mapping)]
    specs = _asset_specs(boards)
    conflicts = _version_conflicts(specs, root)
    withheld = _withheld(specs, root)
    targets: list[Target] = []
    gaps: list[Gap] = []
    for spec in boards:
        board = _Board(spec, root, conflicts, withheld)
        try:
            targets.extend(board.targets())
        except (AttributeError, ArithmeticError, KeyError, TypeError, ValueError) as exc:
            board.gap("invalid", f"board is malformed ({type(exc).__name__})")
        gaps.extend(board.gaps)
    return Resolution(tuple(targets), tuple(gaps), withheld)



# Read-only and offline: no transport, no user or system config, literal paths.
_GIT_ENV = {
    "GIT_ALLOW_PROTOCOL": "",
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_TERMINAL_PROMPT": "0",
    "GIT_LITERAL_PATHSPECS": "1",
}


def _git(clone: Path, *args: str) -> bytes | None:
    try:
        done = subprocess.run(
            ["git", "-C", str(clone), *args],
            capture_output=True, timeout=30, env={**os.environ, **_GIT_ENV}, check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    return done.stdout if done.returncode == 0 else None


def _repo_path(rel: str) -> str | None:
    """`rel` as Git names it, with `.` and empty segments dropped; None if it may leave the repository."""
    if (
        not rel
        or rel.startswith(("/", "-"))
        or any(c in rel for c in "\\\0")
        or ".." in rel.split("/")
        or _is_link(rel)
    ):
        return None
    name = posixpath.normpath(rel)
    return None if name == "." else name


def _blob_at(clone: Path, commit: str, rel: str) -> bytes | None:
    """A regular file's bytes at `commit`; a tree, symlink or submodule reads as absent."""
    listing = _git(clone, "ls-tree", "-z", commit, "--", rel)
    if not listing:
        return None
    meta, _, name = listing.split(b"\0", 1)[0].partition(b"\t")
    mode, kind, oid = meta.split(b" ")
    if kind != b"blob" or mode not in (b"100644", b"100755") or name != rel.encode():
        return None
    return _git(clone, "cat-file", "blob", oid.decode())


def _unresolved(kind: GapKind, board: str, detail: str) -> Resolution:
    return Resolution((), (Gap(kind, board, None, None, _scrub_text(detail, frozenset(), every_link=True)),))


def resolve_at(clone: Path, revision: str, manifest_path: str) -> Resolution:
    if (name := _repo_path(manifest_path)) is None:
        return _unresolved("inaccessible", manifest_path, f"{manifest_path} is not a path inside the repository")
    found = None if revision.startswith("-") else _git(clone, "rev-parse", "--verify", "--quiet", f"{revision}^{{commit}}")
    if not found:
        return _unresolved("inaccessible", manifest_path, f"revision {revision} is not in the clone")
    commit = found.decode().strip()
    raw = _blob_at(clone, commit, name)
    if raw is None:
        return _unresolved("missing", manifest_path, f"{manifest_path} does not exist at {revision}")
    try:
        manifest = json.loads(raw)
    except (ValueError, RecursionError):
        return _unresolved("invalid", manifest_path, f"{manifest_path} is not JSON")
    if not isinstance(manifest, Mapping):
        return _unresolved("invalid", manifest_path, f"{manifest_path} is not a JSON object")
    if not isinstance(manifest.get("boards", []), list):
        return _unresolved("invalid", manifest_path, f"{manifest_path} boards is not a list")
    boards = [b for b in manifest.get("boards") or () if isinstance(b, Mapping)]
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        for spec in _asset_specs(boards):
            rel = _repo_path(str(spec.get("path") or ""))
            if rel is not None and (data := _blob_at(clone, commit, rel)) is not None:
                try:
                    (root / rel).parent.mkdir(parents=True, exist_ok=True)
                    (root / rel).write_bytes(data)
                except OSError:
                    continue
        return resolve(manifest, root)


def bind(resolutions: Sequence[Resolution], board: str, state: str) -> dict:
    """The approved target for one board state, else why it is unavailable.

    The first resolution naming `board` decides; with none, manifest-level gaps explain the absence.
    """
    records = [r.record() for r in resolutions]
    record = next(
        (rec for rec in records if any(item["board"] == board for item in rec["targets"] + rec["gaps"])),
        None,
    )
    if record is None:
        gaps = [g for rec in records if not rec["targets"] for g in rec["gaps"] if g["state"] is None and g["role"] is None]
        missing = f"no approved target manifest names board {board}"
    else:
        for target in record["targets"]:
            if (target["board"], target["state"]) == (board, state):
                return {**target, "assets": [a for a in target["assets"] if "url" not in a]}
        board_has_targets = any(t["board"] == board for t in record["targets"])
        gaps = [
            g for g in record["gaps"]
            if g["board"] == board and (g["state"] == state or (g["state"] is None and not board_has_targets))
        ]
        missing = f"unknown state {board}/{state}"
    return {
        "board": board,
        "state": state,
        "unavailable": gaps or [{"kind": "missing", "board": board, "state": state, "role": None, "detail": missing}],
    }
