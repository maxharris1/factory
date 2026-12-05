from __future__ import annotations

import json
import re
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from urllib.parse import urlsplit

import pytest

from lib import job_detail
from lib.brief import render_brief
from lib.factory_md import parse_factory_context
from lib.update_check import HeadDiff
from tests.qa_support import HEAD_A, HEAD_B, Harness, qa_config, qa_report, ready, scenarios, verdict
from tests.regenerate_brief_snapshots import BOX_FACTORY_ROOT, with_qa
from tests.test_qa_cloud import EVIDENCE_ORIGIN, Lab, _ready_thread
from tests.test_qa_scope_table import SRC, FakeDiff

pytestmark = pytest.mark.usefixtures("every_wake_reaches_grok")

EVIDENCE = "https://example.test/run/7"
REPORT_BODY = f"Evidence: {EVIDENCE}\n| qa-1 | ac-1 | Passed | {EVIDENCE} |\n"


def _review_evidence(run: Harness) -> list[dict]:
    with run.queue.connect() as connection:
        reviews = connection.execute(
            "SELECT id, detail FROM jobs WHERE action = 'review' ORDER BY rowid"
        ).fetchall()
        return [
            json.loads(job_detail.load_row(connection, row["id"], row["detail"]))["evidence"]
            for row in reviews
        ]


def _report_url(comment_id: str) -> str:
    return f"https://github.com/maxharris1/factory/pull/812#issuecomment-{comment_id}"


def _first_review(run: Harness, head: str = HEAD_A) -> None:
    run.post("r1", ready(head, body=scenarios("qa-1")), head=head)
    run.poll()


def _revise_and_ready(run: Harness, verdict_id: str, ready_id: str, head: str, round_: str) -> None:
    prior = f"{int(round_[0]) - 1}/3"
    run.finish("codex", verdict_id)
    run.post(verdict_id, verdict(run.thread.head, "REVISE", prior))
    run.poll()
    run.finish("claude", ready_id)
    run.post(ready_id, ready(head, round_, body=scenarios("qa-1")), head=head)
    run.poll()


def test_a_review_queued_after_the_lane_reports_carries_the_report(tmp_path: Path) -> None:
    run = Harness(tmp_path, qa_config(gate="block"))
    _first_review(run)
    run.post("q1", qa_report(HEAD_A, "PASS", body=REPORT_BODY))
    run.finish("qa", "q1")
    _revise_and_ready(run, "v1", "r2", HEAD_A, "2/3")

    first, second = _review_evidence(run)
    assert "qa" not in first
    assert second["qa"] == {
        "report_id": "q1",
        "result": "PASS",
        "report_url": _report_url("q1"),
        "evidence_url": EVIDENCE,
        "tested_head": HEAD_A,
    }


def test_a_shootout_report_alone_is_not_review_evidence(tmp_path: Path) -> None:
    run = Harness(tmp_path, qa_config(gate="block", shootout=True))
    _first_review(run)
    run.post("s1", qa_report(HEAD_A, "PASS", arm="shootout", runner="cursor-cloud", body=REPORT_BODY))
    [(shootout_job,)] = run.rows("SELECT job_id FROM qa_runs WHERE arm = 'shootout'")
    for job in (run.queue.claim("qa"), run.queue.claim("qa")):
        run.queue.finish(job.id, owner="qa", handoff_comment_id="s1" if job.id == shootout_job else None)
    run.poll()
    assert run.rows("SELECT arm, state, result FROM qa_runs ORDER BY rowid") == [
        ("primary", "cancelled", None),
        ("shootout", "reported", "PASS"),
    ]
    _revise_and_ready(run, "v1", "r2", HEAD_A, "2/3")

    assert [("qa" in evidence) for evidence in _review_evidence(run)] == [False, False]


def test_a_report_at_another_head_is_not_review_evidence(tmp_path: Path) -> None:
    run = Harness(tmp_path, qa_config(gate="block"))
    _first_review(run)
    run.post("q1", qa_report(HEAD_A, "PASS", body=REPORT_BODY))
    run.finish("qa", "q1")
    _revise_and_ready(run, "v1", "r2", HEAD_B, "2/3")

    assert [("qa" in evidence) for evidence in _review_evidence(run)] == [False, False]


