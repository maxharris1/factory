"""Versioned visual targets for each state (#4884, P06-03)."""

from __future__ import annotations

import json
import os
import struct
import subprocess
from pathlib import Path

import pytest

from lib.design_contract import MODES, Rect, blob_version, resolve

ROOT = Path(__file__).resolve().parents[1]
LIVE_QA = "docs/design/mission-control/live-qa"
REVISION = "1f05a0da"
SIGNED = "https://bucket.s3.amazonaws.com/QaLanePhone.png?X-Amz-Signature=abc123&X-Amz-Expires=60"
PRIVATE = "https://alice:hunter2@designs.example.com/QaLanePhone.png"


def phone_board(**overrides):
    board = {
        "board": "QaLanePhone",
        "approved": True,
        "revision": REVISION,
        "surface": {"x": 126, "y": 12, "width": 356, "height": 820},
        "assets": {
            "source": {"path": f"{LIVE_QA}/artboards/QaLanePhone.dc.html"},
            "still": {"path": f"{LIVE_QA}/stills/QaLanePhone.png"},
            "canvas": {"url": "https://claude.ai/artifact/ShVtSkNkaqwoEug8yY9keL", "required": False},
        },
        "states": [
            {
                "state": "lane-error",
                "fidelity": "exact",
                "sample_fields": ["ticket", "elapsed", "error text"],
                "invariants": ["Next is disabled on the last page", "the lane header never scrolls away"],
            },
            {"state": "lane-replay", "fidelity": "adaptive", "revision": "9e8d7c6b"},
            {"state": "lane-thread", "fidelity": "directional"},
        ],
    }
    board.update(overrides)
    return board


def png(width: int, height: int) -> bytes:
    return b"\x89PNG\r\n\x1a\n" + struct.pack(">I", 13) + b"IHDR" + struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)


def scratch_board(root: Path, name: str = "Tiny", **overrides):
    (root / f"{name}.dc.html").write_text('<script data-props=\'{"$preview":{"width":390,"height":844}}\'></script>')
    (root / f"{name}.png").write_bytes(png(500, 900))
    board = {
        "board": name,
        "approved": True,
        "revision": REVISION,
        "surface": {"x": 55, "y": 28, "width": 390, "height": 844},
        "assets": {"source": {"path": f"{name}.dc.html"}, "still": {"path": f"{name}.png"}},
        "states": [{"state": "default", "fidelity": "exact"}],
    }
    board.update(overrides)
    return board


def test_phone_still_is_a_larger_canvas_around_a_390px_surface():
    result = resolve({"boards": [phone_board()]}, ROOT)

    assert result.gaps == ()
    lane_error = result.targets[0]
    assert lane_error.viewport == (390, 900)
    assert lane_error.image == (608, 904)
    assert lane_error.surface == Rect(126, 12, 356, 820)
    assert lane_error.image[0] > lane_error.viewport[0]
    assert lane_error.scale == pytest.approx(356 / 390, abs=1e-4)
    assert lane_error.sample_fields == ("ticket", "elapsed", "error text")
    assert "Next is disabled on the last page" in lane_error.invariants


def test_asset_versions_are_git_blob_ids():
    still = f"{LIVE_QA}/stills/QaLanePhone.png"
    expected = subprocess.run(
        ["git", "hash-object", still], cwd=ROOT, capture_output=True, text=True, check=True
    ).stdout.strip()

    target = resolve({"boards": [phone_board()]}, ROOT).targets[0]

    assert {a.role: a.version for a in target.assets}["still"] == expected
    assert blob_version((ROOT / still).read_bytes()) == expected


