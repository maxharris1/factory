from __future__ import annotations

import contextlib
import json
import os
import shutil
from collections.abc import Callable
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import unquote, urljoin, urlsplit

import pytest

from lib.dashboard_pages.qa_evidence import (
    MANIFESTS_ONLY,
    NO_EVIDENCE,
    PENDING,
    PRUNED,
    RunContext,
    run_page,
    visual_media,
)
from lib.qa_evidence import (
    MANIFEST_NAME,
    collect,
    evidence_notice,
    evidence_status,
    local_evidence,
    local_presence,
)
from lib.qa_storage import BUNDLE_NAME, RESULT_NAME, lane_prefix
from tests.test_qa_evidence import REPO, RUN, TICKET, FakeStorage, _bundle, _file

PNG = b"\x89PNG\r\n\x1a\n fake screenshot"
WEBM = b"\x1aE\xdf\xa3 fake video"
DOM = b"<!doctype html><script>alert(1)</script>"
EVIDENCE = {"shot.png": PNG, "flow.webm": WEBM, "dom.html": DOM}
LANES = {1: {"login": "pass", "cart #2": "fail"}, 2: {"search": "pass", "profile": "blocked"}}
MISSING = "evidence recycled or missing"
PAGE_URL = f"http://dashboard/qa/runs/{RUN}"
TICKET_LINK = "/ticket.html#t="
FAILED = RunContext("maxharris1/factory", "7", 1, "reported", "FAIL")


def collect_run(root: Path) -> Path:
    objects = {}
    for lane, scenarios in LANES.items():
        result = {
            "run_id": RUN, "lane": lane, "commit": "c0ffee", "status": "fail",
            "scenarios": [{"id": scenario, "result": outcome} for scenario, outcome in scenarios.items()],
        }
        members = [_file(f"{scenario}/{name}", data) for scenario in scenarios for name, data in EVIDENCE.items()]
        prefix = lane_prefix(REPO, RUN, lane)
        objects[prefix + RESULT_NAME] = json.dumps(result).encode()
        objects[prefix + BUNDLE_NAME] = _bundle(*members, _file("app.log", b"booting\n"))
    storage = FakeStorage(objects)
    for lane in LANES:
        assert collect(RUN, lane, storage=storage, repo=REPO, ticket=TICKET, root=root) is not None
    return root / "acme" / "shop" / TICKET / RUN


def strip_to_manifests(run: Path) -> None:
    for lane in run.iterdir():
        for entry in lane.iterdir():
            if entry.is_dir():
                shutil.rmtree(entry)
            elif entry.name not in (RESULT_NAME, MANIFEST_NAME):
                entry.unlink()


class Page(HTMLParser):
    def __init__(self, markup: str) -> None:
        super().__init__()
        self.tags: list[str] = []
        self.links: list[tuple[str, str]] = []
        self.chunks: list[str] = []
        self.body: list[str] = []
        self.in_body = False
        self.feed(markup)
        self.close()

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.tags.append(tag)
        self.in_body = self.in_body or tag == "body"
        self.links += [(tag, value or "") for name, value in attrs if name in ("src", "href")]

    def handle_endtag(self, tag: str) -> None:
        self.in_body = self.in_body and tag != "body"

    def handle_data(self, data: str) -> None:
        self.chunks.append(data)
        if self.in_body:
            self.body.append(data)

    @property
    def text(self) -> str:
        return " ".join(self.chunks)

    @property
    def body_text(self) -> str:
        return " ".join(self.body)


def linked_files(page: Page, run: Path) -> set[tuple[str, str]]:
    found = set()
    for tag, link in page.links:
        if link.startswith(TICKET_LINK):
            continue
        assert not link.startswith("/") and not urlsplit(link).scheme, link
        resolved = urlsplit(urljoin(PAGE_URL, link))
        assert resolved.path.startswith("/qa/runs/") and not resolved.query and not resolved.fragment, link
        target = run.parent.joinpath(*(unquote(part) for part in resolved.path.split("/")[3:]))
        assert target.resolve().is_relative_to(run.resolve()), link
        assert target.is_file(), f"broken link {link}"
        found.add((tag, target.relative_to(run).as_posix()))
    return found


def expected_links(lanes: dict[int, dict[str, str]]) -> set[tuple[str, str]]:
    tags = {"shot.png": "img", "flow.webm": "video", "dom.html": "a"}
    return {
        (tags[name], f"lane-{lane}/{scenario}/{name}")
        for lane, scenarios in lanes.items() for scenario in scenarios for name in EVIDENCE
    }


