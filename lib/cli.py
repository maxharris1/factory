"""Factory command-line entry point."""

from __future__ import annotations

import signal
import sys
from collections.abc import Callable

from lib import (
    harness_report,
    health,
    trace,
    waiter,
    worktrees,
)
from lib.dashboard_cli import main as dashboard_main
from lib.dispatch.helpers import _retry_of
from lib.poll_source import LivePollSource
from lib.pstack_models import rules_text
from lib.remote import SshTransport
from lib.status import main as status_main
from lib.update_check import moved_head_probe
from lib.version import FACTORY_VERSION
from lib.commands.common import (
    DB_ENV,
    PIDFILE_ENV,
    ROOT,
    StopAtBoundary,
    _device_pool,
    _machines_config,
    _machines_path,
    _poll_lock,
    _retired,
    _runtime_config,
)
from lib.commands.config import (
    _check_config,
    _check_ticket,
    _doctor,
    _install_skills,
)
from lib.doctor_runtime import doctor_runtime
from lib.commands.cloud_dev import _cloud_dev_worker
from lib.commands.qa import (
    _qa,
    _qa_runtime,
    _qa_worker,
)
from lib.commands.db import (
    _backup_db,
    _db_backup,
    _db_spill_detail,
    _gc,
    _init_db,
    _move_db,
    _restore_db,
    db_command,
)
from lib.commands.ownership import ownership_command
from lib.commands.poll import (
    _AfterPoll,
    _feeder,
    _moved_head_probe,
    _poll,
    _runtime,
)
from lib.commands.wait import (
    _orchestrator,
    _wait,
    _wait_autostart,
)
from lib.commands.experiments import experiments_command
from lib.commands.initiative import initiative_command
from lib.commands.knowledge import knowledge_command
from lib.commands.project import project_command
from lib.commands.ops import (
    _accounts,
    _classify,
    _eval_corpus,
    _eval_report,
    _linear_webhook,
    _log_message,
    _maint_weekly,
    _security_scan,
    _usage,
    _wait_brief,
)
from lib.commands.job_run import (
    MAX_BRIEF_BYTES,
    REQUEUED_EXIT,
    _fail_unfinished,
    _job_run,
    _proof_refusal,
    _settle_box,
    check_handoff_command,
)
from lib.commands.job import (
    _check_handoff,
    _harness_report,
    _job,
    _retry,
    _retry_refusal,
    _trace,
)