def test_each_fidelity_mode_keeps_its_own_constraints_and_revision():
    targets = {t.state: t for t in resolve({"boards": [phone_board()]}, ROOT).targets}

    assert {s: t.fidelity for s, t in targets.items()} == {
        "lane-error": "exact", "lane-replay": "adaptive", "lane-thread": "directional",
    }
    constraints = [targets[s].constraints for s in ("lane-error", "lane-replay", "lane-thread")]
    assert constraints == [MODES["exact"], MODES["adaptive"], MODES["directional"]]
    assert len(set(constraints)) == 3
    assert not targets["lane-error"].constraints.reflow
    assert targets["lane-thread"].constraints.advisory
    assert {s: t.revision for s, t in targets.items()} == {
        "lane-error": REVISION, "lane-replay": "9e8d7c6b", "lane-thread": REVISION,
    }


def test_missing_required_asset_is_a_gap_and_yields_no_target(tmp_path):
    board = scratch_board(tmp_path)
    (tmp_path / "Tiny.png").unlink()

    result = resolve({"boards": [board]}, tmp_path)

    assert result.targets == ()
    assert [(g.kind, g.role) for g in result.gaps] == [("missing", "still")]


def test_undeclared_required_asset_is_a_gap(tmp_path):
    board = scratch_board(tmp_path)
    del board["assets"]["source"]

    result = resolve({"boards": [board]}, tmp_path)

    assert result.targets == ()
    assert ("missing", "source") in [(g.kind, g.role) for g in result.gaps]


def test_unreadable_or_link_only_required_asset_is_inaccessible(tmp_path):
    board = scratch_board(tmp_path)
    board["assets"]["source"] = {"path": "../outside.dc.html"}
    board["assets"]["still"] = {"url": "https://designs.example.com/Tiny.png"}

    result = resolve({"boards": [board]}, tmp_path)

    assert result.targets == ()
    assert sorted((g.kind, g.role) for g in result.gaps) == [("inaccessible", "source"), ("inaccessible", "still")]


def test_declared_version_that_does_not_match_the_file_is_a_conflict(tmp_path):
    board = scratch_board(tmp_path)
    board["assets"]["still"]["version"] = "0" * 40

    result = resolve({"boards": [board]}, tmp_path)

    assert result.targets == ()
    assert [(g.kind, g.role) for g in result.gaps] == [("conflicting-version", "still")]


def test_two_boards_declaring_one_asset_at_different_versions_conflict(tmp_path):
    first = scratch_board(tmp_path, "Shared")
    actual = blob_version((tmp_path / "Shared.png").read_bytes())
    first["assets"]["still"]["version"] = actual
    second = scratch_board(tmp_path, "Other")
    second["assets"]["still"] = {"path": "Shared.png", "version": "f" * 40}

    result = resolve({"boards": [first, second]}, tmp_path)

    assert result.targets == ()
    assert {(g.board, g.kind) for g in result.gaps} == {
        ("Shared", "conflicting-version"), ("Other", "conflicting-version"),
    }


def test_unapproved_board_or_reference_is_a_gap(tmp_path):
    unapproved_board = scratch_board(tmp_path, "Draft", approved=False)
    reference = scratch_board(tmp_path, "Ok")
    reference["assets"]["mood"] = {"url": "https://example.com/mood.png", "required": False, "approved": False}

    result = resolve({"boards": [unapproved_board, reference]}, tmp_path)

    assert [t.board for t in result.targets] == ["Ok"]
    assert all(a.role != "mood" for a in result.targets[0].assets)
    assert {(g.board, g.kind, g.role) for g in result.gaps} == {
        ("Draft", "unapproved", "source"), ("Draft", "unapproved", "still"), ("Ok", "unapproved", "mood"),
    }


def test_surface_must_be_declared_and_fit_inside_the_still(tmp_path):
    unplaced = scratch_board(tmp_path, "Unplaced")
    del unplaced["surface"]
    overflow = scratch_board(tmp_path, "Overflow", surface={"x": 200, "y": 0, "width": 390, "height": 844})

    result = resolve({"boards": [unplaced, overflow]}, tmp_path)

    assert result.targets == ()
    assert [(g.board, g.kind) for g in result.gaps] == [("Unplaced", "invalid"), ("Overflow", "invalid")]


