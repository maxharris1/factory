from __future__ import annotations

import re
import urllib.parse
from pathlib import Path

from lib.dashboard import RECORDS
from tests.dashboard_test_support import RECORD, SHIPPED, needs_node
from tests.test_dashboard_story import _fixture, _query, _run, _text

IDLE = RECORD["idle"]
SHA = ["5d498649a2a4ce14", "8f602319678d99b6", "92ecf41a"]
GUIDANCE = {
    "ref": {"repo": "maxharris1/cleffy", "sha": SHA, "path": "factory.md", "line": 70},
    "kind": "guidance", "reason": "trusted-fallback", "snippet": "PRs target main.",
    "links": [], "more_links": 0, "status": "current", "superseded_by": None,
    "provenance": {"kind": "guidance", "repo": "maxharris1/cleffy", "sha": SHA, "path": "factory.md", "line": 70},
    "correct": {"via": "pull-request", "repo": "maxharris1/cleffy", "path": "factory.md", "line": 70},
}
CLAIM = {
    "ref": {"kind": "claim", "id_hash": "0123456789abcdef"},
    "kind": "claim", "reason": "retrieved", "snippet": "Deploys run from the main branch only.",
    "links": [], "more_links": 0, "status": "historical",
    "superseded_by": {"kind": "claim", "id_hash": "fedcba9876543210"},
    "provenance": {
        "kind": "claim", "claim_key": "deploy.branch", "scope": "project", "authority": "owner",
        "source": {"kind": "ticket", "ref": {"repo": "maxharris1/cleffy", "path": "/issues/12"},
                   "recorded_at": "2026-12-01T10:00:00Z"},
        "revision": {"version": 2, "git_sha": None, "ref": None}, "evidence": [], "more_evidence": 0,
    },
    "correct": None,
}
UNKNOWN = {**CLAIM, "ref": {"kind": "claim", "id_hash": "aaaabbbbccccdddd"}, "status": "unknown",
           "superseded_by": None, "provenance": None, "snippet": "A fact whose claim row is gone."}


def _job(job: str, action: str, state: str = "available", reason: str | None = None, facts: list | None = None,
         **counts: object) -> dict:
    return {"job": job, "action": action, "state": state, "reason": reason, "fallback": counts.get("fallback"),
            "omitted": counts.get("omitted", 0), "withheld": counts.get("withheld", 0),
            "foreign": counts.get("foreign", 0), "more": counts.get("more", 0), "facts": facts or []}


def _seeded(tmp_path: Path) -> dict:
    snapshot = _fixture(tmp_path)
    snapshot[RECORDS][SHIPPED]["knowledge"] = {"jobs": [
        _job("b2905df4", "build", facts=[GUIDANCE, CLAIM, UNKNOWN], fallback="no-index", foreign=1, withheld=2),
        _job("1a2b3c4d", "review", state="unavailable", reason="unreadable"),
        _job("9f8e7d6c", "plan", state="none"),
    ], "more": 3}
    snapshot[RECORDS][IDLE]["knowledge"] = {"jobs": [
        _job("77aa88bb", "fix", facts=[{**GUIDANCE, "snippet": "Idle ticket guidance."}]),
    ], "more": 0}
    return snapshot


def _context(markup: str, shown: bool = True) -> str:
    band = markup.split('<section class="tk-view"', 1)[0]
    found = re.search(r'<section class="jd-panel st-context" data-sec="context"( hidden)?>(.*?)</section>', band, re.S)
    assert found, "the ticket band holds a Project context panel"
    assert (found.group(1) is None) == shown
    return found.group(2)


def _toggle(markup: str) -> str:
    found = re.search(r'<button class="tb-fact tb-toggle" data-band="context"[^>]*>(.*?)</button>', markup, re.S)
    assert found, "the band line has a project context toggle"
    return _text(found.group(1))


def _jobs(panel: str) -> list[str]:
    return re.findall(r'<details class="st-ctx"[^>]*>(.*?)</details>', panel, re.S)


def _facts(job: str) -> list[dict[str, str]]:
    return [dict(zip(("snippet", *re.findall(r"<dt>(.*?)</dt>", li)), (_text(re.search(r"<p[^>]*>(.*?)</p>", li).group(1)),
                 *(_text(dd) for dd in re.findall(r"<dd>(.*?)</dd>", li)))))
            for li in re.findall(r"<li>(.*?)</li>", job, re.S)]


