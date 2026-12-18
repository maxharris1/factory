from __future__ import annotations

import dataclasses
import functools
import hashlib
import hmac
import json
import os
import secrets
import shutil
from pathlib import Path

import pytest

from lib import qa_stage_series as series
from lib.qa_stage_budget import parse_policy
from lib.qa_stage_replay import ReplaySpec
from lib.qa_stage_series import MAX_SLOTS, SettingsMismatch, StudyError, StudySettings, init_study, open_study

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


def test_init_study_freezes_scope_code_policy_spec_resolution_window_and_cadence(tmp_path):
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
    before = tree(root)
    assert open_study(root, reordered) == study
    assert tree(root) == before


def invalid(**changes):
    return lambda: dataclasses.replace(SETTINGS, **changes)


def nothing(root):
    return None


def existing_study(root):
    init_study(root, SETTINGS)


def keeps_original(root):
    key = (root / "key").read_bytes()
    assert open_study(root, SETTINGS).key == key


@pytest.mark.parametrize(("prepare", "target", "build", "token"), [
    *[(nothing, "study", build, token) for build, token in [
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
    ]],
    (lambda root: root.mkdir(), "study", lambda: SETTINGS, "exists"),
    (existing_study, "study", lambda: SETTINGS, "exists"),
    (nothing, "missing/study", lambda: SETTINGS, "unwritable"),
])
def test_init_study_refuses_off_grid_settings_or_an_existing_study(tmp_path, prepare, target, build, token):
    prepare(tmp_path / "study")
    before = tree(tmp_path)
    with pytest.raises(StudyError) as refused:
        init_study(tmp_path / target, build())
    assert str(refused.value) == token
    assert tree(tmp_path) == before
    if prepare is existing_study:
        keeps_original(tmp_path / "study")


def other_policy(**changes):
    raw = {
        "name": "experimental", "version": 1,
        "entries": [{
            "project": PROJECT, "provider": "claude-cloud", "stage": ["CHECKOUT_DONE", "BOOT_STARTED"],
            "lane_role": "head", "stratum": "first", "shadow_seconds": 120,
        }],
    }
    entry = changes.pop("entry", {})
    raw.update(changes)
    raw["entries"][0].update(entry)
    return parse_policy(raw)


def edited_code(root, monkeypatch):
    copy = root.parent / "lib-copy"
    copy.mkdir()
    lib = Path(series.__file__).resolve().parent
    for name in COMPARISON_MODULES:
        shutil.copy(lib / f"{name}.py", copy / f"{name}.py")
    target = copy / "qa_stage_clock.py"
    body = bytearray(target.read_bytes())
    body[-1] ^= 1
    target.write_bytes(bytes(body))
    monkeypatch.setattr(series, "code_digest", functools.partial(series.code_digest, copy))


def write(name, data):
    return lambda root, monkeypatch: (root / name).write_bytes(data)


def remove(name):
    return lambda root, monkeypatch: (root / name).unlink()


def respaced(root, monkeypatch):
    manifest = json.loads((root / "study.json").read_bytes())
    (root / "study.json").write_bytes(json.dumps(manifest, sort_keys=True).encode())


def no_change(root, monkeypatch):
    return None


def changed(**changes):
    return dataclasses.replace(SETTINGS, **changes)


@pytest.mark.parametrize(("damage", "settings", "error", "token"), [
    (no_change, changed(projects=(PROJECT, OTHER, "owner/third")), SettingsMismatch, "scope"),
    (no_change, changed(projects=(PROJECT,)), SettingsMismatch, "scope"),
    (no_change, changed(projects=(PROJECT, "owner/third")), SettingsMismatch, "scope"),
    (no_change, changed(policy=other_policy(version=2)), SettingsMismatch, "policy"),
    (no_change, changed(policy=other_policy(name="control")), SettingsMismatch, "policy"),
    (no_change, changed(policy=other_policy(entry={"shadow_seconds": 180})), SettingsMismatch, "policy"),
    (no_change, changed(resolution_seconds=60), SettingsMismatch, "resolution_seconds"),
    (no_change, changed(window_start=T0 - 60), SettingsMismatch, "window"),
    (no_change, changed(window_stop=T0 + 7200), SettingsMismatch, "window"),
    (no_change, changed(cadence_seconds=90), SettingsMismatch, "cadence_seconds"),
    (no_change, changed(stale_after=120), SettingsMismatch, "spec"),
    (no_change, changed(fixed_seconds=600.0), SettingsMismatch, "spec"),
    (edited_code, SETTINGS, SettingsMismatch, "code"),
    (write("key", secrets.token_bytes(32)), SETTINGS, SettingsMismatch, "scope"),
    (write("key", secrets.token_bytes(31)), SETTINGS, StudyError, "key"),
    (remove("key"), SETTINGS, StudyError, "key"),
    (remove("study.json"), SETTINGS, StudyError, "manifest"),
    (write("study.json", b"{not json"), SETTINGS, StudyError, "manifest"),
    (write("study.json", b"\xff\xfe"), SETTINGS, StudyError, "manifest"),
    (write("study.json", b"[]"), SETTINGS, StudyError, "manifest"),
    (respaced, SETTINGS, StudyError, "manifest"),
], ids=[
    "project-added", "project-dropped", "project-swapped", "policy-version", "policy-name", "policy-entry",
    "resolution", "window-start", "window-stop", "cadence", "stale-after", "fixed-seconds", "code",
    "key-replaced", "key-truncated", "key-removed", "manifest-removed", "manifest-not-json",
    "manifest-not-utf8", "manifest-not-object", "manifest-respaced",
])
def test_open_study_refuses_each_mismatched_setting(tmp_path, monkeypatch, damage, settings, error, token):
    root = tmp_path / "study"
    init_study(root, SETTINGS)
    damage(root, monkeypatch)
    before = tree(root)
    with pytest.raises(StudyError) as refused:
        open_study(root, settings)
    assert type(refused.value) is error
    assert str(refused.value) == token
    assert tree(root) == before
    assert refused.value.__cause__ is None
    for text in (str(refused.value), repr(refused.value)):
        assert not any(slug.casefold() in text.casefold() for slug in (PROJECT, OTHER, "owner/third"))
        assert str(tmp_path) not in text


def test_open_study_refuses_a_missing_root(tmp_path):
    with pytest.raises(StudyError) as refused:
        open_study(tmp_path / "study", SETTINGS)
    assert type(refused.value) is StudyError and str(refused.value) == "manifest"
    assert list(tmp_path.iterdir()) == []
