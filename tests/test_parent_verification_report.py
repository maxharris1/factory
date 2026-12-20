import copy
import hashlib
import json
import socket
import sqlite3

import pytest

from scripts import parent_verification_report as report


def _export(**overrides):
    return {
        "provenance": {
            "schema_version": 1, "source_kind": "synthetic-fixture", "project_id": "notes",
            "repo": "Acme/Notes", "exported_at": "2026-12-01T00:00:00Z",
        },
        "parent_number": 1,
        "issues": [{
            "number": 1, "project_id": "notes", "repo": "acme/notes",
            "comments": [{"created_at": "2026-11-30T23:59:59.123456+00:00"}],
        }],
        **overrides,
    }


@pytest.fixture
def run(tmp_path, capsys):
    def invoke(data, *args, project="notes"):
        path = tmp_path / "private-export.json"
        path.write_bytes(data if isinstance(data, bytes) else json.dumps(data).encode())
        code = report.main(["--export", str(path), "--project", project, *args])
        out, err = capsys.readouterr()
        return code, out, err

    return invoke


def test_valid_export_reports_provenance(run):
    data = _export()
    canonical = json.dumps(data, sort_keys=True, separators=(",", ":")).encode()
    digest = hashlib.sha256(canonical).digest().hex(":", 8)
    code, out, err = run(data)
    assert (code, err) == (0, "")
    assert json.loads(out) == {"provenance": {
        **data["provenance"], "as_of": data["provenance"]["exported_at"], "as_of_excluded": 0,
        "input_digest": digest, "mode": "offline-read-only",
    }}
    assert run(json.loads(canonical), "--digest", digest) == (0, out, "")
    data["issues"][0]["comments"][0]["body"] = "Changed"
    assert run(data, "--digest", digest) == (2, "", "refused: digest-mismatch\n")


def test_refuses_as_of_after_export(run):
    data = _export()
    assert run(data, "--as-of", "2026-12-01T00:00:00.000001Z") == (2, "", "refused: as-of-after-export\n")
    for stamp in ("", "2026-12-01", "2026-12-01T00:00:00+01:00"):
        assert run(data, "--as-of", stamp) == (2, "", "refused: invalid-timestamp\n")
    equal = "2026-12-01T00:00:00.000000+00:00"
    code, out, err = run(data, "--as-of", equal)
    assert (code, err) == (0, "")
    assert json.loads(out)["provenance"]["as_of"] == equal


def test_as_of_filters_events(run):
    cutoff = "2026-11-30T12:00:00Z"
    boundary = "2026-11-30T12:00:00.000000+00:00"
    late = "2026-11-30T12:00:00.000001+00:00"
    issue = {
        "number": 1, "created_at": "2026-11-29T12:00:00Z",
        "state": "closed", "reason": "completed", "closed_at": late, "merged_at": late,
        "comments": [{"created_at": boundary}, {"created_at": late}],
    }
    data = _export(
        issues=[issue, {"number": 2, "created_at": late, "comments": [{"created_at": late}]}],
        followups=[{"created_at": boundary, "observed_at": late}],
        artifacts=[{"observed_at": boundary, "closed_at": boundary, "merged_at": boundary}],
    )
    original = copy.deepcopy(data)
    filtered, excluded = report.apply_as_of(data, cutoff)
    assert data == original
    assert filtered == {
        **original,
        "issues": [{
            **issue, "state": "open", "reason": None, "closed_at": None, "merged_at": None,
            "comments": [{"created_at": boundary}],
        }],
        "followups": [],
    }
    assert excluded == 5

    code, out, err = run(data)
    assert (code, err) == (0, "")
    provenance = json.loads(out)["provenance"]
    assert provenance["as_of_excluded"] == 0
    code, out, err = run(data, "--as-of", cutoff, "--digest", provenance["input_digest"])
    assert (code, err) == (0, "")
    assert json.loads(out)["provenance"] == {**provenance, "as_of": cutoff, "as_of_excluded": 5}


def test_default_cutoff_filters_only_after_validation(run):
    future = {"observed_at": "2026-12-02T00:00:00Z"}
    data = _export(followups=[future])
    code, out, err = run(data)
    assert (code, err) == (0, "")
    assert json.loads(out)["provenance"]["as_of_excluded"] == 1
    future["raw_prompt"] = "hidden"
    assert run(data) == (2, "", "refused: forbidden-field\n")


@pytest.mark.parametrize("raw,reason", [
    (b'{"issues":[],"issues":[]}', "duplicate-field"),
    (b'{"issues":[{"comments":[{"id":1,"id":2}]}]}', "duplicate-field"),
    (b"\xff", "unreadable"), (b"{", "invalid-export"),
])
def test_strict_json(run, raw, reason):
    assert run(raw) == (2, "", f"refused: {reason}\n")


def test_missing_file_does_not_disclose_path(tmp_path, capsys):
    code = report.main(["--export", str(tmp_path / "private-name.json"), "--project", "notes"])
    assert (code, *capsys.readouterr()) == (2, "", "refused: unreadable\n")


@pytest.mark.parametrize("number", [b"NaN", b"Infinity", b"-Infinity", b"1e999"])
def test_refuses_nonfinite_numbers(run, number):
    raw = json.dumps(_export(initiative={"observed_at": None})).encode().replace(b"null", number)
    assert run(raw) == (2, "", "refused: invalid-export\n")


