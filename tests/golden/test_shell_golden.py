from __future__ import annotations

import argparse
import importlib
import json
import sys
from pathlib import Path
from types import ModuleType

import pytest

import lib.dashboard_page as page
from lib.dashboard_flow import load_chart
from lib.dashboard_pages import (
    activity, backlog, ci, cockpit, common, counts, efficiency, evals, floor, inbox, lanes, machine, mc_shell, routing,
    routing_editor, session_drawer, settings, shell, slots, story, system, ticket_detail, tickets,
    usage_chip,
)
from tests.golden.pages import (
    PAGE_FILES, render, sha, snapshots, split, substitutions,
)

FACADE = Path(__file__).resolve().parents[2] / "lib" / "dashboard_page.py"
SHELL_DIR = Path(__file__).parent / "shell"

MC_PAGE_ORDER = (
    "floor.html",
    "inbox.html",
    "backlog.html",
    "tickets.html",
    "story.html",
    "report.html",
    "machine.html",
    "accounts.html",
)

CSS_ORDER = (
    (common, "CSS_BASE"), (shell, "CSS"), (common, "CSS_PANEL"), (slots, "CSS"), (lanes, "CSS"),
    (common, "CSS_PARTS"), (shell, "CSS_NAV"), (system, "CSS"), (ticket_detail, "CSS"),
    (tickets, "CSS"), (common, "CSS_MISC"), (efficiency, "CSS"), (evals, "CSS"), (routing, "CSS"),
    (routing_editor, "CSS"), (activity, "CSS"), (ci, "CSS"), (cockpit, "CSS"), (counts, "CSS"), (settings, "CSS"),
    (usage_chip, "CSS"),
    (inbox, "CSS"), (mc_shell, "CSS"), (machine, "CSS"), (story, "CSS"), (floor, "CSS"),
    (session_drawer, "CSS"),
    (common, "CSS_TAIL"),
)
SCRIPT_ORDER = (
    (common, "SCRIPT_HEAD"), (common, "SCRIPT_GITHUB"), (mc_shell, "SCRIPT"), (shell, "SCRIPT"), (slots, "SCRIPT"),
    (lanes, "SCRIPT"), (ci, "SCRIPT"), (activity, "SCRIPT"),
    (tickets, "SCRIPT_TICKETS"), (counts, "SCRIPT"), (system, "SCRIPT_LOG"), (system, "SCRIPT_HEALTH"),
    (efficiency, "SCRIPT"), (usage_chip, "SCRIPT"), (evals, "SCRIPT"), (routing, "SCRIPT"),
    (routing_editor, "SCRIPT"), (cockpit, "SCRIPT"), (story, "SCRIPT_CORE"),
    (ticket_detail, "SCRIPT"),
    (settings, "SCRIPT"), (common, "SCRIPT_TELEMETRY"), (system, "SCRIPT_COMPONENTS"), (inbox, "SCRIPT"),
    (machine, "SCRIPT"), (story, "SCRIPT"), (session_drawer, "SCRIPT"),
    (floor, "SCRIPT"),
    (common, "SCRIPT_TAIL"),
)
SHELL_SUBSTITUTIONS = ("__PIXELSTRIP__", "__SHELL__", "__POLL_MS__", "__FONTS__")

