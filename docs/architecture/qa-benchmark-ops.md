# Migrate the offline QA benchmark timer

Use this rehearsal to replace one operator-staged timer and service with the
[maintained timer](../../deploy/factory-qa-benchmark.timer) and
[service](../../deploy/factory-qa-benchmark.service). The [wrapper](../../deploy/qa-benchmark.sh)
works on a disposable copy. It never calls systemctl, installs files, starts
a run or changes enablement. Keep the weekly evaluation separate.

The service expects the trusted checkout at `%h/factory` and the interpreter
at `~/.local/share/factory/venv/bin/python`. It runs the [offline controls](qa-benchmark.md)
on an isolated copy of local `main` at 00:37, 06:37, 12:37 and 18:37 UTC.
A persistent timer can catch up immediately after downtime. A manual run
shares the same lock. A skipped invocation produces no sample.

## Dry run

Run these blocks in order in one shell from the trusted checkout. This example
builds a temporary user unit directory with a differently named benchmark
pair and the independent weekly evaluation.

```sh
set -eu
stage=$(mktemp -d "${TMPDIR:-/tmp}/qa-ops.XXXXXX")
units="$stage/systemd/user"
mkdir -p "$units"
cp deploy/factory-weekly-eval.service deploy/factory-weekly-eval.timer "$units/"
cp deploy/factory-qa-benchmark.service "$units/local-control.service"
sed 's/^Unit=.*/Unit=local-control.service/' deploy/factory-qa-benchmark.timer > "$units/daily.timer"
deploy/qa-benchmark.sh units plan "$stage"
```

Expect `daily.timer + local-control.service -> factory-qa-benchmark.service + factory-qa-benchmark.timer`.
The plan checks both inventories without writing. For a real rehearsal,
substitute an independently reviewed, complete snapshot of the relevant
service and timer files. Retain the originals separately. Use a private
directory with one writer and a single filesystem.

- Include exactly one service that runs `qa-benchmark.sh run` or
  `qa_benchmark.py run`. Its timer can use a literal `Unit=` or the implicit
  same-name service. Check the printed names against the intended pair.
- Stop on reserved name collisions, extra benchmark timers or services,
  links, drop-ins, repeated or multiline directives, or computed targets.
  Resolve any ambiguity with the operator. Never discard a conflicting unit
  to make the check pass.

## Upgrade the copy

```sh
deploy/qa-benchmark.sh units upgrade "$stage"
cmp deploy/factory-qa-benchmark.service "$units/factory-qa-benchmark.service"
cmp deploy/factory-qa-benchmark.timer "$units/factory-qa-benchmark.timer"
cmp deploy/factory-weekly-eval.service "$units/factory-weekly-eval.service"
cmp deploy/factory-weekly-eval.timer "$units/factory-weekly-eval.timer"
```

Upgrade repeats the checks, saves the old pair in `$stage/previous` and
creates the maintained files exclusively. An existing backup blocks another
upgrade. Keep the backup and the checkout revision together. If a write
fails or the rehearsal is interrupted, discard the copy and start again
from the originals.

## Roll back the copy

```sh
deploy/qa-benchmark.sh units rollback "$stage"
cmp deploy/factory-qa-benchmark.service "$units/local-control.service"
sed 's/^Unit=.*/Unit=local-control.service/' deploy/factory-qa-benchmark.timer | cmp - "$units/daily.timer"
test ! -e "$units/factory-qa-benchmark.timer"
test ! -e "$units/factory-qa-benchmark.service"
```

Rollback requires the maintained pair to match the checkout byte for byte,
both old names to be free and the restored schedule to have one timer.
It restores the saved files and retires the backup. Compare against your
originals before discarding the temporary directory. The [schedule tests](../../tests/test_qa_benchmark_schedule.py)
exercise both directions, including conflict refusals.

## Before any host change

Installation, enablement and host actions require separate authorization.
A snapshot cannot establish live state. The host operator must inventory
all user unit search paths, aliases, overrides, active and enabled timers,
other schedulers and in-flight runs. Record original definitions and state.
Stop if a name belongs to another service or ownership is uncertain.

In either direction, require the outgoing schedule to be disabled and
inactive, and its run finished, before switching. Recheck that only the
intended timer can launch the benchmark before opting in. On rollback
restore only the previously authorized state, including a deliberate stop.
Leave both schedules off if verification fails. Preserve the same private
history throughout. Cloud comparisons remain separately authorized.

## Check history

`deploy/qa-benchmark.sh status` reads
`${ORCH_STATE_DIR:-~/.local/state/factory}/qa-benchmark/`. The service uses
the default location. It retains 120 completed samples under `runs/` and
updates `latest.json` atomically. Keep the records private and outside Git.

| Reason | Operator check |
| --- | --- |
| `ok` | Exit 0. Confirm the last success time matches the expected slot. |
| `never-run` | Confirm the state location and whether a run was expected. |
| `latest-failed` | Review the latest failure reasons and verify the manifest and revision. |
| `interrupted` | Check for a live writer, abandoned pending state or a missing or mismatched sample. Preserve the evidence. |
| `stale` | Check the clock and schedule. A success at least seven hours old or over a minute in the future fails freshness. |

All unhealthy reasons give exit 1. An older success cannot clear a new failure.