@pytest.mark.parametrize("change", [
    {"parent_number": True}, {"parent_number": 0}, {"issues": {}}, {"issues": [1]},
    {"extra": None}, {"provenance": None},
])
def test_invalid_export(run, change):
    assert run(_export(**change)) == (2, "", "refused: invalid-export\n")


def test_issues_required(run):
    data = _export()
    del data["issues"]
    assert run(data) == (2, "", "refused: invalid-export\n")


@pytest.mark.parametrize("change", [
    {"schema_version": 2}, {"schema_version": True}, {"schema_version": 1.0},
    {"extra": 0}, {"source_kind": "live"}, {"source_kind": []},
    {"project_id": "Bad ID"}, {"repo": "../notes"},
])
def test_refuses_bad_provenance(run, change):
    data = _export()
    data["provenance"].update(change)
    reason = "schema-version" if "schema_version" in change else "invalid-export"
    assert run(data) == (2, "", f"refused: {reason}\n")


@pytest.mark.parametrize("stamp", [
    "2026-02-29T00:00:00Z", "2026-12-01T00:00:00.1234567Z", "2026-12-01T00:00:00",
    "2026-12-01T00:00:00+01:00", "2026-12-01 00:00:00Z", None,
])
def test_refuses_bad_timestamp(run, stamp):
    data = _export()
    bad = (2, "", "refused: invalid-timestamp\n")
    data["provenance"]["exported_at"] = stamp
    assert run(data) == bad
    assert run(_export(issues=[{"comments": [{"created_at": stamp}]}])) == bad
    assert run(_export(combined_acceptance={"observed_at": stamp})) == bad


def test_requires_project():
    with pytest.raises(SystemExit) as exc:
        report.main(["--export", "fixture.json"])
    assert exc.value.code == 2


def test_requires_matching_project_before_hygiene(run):
    assert run(_export(issues=[{"author": "someone"}]), project="other") == (2, "", "refused: project-mismatch\n")


@pytest.mark.parametrize("field", [{"project_id": "other"}, {"repo": "acme/books"}, {"repo": None}])
def test_refuses_project_mismatch(run, field):
    assert run(_export(issues=[field])) == (2, "", "refused: project-mismatch\n")
    data = _export(followups=[{"receipts": [field]}])
    assert run(data) == (2, "", "refused: project-mismatch\n")


@pytest.mark.parametrize("name", [
    "prompt", "raw_prompt", "SYSTEM_PROMPT", "user_prompt", "messages", "transcript", "Author",
    "login", "email", "user", "assignee", "assignees", "committer", "actor", "display_name",
])
def test_refuses_forbidden_field(run, name):
    assert run(_export(initiative=[{name: None}])) == (2, "", "refused: forbidden-field\n")


@pytest.mark.parametrize("unsafe", [
    "a@example.org", "https://example.org", "/Users/person/work", "token=hidden", "a" * 32,
    "a" * 41, "A" * 64, "token=" + "a" * 40, "ghp_" + "a" * 40,
])
def test_refuses_unsafe_input(run, unsafe):
    assert run(_export(artifacts=[[unsafe]])) == (2, "", "refused: unsafe-input\n")
    assert run(_export(artifacts=[{unsafe: 0}])) == (2, "", "refused: unsafe-input\n")


@pytest.mark.parametrize("key", ["token", "api_key", "client_secret", "pwd", "credential"])
def test_refuses_structured_secret(run, key):
    assert run(_export(artifacts=[{key: "hidden"}])) == (2, "", "refused: unsafe-input\n")


def test_accepts_raw_commit_hex_in_orch_header(run):
    head = "ab12" * 10
    body = f"<!-- orch:v1 kind=ready from=builder-bot role=builder head={head} -->"
    data = _export(artifacts=[{"digest": "ab12" * 16}])
    data["issues"][0]["comments"][0]["body"] = body
    assert report.load_export(json.dumps(data)) == data
    code, out, err = run(data)
    assert (code, err) == (0, "")
    assert head not in out


def test_input_hash_exception_does_not_apply_to_output(run):
    data = _export()
    data["provenance"]["repo"] = data["issues"][0]["repo"] = "acme/" + "a" * 40
    assert run(data) == (2, "", "refused: unsafe-output\n")


@pytest.mark.parametrize("unsafe", ["a" * 40, "a" * 64, "/home/person/work", "a@example.org"])
def test_output_gate_refuses_unsafe_text(run, monkeypatch, unsafe):
    monkeypatch.setattr(report, "build_report", lambda export, **_: {"body": unsafe})
    assert run(_export()) == (2, "", "refused: unsafe-output\n")


def test_runs_offline(run, monkeypatch):
    def blocked(*args, **kwargs):
        pytest.fail("unexpected network or database access")

    monkeypatch.delenv("ORCH_DB", raising=False)
    monkeypatch.setattr(socket, "socket", blocked)
    monkeypatch.setattr(sqlite3, "connect", blocked)
    data = _export()
    data["provenance"]["source_kind"] = "redacted-tracker-export"
    assert run(data)[0] == 0
