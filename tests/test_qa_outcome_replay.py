import hashlib
import json
import struct
import zlib
from dataclasses import asdict, replace
from urllib.request import Request, urlopen

import pytest

from lib import eval_qa_attribution as calibration, qa_fixture_db
from lib.design_contract import Rect, bind, blob_version, resolve
from lib.evidence import CriteriaEvidence, Criterion
from lib.evidence.receipt import EvidenceReceipt, read_record, to_record, verify
from lib.intent_snapshot import freeze
from lib.qa_attribution import Check, LaneChecks, LaneProof, attribute_failure, attribute_run_failure
from lib.qa_audit import AskedScenario, LaneEvidence, RunIdentity, audit
from lib.qa_runners.local_docker import write_lane_evidence
from lib.qa_storage import lane_prefix
from lib.qa_visual_evidence import VisualClaim, compare_visual
from tests.test_design_contract import scratch_board
from tests.test_local_qa_capabilities import (
    APP_SCRIPT, SEEDED_BODY, SUBMITTED_BODY, _api_get_notes, _boot_lane, _head_sha,
)

SAVE = AskedScenario("save", "save/after-screenshot.png", "save/pass-test-output.txt")
INTENT = freeze(CriteriaEvidence(
    "notes", None, "issue", None, "", (Criterion("ac-1", "Save the full note and keep Add in view"),), None, ("ac-1",),
))
REQUIREMENT = INTENT.requirements[0]
ADD = Rect(346, 20, 44, 44)
WIDTH, HEIGHT = 390, 844


@pytest.fixture(scope="module")
def replay(tmp_path_factory):
    root = tmp_path_factory.mktemp("replay")
    head = _head_sha()
    base = blob_version(APP_SCRIPT.read_bytes())
    title = f"Notes replay at {head} with control app {base}"
    print(title)
    (root / "index.md").write_text(f"# {title}\n\n")
    return root, RunIdentity("fixture/notes", "save", head, base, head)


def _record(root, run, expected, actual, observed, *keys):
    links = []
    for key in keys:
        assert (root / key).is_file()
        links.append(f"[{key}]({key})")
    summary = f"{run.run_id} expected={expected} actual={actual} {observed}"
    with (root / "index.md").open("a") as index:
        print(f"- {summary}", *links, file=index)
    print(summary)


def _submit(lane, truncate):
    assert _api_get_notes(lane.url) == (200, [{"id": 1, "body": SEEDED_BODY}])
    if truncate:
        with qa_fixture_db.open_readwrite(lane.handle, env=lane.env) as db:
            db.execute("""CREATE TRIGGER truncate_body AFTER INSERT ON notes BEGIN
                UPDATE notes SET body = substr(NEW.body, 1, 6) WHERE id = NEW.id;
            END""")
    request = Request(
        lane.url + "api/notes", json.dumps({"body": SUBMITTED_BODY}).encode(), {"Content-Type": "application/json"},
    )
    with urlopen(request, timeout=5) as response:
        echo = json.load(response)
        assert response.status == 201 and echo == {"id": 2, "body": SUBMITTED_BODY}
    [row] = qa_fixture_db.rows(lane.handle, "notes", where={"id": echo["id"]}, env=lane.env)
    return row["body"]


def _phone_png(box):
    def chunk(kind, body):
        return struct.pack(">I", len(body)) + kind + body + struct.pack(">I", zlib.crc32(kind + body))

    header = struct.pack(">IIBBBBB", WIDTH, HEIGHT, 8, 0, 0, 0, 0)
    blank = b"\xff" * WIDTH
    button = (blank[:box.x] + b"\x30" * box.width + blank[box.x + box.width:])[:WIDTH]
    rows = [blank] * HEIGHT
    rows[box.y:box.y + box.height] = [button] * box.height
    pixels = b"".join(b"\x00" + row for row in rows)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + chunk(b"IDAT", zlib.compress(pixels)) + chunk(b"IEND", b"")


