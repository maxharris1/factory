from __future__ import annotations

import json
import os
import re
import sqlite3
import subprocess
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, NamedTuple

from lib import epoch, eval_report, post_ship, report_measures, types
from lib.handoff import HEAD_SHA
from lib.redact import redact

LABELS = frozenset({"positive", "negative"})
POSITIVE_SOURCES = frozenset({"revert", "main-fix", "regression-fix"})
SOURCES = POSITIVE_SOURCES | {"overruled-false-positive", "clean-shipped"}
RATIOS = ("recall", "precision", "f1", "fp_rate")


class EvalCorpusError(Exception):
    pass


def _source(outcome: post_ship.Outcome, overruled: bool, cutoff: float) -> str | None:
    if outcome.revert:
        return "revert"
    if outcome.main_break:
        return "main-fix"
    if outcome.regressed:
        return "regression-fix"
    if outcome.settled_at > cutoff:
        return None
    return "overruled-false-positive" if overruled else "clean-shipped"


def _overruled(connection: sqlite3.Connection, schema: post_ship.Schema) -> set[post_ship.Key]:
    if not {"repo", "ticket_id", "outcome"} <= schema.get("review_events", set()):
        return set()
    return {
        (repo, str(ticket))
        for repo, ticket in connection.execute(
            "SELECT lower(repo), ticket_id FROM review_events WHERE outcome = 'overruled-finding'"
        )
    }


def _titles(connection: sqlite3.Connection, schema: post_ship.Schema) -> dict[post_ship.Key, str]:
    if not {"repo", "ticket_id", "title"} <= schema.get("feeder_items", set()):
        return {}
    return {
        (repo, str(ticket)): title or ""
        for repo, ticket, title in connection.execute(
            "SELECT lower(repo), ticket_id, min(title) FROM feeder_items "
            "WHERE ticket_id IS NOT NULL GROUP BY lower(repo), ticket_id"
        )
    }


def _git_show(repo: Path, head: str) -> tuple[str, list[str]] | None:
    try:
        result = subprocess.run(
            ["git", "-C", str(repo), "show", "-z", "--no-renames", "--name-only", "--format=%s", head],
            capture_output=True,
            env={**os.environ, "GIT_OPTIONAL_LOCKS": "0"},
            check=False,
        )
    except OSError:
        return None
    if result.returncode != 0:
        return None
    subject, _, names = result.stdout.decode("utf-8", errors="replace").partition("\0")
    files = names.removeprefix("\n").split("\0")
    return subject, sorted(redact(name) for name in files if name)


class _Commit(NamedTuple):
    sha: str
    at: float
    subject: str
    body: str
    files: frozenset[str]


_REVERTS = re.compile(r"This reverts commit ([0-9a-f]{7,40})", re.IGNORECASE)
_SQUASH = re.compile(r"\(#([1-9][0-9]*)\)\s*$")


def _git_log(repo: Path, since: float, until: float) -> list[_Commit]:
    try:
        result = subprocess.run(
            [
                "git", "-C", str(repo), "log", "-z", "--no-renames", "--name-only",
                "--format=%x1e%H%x1f%ct%x1f%s%x1f%b", f"--since=@{int(since)}", f"--until=@{int(until)}", "HEAD",
            ],
            capture_output=True,
            env={**os.environ, "GIT_OPTIONAL_LOCKS": "0"},
            check=False,
        )
    except OSError:
        return []
    if result.returncode != 0:
        return []
    commits = []
    for chunk in result.stdout.decode("utf-8", errors="replace").split("\x1e")[1:]:
        header, _, names = chunk.partition("\0")
        sha, at, subject, body = header.split("\x1f", 3)
        files = frozenset(name for name in names.removeprefix("\n").split("\0") if name)
        commits.append(_Commit(sha.lower(), float(at), subject, body, files))
    return commits


_REMOTE = re.compile(r"github\.com[:/]+([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+?)(?:\.git)?/?$")


def _git(repo: Path, *args: str, stdin: bytes = b"") -> str:
    try:
        result = subprocess.run(
            ["git", "-C", str(repo), *args],
            input=stdin,
            capture_output=True,
            env={**os.environ, "GIT_OPTIONAL_LOCKS": "0"},
            check=False,
        )
    except OSError:
        return ""
    return result.stdout.decode("utf-8", errors="replace")


