from __future__ import annotations

import dataclasses
import functools
import hashlib
import hmac
import json
import os
import secrets
import shutil
import sqlite3
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

import pytest

from lib import qa_stage_series as series
from lib.qa_lane_progress import (
    Attempt,
    LaneProgress,
    Milestone,
    ObservationRecord,
    ProgressRecorder,
    ReadTally,
    fold_read,
    observe,
)
from lib.qa_stage_budget import parse_policy
from lib.qa_stage_replay import ReplaySpec
from lib.qa_stage_series import (
    MAX_SLOTS,
    SettingsMismatch,
    StudyError,
    StudySettings,
    Tick,
    export_tick,
    init_study,
    open_study,
)
from lib.qa_stage_watch import load_watch_inputs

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


def lane(lane_id, *, attempt=1, runner="claude-cloud", run_id="run-1", repo=PROJECT, pr=7, kind="head", started=0):
    return {
        "lane_id": lane_id, "run_id": run_id, "repo": repo, "pr": pr, "kind": kind, "slice": None,
        "head": "abc", "runner": runner, "attempt": attempt, "started_at": T0 + started,
        "state": "running", "reason": None,
    }


def write_attempt(root, attempt, milestones, reads=None):
    recorder = ProgressRecorder(root)
    progress = LaneProgress(attempt)
    for offset, milestone in milestones:
        progress = observe(progress, attempt, milestone, T0 + offset)
    recorder.save(progress)
    if reads is not None:
        record = ObservationRecord(attempt)
        for offset in reads:
            record = fold_read(record, T0 + offset, ReadTally(listed=True))
        recorder._save_observation(record)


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
            "INSERT INTO qa_lanes VALUES (?, ?, ?, NULL, ?, ?, ?, NULL, 'running', NULL)",
            (row["lane_id"], row["run_id"], row["kind"], row["runner"], row["attempt"], row["started_at"]),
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
    else:
        assert tick == Tick(0, "missed", reason)
        assert json.loads(raw) == header(root, 0, "missed", reason=reason)
    assert raw == json.dumps(json.loads(raw), sort_keys=True, separators=(",", ":")).encode()
    text = raw.decode().casefold()
    assert str(tmp_path).casefold() not in text
    assert not any(word in text for word in (PROJECT.casefold(), OTHER.casefold(), "error", "json", "database"))


M = Milestone
AT = T0 + 600


def study_lanes():
    return [
        lane("lid-a"),
        lane("lid-a", attempt=2, runner="codex-cloud", started=5),
        lane("lid-b", kind="base-check", started=10),
        lane("lid-c", attempt=None, started=15),
        lane("lid-d", started=900),
        lane("a/b", started=20),
        lane("lid-e", runner="Odd Runner", kind="smoke", started=25),
        lane("lid-x", run_id="run-2", repo=OTHER.upper(), pr="12"),
        lane("lid-z", run_id="run-9", repo="other/project", pr=3),
    ]


def write_sources(directory, lanes, source):
    directory.mkdir()
    if source == "export":
        return {"observations": write_export(directory / "lanes.jsonl", lanes)}
    return {"db": write_db(directory / "snapshot.db", lanes)}


@pytest.mark.parametrize("source", ["export", "db"])
def test_export_rows_bind_each_attempt_to_keyed_pseudonyms_runner_role_and_number(tmp_path, source):
    root = tmp_path / "study"
    study = init_study(root, SETTINGS)
    progress = tmp_path / "progress"
    reads = range(0, 600, 30)
    write_attempt(
        progress, Attempt("lid-a", "run-1", 1, "claude-cloud"), [(0, M.RUNNER_ACCEPTED), (60, M.CHECKOUT_DONE)], reads,
    )
    write_attempt(progress, Attempt("lid-a", "run-1", 2, "codex-cloud"), [(5, M.RUNNER_ACCEPTED)])
    write_attempt(progress, Attempt("lid-x", "run-2", 1, "claude-cloud"), [(0, M.RUNNER_ACCEPTED)], reads)
    lanes = study_lanes()
    sources = write_sources(tmp_path / "full", lanes, source)

    assert export_tick(root, SETTINGS, at=AT, progress=progress, **sources) == Tick(10, "ok")

    raw = (root / "ticks" / "10.json").read_bytes()
    tick = json.loads(raw)
    key = (root / "key").read_bytes()
    assert key == study.key
    project, other = (keyed(key, "project", slug.casefold()) for slug in (PROJECT, OTHER))
    assert set(tick["projects"]) == {project, other}

    def row(slug, lane_id, run_id, number, runner, role, status, reason, pr):
        bound = number is not None
        return {
            "attempt": keyed(key, "attempt", slug.casefold(), lane_id, run_id, str(number), runner) if bound else None,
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
        ],
        other: [row(OTHER, "lid-x", "run-2", 1, "claude-cloud", "head", "bound", None, "12")],
    }
    for name, rows in tick["projects"].items():
        assert rows == sorted(rows, key=lambda r: (r["attempt"] or "", series._canonical(r)))
        assert sorted(rows, key=series._canonical) == sorted(expected[name], key=series._canonical)

    reference = write_sources(tmp_path / "reference", [item for item in lanes if item["lane_id"] != "a/b"], source)
    moment = datetime.fromtimestamp(AT, timezone.utc)
    for slug, name in ((PROJECT, project), (OTHER, other)):
        watch = load_watch_inputs(
            project=slug, progress=progress, cutoff=moment, snapshot_at=moment, policy=POLICY, **reference,
        )
        wanted = Counter((r.status, r.reason) for r in watch.rows)
        if slug == PROJECT:
            wanted[("incompatible-input", "lane-identity-unreadable")] += 1
        assert Counter((r["input_status"], r["input_reason"]) for r in tick["projects"][name]) == wanted

    text = raw.decode().casefold()
    leaks = (PROJECT, OTHER, "other/project", "lid-a", "lid-b", "lid-x", "lid-z", "a/b", "run-1", "run-2", "odd runner")
    assert not [word for word in leaks if word.casefold() in text]