EXPAND = ["click", {"attr": {"data-band": "context"}}]
OPEN_BUILD = ["open", {"attr": {"data-key": "st-ctx:" + SHIPPED + ":b2905df4"}}]


@needs_node
def test_a_shipped_ticket_job_shows_each_supplied_fact_with_its_source_reason_and_status(tmp_path: Path) -> None:
    out = _run(tmp_path, _seeded(tmp_path), _query(SHIPPED), [EXPAND, OPEN_BUILD])
    markup = out["html"]["storyview"]
    assert _toggle(markup) == "project context3 jobs · 3 older not shown"
    panel = _context(markup)
    assert "3 jobs · 3 older not shown" in _text(panel)
    build_markup, review, plan = _jobs(panel)
    build = _text(build_markup)
    assert build.startswith("build job b2905df4") and "3 facts" in build
    assert _facts(build_markup) == [
        {"snippet": "PRs target main.", "source": "maxharris1/cleffy@5d498649a2a4:factory.md#L70",
         "reason": "trusted fallback", "status": "current"},
        {"snippet": "Deploys run from the main branch only.",
         "source": "ticket maxharris1/cleffy/issues/12, recorded 2026-12-01T10:00:00Z · owner project claim deploy.branch",
         "reason": "retrieved for this task", "status": "historical, superseded by claim fedcba9876543210"},
        {"snippet": "A fact whose claim row is gone.", "source": "unavailable for claim aaaabbbbccccdddd",
         "reason": "retrieved for this task", "status": "unknown"},
    ]
    assert "Retrieval fell back to trusted sources: no-index." in build
    assert "2 withheld · 1 from another project left out." in build
    review, plan = _text(review), _text(plan)
    assert review.startswith("review job 1a2b3c4d") and "This job's project context could not be read." in review
    assert plan.startswith("plan job 9f8e7d6c") and "No project context was supplied to this job." in plan
    assert "Idle ticket guidance." not in panel


@needs_node
def test_the_panel_and_its_job_disclosures_start_closed(tmp_path: Path) -> None:
    panel = _context(_run(tmp_path, _seeded(tmp_path), _query(SHIPPED))["html"]["storyview"], shown=False)
    first = re.search(r'<details class="st-ctx"([^>]*)><summary>', panel)
    assert first and " open" not in first.group(1)


@needs_node
def test_a_ticket_without_recorded_context_says_it_is_unavailable(tmp_path: Path) -> None:
    snapshot = _seeded(tmp_path)
    del snapshot[RECORDS][SHIPPED]["knowledge"]
    markup = _run(tmp_path, snapshot, _query(SHIPPED), [EXPAND])["html"]["storyview"]
    assert _toggle(markup) == "project contextunavailable"
    panel = _context(markup)
    assert "Project context is unavailable: this snapshot does not record it for this ticket." in _text(panel)
    assert "<details" not in panel


@needs_node
def test_a_ticket_with_no_jobs_says_none_recorded(tmp_path: Path) -> None:
    snapshot = _seeded(tmp_path)
    snapshot[RECORDS][SHIPPED]["knowledge"] = {"jobs": [], "more": 0}
    panel = _context(_run(tmp_path, snapshot, _query(SHIPPED), [EXPAND])["html"]["storyview"])
    assert "No job of this ticket has recorded project context." in _text(panel)


@needs_node
def test_switching_tickets_drops_the_first_ticket_s_facts(tmp_path: Path) -> None:
    opened = "#t=" + urllib.parse.quote(SHIPPED, safe="")
    switch = ["hashchange", "#t=" + urllib.parse.quote(IDLE, safe="")]
    out = _run(tmp_path, _seeded(tmp_path), opened, [EXPAND, OPEN_BUILD, switch, EXPAND])
    markup = out["html"]["storyview"]
    assert f'data-ticket="{IDLE}"' in markup
    assert _toggle(markup) == "project context1 job"
    panel = _context(markup)
    assert "Idle ticket guidance." in _text(panel)
    for gone in ("b2905df4", "PRs target main.", "deploy.branch", "1a2b3c4d"):
        assert gone not in panel
