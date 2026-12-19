# QA stage-series study

A stage-series study records what the stage watch could see at each poll, so
the [offline replay](EVALUATIONS.md#does-the-stage-watch-beat-the-fixed-420-second-rule)
can compare stall rules on natural traffic. The
[operator CLI](../scripts/qa_stage_series.py) freezes a study, exports one tick
and seals the ticks for replay. The [library](../lib/qa_stage_series.py) owns the
file formats. The [stage-series tests](../tests/test_qa_stage_series.py) check
every claim on this page.

This page does not authorize collection. Scheduling, live collection,
dashboard publication and alerting are out of scope here.

## Which inputs does it read?

Only the flags you pass. Nothing has a default path, nothing is read from the
environment (`ORCH_DB` is ignored), and there is no implicit clock. Every
command takes the same settings, and `open_study` refuses any that differ from
the manifest frozen at `init`:

```sh
python3 scripts/qa_stage_series.py init --study study/ \
  --project maxharris1/factory --policy stage-budgets.json \
  --resolution-seconds 30 --window-start 2026-12-01T00:00:00Z \
  --window-stop 2026-12-15T00:00:00Z --cadence-seconds 300 --stale-after-seconds 60

python3 scripts/qa_stage_series.py export <settings> --enable \
  --at 2026-12-01T00:05:00Z --progress progress/ (--observations lanes.jsonl | --db orch.db)

mkdir -m 700 seal-run
python3 scripts/qa_stage_series.py seal <settings> --out seal-run/sealed
```

- `--fixed-seconds` is the one optional setting. It defaults to 420 and is
  frozen with the rest, so the replay needs it too.
- `export` does nothing without `--enable` and needs exactly one of
  `--observations` or `--db`. `--at` is the only clock. It must fall on the
  cadence grid inside the window.
- The lane source and the progress tree are only read. Their bytes, modes and
  mtimes stay unchanged, and no socket is opened.
- A path flag may not be empty and flags may not be abbreviated. A flag that
  takes a value may be given once, except `--project`, which may repeat.
  `--enable` is a switch, so giving it twice is the same as once.
- Each command prints one JSON line. `init` prints `{settings, spec}`,
  `export` prints `{slot, status, reason, outcome}` and `seal` prints
  `{status, reason, slot}`.

Exit 0 means the command succeeded. That includes a written or unchanged
tick, and a `missed` tick is still a success. Exit 1 means a conflicting
tick, a failed seal, `unwritable` or `internal`. Exit 2 means the command was
refused before writing. An error prints only `qa_stage_series: <token>` to
stderr, never a path, slug or exception text:

| Token | Cause |
| --- | --- |
| `usage` | Unknown, missing, empty or abbreviated flag, or a repeated flag that takes a value |
| `disabled`, `source` | `export` without `--enable`, or without exactly one lane source |
| `time`, `off-grid`, `out-of-window` | `--at` or a window bound is unparseable, off the grid or outside the window |
| `policy-unreadable`, `policy` | The policy file cannot be read or parsed, or it differs from the frozen one |
| `resolution`, `window`, `too-many-slots`, `projects`, `spec` | Invalid settings |
| `scope`, `code`, `cadence_seconds`, `resolution_seconds` | The settings or the comparison code differ from the manifest. `policy`, `window` and `spec` can also mean this |
| `manifest`, `key`, `exists`, `inside-study` | Missing study, existing study or seal output, or a seal output inside the study |
| `conflict-cap`, `unreadable`, `unwritable`, `internal` | Conflict limit reached, the study cannot be read or written, or an unexpected error |

## What does it write?

Every directory is created `0700` and every file `0600`, whatever the umask.
Each write goes to a temporary file and then replaces the target.

- The study holds `key`, `study.json`, `ticks/<slot>.json`, `held/<slot>.json`
  and `conflicts/`. Ticks name projects, attempts, recorders and PRs only by
  keyed pseudonyms, and their progress copies drop lane, run, runner and pool
  identities. Held files keep only each lane's state, times and reason class.
- A re-export of the same tick is a byte-identical no-op. A differing re-export
  exits 1 and is kept under `conflicts/`, leaving the committed tick in place.
- The seal output holds `seal.json` and, when sealed,
  `project-<n>/held-outcomes.json` and `project-<n>/snapshots/<slot>.json`.
  Snapshots and ledgers carry ordinals such as `a1` and `pr0`, not pseudonyms.
  A failed seal writes only `seal.json` with its reason and slot.

The caps are `MAX_SLOTS` (50,000 slots per window), `MAX_ATTEMPTS_PER_TICK`
(2,000) and `MAX_FILE_BYTES` (8 MiB). A tick over either of the last two is
recorded as `missed` with reason `over-cap`. `MAX_CONFLICTS_PER_SLOT` keeps 8
conflict pairs per slot, then refuses with `conflict-cap`. The worst-case study
size is therefore slots × (1 + 8) × 2 × 8 MiB, which is 144 MiB per slot.
Size the window and cadence to the disk budget before starting.

## How do I hand a sealed study to the replay?

Pass the `spec` from `seal.json` as `--frozen-digest`, with the same policy,
window, cadence (as `--poll-seconds`), `--stale-after-seconds` and
`--fixed-seconds` the study was frozen with. `--fixed-seconds` defaults to 420
in both scripts, so a study frozen with another value needs it again here, or
the replay exits 2 with `the spec does not match the frozen digest`:

```sh
python3 scripts/qa_stage_replay.py --project maxharris1/factory \
  --policy stage-budgets.json --snapshots seal-run/sealed/project-1/snapshots \
  --outcomes seal-run/sealed/project-1/held-outcomes.json \
  --window-start 2026-12-01T00:00:00Z --window-stop 2026-12-15T00:00:00Z \
  --poll-seconds 300 --stale-after-seconds 60 --fixed-seconds 420 \
  --source held-out --frozen-digest <spec>
```

`project-<n>` numbers the projects in the sorted order of their keyed
pseudonyms, not in flag order. To learn which slug a number belongs to,
compute `pseudonym(key, "project", slug.casefold())` for each `--project` and
sort the results. Do this before deleting `key`.

## How long is it kept, and how is it removed?

Keep the study, the seal output and `key` until the comparison report is
filed. To clean up, delete `key` first, then remove the study and seal
directories.

Deleting `key` only stops anyone computing a fresh pseudonym from a raw slug,
lane or PR. It does not make the written records anonymous. Every tick repeats
the same pseudonyms for a project, attempt, recorder and PR, and each attempt
still joins to its held record. Held records keep each lane's `started_at` and
other times, so anyone who still has the lane export, database or progress tree
can match a held record to its lane by those times, and through its attempt to
every tick. That names the project, lane and PR again. Keep the study, the seal
output, the frozen inputs and every copy of them private until all are removed.

A seal builds its output in a hidden staging directory beside `--out`, named
`.<out name>.` plus a random suffix, and renames it to `--out` when done. A seal
that stops on an error removes the staging directory and leaves no output. A
`failed` seal writes only `seal.json`. A seal killed by a signal or a crash can
leave the staging directory with partial snapshots.

Give each seal run its own new, empty parent directory and keep nothing else in
it, so its staging directory never sits beside unrelated files. For example,
run `mkdir -m 700 seal-run` and pass `--out seal-run/sealed`. To clean up after
an interrupted seal, once no seal is running, run `rm -rf seal-run`. Never
remove staging directories by a wildcard in a shared directory: it can match
files that are not this run's.

An interrupted export can leave a held file without its tick. Re-running the
same tick commits both.

## What must a deployment provide?

A separately authorized deployment needs each of these. This page provides
none of them:

- an owner who authorizes collection and accepts the retention above;
- a scheduler that runs one `export` per on-grid slot;
- frozen, read-only copies of the lane export or database and of the progress tree;
- a private path on an owner-only filesystem;
- a disk budget sized from the caps above.

Back to the [knowledge base](README.md).
