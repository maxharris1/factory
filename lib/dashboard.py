"""Read-only, redacted dashboard snapshot (status.json, the pages, tickets.json and inbox.json).

`orch dashboard snapshot` opens the dispatcher database with a SQLite
`mode=ro` URI and reads the tail of poller.log. It never writes either.
It writes status.json, the self-contained pages (PAGES: the eight Mission
Control pages, the Floor at index.html and the Ticket at ticket.html; see
lib/dashboard_page.py), tickets.json and inbox.json to an output directory, each
atomically (temp file in the same directory, fsync, then rename), as one
set: a failed rename puts back every file already renamed. Each page's inline script fetches status.json every 1 to 2
seconds and updates in place. The weekly evals on the Report screen are not in status.json; the
Report screen fetches evals.json for each new status.json, again on later polls
until its generated_at_epoch catches up, and redraws the table from any bundle
newer than the one on the page. A malformed bundle (a missing or unknown
field, a value of a type or form collect_weekly never writes, more than KEEP
weeks or weeks out of order, or a state that disagrees with its weeks or
skipped count) leaves the table as it is.
Without script (or when status.json cannot
be fetched) the server-rendered page reloads every refresh_seconds (15 to
30). The Ticket screen's diagram is model/chart.mmd (lib/dashboard_flow.py).

Secrets: only allowlisted columns are selected (never comment bodies or
environment values, and of a head only the 7-character short sha in `ci_runs`; the environment is not read except for the
ORCH_* path variables). SQLite takes the `round` field out of jobs.detail
with json_extract; the round is kept only when it is digits/digits.
The harness report takes only kind, risk and routing out of it the same
way (lib/harness_report.py), the open fault projection extracts only
fault and device (lib/fault_wake.py), and supplied knowledge extracts only
role_context.knowledge and knowledge (lib/dashboard_knowledge.py). No full job detail is read.
Every free-text value (stuck reasons, poll_errors, deferrals, log lines)
goes through `redact`. It runs its rules
on the text as written and again on a decoded copy (percent and JSON
escapes undone, so encoded secrets are seen); what the decoded pass finds is
cut out of the original text with the rest of its token, so decoding only
ever widens what is hidden. The log tail also goes through
`redact_key_blocks`, which removes private-key blocks that span lines, with
markers matched in decoded form. The finished snapshot is walked once more so every
source string in it has been through `redact` before it is written. Machine
fault titles are derived from the scrubbed snapshot. Each machine_faults
row is {kind, device, title} with handed_at (UTC job creation time) when a
matching fault-to-driver wake in the local factory repo is still open.
Enumerated fields (including ticket workflow states) outside their known
values are shown as "other".

Health (#92): the component heartbeats in orch.health.db beside the
database (lib/health.py, also opened read-only) become `health`; each
down component (including one machines.yml or orch.yml expects that has
never beaten), each harness with queued jobs but no live waiter, and an
orch.health.db that cannot be read is a needs-attention item linked to the
Machine screen, and such a queued job carries `no_waiter`. With no
orch.health.db nothing is flagged. `health.disk` is the poller's last disk
readings from the same file (#2275): the WSL image, the Windows volume
holding it and each device's own disk, a missing one `reading: false`
with null numbers; each reading past its line emits a needs-attention item
(its `health.html#<anchor>` link redirects to the Machine screen). `health.components[].heal` is the
self-heal decision for each component (#2331, heal.published).

Projects (#152): `projects` is each orch.yml project's tracker, ship mode
and round caps as the poller last read its factory.md (lib/project_rules.py).
An unreadable or not-yet-read factory.md is `unknown` with the reason.
`ready` is {label, label_hash, trusted} from orch.yml's intake label and the
logins the feeder trusts, None when the feeder reads no GitHub intake for the project
(Linear in orch.yml or factory.md, or no label). `label_hash` is the first 16
hex of the exact label's sha256 (32 hex would be redacted), so the label
endpoint names the label `label` may show redacted. An unread factory.md does
not clear it. `hold` is {label, label_hash, approver, approver_hash} when the
factory.md hold is honoured at ship, else None; `label_hash` is the first 16
hex of `label.casefold()`'s sha256 and `approver_hash` is the first 16 hex of
`approver.casefold()`'s sha256 (matching `lib.hold.decide`), so a label or
approver login shown redacted still resolves.

Relay (#535): `relay` is {tracked, threads} for the Tickets screen. Threads
are the RELAY_TICKETS tickets that moved most recently, newest first, with
stopped tickets kept until they move again. Each is the ticket's reference
with its newest RELAY_STEPS `handoffs` (rows as in handoff_savings.recent)
and `verdicts` (rows as in poller.verdicts, plus `chip` and `words`, None
when the outcome has no plain words). `now` is where the ticket rests,
from its ticket record: {kind: "stopped", state, stopped_in, age_seconds},
{kind: "shipped", how, age_seconds}, {kind: "idle", state, age_seconds,
waiting_on} (who a held PR waits on, or None), or None for a ticket with
no record. A running or queued job is not in `now`: the page joins it
from `running` and `queued`.

Steering (#4382): each `running` row's `steerable` is whether its run can
be steered (true, false, or null when its slot recorded nothing, it holds
no slot, or the database predates the columns) and `steer_reason` is why:
one of lib/device_pool.py STEER_REASONS, "other" for an unknown stored
value, or null.

Exposure (#1014): each `running` row's `exposure`, and each job in a
ticket flow visit's `jobs`, is its job_exposure row (lib/exposure.py):
{model, effort, harness, cli_version, brief_sha256, skill_paths, host,
factory_revision}, every field "unknown" when none was recorded, plus
`round`, the review round the job ran in: its detail's round number, else
its qa_runs round, else "unknown". skill_paths is a list, or
"unknown". A digest is a list of 16-character parts the page joins,
since a whole one reads as an opaque token and would be redacted; a value
that is not a digest is one part.

Asked commit: a `tickets` row waiting on awaiting-ok, visual-qa-review or
qa-parked carries `asked_head_parts`, the full commit SHA its ship hold or QA
pause was recorded for, as such a list. The row has no such key when no full
SHA was recorded. The page compares it with the PR's live head, so an answer
for a newer commit takes one more press.

CI (#717): `ci_runs` is {runs, failures} from the ci_jobs table the poller
writes. A run is one ticket head's jobs, from every workflow; its status
is derived, never stored: any job in progress, or some done and some
queued, is in_progress; all queued is queued; all completed is failed when
any conclusion is in CHECK_FAILED, else passed. `runs` lists only queued
and in_progress runs, newest first: {repo, ticket_id, source, pr, tracker,
head_short, status, age_seconds, jobs}. A job is {name, status,
conclusion, run_id, job_id, runner_kind, runner_name, created_at,
started_at, completed_at, elapsed_seconds, queue_seconds}; runner_kind None means not looked up yet.
`failures` is the newest RECENT_CI_FAILURES failed jobs that completed in
the last CI_FAILURE_WINDOW at the current head: the ticket reference, head_short,
name, conclusion, run_id, job_id, tests (the first CI_TESTS_SHOWN failing
test names), more_tests, age_seconds since the job completed, and
run_checks, the {status, conclusion} of every job at that head. No URL
is stored, since redaction
hides every URL: the pages build the github.com PR, commit, job log and
issue-search links from these parts.

CI pool (#823): `ci_pool` is {state, age_seconds, reads, runners} from the
ci_runners table: the self-hosted runners of each project whose factory.md
sets ci_runner, as the poller last read them. A runner is {repo, name, os,
status, busy, labels}, ordered by repo then name; status is online or
offline. age_seconds is the age of the oldest repo's read. state is unread
with no rows, live while age_seconds is at most CI_POOL_STALE_SECONDS,
else stale.
`reads` (#2329) is one {repo, read_at, age_seconds, ok, error} per
project from the ci_pool_reads table: the poller's last pool read, and
the redacted error text when it failed.

Merge queue: each member in `tickets` carries `merge_queue` with its position
and size within the repo, age since approval, latest CI and base observations,
reason and wait duration. The position is independent of dashboard filters.

CI attention (#955): `ci_attention` is {base_red, stale}: base_red counts
the open tickets whose red CI is held because the PR base fails the same
check, stale the open tickets flagged needs-attention `ci-stale`.

CI lane (#823): `ci_lane` is lib/ci_lane.ci_lane(snapshot): the runner
slots, the GitHub-hosted, queued and failed groups and one card per ticket
with its progress counts. The script draws it; the server render works it
out again from ci_pool, ci_runs and tickets.

QA (#790): `qa` is {runs, cap, runners, queued, lanes} from the qa_runs and
qa_lanes tables the QA worker writes. `runs` holds each tracked ticket's
runs at the head of its newest run row of any scope or state, by ticket
and primary before shootout, then leaves out that head's scope none and
cancelled or stale runs, so an older head never shows: {repo,
ticket_id, runner, arm, state, scope, result, lanes, lane_nos, passed,
total, elapsed_seconds, run, evidence, evidence_label, comment, pr,
scenarios, media}. `lanes`
counts the distinct slices launched (base checks left out). `lane_nos` is
the run's distinct qa_lanes lane numbers, base checks included, ascending:
the lanes a `&lane=` address may select. `passed` and
`total` are set only once the run is reported: over the newest attempt of
each head slice (regression slices run on the base commit and are left
out), `total` is the scenarios asked and `passed` those its lane result
marks verified. `elapsed_seconds` runs from started_at to now, or
to finished_at once reported. `run` is the run id as two 16-character
halves (a whole 32-hex id would be redacted), or None when the id is not
32 hex. `evidence` is present, none or pruned. After bucket deletion it
stays present while the run has local files beyond manifests and results.
`evidence_label` is None for present evidence, else "no evidence" or
"evidence pruned". The page joins `run` into the
`/qa/runs/<run_id>` evidence link only when `evidence` is present and
shows the label as plain text otherwise. `comment` is the run row's QA
report comment id (max_actions.public_comment_id): a GitHub comment id
or a Linear comment UUID. `pr` is the run's QA job's PR number (its
detail's pr_number, all digits), the PR the QA worker posted that
comment on, or None. The page's QA comment link goes to `pr`, else to
the ticket's PR or source issue. `scenarios` is the ordered [{id, result}]
list from the newest attempt of each reported head slice once the run is
reported, else []. `media` is up to QA_RUN_MEDIA_LIMIT chunked visual media
entries from qa_evidence.visual_media when `evidence` is present and `run`
is set, else []. The evidence folder and the prune time are
not carried. `cap` is orch.yml
qa.max_cloud_lanes (None without an OrchConfig), the lane cap each runner
has. `runners` is {runner, open} for each name in QA_RUNNERS, open being
its lanes launching or running. `queued` is {repo, count} of queued qa
jobs per repo, by repo. `lanes` lists the launching and running lanes,
newest started first, then up to RECENT_QA_LANES other lanes that finished
within QA_LANE_WINDOW seconds, newest finished first. Each is {repo,
ticket_id, run, lane, lane_no, runner, state, agent_url, has_stream,
scenarios, elapsed_seconds, telemetry}.
`repo` and `ticket_id` come from the lane's qa_runs row, or None without
one. `run` and `lane` are the run and lane ids as two 16-character halves,
or None when an id is not 32 hex. A page can open `/replay/<lane_id>` from
`lane`. `agent_url` is the lane's cloud agent URL for claude-cloud and
cursor-cloud alike. It must be https with a host whose labels are nonempty
letters, digits, `_` and `-`, or a dotted-quad IPv4 address when the last
label is numeric, no userinfo, only characters from a strict allowlist and
no secret-shaped part, else it is None. It is a QaAgentUrl, so the final
scrub keeps it. `has_stream` is true when a job_telemetry row keyed by the
lane_id has a non-empty replay_dir. It is false when that table or column
is missing. `scenarios` is the lane's asked scenario ids, each through
`_qa_scenario_id`, or [] when qa_lanes.scenarios is null, not a JSON list of
strings, or absent. `telemetry` is lib/dashboard_telemetry.py's summary of
the job_telemetry row whose job_id equals the lane_id for a launching or
running lane, else null (a finished lane, or no such row). Missing tables
read as no runs, no open lanes, no queued jobs and no lanes.

Ticket rows (#670, #671): each status.json `tickets` row carries
`state_age_seconds`, its record's value below (null when unknown), and
`shipped_at` and `shipped_how`, its record's `shipped.at` and `shipped.how`
(both null when the ticket is not shipped; `shipped_at` is also null when
the time is unknown). An `abandoned` ticket with a stored `closed_at` (#991)
counts its current visit, and so its age and `stopped.at`, from that close.
Each row also carries `spend`, its record's value below.

Urgent (#3294): each `tickets` row carries `urgent`, its ticket_priority
mark looked up by lowercased repo and ticket id; false with no mark or no
table.

Titles (#1751): each feeder item and each `tickets` row carries `title`,
the feeder_items title through `_clean` capped at 120. A ticket row's is
looked up in the whole feeder_items table by repo (casefolded) and issue
(its source without the leading `#`, else its ticket id), null with no
match or no table.

Tree (#5466): `tree` is {days, chains}, the ticket chains the Tickets
page's Tree view draws (lib/dashboard_tree.py, lib/ticket_chains.py; shape in
docs/design/mission-control/tree-view/README.md, "Data"). A chain is {id,
name, more, type, older_done, tickets}; a ticket is {key, address, label,
title, type, state, leftover, depends_on, done_days_ago}. Built from every
feeder_items row's links and followup_filings leftovers, joined to the
`tickets` rows. Strings go through `_clean`, titles capped at 120. A malformed
depends_on cell gives no links. None before the feeder's first poll or when
feeder_items lacks depends_on, split_parent or ticket_type.

Blockers (#1757): each feeder item in FEEDER_WAITING carries `blocked_by`,
a list of {kind, ref, path, note} read from its raw stored waiting_reason.
`kind` is `ticket` or `file`, `path` is the held file or null, and `note`
is the label's bracket note (such as `status unreadable`) or null. A `#N`
label takes the item's repo, and `ref`, `path` and `note` go through
`_clean`. Three whole reasons are read: `waiting on <labels>` keeps each
bracket note, `waiting on file <path> held by <labels>` gives `file`
entries, and `waiting on a blocker cycle: A -> B -> A` drops the item
itself at both ends of the loop. Anything else gives [], and other items have no key.

Ticket records (#530): tickets.json holds one record per tracked ticket
(the tickets in status.json's `tickets`), built from the database whether
or not the ticket has a job. The snapshot carries them under RECORDS, so
the final scrub covers every string; the writer keeps that key out of
status.json and the pages. The file is compact JSON with sorted keys, and
every <, > and & is written as a JSON escape:

    {schema: 1, generated_at_epoch, tickets: {"<repo>#<ticket_id>": record}}
    record:   {repo, ticket_id, state, state_age_seconds, round, hops,
               off_chart_count, terminal, hops_to_shipped, all_durations_known,
               visits, shipped, stopped, spend, jobs, qa, actions, knowledge}
    actions:  the ticket's status.json row `actions`, the same list
    spend:    {jobs, tokens_in, tokens_out, cost_usd} over every job the
               ticket ever had (ticket_totals), NO_SPEND with none
    visits:   job_flow's visits, unchanged: [{state, who, started_at,
               duration_seconds, time_known, off_chart, reason, current,
               jobs: [{job, action, recipient, exposure, suite_wait_seconds,
               handoff, verdict, qa, job_parts, has_stream, finished,
               ended, end_reason, elapsed_seconds}]}], every job
               of the ticket in exactly one visit;
               `handoff` is the job's public comment id or null.
               `verdict` is the numeric handoff of a review job or null.
               `qa` is null for a job with no
               qa_runs row, else {runner, state, result, run, evidence,
               evidence_label, comment, pr, scenarios, media} of its row
               (the primary arm's newest), each valued as in a QA run's
               entry; `job_parts` is the job id's
               two 16-hex halves, null unless it is 32 hex; `has_stream`
               is true when its job_telemetry row has a non-empty text
               replay_dir. `ended` is done, failed, cancelled or null.
               `finished` is true when `ended` is set. `end_reason` is the
               failure or stop event name when known. `elapsed_seconds` is
               its job_telemetry row's elapsed_seconds once finished, else null
    shipped:  null | {at, how: "merged" | "handed-off", intake_to_ship_seconds,
               revise_rounds, jobs, tokens_in, tokens_out, cost_usd}
    stopped:  null | {state, at, stopped_in, reason, ways_out: [{to, label}]}
    jobs:     the ticket's status.json running rows, newest first, then its
               queued rows, each without `flow`
    qa:       the ticket's QA runs across every head, newest first, at most
               QA_RECORD_RUNS, each shaped as a qa.runs entry; runs of scope
               none and cancelled or stale runs are left out, except
               runs cancelled job-failed or job-cancelled, which can park QA
    knowledge: per-job supplied knowledge from lib/dashboard_knowledge.py:
               {jobs: [{job, action, state, reason, fallback, omitted,
               withheld, foreign, more, facts: [{ref, kind, reason, snippet,
               links, more_links, status, superseded_by, provenance,
               correct}]}], more}

Knowledge (#4963): each ticket record carries bounded, project-scoped,
redacted supplied knowledge for up to the 10 newest jobs (`more` counts the
rest), up to 12 facts per job (`more` counts the rest) and up to 4 links per
fact (`more_links` counts the rest). Each job's `job` is its 8-character id
and `state` is `available`, `none` (null packet), or `unavailable` with
`reason` `not-recorded` (no packet recorded or invalid detail JSON) or
`unreadable` (packet failed `read_knowledge`). Anchors publish as
`{repo, sha, path, line}` with 16-character sha parts, claims publish as
`{kind: "claim", id_hash}` using the first 16 hex of sha256, same-project
GitHub URLs publish as `{repo, path}`, foreign anchors and foreign GitHub
URLs are dropped (foreign anchor facts counted in `foreign`), other URLs
render via `redact`, and cross-project refs in snippets become
`[other project]`.

Each fact explains itself (#5678). `kind` is `guidance` (a repo anchor) or
`claim`. A guidance fact is `current`, its `provenance` is the anchor and its
`correct` is `{via: "pull-request", repo, path, line}`. A claim fact is
resolved read-only by the resolver `orch knowledge inspect` runs, in the
claim's own scope and repository binding at the snapshot time: `status` is
`current`, `historical` (superseded, also by a successor's incoming link;
`superseded_by` is the successor's `{kind, id_hash}`), `expired`,
`conflicting`, `overridden`, `revoked`, or `unknown` (no row, unreadable row
or unresolvable scope; null `provenance` when the row is unreadable).
Personal, owner-bound and other-project claims are dropped and counted in
`foreign`. `provenance` is `{kind, claim_key, scope, authority, source: {kind,
ref, recorded_at}, revision: {version, git_sha, ref}, evidence: [{kind,
locator}], more_evidence}` with up to 4 same-project evidence items; a locator
no URL parser reads publishes as `[unreadable link]`. Only a `current` claim
carries `correct`: `{via: "orch knowledge", inspect: argv, then: ["challenge",
"supersede"]}`, where `inspect` is the `orch knowledge inspect --repo` call
that shows the claim to an authorized `--caller`, and its fingerprint for the
edit. Old-snapshot contract: a tickets.json record with no
`knowledge` key means unavailable.

A key is the stored repo and ticket id, redacted but not cut short, so it
can be longer than the record's shown `repo` and `ticket_id`. Tickets that
redaction alone makes equal take a `~<n>` suffix.

`shipped` is set when the ticket's state is on the Shipped shelf: `at` is
when it first reached a Shipped state, and `how` is "handed-off" when that
state was handed-off. Its totals cover every job the ticket ever had; tokens
and cost are null when no job reported them. `stopped` is set when the board
puts the ticket in its Stopped column; a stuck flag on a state that is not a
stop reads as stopped in "stuck". A record is shaped so the Ticket screen's
`detailModel({flow: record}, chart)` (story_core.js) reads it as it reads a
job row. A job whose ticket is not tracked has no record.

Inbox packets: inbox.json holds one packet per status.json ticket
row whose `wait` is set, keyed by that row's tickets.json key. They are
carried under INBOX, so the final scrub covers them, kept out of
status.json and the pages, and written in tickets.json's format:

    {schema: 1, generated_at_epoch, tickets: {<tickets.json key>: packet}}
    packet:   {wait_key, repo, ticket_id, source?, pr?, tracker, why, history, substance, brief}
    history:  {state, round, round_cap, hops, retries, ci, qa, spend, blocks, latest_job}

`round_cap` is the cap of the newest job whose detail.round is `<n>/<cap>`.
`ci` is the ci_jobs check that ran newest {check, status, conclusion}, by
its own created, started or completed time before the poll that saw it. `qa`
is the primary-arm run at the newest QA head {result, passed, total, evidence},
where evidence is the `/qa/runs/` path as parts to join, or null unless
present. `spend` is {jobs, tokens_in, tokens_out, cost_usd}. `blocks` lists
the feeder items whose `blocked_by` names the ticket. `latest_job` is the
newest job {job_id (8 characters), has_stream}. Each of round_cap, ci, qa
and latest_job is null when its table or row is missing.

`brief` is the newest `ready` wait_briefs row whose wait_key equals the raw,
uncapped wait_key, re-checked by `wait_brief.parse_brief`, plus its `status`
and `updated_at`; it is null when no row matches or the stored brief fails.

`substance` is what the wait is about, one SUBSTANCE builder per why:

    plan-size:        {estimate, padded, cap_lines, criteria, cap_criteria, parts: [{title, estimate}]}
    question:         {questions: [{text, options, default}], asked_on: "github" | "linear"}
    stuck:            {stuck_reason, stuck_since, failing_step: {action, recipient} | null}
    waiting-external: {linear_state, external_at}
    repeat-stop:      {stop, finding_ids, qa_failed, context, options}
    unsat:            {stop, finding_ids, qa_failed, context, options}
    capped:           {finding_ids, qa_failed, engine_outcome}
    blocked:          {finding_ids, qa_failed, engine_outcome}
    awaiting-ok:      {hold_reasons, approver, qa: {result, passed, total} | null}
    visual-qa-review: {hold_reasons, approver, qa: {result, passed, total} | null, media_count}
    qa-parked:        {head}

padded, cap_lines, criteria and cap_criteria come from the over-size line
of the clarify job that parked the plan, all null without it. asked_on is
"linear" for a Linear ticket with no PR yet. failing_step is the stuck wake
job's, else the paused action's. finding_ids and qa_failed come from the
review event that parked or stopped the ticket, the newest one for capped
and blocked. stop is the Stop kind, options its STOP_OPTIONS names, and
context the question of the clarify job that event woke. engine_outcome is
the engine decision on that event, null without one. hold_reasons and
approver come from the ship hold, empty and null without one. qa is the
newest primary run at the held head, null without a hold or a run, with
result, passed and total null while that run is not reported. media_count
counts the ticket's visual QA media, which keep the previous run's while a
rerun waits.
"""

from __future__ import annotations

import hashlib
import ipaddress
import json
import math
import os
import pickle
import re
import sqlite3
import shutil
import tempfile
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import fields
from datetime import datetime, timezone
from pathlib import Path
from typing import NamedTuple, TypeVar, cast
from urllib.parse import unquote, urlsplit

import yaml

