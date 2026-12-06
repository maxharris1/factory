from __future__ import annotations

import dataclasses
import json
import math
import os
import re
import stat

import pytest

from lib import steer_control
from lib.steer_control import (
    SPOOL_ENV,
    SpoolReadError,
    SteerError,
    SteerRequest,
    ack_request,
    enqueue_request,
    new_request,
    parse_request,
    poll_requests,
    spool_dir,
)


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


def test_spool_dir_rejects_a_dir_it_cannot_write(tmp_path):
    if os.geteuid() == 0:
        pytest.skip("root writes a mode 0500 directory")
    spool = tmp_path / "spool"
    spool.mkdir(mode=0o500)
    with pytest.raises(SteerError, match="read, write and search access"):
        spool_dir({SPOOL_ENV: str(spool)})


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


JOB = "0490b757c82f4a73"


def make(n: int, job_id: str = JOB) -> SteerRequest:
    return parse_request({**valid(), "id": f"{n:032d}", "job_id": job_id})


@pytest.fixture
def spool(tmp_path):
    path = tmp_path / "spool"
    path.mkdir(mode=0o700)
    return path


def names(path):
    return sorted(os.listdir(path))


def test_enqueue_writes_request_file(spool):
    request = make(1)
    path = enqueue_request(spool, request)
    assert path.parent == spool
    assert re.fullmatch(r"\d{20}-" + request.id + r"\.json", path.name)
    assert stat.S_IMODE(os.lstat(path).st_mode) == 0o640
    assert parse_request(json.loads(path.read_text())) == request
    assert names(spool) == [path.name]


def test_enqueue_mode_ignores_umask(spool):
    old = os.umask(0o077)
    try:
        path = enqueue_request(spool, make(1))
    finally:
        os.umask(old)
    assert stat.S_IMODE(os.lstat(path).st_mode) == 0o640


def test_enqueue_validates_mapping(spool):
    path = enqueue_request(spool, {**valid(), "id": "b" * 20})
    assert parse_request(json.loads(path.read_text())).id == "b" * 20
    with pytest.raises(SteerError):
        enqueue_request(spool, {**valid(), "id": "../" + "a" * 16})
    assert names(spool) == [path.name]


@pytest.mark.parametrize("request_", [None, "x", ["a"]])
def test_enqueue_rejects_non_request(spool, request_):
    with pytest.raises(SteerError):
        enqueue_request(spool, request_)
    assert names(spool) == []


def bad_roots(tmp_path):
    real = tmp_path / "real"
    real.mkdir(mode=0o700)
    link = tmp_path / "link"
    os.symlink(real, link)
    file = tmp_path / "file"
    file.write_text("")
    return real, [link, file, tmp_path / "absent"]


@pytest.mark.parametrize(
    "call",
    [
        lambda root: enqueue_request(root, make(1)),
        lambda root: poll_requests(root, JOB),
        lambda root: ack_request(root, make(1).id, "applied"),
    ],
    ids=["enqueue", "poll", "ack"],
)
def test_rejects_bad_spool_root(tmp_path, call):
    real, roots = bad_roots(tmp_path)
    for root in roots:
        with pytest.raises(SteerError):
            call(root)
    assert names(real) == []


def test_enqueue_refuses_planted_temp_symlink(spool, tmp_path, monkeypatch):
    request = make(1)
    monkeypatch.setattr(steer_control.time, "time_ns", lambda: 7)
    monkeypatch.setattr(steer_control.secrets, "token_hex", lambda n: "ab" * n)
    name = f"{7:020d}-{request.id}.json"
    target = tmp_path / "target"
    target.write_text("original")
    trap = spool / f".{name}.{'ab' * 6}.tmp"
    os.symlink(target, trap)
    with pytest.raises(OSError):
        enqueue_request(spool, request)
    assert os.path.islink(trap)
    assert target.read_text() == "original"
    assert names(spool) == [trap.name]


def test_enqueue_failure_after_temp_cleans_up(spool, monkeypatch):
    def boom(*args):
        raise OSError("disk full")

    monkeypatch.setattr(steer_control.os, "fsync", boom)
    with pytest.raises(OSError):
        enqueue_request(spool, make(1))
    assert names(spool) == []


def test_poll_returns_requests_in_enqueue_order(spool):
    requests = [make(n) for n in (3, 1, 2)]
    for request in requests:
        enqueue_request(spool, request)
    enqueue_request(spool, make(9, job_id="other-job"))
    assert poll_requests(spool, JOB) == requests
    assert poll_requests(spool, JOB) == requests
    assert poll_requests(spool, "other-job") == [make(9, job_id="other-job")]


@pytest.mark.parametrize("job_id", ["..", "a/b", "", 7])
def test_poll_rejects_bad_job_id(spool, job_id):
    with pytest.raises(SteerError):
        poll_requests(spool, job_id)


