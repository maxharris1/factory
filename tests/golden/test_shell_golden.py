from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from types import ModuleType

import pytest

import lib.dashboard_page as page
from lib.dashboard_flow import load_chart
from lib.dashboard_pages import (
    backlog, ci, common, floor, inbox, machine, mc_shell, slots, story,
)
from tests.golden.pages import (
    render, sha, snapshots, split, substitutions,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
FACADE = REPO_ROOT / "lib" / "dashboard_page.py"
SHELL_DIR = Path(__file__).parent / "shell"

MC_PAGE_ORDER = (
    "index.html",
    "inbox.html",
    "backlog.html",
    "tickets.html",
    "ticket.html",
    "report.html",
    "machine.html",
    "accounts.html",
)

CSS_ORDER = (
    (common, "CSS_BASE"), (common, "CSS_PANEL"), (slots, "CSS"),
    (common, "CSS_PARTS"), (common, "CSS_MISC"), (ci, "CSS"),
    (inbox, "CSS"), (mc_shell, "CSS"), (machine, "CSS"), (story, "CSS"), (floor, "CSS"),
    (common, "CSS_TAIL"),
)
SCRIPT_ORDER = (
    (common, "SCRIPT_HEAD"), (common, "SCRIPT_GITHUB"), (mc_shell, "SCRIPT"), (slots, "SCRIPT"),
    (ci, "SCRIPT"), (story, "SCRIPT_CORE"), (inbox, "SCRIPT"),
    (machine, "SCRIPT"), (story, "SCRIPT"), (floor, "SCRIPT"),
    (common, "SCRIPT_TAIL"),
)

NAMES = (
    "POLL_MS", "FONT_DIR", "FONTS", "CSS", "SCRIPT", "PX_SCRIPT", "font_faces", "px_script", "page_script", "PAGES",
    "LIST_MAX", "_BOTS", "_e", "PX_EFFECTS", "PX_ONESHOTS", "PX_BOT_TINTS", "PX_FALLBACK", "_PX_BAD", "PX_BROKEN",
    "_PX_LINK", "PX_STATE", "PX_ACTIONS", "_PX_HEX", "px_table", "px_state", "_px_progress", "px_frame", "_fixed3",
    "px_strip", "px_job_strip", "duration", "_num", "_short", "_ticket", "_job_label", "anchor", "_b", "_span", "_bot",
    "_chip", "_panel", "_feed", "_when", "shell_table", "_JOB_STATE", "_state_chip", "_td", "render_pages",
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


def shell_parts() -> dict[str, dict[str, str]]:
    parts: dict[str, dict[str, str]] = {}
    seen: set[str] = set()
    order_keys = [key(module, attr) for module, attr in CSS_ORDER + SCRIPT_ORDER]
    assert len(set(order_keys)) == len(order_keys), "duplicate entry in CSS_ORDER / SCRIPT_ORDER"
    for module, attr in CSS_ORDER + SCRIPT_ORDER:
        if module is mc_shell:
            continue
        owner = module.__name__.rsplit(".", 1)[1]
        _put(parts, owner, key(module, attr), sha(getattr(module, attr)), seen)
    for owner, digests in _mc_shell_split().items():
        for part_key, digest in digests.items():
            _put(parts, owner, part_key, digest, seen)
    _put(parts, "shell", "PX_SCRIPT", sha(page.PX_SCRIPT), seen)
    for name, value in substitutions(load_chart()).items():
        _put(parts, "shell", name, sha(value), seen)
    return parts


def fixture_owners() -> list[str]:
    if not SHELL_DIR.is_dir():
        return []
    return sorted(path.stem for path in SHELL_DIR.glob("*.json"))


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


@pytest.mark.parametrize("owner", fixture_owners())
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


@pytest.mark.parametrize("owner", fixture_owners())
def test_shell_fixture_matches_generator_output(owner: str, capsys: pytest.CaptureFixture[str]) -> None:
    assert main([owner]) == 0
    assert capsys.readouterr().out == (SHELL_DIR / f"{owner}.json").read_text(encoding="utf-8")


def test_css_and_script_join_the_parts_in_served_order() -> None:
    assert tuple(p.name for p in mc_shell.MC_PAGES) == MC_PAGE_ORDER
    assert page.CSS == "".join(getattr(module, attr) for module, attr in CSS_ORDER)
    assert page.SCRIPT == "".join(getattr(module, attr) for module, attr in SCRIPT_ORDER)


def test_every_part_and_substitution_is_pinned_by_a_golden_file() -> None:
    pinned = set(all_shell_golden())
    owned = {key(module, attr) for module, attr in CSS_ORDER + SCRIPT_ORDER}
    for mc_page in mc_shell.MC_PAGES:
        if mc_page.css:
            owned.add(mc_page_key(mc_page, "css"))
        if mc_page.script:
            owned.add(mc_page_key(mc_page, "script"))
    owned |= set(substitutions(load_chart())) | {"PX_SCRIPT"}
    assert owned <= pinned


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
        assert assets["app.css"] == page.CSS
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
        p._replace(css=floor.CSS) if p.name == "index.html" else p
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


def _isolated_env(repo_root: Path) -> dict[str, str]:
    env = dict(os.environ)
    existing = env.get("PYTHONPATH", "")
    entries = [str(repo_root), str(REPO_ROOT)]
    if existing:
        entries.append(existing)
    env["PYTHONPATH"] = os.pathsep.join(entries)
    return env


def _make_isolated_shell_repo(
    tmp_path: Path,
    *,
    story_css_extra: str = "",
    story_js_extra: str = "",
) -> Path:
    golden_dir = tmp_path / "tests" / "golden"
    golden_dir.mkdir(parents=True)
    shutil.copy2(Path(__file__), golden_dir / "test_shell_golden.py")
    shutil.copytree(SHELL_DIR, golden_dir / "shell")
    if story_css_extra or story_js_extra:
        lib_dir = tmp_path / "lib"
        lib_dir.mkdir()
        for entry in (REPO_ROOT / "lib").iterdir():
            if entry.name in {"dashboard_static", "__pycache__"}:
                continue
            (lib_dir / entry.name).symlink_to(entry)
        static_dir = lib_dir / "dashboard_static"
        shutil.copytree(
            REPO_ROOT / "lib" / "dashboard_static",
            static_dir,
            ignore=shutil.ignore_patterns("__pycache__"),
        )
        if story_css_extra:
            css_path = static_dir / "css" / "story.css"
            css_path.write_text(css_path.read_text(encoding="utf-8") + story_css_extra, encoding="utf-8")
        if story_js_extra:
            js_path = static_dir / "js" / "story.js"
            js_path.write_text(js_path.read_text(encoding="utf-8") + story_js_extra, encoding="utf-8")
    return tmp_path


def _run_isolated_cli(repo_root: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "tests.golden.test_shell_golden", *args],
        cwd=repo_root,
        env=_isolated_env(repo_root),
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )


def _run_isolated_validation(repo_root: Path) -> subprocess.CompletedProcess[str]:
    expr = " or ".join((
        "test_every_shell_owner_has_one_fixture_file",
        "test_shell_part_is_byte_identical",
        "test_shell_fixture_matches_generator_output",
        "test_every_part_and_substitution_is_pinned_by_a_golden_file",
        "test_served_machine_and_story_assets_match_shell_golden",
        "test_served_app_contains_pinned_mc_page_assets",
    ))
    return subprocess.run(
        [
            sys.executable, "-m", "pytest", "-q", "-o", "addopts=", "-p", "no:cacheprovider",
            "tests/golden/test_shell_golden.py", "-k", expr,
        ],
        cwd=repo_root,
        env=_isolated_env(repo_root),
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )


def _conflict_story_sides(base: dict[str, str]) -> tuple[dict[str, str], dict[str, str]]:
    side_a = {**base, "story.CSS": sha("side-a-css"), "story.SCRIPT": sha("side-a-script")}
    side_b = {**base, "story.CSS": sha("side-b-css"), "story.SCRIPT": sha("side-b-script")}
    return side_a, side_b


def _conflict_story_fixture(base: dict[str, str]) -> str:
    side_a, side_b = _conflict_story_sides(base)
    return (
        "<<<<<<< HEAD\n"
        + json.dumps(side_a, indent=2, sort_keys=True) + "\n"
        + "=======\n"
        + json.dumps(side_b, indent=2, sort_keys=True) + "\n"
        + ">>>>>>> feature-branch\n"
    )


def _render_expected_story_json(repo_root: Path) -> str:
    code = (
        "import hashlib, json; "
        "import lib.dashboard_page as page; "
        "from lib.dashboard_pages import story; "
        "assets = page.render_static_assets({}); "
        "assert '.story-side-a' in story.CSS and '.story-side-b' in story.CSS; "
        "assert 'story-side-a' in story.SCRIPT and 'story-side-b' in story.SCRIPT; "
        "assert story.CSS in assets['app.css']; "
        "assert story.SCRIPT in assets['app.js']; "
        "assert story.SCRIPT_CORE in assets['app.js']; "
        "sha = lambda s: hashlib.sha256(s.encode('utf-8')).hexdigest(); "
        "print(json.dumps({"
        "'story.CSS': sha(story.CSS), "
        "'story.SCRIPT': sha(story.SCRIPT), "
        "'story.SCRIPT_CORE': sha(story.SCRIPT_CORE)"
        "}, indent=2, sort_keys=True))"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        cwd=repo_root,
        env=_isolated_env(repo_root),
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
    )
    return proc.stdout


def test_scoped_write_repairs_conflicted_story_from_resolved_source(tmp_path: Path) -> None:
    repo = _make_isolated_shell_repo(
        tmp_path,
        story_css_extra="\n.story-side-a { opacity: 1; }\n.story-side-b { opacity: 0.9; }\n",
        story_js_extra="\n// story-side-a\n// story-side-b\n",
    )
    shell_dir = repo / "tests" / "golden" / "shell"
    story_path = shell_dir / "story.json"
    base_story = json.loads(story_path.read_text(encoding="utf-8"))
    side_a, side_b = _conflict_story_sides(base_story)
    conflict_text = _conflict_story_fixture(base_story)
    story_path.write_text(conflict_text, encoding="utf-8")

    expected_combined = _render_expected_story_json(repo)
    expected_payload = json.loads(expected_combined)
    assert expected_payload not in (base_story, side_a, side_b)

    siblings_before = {
        path.name: path.read_bytes()
        for path in sorted(shell_dir.glob("*.json"))
        if path.name != "story.json"
    }

    wrong_owner = _run_isolated_cli(repo, "--write", "floor")
    assert wrong_owner.returncode == 0, wrong_owner.stderr
    assert story_path.read_text(encoding="utf-8") == conflict_text
    before_repair = _run_isolated_validation(repo)
    assert before_repair.returncode == 1, before_repair.stdout + before_repair.stderr
    assert "JSONDecodeError" in (before_repair.stdout + before_repair.stderr)

    first = _run_isolated_cli(repo, "--write", "story")
    assert first.returncode == 0, first.stderr
    first_bytes = story_path.read_bytes()
    assert first_bytes.decode("utf-8") == expected_combined

    second = _run_isolated_cli(repo, "--write", "story")
    assert second.returncode == 0, second.stderr
    assert story_path.read_bytes() == first_bytes

    siblings_after = {
        path.name: path.read_bytes()
        for path in sorted(shell_dir.glob("*.json"))
        if path.name != "story.json"
    }
    assert siblings_after == siblings_before

    validated = _run_isolated_validation(repo)
    assert validated.returncode == 0, validated.stdout + validated.stderr


def test_cli_rejects_invalid_owners_before_writing_and_preserves_interfaces(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo = _make_isolated_shell_repo(tmp_path)
    shell_dir = repo / "tests" / "golden" / "shell"
    story_path = shell_dir / "story.json"
    base_story = json.loads(story_path.read_text(encoding="utf-8"))
    conflict_text = _conflict_story_fixture(base_story)
    story_path.write_text(conflict_text, encoding="utf-8")

    snapshot = {path.name: path.read_bytes() for path in sorted(shell_dir.glob("*.json"))}

    bad_cli = _run_isolated_cli(repo, "--write", "story", "nonexistent")
    assert bad_cli.returncode == 2, (bad_cli.stdout, bad_cli.stderr)
    assert "unknown shell golden owner" in bad_cli.stderr
    assert {path.name: path.read_bytes() for path in sorted(shell_dir.glob("*.json"))} == snapshot

    parts = shell_parts()
    single = _run_isolated_cli(repo, "story")
    assert single.returncode == 0, single.stderr
    assert single.stdout == json.dumps(parts["story"], indent=2, sort_keys=True) + "\n"
    assert {path.name: path.read_bytes() for path in sorted(shell_dir.glob("*.json"))} == snapshot

    monkeypatch.setattr(sys.modules[__name__], "SHELL_DIR", shell_dir)
    for bad_args, err_fragment in (
        (["--write", "nonexistent"], "unknown shell golden owner"),
        (["--write", "--all", "story"], "--all cannot be combined"),
    ):
        assert main(bad_args) == 2
        assert err_fragment in capsys.readouterr().err
        assert {path.name: path.read_bytes() for path in sorted(shell_dir.glob("*.json"))} == snapshot

    assert main(["story", "floor"]) == 0
    assert capsys.readouterr().out == json.dumps(
        {"story": parts["story"], "floor": parts["floor"]}, indent=2, sort_keys=True,
    ) + "\n"

    all_expected = json.dumps(parts, indent=2, sort_keys=True) + "\n"
    for all_args in (["--all"], []):
        assert main(all_args) == 0
        assert capsys.readouterr().out == all_expected
    assert {path.name: path.read_bytes() for path in sorted(shell_dir.glob("*.json"))} == snapshot

    write_all = _run_isolated_cli(repo, "--write", "--all")
    assert write_all.returncode == 0, write_all.stderr
    for owner, digests in parts.items():
        assert (shell_dir / f"{owner}.json").read_text(encoding="utf-8") == (
            json.dumps(digests, indent=2, sort_keys=True) + "\n"
        )

    story_path.write_text(conflict_text, encoding="utf-8")
    assert main(["--write"]) == 0
    assert story_path.read_text(encoding="utf-8") == json.dumps(parts["story"], indent=2, sort_keys=True) + "\n"


def test_validation_rejects_malformed_missing_stale_and_mismatched_fixtures(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    shell_dir = tmp_path / "shell"
    shutil.copytree(SHELL_DIR, shell_dir)
    monkeypatch.setattr(sys.modules[__name__], "SHELL_DIR", shell_dir)

    story_path = shell_dir / "story.json"
    original_story = story_path.read_text(encoding="utf-8")
    base_story = json.loads(original_story)

    story_path.write_text(_conflict_story_fixture(base_story), encoding="utf-8")
    with pytest.raises(json.JSONDecodeError):
        load_fixtures()
    with pytest.raises(json.JSONDecodeError):
        test_every_shell_owner_has_one_fixture_file()
    with pytest.raises(json.JSONDecodeError):
        test_shell_part_is_byte_identical("story")
    with pytest.raises(json.JSONDecodeError):
        test_every_part_and_substitution_is_pinned_by_a_golden_file()
    with pytest.raises(AssertionError):
        test_shell_fixture_matches_generator_output("story", capsys)

    mismatched = {**base_story, "story.CSS": sha("wrong-digest")}
    story_path.write_text(json.dumps(mismatched, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    with pytest.raises(AssertionError, match="shell golden mismatch for story"):
        test_shell_part_is_byte_identical("story")
    with pytest.raises(AssertionError):
        test_shell_fixture_matches_generator_output("story", capsys)

    story_path.unlink()
    with pytest.raises(AssertionError, match="owners out of sync"):
        test_every_shell_owner_has_one_fixture_file()
    with pytest.raises(AssertionError, match="missing shell golden fixture"):
        test_shell_part_is_byte_identical("story")
    with pytest.raises(AssertionError):
        test_every_part_and_substitution_is_pinned_by_a_golden_file()

    story_path.write_text(original_story, encoding="utf-8")
    stale_path = shell_dir / "stale.json"
    stale_path.write_text(json.dumps({"stale.CSS": sha("stale")}, indent=2) + "\n", encoding="utf-8")
    with pytest.raises(AssertionError, match="owners out of sync"):
        test_every_shell_owner_has_one_fixture_file()
    with pytest.raises(AssertionError, match="stale shell golden fixture"):
        test_shell_part_is_byte_identical("stale")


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
