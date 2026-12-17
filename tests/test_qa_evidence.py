from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import tarfile
import traceback
from pathlib import Path

import pytest

from lib import qa_evidence
from lib.dispatch.errors_text import scrub_detail
from lib.pstack_pin import ROOT
from lib.qa_evidence import EvidenceRefused, collect
from lib.qa_storage import BUNDLE_NAME, PASS_OUTPUT, RESULT_NAME, StorageError, lane_prefix
from tests.qa_support import FakeStorage, bundle as _bundle

REPO = "acme/shop"
RUN = "run-7"
TICKET = "787"
PREFIX = lane_prefix(REPO, RUN, 1)
SIGNED_LOG_LINE = "GET https://bucket.example/x?X-Amz-Signature=abc123 failed"


def _file(name: str, data: bytes) -> tuple[tarfile.TarInfo, bytes]:
    info = tarfile.TarInfo(name)
    info.size = len(data)
    return info, data


def _special(name: str, kind: bytes, linkname: str = "") -> tuple[tarfile.TarInfo, None]:
    info = tarfile.TarInfo(name)
    info.type = kind
    info.linkname = linkname
    return info, None


def _result(**fields: object) -> dict[str, object]:
    return {"run_id": RUN, "lane": 1, "commit": "c0ffee", "status": "pass", "artifacts": [], **fields}


def _storage(result: dict[str, object] | None, bundle: bytes | None) -> FakeStorage:
    objects = {}
    if result is not None:
        objects[PREFIX + RESULT_NAME] = json.dumps(result).encode()
    if bundle is not None:
        objects[PREFIX + BUNDLE_NAME] = bundle
    return FakeStorage(objects)


def _collect(evidence_root: Path, storage: FakeStorage, **overrides: object) -> dict | qa_evidence.PendingBundle | None:
    args: dict = {"storage": storage, "repo": REPO, "ticket": TICKET, "root": evidence_root}
    return collect(RUN, 1, **{**args, **overrides})


def _lane_dir(root: Path) -> Path:
    return root / "acme" / "shop" / TICKET / RUN / "lane-1"


def _tree(root: Path) -> dict[str, bytes]:
    return {p.relative_to(root).as_posix(): p.read_bytes() for p in root.rglob("*") if p.is_file()}


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


@pytest.fixture
def root(tmp_path: Path) -> Path:
    root = tmp_path / "evidence"
    root.mkdir()
    (root / "sentinel.txt").write_text("keep me")
    return root


def _assert_nothing_stored(root: Path) -> None:
    assert not (root / "acme").exists()
    assert list((root / ".staging").iterdir()) == []
    assert (root / "sentinel.txt").read_text() == "keep me"


def test_happy_path_stores_evidence_with_manifest(root: Path) -> None:
    shot = b"\x89PNG fake screenshot"
    raw_log = f"booting\n{SIGNED_LOG_LINE}\n".encode()
    bundle = _bundle(
        _special("screens", tarfile.DIRTYPE),
        _file("screens/home.png", shot),
        _file("app.log", raw_log),
    )
    artifacts = [
        {"path": "screens/home.png", "sha256": _sha(shot), "size": len(shot)},
        {"path": "app.log", "sha256": _sha(raw_log), "size": len(raw_log)},
    ]

    returned = _collect(root, _storage(_result(artifacts=artifacts), bundle))

    assert returned is not None
    assert returned["status"] == "pass"
    assert returned["mismatches"] == [], "artifact checks ran on the uploaded bytes, before scrubbing"
    lane = _lane_dir(root)
    assert qa_evidence.lane_dir(root, REPO, TICKET, RUN, 1) == lane
    assert qa_evidence.stored(lane) == returned
    assert (lane / "screens" / "home.png").read_bytes() == shot
    assert json.loads((lane / RESULT_NAME).read_text())["artifacts"] == artifacts
    manifest = json.loads((lane / "manifest.json").read_text())
    assert (manifest["run_id"], manifest["lane"], manifest["commit"]) == (RUN, 1, "c0ffee")
    assert manifest["mismatches"] == []
    assert [f["path"] for f in manifest["files"]] == ["app.log", RESULT_NAME, "screens/home.png"]
    for entry in manifest["files"]:
        stored = (lane / entry["path"]).read_bytes()
        assert (entry["sha256"], entry["size"]) == (_sha(stored), len(stored))
    assert manifest["files"][0]["sha256"] != _sha(raw_log), "manifest hashes are post-scrub"
    assert manifest["note"]
    assert list((root / ".staging").iterdir()) == []


def test_second_collect_for_same_lane_is_refused_and_first_is_untouched(root: Path) -> None:
    storage = _storage(_result(), _bundle(_file("a.txt", b"first")))
    _collect(root, storage)
    before = _tree(root / "acme")

    storage.objects[PREFIX + BUNDLE_NAME] = _bundle(_file("a.txt", b"second"))
    with pytest.raises(EvidenceRefused, match="already stored"):
        _collect(root, storage)

    assert _tree(root / "acme") == before
    assert list((root / ".staging").iterdir()) == []