NAMES = (
    "POLL_MS", "FONT_DIR", "FONTS", "CSS", "SCRIPT", "PX_SCRIPT", "font_faces", "px_script",
    "page_script", "PAGES", "LIVE_PAGES", "_PAGE_NAMES", "LIST_MAX", "_BOTS", "_e", "PX_EFFECTS", "PX_ONESHOTS",
    "PX_BOT_TINTS", "PX_FALLBACK", "_PX_BAD", "PX_BROKEN", "_PX_LINK", "PX_STATE", "PX_ACTIONS",
    "_PX_HEX", "px_table", "px_state", "_px_progress", "px_frame", "_fixed3", "px_strip",
    "px_job_strip", "duration", "_num", "_short", "_ticket", "_job_label", "anchor",
    "_b", "_span", "_bot", "_chip", "_panel", "_feed", "_when", "_topbar", "header_load", "_band",
    "_attention_strip", "STATUS_LINKS", "STATUS_ABSENT_LINK", "shell_table", "version_drift",
    "_segment", "_count", "status_segments", "_statusline", "_FEEDER_STATE", "_feeder",
    "_linear_webhook", "_JOB_STATE", "_state_chip", "_slot", "lane_devices", "_lanes", "_queue_lane", "_just_happened", "_intake",
    "_ATTENTION", "_HEALTH_LINK", "_health_link", "_attention", "_relay", "relay_threads",
    "_VERDICT", "_td", "_tickets", "_log", "_POLL_STATE", "_BUDGET_STATE",
    "_health", "_HEALTH_STATE", "_ANCHOR", "_anchor_attr", "_components", "_no_waiter",
    "_savings", "_board", "_detail_model", "_PANELS", "_page", "render_pages", "TELEMETRY_CSS", "TELEMETRY_SCRIPT",
    "rollup_panel", "CODE_COMPONENTS", "label",
)


def key(module: ModuleType, attr: str) -> str:
    return f"{module.__name__.rsplit('.', 1)[1]}.{attr}"


def mc_page_key(mc_page: mc_shell.McPage, kind: str) -> str:
    return f"mc_page:{mc_page.name}:{kind}"


def _put(
    parts: dict[str, dict[str, str]],
    owner: str,
    part_key: str,
    digest: str,
    seen: set[str],
) -> None:
    assert part_key not in seen, f"duplicate shell golden key {part_key}"
    seen.add(part_key)
    parts.setdefault(owner, {})[part_key] = digest


def _mc_page_owner(mc_page: mc_shell.McPage) -> str:
    if mc_page.main is not None:
        return mc_page.main.__module__.rsplit(".", 1)[1]
    return mc_page.key


def _mc_shell_split() -> dict[str, dict[str, str]]:
    names = [p.name for p in mc_shell.MC_PAGES]
    assert len(set(names)) == len(names), f"duplicate MC_PAGES names: {names}"
    css_tail = "".join(p.css for p in mc_shell.MC_PAGES)
    script_tail = "".join(p.script for p in mc_shell.MC_PAGES)
    assert mc_shell.CSS.endswith(css_tail)
    assert mc_shell.SCRIPT.endswith(script_tail)
    parts: dict[str, dict[str, str]] = {}
    seen: set[str] = set()
    _put(parts, "mc_shell", "mc_shell.CSS", sha(mc_shell.CSS.removesuffix(css_tail)), seen)
    _put(parts, "mc_shell", "mc_shell.SCRIPT", sha(mc_shell.SCRIPT.removesuffix(script_tail)), seen)
    for mc_page in mc_shell.MC_PAGES:
        owner = _mc_page_owner(mc_page)
        if mc_page.css:
            _put(parts, owner, mc_page_key(mc_page, "css"), sha(mc_page.css), seen)
        if mc_page.script:
            _put(parts, owner, mc_page_key(mc_page, "script"), sha(mc_page.script), seen)
    return parts


def _page_golden_keys() -> set[str]:
    keys: set[str] = set()
    for stem in PAGE_FILES.values():
        keys |= set(importlib.import_module(f"tests.golden.{stem}").GOLDEN)
    return keys


def shell_parts() -> dict[str, dict[str, str]]:
    page_keys = _page_golden_keys()
    parts: dict[str, dict[str, str]] = {}
    seen: set[str] = set()
    order_keys = [key(module, attr) for module, attr in CSS_ORDER + SCRIPT_ORDER]
    assert len(set(order_keys)) == len(order_keys), "duplicate entry in CSS_ORDER / SCRIPT_ORDER"
    for module, attr in CSS_ORDER + SCRIPT_ORDER:
        part_key = key(module, attr)
        if module is mc_shell or part_key in page_keys:
            continue
        owner = module.__name__.rsplit(".", 1)[1]
        _put(parts, owner, part_key, sha(getattr(module, attr)), seen)
    for owner, digests in _mc_shell_split().items():
        for part_key, digest in digests.items():
            _put(parts, owner, part_key, digest, seen)
    _put(parts, "shell", "PX_SCRIPT", sha(page.PX_SCRIPT), seen)
    values = substitutions(None)
    for name in SHELL_SUBSTITUTIONS:
        _put(parts, "shell", name, sha(values[name]), seen)
    return parts


