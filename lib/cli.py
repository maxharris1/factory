"""Factory command-line entry point."""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import functools
import json
import os
import re
import secrets
import shutil
import signal
import sqlite3
import sys
import tempfile
import threading
import time
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import FrameType
from typing import IO

from lib import (
    account_vault,
    codex_rollout,
    codex_sandbox,
    containers,
    device_wake,
    doctor_live,
    exposure,
    harness_report,
    health,
    job_run,
    job_token,
    oom,
    placed_run,
    skill_preflight,
    skill_probe,
    steer_control,
    steer_loop,
    suite_slot,
    telemetry,
    trace,
    usage_probe,
    waiter,
    worktrees,
)
from lib.dashboard_cli import main as dashboard_main
from lib.dispatch.constants import HARNESS_WORK
from lib.dispatch.helpers import _is_report_evidence_job, _retry_of
from lib.dispatch.poll import sleep_on_either_clock
from lib.dispatcher import Dispatcher, ReviewShipper
from lib import qa_runners, qa_smoke
from lib.factory_md import EXAMPLE_PATHS, QA_RUNNERS, FactoryConfig, load_factory_md
from lib.github_actions import GitHubAdapterError, _status as gh_status
from lib.grok_delivery import wake_delivery
from lib.handoff import format_header
from lib.harness_env import CPU_CAP, account_environ, harness_env, never_index, shared_cache_env
from lib.harnesses import all_drivers, claude_steer, codex_steer, resume_steer
from lib.hold import MergeUpdate
from lib.hook_t7 import T7Hook
from lib.hook_t8 import T8Hook
from lib.load import Finding
from lib.scratch import remove as remove_scratch
from lib.device_monitor import DeviceMonitor, read_memory, retry_stranded
from lib.feeder import Feeder
from lib.intake_live import GitHubIntakeClient, LinearIntakeClient
from lib.machines_yml import MachinesConfig, load_machines_yml
from lib.orch_yml import (
    OrchConfig,
    ProjectPins,
    approvals,
    bot_approver_findings,
    hold_approver_findings,
    project_device_findings,
    qa_storage_findings,
    refused_harness_findings,
    linear_approver_findings,
    load_orch_yml,
)
from lib.poll_source import (
    FedPulls,
    GhCacheExpiries,
    IntakeRisks,
    LivePollSource,
    RequiredGlobs,
)
from lib.linear_upload import HttpLinear
from lib.qa_cloud import QaWorker
from lib.qa_storage import S3Storage, StorageError, sweep
from lib.pstack_models import rules_text
from lib.pstack_pin import Mode, install_skills, remove_claude_extras, unstable_checkout
from lib.handoff_check import (
    Expected,
    Read,
    ReadError,
    expected_for,
    gh_reader,
    problems as handoff_problems,
    ready_at,
)
from lib.pre_ready import (
    ContextUnavailable,
    HeadCheck,
    PreReadyResult,
    check_environ,
    checks_for,
    committed_checkout,
    first_failure,
)
from lib.queue import (
    MAX_INVALID_HANDOFFS,
    SUBMITTED_INVALID,
    ClaimProofError,
    Proof,
    QueueError,
    SQLiteJobQueue,
    job_from_row,
    require_latest_claim,
)
from lib.remote import SshTransport
from lib.role_router import RoutingError, load_routing_yml, routing_argv_for_detail
from lib.status import main as status_main
from lib.update_check import (
    HeadDiff,
    MovedHead,
    RebaseScope,
    RetargetDelta,
    UpdateClass,
    classify as classify_update,
    head_diff,
    merge_base,
    merge_update,
    moved_head_probe,
    rebase_scope,
    retarget_delta,
    stack_bounds,
)
from lib.wait import (
    OWNING_BOTS,
    WaitError,
    open_queue,
    owned_job,
    recipient_for,
    retry_locked,
)
from lib.commands.common import (
    DB_ENV,
    PIDFILE_ENV,
    ROOT,
    StopAtBoundary,
    _Parser,
    _db_path,
    _device_pool,
    _exit_on_term,
    _machines_config,
    _machines_path,
    _poll_lock,
    _quiet_stdout,
    _retired,
    _runtime_config,
)
from lib.commands.config import (
    _check_config,
    _doctor,
    _install_skills,
)
from lib.doctor_runtime import doctor_runtime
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
)
from lib.commands.poll import (
    _AfterPoll,
    _feeder,
    _migrate_usage,
    _moved_head_probe,
    _poll,
    _runtime,
)
from lib.commands.wait import (
    _orchestrator,
    _run_orchestrator,
    _wait,
    _wait_autostart,
    _wait_orchestrator,
)
from lib.commands.ops import (
    _accounts,
    _accounts_doctor,
    _accounts_prepare,
    _eval_report,
    _linear_webhook,
    _log_message,
    _maint_weekly,
    _usage,
    _usage_line,
    _usage_migrate,
    _usage_refresh,
    _wait_brief,
)
from lib.commands.job_run import (
    MAX_BRIEF_BYTES,
    BriefTooLarge,
    _fail_unfinished,
    _has_slots,
    _job_row,
    _proof_refusal,
    _read_brief,
    _record_wall_clock,
    _replay_stdin,
    _settle_box,
    _slot_value,
    _stdin_brief,
    check_handoff_command,
)

# `orch job run` could not start a remote job (preflight or checkout failed,
# #94) and requeued it: EX_TEMPFAIL, nothing ran, try again.
REQUEUED_EXIT = 75