@pytest.fixture
def run(tmp_path: Path) -> Path:
    return collect_run(tmp_path / "evidence")


def test_page_names_every_scenario_and_links_its_evidence(run: Path) -> None:
    page = Page(run_page(run, RUN))

    for scenarios in LANES.values():
        for scenario, outcome in scenarios.items():
            assert scenario in page.text and outcome in page.text
    assert linked_files(page, run) == expected_links(LANES)
    assert MISSING not in page.text
    assert "script" not in page.tags


def test_header_names_run_verdict_and_ticket_link(run: Path) -> None:
    markup = run_page(run, RUN, FAILED)
    page = Page(markup)

    assert '<meta name="viewport" content="width=device-width,initial-scale=1">' in markup
    assert "QA run r1 \u00b7 FAIL on maxharris1/factory#7" in page.text
    assert "4 scenarios: 2 pass, 1 fail, 1 blocked" in page.text
    assert f"Run {RUN}" in page.body_text.replace("  ", " ")
    assert [link for _, link in page.links if link.startswith("/")] == [
        f"/ticket.html#t=maxharris1%2Ffactory%237&qa={RUN}"
    ]
    order = [markup.index(mark) for mark in ("<h1>", 'class="meaning"', 'class="back"', "<article>", "<video")]
    assert order == sorted(order)
    assert linked_files(page, run) == expected_links(LANES)


def test_a_cloud_lane_scenario_shows_its_qa_folder_files(run: Path) -> None:
    lane = run / "lane-1"
    (lane / "qa-2").mkdir()
    (lane / "qa-2" / "after-screenshot.png").write_bytes(PNG)
    (lane / RESULT_NAME).write_text(json.dumps({"scenarios": [{"id": "s-2", "result": "failed"}]}))
    _rewrite_manifest(lane, ["qa-2/after-screenshot.png"])
    page = Page(run_page(run, RUN))

    assert "qa-2 failed" in " ".join(page.text.split()) and "s-2" not in page.text
    assert ("img", "lane-1/qa-2/after-screenshot.png") in linked_files(page, run)


@pytest.mark.parametrize("repo, ticket", [
    ('acme/"<shop>', "7"),
    ("acme/shop", "7/../8"),
    ("acme", "7"),
    ("acme/shop/extra", "7"),
    ("acme/shop", "7#qa=x"),
    ("acme/shop", "abc-1"),
])
def test_unsafe_ticket_address_has_no_link(run: Path, repo: str, ticket: str) -> None:
    markup = run_page(run, RUN, RunContext(repo, ticket, 2, "reported", "PASS"))
    page = Page(markup)

    assert f"QA run r2 \u00b7 PASS on {repo}#{ticket}" in page.text
    assert not [link for _, link in page.links if link.startswith("/")]
    assert "<shop>" not in markup


def _rewrite_manifest(lane: Path, paths: list[object]) -> None:
    (lane / "manifest.json").write_text(json.dumps({"files": [{"path": path} for path in paths]}))


DAMAGE: dict[str, Callable[[Path], object]] = {
    "result deleted": lambda lane: (lane / RESULT_NAME).unlink(),
    "manifest corrupted": lambda lane: (lane / "manifest.json").write_text("{not json"),
    "manifest wrong shape": lambda lane: _rewrite_manifest(lane, [7]),
    "result wrong shape": lambda lane: (lane / RESULT_NAME).write_text('{"scenarios": {"id": "x"}}'),
}


@pytest.mark.parametrize("damage", DAMAGE.values(), ids=DAMAGE.keys())
def test_an_unreadable_lane_reads_as_recycled(run: Path, damage: Callable[[Path], object]) -> None:
    damage(run / "lane-2")
    page = Page(run_page(run, RUN))

    assert page.text.count(MISSING) == 1
    assert linked_files(page, run) == expected_links({1: LANES[1]})
    assert "login" in page.text and "search" not in page.text


@pytest.mark.parametrize("listed", [
    "search/shot.png",
    "search/./shot.png",
    "search/../search/shot.png",
    "search//shot.png",
    "search/.shot.png.push-tmp",
])
def test_a_listed_file_not_on_disk_or_unsafe_reads_as_recycled(run: Path, listed: str) -> None:
    lane = run / "lane-2"
    if listed == "search/shot.png":
        (lane / listed).unlink()
    else:
        manifest = json.loads((lane / "manifest.json").read_text())
        _rewrite_manifest(lane, [entry["path"] for entry in manifest["files"] if entry["path"] != "search/shot.png"]
                          + [listed])
    if listed.endswith(".push-tmp"):
        (lane / listed).write_bytes(PNG)
    page = Page(run_page(run, RUN))

    assert page.text.count(MISSING) == 1
    assert linked_files(page, run) == expected_links(LANES) - {("img", "lane-2/search/shot.png")}


