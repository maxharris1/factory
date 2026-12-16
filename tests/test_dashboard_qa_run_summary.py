from pathlib import Path

import pytest

from tests.dashboard_test_support import needs_node
from tests.test_dashboard_qa_run import DETAIL, GRADED, HARNESS, QA_SESSION, RUN_ID, _qa_cell, _detail_reads
from tests.test_dashboard_qa_run_actions import _click
from tests.test_dashboard_story import _patched
from tests.test_dashboard_ticket_view import HASH, QA_RUN

SNAPSHOT = {**QA_RUN, "result": "FAIL", "passed": 1, "scenarios": DETAIL["scenarios"]}
PATH = f"/api/qa/runs/{RUN_ID}"
PAGE = f"/qa/runs/{RUN_ID}"
SUMMARY = _patched(HARNESS, [
    ("        proof: ids['qa-proof']", "        markup: host.html(), proof: ids['qa-proof']"),
])


@needs_node
def test_summary_shows_snapshot_verdicts_and_up_to_twelve_linked_screenshots(tmp_path: Path) -> None:
    media = [{"kind": "video", "lane": 1, "path_parts": ["qa-1/movie.webm"]}]
    media.extend({"kind": "image", "lane": 2, "scenario": "qa-2", "path_parts": ["qa-2/shot%", f"20{i}.png"]}
                 for i in range(13))
    run = {**SNAPSHOT, "media": media, "evidence": "present"}
    (strip,) = _qa_cell(tmp_path, {"/api/session": {"status": 404}}, qa=[run], harness=SUMMARY)
    assert "1 of 2 verified" in strip["view"] and "1 scenario failed." in strip["view"]
    assert sorted(strip["rows"]) == [["qa-1", "verified"], ["qa-2", "failed"]]
    assert strip["selected"] is None and strip["proof"] is None
    shots = [f"{PAGE}/lane-2/qa-2/shot%20{i}.png" for i in range(12)]
    assert strip["pages"] == [*shots, PAGE]
    assert strip["markup"].count("<img ") == 12
    assert all(f'src="{url}"' in strip["markup"] for url in shots)
    assert "Open the evidence page" in strip["view"]
    assert strip["view"].endswith("Summary only. This copy of the dashboard does not serve the full detail.")
    assert not _detail_reads(strip)


@needs_node
def test_signed_out_shows_snapshot_header_and_sign_in_instead_of_summary(tmp_path: Path) -> None:
    session = {"status": 200, "body": {"signed_in": False, "qa_detail": True}}
    (strip,) = _qa_cell(tmp_path, {"/api/session": session}, qa=[SNAPSHOT], harness=SUMMARY)
    assert "1 of 2 verified" in strip["view"] and "1 scenario failed." in strip["view"]
    assert "Sign in to read this run's detail." in strip["view"]
    assert "Sign in with GitHub" in strip["view"] and "qa-act" in strip["markup"]
    assert "Summary only." not in strip["view"] and not strip["rows"]
    assert not _detail_reads(strip)


@needs_node
def test_500_keeps_header_and_styled_retry_fetches_detail_again(tmp_path: Path) -> None:
    replies = [{"status": 500, "body": {}}, {"status": 200, "body": DETAIL}]
    failed, retried = _qa_cell(tmp_path, {"/api/session": QA_SESSION, PATH: replies}, qa=[SNAPSHOT],
                               then=(_click("Try again"),))
    assert "1 of 2 verified" in failed["view"] and "Could not load this run's detail." in failed["view"]
    assert _detail_reads(failed) == [PATH]
    assert _detail_reads(retried) == [PATH, PATH]
    assert "Try again" not in retried["view"] and retried["selected"] == "qa-2"


DEFER_SUMMARY = _patched(SUMMARY, [
    ("    return Promise.resolve({ok: answer.status >= 200 && answer.status < 300, status: answer.status,"
     " json: () => Promise.resolve(answer.body)});\n",
     "    const res = {ok: answer.status >= 200 && answer.status < 300, status: answer.status,"
     " json: () => Promise.resolve(answer.body)};\n"
     "    if (answer.defer) return new Promise(r => (global.deferred = global.deferred || []).push(() => r(res)));\n"
     "    return Promise.resolve(res);\n"),
    ("    } else if (kind === 'record') {",
     "    } else if (kind === 'release') {\n"
     "      (global.deferred || []).splice(0).forEach(fn => fn());\n"
     "      await new Promise(resolve => realSetTimeout(resolve, 20));\n"
     "    } else if (kind === 'record') {"),
])