USAGE = """\
usage: orch <command> [options]

commands:
  check-config     validate orch.yml, machines.yml and factory.md
  check-handoff    validate a local handoff body against a job
  install-skills   install the pinned pstack and router skills
  doctor           canary the pinned poteto-mode skill
  doctor-runtime   check PyYAML, markdown-it-py and the shared dispatcher database
  eval-report      weekly eval report from a local log directory
  log-message      log one manual bot-to-bot message to dispatcher.log
  poll             poll configured trackers and dispatch work
  qa-worker        claim qa jobs and run their cloud QA lanes
  qa               check a QA runner, sweep expired evidence, or maintain a project's verification skill
  init-db          create and initialize the dispatcher database
  backup-db        back up the dispatcher database (orch poll does each cycle)
  db-backup        labelled backup to take before a manual write to orch.db
  restore-db       restore a missing dispatcher database from its backup
  move-db          check a dispatcher database moving to another host
  db-spill-detail  move bulky job detail out of the database (#653)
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
eval-report --db PATH --baseline PATH
  Print the weekly eval report for one directory of fixtures or
  collected logs. It does not contact GitHub or Linear. --json prints
  the --input report as JSON.
  --db prints the #209 metrics of a backed-up orch.db, opened read-only,
  beside those of the --baseline snapshot (O4's), then the --db
  snapshot's QA section, split by runner. Both must be plain SQLite
  files; gunzip -k a .db.gz snapshot first.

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

qa upkeep-request --repo OWNER/NAME --occurrence KEY [--orch PATH] [--db PATH]
  Request a verification maintenance pass. Supply the same key for retries
  of the same event. A new key joins any open pass for the project.

qa upkeep-show PASS_ID [--db PATH]
  Print the saved brief, scope, result and correction PR as JSON.

qa upkeep-complete PASS_ID --result {clean,blocked,changed} --report TEXT [--correction-pr NUMBER] [--db PATH]
  Record the result. A changed result requires a PR number in the pass's
  repository. The pass stays open until the poller sees that PR close or merge.

qa smoke --repo OWNER/NAME --runner NAME [--orch PATH]
  Check a host is ready for Live App QA before any real run: the project
  has a qa_storage entry, the runner answers a ping, the evidence root
  exists, and a synthetic result.json can be written and read back where
  the dashboard reads lane evidence. Removes everything it wrote, never
  creates the evidence root, posts no GitHub comment, signs no link and
  launches no lane. Prints one ok/fail line per check; exits 1 if any fail.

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
  --machines defaults to the checkout's machines.yml; without that file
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
  already exists or the backup is bad. deploy/poller-service.sh start and
  ensure run it when the database is missing.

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

wait-brief drain [--db PATH] [--orch PATH]
  Generate the brief for each pending wait_briefs row in PATH (default
  $ORCH_DB) whose ticket still shows that wait, using the wait_brief section
  of --orch (default orch.yml; REPLACE_WITH_ values are allowed). Ready briefs
  appear in inbox.json on the next dashboard snapshot. Writes no table but
  wait_briefs and never creates PATH. Prints the outcome counts, busy when
  another drain holds the lock, or wait-brief disabled when the section is
  missing or its api_key_env variable is unset or blank. Exit 0 drained, busy
  or disabled; 1 invalid orch.yml, missing database or drain error; 2 usage,
  including no --db and no $ORCH_DB.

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
  machines.yml (--machines, default the checkout's) has a free slot for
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
  --orch defaults to the checkout's orch.yml; --state-dir to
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
  Settings page): back up machines.yml, edit that one line, restart the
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
  to the checkout's machines.yml. Exits 2 and writes nothing on an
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
  --db defaults to $ORCH_DB, --machines to the checkout's machines.yml.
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
  the rows as a JSON list. --db defaults to $ORCH_DB, --machines to the
  checkout's machines.yml. Exits 0 after a pass whatever the statuses, 2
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
"""


def main(argv: list[str] | None = None) -> int:
    if argv is None:
        argv = sys.argv[1:]
    if not argv or argv[0] in ("-h", "--help"):
        print(USAGE, end="")
        return 0 if argv and argv[0] in ("-h", "--help") else 2
    if argv[0] == "check-config":
        return _call(_check_config, argv[1:])
    if argv[0] == "check-handoff":
        return _call(check_handoff_command, argv[1:])
    if argv[0] == "install-skills":
        return _call(_install_skills, argv[1:])
    if argv[0] == "doctor":
        return _call(_doctor, argv[1:])
    if argv[0] == "doctor-runtime":
        return _call(doctor_runtime, argv[1:])
    if argv[0] == "eval-report":
        return _call(_eval_report, argv[1:])
    if argv[0] == "log-message":
        return _call(_log_message, argv[1:])
    if argv[0] == "poll":
        return _call(_poll, argv[1:])
    if argv[0] == "qa-worker":
        return _call(_qa_worker, argv[1:])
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


def _job(argv: list[str]) -> int:
    if argv[:1] == ["run"]:
        return _job_run(argv[1:])
    if argv[:1] == ["cancel"]:
        return _job_cancel(argv[1:])
    parser = _Parser(prog="orch job", add_help=True)
    commands = parser.add_subparsers(dest="command", required=True, parser_class=_Parser)
    heartbeat = commands.add_parser("heartbeat")
    done = commands.add_parser("done")
    for sub in (heartbeat, done):
        sub.add_argument("bot")
        sub.add_argument("job_id")
        sub.add_argument("--db", type=Path)
    done.add_argument("--orch", type=Path)
    outcome = done.add_mutually_exclusive_group(required=True)
    outcome.add_argument("--handoff", dest="handoff")
    outcome.add_argument("--failed", action="store_true")
    args = parser.parse_args(argv)
    prog = f"orch job {args.command}"
    try:
        queue = open_queue(_db_path(args.db))
        owned_job(queue, args.bot, args.job_id)
    except WaitError as exc:
        print(f"{prog}: {exc}", file=sys.stderr)
        return 2
    try:
        refusal = _proof_refusal(queue, args.job_id)
    except (QueueError, sqlite3.Error, OSError) as exc:
        print(f"{prog}: {' '.join(str(exc).split()) or type(exc).__name__}", file=sys.stderr)
        return 1
    if refusal is not None:
        print(f"{prog}: {refusal}", file=sys.stderr)
        return 2
    proof = Proof(job_token.presented(os.environ))
    if args.command == "done" and args.handoff != "":
        try:
            settled = _done_settled(queue, args.job_id, args.handoff)
        except (QueueError, sqlite3.Error, OSError) as exc:
            print(f"{prog}: {' '.join(str(exc).split()) or type(exc).__name__}", file=sys.stderr)
            return 1
        if settled is not None:
            code, message = settled
            print(f"{prog}: {message}" if code else message, file=sys.stderr if code else sys.stdout)
            return code
        refused = _check_handoff(queue, args, prog, proof)
        if refused is not None:
            return refused
    try:
        if args.command == "heartbeat":
            retry_locked(
                lambda: queue.heartbeat(
                    args.job_id, owner=recipient_for(args.bot), proof=proof
                )
            )
            print(f"heartbeat {args.job_id}")
            return 0
        if args.handoff == "":
            print(f"{prog}: --handoff must not be empty", file=sys.stderr)
            return 2
        job = retry_locked(
            lambda: queue.finish(
                args.job_id,
                owner=recipient_for(args.bot),
                handoff_comment_id=args.handoff,
                proof=proof,
            )
        )
        if args.handoff is not None:
            queue.clear_invalid_handoff(job.id)
    except ClaimProofError as exc:
        print(f"{prog}: {exc}", file=sys.stderr)
        return 2
    except (QueueError, sqlite3.Error, OSError) as exc:
        print(f"{prog}: {' '.join(str(exc).split()) or type(exc).__name__}", file=sys.stderr)
        return 1
    print(f"{job.state} {job.id}")
    return 0


