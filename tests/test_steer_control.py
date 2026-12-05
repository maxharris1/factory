from __future__ import annotations

import dataclasses
import os
import re

import pytest

from lib.steer_control import SPOOL_ENV, SteerError, SteerRequest, new_request, parse_request, spool_dir


def valid() -> dict[str, object]:
    return {
        "id": "a" * 32,
        "job_id": "0490b757c82f4a73",
        "op": "nudge",
        "actor": "alice",
        "created_at": 1_700_000_000.5,
        "text": "please rebase",
        "pin_to_pr": False,
    }


def test_parse_valid_round_trips_through_asdict():
    request = parse_request(valid())
    assert request == SteerRequest(
        id="a" * 32,
        job_id="0490b757c82f4a73",
        op="nudge",
        actor="alice",
        created_at=1_700_000_000.5,
        text="please rebase",
        pin_to_pr=False,
    )
    assert parse_request(dataclasses.asdict(request)) == request


def test_optional_fields_default():
    data = valid()
    data["op"] = "pause"
    del data["text"], data["pin_to_pr"]
    request = parse_request(data)
    assert request.text is None
    assert request.pin_to_pr is False


@pytest.mark.parametrize(
    "value",
    ["A" * 16, "z" * 64, "a-b_c" + "0" * 11, "9" * 40],
)
def test_accepts_id_bounds(value):
    assert parse_request({**valid(), "id": value}).id == value


@pytest.mark.parametrize("value", ["x", "job.1", "a" * 64, "a..b", ".hidden"])
def test_accepts_job_ids(value):
    assert parse_request({**valid(), "job_id": value}).job_id == value


@pytest.mark.parametrize("op", ["pause", "resume", "stop"])
def test_non_nudge_ops_accept_missing_text(op):
    assert parse_request({**valid(), "op": op, "text": None}).op == op


def test_accepts_int_created_at_and_true_pin_and_max_text():
    request = parse_request({**valid(), "created_at": 5, "pin_to_pr": True, "text": "t" * 4000})
    assert (request.created_at, request.pin_to_pr, len(request.text or "")) == (5, True, 4000)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("id", 123),
        ("id", None),
        ("id", "a" * 15),
        ("id", "a" * 65),
        ("id", "../" + "a" * 16),
        ("id", "a/b" + "c" * 16),
        ("id", "a" * 16 + "\n"),
        ("id", "a" * 15 + "."),
        ("job_id", 7),
        ("job_id", ""),
        ("job_id", "."),
        ("job_id", ".."),
        ("job_id", "../x"),
        ("job_id", "a/b"),
        ("job_id", "a" * 65),
        ("job_id", "job\n"),
        ("op", "kill"),
        ("op", "NUDGE"),
        ("op", None),
        ("text", "t" * 4001),
        ("text", 5),
        ("text", None),
        ("text", ""),
        ("text", "   "),
        ("actor", ""),
        ("actor", "   "),
        ("actor", "a" * 65),
        ("actor", "ali\nce"),
        ("actor", "ali\x00ce"),
        ("actor", 1),
        ("created_at", 0),
        ("created_at", -1),
        ("created_at", float("nan")),
        ("created_at", float("inf")),
        ("created_at", True),
        ("created_at", "1"),
        ("created_at", None),
        ("pin_to_pr", 1),
        ("pin_to_pr", "true"),
        ("pin_to_pr", None),
    ],
)
def test_rejects_bad_field(field, value):
    with pytest.raises(SteerError):
        parse_request({**valid(), field: value})


@pytest.mark.parametrize("field", ["id", "job_id", "op", "actor", "created_at"])
def test_rejects_missing_required_key(field):
    data = valid()
    del data[field]
    with pytest.raises(SteerError):
        parse_request(data)


def test_rejects_unknown_key():
    with pytest.raises(SteerError):
        parse_request({**valid(), "priority": 1})


@pytest.mark.parametrize("data", [None, [], "id=x", [("id", "a" * 32)]])
def test_rejects_non_mapping(data):
    with pytest.raises(SteerError):
        parse_request(data)


def test_new_request_builds_valid_request():
    request = new_request("job-1", "nudge", "alice", text="go", pin_to_pr=True, now=lambda: 42.0)
    assert re.fullmatch(r"[0-9a-f]{32}", request.id)
    assert (request.job_id, request.op, request.actor, request.created_at, request.text, request.pin_to_pr) == (
        "job-1",
        "nudge",
        "alice",
        42.0,
        "go",
        True,
    )
    assert parse_request(dataclasses.asdict(request)) == request


def test_new_request_ids_are_unique():
    assert new_request("j", "stop", "a").id != new_request("j", "stop", "a").id


@pytest.mark.parametrize(
    ("args", "kwargs"),
    [
        (("..", "stop", "alice"), {}),
        (("job", "kill", "alice"), {}),
        (("job", "nudge", "alice"), {}),
        (("job", "nudge", "alice"), {"text": " "}),
        (("job", "stop", " "), {}),
        (("job", "stop", "alice"), {"pin_to_pr": 1}),
        (("job", "stop", "alice"), {"now": lambda: 0.0}),
    ],
)
def test_new_request_rejects_bad_input(args, kwargs):
    with pytest.raises(SteerError):
        new_request(*args, **kwargs)


def test_direct_construction_validates():
    with pytest.raises(SteerError):
        SteerRequest(id="short", job_id="j", op="stop", actor="a", created_at=1.0)


def test_spool_dir_unset_is_none():
    assert spool_dir({}) is None


@pytest.mark.parametrize("mode", [0o700, 0o750, 0o770])
def test_spool_dir_accepts_private_dir(tmp_path, mode):
    spool = tmp_path / "spool"
    spool.mkdir()
    os.chmod(spool, mode)
    assert spool_dir({SPOOL_ENV: str(spool)}) == spool


def test_spool_dir_rejects_empty():
    with pytest.raises(SteerError):
        spool_dir({SPOOL_ENV: ""})


def test_spool_dir_rejects_relative(tmp_path, monkeypatch):
    (tmp_path / "spool").mkdir(mode=0o700)
    monkeypatch.chdir(tmp_path)
    with pytest.raises(SteerError):
        spool_dir({SPOOL_ENV: "spool"})


def test_spool_dir_rejects_missing(tmp_path):
    with pytest.raises(SteerError):
        spool_dir({SPOOL_ENV: str(tmp_path / "absent")})


def test_spool_dir_rejects_file(tmp_path):
    path = tmp_path / "file"
    path.write_text("")
    os.chmod(path, 0o600)
    with pytest.raises(SteerError):
        spool_dir({SPOOL_ENV: str(path)})


def test_spool_dir_rejects_symlink_to_private_dir(tmp_path):
    real = tmp_path / "real"
    real.mkdir()
    os.chmod(real, 0o700)
    link = tmp_path / "link"
    os.symlink(real, link)
    with pytest.raises(SteerError):
        spool_dir({SPOOL_ENV: str(link)})


@pytest.mark.parametrize("mode", [0o755, 0o701, 0o702, 0o704, 0o777])
def test_spool_dir_rejects_world_access(tmp_path, mode):
    spool = tmp_path / "spool"
    spool.mkdir()
    os.chmod(spool, mode)
    with pytest.raises(SteerError):
        spool_dir({SPOOL_ENV: str(spool)})
