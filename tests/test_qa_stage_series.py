from __future__ import annotations

import dataclasses
import hashlib
import hmac
import json
import os
from pathlib import Path

import pytest

from lib import qa_stage_series as series
from lib.qa_stage_budget import parse_policy
from lib.qa_stage_replay import ReplaySpec
from lib.qa_stage_series import MAX_SLOTS, StudyError, StudySettings, init_study

PROJECT = "Owner/Project"
OTHER = "owner/second-repo"
T0 = 1_800_000_000.0
POLICY = parse_policy({
    "name": "experimental",
    "version": 1,
    "entries": [{
        "project": PROJECT,
        "provider": "claude-cloud",
        "stage": ["CHECKOUT_DONE", "BOOT_STARTED"],
        "lane_role": "head",
        "stratum": "first",
        "shadow_seconds": 120,
    }],
})
SETTINGS = StudySettings(
    projects=(PROJECT, OTHER), policy=POLICY, resolution_seconds=30,
    window_start=T0, window_stop=T0 + 3600, cadence_seconds=60, stale_after=90,
)
COMPARISON_MODULES = (
    "qa_stage_series", "qa_stage_replay", "qa_stage_watch", "qa_stage_clock", "qa_stage_budget",
    "qa_lane_progress", "qa_lane_diagnosis",
)


def tree(root: Path) -> dict[str, tuple[int, bytes | None, int]]:
    found = {}
    for path in [root, *sorted(root.rglob("*"))]:
        info = path.lstat()
        body = path.read_bytes() if path.is_file() else None
        found[str(path.relative_to(root))] = (info.st_mode & 0o7777, body, info.st_mtime_ns)
    return found


def contents(root: Path) -> dict[str, tuple[int, bytes | None]]:
    return {name: (mode, body) for name, (mode, body, _) in tree(root).items()}


@pytest.fixture(params=[0o000, 0o022, 0o277], ids=lambda mask: f"umask-{mask:03o}")
def umask(request):
    previous = os.umask(request.param)
    try:
        yield request.param
    finally:
        os.umask(previous)


def failing_replace(name):
    real = os.replace

    def replace(src, dst, *args, **kwargs):
        if Path(dst).name == name:
            raise OSError(28, "No space left on device")
        return real(src, dst, *args, **kwargs)
    return replace


def test_private_write_is_atomic_and_owner_only(tmp_path, umask, monkeypatch):
    root = tmp_path / "study"
    study = init_study(root, SETTINGS)
    assert study.root == root
    assert root.stat().st_mode & 0o7777 == 0o700
    assert sorted(p.name for p in root.iterdir()) == ["key", "study.json"]
    assert {p.name: p.stat().st_mode & 0o7777 for p in root.iterdir()} == {"key": 0o600, "study.json": 0o600}
    manifest = (root / "study.json").read_bytes().decode().casefold()
    assert PROJECT.casefold() not in manifest and OTHER.casefold() not in manifest

    target = root / "new.json"
    before = contents(root)
    monkeypatch.setattr(os, "replace", failing_replace("new.json"))
    with pytest.raises(OSError):
        series._write_private(target, b"partial")
    assert not target.exists()
    assert contents(root) == before
    monkeypatch.setattr(os, "replace", failing_replace("study.json"))
    with pytest.raises(OSError):
        series._write_private(root / "study.json", b"replacement")
    assert contents(root) == before

    failed = tmp_path / "failed"
    with pytest.raises(StudyError) as refused:
        init_study(failed, SETTINGS)
    assert str(refused.value) == "unwritable"
    assert not failed.exists()
    assert refused.value.__cause__ is None and refused.value.__suppress_context__
    for text in (str(refused.value), repr(refused.value)):
        assert PROJECT.casefold() not in text.casefold() and str(tmp_path) not in text


def test_init_study_writes_independently_computed_manifest(tmp_path):
    root = tmp_path / "study"
    study = init_study(root, SETTINGS)
    raw = (root / "study.json").read_bytes()
    manifest = json.loads(raw)
    key = (root / "key").read_bytes()
    assert len(key) == 32 and study.key == key
    assert study.settings == hashlib.sha256(raw).hexdigest()

    lib = Path(__file__).resolve().parent.parent / "lib"
    files = [[name, hashlib.sha256((lib / f"{name}.py").read_bytes()).hexdigest()] for name in COMPARISON_MODULES]
    scope = sorted(
        hmac.new(key, json.dumps(["project", slug.casefold()], separators=(",", ":")).encode(), "sha256")
        .hexdigest()[:16]
        for slug in (PROJECT, OTHER)
    )
    spec = ReplaySpec(PROJECT, POLICY, T0, T0 + 3600, poll_seconds=60, stale_after=90, fixed_seconds=420.0)
    assert manifest == {
        "schema": 1,
        "scope": scope,
        "code": hashlib.sha256(json.dumps(files, separators=(",", ":")).encode()).hexdigest(),
        "policy": {"name": "experimental", "version": 1, "digest": POLICY.digest},
        "spec": spec.digest,
        "resolution_seconds": 30,
        "window": [T0, T0 + 3600],
        "cadence_seconds": 60.0,
    }
    assert raw == json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode()

    reordered = dataclasses.replace(SETTINGS, projects=(OTHER.upper(), PROJECT.lower()))
    assert series.manifest_bytes(reordered, key, manifest["code"]) == raw


def invalid(**changes):
    return lambda: dataclasses.replace(SETTINGS, **changes)


@pytest.mark.parametrize(("build", "token"), [
    (invalid(resolution_seconds=0), "resolution"),
    (invalid(resolution_seconds=-30), "resolution"),
    (invalid(resolution_seconds=1.5), "resolution"),
    (invalid(resolution_seconds=True), "resolution"),
    (invalid(cadence_seconds=0), "window"),
    (invalid(window_stop=T0 - 60), "window"),
    (invalid(window_start=float("nan")), "window"),
    (invalid(window_start=True), "window"),
    (invalid(window_start=T0 + 10), "off-grid"),
    (invalid(window_stop=T0 + 3610), "off-grid"),
    (invalid(cadence_seconds=45), "off-grid"),
    (invalid(window_stop=T0 + 30 * MAX_SLOTS, cadence_seconds=30), "too-many-slots"),
    (invalid(projects=()), "projects"),
    (invalid(projects=(PROJECT, " ")), "projects"),
    (invalid(projects=(PROJECT, PROJECT.upper())), "projects"),
    (invalid(projects=[PROJECT]), "projects"),
    (invalid(policy=dataclasses.replace(POLICY, name=f"tuned for {PROJECT.upper()}")), "policy"),
    (invalid(stale_after=0), "spec"),
])
def test_init_study_refuses_invalid_settings_and_existing_targets(tmp_path, build, token):
    before = tree(tmp_path)
    with pytest.raises(StudyError) as refused:
        init_study(tmp_path / "study", build())
    assert str(refused.value) == token
    assert tree(tmp_path) == before


@pytest.mark.parametrize(("prepare", "target", "token"), [
    (lambda root: root.mkdir(), "study", "exists"),
    (lambda root: init_study(root, SETTINGS), "study", "exists"),
    (lambda root: None, "missing/study", "unwritable"),
])
def test_init_study_refuses_existing_or_unreachable_targets(tmp_path, prepare, target, token):
    prepare(tmp_path / "study")
    before = tree(tmp_path)
    with pytest.raises(StudyError) as refused:
        init_study(tmp_path / target, SETTINGS)
    assert str(refused.value) == token
    assert tree(tmp_path) == before
