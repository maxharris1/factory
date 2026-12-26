"""Back up the dispatcher database from the poll loop, and restore it (#66).

The #66 reboot lost ~/.local/state/factory, and the fresh database rebuilt
finished tickets. The backup lives outside that directory (default
~/.local/share/factory/backup/orch.db, beside the venv, which survived), is
taken with SQLite's online backup API (consistent under WAL, and it never
holds the poller's database for long), and is swapped into place with an
atomic rename, so a reader never sees half a backup. The rolling copy is
taken at most once per backup_every() seconds, six hours by default (#2291).
A job-detail file whose size and mtime match its copy is not read again.

Beside that rolling copy, the first cycle of each week in America/New_York
takes a dated snapshot, weekly/orch-<Monday>.db, the baseline that
`orch eval-report --db --baseline` compares against (#545). A poller down
over Monday takes it on its first later cycle that week. Snapshots dated
more than KEEP_WEEKS weeks before the current Monday are deleted; the
newest is always kept, and each goes with its -wal and -shm. An
operator-compressed orch-<Monday>.db.gz counts as that week's snapshot;
nothing here compresses one. eval-report reads only a
plain SQLite file, so gunzip a .db.gz before passing it as --baseline.

`orch db-backup <label>` takes a labelled copy before a manual write to the
database, manual/orch-<UTC stamp>-<label>.db beside the rolling copy (#654). A
stamp already taken moves to the next free second, so no copy replaces another.
Each one, and the poller once a day, keeps the newest KEEP_LABELLED and any
younger than LABELLED_MIN_AGE and deletes the rest with their -wal and -shm
files. The stamp in the name, not the mtime, is a copy's age. A .db.gz
copy counts the same, and the -wal and -shm of its uncompressed original go
with it. A -wal or -shm with no copy beside it holds no keep slot; it is
deleted once LABELLED_MIN_AGE old.

Once a day the poller prunes the dated orch*.db* copies taken by hand in the
backup root, beside the rolling copy, by the same rule, reading each one's
age from the date in its name (#2291). The rolling copy is never one of them.

prune_unlabelled clears the hand-made copies (orch.db.bak-*, orch.db.pre-*,
pre-*) left beside the live database and the rolling copy (#2264);
CycleBackup does not call it. It keeps the same newest
KEEP_LABELLED and those younger than LABELLED_MIN_AGE, by the newest mtime of
the copy and its -wal and -shm, and removes nothing while the rolling copy is
missing, not a regular SQLite file, or older than ROLLING_MAX_AGE. It deletes
only regular SQLite files whose name matches, never the live or rolling database
or a hard link to one, nor a copy job_cleanup.jobs_held_open finds open (or any
copy when that scan fails), and reports every other file it kept with the
reason.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import stat
import tempfile
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from lib import job_detail

BACKUP_ENV = "ORCH_DB_BACKUP"
BACKUP_EVERY_ENV = "ORCH_DB_BACKUP_EVERY"
DEFAULT_BACKUP_EVERY = 6 * 60 * 60
# The job_events detail of a step restore() holds; the dispatcher's first
# pass over the ticket queues it again unless the thread answered it (#108).
RESTORED = "restored"
# The job_events event restore() records on each running step it copies: a
# claim that later goes back to the queue is held as RESTORED (#108).
RESTORED_CLAIM = "restored-claim"
STEPS = ("plan", "build", "fix", "review")
KEEP_WEEKS = 4
WEEK_ZONE = ZoneInfo("America/New_York")
_WEEKLY_NAME = re.compile(r"orch-(\d{4}-\d{2}-\d{2})\.db")
KEEP_LABELLED = 5
LABELLED_MIN_AGE = timedelta(hours=48)
LABELLED_PRUNE_EVERY = timedelta(days=1)
_LABEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
_STAMP = "%Y%m%dT%H%M%SZ"
_LABELLED_NAME = re.compile(rf"orch-(\d{{8}}T\d{{6}}Z)-({_LABEL.pattern})\.db")
_SIDECARS = ("-wal", "-shm", "-journal")
_SNAPSHOT_DATE = re.compile(
    r"(\d{4})-?(\d{2})-?(\d{2})(?:[T_-]?(\d{2})[-:]?(\d{2})[-:]?(\d{2})Z?)?"
)
_SIBLINGS_THEN_BACKUP = ("-wal", "-shm", "")
ROLLING_MAX_AGE = timedelta(hours=24)
_UNLABELLED_NAME = re.compile(
    r"orch\.db\.(?:bak|pre)[-._][A-Za-z0-9._-]{1,96}|pre-[A-Za-z0-9._-]{1,96}"
)
_NOT_A_COPY = ("-wal", "-shm", ".tmp", ".lock", "-journal")
_DB_FILES = ("", "-wal", "-shm", ".tmp", "-journal")
_SQLITE_HEADER = b"SQLite format 3\x00"


class BackupError(RuntimeError):
    pass


def default_backup_path(environ: dict[str, str] | None = None) -> Path:
    env = os.environ if environ is None else environ
    explicit = env.get(BACKUP_ENV)
    if explicit:
        return Path(explicit)
    return Path(env.get("HOME", str(Path.home()))) / ".local/share/factory/backup/orch.db"


def backup_every(environ: dict[str, str] | None = None) -> int:
    """Seconds between rolling backups from ORCH_DB_BACKUP_EVERY, default
    DEFAULT_BACKUP_EVERY; 0 backs up every cycle."""
    env = os.environ if environ is None else environ
    text = env.get(BACKUP_EVERY_ENV, "").strip() or str(DEFAULT_BACKUP_EVERY)
    if not text.isdigit():
        raise ValueError(f"{BACKUP_EVERY_ENV} must be a whole number of seconds, not {text!r}")
    return int(text)


def _check_apart(db: Path, backup: Path) -> None:
    if backup.resolve().parent.is_relative_to(db.resolve().parent):
        raise BackupError(
            f"backup {backup} is in the database's own directory; that directory "
            "is what a state loss takes"
        )


def _copy(
    source: Path,
    target: Path,
    prepare: Callable[[sqlite3.Connection], None] | None = None,
) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_name(target.name + ".tmp")
    temporary.unlink(missing_ok=True)
    _write_copy(source, temporary, prepare)
    os.replace(temporary, target)
    _fsync_directory(target.parent)


def _write_copy(
    source: Path,
    temporary: Path,
    prepare: Callable[[sqlite3.Connection], None] | None = None,
) -> None:
    reader = sqlite3.connect(f"{source.resolve().as_uri()}?mode=ro", uri=True, timeout=30)
    try:
        writer = sqlite3.connect(temporary)
        try:
            reader.backup(writer)
            if prepare is not None:
                prepare(writer)
            writer.execute("PRAGMA journal_mode = DELETE")
        finally:
            writer.close()
    finally:
        reader.close()
    with open(temporary, "rb") as handle:
        os.fsync(handle.fileno())


def _fsync_directory(path: Path) -> None:
    directory = os.open(path, os.O_RDONLY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


def backup(db: Path, dest: Path) -> None:
    """Copy the live database db and its job-detail/ files to dest, replacing atomically."""
    _check_apart(db, dest)
    if not db.exists():
        raise BackupError(f"database {db} does not exist")
    _sync_job_detail(db, dest, incremental=True)
    _copy(db, dest)
    _sync_job_detail(db, dest, incremental=True)


def _sync_job_detail(source_db: Path, target_db: Path, *, incremental: bool) -> None:
    src_dir = source_db.parent / job_detail.DIRECTORY
    if not src_dir.is_dir():
        return
    dst_dir = target_db.parent / job_detail.DIRECTORY
    try:
        dst_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise BackupError(f"cannot create job-detail directory {dst_dir}: {exc}") from exc
    for src in sorted(src_dir.glob("*.json")):
        if src.is_symlink() or not src.is_file():
            continue
        dst = dst_dir / src.name
        try:
            source = src.stat()
            data = None if incremental and _same_file_facts(source, dst) else src.read_bytes()
        except FileNotFoundError:
            continue
        except OSError as exc:
            raise BackupError(f"cannot read job-detail {src}: {exc}") from exc
        if data is None:
            continue
        try:
            tmp = dst.with_name(f".{dst.name}.{os.getpid()}.tmp")
            try:
                tmp.write_bytes(data)
                os.utime(tmp, ns=(source.st_atime_ns, source.st_mtime_ns))
                os.replace(tmp, dst)
            except OSError:
                tmp.unlink(missing_ok=True)
                raise
        except OSError as exc:
            raise BackupError(f"cannot write job-detail {dst}: {exc}") from exc


def _same_file_facts(source: os.stat_result, dst: Path) -> bool:
    try:
        copy = dst.stat()
    except FileNotFoundError:
        return False
    return (copy.st_size, int(copy.st_mtime)) == (source.st_size, int(source.st_mtime))


@dataclass(frozen=True)
class DbFacts:
    sha256: str
    integrity: str
    tables: dict[str, int]
    running_jobs: int
    held_slots: int


def db_facts(db: Path) -> DbFacts:
    """Read db's DbFacts through a read-only connection; BackupError when it
    is missing or SQLite cannot read it."""
    if not db.is_file():
        raise BackupError(f"database {db} does not exist")
    with open(db, "rb") as handle:
        digest = hashlib.file_digest(handle, "sha256").hexdigest()
    try:
        connection = sqlite3.connect(f"{db.resolve().as_uri()}?mode=ro", uri=True)
        try:
            integrity = "; ".join(
                str(row[0]) for row in connection.execute("PRAGMA integrity_check")
            )
            names = [
                str(row[0])
                for row in connection.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table' "
                    "AND name NOT LIKE 'sqlite_%' ORDER BY name"
                )
            ]
            tables = {name: _count(connection, name) for name in names}
            running = 0
            if "jobs" in tables:
                running = connection.execute(
                    "SELECT count(*) FROM jobs WHERE state = 'running'"
                ).fetchone()[0]
        finally:
            connection.close()
    except sqlite3.DatabaseError as exc:
        raise BackupError(f"{db} is not a readable database: {exc}") from exc
    return DbFacts(digest, integrity, tables, running, tables.get("device_slots", 0))


def _count(connection: sqlite3.Connection, table: str) -> int:
    quoted = table.replace('"', '""')
    return int(connection.execute(f'SELECT count(*) FROM "{quoted}"').fetchone()[0])


def write_manifest(db: Path, out: Path, *, source_host: str, to: str, retired: str) -> None:
    """Write the move manifest for db to out; refuse, writing nothing, unless
    db passes integrity_check."""
    facts = db_facts(db)
    if facts.integrity != "ok":
        raise BackupError(f"{db} failed integrity_check: {facts.integrity}")
    _refuse_spilled_without_file(db)
    manifest = {
        "sha256": facts.sha256,
        "job_detail": _job_detail_files(db),
        "tables": facts.tables,
        "integrity": facts.integrity,
        "source_host": source_host,
        "to": to,
        "retired": retired,
        "taken_at": datetime.now(UTC).isoformat(timespec="seconds"),
    }
    out.write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def check_manifest(db: Path, manifest: Path) -> DbFacts:
    """db's DbFacts when db is the copy manifest describes, passes
    integrity_check, and its source host was retired; BackupError otherwise."""
    try:
        recorded = json.loads(manifest.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise BackupError(f"cannot read manifest {manifest}: {exc}") from exc
    if not isinstance(recorded, dict):
        raise BackupError(f"manifest {manifest} is not a JSON object")
    facts = db_facts(db)
    if facts.sha256 != recorded.get("sha256"):
        raise BackupError(
            f"{db} is not the copy {manifest} describes "
            f"(sha256 {facts.sha256}, manifest {recorded.get('sha256')})"
        )
    if facts.integrity != "ok":
        raise BackupError(f"{db} failed integrity_check: {facts.integrity}")
    if not str(recorded.get("retired") or "").strip():
        raise BackupError(
            f"manifest {manifest} names no retired line; the source host never retired"
        )
    present = _job_detail_files(db)
    changed = sorted(
        name
        for name, digest in (recorded.get("job_detail") or {}).items()
        if present.get(name) != digest
    )
    if changed:
        raise BackupError(
            f"{len(changed)} job-detail files beside {db} are missing or differ from "
            f"{manifest} (first: {', '.join(changed[:3])})"
        )
    _refuse_spilled_without_file(db)
    return facts


def _job_detail_files(db: Path) -> dict[str, str]:
    directory = db.parent / job_detail.DIRECTORY
    if not directory.is_dir():
        return {}
    return {
        path.name: hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted(directory.glob("*.json"))
    }


def merge_job_detail(source: Path, target: Path) -> None:
    """Copy the job-detail files in source into target.

    A file already in target may differ from source's copy only by lacking
    keys; any other difference raises BackupError before anything is copied.
    """
    if not source.is_dir():
        return
    staged = sorted(source.glob("*.json"))
    conflicts = [path.name for path in staged if not _only_adds_keys(path, target / path.name)]
    if conflicts:
        raise BackupError(
            f"{len(conflicts)} job-detail files in {target} differ from the export's copy "
            f"by more than added keys (first: {', '.join(conflicts[:3])})"
        )
    target.mkdir(parents=True, exist_ok=True)
    for path in staged:
        placed = target / path.name
        temporary = placed.with_name(f".{placed.name}.{os.getpid()}.tmp")
        try:
            temporary.write_bytes(path.read_bytes())
            os.replace(temporary, placed)
        finally:
            temporary.unlink(missing_ok=True)


def _only_adds_keys(staged: Path, placed: Path) -> bool:
    if not placed.exists():
        return True
    old, new = placed.read_bytes(), staged.read_bytes()
    if old == new:
        return True
    old_data, new_data = job_detail.as_object(old.decode(errors="replace")), job_detail.as_object(new.decode(errors="replace"))
    if old_data is None or new_data is None:
        return False
    return all(key in new_data and new_data[key] == value for key, value in old_data.items())


def _refuse_spilled_without_file(db: Path) -> None:
    connection = sqlite3.connect(f"{db.resolve().as_uri()}?mode=ro", uri=True)
    try:
        if connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'jobs'"
        ).fetchone() is None:
            return
        rows = connection.execute("SELECT id, detail FROM jobs ORDER BY rowid").fetchall()
    finally:
        connection.close()
    lacking = []
    for job_id, detail in rows:
        data = job_detail.as_object(detail)
        if data is None or job_detail.MARKER not in data:
            continue
        try:
            merged = json.loads(job_detail.load(db.parent, str(job_id), detail))
        except ValueError:
            merged = {}
        if not set(data[job_detail.MARKER]) <= merged.keys():
            lacking.append(str(job_id))
    if lacking:
        raise BackupError(
            f"{len(lacking)} spilled job rows in {db} have no complete job-detail file "
            f"beside it (first: {', '.join(lacking[:3])})"
        )


def week_monday(now: datetime) -> date:
    local = now.astimezone(WEEK_ZONE).date()
    return local - timedelta(days=local.weekday())


def weekly_snapshot(db: Path, directory: Path, now: datetime) -> Path:
    """Take this week's dated snapshot of db into directory unless it, or its
    .gz, exists, then prune snapshots past KEEP_WEEKS; return the snapshot.
    The path returned is the .gz when only that exists; gunzip it before
    eval-report reads it."""
    _check_apart(db, directory / "orch.db")
    monday = week_monday(now)
    target = directory / f"orch-{monday.isoformat()}.db"
    compressed = target.with_name(target.name + ".gz")
    if not target.exists():
        if compressed.exists():
            target = compressed
        elif not db.exists():
            raise BackupError(f"database {db} does not exist")
        else:
            _copy(db, target)
    _prune(directory, monday - timedelta(weeks=KEEP_WEEKS))
    return target


def _prune(directory: Path, oldest: date) -> None:
    groups: dict[str, list[Path]] = {}
    for path in directory.iterdir():
        groups.setdefault(_backup_base(path.name), []).append(path)
    dated = [
        (date.fromisoformat(match.group(1)), base)
        for base in groups
        if (match := _WEEKLY_NAME.fullmatch(base)) is not None
    ]
    newest = max(
        (
            day
            for day, base in dated
            if any(path.name in (base, base + ".gz") for path in groups[base])
        ),
        default=None,
    )
    for day, base in dated:
        if day < oldest and day != newest:
            for path in sorted(groups[base], key=lambda path: path.name in (base, base + ".gz")):
                path.unlink()


def labelled_backup(
    db: Path, directory: Path, label: str, now: datetime
) -> tuple[Path, list[Path]]:
    """Copy db to directory/orch-<stamp>-<label>.db, stamped with the first
    free second at or after now, then prune_labelled; return the copy and the
    backups pruned."""
    if _LABEL.fullmatch(label) is None:
        raise BackupError(
            f"label {label!r} must be 1-64 letters, digits, '.', '_' or '-', "
            "starting with a letter or digit"
        )
    _check_apart(db, directory / "orch.db")
    if not db.exists():
        raise BackupError(f"database {db} does not exist")
    directory.mkdir(parents=True, exist_ok=True)
    handle, name = tempfile.mkstemp(dir=directory, prefix=".orch-", suffix=".db.tmp")
    os.close(handle)
    temporary = Path(name)
    try:
        _write_copy(db, temporary)
        target = _link_to_first_free_stamp(temporary, directory, label, now)
    finally:
        temporary.unlink(missing_ok=True)
    _fsync_directory(directory)
    return target, prune_labelled(directory, now)


def _link_to_first_free_stamp(
    temporary: Path, directory: Path, label: str, now: datetime
) -> Path:
    stamp = now.astimezone(UTC).replace(microsecond=0)
    while True:
        target = directory / f"orch-{stamp:{_STAMP}}-{label}.db"
        try:
            os.link(temporary, target)
            return target
        except FileExistsError:
            stamp += timedelta(seconds=1)


def prune_labelled(directory: Path, now: datetime) -> list[Path]:
    """Prune the labelled backups in directory by _prune_backups; return the
    files deleted."""
    if not directory.exists():
        return []
    files = [path for path in directory.iterdir() if path.is_file()]
    return _prune_backups(files, _labelled_stamp, now)


def prune_snapshots(db: Path, backup: Path, now: datetime) -> list[Path]:
    """Prune the dated orch*.db* copies in backup's directory by
    _prune_backups; return the files deleted. backup itself is never one,
    and a backup directory inside db's own is refused before anything is read."""
    _check_apart(db, backup)
    root = backup.parent
    if not root.exists():
        return []
    files = [
        path
        for path in root.iterdir()
        if path.name.startswith("orch")
        and ".db" in path.name
        and not path.name.endswith(".tmp")
        and path.is_file()
    ]
    return _prune_backups(
        files, lambda base: None if base == backup.name else _snapshot_stamp(base), now
    )


