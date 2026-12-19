from __future__ import annotations

import dataclasses
import functools
import hashlib
import hmac
import json
import math
import os
import re
import secrets
import shutil
import socket
import sqlite3
import subprocess
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import get_args

import pytest

from lib import qa_stage_series as series
from lib.brief.qa import LaneKind
from lib.qa_lane_progress import (
    BRIEF_REFUSED,
    PROVIDER_STATES,
    STOP_REPLY_CLASSES,
    Attempt,
    LaneProgress,
    LaunchFailureClass,
    Milestone,
    ObservationRecord,
    ProgressRecorder,
    ProviderState,
    ReadTally,
    StopReply,
    Upload,
    _parse_observation,
    _parse_payload,
    _serialize,
    _serialize_observation,
    fold_read,
    observe,
)
from lib.qa_stage_budget import Stratum, parse_policy
from lib.qa_stage_replay import (
    HeldOutcome, OutcomeKind, ReplaySpec, load_outcomes, load_snapshots, reconcile, replay,
)
from lib.qa_stage_series import (
    MAX_CONFLICTS_PER_SLOT,
    MAX_SLOTS,
    Seal,
    SealReason,
    SettingsMismatch,
    StudyError,
    StudySettings,
    Tick,
    export_tick,
    init_study,
    open_study,
    seal_study,
)
from lib.qa_stage_watch import load_watch_inputs
from scripts.qa_stage_replay import main as replay_cli
from scripts.qa_stage_series import main as series_cli

PROJECT = "Owner/Project"
OTHER = "owner/second-repo"
T0 = 1_800_000_000.0
POLICY_RAW = {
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
}
POLICY = parse_policy(POLICY_RAW)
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