def _head_slug(repo: Path) -> str | None:
    remotes = {
        name.removeprefix("remote.").removesuffix(".url"): match.group(1).lower()
        for line in _git(repo, "config", "--get-regexp", r"^remote\..*\.url$").splitlines()
        for name, _, url in [line.partition(" ")]
        if (match := _REMOTE.search(url.strip()))
    }
    branch = _git(repo, "symbolic-ref", "-q", "--short", "HEAD").strip()
    tracked = _git(repo, "config", "--get", f"branch.{branch}.remote").strip() if branch else ""
    for name in (tracked, "origin"):
        if name in remotes:
            return remotes[name]
    return next(iter(remotes.values())) if len(remotes) == 1 else None


def _repo_slugs(repo: Path, ships: dict[post_ship.Key, float], heads: dict[post_ship.Key, str]) -> set[str]:
    slugs = {key[0] for key in ships}
    if (slug := _head_slug(repo)) is not None:
        return slugs & {slug}
    if len(slugs) <= 1:
        return slugs
    keys = [key for key in ships if HEAD_SHA.fullmatch(heads.get(key, "").lower())]
    wanted = "".join(f"{heads[key].lower()}\n" for key in keys).encode()
    found = _git(repo, "cat-file", "--batch-check=%(objecttype)", stdin=wanted).splitlines()
    return {key[0] for key, kind in zip(keys, found) if kind == "commit"}


def _git_regressions(
    repo: Path,
    ships: dict[post_ship.Key, float],
    heads: dict[post_ship.Key, str],
    refs: dict[post_ship.Key, set[str]],
    since: float,
    until: float,
) -> dict[post_ship.Key, bool]:
    commits = _git_log(repo, since, until + post_ship.OBSERVED_SECONDS)
    by_sha = {commit.sha: commit for commit in commits}
    squashes: dict[str, list[_Commit]] = {}
    for commit in commits:
        if match := _SQUASH.search(commit.subject):
            squashes.setdefault(match.group(1), []).append(commit)
    slugs = _repo_slugs(repo, ships, heads)
    shipped: dict[post_ship.Key, _Commit] = {}
    for key, ship_at in ships.items():
        if heads.get(key, "").lower() in by_sha:
            shipped[key] = by_sha[heads[key].lower()]
            continue
        candidates = [
            commit
            for ref in refs[key]
            for commit in squashes.get(ref, [])
            if key[0] in slugs and abs(commit.at - ship_at) <= post_ship.MAIN_BREAK_SECONDS
        ]
        if candidates:
            shipped[key] = min(candidates, key=lambda commit: abs(commit.at - ship_at))
    shipped_shas = {commit.sha for commit in shipped.values()}
    reverts: dict[post_ship.Key, bool] = {}
    for commit in commits:
        subject = commit.subject.strip()
        in_window = [
            (ship.at, key)
            for key, ship in shipped.items()
            if ship.at < commit.at <= ship.at + post_ship.OBSERVED_SECONDS
        ]
        if subject.lower().startswith("revert"):
            reverted = [sha.lower() for sha in _REVERTS.findall(commit.body)]
            for _, key in in_window:
                ship = shipped[key]
                if reverted:
                    named = {ship.sha, heads.get(key, "").lower()}
                    matched = any(sha.startswith(prefix) for sha in named if sha for prefix in reverted)
                else:
                    matched = f'"{ship.subject.strip()}"' in subject or bool(
                        refs[key] & post_ship._references(subject, key[0])
                    )
                if matched:
                    reverts[key] = True
        elif subject.lower().startswith(("fix(", "fix:")) and commit.sha not in shipped_shas:
            sources = {path for path in commit.files if post_ship._is_source(path)}
            overlapping = [(at, key) for at, key in in_window if sources & shipped[key].files]
            if overlapping:
                reverts.setdefault(max(overlapping)[1], False)
    return reverts


