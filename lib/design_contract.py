"""Versioned visual targets for each approved board state (#4884, P06-03).

An exported still is a canvas, not the viewport: the board's surface sits
inside it at some scale. The viewport comes from the source's `$preview`
size and the manifest's `surface` places it in the still.
"""

from __future__ import annotations

import hashlib
import re
import struct
from collections.abc import Mapping
from dataclasses import asdict, dataclass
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
_SIGNED_KEYS = frozenset({
    "x-amz-signature", "x-amz-credential", "x-amz-security-token", "x-goog-signature",
    "x-goog-credential", "signature", "sig", "token", "access_token", "googleaccessid", "se", "sv",
})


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

    def record(self) -> dict:
        return {
            "targets": [
                {**asdict(t), "assets": [_asset_record(a) for a in t.assets]} for t in self.targets
            ],
            "gaps": [asdict(g) for g in self.gaps],
        }


def is_private_link(url: str, private: bool = False) -> bool:
    parts = urlsplit(url)
    if private or parts.username or parts.password:
        return True
    return any(key.lower() in _SIGNED_KEYS for key, _ in parse_qsl(parts.query, keep_blank_values=True))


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


def _asset_record(asset: Asset) -> dict:
    return {k: v for k, v in asdict(asset).items() if v is not None}


def _version_conflicts(boards: list[Mapping]) -> set[str]:
    declared: dict[str, set[str]] = {}
    for board in boards:
        for spec in (board.get("assets") or {}).values():
            if isinstance(spec, Mapping) and spec.get("path") and spec.get("version"):
                declared.setdefault(str(spec["path"]), set()).add(str(spec["version"]))
    return {path for path, versions in declared.items() if len(versions) > 1}


class _Board:
    def __init__(self, spec: Mapping, root: Path, conflicts: set[str]) -> None:
        self.spec = spec
        self.name = str(spec.get("board") or "?")
        self.root = root.resolve()
        self.conflicts = conflicts
        self.gaps: list[Gap] = []
        self.assets: dict[str, Asset] = {}
        self.data: dict[str, bytes] = {}

    def gap(self, kind: GapKind, detail: str, *, state: str | None = None, role: str | None = None) -> None:
        self.gaps.append(Gap(kind, self.name, state, role, detail))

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
        if is_private_link(url, spec.get("private") is True):
            self.gap("private-link", f"{role} is a private or signed link and is not kept", role=role)
        elif required:
            self.gap("inaccessible", f"{role} is a link; a required asset must be a local file", role=role)
        else:
            self.assets[role] = Asset(role, str(spec.get("version") or ""), url=url)

    def _file(self, role: str, spec: Mapping) -> None:
        rel = str(spec["path"])
        path = (self.root / rel).resolve()
        if not path.is_relative_to(self.root):
            self.gap("inaccessible", f"{rel} is outside the design root", role=role)
            return
        if not path.is_file():
            self.gap("missing", f"{rel} does not exist", role=role)
            return
        try:
            data = path.read_bytes()
        except OSError as exc:
            self.gap("inaccessible", f"{rel} cannot be read ({exc.strerror})", role=role)
            return
        actual = blob_version(data)
        declared = str(spec.get("version") or "")
        if rel in self.conflicts:
            self.gap("conflicting-version", f"{rel} is declared at more than one version", role=role)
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
        if viewport is None:
            self.gap("invalid", "source declares no $preview width and height", role="source")
        if image is None:
            self.gap("invalid", "still is not a PNG", role="still")
        box = self.spec.get("surface")
        if not isinstance(box, Mapping):
            self.gap("invalid", "no surface places the viewport inside the still", role="still")
            return None
        if viewport is None or image is None:
            return None
        surface = Rect(*(int(box[k]) for k in ("x", "y", "width", "height")))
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
    boards = [b for b in manifest.get("boards") or () if isinstance(b, Mapping)]
    conflicts = _version_conflicts(boards)
    targets: list[Target] = []
    gaps: list[Gap] = []
    for spec in boards:
        board = _Board(spec, root, conflicts)
        targets.extend(board.targets())
        gaps.extend(board.gaps)
    return Resolution(tuple(targets), tuple(gaps))