def _check_handoff(
    queue: SQLiteJobQueue, args: argparse.Namespace, prog: str, proof: Proof
) -> int | None:
    """#191: the handoff comment must fit the job before it is done.

    None when it does. A read that fails (GitHub, orch.yml) exits 1 and
    records nothing; a handoff that does not fit is submitted-invalid,
    exits 1, and the MAX_INVALID_HANDOFFS-th fails the job for T6. An
    unavailable local_gate is recorded and the job is done (#1464)."""
    if args.handoff is None:
        return None
    try:
        with queue.connect() as connection:
            row = connection.execute("SELECT * FROM jobs WHERE id = ?", (args.job_id,)).fetchone()
            if row is None or row["state"] != "running":
                return None
            job = job_from_row(row, connection)
        config_path = args.orch if args.orch is not None else ROOT / "orch.yml"
        config, findings = load_orch_yml(config_path, allow_placeholders=True)
        errors = [item.message for item in findings if item.severity == "error"]
        if config is None or errors:
            raise ValueError(f"{config_path}: {errors[0] if errors else 'invalid configuration'}")
        expected = expected_for(job, args.bot)
        read = gh_reader()
        found = handoff_problems(expected, args.handoff, read, config.trusted_logins)
        event, checked = SUBMITTED_INVALID, None
        if not found:
            failed = _head_check_failure(queue, args, proof, config, expected, read)
            if failed is None:
                return None
            check, checked = failed
            if checked.outcome == "unavailable":
                retry_locked(
                    lambda: queue.record_head_check(
                        args.job_id, event=check.unavailable_event, comment_id=args.handoff,
                        head=checked.head, reason=checked.reason, proof=proof,
                    )
                )
                print(
                    f"{prog}: {check.name} unavailable {args.handoff}: {checked.reason}; "
                    "the ticket waits for a device that can run it",
                    file=sys.stderr,
                )
                if checked.tail:
                    print(checked.tail, file=sys.stderr)
                return None
            found, event = [f"{check.name} failed: {checked.reason}"], check.failed_event
        count, job = retry_locked(
            lambda: queue.record_invalid_handoff(
                args.job_id,
                owner=recipient_for(args.bot),
                comment_id=args.handoff,
                detail="; ".join(found),
                proof=proof,
                event=event,
            )
        )
    except ClaimProofError as exc:
        print(f"{prog}: {exc}", file=sys.stderr)
        return 2
    except (ReadError, ContextUnavailable, ValueError, sqlite3.Error, OSError) as exc:
        print(f"{prog}: {' '.join(str(exc).split()) or type(exc).__name__}", file=sys.stderr)
        return 1
    print(f"{prog}: submitted-invalid {args.handoff}: {'; '.join(found)}", file=sys.stderr)
    if checked is not None and checked.tail:
        print(checked.tail, file=sys.stderr)
    if job.state == "failed":
        print(
            f"{prog}: {count} invalid handoffs; job {job.id} is failed for T6",
            file=sys.stderr,
        )
    else:
        print(
            f"{prog}: invalid handoff {count} of {MAX_INVALID_HANDOFFS}; the job is still "
            "running: post a handoff that fits it and run orch job done again",
            file=sys.stderr,
        )
    return 1


def _head_check_failure(
    queue: SQLiteJobQueue,
    args: argparse.Namespace,
    proof: Proof,
    config: OrchConfig,
    expected: Expected,
    read: Read,
) -> tuple[HeadCheck, PreReadyResult] | None:
    """#503, #1463: a fitting ready runs the base factory.md's head checks in
    a throwaway checkout of the ready's head made from the job's worktree,
    recording each pass. None when
    every check passed or there is nothing to run."""
    ready = ready_at(expected, args.handoff, read)
    if ready is None:
        return None
    checks = checks_for(waiter.GhContextSource(config), expected.repo, ready.base)
    if not checks:
        return None
    worktree = Path(os.environ.get("ORCH_JOB_WORKTREE") or os.getcwd())
    with committed_checkout(worktree, ready.head) as checkout:
        return first_failure(
            checks,
            checkout,
            ready.head,
            check_environ(os.environ, approvals(config)),
            lambda check: retry_locked(
                lambda: queue.record_head_check(
                    args.job_id, event=check.passed_event, comment_id=args.handoff,
                    head=ready.head, proof=proof,
                )
            ),
        )


def _job_cancel(argv: list[str]) -> int:
    """`orch job cancel`: an operator's cancel of a queued job (#66).

    Not bot-owned, so it does not go through owned_job.
    """
    parser = _Parser(prog="orch job cancel", add_help=True)
    parser.add_argument("job_id")
    parser.add_argument("--db", type=Path)
    parser.add_argument("--reason", default="operator")
    args = parser.parse_args(argv)
    prog = "orch job cancel"
    try:
        queue = open_queue(_db_path(args.db))
    except WaitError as exc:
        print(f"{prog}: {exc}", file=sys.stderr)
        return 2
    try:
        with queue.connect() as connection:
            row = connection.execute(
                "SELECT state FROM jobs WHERE id = ?", (args.job_id,)
            ).fetchone()
        if row is None:
            print(f"{prog}: unknown job {args.job_id}", file=sys.stderr)
            return 2
        if row["state"] == "running":
            print(f"{prog}: job is running; stop its worker first", file=sys.stderr)
            return 1
        job = retry_locked(lambda: queue.cancel(args.job_id, args.reason))
    except (QueueError, sqlite3.Error, OSError) as exc:
        print(f"{prog}: {' '.join(str(exc).split()) or type(exc).__name__}", file=sys.stderr)
        return 1
    request = job.request
    print(
        f"cancelled {job.id} ({request.repo}#{request.ticket_id} "
        f"{request.action} -> {request.recipient})"
    )
    return 0


RETRY_HEADER = {"kind": "retry", "from": "grok-bot", "role": "orchestrator"}
_REPO = r"(?P<repo>[A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9._-]+)"
_TICKET_REF = re.compile(_REPO + r"#(?P<ticket>\S+)")
_TICKET_URL = re.compile(
    r"https://github\.com/" + _REPO + r"/(?:pull|issues)/(?P<ticket>[0-9]+)(?:[/?#]\S*)?"
)