def export_records(
    db: Path, since: str | None = None, until: str | None = None, git_repo: Path | None = None
) -> list[dict]:
    window = eval_report.metric_window(since, until)
    with closing(eval_report.open_snapshot(db)) as connection:
        epoch.register(connection)
        schema = report_measures.snapshot_schema(connection)
        if not schema.keys() & {"feeder_items", "feeder_main_fix", "shipped_outcomes", "review_events"}:
            return []
        moves = report_measures.ticket_moves(connection, schema)
        all_ships = report_measures.ship_times(moves)
        ships = {key: at for key, at in all_ships.items() if window.contains(at)}
        if not ships:
            return []
        cutoff = window.until if window.until is not None else max(rows[-1][1] for rows in moves.values())
        heads = post_ship.merged_heads(connection, schema)
        outcomes = [
            outcome
            for outcome in post_ship.outcomes(connection, schema, all_ships, heads=heads)
            if outcome.key in ships
        ]
        overruled = _overruled(connection, schema)
        titles = _titles(connection, schema)
        tickets = post_ship.feeder_tickets(connection, schema)

    if git_repo is not None:
        refs = {key: post_ship.own_refs(key, tickets.get(key)) for key in all_ships}
        mined = _git_regressions(
            git_repo,
            all_ships,
            heads,
            refs,
            min(ships.values()) - post_ship.OBSERVED_SECONDS,
            max(ships.values()),
        )
        outcomes = [
            outcome._replace(regressed=True, revert=outcome.revert or mined[outcome.key])
            if outcome.key in mined
            else outcome
            for outcome in outcomes
        ]
    records = []
    for outcome in sorted(outcomes, key=lambda item: item.key):
        source = _source(outcome, outcome.key in overruled, cutoff)
        if source is None:
            continue
        repo, ticket = outcome.key
        try:
            types.repo_slug(repo)
            types.ticket_id(ticket)
        except ValueError:
            raise EvalCorpusError("invalid repository or ticket id in snapshot") from None
        merged = heads.get(outcome.key, "")
        head = merged if HEAD_SHA.fullmatch(merged.lower()) else None
        files: list[str] = []
        summary = redact(titles.get(outcome.key, ""))
        shown = _git_show(git_repo, head.lower()) if git_repo is not None and head else None
        if shown is not None:
            subject, files = shown
            summary = summary or redact(subject)
        records.append(
            {
                "id": f"{repo}#{ticket}",
                "repo": repo,
                "ticket_id": ticket,
                "head": head,
                "label": "positive" if source in POSITIVE_SOURCES else "negative",
                "source": source,
                "files": files,
                "summary": summary,
            }
        )
    return records


def export(db: Path, out: Path, since: str | None, until: str | None, repo: Path | None = None) -> None:
    records = export_records(db, since, until, repo)
    if out.exists() and out.samefile(db):
        raise EvalCorpusError("--out must differ from --db")
    with out.open("w", encoding="utf-8", newline="\n") as handle:
        for record in records:
            handle.write(json.dumps(record, sort_keys=True, separators=(",", ":")) + "\n")


@dataclass(frozen=True)
class Score:
    tp: int
    fp: int
    tn: int
    fn: int
    recall: float | None
    precision: float | None
    f1: float | None
    fp_rate: float | None
    missing: tuple[str, ...]
    extra: tuple[str, ...]

    @property
    def total(self) -> int:
        return self.tp + self.fp + self.tn + self.fn


def read_jsonl(path: Path, kind: Literal["corpus", "predictions"]) -> dict[str, dict]:
    try:
        data = path.read_bytes()
    except OSError as exc:
        raise EvalCorpusError(f"{path}: {exc}") from exc
    lines = data.split(b"\n")
    while lines and not lines[-1].strip():
        lines.pop()
    records: dict[str, dict] = {}
    for number, line in enumerate(lines, start=1):
        try:
            record = _record(line, kind, records)
        except ValueError as exc:
            raise EvalCorpusError(f"{path}:{number}: {exc}") from None
        records[record["id"]] = record
    return records


def _reject_constant(name: str) -> None:
    raise ValueError(f"{name} is not valid JSON")


