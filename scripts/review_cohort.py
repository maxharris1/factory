"""Select the reviewer pilot cohort from frozen first-review history, offline.

Usage:

    python3 scripts/review_cohort.py --project maxharris1/factory --db snapshot.db \\
        --history history.jsonl --checkout ../factory --spec pilot.yml \\
        --calibration calibration.json --challenger claude=claude-opus-5-5 --challenger codex=gpt-5.5 \\
        --private evaluation --summary summary.json \\
        [--since 2026-12-01T00:00:00Z] [--until 2026-12-14T00:00:00Z]

Inputs are read-only and nothing is fetched:
- `--db`: a Factory snapshot, opened read-only. It names each ticket's first review,
  reviewed head, risk, type and the harness that actually ran each build.
- `--history`: JSONL, one record per work (`owner/repo#n`) with `opted_in`, `private`,
  `initiative_id`, `parent_id`, the initial `requirements` and dated round-1 `events`.
- `--checkout`: a local clone of `--project`; it supplies the diff between base and reviewed head.
- `--spec`: the experiment spec (YAML or JSON).
- `--calibration`: a JSON list of `{"repo", "ticket_id", "initiative_id"?, "parent_id"?}`
  controls; their work, allocation units and initiatives, as given or as `--history`
  records them, are kept out of the cohort.

Selected: opted-in, low-risk features built by Gemini, one case per allocation unit and initiative.
By default stdout gets a shareable JSON summary with counts, opaque case IDs,
challenger statuses, the window, experiment ID, format version and digests.
Use --summary FILE to save it to a new file outside the checkout instead.

Only --private DIR saves case material. Choose a new or empty directory outside
the checkout, separate from the snapshot. It becomes owner-only (0700).
cases.jsonl pins the work, allocation, review boundary, requirements, revisions,
diff and dated evidence. It stores the blinded payload once if a challenger is
eligible. exclusions.jsonl links excluded work to its case ID and reason.
Both files are owner-only (0600).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
from pathlib import Path

if __name__ == "__main__":
    sys.dont_write_bytecode = True

_ROOT = str(Path(__file__).resolve().parent.parent)
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from lib import eval_corpus
from lib.eval_review_inputs import Challenger  # noqa: E402
from lib.experiment_spec import AssignmentSubject, load_experiment_spec  # noqa: E402
from lib.review_cohort import PilotCohort, select_pilot_cohort  # noqa: E402


def _challenger(value: str) -> tuple[str, Challenger]:
    name, sep, model = value.partition("=")
    if not sep or not name or not model:
        raise argparse.ArgumentTypeError("expected harness=model")
    return name, Challenger(model)


def _calibration(path: Path | None) -> tuple[AssignmentSubject, ...]:
    if path is None:
        return ()
    rows = json.loads(path.read_text(encoding="utf-8"))
    return tuple(
        AssignmentSubject(row["repo"], row["ticket_id"], row.get("initiative_id"), row.get("parent_id"))
        for row in rows
    )


def _file_digest(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _check_outputs(checkout: Path, db: Path, private: Path | None, summary: Path | None) -> None:
    roots = eval_corpus._git(
        checkout, "rev-parse", "--path-format=absolute", "--show-toplevel", "--git-dir", "--git-common-dir",
    ).splitlines()
    if not roots:
        raise ValueError("cannot locate checkout")
    snapshot = db.resolve()
    protected = {snapshot, *(Path(f"{snapshot}-{suffix}") for suffix in ("wal", "shm", "journal"))}
    for output in (private, summary):
        if output is None:
            continue
        path = output.resolve()
        if output.is_symlink() or any(path.is_relative_to(root) for root in roots):
            raise ValueError("output must be outside the checkout and cannot be a symlink")
        if path in protected:
            raise ValueError("output conflicts with snapshot")
    if private and private.resolve() == snapshot.parent:
        raise ValueError("choose a dedicated private directory")
    if summary and (summary.exists() or (private and summary.resolve().is_relative_to(private.resolve()))):
        raise ValueError("choose a new summary file outside the private directory")


def _write_private(directory: Path, cohort: PilotCohort) -> None:
    directory.mkdir(mode=0o700, exist_ok=True)
    fd = os.open(directory, os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        if os.fstat(fd).st_uid != os.geteuid() or os.listdir(fd):
            raise ValueError("--private requires a new or empty directory you own")
        os.fchmod(fd, 0o700)
        outputs = (("cases.jsonl", cohort.private_cases()), ("exclusions.jsonl", cohort.private_exclusions()))
        for name, rows in outputs:
            file = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=fd)
            with os.fdopen(file, "w", encoding="utf-8") as stream:
                for row in rows:
                    stream.write(json.dumps(row, sort_keys=True) + "\n")
    finally:
        os.close(fd)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--project", required=True)
    parser.add_argument("--db", type=Path, required=True)
    parser.add_argument("--history", type=Path, required=True)
    parser.add_argument("--checkout", type=Path, required=True)
    parser.add_argument("--spec", type=Path, required=True)
    parser.add_argument("--calibration", type=Path)
    parser.add_argument("--challenger", type=_challenger, action="append", default=[])
    parser.add_argument("--private", type=Path)
    parser.add_argument("--summary", type=Path)
    parser.add_argument("--since")
    parser.add_argument("--until")
    args = parser.parse_args(argv)

    spec = load_experiment_spec(args.spec)
    cohort = select_pilot_cohort(
        spec, project=args.project, db=args.db, history=args.history, checkout=args.checkout,
        challengers=dict(args.challenger), calibration=_calibration(args.calibration),
        since=args.since, until=args.until,
    )
    report = {
        **cohort.summary(),
        "experiment_id": spec.experiment_id,
        "spec_sha256": spec.spec_digest(),
        "snapshot_sha256": _file_digest(args.db),
        "calibration_sha256": _file_digest(args.calibration) if args.calibration else None,
        "window": {"since": args.since, "until": args.until},
    }
    try:
        if args.private or args.summary:
            _check_outputs(args.checkout, args.db, args.private, args.summary)
        if args.private:
            _write_private(args.private, cohort)
        summary = json.dumps(report, indent=2, sort_keys=True)
        if args.summary:
            with args.summary.open("x", encoding="utf-8") as stream:
                print(summary, file=stream)
        else:
            print(summary)
    except (OSError, ValueError) as error:
        parser.error(str(error))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