def test_a_carried_pass_resolves_to_the_source_report_and_its_tested_head(tmp_path: Path) -> None:
    diff = FakeDiff({(None, HEAD_A): HeadDiff("p1", SRC), (HEAD_A, HEAD_B): HeadDiff("p1", SRC)})
    run = Harness(tmp_path, replace(qa_config(paths=("src/",)), gate="block"), qa_diff=diff)
    _first_review(run)
    run.post("100", qa_report(HEAD_A, "PASS", body=REPORT_BODY))
    run.finish("qa", "100")
    _revise_and_ready(run, "v1", "r2", HEAD_B, "2/3")
    run_a = run.rows("SELECT run_id FROM qa_runs WHERE head = ?", HEAD_A)[0][0]
    assert run.rows("SELECT comment_id, result, reason FROM qa_runs WHERE head = ?", HEAD_B) == [
        (None, "PASS", f"carried:{run_a}")
    ]
    _revise_and_ready(run, "v2", "r3", HEAD_B, "3/3")

    *earlier, last = _review_evidence(run)
    assert [("qa" in evidence) for evidence in earlier] == [False, False]
    assert last["qa"] == {
        "report_id": "100",
        "result": "PASS",
        "report_url": _report_url("100"),
        "evidence_url": EVIDENCE,
        "tested_head": HEAD_A,
    }
    section = _qa_section(_review_brief(run))
    assert "for this head" not in section
    assert f"No QA lane ran at this head. Report 100 tested head `{HEAD_A}` and reported `PASS`." in section
    assert "carried that result to this head without a new run" in section


def _review_brief(run: Harness) -> str:
    job = run.queue.claim("codex")
    assert job is not None and job.request.action == "review"
    context, findings = parse_factory_context(with_qa("report"))
    assert context is not None, findings
    return render_brief(job, bot="codex-bot", context=context, factory_root=BOX_FACTORY_ROOT)


def _qa_section(text: str) -> str:
    return text.split("## QA evidence\n", 1)[1].split("\n## ", 1)[0]


def _lab_report(lab: Lab, posted: Callable[[str], str] = str) -> str:
    run_id = _ready_thread(lab)
    lab.tick(6)
    lab.run.post("101", posted(lab.only_comment()))
    lab.run.poll()
    assert lab.run.rows("SELECT state, result, comment_id FROM qa_runs") == [("reported", "PASS", "101")]
    _revise_and_ready(lab.run, "201", "202", HEAD_A, "2/3")
    return run_id


def test_a_worker_report_links_its_evidence_at_an_absolute_url_the_review_carries(tmp_path: Path) -> None:
    lab = Lab(tmp_path, lanes=1, gate="block")
    run_id = _lab_report(lab)
    link = f"{EVIDENCE_ORIGIN}/qa/runs/{run_id}"
    assert f"\nEvidence: {link}\n" in lab.only_comment()

    qa = _review_evidence(lab.run)[-1]["qa"]
    assert urlsplit(qa["evidence_url"] or "").hostname == "dash.test"
    assert (qa["evidence_url"], qa["tested_head"]) == (link, HEAD_A)
    section = _qa_section(_review_brief(lab.run))
    assert "reported `PASS` for this head in report 101" in section
    assert f"- Report: {_report_url('101')}\n- Evidence: {link}\n" in section


def test_a_report_without_an_evidence_line_links_the_runs_kept_evidence_at_the_configured_origin(
    tmp_path: Path,
) -> None:
    lab = Lab(tmp_path, lanes=1, gate="block")
    run_id = _lab_report(lab, lambda body: re.sub(r"(?m)^Evidence: .*\n", "", body))
    assert "Evidence:" not in next(comment.body for comment in lab.run.thread.comments if comment.id == "101")

    qa = _review_evidence(lab.run)[-1]["qa"]
    assert qa["evidence_url"] == f"{EVIDENCE_ORIGIN}/qa/runs/{run_id}"
    assert f"- Evidence: {EVIDENCE_ORIGIN}/qa/runs/{run_id}\n" in _qa_section(_review_brief(lab.run))