def test_poll_skips_unsafe_entries_and_leaves_them(spool, tmp_path):
    good = enqueue_request(spool, make(1))
    outside = tmp_path / "outside.json"
    outside.write_text(json.dumps(dataclasses.asdict(make(2))))
    planted = {
        "link": f"{1:020d}-{make(2).id}.json",
        "dir": f"{2:020d}-{make(3).id}.json",
        "big": f"{3:020d}-{make(4).id}.json",
        "bad": f"{4:020d}-{make(5).id}.json",
        "invalid": f"{5:020d}-{make(6).id}.json",
        "fifo": f"{6:020d}-{make(7).id}.json",
    }
    os.symlink(outside, spool / planted["link"])
    (spool / planted["dir"]).mkdir()
    big = {**dataclasses.asdict(make(4)), "text": "x" * 4000}
    (spool / planted["big"]).write_text(json.dumps(big) + " " * (64 * 1024))
    (spool / planted["bad"]).write_text("{not json")
    (spool / planted["invalid"]).write_text(json.dumps({**valid(), "id": make(6).id, "op": "kill"}))
    os.mkfifo(spool / planted["fifo"])
    (spool / "stray.json").write_text(json.dumps(dataclasses.asdict(make(8))))
    assert poll_requests(spool, JOB) == [make(1)]
    assert names(spool) == sorted([good.name, "stray.json", *planted.values()])


def test_poll_reports_an_unreadable_entry_with_the_readable_requests_and_leaves_it(spool):
    blocked = enqueue_request(spool, make(1))
    enqueue_request(spool, make(2))
    blocked.chmod(0)
    with pytest.raises(SpoolReadError) as caught:
        poll_requests(spool, JOB)
    assert caught.value.requests == [make(2)]
    assert blocked.name in str(caught.value)
    blocked.chmod(0o640)
    assert poll_requests(spool, JOB) == [make(1), make(2)]


def test_ack_of_an_unreadable_entry_raises_and_leaves_it_pending(spool):
    blocked = enqueue_request(spool, make(1))
    blocked.chmod(0)
    with pytest.raises(SpoolReadError):
        ack_request(spool, make(1).id, "applied")
    blocked.chmod(0o640)
    assert poll_requests(spool, JOB) == [make(1)]


def test_ack_marks_request_in_place(spool):
    first = enqueue_request(spool, make(1))
    enqueue_request(spool, make(2))
    assert ack_request(spool, make(1).id, "applied", "done", now=lambda: 1234.5) is True
    body = json.loads(first.read_text())
    assert body["ack"] == {"status": "applied", "detail": "done", "acked_at": 1234.5}
    assert parse_request({k: v for k, v in body.items() if k != "ack"}) == make(1)
    assert stat.S_IMODE(os.lstat(first).st_mode) == 0o640
    assert poll_requests(spool, JOB, now=lambda: 1234.5) == [make(2)]
    assert len(names(spool)) == 2


def test_ack_repeat_and_unknown_return_false(spool):
    enqueue_request(spool, make(1))
    assert ack_request(spool, make(1).id, "rejected") is True
    assert ack_request(spool, make(1).id, "applied") is False
    assert ack_request(spool, make(5).id, "applied") is False


def test_ack_ignores_symlinked_request(spool, tmp_path):
    outside = tmp_path / "outside.json"
    outside.write_text(json.dumps(dataclasses.asdict(make(1))))
    os.symlink(outside, spool / f"{1:020d}-{make(1).id}.json")
    assert ack_request(spool, make(1).id, "applied") is False
    assert "ack" not in json.loads(outside.read_text())


@pytest.mark.parametrize(
    ("request_id", "status", "detail"),
    [
        ("a" * 32, "done", ""),
        ("a" * 32, None, ""),
        ("../" + "a" * 16, "applied", ""),
        ("short", "applied", ""),
        ("a" * 32, "applied", 5),
        ("a" * 32, "applied", None),
    ],
)
def test_ack_rejects_bad_input(spool, request_id, status, detail):
    with pytest.raises(SteerError):
        ack_request(spool, request_id, status, detail)


def test_ack_clips_detail(spool):
    path = enqueue_request(spool, make(1))
    assert ack_request(spool, make(1).id, "failed", "d" * 900)
    assert json.loads(path.read_text())["ack"]["detail"] == "d" * 500


def test_ack_replace_failure_keeps_request_pending(spool, monkeypatch):
    path = enqueue_request(spool, make(1))

    def boom(*args):
        raise OSError("replace failed")

    monkeypatch.setattr(steer_control.os, "replace", boom)
    with pytest.raises(OSError):
        ack_request(spool, make(1).id, "applied")
    monkeypatch.undo()
    assert poll_requests(spool, JOB) == [make(1)]
    assert names(spool) == [path.name]


def test_poll_prunes_old_acked_records(spool):
    old = enqueue_request(spool, make(1))
    fresh = enqueue_request(spool, make(2))
    ack_request(spool, make(1).id, "applied", now=lambda: 1000.0)
    ack_request(spool, make(2).id, "applied", now=lambda: 1000.0 + 3600)
    assert poll_requests(spool, JOB, now=lambda: 1000.0 + 24 * 3600 + 1) == []
    assert names(spool) == [fresh.name]
    assert not old.exists()