def _prune_backups(
    files: list[Path], stamp_of: Callable[[str], datetime | None], now: datetime
) -> list[Path]:
    """Group files by backup base name. A group holding base or base.gz is a
    backup; the newest KEEP_LABELLED backups are kept and older ones at least
    LABELLED_MIN_AGE old are deleted whole, sidecars first. A group with only
    sidecars holds no slot and is deleted once LABELLED_MIN_AGE old. Return
    each deleted backup's primaries and each deleted orphan's files."""
    groups: dict[str, list[Path]] = {}
    for path in files:
        groups.setdefault(_backup_base(path.name), []).append(path)
    backups: list[tuple[datetime, str]] = []
    orphans: list[tuple[datetime, str]] = []
    for base, members in groups.items():
        if (stamp := stamp_of(base)) is None:
            continue
        primary = any(path.name in (base, base + ".gz") for path in members)
        (backups if primary else orphans).append((stamp, base))
    deleted: list[Path] = []
    for stamp, base in [*sorted(backups)[:-KEEP_LABELLED], *orphans]:
        if now - stamp < LABELLED_MIN_AGE:
            continue
        primaries = (base, base + ".gz")
        members = sorted(groups[base], key=lambda path: path.name in primaries)
        for path in members:
            path.unlink(missing_ok=True)
        deleted.extend([path for path in members if path.name in primaries] or members)
    return deleted