def load_fixtures() -> dict[str, dict[str, str]]:
    if not SHELL_DIR.is_dir():
        return {}
    return {
        path.stem: json.loads(path.read_text(encoding="utf-8"))
        for path in sorted(SHELL_DIR.glob("*.json"))
    }


def all_shell_golden() -> dict[str, str]:
    merged: dict[str, str] = {}
    for owner, digests in load_fixtures().items():
        overlap = set(merged) & set(digests)
        assert not overlap, f"duplicate shell golden keys in {owner}: {sorted(overlap)}"
        merged.update(digests)
    return merged


@pytest.fixture(scope="module")
def site(tmp_path_factory: pytest.TempPathFactory) -> dict[str, tuple[dict, dict[str, str]]]:
    found = snapshots(tmp_path_factory.mktemp("site"))
    return {case: (snapshot, render(snapshot)) for case, snapshot in found.items()}


def test_every_shell_owner_has_one_fixture_file() -> None:
    assert set(load_fixtures()) == set(shell_parts()), (
        "shell golden fixture owners out of sync; "
        "run: python -m tests.golden.test_shell_golden --write --all"
    )


@pytest.mark.parametrize("owner", sorted(load_fixtures()))
def test_shell_part_is_byte_identical(owner: str) -> None:
    fixtures = load_fixtures()
    assert owner in fixtures, (
        f"missing shell golden fixture {SHELL_DIR / f'{owner}.json'}; "
        f"run: python -m tests.golden.test_shell_golden --write {owner}"
    )
    parts = shell_parts()
    assert owner in parts, (
        f"stale shell golden fixture {SHELL_DIR / f'{owner}.json'}; "
        "run: python -m tests.golden.test_shell_golden --write --all"
    )
    assert parts[owner] == fixtures[owner], (
        f"shell golden mismatch for {owner}; "
        f"run: python -m tests.golden.test_shell_golden --write {owner}"
    )


@pytest.mark.parametrize("owner", sorted(load_fixtures()))
def test_shell_fixture_matches_generator_output(owner: str, capsys: pytest.CaptureFixture[str]) -> None:
    assert main([owner]) == 0
    assert capsys.readouterr().out == (SHELL_DIR / f"{owner}.json").read_text(encoding="utf-8")


def test_css_and_script_join_the_parts_in_served_order() -> None:
    assert tuple(p.name for p in mc_shell.MC_PAGES) == MC_PAGE_ORDER
    assert page.CSS == "".join(getattr(module, attr) for module, attr in CSS_ORDER)
    assert page.SCRIPT == "".join(getattr(module, attr) for module, attr in SCRIPT_ORDER)


def test_every_part_and_substitution_is_pinned_by_a_golden_file() -> None:
    shell_keys = set(all_shell_golden())
    page_keys = _page_golden_keys()
    assert not (shell_keys & page_keys), (
        f"overlapping shell and page golden keys: {sorted(shell_keys & page_keys)}"
    )
    pinned = shell_keys | page_keys
    owned = {key(module, attr) for module, attr in CSS_ORDER + SCRIPT_ORDER}
    for mc_page in mc_shell.MC_PAGES:
        if mc_page.css:
            owned.add(mc_page_key(mc_page, "css"))
        if mc_page.script:
            owned.add(mc_page_key(mc_page, "script"))
    owned |= set(substitutions(None)) | {"TELEMETRY_CSS", "PX_SCRIPT"}
    assert owned <= pinned


def test_each_page_pins_its_rendered_digests_in_its_own_file(site) -> None:
    shell_golden = all_shell_golden()
    assert not [k for k in shell_golden for case in site if k.startswith(f"{case}/")]
    for stem in PAGE_FILES.values():
        golden = importlib.import_module(f"tests.golden.{stem}").GOLDEN
        for case in site:
            assert {f"{case}/main", f"{case}/chrome"} <= set(golden), (stem, case)


