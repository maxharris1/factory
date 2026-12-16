# Install or migrate the offline QA benchmark timer

## Choose a path before any host change

Only the authorized host operator can establish the live inventory. Obtain
explicit authorization for host access, installation, a manual run, enablement
and rollback as applicable. A rehearsal grants none of these permissions.
Keep the weekly evaluation and cloud comparisons separate.

1. Inventory all user and system unit search paths, including other accounts
   that can launch the benchmark. Compare `systemctl --user list-timers --all`,
   `list-unit-files` and `list-jobs` with files on disk and the system
   manager's inventory. Include enabled, disabled, inactive, masked,
   generated and transient units.
   Check aliases, links, wants, drop-ins and overrides, explicit `Unit=` and
   implicit same-name targets. Trace commands through wrappers to both
   `qa-benchmark.sh run` and `qa_benchmark.py run`. Check user and system
   cron, anacron, `at` jobs, CI and external schedulers too.
2. Check running services, manual processes, locks and pending writes, including
   runs using alternate checkouts, interpreters or state directories. Inspect
   the benchmark's `lock`, `writer.lock` and `pending.json`. A
   persistent lock file alone does not establish an active writer. Record
   definitions, ownership, enabled and active state, deliberate stops and
   history location privately. An empty timer list or `never-run` alone
   cannot establish zero schedules.

| Verified inventory | Decision |
| --- | --- |
| Zero benchmark schedules, no leftover service, both names free | [First installation](#first-installation). Never invent an old pair. |
| One unambiguous operator-staged timer and service | [Migration](#migration). Rehearse replacement on a detached copy. If already maintained, check health and preserve its state. |
| Multiple triggers, orphan units, occupied names, unresolved overrides, active writers or incomplete inventory | Stop for investigation. Leave units and history alone. Recheck after the owner resolves the conflict. |

Require a working systemd user manager for the intended account that will
run through the scheduled slots, including while logged out. Stop if this
requires account or linger changes. Verify the manager's home, effective
unit paths and access to private scratch space. Confirm a clean, trusted
`%h/factory` checkout with executable [wrapper](../../deploy/qa-benchmark.sh),
`HEAD` and local `refs/heads/main` at the approved full SHA. Verify that
`%h/.local/share/factory/venv/bin/python` is executable and has the
[locked dependencies](../../requirements.lock). The [service](../../deploy/factory-qa-benchmark.service)
clears the environment. Shell overrides such as `ORCH_STATE_DIR`,
`ORCH_QA_BENCHMARK_REPO` and `ORCH_QA_BENCHMARK_PYTHON` do not carry over.
Verify the account can create or write the intended private history at
`%h/.local/state/factory/qa-benchmark/`. Resolve any mismatch before proceeding.

## First installation

Rehearse from a clean checkout of the trusted revision with the dependencies
above. The [schedule tests](../../tests/test_qa_benchmark_schedule.py) use a
disposable home, local main and real [offline controls](qa-benchmark.md).
They model enablement with a temporary link and never contact a service manager.

```sh
env -u ORCH_DB python3 -m pytest -q tests/test_qa_benchmark_schedule.py -k first_install
```

### Stage with the timer off

The wrapper's `units plan` and `units upgrade` require an old pair and
refuse this case. In a private detached directory, stage the
[service](../../deploy/factory-qa-benchmark.service) and
[timer](../../deploy/factory-qa-benchmark.timer) from the approved revision.
Compare both byte for byte. With installation authorization, recheck the
inventory and create only those two files under the verified user unit
directory (normally `~/.config/systemd/user/`). Use exclusive creation
(`open("xb")`) for each file. Even a dangling symlink blocks creation.
Record each new file for rollback. Never overwrite or follow an existing
name. Reload the user manager, compare the loaded paths, contents, target
and effective directives with the staged pair and confirm the timer is
disabled and inactive.

### Prove one manual run

With permission to run, check [history](#check-history) first using the
clean `status` command below. Expect exit 1 with `never-run` on empty state.
Account for any existing history and resolve unexpected failures or pending
work. Record the sample names, latest record, local main SHA and UTC start
time. Run the service command once as the intended user, record its exit
code and UTC end time, then check status again. Keep both results private.

```sh
/usr/bin/env -i HOME="$HOME" PATH=/usr/bin:/bin LANG=C.UTF-8 "$HOME/factory/deploy/qa-benchmark.sh" run
/usr/bin/env -i HOME="$HOME" PATH=/usr/bin:/bin LANG=C.UTF-8 "$HOME/factory/deploy/qa-benchmark.sh" status
```

Require all of the following before enabling the timer.

- Both commands exit 0. A lock overlap prints `skipped: run in progress`
  and can leave an old success healthy. Reject a skip, a stale or reused
  sample, or any uncertain attribution. Wait for the writer and start the
  check again with a new baseline.
- Exactly one new `runs/<sample_file>` matches `latest.json` and the manual
  JSON output plus `sample_file` and `checkout_revision`. Its start and
  finish fall inside this invocation. Both revision fields match the
  approved local main SHA after removing colons. Recheck main for drift.
- Require `passed`, `digest_valid: true`, a match to the
  [frozen digest](../../tests/fixtures/qa_provider_trial/manifest.sha256),
  all ten required controls passed, zero failed, skipped or missing,
  zero `provider_launches` and
  `github_comments`, and no gate effect. Status must report `healthy: true`,
  reason `ok` and this sample's finish as `last_success_at_utc`.

### Enable and observe separately

Recheck authorization, the single launch path, idle writers and the manual
sample's health. Only then enable and start `factory-qa-benchmark.timer`
in the user manager. Verify it is enabled and active with the intended
service and next elapse. The UTC slots are 00:37, 06:37, 12:37 and 18:37
with one minute of accuracy. `Persistent=true` can trigger one immediate
catch-up for missed slots after downtime.

Record the manual sample before activation. Separately match the first timer
trigger and service result in the user journal to another new sample at the
slot or catch-up. Repeat the revision, control and health checks. Until then
the first scheduled execution is unverified. A manual pass, an active timer
or a skipped invocation cannot prove it.

### Roll back first installation

On conflict, partial installation, failed controls or failed verification,
keep the timer off. If activated, stop and disable only the timer you added
and wait for any writer to finish. Verify ownership and unchanged contents
before removing only this attempt's new files and links. On drift, stop
and investigate. Reload the user manager and compare the inventory with
the recorded prior state, including the weekly evaluation. Retain private
history and failure records. Never clear locks or use `units rollback`
without a previous pair.

## Migration

The wrapper's `units` commands operate only on a detached copy. They never
call systemctl, install live files, start a run or change enablement.

### Dry run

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

### Upgrade the copy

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

### Roll back the copy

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

### Authorized migration or restoration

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