@pytest.mark.parametrize("exists", [False, True])
def test_a_run_with_no_lanes_reads_as_recycled_once(tmp_path: Path, exists: bool) -> None:
    folder = tmp_path / RUN
    if exists:
        folder.mkdir()
    page = Page(run_page(folder, RUN))

    assert page.text.count(MISSING) == 1
    assert page.links == []


def test_run_page_from_open_folder_matches_path(run: Path) -> None:
    fd = os.open(run, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        assert run_page(fd, RUN) == run_page(run, RUN)
        assert run_page(fd, RUN) == run_page(run, RUN)
        os.fstat(fd)
    finally:
        os.close(fd)


def test_run_page_with_no_folder_reads_as_recycled_once() -> None:
    page = Page(run_page(None, RUN))

    assert page.text.count(MISSING) == 1
    assert page.links == []


def test_lanes_are_in_numeric_order(tmp_path: Path) -> None:
    for name in ("lane-10", "lane-2", "lane-02", "notes"):
        (tmp_path / name).mkdir()
    text = Page(run_page(tmp_path, RUN)).text

    assert text.count(MISSING) == 2
    assert text.index("Lane 2") < text.index("Lane 10")
    assert "02" not in text and "notes" not in text


def test_untrusted_text_is_escaped(run: Path) -> None:
    hostile = "<script>alert(1)</script>"
    lane = run / "lane-1"
    (lane / RESULT_NAME).write_text(json.dumps({"scenarios": [{"id": hostile, "result": "<b>fail</b>"}]}))
    markup = run_page(run, RUN)
    page = Page(markup)

    assert hostile in page.text and "<b>fail</b>" in page.text
    assert "script" not in page.tags and "b" not in page.tags
    assert hostile not in markup


def test_a_listed_path_that_is_not_utf8_reads_as_recycled(run: Path) -> None:
    lane = run / "lane-2"
    manifest = json.loads((lane / "manifest.json").read_text())
    _rewrite_manifest(lane, [entry["path"] for entry in manifest["files"]] + ["search/\udcff.png"])
    with contextlib.suppress(OSError):
        (lane / "search" / "\udcff.png").write_bytes(PNG)
    markup = run_page(run, RUN)
    page = Page(markup.encode().decode())

    assert page.text.count(MISSING) == 1
    assert "search/\\udcff.png" in page.text
    assert linked_files(page, run) == expected_links(LANES)


def test_a_scenario_that_is_not_utf8_reads_as_an_unreadable_lane(run: Path) -> None:
    (run / "lane-2" / RESULT_NAME).write_text(json.dumps({"scenarios": [{"id": "search\udcff", "result": "pass"}]}))
    page = Page(run_page(run, RUN).encode().decode())

    assert page.text.count(MISSING) == 1
    assert linked_files(page, run) == expected_links({1: LANES[1]})


@pytest.mark.parametrize("name", [RESULT_NAME, "manifest.json"])
@pytest.mark.parametrize("link", [Path.symlink_to, Path.hardlink_to])
def test_linked_lane_metadata_is_unreadable(run: Path, name: str, link: Callable) -> None:
    metadata = run / "lane-2" / name
    fixture = metadata.rename(metadata.with_name("fixture.json"))
    if name == RESULT_NAME:
        fixture.write_text(json.dumps({"scenarios": [{"id": "fixture scenario", "result": "pass"}]}))
    link(metadata, fixture)

    page = Page(run_page(run, RUN))

    assert page.text.count(MISSING) == 1
    assert "fixture scenario" not in page.text
    assert linked_files(page, run) == expected_links({1: LANES[1]})
    assert {item["lane"] for item in visual_media(run, RUN)} == {1}


def test_linked_run_reads_as_missing(run: Path) -> None:
    alias = run.with_name("run-alias")
    alias.symlink_to(run, target_is_directory=True)

    page = Page(run_page(alias, RUN))

    assert page.text.count(MISSING) == 1
    assert page.links == []
    assert visual_media(alias, RUN) == []


@pytest.mark.parametrize("link", [Path.symlink_to, Path.hardlink_to])
def test_linked_image_is_missing_and_siblings_render(run: Path, link: Callable) -> None:
    shot = run / "lane-2" / "search" / "shot.png"
    fixture = shot.rename(shot.with_name("fixture.png"))
    link(shot, fixture)

    page = Page(run_page(run, RUN))

    assert f"search/shot.png: {MISSING}" in page.text
    assert linked_files(page, run) == expected_links(LANES) - {("img", "lane-2/search/shot.png")}
    urls = {item["url"] for item in visual_media(run, RUN)}
    assert f"/qa/runs/{RUN}/lane-2/search/shot.png" not in urls
    assert f"/qa/runs/{RUN}/lane-2/profile/shot.png" in urls


def test_linked_intermediate_directory_hides_only_its_listed_file(run: Path) -> None:
    lane = run / "lane-2"
    (lane / "search" / "alias").symlink_to(lane / "profile", target_is_directory=True)
    relative = "search/alias/shot.png"
    manifest = json.loads((lane / "manifest.json").read_text())
    _rewrite_manifest(lane, [entry["path"] for entry in manifest["files"]] + [relative])

    page = Page(run_page(run, RUN))

    assert f"{relative}: {MISSING}" in page.text
    assert linked_files(page, run) == expected_links(LANES)
    urls = {item["url"] for item in visual_media(run, RUN)}
    assert f"/qa/runs/{RUN}/lane-2/{relative}" not in urls
    assert f"/qa/runs/{RUN}/lane-2/search/shot.png" in urls


STATUSES = {
    "no folder recorded": (None, "reported", None, "none", NO_EVIDENCE),
    "no folder recorded while running": (None, "running", None, "none", PENDING),
    "bucket deleted, files on disk": ("/run", "reported", "files", "present", None),
    "bucket deleted, manifests only": ("/run", "reported", "manifests", "manifests", MANIFESTS_ONLY),
    "cancelled, folder gone": ("/run", "cancelled", "missing", "none", NO_EVIDENCE),
    "queued, folder gone": ("/run", "queued", "missing", "none", PENDING),
    "reported, folder gone": ("/run", "reported", "missing", "pruned", PRUNED),
    "folder unreadable": ("/run", "reported", None, "present", None),
}


@pytest.mark.parametrize("folder, state, local, status, notice", STATUSES.values(), ids=STATUSES)
def test_evidence_status_follows_the_local_folder(
    folder: str | None, state: str, local: str | None, status: str, notice: str | None
) -> None:
    assert evidence_status(folder, state, local) == status
    assert evidence_notice(evidence_status(folder, state, local), state) == notice


def _manifests_beside_linked_shot(run: Path) -> None:
    strip_to_manifests(run)
    (run / "lane-1" / "login").mkdir()
    os.link(run / "lane-1" / RESULT_NAME, run / "lane-1" / "login" / "shot.png")


SHAPES: dict[str, tuple[Callable[[Path], object], str]] = {
    "files on disk": (lambda run: None, "files"),
    "manifests only": (strip_to_manifests, "manifests"),
    "manifests beside a symlinked shot": (
        lambda run: (strip_to_manifests(run), (run / "lane-1" / "shot.png").symlink_to(run / "lane-1" / RESULT_NAME)),
        "manifests",
    ),
    "manifests beside a hard-linked shot": (_manifests_beside_linked_shot, "manifests"),
    "empty folder": (lambda run: [shutil.rmtree(lane) for lane in list(run.iterdir())], "missing"),
    "folder gone": (shutil.rmtree, "missing"),
}


@pytest.mark.parametrize("shape, local", SHAPES.values(), ids=SHAPES)
def test_local_evidence_reads_what_survives_on_disk(tmp_path: Path, shape: Callable[[Path], object], local: str) -> None:
    root = tmp_path.resolve()
    run = collect_run(root)
    shape(run)

    assert local_presence(root, RUN, str(run)) == local
    if run.exists():
        fd = os.open(run, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            assert local_evidence(fd) == local
        finally:
            os.close(fd)
    else:
        assert local_evidence(None) == "missing"


def test_local_presence_is_unknown_when_it_cannot_look(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    run = collect_run(root)

    assert local_presence(root, RUN, None) is None
    assert local_presence(root / "gone", RUN, str(run)) is None
    assert local_presence(root, RUN, str(tmp_path / "elsewhere" / RUN)) is None
    assert evidence_status(str(run), "reported", None) == "present"