def test_each_placeholder_occurs_in_the_script_once() -> None:
    for placeholder in substitutions(None):
        assert page.SCRIPT.count(placeholder) == 1, placeholder


def test_page_script_fills_the_placeholders_in_order(site) -> None:
    charts = [load_chart()] + [snapshot.get("statechart") for snapshot, _ in site.values()]
    for chart in charts:
        expected = page.SCRIPT
        for placeholder, value in substitutions(chart).items():
            expected = expected.replace(placeholder, value)
        assert page.page_script(chart) == expected


def test_every_page_links_the_static_css_and_script(site) -> None:
    for snapshot, pages in site.values():
        assets = page.render_static_assets(snapshot)
        assert assets["app.css"] == page.CSS + page.TELEMETRY_CSS
        assert assets["app.js"] == page.page_script(snapshot.get("statechart"))
        for name, html in pages.items():
            split(html)
            assert '<link rel="stylesheet" href="/app.css">' in html, name
            assert '<script src="/app.js" defer></script>' in html, name
            assert "<script>" not in html and "<style>" not in html, name


@pytest.mark.parametrize(
    ("module", "asset", "attr"),
    [
        (machine, "app.css", "CSS"),
        (machine, "app.js", "SCRIPT"),
        (story, "app.css", "CSS"),
        (story, "app.js", "SCRIPT"),
        (story, "app.js", "SCRIPT_CORE"),
    ],
    ids=["machine-css", "machine-script", "story-css", "story-script", "story-script-core"],
)
@pytest.mark.parametrize("snapshot", [{}, {"statechart": load_chart()}], ids=["no-chart", "with-chart"])
def test_served_machine_and_story_assets_match_shell_golden(
    module: ModuleType, asset: str, attr: str, snapshot: dict,
) -> None:
    fragment = getattr(module, attr)
    served = page.render_static_assets(snapshot)[asset]
    assert served.count(fragment) == 1
    start = served.index(fragment)
    owner = module.__name__.rsplit(".", 1)[1]
    assert sha(served[start:start + len(fragment)]) == load_fixtures()[owner][key(module, attr)]


@pytest.mark.parametrize(("asset", "kind"), [("app.css", "css"), ("app.js", "script")])
def test_served_app_contains_pinned_mc_page_assets(asset: str, kind: str) -> None:
    served = page.render_static_assets({})[asset]
    golden = all_shell_golden()
    for mc_page in mc_shell.MC_PAGES:
        fragment = getattr(mc_page, kind)
        if not fragment:
            continue
        assert served.count(fragment) == 1, mc_page.name
        start = served.index(fragment)
        part_key = mc_page_key(mc_page, kind)
        assert sha(served[start:start + len(fragment)]) == golden[part_key], part_key



def test_every_page_has_one_golden_file() -> None:
    assert set(PAGE_FILES) == set(page.LIVE_PAGES)
    assert len(set(PAGE_FILES.values())) == len(PAGE_FILES)
    for stem in PAGE_FILES.values():
        assert (Path(__file__).parent / f"{stem}.py").is_file(), stem


@pytest.mark.parametrize("name", NAMES)
def test_the_facade_still_exports(name: str) -> None:
    assert hasattr(page, name)


def test_the_facade_is_under_150_lines() -> None:
    assert len(FACADE.read_text().splitlines()) < 150


def _patch_mc_pages(monkeypatch: pytest.MonkeyPatch, pages: tuple[mc_shell.McPage, ...]) -> None:
    base_css = mc_shell.CSS.removesuffix("".join(p.css for p in mc_shell.MC_PAGES))
    base_script = mc_shell.SCRIPT.removesuffix("".join(p.script for p in mc_shell.MC_PAGES))
    monkeypatch.setattr(mc_shell, "MC_PAGES", pages)
    monkeypatch.setattr(mc_shell, "CSS", base_css + "".join(p.css for p in pages))
    monkeypatch.setattr(mc_shell, "SCRIPT", base_script + "".join(p.script for p in pages))


def test_mc_page_script_colliding_with_direct_slot_is_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    pages = tuple(
        p._replace(script=machine.SCRIPT) if p.name == "machine.html" else p
        for p in mc_shell.MC_PAGES
    )
    _patch_mc_pages(monkeypatch, pages)
    with pytest.raises(AssertionError):
        test_shell_part_is_byte_identical("machine")
    with pytest.raises(AssertionError):
        test_every_part_and_substitution_is_pinned_by_a_golden_file()