def _backup_base(name: str) -> str:
    for suffix in _SIDECARS:
        if name.endswith(suffix):
            name = name.removesuffix(suffix)
            break
    return name.removesuffix(".gz")


def _snapshot_stamp(name: str) -> datetime | None:
    match = _SNAPSHOT_DATE.search(name)
    if match is None:
        return None
    try:
        return datetime(*(int(part or 0) for part in match.groups()), tzinfo=UTC)
    except ValueError:
        return None


def _labelled_stamp(name: str) -> datetime | None:
    match = _LABELLED_NAME.fullmatch(name)
    if match is None:
        return None
    try:
        return datetime.strptime(match.group(1), _STAMP).replace(tzinfo=UTC)
    except ValueError:
        return None


def prune_unlabelled(
    directories: Iterable[Path],
    now: datetime,
    *,
    live: Path,
    rolling: Path,
    dry_run: bool = False,
) -> tuple[dict[Path, int], dict[Path, str]]:
    """Prune the hand-made copies in directories by the policy above, deleting
    nothing when dry_run; return the copies removed with the bytes freed, and
    every other file kept with its reason."""
    from lib.job_cleanup import jobs_held_open

    rolling_stat = _stat(rolling)
    stale = (
        rolling_stat is None
        or not stat.S_ISREG(rolling_stat.st_mode)
        or _header(rolling) != _SQLITE_HEADER
        or now - datetime.fromtimestamp(rolling_stat.st_mtime, UTC) > ROLLING_MAX_AGE
    )
    inodes = {
        (found.st_dev, found.st_ino): reason
        for reason, db in (("live", live), ("rolling", rolling))
        if (found := _stat(db)) is not None
    }
    removed: dict[Path, int] = {}
    kept: dict[Path, str] = {}
    for directory in directories:
        if not directory.is_dir():
            continue
        names = {
            db.name + suffix: reason
            for reason, db in (("live", live), ("rolling", rolling))
            if db.parent.resolve() == directory.resolve()
            for suffix in _DB_FILES
        }
        try:
            entries = {path: found for path in directory.iterdir() if (found := _lstat(path))}
        except OSError as exc:
            kept[directory] = f"error: {exc}"
            continue
        reasons = {
            path: _unlabelled_reason(path, found, names, inodes)
            for path, found in entries.items()
            if not stat.S_ISDIR(found.st_mode)
        }
        copies = {
            path: [
                file
                for suffix in _SIBLINGS_THEN_BACKUP
                if (file := path.with_name(path.name + suffix)) == path
                or reasons.get(file) == "unrecognised"
            ]
            for path, reason in reasons.items()
            if reason == "copy"
        }
        for files in copies.values():
            for file in files:
                del reasons[file]
        kept.update(reasons)
        ages = {
            path: datetime.fromtimestamp(max(entries[file].st_mtime for file in files), UTC)
            for path, files in copies.items()
        }
        candidates = []
        for rank, path in enumerate(sorted(ages, key=ages.__getitem__, reverse=True)):
            if now - ages[path] < LABELLED_MIN_AGE:
                kept[path] = "young"
            elif rank < KEEP_LABELLED:
                kept[path] = "newest"
            elif stale:
                kept[path] = "rolling-backup-stale"
            else:
                candidates.append(path)
        held = jobs_held_open(directory) if candidates else set()
        for path in candidates:
            if held is None:
                kept[path] = "held-scan-failed"
            elif held & {path.name + suffix for suffix in _DB_FILES}:
                kept[path] = "held-open"
            else:
                freed = 0
                try:
                    for file in copies[path]:
                        if not dry_run:
                            file.unlink(missing_ok=True)
                        freed += entries[file].st_blocks * 512
                except OSError as exc:
                    kept[path] = f"error: {exc}"
                    if freed:
                        removed[path] = freed
                    continue
                removed[path] = freed
    return removed, kept