def test_unknown_fidelity_is_a_gap(tmp_path):
    board = scratch_board(tmp_path, states=[{"state": "default", "fidelity": "pixel-perfect"}])

    result = resolve({"boards": [board]}, tmp_path)

    assert result.targets == ()
    assert [(g.kind, g.state) for g in result.gaps] == [("invalid", "default")]


def test_private_and_signed_links_never_reach_persisted_output():
    board = phone_board()
    board["assets"]["signed"] = {"url": SIGNED, "required": False}
    board["assets"]["private"] = {"url": PRIVATE, "required": False}
    board["assets"]["flagged"] = {"url": "https://designs.example.com/x.png", "private": True, "required": False}

    result = resolve({"boards": [board]}, ROOT)
    persisted = json.dumps(result.record())

    assert len(result.targets) == 3
    assert {(g.kind, g.role) for g in result.gaps} == {
        ("private-link", "signed"), ("private-link", "private"), ("private-link", "flagged"),
    }
    for secret in ("X-Amz-Signature", "abc123", "hunter2", "alice", "designs.example.com"):
        assert secret not in persisted
    assert "https://claude.ai/artifact/ShVtSkNkaqwoEug8yY9keL" in persisted


CANVAS = "https://claude.ai/artifact/ShVtSkNkaqwoEug8yY9keL"
STILL = f"{LIVE_QA}/stills/QaLanePhone.png"


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores directory permissions")
def test_unsearchable_directory_is_inaccessible_and_later_boards_still_resolve(tmp_path):
    locked = scratch_board(tmp_path, "Locked")
    (tmp_path / "restricted").mkdir()
    (tmp_path / "Locked.dc.html").rename(tmp_path / "restricted" / "Locked.dc.html")
    locked["assets"]["source"]["path"] = "restricted/Locked.dc.html"
    second = scratch_board(tmp_path, "Second")
    (tmp_path / "restricted").chmod(0)
    try:
        result = resolve({"boards": [locked, second]}, tmp_path)
    finally:
        (tmp_path / "restricted").chmod(0o755)

    assert [t.board for t in result.targets] == ["Second"]
    assert [(g.board, g.kind, g.role) for g in result.gaps] == [("Locked", "inaccessible", "source")]


@pytest.mark.parametrize("failing", ["stat", "read_bytes"])
def test_lookup_or_read_error_is_an_inaccessible_gap(tmp_path, monkeypatch, failing):
    locked = scratch_board(tmp_path, "Locked")
    second = scratch_board(tmp_path, "Second")
    original = getattr(Path, failing)

    def denied(self, *args, **kwargs):
        if self.name == "Locked.png":
            raise PermissionError(13, "Permission denied", str(self))
        return original(self, *args, **kwargs)

    monkeypatch.setattr(Path, failing, denied)
    result = resolve({"boards": [locked, second]}, tmp_path)

    assert [t.board for t in result.targets] == ["Second"]
    assert [(g.board, g.kind, g.role) for g in result.gaps] == [("Locked", "inaccessible", "still")]


@pytest.mark.parametrize("private_first", [True, False])
def test_privacy_flag_on_one_board_withholds_that_link_everywhere(private_first):
    flagged = phone_board(board="A")
    flagged["assets"]["canvas"] = {"url": CANVAS, "required": False, "private": True}
    plain = phone_board(board="B")
    boards = [flagged, plain] if private_first else [plain, flagged]

    result = resolve({"boards": boards}, ROOT)

    assert len(result.targets) == 6
    assert all(a.role != "canvas" for t in result.targets for a in t.assets)
    assert {(g.board, g.kind, g.role) for g in result.gaps} == {
        ("A", "private-link", "canvas"), ("B", "private-link", "canvas"),
    }
    assert CANVAS not in json.dumps(result.record())


