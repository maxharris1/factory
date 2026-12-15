from __future__ import annotations

import json
import math
import os
import re
import sqlite3
import subprocess
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal, NamedTuple

from lib import epoch, eval_report, exposure, post_ship, report_measures, types
from lib.handoff import HEAD_SHA
from lib.redact import redact
from lib.schema import HARNESSES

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



BASELINE_REVISION = "1f05a0da589bd2fe1de0247a6b6f2e7caa01f91f"
ADJUDICATION = "post-ship follow-ups, main fixes, shipped_outcomes and overruled review findings"
INCLUSION = (
    "first merged or done transition (handed-off on aut0-code/aut0) inside the window and at or before the cutoff",
    "split parents and abandoned feeder items are administrative closures, not delivery",
    "outcome evidence and QA results after the cutoff are ignored; inputs are taken at or before the ship",
    "revision is the merged head only when the ship is the merge; work type and risk only when the feeder "
    "row was last refreshed by the ship; otherwise unknown",
    "an outcome not settled by the cutoff is unknown (immature); with no feeder observation of its project after "
    "it settled and at or before the cutoff, unknown (missing); a regression known only from a recorded outcome, "
    "follow-up or main-fix head not dated at or before the cutoff makes it unknown (undated)",
    "a feeder row last refreshed after the cutoff has an unknown title, kind and touches, so an outcome it could settle "
    "as a follow-up or as a closer file overlap is unknown (undated)",
)
_EXPOSURE = ("factory_revision", "skills_lock_sha", "brief_template_hash")
_ATTEMPT_EXPOSURE = ("harness", "model", *_EXPOSURE)
_DIGEST = re.compile(r"[0-9a-f]{7,64}")


class _Ticket(NamedTuple):
    state: str
    work_type: str
    risk: str
    seen_at: float | None