@needs_node
@pytest.mark.parametrize(("overrides", "expected_note"), [
    ({"evidence": "none", "state": "reported"}, "No evidence files were saved for this run."),
    ({"evidence": "pruned", "state": "reported"}, "Evidence files for this run were pruned."),
    ({"evidence": "pending", "state": "reported"}, "Evidence files are still pending for this run."),
    ({"evidence": "none", "state": "running"}, "Evidence files are still pending for this run."),
    ({"evidence": "none", "state": "queued"}, "Evidence files are still pending for this run."),
    ({"evidence": None, "state": "reported"}, "Evidence availability is not reported in this snapshot."),
    ({"evidence": "mystery", "state": "reported"}, "Evidence availability is not reported in this snapshot."),
    ({"state": "reported"}, "Evidence availability is not reported in this snapshot."),
], ids=["none", "pruned", "pending-field", "running-none", "queued-none", "unknown-null", "unknown-value", "unknown-omitted"])
def test_non_present_evidence_states_omit_archive_links_and_explain_state(
        tmp_path: Path, overrides: dict, expected_note: str) -> None:
    base = {k: v for k, v in SNAPSHOT.items() if k != "evidence"}
    run = {**base, "media": [{"kind": "image", "lane": 1, "scenario": "qa-2",
                              "path_parts": ["qa-2/after-screenshot.png"]}], **overrides}
    (strip,) = _qa_cell(tmp_path, {"/api/session": {"status": 404}}, qa=[run], harness=SUMMARY)
    assert "FAIL" in strip["view"] and "1 of 2 verified" in strip["view"]
    assert expected_note in strip["view"]
    assert "Open the evidence page" not in strip["view"]
    assert not strip["pages"]
    assert "<img " not in strip["markup"]
    assert not _detail_reads(strip)


@needs_node
def test_authorized_detail_preserves_proof_links_for_present_files(tmp_path: Path) -> None:
    file_url = f"{PAGE}/lane-1/qa-2/pass-test-output.txt"
    shot_url = f"{PAGE}/lane-1/qa-2/after-screenshot.png"
    detail = {
        **GRADED,
        "scenarios": [
            {**GRADED["scenarios"][0]},
            {**GRADED["scenarios"][1], "asked_lane_no": 1, "files": [
                {"lane_no": 1, "path": "qa-2/after-screenshot.png", "kind": "image", "exists": True,
                 "size": 1024, "url": shot_url},
                {"lane_no": 1, "path": "qa-2/pass-test-output.txt", "kind": "output", "exists": True,
                 "size": 512, "url": file_url},
            ]},
        ],
    }
    run = {**SNAPSHOT, "evidence": "present"}
    (strip,) = _qa_cell(
        tmp_path,
        {"/api/session": QA_SESSION, PATH: {"status": 200, "body": detail}, file_url: "passed ok"},
        qa=[run], harness=SUMMARY,
    )
    assert strip["proof"] is not None
    assert shot_url in strip["pages"] and file_url in strip["pages"]
    assert "Pass-test output" in strip["view"]