def _unlabelled_reason(
    path: Path,
    found: os.stat_result,
    names: dict[str, str],
    inodes: dict[tuple[int, int], str],
) -> str:
    protected = names.get(path.name) or inodes.get((found.st_dev, found.st_ino))
    if protected is not None:
        return protected
    if _UNLABELLED_NAME.fullmatch(path.name) is None or path.name.endswith(_NOT_A_COPY):
        return "unrecognised"
    if not stat.S_ISREG(found.st_mode) or _header(path) != _SQLITE_HEADER:
        return "not-sqlite"
    return "copy"


def _header(path: Path) -> bytes:
    try:
        with open(path, "rb") as handle:
            return handle.read(len(_SQLITE_HEADER))
    except OSError:
        return b""


def _stat(path: Path) -> os.stat_result | None:
    try:
        return path.stat()
    except OSError:
        return None


def _lstat(path: Path) -> os.stat_result | None:
    try:
        return path.lstat()
    except OSError:
        return None


def _set_aside_sidecars(db: Path) -> list[Path]:
    """Move the -wal, -shm and -journal a lost db left behind out of SQLite's reach.

    SQLite would replay them over the restored file. A -wal can hold the only
    copy of the last commits, so each is renamed, not deleted; an empty one
    holds nothing and is deleted. Returns the new paths.
    """
    stamp = time.time_ns()
    moved = []
    for suffix in _SIDECARS:
        sidecar = Path(f"{db}{suffix}")
        info = _lstat(sidecar)
        if info is None:
            continue
        if stat.S_ISREG(info.st_mode) and info.st_size == 0:
            sidecar.unlink()
            continue
        moved.append(sidecar.rename(f"{sidecar}.stale-{stamp}"))
    return moved