USAGE = """\
usage: orch <command> [options]
       orch --version

commands:
  check-config     validate orch.yml, machines.yml and factory.md
  config           show where your settings are, start new ones, or move them out of the checkout
  check-handoff    validate a local handoff body against a job
  review-group     verify grouped child PRs and optionally open their combined draft
  check-ticket     read-only preflight preview of a ticket draft against trusted settings
  install-skills   install the pinned pstack and router skills
  doctor           canary the pinned poteto-mode skill
  doctor-runtime   check PyYAML, markdown-it-py and the shared dispatcher database
  eval-report      weekly eval report from a local log directory
  eval-corpus      export a labeled corpus or cohort, or score offline classifier predictions
  experiments      offline reproducible experiment report comparing outcomes, attribution and recovery
  initiative       preview ready layers, authorize staged publication, and inspect initiative evidence status
  project          validate records, adopt checkouts, preview plans, check readiness and record activation
  knowledge        inspect, challenge, or supersede project-scoped knowledge claims
  log-message      log one manual bot-to-bot message to dispatcher.log
  poll             poll configured trackers and dispatch work
  qa-worker        claim qa jobs and run their cloud QA lanes
  cloud-dev-worker claim cloud-routed dev jobs and coordinate their sandboxes
  qa               check a QA runner, sweep expired evidence, or maintain a project's verification skill
  init-db          create and initialize the dispatcher database
  backup-db        back up the dispatcher database (orch poll does each cycle)
  db-backup        labelled backup to take before a manual write to orch.db
  restore-db       restore a missing dispatcher database from its backup
  move-db          check a dispatcher database moving to another host
  db-spill-detail  move bulky job detail out of the database (#653)
  db               read-only database checks: check-invariants
  ownership        whose tickets a shared repo's are: status, seed, takeover, adopt-database
  wait             block until the dispatcher queues a job for a bot
  job              run, heartbeat, finish or cancel a job
  gc               remove stale job worktrees with no changes
  cleanup          delete finished job checkouts on every device, or one bot's with --bot (#928)
  prune            free disk on the orch host: job checkouts, orch.db copies, /tmp, caches, bot homes (#2284)
  dashboard        write (and optionally push) the read-only status snapshot
  linear-webhook   serve the Linear webhook listener that marks issues dirty
  health           component heartbeats: report or forget (issue #92)
  heal             restart down or stale-code components (issue #107)
  settings         apply device settings asked for in Mission Control (#777)
  steer-run        run a Cursor or agy command on a device, steered from a spool
  status           read-only snapshot of the queue, devices and paused tickets
  retry            ask the dispatcher to restart a stuck ticket (kind=retry)
  trace            read-only: every job attempt on a ticket and its handoff verdict
  harness-report   read-only per-role, per-harness, per-model outcome report
  usage            per-account usage readings: migrate orch.db, record an external reading, refresh every pair (#772)
  accounts         prepare account folders, check sign-ins, run the dashboard sign-in broker
  maint-weekly     record one Sunday WSL VHDX shrink run (deploy/wsl-weekly)
  wait-brief       drain pending wait briefs: ask the configured model for each
  security-scan    drain pending security scans or export their predictions
  classify         drain pending change classifications or compare them with path holds currently recorded

check-config [--orch PATH] [--machines PATH] [--factory [owner/name=]PATH ...]
             [--allow-placeholders] [--digest]
  With no paths, checks orch.yml, machines.yml and the example factory.md
  files. When --orch is given, machines.yml is checked only with --machines.
  --allow-placeholders permits and reports REPLACE_WITH_ install values in
  orch.yml only; a machines.yml device with one is always skipped with a warning.
  Warns about uncommitted edits to a tracked orch.yml or machines.yml.
  --digest prints the sha256 of each effective config (base plus overlay).
  owner/name=PATH names the project a factory.md belongs to; a file with
  qa enabled needs it, and that project needs a qa_storage entry.
  A disabled or placeholder device is named on stderr and never scheduled.
  An unknown model name warns on stderr and still exits 0.

check-handoff [--job-id ID] --file PATH|- [--db PATH] [--brief PATH]
  Validate a local handoff body (file or stdin with -) against a job before
  posting to GitHub, running the same header, Estimate, live-section, approval
  and ## Proof checks as orch job done. --job-id defaults to $ORCH_JOB_ID.
  With neither --db nor --brief, prefers $ORCH_DB (opened read-only with
  spilled job-detail/<id>.json support) and falls back to $ORCH_JOB_BRIEF;
  passing --db or --brief alone uses only that source. Prints ok and exits 0
  when valid, prints each defect to stderr and exits 1 when invalid, or exits
  2 on usage, metadata or read errors.

check-ticket --repo OWNER/NAME --draft PATH|- [--title TEXT] [--label LABEL ...]
             [--orch PATH] [--factory PATH] [--checkout PATH]
             [--features-dir PATH] [--json]
  Preview what the backlog feeder will parse and decide for a local ticket
  draft (file or stdin with -) against trusted project settings, without
  touching live issues, credentials or orch.db. Resolves factory.md and the
  qa.verify feature map from orch.yml's factory_ref in --checkout (or the
  matching local checkout), or from explicit --factory and --features-dir.
  --json prints the same preview fields as a sorted JSON object. Exits 0
  when there are no defects, 1 when defects are reported (still printing
  the preview), and 2 on usage, config or read errors.

install-skills [--home PATH] [--project PATH] [--cloud] [--allow-unstable-checkout]
               [--remove-claude-extras]
  Symlink each pinned skill into ~/.claude/skills, ~/.agents/skills,
  and ~/.cursor/skills. --cloud copies them into the project at
  .claude/skills, .agents/skills, and .cursor/skills. A local install also
  links pstack's agents/ and docs/ into ~/.claude and writes
  ~/.claude/rules/pstack-models.md. --remove-claude-extras removes those
  three and leaves the skills.

doctor [--home PATH] [--project PATH] [--cloud]
       [--responses DIR] [--print-canary]
doctor --live [--home PATH] [--machines PATH] [--orch PATH]
       [--harness NAME]... [--timeout SECONDS] [--work DIR]
  Print a canary that asks the harness to name poteto-mode and quote
  a token from the pinned skill. Score the replies the owning bots
  write. Exit 1 if any harness did not load that version.
  --print-canary prints the prompt and does not read replies.
  --live starts every enabled harness (or each --harness) on each
  machines.yml device with its bot's waiter command, scores its
  reply, and names each failing harness@device. A harness refused in
  orch.yml is skipped. A harness past --timeout (default 600) is
  stopped. Run it as each bot: it reads only this user's waiter config.

eval-report --input PATH [--since TIME] [--until TIME] [--json]
eval-report --db PATH [--baseline PATH] [--since TIME] [--until TIME] [--json]
  Print the weekly eval report for one directory of fixtures or
  collected logs. It does not contact GitHub or Linear. --json prints
  either report as JSON.
  --db reads a backed-up orch.db and shows metrics, QA by runner and
  a release scorecard by project and ISO week. Coverage counts outcomes
  for delivery and escalations, delivered outcomes for reviews, escapes
  and cycle time, and jobs for tokens and cost. --baseline adds a second
  snapshot for comparison. Both snapshots must be plain SQLite files.
  Run gunzip -k on a .db.gz snapshot first.

eval-corpus export --db PATH [--since TIME] [--until TIME] [--repo PATH]
                   --out PATH
  Open an orch.db snapshot read-only and write sorted JSONL for tickets
  shipped within the bounds (UTC, YYYY-MM-DDTHH:MM:SSZ). Regressed
  tickets, overruled or not, are positive as soon as the regression
  lands. Clean and overruled tickets with no regression are negative
  once seven days have passed by --until or the latest transition.
  --repo fills files and a missing summary from read-only git show, and
  also mines git log for Revert commits and 7-day same-file fix commits.

eval-corpus cohort --db PATH [--since TIME] [--until TIME] [--cutoff TIME]
                   --out PATH
  Freeze a benchmark cohort from an orch.db snapshot opened read-only:
  one JSON object recording the pinned baseline revision, window,
  maturity cutoff (default --until or the latest transition), inclusion
  rules and adjudication source, then one record per shipped ticket in
  id order with project, work type, risk, merged revision, the first
  job's factory, skills and brief revisions, and QA results reported by
  the ship. Evidence after the cutoff is ignored, and an outcome the
  cutoff has not settled is labeled unknown.

eval-corpus score --corpus PATH --predictions PATH [--min-recall FLOAT]
                  [--max-fp-rate FLOAT] [--json]
  Score JSONL predictions ({"id", "flagged"}) against a JSONL corpus
  ({"id", "label", "source"}) and print tp, fp, tn, fn, recall,
  precision, f1 and fp_rate, plus missing and extra ids. A corpus id with
  no prediction counts as unflagged. Exits 2 when recall is below
  --min-recall or fp_rate is above --max-fp-rate, or the gated ratio is
  undefined. Exits 1 naming path:line on a malformed line.

experiments report --spec PATH [--pairs PATH] [--attribution PATH]
                   [--recovery PATH] [--shadow PATH]
                   [--db PATH [--since TIME] [--until TIME]]
                   [--release LABEL] [--out PATH] [--json]
  Publish a deterministic offline experiment report from an ExperimentSpec
  and approved trial records or read-only orch.db snapshots. Compares matched
  outcomes, QA attribution mistakes and recovery costs against the declared
  guardrails and stop conditions, identifies the candidate revision and
  rollback target, and reports what was measured alongside outstanding
  uncertainty without altering routing. Missing evidence cannot produce a win.
  --json prints canonical sorted JSON; --out writes the report atomically.
  Exits 0 on success, 1 on unreadable or invalid inputs, and 2 on usage errors.

initiative plan --spec PATH [--evidence PATH] [--acceptance PATH]
                [--configs PATH] [--factory OWNER/NAME=PATH ...]
                [--done ID ...] [--in-flight ID ...] [--blocked ID ...]
                [--merged ID ...] [--search-budget N] [--json]
initiative publish --spec PATH [--manifest PATH] [--resume PATH] [--store PATH]
                   [--configs PATH] [--factory OWNER/NAME=PATH ...]
                   [--authorize --actor ACTOR --tracker github|linear]
                   [--dry-run] [--evidence PATH] [--acceptance PATH]
                   [--done ID ...] [--in-flight ID ...] [--blocked ID ...]
                   [--merged ID ...] [--search-budget N] [--json]
initiative status --spec PATH [--evidence PATH] [--acceptance PATH]
                  [--merged ID ...] [--head SHA] [--strict] [--json]
  Preview an initiative ticket graph, authorize staged publication through
  the idempotent publisher, and inspect outstanding outcomes against approved
  intent even after child tickets merge. plan and publish --dry-run make zero
  tracker writes and print direct dependencies, temporary conflicts, ready
  layers, unmet claims and proof sources. Explicit publish requires
  --authorize --actor ACTOR --tracker github|linear, saves halted manifests
  atomically for safe --resume without duplicates, and leaves the graph
  inspectable on failed checks. Exits 0 on success, 1 on failed checks or
  unreadable inputs, and 2 on usage errors.

project init --record PATH --manifest PATH --state DIR
             [--orch PATH] [--features-dir DIR] [--json]
  Validate a new project's discovery record and manifest against orch.yml
  and feature maps. Registered repositories require adoption. On success,
  write only DIR/progress.json, carrying forward a recorded plan whose
  request still plans to the same digest and approval, apply and activation
  entries that still match the manifest and plan digest, and print a summary
  or the stored JSON. Stderr names each reused and dropped entry. A
  concurrent change to DIR/progress.json, including its creation, exits 2.
  Exits 0 on success, 1 on findings, and 2 on usage, configuration or I/O errors.

project adopt --checkout DIR --state DIR [--manifest PATH] [--record PATH]
              [--as-of YYYY-MM-DD] [--orch PATH] [--features-dir DIR] [--json]
  Inspect a registered local checkout read-only against orch.yml and an
  optional manifest (defaulting to import_registration) and discovery record,
  resolving journeys from --features-dir or the checkout's verify skill at
  trusted_ref. On success, write only DIR/progress.json, carrying forward
  matching recorded entries as init does (a moved base branch drops the
  plan), and print the discovery report (or JSON with --json). Exits 0 on
  success, 1 on findings, and 2 on usage, configuration, git or I/O errors.

project plan --state DIR --profile {web,content,service,python,custom}
             [--mode {create,adopt}] [--visibility {private,public}]
             [--create-owner OWNER ...] [--repo OWNER/NAME] [--checkout DIR]
             [--orch PATH] [--features-dir DIR] [--json]
  Preview creating or adopting a project from DIR/progress.json without
  contacting remotes or mutating checkouts or orch.yml. Saves the request,
  serialized plan, digest and rendered dry run into DIR/progress.json, keeps
  approval, apply and activation entries when the digest is unchanged and
  drops them otherwise, names both on stderr, and prints the dry run (or
  JSON with --json). Exits 0 on success, 1 on manifest findings,
  and 2 on usage, configuration, git or I/O errors.

project apply --state DIR --approver LOGIN --digest SHA256 [--rehearse DIR]
              [--orch PATH] [--features-dir DIR] [--json]
  Apply the plan recorded in DIR/progress.json once LOGIN, a trusted
  approver in orch.yml, approves its digest. Without --rehearse it exits 2
  before reading anything. Live provisioning is unavailable.
  Apply revalidates the manifest and plan against orch.yml. Create writes
  the repository, files, labels and staged registration under the rehearsal
  directory. Adopt rechecks the recorded checkout and reports all planned
  operations and host-only tasks without changing the checkout, tracker,
  rehearsal directory or orch.yml.
  Both modes record approval and apply in DIR/progress.json. Apply holds
  DIR's lock from reading the plan to recording it, so a concurrent plan
  waits for it and then fails if apply changed DIR/progress.json since
  that plan read it.
  After a partial failure, apply records the halt, host-only tasks and exact
  remaining steps. Rerun it to resume. Success prints "remaining: none" and
  repeating an unchanged apply makes no writes. Use --json for the record.
  Exits 0 on success, 1 on remaining operations, findings, provisioning halts
  or recorded tracker errors, and 2 on usage, configuration or other I/O
  errors. Failures before the first write attempt or while inspecting
  remaining steps leave progress.json unchanged.

project doctor --state DIR --evidence PATH [--factory PATH] [--orch PATH]
               [--features-dir DIR] [--checkout DIR [--ledger PATH] [--as-of DATE]] [--json]
  Read-only. Re-validate the manifest in DIR/progress.json against orch.yml,
  then assess the readiness proofs, QA runs and pilot evidence in the YAML at
  PATH, using --factory's qa config to decide whether the pilot needs QA.
  Prints each readiness remedy and pilot repair with its stable key, where to
  resume, and whether activation is recommended (always an operator call), or
  JSON with --json. Exits 0 when activation is recommended, 1 on manifest or
  factory.md findings or incomplete evidence, and 2 on usage, configuration,
  malformed evidence or I/O errors.
  With --checkout, also runs the drift check below for this project and exits
  1 on any current drift finding.

project drift --targets PATH [--ledger PATH] [--as-of DATE] [--orch PATH] [--json]
  Read-only health check for periodic upkeep, idle projects included. PATH
  lists projects as {state, evidence, checkout} paths relative to it. Each
  project is checked on its own against its trusted_ref in the checkout:
  orch.yml registering another ref, the ref moving off the evidence's
  `revision`, manifest journeys whose feature file or source paths are gone,
  and evidence whose `recorded` date is missing or over 30 days old. An
  unreachable checkout or unreadable state is its own finding and never stops
  the other projects. --ledger keeps one incident per problem across scans and
  marks it resolved, with when and at which revision, once a scan no longer
  sees it. Prints the current findings. Exits 0 with none, 1 with any, and 2
  on usage or I/O errors.

project activate --state DIR --evidence PATH [--factory PATH]
                 [--authorize] [--actor LOGIN] [--orch PATH] [--features-dir DIR] [--json]
  Require explicit --authorize and --actor before reading any files. Run the
  doctor assessment, check that LOGIN is a trusted reviewer in orch.yml, then
  require passing readiness checks and a delivered, non-simulated pilot.
  Record activation only in DIR/progress.json and print the remaining host
  tasks or the activation record with --json. Leave orch.yml and factory.md
  unchanged. Exits 0 on success, 1 on refusal or findings, and 2 on usage,
  configuration, malformed evidence, concurrent progress changes or I/O errors.

knowledge inspect --caller ID [--role operator|driver] (--repo OWNER/NAME | --project ID)
                  [--owner ID] [--subsystem S]... [--initiative ID] [--ticket ID]
                  [--include-global] [--claim-key K | --claim-id ID]
                  [--include superseded|expired|conflicting|overridden|revoked]...
                  [--orch PATH] [--db PATH] [--json]
knowledge challenge --caller ID [--role operator|driver] (--repo OWNER/NAME | --project ID)
                    [--owner ID] [--subsystem S]... [--initiative ID] [--ticket ID]
                    [--include-global] --claim-id ID --expected-fingerprint SHA256
                    [--expected-version N] --statement TEXT --reason TEXT --ref REF
                    [--url URL] [--orch PATH] [--db PATH] [--json]
knowledge supersede --caller ID [--role operator|driver] (--repo OWNER/NAME | --project ID)
                    [--owner ID] [--subsystem S]... [--initiative ID] [--ticket ID]
                    [--include-global] --claim-id ID --expected-fingerprint SHA256
                    [--expected-version N] --statement TEXT --reason TEXT --ref REF
                    [--url URL] [--authority LEVEL] [--base-revision SHA]
                    [--evidence KIND LOCATOR SUMMARY]... [--orch PATH] [--db PATH]
                    [--json]
  Authorize --caller against orch.yml trust roots within one registered
  project's scope in --db (default $ORCH_DB). inspect is read-only and lists
  in-scope claims with why each is current, its provenance and the
  fingerprint and version an edit must name. challenge and supersede record
  provenance via compare-and-swap on --expected-fingerprint (and optional
  --expected-version); supersede requires an operator caller and enforces
  base-revision and supporting --evidence gates on protected or elevated
  policy claims. Exits 0 on success, 1 on a refusal (its code and message,
  as JSON on stdout with --json, else on stderr), and 2 on usage or
  configuration errors.

log-message --repo OWNER/NAME [--pr N] --from BOT --to BOT [--kind KIND]
            [--log PATH]
  Append one line to dispatcher.log for a bot-to-bot message sent by hand
  instead of a scripted handoff. eval-report counts these lines. --log
  defaults to dispatcher.log beside $ORCH_DB; --kind defaults to handoff.
  Exits 2 and writes nothing on a bad repo, pr, bot or kind.

qa-worker [--db PATH] [--orch PATH] [--once] [--tick-seconds N]
  Claim queued qa jobs and coordinate their cloud lanes (docs/SPEC.md 4.2.2).
  Holds no build slot and makes no model call. --once runs one tick.
  Only one worker may hold the database's qa-worker lock. With no QA runner
  registered it claims nothing.

cloud-dev-worker [--db PATH] [--orch PATH] [--once] [--tick-seconds N] [--max-lanes N]
  Claim cloud-routed dev jobs (venue="cloud") and coordinate their sandboxes.
  Holds no local device slot and requires no credentials inside sandboxes.

qa upkeep-request --repo OWNER/NAME --occurrence KEY [--orch PATH] [--db PATH]
  Request a verification maintenance pass. Supply the same key for retries
  of the same event. A new key joins any open pass for the project.

qa upkeep-show PASS_ID [--db PATH]
  Print the saved brief, scope, result and correction PR as JSON.

qa upkeep-complete PASS_ID --result {clean,blocked,changed} --report TEXT [--correction-pr NUMBER] [--db PATH]
  Record the result. A changed result requires a PR number in the pass's
  repository. The pass stays open until the poller sees that PR close or merge.

qa smoke --repo OWNER/NAME --runner NAME [--orch PATH] [--probe-project CHECKOUT]
  Check a host is ready for Live App QA before any real run: the project
  has a qa_storage entry, the runner answers a ping, the evidence root
  exists, and a synthetic result.json can be written and read back where
  the dashboard reads lane evidence. Removes everything it wrote, never
  creates the evidence root, posts no GitHub comment, signs no link and
  launches no lane. Prints one ok/fail line per check; exits 1 if any fail.
  With --probe-project, run setup, boot, health and fixture loading from
  CHECKOUT's committed HEAD in a disposable local-docker container. Enable
  qa in factory.md and prepare the image locally. Only loopback is available.

qa sweep --repo OWNER/NAME [--orch PATH] [--dry-run]
  Delete objects under qa/<name>/ in the project's qa_storage bucket whose
  LastModified is older than qa_storage.lifecycle_days (default 30). Never
  lists or touches packs/. Prints one deleted line per key and a count.
  --dry-run prints the keys it would delete and deletes nothing. Exits 1
  if the repo has no qa_storage entry or the store fails.

poll [--db PATH] [--orch PATH] [--machines PATH] [--once] [--pidfile PATH]
  Poll GitHub and Linear, apply dispatcher transitions, and deliver work.
  --once runs one complete poll cycle. --db defaults to $ORCH_DB.
  --once exits 1, naming the source, when a GitHub, Linear or ticket
  read fails; the cycle still runs to its end first.
  Each poll also releases device slots whose worker is confirmed gone and,
  for a remote device holding a slot, runs one SSH check; a device that
  fails every check for 60 minutes marks its running jobs stuck (F2-02).
  --machines defaults to your machines.yml; without that file
  no device is checked.
  Only one poller may hold the database's lock. The holder writes its pid
  to --pidfile, else $ORCH_POLL_PIDFILE, else poller.pid beside the
  database, and removes it on exit, including on SIGTERM. When orch.yml
  sets dashboard.push, each cycle (or every dashboard.push.every_minutes)
  starts `orch dashboard push --once` in the background; a push failure
  is one log line and never stops polling.

init-db [--db PATH] [--orch PATH]
  Create and initialize the database without polling or delivering work.

backup-db [--db PATH] [--backup PATH]
restore-db [--db PATH] [--backup PATH]
  `orch poll` backs the database up after its cycles (#66) with SQLite's
  online backup API, swapped into place atomically. --backup defaults to
  $ORCH_DB_BACKUP, else ~/.local/share/factory/backup/orch.db; a path in the
  database's own directory is refused. A failed cycle backup is one
  poll_errors row and polling goes on. $ORCH_DB_BACKUP_EVERY (seconds,
  default 21600; 0: every cycle) spaces the rolling backups out; a failed one is
  retried the next cycle, and orch poll exits 1 on a value that is not a
  whole number. backup-db takes one by hand.
  restore-db restores a missing database from the backup after an
  integrity check: exit 0 restored, 3 no backup, 1 when the database
  already exists or the backup is bad. A -wal, -shm or -journal the missing
  database left behind is renamed to <name>.stale-<ns> (deleted when empty),
  so SQLite cannot replay it over the backup. deploy/poller-service.sh start
  and ensure run it when the database is missing.

move-db drained --db PATH
move-db manifest --db PATH --out PATH --source-host HOST --to HOST
                 --retired LINE
move-db check --db PATH --manifest PATH
move-db unlocked --db PATH
move-db merge-detail --from DIR --to DIR
  deploy/orch-move.sh runs these on copies taken with backup-db, each
  opened read-only. drained exits 0 when the copy has no running job and
  no held device slot, 1 (printing both counts) when it has, and 2 when
  it is missing or unreadable. manifest writes --out as JSON (the copy's
  sha256, per-table row counts, integrity, the hosts, the --retired line,
  the time and the sha256 of each file in the job-detail/ beside the copy)
  and exits 1, writing nothing, unless the copy passes integrity_check and
  every spilled job row has its job-detail file. check prints each table's
  row count and exits 0 when the copy has the manifest's sha256, passes
  integrity_check, the manifest has a retired line, each job-detail file
  the manifest names is beside the copy with its sha256, and every spilled
  job row has its file; otherwise it exits 1 saying which failed.
  unlocked reads the live database's locks, never the database: it exits
  0 when no poller holds PATH.lock and no `orch wait` holds a
  waiter-<bot>.lock beside PATH, 1 (naming each held lock) when one does.
  merge-detail copies each job-detail file in --from into --to and exits
  1, copying nothing, when a file already in --to differs from its --from
  copy by more than keys the --from copy adds.

db check-invariants [--db PATH]
  Opens the database read-only (--db or $ORCH_DB) and reports rows the
  current schema forbids: jobs with an unknown state or action,
  ticket_state with an unknown workflow_state, ticket_transitions with an
  unknown state or an edge that is_allowed_transition refuses for its
  source, and device_slots rows without a running job. Exits 0 printing
  ok, 1 printing one line per violation, 2 when the database is missing
  or unreadable.

db-backup <label> [--db PATH] [--dir PATH]
  Run this before any manual write to orch.db (#654). Copies the database
  with the online backup API to --dir/orch-<UTC stamp>-<label>.db; --dir
  defaults to manual/ beside the backup-db path. It then keeps the newest 5
  labelled backups plus any under 48 hours old and deletes the rest with
  their -wal and -shm files; `orch poll` prunes the same way once a day.
  label: letters, digits, '.', '_' and '-', at most 64. Exit 1 on failure.

maint-weekly record --db PATH
  Record one Sunday WSL VHDX shrink run (deploy/wsl-weekly/weekly.ps1 sends
  it through wsl-steps.sh). Reads a JSON object on stdin: run_id, outcome
  (shrunk, skipped or failed), reason, and vhdx_before, vhdx_after,
  used_before, used_after in bytes or null. Writes the one-line summary to
  maint-weekly-last.txt beside PATH. A failed run raises maint-weekly-failed
  in needs-attention and queues one grok wake per run_id; a shrunk run
  clears the flag. Never creates PATH; the summary is written first. Exit 1
  on a bad payload, a failed write, a missing PATH on a failed run, an
  unreadable PATH, or a failed run when no wake could be queued (this
  checkout's origin names no repo).

wait-brief drain [--db PATH] [--orch PATH] [--no-local-overlay]
  Generate the brief for each pending wait_briefs row in PATH (default
  $ORCH_DB) whose ticket still shows that wait, using the wait_brief section
  of --orch (default orch.yml; REPLACE_WITH_ values are allowed). Ready briefs
  appear in inbox.json on the next dashboard snapshot. Writes no table but
  wait_briefs and never creates PATH. Prints the outcome counts, busy when
  another drain holds the lock, or wait-brief disabled when the section is
  missing or its api_key_env variable is unset or blank. --no-local-overlay
  ignores orch.local.yml; the poller passes it when ORCH_NO_LOCAL_OVERLAY is
  set. Exit 0 drained, busy or disabled; 1 invalid orch.yml, missing
  database or drain error; 2 usage, including no --db and no $ORCH_DB.

security-scan drain [--db PATH] [--orch PATH] [--no-local-overlay]
  Scan each pending security_scans row in PATH (default $ORCH_DB) once,
  using the security_scan section of --orch (default orch.yml;
  REPLACE_WITH_ values are allowed). A row with no sensitive surface is
  skipped without a call. Writes no table but security_scans and never
  creates PATH. Prints the outcome counts, busy when another drain holds the
  lock, or security-scan disabled when the section is missing, its mode is
  off or its api_key_env variable is unset or blank; a disabled drain exits
  before PATH is resolved. --no-local-overlay is as for wait-brief drain.
  Exit 0 drained, busy or disabled; 1 invalid orch.yml, missing database or
  drain error; 2 usage, including no --db and no $ORCH_DB.

security-scan predictions --db PATH --out PATH
  Open PATH read-only and write the newest clean, findings or skipped scan
  of each ticket to --out as sorted JSONL ({"id", "head", "flagged"}) that
  eval-corpus score --predictions reads. Never creates PATH; a database
  with no security_scans table writes an empty file. Prints predictions=N.
  Exit 1 when PATH is missing or unreadable or --out is PATH; 2 usage.

classify drain [--db PATH] [--orch PATH] [--no-local-overlay]
  Classify each pending change in PATH (default $ORCH_DB) once using the
  change_classifier section of --orch (default orch.yml). Writes only to
  change_classifications and never creates the database. Prints outcome
  counts or busy if another drain holds the lock. If the section is missing,
  its mode is off or its api_key_env variable is unset or blank, prints
  classify disabled before resolving PATH. --no-local-overlay ignores
  orch.local.yml as for wait-brief drain. Exits 0 when drained, busy or
  disabled, 1 for invalid orch.yml, a missing database or a drain error,
  and 2 for usage errors, including no --db and no $ORCH_DB when enabled.

classify compare --db PATH [--json] [--predictions-out PATH]
  Open the database read-only and compare each ticket's newest ready
  classification with the path holds currently recorded in ship_holds.
  Cleared holds do not count. Print both_held, classifier_only,
  hold_paths_only, neither and decision_flags as counts or one sorted JSON
  object with --json. Use --predictions-out to write sorted JSONL for
  eval-corpus score --predictions. Never creates the database. Exits 0 on
  success, 1 for a read or export error or if --predictions-out names the
  same file as --db, and 2 for usage errors.

db-spill-detail [--db PATH] [--dir PATH] [--dry-run | --vacuum]
  Move bulky job detail out of the database (#653, #1777). --dry-run opens
  the database read-only, takes no lock and prints the survey: rows and
  inline bytes for live, replayable and cold jobs, the skill_preflight file
  maps the run would strip and the inline bytes that frees, the bytes the
  cold spill would move once they are stripped, the rows whose detail is not
  a JSON object, and the ten largest inline keys as they are now. Without it the command holds the poller's lock (it
  refuses while `orch poll` runs), writes --dir/orch-<UTC stamp>-pre-spill.db
  with db-backup's labelled backup (--dir defaults to manual/ beside the
  backup-db path) and exits 1, changing no row, unless that copy passes
  PRAGMA integrity_check. It then drops the per-path "files" map from the
  inline skill_preflight of every job that is not queued or running, keeping
  its count as checked_count and adding ok (#2290); a skill_preflight already
  in job-detail/<id>.json keeps its map. It then moves the fixed keys
  (lib/job_detail.py SPILLED) of every job and each key over 1 KB of every
  cold job to job-detail/<id>.json beside the database, and prints the maps
  stripped, the rows and inline bytes moved and the backup path. A rerun moves nothing new. --vacuum then
  runs VACUUM and wal_checkpoint(TRUNCATE) and prints the database size
  before and after; it exits 1 before the backup while any `orch wait`
  holds a waiter-<bot>.lock beside the database. Sequence: run --dry-run
  against the live database, stop the poller and the waiters, run with
  --vacuum, start them again. To undo, stop them, move orch.db and its -wal
  and -shm aside, and run `orch restore-db --db PATH --backup <printed
  backup path>`; leave job-detail/ in place. A merged read takes from
  job-detail/<id>.json only the keys the row's "spilled" key names, so the
  restored rows read as before the run, file maps included. Afterwards
  merged readers (the dispatcher, the dashboard, briefs) see each job's
  detail as before, except that a stripped skill_preflight has no "files"
  map; a raw SQL read of jobs.detail sees the slim row, whose "spilled" key
  names the keys now in job-detail/<id>.json.

wait <bot> [--db PATH] [--machines PATH] [--orch PATH]
  <bot> is claude-bot, codex-bot, cursor-bot, or gemini-bot. Blocks until the
  dispatcher database has a queued job for that bot and a device in
  machines.yml (--machines, default yours) has a free slot for
  its harness, claims both, prints one JSON line (with "device" and
  "remote"; a remote job also has "workdir"), and exits 0. Without
  --autostart it never starts a harness. --db defaults to $ORCH_DB.
wait <bot> --autostart [--db PATH] [--machines PATH] [--harness-config PATH]
                       [--orch PATH] [--state-dir DIR]
  Run as the bot's own user. Loops: claims the bot's next job on a box
  slot, writes its standard brief (with the repo's factory.md prose, read
  from orch.yml's factory_ref with gh) to DIR/jobs/<job-id>/brief.md, runs
  `orch job run <bot> <job-id> --worktree -- COMMAND` in its own session
  with the brief on stdin and in ORCH_JOB_BRIEF, and waits again. COMMAND
  is the argv in --harness-config (default
  ~/.config/factory/waiter-<bot>.yml: `bot` and `command`, owned by this
  user, writable by no one else); nothing from a job is added to it.
  --orch defaults to your orch.yml; --state-dir to
  ~/.local/state/factory/waiter-<bot>. A job with no standard brief, or
  whose start fails, is failed for T6. SIGTERM exits 0 and leaves running
  jobs alone. Run it under deploy/waiter-service.sh or
  deploy/orch-waiter@.service so it restarts by itself.

job run <bot> <job-id> [--db PATH] [--machines PATH] [--interval SECONDS]
        [--worktree] [--work-root DIR] [--git-url-template URL]
        [--status-file PATH] [--follow-grace SECONDS] -- COMMAND [ARG ...]
  Run COMMAND (the harness) with an orch-owned heartbeat: one heartbeat
  before it starts (a job that is not running is refused and nothing
  runs), then one every --interval seconds (default 15, or a third of the
  job's timeout_seconds if shorter; an override is capped at 30 seconds
  and at a third of the timeout, so a live job never shows as stale). The heartbeat stops when COMMAND exits, when the job
  is no longer running, or when this process dies. SIGTERM and SIGHUP are
  forwarded to COMMAND; a Ctrl-C reaches COMMAND through the process group.
  A signal before COMMAND starts means it never runs. Exits with COMMAND's
  status; never finishes the job. COMMAND gets ORCH_JOB_ID, ORCH_JOB_BOT,
  ORCH_TEST_SUITE_MAX (the placed device's test_suite_max) and ORCH_DB.
  Telemetry (issue #93): `claude -p` gets --output-format stream-json
  --verbose and `codex exec` gets --json; COMMAND's stdout is logged to
  events.jsonl in $ORCH_JOB_STATE_DIR (else telemetry-<bot>/<job-id>
  beside the database), capped at 20 MB and rotated,
  and a scrubbed summary goes to the job_telemetry table with each
  heartbeat and at exit, with the agent's plan, current and last finished
  task and sub-agents (issue #147). ORCH_TELEMETRY=counters keeps the
  counters but stores no such text; ORCH_TELEMETRY=off runs COMMAND as given.
  ORCH_REPLAY_ROOT publishes only the normalized stream.jsonl, group-readable,
  under <root>/<bot>/<job-id> (issue #3056).
  The job must hold the device slot orch wait claimed for this bot. On a
  remote device COMMAND runs there as the bot's user over the device's
  ssh_alias (ssh -l <bot> -- <alias>), under its login shell (bash -lc),
  in <workdir_root>/jobs/<job-id>, with ORCH_JOB_ID, ORCH_JOB_BOT,
  ORCH_TEST_SUITE_MAX, ORCH_JOB_DEVICE and ORCH_JOB_WORKDIR. There it is
  launched detached (setsid) with its own files in
  <workdir_root>/jobs/<job-id>.run/<tag>/
  (stdin, pid, log, handoff, exit), and its stdin is the brief: the file
  $ORCH_JOB_BRIEF, else this process's stdin when that is a regular file.
  orch job run follows it with short ssh calls, relays its log to stdout,
  and rides out a dropped link, retrying with backoff; SIGTERM, SIGHUP,
  Ctrl-C or the job ending elsewhere stop the remote worker. It is
  recorded as run-died only when the device confirms the worker gone
  without an exit status, or gives no certain answer for --follow-grace
  seconds (default 1800). When COMMAND
  ends the slot is released once the worker is confirmed gone (a remote
  worker still running is sent SIGTERM first); otherwise it stays held for
  the poller to confirm.
  How COMMAND ended is recorded in job_events while the job still runs
  (#91). If its harness never started (no worker, or it was never
  exec'd), the job is requeued, no round charged, in the step that frees
  the slot.
  --worktree runs COMMAND in the job's checkout on the device it is placed
  on, at the job's head or the default branch, exported as
  ORCH_JOB_WORKTREE. On the box that is a git worktree of one shared clone
  per repo under --work-root (else $ORCH_WORK_ROOT, else ~/factory-work);
  when COMMAND exits it is removed and pruned, unless it has uncommitted
  changes or unpushed commits; then it is kept and logged. On a remote
  device orch first checks over ssh that git, gh and COMMAND's binary exist
  under bash -lc, then clones or fetches the checkout into
  <workdir_root>/jobs/<job-id> (on the job's branch when its tip is the
  head) and copies $ORCH_JOB_BRIEF, if set, to <job-id>.brief.md beside it
  (ORCH_JOB_BRIEF then names that copy); the checkout is kept. If that
  check or the checkout fails, nothing runs: the job is requeued and its
  slot freed (no round or attempt charged), with one line saying why, and
  the exit status is 75. The git remote is --git-url-template, else
  $ORCH_GIT_URL_TEMPLATE, else https://github.com/{repo}.git.
  --status-file PATH: when this exits, its exit status is written to PATH
  (mode 600); the autostart waiter uses it to finish a remote run after a
  waiter restart.
job cancel <job-id> [--db PATH] [--reason TEXT]
  Cancel a queued job (an operator command, not a bot's): it never runs,
  T6 never retries it, and its dedupe key stays, so the comment that
  queued it queues nothing again. Exits 1 for a running or finished job
  (a running one's worker must be stopped first) and 2 for an unknown one.
job heartbeat <bot> <job-id> [--db PATH]
job done <bot> <job-id> (--handoff COMMENT-ID | --failed) [--db PATH]
         [--orch PATH]
  heartbeat keeps a running job out of the T6 timeout. done finishes it
  with the handoff comment ID; --failed hands it to T6. Repeating the
  same done is a no-op. --handoff first reads the comment from GitHub
  and checks it against the job (#191): the repo, the PR, an author that
  orch.yml's trusted_logins lets speak for <bot>, and the header's kind,
  from, role, head and round. One that does not fit is submitted-invalid:
  exit 1, the job keeps running, and the ticket is flagged needs-attention
  once; the third fails the job for T6. A GitHub read that fails exits 1
  and changes nothing.

gc [--work-root DIR] [--older-than HOURS] [--dry-run]
  Report and remove job worktrees older than HOURS (default 24) whose
  owning process is gone and that have no uncommitted changes or unpushed
  commits; prune each shared clone. Kept worktrees are reported with the
  reason. Exits 1 if a record could not be read or removed.

dashboard snapshot [--db PATH] [--log PATH] [--out DIR] [--orch PATH]
                   [--machines PATH] [--refresh SECONDS]
  Open the database read-only (SQLite mode=ro), read the tail of
  poller.log, and atomically write a redacted status.json and a static
  index.html to --out. --db defaults to $ORCH_DB; --log to $ORCH_POLL_LOG
  or poller.log beside the database; --out to $ORCH_DASHBOARD_DIR or
  dashboard/ beside the database. --refresh (15 to 30) overrides
  dashboard.refresh_seconds. There is no live server.

dashboard push [--db PATH] [--log PATH] [--out DIR] [--orch PATH]
               [--machines PATH] [--once]
  Snapshot, then send it with orch.yml's dashboard.push transport every
  dashboard.push.interval_seconds (15 to 30); --once sends one (what
  `orch poll` runs each cycle). Files go to temp names, then one ssh
  renames both into place. With no transport configured it logs one
  line and exits 0 without reading or writing.

linear-webhook serve [--db PATH] [--orch PATH] [--bind HOST:PORT]
  Serve orch.yml's linear_webhook: POST on linear_webhook.path only, a
  Linear-Signature HMAC-SHA256 checked against the secret in
  linear_webhook.secret_file (mode 600, never printed), a webhookTimestamp
  within 60 seconds, a 1 MiB body cap and Linear's source IPs when visible.
  A signed Issue or Comment for a configured Linear project upserts one
  linear_dirty row in the existing database; nothing else is done. --bind
  overrides linear_webhook.bind. Exits 2 when no webhook is configured.

health [--db PATH] [--machines PATH] [--orch PATH] [--json]
  Print each component's heartbeat (poller, waiters, Linear listener,
  tunnel, dashboard writer, device probes) as up, stale or down, with
  last-seen in ET, pid and device, and each queued harness job with no
  live waiter on an eligible device ("no waiter for <harness>"). A
  component machines.yml or orch.yml expects that has never beaten is
  down. A poller, waiter or listener whose heartbeat names another commit
  than the checkout shows "stale code". Also measures disk and inode use
  of the box's filesystems and, over SSH, of each probed device's
  workdir_root, with an inode alert at 85%. Reads orch.health.db beside
  the database. Exits 3 when a component is down, a queued job has no
  waiter or inode use is at 85% or more, 1 when orch.health.db cannot be
  read, else 0.
health forget <component> [--db PATH] [--device NAME] [--bot BOT]
  Remove a retired component's rows.

heal --health-json PATH|- [--state DIR] [--deploy DIR] [--config DIR]
     [--machines PATH] [--orch PATH] [--device NAME] [--dry-run]
  Read `orch health --json` and restart, through its own deploy/ service
  script, each component on this device that this account owns
  (~/.config/factory autostart flags) and that is down, or runs stale code
  and is idle. Never overrides a *.stopped hold; at most 3 restarts per
  component in 30 minutes. Logs to self-heal.log in the state directory
  and escalates to the Factory webhook when a component cannot be fixed or
  flaps. Never calls an LLM and never signals a job. deploy/self-heal.sh
  runs it every 2 minutes. A stale-code waiter is drained first
  (waiter-<bot>.drain: it claims nothing and confirms in
  waiter-<bot>.drain.ack) and restarted only once it has confirmed and has
  no running job.
heal deploy [--state DIR] [--checkout DIR] [--machines PATH] [--orch PATH]
            [--device NAME] [--dry-run]
  Fast-forward the checkout to origin/main (issue #219), keeping local
  edits to machines.yml, orch.yml and deploy/install.sh. Only the
  checkout's owner pulls. A conflict, local commits or other local edits
  leave the checkout unchanged and escalate once. Runs
  `deploy/install.sh --update` when deploy/ or requirements.txt changed,
  and `orch install-skills` when skills/ changed. A box holding a job is
  left on its old HEAD and retried next pass (issue #297).
  deploy/self-heal.sh runs it before each heal pass.
heal devices [--state DIR] [--db PATH] [--checkout DIR] [--machines PATH]
             [--orch PATH] [--dry-run]
  Bring each enabled remote device's factory checkout (machines.yml
  factory_root) to this checkout's HEAD on main and run install-skills
  there (issue #297). A device with a job on it is skipped and retried next
  pass; local edits on a device are never discarded (refused, escalated
  once). --dry-run prints each target's state and writes nothing.
  deploy/self-heal.sh starts it detached after each heal pass.

settings apply [--state DIR] [--orch PATH] [--machines PATH] [--deploy DIR]
               [--config DIR]
  Apply each new request in orch.yml dashboard.settings.spool (enabled,
  slot_max or drain of one device, asked for by the approver on the
  Machine screen): back up machines.yml, edit that one line, restart the
  poller and this account's waiters, and append to settings-audit.jsonl in
  the state dir. Without dashboard.settings it does nothing. Exits 1 when a
  restart failed (the backup is restored) or the spool cannot be read.
  deploy/self-heal.sh runs it before each health step.

status [--db PATH] [--machines PATH] [--orch PATH]
  Print the queue, each device's slots and running jobs, Grok wakes,
  paused and stuck tickets, the feeder, the webhook and component health,
  read-only. A database without the dispatcher tables shows the empty
  state. --db defaults to ORCH_DB. Exits 1 when the database or a given
  config file cannot be read, else 0.

retry <owner/repo>#<n> --reason TEXT [--force] [--db PATH] [--machines PATH]
  Post a grok-bot kind=retry comment ("Retry requested: TEXT") on a GitHub
  ticket (owner/repo#n or its PR or issue URL) through gh with the token
  variables unset; the dispatcher then resumes the step that got stuck for
  one more attempt (docs/SPEC.md 4.2 TR). The gh login must be a
  trusted_logins login for grok-bot. With --db or $ORCH_DB readable, it
  first refuses (exit 1, nothing posted) a ticket that is not stuck or has
  a queued or running harness job; --force skips that check, and the
  dispatcher still refuses either case. A running job on a remote device
  that is disabled in --machines (default machines.yml) or failed its last
  probe is not refused: the dispatcher settles it as lost and requeues it
  (#663). Linear tickets are out of scope.
  Prints the new comment id. Exits 2 on a bad ticket or empty reason, 1
  when refused or the post fails.

trace <owner/repo>#<n> [--db PATH] [--json]
  Print one line per job attempt on the ticket (owner/repo#n or its PR or
  issue URL): job id, action and recipient, attempt, state, host, exit, the
  handoff comment, the dispatcher's result and reason (issue #1016), and the
  exits of earlier executions a requeue resumed.
  Read-only: opens --db (default $ORCH_DB) with mode=ro, no GitHub call.
  --json prints a JSON list. Exits 2 on a bad ticket, 1 when the database
  cannot be read.

harness-report [--db PATH] [--since TIME] [--repo OWNER/NAME] [--json]
  Print one row per role, harness and model, split by the ticket's risk and
  whether a plan job ran first, marked sampled when a share draw picked the
  harness the job ran on and default otherwise. Each row counts tickets and
  jobs and shows the share, rounds to approve, verdicts, fix rounds,
  first-push CI, changed lines, minutes, tokens and cost; a measure shows
  its mean and (n), the count measured, and - means unknown. --since
  YYYY-MM-DDTHH:MM:SSZ counts jobs created at or after it. --repo matches
  case-insensitively. --json prints the same rows as a JSON list.
  Read-only: opens --db (default $ORCH_DB) with mode=ro, no GitHub call,
  starts no job. Exits 2 on a bad --since or a missing database, 1 when the
  database cannot be read.

usage migrate [--db PATH]
  Key the usage readings on the account (#772). Takes the labelled backup
  usage-accounts (as db-backup does) first, then adds usage_readings.account
  filled with <harness>-default and the account-keyed tables, seeding
  usage_account_readings from usage_readings. `orch poll`
  runs it at start. Says whether it migrated; a second run changes nothing.
  --db defaults to ORCH_DB. Exit 1 when the backup or the migration fails.

usage record --account ID --window five_hour|seven_day|weekly --used FRACTION
             --resets-at EPOCH [--observed-at EPOCH] [--db PATH] [--machines PATH]
  Store one usage reading for an account machines.yml declares with
  harness: external (Grok), whose usage no factory process can read, or
  harness: cursor, as the fallback when orch usage refresh reads no live
  number. Claude, Codex and Gemini accounts are read at each job's start
  and are refused. --used is the used fraction, 0 to 1;
  weekly is stored as seven_day. --resets-at is whole epoch seconds
  within 30 days of now.
  --observed-at defaults to now and may be at most 300 seconds ahead.
  A reading no newer than the stored one is not written: it prints
  "kept newer reading" and exits 0. --db defaults to $ORCH_DB, --machines
  to your machines.yml. Exits 2 and writes nothing on an
  unknown account or one with an automatic source, a bad value, an
  unknown option, or a usage_readings table without the account column
  (run orch usage migrate first); 1 when the database cannot be written.

usage refresh [--db PATH] [--machines PATH] [--json]
  Run the account doctor once, as orch accounts doctor does: it replaces
  the account_signins rows and raises or clears account-signin flags.
  Then read usage for each signed-in pair with the scripts a job's start
  uses, store the readings, and create no job row. Prints one line per
  pair, <account>@<device> <status> 5h <percent or -> 7d <percent or ->,
  then "read now", the reading's age and source, or why it was not read,
  and a count line per outcome; --json prints the pairs as a JSON list.
  Cursor is read live on its device; when that read gives no number the
  account keeps its orch usage record readings. The orch process reads no
  credential file and signs nothing in; the Cursor reader reads the
  account's own login on its device and the token never leaves it. Run
  orch usage migrate first.
  --db defaults to $ORCH_DB, --machines to your machines.yml.
  Exits 0 after a pass whatever the statuses, 2 on a refused argument or
  a missing machines file, 1 when the database cannot be written.

accounts prepare --device NAME [--account ID] [--machines PATH]
  Run as each bot on its device. Makes ~/.factory-accounts/<id> mode 700
  for each account machines.yml signs in there; for claude, links skills,
  agents, docs, rules and settings.json to ~/.claude. Never replaces an
  existing file or link and never reads the folder. Exits 2 when refused
  (another user, unknown device or account, home mismatch), 1 on a conflict.

accounts doctor [--db PATH] [--machines PATH] [--json]
  Ask every device, over ssh as each bot, whether each account machines.yml
  signs in there is signed in: `claude auth status`, `codex login status`
  or `cursor-agent status` under the login shell, with token variables
  unset. Never reads a token or credential file and never signs in.
  Replaces the account_signins rows and prints one line per pair,
  <account>@<device> <status> <auth method or -> <detail>; --json prints
  the rows as a JSON list. --db defaults to $ORCH_DB, --machines to
  your machines.yml. Exits 0 after a pass whatever the statuses, 2
  on a config error, 1 when the database cannot be written.

accounts signin-broker [--state DIR] [--db PATH] [--machines PATH] [--orch PATH] [--once]
  Take the dashboard's sign-in requests from the settings spool through
  dashboard.settings.relay and run each admitted attempt to one audit
  line. Prints "dashboard sign-in is off" and exits 0 when orch.yml sets
  no relay. Beats as the signin-broker health component until SIGTERM or
  SIGINT, which cancel live attempts and wait for their audit lines; --once
  makes one pass, running admitted attempts to the end.
  --state defaults to $ORCH_STATE_DIR or ~/.local/state/factory, --db to
  $ORCH_DB or orch.db in the state dir. Exits 1 on an invalid orch.yml, a
  relay host ssh -G names no user for, or a --once pass that cannot read
  the spool; a serving broker logs spool errors and retries.

wait orchestrator [--db PATH] [--claimer ID] [--lease-seconds N] [--poll-seconds N] [--once]
  Block at zero token cost until a pull wake is available in driver_inbox,
  atomically claim it with a lease token, print one JSON object and exit 0.
  With --once, exits 0 without output when no wake is queued.
wait orchestrator --autostart [--harness-config PATH] [--db PATH] [--claimer ID]
                              [--lease-seconds N] [--poll-seconds N] [--once]
  Loops: claims and acks the next wake, then runs COMMAND, the argv in
  --harness-config (default ~/.config/factory/waiter-orchestrator.yml, same
  rules as a bot's), with no shell. The prompt on stdin names
  skills/factory/orchestrator/SKILL.md; the env carries ORCH_DB,
  ORCH_WAKE_JOB_ID, ORCH_WAKE_LEASE_TOKEN and ORCH_WAKE_FILE (the claimed
  wake's JSON). Renews the lease while COMMAND runs. A wake COMMAND did not
  finish is finished on exit 0 and released for retry otherwise. --once
  handles at most one wake. SIGTERM ends a running COMMAND's session,
  releases its wake for the next runner, and exits 0.

orchestrator (ack | heartbeat | finish) <job-id> --token TOKEN [--db PATH] ...
  Acknowledge, renew the lease on, release (--release), or finish a claimed
  pull orchestrator wake. finish accepts optional telemetry flags (--harness,
  --repo, --tokens-in, --tokens-cached, --tokens-out, --cost-usd,
  --elapsed-seconds, --turns, --exit-code) to record orchestrator spend in
  job_telemetry (bot='orchestrator') as one attempt row per claim, keyed by
  the claim's run id with parent_job_id set to the wake job.
orchestrator stop-action --stop STOP --tickets TICKETS [flags]
  Print the typed JSON stop-action decision (retry, go, replan, or escalate)
  from the GitHub/Linear stop matrix without opening a database. Exits 0 on
  valid input and 2 on invalid flags or arguments.
"""