@needs_node
def test_session_503_and_retry_defer_private_media_until_authorized(tmp_path: Path) -> None:
    shot_url = f"{PAGE}/lane-1/qa-2/after-screenshot.png"
    run = {**SNAPSHOT, "evidence": "present", "media": [
        {"kind": "image", "lane": 1, "scenario": "qa-2", "path_parts": ["qa-2/after-screenshot.png"]},
    ]}
    detail = {
        **GRADED,
        "scenarios": [
            {**GRADED["scenarios"][0]},
            {**GRADED["scenarios"][1], "asked_lane_no": 1, "files": [
                {"lane_no": 1, "path": "qa-2/after-screenshot.png", "kind": "image", "exists": True,
                 "size": 1024, "url": shot_url},
            ]},
        ],
    }
    api = {
        "/api/session": [
            {"status": 503, "body": {"error": "unavailable"}},
            {"status": 503, "body": {"error": "unavailable"}},
            QA_SESSION,
        ],
        PATH: {"status": 200, "body": detail},
    }
    first_503, second_503, recovered = _qa_cell(
        tmp_path, api, qa=[run], harness=SUMMARY,
        then=(_click("Try again"), _click("Try again")),
    )
    for strip in (first_503, second_503):
        assert "<img " not in strip["markup"]
        assert not strip["pages"]
        assert not _detail_reads(strip)
        assert "FAIL" in strip["view"] and "1 of 2 verified" in strip["view"]
        assert sorted(strip["rows"]) == [["qa-1", "verified"], ["qa-2", "failed"]]
        assert "Could not check your dashboard session right now." in strip["view"]
        assert "Evidence files are held until your dashboard session is verified." in strip["view"]
        assert "Summary only." not in strip["view"] and "Limited mode." not in strip["view"]
    assert recovered["sessionAsks"] == 3
    assert _detail_reads(recovered) == [PATH]
    assert recovered["proof"] is not None
    assert f'src="{shot_url}"' in recovered["markup"]
    assert shot_url in recovered["pages"]


@needs_node
@pytest.mark.parametrize(("signed_in", "expect_media"), [
    (False, False),
    (True, True),
], ids=["signed-out-limited", "signed-in-limited"])
def test_limited_mode_gates_private_media_on_sign_in(
        tmp_path: Path, signed_in: bool, expect_media: bool) -> None:
    shot_url = f"{PAGE}/lane-1/qa-2/after-screenshot.png"
    run = {**SNAPSHOT, "evidence": "present", "media": [
        {"kind": "image", "lane": 1, "scenario": "qa-2", "path_parts": ["qa-2/after-screenshot.png"]},
    ]}
    body = {"signed_in": signed_in, "qa_detail": False}
    if signed_in:
        body.update({"login": "max", "csrf": "x"})
    (strip,) = _qa_cell(tmp_path, {"/api/session": {"status": 200, "body": body}}, qa=[run], harness=SUMMARY)
    assert sorted(strip["rows"]) == [["qa-1", "verified"], ["qa-2", "failed"]]
    assert "Limited mode." in strip["view"]
    assert not _detail_reads(strip)
    if expect_media:
        assert f'src="{shot_url}"' in strip["markup"]
        assert strip["pages"] == [shot_url, PAGE]
    else:
        assert "<img " not in strip["markup"]
        assert not strip["pages"]
        assert "Sign in to view evidence files for this run." in strip["view"]


@needs_node
@pytest.mark.parametrize("stale_reply", [
    {"status": 200, "body": GRADED, "defer": True},
    {"status": 404, "body": {}, "defer": True},
], ids=["late-200", "late-404"])
def test_out_of_order_run_switch_prevents_stale_detail_from_overwriting_active_run(
        tmp_path: Path, stale_reply: dict) -> None:
    other_id = "fedcba98765432100123456789abcdef"
    other_run = {**SNAPSHOT, "run": [other_id[:16], other_id[16:]], "result": "PASS", "passed": 1, "total": 1,
                 "scenarios": [{"id": "qa-9", "result": "verified"}]}
    other_detail = {"run_id": other_id, "state": "reported", "verdict": "PASS", "lanes": [],
                    "scenarios": [{"id": "qa-9", "criterion": "ac-9", "pass_test": "Run B scenario",
                                   "result": "verified"}]}
    other_hash = f"{HASH}&qa={other_id}"
    loading_a, on_b, after_release = _qa_cell(
        tmp_path,
        {
            "/api/session": QA_SESSION,
            PATH: stale_reply,
            f"/api/qa/runs/{other_id}": {"status": 200, "body": other_detail},
        },
        qa=[SNAPSHOT, other_run],
        tail=f"&qa={RUN_ID}",
        same_hash=False,
        harness=DEFER_SUMMARY,
        then=(["hashchange", other_hash], ["release", {}]),
    )
    assert loading_a["hash"] == f"{HASH}&qa={RUN_ID}"
    for strip in (on_b, after_release):
        assert strip["hash"] == other_hash
        assert "PASS" in strip["view"] and "Run B scenario" in strip["view"]
        assert strip["selected"] == "qa-9"
        assert "This run's detail was not found." not in strip["view"]
        assert "On the last page, Next is disabled" not in strip["view"]
