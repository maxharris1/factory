import hashlib
import json
import subprocess
import sys
from pathlib import Path

import pytest

from lib.qa_evidence import lane_dir
from lib.qa_lane_audit import assess

HEAD = "a" * 40
IDENTITY = dict(repo="acme/study", worker="b" * 40, runner="claude-cloud",
                account="private-alias", environment="test-stack")


def lane(root, i):
    return lane_dir(root, "acme/study", "2", f"run-{i}", 1)


def export(root, i):
    info = dict(commit=HEAD, run_id=f"run-{i}", lane=1)
    folder = lane(root, i)
    (folder / "s-1").mkdir(parents=True)
    result = dict(**info, status="PASS", kind="head", method="verify-shop",
                  scenarios=[dict(id="s-1", result="verified", artifacts=[
                      dict(path="s-1/after-screenshot.png", size=6, sha256=hashlib.sha256(b"sample").hexdigest()),
                      dict(path="s-1/pass-test-output.txt", size=42, sha256="d" * 64)])])
    files = []
    for rel, data in [("result.json", json.dumps(result).encode()), ("s-1/after-screenshot.png", b"sample"),
                      ("s-1/pass-test-output.txt", b"scrubbed check")]:
        (folder / rel).write_bytes(data)
        files.append(dict(path=rel, size=len(data), sha256=hashlib.sha256(data).hexdigest()))
    (folder / "manifest.json").write_text(json.dumps(dict(**info, files=files, mismatches=[])))
    return dict(**IDENTITY, head=HEAD, run_id=f"run-{i}", ticket="2", lane=1, method="verify-shop",
                scenarios=["s-1"], report="PASS", scope="full", source="dispatched", account_confirmed=True,
                started=10*i, ended=10*i+15, node="v24.13.0", playwright_chromium=True, private_docker=True,
                shared_host_socket=False, production_access=False, supabase_reset_readback=True, cleanup=True,
                browser_assertion=True, cold_start=True, cross_read_denied=True, sandbox=f"box-{i}",
                workspace=f"tree-{i}", ports=f"net-{i}", database=f"db-{i}")


@pytest.fixture
def receipt(tmp_path):
    return dict(target=dict(**IDENTITY, run_id="run-1", ticket="2", head=HEAD),
                runs=[export(tmp_path, 1), export(tmp_path, 2)])


def test_separate_isolated_lanes(tmp_path, receipt):
    assert assess(tmp_path, receipt) == dict(status="CORROBORATED", retained_passes=2, overlap_proven=True, remedies=[])


def test_a_single_pass_is_preserved(tmp_path, receipt):
    receipt["runs"].pop()
    report = assess(tmp_path, receipt)
    assert report["status"] == "BLOCKED" and report["retained_passes"] == 1
    assert not report["overlap_proven"]


@pytest.mark.parametrize("key,value", [
    ("account", "wrong"), ("environment", "other"), ("account_confirmed", False), ("runner", "different"),
    ("worker", "d" * 40), ("head", "e" * 40), ("source", "manual"), ("scenarios", ["s-2"]),
    ("node", "22.1.2"), ("shared_host_socket", True), ("private_docker", 1), ("production_access", None),
    ("cleanup", False), ("cross_read_denied", False), ("playwright_chromium", False),
    ("browser_assertion", False), ("supabase_reset_readback", False), ("sandbox", "box-1"),
    ("database", "db-1"), ("started", 26), ("report", "FAIL"), ("scope", "smoke"),
])
def test_bad_observation_blocks(tmp_path, receipt, key, value):
    receipt["runs"][1][key] = value
    assert assess(tmp_path, receipt)["status"] == "BLOCKED"


def test_repeated_receipt_not_counted(tmp_path, receipt):
    receipt["runs"][1] = receipt["runs"][0]
    result = assess(tmp_path, receipt)
    assert result["retained_passes"] == 1
    assert "duplicate dispatch" in result["remedies"]


@pytest.mark.parametrize("kind", ["bytes", "removed", "symlink", "wrong-lane", "intake", "escape"])
def test_retained_integrity(tmp_path, receipt, kind):
    folder = lane(tmp_path, 1)
    shot = folder / "s-1/after-screenshot.png"
    if kind == "bytes":
        shot.write_bytes(b"change")
    elif kind == "removed":
        shot.unlink()
    elif kind == "symlink":
        copy = tmp_path / "copy"
        shot.rename(copy)
        shot.symlink_to(copy)
    else:
        path = folder / "manifest.json"
        data = json.loads(path.read_text())
        if kind == "wrong-lane":
            data["lane"] = True
        elif kind == "intake":
            data["mismatches"] = [{"path": "s-1/after-screenshot.png"}]
        else:
            data["files"][0]["path"] = "../result.json"
        path.write_text(json.dumps(data))
    result = assess(tmp_path, receipt)
    assert result["status"] == "BLOCKED" and result["retained_passes"] == 0


def test_cli_no_identifiers_or_raw_errors(tmp_path, receipt):
    script = Path(__file__).resolve().parents[1] / "scripts/qa_lane_audit.py"
    for content, expected in [(json.dumps(receipt), 0), ("private-alias", 2), (json.dumps({}), 2)]:
        proc = subprocess.run([sys.executable, str(script), "--evidence-root", str(tmp_path)],
                              input=content, capture_output=True, text=True)
        assert proc.returncode == expected and not proc.stderr
        assert "private-alias" not in proc.stdout and "acme" not in proc.stdout
        assert json.loads(proc.stdout)["status"] == ("BLOCKED" if expected else "CORROBORATED")


def test_unattributed_run_preserves_physical_evidence_finding(tmp_path, receipt):
    del receipt["runs"][0]["account"]
    report = assess(tmp_path, receipt)
    assert report["status"] == "BLOCKED"
    assert report["retained_passes"] == 2
    assert "verify actual account against target" in report["remedies"]
    assert not report["overlap_proven"]

@pytest.mark.parametrize("defect", ["empty", "missing-output", "duplicate", "digest", "size", "wrong-path"])
def test_scenario_receipt_must_match_screenshot(tmp_path, receipt, defect):
    folder = lane(tmp_path, 1)
    result = folder / "result.json"
    data = json.loads(result.read_text())
    artifacts = data["scenarios"][0]["artifacts"]
    if defect == "empty":
        artifacts.clear()
    elif defect == "missing-output":
        artifacts.pop()
    elif defect == "duplicate":
        artifacts.append(artifacts[1])
    elif defect == "digest":
        artifacts[0]["sha256"] = "0" * 64
    elif defect == "size":
        artifacts[0]["size"] += 1
    else:
        artifacts[0]["path"] = "s-2/after-screenshot.png"
    result.write_text(json.dumps(data))
    manifest = folder / "manifest.json"
    doc = json.loads(manifest.read_text())
    doc["files"][0].update(size=result.stat().st_size, sha256=hashlib.sha256(result.read_bytes()).hexdigest())
    manifest.write_text(json.dumps(doc))
    report = assess(tmp_path, receipt)
    assert report["status"] == "BLOCKED" and report["retained_passes"] == 0