def _record(raw: bytes, kind: str, seen: dict[str, dict]) -> dict:
    try:
        line = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError(f"not UTF-8: {exc.reason} at byte {exc.start}") from None
    try:
        record = json.loads(line, parse_constant=_reject_constant)
    except json.JSONDecodeError as exc:
        raise ValueError(f"bad JSON: {exc.msg}") from None
    except ValueError as exc:
        raise ValueError(f"bad JSON: {exc}") from None
    except RecursionError:
        raise ValueError("bad JSON: nested too deeply") from None
    if not isinstance(record, dict):
        raise ValueError("not a JSON object")
    if not isinstance(record.get("id"), str):
        raise ValueError("missing or non-string id")
    if not _encodable(record["id"]):
        raise ValueError("id is not valid Unicode")
    if record["id"] in seen:
        raise ValueError(f"duplicate id {record['id']!r}")
    if kind == "predictions":
        if not isinstance(record.get("flagged"), bool):
            raise ValueError("flagged must be true or false")
    elif not _member(record.get("label"), LABELS):
        raise ValueError(f"label must be one of {', '.join(sorted(LABELS))}")
    elif not _member(record.get("source"), SOURCES):
        raise ValueError(f"source must be one of {', '.join(sorted(SOURCES))}")
    return record


def _encodable(text: str) -> bool:
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def _member(value: object, allowed: frozenset[str]) -> bool:
    return isinstance(value, str) and value in allowed


def score(corpus: dict[str, dict], predictions: dict[str, dict]) -> Score:
    tp = fp = tn = fn = 0
    for id_, record in corpus.items():
        flagged = predictions.get(id_, {}).get("flagged", False)
        positive = record["label"] == "positive"
        if positive and flagged:
            tp += 1
        elif positive:
            fn += 1
        elif flagged:
            fp += 1
        else:
            tn += 1
    recall = _ratio(tp, tp + fn)
    precision = _ratio(tp, tp + fp)
    f1 = None
    if recall is not None and precision is not None and recall + precision > 0:
        f1 = 2 * recall * precision / (recall + precision)
    return Score(
        tp=tp,
        fp=fp,
        tn=tn,
        fn=fn,
        recall=_round(recall),
        precision=_round(precision),
        f1=_round(f1),
        fp_rate=_round(_ratio(fp, fp + tn)),
        missing=tuple(sorted(corpus.keys() - predictions.keys())),
        extra=tuple(sorted(predictions.keys() - corpus.keys())),
    )


def _ratio(numerator: int, denominator: int) -> float | None:
    return numerator / denominator if denominator else None


def _round(value: float | None) -> float | None:
    return None if value is None else round(value, 4)


def check(result: Score, min_recall: float | None, max_fp_rate: float | None) -> list[str]:
    failures = []
    if min_recall is not None and (result.recall is None or result.recall < min_recall):
        failures.append(f"recall {_text(result.recall)} is below --min-recall {min_recall}")
    if max_fp_rate is not None and (result.fp_rate is None or result.fp_rate > max_fp_rate):
        failures.append(f"fp_rate {_text(result.fp_rate)} is above --max-fp-rate {max_fp_rate}")
    return failures


def render_score(result: Score) -> str:
    lines = [f"{name}: {getattr(result, name)}" for name in ("total", "tp", "fp", "tn", "fn")]
    lines += [f"{name}: {_text(getattr(result, name))}" for name in RATIOS]
    lines.append(f"missing: {', '.join(result.missing) or 'none'}")
    lines.append(f"extra: {', '.join(result.extra) or 'none'}")
    return "\n".join(lines) + "\n"


def render_score_json(
    result: Score, min_recall: float | None, max_fp_rate: float | None, passed: bool
) -> str:
    payload = {
        "total": result.total,
        "tp": result.tp,
        "fp": result.fp,
        "tn": result.tn,
        "fn": result.fn,
        **{name: getattr(result, name) for name in RATIOS},
        "missing": list(result.missing),
        "extra": list(result.extra),
        "thresholds": {"min_recall": min_recall, "max_fp_rate": max_fp_rate},
        "passed": passed,
    }
    return json.dumps(payload, sort_keys=True) + "\n"


def _text(value: float | None) -> str:
    return "n/a" if value is None else f"{value:.4f}"