def restore(
    backup_path: Path, db: Path, on_set_aside: Callable[[Path], None] | None = None
) -> datetime:
    """Restore a missing db from backup_path; returns when the backup was taken.

    A -wal, -shm or -journal left beside the missing db is set aside first,
    and on_set_aside is called with each new path.

    Refuses an existing db, a missing backup (FileNotFoundError) and a
    backup that fails PRAGMA integrity_check. Queued harness steps arrive
    held (_hold_steps).
    """
    if db.exists():
        raise BackupError(f"database {db} exists; refusing to overwrite it")
    if not backup_path.is_file():
        raise FileNotFoundError(f"no backup at {backup_path}")
    try:
        connection = sqlite3.connect(f"{backup_path.resolve().as_uri()}?mode=ro", uri=True)
        try:
            check = connection.execute("PRAGMA integrity_check").fetchone()
        finally:
            connection.close()
    except sqlite3.DatabaseError as exc:
        raise BackupError(f"backup {backup_path} is not a valid database: {exc}") from exc
    if check is None or check[0] != "ok":
        raise BackupError(f"backup {backup_path} failed integrity_check")
    for path in _set_aside_sidecars(db):
        if on_set_aside is not None:
            on_set_aside(path)
    _copy(backup_path, db, _hold_steps)
    try:
        _sync_job_detail(backup_path, db, incremental=False)
    except BackupError:
        db.unlink(missing_ok=True)
        raise
    return datetime.fromtimestamp(backup_path.stat().st_mtime, UTC)