def test_link_shaped_paths_never_reach_diagnostics():
    signed = phone_board(board="Signed")
    signed["assets"]["still"] = {"path": SIGNED}
    plain = phone_board(board="Plain")
    plain["assets"]["still"] = {"path": "https://designs.example.com/QaLanePhone.png"}

    result = resolve({"boards": [signed, plain]}, ROOT)
    persisted = json.dumps(result.record())

    assert result.targets == ()
    assert [(g.board, g.kind, g.role) for g in result.gaps] == [
        ("Signed", "private-link", "still"), ("Plain", "invalid", "still"),
    ]
    for leaked in ("X-Amz-Signature", "abc123", "bucket.s3", "designs.example.com", "://"):
        assert leaked not in persisted


def test_signed_link_in_free_text_is_not_persisted():
    board = phone_board()
    board["states"][0]["sample_fields"] = ["ticket", SIGNED]

    persisted = json.dumps(resolve({"boards": [board]}, ROOT).record())

    assert "abc123" not in persisted and "X-Amz-Signature" not in persisted


def test_shared_link_declared_at_two_versions_is_a_conflict():
    first = phone_board(board="A")
    first["assets"]["canvas"]["version"] = "v1"
    second = phone_board(board="B")
    second["assets"]["canvas"]["version"] = "v2"

    result = resolve({"boards": [first, second]}, ROOT)

    assert all(a.role != "canvas" for t in result.targets for a in t.assets)
    assert {(g.board, g.kind, g.role) for g in result.gaps} == {
        ("A", "conflicting-version", "canvas"), ("B", "conflicting-version", "canvas"),
    }


def test_full_and_abbreviated_pins_of_one_blob_agree():
    blob = blob_version((ROOT / STILL).read_bytes())
    first = phone_board(board="A")
    first["assets"]["still"]["version"] = blob
    second = phone_board(board="B")
    second["assets"]["still"]["version"] = blob[:8].upper()

    result = resolve({"boards": [first, second]}, ROOT)

    assert result.gaps == ()
    assert len(result.targets) == 6
    assert {a.version for t in result.targets for a in t.assets if a.role == "still"} == {blob}


@pytest.mark.parametrize("spelling", [STILL, f"./{STILL}", f"{LIVE_QA}/artboards/../stills/QaLanePhone.png"])
def test_differing_pins_conflict_however_the_shared_path_is_spelled(spelling):
    blob = blob_version((ROOT / STILL).read_bytes())
    first = phone_board(board="A")
    first["assets"]["still"]["version"] = blob
    second = phone_board(board="B")
    second["assets"]["still"] = {"path": spelling, "version": "f" * 40}

    result = resolve({"boards": [first, second]}, ROOT)

    assert result.targets == ()
    assert {(g.board, g.kind, g.role) for g in result.gaps} == {
        ("A", "conflicting-version", "still"), ("B", "conflicting-version", "still"),
    }


def test_pin_too_short_to_name_one_blob_is_invalid():
    board = phone_board()
    board["assets"]["still"]["version"] = blob_version((ROOT / STILL).read_bytes())[:2]

    result = resolve({"boards": [board]}, ROOT)

    assert result.targets == ()
    assert [(g.kind, g.role) for g in result.gaps] == [("invalid", "still")]


SCHEMELESS = SIGNED.removeprefix("https:")
APOSTROPHE = SIGNED.replace("QaLanePhone", "Team'sPhone")
SPACED = SIGNED.replace("QaLanePhone", "Team Phone")
HOST_ONLY = SIGNED.removeprefix("https://")


@pytest.mark.parametrize("link", [SIGNED, SCHEMELESS, APOSTROPHE, SPACED, HOST_ONLY])
@pytest.mark.parametrize("where", ["still path", "sample field", "invariant", "board name"])
def test_signed_link_is_never_persisted_however_it_is_spelled(link, where):
    board = phone_board()
    if where == "still path":
        board["assets"]["still"] = {"path": link}
    elif where == "sample field":
        board["states"][0]["sample_fields"] = ["ticket", link]
    elif where == "invariant":
        board["states"][0]["invariants"] = [f"see {link} for the layout"]
    else:
        board["board"] = link

    persisted = json.dumps(resolve({"boards": [board]}, ROOT).record())

    assert "abc123" not in persisted and "X-Amz-Signature" not in persisted