from lib import account_doctor, attention, dashboard_tree, disk_wake, epoch, exposure, item_owner, maint_weekly, wait_brief
from lib import health as component_health
from lib import cloud_dev, harness_report, intake_pause, live_settings, report_measures, routing_settings, venue_routing
from lib.config_overlay import apply_overlay
from lib.dashboard_accounts import identity_hash, read_accounts
from lib.dashboard_config import REFRESH_DEFAULT, REFRESH_MAX, REFRESH_MIN
from lib.dashboard_evals import evals_json
from lib.dashboard_flow import (
    JobStep,
    Transition,
    anchor_close,
    flow_age_since,
    job_flow,
    retick_flow,
    load_chart,
    shipped_facts,
    stop_facts,
)
from lib.dashboard_telemetry import attach as attach_telemetry
from lib.dashboard_telemetry import _maybe_count, read_telemetry, summaries, ticket_totals
from lib.dashboard_usage import read_usage
from lib import merge_queue_status
from lib.dispatch.constants import (
    CI_BASE_RED,
    CI_INFRA_BLOCKED_REASON,
    CI_RERUN_REFUSED,
    CI_STALE_REASON,
    CI_WAIT_REASONS,
    HANDED_OFF_EXTERNALLY,
    OK_OUTCOMES,
    OK_WITHOUT_APPROVE,
)
from lib.ask_questions import asked_questions
from lib.ci_lane import CI_WAIT_CAUSE, ci_lane
from lib.dispatch.shared_rules import STOP_OPTIONS, Stop
from lib.dispatch.types import CHECK_FAILED
from lib.dashboard_page import PAGES, STATIC_ASSETS, machine, qa_evidence, render_page, render_pages, render_static_assets
from lib.dashboard_page import duration as _duration
from lib.dispatch.schema import QA_LANE_STATES
from lib.eval_report import RUN_FAILURE_EVENTS
from lib.factory_md import QA_RUNNERS
from lib.feeder import STATES as FEEDER_STATES
from lib.dispatch.cycle_clock import LOCK_ERRORS, SLOW_CYCLE
from lib.feeder_gates import ATTENTION_REASONS as FEEDER_ATTENTION_REASONS
from lib.feeder import (
    FEEDER_TABLE,
    feeder_counts,
    feeder_items,
    github_intake_label,
    intake_trusted,
    last_feeder_poll,
)
from lib.handoff import STATES as WORKFLOW_STATES
from lib.handoff import plan_estimate
from lib.followups import split_parts
from lib import heal
from lib.device_pool import STEER_REASONS
from lib.job_state import (
    DEAD,
    JOB_STATES,
    RUN_DIED,
    RUNNER_GONE,
    STALE,
    Alive,
    JobStateConfig,
    derive,
    liveness,
    read_placements,
    stale_cause,
)
from lib.linear_webhook import read_health
from lib.load import load_yaml
from lib.machines_yml import DEFAULT_ORCH_HOST
from lib.orch_yml import POLL_SECONDS, POLL_SECONDS_ALLOWED, OrchConfig
from lib.pr_title import SOURCE, read_sources
from lib.project_rules import Hold
from lib.project_rules import read_holds as read_project_holds
from lib.project_rules import read_routing as read_project_routing
from lib.project_rules import read_rows as read_project_rules
from lib.qa_cloud import SCENARIO_RESULTS, qa_id
from lib.queue import (
    ACTIONS, HARNESS_ACTIONS, LOCAL_GATE_PASSED, RECIPIENTS, STATES, STOPPED_BY_APPROVER, PriorityMark,
    job_venue, passed_head, priority_marks, stored_timeout, venue_held,
)
from lib.role_router import ORCHESTRATOR_BOT, ROOT, ROUTING_PATH, role_matrix
from lib.schema import TICKETS
from lib import dashboard_knowledge, max_actions
from lib.project_identity import ProjectIdentityRegistry
from lib.qa_evidence import evidence_status, local_evidence, open_evidence_root
from lib.status import PAUSED_STATES, _hold_approvers
from lib.wait import OWNING_BOTS
from lib.waiter import WaiterError, default_harness_config, load_harness_command
from lib.worktrees import pid_alive

SCHEMA = "factory-dashboard/v1"
RECORDS = "ticket_records"
INBOX = "inbox"
EVALS = "evals"
TICKETS_SCHEMA = 1
INBOX_SCHEMA = 1
LOG_TAIL_LINES = 50
LOG_TAIL_BYTES = 256 * 1024
RAW_LINE_LIMIT = 4096
LINE_LIMIT = 300
RECENT_ERRORS = 20
RECENT_DEFERRALS = 10
RECENT_HANDOFFS = 12
RECENT_VERDICTS = 12
RELAY_TICKETS = 12
RELAY_STEPS = 40
SETTINGS_AUDIT = "settings-audit.jsonl"
SETTINGS_RESULTS = 50
AUDIT_KEYS = ("id", "actor", "requested_at", "applied_at", "device", "field", "previous", "new",
              "result", "error", "backup", "restarted", "pending", "version", "target", "account")
AUDIT_RESULTS = ("applied", "pending", "ok", "signed-out", "mismatch", "expired", "cancelled", "failed", "refused")
# The Linear share of the hourly API budget the poller allows itself
# (lib/poll_source.py LINEAR_*_PER_HOUR * LINEAR_SHARE).
LINEAR_BUDGET_REQUESTS_PER_HOUR = 1250
LINEAR_BUDGET_COMPLEXITY_PER_HOUR = 1_500_000
# Poll health from the age of the last finished cycle (orch poll), scaled to
# the poller's own poll_seconds (30 or 60): ok up to two cycles plus 30
# seconds, late up to five cycles, stale after that.


def health_thresholds(poll_seconds: int) -> tuple[int, int]:
    """(ok, late) cycle-age limits in seconds for a `poll_seconds` poller."""
    return 2 * poll_seconds + 30, 5 * poll_seconds


HEALTH_OK_SECONDS, HEALTH_LATE_SECONDS = health_thresholds(POLL_SECONDS)
# A handled orch:v1 comment's outcome as the dispatcher writes it.
_OUTCOME = re.compile(r"^[a-z][a-z0-9-]{0,47}$")
_ROUND = re.compile(r"[0-9]{1,3}/[0-9]{1,3}")
_DETAIL_ROUND = "CASE WHEN json_valid(detail) THEN json_extract(detail, '$.round') END"
MACHINES_MAX_BYTES = 256 * 1024
_LIVE_FIELDS = frozenset(f.name for f in fields(live_settings.Switch))
WAIT_RECIPIENTS = ("claude", "codex", "cursor", "gemini")
HARNESSES = ("claude", "codex", "cursor", "gemini")
TRACKERS = ("github", "linear")
ATTENTION_REASONS = (
    "ship-failed", "dedupe-dropped", "edited-comment", "base-mismatch", "stack-retarget-failed",
    "stack-parent-closed", "deploy-conflict", "linear-reopen-failed", "linear-not-reopened",
    SLOW_CYCLE, LOCK_ERRORS, CI_INFRA_BLOCKED_REASON, CI_RERUN_REFUSED, CI_STALE_REASON, OK_WITHOUT_APPROVE,
    *FEEDER_ATTENTION_REASONS, account_doctor.REASON, attention.CLEANUP_FAILING,
    attention.DRIVER_WAKE_UNANSWERED, attention.QA_RUNNER_CIRCUIT_OPEN, disk_wake.DISK_USAGE_HIGH,
    maint_weekly.MAINT_WEEKLY_FAILED,
)
DRIVER_INBOX_LIMIT = 200
REPO_LIMIT = 39 + 1 + 100
CAPS = {
    "repo": REPO_LIMIT,
    "ticket_id": 64,
    "source": 64,
    "pr": 16,
    "wait_key": 320,
    "check": 120,
    "block": 160,
    "job_id": 8,
    "evidence": 16,
    "part_title": 120,
    "question": 240,
    "option": 160,
    "stuck_reason": 200,
    "finding_id": 64,
    "stop_context": 600,
    "hold_reason": 64,
    "approver": 64,
    "head": 40,
}
LIST_CAPS = {"blocks": 20, "parts": 10, "questions": 8, "options": 8, "finding_ids": 10, "hold_reasons": 8}
NO_SPEND = {"jobs": 0, "tokens_in": None, "tokens_out": None, "cost_usd": None}
QA_RUNS_PATH = "/qa/runs/"
DEVICE_NAME_LIMIT = 64
PULL_STATES = ("queued", "claimed", "acked", "done")
_WAKE_COLUMNS = {"pull_state", "payload", "claimed_by", "claimed_at", "finished_at", "result", "created_at"}

HANDOFF_SAVINGS_DEFINITION = (
    "scripted = jobs for claude, codex or cursor that `orch wait` claimed and "
    "the bot finished with an orch:v1 handoff comment (jobs.state = 'done' "
    "with a handoff_comment_id). Each one is a handoff routed from an orch:v1 "
    "comment to a bot by script, with no bot messaging another bot. "
    "scripted_in_flight = such jobs claimed and still running. "
    "bot_to_bot = jobs routed to grok: each one wakes Grok Bot to read the "
    "ticket and hand off by hand (stops, clarify, refusals, ship failures). "
    "scripted_share = scripted / (scripted + bot_to_bot). The database does not "
    "record bot messages sent outside the factory, so grok wakes are the "
    "measurable stand-in for bot-to-bot handoffs. "
    "engine_handled = granted plus landed rulings in the engine_decisions log, "
    "and engine_escalated = escalated rulings in that log."
)
SCRIPTED_SHARE_DEFINITION = (
    "Scripted share is the part of handoffs a script routed straight to the "
    "next bot, scripted / (scripted + grok wakes), rather than one bot waking another."
)


class DashboardError(RuntimeError):
    pass


# --- redaction --------------------------------------------------------------

from lib.redact import (  # noqa: F401
    DECODE_ROUNDS,
    ENCODED_MARK,
    KEY_BLOCK_MARK,
    MARKER,
    REDACT_CACHE_SIZE,
    REDACT_PASSES,
    SECRET_NAME,
    Rule,
    _apply_rules,
    _decode_map,
    _decoded_pass,
    _NON_OPAQUE_RULES,
    _redact_pass,
    _RULES,
    _strip_control,
    redact,
    redact_key_blocks,
)


def _clean(value: object, limit: int = LINE_LIMIT) -> str:
    """Free text: strip control characters, redact, then cap the length."""
    text = redact(_strip_control(str(value)))
    if len(text) > limit:
        text = text[: limit - 1] + "…"
    return text


def stuck_detail(reason: object) -> str | None:
    return None if reason is None else _clean(reason, 200)


def _enum(value: object, allowed: Iterable[str]) -> str:
    return str(value) if str(value) in tuple(allowed) else "other"


FEEDER_WAITING = ("waiting-blocked", "waiting-capacity")
_WAIT_REPO = r"[\w.-]{1,39}/[\w.-]{1,100}"
_WAIT_LABEL = rf"(?:(?:{_WAIT_REPO})?#[1-9][0-9]{{0,9}}|[A-Z][A-Z0-9]{{0,9}}-[1-9][0-9]{{0,9}})"
_WAIT_NOTE = r" \([^()]*\)"
_WAIT_PART = rf"{_WAIT_LABEL}(?:{_WAIT_NOTE})?"
_WAIT_NOTED = rf"({_WAIT_LABEL})(?: \(([^()]*)\))?"
_WAIT_REASON = re.compile(
    "waiting on (?:"
    rf"a blocker cycle: (?P<cycle>{_WAIT_LABEL}(?: -> {_WAIT_LABEL})+)"
    rf"|file (?P<path>\S{{1,{LINE_LIMIT}}}) held by (?P<holders>{_WAIT_LABEL}(?:, {_WAIT_LABEL})*)"
    rf"|(?P<labels>{_WAIT_PART}(?:, {_WAIT_PART})*)"
    ")",
    re.ASCII,
)


def _blocked_by(reason: object, repo: object) -> list[dict]:
    if not (isinstance(reason, str) and isinstance(repo, str) and re.fullmatch(_WAIT_REPO, repo, re.ASCII)):
        return []
    match = _WAIT_REASON.fullmatch(reason)
    if match is None:
        return []
    path = match["path"]
    if match["cycle"]:
        loop = match["cycle"].split(" -> ")
        labels = [(label, None) for label in loop[1:-1] if label != loop[0]] if loop[0] == loop[-1] else []
    elif path:
        labels = [(label, None) for label in match["holders"].split(", ")]
    else:
        labels = re.findall(_WAIT_NOTED, match["labels"], re.ASCII)
    return [
        {
            "kind": "file" if path else "ticket",
            "ref": _clean(repo + label if label.startswith("#") else label, 160),
            "path": _clean(path) if path else None,
            "note": _clean(note) if note else None,
        }
        for label, note in labels
    ]


class QaAgentUrl(str):
    pass


_SCRUB_KEEPS = frozenset({int, bool, type(None), max_actions.CommentId, QaAgentUrl})


def _scrub(value: object) -> object:
    if isinstance(value, str):
        return redact(value)
    if isinstance(value, dict):
        return {
            key: item if type(item) in _SCRUB_KEEPS else _scrub(item)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [item if type(item) in _SCRUB_KEEPS else _scrub(item) for item in value]
    if isinstance(value, float) and not math.isfinite(value):
        return None
    return value


# --- reuse between builds -----------------------------------------------------

ROLLUP_SECONDS = 60.0
T = TypeVar("T")


_AGE_MARK = -7_310_946_285_013


def _without_ages(record: dict) -> tuple[dict, list[int]]:
    """The record with a mark for each age that grows while its ticket stands
    still (even a finished one's), and those ages in the order JSON sorts them."""
    ages: list[int] = []
    still = dict(record)
    if type(record.get("state_age_seconds")) is int:
        ages.append(record["state_age_seconds"])
        still["state_age_seconds"] = _AGE_MARK
    visits = []
    for visit in record.get("visits", ()):
        if visit["current"] and type(visit["duration_seconds"]) is int:
            ages.append(visit["duration_seconds"])
            visit = {**visit, "duration_seconds": _AGE_MARK}
        visits.append(visit)
    if visits:
        still["visits"] = visits
    return still, ages


class RecordTexts(dict[str, str]):
    """Each ticket record as the scrubbed JSON text tickets.json carries."""


class BuildCache:
    """What one long-lived process carries from one snapshot build to the next.

    A ticket record is scrubbed and encoded again only when its raw value
    changed, its ticking ages aside (_without_ages): those are numbers, which
    _scrub never alters, and are written into the kept text. The raw value is
    compared by a digest of its pickle, which keeps str apart from the str types
    _scrub leaves alone, so text is reused only for a record _scrub would treat
    the same way. Week-long rollups are kept for ROLLUP_SECONDS. One build runs
    at a time, so nothing here locks.
    """

    def __init__(self) -> None:
        self._records: dict[str, tuple[bytes, list[str]]] = {}
        self._rollups: dict[str, tuple[object, float, object]] = {}
        self._by_version: dict[str, tuple[object, object]] = {}

    def record_texts(self, records: Mapping[str, dict]) -> RecordTexts:
        held: dict[str, tuple[bytes, list[str]]] = {}
        texts = RecordTexts()
        for name, record in records.items():
            still, ages = _without_ages(record)
            digest = hashlib.blake2b(pickle.dumps(still, protocol=5), digest_size=32).digest()
            before = self._records.get(name)
            if before is None or before[0] != digest:
                before = (digest, _compact(_scrub(still)).split(str(_AGE_MARK)))
            pieces = before[1]
            if len(pieces) != len(ages) + 1:  # the mark's own digits are in the record
                texts[name] = _compact(_scrub(record))
                continue
            held[name] = before
            texts[name] = pieces[0] + "".join(
                json.dumps(age) + piece for age, piece in zip(ages, pieces[1:])
            )
        self._records = held
        return texts

    def rollup(self, name: str, key: object, now: float, compute: Callable[[], T]) -> T:
        held = self._rollups.get(name)
        if held is not None and held[0] == key and 0 <= now - held[1] < ROLLUP_SECONDS:
            return cast(T, held[2])
        value = compute()
        self._rollups[name] = (key, now, value)
        return value

    def by_version(self, name: str, version: object, compute: Callable[[], T]) -> T:
        """Reuse a pure database read while `version` (bracketed PRAGMA data_version) is unchanged."""
        if version is None:
            return compute()
        held = self._by_version.get(name)
        if held is not None and held[0] == version:
            return cast(T, held[1])
        value = compute()
        self._by_version[name] = (version, value)
        return value


# --- reading ------------------------------------------------------------------


def open_readonly(path: Path) -> sqlite3.Connection:
    """Open an existing database with a SQLite mode=ro URI and query_only.

    Symlinks are resolved first, so the existence check, the URI and the
    -wal/-shm files SQLite uses all belong to the real file. It never uses
    immutable=1: the poller's writers come and go (the -wal is removed when
    the last one closes), so SQLite's normal shared locks and WAL reads are
    what keep a read consistent while a writer commits or checkpoints. Like
    any reader of a WAL database, SQLite may create the -wal and -shm files
    beside it. When it cannot (a read-only directory), the open fails with
    that explanation rather than falling back to an unlocked read.
    """
    try:
        real = path.resolve(strict=True)
    except (OSError, RuntimeError):
        raise DashboardError(f"database does not exist: {path}") from None
    if not real.is_file():
        raise DashboardError(f"database does not exist: {path}")
    uri = real.as_uri() + "?mode=ro"
    connection: sqlite3.Connection | None = None
    try:
        connection = sqlite3.connect(uri, uri=True)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA query_only = ON")
        # Opening is lazy; read the schema now so a failure surfaces here.
        connection.execute("SELECT count(*) FROM sqlite_master").fetchone()
        return connection
    except sqlite3.Error as exc:
        if connection is not None:
            connection.close()
        message = f"cannot read database {real}: {exc}"
        if not os.access(real.parent, os.W_OK):
            message += (
                f" ({real.parent} is not writable, so SQLite cannot create the"
                " -wal/-shm files a WAL database is read through; the dashboard"
                " does not fall back to an unlocked immutable=1 read)"
            )
        raise DashboardError(message) from exc


def read_log_tail(
    path: Path, *, lines: int = LOG_TAIL_LINES, line_limit: int = RAW_LINE_LIMIT,
) -> list[str]:
    """Return the last `lines` lines of a regular file, control characters removed.

    Only the final LOG_TAIL_BYTES are read. A line longer than line_limit
    is replaced by a marker rather than cut, so a cut can never leave half a
    secret that the redactor no longer recognizes.
    """
    return _log_tail(path, lines, line_limit)[2]


def _log_tail(path: Path, lines: int, line_limit: int) -> tuple[int, int, list[str]]:
    if not path.is_file():
        return 0, 0, []
    with path.open("rb") as handle:
        handle.seek(0, os.SEEK_END)
        size = handle.tell()
        start = max(0, size - LOG_TAIL_BYTES)
        handle.seek(start)
        data = handle.read(size - start)
    size = start + len(data)
    raw = data.split(b"\n")
    if start > 0 and raw:
        raw = raw[1:]
    if raw and raw[-1] == b"":
        raw = raw[:-1]
    kept = raw[-lines:]
    first = size - sum(len(item) + 1 for item in kept) + (0 if data.endswith(b"\n") or not kept else 1)
    result: list[str] = []
    for item in kept:
        text = item.decode("utf-8", errors="replace").rstrip("\r")
        if len(text) > line_limit:
            result.append("[long line omitted]")
        else:
            result.append(_strip_control(text))
    return first, size, result


def _age(now: float, then: float | str | None) -> int | None:
    if then is None:
        return None
    return int(max(0.0, now - epoch.read(then)))


def _tables(connection: sqlite3.Connection) -> set[str]:
    return {
        str(row["name"])
        for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
        )
    }


_VERDICT_TIMES = (
    ("jobs", "MIN", "created_at", "source_comment_id"),
    ("jobs", "MAX", "finished_at", "handoff_comment_id"),
    ("ticket_state", "MAX", "approved_at", "approve_comment_id"),
    ("ship_holds", "MAX", "held_at", "approve_comment_id"),
    ("ticket_retries", "MAX", "recorded_at", "comment_id"),
    ("followup_filings", "MAX", "created_at", "comment_id"),
    ("auto_extra_comments", "MAX", "created_at", "comment_id"),
    ("verdict_heads", "MAX", "posted_at", "comment_id"),
    ("handled_times", "MAX", "handled_at", "comment_id"),
    ("verdict_acceptances", "MAX", "accepted_at", "comment_id"),
    ("qa_runs", "MAX", "finished_at", "comment_id"),
    ("qa_waivers", "MAX", "waived_at", "comment_id"),
    ("qa_overrules", "MAX", "overruled_at", "comment_id"),
)