@pytest.mark.parametrize(
    "members",
    [
        pytest.param([_file("../x", b"escaped")], id="dotdot"),
        pytest.param([_file("../../../sentinel.txt", b"overwritten")], id="dotdot-onto-sentinel"),
        pytest.param([_file("/tmp/qa-evidence-abs", b"escaped")], id="absolute"),
        pytest.param(
            [_special("link", tarfile.SYMTYPE, "../../../sentinel.txt"), _file("link", b"overwritten")],
            id="symlink",
        ),
        pytest.param(
            [_special("hard", tarfile.LNKTYPE, "../../../sentinel.txt"), _file("hard", b"overwritten")],
            id="hardlink",
        ),
        pytest.param([_special("dev/tty0", tarfile.CHRTYPE)], id="char-device"),
        pytest.param([_special("pipe", tarfile.FIFOTYPE)], id="fifo"),
    ],
)
def test_unsafe_member_is_refused_and_nothing_is_written(root: Path, members: list) -> None:
    bundle = _bundle(_file("ok.txt", b"fine"), *members)

    with pytest.raises(EvidenceRefused) as refused:
        _collect(root, _storage(_result(), bundle))

    assert members[0][0].name in str(refused.value)
    _assert_nothing_stored(root)
    assert not (root / "x").exists()
    assert not (root / ".staging" / "x").exists()
    assert not Path("/tmp/qa-evidence-abs").exists()