MISMATCHES = pytest.mark.parametrize(("damage", "settings", "error", "token"), [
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


@MISMATCHES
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


def lane(
    lane_id, *, attempt=1, runner="claude-cloud", run_id="run-1", repo=PROJECT, pr=7, kind="head", started=0,
    state="running", finished=None, reason=None, unreadable=False,
):
    row = {
        "lane_id": lane_id, "run_id": run_id, "repo": repo, "pr": pr, "kind": kind, "slice": None,
        "head": "abc", "runner": runner, "attempt": attempt,
        "started_at": "unreadable" if unreadable else T0 + started,
        "finished_at": None if finished is None else T0 + finished, "state": state, "reason": reason,
    }
    if unreadable:
        row["lifecycle_unreadable"] = True
    return row


def write_attempt(root, attempt, milestones, reads=None, failed=(), **fields):
    recorder = ProgressRecorder(root)
    progress = LaneProgress(attempt)
    for offset, milestone in milestones:
        progress = observe(progress, attempt, milestone, T0 + offset)
    recorder.save(dataclasses.replace(progress, **fields))
    if reads is not None:
        record = ObservationRecord(attempt)
        for offset in reads:
            record = fold_read(record, T0 + offset, ReadTally(listed=True))
        for offset in failed:
            record = fold_read(record, T0 + offset, ReadTally(listed=False))
        recorder._save_observation(record)


def write_reads(root, attempt, events):
    record = ObservationRecord(attempt)
    for offset, read in events:
        record = fold_read(record, T0 + offset, read)
    ProgressRecorder(root)._save_observation(record)


def write_export(path, lanes):
    path.write_text("".join(json.dumps(row) + "\n" for row in lanes), encoding="utf-8")
    return path


def write_db(path, lanes):
    conn = sqlite3.connect(path)
    conn.executescript(
        "CREATE TABLE qa_runs (run_id TEXT, repo TEXT, ticket_id TEXT, head TEXT);"
        "CREATE TABLE qa_lanes (lane_id TEXT, run_id TEXT, kind TEXT, slice TEXT, runner TEXT, attempt INTEGER,"
        " started_at REAL, finished_at REAL, state TEXT, reason TEXT);"
    )
    for run_id, repo, pr in {(row["run_id"], row["repo"], str(row["pr"])) for row in lanes}:
        conn.execute("INSERT INTO qa_runs VALUES (?, ?, ?, 'abc')", (run_id, repo, pr))
    for row in lanes:
        conn.execute(
            "INSERT INTO qa_lanes VALUES (?, ?, ?, NULL, ?, ?, ?, ?, ?, ?)",
            (
                row["lane_id"], row["run_id"], row["kind"], row["runner"], row["attempt"], row["started_at"],
                row["finished_at"], row["state"], row["reason"],
            ),
        )
    conn.commit()
    conn.close()
    return path


def keyed(key, domain, *parts):
    return hmac.new(key, json.dumps([domain, *parts], separators=(",", ":")).encode(), "sha256").hexdigest()[:16]


def header(root, slot, status, **extra):
    settings = hashlib.sha256((root / "study.json").read_bytes()).hexdigest()
    return {"schema": 1, "settings": settings, "slot": slot, "at": T0 + 60 * slot, "status": status, **extra}


@MISMATCHES
def test_export_refuses_each_mismatched_setting(tmp_path, monkeypatch, damage, settings, error, token):
    root = tmp_path / "study"
    init_study(root, SETTINGS)
    damage(root, monkeypatch)
    (tmp_path / "progress").mkdir()
    export = write_export(tmp_path / "lanes.jsonl", [lane("lane-a")])
    with pytest.raises(StudyError) as expected:
        open_study(root, settings)
    before = tree(root)
    with pytest.raises(StudyError) as refused:
        export_tick(root, settings, at=T0, progress=tmp_path / "progress", observations=export)
    assert type(refused.value) is type(expected.value) is error
    assert str(refused.value) == token
    assert tree(root) == before and not (root / "ticks").exists()
    assert refused.value.__cause__ is None
    for text in (str(refused.value), repr(refused.value)):
        assert not any(slug.casefold() in text.casefold() for slug in (PROJECT, OTHER, "owner/third"))
        assert str(tmp_path) not in text


def test_export_refuses_an_off_grid_or_out_of_window_tick(tmp_path):
    root = tmp_path / "study"
    init_study(root, SETTINGS)
    progress = tmp_path / "progress"
    progress.mkdir()
    export = write_export(tmp_path / "lanes.jsonl", [])
    db = write_db(tmp_path / "snapshot.db", [])
    before = tree(root)
    for at, sources, token in [
        (T0 + 30, {"observations": export}, "off-grid"),
        (T0 + 0.5, {"observations": export}, "off-grid"),
        (float("nan"), {"observations": export}, "off-grid"),
        (float("inf"), {"observations": export}, "off-grid"),
        (True, {"observations": export}, "off-grid"),
        (T0 - 60, {"observations": export}, "out-of-window"),
        (T0 + 3600 + 60, {"observations": export}, "out-of-window"),
        (T0, {"observations": export, "db": db}, "source"),
        (T0, {}, "source"),
    ]:
        with pytest.raises(StudyError) as refused:
            export_tick(root, SETTINGS, at=at, progress=progress, **sources)
        assert type(refused.value) is StudyError and str(refused.value) == token
        assert tree(root) == before

    assert export_tick(root, SETTINGS, at=T0 + 60, progress=progress, observations=export) == Tick(1, "ok")
    assert sorted(p.name for p in (root / "ticks").iterdir()) == ["1.json"]


def empty_export(tmp_path):
    return {"observations": write_export(tmp_path / "lanes.jsonl", [])}


def out_of_scope_export(tmp_path):
    return {"observations": write_export(tmp_path / "lanes.jsonl", [lane("lane-z", repo="other/project")])}


def out_of_scope_db(tmp_path):
    return {"db": write_db(tmp_path / "snapshot.db", [lane("lane-z", repo="other/project")])}


def missing_export(tmp_path):
    return {"observations": tmp_path / "missing.jsonl"}


def broken_export(tmp_path):
    (tmp_path / "lanes.jsonl").write_text("{not json\n", encoding="utf-8")
    return {"observations": tmp_path / "lanes.jsonl"}


def missing_db(tmp_path):
    return {"db": tmp_path / "missing.db"}


def garbage_db(tmp_path):
    (tmp_path / "snapshot.db").write_bytes(secrets.token_bytes(4096))
    return {"db": tmp_path / "snapshot.db"}


def zero_byte_db(tmp_path):
    (tmp_path / "snapshot.db").write_bytes(b"")
    return {"db": tmp_path / "snapshot.db"}


def schema_db(path, script, journal="DELETE"):
    conn = sqlite3.connect(path)
    conn.execute(f"PRAGMA journal_mode={journal}")
    conn.executescript(script)
    conn.close()
    return {"db": path}


def unrelated_schema_db(tmp_path):
    return schema_db(tmp_path / "snapshot.db", "CREATE TABLE notes (body TEXT);")


def unrelated_schema_journal_db(tmp_path):
    sources = schema_db(tmp_path / "snapshot.db", "CREATE TABLE notes (body TEXT);", journal="TRUNCATE")
    assert (tmp_path / "snapshot.db-journal").exists()
    return sources


def runs_only_db(tmp_path):
    return schema_db(tmp_path / "snapshot.db", "CREATE TABLE qa_runs (run_id TEXT, repo TEXT, ticket_id TEXT, head TEXT);")


def empty_schema_db(tmp_path):
    return {"db": write_db(tmp_path / "snapshot.db", [])}


def no_progress(tmp_path):
    (tmp_path / "progress").rmdir()
    return empty_export(tmp_path)


def progress_file(tmp_path):
    (tmp_path / "progress").rmdir()
    (tmp_path / "progress").write_text("{}", encoding="utf-8")
    return empty_export(tmp_path)


@pytest.mark.parametrize(("source", "reason"), [
    (empty_export, None), (out_of_scope_export, None), (out_of_scope_db, None),
    (missing_export, "lanes-unreadable"), (broken_export, "lanes-unreadable"),
    (missing_db, "lanes-unreadable"), (garbage_db, "lanes-unreadable"),
    (empty_schema_db, None), (zero_byte_db, "lanes-unreadable"), (unrelated_schema_db, "lanes-unreadable"),
    (unrelated_schema_journal_db, "lanes-unreadable"), (runs_only_db, "lanes-unreadable"),
    (no_progress, "progress-unreadable"), (progress_file, "progress-unreadable"),
], ids=lambda value: getattr(value, "__name__", value))
def test_empty_source_is_an_ok_tick_and_unreadable_inputs_are_missed(tmp_path, source, reason):
    root = tmp_path / "study"
    study = init_study(root, SETTINGS)
    (tmp_path / "progress").mkdir()
    sources = source(tmp_path)

    tick = export_tick(root, SETTINGS, at=T0, progress=tmp_path / "progress", **sources)

    raw = (root / "ticks" / "0.json").read_bytes()
    assert (root / "ticks").stat().st_mode & 0o7777 == 0o700
    assert (root / "ticks" / "0.json").stat().st_mode & 0o7777 == 0o600
    if reason is None:
        assert tick == Tick(0, "ok")
        projects = {keyed(study.key, "project", slug.casefold()): [] for slug in (PROJECT, OTHER)}
        assert json.loads(raw) == header(root, 0, "ok", projects=projects)
        assert (root / "held").stat().st_mode & 0o7777 == 0o700
        assert (root / "held" / "0.json").stat().st_mode & 0o7777 == 0o600
        held = header(root, 0, "ok", projects=projects)
        del held["status"]
        assert held_file(root, 0) == held
    else:
        assert tick == Tick(0, "missed", reason)
        assert json.loads(raw) == header(root, 0, "missed", reason=reason)
        assert not (root / "held").exists()
    assert raw == json.dumps(json.loads(raw), sort_keys=True, separators=(",", ":")).encode()
    text = raw.decode().casefold()
    assert str(tmp_path).casefold() not in text
    assert not any(word in text for word in (PROJECT.casefold(), OTHER.casefold(), "error", "json", "database"))


M = Milestone
AT = T0 + 600
POOL_MEMBER = "0123456789.abcdef0123"
ROW_KEYS = {
    "attempt", "recorder", "pr", "runner", "role", "number", "input_status", "input_reason", "progress", "record",
}
IDENTITY_KEYS = {"lane_id", "run_id", "attempt", "runner", "pool_member"}


def study_lanes():
    return [
        lane("lid-a"),
        lane("lid-a", attempt=2, runner="codex-cloud", started=5),
        lane("lid-b", kind="base-check", started=10),
        lane("lid-c", attempt=None, started=15),
        lane("lid-d", started=900),
        lane("a/b", started=20),
        lane("lid-e", runner="Odd Runner", kind="smoke", started=25),
        lane("lid-f", started=30, state="gap", finished=300, reason="launch-failed:LaunchFailed"),
        lane("lid-g", started=35, state="gap", finished=310, reason=BRIEF_REFUSED),
        lane("lid-h", started=40, state="zombie", reason="stuck somewhere"),
        lane("lid-u", started=45, unreadable=True),
        lane("lid-x", run_id="run-2", repo=OTHER.upper(), pr="12"),
        lane("lid-z", run_id="run-9", repo="other/project", pr=3),
    ]


def write_sources(directory, lanes, source):
    directory.mkdir()
    if source == "export":
        return {"observations": write_export(directory / "lanes.jsonl", lanes)}
    return {"db": write_db(directory / "snapshot.db", lanes)}


def redacted(payload):
    return {name: value for name, value in payload.items() if name not in IDENTITY_KEYS}


def held_file(root, slot):
    return json.loads((root / "held" / f"{slot}.json").read_bytes())


@pytest.mark.parametrize("source", ["export", "db"])
def test_export_binds_every_attempt_to_keyed_pseudonyms_and_copies_redacted_inputs(tmp_path, source):
    root = tmp_path / "study"
    study = init_study(root, SETTINGS)
    progress = tmp_path / "progress"
    reads = range(0, 570, 30)
    write_attempt(
        progress, Attempt("lid-a", "run-1", 1, "claude-cloud"), [(0, M.RUNNER_ACCEPTED), (60, M.CHECKOUT_DONE)],
        reads, failed=(570, 590), pool_member=POOL_MEMBER, uploads={"checkout": Upload(T0 + 70, "ok")},
        provider=ProviderState("running", T0 + 80),
    )
    write_attempt(progress, Attempt("lid-a", "run-1", 2, "codex-cloud"), [(5, M.RUNNER_ACCEPTED)])
    write_attempt(
        progress, Attempt("lid-f", "run-1", 1, "claude-cloud"), [(30, M.RUNNER_ACCEPTED)],
        launch_failure=LaunchFailureClass.CLI_REJECTED,
    )
    write_attempt(progress, Attempt("lid-x", "run-2", 1, "claude-cloud"), [(0, M.RUNNER_ACCEPTED)], reads)
    lanes = study_lanes()
    sources = write_sources(tmp_path / "full", lanes, source)

    assert export_tick(root, SETTINGS, at=AT, progress=progress, **sources) == Tick(10, "ok")

    raw = (root / "ticks" / "10.json").read_bytes()
    held_raw = (root / "held" / "10.json").read_bytes()
    tick, held = json.loads(raw), json.loads(held_raw)
    assert (root / "held").stat().st_mode & 0o7777 == 0o700
    assert (root / "held" / "10.json").stat().st_mode & 0o7777 == 0o600
    assert held_raw == series._canonical(held)
    key = (root / "key").read_bytes()
    assert key == study.key
    project, other = (keyed(key, "project", slug.casefold()) for slug in (PROJECT, OTHER))
    assert set(tick["projects"]) == {project, other}

    def attempt_name(slug, lane_id, run_id, number, runner):
        return keyed(key, "attempt", slug.casefold(), lane_id, run_id, str(number), runner)

    def row(slug, lane_id, run_id, number, runner, role, status, reason, pr):
        bound = number is not None
        return {
            "attempt": attempt_name(slug, lane_id, run_id, number, runner) if bound else None,
            "recorder": keyed(key, "recorder", lane_id, run_id, str(number), runner) if bound else None,
            "pr": keyed(key, "pr", slug.casefold(), pr),
            "runner": (runner if runner == runner.lower() and " " not in runner else "other") if bound else None,
            "role": role,
            "number": number,
            "input_status": status,
            "input_reason": reason,
        }
    expected = {
        project: [
            row(PROJECT, "lid-a", "run-1", 1, "claude-cloud", "head", "bound", None, "7"),
            row(PROJECT, "lid-a", "run-1", 2, "codex-cloud", "head", "missing-input", "observation-missing", "7"),
            row(PROJECT, "lid-b", "run-1", 1, "claude-cloud", "base-check", "missing-input", "progress-missing", "7"),
            row(PROJECT, "", "", None, "", None, "incompatible-input", "lane-identity-unreadable", "7"),
            row(PROJECT, "lid-d", "run-1", 1, "claude-cloud", "head", "incompatible-input", "lane-after-snapshot", "7"),
            row(PROJECT, "", "", None, "", None, "incompatible-input", "lane-identity-unreadable", "7"),
            row(PROJECT, "lid-e", "run-1", 1, "Odd Runner", "other", "missing-input", "progress-missing", "7"),
            row(PROJECT, "lid-f", "run-1", 1, "claude-cloud", "head", "missing-input", "observation-missing", "7"),
            row(PROJECT, "lid-g", "run-1", 1, "claude-cloud", "head", "missing-input", "progress-missing", "7"),
            row(PROJECT, "lid-h", "run-1", 1, "claude-cloud", "head", "incompatible-input", "lane-state-unknown", "7"),
            row(
                PROJECT, "lid-u", "run-1", 1, "claude-cloud", "head", "incompatible-input",
                "lane-lifecycle-inconsistent", "7",
            ),
        ],
        other: [row(OTHER, "lid-x", "run-2", 1, "claude-cloud", "head", "bound", None, "12")],
    }
    for name, rows in tick["projects"].items():
        assert all(set(r) == ROW_KEYS for r in rows)
        identity = [{k: v for k, v in r.items() if k not in ("progress", "record")} for r in rows]
        assert sorted(identity, key=series._canonical) == sorted(expected[name], key=series._canonical)

    reference = write_sources(tmp_path / "reference", [item for item in lanes if item["lane_id"] != "a/b"], source)
    moment = datetime.fromtimestamp(AT, timezone.utc)
    watched = {}
    for slug, name in ((PROJECT, project), (OTHER, other)):
        watch = load_watch_inputs(
            project=slug, progress=progress, cutoff=moment, snapshot_at=moment, policy=POLICY, **reference,
        )
        wanted = Counter((r.status, r.reason) for r in watch.rows)
        if slug == PROJECT:
            wanted[("incompatible-input", "lane-identity-unreadable")] += 1
        assert Counter((r["input_status"], r["input_reason"]) for r in tick["projects"][name]) == wanted
        for item in watch.rows:
            if item.attempt is not None:
                a = item.attempt
                watched[attempt_name(slug, a.lane_id, a.run_id, a.attempt, a.runner)] = item

    rows = [r for name in (project, other) for r in tick["projects"][name]]
    for r in rows:
        if r["attempt"] is None:
            assert r["progress"] is r["record"] is None
            continue
        item = watched[r["attempt"]]
        assert r["progress"] == (None if item.progress is None else redacted(_serialize(item.progress)))
        assert r["record"] == (redacted(_serialize_observation(item.record)) if item.status == "bound" else None)
        a = item.attempt
        names = {"lane_id": a.lane_id, "run_id": a.run_id, "attempt": a.attempt, "runner": a.runner}
        if r["progress"] is not None:
            assert _parse_payload({**r["progress"], **names}, a, activity_observable=True) == (
                dataclasses.replace(item.progress, pool_member=None), None,
            )
        if r["record"] is not None:
            assert _parse_observation({**r["record"], **names}, a) == item.record
        if r["input_status"] == "incompatible-input" or r["input_reason"] == "progress-missing":
            assert r["progress"] is r["record"] is None

    by_name = {r["attempt"]: r for r in rows}
    first = by_name[attempt_name(PROJECT, "lid-a", "run-1", 1, "claude-cloud")]
    assert first["progress"]["uploads"] == {"checkout": {"at": T0 + 70, "outcome": "ok"}}
    assert (first["progress"]["provider_state"], first["progress"]["provider_state_at"]) == ("running", T0 + 80)
    assert not IDENTITY_KEYS & (set(first["progress"]) | set(first["record"]))
    assert first["record"]["gaps"][-1] == {
        "opened_at": T0 + 570, "cause": "list-failed", "misses": 2, "closed_at": None, "closed_by": None,
    }
    retry = by_name[attempt_name(PROJECT, "lid-a", "run-1", 2, "codex-cloud")]
    assert retry["progress"]["reached"] == "RUNNER_ACCEPTED" and retry["record"] is None
    failed = by_name[attempt_name(PROJECT, "lid-f", "run-1", 1, "claude-cloud")]
    assert failed["progress"]["launch_failure"] == "cli-rejected" and failed["record"] is None

    def db_at(started, finished, state):
        if source == "export":
            return None
        if finished is not None:
            return finished
        if state == "running" and started is not None:
            return max(started, AT - 1e-6)
        return None

    def entry(slug, lane_id, run_id, number, runner, *, started, state="running", finished=None, reason="none",
              unreadable=False, recorded="running"):
        begun = None if unreadable else T0 + started
        end = None if finished is None else T0 + finished
        return {
            "attempt": attempt_name(slug, lane_id, run_id, number, runner) if number is not None else None,
            "lanes": [{
                "state": state, "started_at": begun, "launch_called_at": None, "finished_at": end,
                "at": db_at(begun, end, recorded), "lifecycle_unreadable": unreadable, "reason_class": reason,
            }],
        }
    expected_held = {
        project: [
            entry(PROJECT, "lid-a", "run-1", 1, "claude-cloud", started=0),
            entry(PROJECT, "lid-a", "run-1", 2, "codex-cloud", started=5),
            entry(PROJECT, "lid-b", "run-1", 1, "claude-cloud", started=10),
            entry(PROJECT, "", "", None, "", started=15),
            entry(PROJECT, "lid-d", "run-1", 1, "claude-cloud", started=900),
            entry(PROJECT, "", "", None, "", started=20),
            entry(PROJECT, "lid-e", "run-1", 1, "Odd Runner", started=25),
            entry(PROJECT, "lid-f", "run-1", 1, "claude-cloud", started=30, state="gap", finished=300,
                  reason="launch-failed", recorded="gap"),
            entry(PROJECT, "lid-g", "run-1", 1, "claude-cloud", started=35, state="gap", finished=310,
                  reason="brief-refused", recorded="gap"),
            entry(PROJECT, "lid-h", "run-1", 1, "claude-cloud", started=40, state="unrecognized", reason="other",
                  recorded="zombie"),
            entry(PROJECT, "lid-u", "run-1", 1, "claude-cloud", started=45, unreadable=True),
        ],
        other: [entry(OTHER, "lid-x", "run-2", 1, "claude-cloud", started=0)],
    }
    assert {name: held[name] for name in ("schema", "settings", "slot", "at")} == {
        name: tick[name] for name in ("schema", "settings", "slot", "at")
    }
    assert set(held) == {"schema", "settings", "slot", "at", "projects"}
    assert set(held["projects"]) == {project, other}
    for name, entries in held["projects"].items():
        assert sorted(entries, key=series._canonical) == sorted(expected_held[name], key=series._canonical)
        assert [e["attempt"] for e in entries] == [r["attempt"] for r in tick["projects"][name]]
        joined = list(zip(tick["projects"][name], entries))
        assert joined == sorted(joined, key=lambda p: (p[0]["attempt"] or "", *map(series._canonical, p)))

    leaks = (
        PROJECT, OTHER, "other/project", "lid-a", "lid-b", "lid-x", "lid-z", "a/b", "run-1", "run-2", "odd runner",
        "LaunchFailed", "BriefTooLarge", "stuck somewhere", "zombie", POOL_MEMBER,
    )
    for text in (raw.decode().casefold(), held_raw.decode().casefold()):
        assert not [word for word in leaks if word.casefold() in text]
    assert not [word for word in ("claude-cloud", "codex-cloud") if word in held_raw.decode()]


@pytest.mark.parametrize("source", ["export", "db"])
def test_export_copies_inputs_as_read_at_each_tick(tmp_path, source):
    root = tmp_path / "study"
    study = init_study(root, SETTINGS)
    progress = tmp_path / "progress"
    attempt = Attempt("lid-a", "run-1", 1, "claude-cloud")
    reads = range(0, 600, 60)
    write_attempt(progress, attempt, [(0, M.RUNNER_ACCEPTED)], reads)
    first = write_sources(tmp_path / "first", [lane("lid-a")], source)
    assert export_tick(root, SETTINGS, at=AT, progress=progress, **first) == Tick(10, "ok")
    kept = {name: (root / name / "10.json").read_bytes() for name in ("ticks", "held")}

    write_attempt(progress, attempt, [(0, M.RUNNER_ACCEPTED), (620, M.CHECKOUT_DONE)], reads, failed=(630,))
    finished = lane("lid-a", state="gap", finished=640, reason="launch-failed:NoReply")
    second = write_sources(tmp_path / "second", [finished], source)
    assert export_tick(root, SETTINGS, at=AT + 60, progress=progress, **second) == Tick(11, "ok")

    assert {name: (root / name / "10.json").read_bytes() for name in ("ticks", "held")} == kept
    project = keyed(study.key, "project", PROJECT.casefold())
    (old,), (new,) = (json.loads((root / "ticks" / f"{n}.json").read_bytes())["projects"][project] for n in (10, 11))
    (old_held,), (new_held,) = (held_file(root, slot)["projects"][project] for slot in (10, 11))
    assert old["input_status"] == new["input_status"] == "bound"
    assert old["progress"]["reached"] == "RUNNER_ACCEPTED" and old["record"]["gaps"] == []
    assert old_held["lanes"][0]["state"] == "running" and old_held["lanes"][0]["finished_at"] is None
    assert old_held["lanes"][0]["reason_class"] == "none"
    assert new["progress"]["reached"] == "CHECKOUT_DONE"
    assert new["record"]["gaps"] == [
        {"opened_at": T0 + 630, "cause": "list-failed", "misses": 1, "closed_at": None, "closed_by": None},
    ]
    assert new_held["lanes"][0]["state"] == "gap" and new_held["lanes"][0]["finished_at"] == T0 + 640
    assert new_held["lanes"][0]["reason_class"] == "launch-failed"

    eleven = {name: (root / name / "11.json").read_bytes() for name in ("ticks", "held")}
    assert export_tick(root, SETTINGS, at=AT, progress=progress, **second) == Tick(10, "ok", outcome="conflict")
    assert {name: (root / name / "10.json").read_bytes() for name in ("ticks", "held")} == kept
    assert {name: (root / name / "11.json").read_bytes() for name in ("ticks", "held")} == eleven


@pytest.mark.parametrize("kind", [["kind-canary"], {"kind-canary": "kind-value"}], ids=["array", "object"])
@pytest.mark.parametrize("shape", ["array", "lines"])
def test_export_keeps_valid_peers_beside_an_array_or_object_kind(tmp_path, kind, shape):
    root = tmp_path / "study"
    study = init_study(root, SETTINGS)
    progress = tmp_path / "progress"
    write_attempt(progress, Attempt("lid-a", "run-1", 1, "claude-cloud"), [(0, M.RUNNER_ACCEPTED)], range(0, 600, 60))
    peers = [lane("lid-a"), lane("a/b", started=20)]

    def source(name, lanes):
        path = tmp_path / name
        if shape == "array":
            path.write_text(json.dumps(lanes), encoding="utf-8")
            return {"observations": path}
        return {"observations": write_export(path, lanes)}

    mixed = source("mixed.lanes", [*peers, lane("lid-m", kind=kind, started=10)])
    assert export_tick(root, SETTINGS, at=AT, progress=progress, **mixed) == Tick(10, "ok")
    written = committed(root, 10)
    assert export_tick(root, SETTINGS, at=AT, progress=progress, **mixed).outcome == "unchanged"
    assert committed(root, 10) == written == fresh(tmp_path, study, AT, progress, mixed, "again")

    project = keyed(study.key, "project", PROJECT.casefold())
    rows = {row["attempt"]: row for row in json.loads(written[0])["projects"][project]}
    malformed = keyed(study.key, "attempt", PROJECT.casefold(), "lid-m", "run-1", "1", "claude-cloud")
    assert rows.pop(malformed) == {
        "attempt": malformed, "recorder": keyed(study.key, "recorder", "lid-m", "run-1", "1", "claude-cloud"),
        "pr": keyed(study.key, "pr", PROJECT.casefold(), "7"), "runner": "claude-cloud",
        "role": None, "number": 1, "input_status": "incompatible-input", "input_reason": "lane-identity-conflict",
        "progress": None, "record": None,
    }
    slashed = keyed(study.key, "attempt", PROJECT.casefold(), "a/b", "run-1", "1", "claude-cloud")
    assert slashed not in rows and rows.pop(None)["input_reason"] == "lane-identity-unreadable"
    peer_only = fresh(tmp_path, study, AT, progress, source("peers.lanes", peers), "peers")
    assert list(rows.values()) == [
        row for row in json.loads(peer_only[0])["projects"][project] if row["input_status"] == "bound"
    ]
    for text in (written[0].decode(), written[1].decode()):
        assert not [word for word in ("kind-canary", "kind-value", "lid-", "a/b", "run-1", PROJECT) if word in text]


def inodes(root):
    return {str(path.relative_to(root)): path.lstat().st_ino for path in [root, *root.rglob("*")]}


def bound_inputs(tmp_path, source, *, name="sources", checkout=False, reads=range(0, 600, 60)):
    progress = tmp_path / "progress"
    attempt = Attempt("lid-a", "run-1", 1, "claude-cloud")
    milestones = [(0, M.RUNNER_ACCEPTED), *([(60, M.CHECKOUT_DONE)] if checkout else [])]
    write_attempt(progress, attempt, milestones, reads)
    sources = tmp_path / name
    if sources.exists():
        shutil.rmtree(sources)
    return progress, write_sources(sources, [lane("lid-a")], source)


def committed(root, slot, prefix=None):
    names = ("ticks", "held") if prefix is None else ("conflicts", "conflicts")
    files = (f"{slot}.json",) * 2 if prefix is None else (f"{prefix}.tick.json", f"{prefix}.held.json")
    return tuple(
        (root / directory / file).read_bytes() if (root / directory / file).exists() else None
        for directory, file in zip(names, files)
    )


def fresh(tmp_path, study, at, progress, sources, label):
    root = tmp_path / label
    init_study(root, SETTINGS)
    for name in ("key", "study.json"):
        (root / name).write_bytes((study.root / name).read_bytes())
    export_tick(root, SETTINGS, at=at, progress=progress, **sources)
    return committed(root, int((at - T0) // 60))


def conflict_name(tick_bytes, held_bytes):
    return hashlib.sha256(tick_bytes + b"\0" + (held_bytes or b"")).hexdigest()[:16]


@pytest.mark.parametrize("status", ["ok", "missed"])
@pytest.mark.parametrize("source", ["export", "db"])
def test_identical_reexport_is_a_byte_identical_noop(tmp_path, source, status):
    root = tmp_path / "study"
    init_study(root, SETTINGS)
    progress, sources = bound_inputs(tmp_path, source)
    if status == "missed":
        shutil.rmtree(progress)
    reason = "progress-unreadable" if status == "missed" else None

    assert export_tick(root, SETTINGS, at=AT, progress=progress, **sources) == Tick(10, status, reason)
    if status == "ok":
        assert json.loads((root / "ticks" / "10.json").read_bytes())["projects"]
    before, nodes = tree(root), inodes(root)

    again = export_tick(root, SETTINGS, at=AT, progress=progress, **sources)

    assert again == Tick(10, status, reason, outcome="unchanged")
    assert tree(root) == before and inodes(root) == nodes
    assert not (root / "conflicts").exists()


def test_differing_reexport_is_kept_apart_as_a_conflict(tmp_path, monkeypatch):
    root = tmp_path / "study"
    study = init_study(root, SETTINGS)
    progress, sources = bound_inputs(tmp_path, "export")
    assert export_tick(root, SETTINGS, at=AT, progress=progress, **sources).outcome == "written"
    kept = committed(root, 10)

    progress, sources = bound_inputs(tmp_path, "export", checkout=True)
    assert export_tick(root, SETTINGS, at=AT, progress=progress, **sources) == Tick(10, "ok", outcome="conflict")
    assert committed(root, 10) == kept
    expected = fresh(tmp_path, study, AT, progress, sources, "reference")
    prefix = f"10-{conflict_name(*expected)}"
    assert sorted(p.name for p in (root / "conflicts").iterdir()) == [f"{prefix}.held.json", f"{prefix}.tick.json"]
    assert committed(root, 10, prefix) == expected

    before = tree(root)
    assert export_tick(root, SETTINGS, at=AT, progress=progress, **sources) == Tick(10, "ok", outcome="conflict")
    assert tree(root) == before

    missed = export_tick(root, SETTINGS, at=AT, progress=tmp_path / "absent", **sources)
    assert missed == Tick(10, "missed", "progress-unreadable", outcome="conflict")
    assert committed(root, 10) == kept
    (missed_tick,) = [p for p in (root / "conflicts").glob("10-*.tick.json") if p.name != f"{prefix}.tick.json"]
    assert json.loads(missed_tick.read_bytes())["status"] == "missed"
    assert not (root / "conflicts" / missed_tick.name.replace(".tick.", ".held.")).exists()
    assert missed_tick.name == f"10-{conflict_name(missed_tick.read_bytes(), None)}.tick.json"

    assert export_tick(root, SETTINGS, at=AT + 60, progress=tmp_path / "absent", **sources).status == "missed"
    assert export_tick(root, SETTINGS, at=AT + 60, progress=progress, **sources).outcome == "conflict"
    assert not (root / "held" / "11.json").exists()
    assert [len(list((root / "conflicts").glob(f"11-*.{kind}.json"))) for kind in ("tick", "held")] == [1, 1]

    monkeypatch.setattr(series, "MAX_CONFLICTS_PER_SLOT", 2)
    third, _ = bound_inputs(tmp_path / "third", "export", reads=range(0, 600, 30))
    before = tree(root)
    with pytest.raises(StudyError) as refused:
        export_tick(root, SETTINGS, at=AT, progress=third, **sources)
    assert type(refused.value) is StudyError and str(refused.value) == "conflict-cap"
    assert tree(root) == before
    assert export_tick(root, SETTINGS, at=AT + 60, progress=third, **sources).outcome == "conflict"
    assert MAX_CONFLICTS_PER_SLOT == 8


def test_conflicts_are_owner_only_and_counted_per_slot(tmp_path, umask, monkeypatch):
    root = tmp_path / "study"
    init_study(root, SETTINGS)
    monkeypatch.setattr(series, "MAX_CONFLICTS_PER_SLOT", 1)
    sources = empty_export(tmp_path)
    (tmp_path / "progress").mkdir()
    for at in (T0 + 60, T0 + 600):
        export_tick(root, SETTINGS, at=at, progress=tmp_path / "progress", **sources)
        assert export_tick(root, SETTINGS, at=at, progress=tmp_path / "absent", **sources).outcome == "conflict"
    assert sorted(p.name.split("-")[0] for p in (root / "conflicts").iterdir()) == ["1", "10"]
    assert (root / "conflicts").stat().st_mode & 0o7777 == 0o700
    assert {p.stat().st_mode & 0o7777 for p in (root / "conflicts").iterdir()} == {0o600}


def failing_tick_replace(directory):
    real = os.replace

    def replace(src, dst, *args, **kwargs):
        if Path(dst).parent.name == directory and Path(dst).name.endswith(("0.json", ".tick.json")):
            raise OSError(28, "No space left on device")
        return real(src, dst, *args, **kwargs)
    return replace


def test_interrupted_export_leaves_no_partial_tick_and_rerun_commits(tmp_path, monkeypatch):
    root = tmp_path / "study"
    study = init_study(root, SETTINGS)
    progress, sources = bound_inputs(tmp_path, "export")
    at = AT

    monkeypatch.setattr(os, "replace", failing_tick_replace("ticks"))
    with pytest.raises(StudyError) as refused:
        export_tick(root, SETTINGS, at=at, progress=progress, **sources)
    assert str(refused.value) == "unwritable" and refused.value.__cause__ is None
    assert (root / "held" / "10.json").exists() and not (root / "ticks" / "10.json").exists()
    assert not list(root.rglob("*.tmp"))
    monkeypatch.undo()

    assert export_tick(root, SETTINGS, at=at, progress=progress, **sources) == Tick(10, "ok")
    assert committed(root, 10) == fresh(tmp_path, study, at, progress, sources, "reference")
    assert export_tick(root, SETTINGS, at=at, progress=progress, **sources).outcome == "unchanged"

    at = T0 + 60 * 30
    monkeypatch.setattr(os, "replace", failing_tick_replace("ticks"))
    with pytest.raises(StudyError):
        export_tick(root, SETTINGS, at=at, progress=progress, **sources)
    monkeypatch.undo()
    assert (root / "held" / "30.json").exists()
    missed = Tick(30, "missed", "progress-unreadable")
    assert export_tick(root, SETTINGS, at=at, progress=tmp_path / "absent", **sources) == missed
    assert not (root / "held" / "30.json").exists()
    again = export_tick(root, SETTINGS, at=at, progress=tmp_path / "absent", **sources)
    assert again == dataclasses.replace(missed, outcome="unchanged")

    kept = committed(root, 10)
    changed, _ = bound_inputs(tmp_path / "changed", "export", checkout=True)
    monkeypatch.setattr(os, "replace", failing_tick_replace("conflicts"))
    with pytest.raises(StudyError):
        export_tick(root, SETTINGS, at=AT, progress=changed, **sources)
    monkeypatch.undo()
    assert [p.name.endswith(".held.json") for p in (root / "conflicts").iterdir()] == [True]
    assert not list(root.rglob("*.tmp"))
    assert export_tick(root, SETTINGS, at=AT, progress=changed, **sources).outcome == "conflict"
    (held,) = (root / "conflicts").glob("10-*.held.json")
    assert (root / "conflicts" / held.name.replace(".held.", ".tick.")).exists()
    assert committed(root, 10) == kept


def every_path(root):
    return [root, *root.rglob("*")]


def in_window(count, *, repo=PROJECT):
    return [lane(f"lid-{repo[-1]}{n}", run_id=f"run-{n}", repo=repo, started=n) for n in range(count)]


def before_window(count):
    return [
        lane(f"old-{n}", run_id=f"old-{n}", started=-200 - n, state="gap", finished=-100 - n, reason=BRIEF_REFUSED)
        for n in range(count)
    ]


def test_export_files_are_owner_only_and_bounded(tmp_path, umask, monkeypatch):
    os.umask(0o022)
    progress, sources = bound_inputs(tmp_path, "export")
    changed, _ = bound_inputs(tmp_path / "changed", "export", checkout=True)
    straddling = lane("lid-s", run_id="run-s", started=-100, state="gap", finished=30, reason=BRIEF_REFUSED)
    unreadable = lane("lid-u", run_id="run-u", started=-100, state="gap", finished=-50, unreadable=True)
    old = before_window(1)[0]
    retried = [old, {**old, "attempt": 2, "finished_at": None, "state": "running"}]
    kept = [straddling, unreadable, *retried]
    (tmp_path / "caps").mkdir()
    exports = {
        name: write_export(tmp_path / "caps" / f"{name}.jsonl", lanes) for name, lanes in {
            "four": [*in_window(2), *in_window(2, repo=OTHER)],
            "three": [*in_window(2), *in_window(1, repo=OTHER), *before_window(50)],
            "old": before_window(50),
            "kept": kept,
            "kept-over": [*kept, *in_window(1)],
        }.items()
    }
    os.umask(umask)
    root = tmp_path / "study"
    study = init_study(root, SETTINGS)
    project, other = (keyed(study.key, "project", slug.casefold()) for slug in (PROJECT, OTHER))

    def at_slot(slot, name):
        return export_tick(root, SETTINGS, at=T0 + 60 * slot, progress=progress, observations=exports[name])

    def rows(slot):
        return {name: len(found) for name, found in json.loads((root / "ticks" / f"{slot}.json").read_bytes())[
            "projects"].items()}

    assert export_tick(root, SETTINGS, at=AT, progress=progress, **sources) == Tick(10, "ok")
    assert export_tick(root, SETTINGS, at=AT + 60, progress=tmp_path / "absent", **sources).status == "missed"
    assert export_tick(root, SETTINGS, at=AT, progress=changed, **sources).outcome == "conflict"

    monkeypatch.setattr(series, "MAX_ATTEMPTS_PER_TICK", 3)
    over = Tick(20, "missed", "over-cap")
    assert at_slot(20, "four") == over
    assert json.loads((root / "ticks" / "20.json").read_bytes()) == header(root, 20, "missed", reason="over-cap")
    assert not (root / "held" / "20.json").exists()
    before, nodes = tree(root), inodes(root)
    assert at_slot(20, "four") == dataclasses.replace(over, outcome="unchanged")
    assert tree(root) == before and inodes(root) == nodes

    assert at_slot(21, "three") == Tick(21, "ok") and rows(21) == {project: 2, other: 1}
    assert at_slot(22, "old") == Tick(22, "ok")
    assert json.loads((root / "ticks" / "22.json").read_bytes()) == header(
        root, 22, "ok", projects={project: [], other: []},
    )
    assert held_file(root, 22)["projects"] == {project: [], other: []}
    assert at_slot(23, "kept") == Tick(23, "ok") and rows(23) == {project: 3, other: 0}
    assert at_slot(24, "kept-over") == Tick(24, "missed", "over-cap")

    for slot, kind in ((30, "ticks"), (31, "held")):
        monkeypatch.setattr(series, "MAX_FILE_BYTES", (root / kind / "10.json").stat().st_size - 1)
        tick = export_tick(root, SETTINGS, at=T0 + 60 * slot, progress=progress, **sources)
        assert tick == Tick(slot, "missed", "over-cap")
        assert json.loads((root / "ticks" / f"{slot}.json").read_bytes()) == header(
            root, slot, "missed", reason="over-cap",
        )
        assert not (root / "held" / f"{slot}.json").exists()
    monkeypatch.undo()

    assert series.MAX_ATTEMPTS_PER_TICK == 2_000 and series.MAX_FILE_BYTES == 8 * 1024 * 1024
    assert {p.name for p in root.iterdir()} == {"key", "study.json", "ticks", "held", "conflicts"}
    assert len(list((root / "conflicts").iterdir())) == 2
    for path in every_path(root):
        if path.is_dir():
            assert path.lstat().st_mode & 0o7777 == 0o700
        else:
            assert path.is_file() and path.lstat().st_mode & 0o7777 == 0o600
            assert path.stat().st_size <= series.MAX_FILE_BYTES
    assert not list(root.rglob("*.tmp"))


CANARY_POOL_MEMBER = "fedcba9876.0123456789"
CANARIES = (
    "cnrylaneq7", "cnryrunq7", "cnryprq7", "cnryheadq7", "cnrysliceq7", "cnryreasonq7", "cnryfreeq7", "cnryhostq7",
    CANARY_POOL_MEMBER,
)


def canary_sources(directory, source):
    named = {
        "run_id": "cnryrunq7", "repo": PROJECT.swapcase(), "pr": "cnryprq7", "head": "cnryheadq7",
        "slice": "cnrysliceq7", "agent_url": "https://cnryhostq7.example/lane",
    }
    lanes = [
        {**lane("cnrylaneq7"), **named},
        {**lane("cnrylaneq7", attempt=2, state="gap", finished=30, reason="launch-failed:cnryreasonq7"), **named},
        {**lane("cnrylaneq7-b", started=5, state="zombie", reason="free text cnryfreeq7"), **named},
    ]
    sources = write_sources(directory, lanes, source)
    if source == "db":
        conn = sqlite3.connect(sources["db"])
        conn.execute("UPDATE qa_runs SET head = 'cnryheadq7'")
        conn.execute("UPDATE qa_lanes SET slice = 'cnrysliceq7'")
        conn.commit()
        conn.close()
    return sources


@pytest.mark.parametrize("source", ["export", "db"])
def test_export_files_carry_no_raw_identifiers(tmp_path, source, monkeypatch):
    root = tmp_path / "study"
    init_study(root, SETTINGS)
    progress = tmp_path / "progress"
    for number, milestones in ((1, [(0, M.RUNNER_ACCEPTED), (60, M.CHECKOUT_DONE)]), (2, [(10, M.RUNNER_ACCEPTED)])):
        write_attempt(
            progress, Attempt("cnrylaneq7", "cnryrunq7", number, "claude-cloud"), milestones, range(0, 570, 30),
            pool_member=CANARY_POOL_MEMBER,
        )
    assert CANARY_POOL_MEMBER in "".join(p.read_text() for p in progress.rglob("*.json"))
    sources = canary_sources(tmp_path / "sources", source)
    broken = garbage_db(tmp_path) if source == "db" else missing_export(tmp_path)

    assert export_tick(root, SETTINGS, at=AT, progress=progress, **sources) == Tick(10, "ok")
    rows = [row for found in json.loads((root / "ticks" / "10.json").read_bytes())["projects"].values() for row in found]
    assert len(rows) == 3
    assert sorted(row["progress"]["reached"] for row in rows if row["input_status"] == "bound") == [
        "CHECKOUT_DONE", "RUNNER_ACCEPTED",
    ]
    assert export_tick(root, SETTINGS, at=AT + 60, progress=progress, **broken).reason == "lanes-unreadable"
    assert export_tick(root, SETTINGS, at=AT + 120, progress=tmp_path / "absent", **sources).status == "missed"
    assert export_tick(root, SETTINGS, at=AT, progress=tmp_path / "absent", **sources).outcome == "conflict"
    monkeypatch.setattr(series, "MAX_ATTEMPTS_PER_TICK", 1)
    assert export_tick(root, SETTINGS, at=AT + 180, progress=progress, **sources).reason == "over-cap"
    assert export_tick(root, SETTINGS, at=AT, progress=progress, **sources).outcome == "conflict"
    monkeypatch.undo()
    monkeypatch.setattr(series, "MAX_CONFLICTS_PER_SLOT", 2)

    tokens, texts = [], []
    for at, given in [
        (T0 - 60, sources), (AT + 30, sources), (AT, {"observations": tmp_path / "x", "db": tmp_path / "y"}),
        (AT, broken),
    ]:
        with pytest.raises(StudyError) as refused:
            export_tick(root, SETTINGS, at=at, progress=progress, **given)
        tokens.append(str(refused.value))
        texts += [str(refused.value), repr(refused.value)]
    assert tokens == ["out-of-window", "off-grid", "source", "conflict-cap"]

    blobs = [path.read_bytes() for path in every_path(root) if path.is_file() and path.name != "key"]
    haystack = [blob.decode().casefold() for blob in blobs] + [text.casefold() for text in texts]
    words = [word.casefold() for word in (*CANARIES, PROJECT, OTHER, str(tmp_path))]
    assert not [(word, text[:60]) for text in haystack for word in words if word in text]


def snapshot(*roots):
    found = {}
    for top in roots:
        for path in [top, *sorted(top.rglob("*"))]:
            info = path.lstat()
            digest = hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else None
            found[str(path)] = (info.st_mode, info.st_size, info.st_mtime_ns, digest)
    return found


def test_export_leaves_input_bytes_unchanged(tmp_path, monkeypatch):
    root = tmp_path / "study"
    study = init_study(root, SETTINGS)
    project = keyed(study.key, "project", PROJECT.casefold())
    progress = tmp_path / "progress"
    write_attempt(progress, Attempt("lid-a", "run-1", 1, "claude-cloud"), [(0, M.RUNNER_ACCEPTED)], range(0, 600, 60))
    lanes = [lane("lid-a"), lane("lid-b", started=10)]
    export = write_sources(tmp_path / "export", lanes, "export")
    plain = write_sources(tmp_path / "plain", lanes, "db")
    (tmp_path / "live").mkdir()
    live = tmp_path / "live" / "snapshot.db"
    write_db(live, lanes)
    writer = sqlite3.connect(live)
    try:
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("INSERT INTO qa_lanes SELECT * FROM qa_lanes WHERE lane_id = 'lid-b'")
        writer.execute("UPDATE qa_lanes SET lane_id = 'lid-c' WHERE rowid = (SELECT max(rowid) FROM qa_lanes)")
        writer.commit()
        assert {p.name for p in live.parent.iterdir()} == {"snapshot.db", "snapshot.db-wal", "snapshot.db-shm"}
        inputs = (progress, tmp_path / "export", tmp_path / "plain", tmp_path / "live")
        before = snapshot(*inputs)

        for slot, sources in enumerate((export, plain, {"db": live})):
            at = AT + 60 * slot
            assert export_tick(root, SETTINGS, at=at, progress=progress, **sources).outcome == "written"
            found = json.loads((root / "ticks" / f"{10 + slot}.json").read_bytes())["projects"][project]
            assert sorted(row["input_status"] for row in found) == ["bound", *["missing-input"] * (1 + (slot == 2))]
            assert export_tick(root, SETTINGS, at=at, progress=progress, **sources).outcome == "unchanged"
            assert export_tick(root, SETTINGS, at=at, progress=tmp_path / "absent", **sources).outcome == "conflict"
            assert export_tick(root, SETTINGS, at=at + 600, progress=tmp_path / "absent", **sources).status == "missed"
            monkeypatch.setattr(series, "MAX_ATTEMPTS_PER_TICK", 1)
            assert export_tick(root, SETTINGS, at=at + 1200, progress=progress, **sources).reason == "over-cap"
            monkeypatch.undo()

        assert snapshot(*inputs) == before
    finally:
        writer.close()


SEAL = dataclasses.replace(SETTINGS, window_stop=T0 + 240)


def exported(tmp_path, statuses, lanes=(), *, settings=SEAL, name="study"):
    root = tmp_path / name
    init_study(root, settings)
    (tmp_path / "progress").mkdir(exist_ok=True)
    for slot, status in enumerate(statuses):
        if status is not None:
            assert export_slot(root, slot, status, lanes, settings=settings).status == status
    return root


def export_slot(root, slot, status, lanes=(), *, settings=SEAL):
    at = T0 + 60 * slot
    source = write_export(root.parent / f"{root.name}-{slot}.jsonl", [row for row in lanes if row["started_at"] is None or row["started_at"] <= at])
    progress = root.parent / ("progress" if status == "ok" else "absent")
    return export_tick(root, settings, at=at, progress=progress, observations=source)


def assert_sealed(out, ok, missed):
    body = json.loads((out / "seal.json").read_bytes())
    assert (body["status"], body["spec"]) == ("sealed", SEAL.spec.digest)
    assert body["slots"] == {"expected": 5, "ok": ok, "missed": missed}
    assert sorted(p.name for p in out.iterdir()) == ["project-1", "project-2", "seal.json"]
    for project in ("project-1", "project-2"):
        assert sorted(p.name for p in (out / project).iterdir()) == ["held-outcomes.json", "snapshots"]
        assert sorted(p.name for p in (out / project / "snapshots").iterdir()) == sorted(f"{n}.json" for n in ok)


def failed_bytes(reason, slot):
    return b'{"reason":"%s","schema":1,"slot":%s,"status":"failed"}' % (reason.encode(), json.dumps(slot).encode())


def assert_seal(out, body):
    assert [p.name for p in out.iterdir()] == ["seal.json"]
    assert (out / "seal.json").read_bytes() == body


@MISMATCHES
def test_manifest_freezes_scope_revision_policy_resolution_window_and_cadence(
    tmp_path, monkeypatch, damage, settings, error, token,
):
    root = tmp_path / "study"
    init_study(root, SETTINGS)
    damage(root, monkeypatch)
    before = tree(root)
    out = tmp_path / "out"
    if error is SettingsMismatch:
        assert seal_study(root, settings, out) == Seal("failed", "incompatible-settings")
        assert_seal(out, failed_bytes("incompatible-settings", None))
    else:
        with pytest.raises(StudyError) as refused:
            seal_study(root, settings, out)
        assert type(refused.value) is StudyError and str(refused.value) == token
        assert not out.exists()
    assert tree(root) == before


def test_empty_tick_differs_from_missed_read(tmp_path):
    root = exported(tmp_path, ["ok", "missed", "ok", "ok", "ok"])
    assert json.loads((root / "ticks" / "1.json").read_bytes())["reason"] == "progress-unreadable"
    out = tmp_path / "out"
    assert seal_study(root, SEAL, out) == Seal("sealed")
    assert_sealed(out, [0, 2, 3, 4], [1])
    assert json.loads((out / "project-1" / "snapshots" / "2.json").read_bytes()) == {"at": T0 + 120, "attempts": []}
    assert not (out / "project-1" / "snapshots" / "1.json").exists()


def test_missing_schema_miss_survives_reexport_and_seal(tmp_path):
    root = tmp_path / "study"
    init_study(root, SEAL)
    progress = tmp_path / "progress"
    progress.mkdir()
    inputs = []
    for slot, build in enumerate((zero_byte_db, unrelated_schema_db, empty_schema_db, empty_export, empty_schema_db)):
        (tmp_path / f"in-{slot}").mkdir()
        inputs.append(build(tmp_path / f"in-{slot}"))
    before = snapshot(progress, *(tmp_path / f"in-{slot}" for slot in range(5)))

    for slot, sources in enumerate(inputs):
        tick = export_tick(root, SEAL, at=T0 + 60 * slot, progress=progress, **sources)
        assert tick == (Tick(slot, "missed", "lanes-unreadable") if slot < 2 else Tick(slot, "ok"))
        assert (root / "held" / f"{slot}.json").exists() is (slot >= 2)
    kept = committed(root, 0)
    assert export_tick(root, SEAL, at=T0, progress=progress, **inputs[0]).outcome == "unchanged"
    assert committed(root, 0) == kept
    clean = tmp_path / "clean"
    shutil.copytree(root, clean)

    assert export_tick(root, SEAL, at=T0, progress=progress, **inputs[2]) == Tick(0, "ok", outcome="conflict")
    assert committed(root, 0) == kept and not (root / "held" / "0.json").exists()
    assert len(list((root / "conflicts").glob("0-*.held.json"))) == 1
    assert seal_study(root, SEAL, tmp_path / "conflicted") == Seal("failed", "conflicting-duplicate", 0)

    out = tmp_path / "out"
    assert seal_study(clean, SEAL, out) == Seal("sealed")
    assert_sealed(out, [2, 3, 4], [0, 1])
    for slot in (2, 3, 4):
        assert json.loads((out / "project-1" / "snapshots" / f"{slot}.json").read_bytes()) == {
            "at": T0 + 60 * slot, "attempts": [],
        }
    assert snapshot(progress, *(tmp_path / f"in-{slot}" for slot in range(5))) == before


def test_repeated_tick_is_byte_identical_noop_and_conflict_is_kept_apart(tmp_path, monkeypatch):
    key = secrets.token_bytes(32)
    monkeypatch.setattr(series.secrets, "token_bytes", lambda size: key)
    lanes = [lane("lid-a", started=30)]
    root = exported(tmp_path, ["ok"] * 5, lanes)
    for slot in range(5):
        assert export_slot(root, slot, "ok", lanes).outcome == "unchanged"
    once = exported(tmp_path, ["ok"] * 5, lanes, name="once")
    assert seal_study(root, SEAL, tmp_path / "twice-out") == seal_study(once, SEAL, tmp_path / "once-out")
    assert (tmp_path / "twice-out" / "seal.json").read_bytes() == (tmp_path / "once-out" / "seal.json").read_bytes()
    assert_sealed(tmp_path / "once-out", [0, 1, 2, 3, 4], [])

    kept = committed(root, 2)
    assert export_slot(root, 2, "missed", lanes).outcome == "conflict"
    assert committed(root, 2) == kept
    assert seal_study(root, SEAL, tmp_path / "out") == Seal("failed", "conflicting-duplicate", 2)
    assert_seal(tmp_path / "out", failed_bytes("conflicting-duplicate", 2))


def failing_write(directory, name):
    real = os.replace

    def replace(src, dst, *args, **kwargs):
        if Path(dst).parent.name == directory and Path(dst).name == name:
            raise OSError(28, "No space left on device")
        return real(src, dst, *args, **kwargs)
    return replace


def interrupted_tick(tmp_path, monkeypatch):
    root = exported(tmp_path, ["ok", "ok", None, "ok", "ok"])
    monkeypatch.setattr(os, "replace", failing_write("ticks", "2.json"))
    with pytest.raises(StudyError):
        export_slot(root, 2, "ok")
    monkeypatch.undo()
    assert (root / "held" / "2.json").exists() and not (root / "ticks" / "2.json").exists()
    return root


def stray_temp(tmp_path, monkeypatch):
    root = exported(tmp_path, ["ok"] * 5)
    (root / "ticks" / ".3.json.x.tmp").write_bytes(b"{")
    return root


def lone_conflict_half(tmp_path, monkeypatch):
    root = exported(tmp_path, ["ok"] * 5)
    monkeypatch.setattr(os, "replace", failing_tick_replace("conflicts"))
    with pytest.raises(StudyError):
        export_slot(root, 2, "ok", [lane("lid-a")])
    monkeypatch.undo()
    assert [p.name.endswith(".held.json") for p in (root / "conflicts").iterdir()] == [True]
    return root


def respaced_tick(tmp_path, monkeypatch):
    root = exported(tmp_path, ["ok"] * 5)
    path = root / "ticks" / "3.json"
    path.write_bytes(json.dumps(json.loads(path.read_bytes()), sort_keys=True).encode())
    return root


def never_exported(tmp_path, monkeypatch):
    return exported(tmp_path, ["ok", "ok", "ok", None, "ok"])


def foreign_tick(tmp_path, monkeypatch):
    root = exported(tmp_path, ["ok"] * 5)
    other = dataclasses.replace(SEAL, stale_after=120)
    foreign = exported(tmp_path, [None, None, "ok"], settings=other, name="foreign")
    for directory in ("ticks", "held"):
        (root / directory / "2.json").write_bytes((foreign / directory / "2.json").read_bytes())
    return root


def duplicate(tmp_path, monkeypatch):
    root = exported(tmp_path, ["ok"] * 5)
    assert export_slot(root, 2, "missed").outcome == "conflict"
    return root


def statuses_with(lanes, *missed):
    return lambda tmp_path, monkeypatch: exported(
        tmp_path, ["missed" if slot in missed else "ok" for slot in range(5)], lanes,
    )


def malformed_row(tmp_path, monkeypatch):
    (tmp_path / "progress").mkdir()
    write_attempt(tmp_path / "progress", Attempt("lid-a", "run-1", 1, "claude-cloud"), [(0, M.RUNNER_ACCEPTED)])
    root = exported(tmp_path, ["ok"] * 5, [lane("lid-a")])
    path = root / "ticks" / "2.json"
    tick = json.loads(path.read_bytes())
    [row] = [row for rows in tick["projects"].values() for row in rows]
    row["progress"]["observed"]["NOT_A_MILESTONE"] = T0
    path.write_bytes(series._canonical(tick))
    return root


def late_read(tmp_path, monkeypatch):
    progress = tmp_path / "progress"
    progress.mkdir()
    write_attempt(progress, A1, [ACCEPTED])
    write_reads(progress, A1, [(0, HEALTHY)])
    root = exported(tmp_path, ["ok", "ok"], [lane("lid-a")])
    write_reads(progress, A1, [(0, HEALTHY), (50, ReadTally()), (90, HEALTHY)])
    for slot in (2, 3, 4):
        assert export_slot(root, slot, "ok", [lane("lid-a")]).status == "ok"
    return root


LIVE = [lane("lid-a", started=90)]
LAUNCHED = [{**lane("lid-a", started=30), "launch_called_at": T0 + 150}]


@pytest.mark.parametrize(("build", "reason", "slot"), [
    (interrupted_tick, "interrupted", 2),
    (stray_temp, "interrupted", None),
    (lone_conflict_half, "interrupted", 2),
    (respaced_tick, "interrupted", 3),
    (never_exported, "missing-history", 3),
    (foreign_tick, "incompatible-settings", 2),
    (duplicate, "conflicting-duplicate", 2),
    (malformed_row, "interrupted", 2),
    (statuses_with(LIVE, 2), "decisive-miss", 2),
    (statuses_with(LIVE, 1), None, None),
    (statuses_with([], 4), "decisive-miss", 4),
    (statuses_with(LAUNCHED, 2, 3), "decisive-miss", 3),
    (statuses_with(LAUNCHED, 2), None, None),
    (late_read, "reconstruction-mismatch", 2),
], ids=[
    "interrupted-tick", "stray-temp", "lone-conflict-half", "respaced-tick", "missing-history", "foreign-tick",
    "conflicting-duplicate", "malformed-row", "miss-while-live", "miss-before-start", "trailing-miss",
    "miss-after-launch", "miss-before-launch", "late-read",
])
def test_seal_fails_closed(tmp_path, monkeypatch, build, reason, slot):
    root = build(tmp_path, monkeypatch)
    before = tree(root)
    out = tmp_path / "out"
    seal = seal_study(root, SEAL, out)
    assert tree(root) == before
    if reason is None:
        assert seal == Seal("sealed")
        assert json.loads((out / "seal.json").read_bytes())["status"] == "sealed"
    else:
        assert seal == Seal("failed", reason, slot)
        assert_seal(out, failed_bytes(reason, slot))
    with pytest.raises(StudyError) as refused:
        seal_study(root, SEAL, out)
    assert str(refused.value) == "exists"
    assert tree(root) == before


A1 = Attempt("lid-a", "run-1", 1, "claude-cloud")
A2 = Attempt("lid-a", "run-2", 2, "codex-cloud")
B1 = Attempt("lid-b", "run-1", 1, "claude-cloud")
X1 = Attempt("lid-x", "run-3", 1, "claude-cloud")
Y1 = Attempt("lid-y", "run-5", 1, "claude-cloud")
HEALTHY, LIST_FAILED = ReadTally(listed=True), ReadTally()
TIMELINE_LANES = [
    lane("lid-a"),
    lane("lid-a", attempt=2, runner="codex-cloud", run_id="run-2"),
    lane("lid-b", kind="base-check", pr=8, started=120),
    lane("lid-x", run_id="run-3", repo=OTHER, pr="12"),
    lane("lid-u", attempt=None),
    lane("lid-s", run_id="run-4", kind="smoke"),
    lane("lid-y", run_id="run-5", repo=OTHER, pr="13", started=190, finished=230, state="reported"),
]
ACCEPTED, STARTED, DONE = (0, M.RUNNER_ACCEPTED), (50, M.CHECKOUT_STARTED), (100, M.CHECKOUT_DONE)
LATE = [(30, M.RUNNER_ACCEPTED), STARTED, DONE]
TIMELINE_STEPS = [
    [(A1, [ACCEPTED], {}), (A2, [], {})],
    [
        (A1, [ACCEPTED, STARTED], {"provider": ProviderState("queued", T0 + 40), "heartbeat_at": T0 + 55}),
        (A2, [], {"launch_failure": LaunchFailureClass.NO_REPLY, "stop": StopReply("acknowledged", T0 + 60)}),
    ],
    [
        (A1, [ACCEPTED, STARTED], {"provider": ProviderState("running", T0 + 100), "heartbeat_at": T0 + 110}),
        (B1, [], {"observer": "unavailable"}),
        (X1, [(90, M.RUNNER_ACCEPTED)], {}),
    ],
    [(A1, LATE, {"provider": ProviderState("finished", T0 + 100), "heartbeat_at": T0 + 110})],
    [
        (A1, LATE, {"provider": ProviderState("finished", T0 + 200), "heartbeat_at": T0 + 240}),
        (Y1, [(195, M.RUNNER_ACCEPTED), (200, M.CHECKOUT_STARTED)], {}),
    ],
]
A1_READS = [(0, HEALTHY), (20, HEALTHY), (45, LIST_FAILED), (75, HEALTHY), (110, HEALTHY)]
X1_READS = [(70, HEALTHY), (100, HEALTHY), (115, HEALTHY), (150, HEALTHY), (170, HEALTHY)]
TIMELINE_READS = [
    [(A1, A1_READS[:1])],
    [(A1, A1_READS[:3])],
    [(A1, A1_READS), (X1, X1_READS[:2])],
    [(X1, X1_READS)],
    [(X1, [*X1_READS, (200, HEALTHY), (225, "poll-missed")]), (Y1, [(190, HEALTHY), (215, HEALTHY)])],
]

TIMELINE_KEY = [
    (("project", PROJECT.casefold()), ("project", OTHER.casefold())),
    (("attempt", PROJECT.casefold(), "lid-a", "run-1", "1", "claude-cloud"),
     ("attempt", PROJECT.casefold(), "lid-a", "run-2", "2", "codex-cloud")),
]


def ordered_key(*, before):
    return next(key for key in (bytes([n]) * 32 for n in range(256)) if all(
        keyed(key, *first) < keyed(key, *second) for first, second in before
    ))


def series_study(tmp_path, steps, lanes, settings=SEAL, reads=(), restart=None):
    root = tmp_path / "study"
    init_study(root, settings)
    progress = tmp_path / "progress"
    progress.mkdir()
    for slot, writes in enumerate(steps):
        for attempt, milestones, fields in writes:
            write_attempt(progress, attempt, milestones, **fields)
        for attempt, events in reads[slot] if slot < len(reads) else ():
            write_reads(progress, attempt, events)
        if slot == restart:
            with pytest.MonkeyPatch.context() as patch:
                patch.setattr(os, "replace", failing_write("ticks", f"{slot}.json"))
                with pytest.raises(StudyError):
                    export_slot(root, slot, "ok", lanes, settings=settings)
            assert (root / "held" / f"{slot}.json").exists() and not (root / "ticks" / f"{slot}.json").exists()
        assert export_slot(root, slot, "ok", lanes, settings=settings) == Tick(slot, "ok")
        if slot == restart:
            assert export_slot(root, slot, "ok", lanes, settings=settings).outcome == "unchanged"
    return root


def read(offset, seen=None, fact=None):
    return {"seen_at": T0 + (offset if seen is None else seen), "worker_seen_at": T0 + offset, "produced_at": None,
            "fact": {"read": {"listed": True}} if fact is None else fact}


def test_series_timeline_binds_two_projects_and_keeps_late_facts_off_earlier_polls(tmp_path, monkeypatch):
    monkeypatch.setattr(series.secrets, "token_bytes", lambda size: ordered_key(before=TIMELINE_KEY))
    outs = {}
    for name, restart in (("clean", None), ("restarted", 3)):
        (tmp_path / name).mkdir()
        root = series_study(tmp_path / name, TIMELINE_STEPS, TIMELINE_LANES, reads=TIMELINE_READS, restart=restart)
        outs[name] = tmp_path / name / "out"
        assert seal_study(root, SEAL, outs[name]) == Seal("sealed")
    assert contents(outs["restarted"]) == contents(outs["clean"])
    out = outs["clean"]

    assert_sealed(out, [0, 1, 2, 3, 4], [])
    seal = json.loads((out / "seal.json").read_bytes())
    assert seal["attempts"] == [
        {"ordinal": "a1", "project": 1, "pr": 1, "runner": "claude-cloud", "role": "head", "number": 1,
         "stratum": "first", "first_slot": 0},
        {"ordinal": "a2", "project": 1, "pr": 1, "runner": "codex-cloud", "role": "head", "number": 2,
         "stratum": "retry", "first_slot": 0},
        {"ordinal": "a3", "project": 2, "pr": 2, "runner": "claude-cloud", "role": "head", "number": 1,
         "stratum": "first", "first_slot": 0},
        {"ordinal": "a4", "project": 1, "pr": 3, "runner": "claude-cloud", "role": "base-check", "number": 1,
         "stratum": "first", "first_slot": 2},
        {"ordinal": "a5", "project": 2, "pr": 4, "runner": "claude-cloud", "role": "head", "number": 1,
         "stratum": "first", "first_slot": 4},
    ]
    assert seal["facts"] == {"clamped": 2, "revisions": 2}
    assert seal["excluded"] == {"unidentified": 5, "unknown-role": 5}
    assert seal["census"] == {
        "launched": {"total": 5, "carry-in": 0, "in-window": 5, "retry": 1, "base-check": 1, "cancelled": 0,
                     "censored": 4, "short": 1},
        "no-launch": {"launch-refused": 0, "never-launched": 0},
        "unscored": {"unknown-role": 1, "unidentified": 1},
        "unknown": {"reads": 3, "lifecycle": 0},
    }

    a1 = {"lane_id": "a1", "run_id": "a1", "attempt": 1, "runner": "claude-cloud"}
    a2 = {"lane_id": "a2", "run_id": "a2", "attempt": 2, "runner": "codex-cloud"}
    a3 = {"lane_id": "a3", "run_id": "a3", "attempt": 1, "runner": "claude-cloud"}
    a4 = {"lane_id": "a4", "run_id": "a4", "attempt": 1, "runner": "claude-cloud"}
    a5 = {"lane_id": "a5", "run_id": "a5", "attempt": 1, "runner": "claude-cloud"}
    expected = {
        "project-1": [
            {"at": T0, "attempts": [
                {"attempt": a1, "role": "head", "facts": [
                    {"seen_at": T0, "worker_seen_at": T0, "produced_at": None, "fact": "RUNNER_ACCEPTED"},
                    read(0),
                ]},
                {"attempt": a2, "role": "head", "facts": []},
            ]},
            {"at": T0 + 60, "attempts": [
                {"attempt": a1, "role": "head", "facts": [
                    {"seen_at": T0 + 60, "worker_seen_at": T0 + 60, "produced_at": None, "fact": "CHECKOUT_STARTED"},
                    {"seen_at": T0 + 60, "worker_seen_at": T0 + 60, "produced_at": None,
                     "fact": {"provider": "queued", "at": T0 + 60}},
                    {"seen_at": T0 + 60, "worker_seen_at": None, "produced_at": T0 + 60, "fact": "heartbeat"},
                    read(30),
                    read(60, fact={"read": {"listed": False}}),
                ]},
                {"attempt": a2, "role": "head", "facts": [
                    {"seen_at": T0 + 60, "worker_seen_at": None, "produced_at": None,
                     "fact": {"launch_failure": "no-reply"}},
                    {"seen_at": T0 + 60, "worker_seen_at": T0 + 60, "produced_at": None,
                     "fact": {"stop": "acknowledged", "at": T0 + 60}},
                ]},
            ]},
            {"at": T0 + 120, "attempts": [
                {"attempt": a1, "role": "head", "facts": [
                    {"seen_at": T0 + 120, "worker_seen_at": T0 + 120, "produced_at": None,
                     "fact": {"provider": "running", "at": T0 + 120}},
                    {"seen_at": T0 + 120, "worker_seen_at": None, "produced_at": T0 + 120, "fact": "heartbeat"},
                    read(90),
                    read(120),
                ]},
                {"attempt": a4, "role": "base-check", "facts": [
                    {"seen_at": T0 + 120, "worker_seen_at": None, "produced_at": None, "fact": "observer-unavailable"},
                ]},
            ]},
            {"at": T0 + 180, "attempts": [
                {"attempt": a1, "role": "head", "facts": [
                    {"seen_at": T0 + 180, "worker_seen_at": T0 + 120, "produced_at": None, "fact": "CHECKOUT_DONE"},
                ]},
            ]},
            {"at": T0 + 240, "attempts": [
                {"attempt": a1, "role": "head", "facts": [
                    {"seen_at": T0 + 210, "worker_seen_at": T0 + 210, "produced_at": None,
                     "fact": {"provider": "finished", "at": T0 + 210}},
                    {"seen_at": T0 + 240, "worker_seen_at": None, "produced_at": T0 + 240, "fact": "heartbeat"},
                ]},
            ]},
        ],
        "project-2": [
            {"at": T0, "attempts": [{"attempt": a3, "role": "head", "facts": []}]},
            {"at": T0 + 60, "attempts": []},
            {"at": T0 + 120, "attempts": [
                {"attempt": a3, "role": "head", "facts": [
                    {"seen_at": T0 + 90, "worker_seen_at": T0 + 90, "produced_at": None, "fact": "RUNNER_ACCEPTED"},
                    read(90),
                    read(120),
                ]},
            ]},
            {"at": T0 + 180, "attempts": [
                {"attempt": a3, "role": "head", "facts": [read(120, seen=180), read(150), read(180)]},
            ]},
            {"at": T0 + 240, "attempts": [
                {"attempt": a3, "role": "head", "facts": [read(210), read(240, fact="poll-missed")]},
                {"attempt": a5, "role": "head", "facts": [
                    {"seen_at": T0 + 210, "worker_seen_at": T0 + 210, "produced_at": None, "fact": "RUNNER_ACCEPTED"},
                    {"seen_at": T0 + 210, "worker_seen_at": T0 + 210, "produced_at": None, "fact": "CHECKOUT_STARTED"},
                    read(210),
                    read(240),
                ]},
            ]},
        ],
    }
    healthy, failed = ReadTally(listed=True), ReadTally()
    for project, documents in expected.items():
        files = [out / project / "snapshots" / f"{slot}.json" for slot in range(5)]
        assert [path.read_bytes() for path in files] == [series._canonical(document) for document in documents]

        loaded = load_snapshots([json.loads(path.read_bytes()) for path in files], project)
        assert {attempt.lane_id: role for attempt, role in loaded.roles.items()} == {
            "project-1": {"a1": "head", "a2": "head", "a4": "base-check"}, "project-2": {"a3": "head", "a5": "head"},
        }[project]
        assert loaded.ticks == tuple(T0 + 60 * slot for slot in range(5))
        assert [
            (o.key.project, o.key.attempt.lane_id, o.seen_at - T0, o.fact,
             None if o.produced_at is None else o.produced_at - T0)
            for o in loaded.observations
        ] == {
            "project-1": [
                ("project-1", "a1", 0, M.RUNNER_ACCEPTED, None),
                ("project-1", "a1", 0, healthy, None),
                ("project-1", "a1", 60, M.CHECKOUT_STARTED, None),
                ("project-1", "a1", 60, ProviderState("queued", T0 + 60), None),
                ("project-1", "a1", 60, "heartbeat", 60),
                ("project-1", "a1", 30, healthy, None),
                ("project-1", "a1", 60, failed, None),
                ("project-1", "a2", 60, LaunchFailureClass.NO_REPLY, None),
                ("project-1", "a2", 60, StopReply("acknowledged", T0 + 60), None),
                ("project-1", "a1", 120, ProviderState("running", T0 + 120), None),
                ("project-1", "a1", 120, "heartbeat", 120),
                ("project-1", "a1", 90, healthy, None),
                ("project-1", "a1", 120, healthy, None),
                ("project-1", "a4", 120, "observer-unavailable", None),
                ("project-1", "a1", 180, M.CHECKOUT_DONE, None),
                ("project-1", "a1", 210, ProviderState("finished", T0 + 210), None),
                ("project-1", "a1", 240, "heartbeat", 240),
            ],
            "project-2": [
                ("project-2", "a3", 90, M.RUNNER_ACCEPTED, None),
                ("project-2", "a3", 90, healthy, None),
                ("project-2", "a3", 120, healthy, None),
                ("project-2", "a3", 180, healthy, None),
                ("project-2", "a3", 150, healthy, None),
                ("project-2", "a3", 180, healthy, None),
                ("project-2", "a3", 210, healthy, None),
                ("project-2", "a3", 240, "poll-missed", None),
                ("project-2", "a5", 210, M.RUNNER_ACCEPTED, None),
                ("project-2", "a5", 210, M.CHECKOUT_STARTED, None),
                ("project-2", "a5", 210, healthy, None),
                ("project-2", "a5", 240, healthy, None),
            ],
        }[project]


REVISE = [
    (A1, [ACCEPTED, (10, M.CHECKOUT_STARTED)],
     {"provider": ProviderState("running", T0 + 100), "heartbeat_at": T0 + 110}),
    (A2, [], {"launch_failure": LaunchFailureClass.NO_REPLY, "stop": StopReply("refused", T0 + 60)}),
]


REVISED_READS = [(X1, [*X1_READS[:2], (105, HEALTHY), (160, HEALTHY)])]


def test_sealed_prefix_is_unchanged_by_later_ticks(tmp_path, monkeypatch):
    monkeypatch.setattr(series.secrets, "token_bytes", lambda size: ordered_key(before=TIMELINE_KEY))
    studies = {
        "full": (TIMELINE_STEPS, SEAL, TIMELINE_READS),
        "short": (TIMELINE_STEPS[:3], dataclasses.replace(SEAL, window_stop=T0 + 120), TIMELINE_READS),
        "revised": (TIMELINE_STEPS[:3] + [REVISE, REVISE], SEAL, TIMELINE_READS[:3] + [REVISED_READS]),
    }
    seals = {}
    for name, (steps, settings, reads) in studies.items():
        (tmp_path / name).mkdir()
        root = series_study(tmp_path / name, steps, TIMELINE_LANES, settings, reads)
        out = tmp_path / name / "out"
        assert seal_study(root, settings, out) == Seal("sealed")
        seals[name] = (out, json.loads((out / "seal.json").read_bytes()))

    for project in ("project-1", "project-2"):
        prefixes = {
            name: [(out / project / "snapshots" / f"{slot}.json").read_bytes() for slot in range(3)]
            for name, (out, _) in seals.items()
        }
        assert prefixes["short"] == prefixes["full"] == prefixes["revised"]
        assert b'"read"' in b"".join(prefixes["short"])
    rosters = [body["attempts"] for _, body in seals.values()]
    assert rosters[0][:4] == rosters[1] and rosters[0] == rosters[2]
    revised_out, revised = seals["revised"]
    assert revised["facts"] == {"clamped": 1, "revisions": 2}
    a3 = {"lane_id": "a3", "run_id": "a3", "attempt": 1, "runner": "claude-cloud"}
    a5 = {"lane_id": "a5", "run_id": "a5", "attempt": 1, "runner": "claude-cloud"}
    assert [(revised_out / "project-2" / "snapshots" / f"{slot}.json").read_bytes() for slot in (3, 4)] == [
        series._canonical({"at": T0 + 180, "attempts": [
            {"attempt": a3, "role": "head", "facts": [read(120, seen=180), read(180)]},
        ]}),
        series._canonical({"at": T0 + 240, "attempts": [{"attempt": a5, "role": "head", "facts": []}]}),
    ]
    assert [(revised_out / "project-1" / "snapshots" / f"{slot}.json").read_bytes() for slot in (3, 4)] == [
        series._canonical({"at": T0 + 60 * slot, "attempts": []}) for slot in (3, 4)
    ]


def test_sealed_snapshots_carry_only_ordinal_identities_fact_times_and_roster_fields(tmp_path, monkeypatch):
    monkeypatch.setattr(series.secrets, "token_bytes", lambda size: ordered_key(before=TIMELINE_KEY))
    root = series_study(tmp_path, TIMELINE_STEPS, TIMELINE_LANES)
    out = tmp_path / "out"

    assert seal_study(root, SEAL, out) == Seal("sealed")

    assert_sealed(out, [0, 1, 2, 3, 4], [])
    roster = json.loads((out / "seal.json").read_bytes())["attempts"]
    assert [entry["ordinal"] for entry in roster] == [f"a{n}" for n in range(1, len(roster) + 1)]
    for entry in roster:
        assert entry.keys() == {"ordinal", "project", "pr", "runner", "role", "number", "stratum", "first_slot"}
    by_ordinal = {entry["ordinal"]: entry for entry in roster}
    listed = set()
    for project in ("project-1", "project-2"):
        for slot in range(5):
            document = json.loads((out / project / "snapshots" / f"{slot}.json").read_bytes())
            assert document.keys() == {"at", "attempts"}
            for item in document["attempts"]:
                assert item.keys() == {"attempt", "role", "facts"}
                identity = item["attempt"]
                assert identity.keys() == {"lane_id", "run_id", "attempt", "runner"}
                assert identity["lane_id"] == identity["run_id"]
                assert re.fullmatch(r"a[1-9][0-9]*", identity["lane_id"])
                entry = by_ordinal[identity["lane_id"]]
                assert (identity["attempt"], identity["runner"], item["role"], f"project-{entry['project']}") == (
                    entry["number"], entry["runner"], entry["role"], project,
                )
                listed.add(identity["lane_id"])
                for fact in item["facts"]:
                    assert fact.keys() == {"seen_at", "worker_seen_at", "produced_at", "fact"}
    assert listed == set(by_ordinal)

    pseudonyms = set()
    for path in (root / "ticks").glob("*.json"):
        for project, rows in json.loads(path.read_bytes())["projects"].items():
            pseudonyms.add(project)
            pseudonyms.update(row[name] for row in rows for name in ("attempt", "pr") if row[name] is not None)
    assert pseudonyms
    for path in every_path(out):
        if path.is_file():
            body = path.read_text(encoding="utf-8")
            assert not [token for token in pseudonyms if token in body]


def test_seal_output_is_owner_only_and_carries_only_tokens_digest_slots_and_counts(tmp_path, umask, monkeypatch):
    os.umask(0o022)
    lanes = [lane("lid-a", started=30), lane("lid-x", run_id="run-2", repo=OTHER, pr="12", started=30)]
    for name in ("good", "bad"):
        (tmp_path / name).mkdir()
    good = exported(tmp_path / "good", ["ok"] * 5, lanes)
    bad = exported(tmp_path / "bad", ["ok"] * 4 + ["missed"], lanes)
    os.umask(umask)
    for root, out, wanted in ((good, tmp_path / "good-out", "sealed"), (bad, tmp_path / "bad-out", "failed")):
        assert seal_study(root, SEAL, out).status == wanted
        if wanted == "sealed":
            assert_sealed(out, [0, 1, 2, 3, 4], [])
        else:
            assert [p.name for p in out.iterdir()] == ["seal.json"]
        for path in every_path(out):
            assert path.lstat().st_mode & 0o7777 == (0o700 if path.is_dir() else 0o600)
        body = json.loads((out / "seal.json").read_bytes())
        if wanted == "sealed":
            assert set(body) == {"schema", "status", "spec", "slots", "attempts", "facts", "excluded", "census"}
            assert set(body["slots"]) == {"expected", "ok", "missed"}
            assert type(body["slots"]["expected"]) is int
            assert all(type(n) is int for n in body["slots"]["ok"] + body["slots"]["missed"])
            assert re.fullmatch(r"[0-9a-f]{16}", body["spec"]) and body["spec"] == SEAL.spec.digest
        else:
            assert body == {"schema": 1, "status": "failed", "reason": "decisive-miss", "slot": 4}
        tick = json.loads((root / "ticks" / "1.json").read_bytes())
        names = [*tick["projects"], *(row["attempt"] for rows in tick["projects"].values() for row in rows)]
        assert len(names) == 4
        words = (PROJECT, PROJECT.casefold(), OTHER, OTHER.upper(), str(tmp_path), ".tmp",
                 (root / "key").read_bytes().hex(), "lid-", "run-", '"12"', *names)
        for path in every_path(out):
            text = path.name if path.is_dir() else path.read_text()
            assert not [word for word in words if word in text]

    before = tree(tmp_path / "good")
    monkeypatch.setattr(os, "replace", failing_replace("seal.json"))
    with pytest.raises(StudyError) as refused:
        seal_study(good, SEAL, tmp_path / "out")
    assert str(refused.value) == "unwritable" and refused.value.__cause__ is None
    assert not (tmp_path / "out").exists() and not list(tmp_path.glob(".out.*"))
    assert tree(tmp_path / "good") == before


SEALED_KEYS = frozenset({
    "schema", "status", "spec", "slots", "attempts", "facts", "excluded", "reason", "slot",
    "expected", "ok", "missed", "clamped", "revisions", "unidentified", "unknown-role",
    "ordinal", "project", "pr", "runner", "role", "number", "stratum", "first_slot",
    "at", "attempt", "lane_id", "run_id", "seen_at", "worker_seen_at", "produced_at", "fact",
    "provider", "stop", "launch_failure", "read", "listed", "fetch_failed", "kind", "launched_at", "ended_at",
    "census", "launched", "total", "carry-in", "in-window", "retry", "base-check", "cancelled", "censored", "short",
    "no-launch", "launch-refused", "never-launched", "unscored", "unknown", "reads", "lifecycle",
})
SEALED_TOKENS = frozenset({
    "claude-cloud", "heartbeat", "observer-unavailable", "poll-missed", "sealed", "failed", SEAL.spec.digest,
    *get_args(LaneKind), *get_args(Stratum), *get_args(SealReason), *(m.name for m in Milestone),
    *PROVIDER_STATES, *STOP_REPLY_CLASSES, *(c.value for c in LaunchFailureClass), *get_args(OutcomeKind),
})
CANARY_A1 = Attempt("cnrylaneq7", "cnryrunq7", 1, "claude-cloud")
CANARY_A2 = Attempt("cnrylaneq7", "cnryrunq7", 2, "claude-cloud")
CANARY_READS = [(-60, HEALTHY), (-40, ReadTally(listed=True, fetch_failed=1)), (-20, HEALTHY), (0, HEALTHY)]
CANARY_STEPS = {
    0: [
        (CANARY_A1, [ACCEPTED], {}),
        (CANARY_A2, [], {"launch_failure": LaunchFailureClass.NO_REPLY, "stop": StopReply("acknowledged", T0)}),
    ],
    2: [(CANARY_A1, [ACCEPTED, STARTED], {
        "provider": ProviderState("running", T0 + 100), "heartbeat_at": T0 + 110, "observer": "unavailable",
    })],
}


def leaves(value):
    if isinstance(value, dict):
        for key, item in value.items():
            yield "key", key
            yield from leaves(item)
    elif isinstance(value, list):
        for item in value:
            yield from leaves(item)
    else:
        yield "value", value


def fact_kind(fact):
    if isinstance(fact, dict):
        return next(iter(fact.keys() & {"launch_failure", "stop", "provider", "read"}))
    return fact if fact in ("heartbeat", "observer-unavailable") else "milestone"


@pytest.mark.parametrize("source", ["export", "db"])
def test_sealed_files_are_owner_only_and_carry_only_ordinals(tmp_path, umask, monkeypatch, source):
    os.umask(0o022)
    sources = canary_sources(tmp_path / "sources", source)
    progress = tmp_path / "progress"
    progress.mkdir()
    roots = {name: tmp_path / name for name in ("good", "bad")}
    for root in roots.values():
        init_study(root, SEAL)
    for slot in range(5):
        for attempt, milestones, fields in CANARY_STEPS.get(slot, []):
            write_attempt(progress, attempt, milestones, pool_member=CANARY_POOL_MEMBER, **fields)
        if slot == 0:
            write_reads(progress, CANARY_A1, CANARY_READS)
        for name, root in roots.items():
            given = tmp_path / "absent" if (name, slot) == ("bad", 4) else progress
            tick = export_tick(root, SEAL, at=T0 + 60 * slot, progress=given, **sources)
            assert tick.status == ("missed" if given != progress else "ok")
    assert CANARY_POOL_MEMBER in "".join(p.read_text() for p in progress.rglob("*.json"))
    os.umask(umask)

    outs = {name: tmp_path / f"{name}-out" for name in roots}
    assert seal_study(roots["good"], SEAL, outs["good"]) == Seal("sealed")
    assert_sealed(outs["good"], [0, 1, 2, 3, 4], [])
    assert seal_study(roots["bad"], SEAL, outs["bad"]) == Seal("failed", "decisive-miss", 4)
    assert_seal(outs["bad"], failed_bytes("decisive-miss", 4))

    roster = json.loads((outs["good"] / "seal.json").read_bytes())["attempts"]
    assert sorted((entry["number"], entry["first_slot"]) for entry in roster) == [(1, 0), (1, 0), (2, 0)]
    kinds = {
        fact_kind(fact["fact"])
        for path in outs["good"].glob("project-*/snapshots/*.json")
        for item in json.loads(path.read_bytes())["attempts"] for fact in item["facts"]
    }
    assert kinds == {"milestone", "launch_failure", "stop", "provider", "heartbeat", "observer-unavailable", "read"}

    for name, out in outs.items():
        root = roots[name]
        pseudonyms = set()
        for path in (root / "ticks").glob("*.json"):
            for project, rows in json.loads(path.read_bytes()).get("projects", {}).items():
                pseudonyms.add(project)
                pseudonyms.update(row[field] for row in rows for field in ("attempt", "pr") if row[field] is not None)
        assert len(pseudonyms) >= 4
        words = [word.casefold() for word in (
            *CANARIES, PROJECT, PROJECT.swapcase(), OTHER, str(tmp_path), ".tmp", "://", "launch-failed",
            "free text", (root / "key").read_bytes().hex(), *pseudonyms,
        )]
        for path in every_path(out)[1:]:
            relative = path.relative_to(out)
            assert re.fullmatch(r"seal\.json|project-[1-9][0-9]*|snapshots|held-outcomes\.json|(0|[1-9][0-9]*)\.json", path.name)
            assert path.lstat().st_mode & 0o7777 == (0o700 if path.is_dir() else 0o600)
            text = str(relative) + ("" if path.is_dir() else path.read_bytes().decode())
            assert not [word for word in words if word in text.casefold()], relative
            if path.is_dir():
                continue
            for kind, leaf in leaves(json.loads(path.read_bytes())):
                if kind == "key":
                    assert leaf in SEALED_KEYS, (relative, leaf)
                elif isinstance(leaf, str):
                    assert leaf in SEALED_TOKENS or re.fullmatch(r"a[1-9][0-9]*|pr(0|[1-9][0-9]*)", leaf), (relative, leaf)
                else:
                    assert leaf is None or type(leaf) in (int, bool) or (
                        type(leaf) is float and math.isfinite(leaf)
                    ), (
                        relative, leaf,
                    )
        assert out.lstat().st_mode & 0o7777 == 0o700

        with pytest.raises(StudyError) as refused:
            seal_study(root, SEAL, out)
        assert str(refused.value) == "exists" and str(tmp_path) not in repr(refused.value)


FINE = dataclasses.replace(SEAL, resolution_seconds=1, window_stop=T0 + 120)
BUDGETED = [ACCEPTED, (0, M.CHECKOUT_STARTED), (0, M.CHECKOUT_DONE)]


def read_series(tmp_path, settings, slots, absent=(), *, legacy=False):
    """Export one attempt over `slots`, each the reads its record holds then, or None for no observation file.

    The attempt's lane is left out of the export at each slot in `absent`. A `legacy` record is rewritten as schema 1,
    which predates the read history.
    """
    root = tmp_path / "study"
    init_study(root, settings)
    progress = tmp_path / "progress"
    progress.mkdir()
    write_attempt(progress, A1, BUDGETED)
    observation = ProgressRecorder(progress).observation_path(A1)
    for slot, events in enumerate(slots):
        if events is None:
            observation.unlink(missing_ok=True)
        else:
            write_reads(progress, A1, events)
            if legacy:
                raw = json.loads(observation.read_bytes())
                dropped = ("first_read_at", "quiet", "quiet_floor", "last_failure")
                observation.write_text(json.dumps({k: v for k, v in raw.items() if k not in dropped} | {"schema": 1}))
        lanes = [] if slot in absent else [lane("lid-a")]
        assert export_slot(root, slot, "ok", lanes, settings=settings) == Tick(slot, "ok")
    return root


def sealed_verdicts(out, settings, projects=("project-1", "project-2")):
    found = set()
    for project in projects:
        files = sorted((out / project / "snapshots").iterdir(), key=lambda path: int(path.stem))
        loaded = load_snapshots([json.loads(path.read_bytes()) for path in files], PROJECT)
        spec = dataclasses.replace(settings.spec, project=PROJECT)
        result = replay(spec, loaded.observations, loaded.roles, loaded.ticks)
        found |= {verdicts for (_, rule), verdicts in result.verdicts.items() if rule == "stage"}
    return found


@pytest.mark.parametrize(("slots", "slot"), [
    ([[(0, HEALTHY)], [(0, HEALTHY), (1, HEALTHY)], [(0, HEALTHY), (1, HEALTHY)]], 2),
    ([[(0, HEALTHY)], [(0, HEALTHY), (33, LIST_FAILED), (45, HEALTHY)]], 1),
], ids=["stale-read-rounds-fresh", "recovery-rounds-into-gap"])
def test_seal_refuses_a_poll_whose_rounded_reads_change_visibility(tmp_path, slots, slot):
    settings = dataclasses.replace(SEAL, window_stop=T0 + 60 * (len(slots) - 1))
    root = read_series(tmp_path, settings, slots)
    assert seal_study(root, settings, tmp_path / "out") == Seal("failed", "reconstruction-mismatch", slot)


def test_seal_keeps_reads_whose_rounding_leaves_visibility_unchanged(tmp_path):
    slots = [[(0, HEALTHY)], [(0, HEALTHY), (25, LIST_FAILED), (45, HEALTHY), (55, HEALTHY)]]
    settings = dataclasses.replace(SEAL, window_stop=T0 + 60)
    root = read_series(tmp_path, settings, slots)
    assert seal_study(root, settings, tmp_path / "out") == Seal("sealed")


def test_filler_reads_claim_no_worker_sight(tmp_path):
    reads = [0, 1, *range(3, 28, 3)]
    events = [(t, HEALTHY) for t in reads]
    settings = dataclasses.replace(FINE, window_stop=T0 + 60)
    root = read_series(tmp_path, settings, [events[:1], events])
    record = json.loads(ProgressRecorder(tmp_path / "progress").observation_path(A1).read_bytes())
    assert record["quiet_floor"] > 0
    out = tmp_path / "out"
    assert seal_study(root, settings, out) == Seal("sealed")
    worker = [
        fact["worker_seen_at"] - T0 for project in ("project-1", "project-2") for slot in (0, 1)
        for entry in json.loads((out / project / "snapshots" / f"{slot}.json").read_bytes())["attempts"]
        for fact in entry["facts"] if isinstance(fact["fact"], dict) and "read" in fact["fact"]
        and fact["worker_seen_at"] is not None
    ]
    assert worker and set(worker) <= set(reads)


@pytest.mark.parametrize("last", [None, [(0, HEALTHY), (60, HEALTHY), (121, HEALTHY)]],
                         ids=["observation-missing", "record-after-snapshot"])
def test_seal_refuses_a_poll_without_observation_evidence_that_replay_would_score(tmp_path, last):
    root = read_series(tmp_path, FINE, [[(0, HEALTHY)], [(0, HEALTHY), (60, HEALTHY)], last])
    assert seal_study(root, FINE, tmp_path / "out") == Seal("failed", "reconstruction-mismatch", 2)


def test_seal_refuses_a_poll_that_drops_an_attempt_replay_would_score(tmp_path):
    slots = [[(0, HEALTHY)], [(0, HEALTHY), (60, HEALTHY)], [(0, HEALTHY), (60, HEALTHY)]]
    root = read_series(tmp_path, FINE, slots, absent={2})
    assert seal_study(root, FINE, tmp_path / "out") == Seal("failed", "reconstruction-mismatch", 2)


def test_seal_keeps_a_poll_with_observation_evidence_that_replay_scores_alike(tmp_path):
    root = read_series(tmp_path, FINE, [[(0, HEALTHY)], [(0, HEALTHY), (60, HEALTHY)], [(0, HEALTHY), (60, HEALTHY)]])
    out = tmp_path / "out"
    assert seal_study(root, FINE, out) == Seal("sealed")
    assert sealed_verdicts(out, FINE) == {("quiet", "quiet", "warned")}


LATE_GAP = [[(0, HEALTHY)], [(0, HEALTHY), (40, HEALTHY)], [(0, HEALTHY), (40, HEALTHY), (59, LIST_FAILED)],
            [(0, HEALTHY), (40, HEALTHY), (59, LIST_FAILED), (125, HEALTHY), (180, HEALTHY)]]


def test_seal_refuses_a_late_gap_whose_clamping_changes_blind_time(tmp_path):
    settings = dataclasses.replace(FINE, window_stop=T0 + 180)
    root = read_series(tmp_path, settings, LATE_GAP)
    assert seal_study(root, settings, tmp_path / "out") == Seal("failed", "reconstruction-mismatch", 2)


def test_seal_keeps_a_gap_reported_on_time(tmp_path):
    settings = dataclasses.replace(FINE, window_stop=T0 + 180)
    root = read_series(tmp_path, settings, [LATE_GAP[0], LATE_GAP[2], LATE_GAP[2], LATE_GAP[3]])
    out = tmp_path / "out"
    assert seal_study(root, settings, out) == Seal("sealed")
    assert all(verdict != "warned" for found in sealed_verdicts(out, settings) for verdict in found)


def held_lane(state, *, launch=None, lane_id="lid-a", run_id="run-1", **fields):
    row = lane(lane_id, run_id=run_id, state=state, **fields)
    return row if launch is None else {**row, "launch_called_at": T0 + launch}


def outcome(kind, launched=None, ended=None, *, ordinal="a1"):
    return {
        "attempt": {"lane_id": ordinal, "run_id": ordinal, "attempt": 1, "runner": "claude-cloud"}, "pr": "pr1",
        "kind": kind, "launched_at": None if launched is None else T0 + launched,
        "ended_at": None if ended is None else T0 + ended,
    }


LIFECYCLE_KEYS = {
    "kind", "launched_at", "ended_at", "state", "started_at", "finished_at", "launch_called_at", "reason_class",
    "lifecycle_unreadable",
}


@pytest.mark.parametrize(("lanes", "absent", "rows"), [
    ([held_lane("running")], False, [outcome("active", 0)]),
    ([held_lane("running")], True, [outcome("incomplete", 0)]),
    ([held_lane("launching", launch=0)], False, [outcome("active", 0)]),
    ([held_lane("launching")], False, [outcome("never-launched")]),
    ([held_lane("reported", finished=100)], False, [outcome("pass", 0, 120)]),
    ([held_lane("reported")], False, [outcome("incomplete", 0)]),
    ([held_lane("timed-out", finished=200)], False, [outcome("timeout", 0, 210)]),
    ([held_lane("cancelled", launch=0, finished=60)], False, [outcome("cancelled", 0, 60)]),
    ([held_lane("dropped", launch=0)], False, [outcome("incomplete", 0)]),
    ([held_lane("gap", launch=0)], False, [outcome("incomplete", 0)]),
    ([held_lane("dropped")], False, [outcome("launch-refused")]),
    ([held_lane("gap")], False, [outcome("launch-refused")]),
    ([held_lane("lost", started=30)], False, [outcome("incomplete", 60)]),
    ([held_lane("launching", reason="launch-failed: no reply")], False, [outcome("launch-refused")]),
    ([held_lane("cancelled", reason=BRIEF_REFUSED)], False, [outcome("launch-refused")]),
    ([held_lane("cancelled", reason="operator")], False, [outcome("never-launched")]),
    ([held_lane("cancelled")], False, [outcome("never-launched")]),
    ([{**held_lane("launching", started=30), "lifecycle_unreadable": True}], False, [outcome("incomplete", 60)]),
    ([held_lane("reported", finished=100), held_lane("timed-out", finished=200)], False,
     [outcome("timeout", 0, 210)]),
    ([held_lane("running"), held_lane("reported", finished=100)], False, [outcome("active", 0)]),
    ([held_lane("reported", finished=60), held_lane("cancelled", finished=150)], False,
     [outcome("cancelled", 0, 150)]),
    ([held_lane("reported", launch=-90, started=-120, finished=100)], False, [outcome("pass", -90, 120)]),
    ([held_lane("reported", launch=10, finished=100)], False, [outcome("pass", 30, 120)]),
    ([held_lane("reported", launch=100, finished=50)], False, [outcome("incomplete", 120)]),
    ([
        held_lane("reported", finished=100),
        held_lane("timed-out", lane_id="lid-b", run_id="run-2", started=60, finished=200),
        held_lane("launching", lane_id="lid-c", run_id="run-3", started=120),
    ], False, [outcome("pass", 0, 120), outcome("timeout", 60, 210, ordinal="a2"),
               outcome("never-launched", ordinal="a3")]),
    ([held_lane("reported", finished=100), {**held_lane("reported", finished=100), "started_at": None}], False,
     [outcome("incomplete", 0)]),
    ([held_lane("reported", finished=100), {**held_lane("timed-out", finished=200), "started_at": None}], False,
     [outcome("incomplete", 0)]),
], ids=[
    "running-present", "running-absent", "launching-called", "launching-uncalled", "reported", "reported-unfinished",
    "timed-out", "cancelled", "dropped-launched", "gap-launched", "dropped-unlaunched", "gap-unlaunched",
    "unrecognized", "launch-failed", "brief-refused", "other-reason", "no-reason", "unreadable",
    "reported-and-timed-out", "running-and-reported", "reported-and-cancelled", "carry-in", "sub-resolution",
    "finish-before-launch", "roster-order", "sibling-masks-untimed-report", "sibling-masks-untimed-timeout",
])
def test_ledger_maps_each_held_lifecycle_to_one_outcome(tmp_path, monkeypatch, lanes, absent, rows):
    monkeypatch.setattr(series.secrets, "token_bytes", lambda size: ordered_key(before=TIMELINE_KEY[:1]))
    root = exported(tmp_path, ["ok"] * 4, lanes)
    assert export_slot(root, 4, "ok", [] if absent else lanes).status == "ok"
    out = tmp_path / "out"

    assert seal_study(root, SEAL, out) == Seal("sealed")

    ledgers = {}
    for n in (1, 2):
        project = out / f"project-{n}"
        assert sorted(p.name for p in project.iterdir()) == ["held-outcomes.json", "snapshots"]
        ledgers[n] = json.loads((project / "held-outcomes.json").read_bytes())
        documents = [json.loads((project / "snapshots" / f"{slot}.json").read_bytes()) for slot in range(5)]
        loaded = load_outcomes(ledgers[n], "p")
        assert {key.attempt for key in loaded.outcomes} == set(load_snapshots(documents, "p").roles)
        assert not {leaf for kind, leaf in leaves(documents) if kind == "key"} & LIFECYCLE_KEYS
    assert ledgers == {1: rows, 2: []}


def test_failed_seal_writes_no_ledger(tmp_path):
    root = exported(tmp_path, ["ok", "ok", "ok", "ok", "missed"], [held_lane("reported", finished=100)])
    out = tmp_path / "out"

    assert seal_study(root, SEAL, out) == Seal("failed", "decisive-miss", 4)

    assert_seal(out, failed_bytes("decisive-miss", 4))


def test_outcome_of_an_invoked_lane_without_a_readable_launch_is_incomplete_at_first_sight():
    lanes = [series._lifecycle({"state": "running", "started_at": "unparseable"})]

    assert series._outcome(lanes, True, T0 + 60, float) == HeldOutcome("incomplete", T0 + 60)


def ledgers(out):
    return {n: json.loads((out / f"project-{n}" / "held-outcomes.json").read_bytes()) for n in (1, 2)}


def reconciled(out, settings=SEAL):
    replays, outcomes = [], {}
    for n in (1, 2):
        project = out / f"project-{n}"
        files = sorted((project / "snapshots").iterdir(), key=lambda path: int(path.stem))
        loaded = load_snapshots([json.loads(path.read_bytes()) for path in files], f"p{n}")
        spec = dataclasses.replace(settings.spec, project=f"p{n}")
        replays.append(replay(spec, loaded.observations, loaded.roles, loaded.ticks))
        outcomes |= load_outcomes(json.loads((project / "held-outcomes.json").read_bytes()), f"p{n}").outcomes
    return reconcile(replays, outcomes)


def census(out):
    return json.loads((out / "seal.json").read_bytes())["census"]


CENSUS_LANES = [
    held_lane("reported", launch=-90, started=-120, finished=100, lane_id="lid-c", run_id="run-c"),
    held_lane("cancelled", launch=0, finished=60, reason="superseded by a newer head"),
    lane("lid-a", attempt=2, runner="codex-cloud", run_id="run-2", started=60),
    lane("lid-b", kind="base-check", pr=8, state="reported", finished=200),
    held_lane("timed-out", finished=200, lane_id="lid-t", run_id="run-t"),
    lane("lid-o", run_id="run-o", started=60),
    lane("lid-d", run_id="run-d"),
    held_lane("reported", started=70, finished=100, lane_id="lid-h", run_id="run-h"),
    held_lane("launching", reason="launch-failed: no reply", lane_id="lid-f", run_id="run-f"),
    held_lane("cancelled", reason=BRIEF_REFUSED, lane_id="lid-r", run_id="run-r"),
    held_lane("launching", lane_id="lid-n", run_id="run-n"),
    lane("lid-s", kind="smoke", run_id="run-s", started=120),
    lane("lid-u", attempt=None),
    lane("lid-v", attempt=None, run_id="run-v"),
]


def test_census_accounts_for_every_launch_and_keeps_no_launch_separate(tmp_path):
    root = exported(tmp_path, ["ok"] * 4, CENSUS_LANES)
    assert export_slot(root, 4, "ok", [row for row in CENSUS_LANES if row["lane_id"] != "lid-d"]).status == "ok"
    out = tmp_path / "out"

    assert seal_study(root, SEAL, out) == Seal("sealed")

    found = census(out)
    assert found == {
        "launched": {"total": 8, "carry-in": 1, "in-window": 7, "retry": 1, "base-check": 1, "cancelled": 1,
                     "censored": 4, "short": 1},
        "no-launch": {"launch-refused": 2, "never-launched": 1},
        "unscored": {"unknown-role": 1, "unidentified": 2},
        "unknown": {"reads": 11, "lifecycle": 0},
    }
    attempts = json.loads((out / "seal.json").read_bytes())["attempts"]
    assert found["launched"]["total"] + sum(found["no-launch"].values()) == len(attempts)
    assert found["launched"]["carry-in"] + found["launched"]["in-window"] == found["launched"]["total"]
    rows = sorted(ledgers(out).values(), key=len)
    assert rows[0] == []
    roles = {f"a{n}": entry["role"] for n, entry in enumerate(attempts, 1)}
    assert sorted(
        (roles[row["attempt"]["lane_id"]], row["attempt"]["attempt"], row["attempt"]["runner"], row["kind"],
         row["launched_at"] and row["launched_at"] - T0, row["ended_at"] and row["ended_at"] - T0)
        for row in rows[1]
    ) == sorted([
        ("head", 1, "claude-cloud", "pass", -90, 120),
        ("head", 1, "claude-cloud", "cancelled", 0, 60),
        ("head", 2, "codex-cloud", "active", 60, None),
        ("base-check", 1, "claude-cloud", "pass", 0, 210),
        ("head", 1, "claude-cloud", "timeout", 0, 210),
        ("head", 1, "claude-cloud", "active", 60, None),
        ("head", 1, "claude-cloud", "incomplete", 0, None),
        ("head", 1, "claude-cloud", "pass", 90, 120),
        ("head", 1, "claude-cloud", "launch-refused", None, None),
        ("head", 1, "claude-cloud", "launch-refused", None, None),
        ("head", 1, "claude-cloud", "never-launched", None, None),
    ])
    scores = reconciled(out).scores
    assert len(scores) == len(attempts)
    assert all(
        (score.rules == {}) == (score.outcome.kind in ("launch-refused", "never-launched")) for score in scores
    )


def test_coincident_local_keys_across_projects_stay_distinct(tmp_path, monkeypatch):
    monkeypatch.setattr(series.secrets, "token_bytes", lambda size: ordered_key(before=TIMELINE_KEY[:1]))
    lanes = [lane("lid-a"), lane("lid-a", repo=OTHER)]
    root = exported(tmp_path, ["ok"] * 5, lanes)
    out = tmp_path / "out"

    assert seal_study(root, SEAL, out) == Seal("sealed")

    attempts = json.loads((out / "seal.json").read_bytes())["attempts"]
    assert [(entry["ordinal"], entry["project"], entry["pr"]) for entry in attempts] == [("a1", 1, 1), ("a2", 2, 2)]
    assert ledgers(out) == {
        1: [{**outcome("active", 0), "pr": "pr1"}],
        2: [{**outcome("active", 0, ordinal="a2"), "pr": "pr2"}],
    }
    assert census(out)["launched"]["total"] == 2


def test_held_outcomes_are_written_apart_from_snapshots(tmp_path, monkeypatch):
    monkeypatch.setattr(series.secrets, "token_bytes", lambda size: ordered_key(before=TIMELINE_KEY[:1]))
    (tmp_path / "progress").mkdir()
    write_attempt(tmp_path / "progress", A1, BUDGETED)
    outs = {}
    for state in ("reported", "timed-out"):
        root = exported(tmp_path, ["ok"] * 5, [held_lane(state, finished=100)], name=state)
        outs[state] = tmp_path / f"{state}-out"
        assert seal_study(root, SEAL, outs[state]) == Seal("sealed")

    for out in outs.values():
        assert sorted(path.relative_to(out).as_posix() for path in out.rglob("held-outcomes.json")) == [
            "project-1/held-outcomes.json", "project-2/held-outcomes.json",
        ]
    snapshots = {
        state: {path.relative_to(out): path.read_bytes() for path in out.glob("project-*/snapshots/*.json")}
        for state, out in outs.items()
    }
    assert snapshots["reported"] == snapshots["timed-out"]
    assert any(b'"facts":[{' in body for body in snapshots["reported"].values())
    assert {state: ledgers(out)[1] for state, out in outs.items()} == {
        "reported": [outcome("pass", 0, 120)], "timed-out": [outcome("timeout", 0, 120)],
    }
    assert census(outs["reported"]) == census(outs["timed-out"])
    assert {state: [score.outcome.kind for score in reconciled(out).scores] for state, out in outs.items()} == {
        "reported": ["pass"], "timed-out": ["timeout"],
    }


GAP = [[(0, HEALTHY)], [(0, HEALTHY), (30, LIST_FAILED)], [(0, HEALTHY), (30, LIST_FAILED)],
       [(0, HEALTHY), (30, LIST_FAILED), (150, HEALTHY), (180, HEALTHY)]]
SEEN = [[(0, HEALTHY)], [(0, HEALTHY), (60, HEALTHY)], [(0, HEALTHY), (60, HEALTHY)]]


@pytest.mark.parametrize(("slots", "legacy", "verdicts", "reads"), [
    (SEEN, False, {("quiet", "quiet", "warned")}, 0),
    ([None, None, None], False, {("unknown", "unknown", "unknown")}, 1),
    (GAP, False, {("quiet", "unknown", "unknown", "quiet")}, 0),
    (SEEN, True, {("unknown", "unknown", "unknown")}, 1),
], ids=["control", "no-record", "open-gap", "schema-1"])
def test_unobservable_intervals_stay_unknown(tmp_path, slots, legacy, verdicts, reads):
    settings = dataclasses.replace(FINE, window_stop=T0 + 60 * (len(slots) - 1))
    root = read_series(tmp_path, settings, slots, legacy=legacy)
    out = tmp_path / "out"

    assert seal_study(root, settings, out) == Seal("sealed")

    assert sealed_verdicts(out, settings) == verdicts
    assert census(out)["unknown"] == {"reads": reads, "lifecycle": 0}


@pytest.mark.parametrize(("statuses", "lanes", "missed", "row", "launched"), [
    (["missed", "ok", "ok", "ok", "ok"], LIVE, [0], outcome("active", 90), {"carry-in": 0, "short": 0}),
    (["ok"] * 5, [{**held_lane("launching", started=30), "lifecycle_unreadable": True}], [],
     outcome("incomplete", 60), {"carry-in": 0, "short": 0}),
    (["ok"] * 5, [held_lane("running", launch=-10, started=-20)], [], outcome("active", 0),
     {"carry-in": 1, "short": 0}),
], ids=["allowed-miss", "unreadable-lifecycle", "carry-in-rounding-onto-window-start"])
def test_unpolled_and_unreadable_lifecycles_stay_unknown(tmp_path, monkeypatch, statuses, lanes, missed, row, launched):
    monkeypatch.setattr(series.secrets, "token_bytes", lambda size: ordered_key(before=TIMELINE_KEY[:1]))
    root = exported(tmp_path, statuses, lanes)
    out = tmp_path / "out"

    assert seal_study(root, SEAL, out) == Seal("sealed")

    assert_sealed(out, [slot for slot in range(5) if slot not in missed], missed)
    assert ledgers(out)[1] == [row]
    found = census(out)
    assert {name: found["launched"][name] for name in launched} == launched
    assert found["unknown"]["lifecycle"] == (row["kind"] == "incomplete")


def test_census_keeps_the_launch_a_superseded_carry_in_showed_before_it_was_cancelled(tmp_path, monkeypatch):
    monkeypatch.setattr(series.secrets, "token_bytes", lambda size: ordered_key(before=TIMELINE_KEY[:1]))
    root = exported(tmp_path, ["ok"] * 2, [held_lane("running", started=-60)])
    superseded = [held_lane("cancelled", started=-60, finished=90, reason="superseded by a newer head")]
    for slot in (2, 3, 4):
        assert export_slot(root, slot, "ok", superseded).status == "ok"
    out = tmp_path / "out"

    assert seal_study(root, SEAL, out) == Seal("sealed")

    assert ledgers(out)[1] == [outcome("cancelled", -60, 90)]
    launched = census(out)["launched"]
    assert {name: launched[name] for name in ("total", "carry-in", "cancelled", "censored")} == dict.fromkeys(
        ("total", "carry-in", "cancelled", "censored"), 1,
    )
    assert census(out)["no-launch"] == {"launch-refused": 0, "never-launched": 0}


def test_census_counts_a_cancelled_lane_never_seen_invoked_as_never_launched(tmp_path, monkeypatch):
    monkeypatch.setattr(series.secrets, "token_bytes", lambda size: ordered_key(before=TIMELINE_KEY[:1]))
    root = exported(tmp_path, ["ok"] * 5, [held_lane("cancelled", started=-60, finished=90, reason="superseded")])
    out = tmp_path / "out"

    assert seal_study(root, SEAL, out) == Seal("sealed")

    assert ledgers(out)[1] == [outcome("never-launched")]
    assert census(out)["launched"]["total"] == 0


@pytest.mark.parametrize(("reason", "kind"), [(BRIEF_REFUSED, "launch-refused"), (None, "incomplete")])
def test_a_refusal_with_unreadable_timing_stays_a_no_launch_record(tmp_path, monkeypatch, reason, kind):
    monkeypatch.setattr(series.secrets, "token_bytes", lambda size: ordered_key(before=TIMELINE_KEY[:1]))
    lanes = [{**held_lane("gap", finished=0, reason=reason), "started_at": None, "lifecycle_unreadable": True}]
    root = exported(tmp_path, ["ok"] * 5, lanes)
    out = tmp_path / "out"

    assert seal_study(root, SEAL, out) == Seal("sealed")

    [row] = ledgers(out)[1]
    assert row["kind"] == kind
    found = census(out)
    refused = kind == "launch-refused"
    assert found["launched"]["total"] == (not refused)
    assert found["no-launch"]["launch-refused"] == refused
    assert found["unknown"]["lifecycle"] == 1
    [score] = reconciled(out).scores
    assert (score.rules == {}) == refused


@pytest.mark.parametrize(("other_run", "reads", "verdicts"), [
    ("run-1", 2, {("unknown", "unknown", "unknown")}),
    ("run-2", 1, {("quiet", "quiet", "warned"), ("unknown", "unknown", "unknown")}),
    (None, 0, {("quiet", "quiet", "warned")}),
], ids=["same-identity", "other-run-names-its-own-file", "one-project"])
def test_a_recorder_file_two_attempts_could_own_stays_unknown(tmp_path, other_run, reads, verdicts):
    lanes = [lane("lid-a")] + ([] if other_run is None else [lane("lid-a", repo=OTHER, run_id=other_run)])
    root = series_study(tmp_path, [[(A1, BUDGETED, {})], [], []], lanes, settings=FINE,
                        reads=[[(A1, r)] for r in SEEN])
    out = tmp_path / "out"

    assert seal_study(root, FINE, out) == Seal("sealed")

    assert census(out)["unknown"]["reads"] == reads
    assert sealed_verdicts(out, FINE) == verdicts


@pytest.mark.parametrize(("later", "row"), [
    ([held_lane("cancelled", started=-60, finished=90, reason="superseded")], outcome("incomplete", 0)),
    ([held_lane("reported", started=-60, finished=90)], outcome("pass", -60, 90)),
], ids=["cancel-hides-an-untimed-invocation", "a-later-start-times-it"])
def test_an_untimed_invocation_held_earlier_is_not_erased(tmp_path, monkeypatch, later, row):
    monkeypatch.setattr(series.secrets, "token_bytes", lambda size: ordered_key(before=TIMELINE_KEY[:1]))
    root = exported(tmp_path, ["ok"] * 2, [held_lane("running", started=-60)])
    for slot in (0, 1):
        held = json.loads((root / "held" / f"{slot}.json").read_bytes())
        [entry] = next(iter(held["projects"].values()))
        entry["lanes"][0]["started_at"] = None
        (root / "held" / f"{slot}.json").write_bytes(series._canonical(held))
    for slot in (2, 3, 4):
        assert export_slot(root, slot, "ok", later).status == "ok"
    out = tmp_path / "out"

    assert seal_study(root, SEAL, out) == Seal("sealed")

    assert ledgers(out)[1] == [row]
    assert census(out)["launched"]["total"] == 1


@pytest.mark.parametrize(("later", "kind", "rules"), [
    ([held_lane("gap", finished=1, reason=BRIEF_REFUSED)], "launch-refused", False),
    ([held_lane("gap", launch=0, finished=1, reason="launch-failed: RunnerOutage")], "incomplete", True),
    ([held_lane("running", launch=0)], "active", True),
], ids=["refusal-clears-the-call", "failed-launch-keeps-its-call", "invocation-keeps-its-call"])
def test_a_launch_call_the_worker_clears_on_refusal_is_no_launch(tmp_path, monkeypatch, later, kind, rules):
    monkeypatch.setattr(series.secrets, "token_bytes", lambda size: ordered_key(before=TIMELINE_KEY[:1]))
    root = exported(tmp_path, ["ok"], [held_lane("launching", launch=0)])
    for slot in (1, 2, 3, 4):
        assert export_slot(root, slot, "ok", later).status == "ok"
    out = tmp_path / "out"

    assert seal_study(root, SEAL, out) == Seal("sealed")

    [row] = ledgers(out)[1]
    assert row["kind"] == kind
    refused = kind == "launch-refused"
    assert census(out)["launched"]["total"] == (not refused)
    assert census(out)["no-launch"]["launch-refused"] == refused
    [score] = reconciled(out).scores
    assert bool(score.rules) == rules


@pytest.mark.parametrize(("first", "verdicts"), [
    ([lane("lid-a"), lane("lid-a", repo=OTHER)], {("unknown", "unknown")}),
    ([lane("lid-a")], {("quiet", "quiet")}),
], ids=["shared-then-alone", "alone-throughout"])
def test_a_recorder_file_once_shared_stays_unknown_after_the_other_project_leaves(tmp_path, first, verdicts):
    settings = dataclasses.replace(FINE, window_stop=T0 + 60)
    root = tmp_path / "study"
    init_study(root, settings)
    progress = tmp_path / "progress"
    progress.mkdir()
    write_attempt(progress, A1, BUDGETED)
    write_reads(progress, A1, SEEN[0])
    assert export_slot(root, 0, "ok", first, settings=settings) == Tick(0, "ok")
    assert export_slot(root, 1, "ok", [lane("lid-a")], settings=settings) == Tick(1, "ok")
    out = tmp_path / "out"

    assert seal_study(root, settings, out) == Seal("sealed")

    assert sealed_verdicts(out, settings) == verdicts


@pytest.mark.parametrize(("first", "verdicts"), [
    ([lane("lid-a", repo=OTHER), lane("lid-a", repo="owner/third")], {("unknown", "unknown")}),
    ([lane("lid-a", repo=OTHER, state="reported", finished=30)], {("unknown", "unknown")}),
    (
        [lane("lid-a", run_id="run-2", repo=OTHER), lane("lid-a", run_id="run-2", repo="owner/third")],
        {("unknown", "quiet")},
    ),
], ids=["shared-by-two-others", "finished-in-another-project", "other-recorder-identity"])
def test_a_recorder_file_another_project_showed_stays_unknown_for_a_later_project(tmp_path, first, verdicts):
    settings = dataclasses.replace(FINE, projects=(PROJECT, OTHER, "owner/third"), window_stop=T0 + 60)
    root = tmp_path / "study"
    init_study(root, settings)
    progress = tmp_path / "progress"
    progress.mkdir()
    write_attempt(progress, A1, BUDGETED)
    write_reads(progress, A1, SEEN[0])
    assert export_slot(root, 0, "ok", first, settings=settings) == Tick(0, "ok")
    assert export_slot(root, 1, "ok", [lane("lid-a", started=60)], settings=settings) == Tick(1, "ok")
    out = tmp_path / "out"
    key = (root / "key").read_bytes()
    scope = sorted(keyed(key, "project", slug.casefold()) for slug in settings.projects)
    own = f"project-{scope.index(keyed(key, 'project', PROJECT.casefold())) + 1}"

    assert seal_study(root, settings, out) == Seal("sealed")

    assert sealed_verdicts(out, settings, (own,)) == verdicts


STALL_BUDGET, BOOT_BUDGET, FIXED_SECONDS, TIMEOUT_AT, PASS_AT, OTHER_PASS_AT = 60, 600, 180, 240, 300, 120
ROUNDTRIP_POLICY = {"name": "roundtrip", "version": 1, "entries": [
    {"project": PROJECT, "provider": "claude-cloud", "stage": stage, "lane_role": "head", "stratum": "first",
     "shadow_seconds": budget}
    for stage, budget in (
        (["CHECKOUT_DONE", "BOOT_STARTED"], STALL_BUDGET), (["BOOT_STARTED", "APP_READY"], BOOT_BUDGET),
    )
]}
TICKS = range(0, 301, 60)
ROUNDTRIP = dataclasses.replace(
    SEAL, policy=parse_policy(ROUNDTRIP_POLICY), window_stop=T0 + TICKS[-1], fixed_seconds=FIXED_SECONDS,
)
PAIRS = 20
STALLED = [(0, M.RUNNER_ACCEPTED), (0, M.CHECKOUT_STARTED), (0, M.CHECKOUT_DONE)]
SLOW_BOOT = [*STALLED, (0, M.BOOT_STARTED)]


def roundtrip_lanes(*, swapped=False):
    stall, boot = ("reported", "timed-out") if swapped else ("timed-out", "reported")
    return [
        *[(Attempt(f"stall-{n}", f"run-s{n}", 1, "claude-cloud"), STALLED, 100 + n, PROJECT, TIMEOUT_AT, stall)
          for n in range(PAIRS)],
        *[(Attempt(f"boot-{n}", f"run-b{n}", 1, "claude-cloud"), SLOW_BOOT, 200 + n, PROJECT, PASS_AT, boot)
          for n in range(PAIRS)],
        (Attempt("other", "run-o", 1, "claude-cloud"), STALLED, 300, OTHER, OTHER_PASS_AT, "reported"),
    ]


def roundtrip_study(tmp_path, lanes, *, slots=range(len(TICKS)), missed=()):
    root = tmp_path / "study"
    init_study(root, ROUNDTRIP)
    progress = tmp_path / "progress"
    progress.mkdir()
    for attempt, milestones, *_ in lanes:
        write_attempt(progress, attempt, milestones)
    for slot in slots:
        at = TICKS[slot]
        rows = []
        for attempt, _, pr, repo, end, state in lanes:
            write_reads(progress, attempt, [(t, HEALTHY) for t in TICKS if t <= min(at, end)])
            row = lane(attempt.lane_id, run_id=attempt.run_id, repo=repo, pr=pr)
            rows.append(row if at < end else {**row, "state": state, "finished_at": T0 + end})
        source = write_export(tmp_path / f"lanes-{slot}.jsonl", rows)
        status, source_progress = ("missed", tmp_path / "absent") if slot in missed else ("ok", progress)
        assert export_tick(root, ROUNDTRIP, at=T0 + at, progress=source_progress, observations=source).status == status
    return root


def sealed_roundtrip(tmp_path, monkeypatch, lanes, **build):
    monkeypatch.setattr(series.secrets, "token_bytes", lambda size: ordered_key(before=TIMELINE_KEY[:1]))
    tmp_path.mkdir(exist_ok=True)
    root = roundtrip_study(tmp_path, lanes, **build)
    out = tmp_path / "out"
    return out, seal_study(root, ROUNDTRIP, out)


def utc(at):
    return datetime.fromtimestamp(at, timezone.utc).isoformat()


def compare(tmp_path, capsys, out, n, project, *snapshots, outcomes=None):
    policy = tmp_path / "policy.json"
    policy.write_text(json.dumps(ROUNDTRIP_POLICY))
    folder = out / f"project-{n}"
    found = ["--snapshot", *map(str, snapshots)] if snapshots else ["--snapshots", str(folder / "snapshots")]
    assert replay_cli([
        "--project", project, "--policy", str(policy), *found,
        "--outcomes", str(outcomes or folder / "held-outcomes.json"),
        "--window-start", utc(ROUNDTRIP.window_start), "--window-stop", utc(ROUNDTRIP.window_stop),
        "--poll-seconds", "60", "--stale-after-seconds", "90", "--fixed-seconds", str(FIXED_SECONDS),
        "--source", "held-out", "--frozen-digest", ROUNDTRIP.spec.digest,
    ]) == 0
    return json.loads(capsys.readouterr().out)


def as_of(warn_from):
    return tuple("quiet" if warn_from is None or t < warn_from else "warned" for t in TICKS)


def test_sealed_series_roundtrips_through_the_landed_replay(tmp_path, monkeypatch, capsys):
    out, seal = sealed_roundtrip(tmp_path, monkeypatch, roundtrip_lanes())
    assert seal == Seal("sealed")
    assert json.loads((out / "seal.json").read_bytes())["spec"] == ROUNDTRIP.spec.digest
    assert census(out)["launched"] | census(out)["no-launch"] == {
        "total": 2 * PAIRS + 1, "carry-in": 0, "in-window": 2 * PAIRS + 1, "retry": 0, "base-check": 0,
        "cancelled": 0, "censored": 0, "short": 0, "launch-refused": 0, "never-launched": 0,
    }

    verdicts = {}
    for n, project in ((1, PROJECT), (2, OTHER)):
        files = sorted((out / f"project-{n}" / "snapshots").iterdir(), key=lambda path: int(path.stem))
        loaded = load_snapshots([json.loads(path.read_bytes()) for path in files], project)
        spec = dataclasses.replace(ROUNDTRIP.spec, project=project)
        result = replay(spec, loaded.observations, loaded.roles, loaded.ticks)
        verdicts[n] = Counter(
            tuple(result.verdicts[attempt, rule] for rule in ("stage", "fixed")) for attempt in loaded.roles
        )
    assert verdicts == {
        1: Counter({(as_of(STALL_BUDGET), as_of(FIXED_SECONDS)): PAIRS, (as_of(None), as_of(FIXED_SECONDS)): PAIRS}),
        2: Counter({(("unknown",) * len(TICKS), as_of(FIXED_SECONDS)): 1}),
    }

    first = compare(tmp_path, capsys, out, 1, PROJECT)
    assert first["replay"]["polls"] == {"observed": len(TICKS), "missed": 0, "largest_gap": 60.0}
    assert Counter(
        (w["rule"], w["stage"], w["eligible_at"] - T0, w["poll_delay"]) for w in first["replay"]["warnings"]
    ) == Counter({
        ("stage", "CHECKOUT_DONE>BOOT_STARTED", STALL_BUDGET, 0): PAIRS,
        ("fixed", "checkout-without-boot", FIXED_SECONDS, 0): PAIRS,
        ("fixed", "boot-without-ready", FIXED_SECONDS, 0): PAIRS,
    })
    stall_polls = sum(t < TIMEOUT_AT for t in TICKS)
    boot_polls = sum(t < PASS_AT for t in TICKS)
    total = first["reconciliation"]["total"]
    assert (total["attempts"], total["eligible"]) == (2 * PAIRS, 2 * PAIRS)
    assert {kind: count for kind, count in total["outcomes"].items() if count} == {"timeout": PAIRS, "pass": PAIRS}
    assert {rule: {k: total["rules"][rule][k] for k in (
        "warned", "quiet", "unknown", "censored", "active_polls", "missing_polls", "warned_on_useful",
        "timeout_recall", "lead_to_timeout",
    )} for rule in ("stage", "fixed")} == {
        "stage": {"warned": PAIRS, "quiet": PAIRS, "unknown": 0, "censored": 0,
                  "active_polls": PAIRS * (stall_polls + boot_polls), "missing_polls": 0, "warned_on_useful": 0,
                  "timeout_recall": 1.0, "lead_to_timeout": dict.fromkeys(("median", "min", "max"),
                                                                           TIMEOUT_AT - STALL_BUDGET)},
        "fixed": {"warned": 2 * PAIRS, "quiet": 0, "unknown": 0, "censored": 0,
                  "active_polls": PAIRS * (stall_polls + boot_polls), "missing_polls": 0, "warned_on_useful": PAIRS,
                  "timeout_recall": 1.0, "lead_to_timeout": dict.fromkeys(("median", "min", "max"),
                                                                           TIMEOUT_AT - FIXED_SECONDS)},
    }
    claim = first["promotion"]
    assert (claim["decision"], claim["reasons"], claim["prs"]) == ("promote", [], {"timeout": PAIRS, "useful": PAIRS})
    assert {rule: (
        claim["rules"][rule]["detected"]["prs"], claim["rules"][rule]["false_warning"]["prs"],
        claim["rules"][rule]["useful_lead"]["median"],
    ) for rule in ("stage", "fixed")} == {
        "stage": (PAIRS, 0, TIMEOUT_AT - STALL_BUDGET), "fixed": (PAIRS, PAIRS, TIMEOUT_AT - FIXED_SECONDS),
    }

    second = compare(tmp_path, capsys, out, 2, OTHER)
    assert [(w["rule"], w["eligible_at"] - T0) for w in second["replay"]["warnings"]] == [("fixed", FIXED_SECONDS)]
    rules = second["reconciliation"]["total"]["rules"]
    assert (rules["stage"]["unknown"], rules["fixed"]["quiet"]) == (1, 1)
    assert second["promotion"]["decision"] == "insufficient"


def test_swapping_terminal_labels_leaves_warnings_unchanged(tmp_path, monkeypatch, capsys):
    reports, snapshots = {}, {}
    for swap in (False, True):
        out, seal = sealed_roundtrip(tmp_path / str(swap), monkeypatch, roundtrip_lanes(swapped=swap))
        assert seal == Seal("sealed")
        snapshots[swap] = contents(out / "project-1" / "snapshots")
        reports[swap] = compare(tmp_path, capsys, out, 1, PROJECT)
    plain, swapped = reports[False], reports[True]

    assert snapshots[False] == snapshots[True]
    assert plain["replay"] == swapped["replay"]
    assert plain["inputs"]["snapshots"] == swapped["inputs"]["snapshots"]
    assert plain["inputs"]["outcomes"] != swapped["inputs"]["outcomes"]
    assert plain["reconciliation"] != swapped["reconciliation"]
    assert swapped["reconciliation"]["total"]["rules"]["stage"]["warned_on_useful"] == PAIRS
    assert (plain["promotion"]["decision"], swapped["promotion"]["decision"]) == ("promote", "hold")


def test_final_snapshot_or_missing_decisive_tick_withholds_promotion(tmp_path, monkeypatch, capsys):
    last = len(TICKS) - 1
    out, seal = sealed_roundtrip(tmp_path / "final", monkeypatch, roundtrip_lanes(), slots=[last])
    assert seal == Seal("failed", "missing-history", 0)
    assert [p.name for p in out.iterdir()] == ["seal.json"]

    out, seal = sealed_roundtrip(tmp_path / "full", monkeypatch, roundtrip_lanes())
    assert seal == Seal("sealed")
    final = out / "project-1" / "snapshots" / f"{last}.json"
    with pytest.raises(SystemExit) as refused:
        compare(tmp_path, capsys, out, 1, PROJECT, final)
    assert refused.value.code == 2
    assert "do not name the same attempts" in capsys.readouterr().err
    shown = {entry["attempt"]["lane_id"] for entry in json.loads(final.read_bytes())["attempts"]}
    trimmed = tmp_path / "trimmed-outcomes.json"
    trimmed.write_text(json.dumps([row for row in ledgers(out)[1] if row["attempt"]["lane_id"] in shown]))
    report = compare(tmp_path, capsys, out, 1, PROJECT, final, outcomes=trimmed)
    assert report["replay"]["polls"]["observed"] == 1
    assert report["promotion"]["decision"] == "insufficient"

    out, seal = sealed_roundtrip(tmp_path / "missed", monkeypatch, roundtrip_lanes(), missed={2})
    assert seal == Seal("failed", "decisive-miss", 2)
    assert [p.name for p in out.iterdir()] == ["seal.json"]
    with pytest.raises(SystemExit) as refused:
        compare(tmp_path, capsys, out, 1, PROJECT)
    assert refused.value.code == 2
    assert "cannot read the snapshots" in capsys.readouterr().err


def iso(stamp):
    return datetime.fromtimestamp(stamp, timezone.utc).isoformat().replace("+00:00", "Z")


def cli_argv(root, command, settings=SETTINGS, **flags):
    found = {
        "--study": Path("study"), "--project": list(settings.projects), "--policy": Path("policy/policy.json"),
        "--resolution-seconds": str(settings.resolution_seconds), "--window-start": iso(settings.window_start),
        "--window-stop": iso(settings.window_stop), "--cadence-seconds": str(settings.cadence_seconds),
        "--stale-after-seconds": str(settings.stale_after),
    }
    if command == "export":
        found |= {"--enable": True, "--at": iso(AT), "--progress": Path("progress"), "--observations": Path("lanes.jsonl")}
    if command == "seal":
        found["--out"] = Path("sealed")
    found |= {f"--{name.replace('_', '-')}": value for name, value in flags.items()}
    argv = [command]
    for flag, value in found.items():
        for item in value if isinstance(value, list) else [value]:
            if item is True:
                argv.append(flag)
            elif item is not None:
                argv += [flag, str(root / item) if isinstance(item, Path) else item]
    return argv


def write_policy(directory, raw=POLICY_RAW):
    directory.mkdir()
    (directory / "policy.json").write_text(json.dumps(raw), encoding="utf-8")


CANARY = "cnryq7"
REFUSALS = [
    pytest.param("export", {"enable": None, "policy": Path(f"{CANARY}/policy.json")}, "disabled", id="export-not-enabled"),
    pytest.param("export", {"enable": None, "enab": True}, "usage", id="export-abbreviated-enable"),
    pytest.param("export", {"at": None}, "usage", id="export-no-at"),
    pytest.param("export", {"progress": None}, "usage", id="export-no-progress"),
    pytest.param("export", {"study": None}, "usage", id="export-no-study"),
    pytest.param("export", {"observations": None}, "source", id="export-no-lane-source"),
    pytest.param("export", {"db": Path("orch.db")}, "source", id="export-both-lane-sources"),
    pytest.param("export", {"at": CANARY}, "time", id="export-unparseable-at"),
    pytest.param("export", {"at": iso(T0 + 30)}, "off-grid", id="export-off-grid-at"),
    pytest.param("export", {"resolution_seconds": CANARY}, "usage", id="export-non-integer-resolution"),
    pytest.param("export", {CANARY: "x"}, "usage", id="export-unknown-flag"),
    pytest.param("export", {"policy": Path(f"{CANARY}.json")}, "policy-unreadable", id="export-unreadable-policy"),
    pytest.param("export", {"policy": Path(f"{CANARY}/bad.json")}, "policy", id="export-malformed-policy"),
    pytest.param("export", {"project": [f"{CANARY}/x"]}, "scope", id="export-mismatched-project"),
    pytest.param("export", {"study": Path(f"{CANARY}-study")}, "manifest", id="export-missing-study"),
    pytest.param("init", {"study": None}, "usage", id="init-no-study"),
    pytest.param("init", {}, "exists", id="init-existing-study"),
    pytest.param("seal", {"out": None}, "usage", id="seal-no-out"),
    pytest.param("seal", {"out": Path("progress")}, "exists", id="seal-existing-out"),
    pytest.param("export", {"progress": ""}, "usage", id="export-empty-progress"),
    pytest.param("export", {"observations": ""}, "usage", id="export-empty-observations"),
    pytest.param("export", {"observations": None, "db": ""}, "usage", id="export-empty-db"),
    pytest.param("export", {"study": ""}, "usage", id="export-empty-study"),
    pytest.param("export", {"policy": ""}, "usage", id="export-empty-policy"),
    pytest.param("init", {"study": ""}, "usage", id="init-empty-study"),
    pytest.param("seal", {"out": ""}, "usage", id="seal-empty-out"),
    pytest.param(
        "export", {"observations": [Path(f"{CANARY}.jsonl"), Path("lanes.jsonl")]}, "usage",
        id="export-repeated-observations",
    ),
    pytest.param(
        "export", {"observations": None, "db": [Path(f"{CANARY}.db"), Path("orch.db")]}, "usage",
        id="export-repeated-db",
    ),
    pytest.param("export", {"at": [CANARY, iso(AT)]}, "usage", id="export-repeated-at"),
    pytest.param("seal", {"out": Path("study/sealed")}, "inside-study", id="seal-out-inside-study"),
    pytest.param("seal", {"out": Path(f"{CANARY}/../study/sealed")}, "inside-study", id="seal-out-dotdot-into-study"),
]


@pytest.mark.parametrize(("command", "flags", "token"), REFUSALS)
def test_export_is_disabled_without_explicit_inputs(tmp_path, monkeypatch, capsys, command, flags, token):
    init_study(tmp_path / "study", SETTINGS)
    write_policy(tmp_path / "policy")
    (tmp_path / CANARY).mkdir()
    (tmp_path / CANARY / "bad.json").write_text(json.dumps({"name": CANARY}), encoding="utf-8")
    write_attempt(tmp_path / "progress", Attempt("lid-a", "run-1", 1, "claude-cloud"), [(0, M.RUNNER_ACCEPTED)])
    write_export(tmp_path / "lanes.jsonl", [lane("lid-a")])
    write_db(tmp_path / "orch.db", [lane("lid-a")])
    monkeypatch.setenv("ORCH_DB", str(tmp_path / "orch.db"))
    monkeypatch.chdir(tmp_path)
    before = contents(tmp_path)

    assert series_cli(cli_argv(tmp_path, command, **flags)) == 2

    assert capsys.readouterr() == ("", f"qa_stage_series: {token}\n")
    assert contents(tmp_path) == before


@pytest.mark.parametrize("source", ["export", "db", "wal"])
def test_export_and_seal_leave_sources_unchanged_and_open_no_network(tmp_path, monkeypatch, capsys, source):
    calls = []

    def refuse(*args, **kwargs):
        calls.append(args)
        raise OSError("network is off in this test")
    for name in ("socket", "create_connection", "getaddrinfo"):
        monkeypatch.setattr(socket, name, refuse)
    write_policy(tmp_path / "policy")
    (tmp_path / "progress").mkdir()
    lanes = [lane("lid-a"), lane("lid-x", run_id="run-2", repo=OTHER, pr="12")]
    sources = write_sources(tmp_path / "sources", lanes, "export" if source == "export" else "db")
    lane_flag = {"observations": Path("sources/lanes.jsonl")} if source == "export" else {
        "observations": None, "db": Path("sources/snapshot.db"),
    }
    writer = sqlite3.connect(sources.get("db", ":memory:"))
    try:
        if source == "wal":
            writer.execute("PRAGMA journal_mode=WAL")
            writer.execute("UPDATE qa_lanes SET state = 'running'")
            writer.commit()
            assert {p.name for p in (tmp_path / "sources").iterdir()} >= {"snapshot.db-wal", "snapshot.db-shm"}
        inputs = snapshot(tmp_path / "progress", tmp_path / "sources", tmp_path / "policy")

        assert series_cli(cli_argv(tmp_path, "init", SEAL)) == 0
        assert json.loads(capsys.readouterr().out) == {
            "settings": hashlib.sha256((tmp_path / "study" / "study.json").read_bytes()).hexdigest(),
            "spec": SEAL.spec.digest,
        }
        for slot in range(5):
            assert series_cli(cli_argv(tmp_path, "export", SEAL, at=iso(T0 + 60 * slot), **lane_flag)) == 0
            out, err = capsys.readouterr()
            assert (json.loads(out), err) == ({"slot": slot, "status": "ok", "reason": None, "outcome": "written"}, "")
        study = snapshot(tmp_path / "study")
        assert series_cli(cli_argv(tmp_path, "seal", SEAL)) == 0
        assert json.loads(capsys.readouterr().out) == {"status": "sealed", "reason": None, "slot": None}

        assert_sealed(tmp_path / "sealed", [0, 1, 2, 3, 4], [])
        assert snapshot(tmp_path / "study") == study
        assert snapshot(tmp_path / "progress", tmp_path / "sources", tmp_path / "policy") == inputs
        assert calls == []
    finally:
        writer.close()


def test_seal_refuses_an_output_inside_the_study_and_a_later_seal_still_succeeds(tmp_path, monkeypatch, capsys):
    write_policy(tmp_path / "policy")
    (tmp_path / "progress").mkdir()
    write_export(tmp_path / "lanes.jsonl", [lane("lid-a")])
    monkeypatch.chdir(tmp_path)
    assert series_cli(cli_argv(tmp_path, "init", SEAL)) == 0
    for slot in range(5):
        assert series_cli(cli_argv(tmp_path, "export", SEAL, at=iso(T0 + 60 * slot))) == 0
    (tmp_path / "link").symlink_to(tmp_path / "study")
    capsys.readouterr()
    study = snapshot(tmp_path / "study")

    for out in (Path("study/sealed"), Path("link/sealed"), Path("study/ticks/sealed")):
        assert series_cli(cli_argv(tmp_path, "seal", SEAL, out=out)) == 2
        assert capsys.readouterr() == ("", "qa_stage_series: inside-study\n")
    assert snapshot(tmp_path / "study") == study

    assert series_cli(cli_argv(tmp_path, "seal", SEAL, out=Path("study-sealed"))) == 0
    assert json.loads(capsys.readouterr().out) == {"status": "sealed", "reason": None, "slot": None}
    assert snapshot(tmp_path / "study") == study


def test_export_write_failure_exits_1_and_a_rerun_commits(tmp_path, monkeypatch, capsys):
    init_study(tmp_path / "study", SETTINGS)
    write_policy(tmp_path / "policy")
    write_attempt(tmp_path / "progress", Attempt("lid-a", "run-1", 1, "claude-cloud"), [(0, M.RUNNER_ACCEPTED)])
    write_export(tmp_path / "lanes.jsonl", [lane("lid-a")])
    argv = cli_argv(tmp_path, "export")

    monkeypatch.setattr(os, "replace", failing_tick_replace("ticks"))
    assert series_cli(argv) == 1
    assert capsys.readouterr() == ("", "qa_stage_series: unwritable\n")
    assert (tmp_path / "study" / "held" / "10.json").exists()
    assert not (tmp_path / "study" / "ticks" / "10.json").exists()
    monkeypatch.undo()

    assert series_cli(argv) == 0
    assert json.loads(capsys.readouterr().out) == {"slot": 10, "status": "ok", "reason": None, "outcome": "written"}


SECRET = "ghp_cnrytokenq7" + "0" * 30
STDOUT_KEYS = {"init": {"settings", "spec"}, "export": {"slot", "status", "reason", "outcome"},
               "seal": {"status", "reason", "slot"}}


@pytest.mark.parametrize("source", ["export", "db"])
def test_outputs_are_owner_only_bounded_and_carry_no_canaries(tmp_path, umask, monkeypatch, capsys, source):
    os.umask(0o022)
    base = tmp_path / "cnrydirq7"
    base.mkdir()
    write_policy(base / "policy")
    (base / "policy" / "cnrybadq7.json").write_text(json.dumps({"name": "cnrybadq7"}), encoding="utf-8")
    renamed = {**POLICY_RAW, "name": "cnryotherq7"}
    (base / "policy" / "cnryotherq7.json").write_text(json.dumps(renamed), encoding="utf-8")
    sources = canary_sources(base / "sources", source)
    lanes = {"observations": sources["observations"]} if source == "export" else {"observations": None, **sources}
    progress = base / "progress"
    for attempt in (CANARY_A1, CANARY_A2):
        write_attempt(progress, attempt, [ACCEPTED], pool_member=CANARY_POOL_MEMBER)
    write_reads(progress, CANARY_A1, CANARY_READS)
    planted = progress / "cnrylaneq7-2.json"
    planted.write_text(json.dumps({**json.loads(planted.read_bytes()), "token": SECRET}), encoding="utf-8")
    if source == "export":
        rows = [json.loads(line) for line in sources["observations"].read_text().splitlines()]
        write_export(sources["observations"], [{**row, "token": SECRET} for row in rows])
    os.umask(umask)

    runs = []

    def run(command, code, settings=SEAL, **flags):
        assert series_cli(cli_argv(base, command, settings, **flags)) == code
        out, err = capsys.readouterr()
        runs.append((command, out, err))
        return out, err

    run("init", 0)
    for slot in range(5):
        run("export", 0, at=iso(T0 + 60 * slot), progress=progress, **lanes)
    tick = json.loads((base / "study" / "ticks" / "4.json").read_bytes())
    rows = [row for found in tick["projects"].values() for row in found]
    assert sorted((row["number"], row["input_status"], row["input_reason"]) for row in rows) == [
        (1, "bound", None), (1, "incompatible-input", "lane-state-unknown"),
        (2, "incompatible-input", "progress-unreadable"),
    ]
    run("seal", 0)
    assert_sealed(base / "sealed", [0, 1, 2, 3, 4], [])
    out, _ = run("export", 1, at=iso(T0 + 120), progress=Path("absent"), **lanes)
    assert json.loads(out)["outcome"] == "conflict"

    sealed = json.loads((base / "sealed" / "seal.json").read_bytes())
    for n in (1, 2):
        folder = base / "sealed" / f"project-{n}"
        assert replay_cli([
            "--project", PROJECT, "--policy", str(base / "policy" / "policy.json"),
            "--snapshots", str(folder / "snapshots"), "--outcomes", str(folder / "held-outcomes.json"),
            "--window-start", iso(SEAL.window_start), "--window-stop", iso(SEAL.window_stop),
            "--poll-seconds", "60", "--stale-after-seconds", "90", "--source", "held-out",
            "--frozen-digest", sealed["spec"],
        ]) == 0
        report, err = capsys.readouterr()
        assert json.loads(report)["replay"]["polls"]["observed"] == 5 and err == ""
        runs.append(("replay", report, err))

    monkeypatch.setattr(series, "MAX_ATTEMPTS_PER_TICK", 1)
    run("init", 0, study=Path("study-b"))
    out, _ = run("export", 0, study=Path("study-b"), progress=progress, at=iso(T0), **lanes)
    assert json.loads(out) == {"slot": 0, "status": "missed", "reason": "over-cap", "outcome": "written"}
    run("seal", 1, study=Path("study-b"), out=Path("sealed-b"))
    monkeypatch.undo()

    refusals = [
        ("export", {"at": "cnryatq7"}, "time"),
        ("export", {"at": iso(T0 + 30)}, "off-grid"),
        ("export", {"at": iso(T0 - 60)}, "out-of-window"),
        ("export", {"cnryflagq7": "cnryvalueq7"}, "usage"),
        ("export", {"policy": Path("cnrypolicyq7.json")}, "policy-unreadable"),
        ("export", {"policy": Path("policy/cnrybadq7.json")}, "policy"),
        ("export", {"policy": Path("policy/cnryotherq7.json")}, "policy"),
        ("export", {"project": ["cnryprojq7/x"]}, "scope"),
        ("export", {"study": Path("cnrymissingq7")}, "manifest"),
        ("seal", {}, "exists"),
    ]
    for command, flags, token in refusals:
        given = {"progress": progress, **lanes} if command == "export" else {}
        assert run(command, 2, **given, **flags) == ("", f"qa_stage_series: {token}\n")

    def leak(*args, **kwargs):
        raise RuntimeError(f"{base} {SECRET} {PROJECT}")
    monkeypatch.setattr("scripts.qa_stage_series.seal_study", leak)
    assert run("seal", 1, out=Path("sealed-c")) == ("", "qa_stage_series: internal\n")

    roots = [base / name for name in ("study", "study-b", "sealed", "sealed-b")]
    assert sorted(p.name for p in base.iterdir()) == [
        "policy", "progress", "sealed", "sealed-b", "sources", "study", "study-b",
    ]
    files = []
    for root in roots:
        for path in every_path(root):
            if path.is_dir():
                assert path.lstat().st_mode & 0o7777 == 0o700, path
            else:
                assert path.is_file() and path.lstat().st_mode & 0o7777 == 0o600, path
                assert path.stat().st_size <= series.MAX_FILE_BYTES
                assert not path.name.endswith(".tmp")
                if path.name != "key":
                    files.append(path)
    assert {path.relative_to(base).parts[0] for path in files if path.parent.name == "conflicts"} == {"study"}
    assert json.loads((base / "sealed-b" / "seal.json").read_bytes())["status"] == "failed"

    for command, out, err in runs:
        if out and command != "replay":
            assert set(json.loads(out)) == STDOUT_KEYS[command]
    haystack = [str(path.relative_to(base)) + path.read_bytes().decode() for path in files]
    haystack += [out + err for _, out, err in runs]
    words = [word.casefold() for word in (*CANARIES, "cnry", "ghp_", PROJECT, OTHER, str(tmp_path), "://")]
    assert not [(word, text[:80]) for text in haystack for word in words if word in text.casefold()]


STAGE_GUIDE = Path(__file__).resolve().parents[1] / "knowledge-base" / "QA_STAGE_SERIES.md"


def guide_seal_commands():
    section = STAGE_GUIDE.read_text(encoding="utf-8").split("## How long is it kept", 1)[1].split("\n## ", 1)[0]
    flat = " ".join(section.split())
    out = re.findall(r"`--out ([^`]+)`", flat)
    return out, re.findall(r"`(mkdir [^`]+)`", flat), re.findall(r"`(rm [^`]+)`", flat)


def run_guide_commands(commands, cwd):
    for command in commands:
        assert subprocess.run(["sh", "-c", command], cwd=cwd, check=False).returncode == 0, command


def test_guide_claims_on_repeated_switches_replay_flags_linkability_and_interrupted_seals(
    tmp_path, monkeypatch, capsys,
):
    write_policy(tmp_path / "policy")
    write_attempt(tmp_path / "progress", Attempt("lid-a", "run-1", 1, "claude-cloud"), [(0, M.RUNNER_ACCEPTED)])
    write_export(tmp_path / "lanes.jsonl", [lane("lid-a")])
    (out_flag,), mkdirs, removals = guide_seal_commands()
    out = Path(out_flag.rstrip("/"))
    unrelated = {
        tmp_path / f".{out.name}.backup" / "prior-report.json": b"prior",
        tmp_path / f".{out.name}.notes": b"notes",
        tmp_path / f".{out.parts[0]}.notes": b"notes",
    }
    for path, data in unrelated.items():
        path.parent.mkdir(exist_ok=True)
        path.write_bytes(data)
    fixed = dataclasses.replace(SEAL, fixed_seconds=300.0)
    assert series_cli(cli_argv(tmp_path, "init", fixed, fixed_seconds="300")) == 0
    capsys.readouterr()
    for slot in range(5):
        argv = cli_argv(tmp_path, "export", fixed, at=iso(T0 + 60 * slot), fixed_seconds="300")
        assert series_cli([*argv, "--enable"]) == 0
        assert json.loads(capsys.readouterr().out)["outcome"] == "written"

    run_guide_commands(mkdirs, tmp_path)
    monkeypatch.setattr(series.shutil, "rmtree", lambda *args, **kwargs: None)
    monkeypatch.setattr(series.os, "rename", lambda *args: (_ for _ in ()).throw(KeyboardInterrupt))
    with pytest.raises(KeyboardInterrupt):
        series_cli(cli_argv(tmp_path, "seal", fixed, fixed_seconds="300", out=out))
    monkeypatch.undo()
    beside = (tmp_path / out).parent
    planted = {tmp_path / path.relative_to(tmp_path).parts[0] for path in unrelated}
    staged = [path for path in beside.iterdir() if path.name.startswith(f".{out.name}.") and path not in planted]
    assert len(staged) == 1 and (staged[0] / "seal.json").exists() and not (tmp_path / out).exists()

    run_guide_commands(removals, tmp_path)
    assert not staged[0].exists() and not (tmp_path / out).exists()
    assert {path: path.read_bytes() if path.exists() else None for path in unrelated} == unrelated

    run_guide_commands(mkdirs, tmp_path)
    assert series_cli(cli_argv(tmp_path, "seal", fixed, fixed_seconds="300", out=out)) == 0
    spec = json.loads((tmp_path / out / "seal.json").read_bytes())["spec"]
    folder = tmp_path / out / "project-1"
    replay = [
        "--project", PROJECT, "--policy", str(tmp_path / "policy" / "policy.json"),
        "--snapshots", str(folder / "snapshots"), "--outcomes", str(folder / "held-outcomes.json"),
        "--window-start", iso(SEAL.window_start), "--window-stop", iso(SEAL.window_stop),
        "--poll-seconds", "60", "--stale-after-seconds", "90", "--source", "held-out", "--frozen-digest", spec,
    ]
    capsys.readouterr()
    with pytest.raises(SystemExit) as refused:
        replay_cli(replay)
    assert refused.value.code == 2 and "frozen digest" in capsys.readouterr().err
    assert replay_cli([*replay, "--fixed-seconds", "300"]) == 0

    (tmp_path / "study" / "key").unlink()
    ticks = [json.loads((tmp_path / "study" / "ticks" / f"{slot}.json").read_bytes()) for slot in range(5)]
    identities = {
        tuple((project, row["attempt"], row["recorder"], row["pr"]) for project, rows in tick["projects"].items()
              for row in rows)
        for tick in ticks
    }
    assert len(identities) == 1 and all(attempt for _, attempt, _, _ in next(iter(identities)))
    held = json.loads((tmp_path / "study" / "held" / "0.json").read_bytes())
    assert {entry["attempt"] for rows in held["projects"].values() for entry in rows} == {
        attempt for _, attempt, _, _ in next(iter(identities))
    }
    retained = [json.loads(line) for line in (tmp_path / "lanes.jsonl").read_text().splitlines()]
    by_start = {row["started_at"]: (row["repo"], row["lane_id"], row["pr"]) for row in retained}
    started = [held_lane["started_at"] for rows in held["projects"].values() for entry in rows
               for held_lane in entry["lanes"]]
    assert [by_start[at] for at in started] == [(PROJECT, "lid-a", 7)]