def _retry(argv: list[str]) -> int:
    prog = "orch retry"
    parser = _Parser(prog=prog, add_help=True)
    parser.add_argument("ticket")
    parser.add_argument("--reason", required=True)
    parser.add_argument("--force", action="store_true")
    parser.add_argument("--db", type=Path)
    parser.add_argument("--machines", type=Path, default=ROOT / "machines.yml")
    args = parser.parse_args(argv)
    reason = args.reason.strip()
    if not reason:
        print(f"{prog}: --reason must say why (Max's words)", file=sys.stderr)
        return 2
    match = _TICKET_REF.fullmatch(args.ticket) or _TICKET_URL.fullmatch(args.ticket)
    if match is None or not match["ticket"].isdigit():
        linear = "linear.app/" in args.ticket or match is not None
        print(
            f"{prog}: {args.ticket!r} is not owner/repo#<n> or a GitHub PR or issue URL"
            + ("; Linear tickets are out of scope, Grok posts kind=retry there" if linear else ""),
            file=sys.stderr,
        )
        return 2
    repo, number = match["repo"], int(match["ticket"])
    if not args.force:
        refusal = _retry_refusal(
            args.db or os.environ.get(DB_ENV), repo, number, prog, args.machines
        )
        if refusal is not None:
            print(f"{prog}: {repo}#{number} {refusal}", file=sys.stderr)
            return 1
    body = f"{format_header(RETRY_HEADER)}\n\nRetry requested: {reason}\n"
    try:
        comment_id = GitHubIntakeClient().post_comment(repo, number, body)
    except GitHubAdapterError as exc:
        print(f"{prog}: {exc.safe_detail}", file=sys.stderr)
        if gh_status(exc) in (401, 403):
            print(
                f"{prog}: the gh login must be a trusted_logins login for grok-bot "
                "in orch.yml",
                file=sys.stderr,
            )
        return 1
    print(f"posted kind=retry comment {comment_id} on {repo}#{number}")
    return 0


def _trace(argv: list[str]) -> int:
    prog = "orch trace"
    parser = _Parser(prog=prog, add_help=True)
    parser.add_argument("ticket")
    parser.add_argument("--db", type=Path)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    match = _TICKET_REF.fullmatch(args.ticket) or _TICKET_URL.fullmatch(args.ticket)
    if match is None:
        print(
            f"{prog}: {args.ticket!r} is not owner/repo#<n> or a GitHub PR or issue URL",
            file=sys.stderr,
        )
        return 2
    database = args.db or os.environ.get(DB_ENV)
    if not database:
        print(f"{prog}: no dispatcher database (pass --db or set {DB_ENV})", file=sys.stderr)
        return 1
    ticket = f"{match['repo']}#{match['ticket']}"
    try:
        rows = trace.attempts(Path(database), match["repo"], match["ticket"])
    except (sqlite3.Error, OSError) as exc:
        why = " ".join(str(exc).split()) or type(exc).__name__
        print(f"{prog}: {database}: {why}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps([asdict(row) for row in rows], indent=2))
        return 0
    if not rows:
        print(f"no job attempts recorded for {ticket}")
        return 0
    for row in rows:
        fields = (
            row.job_id,
            f"{row.action}->{row.recipient}",
            f"attempt {row.attempt}",
            row.state,
            row.host,
            row.exit,
            row.comment_url or row.comment_id,
            row.result,
            row.reason,
            "; ".join(row.earlier_exits),
        )
        print("\t".join(field or "-" for field in fields))
    return 0


_UTC_SECOND = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z")


def _harness_report(argv: list[str]) -> int:
    parser = _Parser(prog="orch harness-report", add_help=True)
    parser.add_argument("--db", type=Path, default=os.environ.get(DB_ENV) or None)
    parser.add_argument("--since")
    parser.add_argument("--repo")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    since = None
    if args.since is not None:
        try:
            if not _UTC_SECOND.fullmatch(args.since):
                raise ValueError(args.since)
            since = (
                datetime.strptime(args.since, "%Y-%m-%dT%H:%M:%SZ")
                .replace(tzinfo=timezone.utc)
                .timestamp()
            )
        except ValueError:
            parser.error(f"--since {args.since!r} is not YYYY-MM-DDTHH:MM:SSZ")
    if args.db is None:
        parser.error(f"no dispatcher database (pass --db or set {DB_ENV})")
    database: Path = args.db
    if not database.is_file():
        parser.error(f"{database}: no such database")
    try:
        rows = harness_report.rows(database, since=since, repo=args.repo)
    except (sqlite3.Error, OSError) as exc:
        why = " ".join(str(exc).split()) or type(exc).__name__
        print(f"orch harness-report: {database}: {why}", file=sys.stderr)
        return 1
    if args.json:
        payload = [harness_report.as_json(row) for row in rows]
        print(json.dumps(payload, indent=2))
    else:
        print(harness_report.render(rows))
    return 0


def _retry_refusal(
    db: Path | str | None, repo: str, number: int, prog: str, machines: Path
) -> str | None:
    path = Path(db) if db else None
    if path is None or not path.is_file():
        print(
            f"{prog}: warning: no dispatcher database (pass --db or set {DB_ENV}); "
            "posting without the stuck check",
            file=sys.stderr,
        )
        return None
    try:
        connection = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)
        try:
            tables = {
                str(row[0])
                for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
            }
            state = (
                connection.execute(
                    "SELECT stuck, COALESCE(workflow_state, 'intake') FROM ticket_state "
                    "WHERE repo = ? AND ticket_id = ?",
                    (repo.lower(), str(number)),
                ).fetchone()
                if "ticket_state" in tables
                else None
            )
            has_detail = (
                "jobs" in tables
                and any(
                    str(column[1]) == "detail"
                    for column in connection.execute("PRAGMA table_info(jobs)")
                )
            )
            job = None
            if "jobs" in tables:
                detail_col = ", detail" if has_detail else ""
                for candidate in connection.execute(
                    f"SELECT id, action, recipient, state{detail_col} FROM jobs "
                    "WHERE lower(repo) = ? AND ticket_id = ? "
                    f"AND state IN ('queued', 'running') AND {HARNESS_WORK} "
                    "ORDER BY created_at",
                    (repo.lower(), str(number)),
                ):
                    detail = candidate[4] if has_detail else None
                    if not _is_report_evidence_job(str(candidate[1]), detail):
                        job = candidate[:4]
                        break
            lost_plan = None
            if {"jobs", "job_events"} <= tables:
                detail_col = ", detail" if has_detail else ""
                newest_job_id = None
                for candidate in connection.execute(
                    f"SELECT id, action{detail_col} FROM jobs "
                    f"WHERE lower(repo) = ? AND ticket_id = ? AND {HARNESS_WORK} "
                    "AND action IN ('plan', 'build', 'review', 'fix', 'update-from-main') "
                    "ORDER BY created_at DESC, rowid DESC",
                    (repo.lower(), str(number)),
                ):
                    detail = candidate[2] if has_detail else None
                    if not _is_report_evidence_job(str(candidate[1]), detail):
                        newest_job_id = candidate[0]
                        break
                if newest_job_id is not None:
                    lost_plan = connection.execute(
                        "SELECT 1 FROM jobs JOIN job_events ON job_events.job_id = jobs.id "
                        "WHERE jobs.id = ? "
                        "AND jobs.action = 'plan' AND jobs.state = 'done' "
                        "AND job_events.event = 'handoff-unverified' "
                        "AND job_events.detail LIKE '%is not on the ticket' LIMIT 1",
                        (newest_job_id,),
                    ).fetchone()
            placed = None
            if {"jobs", "device_slots", "device_health"} <= tables:
                detail_col = ", jobs.detail" if has_detail else ""
                for candidate in connection.execute(
                    f"SELECT slots.device, health.failing_since, jobs.action{detail_col} FROM jobs "
                    "JOIN device_slots AS slots ON slots.job_id = jobs.id "
                    "LEFT JOIN device_health AS health ON health.device = slots.device "
                    "WHERE lower(jobs.repo) = ? AND jobs.ticket_id = ? "
                    f"AND jobs.{HARNESS_WORK} AND jobs.state = 'running' "
                    "AND jobs.action IN ('plan', 'build', 'review', 'fix', 'update-from-main') "
                    "ORDER BY jobs.created_at",
                    (repo.lower(), str(number)),
                ):
                    detail = candidate[3] if has_detail else None
                    if not _is_report_evidence_job(str(candidate[2]), detail):
                        placed = candidate[:2]
                        break
        finally:
            connection.close()
    except sqlite3.Error as exc:
        print(
            f"{prog}: warning: cannot read {path} ({exc}); posting without the stuck check",
            file=sys.stderr,
        )
        return None
    if placed is not None and _retry_stranded(placed[0], placed[1], machines, prog):
        return None
    replan = state == (0, "planning") and lost_plan is not None
    if not replan and (state is None or not state[0]):
        return f"not stuck (state {state[1] if state else 'untracked'}); nothing to retry"
    if job is not None:
        return f"has job {job[0]} {job[1]} -> {job[2]} {job[3]}; nothing to retry until it ends"
    return None


