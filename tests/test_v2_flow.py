import sys
from datetime import datetime, timedelta, timezone

from scripts import v2_flow, v2_rollout
from scripts.v2_flow import ROUTING, report

CUTOFF = datetime(2026, 12, 14, 12, tzinfo=timezone.utc)
START = CUTOFF - timedelta(hours=1)
OLD = (CUTOFF - timedelta(days=2)).isoformat()
TIP = "a" * 40
URL = "https://github.com/maxharris1/factory/pull/"


def at(delta: timedelta) -> str:
    return (CUTOFF + delta).isoformat()


def issue(*labels: str, body: str = "", state: str = "open") -> dict:
    return {"body": body, "state": state, "labels": [{"name": n} for n in labels], "created_at": OLD, "updated_at": OLD}


def pr(source: int, *, merged: str | None = None, created: str = OLD, updated: str = OLD, labels=()) -> dict:
    return {
        "title": f"#{source}: feat(x): y",
        "body": f"Fixes #{source}",
        "state": "closed" if merged else "open",
        "labels": [{"name": n} for n in labels],
        "created_at": created,
        "updated_at": updated,
        "pull_request": {"merged_at": merged},
    }


def closed_unmerged(source: int) -> dict:
    return dict(pr(source), state="closed")


def green(head: str = TIP) -> dict:
    return {"id": 77, "status": "completed", "conclusion": "success", "head_sha": head, "created_at": OLD, "updated_at": OLD}


def section(text: str, title: str) -> list[str]:
    block = text.split(f"### {title}")[1].split("###")[0]
    return [line for line in block.splitlines() if line]


def test_window_is_half_open_and_separates_v2_from_all_repo_merges():
    rows = {
        5153: issue("factory:v2"),
        5500: issue("factory:v2"),
        5501: pr(5153, created=at(-timedelta(hours=1))),
        5502: pr(5500, created=at(timedelta(0))),
        5503: pr(5500, merged=at(-timedelta(minutes=1)), created=at(-timedelta(hours=1, microseconds=1))),
        5504: pr(9999, merged=at(-timedelta(minutes=30))),
        5505: pr(5500, merged=at(timedelta(0))),
        5506: pr(5153, merged=at(-timedelta(hours=1, microseconds=1))),
    }
    text = report(rows, [green()], TIP, CUTOFF)
    assert text.startswith("## Factory V2 flow 2026-12-14 11:00–12:00 UTC\n")
    assert f"- Main `{TIP[:12]}`: CI success ([run](https://github.com/maxharris1/factory/actions/runs/77))." in text
    assert f"- V2 starts 1: [#5501]({URL}5501)\n" in text
    assert f"- V2 merges 1: [#5503]({URL}5503)\n" in text
    assert f"- All-repo merges 2: [#5503]({URL}5503), [#5504]({URL}5504)\n" in text


def test_reopened_issue_is_not_delivered_and_its_old_merge_is_outside_the_window():
    rows = {n: issue("factory:v2", state="closed") for n in ROUTING}
    rows |= {6000 + n: pr(n, merged=OLD) for n in ROUTING}
    rows[5318]["state"] = "open"
    rows[6500] = pr(5318, created=at(-timedelta(minutes=10)), updated=at(-timedelta(minutes=10)))
    text = report(rows, [green("b" * 40)], TIP, CUTOFF)
    assert "- V2 merges 0: none" in text
    assert f"- V2 starts 1: [#6500]({URL}6500)" in text
    assert f"- Active 1: #5318 [#6500]({URL}6500)" in text
    assert "#5318 reopened after a merged PR" in text
    assert f"no CI run on this head yet, last green `{'b' * 12}`" in text


def routing_fixture() -> dict:
    rows = {n: issue("factory:v2", "priority:p1") for n in ROUTING}
    for n in (5153, 5318, 5319, 5320):
        rows[n]["state"] = "closed"
    rows[5400] = issue("factory:v2", state="closed", body="Split from #5318 (plan x).")
    rows[5401] = issue("factory:v2", state="closed", body="Split from #5318 (plan x).")
    rows[5402] = issue("factory:v2", body="Split from #5321 (plan y).")
    for number, source in [(6153, 5153), (6400, 5400), (6401, 5401), (6319, 5319), (6320, 5320)]:
        rows[number] = pr(source, merged=OLD)
    rows[6402] = pr(5402, updated=at(-timedelta(hours=3)))
    for number in (5322, 5323, 5324):
        rows[number + 1000] = pr(number, updated=at(-timedelta(minutes=20)))
    rows[5325]["body"] = "Risk: low\nDepends on: #5321\n"
    rows[5326]["body"] = "Depends on: #5402, #5320\n"
    return rows