def _iso(at: float) -> str:
    return datetime.fromtimestamp(at, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _tickets(connection: sqlite3.Connection, schema: post_ship.Schema) -> dict[post_ship.Key, _Ticket]:
    columns = schema.get("feeder_items", set())
    if not {"repo", "ticket_id", "state", "bug", "risk"} <= columns:
        return {}
    seen_at = "epoch(seen_at)" if "seen_at" in columns else "NULL"
    return {
        (repo, str(ticket)): _Ticket(state, "bug-fix" if bug else "feature", risk or post_ship.UNKNOWN, seen)
        for repo, ticket, state, bug, risk, seen in connection.execute(
            f"SELECT lower(repo), ticket_id, state, bug, risk, {seen_at} FROM feeder_items "
            "WHERE ticket_id IS NOT NULL ORDER BY issue DESC"
        )
    }


def _cohort_source(outcome: post_ship.Outcome, overruled: bool, cutoff: float, observed: float) -> str:
    if outcome.regressed:
        return "revert" if outcome.revert else "main-fix" if outcome.main_break else "regression-fix"
    if outcome.settled_at > cutoff:
        return "immature"
    if outcome.undated:
        return "undated"
    if observed < outcome.settled_at:
        return "missing"
    return "overruled-false-positive" if overruled else "clean-shipped"


def _fingerprint(values: list) -> dict[str, str]:
    return {
        name: value if isinstance(value, str) and _DIGEST.fullmatch(value) else post_ship.UNKNOWN
        for name, value in zip(_EXPOSURE, values)
    }


def _exposures(
    connection: sqlite3.Connection, schema: post_ship.Schema, ships: dict[post_ship.Key, float]
) -> dict[post_ship.Key, dict[str, str]]:
    if not {"id", "repo", "ticket_id"} <= schema.get("jobs", set()) or not {
        "job_id", "recorded_at", *_EXPOSURE
    } <= eval_report._columns(connection, "job_exposure"):
        return {}
    found: dict[post_ship.Key, dict[str, str]] = {}
    for repo, ticket, at, *values in connection.execute(
        f"SELECT lower(j.repo), j.ticket_id, epoch(e.recorded_at), {', '.join(f'e.{name}' for name in _EXPOSURE)} "
        "FROM job_exposure AS e JOIN jobs AS j ON j.id = e.job_id ORDER BY epoch(e.recorded_at), e.job_id"
    ):
        key = (repo, str(ticket))
        if key in ships and key not in found and at is not None and at <= ships[key]:
            found[key] = _fingerprint(values)
    return found


def _attempts(
    connection: sqlite3.Connection, schema: post_ship.Schema, ships: dict[post_ship.Key, float], repo: str
) -> dict[post_ship.Key, list[dict]]:
    jobs = schema.get("jobs", set())
    if not {"id", "repo", "ticket_id", "action"} <= jobs:
        return {}
    columns = eval_report._columns(connection, "job_exposure")
    join = ""
    if {"job_id", "recorded_at"} <= columns:
        join = "LEFT JOIN job_exposure e ON e.job_id = j.id"
    fields = ", ".join(f"e.{name}" if join and name in columns else "NULL" for name in _ATTEMPT_EXPOSURE)
    recorded = "epoch(e.recorded_at)" if join else "NULL"
    created = "epoch(j.created_at)" if "created_at" in jobs else "NULL"
    number = "j.attempt" if "attempt" in jobs else "NULL"
    found: dict[post_ship.Key, list[dict]] = {}
    for ticket, job, role, attempt, queued, at, harness, model, *values in connection.execute(
        f"SELECT j.ticket_id, j.id, j.action, {number}, {created}, {recorded}, {fields} "
        f"FROM jobs j {join} WHERE lower(j.repo) = ? AND j.action IN ('plan', 'build', 'review', 'fix') "
        f"ORDER BY coalesce({created}, {recorded}), j.id",
        (repo,),
    ):
        key = (repo, str(ticket))
        if key not in ships or (queued is None and at is None):
            continue
        if any(t is not None and t > ships[key] for t in (queued, at)):
            continue
        try:
            job_id = types.job_id(str(job))
        except ValueError:
            job_id = post_ship.UNKNOWN
        if at is None:
            harness = model = None
            values = [None] * len(_EXPOSURE)
        model = exposure.reported_model(model)
        if model is None or "/" in model or "@" in model or redact(model) != model:
            model = post_ship.UNKNOWN
        found.setdefault(key, []).append({
            "job_id": job_id,
            "role": role,
            "attempt": attempt if isinstance(attempt, int) and attempt > 0 else post_ship.UNKNOWN,
            "harness": harness if harness in HARNESSES else post_ship.UNKNOWN,
            "model": model,
            **_fingerprint(values),
        })
    return found


def _exposure_coverage(records: list[dict]) -> dict[str, int]:
    total_attempts = unknown_attempts = unknown_tickets = 0
    for record in records:
        attempts = record["attempts"]
        missing = sum(any(row[name] == post_ship.UNKNOWN for name in _ATTEMPT_EXPOSURE) for row in attempts)
        total_attempts += len(attempts)
        unknown_attempts += missing
        unknown_tickets += int(not attempts or missing > 0)
    return {
        "total_tickets": len(records), "unknown_tickets": unknown_tickets,
        "total_attempts": total_attempts, "unknown_attempts": unknown_attempts,
    }


def _qa_results(
    connection: sqlite3.Connection, ships: dict[post_ship.Key, float]
) -> dict[post_ship.Key, list[str]]:
    if not {"repo", "ticket_id", "state", "result", "finished_at"} <= eval_report._columns(connection, "qa_runs"):
        return {}
    results: dict[post_ship.Key, list[str]] = {}
    for repo, ticket, result, at in connection.execute(
        "SELECT lower(repo), ticket_id, result, finished_at FROM qa_runs "
        "WHERE state = 'reported' AND finished_at IS NOT NULL ORDER BY finished_at, rowid"
    ):
        key = (repo, str(ticket))
        if key in ships and at <= ships[key] and result in eval_report.QA_RESULTS:
            results.setdefault(key, []).append(result)
    return results


def _standalone_snapshot(db: Path) -> sqlite3.Connection:
    path = db.resolve()
    wal = Path(f"{path}-wal")
    if wal.exists() and wal.stat().st_size:
        raise EvalCorpusError("--attempts-for needs a standalone snapshot without a pending WAL")
    return sqlite3.connect(f"{path.as_uri()}?mode=ro&immutable=1", uri=True)


def cohort(
    db: Path, since: str | None = None, until: str | None = None, cutoff: str | None = None,
    *, attempts_for: str | None = None, until_exclusive: bool = False,
) -> dict:
    window = eval_report.metric_window(since, until, until_exclusive=until_exclusive)
    if attempts_for is not None:
        try:
            attempts_for = types.repo_slug(attempts_for).lower()
        except ValueError:
            raise EvalCorpusError("--attempts-for requires OWNER/REPO") from None
    snapshot = _standalone_snapshot(db) if attempts_for is not None else eval_report.open_snapshot(db)
    with closing(snapshot) as connection:
        epoch.register(connection)
        schema = report_measures.snapshot_schema(connection)
        moves = report_measures.ticket_moves(connection, schema)
        if attempts_for is not None:
            moves = {key: rows for key, rows in moves.items() if key[0] == attempts_for}
        if (bound := eval_report._bound(cutoff, "--cutoff")) is not None:
            end = bound.timestamp()
            if window.until is not None and end < window.until:
                raise EvalCorpusError("--cutoff must not be before --until")
        elif window.until is not None:
            end = window.until
        else:
            last = max((rows[-1][1] for rows in moves.values()), default=None)
            end = -math.inf if last is None else math.ceil(last)
        all_ships = report_measures.ship_times(moves)
        tickets = _tickets(connection, schema)
        ships = {
            key: at
            for key, at in all_ships.items()
            if window.contains(at)
            and at <= end
            and (key not in tickets or tickets[key].state not in report_measures.ADMINISTRATIVE)
        }
        merged_at, heads = report_measures.merged_heads_at(connection, schema, moves, end)
        outcomes = {
            outcome.key: outcome
            for outcome in post_ship.outcomes(connection, schema, all_ships, heads=heads, until=end)
        }
        overruled = _overruled(connection, schema)
        observed = report_measures.observed_through(connection, schema, end)
        exposures = _exposures(connection, schema, ships)
        attempts = _attempts(connection, schema, ships, attempts_for) if attempts_for is not None else None
        qa = _qa_results(connection, ships)
    unknown_exposure = dict.fromkeys(_EXPOSURE, post_ship.UNKNOWN)
    records = []
    for key in sorted(ships):
        repo, ticket = key
        try:
            types.repo_slug(repo)
            types.ticket_id(ticket)
        except ValueError:
            raise EvalCorpusError("invalid repository or ticket id in snapshot") from None
        source = _cohort_source(outcomes[key], key in overruled, end, observed.get(repo, -math.inf))
        merged = heads.get(key, "") if merged_at.get(key) == ships[key] else ""
        found = tickets.get(key)
        if found is not None and (found.seen_at is None or found.seen_at > ships[key]):
            found = found._replace(work_type=post_ship.UNKNOWN, risk=post_ship.UNKNOWN)
        inputs: dict[str, object] = {
            "work_type": found.work_type if found else post_ship.UNKNOWN,
            "risk": found.risk if found else post_ship.UNKNOWN,
            **exposures.get(key, unknown_exposure),
        }
        if attempts is not None:
            inputs["attempts"] = attempts.get(key, [])
            if inputs["risk"] not in ("low", "medium", "high"):
                inputs["risk"] = post_ship.UNKNOWN
        records.append(
            {
                "id": f"{repo}#{ticket}",
                "project": repo,
                "ticket_id": ticket,
                **inputs,
                "revision": merged.lower() if HEAD_SHA.fullmatch(merged.lower()) else None,
                "shipped_at": _iso(ships[key]),
                "qa": qa.get(key, []),
                "label": (
                    post_ship.UNKNOWN
                    if source in ("immature", "missing", "undated")
                    else "positive" if source in POSITIVE_SOURCES else "negative"
                ),
                "source": source,
            }
        )
    frozen = {
        "baseline_revision": BASELINE_REVISION,
        "since": None if window.since is None else _iso(window.since),
        "until": None if window.until is None else _iso(window.until),
        "cutoff": _iso(end) if math.isfinite(end) else None,
        "maturity_seconds": post_ship.OBSERVED_SECONDS,
        "adjudication": ADJUDICATION,
        "inclusion": list(INCLUSION),
        "records": records,
    }
    if attempts is not None:
        frozen["exposure_coverage"] = _exposure_coverage(records)
        frozen["inclusion"].append(
            "plan, build, review and fix attempts are ordered by creation time (recording time if unavailable) "
            "and job id. A missing harness, model or fingerprint field makes exposure unknown for the attempt "
            "and its ticket. Tickets without attempts count as unknown."
        )
    return frozen


def export_cohort(
    db: Path, out: Path, since: str | None, until: str | None, cutoff: str | None,
    *, attempts_for: str | None = None,
) -> None:
    frozen = cohort(db, since, until, cutoff, attempts_for=attempts_for)
    if out.exists() and out.samefile(db):
        raise EvalCorpusError("--out must differ from --db")
    out.write_text(json.dumps(frozen, sort_keys=True, indent=2) + "\n", encoding="utf-8", newline="\n")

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