def main(argv: list[str] | None = None) -> int:
    if argv is None:
        argv = sys.argv[1:]
    if not argv or argv[0] in ("-h", "--help"):
        print(USAGE, end="")
        return 0 if argv and argv[0] in ("-h", "--help") else 2
    if argv[0] == "--version":
        print(f"Factory {FACTORY_VERSION}")
        return 0
    if argv[0] == "check-config":
        return _call(_check_config, argv[1:])
    if argv[0] == "config":
        from lib import config_move

        return config_move.main(argv[1:])
    if argv[0] == "check-handoff":
        return _call(check_handoff_command, argv[1:])
    if argv[0] == "review-group":
        from lib.commands import review_group

        return _call(review_group.main, argv[1:])
    if argv[0] == "check-ticket":
        return _call(_check_ticket, argv[1:])
    if argv[0] == "install-skills":
        return _call(_install_skills, argv[1:])
    if argv[0] == "doctor":
        return _call(_doctor, argv[1:])
    if argv[0] == "doctor-runtime":
        return _call(doctor_runtime, argv[1:])
    if argv[0] == "eval-report":
        return _call(_eval_report, argv[1:])
    if argv[0] == "eval-corpus":
        return _call(_eval_corpus, argv[1:])
    if argv[0] == "experiments":
        return _call(experiments_command, argv[1:])
    if argv[0] == "initiative":
        return _call(initiative_command, argv[1:])
    if argv[0] == "project":
        return _call(project_command, argv[1:])
    if argv[0] == "knowledge":
        return _call(knowledge_command, argv[1:])
    if argv[0] == "log-message":
        return _call(_log_message, argv[1:])
    if argv[0] == "poll":
        return _call(_poll, argv[1:])
    if argv[0] == "qa-worker":
        return _call(_qa_worker, argv[1:])
    if argv[0] == "cloud-dev-worker":
        return _call(_cloud_dev_worker, argv[1:])
    if argv[0] == "qa":
        return _call(_qa, argv[1:])
    if argv[0] == "init-db":
        return _call(_init_db, argv[1:])
    if argv[0] == "backup-db":
        return _call(_backup_db, argv[1:])
    if argv[0] == "db-backup":
        return _call(_db_backup, argv[1:])
    if argv[0] == "restore-db":
        return _call(_restore_db, argv[1:])
    if argv[0] == "move-db":
        return _call(_move_db, argv[1:])
    if argv[0] == "db-spill-detail":
        return _call(_db_spill_detail, argv[1:])
    if argv[0] == "db":
        return _call(db_command, argv[1:])
    if argv[0] == "ownership":
        return _call(ownership_command, argv[1:])
    if argv[0] == "wait":
        return _call(_wait, argv[1:])
    if argv[0] == "job":
        return _call(_job, argv[1:])
    if argv[0] == "dashboard":
        return _call(dashboard_main, argv[1:])
    if argv[0] == "gc":
        return _call(_gc, argv[1:])
    if argv[0] == "linear-webhook":
        return _call(_linear_webhook, argv[1:])
    if argv[0] == "health":
        return health.main(argv[1:])
    if argv[0] == "heal":
        from lib import heal

        return heal.main(argv[1:])
    if argv[0] == "cleanup":
        from lib import job_cleanup

        return job_cleanup.main(argv[1:])
    if argv[0] == "prune":
        from lib import wsl_prune

        return wsl_prune.main(argv[1:])
    if argv[0] == "steer-run":
        from lib import device_steer

        return device_steer.main(argv[1:])
    if argv[0] == "settings":
        from lib import settings_apply

        return settings_apply.main(argv[1:])
    if argv[0] == "status":
        return _call(status_main, argv[1:])
    if argv[0] == "retry":
        return _call(_retry, argv[1:])
    if argv[0] == "trace":
        return _call(_trace, argv[1:])
    if argv[0] == "harness-report":
        return _call(_harness_report, argv[1:])
    if argv[0] == "usage":
        return _call(_usage, argv[1:])
    if argv[0] == "accounts":
        return _call(_accounts, argv[1:])
    if argv[0] == "maint-weekly":
        return _call(_maint_weekly, argv[1:])
    if argv[0] == "wait-brief":
        return _call(_wait_brief, argv[1:])
    if argv[0] == "security-scan":
        return _call(_security_scan, argv[1:])
    if argv[0] == "classify":
        return _call(_classify, argv[1:])
    if argv[0] == "orchestrator":
        return _call(_orchestrator, argv[1:])
    print(f"unknown command: {argv[0]}", file=sys.stderr)
    print(USAGE, end="", file=sys.stderr)
    return 2


def _call(command: Callable[[list[str]], int], argv: list[str]) -> int:
    try:
        return command(argv)
    except ValueError:
        return 2
    except SystemExit as exc:
        return _exit_code(exc)


def _exit_code(exc: SystemExit) -> int:
    code = exc.code
    if code is None or code == 0:
        return 0
    if isinstance(code, int):
        return code
    return 2