@pytest.mark.parametrize("link", [SIGNED, SCHEMELESS, APOSTROPHE, HOST_ONLY])
def test_signed_still_path_is_a_private_link_gap(link):
    board = phone_board()
    board["assets"]["still"] = {"path": link}

    result = resolve({"boards": [board]}, ROOT)

    assert result.targets == ()
    assert [(g.kind, g.role) for g in result.gaps] == [("private-link", "still")]


@pytest.mark.parametrize("private_first", [True, False])
def test_private_link_never_corrupts_a_longer_approved_link(private_first):
    flagged = phone_board(board="A")
    flagged["assets"]["canvas"] = {"url": "https://example.org/board/12", "private": True, "required": False}
    plain = phone_board(board="B")
    plain["assets"]["canvas"] = {"url": "https://example.org/board/123", "required": False}
    plain["states"][0]["sample_fields"] = ["https://example.org/board/123", "https://example.org/board/12."]
    boards = [flagged, plain] if private_first else [plain, flagged]

    result = resolve({"boards": boards}, ROOT)
    record = result.record()

    assert {(g.board, g.kind, g.role) for g in result.gaps} == {("A", "private-link", "canvas")}
    canvases = [a["url"] for t in record["targets"] for a in t["assets"] if a["role"] == "canvas"]
    assert canvases == ["https://example.org/board/123"] * 3
    fields = [t["sample_fields"] for t in record["targets"] if t["board"] == "B" and t["state"] == "lane-error"]
    assert fields == [["https://example.org/board/123", "<private link>."]]


BOARD_12 = "https://example.org/board/12"


@pytest.mark.parametrize("wrapped", [
    f"See <{BOARD_12}> for layout", f"canvas={BOARD_12}", f"[board]({BOARD_12})",
    f'"{BOARD_12}"', f"`{BOARD_12}`", f"{BOARD_12}|{BOARD_12}", f"x{BOARD_12}, then", f"at:{BOARD_12}",
])
def test_private_link_is_withheld_from_prose_whatever_wraps_it(wrapped):
    flagged = phone_board()
    flagged["assets"]["canvas"] = {"url": BOARD_12, "private": True, "required": False}
    flagged["states"][0]["invariants"] = [wrapped]
    flagged["states"][0]["sample_fields"] = [wrapped]

    result = resolve({"boards": [flagged]}, ROOT)

    assert [(g.kind, g.role) for g in result.gaps] == [("private-link", "canvas")]
    assert BOARD_12 not in json.dumps(result.record())


@pytest.mark.parametrize("private_first", [True, False])
@pytest.mark.parametrize("private_url, public_url", [
    ("https://example.org/board?title=Go", "https://example.org/board?title=Go!"),
    ("https://example.org/board/12", "https://example.org/board/12)"),
    ("https://example.org/board/12", "https://example.org/board/12."),
])
def test_private_link_never_corrupts_another_assets_url(private_first, private_url, public_url):
    flagged = phone_board(board="A")
    flagged["assets"]["canvas"] = {"url": private_url, "private": True, "required": False}
    plain = phone_board(board="B")
    plain["assets"]["canvas"] = {"url": public_url, "required": False}
    boards = [flagged, plain] if private_first else [plain, flagged]

    result = resolve({"boards": boards}, ROOT)
    record = result.record()

    assert {(g.board, g.kind, g.role) for g in result.gaps} == {("A", "private-link", "canvas")}
    canvases = {t["board"]: a["url"] for t in record["targets"] for a in t["assets"] if a["role"] == "canvas"}
    assert canvases == {"B": public_url}