def test_a_host_whose_overlay_predates_evidence_url_still_reports_and_says_the_origin_is_unset(
    tmp_path: Path,
) -> None:
    lab = Lab(tmp_path, lanes=1, gate="block")
    lab.evidence = {repo: replace(storage, evidence_url=None) for repo, storage in lab.evidence.items()}
    lab.run.dispatcher.wake_routes = {
        repo: replace(project, qa_storage=lab.evidence[repo]) for repo, project in lab.run.dispatcher.wake_routes.items()
    }
    lab.worker = lab.new_worker()
    run_id = _lab_report(lab)
    assert "Evidence:" not in lab.only_comment()

    qa = _review_evidence(lab.run)[-1]["qa"]
    assert (qa["evidence_url"], qa["unlinked_run"]) == (None, run_id)
    section = _qa_section(_review_brief(lab.run))
    assert "- Evidence: the factory keeps this run's evidence, but `qa_storage.evidence_url` is unset" in section
    assert "serves none" not in section


def test_a_review_names_no_qa_verify_skill_path_when_review_verify_is_none(tmp_path: Path) -> None:
    run = Harness(tmp_path, replace(qa_config(gate="report"), verify="verify-cleffy"))
    base = run.thread.base
    run.thread.base = replace(base, factory=replace(base.factory, verify="none", skills=("verify-cleffy", "other")))
    _first_review(run)
    md = with_qa("report").replace("  verify: verify-cleffy\n", "  verify: none\n", 1)
    md = md.replace("  gate: report\n", "  gate: report\n  verify: verify-cleffy\n", 1)
    context, findings = parse_factory_context(md)
    assert context is not None and context.config.qa.verify == "verify-cleffy", findings
    job = run.queue.claim("codex")
    assert job is not None
    text = render_brief(job, bot="codex-bot", context=context, factory_root=BOX_FACTORY_ROOT)
    assert "- repo skills: `.claude/skills/other/SKILL.md`" in text
    assert ".claude/skills/verify-cleffy/SKILL.md" not in text


def test_a_stored_review_detail_naming_the_qa_verify_skill_renders_without_it(tmp_path: Path) -> None:
    run = Harness(tmp_path, replace(qa_config(gate="report"), verify="verify-cleffy"))
    _first_review(run)
    job = run.queue.claim("codex")
    assert job is not None
    detail = json.loads(job.request.detail)
    detail.update(
        verify_skill="none",
        repo_skill_paths=[".claude/skills/verify-cleffy/SKILL.md", ".claude/skills/other/SKILL.md"],
    )
    job = replace(job, request=replace(job.request, detail=json.dumps(detail)))
    md = with_qa("report").replace("  verify: verify-cleffy\n", "  verify: none\n", 1)
    md = md.replace("  gate: report\n", "  gate: report\n  verify: verify-cleffy\n", 1)
    context, findings = parse_factory_context(md)
    assert context is not None and context.config.qa.verify == "verify-cleffy", findings
    text = render_brief(job, bot="codex-bot", context=context, factory_root=BOX_FACTORY_ROOT)
    assert "- repo skills: `.claude/skills/other/SKILL.md`\n" in text
    assert ".claude/skills/verify-cleffy/SKILL.md" not in text


def _review_with_verify_skills(tmp_path: Path, drop: tuple[str, ...]) -> str:
    run = Harness(tmp_path, replace(qa_config(gate="report"), verify="verify-cleffy"))
    base = run.thread.base
    run.thread.base = replace(base, factory=replace(base.factory, verify="none", skills=("verify-cleffy", "other")))
    _first_review(run)
    job = run.queue.claim("codex")
    assert job is not None and job.request.action == "review"
    detail = json.loads(job.request.detail)
    detail["repo_skill_paths"] = [".claude/skills/verify-cleffy/SKILL.md", ".claude/skills/other/SKILL.md"]
    for key in drop:
        detail.pop(key, None)
    job = replace(job, request=replace(job.request, detail=json.dumps(detail)))
    return render_brief(job, bot="codex-bot", context=None, factory_root=BOX_FACTORY_ROOT)


def test_a_review_whose_factory_md_read_fails_still_drops_the_recorded_qa_verify_skill(tmp_path: Path) -> None:
    text = _review_with_verify_skills(tmp_path, ())

    assert "- repo skills: `.claude/skills/other/SKILL.md`\n" in text
    assert ".claude/skills/verify-cleffy/SKILL.md" not in text


def test_a_stored_review_detail_with_no_record_of_its_verify_skills_names_no_repo_skill_without_factory_md(
    tmp_path: Path,
) -> None:
    text = _review_with_verify_skills(tmp_path, ("verify_skills",))

    assert ".claude/skills/verify-cleffy/SKILL.md" not in text
    assert "- repo skills:" not in text