def _retry_stranded(
    device_name: str, failing_since: float | None, machines: Path, prog: str
) -> bool:
    try:
        config = _machines_config(machines, required=True)
    except (ValueError, OSError) as exc:
        print(f"{prog}: warning: {exc}; checking device health alone", file=sys.stderr)
        return failing_since is not None
    device = None if config is None else config.device(device_name)
    if device is None or device.local:
        return False
    return retry_stranded(device, failing_since, time.time()) is not None


def _done_settled(
    queue: SQLiteJobQueue, job_id: str, handoff: str | None
) -> tuple[int, str] | None:
    """`orch job done` on a job that may already be settled (#80, one handoff per job).

    (0, line) when the same outcome is already recorded: a repeat is a no-op.
    (1, error) when a different outcome is recorded: nothing changes.
    None when the job may be finished here.
    """
    target = "done" if handoff is not None else "failed"
    with queue.connect() as connection:
        row = connection.execute(
            "SELECT state, handoff_comment_id FROM jobs WHERE id = ?", (job_id,)
        ).fetchone()
    if row is None:
        raise QueueError(f"unknown job {job_id!r}")
    state, recorded = str(row["state"]), row["handoff_comment_id"]
    if state == target and recorded == handoff:
        return 0, f"{state} {job_id} (already recorded; nothing changed)"
    if state in ("done", "failed"):
        already = f"{state} with handoff {recorded}" if recorded else state
        return 1, (
            f"job {job_id} is already {already}; refusing a different outcome, "
            "nothing changed"
        )
    return None


def _job_run(argv: list[str]) -> int:
    """`orch job run`; with --status-file, its exit status is left there (#87 F1.4).

    The waiter starts a remote run in its own session, so the run outlives a
    waiter restart; the status file is how a restarted waiter learns how the
    run ended. It is written (atomically, mode 600) whenever this returns.
    """
    own = argv[: argv.index("--")] if "--" in argv else argv
    status_file: Path | None = None
    for index, arg in enumerate(own):
        if arg == "--status-file" and index + 1 < len(own):
            status_file = Path(own[index + 1])
        elif arg.startswith("--status-file="):
            status_file = Path(arg.partition("=")[2])
    code = 1
    try:
        code = _job_run_command(argv)
    except SystemExit as exc:
        code = exc.code if isinstance(exc.code, int) else 2
        raise
    finally:
        if status_file is not None:
            _write_status(status_file, code)
    return code


def _write_status(path: Path, code: int) -> None:
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(f"{code}\n")
        os.replace(temporary, path)
    except OSError as exc:
        print(f"orch job run: cannot write {path}: {exc}", file=sys.stderr)


def _local_resume_steer(
    *,
    session: telemetry.Session | None,
    environment: dict[str, str],
    job_id: str,
    argv: list[str],
    budget: job_run.Budget,
    log: Callable[[str], None],
) -> steer_loop.SteerLoop | None:
    if session is None or session.harness not in resume_steer.RESUME_SPECS:
        return None
    try:
        spool = steer_control.spool_dir(environment)
    except steer_control.SteerError as exc:
        log(f"steer: off ({exc})")
        return None
    if spool is None:
        return None
    resume = resume_steer.resume_command(session.harness, argv)
    return steer_loop.SteerLoop(spool, job_id, resume, session, budget, log)