def _hold_steps(connection: sqlite3.Connection) -> None:
    """Cancel the copy's queued plan, build, fix and review jobs as RESTORED,
    and mark its running ones and its failed ones T6 has yet to handle
    RESTORED_CLAIM, before the copy is renamed into place (#108).

    The backup is up to a cycle old: such a step may since have run and been
    answered. Restored queued, an `orch wait` could claim it before the
    poller reads its thread. Held, it waits for the dispatcher's next pass
    over the ticket, which queues it again unless the thread answered it. A
    running one is left to its runner; if it is released back to the queue,
    queue.retire_requeued holds it the same way. T6 settles a marked failed
    one against its thread before it retries it or calls the ticket stuck.
    """
    tables = {
        str(row[0])
        for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
    }
    if not {"jobs", "job_events"} <= tables:
        return
    now = time.time()
    steps = f"""
        FROM jobs WHERE state = ? AND recipient != 'grok'
          AND action IN ({", ".join("?" for _ in STEPS)})
    """
    connection.execute(
        f"""
        INSERT INTO job_events (
            job_id, repo, ticket_id, action, recipient, event, detail, recorded_at
        )
        SELECT id, lower(repo), ticket_id, action, recipient, ?, ?, ? {steps}
        """,
        (RESTORED_CLAIM, RESTORED, now, "running", *STEPS),
    )
    connection.execute(
        f"""
        INSERT INTO job_events (
            job_id, repo, ticket_id, action, recipient, event, detail, recorded_at
        )
        SELECT id, lower(repo), ticket_id, action, recipient, ?, ?, ? {steps}
          AND failure_handled = 0
        """,
        (RESTORED_CLAIM, RESTORED, now, "failed", *STEPS),
    )
    connection.execute(
        f"""
        INSERT INTO job_events (
            job_id, repo, ticket_id, action, recipient, event, detail, recorded_at
        )
        SELECT id, lower(repo), ticket_id, action, recipient, 'cancelled', ?, ? {steps}
        """,
        (RESTORED, now, "queued", *STEPS),
    )
    connection.execute(
        f"UPDATE jobs SET state = 'cancelled', finished_at = ?, last_activity_at = ? "
        f"WHERE id IN (SELECT id {steps})",
        (now, now, "queued", *STEPS),
    )
    connection.commit()


