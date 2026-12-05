from __future__ import annotations

import html
import json
import os
import re
import stat
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager, nullcontext
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal
from urllib.parse import quote

Kind = Literal["image", "video", "file", "missing"]

MISSING = "evidence recycled or missing"
NO_EVIDENCE = "No evidence captured for this run."
PRUNED = "Evidence pruned for this run."
_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
_FILE_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
_LANE = re.compile(r"lane-[1-9][0-9]*")
_KINDS: dict[str, Kind] = {
    **dict.fromkeys((".png", ".jpg", ".jpeg", ".webp"), "image"),
    **dict.fromkeys((".webm", ".mp4"), "video"),
}
_RENDER: dict[Kind, Callable[[str, str], str]] = {
    "image": lambda href, name: f'<img src="{href}" alt="{name}">',
    "video": lambda href, name: f'<video controls src="{href}"></video>',
    "file": lambda href, name: f'<a href="{href}">{name}</a>',
    "missing": lambda _href, name: f'<p class="missing">{name}: {MISSING}</p>',
}
_CSS = (
    "body{font:14px/1.5 system-ui,sans-serif;margin:2em;background:#1a1b26;color:#c0caf5}"
    "a{color:#7dcfff}img,video{display:block;max-width:100%;margin:.5em 0}"
    ".missing{color:#ff9e64}.result{color:#a9b1d6;font-weight:normal}"
)


@dataclass(frozen=True)
class Evidence:
    path: str
    kind: Kind


@dataclass(frozen=True)
class Scenario:
    id: str
    result: str
    evidence: tuple[Evidence, ...]


@dataclass(frozen=True)
class Lane:
    n: int
    scenarios: tuple[Scenario, ...] | None


def run_page(run_folder: Path | int | None, run_id: str) -> str:
    """An int is a run-folder fd the caller opened and still owns; None renders no folder."""
    title = html.escape(f"QA run {run_id}")
    lanes = "".join(_lane_html(lane, run_id) for lane in _lanes(run_folder))
    body = lanes or f'<p class="missing">{MISSING}</p>'
    return _page(title, f"<h1>{title}</h1>{body}")


def status_page(run_id: str, message: str) -> str:
    return _page(html.escape(f"QA run {run_id}"), f"<p>{html.escape(message)}</p>")


def _page(title: str, body: str) -> str:
    return (
        f'<!doctype html><html lang="en"><head><meta charset="utf-8"><title>{title}</title>'
        f"<style>{_CSS}</style></head><body>{body}</body></html>\n"
    )


def visual_media(run_folder: Path, run_id: str, *, limit: int = 24) -> list[dict[str, object]]:
    """Safe, symlink-checked list of inline screenshot/video URLs for a QA run.

    Each entry points to the existing `/qa/runs/<run_id>/lane-<n>/<path>` route
    served by `deploy/factory-dashboard-http.py`.
    """
    media: list[dict[str, object]] = []
    if limit <= 0:
        return media
    encoded_run = quote(run_id, safe="")
    for lane in _lanes(run_folder):
        if lane.scenarios is None:
            continue
        for scenario in lane.scenarios:
            for item in scenario.evidence:
                if item.kind not in ("image", "video"):
                    continue
                encoded_path = "/".join(quote(part, safe="") for part in item.path.split("/"))
                media.append(
                    {
                        "url": f"/qa/runs/{encoded_run}/lane-{lane.n}/{encoded_path}",
                        "kind": item.kind,
                        "path": item.path,
                        "scenario": scenario.id,
                        "result": scenario.result,
                        "lane": lane.n,
                    }
                )
                if len(media) >= limit:
                    return media
    return media


@contextmanager
def _directory(path: Path | str, parent: int | None = None) -> Iterator[int]:
    fd = os.open(path, _DIR_FLAGS, dir_fd=parent)
    try:
        yield fd
    finally:
        os.close(fd)


@contextmanager
def _regular_file(parent: int, parts: list[str]) -> Iterator[int]:
    with ExitStack() as stack:
        for part in parts[:-1]:
            parent = stack.enter_context(_directory(part, parent))
        fd = os.open(parts[-1], _FILE_FLAGS, dir_fd=parent)
        stack.callback(os.close, fd)
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise OSError("expected a singly linked regular evidence file")
        yield fd


def _read_json(lane_fd: int, name: str) -> Any:
    with _regular_file(lane_fd, [name]) as fd, open(fd, "rb", closefd=False) as stream:
        return json.load(stream)


def _lanes(run_folder: Path | int | None) -> list[Lane]:
    if run_folder is None:
        return []
    try:
        with nullcontext(run_folder) if isinstance(run_folder, int) else _directory(run_folder) as run_fd:
            with os.scandir(run_fd) as entries:
                numbers = sorted(
                    int(entry.name[len("lane-"):])
                    for entry in entries
                    if _LANE.fullmatch(entry.name) and entry.is_dir(follow_symlinks=False)
                )
            return [_read_lane(run_fd, n) for n in numbers]
    except OSError:
        return []


def _read_lane(run_fd: int, n: int) -> Lane:
    try:
        with _directory(f"lane-{n}", run_fd) as lane_fd:
            result = _read_json(lane_fd, "result.json")
            manifest = _read_json(lane_fd, "manifest.json")
            scenarios = [(item["id"], item["result"]) for item in result["scenarios"]]
            paths = [entry["path"] for entry in manifest["files"]]
            texts = [text for pair in scenarios for text in pair]
            if not all(isinstance(text, str) for text in (*paths, *texts)) or not all(map(_utf8, texts)):
                return Lane(n, None)
            evidence = [_evidence(lane_fd, path) for path in paths]
    except (OSError, ValueError, RecursionError, TypeError, KeyError):
        return Lane(n, None)
    return Lane(n, tuple(
        Scenario(id, result, tuple(item for item in evidence if item.path.startswith(f"{id}/")))
        for id, result in scenarios
    ))


def _evidence(lane_fd: int, path: str) -> Evidence:
    parts = path.split("/")
    if not _utf8(path) or "\x00" in path or any(not part or part.startswith(".") for part in parts):
        return Evidence(path.encode("utf-8", "backslashreplace").decode(), "missing")
    try:
        with _regular_file(lane_fd, parts):
            return Evidence(path, _KINDS.get(os.path.splitext(path)[1].lower(), "file"))
    except OSError:
        return Evidence(path, "missing")


def _utf8(text: str) -> bool:
    try:
        text.encode()
    except UnicodeEncodeError:
        return False
    return True


def _lane_html(lane: Lane, run_id: str) -> str:
    heading = f"<h2>Lane {lane.n}</h2>"
    if lane.scenarios is None:
        return f'<section>{heading}<p class="missing">{MISSING}</p></section>'
    base = f"{quote(run_id, safe='')}/lane-{lane.n}"
    return f"<section>{heading}{''.join(_scenario_html(scenario, base) for scenario in lane.scenarios)}</section>"


def _scenario_html(scenario: Scenario, base: str) -> str:
    items = "".join(
        _RENDER[item.kind](
            html.escape("/".join((base, *(quote(part, safe="") for part in item.path.split("/"))))),
            html.escape(item.path),
        )
        for item in scenario.evidence
    )
    return (
        f"<article><h3>{html.escape(scenario.id)} "
        f'<span class="result">{html.escape(scenario.result)}</span></h3>{items}</article>'
    )
