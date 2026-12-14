"""Select the reviewer pilot cohort from frozen first-review history, offline.

Usage:

    python3 scripts/review_cohort.py --project maxharris1/factory --db snapshot.db \\
        --history history.jsonl --checkout ../factory --spec pilot.yml \\
        --calibration calibration.json --challenger claude=claude-opus-5-5 --challenger codex=gpt-5.5 \\
        --pins pins.jsonl [--since 2026-12-01T00:00:00Z] [--until 2026-12-14T00:00:00Z]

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
Stdout gets a JSON report: candidate and eligible counts, exclusion counts by reason
and category, and each case's opaque id and input digest. `--pins` writes one line per
case with its work, allocation unit, first-review boundary, requirements, base,
reviewed head, diff digest and dated proof digests; it holds case material, so keep it private.
"""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import asdict
from pathlib import Path

_ROOT = str(Path(__file__).resolve().parent.parent)
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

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


def report(cohort: PilotCohort, spec_id: str, spec_sha256: str) -> dict:
    return {
        "experiment_id": spec_id,
        "spec_sha256": spec_sha256,
        "candidates": cohort.candidates,
        "eligible": len(cohort.sample.cases),
        "excluded": len(cohort.sample.excluded),
        "by_category": cohort.by_category(),
        "by_reason": cohort.by_reason(),
        "cases": [
            {
                "case_id": case.case_id,
                "input_sha256": case.input_sha256,
                "challengers": {c.harness: c.status for c in case.challengers},
            }
            for case in cohort.sample.cases
        ],
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--project", required=True)
    parser.add_argument("--db", type=Path, required=True)
    parser.add_argument("--history", type=Path, required=True)
    parser.add_argument("--checkout", type=Path, required=True)
    parser.add_argument("--spec", type=Path, required=True)
    parser.add_argument("--calibration", type=Path)
    parser.add_argument("--challenger", type=_challenger, action="append", default=[])
    parser.add_argument("--pins", type=Path)
    parser.add_argument("--since")
    parser.add_argument("--until")
    args = parser.parse_args(argv)

    spec = load_experiment_spec(args.spec)
    cohort = select_pilot_cohort(
        spec, project=args.project, db=args.db, history=args.history, checkout=args.checkout,
        challengers=dict(args.challenger), calibration=_calibration(args.calibration),
        since=args.since, until=args.until,
    )
    if args.pins:
        args.pins.write_text("".join(json.dumps(asdict(pin), sort_keys=True) + "\n" for pin in cohort.pins))
    print(json.dumps(report(cohort, spec.experiment_id, spec.spec_digest()), indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