def collect_snapshot(
    db_path: Path,
    log_path: Path,
    *,
    now: float,
    machines_path: Path | None = None,
    refresh_seconds: int = REFRESH_DEFAULT,
    last_cycle_at: float | None = None,
    chart_path: Path | None = None,
    job_states: JobStateConfig | None = None,
    alive: Alive | None = pid_alive,
    poll_seconds: int = POLL_SECONDS,
    orch: OrchConfig | None = None,
    publish_seconds: float | None = None,
    uptime: component_health.Uptime | None = None,
    waiters: Mapping[str, Sequence[str] | None] | None = None,
    routing_path: Path = ROOT / ROUTING_PATH,
    inbox_waits: dict[tuple[str, str], tuple[str, str]] | None = None,
    project_registry: ProjectIdentityRegistry | None = None,
    cache: BuildCache | None = None,
    db_version: Callable[[], object] | None = None,
) -> dict:
    """Read everything once. `last_cycle_at` is when the poller's last cycle
    ended (the live push passes it); without it poll health is "unknown".
    `poll_seconds` is the poller's orch.yml poll_seconds (30 or 60): poll
    health's `cycle_seconds` and its ok and late thresholds follow it.
    `chart_path` is the statechart chart the Ticket screen draws (default
    model/chart.mmd); only its file name is copied out. `job_states` is
    orch.yml's job_states (the stale threshold); `alive` checks a recorded
    runner pid on this host (lib/job_state.py), never over SSH. `orch` is
    the loaded orch.yml, which says whether the Linear listener and the
    dashboard writer are expected to heartbeat (lib/health.py).
    `publish_seconds` is how often a pushing writer publishes the snapshot
    (None for a one-off snapshot): the page keeps the component states it
    observed until a newer snapshot is overdue (lib/dashboard_page.py).
    `uptime` is the boot and monotonic clock at `now`, so a heartbeat's age
    leaves out time the box was suspended (lib/health.py). `waiters` is
    each bot's waiter argv by bot name (`waiter_argv`), from which the Role
    routing panel shows what a new job runs; None looks at no waiter.
    `inbox_waits`, when given, is filled with each waiting ticket's stored
    (casefolded repo, ticket id) mapped to its raw wait key and its INBOX
    record. With a `cache`, RECORDS holds RecordTexts and the harness report
    and post-ship outcomes may be ROLLUP_SECONDS old."""
    from lib import fault_wake, self_deploy

    if (
        isinstance(refresh_seconds, bool)
        or not isinstance(refresh_seconds, int)
        or not REFRESH_MIN <= refresh_seconds <= REFRESH_MAX
    ):
        raise DashboardError("refresh_seconds must be 15 to 30")
    if last_cycle_at is not None and (
        isinstance(last_cycle_at, bool)
        or not isinstance(last_cycle_at, (int, float))
        or not math.isfinite(last_cycle_at)
    ):
        raise DashboardError("last_cycle_at must be a Unix time")
    if (
        isinstance(poll_seconds, bool)
        or not isinstance(poll_seconds, int)
        or poll_seconds not in POLL_SECONDS_ALLOWED
    ):
        raise DashboardError("poll_seconds must be 30 or 60")
    chart = load_chart(chart_path)
    machines = (
        component_health.load_machines(machines_path) if machines_path is not None else None
    )
    machines_state, machine_items, host = _machines_yaml(machines_path)
    connection = open_readonly(db_path)
    try:
        version_before = db_version() if (cache is not None and db_version is not None) else None
        connection.execute("BEGIN")
        tables = _tables(connection)
        version_after = db_version() if version_before is not None else None
        pinned_version = version_before if (version_before is not None and version_before == version_after) else None
        db = _read_db(
            connection,
            now,
            chart,
            job_states if job_states is not None else JobStateConfig(),
            alive,
            host,
            tables=tables,
            cache=cache,
            db_version=pinned_version,
        )
        telemetry = read_telemetry(connection, now)  # issue #93
        rules = read_project_rules(connection)  # issue #152
        holds = read_project_holds(connection)
        repo_routing = read_project_routing(connection)
        saved_mix = routing_settings.live_override(connection)
        usage = read_usage(connection, now, machines)  # issue #151
        accounts = read_accounts(connection, now, machines)
        live = live_settings.peek(connection)
        routing_editor = routing_settings.editor(connection, routing_path, now=now)
        venue_editor = venue_routing.editor_snapshot(connection)
        pause = intake_pause.read(connection)
        mix = routing_settings.mix(connection)
        version = "defaults" if mix["version"] is None else mix["version"]

        def harness_windows() -> tuple[float, list[list[harness_report.Row]]]:
            since = now - HARNESS_REPORT_WINDOW
            return since, harness_report.windowed(
                connection,
                [
                    harness_report.Window(since=since),
                    harness_report.Window(since=mix["saved_at"], mix=version),
                ],
            )

        week_since, (week, current) = (
            harness_windows()
            if cache is None
            else cache.rollup("harness report", (version, mix["saved_at"]), now, harness_windows)
        )
        total_slots = sum(
            max(0, _slot_max(item) or 0) for item in machine_items if item.get("enabled", True) is True
        )
        measures = report_measures.measures(
            connection,
            now,
            total_slots=total_slots or None,
            reuse=None if cache is None else lambda ships, compute: cache.rollup("outcomes", ships, now, compute),
        )
        open_faults = fault_wake.read_open_faults(connection, lambda: self_deploy.own_repo(ROOT))
        def read_knowledge() -> dict[tuple[str, str], dict[str, object]]:
            return dashboard_knowledge.ticket_knowledge(
                connection,
                set(db["ticket_records"]),
                db["tables"],
                orch,
                registry=project_registry,
                actions=ACTIONS,
                now=now,
            )

        if cache is not None and pinned_version is not None:
            resolved_reg = dashboard_knowledge._project_registry(orch, project_registry)
            reg_key = None if resolved_reg is None else resolved_reg.projects
            knowledge_key = (pinned_version, frozenset(db["ticket_records"]), reg_key)
            knowledge = cache.rollup("ticket knowledge", knowledge_key, now, read_knowledge)
        else:
            knowledge = read_knowledge()
        connection.execute("COMMIT")
    except sqlite3.Error as exc:
        raise DashboardError(f"cannot read database: {exc}") from exc
    finally:
        connection.close()

    if inbox_waits is not None:
        inbox_waits.update({key: (wait, db["record_keys"][key]) for key, (wait, _) in db["waiting_keys"].items()})
    log_present = log_path.is_file()
    log_mtime = log_path.stat().st_mtime if log_present else None
    tail = (
        [_clean(line) for line in redact_key_blocks(read_log_tail(log_path))]
        if log_present
        else []
    )
    activity = [
        value
        for value in (log_mtime, db["newest_error_at"], db["newest_deferral_at"])
        if value is not None
    ]
    # One slot count per device (#90): a running harness job with no
    # placement runs on the orch host, so it counts in that host's held slots,
    # and slots.box.running is every running job on the host, placed or not.
    held = {**db["held"], host: db["held"].get(host, 0) + db["unplaced_running"]}
    attach_telemetry([*db["running"], *db["queued"]], telemetry, now)
    report = component_health.load_report(
        db_path,
        now,
        queued=db["local_queued"],
        machines=machines,
        orch=orch,
        uptime=uptime,
    )
    probes = {
        c.device: c
        for c in report.components
        if c.component == component_health.DEVICE_PROBE and c.configured
    }
    devices, box_max = _machines(machine_items, host, held, probes, now)
    box_running = db["unplaced_running"] + db["running_on"].get(host, 0)
    local_queued_rows = db["local_queued_rows"]
    for item in db["queued"]:
        if id(item) not in local_queued_rows:
            continue
        flag = report.no_waiter_for(item["recipient"])
        if flag is not None:
            item["no_waiter"] = flag.harness
            item["no_waiter_link"] = f"health.html#{flag.anchor}"
    records = {
        db["record_keys"][key]: {
            **record,
            "jobs": [
                {name: value for name, value in item.items() if name not in ("flow", "record")}
                for item in db["ticket_jobs"].get(key, [])
            ],
            "knowledge": knowledge.get(key, dashboard_knowledge.EMPTY),
        }
        for key, record in db["ticket_records"].items()
    }

    snapshot = {
        "schema": SCHEMA,
        "generated_at": datetime.fromtimestamp(now, tz=timezone.utc).strftime(
            "%Y-%m-%dT%H:%M:%SZ"
        ),
        "generated_at_epoch": now,
        "refresh_seconds": refresh_seconds,
        "queue": db["queue"],
        "running": db["running"],
        "queued": db["queued"],
        "slots": {
            "machines_yml": machines_state,
            "box": {"name": _clean(host, DEVICE_NAME_LIMIT), "running": box_running, "slot_max": box_max},
            "devices": devices,
            "held": {_clean(name, DEVICE_NAME_LIMIT): count for name, count in held.items() if count},
        },
        "settings": _settings(db_path.parent / SETTINGS_AUDIT, live),
        "stuck": {
            "tickets": db["stuck_tickets"],
            "overdue_jobs": db["overdue_jobs"],
        },
        "paused": db["paused"],
        "tickets": db["tickets"],
        "poller": {
            "log": {
                "present": log_present,
                "age_seconds": _age(now, log_mtime),
                "tail": tail,
            },
            "last_activity_age_seconds": _age(now, max(activity)) if activity else None,
            "errors": db["errors"],
            "deferrals": db["deferrals"],
            # Only when a Linear webhook listener or webhook-mode poller has
            # run on this database.
            **(
                {"linear_webhook": db["linear_webhook"]}
                if db["linear_webhook"] is not None
                else {}
            ),
            "health": _poll_health(
                _age(now, last_cycle_at),
                _age(now, max(activity)) if activity else None,
                poll_seconds,
            ),
            "linear_budget": db["linear_budget"],
            "verdicts": db["verdicts"],
        },
        "handoff_savings": db["handoff_savings"],
        "relay": db["relay"],
        "ci_runs": db["ci_runs"],
        "ci_pool": db["ci_pool"],
        "ci_attention": db["ci_attention"],
        "qa": {**db["qa"], "cap": orch.qa.max_cloud_lanes if orch is not None else None},
        "cloud_dev": db["cloud_dev"],
        "attention": {
            **_attention(
                db["stuck_tickets"], db["overdue_jobs"], db["paused"], db["attention_flags"],
                report, db["tickets"],
            ),
            "driver": {
                "count": len(db["attention_flags"]),
                "more": max(0, len(db["attention_flags"]) - DRIVER_INBOX_LIMIT),
            },
        },
        "driver_inbox": db["driver_inbox"],
        "health": {**_with_heal(_without_checkout_paths(component_health.report_json(report, now)),
                                db_path, now),
                   "publish_seconds": publish_seconds},
        # The backlog feeder at its last poll (issue #85); None when none has run.
        "feeder": db["feeder"],
        "tree": db["tree"],
        "statechart": chart,
        "telemetry": telemetry["rollup"],
        "projects": _projects(orch, rules, holds, now),
        "rules": rules_and_limits(chart),
        "usage": usage,
        "accounts": accounts,
        "routing": role_matrix(routing_path, waiters=waiters, repos=repo_routing,
                               apply_pools=saved_mix.apply_pools if saved_mix is not None else None),
        "routing_editor": routing_editor,
        "venue_editor": venue_editor,
        "intake": {
            "paused": pause is not None,
            "since": None if pause is None else pause.since,
            "by": None if pause is None else pause.actor,
        },
        "mix": mix,
        "harness_report": {
            "last_7_days": {
                "since": week_since,
                "rows": [harness_report.as_json(row) for row in week],
            },
            "since_mix": {
                "version": mix["version"],
                "since": mix["saved_at"],
                "rows": [harness_report.as_json(row) for row in current],
            },
        },
        "measures": measures,
        RECORDS: records,
        INBOX: inbox_packets(db["tickets"], db["inbox_history"], db["inbox_substance"], db["inbox_briefs"]),
    }
    snapshot["ci_lane"] = ci_lane(snapshot)
    if cache is not None:
        del snapshot[RECORDS]
    snapshot = cast(dict, _scrub(snapshot))
    if cache is not None:
        snapshot[RECORDS] = cache.record_texts(records)
    snapshot["machine_faults"] = []
    for fault in machine.needs_model(snapshot).faults:
        row = {"kind": fault.kind, "device": fault.device, "title": fault.title}
        handed_at = open_faults.get((fault.kind, fault.device))
        if handed_at is not None:
            row["handed_at"] = handed_at
        snapshot["machine_faults"].append(row)
    return snapshot



def waiter_argv() -> dict[str, tuple[str, ...] | None]:
    found: dict[str, tuple[str, ...] | None] = {}
    for bot in (*OWNING_BOTS, ORCHESTRATOR_BOT):
        try:
            found[bot] = load_harness_command(default_harness_config(bot), bot).command
        except WaiterError:
            found[bot] = None
    return found


def _with_heal(health: dict, db_path: Path, now: float) -> dict:
    try:
        rows, error = heal.read_decisions(db_path), None
    except (sqlite3.Error, OSError) as exc:
        rows, error = {}, type(exc).__name__
    for component in health["components"]:
        key = (component["component"], component["device"], component["bot"])
        component["heal"] = heal.published(component, rows.get(key), error, now)
    return health


def _without_checkout_paths(health: dict) -> dict:
    return {**health, "devices": [{key: value for key, value in device.items() if key != "checkout"}
                                  for device in health["devices"]]}


def _ship_rule(labels: list[str]) -> str:
    parts = [label.removeprefix("ship = ").partition(", ") for label in labels]
    text = "{}, {}, or {}".format(*(way for way, _, _ in parts))
    conditions = {condition for _, _, condition in parts}
    shared = conditions.pop() if len(conditions) == 1 else ""
    return f"{text}, when {shared}" if shared else text


_CHART_RULES = (
    ("stuck", (("building", "stuck"),), lambda labels: labels[0]),
    ("plan-check", (("plan-check", "planning"), ("plan-check", "stuck")),
     lambda labels: f"sends work back when {labels[0]}; {labels[1]} → stuck"),
    ("rounds", (("review", "fixing"), ("review", "capped"), ("capped", "fixing")),
     lambda labels: f"{labels[0]} → fixing; {labels[1]} → capped ({labels[2]})"),
    ("ship", (("ship", "merged"), ("ship", "handed-off"), ("ship", "waiting-external")),
     _ship_rule),
    ("approver", (("waiting-external", "stuck"),),
     lambda labels: f"{labels[0]} from an external approver → stuck"),
)


def rules_and_limits(chart: dict | None) -> list[dict]:
    rows = []
    edges = (
        {} if chart is None
        else {(edge["from"], edge["to"]): edge["label"] for edge in chart["edges"]}
    )
    for key, wanted, join in _CHART_RULES:
        labels = [edges.get(pair) for pair in wanted]
        if chart is None:
            text = "chart unavailable"
        elif None in labels:
            text = "not in the chart"
        else:
            text = join(labels)
        rows.append({"key": key, "text": text})
    return rows


def _ci_waits(connection: sqlite3.Connection, now: float) -> dict[tuple[str, str], dict]:
    found = {}
    columns = {str(row["name"]) for row in connection.execute("PRAGMA table_info(ci_waits)")}
    next_round = "next_round" if "next_round" in columns else "NULL"
    for row in connection.execute(
        f"SELECT repo, ticket_id, head, reason, checks, since, {next_round} AS next_round FROM ci_waits"
    ):
        try:
            names = json.loads(row["checks"])
        except ValueError:
            names = []
        reason, head = _enum(row["reason"], CI_WAIT_REASONS), str(row["head"])
        found[(str(row["repo"]).casefold(), str(row["ticket_id"]))] = {
            "reason": reason,
            "checks": [_clean(name, 80) for name in names] if isinstance(names, list) else [],
            "waiting_seconds": _age(now, row["since"]),
            "head_short": head[:7] if _CI_HEAD.fullmatch(head) else None,
            **({"round": int(row["next_round"])} if row["next_round"] is not None else {}),
            **({"cause": CI_WAIT_CAUSE[reason]} if reason in CI_WAIT_CAUSE else {}),
        }
    return found


def _ci_attention(connection: sqlite3.Connection, tables: set[str]) -> dict[str, int]:
    open_ticket = (
        """
        NOT EXISTS (
            SELECT 1 FROM ticket_state AS state
            WHERE state.repo = row.repo AND state.ticket_id = row.ticket_id
              AND COALESCE(state.workflow_state, '') IN ('merged', 'done')
        )
        """
        if "ticket_state" in tables
        else "1"
    )
    held = [
        f"SELECT repo, ticket_id FROM {table} AS row WHERE {column} = ? AND {open_ticket}"
        for table, column in (("ci_waits", "reason"), ("ci_stale", "state"))
        if table in tables
    ]
    base_red = (
        connection.execute(
            f"SELECT COUNT(*) FROM ({' UNION '.join(held)})", (CI_BASE_RED,) * len(held)
        ).fetchone()[0]
        if held
        else 0
    )
    stale = (
        connection.execute(
            f"SELECT COUNT(*) FROM needs_attention AS row WHERE reason = ? AND {open_ticket}",
            (CI_STALE_REASON,),
        ).fetchone()[0]
        if "needs_attention" in tables
        else 0
    )
    return {"base_red": int(base_red), "stale": int(stale)}


def _no_ci_bases(connection: sqlite3.Connection, tables: set[str]) -> dict[tuple[str, str], dict]:
    epoch.register(connection)
    bases = {
        (str(row["repo"]).casefold(), str(row["ticket_id"])): {"base": _clean(row["base"], 80)}
        for row in connection.execute("SELECT repo, ticket_id, base FROM no_ci_bases")
    }
    if "job_events" in tables:
        for row in connection.execute(
            f"""
            SELECT event.repo, event.ticket_id, event.detail FROM job_events AS event
            JOIN no_ci_bases AS base ON base.repo = event.repo AND base.ticket_id = event.ticket_id
            WHERE event.event = ? ORDER BY {epoch.sql('event.recorded_at')}, event.id
            """,
            (LOCAL_GATE_PASSED,),
        ):
            key = (str(row["repo"]).casefold(), str(row["ticket_id"]))
            if key in bases and (head := passed_head(row["detail"])) is not None:
                bases[key]["gate_head"] = head[:12]
    return bases


CI_JOB_STATUSES = ("queued", "in_progress", "completed")
CI_CONCLUSIONS = (
    "success", "failure", "neutral", "cancelled", "skipped", "timed_out", "action_required",
    "startup_failure", "stale",
)
CI_RUNNER_KINDS = ("self-hosted", "github-hosted", "none")
CI_RUNNER_STATUSES = ("online", "offline")
CI_POOL_STALE_SECONDS = 300
CI_FAILURE_WINDOW = 86400
HARNESS_REPORT_WINDOW = 7 * 86400
RECENT_CI_FAILURES = 10
CI_TESTS_SHOWN = 5
_CI_ID = re.compile(r"[0-9]{1,20}")
_CI_HEAD = re.compile(r"[0-9a-f]{7,64}")
_CI_JOB_LOG = re.compile(r"https://github\.com/[^/\s]+/[^/\s]+/actions/runs/([0-9]{1,20})/job/([0-9]{1,20})")


def _ci_run_status(jobs: list[dict]) -> str:
    statuses = {job["status"] for job in jobs}
    if statuses == {"completed"}:
        return "failed" if any(job["conclusion"] in CHECK_FAILED for job in jobs) else "passed"
    if "in_progress" in statuses or "completed" in statuses:
        return "in_progress"
    return "queued"


def _ci_log_ids(row: sqlite3.Row) -> dict:
    run_id, job_id = (str(row[name] or "") for name in ("run_id", "job_id"))
    if not (_CI_ID.fullmatch(run_id) and _CI_ID.fullmatch(job_id)):
        found = _CI_JOB_LOG.fullmatch(str(row["log_url"] or ""))
        run_id, job_id = found.groups() if found else (None, None)
    return {"run_id": run_id, "job_id": job_id}


def _ci_tests(text: object) -> tuple[list[str], int]:
    try:
        names = json.loads(str(text)) if text is not None else []
    except ValueError:
        names = []
    names = [_clean(name, 200) for name in names if isinstance(name, str)] if isinstance(names, list) else []
    return names[:CI_TESTS_SHOWN], max(0, len(names) - CI_TESTS_SHOWN)


def _ci_labels(text: object) -> list[str]:
    try:
        labels = json.loads(str(text))
    except ValueError:
        labels = []
    return [_clean(label, 64) for label in labels if isinstance(label, str)] if isinstance(labels, list) else []


def _ci_pool_reads(connection: sqlite3.Connection, now: float) -> list[dict]:
    return [
        {
            "repo": _clean(row["repo"], REPO_LIMIT),
            "read_at": epoch.read(row["read_at"]),
            "age_seconds": _age(now, row["read_at"]),
            "ok": bool(row["ok"]),
            "error": None if row["error"] is None else _clean(row["error"]),
        }
        for row in connection.execute("SELECT * FROM ci_pool_reads ORDER BY repo")
    ]


def _ci_pool(connection: sqlite3.Connection, now: float, tables: set[str]) -> dict:
    reads = _ci_pool_reads(connection, now) if "ci_pool_reads" in tables else []
    rows = (
        connection.execute("SELECT * FROM ci_runners ORDER BY repo, name").fetchall()
        if "ci_runners" in tables else []
    )
    if not rows:
        return {"state": "unread", "age_seconds": None, "reads": reads, "runners": []}
    age = _age(now, min(epoch.read(row["seen_at"]) for row in rows))
    return {
        "state": "live" if age is not None and age <= CI_POOL_STALE_SECONDS else "stale",
        "age_seconds": age,
        "reads": reads,
        "runners": [
            {
                "repo": _clean(row["repo"], REPO_LIMIT),
                "name": _clean(row["name"], 64),
                "os": _clean(row["os"], 32),
                "status": _enum(row["status"], CI_RUNNER_STATUSES),
                "busy": bool(row["busy"]),
                "labels": _ci_labels(row["labels"]),
            }
            for row in rows
        ],
    }


def _ci_runs(
    connection: sqlite3.Connection,
    now: float,
    sources: dict[tuple[str, str], tuple[str | None, str | None]],
    trackers: dict[tuple[str, str], str | None],
) -> dict:
    epoch.register(connection)
    grouped: dict[tuple[str, str, str], list[dict]] = {}
    refs: dict[tuple[str, str, str], dict] = {}
    failures = []
    for row in connection.execute(
        f"SELECT * FROM ci_jobs ORDER BY {epoch.sql('COALESCE(created_at, seen_at)')}, check_name"
    ):
        key = (str(row["repo"]).casefold(), str(row["ticket_id"]))
        head = str(row["head"])
        ref = _ticket_ref(sources, row["repo"], row["ticket_id"])
        pr = str(row["pr"] or "")
        if _CI_ID.fullmatch(pr):
            ref["pr"] = pr
        ref.setdefault("pr", None)
        ref.setdefault("source", None)
        ref["tracker"] = trackers.get(key)
        ref["head_short"] = head[:7] if _CI_HEAD.fullmatch(head) else None
        status = _enum(row["status"], CI_JOB_STATUSES)
        conclusion = _enum(row["conclusion"], CI_CONCLUSIONS) if row["conclusion"] is not None else None
        created, started, completed = (
            epoch.cell(row[name]) for name in ("created_at", "started_at", "completed_at")
        )
        queue_end = started if started is not None else (None if status == "completed" else now)
        job = {
            "name": _clean(row["check_name"], 120),
            "status": status,
            "conclusion": conclusion,
            **_ci_log_ids(row),
            "runner_kind": _enum(row["runner_kind"], CI_RUNNER_KINDS) if row["runner_kind"] is not None else None,
            "runner_name": _clean(row["runner_name"], 64) if row["runner_name"] is not None else None,
            "created_at": created,
            "started_at": started,
            "completed_at": completed,
            "elapsed_seconds": (
                _age(completed if completed is not None and status == "completed" else now, started)
                if started is not None else None
            ),
            "queue_seconds": _age(queue_end, created) if created is not None and queue_end is not None else None,
        }
        grouped.setdefault((*key, head), []).append(job)
        refs.setdefault((*key, head), ref)
        if (
            status == "completed" and conclusion in CHECK_FAILED
            and completed is not None and completed >= now - CI_FAILURE_WINDOW
        ):
            tests, more = _ci_tests(row["failing_tests"])
            failures.append({
                **ref,
                "name": job["name"],
                "conclusion": conclusion,
                "run_id": job["run_id"],
                "job_id": job["job_id"],
                "tests": tests,
                "more_tests": more,
                "at": completed,
                "run": (*key, head),
            })
    runs = []
    for run_key, jobs in grouped.items():
        status = _ci_run_status(jobs)
        if status not in ("queued", "in_progress"):
            continue
        began = min((job["created_at"] for job in jobs if job["created_at"] is not None), default=None)
        runs.append({**refs[run_key], "status": status, "age_seconds": _age(now, began), "jobs": jobs})
    runs.sort(key=lambda run: (run["age_seconds"] is None, run["age_seconds"] or 0))
    failures.sort(key=lambda item: -item["at"])
    return {
        "runs": runs,
        "failures": [
            {**{k: v for k, v in item.items() if k not in ("at", "run")}, "age_seconds": _age(now, item["at"]),
             "run_checks": [{"status": job["status"], "conclusion": job["conclusion"]} for job in grouped[item["run"]]]}
            for item in failures[:RECENT_CI_FAILURES]
        ],
    }


QA_RUN_STATES = ("queued", "running", "reported", "cancelled", "stale")
QA_SCOPES = ("full", "targeted", "smoke")
QA_ARMS = ("primary", "shootout")
QA_RESULTS = ("PASS", "PARTIAL", "FAIL", "BLOCKED")
QA_LANE_WINDOW = 86400
RECENT_QA_LANES = 20


def _id_parts(identifier: str) -> list[str] | None:
    if re.fullmatch(r"[0-9a-f]{32}", identifier):
        return [identifier[:16], identifier[16:]]
    return None