def test_routing_reports_each_item_once_through_splits_with_stale_holders():
    text = report(routing_fixture(), [green()], TIP, CUTOFF)
    assert section(text, "Routing work (10 items)") == [
        "- Merged 4: #5153, #5318, #5319, #5320",
        f"- Active 4: #5321 [#6402]({URL}6402), #5322 [#6322]({URL}6322), "
        f"#5323 [#6323]({URL}6323), #5324 [#6324]({URL}6324)",
        "- Dependency wait 2: #5325 on #5321, #5326 on #5402",
    ]
    assert section(text, "Stale handoffs over two hours") == [
        f"- [#6402]({URL}6402) for #5321 quiet 3h, holds #5325, #5326",
    ]
    assert "Pilot outcomes unverified for all 4 merged routing items." in text
    assert "- Unknown or incomplete 0: none" in text


def test_owner_decision_and_queued_are_distinct():
    rows = routing_fixture()
    rows[6402]["labels"] = [{"name": "orch:state/waiting-max"}]
    rows[5325]["body"] = ""
    text = report(rows, [green()], TIP, CUTOFF)
    lines = section(text, "Routing work (10 items)")
    assert "- Owner decision 1: #5321" in lines
    assert "- Queued 1: #5325" in lines
    assert "- Dependency wait 1: #5326 on #5402" in lines


def test_closed_unmerged_split_parent_and_missing_rows_are_not_delivered():
    rows = routing_fixture()
    rows[6319] = closed_unmerged(5319)
    rows[5321]["state"] = "closed"
    rows[6402] = closed_unmerged(5402)
    rows[5402]["state"] = "closed"
    del rows[5326]
    text = report(rows, [green()], TIP, CUTOFF)
    lines = section(text, "Routing work (10 items)")
    assert "- Merged 3: #5153, #5318, #5320" in lines
    assert "- Incomplete 2: #5319, #5321" in lines
    assert "- Unknown 1: #5326" in lines
    assert section(text, "Verification coverage")[1] == (
        "- Unknown or incomplete 4: #5319 closed without a merged PR, #5402 closed without a merged PR, split parent #5321 closed before its parts were delivered, "
        "#5326 not in scan"
    )


def test_green_ci_with_every_item_merged_still_leaves_pilots_unverified():
    rows = {n: issue("factory:v2", state="closed") for n in ROUTING}
    rows |= {6000 + n: pr(n, merged=OLD) for n in ROUTING}
    text = report(rows, [green()], TIP, CUTOFF)
    assert "Pilot outcomes unverified for all 10 merged routing items." in text
    assert "not that a routing pilot succeeded" in text


def test_output_is_bounded_deterministic_and_free_of_ticket_text():
    marker = "<script>$(curl evil)</script> @someone"
    rows = routing_fixture()
    rows[5321]["body"] = marker
    rows[5321]["labels"].append({"name": marker})
    rows[6402]["title"] = f"#5402: {marker}"
    for n in range(7000, 7040):
        rows[n] = dict(pr(9999, merged=at(-timedelta(minutes=5))), body=marker)
    text = report(rows, [dict(green(), conclusion=marker, status=marker)], TIP, CUTOFF)
    assert "All-repo merges 40:" in text and ", +28 more" in text
    assert "curl" not in text and "script" not in text and "@" not in text
    assert "CI unknown" in text
    shuffled = dict(reversed(list(rows.items())))
    assert report(shuffled, [dict(green(), conclusion=marker, status=marker)], TIP, CUTOFF) == text
    assert len(text.splitlines()) < 30


def test_all_repo_merges_include_prs_below_the_v2_scan_floor(monkeypatch, capsys):
    rows = routing_fixture()
    old_pr = dict(pr(1234, merged=at(-timedelta(minutes=5))), number=1234, merged_at=at(-timedelta(minutes=5)))
    edge = dict(old_pr, number=1235, merged_at=at(timedelta(0)))
    unmerged = dict(old_pr, number=1236, merged_at=None)
    stale = dict(old_pr, number=1237, merged_at=OLD, updated_at=OLD)
    pulls = [dict(p, updated_at=at(-timedelta(minutes=1))) for p in (edge, old_pr, unmerged)] + [stale]
    issues = [dict(row, number=n) for n, row in sorted(rows.items(), reverse=True)]

    def read(path: str):
        if path.startswith("issues"):
            return issues
        if path.startswith("pulls"):
            return pulls if path.endswith("&page=1") else []
        if path == "commits/main":
            return {"sha": TIP}
        return {"workflow_runs": [green()]}

    monkeypatch.setattr(v2_flow, "_read", read)
    monkeypatch.setattr(v2_rollout, "_read", read)
    monkeypatch.setattr(sys, "argv", ["v2_flow", CUTOFF.isoformat()])
    v2_flow.main()
    assert f"- All-repo merges 1: [#1234]({URL}1234)\n" in capsys.readouterr().out