def test_mc_page_css_colliding_with_direct_slot_is_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    pages = tuple(
        p._replace(css=floor.CSS) if p.name == "floor.html" else p
        for p in mc_shell.MC_PAGES
    )
    _patch_mc_pages(monkeypatch, pages)
    with pytest.raises(AssertionError):
        test_shell_part_is_byte_identical("floor")


def test_two_mc_pages_with_same_owner_do_not_overwrite_each_other(monkeypatch: pytest.MonkeyPatch) -> None:
    extra = mc_shell.McPage("backlog-extra.html", "backlog", "Backlog Extra", "tickets", css=backlog.CSS)
    _patch_mc_pages(monkeypatch, mc_shell.MC_PAGES + (extra,))
    with pytest.raises(AssertionError):
        test_shell_part_is_byte_identical("backlog")


def test_duplicate_mc_page_name_is_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    dup = mc_shell.McPage("backlog.html", "backlog", "Backlog Dup", "tickets", css=backlog.CSS)
    _patch_mc_pages(monkeypatch, mc_shell.MC_PAGES + (dup,))
    with pytest.raises(AssertionError):
        shell_parts()


def test_mc_page_targeting_mc_shell_owner_does_not_overwrite_base_slot(monkeypatch: pytest.MonkeyPatch) -> None:
    base_css = mc_shell.CSS.removesuffix("".join(p.css for p in mc_shell.MC_PAGES))
    extra = mc_shell.McPage("mc_shell.html", "mc_shell", "Shell", "floor", css=base_css)
    _patch_mc_pages(monkeypatch, mc_shell.MC_PAGES + (extra,))
    with pytest.raises(AssertionError):
        test_shell_part_is_byte_identical("mc_shell")


def test_duplicate_entry_in_script_order_is_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys.modules[__name__], "SCRIPT_ORDER", SCRIPT_ORDER + ((machine, "SCRIPT"),))
    with pytest.raises(AssertionError):
        shell_parts()


def test_shell_and_page_golden_keys_must_be_disjoint(monkeypatch: pytest.MonkeyPatch) -> None:
    overlap_key = sorted(_page_golden_keys())[0]
    fixtures = load_fixtures()
    fixtures["shell"] = {**fixtures["shell"], overlap_key: "0" * 64}
    monkeypatch.setattr(sys.modules[__name__], "load_fixtures", lambda: fixtures)
    with pytest.raises(AssertionError):
        test_every_part_and_substitution_is_pinned_by_a_golden_file()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m tests.golden.test_shell_golden",
        description="Print or write owner-scoped shell golden fixture files.",
    )
    parser.add_argument("--write", action="store_true", help="Write fixture JSON files under tests/golden/shell/.")
    parser.add_argument("--all", action="store_true", help="Select all shell golden owners.")
    parser.add_argument("owners", nargs="*", help="Owner names to select.")
    args = parser.parse_args(argv)

    parts = shell_parts()
    if args.all and args.owners:
        sys.stderr.write("error: --all cannot be combined with explicit owner names\n")
        return 2
    if args.all or not args.owners:
        selected = sorted(parts)
    else:
        selected = list(dict.fromkeys(args.owners))
        unknown = [owner for owner in selected if owner not in parts]
        if unknown:
            valid = ", ".join(sorted(parts))
            sys.stderr.write(f"error: unknown shell golden owner(s): {', '.join(unknown)} (valid: {valid})\n")
            return 2

    if args.write:
        SHELL_DIR.mkdir(parents=True, exist_ok=True)
        for owner in selected:
            target = SHELL_DIR / f"{owner}.json"
            target.write_text(json.dumps(parts[owner], indent=2, sort_keys=True) + "\n", encoding="utf-8")
        return 0

    payload = parts[selected[0]] if len(selected) == 1 else {owner: parts[owner] for owner in selected}
    sys.stdout.write(json.dumps(payload, indent=2, sort_keys=True) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