def _visual(folder, prefix, commit, box):
    still = _phone_png(ADD)
    revision = blob_version(still)
    board = scratch_board(folder, "Notes", revision=revision, surface=asdict(Rect(0, 0, WIDTH, HEIGHT)))
    (folder / "Notes.png").write_bytes(still)
    target = bind([resolve({"boards": [board]}, folder)], "Notes", "default")
    report = {"expected": [], "observed": [], "viewport": {"width": WIDTH, "height": HEIGHT}, "geometry": asdict(box)}
    after = _phone_png(box)
    screenshot = EvidenceReceipt(
        issue_key=INTENT.issue_key, intent_revision=INTENT.revision, requirement_id=REQUIREMENT.id,
        tested_head=commit, claim=REQUIREMENT.outcome, observation=f"Add at x={box.x} width={box.width}",
        environment="notes replay", kind="screenshot", object_key=prefix + SAVE.after,
        sha256=hashlib.sha256(after).hexdigest(), expires_at=None,
    )
    comparison = compare_visual(
        target, claim=VisualClaim("Notes", "default", revision, REQUIREMENT.id, ADD),
        report=report, screenshot=screenshot, artifacts={"Notes.png": still, screenshot.object_key: after},
        snapshot=INTENT, head=commit, now=0,
    )
    assert comparison.receipt is not None, comparison.reason
    return comparison, after, still


def _lane(root, run, number, *, truncate=False, box=ADD):
    commit = run.head if number == 1 else run.base_commit
    prefix = lane_prefix(run.repo, run.run_id, number)
    folder = root / prefix
    with _boot_lane(root, number, run.run_id) as lane:
        saved = _submit(lane, truncate)
        comparison, after, still = _visual(lane.handle.root, prefix, commit, box)

    overflow = comparison.receipt.overflow_px
    observation = f"201 {SUBMITTED_BODY}, stored {saved}, {comparison.status}, overflow {overflow}"
    failed = saved != SUBMITTED_BODY or comparison.status == "beyond-tolerance"
    files = {SAVE.pass_output: observation.encode(), SAVE.after: after}
    artifacts = [
        {"path": path, "sha256": hashlib.sha256(data).hexdigest(), "size": len(data)}
        for path, data in files.items()
    ]
    result = {
        "commit": commit, "base_commit": run.base_commit, "kind": "head" if number == 1 else "base-check",
        "method": "notes-replay", "status": "ISSUES" if failed else "PASS",
        "scenarios": [{
            "id": SAVE.id, "criterion": REQUIREMENT.ac, "observed": observation, "artifacts": artifacts,
            "result": "failed" if failed else "verified", "cause": "product" if failed else None,
        }],
    }
    output = replace(
        comparison.receipt.screenshot, kind="test-result", object_key=prefix + SAVE.pass_output,
        observation=observation, sha256=hashlib.sha256(files[SAVE.pass_output]).hexdigest(),
    )
    files["receipt.json"] = json.dumps(to_record(output)).encode()
    files["comparison.json"] = json.dumps(asdict(comparison)).encode()
    files["Notes.png"] = still
    result_path, _ = write_lane_evidence(folder, run_id=run.run_id, lane_no=number, result=result, files=files)
    evidence = LaneEvidence(
        number, commit, "notes-replay", json.loads(result_path.read_bytes()),
        json.loads((folder / "manifest.json").read_bytes()),
    )
    receipt = read_record(json.loads((folder / "receipt.json").read_bytes()))
    return LaneProof(evidence, Check(True, "GET 200"), Check(True, SEEDED_BODY), "notes-v1", receipt)