class CycleBackup:
    """The poll loop's after-cycle hook: back up (at most once per `every`
    seconds once one has succeeded), take the weekly snapshot, prune the
    labelled backups and the dated snapshots in the backup root once a day,
    record a failure, go on."""

    def __init__(
        self,
        db: Path,
        dest: Path,
        record_error,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        every: float = 0,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self.db = db
        self.dest = dest
        self.weekly = dest.parent / "weekly"
        self.labelled = dest.parent / "manual"
        self.pruned_at: datetime | None = None
        self.record_error = record_error
        self.clock = clock
        self.every = every
        self.monotonic = monotonic
        self.last_success: float | None = None

    def _due(self, now: float) -> bool:
        return self.last_success is None or now - self.last_success >= self.every

    def __call__(self) -> None:
        now = self.monotonic()
        if self._due(now):
            try:
                backup(self.db, self.dest)
                self.last_success = now
            except Exception as exc:
                self.record_error("backup", "-", f"backup:{type(exc).__name__}")
        try:
            weekly_snapshot(self.db, self.weekly, self.clock())
        except Exception as exc:
            self.record_error("backup", "-", f"weekly-snapshot:{type(exc).__name__}")
        now = self.clock()
        if self.pruned_at is None or now - self.pruned_at >= LABELLED_PRUNE_EVERY:
            self.pruned_at = now
            try:
                _check_apart(self.db, self.labelled / "orch.db")
                prune_labelled(self.labelled, now)
            except Exception as exc:
                self.record_error("backup", "-", f"labelled-prune:{type(exc).__name__}")
            try:
                prune_snapshots(self.db, self.dest, now)
            except Exception as exc:
                self.record_error("backup", "-", f"snapshot-prune:{type(exc).__name__}")


def db_mtime_ns(path: Path) -> int | None:
    try:
        return os.stat(path).st_mtime_ns
    except OSError:
        return None


def advance_wal_close_mtime(path: Path, prev_mtime_ns: int | None) -> None:
    """Advance db mtime when closing the last WAL connection unlinks -wal.

    Linux's coarse filesystem clock (~4ms) can otherwise leave st_mtime_ns
    identical across rapid back-to-back checkpointed commits, causing
    stat-based watchers (db_fingerprint) to miss a write.
    """
    wal = Path(f"{path}-wal")
    try:
        wal_active = wal.exists() and wal.stat().st_size > 0
    except OSError:
        wal_active = False
    if wal_active:
        return
    try:
        st = os.stat(path)
        floor = max(
            st.st_mtime_ns + 1,
            (prev_mtime_ns + 1) if prev_mtime_ns is not None else 0,
        )
        os.utime(path, ns=(st.st_atime_ns, max(time.time_ns(), floor)))
    except OSError:
        pass
