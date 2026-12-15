from pathlib import Path

from tests.dashboard_test_support import needs_node
from tests.test_dashboard_qa_run import DETAIL, HARNESS, QA_SESSION, RUN_ID, _qa_cell, _detail_reads
from tests.test_dashboard_qa_run_actions import _click
from tests.test_dashboard_story import _patched
from tests.test_dashboard_ticket_view import QA_RUN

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