def test_dependency_on_a_delivered_split_parent_is_not_a_wait():
    rows = routing_fixture()
    rows[5325]["body"] = "Depends on: #5318"
    lines = section(report(rows, [green()], TIP, CUTOFF), "Routing work (10 items)")
    assert "- Dependency wait 1: #5326 on #5402" in lines
    assert not any("#5325 on" in line for line in lines)


def test_stale_pr_holds_only_work_on_it_its_source_or_ancestors():
    rows = routing_fixture()
    rows[5403] = issue("factory:v2", body="Split from #5321 (plan y).")
    rows[6403] = pr(5403, updated=at(-timedelta(minutes=15)))
    rows[5326]["body"] = "Depends on: #5403"
    stale = section(report(rows, [green()], TIP, CUTOFF), "Stale handoffs over two hours")
    assert stale == [f"- [#6402]({URL}6402) for #5321 quiet 3h, holds #5325"]


def test_external_dependency_label_is_fixed_and_bounded():
    rows = routing_fixture()
    rows[5325]["body"] = "Depends on: team/__bold__#123"
    text = report(rows, [green()], TIP, CUTOFF)
    assert "__bold__" not in text and "team/" not in text
    assert "#5325 on an external dependency" in text
    rows[5325]["body"] = f"Depends on: team/{'x' * 60000}#123"
    assert len(report(rows, [green()], TIP, CUTOFF)) < 3000


def test_unobserved_dependency_is_flagged_as_incomplete_coverage():
    rows = routing_fixture()
    rows[5325]["body"] = "Depends on: #5293"
    text = report(rows, [green()], TIP, CUTOFF)
    assert "#5325 on #5293 (not in scan)" in text
    assert section(text, "Verification coverage")[1] == (
        "- Unknown or incomplete 1: #5325 dependency #5293 not in scan"
    )


def observation_fixture() -> tuple[dict, list[dict]]:
    marker = "<script>$(curl evil)</script> @someone"
    rows = {n: issue("factory:v2") for n in (5321, 5322, 5323, 5324)}
    rows[5321]["body"] = marker
    rows[6321] = dict(pr(5321, updated=at(-timedelta(hours=1, minutes=50))), title=f"#5321: {marker}")
    rows[6321]["labels"] = [{"name": marker}]
    rows[6322] = pr(5322, updated=at(-timedelta(hours=1, minutes=43)))
    rows[6323] = pr(5323, created=at(timedelta(minutes=5)), updated=at(timedelta(minutes=10)))
    rows[6324] = pr(5324, merged=at(timedelta(minutes=10)), created=at(timedelta(minutes=5)))
    rows[6325] = pr(5324, merged=at(-timedelta(minutes=15)), created=at(-timedelta(minutes=30)))
    pulls = [{"number": 1300, "merged_at": at(timedelta(minutes=12))}, {"number": 1234, "merged_at": at(-timedelta(minutes=5))}]
    return rows, pulls


def test_report_observation_time_separates_stale_check_from_movement_window():
    rows, pulls = observation_fixture()
    observed = CUTOFF + timedelta(minutes=17)
    text = report(rows, [green()], TIP, CUTOFF, pulls, now=observed)
    assert section(text, "Stale handoffs over two hours") == [
        f"- [#6321]({URL}6321) for #5321 quiet 2h, holds no routing work",
    ]
    assert section(report(rows, [green()], TIP, CUTOFF, pulls), "Stale handoffs over two hours") == ["- none"]
    assert text.startswith("## Factory V2 flow 2026-12-14 11:00–12:00 UTC\n")
    assert f"- V2 starts 1: [#6325]({URL}6325)\n" in text
    assert f"- V2 merges 1: [#6325]({URL}6325)\n" in text
    assert f"- All-repo merges 2: [#1234]({URL}1234), [#6325]({URL}6325)\n" in text
    assert "curl" not in text and "script" not in text and "@" not in text


def test_standalone_main_uses_live_observation_time_without_cli_arg(monkeypatch, capsys):
    rows, _ = observation_fixture()
    issues = [dict(row, number=n) for n, row in sorted(rows.items(), reverse=True)]
    observed = CUTOFF + timedelta(minutes=17)

    def read(path: str):
        if path.startswith("issues"):
            return issues
        if path.startswith("pulls"):
            return []
        if path == "commits/main":
            return {"sha": TIP}
        return {"workflow_runs": [green()]}

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return observed

    monkeypatch.setattr(v2_flow, "_read", read)
    monkeypatch.setattr(v2_rollout, "_read", read)
    monkeypatch.setattr(v2_flow, "datetime", Clock)
    monkeypatch.setattr(sys, "argv", ["v2_flow"])
    v2_flow.main()
    text = capsys.readouterr().out
    assert text.startswith("## Factory V2 flow 2026-12-14 11:00–12:00 UTC\n")
    assert section(text, "Stale handoffs over two hours") == [
        f"- [#6321]({URL}6321) for #5321 quiet 2h, holds no routing work",
    ]