def read_body(path):
    with path.open(encoding="utf-8") as handle:
        return json.load(handle)


@pytest.mark.parametrize(
    "text",
    [
        "\U0001f600" * steer_control.MAX_TEXT_CHARS,
        "nul\x00 caf\u00e9 \ufffd end",
        ("\U0001f600" + "\u00e9" + "\uffff") * (steer_control.MAX_TEXT_CHARS // 3),
    ],
    ids=["max-astral", "nul-and-non-ascii", "max-mixed"],
)
def test_accepted_request_and_ack_detail_round_trip(spool, text):
    request = new_request(JOB, "nudge", "alice", text=text)
    request_path = enqueue_request(spool, request)
    assert read_body(request_path)["text"] == text
    assert poll_requests(spool, JOB) == [request]
    other = make(2)
    path = enqueue_request(spool, other)
    detail = text[: steer_control.MAX_DETAIL_CHARS]
    assert ack_request(spool, other.id, "failed", detail, now=lambda: 5.0) is True
    assert read_body(path)["ack"] == {"status": "failed", "detail": detail, "acked_at": 5.0}
    assert poll_requests(spool, JOB) == [request]
    assert ack_request(spool, request.id, "applied", detail) is True
    acked = read_body(request_path)
    assert (acked["text"], acked["ack"]["detail"]) == (text, detail)
    assert poll_requests(spool, JOB) == []
    assert ack_request(spool, request.id, "applied", detail) is False


SURROGATE_TEXTS = pytest.mark.parametrize(
    "text",
    [os.fsdecode(b"report-\xff.txt"), "nul\x00 \udcff end", chr(0xD83D) + chr(0xDE00)],
    ids=["surrogateescape", "lone-surrogate", "surrogate-pair"],
)


@SURROGATE_TEXTS
def test_request_with_surrogate_text_is_rejected(spool, text):
    with pytest.raises(SteerError, match="text"):
        new_request(JOB, "nudge", "alice", text=text)
    with pytest.raises(SteerError, match="text"):
        enqueue_request(spool, {**valid(), "text": text})
    with pytest.raises(SteerError, match="actor"):
        enqueue_request(spool, {**valid(), "actor": "al" + text})
    assert names(spool) == []


@SURROGATE_TEXTS
def test_ack_with_surrogate_detail_is_rejected_and_request_stays_pending(spool, text):
    path = enqueue_request(spool, make(1))
    before = path.read_bytes()
    with pytest.raises(SteerError, match="detail"):
        ack_request(spool, make(1).id, "failed", text)
    assert path.read_bytes() == before
    assert names(spool) == [path.name]
    assert poll_requests(spool, JOB) == [make(1)]


@pytest.mark.parametrize("acked_at", [math.nan, math.inf, -1.0])
def test_ack_with_non_finite_time_is_rejected_and_request_stays_pending(spool, acked_at):
    path = enqueue_request(spool, make(1))
    before = path.read_bytes()
    with pytest.raises(SteerError, match="acked_at"):
        ack_request(spool, make(1).id, "applied", now=lambda: acked_at)
    assert path.read_bytes() == before
    assert names(spool) == [path.name]


def test_poll_skips_non_utf8_record_and_leaves_it(spool):
    body = {**dataclasses.asdict(make(2)), "text": "x\udcff"}
    planted = spool / f"{1:020d}-{make(2).id}.json"
    planted.write_bytes(json.dumps(body, ensure_ascii=False).encode("utf-8", "surrogatepass"))
    good = enqueue_request(spool, make(1))
    assert poll_requests(spool, JOB) == [make(1)]
    assert ack_request(spool, make(2).id, "applied") is False
    assert names(spool) == sorted([planted.name, good.name])


def corrupt_ack(body):
    yield "missing-detail", {**body, "ack": {k: v for k, v in body["ack"].items() if k != "detail"}}
    yield "extra-ack-key", {**body, "ack": {**body["ack"], "extra": 1}}
    yield "bad-status", {**body, "ack": {**body["ack"], "status": "done"}}
    yield "long-detail", {**body, "ack": {**body["ack"], "detail": "d" * 501}}
    yield "non-string-detail", {**body, "ack": {**body["ack"], "detail": 7}}
    yield "ack-not-mapping", {**body, "ack": [body["ack"]]}
    yield "bad-request", {**body, "job_id": ".."}
    yield "missing-request-key", {k: v for k, v in body.items() if k != "actor"}


def test_poll_leaves_incomplete_expired_ack_records(spool):
    seed = enqueue_request(spool, make(1))
    ack_request(spool, make(1).id, "applied", "done", now=lambda: 1000.0)
    body = json.loads(seed.read_text())
    seed.unlink()
    planted = {}
    for n, (label, corrupted) in enumerate(corrupt_ack(body), start=10):
        path = spool / f"{n:020d}-{n:032d}.json"
        path.write_text(json.dumps(corrupted))
        planted[label] = path
    assert poll_requests(spool, JOB, now=lambda: 1000.0 + 24 * 3600 + 1) == []
    assert {label: path.exists() for label, path in planted.items()} == dict.fromkeys(planted, True)