def _job_run_command(argv: list[str]) -> int:
    prog = "orch job run"
    if "--" in argv:
        split = argv.index("--")
        own, command = argv[:split], argv[split + 1 :]
    else:
        own, command = argv, []
    parser = _Parser(prog=prog, add_help=True)
    parser.add_argument("bot")
    parser.add_argument("job_id")
    parser.add_argument("--db", type=Path)
    parser.add_argument("--machines", type=Path)
    parser.add_argument("--interval", type=float)
    parser.add_argument("--worktree", action="store_true")
    parser.add_argument("--work-root", type=Path)
    parser.add_argument("--git-url-template")
    parser.add_argument("--status-file", type=Path)  # read and written by _job_run
    parser.add_argument("--follow-grace", type=float)
    args = parser.parse_args(own)
    if not command:
        print(f"{prog}: pass the command to run after --", file=sys.stderr)
        return 2
    if args.follow_grace is not None and not args.follow_grace > 0:
        print(f"{prog}: --follow-grace must be a number above 0", file=sys.stderr)
        return 2
    try:
        database = _db_path(args.db).absolute()
        queue = open_queue(database)
        owned_job(queue, args.bot, args.job_id)
        repo, head, timeout_seconds, detail = _job_row(queue, args.job_id)
    except WaitError as exc:
        print(f"{prog}: {exc}", file=sys.stderr)
        return 2
    try:
        interval = job_run.heartbeat_interval(timeout_seconds, args.interval)
    except ValueError as exc:
        print(f"{prog}: {exc}", file=sys.stderr)
        return 2
    owner = recipient_for(args.bot)

    def log(message: str) -> None:
        print(f"{prog}: {message}", file=sys.stderr, flush=True)

    if sys.platform.startswith("linux"):
        oom.lower_to_floor(log)
    if args.interval is not None and interval < args.interval:
        log(f"--interval {args.interval:g} capped to {interval:g} seconds")

    sessions: list[telemetry.Session] = []  # issue #93: the run's telemetry, once it starts

    def beat() -> object:
        result = retry_locked(
            lambda: queue.heartbeat(args.job_id, owner=owner, proof=claim_proof)
        )
        for session in sessions:
            session.flush()  # the summary moves with each heartbeat
        return result

    try:
        # Codex PR #82 r2 F2.2: an autostart claim is checked before the
        # first heartbeat, read only, so a refused run leaves the job claimed
        # (and the poller's claimed-job release requeues it).
        checked_autostart = placed_run.check_autostart(queue, job_id=args.job_id, bot=args.bot)
        # #96: an autostart run proves itself to `orch job done` with a
        # fresh secret token; only its hash goes on the slot (in prepare).
        run_token, token_hash = job_token.mint() if checked_autostart is not None else (None, None)
        refusal = _proof_refusal(queue, args.job_id)
    except placed_run.PlacementError as exc:
        print(f"{prog}: {' '.join(str(exc).split())}", file=sys.stderr)
        return 2
    except (QueueError, sqlite3.Error, OSError) as exc:
        print(f"{prog}: {' '.join(str(exc).split()) or type(exc).__name__}", file=sys.stderr)
        return 1
    if refusal is not None:
        print(f"{prog}: {refusal}", file=sys.stderr)
        return 2
    claim_proof = Proof(job_token.presented(os.environ))
    proof = run_token if checked_autostart is not None else claim_proof.token
    try:
        beat()  # a job that is not running is refused first (exit 1), as before F2-02
    except ClaimProofError as exc:
        print(f"{prog}: {exc}", file=sys.stderr)
        return 2
    except (QueueError, sqlite3.Error, OSError) as exc:
        print(f"{prog}: {' '.join(str(exc).split()) or type(exc).__name__}", file=sys.stderr)
        return 1
    try:
        machines = _machines_config(args.machines, required=True)
        assert machines is not None
        placed = placed_run.prepare(
            _device_pool(queue, machines, args.machines),
            machines,
            job_id=args.job_id,
            bot=args.bot,
            owner=owner,
            worktree=args.worktree,
            log=log,
            transport=SshTransport(),
            checked_autostart=checked_autostart,
            token_hash=token_hash,
            proof=claim_proof,
        )
    except (placed_run.PlacementError, WaitError, ValueError) as exc:
        print(f"{prog}: {' '.join(str(exc).split())}", file=sys.stderr)
        return 2
    except (QueueError, sqlite3.Error, OSError) as exc:
        print(f"{prog}: {' '.join(str(exc).split()) or type(exc).__name__}", file=sys.stderr)
        return 1

    job_env = {
        "ORCH_JOB_ID": args.job_id,
        "ORCH_JOB_BOT": args.bot,
        suite_slot.LIMIT_ENV: str(placed.device.test_suite_max),
    }
    # Never pass on a token this process inherited (another job's run).
    inherited = {name: value for name, value in os.environ.items() if name != job_token.PROOF_ENV}
    inherited.update({**job_env, DB_ENV: str(database), **harness_env(owner)})
    environment = account_environ(inherited, owner, placed.account_home)
    if not placed.remote:
        environment.update(shared_cache_env(environment))
    if proof is not None and not placed.remote:
        # Not sent to a remote device: it would be on the ssh command line.
        environment[job_token.PROOF_ENV] = proof
    factory_root = skill_preflight.checkout_root(placed.device, owner, ROOT)
    try:
        command = routing_argv_for_detail(command, harness=owner, detail=detail)
    except RoutingError as exc:
        log(f"role router refused job detail flags: {exc}")
    # #100 r8: the summary's scrubber knows the harness's own environment,
    # the proof included.
    session = telemetry.start_session(
        connect=queue.connect,
        database=database,
        job_id=args.job_id,
        bot=args.bot,
        repo=repo,
        command=command,
        log=log,
        environ=environment,
        worker_env=placed.remote,
        device=placed.device.name,
        account=placed.account,
        own_login=placed.account_home is None,
        guard=lambda connection: require_latest_claim(connection, args.job_id, claim_proof),
        skills_root=None if factory_root is None else f"{factory_root}/skills",
    )
    usage_reads: list = []
    if session is None:
        log("usage probe: skipped (telemetry off)")
    else:
        sessions.append(session)
        command = session.flags.argv
        binary = usage_probe.claude_binary(session.flags)
        agy = usage_probe.gemini_binary(session.flags)
        if agy is not None:
            target = placed.target
            usage_reads = [
                usage_probe.start_gemini(
                    lambda readings: session.add_usage(
                        readings, placed.account, own_login=placed.account_home is None
                    ),
                    session.clock,
                    (lambda: usage_probe.gemini_remote(placed.transport, target, home=placed.account_home))
                    if target is not None
                    else (
                        lambda: usage_probe.gemini_local(
                            agy, account_environ(inherited, session.harness, placed.account_home)
                        )
                    ),
                    log,
                )
            ]
        elif binary is None:
            log(f"usage probe: skipped ({session.flags.reason})")
        else:
            target = placed.target
            usage_reads = usage_probe.start_pass(
                usage_probe.account_probes(
                    machines, placed.device.name, session.harness, (placed.account, placed.account_home), log
                ),
                lambda readings, account, home: session.add_usage(readings, account, own_login=home is None),
                session.clock,
                (lambda home: usage_probe.claude_remote(placed.transport, target, home=home))
                if target is not None
                else (lambda home: usage_probe.claude_local(binary, account_environ(inherited, session.harness, home))),
                log,
            )
    checkout: list[worktrees.JobCheckout] = []
    box_brief = os.environ.get(waiter.BRIEF_ENV) or None
    brief: list[bytes] = []
    if args.follow_grace is not None:
        placed.grace = args.follow_grace
    placed_account_cfg = machines.account(placed.account) if machines is not None else None
    endpoint_extra = (
        account_vault.endpoint_env(owner, placed_account_cfg.endpoint)
        if placed_account_cfg is not None
        and placed_account_cfg.auth_mode == "endpoint"
        and placed_account_cfg.endpoint
        else {}
    )
    secret_binding: tuple[str, str] | None = None
    if (
        placed_account_cfg is not None
        and placed_account_cfg.auth_mode in ("api_key", "endpoint")
        and placed.account_home is not None
        and owner in account_vault.SECRET_ENV_BY_HARNESS
    ):
        secret_binding = (
            account_vault.SECRET_ENV_BY_HARNESS[owner],
            account_vault.remote_secret_path(placed.account_home),
        )
    if endpoint_extra:
        environment.update(endpoint_extra)
    if secret_binding is not None and not placed.remote:
        local_secret = Path(secret_binding[1])
        if local_secret.is_file() and not local_secret.is_symlink():
            try:
                tok = local_secret.read_text(encoding="utf-8").strip()
                if tok:
                    environment[secret_binding[0]] = tok
            except OSError:
                pass
    remote_env = {
        **job_env,
        "ORCH_JOB_DEVICE": placed.device.name,
        # #94: with --worktree, the checkout's and the brief's remote paths
        **placed.remote_env(worktree=args.worktree, brief=box_brief is not None),
        **harness_env(owner, placed.account_home),
        **endpoint_extra,
    }

    scratch = telemetry.state_dir(args.job_id, args.bot, database, environment) / "tmp"
    created: list[Path] = []

    def setup() -> Path | None:
        if placed.remote:
            # #128: the brief is the detached harness's stdin on the device.
            brief.append(_read_brief(box_brief) or _stdin_brief())
        else:
            for path in (scratch.parent.parent, scratch.parent, scratch):
                if not path.exists():
                    path.mkdir(mode=0o700, parents=True)
                    created.append(path)
            environment.update(dict.fromkeys(("TMPDIR", "TMP", "TEMP"), str(scratch)))
        if args.worktree and placed.remote:
            # #94: the same --worktree, on the placed device: preflight and
            # checkout there before any worker is recorded or started.
            placed.remote_checkout(
                harness=command[0],
                repo=repo,
                head=head,
                detail=detail,
                url_template=worktrees.url_template(args.git_url_template),
                brief=brief[0] if box_brief is not None else None,
            )
        made = None
        if args.worktree and not placed.remote:
            never_index(worktrees.work_root(args.work_root))
            made = worktrees.prepare(
                worktrees.work_root(args.work_root),
                args.job_id,
                repo,
                head,
                url_template=worktrees.url_template(args.git_url_template),
                adopt=_retry_of(detail),
                log=log,
            )
            checkout.append(made)
            environment["ORCH_JOB_WORKTREE"] = str(made.path)
            if session is not None:
                session.summary.checkout_root = made.path
            log(f"job worktree {made.path}")
        bot_harness = telemetry.HARNESS_BY_BOT.get(args.bot)
        exposure.record(queue.connect, args.job_id, lambda: exposure.gather(
            argv=codex_sandbox.for_device(command).argv if placed.remote else command,
            harness=telemetry.stream_flags(command, bot_harness).harness or bot_harness,
            brief=brief[0] if placed.remote else exposure.brief_file(box_brief),
            host=placed.device.name,
            factory_root=factory_root,
            shell=exposure.remote_shell(placed.transport, placed.target, remote_env)
            if placed.target is not None else exposure.local_shell(environment),
            launch_dir=placed.target.job_dir if placed.target is not None
            else None if made is None else str(made.path),
        ), log)
        placed.before_start()
        return None if made is None else made.path

    def remove_containers() -> None:
        if placed.target is not None:
            if placed.follow_end is None or not placed.follow_end.worker_ended:
                log(f"job {args.job_id}: its worker on {placed.device.name} may still run, "
                    f"so its {containers.LABEL} containers are left to the waiter's sweep")
                return
            runner = containers.remote_runner(placed.transport, placed.target)
        elif placed.live_worker() is not None:
            log(f"job {args.job_id}: its worker still runs, "
                f"so its {containers.LABEL} containers are left to the waiter's sweep")
            return
        else:
            runner = containers.local_runner()
        if (failure := containers.remove(args.job_id, runner, placed.device.name)) is not None:
            log(failure)

    def teardown() -> None:
        remove_containers()
        if (failure := remove_scratch(scratch)) is not None:
            log(failure)
        for path in reversed(created):
            with contextlib.suppress(OSError):
                path.rmdir()
        if checkout:
            try:
                worktrees.finish(checkout[0], log)
            except (worktrees.WorktreeError, OSError) as exc:
                log(f"could not remove job worktree {checkout[0].path}: {exc}")

    harness = command
    if placed.remote:
        # A remote device has no orch.db (the waiter finishes its job on the
        # box), so no box state dir is added; placed.follow runs a codex
        # command by its bare name on the device's login PATH and keeps
        # each --add-dir only where the device has it (Factory, Nov 13).
        device = codex_sandbox.for_device(command)
        if list(device.argv) != list(command) or device.guarded_dirs:
            guarded = " ".join(device.guarded_dirs)
            log(f"codex on {placed.device.name}: runs as {device.argv[0]!r} from its "
                "login PATH" + (f"; --add-dir {guarded} only if it exists there"
                                if guarded else ""))
    else:
        # PR 0.3 security boundary: never grant a sandboxed `codex exec` write
        # access to the orch state dir (orch.db, app-tokens/, locks). Strip
        # ORCH_DB and ORCH_JOB_PROOF from its child environment; the waiter
        # finishes the job outside the sandbox via the ORCH-HANDOFF marker.
        if codex_sandbox.is_sandboxed_exec(command):
            environment.pop("ORCH_DB", None)
            environment.pop(job_token.PROOF_ENV, None)
            log(f"sandboxed codex exec: kept {database.parent} outside sandbox; "
                "waiter finishes job via ORCH-HANDOFF")
    code: int | None = None  # #91: how the command ended, for ended() and finish()
    budget = job_run.Budget(timeout_seconds)  # #199: the brief prints it
    try:
        if placed.remote:
            remote_output = session.consume if session is not None else None
            if session is not None and placed.steers(harness):
                remote_output = functools.partial(
                    session.consume, on_steer_budget=lambda op: budget.pause() if op == "pause" else budget.resume()
                )
            code = job_run.follow(
                lambda control: placed.follow(
                    harness,
                    remote_env,
                    brief[0],
                    control,
                    report_env=session is not None,
                    output=remote_output,
                    budget=budget,
                    secret_env=secret_binding,
                ),
                beat=beat,
                interval=interval,
                log=log,
                setup=setup,
                teardown=teardown,
                budget=budget,
            )
        else:
            output = session.consume if session is not None else None
            feed = duplex = None
            run_argv = command
            steered: list[codex_steer.CodexSteer] = []
            resume_loop = None
            if claude_steer.requested(owner, environment):
                try:
                    if session is None:
                        raise steer_control.SteerError("telemetry off")
                    if not claude_steer.streams_results(command):
                        raise steer_control.SteerError("Claude print mode needs stream-json output")
                    spool = steer_control.spool_dir(environment)
                    assert spool is not None
                    data = _read_brief(box_brief)
                except (steer_control.SteerError, placed_run.CheckoutError) as exc:
                    log(f"steer: off ({exc})")
                else:
                    def stdin_text() -> str:
                        return _stdin_brief(allow_pipe=True).decode("utf-8", errors="replace")

                    steer = claude_steer.ClaudeSteer(
                        brief=stdin_text if data is None else data.decode("utf-8", errors="replace"),
                        spool=spool, job_id=args.job_id, record_steer=session.record_steer,
                        log=log, budget=budget, session=session,
                    )
                    command = run_argv = claude_steer.steer_argv(command)
                    output, feed = steer.consume, steer.feed
            elif codex_steer.requested(owner, environment):
                try:
                    if session is None:
                        raise steer_control.SteerError("telemetry off")
                    spool = steer_control.spool_dir(environment)
                    assert spool is not None
                    plan = codex_steer.launch(command, Path.cwd())
                    if isinstance(plan, codex_steer.Refusal):
                        raise steer_control.SteerError(f"{plan.option} {plan.reason}")
                    data = _read_brief(box_brief)
                    if data is None and plan.prompt is None:
                        data = _stdin_brief(allow_pipe=True)
                except BriefTooLarge as exc:
                    log(f"steer: off ({exc})")
                    feed = _replay_stdin(exc.head)
                except (steer_control.SteerError, placed_run.CheckoutError) as exc:
                    log(f"steer: off ({exc})")
                else:
                    brief_text = (data or b"").decode("utf-8", errors="replace")

                    def codex_duplex(stdin: IO[bytes], stdout: IO[bytes]) -> None:
                        steer = codex_steer.launch(command, checkout[0].path if checkout else Path.cwd())
                        assert isinstance(steer, codex_steer.AppServerLaunch)
                        steered.append(codex_steer.CodexSteer(
                            steer, brief_text, session, spool=spool, job_id=args.job_id, log=log, budget=budget,
                        ))
                        steered[-1].run(stdin, stdout)

                    run_argv, output, duplex = plan.argv, None, codex_duplex
            else:
                resume_loop = _local_resume_steer(
                    session=session, environment=environment, job_id=args.job_id,
                    argv=command, budget=budget, log=log,
                )
            code = job_run.run(
                run_argv,
                beat=beat,
                interval=interval,
                log=log,
                env=environment,
                setup=setup,
                teardown=teardown,
                started=placed.started,
                open_gate=placed.open_gate,
                output=output,
                feed=feed,
                duplex=duplex,
                execed=placed.execed,
                budget=budget,
                cpu_cap=CPU_CAP,
                steer=resume_loop,
            )
            failure = next((steer.failure for steer in steered if steer.failure), None)
            if code == 0 and failure is not None:
                log(f"codex app-server exited 0 but the job failed: {failure}")
                code = 1
        return code
    except placed_run.CheckoutError as exc:
        reason = " ".join(str(exc).split())
        try:
            requeued = placed.requeue(reason)
        except (QueueError, sqlite3.Error, OSError) as error:
            log(f"job {args.job_id} not started: {reason}; could not requeue it: "
                f"{' '.join(str(error).split())}")
            return 1
        if not requeued:
            log(f"job {args.job_id} not started: {reason}; it changed meanwhile, not requeued")
            return 1
        log(
            f"job {args.job_id} not started: {reason}; slot released and job requeued "
            "(no round or attempt charged)"
        )
        return REQUEUED_EXIT
    except worktrees.WorktreeError as exc:
        log(str(exc))
        return 1
    except (QueueError, sqlite3.Error, OSError) as exc:
        print(f"{prog}: {' '.join(str(exc).split()) or type(exc).__name__}", file=sys.stderr)
        return 1
    finally:
        if budget.expired:
            _record_wall_clock(queue, args.job_id, budget, placed.device.name, log, claim_proof)
            if session is not None:
                session.wall_clock(budget.elapsed())
        usage_probe.join_pass(usage_reads)
        if session is not None:
            if placed.target is not None:
                session.add_rollout(usage_probe.remote_codex(
                    placed.transport, placed.target, session.harness, session.summary.thread_id,
                    home=placed.account_home,
                ))
            usage_probe.read_idle_codex(
                machines, placed.device.name, session.harness, (placed.account, placed.account_home),
                lambda found, account, home: session.add_rollout(found, account, own_login=home is None),
                (lambda home: usage_probe.codex_remote(placed.transport, placed.target, None, home=home))
                if placed.target is not None
                else (lambda home: codex_rollout.newest(home or codex_rollout.default_home(dict(inherited)))),
                log,
            )
            session.finish(code)
        placed.ended(code)  # #91: the exit reason, while the job still runs
        # A remote run's job is finished by its waiter on the box, from the
        # run's exit status and final ORCH-HANDOFF line (lib/waiter.py), so
        # only a box run is failed here.
        # #199: a box run stopped past its budget is failed too, but only
        # once no worker of it runs (run reaped its own), so T6 never
        # retries it beside a live one.
        sandboxed_marker = (
            placed.autostart and not placed.remote and codex_sandbox.is_sandboxed_exec(command)
        )
        settle = (
            (lambda: _settle_box(queue, args.job_id, owner, log, placed.live_worker, claim_proof))
            if (placed.autostart or budget.expired)
            and not placed.remote
            and (not sandboxed_marker or budget.expired)
            else None
        )
        try:
            # #91: requeues a harness that never started; otherwise settles
            # the job while its slot is held (#99 round 2).
            placed.finish(code, settle)
        except (QueueError, sqlite3.Error, OSError) as exc:
            log(f"could not release the device slot: {' '.join(str(exc).split())}")
            if settle is not None:
                settle()  # a settled or requeued job is no longer running: left alone