@pytest.mark.parametrize(("case", "expected", "saved", "overflow"), [
    ("pass", "verified", SUBMITTED_BODY, {}),
    ("truncated", "product-defect", "parity", {}),
    ("overflow", "product-defect", SUBMITTED_BODY, {"right": 2}),
])
def test_note_replay(replay, case, expected, saved, overflow):
    root, identity = replay
    run = replace(identity, run_id=case)
    head = _lane(root, run, 1, truncate=case == "truncated", box=replace(ADD, x=348) if case == "overflow" else ADD)
    base = _lane(root, run, 2)
    evidence = head.evidence
    status = "beyond-tolerance" if overflow else "within-tolerance"
    assert head.receipt.observation == f"201 {SUBMITTED_BODY}, stored {saved}, {status}, overflow {overflow}"
    assert base.evidence.result["status"] == "PASS"
    audited = audit([evidence], [SAVE], start_commit=run.head, current_head=run.current_head)
    assert audited == "clean"

    def fetch(key):
        return (root / key).read_bytes()

    if evidence.result["status"] == "PASS":
        prediction = verify(head.receipt, snapshot=INTENT, head=run.head, fetch=fetch, now=0).status
        assert prediction == "verified"
        verdict = "PASS"
    else:
        prediction = attribute_run_failure(SAVE, head, base, run=run, snapshot=INTENT, now=0, fetch=fetch)
        assert not prediction.inconclusive
        verdict = "FAIL"
    actual = calibration.ClassifiedRun(run, "replay", verdict, {SAVE.id: prediction}, audited)
    ruling = calibration.OperatorRuling(
        run, "fixture-author", "PASS" if expected == "verified" else "FAIL", {SAVE.id: expected},
    )
    score = calibration.build([actual], [ruling])
    assert score.confusion == {(expected, expected): 1}
    assert score.false_passes.numerator == score.false_failures.numerator == 0
    cause = prediction if isinstance(prediction, str) else prediction.cause
    prefix = lane_prefix(run.repo, run.run_id, 1)
    _record(
        root, run, expected, cause, head.receipt.observation, head.receipt.object_key, prefix + "receipt.json",
        prefix + "Notes.png", prefix + SAVE.after, prefix + "comparison.json", base.receipt.object_key,
    )


def test_setup_outage(replay):
    root, identity = replay
    run = replace(identity, run_id="outage")
    boot = root / "offline.py"
    boot.write_text('raise SystemExit("fixture service offline")')
    with pytest.raises(RuntimeError, match="fixture service offline") as exc:
        with _boot_lane(root, 1, run.run_id, app_script=boot):
            pytest.fail("unexpected boot")
    diagnosis = attribute_failure(LaneChecks(boot=Check(False, str(exc.value).strip())))
    assert diagnosis.inconclusive and (diagnosis.cause, diagnosis.role) == ("setup-failure", "lane-operator")
    key = lane_prefix(run.repo, run.run_id, 1) + "boot.txt"
    path = root / key
    path.parent.mkdir(parents=True)
    path.write_text(f"{run.head} {diagnosis.observation}")
    assert "fixture service offline" in path.read_text()
    _record(root, run, "setup-failure", diagnosis.cause, diagnosis.observation, key)


@pytest.mark.parametrize("truncate", [False, True], ids=["reported-pass", "reported-failure"])
def test_absent_evidence(replay, truncate):
    root, identity = replay
    run = replace(identity, run_id="absent-failure" if truncate else "absent-pass")
    head = _lane(root, run, 1, truncate=truncate)
    assert head.evidence.result["status"] == ("ISSUES" if truncate else "PASS")
    base = _lane(root, run, 2)
    optional = lane_prefix(run.repo, run.run_id, 1) + "exploration/probe.txt"
    for store in ({}, {optional: b"Add visible"}):
        assert verify(head.receipt, snapshot=INTENT, head=run.head, fetch=store.get, now=0).status == "absent"
        diagnosis = attribute_run_failure(SAVE, head, base, run=run, snapshot=INTENT, now=0, fetch=store.get)
        assert diagnosis.inconclusive and diagnosis.cause == "unknown"
        assert diagnosis.observation == "head receipt absent"
    _record(root, run, "unknown", diagnosis.cause, diagnosis.observation)


def test_moved_head_cannot_inherit_a_diagnosis(replay):
    root, identity = replay
    run = replace(identity, run_id="moved")
    head = _lane(root, run, 1, truncate=True)
    base = _lane(root, run, 2)
    moved = replace(run, current_head=blob_version(b"new build"))
    diagnosis = attribute_run_failure(
        SAVE, head, base, run=moved, snapshot=INTENT, now=0, fetch=lambda key: (root / key).read_bytes(),
    )
    assert diagnosis.inconclusive and diagnosis.cause == "unknown"
    assert "current head" in diagnosis.observation
    _record(root, run, "unknown", diagnosis.cause, diagnosis.observation, head.receipt.object_key)