def _json(text: object) -> object:
    try:
        return json.loads(str(text)) if text is not None else None
    except ValueError:
        return None


def _list(value: object) -> list:
    return value if isinstance(value, list) else []


def _qa_scenarios(lanes: list[sqlite3.Row]) -> tuple[int, int]:
    newest: dict[int, sqlite3.Row] = {}
    for lane in sorted(lanes, key=lambda row: (row["slice"], row["attempt"])):
        newest[lane["slice"]] = lane
    passed = total = 0
    for lane in newest.values():
        asked = [item for item in _list(_json(lane["scenarios"])) if isinstance(item, str)]
        result = _json(lane["result"]) if lane["state"] == "reported" else None
        verified = {
            qa_id(item["id"]) for item in _list(result.get("scenarios") if isinstance(result, dict) else None)
            if isinstance(item, dict) and isinstance(item.get("id"), str) and item.get("result") == "verified"
        }
        total += len(asked)
        passed += sum(item in verified for item in asked)
    return passed, total


def _qa_lane_scenarios(connection: sqlite3.Connection, table: str = "") -> str:
    columns = {str(row["name"]) for row in connection.execute("PRAGMA table_info(qa_lanes)")}
    return f"{table}scenarios" if "scenarios" in columns else "NULL AS scenarios"


def _qa_scenario_id(value: str) -> str:
    return _clean(value if value.startswith("qa-") else qa_id(value), 64)


def _qa_asked(raw: object) -> list[str]:
    return [_qa_scenario_id(item) for item in _list(_json(raw)) if isinstance(item, str) and item.strip()]


def _qa_scenario_results(lanes: list[sqlite3.Row]) -> list[dict[str, str]]:
    newest: dict[int, sqlite3.Row] = {}
    for lane in sorted(
        (lane for lane in lanes if lane["kind"] == "head"),
        key=lambda row: (row["slice"], row["attempt"]),
    ):
        newest[lane["slice"]] = lane
    entries: list[dict[str, str]] = []
    seen: set[str] = set()
    for lane in newest.values():
        if lane["state"] != "reported":
            continue
        result = _json(lane["result"])
        if not isinstance(result, dict):
            continue
        reported: dict[str, str] = {}
        for item in _list(result.get("scenarios")):
            if not isinstance(item, dict):
                continue
            raw_id = item.get("id")
            outcome = item.get("result")
            if not isinstance(raw_id, str) or not raw_id.strip() or outcome not in SCENARIO_RESULTS:
                continue
            reported.setdefault(_qa_scenario_id(raw_id), outcome)
        for sid in (*_qa_asked(lane["scenarios"]), *reported):
            if sid in reported and sid not in seen:
                seen.add(sid)
                entries.append({"id": sid, "result": reported[sid]})
    return entries


QA_EVIDENCE_LABELS = {"present": None, "none": "no evidence", "pruned": "evidence pruned"}


QA_RECORD_RUNS = 20
QA_PARKING_CANCELS = ("job-failed", "job-cancelled")
QA_RECORD_COLUMNS = {"evidence_dir", "bucket_deleted_at"}
QA_RUN_MEDIA_LIMIT = 12


def _copy_qa_media(items: list[dict[str, object]]) -> list[dict[str, object]]:
    return [{**item, "path_parts": list(item["path_parts"])} for item in items]


def _copy_qa_view(view: dict) -> dict:
    return {
        **view,
        "run": None if view["run"] is None else list(view["run"]),
        "scenarios": [dict(item) for item in view["scenarios"]],
        "lane_nos": list(view["lane_nos"]),
        "media": _copy_qa_media(view["media"]),
    }


def _qa_visual_media(
    evidence_dir: object, run_id: str, *, limit: int = 24
) -> list[dict[str, object]]:
    if not evidence_dir or limit <= 0:
        return []
    media_out: list[dict[str, object]] = []
    try:
        raw_media = qa_evidence.visual_media(Path(str(evidence_dir)), run_id, limit=limit)
    except OSError:
        return []
    for entry in raw_media:
        url = str(entry.get("url") or "")
        lane = entry.get("lane")
        marker = f"/lane-{lane}/"
        if isinstance(lane, bool) or not isinstance(lane, int) or lane < 1 or marker not in url:
            continue
        encoded_rel = url.split(marker, 1)[1]
        path_parts = _chunk_qa_path(encoded_rel)
        if path_parts is None:
            continue
        media_out.append({
            "kind": "video" if entry.get("kind") == "video" else "image",
            "lane": lane,
            "path_parts": path_parts,
            "scenario": _clean(entry["scenario"], 64) if entry.get("scenario") else None,
            "result": _clean(entry["result"], 32) if entry.get("result") else None,
        })
    return media_out


class QaJob(NamedTuple):
    round: int
    run: dict


class QaRuns(NamedTuple):
    current: dict[tuple[str, str], list[dict]]
    history: dict[tuple[str, str], list[dict]]
    jobs: dict[str, QaJob]


def _qa_runs(
    connection: sqlite3.Connection,
    now: float,
    tables: set[str],
    tracked: dict[tuple[str, str], TicketInfo],
    qa_job_rows: dict[str, sqlite3.Row],
) -> QaRuns:
    newest: dict[tuple[str, str], object] = {}
    heads: dict[tuple[str, str], list[sqlite3.Row]] = {}
    history: dict[tuple[str, str], list[sqlite3.Row]] = {}
    if "qa_runs" in tables:
        columns = {str(row["name"]) for row in connection.execute("PRAGMA table_info(qa_runs)")}
        record_runs = QA_RECORD_RUNS if "qa_lanes" in tables and QA_RECORD_COLUMNS <= columns else 0
        for row in connection.execute(
            f"SELECT q.rowid AS rowid, q.*, {_job_pr(tables)} AS job_pr FROM qa_runs q ORDER BY q.rowid DESC"
        ):
            key = (str(row["repo"]).casefold(), str(row["ticket_id"]))
            if key not in tracked:
                continue
            is_newest = newest.setdefault(key, row["head"]) == row["head"]
            parks = row["state"] == "cancelled" and row["reason"] in QA_PARKING_CANCELS
            if row["scope"] == "none" or (row["state"] in ("cancelled", "stale") and not parks):
                continue
            if is_newest and not parks:
                heads.setdefault(key, []).append(row)
            if len(history.setdefault(key, [])) < record_runs:
                history[key].append(row)
    rows = {row["rowid"]: row for runs in (*heads.values(), *history.values()) for row in runs}
    run_ids = sorted(
        {
            *(str(row["run_id"]) for row in rows.values()),
            *(str(row["run_id"]) for row in qa_job_rows.values() if row["state"] == "reported"),
        }
    )
    lanes: dict[str, list[sqlite3.Row]] = {}
    if "qa_lanes" in tables and run_ids:
        for lane in connection.execute(
            f"SELECT run_id, slice, kind, attempt, {_qa_lane_scenarios(connection)}, state, result FROM qa_lanes "
            "WHERE kind != 'base-check' AND run_id IN (SELECT value FROM json_each(?))",
            (json.dumps(run_ids),),
        ):
            lanes.setdefault(lane["run_id"], []).append(lane)
    lane_nos: dict[str, list[int]] = {}
    if "qa_lanes" in tables and run_ids:
        for run_id, lane_no in connection.execute(
            "SELECT DISTINCT run_id, lane_no FROM qa_lanes WHERE run_id IN (SELECT value FROM json_each(?)) "
            "ORDER BY lane_no",
            (json.dumps(run_ids),),
        ):
            lane_nos.setdefault(str(run_id), []).append(int(lane_no))
    media_cache: dict[tuple[str, str], list[dict[str, object]]] = {}
    views = {
        rowid: _qa_run_view(row, lanes.get(str(row["run_id"]), []), lane_nos.get(str(row["run_id"]), []), now,
                            media_cache)
        for rowid, row in rows.items()
    }
    qa_jobs = {
        job_id: QaJob(
            int(row["round"]),
            _qa_run_facts(row, lanes.get(str(row["run_id"]), []), media_cache),
        )
        for job_id, row in qa_job_rows.items()
    }
    return QaRuns(
        current={
            key: [
                _copy_qa_view(views[row["rowid"]])
                for row in sorted(heads[key], key=lambda row: (row["arm"] != "primary", row["rowid"]))
            ]
            for key in sorted(heads)
        },
        history={key: [_copy_qa_view(views[row["rowid"]]) for row in runs] for key, runs in history.items()},
        jobs=qa_jobs,
    )


def _qa_run_view(
    row: sqlite3.Row,
    lanes: list[sqlite3.Row],
    lane_nos: list[int],
    now: float,
    media_cache: dict[tuple[str, str], list[dict[str, object]]],
) -> dict:
    facts = _qa_run_facts(row, lanes, media_cache)
    state = facts["state"]
    passed, total = (
        _qa_scenarios([lane for lane in lanes if lane["kind"] == "head"]) if state == "reported" else (None, None)
    )
    reported = state == "reported" and row["finished_at"] is not None
    return {
        **facts,
        "repo": _clean(row["repo"], REPO_LIMIT),
        "ticket_id": _clean(row["ticket_id"], 64),
        "arm": _enum(row["arm"], QA_ARMS),
        "scope": _enum(row["scope"], QA_SCOPES),
        "lanes": len({lane["slice"] for lane in lanes}),
        "lane_nos": lane_nos,
        "passed": passed,
        "total": total,
        "elapsed_seconds": _age(epoch.read(row["finished_at"]) if reported else now, row["started_at"]),
    }


def _fnv32(text: str, seed: int, prime: int) -> str:
    value = seed & 0xFFFFFFFF
    encoded = text.encode("utf-16-le")
    for index in range(0, len(encoded), 2):
        value ^= encoded[index] | (encoded[index + 1] << 8)
        value = (value * prime) & 0xFFFFFFFF
    return f"{value:08x}"