def test_bundle_over_twice_the_cap_is_refused(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(qa_evidence, "BUNDLE_CAP", 1024)
    bundle = _bundle(_file("a.bin", bytes(1500)), _file("b.bin", bytes(1500)))
    assert len(bundle) < 1024, "the compressed bundle itself is under the cap"

    with pytest.raises(EvidenceRefused, match="more than 2048 bytes"):
        _collect(root, _storage(_result(), bundle))

    _assert_nothing_stored(root)


def test_bundle_under_twice_the_cap_is_stored(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(qa_evidence, "BUNDLE_CAP", 1024)
    bundle = _bundle(_file("a.bin", bytes(1000)), _file("b.bin", bytes(1000)))

    _collect(root, _storage(_result(), bundle))

    assert (_lane_dir(root) / "b.bin").read_bytes() == bytes(1000)


def test_bundle_with_too_many_members_is_refused(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(qa_evidence, "MAX_MEMBERS", 2)
    bundle = _bundle(_file("a", b""), _file("b", b""), _file("c", b""))

    with pytest.raises(EvidenceRefused, match="more than 2 members"):
        _collect(root, _storage(_result(), bundle))

    _assert_nothing_stored(root)


@pytest.mark.parametrize(
    "members",
    [
        pytest.param([_file("a.txt", b"one"), _file("a.txt", b"two")], id="duplicate"),
        pytest.param([_file("a", b"file"), _file("a/b", b"child")], id="file-as-dir"),
        pytest.param([_file("manifest.json/x", b"x")], id="reserved-as-dir"),
    ],
)
def test_colliding_members_are_refused(root: Path, members: list) -> None:
    with pytest.raises(EvidenceRefused):
        _collect(root, _storage(_result(), _bundle(*members)))
    _assert_nothing_stored(root)


def test_unreadable_bundle_is_refused(root: Path) -> None:
    with pytest.raises(EvidenceRefused, match="not a readable tar.gz"):
        _collect(root, _storage(_result(), b"not a tarball"))
    _assert_nothing_stored(root)


def test_missing_bundle_is_pending_until_it_arrives(root: Path) -> None:
    result = _result()
    storage = _storage(result, None)
    pending = _collect(root, storage)
    assert isinstance(pending, qa_evidence.PendingBundle)
    assert pending.result == result
    _assert_nothing_stored(root)

    storage.objects[PREFIX + BUNDLE_NAME] = _bundle(_file("a.txt", b"arrived"))
    assert _collect(root, storage) == {**result, "mismatches": []}
    assert (_lane_dir(root) / "a.txt").read_bytes() == b"arrived"


def test_verdict_checkpoint_is_scoped_to_run_and_lane() -> None:
    data = json.dumps({"run_id": RUN, "lane": 1, "commit": "c0ffee"}).encode()
    storage = FakeStorage({PREFIX + "verdict.json": data})

    assert qa_evidence.verdict_checkpoint(RUN, 1, "c0ffee", storage=storage, repo=REPO)
    assert not qa_evidence.verdict_checkpoint(RUN, 2, "c0ffee", storage=storage, repo=REPO)
    assert not qa_evidence.verdict_checkpoint("run-8", 1, "c0ffee", storage=storage, repo=REPO)
    assert not qa_evidence.verdict_checkpoint(RUN, 1, "c0ffee", storage=storage, repo="acme/other")


@pytest.mark.parametrize(
    "data",
    [
        b"not json",
        b"[]",
        b"{}",
        json.dumps({"run_id": RUN, "lane": 1}).encode(),
        json.dumps({"run_id": RUN, "lane": True, "commit": "c0ffee"}).encode(),
        json.dumps({"run_id": RUN, "lane": 1.0, "commit": "c0ffee"}).encode(),
        json.dumps({"run_id": RUN, "lane": 2, "commit": "c0ffee"}).encode(),
        json.dumps({"run_id": "run-8", "lane": 1, "commit": "c0ffee"}).encode(),
        json.dumps({"run_id": RUN, "lane": 1, "commit": "wrong"}).encode(),
    ],
)
def test_malformed_or_mismatched_verdict_checkpoint_is_refused(data: bytes) -> None:
    storage = FakeStorage({PREFIX + "verdict.json": data})
    with pytest.raises(EvidenceRefused):
        qa_evidence.verdict_checkpoint(RUN, 1, "c0ffee", storage=storage, repo=REPO)


def test_verdict_checkpoint_refusal_does_not_include_the_marker_contents() -> None:
    data = json.dumps({"run_id": RUN, "lane": 1, "commit": SIGNED_LOG_LINE}).encode()
    storage = FakeStorage({PREFIX + "verdict.json": data})

    with pytest.raises(EvidenceRefused) as caught:
        qa_evidence.verdict_checkpoint(RUN, 1, "c0ffee", storage=storage, repo=REPO)

    assert SIGNED_LOG_LINE not in "".join(traceback.format_exception(caught.value))


def test_verdict_checkpoint_abides_by_the_fetch_cap() -> None:
    data = json.dumps({"run_id": RUN, "lane": 1, "commit": "c0ffee"}).encode().ljust(4097)
    storage = FakeStorage({PREFIX + "verdict.json": data})

    with pytest.raises(StorageError, match="4096 bytes"):
        qa_evidence.verdict_checkpoint(RUN, 1, "c0ffee", storage=storage, repo=REPO)


def test_absent_result_returns_none_and_stores_nothing(root: Path) -> None:
    assert _collect(root, _storage(None, _bundle(_file("a.txt", b"x")))) is None
    _assert_nothing_stored(root)


def test_on_result_receives_parsed_result_before_bundle_storage_error(root: Path) -> None:
    expected = _result()
    storage = _storage(expected, None)
    orig_fetch = storage.fetch

    def fail_bundle(key: str, dest: Path, cap: int) -> bool:
        if key.endswith(BUNDLE_NAME):
            raise StorageError("HTTP 503")
        return orig_fetch(key, dest, cap)

    storage.fetch = fail_bundle  # type: ignore[method-assign]
    seen: list[dict] = []
    with pytest.raises(StorageError, match="HTTP 503"):
        _collect(root, storage, on_result=seen.append)
    assert seen == [expected]
    _assert_nothing_stored(root)


@pytest.mark.parametrize(
    "result",
    [_result(run_id="run-8"), _result(lane=2), _result(lane=True), ["not", "an", "object"]],
    ids=["other-run", "other-lane", "bool-lane", "not-object"],
)
def test_result_for_another_run_or_lane_is_refused(root: Path, result: object) -> None:
    storage = _storage(None, _bundle(_file("a.txt", b"x")))
    storage.objects[PREFIX + RESULT_NAME] = json.dumps(result).encode()
    with pytest.raises(EvidenceRefused):
        _collect(root, storage)
    _assert_nothing_stored(root)


def test_artifact_mismatches_reach_manifest_and_result(root: Path) -> None:
    shot = b"screenshot bytes"
    bundle = _bundle(_file("shot.png", shot), _file("short.png", b"abc"))
    artifacts = [
        {"path": "shot.png", "sha256": "0" * 64, "size": len(shot)},
        {"path": "gone.png", "sha256": _sha(b""), "size": 0},
        {"path": "short.png", "sha256": _sha(b"abc"), "size": 99},
        {"path": "../../../sentinel.txt", "sha256": _sha(b"keep me"), "size": 7},
        {"path": "/etc/hostname", "sha256": "0" * 64, "size": 1},
    ]

    returned = _collect(root, _storage(_result(artifacts=artifacts), bundle))

    expected = [
        {"path": "shot.png", "reason": "sha256"},
        {"path": "gone.png", "reason": "missing"},
        {"path": "short.png", "reason": "size"},
        {"path": "../../../sentinel.txt", "reason": "bad path"},
        {"path": "/etc/hostname", "reason": "bad path"},
    ]
    assert returned is not None and returned["mismatches"] == expected
    manifest = json.loads((_lane_dir(root) / "manifest.json").read_text())
    assert manifest["mismatches"] == expected


def test_artifact_mismatches_name_the_canonical_path(root: Path) -> None:
    shot = b"screenshot bytes"
    bundle = _bundle(_file("s-1/after-screenshot.png", shot))
    artifacts = [
        {"path": "./s-1/after-screenshot.png", "sha256": "0" * 64, "size": len(shot)},
        {"path": "s-1//gone.png", "sha256": _sha(b""), "size": 0},
    ]

    returned = _collect(root, _storage(_result(artifacts=artifacts), bundle))

    expected = [
        {"path": "s-1/after-screenshot.png", "reason": "sha256"},
        {"path": "s-1/gone.png", "reason": "missing"},
    ]
    assert returned is not None and returned["mismatches"] == expected
    assert json.loads((_lane_dir(root) / "manifest.json").read_text())["mismatches"] == expected


def test_log_lines_are_scrubbed(root: Path) -> None:
    bundle = _bundle(_file("logs/app.log", f"server ready\n{SIGNED_LOG_LINE}\n".encode()))

    _collect(root, _storage(_result(), bundle))

    stored = (_lane_dir(root) / "logs" / "app.log").read_text()
    placeholder = scrub_detail("https://bucket.example/x")
    assert placeholder != "https://bucket.example/x"
    assert "abc123" not in stored
    assert "bucket.example" not in stored
    assert stored.splitlines() == ["server ready", f"GET {placeholder} failed"]


def _har_entry() -> dict[str, object]:
    return {
        "request": {
            "method": "GET",
            "url": "/api/cart",
            "headers": [{"name": "Authorization", "value": "Bearer s3cret-request"}],
        },
        "requestHeaders": {"Cookie": "session=s3cret-cookie"},
        "response": {"status": 200, "headers": [{"name": "Content-Type", "value": "text/html"}]},
    }


@pytest.mark.parametrize(
    "shape",
    [
        pytest.param(lambda e: [e], id="list"),
        pytest.param(lambda e: {"entries": [e]}, id="entries"),
        pytest.param(lambda e: e, id="dict"),
        pytest.param(lambda e: {"log": {"pages": [], "entries": [e]}}, id="nested"),
    ],
)
def test_network_json_loses_request_headers_and_keeps_response(root: Path, shape) -> None:
    bundle = _bundle(_file("trace/network.json", json.dumps(shape(_har_entry())).encode()))

    _collect(root, _storage(_result(), bundle))

    text = (_lane_dir(root) / "trace" / "network.json").read_text()
    assert "s3cret" not in text
    assert "requestHeaders" not in text
    assert shape({"request": {"method": "GET", "url": "/api/cart"}, "response": _har_entry()["response"]}) == (
        json.loads(text)
    )


def test_unparseable_network_json_is_removed_and_recorded(root: Path) -> None:
    bundle = _bundle(_file("network.json", b'{"request": {"headers": "Bearer s3cret"'))

    returned = _collect(root, _storage(_result(), bundle))

    assert not (_lane_dir(root) / "network.json").exists()
    expected = [{"path": "network.json", "reason": "invalid network.json"}]
    assert returned is not None and returned["mismatches"] == expected
    assert json.loads((_lane_dir(root) / "manifest.json").read_text())["mismatches"] == expected


def test_fetched_result_wins_over_bundle_copy(root: Path) -> None:
    bundle = _bundle(_file(RESULT_NAME, b'{"status": "forged"}'), _file("manifest.json", b"{}"))

    _collect(root, _storage(_result(), bundle))

    assert json.loads((_lane_dir(root) / RESULT_NAME).read_text())["status"] == "pass"
    assert json.loads((_lane_dir(root) / "manifest.json").read_text())["run_id"] == RUN


@pytest.mark.parametrize(
    "overrides",
    [{"repo": "shop"}, {"repo": "acme/shop/x"}, {"repo": "../shop"}, {"ticket": ".."}, {"root": Path("rel")}],
    ids=["no-owner", "extra-part", "dotdot-owner", "dotdot-ticket", "relative-root"],
)
def test_bad_arguments_raise_value_error(root: Path, overrides: dict) -> None:
    with pytest.raises(ValueError):
        _collect(root, _storage(_result(), _bundle()), **overrides)


SIGNATURE = "LEAKED_SIGNATURE"
CAPABILITY = "https://bucket.example/object?X-Amz-Signature=" + SIGNATURE
OVERLONG = "X-Amz-Signature=" + SIGNATURE + "S" * 300


def _sparse_map_member() -> tuple[tarfile.TarInfo, bytes]:
    info, data = _file("artifact.bin", b"x")
    info.pax_headers = {"GNU.sparse.map": CAPABILITY}
    return info, data


@pytest.mark.parametrize(
    "result,members",
    [
        pytest.param(_result(), [_sparse_map_member()], id="tar-parser-error"),
        pytest.param(_result(), [_file(OVERLONG, b"x")], id="overlong-member-name"),
        pytest.param(
            _result(),
            [_file("X-Amz-Signature=" + SIGNATURE, b"one"), _file("X-Amz-Signature=" + SIGNATURE, b"two")],
            id="colliding-member-context",
        ),
        pytest.param(
            _result(artifacts=[{"path": OVERLONG, "sha256": "0", "size": 1}]),
            [_file("ok.txt", b"fine")],
            id="overlong-artifact-path",
        ),
    ],
)
def test_untrusted_failure_text_never_reaches_the_refusal(root: Path, result: dict, members: list) -> None:
    with pytest.raises(EvidenceRefused) as refused:
        _collect(root, _storage(result, _bundle(*members)))

    error = refused.value
    assert SIGNATURE not in str(error)
    assert SIGNATURE not in "".join(traceback.format_exception(error))
    assert error.__context__ is None and error.__cause__ is None
    _assert_nothing_stored(root)


@pytest.mark.parametrize(
    ("initial", "expected_prefix"),
    [
        pytest.param("", "", id="empty"),
        pytest.param("DOM checked\n", "DOM checked\n", id="newline-text"),
        pytest.param('DOM checked\n{"rows": 3}', "DOM checked\n<body omitted>\n", id="unterminated-json"),
    ],
)
@pytest.mark.parametrize(
    ("events", "expect", "succeeded", "counts"),
    [
        pytest.param([], False, True, (0, 0, 0), id="clean"),
        pytest.param([{"kind": "response", "method": "POST", "url": "http://127.0.0.1:8787/api/act",
                       "status": 409}], True, True, (1, 0, 0), id="expected"),
        pytest.param([{"kind": "pageerror", "text": "LEAKME-7f3 allowed 99"}],
                     False, False, (0, 1, 0), id="unexpected"),
        pytest.param([], True, False, (0, 0, 1), id="missing"),
    ],
)
def test_browser_check_summary_survives_collection(
    root: Path,
    tmp_path: Path,
    initial: str,
    expected_prefix: str,
    events: list[dict],
    expect: bool,
    succeeded: bool,
    counts: tuple[int, ...],
) -> None:
    skill = (ROOT / "skills/factory/verify-factory/SKILL.md").read_text()
    command, = (block for block in re.findall(r"```bash\n(.*?)```", skill, re.S) if "browser_errors.py" in block)
    if expect:
        command = command.replace("--read-only", "--expect POST /api/act 409")
    (tmp_path / "browser-events.json").write_text(json.dumps(events))
    output = tmp_path / PASS_OUTPUT
    output.write_text(initial)
    run = subprocess.run(
        ["bash", "-ec", command], cwd=ROOT, capture_output=True, text=True,
        env={**os.environ, "EVIDENCE": str(tmp_path), "QA_LANE_PORT": "8787"},
    )
    assert run.returncode == (0 if succeeded else 1), run.stderr

    path = f"qa-1/{PASS_OUTPUT}"
    _collect(root, _storage(_result(), _bundle(_file(path, output.read_bytes()))))
    retained = (_lane_dir(root) / path).read_text()
    assert "LEAKME" not in retained
    match = re.fullmatch(
        re.escape(expected_prefix)
        + r"browser check (succeeded|failed): allowed ([0-9]+), unexpected ([0-9]+), missing ([0-9]+)\n",
        retained,
    )
    assert match, retained
    assert (match[1] == "succeeded") == succeeded
    assert tuple(map(int, match.groups()[1:])) == counts


HOME_TOKEN_TEXT = b"saw /home/alice/proj/out.txt and ghp_ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789ab ok\n"


@pytest.mark.parametrize("name", ["logs/app.log", f"qa-1/{PASS_OUTPUT}"])
def test_pass_output_is_scrubbed_like_a_log(root: Path, name: str) -> None:
    _collect(root, _storage(_result(), _bundle(_file(name, HOME_TOKEN_TEXT))))

    stored = (_lane_dir(root) / name).read_text()
    assert "alice" not in stored and "ghp_" not in stored
    assert stored.splitlines() == ["saw <home> and <secret> ok"]


@pytest.mark.parametrize(("raw", "expected"), [(b"ok \xff\xfe\n", "ok <body omitted>\n"), (b"", "")])
def test_pass_output_with_bad_utf8_or_no_bytes_is_stored(root: Path, raw: bytes, expected: str) -> None:
    returned = _collect(root, _storage(_result(), _bundle(_file(f"qa-1/{PASS_OUTPUT}", raw))))

    assert returned is not None
    assert (_lane_dir(root) / "qa-1" / PASS_OUTPUT).read_text() == expected


MAX_PYTEST_SUMMARY = (
    "100000 passed, 100000 failed, 100000 skipped, 100000 errors, 100000 xfailed, "
    "100000 xpassed, 100000 warnings, 2 deselected in 0s"
)


@pytest.mark.parametrize(
    "summary,status",
    [
        ("2 passed, 1 failed", "pass"),
        ("2 passed in 3.47s", "fail"),
        ("1 failed, 2 passed, 3 skipped, 1 error, 2 warnings in 0.05s", "pass"),
        ("0 passed, 2 errors, 1 xfailed, 3 xpassed, 1 warning, 4 deselected in 1.5s", "pass"),
        ("100000 passed in 86400.00s", "pass"),
        (MAX_PYTEST_SUMMARY, "pass"),
    ],
)
@pytest.mark.parametrize("ending", [b"\n", b"\r\n", b""], ids=["lf", "crlf", "eof"])
def test_pytest_summary_preserves_counts_without_changing_status(
    root: Path, summary: str, status: str, ending: bytes
) -> None:
    path = f"qa-1/{PASS_OUTPUT}"
    upload = summary.encode() + ending
    result = _result(status=status)
    returned = _collect(root, _storage(result, _bundle(_file(path, upload))))

    assert returned == {**result, "mismatches": []}
    assert (_lane_dir(root) / path).read_bytes() == summary.encode() + b"\n"


def test_pytest_summary_rejects_incomplete_or_ambiguous_lines(root: Path) -> None:
    invalid = [
        "1 passed, 2 passed", "2 passed, 1 error, 2 errors", "2 passed, 1 warning, 2 warnings",
        "2 passed, 2 error", "2 passed, 1 errors", "2 passed, 0 warning", "2 passed, 1 warnings",
        "02 passed", "-2 passed", "2.0 passed", "２ passed", "2\tpassed", " 2 passed", "2 passed ",
        "2 passed,1 failed", "2 passed, ", "2 passed, 1 custom", "2 passed, 1 failed (extra)",
        "2 passed in 3.475s", "2 passed in 01.2s", "2 passed in 1s in 2s", "2 passed in 3.47s (0:00:03)",
        "2 warnings in 0.10s", "2 deselected", "100001 passed, 1 failed", "4111111111111111 passed",
        "2 passed in 86401.00s", "2 passed in 86400.01s",
        MAX_PYTEST_SUMMARY.replace("2 deselected", "20 deselected"),
        "tests/test_a.py: 2 passed, 1 failed", "==== 2 passed, 1 failed ====", "2 passed, 1 failed exit=1",
        "2 passed, 1 failed /home/alice/file", "2 passed " + CAPABILITY, "2 passed\x00",
        "2 passed token=ghp_ABCDEFGHIJK", "2 passed, 1 failedAPI_KEY=private", "password=private 2 passed",
    ]
    raw = ("\n".join(invalid) + "\n").encode() + b"2 passed, 1 failed\xff\n"
    path = f"qa-1/{PASS_OUTPUT}"
    _collect(root, _storage(_result(), _bundle(_file(path, raw))))

    expected = [scrub_detail(line) for line in raw.decode(errors="replace").splitlines()]
    assert (_lane_dir(root) / path).read_text().splitlines() == expected


def test_pytest_summary_only_on_complete_pass_output_lines(root: Path) -> None:
    path = f"qa-1/{PASS_OUTPUT}"
    raw = (
        b"token=private\r2 passed, 1 failed\n"
        b"2 passed, 1 failed\rsecret=private\n"
        b"/Users/alice/out.txt 2 passed\r\n"
        b"2 passed, 1 failed\r\n"
        b"API_KEY=private\n"
        + SIGNED_LOG_LINE.encode() + b"\n" + HOME_TOKEN_TEXT
    )
    bundle = _bundle(_file(path, raw), _file("logs/app.log", raw))
    _collect(root, _storage(_result(), bundle))

    fallback = (
        b"<credential omitted>\n2 <credential omitted>\n"
        b"2 <credential omitted>\n<credential omitted>\n"
        b"<home> 2 <credential omitted>\n"
    )
    tail = b"<credential omitted>\nGET <url> failed\nsaw <home> and <secret> ok\n"
    lane = _lane_dir(root)
    assert (lane / "logs/app.log").read_bytes() == fallback + b"2 <credential omitted>\n" + tail
    assert (lane / path).read_bytes() == fallback + b"2 passed, 1 failed\n" + tail


SCRUBBED_COPY_WITH_CHECK = b"Choose a password visible\nCheck 1 form label: matched\n"
KEPT_CHECK = b"Choose a <credential omitted>\nCheck 1 form label: matched\n"


@pytest.mark.parametrize(
    "upload,expected",
    [
        (HOME_TOKEN_TEXT, b"saw <home> and <secret> ok\n"),
        (b"2 passed, 1 failed\n", b"2 passed, 1 failed\n"),
        (b"2 passed, 1 failed\r\n", b"2 passed, 1 failed\n"),
        (b"2 passed, 1 failed", b"2 passed, 1 failed\n"),
        (b"secret=private\n2 passed, 1 failed\n", b"<credential omitted>\n2 passed, 1 failed\n"),
        (SCRUBBED_COPY_WITH_CHECK, KEPT_CHECK),
    ],
)
def test_scrubbed_pass_output_is_not_a_mismatch(root: Path, upload: bytes, expected: bytes) -> None:
    path = f"qa-1/{PASS_OUTPUT}"
    artifacts = [{"path": path, "sha256": _sha(upload), "size": len(upload)}]

    returned = _collect(root, _storage(_result(artifacts=artifacts), _bundle(_file(path, upload))))

    assert returned is not None and returned["mismatches"] == []
    lane = _lane_dir(root)
    assert json.loads((lane / RESULT_NAME).read_bytes())["artifacts"] == artifacts
    manifest = json.loads((lane / "manifest.json").read_bytes())
    assert manifest["mismatches"] == []
    stored = (lane / path).read_bytes()
    assert stored == expected
    entry = next(f for f in manifest["files"] if f["path"] == path)
    assert (entry["sha256"], entry["size"]) == (_sha(stored), len(stored))
    if upload != expected:
        assert entry["sha256"] != artifacts[0]["sha256"]


@pytest.mark.parametrize(
    "upload,expected",
    [(b"2 passed, 1 failed\r\n", b"2 passed, 1 failed\n"), (SCRUBBED_COPY_WITH_CHECK, KEPT_CHECK)],
    ids=["pytest-summary", "check-line"],
)
@pytest.mark.parametrize("wrong_fields", [("size",), ("sha256",), ("size", "sha256")])
def test_tampered_pass_output_checked_before_scrubbing(
    root: Path, wrong_fields: tuple[str, ...], upload: bytes, expected: bytes
) -> None:
    path = f"qa-1/{PASS_OUTPUT}"
    artifact = {
        "path": path,
        "size": len(expected if "size" in wrong_fields else upload),
        "sha256": _sha(expected if "sha256" in wrong_fields else upload),
    }
    returned = _collect(root, _storage(_result(artifacts=[artifact]), _bundle(_file(path, upload))))

    mismatches = [{"path": path, "reason": field} for field in wrong_fields]
    assert isinstance(returned, dict) and returned["mismatches"] == mismatches
    lane = _lane_dir(root)
    manifest = json.loads((lane / "manifest.json").read_bytes())
    assert manifest["mismatches"] == mismatches
    stored = (lane / path).read_bytes()
    assert stored == expected
    assert {"path": path, "sha256": _sha(stored), "size": len(stored)} in manifest["files"]


def test_other_scenario_files_are_stored_byte_identical(root: Path) -> None:
    png = b"\x89PNG\r\n\x1a\n" + HOME_TOKEN_TEXT
    bundle = _bundle(
        _file(f"qa-1/{PASS_OUTPUT}", HOME_TOKEN_TEXT),
        _file("qa-1/notes.txt", HOME_TOKEN_TEXT),
        _file("qa-1/after-screenshot.png", png),
    )

    _collect(root, _storage(_result(), bundle))

    scenario = _lane_dir(root) / "qa-1"
    assert (scenario / "notes.txt").read_bytes() == HOME_TOKEN_TEXT
    assert (scenario / "after-screenshot.png").read_bytes() == png
    assert (scenario / PASS_OUTPUT).read_bytes() != HOME_TOKEN_TEXT


EXPLORATION_MEDIA = (
    "exploration/after-screenshot.png",
    "exploration/probe.webm",
    "exploration/nested/deep/shot.png",
)
MEDIA_CASES = {"empty": (), "exploration-only": EXPLORATION_MEDIA}


def _lane_with(run_folder: Path, *paths: str, ids: tuple[str, ...] = ("s-1",)) -> Path:
    lane = run_folder / "lane-1"
    lane.mkdir(parents=True)
    scenarios = [{"id": sid, "result": "needs-human"} for sid in ids]
    (lane / RESULT_NAME).write_text(json.dumps(_result(scenarios=scenarios)))
    for rel in paths:
        (lane / rel).parent.mkdir(parents=True, exist_ok=True)
        (lane / rel).write_bytes(b"media")
    return run_folder


@pytest.mark.parametrize("case", sorted(MEDIA_CASES))
def test_exploration_media_is_not_visual_evidence(tmp_path: Path, case: str) -> None:
    run_folder = _lane_with(tmp_path / "run", *MEDIA_CASES[case])

    assert qa_evidence.visual_evidence_files(run_folder) == ()
    assert qa_evidence.has_visual_evidence(run_folder) is False


@pytest.mark.usefixtures("every_wake_reaches_grok")
@pytest.mark.parametrize("case", ["empty", "exploration-only", "exploration+required"])
def test_exploration_media_alone_ships_like_an_empty_lane(tmp_path: Path, case: str) -> None:
    from lib.hold import VISUAL_QA_REASON
    from tests.qa_support import HEAD_A, approve_evidence_check, qa_report
    from tests.test_visual_qa_hold import EVIDENCED, _record_primary_evidence, _setup_approved, _wakes

    run = _setup_approved(tmp_path, hold=None)
    required = ("s-1/after-screenshot.png",) if case == "exploration+required" else ()
    folder = _lane_with(tmp_path / "ev", *MEDIA_CASES.get(case, EXPLORATION_MEDIA), *required)
    run_id = _record_primary_evidence(run, HEAD_A, folder)
    run.post("q1", qa_report(HEAD_A, "PASS", body=EVIDENCED))
    run.poll(4)
    approve_evidence_check(run)
    run.poll(2)

    [(visual,)] = run.rows("SELECT visual FROM qa_runs WHERE run_id = ?", run_id)
    if required:
        assert visual == 1
        assert run.actions.merges == []
        assert run.rows("SELECT workflow_state FROM ticket_state") == [("awaiting-ok",)]
        assert run.rows("SELECT reasons FROM ship_holds") == [(VISUAL_QA_REASON,)]
        assert [wake["reasons"] for wake in _wakes(run)] == [[VISUAL_QA_REASON]]
    else:
        assert visual == 0
        assert run.actions.merges == [(True, HEAD_A)]
        assert run.rows("SELECT workflow_state FROM ticket_state") == [("merged",)]
        assert run.rows("SELECT reasons FROM ship_holds") == []
        assert _wakes(run) == []


def test_advisory_record_keeps_its_media_out_of_required_proof(root: Path, tmp_path: Path) -> None:
    from lib import qa_exploration
    from tests.test_qa_exploration import EXPLORE, _offer, _record

    offered = _offer(tmp_path / "offer", EXPLORE)
    assert isinstance(offered, qa_exploration.Offer)
    probe = offered.charters[0].probes[0].id
    media = ["exploration/after-screenshot.png", "exploration/probe.webm"]
    record = _record(
        run_id=RUN, commit="c0ffee",
        observations=[
            {"probe": probe, "steps": ["Open"], "observed": "ok", "counterevidence": None, "artifacts": media}
        ],
    )
    bundle = _bundle(
        _file(qa_exploration.RECORD, json.dumps(record).encode()),
        *(_file(path, b"media") for path in media),
        _file("s-1/after-screenshot.png", b"shot"),
    )
    scenarios = [{"id": "s-1", "result": "needs-human"}]
    assert _collect(root, _storage(_result(scenarios=scenarios), bundle)) is not None
    lane = _lane_dir(root)

    stored = [entry["path"] for entry in json.loads((lane / "manifest.json").read_text())["files"]]
    assert stored == [
        "exploration/after-screenshot.png",
        "exploration/exploration.json",
        "exploration/probe.webm",
        RESULT_NAME,
        "s-1/after-screenshot.png",
    ]
    assert qa_evidence.visual_evidence_files(lane.parent) == ("lane-1/s-1/after-screenshot.png",)
    read = qa_exploration.read(lane, offered, run_id=RUN, lane=1, commit="c0ffee")
    assert isinstance(read, qa_exploration.Exploration)
    assert [obs.artifacts for obs in read.observations] == [tuple(media)]


@pytest.mark.parametrize(
    ("ids", "paths", "required"),
    [
        (("s-1", "exploration"), ("exploration/after-screenshot.png", "exploration/probe.webm"),
         ("lane-1/exploration/after-screenshot.png", "lane-1/exploration/probe.webm")),
        (("s-1",), ("s-1/exploration/clip.webm", "exploration/probe.webm"), ("lane-1/s-1/exploration/clip.webm",)),
    ],
    ids=["scenario-named-exploration", "nested-scenario-folder"],
)
def test_scenario_named_exploration_stays_required(
    tmp_path: Path, ids: tuple[str, ...], paths: tuple[str, ...], required: tuple[str, ...]
) -> None:
    run_folder = _lane_with(tmp_path / "run", *paths, ids=ids)

    stored = sorted(p.relative_to(run_folder).as_posix() for p in run_folder.rglob("*") if p.is_file())
    assert stored == sorted([f"lane-1/{path}" for path in paths] + ["lane-1/result.json"])
    assert qa_evidence.visual_evidence_files(run_folder) == required


def test_duplicate_scenario_ids_keep_exploration_required(tmp_path: Path) -> None:
    run_folder = _lane_with(tmp_path / "run", "exploration/probe.webm", ids=("s-1", "s-1"))

    assert qa_evidence.visual_evidence_files(run_folder) == ("lane-1/exploration/probe.webm",)


CHECK_LINES = (
    "Check 1 form label: matched\n"
    "Check 2 field bound: matched, true\n"
    "Check 3 price absent: failed, count 1\n"
    "Check 4 overflow hidden: not observed\n"
)


def test_browser_check_lines_survive_intake_next_to_scrubbed_copy(root: Path) -> None:
    path = f"qa-1/{PASS_OUTPUT}"
    upload = (
        "Choose a password visible\n"
        "Is this your address?\n"
        "password field value=hunter2\n"
        + CHECK_LINES
        + "Check 5 passcode hint: matched\n"
    ).encode()

    _collect(root, _storage(_result(), _bundle(_file(path, upload))))

    retained = (_lane_dir(root) / path).read_text()
    assert retained == (
        "Choose a <credential omitted>\n"
        "Is this your address <body omitted>\n"
        "<credential omitted>\n"
        + CHECK_LINES
        + "Check 5 <credential omitted>\n"
    )
    for leaked in ("hunter2", "password", "?", "Choose", "visible"):
        assert leaked not in "".join(line for line in retained.splitlines(True) if line.startswith("Check"))
    for leaked in ("hunter2", "password", "?"):
        assert leaked not in retained
    for line in CHECK_LINES.splitlines():
        assert scrub_detail(line) == line


def test_check_lines_do_not_override_verdict_or_artifacts(root: Path) -> None:
    path = f"qa-1/{PASS_OUTPUT}"
    negatives = (
        "Check 3 price absent: failed, count 1\n"
        "saw price 1 on form\n"
        "2 passed, 1 failed\n"
        "browser check failed: allowed 0, unexpected 1, missing 0\n"
    )
    upload = ("Check 1 form label: matched\n" + negatives).encode()
    screenshot = "qa-1/after-screenshot.png"
    result = _result(
        scenarios=[{"id": "qa-1", "result": "verified"}],
        artifacts=[
            {"path": path, "sha256": _sha(upload), "size": len(upload)},
            {"path": screenshot, "sha256": _sha(b"png"), "size": 3},
        ],
    )

    returned = _collect(root, _storage(result, _bundle(_file(path, upload))))

    assert returned == {**result, "mismatches": [{"path": screenshot, "reason": "missing"}]}
    lane = _lane_dir(root)
    assert (lane / path).read_text() == "Check 1 form label: matched\n" + negatives
    stored = json.loads((lane / RESULT_NAME).read_bytes())
    assert (stored["status"], stored["scenarios"]) == ("pass", [{"id": "qa-1", "result": "verified"}])
    manifest = json.loads((lane / "manifest.json").read_bytes())
    assert manifest["mismatches"] == [{"path": screenshot, "reason": "missing"}]