def _qa_history_rev(runs: list[dict]) -> str | None:
    if not runs:
        return None
    payload = json.dumps(
        [
            [
                run.get("run"),
                run.get("runner"),
                run.get("arm"),
                run.get("state"),
                run.get("scope"),
                run.get("result"),
                run.get("lanes"),
                run.get("lane_nos"),
                run.get("passed"),
                run.get("total"),
                run.get("evidence"),
                run.get("evidence_label"),
                run.get("comment"),
                run.get("pr"),
                run.get("elapsed_seconds") if run.get("state") == "reported" else None,
                [
                    [item.get("id"), item.get("result")]
                    for item in _list(run.get("scenarios"))
                    if isinstance(item, dict)
                ],
                [
                    [
                        item.get("kind"),
                        item.get("lane"),
                        item.get("path_parts"),
                        item.get("scenario"),
                        item.get("result"),
                    ]
                    for item in _list(run.get("media"))
                    if isinstance(item, dict)
                ],
            ]
            for run in runs
        ],
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return _fnv32(payload, 0x811C9DC5, 0x01000193) + _fnv32(payload, 0x9E3779B1, 0x85EBCA6B)


def _job_pr(tables: set[str]) -> str:
    if "jobs" not in tables:
        return "NULL"
    return "(SELECT json_extract(j.detail, '$.pr_number') FROM jobs j WHERE j.id = q.job_id AND json_valid(j.detail))"


def _qa_evidence_status(evidence_dir: str | None, bucket_deleted_at: object, state: str = "reported") -> str:
    if bucket_deleted_at is None:
        return evidence_status(evidence_dir, state)
    if not isinstance(evidence_dir, str):
        return "pruned"
    try:
        run_fd = open_evidence_root(Path(evidence_dir))
    except (OSError, ValueError):
        return "pruned"
    try:
        return "present" if local_evidence(run_fd) == "files" else "pruned"
    finally:
        os.close(run_fd)


def _qa_run_facts(
    row: sqlite3.Row,
    lanes: list[sqlite3.Row],
    media_cache: dict[tuple[str, str], list[dict[str, object]]],
) -> dict:
    columns = row.keys()
    pr = str(row["job_pr"])
    state = _enum(row["state"], QA_RUN_STATES)
    run_id = str(row["run_id"])
    run_parts = _id_parts(run_id)
    evidence_dir = row["evidence_dir"] if "evidence_dir" in columns else None
    bucket_deleted_at = row["bucket_deleted_at"] if "bucket_deleted_at" in columns else None
    evidence = _qa_evidence_status(evidence_dir, bucket_deleted_at, state)
    if evidence == "present" and run_parts is not None and evidence_dir:
        cache_key = (run_id, str(evidence_dir))
        if cache_key not in media_cache:
            media_cache[cache_key] = _qa_visual_media(evidence_dir, run_id, limit=QA_RUN_MEDIA_LIMIT)
        media = _copy_qa_media(media_cache[cache_key])
    else:
        media = []
    return {
        "runner": _enum(row["runner"], QA_RUNNERS),
        "state": state,
        "result": _enum(row["result"], QA_RESULTS) if row["result"] is not None else None,
        "run": None if run_parts is None else list(run_parts),
        "evidence": evidence,
        "evidence_label": QA_EVIDENCE_LABELS[evidence],
        "comment": max_actions.public_comment_id(row["comment_id"]),
        "pr": pr if re.fullmatch(r"[0-9]{1,16}", pr) else None,
        "scenarios": _qa_scenario_results(lanes) if state == "reported" else [],
        "media": media,
    }


def _qa_host(host: str) -> bool:
    labels = host.removesuffix(".").split(".")
    if re.fullmatch(r"[0-9]+|0[xX][0-9A-Fa-f]*", labels[-1]):
        try:
            ipaddress.IPv4Address(".".join(labels))
        except ValueError:
            return False
        return True
    return all(re.fullmatch(r"[A-Za-z0-9_-]+", label) for label in labels)


def _qa_agent_url(value: object) -> QaAgentUrl | None:
    if not isinstance(value, str) or len(value) > 512 or not value.startswith("https://"):
        return None
    if not re.fullmatch(r"[A-Za-z0-9._~:/?#&=+-]+", value):
        return None
    parts = urlsplit(value)
    try:
        _ = parts.port
    except ValueError:
        return None
    if not parts.hostname or not _qa_host(parts.hostname) or parts.username is not None or parts.password is not None:
        return None
    text = re.sub(r"[/?&#]", " ", value.removeprefix("https://"))
    if _apply_rules(text, _NON_OPAQUE_RULES)[2]:
        return None
    return QaAgentUrl(value)


def _qa_lanes(connection: sqlite3.Connection, tables: set[str], now: float) -> list[dict]:
    if "qa_lanes" not in tables:
        return []
    epoch.register(connection)
    telemetry = (
        {str(row["name"]) for row in connection.execute("PRAGMA table_info(job_telemetry)")}
        if "job_telemetry" in tables else set()
    )
    stream = (
        "EXISTS (SELECT 1 FROM job_telemetry AS t WHERE t.job_id = l.lane_id "
        "AND typeof(t.replay_dir) = 'text' AND t.replay_dir <> '')"
        if {"job_id", "replay_dir"} <= telemetry else "0"
    )
    runs = "qa_runs" in tables
    scenarios = _qa_lane_scenarios(connection, "l.")
    select = (
        f"SELECT {'r.repo, r.ticket_id' if runs else 'NULL AS repo, NULL AS ticket_id'}, l.run_id, l.lane_id, "
        f"l.lane_no, l.runner, l.state, l.agent_url, l.started_at, l.finished_at, {scenarios}, "
        f"{stream} AS has_stream FROM qa_lanes AS l "
        + ("LEFT JOIN qa_runs AS r ON r.run_id = l.run_id " if runs else "")
    )
    rows = [
        *connection.execute(
            select + f"WHERE l.state IN ('launching', 'running') ORDER BY {epoch.sql('l.started_at')} DESC, l.rowid"
        ),
        *connection.execute(
            select + f"WHERE l.state NOT IN ('launching', 'running') AND {epoch.sql('l.finished_at')} >= ? "
            f"ORDER BY {epoch.sql('l.finished_at')} DESC, l.rowid LIMIT ?",
            (now - QA_LANE_WINDOW, RECENT_QA_LANES),
        ),
    ]
    open_states = ("launching", "running")
    live = summaries(connection, [str(row["lane_id"]) for row in rows if row["state"] in open_states], now)
    return [
        {
            "repo": _clean(row["repo"], REPO_LIMIT) if row["repo"] is not None else None,
            "ticket_id": _clean(row["ticket_id"], 64) if row["ticket_id"] is not None else None,
            "run": _id_parts(str(row["run_id"])),
            "lane": _id_parts(str(row["lane_id"])),
            "lane_no": int(row["lane_no"]),
            "runner": _enum(row["runner"], QA_RUNNERS),
            "state": _enum(row["state"], QA_LANE_STATES),
            "agent_url": _qa_agent_url(row["agent_url"]),
            "has_stream": bool(row["has_stream"]),
            "scenarios": _qa_asked(row["scenarios"]),
            "elapsed_seconds": _age(
                now if row["finished_at"] is None else epoch.read(row["finished_at"]), row["started_at"]
            ),
            "telemetry": live.get(str(row["lane_id"])) if row["state"] in open_states else None,
        }
        for row in rows
    ]


def _qa(
    connection: sqlite3.Connection, tables: set[str], runs: dict[tuple[str, str], list[dict]], now: float
) -> dict:
    lanes = "qa_lanes" in tables
    open_lanes = dict(connection.execute(
        "SELECT runner, COUNT(*) FROM qa_lanes WHERE state IN ('launching', 'running') GROUP BY runner"
    ).fetchall()) if lanes else {}
    runners = [{"runner": name, "open": int(open_lanes.get(name, 0))} for name in QA_RUNNERS]
    queued = [
        {"repo": _clean(repo, REPO_LIMIT), "count": int(count)}
        for repo, count in connection.execute(
            "SELECT repo, COUNT(*) FROM jobs WHERE action = 'qa' AND state = 'queued' GROUP BY repo ORDER BY repo"
        )
    ] if "jobs" in tables else []
    return {
        "runs": [run for key in sorted(runs) for run in runs[key]],
        "runners": runners,
        "queued": queued,
        "lanes": _qa_lanes(connection, tables, now),
    }


def _qa_run_parts(run_id: str) -> list[str] | None:
    if re.fullmatch(r"[A-Za-z0-9._-]{1,31}", run_id):
        return [run_id]
    return _id_parts(run_id)


def _chunk_qa_path(encoded_rel: str) -> list[str] | None:
    if not encoded_rel or ".." in encoded_rel or "//" in encoded_rel:
        return None
    for form in (encoded_rel, unquote(encoded_rel)):
        cleaned = _strip_control(form)
        decoded, _spans, settled = _decode_map(cleaned)
        if not settled:
            return None
        for candidate in (cleaned, decoded):
            if _apply_rules(candidate, _NON_OPAQUE_RULES)[2]:
                return None
            if any(redact(seg) != seg for seg in candidate.split("/")):
                return None
            segments = candidate.replace("/", " ")
            if redact(segments) != segments:
                return None
    return [encoded_rel[i : i + 16] for i in range(0, len(encoded_rel), 16)]


def _held_qa_run(
    connection: sqlite3.Connection, key: tuple[str, str], head: str, cols: set[str]
) -> sqlite3.Row | None:
    deleted = "bucket_deleted_at" if "bucket_deleted_at" in cols else "NULL AS bucket_deleted_at"
    evidence = "evidence_dir" if "evidence_dir" in cols else "NULL AS evidence_dir"
    select = f"""
        SELECT run_id, state, scope, result, reason, {evidence}, {deleted} FROM qa_runs
        WHERE (
            state = 'reported'
            OR (state = 'cancelled' AND (reason = 'rerun-qa' OR reason LIKE 'rerun-qa:carried:%'))
        ) AND
    """
    row = connection.execute(
        select + "lower(repo) = ? AND ticket_id = ? AND head = ? AND arm = 'primary' "
        "ORDER BY rowid DESC LIMIT 1",
        (*key, head),
    ).fetchone()
    seen: set[str] = set()
    while row is not None and row["scope"] == "none":
        raw_reason = str(row["reason"] or "")
        carried = raw_reason.removeprefix("rerun-qa:")
        source = carried.removeprefix("carried:")
        if source == carried or not source or source in seen:
            return None
        seen.add(source)
        row = connection.execute(select + "run_id = ?", (source,)).fetchone()
    return row


def _visual_qa_for_holds(
    connection: sqlite3.Connection,
    tables: set[str],
    ticket_rows: list[tuple[dict, tuple[str, str]]],
    wait_facts: dict[tuple[str, str], dict[str, str | None]],
) -> None:
    """Attach redact-proof inline visual QA media metadata onto `visual-qa-review` held tickets."""
    if "qa_runs" not in tables:
        return
    cols = {str(row["name"]) for row in connection.execute("PRAGMA table_info(qa_runs)")}
    if "evidence_dir" not in cols:
        return
    holds = (
        {
            (str(row["repo"]).casefold(), str(row["ticket_id"])): str(row["head"])
            for row in connection.execute("SELECT repo, ticket_id, head FROM ship_holds")
        }
        if "ship_holds" in tables
        else {}
    )
    for item, key in ticket_rows:
        queue_held = item.get("state") == "merge-queue" and bool(
            (wait_facts.get(key) or {}).get("queue_hold_head")
        )
        if (item.get("state") != "awaiting-ok" and not queue_held) or key not in holds:
            continue
        hold_reasons = (wait_facts.get(key) or {}).get("hold_reasons") or ""
        if "visual-qa-review" not in {p.strip() for p in hold_reasons.split(",") if p.strip()}:
            continue
        row = _held_qa_run(connection, key, holds[key], cols)
        if row is None or _qa_evidence_status(row["evidence_dir"], row["bucket_deleted_at"]) != "present":
            continue
        run_id = str(row["run_id"])
        run_parts = _qa_run_parts(run_id)
        if run_parts is None:
            continue
        media_out = _qa_visual_media(row["evidence_dir"], run_id)
        item["visual_qa"] = {
            "run": run_parts,
            "result": _enum(row["result"], QA_RESULTS) if row["result"] is not None else None,
            "media": media_out,
        }


def _open_questions_for_tickets(
    connection: sqlite3.Connection,
    tables: set[str],
    ticket_rows: list[tuple[dict, tuple[str, str]]],
) -> None:
    """Attach redacted open product questions onto `waiting-max` tickets (E4-1)."""
    if "ticket_state" not in tables:
        return
    cols = {str(row["name"]) for row in connection.execute("PRAGMA table_info(ticket_state)")}
    if "paused_question_text" not in cols:
        return
    texts: dict[tuple[str, str], str] = {}
    for row in connection.execute(
        """
        SELECT repo, ticket_id, paused_question_text FROM ticket_state
        WHERE workflow_state = 'waiting-max' AND paused_question_text IS NOT NULL
        """
    ):
        texts[(str(row["repo"]).casefold(), str(row["ticket_id"]))] = str(row["paused_question_text"])
    for item, key in ticket_rows:
        if item.get("state") != "waiting-max":
            continue
        raw = texts.get(key)
        if not raw:
            continue
        parsed = asked_questions(raw)[:8]
        if not parsed:
            continue
        cleaned = [
            {
                "text": _clean(entry["text"], 240),
                "options": [_clean(opt, 160) for opt in (entry.get("options") or ())[:8]],
            }
            for entry in parsed
            if entry.get("text")
        ]
        if cleaned:
            item["questions"] = cleaned


def _ticket_ref(
    sources: dict[tuple[str, str], tuple[str | None, str | None]],
    repo: object,
    ticket_id: object,
) -> dict:
    """Issue #115: a row's shown repo and ticket id, with its source issue and PR
    found by the stored identifiers before `_clean` can cut them short."""
    ref = {"repo": _clean(repo, REPO_LIMIT), "ticket_id": _clean(ticket_id, 64)}
    found = sources.get((str(repo).casefold(), str(ticket_id)))
    if found is not None:
        ref["source"] = found[0] if found[0] is not None and SOURCE.fullmatch(found[0]) else None
        ref["pr"] = _clean(found[1], 16) if found[1] is not None else None
    return ref


def _feeder_titles(connection: sqlite3.Connection, tables: set[str]) -> dict[tuple[str, str], str]:
    if FEEDER_TABLE not in tables:
        return {}
    return {
        (str(row["repo"]).casefold(), str(row["issue"])): _clean(row["title"], 120)
        for row in connection.execute(f"SELECT repo, issue, title FROM {FEEDER_TABLE}")
    }


def _acting(row: dict) -> dict:
    return {key: row[key] for key in ("state", "wait", "actions") if key in row}


def _same_ref(row: dict) -> dict:
    return {key: row[key] for key in ("repo", "ticket_id", "source", "pr") if key in row}


def wait_key(state: str | None, wait: dict) -> str:
    return "|".join(part or "" for part in (state, wait["why"], wait.get("comment_id"), wait.get("detail")))


def inbox_packets(
    tickets: list[dict],
    histories: dict[str, dict],
    substances: dict[str, dict],
    briefs: Mapping[str, dict[str, object]],
) -> dict[str, dict]:
    return {
        row["record"]: {
            "wait_key": _capped("wait_key", wait_key(row["state"], row["wait"])),
            **{field: None if value is None else _capped(field, value) for field, value in _same_ref(row).items()},
            "tracker": row["tracker"],
            "why": row["wait"]["why"],
            "history": histories[row["record"]],
            "substance": substances[row["record"]],
            "brief": briefs.get(row["record"]),
        }
        for row in tickets
        if row["wait"]
    }


def _capped(field: str, value: object) -> str:
    return _clean(value, CAPS[field])


def _capped_or_none(field: str, value: object) -> str | None:
    return None if value is None else _capped(field, value)


class InboxFacts(NamedTuple):
    ticket: dict
    stuck_at: float | None
    stored: dict


_OVER_SIZE_LINES = re.compile(r"(?:estimate=\d+ x\S+=(\d+)|lines=\d+) \(line (\d+)\)")
_OVER_SIZE_CRITERIA = re.compile(r"criteria=(\d+) \(line (\d+)\)")


def _over_size(detail: object) -> dict:
    reason = detail.partition("\n")[0] if isinstance(detail, str) and detail.startswith("plan-over-size: ") else ""
    lines = _OVER_SIZE_LINES.search(reason)
    criteria = _OVER_SIZE_CRITERIA.search(reason)
    found = (lines.groups() if lines else (None, None)) + (criteria.groups() if criteria else (None, None))
    fields = ("padded", "cap_lines", "criteria", "cap_criteria")
    return {field: None if value is None else int(value) for field, value in zip(fields, found)}


def _plan_size_substance(facts: InboxFacts) -> dict:
    plan = facts.stored.get("paused_plan_text") or ""
    return {
        "estimate": plan_estimate(plan),
        **_over_size(facts.stored.get("over_size")),
        "parts": [
            {"title": _capped("part_title", part.title), "estimate": part.estimate}
            for part in split_parts(plan)[: LIST_CAPS["parts"]]
        ],
    }


def _question_substance(facts: InboxFacts) -> dict:
    asked = asked_questions(facts.stored.get("paused_question_text") or "")[: LIST_CAPS["questions"]]
    pre_pr_linear = facts.ticket["tracker"] == "linear" and not facts.ticket.get("pr")
    return {
        "questions": [
            {
                "text": _capped("question", entry["text"]),
                "options": [_capped("option", option) for option in entry["options"][: LIST_CAPS["options"]]],
                "default": _capped_or_none("option", entry["default"]),
            }
            for entry in asked
        ],
        "asked_on": "linear" if pre_pr_linear else "github",
    }


def _failing_step(facts: InboxFacts) -> dict | None:
    stored = facts.stored
    action, recipient = (
        (stored["wake_action"], stored["wake_recipient"])
        if stored.get("wake_action") is not None
        else (facts.ticket["paused_action"], stored.get("paused_recipient"))
    )
    if action is None:
        return None
    return {"action": _enum(action, ACTIONS), "recipient": None if recipient is None else _enum(recipient, RECIPIENTS)}


def _stuck_substance(facts: InboxFacts) -> dict:
    return {
        "stuck_reason": _capped_or_none("stuck_reason", facts.stored.get("stuck_reason")),
        "stuck_since": facts.stuck_at,
        "failing_step": _failing_step(facts),
    }


def _waiting_external_substance(facts: InboxFacts) -> dict:
    return {"linear_state": facts.ticket.get("linear_state"), "external_at": facts.ticket.get("external_at")}


def _finding_ids(text: object) -> list[str]:
    found = [item for item in _list(_json(text)) if isinstance(item, str)]
    return [_capped("finding_id", item) for item in found[: LIST_CAPS["finding_ids"]]]


_PARKED_STOPS: dict[max_actions.Why, Stop] = {"repeat-stop": "repeat", "unsat": "unsat"}
ENGINE_OUTCOMES = ("granted", "landed", "waiting", "escalated")


def _parked_stop_substance(facts: InboxFacts) -> dict:
    stop = _PARKED_STOPS[facts.ticket["wait"]["why"]]
    return {
        "stop": stop,
        "finding_ids": _finding_ids(facts.stored.get("stop_finding_ids")),
        "qa_failed": _finding_ids(facts.stored.get("stop_qa_failed")),
        "context": _capped_or_none("stop_context", facts.stored.get("stop_context")),
        "options": [option.name for option in STOP_OPTIONS[stop]],
    }


def _review_stop_substance(facts: InboxFacts) -> dict:
    outcome = facts.stored.get("engine_outcome")
    return {
        "finding_ids": _finding_ids(facts.stored.get("stop_finding_ids")),
        "qa_failed": _finding_ids(facts.stored.get("stop_qa_failed")),
        "engine_outcome": None if outcome is None else _enum(outcome, ENGINE_OUTCOMES),
    }


def _hold_substance(facts: InboxFacts) -> dict:
    reasons = [part.strip() for part in str(facts.stored.get("hold_reasons") or "").split(",") if part.strip()]
    return {
        "hold_reasons": [_capped("hold_reason", reason) for reason in reasons[: LIST_CAPS["hold_reasons"]]],
        "approver": _capped_or_none("approver", facts.stored.get("approver")),
        "qa": facts.stored.get("hold_qa"),
    }


def _visual_qa_review_substance(facts: InboxFacts) -> dict:
    return {**_hold_substance(facts), "media_count": len((facts.ticket.get("visual_qa") or {}).get("media") or [])}


def _qa_parked_substance(facts: InboxFacts) -> dict:
    return {"head": _capped_or_none("head", facts.stored.get("paused_head"))}


def _no_substance(facts: InboxFacts) -> dict:
    return {}


SUBSTANCE: dict[max_actions.Why, Callable[[InboxFacts], dict]] = {
    **dict.fromkeys(max_actions.WHYS, _no_substance),
    "plan-size": _plan_size_substance,
    "question": _question_substance,
    "qa-parked": _qa_parked_substance,
    "stuck": _stuck_substance,
    "waiting-external": _waiting_external_substance,
    "repeat-stop": _parked_stop_substance,
    "unsat": _parked_stop_substance,
    "capped": _review_stop_substance,
    "blocked": _review_stop_substance,
    "awaiting-ok": _hold_substance,
    "visual-qa-review": _visual_qa_review_substance,
}
_PAUSED_FACTS = (
    "paused_plan_text", "paused_question_text", "stuck_reason", "paused_recipient",
    "paused_head", "wake_action", "wake_recipient", "over_size",
)


def _inbox_facts(connection: sqlite3.Connection, tables: set[str]) -> dict[tuple[str, str], dict]:
    epoch.register(connection)
    facts: dict[tuple[str, str], dict] = {}

    def of(row: sqlite3.Row) -> dict:
        return facts.setdefault((str(row["repo"]).casefold(), str(row["ticket_id"])), {})

    if "jobs" in tables:
        telemetry = (
            {str(row["name"]) for row in connection.execute("PRAGMA table_info(job_telemetry)")}
            if "job_telemetry" in tables else set()
        )
        stream = (
            "EXISTS (SELECT 1 FROM job_telemetry AS t WHERE t.job_id = jobs.id "
            "AND typeof(t.replay_dir) = 'text' AND t.replay_dir <> '')"
            if {"job_id", "replay_dir"} <= telemetry else "0"
        )
        for row in connection.execute(
            f"SELECT id, repo, ticket_id, {_DETAIL_ROUND} AS round, {stream} AS has_stream FROM jobs "
            f"ORDER BY {epoch.sql('created_at')}, rowid"
        ):
            item = of(row)
            item["latest_job"] = {"job_id": _capped("job_id", str(row["id"])[:8]), "has_stream": bool(row["has_stream"])}
            if (found := _round(row["round"])) is not None:
                item["round_cap"] = int(found.split("/")[1])
    if "ci_jobs" in tables:
        ci_columns = {str(row["name"]) for row in connection.execute("PRAGMA table_info(ci_jobs)")}
        own = [column for column in ("created_at", "started_at", "completed_at", "first_seen_at") if column in ci_columns]
        columns = ", ".join(["repo", "ticket_id", "check_name", "status", "conclusion", "seen_at", *own])

        def ran_at(row: sqlite3.Row) -> tuple[float, str]:
            moments = [moment for column in own if (moment := epoch.cell(row[column])) is not None]
            return min(moments, default=epoch.cell(row["seen_at"]) or 0.0), str(row["check_name"])

        for row in sorted(connection.execute(f"SELECT {columns} FROM ci_jobs"), key=ran_at):
            of(row)["ci"] = {
                "check": _capped("check", row["check_name"]),
                "status": _enum(row["status"], CI_JOB_STATUSES),
                "conclusion": _enum(row["conclusion"], CI_CONCLUSIONS) if row["conclusion"] is not None else None,
            }
    state_columns = (
        {str(row["name"]) for row in connection.execute("PRAGMA table_info(ticket_state)")}
        if "ticket_state" in tables else set()
    )
    held = [
        f"state.{name} IS NOT NULL" for name in (
            "paused_plan_text", "paused_question_text", "stuck_reason", "paused_recipient",
            "paused_head", "stuck_wake_job_id",
        ) if name in state_columns
    ]
    if held:
        def column(name: str) -> str:
            return f"state.{name}" if name in state_columns else "NULL"

        jobs = "jobs" in tables
        clarify = f"""
            WITH clarify AS (
                SELECT lower(repo) AS repo, ticket_id, source_comment_id,
                       CASE WHEN json_valid(detail) THEN json_extract(detail, '$.detail') END AS over_size,
                       ROW_NUMBER() OVER (
                           PARTITION BY lower(repo), ticket_id, source_comment_id
                           ORDER BY {epoch.sql('created_at')} DESC, rowid DESC
                       ) AS newest
                FROM jobs WHERE action = 'clarify'
            )""" if jobs else ""
        joins = f"""
            LEFT JOIN jobs AS wake ON wake.id = {column('stuck_wake_job_id')}
            LEFT JOIN clarify ON clarify.repo = state.repo AND clarify.ticket_id = state.ticket_id
              AND clarify.source_comment_id = {column('paused_question_id')} AND clarify.newest = 1
            """ if jobs else ""
        for row in connection.execute(
            f"""{clarify}
            SELECT state.repo, state.ticket_id,
                   {column('paused_plan_text')} AS paused_plan_text,
                   {column('paused_question_text')} AS paused_question_text,
                   {column('stuck_reason')} AS stuck_reason, {column('paused_recipient')} AS paused_recipient,
                   {column('paused_head')} AS paused_head,
                   {'wake.action' if jobs else 'NULL'} AS wake_action,
                   {'wake.recipient' if jobs else 'NULL'} AS wake_recipient,
                   {'clarify.over_size' if jobs else 'NULL'} AS over_size
            FROM ticket_state AS state
            {joins}
            WHERE {" OR ".join(held)}
            """
        ):
            of(row).update({name: row[name] for name in _PAUSED_FACTS})
    if {"ticket_state", "review_events"} <= tables:
        for row in _review_stops(connection, tables, state_columns):
            of(row).update({name: row[name] for name in _STOP_FACTS})
    if "ship_holds" in tables:
        for row, qa in _ship_holds(connection, tables):
            of(row).update({"hold_reasons": row["reasons"], "approver": row["approver"], "hold_qa": qa})
    return facts


_STOP_FACTS = ("stop_finding_ids", "stop_qa_failed", "stop_context", "engine_outcome")


def _review_stops(connection: sqlite3.Connection, tables: set[str], state_columns: set[str]) -> list[sqlite3.Row]:
    epoch.register(connection)
    event_columns = {str(row["name"]) for row in connection.execute("PRAGMA table_info(review_events)")}

    def event(name: str) -> str:
        return f"event.{name}" if name in event_columns else "NULL"

    parked = (
        "(state.workflow_state = 'waiting-max' AND event.comment_id = state.paused_question_id "
        "AND event.outcome IN ('waiting-max-repeat', 'waiting-max-unsat')) OR "
        if "paused_question_id" in state_columns else ""
    )
    context = f"""(
        SELECT CASE WHEN json_valid(job.detail) THEN json_extract(job.detail, '$.question') END FROM jobs AS job
        WHERE job.action = 'clarify' AND lower(job.repo) = lower(stop.repo) AND job.ticket_id = stop.ticket_id
          AND job.source_comment_id = stop.comment_id
        ORDER BY {epoch.sql('job.created_at')} DESC, job.rowid DESC LIMIT 1
    )""" if "jobs" in tables else "NULL"
    engine = """(
        SELECT decision.outcome FROM engine_decisions AS decision
        WHERE lower(decision.repo) = lower(stop.repo) AND decision.ticket_id = stop.ticket_id
          AND decision.subject = stop.comment_id
        ORDER BY decision.decided_at DESC LIMIT 1
    )""" if "engine_decisions" in tables else "NULL"
    return connection.execute(
        f"""
        WITH stop AS (
            SELECT event.repo, event.ticket_id, event.comment_id,
                   {event('finding_ids')} AS finding_ids, {event('qa_failed')} AS qa_failed,
                   ROW_NUMBER() OVER (PARTITION BY event.repo, event.ticket_id ORDER BY event.rowid DESC) AS newest
            FROM ticket_state AS state
            JOIN review_events AS event ON event.repo = state.repo AND event.ticket_id = state.ticket_id
            WHERE {parked}(state.workflow_state = 'capped' AND event.outcome = 'capped-review')
               OR (state.workflow_state = 'blocked' AND event.outcome = 'blocked-review')
        )
        SELECT repo, ticket_id, finding_ids AS stop_finding_ids, qa_failed AS stop_qa_failed,
               {context} AS stop_context, {engine} AS engine_outcome
        FROM stop WHERE newest = 1
        """
    ).fetchall()


def _ship_holds(connection: sqlite3.Connection, tables: set[str]) -> list[tuple[sqlite3.Row, dict | None]]:
    hold_columns = {str(row["name"]) for row in connection.execute("PRAGMA table_info(ship_holds)")}
    columns = ", ".join(name if name in hold_columns else f"NULL AS {name}" for name in ("head", "approver", "reasons"))
    qa_columns = (
        {str(row["name"]) for row in connection.execute("PRAGMA table_info(qa_runs)")} if "qa_runs" in tables else set()
    )
    holds = []
    for row in connection.execute(f"SELECT repo, ticket_id, {columns} FROM ship_holds"):
        key = (str(row["repo"]).casefold(), str(row["ticket_id"]))
        current = connection.execute(
            "SELECT state FROM qa_runs WHERE lower(repo) = ? AND ticket_id = ? AND head = ? AND arm = 'primary' "
            "ORDER BY rowid DESC LIMIT 1",
            (*key, row["head"]),
        ).fetchone() if qa_columns and row["head"] is not None else None
        if current is None:
            qa = None
        elif current["state"] != "reported":
            qa = {"result": None, "passed": None, "total": None}
        else:
            run = _held_qa_run(connection, key, str(row["head"]), qa_columns)
            qa = None if run is None else _held_qa(connection, tables, run)
        holds.append((row, qa))
    return holds


def _held_qa(connection: sqlite3.Connection, tables: set[str], run: sqlite3.Row) -> dict:
    lanes = connection.execute(
        f"SELECT slice, attempt, {_qa_lane_scenarios(connection)}, result, state FROM qa_lanes "
        "WHERE run_id = ? AND kind = 'head'",
        (run["run_id"],),
    ).fetchall() if run["state"] == "reported" and "qa_lanes" in tables else None
    passed, total = (None, None) if lanes is None else _qa_scenarios(lanes)
    return {
        "result": None if run["result"] is None else _enum(run["result"], QA_RESULTS),
        "passed": passed,
        "total": total,
    }


def _primary_qa(runs: list[dict]) -> dict | None:
    run = next((run for run in runs if run["arm"] == "primary"), None)
    if run is None:
        return None
    present = run["evidence"] == "present" and run["run"] is not None
    return {
        "result": run["result"],
        "passed": run["passed"],
        "total": run["total"],
        "evidence": [QA_RUNS_PATH, *(_capped("evidence", part) for part in run["run"])] if present else None,
    }


def _blocked_feeder_refs(feeder: dict | None, labels: dict[str, tuple[str, str]]) -> dict[tuple[str, str], list[str]]:
    found: dict[tuple[str, str], set[str]] = {}
    for item in feeder["items"] if feeder else []:
        ref = f"{item['repo']}#{item['issue']}" if item["issue"].isdigit() else item["issue"]
        for blocker in item.get("blocked_by", []):
            key = labels.get(blocker["ref"].casefold()) if blocker["kind"] == "ticket" else None
            if key is not None:
                found.setdefault(key, set()).add(_capped("block", ref))
    return {key: sorted(refs)[: LIST_CAPS["blocks"]] for key, refs in found.items()}


def _signin_pair(row: Mapping[str, object]) -> tuple[str, str] | None:
    from lib import signin_broker

    if "signin_pair" in row:
        raw = row["signin_pair"]
        if (
            isinstance(raw, tuple)
            and len(raw) == 2
            and signin_broker.action_href(raw[0], raw[1]) is not None
        ):
            return raw
        return None
    return signin_broker.parse_pair_id(row.get("ticket_id"))


def _projects(
    orch: OrchConfig | None,
    rules: dict[str, sqlite3.Row],
    holds: dict[str, Hold],
    now: float,
) -> list[dict]:
    """Each orch.yml project's tracker, ship mode and round caps, in orch.yml
    order, as the poller last read its factory.md (issue #152). A project
    whose factory.md was unreadable, or not read yet, is `unknown` with the
    reason and no values."""
    if orch is None:
        return []
    projects: list[dict] = []
    for project in orch.projects:
        row = rules.get(project.repo.lower())
        label = github_intake_label(project, row["tickets"] if row is not None else None)
        ready = None
        if label is not None:
            ready = {
                "label": _clean(label),
                "label_hash": hashlib.sha256(label.encode()).hexdigest()[:16],
                "trusted": [_clean(login) for login in sorted(intake_trusted(orch, project))],
            }
        if row is None or row["reason"] is not None:
            projects.append({
                "repo": project.repo,
                "status": "unknown",
                "tracker": "unknown",
                "ship": "unknown",
                "approver": None,
                "rounds": None,
                "reason": _clean(row["reason"]) if row else "not read by the poller yet",
                "read_age_seconds": _age(now, row["read_at"]) if row else None,
                "ready": ready,
                "hold": None,
            })
            continue
        ship, _, approver = str(row["ship"]).partition(":")
        projects.append({
            "repo": project.repo,
            "status": "ok",
            "tracker": _enum(row["tickets"], TICKETS),
            "ship": _enum(ship, ("merge", "handoff", "after")),
            "approver": _clean(approver) if approver else None,
            "rounds": {"low": int(row["rounds_low"]), "high": int(row["rounds_high"])},
            "read_age_seconds": _age(now, row["read_at"]),
            "ready": ready,
            "hold": (
                {
                    "label": _clean(hold.label),
                    "label_hash": hashlib.sha256(hold.label.casefold().encode()).hexdigest()[:16],
                    "approver": _clean(hold.approver),
                    "approver_hash": hashlib.sha256(
                        hold.approver.casefold().encode()
                    ).hexdigest()[:16],
                }
                if (hold := holds.get(project.repo.lower()))
                else None
            ),
        })
    return projects


def _attention(
    stuck: list[dict],
    overdue: list[dict],
    paused: list[dict],
    flags: Sequence[dict] = (),
    health: component_health.HealthReport | None = None,
    tickets: Sequence[dict] = (),
) -> dict:
    """Everything that needs Max, each ticket or job once: stuck tickets,
    overdue jobs, tickets flagged needs-attention (a ship that failed and
    will not be retried, a job dedupe dropped: #83, #84), paused tickets
    that are not already listed, then (#92) down components, an unreadable
    orch.health.db, harnesses whose queued jobs have no live waiter and
    disk readings past their line, each linked to the Machine screen.
    `count` heads the attention strip on every page."""
    acting = {(row["repo"], row["ticket_id"]): _acting(row) for row in tickets}

    items: list[dict] = []
    for row in stuck:
        detail = row["state"] + (f": {row['reason']}" if row["reason"] else "")
        items.append({"kind": "stuck", **_same_ref(row), "detail": detail,
                      **acting.get((row["repo"], row["ticket_id"]), {})})
    for row in overdue:
        job_state = row.get("job_state")
        if job_state == DEAD:
            kind, what = "dead", "runner gone"
        else:
            kind = "overdue" if row.get("timed_out", True) else "stale"
            what = "runner gone, worker alive" if row.get("stale_cause") == RUNNER_GONE else row["state"]
        items.append({
            "kind": kind,
            **_same_ref(row),
            "detail": f"{row['recipient']} {row['action']} {what}, "
                      f"no heartbeat for {_duration(row['age_seconds'])}",
        })
    seen_signin_pairs: set[tuple[str, str]] = set()
    for row in flags:
        link: str | None = None
        if row["reason"] == account_doctor.REASON:
            pair = _signin_pair(row)
            if pair is not None:
                if pair in seen_signin_pairs:
                    continue
                seen_signin_pairs.add(pair)
                from lib import signin_broker

                link = signin_broker.action_href(*pair)
        detail = row["reason"] + (f": {row['detail']}" if row["detail"] else "")
        item = {
            "kind": "needs-attention",
            **_same_ref(row),
            "detail": detail,
            **acting.get((row["repo"], row["ticket_id"]), {}),
        }
        if link is not None:
            item["link"] = link
        items.append(item)
    listed = {(row["repo"], row["ticket_id"]) for row in stuck}
    listed |= {(row["repo"], row["ticket_id"]) for row in flags}
    for row in paused:
        if (row["repo"], row["ticket_id"]) in listed:
            continue
        detail = row["state"] + (f" ({row['paused_action']})" if row["paused_action"] else "")
        if row.get("waiting_on"):
            detail += f" (waiting on {row['waiting_on']})"
        items.append({"kind": "paused", **_same_ref(row), "detail": detail,
                      **acting.get((row["repo"], row["ticket_id"]), {})})
    for component in health.down if health is not None else ():
        reason = f" ({component.reason})" if component.reason else ""
        anchor = component.anchor if health.known else f"broken-{component.anchor}"
        items.append({"kind": "down", "repo": "", "ticket_id": "",
                      "component": component.label,
                      "link": f"health.html#{anchor}",
                      "detail": f"down{reason}"})
    if health is not None and health.error is not None:
        items.append({"kind": "health", "repo": "", "ticket_id": "",
                      "component": "health storage", "link": "health.html#components",
                      "detail": f"unknown: {health.error}"})
    for flag in health.no_waiter if health is not None else ():
        count = len(flag.jobs)
        items.append({"kind": "no-waiter", "repo": "", "ticket_id": "",
                      "component": f"waiter {flag.bot}",
                      "link": f"health.html#{flag.anchor}",
                      "detail": f"no waiter for {flag.harness} "
                                f"({count} queued job{'' if count == 1 else 's'})"})
    for disk in health.disk_alerts if health is not None else ():
        items.append({"kind": "disk", "repo": "", "ticket_id": "",
                      "component": f"disk {disk.device} {disk.label}",
                      "link": f"health.html#{disk.anchor}",
                      "detail": f"{disk.figure} ({disk.alert})"})
    return {"count": len(items), "items": items}


def _poll_health(
    cycle_age: int | None, activity_age: int | None, poll_seconds: int
) -> dict:
    ok_seconds, late_seconds = health_thresholds(poll_seconds)
    if cycle_age is None:
        state = "unknown"
    elif cycle_age <= ok_seconds:
        state = "ok"
    elif cycle_age <= late_seconds:
        state = "late"
    else:
        state = "stale"
    return {
        "state": state,
        "cycle_seconds": poll_seconds,
        "last_cycle_age_seconds": cycle_age,
        "last_activity_age_seconds": activity_age,
    }


def _verdict_kind(outcome: str) -> str:
    """Group a handled comment's outcome for the feed."""
    if outcome.startswith(("queued-", "retried-")):
        return "routed"
    if outcome.startswith("stale-"):
        return "stale"
    if outcome.startswith(("rejected-", "refused-")):
        return "rejected"
    if outcome.startswith(("stuck-", "capped-")):
        return "stuck"
    if outcome in ("merged", "merge-confirmed", "handed-off"):
        return "shipped"
    if outcome.startswith("ship-") or outcome == "approve-ci-red":
        return "blocked"
    if outcome.startswith(("waiting-", "already-waiting")) or outcome == "no-questions":
        return "waiting"
    return "other"


def _handoff_kind(recipient: str, state: str, has_handoff: bool) -> str:
    if state == "failed":
        return "failed"
    if recipient == "grok":
        return "bot_to_bot"
    if has_handoff and recipient in WAIT_RECIPIENTS:
        return "scripted"
    return "done"


_VERDICT_WORDS = {
    "queued-review": ("routed", "sent to review"),
    "queued-plan": ("routed", "sent to plan"),
    "queued-plan-build": ("routed", "plan accepted, sent to build"),
    "merge-queue": ("routed", "approved, queued to merge"),
    "resumed-fix": ("routed", "resumed the fix"),
    "handed-off": ("shipped", "handed off"),
    "merged": ("shipped", "merged"),
    "waiting-max-repeat": ("waiting", "still waiting on Max"),
    "approve-ci-red": ("blocked", "approved, CI red"),
}
_UNSTUCK_PREFIX = "authorized-unstick-"
_UNSTUCK_WORDS = ("unstuck", "Max unstuck it")


def _verdict_words(outcome: str) -> tuple[str | None, str | None]:
    if outcome.startswith(_UNSTUCK_PREFIX):
        return _UNSTUCK_WORDS
    return _VERDICT_WORDS.get(outcome, (None, None))


_HANDOFF_COLUMNS = (
    "id, repo, ticket_id, action, recipient, state, finished_at, "
    "handoff_comment_id IS NOT NULL AS has_handoff"
)
_HANDOFF_DONE = "state IN ('done', 'failed') AND finished_at IS NOT NULL"


def _handoff_row(sources: dict, row: sqlite3.Row, now: float) -> dict:
    recipient = _enum(row["recipient"], RECIPIENTS)
    state = _enum(row["state"], STATES)
    return {
        "job": _clean(str(row["id"])[:8], 8),
        **_ticket_ref(sources, row["repo"], row["ticket_id"]),
        "action": _enum(row["action"], ACTIONS),
        "recipient": recipient,
        "state": state,
        "kind": _handoff_kind(recipient, state, bool(row["has_handoff"])),
        "age_seconds": _age(now, row["finished_at"]),
    }


def _handled(connection: sqlite3.Connection, tables: set[str]) -> list[sqlite3.Row]:
    """Every handled comment, newest first, with the first time recorded for it
    (_VERDICT_TIMES) or NULL. Joins on grouped tables, not a subquery per
    comment: lower(repo) leaves the subqueries no index (seconds on a live
    database)."""
    epoch.register(connection)
    joins, times = [], []
    for index, (table, when, column, comment) in enumerate(_VERDICT_TIMES):
        if table in tables and {column, comment} <= {
            str(row["name"]) for row in connection.execute(f"PRAGMA table_info({table})")
        }:
            joins.append(
                f"LEFT JOIN (SELECT lower(repo) AS repo, ticket_id, {comment} AS comment, {when}({epoch.sql(column)}) AS at "
                f"FROM {table} GROUP BY lower(repo), ticket_id, {comment}) AS t{index} "
                f"ON t{index}.repo = lower(h.repo) AND t{index}.ticket_id = h.ticket_id "
                f"AND t{index}.comment = h.comment_id"
            )
            times.append(f"t{index}.at")
    recorded = f"COALESCE({', '.join(times)}, NULL)" if times else "NULL"
    return connection.execute(
        f"SELECT h.rowid AS seq, h.repo, h.ticket_id, h.outcome, {recorded} AS recorded_at "
        f"FROM handled_comments AS h {' '.join(joins)} ORDER BY h.rowid DESC"
    ).fetchall()


def _verdict_row(sources: dict, row: sqlite3.Row, now: float) -> dict:
    outcome = str(row["outcome"])
    if _OUTCOME.fullmatch(outcome) is None:
        outcome = "other"
    return {
        **_ticket_ref(sources, row["repo"], row["ticket_id"]),
        "outcome": _clean(outcome, 48),
        "kind": _verdict_kind(outcome),
        "seq": int(row["seq"]),
        "age_seconds": _age(now, row["recorded_at"]),
    }


def _resting(record: dict | None, waiting_on: str | None, now: float) -> dict | None:
    if record is None:
        return None
    if record["stopped"]:
        stopped = record["stopped"]
        return {"kind": "stopped", "state": stopped["state"], "stopped_in": stopped["stopped_in"],
                "age_seconds": _age(now, stopped["at"])}
    if record["shipped"]:
        shipped = record["shipped"]
        return {"kind": "shipped", "how": shipped["how"], "age_seconds": _age(now, shipped["at"])}
    return {"kind": "idle", "state": record["state"], "age_seconds": record["state_age_seconds"],
            "waiting_on": waiting_on}


def _relay(
    connection: sqlite3.Connection,
    tables: set[str],
    sources: dict,
    handled: list[sqlite3.Row],
    records: dict[tuple[str, str], dict],
    waiting_on: dict[tuple[str, str], str],
    tracked: int,
    now: float,
) -> dict:
    epoch.register(connection)
    seen: list[Iterable] = []
    if "tracked_tickets" in tables:
        seen.append(connection.execute("SELECT repo, ticket_id, NULL AS at FROM tracked_tickets"))
    if "jobs" in tables:
        seen.append(connection.execute(
            f"SELECT repo, ticket_id, MAX({epoch.sql('COALESCE(finished_at, last_activity_at, created_at)')}) AS at "
            "FROM jobs GROUP BY repo, ticket_id"))
    if "ticket_transitions" in tables:
        seen.append(connection.execute(
            f"SELECT repo, ticket_id, MAX({epoch.sql('at')}) FROM ticket_transitions GROUP BY repo, ticket_id"))
    seen.append((row["repo"], row["ticket_id"], row["recorded_at"]) for row in handled)
    stored: dict[tuple[str, str], tuple[str, str]] = {}
    moved: dict[tuple[str, str], float] = {}
    for rows in seen:
        for repo, ticket_id, at in rows:
            key = (str(repo).casefold(), str(ticket_id))
            stored.setdefault(key, (str(repo), str(ticket_id)))
            if at is not None:
                at = epoch.read(at)
                moved[key] = max(moved.get(key, at), at)

    def newest(key: tuple[str, str]) -> tuple:
        return key not in moved, -moved.get(key, 0.0), key

    def stopped_at(key: tuple[str, str]) -> tuple:
        at = records[key]["stopped"]["at"]
        return at is None, -(at or 0.0), key

    stopped = sorted((key for key in stored if key in records and records[key]["stopped"]), key=stopped_at)
    stopped = stopped[:RELAY_TICKETS]
    movers = sorted(stored.keys() - set(stopped), key=newest)
    chosen = sorted([*stopped, *movers[: RELAY_TICKETS - len(stopped)]], key=newest)
    if not chosen:
        return {"tracked": tracked, "threads": []}
    threads = {
        key: {**_ticket_ref(sources, *stored[key]), "handoffs": [], "verdicts": [],
              "now": _resting(records.get(key), waiting_on.get(key), now)}
        for key in chosen
    }
    if "jobs" in tables:
        wanted = ", ".join("(lower(?), ?)" for _ in chosen)
        for row in connection.execute(
            f"SELECT * FROM (SELECT {_HANDOFF_COLUMNS}, ROW_NUMBER() OVER ("
            f"PARTITION BY lower(repo), ticket_id ORDER BY {epoch.sql('finished_at')} DESC, id DESC) AS n "
            f"FROM jobs WHERE {_HANDOFF_DONE} AND (lower(repo), ticket_id) IN (VALUES {wanted})) "
            f"WHERE n <= ? ORDER BY {epoch.sql('finished_at')} DESC, id DESC",
            (*(name for key in chosen for name in stored[key]), RELAY_STEPS),
        ):
            threads[(str(row["repo"]).casefold(), str(row["ticket_id"]))]["handoffs"].append(
                _handoff_row(sources, row, now))
    for row in handled:
        thread = threads.get((str(row["repo"]).casefold(), str(row["ticket_id"])))
        if thread is not None and len(thread["verdicts"]) < RELAY_STEPS:
            verdict = _verdict_row(sources, row, now)
            chip, words = _verdict_words(verdict["outcome"])
            thread["verdicts"].append({**verdict, "chip": chip, "words": words})
    return {"tracked": tracked, "threads": list(threads.values())}


_DIGEST = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")


def _digest(value: str) -> list[str]:
    if not _DIGEST.fullmatch(value):
        return [_clean(value)]
    return [value[i : i + 16] for i in range(0, len(value), 16)]


_ASKED_HEAD = {"awaiting-ok": "hold_head", "visual-qa-review": "hold_head", "qa-parked": "paused_head"}


def _asked_head(wait: max_actions.Wait | None, facts: dict[str, str | None]) -> dict[str, list[str]]:
    head = facts.get(_ASKED_HEAD.get(wait.why, "")) if wait else None
    return {"asked_head_parts": _digest(head)} if head and len(head) == 40 and _DIGEST.fullmatch(head) else {}


def _qa_job_rows(connection: sqlite3.Connection, tables: set[str]) -> dict[str, sqlite3.Row]:
    if "qa_runs" not in tables:
        return {}
    return {
        str(row["job_id"]): row
        for row in connection.execute(
            f"SELECT * FROM (SELECT q.*, {_job_pr(tables)} AS job_pr, row_number() OVER "
            "(PARTITION BY q.job_id ORDER BY q.arm = 'primary' DESC, q.rowid DESC) AS pick "
            "FROM qa_runs q WHERE q.job_id IS NOT NULL) WHERE pick = 1"
        )
    }


def _review_round(found: str | None, qa_round: int | None) -> str:
    if found is not None:
        return found.split("/")[0]
    return exposure.UNKNOWN if qa_round is None else str(qa_round)


def _exposure(found: exposure.Exposure | None, review_round: str) -> dict:
    if found is None:
        return {"round": review_round} | dict.fromkeys(
            ("model", "effort", "harness", "cli_version", "brief_sha256", "skill_paths", "host", "factory_revision"),
            exposure.UNKNOWN,
        )
    return {
        "round": review_round,
        "model": _clean(found.model),
        "effort": _clean(found.effort),
        "harness": _clean(found.harness),
        "cli_version": _clean(found.cli_version),
        "brief_sha256": _digest(found.brief_sha256),
        "skill_paths": exposure.UNKNOWN if found.skill_paths is None else [_clean(p) for p in found.skill_paths],
        "host": _clean(found.host),
        "factory_revision": _digest(found.factory_revision),
    }


def _round(value: object) -> str | None:
    return value if isinstance(value, str) and _ROUND.fullmatch(value) else None


def _format_pull_wake(row: sqlite3.Row) -> dict:
    return {
        "pull_state": _enum(row["pull_state"], PULL_STATES),
        "claimed_by": _clean(row["claimed_by"], 120) if row["claimed_by"] else None,
        "claimed_at": epoch.cell(row["claimed_at"]),
        "finished_at": epoch.cell(row["finished_at"]),
        "result": _clean(row["result"], 200) if row["result"] else None,
    }


def _pull_wakes_by_job(
    connection: sqlite3.Connection, tables: set[str], job_ids: Collection[str]
) -> dict[str, dict]:
    if "driver_inbox" not in tables or not job_ids:
        return {}
    columns = {str(row[1]) for row in connection.execute("PRAGMA table_info(driver_inbox)")}
    if not _WAKE_COLUMNS <= columns:
        return {}
    rows = connection.execute(
        """
        SELECT inbox.job_id, inbox.pull_state, inbox.claimed_by, inbox.claimed_at,
               inbox.finished_at, inbox.result
        FROM json_each(?) AS ids
        JOIN driver_inbox AS inbox ON inbox.job_id = ids.value
        WHERE inbox.pull_state IS NOT NULL
        """,
        (json.dumps(sorted(set(job_ids))),),
    )
    return {str(row["job_id"]): _format_pull_wake(row) for row in rows}


def _item_owners(connection: sqlite3.Connection, tables: set[str]) -> dict[item_owner.Key, dict]:
    if "item_owner" not in tables:
        return {}
    records = item_owner.read_current(connection)
    if not records:
        return {}
    wakes_by_job = _pull_wakes_by_job(
        connection,
        tables,
        [record.wake_job_id for record in records.values() if record.wake_job_id is not None],
    )
    return {
        key: {
            "who": _enum(record.owner, item_owner.OWNERS),
            "note": _clean(record.note, item_owner.NOTE_LIMIT),
            "by": _clean(record.set_by, 120),
            "at": epoch.cell(record.set_at),
            "wake": wakes_by_job.get(record.wake_job_id) if record.wake_job_id is not None else None,
        }
        for key, record in records.items()
    }


def _driver_wakes(connection: sqlite3.Connection, tables: set[str]) -> dict[tuple[str, str], dict]:
    if "driver_inbox" not in tables:
        return {}
    columns = {str(row[1]) for row in connection.execute("PRAGMA table_info(driver_inbox)")}
    if not _WAKE_COLUMNS <= columns:
        return {}
    rows = connection.execute(
        """
        SELECT repo, ticket_id, pull_state, claimed_by, claimed_at, finished_at, result
        FROM (
            SELECT lower(json_extract(payload, '$.repo')) AS repo,
                   CAST(json_extract(payload, '$.ticket_id') AS TEXT) AS ticket_id,
                   pull_state, claimed_by, claimed_at, finished_at, result,
                   ROW_NUMBER() OVER (
                       PARTITION BY lower(json_extract(payload, '$.repo')),
                                    CAST(json_extract(payload, '$.ticket_id') AS TEXT)
                       ORDER BY created_at DESC, job_id DESC
                   ) AS rn
            FROM driver_inbox
            WHERE pull_state IS NOT NULL AND json_valid(payload)
        )
        WHERE rn = 1
        """
    )
    return {
        (str(row["repo"]), str(row["ticket_id"])): _format_pull_wake(row)
        for row in rows
    }


def _read_db(
    connection: sqlite3.Connection,
    now: float,
    chart: dict | None = None,
    job_states: JobStateConfig = JobStateConfig(),
    alive: Alive | None = pid_alive,
    host: str = DEFAULT_ORCH_HOST,
    *,
    tables: set[str] | None = None,
    cache: BuildCache | None = None,
    db_version: object = None,
) -> dict:
    epoch.register(connection)
    if tables is None:
        tables = _tables(connection)

    def reuse(name: str, key: object, compute: Callable[[], T]) -> T:
        if cache is None or db_version is None:
            return compute()
        return cache.by_version(name, (db_version, key), compute)
    jobs = "jobs" in tables
    exposures = reuse("exposures", None, lambda: exposure.read_all(connection))
    owners = _item_owners(connection, tables)
    qa_job_rows = _qa_job_rows(connection, tables)
    sources = read_sources(connection)
    if "tracked_tickets" in tables:
        for repo, ticket_id in connection.execute(
            "SELECT repo, ticket_id FROM tracked_tickets WHERE tracker = 'github'"
        ):
            sources.setdefault((str(repo).casefold(), str(ticket_id)), (None, str(ticket_id)))

    totals = {state: 0 for state in STATES}
    groups: dict[tuple[str, str], dict] = {}
    if jobs:
        for row in connection.execute(
            "SELECT recipient, action, state, count(*) AS n FROM jobs "
            "GROUP BY recipient, action, state"
        ):
            recipient = _enum(row["recipient"], RECIPIENTS)
            action = _enum(row["action"], ACTIONS)
            state = _enum(row["state"], STATES)
            if state == "other":
                continue
            totals[state] += int(row["n"])
            entry = groups.setdefault(
                (recipient, action),
                {"recipient": recipient, "action": action, **{s: 0 for s in STATES}},
            )
            entry[state] += int(row["n"])

    held: dict[str, int] = {}
    placed: set[str] = set()
    placements: dict[str, tuple[str, float | None]] = {}
    steering: dict[str, tuple[object, object]] = {}
    if "device_slots" in tables:
        columns = {
            str(row["name"])
            for row in connection.execute("PRAGMA table_info(device_slots)")
        }
        placed_at = "placed_at" if "placed_at" in columns else "NULL"
        steer = "steerable, steer_reason" if {"steerable", "steer_reason"} <= columns else "NULL AS steerable, NULL AS steer_reason"
        for row in connection.execute(
            f"SELECT job_id, device, {placed_at} AS placed_at, {steer} FROM device_slots"
        ):
            placed.add(str(row["job_id"]))
            steering[str(row["job_id"])] = (row["steerable"], row["steer_reason"])
            held[str(row["device"])] = held.get(str(row["device"]), 0) + 1
            placements[str(row["job_id"])] = (
                str(row["device"]),
                epoch.read(row["placed_at"]) if row["placed_at"] is not None else None,
            )
    if jobs and "qa_device_slots" in tables:
        for row in connection.execute(
            "SELECT device, COUNT(*) AS n FROM qa_device_slots "
            "JOIN jobs ON jobs.id = qa_device_slots.job_id "
            "WHERE jobs.state = 'running' GROUP BY device"
        ):
            held[str(row["device"])] = held.get(str(row["device"]), 0) + int(row["n"])

    slots = read_placements(connection) if "device_slots" in tables else {}
    active_cloud_runs: dict[str, dict[str, object]] = {}
    if "cloud_dev_runs" in tables:
        for crow in connection.execute(
            "SELECT job_id, runner, started_at FROM cloud_dev_runs "
            "WHERE state IN ('launching', 'launched')"
        ):
            active_cloud_runs[str(crow["job_id"])] = {
                "runner": str(crow["runner"] or ""),
                "started_at": epoch.read(crow["started_at"]),
            }
    running: list[dict] = []
    queued: list[dict] = []
    local_queued: list[tuple[str, str]] = []
    local_queued_rows: set[int] = set()
    overdue: list[dict] = []
    # Each running or queued job's ticket as stored, to find its history.
    active: list[tuple[dict, str, str]] = []
    unplaced_running = 0
    cloud_dev_active = 0
    cloud_dev_queued = 0
    cloud_dev_runners: set[str] = set()
    marks = priority_marks(connection)
    running_on: dict[str, int] = {}  # running jobs per device they are placed on
    if jobs:
        for row in connection.execute(
            f"""
            SELECT id, repo, ticket_id, action, recipient, state,
                   timeout_seconds, created_at, last_activity_at, detail, {_DETAIL_ROUND} AS round
            FROM jobs WHERE state IN ('queued', 'running')
            ORDER BY {epoch.sql('created_at')}, id
            """
        ):
            base = {
                "job": _clean(str(row["id"])[:8], 8),
                **_ticket_ref(sources, row["repo"], row["ticket_id"]),
                "action": _enum(row["action"], ACTIONS),
                "recipient": _enum(row["recipient"], RECIPIENTS),
            }
            timeout = stored_timeout(row["action"], row["timeout_seconds"])
            is_cloud = job_venue(row["detail"]) == "cloud" and row["recipient"] != "qa"
            job_state: str | None = None
            cause: str | None = None
            if row["state"] == "running":
                age = _age(now, row["last_activity_at"]) or 0
                placement = placements.get(str(row["id"]))
                cloud_run = active_cloud_runs.get(str(row["id"])) if is_cloud else None
                if is_cloud:
                    device: str | None = None
                    started = cloud_run["started_at"] if cloud_run is not None else None
                    elapsed_from = "placed" if started is not None else "queued"
                elif placement is not None:
                    device = _clean(placement[0], DEVICE_NAME_LIMIT)
                    started = placement[1]
                    elapsed_from = "placed"
                else:
                    device = _clean(host, DEVICE_NAME_LIMIT) if row["recipient"] in HARNESSES else None
                    started = None
                    elapsed_from = "queued"
                if started is None:
                    started = row["created_at"]
                    elapsed_from = "queued"
                slot = slots.get(str(row["id"]))
                steerable, steer_reason = steering.get(str(row["id"]), (None, None))
                facts = liveness(slot, alive)
                job_state = _enum(
                    derive(
                        last_activity_at=epoch.read(row["last_activity_at"]),
                        now=now,
                        placement=slot,
                        stale_seconds=job_states.stale_seconds,
                        liveness=facts,
                    ),
                    JOB_STATES,
                )
                cause = stale_cause(job_state, facts)
                item = {
                    **base,
                    "job_state": job_state,
                    "stale_cause": cause,
                    "round": _round(row["round"]),
                    "heartbeat_age_seconds": age,
                    "heartbeat_at": epoch.read(row["last_activity_at"]),
                    "timeout_seconds": timeout,
                    "overdue": age > timeout,
                    "device": device,
                    "elapsed_seconds": _age(now, started) or 0,
                    "elapsed_from": elapsed_from,
                    "steerable": None if steerable is None else bool(steerable),
                    "steer_reason": None if steer_reason is None else _enum(steer_reason, STEER_REASONS),
                    "exposure": _exposure(
                        exposures.get(str(row["id"])),
                        _review_round(
                            _round(row["round"]),
                            None if (qa_row := qa_job_rows.get(str(row["id"]))) is None else int(qa_row["round"]),
                        ),
                    ),
                }
                if is_cloud:
                    item["venue"] = "cloud"
                    cloud_dev_active += 1
                    if cloud_run is not None and cloud_run["runner"]:
                        runner_name = _clean(str(cloud_run["runner"]), 32)
                        item["cloud_runner"] = runner_name
                        cloud_dev_runners.add(runner_name)
                running.append(item)
                active.append((item, str(row["repo"]), str(row["ticket_id"])))
                if (
                    row["recipient"] in HARNESSES
                    and str(row["id"]) not in placed
                    and not is_cloud
                ):
                    unplaced_running += 1
                elif placement is not None and not is_cloud:
                    running_on[placement[0]] = running_on.get(placement[0], 0) + 1
            else:
                # The poller's queue-wait clock: since it was queued, or
                # since a claim that never started was released (#77 F1.2).
                age = _age(now, row["last_activity_at"]) or 0
                mark = marks.get((str(row["repo"]).lower(), str(row["ticket_id"])), PriorityMark())
                item = {**base, "round": _round(row["round"]), "age_seconds": age,
                        "tier": mark.tier, "own_tier": mark.own_tier}
                if is_cloud:
                    item["venue"] = "cloud"
                    if venue_held(row["detail"]):
                        item["venue_held"] = True
                    cloud_dev_queued += 1
                queued.append(item)
                if not venue_held(row["detail"]) and job_venue(row["detail"]) == "local":
                    local_queued.append((item["job"], item["recipient"]))
                    local_queued_rows.add(id(item))
                active.append((item, str(row["repo"]), str(row["ticket_id"])))
            parts = _id_parts(str(row["id"]))
            item["job_parts"] = parts
            item["stoppable"] = parts is not None and row["action"] in HARNESS_ACTIONS
            # Stuck / overdue: past the timeout, or (#75) a running job whose
            # heartbeat went stale or whose runner is dead.
            if age > timeout or job_state in (STALE, DEAD):
                overdue.append({
                    **base,
                    "state": _enum(row["state"], STATES),
                    "job_state": job_state,
                    "stale_cause": cause,
                    "timed_out": age > timeout,
                    "age_seconds": age,
                })
        running.sort(key=lambda item: -item["heartbeat_age_seconds"])

    tickets: list[dict] = []
    ticket_rows: list[tuple[dict, tuple[str, str]]] = []
    stuck_tickets: list[dict] = []
    paused: list[dict] = []
    ticket_info: dict[tuple[str, str], TicketInfo] = {}
    waiting_on: dict[tuple[str, str], str] = {}
    labels: dict[str, tuple[str, str]] = {}
    ci_waits = _ci_waits(connection, now) if "ci_waits" in tables else {}
    if "tracked_tickets" in tables and "ticket_state" in tables:
        approvers = _hold_approvers(connection)
        wait_facts = max_actions.wait_facts(connection)
        no_ci_bases = _no_ci_bases(connection, tables) if "no_ci_bases" in tables else {}
        state_columns = {str(row["name"]) for row in connection.execute("PRAGMA table_info(ticket_state)")}
        stuck_at = ", ".join([
            *(["state.stuck_since"] if "stuck_since" in state_columns else []),
            *(["wake.created_at"] if jobs else []),
            "NULL",
        ])
        external_at = "state.external_at" if "external_at" in state_columns else "NULL"
        closed_at = "state.closed_at" if "closed_at" in state_columns else "NULL"
        linear = "linear_states" in tables
        titles = reuse("feeder titles", None, lambda: _feeder_titles(connection, tables))
        for row in connection.execute(
            f"""
            SELECT tracked.repo, tracked.ticket_id, tracked.tracker,
                   COALESCE(state.workflow_state, 'intake') AS workflow_state,
                   COALESCE(state.review_round, 0) AS review_round,
                   COALESCE(state.gate_count, 0) AS gate_count,
                   COALESCE(state.stuck, 0) AS stuck,
                   state.stuck_reason, state.paused_action,
                   COALESCE({stuck_at}, NULL) AS stuck_at,
                   {external_at} AS external_at,
                   {closed_at} AS closed_at,
                   {"linear.state_name" if linear else "NULL"} AS linear_state
            FROM tracked_tickets AS tracked
            LEFT JOIN ticket_state AS state
              ON state.repo = tracked.repo AND state.ticket_id = tracked.ticket_id
            {"LEFT JOIN jobs AS wake ON wake.id = state.stuck_wake_job_id" if jobs else ""}
            {'''LEFT JOIN linear_states AS linear
              ON linear.repo = lower(tracked.repo) AND linear.ticket_id = tracked.ticket_id'''
             if linear else ""}
            """
        ):
            ref = _ticket_ref(sources, row["repo"], row["ticket_id"])
            paused_action = (
                _enum(row["paused_action"], ACTIONS)
                if row["paused_action"] is not None
                else None
            )
            stuck = bool(row["stuck"])
            key = (str(row["repo"]).casefold(), str(row["ticket_id"]))
            facts = wait_facts.get(key, {})
            queue_held = str(row["workflow_state"]) == "merge-queue" and bool(
                facts.get("queue_hold_head")
            )
            # Issue #86: who a held PR waits on, while awaiting-ok or held in the merge queue.
            approver = (
                approvers.get((str(row["repo"]), str(row["ticket_id"])))
                if str(row["workflow_state"]) == "awaiting-ok" or queue_held
                else None
            )
            waiting = {"waiting_on": _clean(approver, 39)} if approver else {}
            if approver:
                waiting_on[key] = waiting["waiting_on"]
            ci_wait = ci_waits.get(key)
            no_ci = no_ci_bases.get(key)
            reason = stuck_detail(row["stuck_reason"])
            derived = max_actions.ticket_wait_of(
                str(row["workflow_state"]), stuck, reason, row["paused_action"], facts
            )
            state = derived.state
            wait = derived.wait
            acting = {
                "job_stopping": facts.get("stopping") is not None,
                "wait": wait.as_dict() if wait else None,
                "actions": derived.actions,
            }
            ticket_info[key] = TicketInfo(
                _enum(row["tracker"], TRACKERS), stuck, state,
                ref["repo"], ref["ticket_id"], int(row["review_round"]), reason,
                f"{redact(str(row['repo']))}#{redact(str(row['ticket_id']))}",
                None if row["stuck_at"] is None else epoch.read(row["stuck_at"]),
                epoch.cell(row["closed_at"]),
            )
            owner = owners.get((*key, item_owner.WAIT_SUBJECT)) if wait is not None else None
            issue = ref["source"].removeprefix("#") if ref.get("source") else str(row["ticket_id"])
            aliases = {f"{row['repo']}#{issue}" if row["tracker"] == "github" else str(row["ticket_id"])}
            if ref.get("pr"):
                aliases.add(f"{row['repo']}#{ref['pr']}")
            for alias in aliases:
                labels[alias.casefold()] = key
            tickets.append(
                {
                    **ref,
                    "title": titles.get((str(row["repo"]).casefold(), issue)),
                    "urgent": marks.get((str(row["repo"]).lower(), str(row["ticket_id"])), PriorityMark()).urgent,
                    "tracker": _enum(row["tracker"], TRACKERS),
                    "state": state,
                    "round": int(row["review_round"]),
                    "gate_count": int(row["gate_count"]),
                    "stuck": stuck,
                    "paused_action": paused_action,
                    **waiting,
                    **({"ci_wait": ci_wait} if ci_wait else {}),
                    **({"no_ci": no_ci} if no_ci else {}),
                    **({"external_at": epoch.read(row["external_at"])} if row["external_at"] is not None else {}),
                    **({"linear_state": _clean(row["linear_state"], 64)} if row["linear_state"] else {}),
                    **acting,
                    **_asked_head(wait, facts),
                    **({"owner": owner} if owner is not None else {}),
                }
            )
            ticket_rows.append((tickets[-1], key))
            if stuck:
                stuck_tickets.append(
                    {
                        **ref,
                        "state": state,
                        "reason": reason,
                    }
                )
            if stuck or str(row["workflow_state"]) in PAUSED_STATES or queue_held:
                paused.append(
                    {
                        **ref,
                        "state": state,
                        "paused_action": paused_action,
                        **waiting,
                    }
                )
        updates = {
            (repo.casefold(), ticket_id): job for job, repo, ticket_id in active
            if job["action"] == "update-from-main"
        }
        merge_queue_status.attach(connection, tables, state_columns, ticket_rows, updates, now)
        _visual_qa_for_holds(connection, tables, ticket_rows, wait_facts)
        _open_questions_for_tickets(connection, tables, ticket_rows)
    qa_runs = _qa_runs(connection, now, tables, ticket_info, qa_job_rows)
    flow_keys = {*ticket_info, *((repo.casefold(), ticket_id) for _, repo, ticket_id in active)}
    flow_states = {key: info.state for key, info in ticket_info.items()}
    if cache is not None and db_version is not None:
        chart_key = None if chart is None else json.dumps(chart, sort_keys=True)
        cached_flows, retries, tracked_at = cache.by_version(
            "ticket flows",
            (db_version, chart_key, frozenset(flow_keys), qa_runs.jobs),
            lambda: _ticket_flows_raw(
                connection, flow_keys, flow_states, chart, now, tables, exposures, qa_runs.jobs
            ),
        )
        flows = {key: retick_flow(flow, age_since, now) for key, (flow, age_since) in cached_flows.items()}
    else:
        flows, retries, tracked_at = _ticket_flows(
            connection, flow_keys, flow_states, chart, now, tables, exposures, qa_runs.jobs
        )
    for key, info in ticket_info.items():
        flows[key] = anchor_close(flows[key], info.closed_at, now)
    for row, key in ticket_rows:
        row["state_age_seconds"] = flows[key]["state_age_seconds"]
        shipped = shipped_facts(chart, flows[key]) or {"at": None, "how": None}
        if row["state"] == HANDED_OFF_EXTERNALLY:
            shipped = {"at": row.get("external_at"), "how": "handed-off"}
        row["shipped_at"], row["shipped_how"] = shipped["at"], shipped["how"]
    for item, repo, ticket_id in active:
        key = (repo.casefold(), ticket_id)
        info = ticket_info.get(key, TicketInfo(None, False, None))
        item["tracker"] = info.tracker
        item["stuck"] = info.stuck
        item["flow"] = flows[key]
        if key in retries:
            item["retries"] = retries[key]
        if ci_cause := ci_waits.get(key, {}).get("cause"):
            item["ci_cause"] = ci_cause
    spent = reuse("ticket totals", None, lambda: ticket_totals(connection))
    ticket_records = {
        key: _ticket_record(info, flows[key], tracked_at.get(key), spent.get(key), chart, qa_runs.history.get(key, []))
        for key, info in ticket_info.items()
    }
    for item, key in ticket_rows:
        ticket_records[key]["actions"] = item["actions"]
    record_keys = _record_keys(ticket_info)
    for item, key in ticket_rows:
        item["record"] = record_keys[key]
        item["spend"] = spent.get(key, dict(NO_SPEND))
        qa_rev = _qa_history_rev(qa_runs.history.get(key, []))
        if qa_rev is not None:
            item["qa_rev"] = qa_rev
    ci_runs = (
        _ci_runs(connection, now, sources, {key: info.tracker for key, info in ticket_info.items()})
        if "ci_jobs" in tables else {"runs": [], "failures": []}
    )
    ci_pool = _ci_pool(connection, now, tables)
    ticket_of = {id(item): (repo.casefold(), ticket_id) for item, repo, ticket_id in active}
    ticket_jobs: dict[tuple[str, str], list[dict]] = {}
    for item in [*sorted(running, key=lambda item: item["elapsed_seconds"]), *queued]:
        key = ticket_of[id(item)]
        if key in record_keys:
            item["record"] = record_keys[key]
        ticket_jobs.setdefault(key, []).append(item)

    order = lambda item: (item["repo"].casefold(), item["ticket_id"])  # noqa: E731
    tickets.sort(key=order)
    stuck_tickets.sort(key=order)
    paused.sort(key=order)

    errors = {"last_hour": 0, "last_day": 0, "recent": []}
    newest_error_at = None
    if "poll_errors" in tables:
        row = connection.execute(
            f"""
            SELECT
              COALESCE(SUM({epoch.sql('recorded_at')} >= ?), 0) AS last_hour,
              COALESCE(SUM({epoch.sql('recorded_at')} >= ?), 0) AS last_day,
              MAX({epoch.sql('recorded_at')}) AS newest
            FROM poll_errors
            """,
            (now - 3600, now - 86400),
        ).fetchone()
        errors["last_hour"] = int(row["last_hour"])
        errors["last_day"] = int(row["last_day"])
        newest_error_at = row["newest"]
        errors["recent"] = [
            {
                **_ticket_ref(sources, item["repo"], item["ticket_id"]),
                "error": _clean(item["error"]),
                "age_seconds": _age(now, item["recorded_at"]),
            }
            for item in connection.execute(
                "SELECT repo, ticket_id, error, recorded_at FROM poll_errors "
                f"ORDER BY {epoch.sql('recorded_at')} DESC, id DESC LIMIT ?",
                (RECENT_ERRORS,),
            )
        ]

    deferrals = None
    newest_deferral_at = None
    if "poll_deferrals" in tables:
        rows = connection.execute(
            "SELECT detail, recorded_at FROM poll_deferrals "
            f"ORDER BY {epoch.sql('recorded_at')} DESC, id DESC LIMIT ?",
            (RECENT_DEFERRALS,),
        ).fetchall()
        deferrals = {
            "recent": [
                {
                    "detail": _clean(item["detail"]),
                    "age_seconds": _age(now, item["recorded_at"]),
                }
                for item in rows
            ]
        }
        newest_deferral_at = epoch.read(rows[0]["recorded_at"]) if rows else None

    feeder = None
    tree = dashboard_tree.tree(connection, tables, tickets, now=now)
    if last_feeder_poll(connection) is not None:
        items = feeder_items(connection)
        feeder = {
            **feeder_counts(connection),
            "items": [
                {
                    "repo": _clean(item["repo"], REPO_LIMIT),
                    "issue": _clean(item["issue"], 64),
                    "title": _clean(item["title"], 120),
                    "state": _enum(item["state"], FEEDER_STATES),
                    "pr": _clean(item["pr_number"], 16) if item["pr_number"] is not None else None,
                    "reason": _clean(item["waiting_reason"], 200) if item["waiting_reason"] else None,
                    **(
                        {"blocked_by": _blocked_by(item["waiting_reason"], item["repo"])}
                        if item["state"] in FEEDER_WAITING
                        else {}
                    ),
                    "fed_age_seconds": _age(now, item["fed_at"]),
                    "tier": None if item["tier"] is None else int(item["tier"]),
                    "own_tier": None if item["own_tier"] is None else int(item["own_tier"]),
                }
                for item in items
            ],
        }
    facts = reuse("inbox facts", None, lambda: _inbox_facts(connection, tables))
    blocks = _blocked_feeder_refs(feeder, labels)
    inbox_history = {
        record_keys[key]: {
            "state": row["state"],
            "round": row["round"],
            "round_cap": facts.get(key, {}).get("round_cap"),
            "hops": max(0, len(flows[key]["visits"]) - 1),
            "retries": retries.get(key, 0),
            "ci": facts.get(key, {}).get("ci"),
            "qa": _primary_qa(qa_runs.current.get(key, [])),
            "spend": spent.get(key, NO_SPEND),
            "blocks": blocks.get(key, []),
            "latest_job": facts.get(key, {}).get("latest_job"),
        }
        for row, key in ticket_rows
        if row["wait"]
    }
    inbox_substance = {
        record_keys[key]: SUBSTANCE[row["wait"]["why"]](InboxFacts(row, ticket_info[key].stuck_at, facts.get(key, {})))
        for row, key in ticket_rows
        if row["wait"]
    }
    waiting_keys = {
        key: (wait_key(row["state"], row["wait"]), row["wait"]["why"]) for row, key in ticket_rows if row["wait"]
    }
    ready_briefs = wait_brief.read_ready_briefs(connection, waiting_keys, tables=tables)
    inbox_briefs = {record_keys[key]: ready_briefs[key] for key in waiting_keys if key in ready_briefs}
    attention_flags: list[dict] = []
    driver_inbox: list[dict] = []
    if "needs_attention" in tables:
        wakes = _driver_wakes(connection, tables)
        finished = (
            """
            LEFT JOIN ticket_state AS state
              ON state.repo = flag.repo AND state.ticket_id = flag.ticket_id
            WHERE COALESCE(state.workflow_state, '') NOT IN ('merged', 'done')
            """
            if "ticket_state" in tables
            else ""
        )
        for row in connection.execute(
            f"""
            SELECT flag.repo, flag.ticket_id, flag.reason, flag.detail, flag.raised_at
            FROM needs_attention AS flag
            {finished}
            ORDER BY {epoch.sql('flag.raised_at')}, flag.repo, flag.ticket_id, flag.reason
            """
        ):
            base_flag = {
                **_ticket_ref(sources, row["repo"], row["ticket_id"]),
                "reason": _enum(row["reason"], ATTENTION_REASONS),
                "detail": _clean(row["detail"]) if row["detail"] is not None else "",
            }
            if base_flag["reason"] == account_doctor.REASON:
                from lib import signin_broker

                attention_flag = {
                    **base_flag,
                    "signin_pair": signin_broker.parse_pair_id(row["ticket_id"]),
                }
            else:
                attention_flag = base_flag
            attention_flags.append(attention_flag)
            if len(driver_inbox) < DRIVER_INBOX_LIMIT:
                flag_owner = owners.get(
                    (
                        str(row["repo"]).casefold(),
                        str(row["ticket_id"]),
                        item_owner.flag_subject(str(row["reason"])),
                    )
                )
                driver_inbox.append({
                    **base_flag,
                    "reason": _clean(row["reason"], 64),
                    "raised_at": epoch.cell(row["raised_at"]),
                    "wake": wakes.get((str(row["repo"]).lower(), str(row["ticket_id"]))),
                    **({"owner": flag_owner} if flag_owner is not None else {}),
                })

    linear_webhook = None
    health = read_health(connection)
    if health is not None:
        linear_webhook = {
            "last_received_age_seconds": _age(now, health.last_received_at),
            "last_event": (
                _clean(health.last_event, 64) if health.last_event is not None else None
            ),
            "listener_age_seconds": _age(now, health.started_at),
            "dirty": health.dirty,
            "warning": health.warning(now),
            "note": health.quiet_note(now),
        }

    recent_handoffs: list[dict] = []
    if jobs:
        recent_handoffs = [
            _handoff_row(sources, row, now)
            for row in connection.execute(
                f"SELECT {_HANDOFF_COLUMNS} FROM jobs WHERE {_HANDOFF_DONE} "
                f"ORDER BY {epoch.sql('finished_at')} DESC, id DESC LIMIT ?",
                (RECENT_HANDOFFS,),
            )
        ]

    verdicts = None
    handled: list[Mapping[str, object]] = []
    if "handled_comments" in tables:
        handled = reuse("handled", None, lambda: [dict(row) for row in _handled(connection, tables)])
        verdicts = [_verdict_row(sources, row, now) for row in handled[:RECENT_VERDICTS]]
        oks: dict[tuple[str, str], list[str]] = {}
        for row in handled:
            if row["outcome"] in OK_OUTCOMES:
                oks.setdefault((str(row["repo"]).casefold(), str(row["ticket_id"])), []).append(row["outcome"])
        for item, key in ticket_rows:
            if key in oks:
                item["ok_outcomes"] = oks[key]

    budget = {"deferrals": 0, "exhausted": 0, "rate_limited": 0}
    if "poll_deferrals" in tables:
        row = connection.execute(
            f"""
            SELECT
              COALESCE(SUM(detail LIKE '%Linear poll budget%'), 0) AS deferrals,
              COALESCE(SUM(detail LIKE '%Linear rate-limit backoff%'), 0) AS rate_limited
            FROM poll_deferrals WHERE {epoch.sql('recorded_at')} >= ?
            """,
            (now - 3600,),
        ).fetchone()
        budget["deferrals"] = int(row["deferrals"])
        budget["rate_limited"] = int(row["rate_limited"])
    if "poll_errors" in tables:
        row = connection.execute(
            f"""
            SELECT
              COALESCE(SUM(error LIKE '%Linear poll budget is exhausted%'), 0)
                AS exhausted,
              COALESCE(SUM(error LIKE '%Linear returned HTTP 429%'
                           OR error LIKE '%Linear returned RATELIMITED%'
                           OR error LIKE '%Linear rate-limit backoff%'), 0)
                AS rate_limited
            FROM poll_errors WHERE {epoch.sql('recorded_at')} >= ?
            """,
            (now - 3600,),
        ).fetchone()
        budget["exhausted"] = int(row["exhausted"])
        budget["rate_limited"] += int(row["rate_limited"])
    if budget["rate_limited"]:
        budget_state = "rate_limited"
    elif budget["exhausted"]:
        budget_state = "exhausted"
    elif budget["deferrals"]:
        budget_state = "deferring"
    else:
        budget_state = "ok"

    scripted = in_flight = bot_to_bot = 0
    if jobs:
        marks = ",".join("?" for _ in WAIT_RECIPIENTS)
        row = connection.execute(
            f"""
            SELECT
              COALESCE(SUM(recipient IN ({marks}) AND state = 'done'
                           AND handoff_comment_id IS NOT NULL), 0) AS scripted,
              COALESCE(SUM(recipient IN ({marks}) AND state = 'running'), 0)
                AS in_flight,
              COALESCE(SUM(recipient = 'grok'), 0) AS bot_to_bot
            FROM jobs
            """,
            (*WAIT_RECIPIENTS, *WAIT_RECIPIENTS),
        ).fetchone()
        scripted = int(row["scripted"])
        in_flight = int(row["in_flight"])
        bot_to_bot = int(row["bot_to_bot"])
    denominator = scripted + bot_to_bot
    engine_handled = engine_escalated = 0
    if "engine_decisions" in tables:
        row = connection.execute(
            """
            SELECT
              COALESCE(SUM(outcome IN ('granted', 'landed')), 0) AS handled,
              COALESCE(SUM(outcome = 'escalated'), 0) AS escalated
            FROM engine_decisions
            """
        ).fetchone()
        engine_handled = int(row["handled"])
        engine_escalated = int(row["escalated"])

    return {
        "tables": tables,
        "queue": {
            "totals": totals,
            "by_recipient_action": [groups[key] for key in sorted(groups)],
        },
        "running": running,
        "queued": queued,
        "local_queued": local_queued,
        "local_queued_rows": local_queued_rows,
        "ticket_records": ticket_records,
        "record_keys": record_keys,
        "waiting_keys": waiting_keys,
        "ticket_jobs": ticket_jobs,
        "unplaced_running": unplaced_running,
        "running_on": running_on,
        "overdue_jobs": overdue,
        "tickets": tickets,
        "stuck_tickets": stuck_tickets,
        "paused": paused,
        "errors": errors,
        "newest_error_at": newest_error_at,
        "deferrals": deferrals,
        "newest_deferral_at": newest_deferral_at,
        "linear_webhook": linear_webhook,
        "feeder": feeder,
        "tree": tree,
        "attention_flags": attention_flags,
        "driver_inbox": driver_inbox,
        "ci_attention": _ci_attention(connection, tables),
        "held": held,
        "verdicts": verdicts,
        "relay": _relay(connection, tables, sources, handled, ticket_records, waiting_on, len(tickets), now),
        "ci_runs": ci_runs,
        "ci_pool": ci_pool,
        "qa": _qa(connection, tables, qa_runs.current, now),
        "cloud_dev": {
            "cap": cloud_dev.DEFAULT_MAX_CONCURRENT,
            "runners": sorted(cloud_dev_runners),
            "active": cloud_dev_active,
            "queued": cloud_dev_queued,
        },
        "inbox_history": inbox_history,
        "inbox_substance": inbox_substance,
        "inbox_briefs": inbox_briefs,
        "linear_budget": {
            "state": budget_state,
            "deferrals_last_hour": budget["deferrals"],
            "exhausted_last_hour": budget["exhausted"],
            "rate_limited_last_hour": budget["rate_limited"],
            "requests_per_hour": LINEAR_BUDGET_REQUESTS_PER_HOUR,
            "complexity_per_hour": LINEAR_BUDGET_COMPLEXITY_PER_HOUR,
        },
        "handoff_savings": {
            "scripted": scripted,
            "scripted_in_flight": in_flight,
            "bot_to_bot": bot_to_bot,
            "engine_handled": engine_handled,
            "engine_escalated": engine_escalated,
            "scripted_share": (
                round(scripted / denominator, 3) if denominator else None
            ),
            "definition": HANDOFF_SAVINGS_DEFINITION,
            "scripted_share_definition": SCRIPTED_SHARE_DEFINITION,
            "recent": recent_handoffs,
        },
    }


class TicketInfo(NamedTuple):
    tracker: str | None
    stuck: bool
    state: str | None
    repo: str = ""
    ticket_id: str = ""
    round: int = 0
    reason: str | None = None
    key: str = ""
    stuck_at: float | None = None
    closed_at: float | None = None


def _record_keys(ticket_info: dict[tuple[str, str], TicketInfo]) -> dict[tuple[str, str], str]:
    """Each tracked ticket's tickets.json key, from its stored repo and ticket
    id redacted but never cut short, so tickets whose shown identifiers cut to
    the same text keep separate records. Tickets that redaction alone makes
    equal take a `~<n>` suffix, in stored-identifier order."""
    keys: dict[tuple[str, str], str] = {}
    taken: set[str] = set()
    for ticket in sorted(ticket_info):
        key = base = ticket_info[ticket].key
        count = 1
        while key in taken:
            count += 1
            key = f"{base}~{count}"
        taken.add(key)
        keys[ticket] = key
    return keys


def _ticket_record(
    info: TicketInfo,
    flow: dict,
    tracked_at: float | None,
    totals: dict | None,
    chart: dict | None,
    qa: list[dict],
) -> dict:
    """A tracked ticket's tickets.json record, less its live jobs. Shaped so
    the Ticket screen's `detailModel({flow: record}, chart)` (story_core.js) reads
    it as it reads a job row."""
    visits = flow["visits"]
    shipped = shipped_facts(chart, flow)
    if shipped is not None:
        began = tracked_at if tracked_at is not None else (
            visits[0]["started_at"] if visits else None
        )
        shipped.update(
            intake_to_ship_seconds=(
                None if shipped["at"] is None or began is None
                else int(max(0.0, shipped["at"] - began))
            ),
            revise_rounds=info.round,
            **(totals or NO_SPEND),
        )
    stopped = stop_facts(chart, flow, str(info.state), info.stuck)
    if stopped is not None:
        stopped["reason"] = info.reason
        if info.stuck and stopped["at"] is None:
            stopped["at"] = info.stuck_at
    return {
        "repo": info.repo,
        "ticket_id": info.ticket_id,
        "state": flow["state"],
        "state_age_seconds": flow["state_age_seconds"],
        "round": info.round,
        "hops": max(0, len(visits) - 1),
        "off_chart_count": sum(1 for visit in visits if visit["off_chart"]),
        "terminal": flow["terminal"],
        "hops_to_shipped": flow["hops_to_shipped"],
        "all_durations_known": flow["all_durations_known"],
        "visits": visits,
        "shipped": shipped,
        "stopped": stopped,
        "spend": totals or dict(NO_SPEND),
        "qa": qa,
    }


def _end_reasons(connection: sqlite3.Connection, job_ids: list[str]) -> dict[str, str]:
    epoch.register(connection)
    events = (*RUN_FAILURE_EVENTS, STOPPED_BY_APPROVER, "cancelled")
    reasons = {}
    for job, event, detail in connection.execute(
        "SELECT job_id, event, detail FROM job_events WHERE job_id IN (SELECT value FROM json_each(?)) "
        "AND (event IN (SELECT value FROM json_each(?)) OR event GLOB 'requeued*' OR event GLOB 'released-*') "
        f"ORDER BY {epoch.sql('recorded_at')}, id", (json.dumps(job_ids), json.dumps(events)),
    ):
        if event.startswith(("requeued", "released-")):
            reasons.pop(job, None)
        elif event == "cancelled" and detail.partition(":")[0] == STOPPED_BY_APPROVER:
            reasons[job] = STOPPED_BY_APPROVER
        elif event == RUN_DIED:
            reasons.setdefault(job, event)
        else:
            reasons[job] = event
    return reasons


def _ticket_flows_raw(
    connection: sqlite3.Connection,
    keys: set[tuple[str, str]],
    states: dict[tuple[str, str], str | None],
    chart: dict | None,
    now: float,
    tables: set[str],
    exposures: dict[str, exposure.Exposure],
    qa_jobs: dict[str, QaJob],
) -> tuple[dict[tuple[str, str], dict], dict[tuple[str, str], int], dict[tuple[str, str], float]]:
    """(flow, accepted retries, tracked_at) per ticket key (repo casefolded,
    ticket id). Each table is read whole and kept for `keys` only: no
    `IN (...)` list, so the number of tickets never meets SQLite's variable cap."""
    epoch.register(connection)
    histories: dict[tuple[str, str], list[JobStep]] = {key: [] for key in keys}
    if "jobs" in tables:
        columns = (
            {str(row["name"]) for row in connection.execute("PRAGMA table_info(job_telemetry)")}
            if "job_telemetry" in tables
            else set()
        )
        joined = "job_id" in columns
        times = ", ".join(
            f"t.{name} AS {name}" if joined and name in columns else f"NULL AS {name}"
            for name in ("started_at", "finished_at", "suite_wait_seconds", "elapsed_seconds")
        )
        stream = (
            "EXISTS (SELECT 1 FROM job_telemetry AS s WHERE s.job_id = jobs.id "
            "AND typeof(s.replay_dir) = 'text' AND s.replay_dir <> '')"
            if {"job_id", "replay_dir"} <= columns else "0"
        )
        kept = []
        for row in connection.execute(
            "SELECT jobs.id, jobs.repo, jobs.ticket_id, jobs.action, jobs.recipient, jobs.created_at, "
            f"jobs.attempt, jobs.handoff_comment_id, jobs.state, {stream} AS has_stream, {times} "
            "FROM jobs "
            + ("LEFT JOIN job_telemetry t ON t.job_id = jobs.id " if joined else "")
            + f"ORDER BY {epoch.sql('jobs.created_at')}, jobs.rowid"
        ):
            key = (str(row["repo"]).casefold(), str(row["ticket_id"]))
            if key in histories:
                kept.append((key, row))
        rounds = dict(connection.execute(
            f"SELECT jobs.id, {_DETAIL_ROUND} AS round FROM json_each(?) AS ids JOIN jobs ON jobs.id = ids.value",
            (json.dumps([row["id"] for _, row in kept]),),
        ).fetchall())
        failed = [row["id"] for _, row in kept if row["state"] in ("failed", "cancelled")]
        reasons = _end_reasons(connection, failed) if failed and "job_events" in tables else {}
        for key, row in kept:
            qa = qa_jobs.get(str(row["id"]))
            histories[key].append(JobStep(
                _enum(row["action"], ACTIONS),
                _enum(row["recipient"], RECIPIENTS),
                epoch.read(row["created_at"]),
                epoch.cell(row["started_at"]),
                epoch.cell(row["finished_at"]),
                int(row["attempt"]),
                _clean(str(row["id"])[:8], 8),
                _exposure(
                    exposures.get(str(row["id"])),
                    _review_round(_round(rounds.get(row["id"])), None if qa is None else qa.round),
                ),
                _maybe_count(row["suite_wait_seconds"]),
                max_actions.public_comment_id(row["handoff_comment_id"]),
                None if qa is None else qa.run,
                _id_parts(str(row["id"])),
                bool(row["has_stream"]),
                row["state"] if row["state"] in ("done", "failed", "cancelled") else None,
                _maybe_count(row["elapsed_seconds"]),
                reasons.get(row["id"]),
            ))
    recorded: dict[tuple[str, str], list[Transition]] = {key: [] for key in keys}
    if "ticket_transitions" in tables:
        for row in connection.execute(
            "SELECT repo, ticket_id, from_state, to_state, at, source FROM ticket_transitions "
            f"ORDER BY {epoch.sql('at')}, id"
        ):
            key = (str(row["repo"]).casefold(), str(row["ticket_id"]))
            at = epoch.cell(row["at"])
            if key in recorded and at is not None:
                recorded[key].append(Transition(
                    None if row["from_state"] is None
                    else _enum(row["from_state"], WORKFLOW_STATES),
                    _enum(row["to_state"], WORKFLOW_STATES),
                    at,
                    str(row["source"]),
                ))
    tracked_at: dict[tuple[str, str], float] = {}
    if "tracked_tickets" in tables:
        for row in connection.execute("SELECT repo, ticket_id, tracked_at FROM tracked_tickets"):
            key = (str(row["repo"]).casefold(), str(row["ticket_id"]))
            at = epoch.cell(row["tracked_at"])
            if key in keys and at is not None:
                tracked_at[key] = at
    retries: dict[tuple[str, str], int] = {}
    if "ticket_retries" in tables:
        for row in connection.execute(
            "SELECT repo, ticket_id, count(*) AS n FROM ticket_retries "
            "WHERE outcome NOT LIKE 'rejected-%' GROUP BY repo, ticket_id"
        ):
            key = (str(row["repo"]).casefold(), str(row["ticket_id"]))
            if key in keys:
                retries[key] = retries.get(key, 0) + int(row["n"])
    flows = {
        key: (
            job_flow(chart, histories[key], states.get(key), now, recorded[key], tracked_at.get(key)),
            flow_age_since(chart, histories[key], states.get(key), recorded[key]),
        )
        for key in keys
    }
    return flows, retries, tracked_at


def _ticket_flows(
    connection: sqlite3.Connection,
    keys: set[tuple[str, str]],
    states: dict[tuple[str, str], str | None],
    chart: dict | None,
    now: float,
    tables: set[str],
    exposures: dict[str, exposure.Exposure],
    qa_jobs: dict[str, QaJob],
) -> tuple[dict[tuple[str, str], dict], dict[tuple[str, str], int], dict[tuple[str, str], float]]:
    raw, retries, tracked_at = _ticket_flows_raw(
        connection, keys, states, chart, now, tables, exposures, qa_jobs
    )
    return {key: flow for key, (flow, _) in raw.items()}, retries, tracked_at


def _has_placeholder(value: object) -> bool:
    if isinstance(value, str):
        return "REPLACE_WITH_" in value
    if isinstance(value, dict):
        return any(_has_placeholder(item) for item in value.values())
    if isinstance(value, list):
        return any(_has_placeholder(item) for item in value)
    return False


def _machines_yaml(path: Path | None) -> tuple[str, list[dict], str]:
    """Optional F2-01 inventory: its state, device items and orch host.

    Absent or invalid degrades to no items. The host is the raw orch_host,
    else the `local: true` device, else DEFAULT_ORCH_HOST.
    """
    if path is None or not path.is_file():
        return "absent", [], DEFAULT_ORCH_HOST
    try:
        if path.stat().st_size > MACHINES_MAX_BYTES:
            return "invalid", [], DEFAULT_ORCH_HOST
        data = load_yaml(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, yaml.YAMLError):
        return "invalid", [], DEFAULT_ORCH_HOST
    if isinstance(data, dict):
        data = apply_overlay(path, data)[0]
    if not isinstance(data, dict) or not isinstance(data.get("devices"), list):
        return "invalid", [], DEFAULT_ORCH_HOST
    items = data["devices"]
    if any(not isinstance(item, dict) or not isinstance(item.get("name"), str) for item in items):
        return "invalid", [], DEFAULT_ORCH_HOST
    host = data.get("orch_host")
    if not isinstance(host, str):
        host = next(
            (item["name"] for item in items if item.get("local") is True), DEFAULT_ORCH_HOST
        )
    return "present", items, host


def _slot_max(item: dict) -> int | None:
    slots = item.get("slot_max")
    return slots if isinstance(slots, int) and not isinstance(slots, bool) else None


def _machines(
    items: list[dict],
    host: str,
    held: dict[str, int],
    probes: Mapping[str, component_health.Component],
    now: float,
) -> tuple[list[dict], int | None]:
    devices: list[dict] = []
    box_max = None
    for item in items:
        slot_max = _slot_max(item)
        harnesses = item.get("harnesses")
        names = harnesses.keys() if isinstance(harnesses, dict) else (
            harnesses if isinstance(harnesses, list) else ()
        )
        enabled = item.get("enabled", True)
        probe = probes.get(item["name"])
        devices.append(
            {
                "name": _clean(item["name"], DEVICE_NAME_LIMIT),
                "device_hash": identity_hash(item["name"]),
                "slot_max": slot_max,
                "held": held.get(item["name"], 0),
                "enabled": enabled is True,
                "drain": item.get("drain") is True,
                "local": item["name"] == host,
                "placeholder": _has_placeholder(item),
                "harnesses": sorted(
                    {str(name) for name in names if str(name) in HARNESSES}
                ),
                "probe": None if probe is None else _probe(probe, now),
                "local_overrides": [],
            }
        )
        if item["name"] == host:
            box_max = slot_max if box_max is None else box_max
    return devices, box_max


def _probe(c: component_health.Component, now: float) -> dict:
    answered = not component_health.probe_unanswered(c)
    return {
        "tried_at": c.checked_at,
        "tried_age_seconds": _age(now, c.checked_at),
        "answered": answered,
        "answered_at": c.last_seen,
        "error": None if answered else c.reason,
    }


def _audit_value(value: object) -> object:
    if value is None or isinstance(value, (bool, int)):
        return value
    if isinstance(value, list):
        return [_clean(item, 80) for item in value[:20]]
    return _clean(value, 200)


_WAITER_HARNESS = {f"waiter-{bot}": harness for bot, harness in OWNING_BOTS.items()}


def _every_service_uses(pending: object, version: int, live: live_settings.Live | None) -> bool:
    if live is None or not live.is_applied(version) or not isinstance(pending, list):
        return False
    return all(
        name == heal.POLLER_SERVICE
        or (name in _WAITER_HARNESS and live.seen.get(_WAITER_HARNESS[name], 0) >= version)
        for name in pending
    )


def _adopted_new(row: dict, live: live_settings.Live) -> bool:
    name = row["field"]
    if row["target"] == "account":
        account = row["account"]
        return (isinstance(account, str) and isinstance(name, str)
                and live.adopted_account_holds(account, name, row["new"]))
    device = row["device"]
    return (isinstance(device, str) and isinstance(name, str)
            and live.adopted_holds(device, name, row["new"]))


def _change_key(row: dict) -> tuple[str | None, str, str] | None:
    subject = row["account"] if row["target"] == "account" else row["device"]
    field = row["field"]
    return (row["target"], subject, field) if isinstance(subject, str) and isinstance(field, str) else None


def _supersedes(later: dict, row: dict) -> bool:
    if later["version"] <= row["version"]:
        return False
    key = _change_key(row)
    if key is not None and key == _change_key(later):
        return True
    return (row["target"] == later["target"] == "account" and later["field"] in ("add", "remove")
            and isinstance(row["account"], str) and later["account"] == row["account"])


def _settings(path: Path, live: live_settings.Live | None) -> dict:
    start, end, lines = _log_tail(path, SETTINGS_RESULTS, RAW_LINE_LIMIT)
    return {"results": _settings_rows(lines, live), "start": start, "end": end}


def _settings_results(path: Path, live: live_settings.Live | None) -> list[dict]:
    """The last SETTINGS_RESULTS entries of the settings audit log (#777),
    oldest first, each cut to the AuditEntry keys with its strings clipped.
    A landed change that a later landed change replaced reads `superseded`
    (#990 f-2), so it never waits on a restart that can no longer finish it."""
    return _settings_rows(read_log_tail(path, lines=SETTINGS_RESULTS), live)


def _settings_rows(lines: list[str], live: live_settings.Live | None) -> list[dict]:
    rows = []
    for line in lines:
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if isinstance(entry, dict):
            row = {key: _audit_value(entry.get(key)) for key in AUDIT_KEYS}
            row["result"] = _enum(entry.get("result"), AUDIT_RESULTS)
            rows.append(row)
    landed = [r for r in rows if r["result"] in ("applied", "pending") and type(r["version"]) is int]
    for i, row in enumerate(landed):
        later = next((s for s in landed[i + 1:] if _supersedes(s, row)), None)
        if later is not None:
            row["result"], row["superseded_by"] = "superseded", later["id"]
    for row in rows:
        version = row["version"]
        if row["result"] == "applied" and type(version) is int:
            row["waiting"] = (live is None or not live.is_applied(version)
                              or not _adopted_new(row, live))
            if row["waiting"]:
                row["result"] = "pending"
        elif row["result"] == "pending" and type(version) is int:
            if _every_service_uses(row["pending"], version, live) and _adopted_new(row, live):
                row["result"] = "applied"
    return rows


# --- writing --------------------------------------------------------------------


def write_snapshot(out_dir: Path, snapshot: dict) -> tuple[Path, Path]:
    """Write status.json and every page (PAGES) from one snapshot, as a set.

    The same write as `write_snapshot_pages`; returns just
    (status.json, index.html). Callers that need every written path (the
    push, the CLI) use `write_snapshot_pages`.
    """
    paths = write_snapshot_pages(out_dir, snapshot)
    return paths[0], out_dir / "index.html"


def write_snapshot_pages(out_dir: Path, snapshot: dict) -> tuple[Path, ...]:
    """Write status.json, the static assets (STATIC_ASSETS), every page (PAGES),
    tickets.json, inbox.json and evals.json from one snapshot, as a set.

    The ticket records (RECORDS) go to tickets.json only, the Inbox packets
    (INBOX) to inbox.json only, and the weekly eval
    bundle (EVALS, lib/dashboard_evals.py) to evals.json only, a "no dir"
    bundle when the snapshot has none, with the snapshot's generated_at_epoch
    so the page can tell an evals.json older than status.json; status.json and
    the static assets are written from the rest of the snapshot, and the pages from the rest plus the
    eval bundle, so report.html draws the weekly table. Each
    file is written to a temp file in the same directory and fsynced, then
    renamed into place, status.json first. If a later rename fails, every file
    already renamed is put back as it was (or removed if there was none), so the
    directory never mixes files from this snapshot with files from an earlier
    one. Returns every path: status.json, STATIC_ASSETS, the pages in PAGES
    order, then tickets.json, inbox.json and evals.json.
    """
    out_dir.mkdir(parents=True, exist_ok=True)
    texts = {name: snapshot_text(snapshot, name) for name in SNAPSHOT_FILES}
    targets = [out_dir / name for name in texts]
    temps: list[str] = []
    try:
        staged = [_write_temp(path, texts[path.name], temps) for path in targets]
        published: list[tuple[Path, str | None]] = []
        try:
            for path, temp in zip(targets, staged):
                previous = None
                if path.is_file():
                    previous = _temp_name(path, temps, suffix=".prev")
                    shutil.copyfile(path, previous)
                os.replace(temp, path)
                published.append((path, previous))
        except BaseException:
            for path, previous in reversed(published):
                if previous is not None:
                    os.replace(previous, path)
                else:
                    path.unlink(missing_ok=True)
            raise
    finally:
        for temp in temps:
            try:
                os.unlink(temp)
            except FileNotFoundError:
                pass
    return tuple(targets)


SNAPSHOT_FILES = ("status.json", *STATIC_ASSETS, *PAGES, "tickets.json", "inbox.json", "evals.json")


def snapshot_text(snapshot: dict, name: str) -> str:
    paged = {key: value for key, value in snapshot.items() if key not in (RECORDS, INBOX)}
    status = {key: value for key, value in paged.items() if key != EVALS}
    if name == "status.json":
        return json.dumps(status, indent=2, sort_keys=True, allow_nan=False) + "\n"
    if name in STATIC_ASSETS:
        return render_static_assets(status)[name]
    if name in PAGES:
        return render_page(paged, name)
    if name == "tickets.json":
        return tickets_json(snapshot)
    if name == "inbox.json":
        return inbox_json(snapshot)
    if name == "evals.json":
        return evals_json(snapshot.get(EVALS), snapshot.get("generated_at_epoch"))
    raise KeyError(name)


def tickets_json(snapshot: dict) -> str:
    records = snapshot.get(RECORDS, {})
    if not isinstance(records, RecordTexts):
        return _compact_json(TICKETS_SCHEMA, snapshot, records)
    empty = _compact_json(TICKETS_SCHEMA, snapshot, {})
    head = empty.removesuffix("{}}\n")
    if head == empty:
        raise DashboardError("tickets.json must end with its tickets")
    tickets = ",".join(f"{_compact(name)}:{records[name]}" for name in sorted(records))
    return f"{head}{{{tickets}}}}}\n"


def inbox_json(snapshot: dict) -> str:
    return _compact_json(INBOX_SCHEMA, snapshot, snapshot.get(INBOX, {}))


def _compact_json(schema: int, snapshot: dict, tickets: dict) -> str:
    return _compact({
        "schema": schema,
        "generated_at_epoch": snapshot.get("generated_at_epoch"),
        "tickets": tickets,
    }) + "\n"


def _compact(value: object) -> str:
    """Compact JSON with sorted keys, and <, > and & written as JSON escapes
    so no markup survives in the file even outside a JSON parser."""
    text = json.dumps(value, separators=(",", ":"), sort_keys=True, allow_nan=False)
    return text.replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")


def _temp_name(path: Path, temps: list[str], *, suffix: str = ".tmp") -> str:
    fd, temp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=suffix)
    os.close(fd)
    temps.append(temp)
    return temp


def _write_temp(path: Path, text: str, temps: list[str]) -> str:
    temp = _temp_name(path, temps)
    with open(temp, "w", encoding="utf-8") as handle:
        handle.write(text)
        handle.flush()
        os.fsync(handle.fileno())
    os.chmod(temp, 0o644)
    return temp


# --- rendering ----------------------------------------------------------------


def render_html(snapshot: dict) -> str:
    """The main page (index.html). Every value is escaped and already redacted."""
    return render_pages(snapshot)["index.html"]


__all__ = [
    "PAGES",
    "SNAPSHOT_FILES",
    "STATIC_ASSETS",
    "DashboardError",
    "collect_snapshot",
    "redact",
    "render_html",
    "render_pages",
    "render_static_assets",
    "snapshot_text",
    "write_snapshot",
    "write_snapshot_pages",
]
